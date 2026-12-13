"""Milhas a pagar (13/12, 2ª etapa): antecipado inteiro, proporcional a cada uso, a emissão abate da negociação
mais antiga, crédito quando a emissão paga é cancelada, comissão da Oktoplus no dia 15 do mês seguinte, baixa com
comprovante (bate: paga; não bate: Administrador), ajuste de saldo com devolução e alerta de validade."""
from datetime import date, timedelta
from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.main import app
from app.models import Usuario
from app.models_mvo import AjusteNegociacao, ComprovanteMilhas, ContaPrograma, NegociacaoMilhas, PagamentoMilhas
from app.mvo import negociacoes as ng
from app.mvo import pagamentos_milhas as pm
from app.mvo.contas import ErroMVO, cancelar_lancamento, lancar
from app.mvo.dias_uteis import proximo_dia_util, somar_dias_corridos, somar_dias_uteis
from app.servicos import gerar_hash_senha

HOJE = date.today()


def _neg(db, modalidade="uso_curto", pontos=100_000, valor=1340.0, cpf="52998224725", comissao=None, origem="whatsapp", **mais):
    n = NegociacaoMilhas(origem=origem, modalidade=modalidade, programa="LATAM Pass", pontos=pontos, valor=valor,
                         comissao=comissao, comissao_pct=5 if comissao else (0 if origem == "oktoplus" else None),
                         consulta_nome="limpo", consulta_custo=0, cpfs_usados=1, pontuacao_confere=True, sem_bloqueio=True,
                         contrato_enviado=True, vendedor_nome="Ana Souza", vendedor_cpf=cpf, **mais)
    db.add(n)
    db.flush()
    ng.concluir(db, n, "teste")
    db.flush()
    return n


def _contas(db, n, tipo="vendedor", status=("pendente",)):
    return db.query(PagamentoMilhas).filter(PagamentoMilhas.negociacao_id == n.id, PagamentoMilhas.tipo == tipo,
                                            PagamentoMilhas.status.in_(status)).order_by(PagamentoMilhas.id).all()


def _imagem(cor="white") -> bytes:
    saida = BytesIO()
    Image.new("RGB", (30, 20), cor).save(saida, "PNG")
    return saida.getvalue()


def test_antecipado_inteiro_e_comissao_no_dia_15(db):
    n = _neg(db, "antecipado", comissao=67.0, origem="oktoplus")
    (conta,) = _contas(db, n)
    assert conta.valor == 1340 and conta.pontos == 100_000 and conta.vencimento == somar_dias_uteis(HOJE, 5)
    (comissao,) = _contas(db, n, "comissao")
    assert comissao.valor == 67 and comissao.vencimento == pm.vencimento_comissao(HOJE)
    assert pm.vencimento_comissao(date(2026, 12, 13)) == date(2027, 1, 15)
    assert pm.vencimento_comissao(date(2026, 7, 31)) == date(2026, 8, 17)   # 15/08/2026 é sábado
    # usar as milhas de uma compra antecipada não gera conta nova
    lancar(db, n.conta, "emissao", 40_000)
    assert len(_contas(db, n)) == 1 and pm.situacao(db, n).usados == 40_000


def test_apos_utilizacao_paga_proporcional_a_cada_uso(db):
    n = _neg(db, "uso_curto")
    assert _contas(db, n) == []                                   # nada usado, nada a pagar
    assert pm.a_usar(db) == (1340.0, 100_000)
    uso1 = lancar(db, n.conta, "emissao", 90_000)
    (c1,) = _contas(db, n)
    assert c1.pontos == 90_000 and c1.valor == 1206.0 and c1.vencimento == somar_dias_uteis(HOJE, 1)
    uso2 = lancar(db, n.conta, "emissao", 10_000)
    c1, c2 = _contas(db, n)
    assert c2.valor == 134.0 and c1.valor + c2.valor == 1340      # fecha exatamente o valor negociado
    assert pm.a_usar(db) == (0.0, 0)

    # emissão cancelada antes de pagar: a conta some
    cancelar_lancamento(db, uso1)
    assert [c.pontos for c in _contas(db, n)] == [10_000]
    # paga e depois cancelada: vira crédito; o próximo uso consome o crédito antes de gerar conta
    pm.pagar(db, _contas(db, n), _imagem(), "image/png", "gabi", 134.0, HOJE)
    cancelar_lancamento(db, uso2)
    s = pm.situacao(db, n)
    assert s.usados == 0 and s.credito_pontos == 10_000 and s.a_pagar == 0 and s.pago == 134
    lancar(db, n.conta, "emissao", 15_000)
    (nova,) = _contas(db, n)
    assert nova.pontos == 5_000 and nova.valor == 67.0
    assert pm.situacao(db, n).credito_pontos == 0


