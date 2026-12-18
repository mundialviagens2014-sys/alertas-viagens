"""Instagram: artes, legenda, fotos do Pixabay e do Pexels, publicação pela API (com a Meta simulada) e o automático."""
import io
import json
from datetime import date, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import aeroportos
from app.instagram import api, artes, automatico, fotos, posts
from app.instagram.conf import LEGENDA_PADRAO, configuracao, gravar, horarios, salvar
from app.main import app
from app.models import FotoDestino, PostInstagram, Promocao


@pytest.fixture()
def site(db):
    with TestClient(app) as cliente:
        cliente.post("/login", data={"login": "admin", "senha": "admin123"})
        yield cliente


def _jpeg(cor=(40, 120, 200), tamanho=(1200, 1600)) -> bytes:
    saida = io.BytesIO()
    Image.new("RGB", tamanho, cor).save(saida, "JPEG")
    return saida.getvalue()


def _passagem(db, **campos) -> Promocao:
    dados = dict(fonte="telegram", tipo="passagem", origem="FOR", destino="LIS", preco=2389.0, tipo_viagem="ida_volta",
                 data_inicio=date(2027, 3, 1), data_fim=date(2027, 6, 30), companhia="TAP", confianca=1.0)
    dados.update(campos)
    p = Promocao(**dados)
    db.add(p)
    db.commit()
    return p


def _conectar(db, **extra):
    gravar(db, "token", "IGAA-token-de-teste")
    gravar(db, "usuario_id", "17841400000000000")
    gravar(db, "usuario", "mundialviagens")
    gravar(db, "token_renovado_em", datetime.now().isoformat(timespec="seconds"))
    for campo, valor in extra.items():
        gravar(db, campo, valor)
    db.commit()


class Meta:
    """A API do Instagram simulada: guarda o que chegou e responde como a Meta."""

    def __init__(self, erro_publicar: dict | None = None, unificadas: list | None = None, paginas: list | None = None,
                 erro_unificadas: bool = False):
        self.pedidos: list[httpx.Request] = []
        self.erro_publicar = erro_publicar
        self.unificadas = [{"id": "17841400000000000"}] if unificadas is None else unificadas
        self.paginas = paginas or []
        self.erro_unificadas = erro_unificadas

    def __call__(self, pedido: httpx.Request) -> httpx.Response:
        self.pedidos.append(pedido)
        caminho = pedido.url.path
        if caminho.endswith("/media") and pedido.method == "POST":
            if self.erro_publicar:
                return httpx.Response(400, json={"error": self.erro_publicar})
            return httpx.Response(200, json={"id": "c-111"})
        if caminho.endswith("/c-111"):
            return httpx.Response(200, json={"status_code": "FINISHED", "id": "c-111"})
        if caminho.endswith("/media_publish"):
            return httpx.Response(200, json={"id": "m-222"})
        if caminho.endswith("/m-222"):
            return httpx.Response(200, json={"permalink": "https://www.instagram.com/p/ABC123/", "id": "m-222"})
        if caminho.endswith("/me/assigned_instagram_accounts"):
            if self.erro_unificadas:
                return httpx.Response(400, json={"error": {"code": 100, "message": "Tried accessing nonexisting field"}})
            return httpx.Response(200, json={"data": self.unificadas})
        if caminho.endswith("/me/accounts"):
            return httpx.Response(200, json={"data": self.paginas})
        if caminho.endswith("/17841400000000000") and pedido.method == "GET":
            return httpx.Response(200, json={"username": "mundialviagens", "id": "17841400000000000"})
        if caminho.endswith("/me"):
            return httpx.Response(200, json={"user_id": "17841400000000000", "username": "mundialviagens",
                                             "account_type": "BUSINESS"})
        if caminho.endswith("/refresh_access_token"):
            return httpx.Response(200, json={"access_token": "IGAA-renovado", "token_type": "bearer", "expires_in": 5183944})
        return httpx.Response(404, json={"error": {"message": "desconhecido"}})

    def corpos(self, fim: str) -> list[dict]:
        return [json.loads(p.content or b"{}") for p in self.pedidos if p.url.path.endswith(fim) and p.method == "POST"]


# ---------------------------------------------------------------- artes


def test_artes_em_todos_os_modelos_e_formatos():
    d = artes.Dados(titulo="Fernando de Noronha", sobre_titulo="SAINDO DE SÃO PAULO", cod_origem="GRU", cod_destino="FEN",
                    cidade_origem="São Paulo", cidade_destino="Fernando de Noronha", valor_pre="R$", valor="1.234",
                    viagem="Ida e volta", datas="março a junho/2027", companhia="Azul", contato="(85) 99812-3456",
                    perfil="@mundialviagens")
    pacote = artes.Dados(titulo="Porto de Galinhas", sob_titulo="Resort com tudo incluído", selo="PACOTE",
                         lugar_etiqueta="Porto de Galinhas", valor_pre="12x de R$", valor="389,90")
    foto = Image.open(io.BytesIO(_jpeg()))
    for dados in (d, pacote):
        for modelo in artes.MODELOS:
            for formato, tamanho in artes.FORMATOS.items():
                for imagem in (foto, None):
                    jpeg = artes.gerar(dados, modelo, formato, imagem)
                    pronta = Image.open(io.BytesIO(jpeg))
                    assert pronta.format == "JPEG" and pronta.size == tamanho, (modelo, formato)


