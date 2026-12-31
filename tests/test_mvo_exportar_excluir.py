"""Exportar listas em planilha (com filtros, registrado; senhas só na Disponibilidade, para quem pode vê-las) e excluir
cadastros sem quebrar o histórico."""
import io
import re
import zipfile

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app.main import app
from app.models import Cliente, Usuario
from app.models_mvo import (
    Colaborador,
    CompraExterna,
    ContaPrograma,
    Contrato,
    Emissao,
    Fornecedor,
    Lancamento,
    PedidoEmissao,
    RegistroAcesso,
)
from app.cripto import cifrar
from app.mvo.contas import lancar, transferir
from app.mvo.emissoes import cancelar_emissao, criar_emissao
from app.servicos import gerar_hash_senha

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _entrar(login, senha="senha123"):
    site = TestClient(app)
    site.__enter__()
    assert site.post("/login", data={"login": login, "senha": senha}).status_code == 200
    return site


@pytest.fixture()
def equipe(db):
    for login, papel in (("gestora", "gestor"), ("emissor", "emissor"), ("atendente", "atendente")):
        db.add(Usuario(nome=login.title(), login=login, senha_hash=gerar_hash_senha("senha123"), papel=papel))
    db.commit()
    sites = {"admin": _entrar("admin", "admin123")}
    for login in ("gestora", "emissor", "atendente"):
        sites[login] = _entrar(login)
    yield sites
    for s in sites.values():
        s.__exit__(None, None, None)


def _planilha(resposta) -> list[list]:
    assert resposta.status_code == 200, resposta.text[:300]
    assert resposta.headers["content-type"].startswith(XLSX)
    assert "attachment" in resposta.headers["content-disposition"]
    ws = load_workbook(io.BytesIO(resposta.content)).active
    return [[c.value for c in linha] for linha in ws.iter_rows()]


def _csv(resposta) -> list[list[str]]:
    import csv

    assert resposta.status_code == 200, resposta.text[:300]
    assert resposta.headers["content-type"].startswith("text/csv")
    assert resposta.headers["content-disposition"].endswith('.csv"')
    assert resposta.content.startswith("\ufeff".encode())  # BOM: o Excel abre os acentos certos
    return list(csv.reader(io.StringIO(resposta.content.decode("utf-8-sig")), delimiter=";"))


def _conta(db, nome="Ana Souza", cpf="52998224725", programa="Smiles", pontos=0, valor=None) -> ContaPrograma:
    col = db.query(Colaborador).filter_by(nome=nome).first() or Colaborador(nome=nome, cpf=cpf)
    conta = ContaPrograma(colaborador=col, programa=programa)
    db.add(conta)
    db.flush()
    if pontos:
        lancar(db, conta, "compra", pontos, valor=valor)
    db.commit()
    return conta


def test_exportar_colaboradores_e_contas(db, equipe):
    adm, emissor = equipe["admin"], equipe["emissor"]
    conta = _conta(db, pontos=50_000, valor=850)
    conta.login_cripto, conta.senha_cripto = cifrar("ana.login"), cifrar("SenhaSecreta#9")
    db.add(Colaborador(nome="=1+1", cpf="11144477735", ativo=False))  # texto com "=" não vira fórmula
    db.commit()

    assert "Exportar planilha" in adm.get("/colaboradores").text
    linhas = _planilha(adm.get("/colaboradores?ver=todos&formato=xlsx"))
    assert linhas[0][:3] == ["Nome", "CPF", "RG"]
    nomes = [l[0] for l in linhas[1:]]
    assert nomes == ["=1+1", "Ana Souza"] and linhas[2][1] == "529.982.247-25"
    assert [l[0] for l in _planilha(adm.get("/colaboradores?ver=ativos&formato=xlsx"))[1:]] == ["Ana Souza"]  # filtro

    resposta = adm.get("/contas?formato=xlsx")
    linhas = _planilha(resposta)
    titulos = linhas[0]
    assert "Custo médio (R$ por milheiro)" in titulos and "Login salvo" in titulos
    assert linhas[1][titulos.index("Saldo")] == 50_000 and linhas[1][titulos.index("Login salvo")] == "Sim"
    conteudo = b"".join(zipfile.ZipFile(io.BytesIO(resposta.content)).read(n)
                        for n in zipfile.ZipFile(io.BytesIO(resposta.content)).namelist())
    assert b"SenhaSecreta" not in conteudo and b"ana.login" not in conteudo  # senhas nunca vão para a planilha

    registro = db.query(RegistroAcesso).filter_by(acao="exportacao").all()
    assert len(registro) == 3 and "Programas (contas): 1 linha(s)" in registro[-1].detalhe

    # a mesma lista em CSV: ponto e vírgula, vírgula nos decimais, texto com "=" protegido, sem senhas
    assert "formato=csv" in adm.get("/colaboradores").text
    linhas = _csv(adm.get("/colaboradores?ver=todos&formato=csv"))
    assert linhas[0][:3] == ["Nome", "CPF", "RG"] and [l[0] for l in linhas[1:]] == ["'=1+1", "Ana Souza"]
    resposta = adm.get("/contas?formato=csv")
    linhas = _csv(resposta)
    titulos = linhas[0]
    assert linhas[1][titulos.index("Saldo")] == "50000"
    assert linhas[1][titulos.index("Custo médio (R$ por milheiro)")] == "17,00"
    assert b"SenhaSecreta" not in resposta.content and b"ana.login" not in resposta.content
    assert db.query(RegistroAcesso).filter_by(acao="exportacao").order_by(RegistroAcesso.id.desc()).first(
    ).detalhe == "Programas (contas): 1 linha(s) em CSV"
    # o Emissor também exporta (decisão de 11/12/2026); o Atendente não
    assert emissor.get("/colaboradores?formato=csv").status_code == 200
    assert "Exportar planilha" in emissor.get("/colaboradores").text
    assert emissor.get("/colaboradores?formato=xlsx").status_code == 200
    # mas a planilha da Disponibilidade só sai com logins e senhas para quem também opera o Manager
    assert b"SenhaSecreta" not in emissor.get("/disponibilidade?formato=csv").content
    assert equipe["atendente"].get("/clientes?formato=xlsx").status_code == 403
    assert _planilha(equipe["gestora"].get("/colaboradores?formato=xlsx"))[1][0] == "Ana Souza"


