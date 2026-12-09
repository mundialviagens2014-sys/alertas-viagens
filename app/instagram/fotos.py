"""Fotos dos destinos para as artes: a agência envia, ou o MVO busca num banco de fotos grátis e guarda.

- Pixabay (o principal): banco de fotos grátis para uso comercial, sem precisar dar crédito. A chave é grátis e aparece
  na hora em pixabay.com/api/docs depois de criar a conta. Limite: 100 buscas por minuto; o Pixabay pede para guardar
  as buscas por 24 horas e baixar a foto escolhida (não usar o endereço deles direto) — é o que o MVO faz.
- Pexels: continua funcionando para quem já tem chave (em dez/2026 o Pexels parou de dar chaves novas).
- A foto escolhida é baixada e guardada no banco, então cada destino é buscado uma vez só. O crédito ("Foto: Fulano /
  Pixabay") fica guardado e vai na legenda, se a agência quiser.
- A mesma foto serve a todas as promoções do destino (chave = a cidade do aeroporto: GRU e CGH são São Paulo).
  Em pacote, hotel e cruzeiro vale o lugar ("Porto de Galinhas"), que é mais certeiro que o aeroporto.
"""
from __future__ import annotations

import hashlib
import io
import logging
import time
from urllib.parse import urlsplit

import httpx
from PIL import Image, ImageOps
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from .. import aeroportos
from ..models import FotoDestino, Promocao

log = logging.getLogger(__name__)
PEXELS_BUSCA = "https://api.pexels.com/v1/search"
PIXABAY_BUSCA = "https://pixabay.com/api/"
SERVICOS = {"pixabay": "Pixabay", "pexels": "Pexels"}
HOSTS = {"pixabay": ("pixabay.com", "cdn.pixabay.com"), "pexels": ("images.pexels.com",)}
PAGINAS = {"pixabay": "https://pixabay.com/", "pexels": "https://www.pexels.com/"}
LADO_MAX = 1600
TIMEOUT = 20
_buscas: dict[tuple, tuple[float, list[dict]]] = {}  # o Pixabay pede para guardar as buscas por 24 horas


class FotoFalhou(RuntimeError):
    """Mensagem em português, para mostrar na tela."""


def chave_e_nome(p: Promocao) -> tuple[str, str, str]:
    """(chave da foto, nome do lugar, texto da busca). Chave vazia: a promoção não diz o lugar."""
    lugar = (p.lugar or "").strip()
    if lugar and not p.passagem:
        return "lugar:" + aeroportos.sem_acento(lugar)[:70], lugar, lugar
    if p.destino:
        cidade = aeroportos.grupo(p.destino) or p.destino.upper()
        nome = aeroportos.nome_curto(cidade)
        busca = f"{nome} Brasil" if cidade in aeroportos.BRASIL or p.destino.upper() in aeroportos.BRASIL else nome
        return cidade, nome, busca
    if lugar:
        return "lugar:" + aeroportos.sem_acento(lugar)[:70], lugar, lugar
    return "", "", ""


def escolhida(db: Session, chave: str) -> FotoDestino | None:
    if not chave:
        return None
    return db.scalars(select(FotoDestino).where(FotoDestino.chave == chave, FotoDestino.escolhida.is_(True))
                      .order_by(FotoDestino.id.desc())).first()


def abrir(foto: FotoDestino | None) -> Image.Image | None:
    if foto is None:
        return None
    try:
        return Image.open(io.BytesIO(foto.dados))
    except OSError:
        return None


def reduzir(dados: bytes) -> tuple[bytes, int, int]:
    """Qualquer imagem → JPEG de até 1600 px no lado maior (o que as artes precisam, sem pesar no banco)."""
    try:
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(dados))).convert("RGB")
    except (OSError, ValueError, Image.DecompressionBombError) as e:
        raise FotoFalhou("O arquivo não é uma imagem que o sistema consiga abrir (use JPG ou PNG).") from e
    img.thumbnail((LADO_MAX, LADO_MAX), Image.LANCZOS)
    saida = io.BytesIO()
    img.save(saida, "JPEG", quality=86, optimize=True)
    return saida.getvalue(), img.width, img.height


def guardar(db: Session, chave: str, nome: str, dados: bytes, fonte: str = "agencia", credito: str | None = None,
            link: str | None = None, externo_id: str | None = None) -> FotoDestino:
    """Guarda a foto e faz dela a escolhida do destino (as outras continuam guardadas, para voltar)."""
    jpeg, largura, altura = reduzir(dados)
    db.execute(update(FotoDestino).where(FotoDestino.chave == chave).values(escolhida=False))
    foto = FotoDestino(chave=chave, nome=nome[:120], fonte=fonte, credito=credito, link=link, externo_id=externo_id,
                       largura=largura, altura=altura, dados=jpeg, escolhida=True)
    db.add(foto)
    db.flush()
    return foto


