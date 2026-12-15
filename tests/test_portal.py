"""Portal das agências: cadastro com aprovação, entrada própria, busca de voos sem limite de créditos por agência,
preço para agência (sem custo), pedido de emissão e o endereço próprio separado do MVO."""
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from app import portal
from app import voemilhas as vm
from app.main import app
from app.models_mvo import Agencia, BuscaPortal, BuscaVoeMilhas, ContaPortal, PedidoEmissao, PrecoPrograma
from tests.test_voemilhas import PREFIXO, SEGREDO, ServicoDeIp, VoeMilhasFalso

IDA = date.today() + timedelta(days=40)
VOLTA = IDA + timedelta(days=7)
CNPJ = "11.222.333/0001-81"
CNPJ2 = "45.723.174/0001-10"
SMILES = "Smiles|G3 1612|08:15"


@pytest.fixture(autouse=True)
def sem_internet(monkeypatch):
    monkeypatch.setattr(vm, "_novo_cliente_ip", ServicoDeIp("74.220.49.37").cliente)
    from app.rotas import portal as rotas

    for limitador in (rotas.tentativas_email, rotas.tentativas_ip, rotas.cadastros_ip, rotas.buscas_conta):
        limitador.zerar()


@pytest.fixture()
def falso(db, monkeypatch):
    servidor = VoeMilhasFalso()
    monkeypatch.setattr(vm, "_novo_cliente", servidor.cliente)
    vm.salvar(db, {"prefixo": PREFIXO, "segredo": SEGREDO})
    db.add(PrecoPrograma(programa="Smiles", tipo_negocio="B2B", preco_venda=18.0, preco_compra=11.0, limite_pontos=0))
    db.add(PrecoPrograma(programa="Smiles", tipo_negocio="B2C", preco_venda=25.0, limite_pontos=0))
    db.commit()
    return servidor


def _navegador():
    site = TestClient(app)
    site.__enter__()
    return site


def _admin():
    site = _navegador()
    assert site.post("/login", data={"login": "admin", "senha": "admin123"}).status_code == 200
    return site


def _cadastrar(site, email="ana@agenciaboa.com.br", cnpj=CNPJ, nome="Agência Boa Viagem", **extra):
    dados = {"nome_agencia": nome, "cnpj": cnpj, "cidade": "Recife", "responsavel": "Ana Souza", "email": email,
             "whatsapp": "(81) 99876-5432", "senha": "boaviagem2026", "senha2": "boaviagem2026", "aceite": "1", **extra}
    return site.post("/portal/cadastro", data=dados)


def _aprovar(db, admin, email="ana@agenciaboa.com.br", **campos):
    conta = db.query(ContaPortal).filter_by(email=email).one()
    r = admin.post(f"/agencias-portal/{conta.id}/decidir", data={"status": "ativa", **campos})
    db.expire_all()
    return conta, r


def test_cadastro_espera_aprovacao_e_o_mvo_aprova(db):
    site, admin = _navegador(), _admin()
    assert str(site.get("/portal").url).endswith("/portal/entrar")
    tela = site.get("/portal/cadastro").text
    assert "Cadastre sua agência" in tela and "menu-lateral" not in tela

    # conferências do cadastro
    assert "Confira o CNPJ" in _cadastrar(site, cnpj="11.111.111/1111-11").text
    assert "As duas senhas não são iguais" in _cadastrar(site, senha2="outra-senha").text
    r = _cadastrar(site, aceite="")
    assert "condições de uso" in r.text and 'value="Agência Boa Viagem"' in r.text   # o que digitou volta preenchido
    r = _cadastrar(site)
    assert "Cadastro recebido" in r.text and "Esperando aprovação" in r.text
    conta = db.query(ContaPortal).one()
    assert (conta.status, conta.cnpj, conta.whatsapp, conta.email) == ("pendente", "11222333000181", "81998765432",
                                                                       "ana@agenciaboa.com.br")
    assert conta.senha_hash != "boaviagem2026" and "boaviagem2026" not in conta.senha_hash
    assert str(site.get("/portal/voos").url).endswith("/portal")   # ainda não busca
    assert "Já existe um cadastro com esse e-mail" in _cadastrar(_navegador(), email="ANA@agenciaboa.com.br").text

    # no MVO: o número no menu, a lista e a aprovação criando a agência
    tela = admin.get("/agencias-portal").text
    assert "Portal das agências" in tela and "Agência Boa Viagem" in tela and "Aprovar" in tela
    assert 'href="/agencias-portal"' in admin.get("/manager").text
    conta, r = _aprovar(db, admin, ligar="criar")
    assert conta.status == "ativa" and conta.decidido_por == "Administrador"
    agencia = db.get(Agencia, conta.agencia_id)
    assert (agencia.nome, agencia.documento, agencia.tipo_negocio) == ("Agência Boa Viagem", "11222333000181", "B2B")
    assert "Avisar que foi liberada" in r.text and "api.whatsapp.com/send?phone=5581998765432" in r.text

    tela = site.get("/portal").text   # já liberada: abre a busca
    assert "Buscar voos em milhas" in tela and "créditos" not in tela   # a agência não vê créditos nem limite
    # recusar e bloquear: a agência vê o motivo e não busca
    outra = _navegador()
    _cadastrar(outra, email="beto@outra.com", cnpj=CNPJ2, nome="Outra Agência")
    c2 = db.query(ContaPortal).filter_by(email="beto@outra.com").one()
    admin.post(f"/agencias-portal/{c2.id}/decidir", data={"status": "recusada", "motivo": "CNPJ inativo na Receita"})
    assert "CNPJ inativo na Receita" in outra.get("/portal").text
    admin.post(f"/agencias-portal/{conta.id}/decidir", data={"status": "bloqueada", "motivo": "Fale com o comercial"})
    tela = site.get("/portal").text
    assert "Acesso suspenso" in tela and "Fale com o comercial" in tela
    assert str(site.post("/portal/voos/buscar", data={"origem": "FOR"}).url).endswith("/portal")


