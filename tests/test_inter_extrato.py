"""Banco Inter só com a permissão de extrato (23/12): o teste descobre a permissão, o MVO puxa as entradas para a
Conferência do ano e confere o Pix do comprovante pelo extrato."""
from datetime import date, datetime, timedelta

import httpx
import pytest

from app.models_mvo import Agencia, ConferenciaEmissao, Emissao, ExtratoImportado, LancamentoExtrato
from app.mvo import banco_pix as banco
from app.mvo import conferencia_ano as ca
from app.mvo.contas import ErroMVO
from tests.test_conferencia_ano import _trn, ofx
from tests.test_financeiro_banco import CRT, E2E, KEY, base  # noqa: F401 — `base` é a fixture da agência devedora


class InterSoExtrato:
    """Um Inter que só dá a autorização do extrato (ou nenhuma, com `nada`)."""

    def __init__(self, transacoes=None, nada=False, pix=False):
        self.transacoes, self.nada, self.pix, self.pedidos, self.limite = transacoes or [], nada, pix, [], None

    def __call__(self, pedido: httpx.Request) -> httpx.Response:
        self.pedidos.append((pedido.url.path, dict(pedido.url.params)))
        if pedido.url.path == "/oauth/v2/token":
            corpo = dict(x.split("=") for x in pedido.content.decode().split("&"))
            if self.nada:
                return httpx.Response(401, json={"error": "invalid_client", "error_description": "cliente cid-secreto segredo-123 recusado"})
            if corpo["scope"] == "extrato.read" or (self.pix and corpo["scope"] == "pix.read"):
                return httpx.Response(200, json={"access_token": "tok-" + corpo["scope"], "expires_in": 3600})
            return httpx.Response(400, json={"error": "invalid_scope"})
        if pedido.url.path == "/banking/v2/extrato/completo":
            assert pedido.headers["Authorization"] == "Bearer tok-extrato.read"
            p = pedido.url.params
            if self.limite is not None and p["dataInicio"] >= self.limite:
                return httpx.Response(429)
            assert (date.fromisoformat(p["dataFim"]) - date.fromisoformat(p["dataInicio"])).days <= 89 
            dentro = [t for t in self.transacoes if p["dataInicio"] <= t["dataTransacao"] <= p["dataFim"]
                      and (p.get("tipoOperacao") in (None, t["tipoOperacao"]))]
            return httpx.Response(200, json={"totalPaginas": 1, "ultimaPagina": True, "transacoes": dentro})
        if pedido.url.path == "/pix/v2/pix":
            return httpx.Response(200, json={"pix": []})
        return httpx.Response(404)


def _pix(dia, valor, nome, ident, e2e=None, documento="", operacao="C"):
    return {"idTransacao": ident, "dataInclusao": f"{dia} 10:31:00", "dataTransacao": str(dia), "tipoTransacao": "PIX",
            "tipoOperacao": operacao, "valor": valor, "titulo": "Pix recebido", "descricao": f"PIX RECEBIDO - {nome}",
            "detalhes": {"nomePagador": nome, "cpfCnpjPagador": documento, "endToEndId": e2e or "", "descricaoPix": "passagem"}}


@pytest.fixture()
def inter(db, monkeypatch):
    banco._tokens.clear()
    falso = InterSoExtrato()
    monkeypatch.setattr(banco, "TRANSPORTE_TESTE", httpx.MockTransport(falso))
    banco.gravar_config(db, "cid-secreto", "segredo-123", CRT, KEY, "", "")
    db.commit()
    return falso


