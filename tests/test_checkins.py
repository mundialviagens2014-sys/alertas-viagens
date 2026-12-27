"""Controle de check-ins (27/12/2026): os voos das emissões que vão partir, agência (só verificar) x cliente final
(fazer e mandar o cartão), prazos por companhia, cartão de embarque e quem vê o quê."""
from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.servicos import gerar_hash_senha
from app.main import app
from app.models import Cliente, Usuario
from app.models_mvo import Agencia, Checkin, Emissao, EmissaoPassageiro
from app.mvo import checkins as ck
from app.mvo.contas import ErroMVO

AGORA = datetime(2026, 12, 27, 18, 0)


def _emissao(db, loc, ida, hora="06:40", volta=None, hora_volta=None, agencia=None, cia="GOL", **mais):
    e = Emissao(forma="pagante", localizador=loc, companhia=cia, origem="FOR", destino="GRU", data_ida=ida, hora_ida=hora,
                data_volta=volta, hora_volta=hora_volta, agencia_id=agencia.id if agencia else None, cliente_nome="Ana Lima",
                status="ativa", qtd_passageiros=1, **mais)
    e.passageiros.append(EmissaoPassageiro(nome="ANA LIMA"))
    db.add(e)
    db.commit()
    return e


@pytest.fixture()
def agencia(db):
    a = Agencia(nome="Exemplo Turismo", tipo_negocio="B2B")
    db.add(a)
    db.commit()
    return a


def test_fases_prazos_e_tipo(db, agencia):
    amanha = _emissao(db, "ABC123", date(2026, 12, 28), "06:40", volta=date(2027, 1, 5), hora_volta="19:00")   # abriu há 11h20
    breve = _emissao(db, "BRE222", date(2026, 12, 30), "10:00", agencia=agencia)                               # abre em 16 h
    longe = _emissao(db, "LON333", date(2027, 1, 2), None, cia="TAP Air Portugal")                             # sem hora
    _emissao(db, "FORA44", date(2027, 2, 1))
    cancelada = _emissao(db, "CAN555", date(2026, 12, 28))
    cancelada.status = "cancelada"
    db.commit()
    todas = ck.linhas(db, agora=AGORA)
    assert [(l.emissao.localizador, l.sentido, l.fase) for l in todas] == [
        ("ABC123", "ida", "agora"), ("BRE222", "ida", "breve"), ("LON333", "ida", "depois")]
    a, b, c = todas
    assert a.final and not b.final and a.etiqueta == ("fazer agora", "falha") and b.etiqueta == ("abre em 16 h", "revisar")
    assert c.etiqueta == ("abre em 3 dias", "off") and not c.tem_hora and c.partida == datetime(2027, 1, 2)
    assert a.trecho == "FOR → GRU" and a.site == "https://www.voegol.com.br" and c.site == "https://www.flytap.com"
    assert ck.resumo(todas) == {"agora": 1, "enviar": 0, "breve": 1, "proximos": 3, "feitos": 0} and ck.pendentes(db) in (0, 1)
    volta = ck.linha(db, amanha, "volta", AGORA)
    assert volta.trecho == "GRU → FOR" and volta.partida == datetime(2027, 1, 5, 19, 0)
    # prazos: regra geral e por companhia (o nome escrito de outro jeito cai na mesma regra)
    assert ck.prazos(db) == {"geral": 48, "companhias": {}}
    ck.gravar_prazos(db, 24, [("GOL Linhas Aéreas", 72, ""), ("TAP", None, "https://exemplo.com/checkin"), ("Sem nada", None, "")])
    assert ck.prazos(db) == {"geral": 24, "companhias": {"gol": {"nome": "GOL Linhas Aéreas", "horas": 72, "site": ""},
                                                           "tap": {"nome": "TAP", "horas": None, "site": "https://exemplo.com/checkin"}}}
    por_loc = {l.emissao.localizador: l for l in ck.linhas(db, agora=AGORA)}
    assert por_loc["BRE222"].fase == "agora" and por_loc["LON333"].site == "https://exemplo.com/checkin"   # GOL: 72 h
    assert por_loc["LON333"].abre == datetime(2027, 1, 1)                                                   # TAP: geral, 24 h
    for ruim, trecho in (((0, []), "Regra geral"), ((48, [("GOL", 900, "")]), "1 a 720"), ((48, [("GOL", 48, "http://x.com")]), "https://")):
        with pytest.raises(ErroMVO, match=trecho):
            ck.gravar_prazos(db, *ruim)
    # cliente final x agência: pela venda, ou marcado à mão
    assert ck.cliente_final(amanha) and not ck.cliente_final(breve)
    ck.definir_tipo(db, breve, True)
    ck.definir_tipo(db, amanha, False)
    assert ck.cliente_final(breve) and not ck.cliente_final(amanha)
    ck.definir_tipo(db, amanha, None)
    assert ck.cliente_final(amanha)


