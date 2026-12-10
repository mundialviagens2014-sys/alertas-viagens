"""Bilhetes: pedido no MVO, fila do robô, API com token, PDF e atalho na emissão."""
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models_mvo import ConsultaReserva, Emissao, EmissaoPassageiro
from app.mvo import bilhetes

RESERVA = {
    "situacao": "confirmada",
    "trechos": [{"tipo": "ida", "voos": [
        {"numero": "LA3456", "origem": "FOR", "destino": "GRU", "partida": "2026-12-10T05:30:00",
         "chegada": "2026-12-10T08:55", "cabine": "Economy"},
        {"numero": "LA8084", "origem": "gru", "destino": "LIS", "partida": "2026-12-10T10:20",
         "chegada": "2026-12-10T23:50", "lixo": "x" * 500}]}],
    "passageiros": [{"nome": "Maria Exemplo", "bilhete": "9572100000000", "item_pessoal": 1, "bagagem_mao": 1,
                     "bagagem_despachada": 0, "cpf": "não deve passar"}],
}


@pytest.fixture()
def site(db):
    with TestClient(app) as cliente:
        cliente.post("/login", data={"login": "admin", "senha": "admin123"})
        yield cliente


def _robo(db):
    token = bilhetes.gerar_token(db)
    robo = TestClient(app)
    robo.headers.update({"Authorization": f"Bearer {token}", "X-Robo-Maquina": "PC-RECEPCAO", "X-Robo-Versao": "1.0"})
    return robo


def test_fluxo_completo(db, site):
    db.add(Emissao(forma="pagante", localizador="ABC123", origem="FOR", destino="LIS", companhia="LATAM"))
    db.commit()
    r = site.post("/bilhetes", data={"localizador": " abc-123 ", "companhia": "latam", "sobrenome": "Exemplo",
                                     "origem": "for"})
    assert r.status_code == 200 and "ABC123" in r.text
    c = db.query(ConsultaReserva).one()
    assert (c.localizador, c.companhia, c.origem, c.status) == ("ABC123", "LA", "FOR", "pendente")
    assert c.emissao_id is not None  # achou a emissão do mesmo localizador
    # pedir de novo enquanto está na fila não duplica
    site.post("/bilhetes", data={"localizador": "ABC123", "companhia": "LA", "sobrenome": "Exemplo"})
    assert db.query(ConsultaReserva).count() == 1

    robo = _robo(db)
    assert TestClient(app).post("/api/robo/proximo").status_code == 401
    assert TestClient(app).post("/api/robo/proximo", headers={"Authorization": "Bearer errado"}).status_code == 401
    pedido = robo.post("/api/robo/proximo").json()
    assert pedido["localizador"] == "ABC123" and pedido["companhia"] == "LA" and "latamairlines" in pedido["pagina"]
    assert robo.post("/api/robo/proximo").status_code == 204  # nada mais na fila
    assert "robô ligado" in site.get("/bilhetes").text

    r = robo.post(f"/api/robo/consultas/{pedido['id']}", json={"status": "pronta", "dados": RESERVA})
    assert r.json() == {"ok": True, "status": "pronta"}
    db.expire_all()
    dados = bilhetes.reserva(db.get(ConsultaReserva, pedido["id"]))
    voos = dados["trechos"][0]["voos"]
    assert voos[0]["partida"] == "2026-12-10T05:30" and voos[1]["origem"] == "GRU" and "lixo" not in voos[1]
    assert dados["passageiros"][0]["nome"] == "MARIA EXEMPLO" and "cpf" not in dados["passageiros"][0]

    tela = site.get(f"/bilhetes/{pedido['id']}").text
    assert "LA3456" in tela and "Baixar PDF" in tela
    pdf = site.get(f"/bilhetes/{pedido['id']}/pdf")
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
    assert 'filename="Bilhete_ABC123.pdf"' in pdf.headers["content-disposition"]

    # antes de baixar, a página pergunta se vai com a logo; sem logo, o PDF não leva a imagem
    assert 'id="bilhete-logo"' in tela and "data-bilhete-pdf" in tela
    assert 'id="bilhete-logo"' in site.get("/bilhetes").text
    sem_logo = site.get(f"/bilhetes/{pedido['id']}/pdf?logo=0")
    assert sem_logo.status_code == 200 and sem_logo.content.startswith(b"%PDF")
    assert pdf.content.count(b"/Subtype /Image") > sem_logo.content.count(b"/Subtype /Image")
    assert site.get(f"/bilhetes/{pedido['id']}/pdf?logo=1").content.count(b"/Subtype /Image") ==         pdf.content.count(b"/Subtype /Image")


