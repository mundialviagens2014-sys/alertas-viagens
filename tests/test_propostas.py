"""Propostas de viagem: conteúdo e contas, hotéis sugeridos (SerpApi simulada), print do voo e textos pela IA (Gemini
simulado), PDF, Word, as telas e a página do cliente."""
import io
import json
import zipfile
from datetime import date

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.config import settings
from app.main import app
from app.models import Cliente, ImagemProposta, PropostaViagem
from app.propostas import dados as d
from app.propostas import pdf, word
from app.propostas import servico as sv


@pytest.fixture()
def site(db):
    with TestClient(app) as cliente:
        cliente.post("/login", data={"login": "admin", "senha": "admin123"})
        yield cliente


def _jpeg(cor=(40, 120, 200), tamanho=(1200, 800), formato="JPEG") -> bytes:
    saida = io.BytesIO()
    Image.new("RGB", tamanho, cor).save(saida, formato)
    return saida.getvalue()


def _conteudo() -> dict:
    return d.normalizar({
        "titulo": "Proposta de viagem: Hong Kong e Guangzhou", "cliente": "Maria Oliveira", "pessoas": 4,
        "voos": {"texto": "Ida e volta entre Goiânia (GYN) e Hong Kong (HKG).", "grupos": [{"trechos": [
            {"tipo": "Ida", "origem": "Goiânia", "origem_codigo": "gyn", "destino": "Hong Kong", "data": "2027-04-12",
             "saida": "14:50", "chegada": "6:35", "chegada_data": "2027-04-14", "duracao": "28h45",
             "conexoes": "com conexão de 1h em São Paulo e conexão de 2h em Bruxelas"},
            {"tipo": "Volta", "origem": "Hong Kong", "destino": "Goiânia", "data": "2027-04-29", "saida": "11h05",
             "chegada": "09:05", "chegada_data": "2027-04-30", "duracao": "33h", "voo": "CX881",
             "companhia": "Cathay Pacific", "aeronave": "Airbus A350-900"}]}]},
        "hoteis": {"texto": "Todas as tarifas **não são reembolsáveis**.", "itens": [
            {"nome": "Mercure Guangzhou Financial City", "cidade": "Guangzhou", "entrada": "2027-04-14",
             "saida": "2027-04-19", "regime": "Café da manhã incluso", "quarto": "Duplo", "reembolsavel": "nao",
             "destaques": "Localização: 14 km da Feira de Cantão\n\n", "nota": "8,6"}]},
        "valores": {"tabelas": [{"pessoas": 4, "rotulo_total": "Valor por pessoa (aéreo + hotel)", "linhas": [
            {"descricao": "Voo ida e volta, Goiânia – Hong Kong", "por_pessoa": "11.530", "pessoas": "3"},
            {"descricao": "Mercure Guangzhou Financial City, 14/04 a 19/04", "por_pessoa": "2.815"}]}]},
    })


# ---------------------------------------------------------------- conteúdo e contas


def test_numeros_e_limpeza():
    assert [d.numero_br(x) for x in ("11.530", "2.815,50", "1415", "4.6", "R$ 1.234,00", "abc", -3, None)] == \
        [11530, 2815.5, 1415, 4.6, 1234, None, None, None]
    c = d.normalizar({"pessoas": "500", "voos": {"grupos": [{"trechos": [{"tipo": "x", "saida": "25:00",
                                                                          "data": "ontem"}]}] * 9},
                      "hoteis": {"itens": [{"site": "javascript:alert(1)", "mapa": "https://maps.google.com/x",
                                            "reembolsavel": "talvez", "estrelas": "9"}]}})
    assert c["pessoas"] == 99 and len(c["voos"]["grupos"]) == d.MAX_GRUPOS
    t = c["voos"]["grupos"][0]["trechos"][0]
    assert (t["tipo"], t["saida"], t["data"]) == ("Trecho", "", "")
    h = c["hoteis"]["itens"][0]
    assert (h["site"], h["mapa"], h["reembolsavel"], h["estrelas"]) == ("", "https://maps.google.com/x", "", 5)
    assert d.normalizar(None)["titulo"] == "Proposta de viagem"


