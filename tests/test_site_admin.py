"""Painel do site da agência dentro do MVO: grava no Firestore do site com o login de administrador do site.
Um Firebase falso (em memória) faz o papel do login e do banco do site."""
import base64
import json
from datetime import date, timedelta
from io import BytesIO
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook
from PIL import Image

from app import site_admin as site
from app.main import app
from app.models import Promocao
from app.rotas import site as rotas_site

FUTURO = (date.today() + timedelta(days=60)).isoformat()
VOLTA = (date.today() + timedelta(days=67)).isoformat()
PASSADO = (date.today() - timedelta(days=3)).isoformat()


def _jpeg(cor=(20, 60, 140), tam=(1600, 900)) -> bytes:
    saida = BytesIO()
    Image.new("RGB", tam, cor).save(saida, format="JPEG")
    return saida.getvalue()


class FirebaseFalso:
    """Login (identitytoolkit) + Firestore REST, com as regras do site: ler é livre; gravar só com o token do admin."""

    def __init__(self, email="admin@agencia.com", senha="certa"):
        self.email, self.senha = email, senha
        self.docs: dict[str, dict[str, dict]] = {"promocoes": {}, "destaques": {}, "config": {}}
        self.logins = 0
        self.escritas = []

    def responder(self, r: httpx.Request) -> httpx.Response:
        if r.url.host == "identitytoolkit.googleapis.com":
            corpo = json.loads(r.content)
            if (corpo["email"], corpo["password"]) != (self.email, self.senha):
                return httpx.Response(400, json={"error": {"message": "INVALID_LOGIN_CREDENTIALS"}})
            self.logins += 1
            return httpx.Response(200, json={"idToken": "token-admin", "expiresIn": "3600"})
        caminho = r.url.path.split("/documents", 1)[1]
        autorizado = r.headers.get("authorization") == "Bearer token-admin"
        if r.method != "GET" and not autorizado:
            return httpx.Response(403, json={"error": {"message": "Missing or insufficient permissions."}})
        if r.method == "POST" and caminho == ":commit":
            for w in json.loads(r.content)["writes"]:
                col, doc_id = w["update"]["name"].split("/documents/")[1].split("/")
                if w.get("currentDocument", {}).get("exists") is False and doc_id in self.docs[col]:
                    return httpx.Response(409, json={"error": {"message": "exists"}})
                campos = dict(w["update"]["fields"])
                for t in w.get("updateTransforms", []):
                    campos[t["fieldPath"]] = {"timestampValue": "2026-12-11T12:00:00Z"}
                self.docs[col][doc_id] = campos
                self.escritas.append(("criar", col, doc_id))
            return httpx.Response(200, json={})
        partes = caminho.strip("/").split("/")
        col = partes[0]
        if len(partes) == 1:   # lista
            if col == "config":
                return httpx.Response(403, json={})
            mascara = parse_qs(r.url.query.decode()).get("mask.fieldPaths")
            docs = [self._doc(col, i, mascara) for i in self.docs[col]]
            return httpx.Response(200, json={"documents": docs} if docs else {})
        doc_id = partes[1]
        if col == "config" and not autorizado:
            return httpx.Response(403, json={"error": {"message": "Missing or insufficient permissions."}})
        if doc_id not in self.docs[col]:
            return httpx.Response(404, json={"error": {"message": "not found"}})
        if r.method == "GET":
            return httpx.Response(200, json=self._doc(col, doc_id, parse_qs(r.url.query.decode()).get("mask.fieldPaths")))
        if r.method == "PATCH":
            q = parse_qs(r.url.query.decode())
            campos = json.loads(r.content)["fields"]
            for k in q["updateMask.fieldPaths"]:
                self.docs[col][doc_id][k] = campos[k]
            self.escritas.append(("atualizar", col, doc_id))
            return httpx.Response(200, json={})
        if r.method == "DELETE":
            del self.docs[col][doc_id]
            self.escritas.append(("apagar", col, doc_id))
            return httpx.Response(200, json={})
        return httpx.Response(405)

    def _doc(self, col, doc_id, mascara=None):
        campos = self.docs[col][doc_id]
        if mascara:
            campos = {k: v for k, v in campos.items() if k in mascara}
        return {"name": f"projects/mundial-viagens/databases/(default)/documents/{col}/{doc_id}", "fields": campos}

    def valor(self, col, doc_id):
        return {k: site.de_firestore(v) for k, v in self.docs[col][doc_id].items()}


