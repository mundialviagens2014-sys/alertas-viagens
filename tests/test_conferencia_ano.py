"""Conferência do ano (19/12): as emissões de jan a nov cruzadas com o extrato OFX (Stone e uma segunda conta)."""
from datetime import date, datetime, timedelta

import pytest

from app.models_mvo import Agencia, ConferenciaEmissao, Emissao, EmissaoPassageiro, LancamentoExtrato
from app.mvo import conferencia_ano as ca
from app.mvo import financeiro as fin
from app.mvo.contas import ErroMVO

HOJE = date(2026, 12, 19)


def _sit(db, emissao_id) -> str:
    """A situação de uma emissão; sem registro, vale "não encontrada"."""
    db.expire_all()
    c = db.query(ConferenciaEmissao).filter_by(emissao_id=emissao_id).one_or_none()
    return c.situacao if c else "nao_encontrada"


def _emissao(db, total, dia, agencia=None, cliente=None, localizador=None, passageiro=None):
    e = Emissao(data_emissao=datetime.combine(dia, datetime.min.time()) + timedelta(hours=10), preco_venda=total,
                agencia_id=agencia.id if agencia else None, cliente_nome=cliente, localizador=localizador,
                origem="FOR", destino="GRU", status="ativa")
    db.add(e)
    db.flush()
    if passageiro:
        db.add(EmissaoPassageiro(emissao_id=e.id, nome=passageiro))
        db.flush()
    return e


def _trn(dia, valor, nome, fitid, memo="", tipo="CREDIT"):
    return (f"<STMTTRN>\n<TRNTYPE>{tipo}\n<DTPOSTED>{dia:%Y%m%d}120000[-3:BRT]\n<TRNAMT>{valor}\n<FITID>{fitid}\n"
            f"<NAME>{nome}\n" + (f"<MEMO>{memo}\n" if memo else "") + "</STMTTRN>\n")


def ofx(transacoes: list[str], conta="123456-7", banco="197", xml=False) -> bytes:
    """Um OFX 1 (SGML, tags sem fechar) como o que a Stone exporta, ou OFX 2 (XML)."""
    corpo = (f"<OFX>\n<BANKMSGSRSV1>\n<STMTTRNRS>\n<STMTRS>\n<CURDEF>BRL\n<BANKACCTFROM>\n<BANKID>{banco}\n<BRANCHID>0001\n"
             f"<ACCTID>{conta}\n<ACCTTYPE>CHECKING\n</BANKACCTFROM>\n<BANKTRANLIST>\n<DTSTART>20260101\n<DTEND>20261130\n"
             + "".join(transacoes) + "</BANKTRANLIST>\n</STMTRS>\n</STMTTRNRS>\n</BANKMSGSRSV1>\n</OFX>\n")
    if xml:
        corpo = corpo.replace("\n<", "<")
        import re
        corpo = re.sub(r"<(TRNTYPE|DTPOSTED|TRNAMT|FITID|NAME|MEMO|BANKID|BRANCHID|ACCTID|ACCTTYPE|CURDEF|DTSTART|DTEND)>([^<]*)",
                       r"<\1>\2</\1>", corpo)
        return ('<?xml version="1.0" encoding="UTF-8"?><?OFX OFXHEADER="200" VERSION="211"?>' + corpo).encode()
    cabeca = "OFXHEADER:100\nDATA:OFXSGML\nVERSION:102\nSECURITY:NONE\nENCODING:USASCII\nCHARSET:1252\n\n"
    return (cabeca + corpo).encode("cp1252")


@pytest.fixture()
def sol(db):
    a = Agencia(nome="Agência Sol", razao_social="SOL VIAGENS E TURISMO LTDA", documento="12345678000190", tipo_negocio="B2B")
    db.add(a)
    db.commit()
    return a


