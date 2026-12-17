"""Comparativo com a companhia em Buscar voos: o preço em dinheiro vem do Google Flights (simulado aqui)."""
from datetime import date, datetime, timedelta

import httpx
import pytest

from app import comparativo as cmp
from app.collectors import google_flights as gf
from app.config import settings
from app.servicos import ler_estado

DIA = date.today() + timedelta(days=40)


def _voo(preco, *companhias):
    return {"price": preco, "flights": [{"airline": c, "flight_number": "XX 1"} for c in companhias]}


RESPOSTA = {"best_flights": [_voo(1825.89, "Gol"), _voo(1904.47, "LATAM")],
            "other_flights": [_voo(2795.36, "Azul"), _voo(1990, "Gol"), _voo(900, "Gol", "Azul"), _voo(None, "LATAM"),
                              _voo(1500, "Outra Cia"), _voo(4100, "American"), _voo(3900, "Tap Air Portugal")]}


class GoogleFalso:
    def __init__(self, resposta=None, status=200):
        self.resposta, self.status, self.pedidos = resposta if resposta is not None else RESPOSTA, status, []

    def __call__(self, pedido: httpx.Request) -> httpx.Response:
        self.pedidos.append(pedido)
        return httpx.Response(self.status, json=self.resposta)

    def cliente(self):
        return httpx.Client(transport=httpx.MockTransport(self))


@pytest.fixture()
def chave(monkeypatch):
    monkeypatch.setattr(settings, "serpapi_key", "chave-de-teste")


def test_menor_preco_de_cada_companhia():
    assert cmp.precos_da_resposta(RESPOSTA) == {"Smiles": 1825.89, "Latam": 1904.47, "Azul": 2795.36, "AA": 4100.0,
                                                "TAP": 3900.0}   # o voo de duas companhias (R$ 900) fica de fora
    assert cmp.precos_da_resposta({}) == {} and cmp.precos_da_resposta({"best_flights": ["x", {"price": True}]}) == {}


def test_consulta_gasta_uma_busca_e_a_guardada_nao_gasta(db, chave):
    google = GoogleFalso()
    antes = gf.orcamento(db)["usadas_mes"]
    r = cmp.consultar(db, "sao", "for", DIA, cliente_http=google.cliente())
    assert r["estado"] == "ok" and not r["guardado"] and r["precos"]["Smiles"] == 1825.89
    q = dict(google.pedidos[0].url.params)
    assert q["engine"] == "google_flights" and q["outbound_date"] == DIA.isoformat() and q["adults"] == "1"
    assert q["type"] == "2" and q["travel_class"] == "1" and q["arrival_id"] == "FOR" and "GRU" in q["departure_id"]
    assert gf.orcamento(db)["usadas_mes"] == antes + 1
    de_novo = cmp.consultar(db, "SAO", "FOR", DIA, cliente_http=google.cliente())
    assert de_novo["guardado"] and de_novo["precos"] == r["precos"] and len(google.pedidos) == 1
    assert gf.orcamento(db)["usadas_mes"] == antes + 1
    assert cmp.guardado(db, "SAO", "FOR", DIA) == r["precos"]
    # passou do prazo: não vale mais
    assert cmp.guardado(db, "SAO", "FOR", DIA, agora=cmp._agora() + timedelta(hours=cmp.HORAS_GUARDADA + 1)) is None
    # executiva é outra consulta
    cmp.consultar(db, "SAO", "FOR", DIA, "business", cliente_http=google.cliente())
    assert dict(google.pedidos[1].url.params)["travel_class"] == "3"


def test_sem_chave_sem_cota_e_erro_nao_gastam(db, monkeypatch):
    google = GoogleFalso()
    monkeypatch.setattr(settings, "serpapi_key", "")
    assert cmp.consultar(db, "SAO", "FOR", DIA, cliente_http=google.cliente())["estado"] == "desligado"
    monkeypatch.setattr(settings, "serpapi_key", "chave-de-teste")
    monkeypatch.setattr(gf, "limite_mes", lambda db: 0)
    assert cmp.consultar(db, "SAO", "FOR", DIA, cliente_http=google.cliente())["estado"] == "sem_cota"
    assert not google.pedidos
    monkeypatch.undo()
    monkeypatch.setattr(settings, "serpapi_key", "chave-de-teste")
    antes = gf.orcamento(db)["usadas_mes"]
    fora = GoogleFalso(status=500)
    assert cmp.consultar(db, "SAO", "FOR", DIA, cliente_http=fora.cliente())["estado"] == "erro"
    assert gf.orcamento(db)["usadas_mes"] == antes and cmp.guardado(db, "SAO", "FOR", DIA) is None
    assert cmp.consultar(db, "SAO", "FOR", date.today() - timedelta(days=1), cliente_http=google.cliente())["estado"] == "erro"


