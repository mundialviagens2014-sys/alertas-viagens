"""Carrossel "Guia de viagem": desenho dos slides, texto com destaque, IA (Gemini simulado), fotos (Pixabay simulado),
publicação como CAROUSEL (Meta simulada), as telas e a limpeza."""
import io
import json
import zipfile
from datetime import datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.config import settings
from app.instagram import api, carrosseis
from app.instagram import carrossel as cr
from app.instagram.conf import gravar
from app.main import app
from app.models import FotoDestino, PostInstagram, SlideInstagram


@pytest.fixture()
def site(db):
    with TestClient(app) as cliente:
        cliente.post("/login", data={"login": "admin", "senha": "admin123"})
        yield cliente


def _jpeg(cor=(40, 120, 200), tamanho=(1600, 1000)) -> bytes:
    saida = io.BytesIO()
    Image.new("RGB", tamanho, cor).save(saida, "JPEG")
    return saida.getvalue()


def _conteudo(**extra) -> dict:
    c = {
        "destino": "Lençóis Maranhenses", "tema": "Principais passeios", "marca": "Mundial Viagens", "serie": "Guia de viagem",
        "capa": {"titulo": "Vai para os *Lençóis Maranhenses*?", "subtitulo": "Principais *passeios* que precisa fazer",
                 "chamada": "Arraste para o lado"},
        "itens": [{"nome": "Atins", "texto": "Rio, dunas, praia e lagoas num só lugar, com menos gente por perto.",
                   "dica": "Para chegar às lagoas, contrate uma agência ou guia."},
                  {"nome": "Rio Preguiças", "texto": "Passeio de lancha até Caburé, com parada em Vassouras e Mandacaru.",
                   "dica": ""}],
        "final": {"frase": "Os *Lençóis* têm programa para *todo tipo de viajante*.",
                  "pergunta": "Salva esse post e me conta: qual desses você faria primeiro?",
                  "salvar": "Salve pra ver depois!", "contato": "Fale com a gente e planeje sua próxima viagem!"},
    }
    c.update(extra)
    return cr.normalizar(c)


# ---------------------------------------------------------------- desenho


def test_texto_com_destaque():
    p = cr.palavras("Vai para os *Lençóis Maranhenses*?")
    assert [w.trechos for w in p] == [[("Vai", False)], [("para", False)], [("os", False)], [("Lençóis", True)],
                                      [("Maranhenses", True), ("?", False)]]
    # asterisco sozinho não deixa o resto todo em destaque
    assert all(not forte for w in cr.palavras("5* hotel bom") for _, forte in w.trechos)
    assert cr.sem_marcas("*Lisboa* é linda") == "Lisboa é linda"
    longo = cr.bloco("palavra " * 80, cr.CORPO, 40, 30, 500, 2)
    assert len(longo.linhas) == 2 and longo.linhas[-1][-1].trechos[-1][0].endswith("…")


def test_slides_em_1080_por_1350_com_e_sem_foto():
    c = _conteudo()
    assert [t for t, _ in cr.slides(c)] == ["capa", "item", "item", "final"]
    foto = Image.open(io.BytesIO(_jpeg()))
    for n in range(4):
        for f in (foto, None):
            img = cr.desenhar(c, n, f)
            assert img.size == (1080, 1350) and img.mode == "RGB"
            assert img.getpixel((5, 5)) == (255, 255, 255)  # fundo branco
    # a cor de destaque aparece no rodapé (o nome da agência)
    img = cr.desenhar(_conteudo(cor="laranja"), 0)
    recorte = img.crop((64, 1270, 400, 1310)).getcolors(100000)
    assert any(abs(c[0] - 226) < 30 and abs(c[2] - 30) < 40 for _, c in recorte)


def test_conteudo_normalizado_e_versoes():
    c = cr.normalizar({"cor": "roxo", "itens": [{"nome": "x" * 300}] * 12, "capa": {"foco": "130", "foto": "abc"}})
    assert c["cor"] == "turquesa" and len(c["itens"]) == cr.MAX_ITENS and len(c["itens"][0]["nome"]) == 50
    assert c["capa"]["foco"] == 100 and c["capa"]["foto"] is None
    assert len(cr.slides(c)) == 10  # o máximo do Instagram
    a = _conteudo()
    b = cr.copia(a)
    b["itens"][1]["texto"] = "outro"
    assert cr.versao(a, 0) == cr.versao(b, 0) and cr.versao(a, 2) != cr.versao(b, 2) and cr.versao(a) != cr.versao(b)
    assert cr.novo("Lisboa", "Praias imperdíveis", 4)["capa"]["titulo"] == "Vai para *Lisboa*?"
    assert cr.novo("Lisboa", "Principais passeios que precisa fazer", 4)["capa"]["subtitulo"] == \
        "Principais *passeios* que precisa fazer"


