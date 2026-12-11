"""Canva no Instagram do MVO (11/12/2026): editar as artes no Canva e publicar pelo MVO o que a equipe fez lá.

Pedido do dono: "integre tipo o Canva para as postagens do Instagram, para que a gente também possa fazer".

Como funciona (API Connect do Canva, grátis):
- A agência cria uma integração no Developer Portal do Canva (pública, em rascunho: só a própria conta usa e não
  precisa de análise nem de plano pago), cola o Client ID e o Client secret em Configurações → Instagram e clica em
  "Conectar ao Canva" (OAuth com PKCE). Os tokens ficam cifrados; o de renovação troca a cada uso.
- **Editar no Canva** (arte pronta do MVO): a imagem sobe como asset, vira um design do tamanho do post e abre no Canva.
  Depois, **Trazer do Canva** exporta em JPG e troca a imagem do post.
- **Do Canva** (post feito do zero lá): lista os designs da conta; o escolhido é exportado e vira um post pronto
  para aprovar (uma página: foto; de 2 a 10 páginas: carrossel).
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import quote, urlencode

import httpx
from PIL import Image
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from .. import cripto
from ..models import EstadoColetor, PostInstagram, SlideInstagram
from ..servicos import gravar_estado

API = "https://api.canva.com/rest/v1"
AUTORIZAR = "https://www.canva.com/api/oauth/authorize"
ESCOPOS = "asset:read asset:write design:content:read design:content:write design:meta:read profile:read"
CAMINHO_RETORNO = "/instagram/canva/retorno"
PREFIXO = "canva:"
CIFRADOS = ("client_secret", "acesso", "renovacao", "pedido")
CAMPOS = ("client_id", "client_secret", "acesso", "renovacao", "expira", "usuario", "pedido", "conectado_em")
TIMEOUT = 30
MODELO = "canva"   # PostInstagram.modelo dos posts que vieram do Canva
TAMANHOS = {"feed": (1080, 1350), "story": (1080, 1920)}
MAX_PAGINAS = 10   # o carrossel do Instagram aceita até 10 imagens
_trava = threading.Lock()   # o token de renovação só vale uma vez: duas renovações juntas derrubariam a conexão


class FalhaCanva(Exception):
    """Erro com a mensagem para mostrar à equipe."""


# ---------------------------------------------------------------- configuração guardada


def configuracao(db: Session) -> dict[str, str]:
    guardado = dict(db.execute(select(EstadoColetor.chave, EstadoColetor.valor)
                               .where(EstadoColetor.chave.in_([PREFIXO + c for c in CAMPOS]))).all())
    conf = {}
    for campo in CAMPOS:
        valor = guardado.get(PREFIXO + campo) or ""
        if campo in CIFRADOS and valor:
            try:
                valor = cripto.decifrar(valor) or ""
            except cripto.SenhaIlegivel:
                valor = ""
        conf[campo] = valor
    return conf


def gravar(db: Session, campo: str, valor: str) -> None:
    if campo in CIFRADOS and valor:
        valor = cripto.cifrar(valor) or ""
    gravar_estado(db, PREFIXO + campo, valor or "")


def tem_credenciais(conf: dict) -> bool:
    return bool(conf.get("client_id") and conf.get("client_secret"))


def conectado(conf: dict) -> bool:
    return bool(tem_credenciais(conf) and conf.get("renovacao"))


def salvar_credenciais(db: Session, client_id: str, client_secret: str) -> None:
    """Client ID e secret da integração. Secret em branco: fica o que já estava (nunca é mostrado). Trocar o
    Client ID desconecta (os tokens são da integração antiga)."""
    client_id = "".join((client_id or "").split())   # copiado com espaço ou quebra de linha no meio
    conf = configuracao(db)
    if client_id and client_id != conf.get("client_id"):
        desconectar(db)
        gravar(db, "client_id", client_id[:120])
    if (client_secret or "").strip():
        gravar(db, "client_secret", client_secret.strip()[:400])


def desconectar(db: Session) -> None:
    for campo in ("acesso", "renovacao", "expira", "usuario", "pedido", "conectado_em"):
        gravar(db, campo, "")


# ---------------------------------------------------------------- conexão (OAuth com PKCE)


def _b64url(dados: bytes) -> str:
    return base64.urlsafe_b64encode(dados).rstrip(b"=").decode()


def endereco_de_retorno(site: str) -> str:
    return site.rstrip("/") + CAMINHO_RETORNO


def endereco_para_conectar(db: Session, site: str) -> str:
    """O endereço do Canva onde a pessoa autoriza o MVO. Guarda o state e o verificador (vale 15 minutos)."""
    conf = configuracao(db)
    if not tem_credenciais(conf):
        raise FalhaCanva("Cole o Client ID e o Client secret da integração do Canva e salve antes de conectar.")
    verificador = _b64url(secrets.token_bytes(48))
    state = secrets.token_urlsafe(24)
    gravar(db, "pedido", json.dumps({"state": state, "verificador": verificador, "em": time.time()}))
    desafio = _b64url(hashlib.sha256(verificador.encode()).digest())
    return AUTORIZAR + "?" + urlencode({
        "code_challenge": desafio, "code_challenge_method": "s256", "scope": ESCOPOS, "response_type": "code",
        "client_id": conf["client_id"], "state": state, "redirect_uri": endereco_de_retorno(site),
    }, quote_via=quote)   # espaços como %20, como no link que o próprio painel do Canva gera (com "+" o Canva recusa)


def _pedir_token(conf: dict, corpo: dict, cliente: httpx.Client) -> dict:
    credenciais = base64.b64encode(f"{conf['client_id']}:{conf['client_secret']}".encode()).decode()
    r = cliente.post(f"{API}/oauth/token", data=corpo, headers={"Authorization": f"Basic {credenciais}"})
    if r.status_code != 200:
        raise FalhaCanva(_erro(r, "O Canva recusou a conexão"))
    return r.json()


def _guardar_tokens(db: Session, dados: dict) -> str:
    acesso = dados.get("access_token") or ""
    if not acesso:
        raise FalhaCanva("O Canva não devolveu o acesso. Tente conectar de novo.")
    gravar(db, "acesso", acesso)
    if dados.get("refresh_token"):
        gravar(db, "renovacao", dados["refresh_token"])
    validade = int(dados.get("expires_in") or 3600)
    gravar(db, "expira", (datetime.now() + timedelta(seconds=max(validade - 120, 60))).isoformat(timespec="seconds"))
    db.commit()   # o token de renovação antigo já não vale: o novo precisa ficar gravado na hora
    return acesso


def concluir_conexao(db: Session, code: str, state: str, site: str, cliente_http: httpx.Client | None = None) -> str:
    """Volta do Canva: troca o código pelos tokens. Devolve o nome da conta do Canva."""
    conf = configuracao(db)
    try:
        pedido = json.loads(conf.get("pedido") or "{}")
    except ValueError:
        pedido = {}
    if not pedido or not state or not secrets.compare_digest(str(pedido.get("state", "")), state):
        raise FalhaCanva("O pedido de conexão não confere (ou já foi usado). Clique em Conectar ao Canva de novo.")
    if time.time() - float(pedido.get("em") or 0) > 15 * 60:
        raise FalhaCanva("O pedido de conexão expirou. Clique em Conectar ao Canva de novo.")
    gravar(db, "pedido", "")
    cliente = cliente_http or httpx.Client(timeout=TIMEOUT)
    try:
        dados = _pedir_token(conf, {"grant_type": "authorization_code", "code": code,
                                    "code_verifier": pedido["verificador"],
                                    "redirect_uri": endereco_de_retorno(site)}, cliente)
        acesso = _guardar_tokens(db, dados)
        nome = ""
        try:
            r = cliente.get(f"{API}/users/me/profile", headers={"Authorization": f"Bearer {acesso}"})
            if r.status_code == 200:
                nome = ((r.json().get("profile") or {}).get("display_name") or "")[:80]
        except (httpx.HTTPError, ValueError):
            pass
        gravar(db, "usuario", nome)
        gravar(db, "conectado_em", datetime.now().isoformat(timespec="seconds"))
        db.commit()
        return nome
    except httpx.HTTPError as e:
        raise FalhaCanva("Não consegui falar com o Canva agora. Tente de novo em instantes.") from e
    finally:
        if cliente_http is None:
            cliente.close()


def _acesso(db: Session, cliente: httpx.Client) -> str:
    """O token de acesso válido; renova quando está para vencer."""
    with _trava:
        db.expire_all()
        conf = configuracao(db)
        if not conectado(conf):
            raise FalhaCanva("Conecte o Canva em Configurações → Instagram.")
        try:
            vence = datetime.fromisoformat(conf.get("expira") or "")
        except ValueError:
            vence = datetime.min
        if conf.get("acesso") and vence > datetime.now():
            return conf["acesso"]
        try:
            dados = _pedir_token(conf, {"grant_type": "refresh_token", "refresh_token": conf["renovacao"]}, cliente)
        except FalhaCanva as e:
            raise FalhaCanva(f"{e} Conecte o Canva de novo em Configurações → Instagram.") from e
        return _guardar_tokens(db, dados)


# ---------------------------------------------------------------- chamadas à API


def _erro(r: httpx.Response, prefixo: str = "O Canva respondeu com erro") -> str:
    try:
        corpo = r.json()
        msg = corpo.get("message") or corpo.get("error_description") or corpo.get("error") or ""
        codigo = corpo.get("code") or ""
    except ValueError:
        msg, codigo = "", ""
    if r.status_code == 401:
        return "O Canva não reconheceu a conexão. Conecte o Canva de novo em Configurações → Instagram."
    if r.status_code == 403 or codigo in ("permission_denied", "missing_scope"):
        return ("O Canva negou a permissão. No Developer Portal, marque os escopos da lista de Configurações → Instagram "
                "e conecte de novo.")
    if r.status_code == 429:
        return "O Canva pediu para esperar um pouco (muitas chamadas seguidas). Tente de novo em um minuto."
    return f"{prefixo} ({r.status_code}){': ' + str(msg)[:200] if msg else '.'}"


class _Conexao:
    """Um cliente HTTP com o token do Canva; renova uma vez se o Canva disser que o token venceu."""

    def __init__(self, db: Session, cliente_http: httpx.Client | None = None):
        self.db, self._proprio = db, cliente_http is None
        self.cliente = cliente_http or httpx.Client(timeout=TIMEOUT)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        if self._proprio:
            self.cliente.close()

    def pedir(self, metodo: str, caminho: str, **kw) -> dict:
        for tentativa in (1, 2):
            cabecalhos = {**kw.pop("headers", {}), "Authorization": f"Bearer {_acesso(self.db, self.cliente)}"}
            try:
                r = self.cliente.request(metodo, API + caminho, headers=cabecalhos, **kw)
            except httpx.HTTPError as e:
                raise FalhaCanva("Não consegui falar com o Canva agora. Tente de novo em instantes.") from e
            if r.status_code == 401 and tentativa == 1:   # venceu antes da hora: renova e tenta de novo
                gravar(self.db, "expira", "")
                self.db.commit()
                kw["headers"] = {k: v for k, v in cabecalhos.items() if k != "Authorization"}
                continue
            if r.status_code not in (200, 201, 202):
                raise FalhaCanva(_erro(r))
            return r.json()
        raise FalhaCanva("O Canva não reconheceu a conexão.")

    def esperar(self, caminho: str, espera: float = 1.0, tentativas: int = 40) -> dict:
        """Os trabalhos do Canva (envio, exportação) são assíncronos: pergunta até terminar."""
        for _ in range(tentativas):
            job = self.pedir("GET", caminho).get("job") or {}
            if job.get("status") == "success":
                return job
            if job.get("status") == "failed":
                erro = job.get("error") or {}
                if erro.get("code") == "license_required":
                    raise FalhaCanva("O design usa um elemento pago do Canva: troque o elemento ou use um gratuito.")
                raise FalhaCanva(f"O Canva não conseguiu terminar: {erro.get('message') or erro.get('code') or 'erro'}.")
            time.sleep(espera)
        raise FalhaCanva("O Canva está demorando. Tente de novo em um minuto.")


@dataclass
class Design:
    id: str
    titulo: str
    editar: str
    miniatura: str
    paginas: int
    atualizado: datetime | None


def _design(d: dict) -> Design:
    quando = d.get("updated_at")
    return Design(id=str(d.get("id") or ""), titulo=(d.get("title") or "Sem título")[:120],
                  editar=(d.get("urls") or {}).get("edit_url") or "", miniatura=(d.get("thumbnail") or {}).get("url") or "",
                  paginas=int(d.get("page_count") or 1),
                  atualizado=datetime.fromtimestamp(quando) if isinstance(quando, (int, float)) else None)


def designs(db: Session, busca: str = "", cliente_http: httpx.Client | None = None, limite: int = 30) -> list[Design]:
    """Os designs da conta do Canva, do mais recente para o mais antigo (ou pela busca)."""
    params = {"limit": str(max(1, min(limite, 100))), "sort_by": "relevance" if busca.strip() else "modified_descending"}
    if busca.strip():
        params["query"] = busca.strip()[:255]
    with _Conexao(db, cliente_http) as c:
        return [_design(d) for d in c.pedir("GET", "/designs", params=params).get("items") or []]


def design(db: Session, design_id: str, cliente_http: httpx.Client | None = None) -> Design:
    with _Conexao(db, cliente_http) as c:
        return _design(c.pedir("GET", f"/designs/{design_id}").get("design") or {})


def _enviar_imagem(c: _Conexao, dados: bytes, nome: str) -> str:
    """Sobe a imagem para a biblioteca do Canva e devolve o id do asset."""
    meta = json.dumps({"name_base64": base64.b64encode(nome[:50].encode()).decode()})
    job = c.pedir("POST", "/asset-uploads", content=dados,
                  headers={"Content-Type": "application/octet-stream", "Asset-Upload-Metadata": meta}).get("job") or {}
    if job.get("status") != "success":
        job = c.esperar(f"/asset-uploads/{job.get('id')}")
    asset = (job.get("asset") or {}).get("id")
    if not asset:
        raise FalhaCanva("O Canva não guardou a imagem. Tente de novo.")
    return asset


def criar_design(db: Session, titulo: str, formato: str = "feed", imagem: bytes | None = None,
                 cliente_http: httpx.Client | None = None) -> Design:
    """Um design do tamanho do post (feed 1080×1350, story 1080×1920), com a imagem dentro quando houver."""
    largura, altura = TAMANHOS.get(formato, TAMANHOS["feed"])
    corpo: dict = {"design_type": {"type": "custom", "width": largura, "height": altura},
                   "title": (titulo or "Post do Instagram")[:255]}
    with _Conexao(db, cliente_http) as c:
        if imagem:
            corpo["asset_id"] = _enviar_imagem(c, imagem, f"MVO {titulo}"[:50])
        return _design(c.pedir("POST", "/designs", json=corpo).get("design") or {})


def exportar(db: Session, design_id: str, cliente_http: httpx.Client | None = None, espera: float = 1.0) -> list[bytes]:
    """As páginas do design em JPG (até 10), na ordem."""
    with _Conexao(db, cliente_http) as c:
        job = c.pedir("POST", "/exports", json={"design_id": design_id,
                                                "format": {"type": "jpg", "quality": 92,
                                                           "pages": list(range(1, MAX_PAGINAS + 1))}}).get("job") or {}
        if job.get("status") != "success":
            job = c.esperar(f"/exports/{job.get('id')}", espera=espera)
        enderecos = job.get("urls") or []
        if not enderecos:
            raise FalhaCanva("O Canva não devolveu as imagens do design.")
        paginas = []
        for endereco in enderecos[:MAX_PAGINAS]:
            try:
                r = c.cliente.get(endereco)   # endereço assinado do próprio Canva: sem o token
            except httpx.HTTPError as e:
                raise FalhaCanva("Não consegui baixar a imagem do Canva. Tente de novo.") from e
            if r.status_code != 200:
                raise FalhaCanva("Não consegui baixar a imagem do Canva. Tente de novo.")
            paginas.append(r.content)
        return paginas


# ---------------------------------------------------------------- imagens do Canva → posts


def preparar_jpeg(dados: bytes) -> tuple[bytes, int, int]:
    """JPEG em RGB (o Instagram só aceita JPEG), com no máximo 1440 px de largura."""
    try:
        img = Image.open(io.BytesIO(dados))
        img.load()
    except Exception as e:  # noqa: BLE001  (arquivo que o Pillow não abre)
        raise FalhaCanva("A imagem que veio do Canva não abriu.") from e
    img = img.convert("RGB")
    if img.width > 1440:
        img = img.resize((1440, round(img.height * 1440 / img.width)), Image.LANCZOS)
    saida = io.BytesIO()
    img.save(saida, "JPEG", quality=92, optimize=True)
    return saida.getvalue(), img.width, img.height


def formato_da_imagem(largura: int, altura: int, paginas: int = 1) -> str:
    """feed (de 4:5 em pé até 1,91:1 deitado) ou story (9:16, uma página só). Fora disso o Instagram recusa."""
    proporcao = largura / altura
    if 0.79 <= proporcao <= 1.92:
        return "feed"
    if abs(proporcao - 9 / 16) < 0.02 and paginas == 1:
        return "story"
    raise FalhaCanva(f"O Instagram não aceita esse tamanho ({largura}×{altura}). Use 1080×1350 (feed, em pé), "
                     "1080×1080 (quadrado) ou 1080×1920 (story, só uma página).")


def slides(db: Session, post: PostInstagram) -> list[SlideInstagram]:
    return list(db.scalars(select(SlideInstagram).where(SlideInstagram.post_id == post.id)
                           .order_by(SlideInstagram.ordem)))


def eh_do_canva(post: PostInstagram) -> bool:
    return post.modelo == MODELO


def eh_carrossel_do_canva(db: Session, post: PostInstagram) -> bool:
    return eh_do_canva(post) and len(slides(db, post)) > 1


def guardar_paginas(db: Session, post: PostInstagram, paginas: list[bytes]) -> None:
    """As páginas exportadas viram a imagem do post (uma) ou os slides do carrossel (2 a 10)."""
    prontas = [preparar_jpeg(p) for p in paginas[:MAX_PAGINAS]]
    formato = formato_da_imagem(prontas[0][1], prontas[0][2], len(prontas))
    if len(prontas) > 1:
        for _, largura, altura in prontas[1:]:
            formato_da_imagem(largura, altura, len(prontas))
    db.execute(delete(SlideInstagram).where(SlideInstagram.post_id == post.id))
    post.imagem, post.formato = prontas[0][0], formato
    _anotar(post, trazido=int(time.time()))   # muda o endereço da miniatura: o navegador não mostra a imagem antiga
    if len(prontas) > 1:
        db.add_all(SlideInstagram(post_id=post.id, ordem=n, versao=MODELO, imagem=dados)
                   for n, (dados, _, _) in enumerate(prontas))
    db.flush()


def importar(db: Session, design_id: str, quem: str, legenda: str = "", cliente_http: httpx.Client | None = None,
             espera: float = 1.0) -> PostInstagram:
    """Um design do Canva vira um post pronto para aprovar."""
    d = design(db, design_id, cliente_http)
    paginas = exportar(db, design_id, cliente_http, espera=espera)
    post = PostInstagram(modelo=MODELO, status="pronto", criado_por=(quem or "")[:80], titulo=f"Canva · {d.titulo}"[:200],
                         legenda=(legenda or "").strip()[:2200])
    ligar_design(post, design_id)
    db.add(post)
    db.flush()
    guardar_paginas(db, post, paginas)
    return post


def design_do_post(post: PostInstagram) -> str:
    """O design do Canva ligado ao post ("" se não tem)."""
    try:
        dados = json.loads(post.conteudo or "{}")
    except ValueError:
        return ""
    return str(dados.get("canva_design") or "") if isinstance(dados, dict) else ""


def _anotar(post: PostInstagram, **valores) -> None:
    try:
        dados = json.loads(post.conteudo or "{}") if post.conteudo else {}
    except ValueError:
        dados = {}
    if not isinstance(dados, dict):
        dados = {}
    dados.update({f"canva_{k}": v for k, v in valores.items()})
    post.conteudo = json.dumps(dados, ensure_ascii=False)


def ligar_design(post: PostInstagram, design_id: str) -> None:
    """Guarda no post qual design do Canva é dele (para o "Trazer do Canva")."""
    _anotar(post, design=design_id)


def versao(post: PostInstagram) -> str:
    """Muda a cada "Trazer do Canva" (vai no endereço da miniatura)."""
    try:
        dados = json.loads(post.conteudo or "{}")
    except ValueError:
        return ""
    return str(dados.get("canva_trazido") or "") if isinstance(dados, dict) else ""
