"""Claude como IA principal (ANTHROPIC_API_KEY) com o Gemini de reserva (10/12)."""
import json

import httpx
import pytest

from app import ia
from app.config import settings

ESQUEMA = {"type": "OBJECT", "properties": {"nome": {"type": "STRING", "nullable": True},
                                            "itens": {"type": "ARRAY", "items": {"type": "INTEGER"}},
                                            "tipo": {"type": "STRING", "enum": ["a", "b"]}}, "required": ["tipo"]}


@pytest.fixture(autouse=True)
def _limpo(monkeypatch):
    monkeypatch.setattr(settings, "anthropic_api_key", "chave-claude")
    monkeypatch.setattr(settings, "gemini_api_key", "chave-gemini")
    monkeypatch.setattr(ia, "_claude_parado_ate", 0.0)
    monkeypatch.setattr(ia, "_claude_que_funciona", None)
    monkeypatch.setattr(ia, "uso", {"claude": 0, "gemini": 0, "claude_falhas": 0, "claude_ultimo_erro": ""})


def _gemini(dados):
    return httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={
        "candidates": [{"content": {"parts": [{"text": json.dumps(dados)}]}}]})))


def test_claude_le_com_o_esquema_e_a_imagem(monkeypatch):
    pedidos = []

    def responde(r):
        pedidos.append((r.headers, json.loads(r.content)))
        return httpx.Response(200, json={"content": [{"type": "tool_use", "name": "responder", "input": {"tipo": "a", "nome": "Ana"}}]})

    monkeypatch.setattr(ia, "TRANSPORTE_CLAUDE", httpx.MockTransport(responde))
    partes = [{"text": "Leia."}, {"inline_data": {"mime_type": "image/png", "data": "QUJD"}}]
    assert ia.gerar_json(partes, ESQUEMA, cliente_http=_gemini({"tipo": "b"})) == {"tipo": "a", "nome": "Ana"}
    cabecalhos, corpo = pedidos[0]
    assert cabecalhos["x-api-key"] == "chave-claude" and corpo["model"] == "claude-haiku-5-5"
    assert corpo["tool_choice"] == {"type": "tool", "name": "responder"}
    esquema = corpo["tools"][0]["input_schema"]
    assert esquema["type"] == "object" and esquema["properties"]["nome"]["type"] == ["string", "null"]
    assert esquema["properties"]["itens"] == {"type": "array", "items": {"type": "integer"}} and esquema["required"] == ["tipo"]
    assert corpo["messages"][0]["content"][1] == {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "QUJD"}}
    assert ia.uso["claude"] == 1 and ia.uso["gemini"] == 0 and settings.ia_max_por_dia == settings.claude_max_por_dia


def test_sem_credito_vai_para_o_gemini_e_para_de_insistir(monkeypatch):
    chamadas = []

    def responde(r):
        chamadas.append(1)
        return httpx.Response(400, json={"error": {"type": "invalid_request_error", "message": "Your credit balance is too low"}})

    monkeypatch.setattr(ia, "TRANSPORTE_CLAUDE", httpx.MockTransport(responde))
    assert ia.gerar_json([{"text": "x"}], ESQUEMA, cliente_http=_gemini({"tipo": "b"})) == {"tipo": "b"}
    assert ia.gerar_json([{"text": "x"}], ESQUEMA, cliente_http=_gemini({"tipo": "b"})) == {"tipo": "b"}
    assert len(chamadas) == 1 and ia.uso["gemini"] == 2 and "credit" in ia.uso["claude_ultimo_erro"]


def test_modelo_aposentado_tenta_o_proximo_e_sem_chave_fica_no_gemini(monkeypatch):
    modelos = []

    def responde(r):
        modelos.append(json.loads(r.content)["model"])
        if len(modelos) == 1:
            return httpx.Response(404, json={"error": {"message": "model not found"}})
        return httpx.Response(200, json={"content": [{"type": "tool_use", "input": {"tipo": "a"}}]})

    monkeypatch.setattr(ia, "TRANSPORTE_CLAUDE", httpx.MockTransport(responde))
    assert ia.gerar_json([{"text": "x"}], ESQUEMA) == {"tipo": "a"} and modelos == ["claude-haiku-5-5", "claude-haiku-4-5"]
    monkeypatch.setattr(settings, "anthropic_api_key", "")
    assert ia.gerar_json([{"text": "x"}], ESQUEMA, cliente_http=_gemini({"tipo": "b"})) == {"tipo": "b"}
    assert settings.ia_max_por_dia == settings.gemini_max_por_dia
