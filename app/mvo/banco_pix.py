"""Conferir no banco se o Pix do comprovante caiu mesmo na conta da agência (API Pix do Banco Inter e da Stone).

O comprovante é só uma imagem: o que dá para saber de verdade é se o dinheiro ENTROU na conta da agência. A IA lê o
identificador do Pix (E2E, "E" + 31 letras e números) e o MVO pergunta ao banco da conta: este Pix entrou? de quanto?
- confirmado: o banco achou o Pix com o mesmo valor → a baixa fica "conferida no extrato" pelo banco;
- nao_encontrado / divergente: vira pendência e uma pessoa confere (pode ser comprovante falso);
- erro: o banco não respondeu → pendência "não deu para conferir agora";
- sem banco ligado, ou comprovante de uma conta de outro banco → nada muda.

Qual banco é perguntado: a conta de recebimento reconhecida no comprovante decide (a conta escolhida na configuração
do banco, ou o campo "Banco" da conta). Comprovante sem conta reconhecida: pergunta aos bancos ligados.

Inter (conta PJ): Internet Banking → Soluções para sua empresa → Nova integração → "Consultar Pix" (pix.read) →
certificado (.crt) + chave (.key) + Client ID + Client Secret. Autorização OAuth com certificado (mTLS).
Stone (conta PJ): não há portal para criar a aplicação. Pede-se ao time da Stone a "integração com a API Open Banking
(Stone Banking API)"; eles mandam um formulário que pede a chave PÚBLICA (o MVO gera aqui, RSA 4096), a URI de
redirect e a URI de webhooks, e devolvem o Client ID por e-mail (docs.openbank.stone.com.br, guias "Token de acesso" e
"Consentimento", lidas em 22/12/2026). Depois o dono da conta autoriza a aplicação pelo link de consentimento (vale
2 h). Autorização: JWT assinado com a chave privada (RS256, client_assertion), realm "stone_bank".
Stone pelo arquivo do dia ("stone_arquivo", app/mvo/stone_arquivo.py): chave da API de Conciliação do Portal Stone;
a confirmação chega na manhã seguinte (até lá o comprovante fica "aguardando").
"""
from __future__ import annotations

import base64
import json
import os
import re
import tempfile
import time
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import httpx
from sqlalchemy.orm import Session

from ..cripto import cifrar, decifrar
from ..servicos import gravar_estado, ler_estado

TEMPO = 20.0
TRANSPORTE_TESTE: httpx.BaseTransport | None = None   # os testes trocam por um banco de mentira
_tokens: dict[str, tuple[str, float]] = {}            # banco:client_id → (token, vale até)

INTER_BASE = "https://cdpj.partners.bancointer.com.br"
STONE_BASE = "https://api.openbank.stone.com.br"
STONE_TOKEN = "https://accounts.openbank.stone.com.br/auth/realms/stone_bank/protocol/openid-connect/token"
STONE_AUD = "https://accounts.openbank.stone.com.br/auth/realms/stone_bank"
STONE_CONSENTIMENTO = "https://conta.stone.com.br/consentimento"
STONE_AUD_CONSENTIMENTO = "accounts-hubid@openbank.stone.com.br"
STONE_BITS = 4096       # a documentação da Stone manda gerar a chave com 4096 bits
STONE_REDIRECT = "/cobrancas/recebimento/stone/consentimento"   # a "URI de redirect" do formulário da Stone
STONE_WEBHOOK = "/api/stone/openbank/aviso"                     # a "URI de webhooks" do formulário

BANCOS = {"inter": "Banco Inter", "stone": "Stone", "stone_arquivo": "Stone"}
CAMPOS = {"inter": ("client_id", "segredo", "certificado", "chave", "conta", "recebedor", "testado_em", "teste",
                    "escopos"),
          "stone": ("client_id", "chave", "publica", "conta", "recebedor", "testado_em", "teste", "consentimento",
                    "contas")}
# O que a integração do Inter pode ter (23/12: o dono criou a dele só com o extrato). O teste descobre quais valem.
INTER_PIX, INTER_EXTRATO = "pix.read", "extrato.read"
INTER_JANELA = 89          # o extrato do Inter aceita até 90 dias por consulta
INTER_PAGINA = 2000        # lançamentos por página (o Inter deixa 10 consultas por minuto)
AVISO_FALSO = ("Pode ser comprovante falso, Pix devolvido ou pagamento para outra conta: confira no extrato antes de "
               "confirmar.")


class ErroBanco(Exception):
    pass


class RecusaInter(ErroBanco):
    """O Inter não deu a autorização para uma permissão (escopo). Guarda o que ele respondeu, para o teste dizer se o
    problema é a credencial ou só a permissão que a integração não tem."""

    def __init__(self, escopo: str, status: int, detalhe: str):
        self.escopo, self.status, self.detalhe = escopo, status, detalhe
        resposta = f"resposta {status}" + (f": “{detalhe}”" if detalhe else "")
        super().__init__(f"Banco Inter recusou a autorização ({resposta}). Confira o Client ID e o Client Secret, se o "
                         "certificado e a chave são desta mesma integração e se ela tem a permissão “Consultar extrato "
                         "e saldo” ou a de consultar Pix.")


@dataclass
class Conferencia:
    situacao: str            # confirmado | nao_encontrado | divergente | aguardando | erro | sem_banco
    texto: str = ""
    valor: float | None = None
    horario: str | None = None
    pagador: str | None = None
    banco: str = ""          # inter | stone | stone_arquivo
    id_banco: str | None = None   # o identificador como o banco tem, quando o lido no comprovante veio com letra trocada

    @property
    def confirmado(self) -> bool:
        return self.situacao == "confirmado"

    @property
    def nome_banco(self) -> str:
        return BANCOS.get(self.banco, "banco")


# ---------------------------------------------------------------- configuração

def _chave_config(qual: str) -> str:
    return f"financeiro:banco_{qual}"


