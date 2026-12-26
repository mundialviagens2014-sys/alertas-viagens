"""Controle dos cartões da agência (26/12/2026): fatura, parcelas futuras, categorias, lançamento manual, arquivo da
fatura, taxas das emissões por milhas, pagamento a parceiros e o reembolso ao dono da conta."""
import json
from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models_mvo import (
    Cartao, Colaborador, ContaPrograma, Emissao, Fornecedor, ImportacaoCartao, LancamentoCartao, ParcelaCartao, ReembolsoTaxa,
)
from app.mvo import cartoes as ct
from app.mvo.contas import ErroMVO
from app.mvo.contas import lancar as lancar_pontos
from app.mvo.emissoes import cancelar_emissao, criar_emissao, editar_emissao

HOJE = date(2026, 12, 26)


@pytest.fixture()
def site(db):
    with TestClient(app) as c:
        assert c.post("/login", data={"login": "admin", "senha": "admin123"}).status_code == 200
        yield c


def _cartao(db, nome="Cartão principal", fecha=25, vence=5, tipo="credito"):
    c = ct.gravar_cartao(db, None, nome, "1234", tipo, "Banco Exemplo", fecha, vence)
    db.commit()
    return c


def test_cadastro_e_datas_da_fatura(db):
    c = _cartao(db)
    assert c.rotulo == "Cartão principal · 1234" and c.credito
    assert ct.vencimento_da_compra(c, date(2026, 12, 25)) == date(2027, 1, 5)      # no dia do fechamento: ainda nesta
    assert ct.vencimento_da_compra(c, date(2026, 12, 26)) == date(2027, 2, 5)      # depois: a seguinte
    assert ct.periodo_da_fatura(c, date(2027, 2, 5)) == (date(2026, 12, 26), date(2027, 1, 25))
    outro = _cartao(db, "Reserva", fecha=3, vence=10)                              # vence no mesmo mês do fechamento
    assert ct.vencimento_da_compra(outro, date(2026, 12, 26)) == date(2027, 1, 10)
    assert ct.vencimento_da_compra(outro, date(2027, 1, 3)) == date(2027, 1, 10)
    debito = _cartao(db, "Da conta", None, None, "debito")
    assert not debito.credito and ct.vencimento_da_compra(debito, date(2026, 12, 26)) == date(2026, 12, 31)
    with pytest.raises(ErroMVO, match="4 últimos"):
        ct.gravar_cartao(db, None, "X", "1234567812345678", "credito", "", 25, 5)   # nunca o número inteiro
    with pytest.raises(ErroMVO, match="fecha"):
        ct.gravar_cartao(db, None, "Y", "", "credito", "", None, 5)
    with pytest.raises(ErroMVO, match="Já existe"):
        ct.gravar_cartao(db, None, "cartão PRINCIPAL", "", "credito", "", 25, 5)