def test_robo_sem_reserva_ou_captcha(db, site):
    site.post("/bilhetes", data={"localizador": "XYZ789", "companhia": "G3", "sobrenome": "Silva"})
    site.post("/bilhetes", data={"localizador": "QWE456", "companhia": "AD", "sobrenome": "Souza"})
    robo = _robo(db)
    p1 = robo.post("/api/robo/proximo").json()
    robo.post(f"/api/robo/consultas/{p1['id']}", json={"status": "nao_encontrada", "mensagem": "Reserva não existe"})
    p2 = robo.post("/api/robo/proximo").json()
    robo.post(f"/api/robo/consultas/{p2['id']}", json={"status": "ajuda", "mensagem": "Captcha na página"})
    assert "Reserva não encontrada" in site.get(f"/bilhetes/{p1['id']}").text
    tela = site.get(f"/bilhetes/{p2['id']}").text
    assert "Precisa de uma pessoa" in tela and "Captcha na página" in tela
    assert site.get(f"/bilhetes/{p2['id']}/pdf").status_code == 409
    assert "botão laranja" in tela  # o caminho sem print: o botão do computador virtual

    # o site derrubou a conexão do robô (LATAM): vira "precisa de uma pessoa", com o que fazer, sem o código técnico
    site.post("/bilhetes", data={"localizador": "LAT123", "companhia": "LA", "sobrenome": "Lima"})
    p3 = robo.post("/api/robo/proximo").json()
    robo.post(f"/api/robo/consultas/{p3['id']}", json={
        "status": "erro", "mensagem": "Error: page.goto: net::ERR_HTTP2_PROTOCOL_ERROR at https://www.latamairlines.com/"})
    tela = site.get(f"/bilhetes/{p3['id']}").text
    assert "Precisa de uma pessoa" in tela and "bloqueou o robô" in tela and "ERR_HTTP2" not in tela
    assert bilhetes.robo_barrado("TimeoutError: page.goto: Timeout 30000ms exceeded")
    assert not bilhetes.robo_barrado("Abri a reserva mas não consegui ler os voos")
    # tentar de novo volta para a fila
    site.post(f"/bilhetes/{p2['id']}/repetir")
    assert robo.post("/api/robo/proximo").json()["id"] == p2["id"]
    # resposta inválida não estraga a consulta
    r = robo.post(f"/api/robo/consultas/{p2['id']}", json={"status": "pronta", "dados": {"trechos": []}})
    assert r.status_code == 422


def test_pedido_esquecido_volta_para_fila(db, site):
    site.post("/bilhetes", data={"localizador": "ABC123", "companhia": "LA", "sobrenome": "Exemplo"})
    robo = _robo(db)
    p = robo.post("/api/robo/proximo").json()
    c = db.get(ConsultaReserva, p["id"])
    c.iniciado_em = datetime.now() - timedelta(minutes=10)
    db.commit()
    assert robo.post("/api/robo/proximo").json()["id"] == p["id"]


def test_validacao_do_pedido(db, site):
    assert "6 letras" in site.post("/bilhetes", data={"localizador": "AB", "companhia": "LA", "sobrenome": "X1"}).text
    assert "Escolha a companhia" in site.post("/bilhetes", data={"localizador": "ABC123", "companhia": "TAP",
                                                                 "sobrenome": "Silva"}).text
    assert "3 letras" in site.post("/bilhetes", data={"localizador": "ABC123", "companhia": "LA", "sobrenome": "Silva",
                                                      "origem": "FORT"}).text
    assert db.query(ConsultaReserva).count() == 0


def test_token_em_configuracoes(db, site):
    tela = site.get("/configuracoes").text
    assert 'id="robo"' in tela and "Gerar token do robô" in tela
    r = site.post("/configuracoes/robo", data={"acao": "gerar"})
    assert "mvo_robo_" in r.text and "aparece só uma vez" in r.text
    assert "mvo_robo_" not in site.get("/configuracoes").text
    z = site.get("/configuracoes/robo.zip")
    assert z.status_code == 200 and z.content[:2] == b"PK"
    import io
    import zipfile
    nomes = zipfile.ZipFile(io.BytesIO(z.content)).namelist()
    assert "robo-mvo/robo_reservas.py" in nomes and "robo-mvo/iniciar.bat" in nomes
    assert not any("robo.json" in n or "capturas" in n for n in nomes)
    site.post("/configuracoes/robo", data={"acao": "desligar"})
    assert not bilhetes.tem_token(db)


