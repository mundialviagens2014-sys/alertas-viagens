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
                         contrato_enviado=True, vendedor_cpf=cpf, **{"vendedor_nome": "Ana Souza", **mais})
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
    # usar as milhas de uma compra antecipada não gera conta nova, mas o valor inteiro passa a vencer no dia do uso
    assert pm.a_pagar_ao_usar(db) == {n.conta_id: {"valor": 1340.0, "vendedor": "Ana Souza"}}
    uso = lancar(db, n.conta, "emissao", 40_000)
    (conta,) = _contas(db, n)
    assert pm.situacao(db, n).usados == 40_000 and conta.vencimento == HOJE and conta.valor == 1340
    cancelar_lancamento(db, uso)                       # uso desfeito: volta o prazo máximo dos 5 dias úteis
    assert _contas(db, n)[0].vencimento == somar_dias_uteis(HOJE, 5)
    # transferência e resgate também contam como uso (decisão do dono): o valor inteiro vence no dia
    lancar(db, n.conta, "resgate", 5_000)
    assert pm.situacao(db, n).usados == 5_000 and _contas(db, n)[0].vencimento == HOJE
    pm.pagar(db, _contas(db, n), _imagem("orange"), "image/png", "gabi", 1340.0, HOJE)
    assert pm.a_pagar_ao_usar(db) == {}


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
        assert "marque contas de um bloco só" in r.text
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
        assert "Liberar e ajustar a quantidade" in admin.get("/negociacoes/pagamentos").text
        admin.post(f"/negociacoes/comprovantes/{comp.id}/decidir", data={"acao": "recusar"})
        db.expire_all()
        assert comissao.status == "pendente" and comissao.comprovante_id is None
        gestora.post("/negociacoes/pagamentos/pagar", data={"ids": str(comissao.id)},
                     files={"comprovante": ("c.png", _imagem("blue"), "image/png")})
        comp = db.query(ComprovanteMilhas).filter_by(status="conferir").one()
        # liberar um valor diferente do devido pede o motivo; a conta é baixada pelo valor pago e fica em Ajustes
        assert "escreva o motivo" in admin.post(f"/negociacoes/comprovantes/{comp.id}/decidir", data={"acao": "aprovar"}).text
        r = admin.post(f"/negociacoes/comprovantes/{comp.id}/decidir",
                       data={"acao": "aprovar", "valor_pago": "60,00", "observacao": "a Oktoplus deu desconto na comissão"})
        db.expire_all()
        aj = db.query(AjusteNegociacao).one()
        assert "Pagamento liberado" in r.text and comissao.status == "pago" and comissao.valor == 60
        assert aj.tipo == "pagamento" and aj.pontos == 0 and aj.valor_devolucao == -7 and "desconto" in aj.motivo
        assert "Pagamento ajustado" in admin.get("/negociacoes/pagamentos").text


def test_comprovante_que_nao_bate_ajusta_a_quantidade_usada(db):
    """Após utilização: pagou menos porque usou menos (ou mais porque usou mais) do que as emissões registram."""
    n = _neg(db, "uso_curto")
    lancar(db, n.conta, "emissao", 90_000)                    # registrado: 90 mil = R$ 1.206,00
    (conta,) = _contas(db, n)
    comp = pm.pagar(db, [conta], _imagem("gray"), "image/png", "gabi", 1072.0, HOJE)   # pagaram 80 mil
    assert comp.status == "conferir" and conta.status == "conferir"
    pm.decidir_comprovante(db, comp, True, "admin", "usamos 80 mil das 90 mil registradas")
    s = pm.situacao(db, n)
    assert conta.status == "pago" and conta.valor == 1072.0 and conta.pontos == 80_000
    assert n.uso_ajuste == -10_000 and s.usados == 80_000 and s.a_usar == 20_000 and s.a_pagar == 0 and s.futuro == 268.0
    assert _contas(db, n) == []                                # nenhuma conta nova nasce pela diferença
    # usou mais do que o registrado: o acerto soma
    lancar(db, n.conta, "emissao", 5_000)
    (nova,) = _contas(db, n)
    comp = pm.pagar(db, [nova], _imagem("pink"), "image/png", "gabi", None, HOJE)      # a IA não leu o valor
    with pytest.raises(ErroMVO, match="Informe o valor"):
        pm.decidir_comprovante(db, comp, True, "admin", "sem valor")
    pm.decidir_comprovante(db, comp, True, "admin", "usamos 7 mil, 2 mil a mais combinadas com ele", valor_pago=93.8)
    assert nova.pontos == 7_000 and n.uso_ajuste == -8_000 and pm.situacao(db, n).usados == 87_000
    assert db.query(AjusteNegociacao).filter_by(tipo="pagamento").count() == 2


