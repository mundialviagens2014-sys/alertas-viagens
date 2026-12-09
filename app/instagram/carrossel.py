"""Carrossel "Guia de viagem": capa, um slide por lugar (foto, nome, texto e dica) e o slide final, no estilo editorial
de fundo branco: foto com cantos arredondados, título com serifa, texto espaçado e justificado e o rodapé com a marca.

O conteúdo é um dicionário (guardado em JSON no post) e cada slide sai em JPEG 1080×1350 (4:5, o mesmo de todos os
slides: o Instagram corta o carrossel pela proporção do primeiro). Palavras entre asteriscos saem na cor de destaque:
"Vai para os *Lençóis Maranhenses*?".

Fontes livres (OFL) em app/fontes_imagem: Fraunces (títulos) e Montserrat (textos), dos pacotes @fontsource.
Os ícones (lâmpada, marcador, balão) são desenhados aqui, no traço dos ícones Lucide (ISC) que o menu já usa.
"""
from __future__ import annotations

import copy
import hashlib
import io
import json
import math
import re
from dataclasses import dataclass

from PIL import Image, ImageDraw, ImageEnhance, ImageFont, ImageOps

from .artes import AVIAO, fonte

W, H = 1080, 1350
M = 64                      # margem
RAIO = 34                   # canto da foto
LINHA_RODAPE = H - 108      # a linha fina do rodapé
LIMITE = LINHA_RODAPE - 46  # onde o conteúdo acaba
MAX_ITENS = 8               # capa + 8 + final = 10, o máximo do Instagram
MIN_ITENS = 1

BRANCO = (255, 255, 255)
TINTA = (22, 24, 28)
TEXTO = (64, 68, 76)
CINZA_LINHA = (224, 227, 232)
CORES = {
    "turquesa": ("Turquesa", (17, 146, 166)),
    "azul": ("Azul da marca", (27, 70, 143)),
    "laranja": ("Laranja", (226, 100, 30)),
    "verde": ("Verde", (28, 132, 92)),
}

TITULO = "fraunces-700"
TITULO_ITEM = "fraunces-600"
CORPO = "montserrat-500"
CORPO_FORTE = "montserrat-600"

TEMAS = (
    "Principais passeios que precisa fazer",
    "Praias imperdíveis",
    "O que comer",
    "Dicas para economizar",
    "Melhor época para ir",
    "Lugares para fotos incríveis",
)


# ---------------------------------------------------------------- conteúdo


def _t(valor, limite: int) -> str:
    return " ".join(str(valor or "").split())[:limite]


def _foco(valor) -> int:
    try:
        return max(0, min(100, int(float(valor))))
    except (TypeError, ValueError):
        return 50


def _foto(valor) -> int | None:
    try:
        n = int(valor)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def novo(destino: str = "", tema: str = "", itens: int = 5, cor: str = "turquesa", marca: str = "") -> dict:
    """Conteúdo em branco, com os textos padrão do estilo (o destino já no título)."""
    destino = _t(destino, 60)
    tema = _t(tema, 80) or TEMAS[0]
    return normalizar({
        "destino": destino, "tema": tema, "cor": cor, "marca": marca, "serie": "Guia de viagem",
        "capa": {"titulo": f"Vai para *{destino}*?" if destino else "Vai viajar?",
                 "subtitulo": _destacar_primeira(tema), "chamada": "Arraste para o lado", "busca": destino},
        "itens": [{"nome": "", "texto": "", "dica": "", "busca": destino} for _ in range(max(MIN_ITENS, min(itens, MAX_ITENS)))],
        "final": {"frase": f"*{destino}* tem programa para *todo tipo de viajante*." if destino else
                  "Tem programa para *todo tipo de viajante*.",
                  "pergunta": "Salva esse post e me conta: qual desses você faria primeiro?",
                  "salvar": "Salve pra ver depois!", "contato": "Fale com a gente e planeje sua próxima viagem!",
                  "busca": destino},
    })


def _destacar_primeira(tema: str) -> str:
    """"Principais passeios que precisa fazer" → "Principais *passeios* que precisa fazer" (a palavra mais forte)."""
    if "*" in tema:
        return tema
    palavras = tema.split()
    if len(palavras) >= 2 and palavras[0].lower() in ("principais", "melhores", "melhor", "lugares", "dicas", "o"):
        i = 1 if palavras[0].lower() != "o" else min(2, len(palavras) - 1)
        palavras[i] = f"*{palavras[i]}*"
        return " ".join(palavras)
    return f"*{tema}*" if len(palavras) <= 3 else tema