def test_vista_como_na_proposta_da_agencia():
    v = d.vista(_conteudo())
    ida, volta = v["voos"]["grupos"][0]["trechos"]
    assert ida["titulo"] == "Ida: Goiânia para Hong Kong, 12/04 (segunda-feira)"
    assert ida["itens"] == ["Saída de Goiânia (GYN) às 14h50", "Chegada a Hong Kong às 06h35 do dia 14/04",
                            "Tempo total de viagem: 28h45, com conexão de 1h em São Paulo e conexão de 2h em Bruxelas"]
    assert "Voo CX881 (Cathay Pacific), Airbus A350-900" in volta["itens"]
    hotel = v["hoteis"]["itens"][0]
    assert hotel["titulo"] == "Mercure Guangzhou Financial City: 14/04 a 19/04 (5 noites)"
    assert hotel["itens"] == ["Café da manhã incluso", "Quarto duplo", "Tarifa não reembolsável",
                              "Localização: 14 km da Feira de Cantão"]
    assert hotel["nota_texto"] == "nota 8,6 de 10"
    assert v["hoteis"]["texto"] == [[("Todas as tarifas ", False), ("não são reembolsáveis", True), (".", False)]]
    t = v["valores"][0]
    assert t["linhas"][0]["total"] == "R$ 34.590 (para 3 pessoas)" and t["linhas"][1]["total"] == "R$ 11.260"
    assert (t["por_pessoa"], t["total"], t["coluna_total"]) == ("R$ 14.345", "R$ 45.850", "Total para 4 pessoas")


def test_montar_valores_com_os_voos_e_hoteis():
    c = _conteudo()
    c["valores"]["tabelas"][0]["linhas"] = [{"descricao": "Mercure Guangzhou Financial City, 14/04 a 19/04",
                                             "por_pessoa": 2815.0, "pessoas": None},
                                            {"descricao": "", "por_pessoa": None, "pessoas": None}]
    novo = d.montar_valores(c)
    linhas = novo["valores"]["tabelas"][0]["linhas"]
    assert [l["descricao"] for l in linhas] == ["Mercure Guangzhou Financial City, 14/04 a 19/04",
                                                 "Voo ida e volta, Goiânia – Hong Kong"]
    assert linhas[0]["por_pessoa"] == 2815.0  # o valor que já estava fica


# ---------------------------------------------------------------- IA (Gemini simulado)


def _gemini(resposta: dict, pedidos: list | None = None) -> httpx.Client:
    def responder(pedido: httpx.Request) -> httpx.Response:
        if pedidos is not None:
            pedidos.append(json.loads(pedido.content))
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(resposta)}]}}]})
    return httpx.Client(transport=httpx.MockTransport(responder))


def test_ler_print_do_voo(monkeypatch):
    monkeypatch.setattr(settings, "gemini_api_key", "teste")
    pedidos = []
    cliente = _gemini({"trechos": [
        {"tipo": "Ida", "origem": "Goiânia", "origem_codigo": "GYN", "destino": "Hong Kong", "destino_codigo": "HKG",
         "data": "2027-04-12", "saida": "14:50", "chegada": "06:35", "chegada_data": "2027-04-14",
         "duracao": "28 h 45 min", "paradas": 2, "conexoes": "com 2 conexões", "companhia": "LATAM e Cathay Pacific"}],
        "bagagem": "1 mala de 23 kg"}, pedidos)
    lido = sv.ler_print_voo(_jpeg(), hoje=date(2026, 12, 9), cliente_http=cliente)
    assert lido["trechos"][0]["duracao"] == "28h45" and lido["trechos"][0]["chegada_data"] == "2027-04-14"
    assert lido["bagagem"] == "1 mala de 23 kg"
    partes = pedidos[0]["contents"][0]["parts"]
    assert "09/12/2026" in partes[0]["text"] and partes[1]["inline_data"]["mime_type"] == "image/jpeg"
    with pytest.raises(sv.FalhaProposta, match="Não achei voo"):
        sv.ler_print_voo(_jpeg(), cliente_http=_gemini({"trechos": []}))
    monkeypatch.setattr(settings, "gemini_api_key", "")
    with pytest.raises(sv.FalhaProposta, match="GEMINI_API_KEY"):
        sv.ler_print_voo(_jpeg())


