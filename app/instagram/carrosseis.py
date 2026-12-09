"""Carrosséis do Instagram ("Guia de viagem"): criar, escrever com a IA, escolher as fotos, guardar as imagens,
baixar em .zip e limpar o que sobrou. O desenho de cada slide está em instagram.carrossel.

O carrossel é um PostInstagram com modelo "carrossel": passa pelas mesmas listas (prontos, agendados, publicados) e
pela mesma publicação (api.publicar). Enquanto está sendo montado, fica com status "rascunho".
As fotos escolhidas ficam em fotos_destino com chave "carrossel" (não mexem na foto do destino das promoções).
"""
from __future__ import annotations

import io
import logging
import re
import zipfile
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import httpx
from PIL import Image
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from .. import ia
from ..config import settings
from ..models import FotoDestino, PostInstagram, SlideInstagram
from . import carrossel as cr
from . import fotos

log = logging.getLogger(__name__)
CHAVE_FOTO = "carrossel"
MODELO = "carrossel"
ABERTOS = ("rascunho", "pronto", "agendado", "publicando", "falhou")


# ---------------------------------------------------------------- criar e guardar o conteúdo


def titulo(c: dict) -> str:
    destino = c.get("destino") or cr.sem_marcas(c["capa"]["titulo"]) or "Carrossel"
    tema = cr.sem_marcas(c.get("tema") or "")
    return f"Carrossel · {destino}" + (f" · {tema}" if tema else "")


def conteudo(post: PostInstagram) -> dict:
    return cr.de_json(post.conteudo)


def gravar(post: PostInstagram, c: dict) -> dict:
    c = cr.normalizar(c)
    post.conteudo = cr.para_json(c)
    post.titulo = titulo(c)[:200]
    return c


def criar(db: Session, c: dict, quem: str, legenda: str = "") -> PostInstagram:
    post = PostInstagram(modelo=MODELO, formato="feed", status="rascunho", criado_por=quem[:80],
                         legenda=(legenda or "").strip()[:2200])
    gravar(post, c)
    db.add(post)
    db.flush()
    return post


def eh_carrossel(post: PostInstagram) -> bool:
    return post.modelo == MODELO


def marca_padrao() -> str:
    return (settings.agencia_nome or "").strip()[:40] if settings.agencia_nome != "Agência de Viagens" else ""


# ---------------------------------------------------------------- campos da tela → conteúdo


def do_formulario(c: dict, form) -> dict:
    """Aplica os campos do editor (nomes capa_titulo, item_0_nome, final_frase...) no conteúdo."""
    c = cr.copia(c)
    pega = lambda nome, atual: form.get(nome) if form.get(nome) is not None else atual  # noqa: E731
    for campo in ("cor", "marca", "serie", "destino", "tema"):
        c[campo] = pega(campo, c[campo])
    for campo in ("titulo", "subtitulo", "chamada", "foco", "busca"):
        c["capa"][campo] = pega(f"capa_{campo}", c["capa"][campo])
    for n, item in enumerate(c["itens"]):
        for campo in ("nome", "texto", "dica", "foco", "busca"):
            item[campo] = pega(f"item_{n}_{campo}", item[campo])
    for campo in ("frase", "pergunta", "salvar", "contato", "foco", "busca"):
        c["final"][campo] = pega(f"final_{campo}", c["final"][campo])
    return cr.normalizar(c)


def mexer_nos_itens(c: dict, acao: str) -> tuple[dict, int | None]:
    """adicionar | remover:N | subir:N | descer:N. Devolve o conteúdo e o item para onde a tela volta."""
    c = cr.copia(c)
    itens = c["itens"]
    nome, _, numero = acao.partition(":")
    n = int(numero) if numero.isdigit() else -1
    if nome == "adicionar" and len(itens) < cr.MAX_ITENS:
        itens.append({"nome": "", "texto": "", "dica": "", "busca": c.get("destino") or ""})
        return cr.normalizar(c), len(itens) - 1
    if 0 <= n < len(itens):
        if nome == "remover" and len(itens) > cr.MIN_ITENS:
            itens.pop(n)
            return cr.normalizar(c), max(0, n - 1)
        if nome == "subir" and n > 0:
            itens[n - 1], itens[n] = itens[n], itens[n - 1]
            return cr.normalizar(c), n - 1
        if nome == "descer" and n < len(itens) - 1:
            itens[n + 1], itens[n] = itens[n], itens[n + 1]
            return cr.normalizar(c), n + 1
    return cr.normalizar(c), None


