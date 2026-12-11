"""Importação das planilhas do Manager: pessoas, contas com saldo e fornecedores."""
import io

from fastapi.testclient import TestClient
from openpyxl import Workbook

from app.cripto import decifrar
from app.main import app
from app.models import Cliente, ProgramaMilhas, Usuario
from app.models_mvo import Colaborador, ContaPrograma, Fornecedor, Lancamento
from app.mvo import importar_manager as imp
from app.servicos import gerar_hash_senha

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _xlsx(linhas) -> bytes:
    wb = Workbook()
    for linha in linhas:
        wb.active.append(linha)
    saida = io.BytesIO()
    wb.save(saida)
    return saida.getvalue()


def _site():
    site = TestClient(app)
    site.__enter__()
    site.post("/login", data={"login": "admin", "senha": "admin123"})
    return site


def test_importa_pessoas_separando_colaboradores_e_clientes(db):
    planilha = _xlsx([
        ["Relatório de clientes — Manager", None, None],  # cabeçalho do relatório antes dos títulos
        [],
        ["Nome", "CPF", "Celular", "E-mail", "Perfil", "Status", "Observação"],
        ["ANA PAULA SOUZA", "529.982.247-25", "(85) 98888-7777", "ana@x.com", "FIDELIZADO", "ATIVO", ""],
        ["João Pereira", "", 88997123344, "", "CLIENTE", "ATIVO", "comprou FOR-GRU"],
        ["Sem Telefone", "", "", "", "CLIENTE", "", ""],
        ["ana paula souza", "52998224725", "", "", "FIDELIZADO", "", ""],
        ["Bruno Carvalho", "111.444.777-35", "", "", "FIDELIZADO", "INATIVO", "não usar"],
    ])
    site = _site()
    try:
        r = site.post("/importar-manager", data={"tipo": "pessoas"}, files={"arquivo": ("clientes.xlsx", planilha, XLSX)})
        assert r.status_code == 200
        assert "cliente sem telefone" in r.text and "repetida (igual à linha 4)" in r.text
        assert "Confirmar importação de 3 linhas" in r.text
        token = r.text.split('name="token" value="')[1].split('"')[0]
        assert db.query(Colaborador).count() == 0  # conferência não grava nada

        r = site.post("/importar-manager/confirmar", data={"token": token, "tipo": "pessoas", "perfil_padrao": "colaborador"})
        assert "Importação concluída: 2 colaborador(es), 1 cliente(s)" in r.text
    finally:
        site.__exit__(None, None, None)
    ana = db.query(Colaborador).filter_by(cpf="52998224725").one()
    assert (ana.nome, ana.telefone, ana.email, ana.ativo) == ("Ana Paula Souza", "5585988887777", "ana@x.com", True)
    assert db.query(Colaborador).filter_by(cpf="11144477735").one().ativo is False
    joao = db.query(Cliente).one()
    assert (joao.nome, joao.telefone, joao.consentimento) == ("João Pereira", "5588997123344", False)


def test_situacao_do_manager_antigo():
    # o Manager antigo marca como SUSPENSO quem não deve mais ser usado
    assert [imp._ativo(v) for v in ("ATIVO", "", "SUSPENSO", "Suspensa", "INATIVO", "bloqueado")] == [
        True, True, False, False, False, False]


def test_importa_contas_com_saldo_custo_e_senha(db):
    db.add(Colaborador(nome="Ana Paula Souza", cpf="52998224725"))
    db.commit()
    csv = ("Fidelizado;CPF;Programa;Saldo;Custo médio do milheiro;Login;Senha;Observação\n"
           "Ana Paula Souza;529.982.247-25;SMILES;45.000;17,50;52998224725;s3nh@;\n"
           "Ana Paula Souza;529.982.247-25;LATAM_PASS;12000;;;;sem custo\n"
           "Carlos Novo;;TUDO_AZUL;20.000;0,015;;;\n"
           ";;SMILES;1000;;;;\n").encode("utf-8")
    site = _site()
    try:
        r = site.post("/importar-manager", data={"tipo": "contas"}, files={"arquivo": ("contas.csv", csv, "text/csv")})
        assert "sem nome nem CPF" in r.text and "colaborador novo: será cadastrado" in r.text
        assert "77.000" in r.text  # pontos de saldo inicial
        token = r.text.split('name="token" value="')[1].split('"')[0]
        r = site.post("/importar-manager/confirmar", data={"token": token, "tipo": "contas"})
        assert "3 conta(s) com 77.000 pontos de saldo inicial" in r.text

        smiles = db.query(ContaPrograma).filter_by(programa="Smiles").one()
        assert (smiles.saldo, smiles.custo_medio) == (45_000, 17.5)
        assert decifrar(smiles.login_cripto) == "52998224725" and decifrar(smiles.senha_cripto) == "s3nh@"
        latam = db.query(ContaPrograma).filter_by(programa="LATAM Pass").one()
        assert (latam.saldo, latam.custo_medio, latam.observacoes) == (12_000, None, "sem custo")
        azul = db.query(ContaPrograma).filter_by(programa="Azul Fidelidade").one()
        assert (azul.colaborador.nome, azul.saldo, azul.custo_medio) == ("Carlos Novo", 20_000, 15.0)

        # importar de novo não duplica: contas com lançamentos mantêm o saldo do sistema
        csv2 = csv.replace(b"45.000", b"50.000")
        r = site.post("/importar-manager", data={"tipo": "contas"}, files={"arquivo": ("contas.csv", csv2, "text/csv")})
        assert "saldo do sistema (45.000) mantido, planilha diz 50.000" in r.text
        token = r.text.split('name="token" value="')[1].split('"')[0]
        site.post("/importar-manager/confirmar", data={"token": token, "tipo": "contas"})
        assert db.query(Lancamento).count() == 3 and db.query(ContaPrograma).count() == 3
        db.expire_all()
        assert db.get(ContaPrograma, smiles.id).saldo == 45_000
        assert "Saldo importado do Manager" in site.get(f"/contas/{smiles.id}").text
    finally:
        site.__exit__(None, None, None)


