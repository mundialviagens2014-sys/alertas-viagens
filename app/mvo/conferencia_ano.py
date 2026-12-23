"""Conferência do ano: as emissões de antes do início do Financeiro (jan a nov/2026) cruzadas com o extrato do banco.

Pedido do dono (17/12 e 19/12): "conferência de todas transações deste ano", com o extrato OFX da Stone e de uma
segunda conta. Quando uma emissão não aparece no extrato, ela vai para uma lista para o Administrador decidir.

Como o MVO cruza (só entradas, ou seja, créditos do extrato):
1. **Valor e nome:** uma entrada com o valor exato da emissão, de quem deve (o nome da agência, a razão social, o
   CNPJ ou CPF, o nome do cliente ou de um passageiro aparece no extrato), perto da data → Encontrada.
2. **Várias emissões num Pix só:** uma entrada de quem deve que fecha exatamente com a soma de emissões dele perto da
   data (a agência paga o dia de uma vez) → Encontradas.
3. **Uma emissão em várias entradas:** entradas de quem deve que somam exatamente o valor da emissão → Encontrada.
4. **Só o valor:** a entrada tem o valor exato, mas o nome não aparece; só vale se for a única entrada possível e a
   única emissão possível → Para confirmar (o Administrador diz se é).
5. O resto → Não encontrada, com as entradas parecidas como sugestão. O Administrador escolhe: é esta entrada, foi
   pago por outro meio (com o motivo) ou manda para A receber (passa a ser dívida do devedor).

O que o Administrador decide não muda quando outro extrato é importado; o que o MVO achou sozinho é refeito.
"""
from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from functools import lru_cache

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from ..models_mvo import (SITUACOES_CONFERENCIA, ConferenciaEmissao, Emissao, ExtratoImportado, LancamentoExtrato)
from . import financeiro as fin
from .contas import ErroMVO

TAMANHO_MAX = 15 * 1024 * 1024
ANTES = 15        # o cliente costuma pagar antes de emitir: até 15 dias antes
DEPOIS = 35       # e a agência ou o cliente com prazo, até 35 dias depois (ou depois do vencimento combinado)
MAX_GRUPO = 14    # emissões de um devedor olhadas para fechar uma soma
MAX_PARTES = 6    # entradas olhadas para fechar uma emissão paga em partes

# palavras que não identificam ninguém (aparecem no nome de qualquer agência ou no texto do banco)
COMUNS = set("""ltda me eireli epp sa s a cia de da do das dos e em para com por turismo viagens viagem tur agencia
agencias operadora operadora consultoria servicos service travel trips trip pix recebido recebida recebimento
transferencia transf ted doc credito deposito pagamento pgto ref referente cpf cnpj conta corrente stone instituicao
pagamentos banco bco sr sra junior filho neto""".split())


# ---------------------------------------------------------------- o arquivo OFX

class ErroOFX(ErroMVO):
    pass


def _texto(dados: bytes) -> str:
    cabeca = dados[:600].decode("latin-1", "ignore").upper()
    if "1252" in cabeca or "ISO-8859" in cabeca or "USASCII" in cabeca:
        try:
            return dados.decode("utf-8")
        except UnicodeDecodeError:
            return dados.decode("cp1252", "replace")
    try:
        return dados.decode("utf-8")
    except UnicodeDecodeError:
        return dados.decode("cp1252", "replace")


def _tag(bloco: str, nome: str) -> str:
    """O valor de <NOME> num OFX 1 (SGML, sem fechar a tag) ou 2 (XML)."""
    m = re.search(rf"<{nome}>([^<\r\n]*)", bloco, re.I)
    if not m:
        return ""
    valor = m.group(1).strip()
    return (valor.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">").replace("&apos;", "'")
            .replace("&quot;", '"'))


def _data(valor: str) -> date | None:
    m = re.match(r"(\d{4})(\d{2})(\d{2})", valor or "")
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def _valor(texto: str) -> float | None:
    t = (texto or "").strip().replace(" ", "")
    if not t:
        return None
    if "," in t and "." in t:
        t = t.replace(".", "").replace(",", ".") if t.rfind(",") > t.rfind(".") else t.replace(",", "")
    elif "," in t:
        t = t.replace(",", ".")
    try:
        return round(float(t), 2)
    except ValueError:
        return None


@dataclass
class Extrato:
    conta: str
    banco: str
    inicio: date | None
    fim: date | None
    creditos: list[dict] = field(default_factory=list)
    debitos: int = 0


BANCOS = {"197": "Stone", "001": "Banco do Brasil", "341": "Itaú", "237": "Bradesco", "033": "Santander",
          "104": "Caixa", "260": "Nubank", "077": "Inter", "756": "Sicoob", "748": "Sicredi", "336": "C6",
          "323": "Mercado Pago", "380": "PicPay", "290": "PagBank"}


