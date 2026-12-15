"""Telas mais leves (15/12): as listas de escolha buscam no servidor enquanto a pessoa digita, a nova emissão
recebe as contas depois de aparecer e Promoções desenha 100 por vez."""

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models import Cliente, Promocao, Usuario
from app.models_mvo import Colaborador, ContaPrograma
from app.servicos import gerar_hash_senha


def _site(login="admin", senha="admin123"):
    site = TestClient(app)
    site.__enter__()
    assert site.post("/login", data={"login": login, "senha": senha}).status_code == 200
    return site


@pytest.fixture()
def admin(db):
    site = _site()
    yield site
    site.__exit__(None, None, None)


def _muitas_contas(db, n=80):
    contas = []
    for i in range(n):
        col = Colaborador(nome=f"Pessoa {i:03d} Teste", cpf=f"{i:03d}11122233", ativo=i != 5)
        conta = ContaPrograma(colaborador=col, programa="Smiles" if i % 2 else "LATAM Pass", saldo=1000 * i)
        db.add(conta)
        contas.append(conta)
    db.add(Colaborador(nome="Joana Conceição", cpf="52998224725"))
    db.commit()
    return contas


def test_formularios_nao_trazem_mais_as_listas_inteiras(db, admin):
    contas = _muitas_contas(db)
    escolhida = contas[7]
    for url in ("/transferencias/nova", "/lancamentos/novo", "/contas/nova", "/compras-externas/nova", "/contratos"):
        tela = admin.get(url).text
        assert "Pessoa 042 Teste" not in tela and "data-escolha-fonte=" in tela, url
    # a conta já escolhida continua na página, com o saldo que o resumo da tela usa
    tela = admin.get(f"/lancamentos/novo?conta={escolhida.id}").text
    assert f'<option value="{escolhida.id}" data-saldo="7000" data-programa="Smiles"' in tela
    tela = admin.get(f"/transferencias/nova?origem={escolhida.id}&destino={contas[8].id}").text
    assert f'value="{escolhida.id}"' in tela and f'value="{contas[8].id}"' in tela
    assert f'value="{escolhida.id}" data-programa="Smiles"' in admin.get(f"/compras-externas/nova?conta={escolhida.id}").text
    col = escolhida.colaborador
    assert f'<option value="{col.id}" data-nome="Pessoa 007 Teste"' in admin.get(f"/contas/nova?colaborador={col.id}").text


def test_busca_das_listas_no_servidor(db, admin):
    contas = _muitas_contas(db)
    r = admin.get("/escolha/contas").json()
    assert r["total"] == 79 and len(r["itens"]) == 60   # o colaborador inativo fica de fora; 60 por vez
    item = admin.get("/escolha/contas", params={"q": "pessoa 007"}).json()["itens"]
    assert item == [{"valor": str(contas[7].id), "nome": "Pessoa 007 Teste", "grupo": "Smiles", "detalhe": "7.000 pts",
                     "texto": "Pessoa 007 Teste · Smiles · 7.000 pts", "dados": {"saldo": "7000", "programa": "Smiles"}}]
    # pelo CPF (só os dígitos), pelo programa e só as contas de um programa
    assert [i["nome"] for i in admin.get("/escolha/contas", params={"q": "012.111.222-33"}).json()["itens"]] == ["Pessoa 012 Teste"]
    so_latam = admin.get("/escolha/contas", params={"programa": "LATAM Pass"}).json()
    assert so_latam["total"] == 40 and {i["grupo"] for i in so_latam["itens"]} == {"LATAM Pass"}
    assert admin.get("/escolha/contas", params={"q": "smiles 013"}).json()["total"] == 1

    # colaboradores sem acento; inativos só com todos=1
    assert [i["nome"] for i in admin.get("/escolha/colaboradores", params={"q": "conceicao"}).json()["itens"]] == ["Joana Conceição"]
    assert admin.get("/escolha/colaboradores", params={"q": "pessoa 005"}).json()["total"] == 0
    assert admin.get("/escolha/colaboradores", params={"q": "pessoa 005", "todos": "1"}).json()["total"] == 1
    assert admin.get("/escolha/colaboradores", params={"q": "529.982.247-25"}).json()["itens"][0]["detalhe"] == "529.982.247-25"

    db.add_all([Cliente(nome="Marcos Alves", telefone="5585999990000", ativo=True),
                Cliente(nome="Marcos Antigo", telefone="5585999990001", ativo=False)])
    db.commit()
    nomes = admin.get("/escolha/clientes", params={"q": "marcos"}).json()["itens"]
    assert [i["valor"] for i in nomes] == ["Marcos Alves"]
    com_id = admin.get("/escolha/clientes", params={"q": "99999-0000", "com_id": "1"}).json()["itens"][0]["valor"]
    assert com_id.startswith("Marcos Alves (#")


def test_busca_das_listas_respeita_permissoes(db):
    db.add(Usuario(nome="Atendente", login="atendente", senha_hash=gerar_hash_senha("senha123"), papel="atendente"))
    db.commit()
    _muitas_contas(db, 3)
    site = TestClient(app)
    assert site.get("/escolha/contas", follow_redirects=False).status_code in (302, 303, 401, 403)
    with TestClient(app) as atendente:
        atendente.post("/login", data={"login": "atendente", "senha": "senha123"})
        assert atendente.get("/escolha/contas", follow_redirects=False).status_code in (302, 303, 403)


def test_promocoes_desenha_100_por_vez(db, admin):
    for i in range(130):
        db.add(Promocao(fonte="manual", origem="FOR", destino="GRU", preco=300 + i, status="ativa"))
    db.commit()
    tela = admin.get("/promocoes").text
    assert "130 promoções" in tela and tela.count("<tbody class=\"promo") == 100 and "Mostrar mais 30" in tela
    assert admin.get("/promocoes?limite=300").text.count("<tbody class=\"promo") == 130
