"""Canva no Instagram (11/12): conexão OAuth com PKCE, editar a arte no Canva, trazer de volta e importar designs.
O Canva é simulado com respostas no formato da documentação da API Connect."""
import base64
import hashlib
import io
import json
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.instagram import api, canva
from app.main import app
from app.models import PostInstagram, SlideInstagram


def _jpeg(largura=1080, altura=1350, cor=(20, 90, 200)) -> bytes:
    saida = io.BytesIO()
    Image.new("RGB", (largura, altura), cor).save(saida, "JPEG")
    return saida.getvalue()


class CanvaFalso:
    """Responde como a API do Canva e guarda o que foi pedido."""

    def __init__(self, paginas=None):
        self.pedidos, self.trocas_de_token = [], 0
        self.paginas = paginas or [_jpeg()]
        self.renovacao = "renova-1"

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.pedidos.append((req.method, req.url.path, req))
        caminho = req.url.path
        if caminho == "/rest/v1/oauth/token":
            corpo = parse_qs(req.content.decode())
            assert req.headers["authorization"] == "Basic " + base64.b64encode(b"OC-cliente:segredo-do-canva").decode()
            if corpo["grant_type"] == ["refresh_token"]:
                if corpo["refresh_token"] != [self.renovacao]:   # o de renovação só vale uma vez
                    return httpx.Response(400, json={"error": "invalid_grant"})
            self.trocas_de_token += 1
            self.renovacao = f"renova-{self.trocas_de_token + 1}"
            return httpx.Response(200, json={"access_token": f"acesso-{self.trocas_de_token}", "refresh_token": self.renovacao,
                                             "expires_in": 14400, "token_type": "Bearer"})
        if req.url.host == "export-download.canva.com":   # endereço assinado: sem o token do Canva
            assert "authorization" not in req.headers
            n = int(caminho.rsplit("/p", 1)[1].split(".")[0])
            return httpx.Response(200, content=self.paginas[n])
        assert req.headers["authorization"].startswith("Bearer acesso-")
        if caminho == "/rest/v1/users/me/profile":
            return httpx.Response(200, json={"profile": {"display_name": "Mundial Viagens"}})
        if caminho == "/rest/v1/asset-uploads":
            assert req.headers["content-type"] == "application/octet-stream"
            meta = json.loads(req.headers["asset-upload-metadata"])
            assert base64.b64decode(meta["name_base64"]).decode().startswith("MVO")
            return httpx.Response(200, json={"job": {"id": "up-1", "status": "in_progress"}})
        if caminho == "/rest/v1/asset-uploads/up-1":
            return httpx.Response(200, json={"job": {"id": "up-1", "status": "success", "asset": {"id": "asset-9"}}})
        if caminho == "/rest/v1/designs" and req.method == "POST":
            corpo = json.loads(req.content)
            self.design_criado = corpo
            return httpx.Response(200, json={"design": {"id": "DES1", "title": corpo.get("title"),
                                                        "urls": {"edit_url": "https://www.canva.com/design/DES1/edit"}}})
        if caminho == "/rest/v1/designs" and req.method == "GET":
            return httpx.Response(200, json={"items": [
                {"id": "DES2", "title": "Promo Lisboa", "page_count": len(self.paginas), "updated_at": 1797000000,
                 "thumbnail": {"url": "https://document-export.canva.com/miniatura.png"},
                 "urls": {"edit_url": "https://www.canva.com/design/DES2/edit"}}]})
        if caminho.startswith("/rest/v1/designs/"):
            design_id = caminho.rsplit("/", 1)[1]
            return httpx.Response(200, json={"design": {"id": design_id, "title": "Promo Lisboa", "page_count": len(self.paginas),
                                                        "urls": {"edit_url": f"https://www.canva.com/design/{design_id}/edit"}}})
        if caminho == "/rest/v1/exports":
            corpo = json.loads(req.content)
            assert corpo["format"]["type"] == "jpg" and 1 <= corpo["format"]["quality"] <= 100
            return httpx.Response(200, json={"job": {"id": "exp-1", "status": "in_progress"}})
        if caminho == "/rest/v1/exports/exp-1":
            return httpx.Response(200, json={"job": {"id": "exp-1", "status": "success",
                                                     "urls": [f"https://export-download.canva.com/p{n}.jpg" for n in range(len(self.paginas))]}})
        return httpx.Response(404, json={"message": "não simulado"})


@pytest.fixture
def falso(monkeypatch):
    f = CanvaFalso()
    original = httpx.Client

    def cliente(*a, **kw):
        kw.pop("transport", None)
        return original(*a, transport=httpx.MockTransport(f), **kw)

    monkeypatch.setattr(canva.httpx, "Client", cliente)
    monkeypatch.setattr(canva.time, "sleep", lambda s: None)
    return f


