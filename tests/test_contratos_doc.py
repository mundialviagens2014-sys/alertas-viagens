"""Contratos feitos pelo MVO (11/12): modelos, preenchimento com os dados do cadastro, PDF, link de aceite e a
página pública (sem login), com o registro de nome, CPF, data, IP e o código do texto aceito."""
import io
import json
from datetime import date

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models import Usuario
from app.models_mvo import Agencia, Colaborador, Contrato, DocumentoContrato, Emissao, EmissaoPassageiro, ModeloContrato
from app.mvo import contratos_doc as cd
from app.servicos import gerar_hash_senha

CPF = "52998224725"


def _entrar(login, senha="senha123"):
    site = TestClient(app)
    site.__enter__()
    assert site.post("/login", data={"login": login, "senha": senha}).status_code == 200
    return site


@pytest.fixture
def admin():
    site = _entrar("admin", "admin123")
    yield site
    site.__exit__(None, None, None)


def test_extenso_e_formatos():
    assert cd.extenso(1) == "um real"
    assert cd.extenso(1500) == "mil e quinhentos reais"
    assert cd.extenso(2389.5) == "dois mil, trezentos e oitenta e nove reais e cinquenta centavos"
    assert cd.extenso(1_000_000) == "um milhão de reais"
    assert cd.extenso(0.01) == "um centavo"
    assert cd.data_extenso(date(2026, 12, 11)) == "11 de dezembro de 2026"
    assert cd.reais(1234.5) == "R$ 1.234,50"


def test_cpf_e_cnpj():
    assert cd.documento_valido("529.982.247-25")
    assert not cd.documento_valido("529.982.247-24")
    assert not cd.documento_valido("111.111.111-11")
    assert cd.documento_valido("11.222.333/0001-81")


def test_preencher_deixa_linha_no_que_falta():
    texto = "Eu, {nome}, CPF {CPF}, moro em {endereco}."
    assert cd.campos_do_texto(texto) == ["nome", "cpf", "endereco"]
    assert cd.preencher(texto, {"nome": "Ana", "cpf": "529"}) == f"Eu, Ana, CPF 529, moro em {cd.BRANCO}."


def test_importa_word_e_pdf():
    from docx import Document

    d = Document()
    d.add_paragraph("CLÁUSULA 1")
    d.add_paragraph("O contratante   Fulano paga.")
    saida = io.BytesIO()
    d.save(saida)
    assert cd.texto_de_arquivo(saida.getvalue(), "contrato.docx") == "CLÁUSULA 1\n\nO contratante Fulano paga."
    with pytest.raises(ValueError):
        cd.texto_de_arquivo(b"x", "contrato.doc")


