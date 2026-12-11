"""Publicação pela API oficial do Instagram. Aceita os dois tipos de token que o painel da Meta gera:

- **Login unificado** (o atual, desde nov/2026: "Configuração da API com login unificado") e login do Facebook: token
  que começa com EAA, servidor graph.facebook.com. A conta vem de /me/assigned_instagram_accounts (as contas que a
  carteira de negócios liberou para o app) ou, no login do Facebook, da página ligada. O token do login unificado é de
  "usuário do sistema" e não vence por padrão (a validade aparece no painel).
- **Login do Instagram** (o anterior): token que começa com IG, servidor graph.instagram.com, conta de /me; vale 60 dias
  e o sistema renova sozinho toda semana (refresh_access_token).

Nos dois, a conta é profissional (Comercial ou Criador de conteúdo), não precisa de página do Facebook e, como o app só
publica na conta da própria agência, não precisa de análise da Meta (acesso padrão).
Publicar é em dois passos: criar o contêiner com o endereço PÚBLICO da imagem (JPEG; o Instagram baixa de lá) e
publicar o contêiner. Story não tem legenda pela API. Carrossel: um contêiner por imagem (de 2 a 10) e um
contêiner CAROUSEL com todos. Limite do Instagram: 100 publicações por dia pela API.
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
GRAPH_INSTAGRAM = "https://graph.instagram.com/v26.0"
GRAPH_FACEBOOK = "https://graph.facebook.com/v26.0"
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
        return ("O token do Instagram venceu, foi cancelado ou foi copiado pela metade. Gere outro no painel do app da "
                "Meta e cole em Configurações → Instagram.")
    if sub == 2207042 or codigo in (4, 9, 17, 32, 613):
        return "O Instagram limitou as publicações por agora (até 100 por dia pela API). Tente mais tarde."
    if sub in (2207052, 2207026) or "fetch" in texto.lower() or "download" in texto.lower():
        return ("O Instagram não conseguiu baixar a imagem. Confira se o endereço do MVO (SITE_URL) abre de fora "
                "e tente de novo.")
    if codigo in (10, 200, 3) or r.status_code == 403:
        return ("A conta não deu permissão para publicar. No painel do app, confira a permissão de publicar "
                "(instagram_content_publish no login unificado, instagram_business_content_publish no login do "
                "Instagram) e gere o token de novo.")
    if codigo == 100 and sub == 33:
        return ("O token não alcança esta conta do Instagram. Confira se a conta é Testador do Instagram no app (convite "
                "aceito) e gere o token de novo.")
    return f"O Instagram recusou ({r.status_code}): {texto}"


def _cabecalho(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _cliente(cliente_http: httpx.Client | None) -> httpx.Client:
    return cliente_http or httpx.Client(timeout=TIMEOUT)


def tipo_do_token(token: str) -> str:
    """IG… é do login do Instagram (graph.instagram.com); EAA… é do login unificado ou do Facebook (graph.facebook.com)."""
    return "instagram" if (token or "").strip().startswith("IG") else "facebook"


def _servidor(conf: dict) -> str:
    return GRAPH_FACEBOOK if conf.get("api") == "facebook" else GRAPH_INSTAGRAM


def _conta_instagram(cliente: httpx.Client, token: str) -> dict:
    r = cliente.get(f"{GRAPH_INSTAGRAM}/me", params={"fields": "user_id,username,account_type"}, headers=_cabecalho(token))
    if r.status_code != 200:
        raise FalhaInstagram(_erro(r))
    dados = r.json()
    conta = str(dados.get("user_id") or dados.get("id") or "")
    if not conta:
        raise FalhaInstagram("O Instagram não devolveu o número da conta. Confira se o token é de uma conta profissional.")
    return {"api": "instagram", "id": conta, "username": (dados.get("username") or "").strip(), "contas": 1}


def _conta_facebook(cliente: httpx.Client, token: str) -> dict:
    """Login unificado: as contas que a carteira de negócios liberou para o app. Login do Facebook: a conta do
    Instagram ligada a uma página."""
    contas: list[str] = []
    r = cliente.get(f"{GRAPH_FACEBOOK}/me/assigned_instagram_accounts", headers=_cabecalho(token))
    if r.status_code == 200:
        contas = [str(c["id"]) for c in (r.json().get("data") or []) if c.get("id")]
    elif r.status_code == 401 or ((r.json() if r.content else {}).get("error") or {}).get("code") == 190:
        raise FalhaInstagram(_erro(r))
    if not contas:
        p = cliente.get(f"{GRAPH_FACEBOOK}/me/accounts", params={"fields": "instagram_business_account"},
                        headers=_cabecalho(token))
        if p.status_code == 200:
            contas = [str((pg.get("instagram_business_account") or {}).get("id")) for pg in (p.json().get("data") or [])
                      if (pg.get("instagram_business_account") or {}).get("id")]
    if not contas:
        if r.status_code != 200:
            raise FalhaInstagram(_erro(r))
        raise FalhaInstagram(
            "O token não dá acesso a nenhuma conta do Instagram. No painel da Meta, confira se a conta da agência está "
            "como Testador do Instagram (com o convite aceito) e se as permissões instagram_basic, "
            "instagram_content_publish e business_management estão prontas para teste; depois gere o token de novo.")
    usuario = ""
    u = cliente.get(f"{GRAPH_FACEBOOK}/{contas[0]}", params={"fields": "username"}, headers=_cabecalho(token))
    if u.status_code == 200:
        usuario = (u.json().get("username") or "").strip()
    return {"api": "facebook", "id": contas[0], "username": usuario, "contas": len(contas)}


def conectar(db: Session, token: str, cliente_http: httpx.Client | None = None) -> dict:
    """Confere o token na Meta e guarda a conta (o número que publica, o @ e o tipo de login)."""
    token = (token or "").strip()
    if not token:
        raise FalhaInstagram("Cole o token de acesso da conta do Instagram.")
    cliente = _cliente(cliente_http)
    try:
        if tipo_do_token(token) == "instagram":
            dados = _conta_instagram(cliente, token)
        else:
            dados = _conta_facebook(cliente, token)
    except httpx.HTTPError as e:
        raise FalhaInstagram("Não consegui falar com o Instagram agora. Tente de novo em instantes.") from e
    except ValueError as e:  # resposta que não é JSON
        raise FalhaInstagram("A Meta respondeu de um jeito inesperado. Tente de novo em instantes.") from e
    finally:
        if cliente_http is None:
            cliente.close()
    gravar(db, "token", token)
    gravar(db, "api", dados["api"])
    gravar(db, "usuario_id", dados["id"])
    gravar(db, "usuario", dados["username"])
    gravar(db, "token_renovado_em", datetime.now().isoformat(timespec="seconds"))
    return dados


def renovar_token(db: Session, cliente_http: httpx.Client | None = None, dias: int = 7,
                  agora: datetime | None = None) -> bool:
    """Renova o token (vale 60 dias a partir da renovação). Só depois de `dias` da última vez: a Meta só renova token
    com mais de 24 horas."""
    conf = configuracao(db)
    if not conectada(conf) or conf.get("api") == "facebook":  # token do login unificado não usa esta renovação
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


def endereco_do_slide(site: str, post: PostInstagram, n: int) -> str:
    return f"{site.rstrip('/')}{CAMINHO_ARTE}{post.token}/{n}.jpg"


def _criar_conteiner(cliente: httpx.Client, servidor: str, conta: str, token: str, corpo: dict) -> str:
    r = cliente.post(f"{servidor}/{conta}/media", json=corpo, headers=_cabecalho(token))
    if r.status_code != 200 or not r.json().get("id"):
        raise FalhaInstagram(_erro(r))
    return str(r.json()["id"])


def _esperar(cliente: httpx.Client, servidor: str, conteiner: str, token: str, espera: float, tentativas: int) -> None:
    """A imagem costuma ficar pronta na hora; o Instagram pede para conferir antes de publicar."""
    for _ in range(tentativas):
        s = cliente.get(f"{servidor}/{conteiner}", params={"fields": "status_code"}, headers=_cabecalho(token))
        situacao = s.json().get("status_code") if s.status_code == 200 else None
        if situacao in (None, "FINISHED"):
            return
        if situacao in ("ERROR", "EXPIRED"):
            raise FalhaInstagram("O Instagram não aceitou a imagem (o contêiner deu erro). Tente criar a arte de novo.")
        time.sleep(espera)


def _conteiner_do_carrossel(db: Session, post: PostInstagram, site: str, cliente: httpx.Client, servidor: str,
                            conta: str, token: str, espera: float, tentativas: int) -> str:
    """Carrossel: um contêiner por imagem (is_carousel_item) e o contêiner CAROUSEL com todos, na ordem."""
    from . import canva
    from .carrosseis import garantir_slides

    # o do Canva já tem as imagens prontas (exportadas de lá); o do MVO é redesenhado se o texto mudou
    slides = canva.slides(db, post) if canva.eh_do_canva(post) else garantir_slides(db, post)
    db.commit()  # o Instagram baixa as imagens pelo endereço público: precisam estar gravadas
    if not 2 <= len(slides) <= 10:
        raise FalhaInstagram("O carrossel precisa ter de 2 a 10 imagens.")
    filhos = [_criar_conteiner(cliente, servidor, conta, token,
                               {"image_url": endereco_do_slide(site, post, s.ordem), "is_carousel_item": True})
              for s in slides]
    for filho in filhos:
        _esperar(cliente, servidor, filho, token, espera, tentativas)
    corpo = {"media_type": "CAROUSEL", "children": ",".join(filhos)}
    if post.legenda:
        corpo["caption"] = post.legenda
    return _criar_conteiner(cliente, servidor, conta, token, corpo)


def publicar(db: Session, post: PostInstagram, site: str, cliente_http: httpx.Client | None = None,
             espera: float = 2.0, tentativas: int = 8) -> PostInstagram:
    """Publica o post (feed, story ou carrossel). Em erro, o post fica "falhou" com o motivo e a exceção sobe."""
    conf = configuracao(db)
    if not conectada(conf):
        raise FalhaInstagram("Conecte a conta do Instagram em Configurações → Instagram.")
    if not site:
        raise FalhaInstagram("Falta o endereço do MVO na internet (SITE_URL): o Instagram busca a imagem por ele.")
    from . import canva

    carrossel = post.modelo == "carrossel" or canva.eh_carrossel_do_canva(db, post)
    if not carrossel and not post.imagem:
        raise FalhaInstagram("A imagem deste post não está mais guardada. Crie a arte de novo.")
    token, conta, servidor = conf["token"], conf["usuario_id"], _servidor(conf)
    post.status, post.erro = "publicando", None
    cliente = _cliente(cliente_http)
    try:
        if carrossel:
            conteiner = _conteiner_do_carrossel(db, post, site, cliente, servidor, conta, token, espera, tentativas)
        else:
            corpo = {"image_url": endereco_da_arte(site, post)}
            if post.formato == "story":
                corpo["media_type"] = "STORIES"
            elif post.legenda:
                corpo["caption"] = post.legenda
            conteiner = _criar_conteiner(cliente, servidor, conta, token, corpo)
        _esperar(cliente, servidor, conteiner, token, espera, tentativas)
        r = cliente.post(f"{servidor}/{conta}/media_publish", json={"creation_id": conteiner}, headers=_cabecalho(token))
        if r.status_code != 200 or not r.json().get("id"):
            raise FalhaInstagram(_erro(r))
        post.media_id = str(r.json()["id"])
        try:
            p = cliente.get(f"{servidor}/{post.media_id}", params={"fields": "permalink"}, headers=_cabecalho(token))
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
