"""Robô de venda de milhas no Telegram (a conta da agência, a mesma que lê as promoções).

Cada rodada (a cada 30 segundos, com o robô ligado; o pedido é respondido em menos de 1 minuto):
  1. Lê as mensagens novas dos grupos de compradores. Pedido de compra ("compro Smiles 100k") recebe, em resposta
     à mensagem, só o preço do programa (respeitando os limites: por grupo, por pessoa e por hora).
  2. Quem responde a uma mensagem do robô no grupo vira interessado no MVO.
  3. Mensagem no privado da conta, de quem recebeu o preço ou que fala de milhas, também vira interessado.
  4. Nos horários escolhidos (e nos dias escolhidos), posta a tabela de preços em cada grupo.
  5. A conversa com cada comprador (o pedido, o preço, o que ele respondeu no grupo e no privado) fica no MVO, e o
     que alguém escreve lá o robô manda no Telegram (no privado ou em resposta no grupo), no começo da rodada.
O preço de cada grupo segue a precificação dele (ajuste em R$ e múltiplo aceito, ex.: de R$ 0,25 em R$ 0,25).
Pedido fora dos dias e do horário de Venda de milhas fica sem resposta (aparece com o motivo).

Na primeira leitura de um grupo, o robô só marca onde parou: não responde o que já passou. Pedido com mais de
30 minutos (robô parado, site fora do ar) também fica sem resposta.

Duas contas: cada grupo é lido e respondido pela conta dele; o privado de cada conta é lido; a mensagem escrita no
MVO sai pela conta com que o comprador falou por último. Cada conta tem a sua rodada (com a sua conexão).

Rápido de propósito: o endereço de cada grupo fica guardado (não carrega a lista inteira de conversas a cada rodada)
e, enquanto a leitura das promoções está com o Telegram, ela mesma roda o robô no meio, com a mesma conexão.
"""
import asyncio
import logging
import time
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models_mvo import CompradorMilhas, GrupoCompradores, RespostaVendaMilhas
from ..mvo import venda_milhas as vm
from ..servicos import gravar_estado, ler_estado
from . import telegram

log = logging.getLogger(__name__)

LIMITE_POR_GRUPO = 100  # mensagens lidas de um grupo por rodada
INTERVALO_SEGUNDOS = 30
CONVERSAS_RECENTES = 20  # o privado novo está sempre entre as conversas mais recentes da conta
_ultima_vez: dict[int, float] = {}  # conta → quando a última rodada dela começou (o agendador e a leitura se revezam)
_eu: dict[str, int] = {}  # o id da conta da agência, por login


def _guardar_peer(peer) -> str | None:
    """O grupo como texto (canal:id:hash ou chat:id), para a próxima rodada não precisar procurar."""
    nome = type(peer).__name__
    if nome == "InputPeerChannel":
        return f"canal:{peer.channel_id}:{peer.access_hash}"
    if nome == "InputPeerChat":
        return f"chat:{peer.chat_id}"
    return None


def _ler_peer(texto: str | None):
    if not texto:
        return None
    from telethon.tl.types import InputPeerChannel, InputPeerChat

    partes = texto.split(":")
    try:
        if partes[0] == "canal" and len(partes) == 3:
            return InputPeerChannel(int(partes[1]), int(partes[2]))
        if partes[0] == "chat" and len(partes) == 2:
            return InputPeerChat(int(partes[1]))
    except ValueError:
        return None
    return None


async def _endereco(client, grupo: GrupoCompradores):
    """O grupo para ler e responder: o endereço guardado ou, na primeira vez, procurado na conta (e guardado)."""
    guardado = _ler_peer(grupo.peer)
    if guardado is not None:
        return guardado
    ident = telegram._entidade(grupo.identificador)
    try:
        entidade = await client.get_entity(ident)
    except ValueError:  # grupo privado (-100...) ainda não visto nesta conexão: carrega as conversas e procura de novo
        await client.get_dialogs()
        entidade = await client.get_entity(ident)
    grupo.nome = grupo.nome or getattr(entidade, "title", None) or getattr(entidade, "first_name", None)
    try:
        from telethon import utils

        grupo.peer = _guardar_peer(utils.get_input_peer(entidade))
    except Exception:  # (nos testes, um Telegram de mentira)
        pass
    return entidade