def test_contrato_com_colaborador_do_comeco_ao_aceite(db, admin):
    col = Colaborador(nome="Ana Souza", cpf=CPF, telefone="85999990000", pix="ana@exemplo.com", cidade="Fortaleza", estado="CE")
    db.add(col)
    db.flush()
    k = Contrato(colaborador_id=col.id, programa="Smiles", tipo="Fidelizado", status="ativo", data_inicio=date(2026, 1, 1),
                 data_vencimento=date(2026, 12, 31), valor_resgate=1500)
    db.add(k)
    db.commit()

    # dados da agência e os modelos de exemplo
    admin.post("/contratos/modelos/agencia", data={"agencia_razao_social": "Mundial Viagens LTDA", "agencia_cnpj": "11.222.333/0001-81",
                                                   "agencia_cidade": "Fortaleza", "agencia_estado": "CE"})
    admin.post("/contratos/modelos/exemplos")
    modelo = db.query(ModeloContrato).filter_by(tipo="colaborador").one()

    r = admin.get(f"/contratos/documentos/novo?tipo=colaborador&colaborador_id={col.id}")
    assert r.status_code == 200 and "Fidelizado · Smiles" in r.text
    r = admin.post("/contratos/documentos/novo", data={"modelo_id": modelo.id, "colaborador_id": col.id, "contrato_id": k.id},
                   follow_redirects=False)
    assert r.status_code == 303
    doc = db.query(DocumentoContrato).one()
    dados = json.loads(doc.dados)
    assert dados["nome"] == "Ana Souza" and dados["cpf"] == "529.982.247-25" and dados["valor"] == "R$ 1.500,00"
    assert dados["valor_extenso"] == "mil e quinhentos reais" and dados["agencia_cnpj"] == "11.222.333/0001-81"

    pagina = admin.get(f"/contratos/documentos/{doc.id}").text
    assert "Mundial Viagens LTDA" in pagina and 'data-campo="rg" data-rotulo="RG" aria-label="RG"></span>' in pagina   # em branco: trecho vazio, destacado

    # enviar com campo em branco pede confirmação; com "mesmo assim" o texto fica fixo
    admin.post(f"/contratos/documentos/{doc.id}", data={"acao": "enviar", "campo_rg": "2000"})
    db.refresh(doc)
    assert doc.status == "rascunho" and json.loads(doc.dados)["rg"] == "2000"
    admin.post(f"/contratos/documentos/{doc.id}", data={"acao": "enviar", "mesmo_assim": "1"})
    db.refresh(doc)
    assert doc.status == "enviado" and doc.impressao == cd.impressao_digital(doc.texto_final)
    assert "RG 2000" in doc.texto_final

    # PDF interno
    r = admin.get(f"/contratos/documentos/{doc.id}/pdf")
    assert r.status_code == 200 and r.content.startswith(b"%PDF")

    # a página pública, sem login
    with TestClient(app) as pessoa:
        r = pessoa.get(f"/contrato/{doc.token}")
        assert r.status_code == 200 and "Ana Souza" in r.text and "<script" not in r.text.lower()
        assert "form-action 'self'" in r.headers["content-security-policy"]
        r = pessoa.post(f"/contrato/{doc.token}/aceitar", data={"nome": "Ana Souza", "documento": "52998224724",
                                                               "li_e_aceito": "1", "impressao": doc.impressao},
                        follow_redirects=False)
        assert r.headers["location"].endswith("erro=documento")
        r = pessoa.post(f"/contrato/{doc.token}/aceitar", data={"nome": "Ana Souza", "documento": CPF,
                                                               "li_e_aceito": "1", "impressao": "outro"},
                        follow_redirects=False)
        assert r.headers["location"].endswith("erro=mudou")
        r = pessoa.post(f"/contrato/{doc.token}/aceitar", data={"nome": "Ana  Souza", "documento": "529.982.247-25",
                                                               "li_e_aceito": "1", "impressao": doc.impressao},
                        headers={"User-Agent": "Teste/1.0"})
        assert "Contrato aceito" in r.text
        assert pessoa.get(f"/contrato/{doc.token}/pdf").content.startswith(b"%PDF")
    db.refresh(doc)
    assert doc.status == "aceito" and doc.aceito_nome == "Ana Souza" and doc.aceito_documento == CPF
    assert doc.aceito_navegador == "Teste/1.0" and doc.aceito_em

    # aceito não volta para rascunho nem se exclui
    admin.post(f"/contratos/documentos/{doc.id}/rascunho")
    admin.post(f"/contratos/documentos/{doc.id}/excluir")
    db.refresh(doc)
    assert doc.status == "aceito"
    assert "Aceito eletronicamente" in _texto_pdf(cd.pdf(doc, cd.dados_agencia(db)))


def _liso(html: str) -> str:
    """A página do rascunho sem as marcas dos trechos em que se escreve (para conferir o texto corrido)."""
    import re

    return re.sub(r'<span class="campo-vivo"[^>]*>(.*?)</span>', r"\1", html)


