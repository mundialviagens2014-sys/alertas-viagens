"""Financeiro → A receber: quem deve, a baixa pelo comprovante (IA simulada), parcial, critérios e conferência."""
from datetime import date, datetime, timedelta

import pytest

from app.models_mvo import Agencia, Cobranca, Emissao, Recebimento
from app.mvo import cobrancas as cb
from app.mvo import financeiro as fin
from app.mvo.contas import ErroMVO
from app.mvo.dias_uteis import somar_dias_uteis

HOJE = date(2026, 12, 17)   # quinta-feira


def _emissao(db, total, dia=date(2026, 12, 15), agencia=None, cliente=None, localizador=None, **extra):
    e = Emissao(data_emissao=datetime.combine(dia, datetime.min.time()) + timedelta(hours=10), preco_venda=total,
                agencia_id=agencia.id if agencia else None, cliente_nome=cliente, localizador=localizador,
                origem="FOR", destino="GRU", status="ativa", **extra)
    db.add(e)
    db.flush()
    return e


@pytest.fixture()
def base(db):
    cb.gravar_config(db, [{"nome": "Principal", "tipo": "cnpj", "chave": "11.222.333/0001-81",
                           "titular": "Mundial Turismo LTDA", "cidade": "Crateus"}], "", 2)
    agencia = Agencia(nome="Agência Sol", tipo_negocio="B2B")
    db.add(agencia)
    db.flush()
    db.commit()
    return agencia


def _lido(valor, **troca):
    lido = {"e_comprovante": True, "concluido": True, "agendamento": False, "tipo": "pix", "valor": valor,
            "data": "16/12/2026", "hora": "10:31", "pagador": "AGENCIA SOL VIAGENS", "recebedor": "MUNDIAL TURISMO LTDA",
            "recebedor_documento": "11.222.333/0001-81", "id_transacao": "E1234567820261216103112345678901"}
    lido.update(troca)
    return fin.arrumar_leitura(lido)


def test_quem_deve_vencimento_e_resumo(db, base):
    a = _emissao(db, 1000, date(2026, 12, 15), base, localizador="AAA111")           # venceu em 16/12
    b = _emissao(db, 500, date(2026, 12, 16), base, localizador="BBB222")            # vence hoje (17/12)
    c = _emissao(db, 800, date(2026, 12, 16), cliente="José da Silva")               # combinado: dia 30
    _emissao(db, 300, date(2026, 12, 16), cliente="Jose da silva", localizador="DDD") # o mesmo cliente, sem acento
    _emissao(db, 999, date(2026, 11, 20), base)                                       # antes do início: fora
    cancelada = _emissao(db, 700, date(2026, 12, 16), base)
    cancelada.status = "cancelada"
    fin.mudar_vencimento(db, c, date(2026, 12, 30))
    db.commit()
    lista = fin.titulos(db, HOJE)
    assert [t.emissao.id for t in lista][:2] == [a.id, b.id]
    assert fin.vencimento_padrao(a) == date(2026, 12, 16) == somar_dias_uteis(date(2026, 12, 15), 1)
    devedores = fin.agrupar(lista)
    assert [(d.nome, d.tipo, d.pendente, d.vencido, d.vence_hoje) for d in devedores] == [
        ("Agência Sol", "agencia", 1500.0, 1000.0, 500.0), ("José da Silva", "cliente", 1100.0, 0.0, 300.0)]
    assert devedores[0].atraso == 1 and devedores[0].mais_antigo == date(2026, 12, 16)
    r = fin.resumo(lista)
    assert (r["a_receber"], r["vence_hoje"], r["vencido"], r["devedores"]) == (2600.0, 800.0, 1000.0, 2)
    fora = fin.fora_do_periodo(db)
    assert fora["emissoes"] == 1 and fora["valor"] == 999.0 and fora["meses"][0]["mes"] == 11
    with pytest.raises(ErroMVO):
        fin.mudar_vencimento(db, c, date(2026, 12, 1))   # antes da emissão


