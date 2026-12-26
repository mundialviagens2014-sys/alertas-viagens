"""Controle dos cartões da agência (26/12/2026).

O que entra na fatura de um cartão:
- as taxas (embarque e bagagem) de uma emissão por milhas pagas com ele;
- o pagamento a uma consolidadora ou operadora feito com ele (o total da emissão);
- compras lançadas à mão e as lidas de um arquivo da fatura (custos da empresa, equipamentos...).
Cada compra vira parcelas, e cada parcela cai na fatura (identificada pelo vencimento) do mês dela. O cartão de débito
não tem fatura: os lançamentos ficam no mês em que passaram.

Do cartão o MVO guarda só o apelido e os 4 últimos números.
"""
from __future__ import annotations

import calendar
import csv
import hashlib
import io
import json
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from ..models_mvo import (
    CATEGORIA_PARCEIROS,
    CATEGORIA_TAXAS,
    CATEGORIAS_CARTAO,
    Cartao,
    Emissao,
    FaturaCartaoPaga,
    ImportacaoCartao,
    LancamentoCartao,
    ParcelaCartao,
    ReembolsoTaxa,
)
from ..servicos import gravar_estado, ler_estado
from .contas import ErroMVO

MAX_PARCELAS = 48
CHAVE_CATEGORIAS = "cartoes:categorias"
MESES = ["janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto", "setembro", "outubro",
         "novembro", "dezembro"]


def _reais(v: float) -> str:
    return "R$ " + f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


# ---------------------------------------------------------------- categorias


def categorias(db: Session) -> list[str]:
    try:
        salvas = json.loads(ler_estado(db, CHAVE_CATEGORIAS) or "[]")
    except ValueError:
        salvas = []
    salvas = [c for c in salvas if isinstance(c, str) and c.strip()]
    # as duas que as emissões usam existem sempre
    return list(dict.fromkeys([CATEGORIA_TAXAS, CATEGORIA_PARCEIROS] + (salvas or CATEGORIAS_CARTAO[2:])))


def gravar_categorias(db: Session, texto: str) -> list[str]:
    nomes = [" ".join(l.split())[:60] for l in (texto or "").replace(";", "\n").replace(",", "\n").splitlines()]
    nomes = [n for n in dict.fromkeys(nomes) if n and n not in (CATEGORIA_TAXAS, CATEGORIA_PARCEIROS)][:30]
    gravar_estado(db, CHAVE_CATEGORIAS, json.dumps(nomes, ensure_ascii=False))
    return categorias(db)


# ---------------------------------------------------------------- o cartão e as datas da fatura


def _dia(ano: int, mes: int, dia: int) -> date:
    return date(ano, mes, min(dia, calendar.monthrange(ano, mes)[1]))