def test_teste_descobre_que_a_integracao_so_tem_o_extrato(db, inter):
    hoje = date.today()
    inter.transacoes = [_pix(hoje, "10.00", "ANA", "T1")]
    texto = banco.testar(db)
    assert texto.startswith("Conectado ao Inter pelo extrato: 1 entrada desde ontem") and "não tem a permissão de Pix" in texto
    assert banco.ler_config(db)["escopos"] == "extrato.read" and banco.inter_tem_extrato(db)
    inter.pix = True                               # com as duas permissões
    banco._tokens.clear()
    assert banco.testar(db) == "Conectado ao Inter: 0 Pix recebidos desde ontem e o extrato liberado (1 entrada desde ontem)."
    assert banco.ler_config(db)["escopos"] == "pix.read,extrato.read"
    inter.nada = True                              # credencial recusada: mostra o que o Inter disse, sem as credenciais
    banco._tokens.clear()
    with pytest.raises(banco.ErroBanco, match="recusou a autorização") as erro:
        banco.testar(db)
    assert "resposta 401" in str(erro.value) and "invalid_client" in str(erro.value)
    assert "segredo-123" not in str(erro.value) and "cid-secreto" not in str(erro.value)
    assert banco.ler_config(db)["teste"].startswith("Falhou") and banco.ler_config(db)["escopos"] == "pix.read,extrato.read"


def test_comprovante_conferido_pelo_extrato(db, inter):
    hoje = date.today()
    banco.testar(db)
    inter.transacoes = [_pix(hoje, "500.00", "AGENCIA SOL", "T9", e2e=E2E.lower())]
    achado = banco.conferir(db, E2E, 500.0, hoje)
    assert achado.confirmado and achado.pagador == "AGENCIA SOL" and achado.valor == 500.0
    assert banco.conferir(db, E2E, 450.0, hoje).situacao == "divergente"
    assert banco.conferir(db, E2E[:-1] + "9", 500.0, hoje).situacao == "nao_encontrado"
    assert not any(caminho.startswith("/pix/") for caminho, _ in inter.pedidos)        # nunca pede o que não tem
    # todas as entradas (não só as marcadas PIX): Pix entre contas Inter pode vir com outro tipo
    assert all("tipoTransacao" not in p for caminho, p in inter.pedidos if caminho.endswith("/completo"))


def test_pix_na_chave_que_a_api_pix_nao_lista_e_achado_no_extrato(db, inter, monkeypatch):
    # 23/12/2026: Pix de outra conta Inter direto na chave; a API Pix respondeu 404 e a lista veio vazia, mas o
    # extrato tinha o Pix com o mesmo identificador. O dia sai do próprio identificador quando o comprovante não tem.
    inter.pix = True
    banco.testar(db)
    assert banco.ler_config(db)["escopos"] == "pix.read,extrato.read"
    hoje = date.today()
    e2e = "E00416968" + (datetime.now() + timedelta(hours=3)).strftime("%Y%m%d%H%M") + "VITHPGN9OE7"
    inter.transacoes = [_pix(hoje, "300.00", "CLIENTE INTER", "T5", e2e=e2e)]
    achado = banco.conferir(db, e2e, 300.0, None)
    assert achado.confirmado and achado.pagador == "CLIENTE INTER", achado.texto
    caminhos = [c for c, _ in inter.pedidos]
    assert f"/pix/v2/pix/{e2e}" in caminhos and "/banking/v2/extrato/completo" in caminhos
    assert banco._dia_do_e2e(e2e) == hoje
    # com o extrato liberado e o Pix em lugar nenhum: não encontrado, sem pedir permissão
    outro = banco.conferir(db, e2e[:-1] + "Z", 300.0, hoje)
    assert outro.situacao == "nao_encontrado" and "Consultar extrato" not in outro.texto
    # só com a permissão de Pix: não dá para olhar o extrato, e o aviso diz o que ligar
    monkeypatch.setattr(banco, "escopos_inter", lambda db: ["pix.read"])
    sem = banco.conferir(db, e2e, 300.0, None)
    assert sem.situacao == "nao_encontrado" and "Consultar extrato" in sem.texto