def ler_ofx(dados: bytes) -> Extrato:
    """As entradas (créditos) de um extrato OFX, com a conta de onde vieram."""
    if not dados:
        raise ErroOFX("O arquivo está vazio.")
    if len(dados) > TAMANHO_MAX:
        raise ErroOFX("O arquivo passa de 15 MB.")
    texto = _texto(dados)
    if "<OFX>" not in texto.upper() or "<STMTTRN>" not in texto.upper():
        raise ErroOFX("Este arquivo não é um extrato OFX (no banco, escolha exportar o extrato em OFX, Money ou Quicken).")
    banco_id = _tag(texto, "BANKID").lstrip("0").zfill(3) if _tag(texto, "BANKID") else ""
    org = _tag(texto, "ORG")
    banco = BANCOS.get(banco_id) or org or (f"Banco {banco_id}" if banco_id else "Banco")
    agencia, conta = _tag(texto, "BRANCHID"), _tag(texto, "ACCTID")
    rotulo = " · ".join(x for x in (banco, f"ag {agencia}" if agencia else "", f"conta {conta}" if conta else "") if x)[:80]
    ext = Extrato(conta=rotulo, banco=banco, inicio=_data(_tag(texto, "DTSTART")), fim=_data(_tag(texto, "DTEND")))
    vistos = set()
    for bloco in re.findall(r"<STMTTRN>(.*?)(?=</STMTTRN>|<STMTTRN>|</BANKTRANLIST>)", texto, re.I | re.S):
        valor, dia = _valor(_tag(bloco, "TRNAMT")), _data(_tag(bloco, "DTPOSTED"))
        if valor is None or dia is None:
            continue
        if valor < 0.01:
            ext.debitos += 1
            continue
        fitid = (_tag(bloco, "FITID") or _tag(bloco, "REFNUM") or _tag(bloco, "CHECKNUM")).strip()
        if not fitid:   # sem identificador: o próprio lançamento vira a identidade
            fitid = "h:" + hashlib.sha1(f"{dia}|{valor}|{_tag(bloco, 'NAME')}|{_tag(bloco, 'MEMO')}".encode()).hexdigest()[:20]
        if fitid in vistos:
            continue
        vistos.add(fitid)
        ext.creditos.append({"fitid": fitid[:120], "data": dia, "valor": valor, "tipo": _tag(bloco, "TRNTYPE")[:20] or None,
                             "nome": _tag(bloco, "NAME")[:200] or None, "memo": _tag(bloco, "MEMO")[:400] or None})
    if not ext.creditos and not ext.debitos:
        raise ErroOFX("Não achei lançamentos neste OFX.")
    datas = [c["data"] for c in ext.creditos]
    ext.inicio = ext.inicio or (min(datas) if datas else None)
    ext.fim = ext.fim or (max(datas) if datas else None)
    return ext


def importar(db: Session, dados: bytes, arquivo_nome: str, usuario_nome: str) -> ExtratoImportado:
    """Guarda as entradas do OFX (as repetidas de outro arquivo da mesma conta contam uma vez) e refaz o cruzamento."""
    impressao = hashlib.sha256(dados or b"").hexdigest()
    if db.scalar(select(ExtratoImportado.id).where(ExtratoImportado.impressao == impressao)):
        raise ErroOFX(f"O arquivo {arquivo_nome or ''} já foi importado.".replace("  ", " "))
    ext = ler_ofx(dados)
    registro = ExtratoImportado(conta=ext.conta, banco=ext.banco, arquivo_nome=(arquivo_nome or "extrato.ofx")[:160],
                                impressao=impressao, inicio=ext.inicio, fim=ext.fim, criado_por=usuario_nome)
    db.add(registro)
    db.flush()
    ja = set(db.scalars(select(LancamentoExtrato.fitid).where(LancamentoExtrato.conta == ext.conta)))
    # o OFX do Inter depois de a integração já ter puxado o mesmo período: a mesma entrada não conta duas vezes
    do_inter = _mesmas_do_outro_lado(db, da_integracao=True) if "inter" in _liso(ext.banco) else Counter()
    for c in ext.creditos:
        if c["fitid"] in ja:
            registro.repetidas += 1
            continue
        if do_inter[(c["data"], round(c["valor"], 2))] > 0:
            do_inter[(c["data"], round(c["valor"], 2))] -= 1
            registro.repetidas += 1
            continue
        db.add(LancamentoExtrato(extrato_id=registro.id, conta=ext.conta, **c))
        registro.entradas += 1
    db.flush()
    cruzar(db)
    return registro


# ---------------------------------------------------------------- o extrato puxado do Banco Inter (23/12)

INTER_MARCA = "inter-integracao"      # o que identifica o "arquivo" das entradas puxadas pela integração
INTER_DIAS_MAX = 400                  # um ano e um pouco por vez


def _conta_inter(db: Session) -> str:
    from . import banco_pix

    conta = banco_pix.ler_config(db, "inter")["conta"]
    return " · ".join(x for x in ("Banco Inter", f"conta {conta}" if conta else "", "pela integração") if x)


def _mesmas_do_outro_lado(db: Session, da_integracao: bool) -> Counter:
    """Quantas entradas de cada (dia, valor) o outro caminho do Inter já trouxe: o OFX do Inter e a integração mostram
    a mesma conta com identificadores diferentes, então a repetição é vista pelo dia e pelo valor."""
    X, L = ExtratoImportado, LancamentoExtrato
    marca = X.arquivo_nome == INTER_MARCA
    onde = marca if da_integracao else (~marca & func.lower(func.coalesce(X.banco, "")).like("%inter%"))
    return Counter((dia, round(valor, 2)) for dia, valor in db.execute(
        select(L.data, L.valor).join(X, X.id == L.extrato_id).where(onde)))


