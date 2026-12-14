from datetime import date, datetime, timedelta

import pytest

from app.models import ProgramaMilhas
from app.models_mvo import Colaborador, ContaPrograma, Lancamento
from app.mvo.contas import (
    ErroMVO,
    cancelar_lancamento,
    disponibilidade,
    lancar,
    recalcular_vencidos,
    resumo_por_programa,
    situacao,
    transferir,
)
from app.mvo.emissoes import cancelar_emissao, criar_emissao


def _conta(db, nome="Ana Souza", programa="Smiles", **extra) -> ContaPrograma:
    col = db.query(Colaborador).filter_by(nome=nome).first() or Colaborador(nome=nome, cpf="11122233344")
    conta = ContaPrograma(colaborador=col, programa=programa, **extra)
    db.add(conta)
    db.flush()
    return conta


def test_custo_medio_compras_bonus_e_saidas(db):
    c = _conta(db)
    lancar(db, c, "compra", 10_000, preco_milheiro=20)
    assert (c.saldo, c.custo_medio) == (10_000, 20.0)

    lancar(db, c, "compra", 10_000, valor=300)  # R$ 30 o milheiro
    assert (c.saldo, c.custo_medio) == (20_000, 25.0)

    emissao = lancar(db, c, "emissao", 5_000)
    assert emissao.pontos == -5_000 and emissao.valor == 125.0  # leva o custo médio do momento
    assert (c.saldo, c.custo_medio) == (15_000, 25.0)

    lancar(db, c, "bonus", 5_000)  # bônus entra sem custo e baixa a média
    assert (c.saldo, c.custo_total, c.custo_medio) == (20_000, 375.0, 18.75)


def test_compra_com_data_anterior_refaz_custo_das_saidas(db):
    c = _conta(db)
    hoje = date.today()
    lancar(db, c, "compra", 10_000, preco_milheiro=20, data_efetivacao=hoje - timedelta(days=5))
    saida = lancar(db, c, "resgate", 10_000, data_efetivacao=hoje - timedelta(days=1))
    assert saida.valor == 200.0
    # compra esquecida, lançada depois com data anterior ao resgate
    lancar(db, c, "compra", 10_000, preco_milheiro=40, data_efetivacao=hoje - timedelta(days=3))
    assert saida.valor == 300.0  # agora o resgate saiu ao custo médio de R$ 30
    assert (c.saldo, c.custo_medio) == (10_000, 30.0)


def test_lancamento_futuro_entra_no_saldo_na_data(db):
    c = _conta(db)
    hoje = date.today()
    lancar(db, c, "compra", 8_000, preco_milheiro=25, data_efetivacao=hoje + timedelta(days=10))
    assert (c.saldo, c.saldo_futuro) == (0, 8_000)
    c.calculado_em = datetime.now() - timedelta(days=11)
    assert recalcular_vencidos(db, hoje=hoje + timedelta(days=10)) == 1
    assert (c.saldo, c.saldo_futuro, c.custo_medio) == (8_000, 0, 25.0)


def test_transferencia_com_bonus_leva_o_custo(db):
    livelo = _conta(db, programa="Livelo")
    smiles = _conta(db, programa="Smiles")
    lancar(db, livelo, "compra", 10_000, preco_milheiro=35)
    saida, entrada = transferir(db, livelo, smiles, 10_000, bonus_pct=100)
    assert (livelo.saldo, smiles.saldo) == (0, 20_000)
    assert saida.valor == 350.0 and entrada.valor == 350.0
    assert smiles.custo_medio == 17.5

    # cancelar a transferência devolve os pontos dos dois lados
    cancelar_lancamento(db, saida)
    assert (livelo.saldo, smiles.saldo) == (10_000, 0)
    assert entrada.status == "cancelado"


def test_saldo_reservado_pelo_colaborador(db):
    c = _conta(db, saldo_reservado=3_000)
    lancar(db, c, "compra", 10_000, preco_milheiro=20)
    assert c.disponivel == 7_000


