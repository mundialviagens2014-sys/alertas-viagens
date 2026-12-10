"""Reiniciador do computador virtual no Mac: atende o botão "Reiniciar" de Configurações → Computador virtual.

O MVO não alcança o Mac (ele fica dentro da rede da agência). Por isso, a cada 15 segundos este programa pergunta ao
MVO (POST /api/computador/pedido, assinado com o segredo da máquina) se alguém pediu para reiniciar. Se pediu, reinicia
só o contêiner do navegador (os logins salvos ficam na pasta navegador/ e continuam) e conta ao MVO na pergunta
seguinte.

É o único contêiner com acesso ao Docker, e não recebe conexão de ninguém: só pergunta. A única coisa que ele faz no
Docker é reiniciar o navegador deste projeto. Só usa a biblioteca padrão do Python (imagem python:alpine).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import os
import socket
import time
import urllib.request
from urllib.parse import quote

SOCKET_DOCKER = "/var/run/docker.sock"
INTERVALO = 15


def assinatura(segredo: str, tipo: str, corpo: bytes) -> str:
    """O mesmo HMAC do porteiro e do MVO (app/mvo/computador.py)."""
    sig = hmac.new(segredo.encode(), tipo.encode() + b"." + corpo, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(sig).decode().rstrip("=")


class _ConexaoUnix(http.client.HTTPConnection):
    def __init__(self, caminho: str, timeout: float):
        super().__init__("docker", timeout=timeout)
        self._caminho = caminho

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._caminho)


def docker(metodo: str, caminho: str, tempo: float = 90) -> tuple[int, bytes]:
    conexao = _ConexaoUnix(SOCKET_DOCKER, tempo)
    try:
        conexao.request(metodo, caminho)
        resposta = conexao.getresponse()
        return resposta.status, resposta.read()
    finally:
        conexao.close()


def reiniciar_navegador(projeto: str, servico: str = "navegador") -> str:
    """Reinicia o contêiner do navegador deste projeto. Devolve "" se deu certo, ou o erro."""
    filtro = quote(json.dumps({"label": [f"com.docker.compose.project={projeto}",
                                         f"com.docker.compose.service={servico}"]}))
    status, corpo = docker("GET", f"/containers/json?all=1&filters={filtro}")
    if status != 200:
        return f"Docker respondeu {status} ao procurar o navegador"
    conteineres = json.loads(corpo or b"[]")
    if not conteineres:
        return "não achei o contêiner do navegador"
    for c in conteineres:
        status, corpo = docker("POST", f"/containers/{c['Id']}/restart?t=10")
        if status >= 400:
            return f"Docker respondeu {status} ao reiniciar: {corpo[:200].decode(errors='replace')}"
    return ""


def perguntar(mvo_url: str, segredo: str, feito: int, erro: str = "") -> int:
    dados = {"ts": int(time.time()), "feito": feito}
    if erro:
        dados["erro"] = erro[:300]
    corpo = json.dumps(dados).encode()
    pedido = urllib.request.Request(f"{mvo_url}/api/computador/pedido", data=corpo, method="POST", headers={
        "Content-Type": "application/json", "X-Assinatura": assinatura(segredo, "pedido", corpo)})
    with urllib.request.urlopen(pedido, timeout=60) as resposta:
        return int(json.loads(resposta.read(2000) or b"{}").get("reiniciar") or 0)


def agora() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def main() -> None:
    mvo_url = os.environ.get("MVO_URL", "").rstrip("/")
    segredo = os.environ.get("SEGREDO", "")
    projeto = os.environ.get("PROJETO", "mvo-pc")
    print(f"reiniciador no ar · MVO {mvo_url} · projeto {projeto}", flush=True)
    feito, erro = 0, ""
    while True:
        try:
            pedido = perguntar(mvo_url, segredo, feito, erro)
            erro = ""
            if pedido and pedido != feito:
                print(agora(), f"pedido de reinício {pedido}: reiniciando o navegador", flush=True)
                try:
                    erro = reiniciar_navegador(projeto)
                except OSError as falha:
                    erro = f"sem acesso ao Docker: {falha}"
                print(agora(), erro or "navegador reiniciado", flush=True)
                feito = pedido
                continue  # conta ao MVO na hora
        except Exception as falha:  # noqa: BLE001 (o MVO pode estar acordando: tenta de novo)
            print(agora(), f"pergunta ao MVO falhou: {falha}", flush=True)
        time.sleep(INTERVALO)


if __name__ == "__main__":
    main()