def _texto_pdf(conteudo: bytes) -> str:
    from pypdf import PdfReader

    return " ".join(p.extract_text() for p in PdfReader(io.BytesIO(conteudo)).pages)


def test_contrato_com_cliente_pela_emissao(db, admin):
    admin.post("/contratos/modelos/exemplos")
    e = Emissao(cliente_nome="Carlos Lima", origem="FOR", destino="LIS", tipo_viagem="ida_volta", data_ida=date(2027, 2, 1),
                data_volta=date(2027, 2, 20), companhia="TAP", localizador="ABC123", preco_venda=4000, taxa_embarque=250.5,
                metodo_pagamento="PIX", pontos=100000, programa="Smiles")
    db.add(e)
    db.flush()
    db.add(EmissaoPassageiro(emissao_id=e.id, nome="Carlos Lima"))
    db.commit()
    modelo = db.query(ModeloContrato).filter_by(tipo="cliente").one()
    assert "Carlos Lima" in admin.get(f"/contratos/documentos/novo?tipo=cliente&emissao_id={e.id}").text
    admin.post("/contratos/documentos/novo", data={"modelo_id": modelo.id, "emissao_id": e.id})
    doc = db.query(DocumentoContrato).one()
    dados = json.loads(doc.dados)
    assert dados["valor"] == "R$ 4.250,50" and dados["localizador"] == "ABC123" and dados["passageiros"] == "Carlos Lima"
    assert "Fortaleza – Lisboa (ida e volta)" == dados["trecho"] and doc.emissao_id == e.id


def test_contrato_com_agencia_e_link_de_rascunho_nao_abre(db, admin):
    admin.post("/contratos/modelos/exemplos")
    ag = Agencia(nome="Viaja Bem", razao_social="Viaja Bem Turismo LTDA", documento="11222333000181", cidade="Recife", estado="PE")
    db.add(ag)
    db.commit()
    modelo = db.query(ModeloContrato).filter_by(tipo="agencia").one()
    admin.post("/contratos/documentos/novo", data={"modelo_id": modelo.id, "agencia_id": ag.id})
    doc = db.query(DocumentoContrato).one()
    assert json.loads(doc.dados)["cnpj"] == "11.222.333/0001-81"
    with TestClient(app) as pessoa:
        assert pessoa.get(f"/contrato/{doc.token}").status_code == 404   # rascunho: o link ainda não abre
    admin.post(f"/contratos/documentos/{doc.id}", data={"acao": "enviar", "mesmo_assim": "1"})
    admin.post(f"/contratos/documentos/{doc.id}/cancelar")
    with TestClient(app) as pessoa:
        assert pessoa.get(f"/contrato/{doc.token}").status_code == 404   # cancelado: o link para de abrir
    for url in ("/contratos/documentos", "/contratos/modelos", f"/contratos/modelos/{modelo.id}", "/contratos"):
        assert admin.get(url).status_code == 200, url


def test_importar_modelo_e_permissao(db, admin):
    from docx import Document

    d = Document()
    d.add_paragraph("CONTRATO")
    d.add_paragraph("Contratante: {nome}, CPF {cpf}, cláusula {multa_especial}.")
    saida = io.BytesIO()
    d.save(saida)
    r = admin.post("/contratos/modelos/importar", data={"tipo": "cliente"},
                   files={"arquivo": ("Contrato Mundial.docx", saida.getvalue(),
                                      "application/vnd.openxmlformats-officedocument.wordprocessingml.document")})
    m = db.query(ModeloContrato).one()
    assert m.nome == "Contrato Mundial" and m.tipo == "cliente" and "{multa_especial}" in m.texto
    assert "{multa_especial}" in r.text   # campo que o MVO não conhece fica avisado

    db.add(Usuario(nome="Atendente", login="atendente", senha_hash=gerar_hash_senha("senha123"), papel="atendente"))
    db.commit()
    site = _entrar("atendente")
    try:
        assert site.get("/contratos/documentos", follow_redirects=False).status_code in (302, 303, 403)
    finally:
        site.__exit__(None, None, None)


