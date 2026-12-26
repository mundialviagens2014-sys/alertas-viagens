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


# ---------------------------------------------------------------- ciclo de fatura e a conta com o parceiro (26/12)

from datetime import date, datetime, timedelta  # noqa: E402

from app.models_mvo import FaturaParceiro  # noqa: E402
from app.mvo import parceiros as par  # noqa: E402
from app.mvo.emissoes import cancelar_emissao, criar_emissao  # noqa: E402


def test_ciclo_de_fatura():
    f = Fornecedor(nome="C", tipo="consolidadora", **par.ler_ciclo("mes", "30, 15", None, 5))
    assert (f.ciclo_tipo, f.ciclo_dias, f.ciclo_vence) == ("mes", "15,30", 5)
    assert par.fechamento_de(f, date(2026, 12, 15)) == date(2026, 12, 15)            # o próprio dia conta
    assert par.fechamento_de(f, date(2026, 12, 16)) == date(2026, 12, 30)
    assert par.fechamento_de(f, date(2026, 12, 31)) == date(2027, 1, 15)             # vira o ano
    assert par.fechamento_de(f, date(2027, 2, 20)) == date(2027, 2, 28)              # mês curto: o último dia
    assert par.inicio_de(f, date(2026, 12, 30)) == date(2026, 12, 16) and par.inicio_de(f, date(2027, 1, 15)) == date(2026, 12, 31)
    assert par.ciclo_em_palavras(f) == "fecha nos dias 15 e 30 e vence 5 dias depois"
    s = Fornecedor(nome="O", tipo="operadora", **par.ler_ciclo("semana", None, "4", 0))
    assert par.fechamento_de(s, date(2026, 12, 26)) == date(2027, 1, 1) and par.fechamento_de(s, date(2027, 1, 1)) == date(2027, 1, 1)
    assert par.inicio_de(s, date(2027, 1, 1)) == date(2026, 12, 26) and par.ciclo_em_palavras(s) == "fecha toda sexta e vence no mesmo dia"
    assert par.ler_ciclo("mes", "40, abc", None, 5)["ciclo_tipo"] is None and par.ler_ciclo("", "15", "2", 3)["ciclo_tipo"] is None
    assert par.fechamento_de(Fornecedor(nome="X"), date(2026, 12, 26)) is None
    assert par.pagamento_pelo_cliente("Cartão de crédito") == "cartao_cliente" and par.pagamento_pelo_cliente("Cartão de débito") == "cartao_cliente"
    assert [par.pagamento_pelo_cliente(m) for m in ("PIX", "Boleto", "Dinheiro", "Faturado", None)] == ["faturado"] * 5


def _emitir(db, parceiro, loc, venda, taxa, comissao, metodo, quando, **mais):
    e = criar_emissao(db, forma="pagante", fornecedor_id=parceiro.id, localizador=loc, preco_venda=venda, taxa_embarque=taxa,
                      comissao_parceiro=comissao, metodo_pagamento=metodo, data_emissao=quando,
                      passageiros=[("ANA LIMA", None)], usuario="Admin", **mais)
    db.commit()
    return e