def slide_do_formulario(c: dict, n: int) -> dict:
    """O dicionário do slide `n` (0 = capa) dentro do conteúdo (para trocar a foto)."""
    if n == 0:
        return c["capa"]
    if 1 <= n <= len(c["itens"]):
        return c["itens"][n - 1]
    if n == len(c["itens"]) + 1:
        return c["final"]
    raise IndexError(n)


# ---------------------------------------------------------------- fotos


_fotos: OrderedDict[int, Image.Image] = OrderedDict()


def abrir_foto(db: Session, foto_id: int | None) -> Image.Image | None:
    if not foto_id:
        return None
    if foto_id in _fotos:
        _fotos.move_to_end(foto_id)
        return _fotos[foto_id]
    foto = db.get(FotoDestino, foto_id)
    img = fotos.abrir(foto)
    if img is None:
        return None
    img.load()
    _fotos[foto_id] = img
    while len(_fotos) > 24:
        _fotos.popitem(last=False)
    return img


def guardar_foto(db: Session, dados: bytes, nome: str = "", fonte: str = "agencia", credito: str | None = None,
                 link: str | None = None, externo_id: str | None = None) -> FotoDestino:
    """Guarda a foto de um slide (sem virar a foto do destino das promoções)."""
    jpeg, largura, altura = fotos.reduzir(dados)
    foto = FotoDestino(chave=CHAVE_FOTO, nome=(nome or "")[:120], fonte=fonte, credito=credito, link=link,
                       externo_id=externo_id, largura=largura, altura=altura, dados=jpeg, escolhida=False)
    db.add(foto)
    db.flush()
    return foto


def _baixar(endereco: str, cliente_http: httpx.Client | None = None) -> bytes:
    cliente = cliente_http or httpx.Client(timeout=fotos.TIMEOUT, follow_redirects=True)
    try:
        r = cliente.get(endereco)
    except httpx.HTTPError as e:
        raise fotos.FotoFalhou("Não consegui baixar a foto agora. Tente de novo.") from e
    finally:
        if cliente_http is None:
            cliente.close()
    if r.status_code != 200:
        raise fotos.FotoFalhou(f"O banco de fotos não entregou a foto ({r.status_code}).")
    return r.content


def baixar_foto(db: Session, opcao: dict, nome_servico: str, nome: str = "",
                cliente_http: httpx.Client | None = None) -> FotoDestino:
    """Baixa a foto escolhida no banco de fotos (endereço já conferido) e guarda."""
    rotulo = fotos.SERVICOS.get(nome_servico, nome_servico)
    dados = _baixar(opcao["foto"], cliente_http)
    credito = f"Foto: {opcao['fotografo']} / {rotulo}" if opcao.get("fotografo") else f"Foto: {rotulo}"
    link = opcao.get("link") or ""
    return guardar_foto(db, dados, nome, nome_servico, credito[:200],
                        link[:400] if link.startswith(fotos.PAGINAS.get(nome_servico, "-")) else None,
                        (opcao.get("id") or "")[:40] or None)


def buscas_do_slide(c: dict, s: dict) -> list[str]:
    """O que procurar no banco de fotos para o slide, do mais certeiro ao mais geral."""
    destino = c.get("destino") or ""
    nome = s.get("nome") or ""
    lista = [s.get("busca") or "", f"{nome} {destino}".strip() if nome else "", destino]
    return list(dict.fromkeys(b.strip() for b in lista if b and b.strip()))