async def _meu_id(client, conta: int = 1) -> int:
    chave = f"{conta}:{telegram.sessao_salva(conta) or ''}"
    if chave not in _eu:
        for antiga in [k for k in _eu if k.startswith(f"{conta}:")]:
            del _eu[antiga]
        _eu[chave] = (await client.get_me()).id
    return _eu[chave]


def _chave_conta(chave: str, conta: int) -> str:
    """O estado guardado de cada conta (a principal mantém as chaves de antes da segunda conta)."""
    return chave if conta == 1 else f"{chave}:conta{conta}"


def _nome(autor) -> str | None:
    if autor is None:
        return None
    nome = " ".join(p for p in (getattr(autor, "first_name", None), getattr(autor, "last_name", None)) if p)
    return nome or getattr(autor, "title", None)


def _local(data: datetime) -> datetime:
    """Data do Telegram (UTC) no horário do servidor, sem fuso, como as datas do banco."""
    return data.astimezone().replace(tzinfo=None) if data.tzinfo else data


def _texto(msg) -> str:
    """O texto da mensagem; foto, áudio ou arquivo sem texto aparecem como anexo."""
    texto = (getattr(msg, "message", None) or "").strip()
    if texto:
        return texto
    return "📎 anexo (abra no Telegram)" if getattr(msg, "media", None) else ""


def _pessoa(comprador: CompradorMilhas):
    """Para onde mandar no privado: o endereço guardado da pessoa (id + hash) ou o @."""
    if comprador.access_hash:
        from telethon.tl.types import InputPeerUser

        return InputPeerUser(comprador.autor_id, comprador.access_hash)
    return f"@{comprador.usuario}" if comprador.usuario else comprador.autor_id


def _erro_de_envio(erro: Exception) -> str:
    nome = type(erro).__name__
    if "Privacy" in nome or nome in ("PeerIdInvalidError", "InputUserDeactivatedError", "UserIsBlockedError"):
        return "O Telegram não deixou mandar no privado desta pessoa: responda no grupo."
    if nome in ("FloodWaitError", "PeerFloodError", "SlowModeWaitError"):
        return "O Telegram pediu para esperar antes de mandar mais mensagens: tente de novo daqui a pouco."
    if nome == "ChatWriteForbiddenError":
        return "A conta da agência não pode escrever neste grupo."
    return str(erro)[:280]


def _conta_da_mensagem(db: Session, mensagem) -> int:
    """Por qual conta sai a mensagem do MVO: no grupo, a conta do grupo; no privado, a com que a pessoa falou."""
    if mensagem.onde == "grupo" and mensagem.grupo_id:
        grupo = db.get(GrupoCompradores, mensagem.grupo_id)
        if grupo is not None:
            return telegram.conta_de(grupo)
    return telegram.conta_de(mensagem.comprador)


async def _enviar_pendentes(db: Session, client, resumo: dict, pode_enviar: list, conta: int = 1) -> None:
    """O que alguém escreveu no MVO para um comprador: manda no privado dele ou em resposta no grupo."""
    for mensagem in vm.pendentes(db):
        if not pode_enviar[0]:
            break
        if _conta_da_mensagem(db, mensagem) != conta:
            continue  # sai na rodada da outra conta
        try:
            if mensagem.onde == "grupo":
                grupo = db.get(GrupoCompradores, mensagem.grupo_id) if mensagem.grupo_id else None
                if grupo is None:
                    raise ValueError("Este grupo saiu do robô: mande no privado.")
                enviada = await client.send_message(await _endereco(client, grupo), mensagem.texto,
                                                    reply_to=mensagem.responde_a)
            else:
                enviada = await client.send_message(_pessoa(mensagem.comprador), mensagem.texto)
            mensagem.telegram_id, mensagem.situacao, mensagem.erro = getattr(enviada, "id", None), "enviada", None
            resumo["mvo"] = resumo.get("mvo", 0) + 1
        except Exception as erro:
            log.warning("Venda de milhas: falha ao mandar mensagem do MVO: %s", erro)
            mensagem.situacao, mensagem.erro = "falhou", _erro_de_envio(erro)
            if type(erro).__name__ in ("FloodWaitError", "PeerFloodError"):
                pode_enviar[0] = False
        db.commit()


class _Parar(Exception):
    """O Telegram pediu para esperar (flood): nenhuma resposta a mais nesta rodada."""