def test_ler_ofx_sgml_e_xml():
    dados = ofx([_trn(date(2026, 3, 11), "1000.00", "PIX RECEBIDO", "A1", "AGENCIA SOL VIAGENS"),
                 _trn(date(2026, 3, 12), "-50.00", "TARIFA", "A2", tipo="DEBIT"),
                 _trn(date(2026, 3, 13), "1.234,56", "JOSÉ AÇÃO", "A3")])
    ext = ca.ler_ofx(dados)
    assert ext.conta == "Stone · ag 0001 · conta 123456-7" and ext.banco == "Stone"
    assert [(c["data"], c["valor"], c["fitid"]) for c in ext.creditos] == [(date(2026, 3, 11), 1000.0, "A1"),
                                                                          (date(2026, 3, 13), 1234.56, "A3")]
    assert ext.creditos[1]["nome"] == "JOSÉ AÇÃO" and ext.debitos == 1 and ext.inicio == date(2026, 1, 1)
    x = ca.ler_ofx(ofx([_trn(date(2026, 5, 2), "75.10", "PIX DE ANA &amp; CIA", "X9")], conta="999", banco="260", xml=True))
    assert x.conta == "Nubank · ag 0001 · conta 999" and x.creditos[0]["nome"] == "PIX DE ANA & CIA"
    with pytest.raises(ErroMVO, match="não é um extrato OFX"):
        ca.ler_ofx(b"%PDF-1.4 extrato")


