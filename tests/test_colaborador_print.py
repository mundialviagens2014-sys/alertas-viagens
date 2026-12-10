"""Print com os dados de uma pessoa preenche o cadastro do colaborador (sem gravar)."""
from fastapi.testclient import TestClient

from app import ia
from app.main import app
from app.models_mvo import Colaborador, Emissao

LIDO = {"nome": "Maria  de Souza", "cpf": "529.982.247-25", "data_nascimento": "1990-03-15", "telefone": "(85) 99999-1234",
        "email": "maria@exemplo.com", "pix": "maria@exemplo.com", "cep": "60000000", "endereco": "Rua das Flores",
        "numero": "120", "cidade": "Fortaleza", "estado": "ce", "rg": ""}


def test_print_preenche_o_colaborador_sem_gravar(db, monkeypatch):
    monkeypatch.setattr(ia, "configurada", lambda: True)
    monkeypatch.setattr(ia, "ler_colaborador", lambda imagem, mime="image/jpeg", **k: dict(LIDO))
    with TestClient(app) as site:
        site.post("/login", data={"login": "admin", "senha": "admin123"})
        assert "Preencher por um print" in site.get("/colaboradores/novo").text
        r = site.post("/colaboradores/ler-imagem", files={"imagem": ("print.png", b"\x89PNG falso", "image/png")})
        assert r.status_code == 200
        c = r.json()["campos"]
        assert (c["nome"], c["cpf"], c["data_nascimento"], c["cep"], c["estado"]) == (
            "Maria de Souza", "529.982.247-25", "1990-03-15", "60000-000", "CE")
        assert "rg" not in c and "99999" in c["telefone"].replace("-", "")
        assert db.query(Colaborador).count() == 0
        # CPF já cadastrado: avisa
        db.add(Colaborador(nome="Maria Antiga", cpf="52998224725"))
        db.commit()
        r = site.post("/colaboradores/ler-imagem", files={"imagem": ("print.png", b"\x89PNG falso", "image/png")})
        assert "Maria Antiga" in r.json()["aviso"]


def test_print_sem_dados_avisa(db, monkeypatch):
    monkeypatch.setattr(ia, "configurada", lambda: True)
    monkeypatch.setattr(ia, "ler_colaborador", lambda imagem, mime="image/jpeg", **k: {})
    with TestClient(app) as site:
        site.post("/login", data={"login": "admin", "senha": "admin123"})
        r = site.post("/colaboradores/ler-imagem", files={"imagem": ("print.png", b"\x89PNG falso", "image/png")})
    assert r.status_code == 422


def test_observacoes_do_voo_na_parte_3(db):
    from tests.test_mvo_comissoes import _conta, _site
    conta = _conta(db)
    adm = _site("admin", "admin123")
    try:
        assert 'name="observacao_voo"' in adm.get(f"/emissoes/nova?conta={conta.id}").text
        adm.post("/emissoes/nova", data={
            "forma": "programa_proprio", "conta_id": conta.id, "pontos": "10.000", "preco_venda": "500",
            "localizador": "ZZW123", "observacao_voo": "Voo G3 1234, 1 mala", "passageiro_nome": "Maria", "passageiro_cpf": ""})
        e = db.query(Emissao).one()
        assert e.observacao_voo == "Voo G3 1234, 1 mala"
        assert "Voo G3 1234, 1 mala" in adm.get(f"/emissoes/{e.id}").text and "Voo: Voo G3 1234" in adm.get("/emissoes").text
        adm.post(f"/emissoes/{e.id}", data={"localizador": "ZZW123", "observacao_voo": "remarcado"})
        db.refresh(e)
        assert e.observacao_voo == "remarcado"
    finally:
        adm.__exit__(None, None, None)


def test_emissao_vinculada_a_compra_externa(db):
    from datetime import date

    from app.models_mvo import CompraExterna, Fornecedor
    forn = Fornecedor(nome="Balcão Zé")
    db.add(forn)
    db.flush()
    compra = CompraExterna(data_compra=date(2026, 12, 1), fornecedor_id=forn.id, programa="Smiles", pontos=100000,
                           valor=1800.0, status="paga")
    db.add(compra)
    db.commit()
    from tests.test_mvo_comissoes import _site
    adm = _site("admin", "admin123")
    try:
        tela = adm.get("/emissoes/nova").text
        assert 'name="compra_externa_id"' in tela and "Balcão Zé" in tela
        adm.post("/emissoes/nova", data={
            "forma": "fornecedor", "compra_externa_id": compra.id, "pontos": "20.000", "preco_venda": "500",
            "localizador": "ZZX123", "passageiro_nome": "Maria", "passageiro_cpf": ""})
        e = db.query(Emissao).one()
        assert (e.compra_externa_id, e.fornecedor_id, e.programa, e.outros_custos, e.lucro) == (
            compra.id, forn.id, "Smiles", 360.0, 140.0)
        assert f"compra externa nº {compra.id}" in adm.get(f"/emissoes/{e.id}").text
    finally:
        adm.__exit__(None, None, None)