async def _grupo(db: Session, client, grupo: GrupoCompradores, conf: dict, precos: dict, eu_id: int,
                 resumo: dict, agora: datetime, pode_enviar: list) -> None:
    chave = f"{vm.PREFIXO}grupo:{grupo.id}:ultimo_id"
    ultimo = int(ler_estado(db, chave) or 0)
    entidade = await _endereco(client, grupo)
    if not ultimo:  # primeira vez: só marca onde parou
        recentes = [m async for m in client.iter_messages(entidade, limit=1)]
        gravar_estado(db, chave, str(recentes[0].id if recentes else 1))
        return
    mensagens = [m async for m in client.iter_messages(entidade, min_id=ultimo, limit=LIMITE_POR_GRUPO)]
    do_robo = vm.ids_do_robo(db, grupo.id)
    bloqueados = vm.bloqueados(db)  # quem o robô ignora (Venda de milhas → Bloqueados)
    regras = vm.regras_ativas(db)  # as personalizações: quando responder, pelo que o pedido diz
    grupo.lidas_ultima, grupo.pedidos_ultima = 0, 0  # o que esta leitura achou (aparece ao lado do grupo)
    for msg in sorted(mensagens, key=lambda m: m.id):
        resumo["lidas"] += 1
        if getattr(msg, "out", False) or msg.sender_id == eu_id:
            continue
        grupo.lidas_ultima += 1  # só as mensagens dos outros (as respostas do robô não contam)
        texto = msg.message or ""
        if not texto.strip():
            continue
        link = telegram._link_mensagem(grupo.identificador, msg.id)
        autor = await msg.get_sender()
        nome, usuario = _nome(autor), getattr(autor, "username", None)
        if vm.esta_bloqueado(bloqueados, msg.sender_id, usuario):
            # bloqueado no robô: não responde nem cria "Querem comprar"; o pedido fica só no registro, como pulado
            pedido = vm.ler_pedido_completo(texto, list(precos)) if agora - _local(msg.date) <= vm.IDADE_MAXIMA else None
            if pedido:
                resumo["pedidos"] += 1
                resumo["puladas"] += 1
                grupo.pedidos_ultima += 1
                db.add(RespostaVendaMilhas(grupo_id=grupo.id, grupo_nome=grupo.nome, mensagem_id=msg.id,
                                           autor_id=msg.sender_id, autor_nome=(nome or "")[:160] or None,
                                           autor_usuario=(usuario or "")[:80] or None, texto=texto[:2000],
                                           programas=", ".join(pedido.programas)[:300], link=link,
                                           quantidade=pedido.quantidade, cpfs=pedido.cpfs, oferta=pedido.oferta,
                                           situacao="pulada", motivo=vm.MOTIVO_BLOQUEADO))
                db.commit()
            continue
        if getattr(msg, "reply_to_msg_id", None) in do_robo:  # respondeu ao preço: quer comprar
            vm.registrar_interessado(db, "grupo", msg.sender_id, nome, usuario, texto, grupo_nome=grupo.nome,
                                     programas=vm.programas_citados(texto, list(precos)), link=link, grupo_id=grupo.id)
            comprador = vm.comprador_de(db, msg.sender_id, nome, usuario, getattr(autor, "access_hash", None), grupo)
            vm.anotar(db, comprador, "comprador", _texto(msg), onde="grupo", telegram_id=msg.id, grupo=grupo,
                      quando=_local(msg.date))
            db.commit()
            resumo["interessados"] += 1
            continue
        if agora - _local(msg.date) > vm.IDADE_MAXIMA:
            continue
        pedido = vm.ler_pedido_completo(texto, list(precos))
        if not pedido:
            continue
        resumo["pedidos"] += 1
        grupo.pedidos_ultima += 1
        registro = RespostaVendaMilhas(grupo_id=grupo.id, grupo_nome=grupo.nome, mensagem_id=msg.id,
                                       autor_id=msg.sender_id, autor_nome=(nome or "")[:160] or None,
                                       autor_usuario=(usuario or "")[:80] or None, texto=texto[:2000],
                                       programas=", ".join(pedido.programas)[:300], link=link,
                                       quantidade=pedido.quantidade, cpfs=pedido.cpfs, oferta=pedido.oferta)
        programas, motivo = pedido.programas, None if pode_enviar[0] else "o Telegram pediu para esperar"
        if not motivo and not vm.no_horario(conf, agora):
            motivo = f"fora do horário ({vm.descrever_horario(conf)})"
        if not motivo:  # pediu mais milhas do que a agência tem: não responde
            programas, motivo = vm.com_estoque(pedido, precos)
        especiais = {}
        if not motivo:  # as personalizações (ex.: Azul só com "azul viagens", LATAM só até 2 CPFs)
            programas, especiais, motivo = vm.aplicar_regras(regras, texto, pedido, programas, grupo)
        escolhidos = [] if motivo else [vm.com_preco_da_regra(precos[p], especiais) for p in programas]
        if not motivo:  # o grupo proíbe responder abaixo do valor do comprador e o valor dele parece errado
            motivo = vm.motivo_da_oferta(escolhidos, conf, grupo, pedido.oferta)
        motivo = motivo or vm.motivo_para_pular(db, grupo.id, conf, agora)
        if motivo:
            registro.situacao, registro.motivo = "pulada", motivo
            resumo["puladas"] += 1
            db.add(registro)
            db.commit()
            continue
        # o comprador disse quanto paga e é mais que o nosso preço: responde com o valor dele (nunca abaixo)
        registro.resposta = vm.montar_resposta(escolhidos, conf, grupo, pedido.oferta)
        registro.motivo = vm.notas_da_resposta(escolhidos, conf, grupo, pedido.oferta)
        try:
            enviada = await client.send_message(entidade, registro.resposta, reply_to=msg.id)
            registro.resposta_id = getattr(enviada, "id", None)
            resumo["respondidas"] += 1
            # a conversa com o comprador começa aqui: o pedido dele e o nosso preço
            comprador = vm.comprador_de(db, msg.sender_id, nome, usuario, getattr(autor, "access_hash", None), grupo)
            vm.anotar(db, comprador, "comprador", texto, onde="grupo", telegram_id=msg.id, grupo=grupo,
                      quando=_local(msg.date), pedido=True)
            vm.anotar(db, comprador, "robo", registro.resposta, onde="grupo", telegram_id=registro.resposta_id,
                      grupo=grupo, responde_a=msg.id)
        except Exception as erro:  # sem permissão de escrever, modo lento, flood...
            registro.situacao, registro.motivo = "falhou", str(erro)[:200]
            resumo["erros"].append(f"{grupo.nome or grupo.identificador}: {erro}")
            if type(erro).__name__ in ("FloodWaitError", "PeerFloodError"):
                pode_enviar[0] = False
        db.add(registro)
        db.commit()
    if mensagens:
        gravar_estado(db, chave, str(max(m.id for m in mensagens)))


