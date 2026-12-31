"""Contas a pagar das negociações de milhas (13/12/2026, 2ª etapa).

Regras do dono:
- Antecipado: o valor inteiro, em até 5 dias úteis da conclusão; se a conta começar a ser usada antes, o
  pagamento integral vence no dia do primeiro uso (a emissão é liberada, com alerta de pagamento imediato).
- Após utilização: paga só o que foi usado, proporcional. Prazo curto: cada uso em 1 dia útil. 30 dias corridos:
  o que for usado até a data dos 30 dias é pago nela; o que for usado depois, em 1 dia útil após o uso.
- A emissão abate primeiro da negociação mais antiga da conta.
- Emissão cancelada depois de paga: as milhas voltam e ficam como crédito (não se pede devolução ao vendedor);
  o próximo uso consome esse crédito antes de gerar conta nova.
- Comissão da Oktoplus: inteira, devida ao fechar (não é proporcional); o mês fecha no último dia e é pago
  15 dias depois (dia 15 do mês seguinte, ou o próximo dia útil).
- Marcar como pago exige o comprovante do PIX: a IA lê o valor; se bate com o devido, baixa sozinho; se não bate,
  fica para o Administrador, que libera fazendo o ajuste da quantidade (usou menos ou mais milhas do que o
  registrado). O mesmo comprovante não vale duas vezes. Desde 31/12/2026, um comprovante paga as contas de uma
  pessoa em um programa (de uma ou várias negociações): programas diferentes, pagamentos diferentes. A Oktoplus
  recebe todas as comissões num comprovante só.
- Ajuste de saldo (o vendedor retirou milhas): só de pontos não usados; se já foram pagos, só com a devolução
  do proporcional, comprovante anexado e conferência do Administrador. Tudo fica registrado e em destaque.
"""
from __future__ import annotations

import base64
import calendar
import hashlib
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from ..busca import sem_acento
from ..models_mvo import (AjusteNegociacao, ComprovanteMilhas, ContaPrograma, Lancamento, NegociacaoMilhas,
                          PagamentoMilhas, UsoNegociacao)
from .contas import ErroMVO, lancar
from .dias_uteis import proximo_dia_util, somar_dias_corridos, somar_dias_uteis

# saídas que contam como utilização das milhas (decisão do dono): emissão, transferência e resgate de produto
# ou serviço. Expiração não é uso: é prejuízo (no após utilização, só a comissão e a consulta).
USOS = ("emissao", "transferencia_saida", "resgate")
COBRE = ("pendente", "conferir", "pago")               # contas que não foram canceladas
# Milhas usadas a mais que o negociado geram conta a pagar proporcional para os usos a partir desta data (decisão do
# dono em 31/12/2026: "vamos acertar os casos deste mês"). Antes disso, o que passava do negociado não era cobrado.
EXCEDENTE_DESDE = date(2026, 12, 1)
DIAS_ALERTA_VALIDADE = 60


# ---------------------------------------------------------------- prazos


def vencimento_comissao(conclusao: date) -> date:
    """O mês fecha no último dia e a comissão é paga 15 dias depois: dia 15 do mês seguinte (ou o próximo dia útil)."""
    ano, mes = (conclusao.year + 1, 1) if conclusao.month == 12 else (conclusao.year, conclusao.month + 1)
    return proximo_dia_util(date(ano, mes, 15))


def data_dos_30_dias(n: NegociacaoMilhas) -> date:
    return n.vencimento or somar_dias_corridos((n.concluida_em or datetime.now()).date(), 30)


def vencimento_do_uso(n: NegociacaoMilhas, data_uso: date) -> date:
    if n.modalidade == "uso_30" and data_uso <= data_dos_30_dias(n):
        return data_dos_30_dias(n)
    return somar_dias_uteis(data_uso, 1)


# ---------------------------------------------------------------- ao concluir a negociação


def ao_concluir(db: Session, n: NegociacaoMilhas, hoje: date) -> None:
    """As contas que nascem no fechamento: o antecipado inteiro e a comissão da Oktoplus."""
    existentes = {p.tipo for p in db.scalars(select(PagamentoMilhas).where(
        PagamentoMilhas.negociacao_id == n.id, PagamentoMilhas.status.in_(COBRE), PagamentoMilhas.lancamento_id.is_(None)))}
    if n.modalidade == "antecipado" and "vendedor" not in existentes and (n.valor or 0) > 0:
        db.add(PagamentoMilhas(negociacao_id=n.id, tipo="vendedor", pontos=n.capacidade, valor=round(n.valor, 2),
                               vencimento=n.vencimento or somar_dias_uteis(hoje, 5)))
    if n.comissao and "comissao" not in existentes:
        db.add(PagamentoMilhas(negociacao_id=n.id, tipo="comissao", pontos=0, valor=round(n.comissao, 2),
                               vencimento=vencimento_comissao(hoje)))
    db.flush()


def garantir(db: Session) -> None:
    """Negociações concluídas antes desta etapa: cria as contas que faltam e confere os usos."""
    com_conta = set(db.scalars(select(PagamentoMilhas.negociacao_id).distinct()))
    for n in db.scalars(select(NegociacaoMilhas).where(NegociacaoMilhas.status == "concluida",
                                                       NegociacaoMilhas.historico.is_not(True))):
        if n.id in com_conta or not n.concluida_em:
            continue
        ao_concluir(db, n, n.concluida_em.date())
        if n.conta_id and n.apos_uso and (conta := db.get(ContaPrograma, n.conta_id)):
            sincronizar_conta(db, conta)
    # validade informada na triagem antes de existirem os lotes por conta
    from ..models_mvo import LoteValidade
    from .validade import registrar_lote

    com_lote = set(db.scalars(select(LoteValidade.negociacao_id).where(LoteValidade.negociacao_id.is_not(None))))
    for n in db.scalars(select(NegociacaoMilhas).where(NegociacaoMilhas.status == "concluida",
                                                       NegociacaoMilhas.validade_data.is_not(None),
                                                       NegociacaoMilhas.conta_id.is_not(None))):
        if n.id not in com_lote and n.validade_pontos and (conta := db.get(ContaPrograma, n.conta_id)):
            lote = registrar_lote(db, conta, n.validade_pontos, n.validade_data, n.usuario, n.id)
            if lote and n.concluida_em:
                lote.registrado_em = n.concluida_em.date()


