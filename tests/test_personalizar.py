"""Personalizar o MVO (14/12): blocos da Fila de envio com largura, itens de outro sistema no menu e a Aparência."""
import re

from fastapi.testclient import TestClient

from app import aparencia, menu
from app.main import app
from app.models import Usuario
from app.servicos import gerar_hash_senha


def _entrar(login="admin", senha="admin123") -> TestClient:
    site = TestClient(app)
    site.__enter__()
    assert site.post("/login", data={"login": login, "senha": senha}).status_code == 200
    return site


def _menu(html: str) -> list[str]:
    inicio = html.index('<nav class="menu"')
    trecho = html[inicio:html.index("</nav>", inicio)]
    return [s for s in re.findall(r'<span class="menu-texto">([^<]*)</span>', trecho)]


def _blocos_da_fila(html: str) -> list[str]:
    inicio = html.index('data-blocos="fila"')
    return [b + (" metade" if "bloco-metade" in c else "") + (" oculto" if o else "")
            for c, b, o in re.findall(r'<div class="bloco([^"]*)" data-bloco="([a-z_]+)"[^>]*?( data-oculto hidden)?>', html[inicio:])]


def _modulo(html: str) -> str:
    return re.search(r'<nav class="modulos".*?class="ativo"[^>]*>([^<]+)</a>', html, re.S).group(1)


def test_fila_de_envio_em_blocos_com_largura(db, monkeypatch):
    adm = _entrar()
    try:
        tela = adm.get("/").text
        assert _blocos_da_fila(tela) == ["buscas", "voemilhas metade", "hoteis metade", "numeros", "lista"]
        assert 'data-organizar-blocos="fila"' in tela and "blocos-rodape" not in tela   # o botão fica no topo
        # lista primeiro, Buscar e Números lado a lado (metade), sem a última leitura escondida
        r = adm.post("/blocos", data={"pagina": "fila", "ordem": ["lista", "buscas", "numeros", "voemilhas"],
                                      "metade": ["buscas", "numeros", "inventado"]})
        assert r.json() == {"ok": True}
        tela = adm.get("/").text
        assert _blocos_da_fila(tela)[0] == "lista" and "numeros metade" in _blocos_da_fila(tela)
        assert 'class="numeros"' in tela and "Fila de envio" in tela
        # esconder a lista e o Buscar também vale; esconder tudo, não
        assert adm.post("/blocos", data={"pagina": "fila", "ordem": ["lista", "buscas", "numeros", "voemilhas"],
                                         "oculto": ["lista", "buscas", "numeros", "voemilhas", "hoteis"]}).status_code == 400
        assert "voemilhas" in _blocos_da_fila(adm.get("/").text)          # a escolha da conta vale (inteira)
        adm.post("/blocos/padrao", data={"pagina": "fila"})
        assert _blocos_da_fila(adm.get("/").text) == ["buscas", "voemilhas metade", "hoteis metade", "numeros", "lista"]
    finally:
        adm.__exit__(None, None, None)

    # quem não vê nenhuma busca (Atendente, sem fonte ligada): o bloco Buscar não ocupa lugar
    from app import painel_buscas
    for campo in ("serpapi_key", "telegram_api_id", "site_firebase_projeto"):
        monkeypatch.setattr(painel_buscas.settings, campo, "")
    db.add(Usuario(nome="Atendente", login="atendente", senha_hash=gerar_hash_senha("senha123"), papel="atendente"))
    db.commit()
    at = _entrar("atendente", "senha123")
    try:
        assert _blocos_da_fila(at.get("/").text) == ["numeros", "lista"]
    finally:
        at.__exit__(None, None, None)


