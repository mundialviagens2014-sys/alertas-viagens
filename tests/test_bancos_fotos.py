"""Vários bancos de fotos ao mesmo tempo: Pixabay, Pexels, Unsplash, Wikimedia Commons e Flickr (Openverse)."""
from io import BytesIO

import httpx
import pytest
from PIL import Image

from app.instagram import fotos
from app.models import FotoDestino


def _jpeg() -> bytes:
    saida = BytesIO()
    Image.new("RGB", (1200, 800), (30, 90, 160)).save(saida, format="JPEG")
    return saida.getvalue()


PIXABAY = {"hits": [{"id": 1, "largeImageURL": "https://pixabay.com/get/a.jpg", "webformatURL": "https://pixabay.com/get/a_640.jpg",
                     "user": "joao", "pageURL": "https://pixabay.com/photos/a-1/", "imageWidth": 3000, "imageHeight": 2000}]}
UNSPLASH = {"results": [{"id": "u1", "width": 4000, "height": 3000, "alt_description": "praia",
                         "urls": {"raw": "https://images.unsplash.com/photo-1?ixid=x", "small": "https://images.unsplash.com/photo-1?w=400"},
                         "links": {"html": "https://unsplash.com/photos/u1",
                                   "download_location": "https://api.unsplash.com/photos/u1/download?ixid=x"},
                         "user": {"name": "Maria Sol"}}]}
WIKIMEDIA = {"query": {"pages": {
    "10": {"pageid": 10, "index": 1, "imageinfo": [{
        "thumburl": "https://upload.wikimedia.org/wikipedia/commons/thumb/a/ab/Fatima.jpg/1600px-Fatima.jpg",
        "url": "https://upload.wikimedia.org/wikipedia/commons/a/ab/Fatima.jpg", "width": 4000, "height": 3000,
        "mime": "image/jpeg", "descriptionurl": "https://commons.wikimedia.org/wiki/File:Fatima.jpg",
        "extmetadata": {"LicenseShortName": {"value": "CC BY-SA 4.0"}, "Artist": {"value": "<a href='x'>Ana &amp; Rui</a>"},
                        "ObjectName": {"value": "Santuário de Fátima"}}}]},
    "11": {"pageid": 11, "index": 2, "imageinfo": [{
        "thumburl": "https://upload.wikimedia.org/x/1600px-b.jpg", "width": 4000, "height": 3000, "mime": "image/jpeg",
        "extmetadata": {"LicenseShortName": {"value": "CC BY-NC 2.0"}}}]},    # não comercial: fica de fora
    "12": {"pageid": 12, "index": 3, "imageinfo": [{
        "thumburl": "https://upload.wikimedia.org/x/1600px-c.jpg", "width": 4000, "height": 3000, "mime": "image/jpeg",
        "extmetadata": {"LicenseShortName": {"value": "Public domain"}, "Artist": {"value": "Fulano"}}}]},
}}}
OPENVERSE = {"results": [
    {"id": "o1", "url": "https://live.staticflickr.com/1/abc_b.jpg", "thumbnail": "https://api.openverse.org/v1/images/o1/thumb/",
     "creator": "viajante", "license": "by", "license_version": "2.0", "foreign_landing_url": "https://www.flickr.com/photos/x/1",
     "width": 1600, "height": 1000, "title": "Gramado"},
    {"id": "o2", "url": "https://evil.example.com/x.jpg", "license": "cc0"},   # fora do Flickr: fica de fora
    {"id": "o3", "url": "https://live.staticflickr.com/1/nd.jpg", "license": "by-nd"},   # não pode editar: fora
]}