def ler_config(db: Session, qual: str = "inter") -> dict:
    if qual == "stone_arquivo":
        from . import stone_arquivo
        return stone_arquivo.ler_config(db)
    try:
        bruto = json.loads(ler_estado(db, _chave_config(qual)) or "{}")
    except ValueError:
        bruto = {}
    return {k: str(bruto.get(k) or "") for k in CAMPOS[qual]}


def configurado(db: Session, qual: str | None = None) -> bool:
    if qual is None:
        return any(configurado(db, q) for q in BANCOS)
    if qual == "stone_arquivo":
        from . import stone_arquivo
        return stone_arquivo.configurado(db)
    c = ler_config(db, qual)
    if qual == "inter":
        return bool(c["client_id"] and c["segredo"] and c["certificado"] and c["chave"])
    return bool(c["client_id"] and c["chave"] and c["conta"])


def _esquecer_tokens(qual: str, client_id: str) -> None:
    for chave in [k for k in _tokens if k == f"{qual}:{client_id}" or k.startswith(f"{qual}:{client_id}:")]:
        _tokens.pop(chave, None)


def escopos_inter(db: Session) -> list[str]:
    """As permissões que a integração do Inter mostrou ter no último teste. Nunca testada nesta versão: a de Pix."""
    return [e for e in ler_config(db, "inter")["escopos"].split(",") if e] or [INTER_PIX]


def inter_tem_extrato(db: Session) -> bool:
    return configurado(db, "inter") and INTER_EXTRATO in escopos_inter(db)


def ligados(db: Session) -> list[str]:
    return [q for q in BANCOS if configurado(db, q)]


def _pem(texto: str, tipo: str, o_que: str) -> str:
    texto = (texto or "").replace("\r\n", "\n").strip()
    if not texto:
        return ""
    if "-----BEGIN" not in texto or tipo not in texto:
        raise ErroBanco(f"O arquivo {o_que} não parece o que o banco entrega. Baixe de novo.")
    return texto + "\n"


def _salvar(db: Session, qual: str, novo: dict, atual: dict) -> None:
    if (novo["client_id"], novo.get("certificado"), novo["chave"]) != (atual["client_id"], atual.get("certificado"),
                                                                       atual["chave"]):
        novo["testado_em"], novo["teste"] = "", ""
    _esquecer_tokens(qual, atual["client_id"])
    gravar_estado(db, _chave_config(qual), json.dumps(novo, ensure_ascii=False))


def gravar_config(db: Session, client_id: str, segredo: str, certificado: str, chave: str, conta: str,
                  recebedor: str) -> None:
    """Inter: guarda as credenciais (segredo e chave cifrados). Campo vazio = mantém o que já estava."""
    atual = ler_config(db, "inter")
    novo = dict(atual)
    if client_id.strip():
        novo["client_id"] = client_id.strip()[:120]
    if segredo.strip():
        novo["segredo"] = cifrar(segredo.strip()[:200])
    if certificado.strip():
        novo["certificado"] = _pem(certificado, "CERTIFICATE", "do certificado (.crt)")
    if chave.strip():
        novo["chave"] = cifrar(_pem(chave, "PRIVATE KEY", "da chave (.key)"))
    novo["conta"] = re.sub(r"\D", "", conta or "")[:20]
    novo["recebedor"] = (recebedor or "").strip()[:80]
    _salvar(db, "inter", novo, atual)


def gravar_config_stone(db: Session, client_id: str, conta: str, recebedor: str) -> None:
    """Stone: o Client ID que a Stone deu e o ID da conta (account_id). A chave é gerada por `gerar_chave_stone`."""
    atual = ler_config(db, "stone")
    novo = dict(atual)
    if client_id.strip():
        novo["client_id"] = client_id.strip()[:120]
    if conta.strip():
        novo["conta"] = re.sub(r"[^A-Za-z0-9-]", "", conta)[:60]
    novo["recebedor"] = (recebedor or "").strip()[:80]
    _salvar(db, "stone", novo, atual)


