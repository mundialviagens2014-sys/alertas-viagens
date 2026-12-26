"""Disponibilidade (11/12): os quadros de todos os programas, a visão por colaborador, o olho de login e senha e a
emissão que não troca a conta escolhida."""
import pytest
from fastapi.testclient import TestClient

from app.cripto import cifrar
from app.main import app
from app.models import ProgramaMilhas, Usuario
from app.models_mvo import Colaborador, ContaPrograma, Emissao, RegistroAcesso
from app.mvo.contas import disponibilidade, lancar, por_colaborador
from app.servicos import gerar_hash_senha

FETCH = {"X-Requested-With": "fetch"}
CPFS = ["52998224725", "11144477735", "39053344705"]


def _entrar(login, senha="senha123"):
    site = TestClient(app)
    site.__enter__()
    assert site.post("/login", data={"login": login, "senha": senha}).status_code == 200
    return site


@pytest.fixture
def equipe(db):
    for login, papel in (("emissor", "emissor"), ("atendente", "atendente")):
        db.add(Usuario(nome=login.title(), login=login, senha_hash=gerar_hash_senha("senha123"), papel=papel))
    db.commit()
    sites = {"admin": _entrar("admin", "admin123"), "emissor": _entrar("emissor"), "atendente": _entrar("atendente")}
    yield sites
    for s in sites.values():
        s.__exit__(None, None, None)


def _contas(db) -> dict[tuple[str, str], ContaPrograma]:
    """Três pessoas com contas em programas diferentes (a Ana tem Smiles, LATAM e uma Azul zerada)."""
    saldos = {"Ana Souza": {"Smiles": 80_000, "LATAM Pass": 20_000, "Azul Fidelidade": 0},
              "Bia Lima": {"Smiles": 9_000, "Azul Fidelidade": 64_000},
              "Caio Reis": {"LATAM Pass": 150_000}}
    contas = {}
    for (nome, programas), cpf in zip(saldos.items(), CPFS):
        col = Colaborador(nome=nome, cpf=cpf)
        db.add(col)
        for programa, saldo in programas.items():
            if not db.query(ProgramaMilhas).filter_by(nome=programa).first():
                db.add(ProgramaMilhas(nome=programa, personalizado=True))
            conta = ContaPrograma(colaborador=col, programa=programa)
            if (nome, programa) != ("Bia Lima", "Smiles"):  # a Smiles da Bia fica sem login salvo
                conta.login_cripto, conta.senha_cripto = cifrar(f"{nome.split()[0].lower()}@exemplo.com"), cifrar("Segredo#1")
            db.add(conta)
            db.flush()
            if saldo:
                lancar(db, conta, "compra", saldo, preco_milheiro=20)
            contas[(nome, programa)] = conta
    db.commit()
    return contas


def test_por_colaborador_junta_os_programas_de_cada_pessoa(db):
    contas = _contas(db)
    programas, pessoas = por_colaborador(db, disponibilidade(db, incluir_zeradas=False, incluir_negativas=True))
    # colunas: do programa com mais pontos para o com menos; linhas: quem tem mais pontos primeiro
    assert programas == ["LATAM Pass", "Smiles", "Azul Fidelidade"]
    assert [(p.colaborador.nome, p.total) for p in pessoas] == [("Caio Reis", 150_000), ("Ana Souza", 100_000), ("Bia Lima", 73_000)]
    ana = pessoas[1]
    # a conta zerada da Ana também aparece (é para ver tudo o que a pessoa tem), com o que ela tem em cada programa
    assert {p: [c.id for c in cs] for p, cs in ana.contas.items()} == {
        "Smiles": [contas[("Ana Souza", "Smiles")].id], "LATAM Pass": [contas[("Ana Souza", "LATAM Pass")].id],
        "Azul Fidelidade": [contas[("Ana Souza", "Azul Fidelidade")].id]}
    assert (ana.disponivel("Smiles"), ana.disponivel("Azul Fidelidade"), ana.disponivel("TAP")) == (80_000, 0, 0)
    # ordenar por um programa (quem não tem conta nele vai para o fim) e pelo nome
    def ordem(por):
        return [p.colaborador.nome for p in por_colaborador(db, disponibilidade(db, incluir_zeradas=False), por=por)[1]]

    assert ordem("Azul Fidelidade") == ["Bia Lima", "Ana Souza", "Caio Reis"]
    assert ordem("Smiles") == ["Ana Souza", "Bia Lima", "Caio Reis"]
    assert ordem("nome") == ["Ana Souza", "Bia Lima", "Caio Reis"]
    assert por_colaborador(db, []) == ([], [])