def test_importa_fornecedores_e_reconhece_programas(db):
    titulos, mapa, corpo = imp.ler(_xlsx([["Fornecedor", "CNPJ", "WhatsApp", "Prazo (dias)"],
                                          ["Balcão Nordeste", "12.345.678/0001-90", "85991234567", 2],
                                          ["balcão nordeste", "", "", ""]]), "f.xlsx", "fornecedores")
    itens = imp.analisar(db, "fornecedores", mapa, corpo)
    assert [i.acao for i in itens] == ["criar", "ignorar"]
    imp.aplicar(db, "fornecedores", itens)
    f = db.query(Fornecedor).one()
    assert (f.documento, f.telefone, f.dias_pagamento) == ("12345678000190", "5585991234567", 2)

    from app.programas import nome_programa
    assert [nome_programa(n) for n in ("SMILES", "LATAM_PASS", "TUDO_AZUL", "AMERICAN_AIRLINES", "TAP", "livelo")] == [
        "Smiles", "LATAM Pass", "Azul Fidelidade", "AAdvantage", "TAP Miles&Go", "Livelo"]
    assert db.query(ProgramaMilhas).filter_by(nome="Esfera").count() == 1


def test_so_quem_cuida_dos_custos_importa(db):
    db.add(Usuario(nome="Emissor", login="emissor", senha_hash=gerar_hash_senha("senha123"), papel="emissor"))
    db.commit()
    with TestClient(app) as site:
        site.post("/login", data={"login": "emissor", "senha": "senha123"})
        assert site.get("/importar-manager").status_code == 403
    with TestClient(app) as site:
        site.post("/login", data={"login": "admin", "senha": "admin123"})
        modelo = site.get("/importar-manager/modelo/contas.xlsx")
        assert modelo.status_code == 200 and modelo.content[:2] == b"PK"


def test_homonimos_com_cpfs_diferentes_sao_pessoas_diferentes(db):
    db.add(Colaborador(nome="João Silva", cpf="11144477735"))
    db.commit()
    _, mapa, corpo = imp.ler(_xlsx([["Nome", "CPF", "Perfil"],
                                    ["João Silva", "529.982.247-25", "FIDELIZADO"],   # outro João: novo
                                    ["João Silva", "111.444.777-35", "FIDELIZADO"],   # o já cadastrado
                                    ["Maria Souza", "390.533.447-05", "FIDELIZADO"],
                                    ["Maria Souza", "", "FIDELIZADO"]]), "p.xlsx", "pessoas")  # mesma Maria, sem CPF
    acoes = [(i.numero, i.acao) for i in imp.analisar(db, "pessoas", mapa, corpo)]
    assert acoes == [(2, "criar"), (3, "atualizar"), (4, "criar"), (5, "ignorar")]


def test_importa_agencias_com_franquia_e_pessoas_com_endereco(db):
    from datetime import date

    from app.models_mvo import Agencia, Franquia

    agencias = _xlsx([
        ["Agência", "CPF ou CNPJ", "Telefone 1", "E-mail Comercial", "E-mail Financeiro", "Franquia", "Status",
         "Nome Completo ou Razão social", "Cidade", "Estado"],
        ["Viaje Bem", "11.222.333/0001-81", "(85) 3333-4444", "contato@viajebem.com", "fin@viajebem.com", "", "ATIVO",
         "Viaje Bem Turismo LTDA", "Fortaleza", "ce"],
        ["Rota Sul", "", "(51) 99999-1234", "", "", "Rede Sol", "ATIVO", "", "", ""],
        ["", "123", "", "", "", "", "", "", "", ""],
    ])
    pessoas = _xlsx([
        ["Nome", "CPF", "RG", "Data Nascimento", "CEP", "Endereço", "Número", "Bairro", "Cidade", "Estado", "Perfil"],
        ["Ana Souza", "529.982.247-25", "2009123", "20/06/1988", "63700150", "Rua das Flores", "12", "Centro",
         "Crateús", "CE", "FIDELIZADO"],
    ])
    site = _site()
    try:
        r = site.post("/importar-manager", data={"tipo": "agencias"}, files={"arquivo": ("agencias.xlsx", agencias, XLSX)})
        assert "franquia “Rede Sol” nova: será cadastrada" in r.text and "sem nome da agência" in r.text
        token = r.text.split('name="token" value="')[1].split('"')[0]
        r = site.post("/importar-manager/confirmar", data={"token": token, "tipo": "agencias"})
        assert "2 agência(s)" in r.text
        r = site.post("/importar-manager", data={"tipo": "pessoas"}, files={"arquivo": ("pessoas.xlsx", pessoas, XLSX)})
        token = r.text.split('name="token" value="')[1].split('"')[0]
        site.post("/importar-manager/confirmar", data={"token": token, "tipo": "pessoas"})
    finally:
        site.__exit__(None, None, None)
    viaje = db.query(Agencia).filter_by(nome="Viaje Bem").one()
    assert (viaje.documento, viaje.email_financeiro, viaje.razao_social, viaje.estado, viaje.tipo_negocio) == (
        "11222333000181", "fin@viajebem.com", "Viaje Bem Turismo LTDA", "CE", "B2B")
    rota = db.query(Agencia).filter_by(nome="Rota Sul").one()
    assert (rota.franquia.nome, rota.tipo_negocio) == ("Rede Sol", "B2F")
    assert db.query(Franquia).count() == 1
    ana = db.query(Colaborador).one()
    assert (ana.rg, ana.data_nascimento, ana.cep, ana.numero, ana.cidade) == (
        "2009123", date(1988, 6, 20), "63700-150", "12", "Crateús")


def test_reimportar_reconhece_o_que_ja_existe(db):
    from app.models_mvo import Agencia, Franquia

    db.add_all([Agencia(nome="Viaje Bem", documento="11222333000181"), Agencia(nome="Rota Sul"),
                Franquia(nome="Rede Sol"),
                Cliente(nome="João Pereira", telefone="5588997123344", consentimento=False)])
    db.commit()
    titulos = ["Agência", "CPF ou CNPJ", "Telefone 1", "E-mail Comercial", "E-mail Financeiro", "Franquia", "Status"]
    corpo = [(2, ["Outro Nome", "11.222.333/0001-81", "", "", "", "", ""]),  # mesmo CNPJ
             (3, ["ROTA SUL", "", "", "", "", "Rede Sol", ""]),  # mesmo nome; franquia já cadastrada
             (4, ["Nova", "", "", "", "", "", ""])]
    itens = imp.analisar(db, "agencias", imp._mapear(titulos, "agencias"), corpo)
    assert [i.acao for i in itens] == ["atualizar", "atualizar", "criar"]
    assert not any("franquia" in m for i in itens for m in i.mensagens)
    itens = imp.analisar(db, "pessoas", imp._mapear(["Nome", "Telefone", "Perfil"], "pessoas"),
                         [(2, ["João P.", "(88) 99712-3344", "CLIENTE"])])
    assert itens[0].acao == "atualizar"