async def _postar_tabela(db: Session, client, grupos: list, conf: dict, precos: dict, hora: datetime,
                         resumo: dict, pode_enviar: list) -> None:
    """A tabela de preços (uma linha por programa) em cada grupo, no horário escolhido (com a precificação do grupo)."""
    for grupo in grupos:
        if not pode_enviar[0]:
            break
        texto = vm.montar_resposta(list(precos.values()), conf, grupo)
        registro = RespostaVendaMilhas(grupo_id=grupo.id, grupo_nome=grupo.nome, texto=f"Tabela das {hora:%H:%M}",
                                       programas=", ".join(precos)[:300], resposta=texto)
        try:
            enviada = await client.send_message(await _endereco(client, grupo), texto)
            registro.resposta_id = getattr(enviada, "id", None)
            resumo["tabelas"] += 1
        except Exception as erro:
            registro.situacao, registro.motivo = "falhou", str(erro)[:200]
            resumo["erros"].append(f"{grupo.nome or grupo.identificador}: {erro}")
            if type(erro).__name__ in ("FloodWaitError", "PeerFloodError"):
                pode_enviar[0] = False
        db.add(registro)
        db.commit()


async def _privado(db: Session, client, dialogos, precos: dict, eu_id: int, resumo: dict, conta: int = 1) -> None:
    """Mensagens novas no privado da conta: de quem recebeu o preço, ou que falam de milhas."""
    chave_desde = _chave_conta(vm.CHAVE_DESDE, conta)
    desde_texto = ler_estado(db, chave_desde)
    if not desde_texto:  # conta nova (ou robô recém-ligado): só conta dali em diante
        gravar_estado(db, chave_desde, datetime.now().isoformat(timespec="seconds"))
        return
    desde = datetime.fromisoformat(desde_texto)
    compradores = vm.compradores_recentes(db)
    bloqueados = vm.bloqueados(db)
    for dialogo in dialogos:
        pessoa = getattr(dialogo, "entity", None)
        if not getattr(dialogo, "is_user", False) or getattr(pessoa, "bot", False) or getattr(pessoa, "id", None) == eu_id:
            continue
        if vm.esta_bloqueado(bloqueados, getattr(pessoa, "id", None), getattr(pessoa, "username", None)):
            continue  # bloqueado no robô: o privado dele não vira "Querem comprar"
        if not getattr(dialogo, "date", None) or _local(dialogo.date) < desde:
            continue
        chave = _chave_conta(f"{vm.PREFIXO}privado:{pessoa.id}", conta)
        ultimo = int(ler_estado(db, chave) or 0)
        mensagens = [m async for m in client.iter_messages(pessoa, min_id=ultimo, limit=20)]
        if not mensagens:
            continue
        gravar_estado(db, chave, str(max(m.id for m in mensagens)))
        recentes = [m for m in sorted(mensagens, key=lambda m: m.id) if _texto(m) and _local(m.date) >= desde]
        novas = [m for m in recentes if not getattr(m, "out", False)]
        texto = "\n".join(_texto(m) for m in novas)
        conhecido = db.scalar(select(CompradorMilhas).where(CompradorMilhas.autor_id == pessoa.id))
        if not conhecido and not (texto and (pessoa.id in compradores or vm.fala_de_milhas(texto, list(precos)))):
            continue  # conversa que não é de milhas: fica fora do MVO
        em_conversa = bool(conhecido and conhecido.conversa)
        comprador = vm.comprador_de(db, pessoa.id, _nome(pessoa), getattr(pessoa, "username", None),
                                    getattr(pessoa, "access_hash", None), conta=conta)
        respondeu = False
        for m in recentes:  # o que ele escreveu e o que a agência respondeu pelo celular (o que saiu do MVO já está)
            saiu = getattr(m, "out", False)
            nova = vm.anotar(db, comprador, "agencia" if saiu else "comprador", _texto(m), onde="privado",
                             telegram_id=m.id, enviado_por="pelo Telegram" if saiu else None, quando=_local(m.date))
            respondeu = respondeu or (saiu and nova is not None)
        db.commit()
        # conversa que já estava aberta no MVO (e o cartão já foi atendido): aparece como mensagem nova, não cartão
        if texto and (not em_conversa or vm.interessado_aberto(db, pessoa.id)):
            vm.registrar_interessado(db, "privado", pessoa.id, _nome(pessoa), getattr(pessoa, "username", None), texto,
                                     programas=vm.programas_citados(texto, list(precos)))
            resumo["interessados"] += 1
        # a agência respondeu pelo celular e a última palavra é dela: conta como atendido
        if respondeu and recentes and getattr(recentes[-1], "out", False):
            vm.atender_quem_respondeu(db, comprador, "respondeu pelo Telegram")
            db.commit()