def acertar_excedentes(db: Session) -> int:
    """Uma vez só, ao subir esta versão: refaz as contas que tiveram uso desde EXCEDENTE_DESDE, para as milhas usadas
    a mais que o negociado ganharem a conta a pagar proporcional. Devolve quantas contas a pagar novas surgiram."""
    from ..servicos import gravar_estado, ler_estado

    chave = f"milhas:excedente-desde-{EXCEDENTE_DESDE.isoformat()}"
    if ler_estado(db, chave):
        return 0
    antes = db.scalar(select(func.count(PagamentoMilhas.id)).where(PagamentoMilhas.excedente.is_(True))) or 0
    ids = set(db.scalars(select(Lancamento.conta_id).where(Lancamento.status == "ativo", Lancamento.tipo.in_(USOS),
                                                           Lancamento.data_efetivacao >= EXCEDENTE_DESDE).distinct()))
    com_negociacao = set(db.scalars(select(NegociacaoMilhas.conta_id).where(NegociacaoMilhas.status == "concluida",
                                                                            NegociacaoMilhas.conta_id.is_not(None))))
    for conta_id in sorted(ids & com_negociacao):
        if (conta := db.get(ContaPrograma, conta_id)) is not None:
            sincronizar_conta(db, conta)
    gravar_estado(db, chave, "feito")
    db.flush()
    return (db.scalar(select(func.count(PagamentoMilhas.id)).where(PagamentoMilhas.excedente.is_(True))) or 0) - antes


# ---------------------------------------------------------------- usos: a emissão abate da negociação mais antiga


def sincronizar_conta(db: Session, conta: ContaPrograma) -> None:
    """Refaz os usos das negociações desta conta a partir dos lançamentos e acerta as contas a pagar pelo uso."""
    negs = db.scalars(select(NegociacaoMilhas).where(NegociacaoMilhas.conta_id == conta.id,
                                                     NegociacaoMilhas.status == "concluida",
                                                     NegociacaoMilhas.historico.is_not(True))
                      .order_by(NegociacaoMilhas.concluida_em, NegociacaoMilhas.id)).all()
    if not negs:
        return
    lancs = db.scalars(select(Lancamento).where(Lancamento.conta_id == conta.id, Lancamento.status == "ativo",
                                                Lancamento.tipo.in_(USOS))
                       .order_by(Lancamento.data_efetivacao, Lancamento.id)).all()
    restante = {n.id: n.capacidade for n in negs}
    desejado: dict[tuple[int, int], tuple[int, Lancamento]] = {}
    a_mais = _usado_alem_do_saldo(db, conta)
    extras: dict[tuple[int, int], int] = {}
    for l in lancs:
        falta = -l.pontos
        for n in negs:
            if falta <= 0:
                break
            if not n.concluida_em or l.data_efetivacao < n.concluida_em.date() or restante[n.id] <= 0:
                continue
            usa = min(falta, restante[n.id])
            desejado[(n.id, l.id)] = (usa, l)
            restante[n.id] -= usa
            falta -= usa
        # milhas a mais: o que passou do negociado E do saldo da conta entra na negociação mais recente, pelo
        # milheiro dela (o que saiu de pontos que a conta já tinha por outro caminho não é devido a ninguém)
        extra = min(falta, a_mais.get(l.id, 0))
        if extra > 0:
            valem = [n for n in negs if n.concluida_em and n.concluida_em.date() <= l.data_efetivacao]
            if valem:
                chave = (valem[-1].id, l.id)
                extras[chave] = extra
                desejado.setdefault(chave, (0, l))
    ids = [n.id for n in negs]
    atuais = {(u.negociacao_id, u.lancamento_id): u
              for u in db.scalars(select(UsoNegociacao).where(UsoNegociacao.negociacao_id.in_(ids)))}
    sobrando: list[int] = []          # entradas automáticas de milhas a mais que perderam o motivo
    for chave, uso in atuais.items():
        if chave not in desejado:
            if uso.compra_id:
                sobrando.append(uso.compra_id)
            db.delete(uso)
    for chave, (pontos, l) in desejado.items():
        uso, extra = atuais.get(chave), extras.get(chave, 0)
        if uso is None:
            db.add(UsoNegociacao(negociacao_id=chave[0], lancamento_id=l.id, emissao_id=l.emissao_id, pontos=pontos,
                                 data_uso=l.data_efetivacao, excedente=extra))
            continue
        if uso.pontos != pontos or uso.data_uso != l.data_efetivacao:
            uso.pontos, uso.data_uso, uso.emissao_id = pontos, l.data_efetivacao, l.emissao_id
        if (uso.excedente or 0) != extra:
            if uso.compra_id and extra < (uso.excedente or 0):     # diminuiu: a entrada automática é refeita
                sobrando.append(uso.compra_id)
                uso.compra_id = None
            uso.excedente = extra
    db.flush()
    for n in negs:
        if n.apos_uso:
            _acertar_pagamentos(db, n)
        else:
            _vencimento_do_antecipado(db, n)
        _acertar_excedente(db, n)
    _acertar_saldo_das_milhas_a_mais(db, conta, sobrando)