def test_clausulas_opcionais_e_renumeracao():
    """[[nome]] … [[/nome]] só entra com a opção ligada; [[sem nome]] é o contrário; sem a cláusula do meio, as
    seguintes sobem nos títulos, nos itens e nas citações (os valores em dinheiro não mudam)."""
    texto = ("QUADRO\n\n[[hospedagem]]Hospedagem (Cláusula 2): {hotel_valor}[[/hospedagem]][[sem hospedagem]]Hospedagem: não[[/sem hospedagem]]\n\n"
             "CLÁUSULA 1 – OBJETO\n\n1.1. Vale R$ 3.675,00, conforme as Cláusulas 3 a 4 e o item 4.2.\n\n"
             "[[hospedagem]]\nCLÁUSULA 2 – HOSPEDAGEM\n\n2.1. Hotel {hotel_nome}.\n[[/hospedagem]]\n\n"
             "[[seguro]]\nCLÁUSULA 3 – SEGURO\n\n3.1. Operadora {seguro_operadora}.\n[[/seguro]]\n\n"
             "CLÁUSULA 4 – GERAIS\n\n4.1. Ver a Cláusula 3.1.\n\n4.2. Foro.")
    assert cd.opcionais_do_texto(texto) == ["hospedagem", "seguro"]
    tudo = cd.aplicar_opcionais(texto, {"hospedagem", "seguro"})
    assert "[[" not in tudo and "Hospedagem (Cláusula 2): {hotel_valor}" in tudo and "Hospedagem: não" not in tudo
    assert "\n\nCLÁUSULA 2 – HOSPEDAGEM\n\n2.1." in tudo and "CLÁUSULA 4 – GERAIS" in tudo
    so_seguro = cd.aplicar_opcionais(texto, {"seguro"})
    assert "HOSPEDAGEM" not in so_seguro and "hotel_nome" not in so_seguro and "Hospedagem: não" in so_seguro
    assert "CLÁUSULA 2 – SEGURO\n\n2.1. Operadora" in so_seguro and "CLÁUSULA 3 – GERAIS\n\n3.1. Ver a Cláusula 2.1." in so_seguro
    assert "R$ 3.675,00, conforme as Cláusulas 2 a 3 e o item 3.2." in so_seguro and "\n\n\n" not in so_seguro
    nada = cd.aplicar_opcionais(texto, set())
    assert "CLÁUSULA 2 – GERAIS\n\n2.1. Ver a Cláusula" in nada and cd.campos_do_texto(nada) == []
    assert cd.aplicar_opcionais("Sem marcas {nome}", set()) == "Sem marcas {nome}"