@pytest.fixture()
def firebase(monkeypatch):
    falso = FirebaseFalso()
    monkeypatch.setattr(site, "TRANSPORTE", httpx.MockTransport(falso.responder))
    monkeypatch.setattr(rotas_site, "_sincronizar_mvo", lambda: None)
    site.esquecer_token()
    site._fotos_cache.clear()
    yield falso
    site.esquecer_token()


@pytest.fixture()
def painel(db, firebase):
    with TestClient(app) as cliente:
        cliente.post("/login", data={"login": "admin", "senha": "admin123"})
        r = cliente.post("/site/configuracao", data={"acao": "login", "email": "admin@agencia.com", "senha": "certa"})
        assert r.status_code in (200, 303)
        yield cliente


def _viagem(**mais):
    return {"categoria": "pacote", "lugar": "Lisboa e Porto", "etiqueta": "Europa", "descricao": "9 noites",
            "dataSaida": FUTURO, "dataVolta": VOLTA, "exibirAte": "", "preco": "8.640", "parcelas": "10x",
            "sobre": "Duas cidades.", "destaque": True, "fotos": ["data:image/jpeg;base64,AAAA"],
            "blocos": [{"tipo": "lista", "icone": "✅", "titulo": "O que está incluso", "texto": "Aéreo\nHotel", "foto": ""},
                       {"tipo": "texto", "titulo": "", "texto": "   "}], **mais}


# ---------------------------------------------------------------- regras iguais às do painel do site


def test_valores_como_no_painel_do_site():
    assert site.ler_valor("8.640") == 8640 and site.ler_valor("8.640,50") == 8640.5 and site.ler_valor("R$ 990") == 990
    assert site.ler_valor("") == "A definir" and site.ler_valor("Sob consulta") == "Sob consulta"
    assert site.ler_valor_solto("a partir de R$ 1.290 por pessoa") == 1290
    assert (site.ler_parcelas("10x"), site.ler_parcelas("em até 12 vezes"), site.ler_parcelas(1), site.ler_parcelas(30)) == (10, 12, 0, 0)
    assert site.preco_texto({"preco": 8640}) == "a partir de R$ 8.640"
    assert site.preco_texto({"preco": 8640.5}) == "a partir de R$ 8.640,50"
    assert site.ler_data("10/07/2027") == "2027-07-10" and site.ler_data("2027-07-10") == "2027-07-10"
    assert site.ler_data("10 de julho de 2027") == "2027-07-10" and site.ler_data(46578) == "2027-07-10"
    assert site.ler_data("ontem") == ""


def test_firestore_ida_e_volta():
    dados = {"a": "x", "b": 3, "c": 2.5, "d": True, "e": [1, {"f": "g"}], "h": None}
    assert {k: site.de_firestore(site.para_firestore(v)) for k, v in dados.items()} == dados
    assert site.para_firestore(8640.0) == {"integerValue": "8640"}   # como o número inteiro do JavaScript