def test_trinta_dias_paga_na_data_e_depois_em_um_dia_util(db):
    n = _neg(db, "uso_30")
    assert n.vencimento == somar_dias_corridos(HOJE, 30)
    lancar(db, n.conta, "emissao", 20_000)
    depois = n.vencimento + timedelta(days=3)
    lancar(db, n.conta, "emissao", 30_000, data_efetivacao=depois)
    antes, tarde = _contas(db, n)
    assert antes.vencimento == n.vencimento and antes.valor == 268.0
    assert tarde.vencimento == somar_dias_uteis(depois, 1) and tarde.valor == 402.0


def test_emissao_abate_da_negociacao_mais_antiga(db):
    primeira = _neg(db, "uso_curto", pontos=50_000, valor=500.0)
    segunda = _neg(db, "uso_curto", pontos=30_000, valor=450.0)
    assert primeira.conta_id == segunda.conta_id
    lancar(db, primeira.conta, "emissao", 60_000)
    assert [(c.pontos, c.valor) for c in _contas(db, primeira)] == [(50_000, 500.0)]
    assert [(c.pontos, c.valor) for c in _contas(db, segunda)] == [(10_000, 150.0)]


def test_comprovante_que_bate_paga_e_o_que_nao_bate_vai_para_o_administrador(db, monkeypatch):
    db.add(Usuario(nome="Gabi Gestora", login="gabi", senha_hash=gerar_hash_senha("senha123"), papel="gestor"))
    n = _neg(db, "antecipado", comissao=67.0, origem="oktoplus")
    outro = _neg(db, "antecipado", pontos=20_000, valor=300.0, cpf="11144477735")
    db.commit()
    lido = {"valor": 1340.0}
    monkeypatch.setattr(pm, "ler_comprovante", lambda dados, mime, cliente_http=None: (lido["valor"], HOJE))
    from app import ia
    monkeypatch.setattr(ia, "configurada", lambda: True)
    monkeypatch.setattr(ia, "cota_disponivel", lambda db: True)
    monkeypatch.setattr(ia, "registrar_uso", lambda db: None)
    (conta,) = _contas(db, n)
    (comissao,) = _contas(db, n, "comissao")
    (do_outro,) = _contas(db, outro)

    with TestClient(app) as gestora, TestClient(app) as admin:
        gestora.post("/login", data={"login": "gabi", "senha": "senha123"})
        admin.post("/login", data={"login": "admin", "senha": "admin123"})
        pagina = gestora.get("/negociacoes/pagamentos").text
        assert "Ana Souza" in pagina and "1.340,00" in pagina and "Oktoplus" in pagina
        assert gestora.get("/negociacoes/pagamentos?ver=calendario").status_code == 200

        # sem comprovante não baixa; contas de pessoas diferentes num comprovante só também não
        assert "Anexe o print do comprovante" in gestora.post("/negociacoes/pagamentos/pagar", data={"ids": str(conta.id)}).text
        r = gestora.post("/negociacoes/pagamentos/pagar", data={"ids": [str(conta.id), str(do_outro.id)]},
                         files={"comprovante": ("c.png", _imagem(), "image/png")})
        assert "uma pessoa só" in r.text
        # bate com o devido: baixa na hora
        r = gestora.post("/negociacoes/pagamentos/pagar", data={"ids": str(conta.id)},
                         files={"comprovante": ("c.png", _imagem(), "image/png")})
        db.expire_all()
        assert "bate com o devido" in r.text and conta.status == "pago" and conta.pago_em == HOJE and conta.pago_por == "Gabi Gestora"
        # o mesmo comprovante não vale duas vezes
        lido["valor"] = 300.0
        r = gestora.post("/negociacoes/pagamentos/pagar", data={"ids": str(do_outro.id)},
                         files={"comprovante": ("c.png", _imagem(), "image/png")})
        db.expire_all()
        assert "já foi usado" in r.text and do_outro.status == "pendente"
        # não bate: fica para o Administrador; a Gestora não libera
        lido["valor"] = 60.0
        r = gestora.post("/negociacoes/pagamentos/pagar", data={"ids": str(comissao.id)},
                         files={"comprovante": ("c.png", _imagem("red"), "image/png")})
        db.expire_all()
        comp = db.query(ComprovanteMilhas).filter_by(status="conferir").one()
        assert "aguardando o Administrador" in r.text and comissao.status == "conferir" and comp.valor_esperado == 67
        assert gestora.post(f"/negociacoes/comprovantes/{comp.id}/decidir", data={"acao": "aprovar"}).status_code == 403
        assert gestora.get(f"/negociacoes/comprovantes/{comp.id}").headers["content-type"].startswith("image/")
        assert "Liberar como pago" in admin.get("/negociacoes/pagamentos").text
        admin.post(f"/negociacoes/comprovantes/{comp.id}/decidir", data={"acao": "recusar"})
        db.expire_all()
        assert comissao.status == "pendente" and comissao.comprovante_id is None
        gestora.post("/negociacoes/pagamentos/pagar", data={"ids": str(comissao.id)},
                     files={"comprovante": ("c.png", _imagem("blue"), "image/png")})
        comp = db.query(ComprovanteMilhas).filter_by(status="conferir").one()
        assert "Pagamento liberado" in admin.post(f"/negociacoes/comprovantes/{comp.id}/decidir", data={"acao": "aprovar"}).text
        db.expire_all()
        assert comissao.status == "pago"


