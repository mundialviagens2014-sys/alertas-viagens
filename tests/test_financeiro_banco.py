"""A receber: conferir no Banco Inter se o Pix do comprovante entrou mesmo na conta da agência (Inter simulado)."""
import json
from datetime import date, datetime, timedelta

import httpx
import pytest

from app.models_mvo import Agencia, Emissao
from app.mvo import banco_pix as banco
from app.mvo import cobrancas as cb
from app.mvo import financeiro as fin
from app.mvo.contas import ErroMVO

HOJE = date(2026, 12, 17)
E2E = "E1234567820261216103112345678901"
CRT = "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----"
KEY = "-----BEGIN PRIVATE KEY-----\nBBBB\n-----END PRIVATE KEY-----"


class InterDeMentira:
    def __init__(self, pix=None, lista=None, falhar=False):
        self.pix, self.lista, self.falhar, self.pedidos = pix or {}, lista or [], falhar, []

    def __call__(self, pedido: httpx.Request) -> httpx.Response:
        self.pedidos.append((pedido.method, pedido.url.path, dict(pedido.url.params)))
        if self.falhar:
            raise httpx.ConnectError("fora do ar")
        if pedido.url.path == "/oauth/v2/token":
            corpo = dict(x.split("=") for x in pedido.content.decode().split("&"))
            if corpo.get("client_secret") != "segredo" or corpo.get("scope") != "pix.read":
                return httpx.Response(401, json={"title": "não"})
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        assert pedido.headers["Authorization"] == "Bearer tok"
        if pedido.url.path.startswith("/pix/v2/pix/"):
            e2e = pedido.url.path.rsplit("/", 1)[1]
            return httpx.Response(200, json=self.pix[e2e]) if e2e in self.pix else httpx.Response(404, json={"title": "Não encontrado"})
        if pedido.url.path == "/pix/v2/pix":
            return httpx.Response(200, json={"pix": self.lista})
        return httpx.Response(404)


@pytest.fixture()
def inter(db, monkeypatch):
    banco._tokens.clear()
    falso = InterDeMentira()
    monkeypatch.setattr(banco, "TRANSPORTE_TESTE", httpx.MockTransport(falso))
    banco.gravar_config(db, "cid", "segredo", CRT, KEY, "", "")
    db.commit()
    return falso


@pytest.fixture()
def base(db):
    cb.gravar_config(db, [{"nome": "Principal", "tipo": "cnpj", "chave": "11.222.333/0001-81",
                           "titular": "Mundial Turismo LTDA", "cidade": "Crateus", "banco": "Inter"}], "", 2)
    agencia = Agencia(nome="Agência Sol", tipo_negocio="B2B")
    db.add(agencia)
    db.flush()
    e = Emissao(data_emissao=datetime(2026, 12, 15, 10), preco_venda=500, agencia_id=agencia.id, localizador="AAA111",
                origem="FOR", destino="GRU", status="ativa")
    db.add(e)
    db.commit()
    return f"a:{agencia.id}"


def _lido(valor=500, **troca):
    lido = {"e_comprovante": True, "concluido": True, "agendamento": False, "tipo": "pix", "valor": valor,
            "data": "16/12/2026", "hora": "10:31", "pagador": "AGENCIA SOL", "recebedor": "MUNDIAL TURISMO LTDA",
            "recebedor_documento": "11.222.333/0001-81", "id_transacao": E2E}
    lido.update(troca)
    return fin.arrumar_leitura(lido)


def test_credenciais_guardadas_cifradas_e_campo_vazio_mantem(db, inter):
    c = banco.ler_config(db)
    assert c["client_id"] == "cid" and banco.configurado(db)
    assert "segredo" not in c["segredo"] and "BBBB" not in c["chave"]   # cifrados
    banco.gravar_config(db, "", "", "", "", "123-4", "")
    assert banco.configurado(db) and banco.ler_config(db)["conta"] == "1234"
    with pytest.raises(banco.ErroBanco):
        banco.gravar_config(db, "", "", "isto não é certificado", "", "", "")
    banco.desligar(db)
    assert not banco.configurado(db)