def test_viagem_conferida_antes_de_gravar():
    v, erros = site.limpar_viagem(_viagem())
    assert erros == []
    assert (v["preco"], v["parcelas"], v["exibirAte"], v["destaque"]) == (8640, 10, FUTURO, True)
    assert len(v["blocos"]) == 1   # bloco vazio não vai para o site
    assert site.limpar_viagem(_viagem(lugar=" "))[1] == ["Preencha o lugar."]
    assert "A data de volta não pode ser antes da saída." in site.limpar_viagem(_viagem(dataVolta=PASSADO))[1]
    assert "A data de exibição já passou" in " ".join(site.limpar_viagem(_viagem(exibirAte=PASSADO))[1])
    assert "pesadas demais" in " ".join(site.limpar_viagem(_viagem(fotos=["data:image/jpeg;base64," + "A" * 950_000]))[1])
    assert site.limpar_viagem(_viagem(fotos=["javascript:alert(1)", "https://x/y.jpg"]))[0]["fotos"] == ["https://x/y.jpg"]


# ---------------------------------------------------------------- login do site


def test_login_errado_nao_e_guardado(db, firebase):
    with TestClient(app) as c:
        c.post("/login", data={"login": "admin", "senha": "admin123"})
        c.post("/site/configuracao", data={"acao": "login", "email": "admin@agencia.com", "senha": "errada"})
        assert not site.configurado(db)
        r = c.post("/site/viagens/salvar", json={"dados": _viagem()})
        assert r.status_code == 400 and "login de administrador" in r.json()["erro"]
    assert firebase.escritas == []


def test_senha_guardada_cifrada(db, painel):
    from app.servicos import ler_estado
    assert site.configurado(db)
    assert "certa" not in (ler_estado(db, site.CHAVE_SENHA) or "")
    # trocar só o e-mail mantém a senha guardada
    painel.post("/site/configuracao", data={"acao": "login", "email": "admin@agencia.com", "senha": ""})
    assert site.credenciais(db) == ("admin@agencia.com", "certa")


def test_so_quem_configura_ve_o_painel(db, firebase):
    from app.models import Usuario
    from app.servicos import gerar_hash_senha as hash_senha
    db.add(Usuario(nome="Bia", login="bia", senha_hash=hash_senha("senha123"), papel="atendente"))
    db.commit()
    with TestClient(app) as c:
        c.post("/login", data={"login": "bia", "senha": "senha123"})
        assert c.get("/site", follow_redirects=False).status_code in (303, 403)
        assert c.post("/site/viagens/salvar", json={"dados": _viagem()}, follow_redirects=False).status_code in (303, 403)
    assert firebase.escritas == []


# ---------------------------------------------------------------- viagens


def test_publicar_editar_e_remover_viagem(db, painel, firebase):
    r = painel.post("/site/viagens/salvar", json={"dados": _viagem()})
    assert r.status_code == 200, r.text
    doc_id = r.json()["id"]
    assert r.json()["link"] == f"https://mundialviagens.com/promo.html?id={doc_id}"
    v = firebase.valor("promocoes", doc_id)
    assert (v["lugar"], v["preco"], v["parcelas"], v["exibirAte"], v["criadoEm"]) == ("Lisboa e Porto", 8640, 10, FUTURO, "2026-12-11T12:00:00Z")

    tela = painel.get("/site")
    assert "Lisboa e Porto" in tela.text and "a partir de R$ 8.640" in tela.text and "em até 10x" in tela.text
    assert "No site" in tela.text

    editar = painel.get(f"/site/viagens/{doc_id}/editar")
    assert editar.status_code == 200 and "Editando: Lisboa e Porto" in editar.text

    r = painel.post("/site/viagens/salvar", json={"id": doc_id, "dados": _viagem(preco="7.990", lugar="Lisboa")})
    assert r.json()["editada"] is True
    v = firebase.valor("promocoes", doc_id)
    assert (v["lugar"], v["preco"], v["criadoEm"]) == ("Lisboa", 7990, "2026-12-11T12:00:00Z")   # criadoEm mantido

    painel.post(f"/site/viagens/{doc_id}/destaque", data={"destaque": "0"})
    assert firebase.valor("promocoes", doc_id)["destaque"] is False

    painel.post(f"/site/viagens/{doc_id}/remover")
    assert doc_id not in firebase.docs["promocoes"]