def test_atalho_na_emissao(db, site):
    e = Emissao(forma="pagante", localizador="DZUBSZ", origem="GIG", destino="JPA", programa="Smiles")
    db.add(e)
    db.flush()
    db.add(EmissaoPassageiro(emissao_id=e.id, nome="Stefany Costa"))
    db.commit()
    tela = site.get(f"/emissoes/{e.id}").text
    assert "/bilhetes?localizador=DZUBSZ&amp;companhia=G3&amp;sobrenome=Costa&amp;origem=GIG" in tela
    form = site.get("/bilhetes?localizador=DZUBSZ&companhia=G3&sobrenome=Costa&origem=GIG").text
    assert 'value="DZUBSZ"' in form and 'value="Costa"' in form


def test_nuvem_fila_e_chamada_do_github(db, site, monkeypatch):
    from app.config import settings
    chamadas = []

    class Resp:
        status_code = 204
        text = ""

    def falso_post(url, timeout, headers, json):
        chamadas.append((url, headers["Authorization"], json))
        return Resp()

    monkeypatch.setattr(bilhetes.httpx, "post", falso_post)
    monkeypatch.setattr(settings, "github_token_robo", "gh-teste")
    monkeypatch.setattr(bilhetes.threading, "Thread", lambda target, daemon: type("T", (), {"start": staticmethod(target)}))
    site.post("/bilhetes", data={"localizador": "ABC123", "companhia": "AD", "sobrenome": "Lima", "origem": "FOR"})
    assert chamadas and chamadas[0][0].endswith("/repos/mundialviagens2014-sys/alertas-viagens/dispatches")
    assert chamadas[0][1] == "Bearer gh-teste" and chamadas[0][2] == {"event_type": "bilhete"}
    robo = _robo(db)
    robo.headers["X-Robo-Maquina"] = "GitHub Actions"
    assert robo.post("/api/robo/fila").json() == {"pendentes": 1}
    assert "robô na nuvem" in site.get("/bilhetes").text


# ---------------------------------------------------------------- bilhete pelo print (LATAM barra o robô)

LIDO_PRINT = {
    "e_reserva": True, "localizador": "QWE123",
    "trechos": [{"tipo": "ida", "voos": [
        {"numero": "LA3456", "origem": "FOR", "destino": "GRU", "partida": "2026-12-10T05:30",
         "chegada": "2026-12-10T08:55", "cabine": "Economy"}]},
        {"tipo": "volta", "voos": [
            {"numero": "LA3457", "origem": "GRU", "destino": "FOR", "partida": "2026-12-20T22:10",
             "chegada": "2026-12-21T01:30"}]}],
    "passageiros": [{"nome": "EXEMPLO/MARIA", "bilhete": "9572100000000"}],
}


def test_print_gera_o_bilhete_quando_o_robo_e_barrado(db, site, monkeypatch):
    from app import ia
    monkeypatch.setattr(ia, "configurada", lambda: True)
    recebido = {}

    def falso_gemini(partes, esquema, **k):
        recebido["mime"] = partes[-1].get("inline_data", {}).get("mime_type")
        return {k2: v for k2, v in LIDO_PRINT.items()} | {"passageiros": [dict(p) for p in LIDO_PRINT["passageiros"]]}

    monkeypatch.setattr(ia, "gerar_json", falso_gemini)
    site.post("/bilhetes", data={"localizador": "QWE123", "companhia": "LA", "sobrenome": "Exemplo"})
    c = db.query(ConsultaReserva).one()
    tela = site.get(f"/bilhetes/{c.id}").text
    assert "Gerar pelos prints da reserva" in tela   # LATAM: já aparece enquanto espera o robô
    # o robô é barrado pelo captcha
    robo = _robo(db)
    assert robo.post("/api/robo/proximo").json()["id"] == c.id
    robo.post(f"/api/robo/consultas/{c.id}", json={"status": "ajuda", "mensagem": "O site pediu verificação (captcha)."})
    db.expire_all()
    assert c.status == "ajuda" and "Gerar pelos prints" in site.get(f"/bilhetes/{c.id}").text

    r = site.post(f"/bilhetes/{c.id}/ler-print", files={"arquivo": ("reserva.pdf", b"%PDF-1.4 falso", "application/pdf")})
    assert "Reserva lida do print" in r.text and recebido["mime"] == "application/pdf"
    db.expire_all()
    dados = bilhetes.reserva(c)
    assert c.status == "pronta" and dados["fonte"] == "print"
    assert [t["tipo"] for t in dados["trechos"]] == ["ida", "volta"]
    assert dados["passageiros"][0]["nome"] == "MARIA EXEMPLO"   # SOBRENOME/NOME virou nome normal
    assert "Lido do print da reserva" in r.text
    pdf = site.get(f"/bilhetes/{c.id}/pdf")
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
    # o robô atrasado não estraga o que veio do print
    robo.post(f"/api/robo/consultas/{c.id}", json={"status": "erro", "mensagem": "atrasado"})
    db.expire_all()
    assert c.status == "pronta" and bilhetes.reserva(c)["fonte"] == "print"