def test_cruzamento_decisoes_e_a_receber(db, sol):
    e1 = _emissao(db, 1000, date(2026, 3, 10), sol, localizador="AAA111")             # valor e nome
    e2 = _emissao(db, 300, date(2026, 4, 5), sol, localizador="BBB222")               # num Pix só (750)
    e3 = _emissao(db, 450, date(2026, 4, 5), sol, localizador="CCC333")
    e4 = _emissao(db, 2000, date(2026, 5, 10), cliente="Maria Oliveira Santos")       # em duas partes
    e5 = _emissao(db, 880, date(2026, 6, 10), cliente="João Pereira")                 # só o valor
    e6 = _emissao(db, 500, date(2026, 7, 10), cliente="Carlos Lima")                  # não aparece
    e7 = _emissao(db, 640, date(2026, 8, 3), cliente="Pedro Alves", passageiro="Luana Ribeiro Costa")  # passageiro pagou
    _emissao(db, 999, date(2026, 12, 3), sol)                                          # dezembro: fora da conferência
    db.commit()
    stone = ofx([_trn(date(2026, 3, 11), "1000.00", "PIX RECEBIDO", "S1", "AGENCIA SOL VIAGENS LTDA"),
                 _trn(date(2026, 4, 6), "750.00", "PIX RECEBIDO", "S2", "SOL VIAGENS E TURISMO"),
                 _trn(date(2026, 5, 1), "1000.00", "PIX RECEBIDO", "S3", "MARIA O SANTOS"),
                 _trn(date(2026, 5, 12), "1000.00", "PIX RECEBIDO", "S4", "MARIA O SANTOS"),
                 _trn(date(2026, 6, 12), "880.00", "PIX RECEBIDO", "S5", "FULANO DE TAL"),
                 _trn(date(2026, 8, 4), "640.00", "PIX RECEBIDO", "S6", "LUANA R COSTA"),
                 _trn(date(2026, 9, 1), "3500.00", "REPASSE CARTAO", "S7", "STONE PAGAMENTOS")])
    reg = ca.importar(db, stone, "stone.ofx", "Admin")
    db.commit()
    assert reg.entradas == 7 and reg.repetidas == 0
    sit = {c.emissao_id: c for c in db.query(ConferenciaEmissao)}
    assert {k: v.situacao for k, v in sit.items()} == {e1.id: "encontrada", e2.id: "encontrada", e3.id: "encontrada",
                                                       e4.id: "encontrada", e5.id: "provavel", e7.id: "encontrada"}
    assert _sit(db, e6.id) == "nao_encontrada"      # sem registro: não gasta linha no banco
    assert sit[e1.id].regra.startswith("Valor e nome batem") and sit[e2.id].regra.startswith("Num Pix só")
    assert sit[e4.id].regra.startswith("Pago em 2 entradas") and len(ca._lista(sit[e4.id].lancamentos)) == 2
    assert sit[e5.id].regra.startswith("Só o valor bate")
    # o mesmo arquivo de novo: recusado; outro arquivo com um lançamento repetido e uma conta nova
    with pytest.raises(ErroMVO, match="já foi importado"):
        ca.importar(db, stone, "stone.ofx", "Admin")
    db.rollback()
    repetido = ofx([_trn(date(2026, 3, 11), "1000.00", "PIX RECEBIDO", "S1", "AGENCIA SOL VIAGENS LTDA"),
                    _trn(date(2026, 9, 2), "10.00", "PIX", "S8")])
    assert ca.importar(db, repetido, "stone-set.ofx", "Admin").repetidas == 1
    db.commit()
    # o painel: totais, meses e as entradas sem emissão (o repasse de cartão e o Pix de R$ 10)
    p = ca.painel(db)
    assert p["emissoes"] == 7 and p["inicio"] == date(2026, 1, 1) and p["fim"] == date(2026, 11, 30)
    assert p["totais"]["encontrada"]["emissoes"] == 5 and p["conferidas"] == 5
    assert sorted(l.valor for l in p["livres"]) == [10.0, 3500.0]
    # decisões do Administrador
    ca.confirmar(db, e5.id, "Admin")
    ca.mandar_para_a_receber(db, e6.id, "Admin")
    db.commit()
    assert e6.id in [t.emissao.id for t in fin.titulos(db, HOJE)]          # virou dívida (vencida)
    assert e1.id not in [t.emissao.id for t in fin.titulos(db, HOJE)]
    fora = fin.fora_do_periodo(db)
    assert fora["conferidas"] == 7 and fora["emissoes"] == 7
    # "não é este pagamento": a entrada sai e não volta a ser sugerida para esta emissão
    ca.recusar(db, e1.id, "Admin")
    db.commit()
    c1 = db.query(ConferenciaEmissao).filter_by(emissao_id=e1.id).one()
    s1 = db.query(LancamentoExtrato).filter_by(fitid="S1").one()
    assert c1.situacao == "nao_encontrada" and str(s1.id) in c1.recusados
    p = ca.painel(db)
    linha = next(ln for ln in p["linhas"] if ln.item.emissao.id == e1.id)
    ca.sugerir(p, [linha])
    assert s1.id not in [l.id for l in linha.sugestoes]
    # o Administrador escolhe outra entrada; pago por outro meio pede o motivo
    with pytest.raises(ErroMVO, match="como foi pago"):
        ca.paga_por_outro_meio(db, e1.id, "Admin", "")
    ca.vincular(db, e1.id, [s1.id], "Admin")
    db.commit()
    assert db.query(ConferenciaEmissao).filter_by(emissao_id=e1.id).one().decidido_por == "Admin"
    # importar outro extrato não desfaz o que o Administrador decidiu
    outra = ofx([_trn(date(2026, 7, 11), "500.00", "PIX RECEBIDO", "B1", "CARLOS LIMA")], conta="555", banco="001")
    ca.importar(db, outra, "bb.ofx", "Admin")
    db.commit()
    assert db.query(ConferenciaEmissao).filter_by(emissao_id=e6.id).one().situacao == "a_receber"
    # desfazer: o MVO decide de novo e agora acha o Pix do Carlos na segunda conta
    ca.desfazer(db, e6.id)
    db.commit()
    assert db.query(ConferenciaEmissao).filter_by(emissao_id=e6.id).one().situacao == "encontrada"
    assert e6.id not in [t.emissao.id for t in fin.titulos(db, HOJE)]
    # a planilha da auditoria
    from openpyxl import load_workbook
    import io
    wb = load_workbook(io.BytesIO(ca.planilha(db)))
    assert wb.sheetnames == ["Emissões", "Entradas sem emissão", "Extratos"] and wb["Emissões"].max_row == 8


def test_entrada_ignorada_e_tirar_extrato(db, sol):
    e = _emissao(db, 3500, date(2026, 9, 1), cliente="Ana Souza")
    db.commit()
    reg = ca.importar(db, ofx([_trn(date(2026, 9, 1), "3500.00", "REPASSE CARTAO", "R1", "STONE")]), "a.ofx", "Admin")
    db.commit()
    assert db.query(ConferenciaEmissao).filter_by(emissao_id=e.id).one().situacao == "provavel"
    lanc = db.query(LancamentoExtrato).one()
    ca.ignorar_entrada(db, lanc.id)
    db.commit()
    assert _sit(db, e.id) == "nao_encontrada"
    ca.ignorar_entrada(db, lanc.id, False)
    ca.apagar_extrato(db, reg)
    db.commit()
    assert db.query(LancamentoExtrato).count() == 0
    assert _sit(db, e.id) == "nao_encontrada" and db.query(ConferenciaEmissao).count() == 0


