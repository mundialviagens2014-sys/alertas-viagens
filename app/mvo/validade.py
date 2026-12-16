"""Validade das milhas por conta (13/12/2026).

Regras do dono: milha que expira é prejuízo no caixa, então o alerta dos últimos 30 dias é forte; uma conta pode
ter vários lotes com datas diferentes; as primeiras saídas debitam as milhas mais velhas; e, se uma passagem é
cancelada, as milhas voltam com a validade original — se o lote vence antes do voo, um cancelamento perto do voo
devolve milhas já vencidas. Por isso quem emite vê quando as milhas vencem e é avisado, ao registrar, quando a
emissão usa milhas que vencem antes do voo.
"""
from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from ..models_mvo import ContaPrograma, Lancamento, LoteValidade

SAIDAS = ("emissao", "transferencia_saida", "resgate")
DIAS_ALERTA, DIAS_URGENTE = 60, 30


def restos(db: Session, conta_ids: list[int] | None = None, ignorar_emissao_id: int | None = None) -> dict[int, list[dict]]:
    """Quanto sobra de cada lote, por conta: {conta_id: [{lote, resto}]}, do que vence primeiro para o último.
    Cada saída (da data em que o lote foi registrado em diante) abate do lote que vence primeiro; a expiração
    lançada abate do lote já vencido."""
    consulta = select(LoteValidade).order_by(LoteValidade.data, LoteValidade.id)
    if conta_ids is not None:
        if not conta_ids:
            return {}
        consulta = consulta.where(LoteValidade.conta_id.in_(conta_ids))
    por_conta: dict[int, list[dict]] = {}
    for lote in db.scalars(consulta):
        por_conta.setdefault(lote.conta_id, []).append({"lote": lote, "resto": lote.pontos})
    if not por_conta:
        return {}
    saidas = db.execute(select(Lancamento.conta_id, Lancamento.tipo, Lancamento.pontos, Lancamento.data_efetivacao,
                               Lancamento.emissao_id)
                        .where(Lancamento.conta_id.in_(list(por_conta)), Lancamento.status == "ativo",
                               Lancamento.tipo.in_(SAIDAS + ("expiracao", "baixa_sobra")))
                        .order_by(Lancamento.data_efetivacao, Lancamento.id)).all()
    for conta_id, tipo, pontos, quando, emissao_id in saidas:
        if ignorar_emissao_id and emissao_id == ignorar_emissao_id:
            continue
        falta = -pontos
        for item in por_conta[conta_id]:
            lote = item["lote"]
            if falta <= 0:
                break
            if item["resto"] <= 0 or quando < lote.registrado_em:
                continue
            if tipo == "expiracao":
                if lote.data > quando:
                    continue          # expiração lançada só abate de lote já vencido
            elif lote.data < quando:
                continue              # milha vencida não é usada numa emissão
            usa = min(falta, item["resto"])
            item["resto"] -= usa
            falta -= usa
    return por_conta


def por_conta(db: Session, hoje: date | None = None, ignorar_emissao_id: int | None = None) -> dict[int, dict]:
    """Para a Disponibilidade e o formulário da emissão: o próximo vencimento de cada conta e os lotes que restam."""
    hoje = hoje or date.today()
    saida = {}
    for conta_id, itens in restos(db, None, ignorar_emissao_id).items():
        vivos = [(i["resto"], i["lote"].data) for i in itens if i["resto"] > 0 and i["lote"].data >= hoje]
        vencidos = sum(i["resto"] for i in itens if i["resto"] > 0 and i["lote"].data < hoje)
        if not vivos and not vencidos:
            continue
        info = {"lotes": [[r, d.isoformat()] for r, d in vivos], "vencidos": vencidos}
        if vivos:
            resto, quando = vivos[0]
            info.update(pontos=resto, data=quando, dias=(quando - hoje).days, urgente=(quando - hoje).days <= DIAS_URGENTE,
                        perto=(quando - hoje).days <= DIAS_ALERTA)
        saida[conta_id] = info
    return saida


def proximas(db: Session, hoje: date | None = None, dias: int = DIAS_ALERTA) -> list[dict]:
    """Lotes que vencem nos próximos dias (ou já venceram sem a expiração lançada), em contas com saldo."""
    hoje = hoje or date.today()
    todos = restos(db)
    if not todos:
        return []
    contas = {c.id: c for c in db.scalars(select(ContaPrograma).where(ContaPrograma.id.in_(list(todos)))
                                          .options(selectinload(ContaPrograma.colaborador)))}
    lista = []
    for conta_id, itens in todos.items():
        conta = contas.get(conta_id)
        if conta is None or (conta.saldo or 0) <= 0:
            continue
        for item in itens:
            lote, resto = item["lote"], min(item["resto"], conta.saldo)
            faltam = (lote.data - hoje).days
            if resto <= 0 or faltam > dias:
                continue
            lista.append({"conta": conta, "lote": lote, "data": lote.data, "dias": faltam, "pontos": resto,
                          "urgente": faltam <= DIAS_URGENTE, "vencida": faltam < 0})
    return sorted(lista, key=lambda v: v["data"])


def risco_na_emissao(lotes: list[list], pontos: int, data_voo: date | None, hoje: date | None = None) -> dict | None:
    """Das milhas que esta emissão vai debitar (as mais velhas primeiro), quantas vencem antes do voo? Se a
    passagem for cancelada depois dessa data, elas voltam vencidas. `lotes` = [[resto, 'aaaa-mm-dd'], ...]."""
    if not data_voo or not pontos or pontos <= 0:
        return None
    hoje = hoje or date.today()
    falta, em_risco, primeira = pontos, 0, None
    for resto, quando in lotes:
        quando = date.fromisoformat(quando) if isinstance(quando, str) else quando
        if falta <= 0:
            break
        if quando < hoje:
            continue
        usa = min(falta, resto)
        falta -= usa
        if quando < data_voo:
            em_risco += usa
            primeira = primeira or quando
    return {"pontos": em_risco, "data": primeira} if em_risco else None


def prejuizo(db: Session, desde: date | None = None) -> dict:
    """O custo das milhas que expiraram (lançamentos de expiração): entra como prejuízo."""
    consulta = select(func.count(Lancamento.id), func.coalesce(func.sum(-Lancamento.pontos), 0),
                      func.coalesce(func.sum(Lancamento.valor), 0)).where(Lancamento.tipo == "expiracao",
                                                                         Lancamento.status == "ativo")
    if desde:
        consulta = consulta.where(Lancamento.data_efetivacao >= desde)
    qtd, pontos, valor = db.execute(consulta).one()
    return {"qtd": qtd or 0, "pontos": int(pontos or 0), "valor": round(float(valor or 0), 2)}


def registrar_lote(db: Session, conta: ContaPrograma, pontos: int | None, quando: date | None, usuario: str | None,
                   negociacao_id: int | None = None) -> LoteValidade | None:
    if not pontos or pontos <= 0 or not quando:
        return None
    repetido = db.scalar(select(LoteValidade).where(LoteValidade.conta_id == conta.id, LoteValidade.data == quando,
                                                    LoteValidade.pontos == pontos,
                                                    LoteValidade.registrado_em >= date.today() - timedelta(days=1)))
    if repetido:
        return repetido
    lote = LoteValidade(conta_id=conta.id, pontos=pontos, data=quando, registrado_em=date.today(), usuario=usuario,
                        negociacao_id=negociacao_id)
    db.add(lote)
    db.flush()
    return lote