def gerar_chave_stone(db: Session) -> str:
    """Gera o par de chaves RSA da aplicação na Stone: a privada fica cifrada aqui, a pública (devolvida) vai para o
    portal da Stone."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    privada = rsa.generate_private_key(public_exponent=65537, key_size=STONE_BITS)
    pem_privada = privada.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                        serialization.NoEncryption()).decode()
    pem_publica = privada.public_key().public_bytes(serialization.Encoding.PEM,
                                                    serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    atual = ler_config(db, "stone")
    novo = dict(atual, chave=cifrar(pem_privada), publica=pem_publica)
    _salvar(db, "stone", novo, atual)
    return pem_publica


def link_consentimento_stone(db: Session, site: str) -> str:
    """O endereço em que o dono da conta Stone autoriza a aplicação do MVO (vale 2 horas). `site` é o endereço do
    MVO: a volta tem de ser a mesma "URI de redirect" informada à Stone no formulário."""
    from urllib.parse import urlencode

    c = ler_config(db, "stone")
    if not (c["client_id"] and c["chave"]):
        raise ErroBanco("Antes do consentimento, gere a chave e salve o Client ID que a Stone mandou.")
    agora = int(time.time())
    corpo = {"type": "consent", "client_id": c["client_id"], "iss": c["client_id"],
             "redirect_uri": site.rstrip("/") + STONE_REDIRECT, "session_metadata": {"origem": "mvo"},
             "iat": agora, "nbf": agora, "exp": agora + 2 * 3600 - 60, "jti": uuid.uuid4().hex,
             "aud": STONE_AUD_CONSENTIMENTO}
    jwt = _jwt_stone(c["client_id"], decifrar(c["chave"]) or "", corpo)
    return STONE_CONSENTIMENTO + "?" + urlencode({"type": "consent", "client_id": c["client_id"], "jwt": jwt})


RESULTADOS_CONSENTIMENTO = {"approved": "aprovado", "already_granted": "já estava aprovado", "ignored": "recusado"}


def gravar_consentimento_stone(db: Session, resultado: str, recurso: str = "") -> str:
    """Guarda como voltou o consentimento (aprovado, recusado…) e devolve o texto para o Administrador."""
    nome = RESULTADOS_CONSENTIMENTO.get(resultado)
    if nome is None:
        raise ErroBanco("A Stone voltou sem dizer o resultado do consentimento. Tente de novo pelo botão.")
    c = ler_config(db, "stone")
    recurso = re.sub(r"[^A-Za-z0-9:_-]", "", recurso or "")[:80]
    c["consentimento"] = f"{nome} em {datetime.now():%d/%m/%Y %H:%M}" + (f" (recurso {recurso})" if recurso else "")
    gravar_estado(db, _chave_config("stone"), json.dumps(c, ensure_ascii=False))
    return c["consentimento"]


def contas_stone(db: Session, transporte: httpx.BaseTransport | None = None) -> list[dict]:
    """As contas que a aplicação do MVO pode ver na Stone (depois do consentimento), para o Administrador escolher o
    ID da conta sem precisar pedir à Stone. Guarda a lista para a tela."""
    c = ler_config(db, "stone")
    if not (c["client_id"] and c["chave"]):
        raise ErroBanco("Gere a chave e salve o Client ID que a Stone mandou.")

    def fazer(cliente: _Cliente) -> list[dict]:
        r = cliente.get("/api/v1/accounts")
        if r.status_code >= 300:
            raise ErroBanco(f"A Stone respondeu {r.status_code} ao listar as contas ({_erro_de(r)}). Se o consentimento "
                            "ainda não foi dado, faça primeiro o consentimento.")
        dados = r.json()
        lista = dados if isinstance(dados, list) else (dados.get("data") or dados.get("accounts") or [])
        saida = []
        for a in lista if isinstance(lista, list) else []:
            if isinstance(a, dict) and a.get("id"):
                saida.append({"id": str(a["id"])[:60], "nome": str(a.get("owner_name") or a.get("name") or "")[:80],
                              "numero": " ".join(str(x) for x in (a.get("branch_code"), a.get("account_code")) if x)[:30]})
        return saida

    contas = _falar(db, "stone", transporte, fazer)
    c = ler_config(db, "stone")
    c["contas"] = json.dumps(contas, ensure_ascii=False)
    gravar_estado(db, _chave_config("stone"), json.dumps(c, ensure_ascii=False))
    return contas


def contas_guardadas_stone(db: Session) -> list[dict]:
    try:
        lista = json.loads(ler_config(db, "stone")["contas"] or "[]")
    except ValueError:
        return []
    return [c for c in lista if isinstance(c, dict) and c.get("id")] if isinstance(lista, list) else []


def desligar(db: Session, qual: str = "inter") -> None:
    if qual == "stone_arquivo":
        from . import stone_arquivo
        return stone_arquivo.desligar(db)
    _esquecer_tokens(qual, ler_config(db, qual)["client_id"])
    gravar_estado(db, _chave_config(qual), "{}")


# ---------------------------------------------------------------- falar com os bancos

def _b64(dados: bytes) -> str:
    return base64.urlsafe_b64encode(dados).rstrip(b"=").decode()


def _jwt_stone(client_id: str, pem_privada: str, corpo: dict | None = None) -> str:
    """O JWT assinado com a chave do MVO: o da autorização (padrão) ou outro corpo (o do link de consentimento)."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    agora = int(time.time())
    cabeca = {"alg": "RS256", "typ": "JWT"}
    corpo = corpo or {"exp": agora + 900, "nbf": agora, "iat": agora, "aud": STONE_AUD, "realm": "stone_bank",
                      "sub": client_id, "clientId": client_id, "iss": client_id, "jti": uuid.uuid4().hex}
    assinar = (_b64(json.dumps(cabeca, separators=(",", ":")).encode()) + "."
               + _b64(json.dumps(corpo, separators=(",", ":")).encode()))
    try:
        chave = serialization.load_pem_private_key(pem_privada.encode(), password=None)
    except (ValueError, TypeError) as falha:
        raise ErroBanco("A chave da Stone guardada no MVO não abriu: gere outra e mande a nova para a Stone.") from falha
    return assinar + "." + _b64(chave.sign(assinar.encode(), padding.PKCS1v15(), hashes.SHA256()))


