"""Campos de milhas e pontos: um padrão só, em mil (11/12/2026).

A regra (app/mvo/mil.py no servidor e app/static/mil.js na tela, que precisam dar o mesmo resultado) e cada
formulário do MVO gravando o número completo a partir do que foi escrito em mil."""
import json
import random
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models import Promocao
from app.models_mvo import (
    Colaborador,
    CompraExterna,
    ContaPrograma,
    Emissao,
    Fornecedor,
    Lancamento,
    PrecoPrograma,
    RegraVendaMilhas,
)
from app.mvo import venda_milhas as vm
from app.mvo.contas import lancar
from app.mvo.mil import campo_mil, dica_mil, eco_mil, em_mil, ler_mil
from app.rotas.emissoes import campos_da_leitura

MIL_JS = Path(__file__).resolve().parent.parent / "app" / "static" / "mil.js"

# o que se escreve no campo → os pontos
CASOS = {
    # em mil: o padrão
    "100": 100_000, "24,5": 24_500, "267,008": 267_008, "45,327": 45_327, "0,843": 843, "1500": 1_500_000,
    "9999": 9_999_000, "0": 0, "007": 7_000, ",5": 500, "24,": 24_000, "24.5": 24_500, "86.5": 86_500,
    "12000,0": 12_000_000, "10,0005": 10_001, "10,00049": 10_000, " 24,5 ": 24_500,
    # quem ainda escreve o número inteiro não erra: ponto do milhar, ou de 10.000 para cima
    "24.000": 24_000, "1.500.000": 1_500_000, "24.000,00": 24_000, "10000": 10_000, "24000": 24_000,
    "100000": 100_000, "267008": 267_008, "0.843": 843, "24.500": 24_500,
    # atalhos
    "100k": 100_000, "100K": 100_000, "1,5kk": 1_500_000, "100 mil": 100_000, "2 milhões": 2_000_000,
    "3 mi": 3_000_000, "2m": 2_000_000, "1.500k": 1_500_000, "1,2345k": 1_235, "1.234,5": 1_234_500,
    # o que não é número
    "": None, "  ": None, "abc": None, "-5": None, "1.2.3": None, "12a": None, "k": None, "99999999999999": None,
    "3000000k": None,
}


def test_a_regra_em_mil():
    for texto, pontos in CASOS.items():
        assert ler_mil(texto) == pontos, texto
    # o que já vem do sistema como número são os pontos (não é texto de campo)
    assert (ler_mil(5_000), ler_mil(24_500.0), ler_mil(None), ler_mil(True)) == (5_000, 24_500, None, None)

    # como o campo mostra: em mil, sem ponto de milhar, com até três casas
    assert [em_mil(n) for n in (100_000, 24_500, 267_008, 45_327, 843, 5, 0, 1_500_000, 9_999_000)] == [
        "100", "24,5", "267,008", "45,327", "0,843", "0,005", "0", "1500", "9999"]
    # de 10 milhões para cima vai com a vírgula: "12000" sozinho seria lido como 12.000 pontos
    assert (em_mil(10_000_000), em_mil(12_000_000), em_mil(10_000_500)) == ("10000,0", "12000,0", "10000,5")
    assert (em_mil(None), em_mil("")) == ("", "")

    # ida e volta: o que o campo mostra é lido de volta como o mesmo número (era o defeito de 1.500.000 virar 1.500)
    sorteio = random.Random(11)
    for n in list(range(0, 2_500)) + [sorteio.randrange(0, 2_000_000_000) for _ in range(20_000)]:
        assert ler_mil(em_mil(n)) == n, n

    # o valor do campo e o número completo embaixo dele
    assert (campo_mil(267_008), campo_mil("24000"), campo_mil("24.000"), campo_mil("100k")) == ("267,008", "24", "24", "100")
    assert (campo_mil("xx"), campo_mil(""), campo_mil(None), campo_mil(0)) == ("xx", "", "", "0")
    assert (eco_mil("24,5"), eco_mil(1), eco_mil("xx"), eco_mil("")) == ("= 24.500 pontos", "= 1 ponto", "", "")
    assert eco_mil("10", "milhas") == "= 10.000 milhas"
    assert dica_mil() == "em mil: 24,5 = 24.500 pontos" and dica_mil("milhas", "10") == "em mil: 10 = 10.000 milhas"
    # o robô de venda usa a mesma regra (antes tinha a sua)
    assert vm.ler_mil is ler_mil and vm.em_mil is em_mil