def test_textos_pela_ia_sem_valores(monkeypatch):
    monkeypatch.setattr(settings, "gemini_api_key", "teste")
    pedidos = []
    c = _conteudo()
    novo = sv.escrever_textos(c, cliente_http=_gemini({
        "apresentacao": "Olá, Maria! Aqui está a sua viagem.", "voos_texto": "Ida e volta com conexões.",
        "hoteis_texto": "Um hotel com **café da manhã**.", "hoteis": [{"n": 0, "descricao": "Hotel moderno."}]}, pedidos))
    assert novo["apresentacao"] == "Olá, Maria! Aqui está a sua viagem." and novo["voos"]["texto"] == "Ida e volta com conexões."
    assert novo["hoteis"]["itens"][0]["descricao"] == "Hotel moderno."
    enviado = pedidos[0]["contents"][0]["parts"][0]["text"]
    assert "11530" not in enviado and "11.530" not in enviado and "Maria" in enviado and "Oliveira" not in enviado


# ---------------------------------------------------------------- hotéis (SerpApi simulada)


def _serpapi(pedidos: list) -> httpx.Client:
    def responder(pedido: httpx.Request) -> httpx.Response:
        pedidos.append(pedido)
        if pedido.url.host == "serpapi.com":
            return httpx.Response(200, json={"properties": [
                {"name": "Hotel Centro", "type": "hotel", "description": "No centro.", "overall_rating": 4.4, "reviews": 900,
                 "extracted_hotel_class": 4, "rate_per_night": {"extracted_lowest": 420},
                 "total_rate": {"extracted_lowest": 2100}, "amenities": ["Café da manhã incluído"],
                 "nearby_places": [{"name": "Feira de Cantão"}],
                 "images": [{"thumbnail": "https://img.exemplo/p1.jpg", "original_image": "https://img.exemplo/g1.jpg"},
                            {"original_image": "https://img.exemplo/g2.jpg"}, {"original_image": "http://inseguro/x.jpg"}]},
                {"name": "Hotel Longe", "overall_rating": 3.9, "reviews": 50, "extracted_hotel_class": 3,
                 "rate_per_night": {"extracted_lowest": 200}}]})
        return httpx.Response(200, content=_jpeg((200, 100, 50)))
    return httpx.Client(transport=httpx.MockTransport(responder))


def test_sugerir_e_por_o_hotel_na_proposta(db, monkeypatch):
    monkeypatch.setattr(settings, "serpapi_key", "teste")
    monkeypatch.setattr(settings, "gemini_api_key", "")
    pedidos = []
    cliente = _serpapi(pedidos)
    p = sv.criar(db, _conteudo(), "Ana")
    r = sv.sugerir_hoteis(db, p, "Guangzhou", date(2027, 4, 19), date(2027, 4, 24), 4, perto="Feira de Cantão",
                          quartos=2, cliente_http=cliente)
    assert r["fonte"] == "google" and r["hoteis"][0]["nome"] == "Hotel Centro" and r["por_quarto"] == 2
    busca = pedidos[0].url.params
    assert (busca["q"], busca["adults"], busca["check_in_date"]) == ("Guangzhou, perto de Feira de Cantão", "2", "2027-04-19")
    c = sv.adicionar_hotel(db, p, sv.conteudo(p), 0, cliente_http=cliente)
    h = c["hoteis"]["itens"][1]
    assert (h["nome"], h["entrada"], h["saida"], h["estrelas"]) == ("Hotel Centro", "2027-04-19", "2027-04-24", 4)
    assert h["destaques"] == ["Perto de Feira de Cantão"] and h["quarto"] == "Duplo"  # segue o quarto do hotel anterior
    assert len(h["fotos"]) == 2  # o endereço sem https não é baixado
    assert all(db.get(ImagemProposta, i).proposta_id == p.id for i in h["fotos"])
    with pytest.raises(sv.FalhaProposta, match="não está mais aqui"):
        sv.adicionar_hotel(db, p, c, 9)