def importar_do_inter(db: Session, inicio: date, fim: date, usuario_nome: str, transporte=None) -> dict:
    """Puxa as entradas da conta do Inter (a integração precisa de “Consultar extrato e saldo”), guarda as que ainda
    não estavam e refaz o cruzamento. Pode ser repetido à vontade: cada entrada conta uma vez só."""
    from . import banco_pix

    hoje = date.today()
    fim = min(fim, hoje)
    if inicio > fim:
        raise ErroOFX("O período está invertido: o primeiro dia vem depois do último.")
    if (fim - inicio).days > INTER_DIAS_MAX:
        raise ErroOFX("Puxe no máximo um ano por vez.")
    conta = _conta_inter(db)
    impressao = hashlib.sha256(f"{INTER_MARCA}:{conta}".encode()).hexdigest()
    registro = db.scalar(select(ExtratoImportado).where(ExtratoImportado.impressao == impressao))
    if registro is None:
        registro = ExtratoImportado(conta=conta, banco="Banco Inter", arquivo_nome=INTER_MARCA, impressao=impressao)
        db.add(registro)
        db.flush()
    ja = set(db.scalars(select(LancamentoExtrato.fitid).where(LancamentoExtrato.conta == conta)))
    do_ofx = _mesmas_do_outro_lado(db, da_integracao=False)
    novas = repetidas = 0
    aviso, feito_ate, dia = "", None, inicio
    while dia <= fim:
        ate = min(dia + timedelta(days=banco_pix.INTER_JANELA), fim)
        try:
            entradas = banco_pix.extrato_inter(db, dia, ate, transporte)
        except banco_pix.ErroBanco as erro:
            if feito_ate is None:
                raise ErroOFX(str(erro)) from erro
            aviso = f"Parei em {feito_ate:%d/%m/%Y}: {erro}"
            break
        for c in entradas:
            if c["fitid"] in ja:
                continue
            ja.add(c["fitid"])
            chave = (c["data"], round(c["valor"], 2))
            if do_ofx[chave] > 0:      # já veio no OFX do Inter
                do_ofx[chave] -= 1
                repetidas += 1
                continue
            db.add(LancamentoExtrato(extrato_id=registro.id, conta=conta, **c))
            novas += 1
        feito_ate, dia = ate, ate + timedelta(days=1)
    if feito_ate:
        registro.inicio = min(registro.inicio or inicio, inicio)
        registro.fim = max(registro.fim or feito_ate, feito_ate)
        registro.entradas = (registro.entradas or 0) + novas
        registro.repetidas = repetidas
        registro.criado_por, registro.criado_em = usuario_nome, datetime.now()
    db.flush()
    if novas:
        cruzar(db)
    return {"novas": novas, "repetidas": repetidas, "aviso": aviso, "inicio": inicio, "fim": feito_ate or fim,
            "registro": registro}


def puxar_inter_do_dia(db: Session, dias: int = 7) -> int:
    """O agendador: todo dia, as entradas dos últimos dias (só se a integração tiver o extrato)."""
    from . import banco_pix

    if not banco_pix.inter_tem_extrato(db):
        return 0
    try:
        return importar_do_inter(db, date.today() - timedelta(days=dias), date.today(), "MVO (automático)")["novas"]
    except ErroOFX:
        return 0


def apagar_extrato(db: Session, extrato: ExtratoImportado) -> None:
    """Tira o arquivo e as entradas que só ele trouxe; o que o MVO achou com elas é refeito (o decidido pelo
    Administrador com uma entrada dele volta a Não encontrada)."""
    ids = set(db.scalars(select(LancamentoExtrato.id).where(LancamentoExtrato.extrato_id == extrato.id)))
    for c in db.scalars(select(ConferenciaEmissao).where(ConferenciaEmissao.lancamentos.is_not(None))).all():
        if ids & set(_lista(c.lancamentos)):
            c.situacao, c.lancamentos, c.valor_extrato, c.regra = "nao_encontrada", None, None, None
            c.decidido_por = c.decidido_em = c.motivo = None
    db.execute(delete(LancamentoExtrato).where(LancamentoExtrato.extrato_id == extrato.id))
    db.delete(extrato)
    db.flush()
    cruzar(db)


# ---------------------------------------------------------------- quem é quem no extrato

def _liso(texto: str | None) -> str:
    sem = unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode()
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", sem.lower()).split())


@lru_cache(maxsize=60_000)
def _palavras_guardadas(texto: str) -> frozenset[str]:
    return frozenset(p for p in _liso(texto).split() if len(p) >= 3 and p not in COMUNS and not p.isdigit())


def _palavras(texto: str | None) -> frozenset[str]:
    return _palavras_guardadas(texto) if texto else frozenset()


def _digitos(texto: str | None) -> str:
    return re.sub(r"\D", "", texto or "")


def _lista(texto: str | None) -> list[int]:
    return [int(x) for x in (texto or "").split(",") if x.strip().isdigit()]


@dataclass
class Item:
    """Uma emissão do período, com o que identifica quem deve."""
    emissao: "Emi"
    devedor: str
    devedor_nome: str
    total: float
    dia: date
    ate: date
    nomes: list[tuple[set[str], bool]]   # cada nome possível em palavras, e se é de empresa (agência, razão social)
    documentos: list[str]          # CNPJ / CPF só com dígitos


@dataclass(slots=True)
class Lanc:
    """Uma entrada do extrato, leve (só colunas), com as palavras e os dígitos da descrição já separados."""
    id: int
    data: date
    valor: float
    nome: str | None
    memo: str | None
    conta: str
    tipo: str | None
    ignorado: bool
    palavras: frozenset[str]
    digitos: str


def _lancs(db: Session) -> list[Lanc]:
    L = LancamentoExtrato
    return [Lanc(r.id, r.data, r.valor, r.nome, r.memo, r.conta, r.tipo, bool(r.ignorado),
                 _palavras(f"{r.nome or ''} {r.memo or ''}"), _digitos(f"{r.nome or ''} {r.memo or ''}"))
            for r in db.execute(select(L.id, L.data, L.valor, L.nome, L.memo, L.conta, L.tipo, L.ignorado).order_by(L.data, L.id))]


def _texto_de(lanc) -> tuple[frozenset[str], str]:
    return (lanc.palavras, lanc.digitos) if isinstance(lanc, Lanc) else \
        (_palavras(f"{lanc.nome or ''} {lanc.memo or ''}"), _digitos(f"{lanc.nome or ''} {lanc.memo or ''}"))


def bate_nome(item: Item, lanc: LancamentoExtrato) -> bool:
    """O nome de quem deve aparece no texto da entrada: pelo menos duas palavras do nome, ou o CNPJ/CPF. Empresa com
    nome de uma palavra só que identifica ("Agência Sol" → "sol"): basta ela. Pessoa precisa de duas (nome e sobrenome),
    porque só o primeiro nome bate com muita gente."""
    texto, digitos = _texto_de(lanc)
    if any(d and d in digitos for d in item.documentos):
        return True
    for nome, empresa in item.nomes:
        comum = nome & texto
        if len(comum) >= 2 or (empresa and len(nome) == 1 and comum):
            return True
    return False


