"""Milhas paradas (16/12): sobra baixa pelo mínimo do programa, alerta aos 15 dias e parada aos 30, titular que não
responde depois de duas tentativas, pendência com justificativa e prazo, baixa de sobra só pelo Administrador e as
perdas do mês por programa."""
from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models import Usuario
from app.models_mvo import Colaborador, ContaPrograma, ContatoTitular, Lancamento, PendenciaConta
from app.mvo import paradas as pr
from app.mvo.contas import ErroMVO, lancar
from app.servicos import gerar_hash_senha

HOJE = date.today()


@pytest.fixture
def admin(db):
    site = TestClient(app)
    site.__enter__()
    assert site.post("/login", data={"login": "admin", "senha": "admin123"}).status_code == 200
    yield site
    site.__exit__(None, None, None)


def _conta(db, nome, programa, pontos, dias_atras, valor=None):
    col = Colaborador(nome=nome, cpf=None)
    db.add(col)
    db.flush()
    conta = ContaPrograma(colaborador_id=col.id, programa=programa)
    db.add(conta)
    db.flush()
    lancar(db, conta, "compra", pontos, valor=valor if valor is not None else round(pontos / 1000 * 15, 2),
           data_efetivacao=HOJE - timedelta(days=dias_atras))
    db.commit()
    return conta


def _situacoes(db):
    return {l.conta.colaborador.nome: l.situacao for l in pr.levantar(db)}


def test_situacao_de_cada_conta(db):
    _conta(db, "Latam Baixa", "LATAM Pass", 5_999, 2)        # abaixo de 6.000
    _conta(db, "Latam Ok", "LATAM Pass", 6_000, 2)
    _conta(db, "Smiles Baixa", "Smiles", 14_000, 40)         # sobra baixa vem antes de "parada"
    _conta(db, "Tap Baixa", "TAP Miles&Go", 37_000, 1)
    _conta(db, "Azul Baixa", "Azul Fidelidade", 300, 1)      # sem mínimo de emissão: vale o corte dos outros
    _conta(db, "Azul Alerta", "Azul Fidelidade", 20_000, 15)
    _conta(db, "Azul Quase", "Azul Fidelidade", 20_000, 14)
    _conta(db, "Azul Parada", "Azul Fidelidade", 20_000, 30)
    assert _situacoes(db) == {"Latam Baixa": "baixa", "Latam Ok": "disponivel", "Smiles Baixa": "baixa", "Tap Baixa": "baixa",
                              "Azul Baixa": "baixa", "Azul Alerta": "alerta", "Azul Quase": "disponivel", "Azul Parada": "parada"}
    r = pr.resumo(pr.levantar(db))
    # valor parado: 30 dias ou mais e as sobras baixas; a conta em alerta fica à parte
    assert r["parado_contas"] == 5 and r["alerta_contas"] == 1 and r["alerta_valor"] == 300.0
    assert abs(r["parado_valor"] - (5_999 + 14_000 + 37_000 + 300 + 20_000) / 1000 * 15) < 0.03
    conf = pr.configuracao(db)
    assert (conf["dias_alerta"], conf["dias_parado"], conf["tentativas"]) == (15, 30, 2)
    assert [pr.minimo_do_programa(conf, p) for p in ("LATAM Pass", "Smiles", "TAP Miles&Go", "Azul Fidelidade")] == [
        6_000, 15_000, 38_000, 5_000]


def test_titular_nao_responde_depois_de_duas_tentativas(db):
    conta = _conta(db, "Bia Lima", "Smiles", 50_000, 3)
    pr.registrar_contato(db, conta, canal="whatsapp", resultado="sem_resposta", observacao="", usuario="x")
    assert _situacoes(db)["Bia Lima"] == "disponivel" and pr.marcas(db) == {}
    pr.registrar_contato(db, conta, canal="ligacao", resultado="sem_token", observacao="", usuario="x")
    assert _situacoes(db)["Bia Lima"] == "titular" and pr.marcas(db)[conta.id].tentativas == 2
    # respondeu: zera
    pr.registrar_contato(db, conta, canal="whatsapp", resultado="respondeu", observacao="", usuario="x")
    assert _situacoes(db)["Bia Lima"] == "disponivel"
    # de novo duas sem resultado, e depois a conta é usada: zera também
    for c in db.query(ContatoTitular):
        c.quando = datetime.now() - timedelta(days=5)
    for _ in range(2):
        db.add(ContatoTitular(conta_id=conta.id, resultado="sem_resposta", quando=datetime.now() - timedelta(days=2)))
    db.commit()
    assert _situacoes(db)["Bia Lima"] == "titular"
    lancar(db, conta, "resgate", 1_000, data_efetivacao=HOJE)
    db.commit()
    assert _situacoes(db)["Bia Lima"] == "disponivel"


