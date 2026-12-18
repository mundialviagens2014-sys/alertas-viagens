"""Fotos dos destinos para as artes: a agência envia, ou o MVO busca num banco de fotos grátis e guarda.

- Pixabay (o principal): banco de fotos grátis para uso comercial, sem precisar dar crédito. A chave é grátis e aparece
  na hora em pixabay.com/api/docs depois de criar a conta. Limite: 100 buscas por minuto; o Pixabay pede para guardar
  as buscas por 24 horas e baixar a foto escolhida (não usar o endereço deles direto) — é o que o MVO faz.
- Pexels: continua funcionando para quem já tem chave (em dez/2026 o Pexels parou de dar chaves novas).
- Unsplash: chave grátis (unsplash.com/developers, 50 buscas por hora no modo de teste). A Unsplash pede crédito ao
  fotógrafo e um aviso de download quando a foto é escolhida — o MVO faz os dois.
- Wikimedia Commons e Flickr (pelo Openverse): sem chave, é só ligar. Só entram fotos com licença que deixa usar
  comercialmente e editar (domínio público, CC0, CC BY, CC BY-SA). Nas CC BY o crédito vai sempre na legenda.
- Com vários bancos ligados, a busca é feita em todos ao mesmo tempo e os resultados vêm misturados.
- A foto escolhida é baixada e guardada no banco, então cada destino é buscado uma vez só. O crédito ("Foto: Fulano /
  Pixabay") fica guardado e vai na legenda, se a agência quiser.
- A mesma foto serve a todas as promoções do destino (chave = a cidade do aeroporto: GRU e CGH são São Paulo).
  Em pacote, hotel e cruzeiro vale o lugar ("Porto de Galinhas"), que é mais certeiro que o aeroporto.
"""
from __future__ import annotations

import hashlib
import html
import io
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

import httpx
from PIL import Image, ImageOps
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from .. import aeroportos
from ..models import FotoDestino, PostInstagram, Promocao

log = logging.getLogger(__name__)
PEXELS_BUSCA = "https://api.pexels.com/v1/search"
PIXABAY_BUSCA = "https://pixabay.com/api/"
UNSPLASH_BUSCA = "https://api.unsplash.com/search/photos"
WIKIMEDIA_API = "https://commons.wikimedia.org/w/api.php"
OPENVERSE_BUSCA = "https://api.openverse.org/v1/images/"
SERVICOS = {"pixabay": "Pixabay", "pexels": "Pexels", "unsplash": "Unsplash", "wikimedia": "Wikimedia Commons",
            "openverse": "Flickr"}
ORDEM = ("unsplash", "pixabay", "pexels", "openverse", "wikimedia")   # ordem de preferência na mistura (18/12: Unsplash na frente)
COM_CHAVE = ("pixabay", "pexels", "unsplash")    # os outros não precisam de chave: só ligar ("1")
HOSTS = {"pixabay": ("pixabay.com", "cdn.pixabay.com"), "pexels": ("images.pexels.com",),
         "unsplash": ("images.unsplash.com",), "wikimedia": ("upload.wikimedia.org", "thumb.wikimedia.org"),
         "openverse": ("live.staticflickr.com",)}
PAGINAS = {"pixabay": "https://pixabay.com/", "pexels": "https://www.pexels.com/", "unsplash": "https://unsplash.com/",
           "wikimedia": "https://commons.wikimedia.org/", "openverse": "https://www.flickr.com/"}
AGENTE = "MVO/1.0 (sistema de agencia de viagens; busca de fotos de destinos)"   # a Wikimedia pede um nome
_opcoes: dict[tuple[str, str], tuple[float, dict]] = {}   # licença e aviso de download de cada foto buscada
LADO_MAX = 1600
MAX_PRE = 5   # 18/12: até 5 fotos pré-selecionadas por destino; com elas, o automático só usa estas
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
        aberta = Image.open(io.BytesIO(dados))
        # JPEG grande: o Pillow já abre reduzido (gasta uma fração da memória; o servidor tem só 512 MB)
        aberta.draft("RGB", (LADO_MAX, LADO_MAX))
        img = ImageOps.exif_transpose(aberta).convert("RGB")
    except (OSError, ValueError, Image.DecompressionBombError) as e:
        raise FotoFalhou("O arquivo não é uma imagem que o sistema consiga abrir (use JPG ou PNG).") from e
    img.thumbnail((LADO_MAX, LADO_MAX), Image.LANCZOS)
    saida = io.BytesIO()
    img.save(saida, "JPEG", quality=86)
    largura, altura = img.width, img.height
    img.close()
    aberta.close()
    return saida.getvalue(), largura, altura