def test_sem_serpapi_a_ia_sugere(db, monkeypatch):
    monkeypatch.setattr(settings, "serpapi_key", "")
    monkeypatch.setattr(settings, "gemini_api_key", "teste")
    p = sv.criar(db, _conteudo(), "Ana")
    r = sv.sugerir_hoteis(db, p, "Lisboa", date(2027, 5, 1), date(2027, 5, 4), 2, cliente_http=_gemini(
        {"hoteis": [{"nome": "Hotel Avenida", "estrelas": 4, "bairro": "Baixa", "por_que": "Perto do Rossio."}]}))
    assert r["fonte"] == "ia" and "sem preço" in r["aviso"] and r["hoteis"][0]["nome"] == "Hotel Avenida"
    with pytest.raises(sv.FalhaProposta, match="datas"):
        sv.sugerir_hoteis(db, p, "Lisboa", date(2027, 5, 4), date(2027, 5, 1), 2)


# ---------------------------------------------------------------- PDF e Word


def test_pdf_e_word(db):
    p = sv.criar(db, _conteudo(), "Ana")
    foto = sv.guardar_imagem(db, p, _jpeg(formato="PNG"), "hotel")
    impressao = sv.guardar_imagem(db, p, _jpeg((250, 250, 250), (900, 500)), "print")
    c = sv.conteudo(p)
    c["hoteis"]["itens"][0]["fotos"] = [foto.id, foto.id]
    c["voos"]["grupos"][0]["prints"] = [impressao.id]
    imagens = sv.imagens(db, p)
    arquivo_pdf = pdf.gerar(c, imagens, "Mundial Viagens", "5585999998888")
    assert arquivo_pdf.startswith(b"%PDF") and len(arquivo_pdf) > 5000
    arquivo_word = word.gerar(c, imagens, "Mundial Viagens", "5585999998888")
    documento = zipfile.ZipFile(io.BytesIO(arquivo_word)).read("word/document.xml").decode()
    assert "Hong Kong e Guangzhou" in documento and "Tempo total de viagem: 28h45" in documento
    assert "R$ 34.590 (para 3 pessoas)" in documento and "Valor por pessoa (aéreo + hotel): R$ 14.345" in documento


# ---------------------------------------------------------------- telas e página do cliente