def test_login_do_portal_nao_e_login_do_mvo(db):
    site, admin = _navegador(), _admin()
    _cadastrar(site)
    _aprovar(db, admin)
    site.get("/portal/sair")
    assert "E-mail ou senha incorretos" in site.post("/portal/entrar", data={"email": "ana@agenciaboa.com.br",
                                                                              "senha": "errada"}).text
    r = site.post("/portal/entrar", data={"email": " ANA@agenciaboa.com.br ", "senha": "boaviagem2026"})
    assert "Buscar voos em milhas" in r.text
    # a conta do portal não abre nada do MVO, e o login do MVO não serve no portal
    assert str(site.get("/manager").url).endswith("/login") and str(site.get("/agencias-portal").url).endswith("/login")
    assert "E-mail ou senha incorretos" in _navegador().post("/portal/entrar", data={"email": "admin",
                                                                                     "senha": "admin123"}).text
    assert str(admin.get("/portal/voos").url).endswith("/portal/entrar")


def test_busca_com_preco_de_agencia_limite_e_pedido(db, falso):
    site, admin = _navegador(), _admin()
    _cadastrar(site)
    conta, _ = _aprovar(db, admin)
    r = site.post("/portal/voos/buscar", data={"origem": "Fortaleza", "destino": "GRU", "data_ida": IDA.isoformat(),
                                               "passageiros": "1", "cabine": "economy", "programa": ["Smiles", "Latam"]})
    linha = db.query(BuscaPortal).one()
    assert str(r.url).endswith(f"/portal/voos?b={linha.id}") and linha.creditos == 2
    feitas = db.query(BuscaVoeMilhas).order_by(BuscaVoeMilhas.id).all()   # uma consulta por companhia
    assert [vm.parametros_de(x)["programs"] for x in feitas] == [["Latam"], ["Smiles"]]
    assert {x.usuario for x in feitas} == {"Portal: Agência Boa Viagem"}
    # preço para agência (24,5 mil × R$ 18 + taxa), nunca o custo nem o lucro
    assert "R$ 489,92" in r.text and "Preço Mundial" in r.text and "sob consulta" in r.text   # Latam sem preço na lista
    assert "lucro" not in r.text.lower() and "custo" not in r.text.lower() and "R$ 661,42" not in r.text and "269,50" not in r.text
    # a mesma busca logo depois usa a resposta guardada: não conta no limite
    site.post("/portal/voos/buscar", data={"origem": "FOR", "destino": "GRU", "data_ida": IDA.isoformat(),
                                           "programa": ["Smiles", "Latam"]})
    assert [b.creditos for b in db.query(BuscaPortal).order_by(BuscaPortal.id)] == [2, 0]
    # sem limite por agência: busca quantas quiser (o dono tirou o limite em 15/12)
    for i in range(3):
        site.post("/portal/voos/buscar", data={"origem": "FOR", "destino": "REC", "data_ida": (IDA + timedelta(days=i)).isoformat(),
                                               "data_volta": VOLTA.isoformat(), "programa": ["Smiles", "Latam"]})
    assert db.query(BuscaPortal).count() == 5 and sum(b.creditos for b in db.query(BuscaPortal)) == 2 + 3 * 2 + 2   # a volta igual nas 3 usa a resposta guardada
    r = site.post("/portal/voos/buscar", data={"origem": "FOR", "destino": "XYZW", "data_ida": IDA.isoformat(),
                                               "programa": ["Smiles"]})
    assert "Não achei o aeroporto" in r.text and 'value="XYZW"' in r.text   # o formulário volta preenchido

    # pedido de emissão: cai em Pedidos de emissão no MVO, no nome da agência ligada
    tela = site.get(f"/portal/pedir?b={linha.id}&voo={SMILES}").text
    assert "Pedir emissão" in tela and "G3 1612" in tela and "R$ 489,92" in tela
    r = site.post("/portal/pedir", data={"b": linha.id, "voo": SMILES, "passageiros": "Maria Lima, 123.456.789-09",
                                         "observacoes": "Com bagagem"})
    pedido = db.query(PedidoEmissao).one()
    assert "Pedido nº" in r.text and str(r.url).endswith("/portal/pedidos") and "Aguardando" in r.text
    assert (pedido.agencia_id, pedido.portal_conta_id, pedido.programa, pedido.origem, pedido.destino, pedido.data_ida,
            pedido.preco_combinado, pedido.status) == (conta.agencia_id, conta.id, "Smiles", "FOR", "GRU", IDA, 489.92,
                                                       "aguardando")
    assert "Com bagagem" in pedido.observacoes and "G3 1612" in pedido.observacoes and pedido.passageiros
    assert "Agência Boa Viagem" in admin.get("/pedidos").text

    # outra agência não abre a busca nem pede o voo da primeira
    outra = _navegador()
    _cadastrar(outra, email="beto@outra.com", cnpj=CNPJ2, nome="Outra Agência")
    _aprovar(db, admin, email="beto@outra.com")
    assert "G3 1612" not in outra.get(f"/portal/voos?b={linha.id}").text
    assert "não está mais na busca" in outra.get(f"/portal/pedir?b={linha.id}&voo={SMILES}", follow_redirects=True).text
    outra.post("/portal/pedir", data={"b": linha.id, "voo": SMILES})
    assert db.query(PedidoEmissao).count() == 1 and "Nenhum pedido ainda" in outra.get("/portal/pedidos").text

    # no MVO: quantos créditos cada agência usou no mês (sem limite)
    tela = admin.get("/agencias-portal").text
    assert "<b>10</b><span class=\"pequeno muted\">créditos usados no mês" in tela and "Créditos por mês" not in tela
    admin.post(f"/agencias-portal/{conta.id}/ajustar", data={"agencia": str(conta.agencia_id)})
    db.expire_all()
    assert db.get(ContaPortal, conta.id).agencia_id == conta.agencia_id