def test_pela_tela(db, sol):
    from fastapi.testclient import TestClient

    from app.main import app

    e = _emissao(db, 1000, date(2026, 3, 10), sol, localizador="TELA77")
    f = _emissao(db, 420, date(2026, 6, 2), cliente="Bruno Teixeira")
    db.commit()
    with TestClient(app) as site:
        assert site.post("/login", data={"login": "admin", "senha": "admin123"}).status_code == 200
        tela = site.get("/financeiro/conferencia").text
        assert "Conferência de 2026" in tela and "Falta o extrato" in tela and 'name="extrato"' in tela
        assert "Abrir a conferência" in site.get("/financeiro").text
        arquivo = ofx([_trn(date(2026, 3, 11), "1000.00", "PIX RECEBIDO", "T1", "AGENCIA SOL")])
        r = site.post("/financeiro/conferencia/extrato",
                      files=[("extrato", ("stone.ofx", arquivo, "application/x-ofx")),
                             ("extrato", ("errado.pdf", b"%PDF-1.4", "application/pdf"))], follow_redirects=False)
        assert r.status_code == 303
        pagina = site.get("/financeiro/conferencia").text
        assert "errado.pdf: Este arquivo não é um extrato OFX" in pagina and "Encontradas: 1" in pagina
        assert "Bruno Teixeira" in pagina and "TELA77" not in pagina        # para decidir: só a não encontrada
        assert "TELA77" in site.get("/financeiro/conferencia", params={"ver": "encontrada"}).text
        r = site.post(f"/financeiro/conferencia/{f.id}/outro-meio", data={"motivo": "Dinheiro", "ver": "", "ancora": str(f.id)},
                      follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].endswith(f"#e{f.id}")
        db.expire_all()
        assert db.query(ConferenciaEmissao).filter_by(emissao_id=f.id).one().motivo == "Dinheiro"
        assert "Nada para decidir" in site.get("/financeiro/conferencia").text
        planilha = site.get("/financeiro/conferencia/planilha.xlsx")
        assert planilha.status_code == 200 and planilha.content[:2] == b"PK"
        assert site.post(f"/financeiro/conferencia/{e.id}/inventada", follow_redirects=False).status_code == 404


def test_conferencia_nao_carrega_as_emissoes_inteiras_nem_regrava_tudo(db, sol):
    """19/12: a tela levava 20 a 40 s em produção e deixava o MVO lento. Agora lê só colunas, guarda as emissões por
    90 s, não cria linha para "não encontrada" e só regrava o que mudou."""
    from sqlalchemy import event

    from app.database import engine

    for n in range(60):
        _emissao(db, 100 + n, date(2026, 2, 1) + timedelta(days=n), sol if n % 2 else None, cliente=f"Cliente Numero{n} Teste")
    db.commit()
    ca.importar(db, ofx([_trn(date(2026, 2, 2), "101.00", "PIX RECEBIDO", "P1", "AGENCIA SOL")]), "a.ofx", "Admin")
    db.commit()
    assert db.query(ConferenciaEmissao).count() == 1          # só a encontrada tem linha
    consultas = []
    ouvir = lambda conn, cursor, sql, *resto: consultas.append(sql)   # noqa: E731
    event.listen(engine, "before_cursor_execute", ouvir)
    try:
        p = ca.painel(db)
        ca.sugerir(p, p["linhas"][:150])
        primeira = len(consultas)
        ca.painel(db)                                         # de novo: as emissões já estão guardadas
        ca.cruzar(db)
        db.commit()
    finally:
        event.remove(engine, "before_cursor_execute", ouvir)
    assert p["emissoes"] == 60 and primeira <= 8, consultas
    assert not [c for c in consultas if c.lstrip().upper().startswith(("UPDATE", "INSERT"))], consultas
    assert ca._soma(750, [(0, 300), (1, 450), (2, 750), (3, 10)], 14) == [0, 1] and ca._soma(10, [(0, 3), (1, 4)], 14) is None
