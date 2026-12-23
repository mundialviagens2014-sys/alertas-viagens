"""Financeiro: o que as agências e os clientes finais ainda devem das emissões, e a baixa pelo comprovante.

Decisões do dono (17/12/2026):
- Agência paga em até 1 dia útil; cliente final, no prazo combinado (o vencimento é mudado à mão na emissão).
- Entram como pendentes as emissões de dezembro de 2026 em diante (`configuracao`); as anteriores ficam na
  conferência do ano.
- Toda baixa tem o comprovante anexado (print, foto ou PDF). A IA lê e a baixa é AUTOMÁTICA só quando os quatro
  critérios batem: (1) quem recebeu é uma conta de recebimento cadastrada; (2) o valor fecha exatamente com uma
  emissão ou com o total em aberto; (3) é pagamento concluído, não agendamento; (4) o identificador da transação
  nunca foi usado. Se algum não bate, uma pessoa confere e confirma (qualquer pessoa da equipe pode).
- Baixa parcial vale: o valor é abatido das emissões, da que vence primeiro para a última.
- "Recebido no mês" só o Administrador vê.

A IA só lê o que está escrito no comprovante: não sabe se o dinheiro caiu. Com o Banco Inter ou a Stone ligados (banco_pix), o
MVO pergunta ao banco pelo identificador do Pix: confirmado, a baixa já fica conferida no extrato; não encontrado ou
de outro valor, vira pendência (possível comprovante falso). Sem o banco ligado, o Administrador tem a lista das
baixas para conferir no extrato, e pode desfazer qualquer uma.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from sqlalchemy import extract, func, or_, select
from sqlalchemy.orm import Session, selectinload

from ..models_mvo import Cobranca, CobrancaItem, ConferenciaEmissao, Emissao, Recebimento, RecebimentoItem
from ..servicos import gravar_estado, ler_estado
from . import banco_pix as banco
from . import cobrancas as cb
from .contas import ErroMVO
from .dias_uteis import somar_dias_uteis

INICIO_PADRAO = date(2026, 12, 1)
CHAVE_CONFIG = "financeiro:config"
TAMANHO_MAX = 8 * 1024 * 1024
MIMES = ("image/jpeg", "image/png", "image/webp", "application/pdf")
DIAS_COMPROVANTE = 60   # comprovante mais velho que isso pede conferência


# ---------------------------------------------------------------- regras

def configuracao(db: Session) -> dict:
    """{"inicio": a partir de que dia as emissões contam como a receber}."""
    try:
        bruto = json.loads(ler_estado(db, CHAVE_CONFIG) or "{}")
        inicio = date.fromisoformat(bruto.get("inicio") or "")
    except (ValueError, TypeError, AttributeError):
        inicio = INICIO_PADRAO
    return {"inicio": inicio}


def salvar_configuracao(db: Session, inicio: date | None) -> None:
    if inicio is None:
        raise ErroMVO("Informe a partir de que dia as emissões contam como a receber.")
    if inicio > date.today():
        raise ErroMVO("O início não pode ser no futuro.")
    gravar_estado(db, CHAVE_CONFIG, json.dumps({"inicio": inicio.isoformat()}))


# ---------------------------------------------------------------- quem deve o quê

def _liso(texto: str | None) -> str:
    """Sem acento, minúsculo, um espaço só: para reconhecer o mesmo nome escrito de dois jeitos."""
    sem = unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode()
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", sem.lower()).split())


def devedor_de(e: Emissao) -> tuple[str, str, str]:
    """(chave, nome, tipo) de quem deve esta emissão. Agência (B2B/B2F): a agência. Cliente final: o nome do
    cliente (o mesmo nome escrito com ou sem acento é a mesma pessoa)."""
    if e.de_agencia:
        return f"a:{e.agencia_id}", e.agencia.nome, "agencia"
    nome = (e.cliente_nome or (e.cliente.nome if e.cliente else "") or (e.agencia.nome if e.agencia_id and e.agencia else "")).strip()
    return ("c:" + _liso(nome))[:180], nome or "Cliente sem nome", "cliente"


@dataclass
class Titulo:
    """O que falta receber de uma emissão."""
    emissao: Emissao
    devedor: str
    devedor_nome: str
    tipo: str
    total: float
    pago: float
    vencimento: date
    cobranca: Cobranca | None = None      # a cobrança (link) em que a emissão está, se houver
    pela_cobranca: bool = False           # quitada porque a cobrança foi marcada como paga
    hoje: date = field(default_factory=date.today)

    @property
    def falta(self) -> float:
        return round(max(self.total - self.pago, 0), 2)

    @property
    def aberto(self) -> bool:
        return self.falta >= 0.01

    @property
    def atraso(self) -> int:
        return (self.hoje - self.vencimento).days if self.aberto and self.vencimento < self.hoje else 0

    @property
    def situacao(self) -> str:
        if not self.aberto:
            return "paga"
        if self.atraso:
            return "vencida"
        return "parcial" if self.pago >= 0.01 else "a_receber"

    @property
    def situacao_nome(self) -> str:
        return {"paga": "Paga", "vencida": "Vencida", "parcial": "Paga em parte", "a_receber": "A receber"}[self.situacao]


def vencimento_padrao(e: Emissao) -> date:
    """Sem data combinada: 1 dia útil depois da emissão."""
    return somar_dias_uteis(e.data_emissao.date(), 1)


def titulos(db: Session, hoje: date | None = None, devedor: str | None = None, so_abertos: bool = True,
            ids: list[int] | None = None) -> list[Titulo]:
    """Os títulos das emissões ativas a partir do início do Financeiro, do que vence primeiro para o último."""
    hoje = hoje or date.today()
    inicio = configuracao(db)["inicio"]
    consulta = (select(Emissao).options(selectinload(Emissao.agencia), selectinload(Emissao.cliente),
                                        selectinload(Emissao.passageiros))
                .where(Emissao.status == "ativa", or_(
                    Emissao.data_emissao >= datetime.combine(inicio, datetime.min.time()),
                    # de antes do início, as que a conferência do ano mandou para A receber (não achadas no extrato)
                    Emissao.id.in_(select(ConferenciaEmissao.emissao_id).where(ConferenciaEmissao.situacao == "a_receber")))))
    if ids is not None:
        consulta = consulta.where(Emissao.id.in_(ids or [0]))
    if devedor and devedor.startswith("a:"):
        consulta = consulta.where(Emissao.agencia_id == int(devedor[2:] or 0))
    emissoes = db.scalars(consulta).all()
    if not emissoes:
        return []
    chaves = [e.id for e in emissoes]
    pagos = dict(db.execute(select(RecebimentoItem.emissao_id, func.sum(RecebimentoItem.valor)).join(Recebimento)
                            .where(Recebimento.status == "ativo", RecebimentoItem.emissao_id.in_(chaves))
                            .group_by(RecebimentoItem.emissao_id)).all())
    cobrancas: dict[int, Cobranca] = {}
    for item, cobranca in db.execute(select(CobrancaItem, Cobranca).join(Cobranca).where(
            CobrancaItem.emissao_id.in_(chaves), Cobranca.status != "cancelada")).all():
        cobrancas[item.emissao_id] = cobranca
    saida = []
    for e in emissoes:
        total = e.total
        if total < 0.01:
            continue
        chave, nome, tipo = devedor_de(e)
        if devedor and chave != devedor:
            continue
        cobranca = cobrancas.get(e.id)
        pago = round(float(pagos.get(e.id) or 0), 2)
        pela_cobranca = cobranca is not None and cobranca.status == "paga" and pago < total - 0.005
        if pela_cobranca:
            pago = total
        vencimento = e.vencimento_pagamento or (cobranca.vencimento if cobranca is not None and cobranca.vencimento else None) \
            or vencimento_padrao(e)
        t = Titulo(e, chave, nome, tipo, total, min(pago, total), vencimento, cobranca, pela_cobranca, hoje)
        if t.aberto or not so_abertos:
            saida.append(t)
    saida.sort(key=lambda t: (t.vencimento, t.emissao.data_emissao, t.emissao.id))
    return saida


@dataclass
class Devedor:
    chave: str
    nome: str
    tipo: str                        # "agencia" ou "cliente"
    titulos: list[Titulo] = field(default_factory=list)

    @property
    def pendente(self) -> float:
        return round(sum(t.falta for t in self.titulos), 2)

    @property
    def vencido(self) -> float:
        return round(sum(t.falta for t in self.titulos if t.atraso), 2)

    @property
    def vence_hoje(self) -> float:
        return round(sum(t.falta for t in self.titulos if t.aberto and t.vencimento == t.hoje), 2)

    @property
    def mais_antigo(self) -> date | None:
        return min((t.vencimento for t in self.titulos if t.aberto), default=None)

    @property
    def atraso(self) -> int:
        return max((t.atraso for t in self.titulos), default=0)

    @property
    def tipo_nome(self) -> str:
        return "Agência" if self.tipo == "agencia" else "Cliente final"


def agrupar(lista: list[Titulo]) -> list[Devedor]:
    """Um devedor por linha: primeiro quem está há mais tempo vencido, depois quem deve mais."""
    grupos: dict[str, Devedor] = {}
    capricho = lambda n: sum(1 for c in n if c.isupper() or ord(c) > 127)   # noqa: E731
    for t in lista:
        d = grupos.setdefault(t.devedor, Devedor(t.devedor, t.devedor_nome, t.tipo))
        d.titulos.append(t)
        if capricho(t.devedor_nome) > capricho(d.nome):   # "José da Silva" e "jose da silva": fica o mais bem escrito
            d.nome = t.devedor_nome
    return sorted(grupos.values(), key=lambda d: (-d.atraso, -d.pendente, d.nome.lower()))


def resumo(lista: list[Titulo]) -> dict:
    abertos = [t for t in lista if t.aberto]
    return {"a_receber": round(sum(t.falta for t in abertos), 2),
            "vence_hoje": round(sum(t.falta for t in abertos if t.vencimento == t.hoje), 2),
            "vencido": round(sum(t.falta for t in abertos if t.atraso), 2),
            "titulos": len(abertos), "devedores": len({t.devedor for t in abertos}),
            "vencidos": len([t for t in abertos if t.atraso]),
            "hoje": len([t for t in abertos if t.vencimento == t.hoje])}


def recebido_no_mes(db: Session, ano: int, mes: int) -> dict:
    """O que entrou no mês (só o Administrador vê): as baixas por comprovante e as cobranças marcadas como pagas
    pelo link (sem contar duas vezes a cobrança que foi fechada por um comprovante)."""
    recs = db.scalars(select(Recebimento).options(selectinload(Recebimento.itens)).where(
        Recebimento.status == "ativo", extract("year", Recebimento.data) == ano,
        extract("month", Recebimento.data) == mes)).all()
    por_comprovante = round(sum(r.valor for r in recs), 2)
    com_comprovante = set(db.scalars(select(RecebimentoItem.emissao_id).join(Recebimento)
                                     .where(Recebimento.status == "ativo")))
    pelo_link = 0.0
    for c in db.scalars(select(Cobranca).options(selectinload(Cobranca.itens)).where(
            Cobranca.status == "paga", extract("year", Cobranca.pago_em) == ano,
            extract("month", Cobranca.pago_em) == mes)).all():
        if not any(i.emissao_id in com_comprovante for i in c.itens if i.emissao_id):
            pelo_link += c.pago_valor or c.valor or 0
    return {"total": round(por_comprovante + pelo_link, 2), "comprovantes": por_comprovante,
            "cobrancas": round(pelo_link, 2), "baixas": len(recs),
            "a_conferir": len([r for r in recs if r.conferido_em is None])}


def creditos(db: Session, devedor: str) -> float:
    """O que este devedor pagou a mais (a sobra dos comprovantes dele)."""
    recs = db.scalars(select(Recebimento).options(selectinload(Recebimento.itens))
                      .where(Recebimento.devedor == devedor, Recebimento.status == "ativo")).all()
    return round(sum(r.sobra for r in recs), 2)


def fora_do_periodo(db: Session) -> dict:
    """As emissões do ano anteriores ao início do Financeiro, por mês: não contam como dívida (a não ser as que a
    conferência do ano mandou para A receber); a situação de cada uma está na conferência (/financeiro/conferencia)."""
    inicio = configuracao(db)["inicio"]
    comeco = datetime(inicio.year, 1, 1)
    meses: dict[int, dict] = {}
    situacoes = dict(db.execute(select(ConferenciaEmissao.emissao_id, ConferenciaEmissao.situacao)).all())
    conferidas = 0
    # só as colunas: carregar as emissões inteiras do ano pesava em toda abertura de A receber
    for e_id, quando, *partes in db.execute(select(Emissao.id, Emissao.data_emissao, Emissao.preco_venda, Emissao.taxa_embarque,
                                                   Emissao.taxa_bagagem)
                                            .where(Emissao.status == "ativa", Emissao.data_emissao >= comeco,
                                                   Emissao.data_emissao < datetime.combine(inicio, datetime.min.time()))):
        total = round(sum(v or 0 for v in partes), 2)
        if total < 0.01:
            continue
        m = meses.setdefault(quando.month, {"mes": quando.month, "emissoes": 0, "valor": 0.0, "conferidas": 0})
        m["emissoes"] += 1
        m["valor"] = round(m["valor"] + total, 2)
        if situacoes.get(e_id) in ("encontrada", "paga_manual", "a_receber"):
            m["conferidas"] += 1
            conferidas += 1
    linhas = [meses[m] for m in sorted(meses)]
    return {"ano": inicio.year, "inicio": inicio, "meses": linhas, "emissoes": sum(m["emissoes"] for m in linhas),
            "valor": round(sum(m["valor"] for m in linhas), 2), "conferidas": conferidas}


def mudar_vencimento(db: Session, emissao: Emissao, dia: date | None) -> None:
    """O prazo combinado com quem paga. Vazio volta ao padrão (1 dia útil depois da emissão)."""
    if dia is not None and dia < emissao.data_emissao.date():
        raise ErroMVO("O vencimento não pode ser antes da emissão.")
    emissao.vencimento_pagamento = dia
    db.flush()


# ---------------------------------------------------------------- a leitura do comprovante

_N, _T, _B = {"type": "NUMBER"}, {"type": "STRING"}, {"type": "BOOLEAN"}
ESQUEMA = {"type": "OBJECT", "required": ["e_comprovante"], "properties": {
    "e_comprovante": _B, "concluido": _B, "agendamento": _B, "tipo": _T, "valor": _N, "data": _T, "hora": _T,
    "pagador": _T, "pagador_documento": _T, "recebedor": _T, "recebedor_chave": _T, "recebedor_documento": _T,
    "recebedor_banco": _T, "id_transacao": _T}}
INSTRUCOES = """Este arquivo deve ser um comprovante de pagamento (PIX, transferência, boleto ou cartão) emitido por um banco.
Devolva só o que está escrito nele; o que não der para ler, deixe de fora. Não invente.
- e_comprovante: true só se for um comprovante de pagamento de banco ou carteira digital.
- concluido: true se o comprovante diz que o pagamento foi realizado, efetivado, concluído ou enviado.
- agendamento: true se for comprovante de AGENDAMENTO, pagamento agendado, em análise, pendente ou em processamento.
- tipo: "pix", "transferencia", "boleto" ou "cartao".
- valor: o valor pago em reais, número com ponto decimal (1.340,00 = 1340.00).
- data: a data do pagamento em dd/mm/aaaa; hora: hh:mm.
- pagador: o nome de quem pagou (origem); pagador_documento: o CPF ou CNPJ de quem pagou, como aparece (pode vir com asteriscos).
- recebedor: o nome de quem recebeu (destino, favorecido); recebedor_chave: a chave PIX de quem recebeu, se aparecer;
  recebedor_documento: o CPF ou CNPJ de quem recebeu, como aparece; recebedor_banco: a instituição de quem recebeu.