def test_guardados_de_voos_que_ja_passaram_sao_apagados(db, chave):
    from app.servicos import gravar_estado

    velha = f"{cmp.PREFIXO}2020-01-01:SAO:FOR:economy"
    gravar_estado(db, velha, "{}")
    cmp.consultar(db, "SAO", "FOR", DIA, cliente_http=GoogleFalso().cliente())
    assert ler_estado(db, velha) is None and cmp.guardado(db, "SAO", "FOR", DIA)


def test_pela_tela_cada_sentido_pede_o_seu_e_a_pagina_so_usa_o_guardado(db, chave, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app

    from app import voemilhas as vm

    vm.salvar(db, {"prefixo": "vm_live_a1b2c3d4", "segredo": "vm_live_a1b2c3d4_segredo_de_teste_que_nunca_viaja"})
    db.commit()
    google = GoogleFalso()
    de_verdade = httpx.Client
    monkeypatch.setattr(cmp, "_novo_cliente", lambda: de_verdade(transport=httpx.MockTransport(google)))
    with TestClient(app) as site:
        assert site.post("/login", data={"login": "admin", "senha": "admin123"}).status_code == 200
        fetch = {"x-requested-with": "fetch"}
        volta = DIA + timedelta(days=7)
        plano = site.post("/voos/buscar", headers=fetch, data={
            "origem": "SAO", "destino": "FOR", "data_ida": DIA.isoformat(), "data_volta": volta.isoformat(),
            "passageiros": "2", "cabine": "economy", "para": "B2C", "programa": ["Smiles", "Latam"]}).json()
        assert [(c["sentido"], c["dados"]["origem"], c["dados"]["destino"], c["dados"]["data"]) for c in plano["comparativo"]] == [
            ("ida", "SAO", "FOR", DIA.isoformat()), ("volta", "FOR", "SAO", volta.isoformat())]
        assert not google.pedidos   # montar o plano não consulta nada
        r = site.post("/voos/comparativo", data=plano["comparativo"][0]["dados"], headers=fetch).json()
        assert r["estado"] == "ok" and r["precos"]["Latam"] == 1904.47 and len(google.pedidos) == 1
        assert site.post("/voos/comparativo", data=plano["comparativo"][0]["dados"]).json()["guardado"]
        assert len(google.pedidos) == 1
        assert site.post("/voos/comparativo", data={"origem": "SAO", "destino": "FOR", "data": "ontem"}).status_code == 400
        tela = site.get("/voos").text
        assert 'data-comparativo' in tela and 'comparativo: {url: "/voos/comparativo"' in tela and len(google.pedidos) == 1
    with TestClient(app) as fora:
        assert fora.post("/voos/comparativo", data=plano["comparativo"][0]["dados"], follow_redirects=False).status_code in (302, 303, 401, 403)


def test_promocao_da_busca_mostra_o_comparativo_na_fila(db, chave):
    """A promoção que veio da busca em milhas guarda o preço da companhia da hora da busca e mostra na Fila."""
    import json as _json

    from app.models import Promocao
    from app.models_mvo import BuscaVoeMilhas
    from app.servicos import gravar_estado

    def busca(origem, destino, dia):
        b = BuscaVoeMilhas(tipo="voos", chave=f"{origem}{destino}{dia}", parametros=_json.dumps(
            {"origin": origem, "destination": destino, "departureDate": dia.isoformat(), "cabin": "economy",
             "passengers": 1, "programs": ["Smiles"]}), resposta="{}", creditos=1, usuario="Admin")
        db.add(b)
        db.flush()
        return b

    volta = DIA + timedelta(days=7)
    ida_b, volta_b = busca("SAO", "FOR", DIA), busca("FOR", "SAO", volta)
    promo = Promocao(fonte="voemilhas", origem="GRU", destino="FOR", preco=3000.0, programa="Smiles", tipo_viagem="ida_volta",
                     data_inicio=DIA, data_fim=volta, link_fonte=f"/voos?ida={ida_b.id}&volta={volta_b.id}")
    outra = Promocao(fonte="telegram", origem="GRU", destino="FOR", preco=3000.0, programa="Smiles", link_fonte="/voos?ida=1")
    db.add_all([promo, outra])
    db.commit()
    assert cmp.da_promocao(db, promo) is None   # ainda não há preço da companhia guardado
    google = GoogleFalso()
    cmp.consultar(db, "SAO", "FOR", DIA, cliente_http=google.cliente())
    assert cmp.da_promocao(db, promo) is None   # falta a volta
    cmp.consultar(db, "FOR", "SAO", volta, cliente_http=google.cliente())
    c = cmp.da_promocao(db, promo)
    assert c == {"cia": 3651.78, "pct": 17.85}   # 2 × 1.825,89 na GOL contra R$ 3.000
    assert cmp.da_promocao(db, outra) is None    # só as da busca em milhas
    # fica anotado: o guardado some (ou muda) e a promoção continua com o preço da hora
    gravar_estado(db, cmp._chave("SAO", "FOR", DIA, "economy"), "x")
    assert cmp.da_promocao(db, promo) == c