def test_telefone_repetido_so_junta_o_mesmo_cliente(db):
    # no Manager antigo o telefone da agência aparece em vários clientes diferentes
    titulos = ["Nome", "CPF", "Telefone", "Perfil"]
    corpo = [(2, ["Aline Ferreira", "", "(88) 98887-0800", "CLIENTE"]),
             (3, ["Ana Cláudia", "", "(88) 98887-0800", "CLIENTE"]),  # outra pessoa, mesmo telefone
             (4, ["Aline F.", "", "(88) 98887-0800", "CLIENTE"]),  # a mesma Aline
             (5, ["Bruno Souza", "529.982.247-25", "(88) 98887-0800", "CLIENTE"]),
             (6, ["Bruno Souza", "111.444.777-35", "(88) 98887-0800", "CLIENTE"])]  # homônimo com outro CPF
    itens = imp.analisar(db, "pessoas", imp._mapear(titulos, "pessoas"), corpo)
    assert [i.acao for i in itens] == ["criar", "criar", "ignorar", "criar", "criar"]
    imp.aplicar(db, "pessoas", itens)
    db.commit()
    assert db.query(Cliente).count() == 4
    # importar de novo: cada um acha o próprio cadastro
    itens = imp.analisar(db, "pessoas", imp._mapear(titulos, "pessoas"), corpo)
    assert [i.acao for i in itens] == ["atualizar", "atualizar", "ignorar", "atualizar", "atualizar"]


def _xlsx_abas(abas, ativa=0) -> bytes:
    wb = Workbook()
    wb.remove(wb.active)
    for nome, linhas in abas:
        ws = wb.create_sheet(nome)
        for linha in linhas:
            ws.append(linha)
    wb.active = ativa
    saida = io.BytesIO()
    wb.save(saida)
    return saida.getvalue()


def test_planilha_de_agencias_com_tipo_errado_e_outra_aba_aberta(db):
    from app.models_mvo import Agencia

    # salva com a aba “Leia-me” aberta e enviada com “pessoas” marcado (o padrão da tela)
    planilha = _xlsx_abas([
        ("Agências", [["Agência", "CPF ou CNPJ", "Telefone 1", "E-mail Comercial", "Status", "Posição no Manager"],
                      ["Viaje Bem", "11.222.333/0001-81", "(85) 3333-4444", "a@b.com", "ATIVO", 21],
                      ["Rota Sul", "", "+55 (51) 9 9999-1234", "", "ATIVO", 22]]),
        ("Leia-me", [["Agências do Manager antigo"], ["Como importar: ..."]]),
    ], ativa=1)
    site = _site()
    try:
        r = site.post("/importar-manager", data={"tipo": "pessoas"},
                      files={"arquivo": ("agencias.xlsx", planilha, XLSX)})
        assert r.status_code == 200
        assert "Esta planilha é de “Agências parceiras”" in r.text
        assert "Confirmar importação de 2 linhas" in r.text
        token = r.text.split('name="token" value="')[1].split('"')[0]
        tipo = r.text.split('name="tipo" value="')[1].split('"')[0]
        assert tipo == "agencias"
        r = site.post("/importar-manager/confirmar", data={"token": token, "tipo": tipo})
        assert "2 agência(s)" in r.text
    finally:
        site.__exit__(None, None, None)
    assert {a.nome for a in db.query(Agencia)} == {"Viaje Bem", "Rota Sul"}


def test_lista_do_manager_enviada_na_importacao_dos_alertas(db):
    planilha = _xlsx([
        ["Nome", "CPF/CNPJ", "Telefone", "E-mail Pessoal", "Perfil", "Status"],
        ["ANA PAULA SOUZA PG 16/05", "529.982.247-25", "+55 (85) 9 8888-7777", "", "FIDELIZADO", "ATIVO"],
        ["João Pereira", "", "+5588997123344", "", "CLIENTE", "SUSPENSO"],
    ])
    site = _site()
    try:
        r = site.post("/clientes/importar", files={"arquivo": ("clientes.xlsx", planilha, XLSX)})
        assert r.status_code == 200
        assert "Esta planilha é do Manager" in r.text and "Confirmar importação de 2 linhas" in r.text
        token = r.text.split('name="token" value="')[1].split('"')[0]
        r = site.post("/importar-manager/confirmar", data={"token": token, "tipo": "pessoas"})
        assert "1 colaborador(es), 1 cliente(s)" in r.text
    finally:
        site.__exit__(None, None, None)
    assert db.query(Colaborador).one().cpf == "52998224725"
    joao = db.query(Cliente).one()
    assert (joao.telefone, joao.ativo) == ("5588997123344", False)


def test_botoes_de_importar_nas_listas(db):
    site = _site()
    try:
        assert 'href="/importar-manager?tipo=agencias"' in site.get("/agencias").text
        assert 'href="/importar-manager?tipo=pessoas"' in site.get("/manager/clientes").text
        assert 'href="/importar-manager?tipo=pessoas"' in site.get("/colaboradores").text
        tela = site.get("/importar-manager?tipo=agencias").text
        assert 'value="agencias" checked' in tela and 'href="/agencias">← Agências' in tela
    finally:
        site.__exit__(None, None, None)


def test_conferencia_de_planilha_grande_mostra_amostra(db):
    linhas = [["Nome", "CPF", "Telefone", "Perfil"]]
    linhas += [[f"Pessoa {n:04d}", "", f"(85) 9{n:04d}-0000", "FIDELIZADO"] for n in range(1, 451)]
    linhas.append(["Cliente Sem Fone", "", "", "CLIENTE"])
    site = _site()
    try:
        r = site.post("/importar-manager", data={"tipo": "pessoas"},
                      files={"arquivo": ("grande.xlsx", _xlsx(linhas), XLSX)})
        assert "Confirmar importação de 450 linhas" in r.text
        assert "cliente sem telefone" in r.text  # linha com erro aparece mesmo no fim da planilha
        assert "e mais 151 linhas sem observação" in r.text
    finally:
        site.__exit__(None, None, None)