def test_emissao_em_conta_antecipada_nao_paga_avisa_pagamento_imediato(db):
    n = _neg(db, "antecipado")
    db.commit()
    with TestClient(app) as admin:
        admin.post("/login", data={"login": "admin", "senha": "admin123"})
        form = admin.get("/emissoes/nova").text + admin.get("/emissoes/nova/contas").text
        assert 'data-pagar="R$ 1.340,00 a Ana Souza"' in form and 'id="alerta-pagar"' in form
        r = admin.post("/emissoes/nova", data={"forma": "programa_proprio", "conta_id": n.conta_id, "pontos": "30",
                                               "localizador": "ABC123", "passageiro_nome": "Carlos Lima"})
        assert "Pagamento imediato" in r.text, r.text[-1500:]
    db.expire_all()
    assert _contas(db, n)[0].vencimento == HOJE


def _planilha(linhas) -> bytes:
    import openpyxl

    livro = openpyxl.Workbook()
    aba = livro.active
    aba.title = "Compras"
    aba.append(["Linha original", "Recebimento", "Nome", "CPF", "Fora da Oktoplus", "Data da compra", "Pontos", "Cia",
                "Valor a pagar", "Milheiro", "Pagar até", "Pagamento", "Dias em atraso", "Chave PIX", "Tipo da chave",
                "Banco ou anotação", "Contato", "Conferir"])
    for linha in linhas:
        aba.append(linha)
    saida = BytesIO()
    livro.save(saida)
    return saida.getvalue()