def test_agencia_verifica_e_cliente_final_vai_ate_o_cartao(db, agencia):
    cliente = Cliente(nome="ana lima", telefone="5585999990000")
    db.add(cliente)
    db.commit()
    final = _emissao(db, "FIN111", date(2026, 12, 28), cliente_id=cliente.id)
    de_agencia = _emissao(db, "AGE222", date(2026, 12, 28), "09:00", agencia=agencia)
    fechado = _emissao(db, "FEC333", date(2026, 12, 31))
    with pytest.raises(ErroMVO, match="ainda não abriu"):
        ck.marcar(db, fechado, "ida", "feito", "Emissor A", agora=AGORA)
    with pytest.raises(ErroMVO, match="não tem a data"):
        ck.marcar(db, final, "volta", "feito", "Emissor A", agora=AGORA)
    with pytest.raises(ErroMVO, match="é de agência"):
        ck.marcar(db, de_agencia, "ida", "enviado", "Emissor A", agora=AGORA)
    # agência: verificado e pronto
    l = ck.marcar(db, de_agencia, "ida", "verificado", "Emissor A", agora=AGORA)
    assert l.concluido and l.fase == "concluido" and l.etiqueta == ("verificado", "ok")
    db.commit()
    # cliente final: feito (com o cartão) → falta mandar → enviado
    with pytest.raises(ErroMVO, match="PDF ou imagem"):
        ck.marcar(db, final, "ida", "feito", "Emissor A", arquivo=(b"x", "text/html", "a.html"), agora=AGORA)
    with pytest.raises(ErroMVO, match="5 MB"):
        ck.marcar(db, final, "ida", "feito", "Emissor A", arquivo=(b"x" * (5 * 1024 * 1024 + 1), "application/pdf", "a.pdf"), agora=AGORA)
    db.rollback()
    l = ck.marcar(db, final, "ida", "feito", "Emissor A", arquivo=(b"%PDF-1.4 cartao", "application/pdf", "cartao.pdf"), agora=AGORA)
    assert l.fase == "enviar" and not l.concluido and l.pede_acao and l.etiqueta == ("mandar o cartão", "revisar") and l.registro.tem_cartao
    assert l.telefone == "5585999990000" and l.link_zap.startswith("https://wa.me/5585999990000?text=Ol%C3%A1%2C%20Ana%21")
    assert "voo FOR → GRU de 28/12 às 06:40 (GOL) está feito. Localizador: FIN111." in l.mensagem
    assert ck.resumo(ck.linhas(db, agora=AGORA))["enviar"] == 1
    l = ck.marcar(db, final, "ida", "enviado", "Gestor B", agora=AGORA + timedelta(minutes=5))
    assert l.concluido and l.etiqueta == ("cartão enviado", "ok") and (l.registro.feito_por, l.registro.enviado_por) == ("Emissor A", "Gestor B")
    assert ck.resumo(ck.linhas(db, agora=AGORA + timedelta(minutes=5)))["feitos"] == 2
    # virou cliente final depois de verificado: volta a pedir o cartão
    ck.definir_tipo(db, de_agencia, True)
    assert ck.linha(db, de_agencia, "ida", AGORA).fase == "agora"
    # desfazer, não precisa, voo que saiu sem ninguém fazer
    assert ck.marcar(db, final, "ida", "reabrir", "Gestor B", agora=AGORA).fase == "agora" and db.query(Checkin).filter_by(emissao_id=final.id).count() == 0
    l = ck.marcar(db, fechado, "ida", "dispensar", "Gestor B", "o cliente faz", agora=AGORA)
    assert l.concluido and l.etiqueta == ("não precisa", "ok") and l.registro.observacao == "o cliente faz"
    assert ck.linha(db, final, "ida", datetime(2026, 12, 28, 7, 0)).etiqueta == ("voo já saiu", "off")
    final.status = "cancelada"
    with pytest.raises(ErroMVO, match="cancelada"):
        ck.marcar(db, final, "ida", "feito", "Emissor A", agora=AGORA)