def test_texto_da_arte_e_legenda(db):
    p = _passagem(db)
    conf = configuracao(db)
    d = posts.dados_da_promocao(db, p, conf, contato="(85) 99812-3456")
    assert (d.titulo, d.cod_origem, d.cod_destino, d.cidade_origem) == ("Lisboa", "FOR", "LIS", "Fortaleza")
    assert (d.valor_pre, d.valor, d.viagem, d.rotulo_completo) == ("R$", "2.389", "Ida e volta", "IDA E VOLTA · A PARTIR DE")
    assert d.detalhes == ["março/2027 a junho/2027", "TAP"]
    texto = posts.legenda(p, d, conf)
    assert "✈️ Fortaleza → Lisboa" in texto and "💰 R$ 2.389 (ida e volta)" in texto and "#lisboa" in texto
    assert "(85) 99812-3456" in texto and "{" not in texto
    assert "\n\n\n" not in texto and "🛫 TAP" in texto
    assert posts.titulo_do_post(d) == "Fortaleza → Lisboa · R$ 2.389"

    pacote = Promocao(fonte="manual", tipo="pacote", lugar="Porto de Galinhas", titulo="Resort Vila Galé com tudo incluído",
                      preco=389.9, parcelas=12, resumo="5 noites com aéreo", confianca=1.0)
    db.add(pacote)
    db.commit()
    d = posts.dados_da_promocao(db, pacote, conf, contato="")
    assert (d.titulo, d.sob_titulo, d.selo, d.valor_pre, d.valor) == (
        "Porto de Galinhas", "Resort Vila Galé com tudo incluído", "PACOTE", "12x de R$", "389,90")
    texto = posts.legenda(pacote, d, conf)
    assert "5 noites com aéreo" in texto and "📲" not in texto  # sem número, a linha do contato some


def test_milhas_sem_valor_do_programa_e_telefone(db):
    p = _passagem(db, preco=None, milhas=24000, programa="Programa sem valor")
    d = posts.dados_da_promocao(db, p, configuracao(db), contato="")
    assert (d.valor_pre, d.valor, d.valor_pos) == ("", "24.000", "milhas")
    assert posts.telefone_bonito("5585998123456") == "(85) 99812-3456"
    assert posts.telefone_bonito("8532123456") == "(85) 3212-3456"


def test_modelo_da_legenda_e_horarios():
    texto = posts.aplicar_modelo("A {x}\n{vazio}\nB {x} {vazio}\n\n\n\nC", {"x": "1", "vazio": ""})
    assert texto == "A 1\nB 1\n\nC"
    assert horarios("9h, 13:30 e 19") == ["09:00", "13:30", "19:00"]
    assert horarios("25:00, 7:61, 08:00") == ["08:00"]


def test_brasil_na_busca_da_foto(db):
    assert "FOR" in aeroportos.BRASIL and "LIS" not in aeroportos.BRASIL
    assert fotos.chave_e_nome(Promocao(tipo="passagem", origem="FOR", destino="NAT"))[2] == "Natal Brasil"
    assert fotos.chave_e_nome(Promocao(tipo="passagem", origem="FOR", destino="GRU"))[:2] == ("SAO", "São Paulo")
    assert fotos.chave_e_nome(Promocao(tipo="passagem", origem="FOR", destino="LIS"))[2] == "Lisboa"
    assert fotos.chave_e_nome(Promocao(tipo="pacote", destino="REC", lugar="Porto de Galinhas"))[0] == "lugar:porto de galinhas"


# ---------------------------------------------------------------- fotos


def test_foto_do_pexels_buscada_uma_vez(db):
    p = _passagem(db)
    chamadas = []

    def pexels(pedido: httpx.Request) -> httpx.Response:
        chamadas.append(str(pedido.url))
        if pedido.url.host == "api.pexels.com":
            assert pedido.headers["Authorization"] == "chave-pexels"
            assert pedido.url.params["query"] == "Lisboa" and pedido.url.params["orientation"] == "portrait"
            return httpx.Response(200, json={"photos": [{
                "id": 123, "width": 3000, "height": 4000, "url": "https://www.pexels.com/photo/lisboa-123/",
                "photographer": "Ana Souza", "alt": "Bonde em Lisboa",
                "src": {"original": "https://images.pexels.com/photos/123/pexels-photo-123.jpeg", "medium": "https://images.pexels.com/m.jpg"}}]})
        assert pedido.url.host == "images.pexels.com" and "w=1600" in str(pedido.url)
        return httpx.Response(200, content=_jpeg(tamanho=(2400, 3200)))

    cliente = httpx.Client(transport=httpx.MockTransport(pexels))
    foto = fotos.foto_da_promocao(db, p, "chave-pexels", cliente_http=cliente)
    db.commit()
    assert foto.escolhida and foto.credito == "Foto: Ana Souza / Pexels" and foto.chave == "LIS"
    assert max(foto.largura, foto.altura) == 1600 and foto.externo_id == "123"
    assert len(chamadas) == 2
    assert fotos.foto_da_promocao(db, p, "chave-pexels", cliente_http=cliente).id == foto.id
    assert len(chamadas) == 2  # já estava guardada
    # a legenda credita o fotógrafo
    texto = posts.legenda(p, posts.dados_da_promocao(db, p, configuracao(db), contato=""), configuracao(db), foto)
    assert texto.endswith("📷 Foto: Ana Souza / Pexels")