def test_erro_do_voe_milhas_nao_mostra_detalhe_interno(db, falso):
    site, admin = _navegador(), _admin()
    _cadastrar(site)
    _aprovar(db, admin)
    falso.ip_liberado = False
    r = site.post("/portal/voos/buscar", data={"origem": "FOR", "destino": "GRU", "data_ida": IDA.isoformat(),
                                               "programa": ["Smiles"]})
    assert "A busca está indisponível agora" in r.text
    assert "IP" not in r.text.split("<main")[1] and "Configurações" not in r.text and "74.220" not in r.text
    assert [b.creditos for b in db.query(BuscaPortal)] == [0]
    # depois da recusa por IP, a tela já avisa e o botão fica desligado (não tenta gastar)
    assert "disabled" in site.get("/portal/voos").text.split('id="botao-buscar"')[1][:20]
    # portal desligado: sem cadastro novo e sem busca
    admin.post("/agencias-portal/config", data={})
    assert not portal.ligado(db)
    assert str(_navegador().get("/portal/cadastro").url).endswith("/portal/entrar")


def test_link_de_senha_nova(db):
    site, admin = _navegador(), _admin()
    _cadastrar(site)
    conta, _ = _aprovar(db, admin)
    tela = admin.post(f"/agencias-portal/{conta.id}/senha").text
    assert "Link de senha nova para Agência Boa Viagem" in tela and "Mandar no WhatsApp" in tela
    db.expire_all()
    token = db.get(ContaPortal, conta.id).token_senha
    assert f"/portal/senha/{token}" in tela
    nova = _navegador()
    assert "Senha nova" in nova.get(f"/portal/senha/{token}").text
    assert "não são iguais" in nova.post(f"/portal/senha/{token}", data={"senha": "nova-senha-1", "senha2": "x"}).text
    r = nova.post(f"/portal/senha/{token}", data={"senha": "nova-senha-1", "senha2": "nova-senha-1"})
    assert "Senha nova guardada" in r.text
    assert "Link indisponível" in nova.get(f"/portal/senha/{token}").text      # uso único
    assert "Buscar voos" in nova.post("/portal/entrar", data={"email": "ana@agenciaboa.com.br",
                                                              "senha": "nova-senha-1"}).text
    assert "Link indisponível" in _navegador().get("/portal/senha/inventado1234567890abcd").text