def test_telas(db, agencia):
    hoje = ck.agora_local()
    daqui_a_pouco = hoje + timedelta(hours=5)
    for login, papel in (("emissor", "emissor"), ("atendente", "atendente")):
        db.add(Usuario(nome=login.title(), login=login, senha_hash=gerar_hash_senha("senha123"), papel=papel))
    db.commit()
    emissor = db.query(Usuario).filter_by(login="emissor").one()
    final = _emissao(db, "FIN111", daqui_a_pouco.date(), daqui_a_pouco.strftime("%H:%M"))
    de_agencia = _emissao(db, "AGE222", daqui_a_pouco.date(), daqui_a_pouco.strftime("%H:%M"), agencia=agencia, emissor_id=emissor.id)
    _emissao(db, "LON333", (hoje + timedelta(days=20)).date())
    with TestClient(app) as site, TestClient(app) as do_emissor, TestClient(app) as do_atendente:
        assert site.post("/login", data={"login": "admin", "senha": "admin123"}).status_code == 200
        assert do_emissor.post("/login", data={"login": "emissor", "senha": "senha123"}).status_code == 200
        assert do_atendente.post("/login", data={"login": "atendente", "senha": "senha123"}).status_code == 200
        tela = site.get("/checkins").text
        assert "FIN111" in tela and "AGE222" in tela and "LON333" not in tela and "fazer agora" in tela and "verificar agora" in tela
        assert "Check-in feito" in tela and "Verificado: está tudo ok" in tela and "Quando o check-in abre" in tela and ">Check-ins<" in tela
        assert "LON333" in site.get("/checkins?ver=todos").text
        so_final = site.get("/checkins?tipo=final").text
        assert "FIN111" in so_final and "AGE222" not in so_final
        # o emissor só vê as emissões dele e não mexe nos prazos; o atendente não entra
        dele = do_emissor.get("/checkins").text
        assert "AGE222" in dele and "FIN111" not in dele and "Quando o check-in abre" not in dele
        assert do_emissor.post(f"/checkins/{final.id}/ida", data={"acao": "feito"}).status_code == 404
        assert do_emissor.post("/checkins/prazos", data={"geral": "10"}, follow_redirects=False).status_code in (303, 403)
        assert ck.prazos(db)["geral"] == 48
        assert do_atendente.get("/checkins", follow_redirects=False).status_code in (303, 403)
        # agência: verificar
        assert "Verificado: reserva ok" in do_emissor.post(f"/checkins/{de_agencia.id}/ida", data={"acao": "verificado", "volta": "/checkins"}).text
        assert "AGE222" in site.get("/checkins?ver=feitos").text and "AGE222" not in site.get("/checkins").text
        # cliente final: feito com o cartão, baixar o cartão, mandar
        r = site.post(f"/checkins/{final.id}/ida", data={"acao": "feito", "volta": "/checkins"},
                      files={"cartao": ("cartao.pdf", b"%PDF-1.4 cartao", "application/pdf")})
        assert "Falta mandar o cartão" in r.text and "mandar o cartão" in r.text and "wa.me/" in r.text and "Cartão enviado ao cliente" in r.text
        baixado = site.get(f"/checkins/{final.id}/ida/cartao")
        assert baixado.content == b"%PDF-1.4 cartao" and baixado.headers["content-type"] == "application/pdf"
        assert do_emissor.get(f"/checkins/{final.id}/ida/cartao").status_code == 404
        assert site.get(f"/checkins/{de_agencia.id}/ida/cartao").status_code == 404
        assert "marcado como enviado" in site.post(f"/checkins/{final.id}/ida", data={"acao": "enviado"}).text
        db.expire_all()
        assert db.query(Checkin).filter_by(emissao_id=final.id).one().status == "enviado"
        # trocar o tipo e os prazos pela tela
        assert "cliente final" in site.post(f"/checkins/{de_agencia.id}/tipo", data={"tipo": "final"}).text
        db.expire_all()
        assert db.get(Emissao, de_agencia.id).checkin_cliente_final is True
        r = site.post("/checkins/prazos", data={"geral": "36", "companhia": ["GOL", ""], "horas_0": "72", "site_0": "", "horas_1": "", "site_1": ""})
        assert "Prazos salvos" in r.text and ck.prazos(db)["geral"] == 36 and ck.prazos(db)["companhias"]["gol"]["horas"] == 72
        assert "de 1 a 720" in site.post("/checkins/prazos", data={"geral": ""}).text