def test_historico_da_planilha_e_cruzamento_das_pendentes(db):
    from datetime import datetime

    from app.models_mvo import Colaborador, Lancamento

    # contas que já existem no MVO (as milhas já estão no estoque): uma pelo CPF, outra só pelo nome com código no fim
    ana = Colaborador(nome="ANA SOUZA 0412", cpf="529.982.247-25")
    carlos = Colaborador(nome="Carlos Pereira LT01")
    db.add_all([ana, carlos])
    db.flush()
    conta_ana = ContaPrograma(colaborador_id=ana.id, programa="Smiles")
    conta_carlos = ContaPrograma(colaborador_id=carlos.id, programa="LATAM Pass")
    db.add_all([conta_ana, conta_carlos])
    db.flush()
    lancar(db, conta_ana, "compra", 200_000, valor=2000.0, data_efetivacao=date(2026, 10, 1))
    lancar(db, conta_ana, "emissao", 30_000, data_efetivacao=date(2026, 12, 1))     # usada depois da negociação de novembro
    lancar(db, conta_carlos, "compra", 50_000, valor=1000.0, data_efetivacao=date(2026, 11, 25))
    db.commit()
    lancamentos_antes = db.query(Lancamento).count()

    arquivo = _planilha([
        [2, "Antecipado", "BRENO MAGALHAES", "", "", datetime(2020, 1, 20), 18000, "AZUL", 293.4, None, datetime(2020, 1, 27), "PAGO", None, "", "", "BRADESCO", "OK", ""],
        [5000, "Após o uso", "DAVI ROCHA", "111.444.777-35", "", datetime(2026, 9, 1), 60000, "GOL", 800.0, None, datetime(2026, 10, 1), "PENDENTE", None, "", "", "", "OK", "Milheiro fora da faixa: conferir"],
        [6000, "Após o uso", "ANA SOUZA LIMA", "529.982.247-25", "Sim", datetime(2026, 11, 20), 100000, "GOL", 1340.0, None, datetime(2026, 12, 21), "PENDENTE", None, "ana@exemplo.com", "E-mail", "", "OK", ""],
        [6001, "Após o uso", "CARLOS LIMA PEREIRA", "", "", datetime(2026, 11, 25), 50000, "LATAM", 1120.0, None, datetime(2026, 12, 2), "PENDENTE", None, 85999990000, "", "", "", ""],
        [6002, "Após o uso", "MARIA SILVA COSTA", "", "", datetime(2026, 12, 1), 20000, "GOL", 268.0, None, datetime(2026, 12, 31), "PENDENTE", None, "", "", "", "", ""],
        [6003, "", "ELIAS NUNES", "", "", None, "x", "LATAM", None, None, None, "CANCELADA", None, "", "", "", "", ""],
        [None, "", "", "", "", None, None, "", None, None, None, "", None, "", "", "", "", ""],
    ])
    with TestClient(app) as admin:
        admin.post("/login", data={"login": "admin", "senha": "admin123"})
        r = admin.post("/negociacoes/importar", files={"planilha": ("limpa.xlsx", arquivo, "application/octet-stream")})
        assert "Histórico importado: 6 negociações novas" in r.text
        assert "Pendentes de novembro/2026 em diante: 3" in r.text
        assert "2 foram ligadas a contas do MVO (1 pelo CPF, 1 pelo nome) e 1 ficaram sem ligação (1 sem conta" in r.text
        contas_antes = db.query(PagamentoMilhas).count()
        r = admin.post("/negociacoes/importar", files={"planilha": ("limpa.xlsx", arquivo, "application/octet-stream")})
        assert "0 negociações novas" in r.text and db.query(PagamentoMilhas).count() == contas_antes   # não duplica
        assert db.query(NegociacaoMilhas).count() == 6

        neg_ana = db.query(NegociacaoMilhas).filter_by(ref_importacao="planilha:6000").one()
        neg_carlos = db.query(NegociacaoMilhas).filter_by(ref_importacao="planilha:6001").one()
        maria = db.query(NegociacaoMilhas).filter_by(ref_importacao="planilha:6002").one()
        davi = db.query(NegociacaoMilhas).filter_by(ref_importacao="planilha:5000").one()
        # o prazo sai do cruzamento das datas: 31 dias = 30 dias corridos; 7 dias = prazo curto
        assert (neg_ana.modalidade, neg_carlos.modalidade, davi.modalidade) == ("uso_30", "uso_curto", "uso_30")
        # pendente anterior a novembro: só na observação, sem conta a pagar
        assert davi.pagamento_planilha is None and davi.historico and "anterior a novembro/2026" in davi.observacao
        assert "Milheiro fora da faixa" in davi.observacao and _contas(db, davi, status=("pendente", "pago")) == []
        # ligadas à conta que já existia: nada entra de novo no estoque; o que foi usado desde a compra vira conta
        assert neg_ana.conta_id == conta_ana.id and neg_ana.ligacao_planilha == "cpf" and not neg_ana.historico
        assert neg_carlos.conta_id == conta_carlos.id and neg_carlos.ligacao_planilha == "nome"
        assert db.query(Lancamento).count() == lancamentos_antes
        db.refresh(conta_ana)
        assert conta_ana.saldo == 170_000
        (da_ana,) = _contas(db, neg_ana)
        assert da_ana.pontos == 30_000 and da_ana.valor == 402.0 and da_ana.vencimento == date(2026, 12, 21)
        assert _contas(db, neg_carlos) == []                       # ainda não usada: nada a pagar
        # a que não achou conta fica no histórico, marcada, e dá para ligar à mão
        assert maria.conta_id is None and maria.ligacao_planilha == "sem_conta" and maria.historico
        sem = admin.get("/negociacoes?historico=sem_ligacao").text
        assert "MARIA SILVA COSTA" in sem and "ANA SOUZA LIMA" not in sem and "sem conta no MVO" in sem
        ficha = admin.get(f"/negociacoes/{maria.id}").text
        assert "Pendente sem ligação" in ficha and "Ligar a esta conta" in ficha and "ANA SOUZA 0412" in ficha
        r = admin.post(f"/negociacoes/{maria.id}/ligar", data={"conta_id": conta_ana.id})
        assert "Negociação ligada à conta" in r.text
        db.expire_all()
        assert maria.conta_id == conta_ana.id and maria.ligacao_planilha == "manual"
        assert "Veio da planilha antiga" in admin.get(f"/negociacoes/{neg_ana.id}").text
        lista = admin.get("/negociacoes").text
        assert "BRENO MAGALHAES" not in lista and "6 negociações" in lista
        # recorrência dos vendedores (sistema novo + histórico)
        vend = admin.get("/negociacoes/vendedores?minimo=1").text
        assert "Vendedores recorrentes" in vend and "BRENO MAGALHAES" in vend
    elias = db.query(NegociacaoMilhas).filter_by(ref_importacao="planilha:6003").one()
    assert elias.status == "nao_fechada" and elias.pontos is None and "Sem data" in elias.observacao
    assert ng.conversao(db)["concluida"]["qtd"] == 0               # nada da planilha entra na taxa de conversão
    v = {x["nome"]: x for x in ng.vendedores(db)}
    assert v["ANA SOUZA LIMA"]["vendas"] == 1 and v["DAVI ROCHA"]["pontos"] == 60_000

    # a mesma compra já registrada no sistema novo não gera a pendência de novo
    novo = _neg(db, "uso_curto", pontos=20_000, valor=268.0, cpf="39053344705")
    novo.vendedor_nome = "Bruna Alves"
    db.commit()
    r = ng.importar_planilha(db, _planilha([[7000, "Após o uso", "BRUNA ALVES", "390.533.447-05", "", datetime.now(), 20000,
                                             "LATAM", 268.0, None, datetime.now() + timedelta(days=7), "PENDENTE", None, "", "", "", "", ""]]), "admin")
    assert r["cruzamento"]["ja_existe"] == 1
    assert db.query(NegociacaoMilhas).filter_by(ref_importacao="planilha:7000").one().conta_id is None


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
    from app.mvo import validade

    curto = _neg(db, "uso_curto")
    lancar(db, curto.conta, "emissao", 25_000)
    pago = _neg(db, "antecipado", pontos=10_000, valor=200.0, cpf="11144477735", validade_pontos=4_000,
                validade_data=HOJE + timedelta(days=20))
    db.commit()
    abertas = pm.abertas(db)
    n = pm.numeros(db, abertas, HOJE)
    assert n["real"] == 535.0 and n["a_usar"] == 1005.0 and n["total"] == 1540.0 and n["pontos_a_usar"] == 75_000
    semanas = pm.calendario(abertas, HOJE.year, HOJE.month, HOJE)
    assert len(semanas[0]) == 7 and any(d["hoje"] for s in semanas for d in s)

    # a validade informada na triagem virou um lote da conta
    (alerta,) = validade.proximas(db, HOJE)
    assert alerta["dias"] == 20 and alerta["pontos"] == 4_000 and alerta["urgente"] and alerta["conta"].id == pago.conta_id
    lotes = validade.por_conta(db)[pago.conta_id]["lotes"]
    # as primeiras milhas debitadas são as mais velhas: voo depois do vencimento põe essas milhas em risco
    assert validade.risco_na_emissao(lotes, 6_000, HOJE + timedelta(days=40)) == {"pontos": 4_000, "data": HOJE + timedelta(days=20)}
    assert validade.risco_na_emissao(lotes, 6_000, HOJE + timedelta(days=10)) is None
    with TestClient(app) as admin:
        admin.post("/login", data={"login": "admin", "senha": "admin123"})
        assert "Milhas perto de vencer" in admin.get("/negociacoes").text
        assert "Vencem em" in admin.get("/manager").text
        disp = admin.get("/disponibilidade").text
        assert "Milhas vencendo em até 30 dias" in disp and "4.000 vencem" in disp
        form = admin.get("/emissoes/nova").text + admin.get("/emissoes/nova/contas").text
        assert "data-lotes='[[4000," in form and 'id="alerta-validade"' in form
        conta_pagina = admin.get(f"/contas/{pago.conta_id}").text
        assert "Validade das milhas" in conta_pagina and "restam 4.000" in conta_pagina
        # emissão para um voo depois do vencimento: destaque ao registrar
        r = admin.post("/emissoes/nova", data={"forma": "programa_proprio", "conta_id": pago.conta_id, "pontos": "3",
                                               "localizador": "VAL123", "passageiro_nome": "Carlos Lima",
                                               "data_ida": (HOJE + timedelta(days=40)).isoformat()})
        assert "Atenção à validade: 3.000 das milhas desta emissão vencem" in r.text and "voltam vencidas" in r.text
        ficha = admin.get(f"/negociacoes/{curto.id}").text
        assert "Uso e pagamentos" in ficha and "Ajustar o saldo" in ficha and "335,00" in ficha
        r = admin.post(f"/negociacoes/{curto.id}/ajuste", data={"pontos": "5", "motivo": "o vendedor retirou 5 mil"})
        assert "Saldo ajustado" in r.text
        assert "Ajustes de saldo" in admin.get("/negociacoes/pagamentos").text
        # mais um lote na mesma conta, pela página da conta
        admin.post(f"/contas/{pago.conta_id}/lotes", data={"pontos": "2", "data": (HOJE + timedelta(days=90)).isoformat()})
    db.expire_all()
    assert curto.capacidade == 95_000
    assert db.query(ContaPrograma).filter_by(id=curto.conta_id).one().saldo == 70_000
    # 3 mil já saíram do lote de 4 mil; o segundo lote ficou inteiro
    assert validade.por_conta(db)[pago.conta_id]["lotes"] == [[1_000, (HOJE + timedelta(days=20)).isoformat()],
                                                             [2_000, (HOJE + timedelta(days=90)).isoformat()]]


