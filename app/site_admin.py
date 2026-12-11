"""Administração do site da agência (mundialviagens.com) pelo MVO: tudo o que o painel do site faz.

O site guarda tudo no Firestore (Firebase, projeto `mundial-viagens`):
- `promocoes`: as viagens à venda (promoções, grupos, pacotes, peregrinações), com até 3 fotos e blocos de conteúdo;
- `destaques`: os itens do bloco "Em destaque" da página inicial;
- `config/ia`: a chave do Google AI que o painel do site usa para ler as artes.

As regras do site só deixam GRAVAR quem entra com o e-mail de administrador do site. O MVO entra com esse mesmo
login (Firebase Auth pela API REST, a mesma do painel) e grava pela API REST do Firestore. O e-mail e a senha ficam
em Configurações → Site da agência (a senha cifrada) ou nas variáveis SITE_ADMIN_EMAIL / SITE_ADMIN_SENHA.

Os campos e as regras de validação são os mesmos do painel do site (admin.html, js/preco.js, js/admin-importar.js),
para que uma viagem cadastrada pelo MVO apareça no site igual a uma cadastrada lá.
"""
from __future__ import annotations

import base64
import csv
import io
import logging
import re
import secrets
import string
import threading
import time
import unicodedata
from datetime import date, datetime, timedelta

import httpx
from sqlalchemy.orm import Session

from . import cripto
from .config import settings
from .servicos import gravar_estado, ler_estado

log = logging.getLogger(__name__)

CATEGORIAS = {"promocao": "Promoção", "grupo": "Grupo", "pacote": "Pacote", "peregrinacao": "Peregrinação"}
TIPOS_DESTAQUE = {**CATEGORIAS, "novidade": "Novidade"}
TIPOS_BLOCO = {"texto": "Texto", "lista": "Lista com ✓", "foto": "Foto com texto"}
LIMITE_FOTOS = 3
LIMITE_PESO = 900_000        # fotos + blocos de uma viagem (o Firestore aceita até 1 MiB por documento)
LIMITE_IMAGEM_DESTAQUE = 700_000

CHAVE_EMAIL = "site:admin_email"
CHAVE_SENHA = "site:admin_senha"   # cifrada

URL_LOGIN = "https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword"
TRANSPORTE = None   # os testes trocam por um transporte simulado


class SiteErro(RuntimeError):
    """Falha ao falar com o site: a mensagem já é para mostrar na tela."""


class SemLogin(SiteErro):
    pass


# ---------------------------------------------------------------- login do administrador do site


def credenciais(db: Session) -> tuple[str, str]:
    email = (ler_estado(db, CHAVE_EMAIL) or settings.site_admin_email or "").strip()
    senha = cripto.decifrar(ler_estado(db, CHAVE_SENHA)) or settings.site_admin_senha or ""
    return email, senha


def configurado(db: Session) -> bool:
    email, senha = credenciais(db)
    return bool(email and senha)


def salvar_credenciais(db: Session, email: str, senha: str | None) -> None:
    gravar_estado(db, CHAVE_EMAIL, (email or "").strip()[:200])
    if senha:   # senha vazia no formulário = manter a que já está guardada
        gravar_estado(db, CHAVE_SENHA, cripto.cifrar(senha) or "")
    esquecer_token()


def apagar_senha(db: Session) -> None:
    gravar_estado(db, CHAVE_SENHA, "")
    esquecer_token()


_token: dict = {}
_trava_token = threading.Lock()


def esquecer_token() -> None:
    _token.clear()


def _cliente() -> httpx.Client:
    return httpx.Client(timeout=30, transport=TRANSPORTE, headers={"User-Agent": "MVO (painel do site da agencia)"})


def entrar(email: str, senha: str) -> str:
    """Entra no Firebase Auth do site; devolve o idToken (vale 1 hora)."""
    with _cliente() as c:
        try:
            r = c.post(URL_LOGIN, params={"key": settings.site_firebase_api_key},
                       json={"email": email, "password": senha, "returnSecureToken": True})
        except httpx.HTTPError as erro:
            raise SiteErro(f"Não consegui falar com o login do site: {erro}") from erro
    if r.status_code >= 400:
        try:
            motivo = (r.json().get("error") or {}).get("message", "")
        except ValueError:
            motivo = r.text[:200]
        if "INVALID" in motivo or "EMAIL_NOT_FOUND" in motivo or "PASSWORD" in motivo:
            raise SemLogin("O site recusou o e-mail ou a senha de administrador. Confira em Configurações → Site da agência.")
        if "TOO_MANY_ATTEMPTS" in motivo:
            raise SemLogin("O site bloqueou o login por excesso de tentativas. Espere alguns minutos.")
        raise SiteErro(f"O login do site respondeu {r.status_code}: {motivo}")
    corpo = r.json()
    _token.update(valor=corpo["idToken"], ate=time.time() + int(corpo.get("expiresIn", 3600)) - 300, email=email)
    return corpo["idToken"]


def token(db: Session) -> str:
    email, senha = credenciais(db)
    if not (email and senha):
        raise SemLogin("Falta o login de administrador do site. Preencha em Configurações → Site da agência.")
    with _trava_token:
        if _token.get("valor") and _token.get("email") == email and time.time() < _token.get("ate", 0):
            return _token["valor"]
        return entrar(email, senha)