- id_transacao: o identificador da transação (no PIX, o código que começa com E seguido de números e letras, "ID da
  transação" ou "End to End"); em outros casos, o número de autenticação ou de controle."""


def _data_lida(valor) -> date | None:
    try:
        return datetime.strptime(str(valor or "").strip()[:10], "%d/%m/%Y").date()
    except ValueError:
        return None


def _valor_lido(cru) -> float | None:
    """O valor que a IA devolveu, em reais. 23/12/2026: um Pix de R$ 1,00 saía como "não deu para ler o valor",
    porque o teste antigo (`valor not in (None, "", False, True)`) tratava o número 1 como `True` (em Python,
    1 == True). Verdadeiro/falso não é valor; o número 1 é."""
    if cru is None or isinstance(cru, bool):
        return None
    if isinstance(cru, str):   # a IA às vezes devolve o valor como está no comprovante: "R$ 1.250,00"
        cru = re.sub(r"[^0-9.,]", "", cru)
        cru = cru.replace(".", "").replace(",", ".") if "," in cru else cru
    try:
        valor = round(float(cru), 2)
    except (TypeError, ValueError):
        return None
    return valor if valor > 0 else None


def arrumar_leitura(bruto) -> dict:
    """O que a IA devolveu, conferido campo a campo (texto curto, valor positivo, data de verdade)."""
    if not isinstance(bruto, dict):
        return {"lido": False}
    texto = lambda k, n=120: " ".join(str(bruto.get(k) or "").split())[:n]   # noqa: E731
    valor = _valor_lido(bruto.get("valor"))
    dia = _data_lida(bruto.get("data"))
    return {"lido": True, "e_comprovante": bruto.get("e_comprovante") is not False,
            "concluido": bruto.get("concluido") is True, "agendamento": bruto.get("agendamento") is True,
            "tipo": texto("tipo", 20).lower(), "valor": valor,
            "data": dia.isoformat() if dia else None, "hora": texto("hora", 5), "pagador": texto("pagador"),
            "pagador_documento": texto("pagador_documento", 30), "recebedor": texto("recebedor"),
            "recebedor_chave": texto("recebedor_chave", 80), "recebedor_documento": texto("recebedor_documento", 30),
            "recebedor_banco": texto("recebedor_banco", 60),
            "id_transacao": re.sub(r"[^A-Za-z0-9]", "", str(bruto.get("id_transacao") or ""))[:80]}


def ler_comprovante(dados: bytes, mime: str, cliente_http=None) -> dict:
    """Manda o arquivo para a IA e devolve a leitura arrumada."""
    from .. import ia

    return arrumar_leitura(ia.gerar_json(
        [{"text": INSTRUCOES}, {"inline_data": {"mime_type": mime, "data": base64.b64encode(dados).decode()}}],
        ESQUEMA, cliente_http=cliente_http))


def conta_reconhecida(db: Session, lido: dict) -> str | None:
    """O nome da conta de recebimento cadastrada (Cobranças → Contas de recebimento) que bate com quem recebeu no
    comprovante: pela chave PIX inteira ou pelo nome do titular."""
    chave_lida = re.sub(r"[^a-z0-9@+]", "", (lido.get("recebedor_chave") or "").lower())
    digitos_lidos = re.sub(r"\D", "", (lido.get("recebedor_chave") or "") + " " + (lido.get("recebedor_documento") or ""))
    nome_lido = _liso(lido.get("recebedor"))
    for r in cb.ler_config(db)["recebedores"]:
        chave = re.sub(r"[^a-z0-9@+]", "", r.chave.lower())
        if chave and (chave == chave_lida or (chave.lstrip("+").isdigit() and len(chave) >= 11 and chave.lstrip("+")[-11:] in digitos_lidos)):
            return r.nome
        titular = _liso(r.titular)
        # o titular é guardado com até 25 letras (regra do PIX): vale o começo do nome
        if titular and len(titular) >= 6 and nome_lido and (nome_lido.startswith(titular) or titular.startswith(nome_lido)
                                                             or titular in nome_lido):
            return r.nome
    return None


# ---------------------------------------------------------------- a baixa

def _reais(v: float) -> str:
    return "R$ " + f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _marcadas(texto: str | None) -> list[int]:
    return [int(p) for p in (texto or "").split(",") if p.strip().isdigit()]


def planejar(abertos: list[Titulo], valor: float, marcadas: list[int]) -> tuple[list[tuple[Titulo, float]], bool]:
    """Como o valor é repartido: [(título, quanto)] e se o valor FECHA exatamente (critério 2). Com emissões
    marcadas, só nelas; sem marcar, o valor que é igual ao que falta de uma única emissão vai para ela; no resto,
    abate da que vence primeiro para a última."""
    alvo = [t for t in abertos if t.emissao.id in marcadas] if marcadas else list(abertos)
    total = round(sum(t.falta for t in alvo), 2)
    fecha = bool(alvo) and abs(total - valor) < 0.01
    if not marcadas and not fecha:
        iguais = [t for t in abertos if abs(t.falta - valor) < 0.01]
        if len(iguais) == 1:
            return [(iguais[0], iguais[0].falta)], True
    plano, resto = [], round(valor, 2)
    for t in alvo:
        if resto < 0.01:
            break
        parte = round(min(t.falta, resto), 2)
        plano.append((t, parte))
        resto = round(resto - parte, 2)
    return plano, fecha


SEM_VALOR = "Não deu para ler o valor."


def _falta_do_valor(abertos: list[Titulo], valor: float | None, marcadas: list[int]) -> str | None:
    """O que não bate no valor do comprovante (None = fecha exatamente com o que está em aberto)."""
    if not valor:
        return SEM_VALOR
    _, fecha = planejar(abertos, valor, marcadas)
    if fecha:
        return None
    total = round(sum(t.falta for t in (abertos if not marcadas else [t for t in abertos if t.emissao.id in marcadas])), 2)
    if valor < total:
        return f"O valor ({_reais(valor)}) é menor que o que está em aberto ({_reais(total)}): baixa parcial."
    return f"O valor ({_reais(valor)}) é maior que o que está em aberto ({_reais(total)}): sobram {_reais(valor - total)}."


def pendencias_de(db: Session, lido: dict, abertos: list[Titulo], marcadas: list[int], rec_id: int | None = None,
                  hoje: date | None = None) -> tuple[list[str], str | None]:
    """(os critérios que não bateram, a conta de recebimento reconhecida). Lista vazia = baixa automática."""
    hoje = hoje or date.today()
    faltas: list[str] = []
    if not lido.get("lido"):
        return ["A IA não conseguiu ler o comprovante: confira e preencha o valor e a data."], None
    if not lido.get("e_comprovante"):
        faltas.append("O arquivo não parece um comprovante de pagamento.")
    conta = conta_reconhecida(db, lido)
    if conta is None:
        quem = lido.get("recebedor") or "não identificado"
        faltas.append(f"Quem recebeu ({quem}) não é uma das contas de recebimento cadastradas."
                      if cb.ler_config(db)["recebedores"] else
                      "Não há conta de recebimento cadastrada (Cobranças → Contas de recebimento): sem ela não dá "
                      "para saber se o pagamento foi para a agência.")
    falta = _falta_do_valor(abertos, lido.get("valor"), marcadas)
    if falta:
        faltas.append(falta)
    if lido.get("agendamento"):
        faltas.append("É um comprovante de AGENDAMENTO (ou pagamento em análise), não de pagamento concluído.")
    elif not lido.get("concluido"):
        faltas.append("O comprovante não diz que o pagamento foi concluído.")
    identificador = lido.get("id_transacao")
    if not identificador:
        faltas.append("Não deu para ler o identificador da transação (sem ele não dá para garantir que o comprovante "
                      "não foi usado antes).")
    elif _transacao_usada(db, identificador, rec_id):
        faltas.append("O identificador desta transação já foi usado em outra baixa.")
    dia = date.fromisoformat(lido["data"]) if lido.get("data") else None
    if dia is None:
        faltas.append("Não deu para ler a data do pagamento.")
    elif dia > hoje:
        faltas.append("A data do comprovante está no futuro.")
    elif (hoje - dia).days > DIAS_COMPROVANTE:
        faltas.append(f"O comprovante tem mais de {DIAS_COMPROVANTE} dias.")
    return faltas, conta


@dataclass
class Verificacao:
    """O resultado de "Verificar comprovante": só olha, não dá baixa nem guarda nada."""
    veredito: str                       # verdadeiro | suspeito | aguardando | nao_conferido | ilegivel
    titulo: str
    explicacao: str
    lido: dict
    conta: str | None = None
    banco: "banco.Conferencia | None" = None
    avisos: list[str] = field(default_factory=list)
    usado_em: Recebimento | None = None


def verificar(db: Session, lido: dict, hoje: date | None = None) -> Verificacao:
    """Lê o que a IA achou no comprovante e pergunta ao banco da conta que recebeu se o Pix entrou mesmo."""
    hoje = hoje or date.today()
    if not lido.get("lido"):
        return Verificacao("ilegivel", "Não deu para ler", "A IA não conseguiu ler este arquivo. Tente um print mais "
                           "nítido, com o comprovante inteiro.", lido)
    avisos: list[str] = []
    if not lido.get("e_comprovante"):
        avisos.append("O arquivo não parece um comprovante de pagamento.")
    if lido.get("agendamento"):
        avisos.append("É um comprovante de AGENDAMENTO (ou em análise), não de pagamento concluído.")
    elif not lido.get("concluido"):
        avisos.append("O comprovante não diz que o pagamento foi concluído.")
    conta = conta_reconhecida(db, lido)
    if conta is None:
        avisos.append(f"Quem recebeu ({lido.get('recebedor') or 'não identificado'}) não é uma das contas de "
                      "recebimento da agência.")
    dia = date.fromisoformat(lido["data"]) if lido.get("data") else None
    if dia and dia > hoje:
        avisos.append("A data do comprovante está no futuro.")
    usado = None
    if lido.get("id_transacao"):
        usado = db.scalar(select(Recebimento).where(Recebimento.id_transacao == lido["id_transacao"],
                                                    Recebimento.status.in_(("ativo", "conferir")))
                          .order_by(Recebimento.id.desc()))
    if usado is not None:
        avisos.append(f"Este Pix já foi usado no recebimento nº {usado.numero}, de {usado.devedor_nome}.")
    conf = None
    bancos = banco.qual_conferir(db, lido, conta)
    if bancos and lido.get("tipo") in ("pix", None, ""):
        conf = banco.conferir_em(db, bancos, lido.get("id_transacao"), lido.get("valor"), dia)
    v = Verificacao("nao_conferido", "", "", lido, conta, conf, avisos, usado)
    situacao = conf.situacao if conf else "sem_banco"
    if situacao in ("nao_encontrado", "divergente"):
        v.veredito, v.titulo = "suspeito", "Não confere com o banco"
        v.explicacao = conf.texto
    elif situacao == "confirmado":
        v.veredito, v.titulo = ("suspeito", "O Pix existe, mas atenção") if avisos else ("verdadeiro", "Comprovante verdadeiro")
        v.explicacao = conf.texto
    elif situacao == "aguardando":
        v.veredito, v.titulo = "aguardando", "Aguardando a Stone"
        quando = f"de {dia:%d/%m} " if dia else ""
        v.explicacao = (f"A Stone entrega os Pix {quando}na manhã seguinte (depois das 3h) e este Pix ainda não está nos "
                        "arquivos que chegaram. Verifique de novo amanhã cedo — ou anexe no A receber, que confere "
                        "sozinho quando o arquivo chegar.")
    elif avisos and (conta is None or lido.get("agendamento") or usado is not None):
        v.veredito, v.titulo = "suspeito", "Atenção com este comprovante"
        v.explicacao = "O banco não foi consultado, mas o comprovante tem problemas (veja abaixo)."
    else:
        v.titulo = "Não conferido no banco"
        v.explicacao = (conf.texto if conf and conf.texto else
                        "Nenhum banco ligado para a conta que recebeu" + (f" ({conta})" if conta else "")
                        + ": confira no extrato. Para conferir sozinho, ligue o banco em Cobranças → Contas de "
                          "recebimento.")
    return v


def sugerir_devedores(db: Session, lido: dict, hoje: date | None = None) -> list[tuple[Devedor, int]]:
    """Quem deve, com uma nota de quanto combina com o comprovante: o nome de quem pagou parecido com o do devedor
    e o valor igual ao que ele deve. Os mais prováveis primeiro."""
    devedores = agrupar(titulos(db, hoje or date.today()))
    palavras = {p for p in re.findall(r"[a-z0-9]+", unicodedata.normalize("NFKD", lido.get("pagador") or "")
                                      .encode("ascii", "ignore").decode().lower())
                if len(p) >= 3 and p not in ("ltda", "eireli", "me", "epp", "s/a", "viagens", "turismo", "agencia")}
    valor = lido.get("valor") or 0
    notas = []
    for d in devedores:
        nome = set(re.findall(r"[a-z0-9]+", unicodedata.normalize("NFKD", d.nome).encode("ascii", "ignore")
                              .decode().lower()))
        nota = 2 * len(palavras & nome)
        if valor and abs(d.pendente - valor) < 0.01:
            nota += 3
        notas.append((d, nota))
    return sorted(notas, key=lambda x: -x[1])


def _transacao_usada(db: Session, identificador: str, rec_id: int | None) -> bool:
    """Outra baixa já usou este Pix. Vale também o identificador que só difere nas letras de mesmo desenho (l, I e 1;
    O e 0): o mesmo comprovante lido duas vezes pode sair com uma delas trocada."""
    if not identificador:
        return False
    consulta = select(Recebimento.id_transacao).where(
        func.upper(Recebimento.id_transacao).like(banco.padrao_do_id(identificador)), Recebimento.status == "ativo")
    if rec_id:
        consulta = consulta.where(Recebimento.id != rec_id)
    return any(banco.ids_iguais(identificador, outro) for outro in db.scalars(consulta))


def anexar(db: Session, usuario_nome: str, devedor: str, dados: bytes, mime: str, lido: dict,
           marcadas: list[int] | None = None, hoje: date | None = None) -> Recebimento:
    """Guarda o comprovante deste devedor. Se os quatro critérios batem, já dá a baixa; se não, fica esperando uma
    pessoa confirmar. O mesmo arquivo não entra duas vezes."""
    hoje = hoje or date.today()
    if not dados:
        raise ErroMVO("Anexe o comprovante (print, foto ou PDF).")
    if len(dados) > TAMANHO_MAX:
        raise ErroMVO("O comprovante precisa ter até 8 MB.")
    if mime not in MIMES:
        raise ErroMVO("Anexe o comprovante como imagem (print ou foto) ou PDF.")
    abertos = [t for t in titulos(db, hoje, devedor)]
    if not abertos:
        raise ErroMVO("Não há nada em aberto para este devedor.")
    marcadas = [i for i in (marcadas or []) if any(t.emissao.id == i for t in abertos)]
    impressao = hashlib.sha256(dados).hexdigest()
    repetido = db.scalar(select(Recebimento).where(Recebimento.impressao == impressao,
                                                   Recebimento.status.in_(("ativo", "conferir"))))
    if repetido is not None:
        if repetido.status == "conferir" and repetido.devedor == devedor:
            return repetido     # já estava esperando a confirmação: volta para ele
        raise ErroMVO(f"Este comprovante já foi usado (recebimento nº {repetido.numero}, de {repetido.devedor_nome}). "
                      "Anexe o comprovante deste pagamento.")
    faltas, conta = pendencias_de(db, lido, abertos, marcadas, hoje=hoje)
    conf = None
    bancos = banco.qual_conferir(db, lido, conta) if lido.get("lido") else []
    if bancos:
        conf = banco.conferir_em(db, bancos, lido.get("id_transacao"), lido.get("valor"),
                                 date.fromisoformat(lido["data"]) if lido.get("data") else None)
        if conf.confirmado and conf.valor and not lido.get("valor"):
            # a IA não leu o valor, mas o banco tem este Pix: vale o valor que entrou na conta
            lido = {**lido, "valor": round(conf.valor, 2), "valor_do_banco": True}
            faltas, conta = pendencias_de(db, lido, abertos, marcadas, hoje=hoje)
        if conf.confirmado and conta is None:   # o dinheiro está na conta do banco: quem recebeu foi a agência
            conta = banco.ler_config(db, conf.banco)["recebedor"] or conf.nome_banco
            faltas = [f for f in faltas if not f.startswith(("Quem recebeu", "Não há conta de recebimento"))]
        elif conf.situacao in ("nao_encontrado", "divergente", "erro"):
            faltas.insert(0, conf.texto)
    rec = Recebimento(devedor=devedor, devedor_nome=abertos[0].devedor_nome, valor=lido.get("valor") or 0.0,
                      data=date.fromisoformat(lido["data"]) if lido.get("data") else None, conta=conta,
                      forma={"pix": "PIX", "transferencia": "Transferência", "boleto": "Boleto",
                             "cartao": "Cartão de crédito"}.get(lido.get("tipo") or "", "PIX"),
                      arquivo=dados, mime=mime, impressao=impressao, id_transacao=lido.get("id_transacao") or None,
                      lido=json.dumps(lido, ensure_ascii=False), pendencias="\n".join(faltas) or None,
                      emissoes_marcadas=",".join(str(i) for i in marcadas)[:400] or None, criado_por=usuario_nome)
    if conf is not None:
        _guardar_conferencia(rec, conf)
    db.add(rec)
    db.flush()
    if not faltas:
        plano, _ = planejar(abertos, rec.valor, marcadas)
        _baixar(db, rec, plano, usuario_nome, "auto")
    return rec


def confirmar(db: Session, rec: Recebimento, usuario_nome: str, valor: float | None, dia: date | None,
              marcadas: list[int] | None = None, hoje: date | None = None) -> Recebimento:
    """Uma pessoa conferiu o comprovante que não passou nos critérios e confirma a baixa, com o valor e a data que
    ela viu. Pode ser parcial; o que passar do que está em aberto fica como sobra."""
    hoje = hoje or date.today()
    if rec.status != "conferir":
        raise ErroMVO("Este recebimento já foi resolvido.")
    if not valor or valor <= 0:
        raise ErroMVO("Informe o valor que está no comprovante.")
    if dia is None:
        raise ErroMVO("Informe a data do pagamento.")
    if dia > hoje:
        raise ErroMVO("A data do pagamento não pode ser no futuro.")
    if rec.id_transacao and _transacao_usada(db, rec.id_transacao, rec.id):
        raise ErroMVO("O identificador desta transação já foi usado em outra baixa: o comprovante é repetido.")
    abertos = titulos(db, hoje, rec.devedor)
    if not abertos:
        raise ErroMVO("Não há mais nada em aberto para este devedor.")
    marcadas = marcadas if marcadas is not None else _marcadas(rec.emissoes_marcadas)
    marcadas = [i for i in marcadas if any(t.emissao.id == i for t in abertos)]
    rec.valor, rec.data = round(valor, 2), dia
    plano, _ = planejar(abertos, rec.valor, marcadas)
    if not plano:
        raise ErroMVO("Marque ao menos uma emissão em aberto para receber este pagamento.")
    _baixar(db, rec, plano, usuario_nome, "confirmada")
    return rec


def _baixar(db: Session, rec: Recebimento, plano: list[tuple[Titulo, float]], usuario_nome: str, origem: str) -> None:
    for t, parte in plano:
        if parte >= 0.01:
            rec.itens.append(RecebimentoItem(emissao_id=t.emissao.id, valor=parte))
    rec.status, rec.origem = "ativo", origem
    rec.baixado_por, rec.baixado_em = usuario_nome, datetime.now()
    db.flush()
    _fechar_cobrancas(db, [t.emissao.id for t, _ in plano], rec)


def _fechar_cobrancas(db: Session, emissoes: list[int], rec: Recebimento) -> None:
    """A cobrança (link) em aberto cujas emissões ficaram todas quitadas passa a "paga": quem recebeu o link para
    de ver o pedido de pagamento."""
    for cobranca in db.scalars(select(Cobranca).options(selectinload(Cobranca.itens)).join(CobrancaItem).where(
            CobrancaItem.emissao_id.in_(emissoes or [0]), Cobranca.status == "aberta")).unique().all():
        ids = [i.emissao_id for i in cobranca.itens if i.emissao_id]
        if len(ids) != len(cobranca.itens):
            continue    # tem linha avulsa: o comprovante das emissões não quita a cobrança inteira
        abertos = {t.emissao.id for t in titulos(db, ids=ids)}
        if not abertos:
            cobranca.status = "paga"
            cobranca.pago_em = datetime.combine(rec.data or date.today(), datetime.now().time())
            cobranca.pago_valor, cobranca.pago_forma, cobranca.pago_conta = cobranca.valor, rec.forma, rec.conta
            cobranca.pago_por = f"Financeiro (recebimento {rec.numero})"[:80]
            cobranca.atualizado_em = datetime.now()
    db.flush()


def estornar(db: Session, rec: Recebimento, usuario_nome: str, motivo: str) -> None:
    """Desfaz a baixa (só o Administrador): as emissões voltam a dever. O comprovante e o motivo ficam guardados."""
    if rec.status != "ativo":
        raise ErroMVO("Só dá para desfazer uma baixa ativa.")
    motivo = " ".join((motivo or "").split())
    if len(motivo) < 5:
        raise ErroMVO("Escreva o motivo para desfazer a baixa.")
    rec.status, rec.estornado_por, rec.estornado_em, rec.motivo_estorno = "estornado", usuario_nome, datetime.now(), motivo[:500]
    marca = f"Financeiro (recebimento {rec.numero})"[:80]
    for cobranca in db.scalars(select(Cobranca).where(Cobranca.status == "paga", Cobranca.pago_por == marca)).all():
        cb.reabrir(db, cobranca)
    db.flush()


def descartar(db: Session, rec: Recebimento, usuario_nome: str) -> None:
    """O comprovante que esperava confirmação não vale (arquivo errado, outro devedor): sai da fila sem baixar nada."""
    if rec.status != "conferir":
        raise ErroMVO("Só dá para descartar um comprovante que ainda espera confirmação.")
    rec.status, rec.estornado_por, rec.estornado_em = "descartado", usuario_nome, datetime.now()
    db.flush()


def _guardar_conferencia(rec: Recebimento, conf: "banco.Conferencia") -> None:
    rec.banco_situacao, rec.banco_texto, rec.banco_em = conf.situacao, conf.texto or None, datetime.now()
    if conf.id_banco:   # o banco achou o Pix com uma letra parecida trocada: vale o identificador do banco
        rec.id_transacao = conf.id_banco[:80]
    if conf.confirmado and rec.conferido_em is None:
        rec.conferido_por, rec.conferido_em = f"{conf.nome_banco} (automático)", datetime.now()


def conferir_no_banco(db: Session, rec: Recebimento) -> "banco.Conferencia":
    """Pergunta de novo ao banco (o Pix pode demorar uns minutos para aparecer, ou o banco estava fora)."""
    if not banco.configurado(db):
        raise ErroMVO("Nenhum banco ligado (Cobranças → Contas de recebimento → Conferir os Pix no banco).")
    if not rec.id_transacao:
        raise ErroMVO("Este comprovante não tem o identificador do Pix: não dá para perguntar ao banco.")
    try:
        lido = json.loads(rec.lido or "{}")
    except ValueError:
        lido = {}
    bancos = banco.qual_conferir(db, lido, rec.conta) or banco.ligados(db)
    aviso_antigo = rec.banco_texto
    conf = banco.conferir_em(db, bancos, rec.id_transacao, rec.valor, rec.data)
    _guardar_conferencia(rec, conf)
    if rec.status == "conferir":   # troca o aviso antigo do banco nas pendências
        antigas = [p for p in (rec.pendencias or "").split("\n") if p and p != aviso_antigo]
        if conf.situacao in ("nao_encontrado", "divergente", "erro"):
            antigas.insert(0, conf.texto)
        if conf.confirmado:
            antigas = _com_o_banco_confirmado(db, rec, lido, conf, antigas)
        rec.pendencias = "\n".join(antigas) or None
    return conf


def _com_o_banco_confirmado(db: Session, rec: Recebimento, lido: dict, conf: "banco.Conferencia",
                            faltas: list[str]) -> list[str]:
    """O banco achou o Pix numa conferência repetida (igual ao que `anexar` faz na primeira): quem recebeu foi a
    agência e, se a IA não tinha lido o valor, vale o que entrou na conta. Devolve as pendências que sobram."""
    faltas = [f for f in faltas if not f.startswith(("Quem recebeu", "Não há conta de recebimento"))]
    if not rec.conta:
        rec.conta = banco.ler_config(db, conf.banco)["recebedor"] or conf.nome_banco
    if conf.valor and not rec.valor and not lido.get("valor"):
        lido = {**lido, "valor": round(conf.valor, 2), "valor_do_banco": True}
        rec.valor, rec.lido = lido["valor"], json.dumps(lido, ensure_ascii=False)
        abertos = titulos(db, None, rec.devedor)
        marcadas = [i for i in _marcadas(rec.emissoes_marcadas) if any(t.emissao.id == i for t in abertos)]
        nova = _falta_do_valor(abertos, rec.valor, marcadas) if abertos else None
        faltas = [f for f in (nova if f == SEM_VALOR else f for f in faltas) if f]
    return faltas


def reconferir_recentes(db: Session, horas: int = 24, limite: int = 6) -> int:
    """Os comprovantes das últimas horas que o banco não achou: pergunta de novo (o extrato do Inter pode demorar uns
    minutos para mostrar um Pix). Também os que o banco já confirmou mas continuam sem valor (a IA não leu): o valor
    passa a ser o que entrou na conta. Devolve quantos o banco confirmou."""
    if not banco.configurado(db):
        return 0
    desde = datetime.now() - timedelta(hours=horas)
    achados = 0
    sem_valor = ((Recebimento.banco_situacao == "confirmado") & (Recebimento.status == "conferir")
                 & (Recebimento.valor == 0))
    for rec in db.scalars(select(Recebimento).where(
            or_(Recebimento.banco_situacao == "nao_encontrado", sem_valor),
            Recebimento.status.in_(("conferir", "ativo")),
            Recebimento.criado_em >= desde, Recebimento.id_transacao.is_not(None))
            .order_by(Recebimento.id.desc()).limit(limite)):
        try:
            achados += 1 if conferir_no_banco(db, rec).confirmado else 0
        except ErroMVO:
            continue
    db.flush()
    return achados


def conferir_no_extrato(db: Session, rec: Recebimento, usuario_nome: str, conferido: bool = True) -> None:
    """O Administrador viu (ou desmarca que viu) este dinheiro no extrato do banco."""
    rec.conferido_por, rec.conferido_em = (usuario_nome, datetime.now()) if conferido else (None, None)
    db.flush()


def recebimentos(db: Session, devedor: str | None = None, status: tuple[str, ...] | None = None,
                 desde: date | None = None, limite: int = 200) -> list[Recebimento]:
    consulta = select(Recebimento).options(selectinload(Recebimento.itens).selectinload(RecebimentoItem.emissao))
    if devedor:
        consulta = consulta.where(Recebimento.devedor == devedor)
    if status:
        consulta = consulta.where(Recebimento.status.in_(status))
    if desde:
        consulta = consulta.where(Recebimento.criado_em >= datetime.combine(desde, datetime.min.time()))
    return list(db.scalars(consulta.order_by(Recebimento.criado_em.desc()).limit(limite)).all())


def a_confirmar(db: Session) -> int:
    return db.scalar(select(func.count(Recebimento.id)).where(Recebimento.status == "conferir")) or 0