def test_mexer_nos_itens():
    c = _conteudo()
    c2, foco = carrosseis.mexer_nos_itens(c, "descer:0")
    assert [i["nome"] for i in c2["itens"]] == ["Rio Preguiças", "Atins"] and foco == 1
    c3, _ = carrosseis.mexer_nos_itens(c2, "adicionar")
    assert len(c3["itens"]) == 3 and c3["itens"][2]["busca"] == "Lençóis Maranhenses"
    c4, _ = carrosseis.mexer_nos_itens(c3, "remover:0")
    assert [i["nome"] for i in c4["itens"]] == ["Atins", ""]
    um = cr.normalizar({**c, "itens": [c["itens"][0]]})
    assert len(carrosseis.mexer_nos_itens(um, "remover:0")[0]["itens"]) == 1  # não fica sem nenhum
    cheio = cr.normalizar({**c, "itens": c["itens"] * 4})
    assert len(carrosseis.mexer_nos_itens(cheio, "adicionar")[0]["itens"]) == cr.MAX_ITENS


# ---------------------------------------------------------------- IA e fotos


def _gemini(resposta: dict):
    pedidos = []

    def responder(pedido: httpx.Request) -> httpx.Response:
        pedidos.append(json.loads(pedido.content))
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(resposta)}]}}]})

    return httpx.Client(transport=httpx.MockTransport(responder)), pedidos


RESPOSTA_IA = {
    "capa_titulo": "Vai para *Jericoacoara*?", "capa_subtitulo": "Principais *passeios* que precisa fazer",
    "itens": [{"nome": "Pedra Furada", "texto": "O cartão-postal da vila, a uma caminhada pela praia.",
               "dica": "Vá na maré baixa.", "busca_foto": "Pedra Furada Jericoacoara"},
              {"nome": "Lagoa do Paraíso", "texto": "Redes dentro d'água e água morna.", "dica": "Chegue cedo.",
               "busca_foto": "Lagoa do Paraíso Ceará"},
              {"nome": "Duna do Pôr do Sol", "texto": "O pôr do sol mais famoso do Ceará.", "dica": "Leve água.",
               "busca_foto": "Jericoacoara duna"},
              {"nome": "Sobra", "texto": "x", "dica": "x", "busca_foto": "x"}],
    "final_frase": "*Jeri* tem programa para *todo tipo de viajante*.",
    "final_pergunta": "Salva esse post e me conta: qual você faria primeiro?",
    "legenda": "Jeri em 3 paradas ☀️ Chame a gente no direct para montar a viagem.",
    "hashtags": "#jericoacoara #ceara #viagem",
}


def test_escrever_com_ia(db, monkeypatch):
    monkeypatch.setattr(settings, "gemini_api_key", "chave-teste")
    cliente, pedidos = _gemini(RESPOSTA_IA)
    base = cr.novo("Jericoacoara", "Principais passeios", 3, "azul", "Mundial Viagens")
    base["capa"]["foto"], base["itens"][0]["foto"], base["final"]["foto"] = 11, 12, 13
    c, legenda = carrosseis.escrever_com_ia("Jericoacoara", "Principais passeios", 3, base, "#mundialviagens #viagem",
                                            cliente_http=cliente)
    assert "Jericoacoara" in pedidos[0]["contents"][0]["parts"][0]["text"]
    assert "exatamente 3" in pedidos[0]["contents"][0]["parts"][0]["text"]
    assert [i["nome"] for i in c["itens"]] == ["Pedra Furada", "Lagoa do Paraíso", "Duna do Pôr do Sol"]
    assert c["itens"][0]["busca"] == "Pedra Furada Jericoacoara" and c["capa"]["titulo"] == "Vai para *Jericoacoara*?"
    assert (c["cor"], c["marca"]) == ("azul", "Mundial Viagens")
    # capa e final mantêm a foto; os lugares mudaram, então as fotos deles saem para buscar de novo
    assert (c["capa"]["foto"], c["final"]["foto"], c["itens"][0]["foto"]) == (11, 13, None)
    assert legenda.startswith("Jeri em 3 paradas") and legenda.endswith("#jericoacoara #ceara #viagem #mundialviagens")
    monkeypatch.setattr(settings, "gemini_api_key", "")
    with pytest.raises(carrosseis.IAIndisponivel, match="GEMINI_API_KEY"):
        carrosseis.escrever_com_ia("Jericoacoara", "x", 3)


