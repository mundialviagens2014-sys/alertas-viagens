"""Conferir no banco se o Pix do comprovante caiu mesmo na conta da agência (API Pix do Banco Inter, conta PJ).

O comprovante é só uma imagem: o que dá para saber de verdade é se o dinheiro ENTROU na conta da agência. A IA lê o
identificador do Pix (E2E, "E" + 31 letras e números) e o MVO pergunta ao Inter: este Pix entrou? de quanto?
- confirmado: o Inter achou o Pix com o mesmo valor → a baixa fica "conferida no extrato" pelo banco;
- nao_encontrado / divergente: vira pendência e uma pessoa confere (pode ser comprovante falso);
- erro: o Inter não respondeu → pendência "não deu para conferir agora";
- sem_banco: o Inter não está ligado, ou o comprovante é de outra conta de recebimento → nada muda.

Como ligar (Administrador, uma vez): Internet Banking do Inter Empresas → Soluções para sua empresa → Nova
integração → marcar "Consultar Pix" (pix.read) → baixar o certificado (.crt) e a chave (.key) e copiar o Client ID e
o Client Secret → Cobranças → Contas de recebimento → Conferir os Pix no banco.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import time
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import httpx
from sqlalchemy.orm import Session

from ..cripto import cifrar, decifrar
from ..servicos import gravar_estado, ler_estado

CHAVE_CONFIG = "financeiro:banco_inter"
BASE = "https://cdpj.partners.bancointer.com.br"
ESCOPO = "pix.read"
TEMPO = 20.0
_tokens: dict[str, tuple[str, float]] = {}   # client_id → (token, vale até)
TRANSPORTE_TESTE: httpx.BaseTransport | None = None   # os testes trocam por um Inter de mentira


class ErroBanco(Exception):
    pass


@dataclass
class Conferencia:
    situacao: str            # confirmado | nao_encontrado | divergente | erro | sem_banco
    texto: str = ""
    valor: float | None = None
    horario: str | None = None
    pagador: str | None = None

    @property
    def confirmado(self) -> bool:
        return self.situacao == "confirmado"


# ---------------------------------------------------------------- configuração

def ler_config(db: Session) -> dict:
    try:
        bruto = json.loads(ler_estado(db, CHAVE_CONFIG) or "{}")
    except ValueError:
        bruto = {}
    return {"client_id": str(bruto.get("client_id") or ""), "segredo": str(bruto.get("segredo") or ""),
            "certificado": str(bruto.get("certificado") or ""), "chave": str(bruto.get("chave") or ""),
            "conta": str(bruto.get("conta") or ""), "recebedor": str(bruto.get("recebedor") or ""),
            "testado_em": str(bruto.get("testado_em") or ""), "teste": str(bruto.get("teste") or "")}


def configurado(db: Session) -> bool:
    c = ler_config(db)
    return bool(c["client_id"] and c["segredo"] and c["certificado"] and c["chave"])


def _pem(texto: str, tipo: str) -> str:
    texto = (texto or "").replace("\r\n", "\n").strip()
    if not texto:
        return ""
    if "-----BEGIN" not in texto or tipo not in texto:
        raise ErroBanco(f"O arquivo {'do certificado (.crt)' if tipo == 'CERTIFICATE' else 'da chave (.key)'} "
                        "não parece o que o Inter entrega. Baixe de novo na integração do Internet Banking.")
    return texto + "\n"


def gravar_config(db: Session, client_id: str, segredo: str, certificado: str, chave: str, conta: str,
                  recebedor: str) -> None:
    """Guarda as credenciais (segredo e chave cifrados). Campo vazio = mantém o que já estava."""
    atual = ler_config(db)
    novo = dict(atual)
    if client_id.strip():
        novo["client_id"] = client_id.strip()[:120]
    if segredo.strip():
        novo["segredo"] = cifrar(segredo.strip()[:200])
    if certificado.strip():
        novo["certificado"] = _pem(certificado, "CERTIFICATE")
    if chave.strip():
        novo["chave"] = cifrar(_pem(chave, "PRIVATE KEY"))
    novo["conta"] = re.sub(r"\D", "", conta or "")[:20]
    novo["recebedor"] = (recebedor or "").strip()[:80]
    if (novo["client_id"], novo["certificado"]) != (atual["client_id"], atual["certificado"]):
        novo["testado_em"], novo["teste"] = "", ""
    _tokens.pop(atual["client_id"], None)
    gravar_estado(db, CHAVE_CONFIG, json.dumps(novo, ensure_ascii=False))


def desligar(db: Session) -> None:
    _tokens.pop(ler_config(db)["client_id"], None)
    gravar_estado(db, CHAVE_CONFIG, "{}")


# ---------------------------------------------------------------- falar com o Inter

class _Cliente:
    """httpx com o certificado do Inter (mTLS). Os arquivos do certificado existem só enquanto a conversa dura."""

    def __init__(self, config: dict, transporte: httpx.BaseTransport | None = None):
        self.config, self.transporte, self.pasta, self.http = config, transporte, None, None

    def __enter__(self):
        if self.transporte is not None:
            self.http = httpx.Client(base_url=BASE, timeout=TEMPO, transport=self.transporte)
            return self
        self.pasta = tempfile.mkdtemp(prefix="mvo-inter-")
        crt, key = os.path.join(self.pasta, "c.crt"), os.path.join(self.pasta, "c.key")
        with open(crt, "w", encoding="ascii") as f:
            f.write(self.config["certificado"])
        fd = os.open(key, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as f:
            f.write(decifrar(self.config["chave"]) or "")
        try:
            self.http = httpx.Client(base_url=BASE, timeout=TEMPO, cert=(crt, key))
        except Exception as falha:   # certificado e chave que não combinam
            self.__exit__(None, None, None)
            raise ErroBanco(f"O certificado e a chave do Inter não abriram ({falha.__class__.__name__}). "
                            "Baixe os dois de novo, da mesma integração.") from falha
        return self

    def __exit__(self, *_):
        if self.http is not None:
            self.http.close()
        if self.pasta:
            for nome in os.listdir(self.pasta):
                try:
                    os.remove(os.path.join(self.pasta, nome))
                except OSError:
                    pass
            try:
                os.rmdir(self.pasta)
            except OSError:
                pass

    def token(self) -> str:
        cid = self.config["client_id"]
        guardado = _tokens.get(cid)
        if guardado and guardado[1] > time.time() + 60:
            return guardado[0]
        r = self.http.post("/oauth/v2/token", data={
            "client_id": cid, "client_secret": decifrar(self.config["segredo"]) or "",
            "grant_type": "client_credentials", "scope": ESCOPO})
        if r.status_code in (400, 401, 403):
            raise ErroBanco("O Inter recusou o Client ID / Client Secret (ou a integração não tem “Consultar Pix”).")
        if r.status_code >= 300:
            raise ErroBanco(f"O Inter respondeu {r.status_code} ao pedir a autorização.")
        corpo = r.json()
        _tokens[cid] = (corpo["access_token"], time.time() + float(corpo.get("expires_in") or 3600))
        return corpo["access_token"]

    def get(self, caminho: str, params: dict | None = None) -> httpx.Response:
        cabecalhos = {"Authorization": "Bearer " + self.token()}
        if self.config["conta"]:
            cabecalhos["x-conta-corrente"] = self.config["conta"]
        r = self.http.get(caminho, params=params, headers=cabecalhos)
        if r.status_code == 401:   # o token venceu antes da hora
            _tokens.pop(self.config["client_id"], None)
            cabecalhos["Authorization"] = "Bearer " + self.token()
            r = self.http.get(caminho, params=params, headers=cabecalhos)
        return r


def _falar(db: Session, transporte, funcao):
    config = ler_config(db)
    try:
        with _Cliente(config, transporte or TRANSPORTE_TESTE) as cliente:
            return funcao(cliente)
    except ErroBanco:
        raise
    except httpx.HTTPError as falha:
        raise ErroBanco(f"Sem resposta do Inter ({falha.__class__.__name__}).") from falha
    except (ValueError, KeyError) as falha:
        raise ErroBanco("O Inter respondeu algo inesperado.") from falha


def testar(db: Session, transporte: httpx.BaseTransport | None = None) -> str:
    """Pede a autorização e a lista de Pix recebidos de ontem para hoje. Devolve o texto para o Administrador."""
    if not configurado(db):
        raise ErroBanco("Preencha o Client ID, o Client Secret, o certificado e a chave.")
    hoje = datetime.now()

    def fazer(cliente: _Cliente) -> str:
        r = cliente.get("/pix/v2/pix", {"inicio": _iso(hoje - timedelta(days=1)), "fim": _iso(hoje)})
        if r.status_code >= 300:
            raise ErroBanco(f"O Inter respondeu {r.status_code} ao listar os Pix ({_erro_de(r)}).")
        quantos = len(r.json().get("pix") or [])
        return f"Conectado ao Inter: {quantos} Pix recebido{'s' if quantos != 1 else ''} desde ontem."

    try:
        texto = _falar(db, transporte, fazer)
    except ErroBanco as erro:
        _gravar_teste(db, f"Falhou: {erro}")
        raise
    _gravar_teste(db, texto)
    return texto


def _gravar_teste(db: Session, texto: str) -> None:
    c = ler_config(db)
    c["testado_em"], c["teste"] = datetime.now().strftime("%d/%m/%Y %H:%M"), texto[:300]
    gravar_estado(db, CHAVE_CONFIG, json.dumps(c, ensure_ascii=False))


def _iso(momento: datetime) -> str:
    return momento.strftime("%Y-%m-%dT%H:%M:%SZ")


def _erro_de(r: httpx.Response) -> str:
    try:
        corpo = r.json()
        return str(corpo.get("detail") or corpo.get("title") or corpo.get("message") or "")[:160] or "sem detalhe"
    except ValueError:
        return "sem detalhe"


def _valor(v) -> float | None:
    try:
        return round(float(str(v).replace(",", ".")), 2)
    except (TypeError, ValueError):
        return None


def _liso(texto: str | None) -> str:
    texto = unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z]", "", texto)


def _e2e(texto: str | None) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", texto or "").upper()


# ---------------------------------------------------------------- conferir um comprovante

def deve_conferir(db: Session, lido: dict, conta: str | None) -> bool:
    """Confere no Inter quando ele está ligado e o comprovante é da conta do Inter (ou de nenhuma conta conhecida:
    aí o banco tira a dúvida). Comprovante de OUTRA conta de recebimento cadastrada não é perguntado ao Inter."""
    if not configurado(db):
        return False
    if conta is None:
        return True
    alvo = ler_config(db)["recebedor"]
    if alvo:
        return conta == alvo
    from . import cobrancas as cb   # sem conta marcada: as contas que não dizem ser de outro banco
    r = next((r for r in cb.ler_config(db)["recebedores"] if r.nome == conta), None)
    return r is None or not _liso(r.banco) or "inter" in _liso(r.banco)


def conferir(db: Session, e2e: str | None, valor: float | None, dia: date | None,
             transporte: httpx.BaseTransport | None = None) -> Conferencia:
    """Procura o Pix no Inter pelo identificador; se não achar direto, procura na lista do dia (o identificador lido
    pela IA pode ter vindo com espaço ou traço)."""
    if not configurado(db):
        return Conferencia("sem_banco")
    alvo = _e2e(e2e)
    if not re.fullmatch(r"[A-Z][A-Z0-9]{31}", alvo):
        return Conferencia("erro", "O identificador do Pix lido no comprovante não está completo (são 32 letras e "
                                   "números, começando com E): não deu para perguntar ao banco.")

    def achar(cliente: _Cliente) -> dict | None:
        r = cliente.get(f"/pix/v2/pix/{alvo}")
        if r.status_code == 200:
            return r.json()
        if r.status_code not in (404, 400):
            raise ErroBanco(f"O Inter respondeu {r.status_code} ({_erro_de(r)}).")
        if dia is None:
            return None
        inicio = datetime.combine(dia - timedelta(days=1), datetime.min.time())
        fim = datetime.combine(dia + timedelta(days=1), datetime.max.time().replace(microsecond=0))
        r = cliente.get("/pix/v2/pix", {"inicio": _iso(inicio), "fim": _iso(fim), "paginacao.itensPorPagina": 1000})
        if r.status_code >= 300:
            raise ErroBanco(f"O Inter respondeu {r.status_code} ao listar os Pix ({_erro_de(r)}).")
        for pix in r.json().get("pix") or []:
            if _e2e(pix.get("endToEndId")) == alvo:
                return pix
        return None

    try:
        pix = _falar(db, transporte, achar)
    except ErroBanco as erro:
        return Conferencia("erro", f"Não deu para conferir no banco agora: {erro}")
    if pix is None:
        return Conferencia("nao_encontrado", f"O Banco Inter NÃO encontrou este Pix (ID {alvo}) na conta da agência. "
                                             "Pode ser comprovante falso, Pix devolvido ou pagamento para outra conta: "
                                             "confira no extrato antes de confirmar.")
    recebido = _valor(pix.get("valor"))
    pagador = (pix.get("pagador") or {}).get("nome") if isinstance(pix.get("pagador"), dict) else None
    horario = str(pix.get("horario") or "")[:25] or None
    devolvido = sum(_valor(d.get("valor")) or 0 for d in (pix.get("devolucoes") or [])
                    if str(d.get("status") or "").upper() in ("DEVOLVIDO", "EM_PROCESSAMENTO"))
    if devolvido >= 0.01:
        return Conferencia("divergente", f"O Pix entrou no Inter, mas R$ {devolvido:.2f} foram devolvidos ao pagador.",
                           recebido, horario, pagador)
    if valor and recebido is not None and abs(recebido - valor) >= 0.01:
        return Conferencia("divergente", f"O Pix existe no Inter, mas de R$ {recebido:.2f}, não de R$ {valor:.2f} como "
                                         "diz o comprovante: confira (o comprovante pode ter sido alterado).",
                           recebido, horario, pagador)
    return Conferencia("confirmado", "Confirmado no Banco Inter: o Pix entrou na conta da agência"
                       + (f" (R$ {recebido:.2f}" + (f", {_quando(horario)}" if horario else "") + ")" if recebido else "")
                       + ".", recebido, horario, pagador)


def _quando(horario: str) -> str:
    try:
        momento = datetime.fromisoformat(horario.replace("Z", "+00:00"))
        if momento.tzinfo is not None:
            from zoneinfo import ZoneInfo
            momento = momento.astimezone(ZoneInfo("America/Sao_Paulo"))
        return momento.strftime("%d/%m/%Y %H:%M")
    except ValueError:
        return horario
