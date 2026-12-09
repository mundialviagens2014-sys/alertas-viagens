"""Leitura de grupos e canais do Telegram com uma conta da agência (Telethon).

Antes do primeiro uso:
  1. Crie as credenciais em https://my.telegram.org -> "API development tools".
  2. Preencha TELEGRAM_API_ID e TELEGRAM_API_HASH no .env.
  3. Conecte a conta na página "Grupos do Telegram" (telefone e o código que chega no Telegram), ou rode
     `python -m app.cli telegram-login` uma vez.

Até duas contas da agência: cada grupo é lido pela conta escolhida ao adicioná-lo (os antigos, pela principal).

Os grupos lidos são cadastrados no site, em "Grupos do Telegram". A conta precisa
participar de cada grupo.

Mensagens só com texto de passagem são lidas por regras (app/parser.py). Imagens (a maioria das ofertas dos
grupos) e textos que as regras não entendem vão para a IA (app/ia.py), quando GEMINI_API_KEY está configurada.
"""
import asyncio
import json
import logging
import os
import re
import time
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import ia, leitura
from ..config import settings
from ..models import CanalTelegram
from ..servicos import gravar_estado, ler_estado

log = logging.getLogger(__name__)

PRIMEIRA_LEITURA = 50  # mensagens lidas de um grupo na primeira vez
MAXIMO_POR_RODADA = 300
IMAGEM_MAX_BYTES = 6 * 1024 * 1024


class TelegramNaoConfigurado(RuntimeError):
    pass


CHAVE_SESSAO = "telegram:sessao"
CONTAS = (1, 2)  # a conta principal e a segunda conta da agência


def _chave(conta: int) -> str:
    return CHAVE_SESSAO if conta == 1 else f"{CHAVE_SESSAO}:{conta}"


def sessao_salva(conta: int = 1) -> str | None:
    """Login do Telegram guardado no banco (funciona no servidor, onde não há arquivo de sessão)."""
    from ..database import SessionLocal

    with SessionLocal() as db:
        return ler_estado(db, _chave(conta)) or None


def salvar_sessao(texto: str, conta: int = 1) -> None:
    from ..database import SessionLocal

    with SessionLocal() as db:
        gravar_estado(db, _chave(conta), texto)


def conectadas() -> list[int]:
    """As contas com login guardado (a principal também pelo arquivo de sessão de versões antigas)."""
    return [c for c in CONTAS if sessao_salva(c) or (c == 1 and _arquivo_sessao())]


def conta_de(item) -> int:
    """A conta de um grupo ou comprador (os de antes da segunda conta são da principal)."""
    return getattr(item, "conta", None) or 1


def _arquivo_sessao() -> str | None:
    caminho = settings.telegram_sessao
    caminho = caminho if caminho.endswith(".session") else caminho + ".session"
    return caminho if os.path.exists(caminho) else None


def _credenciais() -> tuple[int, str]:
    if not (settings.telegram_api_id and settings.telegram_api_hash):
        raise TelegramNaoConfigurado("Preencha TELEGRAM_API_ID e TELEGRAM_API_HASH no .env.")
    return int(settings.telegram_api_id), settings.telegram_api_hash


def _cliente(usar_arquivo: bool = False, conta: int = 1):
    api_id, api_hash = _credenciais()
    try:
        from telethon import TelegramClient
        from telethon.sessions import StringSession
    except ImportError as erro:
        raise TelegramNaoConfigurado("Instale a dependência: pip install telethon") from erro
    texto = None if usar_arquivo else sessao_salva(conta)
    if texto:
        return TelegramClient(StringSession(texto), api_id, api_hash)
    if conta != 1:
        raise TelegramNaoConfigurado(f"A conta {conta} do Telegram não está conectada: conecte em “Grupos do Telegram”.")
    if not usar_arquivo and _arquivo_sessao():
        # login feito antes desta versão: passa o arquivo para o banco e segue
        migrar_arquivo_para_banco()
        return TelegramClient(StringSession(sessao_salva()), api_id, api_hash)
    return TelegramClient(settings.telegram_sessao, api_id, api_hash)


def migrar_arquivo_para_banco() -> bool:
    """Copia o login do arquivo telegram_agencia.session para o banco de dados."""
    from telethon.sessions import SQLiteSession, StringSession

    arquivo = _arquivo_sessao()
    if not arquivo:
        return False
    sessao = SQLiteSession(arquivo[: -len(".session")])
    try:
        if not sessao.auth_key:
            return False
        salvar_sessao(StringSession.save(sessao))
        return True
    finally:
        sessao.close()