def _usado_alem_do_saldo(db: Session, conta: ContaPrograma) -> dict[int, int]:
    """Para cada uso desde EXCEDENTE_DESDE: quantos pontos ele tirou ALÉM do saldo que a conta tinha naquele momento
    (a parte que deixou a conta negativa). {id do lançamento: pontos}. A entrada lançada depois para acertar o saldo
    (à mão ou pelo MVO) não desfaz isso: o uso continua tendo sido maior do que havia."""
    saldo, saida = 0, {}
    for l in db.scalars(select(Lancamento).where(Lancamento.conta_id == conta.id, Lancamento.status == "ativo")
                        .order_by(Lancamento.data_efetivacao, Lancamento.id)):
        antes = saldo
        saldo += l.pontos or 0
        if l.tipo in USOS and l.data_efetivacao >= EXCEDENTE_DESDE and saldo < 0:
            passou = min(max(-saldo - max(-antes, 0), 0), -(l.pontos or 0))   # só o que ESTE uso deixou negativo
            if passou > 0:
                saida[l.id] = passou
    return saida


def _acertar_excedente(db: Session, n: NegociacaoMilhas) -> None:
    """Milhas usadas a mais que o negociado: cada uso com excedente tem uma conta a pagar própria, proporcional
    (pontos × o R$ por ponto da negociação). Vale para antecipado e para após utilização. Uso desfeito ou menor:
    a conta ainda não paga é cancelada ou reduzida; a paga fica."""
    usos = db.scalars(select(UsoNegociacao).where(UsoNegociacao.negociacao_id == n.id)).all()
    querido = {u.lancamento_id: u for u in usos if (u.excedente or 0) > 0}
    pags = db.scalars(select(PagamentoMilhas).where(
        PagamentoMilhas.negociacao_id == n.id, PagamentoMilhas.tipo == "vendedor",
        PagamentoMilhas.excedente.is_(True), PagamentoMilhas.status.in_(COBRE))
        .order_by(PagamentoMilhas.id)).all()
    por_lanc: dict[int, list[PagamentoMilhas]] = {}
    for p in pags:
        por_lanc.setdefault(p.lancamento_id, []).append(p)
    for lanc_id in set(por_lanc) | set(querido):
        u = querido.get(lanc_id)
        devido, feitos = (u.excedente if u else 0), por_lanc.get(lanc_id, [])
        coberto = sum(p.pontos for p in feitos)
        if devido > coberto:
            pontos = devido - coberto
            db.add(PagamentoMilhas(negociacao_id=n.id, tipo="vendedor", excedente=True, pontos=pontos,
                                   valor=round(pontos * n.por_ponto, 2), vencimento=somar_dias_uteis(u.data_uso, 1),
                                   lancamento_id=lanc_id, emissao_id=u.emissao_id))
        elif coberto > devido:
            sobra = coberto - devido
            for p in reversed([p for p in feitos if p.status == "pendente"]):
                if sobra <= 0:
                    break
                if p.pontos <= sobra:
                    sobra -= p.pontos
                    p.status = "cancelado"
                else:
                    p.pontos -= sobra
                    p.valor = round(p.pontos * n.por_ponto, 2)
                    sobra = 0
    db.flush()


_ACERTANDO_SALDO: set[int] = set()      # contas com a entrada automática em andamento (o recálculo chama de volta)


def _acertar_saldo_das_milhas_a_mais(db: Session, conta: ContaPrograma, sobrando: list[int]) -> None:
    """A conta que ficou negativa por milhas usadas a mais recebe sozinha a entrada dessas milhas, pelo milheiro da
    negociação (antes alguém lançava uma compra à mão). Se o saldo já foi acertado, nada é lançado. A entrada
    automática de um uso desfeito é cancelada."""
    from .contas import cancelar_lancamento, lancar

    if conta.id in _ACERTANDO_SALDO:
        return
    _ACERTANDO_SALDO.add(conta.id)
    try:
        for compra_id in sobrando:
            compra = db.get(Lancamento, compra_id)
            if compra is not None and compra.status == "ativo":
                cancelar_lancamento(db, compra)
                recalcular = True
            else:
                recalcular = False
            if recalcular:
                from .contas import recalcular_conta
                recalcular_conta(db, conta)
        usos = db.scalars(select(UsoNegociacao).join(NegociacaoMilhas, NegociacaoMilhas.id == UsoNegociacao.negociacao_id)
                          .where(NegociacaoMilhas.conta_id == conta.id, UsoNegociacao.excedente > 0,
                                 UsoNegociacao.compra_id.is_(None))
                          .order_by(UsoNegociacao.data_uso, UsoNegociacao.id)).all()
        for u in usos:
            falta = -(conta.saldo or 0)
            if falta <= 0:
                break
            n = db.get(NegociacaoMilhas, u.negociacao_id)
            pontos = min(u.excedente, falta)
            compra = lancar(db, conta, "compra", pontos, valor=round(pontos * n.por_ponto, 2), data_efetivacao=u.data_uso,
                            observacao=f"Milhas usadas a mais que o negociado (negociação nº {n.id}): entrada automática",
                            usuario="MVO")
            u.compra_id = compra.id
        db.flush()
    finally:
        _ACERTANDO_SALDO.discard(conta.id)


def _vencimento_do_antecipado(db: Session, n: NegociacaoMilhas) -> None:
    """Antecipado ainda não pago: os 5 dias úteis são o prazo máximo; começou a usar a conta, o valor inteiro
    vence no dia do primeiro uso. Uso desfeito: volta o prazo dos 5 dias úteis."""
    primeiro = db.scalar(select(func.min(UsoNegociacao.data_uso)).where(UsoNegociacao.negociacao_id == n.id))
    prazo = n.vencimento or somar_dias_uteis((n.concluida_em or datetime.now()).date(), 5)
    devido = min(prazo, primeiro) if primeiro else prazo
    for p in db.scalars(select(PagamentoMilhas).where(
            PagamentoMilhas.negociacao_id == n.id, PagamentoMilhas.tipo == "vendedor",
            PagamentoMilhas.status == "pendente", PagamentoMilhas.lancamento_id.is_(None),
            PagamentoMilhas.excedente.is_not(True))):
        if p.vencimento != devido:
            p.vencimento = devido
    db.flush()