def test_endereco_proprio_so_abre_o_portal(db):
    site = TestClient(app, base_url="https://agencias.mundialviagens.com")
    for caminho in ("/", "/login", "/manager", "/agencias-portal", "/clientes"):
        r = site.get(caminho, follow_redirects=False)
        assert (r.status_code, r.headers["location"]) == (307, "/portal"), caminho
    assert "Entrar" in site.get("/portal/entrar").text
    assert site.get("/static/estilo.css").status_code == 200
    r = site.get("/portal/entrar")
    assert r.headers["x-frame-options"] == "DENY" and "noindex" in r.headers["x-robots-tag"]
    # no endereço do MVO, as duas coisas abrem
    mvo = TestClient(app, base_url="https://mvo.mundialviagens.com")
    assert mvo.get("/login").status_code == 200 and mvo.get("/portal/entrar").status_code == 200


def test_busca_companhia_por_companhia_pela_pagina(db, falso):
    """Com script, a página pede o plano e roda uma companhia de cada vez, mostrando o andamento."""
    site, admin = _navegador(), _admin()
    _cadastrar(site)
    conta, _ = _aprovar(db, admin)
    tela = site.get("/portal/voos").text
    for texto in ("Passagens", "Desmarcar todas", "Ida e volta", "Somente ida", "Cidade, estado ou aeroporto",
                  "Classe de voo", 'data-cor="gol"', "American Airlines", "pi-trocar", "data-andamento"):
        assert texto in tela, texto
    assert "✈" not in tela
    fetch = {"x-requested-with": "fetch"}
    dados = {"origem": "FOR", "destino": "GRU", "data_ida": IDA.isoformat(), "data_volta": VOLTA.isoformat(),
             "tipo": "ida_volta", "passageiros": "1", "cabine": "economy", "programa": ["Smiles", "Latam", "AA"]}
    plano = site.post("/portal/voos/buscar", data=dados, headers=fetch).json()
    assert [(e["sentido"], e["companhia"], e["estado"]) for e in plano["etapas"]] == [
        ("ida", "LATAM", "esperando"), ("ida", "GOL", "esperando"), ("ida", "American Airlines", "esperando"),
        ("volta", "LATAM", "esperando"), ("volta", "GOL", "esperando"), ("volta", "American Airlines", "esperando")]
    assert plano["resultado"] == f"/portal/voos?b={plano['id']}&novo=1"
    assert falso.pedidos == []   # planejar não gasta nada

    respostas = [site.post(f"/portal/voos/{plano['id']}/etapa/{i}", headers=fetch).json() for i in range(6)]
    assert [r["estado"] for r in respostas] == ["ok", "ok", "vazio", "ok", "ok", "vazio"]
    assert respostas[1]["voos"] == 1 and respostas[1]["menor"] == 489.92 and respostas[1]["companhia"] == "GOL"
    # cada etapa roda uma vez só: pedir de novo não consulta nem gasta
    antes = len(falso.pedidos)
    assert site.post(f"/portal/voos/{plano['id']}/etapa/1", headers=fetch).json()["estado"] == "ok"
    assert len(falso.pedidos) == antes and db.query(BuscaPortal).one().creditos == 4
    assert site.post(f"/portal/voos/{plano['id']}/etapa/9", headers=fetch).status_code == 400

    # cada companhia devolve os cartões dos voos dela, para a página mostrar enquanto as outras buscam
    assert 'data-chave="Smiles|G3 1612|08:15"' in respostas[1]["html"] and "R$ 489,92" in respostas[1]["html"]
    assert respostas[2]["html"] == "" and 'data-sentido="volta"' in respostas[4]["html"]
    assert 'data-preco=""' in respostas[0]["html"] and "sob consulta" in respostas[0]["html"]   # LATAM sem preço na lista
    assert "custo" not in respostas[1]["html"].lower() and "lucro" not in respostas[1]["html"].lower()

    tela = site.get(plano["endereco"]).text   # recarregar a página mostra tudo de novo
    assert "Alterar busca" in tela and "data-busca hidden" in tela   # a busca fica recolhida embaixo do resumo
    assert "Fortaleza (FOR)" in tela and "São Paulo (GRU)" in tela and VOLTA.strftime("%d/%m/%Y") in tela
    assert "desde <b>R$ 489,92</b>" in tela and 'alt="American Airlines"' in tela and "/static/companhias/aa.png" in tela and "Sem voo nesta data" in tela
    assert tela.count('name="escolha-ida"') == 2 and tela.count('name="escolha-volta"') == 2
    assert "Preço por pessoa" in tela and "Conexões" in tela and "Horário de saída" in tela and "Valor total" in tela

    # outra agência não roda as etapas nem vê a busca; sem login, nada
    outra = _navegador()
    _cadastrar(outra, email="beto@outra.com", cnpj=CNPJ2, nome="Outra Agência")
    _aprovar(db, admin, email="beto@outra.com")
    assert outra.post(f"/portal/voos/{plano['id']}/etapa/0", headers=fetch).status_code == 404
    assert _navegador().post(f"/portal/voos/{plano['id']}/etapa/0", headers=fetch).status_code == 401
    # recusa no plano vem como recado para a tela
    r = site.post("/portal/voos/buscar", data={**dados, "destino": "XX"}, headers=fetch)
    assert r.status_code == 400 and "Não achei o aeroporto" in r.json()["erro"]
    r = site.post("/portal/voos/buscar", data={**dados, "destino": "REC"}, headers=fetch)
    assert r.status_code == 200