def test_disponibilidade_exporta_logins_e_senhas(db, equipe, monkeypatch):
    from app.permissoes import PAPEIS, PERMISSOES

    adm = equipe["admin"]
    ana = _conta(db, pontos=50_000, valor=850)
    ana.login_cripto, ana.senha_cripto = cifrar("ana.login"), cifrar("=Senha#9")  # "=" não vira fórmula
    bia = _conta(db, nome="Bia Lima", cpf="11144477735", pontos=30_000, valor=500)
    bia.login_cripto, bia.senha_cripto = cifrar("bia.login"), "gAAAA-cifrado-com-outra-chave"
    _conta(db, nome="Caio Reis", cpf="39053344705", pontos=20_000, valor=300)  # sem login salvo
    db.commit()

    assert "logins e senhas das contas" in adm.get("/disponibilidade").text  # o botão avisa
    resposta = adm.get("/disponibilidade?programa=Smiles&formato=xlsx")
    assert "disponibilidade-com-logins-e-senhas" in resposta.headers["content-disposition"]
    linhas = _planilha(resposta)
    titulos = linhas[0]
    assert titulos[:6] == ["Colaborador", "CPF", "Classificação", "Programa", "Login", "Senha"]
    credenciais = {l[0]: (l[4], l[5]) for l in linhas[1:]}
    assert credenciais == {"Ana Souza": ("ana.login", "=Senha#9"),
                           "Bia Lima": ("bia.login", "ilegível: digite de novo na conta"), "Caio Reis": (None, None)}
    ws = load_workbook(io.BytesIO(resposta.content)).active
    linha_ana = [l[0] for l in linhas].index("Ana Souza") + 1
    assert ws.cell(row=linha_ana, column=6).data_type == "s"  # texto, não fórmula
    registro = db.query(RegistroAcesso).filter_by(acao="exportacao").one()
    assert registro.detalhe.startswith("Disponibilidade (com logins e senhas): 3 linha(s)")

    # quem pode exportar mas não pode ver senhas leva a planilha sem elas
    monkeypatch.setitem(PAPEIS["gestor"], "permissoes", set(PERMISSOES) - {"usuarios", "senhas"})
    gestora = equipe["gestora"]
    assert "logins e senhas das contas" not in gestora.get("/disponibilidade").text
    resposta = gestora.get("/disponibilidade?formato=xlsx")
    linhas = _planilha(resposta)
    assert "Login" not in linhas[0] and "Senha" not in linhas[0] and "senhas" not in resposta.headers["content-disposition"]
    conteudo = b"".join(zipfile.ZipFile(io.BytesIO(resposta.content)).read(n)
                        for n in zipfile.ZipFile(io.BytesIO(resposta.content)).namelist())
    assert b"Senha#9" not in conteudo and b"ana.login" not in conteudo
    assert db.query(RegistroAcesso).filter_by(acao="exportacao").order_by(RegistroAcesso.id.desc()).first(
    ).detalhe.startswith("Disponibilidade: 3 linha(s)")

    # em CSV, login e senha vão exatamente como são (sem o apóstrofo da proteção contra fórmula)
    monkeypatch.undo()
    resposta = adm.get("/disponibilidade?formato=csv")
    assert "disponibilidade-com-logins-e-senhas" in resposta.headers["content-disposition"]
    linhas = _csv(resposta)
    assert linhas[0][4:6] == ["Login", "Senha"]
    assert {l[0]: (l[4], l[5]) for l in linhas[1:]}["Ana Souza"] == ("ana.login", "=Senha#9")