def test_lotes_de_validade_abatem_dos_mais_velhos_e_voltam_no_cancelamento(db):
    from app.models_mvo import LoteValidade
    from app.mvo import validade

    n = _neg(db, "uso_curto")
    conta = n.conta
    db.add(LoteValidade(conta_id=conta.id, pontos=10_000, data=HOJE + timedelta(days=30), registrado_em=HOJE))
    db.add(LoteValidade(conta_id=conta.id, pontos=90_000, data=HOJE + timedelta(days=300), registrado_em=HOJE))
    db.flush()
    uso = lancar(db, conta, "emissao", 25_000)
    assert [i["resto"] for i in validade.restos(db, [conta.id])[conta.id]] == [0, 75_000]
    assert validade.proximas(db, HOJE) == []                       # as 10 mil que venciam já foram usadas
    cancelar_lancamento(db, uso)                                   # cancelou: voltam com a validade original
    assert [i["resto"] for i in validade.restos(db, [conta.id])[conta.id]] == [10_000, 90_000]
    # passou da data sem usar: aparece como vencida até lançarem a expiração, que vira prejuízo
    depois = HOJE + timedelta(days=31)
    (vencida,) = [v for v in validade.proximas(db, depois) if v["vencida"]]
    assert vencida["pontos"] == 10_000
    lancar(db, conta, "expiracao", 10_000, data_efetivacao=HOJE)
    assert validade.prejuizo(db)["pontos"] == 10_000 and validade.prejuizo(db)["valor"] == 134.0
    assert _contas(db, n) == []                                    # expiração não é uso: não gera conta a pagar