def test_tap_fica_de_fora_em_voo_nacional(db, falso):
    site, admin = _navegador(), _admin()
    _cadastrar(site)
    _aprovar(db, admin)
    fetch = {"x-requested-with": "fetch"}
    dados = {"data_ida": IDA.isoformat(), "tipo": "ida", "passageiros": "1", "cabine": "economy"}
    plano = site.post("/portal/voos/buscar", headers=fetch,
                      data={**dados, "origem": "FOR", "destino": "GRU", "programa": ["Smiles", "TAP"]}).json()
    assert [e["programa"] for e in plano["etapas"]] == ["Smiles"]          # nacional: sem a TAP
    assert [c["companhia"] for c in plano["companhias"]] == ["GOL"]
    r = site.post("/portal/voos/buscar", headers=fetch, data={**dados, "origem": "FOR", "destino": "GRU", "programa": ["TAP"]})
    assert r.status_code == 400 and "A TAP não faz voos dentro do Brasil" in r.json()["erro"]
    plano = site.post("/portal/voos/buscar", headers=fetch,
                      data={**dados, "origem": "FOR", "destino": "LIS", "programa": ["Smiles", "TAP"]}).json()
    assert [e["programa"] for e in plano["etapas"]] == ["Smiles", "TAP"]   # internacional: com a TAP
    tela = site.get("/portal/voos").text
    assert "a TAP fica de fora" in tela and '"FOR"' in tela.split("nacionais:")[1][:900]
    assert "/static/busca-voos.js" in tela and "showPicker" in site.get("/static/busca-voos.js").text   # o calendário abre sozinho
    for cor in ("azul", "latam", "gol", "tap", "aa"):   # as logos que o dono mandou
        assert site.get(f"/static/companhias/{cor}.png").headers["content-type"] == "image/png"
        assert f'src="/static/companhias/{cor}.png' in tela


def test_etapa_nao_roda_duas_vezes(db, falso):
    """As companhias rodam ao mesmo tempo: uma etapa que já está buscando não é buscada de novo."""
    site, admin = _navegador(), _admin()
    _cadastrar(site)
    conta, _ = _aprovar(db, admin)
    plano = site.post("/portal/voos/buscar", headers={"x-requested-with": "fetch"},
                      data={"origem": "FOR", "destino": "GRU", "data_ida": IDA.isoformat(), "tipo": "ida",
                            "programa": ["Smiles", "Latam"]}).json()
    linha = db.get(BuscaPortal, plano["id"])
    assert portal._gravar_etapa(db, linha, 0, {"estado": "buscando"}, so_se="esperando")
    assert not portal._gravar_etapa(db, linha, 0, {"estado": "buscando"}, so_se="esperando")   # já reservada
    assert portal.rodar_etapa(db, conta, linha, 0)["estado"] == "buscando" and falso.pedidos == []
    assert portal.rodar_etapa(db, conta, linha, 1)["estado"] == "ok" and len(falso.pedidos) == 1
    db.expire_all()
    assert [e["estado"] for e in portal.etapas_publicas(db.get(BuscaPortal, plano["id"]))] == ["buscando", "ok"]
