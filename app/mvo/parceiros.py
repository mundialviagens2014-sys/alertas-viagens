"""Consolidadoras e operadoras: o ciclo de fatura de cada uma e a conta corrente com a agência (26/12/2026).

Regra do dono:
- Faturado (o cliente pagou a agência por Pix, boleto, dinheiro ou faturado): a agência deve ao parceiro o total da
  emissão menos a comissão. Entra na fatura como A PAGAR.
- Cartão de crédito (do cliente, ou o da própria agência, usado para ganhar prazo): o parceiro recebe o total e deve a
  comissão à agência. Entra como A RECEBER e abate sozinho do que está a pagar na mesma fatura.
- Saldo a favor da agência: o parceiro paga por Pix.
"""
from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models_mvo import PAGAMENTOS_PARCEIRO, Emissao, FaturaParceiro, Fornecedor
from .contas import ErroMVO

SEMANA = ["segunda", "terça", "quarta", "quinta", "sexta", "sábado", "domingo"]


# ---------------------------------------------------------------- o ciclo


def ler_ciclo(tipo: str | None, dias_do_mes: str | None, dia_da_semana: str | None, vence: int | None) -> dict:
    """O ciclo como veio do formulário → os três campos do cadastro. Sem dia válido, fica sem ciclo."""
    vence = vence if vence is not None and 0 <= vence <= 120 else None
    if tipo == "semana":
        try:
            dia = int(dia_da_semana or "")
        except ValueError:
            dia = -1
        if 0 <= dia <= 6:
            return {"ciclo_tipo": "semana", "ciclo_dias": str(dia), "ciclo_vence": vence or 0}
    if tipo == "mes":
        dias = sorted({int(p) for p in (dias_do_mes or "").replace(";", ",").replace(" e ", ",").replace(" ", ",").split(",")
                       if p.strip().isdigit() and 1 <= int(p) <= 31})
        if dias:
            return {"ciclo_tipo": "mes", "ciclo_dias": ",".join(map(str, dias)), "ciclo_vence": vence or 0}
    return {"ciclo_tipo": None, "ciclo_dias": None, "ciclo_vence": None}


def _dias_do_mes(f: Fornecedor) -> list[int]:
    return [int(p) for p in (f.ciclo_dias or "").split(",") if p.isdigit()]


def _no_mes(ano: int, mes: int, dia: int) -> date:
    """O dia de fechamento naquele mês (dia 30 ou 31 num mês mais curto: o último dia)."""
    return date(ano, mes, min(dia, calendar.monthrange(ano, mes)[1]))


def fechamento_de(f: Fornecedor, dia: date) -> date | None:
    """O fechamento da fatura em que entra uma emissão feita naquele dia (o próprio dia conta)."""
    if f.ciclo_tipo == "semana" and (f.ciclo_dias or "").isdigit():
        return dia + timedelta(days=(int(f.ciclo_dias) - dia.weekday()) % 7)
    if f.ciclo_tipo == "mes" and _dias_do_mes(f):
        depois = date(dia.year + (dia.month == 12), dia.month % 12 + 1, 1)
        datas = sorted({_no_mes(a, m, d) for a, m in ((dia.year, dia.month), (depois.year, depois.month))
                        for d in _dias_do_mes(f)})
        return next(d for d in datas if d >= dia)
    return None


def inicio_de(f: Fornecedor, fechamento: date) -> date:
    """O primeiro dia do ciclo que termina naquele fechamento (o dia seguinte ao fechamento anterior)."""
    if f.ciclo_tipo == "semana":
        return fechamento - timedelta(days=6)
    antes = date(fechamento.year - (fechamento.month == 1), (fechamento.month - 2) % 12 + 1, 1)
    datas = sorted({_no_mes(a, m, d) for a, m in ((antes.year, antes.month), (fechamento.year, fechamento.month))
                    for d in _dias_do_mes(f)})
    anteriores = [d for d in datas if d < fechamento]
    return (anteriores[-1] + timedelta(days=1)) if anteriores else fechamento.replace(day=1)


def ciclo_em_palavras(f: Fornecedor) -> str:
    if f.ciclo_tipo == "semana" and (f.ciclo_dias or "").isdigit():
        quando = f"toda {SEMANA[int(f.ciclo_dias)]}"
    elif f.ciclo_tipo == "mes" and _dias_do_mes(f):
        dias = [str(d) for d in _dias_do_mes(f)]
        quando = ("no dia " if len(dias) == 1 else "nos dias ") + (" e ".join([", ".join(dias[:-1]), dias[-1]]) if len(dias) > 1 else dias[0])
    else:
        return "sem ciclo de fatura cadastrado"
    v = f.ciclo_vence or 0
    return f"fecha {quando} e vence " + (f"{v} dia{'s' if v != 1 else ''} depois" if v else "no mesmo dia")


