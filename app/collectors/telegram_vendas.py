"""Robô de venda de milhas no Telegram (a conta da agência, a mesma que lê as promoções).

Cada rodada (a cada 3 minutos, com o robô ligado):
  1. Lê as mensagens novas dos grupos de compradores. Pedido de compra ("compro Smiles 100k") recebe, em resposta
     à mensagem, só o preço do programa (respeitando os limites: por grupo, por pessoa e por hora).
  2. Quem responde a uma mensagem do robô no grupo vira interessado no MVO.
  3. Mensagem no privado da conta, de quem recebeu o preço ou que fala de milhas, também vira interessado.

Na primeira leitura de um grupo, o robô só marca onde parou: não responde o que já passou. Pedido com mais de
30 minutos (robô parado, site fora do ar) também fica sem resposta.
"""
import asyncio
import logging
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models_mvo import GrupoCompradores, RespostaVendaMilhas
from ..mvo import venda_milhas as vm
from ..servicos import gravar_estado, ler_estado
from . import telegram

log = logging.getLogger(__name__)

LIMITE_POR_GRUPO = 100  # mensagens lidas de um grupo por rodada


def _nome(autor) -> str | None:
    if autor is None:
        return None
    nome = " ".join(p for p in (getattr(autor, "first_name", None), getattr(autor, "last_name", None)) if p)
    return nome or getattr(autor, "title", None)


def _local(data: datetime) -> datetime:
    """Data do Telegram (UTC) no horário do servidor, sem fuso, como as datas do banco."""
    return data.astimezone().replace(tzinfo=None) if data.tzinfo else data


class _Parar(Exception):
    """O Telegram pediu para esperar (flood): nenhuma resposta a mais nesta rodada."""


async def _grupo(db: Session, client, grupo: GrupoCompradores, conf: dict, precos: dict, eu_id: int,
                 resumo: dict, agora: datetime, pode_enviar: list) -> None:
    chave = f"{vm.PREFIXO}grupo:{grupo.id}:ultimo_id"
    ultimo = int(ler_estado(db, chave) or 0)
    entidade = await client.get_entity(telegram._entidade(grupo.identificador))
    if not grupo.nome:
        grupo.nome = getattr(entidade, "title", None) or getattr(entidade, "first_name", None)
    if not ultimo:  # primeira vez: só marca onde parou
        recentes = [m async for m in client.iter_messages(entidade, limit=1)]
        gravar_estado(db, chave, str(recentes[0].id if recentes else 1))
        return
    mensagens = [m async for m in client.iter_messages(entidade, min_id=ultimo, limit=LIMITE_POR_GRUPO)]
    do_robo = vm.ids_do_robo(db, grupo.id)
    for msg in sorted(mensagens, key=lambda m: m.id):
        resumo["lidas"] += 1
        if getattr(msg, "out", False) or msg.sender_id == eu_id:
            continue
        texto = msg.message or ""
        if not texto.strip():
            continue
        link = telegram._link_mensagem(grupo.identificador, msg.id)
        autor = await msg.get_sender()
        nome, usuario = _nome(autor), getattr(autor, "username", None)
        if getattr(msg, "reply_to_msg_id", None) in do_robo:  # respondeu ao preço: quer comprar
            vm.registrar_interessado(db, "grupo", msg.sender_id, nome, usuario, texto, grupo_nome=grupo.nome,
                                     programas=vm.programas_citados(texto, list(precos)), link=link)
            resumo["interessados"] += 1
            continue
        if agora - _local(msg.date) > vm.IDADE_MAXIMA:
            continue
        pedido = vm.ler_pedido(texto, list(precos))
        if not pedido:
            continue
        resumo["pedidos"] += 1
        registro = RespostaVendaMilhas(grupo_id=grupo.id, grupo_nome=grupo.nome, mensagem_id=msg.id,
                                       autor_id=msg.sender_id, autor_nome=(nome or "")[:160] or None,
                                       autor_usuario=(usuario or "")[:80] or None, texto=texto[:2000],
                                       programas=", ".join(pedido)[:300], link=link)
        motivo = None if pode_enviar[0] else "o Telegram pediu para esperar"
        motivo = motivo or vm.motivo_para_pular(db, grupo.id, msg.sender_id, conf, agora)
        if motivo:
            registro.situacao, registro.motivo = "pulada", motivo
            resumo["puladas"] += 1
            db.add(registro)
            db.commit()
            continue
        registro.resposta = vm.montar_resposta([precos[p] for p in pedido], conf)
        try:
            enviada = await client.send_message(entidade, registro.resposta, reply_to=msg.id)
            registro.resposta_id = getattr(enviada, "id", None)
            resumo["respondidas"] += 1
        except Exception as erro:  # sem permissão de escrever, modo lento, flood...
            registro.situacao, registro.motivo = "falhou", str(erro)[:200]
            resumo["erros"].append(f"{grupo.nome or grupo.identificador}: {erro}")
            if type(erro).__name__ in ("FloodWaitError", "PeerFloodError"):
                pode_enviar[0] = False
        db.add(registro)
        db.commit()
    if mensagens:
        gravar_estado(db, chave, str(max(m.id for m in mensagens)))