def test_a_conta_com_o_parceiro(db):
    cons = Fornecedor(nome="Consolidadora Exemplo", tipo="consolidadora", comissao_pct=6, **par.ler_ciclo("mes", "15,30", None, 5))
    db.add(cons)
    db.commit()
    dia = datetime(2026, 12, 20, 10)
    pix = _emitir(db, cons, "ABC123", 1800, 95, 108, "PIX", dia)
    boleto = _emitir(db, cons, "DEF456", 900, 0, 52, "Boleto", dia)
    cartao = _emitir(db, cons, "XYZ789", 2000, 150, 120, "Cartão de crédito", dia)
    assert (pix.pagamento_parceiro, boleto.pagamento_parceiro, cartao.pagamento_parceiro) == ("faturado", "faturado", "cartao_cliente")
    assert pix.fatura_parceiro_id == boleto.fatura_parceiro_id == cartao.fatura_parceiro_id
    fatura = db.get(FaturaParceiro, pix.fatura_parceiro_id)
    assert (fatura.inicio, fatura.fechamento, fatura.vencimento) == (date(2026, 12, 16), date(2026, 12, 30), date(2027, 1, 4))
    r = par.resumo(db, fatura, hoje=date(2026, 12, 26))
    # jeito A: faturado = total menos a comissão; cartão = a comissão a receber, que abate sozinha
    assert [l.valor for l in r.linhas] == [-1787.0, -848.0, 120.0]
    assert (r.a_pagar, r.a_receber, r.saldo, r.situacao) == (2635.0, 120.0, -2515.0, "aberta")
    assert par.por_extenso(pix) == "a pagar R$ 1.787,00 (total menos a comissão)" and par.por_extenso(cartao) == "a receber R$ 120,00 (a comissão)"
    assert par.resumo(db, fatura, hoje=date(2027, 1, 2)).situacao == "fechada" and par.resumo(db, fatura, hoje=date(2027, 1, 5)).situacao == "vencida"
    # o cliente pagou em Pix, mas a agência pagou o parceiro com o próprio cartão: a comissão passa a ser a receber
    proprio = _emitir(db, cons, "AGE111", 1000, 50, 60, "PIX", dia, pagamento_parceiro="cartao_agencia",
                      cartao_agencia="  final   1234 ", cartao_parcelas=3)
    assert (proprio.pagamento_parceiro, proprio.cartao_agencia, proprio.cartao_parcelas) == ("cartao_agencia", "final 1234", 3)
    r = par.resumo(db, fatura)
    assert r.linhas[-1].valor == 60.0 and r.linhas[-1].pagamento == "Cartão da agência (final 1234) em 3x" and r.saldo == -2455.0
    cancelar_emissao(db, boleto)          # cancelada: sai da conta
    db.commit()
    assert par.resumo(db, fatura).saldo == -1607.0
    # outro ciclo: outra fatura
    outra = _emitir(db, cons, "JAN001", 500, 0, 30, "PIX", datetime(2026, 12, 31, 9))
    assert outra.fatura_parceiro_id != fatura.id and db.get(FaturaParceiro, outra.fatura_parceiro_id).fechamento == date(2027, 1, 15)
    # pagar: o saldo fica gravado; emissão atrasada do ciclo já pago vai para a fatura aberta seguinte
    par.pagar(db, fatura, "Admin", date.today(), " Pix   pelo Inter ")
    db.commit()
    assert (fatura.status, fatura.saldo_pago, fatura.observacao) == ("paga", -1607.0, "Pix pelo Inter")
    assert par.resumo(db, fatura).situacao == "paga" and [x.fatura.id for x in par.faturas(db)] == [outra.fatura_parceiro_id]
    atrasada = _emitir(db, cons, "ATR999", 700, 0, 40, "PIX", dia)
    assert atrasada.fatura_parceiro_id != fatura.id and par.resumo(db, fatura).saldo == -1607.0
    with pytest.raises(Exception, match="já foi marcada"):
        par.pagar(db, fatura, "Admin", None, None)
    par.reabrir(db, fatura)
    assert fatura.status == "aberta" and fatura.saldo_pago is None
    # parceiro só com emissões no cartão: saldo a favor da agência (ele paga por Pix); sem ciclo: fatura sem datas
    oper = Fornecedor(nome="Operadora Modelo", tipo="operadora")
    db.add(oper)
    db.commit()
    so_cartao = _emitir(db, oper, "OPE001", 3000, 200, 415, "Cartão de crédito", dia)
    f2 = db.get(FaturaParceiro, so_cartao.fatura_parceiro_id)
    assert f2.fechamento is None and par.resumo(db, f2).saldo == 415.0
    assert par.pagar(db, f2, "Admin", None, None).saldo == 415.0 and par.resumo(db, f2).situacao == "recebida"
    # emissão que não é de parceiro não entra em fatura nenhuma
    milhas = Emissao(forma="fornecedor", fornecedor_id=cons.id, preco_venda=100)
    db.add(milhas)
    db.flush()
    assert par.colocar_na_fatura(db, milhas) is None and milhas.fatura_parceiro_id is None