def test_toda_lista_com_botao_exporta(db, equipe):
    """Cada página com o botão "Exportar planilha" (Alertas e Manager) entrega uma planilha válida."""
    adm = equipe["admin"]
    conta = _conta(db, pontos=40_000, valor=700)
    e = criar_emissao(db, conta=conta, pontos=10_000, preco_venda=500, passageiros=[("Maria Lima", "12345678909")],
                      localizador="ABC123")
    db.add_all([Fornecedor(nome="Balcão"), Contrato(colaborador_id=conta.colaborador_id, tipo="OURO"),
                PedidoEmissao(requisitante_nome="Paulo", origem="FOR", destino="LIS"),
                CompraExterna(programa="Smiles", pontos=1000, valor=20)])
    db.commit()
    paginas = set()
    for inicio in ("/", "/manager"):
        html = adm.get(inicio).text
        inicio_menu = html.index('<nav class="menu"')  # tem id="menu-principal" para o botão Menu do celular
        menu = html[inicio_menu:html.index("</nav>", inicio_menu)]
        paginas |= {l for l in re.findall(r'href="(/[^"#?]*)"', menu) if l != "/sair"}
    paginas |= {"/equipe/registro", "/emissoes?de=2020-01-01"}
    exportadas = 0
    for pagina in sorted(paginas):
        html = adm.get(pagina).text
        achado = re.search(r'href="([^"]*formato=xlsx[^"]*)"', html)
        if not achado:
            continue
        linhas = _planilha(adm.get(achado.group(1).replace("&amp;", "&")))
        assert linhas and linhas[0][0], pagina
        em_csv = re.search(r'href="([^"]*formato=csv[^"]*)"', html)  # o botão CSV ao lado, com os mesmos filtros
        assert em_csv and em_csv.group(1).replace("formato=csv", "formato=xlsx") == achado.group(1), pagina
        assert _csv(adm.get(em_csv.group(1).replace("&amp;", "&")))[0] == linhas[0], pagina
        exportadas += 1
    assert exportadas >= 20, exportadas
    linhas = _planilha(adm.get("/emissoes?de=2020-01-01&formato=xlsx"))
    assert linhas[1][linhas[0].index("Localizador")] == "ABC123"
    assert linhas[1][linhas[0].index("CPFs dos passageiros")] == "123.456.789-09"
    assert e.id


def test_conta_e_colaborador_nao_se_excluem(db, equipe):
    """31/12/2026: conta de programa e colaborador não são apagados por ninguém, nem vazios nem com tudo cancelado."""
    adm = equipe["admin"]
    vazia = _conta(db, "Teste Errado", "39053344705")                       # cadastrada por engano, sem nada
    conta = _conta(db, pontos=50_000, valor=850)
    db.add(Contrato(colaborador_id=conta.colaborador_id, tipo="OURO"))
    e = criar_emissao(db, conta=conta, pontos=10_000, preco_venda=500)
    db.commit()
    cancelar_emissao(db, e)
    db.commit()
    lancamentos = db.query(Lancamento).count()
    for cliente in (adm, equipe["gestora"]):
        assert "Conta de programa não se exclui, nem vazia" in cliente.post(f"/contas/{vazia.id}/excluir").text
        assert "Conta de programa não se exclui" in cliente.post(f"/contas/{conta.id}/excluir").text
        assert "Colaborador não se exclui" in cliente.post(f"/colaboradores/{vazia.colaborador_id}/excluir").text
        assert "Colaborador não se exclui" in cliente.post(f"/colaboradores/{conta.colaborador_id}/excluir").text
    db.expunge_all()
    assert db.query(ContaPrograma).count() == 2 and db.query(Colaborador).count() == 2 and db.query(Contrato).count() == 1
    assert db.query(Lancamento).count() == lancamentos and db.get(Emissao, e.id).conta_id == conta.id
    # os botões saíram das telas; desativar continua lá
    tela = adm.get(f"/contas/{conta.id}").text
    assert f"/contas/{conta.id}/excluir" not in tela and "Excluir conta" not in tela and "Conta ativa" in tela
    tela = adm.get(f"/colaboradores/{conta.colaborador_id}").text
    assert "Excluir colaborador" not in tela and "Colaborador ativo" in tela
    assert adm.post("/contas/99999/excluir").status_code == 404