def test_trazer_item_do_manager_para_o_menu_do_alertas(db):
    adm = _entrar()
    try:
        # o que o Alertas já tem (Hotéis, Propostas…) não aparece para trazer
        trazer = [x["chave"] for x in menu.para_trazer("alertas", db.query(Usuario).filter_by(login="admin").one(),
                                                        __import__("app.permissoes", fromlist=["pode"]).pode, {})]
        assert "manager:emissoes" in trazer and "manager:hoteis" not in trazer and "manager:propostas" not in trazer
        tela = adm.post("/menu/trazer", data={"modulo": "alertas", "item": "manager:emissoes"}).text
        assert "“Emissões” (Manager) entrou no fim do menu do Alertas" in tela
        # na tela em colunas, Emissões está na coluna do Alertas (com o id global de onde ela vem)
        coluna = tela[tela.index('data-coluna="alertas"'):tela.index('data-coluna="manager"')]
        assert 'data-chave="manager:emissoes"' in coluna and 'data-casa="manager"' in coluna
        assert "Emissões" in _menu(adm.get("/").text)
        # abrir Emissões a partir do Alertas: o menu ao lado continua o do Alertas
        tela = adm.get("/emissoes").text
        assert _modulo(tela) == "Alertas" and "Emissões" in _menu(tela) and "Fila de envio" in _menu(tela)
        # o "Manager" lá em cima continua levando ao Manager
        assert _modulo(adm.get("/manager").text) == "Manager"
        assert _modulo(adm.get("/emissoes").text) == "Manager"      # no Manager, Emissões é do Manager
        assert _modulo(adm.get("/").text) == "Alertas"
        # item que não existe ou de quem não pode: nada muda
        assert "Escolha um item da lista." in adm.post("/menu/trazer", data={"modulo": "alertas", "item": "manager:nada"}).text
        # esconder o item trazido e salvar tira ele do menu do Alertas
        u = db.query(Usuario).filter_by(login="admin").one()
        db.refresh(u)
        ordem = menu.preferencias(u)["alertas"]["ordem"]
        visiveis = [x for x in ordem if not x.startswith("@") and x != "manager:emissoes"]
        adm.post("/menu", data={"modulo": "alertas", "ordem": ordem, "visivel": visiveis})
        db.refresh(u)
        assert "manager:emissoes" not in menu.preferencias(u)["alertas"]["ordem"]
        assert "Emissões" not in _menu(adm.get("/").text)
    finally:
        adm.__exit__(None, None, None)

    # o Atendente (sem o Manager) não pode trazer nada do Manager
    if not db.query(Usuario).filter_by(login="atendente").first():
        db.add(Usuario(nome="Atendente", login="atendente", senha_hash=gerar_hash_senha("senha123"), papel="atendente"))
        db.commit()
    at = _entrar("atendente", "senha123")
    try:
        assert "manager:" not in at.get("/menu?modulo=alertas").text
        at.post("/menu/trazer", data={"modulo": "alertas", "item": "manager:emissoes"})
        assert "Emissões" not in _menu(at.get("/").text)
    finally:
        at.__exit__(None, None, None)


def test_aparencia_cor_e_letra_por_conta(db):
    db.add(Usuario(nome="Gestora", login="gestora", senha_hash=gerar_hash_senha("senha123"), papel="gestor"))
    db.commit()
    adm, gestora = _entrar(), _entrar("gestora", "senha123")
    try:
        tela = adm.get("/aparencia").text
        assert '<html lang="pt-BR" data-cor="azul" data-letra="normal">' in tela
        assert 'href="/aparencia"' in adm.get("/").text   # atalho no rodapé do menu
        for cor in aparencia.CORES:
            assert f'value="{cor}"' in tela
        tela = adm.post("/aparencia", data={"cor": "verde", "letra": "maior"}).text
        assert "Aparência salva" in tela and 'data-cor="verde" data-letra="maior"' in tela
        assert 'data-cor="verde"' in adm.get("/manager").text          # vale em todas as páginas
        assert 'data-cor="azul"' in gestora.get("/").text              # só para a conta dela
        assert "Escolha uma cor" in adm.post("/aparencia", data={"cor": "rosa-choque", "letra": "maior"}).text
        assert 'data-cor="verde"' in adm.get("/").text
        adm.post("/aparencia", data={"cor": "azul", "letra": "normal"})
        u = db.query(Usuario).filter_by(login="admin").one()
        db.refresh(u)
        assert u.aparencia is None
        u.aparencia = "{quebrado"
        db.commit()
        assert aparencia.da_conta(u) == {"cor": "azul", "letra": "normal"}
        # página pública (sem conta) continua normal
        assert 'data-cor="azul"' in TestClient(app).get("/login").text
    finally:
        adm.__exit__(None, None, None)
        gestora.__exit__(None, None, None)