def test_baixa_automatica_quando_os_quatro_criterios_batem(db, base):
    a = _emissao(db, 1000, date(2026, 12, 15), base, localizador="AAA111")
    b = _emissao(db, 500, date(2026, 12, 16), base, localizador="BBB222")
    db.commit()
    chave = f"a:{base.id}"
    # o valor fecha com uma emissão só (a de R$ 500): baixa nela, sozinho
    rec = fin.anexar(db, "Ana", chave, b"print-1", "image/png", _lido(500), hoje=HOJE)
    assert rec.status == "ativo" and rec.origem == "auto" and rec.conta == "Principal" and rec.pendencias is None
    assert [(i.emissao_id, i.valor) for i in rec.itens] == [(b.id, 500.0)]
    assert [t.emissao.id for t in fin.titulos(db, HOJE, chave)] == [a.id]
    # o mesmo arquivo de novo: recusado
    with pytest.raises(ErroMVO, match="já foi usado"):
        fin.anexar(db, "Ana", chave, b"print-1", "image/png", _lido(1000), hoje=HOJE)
    # outro arquivo com o mesmo identificador: não baixa sozinho
    rec2 = fin.anexar(db, "Ana", chave, b"print-2", "image/png", _lido(1000), hoje=HOJE)
    assert rec2.status == "conferir" and "já foi usado" in rec2.pendencias
    with pytest.raises(ErroMVO, match="repetido"):
        fin.confirmar(db, rec2, "Ana", 1000, date(2026, 12, 16), hoje=HOJE)
    fin.descartar(db, rec2, "Ana")
    # o total em aberto, com outro identificador: baixa sozinho
    rec3 = fin.anexar(db, "Ana", chave, b"print-3", "application/pdf", _lido(1000, id_transacao="E999"), hoje=HOJE)
    assert rec3.status == "ativo" and fin.titulos(db, HOJE, chave) == []
    db.commit()
    mes = fin.recebido_no_mes(db, 2026, 12)
    assert mes["total"] == 1500.0 and mes["baixas"] == 2 and mes["a_conferir"] == 2
    fin.conferir_no_extrato(db, rec3, "Dono")
    assert fin.recebido_no_mes(db, 2026, 12)["a_conferir"] == 1


@pytest.mark.parametrize("troca, trecho", [
    ({"recebedor": "Fulano de Tal", "recebedor_documento": ""}, "não é uma das contas"),
    ({"agendamento": True}, "AGENDAMENTO"),
    ({"concluido": False}, "não diz que o pagamento foi concluído"),
    ({"id_transacao": ""}, "identificador"),
    ({"valor": 400}, "baixa parcial"),
    ({"valor": 2000}, "sobram"),
    ({"data": "20/12/2026"}, "futuro"),
    ({"e_comprovante": False}, "não parece um comprovante"),
])
def test_cada_criterio_que_falha_pede_confirmacao(db, base, troca, trecho):
    _emissao(db, 1000, date(2026, 12, 15), base)
    _emissao(db, 500, date(2026, 12, 16), base)
    db.commit()
    dados = dict(valor=1500)
    dados.update(troca)
    rec = fin.anexar(db, "Ana", f"a:{base.id}", b"x", "image/jpeg", _lido(**dados), hoje=HOJE)
    assert rec.status == "conferir" and trecho in rec.pendencias and not rec.itens
    assert len(fin.titulos(db, HOJE, f"a:{base.id}")) == 2   # nada foi baixado


def test_baixa_parcial_sobra_e_desfazer(db, base):
    a = _emissao(db, 1000, date(2026, 12, 15), base)
    b = _emissao(db, 500, date(2026, 12, 16), base)
    db.commit()
    chave = f"a:{base.id}"
    rec = fin.anexar(db, "Ana", chave, b"p1", "image/jpeg", _lido(1200), hoje=HOJE)
    assert rec.status == "conferir" and "baixa parcial" in rec.pendencias
    with pytest.raises(ErroMVO):
        fin.confirmar(db, rec, "Ana", 0, date(2026, 12, 16), hoje=HOJE)
    fin.confirmar(db, rec, "Ana", 1200, date(2026, 12, 16), hoje=HOJE)
    # abate da que vence primeiro: a inteira e 200 da segunda
    assert rec.status == "ativo" and rec.origem == "confirmada" and [(i.emissao_id, i.valor) for i in rec.itens] == [(a.id, 1000.0), (b.id, 200.0)]
    (t,) = fin.titulos(db, HOJE, chave)
    assert (t.emissao.id, t.pago, t.falta, t.situacao) == (b.id, 200.0, 300.0, "parcial")
    # paga a mais: quita e sobra
    rec2 = fin.anexar(db, "Ana", chave, b"p2", "image/jpeg", _lido(350, id_transacao="E2"), hoje=HOJE)
    fin.confirmar(db, rec2, "Ana", 350, date(2026, 12, 17), hoje=HOJE)
    assert fin.titulos(db, HOJE, chave) == [] and rec2.sobra == 50.0 and fin.creditos(db, chave) == 50.0
    # o Administrador desfaz a primeira: volta a dever o que ela tinha abatido
    with pytest.raises(ErroMVO):
        fin.estornar(db, rec, "Dono", "x")
    fin.estornar(db, rec, "Dono", "o dinheiro não caiu")
    abertos = {t.emissao.id: t.falta for t in fin.titulos(db, HOJE, chave)}
    assert abertos == {a.id: 1000.0, b.id: 200.0}
    # só nas emissões marcadas
    rec3 = fin.anexar(db, "Ana", chave, b"p3", "image/jpeg", _lido(200, id_transacao="E3"), [b.id], hoje=HOJE)
    assert rec3.status == "ativo" and [(i.emissao_id, i.valor) for i in rec3.itens] == [(b.id, 200.0)]


