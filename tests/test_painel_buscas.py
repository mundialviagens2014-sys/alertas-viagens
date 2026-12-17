"""O painel "Buscar" da Fila de envio: quem vê cada busca, o que cada botão faz e a situação que ele mostra."""
import re
from datetime import date, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from app import coleta, painel_buscas
from app import voemilhas as vm
from app.config import settings
from app.main import app
from app.models import Usuario
from app.servicos import gerar_hash_senha

PREFIXO, SEGREDO = "vm_live_a1b2c3d4", "vm_live_a1b2c3d4_segredo_de_teste_que_nunca_viaja"


class VoeMilhas:
    """Só a consulta de saldo do Voe Milhas: responde 500 créditos ou recusa o IP."""

    def __init__(self):
        self.recusar = False

    def cliente(self, **k):
        return httpx.Client(transport=httpx.MockTransport(self), **k)

    def __call__(self, pedido: httpx.Request) -> httpx.Response:
        if self.recusar:
            return httpx.Response(403, json={"success": False, "error": "IP não liberado"})
        return httpx.Response(200, json={"success": True, "account": {"name": "Teste", "credits_balance": 1500,
                                                                      "allowed_ips": ["74.220.49.37"]}})


@pytest.fixture()
def fontes(db, monkeypatch):
    """As três fontes de promoção ligadas, nenhuma leitura feita ainda, e ninguém pergunta o IP na internet."""
    monkeypatch.setattr(settings, "serpapi_key", "teste")
    monkeypatch.setattr(settings, "telegram_api_id", "123")
    monkeypatch.setattr(settings, "site_firebase_projeto", "agencia-teste")
    monkeypatch.setattr(coleta, "ultima_execucao", {})
    monkeypatch.setattr(vm, "_novo_cliente_ip", lambda **k: httpx.Client(
        transport=httpx.MockTransport(lambda pedido: httpx.Response(200, text="74.220.49.37")), **k))
    servidor = VoeMilhas()
    monkeypatch.setattr(vm, "_novo_cliente", servidor.cliente)
    return servidor


def _usuario(db, papel: str) -> Usuario:
    """A conta dessa função (o admin já existe; as outras são criadas na primeira vez)."""
    u = db.query(Usuario).filter_by(login=papel).first()
    if u is None:
        u = Usuario(nome=papel.title(), login=papel, senha_hash=gerar_hash_senha("senha123"), papel=papel)
        db.add(u)
        db.commit()
    return u


def _botoes(db, papel: str) -> dict[str, painel_buscas.Busca]:
    return {b.id: b for g in painel_buscas.da_fila(db, _usuario(db, papel)) for b in g.itens}


def _site(login="admin", senha="admin123") -> TestClient:
    site = TestClient(app)
    site.__enter__()
    assert site.post("/login", data={"login": login, "senha": senha}).status_code == 200
    return site


def test_grupos_e_botoes_de_cada_funcao(db, fontes):
    grupos = painel_buscas.da_fila(db, _usuario(db, "admin"))
    assert [g.titulo for g in grupos] == ["Buscar promoções de passagens", "Buscar hotéis"]
    assert [b.id for b in grupos[0].itens] == ["google_flights", "telegram", "site", "voemilhas"]
    assert [b.id for b in grupos[1].itens] == ["hoteis", "hoteis_milhas"]
    # as três fontes rodam na hora (POST); o Voe Milhas e os hotéis abrem a tela de pesquisa
    b = _botoes(db, "admin")
    assert [(x.acao, x.agora) for x in (b["google_flights"], b["telegram"], b["site"])] == [
        ("/coletar/google_flights", True), ("/coletar/telegram", True), ("/coletar/site", True)]
    assert (b["hoteis"].acao, b["hoteis"].agora) == ("/hoteis", False)
    # sem chave do Voe Milhas: o Administrador é levado para onde se liga; quem não configura nem vê o botão
    assert (b["voemilhas"].acao, b["voemilhas"].situacao, b["voemilhas"].estado) == (
        "/configuracoes/voemilhas", "falta ligar a chave", "aviso")
    assert b["hoteis_milhas"].acao == "/configuracoes/voemilhas"
    assert set(_botoes(db, "emissor")) == {"google_flights", "telegram", "site", "hoteis"}
    assert set(_botoes(db, "gestor")) == {"google_flights", "telegram", "site", "hoteis"}

    # com a chave: Administrador, Gestor e Emissor buscam; o Atendente (só Alertas) não vê o Voe Milhas
    vm.salvar(db, {"prefixo": PREFIXO, "segredo": SEGREDO})
    db.commit()
    for papel in ("admin", "gestor", "emissor"):
        b = _botoes(db, papel)
        assert (b["voemilhas"].acao, b["voemilhas"].agora, b["voemilhas"].estado) == ("/voos", False, "")
        assert (b["hoteis_milhas"].acao, b["hoteis_milhas"].agora) == ("/voos/hoteis", False)
    assert set(_botoes(db, "atendente")) == {"google_flights", "telegram", "site", "hoteis"}

    # só aparece a fonte que está ligada; sem nenhuma, o grupo some
    settings.telegram_api_id = ""
    settings.serpapi_key = ""
    assert set(_botoes(db, "atendente")) == {"site"}
    settings.site_firebase_projeto = ""
    assert painel_buscas.da_fila(db, _usuario(db, "atendente")) == []
    assert [g.titulo for g in painel_buscas.da_fila(db, _usuario(db, "admin"))] == [
        "Buscar promoções de passagens", "Buscar hotéis"]            # o Voe Milhas continua lá