def preencher_fotos(db: Session, c: dict, conf: dict, cliente_http: httpx.Client | None = None) -> int:
    """Põe uma foto do banco de fotos em cada slide que está sem foto (sem repetir foto). Devolve quantas pôs.
    Sem chave do banco de fotos, não faz nada (o slide fica com o fundo claro até a agência mandar a foto)."""
    nome_servico, _ = fotos.servico(conf)
    vazios = [s for _, s in cr.slides(c) if not s.get("foto")]
    if not nome_servico or not vazios:
        return 0

    def opcoes(s: dict) -> list[dict]:
        for busca in buscas_do_slide(c, s):
            try:
                achadas = fotos.buscar_fotos(conf, busca, quantidade=8, cliente_http=cliente_http, retrato=False)
            except fotos.FotoFalhou as e:
                log.warning("Carrossel: busca de foto '%s': %s", busca, e)
                return []
            if achadas:
                return achadas
        return []

    with ThreadPoolExecutor(max_workers=4) as grupo:
        listas = list(grupo.map(opcoes, vazios))
    usadas = {f.externo_id for f in db.scalars(select(FotoDestino).where(FotoDestino.id.in_(cr.fotos_usadas(c))))
              if f.externo_id}
    escolhas = []
    for s, lista in zip(vazios, listas):
        opcao = next((o for o in lista if o.get("id") not in usadas), lista[0] if lista else None)
        if opcao and fotos.endereco_valido(nome_servico, opcao.get("foto", "")):
            usadas.add(opcao.get("id"))
            escolhas.append((s, opcao))

    def baixa(item):
        try:
            return _baixar(item[1]["foto"], cliente_http)
        except fotos.FotoFalhou as e:
            log.warning("Carrossel: %s", e)
            return None

    with ThreadPoolExecutor(max_workers=4) as grupo:
        arquivos = list(grupo.map(baixa, escolhas))
    postas = 0
    rotulo = fotos.SERVICOS.get(nome_servico, nome_servico)
    for (s, opcao), dados in zip(escolhas, arquivos):
        if not dados:
            continue
        try:
            credito = f"Foto: {opcao['fotografo']} / {rotulo}" if opcao.get("fotografo") else f"Foto: {rotulo}"
            foto = guardar_foto(db, dados, s.get("nome") or c.get("destino") or "", nome_servico, credito[:200],
                                None, (opcao.get("id") or "")[:40] or None)
        except fotos.FotoFalhou:
            continue
        s["foto"] = foto.id
        postas += 1
    return postas


# ---------------------------------------------------------------- IA


ESQUEMA_IA = {
    "type": "OBJECT",
    "properties": {
        "capa_titulo": {"type": "STRING"},
        "capa_subtitulo": {"type": "STRING"},
        "itens": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
            "nome": {"type": "STRING"}, "texto": {"type": "STRING"}, "dica": {"type": "STRING"},
            "busca_foto": {"type": "STRING"}}, "required": ["nome", "texto", "dica", "busca_foto"]}},
        "final_frase": {"type": "STRING"},
        "final_pergunta": {"type": "STRING"},
        "legenda": {"type": "STRING"},
        "hashtags": {"type": "STRING"},
    },
    "required": ["capa_titulo", "capa_subtitulo", "itens", "final_frase", "final_pergunta", "legenda", "hashtags"],
}

INSTRUCOES_IA = """Você escreve carrosséis de Instagram de uma agência de viagens brasileira{agencia}, no estilo "Guia de viagem": textos curtos, úteis e verdadeiros, sem exagero, em português do Brasil, falando com o leitor ("você").
Destino: {destino}
Tema do carrossel: {tema}
Quantidade de itens: exatamente {n}

Regras:
- capa_titulo: pergunta curta para quem vai ao destino, com o nome do destino entre asteriscos. Use o artigo certo: "Vai para os *Lençóis Maranhenses*?", "Vai para a *Chapada Diamantina*?", "Vai para *Lisboa*?".
- capa_subtitulo: o tema em até 6 palavras, com UMA palavra-chave entre asteriscos (ex.: "Principais *passeios* que precisa fazer").
- itens: cada item é um lugar, passeio, prato ou experiência real e conhecido do destino, de acordo com o tema, sem repetir. nome: até 28 caracteres. texto: 1 ou 2 frases (de 70 a 150 caracteres) dizendo o que é e por que vale a pena. dica: uma dica prática (como chegar, melhor horário ou época, quanto tempo reservar, o que levar), de 50 a 110 caracteres. busca_foto: de 2 a 4 palavras para achar uma foto do item num banco de fotos (o nome do lugar e a região, ex.: "Atins Maranhão").
- Não invente preços, horários exatos, nem nomes de empresas. Na dúvida sobre um detalhe, faça a dica mais geral.
- Não use asteriscos nos itens.
- final_frase: frase de fechamento (até 90 caracteres) com o destino entre asteriscos e mais um trecho entre asteriscos (ex.: "Os *Lençóis Maranhenses* têm programa para *todo tipo de viajante*.").
- final_pergunta: chamada para salvar o post e comentar, até 80 caracteres (ex.: "Salva esse post e me conta: qual desses você faria primeiro?").
- legenda: a legenda do post (até 600 caracteres), com 1 a 3 emojis, um resumo do carrossel e o convite para chamar a agência no direct ou no WhatsApp para montar a viagem. Sem hashtags.
- hashtags: de 5 a 8 hashtags em português, separadas por espaço."""