# ---------------------------------------------------------------- formato REST do Firestore


def para_firestore(v):
    if v is None:
        return {"nullValue": None}
    if isinstance(v, bool):
        return {"booleanValue": v}
    if isinstance(v, int):
        return {"integerValue": str(v)}
    if isinstance(v, float):
        return {"integerValue": str(int(v))} if v.is_integer() else {"doubleValue": v}
    if isinstance(v, (list, tuple)):
        return {"arrayValue": {"values": [para_firestore(x) for x in v]}}
    if isinstance(v, dict):
        return {"mapValue": {"fields": {k: para_firestore(x) for k, x in v.items()}}}
    return {"stringValue": str(v)}


def de_firestore(v: dict | None):
    if not v:
        return None
    if "stringValue" in v:
        return v["stringValue"]
    if "booleanValue" in v:
        return v["booleanValue"]
    if "integerValue" in v:
        return int(v["integerValue"])
    if "doubleValue" in v:
        return float(v["doubleValue"])
    if "timestampValue" in v:
        return v["timestampValue"]
    if "arrayValue" in v:
        return [de_firestore(x) for x in v["arrayValue"].get("values", [])]
    if "mapValue" in v:
        return {k: de_firestore(x) for k, x in (v["mapValue"].get("fields") or {}).items()}
    return None


def _documento(doc: dict) -> dict:
    return {"id": doc["name"].rsplit("/", 1)[-1], **{k: de_firestore(x) for k, x in (doc.get("fields") or {}).items()}}


def _base() -> str:
    return f"projects/{settings.site_firebase_projeto}/databases/(default)/documents"


def _url(caminho: str = "") -> str:
    return f"https://firestore.googleapis.com/v1/{_base()}" + (f"/{caminho}" if caminho else "")


def _erro(r: httpx.Response) -> SiteErro:
    try:
        motivo = (r.json().get("error") or {}).get("message", "")
    except ValueError:
        motivo = r.text[:200]
    if r.status_code in (401, 403):
        esquecer_token()
        return SiteErro("O site não deixou gravar com este login (só o e-mail administrador do site pode). "
                        f"Confira em Configurações → Site da agência. ({motivo})")
    if r.status_code == 404:
        return SiteErro("Isso não existe mais no site (alguém apagou?). Atualize a lista.")
    return SiteErro(f"O site respondeu {r.status_code}: {motivo}")


def _pedir(db: Session, metodo: str, url: str, autenticar: bool = True, **kw) -> httpx.Response:
    cabecalhos = {"Authorization": f"Bearer {token(db)}"} if autenticar else {}
    with _cliente() as c:
        try:
            r = c.request(metodo, url, headers=cabecalhos, **kw)
        except httpx.HTTPError as erro:
            raise SiteErro(f"Não consegui falar com o site: {erro}") from erro
    if r.status_code >= 400:
        raise _erro(r)
    return r


def _autenticar_leitura(db: Session) -> bool:
    """A leitura das viagens e dos destaques é pública: usa o login só se houver (para ver o que as regras escondem)."""
    return configurado(db)


def listar(db: Session, colecao: str, campos: tuple[str, ...] | None = None) -> list[dict]:
    params = [("pageSize", "300")] + [("mask.fieldPaths", c) for c in (campos or ())]
    docs, pagina = [], None
    while True:
        r = _pedir(db, "GET", _url(colecao), autenticar=_autenticar_leitura(db),
                   params=params + ([("pageToken", pagina)] if pagina else []))
        corpo = r.json()
        docs += [_documento(d) for d in corpo.get("documents", [])]
        pagina = corpo.get("nextPageToken")
        if not pagina:
            return docs


def obter(db: Session, colecao: str, doc_id: str, campos: tuple[str, ...] | None = None) -> dict:
    _checar_id(doc_id)
    params = [("mask.fieldPaths", c) for c in (campos or ())]
    return _documento(_pedir(db, "GET", _url(f"{colecao}/{doc_id}"), autenticar=_autenticar_leitura(db), params=params).json())