def a_pagar_ao_usar(db: Session) -> dict[int, dict]:
    """Contas de compra antecipada ainda não paga: {conta_id: {valor, vendedor}}. Quem emitir nelas precisa saber
    que o pagamento integral ao vendedor passa a vencer na hora."""
    linhas = db.execute(select(NegociacaoMilhas.conta_id, NegociacaoMilhas.vendedor_nome, func.sum(PagamentoMilhas.valor))
                        .join(PagamentoMilhas, PagamentoMilhas.negociacao_id == NegociacaoMilhas.id)
                        .where(NegociacaoMilhas.modalidade == "antecipado", NegociacaoMilhas.status == "concluida",
                               NegociacaoMilhas.conta_id.is_not(None), PagamentoMilhas.tipo == "vendedor",
                               PagamentoMilhas.status == "pendente")
                        .group_by(NegociacaoMilhas.conta_id, NegociacaoMilhas.vendedor_nome)).all()
    return {conta_id: {"valor": round(float(valor or 0), 2), "vendedor": nome or "o vendedor"}
            for conta_id, nome, valor in linhas if valor}


def _acertar_pagamentos(db: Session, n: NegociacaoMilhas) -> None:
    """Após utilização: o que foi usado tem de estar coberto por contas (a pagar ou pagas). Uso novo gera conta;
    uso desfeito cancela a conta ainda não paga; a paga vira crédito para o próximo uso."""
    usos = db.scalars(select(UsoNegociacao).where(UsoNegociacao.negociacao_id == n.id)
                      .order_by(UsoNegociacao.data_uso, UsoNegociacao.id)).all()
    pags = db.scalars(select(PagamentoMilhas).where(PagamentoMilhas.negociacao_id == n.id,
                                                    PagamentoMilhas.tipo == "vendedor",
                                                    PagamentoMilhas.excedente.is_not(True),
                                                    PagamentoMilhas.status.in_(COBRE))).all()
    usados = max(sum(u.pontos for u in usos) + (n.uso_ajuste or 0), 0)
    cobertos = sum(p.pontos for p in pags)
    if usados > cobertos:
        falta = usados - cobertos
        por_lanc: dict[int, int] = {}
        for p in pags:
            if p.lancamento_id:
                por_lanc[p.lancamento_id] = por_lanc.get(p.lancamento_id, 0) + p.pontos
        for u in usos:
            if falta <= 0:
                break
            descoberto = u.pontos - por_lanc.get(u.lancamento_id, 0)
            if descoberto <= 0:
                continue
            pontos = min(descoberto, falta)
            valor = round(pontos * n.por_ponto, 2)
            if cobertos + pontos >= (n.pontos or 0) and not n.pontos_ajustados:
                # o último pedaço fecha a conta exata do valor negociado (sem sobra de centavos)
                valor = round((n.valor or 0) - sum(p.valor for p in pags), 2)
            novo = PagamentoMilhas(negociacao_id=n.id, tipo="vendedor", pontos=pontos, valor=max(valor, 0.0),
                                   vencimento=vencimento_do_uso(n, u.data_uso), lancamento_id=u.lancamento_id,
                                   emissao_id=u.emissao_id)
            db.add(novo)
            pags.append(novo)
            cobertos += pontos
            falta -= pontos
    elif cobertos > usados:
        sobra = cobertos - usados
        vivos = {u.lancamento_id for u in usos}
        pendentes = sorted((p for p in pags if p.status == "pendente" and p.pontos > 0),
                           key=lambda p: (p.lancamento_id in vivos, -(p.id or 0)))
        for p in pendentes:
            if sobra <= 0:
                break
            if p.pontos <= sobra:
                sobra -= p.pontos
                p.status = "cancelado"
            else:
                p.pontos -= sobra
                p.valor = round(p.pontos * n.por_ponto, 2)
                sobra = 0
    db.flush()


# ---------------------------------------------------------------- situação de uma negociação


@dataclass
class Situacao:
    capacidade: int = 0
    usados: int = 0
    pagos_pontos: int = 0        # pontos já pagos (ou com comprovante em conferência)
    credito_pontos: int = 0      # pagos e não usados (emissão cancelada depois de paga)
    a_usar: int = 0              # ainda não usados
    pago: float = 0.0
    a_pagar: float = 0.0         # contas pendentes (real)
    em_conferencia: float = 0.0
    futuro: float = 0.0          # o máximo que ainda pode virar conta, se tudo for usado
    pagamentos: list = field(default_factory=list)
    usos: list = field(default_factory=list)
    retiravel: int = 0           # o que dá para retirar por ajuste (não usado)
    retiravel_sem_devolucao: int = 0
    a_mais: int = 0              # milhas usadas além do negociado (pagas à parte, pelo mesmo milheiro)