def _pixabay(pedidos: list):
    def responder(pedido: httpx.Request) -> httpx.Response:
        pedidos.append(pedido)
        if pedido.url.path == "/api/":
            q = pedido.url.params["q"]
            assert pedido.url.params["orientation"] == "horizontal"
            n = abs(hash(q)) % 1000
            return httpx.Response(200, json={"hits": [
                {"id": 1, "largeImageURL": "https://pixabay.com/get/comum.jpg", "user": "ana", "pageURL": "https://pixabay.com/p/1/"},
                {"id": 2000 + n, "largeImageURL": f"https://pixabay.com/get/{n}.jpg", "user": "bia", "pageURL": "https://pixabay.com/p/2/"}]})
        return httpx.Response(200, content=_jpeg())
    return responder


def test_preencher_fotos_sem_repetir(db):
    pedidos = []
    cliente = httpx.Client(transport=httpx.MockTransport(_pixabay(pedidos)))
    c = _conteudo()
    assert carrosseis.preencher_fotos(db, c, {"pixabay": "chave"}, cliente_http=cliente) == 4
    ids = [s["foto"] for _, s in cr.slides(c)]
    assert all(ids) and len(set(ids)) == 4
    externos = [db.get(FotoDestino, i).externo_id for i in ids]
    assert externos.count("1") == 1  # a primeira opção (igual em todas as buscas) vai só num slide
    assert {db.get(FotoDestino, i).chave for i in ids} == {"carrossel"}
    # foto do carrossel não vira a foto do destino das promoções
    assert not db.get(FotoDestino, ids[0]).escolhida
    # sem chave do banco de fotos: nada
    assert carrosseis.preencher_fotos(db, _conteudo(), {}) == 0


# ---------------------------------------------------------------- publicar


class Meta:
    def __init__(self):
        self.pedidos: list[httpx.Request] = []
        self.n = 0

    def __call__(self, pedido: httpx.Request) -> httpx.Response:
        self.pedidos.append(pedido)
        caminho = pedido.url.path
        if caminho.endswith("/media") and pedido.method == "POST":
            self.n += 1
            return httpx.Response(200, json={"id": f"c-{self.n}"})
        if "/c-" in caminho:
            return httpx.Response(200, json={"status_code": "FINISHED"})
        if caminho.endswith("/media_publish"):
            return httpx.Response(200, json={"id": "m-9"})
        if caminho.endswith("/m-9"):
            return httpx.Response(200, json={"permalink": "https://www.instagram.com/p/CARR/"})
        return httpx.Response(404, json={"error": {"message": "?"}})

    def corpos(self, fim: str) -> list[dict]:
        return [json.loads(p.content or b"{}") for p in self.pedidos if p.url.path.endswith(fim) and p.method == "POST"]


def _conectar(db):
    for campo, valor in (("token", "IGAA-teste"), ("usuario_id", "178"), ("usuario", "mundialviagens"),
                         ("token_renovado_em", datetime.now().isoformat(timespec="seconds"))):
        gravar(db, campo, valor)
    db.commit()


def test_publicar_carrossel(db):
    _conectar(db)
    post = carrosseis.criar(db, _conteudo(), "Ana", "Legenda do carrossel")
    post.status = "pronto"
    db.commit()
    meta = Meta()
    api.publicar(db, post, "https://mvo.exemplo.com.br", cliente_http=httpx.Client(transport=httpx.MockTransport(meta)),
                 espera=0)
    corpos = meta.corpos("/media")
    assert [c["image_url"] for c in corpos[:4]] == [f"https://mvo.exemplo.com.br/instagram/arte/{post.token}/{n}.jpg"
                                                    for n in range(4)]
    assert all(c["is_carousel_item"] is True for c in corpos[:4])
    assert corpos[4] == {"media_type": "CAROUSEL", "children": "c-1,c-2,c-3,c-4", "caption": "Legenda do carrossel"}
    assert meta.corpos("/media_publish") == [{"creation_id": "c-5"}]
    assert (post.status, post.permalink) == ("publicado", "https://www.instagram.com/p/CARR/")
    slides = carrosseis.slides_guardados(db, post)
    assert [s.ordem for s in slides] == [0, 1, 2, 3] and post.imagem == slides[0].imagem


