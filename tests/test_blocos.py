"""Organizar blocos: cada conta escolhe a ordem dos blocos de uma página (Venda de milhas) e esconde os que não usa."""
import re

from fastapi.testclient import TestClient

from app import blocos
from app.main import app
from app.models import Usuario
from app.servicos import gerar_hash_senha


def _blocos(html: str) -> list[str]:
    inicio = html.index('data-blocos="venda_milhas"')
    return [b + ("(oculto)" if oculto else "")
            for b, oculto in re.findall(r'data-bloco="([a-z_]+)"[^>]*?( data-oculto hidden)?>', html[inicio:])]


def test_cada_conta_organiza_os_blocos_da_venda_de_milhas(db):
    db.add(Usuario(nome="Gestora", login="gestora", senha_hash=gerar_hash_senha("senha123"), papel="gestor"))
    db.commit()
    with TestClient(app) as adm, TestClient(app) as gestora:
        adm.post("/login", data={"login": "admin", "senha": "admin123"})
        gestora.post("/login", data={"login": "gestora", "senha": "senha123"})
        tela = adm.get("/venda-milhas").text
        assert _blocos(tela) == ["interessados", "precos", "robo", "grupos", "respostas", "bloqueados"]
        assert 'data-organizar-blocos="venda_milhas"' in tela and '<section class="cartao" id="robo">' in tela
        assert '<input form="precos" type="checkbox" name="ligado"' in tela  # o Robô salva junto com os preços

        # Grupos no topo, Robô antes de Preços, "Pedidos que o robô viu" escondido
        r = adm.post("/blocos", data={"pagina": "venda_milhas", "ordem": ["grupos", "interessados", "robo", "precos", "respostas"],
                                      "oculto": ["respostas"]})
        assert r.json() == {"ok": True}
        tela = adm.get("/venda-milhas").text
        assert _blocos(tela) == ["grupos", "interessados", "robo", "precos", "respostas(oculto)", "bloqueados"]
        assert "· 1 escondido" in tela and 'data-personalizada="1"' in tela

        # é só da conta: a gestora vê a ordem de sempre
        assert _blocos(gestora.get("/venda-milhas").text) == ["interessados", "precos", "robo", "grupos", "respostas", "bloqueados"]

        # não dá para esconder tudo; página desconhecida não guarda
        tudo = ["interessados", "precos", "robo", "grupos", "respostas", "bloqueados"]
        assert adm.post("/blocos", data={"pagina": "venda_milhas", "ordem": tudo, "oculto": tudo}).status_code == 400
        assert adm.post("/blocos", data={"pagina": "nao-existe", "ordem": ["x"]}).status_code == 400

        # voltar à ordem de sempre
        adm.post("/blocos/padrao", data={"pagina": "venda_milhas"})
        assert _blocos(adm.get("/venda-milhas").text) == tudo


def test_bloco_novo_ou_desconhecido_na_ordem_guardada():
    conta = Usuario(nome="X", login="x", senha_hash="x", papel="gestor")
    blocos.guardar(conta, "venda_milhas", ["grupos", "bloco-que-nao-existe", "precos"], ["bloco-que-nao-existe"])
    ordem = [b["id"] for b in blocos.da_pagina(conta, "venda_milhas")]
    assert ordem == ["grupos", "precos", "interessados", "robo", "respostas", "bloqueados"]  # os que faltam, na ordem de sempre
    conta.blocos = "{quebrado"
    assert [b["id"] for b in blocos.da_pagina(conta, "venda_milhas")][0] == "interessados"