def normalizar(c: dict | None) -> dict:
    """O conteúdo com todos os campos, nos limites (vem da tela e da IA, então nada é confiado)."""
    c = c if isinstance(c, dict) else {}
    capa = c.get("capa") if isinstance(c.get("capa"), dict) else {}
    final = c.get("final") if isinstance(c.get("final"), dict) else {}
    itens = [i for i in (c.get("itens") or []) if isinstance(i, dict)][:MAX_ITENS]
    if not itens:
        itens = [{}]
    cor = c.get("cor") if c.get("cor") in CORES else "turquesa"
    return {
        "destino": _t(c.get("destino"), 60), "tema": _t(c.get("tema"), 80), "cor": cor,
        "marca": _t(c.get("marca"), 40), "serie": _t(c.get("serie"), 40),
        "capa": {"titulo": _t(capa.get("titulo"), 90), "subtitulo": _t(capa.get("subtitulo"), 110),
                 "chamada": _t(capa.get("chamada"), 40), "foto": _foto(capa.get("foto")), "foco": _foco(capa.get("foco")),
                 "busca": _t(capa.get("busca"), 80)},
        "itens": [{"nome": _t(i.get("nome"), 50), "texto": _t(i.get("texto"), 320), "dica": _t(i.get("dica"), 200),
                   "foto": _foto(i.get("foto")), "foco": _foco(i.get("foco")), "busca": _t(i.get("busca"), 80)}
                  for i in itens],
        "final": {"frase": _t(final.get("frase"), 140), "pergunta": _t(final.get("pergunta"), 140),
                  "salvar": _t(final.get("salvar"), 50), "contato": _t(final.get("contato"), 70),
                  "foto": _foto(final.get("foto")), "foco": _foco(final.get("foco")), "busca": _t(final.get("busca"), 80)},
    }


def slides(c: dict) -> list[tuple[str, dict]]:
    """[("capa", {...}), ("item", {...}), ..., ("final", {...})]: a ordem do carrossel."""
    return [("capa", c["capa"]), *(("item", i) for i in c["itens"]), ("final", c["final"])]


def fotos_usadas(c: dict) -> list[int]:
    return [s["foto"] for _, s in slides(c) if s.get("foto")]