class _Cliente:
    """httpx para um banco. No Inter, com o certificado (mTLS): os arquivos existem só enquanto a conversa dura."""

    def __init__(self, qual: str, config: dict, transporte: httpx.BaseTransport | None = None):
        self.qual, self.config, self.transporte, self.pasta, self.http = qual, config, transporte, None, None

    def __enter__(self):
        base = INTER_BASE if self.qual == "inter" else STONE_BASE
        if self.transporte is not None or self.qual == "stone":
            self.http = httpx.Client(base_url=base, timeout=TEMPO, transport=self.transporte)
            return self
        self.pasta = tempfile.mkdtemp(prefix="mvo-inter-")
        crt, key = os.path.join(self.pasta, "c.crt"), os.path.join(self.pasta, "c.key")
        with open(crt, "w", encoding="ascii") as f:
            f.write(self.config["certificado"])
        fd = os.open(key, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as f:
            f.write(decifrar(self.config["chave"]) or "")
        try:
            self.http = httpx.Client(base_url=base, timeout=TEMPO, cert=(crt, key))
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

    def token(self, escopo: str = INTER_PIX) -> str:
        cid = self.config["client_id"]
        onde = f"{self.qual}:{cid}:{escopo}" if self.qual == "inter" else f"{self.qual}:{cid}"
        guardado = _tokens.get(onde)
        if guardado and guardado[1] > time.time() + 60:
            return guardado[0]
        if self.qual == "inter":
            segredo = decifrar(self.config["segredo"]) or ""
            r = self.http.post("/oauth/v2/token", data={
                "client_id": cid, "client_secret": segredo, "grant_type": "client_credentials", "scope": escopo})
            if r.status_code in (400, 401, 403):
                raise RecusaInter(escopo, r.status_code, _detalhe_recusa(r, cid, segredo))
            if r.status_code == 429:
                raise ErroBanco("O Inter só deixa pedir a autorização 5 vezes por minuto: espere um minuto e tente de novo.")
        else:
            r = self.http.post(STONE_TOKEN, data={
                "client_id": cid, "grant_type": "client_credentials",
                "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
                "client_assertion": _jwt_stone(cid, decifrar(self.config["chave"]) or "")})
        nome = BANCOS[self.qual]
        if r.status_code in (400, 401, 403):
            raise ErroBanco(f"{nome} recusou a autorização: confira o Client ID"
                            + (" e o Client Secret (e se a integração tem “Consultar Pix”)." if self.qual == "inter"
                               else " e se a chave pública que a Stone cadastrou é a que está nesta tela."))
        if r.status_code >= 300:
            raise ErroBanco(f"{nome} respondeu {r.status_code} ao pedir a autorização.")
        corpo = r.json()
        _tokens[onde] = (corpo["access_token"], time.time() + float(corpo.get("expires_in") or 900))
        return corpo["access_token"]

    def get(self, caminho: str, params: dict | None = None, escopo: str = INTER_PIX) -> httpx.Response:
        def cabecalhos() -> dict:
            c = {"Authorization": "Bearer " + self.token(escopo)}
            if self.qual == "inter" and self.config["conta"]:
                c["x-conta-corrente"] = self.config["conta"]
            if self.qual == "stone" and self.config["conta"]:
                c["x-stone-account-id"] = self.config["conta"]
            return c

        r = self.http.get(caminho, params=params, headers=cabecalhos())
        if r.status_code == 401:   # o token venceu antes da hora
            _esquecer_tokens(self.qual, self.config["client_id"])
            r = self.http.get(caminho, params=params, headers=cabecalhos())
        return r


def _falar(db: Session, qual: str, transporte, funcao):
    try:
        with _Cliente(qual, ler_config(db, qual), transporte or TRANSPORTE_TESTE) as cliente:
            return funcao(cliente)
    except ErroBanco:
        raise
    except httpx.HTTPError as falha:
        raise ErroBanco(f"Sem resposta do {BANCOS[qual]} ({falha.__class__.__name__}).") from falha
    except (ValueError, KeyError, TypeError) as falha:
        raise ErroBanco(f"{BANCOS[qual]} respondeu algo inesperado.") from falha


def testar(db: Session, qual: str = "inter", transporte: httpx.BaseTransport | None = None) -> str:
    """Pede a autorização e uma consulta simples. Devolve o texto para o Administrador (e guarda o resultado)."""
    if not configurado(db, qual):
        raise ErroBanco("Preencha o Client ID, o Client Secret, o certificado e a chave." if qual == "inter" else
                        "Gere a chave, mande a pública para a Stone e preencha o Client ID e o ID da conta.")
    hoje = datetime.now()

    escopos: list[str] = []

    def fazer(cliente: _Cliente) -> str:
        if qual == "inter":
            return _testar_inter(cliente, hoje, escopos)
        r = cliente.get(f"/api/v1/accounts/{cliente.config['conta']}")
        if r.status_code >= 300:
            raise ErroBanco(f"A Stone respondeu {r.status_code} ao abrir a conta ({_erro_de(r)}): confira o ID da conta.")
        return "Conectado à Stone: conta encontrada."

    try:
        texto = _falar(db, qual, transporte, fazer)
    except ErroBanco as erro:
        _gravar_teste(db, qual, f"Falhou: {erro}")
        raise
    _gravar_teste(db, qual, texto, escopos if qual == "inter" else None)
    return texto


def _gravar_teste(db: Session, qual: str, texto: str, escopos: list[str] | None = None) -> None:
    c = ler_config(db, qual)
    c["testado_em"], c["teste"] = datetime.now().strftime("%d/%m/%Y %H:%M"), texto[:300]
    if escopos is not None:
        c["escopos"] = ",".join(escopos)
    gravar_estado(db, _chave_config(qual), json.dumps(c, ensure_ascii=False))


def _iso(momento: datetime) -> str:
    return momento.strftime("%Y-%m-%dT%H:%M:%SZ")


def _testar_inter(cliente: _Cliente, hoje: datetime, escopos: list[str]) -> str:
    """Tenta as duas permissões que o MVO sabe usar (Pix e extrato) e diz quais a integração tem. Basta uma."""
    pix = entradas = None
    recusas: list[ErroBanco] = []
    try:
        r = cliente.get("/pix/v2/pix", {"inicio": _iso(hoje - timedelta(days=1)), "fim": _iso(hoje)})
        if r.status_code >= 300:
            raise ErroBanco(f"O Inter respondeu {r.status_code} ao listar os Pix ({_erro_de(r)}).")
        pix = len(r.json().get("pix") or [])
        escopos.append(INTER_PIX)
    except ErroBanco as erro:
        recusas.append(erro)
    try:
        entradas = len(_extrato_inter(cliente, hoje.date() - timedelta(days=1), hoje.date()))
        escopos.append(INTER_EXTRATO)
    except ErroBanco as erro:
        recusas.append(erro)
    if not escopos:   # nenhuma das duas: o erro que não é de autorização diz mais do que a recusa
        raise next((e for e in recusas if not isinstance(e, RecusaInter)), recusas[0])
    s = lambda n: "s" if n != 1 else ""   # noqa: E731
    if pix is None:
        return (f"Conectado ao Inter pelo extrato: {entradas} entrada{s(entradas)} desde ontem. Esta integração não tem "
                "a permissão de Pix, então os comprovantes são conferidos pelo extrato.")
    texto = f"Conectado ao Inter: {pix} Pix recebido{s(pix)} desde ontem"
    return texto + (f" e o extrato liberado ({entradas} entrada{s(entradas)} desde ontem)." if entradas is not None else ".")


def _detalhe_recusa(r: httpx.Response, *esconder: str) -> str:
    """O que o banco respondeu ao recusar, curto e sem as credenciais (se ele as repetir)."""
    try:
        corpo = r.json()
        texto = " · ".join(str(corpo[k]) for k in ("error", "error_description", "title", "detail", "message")
                           if isinstance(corpo, dict) and corpo.get(k))
    except ValueError:
        texto = r.text or ""
    texto = re.sub(r"<[^>]+>", " ", texto)
    for segredo in esconder:
        if segredo and len(segredo) >= 6:
            texto = texto.replace(segredo, "…")
    return " ".join(texto.split())[:140]


def _dia_inter(texto) -> date | None:
    texto = str(texto or "")[:10]
    for formato in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(texto, formato).date()
        except ValueError:
            continue
    return None


def _extrato_inter(cliente: _Cliente, inicio: date, fim: date, operacao: str | None = "C") -> list[dict]:
    """Os lançamentos do extrato enriquecido do Inter entre dois dias (até 90 por consulta), como vêm. `operacao`:
    "C" só as entradas, "D" só as saídas, None tudo."""
    saida, pagina = [], 0
    while pagina < 40:
        params = {"dataInicio": inicio.isoformat(), "dataFim": fim.isoformat(), "pagina": pagina,
                  "tamanhoPagina": INTER_PAGINA}
        if operacao:
            params["tipoOperacao"] = operacao
        r = cliente.get("/banking/v2/extrato/completo", params, escopo=INTER_EXTRATO)
        if r.status_code == 429:
            raise ErroBanco("O Inter só deixa 10 consultas de extrato por minuto: espere um minuto e tente de novo.")
        if r.status_code >= 300:
            raise ErroBanco(f"O Inter respondeu {r.status_code} ao abrir o extrato ({_erro_de(r)}).")
        corpo = r.json()
        itens = corpo.get("transacoes") or []
        saida += [t for t in itens if isinstance(t, dict)
                  and (not operacao or str(t.get("tipoOperacao") or operacao).upper() == operacao)]
        if corpo.get("ultimaPagina", True) or not itens or pagina + 1 >= int(corpo.get("totalPaginas") or 1):
            break
        pagina += 1
    return saida


def _entrada_inter(t: dict) -> dict | None:
    """Uma entrada do extrato do Inter no formato da Conferência do ano (o mesmo do OFX)."""
    d = t.get("detalhes") if isinstance(t.get("detalhes"), dict) else {}
    dia, valor = _dia_inter(t.get("dataTransacao") or t.get("dataInclusao")), _valor(t.get("valor"))
    if dia is None or valor is None or abs(valor) < 0.01:
        return None
    valor = abs(valor)
    nome = str(d.get("nomePagador") or d.get("nomeEmpresaPagador") or d.get("nomeEmitente") or t.get("titulo") or "")
    documento = re.sub(r"\D", "", str(d.get("cpfCnpjPagador") or ""))
    partes = [str(t.get("titulo") or ""), str(t.get("descricao") or ""), str(d.get("descricaoPix") or ""),
              f"doc {documento}" if len(documento) in (11, 14) else "",
              f"E2E {_e2e(d.get('endToEndId'))}" if d.get("endToEndId") else ""]
    memo = " · ".join(dict.fromkeys(p.strip() for p in partes if p and p.strip()))
    fitid = str(t.get("idTransacao") or "").strip()
    if not fitid:   # sem identificador: o próprio lançamento vira a identidade
        import hashlib
        fitid = "h:" + hashlib.sha1(f"{dia}|{valor}|{nome}|{memo}|{t.get('dataInclusao')}".encode()).hexdigest()[:20]
    return {"fitid": fitid[:120], "data": dia, "valor": valor, "tipo": str(t.get("tipoTransacao") or "")[:20] or None,
            "nome": nome.strip()[:200] or None, "memo": memo[:400] or None}


def extrato_inter(db: Session, inicio: date, fim: date, transporte: httpx.BaseTransport | None = None) -> list[dict]:
    """As entradas da conta do Inter entre dois dias (no máximo 90), prontas para a Conferência do ano."""
    if not configurado(db, "inter"):
        raise ErroBanco("O Banco Inter não está ligado (Cobranças → Recebimento).")
    if (fim - inicio).days > INTER_JANELA:
        raise ErroBanco("O extrato do Inter vem de 90 em 90 dias.")
    brutas = _falar(db, "inter", transporte, lambda cliente: _extrato_inter(cliente, inicio, fim))
    return [e for e in (_entrada_inter(t) for t in brutas) if e]


def _textos(valor):
    """Todos os textos de um lançamento, em qualquer profundidade (o identificador do Pix pode vir em mais de um campo)."""
    if isinstance(valor, dict):
        for v in valor.values():
            yield from _textos(v)
    elif isinstance(valor, list):
        for v in valor:
            yield from _textos(v)
    elif isinstance(valor, str):
        yield valor


def _e2e_do_lancamento(t: dict) -> str:
    d = t.get("detalhes") if isinstance(t.get("detalhes"), dict) else {}
    direto = re.sub(r"[^A-Za-z0-9]", "", str(d.get("endToEndId") or ""))   # como o banco escreve (maiúsculas e minúsculas)
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9]{31}", direto):
        return direto
    for texto in _textos(t):
        achado = re.search(r"\b[ED]\d{8}\d{12}[A-Za-z0-9]{11}\b", texto)
        if achado:
            return achado.group(0)
    return ""