async def _conectar(conta: int = 1):
    client = _cliente(conta=conta)
    await client.connect()
    if not await client.is_user_authorized():
        await client.disconnect()
        raise TelegramNaoConfigurado(f"O login da conta {conta} do Telegram não vale mais: conecte de novo em "
                                     "“Grupos do Telegram”.")
    return client


def _entidade(canal: str):
    canal = canal.strip()
    return int(canal) if canal.lstrip("-").isdigit() else canal


def _link_mensagem(canal: str, msg_id: int) -> str | None:
    if canal.lstrip("-").isdigit():
        if canal.startswith("-100"):  # grupo privado: link funciona para quem participa
            return f"https://t.me/c/{canal[4:]}/{msg_id}"
        return None
    return f"https://t.me/{canal.lstrip('@')}/{msg_id}"


def _identificador(dialogo) -> str:
    usuario = getattr(dialogo.entity, "username", None)
    return f"@{usuario}" if usuario else str(dialogo.id)


def _eh_imagem(msg) -> str | None:
    """Tipo MIME quando a mensagem traz uma foto ou um arquivo de imagem (figurinhas e vídeos ficam de fora)."""
    if getattr(msg, "photo", None):
        return "image/jpeg"
    doc = getattr(msg, "document", None)
    mime = getattr(doc, "mime_type", None) if doc else None
    if mime in ("image/jpeg", "image/png", "image/webp") and not getattr(msg, "sticker", None) \
            and (getattr(doc, "size", 0) or 0) <= IMAGEM_MAX_BYTES:
        return mime
    return None


async def _coletar(db: Session, reler: bool = False, so_canal: int | None = None) -> dict:
    resumo = {"lidas": 0, "criadas": 0, "duplicadas": 0, "ignoradas": 0, "matches": 0, "erros": [],
              "ia": 0, "pendentes": 0, "imagens_sem_ia": 0}
    orcamento = leitura.Orcamento()
    if ia.configurada():  # o que ficou sem cota nas rodadas anteriores vai primeiro
        anteriores = leitura.reler_pendentes(db, orcamento)
        resumo["criadas"] += anteriores["criadas"]
        resumo["matches"] += anteriores["matches"]
    consulta = select(CanalTelegram).where(CanalTelegram.ativo.is_(True))
    if so_canal:
        consulta = select(CanalTelegram).where(CanalTelegram.id == so_canal)
    canais = db.scalars(consulta).all()
    if not canais:
        raise TelegramNaoConfigurado("Nenhum grupo cadastrado. Adicione em “Grupos do Telegram”.")

    from . import telegram_vendas

    por_conta: dict[int, list] = {}
    for canal in canais:
        por_conta.setdefault(conta_de(canal), []).append(canal)
    for conta, lista in sorted(por_conta.items()):
        try:
            client = await _conectar(conta)
        except TelegramNaoConfigurado as erro:
            if len(por_conta) == 1:
                raise
            for canal in lista:  # a outra conta segue lendo os grupos dela
                canal.ultimo_erro = str(erro)[:300]
            db.commit()
            resumo["erros"].append(str(erro))
            continue
        try:
            await _ler_canais(db, client, conta, lista, reler, resumo, orcamento, telegram_vendas)
        finally:
            await client.disconnect()
    return resumo


async def _ler_canais(db: Session, client, conta: int, canais: list, reler: bool, resumo: dict, orcamento,
                      telegram_vendas) -> None:
    # o login guardado no banco não traz a lista de grupos: carrega antes (necessário para grupos privados)
    await client.get_dialogs()
    for canal in canais:
        await telegram_vendas.vender_se_for_hora(client, conta)  # o comprador não espera a leitura acabar
        ident = canal.identificador
        chave = f"telegram:{ident}:ultimo_id"
        ultimo = 0 if reler else int(ler_estado(db, chave) or 0)
        try:
            entidade = await client.get_entity(_entidade(ident))
            if not canal.nome:
                canal.nome = getattr(entidade, "title", None) or getattr(entidade, "first_name", None)
            mensagens = [
                m async for m in client.iter_messages(
                    entidade, min_id=ultimo, limit=MAXIMO_POR_RODADA if ultimo else PRIMEIRA_LEITURA
                )
            ]
        except Exception as erro:  # grupo inexistente, conta fora do grupo etc.
            log.warning("Falha ao ler %s: %s", ident, erro)
            canal.ultimo_erro = str(erro)[:300]
            db.commit()
            resumo["erros"].append(f"{canal.nome or ident}: {erro}")
            continue

        for msg in reversed(mensagens):  # da mais antiga para a mais nova
            await telegram_vendas.vender_se_for_hora(client, conta)
            texto = msg.message or ""
            resumo["lidas"] += 1
            mime = _eh_imagem(msg)
            imagem = None
            if mime and ia.configurada():
                try:
                    imagem = await client.download_media(msg, file=bytes)
                except Exception as erro:  # mídia expirada, falha de rede: segue só com o texto
                    log.warning("Não baixou a imagem de %s/%s: %s", ident, msg.id, erro)
            elif mime:
                resumo["imagens_sem_ia"] += 1
            if not texto.strip() and not imagem:
                resumo["ignoradas"] += 1
                continue
            usadas_antes = orcamento.usadas
            r = leitura.processar(
                db, fonte="telegram", fonte_detalhe=canal.nome or ident, link_fonte=_link_mensagem(ident, msg.id),
                texto=texto, imagem=imagem, mime=mime, orcamento=orcamento,
            )
            resumo["ia"] += orcamento.usadas - usadas_antes
            if r.motivo == "criada":
                resumo["criadas"] += 1
                resumo["matches"] += r.matches
            elif r.motivo == "duplicada":
                resumo["duplicadas"] += 1
            elif r.motivo == "pendente":
                resumo["pendentes"] += 1
            else:
                resumo["ignoradas"] += 1

        if mensagens:
            gravar_estado(db, chave, str(max(m.id for m in mensagens)))
        canal.ultima_leitura, canal.ultimo_erro = datetime.now(), None
        db.commit()