def test_modelo_pronto_de_passagens_com_hotel_e_seguro(db, admin):
    """O contrato da agência (15/12) entra por um botão; em cada contrato, hospedagem e seguro-viagem ligam e
    desligam, com os campos e a numeração acompanhando; o texto aceito é o que estava na tela."""
    tela = admin.get("/contratos/modelos").text
    assert "Contrato de passagens da agência" in tela
    admin.post("/contratos/modelos/pronto", data={"modelo": "passagens_cliente"})
    admin.post("/contratos/modelos/pronto", data={"modelo": "passagens_cliente"})   # de novo: não duplica
    modelo = db.query(ModeloContrato).one()
    assert modelo.tipo == "cliente" and cd.opcionais_do_texto(modelo.texto) == ["hospedagem", "seguro"]
    assert "[confirmar]" not in modelo.texto and "{agencia_cnpj}" in modelo.texto and "CLÁUSULA 13 –" in modelo.texto
    tela = admin.get(f"/contratos/modelos/{modelo.id}").text
    assert "Campos que o MVO não conhece" not in tela and "Cláusula opcional" in tela
    admin.post("/contratos/documentos/novo", data={"modelo_id": modelo.id, "parte_nome": "Carlos Lima"})
    doc = db.query(DocumentoContrato).one()
    pagina = f"/contratos/documentos/{doc.id}"

    def ver():   # os campos do formulário e a prévia (sem a caixa "Mudar o texto só deste contrato")
        html = admin.get(pagina).text
        return html[:html.index("<details class=\"contrato-texto-editar\"")] + _liso(html[html.index("contrato-previa"):])
    # nasce sem os opcionais: 11 cláusulas, sem os campos do hotel e do seguro
    tela = ver()
    assert 'name="opcional_hospedagem" value="1"  data-opcional' in tela and 'name="opcional_seguro"' in tela
    assert "CLÁUSULA 11 – DAS DISPOSIÇÕES GERAIS" in tela and "CLÁUSULA 12" not in tela and "DA HOSPEDAGEM" not in tela
    assert "Hospedagem: não contratada" in tela and "Seguro-viagem: não contratado" in tela
    assert 'name="campo_hotel_nome"' not in tela and 'name="campo_seguro_operadora"' not in tela and "[[" not in tela
    assert "10.1. A contratante deve conferir todos os dados do bilhete" in tela and "11.4. Para dirimir" in tela
    # só o seguro: vira a Cláusula 10 e os campos dele aparecem
    admin.post(pagina, data={"opcionais_enviados": "1", "opcional_seguro": "1", "acao": "salvar"})
    tela = ver()
    assert "CLÁUSULA 10 – DO SEGURO-VIAGEM" in tela and "CLÁUSULA 12 – DAS DISPOSIÇÕES GERAIS" in tela
    assert "Seguro-viagem (Cláusula 10): contratado" in tela and "10.1. A contratação do seguro-viagem é facultativa" in tela
    assert 'name="campo_seguro_operadora"' in tela and 'name="campo_hotel_nome"' not in tela
    # os dois, com o hotel preenchido: numeração do modelo
    admin.post(pagina, data={"opcionais_enviados": "1", "opcional_seguro": "1", "opcional_hospedagem": "1",
                             "campo_hotel_nome": "Hotel Praia, Av. Beira-Mar, 100", "acao": "salvar"})
    db.expire_all()
    tela = ver()
    assert "CLÁUSULA 10 – DA HOSPEDAGEM" in tela and "CLÁUSULA 11 – DO SEGURO-VIAGEM" in tela and "CLÁUSULA 13 –" in tela
    assert "a) estabelecimento: Hotel Praia, Av. Beira-Mar, 100;" in tela and "hotel_checkin" in cd.faltando(doc)
    # desligar o hotel guarda o que foi digitado; o texto enviado e o PDF saem sem a cláusula
    admin.post(pagina, data={"opcionais_enviados": "1", "opcional_seguro": "1", "acao": "enviar", "mesmo_assim": "1"})
    db.expire_all()
    assert doc.status == "enviado" and "DA HOSPEDAGEM" not in doc.texto_final and "CLÁUSULA 10 – DO SEGURO-VIAGEM" in doc.texto_final
    assert "[[" not in doc.texto_final and json.loads(doc.dados)["hotel_nome"].startswith("Hotel Praia")
    pdf = _texto_pdf(admin.get(f"{pagina}/pdf").content)
    assert "DO SEGURO-VIAGEM" in pdf and "DA HOSPEDAGEM" not in pdf and "Affenpinscher" in pdf
    assert "DO SEGURO-VIAGEM" in TestClient(app).get(f"/contrato/{doc.token}").text