def test_id_em_outro_campo_e_entradas_de_mesmo_valor(db, inter):
    hoje = date.today()
    banco.testar(db)
    outra = _pix(hoje, "250.00", "JOAO INTER", "T7")
    outra["tipoTransacao"], outra["detalhes"] = "TRANSFERENCIA", {"nomePagador": "JOAO INTER", "idTransferencia": E2E}
    inter.transacoes = [outra]
    assert banco.conferir(db, E2E, 250.0, hoje).confirmado
    # sem o ID em lugar nenhum: diz quais entradas têm o mesmo valor, para a pessoa conferir
    inter.transacoes = [_pix(hoje, "250.00", "MARIA SEM ID", "T8"), _pix(hoje, "99.00", "OUTRA", "T9")]
    nao = banco.conferir(db, E2E, 250.0, hoje)
    assert nao.situacao == "nao_encontrado" and "MARIA SEM ID" in nao.texto and "OUTRA" not in nao.texto, nao.texto
    assert "mesmo valor" in nao.texto
    inter.transacoes = []
    assert "Olhei 0 entradas" in banco.conferir(db, E2E, 250.0, hoje).texto


def test_puxar_o_extrato_para_a_conferencia(db, inter):
    sol = Agencia(nome="Agência Sol", razao_social="SOL VIAGENS E TURISMO LTDA", documento="12345678000190", tipo_negocio="B2B")
    db.add(sol)
    db.flush()
    e1 = Emissao(data_emissao=datetime(2026, 3, 10, 10), preco_venda=1000, agencia_id=sol.id, localizador="AAA111",
                 origem="FOR", destino="GRU", status="ativa")
    e2 = Emissao(data_emissao=datetime(2026, 8, 3, 10), preco_venda=640, cliente_nome="Pedro Alves", localizador="BBB222",
                 origem="FOR", destino="GRU", status="ativa")
    db.add_all([e1, e2])
    db.commit()
    banco.testar(db)
    inter.transacoes = [_pix(date(2026, 3, 11), "1000.00", "FULANO PAGADOR", "I1", documento="12.345.678/0001-90"),
                        _pix(date(2026, 8, 4), "640.00", "PEDRO ALVES", "I2"),
                        _pix(date(2026, 8, 5), "99.00", "LOJA", "I3", operacao="D"),
                        _pix(date(2026, 9, 1), "3500.00", "REPASSE", "I4")]
    r = ca.importar_do_inter(db, date(2026, 1, 1), date(2026, 11, 30), "Admin")
    db.commit()
    assert r["novas"] == 3 and r["repetidas"] == 0 and not r["aviso"]
    consultas = [p for caminho, p in inter.pedidos if caminho.endswith("/completo")][1:]     # a primeira foi a do teste
    assert len(consultas) == 4 and consultas[0]["dataInicio"] == "2026-01-01" and consultas[-1]["dataFim"] == "2026-11-30"
    reg = db.query(ExtratoImportado).one()
    assert reg.conta == "Banco Inter · pela integração" and reg.entradas == 3 and reg.inicio == date(2026, 1, 1)
    lanc = db.query(LancamentoExtrato).filter_by(fitid="I1").one()
    assert lanc.nome == "FULANO PAGADOR" and "doc 12345678000190" in lanc.memo and lanc.tipo == "PIX"
    sit = {c.emissao_id: c.situacao for c in db.query(ConferenciaEmissao)}
    assert sit == {e1.id: "encontrada", e2.id: "encontrada"}                   # e1 pelo CNPJ, e2 pelo nome
    again = ca.importar_do_inter(db, date(2026, 1, 1), date(2026, 11, 30), "Admin")          # repetir não duplica
    assert again["novas"] == 0 and db.query(LancamentoExtrato).count() == 3
    # o OFX do mesmo banco, depois: a entrada que a integração já trouxe não conta de novo; a que ela não trouxe, sim
    arq = ca.importar(db, ofx([_trn(date(2026, 8, 4), "640.00", "PIX RECEBIDO", "OFX1", "PEDRO ALVES"),
                               _trn(date(2026, 10, 2), "55.00", "PIX RECEBIDO", "OFX2", "OUTRO")], banco="077"), "inter.ofx", "Admin")
    assert arq.entradas == 1 and arq.repetidas == 1
    # e o contrário: uma entrada nova no Inter que o OFX já tinha não entra pela integração
    inter.transacoes.append(_pix(date(2026, 10, 2), "55.00", "OUTRO", "I5"))
    depois = ca.importar_do_inter(db, date(2026, 9, 1), date(2026, 11, 30), "Admin")
    assert depois["novas"] == 0 and depois["repetidas"] == 1
    with pytest.raises(ErroMVO, match="invertido"):
        ca.importar_do_inter(db, date(2026, 5, 1), date(2026, 4, 1), "Admin")