def periodo(db: Session) -> tuple[date, date]:
    """Do 1º de janeiro do ano do início até o dia anterior ao início do Financeiro."""
    inicio = fin.configuracao(db)["inicio"]
    return date(inicio.year, 1, 1), inicio - timedelta(days=1)


@dataclass(slots=True)
class Emi:
    """Só o que a conferência usa de uma emissão. Carregar as emissões inteiras do ano (com agência, cliente e
    passageiros) levava 20 a 40 s no servidor e deixava o MVO todo lento (19/12)."""
    id: int
    localizador: str | None
    origem: str | None
    destino: str | None
    companhia: str | None


_ITENS: dict = {"chave": None, "ate": 0.0, "itens": []}
_ITENS_SEGUNDOS = 90


def esquecer() -> None:
    """Esvazia o que fica guardado na memória (os testes trocam de banco)."""
    _ITENS.update(chave=None, ate=0.0, itens=[])
    _palavras_guardadas.cache_clear()


def _itens(db: Session) -> list[Item]:
    """As emissões do período, leves (só colunas). Ficam guardadas por até 90 s enquanto nada muda (quantas são, a
    última, a soma dos valores e as agências): cada decisão na tela recarrega a página, e não precisa ler tudo de novo."""
    import time

    from ..models import Cliente
    from ..models_mvo import Agencia, EmissaoPassageiro

    comeco, fim = periodo(db)
    filtro = (Emissao.status == "ativa", Emissao.data_emissao >= datetime.combine(comeco, datetime.min.time()),
              Emissao.data_emissao < datetime.combine(fim + timedelta(days=1), datetime.min.time()))
    total_sql = func.coalesce(Emissao.preco_venda, 0) + func.coalesce(Emissao.taxa_embarque, 0) + func.coalesce(Emissao.taxa_bagagem, 0)
    marca = tuple(db.execute(select(func.count(Emissao.id), func.max(Emissao.id), func.sum(total_sql),
                                    func.max(Emissao.vencimento_pagamento)).where(*filtro)).one())
    marca += tuple(db.execute(select(func.count(Agencia.id), func.max(Agencia.id))).one()) + (comeco, fim)
    if _ITENS["chave"] == marca and time.monotonic() < _ITENS["ate"]:
        return _ITENS["itens"]
    agencias = {a.id: a for a in db.execute(select(Agencia.id, Agencia.nome, Agencia.razao_social, Agencia.documento,
                                                   Agencia.tipo_negocio)).all()}
    passageiros: dict[int, list] = {}
    for emissao_id, nome, cpf in db.execute(select(EmissaoPassageiro.emissao_id, EmissaoPassageiro.nome, EmissaoPassageiro.cpf)
                                            .join(Emissao, Emissao.id == EmissaoPassageiro.emissao_id).where(*filtro)):
        passageiros.setdefault(emissao_id, []).append((nome, cpf))
    saida = []
    for r in db.execute(select(Emissao.id, Emissao.data_emissao, Emissao.preco_venda, Emissao.taxa_embarque, Emissao.taxa_bagagem,
                               Emissao.agencia_id, Emissao.cliente_nome, Emissao.localizador, Emissao.origem, Emissao.destino,
                               Emissao.companhia, Emissao.vencimento_pagamento, Cliente.nome.label("cadastro"),
                               Cliente.documento.label("cadastro_doc"))
                        .outerjoin(Cliente, Cliente.id == Emissao.cliente_id).where(*filtro)
                        .order_by(Emissao.data_emissao, Emissao.id)):
        total = round(sum(v or 0 for v in (r.preco_venda, r.taxa_embarque, r.taxa_bagagem)), 2)
        if total < 0.01:
            continue
        agencia = agencias.get(r.agencia_id) if r.agencia_id else None
        de_agencia = agencia is not None and (agencia.tipo_negocio or "B2B") != "B2C"
        empresas, pessoas, docs = [], [], []
        if agencia is not None:
            empresas += [_palavras(agencia.nome), _palavras(agencia.razao_social)]
            if len(_digitos(agencia.documento)) in (11, 14):
                docs.append(_digitos(agencia.documento))
        if de_agencia:       # as mesmas regras de fin.devedor_de
            chave, nome = f"a:{agencia.id}", agencia.nome
        else:
            nome = (r.cliente_nome or r.cadastro or (agencia.nome if agencia is not None else "") or "").strip()
            chave, nome = ("c:" + fin._liso(nome))[:180], nome or "Cliente sem nome"
            pessoas += [_palavras(r.cliente_nome), _palavras(r.cadastro)]
            if len(_digitos(r.cadastro_doc)) in (11, 14):
                docs.append(_digitos(r.cadastro_doc))
            for p_nome, p_cpf in passageiros.get(r.id, ()):     # quem pagou muitas vezes é o próprio passageiro
                pessoas.append(_palavras(p_nome))
                if len(_digitos(p_cpf)) == 11:
                    docs.append(_digitos(p_cpf))
        dia = r.data_emissao.date()
        saida.append(Item(Emi(r.id, r.localizador, r.origem, r.destino, r.companhia), chave, nome, total, dia,
                          max(dia, r.vencimento_pagamento or dia),
                          [(n, True) for n in empresas if n] + [(n, False) for n in pessoas if n], docs))
    _ITENS.update(chave=marca, ate=time.monotonic() + _ITENS_SEGUNDOS, itens=saida)
    return saida


def _janela(item: Item, lanc: LancamentoExtrato) -> bool:
    return item.dia - timedelta(days=ANTES) <= lanc.data <= item.ate + timedelta(days=DEPOIS)


def _distancia(item: Item, lanc: LancamentoExtrato) -> int:
    if lanc.data < item.dia:
        return (item.dia - lanc.data).days * 2          # pagar antes de emitir acontece, mas menos
    return max((lanc.data - item.ate).days, 0)