CNPJ = "11222333000181"
RESPOSTA_BRASILAPI = {"cnpj": CNPJ, "razao_social": "VIAGENS EXEMPLO LTDA", "nome_fantasia": "Viagens Exemplo",
                      "descricao_tipo_de_logradouro": "AVENIDA", "logradouro": "DA PRAIA", "numero": "100", "complemento": "SALA 2",
                      "bairro": "CENTRO", "municipio": "FORTALEZA", "uf": "CE", "cep": "60000000",
                      "ddd_telefone_1": "8533334444", "email": "CONTATO@EXEMPLO.COM"}


def test_consulta_de_cnpj_le_as_duas_fontes():
    import httpx

    from app.mvo import cnpj
    real = cnpj.CONSULTA_REAL   # a de verdade (nos testes, cnpj.consultar devolve None)
    assert cnpj.valido("11.222.333/0001-81") and not cnpj.valido("11222333000180") and not cnpj.valido("52998224725")
    pedidos = []

    def brasilapi(pedido):
        pedidos.append(str(pedido.url))
        return httpx.Response(200, json=RESPOSTA_BRASILAPI)
    e = real(CNPJ, httpx.MockTransport(brasilapi))
    assert e == {"razao_social": "VIAGENS EXEMPLO LTDA", "nome_fantasia": "Viagens Exemplo",
                 "endereco": "Avenida da Praia, 100, Sala 2, Centro, Fortaleza/CE, CEP 60000-000", "cep": "60000-000",
                 "cidade": "Fortaleza", "estado": "CE", "telefone": "(85) 3333-4444", "email": "contato@exemplo.com"}
    assert real(CNPJ, httpx.MockTransport(brasilapi)) == e and len(pedidos) == 1   # guardada: não consulta de novo
    assert real("123", httpx.MockTransport(brasilapi)) is None and len(pedidos) == 1   # inválido nem sai
    cnpj._guardado.clear()

    def so_a_segunda(pedido):
        if "brasilapi" in str(pedido.url):
            return httpx.Response(500)
        return httpx.Response(200, json={"razao_social": "VIAGENS EXEMPLO LTDA", "estabelecimento": {
            "nome_fantasia": None, "tipo_logradouro": "RUA", "logradouro": "A", "numero": "1", "bairro": "CENTRO", "cep": "60000000",
            "ddd1": "85", "telefone1": "988887777", "email": None, "cidade": {"nome": "FORTALEZA"}, "estado": {"sigla": "CE"}}})
    e = real(CNPJ, httpx.MockTransport(so_a_segunda))
    assert e["endereco"] == "Rua A, 1, Centro, Fortaleza/CE, CEP 60000-000" and e["telefone"] == "(85) 98888-7777"
    cnpj._guardado.clear()
    assert real(CNPJ, httpx.MockTransport(lambda p: httpx.Response(503))) is None and CNPJ not in cnpj._guardado