def situacao(db: Session, n: NegociacaoMilhas) -> Situacao:
    s = Situacao(capacidade=n.capacidade)
    s.usos = db.scalars(select(UsoNegociacao).where(UsoNegociacao.negociacao_id == n.id)
                        .order_by(UsoNegociacao.data_uso, UsoNegociacao.id)).all()
    s.pagamentos = db.scalars(select(PagamentoMilhas).where(PagamentoMilhas.negociacao_id == n.id)
                              .order_by(PagamentoMilhas.vencimento, PagamentoMilhas.id)).all()
    s.usados = max(sum(u.pontos for u in s.usos) + (n.uso_ajuste or 0), 0)
    vendedor = [p for p in s.pagamentos if p.tipo == "vendedor" and not p.excedente]   # as do negociado
    s.a_mais = sum(u.excedente or 0 for u in s.usos)
    s.pago = round(sum(p.valor for p in s.pagamentos if p.status == "pago"), 2)
    s.a_pagar = round(sum(p.valor for p in s.pagamentos if p.status == "pendente"), 2)
    s.em_conferencia = round(sum(p.valor for p in s.pagamentos if p.status == "conferir"), 2)
    s.pagos_pontos = max(sum(p.pontos for p in vendedor if p.status in ("pago", "conferir")), 0)
    s.a_usar = max(s.capacidade - s.usados, 0)
    if n.apos_uso:
        cobertos = sum(p.pontos for p in vendedor if p.status in COBRE)
        s.credito_pontos = max(s.pagos_pontos - s.usados, 0)
        s.futuro = round(max(s.capacidade - max(s.usados, cobertos), 0) * n.por_ponto, 2)
    s.retiravel = s.a_usar
    s.retiravel_sem_devolucao = max(s.capacidade - max(s.usados, s.pagos_pontos), 0)
    return s


# ---------------------------------------------------------------- comprovante e baixa

_N, _T = {"type": "NUMBER"}, {"type": "STRING"}
ESQUEMA_COMPROVANTE = {"type": "OBJECT", "properties": {"e_comprovante": {"type": "BOOLEAN"}, "valor": _N, "data": _T,
                                                        "favorecido": _T}, "required": ["e_comprovante"]}
INSTRUCOES_COMPROVANTE = """Esta imagem deve ser um comprovante de PIX ou de transferência bancária.
Devolva: e_comprovante (true só se for mesmo um comprovante de pagamento concluído); valor: o valor pago em reais,
número com ponto decimal (1.340,00 = 1340.00); data: a data do pagamento em dd/mm/aaaa; favorecido: o nome de quem
recebeu. Não invente: o que não der para ler, deixe de fora."""


def ler_comprovante(dados: bytes, mime: str, cliente_http=None) -> tuple[float | None, date | None]:
    """O valor e a data escritos no comprovante (None quando a IA não consegue ler ou não é um comprovante)."""
    from .. import ia

    lido = ia.gerar_json([{"text": INSTRUCOES_COMPROVANTE},
                          {"inline_data": {"mime_type": mime, "data": base64.b64encode(dados).decode()}}],
                         ESQUEMA_COMPROVANTE, cliente_http=cliente_http)
    if not isinstance(lido, dict) or lido.get("e_comprovante") is False:
        return None, None
    try:
        valor = round(float(lido.get("valor")), 2) if lido.get("valor") else None
    except (TypeError, ValueError):
        valor = None
    try:
        quando = datetime.strptime(str(lido.get("data") or "").strip()[:10], "%d/%m/%Y").date()
    except ValueError:
        quando = None
    return valor, quando


def _guardar_comprovante(db: Session, dados: bytes, mime: str, esperado: float, valor_lido: float | None,
                         data_lida: date | None, usuario: str | None) -> ComprovanteMilhas:
    if not dados:
        raise ErroMVO("Anexe o print do comprovante do PIX.")
    impressao = hashlib.sha256(dados).hexdigest()
    repetido = db.scalar(select(ComprovanteMilhas.id).where(ComprovanteMilhas.impressao == impressao,
                                                            ComprovanteMilhas.status != "recusado"))
    if repetido:
        raise ErroMVO("Este comprovante já foi usado em outro pagamento. Anexe o comprovante deste pagamento.")
    comp = ComprovanteMilhas(imagem=dados, mime=mime or "image/jpeg", impressao=impressao, valor_lido=valor_lido,
                             data_lida=data_lida, valor_esperado=round(esperado, 2), enviado_por=usuario)
    db.add(comp)
    db.flush()
    return comp


def _simples(texto: str | None) -> str:
    return " ".join(sem_acento(texto or "").lower().split())


def destinatario(p: PagamentoMilhas) -> str:
    """O que cabe num comprovante só (31/12/2026): todas as comissões da Oktoplus, ou as contas da MESMA PESSOA no
    MESMO PROGRAMA, de uma ou de várias negociações. A pessoa é o CPF do vendedor; sem CPF, o nome. Programas
    diferentes da mesma pessoa são pagamentos diferentes (facilita conferir depois)."""
    if p.tipo == "comissao":
        return "oktoplus"
    n = p.negociacao
    cpf = "".join(c for c in (n.vendedor_cpf or "") if c.isdigit())
    pessoa = f"cpf:{cpf}" if cpf else f"nome:{_simples(n.vendedor_nome)}" if _simples(n.vendedor_nome) else f"n:{n.id}"
    return f"{pessoa}|{_simples(n.programa)}"


@dataclass
class Bloco:
    """As contas a pagar de uma pessoa num programa (ou as comissões da Oktoplus): um PIX, um comprovante."""
    chave: str
    contas: list

    @property
    def oktoplus(self) -> bool:
        return self.chave == "oktoplus"

    @property
    def nome(self) -> str:
        return "Oktoplus" if self.oktoplus else (self.contas[0].negociacao.vendedor_nome or "Vendedor")

    @property
    def programa(self) -> str:
        return "comissões" if self.oktoplus else (self.contas[0].negociacao.programa or "programa não informado")

    @property
    def total(self) -> float:
        return round(sum(p.valor for p in self.contas), 2)

    @property
    def mais_antiga(self) -> date:
        return min(p.vencimento for p in self.contas)

    @property
    def chaves_pix(self) -> list[str]:
        """As chaves PIX das negociações do bloco, sem repetir (escritas de outro jeito contam como a mesma)."""
        vistas, saida = set(), []
        for p in self.contas:
            chave = (p.negociacao.chave_pix or "").strip()
            marca = "".join(c for c in chave.lower() if c.isalnum())
            if chave and not self.oktoplus and marca not in vistas:
                vistas.add(marca)
                saida.append(chave)
        return saida

    @property
    def negociacoes(self) -> int:
        return len({p.negociacao_id for p in self.contas})


