"""Filtro em branco não vira página de erro: o formulário manda "campo=" (ex.: Passageiros vazio na Disponibilidade,
"Todas as agências") e o número fica com o padrão, em vez de "Input should be a valid integer"."""
import re

from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app.main import app


def _rotas(lista):
    for rota in lista:
        if type(rota).__name__ == "_IncludedRouter":  # o FastAPI guarda as rotas de cada include_router aqui dentro
            yield from _rotas(rota.original_router.routes)
        else:
            yield rota


def test_nenhuma_pagina_quebra_com_filtro_em_branco(db):
    with TestClient(app, raise_server_exceptions=False) as site:
        site.post("/login", data={"login": "admin", "senha": "admin123"})
        quebradas, visitadas = [], 0
        for rota in _rotas(app.routes):
            if not isinstance(rota, APIRoute) or "GET" not in rota.methods or not rota.dependant.query_params:
                continue
            caminho = re.sub(r"\{[^}]+\}", "1", rota.path)
            r = site.get(caminho, params={p.alias or p.name: "" for p in rota.dependant.query_params},
                         follow_redirects=False)
            visitadas += 1
            if r.status_code == 422:
                quebradas.append(f"{rota.path}: {[d['loc'][-1] for d in r.json()['detail']]}")
        assert visitadas > 30 and not quebradas, quebradas


def test_disponibilidade_com_passageiros_em_branco(db):
    with TestClient(app) as site:
        site.post("/login", data={"login": "admin", "senha": "admin123"})
        r = site.get("/disponibilidade?programa=&pontos=&passageiros=&q=Maria")
        assert r.status_code == 200 and "Disponibilidade" in r.text
        assert site.get("/disponibilidade?passageiros=2&q=").status_code == 200
        assert site.get("/historico?dias=").status_code == 200  # o padrão (7 dias) vale
