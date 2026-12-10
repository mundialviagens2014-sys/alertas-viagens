"""Avisos de quem quer comprar milhas no celular e no computador, mesmo com o MVO fechado (Web Push).

O aviso na tela (static/avisos.js) só funciona com o MVO aberto: no celular, o sistema congela o app assim que ele
sai da frente. Para o aviso chegar com o app fechado ou o celular bloqueado, o aparelho se inscreve no serviço de
notificações do próprio navegador (Google no Android e no Chrome, Apple no iPhone, Mozilla no Firefox, Microsoft no
Edge) e o MVO manda o aviso para lá. É grátis e não tem conta nem chave para configurar: o par de chaves que assina
os envios (VAPID) é gerado aqui na primeira vez e fica cifrado no banco.

A mensagem vai cifrada para o aparelho (RFC 8291, aes128gcm): o serviço de notificações não lê o que foi mandado.
De 20 em 20 segundos o agendador (coleta.py) pergunta o que aconteceu (venda_milhas.avisos) e manda o que é novo.
"""
import base64
import hashlib
import json
import os
import struct
import threading
import time
from datetime import datetime, timedelta
from urllib.parse import urlsplit

import httpx
from cryptography.hazmat.primitives import hashes, hmac, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import cripto
from ..config import settings
from ..models import Usuario
from ..models_mvo import AparelhoAviso
from ..permissoes import pode
from ..servicos import gravar_estado, ler_estado
from . import venda_milhas as vm

CHAVE_VAPID = "avisos:vapid"
CHAVE_ENVIOS = "avisos:aparelhos"
POR_RODADA = 5  # avisos por aparelho a cada rodada (o resto chega na próxima)
FALHAS_PARA_APAGAR = 20

# só os serviços de notificação dos navegadores (o endereço vem do aparelho: nada de mandar para outro lugar)
SERVICOS = ("fcm.googleapis.com", "android.googleapis.com", "push.apple.com", "push.services.mozilla.com",
            "notify.windows.com")

_trava = threading.Lock()


class AparelhoInvalido(ValueError):
    pass


def _b64(dados: bytes) -> str:
    return base64.urlsafe_b64encode(dados).rstrip(b"=").decode()


def _de_b64(texto: str) -> bytes:
    texto = (texto or "").strip().replace("+", "-").replace("/", "_")
    return base64.urlsafe_b64decode(texto + "=" * (-len(texto) % 4))


def _hmac(chave: bytes, dados: bytes) -> bytes:
    h = hmac.HMAC(chave, hashes.SHA256())
    h.update(dados)
    return h.finalize()


def _ponto(chave_publica: ec.EllipticCurvePublicKey) -> bytes:
    return chave_publica.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def endereco_permitido(endpoint: str) -> bool:
    try:
        partes = urlsplit(endpoint)
    except ValueError:
        return False
    host = (partes.hostname or "").lower()
    return partes.scheme == "https" and any(host == s or host.endswith("." + s) for s in SERVICOS)


# ---------------------------------------------------------------- chaves do MVO (VAPID)

def _chave_privada(db: Session) -> ec.EllipticCurvePrivateKey:
    guardada = None
    try:
        guardada = cripto.decifrar(ler_estado(db, CHAVE_VAPID))
    except cripto.SenhaIlegivel:  # trocaram as duas chaves do servidor: as inscrições antigas não valem mais
        for a in db.scalars(select(AparelhoAviso)):
            db.delete(a)
    if guardada:
        return serialization.load_pem_private_key(guardada.encode(), None)
    nova = ec.generate_private_key(ec.SECP256R1())
    pem = nova.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption()).decode()
    gravar_estado(db, CHAVE_VAPID, cripto.cifrar(pem))
    return nova


def chave_publica(db: Session) -> str:
    """A chave que o navegador usa para se inscrever (applicationServerKey)."""
    return _b64(_ponto(_chave_privada(db).public_key()))


def _assinante() -> str:
    site = settings.site_url
    return site if site.startswith("https://") else "mailto:avisos@mundialviagens.com"