def test_importa_emissoes_do_manager_sem_mexer_no_saldo(db):
    from datetime import datetime

    from app.models_mvo import Agencia, Emissao
    from app.mvo.contas import lancar

    ana = Colaborador(nome="Ana Paula Souza", cpf="52998224725")
    db.add(ana)
    db.flush()
    conta = ContaPrograma(colaborador_id=ana.id, programa="Smiles")
    db.add(conta)
    db.add(Agencia(nome="Viaje Bem", documento="11222333000181"))
    db.flush()
    lancar(db, conta, "saldo_inicial", 50_000, valor=900.0)
    db.commit()
    titulos = ["ID emissão", "Data emissão", "Data cadastro", "Localizador", "Tipo", "Situação", "Origem", "Destino",
               "Cidade origem", "Data do voo", "Data volta", "Ida/volta", "Qtd passageiros", "Passageiros",
               "CPF dos passageiros", "Agência", "CPF/CNPJ agência", "Cliente", "Programa", "Conta (titular)",
               "CPF titular", "Login conta", "Pontos usados", "Custo médio milheiro", "Valor venda (R$)",
               "Taxa embarque (R$)", "Total cobrado (R$)", "Custo total (R$)", "Lucro (R$)", "Forma recebimento",
               "Observação"]
    linhas = [
        titulos,
        [12901, datetime(2025, 6, 5, 11, 33), datetime(2025, 6, 5, 11, 46), "UAQKYJ", "Programa próprio", "ATIVA",
         "GRU", "FOR", "São Paulo", datetime(2025, 7, 31, 1, 10), None, "Ida e volta", 2, "MARIA SOUZA; José Souza",
         "529.982.247-25; 111.444.777-35", "Viaje Bem", "11.222.333/0001-81", "", "SMILES", "ANA PAULA SOUZA",
         "529.982.247-25", "52998224725", 17747, 24.59, 527.09, 31.44, 558.53, 436.43, 90.66, "PIX", ""],
        [12902, "06/06/2025 10:00", "", "BXK9PQ", "Programa balcão", "CANCELADA", "FOR", "LIS", "", "10/08/2025",
         "20/08/2025", "", 1, "Carlos Lima", "", "Agência Nova", "", "", "", "", "", "", "", "", 6492, 0, 6492,
         5622.11, 869.89, "PIX", "balcão"],
        [12903, "07/06/2025", "", "ZZZ111", "Programa próprio", "ATIVA", "REC", "GRU", "", "", "", "", 1,
         "Pedro", "", "", "", "", "LATAM_PASS", "Fulano Sem Conta", "", "", 10000, "", 800, 40, 840, 300, 500, "", ""],
        [12901, datetime(2025, 6, 5, 11, 33), "", "UAQKYJ", "", "", "GRU", "FOR"] + [""] * 23,  # repetida
        ["", "", "", "", "", "", "", ""] + [""] * 22 + ["só observação"],
    ]
    site = _site()
    try:
        r = site.post("/importar-manager", data={"tipo": "pessoas"},
                      files={"arquivo": ("emissoes.xlsx", _xlsx(linhas), XLSX)})
        assert r.status_code == 200
        assert "Emissões (histórico)" in r.text  # reconhecida pelas colunas, mesmo com "pessoas" marcado
        assert "Confirmar importação de 3 linhas" in r.text
        assert "repetida (igual à linha 2)" in r.text and "sem localizador nem trecho" in r.text
        assert "Fulano Sem Conta na LATAM Pass não está no MVO" in r.text
        assert "agência “Agência Nova” não está no MVO" in r.text
        assert db.query(Emissao).count() == 0
        token = r.text.split('name="token" value="')[1].split('"')[0]
        r = site.post("/importar-manager/confirmar", data={"token": token, "tipo": "emissoes"})
        assert "Importação concluída: 3 emissão(ões)" in r.text

        e1 = db.query(Emissao).filter_by(localizador="UAQKYJ").one()
        assert (e1.id_manager, e1.forma, e1.conta_id, e1.programa, e1.pontos) == (12901, "programa_proprio", conta.id,
                                                                                  "Smiles", 17747)
        assert (e1.preco_venda, e1.taxa_embarque, e1.custo_milhas, e1.lucro) == (527.09, 31.44, 436.43, 90.66)
        assert e1.data_emissao == datetime(2025, 6, 5, 11, 33) and e1.agencia.nome == "Viaje Bem"
        assert [(p.nome, p.cpf) for p in e1.passageiros] == [("Maria Souza", "52998224725"),
                                                             ("José Souza", "11144477735")]
        assert (e1.status, e1.metodo_pagamento, e1.tipo_viagem) == ("ativa", "PIX", "ida")
        e2 = db.query(Emissao).filter_by(localizador="BXK9PQ").one()
        assert (e2.forma, e2.status, e2.outros_custos, e2.custo_milhas, e2.tipo_viagem) == (
            "fornecedor", "cancelada", 5622.11, None, "ida_volta")
        assert "Agência Nova" in e2.observacao
        e3 = db.query(Emissao).filter_by(localizador="ZZZ111").one()
        assert (e3.conta_id, e3.programa) == (None, "LATAM Pass")
        # histórico: o saldo da conta não muda (o saldo importado já é o de hoje)
        db.expire_all()
        assert db.get(ContaPrograma, conta.id).saldo == 50_000
        assert db.query(Lancamento).count() == 1

        # importar de novo não duplica
        r = site.post("/importar-manager", data={"tipo": "emissoes"},
                      files={"arquivo": ("emissoes.xlsx", _xlsx(linhas), XLSX)})
        token = r.text.split('name="token" value="')[1].split('"')[0]
        site.post("/importar-manager/confirmar", data={"token": token, "tipo": "emissoes"})
        assert db.query(Emissao).count() == 3
        assert site.get(f"/emissoes/{e1.id}").status_code == 200
        assert site.get(f"/emissoes/{e3.id}").status_code == 200
        assert 'href="/importar-manager?tipo=emissoes"' in site.get("/emissoes").text
    finally:
        site.__exit__(None, None, None)