def blocos(pendentes: list[PagamentoMilhas]) -> list[Bloco]:
    """As contas pendentes juntas por destinatário, a mais atrasada primeiro (dentro do bloco, por vencimento)."""
    juntas: dict[str, list] = {}
    for p in pendentes:
        juntas.setdefault(destinatario(p), []).append(p)
    saida = [Bloco(chave, sorted(contas, key=lambda p: (p.vencimento, p.id))) for chave, contas in juntas.items()]
    return sorted(saida, key=lambda b: (b.mais_antiga, b.nome.lower(), b.chave))


def pagar(db: Session, pagamentos: list[PagamentoMilhas], dados: bytes, mime: str, usuario: str | None,
          valor_lido: float | None, data_lida: date | None, hoje: date | None = None) -> ComprovanteMilhas:
    """Baixa com o comprovante: se o valor lido bate com o devido, fica pago; se não, vai para o Administrador."""
    hoje = hoje or date.today()
    pagamentos = [p for p in pagamentos if p.status == "pendente"]
    if not pagamentos:
        raise ErroMVO("Marque as contas que este comprovante paga.")
    if len({destinatario(p) for p in pagamentos}) > 1:
        raise ErroMVO("Cada comprovante paga uma pessoa em um programa: marque contas de um bloco só "
                      "(as comissões da Oktoplus vão juntas, num bloco próprio).")
    total = round(sum(p.valor for p in pagamentos), 2)
    comp = _guardar_comprovante(db, dados, mime, total, valor_lido, data_lida, usuario)
    bateu = valor_lido is not None and abs(valor_lido - total) < 0.01
    comp.status = "bateu" if bateu else "conferir"
    quando = data_lida if data_lida and data_lida <= hoje and (hoje - data_lida).days <= 60 else hoje
    for p in pagamentos:
        p.comprovante_id = comp.id
        if bateu:
            p.status, p.pago_em, p.pago_por = "pago", quando, usuario
        else:
            p.status = "conferir"
    db.flush()
    return comp


def decidir_comprovante(db: Session, comp: ComprovanteMilhas, aprovar: bool, usuario: str | None,
                        observacao: str | None = None, hoje: date | None = None, valor_pago: float | None = None,
                        conta_id: int | None = None) -> None:
    """O Administrador libera (ou recusa) o pagamento cujo comprovante não bateu com o valor devido. Ao liberar,
    informa o valor realmente pago: a diferença vira o ajuste da quantidade (usou menos ou mais milhas do que o
    registrado) e fica na lista de ajustes, com o motivo."""
    if comp.status != "conferir":
        raise ErroMVO("Este comprovante já foi decidido.")
    hoje = hoje or date.today()
    observacao = " ".join((observacao or "").split())[:500]
    pags = db.scalars(select(PagamentoMilhas).where(PagamentoMilhas.comprovante_id == comp.id,
                                                    PagamentoMilhas.status == "conferir")
                      .order_by(PagamentoMilhas.id)).all()
    if aprovar:
        pago = valor_pago if valor_pago is not None else comp.valor_lido
        if pago is None or pago <= 0:
            raise ErroMVO("Informe o valor que foi pago (o que está no comprovante).")
        pago = round(pago, 2)
        devido = round(sum(p.valor for p in pags), 2)
        diferenca = round(pago - devido, 2)
        if abs(diferenca) >= 0.01 and pags:
            if len(observacao) < 5:
                raise ErroMVO("O valor pago é diferente do devido: escreva o motivo do ajuste (usou menos ou mais milhas?).")
            # com várias negociações no comprovante (bloco da pessoa), o Administrador diz em qual conta a diferença
            # entra; numa negociação só (ou na Oktoplus), vai na última, como sempre
            escolhida = next((p for p in pags if p.id == conta_id), None)
            if escolhida is None and len({p.negociacao_id for p in pags}) > 1 and pags[-1].tipo == "vendedor":
                raise ErroMVO("O comprovante paga contas de mais de uma negociação: escolha em qual conta a diferença entra.")
            ultimo = escolhida or pags[-1]
            n = ultimo.negociacao
            pontos = 0
            if ultimo.tipo == "vendedor" and n.apos_uso and n.por_ponto:
                pontos = round(diferenca / n.por_ponto)   # a quantidade que o pagamento mostra a mais ou a menos
                n.uso_ajuste = (n.uso_ajuste or 0) + pontos
                ultimo.pontos += pontos
            ultimo.valor = round(ultimo.valor + diferenca, 2)
            db.add(AjusteNegociacao(negociacao_id=n.id, tipo="pagamento", pontos=pontos, valor_devolucao=diferenca,
                                    motivo=f"Pagamento de R$ {pago:.2f} para R$ {devido:.2f} devidos: {observacao}"[:1000],
                                    status="aplicado", comprovante_id=comp.id, usuario=comp.enviado_por,
                                    decidido_por=usuario, decidido_em=datetime.now()))
        comp.valor_lido = pago
    for p in pags:
        if aprovar:
            p.status, p.pago_em, p.pago_por = "pago", comp.data_lida or hoje, comp.enviado_por
        else:
            p.status, p.comprovante_id = "pendente", None
    comp.status = "aprovado" if aprovar else "recusado"
    comp.decidido_por, comp.decidido_em = usuario, datetime.now()
    comp.observacao = observacao or None
    db.flush()
    for conta_id in {p.negociacao.conta_id for p in pags if p.negociacao.conta_id and p.negociacao.apos_uso}:
        if conta := db.get(ContaPrograma, conta_id):   # o uso é conferido de novo com o que ficou decidido
            sincronizar_conta(db, conta)