def cabecalho_vapid(db: Session, endpoint: str, agora: float | None = None) -> str:
    privada = _chave_privada(db)
    partes = urlsplit(endpoint)
    cab = _b64(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
    corpo = _b64(json.dumps({"aud": f"{partes.scheme}://{partes.netloc}", "exp": int((agora or time.time()) + 12 * 3600),
                             "sub": _assinante()}, separators=(",", ":")).encode())
    r, s = decode_dss_signature(privada.sign(f"{cab}.{corpo}".encode(), ec.ECDSA(hashes.SHA256())))
    assinatura = _b64(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    return f"vapid t={cab}.{corpo}.{assinatura}, k={_b64(_ponto(privada.public_key()))}"


# ---------------------------------------------------------------- mensagem cifrada para o aparelho (RFC 8291)

def cifrar_mensagem(dados: bytes, p256dh: str, auth: str, sal: bytes | None = None,
                    efemera: ec.EllipticCurvePrivateKey | None = None) -> bytes:
    do_aparelho = _de_b64(p256dh)
    segredo_auth = _de_b64(auth)
    publica_aparelho = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), do_aparelho)
    efemera = efemera or ec.generate_private_key(ec.SECP256R1())
    nossa = _ponto(efemera.public_key())
    compartilhado = efemera.exchange(ec.ECDH(), publica_aparelho)
    ikm = _hmac(_hmac(segredo_auth, compartilhado), b"WebPush: info\x00" + do_aparelho + nossa + b"\x01")
    sal = sal or os.urandom(16)
    prk = _hmac(sal, ikm)
    cek = _hmac(prk, b"Content-Encoding: aes128gcm\x00\x01")[:16]
    nonce = _hmac(prk, b"Content-Encoding: nonce\x00\x01")[:12]
    cifrado = AESGCM(cek).encrypt(nonce, dados + b"\x02", None)  # \x02: último (e único) pedaço
    return sal + struct.pack("!IB", 4096, len(nossa)) + nossa + cifrado


# ---------------------------------------------------------------- aparelhos

def nome_do_aparelho(texto: str | None) -> str:
    return " ".join((texto or "").split())[:80] or "Aparelho"


def guardar(db: Session, usuario: Usuario, endpoint: str, p256dh: str, auth: str, nome: str | None = None,
            pedidos: bool = False, ativo: bool = True) -> AparelhoAviso:
    """Inscreve (ou atualiza) o aparelho de quem está usando o MVO."""
    if not endereco_permitido(endpoint):
        raise AparelhoInvalido("endereço de notificação desconhecido")
    try:
        if len(_de_b64(p256dh)) != 65 or len(_de_b64(auth)) < 16:
            raise ValueError
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), _de_b64(p256dh))
    except ValueError as erro:
        raise AparelhoInvalido("chaves do aparelho inválidas") from erro
    chave = hashlib.sha256(endpoint.encode()).hexdigest()
    aparelho = db.scalar(select(AparelhoAviso).where(AparelhoAviso.chave == chave))
    if aparelho is None:
        aparelho = AparelhoAviso(chave=chave, endpoint=endpoint)
        db.add(aparelho)
    aparelho.usuario_id = usuario.id
    aparelho.p256dh, aparelho.auth = p256dh.strip(), auth.strip()
    aparelho.nome = nome_do_aparelho(nome)
    aparelho.pedidos, aparelho.ativo = bool(pedidos), bool(ativo)
    aparelho.atualizado_em = datetime.now()
    aparelho.falhas, aparelho.ultimo_erro = 0, None
    db.commit()
    return aparelho


def do_usuario(db: Session, usuario: Usuario, endpoint: str) -> AparelhoAviso | None:
    chave = hashlib.sha256((endpoint or "").encode()).hexdigest()
    return db.scalar(select(AparelhoAviso).where(AparelhoAviso.chave == chave, AparelhoAviso.usuario_id == usuario.id))


def remover(db: Session, usuario: Usuario, endpoint: str) -> bool:
    aparelho = do_usuario(db, usuario, endpoint)
    if aparelho is None:
        return False
    db.delete(aparelho)
    db.commit()
    return True


def enviar(db: Session, aparelho: AparelhoAviso, mensagem: dict, cliente: httpx.Client | None = None) -> str | None:
    """Manda um aviso para o aparelho. Devolve None se o serviço aceitou, ou o motivo de não ter ido.
    Aparelho que cancelou a inscrição (desinstalou, limpou os dados) sai da lista."""
    if not endereco_permitido(aparelho.endpoint):
        return "endereço de notificação desconhecido"
    corpo = cifrar_mensagem(json.dumps(mensagem, ensure_ascii=False).encode(), aparelho.p256dh, aparelho.auth)
    cabecalhos = {"Authorization": cabecalho_vapid(db, aparelho.endpoint), "Content-Encoding": "aes128gcm",
                  "Content-Type": "application/octet-stream", "TTL": "3600", "Urgency": "high"}
    try:
        if cliente is not None:
            resposta = cliente.post(aparelho.endpoint, content=corpo, headers=cabecalhos)
        else:
            with httpx.Client(timeout=10) as c:
                resposta = c.post(aparelho.endpoint, content=corpo, headers=cabecalhos)
    except httpx.HTTPError as erro:
        aparelho.ultimo_erro = f"sem conexão com o serviço de notificações ({erro.__class__.__name__})"
        return aparelho.ultimo_erro
    if resposta.status_code in (200, 201, 202, 204):
        aparelho.ultimo_envio, aparelho.ultimo_erro, aparelho.falhas = datetime.now(), None, 0
        return None
    if resposta.status_code in (404, 410):  # a inscrição acabou do lado do aparelho
        db.delete(aparelho)
        return "este aparelho não está mais inscrito: ative de novo"
    aparelho.falhas = (aparelho.falhas or 0) + 1
    aparelho.ultimo_erro = f"o serviço de notificações recusou ({resposta.status_code}) {resposta.text[:150]}".strip()
    if aparelho.falhas >= FALHAS_PARA_APAGAR:
        db.delete(aparelho)
    return aparelho.ultimo_erro