def test_emissao_ja_registrada_no_mvo_e_completada(db):
    from datetime import datetime

    from app.models_mvo import Emissao

    db.add(Emissao(localizador="ABC123", data_emissao=datetime(2025, 6, 5, 9, 0), forma="pagante", preco_venda=900.0))
    db.commit()
    linhas = [["ID emissão", "Data emissão", "Localizador", "Origem", "Destino", "Valor venda", "Custo total"],
              [555, "05/06/2025 11:33", "abc123", "GRU", "FOR", 1000, 700]]
    titulos, mapa, corpo = imp.ler(_xlsx(linhas), "e.xlsx", "emissoes")
    itens = imp.analisar(db, "emissoes", mapa, corpo)
    assert itens[0].acao == "atualizar"
    imp.aplicar(db, "emissoes", itens, usuario="teste")
    db.commit()
    e = db.query(Emissao).one()
    assert (e.id_manager, e.origem, e.preco_venda) == (555, "GRU", 900.0)  # completa sem apagar o que já tinha


def test_coluna_de_numero_nunca_vira_programa_e_reimportar_corrige(db):
    """Planilha com "Fidelidade" (o número da conta) antes de "Programa": o programa é a coluna com nomes. Contas que
    uma importação antiga gravou com o número no lugar do programa são corrigidas importando a mesma planilha."""
    from app.mvo.contas import lancar
    from app.servicos import contas_com_numero_no_programa, limpar_programas_numero

    csv = ("Fidelizado;CPF;Fidelidade;Programa;Saldo\n"
           "Ana Paula Souza;529.982.247-25;1002151;SMILES;45.000\n"
           "Ana Paula Souza;529.982.247-25;1002152;LATAM_PASS;12000\n"
           "Bruno Lima;111.444.777-35;14354;TUDO_AZUL;8000\n").encode("utf-8")
    titulos, mapa, corpo = imp.ler(csv, "contas.csv", "contas")
    assert titulos[mapa["programa"]] == "Programa" and titulos[mapa["numero"]] == "Fidelidade"

    # o que uma versão anterior deixou: contas com o número como programa (e o "programa" 1002151 etc.)
    ana = Colaborador(nome="Ana Paula Souza", cpf="52998224725")
    db.add(ana)
    db.flush()
    errada = ContaPrograma(colaborador_id=ana.id, programa="1002151")
    db.add_all([errada, ProgramaMilhas(nome="1002151", personalizado=True),
                ProgramaMilhas(nome="99999", personalizado=True)])  # este nada usa
    db.flush()
    lancar(db, errada, "saldo_inicial", 45_000, valor=0.0, observacao="Saldo importado do Manager")
    db.commit()
    assert contas_com_numero_no_programa(db) == 1
    assert limpar_programas_numero(db) == 1  # só o que não tem conta sai
    db.commit()
    assert {p.nome for p in db.query(ProgramaMilhas).filter(ProgramaMilhas.nome.in_(["1002151", "99999"]))} == {"1002151"}

    site = _site()
    try:
        r = site.get("/precos")
        assert "1 conta com um número no lugar do programa" in r.text
        assert "1002151" not in r.text.split("Sem preço B2C geral")[-1].split("</div>")[0]

        r = site.post("/importar-manager", data={"tipo": "contas"}, files={"arquivo": ("contas.csv", csv, "text/csv")})
        assert "conta com “1002151” no lugar do programa: passa a ser Smiles" in r.text
        token = r.text.split('name="token" value="')[1].split('"')[0]
        site.post("/importar-manager/confirmar", data={"token": token, "tipo": "contas"})
        db.expire_all()
        conta = db.get(ContaPrograma, errada.id)
        assert (conta.programa, conta.numero, conta.saldo) == ("Smiles", "1002151", 45_000)  # a mesma conta, sem somar
        programas = {c.programa for c in db.query(ContaPrograma)}
        assert programas == {"Smiles", "LATAM Pass", "Azul Fidelidade"}
        assert db.query(ProgramaMilhas).filter(ProgramaMilhas.nome == "1002151").count() == 0
        assert contas_com_numero_no_programa(db) == 0
        assert "com um número no lugar do programa" not in site.get("/precos").text

        # número sozinho na coluna do programa: a linha não entra
        so_numero = "Fidelizado;CPF;Programa;Saldo\nBruno Lima;111.444.777-35;778899;1000\n".encode("utf-8")
        r = site.post("/importar-manager", data={"tipo": "contas"}, files={"arquivo": ("c.csv", so_numero, "text/csv")})
        assert "o programa “778899” é só número" in r.text
    finally:
        site.__exit__(None, None, None)


def test_emissor_do_manager(db):
    from datetime import datetime

    from app.models_mvo import Emissao

    amanda = Usuario(nome="Amanda Ketlen Barros dos Santos", login="amanda", senha_hash=gerar_hash_senha("x"))
    db.add(amanda)
    # já importadas antes, como "Manager"; uma delas com o emissor posto à mão no MVO
    db.add(Emissao(id_manager=1, localizador="AAA111", data_emissao=datetime(2025, 6, 5, 9, 0), emissor_nome="Manager"))
    db.add(Emissao(id_manager=2, localizador="BBB222", data_emissao=datetime(2025, 6, 5, 9, 0), emissor_nome="Fulano"))
    db.commit()
    linhas = [["ID emissão", "Data emissão", "Localizador", "Origem", "Destino", "Emissor"],
              [1, "05/06/2025 09:00", "AAA111", "GRU", "FOR", "Amanda Santos"],
              [2, "05/06/2025 09:00", "BBB222", "GRU", "FOR", "Amanda Santos"],
              [3, "06/06/2025 10:00", "CCC333", "FOR", "REC", "Janny  Vale"],
              [4, "06/06/2025 11:00", "DDD444", "FOR", "REC", ""]]
    titulos, mapa, corpo = imp.ler(_xlsx(linhas), "e.xlsx", "emissoes")
    assert "emissor" in mapa and "data_emissao" in mapa and "id_manager" in mapa
    imp.aplicar(db, "emissoes", imp.analisar(db, "emissoes", mapa, corpo), usuario="teste")
    db.commit()
    por_loc = {e.localizador: (e.emissor_id, e.emissor_nome) for e in db.query(Emissao)}
    assert por_loc["AAA111"] == (amanda.id, "Amanda Santos")
    assert por_loc["BBB222"] == (None, "Fulano")  # o que foi posto no MVO fica
    assert por_loc["CCC333"] == (None, "Janny Vale")  # sem usuário no MVO: fica o nome
    assert por_loc["DDD444"] == (None, "Manager")


