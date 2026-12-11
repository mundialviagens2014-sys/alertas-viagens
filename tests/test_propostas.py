"""Propostas de viagem: conteúdo e contas, hotéis sugeridos (SerpApi simulada), print do voo e textos pela IA (Gemini
simulado), PDF, Word, as telas e a página do cliente."""
import io
import json
import zipfile
from datetime import date

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from PIL import Image

from app.config import settings
from app.main import app
from app.models import Cliente, ImagemProposta, PropostaViagem
from app.propostas import dados as d
from app.propostas import cartoes, pdf, word
from app.rotas.propostas import _mexer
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
    arquivo = zipfile.ZipFile(io.BytesIO(arquivo_word))
    documento = arquivo.read("word/document.xml").decode()
    assert "Hong Kong e Guangzhou" in documento and "Ida: Goiânia para Hong Kong, 12/04 (segunda-feira)" in documento
    # logo + o cartão de cada voo + o do hotel (o print do voo só entra se a equipe marcar)
    assert len([n for n in arquivo.namelist() if n.startswith("word/media/")]) == 4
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
    assert r.json()["ok"]
    db.expire_all()
    foto = sv.conteudo(p)["hoteis"]["itens"][0]["fotos"][-1]
    # sem a IA, a área do topo (que descobre se é voo ou hotel) avisa que falta a chave
    assert "GEMINI_API_KEY" in site.post(f"/propostas/{p.id}/imagem", data={"destino": "auto", "ler": "1"},
                                         files={"arquivo": ("x.png", _jpeg(formato="PNG"), "image/png")}).json()["erro"]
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


# ---------------------------------------------------------------- prints lidos e cartões


def test_paradas_e_conexoes_para_o_cartao():
    t = d._trecho({"conexoes": "com conexão de 1h em São Paulo e conexão de 2h em Bruxelas"})
    assert (d.paradas(t), d.rotulo_paradas(t), d.detalhe_conexoes(t)) == (
        2, "2 conexões", "Conexão de 1h em São Paulo e conexão de 2h em Bruxelas")
    direto = d._trecho({"conexoes": "voo direto"})
    assert (d.rotulo_paradas(direto), d.detalhe_conexoes(direto)) == ("Voo direto", "")
    assert d.rotulo_paradas(d._trecho({"paradas": "1"})) == "1 conexão"


def test_cartoes_de_voo_e_hotel():
    from app.propostas import cartoes

    c = _conteudo()
    ida, volta = c["voos"]["grupos"][0]["trechos"]
    png = Image.open(io.BytesIO(cartoes.cartao_voo(ida)))
    assert png.format == "PNG" and png.size == (1620, 615)  # com a faixa das conexões
    sem_rodape = d._trecho({"tipo": "Ida", "origem": "A", "destino": "B", "saida": "10:00", "chegada": "12:00",
                            "conexoes": "voo direto"})
    assert Image.open(io.BytesIO(cartoes.cartao_voo(sem_rodape))).size == (1620, 495)
    hotel = cartoes.cartao_hotel(c["hoteis"]["itens"][0], [_jpeg(), _jpeg((200, 50, 50)), _jpeg((50, 200, 50))])
    img = Image.open(io.BytesIO(hotel))
    assert img.format == "JPEG" and img.width == 1620 and img.height > 1000
    assert Image.open(io.BytesIO(cartoes.cartao_hotel(c["hoteis"]["itens"][0], []))).height < img.height


def _print_de_hotel() -> bytes:
    """Um "print de página": fundo branco, duas fotos (azul e vermelha) e uma faixa de texto (cinza)."""
    img = Image.new("RGB", (1000, 800), (255, 255, 255))
    img.paste((30, 90, 200), (0, 0, 600, 400))
    img.paste((200, 40, 40), (610, 0, 1000, 400))
    img.paste((120, 120, 120), (0, 450, 900, 480))
    saida = io.BytesIO()
    img.save(saida, "PNG")
    return saida.getvalue()