async def rodada(db: Session, client, agora: datetime | None = None, so_envios: bool = False, conta: int = 1) -> dict:
    """Uma passada pelos grupos de compradores da conta e pelo privado dela (client: o TelegramClient da conta, já
    conectado). Começa mandando o que foi escrito no MVO; so_envios: só isso (robô desligado, mas alguém respondeu
    um comprador pelo MVO)."""
    agora = agora or datetime.now()
    resumo = {"lidas": 0, "pedidos": 0, "respondidas": 0, "puladas": 0, "interessados": 0, "tabelas": 0, "erros": []}
    pode_enviar = [True]
    await _enviar_pendentes(db, client, resumo, pode_enviar, conta)
    if so_envios:
        return resumo
    conf = vm.configuracao(db)
    precos = {p.programa: p for p in vm.tabela_precos(db, conf) if p.vender and p.preco}
    eu_id = await _meu_id(client, conta)
    grupos = [g for g in db.scalars(select(GrupoCompradores).where(GrupoCompradores.ativo.is_(True)))
              if telegram.conta_de(g) == conta]
    for grupo in grupos:
        try:
            await _grupo(db, client, grupo, conf, precos, eu_id, resumo, agora, pode_enviar)
            grupo.ultima_leitura, grupo.ultimo_erro = datetime.now(), None
        except Exception as erro:  # grupo apagado, conta fora do grupo...
            log.warning("Venda de milhas: falha no grupo %s: %s", grupo.identificador, erro)
            grupo.ultimo_erro = str(erro)[:300]
            grupo.peer = None  # na próxima rodada procura o grupo de novo
            resumo["erros"].append(f"{grupo.nome or grupo.identificador}: {erro}")
        db.commit()
    hora_tabela = vm.tabela_na_hora(db, conf, agora, conta) if grupos else None
    if hora_tabela:
        vm.marcar_tabela(db, hora_tabela, conta)  # uma vez por horário, mesmo que algum grupo falhe
        if precos:
            await _postar_tabela(db, client, [g for g in grupos if not g.ultimo_erro], conf, precos, hora_tabela,
                                 resumo, pode_enviar)
    try:
        dialogos = await client.get_dialogs(limit=CONVERSAS_RECENTES)
        await _privado(db, client, dialogos, precos, eu_id, resumo, conta)
    except Exception as erro:
        log.warning("Venda de milhas: falha ao ler o privado: %s", erro)
        resumo["erros"].append(f"privado: {erro}")
    return resumo