def test_parcelas_faturas_e_totais(db):
    c = _cartao(db)
    ct.lancar(db, c, date(2026, 12, 27), "Passagem", 215, 1, "Taxas de embarque")
    notebook = ct.lancar(db, c, date(2026, 11, 10), "Notebook", 12000, 10, "Equipamentos", ja_pagas=2)
    ct.lancar(db, c, date(2026, 12, 28), "Loja", 100, 3)                           # 33,33 + 33,33 + 33,34
    db.commit()
    assert [(p.numero, p.valor, p.vencimento) for p in notebook.itens][:2] == [(3, 1200.0, date(2027, 2, 5)), (4, 1200.0, date(2027, 3, 5))]
    assert len(notebook.itens) == 8 and notebook.itens[-1].vencimento == date(2027, 9, 5)
    assert [p.valor for p in db.query(ParcelaCartao).join(LancamentoCartao).filter(LancamentoCartao.descricao == "Loja").order_by(ParcelaCartao.numero)] == [33.33, 33.33, 33.34]
    p = ct.painel(db, c, hoje=HOJE)
    assert p.atual == date(2027, 2, 5) and p.total_atual == 1448.33               # 215 + 1200 + 33,33
    assert p.futuras == round(7 * 1200 + 33.33 + 33.34, 2) and p.em_aberto == round(p.total_atual + p.futuras, 2)
    assert p.no_ano == round(215 + 9600 + 100, 2) and not p.atrasadas
    atual = p.fatura_atual
    assert atual.por_categoria == [("Equipamentos", 1200.0), ("Taxas de embarque", 215.0), ("Sem categoria", 33.33)]
    assert atual.parceladas == 2 and atual.periodo == (date(2026, 12, 26), date(2027, 1, 25))
    assert [f.vencimento for f in p.proximas][:3] == [date(2027, 2, 5), date(2027, 3, 5), date(2027, 4, 5)]
    # pagar a fatura: sai do em aberto; reabrir: volta
    assert ct.pagar_fatura(db, c, date(2027, 2, 5), "Admin", None) == 1448.33
    depois = ct.painel(db, c, hoje=HOJE)
    assert depois.em_aberto == p.futuras and depois.proximas[0].vencimento == date(2027, 3, 5)
    with pytest.raises(ErroMVO, match="já foi marcada"):
        ct.pagar_fatura(db, c, date(2027, 2, 5), "Admin", None)
    ct.reabrir_fatura(db, c, date(2027, 2, 5))
    assert ct.painel(db, c, hoje=HOJE).em_aberto == p.em_aberto
    assert ct.painel(db, c, hoje=date(2027, 2, 10)).atrasadas[0].vencimento == date(2027, 2, 5)
    ct.apagar_lancamento(db, notebook)
    assert db.query(ParcelaCartao).filter_by(lancamento_id=notebook.id).count() == 0
    # débito: sem parcelas nem fatura em aberto, fica no mês
    d = _cartao(db, "Da conta", None, None, "debito")
    ct.lancar(db, d, date(2026, 12, 10), "Material", 640, 5)
    pd = ct.painel(db, d, hoje=HOJE)
    assert pd.total_atual == 640 and pd.em_aberto == 0 and pd.futuras == 0 and len(pd.faturas[0].parcelas) == 1


def test_categorias(db):
    assert ct.categorias(db)[:2] == ["Taxas de embarque", "Parceiros"] and "Equipamentos" in ct.categorias(db)
    assert ct.gravar_categorias(db, "Marketing\n  Equipamentos \nParceiros\nMarketing") == ["Taxas de embarque", "Parceiros", "Marketing", "Equipamentos"]


def test_ler_o_arquivo_da_fatura():
    assert ct.parcela_no_texto("LOJA EXEMPLO 03/10") == (3, 10) and ct.parcela_no_texto("X", "Parcela 2 de 6") == (2, 6)
    assert ct.parcela_no_texto("UBER 27/12") == (1, 1) and ct.parcela_no_texto("CIA AEREA") == (1, 1)
    inter = ("Data;Lançamento;Categoria;Tipo;Valor\n27/12/2026;CIA AEREA EXEMPLO;Viagem;Compra à vista;R$ 215,00\n"
             "10/11/2026;LOJA EXEMPLO;Lojas;Parcela 3/10;R$ 1.200,00\n20/12/2026;PAGAMENTO RECEBIDO;;;-R$ 500,00\n").encode()
    linhas, como = ct.ler_arquivo(inter, "fatura.csv", "text/csv", 2026)
    assert como == "planilha" and [(l["descricao"], l["valor"], l["parcela"], l["parcelas"]) for l in linhas] == [
        ("CIA AEREA EXEMPLO", 215.0, 1, 1), ("LOJA EXEMPLO", 1200.0, 3, 10)]
    nubank = b"date,title,amount\n2026-12-27,Loja Dois - Parcela 2/3,99.90\n2026-12-28,Pagamento recebido,-300\n"
    assert ct.ler_arquivo(nubank, "n.csv", "", 2026)[0] == [{"data": "2026-12-27", "descricao": "Loja Dois - Parcela 2/3", "valor": 99.9, "parcela": 2, "parcelas": 3}]
    ofx = (b"<OFX><CCSTMTRS><BANKTRANLIST><STMTTRN><DTPOSTED>20261227120000<TRNAMT>-89.90<MEMO>ASSINATURA EXEMPLO</STMTTRN>"
           b"<STMTTRN><DTPOSTED>20261220<TRNAMT>500.00<MEMO>PAGAMENTO RECEBIDO</STMTTRN></BANKTRANLIST></CCSTMTRS></OFX>")
    assert ct.ler_arquivo(ofx, "f.ofx", "", 2026) == ([{"data": "2026-12-27", "descricao": "ASSINATURA EXEMPLO", "valor": 89.9, "parcela": 1, "parcelas": 1}], "ofx")
    from openpyxl import Workbook
    import io
    wb = Workbook()
    wb.active.append(["Fatura de janeiro"])
    wb.active.append(["Data", "Descrição", "Valor"])
    wb.active.append([datetime(2026, 12, 29), "MERCADO 02/04", 50.5])
    saida = io.BytesIO()
    wb.save(saida)
    assert ct.ler_arquivo(saida.getvalue(), "f.xlsx", "", 2026) == ([{"data": "2026-12-29", "descricao": "MERCADO 02/04", "valor": 50.5, "parcela": 2, "parcelas": 4}], "planilha")
    # PDF ou print: só com a IA; com ela, a leitura vem no mesmo formato
    with pytest.raises(ErroMVO, match="CSV, Excel ou OFX"):
        ct.ler_arquivo(b"%PDF-1.4 ...", "fatura.pdf", "application/pdf", 2026)
    lido = ct.ler_arquivo(b"%PDF-1.4 ...", "fatura.pdf", "application/pdf", 2026, lambda dados, mime: {"lancamentos": [
        {"data": "27/12", "descricao": "HOTEL EXEMPLO", "valor": 300.0, "parcela": 1, "parcelas": 3},
        {"data": "28/12/2026", "descricao": "PAGAMENTO DE FATURA", "valor": 900.0}, {"data": "x", "descricao": "ruim", "valor": 1}]})
    assert lido == ([{"data": "2026-12-27", "descricao": "HOTEL EXEMPLO", "valor": 300.0, "parcela": 1, "parcelas": 3}], "ia")
    with pytest.raises(ErroMVO, match="vazio"):
        ct.ler_arquivo(b"", "f.csv", "", 2026)