def test_menu_em_colunas_arrastar_de_um_sistema_para_outro(db):
    adm = _entrar()
    try:
        tela = adm.get("/menu").text
        assert all(f'data-coluna="{m}"' in tela for m in ("alertas", "manager", "crm"))
        assert 'data-chave="alertas:fila"' in tela and 'data-chave="manager:emissoes"' in tela and 'data-chave="@alertas"' in tela
        u = db.query(Usuario).filter_by(login="admin").one()
        from app.permissoes import pode

        colunas = {c["modulo"]: c for c in menu.colunas(u, ["alertas", "manager", "crm"], pode, {})}
        ordem = {m: [l["id"] if l["tipo"] == "secao" else l["global"] for l in c["linhas"]] for m, c in colunas.items()}
        # Emissões sai do Manager e entra no Alertas, logo depois da Fila de envio; Grupos do WhatsApp escondido
        ordem["manager"].remove("manager:emissoes")
        ordem["alertas"].insert(ordem["alertas"].index("alertas:fila") + 1, "manager:emissoes")
        dados = {}
        for m, lista in ordem.items():
            dados[f"ordem_{m}"] = lista
            dados[f"visivel_{m}"] = [x for x in lista if not x.startswith("@") and x != "alertas:whatsapp"]
        assert "Menu organizado." in adm.post("/menu/colunas", data=dados).text
        alertas = _menu(adm.get("/").text)
        assert alertas[:2] == ["Fila de envio", "Emissões"] and "Grupos do WhatsApp" not in alertas
        assert "Emissões" not in _menu(adm.get("/manager").text)
        adm.get("/")                                     # estando no Alertas, Emissões abre com o menu do Alertas
        assert _modulo(adm.get("/emissoes").text) == "Alertas"
        # devolver: Emissões volta para o Manager (sem prefixo) e sai do Alertas
        ordem["alertas"].remove("manager:emissoes")
        ordem["manager"].insert(3, "manager:emissoes")
        dados = {f"ordem_{m}": l for m, l in ordem.items()}
        dados.update({f"visivel_{m}": [x for x in l if not x.startswith("@")] for m, l in ordem.items()})
        adm.post("/menu/colunas", data=dados)
        assert "Emissões" in _menu(adm.get("/manager").text) and "Emissões" not in _menu(adm.get("/").text)
        db.refresh(u)
        assert "emissoes" in menu.preferencias(u)["manager"]["ordem"]
        assert "emissoes" not in menu.preferencias(u)["manager"]["ocultos"]
        # voltar tudo ao de sempre
        assert "Os menus voltaram ao de sempre." in adm.post("/menu/padrao-todos").text
        db.refresh(u)
        assert menu.preferencias(u) == {}
    finally:
        adm.__exit__(None, None, None)


def test_blocos_em_qualquer_tela(db):
    adm = _entrar()
    try:
        tela = adm.get("/manager").text
        assert '<script src="/static/blocos-auto.js' in tela and 'data-pagina="painel"' in tela and "data-blocos-auto" not in tela
        r = adm.post("/blocos", data={"pagina": "auto:painel", "ordem": ["section.cartao~2", "h2", "div.numeros", "<script>"],
                                      "oculto": ["h2"], "metade": ["div.numeros"]})
        assert r.json() == {"ok": True}
        tela = adm.get("/manager").text
        arrumacao = re.search(r'data-blocos-auto="([^"]*)"', tela).group(1)
        assert "section.cartao~2" in arrumacao and "script" not in arrumacao and "div.numeros" in arrumacao
        # outra tela e outra conta não mudam
        assert "data-blocos-auto" not in adm.get("/clientes").text
        # nome de tela estranho não é aceito; esconder tudo, também não
        assert adm.post("/blocos", data={"pagina": "auto:../x", "ordem": ["h2"]}).status_code == 400
        assert adm.post("/blocos", data={"pagina": "auto:clientes", "ordem": ["h2"], "oculto": ["h2"]}).status_code == 400
        adm.post("/blocos/padrao", data={"pagina": "auto:painel"})
        assert "data-blocos-auto" not in adm.get("/manager").text
        # telas com blocos próprios (Fila de envio) continuam com os delas
        assert 'data-blocos="fila"' in adm.get("/").text
    finally:
        adm.__exit__(None, None, None)