def guardar(db: Session, chave: str, nome: str, dados: bytes, fonte: str = "agencia", credito: str | None = None,
            link: str | None = None, externo_id: str | None = None, pre: bool = False) -> FotoDestino:
    """Guarda a foto e faz dela a escolhida do destino (as outras continuam guardadas, para voltar).
    `pre`: a foto entra na pré-seleção do destino e só vira a principal se o destino ainda não tiver uma."""
    if pre:
        checar_limite(db, chave)
    jpeg, largura, altura = reduzir(dados)
    principal = not pre or escolhida(db, chave) is None
    if principal:
        db.execute(update(FotoDestino).where(FotoDestino.chave == chave).values(escolhida=False))
    foto = FotoDestino(chave=chave, nome=nome[:120], fonte=fonte, credito=credito, link=link, externo_id=externo_id,
                       largura=largura, altura=altura, dados=jpeg, escolhida=principal, pre=pre)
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


# ---------------------------------------------------------------- pré-seleção por destino
# A equipe escolhe com calma as fotos de cada destino (Instagram → Fotos dos destinos), antes de a promoção
# aparecer. A principal é a que abre na tela da arte; o automático reveza entre as pré-selecionadas.


def pre_selecionadas(db: Session, chave: str) -> list[FotoDestino]:
    """As fotos pré-selecionadas do destino, a principal primeiro."""
    if not chave:
        return []
    return list(db.scalars(select(FotoDestino).where(FotoDestino.chave == chave, FotoDestino.pre.is_(True))
                           .order_by(FotoDestino.escolhida.desc(), FotoDestino.id)))


def checar_limite(db: Session, chave: str, novas: int = 1) -> None:
    """Cada destino aceita até MAX_PRE fotos pré-selecionadas."""
    if len(pre_selecionadas(db, chave)) + novas > MAX_PRE:
        raise FotoFalhou(f"Cada destino aceita até {MAX_PRE} fotos pré-selecionadas. Tire uma antes de incluir outra.")


def incluir_na_pre(db: Session, foto: FotoDestino) -> None:
    if not foto.pre:
        checar_limite(db, foto.chave)
    foto.pre = True
    if escolhida(db, foto.chave) is None:
        foto.escolhida = True
    db.flush()


def tirar_da_pre(db: Session, foto: FotoDestino) -> None:
    """Tira a foto da pré-seleção (continua guardada). Se era a principal, a principal passa a ser outra
    pré-selecionada, quando houver."""
    foto.pre = False
    db.flush()
    if foto.escolhida:
        outras = pre_selecionadas(db, foto.chave)
        if outras:
            foto.escolhida = False
            outras[0].escolhida = True
            db.flush()


def tornar_principal(db: Session, foto: FotoDestino) -> None:
    if not foto.pre:
        checar_limite(db, foto.chave)
    db.execute(update(FotoDestino).where(FotoDestino.chave == foto.chave).values(escolhida=False))
    foto.escolhida = True
    foto.pre = True
    db.flush()


def foto_da_vez(db: Session, chave: str) -> FotoDestino | None:
    """Entre as pré-selecionadas do destino, a que está há mais tempo sem ir num post (a nunca usada primeiro).
    Desde 18/12, com uma ou mais pré-selecionadas o automático usa só elas (mesmo que a principal seja outra).
    None quando o destino não tem nenhuma: aí vale a principal."""
    opcoes = pre_selecionadas(db, chave)
    if not opcoes:
        return None
    if len(opcoes) == 1:
        return opcoes[0]
    usos = dict(db.execute(select(PostInstagram.foto_id, func.max(PostInstagram.id)).where(
        PostInstagram.foto_id.in_([f.id for f in opcoes])).group_by(PostInstagram.foto_id)).all())
    return min(opcoes, key=lambda f: (usos.get(f.id, 0), not f.escolhida, f.id))


