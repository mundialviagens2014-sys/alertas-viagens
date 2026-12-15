"""Dados públicos de uma empresa pelo CNPJ (pedido do dono, 15/12/2026: nos contratos, tendo o CNPJ, o resto dos dados
da empresa entra sozinho). Consulta grátis e sem chave: BrasilAPI e, se ela não responder, a CNPJ.ws pública. Só o
número do CNPJ sai do MVO. Quem chama trata None como "não achei" e segue sem preencher."""
from __future__ import annotations

import re
import time

import httpx

FONTES = ("https://brasilapi.com.br/api/cnpj/v1/{cnpj}", "https://publica.cnpj.ws/cnpj/{cnpj}")
ESPERA = httpx.Timeout(8, connect=4)
VALE = 6 * 60 * 60
_guardado: dict[str, tuple[float, dict | None]] = {}


def digitos(texto: str | None) -> str:
    return re.sub(r"\D", "", texto or "")


def valido(texto: str | None) -> bool:
    """14 dígitos com os dois verificadores certos."""
    d = digitos(texto)
    if len(d) != 14 or len(set(d)) == 1:
        return False
    for tamanho in (12, 13):
        pesos = list(range(tamanho - 7, 1, -1)) + list(range(9, 1, -1))
        resto = sum(int(n) * p for n, p in zip(d[:tamanho], pesos)) % 11
        if int(d[tamanho]) != (0 if resto < 2 else 11 - resto):
            return False
    return True


def _t(valor) -> str:
    return " ".join(str(valor or "").split())


def _titulo(texto: str) -> str:
    """A Receita devolve tudo em maiúsculas: endereço e cidade ficam com iniciais maiúsculas (a razão social não muda)."""
    pequenas = {"de", "da", "do", "das", "dos", "e"}
    return " ".join(p.lower() if p.lower() in pequenas and i else p.capitalize() for i, p in enumerate(texto.split()))


def _telefone(ddd_numero: str) -> str:
    d = digitos(ddd_numero)
    if len(d) == 10:
        return f"({d[:2]}) {d[2:6]}-{d[6:]}"
    if len(d) == 11:
        return f"({d[:2]}) {d[2:7]}-{d[7:]}"
    return ""


def _cep(valor) -> str:
    d = digitos(str(valor or ""))
    return f"{d[:5]}-{d[5:]}" if len(d) == 8 else ""


def _montar(razao, fantasia, tipo_rua, rua, numero, complemento, bairro, cidade, uf, cep, telefone, email) -> dict | None:
    razao = _t(razao)
    if not razao:
        return None
    rua = _titulo(" ".join(x for x in (_t(tipo_rua), _t(rua)) if x))
    cidade, uf, cep = _titulo(_t(cidade)), _t(uf).upper()[:2], _cep(cep)
    partes = [rua, _t(numero), _titulo(_t(complemento)), _titulo(_t(bairro)), f"{cidade}/{uf}" if cidade and uf else cidade,
              f"CEP {cep}" if cep else ""]
    return {"razao_social": razao, "nome_fantasia": _t(fantasia), "endereco": ", ".join(p for p in partes if p),
            "cep": cep, "cidade": cidade, "estado": uf, "telefone": _telefone(str(telefone or "")),
            "email": _t(email).lower()}


def _ler(dados: dict) -> dict | None:
    if not isinstance(dados, dict):
        return None
    est = dados.get("estabelecimento")
    if isinstance(est, dict):   # CNPJ.ws
        cidade, estado = est.get("cidade") or {}, est.get("estado") or {}
        return _montar(dados.get("razao_social"), est.get("nome_fantasia"), est.get("tipo_logradouro"), est.get("logradouro"),
                       est.get("numero"), est.get("complemento"), est.get("bairro"),
                       cidade.get("nome") if isinstance(cidade, dict) else "", estado.get("sigla") if isinstance(estado, dict) else "",
                       est.get("cep"), f"{est.get('ddd1') or ''}{est.get('telefone1') or ''}", est.get("email"))
    return _montar(dados.get("razao_social"), dados.get("nome_fantasia"), dados.get("descricao_tipo_de_logradouro"),
                   dados.get("logradouro"), dados.get("numero"), dados.get("complemento"), dados.get("bairro"),
                   dados.get("municipio"), dados.get("uf"), dados.get("cep"), dados.get("ddd_telefone_1"), dados.get("email"))


def consultar(cnpj: str | None, transporte: httpx.BaseTransport | None = None) -> dict | None:
    """Razão social, nome fantasia, endereço, CEP, cidade, UF, telefone e e-mail da empresa; None se o CNPJ é inválido,
    não existe ou os serviços não responderam. A resposta fica guardada por 6 horas."""
    d = digitos(cnpj)
    if not valido(d):
        return None
    agora = time.monotonic()
    if d in _guardado and agora - _guardado[d][0] < VALE:
        return _guardado[d][1]
    achado, respondeu = None, False
    try:
        with httpx.Client(timeout=ESPERA, transport=transporte, headers={"user-agent": "MVO/1.0"}) as cliente:
            for fonte in FONTES:
                try:
                    r = cliente.get(fonte.format(cnpj=d))
                except httpx.HTTPError:
                    continue
                if r.status_code == 404:
                    respondeu = True
                    continue
                if r.status_code != 200:
                    continue
                try:
                    achado = _ler(r.json())
                except ValueError:
                    achado = None
                if achado:
                    break
    except Exception:
        achado = None
    if achado or respondeu:   # falha de conexão não fica guardada: a próxima tentativa consulta de novo
        _guardado[d] = (agora, achado)
    return achado
CONSULTA_REAL = consultar   # os testes trocam `consultar`; esta fica para testar a consulta em si