async def _privado(db: Session, client, dialogos, precos: dict, eu_id: int, resumo: dict) -> None:
    """Mensagens novas no privado da conta: de quem recebeu o preço, ou que falam de milhas."""
    desde_texto = ler_estado(db, vm.CHAVE_DESDE)
    if not desde_texto:
        gravar_estado(db, vm.CHAVE_DESDE, datetime.now().isoformat(timespec="seconds"))
        return
    desde = datetime.fromisoformat(desde_texto)
    compradores = vm.compradores_recentes(db)
    for dialogo in dialogos:
        pessoa = getattr(dialogo, "entity", None)
        if not getattr(dialogo, "is_user", False) or getattr(pessoa, "bot", False) or getattr(pessoa, "id", None) == eu_id:
            continue
        if not getattr(dialogo, "date", None) or _local(dialogo.date) < desde:
            continue
        chave = f"{vm.PREFIXO}privado:{pessoa.id}"
        ultimo = int(ler_estado(db, chave) or 0)
        mensagens = [m async for m in client.iter_messages(pessoa, min_id=ultimo, limit=20)]
        if not mensagens:
            continue
        gravar_estado(db, chave, str(max(m.id for m in mensagens)))
        novas = [m for m in sorted(mensagens, key=lambda m: m.id)
                 if not getattr(m, "out", False) and (m.message or "").strip() and _local(m.date) >= desde]
        texto = "\n".join(m.message.strip() for m in novas)
        if texto and (pessoa.id in compradores or vm.fala_de_milhas(texto, list(precos))):
            vm.registrar_interessado(db, "privado", pessoa.id, _nome(pessoa), getattr(pessoa, "username", None), texto,
                                     programas=vm.programas_citados(texto, list(precos)))
            resumo["interessados"] += 1


async def rodada(db: Session, client, agora: datetime | None = None) -> dict:
    """Uma passada pelos grupos de compradores e pelo privado (client: o TelegramClient já conectado)."""
    agora = agora or datetime.now()
    resumo = {"lidas": 0, "pedidos": 0, "respondidas": 0, "puladas": 0, "interessados": 0, "erros": []}
    conf = vm.configuracao(db)
    precos = {p.programa: p for p in vm.tabela_precos(db, conf) if p.vender and p.preco}
    eu = await client.get_me()
    dialogos = await client.get_dialogs()  # carrega os grupos privados (o login guardado não traz) e o privado
    pode_enviar = [True]
    grupos = db.scalars(select(GrupoCompradores).where(GrupoCompradores.ativo.is_(True))).all()
    for grupo in grupos:
        try:
            await _grupo(db, client, grupo, conf, precos, eu.id, resumo, agora, pode_enviar)
            grupo.ultima_leitura, grupo.ultimo_erro = datetime.now(), None
        except Exception as erro:  # grupo apagado, conta fora do grupo...
            log.warning("Venda de milhas: falha no grupo %s: %s", grupo.identificador, erro)
            grupo.ultimo_erro = str(erro)[:300]
            resumo["erros"].append(f"{grupo.nome or grupo.identificador}: {erro}")
        db.commit()
    try:
        await _privado(db, client, dialogos, precos, eu.id, resumo)
    except Exception as erro:
        log.warning("Venda de milhas: falha ao ler o privado: %s", erro)
        resumo["erros"].append(f"privado: {erro}")
    return resumo


async def _rodar(db: Session) -> dict:
    client = await telegram._conectar()
    try:
        return await rodada(db, client)
    finally:
        await client.disconnect()


def rodar(db: Session) -> dict:
    """Roda uma rodada e guarda o resumo (aparece em Venda de milhas)."""
    resumo = asyncio.run(_rodar(db))
    vm.guardar_rodada(db, resumo)
    return resumo