def test_aguardando_uso_aparece_e_filtros_de_milhas_a_pagar(db):
    """Negociação após utilização ainda sem uso aparece em Milhas a pagar (aguardando uso); filtros e pesquisa."""
    trinta = _neg(db, "uso_30", pontos=38_000, valor=509.20, origem="oktoplus", numero_op="19894102587729",
                  vendedor_nome="Ivan Sganderla")   # como o print do dono: concluída, nada usado ainda
    curto = _neg(db, "uso_curto", cpf="11144477735")
    lancar(db, curto.conta, "emissao", 25_000)                                  # vira conta de R$ 335,00
    antecipado = _neg(db, "antecipado", pontos=10_000, valor=200.0, cpf="39053344705", vendedor_nome="Bruno Lima")
    db.commit()
    esperando = pm.aguardando_uso(db)
    assert [(a.negociacao.id, a.pontos, a.valor) for a in esperando] == [(trinta.id, 38_000, 509.2), (curto.id, 75_000, 1005.0)]
    assert esperando[0].quando == pm.data_dos_30_dias(trinta) and esperando[1].quando is None

    with TestClient(app) as admin:
        admin.post("/login", data={"login": "admin", "senha": "admin123"})
        tela = admin.get("/negociacoes/pagamentos").text
        assert "Aguardando uso" in tela and "Ivan Sganderla" in tela and "op. 19894102587729" in tela
        assert "R$ 509,20" in tela and "1 dia útil após cada uso" in tela and "Bruno Lima" in tela
        # pesquisa pelo nº da operação: só a do Ivan (e nenhuma conta a pagar)
        tela = admin.get("/negociacoes/pagamentos?q=19894102587729").text
        assert "Ivan Sganderla" in tela and "Bruno Lima" not in tela and "Nenhuma conta a pagar com esses filtros" in tela
        tela = admin.get("/negociacoes/pagamentos?q=ivan").text
        assert "Ivan Sganderla" in tela and "Ana Souza" not in tela
        # situação: só aguardando uso / só as que vencem neste mês
        tela = admin.get("/negociacoes/pagamentos?situacao=aguardando").text
        assert "Ivan Sganderla" in tela and "Bruno Lima" not in tela and 'id="form-pagar"' not in tela
        tela = admin.get("/negociacoes/pagamentos?situacao=vencidas").text
        assert 'id="aguardando"' not in tela and "Nenhuma conta a pagar" in tela
        # valor e origem
        tela = admin.get("/negociacoes/pagamentos?valor_de=300&valor_ate=400").text
        assert "R$ 335,00" in tela and "Bruno Lima" not in tela and "Ivan Sganderla" not in tela
        tela = admin.get("/negociacoes/pagamentos?origem=oktoplus").text
        assert "Ivan Sganderla" in tela and "Bruno Lima" not in tela
        # vencimento: a do antecipado vence em até 5 dias úteis
        fim = somar_dias_uteis(HOJE, 5).isoformat()
        tela = admin.get(f"/negociacoes/pagamentos?venc_de={HOJE.isoformat()}&venc_ate={fim}&tipo=vendedor").text
        assert "Bruno Lima" in tela and "Ivan Sganderla" not in tela
        # os números do alto levam à lista já filtrada
        tela = admin.get("/negociacoes/pagamentos").text
        assert 'href="/negociacoes/pagamentos?situacao=aguardando#aguardando"' in tela and 'href="/negociacoes/pagamentos?situacao=vencidas"' in tela
        assert "data-sem-filtro-auto" in tela   # esta tela tem filtros próprios
    assert antecipado.id