def test_usuario_do_emissor():
    equipe = [(1, "Ana Vitória"), (2, "Amanda Ketlen Barros dos Santos"), (3, "Felype Allyson"),
              (4, "Administrador")]
    assert imp._usuario_do_emissor("Ana Vitória", equipe) == 1
    assert imp._usuario_do_emissor("Amanda Santos", equipe) == 2
    assert imp._usuario_do_emissor("Felype Allyson Silva Cavalcante", equipe) == 3
    assert imp._usuario_do_emissor("Rozalina Vitória", equipe) is None
    assert imp._usuario_do_emissor("Ana", equipe) == 1
    assert imp._usuario_do_emissor("Ana Souza", equipe) is None


def test_historico_do_manager_pedidos_compras_lancamentos_contratos(db):
    from datetime import date, datetime

    from app.models_mvo import CompraExterna, Contrato, Emissao, PedidoEmissao
    from app.mvo.contas import lancar, recalcular_conta

    ana = Colaborador(nome="Ana Paula Souza", cpf="52998224725")
    db.add(ana)
    db.flush()
    conta = ContaPrograma(colaborador_id=ana.id, programa="Smiles")
    forn = Fornecedor(nome="Fly Guru")
    db.add_all([conta, forn, Emissao(id_manager=777, localizador="QGCGAN", data_emissao=datetime(2026, 11, 23, 10),
                                     forma="fornecedor")])
    db.flush()
    lancar(db, conta, "saldo_inicial", 50_000, valor=900.0)
    db.commit()

    def importar(linhas, tipo_marcado="pessoas"):
        titulos, mapa, corpo = imp.ler(_xlsx(linhas), "h.xlsx", tipo_marcado)
        tipo = imp.detectar_tipo(titulos, corpo)
        titulos, mapa, corpo = imp.ler(_xlsx(linhas), "h.xlsx", tipo)
        itens = imp.analisar(db, tipo, mapa, corpo)
        imp.aplicar(db, tipo, itens, usuario="teste")
        db.commit()
        return tipo, itens

    pedidos = [imp.MODELOS["pedidos"][0],
               [1, "20/01/2026 08:28", "Aguardando", "hebert", "Ida e volta", "GRU", "FOR", "09/02/2026",
                "15/02/2026", "AMERICAN_AIRLINES", 2, "A - 1\nB - 2", 884.5, "nota", "Hebert", ""],
               [2, "21/01/2026 08:28", "Emitido", "x", "Simples", "FOR", "GRU", "", "", "SMILES", 1, "", "", "",
                "", 777]]
    tipo, itens = importar(pedidos)
    assert tipo == "pedidos" and [i.acao for i in itens] == ["criar", "criar"]
    p1, p2 = db.query(PedidoEmissao).order_by(PedidoEmissao.id_manager).all()
    assert (p1.status, p1.tipo_emissao, p1.qtd_passageiros, p1.preco_combinado, p1.origem) == (
        "aguardando", "ida_volta", 2, 884.5, "GRU")
    assert p2.status == "emitido" and p2.emissao_id == db.query(Emissao).one().id
    assert importar(pedidos)[1][0].acao == "ignorar"  # importar de novo não duplica
    assert db.query(PedidoEmissao).count() == 2

    compras = [imp.MODELOS["compras"][0],
               [10, "23/11/2026", "Emitida", "Fly Guru", "", "LATAM_PASS", 20002, 642.42, "Loc QGCGAN", "janny", 777],
               [11, "24/11/2026", "Cancelada", "Balcão Novo", "", "SMILES", 1000, 30, "", "", ""]]
    tipo, itens = importar(compras)
    assert tipo == "compras"
    c10, c11 = db.query(CompraExterna).order_by(CompraExterna.id_manager).all()
    assert (c10.fornecedor_id, c10.pontos, c10.valor, c10.status) == (forn.id, 20002, 642.42, "paga")
    assert c11.status == "cancelada" and c11.fornecedor_id is None and "Balcão Novo" in c11.observacao
    assert db.query(Emissao).one().fornecedor_id == forn.id  # a emissão de balcão ganhou o fornecedor

    lancs = [imp.MODELOS["lancamentos"][0],
             [100, "05/06/2025 08:40", "05/06/2025", "BUY", "ACTIVE", "Ana", "529.982.247-25", "SMILES", 25000,
              567.06, "", ""],
             [101, "06/06/2025 08:40", "06/06/2025", "EMISSION", "ACTIVE", "Ana", "529.982.247-25", "SMILES", -17000,
              "", "", 777],
             [102, "07/06/2025", "", "BUY", "CANCELED", "Ana", "529.982.247-25", "SMILES", 1000, 20, "", ""],
             [103, "07/06/2025", "", "BUY", "ACTIVE", "Fulano", "111.444.777-35", "SMILES", 1000, 20, "", ""]]
    tipo, itens = importar(lancs)
    assert tipo == "lancamentos" and [i.acao for i in itens] == ["criar", "criar", "criar", "erro"]
    hist = {l.id_manager: l for l in db.query(Lancamento).filter(Lancamento.id_manager.is_not(None))}
    assert (hist[100].tipo, hist[100].pontos, hist[100].status, hist[100].valor) == ("compra", 25000, "historico", 567.06)
    assert (hist[101].tipo, hist[101].pontos, hist[101].emissao_id) == ("emissao", -17000, db.query(Emissao).one().id)
    assert hist[102].status == "cancelado" and hist[100].data_efetivacao == date(2025, 6, 5)
    # o histórico não mexe no saldo
    db.expire_all()
    assert db.get(ContaPrograma, conta.id).saldo == 50_000
    recalcular_conta(db, db.get(ContaPrograma, conta.id))
    assert db.get(ContaPrograma, conta.id).saldo == 50_000

    contratos = [imp.MODELOS["contratos"][0],
                 [5, "Ana", "529.982.247-25", "DIAMANTE", "", "30/03/2024", "30/03/2025", 750, "ATIVO", ""]]
    tipo, itens = importar(contratos)
    k = db.query(Contrato).one()
    assert (tipo, k.colaborador_id, k.tipo, k.valor_resgate, k.data_vencimento) == (
        "contratos", ana.id, "Diamante", 750, date(2025, 3, 30))

    site = _site()
    try:
        r = site.get("/lancamentos?ver=historico")
        assert r.status_code == 200 and "histórico" in r.text and "Manager: Compra" in r.text
        assert site.get(f"/contas/{conta.id}").status_code == 200
        assert site.get("/pedidos?status=todos").status_code == 200
        assert site.get("/compras-externas").status_code == 200
        r = site.get("/importar-manager")
        assert "Lançamentos das contas (histórico" in r.text
        assert site.get("/importar-manager/modelo/lancamentos.xlsx").status_code == 200
        # pela tela: reconhece o tipo pela primeira coluna, confere e grava
        novo = [imp.MODELOS["pedidos"][0], [3] + pedidos[1][1:]]
        r = site.post("/importar-manager", data={"tipo": "pessoas"},
                      files={"arquivo": ("pedidos.xlsx", _xlsx(novo), XLSX)})
        assert "Pedidos de emissão (histórico)" in r.text and "nº 3 no Manager" in r.text
        token = r.text.split('name="token" value="')[1].split('"')[0]
        r = site.post("/importar-manager/confirmar", data={"token": token, "tipo": "pedidos"})
        assert "Importação concluída: 1 pedido(s)" in r.text
        assert db.query(PedidoEmissao).count() == 3
    finally:
        site.__exit__(None, None, None)