def test_emissao_desconta_pontos_cpfs_e_calcula_lucro(db):
    smiles = db.query(ProgramaMilhas).filter_by(nome="Smiles").one()
    smiles.limite_cpfs, smiles.janela_cpfs = 2, "ano"
    c = _conta(db)
    lancar(db, c, "compra", 50_000, preco_milheiro=18)

    e = criar_emissao(db, conta=c, pontos=20_000, localizador="abc123", origem="for", destino="gru",
                      preco_venda=900, taxa_embarque=40, passageiros=[("Maria Lima", "123.456.789-00")])
    assert e.localizador == "ABC123" and (e.origem, e.destino) == ("FOR", "GRU")
    assert (c.saldo, e.custo_milhas, e.lucro, e.total) == (30_000, 360.0, 540.0, 940.0)
    assert situacao(db, c).cpfs_livres == 1

    # o mesmo passageiro de novo não ocupa outro CPF
    criar_emissao(db, conta=c, pontos=5_000, passageiros=[("Maria Lima", "12345678900")])
    assert situacao(db, c).cpfs_livres == 1

    with pytest.raises(ErroMVO, match="CPF"):
        criar_emissao(db, conta=c, pontos=5_000, passageiros=[("João", "1"), ("Pedro", "2")])
    with pytest.raises(ErroMVO, match="localizador ABC123"):
        criar_emissao(db, conta=c, pontos=1_000, localizador="ABC123")

    # faltar ponto não barra: a agência usa os pontos assim mesmo e a conta fica negativa, com o alerta
    from app.mvo.emissoes import alerta_de_saldo, contas_negativas
    assert alerta_de_saldo(db, c, 25_000) is None                       # cabe no saldo: sem alerta
    alerta = alerta_de_saldo(db, c, 99_000)
    assert "ficou negativa em 74.000 pontos" in alerta and "tinha 25.000 e a emissão usou 99.000" in alerta
    alem = criar_emissao(db, conta=c, pontos=99_000, preco_venda=3000, passageiros=[("Maria Lima", "12345678900")])
    assert (c.saldo, c.disponivel, c.folga, c.negativa) == (-74_000, 0, -74_000, 74_000)
    assert [x.id for x in contas_negativas(db)] == [c.id]
    # o custo da emissão é o dos 99 mil pelo custo médio da conta (R$ 18 por mil), e não só o do saldo que havia
    assert alem.custo_milhas == 1782.0 and c.custo_total == 0 and c.custo_medio is None
    assert "já estava em -74.000" in alerta_de_saldo(db, c, 1_000)
    # os pontos chegam depois: o que passou do saldo é abatido do custo da compra
    lancar(db, c, "compra", 100_000, valor=1800.0)
    assert (c.saldo, c.negativa, c.custo_total, c.custo_medio) == (26_000, 0, 468.0, 18.0)
    cancelar_emissao(db, alem)
    assert c.saldo == 125_000 and alem.status == "cancelada"


def test_emissao_por_fornecedor_nao_mexe_em_conta(db):
    e = criar_emissao(db, forma="fornecedor", programa="LATAM Pass", pontos=30_000, outros_custos=750,
                      preco_venda=1200, localizador="XYZ999")
    assert e.conta_id is None and e.custo == 750 and e.lucro == 450
    assert db.query(Lancamento).count() == 0


def test_disponibilidade_ordena_pelo_menor_custo(db):
    barata = _conta(db, "Bia Barata")
    cara = _conta(db, "Caio Caro")
    pouca = _conta(db, "Paulo Pouco")
    pessoal = _conta(db, "Pedro Pessoal", uso_pessoal=True)
    lancar(db, barata, "compra", 40_000, preco_milheiro=15)
    lancar(db, cara, "compra", 40_000, preco_milheiro=22)
    lancar(db, pouca, "compra", 5_000, preco_milheiro=10)
    lancar(db, pessoal, "compra", 90_000, preco_milheiro=5)

    nomes = [l.conta.colaborador.nome for l in disponibilidade(db, programa="Smiles", pontos_min=20_000)]
    assert nomes == ["Bia Barata", "Caio Caro"]
    todas = [l.conta.colaborador.nome for l in disponibilidade(db, incluir_pessoal=True)]
    assert todas[:2] == ["Pedro Pessoal", "Paulo Pouco"]  # menor custo primeiro (R$ 5, R$ 10)
    assert [l.conta.colaborador.nome for l in disponibilidade(db, busca="caio")] == ["Caio Caro"]

    resumo = {r["programa"]: r for r in resumo_por_programa(db)}
    assert resumo["Smiles"]["pontos"] == 85_000  # sem a conta de uso pessoal