def test_pendencia_com_prazo_e_andamento(db):
    conta = _conta(db, "Caio Reis", "LATAM Pass", 80_000, 1)
    quem = db.query(Usuario).filter_by(login="admin").one()
    with pytest.raises(ErroMVO, match="justificativa"):
        pr.abrir_pendencia(db, conta, tipo="bloqueio", justificativa=" ", prazo=HOJE, responsavel=quem, usuario="x")
    with pytest.raises(ErroMVO, match="prazo"):
        pr.abrir_pendencia(db, conta, tipo="bloqueio", justificativa="Bloqueio", prazo=None, responsavel=quem, usuario="x")
    p = pr.abrir_pendencia(db, conta, tipo="bloqueio", justificativa="Bloqueio por auditoria da companhia",
                           prazo=HOJE + timedelta(days=175), responsavel=quem, usuario="x")
    assert _situacoes(db)["Caio Reis"] == "pendencia" and pr.marcas(db)[conta.id].pendencia.id == p.id
    assert pr.falta_para(p.prazo) == {"dias": 175, "texto": "faltam 5 meses e 25 dias", "vencida": False, "perto": False}
    assert pr.falta_para(HOJE - timedelta(days=3))["texto"] == "venceu há 3 dias" and pr.falta_para(HOJE)["texto"] == "vence hoje"
    assert pr.falta_para(HOJE + timedelta(days=60))["texto"] == "faltam 2 meses" and pr.falta_para(HOJE + timedelta(days=1))["texto"] == "falta 1 dia"
    with pytest.raises(ErroMVO, match="já tem uma pendência"):
        pr.abrir_pendencia(db, conta, tipo="outro", justificativa="Outra", prazo=HOJE, responsavel=quem, usuario="x")
    # mudar o prazo pede o motivo
    with pytest.raises(ErroMVO, match="motivo"):
        pr.anotar(db, p, "", "x", HOJE + timedelta(days=200))
    a = pr.anotar(db, p, "A companhia pediu mais 30 dias", "x", HOJE + timedelta(days=205))
    assert (a.prazo_antigo, a.prazo_novo, p.prazo) == (HOJE + timedelta(days=175), HOJE + timedelta(days=205), HOJE + timedelta(days=205))
    # vencida entra no contador do menu
    p.prazo = HOJE - timedelta(days=1)
    db.commit()
    assert pr.vencidas(db) == 1
    pr.resolver(db, p, "Conta desbloqueada", "x")
    db.commit()
    assert _situacoes(db)["Caio Reis"] == "disponivel" and pr.vencidas(db) == 0 and pr.marcas(db) == {}
    mes = pr.resumo_pendencias(db, HOJE.year, HOJE.month)
    assert (mes["abertas"], mes["resolvidas"], mes["fora_do_prazo"]) == (1, 1, 1)


def test_baixa_de_sobra_e_perdas_do_mes(db):
    azul = _conta(db, "Duda Azul", "Azul Fidelidade", 300, 3, valor=6.0)
    latam = _conta(db, "Edu Latam", "LATAM Pass", 4_000, 3, valor=80.0)
    cheia = _conta(db, "Fabi Cheia", "LATAM Pass", 60_000, 3)
    with pytest.raises(ErroMVO, match="abaixo do mínimo"):
        pr.dar_baixa(db, cheia, "teste", "adm")
    with pytest.raises(ErroMVO, match="motivo"):
        pr.dar_baixa(db, azul, "  ", "adm")
    l = pr.dar_baixa(db, azul, "Sem produto para resgatar", "adm")
    pr.dar_baixa(db, latam, "Vendedor sumiu", "adm")
    lancar(db, cheia, "expiracao", 10_000, data_efetivacao=HOJE)
    db.commit()
    assert (l.tipo, l.pontos, l.valor, azul.saldo) == ("baixa_sobra", -300, 6.0, 0) and "Sem produto" in l.observacao
    perdas = pr.perdas_do_mes(db, HOJE.year, HOJE.month)
    por = {p["programa"]: p for p in perdas["programas"]}
    assert por["Azul Fidelidade"]["baixa"] == {"qtd": 1, "pontos": 300, "valor": 6.0}
    assert por["LATAM Pass"]["baixa"] == {"qtd": 1, "pontos": 4_000, "valor": 80.0}
    assert por["LATAM Pass"]["expiracao"] == {"qtd": 1, "pontos": 10_000, "valor": 150.0}
    assert perdas["total"]["baixa"] == {"qtd": 2, "pontos": 4_300, "valor": 86.0} and perdas["total"]["tudo"]["valor"] == 236.0
    antes = (HOJE.replace(day=1) - timedelta(days=1))
    assert pr.perdas_do_mes(db, antes.year, antes.month)["programas"] == []
    assert "Duda Azul" not in _situacoes(db)   # zerada: sai da lista