class Bancos:
    def __init__(self, falhar=()):
        self.falhar, self.pedidos = set(falhar), []

    def __call__(self, r: httpx.Request) -> httpx.Response:
        self.pedidos.append(r)
        host = r.url.host
        if host in self.falhar:
            return httpx.Response(503)
        if host == "pixabay.com" and r.url.path == "/api/":
            return httpx.Response(200, json=PIXABAY)
        if host == "api.unsplash.com" and r.url.path == "/search/photos":
            assert r.headers["authorization"] == "Client-ID chave-u"
            return httpx.Response(200, json=UNSPLASH)
        if host == "api.unsplash.com":
            return httpx.Response(200, json={"url": "x"})
        if host == "commons.wikimedia.org":
            assert "MVO" in r.headers["user-agent"]
            return httpx.Response(200, json=WIKIMEDIA)
        if host == "api.openverse.org":
            assert r.url.params["license"] == "cc0,pdm,by,by-sa"
            return httpx.Response(200, json=OPENVERSE)
        return httpx.Response(200, content=_jpeg())


CONF = {"pixabay": "chave-p", "unsplash": "chave-u", "wikimedia": "1", "openverse": "1"}


@pytest.fixture()
def site(db):
    from fastapi.testclient import TestClient

    from app.main import app
    with TestClient(app) as cliente:
        cliente.post("/login", data={"login": "admin", "senha": "admin123"})
        yield cliente


@pytest.fixture(autouse=True)
def limpar():
    fotos._buscas.clear()
    fotos._opcoes.clear()


def test_quais_bancos_estao_ligados():
    assert [n for n, _ in fotos.ligados(CONF)] == ["pixabay", "unsplash", "openverse", "wikimedia"]
    assert fotos.ligados({"wikimedia": "0", "openverse": ""}) == []
    assert fotos.nome_bancos({"pixabay": "x", "wikimedia": "1"}) == "Pixabay e Wikimedia Commons"
    assert fotos.nome_bancos(CONF) == "Pixabay, Unsplash, Flickr e Wikimedia Commons"


def test_busca_em_todos_e_mistura():
    with httpx.Client(transport=httpx.MockTransport(Bancos())) as c:
        achadas = fotos.buscar_fotos(CONF, "Fátima", quantidade=5, cliente_http=c, retrato=False)
    assert [f["servico"] for f in achadas[:4]] == ["pixabay", "unsplash", "openverse", "wikimedia"]
    wiki = [f for f in achadas if f["servico"] == "wikimedia"]
    assert [(f["licenca"], f["fotografo"]) for f in wiki] == [("CC BY-SA 4.0", "Ana & Rui"), ("Public domain", "Fulano")]
    assert wiki[0]["miniatura"].endswith("/400px-Fatima.jpg")
    assert [f["id"] for f in achadas if f["servico"] == "openverse"] == ["o1"]
    assert all("aviso" not in f for f in achadas)   # o aviso da Unsplash leva a chave: não vai para a tela
    assert all(fotos.endereco_valido(f["servico"], f["foto"]) for f in achadas)


def test_um_banco_fora_do_ar_nao_atrapalha():
    with httpx.Client(transport=httpx.MockTransport(Bancos(falhar={"api.unsplash.com", "commons.wikimedia.org"}))) as c:
        achadas = fotos.buscar_fotos(CONF, "Gramado", cliente_http=c)
    assert {f["servico"] for f in achadas} == {"pixabay", "openverse"}
    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(503))) as c, \
            pytest.raises(fotos.FotoFalhou):
        fotos.buscar_fotos({"wikimedia": "1"}, "Gramado", cliente_http=c)


def test_unsplash_avisa_download_e_credito(db):
    bancos = Bancos()
    with httpx.Client(transport=httpx.MockTransport(bancos)) as c:
        opcao = next(f for f in fotos.buscar_fotos({"unsplash": "chave-u"}, "praia", cliente_http=c) if f["servico"] == "unsplash")
        # a tela devolve só o básico; o aviso vem do que a busca guardou
        foto = fotos.baixar(db, "lugar:praia", "Praia", {k: opcao[k] for k in ("foto", "id", "fotografo", "link")},
                            "unsplash", cliente_http=c)
    avisos = [r for r in bancos.pedidos if r.url.path == "/photos/u1/download"]
    assert len(avisos) == 1 and avisos[0].url.params["client_id"] == "chave-u"
    assert foto.credito == "Foto: Maria Sol / Unsplash" and fotos.credito_obrigatorio(foto)