def _soma(alvo: float, valores: list[tuple[int, float]], tamanho_max: int) -> list[int] | None:
    """Os índices (dois ou mais, o menor grupo que aparecer) cujos valores somam exatamente `alvo`. Guarda só as somas
    que dá para alcançar sem passar do alvo, em vez de testar todas as combinações (eram até 16 mil por entrada)."""
    centavos = round(alvo * 100)
    alcance: dict[int, tuple[int, ...]] = {0: ()}
    for i, v in valores:
        c = round(v * 100)
        if c <= 0 or c >= centavos:
            continue
        for soma, grupo in list(alcance.items()):
            nova = soma + c
            if nova > centavos or len(grupo) >= tamanho_max:
                continue
            if nova not in alcance or len(alcance[nova]) > len(grupo) + 1:
                alcance[nova] = grupo + (i,)
    grupo = alcance.get(centavos)
    return list(grupo) if grupo and len(grupo) >= 2 else None


# ---------------------------------------------------------------- o cruzamento

class Indice:
    """As entradas por data (para achar as da janela de uma emissão sem olhar o ano inteiro) e por valor."""

    def __init__(self, lancs: list[LancamentoExtrato]):
        from bisect import bisect_left, bisect_right

        self._esq, self._dir = bisect_left, bisect_right
        self.lancs = sorted(lancs, key=lambda l: (l.data, l.id))
        self.datas = [l.data for l in self.lancs]
        self.por_valor: dict[int, list[LancamentoExtrato]] = {}
        self.por_palavra: dict[str, list] = {}
        self._datas_de: dict[str, list] = {}
        self.com_documento: list = []
        for l in self.lancs:
            self.por_valor.setdefault(round(l.valor * 100), []).append(l)
            palavras, digitos = _texto_de(l)
            for palavra in palavras:
                self.por_palavra.setdefault(palavra, []).append(l)
            if len(digitos) >= 11:
                self.com_documento.append(l)

    def de_quem(self, item: Item) -> list:
        """As entradas em que aparece alguma palavra do nome (ou o documento) de quem deve — as únicas que podem
        bater pelo nome. Sem isso, cada emissão olhava todas as entradas de dois meses."""
        de, ate = item.dia - timedelta(days=ANTES), item.ate + timedelta(days=DEPOIS)
        achadas: dict[int, object] = {}
        for palavra in {p for nome, _ in item.nomes for p in nome}:
            lista = self.por_palavra.get(palavra)
            if lista:      # cada lista está em ordem de data: só o trecho da janela da emissão
                datas = self._datas_de.get(palavra)
                if datas is None:
                    datas = self._datas_de[palavra] = [l.data for l in lista]
                for l in lista[self._esq(datas, de):self._dir(datas, ate)]:
                    achadas[l.id] = l
        if item.documentos:
            for l in self.com_documento:
                if de <= l.data <= ate:
                    achadas[l.id] = l
        return list(achadas.values())

    def na_janela(self, item: Item) -> list[LancamentoExtrato]:
        de, ate = item.dia - timedelta(days=ANTES), item.ate + timedelta(days=DEPOIS)
        return self.lancs[self._esq(self.datas, de):self._dir(self.datas, ate)]

    def de_valor(self, valor: float) -> list[LancamentoExtrato]:
        return self.por_valor.get(round(valor * 100), [])


def _registro(db: Session, emissao_id: int, cache: dict[int, ConferenciaEmissao]) -> ConferenciaEmissao:
    c = cache.get(emissao_id)
    if c is None:
        c = ConferenciaEmissao(emissao_id=emissao_id)
        db.add(c)
        cache[emissao_id] = c
    return c


def _brl(v: float) -> str:
    return "R$ " + f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _quem(lanc: LancamentoExtrato) -> str:
    texto = " ".join(x for x in (lanc.nome, lanc.memo) if x).strip()
    return (texto[:70] + "…") if len(texto) > 70 else (texto or "sem descrição")