def test_telas_e_quem_pode(db, admin):
    baixa = _conta(db, "Gil Baixa", "Smiles", 2_000, 50, valor=30.0)
    parada = _conta(db, "Hugo Parado", "LATAM Pass", 90_000, 45)
    travada = _conta(db, "Ines Travada", "LATAM Pass", 70_000, 4)
    tela = admin.get("/milhas-paradas").text
    for trecho in ("Milhas paradas", "Gil Baixa", "Hugo Parado", "45 dias", "Dar baixa", "Perdas de", 'id="regras"', "valor parado"):
        assert trecho in tela, trecho
    assert "Ines Travada" not in tela   # em uso: não aparece
    # pendência pela página da conta
    prazo = (HOJE + timedelta(days=90)).isoformat()
    r = admin.post(f"/contas/{travada.id}/pendencias", data={"tipo": "bloqueio", "justificativa": "Bloqueio preventivo", "prazo": prazo})
    assert "Pendência aberta" in r.text and "faltam 3 meses" in r.text
    r = admin.post(f"/contas/{travada.id}/pendencias", data={"tipo": "bloqueio", "justificativa": "", "prazo": prazo})
    assert "já tem uma pendência aberta" in r.text or "justificativa" in r.text
    conta_html = admin.get(f"/contas/{travada.id}").text
    assert 'id="parada"' in conta_html and "Bloqueio preventivo" in conta_html and "Registrar andamento" in conta_html
    p = db.query(PendenciaConta).one()
    admin.post(f"/pendencias/{p.id}/andamento", data={"texto": "Liguei para a companhia"})
    assert "Liguei para a companhia" in admin.get(f"/contas/{travada.id}").text
    # os avisos nas outras telas
    assert "pendência até" in admin.get("/disponibilidade").text
    assert "COM PENDÊNCIA ATÉ" in admin.get("/emissoes/nova/contas").text
    assert "Pendência (bloqueio da conta)" not in admin.get("/manager").text   # prazo longe: ainda não é aviso
    p.prazo = HOJE + timedelta(days=2)
    db.commit()
    inicio = admin.get("/manager").text
    assert "Pendência (bloqueio da conta): Ines Travada" in inicio and "Milhas paradas: 3 conta(s)" in inicio
    # contato em várias contas de uma vez, duas vezes: viram "titular não responde"
    for _ in range(2):
        r = admin.post("/milhas-paradas/lote", data={"acao": "contato", "conta": [str(parada.id)], "canal": "whatsapp", "resultado": "sem_resposta"})
    assert "Tentativa de contato registrada em 1 conta(s)" in r.text
    assert {l.conta.id: l.situacao for l in pr.levantar(db)}[parada.id] == "titular"
    assert "titular não responde" in admin.get("/disponibilidade").text
    r = admin.post("/milhas-paradas/lote", data={"acao": "pendencia", "conta": [str(parada.id), str(travada.id)], "tipo": "acesso",
                                                "justificativa": "Senha trocada pelo titular", "prazo": prazo})
    assert "Pendência aberta em 1 conta(s)" in r.text and "1 não entraram" in r.text
    # regras e baixa: só o Administrador
    admin.post("/milhas-paradas/config", data={"dias_alerta": "10", "dias_parado": "20", "tentativas": "3", "minimo_outros": "2.000",
                                              "minimo_Smiles": "12.000"})
    conf = pr.configuracao(db)
    assert (conf["dias_alerta"], conf["dias_parado"], conf["tentativas"], conf["minimo_outros"], conf["minimos"]) == (10, 20, 3, 2_000, {"Smiles": 12_000})
    r = admin.post(f"/contas/{baixa.id}/baixa-sobra", data={"motivo": "Sem uso possível"})
    db.expire_all()
    assert "Baixa feita: 2.000 milhas" in r.text and db.get(ContaPrograma, baixa.id).saldo == 0
    assert "R$ 30,00" in admin.get("/milhas-paradas").text
    assert db.query(Lancamento).filter_by(tipo="baixa_sobra").count() == 1

    db.add(Usuario(nome="Gestora", login="gestora", senha_hash=gerar_hash_senha("senha12345"), papel="gestor"))
    db.add(Usuario(nome="Emissor", login="emissor", senha_hash=gerar_hash_senha("senha12345"), papel="emissor"))
    db.commit()
    outra = _conta(db, "Joao Baixa", "Smiles", 1_000, 2)
    with TestClient(app) as gestora:
        gestora.post("/login", data={"login": "gestora", "senha": "senha12345"})
        tela = gestora.get("/milhas-paradas").text
        assert "Joao Baixa" in tela and "/baixa-sobra" not in tela and 'action="/milhas-paradas/config"' not in tela
        gestora.post(f"/contas/{outra.id}/baixa-sobra", data={"motivo": "x"})
        gestora.post("/milhas-paradas/config", data={"dias_alerta": "1"})
        db.expire_all()
        assert db.get(ContaPrograma, outra.id).saldo == 1_000 and pr.configuracao(db)["dias_alerta"] == 10
        assert gestora.post(f"/contas/{outra.id}/contatos", data={"resultado": "sem_resposta"}).status_code == 200
    with TestClient(app) as emissor:
        emissor.post("/login", data={"login": "emissor", "senha": "senha12345"})
        assert "Joao Baixa" not in emissor.get("/milhas-paradas").text
        assert 'id="parada"' not in emissor.get(f"/contas/{outra.id}").text