def chave_do_lugar(texto: str) -> tuple[str, str, str]:
    """(chave, nome, busca) de um destino digitado: a cidade do aeroporto, quando o sistema conhece; senão o
    próprio lugar ("Porto de Galinhas"), como nos pacotes e hotéis."""
    texto = " ".join((texto or "").split())[:70]
    if not texto:
        return "", "", ""
    codigo = aeroportos.resolver(texto)
    if codigo:
        cidade = aeroportos.grupo(codigo) or codigo
        nome = aeroportos.nome_curto(cidade)
        return cidade, nome, f"{nome} Brasil" if cidade in aeroportos.BRASIL or codigo in aeroportos.BRASIL else nome
    return "lugar:" + aeroportos.sem_acento(texto), texto, texto


def lugar_da_chave(db: Session, chave: str) -> tuple[str, str]:
    """(nome, busca) de uma chave de foto já conhecida ("LIS" ou "lugar:porto de galinhas")."""
    if chave.startswith("lugar:"):
        nome = db.scalar(select(FotoDestino.nome).where(FotoDestino.chave == chave).order_by(FotoDestino.id.desc()))
        nome = nome or chave.removeprefix("lugar:").title()
        return nome, nome
    nome = aeroportos.nome_curto(chave)
    return nome, f"{nome} Brasil" if chave in aeroportos.BRASIL else nome


# ---------------------------------------------------------------- bancos de fotos


def ligados(conf: dict | str) -> list[tuple[str, str]]:
    """[(banco, chave)] dos bancos configurados, na ordem de preferência. Wikimedia e Openverse: chave = "1"."""
    if isinstance(conf, str):  # só a chave do Pexels (jeito antigo)
        return [("pexels", conf)] if conf else []
    return [(nome, conf[nome]) for nome in ORDEM if em_uso(conf, nome)]


def em_uso(conf: dict, nome: str) -> bool:
    """Este banco entra nas buscas? Com chave: tem a chave e o liga/desliga não está desligado. Sem chave: ligado."""
    if nome in COM_CHAVE:
        return bool(conf.get(nome)) and conf.get("usar_" + nome, "1") != "0"
    return conf.get(nome) == "1"


def cartoes(conf: dict) -> list[dict]:
    """Os bancos para os cartões de liga/desliga de Configurações → Instagram, na ordem de preferência."""
    sobre = {"unsplash": "Fotos muito bonitas. Chave grátis; o nome do fotógrafo vai na legenda.",
             "pixabay": "Chave grátis, sem crédito obrigatório.",
             "pexels": "Só para quem já tem chave (o Pexels parou de dar chaves novas).",
             "openverse": "Fotos de viajantes do mundo todo, pelo Openverse. Sem chave.",
             "wikimedia": "Cidades, igrejas e pontos turísticos. Sem chave."}
    saida = []
    for nome in ORDEM:
        com_chave = nome in COM_CHAVE
        campo = "usar_" + nome if com_chave else nome
        marcado = conf.get(campo, "1" if com_chave else "0") == "1"
        falta = com_chave and not conf.get(nome)
        saida.append({"nome": nome, "titulo": SERVICOS[nome], "sobre": sobre[nome], "campo": campo, "marcado": marcado,
                      "com_chave": com_chave, "falta_chave": falta, "em_uso": em_uso(conf, nome),
                      "situacao": "falta a chave" if falta and marcado else "em uso" if marcado else "desligado"})
    return saida


def servico(conf: dict | str) -> tuple[str, str]:
    """O primeiro banco de fotos ligado (vazio: nenhum). Serve para saber se há algum banco."""
    lista = ligados(conf)
    return lista[0] if lista else ("", "")


def nome_bancos(conf: dict | str) -> str:
    """"Pixabay", "Pixabay e Unsplash", "Pixabay, Unsplash e Wikimedia Commons"; vazio sem banco."""
    nomes = [SERVICOS[n] for n, _ in ligados(conf)]
    return nomes[0] if len(nomes) == 1 else (", ".join(nomes[:-1]) + " e " + nomes[-1]) if nomes else ""


