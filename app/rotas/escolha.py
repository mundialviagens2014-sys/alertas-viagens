"""Listas de escolha que buscam no servidor enquanto a pessoa digita (escolha.js, data-escolha-fonte).

Antes, cada formulário trazia todas as contas, colaboradores e clientes dentro da página (até 10 mil opções e 1,4 MB
na nova transferência), o que deixava as telas lentas no servidor do Render. Agora a página vem só com a opção já
escolhida e a lista pede aqui as que batem com o que foi digitado, no máximo LIMITE por vez.

Resposta: {"itens": [{valor, nome, detalhe, grupo, texto, dados}], "total": quantas batem}.
`dados` vira data-* da <option> criada no formulário (ex.: data-saldo, que o resumo da tela usa).
"""
from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from .. import busca
from ..database import get_db
from ..models import Cliente, Usuario
from ..models_mvo import Colaborador, ContaPrograma
from ..mvo.contas import formatar_cpf, formatar_pontos
from ..web import exigir, exigir_uma

rotas = APIRouter()
pode_ver = exigir("milhas_ver")
pode_clientes = exigir_uma("emitir", "alertas", "milhas_operar")
LIMITE = 60


def _ids(texto: str) -> list[int]:
    return [int(p) for p in (texto or "").split(",") if p.strip().isdigit()][:50]


def _resposta(itens: list[dict], total: int) -> dict:
    return {"itens": itens, "total": total}


def item_conta(c: ContaPrograma) -> dict:
    pontos = formatar_pontos(c.saldo or 0)
    return {"valor": str(c.id), "nome": c.colaborador.nome, "grupo": c.programa,
            "detalhe": f"{pontos} pts" + (" · inativa" if not c.ativa else ""),
            "texto": f"{c.colaborador.nome} · {c.programa} · {pontos} pts",
            "dados": {"saldo": str(c.saldo or 0), "programa": c.programa}}


@rotas.get("/escolha/contas")
def contas(q: str = "", programa: str = "", ids: str = "", db: Session = Depends(get_db),
           usuario: Usuario = Depends(pode_ver)):
    """Contas ativas (de colaboradores ativos), por programa e nome; `programa` limita a um programa."""
    consulta = select(ContaPrograma).join(Colaborador).options(selectinload(ContaPrograma.colaborador))
    if _ids(ids):
        consulta = consulta.where(ContaPrograma.id.in_(_ids(ids)))
    else:
        consulta = consulta.where(ContaPrograma.ativa.is_(True), Colaborador.ativo.is_(True))
        if programa.strip():
            consulta = consulta.where(ContaPrograma.programa == programa.strip())
        consulta = busca.aplicar(consulta, q, [Colaborador.nome, ContaPrograma.programa, ContaPrograma.numero],
                                 [Colaborador.cpf])
    total = db.scalar(select(func.count()).select_from(consulta.subquery()))
    linhas = db.scalars(consulta.order_by(ContaPrograma.programa, Colaborador.nome, ContaPrograma.id).limit(LIMITE)).all()
    return _resposta([item_conta(c) for c in linhas], total or 0)


def item_colaborador(c) -> dict:
    cpf = formatar_cpf(c.cpf) if c.cpf else ""
    return {"valor": str(c.id), "nome": c.nome, "detalhe": cpf, "grupo": "",
            "texto": c.nome + (f" · {cpf}" if cpf else ""), "dados": {}}


@rotas.get("/escolha/colaboradores")
def colaboradores(q: str = "", todos: str = "", ids: str = "", db: Session = Depends(get_db),
                  usuario: Usuario = Depends(pode_ver)):
    """Colaboradores pelo nome ou CPF; só os ativos, a não ser com todos=1."""
    consulta = select(Colaborador.id, Colaborador.nome, Colaborador.cpf)
    if _ids(ids):
        consulta = consulta.where(Colaborador.id.in_(_ids(ids)))
    else:
        if todos != "1":
            consulta = consulta.where(Colaborador.ativo.is_(True))
        consulta = busca.aplicar(consulta, q, [Colaborador.nome], [Colaborador.cpf])
    total = db.scalar(select(func.count()).select_from(consulta.subquery()))
    linhas = db.execute(consulta.order_by(Colaborador.nome, Colaborador.id).limit(LIMITE)).all()
    return _resposta([item_colaborador(c) for c in linhas], total or 0)


@rotas.get("/escolha/clientes")
def clientes(q: str = "", com_id: str = "", db: Session = Depends(get_db), usuario: Usuario = Depends(pode_clientes)):
    """Nomes dos clientes ativos (campo de texto livre: o nome digitado continua valendo). com_id=1: o valor vai
    como "Nome (#12)", como a tela de hotéis entende."""
    consulta = busca.aplicar(select(Cliente.id, Cliente.nome).where(Cliente.ativo.is_(True)), q,
                             [Cliente.nome], [Cliente.telefone, Cliente.documento])
    total = db.scalar(select(func.count()).select_from(consulta.subquery()))
    linhas = db.execute(consulta.order_by(Cliente.nome, Cliente.id).limit(LIMITE)).all()
    itens = []
    for cid, nome in linhas:
        valor = f"{nome} (#{cid})" if com_id == "1" else nome
        itens.append({"valor": valor, "nome": valor, "detalhe": "", "grupo": "", "texto": valor, "dados": {}})
    return _resposta(itens, total or 0)