def test_importar_sem_duplicar_o_que_ja_esta_no_mvo(db):
    c = _cartao(db)
    ja = ct.lancar(db, c, date(2026, 12, 27), "ABC123 · FOR → GRU", 215, 1, "Taxas de embarque", origem="taxas")
    db.commit()
    linhas = [{"data": "2026-12-28", "descricao": "CIA AEREA EXEMPLO", "valor": 215.0, "parcela": 1, "parcelas": 1},   # é a emissão (1 dia depois)
              {"data": "2026-11-10", "descricao": "LOJA EXEMPLO 03/10", "valor": 1200.0, "parcela": 3, "parcelas": 10},
              {"data": "2027-01-15", "descricao": "ASSINATURA EXEMPLO", "valor": 89.9, "parcela": 1, "parcelas": 1},
              {"data": "2027-01-16", "descricao": "NAO QUERO", "valor": 10.0, "parcela": 1, "parcelas": 1}]
    imp = ct.guardar_importacao(db, c, "fatura.csv", date(2027, 2, 5), linhas, "planilha", "Admin")
    conferidas = ct.conferir_importacao(db, imp)
    assert conferidas[0]["ja"].lancamento.id == ja.id and all(l["ja"] is None for l in conferidas[1:])
    assert ct.gravar_importacao(db, imp, {0: "", 1: "Equipamentos", 2: "Custos da empresa"}, "Admin") == 2   # a 0 já existe; a 3 ficou de fora
    db.commit()
    loja = db.query(LancamentoCartao).filter_by(descricao="LOJA EXEMPLO 03/10").one()
    assert (loja.valor_total, loja.parcelas, loja.origem, loja.categoria) == (12000.0, 10, "arquivo", "Equipamentos")
    assert [(p.numero, p.vencimento) for p in loja.itens][:2] == [(3, date(2027, 2, 5)), (4, date(2027, 3, 5))] and len(loja.itens) == 8
    assert db.query(LancamentoCartao).count() == 3 and db.query(ImportacaoCartao).count() == 0
    # o mesmo arquivo de novo: tudo já lançado; a fatura seguinte reconhece a parcela 4
    de_novo = ct.guardar_importacao(db, c, "fatura.csv", date(2027, 2, 5), linhas[:3], "planilha", "Admin")
    assert all(l["ja"] is not None for l in ct.conferir_importacao(db, de_novo))
    seguinte = ct.guardar_importacao(db, c, "fev.csv", date(2027, 3, 5), [{"data": "2026-11-10", "descricao": "LOJA EXEMPLO 04/10", "valor": 1200.0, "parcela": 4, "parcelas": 10}], "planilha", "Admin")
    assert ct.conferir_importacao(db, seguinte)[0]["ja"].numero == 4
    with pytest.raises(ErroMVO, match="nenhuma compra"):
        ct.guardar_importacao(db, c, "vazio.csv", date(2027, 2, 5), [], "planilha", "Admin")