def test_situacao_de_cada_botao(db, fontes):
    hoje, ontem = date.today().strftime("%d/%m"), (date.today() - timedelta(days=1)).strftime("%d/%m")
    # ainda sem leitura nenhuma: o botão diz só o que ele procura
    b = _botoes(db, "admin")
    assert (b["google_flights"].faz, b["google_flights"].situacao) == ("trechos dos clientes", "")
    # leitura de hoje: só a hora; de outro dia: o dia junto; "1 nova" no singular
    coleta.ultima_execucao.update({"google_flights": {"em": f"{hoje} 09:43", "criadas": 2, "matches": 5},
                                   "telegram": {"em": f"{hoje} 09:58", "criadas": 1},
                                   "site": {"em": f"{ontem} 18:02", "criadas": 0}})
    b = _botoes(db, "admin")
    assert [(b[x].situacao, b[x].estado) for x in ("google_flights", "telegram", "site")] == [
        ("09:43 · 2 novas", ""), ("09:58 · 1 nova", ""), (f"{ontem} 18:02 · 0 novas", "")]
    # leitura que falhou e cota do dia usada
    coleta.ultima_execucao.update({"google_flights": {"em": f"{hoje} 10:10", "sem_cota": True},
                                   "telegram": {"em": f"{hoje} 10:12", "erro": "Sessão expirada"}})
    b = _botoes(db, "admin")
    assert (b["google_flights"].situacao, b["google_flights"].estado) == ("10:10 · cota de hoje usada", "aviso")
    assert (b["telegram"].situacao, b["telegram"].estado) == ("10:12 · não concluiu", "erro")

    # Voe Milhas: o saldo aparece depois do primeiro teste que passa
    vm.salvar(db, {"prefixo": PREFIXO, "segredo": SEGREDO})
    db.commit()
    assert _botoes(db, "admin")["voemilhas"].situacao == ""
    vm.consultar_saldo(db)
    assert _botoes(db, "admin")["voemilhas"].situacao == ""   # os créditos não aparecem nos botões (pedido do dono, 15/12)
    # recusa por IP: os dois botões avisam; quem configura vai para Configurações, o Emissor continua na busca
    fontes.recusar = True
    with pytest.raises(vm.FalhaVoeMilhas):
        vm.consultar_saldo(db)
    b = _botoes(db, "admin")
    assert [(b[x].situacao, b[x].estado, b[x].acao) for x in ("voemilhas", "hoteis_milhas")] == [
        ("falta liberar o IP", "aviso", "/configuracoes/voemilhas")] * 2
    b = _botoes(db, "emissor")
    assert (b["voemilhas"].acao, b["hoteis_milhas"].acao, b["voemilhas"].situacao) == (
        "/voos", "/voos/hoteis", "falta liberar o IP")
    assert [x["ip"] for x in vm.ips_de_saida_vistos(vm.configuracao(db))] == ["74.220.49.37"]
    # voltou a responder: o aviso sai
    fontes.recusar = False
    vm.consultar_saldo(db)
    assert (_botoes(db, "admin")["voemilhas"].situacao, _botoes(db, "admin")["voemilhas"].acao) == ("", "/voos")
    # apagar a chave não deixa o aviso antigo para trás
    fontes.recusar = True
    with pytest.raises(vm.FalhaVoeMilhas):
        vm.consultar_saldo(db)
    vm.desconectar(db)
    assert not vm.recusada(vm.configuracao(db))


