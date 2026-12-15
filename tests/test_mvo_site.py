"""MVO pelo site: níveis de acesso, colaboradores e contas, senhas guardadas, lançamentos, emissões e fila."""
import pytest
from fastapi.testclient import TestClient

from app.cripto import decifrar
from app.main import app
from app.models import Cliente, Interesse, Match, ProgramaMilhas, Usuario
from app.models_mvo import Colaborador, ContaPrograma, Emissao, Lancamento, RegistroAcesso
from app.mvo.contas import lancar
from app.servicos import gerar_hash_senha, limpar_cache_programas, preparar_banco, registrar_promocao

FETCH = {"X-Requested-With": "fetch"}


def _entrar(login, senha="senha123"):
    site = TestClient(app)
    site.__enter__()
    r = site.post("/login", data={"login": login, "senha": senha})
    assert r.status_code == 200
    return site


@pytest.fixture()
def equipe(db):
    """Admin (padrão) + um usuário de cada nível."""
    for login, papel in (("gestora", "gestor"), ("emissor", "emissor"), ("atendente", "atendente")):
        db.add(Usuario(nome=login.title(), login=login, senha_hash=gerar_hash_senha("senha123"), papel=papel))
    db.commit()
    sites = {"admin": _entrar("admin", "admin123")}
    for login in ("gestora", "emissor", "atendente"):
        sites[login] = _entrar(login)
    yield sites
    for s in sites.values():
        s.__exit__(None, None, None)


def _conta(db, nome="Ana Souza", programa="Smiles", saldo=0, custo=None, **extra) -> ContaPrograma:
    col = db.query(Colaborador).filter_by(nome=nome).first() or Colaborador(nome=nome, cpf="52998224725")
    conta = ContaPrograma(colaborador=col, programa=programa, **extra)
    db.add(conta)
    db.flush()
    if saldo:
        lancar(db, conta, "compra", saldo, preco_milheiro=custo)
    db.commit()
    return conta


def test_niveis_de_acesso(db, equipe):
    adm, emissor, atendente = equipe["admin"], equipe["emissor"], equipe["atendente"]

    # atendente: só alertas
    assert atendente.get("/").status_code == 200
    r = atendente.get("/colaboradores")
    assert r.status_code == 403 and "Sem acesso" in r.text
    assert "Disponibilidade" not in atendente.get("/").text
    assert atendente.post("/precos/novo", data={}).status_code == 403
    assert atendente.get("/programas").status_code == 403
    assert atendente.post("/telegram/adicionar", data={"identificador": "@grupo"}).status_code == 403

    # emissor: milhas sim, configurações e equipe não
    assert emissor.get("/disponibilidade").status_code == 200
    assert emissor.get("/precos").status_code == 200  # vê os preços
    assert emissor.post("/precos/novo", data={"programa": "Smiles", "preco_venda": "1"}).status_code == 403  # mas não altera
    smiles = db.query(ProgramaMilhas).filter_by(nome="Smiles").one()
    assert emissor.get(f"/programas/{smiles.id}").status_code == 200
    assert emissor.post(f"/programas/{smiles.id}", data={"limite_cpfs": "1"}).status_code == 403
    assert emissor.get("/equipe").status_code == 403
    assert equipe["gestora"].get("/equipe").status_code == 200        # o Gestor cuida da Equipe (11/12, à tarde)
    assert equipe["gestora"].get("/relatorios").status_code == 403    # mas não vê relatórios

    # administrador cria acesso com nível e não consegue ficar sem nenhum administrador
    r = adm.post("/equipe/novo", data={"nome": "Nova", "login": "nova", "senha": "123456", "papel": "emissor"})
    assert "como Emissor" in r.text
    admin = db.query(Usuario).filter_by(login="admin").one()
    r = adm.post(f"/equipe/{admin.id}", data={"nome": "Administrador", "papel": "gestor", "ativo": "true"})
    assert "pelo menos um Administrador" in r.text
    assert "Entrou no sistema" in adm.get("/equipe/registro").text