def test_emissoes_no_cartao_e_reembolso_ao_dono_da_conta(db):
    c = _cartao(db)
    dono = Colaborador(nome="Colaborador A")
    db.add(dono)
    db.flush()
    conta = ContaPrograma(colaborador=dono, programa="Smiles")
    db.add(conta)
    db.flush()
    lancar_pontos(db, conta, "compra", 500_000, preco_milheiro=15)
    db.commit()
    dia = datetime(2026, 12, 27, 10)
    comum = dict(forma="programa_proprio", conta=conta, pontos=20000, preco_venda=900, taxa_embarque=95, taxa_bagagem=120,
                 data_emissao=dia, passageiros=[("ANA LIMA", None)], usuario="Admin")
    e1 = criar_emissao(db, localizador="TAX001", origem="FOR", destino="GRU", taxas_pagas_com="cartao", cartao_id=c.id, taxas_parcelas=2, **comum)
    db.commit()
    l = db.query(LancamentoCartao).filter_by(emissao_id=e1.id).one()
    assert (l.descricao, l.valor_total, l.parcelas, l.categoria, l.origem) == ("TAX001 · FOR → GRU", 215.0, 2, "Taxas de embarque", "taxas")
    assert [p.vencimento for p in l.itens] == [date(2027, 2, 5), date(2027, 3, 5)]
    with pytest.raises(ErroMVO, match="vem de uma emissão"):
        ct.apagar_lancamento(db, l)
    editar_emissao(db, e1, taxa_bagagem=0, taxas_parcelas=1)               # mudou a taxa: o lançamento acompanha
    db.commit()
    l = db.query(LancamentoCartao).filter_by(emissao_id=e1.id).one()
    assert l.valor_total == 95.0 and l.parcelas == 1
    cancelar_emissao(db, e1)
    db.commit()
    assert db.query(LancamentoCartao).filter_by(emissao_id=e1.id).count() == 0
    # no cartão do dono da conta: nada no cartão da agência; vira valor a pagar ao colaborador
    e2 = criar_emissao(db, localizador="DON002", taxas_pagas_com="dono", **comum)
    db.commit()
    r = db.query(ReembolsoTaxa).filter_by(emissao_id=e2.id).one()
    assert (r.valor, r.colaborador_nome, r.status) == (215.0, "Colaborador A", "pendente") and db.query(LancamentoCartao).count() == 0
    assert [x.id for x in ct.reembolsos(db)] == [r.id]
    ct.pagar_reembolso(db, r, "Admin")
    assert r.status == "pago" and ct.reembolsos(db) == [] and ct.reembolsos(db, pagos=True)[0].id == r.id
    e3 = criar_emissao(db, localizador="CLI003", taxas_pagas_com="cliente", **comum)
    e4 = criar_emissao(db, localizador="SEM004", taxas_pagas_com="cartao", cartao_id=None, **comum)   # sem cartão: não informa
    db.commit()
    assert e3.taxas_pagas_com == "cliente" and e4.taxas_pagas_com is None and db.query(LancamentoCartao).count() == 0
    # consolidadora paga com o cartão da agência: o total da emissão entra na fatura do cartão
    cons = Fornecedor(nome="Consolidadora Exemplo", tipo="consolidadora")
    db.add(cons)
    db.commit()
    e5 = criar_emissao(db, forma="pagante", fornecedor_id=cons.id, localizador="AGE005", preco_venda=1000, taxa_embarque=50,
                       comissao_parceiro=60, metodo_pagamento="PIX", pagamento_parceiro="cartao_agencia", cartao_id=c.id,
                       cartao_parcelas=3, data_emissao=dia, passageiros=[("ANA LIMA", None)], usuario="Admin")
    db.commit()
    l5 = db.query(LancamentoCartao).filter_by(emissao_id=e5.id).one()
    assert (l5.valor_total, l5.parcelas, l5.categoria, l5.origem) == (1050.0, 3, "Parceiros", "parceiro") and e5.cartao_agencia == "Cartão principal · 1234"
    e6 = criar_emissao(db, forma="pagante", fornecedor_id=cons.id, localizador="FAT006", preco_venda=1000, comissao_parceiro=60,
                       metodo_pagamento="PIX", cartao_id=c.id, data_emissao=dia, passageiros=[("ANA LIMA", None)], usuario="Admin")
    db.commit()
    assert e6.pagamento_parceiro == "faturado" and e6.cartao_id is None and db.query(LancamentoCartao).filter_by(emissao_id=e6.id).count() == 0
    # fatura do cartão já paga: editar a emissão não mexe no lançamento
    ct.pagar_fatura(db, c, date(2027, 2, 5), "Admin", None)
    editar_emissao(db, e5, preco_venda=2000)
    db.commit()
    assert db.query(LancamentoCartao).filter_by(emissao_id=e5.id).one().valor_total == 1050.0


