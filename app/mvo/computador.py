"""Computador virtual: um navegador (Chromium) numa máquina da Oracle Cloud com endereço fixo, aberto de dentro do MVO.

Serve para a equipe entrar nas contas dos programas sempre pelo mesmo "computador": as companhias reconhecem o
navegador e param de pedir o código de acesso a cada login.

Roda em dois lugares (o mesmo pacote): no Mac mini da agência (vm/mac: a rede da agência alcança, com um
certificado que cada PC instala uma vez) ou numa máquina da Oracle Cloud (vm/: endereço público com HTTPS). No Mac,
o acesso de fora da agência é opcional: um túnel grátis da Cloudflare com um endereço …trycloudflare.com que muda
quando o Mac reinicia (o porteiro avisa o MVO do endereço novo). Quem está na agência abre pela rede local.

A máquina é instalada pelo comando/script que o MVO gera e fica atrás de um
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
from datetime import datetime, timedelta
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
CHAVE_MODO = "computador:modo"  # nuvem | agencia (vem do aviso da máquina)
CHAVE_CERTIFICADO = "computador:certificado"  # na agência: o certificado raiz (público) que os PCs instalam
CHAVE_ENDERECO_AUTO = "computador:endereco_auto"  # o último endereço que a máquina avisou (o Mac muda de IP)
CHAVE_INSTALACAO = "computador:instalacao"  # o último aviso do instalador (o aviso de 5 em 5 minutos não apaga)
CHAVE_ENDERECO_FORA = "computador:endereco_fora"  # no Mac: o endereço na internet (túnel da Cloudflare), se ligado
CHAVE_IPS_AGENCIA = "computador:ips_agencia"  # IPs da internet da agência (de onde o Mac avisa), para saber quem está lá
CHAVE_REINICIAR = "computador:reiniciar"  # o pedido do botão "Reiniciar" e a resposta do reiniciador (vm/mac/reiniciador.py)
IPS_AGENCIA_MAX = 6
REINICIADOR_ONLINE = timedelta(minutes=2)  # o reiniciador pergunta a cada 15 segundos
IPS_AGENCIA_VALIDADE = timedelta(days=15)
AVISO_ONLINE = timedelta(minutes=12)  # o porteiro avisa a cada 5 minutos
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
_REDES_LOCAIS = tuple(ipaddress.ip_network(r) for r in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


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
    """'pc.mundialviagens.com' ou 'https://pc.mundialviagens.com/' → 'https://pc.mundialviagens.com'. O Mac da
    agência é um IP da rede local, com a porta (8443) quando não é a 443: '192.168.0.10:8443'."""
    texto = (texto or "").strip()
    if not texto:
        raise ValueError("Informe o endereço.")
    if "://" not in texto:
        texto = "https://" + texto
    partes = urlsplit(texto)
    if partes.scheme != "https":
        raise ValueError("O endereço precisa ser https://")
    host = (partes.hostname or "").lower().strip(".")
    try:
        porta = partes.port
    except ValueError:
        porta = 0
    if porta == 0 or partes.username or partes.password or partes.query or partes.path not in ("", "/"):
        raise ValueError("Use só o endereço, sem caminho ou senha (ex.: pc.mundialviagens.com ou 192.168.0.10:8443).")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:  # o Mac na rede da agência: só IP de rede local
        if ip.version == 4 and any(ip in rede for rede in _REDES_LOCAIS):
            return f"https://{host}" + (f":{porta}" if porta and porta != 443 else "")
        raise ValueError("Use o IP do Mac na rede da agência (ex.: 192.168.0.10:8443) ou um endereço como pc.mundialviagens.com.")
    if porta:
        raise ValueError("Use só o endereço, sem porta (ex.: pc.mundialviagens.com).")
    rotulos = host.split(".")
    if len(rotulos) < 2 or not all(_ROTULO.match(r) for r in rotulos) or rotulos[-1].isdigit():
        raise ValueError("Endereço inválido (ex.: pc.mundialviagens.com).")
    if host in ("localhost",) or host.endswith(".localhost") or host.endswith(".internal"):
        raise ValueError("Endereço inválido (ex.: pc.mundialviagens.com).")
    return f"https://{host}"


def normalizar_fora(texto: str | None) -> str:
    """O endereço de fora que o Mac avisa: 'https://nome.dominio', sem porta nem caminho. Qualquer outra coisa: ''."""
    texto = (texto or "").strip().rstrip("/").lower()
    host = texto.removeprefix("https://")
    rotulos = host.split(".")
    if (not texto.startswith("https://") or len(rotulos) < 2 or len(host) > 253 or rotulos[-1].isdigit()
            or not all(_ROTULO.match(r) for r in rotulos)):
        return ""
    return texto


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
    for chave in (CHAVE_ENDERECO, CHAVE_SEGREDO, CHAVE_RELATO, CHAVE_MODO, CHAVE_CERTIFICADO, CHAVE_ENDERECO_AUTO,
                  CHAVE_INSTALACAO, CHAVE_ENDERECO_FORA, CHAVE_IPS_AGENCIA, CHAVE_REINICIAR):
        gravar_estado(db, chave, "")


def modo(db: Session) -> str:
    return "agencia" if ler_estado(db, CHAVE_MODO) == "agencia" else "nuvem"


def certificado(db: Session) -> str | None:
    return ler_estado(db, CHAVE_CERTIFICADO) or None


def endereco_fora(db: Session) -> str | None:
    """No Mac da agência com o acesso de fora ligado: o endereço na internet (o último que o Mac avisou)."""
    if modo(db) != "agencia" or not pronto(db):
        return None
    return normalizar_fora(ler_estado(db, CHAVE_ENDERECO_FORA)) or None


# ---------------------------------------------------------------- quem está na agência (pelo IP da internet)


def _ip(texto: str | None):
    try:
        return ipaddress.ip_address((texto or "").strip())
    except ValueError:
        return None


def _mesma_rede(a, b) -> bool:
    """O mesmo IP (IPv4) ou a mesma rede /64 (IPv6: os aparelhos de uma rede dividem o começo do endereço)."""
    if a.version != b.version:
        return False
    if a.version == 4:
        return a == b
    return ipaddress.ip_network(f"{a}/64", strict=False) == ipaddress.ip_network(f"{b}/64", strict=False)


def ips_agencia(db: Session) -> list[dict]:
    """Os IPs de onde o Mac avisou nos últimos dias (o mais recente primeiro)."""
    try:
        lista = json.loads(ler_estado(db, CHAVE_IPS_AGENCIA) or "[]")
    except ValueError:
        return []
    agora, validos = datetime.now(), []
    for item in lista if isinstance(lista, list) else []:
        try:
            ip, visto = _ip(item["ip"]), datetime.fromisoformat(item["em"])
        except (KeyError, TypeError, ValueError):
            continue
        if ip is not None and agora - visto < IPS_AGENCIA_VALIDADE:
            validos.append({"ip": ip, "em": visto})
    return validos


def lembrar_ip_agencia(db: Session, texto: str | None) -> None:
    ip = _ip(texto)
    if ip is None or not ip.is_global:  # IP da rede local, do próprio servidor ou de teste: não diz nada
        return
    lista = [i for i in ips_agencia(db) if not _mesma_rede(i["ip"], ip)]
    lista.insert(0, {"ip": ip, "em": datetime.now()})
    gravar_estado(db, CHAVE_IPS_AGENCIA, json.dumps(
        [{"ip": str(i["ip"]), "em": i["em"].isoformat(timespec="seconds")} for i in lista[:IPS_AGENCIA_MAX]]))


def na_agencia(db: Session, texto: str | None) -> str:
    """Quem abre está na agência? 'sim' (sai para a internet pelo mesmo IP do Mac), 'nao' (outro IP) ou '' (não dá
    para saber: o Mac ainda não avisou por esse tipo de IP). Só uma dica: a página confere de verdade."""
    ip = _ip(texto)
    conhecidos = [i["ip"] for i in ips_agencia(db)]
    if ip is None or not conhecidos:
        return ""
    if any(_mesma_rede(ip, c) for c in conhecidos):
        return "sim"
    return "nao" if any(c.version == ip.version for c in conhecidos) else ""


def _certificado_raiz(pem: str):
    """O certificado que o Mac mandou, se for mesmo um certificado de autoridade (raiz); senão, None."""
    from cryptography import x509

    try:
        cert = x509.load_pem_x509_certificate(pem.encode())
        restricoes = cert.extensions.get_extension_for_class(x509.BasicConstraints).value
    except (ValueError, x509.ExtensionNotFound):
        return None
    return cert if restricoes.ca else None


def impressao_digital(pem: str | None) -> str | None:
    """SHA-256 do certificado, para conferir que o arquivo baixado é o da agência."""
    from cryptography.hazmat.primitives import hashes

    cert = _certificado_raiz(pem) if pem else None
    if not cert:
        return None
    return ":".join(f"{b:02X}" for b in cert.fingerprint(hashes.SHA256()))


# ---------------------------------------------------------------- extensão "Enviar reserva ao MVO" (vm/extensao)


def chave_extensao(db: Session) -> str | None:
    """A chave que a extensão do navegador do computador virtual manda (o porteiro calcula a mesma)."""
    seg = segredo(db)
    return assinatura(seg, "extensao", b"mvo") if seg else None


def extensao_autorizada(db: Session, chave: str | None) -> bool:
    certa = chave_extensao(db)
    return bool(certa and chave and hmac.compare_digest(certa.encode(), chave.encode()))


# ---------------------------------------------------------------- entrar


def passe(db: Session, usuario, perfil=None) -> str:
    """perfil: a conta do computador virtual (PerfilComputador) que vai abrir: cada uma tem o próprio navegador."""
    seg = segredo(db)
    if not seg:
        raise ValueError("Computador virtual sem segredo: gere o script em Configurações → Computador virtual.")
    dados = {"u": usuario.id, "n": (usuario.nome or "")[:60],
             "exp": int(time.time()) + PASSE_SEGUNDOS, "j": secrets.token_hex(8)}
    if perfil is not None:
        dados.update({"c": perfil.id, "cn": (perfil.nome or "")[:80]})
    return assinar(seg, "passe", dados)


def url_entrada(db: Session, usuario, fora: bool = False, perfil=None) -> str:
    """O link de entrada com o passe: pela rede da agência ou, com fora=True (e o acesso de fora ligado), pela
    internet."""
    end = (endereco_fora(db) if fora else None) or endereco(db)
    if not end:
        raise ValueError("Computador virtual sem endereço.")
    return f"{end}/mvo-entrar?passe={passe(db, usuario, perfil)}"


# ---------------------------------------------------------------- contas do computador virtual (um navegador cada)


def nome_perfil(texto: str | None) -> str:
    nome = " ".join(str(texto or "").split())[:80]
    if len(nome) < 2:
        raise ValueError("Dê um nome à conta (ex.: LATAM · login X).")
    return nome


def perfis(db: Session) -> list:
    from ..models_mvo import PerfilComputador

    return db.query(PerfilComputador).order_by(PerfilComputador.usado_em.desc().nullslast(),
                                               PerfilComputador.nome).all()


def criar_perfil(db: Session, nome: str, quem: str, conta_id: int | None = None):
    from ..models_mvo import PerfilComputador

    nome = nome_perfil(nome)
    existente = db.query(PerfilComputador).filter(PerfilComputador.nome.ilike(nome)).first()
    if existente:
        return existente
    perfil = PerfilComputador(nome=nome, criado_por=(quem or "")[:120], conta_id=conta_id)
    db.add(perfil)
    db.flush()
    return perfil


def renomear_perfil(db: Session, perfil, nome: str) -> None:
    from ..models_mvo import PerfilComputador

    nome = nome_perfil(nome)
    outro = db.query(PerfilComputador).filter(PerfilComputador.nome.ilike(nome),
                                              PerfilComputador.id != perfil.id).first()
    if outro:
        raise ValueError(f"Já existe uma conta chamada “{outro.nome}”.")
    perfil.nome = nome


def marcar_uso(perfil, quem: str) -> None:
    perfil.usado_por = (quem or "")[:120]
    perfil.usado_em = datetime.now()


# ---------------------------------------------------------------- script de inicialização (cloud-init)


def _commit() -> str:
    commit = os.getenv("RENDER_GIT_COMMIT", "").strip()
    return commit if re.fullmatch(r"[0-9a-f]{7,40}", commit) else "main"


def _valores_env(db: Session, base_url: str, robo_token: str | None = None, fora: bool = False) -> dict:
    """O que vai no arquivo .env da máquina (Oracle ou Mac). fora: no Mac, liga o acesso de fora da agência."""
    seg = segredo(db)
    if not seg:
        raise ValueError("Gere o segredo primeiro.")
    origens = origens_mvo(base_url)
    principal = next((o for o in origens if o.startswith("https://")), origens[0] if origens else "")
    valores = {"MVO_URL": principal, "MVO_ORIGENS": ",".join(origens),
               "DOMINIO_BASE": dominio_base(urlsplit(principal).hostname) or "", "SEGREDO": seg,
               "REPO": settings.github_repo, "REF": _commit()}
    if robo_token:
        valores["ROBO_TOKEN"] = robo_token
    if fora:
        valores["FORA"] = "1"
    for nome, valor in valores.items():  # nada de aspas, espaço ou quebra de linha no arquivo .env
        if not re.fullmatch(r"[A-Za-z0-9_.:/,\-]*", valor):
            raise ValueError(f"Valor inesperado em {nome}.")
    return valores


def comando_mac(db: Session, base_url: str, robo_token: str | None = None, fora: bool = False) -> str:
    """O que se cola no Terminal do Mac mini: grava a configuração e roda vm/mac/instalar.sh da mesma versão."""
    valores = _valores_env(db, base_url, robo_token, fora)
    env = "\n".join(f"{k}={v}" for k, v in valores.items())
    instalador = f"https://raw.githubusercontent.com/{valores['REPO']}/{valores['REF']}/vm/mac/instalar.sh"
    return (f"mkdir -p ~/mvo-pc && cd ~/mvo-pc && cat > .env <<'FIM_ENV'\n{env}\nFIM_ENV\n"
            f'chmod 600 .env && curl -fsSL "{instalador}" -o instalar.sh && bash instalar.sh\n')


def script_instalacao(db: Session, base_url: str) -> str:
    """O que se cola na Oracle ao criar a máquina: grava a configuração (com o segredo) e roda vm/instalar.sh da
    mesma versão do MVO que gerou o script."""
    valores = _valores_env(db, base_url)
    principal = valores["MVO_URL"]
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


def registrar_relato(db: Session, corpo: bytes, assinatura_recebida: str | None, ip: str | None = None) -> dict:
    """A máquina avisa como vai a instalação (vm/relatar.py) e, depois, que está no ar (o porteiro, de 5 em 5 minutos).
    Só vale com a assinatura do segredo. ip: de onde o aviso veio (no Mac, a internet da agência)."""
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
              "modo": "agencia" if dados.get("modo") == "agencia" else "nuvem",
              "recebido_em": datetime.now().isoformat(timespec="seconds")}
    gravar_estado(db, CHAVE_RELATO, json.dumps(relato, ensure_ascii=False))
    if relato["etapa"] != "no ar":  # do instalador (o aviso de 5 em 5 minutos do porteiro diz "no ar")
        gravar_estado(db, CHAVE_INSTALACAO, json.dumps(relato, ensure_ascii=False))
    gravar_estado(db, CHAVE_MODO, relato["modo"])
    if relato["modo"] == "agencia":
        lembrar_ip_agencia(db, ip)
        if "endereco_fora" in dados:  # o porteiro sempre manda (vazio = acesso de fora desligado); o instalador, não
            gravar_estado(db, CHAVE_ENDERECO_FORA, normalizar_fora(str(dados.get("endereco_fora") or "")[:300]))
    pem = str(dados.get("certificado") or "")[:8000]
    if pem and _certificado_raiz(pem) and pem != certificado(db):
        gravar_estado(db, CHAVE_CERTIFICADO, pem)
    if situacao in ("pronto", "aguardando_porta") and relato["endereco"]:
        # o endereço que a máquina avisa vale, a não ser que alguém tenha escolhido outro (ex.: pc.mundialviagens.com)
        atual, automatico = endereco(db), ler_estado(db, CHAVE_ENDERECO_AUTO) or None
        if not atual or atual == automatico:
            try:
                novo = salvar_endereco(db, relato["endereco"])
                gravar_estado(db, CHAVE_ENDERECO_AUTO, novo or "")
            except ValueError:
                pass
    return relato


# ---------------------------------------------------------------- reiniciar (botão em Configurações)
# O MVO não alcança o Mac (ele fica na rede da agência): é o reiniciador do Mac que pergunta ao MVO, a cada 15 segundos,
# se alguém pediu para reiniciar. O pedido e a resposta vão assinados com o segredo da máquina (tipo "pedido").


def _reinicio(db: Session) -> dict:
    try:
        dados = json.loads(ler_estado(db, CHAVE_REINICIAR) or "{}")
    except ValueError:
        dados = {}
    return dados if isinstance(dados, dict) else {}


def pedir_reinicio(db: Session, quem: str) -> int:
    dados = _reinicio(db)
    numero = int(time.time())
    dados.update(id=numero, por=quem[:120], pedido_em=datetime.now().isoformat(timespec="seconds"), feito_em="",
                 erro="")
    gravar_estado(db, CHAVE_REINICIAR, json.dumps(dados, ensure_ascii=False))
    return numero


def situacao_reinicio(db: Session) -> dict:
    """Para a tela: o último pedido (quem, quando, se o Mac já reiniciou) e se o reiniciador do Mac está ligado."""
    dados = _reinicio(db)

    def hora(chave):
        try:
            return datetime.fromisoformat(dados.get(chave) or "")
        except ValueError:
            return None

    visto = hora("visto_em")
    return {"id": dados.get("id") or 0, "por": dados.get("por") or "", "pedido_em": hora("pedido_em"),
            "feito_em": hora("feito_em"), "erro": dados.get("erro") or "", "visto_em": visto,
            "ligado": bool(visto and datetime.now() - visto < REINICIADOR_ONLINE),
            "pendente": bool(dados.get("id") and not dados.get("feito_em") and not dados.get("erro"))}


def atender_reiniciador(db: Session, corpo: bytes, assinatura_recebida: str | None) -> dict:
    """O reiniciador do Mac pergunta (e conta o que já fez). Devolve {"reiniciar": número do pedido pendente ou 0}."""
    seg = segredo(db)
    if not seg or not assinatura_recebida or len(corpo) > 2000:
        raise ValueError("pedido recusado")
    if not hmac.compare_digest(assinatura_recebida.encode(), assinatura(seg, "pedido", corpo).encode()):
        raise ValueError("assinatura não confere")
    try:
        recebido = json.loads(corpo)
    except ValueError as erro:
        raise ValueError("pedido ilegível") from erro
    if not isinstance(recebido, dict) or abs(time.time() - float(recebido.get("ts") or 0)) > RELATO_TOLERANCIA:
        raise ValueError("pedido vencido")
    dados, agora = _reinicio(db), datetime.now()
    mudou = False
    pendente = dados.get("id") if dados.get("id") and not dados.get("feito_em") and not dados.get("erro") else 0
    feito = recebido.get("feito")
    if pendente and feito == pendente:
        if recebido.get("erro"):
            dados["erro"] = str(recebido["erro"])[:300]
        else:
            dados["feito_em"] = agora.isoformat(timespec="seconds")
        pendente, mudou = 0, True
    try:
        visto = datetime.fromisoformat(dados.get("visto_em") or "")
    except ValueError:
        visto = None
    if mudou or not visto or agora - visto > timedelta(seconds=50):  # não grava no banco a cada 15 segundos
        dados["visto_em"] = agora.isoformat(timespec="seconds")
        gravar_estado(db, CHAVE_REINICIAR, json.dumps(dados, ensure_ascii=False))
    return {"reiniciar": pendente or 0}


def ler_relato(db: Session, chave: str = CHAVE_RELATO) -> dict | None:
    try:
        relato = json.loads(ler_estado(db, chave) or "null")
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


def problema_na_instalacao(db: Session) -> dict | None:
    """A última instalação parou ou terminou sem o endereço responder, e depois disso a máquina continuou avisando que
    está ligada: o problema da instalação continua na tela até a próxima instalação dar certo."""
    ultimo, instalacao = ler_relato(db), ler_relato(db, CHAVE_INSTALACAO)
    if not instalacao or instalacao.get("situacao") != "falhou":
        return None
    return instalacao if ultimo and ultimo.get("etapa") == "no ar" else None


def _buscar_saude(url: str) -> httpx.Response:
    return httpx.get(url, timeout=8, follow_redirects=False)


def _saude(end: str, seg: str) -> dict | None:
    """A máquina responde em `end`? None se não; senão, a versão e se ela assinou o desafio com o mesmo segredo."""
    desafio = secrets.token_hex(12)
    try:
        resposta = _buscar_saude(f"{end}/mvo-saude?desafio={desafio}")
        dados = resposta.json() if resposta.status_code == 200 else {}
    except (httpx.HTTPError, ValueError):
        dados = {}
    if not isinstance(dados, dict) or not dados.get("ok"):
        return None
    confere = hmac.compare_digest(str(dados.get("assinatura", "")), assinatura(seg, "saude", desafio.encode()))
    return {"versao": dados.get("versao"), "segredo_ok": confere}


def estado(db: Session) -> dict:
    """Pergunta à máquina se está no ar e se o segredo confere (ela assina um desafio)."""
    end, seg = endereco(db), segredo(db)
    if not (end and seg):
        return {"configurado": False, "online": False, "segredo_ok": None, "versao": None, "modo": modo(db),
                "texto": "não configurado", "cor": "off"}
    if modo(db) == "agencia":
        return _estado_agencia(db, seg)
    saude = _saude(end, seg)
    if not saude:
        return {"configurado": True, "online": False, "segredo_ok": None, "versao": None, "modo": "nuvem",
                "texto": "desligado ou sem resposta", "cor": "revisar"}
    confere = saude["segredo_ok"]
    return {"configurado": True, "online": True, "segredo_ok": confere, "versao": saude["versao"], "modo": "nuvem",
            "texto": "ligado" if confere else "segredo diferente do MVO", "cor": "ok" if confere else "falha"}


def _estado_agencia(db: Session, seg: str) -> dict:
    """O MVO (na internet) não alcança a rede da agência: vale o aviso que o Mac manda de 5 em 5 minutos. Com o acesso
    de fora ligado, o MVO também confere de verdade pela internet (e o segredo, com o desafio)."""
    relato = ler_relato(db) or {}
    visto = relato.get("recebido_em")
    if visto and datetime.now() - visto < AVISO_ONLINE:
        resultado = {"configurado": True, "online": True, "segredo_ok": True, "versao": relato.get("versao"),
                     "modo": "agencia", "texto": f"ligado na agência · {visto:%H:%M}", "cor": "ok"}
    else:
        resultado = {"configurado": True, "online": False, "segredo_ok": None, "versao": relato.get("versao"),
                     "modo": "agencia", "cor": "revisar",
                     "texto": "sem notícias do Mac" + (f" desde {visto:%d/%m %H:%M}" if visto else "")}
    fora = endereco_fora(db)
    if not fora:
        return resultado
    saude = _saude(fora, seg)
    resultado["fora"] = {"endereco": fora, "online": bool(saude and saude["segredo_ok"])}
    if saude and not saude["segredo_ok"]:
        resultado.update(segredo_ok=False, texto="segredo diferente do MVO", cor="falha")
    elif saude:
        texto = resultado["texto"] + " · de fora também" if resultado["online"] else "ligado · respondeu pela internet"
        resultado.update(online=True, segredo_ok=True, versao=saude["versao"] or resultado["versao"], cor="ok",
                         texto=texto)
    else:
        resultado.update(texto=resultado["texto"] + " · de fora sem resposta", cor="revisar")
    return resultado
