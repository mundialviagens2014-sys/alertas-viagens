"""Computador virtual: um navegador (Chromium) numa máquina da Oracle Cloud com endereço fixo, aberto de dentro do MVO.

Serve para a equipe entrar nas contas dos programas sempre pelo mesmo "computador": as companhias reconhecem o
navegador e param de pedir o código de acesso a cada login.

A máquina é instalada pelo script de inicialização que o MVO gera (os arquivos ficam em vm/) e fica atrás de um
porteiro (vm/porteiro.py): só entra quem chega pelo MVO, com um PASSE assinado (HMAC-SHA256 com o segredo que só o
MVO e a máquina conhecem) que vale 2 minutos e vira uma sessão de 10 horas na máquina. O segredo fica cifrado no
banco (cripto.cifrar). A assinatura é a mesma do porteiro: os testes conferem que um aceita o que o outro assina.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from sqlalchemy.orm import Session

from ..config import settings
from ..cripto import SenhaIlegivel, cifrar, decifrar
from ..servicos import gravar_estado, ler_estado

CHAVE_ENDERECO = "computador:endereco"
CHAVE_SEGREDO = "computador:segredo"
CHAVE_RELATO = "computador:relato"
PASSE_SEGUNDOS = 120
RELATO_TOLERANCIA = 15 * 60  # relógio da máquina e do MVO podem diferir um pouco
PASTA_VM = Path(__file__).resolve().parents[2] / "vm"

SITUACOES = {
    "instalando": ("Instalando", "revisar"),
    "aguardando_porta": ("Instalado · confira a porta 443", "revisar"),
    "pronto": ("Instalado", "ok"),
    "falhou": ("A instalação parou", "falha"),
}

# domínios compartilhados: ninguém cria subdomínio próprio neles (o MVO no Render, por exemplo)
_DOMINIOS_COMPARTILHADOS = ("onrender.com", "sslip.io", "nip.io", "github.io", "herokuapp.com", "vercel.app",
                            "netlify.app", "pages.dev", "workers.dev", "fly.dev", "railway.app")
_SEGUNDO_NIVEL_BR = {"com", "net", "org", "gov", "edu", "art", "blog", "app", "eco", "emp", "ind", "inf", "tur",
                     "adv", "eng", "med", "nom", "srv", "tv", "dev", "log", "seg", "agr", "esp"}
_ROTULO = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")


# ---------------------------------------------------------------- assinatura (a mesma de vm/porteiro.py)


def _b64(dados: bytes) -> str:
    return base64.urlsafe_b64encode(dados).decode().rstrip("=")


def _de_b64(texto: str) -> bytes:
    return base64.urlsafe_b64decode(texto + "=" * (-len(texto) % 4))


def assinatura(segredo: str, tipo: str, corpo: bytes) -> str:
    return _b64(hmac.new(segredo.encode(), tipo.encode() + b"." + corpo, hashlib.sha256).digest())


def assinar(segredo: str, tipo: str, dados: dict) -> str:
    corpo = _b64(json.dumps(dados, separators=(",", ":"), ensure_ascii=False).encode())
    return f"{corpo}.{assinatura(segredo, tipo, corpo.encode())}"


def conferir(segredo: str, tipo: str, token: str, agora: float | None = None) -> dict | None:
    try:
        corpo, sig = (token or "").split(".")
        if not hmac.compare_digest(sig, assinatura(segredo, tipo, corpo.encode())):
            return None
        dados = json.loads(_de_b64(corpo))
    except (ValueError, TypeError, binascii.Error, UnicodeDecodeError):
        return None
    if not isinstance(dados, dict) or not isinstance(dados.get("exp"), (int, float)):
        return None
    if dados["exp"] < (time.time() if agora is None else agora):
        return None
    return dados


# ---------------------------------------------------------------- endereços


def dominio_base(host: str | None) -> str | None:
    """'pc.mundialviagens.com' → 'mundialviagens.com'; 'mvo.agencia.com.br' → 'agencia.com.br'. None para IP,
    localhost e domínios compartilhados (onrender.com, sslip.io…), onde não dá para criar subdomínio próprio."""
    host = (host or "").lower().strip(".")
    if not host or "." not in host:
        return None
    try:
        ipaddress.ip_address(host)
        return None
    except ValueError:
        pass
    if any(host == d or host.endswith("." + d) for d in _DOMINIOS_COMPARTILHADOS):
        return None
    rotulos = host.split(".")
    tamanho = 3 if len(rotulos) >= 3 and rotulos[-1] == "br" and rotulos[-2] in _SEGUNDO_NIVEL_BR else 2
    return ".".join(rotulos[-tamanho:])


def mesmo_site(url_a: str | None, url_b: str | None) -> bool:
    """Os dois endereços são do mesmo site (o navegador trata o computador como parte do MVO, e a tela abre dentro
    da página sem depender de cookie de terceiros)."""
    base_a, base_b = dominio_base(urlsplit(url_a or "").hostname), dominio_base(urlsplit(url_b or "").hostname)
    return bool(base_a and base_a == base_b)


def normalizar_endereco(texto: str) -> str:
    """'pc.mundialviagens.com' ou 'https://pc.mundialviagens.com/' → 'https://pc.mundialviagens.com'."""
    texto = (texto or "").strip()
    if not texto:
        raise ValueError("Informe o endereço.")
    if "://" not in texto:
        texto = "https://" + texto
    partes = urlsplit(texto)
    if partes.scheme != "https":
        raise ValueError("O endereço precisa ser https://")
    host = (partes.hostname or "").lower().strip(".")
    if partes.port or partes.username or partes.password or partes.query or partes.path not in ("", "/"):
        raise ValueError("Use só o endereço, sem caminho, porta ou senha (ex.: pc.mundialviagens.com).")
    rotulos = host.split(".")
    if len(rotulos) < 2 or not all(_ROTULO.match(r) for r in rotulos) or rotulos[-1].isdigit():
        raise ValueError("Endereço inválido (ex.: pc.mundialviagens.com).")
    if host in ("localhost",) or host.endswith(".localhost") or host.endswith(".internal"):
        raise ValueError("Endereço inválido (ex.: pc.mundialviagens.com).")
    return f"https://{host}"


def origens_mvo(base_url: str) -> list[str]:
    """Endereços do MVO (o que a pessoa está usando e o SITE_URL): a máquina só aparece dentro destas páginas."""
    origens = []
    for url in (base_url, settings.site_url):
        partes = urlsplit(url or "")
        if partes.scheme in ("http", "https") and partes.hostname:
            origem = f"{partes.scheme}://{partes.netloc}".rstrip("/")
            if origem not in origens:
                origens.append(origem)
    return origens


# ---------------------------------------------------------------- configuração guardada


def endereco(db: Session) -> str | None:
    return ler_estado(db, CHAVE_ENDERECO) or None


def segredo(db: Session) -> str | None:
    try:
        return decifrar(ler_estado(db, CHAVE_SEGREDO))
    except SenhaIlegivel:
        return None


def pronto(db: Session) -> bool:
    return bool(endereco(db) and segredo(db))


def gerar_segredo(db: Session) -> str:
    novo = "pc_" + secrets.token_urlsafe(36)
    gravar_estado(db, CHAVE_SEGREDO, cifrar(novo))
    return novo


def salvar_endereco(db: Session, texto: str | None) -> str | None:
    valor = normalizar_endereco(texto) if (texto or "").strip() else ""
    gravar_estado(db, CHAVE_ENDERECO, valor)
    return valor or None


def apagar(db: Session) -> None:
    for chave in (CHAVE_ENDERECO, CHAVE_SEGREDO, CHAVE_RELATO):
        gravar_estado(db, chave, "")


# ---------------------------------------------------------------- entrar


def passe(db: Session, usuario) -> str:
    seg = segredo(db)
    if not seg:
        raise ValueError("Computador virtual sem segredo: gere o script em Configurações → Computador virtual.")
    return assinar(seg, "passe", {"u": usuario.id, "n": (usuario.nome or "")[:60],
                                  "exp": int(time.time()) + PASSE_SEGUNDOS, "j": secrets.token_hex(8)})


def url_entrada(db: Session, usuario) -> str:
    end = endereco(db)
    if not end:
        raise ValueError("Computador virtual sem endereço.")
    return f"{end}/mvo-entrar?passe={passe(db, usuario)}"


# ---------------------------------------------------------------- script de inicialização (cloud-init)


def _commit() -> str:
    commit = os.getenv("RENDER_GIT_COMMIT", "").strip()
    return commit if re.fullmatch(r"[0-9a-f]{7,40}", commit) else "main"


def script_instalacao(db: Session, base_url: str) -> str:
    """O que se cola na Oracle ao criar a máquina: grava a configuração (com o segredo) e roda vm/instalar.sh da
    mesma versão do MVO que gerou o script."""
    seg = segredo(db)
    if not seg:
        raise ValueError("Gere o segredo primeiro.")
    origens = origens_mvo(base_url)
    principal = next((o for o in origens if o.startswith("https://")), origens[0] if origens else "")
    base = dominio_base(urlsplit(principal).hostname) or ""
    valores = {"MVO_URL": principal, "MVO_ORIGENS": ",".join(origens), "DOMINIO_BASE": base, "SEGREDO": seg,
               "REPO": settings.github_repo, "REF": _commit()}
    for nome, valor in valores.items():  # nada de aspas, espaço ou quebra de linha no arquivo .env
        if not re.fullmatch(r"[A-Za-z0-9_.:/,\-]*", valor):
            raise ValueError(f"Valor inesperado em {nome}.")
    env = "\n".join(f"{k}={v}" for k, v in valores.items())
    relatar = (PASTA_VM / "relatar.py").read_text(encoding="utf-8").rstrip("\n")
    gerado = datetime.now().strftime("%d/%m/%Y %H:%M")
    return f"""#!/bin/bash