def test_recortar_as_fotos_do_print():
    caixas = [[0, 0, 500, 600], [0, 610, 500, 1000], [0, 0, 1000, 1000], [560, 0, 600, 900], [0, 5, 495, 590]]
    fotos = sv.recortar_fotos(_print_de_hotel(), caixas)
    assert len(fotos) == 2  # o print inteiro, a faixa fina de texto e a caixa repetida ficam de fora
    azul, vermelha = (Image.open(io.BytesIO(f)) for f in fotos)
    assert azul.getpixel((azul.width // 2, azul.height // 2))[2] > 150 and vermelha.getpixel((10, 10))[0] > 150
    assert len(sv.recortar_fotos(_jpeg(), [], inteira=True)) == 1  # foto solta: ela inteira


def test_prints_de_hotel_e_de_voo_pela_area_do_topo(db, site, monkeypatch):
    monkeypatch.setattr(settings, "gemini_api_key", "teste")
    respostas = []

    def gemini(pedido):
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(respostas.pop(0))}]}}]})

    original = httpx.Client.__init__

    def cliente_simulado(self, *args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(gemini)
        original(self, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "__init__", cliente_simulado)
    p = sv.criar(db, d.novo("Proposta de viagem: Guangzhou", "Maria", 4), "Ana")
    db.commit()
    respostas.append({"tipo": "hotel", "hotel": {"nome": "Mercure Guangzhou Financial City", "cidade": "Guangzhou",
                                                 "estrelas": 4, "nota": 8.6, "nota_escala": 10,
                                                 "destaques": ["Ao lado da Linha 5 do metrô"], "reembolsavel": "nao_informado"},
                      "fotos": [{"box_2d": [0, 0, 500, 600]}, {"box_2d": [0, 610, 500, 1000]}]})
    r = site.post(f"/propostas/{p.id}/imagem", data={"destino": "auto", "ler": "1"},
                  files={"arquivo": ("hotel.png", _print_de_hotel(), "image/png")})
    assert r.json()["resumo"] == "Mercure Guangzhou Financial City (novo): 2 fotos e os dados do hotel."
    # a foto do quarto (só foto) vai para o mesmo hotel
    respostas.append({"tipo": "foto", "fotos": [{"box_2d": [0, 0, 1000, 1000]}]})
    r = site.post(f"/propostas/{p.id}/imagem", data={"destino": "auto", "ler": "1"},
                  files={"arquivo": ("quarto.jpg", _jpeg(), "image/jpeg")})
    assert r.json()["resumo"] == "Mercure Guangzhou Financial City: 1 foto."
    # o print do voo vira os trechos
    respostas.append({"tipo": "voo", "trechos": [
        {"tipo": "Ida", "origem": "Goiânia", "origem_codigo": "GYN", "destino": "Hong Kong", "destino_codigo": "HKG",
         "data": "2027-04-12", "saida": "14:50", "chegada": "06:35", "chegada_data": "2027-04-14", "duracao": "28 h 45 min",
         "paradas": 2, "conexoes": "com 2 conexões"}]})
    r = site.post(f"/propostas/{p.id}/imagem", data={"destino": "auto", "ler": "1"},
                  files={"arquivo": ("voo.png", _jpeg(formato="PNG"), "image/png")})
    assert r.json()["resumo"] == "1 voo lido: GYN → HKG. Confira os horários."
    db.expire_all()
    c = sv.conteudo(p)
    h = c["hoteis"]["itens"][0]
    assert (len(c["hoteis"]["itens"]), h["estrelas"], h["nota"], len(h["fotos"]), h["destaques"]) == (
        1, 4, 8.6, 3, ["Ao lado da Linha 5 do metrô"])
    g = c["voos"]["grupos"][0]
    assert g["trechos"][0]["paradas"] == 2 and g["trechos"][0]["duracao"] == "28h45" and len(g["prints"]) == 1
    # o print do voo não aparece na proposta (só o cartão), a não ser que a equipe marque
    pagina = TestClient(app).get(f"/proposta/{p.token}").text
    assert 'class="pp-voo"' in pagina and "<b>06:35<sup>+2</sup></b>" in pagina and "segunda-feira, 12 de abril de 2027" in pagina
    assert f"/imagem/{g['prints'][0]}.jpg" not in pagina
    assert site.get(f"/propostas/{p.id}/voo/0/0.png").headers["content-type"] == "image/png"
    assert site.get(f"/propostas/{p.id}/hotel/0.jpg").headers["content-type"] == "image/jpeg"
    nomes = zipfile.ZipFile(io.BytesIO(site.get(f"/propostas/{p.id}/imagens.zip").content)).namelist()
    assert nomes == ["01-voo-GYN-HKG.png", "02-hotel-Mercure-Guangzhou-Financial-City.jpg"]
    editor = site.get(f"/propostas/{p.id}").text
    assert "Prints dos voos e dos hotéis" in editor and f"/propostas/{p.id}/voo/0/0.png?v=" in editor
    # print de hotel colado no voo é recusado com explicação
    respostas.append({"tipo": "hotel", "hotel": {"nome": "Outro"}, "fotos": []})
    r = site.post(f"/propostas/{p.id}/imagem", data={"destino": "print:0", "ler": "1"},
                  files={"arquivo": ("x.png", _print_de_hotel(), "image/png")})
    assert "é de hotel" in r.json()["erro"]


def test_quadros_servicos_adicionais_e_prints_nas_observacoes(db, site):
    """10/12: prints nas observações, serviços adicionais nos valores e os textos dos quadros do topo editáveis."""
    r = site.post("/propostas/nova", data={"destinos": "Belém", "pessoas": "2"}, follow_redirects=False)
    p = db.query(PropostaViagem).one()
    c = _conteudo()
    c["valores"]["tabelas"][0]["linhas"] = [{"descricao": "Voo ida e volta", "por_pessoa": "1.000,00"}]
    site.post(f"/propostas/{p.id}", json={"conteudo": c})
    db.expire_all()
    antes = d.contas(sv.conteudo(p)["valores"]["tabelas"][0])

    # serviço adicional: entra no fim da tabela, com o título, e soma no total
    site.post(f"/propostas/{p.id}", json={"conteudo": sv.conteudo(p), "acao": "servico:0"})
    db.expire_all()
    c = sv.conteudo(p)
    assert c["valores"]["tabelas"][0]["linhas"][-1]["adicional"] is True
    c["valores"]["tabelas"][0]["linhas"][-1].update(descricao="Seguro viagem", por_pessoa="150,00")
    site.post(f"/propostas/{p.id}", json={"conteudo": c})
    db.expire_all()
    c = sv.conteudo(p)
    depois = d.contas(c["valores"]["tabelas"][0])
    assert depois["por_pessoa"] == round((antes["por_pessoa"] or 0) + 150, 2)
    linhas = d.vista(c)["valores"][0]["linhas"]
    assert [l["descricao"] for l in linhas][-2:] == ["Serviços adicionais", "Seguro viagem"] and linhas[-2]["titulo"]

    # reorganizar: a linha sobe e desce dentro do bloco dela (itens ou serviços adicionais)
    c["valores"]["tabelas"][0]["linhas"].insert(1, {"descricao": "Hotel", "por_pessoa": "500"})
    site.post(f"/propostas/{p.id}", json={"conteudo": c, "acao": "subir_linha:0:1"})
    db.expire_all()
    assert [l["descricao"] for l in sv.conteudo(p)["valores"]["tabelas"][0]["linhas"]] == ["Hotel", "Voo ida e volta", "Seguro viagem"]
    site.post(f"/propostas/{p.id}", json={"conteudo": sv.conteudo(p), "acao": "descer_linha:0:1"})  # não entra nos adicionais
    db.expire_all()
    c = sv.conteudo(p)
    assert [l["descricao"] for l in c["valores"]["tabelas"][0]["linhas"]] == ["Hotel", "Voo ida e volta", "Seguro viagem"]
    assert 'data-alca="mover_linha"' in site.get(f"/propostas/{p.id}").text  # a ordem muda arrastando

    # arrastar: a linha vai de uma posição para outra, mas nunca para o bloco dos serviços adicionais
    c["valores"]["tabelas"][0]["linhas"].insert(0, {"descricao": "Transfer", "por_pessoa": "80"})
    site.post(f"/propostas/{p.id}", json={"conteudo": c, "acao": "mover_linha:0:0:2"})
    db.expire_all()
    assert [l["descricao"] for l in sv.conteudo(p)["valores"]["tabelas"][0]["linhas"]] == [
        "Hotel", "Voo ida e volta", "Transfer", "Seguro viagem"]
    site.post(f"/propostas/{p.id}", json={"conteudo": sv.conteudo(p), "acao": "mover_linha:0:0:3"})
    db.expire_all()
    c = sv.conteudo(p)
    assert [l["descricao"] for l in c["valores"]["tabelas"][0]["linhas"]][-1] == "Seguro viagem"
    del c["valores"]["tabelas"][0]["linhas"][2]

    # quadros do topo: texto e nome por cima do automático; vazio volta ao automático
    automatico = {q["chave"]: q["valor"] for q in d.resumo(c)}
    c["resumo"] = {"viagem": {"rotulo": "Quando", "valor": "Semana Santa de 2027"}, "hospedagem": {"valor": ""}}
    site.post(f"/propostas/{p.id}", json={"conteudo": c})
    db.expire_all()
    c = sv.conteudo(p)
    quadros = {q["chave"]: q for q in d.resumo(c)}
    assert (quadros["viagem"]["rotulo"], quadros["viagem"]["valor"]) == ("Quando", "Semana Santa de 2027")
    assert quadros["hospedagem"]["valor"] == automatico["hospedagem"] and quadros["por_pessoa"]["rotulo"] == "Por pessoa"

    # quadro removível: desmarcado, sai da página (e volta ao marcar)
    c["resumo"]["por_pessoa"] = {"mostrar": False}
    site.post(f"/propostas/{p.id}", json={"conteudo": c})
    db.expire_all()
    c = sv.conteudo(p)
    assert [q["chave"] for q in d.resumo(c) if q["valor"]] == ["viagem", "hospedagem"] or "por_pessoa" not in [q["chave"] for q in d.resumo(c) if q["valor"]]
    assert "<span>Por pessoa</span>" not in site.get(f"/proposta/{p.token}").text
    assert 'data-c="resumo.por_pessoa.mostrar" ' in site.get(f"/propostas/{p.id}").text
    c["resumo"]["por_pessoa"] = {"mostrar": True}
    site.post(f"/propostas/{p.id}", json={"conteudo": c})
    db.expire_all()
    c = sv.conteudo(p)

    # print nas observações: fica na proposta, na página do cliente, no PDF e no Word
    r = site.post(f"/propostas/{p.id}/imagem", data={"destino": "observacoes"},
                  files={"arquivo": ("regras.png", _jpeg(formato="PNG"), "image/png")})
    assert r.json()["ok"]
    db.expire_all()
    c = sv.conteudo(p)
    assert len(c["observacoes_prints"]) == 1 and c["observacoes_prints"][0] in d.imagens_usadas(c)
    pagina = site.get(f"/proposta/{p.token}").text
    assert "Semana Santa de 2027" in pagina and "<span>Quando</span>" in pagina and "Serviços adicionais" in pagina
    assert f'{c["observacoes_prints"][0]}.jpg" alt="Imagem das observações"' in pagina
    editor = site.get(f"/propostas/{p.id}").text
    assert "+ Serviço adicional" in editor and "tirar_print_obs:0" in editor and 'data-c="resumo.viagem.valor"' in editor
    imagens = {i.id: i for i in db.query(ImagemProposta).filter_by(proposta_id=p.id)}
    assert pdf.gerar(c, imagens)[:4] == b"%PDF" and word.gerar(c, imagens)[:2] == b"PK"
    site.post(f"/propostas/{p.id}", json={"conteudo": c, "acao": "tirar_print_obs:0"})
    db.expire_all()
    assert sv.conteudo(p)["observacoes_prints"] == []


def test_arrastar_hoteis_e_fotos(db, site):
    site.post("/propostas/nova", data={"destinos": "Belém", "pessoas": "2"}, follow_redirects=False)
    p = db.query(PropostaViagem).one()
    c = _conteudo()
    c["hoteis"]["itens"] = [{"nome": n, "cidade": "Belém", "fotos": []} for n in ("A", "B", "C")]
    site.post(f"/propostas/{p.id}", json={"conteudo": c, "acao": "mover_hotel:0:2"})
    db.expire_all()
    c = sv.conteudo(p)
    assert [h["nome"] for h in c["hoteis"]["itens"]] == ["B", "C", "A"]
    site.post(f"/propostas/{p.id}", json={"conteudo": c, "acao": "mover_hotel:2:0"})
    db.expire_all()
    c = sv.conteudo(p)
    assert [h["nome"] for h in c["hoteis"]["itens"]] == ["A", "B", "C"]
    pagina = site.get(f"/propostas/{p.id}").text
    assert 'data-alca="mover_hotel"' in pagina and "subir_hotel" not in pagina

    c["hoteis"]["itens"][0]["fotos"] = [11, 12, 13]
    assert _mexer(c, "mover_foto:0:2:0")["hoteis"]["itens"][0]["fotos"] == [13, 11, 12]
    with pytest.raises(HTTPException):  # posição que não existe: recusa, nada muda
        _mexer(c, "mover_hotel:0:9")


def test_fotos_do_hotel_inteiras_no_cartao():
    from PIL import Image
    alta = Image.new("RGB", (300, 900), (200, 30, 30))
    quadro = cartoes._encaixar(alta, (600, 300))
    assert quadro.size == (600, 300)
    # a foto inteira fica no meio (100 x 300), sem corte; os lados são o fundo desfocado e mais escuro
    meio, lado = quadro.getpixel((300, 150)), quadro.getpixel((20, 150))
    assert meio == (200, 30, 30) and lado != meio and sum(lado) < sum(meio)
    assert quadro.getpixel((300, 2))[0] > 190 and quadro.getpixel((300, 297))[0] > 190  # topo e pé da foto aparecem


def test_imagem_numa_linha_de_valores(db, site):
    """Ex.: a cobertura do seguro, na linha "Seguro viagem": aparece embaixo da tabela, com o nome da linha."""
    site.post("/propostas/nova", data={"destinos": "Guangzhou", "pessoas": "2"}, follow_redirects=False)
    p = db.query(PropostaViagem).one()
    c = _conteudo()
    c["valores"]["tabelas"][0]["linhas"].append({"descricao": "Seguro viagem", "por_pessoa": "150", "adicional": True})
    site.post(f"/propostas/{p.id}", json={"conteudo": c})
    db.expire_all()
    li = len(sv.conteudo(p)["valores"]["tabelas"][0]["linhas"]) - 1
    r = site.post(f"/propostas/{p.id}/imagem", data={"destino": f"linha:0:{li}"},
                  files={"arquivo": ("seguro.png", _jpeg((240, 240, 240), (900, 1200), "PNG"), "image/png")})
    assert r.json()["ok"] and "Seguro viagem" in r.json()["resumo"]
    db.expire_all()
    c = sv.conteudo(p)
    img = c["valores"]["tabelas"][0]["linhas"][li]["imagens"][0]
    assert img in d.imagens_usadas(c)
    editor = site.get(f"/propostas/{p.id}").text
    assert f"tirar_imagem_linha:0:{li}:0" in editor and 'data-destino="linha:0:' in editor

    # na página do cliente, no PDF e no Word
    anexos = d.vista(c)["valores"][0]["anexos"]
    assert anexos == [{"descricao": "Seguro viagem", "imagens": [img]}]
    with TestClient(app) as fora:
        pagina = fora.get(f"/proposta/{p.token}").text
        assert f"/imagem/{img}.jpg" in pagina and 'alt="Seguro viagem, imagem 1"' in pagina
    imagens = sv.imagens(db, p)
    assert pdf.gerar(c, imagens, "Mundial Viagens", "").startswith(b"%PDF")
    documento = word.gerar(c, imagens, "Mundial Viagens", "")
    arquivo = zipfile.ZipFile(io.BytesIO(documento))
    sem = word.gerar(d.normalizar({**c, "valores": {"tabelas": [{**c["valores"]["tabelas"][0],
        "linhas": [{**l, "imagens": []} for l in c["valores"]["tabelas"][0]["linhas"]]}]}}), imagens, "Mundial Viagens", "")
    assert len([n for n in arquivo.namelist() if n.startswith("word/media/")]) == \
        len([n for n in zipfile.ZipFile(io.BytesIO(sem)).namelist() if n.startswith("word/media/")]) + 1

    # destino errado, linha que não existe, e tirar a imagem
    assert site.post(f"/propostas/{p.id}/imagem", data={"destino": "linha:0"},
                     files={"arquivo": ("x.png", _jpeg(formato="PNG"), "image/png")}).status_code == 400
    assert site.post(f"/propostas/{p.id}/imagem", data={"destino": "linha:0:99"},
                     files={"arquivo": ("x.png", _jpeg(formato="PNG"), "image/png")}).status_code == 404
    site.post(f"/propostas/{p.id}", json={"conteudo": c, "acao": f"tirar_imagem_linha:0:{li}:0"})
    db.expire_all()
    assert sv.conteudo(p)["valores"]["tabelas"][0]["linhas"][li]["imagens"] == []


def test_tabela_nas_observacoes_e_imagem_inteira_no_item(db, site, monkeypatch):
    """10/12: observações sem o limite de 1.500, com tabela (colunas por |, ou lida de um print); no hotel/item, o
    print sem foto para recortar (uma tabela) fica como imagem inteira."""
    monkeypatch.setattr(settings, "gemini_api_key", "teste")
    monkeypatch.setattr(settings, "anthropic_api_key", "")
    respostas = []
    original = httpx.Client.__init__

    def cliente_simulado(self, *args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(lambda pedido: httpx.Response(200, json={
            "candidates": [{"content": {"parts": [{"text": json.dumps(respostas.pop(0))}]}}]}))
        original(self, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "__init__", cliente_simulado)

    # blocos: parágrafo, tabela (colado do Excel vem com tabulação) e parágrafo
    texto = d._texto_longo("Coberturas do seguro:\nDespesas médicas\tEUR 150.000\nBagagem | EUR 1.200\n|---|---|\nValores por pessoa.", 30000)
    b = d.blocos(texto)
    assert [x["tipo"] for x in b] == ["p", "tabela", "p"]
    assert b[1]["linhas"] == [["Despesas médicas", "EUR 150.000"], ["Bagagem", "EUR 1.200"]]
    assert [x["tipo"] for x in d.blocos("Ida | volta no mesmo dia")] == ["p"]  # uma linha só com | não é tabela

    c = d.novo("Proposta de viagem: China", "Gessika", 2)
    c["observacoes"] = texto + "\n" + "x" * 5000   # passava de 1.500 e era cortado
    c["hoteis"]["itens"] = [{"nome": "Seguro Viagem", "cidade": "China"}]
    p = sv.criar(db, c, "Ana")
    db.commit()
    c = sv.conteudo(p)
    assert len(c["observacoes"]) > 5000
    pagina = site.get(f"/proposta/{p.token}").text
    assert "<td>Despesas médicas</td><td>EUR 150.000</td>" in pagina and "pp-tabela-obs" in pagina
    imagens = {}
    assert pdf.gerar(c, imagens)[:4] == b"%PDF" and word.gerar(c, imagens)[:2] == b"PK"

    # print de tabela lido para as observações
    respostas.append({"linhas": [{"colunas": ["TRASLADO DE CORPO", "EUROPA EUR 30.000/ RESTO DO MUNDO USD 30.000"]},
                                 {"colunas": ["VALIDADE TERRITORIAL:", "INTERNACIONAL"]}]})
    r = site.post(f"/propostas/{p.id}/imagem", data={"destino": "observacoes_tabela"},
                  files={"arquivo": ("tabela.png", _jpeg(formato="PNG"), "image/png")})
    assert r.json()["resumo"].startswith("Tabela lida: 2 linhas")
    db.expire_all()
    assert sv.conteudo(p)["observacoes"].endswith("TRASLADO DE CORPO | EUROPA EUR 30.000/ RESTO DO MUNDO USD 30.000\nVALIDADE TERRITORIAL: | INTERNACIONAL")

    # print colado no item (lido pela IA, sem foto para recortar): fica a imagem inteira
    respostas.append({"tipo": "outro", "fotos": []})
    r = site.post(f"/propostas/{p.id}/imagem", data={"destino": "hotel:0", "ler": "1"},
                  files={"arquivo": ("tabela.png", _jpeg(formato="PNG"), "image/png")})
    assert r.json()["ok"]
    db.expire_all()
    assert len(sv.conteudo(p)["hoteis"]["itens"][0]["fotos"]) == 1
    # e a área "Imagem inteira, sem ler" guarda sem gastar a IA
    r = site.post(f"/propostas/{p.id}/imagem", data={"destino": "hotel:0"},
                  files={"arquivo": ("tabela2.png", _jpeg(cor=(200, 40, 40), formato="PNG"), "image/png")})
    db.expire_all()
    assert r.json()["ok"] and len(sv.conteudo(p)["hoteis"]["itens"][0]["fotos"]) == 2 and respostas == []
    editor = site.get(f"/propostas/{p.id}").text
    assert "Imagem inteira, sem ler" in editor and "observacoes_tabela" in editor


def test_seguro_e_outros_servicos_em_secao_propria(db, site, monkeypatch):
    """10/12: "estou tendo que colocar o print do seguro na parte dos hotéis e não queria a tabela nas observações"."""
    monkeypatch.setattr(settings, "gemini_api_key", "")
    monkeypatch.setattr(settings, "anthropic_api_key", "")
    p = sv.criar(db, d.novo("Proposta de viagem: China", "Gessika", 2), "Ana")
    db.commit()
    site.post(f"/propostas/{p.id}", json={"conteudo": sv.conteudo(p), "acao": "extra"})
    db.expire_all()
    c = sv.conteudo(p)
    assert c["extras"] == [{"titulo": "Seguro viagem", "texto": "", "imagens": []}]
    c["extras"][0]["texto"] = "Coberturas:\nDespesas médicas\tEUR 150.000\nTraslado de corpo | EUR 30.000"
    site.post(f"/propostas/{p.id}", json={"conteudo": c})
    r = site.post(f"/propostas/{p.id}/imagem", data={"destino": "extra:0"},
                  files={"arquivo": ("coberturas.png", _jpeg(formato="PNG"), "image/png")})
    assert r.json()["resumo"] == "Imagem em Seguro viagem"
    db.expire_all()
    c = sv.conteudo(p)
    imagem = c["extras"][0]["imagens"][0]
    assert imagem in d.imagens_usadas(c) and c["hoteis"]["itens"] == [] and "Despesas" not in c["observacoes"]
    pagina = site.get(f"/proposta/{p.token}").text
    assert "<h2>Seguro viagem</h2>" in pagina and "<td>Despesas médicas</td><td>EUR 150.000</td>" in pagina
    assert f'{imagem}.jpg" alt="Seguro viagem"' in pagina and "<h2>Hospedagem</h2>" not in pagina
    imagens = {i.id: i for i in db.query(ImagemProposta).filter_by(proposta_id=p.id)}
    assert pdf.gerar(c, imagens)[:4] == b"%PDF" and word.gerar(c, imagens)[:2] == b"PK"
    editor = site.get(f"/propostas/{p.id}").text
    assert 'data-c="extras.0.texto"' in editor and "tirar_imagem_extra:0:0" in editor
    site.post(f"/propostas/{p.id}", json={"conteudo": c, "acao": "tirar_extra:0"})
    db.expire_all()
    assert sv.conteudo(p)["extras"] == []

def test_textos_sem_limite_de_tamanho(db):
    """Nada é cortado: títulos, textos, nomes, descrições, linhas de valores e quadros do topo."""
    longo = "Texto comprido " * 400  # 6 mil caracteres
    c = _conteudo()
    c.update(titulo="T" * 500, apresentacao=longo, observacoes=longo, cliente="C" * 300)
    c["voos"]["texto"] = longo
    c["voos"]["grupos"][0]["titulo"] = "G" * 400
    c["hoteis"]["itens"][0].update(nome="H" * 400, descricao=longo, destaques=["D" * 500])
    c["valores"]["tabelas"][0]["linhas"][0]["descricao"] = "L" * 600
    c["valores"]["tabelas"][0]["texto"] = longo
    c["resumo"] = {"viagem": {"rotulo": "R" * 100, "valor": "V" * 300}}
    n = d.normalizar(c)
    assert n["titulo"] == "T" * 500 and n["cliente"] == "C" * 300 and n["apresentacao"] == longo.strip()
    assert n["observacoes"] == longo.strip() and n["voos"]["texto"] == longo.strip()
    assert n["voos"]["grupos"][0]["titulo"] == "G" * 400
    assert n["hoteis"]["itens"][0]["nome"] == "H" * 400 and n["hoteis"]["itens"][0]["destaques"] == ["D" * 500]
    assert n["hoteis"]["itens"][0]["descricao"] == longo.strip()
    assert n["valores"]["tabelas"][0]["linhas"][0]["descricao"] == "L" * 600
    assert (n["resumo"]["viagem"]["rotulo"], n["resumo"]["viagem"]["valor"]) == ("R" * 100, "V" * 300)
    # guarda (o título da lista fica com 160, o da proposta inteiro) e gera o PDF e o Word
    p = sv.criar(db, n, "Ana")
    assert len(p.titulo) <= 160 and sv.conteudo(p)["titulo"] == "T" * 500
    imagens = sv.imagens(db, p)
    assert pdf.gerar(sv.conteudo(p), imagens, "Mundial Viagens", "").startswith(b"%PDF")
    assert "L" * 600 in zipfile.ZipFile(io.BytesIO(word.gerar(sv.conteudo(p), imagens, "Mundial Viagens", ""))).read(
        "word/document.xml").decode()


def test_total_aparece_quando_as_linhas_tem_as_suas_pessoas(site, db):
    """A tabela pode estar com 1 pessoa e as linhas dos hotéis com 2: o total que o editor mostra aparece também
    na página do cliente, no PDF e no Word (antes só aparecia com a tabela para mais de uma pessoa)."""
    linhas = [("Voo de ida e volta Goiânia Hong Kong", "11.560", "1"),
              ("Voo de ida São Paulo - Hong Kong | volta Hong Kong - Goiânia", "11.560", "1"),
              ("Mercure Guangzhou Financial City, 14/04 a 19/04 (apartamento duplo)", "2.915", "2"),
              ("Pullman Shenzhen Norte, 19/04 a 24/04 (apartamento duplo)", "2.615", "2"),
              ("Mercure Guangzhou Financial City, 24/04 a 27/04 (apartamento duplo)", "1.430", "2"),
              ("Novotel Century Hong Kong, 27/04 a 29/04 (apartamento duplo)", "1.420", "2"),
              ("Seguro Viagem, 12/04 a 30/04", "645", "2")]
    tabela = {"pessoas": 1, "texto": "Valores em reais (R$).", "rotulo_total": "Valor por pessoa (aéreo + hotel + seguro viagem)",
              "linhas": [{"descricao": a, "por_pessoa": b, "pessoas": c} for a, b, c in linhas]}
    c = d.normalizar({"titulo": "Proposta de viagem: Hong Kong", "pessoas": 1, "valores": {"tabelas": [tabela]}})
    t = d.vista(c)["valores"][0]
    assert (t["por_pessoa"], t["total"], t["coluna_total"], t["mostra_total"]) == ("R$ 32.145", "R$ 41.170", "Total", True)
    assert [l["total"] for l in t["linhas"]][:3] == ["R$ 11.560", "R$ 11.560", "R$ 5.830 (para 2 pessoas)"]

    # PDF: a tabela ganha a coluna do total e a faixa escura traz "Total: R$ 41.170"
    pdf._fontes()
    grade, _, faixa = pdf._tabela_valores(t, pdf._estilos())
    assert grade._ncols == 3 and grade._cellvalues[0][2].getPlainText() == "TOTAL"
    assert [[celula.getPlainText() for celula in linha] for linha in faixa._cellvalues] == [
        ["Valor por pessoa (aéreo + hotel + seguro viagem)", "R$ 32.145"], ["Total", "R$ 41.170"]]
    assert pdf.gerar(c, {}, "Mundial Viagens", "").startswith(b"%PDF")
    # Word
    documento = zipfile.ZipFile(io.BytesIO(word.gerar(c, {}, "Mundial Viagens", ""))).read("word/document.xml").decode()
    assert "Total: R$ 41.170" in documento and "R$ 5.830 (para 2 pessoas)" in documento
    # página do cliente
    p = sv.criar(db, c, "Administrador")
    db.commit()
    pagina = site.get(f"/proposta/{p.token}").text
    assert "<th>Total</th>" in pagina
    assert '<div class="pp-total-geral"><span>Total</span><b>R$ 41.170</b></div>' in pagina

    # todas as linhas para 1 pessoa: o total é a própria soma por pessoa e continua sem aparecer
    for linha in tabela["linhas"]:
        linha["pessoas"] = "1"
    t = d.vista(d.normalizar({"valores": {"tabelas": [tabela]}}))["valores"][0]
    assert (t["mostra_total"], t["total"], t["por_pessoa"]) == (False, "", "R$ 32.145")
    grade, _, faixa = pdf._tabela_valores(t, pdf._estilos())
    assert grade._ncols == 2 and len(faixa._cellvalues) == 1
    # tabela para 4 pessoas com uma linha para 3: continua "Total para 4 pessoas"
    t = d.vista(_conteudo())["valores"][0]
    assert (t["mostra_total"], t["coluna_total"], t["total"]) == (True, "Total para 4 pessoas", "R$ 45.850")