def cruzar(db: Session) -> dict:
    """Refaz o que o MVO acha sozinho (as decisões do Administrador ficam). Devolve quantas de cada situação."""
    itens = _itens(db)
    db.flush()
    # "não encontrada" sem decisão nem recusa não precisa de linha: é o que vale para quem não tem registro
    db.execute(delete(ConferenciaEmissao).where(ConferenciaEmissao.situacao == "nao_encontrada",
                                                ConferenciaEmissao.decidido_por.is_(None), ConferenciaEmissao.recusados.is_(None))
               .execution_options(synchronize_session="fetch"))
    cache = {c.emissao_id: c for c in db.scalars(select(ConferenciaEmissao))}
    ids_periodo = {i.emissao.id for i in itens}
    lancs = [l for l in _lancs(db) if not l.ignorado]
    # entradas já usadas por decisões do Administrador (não entram de novo no cruzamento)
    usado: dict[int, float] = {}
    pendentes: list[Item] = []
    for item in itens:
        c = cache.get(item.emissao.id)
        if c is not None and c.decidido_por:
            for lid in _lista(c.lancamentos):
                usado[lid] = usado.get(lid, 0) + (c.valor_extrato or 0) / max(len(_lista(c.lancamentos)), 1)
            continue
        pendentes.append(item)
    livres = [l for l in lancs if usado.get(l.id, 0) < 0.01]
    recusas = {i.emissao.id: set(_lista(cache[i.emissao.id].recusados)) if i.emissao.id in cache else set() for i in pendentes}
    resultado: dict[int, tuple[str, list[int], float, str]] = {}
    tomado: set[int] = set()

    def pode(item: Item, l: LancamentoExtrato) -> bool:
        return l.id not in tomado and l.id not in recusas[item.emissao.id] and _janela(item, l)

    indice = Indice(livres)
    # 1. valor exato e nome — a entrada mais perto da data
    for item in pendentes:
        opcoes = [l for l in indice.de_valor(item.total) if pode(item, l) and bate_nome(item, l)]
        if opcoes:
            l = min(opcoes, key=lambda l: (_distancia(item, l), l.id))
            tomado.add(l.id)
            resultado[item.emissao.id] = ("encontrada", [l.id], item.total,
                                          f"Valor e nome batem: {_quem(l)} em {l.data:%d/%m}, {_brl(l.valor)}")
    # 2. uma entrada de quem deve que paga várias emissões dele
    por_devedor: dict[str, list[Item]] = {}
    for item in pendentes:
        if item.emissao.id not in resultado:
            por_devedor.setdefault(item.devedor, []).append(item)
    por_palavra: dict[str, set[str]] = {}      # palavra do nome → devedores (para não olhar todos a cada entrada)
    por_documento: dict[str, set[str]] = {}
    for devedor, lista in por_devedor.items():
        for i in lista:
            for nome, _ in i.nomes:
                for palavra in nome:
                    por_palavra.setdefault(palavra, set()).add(devedor)
            for d in i.documentos:
                por_documento.setdefault(d, set()).add(devedor)
    for l in livres:
        if l.id in tomado:
            continue
        texto, digitos = _texto_de(l)
        possiveis = set().union(*(por_palavra.get(p, set()) for p in texto)) if texto else set()
        possiveis |= set().union(*(v for d, v in por_documento.items() if d in digitos)) if digitos else set()
        for devedor in sorted(possiveis):
            lista = por_devedor[devedor]
            candidatos = [i for i in lista if i.emissao.id not in resultado and pode(i, l) and i.total < l.valor + 0.005
                          and bate_nome(i, l)]
            if len(candidatos) < 2:
                continue
            candidatos.sort(key=lambda i: (_distancia(i, l), i.emissao.id))
            candidatos = candidatos[:MAX_GRUPO]
            grupo = _soma(l.valor, [(n, i.total) for n, i in enumerate(candidatos)], len(candidatos))
            if grupo:
                tomado.add(l.id)
                for n in grupo:
                    i = candidatos[n]
                    resultado[i.emissao.id] = ("encontrada", [l.id], i.total,
                                               f"Num Pix só, com mais {len(grupo) - 1} emiss{'ões' if len(grupo) > 2 else 'ão'}: "
                                               f"{_quem(l)} em {l.data:%d/%m}, {_brl(l.valor)}")
                break
    # 3. uma emissão paga em mais de uma entrada de quem deve
    for item in pendentes:
        if item.emissao.id in resultado:
            continue
        partes = [l for l in indice.de_quem(item) if l.valor < item.total and pode(item, l) and bate_nome(item, l)]
        partes.sort(key=lambda l: (_distancia(item, l), l.id))
        partes = partes[:MAX_PARTES + 4]
        grupo = _soma(item.total, [(n, l.valor) for n, l in enumerate(partes)], MAX_PARTES)
        if grupo:
            escolhidas = [partes[n] for n in grupo]
            tomado.update(l.id for l in escolhidas)
            resultado[item.emissao.id] = ("encontrada", [l.id for l in escolhidas], item.total,
                                          f"Pago em {len(escolhidas)} entradas de {_quem(escolhidas[0])}: "
                                          + ", ".join(f"{l.data:%d/%m} {_brl(l.valor)}" for l in escolhidas))
    # 4. só o valor: a única entrada possível para a única emissão possível
    sobra = [i for i in pendentes if i.emissao.id not in resultado]
    por_lanc: dict[int, list[Item]] = {}
    opcoes_de: dict[int, list[LancamentoExtrato]] = {}
    for item in sobra:
        opcoes_de[item.emissao.id] = [l for l in indice.de_valor(item.total) if pode(item, l)]
        for l in opcoes_de[item.emissao.id]:
            por_lanc.setdefault(l.id, []).append(item)
    for item in sobra:
        opcoes = opcoes_de[item.emissao.id]
        if len(opcoes) == 1 and len(por_lanc[opcoes[0].id]) == 1 and opcoes[0].id not in tomado:
            l = opcoes[0]
            tomado.add(l.id)
            resultado[item.emissao.id] = ("provavel", [l.id], item.total,
                                          f"Só o valor bate: {_quem(l)} em {l.data:%d/%m}, {_brl(l.valor)} (o nome não aparece)")
    # gravar
    contagem = {s: 0 for s in SITUACOES_CONFERENCIA}
    agora = datetime.now()
    for item in itens:
        c = cache.get(item.emissao.id)
        if c is not None and c.decidido_por:
            contagem[c.situacao] = contagem.get(c.situacao, 0) + 1
            continue
        situacao, ids, valor, regra = resultado.get(item.emissao.id, ("nao_encontrada", [], None, None))
        contagem[situacao] += 1
        if c is None and situacao == "nao_encontrada":
            continue
        novo = (situacao, ",".join(map(str, ids)) or None, valor, regra)
        if c is None:
            c = _registro(db, item.emissao.id, cache)
        elif (c.situacao, c.lancamentos, c.valor_extrato, c.regra) == novo:
            continue      # nada mudou: não regrava (eram milhares de linhas regravadas a cada decisão)
        c.situacao, c.lancamentos, c.valor_extrato, c.regra = novo
        c.atualizado_em = agora
    # emissões que saíram do período (mudou o início, foi cancelada) e não foram decididas: saem da conferência
    for emissao_id, c in list(cache.items()):
        if emissao_id not in ids_periodo and not c.decidido_por:
            db.delete(c)
    db.flush()
    return contagem


# ---------------------------------------------------------------- o que o Administrador decide

def _conferencia(db: Session, emissao_id: int) -> ConferenciaEmissao:
    c = db.scalar(select(ConferenciaEmissao).where(ConferenciaEmissao.emissao_id == emissao_id))
    comeco, fim = periodo(db)
    e = db.get(Emissao, emissao_id)
    if e is None or not (comeco <= e.data_emissao.date() <= fim):
        raise ErroMVO("Esta emissão não está no período da conferência.")
    if c is None:
        c = ConferenciaEmissao(emissao_id=emissao_id)
        db.add(c)
        db.flush()
    return c