def proxima(f: Fornecedor, dia: date | None = None) -> dict:
    """O fechamento e o vencimento da fatura em que cairia uma emissão de hoje (para o aviso da tela de emissão)."""
    fecha = fechamento_de(f, dia or date.today())
    return {"fechamento": fecha, "vencimento": fecha + timedelta(days=f.ciclo_vence or 0) if fecha else None}


# ---------------------------------------------------------------- cada emissão na conta com o parceiro


def pagamento_pelo_cliente(metodo: str | None) -> str:
    """O que vem marcado em "Como o parceiro é pago": cartão do cliente → o parceiro recebe direto; o resto, faturado."""
    return "cartao_cliente" if "cart" in (metodo or "").lower() else "faturado"


def ler_pagamento(valor: str | None, metodo: str | None) -> str:
    return valor if valor in PAGAMENTOS_PARCEIRO else pagamento_pelo_cliente(metodo)


def valor_na_fatura(e: Emissao) -> float:
    """Quanto a emissão pesa na fatura: negativo = a agência paga (total menos a comissão); positivo = recebe (comissão)."""
    comissao = e.comissao_parceiro or 0
    if (e.pagamento_parceiro or "faturado") == "faturado":
        return -round(e.total - comissao, 2)
    return round(comissao, 2)


def por_extenso(e: Emissao) -> str:
    """A frase do aviso: "a pagar R$ 1.787,00 (total menos a comissão)"."""
    v = valor_na_fatura(e)
    return (f"a pagar {_reais(-v)} (total menos a comissão)" if v < 0 else f"a receber {_reais(v)} (a comissão)")


def _reais(v: float) -> str:
    return "R$ " + f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def colocar_na_fatura(db: Session, e: Emissao) -> FaturaParceiro | None:
    """Põe a emissão na fatura aberta do ciclo dela (cria se não houver). Emissão de fatura já paga não muda de lugar.
    Chamado ao registrar e ao editar (parceiro trocado, por exemplo)."""
    atual = db.get(FaturaParceiro, e.fatura_parceiro_id) if e.fatura_parceiro_id else None
    if atual is not None and atual.status == "paga":
        return atual
    parceiro = db.get(Fornecedor, e.fornecedor_id) if e.fornecedor_id else None
    if e.forma != "pagante" or parceiro is None or not parceiro.e_parceiro or e.status != "ativa":
        e.fatura_parceiro_id = None
        return None
    if atual is not None and atual.fornecedor_id == parceiro.id:
        return atual
    dia = (e.data_emissao.date() if e.data_emissao else date.today())
    fecha = fechamento_de(parceiro, dia)
    abertas = db.scalars(select(FaturaParceiro).where(
        FaturaParceiro.fornecedor_id == parceiro.id, FaturaParceiro.status == "aberta")
        .order_by(FaturaParceiro.fechamento)).all()
    # a do próprio ciclo; se ela já foi paga (emissão lançada com atraso), a aberta seguinte; sem ciclo, a única aberta
    fatura = next((f for f in abertas if f.fechamento == fecha), None)
    if fatura is None and fecha is not None:
        paga = db.scalar(select(FaturaParceiro.id).where(
            FaturaParceiro.fornecedor_id == parceiro.id, FaturaParceiro.fechamento == fecha, FaturaParceiro.status == "paga"))
        if paga:
            fecha = fechamento_de(parceiro, max(date.today(), fecha + timedelta(days=1)))
            fatura = next((f for f in abertas if f.fechamento == fecha), None)
    if fatura is None:
        fatura = FaturaParceiro(
            fornecedor_id=parceiro.id, fechamento=fecha, inicio=inicio_de(parceiro, fecha) if fecha else None,
            vencimento=fecha + timedelta(days=parceiro.ciclo_vence or 0) if fecha else None)
        db.add(fatura)
        db.flush()
    e.fatura_parceiro_id = fatura.id
    return fatura


# ---------------------------------------------------------------- as faturas