def test_telas_e_pagina_do_cliente(db, site):
    cli = Cliente(nome="Maria Oliveira", telefone="5562999991111")
    db.add(cli)
    db.commit()
    assert "Nova proposta" in site.get(f"/clientes/{cli.id}").text
    assert site.get("/propostas").status_code == 200
    r = site.post("/propostas/nova", data={"cliente": f"Maria Oliveira (#{cli.id})", "destinos": "Hong Kong e Guangzhou",
                                           "pessoas": "4"}, follow_redirects=False)
    p = db.query(PropostaViagem).one()
    assert r.headers["location"] == f"/propostas/{p.id}" and p.cliente_id == cli.id
    assert (p.titulo, sv.conteudo(p)["cliente"]) == ("Proposta de viagem: Hong Kong e Guangzhou", "Maria Oliveira")
    editor = site.get(f"/propostas/{p.id}")
    assert editor.status_code == 200 and "api.whatsapp.com/send?phone=5562999991111" in editor.text

    # o editor manda o conteúdo inteiro; ações mexem na estrutura
    c = _conteudo()
    r = site.post(f"/propostas/{p.id}", json={"conteudo": c, "status": "enviada"})
    assert r.json()["ok"] and not r.json()["recarregar"]
    r = site.post(f"/propostas/{p.id}", json={"conteudo": c, "acao": "trecho:0"})
    assert r.json()["recarregar"]
    db.expire_all()
    c = sv.conteudo(p)
    assert p.status == "enviada" and len(c["voos"]["grupos"][0]["trechos"]) == 3
    assert site.post(f"/propostas/{p.id}", json={"conteudo": c, "acao": "explodir"}).status_code == 400
    site.post(f"/propostas/{p.id}", json={"conteudo": c, "acao": "montar_valores:0"})

    # imagens: print do voo (sem IA) e foto do hotel; arquivo que não é imagem é recusado
    r = site.post(f"/propostas/{p.id}/imagem", data={"destino": "print:0"}, files={"arquivo": ("voo.png", _jpeg(formato="PNG"), "image/png")})
    assert r.json()["ok"]
    r = site.post(f"/propostas/{p.id}/imagem", data={"destino": "hotel:0"}, files={"arquivo": ("h.jpg", _jpeg(), "image/jpeg")})
    foto = r.json()["imagem"]
    assert "consiga abrir" in site.post(f"/propostas/{p.id}/imagem", data={"destino": "hotel:0"},
                                        files={"arquivo": ("x.jpg", b"nada", "image/jpeg")}).json()["erro"]
    assert site.get(f"/propostas/{p.id}/imagem/{foto}.jpg").headers["content-type"] == "image/jpeg"

    # PDF e Word para a equipe
    assert site.get(f"/propostas/{p.id}.pdf").content.startswith(b"%PDF")
    assert site.get(f"/propostas/{p.id}.docx").headers["content-type"].endswith("wordprocessingml.document")
    assert "Hong Kong" in site.get(f"/propostas/{p.id}/previa").text

    # a página do cliente: sem login, com cabeçalhos rígidos, conta as visitas (as da equipe não)
    site.get(f"/proposta/{p.token}")
    db.expire_all()
    assert p.visualizacoes == 0
    fora = TestClient(app)
    pagina = fora.get(f"/proposta/{p.token}")
    assert pagina.status_code == 200 and "Mercure Guangzhou Financial City" in pagina.text
    assert "script-src" not in pagina.headers["content-security-policy"] and "<script" not in pagina.text
    assert pagina.headers["x-frame-options"] == "DENY" and "noindex" in pagina.headers["x-robots-tag"]
    assert "5562999991111" not in pagina.text  # o telefone do cliente não aparece
    db.expire_all()
    assert p.visualizacoes == 1 and p.vista_em is not None
    assert fora.get(f"/proposta/{p.token}/imagem/{foto}.jpg").status_code == 200
    assert fora.get(f"/proposta/{p.token}.pdf").content.startswith(b"%PDF")
    assert fora.get("/proposta/link-errado-que-nao-existe-123").status_code == 404
    assert fora.get(f"/propostas/{p.id}").status_code in (302, 303, 401, 403) or "login" in fora.get(f"/propostas/{p.id}").url.path

    # imagem tirada da proposta não abre pelo link do cliente
    c = sv.conteudo(p)
    site.post(f"/propostas/{p.id}", json={"conteudo": c, "acao": "tirar_foto:0:0"})
    assert fora.get(f"/proposta/{p.token}/imagem/{foto}.jpg").status_code == 404

    # trocar o link desativa o antigo; excluir apaga tudo
    antigo = p.token
    site.post(f"/propostas/{p.id}/novo-link")
    assert fora.get(f"/proposta/{antigo}").status_code == 404
    site.post(f"/propostas/{p.id}/excluir")
    db.expire_all()
    assert db.query(PropostaViagem).count() == 0 and db.query(ImagemProposta).count() == 0


def test_limpeza_das_imagens_sem_uso(db):
    from datetime import datetime, timedelta

    p = sv.criar(db, _conteudo(), "Ana")
    usada = sv.guardar_imagem(db, p, _jpeg(), "hotel")
    solta = sv.guardar_imagem(db, p, _jpeg(), "hotel")
    c = sv.conteudo(p)
    c["hoteis"]["itens"][0]["fotos"] = [usada.id]
    sv.gravar(p, c)
    usada.criado_em = solta.criado_em = datetime.now() - timedelta(days=5)
    db.commit()
    assert sv.limpar_imagens(db) == 1
    db.commit()
    assert db.get(ImagemProposta, usada.id) and db.get(ImagemProposta, solta.id) is None