# ---------------------------------------------------------------- ajuste de saldo


def ajustar(db: Session, n: NegociacaoMilhas, pontos: int | None, motivo: str | None, usuario: str | None,
            comprovante: bytes | None = None, mime: str = "image/jpeg", valor_lido: float | None = None,
            data_lida: date | None = None) -> AjusteNegociacao:
    """Retira pontos de uma negociação concluída. Pontos não pagos: vale na hora. Pontos já pagos: só com a
    devolução do vendedor, comprovante anexado e conferência do Administrador."""
    if n.status != "concluida":
        raise ErroMVO("Só dá para ajustar o saldo de uma negociação concluída.")
    motivo = " ".join((motivo or "").split())
    if len(motivo) < 5:
        raise ErroMVO("Escreva o motivo do ajuste de saldo.")
    if not pontos or pontos <= 0:
        raise ErroMVO("Informe quantas milhas saem da negociação.")
    if n.historico:
        raise ErroMVO("Negociação do histórico da planilha: não tem saldo no estoque para ajustar.")
    aberto = db.scalar(select(AjusteNegociacao.id).where(AjusteNegociacao.negociacao_id == n.id,
                                                         AjusteNegociacao.status == "conferir"))
    if aberto:
        raise ErroMVO("Já existe um ajuste desta negociação aguardando o Administrador.")
    s = situacao(db, n)
    if pontos > s.retiravel:
        raise ErroMVO(f"Só dá para retirar o que não foi usado: {s.retiravel:,} milhas.".replace(",", "."))
    pagos = max(pontos - s.retiravel_sem_devolucao, 0)
    aj = AjusteNegociacao(negociacao_id=n.id, pontos=pontos, pontos_pagos=pagos, motivo=motivo[:1000], usuario=usuario,
                          valor_devolucao=round(pagos * n.por_ponto, 2))
    if pagos:
        if not comprovante:
            raise ErroMVO(f"{pagos:,} dessas milhas já foram pagas ao vendedor: o ajuste só vale com a devolução de "
                          f"R$ {aj.valor_devolucao:,.2f} e o comprovante anexado.".replace(",", "X").replace(".", ",").replace("X", "."))
        comp = _guardar_comprovante(db, comprovante, mime, aj.valor_devolucao, valor_lido, data_lida, usuario)
        aj.comprovante_id, aj.status = comp.id, "conferir"   # a conferência do financeiro é sempre do Administrador
        db.add(aj)
        db.flush()
        return aj
    db.add(aj)
    db.flush()
    _aplicar_ajuste(db, n, aj, usuario)
    return aj


def _aplicar_ajuste(db: Session, n: NegociacaoMilhas, aj: AjusteNegociacao, usuario: str | None) -> None:
    n.pontos_ajustados = (n.pontos_ajustados or 0) + aj.pontos
    if aj.pontos_pagos:   # a devolução recebida: desconta do que estava pago
        db.add(PagamentoMilhas(negociacao_id=n.id, tipo="vendedor", pontos=-aj.pontos_pagos, valor=-aj.valor_devolucao,
                               vencimento=date.today(), status="pago", pago_em=date.today(), pago_por=usuario,
                               comprovante_id=aj.comprovante_id))
    elif not n.apos_uso:   # antecipado ainda não pago: a conta diminui junto
        for p in db.scalars(select(PagamentoMilhas).where(PagamentoMilhas.negociacao_id == n.id,
                                                          PagamentoMilhas.tipo == "vendedor",
                                                          PagamentoMilhas.excedente.is_not(True),
                                                          PagamentoMilhas.status == "pendente")):
            p.pontos, p.valor = n.capacidade, round(n.capacidade * n.por_ponto, 2)
            if p.pontos <= 0:
                p.status = "cancelado"
    db.flush()
    aj.status = "aplicado"
    if n.conta_id and (conta := db.get(ContaPrograma, n.conta_id)):
        lanc = lancar(db, conta, "ajuste_saida", aj.pontos, usuario=usuario,
                      observacao=f"Ajuste de saldo da negociação nº {n.id}: {aj.motivo[:200]}")
        aj.lancamento_id = lanc.id
        sincronizar_conta(db, conta)
    db.flush()


def decidir_ajuste(db: Session, aj: AjusteNegociacao, aprovar: bool, usuario: str | None) -> None:
    if aj.status != "conferir":
        raise ErroMVO("Este ajuste já foi decidido.")
    aj.decidido_por, aj.decidido_em = usuario, datetime.now()
    if aj.comprovante:
        aj.comprovante.status = "aprovado" if aprovar else "recusado"
        aj.comprovante.decidido_por, aj.comprovante.decidido_em = usuario, datetime.now()
    if not aprovar:
        aj.status = "recusado"
        db.flush()
        return
    n = aj.negociacao
    if aj.pontos > situacao(db, n).retiravel:
        raise ErroMVO("As milhas deste ajuste foram usadas depois do pedido: recuse o ajuste e refaça com o que sobrou.")
    _aplicar_ajuste(db, n, aj, usuario)


# ---------------------------------------------------------------- a tela de pendências


def _fim_da_semana(hoje: date) -> date:
    return hoje + timedelta(days=6 - hoje.weekday())


def _fim_do_mes(d: date) -> date:
    return date(d.year, d.month, calendar.monthrange(d.year, d.month)[1])


def abertas(db: Session) -> list[PagamentoMilhas]:
    return db.scalars(select(PagamentoMilhas).where(PagamentoMilhas.status.in_(("pendente", "conferir")))
                      .options(selectinload(PagamentoMilhas.negociacao), selectinload(PagamentoMilhas.comprovante))
                      .order_by(PagamentoMilhas.vencimento, PagamentoMilhas.id)).all()