@pytest.fixture
def site(db):
    with TestClient(app) as cliente:
        cliente.post("/login", data={"login": "admin", "senha": "admin123"})
        yield cliente


def _conectar(site, falso) -> None:
    r = site.post("/configuracoes/instagram/canva", data={"acao": "conectar", "client_id": "OC-cliente",
                                                           "client_secret": "segredo-do-canva"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith(canva.AUTORIZAR)
    assert "scope=asset%3Aread%20asset%3Awrite" in r.headers["location"] and "+" not in r.headers["location"]
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["code_challenge_method"] == ["s256"] and q["client_id"] == ["OC-cliente"] and q["response_type"] == ["code"]
    assert set(q["scope"][0].split()) == {"asset:read", "asset:write", "design:content:read", "design:content:write",
                                          "design:meta:read", "profile:read"}
    assert q["redirect_uri"][0].endswith("/instagram/canva/retorno")
    # volta do Canva: o state confere e o verificador bate com o desafio (PKCE)
    r = site.get(f"/instagram/canva/retorno?code=codigo-1&state={q['state'][0]}")
    assert "Canva conectado (Mundial Viagens)" in r.text
    troca = [p for p in falso.pedidos if p[1] == "/rest/v1/oauth/token"][0][2]
    verificador = parse_qs(troca.content.decode())["code_verifier"][0]
    desafio = base64.urlsafe_b64encode(hashlib.sha256(verificador.encode()).digest()).rstrip(b"=").decode()
    assert desafio == q["code_challenge"][0]


def test_conectar_ao_canva(db, site, falso):
    tela = site.get("/configuracoes/instagram").text
    assert 'id="canva"' in tela and "Conectar ao Canva" in tela and "/instagram/canva/retorno" in tela
    _conectar(site, falso)
    conf = canva.configuracao(db)
    assert canva.conectado(conf) and conf["usuario"] == "Mundial Viagens" and conf["renovacao"] == "renova-2"
    # o secret e os tokens ficam cifrados no banco (nunca em texto) e não voltam para a tela
    from app.models import EstadoColetor
    guardados = {e.chave: e.valor for e in db.query(EstadoColetor).filter(EstadoColetor.chave.like("canva:%"))}
    assert "segredo-do-canva" not in guardados["canva:client_secret"] and "acesso-1" not in guardados["canva:acesso"]
    tela = site.get("/configuracoes/instagram").text
    assert "segredo-do-canva" not in tela and "acesso-1" not in tela and "conectado" in tela
    # state errado (ou repetido) não conecta
    r = site.get("/instagram/canva/retorno?code=x&state=outro")
    assert "não confere" in r.text
    r = site.get("/instagram/canva/retorno?error=access_denied")
    assert "não foi autorizada" in r.text
    # o acesso vencido é renovado com o token de renovação (que troca a cada uso)
    canva.gravar(db, "expira", "2000-01-01T00:00:00")
    db.commit()
    assert [d.titulo for d in canva.designs(db)] == ["Promo Lisboa"]
    db.expire_all()
    assert canva.configuracao(db)["renovacao"] == "renova-3"
    site.post("/configuracoes/instagram/canva", data={"acao": "desconectar"})
    db.expire_all()
    assert not canva.conectado(canva.configuracao(db))


def test_editar_a_arte_no_canva_e_trazer_de_volta(db, site, falso):
    _conectar(site, falso)
    post = PostInstagram(titulo="Fortaleza → Lisboa · R$ 2.389", modelo="destaque", formato="feed", status="pronto",
                         imagem=_jpeg(cor=(200, 30, 30)), legenda="Legenda da promo")
    db.add(post)
    db.commit()
    tela = site.get("/instagram").text
    assert f'formaction="/instagram/post/{post.id}/canva"' in tela and 'formtarget="_blank"' in tela
    assert "Do Canva" in tela
    r = site.post(f"/instagram/post/{post.id}/canva", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "https://www.canva.com/design/DES1/edit"
    assert falso.design_criado == {"design_type": {"type": "custom", "width": 1080, "height": 1350},
                                   "title": "Fortaleza → Lisboa · R$ 2.389", "asset_id": "asset-9"}
    db.expire_all()
    assert canva.design_do_post(db.get(PostInstagram, post.id)) == "DES1"
    # abrir de novo não cria outro design
    antes = len([p for p in falso.pedidos if p[1] == "/rest/v1/designs" and p[0] == "POST"])
    site.post(f"/instagram/post/{post.id}/canva", follow_redirects=False)
    assert len([p for p in falso.pedidos if p[1] == "/rest/v1/designs" and p[0] == "POST"]) == antes

    # trazer: a imagem do post vira a exportada do Canva (azul), a legenda fica
    r = site.post(f"/instagram/post/{post.id}/canva/trazer")
    assert "A imagem do Canva entrou no post" in r.text
    db.expire_all()
    post = db.get(PostInstagram, post.id)
    assert post.modelo == "canva" and post.legenda == "Legenda da promo" and post.formato == "feed"
    assert Image.open(io.BytesIO(post.imagem)).getpixel((10, 10))[2] > 150
    assert f"/instagram/post/{post.id}.jpg?v=" in site.get("/instagram").text

    # publicado: o Instagram baixa a imagem nova pelo endereço público
    assert site.get(f"{api.CAMINHO_ARTE}{post.token}.jpg").content == post.imagem


def test_importar_design_do_canva(db, site, falso):
    _conectar(site, falso)
    tela = site.get("/instagram/canva").text
    assert "Promo Lisboa" in tela and 'value="DES2"' in tela and "https://document-export.canva.com/miniatura.png" in tela
    # uma página: post de feed pronto para aprovar, com a legenda escrita na hora
    r = site.post("/instagram/canva/importar", data={"design_id": "DES2", "legenda": "Lisboa em promoção!"})
    assert "virou um post em Prontos para aprovar" in r.text
    post = db.query(PostInstagram).filter_by(modelo="canva").one()
    assert (post.status, post.formato, post.titulo, post.legenda) == ("pronto", "feed", "Canva · Promo Lisboa", "Lisboa em promoção!")
    # várias páginas: carrossel com os slides guardados (o Instagram baixa cada um)
    falso.paginas = [_jpeg(cor=(n * 60, 10, 10)) for n in range(3)]
    r = site.post("/instagram/canva/importar", data={"design_id": "DES2"})
    assert "virou um carrossel com 3 imagens" in r.text
    carrossel = db.query(PostInstagram).filter_by(modelo="canva").order_by(PostInstagram.id.desc()).first()
    slides = db.query(SlideInstagram).filter_by(post_id=carrossel.id).order_by(SlideInstagram.ordem).all()
    assert len(slides) == 3 and carrossel.imagem == slides[0].imagem
    assert canva.eh_carrossel_do_canva(db, carrossel)
    assert site.get(f"{api.CAMINHO_ARTE}{carrossel.token}/2.jpg").content == slides[2].imagem
    assert "Canva · carrossel com 3 imagens" in site.get("/instagram").text
    # story é uma página só; tamanho que o Instagram não aceita é recusado com a explicação
    falso.paginas = [_jpeg(1080, 1920)]
    site.post("/instagram/canva/importar", data={"design_id": "DES2"})
    assert db.query(PostInstagram).filter_by(modelo="canva").order_by(PostInstagram.id.desc()).first().formato == "story"
    falso.paginas = [_jpeg(1080, 3000)]
    r = site.post("/instagram/canva/importar", data={"design_id": "DES2"})
    assert "não aceita esse tamanho (1080×3000)" in r.text


def test_publicar_carrossel_do_canva(db):
    """O carrossel do Canva publica com as imagens exportadas (não é redesenhado como o do MVO)."""
    post = PostInstagram(modelo="canva", status="pronto", titulo="Canva · X", legenda="L")
    db.add(post)
    db.flush()
    canva.guardar_paginas(db, post, [_jpeg(), _jpeg()])
    db.commit()
    pedidos = []

    def meta(req: httpx.Request) -> httpx.Response:
        pedidos.append(req)
        if req.url.path.endswith("/media"):
            return httpx.Response(200, json={"id": f"c{len(pedidos)}"})
        if req.url.path.endswith("/media_publish"):
            return httpx.Response(200, json={"id": "999"})
        return httpx.Response(200, json={"status_code": "FINISHED", "permalink": "https://instagram.com/p/x"})

    from app.instagram import conf as ig_conf
    ig_conf.gravar(db, "token", "IGAAteste")
    ig_conf.gravar(db, "usuario_id", "123")
    db.commit()
    api.publicar(db, post, "https://mvo.exemplo.com", cliente_http=httpx.Client(transport=httpx.MockTransport(meta)), espera=0)
    corpos = [json.loads(r.content) for r in pedidos if r.url.path.endswith("/media")]
    assert [c.get("image_url") for c in corpos[:2]] == [f"https://mvo.exemplo.com{api.CAMINHO_ARTE}{post.token}/{n}.jpg" for n in (0, 1)]
    assert corpos[2]["media_type"] == "CAROUSEL" and post.status == "publicado"


def test_sem_canva_ligado(db, site):
    assert "O Canva ainda não está ligado" in site.get("/instagram/canva").text
    assert "Editar no Canva" not in site.get("/instagram").text
    r = site.post("/configuracoes/instagram/canva", data={"acao": "conectar"})
    assert "Cole o Client ID e o Client secret" in r.text
