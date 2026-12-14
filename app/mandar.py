"""Mandar uma promoção para clientes escolhidos (14/12): o elo entre "achei uma viagem" e "mandei para os clientes".

De qualquer promoção (Telegram, Google Flights, site, colada à mão ou um voo achado no Voe Milhas) dá para abrir
"Mandar para clientes": aparecem quem já está na fila para ela, quem quer o mesmo destino mas não bateu em tudo (data,
saída ou valor: sugestões, com o porquê) e uma busca por qualquer cliente. Os escolhidos entram na Fila de envio, nessa
promoção, e dali saem pelos botões de sempre (WhatsApp, copiar, página do cliente).
"""
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import aeroportos
from .models import Cliente, Interesse, Match, Promocao
from .servicos import interesse_compativel, periodos_se_cruzam, preco_reais


@dataclass
class Sugestao:
    cliente: Cliente
    interesse: Interesse
    porque: str      # o que não bateu ("quer em março a abril", "sai de Recife", "até R$ 1.500")


def _por_que_nao(i: Interesse, p: Promocao) -> str | None:
    """Quer o mesmo destino, mas algo não bateu: o motivo, curto. None se nem o destino bate."""
    if not (p.destino and i.destino and aeroportos.mesmo_lugar(i.destino, p.destino)):
        return None
    motivos = []
    if p.passagem and p.origem and i.origem and not aeroportos.mesmo_lugar(i.origem, p.origem):
        motivos.append(f"sai de {aeroportos.nome_curto(i.origem) or i.origem}")
    if not periodos_se_cruzam(i.periodo_inicio, i.periodo_fim, p.data_inicio, p.data_fim):
        de = i.periodo_inicio.strftime("%d/%m") if i.periodo_inicio else "…"
        ate = i.periodo_fim.strftime("%d/%m/%Y") if i.periodo_fim else "…"
        motivos.append(f"quer viajar de {de} a {ate}")
    reais = preco_reais(p)
    if i.preco_maximo and reais is not None and reais > i.preco_maximo:
        motivos.append(f"paga até R$ {i.preco_maximo:,.0f}".replace(",", "."))
    return "; ".join(motivos) or "quer esse destino"


def sugestoes(db: Session, p: Promocao, limite: int = 30) -> list[Sugestao]:
    """Clientes ativos que querem o destino da promoção, ainda fora dela, e por que não bateram sozinhos."""
    ja = set(db.scalars(select(Match.cliente_id).where(Match.promocao_id == p.id)))
    vistos, saida = set(), []
    interesses = db.scalars(select(Interesse).join(Cliente).where(Interesse.ativo.is_(True), Cliente.ativo.is_(True))
                            .order_by(Cliente.nome)).all()
    for i in interesses:
        if i.cliente_id in ja or i.cliente_id in vistos:
            continue
        porque = "quer esse trecho" if interesse_compativel(i, p) else _por_que_nao(i, p)
        if porque:
            vistos.add(i.cliente_id)
            saida.append(Sugestao(i.cliente, i, porque))
        if len(saida) >= limite:
            break
    return saida


def adicionar(db: Session, p: Promocao, cliente_ids: list[int]) -> int:
    """Põe os clientes na fila desta promoção (quem já está não duplica). Liga ao trecho do cliente que mais combina,
    quando tem: assim a fila mostra "quer FOR → LIS". Devolve quantos entraram."""
    ja = set(db.scalars(select(Match.cliente_id).where(Match.promocao_id == p.id)))
    novos = 0
    for cid in dict.fromkeys(cliente_ids):
        if cid in ja:
            continue
        c = db.get(Cliente, cid)
        if c is None or not c.ativo:
            continue
        ativos = [i for i in c.interesses if i.ativo]
        trecho = next((i for i in ativos if interesse_compativel(i, p)), None) or \
            next((i for i in ativos if _por_que_nao(i, p)), None)
        db.add(Match(promocao_id=p.id, cliente_id=c.id, interesse_id=trecho.id if trecho else None, status="nova"))
        novos += 1
    db.flush()
    return novos


def destino_na_fila(p: Promocao) -> str:
    """Onde a promoção aparece na Fila de envio (as que esperam conferência ficam na aba de revisão)."""
    return f"/?ver=revisar#promo-{p.id}" if p.precisa_revisao else f"/#promo-{p.id}"


def promocoes_para_cliente(db: Session, cliente: Cliente, dias: int = 45, limite: int = 8) -> list[tuple[Promocao, str]]:
    """O caminho de volta (da página do cliente): promoções ativas recentes para os destinos que ele quer e que ainda
    não foram para ele, com o porquê quando não batem em tudo. As que batem em tudo vêm primeiro."""
    ativos = [i for i in cliente.interesses if i.ativo and i.destino]
    if not ativos:
        return []
    ja = set(db.scalars(select(Match.promocao_id).where(Match.cliente_id == cliente.id)))
    desde = datetime.now() - timedelta(days=dias)
    promos = db.scalars(select(Promocao).where(Promocao.status == "ativa", Promocao.coletada_em >= desde)
                        .order_by(Promocao.coletada_em.desc()).limit(400)).all()
    boas, outras = [], []
    for p in promos:
        if p.id in ja or p.precisa_revisao:
            continue
        if any(interesse_compativel(i, p) for i in ativos):
            boas.append((p, ""))
        else:
            porque = next((r for r in (_por_que_nao(i, p) for i in ativos) if r), None)
            if porque:
                outras.append((p, porque))
    return (boas + outras)[:limite]
