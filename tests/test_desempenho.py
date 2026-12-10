"""Medidor de desempenho (/saude?detalhe=1) e os números do menu guardados por 30 segundos."""
import pytest
from fastapi.testclient import TestClient

from app import web
from app.main import app
from app.models import Cliente, ConfirmacaoCadastro


@pytest.fixture
def site(db):
    with TestClient(app) as cliente:
        cliente.post("/login", data={"login": "admin", "senha": "admin123"})
        yield cliente


def test_medidor_mostra_tempos_sem_dados_de_cliente(site, db):
    from app import desempenho

    desempenho._pedidos.clear()  # o que os outros testes deixaram
    site.get("/")
    site.get("/clientes")
    r = site.get("/saude", params={"detalhe": "1"}).json()
    d = r["desempenho"]
    rotas = {x["rota"] for x in d["rotas_mais_lentas"]}
    assert {"/", "/clientes"} <= rotas and d["paginas"]["quantidade"] >= 2
    assert all(x["consultas"] >= 1 for x in d["rotas_mais_lentas"])
    assert "memoria" in d and "no_ar_ha_min" in d
    assert "desempenho" not in site.get("/saude").json()
    site.get("/clientes/123")  # o número da rota vira {id}: nada de dado na resposta
    assert "/clientes/123" not in str(site.get("/saude?detalhe=1").json())


def test_numeros_do_menu_guardados_e_refeitos_depois_de_gravar(site, db, monkeypatch):
    monkeypatch.setattr(web, "SEGUNDOS_CONTADORES", 30)
    web.esquecer_contadores()
    antes = web.contar_pendentes()
    cliente = Cliente(nome="Ana Souza", telefone="5585999990000")
    db.add(cliente)
    db.flush()
    db.add(ConfirmacaoCadastro(cliente_id=cliente.id))
    db.commit()
    assert web.contar_pendentes() == antes  # guardado: sem ir ao banco de novo
    site.post("/configuracoes/meu-email", data={"email": ""})  # qualquer gravação refaz os números
    assert web.contar_pendentes() == antes + 1