def _resposta(c, partida, origem="FOR", destino="GRU", aberto=None, pax=("ANA LIMA",)):
    dados = {"trechos": [{"tipo": "ida", "voos": [{"numero": "G31234", "origem": origem, "destino": destino, "partida": partida}]}],
             "passageiros": [{"nome": n} for n in pax]}
    if aberto is not None:
        dados["checkin_aberto"] = aberto
    return {"status": "pronta", "dados": dados}


def test_robo_confere_a_reserva_quando_o_checkin_abre(db, agencia):
    """Parte 2: o voo com check-in aberto entra na fila do robô de reservas e a resposta é comparada com a emissão."""
    from app.models_mvo import ConsultaReserva
    from app.mvo import bilhetes

    ok_agencia = _emissao(db, "AGE111", date(2026, 12, 28), "09:00", agencia=agencia)
    mudou = _emissao(db, "MUD222", date(2026, 12, 28), "10:00", cia="LATAM")
    sumiu = _emissao(db, "SUM333", date(2026, 12, 28), "11:00", cia="Azul")
    barrado = _emissao(db, "BAR444", date(2026, 12, 28), "12:00")
    final = _emissao(db, "FIN555", date(2026, 12, 28), "13:00")
    _emissao(db, "TAP666", date(2026, 12, 28), "14:00", cia="TAP Air Portugal")       # o robô não consulta
    _emissao(db, "FEC777", date(2026, 12, 31), "09:00")                               # ainda fechado
    assert ck.pedir_verificacoes(db, AGORA) == 0 and db.query(ConsultaReserva).count() == 0   # sem robô configurado
    bilhetes.gerar_token(db)
    assert ck.pedir_verificacoes(db, AGORA) == 5
    db.commit()
    consultas = {c.localizador: c for c in db.query(ConsultaReserva)}
    assert set(consultas) == {"AGE111", "MUD222", "SUM333", "BAR444", "FIN555"}
    assert (consultas["MUD222"].companhia, consultas["MUD222"].sobrenome, consultas["MUD222"].emissao_id) == ("LA", "LIMA", mudou.id)
    assert ck.linha(db, final, "ida", AGORA).robo == ("Robô consultando a reserva", "off", "")
    assert ck.pedir_verificacoes(db, AGORA) == 0 and ck.conferir_resultados(db, AGORA) == 0   # não pede duas vezes
    # as respostas do robô
    bilhetes.registrar_resultado(db, consultas["AGE111"], _resposta(consultas["AGE111"], "2026-12-28T09:00", aberto=True))
    bilhetes.registrar_resultado(db, consultas["MUD222"], _resposta(consultas["MUD222"], "2026-12-28T12:35"))
    bilhetes.registrar_resultado(db, consultas["SUM333"], {"status": "nao_encontrada", "mensagem": "não achou"})
    bilhetes.registrar_resultado(db, consultas["BAR444"], {"status": "ajuda", "mensagem": "captcha"})
    bilhetes.registrar_resultado(db, consultas["FIN555"], _resposta(consultas["FIN555"], "2026-12-28T13:00", aberto=True))
    assert ck.conferir_resultados(db, AGORA) == 5
    db.commit()
    l = ck.linha(db, ok_agencia, "ida", AGORA)       # agência + reserva ok + check-in aberto no site: verificado sozinho
    assert l.concluido and l.registro.feito_por == "Robô do MVO" and l.robo[0] == "Robô: reserva ok" and "check-in aberto no site" in l.robo[2]
    l = ck.linha(db, mudou, "ida", AGORA)
    assert l.fase == "agora" and l.robo[:2] == ("Robô: o voo mudou", "falha") and "sai às 12:35; na emissão está 10:00" in l.robo[2]
    assert ck.linha(db, sumiu, "ida", AGORA).robo[:2] == ("Robô: reserva não encontrada", "falha")
    assert ck.linha(db, barrado, "ida", AGORA).robo[:2] == ("Robô: o site pediu uma pessoa", "revisar")
    l = ck.linha(db, final, "ida", AGORA)            # cliente final: o robô só informa, o check-in continua por fazer
    assert l.fase == "agora" and l.robo[0] == "Robô: reserva ok" and not l.status
    # marcar e desfazer não apaga o que o robô achou
    ck.marcar(db, final, "ida", "feito", "Emissor A", agora=AGORA)
    l = ck.marcar(db, final, "ida", "reabrir", "Emissor A", agora=AGORA)
    assert l.fase == "agora" and l.robo[0] == "Robô: reserva ok" and l.registro.feito_por is None
    # casos da comparação
    c = consultas["FIN555"]
    for resposta, situacao, trecho in (
            (_resposta(c, "2026-12-29T13:00"), "mudou", "sai em 29/12 às 13:00"),
            (_resposta(c, "2026-12-28T13:03", aberto=False), "ok", "o site ainda não mostra o check-in"),
            (_resposta(c, "2026-12-28T13:00"), "ok", "não deu para ver no site"),
            (_resposta(c, "2026-12-28T13:00", pax=("ANA LIMA", "PEDRO LIMA")), "revisar", "tem 2 passageiro(s) e a emissão, 1"),
            (_resposta(c, "2026-12-28T13:00", origem="REC"), "revisar", "não achei nela o voo")):
        assert ck._comparar(bilhetes.limpar_reserva(resposta["dados"]), ck.linha(db, final, "ida", AGORA))[0] == situacao
        assert trecho in ck._comparar(bilhetes.limpar_reserva(resposta["dados"]), ck.linha(db, final, "ida", AGORA))[1]
    # pedir de novo pela tela; companhia que o robô não consulta
    assert ck.verificar_de_novo(db, final, "ida", None, AGORA) == "pedido"
    tap = db.query(Emissao).filter_by(localizador="TAP666").one()
    with pytest.raises(ErroMVO, match="LATAM, GOL e Azul"):
        ck.verificar_de_novo(db, tap, "ida", None, AGORA)
    assert ck.linha(db, tap, "ida", AGORA).robo[0] == "Robô: faltam dados para consultar"