def test_wikimedia_cc_by_leva_licenca_e_credito_obrigatorio(db):
    with httpx.Client(transport=httpx.MockTransport(Bancos())) as c:
        achadas = fotos.buscar_fotos({"wikimedia": "1"}, "Fátima", cliente_http=c)
        by, livre = achadas[0], achadas[1]
        foto = fotos.baixar(db, "lugar:fatima", "Fátima", {"foto": by["foto"], "id": by["id"], "fotografo": by["fotografo"]},
                            "wikimedia", cliente_http=c)
        dominio = fotos.baixar(db, "lugar:fatima", "Fátima", {"foto": livre["foto"], "id": livre["id"],
                                                              "fotografo": livre["fotografo"]}, "wikimedia", cliente_http=c)
    assert foto.credito == "Foto: Ana & Rui / Wikimedia Commons (CC BY-SA 4.0)" and fotos.credito_obrigatorio(foto)
    assert not fotos.credito_obrigatorio(dominio)
    assert not fotos.credito_obrigatorio(FotoDestino(fonte="pixabay", credito="Foto: joao / Pixabay"))


def test_legenda_poe_credito_obrigatorio_mesmo_desligado(db):
    from datetime import date, timedelta

    from app.instagram import posts
    from app.models import Promocao
    p = Promocao(fonte="manual", tipo="passagem", origem="FOR", destino="LIS", preco=2000.0,
                 data_inicio=date.today() + timedelta(days=30))
    db.add(p)
    db.commit()
    foto = FotoDestino(chave="LIS", nome="Lisboa", fonte="wikimedia", credito="Foto: Ana / Wikimedia Commons (CC BY 4.0)",
                       dados=_jpeg(), escolhida=True)
    conf = {"creditar_foto": "0", "legenda": "✈️ {trecho}"}   # sem {credito} na legenda e crédito desligado
    d = posts.dados_da_promocao(db, p, conf)
    assert posts.legenda(p, d, conf, foto).endswith("📷 Foto: Ana / Wikimedia Commons (CC BY 4.0)")
    foto.fonte, foto.credito = "pixabay", "Foto: joao / Pixabay"
    assert "joao" not in posts.legenda(p, d, conf, foto)


def test_configuracao_salva_os_bancos(db):
    from app.instagram.conf import configuracao, salvar
    salvar(db, {"unsplash": "minha-chave", "wikimedia": "1", "openverse": "0"})
    conf = configuracao(db)
    assert (conf["unsplash"], conf["wikimedia"], conf["openverse"]) == ("minha-chave", "1", "0")
    from app.servicos import ler_estado
    assert "minha-chave" not in (ler_estado(db, "instagram:unsplash") or "")   # cifrada


def test_busca_de_fotos_no_editor_do_site(site, monkeypatch):
    from app.instagram.conf import salvar
    from app.database import SessionLocal
    with SessionLocal() as s:
        salvar(s, {"pixabay": "chave-p", "unsplash": "chave-u", "wikimedia": "1"})
    original = httpx.Client

    def cliente(*a, **kw):
        kw["transport"] = httpx.MockTransport(Bancos())
        return original(*a, **kw)
    monkeypatch.setattr(httpx, "Client", cliente)
    r = site.get("/site/fotos/busca?busca=Fátima").json()
    servicos = {f["servico"] for f in r["fotos"]}
    # o site não mostra o autor: Unsplash e CC BY ficam de fora; Pixabay e domínio público entram
    assert "unsplash" not in servicos and "pixabay" in servicos
    assert all("BY" not in (f.get("licenca") or "") for f in r["fotos"])
    pix = next(f for f in r["fotos"] if f["servico"] == "pixabay")
    d = site.post("/site/fotos/baixar", json={"servico": "pixabay", "foto": pix["foto"]}).json()
    assert d["imagem"].startswith("data:image/jpeg;base64,")
    assert site.post("/site/fotos/baixar", json={"servico": "pixabay", "foto": "https://evil.example.com/x.jpg"}).status_code == 400