def _hora_inter(t: dict) -> str:
    achado = re.search(r"[T ](\d{2}:\d{2})", str(t.get("dataInclusao") or ""))
    return achado.group(1) if achado else ""


_extratos: dict[tuple, tuple[float, list[dict]]] = {}   # (client_id, início, fim) → (quando, movimentos), por 1 minuto


def movimentos_inter(db: Session, inicio: date, fim: date, transporte: httpx.BaseTransport | None = None,
                     novo: bool = False) -> list[dict]:
    """O extrato da conta do Inter entre dois dias (até 90), entradas e saídas, do mais novo para o mais antigo. É o
    que a tela "Extrato do Inter" mostra. Guardado por 1 minuto, para a tela não gastar as 10 consultas por minuto."""
    if not configurado(db, "inter"):
        raise ErroBanco("O Banco Inter não está ligado (Cobranças → Contas de recebimento).")
    if INTER_EXTRATO not in escopos_inter(db):
        raise ErroBanco("A integração do Inter não tem a permissão “Consultar extrato e saldo” (ou ainda não foi "
                        "testada): em Contas de recebimento, clique em Salvar e testar no quadro do Inter.")
    fim = min(fim, date.today())
    inicio = max(inicio, fim - timedelta(days=INTER_JANELA))
    chave = (ler_config(db, "inter")["client_id"], inicio, fim)
    guardado = _extratos.get(chave)
    if guardado and not novo and guardado[0] > time.time() - 60:
        return guardado[1]
    brutos = _falar(db, "inter", transporte, lambda cliente: _extrato_inter(cliente, inicio, fim, None))
    saida = []
    for t in brutos:
        d = t.get("detalhes") if isinstance(t.get("detalhes"), dict) else {}
        dia, valor = _dia_inter(t.get("dataTransacao") or t.get("dataInclusao")), _valor(t.get("valor"))
        if dia is None or valor is None:
            continue
        entrada = str(t.get("tipoOperacao") or "C").upper() == "C"
        nomes = ("nomePagador", "nomeEmpresaPagador", "nomeEmitente") if entrada else \
                ("nomeRecebedor", "nomeEmpresaRecebedor", "nomeFavorecido", "nomeBeneficiario")
        nome = next((str(d[k]).strip() for k in nomes if d.get(k)), "")
        saida.append({"dia": dia, "hora": _hora_inter(t), "entrada": entrada, "valor": abs(valor),
                      "tipo": str(t.get("tipoTransacao") or "").replace("_", " ").capitalize(),
                      "titulo": str(t.get("titulo") or "").strip(), "nome": nome[:120],
                      "descricao": str(t.get("descricao") or d.get("descricaoPix") or "").strip()[:200],
                      "e2e": _e2e_do_lancamento(t)})
    saida.sort(key=lambda m: (m["dia"], m["hora"]), reverse=True)
    if len(_extratos) > 20:
        _extratos.clear()
    _extratos[chave] = (time.time(), saida)
    return saida