def test_print_que_nao_e_reserva_ou_arquivo_errado(db, site, monkeypatch):
    from app import ia
    monkeypatch.setattr(ia, "configurada", lambda: True)
    monkeypatch.setattr(ia, "gerar_json", lambda partes, esquema, **k: {"e_reserva": False, "trechos": []})
    site.post("/bilhetes", data={"localizador": "QWE123", "companhia": "LA", "sobrenome": "Exemplo"})
    c = db.query(ConsultaReserva).one()
    r = site.post(f"/bilhetes/{c.id}/ler-print", files={"arquivo": ("foto.png", b"\x89PNG falso", "image/png")})
    assert "não parecem uma reserva" in r.text
    r = site.post(f"/bilhetes/{c.id}/ler-print", files={"arquivo": ("x.exe", b"MZ", "application/octet-stream")})
    assert "PDF de até 8 MB" in r.text
    db.expire_all()
    assert c.status == "pendente"


def test_esquema_do_print_aceito_pelo_gemini():
    def enums(no):
        if isinstance(no, dict):
            if "enum" in no:
                yield no["enum"]
            for v in no.values():
                yield from enums(v)
    assert all(all(str(x).strip() for x in lista) for lista in enums(bilhetes.ESQUEMA_PRINT))


def test_print_na_primeira_tela_gera_o_bilhete_sem_o_robo(db, site, monkeypatch):
    from app import ia
    monkeypatch.setattr(ia, "configurada", lambda: True)
    chamadas = []
    monkeypatch.setattr(bilhetes, "chamar_robo_nuvem", lambda: chamadas.append(1))
    lido = dict(LIDO_PRINT, localizador="qwe-123", companhia="")   # companhia sai do número do voo (LA3456)
    monkeypatch.setattr(ia, "gerar_json", lambda partes, esquema, **k: {**lido, "passageiros": [dict(p) for p in lido["passageiros"]]})
    assert "Gerar pelos prints da reserva" in site.get("/bilhetes").text
    r = site.post("/bilhetes/print", files={"arquivo": ("reserva.png", b"\x89PNG falso", "image/png")})
    assert "Bilhete gerado pelos prints" in r.text
    c = db.query(ConsultaReserva).one()
    assert (c.localizador, c.companhia, c.sobrenome, c.origem, c.status) == ("QWE123", "LA", "Exemplo", "FOR", "pronta")
    assert chamadas == []   # não foi para a fila do robô
    # outro print da mesma reserva atualiza o mesmo bilhete
    site.post("/bilhetes/print", files={"arquivo": ("reserva.png", b"\x89PNG falso", "image/png")})
    assert db.query(ConsultaReserva).count() == 1


def test_print_sem_localizador_na_primeira_tela(db, site, monkeypatch):
    from app import ia
    monkeypatch.setattr(ia, "configurada", lambda: True)
    monkeypatch.setattr(ia, "gerar_json", lambda partes, esquema, **k: dict(LIDO_PRINT, localizador="1272100000000"))
    r = site.post("/bilhetes/print", files={"arquivo": ("reserva.png", b"\x89PNG falso", "image/png")})
    assert "Não achei o localizador" in r.text
    assert db.query(ConsultaReserva).count() == 0