def _somar(total: dict, parte: dict) -> dict:
    for chave, valor in parte.items():
        if isinstance(valor, list):
            total.setdefault(chave, []).extend(valor)
        elif isinstance(valor, (int, float)):
            total[chave] = total.get(chave, 0) + valor
    return total


async def _rodar(db: Session, so_envios: bool, contas: list[int]) -> dict:
    resumo = {"lidas": 0, "pedidos": 0, "respondidas": 0, "puladas": 0, "interessados": 0, "erros": []}
    for conta in contas:
        try:
            client = await telegram._conectar(conta)
        except Exception as erro:  # uma conta sem login não para a outra
            if len(contas) == 1:
                raise
            resumo["erros"].append(f"conta {conta}: {erro}")
            continue
        try:
            _somar(resumo, await rodada(db, client, so_envios=so_envios, conta=conta))
        finally:
            await client.disconnect()
    return resumo


def _tem_trabalho(db: Session, conta: int) -> bool:
    """A conta tem grupo de compradores ativo ou mensagem do MVO para mandar (a principal sempre roda)."""
    if conta == 1:
        return True
    if any(_conta_da_mensagem(db, m) == conta for m in vm.pendentes(db)):
        return True
    return any(telegram.conta_de(g) == conta
               for g in db.scalars(select(GrupoCompradores).where(GrupoCompradores.ativo.is_(True))))


def rodar(db: Session, so_envios: bool = False) -> dict:
    """Roda uma rodada de cada conta e guarda o resumo (aparece em Venda de milhas). Mensagem do MVO esperando: roda
    na hora."""
    agora = time.monotonic()
    pendentes = vm.tem_pendentes(db)
    contas = [c for c in (telegram.conectadas() or [1]) if _tem_trabalho(db, c)
              # a leitura das promoções acabou de rodar esta conta
              and (pendentes or agora - _ultima_vez.get(c, 0.0) >= INTERVALO_SEGUNDOS / 2)]
    if not contas:
        return {"lidas": 0, "pedidos": 0, "respondidas": 0, "puladas": 0, "interessados": 0, "erros": []}
    if not so_envios:
        for c in contas:
            _ultima_vez[c] = agora
    resumo = asyncio.run(_rodar(db, so_envios, contas))
    if not so_envios:
        vm.guardar_rodada(db, resumo)
    return resumo


async def vender_se_for_hora(client, conta: int = 1) -> None:
    """Chamado pela leitura das promoções, que pode levar minutos com o Telegram: roda o robô da conta com a mesma
    conexão, de 30 em 30 segundos, para o comprador não esperar a leitura acabar."""
    from ..database import SessionLocal

    with SessionLocal() as db:
        try:
            pendentes = vm.tem_pendentes(db)  # mensagem do MVO esperando: manda já, sem esperar os 30 segundos
            if time.monotonic() - _ultima_vez.get(conta, 0.0) < INTERVALO_SEGUNDOS and not pendentes:
                return
            pronto = vm.pronto_para_rodar(db)
            if not pronto and not pendentes:
                return
            if pronto:
                _ultima_vez[conta] = time.monotonic()
                vm.guardar_rodada(db, await rodada(db, client, conta=conta))
            else:
                await rodada(db, client, so_envios=True, conta=conta)
        except Exception:  # o robô não pode atrapalhar a leitura das promoções
            log.exception("Venda de milhas (durante a leitura das promoções)")