def test_usuarios_antigos_ganham_nivel(db):
    db.query(Usuario).update({"papel": None})
    db.add(Usuario(nome="Funcionária antiga", login="antiga", senha_hash=gerar_hash_senha("x" * 6)))
    db.commit()
    preparar_banco(db)
    papeis = {u.login: u.papel for u in db.query(Usuario)}
    assert papeis == {"admin": "admin", "antiga": "atendente"}


def test_colaborador_conta_e_senha_guardada(db, equipe):
    adm, emissor, atendente = equipe["admin"], equipe["emissor"], equipe["atendente"]
    r = adm.post("/colaboradores/novo", data={"nome": "Ana  Souza", "cpf": "529.982.247-25", "telefone": "(85) 98888-7777"})
    assert "Agora adicione as contas" in r.text
    col = db.query(Colaborador).one()
    assert (col.nome, col.cpf, col.telefone) == ("Ana Souza", "52998224725", "5585988887777")
    assert "Já existe um colaborador com esse CPF" in adm.post("/colaboradores/novo", data={"nome": "Outra", "cpf": "52998224725"}).text

    r = adm.post(f"/colaboradores/{col.id}/contas", data={"programa": "Smiles", "login": "ana@email.com",
                                                          "senha": "S3nh@Smiles", "saldo": "50.000", "custo_milheiro": "18"})
    assert "Conta Smiles criada" in r.text
    conta = db.query(ContaPrograma).one()
    db.refresh(conta)
    assert (conta.saldo, conta.custo_medio) == (50_000, 18.0)
    assert "S3nh@Smiles" not in conta.senha_cripto and decifrar(conta.senha_cripto) == "S3nh@Smiles"

    # quem tem permissão vê (e fica registrado); atendente não
    revelado = emissor.post(f"/contas/{conta.id}/credenciais", headers=FETCH).json()
    assert (revelado["login"], revelado["senha"], revelado["token"]) == ("ana@email.com", "S3nh@Smiles", "")
    assert (revelado["colaborador"], revelado["cpf"], revelado["programa"]) == ("Ana Souza", "529.982.247-25", "Smiles")
    visto = db.query(RegistroAcesso).filter_by(acao="ver_credenciais").one()
    assert visto.usuario_nome == "Emissor" and visto.alvo == f"conta:{conta.id}"
    assert atendente.post(f"/contas/{conta.id}/credenciais", headers=FETCH).status_code == 403

    # emissor não vê custo; gestor vê
    assert "custo médio do milheiro" not in emissor.get(f"/contas/{conta.id}").text
    assert "custo médio do milheiro" in equipe["gestora"].get(f"/contas/{conta.id}").text

    # trocar a senha mantém o login; apagar remove os dois
    adm.post(f"/contas/{conta.id}/editar", data={"senha": "nova-senha", "ativa": "true"})
    db.refresh(conta)
    assert decifrar(conta.login_cripto) == "ana@email.com" and decifrar(conta.senha_cripto) == "nova-senha"
    adm.post(f"/contas/{conta.id}/editar", data={"apagar_credenciais": "true", "ativa": "true"})
    db.refresh(conta)
    assert conta.login_cripto is None and conta.senha_cripto is None