def test_varios_prints_de_qualquer_companhia_viram_um_bilhete(db, site, monkeypatch):
    """Como a equipe faz hoje: um print com o código, outro com os voos, outro com o passageiro (ex.: Avianca)."""
    from app import ia
    monkeypatch.setattr(ia, "configurada", lambda: True)
    recebido = {}

    def falso_gemini(partes, esquema, **k):
        recebido["imagens"] = [p["inline_data"]["mime_type"] for p in partes if "inline_data" in p]
        recebido["rotulos"] = [p["text"] for p in partes if p.get("text", "").startswith("Arquivo ")]
        return {"e_reserva": True, "localizador": "KXQ123", "companhia": "Avianca",
                "trechos": [
                    {"tipo": "ida", "paradas": 1, "duracao": "14h10m", "voos": [
                        {"origem": "GRU", "destino": "MCO", "partida": "2026-11-22T00:25",
                         "chegada": "2026-11-22T12:35", "operado_por": "Avianca", "cabine": "Light"}]},
                    {"tipo": "volta", "paradas": 1, "duracao": "12h5m", "voos": [
                        {"origem": "MCO", "destino": "GRU", "partida": "2026-12-05T16:00",
                         "chegada": "2026-12-06T06:05", "operado_por": "Avianca", "cabine": "Light"}]}],
                "passageiros": [{"nome": "Maria Exemplo"}]}

    monkeypatch.setattr(ia, "gerar_json", falso_gemini)
    assert "Clique, arraste ou cole" in site.get("/bilhetes").text
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 50
    r = site.post("/bilhetes/print", files=[("arquivos", ("codigo.png", png, "image/png")),
                                            ("arquivos", ("voos.png", png, "image/png")),
                                            ("arquivos", ("passageiro.png", png, "image/png"))])
    assert "Bilhete gerado pelos prints" in r.text
    assert len(recebido["imagens"]) == 3 and recebido["rotulos"][0] == "Arquivo 1 de 3:"
    c = db.query(ConsultaReserva).one()
    assert (c.localizador, c.companhia, c.nome_companhia) == ("KXQ123", "AV", "Avianca")
    dados = bilhetes.reserva(c)
    assert dados["trechos"][0]["paradas"] == 1 and dados["trechos"][0]["duracao"] == "14h10m"
    tela = site.get(f"/bilhetes/{c.id}").text
    assert "1 parada" in tela and "14h10m" in tela
    pdf = site.get(f"/bilhetes/{c.id}/pdf")
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
    # mais de 10 prints: recusa antes de gastar a leitura
    muitos = [("arquivos", (f"p{i}.png", png, "image/png")) for i in range(11)]
    assert "no máximo 10" in site.post("/bilhetes/print", files=muitos).text


def test_codigo_da_companhia():
    assert bilhetes.codigo_companhia("Avianca") == "AV"
    assert bilhetes.codigo_companhia("LATAM Airlines Brasil") == "LA"
    assert bilhetes.codigo_companhia("Operado pela Azul") == "AD"
    assert bilhetes.codigo_companhia("TP") == "TP"
    assert bilhetes.codigo_companhia("") is None


def test_gemini_sobrecarregado_tenta_outro_modelo_e_explica_o_erro(monkeypatch):
    import httpx

    from app import ia
    from app.config import settings
    monkeypatch.setattr(settings, "gemini_api_key", "teste")
    monkeypatch.setattr(ia.time, "sleep", lambda s: None)
    monkeypatch.setattr(ia, "_modelo_que_funciona", None)
    vistos = []

    def resposta(pedido):
        vistos.append(pedido.url.path)
        if len(vistos) == 1:
            return httpx.Response(503, json={"error": {"status": "UNAVAILABLE", "message": "overloaded"}})
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}}]})

    assert ia.gerar_json([{"text": "x"}], {"type": "OBJECT"},
                         cliente_http=httpx.Client(transport=httpx.MockTransport(resposta))) == {"ok": True}
    assert len(vistos) == 2 and vistos[0] != vistos[1]

    def recusa(pedido):
        return httpx.Response(400, json={"error": {"status": "INVALID_ARGUMENT", "message": "Request payload invalid"}})

    with pytest.raises(ia.IAFalhou) as erro:
        ia.gerar_json([{"text": "x"}], {"type": "OBJECT"}, cliente_http=httpx.Client(transport=httpx.MockTransport(recusa)))
    assert "a IA recusou a leitura (400: Request payload invalid)" in str(erro.value)