def test_emissao_fornecedor_pedido_e_compra_nao_se_excluem(db, equipe):
    """31/12/2026: emissão (mesmo cancelada), fornecedor, pedido e compra externa ficam sempre no histórico."""
    adm = equipe["admin"]
    forn = Fornecedor(nome="Balcão Usado")
    vazio = Fornecedor(nome="Balcão Novo")
    db.add_all([forn, vazio])
    db.commit()
    conta = _conta(db)
    lancar(db, conta, "compra", 10_000, valor=170, fornecedor_id=forn.id)
    db.commit()
    for f in (forn, vazio):
        assert "Fornecedor não se exclui" in adm.post(f"/fornecedores/{f.id}/excluir").text
    assert db.query(Fornecedor).count() == 2 and "Excluir fornecedor" not in adm.get(f"/fornecedores/{vazio.id}").text

    cliente = Cliente(nome="Maria Cliente", telefone="5585999990000")
    db.add(cliente)
    db.commit()
    pedido = PedidoEmissao(requisitante_nome="Maria", cliente_id=cliente.id, origem="FOR", destino="GRU")
    db.add(pedido)
    db.flush()
    e = criar_emissao(db, conta=conta, pontos=5_000, preco_venda=300, cliente_id=cliente.id, cliente_nome=cliente.nome,
                      pedido_id=pedido.id, localizador="CANC01")
    pedido.emissao_id, pedido.status = e.id, "emitido"
    db.commit()
    r = adm.post(f"/manager/clientes/{cliente.id}/excluir")
    assert "As emissões dele continuam registradas com o nome" in r.text
    db.expire_all()
    assert (db.get(Emissao, e.id).cliente_id, db.get(Emissao, e.id).cliente_nome) == (None, "Maria Cliente")

    emissao_id, pedido_id = e.id, pedido.id
    adm.post(f"/emissoes/{emissao_id}/cancelar")
    for cliente_http in (adm, equipe["gestora"]):
        assert "Emissão não se exclui" in cliente_http.post(f"/emissoes/{emissao_id}/excluir").text
    assert "Pedido de emissão não se exclui" in adm.post(f"/pedidos/{pedido_id}/excluir").text
    db.expunge_all()
    assert db.get(Emissao, emissao_id).status == "cancelada" and db.get(PedidoEmissao, pedido_id).emissao_id == emissao_id
    assert db.query(Lancamento).filter_by(tipo="emissao", status="cancelado").count() == 1   # o lançamento também fica
    assert db.query(ContaPrograma).one().saldo == 10_000  # os pontos da emissão voltaram
    # a cancelada aparece na lista de emissões sem trocar filtro, para todos os cargos, com o marcador
    for cliente_http in (adm, equipe["gestora"], equipe["emissor"]):
        lista = cliente_http.get("/emissoes").text
        if cliente_http is not equipe["emissor"]:                           # o emissor só vê as que ele emitiu
            assert "CANC01" in lista and "em-cancelada" in lista and ">Cancelada<" in lista
        assert 'value="todas" selected' in lista
    assert "Excluir emissão" not in adm.get(f"/emissoes/{emissao_id}").text
    assert "CANC01" not in adm.get("/emissoes?ver=ativas").text and "CANC01" in adm.get("/emissoes?ver=canceladas").text
    # compra externa: "excluir" cancela e ela continua na lista
    compra = CompraExterna(programa="Livelo", pontos=1000, valor=30, status="paga")
    db.add(compra)
    db.commit()
    assert "Compra cancelada. Ela continua na lista" in adm.post(f"/compras-externas/{compra.id}/excluir").text
    db.expire_all()
    assert db.get(CompraExterna, compra.id).status == "cancelada"

    # acessos: não exclui a si mesmo nem o último administrador; os outros sim
    admin = db.query(Usuario).filter_by(login="admin").one()
    assert "seu próprio acesso" in adm.post(f"/equipe/{admin.id}/excluir").text
    emissor_id = db.query(Usuario).filter_by(login="emissor").one().id
    assert "Acesso de Emissor excluído" in adm.post(f"/equipe/{emissor_id}/excluir").text
    db.expunge_all()
    assert db.query(Usuario).filter_by(login="emissor").count() == 0
    # o Gestor cuida da Equipe, mas não exclui o Administrador
    assert "Só um Administrador" in equipe["gestora"].post(f"/equipe/{admin.id}/excluir").text
    assert db.query(Usuario).filter_by(login="admin").count() == 1
    assert {r.acao for r in db.query(RegistroAcesso)} >= {"exclusao"}