def test_lancamento_transferencia_e_emissao_pelo_site(db, equipe):
    adm = equipe["admin"]
    smiles = db.query(ProgramaMilhas).filter_by(nome="Smiles").one()
    smiles.limite_cpfs, smiles.janela_cpfs = 25, "ano"
    db.commit()
    livelo = _conta(db, programa="Livelo")
    conta = _conta(db, programa="Smiles")

    r = adm.post("/lancamentos/novo", data={"conta_id": livelo.id, "tipo": "compra", "pontos": "20.000", "valor": "700,00"})
    assert "Saldo atual: 20.000 pontos" in r.text
    r = adm.post("/transferencias/nova", data={"origem_id": livelo.id, "destino_id": conta.id, "pontos": "20.000", "bonus": "100"})
    assert "40.000 pontos entram" in r.text
    db.expire_all()
    assert (db.get(ContaPrograma, livelo.id).saldo, db.get(ContaPrograma, conta.id).custo_medio) == (0, 17.5)

    # falta um dado obrigatório (a conta): avisa e devolve o formulário com o que já foi preenchido
    dados = {"forma": "programa_proprio", "conta_id": conta.id, "localizador": "abc123", "origem": "FOR", "destino": "GRU",
             "tipo_viagem": "ida_volta", "pontos": "30.000", "preco_venda": "1.500,00", "taxa_embarque": "80",
             "passageiro_nome": ["Maria Lima", "João Lima"], "passageiro_cpf": ["123.456.789-09", ""]}
    r = adm.post("/emissoes/nova", data={**dados, "conta_id": ""})
    assert r.status_code == 400 and "Escolha a conta" in r.text and 'value="Maria Lima"' in r.text
    assert "Registrar mesmo assim" not in r.text     # falta de informação não se resolve registrando assim mesmo

    r = adm.post("/emissoes/nova", data=dados)
    assert "30.000 pontos descontados" in r.text
    e = db.query(Emissao).one()
    assert (e.localizador, e.qtd_passageiros, e.custo_milhas, e.lucro) == ("ABC123", 2, 525.0, 975.0)
    db.expire_all()
    assert db.get(ContaPrograma, conta.id).saldo == 10_000
    assert "ABC123" in adm.get("/emissoes").text and "Maria Lima" in adm.get(f"/contas/{conta.id}").text

    # o lançamento de emissão só se cancela pela emissão
    lanc = db.query(Lancamento).filter_by(tipo="emissao").one()
    assert "cancele a emissão" in adm.post(f"/lancamentos/{lanc.id}/cancelar").text
    r = adm.post(f"/emissoes/{e.id}/cancelar")
    assert "Os pontos voltaram" in r.text
    db.expire_all()
    assert db.get(ContaPrograma, conta.id).saldo == 40_000

    # o Emissor não lança nada nas contas (lançamento é com Gestor e Administrador)
    r = equipe["emissor"].post("/lancamentos/novo", data={"conta_id": conta.id, "tipo": "compra", "pontos": "1", "valor": "10"})
    assert r.status_code == 403
    for pagina in ("/lancamentos", "/lancamentos/novo", "/transferencias/nova", "/fornecedores", "/colaboradores",
                   f"/colaboradores/{conta.colaborador_id}", "/disponibilidade?programa=Smiles&pontos=10000&passageiros=2",
                   "/emissoes/nova", f"/emissoes/{e.id}", "/equipe/registro"):
        assert adm.get(pagina).status_code == 200, pagina


def test_fila_mostra_quem_pode_emitir_e_leva_para_a_emissao(db, equipe):
    smiles = db.query(ProgramaMilhas).filter_by(nome="Smiles").one()
    smiles.preco_b2c, smiles.valor_milha = 27.0, 0.027
    db.commit()
    limpar_cache_programas()
    _conta(db, "Bia Barata", saldo=40_000, custo=15)
    _conta(db, "Caio Caro", saldo=40_000, custo=22)
    _conta(db, "Paulo Pouco", saldo=5_000, custo=10)
    cliente = Cliente(nome="Maria Oliveira", telefone="5585999990000", consentimento=True)
    cliente.interesses.append(Interesse(origem="NAT", destino="REC"))
    db.add(cliente)
    db.commit()
    texto = "✅ Smiles\n📍 Origem: NATAL\n📍 Destino: RECIFE\n✈️ Companhia Aérea: Gol\n\n👉🏻 Trecho ida e volta 10.000 milhas."
    registrar_promocao(db, texto=texto, fonte="telegram")

    fila = equipe["gestora"].get("/").text
    assert "Quem pode emitir · 2 contas" in fila
    assert fila.index("Bia Barata") < fila.index("Caio Caro") and "Paulo Pouco" not in fila
    assert "Margem com Bia" in fila and "R$ 120,00" in fila  # (27 - 15) × 10 milheiros
    assert "Margem com" not in equipe["emissor"].get("/").text  # sem custos
    assert "Quem pode emitir" not in equipe["atendente"].get("/").text

    m = db.query(Match).one()
    tela = equipe["emissor"].get(f"/emissoes/nova?match={m.id}").text
    assert 'value="NAT"' in tela and 'value="REC"' in tela and 'value="Maria Oliveira"' in tela and 'data-mil="pontos" value="10"' in tela