def test_blocos_por_pessoa_e_programa(db, monkeypatch):
    """31/12/2026: as contas da mesma pessoa no mesmo programa ficam juntas e são pagas num comprovante só.
    Programas diferentes, pagamentos diferentes. As comissões da Oktoplus formam um bloco."""
    a1 = _neg(db, "antecipado", pontos=50_000, valor=500.0, comissao=25.0, origem="oktoplus")
    a2 = _neg(db, "antecipado", pontos=30_000, valor=450.0, comissao=22.5, origem="oktoplus", chave_pix="ana@exemplo.com")
    smiles = _neg(db, "antecipado", pontos=10_000, valor=150.0)
    smiles.programa = "Smiles"
    sem_cpf_1 = _neg(db, "antecipado", pontos=10_000, valor=100.0, cpf="11144477735", vendedor_nome="Bruno  Lima", chave_pix="111.222.333-44")
    sem_cpf_2 = _neg(db, "antecipado", pontos=10_000, valor=110.0, cpf="39053344705", vendedor_nome="BRUNO LIMA", chave_pix="11122233344")
    outro_pix = _neg(db, "antecipado", pontos=10_000, valor=120.0, cpf="11144477735", vendedor_nome="bruno lima", chave_pix="bruno@exemplo.com")
    for n in (sem_cpf_1, sem_cpf_2, outro_pix):       # negociação antiga, sem CPF: junta pelo nome
        n.vendedor_cpf = None
    db.commit()
    pendentes = db.query(PagamentoMilhas).filter_by(status="pendente").all()
    blocos = {b.chave: b for b in pm.blocos(pendentes)}
    assert set(blocos) == {"cpf:52998224725|latam pass", "cpf:52998224725|smiles", "nome:bruno lima|latam pass", "oktoplus"}
    ana = blocos["cpf:52998224725|latam pass"]
    assert (ana.nome, ana.programa, ana.total, len(ana.contas), ana.negociacoes) == ("Ana Souza", "LATAM Pass", 950.0, 2, 2)
    assert ana.chaves_pix == ["ana@exemplo.com"] and blocos["oktoplus"].total == 47.5 and blocos["oktoplus"].nome == "Oktoplus"
    bruno = blocos["nome:bruno lima|latam pass"]
    assert bruno.total == 330.0 and bruno.chaves_pix == ["111.222.333-44", "bruno@exemplo.com"]     # a mesma chave escrita de 2 jeitos conta 1
    assert [b.mais_antiga for b in pm.blocos(pendentes)] == sorted(b.mais_antiga for b in blocos.values())
    # um comprovante para o bloco inteiro; misturar programas (ou pessoas) não pode
    with pytest.raises(ErroMVO, match="um bloco só"):
        pm.pagar(db, ana.contas + blocos["cpf:52998224725|smiles"].contas, _imagem("red"), "image/png", "gabi", 1100.0, HOJE)
    comp = pm.pagar(db, ana.contas, _imagem("blue"), "image/png", "gabi", 950.0, HOJE)
    assert comp.status == "bateu" and all(p.status == "pago" for p in ana.contas) and _contas(db, smiles)[0].status == "pendente"
    # não bateu: o Administrador diz em qual conta (de qual negociação) a diferença entra
    comp = pm.pagar(db, bruno.contas, _imagem("green"), "image/png", "gabi", 320.0, HOJE)
    assert comp.status == "conferir"
    with pytest.raises(ErroMVO, match="escolha em qual conta"):
        pm.decidir_comprovante(db, comp, True, "admin", "pagou 10 a menos na segunda", valor_pago=320.0)
    (c2,) = _contas(db, sem_cpf_2, status=("conferir",))
    pm.decidir_comprovante(db, comp, True, "admin", "pagou 10 a menos na segunda", valor_pago=320.0, conta_id=c2.id)
    db.flush()
    assert c2.valor == 100.0 and c2.status == "pago" and _contas(db, sem_cpf_1, status=("pago",))[0].valor == 100.0
    assert _contas(db, outro_pix, status=("pago",))[0].valor == 120.0
    # a tela: o bloco com o total, a caixinha do bloco e as contas dentro; quem tem uma conta só segue em linha simples
    db.commit()
    with TestClient(app) as admin:
        admin.post("/login", data={"login": "admin", "senha": "admin123"})
        tela = admin.get("/negociacoes/pagamentos").text
        assert 'data-bloco="oktoplus"' in tela and "data-marcar-bloco" in tela and "Ver as 2 contas" in tela and "R$ 47,50" in tela
        assert tela.count('class="pm-bloco pm-varias"') == 1 and tela.count('class="pm-bloco "') == 1      # Oktoplus e a da Smiles
        assert "um PIX e um comprovante por bloco" in tela and 'id="pm-baixa"' in tela and "pm-presa" in tela