# Computador virtual do MVO · script de inicialização (a Oracle roda uma vez, ao criar a máquina)
# Gerado pelo MVO ({principal}) em {gerado}. Tem o segredo da máquina: não mande por WhatsApp nem e-mail.
set -u
PASTA=/opt/mvo-pc
mkdir -p "$PASTA" && cd "$PASTA"
umask 077
cat > .env <<'FIM_ENV'
{env}
FIM_ENV
cat > relatar.py <<'FIM_RELATAR'
{relatar}
FIM_RELATAR
set -a; . ./.env; set +a
export ETAPA="baixar o instalador"
if curl -fsSL --retry 10 --retry-delay 15 "https://raw.githubusercontent.com/$REPO/$REF/vm/instalar.sh" -o instalar.sh
then
  bash instalar.sh
else
  python3 relatar.py falhou "Não consegui baixar o instalador do GitHub."
fi
"""


# ---------------------------------------------------------------- avisos da máquina (relato) e situação


def registrar_relato(db: Session, corpo: bytes, assinatura_recebida: str | None) -> dict:
    """A máquina avisa como vai a instalação (vm/relatar.py). Só vale com a assinatura do segredo."""
    seg = segredo(db)
    if not seg or not assinatura_recebida or len(corpo) > 8000:
        raise ValueError("relato recusado")
    if not hmac.compare_digest(assinatura_recebida.encode(), assinatura(seg, "relato", corpo).encode()):
        raise ValueError("assinatura não confere")
    try:
        dados = json.loads(corpo)
    except ValueError as erro:
        raise ValueError("relato ilegível") from erro
    if not isinstance(dados, dict) or abs(time.time() - float(dados.get("ts") or 0)) > RELATO_TOLERANCIA:
        raise ValueError("relato vencido")
    situacao = str(dados.get("situacao", ""))
    if situacao not in SITUACOES:
        raise ValueError("situação desconhecida")
    relato = {"situacao": situacao, "etapa": str(dados.get("etapa", ""))[:120],
              "detalhe": str(dados.get("detalhe", ""))[:600], "ip": str(dados.get("ip", ""))[:45],
              "endereco": str(dados.get("endereco", ""))[:120], "versao": str(dados.get("versao", ""))[:12],
              "recebido_em": datetime.now().isoformat(timespec="seconds")}
    gravar_estado(db, CHAVE_RELATO, json.dumps(relato, ensure_ascii=False))
    if situacao in ("pronto", "aguardando_porta") and relato["endereco"] and not endereco(db):
        try:
            salvar_endereco(db, relato["endereco"])  # o endereço automático (x-x-x-x.sslip.io) já vale
        except ValueError:
            pass
    return relato


def ler_relato(db: Session) -> dict | None:
    try:
        relato = json.loads(ler_estado(db, CHAVE_RELATO) or "null")
    except ValueError:
        return None
    if not isinstance(relato, dict):
        return None
    try:
        relato["recebido_em"] = datetime.fromisoformat(relato.get("recebido_em", ""))
    except (TypeError, ValueError):
        relato["recebido_em"] = None
    nome, cor = SITUACOES.get(relato.get("situacao"), ("?", "off"))
    relato.update(nome=nome, cor=cor)
    return relato


def _buscar_saude(url: str) -> httpx.Response:
    return httpx.get(url, timeout=8, follow_redirects=False)


def estado(db: Session) -> dict:
    """Pergunta à máquina se está no ar e se o segredo confere (ela assina um desafio)."""
    end, seg = endereco(db), segredo(db)
    if not (end and seg):
        return {"configurado": False, "online": False, "segredo_ok": None, "versao": None,
                "texto": "não configurado", "cor": "off"}
    desafio = secrets.token_hex(12)
    try:
        resposta = _buscar_saude(f"{end}/mvo-saude?desafio={desafio}")
        dados = resposta.json() if resposta.status_code == 200 else {}
    except (httpx.HTTPError, ValueError):
        dados = {}
    if not dados.get("ok"):
        return {"configurado": True, "online": False, "segredo_ok": None, "versao": None,
                "texto": "desligado ou sem resposta", "cor": "revisar"}
    confere = hmac.compare_digest(str(dados.get("assinatura", "")), assinatura(seg, "saude", desafio.encode()))
    return {"configurado": True, "online": True, "segredo_ok": confere, "versao": dados.get("versao"),
            "texto": "ligado" if confere else "segredo diferente do MVO", "cor": "ok" if confere else "falha"}