def test_imagens_refeitas_quando_o_texto_muda(db):
    post = carrosseis.criar(db, _conteudo(), "Ana")
    primeira = [s.imagem for s in carrosseis.garantir_slides(db, post)]
    assert [s.imagem for s in carrosseis.garantir_slides(db, post)] == primeira  # nada mudou: as mesmas
    c = carrosseis.conteudo(post)
    c["itens"][0]["texto"] = "Outro texto"
    carrosseis.gravar(post, c)
    depois = carrosseis.garantir_slides(db, post)
    assert depois[1].imagem != primeira[1] and len(depois) == 4


# ---------------------------------------------------------------- telas


def test_telas_do_carrossel(db, site):
    assert "Novo carrossel" in site.get("/instagram").text
    tela = site.get("/instagram/carrossel/novo")
    assert tela.status_code == 200 and "Começar em branco" in tela.text
    r = site.post("/instagram/carrossel/novo", data={"destino": "Jericoacoara", "tema": "Praias imperdíveis",
                                                     "itens": "3", "cor": "verde", "acao": "branco"}, follow_redirects=False)
    assert r.status_code == 303
    post = db.query(PostInstagram).one()
    assert r.headers["location"] == f"/instagram/carrossel/{post.id}" and post.status == "rascunho"
    c = carrosseis.conteudo(post)
    assert (len(c["itens"]), c["cor"], c["capa"]["titulo"]) == (3, "verde", "Vai para *Jericoacoara*?")
    editor = site.get(f"/instagram/carrossel/{post.id}")
    assert editor.status_code == 200 and 'name="item_2_nome"' in editor.text and "Reescrever" not in editor.text

    # salvamento automático: devolve as versões novas dos slides
    antes = cr.versao(c, 1)
    r = site.post(f"/instagram/carrossel/{post.id}", data={"item_0_nome": "Pedra Furada", "legenda": "Oi"},
                  headers={"X-Requested-With": "fetch"})
    assert r.json()["ok"] and r.json()["versoes"][1] != antes
    db.expire_all()
    assert carrosseis.conteudo(post)["itens"][0]["nome"] == "Pedra Furada" and post.legenda == "Oi"
    img = site.get(f"/instagram/carrossel/{post.id}/slide/1.jpg")
    assert img.headers["content-type"] == "image/jpeg" and Image.open(io.BytesIO(img.content)).size == (1080, 1350)
    assert site.get(f"/instagram/carrossel/{post.id}/slide/9.jpg").status_code == 404

    # itens: adicionar, mover, tirar
    site.post(f"/instagram/carrossel/{post.id}", data={"acao": "adicionar"})
    site.post(f"/instagram/carrossel/{post.id}", data={"acao": "descer:0"})
    db.expire_all()
    assert [i["nome"] for i in carrosseis.conteudo(post)["itens"]][:2] == ["", "Pedra Furada"]
    site.post(f"/instagram/carrossel/{post.id}", data={"acao": "remover:0"})
    db.expire_all()
    assert len(carrosseis.conteudo(post)["itens"]) == 3

    # foto enviada pela agência
    r = site.post(f"/instagram/carrossel/{post.id}/foto", data={"slide": "1", "acao": "enviar"},
                  files={"arquivo": ("atins.jpg", _jpeg(), "image/jpeg")})
    foto_id = r.json()["foto"]
    db.expire_all()
    assert carrosseis.conteudo(post)["itens"][0]["foto"] == foto_id
    assert db.get(FotoDestino, foto_id).chave == "carrossel"
    assert site.post(f"/instagram/carrossel/{post.id}/foto", data={"slide": "1", "acao": "banco",
                                                                    "endereco": "https://malicioso.com/x.jpg",
                                                                    "servico": "pixabay"}).status_code == 400

    # baixar: as imagens na ordem e a legenda
    z = zipfile.ZipFile(io.BytesIO(site.get(f"/instagram/carrossel/{post.id}.zip").content))
    assert z.namelist() == [f"jericoacoara-0{n}.jpg" for n in range(1, 6)] + ["jericoacoara-legenda.txt"]

    # salvar para aprovar: aparece em Prontos, com o selo de carrossel e a capa atual
    r = site.post(f"/instagram/carrossel/{post.id}", data={"acao": "salvar"}, follow_redirects=False)
    assert r.headers["location"] == "/instagram"
    db.expire_all()
    assert post.status == "pronto" and len(carrosseis.slides_guardados(db, post)) == 5
    lista = site.get("/instagram").text
    assert "Carrossel · 5 imagens" in lista and f"/instagram/carrossel/{post.id}/slide/0.jpg?v=" in lista
    # o endereço público que o Instagram baixa
    publica = TestClient(app).get(f"/instagram/arte/{post.token}/2.jpg")
    assert publica.status_code == 200 and publica.headers["content-type"] == "image/jpeg"
    assert TestClient(app).get(f"/instagram/arte/{post.token}/7.jpg").status_code == 404

    # sem conta conectada, publicar avisa e não muda nada
    r = site.post(f"/instagram/carrossel/{post.id}", data={"acao": "publicar"})
    assert "Conecte a conta" in r.text
    # excluir
    site.post(f"/instagram/carrossel/{post.id}", data={"acao": "excluir"})
    db.expire_all()
    assert db.query(PostInstagram).count() == 0 and db.query(SlideInstagram).count() == 0


