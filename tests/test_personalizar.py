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
        assert _blocos_da_fila(tela) == ["buscas", "numeros", "lista"]
        assert 'data-organizar-blocos="fila"' in tela and "blocos-rodape" not in tela   # o botão fica no topo
        # lista primeiro, Buscar e Números lado a lado (metade), sem a última leitura escondida
        r = adm.post("/blocos", data={"pagina": "fila", "ordem": ["lista", "buscas", "numeros"],
                                      "metade": ["buscas", "numeros", "inventado"]})
        assert r.json() == {"ok": True}
        tela = adm.get("/").text
        assert _blocos_da_fila(tela)[0] == "lista" and "numeros metade" in _blocos_da_fila(tela)
        assert 'class="numeros"' in tela and "Fila de envio" in tela
        # esconder a lista e o Buscar também vale; esconder tudo, não
        assert adm.post("/blocos", data={"pagina": "fila", "ordem": ["lista", "buscas", "numeros"],
                                         "oculto": ["lista", "buscas", "numeros"]}).status_code == 400
        adm.post("/blocos/padrao", data={"pagina": "fila"})
        assert "metade" not in " ".join(_blocos_da_fila(adm.get("/").text))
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
        tela = adm.get("/menu?modulo=alertas").text
        assert "Trazer de outro sistema" in tela and 'value="manager:emissoes"' in tela
        # o que o Alertas já tem (Hotéis, Propostas…) não aparece para trazer
        assert 'value="manager:hoteis"' not in tela and 'value="manager:propostas"' not in tela
        tela = adm.post("/menu/trazer", data={"modulo": "alertas", "item": "manager:emissoes"}).text
        assert "“Emissões” (Manager) entrou no fim do menu do Alertas" in tela
        assert '<span class="etiqueta">do Manager</span>' in tela and 'value="manager:emissoes"' in tela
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