def test_foto_do_pixabay(db):
    p = _passagem(db, destino="NAT")

    def pixabay(pedido: httpx.Request) -> httpx.Response:
        if pedido.url.path == "/api/":
            params = pedido.url.params
            assert (params["key"], params["q"], params["lang"], params["orientation"], params["image_type"]) == (
                "chave-pixabay", "Natal Brasil", "pt", "vertical", "photo")
            return httpx.Response(200, json={"total": 1, "totalHits": 1, "hits": [{
                "id": 456, "pageURL": "https://pixabay.com/photos/natal-456/", "largeImageURL": "https://pixabay.com/get/abc_1280.jpg",
                "webformatURL": "https://pixabay.com/get/abc_640.jpg", "imageWidth": 3000, "imageHeight": 4000, "user": "joao",
                "tags": "natal, praia"}]})
        assert str(pedido.url) == "https://pixabay.com/get/abc_1280.jpg"
        return httpx.Response(200, content=_jpeg(tamanho=(853, 1280)))

    cliente = httpx.Client(transport=httpx.MockTransport(pixabay))
    foto = fotos.foto_da_promocao(db, p, {"pixabay": "chave-pixabay"}, cliente_http=cliente)
    assert (foto.fonte, foto.chave, foto.credito, foto.link) == (
        "pixabay", "NAT", "Foto: joao / Pixabay", "https://pixabay.com/photos/natal-456/")
    erro = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(400, text="[ERROR 400] Invalid or missing API key")))
    with pytest.raises(fotos.FotoFalhou, match="Pixabay recusou a chave"):
        fotos.buscar_pixabay("errada", "Lisboa", cliente_http=erro)
    assert fotos.servico({"pixabay": "a", "pexels": "b"}) == ("pixabay", "a") and fotos.servico({}) == ("", "")
    assert fotos.endereco_valido("pixabay", "https://pixabay.com/get/x.jpg")
    assert fotos.endereco_valido("pixabay", "https://cdn.pixabay.com/photo/x.jpg")
    assert not fotos.endereco_valido("pixabay", "https://images.pexels.com/x.jpg")
    assert not fotos.endereco_valido("pixabay", "http://pixabay.com/x.jpg")


def test_pexels_com_chave_errada_nao_impede_a_arte(db):
    p = _passagem(db)
    cliente = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(401, json={})))
    assert fotos.foto_da_promocao(db, p, "errada", cliente_http=cliente) is None
    with pytest.raises(fotos.FotoFalhou, match="recusou a chave"):
        fotos.buscar_pexels("errada", "Lisboa", cliente_http=cliente)
    post = posts.criar_post(db, p, "destaque", "feed", "Equipe", texto_legenda="oi")
    assert post.imagem and post.foto_id is None


# ---------------------------------------------------------------- publicação


def test_publicar_feed_e_story(db):
    _conectar(db)
    p = _passagem(db)
    meta = Meta()
    cliente = httpx.Client(transport=httpx.MockTransport(meta))
    feed = posts.criar_post(db, p, "bilhete", "feed", "Equipe")
    api.publicar(db, feed, "https://mvo.exemplo.com.br", cliente_http=cliente, espera=0)
    assert (feed.status, feed.media_id, feed.permalink) == ("publicado", "m-222", "https://www.instagram.com/p/ABC123/")
    corpo = meta.corpos("/media")[0]
    assert corpo["image_url"] == f"https://mvo.exemplo.com.br/instagram/arte/{feed.token}.jpg"
    assert "Fortaleza → Lisboa" in corpo["caption"] and "media_type" not in corpo
    assert meta.corpos("/media_publish") == [{"creation_id": "c-111"}]
    assert all(r.headers["Authorization"] == "Bearer IGAA-token-de-teste" for r in meta.pedidos)
    assert all(r.url.host == "graph.instagram.com" for r in meta.pedidos)

    story = posts.criar_post(db, p, "faixa", "story", "Equipe")
    api.publicar(db, story, "https://mvo.exemplo.com.br", cliente_http=cliente, espera=0)
    corpo = meta.corpos("/media")[-1]
    assert corpo["media_type"] == "STORIES" and "caption" not in corpo and story.status == "publicado"


def test_publicar_com_token_vencido(db):
    _conectar(db)
    p = _passagem(db)
    meta = Meta(erro_publicar={"code": 190, "message": "Error validating access token"})
    post = posts.criar_post(db, p, "destaque", "feed", "Equipe")
    with pytest.raises(api.FalhaInstagram, match="token do Instagram venceu"):
        api.publicar(db, post, "https://mvo.exemplo.com.br", cliente_http=httpx.Client(transport=httpx.MockTransport(meta)))
    assert post.status == "falhou" and "venceu" in post.erro
    limite = Meta(erro_publicar={"code": 9, "error_subcode": 2207042, "message": "limit"})
    with pytest.raises(api.FalhaInstagram, match="100 por dia"):
        api.publicar(db, post, "https://x.com.br", cliente_http=httpx.Client(transport=httpx.MockTransport(limite)))


def test_conectar_e_renovar_token(db):
    meta = Meta()
    cliente = httpx.Client(transport=httpx.MockTransport(meta))
    dados = api.conectar(db, "IGAA-novo", cliente_http=cliente)
    db.commit()
    conf = configuracao(db)
    assert dados["username"] == "mundialviagens"
    assert (conf["token"], conf["usuario_id"], conf["usuario"]) == ("IGAA-novo", "17841400000000000", "mundialviagens")
    assert not api.renovar_token(db, cliente_http=cliente)  # renovado agora há pouco
    assert api.renovar_token(db, cliente_http=cliente, agora=datetime.now() + timedelta(days=8))
    assert configuracao(db)["token"] == "IGAA-renovado"


def test_conectar_pelo_login_unificado(db):
    meta = Meta()
    cliente = httpx.Client(transport=httpx.MockTransport(meta))
    dados = api.conectar(db, "EAAB-usuario-do-sistema", cliente_http=cliente)
    db.commit()
    conf = configuracao(db)
    assert dados == {"api": "facebook", "id": "17841400000000000", "username": "mundialviagens", "contas": 1}
    assert (conf["api"], conf["usuario_id"], conf["usuario"]) == ("facebook", "17841400000000000", "mundialviagens")
    assert {r.url.host for r in meta.pedidos} == {"graph.facebook.com"}
    assert all(r.headers["Authorization"] == "Bearer EAAB-usuario-do-sistema" for r in meta.pedidos)
    # o token do login unificado não passa pela renovação do login do Instagram
    assert not api.renovar_token(db, cliente_http=cliente, agora=datetime.now() + timedelta(days=30))

    # publica pelo graph.facebook.com
    p = _passagem(db)
    post = posts.criar_post(db, p, "destaque", "feed", "Equipe")
    meta.pedidos.clear()
    api.publicar(db, post, "https://mvo.exemplo.com.br", cliente_http=cliente, espera=0)
    assert post.status == "publicado" and {r.url.host for r in meta.pedidos} == {"graph.facebook.com"}
    assert meta.pedidos[0].url.path == "/v26.0/17841400000000000/media"