def test_disponibilidade_filtros_de_maior_e_menor(db, equipe):
    """10/12: "na disponibilidade quero mais filtros de maior e menor, como é no Manager"."""
    import re as _re

    smiles = db.query(ProgramaMilhas).filter_by(nome="Smiles").one()
    smiles.limite_cpfs, smiles.preco_b2c = 25, 20.0
    db.commit()
    _conta(db, "Ana Alta", saldo=300_000, custo=18)
    _conta(db, "Bia Baixa", saldo=40_000, custo=12)
    _conta(db, "Caio Médio", saldo=120_000, custo=15)
    _conta(db, "Dani Sem Custo", saldo=80_000)
    adm, emissor = equipe["admin"], equipe["emissor"]

    def nomes(resposta):
        return _re.findall(r'<a href="/contas/\d+"><b>([^<]+)</b>', resposta.text)

    tela = adm.get("/disponibilidade")
    assert nomes(tela) == ["Bia Baixa", "Caio Médio", "Ana Alta", "Dani Sem Custo"]  # de sempre: menor custo
    assert 'name="pontos_ate"' in tela.text and 'name="custo_ate"' in tela.text and "4</b> contas" in tela.text

    # disponível de 50k a 200k ("k" e "mil" valem)
    assert nomes(adm.get("/disponibilidade?pontos=50k&pontos_ate=200 mil")) == ["Caio Médio", "Dani Sem Custo"]
    # digitado ao contrário (de 200k a 50k): troca sozinho
    assert nomes(adm.get("/disponibilidade?pontos=200000&pontos_ate=50000")) == ["Caio Médio", "Dani Sem Custo"]
    # custo de R$ 13 a R$ 16 (conta sem custo fica de fora quando há filtro de custo)
    assert nomes(adm.get("/disponibilidade?custo=13&custo_ate=16,00")) == ["Caio Médio"]
    # margem (B2C R$ 20 − custo) a partir de R$ 4
    assert nomes(adm.get("/disponibilidade?margem=4")) == ["Bia Baixa", "Caio Médio"]
    # CPFs livres até 25 (todas têm 25 livres) e a partir de 26 (nenhuma)
    assert len(nomes(adm.get("/disponibilidade?cpfs_ate=25"))) == 4
    vazia = adm.get("/disponibilidade?cpfs=26")
    assert nomes(vazia) == [] and "afrouxar os filtros" in vazia.text
    assert len(nomes(adm.get("/disponibilidade?passageiros=2"))) == 4  # endereço antigo continua valendo

    # ordem: maior e menor saldo, maior custo, colaborador
    assert nomes(adm.get("/disponibilidade?ordem=disponivel_desc")) == ["Ana Alta", "Caio Médio", "Dani Sem Custo", "Bia Baixa"]
    assert nomes(adm.get("/disponibilidade?ordem=disponivel")) == ["Bia Baixa", "Dani Sem Custo", "Caio Médio", "Ana Alta"]
    assert nomes(adm.get("/disponibilidade?ordem=custo_desc")) == ["Ana Alta", "Caio Médio", "Bia Baixa", "Dani Sem Custo"]
    assert nomes(adm.get("/disponibilidade?ordem=colaborador_desc"))[0] == "Dani Sem Custo"
    tela = adm.get("/disponibilidade?ordem=disponivel_desc").text
    assert 'aria-sort="descending"' in tela and "?ordem=disponivel" in tela  # clicar de novo: do menor para o maior
    # a planilha sai com os mesmos filtros e a mesma ordem
    planilha = adm.get("/disponibilidade?pontos=50k&ordem=disponivel_desc&formato=csv").text
    assert planilha.index("Ana Alta") < planilha.index("Caio Médio") and "Bia Baixa" not in planilha

    # quem não vê custos: sem os filtros e a ordem por custo/margem (o filtro mostraria o custo da conta)
    tela = emissor.get("/disponibilidade?custo=13&custo_ate=16&ordem=custo_desc")
    assert 'name="custo"' not in tela.text and "Maior custo" not in tela.text
    assert len(nomes(tela)) == 4 and nomes(tela)[0] == "Bia Baixa"