def test_telas(db, site):
    r = site.post("/cartoes/novo", data={"nome": "Cartão principal", "final": "1234", "tipo": "credito", "banco": "Banco Exemplo",
                                         "fecha_dia": "25", "vence_dia": "5"})
    assert "cadastrado" in r.text and "Fatura" in r.text
    c = db.query(Cartao).one()
    assert "Guarde só os 4 últimos" in site.post("/cartoes/novo", data={"nome": "Outro", "final": "1234567812345678", "tipo": "credito",
                                                                       "fecha_dia": "25", "vence_dia": "5"}).text
    site.post("/cartoes/categorias", data={"categorias": "Marketing\nEquipamentos"})
    lista = site.get("/cartoes").text
    assert "Cartão principal · 1234" in lista and "Novo cartão" in lista and "Marketing" in lista
    hoje = date.today()
    r = site.post(f"/cartoes/{c.id}/lancar", data={"data": hoje.isoformat(), "valor": "1.200,00", "descricao": "Notebook",
                                                   "categoria": "Equipamentos", "parcelas": "4", "ja_pagas": "1"}, follow_redirects=False)
    assert r.status_code == 303
    l = db.query(LancamentoCartao).one()
    assert (l.valor_total, l.parcelas, l.categoria, len(l.itens)) == (1200.0, 4, "Equipamentos", 3)
    tela = site.get(f"/cartoes/{c.id}").text
    assert "Notebook" in tela and "parcela 2 de 4" in tela and "Próximas faturas" in tela and "Por categoria" in tela
    assert "Lançar manualmente" in tela and "Importar fatura (arquivo)" in tela and "R$ 300,00" in tela
    assert site.post(f"/cartoes/lancamentos/{l.id}/categoria", data={"categoria": "Marketing"}, headers={"X-Requested-With": "fetch"}).status_code == 204
    db.refresh(l)
    assert l.categoria == "Marketing"
    venc = l.itens[0].vencimento
    planilha = site.get(f"/cartoes/{c.id}?venc={venc.isoformat()}&formato=csv")
    assert planilha.headers["content-type"].startswith("text/csv") and "Notebook;Marketing;2/4;300,00" in planilha.text
    # importar um CSV, conferir e gravar
    arquivo = f"Data;Descrição;Valor\n{hoje:%d/%m/%Y};Notebook 02/04;300,00\n{hoje:%d/%m/%Y};ASSINATURA EXEMPLO;89,90\n{hoje:%d/%m/%Y};LOJA 02/05;50,00\n".encode()
    r = site.post(f"/cartoes/{c.id}/importar", data={"vencimento": venc.isoformat()}, files={"arquivo": ("fatura.csv", arquivo, "text/csv")}, follow_redirects=False)
    assert r.status_code == 303 and "/cartoes/importacao/" in r.headers["location"]
    conferencia = site.get(r.headers["location"]).text
    assert "Conferir antes de gravar" in conferencia and "já lançado" in conferencia and 'name="parcela_2"' in conferencia and 'value="2/5"' in conferencia and "sem IA" in conferencia
    imp = db.query(ImportacaoCartao).one()
    r = site.post(f"/cartoes/importacao/{imp.id}", data={"acao": "gravar", "linha": ["1", "2"], "categoria_1": "Marketing", "parcela_1": "", "parcela_2": "2/6"}, follow_redirects=False)   # corrigiu a parcela na tela
    assert r.status_code == 303
    assert {x.descricao: (x.categoria, x.parcelas) for x in db.query(LancamentoCartao).filter_by(origem="arquivo")} == {
        "ASSINATURA EXEMPLO": ("Marketing", 1), "LOJA 02/05": (None, 6)}
    assert "Escolha o arquivo" in site.post(f"/cartoes/{c.id}/importar", data={}).text
    # pagar e reabrir a fatura
    assert site.post(f"/cartoes/{c.id}/fatura/pagar", data={"vencimento": venc.isoformat(), "dia": hoje.isoformat()}, follow_redirects=False).status_code == 303
    assert "Reabrir a fatura" in site.get(f"/cartoes/{c.id}?venc={venc.isoformat()}").text
    assert site.post(f"/cartoes/{c.id}/fatura/reabrir", data={"vencimento": venc.isoformat()}, follow_redirects=False).status_code == 303
    # apagar um lançamento manual, editar o cadastro, menu
    assert site.post(f"/cartoes/lancamentos/{l.id}/apagar", follow_redirects=False).status_code == 303
    db.expire_all()
    assert db.query(LancamentoCartao).filter_by(descricao="Notebook").count() == 0
    site.post(f"/cartoes/{c.id}", data={"nome": "Cartão principal", "final": "1234", "tipo": "credito", "fecha_dia": "20", "vence_dia": "1", "ativo": "true"})
    db.refresh(c)
    assert (c.fecha_dia, c.vence_dia, c.ativo) == (20, 1, True)
    assert ">Cartões<" in site.get("/emissoes").text or "Cartões" in site.get("/emissoes").text
    # a emissão: o campo das taxas e a lista de cartões
    form = site.get("/emissoes/nova").text
    assert 'name="taxas_pagas_com"' in form and f'value="c{c.id}"' in form and "Cartão do dono da conta" in form and 'name="cartao_parceiro_id"' in form