def test_login_unificado_sem_conta_liberada_e_login_do_facebook(db):
    vazio = httpx.Client(transport=httpx.MockTransport(Meta(unificadas=[])))
    with pytest.raises(api.FalhaInstagram, match="Testador do Instagram"):
        api.conectar(db, "EAAB-sem-conta", cliente_http=vazio)
    assert not configuracao(db)["token"]
    # login do Facebook: a conta vem da página ligada
    pagina = Meta(erro_unificadas=True, paginas=[{"id": "1", "instagram_business_account": {"id": "17841400000000000"}}])
    dados = api.conectar(db, "EAAB-pagina", cliente_http=httpx.Client(transport=httpx.MockTransport(pagina)))
    assert (dados["api"], dados["id"], dados["username"]) == ("facebook", "17841400000000000", "mundialviagens")
    assert api.tipo_do_token("IGAAx") == "instagram" and api.tipo_do_token(" EAAx") == "facebook"


# ---------------------------------------------------------------- automático


def test_automatico_nos_horarios(db):
    _conectar(db, automatico="1", aprovar="0", horarios="09:00, 15:00", max_por_dia="3", formatos="feed,story",
              modelos="destaque,moldura")
    _passagem(db)
    _passagem(db, destino="MAD", origem="REC", preco=3100.0)
    meta = Meta()
    cliente = httpx.Client(transport=httpx.MockTransport(meta))
    manha = datetime.now().replace(hour=8, minute=0)
    assert automatico.rodar(db, "https://mvo.exemplo.com.br", agora=manha, cliente_http=cliente)["criados"] == 0

    dez = manha.replace(hour=10)
    resumo = automatico.rodar(db, "https://mvo.exemplo.com.br", agora=dez, cliente_http=cliente)
    assert (resumo["criados"], resumo["publicados"]) == (2, 2)  # feed e story da mesma promoção
    feitos = db.query(PostInstagram).all()
    assert {x.formato for x in feitos} == {"feed", "story"} and all(x.status == "publicado" and x.automatico for x in feitos)
    assert {x.modelo for x in feitos} == {"destaque"}

    # mesmo horário de novo: nada (um por horário)
    assert automatico.rodar(db, "https://mvo.exemplo.com.br", agora=dez.replace(hour=12), cliente_http=cliente)["criados"] == 0
    # 15h: a outra promoção (outro destino), com o próximo modelo
    for post in feitos:
        post.criado_em = dez - timedelta(hours=2)
    db.commit()
    resumo = automatico.rodar(db, "https://mvo.exemplo.com.br", agora=dez.replace(hour=15, minute=5), cliente_http=cliente)
    assert resumo["criados"] == 2
    novos = db.query(PostInstagram).order_by(PostInstagram.id.desc()).limit(2).all()
    assert {x.modelo for x in novos} == {"moldura"} and novos[0].promocao_id != feitos[0].promocao_id


def test_automatico_com_aprovacao_e_agendado(db):
    _conectar(db, automatico="1", aprovar="1", horarios="09:00")
    _passagem(db)
    meta = Meta()
    cliente = httpx.Client(transport=httpx.MockTransport(meta))
    dez = datetime.now().replace(hour=10, minute=0)
    resumo = automatico.rodar(db, "https://mvo.exemplo.com.br", agora=dez, cliente_http=cliente)
    assert (resumo["criados"], resumo["publicados"]) == (1, 0) and not meta.pedidos
    post = db.query(PostInstagram).one()
    assert post.status == "pronto"
    post.status, post.agendado_para = "agendado", dez + timedelta(hours=1)
    db.commit()
    assert automatico.rodar(db, "https://mvo.exemplo.com.br", agora=dez + timedelta(minutes=30), cliente_http=cliente)["publicados"] == 0
    assert automatico.rodar(db, "https://mvo.exemplo.com.br", agora=dez + timedelta(hours=1, minutes=2), cliente_http=cliente)["publicados"] == 1
    db.refresh(post)
    assert post.status == "publicado"


def test_automatico_nao_pega_promocao_para_revisar_nem_sem_preco(db):
    _conectar(db, automatico="1", horarios="00:00")
    _passagem(db, alerta="possível erro tarifário")
    _passagem(db, preco=None, destino="MAD")
    assert posts.proxima_para_o_automatico(db, configuracao(db)) is None


def test_limpar_imagens_antigas(db):
    p = _passagem(db)
    velho = posts.criar_post(db, p, "destaque", "feed", "Equipe", status="publicado")
    novo = posts.criar_post(db, p, "destaque", "feed", "Equipe", status="publicado")
    velho.criado_em = datetime.now() - timedelta(days=40)
    db.commit()
    assert posts.limpar_imagens(db) == 1
    db.commit()
    assert db.get(PostInstagram, velho.id).imagem is None and db.get(PostInstagram, novo.id).imagem


# ---------------------------------------------------------------- telas