def _buscar_num(nome: str, chave_api: str, busca: str, quantidade: int, cliente_http, retrato: bool) -> list[dict]:
    lembrar = (nome, hashlib.sha1(chave_api.encode()).hexdigest()[:10], busca.strip().lower(), quantidade, retrato)
    guardada = _buscas.get(lembrar)
    if guardada and time.time() - guardada[0] < 24 * 3600:
        return guardada[1]
    buscar = {"pixabay": buscar_pixabay, "pexels": buscar_pexels, "unsplash": buscar_unsplash,
              "wikimedia": buscar_wikimedia, "openverse": buscar_openverse}[nome]
    achadas = buscar(chave_api, busca, quantidade, cliente_http, retrato)
    if len(_buscas) > 300:
        _buscas.clear()
    _buscas[lembrar] = (time.time(), achadas)
    return achadas


def buscar_fotos(conf: dict | str, busca: str, quantidade: int = 12, cliente_http: httpx.Client | None = None,
                 retrato: bool = True) -> list[dict]:
    """Fotos de todos os bancos ligados, misturadas (uma de cada banco por vez). `retrato`: em pé primeiro (as
    artes); False: deitadas (a foto do carrossel). Um banco fora do ar não atrapalha os outros."""
    bancos = ligados(conf)
    if not bancos:
        raise FotoFalhou("Falta ligar um banco de fotos (Pixabay, Unsplash, Wikimedia…) em Configurações → Instagram.")

    def um(banco):
        try:
            return _buscar_num(banco[0], banco[1], busca, quantidade, cliente_http, retrato), None
        except FotoFalhou as e:
            log.warning("Fotos (%s) '%s': %s", banco[0], busca, e)
            return [], e

    if len(bancos) == 1:
        resultados = [um(bancos[0])]
    else:
        with ThreadPoolExecutor(max_workers=len(bancos)) as grupo:
            resultados = list(grupo.map(um, bancos))
    listas = [r for r, _ in resultados]
    if not any(listas):
        erros = [e for _, e in resultados if e]
        if erros and len(erros) == len(bancos):
            raise erros[0]
        return []
    misturadas = [f for grupo in zip_longest_sem_vazio(listas) for f in grupo]
    limite = quantidade if len(bancos) == 1 else max(quantidade, min(len(misturadas), quantidade * 2))
    agora = time.time()
    if len(_opcoes) > 2000:
        _opcoes.clear()
    for f in misturadas:
        _opcoes[(f["servico"], f["id"])] = (agora, dict(f))
    # o aviso de download (Unsplash) leva a chave: fica só no servidor
    return [{k: v for k, v in f.items() if k != "aviso"} for f in misturadas[:limite]]


def buscar_no_banco(conf: dict, nome: str, busca: str, quantidade: int = 18,
                    cliente_http: httpx.Client | None = None) -> list[dict]:
    """A busca num banco só (o modal do cartão de cada banco em Configurações → Instagram)."""
    if nome not in SERVICOS:
        raise FotoFalhou("Banco de fotos desconhecido.")
    if nome in COM_CHAVE and not conf.get(nome):
        raise FotoFalhou(f"Falta colar a chave do {SERVICOS[nome]} em Configurações → Instagram.")
    if not em_uso(conf, nome):
        raise FotoFalhou(f"O {SERVICOS[nome]} está desligado. Ligue a chave do cartão para buscar nele.")
    so_ele = {nome: conf[nome]} if nome in COM_CHAVE else {nome: "1"}
    return buscar_fotos(so_ele, busca, quantidade=quantidade, cliente_http=cliente_http)


def zip_longest_sem_vazio(listas: list[list]) -> list[list]:
    """[[a1, a2], [b1]] → [[a1, b1], [a2]]."""
    maior = max((len(l) for l in listas), default=0)
    return [[l[i] for l in listas if i < len(l)] for i in range(maior)]


def opcao_guardada(nome_servico: str, externo_id: str) -> dict:
    """O que a busca soube da foto (licença, aviso de download), para quando a tela manda só o endereço."""
    guardada = _opcoes.get((nome_servico, externo_id or ""))
    return dict(guardada[1]) if guardada and time.time() - guardada[0] < 24 * 3600 else {}