def test_emissao_pela_tela_e_milhas_a_pagar(db, site):
    c = _cartao(db)
    dono = Colaborador(nome="Colaborador A")
    db.add(dono)
    db.flush()
    conta = ContaPrograma(colaborador=dono, programa="Smiles")
    db.add(conta)
    db.flush()
    lancar_pontos(db, conta, "compra", 500_000, preco_milheiro=15)
    db.commit()
    base = {"forma": "programa_proprio", "conta_id": str(conta.id), "pontos": "20", "preco_venda": "900,00", "taxa_embarque": "95,00",
            "taxa_bagagem": "120,00", "origem": "FOR", "destino": "GRU", "passageiro_nome": "ANA LIMA", "cliente_nome": "Ana Lima"}
    assert site.post("/emissoes/nova", data={**base, "localizador": "TEL001", "taxas_pagas_com": f"c{c.id}", "taxas_parcelas": "2"}, follow_redirects=False).status_code == 303
    assert site.post("/emissoes/nova", data={**base, "localizador": "TEL002", "taxas_pagas_com": "dono"}, follow_redirects=False).status_code == 303
    e1, e2 = (db.query(Emissao).filter_by(localizador=x).one() for x in ("TEL001", "TEL002"))
    assert (e1.taxas_pagas_com, e1.cartao_id, e1.taxas_parcelas) == ("cartao", c.id, 2) and e2.taxas_pagas_com == "dono"
    assert db.query(LancamentoCartao).filter_by(emissao_id=e1.id).one().valor_total == 215.0
    r = db.query(ReembolsoTaxa).one()
    pagina = site.get("/negociacoes/pagamentos").text
    assert "Taxas pagas no cartão do dono da conta" in pagina and "Colaborador A" in pagina and "R$ 215,00" in pagina
    assert site.post(f"/cartoes/reembolsos/{r.id}/pagar", follow_redirects=False).status_code == 303
    assert "Taxas pagas no cartão do dono da conta" not in site.get("/negociacoes/pagamentos").text
    # editar a emissão pela tela: passa as taxas para o cartão do cliente e o lançamento some
    site.post(f"/emissoes/{e1.id}", data={"localizador": "TEL001", "origem": "FOR", "destino": "GRU", "preco_venda": "900,00",
                                          "taxa_embarque": "95,00", "taxa_bagagem": "120,00", "cliente_nome": "Ana Lima", "taxas_pagas_com": "cliente"})
    db.refresh(e1)
    assert e1.taxas_pagas_com == "cliente" and e1.cartao_id is None and db.query(LancamentoCartao).filter_by(emissao_id=e1.id).count() == 0
