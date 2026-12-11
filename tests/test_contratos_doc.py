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
    assert "Mundial Viagens LTDA" in pagina and "<mark>" in pagina   # RG e endereço em branco aparecem marcados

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