def test_comprovante_latam_com_nome_do_aeroporto_e_data_curta():
    """Comprovante da LATAM: 'São Paulo (Congonhas)' e '23/04/27 07:05' em vez de código e data ISO."""
    from app.mvo.bilhetes import limpar_reserva

    dados = limpar_reserva({"trechos": [
        {"voos": [{"numero": "LA 3640", "origem": "São Paulo (Congonhas)", "destino": "Vitoria (Eurico De Aguiar Salles)",
                   "partida": "23/04/27 07:05", "chegada": "23/04/27 08:35"}]},
        {"tipo": "volta", "voos": [{"numero": "LA 3645", "origem": "Vitoria (Eurico De Aguiar Salles)",
                                    "destino": "São Paulo (Congonhas)", "partida": "26/04/2027 às 16h30",
                                    "chegada": "26/04/27 18:15"}]}]})
    ida, volta = dados["trechos"]
    assert (ida["voos"][0]["origem"], ida["voos"][0]["destino"], ida["voos"][0]["partida"]) == ("CGH", "VIX", "2027-04-23T07:05")
    assert (volta["tipo"], volta["voos"][0]["origem"], volta["voos"][0]["partida"]) == ("volta", "VIX", "2027-04-26T16:30")


def test_localizador_e_o_codigo_da_reserva_nao_o_numero_da_ordem():
    from app.mvo.bilhetes import localizador_do_print

    assert localizador_do_print({"localizador": "YFDYKE"}) == "YFDYKE"
    lido = {"localizador": "LA9575277XOSV", "codigos": [
        {"rotulo": "Nº de orden", "valor": "LA9575277XOSV"}, {"rotulo": "Código da reserva", "valor": "YFDYKE"},
        {"rotulo": "Documento de Identificação", "valor": "08533055609"}]}
    assert localizador_do_print(lido) == "YFDYKE"
    assert localizador_do_print({"localizador": "", "codigos": [{"rotulo": "Nº de orden", "valor": "LA9575277XOSV"}]}) is None


def test_extensao_do_computador_virtual_manda_a_reserva(db, site, monkeypatch, tmp_path):
    """O botão "Enviar reserva ao MVO" do navegador do computador virtual: texto da página → bilhete pronto."""
    import importlib.util
    import json
    import sys
    from pathlib import Path

    from app import ia
    from app.models_mvo import RegistroAcesso
    from app.mvo import computador

    spec = importlib.util.spec_from_file_location(
        "vm_porteiro_ext", Path(__file__).resolve().parents[1] / "vm" / "porteiro.py")
    porteiro = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = porteiro
    spec.loader.exec_module(porteiro)

    seg = computador.gerar_segredo(db)
    db.commit()
    cfg = porteiro.Config(segredo=seg, mvo_url="https://mvo.exemplo.com.br")
    assert porteiro.gravar_config_extensao(cfg, str(tmp_path))
    config = json.loads((tmp_path / "config.json").read_text())
    assert config == {"url": "https://mvo.exemplo.com.br", "chave": computador.chave_extensao(db)}
    assert not porteiro.gravar_config_extensao(cfg, str(tmp_path / "nao-existe"))

    monkeypatch.setattr(ia, "configurada", lambda: True)
    lido = dict(LIDO_PRINT, localizador="KXT4PQ")
    monkeypatch.setattr(ia, "gerar_json", lambda partes, esquema, **k: {
        **lido, "passageiros": [dict(p) for p in lido["passageiros"]]})
    texto = "Minhas viagens · Código da reserva KXT4PQ · LA3456 Fortaleza → São Paulo " * 3
    anonimo = TestClient(app)
    assert anonimo.post("/api/computador/reserva", json={"texto": texto}).status_code == 403
    assert anonimo.post("/api/computador/reserva", json={"texto": texto},
                        headers={"X-Mvo-Chave": "outra"}).status_code == 403
    chave = {"X-Mvo-Chave": config["chave"]}
    r = anonimo.post("/api/computador/reserva", json={"texto": "  "}, headers=chave)
    assert r.status_code == 400 and "vazia" in r.json()["erro"]

    r = anonimo.post("/api/computador/reserva", headers=chave,
                     json={"texto": texto, "url": "https://www.latamairlines.com/br/pt/minhas-viagens"})
    assert r.status_code == 200, r.text
    assert r.json()["ok"] and r.json()["localizador"] == "KXT4PQ"
    c = db.query(ConsultaReserva).filter_by(localizador="KXT4PQ").one()
    assert c.status == "pronta" and c.pedido_por == "Computador virtual"
    registro = db.query(RegistroAcesso).filter_by(acao="bilhete_computador").one()
    assert "KXT4PQ" in registro.detalhe and "latamairlines" in registro.detalhe

    monkeypatch.setattr(ia, "gerar_json", lambda partes, esquema, **k: {"e_reserva": False})
    r = anonimo.post("/api/computador/reserva", json={"texto": texto}, headers=chave)
    assert r.status_code == 400 and "não parecem uma reserva" in r.json()["erro"]