def test_painel_na_tela_da_fila(db, fontes):
    """Tela inicial no desenho do dono (14/12): fileira de atalhos (Google Flights, Telegram, Site, Hotéis) e o cartão
    do Voe Milhas com a busca de voos ali mesmo."""
    adm = _site()
    try:
        tela = adm.get("/").text
        fileira = tela[tela.index('<section class="atalhos"'):tela.index("</section>", tela.index('<section class="atalhos"'))]
        assert re.findall(r"<b>([^<]+)</b>", fileira) == ["Google Flights", "Telegram", "Site da agência", "Hotéis"]
        for fonte in ("google_flights", "telegram", "site"):
            assert f'<form method="post" action="/coletar/{fonte}"><button class="atalho tom-{fonte}"' in fileira
        assert '<a class="atalho tom-hoteis" href="/hoteis"' in fileira
        assert 'action="/configuracoes/google-flights/nivel"' in tela and 'value="baixo" checked' in tela
        assert "Ler Telegram agora" not in tela and '<a class="btn" href="/promocoes/nova">+ Colar promoção</a>' in tela
        # sem a chave: o cartão do Voe Milhas leva a Configurações e não tem o formulário
        assert "O Voe Milhas ainda não está ligado" in tela and 'name="data_ida"' not in tela
        # os blocos nascem no desenho: Passagens em milhas e Hotéis com meia largura, lado a lado
        assert re.findall(r'<div class="bloco([^"]*)" data-bloco="([a-z_]+)"', tela) == [
            ("", "buscas"), (" bloco-metade", "voemilhas"), (" bloco-metade", "hoteis"), ("", "numeros"), ("", "lista")]

        # com a chave e o saldo: a busca está no cartão, com os créditos, e vai para /voos/buscar
        vm.salvar(db, {"prefixo": PREFIXO, "segredo": SEGREDO})
        db.commit()
        vm.consultar_saldo(db)
        tela = adm.get("/").text
        inicio = tela.index('aria-labelledby="titulo-vm-fila"')
        cartao = tela[inicio:tela.index("</section>", inicio)]
        # o mesmo formulário da tela Buscar voos (logos das companhias); desde 17/12 o resultado aparece na própria Fila
        assert 'method="post" action="/voos/buscar" id="form-voos"' in cartao and 'name="auto"' not in cartao
        assert "rédito" not in cartao and 'src="/static/companhias/gol.png' in cartao
        for campo in ("origem", "destino", "passageiros", "data_ida", "data_volta", "cabine", "para", "tipo"):
            assert f'name="{campo}"' in cartao
        assert 'value="Smiles" checked' in cartao and 'value="TAP" checked' not in cartao
        assert '<option value="B2C" selected' in cartao and 'name="forcar"' in cartao
        assert "naFila: true" in tela and "/static/busca-voos.js" in tela and "soFormulario" not in tela
        # o resultado mora no mesmo bloco: resumo, andamento, companhias, comparativo com a companhia, lista e total
        raiz = tela[tela.index("data-voos-raiz"):tela.index('aria-labelledby="titulo-ht-fila"')]
        for parte in ("data-resumo-busca hidden", "data-andamento hidden", "data-cias", "data-comparativo hidden",
                      "data-corpo hidden", 'data-lista="ida"', "data-total-barra hidden", 'action="/voos/promocao"'):
            assert parte in raiz, parte
        assert raiz.count("data-erro") == 1 and 'comparativo: {url: "/voos/comparativo"' in tela
        # o cartão de hotéis: Em reais ⇄ Em milhas, com as logos da Azul Viagens e da Smiles Viagens
        inicio = tela.index('aria-labelledby="titulo-ht-fila"')
        hoteis = tela[inicio:tela.index("</section>", inicio)]
        assert 'name="moeda" value="reais" checked' in hoteis and 'name="moeda" value="milhas"' in hoteis
        assert 'method="get" action="/hoteis"' in hoteis and 'data-acao-milhas="/voos/hoteis"' in hoteis
        assert 'value="azul" checked' in hoteis and 'value="smiles" checked' in hoteis and "Smiles Viagens" in hoteis
        assert 'name="cidade"' in hoteis and 'name="entrada"' in hoteis and 'name="destino_id"' in hoteis
        assert tela.count('id="lista-aeroportos"') == 1
        # recusa por IP: o cartão avisa
        fontes.recusar = True
        with pytest.raises(vm.FalhaVoeMilhas):
            vm.consultar_saldo(db)
        assert "falta liberar o IP do MVO" in adm.get("/").text
    finally:
        adm.__exit__(None, None, None)

    # o Atendente vê os atalhos, sem o Voe Milhas e sem o seletor de preço
    _usuario(db, "atendente")
    atendente = _site("atendente", "senha123")
    try:
        tela = atendente.get("/").text
        assert 'action="/coletar/telegram"' in tela and 'href="/hoteis"' in tela
        assert 'id="form-voos"' not in tela and 'data-bloco="voemilhas"' not in tela
        # hotéis só em reais: sem a chave Em reais ⇄ Em milhas e sem os provedores do Voe Milhas
        assert "data-busca-hoteis" in tela and 'name="moeda"' not in tela and 'name="provedor"' not in tela
        assert "google-flights/nivel" not in tela
    finally:
        atendente.__exit__(None, None, None)