def test_pix_confirmado_no_inter_baixa_e_ja_fica_conferido(db, base, inter):
    inter.pix[E2E] = {"endToEndId": E2E, "valor": "500.00", "horario": "2026-12-16T13:31:00Z"}
    rec = fin.anexar(db, "Ana", base, b"print-ok", "image/png", _lido(), hoje=HOJE)
    assert rec.status == "ativo" and rec.origem == "auto"
    assert rec.banco_situacao == "confirmado" and "16/12/2026 10:31" in rec.banco_texto
    assert rec.conferido_por == "Banco Inter (automático)" and rec.conferido_em
    assert inter.pedidos[0][1] == "/oauth/v2/token"


def test_pix_que_o_inter_nao_achou_nao_baixa_sozinho(db, base, inter):
    rec = fin.anexar(db, "Ana", base, b"print-falso", "image/png", _lido(), hoje=HOJE)
    assert rec.status == "conferir" and rec.banco_situacao == "nao_encontrado"
    assert rec.pendencias.startswith("O Banco Inter NÃO encontrou este Pix")
    assert rec.conferido_em is None
    # procurou também na lista do dia (o ID lido pode vir com espaço)
    assert any(p[1] == "/pix/v2/pix" for p in inter.pedidos)
    # o Pix apareceu depois: perguntar de novo tira a pendência do banco
    inter.pix[E2E] = {"endToEndId": E2E, "valor": "500.00"}
    conf = fin.conferir_no_banco(db, rec)
    assert conf.confirmado and rec.banco_situacao == "confirmado" and not (rec.pendencias or "").startswith("O Banco")


def test_valor_diferente_do_banco_e_pix_devolvido_viram_pendencia(db, base, inter):
    inter.pix[E2E] = {"endToEndId": E2E, "valor": "50.00"}
    rec = fin.anexar(db, "Ana", base, b"print-alterado", "image/png", _lido(), hoje=HOJE)
    assert rec.status == "conferir" and rec.banco_situacao == "divergente" and "R$ 50,00" in rec.pendencias
    inter.pix[E2E] = {"endToEndId": E2E, "valor": "500.00", "devolucoes": [{"valor": "500.00", "status": "DEVOLVIDO"}]}
    assert banco.conferir(db, E2E, 500, date(2026, 12, 16)).situacao == "divergente"


def test_achado_na_lista_do_dia_e_banco_fora_do_ar(db, base, inter, monkeypatch):
    inter.lista = [{"endToEndId": E2E.lower(), "valor": "500.00"}]
    assert banco.conferir(db, E2E[:10] + " " + E2E[10:], 500, date(2026, 12, 16)).confirmado
    monkeypatch.setattr(banco, "TRANSPORTE_TESTE", httpx.MockTransport(InterDeMentira(falhar=True)))
    banco._tokens.clear()
    conf = banco.conferir(db, E2E, 500, date(2026, 12, 16))
    assert conf.situacao == "erro" and "Sem resposta do Banco Inter" in conf.texto
    assert banco.conferir(db, "E123", 500, None).situacao == "erro"   # ID incompleto: nem pergunta


def test_sem_inter_ou_comprovante_de_outra_conta_nao_pergunta(db, base, inter):
    cb.gravar_config(db, [{"nome": "Principal", "tipo": "cnpj", "chave": "11.222.333/0001-81",
                           "titular": "Mundial Turismo LTDA", "cidade": "Crateus", "banco": "Stone"}], "", 2)
    assert not banco.deve_conferir(db, _lido(), "Principal")
    banco.gravar_config(db, "", "", "", "", "", "Principal")
    assert banco.deve_conferir(db, _lido(), "Principal")
    banco.desligar(db)
    rec = fin.anexar(db, "Ana", base, b"print-sem-banco", "image/png", _lido(), hoje=HOJE)
    assert rec.status == "ativo" and rec.banco_situacao is None and inter.pedidos == []
    with pytest.raises(ErroMVO):
        fin.conferir_no_banco(db, rec)