def test_limite_do_inter_guarda_o_que_ja_veio_e_agendador(db, inter):
    banco.testar(db)
    inter.transacoes = [_pix(date(2026, 2, 1), "10.00", "A", "L1"), _pix(date(2026, 9, 1), "20.00", "B", "L2")]
    inter.limite = "2026-06-01"
    r = ca.importar_do_inter(db, date(2026, 1, 1), date(2026, 11, 30), "Admin")
    assert r["novas"] == 1 and "Parei em" in r["aviso"] and "10 consultas" in r["aviso"]
    inter.limite = "2026-01-01"
    with pytest.raises(ErroMVO, match="10 consultas"):
        ca.importar_do_inter(db, date(2026, 1, 1), date(2026, 3, 1), "Admin")
    inter.limite = None
    hoje = date.today()
    inter.transacoes.append(_pix(hoje - timedelta(days=2), "30.00", "C", "L3"))
    assert ca.puxar_inter_do_dia(db) == 1 and ca.puxar_inter_do_dia(db) == 0


def test_pela_tela_da_conferencia(db, inter):
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as site:
        assert site.post("/login", data={"login": "admin", "senha": "admin123"}).status_code == 200
        assert "Puxar do Banco Inter" not in site.get("/financeiro/conferencia").text      # ainda não testado
        banco.testar(db)
        db.commit()
        tela = site.get("/financeiro/conferencia").text
        assert "Puxar do Banco Inter" in tela and 'name="de"' in tela
        inter.transacoes = [_pix(date(2026, 4, 2), "77.00", "ANA LIMA", "P1")]
        r = site.post("/financeiro/conferencia/inter", data={"de": "2026-01-01", "ate": "2026-06-30"}, follow_redirects=False)
        assert r.status_code == 303
        tela = site.get("/financeiro/conferencia").text
        assert "1 entrada nova" in tela and "puxado do Inter, sem arquivo" in tela
        assert "extrato e saldo" in site.get("/cobrancas/recebimento").text
        r = site.post("/financeiro/conferencia/inter", data={"de": "", "ate": ""}, follow_redirects=False)
        assert r.status_code == 303 and "primeiro e o último dia" in site.get("/financeiro/conferencia").text


def _saida(dia, valor, nome, ident, e2e=""):
    t = _pix(dia, valor, nome, ident, e2e=e2e, operacao="D")
    t["titulo"], t["detalhes"] = "Pix enviado", {"nomeRecebedor": nome, "endToEndId": e2e}
    return t


def test_aviso_de_pix_feito_ha_pouco(db, inter):
    from datetime import timezone

    hoje = date.today()
    banco.testar(db)
    recente = f"E00416968{datetime.now(timezone.utc):%Y%m%d%H%M}ABCDEFGHIJK"
    inter.transacoes = [_pix(hoje, "500.00", "OUTRA PESSOA", "N1", e2e="E9999999920261223100012345678901")]
    r = banco.conferir(db, recente, 500.0, hoje)
    assert r.situacao == "nao_encontrado" and "há menos de uma hora" in r.texto and "a cada 15 minutos" in r.texto
    antigo = banco.conferir(db, "E0041696820261201100012345678901", 500.0, date(2026, 12, 1))
    assert antigo.situacao == "nao_encontrado" and "há menos de uma hora" not in antigo.texto


def test_reconferir_sozinho_o_que_o_inter_ainda_nao_mostrava(db, inter, base):  # noqa: F811
    from app.mvo import financeiro as fin
    from tests.test_financeiro_banco import _lido

    hoje = date.today()
    banco.testar(db)
    rec = fin.anexar(db, "Ana", base, b"print-inter", "image/png", _lido(data=hoje.strftime("%d/%m/%Y")))
    db.commit()
    assert rec.banco_situacao == "nao_encontrado"
    assert fin.reconferir_recentes(db) == 0
    inter.transacoes = [_pix(hoje, "500.00", "AGENCIA SOL", "R1", e2e=E2E)]      # agora o extrato mostra
    assert fin.reconferir_recentes(db) == 1
    db.refresh(rec)
    assert rec.banco_situacao == "confirmado"


