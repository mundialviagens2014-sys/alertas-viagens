"""Botão "Reiniciar" do computador virtual: o MVO guarda o pedido e o reiniciador do Mac (vm/mac/reiniciador.py)
pergunta, reinicia o navegador e conta que fez."""
import importlib.util
import json
from urllib.parse import unquote
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.mvo import computador

MAC = Path(__file__).resolve().parents[1] / "vm" / "mac"
_spec = importlib.util.spec_from_file_location("vm_reiniciador", MAC / "reiniciador.py")
reiniciador = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(reiniciador)


@pytest.fixture()
def site(db):
    with TestClient(app) as cliente:
        cliente.post("/login", data={"login": "admin", "senha": "admin123"})
        yield cliente


def _perguntar(site, seg, feito=0, erro="", ts=None):
    dados = {"ts": ts or int(time.time()), "feito": feito}
    if erro:
        dados["erro"] = erro
    corpo = json.dumps(dados).encode()
    return site.post("/api/computador/pedido", content=corpo,
                     headers={"X-Assinatura": reiniciador.assinatura(seg, "pedido", corpo)})


def test_botao_reiniciar_e_o_reiniciador_do_mac(db, site):
    seg = computador.gerar_segredo(db)
    computador.salvar_endereco(db, "192.168.0.10")
    db.commit()
    pagina = site.get("/configuracoes/computador").text
    assert "Reiniciar o computador virtual" in pagina and "ainda não está atendendo" not in pagina  # modo nuvem

    # sem pedido: o Mac pergunta e ouve "nada"; o MVO passa a saber que o reiniciador está ligado
    assert _perguntar(site, seg).json() == {"reiniciar": 0}
    db.expire_all()
    assert computador.situacao_reinicio(db)["ligado"]

    site.post("/configuracoes/computador", data={"acao": "reiniciar"})
    db.expire_all()
    pedido = computador.situacao_reinicio(db)
    assert pedido["pendente"] and pedido["por"]
    assert "Reiniciando…" in site.get("/configuracoes/computador").text
    numero = _perguntar(site, seg).json()["reiniciar"]
    assert numero == pedido["id"]
    assert _perguntar(site, seg, feito=numero).json() == {"reiniciar": 0}
    db.expire_all()
    feito = computador.situacao_reinicio(db)
    assert feito["feito_em"] and not feito["pendente"]
    assert "Reiniciado às" in site.get("/configuracoes/computador").text

    # erro no Mac aparece na tela
    site.post("/configuracoes/computador", data={"acao": "reiniciar"})
    db.expire_all()
    numero = computador.situacao_reinicio(db)["id"]
    _perguntar(site, seg, feito=numero, erro="não achei o contêiner do navegador")
    assert "falhou no Mac: não achei o contêiner" in site.get("/configuracoes/computador").text


def test_pergunta_sem_assinatura_ou_velha_e_recusada(db, site):
    seg = computador.gerar_segredo(db)
    db.commit()
    corpo = json.dumps({"ts": int(time.time()), "feito": 0}).encode()
    assert site.post("/api/computador/pedido", content=corpo, headers={"X-Assinatura": "x"}).status_code == 403
    assert site.post("/api/computador/pedido", content=corpo).status_code == 403
    assert _perguntar(site, seg, ts=int(time.time()) - 3600).status_code == 403
    assert _perguntar(site, "pc_outro" + "y" * 40).status_code == 403


def test_reiniciador_reinicia_os_computadores_ligados(monkeypatch):
    chamadas = []

    def falso(metodo, caminho, tempo=90):
        chamadas.append((metodo, caminho))
        if metodo == "GET" and "mvo-pc.usuario" in unquote(caminho):
            return 200, json.dumps([{"Id": "u7"}, {"Id": "u9"}]).encode()
        if metodo == "GET":
            return 200, b"[]"  # o navegador único da versão anterior já não existe
        return 204, b""

    monkeypatch.setattr(reiniciador, "docker", falso)
    assert reiniciador.reiniciar_navegador("mvo-pc") == ""
    assert '"running"' in unquote(chamadas[0][1])  # só os ligados
    assert ("POST", "/containers/u7/restart?t=10") in chamadas and ("POST", "/containers/u9/restart?t=10") in chamadas

    # ninguém usando: nada a reiniciar, e não é erro
    monkeypatch.setattr(reiniciador, "docker", lambda m, c, tempo=90: (200, b"[]"))
    assert reiniciador.reiniciar_navegador("mvo-pc") == ""
    monkeypatch.setattr(reiniciador, "docker", lambda m, c, tempo=90: (500, b""))
    assert "500" in reiniciador.reiniciar_navegador("mvo-pc")


def test_mac_instala_o_reiniciador():
    assert "baixar vm/mac/reiniciador.py reiniciador.py" in (MAC / "instalar.sh").read_text(encoding="utf-8")
    compose = (MAC / "docker-compose.yml").read_text(encoding="utf-8")
    assert "reiniciador:" in compose and "/var/run/docker.sock:/var/run/docker.sock" in compose