def _feito_ha_pouco(alvo: str, minutos: int = 60) -> bool:
    """O identificador do Pix traz o dia e a hora (UTC) em que foi feito: diz se foi há menos de uma hora."""
    try:
        feito = datetime.strptime(alvo[9:21], "%Y%m%d%H%M")
    except ValueError:
        return False
    from datetime import timezone
    agora = datetime.now(timezone.utc).replace(tzinfo=None)
    return timedelta(minutes=-5) <= agora - feito <= timedelta(minutes=minutos)


def _erro_de(r: httpx.Response) -> str:
    try:
        corpo = r.json()
        return str(corpo.get("detail") or corpo.get("title") or corpo.get("message") or corpo.get("type") or "")[:160] \
            or "sem detalhe"
    except (ValueError, AttributeError):
        return "sem detalhe"


def _brl(v: float) -> str:
    return f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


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


# Letras que no comprovante são o mesmo desenho: l (ele minúsculo), I (i maiúsculo) e 1; O e 0. A IA que lê o print
# não tem como saber qual é. 23/12/2026: o Inter tinha o Pix, e o MVO não achou porque o ID lido trocava uma delas.
_PARECIDAS = str.maketrans({"l": "1", "I": "1", "O": "0"})


def _de_olho(texto: str | None) -> str:
    """O identificador com as letras de mesmo desenho igualadas (para comparar o lido com o do banco)."""
    return re.sub(r"[^A-Za-z0-9]", "", texto or "").translate(_PARECIDAS).upper()


def ids_iguais(lido: str | None, do_banco: str | None) -> bool:
    """O identificador lido no comprovante é o do banco, a menos de l/I/1 e O/0."""
    a, b = _de_olho(lido), _de_olho(do_banco)
    return bool(a) and a == b


def padrao_do_id(identificador: str) -> str:
    """Para procurar no banco de dados (LIKE, em maiúsculas) os identificadores que só diferem nas letras parecidas."""
    return re.sub(r"[IL1O0]", "_", _e2e(identificador))


def _dia_do_e2e(alvo: str) -> date | None:
    """O dia do Pix escrito no próprio identificador: E + banco do pagador (8) + AAAAMMDDHHMM em UTC + 11. Hora do
    Brasil (UTC-3)."""
    try:
        return (datetime.strptime(alvo[9:21], "%Y%m%d%H%M") - timedelta(hours=3)).date()
    except ValueError:
        return None


# ---------------------------------------------------------------- conferir um comprovante

def qual_conferir(db: Session, lido: dict, conta: str | None) -> list[str]:
    """Os bancos ligados a perguntar por este comprovante. A conta de recebimento reconhecida decide: a escolhida na
    configuração do banco, ou o banco escrito na conta. Sem conta reconhecida: todos os ligados (o banco tira a
    dúvida). Conta de um banco que não está ligado: nenhum."""
    bancos = ligados(db)
    if not bancos or conta is None:
        return bancos
    for q in bancos:
        if ler_config(db, q)["recebedor"] == conta:
            return [q]
    from . import cobrancas as cb
    r = next((r for r in cb.ler_config(db)["recebedores"] if r.nome == conta), None)
    escrito = _liso(r.banco) if r else ""
    livres = [q for q in bancos if not ler_config(db, q)["recebedor"]]
    if escrito:
        return [q for q in livres if q.split("_")[0] in escrito]
    return livres


