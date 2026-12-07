"""Fotos dos destinos para as artes: a agência envia, ou o MVO busca no Pexels e guarda.

- Pexels: banco de fotos grátis para uso comercial (licença do Pexels), com chave grátis (pexels.com/api) e limite de
  200 buscas por hora. A foto escolhida é baixada e guardada no banco, então cada destino é buscado uma vez só.
  O crédito ("Foto: Fulano / Pexels") fica guardado e vai na legenda, se a agência quiser.
- A mesma foto serve a todas as promoções do destino (chave = a cidade do aeroporto: GRU e CGH são São Paulo).
  Em pacote, hotel e cruzeiro vale o lugar ("Porto de Galinhas"), que é mais certeiro que o aeroporto.
"""
from __future__ import annotations

import io
import logging

import httpx
from PIL import Image, ImageOps
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from .. import aeroportos
from ..models import FotoDestino, Promocao

log = logging.getLogger(__name__)
PEXELS_BUSCA = "https://api.pexels.com/v1/search"
LADO_MAX = 1600
TIMEOUT = 20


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


# ---------------------------------------------------------------- Pexels


def _erro_pexels(r: httpx.Response) -> str:
    if r.status_code in (401, 403):
        return "O Pexels recusou a chave. Confira a chave em Configurações → Instagram."
    if r.status_code == 429:
        return "O limite de buscas do Pexels desta hora acabou (200 por hora). Tente daqui a pouco."
    return f"O Pexels respondeu com erro ({r.status_code})."


def buscar_pexels(chave_api: str, busca: str, quantidade: int = 12, cliente_http: httpx.Client | None = None,
                  retrato: bool = True) -> list[dict]:
    """Fotos do Pexels para a busca: [{id, foto (para baixar), miniatura, fotografo, link, largura, altura, alt}]."""
    if not chave_api:
        raise FotoFalhou("Falta a chave do Pexels (grátis em pexels.com/api) em Configurações → Instagram.")
    params = {"query": busca, "per_page": quantidade, "locale": "pt-BR", "size": "large"}
    if retrato:
        params["orientation"] = "portrait"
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
            "id": str(f.get("id")), "foto": f"{base}?auto=compress&cs=tinysrgb&w={LADO_MAX}",
            "miniatura": src.get("medium") or src.get("small") or f"{base}?auto=compress&cs=tinysrgb&h=350",
            "fotografo": (f.get("photographer") or "").strip(), "link": f.get("url") or "",
            "largura": f.get("width") or 0, "altura": f.get("height") or 0, "alt": f.get("alt") or "",
        })
    if not fotos and retrato:  # poucos resultados em pé: tenta sem a orientação
        return buscar_pexels(chave_api, busca, quantidade, cliente_http, retrato=False)
    return fotos


def baixar_pexels(db: Session, chave: str, nome: str, opcao: dict, cliente_http: httpx.Client | None = None) -> FotoDestino:
    cliente = cliente_http or httpx.Client(timeout=TIMEOUT, follow_redirects=True)
    try:
        r = cliente.get(opcao["foto"])
    except httpx.HTTPError as e:
        raise FotoFalhou("Não consegui baixar a foto do Pexels agora. Tente de novo.") from e
    finally:
        if cliente_http is None:
            cliente.close()
    if r.status_code != 200:
        raise FotoFalhou(f"O Pexels não entregou a foto ({r.status_code}).")
    credito = f"Foto: {opcao['fotografo']} / Pexels" if opcao.get("fotografo") else "Foto: Pexels"
    return guardar(db, chave, nome, r.content, fonte="pexels", credito=credito[:200], link=(opcao.get("link") or "")[:400],
                   externo_id=opcao.get("id"))


def foto_da_promocao(db: Session, p: Promocao, chave_pexels: str = "", buscar: bool = True,
                     cliente_http: httpx.Client | None = None) -> FotoDestino | None:
    """A foto escolhida do destino; sem foto guardada e com a chave do Pexels, busca, guarda e devolve a primeira.
    Falha no Pexels não impede a arte (sai com o fundo da marca): fica só no log."""
    chave, nome, busca = chave_e_nome(p)
    foto = escolhida(db, chave)
    if foto or not (buscar and chave and chave_pexels):
        return foto
    try:
        opcoes = buscar_pexels(chave_pexels, busca, quantidade=5, cliente_http=cliente_http)
        if opcoes:
            return baixar_pexels(db, chave, nome, opcoes[0], cliente_http=cliente_http)
    except FotoFalhou as e:
        log.warning("Foto de %s: %s", nome, e)
    return None