def test_cobranca_paga_conta_e_o_comprovante_fecha_a_cobranca(db, base):
    from app.models import Usuario

    dono = db.query(Usuario).first()
    a = _emissao(db, 1000, date(2026, 12, 15), base, localizador="AAA111")
    b = _emissao(db, 500, date(2026, 12, 16), base, localizador="BBB222")
    db.commit()
    c1 = cb.criar(db, dono, tipo="agencia", devedor_nome="Agência Sol", emissoes=[a], agencia_id=base.id)
    c2 = cb.criar(db, dono, tipo="agencia", devedor_nome="Agência Sol", emissoes=[b], agencia_id=base.id)
    cb.marcar_paga(db, c1, dono, quando=date.today())   # paga pelo link, do jeito antigo
    chave = f"a:{base.id}"
    (t,) = fin.titulos(db, HOJE, chave)
    assert t.emissao.id == b.id and t.cobranca.id == c2.id
    pagas = [x for x in fin.titulos(db, HOJE, chave, so_abertos=False) if not x.aberto]
    assert pagas[0].pela_cobranca
    rec = fin.anexar(db, "Ana", chave, b"c", "image/jpeg", _lido(500), hoje=HOJE)
    assert rec.status == "ativo" and db.get(Cobranca, c2.id).status == "paga" and "Financeiro" in c2.pago_por
    fin.estornar(db, rec, "Dono", "comprovante errado")
    assert db.get(Cobranca, c2.id).status == "aberta"


def test_pela_tela_do_devedor_ao_recebido(db, base, monkeypatch):
    from fastapi.testclient import TestClient

    from app import ia
    from app.main import app

    hoje = date.today()
    e = _emissao(db, 640.5, hoje, base, localizador="TELA01")
    fin.salvar_configuracao(db, min(hoje, fin.INICIO_PADRAO))
    db.commit()
    monkeypatch.setattr(ia, "configurada", lambda: True)
    monkeypatch.setattr(ia, "cota_disponivel", lambda db: True)
    monkeypatch.setattr(ia, "registrar_uso", lambda db: None)
    leituras = [_lido(640.5, data=hoje.strftime("%d/%m/%Y"), agendamento=True),
                _lido(640.5, data=hoje.strftime("%d/%m/%Y"), id_transacao="EOK1")]
    monkeypatch.setattr(fin, "ler_comprovante", lambda dados, mime, cliente_http=None: leituras.pop(0))
    pdf = b"%PDF-1.4 comprovante de teste"
    with TestClient(app) as site:
        assert site.post("/login", data={"login": "admin", "senha": "admin123"}).status_code == 200
        tela = site.get("/financeiro").text
        assert "Agência Sol" in tela and "640,50" in tela and "recebido em" in tela and "Conferência de" in tela
        d = f"a:{base.id}"
        pagina = site.get("/financeiro/devedor", params={"d": d}).text
        assert "TELA01" in pagina and 'name="comprovante"' in pagina and 'accept="image/*,application/pdf"' in pagina
        # sem arquivo: recusa
        r = site.post("/financeiro/comprovante", data={"d": d}, follow_redirects=False)
        assert r.status_code == 303 and "devedor" in r.headers["location"]
        # agendamento: não baixa, vai para a confirmação
        r = site.post("/financeiro/comprovante", data={"d": d, "emissao": str(e.id)},
                      files={"comprovante": ("agendado.pdf", pdf, "application/pdf")}, follow_redirects=False)
        assert "/financeiro/recebimentos/" in r.headers["location"]
        conf = site.get(r.headers["location"]).text
        assert "AGENDAMENTO" in conf and "Confirmar a baixa" in conf and "Abrir o PDF" in conf
        rec_id = int(r.headers["location"].rsplit("/", 1)[1])
        assert site.get(f"/financeiro/recebimentos/{rec_id}/arquivo").content == pdf
        assert site.post(f"/financeiro/recebimentos/{rec_id}/descartar", follow_redirects=False).status_code == 303
        # o comprovante certo: baixa na hora
        r = site.post("/financeiro/comprovante", data={"d": d},
                      files={"comprovante": ("pago.pdf", pdf + b" 2", "application/pdf")}, follow_redirects=False)
        assert r.headers["location"].startswith("/financeiro/devedor")
        db.expire_all()
        rec = db.query(Recebimento).filter_by(status="ativo").one()
        assert rec.origem == "auto" and rec.itens[0].emissao_id == e.id
        assert "Nada em aberto" in site.get("/financeiro/devedor", params={"d": d}).text
        recebidos = site.get("/financeiro/recebidos").text
        assert "640,50" in recebidos and "Conferi no extrato" in recebidos
        assert site.post(f"/financeiro/recebimentos/{rec.id}/extrato", data={"conferido": "1"}, follow_redirects=False).status_code == 303
        assert site.post(f"/financeiro/recebimentos/{rec.id}/desfazer", data={"motivo": "teste de estorno"}, follow_redirects=False).status_code == 303
        assert "TELA01" in site.get("/financeiro/devedor", params={"d": d}).text
        assert site.post(f"/financeiro/emissoes/{e.id}/vencimento", data={"d": d, "vencimento": (hoje + timedelta(days=9)).isoformat()},
                         follow_redirects=False).status_code == 303
        db.expire_all()
        assert db.get(Emissao, e.id).vencimento_pagamento == hoje + timedelta(days=9)