def deve_conferir(db: Session, lido: dict, conta: str | None) -> bool:
    return bool(qual_conferir(db, lido, conta))


def conferir_em(db: Session, bancos: list[str], e2e: str | None, valor: float | None, dia: date | None) -> Conferencia:
    """Pergunta a cada banco da lista; vale o primeiro que achar o Pix. Ninguém achou: o pior resultado."""
    resultados = [conferir(db, e2e, valor, dia, qual=q) for q in bancos]
    for situacao in ("confirmado", "divergente", "aguardando", "nao_encontrado", "erro"):
        achados = [r for r in resultados if r.situacao == situacao]
        if not achados:
            continue
        if situacao == "nao_encontrado" and len(achados) > 1:
            nomes = " nem a ".join(BANCOS[r.banco] for r in achados)
            return Conferencia("nao_encontrado", f"Nem o {nomes} encontraram este Pix (ID {_e2e(e2e)}) na conta da "
                                                 f"agência. {AVISO_FALSO}", banco=achados[0].banco)
        return achados[0]
    return Conferencia("sem_banco")


def conferir(db: Session, e2e: str | None, valor: float | None, dia: date | None,
             transporte: httpx.BaseTransport | None = None, qual: str = "inter") -> Conferencia:
    """Procura o Pix no banco pelo identificador; se não achar direto, procura na lista (o identificador lido pela
    IA pode ter vindo com espaço ou traço)."""
    if not configurado(db, qual):
        return Conferencia("sem_banco", banco=qual)
    nome = BANCOS[qual]
    no = "na" if qual == "stone" else "no"
    alvo = _e2e(e2e)
    if not re.fullmatch(r"[A-Z][A-Z0-9]{31}", alvo):
        return Conferencia("erro", "O identificador do Pix lido no comprovante não está completo (são 32 letras e "
                                   "números, começando com E): não deu para perguntar ao banco.", banco=qual)
    if qual == "stone_arquivo":
        from . import stone_arquivo
        return stone_arquivo.conferir(db, alvo, valor, dia)
    dia_e2e = _dia_do_e2e(alvo)
    alvo_olho = _de_olho(e2e)

    def achar_no_extrato_inter(cliente: _Cliente) -> dict | None:
        # integração só com o extrato: o Pix é procurado, pelo identificador, nas entradas do dia (e dos vizinhos)
        hoje = date.today()
        dias = [d for d in (dia, dia_e2e) if d]
        if dias:   # o dia do comprovante e o do identificador, com um dia de folga para cada lado
            inicio, fim = min(min(dias), hoje) - timedelta(days=1), min(max(dias) + timedelta(days=1), hoje)
        else:
            inicio, fim = hoje - timedelta(days=7), hoje
        # Todas as entradas, não só as marcadas PIX, e o identificador em qualquer campo: 23/12/2026, Pix de outra
        # conta Inter não achado nem pela API Pix nem por detalhes.endToEndId das entradas "PIX".
        entradas = _extrato_inter(cliente, inicio, fim)
        pistas["olhadas"], pistas["parecidas"] = len(entradas), []
        for t in entradas:
            d = t.get("detalhes") if isinstance(t.get("detalhes"), dict) else {}
            tudo = json.dumps(t, ensure_ascii=False)
            if alvo in _e2e(tudo) or alvo_olho in _de_olho(tudo):
                return {"endToEndId": _e2e_do_lancamento(t) or alvo, "valor": t.get("valor"),
                        "horario": t.get("dataInclusao") or t.get("dataTransacao"),
                        "pagador": {"nome": d.get("nomePagador") or d.get("nomeEmpresaPagador") or d.get("nomeEmitente")}}
            recebido = _valor(t.get("valor"))
            if valor and recebido is not None and abs(abs(recebido) - valor) < 0.01:
                pistas["parecidas"].append(t)
        return None

    def achar_na_api_pix_inter(cliente: _Cliente) -> dict | None:
        r = cliente.get(f"/pix/v2/pix/{alvo}")
        if r.status_code == 200:
            return r.json()
        if r.status_code not in (404, 400):
            raise ErroBanco(f"O Inter respondeu {r.status_code} ({_erro_de(r)}).")
        base = dia or dia_e2e
        if base is None:
            return None
        inicio = datetime.combine(base - timedelta(days=1), datetime.min.time())
        fim = datetime.combine(base + timedelta(days=1), datetime.max.time().replace(microsecond=0))
        r = cliente.get("/pix/v2/pix", {"inicio": _iso(inicio), "fim": _iso(fim), "paginacao.itensPorPagina": 1000})
        if r.status_code >= 300:
            raise ErroBanco(f"O Inter respondeu {r.status_code} ao listar os Pix ({_erro_de(r)}).")
        for pix in r.json().get("pix") or []:
            if _e2e(pix.get("endToEndId")) == alvo or _de_olho(pix.get("endToEndId")) == alvo_olho:
                return pix
        return None

    def achar_inter(cliente: _Cliente) -> dict | None:
        # A API Pix do Inter nem sempre lista o Pix feito direto para a chave (sem cobrança): o extrato tem todos.
        # 23/12/2026: Pix de outra conta Inter, recebido na chave, "não encontrado" pela API Pix e presente no extrato.
        if INTER_PIX in escopos:
            achado = achar_na_api_pix_inter(cliente)
            if achado is not None or INTER_EXTRATO not in escopos:
                return achado
        return achar_no_extrato_inter(cliente)

    def achar_stone(cliente: _Cliente) -> dict | None:
        # API padrão do Pix (Bacen): GET /api/v1/pix/{e2e}, valor em reais (texto)
        r = cliente.get(f"/api/v1/pix/{alvo}")
        if r.status_code == 200:
            return r.json()
        if r.status_code not in (404, 400):
            raise ErroBanco(f"A Stone respondeu {r.status_code} ({_erro_de(r)}).")
        # API da Stone: os Pix da conta filtrados pelo identificador, valor em centavos
        r = cliente.get(f"/api/v1/pix/{cliente.config['conta']}/pix_payments", {"end_to_end_ids": alvo})
        if r.status_code == 404:
            return None
        if r.status_code >= 300:
            raise ErroBanco(f"A Stone respondeu {r.status_code} ao listar os Pix ({_erro_de(r)}).")
        corpo = r.json()
        itens = corpo.get("data") if isinstance(corpo, dict) else corpo
        for p in itens or []:
            if _e2e(p.get("end_to_end_id")) != alvo or "inbound" not in str(p.get("operation_type") or "inbound"):
                continue
            centavos = p.get("amount")
            return {"endToEndId": alvo, "valor": (centavos / 100) if isinstance(centavos, (int, float)) else None,
                    "horario": p.get("settled_at") or p.get("created_at"),
                    "pagador": {"nome": p["payer"].get("name")} if isinstance(p.get("payer"), dict) else None,
                    "devolvido": str(p.get("status") or "").upper() == "REFUNDED"}
        return None

    escopos = escopos_inter(db) if qual == "inter" else []
    pistas: dict = {}
    try:
        pix = _falar(db, qual, transporte, achar_inter if qual == "inter" else achar_stone)
    except ErroBanco as erro:
        return Conferencia("erro", f"Não deu para conferir no banco agora: {erro}", banco=qual)
    if pix is None:
        sem_extrato = (" Atenção: a integração do Inter não tem a permissão “Consultar extrato”, e a API Pix do Inter "
                       "não lista todo Pix recebido direto na chave. Ligue essa permissão na integração (Internet "
                       "Banking → Soluções para sua empresa) e clique em “Salvar e testar” no MVO."
                       if qual == "inter" and INTER_EXTRATO not in escopos else "")
        if pistas.get("parecidas"):
            def linha(t: dict) -> str:
                d = t.get("detalhes") if isinstance(t.get("detalhes"), dict) else {}
                quem = d.get("nomePagador") or d.get("nomeEmpresaPagador") or d.get("nomeEmitente") or t.get("descricao") or ""
                dia_t = _dia_inter(t.get("dataTransacao") or t.get("dataInclusao"))
                return (f"R$ {_brl(abs(_valor(t.get('valor')) or 0))} em {dia_t.strftime('%d/%m') if dia_t else '?'}"
                        + (f" de {str(quem).strip()[:60]}" if quem else "") + f" ({t.get('tipoTransacao') or 'entrada'})")
            achadas = pistas["parecidas"][:3]
            sem_extrato += (f" No extrato há {len(pistas['parecidas'])} entrada{'s' if len(pistas['parecidas']) > 1 else ''} "
                            f"com o mesmo valor, mas sem este ID: " + "; ".join(linha(t) for t in achadas)
                            + ". Se for a mesma, confirme à mão.")
        elif "olhadas" in pistas:
            sem_extrato += f" (Olhei {pistas['olhadas']} entrada{'s' if pistas['olhadas'] != 1 else ''} do extrato nesses dias.)"
        if "olhadas" in pistas and _feito_ha_pouco(alvo):
            sem_extrato += (" O Pix foi feito há menos de uma hora e o extrato do Inter pode demorar alguns minutos: o "
                            "MVO confere de novo sozinho a cada 15 minutos (ou clique em “Conferir no banco de novo”).")
        return Conferencia("nao_encontrado", f"{'A' if qual == 'stone' else 'O'} {nome} NÃO encontrou este Pix "
                                             f"(ID {alvo}) na conta da agência. {AVISO_FALSO}{sem_extrato}", banco=qual)
    recebido = _valor(pix.get("valor"))
    pagador = (pix.get("pagador") or {}).get("nome") if isinstance(pix.get("pagador"), dict) else None
    horario = str(pix.get("horario") or "")[:25] or None
    real = re.sub(r"[^A-Za-z0-9]", "", str(pix.get("endToEndId") or ""))
    id_banco = real if len(real) == 32 and real.upper() != alvo else None
    trocado = (f" O identificador lido no comprovante tinha uma letra de desenho igual trocada (l, I e 1; O e 0): o "
               f"do banco é {id_banco}.") if id_banco else ""
    devolvido = sum(_valor(d.get("valor")) or 0 for d in (pix.get("devolucoes") or [])
                    if str(d.get("status") or "").upper() in ("DEVOLVIDO", "EM_PROCESSAMENTO"))
    if pix.get("devolvido"):
        devolvido = recebido or 0.01
    if devolvido >= 0.01:
        return Conferencia("divergente", f"O Pix entrou {no} {nome}, mas R$ {_brl(devolvido)} foram devolvidos ao "
                                         "pagador." + trocado, recebido, horario, pagador, qual, id_banco)
    if valor and recebido is not None and abs(recebido - valor) >= 0.01:
        return Conferencia("divergente", f"O Pix existe {no} {nome}, mas de R$ {_brl(recebido)}, não de R$ {_brl(valor)} "
                                         "como diz o comprovante: confira (o comprovante pode ter sido alterado)."
                                         + trocado, recebido, horario, pagador, qual, id_banco)
    return Conferencia("confirmado", f"Confirmado {no} {nome}: o Pix entrou na conta da agência"
                       + (f" (R$ {_brl(recebido)}" + (f", {_quando(horario)}" if horario else "") + ")" if recebido else "")
                       + "." + trocado, recebido, horario, pagador, qual, id_banco)


def _quando(horario: str) -> str:
    try:
        momento = datetime.fromisoformat(horario.replace("Z", "+00:00"))
        if momento.tzinfo is not None:
            from zoneinfo import ZoneInfo
            momento = momento.astimezone(ZoneInfo("America/Sao_Paulo"))
        return momento.strftime("%d/%m/%Y %H:%M")
    except ValueError:
        return horario
