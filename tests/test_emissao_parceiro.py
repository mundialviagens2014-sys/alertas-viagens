"""Emissão por consolidadora ou operadora (26/12/2026): no lugar de programa e pontos, o parceiro e a comissão que ele
repassa à agência, em % e em R$. O lucro da emissão é a comissão."""
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models_mvo import Emissao, Fornecedor
from app.mvo.emissoes import comissao_do_parceiro


@pytest.fixture()
def site(db):
    with TestClient(app) as c:
        assert c.post("/login", data={"login": "admin", "senha": "admin123"}).status_code == 200
        yield c


def test_a_conta_da_comissao():
    assert comissao_do_parceiro(1800, 6, None) == (108.0, 6)            # só a porcentagem: sobre a passagem
    assert comissao_do_parceiro(1800, None, 90) == (90.0, 5.0)          # só o valor: a porcentagem sai dele
    assert comissao_do_parceiro(1800, 6, 120) == (120.0, 6.67)          # os dois, sem bater: vale o valor em reais
    assert comissao_do_parceiro(1800, 6, 108) == (108.0, 6)
    assert comissao_do_parceiro(None, 6, None) == (None, 6) and comissao_do_parceiro(1800, None, None) == (None, None)
    assert comissao_do_parceiro(None, None, 50) == (50.0, None) and comissao_do_parceiro(1800, -3, None) == (None, None)


def test_cadastro_tela_e_registro(db, site):
    # o parceiro é um fornecedor do tipo consolidadora ou operadora
    r = site.post("/fornecedores/novo", data={"nome": "Consolidadora Exemplo", "tipo": "consolidadora"}, follow_redirects=False)
    assert r.status_code == 303
    site.post("/fornecedores/novo", data={"nome": "Operadora Modelo", "tipo": "operadora"})
    site.post("/fornecedores/novo", data={"nome": "Balcão de Milhas", "tipo": "qualquer"})
    cons, oper, balcao = (db.query(Fornecedor).filter_by(nome=n).one() for n in
                          ("Consolidadora Exemplo", "Operadora Modelo", "Balcão de Milhas"))
    assert (cons.tipo, oper.tipo, balcao.tipo) == ("consolidadora", "operadora", "milhas") and cons.e_parceiro and not balcao.e_parceiro
    assert "Consolidadora</span>" in site.get("/fornecedores").text
    tela = site.get("/emissoes/nova").text
    assert "Consolidadora / Operadora" in tela and "Tarifa paga" not in tela
    assert 'name="parceiro_id"' in tela and 'name="comissao_pct"' in tela and 'name="comissao_valor"' in tela
    lista_parceiros = tela.split('name="parceiro_id"')[1].split("</select>")[0]
    assert "Consolidadora Exemplo" in lista_parceiros and "Operadora Modelo" in lista_parceiros and "Balcão" not in lista_parceiros
    assert "Balcão de Milhas" in tela.split('name="fornecedor_id"')[1].split("</select>")[0]
    assert "Consolidadora Exemplo" not in tela.split('name="fornecedor_id"')[1].split("</select>")[0]

    base = {"forma": "pagante", "preco_venda": "1.800,00", "taxa_embarque": "95,00", "localizador": "PAR001",
            "origem": "FOR", "destino": "GRU", "passageiro_nome": "ANA LIMA", "cliente_nome": "Ana Lima",
            # o que sobrou de outra opção no formulário não entra: pontos, programa, outros custos
            "pontos": "24,5", "programa": "Smiles", "outros_custos": "999,00", "fornecedor_id": str(balcao.id)}
    sem = site.post("/emissoes/nova", data={**base, "comissao_pct": "6"})
    assert sem.status_code == 400 and "Escolha a consolidadora ou operadora" in sem.text
    r = site.post("/emissoes/nova", data={**base, "parceiro_id": str(cons.id), "comissao_pct": "6"}, follow_redirects=False)
    assert r.status_code == 303, r.text[:400]
    e = db.query(Emissao).filter_by(localizador="PAR001").one()
    assert e.forma == "pagante" and e.fornecedor_id == cons.id
    assert (e.comissao_parceiro, e.comissao_parceiro_pct) == (108.0, 6) and e.lucro == 108.0
    assert e.pontos is None and e.programa is None and e.outros_custos is None and e.total == 1895.0
    pagina = site.get(f"/emissoes/{e.id}").text
    assert "R$ 108,00" in pagina and "comissão" in pagina and "Consolidadora Exemplo" in pagina and 'name="comissao_valor"' in pagina

    # editar: troca o parceiro e a comissão em reais; a porcentagem acompanha
    r = site.post(f"/emissoes/{e.id}", data={"localizador": "PAR001", "origem": "FOR", "destino": "GRU", "preco_venda": "2.000,00",
                                             "taxa_embarque": "95,00", "cliente_nome": "Ana Lima", "comissao_pct": "6",
                                             "comissao_valor": "150,00", "parceiro_id": str(oper.id)}, follow_redirects=False)
    assert r.status_code == 303
    db.refresh(e)
    assert (e.comissao_parceiro, e.comissao_parceiro_pct, e.fornecedor_id, e.lucro) == (150.0, 7.5, oper.id, 150.0)


def test_lucro_das_emissoes_antigas_de_tarifa_paga_nao_muda(db):
    antiga = Emissao(forma="pagante", preco_venda=2300, taxa_embarque=100, outros_custos=1800)
    nova = Emissao(forma="pagante", preco_venda=2300, comissao_parceiro=138, comissao_parceiro_pct=6, taxa_cartao=20)
    milhas = Emissao(forma="programa_proprio", preco_venda=900, custo_milhas=600, comissao_parceiro=50)
    assert antiga.lucro == 500 and nova.lucro == 118 and milhas.lucro == 300
    assert Emissao(forma="pagante", preco_venda=2300).lucro is None