def test_telas_do_instagram(db, site):
    p = _passagem(db)
    tela = site.get("/instagram").text
    assert "Promoções para postar" in tela and "Fortaleza → Lisboa" in tela and f"/instagram/promocao/{p.id}" in tela
    tela = site.get(f"/instagram/promocao/{p.id}").text
    for nome in artes.MODELOS.values():
        assert nome in tela
    assert "Fortaleza → Lisboa" in tela and "Conecte" in tela or "conecte" in tela
    previa = site.get(f"/instagram/previa/{p.id}.jpg?modelo=moldura&formato=story")
    assert previa.headers["content-type"] == "image/jpeg" and Image.open(io.BytesIO(previa.content)).size == (1080, 1920)
    baixar = site.post(f"/instagram/promocao/{p.id}", data={"acao": "baixar", "modelo": "faixa", "formato": "feed"})
    assert "attachment" in baixar.headers["content-disposition"] and baixar.content[:2] == b"\xff\xd8"

    # sem conta conectada, "publicar" salva para aprovar
    r = site.post(f"/instagram/promocao/{p.id}", data={"acao": "publicar", "modelo": "bilhete", "formato": "feed",
                                                        "legenda": "Minha legenda"}, follow_redirects=False)
    assert r.status_code == 303
    post = db.query(PostInstagram).one()
    assert (post.status, post.modelo, post.legenda, post.criado_por) == ("pronto", "bilhete", "Minha legenda", "Administrador")
    assert "Prontos para aprovar" in site.get("/instagram").text

    # a imagem pública (o Instagram baixa sem login) e a descartada some
    anonimo = TestClient(app)
    assert anonimo.get(f"/instagram/arte/{post.token}.jpg").status_code == 200
    assert anonimo.get(f"/instagram/post/{post.id}.jpg", follow_redirects=False).status_code in (303, 307, 401)
    site.post(f"/instagram/post/{post.id}", data={"acao": "descartar"})
    db.refresh(post)
    assert post.status == "descartado" and anonimo.get(f"/instagram/arte/{post.token}.jpg").status_code == 404