def _decidir(c: ConferenciaEmissao, situacao: str, usuario_nome: str, motivo: str | None = None) -> None:
    c.situacao, c.decidido_por, c.decidido_em, c.atualizado_em = situacao, usuario_nome, datetime.now(), datetime.now()
    c.motivo = motivo


def confirmar(db: Session, emissao_id: int, usuario_nome: str) -> ConferenciaEmissao:
    """"É este pagamento": a sugestão do MVO (Encontrada ou Para confirmar) passa a ser decisão do Administrador."""
    c = _conferencia(db, emissao_id)
    if not c.lancamentos:
        raise ErroMVO("Esta emissão não tem entrada do extrato para confirmar.")
    _decidir(c, "encontrada", usuario_nome)
    db.flush()
    return c


def recusar(db: Session, emissao_id: int, usuario_nome: str) -> ConferenciaEmissao:
    """"Não é este": a entrada sugerida não vale para esta emissão; o MVO procura de novo sem ela."""
    c = _conferencia(db, emissao_id)
    recusados = set(_lista(c.recusados)) | set(_lista(c.lancamentos))
    c.recusados = ",".join(map(str, sorted(recusados)))[:400] or None
    c.situacao, c.lancamentos, c.valor_extrato, c.regra = "nao_encontrada", None, None, None
    c.decidido_por = c.decidido_em = c.motivo = None
    db.flush()
    cruzar(db)
    return c


def vincular(db: Session, emissao_id: int, lancamentos: list[int], usuario_nome: str) -> ConferenciaEmissao:
    """O Administrador escolhe a entrada (ou as entradas) que paga a emissão."""
    c = _conferencia(db, emissao_id)
    achados = db.scalars(select(LancamentoExtrato).where(LancamentoExtrato.id.in_(lancamentos or [0]))).all()
    if not achados:
        raise ErroMVO("Escolha a entrada do extrato que paga esta emissão.")
    e = db.get(Emissao, emissao_id)
    c.lancamentos = ",".join(str(l.id) for l in achados)
    c.valor_extrato = round(min(sum(l.valor for l in achados), e.total or 0), 2)
    c.regra = "Escolhida pelo Administrador: " + ", ".join(f"{_quem(l)} em {l.data:%d/%m}, {_brl(l.valor)}" for l in achados)
    _decidir(c, "encontrada", usuario_nome)
    db.flush()
    cruzar(db)
    return c


def paga_por_outro_meio(db: Session, emissao_id: int, usuario_nome: str, motivo: str) -> ConferenciaEmissao:
    motivo = " ".join((motivo or "").split())
    if len(motivo) < 3:
        raise ErroMVO("Escreva como foi pago (dinheiro, cartão, outra conta…).")
    c = _conferencia(db, emissao_id)
    tinha_entrada = bool(c.lancamentos)     # se soltou uma entrada, ela pode pagar outra emissão
    c.lancamentos, c.valor_extrato, c.regra = None, None, None
    _decidir(c, "paga_manual", usuario_nome, motivo[:300])
    db.flush()
    if tinha_entrada:
        cruzar(db)
    return c


def mandar_para_a_receber(db: Session, emissao_id: int, usuario_nome: str) -> ConferenciaEmissao:
    """A emissão passa a ser dívida do devedor em A receber (vencida desde o vencimento dela)."""
    c = _conferencia(db, emissao_id)
    tinha_entrada = bool(c.lancamentos)     # se soltou uma entrada, ela pode pagar outra emissão
    c.lancamentos, c.valor_extrato, c.regra = None, None, None
    _decidir(c, "a_receber", usuario_nome, "Não encontrada no extrato")
    db.flush()
    if tinha_entrada:
        cruzar(db)
    return c


def desfazer(db: Session, emissao_id: int) -> ConferenciaEmissao:
    """Volta a emissão para o MVO decidir de novo (desfaz a decisão do Administrador)."""
    c = _conferencia(db, emissao_id)
    c.decidido_por = c.decidido_em = c.motivo = None
    c.situacao, c.lancamentos, c.valor_extrato, c.regra = "nao_encontrada", None, None, None
    db.flush()
    cruzar(db)
    return c


def ignorar_entrada(db: Session, lancamento_id: int, ignorar: bool = True) -> None:
    """Uma entrada que não é de emissão (repasse de cartão, transferência entre contas) sai das sugestões."""
    l = db.get(LancamentoExtrato, lancamento_id)
    if l is None:
        raise ErroMVO("Entrada não encontrada.")
    l.ignorado = ignorar
    db.flush()
    cruzar(db)


def mandadas_para_a_receber(db: Session) -> list[int]:
    """As emissões de antes do início que o Administrador mandou para A receber (entram como dívida)."""
    return list(db.scalars(select(ConferenciaEmissao.emissao_id).where(ConferenciaEmissao.situacao == "a_receber")))


# ---------------------------------------------------------------- a tela

@dataclass
class Linha:
    item: Item
    conf: object | None            # as colunas de ConferenciaEmissao
    lancamentos: list[Lanc]
    sugestoes: list[Lanc]

    @property
    def situacao(self) -> str:
        return self.conf.situacao if self.conf else "nao_encontrada"

    @property
    def situacao_nome(self) -> str:
        return SITUACOES_CONFERENCIA.get(self.situacao, self.situacao)

    @property
    def decidida(self) -> bool:
        return bool(self.conf and self.conf.decidido_por)