def coletar(db: Session, reler: bool = False, so_canal: int | None = None) -> dict:
    """Lê as mensagens novas dos grupos ativos.

    reler=True volta a ler as últimas mensagens (útil depois de melhorar a leitura);
    promoções já registradas não se repetem."""
    return asyncio.run(_coletar(db, reler, so_canal))


async def _listar_grupos(conta: int) -> list[dict]:
    client = await _conectar(conta)
    try:
        grupos = []
        async for d in client.iter_dialogs(limit=300):
            if d.is_channel or d.is_group:
                grupos.append({"identificador": _identificador(d), "nome": d.name, "conta": conta,
                               "membros": getattr(d.entity, "participants_count", None)})
        return grupos
    finally:
        await client.disconnect()


def listar_grupos() -> list[dict]:
    """Grupos e canais de que as contas da agência participam (cada um com a conta; o que está nas duas contas
    aparece uma vez, na principal)."""
    grupos, vistos = [], set()
    for conta in conectadas() or [1]:
        for g in asyncio.run(_listar_grupos(conta)):
            if g["identificador"] not in vistos:
                vistos.add(g["identificador"])
                grupos.append(g)
    return grupos


# ---------------------------------------------------------------- conectar uma conta pela página do MVO
# 1) o telefone: o Telegram manda o código no app; 2) o código (e a senha, se a conta tiver verificação em duas
# etapas). Entre um passo e outro, o login em andamento fica guardado (a senha nunca é guardada).


def _chave_login(conta: int) -> str:
    return f"telegram:login:{conta}"


def _chave_info(conta: int) -> str:
    return f"telegram:conta:{conta}"


def info(conta: int) -> dict:
    """Nome e telefone da conta (guardados quando ela foi conectada pelo MVO)."""
    from ..database import SessionLocal

    with SessionLocal() as db:
        try:
            return json.loads(ler_estado(db, _chave_info(conta)) or "{}")
        except ValueError:
            return {}


def contas() -> list[dict]:
    """As contas da agência, para a página: conectada ou não, nome, telefone e o login pela metade."""
    from ..database import SessionLocal

    ligadas = conectadas()
    with SessionLocal() as db:
        lista = []
        for c in CONTAS:
            pendente = _login_pendente(db, c)
            lista.append({"numero": c, "conectada": c in ligadas, **info(c),
                          "esperando": "senha" if pendente.get("senha") else ("codigo" if pendente else None),
                          "telefone_login": pendente.get("telefone")})
        return lista


def _login_pendente(db: Session, conta: int) -> dict:
    try:
        pendente = json.loads(ler_estado(db, _chave_login(conta)) or "{}")
    except ValueError:
        return {}
    if not pendente or time.time() - pendente.get("quando", 0) > 15 * 60:  # o código do Telegram expira
        return {}
    return pendente


def _gravar_login(conta: int, dados: dict | None) -> None:
    from ..database import SessionLocal

    with SessionLocal() as db:
        gravar_estado(db, _chave_login(conta), json.dumps(dados) if dados else "")


def _telefone(texto: str) -> str:
    digitos = re.sub(r"\D", "", texto or "")
    if len(digitos) in (10, 11):  # sem o código do país: Brasil
        digitos = "55" + digitos
    if not 11 <= len(digitos) <= 15:
        raise ValueError("Telefone inválido: use o número com DDD (ex.: 11 91234-5678).")
    return "+" + digitos


def _novo_cliente(sessao: str = ""):
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    api_id, api_hash = _credenciais()
    return TelegramClient(StringSession(sessao), api_id, api_hash)