def test_extensao_nos_arquivos_da_maquina():
    import json
    from pathlib import Path

    yaml = pytest.importorskip("yaml")
    vm = Path(__file__).resolve().parents[1] / "vm"
    manifesto = json.loads((vm / "extensao" / "manifest.json").read_text(encoding="utf-8"))
    assert manifesto["manifest_version"] == 3 and set(manifesto["permissions"]) == {"activeTab", "scripting"}
    assert (vm / "extensao" / "icone.png").exists() and not (vm / "extensao" / "config.json").exists()
    mac = yaml.safe_load((vm / "mac" / "docker-compose.yml").read_text(encoding="utf-8"))["services"]
    assert "--load-extension=/extensao" in mac["navegador"]["environment"]["CHROME_CLI"]
    assert "./extensao:/extensao:ro" in mac["navegador"]["volumes"]
    for compose in (mac, yaml.safe_load((vm / "docker-compose.yml").read_text(encoding="utf-8"))["services"]):
        assert compose["porteiro"]["environment"]["EXTENSAO"] == "/extensao"
        assert "./extensao:/extensao" in compose["porteiro"]["volumes"]
    for instalador in ("instalar.sh", "mac/instalar.sh"):
        texto = (vm / instalador).read_text(encoding="utf-8")
        assert "manifest.json fundo.js icone.png" in texto and "config.json" not in texto.split("for arquivo in manifest")[1][:80]
    assert "--load-extension=/extensao" in (vm / "gerente.py").read_text(encoding="utf-8")


def test_bilhete_pelo_email_da_companhia(db, site, monkeypatch):
    """O script do Gmail manda os e-mails das companhias: reserva vira bilhete; promoção é descartada sem a IA."""
    from app import ia
    from app.models_mvo import RegistroAcesso
    from app.mvo import bilhetes_email

    assert "Bilhetes por e-mail" in site.get("/configuracoes").text
    pagina = site.post("/configuracoes/email-bilhetes", data={"acao": "gerar"}).text
    assert "script.google.com" in pagina and "function instalar()" in pagina
    token = pagina.split("const MVO_TOKEN = &#34;")[1].split("&#34;")[0] if "&#34;" in pagina else \
        pagina.split('const MVO_TOKEN = "')[1].split('"')[0]
    assert token.startswith("mvo_email_") and bilhetes_email.token_valido(db, token)
    assert "from:(latam.com OR" in pagina

    anonimo = TestClient(app)
    chave = {"X-Mvo-Chave": token}
    assert anonimo.post("/api/email/ping", headers={"X-Mvo-Chave": "errado"}).status_code == 403
    assert anonimo.post("/api/email/reserva", json={"texto": "x"}).status_code == 403
    assert anonimo.post("/api/email/ping", headers=chave).json() == {"ok": True}
    assert bilhetes_email.situacao(db)["online"]

    chamadas = []
    monkeypatch.setattr(ia, "configurada", lambda: True)
    lido = dict(LIDO_PRINT, localizador="EMAIL1")

    def gerar_json(partes, esquema, **k):
        chamadas.append(partes)
        return {**lido, "passageiros": [dict(p) for p in lido["passageiros"]]}

    monkeypatch.setattr(ia, "gerar_json", gerar_json)
    promo = anonimo.post("/api/email/reserva", headers=chave, json={
        "assunto": "Passagens a partir de R$ 199!", "de": "LATAM <ofertas@info.latam.com>",
        "texto": "Aproveite: voos para Lisboa com desconto. Compre já."})
    assert promo.status_code == 200 and promo.json()["ignorado"] == "não parece reserva" and not chamadas

    email = {"assunto": "Sua reserva está confirmada - Código da reserva EMAIL1", "de": "LATAM <noreply@latam.com>",
             "texto": "Olá Maria, sua reserva está confirmada. Código da reserva: EMAIL1. Voo LA3456 FOR → GRU 10/12 05:30."}
    r = anonimo.post("/api/email/reserva", headers=chave, json=email)
    assert r.status_code == 200 and r.json()["ok"] and r.json()["localizador"] == "EMAIL1", r.text
    c = db.query(ConsultaReserva).filter_by(localizador="EMAIL1").one()
    assert c.status == "pronta" and c.pedido_por == "E-mail da companhia"
    assert "Assunto: Sua reserva está confirmada" in chamadas[0][1]["text"]
    assert db.query(RegistroAcesso).filter_by(acao="bilhete_email").count() == 1
    assert "EMAIL1" in site.get("/configuracoes").text  # último bilhete pelo e-mail

    def sem_cota(partes, esquema, **k):
        raise ia.CotaExcedida("acabou")

    monkeypatch.setattr(ia, "gerar_json", sem_cota)
    assert anonimo.post("/api/email/reserva", headers=chave, json=email).status_code == 503  # o script tenta depois

    site.post("/configuracoes/email-bilhetes", data={"acao": "desligar"})
    assert anonimo.post("/api/email/ping", headers=chave).status_code == 403