def mensagem_do_aviso(e: dict) -> dict:
    """A notificação do aparelho como o cartão do MVO: o nome do comprador em cima, a mensagem que ele mandou e,
    na última linha, o que é e de onde veio ("Quer comprar milhas · Smiles · respondeu no grupo X")."""
    pe = " · ".join(x for x in (e.get("titulo"), e.get("detalhe")) if x)
    conversa = "/conversas" in (e.get("link") or "")
    return {"titulo": e.get("nome") or e["titulo"], "corpo": "\n".join(x for x in (e.get("texto"), pe) if x),
            "link": e.get("link") or "/venda-milhas", "tag": "mvo-" + e["chave"], "tipo": e.get("tipo", "novo"),
            "botao": "Abrir a conversa" if conversa else "Ver em Venda de milhas"}


MENSAGEM_TESTE = {"titulo": "Teste do MVO", "corpo": "As notificações de quem quer comprar milhas chegam neste aparelho.",
                  "link": "/venda-milhas#interessados", "tag": "mvo-teste", "tipo": "novo", "teste": True}


def _ler_envios(db: Session) -> dict:
    try:
        return json.loads(ler_estado(db, CHAVE_ENVIOS) or "{}")
    except ValueError:
        return {}


def enviar_novos(db: Session, agora: datetime | None = None, cliente: httpx.Client | None = None) -> dict:
    """Manda para os aparelhos inscritos o que aconteceu desde a última vez (quem quer comprar, mensagem nova e,
    para quem pediu, os pedidos respondidos pelo robô). Cada aviso vai uma vez só."""
    if not _trava.acquire(blocking=False):  # outra rodada mandando agora
        return {"enviados": 0, "falhas": 0}
    try:
        return _enviar_novos(db, agora or datetime.now(), cliente)
    finally:
        _trava.release()


def _enviar_novos(db: Session, agora: datetime, cliente: httpx.Client | None) -> dict:
    resumo = {"enviados": 0, "falhas": 0}
    estado = _ler_envios(db)
    try:
        desde = datetime.fromisoformat(estado["desde"])
    except (KeyError, TypeError, ValueError):
        desde = None
    vistos = list(estado.get("vistos") or [])
    if not db.scalar(select(AparelhoAviso.id).where(AparelhoAviso.ativo.is_(True)).limit(1)):
        # nenhum aparelho inscrito: uma consulta só; o marco anda de 5 em 5 minutos (sem gravar a cada 20 s)
        if desde is None or agora - desde > timedelta(minutes=5):
            gravar_estado(db, CHAVE_ENVIOS, json.dumps({"desde": agora.isoformat(), "vistos": vistos[-300:]}))
        return resumo
    if desde is not None:
        desde = max(desde, agora - timedelta(minutes=30))
        aparelhos = [a for a, u in db.execute(select(AparelhoAviso, Usuario)
                                              .join(Usuario, Usuario.id == AparelhoAviso.usuario_id)
                                              .where(AparelhoAviso.ativo.is_(True)))
                     if u.ativo and pode(u, "custos")]
        novos = []
        if aparelhos:
            novos = [e for e in vm.avisos(db, desde, com_pedidos=True, limite=20) if e["chave"] not in vistos]
        for aparelho in aparelhos:
            dele = [e for e in novos if e["tipo"] != "pedido" or aparelho.pedidos]
            mensagens = [mensagem_do_aviso(e) for e in dele[:POR_RODADA]]
            if len(dele) > POR_RODADA:  # muita coisa de uma vez: os primeiros e um resumo do resto
                mensagens[-1] = {"titulo": f"Mais {len(dele) - POR_RODADA + 1} avisos de compradores",
                                 "corpo": "Abra Venda de milhas para ver todos.", "link": "/venda-milhas#interessados",
                                 "tag": "mvo-mais", "tipo": "novo"}
            for mensagem in mensagens:
                if enviar(db, aparelho, mensagem, cliente) is None:
                    resumo["enviados"] += 1
                else:
                    resumo["falhas"] += 1
                    break
        db.commit()
        vistos += [e["chave"] for e in novos]
        proximo = min(agora, max(desde, agora - timedelta(seconds=90)))  # um pouco para trás: nada se perde
    else:
        proximo = agora  # primeira vez: daqui para frente
    gravar_estado(db, CHAVE_ENVIOS, json.dumps({"desde": proximo.isoformat(), "vistos": vistos[-300:]}))
    return resumo