class IAIndisponivel(RuntimeError):
    """Mensagem em português, para a tela."""


def _limpo(texto, limite: int) -> str:
    return " ".join(str(texto or "").replace("*", "").split())[:limite]


def _hashtags(*textos: str) -> str:
    vistas, lista = set(), []
    for texto in textos:
        for h in re.findall(r"#[\wÀ-ÿ]+", texto or ""):
            if h.lower() not in vistas:
                vistas.add(h.lower())
                lista.append(h)
    return " ".join(lista[:30])


def escrever_com_ia(destino: str, tema: str, n: int, base: dict | None = None, hashtags_da_agencia: str = "",
                    cliente_http: httpx.Client | None = None) -> tuple[dict, str]:
    """Escreve o carrossel pelo Gemini. Devolve (conteúdo, legenda). Com `base`, mantém a cor, a marca e as fotos que
    já estavam escolhidas (na mesma posição)."""
    if not ia.configurada():
        raise IAIndisponivel("A IA não está ligada: falta a chave GEMINI_API_KEY no Render.")
    destino = " ".join((destino or "").split())[:60]
    if not destino:
        raise IAIndisponivel("Escreva o destino para a IA montar o carrossel.")
    n = max(cr.MIN_ITENS, min(n, cr.MAX_ITENS))
    agencia = f" ({settings.agencia_nome})" if settings.agencia_nome and settings.agencia_nome != "Agência de Viagens" else ""
    prompt = INSTRUCOES_IA.format(agencia=agencia, destino=destino, tema=tema or cr.TEMAS[0], n=n)
    try:
        dados = ia.gerar_json([{"text": prompt}], ESQUEMA_IA, cliente_http=cliente_http, timeout=90, temperatura=0.7)
    except ia.CotaExcedida as e:
        raise IAIndisponivel("A IA do Google atingiu o limite de uso grátis agora. Tente mais tarde ou escreva os "
                             "textos à mão.") from e
    except ia.IAFalhou as e:
        raise IAIndisponivel(f"Não deu para escrever com a IA: {e}.") from e
    except httpx.HTTPError as e:
        raise IAIndisponivel("Não consegui falar com a IA do Google agora. Tente de novo em instantes.") from e
    if not isinstance(dados, dict) or not dados.get("itens"):
        raise IAIndisponivel("A IA respondeu de um jeito inesperado. Tente de novo.")
    base = base or cr.novo(destino, tema, n)
    fotos_antes = [s.get("foto") for _, s in cr.slides(base)]
    focos_antes = [s.get("foco", 50) for _, s in cr.slides(base)]
    itens = [{"nome": _limpo(i.get("nome"), 40), "texto": _limpo(i.get("texto"), 260),
              "dica": _limpo(i.get("dica"), 160), "busca": _limpo(i.get("busca_foto"), 60) or destino}
             for i in dados["itens"] if isinstance(i, dict) and i.get("nome")][:n]
    c = cr.normalizar({
        "destino": destino, "tema": tema, "cor": base.get("cor"), "marca": base.get("marca"), "serie": base.get("serie"),
        "capa": {"titulo": dados.get("capa_titulo") or base["capa"]["titulo"],
                 "subtitulo": dados.get("capa_subtitulo") or base["capa"]["subtitulo"],
                 "chamada": base["capa"]["chamada"] or "Arraste para o lado", "busca": destino},
        "itens": itens,
        "final": {"frase": dados.get("final_frase") or base["final"]["frase"],
                  "pergunta": dados.get("final_pergunta") or base["final"]["pergunta"],
                  "salvar": base["final"]["salvar"], "contato": base["final"]["contato"], "busca": destino},
    })
    # a capa e o final continuam com as fotos escolhidas; os itens mudaram, então as fotos deles são buscadas de novo
    antigos, novos = cr.slides(base), cr.slides(c)
    for novo_slide, antigo in ((novos[0][1], antigos[0][1]), (novos[-1][1], antigos[-1][1])):
        novo_slide["foto"], novo_slide["foco"] = antigo.get("foto"), antigo.get("foco", 50)
    tags = _hashtags(dados.get("hashtags") or "", hashtags_da_agencia)
    legenda = (str(dados.get("legenda") or "").replace("*", "").strip()[:1800] + (f"\n\n{tags}" if tags else "")).strip()
    return c, legenda[:2200]