def test_robo_pela_api_e_pela_tela(db):
    from app.models_mvo import ConsultaReserva
    from app.mvo import bilhetes

    daqui_a_pouco = ck.agora_local() + timedelta(hours=5)
    e = _emissao(db, "API111", daqui_a_pouco.date(), daqui_a_pouco.strftime("%H:%M"))
    token = bilhetes.gerar_token(db)
    db.commit()
    with TestClient(app) as site:
        assert site.post("/login", data={"login": "admin", "senha": "admin123"}).status_code == 200
        tela = site.get("/checkins").text
        assert "robô desligado" in tela and "Pedir ao robô para conferir a reserva" in tela
        assert "Pedido ao robô" in site.post(f"/checkins/{e.id}/ida/robo", data={"volta": "/checkins"}).text
        robo = {"Authorization": f"Bearer {token}"}
        pedido = site.post("/api/robo/proximo", headers=robo).json()
        assert pedido["localizador"] == "API111" and pedido["companhia"] == "G3"
        partida = daqui_a_pouco.strftime("%Y-%m-%dT%H:%M")
        r = site.post(f"/api/robo/consultas/{pedido['id']}", headers=robo, json=_resposta(None, partida, aberto=True))
        assert r.json() == {"ok": True, "status": "pronta"}
        tela = site.get("/checkins").text
        assert "Robô: reserva ok" in tela and "check-in aberto no site" in tela and "Pedir ao robô de novo" in tela and "fazer agora" in tela
    db.expire_all()
    assert db.query(Checkin).filter_by(emissao_id=e.id).one().robo == "ok" and db.query(ConsultaReserva).count() == 1