def test_disponibilidade_por_conta_e_por_colaborador(db, equipe):
    contas = _contas(db)
    adm = equipe["admin"]
    ana_azul, ana_smiles, bia_smiles = contas[("Ana Souza", "Azul Fidelidade")], contas[("Ana Souza", "Smiles")], contas[("Bia Lima", "Smiles")]

    # por conta (a de sempre): uma conta por linha, com o olho ao lado do Emitir
    tela = adm.get("/disponibilidade").text
    assert 'class="tabela disp-matriz' not in tela and "Por colaborador</a>" in tela
    assert f'data-olho="/contas/{ana_smiles.id}/credenciais"' in tela and 'data-olho-titulo="Ana Souza · Smiles"' in tela
    assert tela.count("button type=\"button\" class=\"olho\"") == 4  # as 5 contas com saldo, menos a sem login
    assert tela.count('class="olho sem-login"') == 1 and "Nenhum login salvo nesta conta" in tela
    assert "<b>5</b> contas" in tela and "<b>323.000</b> pontos disponíveis" in tela

    # por colaborador: uma pessoa por linha, o total e um programa por coluna; o número leva para a emissão da conta
    tela = adm.get("/disponibilidade?ver=colaborador").text
    assert 'class="tabela disp-matriz com-olho"' in tela
    assert "<b>3</b> colaboradores · <b>5</b> contas" in tela
    cabeca = tela[tela.index("<thead>"):tela.index("</thead>")]
    assert cabeca.index("Colaborador") < cabeca.index("Total") < cabeca.index("LATAM Pass") < cabeca.index("Smiles") < cabeca.index("Azul Fidelidade")
    assert f'<a href="/emissoes/nova?conta={ana_smiles.id}" title="Emitir com os pontos Smiles de Ana Souza">80.000</a>' in tela
    assert f'data-olho="/contas/{ana_smiles.id}/credenciais"' in tela
    # a conta zerada da Ana aparece apagada (fora do filtro) e também dá para emitir e ver o login por ela
    assert f'/emissoes/nova?conta={ana_azul.id}" title="Emitir com os pontos Azul Fidelidade de Ana Souza">0</a>' in tela
    assert tela.count('class="disp-celula fora"') == 1
    assert f'data-olho="/contas/{ana_azul.id}/credenciais"' in tela
    # a Smiles da Bia não tem login salvo: sem botão, só o lugar dele (para os números ficarem alinhados)
    assert f'data-olho="/contas/{bia_smiles.id}/credenciais"' not in tela and 'class="olho vaga"' in tela
    assert tela.index("Caio Reis") < tela.index("Ana Souza</b>") < tela.index("Bia Lima")

    # a tela abre do jeito usado por último neste aparelho; "Por conta" volta
    assert 'class="tabela disp-matriz' in adm.get("/disponibilidade").text
    assert 'class="tabela disp-matriz' not in adm.get("/disponibilidade?ver=conta").text
    assert 'class="tabela disp-matriz' not in adm.get("/disponibilidade").text
    assert 'class="tabela disp-matriz' not in adm.get("/disponibilidade?ver=qualquer").text

    # filtros e ordem na visão por colaborador
    tela = adm.get("/disponibilidade?ver=colaborador&pontos=50").text   # em mil: contas com 50.000 ou mais
    assert "<b>3</b> colaboradores · <b>3</b> contas" in tela
    assert tela.count('class="disp-celula fora"') == 3   # LATAM e Azul da Ana e Smiles da Bia ficam apagadas
    tela = adm.get("/disponibilidade?ver=colaborador&por=Azul+Fidelidade").text
    assert tela.index("Bia Lima") < tela.index("Ana Souza</b>") < tela.index("Caio Reis")
    assert 'name="por" value="Azul Fidelidade"' in tela and 'name="ordem"' not in tela
    tela = adm.get("/disponibilidade?ver=colaborador&q=Bia").text
    assert "<b>1</b> colaborador ·" in tela and "Ana Souza</b>" not in tela
    # a planilha continua saindo uma conta por linha
    planilha = adm.get("/disponibilidade?ver=colaborador&formato=csv").text
    assert "Ana Souza" in planilha and "LATAM Pass" in planilha and planilha.count("\n") >= 5

    # o Emissor também vê o olho (tem a permissão de senhas); o Atendente não entra no Manager
    assert f'data-olho="/contas/{ana_smiles.id}/credenciais"' in equipe["emissor"].get("/disponibilidade?ver=colaborador").text
    assert equipe["atendente"].get("/disponibilidade").status_code == 403