def test_a_tela_faz_a_mesma_conta_do_servidor():
    """static/mil.js e mvo/mil.py leem e escrevem igual (roda o script da tela no Node)."""
    node = shutil.which("node")
    if not node:
        pytest.skip("sem Node para rodar static/mil.js")
    sorteio = random.Random(2026)
    textos = list(CASOS)
    pedacos = ["", "0", "5", "7", "24", "100", "999", "1000", "1500", "9999", "10000", "24000", "267008", "1234567"]
    for inteiro in pedacos:
        for casas in ("", ",5", ",50", ",008", ",0005", ".5", ".500", ".000", ".000.000", ",0", ".0001"):
            for final in ("", "k", "kk", " mil", "m", "mi", " milhão", " milhões", ",", "x"):
                textos.append(inteiro + casas + final)
    for _ in range(4_000):
        tamanho = sorteio.randint(1, 9)
        texto = "".join(sorteio.choice("0123456789") for _ in range(tamanho))
        if sorteio.random() < .5:
            texto += sorteio.choice(",.") + "".join(sorteio.choice("0123456789") for _ in range(sorteio.randint(1, 5)))
        if sorteio.random() < .2:
            texto += sorteio.choice(["k", "kk", "mil", "m"])
        textos.append(texto)
    numeros = list(range(0, 1_200)) + [sorteio.randrange(0, 2_000_000_000) for _ in range(3_000)] + [10_000_000, 12_000_000]
    script = ("global.window = {}; require(process.argv[1]); const e = JSON.parse(require('fs').readFileSync(0, 'utf8'));"
              "process.stdout.write(JSON.stringify([e.textos.map(window.MVO.lerMil), e.numeros.map(window.MVO.emMil)]));")
    r = subprocess.run([node, "-e", script, str(MIL_JS)], input=json.dumps({"textos": textos, "numeros": numeros}),
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    lidos, escritos = json.loads(r.stdout)
    for texto, da_tela in zip(textos, lidos):
        assert da_tela == ler_mil(texto), texto
    for n, da_tela in zip(numeros, escritos):
        assert da_tela == em_mil(n), n


@pytest.fixture
def site(db):
    with TestClient(app) as cliente:
        cliente.post("/login", data={"login": "admin", "senha": "admin123"})
        yield cliente


def _conta(db, nome="Ana Souza", programa="Smiles", saldo=0, custo=None) -> ContaPrograma:
    col = db.query(Colaborador).filter_by(nome=nome).first() or Colaborador(nome=nome, cpf="52998224725")
    conta = ContaPrograma(colaborador=col, programa=programa)
    db.add(conta)
    db.flush()
    if saldo:
        lancar(db, conta, "compra", saldo, preco_milheiro=custo)
    db.commit()
    return conta


def test_emissao_e_lancamento_em_mil(db, site):
    conta = _conta(db, saldo=500_000, custo=20)
    # o campo: a palavra "mil" ao lado, o lembrete embaixo e o script que faz a conta na tela
    form = site.get("/emissoes/nova").text
    assert 'name="pontos" type="text" inputmode="decimal" autocomplete="off" data-mil="pontos"' in form
    assert 'class="campo-mil-sufixo" aria-hidden="true">mil</span>' in form and "em mil: 24,5 = 24.500 pontos" in form
    assert "/static/mil.js?v=" in form and "MVO.lerMil($('pontos').value)" in form

    dados = {"forma": "programa_proprio", "conta_id": conta.id, "origem": "FOR", "destino": "GRU", "preco_venda": "500",
             "passageiro_nome": ["Maria Lima"], "passageiro_cpf": [""]}
    for localizador, escrito, pontos in (("MIL001", "24,5", 24_500), ("MIL002", "267,008", 267_008), ("MIL003", "100", 100_000),
                                         ("MIL004", "24000", 24_000), ("MIL005", "6.000", 6_000), ("MIL006", "0,843", 843)):
        r = site.post("/emissoes/nova", data={**dados, "localizador": localizador, "pontos": escrito})
        assert r.status_code == 200, escrito
        assert db.query(Emissao).filter_by(localizador=localizador).one().pontos == pontos, escrito
    db.expire_all()
    assert db.get(ContaPrograma, conta.id).saldo == 500_000 - 24_500 - 267_008 - 100_000 - 24_000 - 6_000 - 843

    # o que a pessoa escreveu volta arrumado em mil quando a tela reaparece com erro (sem conta escolhida)
    volta = site.post("/emissoes/nova", data={**dados, "conta_id": "", "localizador": "MIL007", "pontos": "24.000"})
    assert 'data-mil="pontos" value="24"' in volta.text and "= 24.000 pontos" in volta.text

    # lançamento: 10,5 = 10.500; um bônus pequeno vai com a vírgula (0,5 = 500)
    tela = site.get(f"/lancamentos/novo?conta={conta.id}").text
    assert 'data-mil="pontos"' in tela and "em mil: 10,5 = 10.500 pontos" in tela and "MVO.lerMil($('pontos').value)" in tela
    antes = db.get(ContaPrograma, conta.id).saldo
    r = site.post("/lancamentos/novo", data={"conta_id": conta.id, "tipo": "compra", "pontos": "10,5", "valor": "200,00"})
    assert "lançamento registrado" in r.text
    site.post("/lancamentos/novo", data={"conta_id": conta.id, "tipo": "bonus", "pontos": "0,5"})
    db.expire_all()
    assert db.get(ContaPrograma, conta.id).saldo == antes + 10_500 + 500
    assert sorted(l.pontos for l in db.query(Lancamento).filter(Lancamento.tipo.in_(("compra", "bonus")))) == [500, 10_500, 500_000]
    # a tela da conta: o lançamento rápido e o reservado, que já vem preenchido em mil
    conta.saldo_reservado = 2_500
    db.commit()
    tela = site.get(f"/contas/{conta.id}").text
    assert tela.count('data-mil="pontos"') == 2 and 'data-mil="pontos" value="2,5"' in tela and "= 2.500 pontos" in tela


def test_conta_transferencia_e_compra_em_mil(db, site):
    col = Colaborador(nome="Ana Souza", cpf="52998224725")
    db.add_all([col, Fornecedor(nome="Balcão do Zé")])
    db.commit()
    # conta nova: saldo 45,327 = 45.327 e reservado 5 = 5.000
    assert site.get(f"/colaboradores/{col.id}").text.count('data-mil="pontos"') == 2
    assert site.get(f"/contas/nova?colaborador={col.id}").text.count('data-mil="pontos"') == 2
    r = site.post("/contas/nova", data={"colaborador_id": col.id, "programa": "LATAM Pass", "saldo": "45,327",
                                        "custo_milheiro": "20", "saldo_reservado": "5"})
    assert "Conta LATAM Pass criada" in r.text
    latam = db.query(ContaPrograma).filter_by(programa="LATAM Pass").one()
    assert (latam.saldo, latam.saldo_reservado) == (45_327, 5_000)
    r = site.post("/contas/nova", data={"colaborador_id": col.id, "programa": "Smiles", "saldo": "muito"})
    assert "Não entendi o saldo" in r.text and db.query(ContaPrograma).count() == 1
    # editar: o reservado em mil
    site.post(f"/contas/{latam.id}/editar", data={"saldo_reservado": "2,5", "ativa": "true"})
    db.expire_all()
    assert db.get(ContaPrograma, latam.id).saldo_reservado == 2_500

    # transferência: sai 20 (20.000) e chega 40 (40.000)
    smiles = _conta(db, programa="Smiles")
    tela = site.get("/transferencias/nova").text
    assert tela.count('data-mil="pontos"') == 2 and "MVO.emMil(Math.round(p * (1 + bonus / 100)))" in tela
    r = site.post("/transferencias/nova", data={"origem_id": latam.id, "destino_id": smiles.id, "pontos": "20", "recebidos": "40"})
    assert "Transferência registrada: 40.000 pontos" in r.text
    db.expire_all()
    assert (db.get(ContaPrograma, latam.id).saldo, db.get(ContaPrograma, smiles.id).saldo) == (25_327, 40_000)

    # compra externa: 100 = 100.000; ao editar, o campo volta em mil
    forn = db.query(Fornecedor).one()
    assert 'data-mil="pontos"' in site.get("/compras-externas/nova").text
    r = site.post("/compras-externas/nova", data={"programa": "Smiles", "fornecedor_id": forn.id, "pontos": "100",
                                                  "preco_milheiro": "17,50", "status": "pendente"})
    assert "Compra registrada" in r.text
    compra = db.query(CompraExterna).one()
    assert (compra.pontos, compra.valor) == (100_000, 1750.0)
    editar = site.get(f"/compras-externas/{compra.id}").text
    assert 'data-mil="pontos" value="100"' in editar and "= 100.000 pontos" in editar


def test_promocao_lista_de_precos_e_disponibilidade_em_mil(db, site):
    # promoção cadastrada à mão: 24 = 24.000 milhas
    tela = site.get("/promocoes/nova").text
    assert 'data-mil="milhas"' in tela and "em mil: 24 = 24.000 milhas" in tela and "MVO.lerMil($('milhas').value)" in tela
    site.post("/promocoes/nova", data={"origem": "Natal", "destino": "Recife", "milhas": "24", "programa": "Azul Fidelidade",
                                       "companhia": "Azul", "inicio": "2027-03-21", "fim": "2027-04-10"})
    assert db.query(Promocao).one().milhas == 24_000

    # lista de preços: o limite de pontos do preço
    assert 'name="limite_pontos" type="text" inputmode="decimal" autocomplete="off" data-mil="pontos"' in site.get("/precos").text
    site.post("/precos/novo", data={"programa": "Smiles", "tipo_negocio": "B2C", "preco_venda": "27,00", "limite_pontos": "50",
                                    "ativo": "true"})
    preco = db.query(PrecoPrograma).one()
    assert preco.limite_pontos == 50_000
    tela = site.get("/precos").text
    assert 'data-mil="pontos" value="50"' in tela and "50.000" in tela  # ao editar, em mil; na lista, o número completo
    site.post(f"/precos/{preco.id}", data={"programa": "Smiles", "tipo_negocio": "B2C", "preco_venda": "27,00",
                                           "limite_pontos": "80,5", "ativo": "true"})
    db.expire_all()
    assert db.get(PrecoPrograma, preco.id).limite_pontos == 80_500

    # Disponibilidade: o filtro "Disponível" em mil (10 = 10.000)
    _conta(db, nome="Ana Souza", saldo=9_000, custo=20)
    _conta(db, nome="Bia Lima", saldo=30_000, custo=20)
    tela = site.get("/disponibilidade?pontos=10").text
    assert "Bia Lima" in tela and "Ana Souza" not in tela
    assert 'name="pontos" value="10" inputmode="decimal"' in tela and tela.count('data-mil="pontos"') == 2
    tela = site.get("/disponibilidade?pontos_ate=9,5").text
    assert "Ana Souza" in tela and "Bia Lima" not in tela
    # quem escreve o número inteiro, com o ponto ou de 10.000 para cima, continua achando; o campo volta em mil
    for escrito in ("10.000", "10000", "10k"):
        tela = site.get(f"/disponibilidade?pontos={escrito}").text
        assert "Bia Lima" in tela and "Ana Souza" not in tela and 'name="pontos" value="10"' in tela


def test_venda_de_milhas_usa_a_mesma_regra(db, site):
    _conta(db, programa="Smiles", saldo=2_000_000, custo=16)
    site.post("/venda-milhas/configuracao", data={"vender": ["Smiles"], "programa_margem": ["Smiles"], "margem_programa": [""],
                                                  "preco_programa": [""], "quantidade_programa": ["1500"],
                                                  "maximo_programa": ["20"]})
    conf = vm.configuracao(db)
    assert (vm.quantidades(conf), vm.maximos(conf)) == ({"Smiles": 1_500_000}, {"Smiles": 20_000})
    tela = site.get("/venda-milhas").text
    assert 'data-mil="milhas"' in tela and "const mil = (n) => n == null ? '' : MVO.emMil(n);" in tela
    # 1.500.000 aparece como 1500 (sem ponto) e, salvo de novo do jeito que está na tela, continua 1.500.000
    assert 'value="1500"' in tela and 'value="1.500"' not in tela and 'value="20"' in tela
    site.post("/venda-milhas/configuracao", data={"vender": ["Smiles"], "programa_margem": ["Smiles"], "margem_programa": [""],
                                                  "preco_programa": [""], "quantidade_programa": [em_mil(1_500_000)],
                                                  "maximo_programa": [em_mil(20_000)]})
    conf = vm.configuracao(db)
    assert (vm.quantidades(conf), vm.maximos(conf)) == ({"Smiles": 1_500_000}, {"Smiles": 20_000})

    # faixas e regras: em mil, como sempre foram
    site.post("/venda-milhas/faixas", data={"programa": "Smiles", "faixa_de": ["10", "21"], "faixa_ate": ["20", ""],
                                            "faixa_preco": ["27,00", "26,50"]})
    site.post("/venda-milhas/regras", data={"programa": "Smiles", "milhas_min": "100", "acao": "nao_responde"})
    regras = sorted((r.milhas_min, r.milhas_max, r.acao) for r in db.query(RegraVendaMilhas))
    assert regras == [(10_000, 20_000, "preco"), (21_000, None, "preco"), (100_000, None, "nao_responde")]


def test_print_da_emissao_preenche_os_pontos_em_mil(db):
    campos = campos_da_leitura(db, {"pontos": 267008, "valor_passagem": 1500})["campos"]
    assert (campos["pontos"], campos["preco_venda"]) == ("267,008", "1500,00")
    assert campos_da_leitura(db, {"pontos": 6000})["campos"]["pontos"] == "6"
    assert campos_da_leitura(db, {"pontos": None})["campos"]["pontos"] == ""