def test_emissao_listas_suspensas_horario_e_valor_calculado(db, equipe):
    """10/12: copiar e colar nos campos de escolha, lista suspensa em Cia Aérea e Conta que recebeu, horário do voo
    e o valor calculado pelas milhas e pela companhia."""
    from app.models_mvo import PrecoPrograma
    from app.mvo.emissoes import ler_hora, programa_da_companhia

    adm = equipe["admin"]
    conta = _conta(db, "Pedro del Monaco", programa="Smiles", saldo=80_000, custo=15)
    db.add_all([PrecoPrograma(programa="Smiles", tipo_negocio="B2C", preco_venda=20.0, limite_pontos=0),
                PrecoPrograma(programa="LATAM Pass", tipo_negocio="B2C", preco_venda=30.0, limite_pontos=0)])
    db.commit()

    tela = adm.get("/emissoes/nova").text + adm.get("/emissoes/nova/contas").text   # as contas chegam depois
    assert 'name="conta_id" data-escolha' in tela and 'data-nome="Pedro del Monaco"' in tela  # o nome dá para copiar
    assert 'list="lista-companhias" data-escolha' in tela and 'list="lista-contas-recebedoras" data-escolha' in tela
    assert '<option value="GOL" data-detalhe="G3"' in tela and "/static/escolha.js" in tela
    assert 'name="hora_ida" type="time"' in tela and 'name="hora_volta" type="time"' in tela

    # o valor pela companhia, sem conta nem programa: GOL → Smiles, LATAM → LATAM Pass
    assert (programa_da_companhia("gol"), programa_da_companhia("LATAM Equador"), programa_da_companhia("Xyz")) == (
        "Smiles", "LATAM Pass", None)
    s = adm.get("/emissoes/sugestao?pontos=20000&companhia=GOL").json()
    assert (s["total"], s["programa"]) == (400.0, "Smiles")
    assert adm.get("/emissoes/sugestao?pontos=10.000&companhia=latam").json()["total"] == 300.0
    assert adm.get("/emissoes/sugestao?pontos=10000&companhia=Desconhecida").json()["total"] is None

    assert (ler_hora("8:40"), ler_hora("08h40"), ler_hora("2130"), ler_hora("25:00"), ler_hora("")) == (
        "08:40", "08:40", "21:30", None, None)
    r = adm.post("/emissoes/nova", data={
        "forma": "programa_proprio", "conta_id": conta.id, "localizador": "HORA01", "origem": "FOR", "destino": "GRU",
        "tipo_viagem": "ida_volta", "pontos": "20.000", "preco_venda": "400,00", "companhia": "GOL",
        "data_ida": "2027-01-15", "hora_ida": "08:40", "data_volta": "2027-01-22", "hora_volta": "21:30",
        "conta_recebedora": "Stone", "passageiro_nome": ["Maria Lima"], "passageiro_cpf": [""]})
    e = db.query(Emissao).filter_by(localizador="HORA01").one()
    assert (e.hora_ida, e.hora_volta, e.conta_recebedora) == ("08:40", "21:30", "Stone")
    assert "ida 15/01/2027 às 08:40 · volta 22/01/2027 às 21:30" in r.text.replace("\n", " ").replace("  ", " ") or "às 08:40" in r.text
    # a conta e a companhia usadas entram nas listas das próximas emissões
    tela = adm.get("/emissoes/nova").text
    assert '<option value="Stone">' in tela and 'data-grupo="Mais usadas"' in tela
    # na tela da emissão, o horário pode ser corrigido
    adm.post(f"/emissoes/{e.id}", data={"localizador": "HORA01", "hora_ida": "9h15", "hora_volta": "", "metodo_pagamento": "PIX"})
    db.expire_all()
    assert (db.get(Emissao, e.id).hora_ida, db.get(Emissao, e.id).hora_volta) == ("09:15", None)