def escolher_guardada(db: Session, foto_id: int) -> FotoDestino | None:
    foto = db.get(FotoDestino, foto_id)
    if foto:
        db.execute(update(FotoDestino).where(FotoDestino.chave == foto.chave).values(escolhida=False))
        foto.escolhida = True
        db.flush()
    return foto


def guardadas(db: Session, chave: str) -> list[FotoDestino]:
    return list(db.scalars(select(FotoDestino).where(FotoDestino.chave == chave).order_by(FotoDestino.id.desc())))


# ---------------------------------------------------------------- banco de fotos (Pixabay ou Pexels)


def servico(conf: dict | str) -> tuple[str, str]:
    """("pixabay", chave): o banco de fotos configurado. Pixabay primeiro; Pexels para quem já tinha chave."""
    if isinstance(conf, str):  # só a chave do Pexels (jeito antigo)
        return ("pexels", conf) if conf else ("", "")
    for nome in ("pixabay", "pexels"):
        if conf.get(nome):
            return nome, conf[nome]
    return "", ""


def buscar_fotos(conf: dict | str, busca: str, quantidade: int = 12, cliente_http: httpx.Client | None = None,
                 retrato: bool = True) -> list[dict]:
    """Fotos do banco configurado. `retrato`: em pé primeiro (as artes); False: deitadas (a foto do carrossel)."""
    nome, chave_api = servico(conf)
    if not nome:
        raise FotoFalhou("Falta a chave do banco de fotos (Pixabay, grátis) em Configurações → Instagram.")
    lembrar = (nome, hashlib.sha1(chave_api.encode()).hexdigest()[:10], busca.strip().lower(), quantidade, retrato)
    guardada = _buscas.get(lembrar)
    if guardada and time.time() - guardada[0] < 24 * 3600:
        return guardada[1]
    buscar = buscar_pixabay if nome == "pixabay" else buscar_pexels
    achadas = buscar(chave_api, busca, quantidade, cliente_http, retrato)
    if len(_buscas) > 300:
        _buscas.clear()
    _buscas[lembrar] = (time.time(), achadas)
    return achadas


def endereco_valido(nome_servico: str, endereco: str) -> bool:
    """Só baixa foto do próprio banco de fotos (o endereço vem da tela)."""
    partes = urlsplit(endereco or "")
    return partes.scheme == "https" and partes.hostname in HOSTS.get(nome_servico, ())


def baixar(db: Session, chave: str, nome: str, opcao: dict, nome_servico: str = "",
           cliente_http: httpx.Client | None = None) -> FotoDestino:
    """Baixa a foto escolhida do banco de fotos e guarda como a foto do destino."""
    nome_servico = nome_servico or opcao.get("servico") or "pexels"
    rotulo = SERVICOS.get(nome_servico, nome_servico)
    cliente = cliente_http or httpx.Client(timeout=TIMEOUT, follow_redirects=True)
    try:
        r = cliente.get(opcao["foto"])
    except httpx.HTTPError as e:
        raise FotoFalhou(f"Não consegui baixar a foto do {rotulo} agora. Tente de novo.") from e
    finally:
        if cliente_http is None:
            cliente.close()
    if r.status_code != 200:
        raise FotoFalhou(f"O {rotulo} não entregou a foto ({r.status_code}).")
    credito = f"Foto: {opcao['fotografo']} / {rotulo}" if opcao.get("fotografo") else f"Foto: {rotulo}"
    link = opcao.get("link") or ""
    return guardar(db, chave, nome, r.content, fonte=nome_servico, credito=credito[:200],
                   link=link[:400] if link.startswith(PAGINAS.get(nome_servico, "-")) else None,
                   externo_id=opcao.get("id"))


# ---------------------------------------------------------------- Pixabay


def _erro_pixabay(r: httpx.Response) -> str:
    if r.status_code in (400, 401, 403) and "key" in (r.text or "").lower():
        return "O Pixabay recusou a chave. Confira a chave em Configurações → Instagram."
    if r.status_code == 429:
        return "O limite de buscas do Pixabay deste minuto acabou. Tente daqui a pouco."
    return f"O Pixabay respondeu com erro ({r.status_code})."