def test_saldo_inicial_vale_desde_o_comeco(db):
    """Emissão com data anterior à importação do saldo usa o custo do saldo inicial (não fica sem custo)."""
    c = _conta(db)
    hoje = date.today()
    lancar(db, c, "saldo_inicial", 10_000, preco_milheiro=20)
    saida = lancar(db, c, "emissao", 5_000, data_efetivacao=hoje - timedelta(days=3))
    assert saida.valor == 100.0 and (c.saldo, c.custo_medio) == (5_000, 20.0)


def test_transferencia_no_mesmo_programa_so_soma_o_valor_pago(db):
    """AAdvantage → AAdvantage: os pontos mudam de conta com o custo que tinham; o único ajuste é a taxa paga."""
    de = _conta(db, programa="AAdvantage")
    para = _conta(db, nome="Bruno Reis", programa="AAdvantage")
    lancar(db, de, "compra", 50_000, preco_milheiro=60)          # R$ 3.000
    saida, entrada = transferir(db, de, para, 20_000, taxa=250.0)
    assert (de.saldo, para.saldo) == (30_000, 20_000)
    assert saida.valor == 1200.0                                  # o custo que os pontos já tinham
    assert entrada.taxa == 250.0 and entrada.valor == 1450.0      # mais o que se pagou para transferir
    assert de.custo_total == 1800.0 and para.custo_total == 1450.0
    assert para.custo_medio == 72.5

    # mudar o custo da origem (compra lançada depois, com data anterior) refaz o destino sem perder a taxa
    lancar(db, de, "compra", 50_000, preco_milheiro=40, data_efetivacao=date.today() - timedelta(days=3))
    db.refresh(entrada)
    assert saida.valor == 1000.0 and entrada.valor == 1250.0

    cancelar_lancamento(db, saida)
    assert (de.saldo, para.saldo, para.custo_total) == (100_000, 0, 0.0)


def test_transferencia_sem_valor_pago_continua_igual(db):
    de, para = _conta(db, programa="ALL Accor"), _conta(db, nome="Bruno Reis", programa="ALL Accor")
    lancar(db, de, "compra", 10_000, preco_milheiro=30)
    saida, entrada = transferir(db, de, para, 10_000)
    assert entrada.taxa is None and entrada.valor == saida.valor == 300.0


def test_acompanhamento_das_transferencias(db):
    from app.mvo import transferencias as transf

    aa1, aa2 = _conta(db, programa="AAdvantage"), _conta(db, nome="Bruno Reis", programa="AAdvantage")
    livelo, smiles = _conta(db, programa="Livelo"), _conta(db, programa="Smiles")
    lancar(db, aa1, "compra", 30_000, preco_milheiro=50)
    lancar(db, livelo, "compra", 10_000, preco_milheiro=35)
    transferir(db, aa1, aa2, 10_000, taxa=120.0)
    s2, _ = transferir(db, livelo, smiles, 10_000, bonus_pct=100)

    todas = transf.listar(db)
    assert len(todas) == 2
    mesmo = transf.listar(db, entre="mesmo")
    assert len(mesmo) == 1 and mesmo[0].mesmo_programa and mesmo[0].taxa == 120.0
    assert (mesmo[0].enviados, mesmo[0].recebidos, mesmo[0].custo_levado, mesmo[0].custo_no_destino) == (
        10_000, 10_000, 500.0, 620.0)
    outros = transf.listar(db, entre="outros")
    assert len(outros) == 1 and outros[0].bonus_pct == 100.0 and outros[0].taxa == 0.0
    assert [t.destino.programa for t in transf.listar(db, programa="Smiles")] == ["Smiles"]
    n = transf.numeros(todas)
    assert (n["quantas"], n["enviados"], n["recebidos"], n["taxas"], n["mesmo_programa"]) == (2, 20_000, 30_000, 120.0, 1)

    cancelar_lancamento(db, s2)
    assert len(transf.listar(db)) == 1 and len(transf.listar(db, ver="canceladas")) == 1