def test_publicar_pela_tela(db, site, monkeypatch):
    _conectar(db)
    p = _passagem(db)
    meta = Meta()
    original = httpx.Client

    def cliente_meta(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(meta)
        return original(*args, **kwargs)
    monkeypatch.setattr(api.httpx, "Client", cliente_meta)
    monkeypatch.setattr(api.time, "sleep", lambda s: None)
    site.post(f"/instagram/promocao/{p.id}", data={"acao": "publicar", "modelo": "destaque", "formato": "feed",
                                                    "legenda": "Partiu Lisboa"})
    post = db.query(PostInstagram).one()
    assert post.status == "publicado" and post.permalink and meta.corpos("/media")[0]["caption"] == "Partiu Lisboa"
    assert "Ver no Instagram" in site.get("/instagram").text


def test_trocar_foto_pela_tela(db, site):
    p = _passagem(db)
    png = io.BytesIO()
    Image.new("RGB", (800, 600), (200, 80, 40)).save(png, "PNG")
    site.post(f"/instagram/promocao/{p.id}/foto", data={"acao": "enviar"},
              files={"arquivo": ("lisboa.png", png.getvalue(), "image/png")})
    foto = db.query(FotoDestino).one()
    assert foto.escolhida and foto.chave == "LIS" and foto.fonte == "agencia"
    assert site.get(f"/instagram/foto/{foto.id}.jpg?mini=1").headers["content-type"] == "image/jpeg"
    # endereço que não é do Pexels não é baixado
    r = site.post(f"/instagram/promocao/{p.id}/foto", data={"acao": "pexels", "endereco": "https://exemplo.com/x.jpg"})
    assert r.status_code == 400


def test_configuracoes_do_instagram(db, site):
    tela = site.get("/configuracoes/instagram").text
    assert "Como conectar" in tela and "Pexels" in tela
    site.post("/configuracoes/instagram", data={"acao": "salvar", "automatico": "1", "aprovar": "1",
                                                "horarios": "8h, 12:30", "max_por_dia": "99", "formato": ["feed", "story"],
                                                "modelo": ["bilhete", "faixa"],
                                                "legenda": "{trecho}\n{valor}", "hashtags": "#viaje", "chamada": "Chame já"})
    site.post("/configuracoes/instagram", data={"acao": "salvar_filtros", "tipo": ["passagem", "pacote"],
                                                "regiao": list(aeroportos.REGIOES), "preco_reais": "1"})
    conf = configuracao(db)
    assert conf["automatico"] == "0"  # sem conta conectada, não liga
    assert (conf["horarios"], conf["max_por_dia"], conf["formatos"], conf["modelos"], conf["tipos"]) == (
        "08:00, 12:30", "25", "feed,story", "bilhete,faixa", "passagem,pacote")
    assert (conf["legenda"], conf["chamada"]) == ("{trecho}\n{valor}", "Chame já")
    site.post("/configuracoes/instagram", data={"acao": "salvar_fotos", "pixabay": "chave-pixabay", "pexels": "minha-chave",
                                                "creditar_foto": ""})
    conf = configuracao(db)
    assert (conf["pixabay"], conf["pexels"], conf["creditar_foto"], conf["chamada"]) == (
        "chave-pixabay", "minha-chave", "0", "Chame já")
    assert "fotos do Pixabay" in site.get("/configuracoes/instagram").text and "chave-pixabay" not in site.get("/configuracoes/instagram").text
    site.post("/configuracoes/instagram", data={"acao": "salvar", "legenda_padrao": "1"})
    assert configuracao(db)["legenda"] == LEGENDA_PADRAO
    # o token não aparece na tela
    salvar(db, {"token": "IGAA-segredo"})
    db.commit()
    assert "IGAA-segredo" not in site.get("/configuracoes/instagram").text


# ---------------------------------------------------------------- filtros: de onde sai, para onde vai, preço em reais


def test_regioes_dos_destinos():
    assert {c: aeroportos.regiao(c) for c in ("FOR", "SSA", "CUN", "MIA", "LIS", "DXB")} == {
        "FOR": "brasil", "SSA": "brasil", "CUN": "america_sul", "MIA": "america_norte", "LIS": "europa", "DXB": "mundo"}
    assert aeroportos.regiao(None) is None and aeroportos.regiao("XYZ") is None
    assert set(aeroportos.codigos_das_regioes(["brasil"])) == aeroportos.BRASIL


def test_filtros_do_instagram(db):
    from app.models import ProgramaMilhas
    from app.servicos import limpar_cache_programas

    db.add(ProgramaMilhas(nome="Programa com preço", valor_milha=0.03, taxa_fixa=100.0))
    db.commit()
    limpar_cache_programas()
    agora = datetime.now()
    promos = {
        "for_lis": _passagem(db, coletada_em=agora - timedelta(hours=1)),
        "ssa_rec": _passagem(db, origem="SSA", destino="REC", preco=499.0, coletada_em=agora - timedelta(hours=2)),
        "gru_mia": _passagem(db, origem="GRU", destino="MIA", preco=2999.0, coletada_em=agora - timedelta(hours=3)),
        "milhas": _passagem(db, origem="FOR", destino="GIG", preco=None, milhas=20000, programa="Programa sem valor",
                            coletada_em=agora - timedelta(hours=4)),
        "milhas_em_reais": _passagem(db, origem="FOR", destino="SSA", preco=None, milhas=10000,
                                     programa="Programa com preço", coletada_em=agora - timedelta(hours=5)),
        "pacote_cun": _passagem(db, tipo="pacote", origem=None, destino="CUN", lugar="Cancún", titulo="Cancún all inclusive",
                                preco=4999.0, coletada_em=agora - timedelta(hours=6)),
        "sem_origem": _passagem(db, origem=None, destino="LIS", preco=1999.0, coletada_em=agora - timedelta(hours=7)),
        "hotel": _passagem(db, tipo="hotel", origem=None, destino=None, lugar="Porto de Galinhas", titulo="Resort",
                           preco=899.0, coletada_em=agora - timedelta(hours=8)),
    }
    nome = {p.id: chave for chave, p in promos.items()}

    def lista(**filtros):
        conf = configuracao(db)
        conf.update(filtros)
        return [nome[p.id] for p in posts.recentes(db, conf)]

    # padrão: qualquer cidade e destino, preço em reais (milhas só com o preço da Lista de preços)
    assert lista() == ["for_lis", "ssa_rec", "gru_mia", "milhas_em_reais", "pacote_cun", "sem_origem", "hotel"]
    d = posts.dados_da_promocao(db, promos["milhas_em_reais"], configuracao(db), contato="")
    assert (d.valor_pre, d.valor, d.valor_pos) == ("R$", "400", "")  # 10.000 × R$ 0,03 + R$ 100
    assert "milhas" in lista(so_reais="0")

    # saindo de Fortaleza ou Salvador: a passagem sem cidade de saída fica de fora; pacote e hotel sem ela, não
    assert lista(origens="FOR,SSA") == ["for_lis", "ssa_rec", "milhas_em_reais", "pacote_cun", "hotel"]
    assert lista(origens="SAO") == ["gru_mia", "pacote_cun", "hotel"]  # Guarulhos é São Paulo

    # só nacionais, só internacionais, só Europa (sem destino conhecido, fica de fora)
    assert lista(regioes="brasil") == ["ssa_rec", "milhas_em_reais"]
    internacional = ",".join(r for r in aeroportos.REGIOES if r != "brasil")
    assert lista(regioes=internacional) == ["for_lis", "gru_mia", "pacote_cun", "sem_origem"]
    assert lista(origens="FOR", regioes="europa", tipos="passagem") == ["for_lis"]

    # o automático só pega dentro dos filtros
    salvar(db, {"origens": "SSA", "regioes": "brasil"})
    db.commit()
    conf = configuracao(db)
    assert posts.proxima_para_o_automatico(db, conf).id == promos["ssa_rec"].id
    assert posts.resumo_filtros(conf) == ["saindo de Salvador", "só destinos nacionais", "preço em reais"]
    conf.update(origens="FOR,SSA,REC", regioes=internacional, so_reais="0", tipos="passagem,pacote")
    assert posts.resumo_filtros(conf) == ["saindo de Fortaleza, Salvador ou Recife", "só destinos internacionais",
                                          "só passagens e pacotes"]
    conf.update(origens="", regioes="brasil,europa")
    assert posts.resumo_filtros(conf)[:2] == ["saindo de qualquer cidade", "para o Brasil e a Europa"]
    limpar_cache_programas()


def test_filtros_pela_tela(db, site):
    _passagem(db)
    _passagem(db, origem="SSA", destino="REC", preco=499.0)
    _passagem(db, origem="GRU", destino="MIA", preco=2999.0)
    tela = site.get("/configuracoes/instagram").text
    assert "Quais promoções postar" in tela and "Saindo de" in tela and "Indo para" in tela
    assert 'name="origem" value="SAO"' in tela and 'name="preco_reais" value="1" checked' in tela
    assert "<b>3</b> promoções passam" in tela

    r = site.post("/configuracoes/instagram", data={
        "acao": "salvar_filtros", "origem": ["FOR", "SSA"], "origem_outra": "Recife, Xyzlândia", "regiao": ["brasil"],
        "tipo": ["passagem"], "preco_reais": "1"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].endswith("#filtros")
    conf = configuracao(db)
    assert (conf["origens"], conf["regioes"], conf["so_reais"], conf["tipos"]) == ("FOR,SSA,REC", "brasil", "1", "passagem")
    tela = site.get("/configuracoes/instagram").text
    assert "Não achei a cidade: Xyzlândia" in tela and 'name="origem" value="REC" checked' in tela
    assert "<b>1</b> promoção passa" in tela

    lista = site.get("/instagram").text
    assert "Saindo de Fortaleza, Salvador ou Recife · só destinos nacionais · preço em reais · só passagens" in lista
    assert "Salvador → Recife" in lista and "Fortaleza → Lisboa" not in lista and "São Paulo → Miami" not in lista

    # nenhuma região marcada não deixa tudo de fora: volta a qualquer destino; sem "preço em reais", milhas entram
    site.post("/configuracoes/instagram", data={"acao": "salvar_filtros", "tipo": ["passagem"]})
    conf = configuracao(db)
    assert (conf["origens"], conf["regioes"], conf["so_reais"]) == ("", ",".join(aeroportos.REGIOES), "0")


# ---------------------------------------------------------------- só ida e volta, só Fortaleza e fotos pré-selecionadas


def test_filtro_do_tipo_de_viagem(db):
    agora = datetime.now()
    promos = {
        "ida_volta": _passagem(db, coletada_em=agora - timedelta(hours=1)),
        "so_ida": _passagem(db, destino="OPO", tipo_viagem="ida", coletada_em=agora - timedelta(hours=2)),
        "nao_diz": _passagem(db, destino="MAD", tipo_viagem=None, coletada_em=agora - timedelta(hours=3)),
        "pacote": _passagem(db, tipo="pacote", origem=None, destino="CUN", lugar="Cancún", titulo="Cancún", preco=4999.0,
                            tipo_viagem=None, coletada_em=agora - timedelta(hours=4)),
    }
    nome = {p.id: chave for chave, p in promos.items()}

    def lista(**filtros):
        conf = configuracao(db)
        conf.update(filtros)
        return [nome[p.id] for p in posts.recentes(db, conf)]

    assert lista() == ["ida_volta", "so_ida", "nao_diz", "pacote"]                 # padrão: todas
    assert lista(viagem="ida_volta") == ["ida_volta", "pacote"]                    # pacote não tem ida e volta: fica
    assert lista(viagem="sem_so_ida") == ["ida_volta", "nao_diz", "pacote"]
    salvar(db, {"viagem": "ida_volta", "origens": "FOR"})
    db.commit()
    conf = configuracao(db)
    assert posts.resumo_filtros(conf)[:3] == ["saindo de Fortaleza", "para qualquer destino", "só ida e volta"]
    assert posts.proxima_para_o_automatico(db, conf).id == promos["ida_volta"].id
    salvar(db, {"viagem": "qualquer coisa"})
    assert configuracao(db)["viagem"] == "todas"


def test_ajuste_fortaleza_e_ida_e_volta_roda_uma_vez(db):
    """O pedido de 14/12: num banco em uso, os filtros passam a Fortaleza e só ida e volta; depois vale a tela."""
    from app.instagram.conf import AJUSTE_1412, ajuste_fortaleza_ida_e_volta
    from app.models import EstadoColetor

    # o banco novo dos testes só ganha a marca (os filtros ficam no padrão)
    assert db.get(EstadoColetor, AJUSTE_1412).valor == "banco novo"
    assert (configuracao(db)["origens"], configuracao(db)["viagem"]) == ("", "todas")

    # um banco que já estava em uso, com os filtros de 08/12 (Fortaleza e Salvador)
    db.delete(db.get(EstadoColetor, AJUSTE_1412))
    salvar(db, {"origens": "FOR,SSA"})
    _passagem(db)
    assert ajuste_fortaleza_ida_e_volta(db) is True
    conf = configuracao(db)
    assert (conf["origens"], conf["viagem"]) == ("FOR", "ida_volta")

    # a equipe muda depois em Configurações: o ajuste não volta a mexer
    salvar(db, {"origens": "FOR,REC", "viagem": "todas"})
    assert ajuste_fortaleza_ida_e_volta(db) is False
    assert configuracao(db)["origens"] == "FOR,REC"


def test_tipo_de_viagem_pela_tela(db, site):
    _passagem(db)
    _passagem(db, destino="OPO", tipo_viagem="ida")
    tela = site.get("/configuracoes/instagram").text
    assert 'name="viagem"' in tela and "Só ida e volta" in tela
    site.post("/configuracoes/instagram", data={"acao": "salvar_filtros", "origem": ["FOR"], "tipo": ["passagem"],
                                                "regiao": list(aeroportos.REGIOES), "preco_reais": "1",
                                                "viagem": "ida_volta"})
    assert configuracao(db)["viagem"] == "ida_volta"
    lista = site.get("/instagram").text
    assert "Saindo de Fortaleza" in lista and "só ida e volta" in lista
    assert "Fortaleza → Lisboa" in lista and "Fortaleza → Porto" not in lista


def test_pre_selecao_de_fotos_e_rodizio(db):
    p = _passagem(db)
    chave = fotos.chave_e_nome(p)[0]
    assert chave == "LIS"
    automatica = fotos.guardar(db, chave, "Lisboa", _jpeg())                       # a que o sistema buscou sozinho
    assert automatica.escolhida and not automatica.pre
    a = fotos.guardar(db, chave, "Lisboa", _jpeg((200, 40, 40)), pre=True)
    b = fotos.guardar(db, chave, "Lisboa", _jpeg((40, 200, 40)), pre=True)
    db.commit()
    # incluir na pré-seleção não troca a principal que já existia
    assert fotos.escolhida(db, chave).id == automatica.id
    assert [f.id for f in fotos.pre_selecionadas(db, chave)] == [a.id, b.id]

    fotos.tornar_principal(db, b)
    assert [f.id for f in fotos.pre_selecionadas(db, chave)] == [b.id, a.id]
    # na tela, a arte abre com a principal; o automático reveza entre as pré-selecionadas (a automática fica fora)
    conf = configuracao(db)
    assert posts.criar_post(db, p, "destaque", "feed", "Ana", conf).foto_id == b.id
    usadas = [posts.criar_post(db, p, "destaque", "feed", "automático", conf, automatico=True).foto_id for _ in range(4)]
    assert usadas == [a.id, b.id, a.id, b.id]

    # tirar a principal passa a vez para a outra; com uma só, o automático usa só ela (18/12)
    fotos.tirar_da_pre(db, b)
    assert fotos.escolhida(db, chave).id == a.id and fotos.foto_da_vez(db, chave).id == a.id
    assert posts.criar_post(db, p, "destaque", "feed", "automático", conf, automatico=True).foto_id == a.id

    assert fotos.chave_do_lugar("lisboa") == ("LIS", "Lisboa", "Lisboa")
    assert fotos.chave_do_lugar("Natal") == ("NAT", "Natal", "Natal Brasil")
    assert fotos.chave_do_lugar("Porto de Galinhas") == ("lugar:porto de galinhas", "Porto de Galinhas", "Porto de Galinhas")


def test_telas_das_fotos_dos_destinos(db, site, monkeypatch):
    _passagem(db)
    _passagem(db, destino="OPO")
    _passagem(db, origem="GRU", destino="MIA")
    salvar(db, {"origens": "FOR"})
    db.commit()
    lista = site.get("/instagram/fotos").text
    assert "Fotos dos destinos" in lista and "<b>Lisboa</b>" in lista and "<b>Porto</b>" in lista
    assert "<b>Miami</b>" not in lista                                       # fora do filtro "saindo de Fortaleza"
    assert "escolher fotos" in lista and "2 destinos com promoção ainda sem fotos" in lista
    assert "Fotos dos destinos" in site.get("/instagram").text

    # enviar duas fotos da agência para Lisboa: entram na pré-seleção e a primeira vira a principal
    r = site.post("/instagram/fotos/destino", data={"chave": "LIS", "acao": "enviar"}, files=[
        ("arquivos", ("a.jpg", _jpeg(), "image/jpeg")), ("arquivos", ("b.jpg", _jpeg((9, 9, 9)), "image/jpeg"))])
    assert "2 foto(s) incluída(s) na pré-seleção de Lisboa" in r.text and "Principal" in r.text
    pre = fotos.pre_selecionadas(db, "LIS")
    assert len(pre) == 2 and pre[0].escolhida and not pre[1].escolhida

    r = site.post("/instagram/fotos/destino", data={"chave": "LIS", "acao": "principal", "foto_id": pre[1].id})
    assert "foto principal de Lisboa" in r.text
    db.expire_all()
    assert fotos.escolhida(db, "LIS").id == pre[1].id
    r = site.post("/instagram/fotos/destino", data={"chave": "LIS", "acao": "tirar", "foto_id": pre[1].id})
    db.expire_all()
    assert [f.id for f in fotos.pre_selecionadas(db, "LIS")] == [pre[0].id] and "Outras fotos guardadas" in r.text
    r = site.post("/instagram/fotos/destino", data={"chave": "LIS", "acao": "incluir", "foto_id": pre[1].id})
    assert len(fotos.pre_selecionadas(db, "LIS")) == 2
    assert "2 fotos pré-selecionadas" in site.get("/instagram/fotos").text

    # foto de um destino não mexe na de outro; destino digitado à mão (lugar sem aeroporto) também abre
    outra = site.post("/instagram/fotos/destino", data={"chave": "OPO", "acao": "principal", "foto_id": pre[0].id})
    assert outra.status_code == 404
    assert "Fotos de Porto de Galinhas" in site.get("/instagram/fotos/destino?lugar=Porto de Galinhas").text
    assert "Fotos de Lisboa" in site.get("/instagram/fotos/destino?lugar=lisboa").text
    assert site.get("/instagram/fotos?q=").status_code == 200

    # a busca no banco de fotos (simulada) e a inclusão pela foto do banco
    gravar(db, "pixabay", "chave-de-teste")
    db.commit()
    monkeypatch.setattr(fotos, "buscar_fotos", lambda conf, termo, quantidade=12, **k: [
        {"id": "77", "foto": "https://pixabay.com/get/x.jpg", "miniatura": "https://cdn.pixabay.com/x.jpg",
         "fotografo": "Fulano", "link": "https://pixabay.com/photos/77/", "servico": "pixabay", "alt": termo}])
    achadas = site.get("/instagram/fotos/buscar?busca=Lisboa").json()
    assert achadas["fotos"][0]["id"] == "77"
    assert site.get("/instagram/fotos/buscar?busca=").status_code == 400
    monkeypatch.setattr(fotos, "baixar", lambda db_, chave, nome, opcao, servico, pre=False, **k: fotos.guardar(
        db_, chave, nome, _jpeg((1, 2, 3)), fonte=servico, credito="Foto: Fulano / Pixabay", pre=pre))
    r = site.post("/instagram/fotos/destino", data={"chave": "OPO", "acao": "banco", "servico": "pixabay",
                                                    "endereco": "https://pixabay.com/get/x.jpg", "externo_id": "77",
                                                    "fotografo": "Fulano", "link": "https://pixabay.com/photos/77/"})
    assert "Foto incluída na pré-seleção de Porto" in r.text and "Foto: Fulano / Pixabay" in r.text
    r = site.post("/instagram/fotos/destino", data={"chave": "OPO", "acao": "banco", "servico": "pixabay",
                                                    "endereco": "https://exemplo.com/x.jpg"})
    assert r.status_code == 400