@dataclass
class Linha:
    emissao: Emissao
    valor: float            # negativo: a pagar; positivo: a receber

    @property
    def pagamento(self) -> str:
        e = self.emissao
        if e.pagamento_parceiro == "cartao_agencia":
            return "Cartão da agência" + (f" ({e.cartao_agencia})" if e.cartao_agencia else "") + (
                f" em {e.cartao_parcelas}x" if (e.cartao_parcelas or 1) > 1 else "")
        return e.metodo_pagamento or ("Cartão de crédito" if e.pagamento_parceiro == "cartao_cliente" else "Faturado")


@dataclass
class Resumo:
    fatura: FaturaParceiro
    linhas: list[Linha]
    hoje: date

    @property
    def a_pagar(self) -> float:
        return round(-sum(l.valor for l in self.linhas if l.valor < 0), 2)

    @property
    def a_receber(self) -> float:
        return round(sum(l.valor for l in self.linhas if l.valor > 0), 2)

    @property
    def saldo(self) -> float:
        """Negativo: a agência paga ao parceiro. Positivo: o parceiro paga à agência."""
        if self.fatura.status == "paga" and self.fatura.saldo_pago is not None:
            return self.fatura.saldo_pago
        return round(self.a_receber - self.a_pagar, 2)

    @property
    def situacao(self) -> str:
        f = self.fatura
        if f.status == "paga":
            return "paga" if (f.saldo_pago or 0) <= 0 else "recebida"
        if f.vencimento and f.vencimento < self.hoje:
            return "vencida"
        if f.fechamento and f.fechamento < self.hoje:
            return "fechada"
        return "aberta"


def _linhas(db: Session, ids: list[int]) -> dict[int, list[Linha]]:
    saida: dict[int, list[Linha]] = {i: [] for i in ids}
    if ids:
        for e in db.scalars(select(Emissao).where(Emissao.fatura_parceiro_id.in_(ids), Emissao.status == "ativa")
                            .order_by(Emissao.data_emissao, Emissao.id)):
            saida[e.fatura_parceiro_id].append(Linha(e, valor_na_fatura(e)))
    return saida


def resumo(db: Session, fatura: FaturaParceiro, hoje: date | None = None) -> Resumo:
    return Resumo(fatura, _linhas(db, [fatura.id])[fatura.id], hoje or date.today())


def faturas(db: Session, pagas: bool = False, hoje: date | None = None) -> list[Resumo]:
    """As faturas em aberto (ou as pagas), com as emissões de cada uma. As abertas sem nenhuma emissão não aparecem."""
    hoje = hoje or date.today()
    lista = db.scalars(select(FaturaParceiro).where(FaturaParceiro.status == ("paga" if pagas else "aberta"))).all()
    linhas = _linhas(db, [f.id for f in lista])
    saida = [Resumo(f, linhas[f.id], hoje) for f in lista if pagas or linhas[f.id]]
    if pagas:
        return sorted(saida, key=lambda r: (r.fatura.pago_em or date.min, r.fatura.id), reverse=True)[:200]
    return sorted(saida, key=lambda r: (r.fatura.vencimento or date.max, r.fatura.fornecedor.nome.lower()))


def pagar(db: Session, fatura: FaturaParceiro, usuario_nome: str, dia: date | None, observacao: str | None) -> Resumo:
    """Fecha a conta do ciclo: a agência pagou o saldo (Pix ou boleto) ou, com saldo a favor, recebeu o Pix do parceiro."""
    if fatura.status == "paga":
        raise ErroMVO("Esta fatura já foi marcada como paga.")
    r = resumo(db, fatura)
    if not r.linhas:
        raise ErroMVO("Esta fatura não tem emissões.")
    dia = dia or date.today()
    if dia > date.today():
        raise ErroMVO("A data do pagamento não pode ser no futuro.")
    fatura.saldo_pago = r.saldo
    fatura.status, fatura.pago_em, fatura.pago_por = "paga", dia, usuario_nome
    fatura.observacao = " ".join((observacao or "").split())[:300] or None
    db.flush()
    return r


def reabrir(db: Session, fatura: FaturaParceiro) -> None:
    if fatura.status != "paga":
        raise ErroMVO("Esta fatura não está paga.")
    fatura.status, fatura.saldo_pago, fatura.pago_em, fatura.pago_por = "aberta", None, None, None
    db.flush()


def a_vencer(db: Session) -> int:
    """Para o número do menu: faturas fechadas ou vencidas esperando pagamento."""
    return sum(1 for r in faturas(db) if r.situacao in ("fechada", "vencida"))