def painel(db: Session) -> dict:
    """Tudo o que a tela mostra: os extratos, os totais, os meses e as emissões com a situação de cada uma."""
    comeco, fim = periodo(db)
    itens = _itens(db)
    C = ConferenciaEmissao     # só as colunas (são milhares de linhas a cada abertura da tela)
    confs = {c.emissao_id: c for c in db.execute(select(C.emissao_id, C.situacao, C.lancamentos, C.regra, C.recusados,
                                                         C.decidido_por, C.decidido_em, C.motivo))}
    lancs = {l.id: l for l in _lancs(db)}
    usados: set[int] = set()
    for c in confs.values():
        if c.situacao in ("encontrada", "provavel"):
            usados.update(_lista(c.lancamentos))
    livres = [l for l in lancs.values() if l.id not in usados and not l.ignorado]
    indice = Indice(livres)
    linhas = []
    for item in itens:
        c = confs.get(item.emissao.id)
        ligados = [lancs[i] for i in _lista(c.lancamentos if c else None) if i in lancs]
        linhas.append(Linha(item, c, ligados, []))
    meses: dict[int, dict] = {}
    totais = {s: {"emissoes": 0, "valor": 0.0} for s in SITUACOES_CONFERENCIA}
    for ln in linhas:
        m = meses.setdefault(ln.item.dia.month, {"mes": ln.item.dia.month, "emissoes": 0, "valor": 0.0,
                                                 **{s: 0 for s in SITUACOES_CONFERENCIA}})
        m["emissoes"] += 1
        m["valor"] = round(m["valor"] + ln.item.total, 2)
        m[ln.situacao] += 1
        totais[ln.situacao]["emissoes"] += 1
        totais[ln.situacao]["valor"] = round(totais[ln.situacao]["valor"] + ln.item.total, 2)
    conferidas = sum(totais[s]["emissoes"] for s in ("encontrada", "paga_manual", "a_receber"))
    return {"inicio": comeco, "fim": fim, "linhas": linhas, "meses": [meses[k] for k in sorted(meses)], "totais": totais,
            "emissoes": len(linhas), "valor": round(sum(ln.item.total for ln in linhas), 2), "conferidas": conferidas,
            "extratos": db.scalars(select(ExtratoImportado).order_by(ExtratoImportado.conta, ExtratoImportado.inicio)).all(),
            "livres": livres, "livres_valor": round(sum(l.valor for l in livres), 2),
            "ignoradas": [l for l in lancs.values() if l.ignorado], "tem_extrato": bool(lancs), "indice": indice}


def sugerir(p: dict, linhas: list[Linha]) -> None:
    """As entradas parecidas (até 5) para as emissões não encontradas — só das linhas que a tela vai mostrar."""
    indice = p["indice"]
    if not indice.lancs:
        return
    for ln in linhas:
        if ln.situacao != "nao_encontrada":
            continue
        item, recusados = ln.item, set(_lista(ln.conf.recusados if ln.conf else None))
        perto = [l for l in indice.na_janela(item) if l.id not in recusados
                 and (abs(l.valor - item.total) < 0.005 or bate_nome(item, l))]
        perto.sort(key=lambda l: (not bate_nome(item, l), abs(l.valor - item.total) >= 0.005, _distancia(item, l)))
        ln.sugestoes = perto[:5]


def planilha(db: Session) -> bytes:
    """A conferência em .xlsx: aba Emissões (uma linha por emissão, com a entrada do extrato) e aba Entradas sem
    emissão. Para a auditoria do ano."""
    import io

    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    p = painel(db)
    wb = Workbook()
    ws = wb.active
    ws.title = "Emissões"
    cab = ["Data da emissão", "Localizador", "Devedor", "Valor", "Situação", "Entrada no extrato (data)", "Conta",
           "Quem pagou (extrato)", "Valor da entrada", "Como foi achada / motivo", "Decidido por", "Decidido em"]
    ws.append(cab)
    for ln in p["linhas"]:
        l0 = ln.lancamentos[0] if ln.lancamentos else None
        c = ln.conf
        ws.append([ln.item.dia, ln.item.emissao.localizador or "", ln.item.devedor_nome, ln.item.total, ln.situacao_nome,
                   ", ".join(f"{l.data:%d/%m/%Y}" for l in ln.lancamentos) or None, l0.conta if l0 else "",
                   " | ".join(_quem(l) for l in ln.lancamentos), round(sum(l.valor for l in ln.lancamentos), 2) if l0 else None,
                   (c.motivo or c.regra or "") if c else "", (c.decidido_por or "MVO") if c else "",
                   c.decidido_em if c and c.decidido_em else None])
    ws2 = wb.create_sheet("Entradas sem emissão")
    ws2.append(["Data", "Conta", "Valor", "Tipo", "Descrição", "Situação"])
    for l in p["livres"] + p["ignoradas"]:
        ws2.append([l.data, l.conta, l.valor, l.tipo or "", " ".join(x for x in (l.nome, l.memo) if x),
                    "Não é de emissão" if l.ignorado else "Sem emissão"])
    ws3 = wb.create_sheet("Extratos")
    ws3.append(["Conta", "Arquivo", "De", "Até", "Entradas novas", "Repetidas", "Importado por", "Em"])
    for x in p["extratos"]:
        ws3.append([x.conta, x.arquivo_nome, x.inicio, x.fim, x.entradas, x.repetidas, x.criado_por or "", x.criado_em])
    for folha in (ws, ws2, ws3):
        for cel in folha[1]:
            cel.font = Font(name="Arial", bold=True, color="FFFFFF")
            cel.fill = PatternFill("solid", fgColor="1F3A7A")
        for linha in folha.iter_rows(min_row=2):
            for cel in linha:
                cel.font = Font(name="Arial")
                if isinstance(cel.value, (date, datetime)):
                    cel.number_format = "DD/MM/YYYY HH:MM" if isinstance(cel.value, datetime) else "DD/MM/YYYY"
                elif isinstance(cel.value, float):
                    cel.number_format = 'R$ #,##0.00'
        for i, _ in enumerate(folha[1], start=1):
            folha.column_dimensions[get_column_letter(i)].width = 18
        folha.freeze_panes = "A2"
    ws.column_dimensions["C"].width = ws.column_dimensions["H"].width = ws.column_dimensions["J"].width = 40
    ws2.column_dimensions["E"].width = 60
    saida = io.BytesIO()
    wb.save(saida)
    return saida.getvalue()