def test_criar_com_ia_pela_tela(db, site, monkeypatch):
    monkeypatch.setattr(settings, "gemini_api_key", "chave-teste")
    resposta = json.dumps(RESPOSTA_IA)

    def gemini(pedido):
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": resposta}]}}]})

    original = httpx.Client.__init__

    def cliente_simulado(self, *args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(gemini)
        original(self, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "__init__", cliente_simulado)
    r = site.post("/instagram/carrossel/novo", data={"destino": "Jericoacoara", "tema": "outro", "tema_outro": "Roteiro de 3 dias",
                                                     "itens": "3", "cor": "turquesa", "acao": "ia"})
    assert "Carrossel escrito pela IA" in r.text
    post = db.query(PostInstagram).one()
    c = carrosseis.conteudo(post)
    assert c["tema"] == "Roteiro de 3 dias" and c["itens"][1]["nome"] == "Lagoa do Paraíso"
    assert "#jericoacoara" in post.legenda
    # reescrever pelo editor: mantém a quantidade de lugares e o tema
    site.post(f"/instagram/carrossel/{post.id}", data={"item_0_nome": "Mudado", "acao": "ia"})
    db.expire_all()
    c = carrosseis.conteudo(post)
    assert [i["nome"] for i in c["itens"]] == ["Pedra Furada", "Lagoa do Paraíso", "Duna do Pôr do Sol"]
    # a IA fora do ar: volta para a tela com o que foi digitado
    monkeypatch.setattr(settings, "gemini_api_key", "")
    r = site.post("/instagram/carrossel/novo", data={"destino": "Natal", "tema": "Praias imperdíveis", "itens": "4",
                                                     "acao": "ia"})
    assert "GEMINI_API_KEY" in r.text and 'value="Natal"' in r.text


def test_publicado_nao_muda_e_limpeza(db, site):
    post = carrosseis.criar(db, _conteudo(), "Ana")
    carrosseis.garantir_slides(db, post)
    post.status = "publicado"
    db.commit()
    r = site.post(f"/instagram/carrossel/{post.id}", data={"capa_titulo": "Outro"}, headers={"X-Requested-With": "fetch"})
    assert r.status_code == 409
    assert 'disabled' in site.get(f"/instagram/carrossel/{post.id}").text

    # limpeza: foto usada por carrossel aberto fica; a solta (e velha) sai; slides de publicado sem imagem saem
    aberto = carrosseis.criar(db, _conteudo(), "Ana")
    usada = carrosseis.guardar_foto(db, _jpeg(), "Atins")
    solta = carrosseis.guardar_foto(db, _jpeg(), "Velha")
    c = carrosseis.conteudo(aberto)
    c["capa"]["foto"] = usada.id
    carrosseis.gravar(aberto, c)
    velho = datetime.now() - timedelta(days=5)
    usada.criado_em = solta.criado_em = velho
    post.imagem = None
    db.commit()
    assert carrosseis.limpar(db) == 5  # 4 slides + 1 foto
    db.commit()
    assert db.get(FotoDestino, usada.id) and db.get(FotoDestino, solta.id) is None
    assert db.query(SlideInstagram).count() == 0