def credito(opcao: dict, nome_servico: str) -> str:
    """"Foto: Fulano / Pixabay"; com licença: "Foto: Fulano / Wikimedia Commons (CC BY-SA 4.0)"."""
    rotulo = SERVICOS.get(nome_servico, nome_servico)
    licenca = opcao.get("licenca") or opcao_guardada(nome_servico, opcao.get("id", "")).get("licenca") or ""
    texto = f"Foto: {opcao['fotografo']} / {rotulo}" if opcao.get("fotografo") else f"Foto: {rotulo}"
    return (texto + (f" ({licenca})" if licenca else ""))[:200]


def credito_obrigatorio(foto) -> bool:
    """A licença exige o nome do autor (CC BY, CC BY-SA) ou o banco pede (Unsplash): vai na legenda sempre."""
    if foto is None or not foto.credito:
        return False
    return foto.fonte == "unsplash" or (foto.fonte in ("wikimedia", "openverse") and "BY" in foto.credito.upper())


def avisar_download(opcao: dict, nome_servico: str, cliente_http: httpx.Client | None = None) -> None:
    """A Unsplash pede um aviso quando a foto é usada (conta para o fotógrafo). Falha aqui não impede nada."""
    aviso = opcao.get("aviso") or opcao_guardada(nome_servico, opcao.get("id", "")).get("aviso")
    if nome_servico != "unsplash" or not aviso or urlsplit(aviso).hostname != "api.unsplash.com":
        return
    cliente = cliente_http or httpx.Client(timeout=TIMEOUT)
    try:
        cliente.get(aviso)
    except httpx.HTTPError as e:
        log.warning("Unsplash: aviso de download falhou: %s", e)
    finally:
        if cliente_http is None:
            cliente.close()


def endereco_valido(nome_servico: str, endereco: str) -> bool:
    """Só baixa foto do próprio banco de fotos (o endereço vem da tela)."""
    partes = urlsplit(endereco or "")
    return partes.scheme == "https" and partes.hostname in HOSTS.get(nome_servico, ())


def baixar(db: Session, chave: str, nome: str, opcao: dict, nome_servico: str = "",
           cliente_http: httpx.Client | None = None, pre: bool = False) -> FotoDestino:
    """Baixa a foto escolhida do banco de fotos e guarda como a foto do destino (`pre`: na pré-seleção)."""
    nome_servico = nome_servico or opcao.get("servico") or "pexels"
    rotulo = SERVICOS.get(nome_servico, nome_servico)
    cliente = cliente_http or httpx.Client(timeout=TIMEOUT, follow_redirects=True, headers={"User-Agent": AGENTE})
    try:
        r = cliente.get(opcao["foto"])
    except httpx.HTTPError as e:
        raise FotoFalhou(f"Não consegui baixar a foto do {rotulo} agora. Tente de novo.") from e
    finally:
        if cliente_http is None:
            cliente.close()
    if r.status_code != 200:
        raise FotoFalhou(f"O {rotulo} não entregou a foto ({r.status_code}).")
    if len(r.content) > 15 * 1024 * 1024:
        raise FotoFalhou(f"A foto do {rotulo} é grande demais. Escolha outra.")
    avisar_download(opcao, nome_servico, cliente_http)
    link = opcao.get("link") or ""
    return guardar(db, chave, nome, r.content, fonte=nome_servico, credito=credito(opcao, nome_servico),
                   link=link[:400] if link.startswith(PAGINAS.get(nome_servico, "-")) else None,
                   externo_id=opcao.get("id"), pre=pre)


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


# ---------------------------------------------------------------- Unsplash


