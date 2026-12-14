"""Acompanhamento das transferências de pontos entre contas: cada transferência são dois lançamentos (a saída da
origem e a entrada no destino, ligados pelo `par_id`). Aqui eles viram uma linha só, com o que saiu, o que chegou,
o valor pago para transferir e o custo que os pontos levaram."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, aliased, selectinload

from .. import busca
from ..models_mvo import Colaborador, ContaPrograma, Lancamento


@dataclass
class Transferencia:
    saida: Lancamento
    entrada: Lancamento | None

    @property
    def origem(self) -> ContaPrograma:
        return self.saida.conta

    @property
    def destino(self) -> ContaPrograma | None:
        return self.entrada.conta if self.entrada else None

    @property
    def enviados(self) -> int:
        return -self.saida.pontos

    @property
    def recebidos(self) -> int | None:
        return self.entrada.pontos if self.entrada else None

    @property
    def bonus_pct(self) -> float | None:
        """Quanto chegou a mais (100 = dobrou). Negativo: a paridade tirou pontos."""
        if not self.entrada or not self.enviados or self.recebidos == self.enviados:
            return None
        return round((self.recebidos / self.enviados - 1) * 100, 1)

    @property
    def mesmo_programa(self) -> bool:
        return bool(self.destino) and mesmo_programa(self.origem, self.destino)

    @property
    def taxa(self) -> float:
        return (self.entrada.taxa or 0.0) if self.entrada else 0.0

    @property
    def custo_levado(self) -> float | None:
        """O custo que os pontos já tinham na origem (apurado pelo custo médio) e que foi junto."""
        return self.saida.valor

    @property
    def custo_no_destino(self) -> float | None:
        return self.entrada.valor if self.entrada else None

    @property
    def milheiro_no_destino(self) -> float | None:
        return self.entrada.preco_milheiro if self.entrada else None

    @property
    def data_credito(self) -> date | None:
        return self.entrada.data_efetivacao if self.entrada else None


def _chave(programa: str | None) -> str:
    return " ".join((programa or "").lower().split())


def mesmo_programa(origem: ContaPrograma, destino: ContaPrograma) -> bool:
    """As duas contas são do mesmo programa (AAdvantage → AAdvantage, ALL Accor → ALL Accor)."""
    return bool(_chave(origem.programa)) and _chave(origem.programa) == _chave(destino.programa)


def listar(db: Session, *, programa: str = "", q: str = "", inicio: date | None = None, fim: date | None = None,
           entre: str = "", ver: str = "ativas", limite: int | None = 300) -> list[Transferencia]:
    """As transferências, da mais nova para a mais velha. `entre`: "mesmo" (contas do mesmo programa) ou "outros"
    (de um programa para outro). `programa` vale para a origem ou para o destino."""
    par, conta_par, colab_par = aliased(Lancamento), aliased(ContaPrograma), aliased(Colaborador)
    consulta = (select(Lancamento).join(ContaPrograma, Lancamento.conta_id == ContaPrograma.id).join(Colaborador)
                .outerjoin(par, par.id == Lancamento.par_id).outerjoin(conta_par, conta_par.id == par.conta_id)
                .outerjoin(colab_par, colab_par.id == conta_par.colaborador_id)
                .where(Lancamento.tipo == "transferencia_saida")
                .options(selectinload(Lancamento.conta).selectinload(ContaPrograma.colaborador)))
    if programa:
        consulta = consulta.where(or_(ContaPrograma.programa == programa, conta_par.programa == programa))
    consulta = busca.aplicar(consulta, q, [Colaborador.nome, colab_par.nome, Lancamento.observacao],
                             [Colaborador.cpf, colab_par.cpf])
    if inicio:
        consulta = consulta.where(Lancamento.data_efetivacao >= inicio)
    if fim:
        consulta = consulta.where(Lancamento.data_efetivacao <= fim)
    if ver == "ativas":
        consulta = consulta.where(Lancamento.status == "ativo")
    elif ver == "canceladas":
        consulta = consulta.where(Lancamento.status == "cancelado")
    consulta = consulta.order_by(Lancamento.data_efetivacao.desc(), Lancamento.id.desc())
    saidas = db.scalars(consulta if (entre or limite is None) else consulta.limit(limite)).unique().all()
    pares = _pares(db, [s.par_id for s in saidas if s.par_id])
    lista = [Transferencia(s, pares.get(s.par_id)) for s in saidas]
    if entre == "mesmo":
        lista = [t for t in lista if t.mesmo_programa]
    elif entre == "outros":
        lista = [t for t in lista if t.destino and not t.mesmo_programa]
    return lista if limite is None else lista[:limite]


def _pares(db: Session, ids: list[int]) -> dict[int, Lancamento]:
    if not ids:
        return {}
    return {l.id: l for l in db.scalars(
        select(Lancamento).where(Lancamento.id.in_(ids))
        .options(selectinload(Lancamento.conta).selectinload(ContaPrograma.colaborador)))}


def pares_dos_lancamentos(db: Session, lancamentos: list[Lancamento]) -> dict[int, Lancamento]:
    """{id do lançamento: a outra ponta}, para a lista de lançamentos mostrar de onde veio ou para onde foi."""
    pares = _pares(db, [l.par_id for l in lancamentos if l.par_id])
    return {l.id: pares[l.par_id] for l in lancamentos if l.par_id in pares}


def numeros(lista: list[Transferencia]) -> dict:
    ativas = [t for t in lista if t.saida.status == "ativo"]
    return {
        "quantas": len(ativas),
        "enviados": sum(t.enviados for t in ativas),
        "recebidos": sum(t.recebidos or 0 for t in ativas),
        "taxas": round(sum(t.taxa for t in ativas), 2),
        "mesmo_programa": sum(1 for t in ativas if t.mesmo_programa),
    }