def test_olho_mostra_login_e_senha_e_fica_registrado(db, equipe):
    contas = _contas(db)
    conta = contas[("Ana Souza", "Smiles")]
    r = equipe["emissor"].post(f"/contas/{conta.id}/credenciais", headers=FETCH)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert (r.json()["login"], r.json()["senha"]) == ("ana@exemplo.com", "Segredo#1")
    registro = db.query(RegistroAcesso).filter_by(acao="ver_credenciais").one()
    assert registro.alvo == f"conta:{conta.id}" and registro.usuario_nome == "Emissor"
    assert equipe["atendente"].post(f"/contas/{conta.id}/credenciais", headers=FETCH).status_code == 403


def test_quadros_do_topo_mostram_todos_os_programas(db, equipe):
    col = Colaborador(nome="Ana Souza", cpf=CPFS[0])
    db.add(col)
    programas = ["Smiles", "LATAM Pass", "Azul Fidelidade", "TAP Miles&Go", "ACCOR", "Iberia Plus", "Livelo", "Esfera", "Zerado"]
    for i, programa in enumerate(programas):
        if not db.query(ProgramaMilhas).filter_by(nome=programa).first():
            db.add(ProgramaMilhas(nome=programa, personalizado=True))
        conta = ContaPrograma(colaborador=col, programa=programa)
        db.add(conta)
        db.flush()
        if programa != "Zerado":
            lancar(db, conta, "compra", (9 - i) * 10_000, preco_milheiro=20)
    db.commit()
    tela = equipe["admin"].get("/disponibilidade").text
    quadros = tela[tela.index('<div class="numeros'):tela.index('<form class="filtros')]
    # antes só os 6 maiores apareciam: agora os 8 com pontos (o programa zerado não ganha quadro), em 4 + 4
    assert quadros.count('class="numero ') == 8 and 'style="--por-fileira: 4"' in quadros
    for programa in programas[:-1]:
        assert f"{programa.replace('&', '&amp;')} · 1 conta(s) com saldo" in quadros
    assert "Zerado" not in quadros
    assert "<b>90.000</b>" in quadros and "<b>20.000</b>" in quadros   # do maior (Smiles) ao menor (Esfera)