def test_tela_do_extrato_do_inter(db, inter):
    from fastapi.testclient import TestClient

    from app.main import app

    hoje = date.today()
    ontem = hoje - timedelta(days=1)
    with TestClient(app) as site:
        assert site.post("/login", data={"login": "admin", "senha": "admin123"}).status_code == 200
        assert "Salvar e testar" in site.get("/cobrancas/extrato-inter").text        # sem o extrato testado: explica
        banco.testar(db)
        db.commit()
        banco._extratos.clear()
        inter.transacoes = [_pix(hoje, "500.00", "AGENCIA SOL", "V1", e2e=E2E), _saida(hoje, "80.00", "FORNECEDOR XYZ", "V2"),
                            _pix(ontem, "120.50", "MARIA LIMA", "V3")]
        tela = site.get("/cobrancas/extrato-inter").text
        assert "AGENCIA SOL" in tela and "FORNECEDOR XYZ" in tela and "MARIA LIMA" not in tela
        assert "+ R$ 500,00" in tela and "− R$ 80,00" in tela and E2E in tela and "entrou R$ 120,50" in tela
        so_saidas = site.get(f"/cobrancas/extrato-inter?dia={hoje.isoformat()}&ver=saidas").text
        assert "FORNECEDOR XYZ" in so_saidas and "AGENCIA SOL" not in so_saidas
        assert "MARIA LIMA" in site.get(f"/cobrancas/extrato-inter?dia={ontem.isoformat()}").text
        planilha = site.get(f"/cobrancas/extrato-inter?dia={hoje.isoformat()}&formato=csv")
        assert planilha.headers["content-type"].startswith("text/csv") and "AGENCIA SOL;" in planilha.text and "-80,00" in planilha.text
        consultas = len([1 for c, _ in inter.pedidos if c.endswith("/completo")])
        site.get("/cobrancas/extrato-inter")                                           # guardado por 1 minuto
        assert len([1 for c, _ in inter.pedidos if c.endswith("/completo")]) == consultas
        site.get("/cobrancas/extrato-inter?atualizar=1")
        assert len([1 for c, _ in inter.pedidos if c.endswith("/completo")]) == consultas + 1
        assert "Extrato do Inter" in site.get("/cobrancas").text


def test_identificador_com_letra_de_mesmo_desenho_trocada(db, inter, base):  # noqa: F811
    # 23/12/2026: o Inter tinha o Pix (…vlTHPGN9OE7, com ele minúsculo) e a IA leu no print …vITHPGN9OE7 (i maiúsculo)
    from app.mvo import financeiro as fin
    from tests.test_financeiro_banco import _lido

    hoje = date.today()
    banco.testar(db)
    do_banco = "E00416968" + hoje.strftime("%Y%m%d") + "1648vlTHPGN90E7"
    lido = "E00416968" + hoje.strftime("%Y%m%d") + "1648vITHPGN9OE7"          # I no lugar de l, O no lugar de 0
    assert len(do_banco) == 32 and banco.ids_iguais(lido, do_banco) and not banco.ids_iguais(lido, do_banco[:-1] + "8")
    inter.transacoes = [_pix(hoje, "500.00", "AGENCIA SOL", "L1", e2e=do_banco)]
    achado = banco.conferir(db, lido, 500.0, hoje)
    assert achado.confirmado and achado.id_banco == do_banco and "letra de desenho igual" in achado.texto
    assert banco.conferir(db, do_banco, 500.0, hoje).id_banco is None            # lido certo: nada a corrigir
    rec = fin.anexar(db, "Ana", base, b"print-l-por-i", "image/png",
                     _lido(data=hoje.strftime("%d/%m/%Y"), id_transacao=lido))
    db.commit()
    assert rec.banco_situacao == "confirmado" and rec.id_transacao == do_banco    # fica o identificador do banco
    # o mesmo Pix lido de novo, de outro print, com a letra trocada: não vale como pagamento novo
    assert fin._transacao_usada(db, lido, None) == (rec.status == "ativo")
    assert not fin._transacao_usada(db, lido[:-1] + "8", None)
    # o valor que a IA devolve como texto do comprovante
    assert fin.arrumar_leitura({"valor": "R$ 1,00"})["valor"] == 1.0
    assert fin.arrumar_leitura({"valor": "1.250,00"})["valor"] == 1250.0 and fin.arrumar_leitura({"valor": 12.5})["valor"] == 12.5


