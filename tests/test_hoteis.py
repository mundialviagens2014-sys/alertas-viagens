"""Hotéis: pesquisa pela SerpApi (Google Hotels), cache, cota compartilhada, gostos do cliente e a tela."""
from datetime import date, datetime

import httpx
from fastapi.testclient import TestClient

from app import hoteis
from app.collectors import google_flights
from app.config import settings
from app.main import app
from app.models import Cliente, Interesse
from app.servicos import normalizar_telefone


def _hotel(nome, preco, nota, estrelas=None, comodidades=(), deal=None, tipo="hotel", reviews=500):
    return {"type": tipo, "name": nome, "description": f"{nome} na praia", "link": "https://exemplo.com",
            "gps_coordinates": {"latitude": -8.5, "longitude": -35.0},
            "rate_per_night": {"lowest": f"R$ {preco}", "extracted_lowest": preco},
            "total_rate": {"extracted_lowest": preco * 3}, "overall_rating": nota, "reviews": reviews,
            "extracted_hotel_class": estrelas, "amenities": list(comodidades), "deal": deal,
            "images": [{"thumbnail": "https://img.exemplo/1.jpg"}]}


RESPOSTA = {"properties": [
    _hotel("Pousada Simples", 250, 4.1, 2, ["Wi-Fi grátis"]),
    _hotel("Resort Mar Azul", 900, 4.7, 5, ["Piscina ao ar livre", "Café da manhã grátis", "Spa"], deal="22% abaixo"),
    _hotel("Hotel Centro", 420, 4.4, 4, ["Piscina", "Café da manhã incluído", "Wi-Fi grátis"]),
], "search_metadata": {"google_hotels_url": "https://www.google.com/travel/hotels"}}


def _falso(monkeypatch, pedidos):
    def resposta(request: httpx.Request):
        pedidos.append(dict(request.url.params))
        return httpx.Response(200, json=RESPOSTA)
    monkeypatch.setattr(hoteis, "_novo_cliente", lambda: httpx.Client(transport=httpx.MockTransport(resposta)))


def test_parametros_da_busca():
    p = hoteis.parametros("Gramado", date(2027, 1, 10), date(2027, 1, 13), 2, 1,
                          {"estrelas_min": 4, "nota_min": 4.5, "preco_max": 799.5, "so_promocoes": True})
    assert p["engine"] == "google_hotels" and p["q"] == "Gramado" and p["currency"] == "BRL"
    assert p["check_in_date"] == "2027-01-10" and p["check_out_date"] == "2027-01-13"
    assert p["children"] == "1" and p["children_ages"] == "8"
    assert p["hotel_class"] == "4,5" and p["rating"] == "9" and p["max_price"] == "800"
    assert p["special_offers"] == "true" and "api_key" not in p


def test_pesquisa_guarda_e_conta_na_cota_da_serpapi(db, monkeypatch):
    monkeypatch.setattr(settings, "serpapi_key", "teste")
    pedidos = []
    _falso(monkeypatch, pedidos)
    params = hoteis.parametros("Porto de Galinhas", date(2027, 1, 10), date(2027, 1, 13), 2, 0, {})
    agora = datetime(2026, 12, 9, 10, 0)
    r = hoteis.pesquisar(db, params, agora=agora)
    assert len(pedidos) == 1 and pedidos[0]["api_key"] == "teste" and not r["do_cache"]
    assert [h["nome"] for h in r["hoteis"]] == ["Pousada Simples", "Resort Mar Azul", "Hotel Centro"]
    resort = r["hoteis"][1]
    assert resort["promocao"] and resort["estrelas"] == 5 and resort["preco_noite"] == 900
    assert resort["mapa"].endswith("query=-8.5,-35.0")
    # a mesma pesquisa logo depois não gasta busca; com "atualizar" gasta
    assert hoteis.pesquisar(db, params, agora=agora.replace(hour=14))["do_cache"] and len(pedidos) == 1
    hoteis.pesquisar(db, params, agora=agora.replace(hour=14), forcar=True)
    assert len(pedidos) == 2
    u = hoteis.uso(db, agora.date())
    assert u["hoteis_mes"] == 2 and u["serpapi_mes"] == 2   # entra no mesmo limite do Google Flights
    assert google_flights.orcamento(db, agora.date())["usadas_mes"] == 2


