"""Cadastro do cliente por link (/cadastro), aberto sem login."""
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import aeroportos
from app.main import app
from app.models import Cliente, ConfirmacaoCadastro


def _envio(**extra):
    dados = {"nome": "maria souza", "whatsapp": "(85) 98888-1234", "origem": "Fortaleza", "destino": "Lisboa, Paris",
             "servicos": ["Passagem aérea", "Pacote"], "tem_data": "sim", "ida": "2027-03-10", "volta": "2027-03-25",
             "autoriza": "sim", "observacoes": "Viajo com 2 crianças"}
    dados.update(extra)
    return dados


def test_pagina_abre_sem_login(db):
    with TestClient(app) as visitante:
        r = visitante.get("/cadastro")
    assert r.status_code == 200
    assert "Como podemos te chamar?" in r.text and "Para onde você quer viajar?" in r.text
    assert "/static/cadastro.js" in r.text
    assert r.headers["Cache-Control"] == "no-store" and "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]


def test_cadastro_vira_cliente_com_trechos_e_confirmacao(db):
    with TestClient(app) as visitante:
        r = visitante.post("/cadastro", data=_envio())
    assert r.status_code == 200 and "Pronto, Maria!" in r.text
    cliente = db.scalar(select(Cliente))
    assert cliente.telefone == "5585988881234" and cliente.consentimento
    assert sorted(i.destino for i in cliente.interesses) == sorted([aeroportos.resolver("Lisboa"), aeroportos.resolver("Paris")])
    assert all(i.origem == "FOR" for i in cliente.interesses)
    assert str(cliente.interesses[0].periodo_inicio) == "2027-03-10"
    assert "Passagem aérea, Pacote" in cliente.observacoes and "2 crianças" in cliente.observacoes
    assert db.scalar(select(ConfirmacaoCadastro).where(ConfirmacaoCadastro.cliente_id == cliente.id))


def test_mesmo_telefone_soma_trechos_e_outra_cidade(db):
    with TestClient(app) as visitante:
        visitante.post("/cadastro", data=_envio())
        r = visitante.post("/cadastro", data=_envio(origem="outro", origem_outra="Recife", destino="Roma",
                                                     tem_data="nao", servicos=["Todos", "Cruzeiro"]))
    assert r.status_code == 200
    clientes = db.scalars(select(Cliente)).all()
    assert len(clientes) == 1
    assert any(i.origem == "REC" for i in clientes[0].interesses)


def test_so_a_ida_vale_ate_o_fim_do_mes(db):
    with TestClient(app) as visitante:
        visitante.post("/cadastro", data=_envio(volta=""))
    i = db.scalar(select(Cliente)).interesses[0]
    assert (str(i.periodo_inicio), str(i.periodo_fim)) == ("2027-03-10", "2027-03-31")


def test_erros_voltam_com_as_respostas(db):
    with TestClient(app) as visitante:
        r = visitante.post("/cadastro", data=_envio(whatsapp="123", destino="", autoriza=""))
    assert r.status_code == 400
    assert "Confira o número do WhatsApp" in r.text and "para onde você quer viajar" in r.text
    assert 'value="maria souza"' in r.text
    assert db.scalar(select(Cliente)) is None


def test_robo_e_muitos_envios(db):
    with TestClient(app) as visitante:
        r = visitante.post("/cadastro", data=_envio(site_empresa="http://spam"))
        assert r.status_code == 200 and db.scalar(select(Cliente)) is None
        for n in range(6):
            visitante.post("/cadastro", data=_envio(whatsapp=f"85 98888-12{n:02d}"))
        assert visitante.post("/cadastro", data=_envio(whatsapp="85 97777-0000")).status_code == 429


def test_pais_no_lugar_da_cidade_pede_a_cidade(db):
    """O alerta casa pelo aeroporto: país, estado ou região no destino volta com o pedido da cidade."""
    with TestClient(app) as visitante:
        r = visitante.post("/cadastro", data=_envio(destino="Portugal"))
        assert r.status_code == 400 and db.scalar(select(Cliente)) is None
        assert "“Portugal” é um país. Escreva a cidade, por exemplo: Lisboa, Porto ou Faro." in r.text
        assert 'value="Portugal"' in r.text                       # a resposta volta para a pessoa corrigir
        r = visitante.post("/cadastro", data=_envio(destino="Paris e Bahia"))
        assert r.status_code == 400 and "“Bahia” é um estado" in r.text and "Salvador" in r.text
        r = visitante.post("/cadastro", data=_envio(origem="outro", origem_outra="Ceará"))
        assert r.status_code == 400 and "De onde você sai: “Ceará” é um estado" in r.text
        # São Paulo e Rio de Janeiro são estado e cidade: valem como cidade
        r = visitante.post("/cadastro", data=_envio(destino="São Paulo, Rio de Janeiro"))
        assert r.status_code == 200 and "Pronto, Maria!" in r.text


def test_cidade_que_o_sistema_nao_conhece_entra_anotada(db):
    """Cidade sem aeroporto na tabela não barra o cadastro (a página avisa antes); fica anotada para a equipe."""
    with TestClient(app) as visitante:
        r = visitante.post("/cadastro", data=_envio(destino="Gramado, Lisboa"))
    assert r.status_code == 200
    cliente = db.scalar(select(Cliente))
    assert [i.destino for i in cliente.interesses] == ["LIS"]
    assert "Destino não reconhecido: Gramado" in cliente.observacoes


def test_pagina_leva_a_lista_de_lugares_para_conferir(db):
    import html
    import json
    import re

    with TestClient(app) as visitante:
        pagina = visitante.get("/cadastro").text
    lugares = json.loads(html.unescape(re.search(r'data-lugares="([^"]*)"', pagina).group(1)))
    assert lugares["cidades"]["lisboa"] == "Lisboa" and lugares["cidades"]["for"] == "Fortaleza"
    assert lugares["amplos"]["portugal"].startswith("“Portugal” é um país")
    assert "sao paulo" not in lugares["amplos"] and "qualquer destino" in lugares["qualquer"]
    assert "Escreva a cidade, não o país" in pagina