def test_filtro_de_email_de_reserva():
    from app.mvo import bilhetes_email

    assert bilhetes_email.parece_reserva("Localizador ABC123 · voo G3 1234 GRU-SSA")
    assert bilhetes_email.parece_reserva("Seu cartão de embarque: AD4567")
    assert not bilhetes_email.parece_reserva("Promoção: voe para Natal por 5.000 milhas")
    assert not bilhetes_email.parece_reserva("Sua reserva está quase pronta")  # sem número de voo
    assert bilhetes_email.tentar_de_novo("A cota gratuita de leituras por IA acabou por hoje. Tente amanhã.")
    assert not bilhetes_email.tentar_de_novo("Não achei o localizador")


def test_trechos_e_voos_repetidos_saem_do_bilhete():
    """10/12: "na parte dos bilhetes está duplicando os trechos" (o mesmo voo lido de dois prints)."""
    from app.mvo import bilhetes

    def voo(o, d, partida, numero="LA3456"):
        return {"numero": numero, "origem": o, "destino": d, "partida": partida, "chegada": partida}

    ida = {"tipo": "ida", "voos": [voo("FOR", "GRU", "2027-04-12T08:00"), voo("GRU", "LIS", "2027-04-12T15:00", "LA8070")]}
    volta = {"tipo": "volta", "voos": [voo("LIS", "FOR", "2027-04-30T10:00", "LA8071")]}
    resumo_da_ida = {"tipo": "ida", "paradas": 1, "voos": [voo("FOR", "LIS", "2027-04-12T08:00", "")]}
    limpo = bilhetes.limpar_reserva({
        "trechos": [resumo_da_ida, ida, volta, dict(ida), {"tipo": "volta", "voos": [voo("LIS", "FOR", "2027-04-30T10:00", "")]},
                    {"tipo": "ida", "voos": [voo("FOR", "GRU", "2027-04-12T08:00"), voo("FOR", "GRU", "2027-04-12T08:00")]}],
        "passageiros": [{"nome": "Maria Lima"}, {"nome": "MARIA  LIMA"}, {"nome": "João Lima"}]})
    assert [(t["tipo"], [(v["origem"], v["destino"]) for v in t["voos"]]) for t in limpo["trechos"]] == [
        ("ida", [("FOR", "GRU"), ("GRU", "LIS")]), ("volta", [("LIS", "FOR")])]
    assert [p["nome"] for p in limpo["passageiros"]] == ["MARIA LIMA", "JOÃO LIMA"]
    # reserva normal (ida e volta diferentes, mesma rota em dias diferentes) fica como está
    normal = bilhetes.limpar_reserva({"trechos": [
        {"tipo": "ida", "voos": [voo("FOR", "GRU", "2027-04-12T08:00")]}, {"tipo": "volta", "voos": [voo("GRU", "FOR", "2027-04-20T08:00")]},
        {"tipo": "ida", "voos": [voo("FOR", "GRU", "2027-05-01T08:00")]}]})
    assert len(normal["trechos"]) == 3
