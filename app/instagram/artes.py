"""Artes do Instagram a partir das promoções: a foto do destino com o trecho, o preço, as datas e a chamada.

Quatro modelos, cada um em dois formatos: feed (1080×1350, o 4:5 que ocupa mais espaço no feed) e story
(1080×1920, com as margens que o Instagram cobre com a barra de cima e a caixa de resposta).
Tudo é desenhado no servidor com o Pillow, sem navegador, nas fontes livres de app/fontes_imagem (OFL):
Plus Jakarta Sans (o destino), Barlow e Barlow Condensed (dados e preço) e Kaushan Script (o toque escrito à mão).
Sem foto, os modelos usam um fundo da marca: a arte sai do mesmo jeito.
"""
from __future__ import annotations

import io
import math
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

PASTA_APP = Path(__file__).resolve().parent.parent
FONTES = PASTA_APP / "fontes_imagem"

AZUL = (27, 70, 143)
AZUL_ESCURO = (14, 38, 84)
NOITE = (7, 18, 42)
LARANJA = (255, 145, 77)
LARANJA_FORTE = (240, 110, 36)
BRANCO = (255, 255, 255)
CINZA = (88, 100, 124)
CINZA_CLARO = (224, 229, 239)
PRETO = (0, 0, 0)

FORMATOS = {"feed": (1080, 1350), "story": (1080, 1920)}
NOMES_FORMATOS = {"feed": "Feed (4:5)", "story": "Story (9:16)"}
MODELOS = {
    "destaque": "Foto cheia",
    "bilhete": "Cartão de embarque",
    "moldura": "Foto na moldura",
    "faixa": "Faixa com preço",
}
# o avião desenhado (nariz para a direita), o mesmo da imagem da fila
AVIAO = [(5, 0), (1.5, -1), (-1.5, -4.2), (-3, -4.2), (-1.3, -1), (-4, -.6), (-5.2, -2), (-6.2, -2), (-5.5, 0),
         (-6.2, 2), (-5.2, 2), (-4, .6), (-1.3, 1), (-3, 4.2), (-1.5, 4.2), (1.5, 1)]


@dataclass
class Dados:
    """O que vai escrito na arte (montado de uma promoção em instagram.posts.dados_da_promocao)."""
    titulo: str                 # o destaque: "Lisboa", "Porto de Galinhas", "Resort Vila Galé"
    sobre_titulo: str = ""      # "SAINDO DE FORTALEZA", "PACOTE"
    sob_titulo: str = ""        # linha de apoio embaixo do título (o nome da oferta, num pacote)
    cod_origem: str = ""        # "FOR" (só passagem)
    cod_destino: str = ""       # "LIS"
    cidade_origem: str = ""     # "Fortaleza"
    cidade_destino: str = ""    # "Lisboa"
    selo: str = "PROMOÇÃO"
    rotulo_valor: str = "A PARTIR DE"
    valor_pre: str = ""         # "R$", "12x de R$"
    valor: str = "Consulte"     # "1.234", "500,00", "24.000"
    valor_pos: str = ""         # "milhas"
    viagem: str = ""            # "Ida e volta"
    datas: str = ""
    companhia: str = ""
    chamada: str = "Reserve pelo WhatsApp"
    contato: str = ""           # "(85) 99999-9999"
    perfil: str = ""            # "@mundialviagens"
    rodape: str = "Valores sujeitos a alteração e à disponibilidade."
    palavra: str = "Partiu"     # o toque escrito à mão (modelo faixa)

    lugar_etiqueta: str = ""    # a etiqueta com o pino na foto (pacote: o lugar)

    @property
    def passagem(self) -> bool:
        return bool(self.cod_origem and self.cod_destino)

    @property
    def rotulo_completo(self) -> str:
        """"IDA E VOLTA · A PARTIR DE" (o tipo da viagem fica no rótulo do preço, não nos detalhes)."""
        return f"{self.viagem.upper()} · {self.rotulo_valor}" if self.viagem else self.rotulo_valor

    @property
    def detalhes(self) -> list[str]:
        return [x for x in (self.datas, self.companhia) if x]


# ---------------------------------------------------------------- fontes e texto


@lru_cache(maxsize=96)
def fonte(nome: str, tamanho: int) -> ImageFont.FreeTypeFont:
    try:
        return ImageFont.truetype(str(FONTES / f"{nome}.ttf"), max(8, int(tamanho)))
    except OSError:
        return ImageFont.load_default(max(8, int(tamanho)))


def caber(texto: str, nome: str, maximo: int, largura: float, minimo: int = 18) -> ImageFont.FreeTypeFont:
    """A maior fonte (até `maximo`) em que o texto cabe na largura."""
    t = maximo
    while t > minimo and fonte(nome, t).getlength(texto) > largura:
        t -= 2
    return fonte(nome, t)


def _linhas(texto: str, f: ImageFont.FreeTypeFont, largura: float) -> list[str]:
    linhas, atual = [], ""
    for palavra in texto.split():
        tentativa = f"{atual} {palavra}".strip()
        if atual and f.getlength(tentativa) > largura:
            linhas.append(atual)
            atual = palavra
        else:
            atual = tentativa
    return linhas + ([atual] if atual else [])


def quebrar(texto: str, nome: str, maximo: int, largura: float, max_linhas: int = 2,
            minimo: int = 40) -> tuple[ImageFont.FreeTypeFont, list[str]]:
    """Fonte e linhas para o texto caber em até `max_linhas` linhas da largura, do maior tamanho possível."""
    t = maximo
    while True:
        f = fonte(nome, t)
        linhas = _linhas(texto, f, largura)
        if (len(linhas) <= max_linhas and all(f.getlength(x) <= largura for x in linhas)) or t <= minimo:
            if len(linhas) > max_linhas:  # nem no menor tamanho: corta com reticências
                linhas = linhas[:max_linhas]
                while linhas[-1] and f.getlength(linhas[-1] + "…") > largura:
                    linhas[-1] = linhas[-1][:-1]
                linhas[-1] = linhas[-1].rstrip() + "…"
            return f, linhas
        t -= 4