def test_cnpj_preenche_os_dados_da_empresa(db, admin, monkeypatch):
    """Com o CNPJ, o que está em branco entra sozinho: nos Dados da agência (contratada) e no contrato (a outra
    parte quando é empresa); o que já foi digitado não muda."""
    from app.mvo import cnpj

    empresa = {"razao_social": "VIAGENS EXEMPLO LTDA", "nome_fantasia": "Viagens Exemplo",
               "endereco": "Avenida da Praia, 100, Centro, Fortaleza/CE, CEP 60000-000", "cep": "60000-000",
               "cidade": "Fortaleza", "estado": "CE", "telefone": "(85) 3333-4444", "email": "contato@exemplo.com"}
    consultas = []
    monkeypatch.setattr(cnpj, "consultar", lambda numero, transporte=None: consultas.append(numero) or dict(empresa))
    # Dados da agência: só o CNPJ e a cidade digitada
    r = admin.post("/contratos/modelos/agencia", data={"agencia_cnpj": "11.222.333/0001-81", "agencia_cidade": "Crateús"})
    assert "Preenchi pelo CNPJ: razão social, endereço, UF, telefone, e-mail" in r.text
    ag = cd.dados_agencia(db)
    assert ag["agencia_razao_social"] == "VIAGENS EXEMPLO LTDA" and ag["agencia_cidade"] == "Crateús"
    assert ag["agencia_endereco"].startswith("Avenida da Praia") and ag["agencia_responsavel"] == ""
    # contrato com cliente que é empresa: o CNPJ no campo "CPF ou CNPJ"
    admin.post("/contratos/modelos/pronto", data={"modelo": "passagens_cliente"})
    modelo = db.query(ModeloContrato).one()
    admin.post("/contratos/documentos/novo", data={"modelo_id": modelo.id, "parte_nome": "Empresa Cliente"})
    doc = db.query(DocumentoContrato).one()
    consultas.clear()
    r = admin.post(f"/contratos/documentos/{doc.id}", data={"campo_cpf": "11.222.333/0001-81", "campo_telefone": "(85) 90000-0000", "acao": "salvar"})
    assert "Preenchi pelo CNPJ: endereço, e-mail" in r.text and consultas == [CNPJ]
    db.expire_all()
    dados = json.loads(doc.dados)
    assert dados["endereco"].startswith("Avenida da Praia") and dados["email"] == "contato@exemplo.com"
    assert dados["telefone"] == "(85) 90000-0000" and dados["nome"] == "Empresa Cliente"
    assert dados["agencia_razao_social"] == "VIAGENS EXEMPLO LTDA"   # a contratada veio dos Dados da agência
    # CPF de pessoa não consulta nada; nada mais em branco também não
    consultas.clear()
    admin.post(f"/contratos/documentos/{doc.id}", data={"campo_cpf": "529.982.247-25", "campo_endereco": "", "acao": "salvar"})
    admin.post(f"/contratos/documentos/{doc.id}", data={"campo_cpf": "11.222.333/0001-81", "campo_endereco": "Rua B", "acao": "salvar"})
    assert consultas == []
    # agência parceira já cadastrada: vale o cadastro, sem consulta
    db.add(Agencia(nome="Parceira Sol", razao_social="Sol Turismo LTDA", documento="11444777000161", endereco="Rua do Sol",
                   numero="9", cidade="Sobral", estado="CE", telefone="88999990000"))
    db.commit()
    dados = {"cnpj": "11.444.777/0001-61"}
    assert cd.completar_pelo_cnpj(db, dados, {"cnpj", "razao_social", "endereco", "telefone"}) == ["razão social", "endereço", "telefone"]
    assert dados["razao_social"] == "Sol Turismo LTDA" and dados["endereco"] == "Rua do Sol, 9, Sobral/CE" and consultas == []


def test_contratada_ja_vem_preenchida(db, admin):
    """Sem nada salvo em Dados da agência, a contratada sai com os dados da empresa (15/12), inclusive em rascunho
    antigo que tinha ficado em branco; o que for salvo lá vale no lugar."""
    admin.post("/contratos/modelos/exemplos")
    modelo = db.query(ModeloContrato).filter_by(tipo="cliente").one()
    admin.post("/contratos/documentos/novo", data={"modelo_id": modelo.id, "parte_nome": "Carlos Lima"})
    doc = db.query(DocumentoContrato).one()
    assert "CONTRATADA: Mundial Turismo LTDA, CNPJ 55.461.307/0001-81, Avenida Sargento Hermínio" in cd.texto_atual(doc)
    assert 'value="55.461.307/0001-81"' in admin.get("/contratos/modelos").text
    # rascunho que ficou em branco: abrir a página já preenche
    doc.dados = json.dumps({"nome": "Carlos Lima"})
    db.commit()
    assert "CONTRATADA: ____" in cd.texto_atual(doc)
    tela = _liso(admin.get(f"/contratos/documentos/{doc.id}").text)
    db.expire_all()
    assert "CONTRATADA: Mundial Turismo LTDA, CNPJ 55.461.307/0001-81" in tela and "ainda não foram preenchidos" not in tela
    assert json.loads(doc.dados)["agencia_cnpj"] == "55.461.307/0001-81"
    # o que o dono salvar vale; com outro CNPJ, os dados da empresa não se misturam
    admin.post("/contratos/modelos/agencia", data={"agencia_endereco": "Rua Nova, 10"})
    assert cd.dados_agencia(db)["agencia_endereco"] == "Rua Nova, 10" and cd.dados_agencia(db)["agencia_razao_social"] == "Mundial Turismo LTDA"
    admin.post("/contratos/modelos/agencia", data={"agencia_cnpj": "11.222.333/0001-81"})
    assert cd.dados_agencia(db)["agencia_razao_social"] == ""