def test_sem_cota_nao_pesquisa(db, monkeypatch):
    monkeypatch.setattr(settings, "serpapi_key", "teste")
    monkeypatch.setattr(settings, "google_flights_limite_mes", 0)
    pedidos = []
    _falso(monkeypatch, pedidos)
    params = hoteis.parametros("Natal", date(2027, 1, 10), date(2027, 1, 12), 2, 0, {})
    try:
        hoteis.pesquisar(db, params)
        assert False, "devia parar sem cota"
    except hoteis.SemCota:
        pass
    assert pedidos == []


def test_melhores_seguem_os_gostos_do_cliente():
    lista = [h for h in (hoteis.normalizar(p) for p in RESPOSTA["properties"])]
    sem_gosto = hoteis.ordenar(lista, hoteis.gostos_vazios(), "preco")
    assert [h["nome"] for h in sem_gosto] == ["Pousada Simples", "Hotel Centro", "Resort Mar Azul"]
    # quer piscina e café, 4 estrelas, até R$ 500: o Hotel Centro é o melhor (o resort passa do orçamento)
    g = hoteis.limpar_gostos({"comodidades": ["piscina", "cafe"], "estrelas_min": 4, "preco_max": 500})
    melhores = hoteis.ordenar(lista, g, "melhores")
    assert melhores[0]["nome"] == "Hotel Centro"
    assert "Piscina" in melhores[0]["combina"] and "acima do orçamento" in melhores[1]["falta"] + melhores[2]["falta"]
    assert [h["nome"] for h in hoteis.ordenar(lista, g, "promocoes")][0] == "Resort Mar Azul"
    # filtro de comodidade é feito aqui, sem gastar busca
    assert [h["nome"] for h in hoteis.ordenar(lista, g, "nota", ["spa"])] == ["Resort Mar Azul"]
    assert not hoteis.tem_comodidade(hoteis.normalizar(_hotel("Espaço Verde", 100, 4, comodidades=["Espaço"])), "spa")
    # "piscinas naturais" na descrição não é piscina do hotel; praia na descrição vale
    simples = hoteis.normalizar({**_hotel("Pousada Mar", 100, 4), "description": "Perto das piscinas naturais e da praia"})
    assert not hoteis.tem_comodidade(simples, "piscina") and hoteis.tem_comodidade(simples, "praia")


def test_tela_de_hoteis_com_cliente(db, monkeypatch):
    monkeypatch.setattr(settings, "serpapi_key", "teste")
    pedidos = []
    _falso(monkeypatch, pedidos)
    c = Cliente(nome="Maria Oliveira", telefone=normalizar_telefone("85999990000"), consentimento=True)
    c.interesses.append(Interesse(origem="FOR", destino="REC"))
    db.add(c)
    db.commit()
    with TestClient(app) as site:
        site.post("/login", data={"login": "admin", "senha": "admin123"})
        # abrir pelo cliente já sugere a cidade do trecho dele, sem gastar busca
        html = site.get(f"/hoteis?cliente={c.id}").text
        assert 'value="Recife"' in html and "Gostos de hotel de Maria Oliveira" in html and pedidos == []
        r = site.post(f"/hoteis/gostos/{c.id}", data={"comodidades": ["piscina", "cafe"], "preco_max": "500",
                                                      "volta": "/hoteis?cliente=1"}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/hoteis?cliente=1"
        assert hoteis.gostos(db, c.id)["comodidades"] == ["piscina", "cafe"]
        html = site.get(f"/hoteis?cidade=Recife&entrada=2027-01-10&saida=2027-01-13&cliente=Maria+Oliveira+(%23{c.id})").text
        assert len(pedidos) == 1 and "Hotel Centro" in html and "Melhores para Maria" in html
        assert html.index("Hotel Centro") < html.index("Pousada Simples")
        assert "✓ Piscina" in html and "Promoção: 22% abaixo" in html
        # trocar a ordem usa o resultado guardado
        site.get(f"/hoteis?cidade=Recife&entrada=2027-01-10&saida=2027-01-13&cliente={c.id}&ordem=preco")
        assert len(pedidos) == 1
        assert 'href="/hoteis"' in site.get("/").text   # item no menu