def test_emissao_diz_de_quem_e_de_qual_programa_sairam_os_pontos(db, equipe):
    contas = _contas(db)
    azul = contas[("Bia Lima", "Azul Fidelidade")]
    adm = equipe["admin"]
    # a conta já vem escolhida; embaixo do campo, o programa aparece em destaque (escolha.js) e o nome continua copiável
    form = adm.get(f"/emissoes/nova?conta={azul.id}").text
    assert f'<option value="{azul.id}" data-programa="Azul Fidelidade"' in form and 'data-nome="Bia Lima"' in form
    assert form[form.index(f'<option value="{azul.id}"'):].split(">")[0].rstrip().endswith("selected")
    # o print não troca a conta que a pessoa escolheu (só a que um print sugeriu e ninguém mexeu)
    assert "atual.value !== contaDoPrint" in form and "A conta não foi trocada" in form
    r = adm.post("/emissoes/nova", data={"forma": "programa_proprio", "conta_id": azul.id, "localizador": "AZL001", "origem": "FOR",
                                         "destino": "GRU", "pontos": "10", "preco_venda": "500",
                                         "passageiro_nome": ["Maria Lima"], "passageiro_cpf": [""]})
    assert "Emissão registrada: 10.000 pontos descontados de Bia Lima (Azul Fidelidade)." in r.text
    emissao = db.query(Emissao).filter_by(localizador="AZL001").one()
    assert (emissao.conta_id, emissao.programa) == (azul.id, "Azul Fidelidade")
    db.expire_all()
    assert db.get(ContaPrograma, azul.id).saldo == 54_000
    assert db.get(ContaPrograma, contas[("Bia Lima", "Smiles")].id).saldo == 9_000   # a outra conta dela não mexe


def test_sugestao_b2b_nos_quadros_do_topo(db, equipe):
    """Mínimo, médio e ideal por milheiro: porcentagem em cima do custo médio do programa (26/12/2026)."""
    from app.mvo import sugestao_b2b as b2b
    from app.mvo.contas import ErroMVO

    _contas(db)                                             # tudo comprado a R$ 20,00 o milheiro
    admin, emissor = equipe["admin"], equipe["emissor"]
    tela = admin.get("/disponibilidade").text
    assert "Sugestão B2B / mil" not in tela and "ainda sem porcentagens" in tela and 'name="geral_min"' in tela
    assert 'id="sugestao-b2b"' not in emissor.get("/disponibilidade").text           # as porcentagens são de quem vê custos
    base = {"programa": ["Smiles", "LATAM Pass", "Azul Fidelidade"]}
    r = admin.post("/disponibilidade/sugestao-b2b", data={**base, "geral_min": "10", "geral_med": "20", "geral_ideal": "30",
                                                          "p1_min": "5", "p1_med": "7,5", "p1_ideal": "12"})
    assert "Sugestão B2B salva" in r.text
    assert b2b.regras(db) == {"geral": (10.0, 20.0, 30.0), "programas": {"LATAM Pass": (5.0, 7.5, 12.0)}}
    for site in (admin, emissor):                           # o emissor vê a sugestão mesmo sem ver o custo
        tela = site.get("/disponibilidade").text
        quadros = tela[tela.index('<div class="numeros'):tela.index('<form class="filtros')]
        assert quadros.count("Sugestão B2B / mil") == 3 and "R$ 22,00" in quadros and "R$ 24,00" in quadros and "R$ 26,00" in quadros
        assert "R$ 21,00" in quadros and "R$ 21,50" in quadros and "R$ 22,40" in quadros       # LATAM: regra própria
    assert "custo médio" not in emissor.get("/disponibilidade").text
    assert emissor.post("/disponibilidade/sugestao-b2b", data={"geral_min": "1", "geral_med": "2", "geral_ideal": "3"}).status_code in (303, 403)
    assert b2b.regras(db)["geral"] == (10.0, 20.0, 30.0)
    # fora de ordem, pela metade ou negativa: não grava e diz o que arrumar
    r = admin.post("/disponibilidade/sugestao-b2b", data={"geral_min": "30", "geral_med": "20", "geral_ideal": "10"})
    assert "o mínimo não pode passar do médio" in r.text and b2b.regras(db)["geral"] == (10.0, 20.0, 30.0)
    with pytest.raises(ErroMVO, match="três porcentagens"):
        b2b.conferir((10, None, 30), "Smiles")
    with pytest.raises(ErroMVO, match="de 0 a 300"):
        b2b.conferir((-1, 5, 10), "Smiles")
    # tudo em branco: a sugestão some dos quadros
    admin.post("/disponibilidade/sugestao-b2b", data=base)
    assert b2b.regras(db) == {"geral": None, "programas": {}} and "Sugestão B2B / mil" not in emissor.get("/disponibilidade").text