def test_pix_de_um_real_e_o_valor_que_vem_do_banco(db, inter, base):  # noqa: F811
    # 23/12/2026: um Pix de teste de R$ 1,00 saía como "Não deu para ler o valor" (o número 1 era tratado como True)
    import json

    from app.mvo import financeiro as fin
    from tests.test_financeiro_banco import _lido

    assert fin.arrumar_leitura({"valor": 1})["valor"] == 1.0 and fin.arrumar_leitura({"valor": 1.0})["valor"] == 1.0
    assert fin.arrumar_leitura({"valor": True})["valor"] is None and fin.arrumar_leitura({"valor": 0})["valor"] is None
    assert fin.arrumar_leitura({"valor": "abc"})["valor"] is None and fin.arrumar_leitura({})["valor"] is None
    assert fin.arrumar_leitura({"valor": -5})["valor"] is None and fin.arrumar_leitura({"valor": 1340.0})["valor"] == 1340.0
    hoje = date.today()
    banco.testar(db)
    # um comprovante guardado antes do conserto: sem o valor, e o banco ainda sem o Pix
    sem_valor = {**_lido(data=hoje.strftime("%d/%m/%Y")), "valor": None}
    rec = fin.anexar(db, "Ana", base, b"print-de-um-real", "image/png", sem_valor)
    db.commit()
    assert rec.status == "conferir" and rec.valor == 0 and fin.SEM_VALOR in rec.pendencias
    inter.transacoes = [_pix(hoje, "1.00", "AGENCIA SOL", "U1", e2e=E2E)]
    assert fin.conferir_no_banco(db, rec).confirmado          # agora o banco mostra: o valor é o que entrou na conta
    db.commit()
    assert rec.valor == 1.0 and json.loads(rec.lido)["valor_do_banco"] is True
    assert fin.SEM_VALOR not in rec.pendencias and "(R$ 1,00) é menor que o que está em aberto (R$ 500,00)" in rec.pendencias
    assert rec.status == "conferir"                           # conferir de novo não dá baixa sozinho: uma pessoa confirma
    # o mesmo na hora de anexar: a IA não leu o valor, o banco tem o Pix e o valor fecha → baixa automática
    fin.descartar(db, rec, "Ana")
    db.commit()
    inter.transacoes = [_pix(hoje, "500.00", "AGENCIA SOL", "U2", e2e=E2E)]
    novo = fin.anexar(db, "Ana", base, b"outro-print-sem-valor", "image/png", sem_valor)
    db.commit()
    assert novo.status == "ativo" and novo.valor == 500.0 and novo.origem == "auto" and not novo.pendencias


def test_pagina_do_recebimento_diz_que_o_valor_veio_do_banco(db, inter, base):  # noqa: F811
    from fastapi.testclient import TestClient

    from app.main import app
    from app.mvo import financeiro as fin
    from tests.test_financeiro_banco import _lido

    hoje = date.today()
    banco.testar(db)
    inter.transacoes = [_pix(hoje, "1.00", "AGENCIA SOL", "U3", e2e=E2E)]
    rec = fin.anexar(db, "Ana", base, b"print-um-real-tela", "image/png",
                     {**_lido(data=hoje.strftime("%d/%m/%Y")), "valor": None})
    db.commit()
    assert rec.valor == 1.0 and rec.status == "conferir"
    with TestClient(app) as site:
        assert site.post("/login", data={"login": "admin", "senha": "admin123"}).status_code == 200
        tela = site.get(f"/financeiro/recebimentos/{rec.id}").text
        assert "o valor que entrou no banco" in tela and 'value="1,00"' in tela and "Não deu para ler o valor" not in tela


