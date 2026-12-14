"""Menu lateral: ícones e cada conta organizando o próprio menu (ordem, seções e itens escondidos)."""
import re

from fastapi.testclient import TestClient

from app import menu
from app.main import app
from app.models import Usuario
from app.permissoes import pode
from app.servicos import gerar_hash_senha


def _menu(html: str) -> list[str]:
    """Os títulos de seção (#Título) e os itens (texto) do menu lateral, na ordem da tela."""
    inicio = html.index('<nav class="menu"')
    trecho = html[inicio:html.index("</nav>", inicio)]
    saida = []
    for secao, texto in re.findall(r'class="secao">([^<]*)<|<span class="menu-texto">([^<]*)</span>', trecho):
        saida.append("#" + secao if secao else texto)
    return saida


def _entrar(login, senha):
    site = TestClient(app)
    site.__enter__()
    site.post("/login", data={"login": login, "senha": senha})
    return site


def test_cada_item_do_menu_tem_icone_e_os_icones_existem(db):
    sprite = open("app/templates/_icones_menu.html").read()
    icones = {i.icone for secoes in menu.MENUS.values() for s in secoes for i in s.itens}
    icones |= {"sliders-horizontal", "grip-vertical", "eye", "eye-off", "arrow-up", "arrow-down"}
    assert all(f'id="i-{nome}"' in sprite for nome in icones), [n for n in icones if f'id="i-{n}"' not in sprite]
    with _entrar("admin", "admin123") as adm:
        html = adm.get("/manager").text
        assert '<use href="#i-plane-takeoff"/></svg><span class="menu-texto">Emissões</span>' in html
        assert html.count('class="menu-icone"') >= 20 and 'href="/menu?modulo=manager"' in html


def test_cada_conta_organiza_o_proprio_menu(db):
    db.add(Usuario(nome="Gestora", login="gestora", senha_hash=gerar_hash_senha("senha123"), papel="gestor"))
    db.add(Usuario(nome="Emissor", login="emissor", senha_hash=gerar_hash_senha("senha123"), papel="emissor"))
    db.commit()
    adm, gestora = _entrar("admin", "admin123"), _entrar("gestora", "senha123")
    padrao, padrao_gestora = _menu(adm.get("/manager").text), _menu(gestora.get("/manager").text)
    assert padrao[:4] == ["Início", "#Movimentação", "Pedidos de emissão", "Emissões"]

    # a tela mostra o menu do sistema para organizar, com as seções e os itens
    tela = adm.get("/menu?modulo=manager").text
    assert "Organizar menu" in tela and 'data-chave="@movimentacao"' in tela and 'data-chave="manager:venda_milhas"' in tela

    # Venda de milhas sobe para o topo, Consulta vem antes de Movimentação, Franquias e Contratos somem
    linhas = menu.para_organizar("manager", db.query(Usuario).filter_by(login="admin").one(), pode, {})
    ordem = [l["id"] for l in linhas]
    ordem.remove("venda_milhas")
    ordem.insert(ordem.index("inicio") + 1, "venda_milhas")  # logo depois de "Início"
    i, j = ordem.index("@consulta"), ordem.index("@cadastro")
    consulta = ordem[i:j]
    del ordem[i:j]
    ordem[ordem.index("@movimentacao"):ordem.index("@movimentacao")] = consulta
    visiveis = [l["id"] for l in linhas if l["tipo"] == "item" and l["id"] not in ("franquias", "contratos")]
    r = adm.post("/menu", data={"modulo": "manager", "ordem": ordem, "visivel": visiveis})
    assert r.status_code == 200 and "Menu do Manager organizado" in r.text
    novo = _menu(adm.get("/manager").text)
    assert novo[:7] == ["Início", "Venda de milhas", "#Consulta", "Disponibilidade", "Buscar voos", "Comissões",
                        "#Movimentação"]
    assert "Franquias" not in novo and "Contratos" not in novo and novo.count("Pedidos de emissão") == 1
    assert len(novo) == len(padrao) - 2

    # é só da conta: a gestora continua com o menu de sempre
    assert _menu(gestora.get("/manager").text) == padrao_gestora

    # o escondido aparece na tela de organizar (riscado) para voltar
    assert re.search(r'org-item escondido"[^>]*data-titulo="Franquias"', adm.get("/menu?modulo=manager").text)

    # voltar ao de sempre
    adm.post("/menu/padrao", data={"modulo": "manager"})
    assert _menu(adm.get("/manager").text) == padrao
    for site in (adm, gestora):
        site.__exit__(None, None, None)


def test_permissao_e_itens_novos_valem_mesmo_com_o_menu_organizado(db):
    emissor = Usuario(nome="Emissor", login="emissor", senha_hash="x", papel="emissor")
    # a conta pôs Venda de milhas (sem permissão de custos) no topo e guardou uma ordem antiga, sem "Lançamentos"
    menu.guardar(emissor, "manager", ["@inicio", "venda_milhas", "inicio", "@movimentacao", "pedidos", "emissoes",
                                      "item-que-nao-existe"], ["venda_milhas", "inicio", "pedidos", "emissoes"])
    secoes = menu.montar("manager", emissor, "painel", pode, {}, {})
    titulos = [i["titulo"] for s in secoes for i in s["itens"]]
    assert "Venda de milhas" not in titulos  # sem permissão: nunca aparece
    assert "Comissões" in titulos  # cada pessoa vê a própria meta e as próprias emissões
    assert titulos[:4] == ["Início", "Pedidos de emissão", "Emissões", "Lançamentos"]  # o que faltava, no lugar de sempre
    assert secoes[0]["itens"][0]["ativo"] and "item-que-nao-existe" not in menu.preferencias(emissor)["manager"]["ordem"]
    # uma ordem quebrada (JSON ruim) volta ao menu de sempre
    emissor.menu = "{quebrado"
    assert [s["id"] for s in menu.montar("manager", emissor, "", pode, {}, {})][:2] == ["inicio", "movimentacao"]