def test_erro_de_validacao_volta_para_a_tela(painel, firebase):
    r = painel.post("/site/viagens/salvar", json={"dados": _viagem(dataSaida="")})
    assert r.status_code == 400 and "data de saída" in r.json()["erro"]
    assert firebase.escritas == []


def test_foto_da_lista(painel, firebase):
    foto = "data:image/jpeg;base64," + base64.b64encode(_jpeg(tam=(40, 30))).decode()
    doc_id = painel.post("/site/viagens/salvar", json={"dados": _viagem(fotos=[foto])}).json()["id"]
    r = painel.get(f"/site/foto/promocoes/{doc_id}")
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    assert painel.get("/site/foto/outra/abc").status_code == 404


def test_expiradas_ficam_fora_da_lista_principal(painel, firebase):
    firebase.docs["promocoes"]["velha"] = {k: site.para_firestore(v) for k, v in
                                           {"lugar": "Gramado antigo", "exibirAte": PASSADO, "dataSaida": PASSADO}.items()}
    assert "Gramado antigo" not in painel.get("/site").text
    assert "Gramado antigo" in painel.get("/site?ver=expiradas").text


# ---------------------------------------------------------------- uma promoção do MVO → site


def test_promocao_do_mvo_preenche_a_viagem(db, painel):
    p = Promocao(fonte="google_flights", tipo="passagem", origem="FOR", destino="LIS", preco=3200.0, companhia="TAP",
                 data_inicio=date.today() + timedelta(days=40), data_fim=date.today() + timedelta(days=50),
                 tipo_viagem="ida_volta", titulo="FOR → LIS")
    db.add(p)
    db.commit()
    v = site.de_promocao(p)
    assert v["lugar"] == "Lisboa" and v["preco"] == 3200 and "TAP" in v["descricao"] and "Fortaleza" in v["descricao"]
    tela = painel.get(f"/site/viagens/nova?promocao={p.id}")
    assert tela.status_code == 200 and "Preenchido com a promoção" in tela.text
    assert "data:image/jpeg;base64," in tela.text   # a arte do MVO vira a foto


def test_promocao_parcelada_vai_com_o_total():
    p = Promocao(fonte="telegram", tipo="pacote", lugar="Maragogi", preco=399.0, parcelas=10)
    assert site.de_promocao(p)["preco"] == 3990 and site.de_promocao(p)["parcelas"] == 10


def test_botao_publicar_no_site_na_lista_de_promocoes(db, painel):
    db.add(Promocao(fonte="manual", tipo="pacote", lugar="Maragogi", titulo="Maragogi", preco=1500.0, status="ativa"))
    db.commit()
    assert "/site/viagens/nova?promocao=" in painel.get("/promocoes").text


# ---------------------------------------------------------------- por foto ou planilha


def test_planilha_vira_viagens_para_conferir(painel):
    wb = Workbook()
    ws = wb.active
    ws.append(["Viagens da agência"])
    ws.append(["Lugar *", "Seção do site", "Saída *", "Volta", "Preço *", "Parcelas", "O que está incluso"])
    ws.append(["Gramado", "Grupo", "10/07/2030", "15/07/2030", "R$ 3.490", "10x", "Aéreo; Hotel"])
    ws.append(["Fátima", "romaria", "02/05/2020", "", "Sob consulta", "", ""])
    saida = BytesIO()
    wb.save(saida)
    r = painel.post("/site/importar/ler", files={"arquivo": ("viagens.xlsx", saida.getvalue(), "application/octet-stream")})
    itens = r.json()["itens"]
    assert [i["v"]["lugar"] for i in itens] == ["Gramado", "Fátima"]
    g = itens[0]["v"]
    assert (g["categoria"], g["dataSaida"], g["preco"], g["parcelas"]) == ("grupo", "2030-07-10", 3490, 10)
    assert g["blocos"][0]["texto"] == "Aéreo\nHotel" and itens[0]["avisos"] == []
    assert itens[1]["v"]["categoria"] == "peregrinacao" and "A data de saída já passou." in itens[1]["avisos"]