def a_usar(db: Session) -> tuple[float, int]:
    """O que ainda pode virar conta nas negociações após utilização, se todas as milhas forem usadas (R$, milhas)."""
    negs = db.scalars(select(NegociacaoMilhas).where(NegociacaoMilhas.status == "concluida",
                                                     NegociacaoMilhas.historico.is_not(True),
                                                     NegociacaoMilhas.modalidade.in_(("uso_curto", "uso_30")))).all()
    if not negs:
        return 0.0, 0
    ids = [n.id for n in negs]
    usados = dict(db.execute(select(UsoNegociacao.negociacao_id, func.sum(UsoNegociacao.pontos))
                             .where(UsoNegociacao.negociacao_id.in_(ids)).group_by(UsoNegociacao.negociacao_id)).all())
    cobertos = dict(db.execute(select(PagamentoMilhas.negociacao_id, func.sum(PagamentoMilhas.pontos))
                               .where(PagamentoMilhas.negociacao_id.in_(ids), PagamentoMilhas.tipo == "vendedor",
                                      PagamentoMilhas.status.in_(COBRE)).group_by(PagamentoMilhas.negociacao_id)).all())
    valor, pontos = 0.0, 0
    for n in negs:
        livres = max(n.capacidade - max(int(usados.get(n.id) or 0) + (n.uso_ajuste or 0), int(cobertos.get(n.id) or 0)), 0)
        pontos += livres
        valor += livres * n.por_ponto
    return round(valor, 2), pontos


@dataclass
class AguardandoUso:
    """Negociação após utilização com milhas ainda não usadas: não é conta a pagar ainda (só vira conta quando as
    milhas forem usadas), mas aparece em Milhas a pagar para ninguém esquecer dela."""
    negociacao: NegociacaoMilhas
    pontos: int            # milhas ainda não usadas
    valor: float           # o máximo que ainda pode virar conta, se forem todas usadas
    quando: date | None    # 30 dias: o dia em que se paga o usado até lá; prazo curto: cada uso em 1 dia útil


def aguardando_uso(db: Session) -> list[AguardandoUso]:
    negs = db.scalars(select(NegociacaoMilhas).where(NegociacaoMilhas.status == "concluida",
                                                     NegociacaoMilhas.historico.is_not(True),
                                                     NegociacaoMilhas.modalidade.in_(("uso_curto", "uso_30")))
                      .order_by(NegociacaoMilhas.concluida_em)).all()
    if not negs:
        return []
    ids = [n.id for n in negs]
    usados = dict(db.execute(select(UsoNegociacao.negociacao_id, func.sum(UsoNegociacao.pontos))
                             .where(UsoNegociacao.negociacao_id.in_(ids)).group_by(UsoNegociacao.negociacao_id)).all())
    cobertos = dict(db.execute(select(PagamentoMilhas.negociacao_id, func.sum(PagamentoMilhas.pontos))
                               .where(PagamentoMilhas.negociacao_id.in_(ids), PagamentoMilhas.tipo == "vendedor",
                                      PagamentoMilhas.status.in_(COBRE)).group_by(PagamentoMilhas.negociacao_id)).all())
    saida = []
    for n in negs:
        livres = max(n.capacidade - max(int(usados.get(n.id) or 0) + (n.uso_ajuste or 0), int(cobertos.get(n.id) or 0)), 0)
        if livres > 0:
            saida.append(AguardandoUso(negociacao=n, pontos=livres, valor=round(livres * n.por_ponto, 2),
                                       quando=data_dos_30_dias(n) if n.modalidade == "uso_30" else None))
    return saida


def numeros(db: Session, pendentes: list[PagamentoMilhas], hoje: date | None = None) -> dict:
    hoje = hoje or date.today()
    reais = [p for p in pendentes if p.status == "pendente"]

    def soma(filtro) -> dict:
        escolhidos = [p for p in reais if filtro(p)]
        return {"valor": round(sum(p.valor for p in escolhidos), 2), "qtd": len(escolhidos)}

    futuro, pontos_a_usar = a_usar(db)
    real = round(sum(p.valor for p in reais), 2)
    return {
        "real": real, "a_usar": futuro, "pontos_a_usar": pontos_a_usar, "total": round(real + futuro, 2),
        "conferir": round(sum(p.valor for p in pendentes if p.status == "conferir"), 2),
        "vencidas": soma(lambda p: p.vencimento < hoje), "hoje": soma(lambda p: p.vencimento == hoje),
        "semana": soma(lambda p: hoje <= p.vencimento <= _fim_da_semana(hoje)),
        "mes": soma(lambda p: hoje <= p.vencimento <= _fim_do_mes(hoje)),
        "comissao": soma(lambda p: p.tipo == "comissao"),
    }


def calendario(pendentes: list[PagamentoMilhas], ano: int, mes: int, hoje: date | None = None) -> list[list[dict]]:
    """As semanas do mês (segunda a domingo), com o total e as contas de cada dia."""
    hoje = hoje or date.today()
    por_dia: dict[date, list[PagamentoMilhas]] = {}
    for p in pendentes:
        if p.status == "pendente":
            por_dia.setdefault(p.vencimento, []).append(p)
    semanas = []
    for semana in calendar.Calendar(firstweekday=0).monthdatescalendar(ano, mes):
        semanas.append([{"dia": d, "do_mes": d.month == mes, "hoje": d == hoje, "passou": d < hoje,
                         "contas": por_dia.get(d, []), "total": round(sum(p.valor for p in por_dia.get(d, [])), 2)}
                        for d in semana])
    return semanas


# ---------------------------------------------------------------- validade das milhas


def validades_proximas(db: Session, hoje: date | None = None, dias: int = DIAS_ALERTA_VALIDADE) -> list[dict]:
    """Milhas que vencem nos próximos dias, por lote (ver mvo/validade.py)."""
    from .validade import proximas

    return proximas(db, hoje, dias)