def test_testar_conexao(db, inter):
    inter.lista = [{"endToEndId": E2E, "valor": "1.00"}]
    assert banco.testar(db) == "Conectado ao Inter: 1 Pix recebido desde ontem."
    assert banco.ler_config(db)["teste"].startswith("Conectado")
    banco._tokens.clear()
    banco.gravar_config(db, "", "errado", "", "", "", "")
    with pytest.raises(banco.ErroBanco, match="recusou"):
        banco.testar(db)
    assert banco.ler_config(db)["teste"].startswith("Falhou")


def test_pelas_telas_configurar_o_inter_e_conferir_de_novo(db, base, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app

    banco._tokens.clear()
    falso = InterDeMentira(lista=[])
    monkeypatch.setattr(banco, "TRANSPORTE_TESTE", httpx.MockTransport(falso))
    with TestClient(app) as site:
        assert site.post("/login", data={"login": "admin", "senha": "admin123"}).status_code == 200
        tela = site.get("/cobrancas/recebimento").text
        assert "Conferir os Pix no banco" in tela and "desligado" in tela
        r = site.post("/cobrancas/recebimento/banco", data={"client_id": "cid", "client_secret": "segredo"},
                      files={"certificado": ("inter.crt", CRT.encode(), "application/octet-stream"),
                             "chave": ("inter.key", KEY.encode(), "application/octet-stream")}, follow_redirects=False)
        assert r.status_code == 303
        tela = site.get("/cobrancas/recebimento").text
        assert "ligado" in tela and "Conectado ao Inter: 0 Pix" in tela and "BBBB" not in tela and "value=\"segredo\"" not in tela
        db.expire_all()
        rec = fin.anexar(db, "Ana", base, b"print-tela", "image/png", _lido(), hoje=HOJE)
        db.commit()
        pagina = site.get(f"/financeiro/recebimentos/{rec.id}").text
        assert "não encontrado no banco" in pagina and "Conferir no banco de novo" in pagina
        falso.pix[E2E] = {"endToEndId": E2E, "valor": "500.00"}
        assert site.post(f"/financeiro/recebimentos/{rec.id}/banco", follow_redirects=False).status_code == 303
        assert "confirmado no banco" in site.get(f"/financeiro/recebimentos/{rec.id}").text
        site.post("/cobrancas/recebimento/banco", data={"acao": "desligar"})
        db.expire_all()
        assert not banco.configurado(db)


# ---------------------------------------------------------------- Stone

banco.STONE_BITS = 2048    # nos testes, chave menor (a de 4096 demora segundos para gerar)


class StoneDeMentira:
    def __init__(self, publica_pem=None):
        self.publica_pem, self.pix, self.lista, self.pedidos = publica_pem, {}, [], []

    def __call__(self, pedido: httpx.Request) -> httpx.Response:
        self.pedidos.append((pedido.url.host, pedido.url.path, dict(pedido.url.params)))
        if pedido.url.host == "accounts.openbank.stone.com.br":
            from urllib.parse import parse_qs
            corpo = {k: v[0] for k, v in parse_qs(pedido.content.decode()).items()}
            assert corpo["client_assertion_type"] == "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
            assert self._jwt_ok(corpo["client_assertion"], corpo["client_id"])
            return httpx.Response(200, json={"access_token": "tok-stone", "expires_in": 900})
        assert pedido.headers["Authorization"] == "Bearer tok-stone"
        if pedido.url.path == "/api/v1/accounts":
            return httpx.Response(200, json=[{"id": "conta-1", "owner_name": "Mundial Exemplo", "branch_code": "1",
                                              "account_code": "123456"}])
        assert pedido.headers["x-stone-account-id"] == "conta-1"
        if pedido.url.path == "/api/v1/accounts/conta-1":
            return httpx.Response(200, json={"id": "conta-1"})
        if pedido.url.path.startswith("/api/v1/pix/E"):
            e2e = pedido.url.path.rsplit("/", 1)[1]
            return httpx.Response(200, json=self.pix[e2e]) if e2e in self.pix else httpx.Response(404, json={})
        if pedido.url.path == "/api/v1/pix/conta-1/pix_payments":
            return httpx.Response(200, json={"data": self.lista})
        return httpx.Response(404, json={})

    def _jwt_ok(self, token: str, client_id: str) -> bool:
        import base64

        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding

        def b64(p):
            return base64.urlsafe_b64decode(p + "=" * (-len(p) % 4))
        cabeca, corpo, assinatura = token.split(".")
        claims = json.loads(b64(corpo))
        assert json.loads(b64(cabeca))["alg"] == "RS256"
        assert claims["aud"] == banco.STONE_AUD and claims["realm"] == "stone_bank"
        assert claims["sub"] == claims["clientId"] == claims["iss"] == client_id and claims["exp"] > claims["iat"]
        chave = serialization.load_pem_public_key(self.publica_pem.encode())
        chave.verify(b64(assinatura), f"{cabeca}.{corpo}".encode(), padding.PKCS1v15(), hashes.SHA256())
        return True


@pytest.fixture()
def stone(db, monkeypatch):
    banco._tokens.clear()
    publica = banco.gerar_chave_stone(db)
    banco.gravar_config_stone(db, "app-mvo", "conta-1", "")
    falso = StoneDeMentira(publica)
    monkeypatch.setattr(banco, "TRANSPORTE_TESTE", httpx.MockTransport(falso))
    db.commit()
    return falso


def test_stone_chave_gerada_jwt_assinado_e_teste(db, stone):
    c = banco.ler_config(db, "stone")
    assert c["publica"].startswith("-----BEGIN PUBLIC KEY-----") and "PRIVATE" not in c["chave"]
    assert banco.configurado(db, "stone") and banco.ligados(db) == ["stone"]
    assert banco.testar(db, "stone") == "Conectado à Stone: conta encontrada."


def test_stone_confirma_pela_api_padrao_e_pela_lista_em_centavos(db, stone):
    stone.pix[E2E] = {"endToEndId": E2E, "valor": "500.00", "horario": "2026-12-16T13:31:00Z"}
    conf = banco.conferir(db, E2E, 500, date(2026, 12, 16), qual="stone")
    assert conf.confirmado and conf.texto.startswith("Confirmado na Stone")
    stone.pix.clear()
    stone.lista = [{"end_to_end_id": E2E, "amount": 50000, "operation_type": "inbound_pix_payment",
                    "status": "SETTLED", "settled_at": "2026-12-16T13:31:00Z"}]
    assert banco.conferir(db, E2E, 500, date(2026, 12, 16), qual="stone").confirmado
    stone.lista[0]["status"] = "REFUNDED"
    assert banco.conferir(db, E2E, 500, date(2026, 12, 16), qual="stone").situacao == "divergente"
    stone.lista = []
    conf = banco.conferir(db, E2E, 500, date(2026, 12, 16), qual="stone")
    assert conf.situacao == "nao_encontrado" and conf.texto.startswith("A Stone NÃO encontrou")


def test_comprovante_da_conta_stone_vai_para_a_stone(db, base, stone):
    cb.gravar_config(db, [{"nome": "Principal", "tipo": "cnpj", "chave": "11.222.333/0001-81",
                           "titular": "Mundial Turismo LTDA", "cidade": "Crateus", "banco": "Stone"}], "", 2)
    stone.pix[E2E] = {"endToEndId": E2E, "valor": "500.00"}
    rec = fin.anexar(db, "Ana", base, b"print-stone", "image/png", _lido(), hoje=HOJE)
    assert rec.status == "ativo" and rec.banco_situacao == "confirmado"
    assert rec.conferido_por == "Stone (automático)"
    assert banco.qual_conferir(db, _lido(), "Principal") == ["stone"]


def test_tela_da_stone_gera_a_chave_e_mostra_a_publica(db, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app

    banco._tokens.clear()
    monkeypatch.setattr(banco, "TRANSPORTE_TESTE", httpx.MockTransport(InterDeMentira(falhar=True)))
    with TestClient(app) as site:
        assert site.post("/login", data={"login": "admin", "senha": "admin123"}).status_code == 200
        assert "Gerar a chave do MVO" in site.get("/cobrancas/recebimento").text
        assert site.post("/cobrancas/recebimento/stone", data={"acao": "gerar"}, follow_redirects=False).status_code == 303
        tela = site.get("/cobrancas/recebimento").text
        assert "BEGIN PUBLIC KEY" in tela and "PRIVATE KEY" not in tela and "Copiar a chave pública" in tela
        r = site.post("/cobrancas/recebimento/stone", data={"client_id": "app", "conta": "conta-1"}, follow_redirects=False)
        assert r.status_code == 303   # tenta testar: sem a Stone de verdade, mostra o erro sem quebrar
        site.post("/cobrancas/recebimento/stone", data={"acao": "desligar"})
        db.expire_all()
        assert not banco.configurado(db, "stone")


def test_stone_consentimento_e_contas_liberadas(db, stone):
    """22/12: a Stone não tem portal — manda formulário e Client ID; depois o titular autoriza pelo link (vale 2 h) e
    o MVO lista as contas liberadas para escolher o ID."""
    import base64
    from urllib.parse import parse_qs, urlparse

    from fastapi.testclient import TestClient

    from app.main import app

    link = banco.link_consentimento_stone(db, "https://mvo.exemplo.com/")
    partes = urlparse(link)
    q = {k: v[0] for k, v in parse_qs(partes.query).items()}
    assert link.startswith("https://conta.stone.com.br/consentimento?") and q["client_id"] == "app-mvo" and q["type"] == "consent"
    corpo = json.loads(base64.urlsafe_b64decode(q["jwt"].split(".")[1] + "=="))
    assert corpo["type"] == "consent" and corpo["aud"] == "accounts-hubid@openbank.stone.com.br"
    assert corpo["redirect_uri"] == "https://mvo.exemplo.com/cobrancas/recebimento/stone/consentimento"
    assert corpo["session_metadata"] and 0 < corpo["exp"] - corpo["iat"] <= 7200 and corpo["iss"] == corpo["client_id"] == "app-mvo"
    assert banco.contas_stone(db) == [{"id": "conta-1", "nome": "Mundial Exemplo", "numero": "1 123456"}]
    db.commit()
    with TestClient(app) as site:
        assert site.post("/api/stone/openbank/aviso", json={"qualquer": "coisa"}).json() == {"ok": True}   # sem login
        assert site.get("/cobrancas/recebimento/stone/consentimento?consent_result=approved",
                        follow_redirects=False).status_code in (302, 303, 401, 403)                         # pede login
        assert site.post("/login", data={"login": "admin", "senha": "admin123"}).status_code == 200
        tela = site.get("/cobrancas/recebimento").text
        assert "/cobrancas/recebimento/stone/consentimento</code>" in tela and "/api/stone/openbank/aviso</code>" in tela
        assert "Autorizar na Stone" in tela and 'data-usar-conta="conta-1"' in tela and "portal de Open Banking" not in tela
        r = site.post("/cobrancas/recebimento/stone", data={"acao": "consentir"}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("https://conta.stone.com.br/consentimento?")
        volta = site.get("/cobrancas/recebimento/stone/consentimento?consent_result=approved&resource_id=abc-123&session_metadata=x")
        assert "Consentimento aprovado" in volta.text and "aprovado em" in volta.text
        assert "recusado na Stone" in site.get("/cobrancas/recebimento/stone/consentimento?consent_result=ignored").text
        assert "sem dizer o resultado" in site.get("/cobrancas/recebimento/stone/consentimento").text
