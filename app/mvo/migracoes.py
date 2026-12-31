"""Ajustes de dados feitos ao iniciar o site, para bancos de versões anteriores do MVO."""
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ..models import ProgramaMilhas, Usuario
from ..models_mvo import Emissao
from ..programas import PROGRAMAS_PONTOS
from .emissoes import ligar_emissores
from .precos import migrar_precos_antigos


def preparar_mvo(db: Session) -> None:
    # emissões registradas antes do campo "emissor": quem registrou é quem emitiu
    sem_emissor = db.scalars(select(Emissao).where(Emissao.emissor_nome.is_(None), Emissao.usuario.is_not(None))).all()
    if sem_emissor:
        por_nome = {u.nome: u.id for u in db.scalars(select(Usuario))}
        for e in sem_emissor:
            e.emissor_nome = e.usuario
            e.emissor_id = por_nome.get(e.usuario)
        db.flush()
    # emissão que só tem o nome de quem emitiu (importada antes de a pessoa ter acesso, ou de um acesso recriado)
    # passa a apontar para o usuário dela: senão ela aparece nas comissões como "sem acesso ao sistema"
    ligar_emissores(db)
    db.execute(update(Usuario).where(Usuario.comissao_base.is_(None)).values(comissao_base="lucro"))
    # preços B2B/B2C/B2F da versão anterior passam para a lista de preços
    migrar_precos_antigos(db)
    # programas de pontos de banco (Livelo, Esfera) contam em pontos, não em milhas
    # negociações de milhas concluídas antes das contas a pagar: cria as que faltam
    from .pagamentos_milhas import acertar_excedentes, garantir

    garantir(db)
    db.commit()
    try:   # milhas usadas a mais que o negociado, desde 01/12/2026: gera as contas proporcionais (uma vez só)
        acertar_excedentes(db)   # (sem ponto de retorno aqui: os lançamentos gravam no meio do caminho)
        db.commit()
    except Exception:  # noqa: BLE001  o sistema não pode deixar de subir por causa deste acerto
        db.rollback()
        import logging
        logging.getLogger(__name__).exception("Milhas a pagar: o acerto dos excedentes de dezembro falhou")
    for prog in db.scalars(select(ProgramaMilhas).where(ProgramaMilhas.nome.in_(PROGRAMAS_PONTOS))):
        if prog.unidade in (None, "Milhas"):
            prog.unidade = "Pontos"
        if prog.tipo_parceiro in (None, "Fidelizado"):
            prog.tipo_parceiro = "Banco / cartão"
    db.commit()