def test_importar_reconhece_campos_e_previa_em_que_se_escreve(db, admin):
    """Importar (15/12): o Word de um contrato já preenchido do modelo da agência vira o modelo com os campos; em
    outro texto, [colchetes] e linhas viram campos. No rascunho, cada campo da prévia é um trecho para escrever."""
    from docx import Document

    admin.post("/contratos/modelos/pronto", data={"modelo": "passagens_cliente"})
    modelo = db.query(ModeloContrato).one()
    admin.post("/contratos/documentos/novo", data={"modelo_id": modelo.id, "parte_nome": "Mariana Lima"})
    doc = db.query(DocumentoContrato).one()
    admin.post(f"/contratos/documentos/{doc.id}", data={"opcionais_enviados": "1", "opcional_seguro": "1", "campo_trecho": "BH – Natal",
                                                        "campo_cpf": "529.982.247-25", "acao": "salvar"})
    db.expire_all()
    # o contrato preenchido, em Word, importado de volta
    word = Document()
    for _, conteudo in cd.blocos(cd.texto_atual(doc)):
        for linha in conteudo.split("\n"):
            word.add_paragraph(linha)
    arquivo = io.BytesIO()
    word.save(arquivo)
    r = admin.post("/contratos/modelos/importar", data={"tipo": "colaborador"},
                   files={"arquivo": ("CONTRATO CLIENTE.docx", arquivo.getvalue(), "application/octet-stream")})
    assert "Reconheci o contrato de passagens da agência" in r.text
    importado = db.query(ModeloContrato).filter_by(nome="CONTRATO CLIENTE").one()
    assert importado.tipo == "cliente" and importado.texto == modelo.texto and "Mariana" not in importado.texto
    # outro contrato qualquer: colchetes e linhas viram campos
    r = admin.post("/contratos/modelos/importar", data={"tipo": "cliente"}, files={"arquivo": (
        "outro.txt", "TERMO\n\nEu, [Nome completo], CPF [CPF], moro em __________ e pago [valor da parcela].".encode(), "text/plain")})
    outro = db.query(ModeloContrato).filter_by(nome="outro").one()
    assert outro.texto.endswith("Eu, {nome}, CPF {cpf}, moro em {preencher_1} e pago {valor_da_parcela}.") and "4 campo(s)" in r.text
    # a prévia do rascunho: campo preenchido e campo em branco viram trechos para escrever; as caixas crescem
    tela = admin.get(f"/contratos/documentos/{doc.id}").text
    assert '<span class="campo-vivo" contenteditable="plaintext-only"' in tela and 'data-campo="trecho"' in tela
    assert 'aria-label="trecho (Fortaleza – Lisboa)">BH – Natal</span>' in tela and 'data-campo="seguro_operadora"' in tela
    assert '<textarea id="c-trecho" name="campo_trecho"' in tela and "clique no trecho destacado" in tela
    # enviado: texto fixo, sem trechos para escrever
    admin.post(f"/contratos/documentos/{doc.id}", data={"acao": "enviar", "mesmo_assim": "1"})
    assert "campo-vivo" not in admin.get(f"/contratos/documentos/{doc.id}").text.split("</style>")[-1].split("<script")[0]