def test_telas_do_cadastro_da_emissao_e_das_faturas(db, site):
    r = site.post("/fornecedores/novo", data={"nome": "Consolidadora Exemplo", "tipo": "consolidadora", "comissao_pct": "6,5",
                                              "ciclo_tipo": "mes", "ciclo_dias_mes": "15, 30", "ciclo_vence": "5"}, follow_redirects=False)
    assert r.status_code == 303
    cons = db.query(Fornecedor).filter_by(nome="Consolidadora Exemplo").one()
    assert (cons.comissao_pct, cons.ciclo_tipo, cons.ciclo_dias, cons.ciclo_vence) == (6.5, "mes", "15,30", 5)
    site.post("/fornecedores/novo", data={"nome": "Balcão", "tipo": "milhas", "comissao_pct": "9", "ciclo_tipo": "mes", "ciclo_dias_mes": "10"})
    balcao = db.query(Fornecedor).filter_by(nome="Balcão").one()
    assert balcao.comissao_pct is None and balcao.ciclo_tipo is None                # só consolidadora e operadora têm
    ficha = site.get(f"/fornecedores/{cons.id}").text
    assert 'name="comissao_pct"' in ficha and 'value="6,5' in ficha and 'value="15, 30"' in ficha and "Ciclo de fatura" in ficha
    site.post(f"/fornecedores/{cons.id}", data={"nome": "Consolidadora Exemplo", "tipo": "consolidadora", "comissao_pct": "6",
                                                "ciclo_tipo": "semana", "ciclo_dia_semana": "4", "ciclo_vence": "3", "ativo": "true"})
    db.refresh(cons)
    assert (cons.comissao_pct, cons.ciclo_tipo, cons.ciclo_dias, cons.ciclo_vence) == (6, "semana", "4", 3)

    from app.mvo import cartoes as regras_cartoes
    cartao = regras_cartoes.gravar_cartao(db, None, "Cartão principal", "1234", "credito", "", 25, 5)
    db.commit()
    tela = site.get("/emissoes/nova").text
    assert 'name="pagamento_parceiro"' in tela and 'data-comissao="6' in tela and 'name="cartao_parceiro_id"' in tela
    assert "Cartão de crédito da agência" in tela and 'data-vence="' in tela
    base = {"forma": "pagante", "parceiro_id": str(cons.id), "preco_venda": "1.800,00", "taxa_embarque": "95,00",
            "comissao_pct": "6", "origem": "FOR", "destino": "GRU", "passageiro_nome": "ANA LIMA", "cliente_nome": "Ana Lima"}
    assert site.post("/emissoes/nova", data={**base, "localizador": "FAT001", "metodo_pagamento": "PIX"}, follow_redirects=False).status_code == 303
    assert site.post("/emissoes/nova", data={**base, "localizador": "CAR001", "metodo_pagamento": "Cartão de crédito"}, follow_redirects=False).status_code == 303
    assert site.post("/emissoes/nova", data={**base, "localizador": "AGE001", "metodo_pagamento": "PIX", "pagamento_parceiro": "cartao_agencia",
                                             "cartao_parceiro_id": str(cartao.id), "cartao_parcelas": "2"}, follow_redirects=False).status_code == 303
    fat, car, age = (db.query(Emissao).filter_by(localizador=x).one() for x in ("FAT001", "CAR001", "AGE001"))
    assert (fat.pagamento_parceiro, car.pagamento_parceiro, age.pagamento_parceiro) == ("faturado", "cartao_cliente", "cartao_agencia")
    assert fat.fatura_parceiro_id and fat.fatura_parceiro_id == car.fatura_parceiro_id == age.fatura_parceiro_id
    assert (age.cartao_id, age.cartao_agencia) == (cartao.id, "Cartão principal · 1234")   # e entra na fatura do cartão
    pagina = site.get(f"/emissoes/{fat.id}").text
    assert "a pagar R$ 1.787,00" in pagina and f"/parceiros/faturas/{fat.fatura_parceiro_id}" in pagina

    lista = site.get("/parceiros/faturas").text
    assert "Faturas dos parceiros" in lista and "Consolidadora Exemplo" in lista and "pagar R$ 1.571,00" in lista   # 1787 − 108 − 108
    fatura = site.get(f"/parceiros/faturas/{fat.fatura_parceiro_id}").text
    assert "− R$ 1.787,00" in fatura and "+ R$ 108,00" in fatura and "Cartão da agência (Cartão principal · 1234) em 2x" in fatura
    assert "saldo: pagar ao parceiro por Pix ou boleto" in fatura and "Marcar como paga" in fatura
    planilha = site.get(f"/parceiros/faturas/{fat.fatura_parceiro_id}?formato=csv")
    assert planilha.headers["content-type"].startswith("text/csv") and "FAT001" in planilha.text and "1787,00" in planilha.text
    r = site.post(f"/parceiros/faturas/{fat.fatura_parceiro_id}/pagar", data={"dia": date.today().isoformat(), "observacao": "Pix"}, follow_redirects=False)
    assert r.status_code == 303
    paga = site.get(f"/parceiros/faturas/{fat.fatura_parceiro_id}").text
    assert "pago ao parceiro" in paga and "Reabrir a fatura" in paga
    assert "Consolidadora Exemplo" not in site.get("/parceiros/faturas").text.split("<table")[-1] or "Nenhuma fatura em aberto" in site.get("/parceiros/faturas").text
    assert "Consolidadora Exemplo" in site.get("/parceiros/faturas?ver=pagas").text
    assert site.post(f"/parceiros/faturas/{fat.fatura_parceiro_id}/reabrir", follow_redirects=False).status_code == 303
    assert "Faturas dos parceiros" in site.get("/emissoes").text                     # está no menu
    # editar a emissão: muda como o parceiro é pago
    site.post(f"/emissoes/{fat.id}", data={"localizador": "FAT001", "origem": "FOR", "destino": "GRU", "preco_venda": "1.800,00",
                                           "taxa_embarque": "95,00", "cliente_nome": "Ana Lima", "comissao_pct": "6", "comissao_valor": "108,00",
                                           "parceiro_id": str(cons.id), "pagamento_parceiro": "cartao_cliente"})
    db.refresh(fat)
    assert fat.pagamento_parceiro == "cartao_cliente" and par.valor_na_fatura(fat) == 108.0
