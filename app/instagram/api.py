"""Publicação pela API oficial do Instagram (Instagram API com login do Instagram, graph.instagram.com).

- Conta: profissional (Comercial ou Criador de conteúdo). Não precisa de página do Facebook.
- App da Meta só para a conta da própria agência: acesso padrão, sem análise da Meta (App Review).
- O token sai do painel do app (Instagram → Configuração da API → Gerar tokens de acesso) e vale 60 dias; o sistema
  renova sozinho toda semana (refresh_access_token), então não vence enquanto o MVO estiver no ar.
- Publicar é em dois passos: criar o contêiner com o endereço PÚBLICO da imagem (JPEG; o Instagram baixa de lá) e
  publicar o contêiner. Story não tem legenda pela API. Limite do Instagram: 100 publicações por dia pela API.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta

import httpx
from sqlalchemy.orm import Session

from ..models import PostInstagram
from .conf import configuracao, conectada, gravar

log = logging.getLogger(__name__)
GRAPH = "https://graph.instagram.com/v26.0"
RENOVAR = "https://graph.instagram.com/refresh_access_token"
TIMEOUT = 30
CAMINHO_ARTE = "/instagram/arte/"


class FalhaInstagram(RuntimeError):
    """Mensagem já em português, para a tela."""


def _erro(r: httpx.Response) -> str:
    try:
        e = r.json().get("error") or {}
    except ValueError:
        e = {}
    codigo, sub = e.get("code"), e.get("error_subcode")
    texto = (e.get("error_user_msg") or e.get("message") or r.text or "")[:220]
    if codigo == 190 or r.status_code == 401:
        return ("O token do Instagram venceu ou foi cancelado. Gere outro no painel do app da Meta e cole em "
                "Configurações → Instagram.")
    if sub == 2207042 or codigo in (4, 9, 17, 32, 613):
        return "O Instagram limitou as publicações por agora (até 100 por dia pela API). Tente mais tarde."
    if sub in (2207052, 2207026) or "fetch" in texto.lower() or "download" in texto.lower():
        return ("O Instagram não conseguiu baixar a imagem. Confira se o endereço do MVO (SITE_URL) abre de fora "
                "e tente de novo.")
    if codigo in (10, 200, 3) or r.status_code == 403:
        return ("A conta não deu permissão para publicar. No painel do app, gere o token de novo marcando a "
                "permissão de publicar conteúdo (instagram_business_content_publish).")
    return f"O Instagram recusou ({r.status_code}): {texto}"


def _cabecalho(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _cliente(cliente_http: httpx.Client | None) -> httpx.Client:
    return cliente_http or httpx.Client(timeout=TIMEOUT)


def conectar(db: Session, token: str, cliente_http: httpx.Client | None = None) -> dict:
    """Confere o token na Meta e guarda a conta (o número que publica e o @)."""
    token = (token or "").strip()
    if not token:
        raise FalhaInstagram("Cole o token de acesso da conta do Instagram.")
    cliente = _cliente(cliente_http)
    try:
        r = cliente.get(f"{GRAPH}/me", params={"fields": "user_id,username,account_type"}, headers=_cabecalho(token))
    except httpx.HTTPError as e:
        raise FalhaInstagram("Não consegui falar com o Instagram agora. Tente de novo em instantes.") from e
    finally:
        if cliente_http is None:
            cliente.close()
    if r.status_code != 200:
        raise FalhaInstagram(_erro(r))
    dados = r.json()
    usuario_id = str(dados.get("user_id") or dados.get("id") or "")
    if not usuario_id:
        raise FalhaInstagram("O Instagram não devolveu o número da conta. Confira se o token é de uma conta profissional.")
    gravar(db, "token", token)
    gravar(db, "usuario_id", usuario_id)
    gravar(db, "usuario", (dados.get("username") or "").strip())
    gravar(db, "token_renovado_em", datetime.now().isoformat(timespec="seconds"))
    return dados


def renovar_token(db: Session, cliente_http: httpx.Client | None = None, dias: int = 7,
                  agora: datetime | None = None) -> bool:
    """Renova o token (vale 60 dias a partir da renovação). Só depois de `dias` da última vez: a Meta só renova token
    com mais de 24 horas."""
    conf = configuracao(db)
    if not conectada(conf):
        return False
    agora = agora or datetime.now()
    try:
        ultima = datetime.fromisoformat(conf.get("token_renovado_em") or "")
    except ValueError:
        ultima = agora - timedelta(days=dias + 1)
    if agora - ultima < timedelta(days=dias):
        return False
    cliente = _cliente(cliente_http)
    try:
        r = cliente.get(RENOVAR, params={"grant_type": "ig_refresh_token", "access_token": conf["token"]})
    except httpx.HTTPError:
        log.warning("Instagram: não consegui renovar o token agora")
        return False
    finally:
        if cliente_http is None:
            cliente.close()
    if r.status_code != 200 or not r.json().get("access_token"):
        log.warning("Instagram: renovação do token recusada: %s", _erro(r))
        return False
    gravar(db, "token", r.json()["access_token"])
    gravar(db, "token_renovado_em", agora.isoformat(timespec="seconds"))
    return True


def endereco_da_arte(site: str, post: PostInstagram) -> str:
    return f"{site.rstrip('/')}{CAMINHO_ARTE}{post.token}.jpg"


def publicar(db: Session, post: PostInstagram, site: str, cliente_http: httpx.Client | None = None,
             espera: float = 2.0, tentativas: int = 8) -> PostInstagram:
    """Publica o post (feed ou story). Em erro, o post fica "falhou" com o motivo e a exceção sobe."""
    conf = configuracao(db)
    if not conectada(conf):
        raise FalhaInstagram("Conecte a conta do Instagram em Configurações → Instagram.")
    if not site:
        raise FalhaInstagram("Falta o endereço do MVO na internet (SITE_URL): o Instagram busca a imagem por ele.")
    if not post.imagem:
        raise FalhaInstagram("A imagem deste post não está mais guardada. Crie a arte de novo.")
    token, conta = conf["token"], conf["usuario_id"]
    corpo = {"image_url": endereco_da_arte(site, post)}
    if post.formato == "story":
        corpo["media_type"] = "STORIES"
    elif post.legenda:
        corpo["caption"] = post.legenda
    post.status, post.erro = "publicando", None
    cliente = _cliente(cliente_http)
    try:
        r = cliente.post(f"{GRAPH}/{conta}/media", json=corpo, headers=_cabecalho(token))
        if r.status_code != 200 or not r.json().get("id"):
            raise FalhaInstagram(_erro(r))
        conteiner = r.json()["id"]
        for _ in range(tentativas):  # imagem costuma ficar pronta na hora; o Instagram pede para conferir
            s = cliente.get(f"{GRAPH}/{conteiner}", params={"fields": "status_code"}, headers=_cabecalho(token))
            situacao = s.json().get("status_code") if s.status_code == 200 else None
            if situacao in (None, "FINISHED"):
                break
            if situacao in ("ERROR", "EXPIRED"):
                raise FalhaInstagram("O Instagram não aceitou a imagem (o contêiner deu erro). Tente criar a arte de novo.")
            time.sleep(espera)
        r = cliente.post(f"{GRAPH}/{conta}/media_publish", json={"creation_id": conteiner}, headers=_cabecalho(token))
        if r.status_code != 200 or not r.json().get("id"):
            raise FalhaInstagram(_erro(r))
        post.media_id = str(r.json()["id"])
        try:
            p = cliente.get(f"{GRAPH}/{post.media_id}", params={"fields": "permalink"}, headers=_cabecalho(token))
            post.permalink = (p.json().get("permalink") or "")[:400] if p.status_code == 200 else None
        except (httpx.HTTPError, ValueError):
            post.permalink = None
    except httpx.HTTPError as e:
        post.status, post.erro = "falhou", "Não consegui falar com o Instagram agora. Tente de novo em instantes."
        raise FalhaInstagram(post.erro) from e
    except FalhaInstagram as e:
        post.status, post.erro = "falhou", str(e)[:400]
        raise
    finally:
        if cliente_http is None:
            cliente.close()
    post.status, post.publicado_em, post.agendado_para = "publicado", datetime.now(), None
    return post