def test_o_caso_de_23_12_inteiro(db, inter, base):  # noqa: F811
    """O teste de R$ 1,00 do dono: Pix de outra conta Inter direto na chave. A API Pix não lista (404 e lista vazia),
    o extrato tem; a IA leu "vI" onde o banco tem "vl" e não leu o valor. Conferindo de novo, tudo se acerta."""
    import json

    from app.mvo import financeiro as fin
    from tests.test_financeiro_banco import _lido

    inter.pix = True
    banco.testar(db)
    assert banco.ler_config(db)["escopos"] == "pix.read,extrato.read"
    hoje = date.today()
    hora_utc = (datetime.now() + timedelta(hours=3)).strftime("%Y%m%d%H%M")
    do_banco, lido_ia = f"E00416968{hora_utc}vlTHPGN9OE7", f"E00416968{hora_utc}vITHPGN9OE7"
    inter.transacoes = [_pix(hoje, "1.00", "EDUARDO SOARES ALBUQUERQUE", "X1", e2e=do_banco)]
    # como o comprovante ficou guardado antes dos consertos: valor não lido, identificador com a letra trocada
    leitura = {**_lido(data=hoje.strftime("%d/%m/%Y"), id_transacao=lido_ia, pagador="EDUARDO SOARES ALBUQUERQUE"),
               "valor": None}
    rec = fin.Recebimento(devedor=base, devedor_nome="Agência Sol", valor=0.0, data=hoje, conta="Principal", forma="PIX",
                          arquivo=b"print", mime="image/png", impressao="f" * 64, id_transacao=lido_ia,
                          lido=json.dumps(leitura), criado_por="Administrador", status="conferir",
                          banco_situacao="nao_encontrado", banco_texto="O Banco Inter NÃO encontrou este Pix (antigo).",
                          pendencias="O Banco Inter NÃO encontrou este Pix (antigo).\n" + fin.SEM_VALOR)
    db.add(rec)
    db.commit()
    assert fin.reconferir_recentes(db) == 1                    # o que o MVO faz sozinho a cada 15 minutos
    db.commit()
    db.refresh(rec)
    assert rec.banco_situacao == "confirmado" and rec.id_transacao == do_banco and rec.valor == 1.0
    assert "NÃO encontrou" not in rec.pendencias and fin.SEM_VALOR not in rec.pendencias
    assert "(R$ 1,00) é menor que o que está em aberto" in rec.pendencias and "letra de desenho igual" in rec.banco_texto
    caminhos = [c for c, _ in inter.pedidos]
    assert f"/pix/v2/pix/{lido_ia.upper()}" in caminhos and "/banking/v2/extrato/completo" in caminhos
    assert fin.reconferir_recentes(db) == 0                    # resolvido: o MVO não pergunta mais ao banco por ele
    # e a pessoa confirma a baixa (parcial) com o valor que já vem preenchido
    fin.confirmar(db, rec, "Administrador", rec.valor, rec.data)
    db.commit()
    assert rec.status == "ativo" and rec.valor == 1.0
    # o comprovante que o banco já tinha confirmado antes deste conserto, ainda sem valor: o MVO completa sozinho
    outro_banco = f"E00416968{hora_utc}ABCDEFGH123"
    inter.transacoes.append(_pix(hoje, "37.50", "OUTRO PAGADOR", "X2", e2e=outro_banco))
    velho = fin.Recebimento(devedor=base, devedor_nome="Agência Sol", valor=0.0, data=hoje, conta="Principal", forma="PIX",
                            arquivo=b"print2", mime="image/png", impressao="e" * 64, id_transacao=outro_banco,
                            lido=json.dumps({**leitura, "id_transacao": outro_banco}), criado_por="Administrador",
                            status="conferir", banco_situacao="confirmado", banco_texto="Confirmado no Banco Inter.",
                            pendencias=fin.SEM_VALOR)
    db.add(velho)
    db.commit()
    assert fin.reconferir_recentes(db) == 1
    db.refresh(velho)
    assert velho.valor == 37.5 and fin.SEM_VALOR not in velho.pendencias and fin.reconferir_recentes(db) == 0