async def _pedir_codigo(conta: int, telefone: str) -> None:
    client = _novo_cliente()
    await client.connect()
    try:
        enviado = await client.send_code_request(telefone)
        _gravar_login(conta, {"telefone": telefone, "hash": enviado.phone_code_hash,
                              "sessao": client.session.save(), "quando": time.time()})
    finally:
        await client.disconnect()


def pedir_codigo(conta: int, telefone: str) -> str:
    """Passo 1: o Telegram manda o código para o app da conta. Devolve o telefone como ficou (+55...)."""
    if conta not in CONTAS:
        raise ValueError("Conta inválida.")
    telefone = _telefone(telefone)
    try:
        asyncio.run(_pedir_codigo(conta, telefone))
    except (TelegramNaoConfigurado, ValueError):
        raise
    except Exception as erro:
        raise ValueError(_erro_de_login(erro)) from erro
    return telefone


async def _confirmar(conta: int, pendente: dict, codigo: str, senha: str) -> dict:
    from telethon.errors import SessionPasswordNeededError

    client = _novo_cliente(pendente["sessao"])
    await client.connect()
    try:
        if pendente.get("senha"):
            await client.sign_in(password=senha)
        else:
            try:
                await client.sign_in(pendente["telefone"], codigo, phone_code_hash=pendente["hash"])
            except SessionPasswordNeededError:
                if not senha:
                    _gravar_login(conta, {**pendente, "senha": True, "sessao": client.session.save(),
                                          "quando": time.time()})
                    return {"precisa_senha": True}
                await client.sign_in(password=senha)
        eu = await client.get_me()
        dados = {"nome": " ".join(p for p in (eu.first_name, eu.last_name) if p) or None,
                 "usuario": eu.username, "telefone": pendente["telefone"], "id": eu.id}
        salvar_sessao(client.session.save(), conta)
        from ..database import SessionLocal

        with SessionLocal() as db:
            gravar_estado(db, _chave_info(conta), json.dumps(dados))
        _gravar_login(conta, None)
        return dados
    finally:
        await client.disconnect()


def confirmar_codigo(conta: int, codigo: str = "", senha: str = "") -> dict:
    """Passo 2: o código que chegou no Telegram (e a senha da verificação em duas etapas, se pedir). Devolve os dados
    da conta conectada, ou {"precisa_senha": True}."""
    from ..database import SessionLocal

    with SessionLocal() as db:
        pendente = _login_pendente(db, conta)
    if not pendente:
        raise ValueError("O código expirou: peça um novo.")
    codigo = re.sub(r"\D", "", codigo or "")
    if not pendente.get("senha") and not codigo:
        raise ValueError("Digite o código que chegou no Telegram.")
    if pendente.get("senha") and not senha:
        raise ValueError("Digite a senha da verificação em duas etapas.")
    try:
        return asyncio.run(_confirmar(conta, pendente, codigo, senha))
    except Exception as erro:
        raise ValueError(_erro_de_login(erro)) from erro


def cancelar_login(conta: int) -> None:
    _gravar_login(conta, None)


def desconectar(conta: int) -> None:
    """Tira a conta do MVO (os grupos dela param de ser lidos até conectar de novo). Encerra a sessão no Telegram."""
    texto = sessao_salva(conta)
    if texto:
        async def sair():
            client = _novo_cliente(texto)
            await client.connect()
            try:
                await client.log_out()
            finally:
                await client.disconnect()
        try:
            asyncio.run(sair())
        except Exception as erro:  # sem internet, sessão já encerrada: tira do MVO mesmo assim
            log.warning("Não encerrei a sessão da conta %s no Telegram: %s", conta, erro)
    salvar_sessao("", conta)
    from ..database import SessionLocal

    with SessionLocal() as db:
        gravar_estado(db, _chave_info(conta), "")


def _erro_de_login(erro: Exception) -> str:
    nome = type(erro).__name__
    return {
        "PhoneNumberInvalidError": "O Telegram não reconheceu este telefone.",
        "PhoneNumberBannedError": "Este telefone está bloqueado no Telegram.",
        "PhoneCodeInvalidError": "Código errado: confira e digite de novo.",
        "PhoneCodeExpiredError": "O código expirou: peça um novo.",
        "PhoneCodeEmptyError": "Digite o código que chegou no Telegram.",
        "PasswordHashInvalidError": "Senha errada: é a senha da verificação em duas etapas do Telegram.",
        "FloodWaitError": f"O Telegram pediu para esperar {getattr(erro, 'seconds', '')} segundos antes de tentar de novo.",
        "PhoneNumberFloodError": "Muitas tentativas com este telefone: espere um pouco e tente de novo.",
    }.get(nome, str(erro)[:200] or nome)