def buscar_pixabay(chave_api: str, busca: str, quantidade: int = 12, cliente_http: httpx.Client | None = None,
                   retrato: bool | None = True) -> list[dict]:
    """Fotos do Pixabay para a busca, no mesmo formato das do Pexels."""
    params = {"key": chave_api, "q": busca[:100], "lang": "pt", "image_type": "photo", "safesearch": "true",
              "order": "popular", "per_page": max(3, min(quantidade, 200)), "min_width": 960}
    params["orientation"] = "all" if retrato is None else ("vertical" if retrato else "horizontal")
    cliente = cliente_http or httpx.Client(timeout=TIMEOUT)
    try:
        r = cliente.get(PIXABAY_BUSCA, params=params)
    except httpx.HTTPError as e:
        raise FotoFalhou("Não consegui falar com o Pixabay agora. Tente de novo em instantes.") from e
    finally:
        if cliente_http is None:
            cliente.close()
    if r.status_code != 200:
        raise FotoFalhou(_erro_pixabay(r))
    fotos = []
    for h in (r.json().get("hits") or []):
        grande = h.get("largeImageURL") or h.get("webformatURL")
        if not grande:
            continue
        fotos.append({
            "id": str(h.get("id")), "servico": "pixabay", "foto": grande,
            "miniatura": h.get("webformatURL") or h.get("previewURL") or grande,
            "fotografo": (h.get("user") or "").strip(), "link": h.get("pageURL") or "",
            "largura": h.get("imageWidth") or 0, "altura": h.get("imageHeight") or 0, "alt": h.get("tags") or "",
        })
    if not fotos and params["orientation"] != "all":  # nenhuma na orientação pedida: tenta em qualquer uma
        return buscar_pixabay(chave_api, busca, quantidade, cliente_http, retrato=None)
    return fotos[:quantidade]


# ---------------------------------------------------------------- Pexels


def _erro_pexels(r: httpx.Response) -> str:
    if r.status_code in (401, 403):
        return "O Pexels recusou a chave. Confira a chave em Configurações → Instagram."
    if r.status_code == 429:
        return "O limite de buscas do Pexels desta hora acabou (200 por hora). Tente daqui a pouco."
    return f"O Pexels respondeu com erro ({r.status_code})."


def buscar_pexels(chave_api: str, busca: str, quantidade: int = 12, cliente_http: httpx.Client | None = None,
                  retrato: bool | None = True) -> list[dict]:
    """Fotos do Pexels para a busca: [{id, foto (para baixar), miniatura, fotografo, link, largura, altura, alt}]."""
    if not chave_api:
        raise FotoFalhou("Falta a chave do Pexels em Configurações → Instagram.")
    params = {"query": busca, "per_page": quantidade, "locale": "pt-BR", "size": "large"}
    if retrato is not None:
        params["orientation"] = "portrait" if retrato else "landscape"
    cliente = cliente_http or httpx.Client(timeout=TIMEOUT)
    try:
        r = cliente.get(PEXELS_BUSCA, params=params, headers={"Authorization": chave_api})
    except httpx.HTTPError as e:
        raise FotoFalhou("Não consegui falar com o Pexels agora. Tente de novo em instantes.") from e
    finally:
        if cliente_http is None:
            cliente.close()
    if r.status_code != 200:
        raise FotoFalhou(_erro_pexels(r))
    fotos = []
    for f in (r.json().get("photos") or []):
        src = f.get("src") or {}
        original = src.get("original") or src.get("large2x")
        if not original:
            continue
        base = original.split("?")[0]
        fotos.append({
            "id": str(f.get("id")), "servico": "pexels", "foto": f"{base}?auto=compress&cs=tinysrgb&w={LADO_MAX}",
            "miniatura": src.get("medium") or src.get("small") or f"{base}?auto=compress&cs=tinysrgb&h=350",
            "fotografo": (f.get("photographer") or "").strip(), "link": f.get("url") or "",
            "largura": f.get("width") or 0, "altura": f.get("height") or 0, "alt": f.get("alt") or "",
        })
    if not fotos and retrato is not None:  # nenhuma na orientação pedida: tenta sem a orientação
        return buscar_pexels(chave_api, busca, quantidade, cliente_http, retrato=None)
    return fotos


def baixar_pexels(db: Session, chave: str, nome: str, opcao: dict, cliente_http: httpx.Client | None = None) -> FotoDestino:
    return baixar(db, chave, nome, opcao, "pexels", cliente_http)


def foto_da_promocao(db: Session, p: Promocao, conf: dict | str = "", buscar: bool = True,
                     cliente_http: httpx.Client | None = None) -> FotoDestino | None:
    """A foto escolhida do destino; sem foto guardada e com o banco de fotos configurado, busca, guarda e devolve a
    primeira. Falha no banco de fotos não impede a arte (sai com o fundo da marca): fica só no log."""
    chave, nome, busca = chave_e_nome(p)
    foto = escolhida(db, chave)
    nome_servico, _ = servico(conf)
    if foto or not (buscar and chave and nome_servico):
        return foto
    try:
        opcoes = buscar_fotos(conf, busca, quantidade=5, cliente_http=cliente_http)
        if opcoes:
            return baixar(db, chave, nome, opcoes[0], nome_servico, cliente_http=cliente_http)
    except FotoFalhou as e:
        log.warning("Foto de %s: %s", nome, e)
    return None