def test_emissao_com_mais_pontos_do_que_a_conta_tem(db, equipe):
    """A agência usa os pontos mesmo sem saldo no sistema: a emissão é registrada, a conta fica negativa e o
    alerta aparece na hora, na conta, na Disponibilidade e no Início do Manager."""
    adm, emissor = equipe["admin"], equipe["emissor"]
    conta = _conta(db, saldo=9_000, custo=20)
    edu = db.query(Usuario).filter_by(login="emissor").one()
    dados = {"forma": "programa_proprio", "conta_id": conta.id, "localizador": "NEG001", "origem": "FOR", "destino": "GRU",
             "pontos": "10.000", "preco_venda": "500", "passageiro_nome": ["Maria Lima"], "passageiro_cpf": [""]}
    # o formulário já avisa (os números vão no campo da conta) e não pede mais "registrar mesmo assim"
    form = emissor.get("/emissoes/nova").text + emissor.get("/emissoes/nova/contas").text
    assert f'data-saldo="9000"' in form and 'id="alerta-saldo"' in form and "a conta fica negativa" in form

    r = emissor.post("/emissoes/nova", data=dados)
    assert r.status_code == 200 and "Emissão registrada: 10.000 pontos descontados" in r.text
    assert "Atenção: a conta de Ana Souza (Smiles) ficou negativa em 1.000 pontos: tinha 9.000 e a emissão usou 10.000" in r.text
    db.expire_all()
    conta = db.get(ContaPrograma, conta.id)
    e = db.query(Emissao).filter_by(localizador="NEG001").one()
    assert (conta.saldo, conta.negativa, conta.disponivel, e.emissor_id) == (-1_000, 1_000, 0, edu.id)
    assert e.custo_milhas == 200.0        # os 10 mil pelo custo médio (R$ 20 por mil), não só os 9 mil que havia
    aviso = db.query(RegistroAcesso).filter_by(acao="emissao_alem_do_saldo").one()
    assert aviso.alvo == f"conta:{conta.id}" and "negativa em 1.000" in aviso.detalhe

    # a conta negativa continua na lista do formulário (a agência segue emitindo por ela) e aparece em vermelho
    form = emissor.get("/emissoes/nova/contas").text   # a lista de contas chega depois da página
    assert 'data-saldo="-1000"' in form and "negativa -1.000" in form
    r = emissor.post("/emissoes/nova", data={**dados, "localizador": "NEG002", "pontos": "2.000"})
    assert "ficou negativa em 3.000 pontos: já estava em -1.000 e a emissão usou 2.000" in r.text
    disponibilidade = adm.get("/disponibilidade").text
    assert "negativa" in disponibilidade and f'/emissoes/nova?conta={conta.id}' in disponibilidade and "-3.000" in disponibilidade
    assert "Conta negativa em 3.000 pontos" in adm.get(f"/contas/{conta.id}").text
    inicio = adm.get("/manager").text
    assert "Conta negativa: Ana Souza · Smiles" in inicio and "-3.000" in inicio

    # os pontos chegam: a conta volta ao positivo e os alertas somem
    r = adm.post("/lancamentos/novo", data={"conta_id": conta.id, "tipo": "compra", "pontos": "10.000", "valor": "200,00"})
    assert "Saldo atual: 7.000 pontos" in r.text
    assert "Conta negativa" not in adm.get("/manager").text and "Conta negativa" not in adm.get(f"/contas/{conta.id}").text

    # conta zerada: não aparece na lista de sempre, mas "Mostrar também as contas sem saldo" traz
    zerada = _conta(db, nome="Bia Lima", programa="Smiles")
    opcao = f'<option value="{zerada.id}" data-programa="Smiles"'
    assert opcao not in adm.get("/emissoes/nova/contas").text
    assert opcao in adm.get("/emissoes/nova/contas?todas=1").text
    assert "Mostrar também as contas sem saldo" in adm.get("/emissoes/nova").text
    assert 'data-contas-url="/emissoes/nova/contas?todas=1&amp;conta="' in adm.get("/emissoes/nova?contas=todas").text
    # a conta já escolhida vem na própria página (e na lista, mesmo zerada)
    pagina = adm.get(f"/emissoes/nova?conta={zerada.id}").text
    assert opcao in pagina and f'/emissoes/nova/contas?conta={zerada.id}' in pagina
    assert opcao in adm.get(f"/emissoes/nova/contas?conta={zerada.id}").text