def test_csv_e_modelo(painel):
    csv = "Lugar;Saída;Preço\nRecife;10/07/2030;990\n".encode()
    r = painel.post("/site/importar/ler", files={"arquivo": ("v.csv", csv, "text/csv")})
    assert r.json()["itens"][0]["v"]["preco"] == 990
    modelo = painel.get("/site/importar/modelo.xlsx")
    assert modelo.status_code == 200 and modelo.content[:2] == b"PK"
    r = painel.post("/site/importar/ler", files={"arquivo": ("modelo.xlsx", modelo.content, "application/octet-stream")})
    assert len(r.json()["itens"]) == 2


def test_arte_lida_pela_ia(painel, monkeypatch):
    from app import ia
    pedidos = []

    def falso(partes, esquema, **kw):
        pedidos.append(partes)
        return {"viagens": [{"lugar": "Porto de Galinhas", "categoria": "pacote", "dataSaida": "2030-01-10",
                             "dataVolta": "2030-01-15", "preco": "1.890", "parcelas": 10, "incluso": ["Aéreo", "Hotel"],
                             "exibirAte": "", "sobre": "Praias.", "etiqueta": "Nordeste", "descricao": "5 noites"}]}
    monkeypatch.setattr(ia, "gerar_json", falso)
    r = painel.post("/site/importar/ler", files={"arquivo": ("arte.jpg", _jpeg(), "image/jpeg")})
    item = r.json()["itens"][0]
    assert item["v"]["preco"] == 1890 and item["v"]["exibirAte"] == "2030-01-10" and item["origem"] == "foto"
    assert item["v"]["fotos"][0].startswith("data:image/jpeg;base64,")
    img = Image.open(BytesIO(base64.b64decode(item["v"]["fotos"][0].split(",")[1])))
    assert max(img.size) == 1100   # a arte é reduzida como no painel do site
    assert "inline_data" in pedidos[0][1]


def test_escrever_com_ia(painel, monkeypatch):
    from app import ia
    monkeypatch.setattr(ia, "gerar_json", lambda partes, esquema, **kw: {"descricao": "5 noites", "sobre": "Mar azul.",
                                                                          "etiqueta": "Nordeste", "incluso": [], "dicas": ""})
    r = painel.post("/site/ia/texto", json={"dados": {"lugar": "Maragogi"}})
    assert r.json()["sobre"] == "Mar azul." and r.json()["etiqueta"] == "Nordeste"


# ---------------------------------------------------------------- Em destaque e chave do Google AI do painel


def test_destaques(painel, firebase):
    r = painel.post("/site/destaques/salvar", json={"dados": {"tipo": "promocao", "titulo": "Rio de Janeiro", "ordem": "2",
                                                              "link": "promo.html?id=abc", "ativo": True, "imagem": ""}})
    doc_id = r.json()["id"]
    assert firebase.valor("destaques", doc_id)["ordem"] == 2
    assert "Rio de Janeiro" in painel.get("/site/destaques").text
    r = painel.post("/site/destaques/salvar", json={"dados": {"titulo": "X", "link": "javascript:alert(1)"}})
    assert r.status_code == 400
    painel.post("/site/destaques/salvar", json={"id": doc_id, "dados": {"titulo": "Rio", "ativo": False}})
    assert firebase.valor("destaques", doc_id)["ativo"] is False
    painel.post(f"/site/destaques/{doc_id}/remover")
    assert doc_id not in firebase.docs["destaques"]


def test_chave_do_painel_do_site(painel, firebase):
    painel.post("/site/configuracao", data={"acao": "chave_ia", "chave": "AIzaChaveNova123"})
    assert firebase.valor("config", "ia")["geminiKey"] == "AIzaChaveNova123"
    tela = painel.get("/site/configuracao")
    assert "AIzaChaveNova123" not in tela.text


def test_menu_tem_site_da_agencia(painel):
    assert 'href="/site"' in painel.get("/promocoes").text