def _saldo(db, n):
    db.flush()
    db.refresh(n.conta)
    return n.conta.saldo


def test_milhas_usadas_a_mais_que_o_negociado(db):
    """31/12/2026: usar mais que o negociado gera conta proporcional (mesmo milheiro), marcada como milhas a mais,
    e a conta não fica negativa: o MVO lança a entrada das milhas a mais. O caso do dono: 37.000 por R$ 828,80."""
    n = _neg(db, "uso_curto", pontos=37_000, valor=828.80)
    lancar(db, n.conta, "emissao", 11_742)
    segundo = lancar(db, n.conta, "emissao", 25_780)                   # 522 a mais
    db.flush()
    normais = [p for p in _contas(db, n) if not p.excedente]
    (extra,) = [p for p in _contas(db, n) if p.excedente]
    assert [(p.pontos, p.valor) for p in normais] == [(11_742, 263.02), (25_258, 565.78)]
    assert (extra.pontos, extra.valor, extra.lancamento_id, extra.vencimento) == (522, 11.69, segundo.id, somar_dias_uteis(HOJE, 1))
    s = pm.situacao(db, n)
    assert (s.usados, s.a_mais, s.a_pagar, s.a_usar, s.futuro) == (37_000, 522, 840.49, 0, 0.0)
    # o saldo não fica negativo: entrou sozinha a compra das 522, pelo milheiro da negociação
    assert _saldo(db, n) == 0
    (uso,) = [u for u in s.usos if u.excedente]
    entrada = db.get(type(segundo), uso.compra_id)
    assert (entrada.tipo, entrada.pontos, entrada.valor, entrada.usuario) == ("compra", 522, 11.69, "MVO")
    lancar(db, n.conta, "bonus", 10)                                    # recalcular de novo não repete nada
    assert len(_contas(db, n)) == 3 and _saldo(db, n) == 10
    # um bloco só em Milhas a pagar, com as milhas a mais indicadas
    (bloco,) = pm.blocos(_contas(db, n))
    assert bloco.total == 840.49 and sum(p.pontos for p in bloco.contas if p.excedente) == 522
    # o uso a mais foi desfeito: a conta do excedente e a entrada automática saem
    cancelar_lancamento(db, segundo)
    db.flush()
    assert [p.excedente for p in _contas(db, n)] == [False] and db.get(type(segundo), entrada.id).status == "cancelado"
    assert _saldo(db, n) == 37_000 - 11_742 + 10
    # paga, e o uso encolhe: a conta paga fica como está
    terceiro = lancar(db, n.conta, "emissao", 25_300)                   # sobravam 25.268: 32 a mais
    db.flush()
    (extra,) = [p for p in _contas(db, n) if p.excedente]
    assert (extra.pontos, extra.valor) == (32, 0.72) and _saldo(db, n) == 0 and terceiro.id == extra.lancamento_id


