"""Avisa o MVO de como vai a instalação do computador virtual (assinado com o segredo da máquina).

Uso: python3 relatar.py <situacao> [detalhe]
     situacao: instalando | aguardando_porta | pronto | falhou
Lê MVO_URL, SEGREDO, ETAPA, IP_PUBLICO, ENDERECO e REF do ambiente. Nunca derruba a instalação: se o MVO não
responder (o Render gratuito leva até um minuto para acordar), tenta de novo e desiste quieto.
"""
import base64
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.request


def corpo_e_assinatura(situacao: str, detalhe: str, env=os.environ) -> tuple[bytes, str]:
    dados = {"situacao": situacao, "etapa": env.get("ETAPA", ""), "detalhe": detalhe[-600:],
             "ip": env.get("IP_PUBLICO", ""), "endereco": env.get("ENDERECO", ""), "versao": env.get("REF", "")[:12],
             "ts": int(time.time())}
    corpo = json.dumps(dados, ensure_ascii=False).encode()
    sig = hmac.new(env["SEGREDO"].encode(), b"relato." + corpo, hashlib.sha256).digest()
    return corpo, base64.urlsafe_b64encode(sig).decode().rstrip("=")


def main() -> None:
    situacao = sys.argv[1] if len(sys.argv) > 1 else "instalando"
    detalhe = sys.argv[2] if len(sys.argv) > 2 else ""
    corpo, sig = corpo_e_assinatura(situacao, detalhe)
    pedido = urllib.request.Request(os.environ["MVO_URL"].rstrip("/") + "/api/computador/relato", data=corpo,
                                    method="POST", headers={"Content-Type": "application/json", "X-Assinatura": sig})
    for tentativa in range(3):
        try:
            with urllib.request.urlopen(pedido, timeout=90):
                print(f"MVO avisado: {situacao}", flush=True)
                return
        except Exception as erro:  # noqa: BLE001 (qualquer falha de rede: tenta de novo e segue)
            print(f"Aviso ao MVO falhou ({erro}); tentativa {tentativa + 1} de 3", flush=True)
            time.sleep(10)


if __name__ == "__main__":
    try:
        main()
    except Exception as erro:  # noqa: BLE001
        print(f"Aviso ao MVO falhou: {erro}", flush=True)