def test_vendedor_do_manager_so_no_cliente_final(db):
    """A planilha de emissões do Manager traz quem emitiu e quem vendeu. Para agência só existe quem emitiu; para
    cliente final (sem agência, ou "agência" do tipo B2C) entram os dois."""
    from datetime import datetime

    from app.models_mvo import Agencia, Emissao
    from app.mvo.comissoes import comissoes_do_mes
    from app.mvo.emissoes import ligar_emissores

    janny = Usuario(nome="Janny Vale", login="janny", senha_hash=gerar_hash_senha("x"), comissao_pct=10, comissao_base="venda")
    vitoria = Usuario(nome="Ana Vitória Lima", login="vitoria", senha_hash=gerar_hash_senha("x"), comissao_pct=10,
                      comissao_base="venda")
    db.add_all([janny, vitoria, Agencia(nome="Viaje Bem", tipo_negocio="B2B"),
                Agencia(nome="Alan telegram", tipo_negocio="B2C")])
    db.flush()
    # já estavam no MVO: a 1 veio do Manager sem vendedor; a 5 teve o vendedor marcado à mão no MVO
    db.add(Emissao(id_manager=1, localizador="AAA111", data_emissao=datetime(2025, 6, 5, 9, 0), emissor_id=janny.id,
                   emissor_nome="Janny Vale", preco_venda=1000.0))
    db.add(Emissao(id_manager=5, localizador="EEE555", data_emissao=datetime(2025, 6, 5, 9, 0), emissor_id=janny.id,
                   emissor_nome="Janny Vale", vendedor_id=janny.id, vendedor_ids=f"{janny.id},{vitoria.id}",
                   vendedor_nome="Janny Vale, Ana Vitória Lima", preco_venda=1000.0))
    db.commit()
    linhas = [
        ["ID emissão", "Data emissão", "Localizador", "Origem", "Destino", "Agência", "Cliente", "Emissor", "Vendedor",
         "Valor venda (R$)"],
        [1, "05/06/2025 09:00", "AAA111", "GRU", "FOR", "", "Maria Souza", "Janny Vale", "Ana Vitória", 1000],
        [2, "05/06/2025 10:00", "BBB222", "GRU", "FOR", "Viaje Bem", "", "Janny Vale", "Ana Vitória", 1000],
        [3, "05/06/2025 11:00", "CCC333", "GRU", "FOR", "", "José Lima", "Janny Vale", "janny  vale", 1000],
        [4, "05/06/2025 12:00", "DDD444", "GRU", "FOR", "Alan telegram", "", "Ana Vitória", "Janny Vale; Fulano de Tal", 1000],
        [5, "05/06/2025 09:00", "EEE555", "GRU", "FOR", "", "Carla Dias", "Janny Vale", "Ana Vitória", 1000],
        [6, "05/06/2025 13:00", "FFF666", "GRU", "FOR", "Agência Nova", "", "Janny Vale", "Ana Vitória", 1000],
        [7, "05/06/2025 14:00", "GGG777", "GRU", "FOR", "", "Rui Sá", "Ana Vitória", "", 1000],
    ]
    titulos, mapa, corpo = imp.ler(_xlsx(linhas), "e.xlsx", "emissoes")
    assert titulos[mapa["vendedores"]] == "Vendedor" and titulos[mapa["emissor"]] == "Emissor"
    assert titulos[mapa["preco_venda"]] == "Valor venda (R$)"      # "Vendedor" não é confundido com o valor da venda
    itens = imp.analisar(db, "emissoes", mapa, corpo)
    por_loc = {i.dados["localizador"]: i for i in itens}
    assert por_loc["BBB222"].dados["venda_para"] == "agencia" and por_loc["AAA111"].dados["venda_para"] == "cliente_final"
    assert any("na agência só existe quem emitiu" in m for m in por_loc["BBB222"].mensagens)
    assert not any("vendedor" in m for m in por_loc["AAA111"].mensagens)
    imp.aplicar(db, "emissoes", itens, usuario="teste")
    db.commit()
    e = {x.localizador: x for x in db.query(Emissao)}
    # cliente final: quem emitiu e quem vendeu (a emissão que já estava no MVO foi completada)
    assert (e["AAA111"].emissor_id, e["AAA111"].vendedor_id, e["AAA111"].vendedor_ids) == (janny.id, vitoria.id, str(vitoria.id))
    assert (e["AAA111"].vendeu, e["AAA111"].outro_vendedor, e["AAA111"].tipo_venda) == ("Ana Vitória", True, "Cliente final")
    # agência: só quem emitiu, mesmo com vendedor na planilha (a conhecida e a que ainda não está no MVO)
    assert (e["BBB222"].vendedor_id, e["BBB222"].vendedor_nome, e["BBB222"].vendeu, e["BBB222"].tipo_venda) == (None, None, None, "Agência")
    assert (e["FFF666"].vendedor_id, e["FFF666"].vendedor_nome) == (None, None)
    # o vendedor é a própria pessoa que emitiu: não há vendedor à parte
    assert (e["CCC333"].vendedor_id, e["CCC333"].vendedor_nome, e["CCC333"].vendeu) == (None, None, "Janny Vale")
    # "agência" B2C é cliente final; um dos vendedores não tem acesso ao MVO: ficam os nomes
    assert (e["DDD444"].vendedor_id, e["DDD444"].vendedor_ids, e["DDD444"].vendedor_nome) == (None, None, "Janny Vale, Fulano de Tal")
    assert e["DDD444"].tipo_venda == "Cliente final"
    # o vendedor marcado no MVO não muda; sem vendedor na planilha, vale quem emitiu
    assert e["EEE555"].vendedor_ids == f"{janny.id},{vitoria.id}"
    assert (e["GGG777"].vendedor_nome, e["GGG777"].vendeu) == (None, "Ana Vitória")

    # comissões de junho/2025: a venda é de quem vendeu no cliente final e de quem emitiu na agência
    linhas_c = {l.vendedor_nome: l for l in comissoes_do_mes(db, 2025, 6)}
    assert linhas_c["Janny Vale"].vendido == 1000 + 1000 + 1000 + 500 + 500      # BBB, FFF, CCC, 1/2 DDD, 1/2 EEE
    assert linhas_c["Ana Vitória Lima"].vendido == 1000 + 500 + 1000             # AAA, 1/2 EEE, GGG
    assert linhas_c["Fulano de Tal"].vendido == 500 and linhas_c["Fulano de Tal"].vendedor_id is None

    # a pessoa que só tinha o nome ganha acesso: a emissão passa a apontar para os usuários
    fulano = Usuario(nome="Fulano de Tal", login="fulano", senha_hash=gerar_hash_senha("x"))
    db.add(fulano)
    assert ligar_emissores(db) == 1
    db.commit()
    db.refresh(e["DDD444"])
    assert (e["DDD444"].vendedor_id, e["DDD444"].vendedor_ids) == (janny.id, f"{janny.id},{fulano.id}")
    # importar de novo não muda nada
    imp.aplicar(db, "emissoes", imp.analisar(db, "emissoes", mapa, corpo), usuario="teste")
    db.commit()
    db.expire_all()
    assert db.query(Emissao).count() == 7
    assert (e["AAA111"].vendedor_ids, e["DDD444"].vendedor_ids) == (str(vitoria.id), f"{janny.id},{fulano.id}")