def test_contas_paradas_vem_primeiro_na_emissao_e_na_disponibilidade(db, admin):
    """Decisão do dono (16/12): girar o estoque parado vale mais que a margem. Na nova emissão e na Disponibilidade,
    as contas paradas, em alerta ou vencendo vêm antes da de menor custo; as travadas vão para o fim."""
    import re

    from app.models_mvo import LoteValidade

    barata = _conta(db, "Ana Barata", "LATAM Pass", 50_000, 2, valor=500.0)      # a de menor custo, em uso
    parada = _conta(db, "Beto Parado", "LATAM Pass", 50_000, 45, valor=900.0)
    alerta = _conta(db, "Caio Alerta", "LATAM Pass", 50_000, 20, valor=800.0)
    vence = _conta(db, "Dani Vence", "LATAM Pass", 50_000, 3, valor=950.0)
    travada = _conta(db, "Eva Travada", "LATAM Pass", 50_000, 60, valor=400.0)
    sobra = _conta(db, "Fred Sobra", "LATAM Pass", 2_000, 60, valor=10.0)         # abaixo do mínimo: não é prioridade
    db.add(LoteValidade(conta_id=vence.id, pontos=50_000, data=HOJE + timedelta(days=10)))
    pr.abrir_pendencia(db, travada, tipo="bloqueio", justificativa="Bloqueada", prazo=HOJE + timedelta(days=30),
                       responsavel=None, usuario="x")
    db.commit()
    p = pr.prioridades(db)
    assert set(p) == {parada.id, alerta.id, vence.id}
    assert p[parada.id].texto == "parada há 45 dias" and p[alerta.id].texto == "20 dias sem uso"
    assert p[vence.id].texto == f"vence em {HOJE + timedelta(days=10):%d/%m}, 3 dias sem uso"
    opcoes = admin.get("/emissoes/nova/contas").text
    ordem = re.findall(r'data-nome="([^"]+)"', opcoes)
    assert ordem == ["Dani Vence", "Beto Parado", "Caio Alerta", "Fred Sobra", "Ana Barata", "Eva Travada"]   # depois das de usar primeiro, o menor custo
    assert "USE PRIMEIRO: PARADA HÁ 45 DIAS" in opcoes and "USE PRIMEIRO: 20 DIAS SEM USO" in opcoes
    assert opcoes.count("USE PRIMEIRO") == 6   # três contas, no texto e no detalhe
    tela = admin.get("/disponibilidade").text
    nomes = [n for n in re.findall(r"<b>([A-Z][a-z]+ [A-Z][a-z]+)</b>", tela) if n in ordem]
    assert list(dict.fromkeys(nomes)) == ordem and "usar primeiro · parada há 45 dias" in tela
    assert "Usar primeiro: paradas e vencendo" in tela
    # pedindo o menor custo, volta a ordem antiga
    tela = admin.get("/disponibilidade?ordem=custo").text
    nomes = list(dict.fromkeys(n for n in re.findall(r"<b>([A-Z][a-z]+ [A-Z][a-z]+)</b>", tela) if n in ordem))
    assert nomes[:2] == ["Fred Sobra", "Eva Travada"] and nomes.index("Ana Barata") < nomes.index("Beto Parado")