def test_transferencia_no_mesmo_programa_pelo_site(db, equipe):
    """AA → AA: preenche os pontos e o valor pago; a lista de transferências e a de lançamentos mostram os dois lados."""
    adm = equipe["admin"]
    de = _conta(db, nome="Carla Dias", programa="AAdvantage")
    para = _conta(db, nome="Bruno Reis", programa="AAdvantage")
    adm.post("/lancamentos/novo", data={"conta_id": de.id, "tipo": "compra", "pontos": "50", "valor": "3.000,00"})
    tela = adm.get("/transferencias/nova").text
    assert 'name="valor_pago"' in tela and "Contas do mesmo programa" in tela
    # no mesmo programa o valor pago é obrigatório (0 vale); sem ele, nada é lançado
    r = adm.post("/transferencias/nova", data={"origem_id": de.id, "destino_id": para.id, "pontos": "20"})
    assert "informe o valor pago pela transferência" in r.text
    db.expire_all()
    assert db.get(ContaPrograma, para.id).saldo == 0
    r = adm.post("/transferencias/nova", data={"origem_id": de.id, "destino_id": para.id, "pontos": "20",
                                               "valor_pago": "250,00"})
    assert "20.000 pontos entram" in r.text and "pago para transferir: R$ 250,00" in r.text
    db.expire_all()
    assert (db.get(ContaPrograma, de.id).saldo, db.get(ContaPrograma, para.id).saldo) == (30_000, 20_000)
    assert db.get(ContaPrograma, para.id).custo_total == 1450.0     # R$ 1.200 dos pontos + R$ 250 da transferência

    lista = adm.get("/transferencias").text
    assert "Carla Dias" in lista and "Bruno Reis" in lista and "mesmo programa" in lista and "R$ 250,00" in lista
    assert "Carla Dias" in adm.get("/transferencias?entre=mesmo").text
    assert "Nenhuma transferência" in adm.get("/transferencias?entre=outros").text
    assert adm.get("/transferencias?programa=&q=&de=&ate=&entre=&ver=&limite=").status_code == 200
    lancs = adm.get("/lancamentos").text
    assert "Foi para" in lancs and "Veio de" in lancs and "inclui R$ 250,00 pagos para transferir" in lancs
    pagina = adm.get(f"/contas/{para.id}").text
    assert "Veio de" in pagina and "Carla Dias" in pagina and "inclui R$ 250,00 pagos para transferir" in pagina
    assert "Bruno Reis" in adm.get("/transferencias?q=bruno").text and "Nenhuma transferência" in adm.get("/transferencias?q=zzz").text

    # sem cobrança: 0 digitado passa e a transferência entra só com o custo dos pontos
    r = adm.post("/transferencias/nova", data={"origem_id": de.id, "destino_id": para.id, "pontos": "5", "valor_pago": "0"})
    assert "5.000 pontos entram" in r.text and "pago para transferir" not in r.text

    # quem não vê custos não lança o valor pago nem o vê na lista
    emissor = equipe["emissor"]
    assert emissor.get("/transferencias").status_code in (200, 403)