def test_vendedor_1_e_vendedor_2_do_manager(db):
    """No Manager a venda para cliente final tem "Vendedor 1" e "Vendedor 2" (o nome vem com o grupo de comissão
    depois de um traço: "Janny Vale - null"). Os dois entram como quem vendeu."""
    from app.models_mvo import Emissao

    ana = Usuario(nome="Ana Vitória", login="ana", senha_hash=gerar_hash_senha("x"))
    janny = Usuario(nome="Janny Vale", login="janny", senha_hash=gerar_hash_senha("x"))
    db.add_all([ana, janny])
    db.commit()
    linhas = [["ID emissão", "Data emissão", "Localizador", "Origem", "Destino", "Cliente", "Emissor", "Vendedor 1", "Vendedor 2",
               "Valor venda (R$)"],
              [1, "01/12/2026 14:23", "KXYOSW", "FOR", "LIS", "Carla Dias", "Ana Vitória", "Ana Vitória - null", "Janny Vale - null", 2865],
              [2, "02/12/2026 10:00", "ABC123", "FOR", "GRU", "Rui Sá", "Ana Vitória", "Janny Vale - null", "", 900],
              [3, "02/12/2026 11:00", "DEF456", "FOR", "GRU", "Bia Lima", "Ana Vitória", "Ana Vitória - null", "", 700]]
    titulos, mapa, corpo = imp.ler(_xlsx(linhas), "e.xlsx", "emissoes")
    assert (titulos[mapa["vendedores"]], titulos[mapa["vendedores2"]], titulos[mapa["preco_venda"]]) == (
        "Vendedor 1", "Vendedor 2", "Valor venda (R$)")
    imp.aplicar(db, "emissoes", imp.analisar(db, "emissoes", mapa, corpo), usuario="teste")
    db.commit()
    e = {x.localizador: x for x in db.query(Emissao)}
    assert (e["KXYOSW"].vendedor_nome, e["KXYOSW"].vendedor_ids) == ("Ana Vitória, Janny Vale", f"{ana.id},{janny.id}")
    assert (e["ABC123"].vendedor_nome, e["ABC123"].vendedor_id, e["ABC123"].vendeu) == ("Janny Vale", janny.id, "Janny Vale")
    assert (e["DEF456"].vendedor_nome, e["DEF456"].vendeu) == (None, "Ana Vitória")     # vendedor = quem emitiu
    assert imp._nomes_de_pessoas("Janny Vale - null; Ana Vitória - Grupo A") == ["Janny Vale", "Ana Vitória - Grupo A"]


def test_agente_do_manager_pela_coluna_requisitante(db):
    """A coluna "Requisitante" (ou "Agente") da planilha de emissões vira o agente: quem pediu na agência."""
    from datetime import datetime

    from app.models_mvo import Agencia, Emissao

    db.add(Agencia(nome="Viaje Bem", tipo_negocio="B2B"))
    db.add(Emissao(id_manager=1, localizador="AAA111", data_emissao=datetime(2025, 6, 5, 9, 0), emissor_nome="Manager"))
    db.commit()
    linhas = [["ID emissão", "Data emissão", "Localizador", "Origem", "Destino", "Agência", "Requisitante", "Cliente", "Emissor"],
              [1, "05/06/2025 09:00", "AAA111", "GRU", "FOR", "Viaje Bem", "Carla  Souza", "", "Amanda Santos"],
              [2, "05/06/2025 10:00", "BBB222", "GRU", "FOR", "", "João Pereira", "João Pereira", "Amanda Santos"],
              [3, "05/06/2025 11:00", "CCC333", "GRU", "FOR", "Viaje Bem", "", "", "Amanda Santos"]]
    titulos, mapa, corpo = imp.ler(_xlsx(linhas), "e.xlsx", "emissoes")
    assert titulos[mapa["agente"]] == "Requisitante" and titulos[mapa["agencia"]] == "Agência"
    imp.aplicar(db, "emissoes", imp.analisar(db, "emissoes", mapa, corpo), usuario="teste")
    db.commit()
    e = {x.localizador: x for x in db.query(Emissao)}
    assert e["AAA111"].agente == "Carla Souza" and e["AAA111"].agencia_id is not None      # completou a que já existia
    assert (e["BBB222"].agente, e["BBB222"].cliente_nome) == (None, "João Pereira")       # sem agência não há agente
    assert e["CCC333"].agente is None