def _mais_meses(d: date, n: int, dia: int | None = None) -> date:
    total = d.year * 12 + d.month - 1 + n
    return _dia(total // 12, total % 12 + 1, dia or d.day)


def gravar_cartao(db: Session, cartao: Cartao | None, nome: str, final: str, tipo: str, banco: str,
                  fecha_dia: int | None, vence_dia: int | None) -> Cartao:
    nome = " ".join((nome or "").split())[:60]
    if not nome:
        raise ErroMVO("Dê um apelido ao cartão.")
    final = re.sub(r"\D", "", final or "")
    if len(final) > 4:
        raise ErroMVO("Guarde só os 4 últimos números do cartão, nunca o número inteiro.")
    tipo = "debito" if tipo == "debito" else "credito"
    if tipo == "credito":
        if not (fecha_dia and 1 <= fecha_dia <= 31 and vence_dia and 1 <= vence_dia <= 31):
            raise ErroMVO("No cartão de crédito, diga o dia em que a fatura fecha e o dia em que vence (de 1 a 31).")
    else:
        fecha_dia = vence_dia = None
    repetido = db.scalar(select(Cartao.id).where(func.lower(Cartao.nome) == nome.lower(),
                                                 Cartao.id != (cartao.id if cartao else 0)))
    if repetido:
        raise ErroMVO("Já existe um cartão com esse apelido.")
    if cartao is None:
        cartao = Cartao()
        db.add(cartao)
    cartao.nome, cartao.final, cartao.tipo = nome, final or None, tipo
    cartao.banco, cartao.fecha_dia, cartao.vence_dia = " ".join((banco or "").split())[:60] or None, fecha_dia, vence_dia
    db.flush()
    return cartao


def vencimento_da_compra(cartao: Cartao, compra: date) -> date:
    """A fatura (pelo vencimento) em que cai uma compra daquele dia. Débito: o fim do mês da compra."""
    if not cartao.credito or not cartao.fecha_dia or not cartao.vence_dia:
        return _dia(compra.year, compra.month, 31)
    fecha = _dia(compra.year, compra.month, cartao.fecha_dia)
    if compra > fecha:                                   # depois do fechamento: fatura do mês seguinte
        fecha = _mais_meses(fecha, 1, cartao.fecha_dia)
    # vence no mesmo mês do fechamento quando o dia de vencer é depois do de fechar; senão, no mês seguinte
    return _dia(fecha.year, fecha.month, cartao.vence_dia) if cartao.vence_dia > cartao.fecha_dia \
        else _mais_meses(fecha, 1, cartao.vence_dia)


def periodo_da_fatura(cartao: Cartao, vencimento: date) -> tuple[date, date] | None:
    """O primeiro e o último dia de compras da fatura que vence naquele dia (None no débito)."""
    if not cartao.credito or not cartao.fecha_dia or not cartao.vence_dia:
        return None
    mes_fecha = vencimento if cartao.vence_dia > cartao.fecha_dia else _mais_meses(vencimento, -1, 1)
    fecha = _dia(mes_fecha.year, mes_fecha.month, cartao.fecha_dia)
    return _mais_meses(fecha, -1, cartao.fecha_dia) + timedelta(days=1), fecha


# ---------------------------------------------------------------- lançar


def lancar(db: Session, cartao: Cartao, compra: date, descricao: str, valor_total: float, parcelas: int = 1,
           categoria: str | None = None, origem: str = "manual", emissao_id: int | None = None,
           usuario_nome: str | None = None, ja_pagas: int = 0, primeira_em: date | None = None) -> LancamentoCartao:
    """Registra uma compra e as parcelas dela. `ja_pagas` deixa de fora as primeiras parcelas (compra antiga com
    parcelas ainda correndo). `primeira_em` fixa o vencimento da primeira parcela GRAVADA (vem do arquivo da fatura)."""
    descricao = " ".join((descricao or "").split())[:200]
    if not descricao:
        raise ErroMVO("Diga o que foi a compra.")
    if not valor_total or valor_total <= 0:
        raise ErroMVO("O valor precisa ser maior que zero.")
    parcelas = parcelas if parcelas and 1 <= parcelas <= MAX_PARCELAS else 1
    if not cartao.credito:
        parcelas, ja_pagas = 1, 0
    ja_pagas = max(0, min(ja_pagas or 0, parcelas - 1))
    l = LancamentoCartao(cartao_id=cartao.id, data=compra, descricao=descricao, valor_total=round(valor_total, 2),
                         parcelas=parcelas, categoria=(categoria or "").strip()[:60] or None, origem=origem,
                         emissao_id=emissao_id, criado_por=usuario_nome)
    db.add(l)
    db.flush()
    cada = round(valor_total / parcelas, 2)
    base = vencimento_da_compra(cartao, compra)
    for n in range(ja_pagas + 1, parcelas + 1):
        valor = round(valor_total - cada * (parcelas - 1), 2) if n == parcelas else cada   # a última leva os centavos
        vence = _mais_meses(primeira_em, n - ja_pagas - 1, cartao.vence_dia) if primeira_em \
            else (_mais_meses(base, n - 1, cartao.vence_dia) if cartao.credito else base)
        db.add(ParcelaCartao(lancamento_id=l.id, cartao_id=cartao.id, numero=n, valor=valor, vencimento=vence))
    db.flush()
    return l


def apagar_lancamento(db: Session, l: LancamentoCartao) -> None:
    if l.origem in ("taxas", "parceiro"):
        raise ErroMVO("Este lançamento vem de uma emissão: mude o cartão na própria emissão.")
    db.delete(l)
    db.flush()


def _pagas(db: Session, cartao_id: int) -> dict[date, FaturaCartaoPaga]:
    return {f.vencimento: f for f in db.scalars(select(FaturaCartaoPaga).where(FaturaCartaoPaga.cartao_id == cartao_id))}


# ---------------------------------------------------------------- as emissões


def sincronizar_emissao(db: Session, e: Emissao) -> None:
    """Deixa os lançamentos de cartão e o reembolso ao dono da conta iguais ao que a emissão diz. Chamado ao
    registrar, editar e cancelar. Lançamento com parcela em fatura já paga não é refeito."""
    antigos = db.scalars(select(LancamentoCartao).where(LancamentoCartao.emissao_id == e.id)
                         .options(selectinload(LancamentoCartao.itens))).all()
    pagas_por_cartao: dict[int, dict] = {}
    travado = False
    for l in antigos:
        pagas = pagas_por_cartao.setdefault(l.cartao_id, _pagas(db, l.cartao_id))
        if any(p.vencimento in pagas for p in l.itens):
            travado = True
        else:
            db.delete(l)
    db.flush()
    ativa = e.status == "ativa"
    cartao = db.get(Cartao, e.cartao_id) if e.cartao_id else None
    compra = e.data_emissao.date() if e.data_emissao else date.today()
    rotulo = " · ".join(x for x in (e.localizador or f"emissão nº {e.id}",
                                    f"{e.origem} → {e.destino}" if e.origem and e.destino else "") if x)
    if ativa and cartao is not None and not travado:
        if e.forma == "pagante" and e.pagamento_parceiro == "cartao_agencia" and e.total > 0:
            lancar(db, cartao, compra, rotulo, e.total, e.cartao_parcelas or 1, CATEGORIA_PARCEIROS, "parceiro", e.id)
        elif e.forma != "pagante" and e.taxas_pagas_com == "cartao":
            taxas = round((e.taxa_embarque or 0) + (e.taxa_bagagem or 0), 2)
            if taxas > 0:
                lancar(db, cartao, compra, rotulo, taxas, e.taxas_parcelas or 1, CATEGORIA_TAXAS, "taxas", e.id)
    # taxas no cartão do dono da conta: a agência deve o valor ao colaborador
    reembolso = db.scalar(select(ReembolsoTaxa).where(ReembolsoTaxa.emissao_id == e.id))
    taxas = round((e.taxa_embarque or 0) + (e.taxa_bagagem or 0), 2)
    deve = ativa and e.forma != "pagante" and e.taxas_pagas_com == "dono" and taxas > 0
    if reembolso is not None and reembolso.status == "pago":
        return
    if not deve:
        if reembolso is not None:
            db.delete(reembolso)
        db.flush()
        return
    dono = e.conta.colaborador if e.conta is not None else None
    if reembolso is None:
        reembolso = ReembolsoTaxa(emissao_id=e.id)
        db.add(reembolso)
    reembolso.valor = taxas
    reembolso.colaborador_id = dono.id if dono else None
    reembolso.colaborador_nome = dono.nome if dono else (e.fornecedor.nome if e.fornecedor else None)
    db.flush()


def reembolsos(db: Session, pagos: bool = False) -> list[ReembolsoTaxa]:
    return db.scalars(select(ReembolsoTaxa).where(ReembolsoTaxa.status == ("pago" if pagos else "pendente"))
                      .options(selectinload(ReembolsoTaxa.emissao))
                      .order_by(ReembolsoTaxa.criado_em.desc()).limit(200)).all()


def pagar_reembolso(db: Session, r: ReembolsoTaxa, usuario_nome: str) -> None:
    if r.status == "pago":
        raise ErroMVO("Este valor já foi marcado como pago.")
    r.status, r.pago_em, r.pago_por = "pago", date.today(), usuario_nome
    db.flush()


# ---------------------------------------------------------------- o que a tela mostra


@dataclass
class Fatura:
    vencimento: date
    parcelas: list[ParcelaCartao] = field(default_factory=list)
    paga: FaturaCartaoPaga | None = None
    periodo: tuple[date, date] | None = None

    @property
    def total(self) -> float:
        return round(sum(p.valor for p in self.parcelas), 2)

    @property
    def parceladas(self) -> int:
        return sum(1 for p in self.parcelas if p.lancamento.parcelas > 1)

    @property
    def por_categoria(self) -> list[tuple[str, float]]:
        soma: dict[str, float] = {}
        for p in self.parcelas:
            nome = p.lancamento.categoria or "Sem categoria"
            soma[nome] = soma.get(nome, 0) + p.valor
        return sorted(((n, round(v, 2)) for n, v in soma.items()), key=lambda x: -x[1])


@dataclass
class Painel:
    cartao: Cartao
    faturas: list[Fatura]            # todas, da mais antiga para a mais nova
    atual: date                      # o vencimento da fatura em que cai uma compra de hoje
    hoje: date
    no_ano: float

    def _abertas(self) -> list[Fatura]:
        return [f for f in self.faturas if f.paga is None] if self.cartao.credito else []

    @property
    def fatura_atual(self) -> Fatura | None:
        return next((f for f in self.faturas if f.vencimento == self.atual), None)

    @property
    def total_atual(self) -> float:
        f = self.fatura_atual
        return f.total if f else 0.0

    @property
    def futuras(self) -> float:
        return round(sum(f.total for f in self._abertas() if f.vencimento > self.atual), 2)

    @property
    def atrasadas(self) -> list[Fatura]:
        return [f for f in self._abertas() if f.vencimento < self.hoje]

    @property
    def em_aberto(self) -> float:
        return round(sum(f.total for f in self._abertas()), 2)

    @property
    def proximas(self) -> list[Fatura]:
        """As faturas em aberto, da que vence primeiro em diante (até 12), com a barra proporcional."""
        return self._abertas()[:12]


def painel(db: Session, cartao: Cartao, hoje: date | None = None) -> Painel:
    hoje = hoje or date.today()
    parcelas = db.scalars(select(ParcelaCartao).where(ParcelaCartao.cartao_id == cartao.id)
                          .options(selectinload(ParcelaCartao.lancamento))
                          .order_by(ParcelaCartao.vencimento, ParcelaCartao.id)).all()
    pagas = _pagas(db, cartao.id)
    faturas: dict[date, Fatura] = {}
    for p in parcelas:
        f = faturas.setdefault(p.vencimento, Fatura(p.vencimento, paga=pagas.get(p.vencimento),
                                                    periodo=periodo_da_fatura(cartao, p.vencimento)))
        f.parcelas.append(p)
    for f in faturas.values():
        f.parcelas.sort(key=lambda p: (p.lancamento.data, p.id))
    no_ano = db.scalar(select(func.coalesce(func.sum(ParcelaCartao.valor), 0.0)).join(LancamentoCartao).where(
        ParcelaCartao.cartao_id == cartao.id, LancamentoCartao.data >= date(hoje.year, 1, 1),
        LancamentoCartao.data <= date(hoje.year, 12, 31))) or 0.0
    return Painel(cartao, [faturas[v] for v in sorted(faturas)], vencimento_da_compra(cartao, hoje), hoje, round(no_ano, 2))


def paineis(db: Session, hoje: date | None = None) -> list[Painel]:
    return [painel(db, c, hoje) for c in db.scalars(select(Cartao).where(Cartao.ativo.is_(True)).order_by(Cartao.nome))]


def pagar_fatura(db: Session, cartao: Cartao, vencimento: date, usuario_nome: str, dia: date | None) -> float:
    p = painel(db, cartao)
    fatura = next((f for f in p.faturas if f.vencimento == vencimento), None)
    if fatura is None or not cartao.credito:
        raise ErroMVO("Esta fatura não tem lançamentos.")
    if fatura.paga is not None:
        raise ErroMVO("Esta fatura já foi marcada como paga.")
    dia = dia or date.today()
    if dia > date.today():
        raise ErroMVO("A data do pagamento não pode ser no futuro.")
    db.add(FaturaCartaoPaga(cartao_id=cartao.id, vencimento=vencimento, valor=fatura.total, pago_em=dia, pago_por=usuario_nome))
    db.flush()
    return fatura.total


def reabrir_fatura(db: Session, cartao: Cartao, vencimento: date) -> None:
    paga = db.scalar(select(FaturaCartaoPaga).where(FaturaCartaoPaga.cartao_id == cartao.id,
                                                    FaturaCartaoPaga.vencimento == vencimento))
    if paga is None:
        raise ErroMVO("Esta fatura não está paga.")
    db.delete(paga)
    db.flush()


# ---------------------------------------------------------------- ler o arquivo da fatura


def _liso(texto) -> str:
    texto = unicodedata.normalize("NFKD", str(texto or "")).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", " ", texto.lower()).strip()


def _valor(texto) -> float | None:
    if isinstance(texto, (int, float)) and not isinstance(texto, bool):
        return round(float(texto), 2)
    s = re.sub(r"[^0-9,.\-()]", "", str(texto or ""))
    if not re.search(r"\d", s):
        return None
    negativo = s.startswith("-") or s.endswith("-") or s.startswith("(")
    s = s.strip("-()")
    if "," in s:                       # 1.234,56
        s = s.replace(".", "").replace(",", ".")
    elif s.count(".") > 1:             # 1.234.567
        s = s.replace(".", "")
    try:
        v = round(float(s), 2)
    except ValueError:
        return None
    return -v if negativo else v


def _data(texto, ano_padrao: int) -> date | None:
    if isinstance(texto, datetime):
        return texto.date()
    if isinstance(texto, date):
        return texto
    s = str(texto or "").strip()
    for formato in ("%d/%m/%Y", "%Y-%m-%d", "%d/%m/%y", "%d-%m-%Y", "%Y%m%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(s[:10] if formato != "%d/%m/%y" else s[:8], formato).date()
        except ValueError:
            continue
    m = re.match(r"^(\d{1,2})[/ ](\d{1,2}|[a-zç]{3})\b", s.lower())      # "27/12" ou "27 dez"
    if m:
        mes = int(m.group(2)) if m.group(2).isdigit() else next(
            (i + 1 for i, n in enumerate(MESES) if n[:3] == m.group(2).replace("ç", "c")[:3] or _liso(n)[:3] == m.group(2)), 0)
        try:
            return date(ano_padrao, mes, int(m.group(1)))
        except ValueError:
            return None
    return None


_PARCELA = re.compile(r"(?:parc(?:ela)?\.?\s*)?\b(\d{1,2})\s*(?:/|de)\s*(\d{1,2})\b", re.I)


def parcela_no_texto(descricao: str, extra: str = "") -> tuple[int, int]:
    """(3, 10) para "LOJA EXEMPLO 03/10" ou "Parcela 3 de 10"; (1, 1) quando não há parcela escrita."""
    for texto in (extra, descricao):
        achados = list(_PARCELA.finditer(texto or ""))
        for m in reversed(achados):
            n, total = int(m.group(1)), int(m.group(2))
            if 1 <= n <= total <= MAX_PARCELAS and total >= 2:
                return n, total
    return 1, 1


_NAO_E_COMPRA = ("pagamento recebido", "pagamento efetuado", "pagamento de fatura", "pagamento fatura", "pgto fatura",
                 "saldo anterior", "saldo em atraso", "total da fatura", "credito de", "estorno", "pagto")


def _linha(dia: date | None, descricao: str, valor: float | None, parcela: tuple[int, int]) -> dict | None:
    descricao = " ".join(str(descricao or "").split())[:200]
    if dia is None or valor is None or valor <= 0 or not descricao:
        return None
    if any(t in _liso(descricao) for t in _NAO_E_COMPRA):
        return None
    return {"data": dia.isoformat(), "descricao": descricao, "valor": round(valor, 2), "parcela": parcela[0],
            "parcelas": parcela[1]}


def _de_tabela(linhas: list[list], ano: int) -> list[dict]:
    """Planilha (CSV ou Excel): acha a linha dos títulos e as colunas de data, descrição e valor."""
    def coluna(titulos: list[str], nomes: tuple[str, ...]) -> int | None:
        for i, t in enumerate(titulos):
            if any(t == n or t.startswith(n + " ") for n in nomes):
                return i
        for i, t in enumerate(titulos):
            if any(n in t for n in nomes):
                return i
        return None

    for n, bruta in enumerate(linhas[:40]):
        titulos = [_liso(c) for c in bruta]
        c_data = coluna(titulos, ("data", "date", "dt"))
        c_valor = coluna(titulos, ("valor", "amount", "montante", "total"))
        c_desc = coluna(titulos, ("descricao", "lancamento", "estabelecimento", "historico", "title", "description", "titulo", "loja", "movimentacao"))
        if None in (c_data, c_valor, c_desc):
            continue
        c_parc = coluna(titulos, ("parcela", "parcelas", "tipo", "installment"))
        saida, sinais = [], []
        for linha in linhas[n + 1:]:
            if max(c_data, c_valor, c_desc) >= len(linha):
                continue
            valor = _valor(linha[c_valor])
            extra = str(linha[c_parc]) if c_parc is not None and c_parc < len(linha) else ""
            sinais.append((valor or 0) < 0)
            saida.append((_data(linha[c_data], ano), str(linha[c_desc]), valor, parcela_no_texto(str(linha[c_desc]), extra)))
        # arquivo em que as compras vêm negativas (extrato): inverte o sinal
        inverter = bool(sinais) and sum(sinais) > len(sinais) / 2
        return [x for x in (_linha(d, t, (-v if inverter and v is not None else v), p) for d, t, v, p in saida) if x]
    return []


def _de_ofx(texto: str, ano: int) -> list[dict]:
    saida = []
    for bloco in re.findall(r"<STMTTRN>(.*?)(?=<STMTTRN>|</BANKTRANLIST>|</CCSTMTRS>|\Z)", texto, re.S | re.I):
        def campo(nome: str) -> str:
            m = re.search(rf"<{nome}>([^<\r\n]*)", bloco, re.I)
            return m.group(1).strip() if m else ""
        valor = _valor(campo("TRNAMT").replace(",", "."))
        descricao = campo("MEMO") or campo("NAME")
        linha = _linha(_data(campo("DTPOSTED")[:8], ano), descricao, -valor if valor is not None else None,
                       parcela_no_texto(descricao))        # no OFX a compra vem negativa
        if linha:
            saida.append(linha)
    return saida


INSTRUCOES_IA = (
    "Esta é a fatura de um cartão de crédito brasileiro. Liste cada COMPRA (lançamento a débito) com a data, a "
    "descrição como está escrita, o valor da parcela cobrada nesta fatura (número com ponto decimal) e, se for "
    "parcelada, o número da parcela e o total de parcelas (ex.: 03/10 → parcela 3, parcelas 10). Não inclua "
    "pagamentos da fatura, estornos, créditos, saldo anterior, juros nem totais. Não invente lançamentos."
)
ESQUEMA_IA = {"type": "object", "properties": {"lancamentos": {"type": "array", "items": {"type": "object", "properties": {
    "data": {"type": "string"}, "descricao": {"type": "string"}, "valor": {"type": "number"},
    "parcela": {"type": "integer"}, "parcelas": {"type": "integer"}}, "required": ["data", "descricao", "valor"]}}},
    "required": ["lancamentos"]}


def ler_arquivo(dados: bytes, nome: str, mime: str, ano: int, ler_com_ia=None) -> tuple[list[dict], str]:
    """Os lançamentos de um arquivo da fatura e como foi lido: "planilha", "ofx" (sem IA) ou "ia" (PDF ou imagem)."""
    if not dados:
        raise ErroMVO("O arquivo está vazio.")
    if len(dados) > 8 * 1024 * 1024:
        raise ErroMVO("O arquivo passa de 8 MB.")
    extensao = (nome or "").lower().rsplit(".", 1)[-1]
    if extensao in ("xlsx", "xlsm"):
        from openpyxl import load_workbook
        try:
            planilha = load_workbook(io.BytesIO(dados), read_only=True, data_only=True)
            linhas = [[c if c is not None else "" for c in l] for aba in planilha.worksheets[:3] for l in aba.iter_rows(values_only=True)]
        except Exception as erro:
            raise ErroMVO("Não consegui abrir a planilha. Salve como .xlsx ou .csv e mande de novo.") from erro
        return _de_tabela(linhas, ano), "planilha"
    cabeca = dados[:5]
    if extensao == "pdf" or cabeca.startswith(b"%PDF") or (mime or "").startswith("image/") or extensao in ("png", "jpg", "jpeg", "webp"):
        if ler_com_ia is None:
            raise ErroMVO("Este arquivo precisa da leitura pela IA, que não está ligada. Mande a fatura em CSV, Excel ou OFX.")
        tipo = "application/pdf" if (extensao == "pdf" or cabeca.startswith(b"%PDF")) else (mime or "image/png")
        bruto = ler_com_ia(dados, tipo) or {}
        saida = []
        for x in (bruto.get("lancamentos") or [])[:600]:
            if not isinstance(x, dict):
                continue
            n, total = x.get("parcela"), x.get("parcelas")
            parcela = (int(n), int(total)) if isinstance(n, int) and isinstance(total, int) and 1 <= n <= total <= MAX_PARCELAS \
                and total >= 2 else parcela_no_texto(str(x.get("descricao") or ""))
            linha = _linha(_data(x.get("data"), ano), x.get("descricao"), _valor(x.get("valor")), parcela)
            if linha:
                saida.append(linha)
        return saida, "ia"
    texto = None
    for codificacao in ("utf-8-sig", "latin-1"):
        try:
            texto = dados.decode(codificacao)
            break
        except UnicodeDecodeError:
            continue
    if "<STMTTRN>" in texto.upper() or extensao in ("ofx", "qfx"):
        return _de_ofx(texto, ano), "ofx"
    amostra = "\n".join(texto.splitlines()[:15])
    separador = max((";", ",", "\t", "|"), key=amostra.count)
    return _de_tabela([l for l in csv.reader(io.StringIO(texto), delimiter=separador)], ano), "planilha"


def guardar_importacao(db: Session, cartao: Cartao, nome: str, vencimento: date, linhas: list[dict], leitura: str,
                       usuario_nome: str) -> ImportacaoCartao:
    if not linhas:
        raise ErroMVO("Não achei nenhuma compra nesse arquivo. Confira se é a fatura do cartão, com data, descrição e valor.")
    imp = ImportacaoCartao(cartao_id=cartao.id, arquivo_nome=(nome or "arquivo")[:200], vencimento=vencimento,
                           linhas=json.dumps(linhas[:800], ensure_ascii=False), leitura=leitura, criado_por=usuario_nome)
    db.add(imp)
    db.flush()
    return imp


def conferir_importacao(db: Session, imp: ImportacaoCartao) -> list[dict]:
    """As linhas do arquivo, cada uma com o lançamento do MVO que já é ela (mesmo valor, e a mesma parcela ou a compra
    em até 3 dias de diferença). Cada parcela do MVO casa com uma linha só."""
    linhas = json.loads(imp.linhas or "[]")
    existentes = db.scalars(select(ParcelaCartao).where(ParcelaCartao.cartao_id == imp.cartao_id)
                            .options(selectinload(ParcelaCartao.lancamento))).all()
    usados: set[int] = set()
    for n, linha in enumerate(linhas):
        linha["n"] = n
        dia = date.fromisoformat(linha["data"])
        achado = None
        for p in existentes:
            if p.id in usados or abs(p.valor - linha["valor"]) > 0.01:
                continue
            mesma_parcela = linha["parcelas"] > 1 and p.lancamento.parcelas == linha["parcelas"] and p.numero == linha["parcela"]
            perto = abs((p.lancamento.data - dia).days) <= 3 and p.numero == linha["parcela"]
            na_fatura = p.vencimento == imp.vencimento and p.numero == linha["parcela"] and linha["parcelas"] > 1
            if mesma_parcela and (perto or na_fatura or abs((p.lancamento.data - dia).days) <= 3) or perto:
                achado = p
                break
        if achado is not None:
            usados.add(achado.id)
        linha["ja"] = achado
    return linhas


def gravar_importacao(db: Session, imp: ImportacaoCartao, escolhas: dict[int, str], usuario_nome: str,
                      parcelas: dict[int, tuple[int, int]] | None = None) -> int:
    """Grava as linhas novas escolhidas (`escolhas`: número da linha → categoria). A parcela lida cai na fatura do
    arquivo e as que faltam, nas seguintes. `parcelas` corrige a parcela lida de uma linha (número da linha →
    (qual, de quantas)): um "05/12" na descrição pode ser uma data. Devolve quantas compras entraram."""
    cartao = imp.cartao
    novas = 0
    for linha in conferir_importacao(db, imp):
        if linha["ja"] is not None or linha["n"] not in escolhas:
            continue
        n, total = (parcelas or {}).get(linha["n"], (linha["parcela"], linha["parcelas"]))
        lancar(db, cartao, date.fromisoformat(linha["data"]), linha["descricao"], round(linha["valor"] * total, 2), total,
               escolhas[linha["n"]] or None, "arquivo", None, usuario_nome, ja_pagas=n - 1,
               primeira_em=imp.vencimento if cartao.credito else None)
        novas += 1
    db.delete(imp)
    db.flush()
    return novas


def impressao(dados: bytes) -> str:
    return hashlib.sha256(dados).hexdigest()