def buscar_unsplash(chave_api: str, busca: str, quantidade: int = 12, cliente_http: httpx.Client | None = None,
                    retrato: bool | None = True) -> list[dict]:
    params = {"query": busca[:100], "per_page": max(3, min(quantidade, 30)), "content_filter": "high", "lang": "pt"}
    if retrato is not None:
        params["orientation"] = "portrait" if retrato else "landscape"
    cliente = cliente_http or httpx.Client(timeout=TIMEOUT)
    try:
        r = cliente.get(UNSPLASH_BUSCA, params=params, headers={"Authorization": f"Client-ID {chave_api}",
                                                                 "Accept-Version": "v1"})
    except httpx.HTTPError as e:
        raise FotoFalhou("Não consegui falar com a Unsplash agora. Tente de novo em instantes.") from e
    finally:
        if cliente_http is None:
            cliente.close()
    if r.status_code in (401, 403):
        raise FotoFalhou("A Unsplash recusou a chave (ou o limite desta hora acabou). Confira em Configurações → Instagram.")
    if r.status_code != 200:
        raise FotoFalhou(f"A Unsplash respondeu com erro ({r.status_code}).")
    fotos = []
    for f in (r.json().get("results") or []):
        urls, links, autor = f.get("urls") or {}, f.get("links") or {}, f.get("user") or {}
        bruta = urls.get("raw") or urls.get("full")
        if not bruta:
            continue
        aviso = links.get("download_location") or ""
        fotos.append({
            "id": str(f.get("id")), "servico": "unsplash",
            "foto": f"{bruta}{'&' if '?' in bruta else '?'}w={LADO_MAX}&h={LADO_MAX}&q=80&fm=jpg&fit=max",
            "miniatura": urls.get("small") or urls.get("thumb") or bruta, "fotografo": (autor.get("name") or "").strip(),
            "link": (links.get("html") or "") + "?utm_source=mvo&utm_medium=referral",
            "largura": f.get("width") or 0, "altura": f.get("height") or 0, "alt": f.get("alt_description") or "",
            "aviso": f"{aviso}{'&' if '?' in aviso else '?'}client_id={chave_api}" if aviso else "",
        })
    if not fotos and retrato is not None:
        return buscar_unsplash(chave_api, busca, quantidade, cliente_http, retrato=None)
    return fotos


# ---------------------------------------------------------------- Wikimedia Commons (sem chave)

LICENCA_LIVRE = re.compile(r"^(cc0|public domain|pd\b.*|domínio público|cc by(-sa)? \d(\.\d)?.*)$", re.IGNORECASE)


def _sem_html(texto: str | None) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", texto or ""))).strip()


def buscar_wikimedia(chave_api: str, busca: str, quantidade: int = 12, cliente_http: httpx.Client | None = None,
                     retrato: bool | None = True) -> list[dict]:
    """Fotos do Wikimedia Commons com licença livre para uso comercial e edição (sem NC nem ND)."""
    params = {"action": "query", "format": "json", "generator": "search", "gsrnamespace": "6",
              "gsrsearch": f"{busca[:100]} filetype:bitmap", "gsrlimit": str(min(50, quantidade * 3)),
              "prop": "imageinfo", "iiprop": "url|size|extmetadata|mime", "iiurlwidth": str(LADO_MAX),
              "iiextmetadatafilter": "LicenseShortName|Artist|ImageDescription|ObjectName"}
    cliente = cliente_http or httpx.Client(timeout=TIMEOUT)
    try:
        r = cliente.get(WIKIMEDIA_API, params=params, headers={"User-Agent": AGENTE})
    except httpx.HTTPError as e:
        raise FotoFalhou("Não consegui falar com o Wikimedia Commons agora. Tente de novo em instantes.") from e
    finally:
        if cliente_http is None:
            cliente.close()
    if r.status_code != 200:
        raise FotoFalhou(f"O Wikimedia Commons respondeu com erro ({r.status_code}).")
    paginas = sorted(((r.json().get("query") or {}).get("pages") or {}).values(), key=lambda p: p.get("index", 0))
    fotos = []
    for p in paginas:
        info = (p.get("imageinfo") or [{}])[0]
        meta = info.get("extmetadata") or {}
        licenca = _sem_html((meta.get("LicenseShortName") or {}).get("value"))
        grande = info.get("thumburl") or info.get("url")
        largura, altura = info.get("width") or 0, info.get("height") or 0
        if not grande or info.get("mime") not in ("image/jpeg", "image/png") or not LICENCA_LIVRE.match(licenca):
            continue
        if min(largura, altura) < 700:
            continue
        miniatura = re.sub(r"/\d+px-", "/400px-", grande) if "/thumb/" in grande else grande
        fotos.append({
            "id": str(p.get("pageid")), "servico": "wikimedia", "foto": grande, "miniatura": miniatura,
            "fotografo": _sem_html((meta.get("Artist") or {}).get("value"))[:80] or "autor desconhecido",
            "link": info.get("descriptionurl") or "", "largura": largura, "altura": altura,
            "alt": _sem_html((meta.get("ObjectName") or {}).get("value"))[:120], "licenca": licenca[:40],
        })
    if retrato is not None:   # a orientação pedida primeiro
        fotos.sort(key=lambda f: (f["altura"] >= f["largura"]) != retrato)
    return fotos[:quantidade]