def test_milhas_a_mais_casos_que_nao_geram_conta(db):
    # a conta já tinha pontos de outro caminho: usar além do negociado sem ficar negativa não é devido a ninguém
    n = _neg(db, "uso_curto", pontos=10_000, valor=200.0)
    lancar(db, n.conta, "bonus", 5_000)
    lancar(db, n.conta, "emissao", 12_000)
    db.flush()
    assert [(p.pontos, p.excedente) for p in _contas(db, n)] == [(10_000, False)] and pm.situacao(db, n).a_mais == 0
    lancar(db, n.conta, "emissao", 4_000)                               # agora passou do saldo em 1.000
    db.flush()
    assert [(p.pontos, p.valor) for p in _contas(db, n) if p.excedente] == [(1_000, 20.0)] and _saldo(db, n) == 0
    # uso antigo (antes de 01/12/2026) continua como era: não gera conta do excedente
    velho = _neg(db, "uso_curto", pontos=10_000, valor=200.0, cpf="11144477735")
    velho.concluida_em = velho.concluida_em - timedelta(days=90)
    lancar(db, velho.conta, "emissao", 10_500, data_efetivacao=date(2026, 11, 20))
    db.flush()
    assert [(p.pontos, p.excedente) for p in _contas(db, velho)] == [(10_000, False)] and _saldo(db, velho) == -500
    # quem já acertou o saldo à mão (o caso do dono): a conta nasce, a entrada automática não
    manual = _neg(db, "antecipado", pontos=10_000, valor=200.0, cpf="39053344705")
    assert pm.EXCEDENTE_DESDE <= HOJE
    saida = lancar(db, manual.conta, "emissao", 10_300, recalcular=False)
    lancar(db, manual.conta, "compra", 300, valor=7.0)                  # lançado pela pessoa, depois do uso
    db.flush()
    (antecipado, extra) = sorted(_contas(db, manual), key=lambda p: p.excedente)
    assert (antecipado.pontos, antecipado.valor, extra.pontos, extra.valor) == (10_000, 200.0, 300, 6.0)
    assert extra.lancamento_id == saida.id and _saldo(db, manual) == 0
    assert db.query(type(saida)).filter_by(conta_id=manual.conta_id, tipo="compra", usuario="MVO").count() == 0
    # o acerto de dezembro roda uma vez só
    assert pm.acertar_excedentes(db) == 0 and pm.acertar_excedentes(db) == 0