def test_ajuste_de_saldo_sem_pagar_vale_na_hora_e_pago_exige_devolucao(db):
    n = _neg(db, "uso_curto")
    lancar(db, n.conta, "emissao", 20_000)
    with pytest.raises(ErroMVO, match="motivo"):
        pm.ajustar(db, n, 30_000, "", "gabi")
    with pytest.raises(ErroMVO, match="não foi usado"):
        pm.ajustar(db, n, 90_000, "o vendedor retirou as milhas", "gabi")
    aj = pm.ajustar(db, n, 30_000, "o vendedor retirou as milhas", "gabi")
    db.refresh(n.conta)
    assert aj.status == "aplicado" and n.capacidade == 70_000 and n.conta.saldo == 50_000
    assert pm.situacao(db, n).futuro == 670.0   # 50 mil ainda a usar

    # antecipado ainda não pago: a conta diminui junto
    pendente = _neg(db, "antecipado", pontos=40_000, valor=800.0, cpf="11144477735")
    pm.ajustar(db, pendente, 10_000, "anunciou a mais do que tinha", "gabi")
    (conta,) = _contas(db, pendente)
    assert conta.pontos == 30_000 and conta.valor == 600.0

    # antecipado já pago: só com devolução, comprovante e conferência do Administrador
    pm.pagar(db, [conta], _imagem("green"), "image/png", "gabi", 600.0, HOJE)
    with pytest.raises(ErroMVO, match="devolução"):
        pm.ajustar(db, pendente, 5_000, "o vendedor usou parte das milhas", "gabi")
    aj = pm.ajustar(db, pendente, 5_000, "o vendedor usou parte das milhas", "gabi", _imagem("yellow"), "image/png", 100.0)
    db.refresh(pendente.conta)
    assert aj.status == "conferir" and aj.pontos_pagos == 5_000 and aj.valor_devolucao == 100.0
    assert pendente.capacidade == 30_000                         # nada muda antes de o Administrador conferir
    with pytest.raises(ErroMVO, match="aguardando"):
        pm.ajustar(db, pendente, 1_000, "outro ajuste em cima", "gabi", _imagem("black"), "image/png", 20.0)
    pm.decidir_ajuste(db, aj, True, "admin")
    s = pm.situacao(db, pendente)
    assert aj.status == "aplicado" and pendente.capacidade == 25_000 and s.pago == 500.0 and s.pagos_pontos == 25_000
    recusado = pm.ajustar(db, pendente, 5_000, "mais uma retirada do vendedor", "gabi", _imagem("purple"), "image/png", None)
    pm.decidir_ajuste(db, recusado, False, "admin")
    assert recusado.status == "recusado" and pendente.capacidade == 25_000
    assert db.query(AjusteNegociacao).count() == 4


def test_numeros_da_tela_e_alerta_de_validade(db):
    curto = _neg(db, "uso_curto", validade_pontos=20_000, validade_data=HOJE + timedelta(days=20))
    lancar(db, curto.conta, "emissao", 25_000)
    _neg(db, "antecipado", pontos=10_000, valor=200.0, cpf="11144477735", validade_data=HOJE + timedelta(days=200))
    db.commit()
    abertas = pm.abertas(db)
    n = pm.numeros(db, abertas, HOJE)
    assert n["real"] == 535.0 and n["a_usar"] == 1005.0 and n["total"] == 1540.0 and n["pontos_a_usar"] == 75_000
    assert n["mes"]["qtd"] + n["vencidas"]["qtd"] >= 0 and n["hoje"]["qtd"] == 0
    semanas = pm.calendario(abertas, HOJE.year, HOJE.month, HOJE)
    assert len(semanas[0]) == 7 and any(d["hoje"] for s in semanas for d in s)

    (alerta,) = pm.validades_proximas(db, HOJE)
    assert alerta["dias"] == 20 and alerta["pontos"] == 20_000 and alerta["urgente"]
    with TestClient(app) as admin:
        admin.post("/login", data={"login": "admin", "senha": "admin123"})
        assert "Milhas perto de vencer" in admin.get("/negociacoes").text
        assert "Vencem em" in admin.get("/manager").text
        ficha = admin.get(f"/negociacoes/{curto.id}").text
        assert "Uso e pagamentos" in ficha and "Ajustar o saldo" in ficha and "335,00" in ficha
        r = admin.post(f"/negociacoes/{curto.id}/ajuste", data={"pontos": "5", "motivo": "o vendedor retirou 5 mil"})
        assert "Saldo ajustado" in r.text
        assert "Ajustes de saldo" in admin.get("/negociacoes/pagamentos").text
    db.expire_all()
    assert curto.capacidade == 95_000
    assert db.query(ContaPrograma).filter_by(id=curto.conta_id).one().saldo == 70_000
    assert proximo_dia_util(HOJE) >= HOJE