# ---------------------------------------------------------------- Flickr pelo Openverse (sem chave)

NOMES_LICENCA = {"cc0": "CC0", "pdm": "domínio público", "by": "CC BY", "by-sa": "CC BY-SA"}


def buscar_openverse(chave_api: str, busca: str, quantidade: int = 12, cliente_http: httpx.Client | None = None,
                     retrato: bool | None = True) -> list[dict]:
    """Fotos do Flickr pelo Openverse, só com licença que deixa usar comercialmente e editar."""
    params = {"q": busca[:100], "license": "cc0,pdm,by,by-sa", "source": "flickr", "mature": "false",
              "page_size": str(max(5, min(quantidade, 20)))}
    if retrato is not None:
        params["aspect_ratio"] = "tall" if retrato else "wide"
    cliente = cliente_http or httpx.Client(timeout=TIMEOUT)
    try:
        r = cliente.get(OPENVERSE_BUSCA, params=params, headers={"User-Agent": AGENTE})
        if r.status_code in (502, 503, 504):   # o Openverse às vezes demora: mais uma tentativa
            time.sleep(1)
            r = cliente.get(OPENVERSE_BUSCA, params=params, headers={"User-Agent": AGENTE})
    except httpx.HTTPError as e:
        raise FotoFalhou("Não consegui falar com o Openverse agora. Tente de novo em instantes.") from e
    finally:
        if cliente_http is None:
            cliente.close()
    if r.status_code == 429:
        raise FotoFalhou("O limite de buscas do Openverse acabou por agora. Tente daqui a pouco.")
    if r.status_code != 200:
        raise FotoFalhou(f"O Openverse respondeu com erro ({r.status_code}).")
    fotos = []
    for f in (r.json().get("results") or []):
        url, licenca = f.get("url") or "", (f.get("license") or "").lower()
        if licenca not in NOMES_LICENCA or not endereco_valido("openverse", url):
            continue
        if f.get("width") and f.get("height") and max(f["width"], f["height"]) < 900:   # pequena demais para a arte
            continue
        nome_licenca = NOMES_LICENCA[licenca] + (f" {f['license_version']}" if f.get("license_version") and licenca.startswith("by") else "")
        fotos.append({
            "id": str(f.get("id")), "servico": "openverse", "foto": url, "miniatura": f.get("thumbnail") or url,
            "fotografo": (f.get("creator") or "").strip()[:80], "link": f.get("foreign_landing_url") or "",
            "largura": f.get("width") or 0, "altura": f.get("height") or 0, "alt": (f.get("title") or "")[:120],
            "licenca": nome_licenca,
        })
    if not fotos and retrato is not None:
        return buscar_openverse(chave_api, busca, quantidade, cliente_http, retrato=None)
    return fotos[:quantidade]


def baixar_pexels(db: Session, chave: str, nome: str, opcao: dict, cliente_http: httpx.Client | None = None) -> FotoDestino:
    return baixar(db, chave, nome, opcao, "pexels", cliente_http)


def foto_da_promocao(db: Session, p: Promocao, conf: dict | str = "", buscar: bool = True,
                     cliente_http: httpx.Client | None = None, rodizio: bool = False) -> FotoDestino | None:
    """A foto escolhida do destino; sem foto guardada e com o banco de fotos configurado, busca, guarda e devolve a
    primeira. Falha no banco de fotos não impede a arte (sai com o fundo da marca): fica só no log.
    `rodizio` (o automático): com duas ou mais fotos pré-selecionadas, vai a que está há mais tempo sem uso."""
    chave, nome, busca = chave_e_nome(p)
    foto = (foto_da_vez(db, chave) if rodizio else None) or escolhida(db, chave)
    nome_servico, _ = servico(conf)
    if foto or not (buscar and chave and nome_servico):
        return foto
    try:
        opcoes = buscar_fotos(conf, busca, quantidade=5, cliente_http=cliente_http)
        if opcoes:
            return baixar(db, chave, nome, opcoes[0], opcoes[0]["servico"], cliente_http=cliente_http)
    except FotoFalhou as e:
        log.warning("Foto de %s: %s", nome, e)
    return None