def _altura_linha(f: ImageFont.FreeTypeFont, fator: float = 1.0) -> int:
    subida, descida = f.getmetrics()
    return round((subida + descida * .35) * fator)


# ---------------------------------------------------------------- tela


class Tela:
    """A imagem (RGB, opaca) e os traços com borda lisa: formas desenhadas em 3x e reduzidas, sombras borradas em
    tamanho reduzido (o servidor é pequeno)."""

    def __init__(self, img: Image.Image):
        self.img = img
        self.W, self.H = img.size

    # --- pintura através de máscara
    def pintar(self, cor, mascara: Image.Image, xy, alfa: int = 255) -> None:
        if alfa < 255:
            mascara = mascara.point(lambda v: v * alfa // 255)
        x, y = round(xy[0]), round(xy[1])
        self.img.paste(cor, (x, y, x + mascara.width, y + mascara.height), mascara)

    def colar(self, camada: Image.Image, xy) -> None:
        """Camada RGBA por cima, respeitando a transparência."""
        self.img.paste(camada.convert("RGB"), (round(xy[0]), round(xy[1])), camada.getchannel("A"))

    def forma(self, caixa, desenhar, cor, alfa: int = 255, fator: int = 3) -> Image.Image:
        """Desenha uma forma com borda lisa. `desenhar(d, P, S)`: P(x, y) leva coordenadas da arte para a máscara e
        S(v) aumenta medidas. Devolve a máscara (para sombra, se quiser)."""
        x0, y0, x1, y1 = (math.floor(caixa[0]), math.floor(caixa[1]), math.ceil(caixa[2]), math.ceil(caixa[3]))
        w, h = max(1, x1 - x0), max(1, y1 - y0)
        m = Image.new("L", (w * fator, h * fator), 0)
        desenhar(ImageDraw.Draw(m), lambda x, y: ((x - x0) * fator, (y - y0) * fator), lambda v: v * fator)
        m = m.resize((w, h), Image.LANCZOS)
        self.pintar(cor, m, (x0, y0), alfa)
        return m

    def caixa(self, caixa, raio: float, cor, alfa: int = 255) -> None:
        x0, y0, x1, y1 = caixa
        self.forma(caixa, lambda d, P, S: d.rounded_rectangle((*P(x0, y0), *P(x1, y1)), S(raio), fill=255), cor, alfa)

    def circulo(self, centro, raio: float, cor, alfa: int = 255) -> None:
        cx, cy = centro
        self.forma((cx - raio, cy - raio, cx + raio, cy + raio),
                   lambda d, P, S: d.ellipse((*P(cx - raio, cy - raio), *P(cx + raio, cy + raio)), fill=255), cor, alfa)

    def sombra(self, caixa, raio: float, desfoque: float = 28, dy: float = 14, alfa: int = 120,
               mascara: Image.Image | None = None) -> None:
        """Sombra suave de uma caixa arredondada (ou de uma máscara pronta, do tamanho da caixa)."""
        x0, y0, x1, y1 = (round(v) for v in caixa)
        red = 4
        pad = round(desfoque * 2)
        w, h = (x1 - x0 + 2 * pad) // red + 1, (y1 - y0 + 2 * pad) // red + 1
        m = Image.new("L", (w, h), 0)
        if mascara is not None:
            m.paste(mascara.resize((max(1, (x1 - x0) // red), max(1, (y1 - y0) // red))), (pad // red, pad // red))
        else:
            ImageDraw.Draw(m).rounded_rectangle((pad // red, pad // red, (pad + x1 - x0) // red, (pad + y1 - y0) // red),
                                                raio / red, fill=255)
        m = m.filter(ImageFilter.GaussianBlur(desfoque / red)).resize((w * red, h * red), Image.BILINEAR)
        self.pintar(PRETO, m, (x0 - pad, y0 - pad + dy), alfa)

    def degrade(self, y0: float, y1: float, cor, alfa0: int, alfa1: int, curva: float = 1.0) -> None:
        """Faixa de cor que vai de `alfa0` (em y0) a `alfa1` (em y1)."""
        y0, y1 = round(y0), round(y1)
        if y1 <= y0:
            return
        tabela = [round(alfa0 + (alfa1 - alfa0) * (v / 255) ** curva) for v in range(256)]
        m = Image.linear_gradient("L").resize((self.W, y1 - y0), Image.BILINEAR).point(tabela)
        self.pintar(cor, m, (0, y0))

    # --- texto
    def texto(self, xy, texto: str, f: ImageFont.FreeTypeFont, cor, anchor: str = "ls", alfa: int = 255,
              sombra: float = 0, sombra_alfa: int = 120) -> tuple[int, int, int, int]:
        d = ImageDraw.Draw(self.img)
        x0, y0, x1, y1 = d.textbbox(xy, texto, font=f, anchor=anchor)
        x0, y0, x1, y1 = math.floor(x0), math.floor(y0), math.ceil(x1), math.ceil(y1)
        pad = max(4, round(sombra * 3))
        m = Image.new("L", (x1 - x0 + 2 * pad, y1 - y0 + 2 * pad), 0)
        ImageDraw.Draw(m).text((xy[0] - x0 + pad, xy[1] - y0 + pad), texto, font=f, fill=255, anchor=anchor)
        if sombra:
            s = m.filter(ImageFilter.GaussianBlur(sombra))
            self.pintar(PRETO, s, (x0 - pad, y0 - pad + max(2, sombra * .6)), sombra_alfa)
        self.pintar(cor, m, (x0 - pad, y0 - pad), alfa)
        return x0, y0, x1, y1

    def espacado(self, xy, texto: str, f: ImageFont.FreeTypeFont, cor, espaco: float, alinhar: str = "l",
                 alfa: int = 255, sombra: float = 0) -> float:
        """Texto em caixa alta com letras afastadas (o Pillow não afasta). `xy` é a linha de base."""
        largura = sum(f.getlength(c) for c in texto) + espaco * max(0, len(texto) - 1)
        x, y = xy
        x -= {"m": largura / 2, "r": largura}.get(alinhar, 0)
        for c in texto:
            if c != " ":
                self.texto((x, y), c, f, cor, anchor="ls", alfa=alfa, sombra=sombra)
            x += f.getlength(c) + espaco
        return largura

    # --- ícones
    def aviao(self, centro, tamanho: float, angulo: float, cor, alfa: int = 255) -> None:
        cx, cy = centro
        e = tamanho / 12.4
        cos, sen = math.cos(angulo), math.sin(angulo)
        pontos = [(cx + e * (x * cos - y * sen), cy + e * (x * sen + y * cos)) for x, y in AVIAO]
        xs, ys = [p[0] for p in pontos], [p[1] for p in pontos]
        self.forma((min(xs) - 2, min(ys) - 2, max(xs) + 2, max(ys) + 2),
                   lambda d, P, S: d.polygon([P(x, y) for x, y in pontos], fill=255), cor, alfa)

    def calendario(self, xy, tamanho: float, cor, alfa: int = 255) -> None:
        x, y = xy
        t = tamanho

        def desenhar(d, P, S):
            d.rounded_rectangle((*P(x, y + t * .14), *P(x + t, y + t)), S(t * .18), outline=255, width=round(S(t * .1)))
            d.rectangle((*P(x, y + t * .3), *P(x + t, y + t * .4)), fill=255)
            for fx in (.28, .72):
                d.rounded_rectangle((*P(x + t * fx - t * .06, y), *P(x + t * fx + t * .06, y + t * .26)), S(t * .05), fill=255)
            for fx, fy in ((.3, .62), (.52, .62), (.74, .62), (.3, .8), (.52, .8)):
                d.ellipse((*P(x + t * fx - t * .055, y + t * fy - t * .055), *P(x + t * fx + t * .055, y + t * fy + t * .055)), fill=255)
        self.forma((x - 2, y - 2, x + t + 2, y + t + 2), desenhar, cor, alfa)

    def pino(self, xy, tamanho: float, cor, alfa: int = 255) -> None:
        """Marcador de lugar (gota com furo)."""
        x, y = xy
        t = tamanho
        r = t * .36

        def desenhar(d, P, S):
            cx, cy = x + t * .5, y + r
            d.ellipse((*P(cx - r, cy - r), *P(cx + r, cy + r)), fill=255)
            d.polygon([P(cx - r * .86, cy + r * .5), P(cx + r * .86, cy + r * .5), P(cx, y + t)], fill=255)
            d.ellipse((*P(cx - r * .42, cy - r * .42), *P(cx + r * .42, cy + r * .42)), fill=0)
        self.forma((x - 2, y - 2, x + t + 2, y + t + 2), desenhar, cor, alfa)

    def conversa(self, xy, tamanho: float, cor, alfa: int = 255) -> None:
        """Balão de conversa (chamada para o WhatsApp, sem imitar a marca)."""
        x, y = xy
        t = tamanho

        def desenhar(d, P, S):
            d.ellipse((*P(x, y), *P(x + t, y + t * .86)), fill=255)
            d.polygon([P(x + t * .12, y + t * .6), P(x + t * .36, y + t * .78), P(x + t * .02, y + t)], fill=255)
            for fx in (.3, .5, .7):
                d.ellipse((*P(x + t * fx - t * .065, y + t * .43 - t * .065), *P(x + t * fx + t * .065, y + t * .43 + t * .065)), fill=0)
        self.forma((x - 2, y - 2, x + t + 2, y + t + 2), desenhar, cor, alfa)

    # --- logo da agência
    def logo(self, xy, altura: float, variante: str = "claro", alinhar: str = "l", sombra: bool = True) -> tuple[float, float]:
        lg = _logo(variante)
        w = round(altura * lg.width / lg.height)
        lg = lg.resize((w, round(altura)), Image.LANCZOS)
        x = xy[0] - {"m": w / 2, "r": w}.get(alinhar, 0)
        if sombra:  # foto clara (céu, areia): a sombra separa o logo do fundo
            pad = 30
            s = Image.new("L", (w + 2 * pad, lg.height + 2 * pad), 0)
            s.paste(lg.getchannel("A"), (pad, pad))
            self.pintar(PRETO, s.filter(ImageFilter.GaussianBlur(9)), (x - pad, xy[1] - pad + 3), 150)
        self.colar(lg, (x, xy[1]))
        return x, x + w


@lru_cache(maxsize=4)
def _logo(variante: str) -> Image.Image:
    """Logo da Mundial Viagens sem fundo (o "m" branco e "viagens" laranja). Variante "azul": o branco vira o azul
    da marca, para fundo claro."""
    try:
        lg = Image.open(PASTA_APP / "static" / "logo-claro.png").convert("RGBA")
    except OSError:
        return Image.new("RGBA", (300, 100), (0, 0, 0, 0))
    if variante == "azul":
        r, g, b, a = lg.split()
        claro = ImageChops.darker(r, ImageChops.darker(g, b)).point(lambda v: 255 if v > 170 else 0)
        azul = Image.new("RGBA", lg.size, AZUL + (255,))
        azul.putalpha(a)
        lg = Image.composite(azul, lg, claro)
    return lg


# ---------------------------------------------------------------- foto e fundo


def preparar_foto(foto: Image.Image, tamanho: tuple[int, int], foco: tuple[float, float] = (.5, .42)) -> Image.Image:
    foto = ImageOps.exif_transpose(foto).convert("RGB")
    foto = ImageOps.fit(foto, tamanho, Image.LANCZOS, centering=foco)
    foto = ImageEnhance.Color(foto).enhance(1.12)
    return ImageEnhance.Contrast(foto).enhance(1.05)


def fundo_marca(tamanho: tuple[int, int], quente: bool = False) -> Image.Image:
    """Fundo da marca quando não há foto: degradê azul (ou pôr do sol, `quente`) com rotas de voo tênues."""
    W, H = tamanho
    topo, base = (AZUL_ESCURO, AZUL) if not quente else ((38, 52, 120), (236, 120, 70))
    g = Image.linear_gradient("L").resize((W, H), Image.BILINEAR)
    img = Image.composite(Image.new("RGB", (W, H), base), Image.new("RGB", (W, H), topo), g)
    t = Tela(img)
    # brilho quente embaixo
    brilho = Image.new("L", (W // 4, H // 4), 0)
    ImageDraw.Draw(brilho).ellipse((-W // 8, H // 4 * .62, W // 4 + W // 8, H // 4 * 1.3), fill=150 if quente else 90)
    brilho = brilho.filter(ImageFilter.GaussianBlur(W / 18)).resize((W, H), Image.BILINEAR)
    t.pintar(LARANJA, brilho, (0, 0), 255)
    # rotas de voo: as três numa máscara só, desenhada em 2x
    rotas = Image.new("L", (W * 2, H * 2), 0)
    dr = ImageDraw.Draw(rotas)
    for (a, b, c), alfa in ((((-60, H * .62), (W * .42, H * .3), (W + 60, H * .52)), 70),
                            (((-60, H * .74), (W * .5, H * .44), (W + 60, H * .66)), 40),
                            (((-60, H * .3), (W * .55, H * .05), (W + 60, H * .22)), 30)):
        pontos = [(2 * ((1 - s) ** 2 * a[0] + 2 * (1 - s) * s * b[0] + s * s * c[0]),
                   2 * ((1 - s) ** 2 * a[1] + 2 * (1 - s) * s * b[1] + s * s * c[1])) for s in (i / 80 for i in range(81))]
        dr.line(pontos, fill=alfa, width=8, joint="curve")
    t.pintar(LARANJA, rotas.resize((W, H), Image.LANCZOS), (0, 0))
    t.aviao((W * .78, H * .2), W * .16, -.35, BRANCO, 40)
    return img


# ---------------------------------------------------------------- partes comuns


def _preco(t: Tela, d: Dados, x: float, base: float, tamanho: float, cor, alinhar: str = "l",
           cor_pre=None) -> tuple[float, float]:
    """Escreve "R$ 1.234" com o R$ menor. Devolve (início, fim) no eixo x."""
    f_pre = fonte("barlow-condensed-700", tamanho * .42)
    f_valor = fonte("barlow-condensed-800", tamanho)
    f_pos = fonte("barlow-condensed-700", tamanho * .38)
    pre = d.valor_pre + " " if d.valor_pre else ""
    pos = " " + d.valor_pos if d.valor_pos else ""
    largura = f_pre.getlength(pre) + (tamanho * .05 if pre else 0) + f_valor.getlength(d.valor) + f_pos.getlength(pos)
    x0 = x - {"m": largura / 2, "r": largura}.get(alinhar, 0)
    cx = x0
    if pre:
        t.texto((cx, base - tamanho * .5), pre, f_pre, cor_pre or cor, anchor="ls")
        cx += f_pre.getlength(pre) + tamanho * .05
    t.texto((cx, base), d.valor, f_valor, cor, anchor="ls")
    cx += f_valor.getlength(d.valor)
    if pos:
        t.texto((cx, base), pos, f_pos, cor_pre or cor, anchor="ls")
    return x0, x0 + largura


def _largura_preco(d: Dados, tamanho: float) -> float:
    pre = d.valor_pre + " " if d.valor_pre else ""
    pos = " " + d.valor_pos if d.valor_pos else ""
    return (fonte("barlow-condensed-700", tamanho * .42).getlength(pre) + (tamanho * .05 if pre else 0)
            + fonte("barlow-condensed-800", tamanho).getlength(d.valor)
            + fonte("barlow-condensed-700", tamanho * .38).getlength(pos))


def _tamanho_preco(d: Dados, maximo: float, largura: float, minimo: float = 40) -> float:
    t = maximo
    while t > minimo and _largura_preco(d, t) > largura:
        t -= 2
    return t


def _selo(t: Tela, d: Dados, direita: float, topo: float, tamanho: float = 30, fundo=LARANJA, cor=BRANCO) -> None:
    if not d.selo:
        return
    f = fonte("barlow-condensed-700", tamanho)
    esp = tamanho * .1
    largura = sum(f.getlength(c) for c in d.selo) + esp * (len(d.selo) - 1)
    px, alt = tamanho * .75, tamanho * 1.55
    x0 = direita - largura - 2 * px
    t.caixa((x0, topo, direita, topo + alt), alt / 2, fundo)
    t.espacado((x0 + px, topo + alt * .5 + tamanho * .36), d.selo, f, cor, esp)


def _detalhes(t: Tela, d: Dados, x: float, base: float, tamanho: float, cor, largura: float, alfa: int = 240,
              sombra: float = 0, icone=True) -> None:
    """Linha "📅 mar a jun/2027 · LATAM · Ida e volta" (com o calendário desenhado)."""
    partes = d.detalhes
    if not partes:
        return
    texto = "  ·  ".join(partes)
    ic = tamanho * .95 if icone and d.datas else 0
    f = caber(texto, "barlow-600", round(tamanho), largura - ic * 1.4, minimo=20)
    if ic:
        ic = f.size * .95
        t.calendario((x, base - ic * .92), ic, cor, alfa)
        x += ic * 1.4
    t.texto((x, base), texto, f, cor, alfa=alfa, sombra=sombra)


def _largura_espacada(texto: str, f: ImageFont.FreeTypeFont, espaco: float) -> float:
    return sum(f.getlength(c) for c in texto) + espaco * max(0, len(texto) - 1)


def _contato(d: Dados) -> str:
    return d.contato or (d.perfil and f"ou chame no direct {d.perfil}") or ""


# ---------------------------------------------------------------- modelos


def _destaque(t: Tela, d: Dados, story: bool) -> None:
    """Foto cheia: o destino grande embaixo, o preço numa caixa laranja e a chamada ao lado."""
    W, H = t.W, t.H
    m = 64
    topo = 220 if story else 60
    baixo = H - (300 if story else 56)

    # medidas, de baixo para cima
    caixa_h = 196 if story else 172
    caixa_b = baixo - (56 if story else 46)
    caixa_t = caixa_b - caixa_h
    tam = _tamanho_preco(d, 118 if story else 104, 560)
    f_rot = fonte("barlow-condensed-700", 26)
    largura_caixa = max(_largura_preco(d, tam), _largura_espacada(d.rotulo_completo, f_rot, 2.4)) + 76
    y = caixa_t - (44 if story else 38)
    y_det = y if d.detalhes else None
    if d.detalhes:
        y -= 62 if story else 54
    f_sob = caber(d.sob_titulo, "barlow-600", 36 if story else 32, W - 2 * m, minimo=22) if d.sob_titulo else None
    y_sob = y if f_sob else None
    if f_sob:
        y -= f_sob.size + 24
    f_tit, linhas = quebrar(d.titulo, "jakarta-800", 168 if story else 150, W - 2 * m, max_linhas=2, minimo=60)
    alt = _altura_linha(f_tit, .92)
    y_tit = y - alt * (len(linhas) - 1)          # linha de base da primeira linha do título
    y_sobre = y_tit - f_tit.size * .82 - 26
    topo_conteudo = (y_sobre - 40) if d.sobre_titulo else (y_tit - f_tit.size * .82)

    # fundo: escurece em cima (logo) e embaixo, a partir do começo do texto
    t.degrade(0, topo + 280, PRETO, 150, 0, curva=.9)
    g0 = max(H * .18, topo_conteudo - (300 if story else 240))
    t.degrade(g0, topo_conteudo, NOITE, 0, 160, curva=1.2)
    t.degrade(topo_conteudo, H, NOITE, 160, 245)
    t.logo((m, topo), 92 if story else 84)
    _selo(t, d, W - m, topo + (10 if story else 8), 32 if story else 30)

    t.texto((m, baixo), d.rodape, fonte("barlow-500", 24 if story else 22), BRANCO, alfa=150)
    if d.perfil:
        t.texto((W - m, baixo), d.perfil, fonte("barlow-700", 26 if story else 24), BRANCO, anchor="rs", alfa=210)
    t.sombra((m, caixa_t, m + largura_caixa, caixa_b), 30, desfoque=26, dy=12, alfa=110)
    t.caixa((m, caixa_t, m + largura_caixa, caixa_b), 30, LARANJA)
    t.espacado((m + 38, caixa_t + (54 if story else 48)), d.rotulo_completo, f_rot, BRANCO, 2.4, alfa=240)
    _preco(t, d, m + 38, caixa_b - (34 if story else 30), tam, BRANCO)

    cx = m + largura_caixa + 34
    sobra = W - m - cx
    contato = _contato(d)
    if sobra > 220:
        meio = (caixa_t + caixa_b) / 2
        t.conversa((cx, meio - (66 if contato else 24)), 44, LARANJA)
        f1 = caber(d.chamada, "barlow-600", 32 if story else 30, sobra - 64, minimo=20)
        t.texto((cx + 60, meio - (30 if contato else -10)), d.chamada, f1, BRANCO, alfa=240, sombra=3)
        if contato:
            t.texto((cx, meio + 34), contato, caber(contato, "barlow-700", 42 if story else 38, sobra, minimo=20),
                    BRANCO, sombra=4)

    if y_det is not None:
        _detalhes(t, d, m, y_det, 32 if story else 30, BRANCO, W - 2 * m, sombra=4)
    if f_sob:
        t.texto((m, y_sob), d.sob_titulo, f_sob, BRANCO, alfa=240, sombra=4)
    for i, linha in enumerate(linhas):
        t.texto((m - f_tit.size * .04, y_tit + i * alt), linha, f_tit, BRANCO, sombra=10, sombra_alfa=120)
    if d.sobre_titulo:
        f2 = fonte("barlow-condensed-700", 36 if story else 33)
        x = m
        if d.passagem:
            t.aviao((m + 18, y_sobre - 12), 38, -.32, LARANJA)
            x += 48
        t.espacado((x, y_sobre), d.sobre_titulo, f2, LARANJA, 3, sombra=4)


def _bilhete(t: Tela, d: Dados, story: bool) -> None:
    """Cartão de embarque branco sobre a foto, com o destino escrito à mão em cima."""
    W, H = t.W, t.H
    m = 60
    topo = 220 if story else 58
    t.degrade(0, topo + 320, PRETO, 150, 0, curva=.8)
    t.degrade(H * .38, H, NOITE, 0, 225, curva=1.1)
    t.logo((m, topo), 88 if story else 80)
    _selo(t, d, W - m, topo + 8, 30)

    ch = 500 if story else 452
    cb = H - (300 if story else 112)
    ct = cb - ch
    x0, x1 = m, W - m
    corte = ct + ch * .6
    r_furo = 26

    def desenhar(dr, P, S):
        dr.rounded_rectangle((*P(x0, ct), *P(x1, cb)), S(34), fill=255)
        for cx in (x0, x1):
            dr.ellipse((*P(cx - r_furo, corte - r_furo), *P(cx + r_furo, corte + r_furo)), fill=0)
    t.sombra((x0, ct, x1, cb), 34, desfoque=34, dy=18, alfa=140)
    t.forma((x0, ct, x1, cb), desenhar, BRANCO)
    x = x0 + 46
    while x < x1 - 46:
        t.caixa((x, corte - 2, min(x + 16, x1 - 46), corte + 2), 2, CINZA_CLARO)
        x += 30

    p = x0 + 46
    f_rot = fonte("barlow-condensed-700", 24)
    t.espacado((p, ct + 56), "CARTÃO DE EMBARQUE", f_rot, CINZA, 2.6)
    if d.companhia:
        fc = caber(d.companhia.upper(), "barlow-condensed-700", 28, 300)
        t.espacado((x1 - 46, ct + 56), d.companhia.upper(), fc, AZUL, 2, alinhar="r")
    if d.passagem:
        f_cod = fonte("barlow-condensed-800", 132 if story else 124)
        base = ct + (206 if story else 190)
        t.texto((p, base), d.cod_origem, f_cod, AZUL)
        t.texto((x1 - 46, base), d.cod_destino, f_cod, AZUL, anchor="rs")
        a = p + f_cod.getlength(d.cod_origem) + 34
        b = x1 - 46 - f_cod.getlength(d.cod_destino) - 34
        ay, topo_arco = base - 44, base - 96
        pontos = [((1 - s) ** 2 * a + 2 * (1 - s) * s * (a + b) / 2 + s * s * b,
                   (1 - s) ** 2 * ay + 2 * (1 - s) * s * topo_arco + s * s * ay) for s in (i / 60 for i in range(61))]
        segmentos = [pontos[i:i + 3] for i in range(0, 60, 4) if not 26 <= i <= 34]

        def tracejado(dr, P, S):
            for sg in segmentos:
                dr.line([P(x, y) for x, y in sg], fill=255, width=round(S(5)))
        t.forma((a - 10, topo_arco - 10, b + 10, ay + 10), tracejado, LARANJA)
        t.aviao(((a + b) / 2, (ay + topo_arco) / 2 - 2), 50, 0, LARANJA_FORTE)
        metade = (x1 - x0) / 2 - 70
        t.texto((p, base + 46), d.cidade_origem, caber(d.cidade_origem, "barlow-600", 28, metade), CINZA)
        t.texto((x1 - 46, base + 46), d.cidade_destino, caber(d.cidade_destino, "barlow-600", 28, metade), CINZA,
                anchor="rs")
    else:
        f, linhas = quebrar(d.titulo, "jakarta-800", 76, x1 - x0 - 92, max_linhas=2, minimo=40)
        alt = _altura_linha(f, .95)
        base = ct + 96 + f.size * .82
        for i, linha in enumerate(linhas):
            t.texto((p, base + i * alt), linha, f, AZUL)
        if d.sob_titulo:
            t.texto((p, base + len(linhas) * alt - alt * .25), d.sob_titulo,
                    caber(d.sob_titulo, "barlow-600", 28, x1 - x0 - 92), CINZA)

    base_rot = corte + 56
    tam = _tamanho_preco(d, 92 if story else 84, (x1 - x0) * .5)
    esquerda = x1 - 46 - _largura_preco(d, tam) - 40 - p
    t.espacado((x1 - 46, base_rot), d.rotulo_valor, f_rot, CINZA, 2.2, alinhar="r")
    _preco(t, d, x1 - 46, cb - 44, tam, LARANJA_FORTE, alinhar="r")
    if d.datas:
        t.espacado((p, base_rot), "DATAS", f_rot, CINZA, 2.6)
        t.texto((p, base_rot + 46), d.datas, caber(d.datas, "barlow-700", 34, esquerda, minimo=20), AZUL)
    if d.viagem:
        t.texto((p, cb - 44), d.viagem, caber(d.viagem, "barlow-600", 28, esquerda, minimo=18), CINZA)

    # chamada logo acima do cartão e o destino escrito à mão no espaço de cima
    contato = _contato(d)
    linha_chamada = f"{d.chamada} {contato}".strip() if contato else d.chamada
    f_ch = caber(linha_chamada, "barlow-700", 34 if story else 32, W - 2 * m - 70, minimo=20)
    yc = ct - (46 if story else 40)
    largura = f_ch.getlength(linha_chamada) + 58
    xc = (W - largura) / 2
    t.conversa((xc, yc - f_ch.size * .86), f_ch.size * 1.05, LARANJA)
    t.texto((xc + 58, yc), linha_chamada, f_ch, BRANCO, sombra=5)

    nome = d.cidade_destino if d.passagem else (d.titulo if len(d.titulo) <= 24 else d.palavra)
    f, linhas = quebrar(nome, "kaushan-400", 190 if story else 170, W - 2 * m, max_linhas=2, minimo=70)
    alt = _altura_linha(f, .9)
    caixas = [f.getbbox(x, anchor="ls") for x in linhas]
    sobe, desce = -caixas[0][1], caixas[-1][3]
    altura_bloco = sobe + alt * (len(linhas) - 1) + desce + (64 if d.sobre_titulo else 0)
    area0, area1 = topo + (150 if story else 120), yc - (90 if story else 70)
    y_bloco = area0 + max(0, (area1 - area0 - altura_bloco) / 2)
    if d.sobre_titulo:
        t.espacado((W / 2, y_bloco + 30), d.sobre_titulo, fonte("barlow-condensed-700", 34), BRANCO, 3.4,
                   alinhar="m", sombra=5)
        y_bloco += 64
    for i, linha in enumerate(linhas):
        t.texto((W / 2, y_bloco + sobe + i * alt), linha, f, BRANCO, anchor="ms", sombra=12, sombra_alfa=140)


def _moldura(t: Tela, d: Dados, story: bool, foto: Image.Image | None) -> None:
    """Fundo da marca com a foto numa moldura inclinada; o texto embaixo."""
    W, H = t.W, t.H
    m = 60
    topo = 220 if story else 56
    baixo = H - (300 if story else 52)
    titulo = d.cidade_destino if d.passagem else d.titulo

    # medidas do texto (de baixo para cima)
    linha_preco = baixo - (74 if story else 60)
    tam = _tamanho_preco(d, 104 if story else 92, W * .5)
    y_rot = linha_preco - tam - 10
    f_tit, linhas = quebrar(titulo, "jakarta-800", 116 if story else 96, W - 2 * m, max_linhas=2, minimo=50)
    alt = _altura_linha(f_tit, .92)
    altura_texto = ((42 if d.sobre_titulo else 0) + f_tit.size * .82 + alt * (len(linhas) - 1)
                    + (54 if d.sob_titulo else 0) + (54 if d.detalhes else 0))
    y_texto = y_rot - (62 if story else 54) - altura_texto

    # a foto ocupa o que sobra entre o logo e o texto
    angulo = 2.6
    borda = 18
    fw = W - 150
    area0, area1 = topo + (130 if story else 112), y_texto - (80 if story else 62)
    caber_alt = (area1 - area0) - fw * math.sin(math.radians(angulo)) - 2 * borda
    fh = round(max(300, min(fw * (1.05 if story else .72), caber_alt)))
    quadro = Image.new("RGBA", (fw + 2 * borda, fh + 2 * borda), (0, 0, 0, 0))
    mq = Image.new("L", (quadro.width * 2, quadro.height * 2), 0)
    ImageDraw.Draw(mq).rounded_rectangle((0, 0, mq.width - 1, mq.height - 1), 44, fill=255)
    quadro.paste(BRANCO, (0, 0), mq.resize(quadro.size, Image.LANCZOS))
    retrato = preparar_foto(foto, (fw, fh)) if foto is not None else fundo_marca((fw, fh), quente=True)
    mf = Image.new("L", (fw * 2, fh * 2), 0)
    ImageDraw.Draw(mf).rounded_rectangle((0, 0, mf.width - 1, mf.height - 1), 32, fill=255)
    quadro.paste(retrato, (borda, borda), mf.resize((fw, fh), Image.LANCZOS))
    girado = quadro.rotate(angulo, resample=Image.BICUBIC, expand=True)
    gx = (W - girado.width) / 2
    gy = area0 + max(0, (area1 - area0 - girado.height) / 2)
    t.logo((m, topo), 84 if story else 76)
    _selo(t, d, W - m, topo + 6, 30)
    t.sombra((gx, gy, gx + girado.width, gy + girado.height), 40, desfoque=34, dy=22, alfa=150,
             mascara=girado.getchannel("A"))
    t.colar(girado, (gx, gy))
    fim_foto = gy + girado.height

    lugar = d.cidade_destino or d.lugar_etiqueta
    if lugar:
        f = caber(lugar, "barlow-700", 34, W * .5)
        lw = f.getlength(lugar) + 96
        ex, ey = m + 30, fim_foto - 78
        t.sombra((ex, ey, ex + lw, ey + 66), 33, desfoque=16, dy=8, alfa=90)
        t.caixa((ex, ey, ex + lw, ey + 66), 33, BRANCO)
        t.pino((ex + 24, ey + 15), 36, LARANJA_FORTE)
        t.texto((ex + 70, ey + 46), lugar, f, AZUL)

    # texto
    t.texto((W / 2, baixo), d.rodape, fonte("barlow-500", 22), BRANCO, anchor="ms", alfa=150)
    y = y_texto
    if d.sobre_titulo:
        y += 32
        t.espacado((m, y), d.sobre_titulo, fonte("barlow-condensed-700", 32), LARANJA, 3)
        y += 10
    for i, linha in enumerate(linhas):
        t.texto((m - 3, y + f_tit.size * .82 + i * alt), linha, f_tit, BRANCO)
    y += f_tit.size * .82 + alt * (len(linhas) - 1)
    if d.sob_titulo:
        y += 54
        t.texto((m, y), d.sob_titulo, caber(d.sob_titulo, "barlow-600", 30, W - 2 * m, minimo=20), BRANCO, alfa=230)
    if d.detalhes:
        y += 54
        _detalhes(t, d, m, y, 29, BRANCO, W - 2 * m, alfa=230)

    t.espacado((m, y_rot), d.rotulo_completo, fonte("barlow-condensed-700", 26), BRANCO, 2.4, alfa=215)
    _preco(t, d, m, linha_preco, tam, LARANJA)
    contato = _contato(d)
    if contato:
        f = caber(contato, "barlow-700", 32, W * .36, minimo=20)
        pw = f.getlength(contato) + 98
        px1, py1 = W - m, linha_preco + 6
        py0 = py1 - 78
        t.caixa((px1 - pw, py0, px1, py1), 39, BRANCO)
        t.conversa((px1 - pw + 24, py0 + 18), 40, LARANJA_FORTE)
        t.texto((px1 - pw + 76, py0 + 52), contato, f, AZUL)
        t.texto((px1 - pw / 2, py0 - 16), d.chamada, caber(d.chamada, "barlow-600", 24, pw, minimo=16), BRANCO,
                anchor="ms", alfa=225)


def _faixa(t: Tela, d: Dados, story: bool, foto: Image.Image | None) -> None:
    """Foto em cima com corte diagonal, selo redondo do preço e o texto no branco."""
    W, H = t.W, t.H
    m = 64
    baixo = H - (300 if story else 52)
    by1 = baixo - 40
    bh = 92

    # medidas do texto no branco (de baixo para cima), para o corte da foto ficar logo acima
    f_pal = fonte("kaushan-400", 84 if story else 74)
    f_tit, linhas = quebrar(d.titulo, "jakarta-800", 116 if story else 98, W - 2 * m, max_linhas=2, minimo=48)
    alt = _altura_linha(f_tit, .92)
    apoio = d.sob_titulo or (f"Saindo de {d.cidade_origem}" if d.cidade_origem else "")
    altura = (f_pal.size * .72 + 22 + f_tit.size * .82 + alt * (len(linhas) - 1)
              + (52 if apoio else 0) + (52 if d.detalhes else 0))
    y0 = by1 - bh - (64 if story else 48) - altura
    corte_e = min(H * (.62 if story else .66), max(H * .42, y0 - (96 if story else 80)))
    corte_d = corte_e - H * (.09 if story else .11)

    alto = round(corte_e) + 10
    foto_img = preparar_foto(foto, (W, alto)) if foto is not None else fundo_marca((W, alto))
    mm = Image.new("L", (W * 2, alto * 2), 0)
    ImageDraw.Draw(mm).polygon([(0, 0), (W * 2, 0), (W * 2, corte_d * 2), (0, corte_e * 2)], fill=255)
    t.img.paste(foto_img, (0, 0), mm.resize((W, alto), Image.LANCZOS))
    t.forma((0, corte_d - 4, W, corte_e + 24),
            lambda dr, P, S: dr.polygon([P(0, corte_e), P(W, corte_d), P(W, corte_d + 14), P(0, corte_e + 14)], fill=255),
            LARANJA)
    topo = 220 if story else 56
    t.degrade(0, topo + 260, PRETO, 140, 0, curva=.9)
    t.logo((m, topo), 88 if story else 80)
    _selo(t, d, W - m, topo + 8, 30)

    # selo redondo do preço, em cima do corte do lado direito
    r = 168 if story else 156
    cx, cy = W - m - r + 6, corte_d + 6
    t.sombra((cx - r, cy - r, cx + r, cy + r), r, desfoque=30, dy=16, alfa=130)
    t.circulo((cx, cy), r, BRANCO)
    t.circulo((cx, cy), r - 10, LARANJA)
    tam = _tamanho_preco(d, 92, r * 1.62, minimo=34)
    t.espacado((cx, cy - tam * .55), d.rotulo_valor, caber(d.rotulo_valor, "barlow-condensed-700", 24, r * 1.4), BRANCO,
               1.6, alinhar="m")
    _preco(t, d, cx, cy + tam * .5, tam, BRANCO, alinhar="m")
    if d.viagem:
        t.texto((cx, cy + tam * .5 + 40), d.viagem.upper(), caber(d.viagem.upper(), "barlow-condensed-700", 26, r * 1.3),
                BRANCO, anchor="ms", alfa=235)

    y = y0 + f_pal.size * .72
    t.texto((m - 4, y), d.palavra, f_pal, LARANJA_FORTE)
    y += 22
    for i, linha in enumerate(linhas):
        t.texto((m - 3, y + f_tit.size * .82 + i * alt), linha, f_tit, AZUL)
    y += f_tit.size * .82 + alt * (len(linhas) - 1)
    if apoio:
        y += 52
        t.texto((m, y), apoio, caber(apoio, "barlow-600", 32, W - 2 * m, minimo=20), CINZA)
    if d.detalhes:
        y += 52
        _detalhes(t, d, m, y, 30, CINZA, W - 2 * m, alfa=255)

    contato = _contato(d)
    texto = f"{d.chamada}  {contato}".strip() if contato else d.chamada
    f = caber(texto, "barlow-700", 34, W - 2 * m - 120, minimo=20)
    t.caixa((m, by1 - bh, W - m, by1), bh / 2, AZUL)
    larg = f.getlength(texto) + 62
    bx = (W - larg) / 2
    t.conversa((bx, by1 - bh / 2 - 22), 44, LARANJA)
    t.texto((bx + 62, by1 - bh / 2 + f.size * .36), texto, f, BRANCO)
    t.texto((W / 2, baixo + 4), d.rodape, fonte("barlow-500", 22), CINZA, anchor="ms", alfa=200)


# ---------------------------------------------------------------- entrada


def gerar(dados: Dados, modelo: str = "destaque", formato: str = "feed", foto: Image.Image | None = None,
          qualidade: int = 90) -> bytes:
    """JPEG da arte (o Instagram só publica JPEG)."""
    if modelo not in MODELOS:
        modelo = "destaque"
    W, H = FORMATOS.get(formato, FORMATOS["feed"])
    story = formato == "story"
    if modelo in ("destaque", "bilhete"):
        fundo = preparar_foto(foto, (W, H)) if foto is not None else fundo_marca((W, H), quente=modelo == "bilhete")
    elif modelo == "moldura":
        fundo = fundo_marca((W, H))
    else:
        fundo = Image.new("RGB", (W, H), BRANCO)
    t = Tela(fundo)
    if modelo == "destaque":
        _destaque(t, dados, story)
    elif modelo == "bilhete":
        _bilhete(t, dados, story)
    elif modelo == "moldura":
        _moldura(t, dados, story, foto)
    else:
        _faixa(t, dados, story, foto)
    saida = io.BytesIO()
    t.img.save(saida, "JPEG", quality=qualidade, optimize=True, progressive=True)
    return saida.getvalue()