# ---------------------------------------------------------------- imagens


_previas: OrderedDict[str, bytes] = OrderedDict()


def previa(db: Session, c: dict, n: int) -> bytes:
    """O JPEG do slide `n` (guarda os últimos em memória: o editor pede de novo a cada mudança)."""
    chave = cr.versao(c, n)
    if chave in _previas:
        _previas.move_to_end(chave)
        return _previas[chave]
    _, s = cr.slides(c)[n]
    dados = cr.jpeg(cr.desenhar(c, n, abrir_foto(db, s.get("foto"))), qualidade=88)
    _previas[chave] = dados
    while len(_previas) > 60:
        _previas.popitem(last=False)
    return dados


def slides_guardados(db: Session, post: PostInstagram) -> list[SlideInstagram]:
    return list(db.scalars(select(SlideInstagram).where(SlideInstagram.post_id == post.id)
                           .order_by(SlideInstagram.ordem)))


def garantir_slides(db: Session, post: PostInstagram) -> list[SlideInstagram]:
    """As imagens do carrossel, refeitas se o conteúdo mudou desde a última vez. A capa vai também em post.imagem
    (para as listas)."""
    c = conteudo(post)
    versao = cr.versao(c)
    guardados = slides_guardados(db, post)
    total = len(cr.slides(c))
    if len(guardados) == total and all(s.versao == versao and s.imagem for s in guardados) and post.imagem:
        return guardados
    db.execute(delete(SlideInstagram).where(SlideInstagram.post_id == post.id))
    novos = []
    for n in range(total):
        _, s = cr.slides(c)[n]
        dados = cr.jpeg(cr.desenhar(c, n, abrir_foto(db, s.get("foto"))))
        novos.append(SlideInstagram(post_id=post.id, ordem=n, versao=versao, imagem=dados))
    db.add_all(novos)
    post.imagem = novos[0].imagem
    db.flush()
    return novos


def slide_publico(db: Session, post: PostInstagram, n: int) -> bytes | None:
    s = db.scalar(select(SlideInstagram).where(SlideInstagram.post_id == post.id, SlideInstagram.ordem == n))
    return s.imagem if s else None


def arquivo_zip(db: Session, post: PostInstagram) -> bytes:
    c = conteudo(post)
    nome = cr.nome_do_arquivo(c)
    saida = io.BytesIO()
    with zipfile.ZipFile(saida, "w", zipfile.ZIP_STORED) as z:  # JPEG já é comprimido
        for s in garantir_slides(db, post):
            z.writestr(f"{nome}-{s.ordem + 1:02d}.jpg", s.imagem)
        if post.legenda:
            z.writestr(f"{nome}-legenda.txt", post.legenda)
    return saida.getvalue()


# ---------------------------------------------------------------- limpeza


def limpar(db: Session, agora: datetime | None = None) -> int:
    """Tira as imagens dos carrosséis que já não precisam delas (como os posts: publicados há 30 dias, descartados ou
    com falha há 7) e apaga as fotos de slide que nenhum carrossel aberto usa (depois de 3 dias)."""
    agora = agora or datetime.now()
    sem_imagem = select(PostInstagram.id).where(PostInstagram.modelo == MODELO, PostInstagram.imagem.is_(None),
                                                PostInstagram.status.in_(("publicado", "descartado", "falhou")))
    apagados = db.execute(delete(SlideInstagram).where(SlideInstagram.post_id.in_(sem_imagem))).rowcount or 0
    em_uso: set[int] = set()
    for texto in db.scalars(select(PostInstagram.conteudo).where(PostInstagram.modelo == MODELO,
                                                                 PostInstagram.status.in_(ABERTOS))):
        em_uso.update(cr.fotos_usadas(cr.de_json(texto)))
    velhas = select(FotoDestino.id).where(FotoDestino.chave == CHAVE_FOTO, FotoDestino.criado_em < agora - timedelta(days=3))
    if em_uso:
        velhas = velhas.where(FotoDestino.id.not_in(em_uso))
    apagados += db.execute(delete(FotoDestino).where(FotoDestino.id.in_(velhas))).rowcount or 0
    return apagados