def versao(c: dict, n: int | None = None) -> str:
    """Código que muda quando o slide (ou o carrossel, sem `n`) muda: para o cache e para saber se as imagens
    guardadas ainda valem."""
    comum = {k: c.get(k) for k in ("cor", "marca", "serie")}
    alvo = slides(c) if n is None else slides(c)[n]
    return hashlib.sha1(json.dumps([comum, alvo, ESTILO], sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


ESTILO = 1  # muda quando o desenho muda (as imagens guardadas são refeitas)


def para_json(c: dict) -> str:
    return json.dumps(c, ensure_ascii=False)


def de_json(texto: str | None) -> dict:
    try:
        return normalizar(json.loads(texto or "{}"))
    except ValueError:
        return normalizar({})


def copia(c: dict) -> dict:
    return copy.deepcopy(c)


# ---------------------------------------------------------------- texto com destaque


@dataclass
class Palavra:
    trechos: list[tuple[str, bool]]  # [("Maranhenses", True), ("?", False)]

    def largura(self, f: ImageFont.FreeTypeFont, espaco: float = 0) -> float:
        if not espaco:
            return sum(f.getlength(t) for t, _ in self.trechos)
        letras = "".join(t for t, _ in self.trechos)
        return sum(f.getlength(ch) for ch in letras) + espaco * max(0, len(letras) - 1)


def palavras(texto: str) -> list[Palavra]:
    """Separa o texto em palavras, cada uma com os trechos em destaque (entre asteriscos) ou não."""
    lista: list[Palavra] = []
    destaque = False
    atual: list[tuple[str, bool]] = []
    trecho = ""

    def fecha_trecho():
        nonlocal trecho
        if trecho:
            atual.append((trecho, destaque))
            trecho = ""

    def fecha_palavra():
        nonlocal atual
        fecha_trecho()
        if atual:
            lista.append(Palavra(atual))
            atual = []

    texto = texto or ""
    if texto.count("*") % 2:  # asterisco sozinho: vale como letra
        texto = texto[::-1].replace("*", "", 1)[::-1]
    for ch in texto:
        if ch == "*":
            fecha_trecho()
            destaque = not destaque
        elif ch.isspace():
            fecha_palavra()
        else:
            trecho += ch
    fecha_palavra()
    return lista


def sem_marcas(texto: str) -> str:
    return (texto or "").replace("*", "")


def quebrar(lista: list[Palavra], f: ImageFont.FreeTypeFont, largura: float, espaco: float = 0) -> list[list[Palavra]]:
    vao = f.getlength(" ") + espaco
    linhas: list[list[Palavra]] = []
    atual: list[Palavra] = []
    usado = 0.0
    for p in lista:
        lp = p.largura(f, espaco)
        if atual and usado + vao + lp > largura:
            linhas.append(atual)
            atual, usado = [p], lp
        else:
            usado += (vao if atual else 0) + lp
            atual.append(p)
    if atual:
        linhas.append(atual)
    return linhas


@dataclass
class Bloco:
    """Um texto já quebrado em linhas, na fonte em que coube."""
    linhas: list[list[Palavra]]
    f: ImageFont.FreeTypeFont
    entrelinha: float
    espaco: float = 0

    @property
    def altura(self) -> float:
        if not self.linhas:
            return 0
        subida, descida = self.f.getmetrics()
        return subida + descida * .3 + (len(self.linhas) - 1) * self.entrelinha


def bloco(texto: str, nome: str, maximo: int, minimo: int, largura: float, max_linhas: int, fator: float = 1.12,
          espaco_em: float = 0) -> Bloco:
    """O maior tamanho (de `maximo` até `minimo`) em que o texto cabe em `max_linhas`; no menor, corta com "…"."""
    lista = palavras(texto)
    t = maximo
    while True:
        f = fonte(nome, t)
        espaco = t * espaco_em
        linhas = quebrar(lista, f, largura, espaco)
        if len(linhas) <= max_linhas or t <= minimo:
            if len(linhas) > max_linhas:
                linhas = linhas[:max_linhas]
                ultima = linhas[-1]
                ultima[-1] = Palavra(ultima[-1].trechos[:-1] + [(ultima[-1].trechos[-1][0] + "…", ultima[-1].trechos[-1][1])])
            return Bloco(linhas, f, t * fator, espaco)
        t -= 2


def escrever(d: ImageDraw.ImageDraw, b: Bloco, x: float, topo: float, largura: float, cor, destaque,
             justificar: bool = False) -> float:
    """Escreve o bloco a partir de `topo` (o alto das letras) e devolve onde o texto acaba."""
    subida = b.f.getmetrics()[0]
    base = topo + subida
    vao = b.f.getlength(" ") + b.espaco
    for n, linha in enumerate(b.linhas):
        extra, letra = 0.0, 0.0
        if justificar and len(linha) > 1 and n < len(b.linhas) - 1:
            usado = sum(p.largura(b.f, b.espaco) for p in linha) + vao * (len(linha) - 1)
            sobra = largura - usado
            extra = min(sobra / (len(linha) - 1), vao * 1.6)
            # o resto da sobra vai entre as letras (pouco em cada uma), para os espaços não virarem buracos
            letras = sum(len("".join(t for t, _ in p.trechos)) - 1 for p in linha)
            if letras > 0 and sobra - extra * (len(linha) - 1) > 0:
                letra = min((sobra - extra * (len(linha) - 1)) / letras, b.f.size * .06)
                extra = (sobra - letra * letras) / (len(linha) - 1)
                if extra > vao * 3:  # linha com pouca coisa: melhor alinhada à esquerda que esburacada
                    extra, letra = 0.0, 0.0
        cx = x
        for p in linha:
            passo = b.espaco + letra
            for trecho, forte in p.trechos:
                c = destaque if forte else cor
                if passo:
                    for ch in trecho:
                        d.text((cx, base), ch, font=b.f, fill=c, anchor="ls")
                        cx += b.f.getlength(ch) + passo
                else:
                    d.text((cx, base), trecho, font=b.f, fill=c, anchor="ls")
                    cx += b.f.getlength(trecho)
            if passo:
                cx -= passo
            cx += vao + extra
        base += b.entrelinha
    return topo + b.altura


# ---------------------------------------------------------------- ícones (traço no estilo Lucide, em 24×24)


def _arco(cx, cy, r, de, ate, passos=28):
    return [(cx + r * math.cos(math.radians(de + (ate - de) * i / passos)),
             cy + r * math.sin(math.radians(de + (ate - de) * i / passos))) for i in range(passos + 1)]


ICONES = {
    "lampada": [[(9, 15.4), *_arco(12, 8.6, 6.1, 140, 400), (15, 15.4)], [(9, 18.6), (15, 18.6)],
                [(10.2, 21.6), (13.8, 21.6)]],
    "marcador": [[(19, 21), (12, 17), (5, 21), (5, 5), (5.6, 3.6), (7, 3), (17, 3), (18.4, 3.6), (19, 5), (19, 21)]],
    "balao": [[*_arco(12, 12, 9, 117.1, -206.9, 48), (2, 22), (7.9, 20)]],
    "seta": [[(4, 12), (20, 12)], [(13, 5), (20, 12), (13, 19)]],
}


def icone(img: Image.Image, nome: str, xy, tamanho: float, cor, espessura: float = 2.0) -> None:
    """Desenha o ícone (24×24 unidades) com traço arredondado, liso (feito em 4x e reduzido)."""
    fator = 4
    lado = math.ceil(tamanho)
    escala = tamanho / 24 * fator
    m = Image.new("L", (lado * fator, lado * fator), 0)
    d = ImageDraw.Draw(m)
    w = espessura * escala
    for linha in ICONES[nome]:
        pontos = [(x * escala, y * escala) for x, y in linha]
        d.line(pontos, fill=255, width=max(1, round(w)))
        for x, y in pontos:  # pontas e juntas redondas
            d.ellipse((x - w / 2, y - w / 2, x + w / 2, y + w / 2), fill=255)
    m = m.resize((lado, lado), Image.LANCZOS)
    img.paste(cor, (round(xy[0]), round(xy[1]), round(xy[0]) + lado, round(xy[1]) + lado), m)


def aviao(img: Image.Image, centro, tamanho: float, angulo: float, cor) -> None:
    fator = 4
    cx, cy = centro
    e = tamanho / 12.4
    cos, sen = math.cos(angulo), math.sin(angulo)
    pontos = [(cx + e * (x * cos - y * sen), cy + e * (x * sen + y * cos)) for x, y in AVIAO]
    x0, y0 = math.floor(min(p[0] for p in pontos)) - 2, math.floor(min(p[1] for p in pontos)) - 2
    x1, y1 = math.ceil(max(p[0] for p in pontos)) + 2, math.ceil(max(p[1] for p in pontos)) + 2
    m = Image.new("L", ((x1 - x0) * fator, (y1 - y0) * fator), 0)
    ImageDraw.Draw(m).polygon([((x - x0) * fator, (y - y0) * fator) for x, y in pontos], fill=255)
    m = m.resize((x1 - x0, y1 - y0), Image.LANCZOS)
    img.paste(cor, (x0, y0, x1, y1), m)


def tracejado(img: Image.Image, a, b, c, cor, largura: float = 3.2, traco: float = 15, vao: float = 12) -> None:
    """Rastro tracejado do avião: curva de a até c (puxada por b)."""
    fator = 3
    xs, ys = (a[0], b[0], c[0]), (a[1], b[1], c[1])
    x0, y0 = math.floor(min(xs)) - 6, math.floor(min(ys)) - 6
    x1, y1 = math.ceil(max(xs)) + 6, math.ceil(max(ys)) + 6
    m = Image.new("L", ((x1 - x0) * fator, (y1 - y0) * fator), 0)
    d = ImageDraw.Draw(m)
    pontos = [((1 - s) ** 2 * a[0] + 2 * (1 - s) * s * b[0] + s * s * c[0],
               (1 - s) ** 2 * a[1] + 2 * (1 - s) * s * b[1] + s * s * c[1]) for s in (i / 300 for i in range(301))]
    andado, desenhando, inicio = 0.0, True, 0
    for i in range(1, len(pontos)):
        andado += math.dist(pontos[i - 1], pontos[i])
        if andado >= (traco if desenhando else vao) or i == len(pontos) - 1:
            if desenhando:
                trecho = [((x - x0) * fator, (y - y0) * fator) for x, y in pontos[inicio:i + 1]]
                d.line(trecho, fill=255, width=round(largura * fator))
                for x, y in (trecho[0], trecho[-1]):
                    r = largura * fator / 2
                    d.ellipse((x - r, y - r, x + r, y + r), fill=255)
            desenhando, andado, inicio = not desenhando, 0.0, i
    m = m.resize((x1 - x0, y1 - y0), Image.LANCZOS)
    img.paste(cor, (x0, y0, x1, y1), m)


# ---------------------------------------------------------------- foto


def _clarear(cor, quanto: float):
    return tuple(round(v + (255 - v) * quanto) for v in cor)


def colar_foto(img: Image.Image, foto: Image.Image | None, caixa, foco: int, destaque) -> None:
    x0, y0, x1, y1 = (round(v) for v in caixa)
    w, h = x1 - x0, y1 - y0
    if foto is not None:
        f = ImageOps.exif_transpose(foto).convert("RGB")
        f = ImageOps.fit(f, (w, h), Image.LANCZOS, centering=(.5, foco / 100))
        f = ImageEnhance.Color(f).enhance(1.06)
    else:  # sem foto: um degradê claro da cor de destaque, com o avião
        topo, base = _clarear(destaque, .82), _clarear(destaque, .55)
        g = Image.linear_gradient("L").resize((w, h), Image.BILINEAR)
        f = Image.composite(Image.new("RGB", (w, h), base), Image.new("RGB", (w, h), topo), g)
        aviao(f, (w * .5, h * .48), min(w, h) * .22, -.5, BRANCO)
    fator = 3
    m = Image.new("L", (w * fator, h * fator), 0)
    ImageDraw.Draw(m).rounded_rectangle((0, 0, w * fator - 1, h * fator - 1), RAIO * fator, fill=255)
    img.paste(f, (x0, y0), m.resize((w, h), Image.LANCZOS))


# ---------------------------------------------------------------- slides


def _rodape(img: Image.Image, d: ImageDraw.ImageDraw, c: dict, destaque) -> None:
    d.line((M, LINHA_RODAPE, W - M, LINHA_RODAPE), fill=CINZA_LINHA, width=2)
    base = H - 50
    if c.get("marca"):
        d.text((M, base), c["marca"], font=fonte(CORPO_FORTE, 30), fill=destaque, anchor="ls")
    if c.get("serie"):
        d.text((W - M, base), c["serie"], font=fonte(CORPO, 30), fill=TINTA, anchor="rs")


def _capa(img, d, s: dict, foto, destaque) -> None:
    largura = W - 2 * M
    for escala in (1, .92, .85, .78, .72):
        titulo = bloco(s["titulo"] or " ", TITULO, round(104 * escala), round(64 * escala), largura, 3, 1.08)
        sub = bloco(s["subtitulo"], CORPO, round(42 * escala), round(32 * escala), largura, 2, 1.42) if s["subtitulo"] else None
        chamada = 34 if s["chamada"] else 0
        textos = titulo.altura + (34 + sub.altura if sub else 0) + (60 + chamada if chamada else 0)
        altura_foto = LIMITE - M - 64 - textos
        if altura_foto >= 500:
            break
    altura_foto = max(480, min(660, altura_foto))
    colar_foto(img, foto, (M, M, W - M, M + altura_foto), s["foco"], destaque)
    y = M + altura_foto + 64
    y = escrever(d, titulo, M, y, largura, TINTA, destaque)
    if sub:
        escrever(d, sub, M, y + 34, largura, TEXTO, destaque)
    if s["chamada"]:
        f = fonte(CORPO_FORTE, 32)
        texto = s["chamada"]
        lt = f.getlength(texto)
        base = LIMITE
        x = W - M - 44 - 12 - lt
        d.text((x, base), texto, font=f, fill=destaque, anchor="ls")
        icone(img, "seta", (W - M - 44, base - 33), 44, destaque, 2.2)


def _item(img, d, s: dict, foto, destaque) -> None:
    largura = W - 2 * M
    x_dica = M + 66
    for escala in (1, .94, .88, .82, .76, .7):
        nome = bloco(s["nome"] or " ", TITULO_ITEM, round(84 * escala), round(56 * escala), largura, 2, 1.06)
        corpo = bloco(s["texto"], CORPO, round(35 * escala), round(26 * escala), largura, 9, 1.62, .035) \
            if s["texto"] else None
        dica = bloco(s["dica"], CORPO, round(30 * escala), round(24 * escala), W - M - x_dica, 3, 1.45, .01) \
            if s["dica"] else None
        textos = nome.altura + (30 + corpo.altura if corpo else 0) + (44 + max(dica.altura, 50) if dica else 0)
        altura_foto = LIMITE - M - 58 - textos
        if altura_foto >= 480:
            break
    altura_foto = max(440, min(760, altura_foto))
    colar_foto(img, foto, (M, M, W - M, M + altura_foto), s["foco"], destaque)
    y = M + altura_foto + 58
    y = escrever(d, nome, M, y, largura, destaque, destaque)
    if corpo:
        escrever(d, corpo, M, y + 30, largura, TEXTO, destaque, justificar=True)
    if dica:
        topo = LIMITE - max(dica.altura, 50)
        icone(img, "lampada", (M - 2, topo - 4), 50, destaque, 1.9)
        escrever(d, dica, x_dica, topo + (2 if len(dica.linhas) > 1 else 6), W - M - x_dica, TINTA, destaque)


def _final(img, d, s: dict, foto, destaque) -> None:
    largura = W - 2 * M
    largura_pergunta = largura - 190
    rodape_alt = 104
    for escala in (1, .93, .86, .8, .74):
        frase = bloco(s["frase"] or " ", TITULO_ITEM, round(70 * escala), round(46 * escala), largura, 4, 1.12)
        pergunta = bloco(s["pergunta"], CORPO, round(34 * escala), round(26 * escala), largura_pergunta, 3, 1.5, .01) \
            if s["pergunta"] else None
        textos = frase.altura + (40 + pergunta.altura if pergunta else 0) + 56 + rodape_alt
        altura_foto = LIMITE - M - 56 - textos
        if altura_foto >= 380:
            break
    altura_foto = max(340, min(540, altura_foto))
    colar_foto(img, foto, (M, M, W - M, M + altura_foto), s["foco"], destaque)
    y = M + altura_foto + 56
    y = escrever(d, frase, M, y, largura, TINTA, destaque)
    if pergunta:
        topo = y + 40
        fim = escrever(d, pergunta, M, topo, largura_pergunta, TEXTO, destaque)
        # o avião com o rastro tracejado, à direita da pergunta
        cx, cy = W - M - 50, topo + 22
        tracejado(img, (W - M - 196, max(fim, topo + 96) + 4), (W - M - 128, topo + 132), (cx - 34, cy + 26),
                  _clarear(destaque, .2))
        aviao(img, (cx, cy), 78, -.62, destaque)
    # salvar e falar com a gente, lado a lado
    topo = LIMITE - rodape_alt
    meio = W / 2
    d.line((meio, topo + 10, meio, LIMITE - 10), fill=CINZA_LINHA, width=2)
    for x, fim_celula, nome_icone, texto in ((M, meio - 30, "marcador", s["salvar"]),
                                            (meio + 30, W - M, "balao", s["contato"])):
        if not texto:
            continue
        b = bloco(texto, CORPO, 30, 23, fim_celula - (x + 66), 2, 1.36)
        centro = topo + rodape_alt / 2
        icone(img, nome_icone, (x, centro - 25), 50, destaque, 2.0)
        escrever(d, b, x + 66, centro - b.altura / 2, fim_celula - (x + 66), TINTA, destaque)


def desenhar(c: dict, n: int, foto: Image.Image | None = None) -> Image.Image:
    """O slide `n` (0 = capa) do carrossel, em RGB."""
    tipo, s = slides(c)[n]
    destaque = CORES[c["cor"]][1]
    img = Image.new("RGB", (W, H), BRANCO)
    d = ImageDraw.Draw(img)
    {"capa": _capa, "item": _item, "final": _final}[tipo](img, d, s, foto, destaque)
    _rodape(img, d, c, destaque)
    return img


def jpeg(img: Image.Image, qualidade: int = 92) -> bytes:
    saida = io.BytesIO()
    img.save(saida, "JPEG", quality=qualidade, optimize=True, progressive=True, subsampling=0)
    return saida.getvalue()


def nome_do_arquivo(c: dict) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", _sem_acento(c.get("destino") or "carrossel").lower()).strip("-")
    return base or "carrossel"


def _sem_acento(texto: str) -> str:
    import unicodedata

    return "".join(ch for ch in unicodedata.normalize("NFD", texto) if unicodedata.category(ch) != "Mn")