def _checar_id(doc_id: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", doc_id or ""):
        raise SiteErro("Identificador inválido.")


def novo_id() -> str:
    letras = string.ascii_letters + string.digits
    return "".join(secrets.choice(letras) for _ in range(20))   # como o addDoc do Firebase


def criar(db: Session, colecao: str, dados: dict) -> str:
    """Cria o documento com `criadoEm` = hora do servidor do Firebase (como o serverTimestamp do painel)."""
    doc_id = novo_id()
    escrita = {
        "update": {"name": f"{_base()}/{colecao}/{doc_id}", "fields": {k: para_firestore(v) for k, v in dados.items()}},
        "updateTransforms": [{"fieldPath": "criadoEm", "setToServerValue": "REQUEST_TIME"}],
        "currentDocument": {"exists": False},
    }
    _pedir(db, "POST", _url() + ":commit", json={"writes": [escrita]})
    return doc_id


def atualizar(db: Session, colecao: str, doc_id: str, dados: dict) -> None:
    """Troca só os campos enviados (mantém o criadoEm original, como o updateDoc do painel)."""
    _checar_id(doc_id)
    params = [("updateMask.fieldPaths", k) for k in dados] + [("currentDocument.exists", "true")]
    _pedir(db, "PATCH", _url(f"{colecao}/{doc_id}"), params=params,
           json={"fields": {k: para_firestore(v) for k, v in dados.items()}})


def apagar(db: Session, colecao: str, doc_id: str) -> None:
    _checar_id(doc_id)
    _pedir(db, "DELETE", _url(f"{colecao}/{doc_id}"))


# ---------------------------------------------------------------- valores (as mesmas regras de js/preco.js)


def hoje() -> str:
    return date.today().isoformat()


def ler_numero(v) -> float | None:
    """"8.640,50", "R$ 8640" → 8640.5; qualquer outra coisa → None."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v if v is not None else "").strip()
    if not re.fullmatch(r"(?i)(r\$)?\s*[\d.,]+", s):
        return None
    d = re.sub(r"[^\d.,]", "", s)
    if "," in d:
        n = d.replace(".", "").replace(",", ".")
    elif re.search(r"\.\d{3}(\.|$)", d):
        n = d.replace(".", "")
    else:
        n = d
    try:
        return float(n)
    except ValueError:
        return None


def _numero_limpo(n: float):
    return int(n) if float(n).is_integer() else round(n, 2)


def ler_valor(v):
    """O que o site grava no preço: número quando for número; texto quando for texto; vazio → "A definir"."""
    n = ler_numero(v)
    if n is not None and n >= 0:
        return _numero_limpo(n)
    t = re.sub(r"\s+", " ", str(v if v is not None else "").strip())[:40]
    return t or "A definir"


def ler_valor_solto(v):
    """Valor lido de planilha ou foto: aceita "a partir de R$ 1.290 por pessoa"."""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return _numero_limpo(float(v))
    t = re.sub(r"\s+", " ", str(v if v is not None else "").strip())
    if not t:
        return "A definir"
    if re.fullmatch(r"(?i)(a partir de|desde|por)?\s*(r\$)?\s*[\d.,]+(\s*(por pessoa|p/ ?pessoa|pp))?", t):
        s = re.sub(r"[^\d.,]", "", t)
        n = ler_numero(s)
        if n is not None and n >= 0:
            return _numero_limpo(n)
    return t[:40]


def ler_parcelas(v) -> int:
    """10, "10", "10x", "em até 10 vezes" → 10. Fora de 2 a 24 → 0 (não mostra)."""
    try:
        n = int(re.sub(r"\D", "", str(v if v is not None else "")) or 0)
    except ValueError:
        return 0
    return n if 2 <= n <= 24 else 0


def preco_texto(p: dict) -> str:
    v = p.get("preco")
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        inteiro = float(v).is_integer()
        texto = f"{v:,.{0 if inteiro else 2}f}".replace(",", "X").replace(".", ",").replace("X", ".")
        return f"a partir de R$ {texto}"
    return str(v or "").strip() or "A definir"


def parcelas_texto(p: dict) -> str:
    n = ler_parcelas(p.get("parcelas"))
    return f"em até {n}x" if n else ""


def ativa(p: dict) -> bool:
    return (p.get("exibirAte") or "") >= hoje()


def link_viagem(doc_id: str) -> str:
    return f"{settings.site_agencia_url.rstrip('/')}/promo.html?id={doc_id}"


# ---------------------------------------------------------------- datas (as mesmas regras de js/admin-importar.js)

MESES = ["janeiro", "fevereiro", "marco", "abril", "maio", "junho", "julho", "agosto", "setembro", "outubro",
         "novembro", "dezembro"]


def limpo(v) -> str:
    s = unicodedata.normalize("NFD", str(v if v is not None else "")).encode("ascii", "ignore").decode()
    s = re.sub(r"[^a-z0-9]+", " ", s.lower())
    return s.strip()


def _iso(y: int, m: int, d: int) -> str:
    try:
        return date(y, m, d).isoformat() if 2000 <= y <= 2100 else ""
    except ValueError:
        return ""


def _ano(a: str | None, mes: int, dia: int) -> int:
    if a:
        return 2000 + int(a) if len(a) == 2 else int(a)
    y = date.today().year   # sem ano: o próximo em que essa data ainda não passou
    return y if _iso(y, mes, dia) >= hoje() else y + 1


def ler_data(v) -> str:
    if v is None or v == "":
        return ""
    if isinstance(v, datetime):
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, (int, float)) and not isinstance(v, bool):   # número de série do Excel
        return (date(1899, 12, 30) + timedelta(days=int(v + 0.001))).isoformat()
    s = limpo(v)
    if m := re.fullmatch(r"(\d{4}) (\d{1,2}) (\d{1,2})", s):
        return _iso(int(m[1]), int(m[2]), int(m[3]))
    if m := re.fullmatch(r"(\d{1,2}) (\d{1,2})(?: (\d{2,4}))?", s):
        return _iso(_ano(m[3], int(m[2]), int(m[1])), int(m[2]), int(m[1]))
    if m := re.fullmatch(r"(\d{1,2}) de ([a-z]+)(?: de (\d{4}))?", s) or re.fullmatch(r"(\d{1,2}) ([a-z]{3})[a-z]*(?: (\d{4}))?", s):
        mes = next((i + 1 for i, x in enumerate(MESES) if x.startswith(m[2][:3])), 0)
        if mes:
            return _iso(_ano(m[3], mes, int(m[1])), mes, int(m[1]))
    return ""


def mais_dias(n: int) -> str:
    return (date.today() + timedelta(days=n)).isoformat()


# ---------------------------------------------------------------- viagem: limpar e conferir antes de gravar


def _texto(v, limite: int) -> str:
    return str(v if v is not None else "").strip()[:limite]


def _imagem_ok(v) -> bool:
    return isinstance(v, str) and (v.startswith("data:image/") or v.startswith("https://"))


def limpar_viagem(d: dict) -> tuple[dict, list[str]]:
    """O formulário (ou a leitura de uma arte) → documento do site + erros que impedem publicar."""
    categoria = d.get("categoria") if d.get("categoria") in CATEGORIAS else "promocao"
    saida, volta = ler_data(d.get("dataSaida")), ler_data(d.get("dataVolta"))
    ate = ler_data(d.get("exibirAte")) or saida
    blocos = []
    for b in d.get("blocos") or []:
        if not isinstance(b, dict) or b.get("tipo") not in TIPOS_BLOCO:
            continue
        bloco = {"tipo": b["tipo"], "icone": _texto(b.get("icone"), 8), "titulo": _texto(b.get("titulo"), 60),
                 "texto": _texto(b.get("texto"), 900), "foto": b.get("foto") if _imagem_ok(b.get("foto")) else ""}
        if bloco["titulo"] or bloco["texto"] or bloco["foto"]:
            blocos.append(bloco)
    fotos = [f for f in (d.get("fotos") or []) if _imagem_ok(f)][:LIMITE_FOTOS]
    v = {
        "categoria": categoria, "lugar": _texto(d.get("lugar"), 120), "etiqueta": _texto(d.get("etiqueta"), 60),
        "descricao": _texto(d.get("descricao"), 200), "dataSaida": saida, "dataVolta": volta, "exibirAte": ate,
        "preco": ler_valor(d.get("preco")), "parcelas": ler_parcelas(d.get("parcelas")),
        "sobre": _texto(d.get("sobre"), 3000), "blocos": blocos, "fotos": fotos, "destaque": bool(d.get("destaque")),
    }
    erros = []
    if not v["lugar"]:
        erros.append("Preencha o lugar.")
    if not saida:
        erros.append("Preencha a data de saída.")
    if volta and saida and volta < saida:
        erros.append("A data de volta não pode ser antes da saída.")
    if ate and ate < hoje():
        erros.append("A data de exibição já passou; a viagem não apareceria no site.")
    peso = len(str(fotos)) + len(str(blocos))
    if peso > LIMITE_PESO:
        erros.append(f"As fotos ficaram pesadas demais ({peso // 1024} KB). Use menos fotos ou imagens menores.")
    return v, erros


def salvar_viagem(db: Session, dados: dict, doc_id: str | None = None) -> str:
    v, erros = limpar_viagem(dados)
    if erros:
        raise SiteErro(" ".join(erros))
    if doc_id:
        atualizar(db, "promocoes", doc_id, v)
        return doc_id
    return criar(db, "promocoes", v)


def limpar_destaque(d: dict) -> tuple[dict, list[str]]:
    try:
        ordem = int(d.get("ordem") or 1)
    except (TypeError, ValueError):
        ordem = 1
    imagem = d.get("imagem") if _imagem_ok(d.get("imagem")) else ""
    v = {
        "tipo": d.get("tipo") if d.get("tipo") in TIPOS_DESTAQUE else "novidade",
        "etiqueta": _texto(d.get("etiqueta"), 60), "titulo": _texto(d.get("titulo"), 120),
        "texto": _texto(d.get("texto"), 400), "botao": _texto(d.get("botao"), 40), "link": _texto(d.get("link"), 400),
        "ordem": max(1, min(99, ordem)), "exibirAte": ler_data(d.get("exibirAte")),
        "ativo": d.get("ativo") not in (False, "", "0", "false", None), "imagem": imagem,
    }
    erros = []
    if not v["titulo"]:
        erros.append("Preencha o título.")
    if len(imagem) > LIMITE_IMAGEM_DESTAQUE:
        erros.append("A imagem ficou pesada demais. Use uma menor.")
    if v["link"] and not re.match(r"(?i)^(https?://|promo\.html|promocoes\.html|index\.html|#|/)", v["link"]):
        erros.append("O link do botão precisa começar com https:// ou ser uma página do site (ex.: promo.html?id=...).")
    return v, erros


def salvar_destaque(db: Session, dados: dict, doc_id: str | None = None) -> str:
    v, erros = limpar_destaque(dados)
    if erros:
        raise SiteErro(" ".join(erros))
    if doc_id:
        atualizar(db, "destaques", doc_id, v)
        return doc_id
    return criar(db, "destaques", v)


# ---------------------------------------------------------------- listas para as telas

CAMPOS_LISTA = ("categoria", "lugar", "etiqueta", "descricao", "dataSaida", "dataVolta", "exibirAte", "preco",
                "parcelas", "destaque")


def viagens(db: Session) -> list[dict]:
    lista = listar(db, "promocoes", CAMPOS_LISTA)
    lista.sort(key=lambda p: p.get("exibirAte") or "", reverse=True)
    for p in lista:
        p["ativa"] = ativa(p)
        p["preco_texto"] = preco_texto(p)
        p["parcelas_texto"] = parcelas_texto(p)
        p["link"] = link_viagem(p["id"])
        p["categoria_nome"] = CATEGORIAS.get(p.get("categoria") or "promocao", "Promoção")
    return lista


def destaques(db: Session) -> list[dict]:
    lista = listar(db, "destaques", ("tipo", "etiqueta", "titulo", "texto", "botao", "link", "ordem", "exibirAte", "ativo"))
    lista.sort(key=lambda x: (x.get("ordem") or 0, x.get("titulo") or ""))
    return lista


def numeros(lista: list[dict]) -> dict:
    ativas = [p for p in lista if p["ativa"]]
    return {"ativas": len(ativas), "expiradas": len(lista) - len(ativas),
            "destaque": sum(1 for p in ativas if p.get("destaque"))}


# fotos da lista: o documento inteiro é pesado (fotos em base64), então cada miniatura é lida à parte e guardada
_fotos_cache: dict[str, tuple[float, bytes, str]] = {}


def imagem_de_texto(texto: str, cliente_http: httpx.Client | None = None) -> tuple[bytes, str] | None:
    if texto.startswith("data:image/"):
        cabeca, _, dados = texto.partition(",")
        try:
            return base64.b64decode(dados), cabeca[5:].split(";")[0]
        except ValueError:
            return None
    if texto.startswith("https://"):
        with (cliente_http or _cliente()) as c:
            try:
                r = c.get(texto)
            except httpx.HTTPError:
                return None
        if r.status_code == 200 and r.headers.get("content-type", "").startswith("image/"):
            return r.content, r.headers["content-type"]
    return None


def foto(db: Session, colecao: str, doc_id: str) -> tuple[bytes, str] | None:
    chave = f"{colecao}/{doc_id}"
    guardada = _fotos_cache.get(chave)
    if guardada and time.time() - guardada[0] < 600:
        return guardada[1], guardada[2]
    campo = "fotos" if colecao == "promocoes" else "imagem"
    doc = obter(db, colecao, doc_id, (campo,))
    valor = doc.get(campo)
    primeira = (valor or [None])[0] if isinstance(valor, list) else valor
    img = imagem_de_texto(primeira) if isinstance(primeira, str) else None
    if img:
        if len(_fotos_cache) > 300:
            _fotos_cache.clear()
        _fotos_cache[chave] = (time.time(), *img)
    return img


def esquecer_foto(colecao: str, doc_id: str) -> None:
    _fotos_cache.pop(f"{colecao}/{doc_id}", None)


# ---------------------------------------------------------------- imagens: reduzir como o painel (JPEG em data URL)


def reduzir(dados: bytes, maximo: int = 1100, qualidade: int = 72) -> str:
    from PIL import Image, ImageOps

    try:
        img = Image.open(io.BytesIO(dados))
        img = ImageOps.exif_transpose(img)
    except Exception as erro:   # noqa: BLE001 - qualquer arquivo que não seja imagem
        raise SiteErro("Não consegui ler a imagem. Use JPG ou PNG.") from erro
    if img.mode != "RGB":
        fundo = Image.new("RGB", img.size, (255, 255, 255))
        fundo.paste(img, mask=img.convert("RGBA").split()[-1] if "A" in img.getbands() else None)
        img = fundo
    img.thumbnail((maximo, maximo))
    saida = io.BytesIO()
    img.save(saida, "JPEG", quality=qualidade, optimize=True)
    return "data:image/jpeg;base64," + base64.b64encode(saida.getvalue()).decode()


# ---------------------------------------------------------------- planilha e arte → viagens para conferir

COLUNAS = {
    "lugar": ["lugar", "destino", "viagem", "nome", "titulo", "pacote"],
    "categoria": ["secao", "secao do site", "categoria", "tipo"],
    "etiqueta": ["etiqueta", "continente", "regiao", "pais", "tag"],
    "descricao": ["detalhes", "detalhes do pacote", "descricao", "resumo", "subtitulo"],
    "sobre": ["apresentacao", "sobre", "texto", "apresentacao do pacote", "sobre a viagem"],
    "dataSaida": ["saida", "data de saida", "ida", "data", "embarque", "partida"],
    "dataVolta": ["volta", "data de volta", "retorno", "chegada"],
    "exibirAte": ["exibir ate", "exibir no site ate", "valido ate", "validade", "mostrar ate", "ate"],
    "preco": ["preco", "valor", "a partir de", "valor a partir de", "preco a partir de", "r"],
    "parcelas": ["parcelas", "parcelamento", "vezes", "em ate", "x"],
    "destaque": ["destaque", "destacar"],
    "incluso": ["o que esta incluso", "incluso", "inclui", "o que inclui", "itens inclusos"],
    "roteiro": ["roteiro", "roteiro dia a dia", "programacao", "itinerario"],
    "hotel": ["hospedagem", "hotel", "hoteis"],
    "dicas": ["dicas", "observacoes", "obs", "informacoes", "importante"],
}


def _categoria(v) -> str:
    s = limpo(v)
    if s.startswith("pereg") or s.startswith("roma"):
        return "peregrinacao"
    return "grupo" if s.startswith("grup") else "pacote" if s.startswith("pac") else "promocao"


def _linhas(v) -> list[str]:
    if isinstance(v, list):
        v = "\n".join(str(x) for x in v)
    return [re.sub(r"^[-*✓]\s*", "", x).strip() for x in re.split(r"\r?\n|;|•|\|", str(v or "")) if x.strip()]


def montar_viagem(d: dict) -> dict:
    """Uma linha da planilha (ou a leitura de uma arte) → {v, avisos, notas}, como o montarViagem do painel."""
    v = {
        "categoria": _categoria(d.get("categoria")), "lugar": _texto(d.get("lugar"), 120),
        "etiqueta": _texto(d.get("etiqueta"), 60), "descricao": _texto(d.get("descricao"), 200),
        "sobre": _texto(d.get("sobre"), 3000), "dataSaida": ler_data(d.get("dataSaida")),
        "dataVolta": ler_data(d.get("dataVolta")), "exibirAte": ler_data(d.get("exibirAte")),
        "preco": ler_valor_solto(d.get("preco")), "parcelas": ler_parcelas(d.get("parcelas")),
        "destaque": bool(re.fullmatch(r"s|sim|x|1|true|verdadeiro|yes|ok", limpo(d.get("destaque")))),
        "fotos": [], "blocos": [],
    }

    def bloco(tipo, icone, titulo, texto):
        if texto:
            v["blocos"].append({"tipo": tipo, "icone": icone, "titulo": titulo, "texto": texto, "foto": ""})

    bloco("texto", "🗺️", "Roteiro", _texto(d.get("roteiro"), 900))
    bloco("lista", "✅", "O que está incluso", "\n".join(_linhas(d.get("incluso")))[:900])
    bloco("texto", "🏨", "Hospedagem", _texto(d.get("hotel"), 900))
    bloco("texto", "💡", "Dicas", _texto(d.get("dicas"), 900))
    notas, avisos = [], []
    if not v["exibirAte"]:
        v["exibirAte"] = v["dataSaida"] or mais_dias(30)
    if not v["dataSaida"]:
        notas.append(f"Sem data de saída: fica no site até {_br(v['exibirAte'])}.")
    if not v["lugar"]:
        avisos.append("Sem lugar/destino.")
    if not v["dataSaida"] and d.get("dataSaida"):
        avisos.append(f"Não entendi a data de saída \"{d.get('dataSaida')}\".")
    elif v["dataSaida"] and v["dataSaida"] < hoje():
        avisos.append("A data de saída já passou.")
    if d.get("dataVolta") and not v["dataVolta"]:
        avisos.append(f"Não entendi a data de volta \"{d.get('dataVolta')}\".")
    if v["dataVolta"] and v["dataSaida"] and v["dataVolta"] < v["dataSaida"]:
        avisos.append("A volta está antes da saída.")
    if v["exibirAte"] < hoje():
        avisos.append("A data de exibição já passou: não apareceria no site.")
    return {"v": v, "avisos": avisos, "notas": notas}


def _br(iso: str) -> str:
    return "/".join(reversed(iso.split("-"))) if iso else ""


def ler_planilha(nome: str, conteudo: bytes) -> tuple[list[dict], list[str]]:
    """xlsx/xlsm/csv → itens para conferir + colunas obrigatórias que faltam."""
    if nome.lower().endswith(".csv"):
        texto = conteudo.decode("utf-8-sig", errors="replace")
        separador = ";" if texto.count(";") > texto.count(",") else ","
        linhas = list(csv.reader(io.StringIO(texto), delimiter=separador))
    elif re.search(r"\.(xlsx|xlsm)$", nome.lower()):
        from openpyxl import load_workbook

        try:
            wb = load_workbook(io.BytesIO(conteudo), read_only=True, data_only=True)
        except Exception as erro:   # noqa: BLE001
            raise SiteErro(f"{nome}: não consegui abrir a planilha.") from erro
        linhas = [list(l) for l in wb.worksheets[0].iter_rows(values_only=True)]
    else:
        raise SiteErro(f"{nome}: envie uma planilha xlsx ou csv.")
    for i, cabecalho in enumerate(linhas[:15]):   # o cabeçalho pode não ser a primeira linha (título, instruções)
        mapa = {}
        for j, h in enumerate(cabecalho):
            k = limpo(re.sub(r"\(.*?\)|\*", "", str(h or "")))
            for campo, nomes in COLUNAS.items():
                if k and campo not in mapa and k in nomes:
                    mapa[campo] = j
                    break
        if "lugar" in mapa and ("dataSaida" in mapa or "preco" in mapa):
            faltam = [c for c in ("lugar", "dataSaida", "preco") if c not in mapa]
            itens = []
            for linha in linhas[i + 1:]:
                d = {c: (linha[j] if j < len(linha) else None) for c, j in mapa.items()}
                if not str(d.get("lugar") or "").strip():
                    continue
                itens.append({**montar_viagem(d), "origem": "planilha"})
            return itens, faltam
    raise SiteErro(f"{nome}: não achei o cabeçalho. A planilha precisa de uma linha com os nomes das colunas "
                   "(ex.: Lugar, Saída, Preço). Baixe o modelo para ver o formato.")


def modelo_planilha() -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font

    wb = Workbook()
    ws = wb.active
    ws.title = "Viagens"
    cab = ["Seção do site", "Lugar *", "Etiqueta", "Detalhes", "Apresentação", "Saída *", "Volta", "Exibir até",
           "Preço *", "Parcelas", "Destaque", "O que está incluso", "Roteiro", "Hospedagem", "Dicas"]
    ws.append(cab)
    for c in ws[1]:
        c.font = Font(bold=True)
    ano = date.today().year + 1
    ws.append(["Promoção", "Gramado e Canela", "Brasil", "5 noites · Aéreo e hotel",
               "Serra gaúcha no inverno, com café colonial e passeios.", f"10/07/{ano}", f"15/07/{ano}", "",
               "3.490", "10", "sim", "Passagem aérea; Hotel com café da manhã; Traslados", "", "Hotel Serra Azul",
               "Valor por pessoa em apto duplo."])
    ws.append(["Peregrinação", "Fátima e Lourdes", "Europa", "12 dias · Guia em português", "", f"02/05/{ano}",
               f"14/05/{ano}", "", "A definir", "", "", "", "", "", ""])
    for col, largura in zip("ABCDEFGHIJKLMNO", (14, 24, 12, 26, 40, 12, 12, 12, 12, 10, 10, 40, 30, 20, 30)):
        ws.column_dimensions[col].width = largura
    saida = io.BytesIO()
    wb.save(saida)
    return saida.getvalue()


PROMPT_ARTE = """Esta imagem é a divulgação de uma ou mais viagens de uma agência brasileira ({agencia}).
Extraia os dados, um objeto por viagem, com:
lugar (nome do destino/viagem), categoria ("promocao", "grupo", "pacote" ou "peregrinacao"; peregrinacao quando for viagem religiosa (Fátima, Aparecida, Terra Santa, romaria); grupo quando for saída em grupo/excursão),
etiqueta (continente, país ou região), descricao (uma linha curta, ex.: "7 noites · Aéreo e hotel"),
dataSaida e dataVolta (formato AAAA-MM-DD; se só houver dia e mês, use o próximo ano em que a data ainda não passou; hoje é {hoje}),
preco (valor "a partir de" por pessoa em reais, só o número; se houver parcelas e total, use o total; se só houver o valor da parcela, use parcelas × valor da parcela; se não houver valor na imagem, use o texto "A definir"),
parcelas (número máximo de parcelas que a arte anuncia, ex.: "em até 10x" → 10; 0 se não houver),
exibirAte (AAAA-MM-DD: data limite da oferta se a arte disser "válido até", "promoção até", "vendas até"; senão ""),
sobre (2 ou 3 frases simples de apresentação da viagem para o site, usando só o que está na arte, sem exageros),
incluso (lista com o que está incluso), roteiro (texto, se houver), hotel (texto, se houver), dicas (texto com condições, parcelamento, observações).
Use "" ou [] quando não houver a informação. Não invente dados: datas, preços e itens só se estiverem na imagem."""

_TEXTO = {"type": "STRING"}
ESQUEMA_ARTE = {
    "type": "OBJECT",
    "properties": {"viagens": {"type": "ARRAY", "items": {
        "type": "OBJECT",
        "properties": {
            "lugar": _TEXTO, "categoria": {"type": "STRING", "enum": list(CATEGORIAS)}, "etiqueta": _TEXTO,
            "descricao": _TEXTO, "dataSaida": _TEXTO, "dataVolta": _TEXTO, "preco": _TEXTO,
            "parcelas": {"type": "INTEGER"}, "exibirAte": _TEXTO, "sobre": _TEXTO,
            "incluso": {"type": "ARRAY", "items": _TEXTO}, "roteiro": _TEXTO, "hotel": _TEXTO, "dicas": _TEXTO,
        },
        "required": ["lugar", "categoria", "dataSaida", "preco"],
    }}},
    "required": ["viagens"],
}


def ler_arte(imagem: bytes, mime: str) -> list[dict]:
    """A arte de uma promoção → viagens para conferir (a própria arte vira a foto), pela IA do MVO."""
    from . import ia

    reduzida = reduzir(imagem, 1600, 85)
    partes = [{"text": PROMPT_ARTE.format(agencia=settings.agencia_nome or "agência de viagens", hoje=hoje())},
              {"inline_data": {"mime_type": "image/jpeg", "data": reduzida.split(",", 1)[1]}}]
    try:
        resposta = ia.gerar_json(partes, ESQUEMA_ARTE)
    except ia.IANaoConfigurada as erro:
        raise SiteErro("A leitura de fotos precisa da IA do MVO (ANTHROPIC_API_KEY ou GEMINI_API_KEY).") from erro
    except ia.CotaExcedida as erro:
        raise SiteErro(str(erro)) from erro
    except httpx.HTTPError as erro:
        raise SiteErro(f"A IA não conseguiu ler agora: {erro}") from erro
    lista = (resposta or {}).get("viagens") if isinstance(resposta, dict) else resposta
    if not isinstance(lista, list) or not lista:
        raise SiteErro("Não achei nenhuma viagem nesta imagem.")
    foto_site = reduzir(imagem)
    itens = []
    for x in lista:
        if isinstance(x, dict):
            item = montar_viagem(x)
            item["v"]["fotos"] = [foto_site]
            itens.append({**item, "origem": "foto"})
    return itens


# ---------------------------------------------------------------- uma promoção do MVO → viagem do site


def de_promocao(p) -> dict:
    """Uma promoção do MVO (Google Flights, Telegram, WhatsApp...) → formulário de viagem do site já preenchido."""
    from . import aeroportos
    from .servicos import TIPOS_VIAGEM

    destino = p.lugar or (aeroportos.nome_curto(p.destino) if p.destino else "") or p.titulo or ""
    origem = aeroportos.nome_curto(p.origem) if p.origem else ""
    partes = []
    if p.tipo == "passagem" or p.tipo is None:
        partes.append("Passagem aérea" + (f" saindo de {origem}" if origem else ""))
    if p.tipo_viagem in TIPOS_VIAGEM:
        partes.append(TIPOS_VIAGEM[p.tipo_viagem])
    if p.companhia:
        partes.append(p.companhia)
    saida = p.data_inicio.isoformat() if p.data_inicio else ""
    volta = p.data_fim.isoformat() if p.data_fim and p.data_fim != p.data_inicio else ""
    # no MVO, promoção parcelada guarda o valor de cada parcela; o site mostra o total "a partir de"
    total = p.preco * p.parcelas if p.preco and p.parcelas and p.parcelas > 1 else p.preco
    return {
        "categoria": "pacote" if p.tipo == "pacote" else "promocao",
        "lugar": destino[:120],
        "etiqueta": "",
        "descricao": " · ".join(partes)[:200],
        "sobre": (p.resumo or "")[:3000],
        "dataSaida": saida, "dataVolta": volta, "exibirAte": saida,
        "preco": _numero_limpo(round(float(total), 2)) if total else "A definir",
        "parcelas": p.parcelas or 0, "destaque": False, "fotos": [], "blocos": [],
    }


ESQUEMA_TEXTO = {
    "type": "OBJECT",
    "properties": {
        "descricao": _TEXTO, "sobre": _TEXTO, "etiqueta": _TEXTO,
        "incluso": {"type": "ARRAY", "items": _TEXTO}, "dicas": _TEXTO,
    },
    "required": ["descricao", "sobre"],
}


def escrever_texto(v: dict) -> dict:
    """A IA escreve a apresentação da viagem (sem inventar preço, datas ou itens que não foram informados)."""
    from . import ia

    dados = {k: v.get(k) for k in ("categoria", "lugar", "etiqueta", "descricao", "sobre", "dataSaida", "dataVolta",
                                   "preco", "parcelas")}
    itens = [b.get("texto") for b in v.get("blocos") or [] if isinstance(b, dict)]
    prompt = (
        f"Você escreve os textos do site de uma agência de viagens brasileira ({settings.agencia_nome or 'agência'}). "
        "Com os dados abaixo, escreva em português do Brasil, tom simpático e direto, sem exageros nem emojis:\n"
        "- descricao: uma linha curta para o card (ex.: \"7 noites · Aéreo e hotel\"), até 60 caracteres;\n"
        "- sobre: 2 ou 3 frases de apresentação do destino e da viagem;\n"
        "- etiqueta: continente, país ou região do destino (ex.: \"Nordeste\", \"Europa\");\n"
        "- incluso: o que está incluso, SÓ se aparecer nos dados (senão []);\n"
        "- dicas: condições ou observações que aparecem nos dados (senão \"\").\n"
        "Não invente preço, datas, hotel, nem itens inclusos.\n"
        f"Dados: {dados}\nOutros textos: {itens}"
    )
    try:
        r = ia.gerar_json([{"text": prompt}], ESQUEMA_TEXTO, temperatura=0.6)
    except ia.IANaoConfigurada as erro:
        raise SiteErro("Escrever com IA precisa da IA do MVO (ANTHROPIC_API_KEY ou GEMINI_API_KEY).") from erro
    except ia.CotaExcedida as erro:
        raise SiteErro(str(erro)) from erro
    except httpx.HTTPError as erro:
        raise SiteErro(f"A IA não respondeu agora: {erro}") from erro
    if not isinstance(r, dict):
        raise SiteErro("A IA respondeu algo estranho. Tente de novo.")
    return {"descricao": _texto(r.get("descricao"), 200), "sobre": _texto(r.get("sobre"), 3000),
            "etiqueta": _texto(r.get("etiqueta"), 60), "incluso": [_texto(x, 120) for x in r.get("incluso") or []][:15],
            "dicas": _texto(r.get("dicas"), 900)}


# ---------------------------------------------------------------- chave do Google AI do painel do site (config/ia)


def chave_ia_do_painel(db: Session) -> str:
    try:
        return obter(db, "config", "ia").get("geminiKey") or ""
    except SiteErro:
        return ""


def salvar_chave_ia_do_painel(db: Session, chave: str) -> None:
    corpo = {"fields": {"geminiKey": para_firestore((chave or "").strip())}}
    escrita = {"update": {"name": f"{_base()}/config/ia", **corpo},
               "updateTransforms": [{"fieldPath": "atualizadoEm", "setToServerValue": "REQUEST_TIME"}]}
    _pedir(db, "POST", _url() + ":commit", json={"writes": [escrita]})
