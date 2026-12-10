"""As imagens organizadas da proposta: o cartão de cada voo (origem → destino, horários, duração, conexões e
companhia) e o cartão de cada hotel (fotos, nome, estrelas, período e destaques).

Vão na página do cliente, no PDF e no Word, e a equipe pode baixar para mandar no WhatsApp. Desenhadas no servidor
com o Pillow, nas fontes livres (OFL) de app/fontes_imagem. O desenho é feito numa grade de 1080 de largura e sai em
1,5x (1620 px) para ficar nítido no celular e na impressão.
"""
from __future__ import annotations

import io
import math
from collections import OrderedDict

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

from ..instagram.artes import fonte
from ..instagram.carrossel import aviao
from . import dados as d

E = 1.5  # escala do desenho
LARGURA = 1080
NOITE, AZUL, LARANJA = (11, 31, 75), (27, 70, 143), (242, 107, 29)
TINTA, CINZA, LINHA, FUNDO = (26, 37, 66), (96, 108, 134), (227, 232, 240), (244, 246, 250)
VERDE, OURO, AZUL_CLARO = (22, 138, 74), (224, 161, 0), (234, 240, 250)
BRANCO = (255, 255, 255)
_cache: OrderedDict[str, bytes] = OrderedDict()


def _f(nome: str, tamanho: float) -> ImageFont.FreeTypeFont:
    return fonte(nome, round(tamanho * E))


def _x(v: float) -> int:
    return round(v * E)


def _cortar(texto: str, f: ImageFont.FreeTypeFont, largura: float) -> str:
    if f.getlength(texto) <= largura:
        return texto
    while texto and f.getlength(texto + "…") > largura:
        texto = texto[:-1]
    return texto.rstrip() + "…"


def _caixa(img: Image.Image, caixa, raio: float, cor, borda=None, largura_borda: float = 0) -> None:
    """Retângulo arredondado com borda lisa (desenhado em 3x e reduzido)."""
    x0, y0, x1, y1 = (round(v) for v in caixa)
    w, h, f = x1 - x0, y1 - y0, 3
    m = Image.new("L", (w * f, h * f), 0)
    ImageDraw.Draw(m).rounded_rectangle((0, 0, w * f - 1, h * f - 1), raio * f, fill=255)
    m = m.resize((w, h), Image.LANCZOS)
    if borda:
        img.paste(borda, (x0, y0, x1, y1), m)
        b = round(largura_borda)
        m2 = Image.new("L", ((w - 2 * b) * f, (h - 2 * b) * f), 0)
        ImageDraw.Draw(m2).rounded_rectangle((0, 0, (w - 2 * b) * f - 1, (h - 2 * b) * f - 1), (raio - b) * f, fill=255)
        img.paste(cor, (x0 + b, y0 + b, x1 - b, y1 - b), m2.resize((w - 2 * b, h - 2 * b), Image.LANCZOS))
    else:
        img.paste(cor, (x0, y0, x1, y1), m)


def _espacado(d_: ImageDraw.ImageDraw, xy, texto: str, f, cor, espaco: float, alinhar: str = "l") -> float:
    largura = sum(f.getlength(c) for c in texto) + espaco * max(0, len(texto) - 1)
    x, y = xy
    x -= {"r": largura, "m": largura / 2}.get(alinhar, 0)
    for c in texto:
        d_.text((x, y), c, font=f, fill=cor, anchor="ls")
        x += f.getlength(c) + espaco
    return largura


def _png(img: Image.Image) -> bytes:
    saida = io.BytesIO()
    img.save(saida, "PNG", optimize=True)
    return saida.getvalue()


def _guardar(chave: str, dados: bytes) -> bytes:
    _cache[chave] = dados
    while len(_cache) > 80:
        _cache.popitem(last=False)
    return dados


# ---------------------------------------------------------------- voo


def cartao_voo(t: dict) -> bytes:
    """PNG do cartão do trecho."""
    chave = "voo:" + d.versao_trecho(t)
    if chave in _cache:
        return _cache[chave]
    k = d.dados_cartao(t)
    conexoes, voo = k["conexoes"], k["voo"]
    tem_rodape = bool(conexoes or voo)
    altura = 410 if tem_rodape else 330
    img = Image.new("RGB", (_x(LARGURA), _x(altura)), BRANCO)
    _caixa(img, (_x(2), _x(2), _x(LARGURA - 2), _x(altura - 2)), _x(26), BRANCO, LINHA, _x(2))
    dr = ImageDraw.Draw(img)
    m = 44

    # topo: IDA · data por extenso · companhia
    tipo = t["tipo"].upper()
    f_tipo = _f("montserrat-700", 19)
    largura_tipo = sum(f_tipo.getlength(c) for c in tipo) + _x(2.2) * (len(tipo) - 1)
    _caixa(img, (_x(m), _x(36), _x(m) + largura_tipo + _x(32), _x(74)), _x(19), LARANJA)
    _espacado(dr, (_x(m + 16), _x(62)), tipo, f_tipo, BRANCO, _x(2.2))
    x_data = _x(m) + largura_tipo + _x(50)
    f_data = _f("montserrat-600", 23)
    data = k["data"]
    if t["companhia"]:
        f_cia = _f("montserrat-500", 21)
        largura_livre = _x(LARGURA - m) - x_data - (f_data.getlength(data) + _x(30) if data else 0)
        cia = _cortar(t["companhia"], f_cia, max(_x(120), largura_livre))
        dr.text((_x(LARGURA - m), _x(62)), cia, font=f_cia, fill=CINZA, anchor="rs")
        largura_data = _x(LARGURA - m) - x_data - f_cia.getlength(cia) - _x(30)
    else:
        largura_data = _x(LARGURA - m) - x_data
    if data:
        dr.text((x_data, _x(62)), _cortar(data, f_data, largura_data), font=f_data, fill=NOITE, anchor="ls")

    # meio: horário, código e cidade de cada lado, a rota no centro
    f_hora, f_cod, f_cid = _f("montserrat-700", 68), _f("montserrat-700", 34), _f("montserrat-500", 23)
    base_hora, base_cod, base_cid = _x(186), _x(236), _x(274)
    origem_cod = t["origem_codigo"] or ""
    destino_cod = t["destino_codigo"] or ""
    saida, chegada = k["saida"], k["chegada"]
    dr.text((_x(m), base_hora), saida, font=f_hora, fill=NOITE, anchor="ls")
    largura_esq = max(f_hora.getlength(saida), f_cod.getlength(origem_cod))
    mais = k["mais"]
    f_mais = _f("montserrat-700", 26)
    texto_mais = f"+{mais}" if mais > 0 else ""
    largura_mais = f_mais.getlength(texto_mais) + _x(6) if texto_mais else 0
    x_dir = _x(LARGURA - m) - largura_mais
    dr.text((x_dir, base_hora), chegada, font=f_hora, fill=NOITE, anchor="rs")
    if texto_mais:
        dr.text((x_dir + _x(6), base_hora - _x(34)), texto_mais, font=f_mais, fill=LARANJA, anchor="ls")
    largura_dir = max(f_hora.getlength(chegada) + largura_mais, f_cod.getlength(destino_cod))
    if origem_cod:
        _espacado(dr, (_x(m), base_cod), origem_cod, f_cod, AZUL, _x(3))
    if destino_cod:
        _espacado(dr, (_x(LARGURA - m), base_cod), destino_cod, f_cod, AZUL, _x(3), "r")
    metade = _x(LARGURA / 2) - _x(m)
    if t["origem"]:
        dr.text((_x(m), base_cid if origem_cod else base_cod), _cortar(t["origem"], f_cid, metade - _x(40)),
                font=f_cid, fill=CINZA, anchor="ls")
    if t["destino"]:
        dr.text((_x(LARGURA - m), base_cid if destino_cod else base_cod), _cortar(t["destino"], f_cid, metade - _x(40)),
                font=f_cid, fill=CINZA, anchor="rs")

    # a rota: pontos nas pontas, tracejado e o avião no meio; duração em cima e conexões embaixo
    x0 = _x(m) + largura_esq + _x(34)
    x1 = _x(LARGURA - m) - largura_dir - _x(34)
    y = _x(162)
    if x1 - x0 > _x(120):
        r = _x(6)
        for cx in (x0, x1):
            dr.ellipse((cx - r, y - r, cx + r, y + r), fill=AZUL)
        meio = (x0 + x1) / 2
        passo, traco = _x(14), _x(8)
        x = x0 + r + _x(6)
        while x < x1 - r - _x(6):
            if abs(x - meio) > _x(34):
                dr.line((x, y, min(x + traco, x1 - r - _x(6)), y), fill=(176, 188, 210), width=_x(3))
            x += passo
        aviao(img, (meio, y), _x(46), 0, LARANJA)
        if t["duracao"]:
            dr.text((meio, y - _x(30)), t["duracao"], font=_f("montserrat-700", 24), fill=NOITE, anchor="ms")
        rotulo = k["paradas"]
        if rotulo:
            dr.text((meio, y + _x(48)), rotulo, font=_f("montserrat-600", 21), fill=VERDE if k["direto"] else CINZA,
                    anchor="ms")

    # rodapé: conexões e o voo
    if tem_rodape:
        _caixa(img, (_x(22), _x(310), _x(LARGURA - 22), _x(388)), _x(18), FUNDO)
        f_rod = _f("montserrat-500", 21)
        largura_voo = f_rod.getlength(voo) if voo else 0
        if voo:
            dr.text((_x(LARGURA - m), _x(357)), voo, font=f_rod, fill=TINTA, anchor="rs")
        if conexoes:
            livre = _x(LARGURA - 2 * m) - largura_voo - (_x(40) if voo else 0)
            dr.text((_x(m), _x(357)), _cortar(conexoes, f_rod, livre), font=f_rod, fill=TINTA, anchor="ls")
    return _guardar(chave, _png(img))


# ---------------------------------------------------------------- hotel


def _estrela(dr: ImageDraw.ImageDraw, cx: float, cy: float, r: float, cor) -> None:
    pontos = []
    for i in range(10):
        ang = -math.pi / 2 + i * math.pi / 5
        raio = r if i % 2 == 0 else r * .45
        pontos.append((cx + raio * math.cos(ang), cy + raio * math.sin(ang)))
    dr.polygon(pontos, fill=cor)


def _encaixar(foto: Image.Image, tamanho: tuple[int, int]) -> Image.Image:
    """A foto inteira dentro do espaço, sem cortar nada. A sobra (foto mais alta ou mais larga que o espaço) é preenchida
    com a própria foto ampliada, desfocada e um pouco escurecida, em vez de faixas brancas."""
    w, h = tamanho
    fundo = ImageOps.fit(foto, (max(1, w // 8), max(1, h // 8)), Image.BILINEAR)
    fundo = ImageEnhance.Brightness(fundo.filter(ImageFilter.GaussianBlur(3))).enhance(.72).resize((w, h), Image.BILINEAR)
    frente = ImageOps.contain(foto, (w, h), Image.LANCZOS)
    fundo.paste(frente, ((w - frente.width) // 2, (h - frente.height) // 2))
    return fundo


def _mosaico(fotos: list[Image.Image], w: int, h: int) -> Image.Image:
    tela = Image.new("RGB", (w, h), LINHA)
    vao = _x(6)
    fotos = [ImageOps.exif_transpose(f).convert("RGB") for f in fotos[:3]]
    if len(fotos) == 1:
        tela.paste(_encaixar(fotos[0], (w, h)), (0, 0))
    elif len(fotos) == 2:
        meia = (w - vao) // 2
        for i, f in enumerate(fotos):
            tela.paste(_encaixar(f, (meia, h)), (i * (meia + vao), 0))
    elif fotos:
        grande = int(w * .64)
        tela.paste(_encaixar(fotos[0], (grande, h)), (0, 0))
        meia = (h - vao) // 2
        for i, f in enumerate(fotos[1:3]):
            tela.paste(_encaixar(f, (w - grande - vao, meia)), (grande + vao, i * (meia + vao)))
    return tela


def _quebrar(texto: str, f, largura: float, max_linhas: int) -> list[str]:
    linhas, atual = [], ""
    for palavra in texto.split():
        tentativa = f"{atual} {palavra}".strip()
        if atual and f.getlength(tentativa) > largura:
            linhas.append(atual)
            atual = palavra
        else:
            atual = tentativa
    if atual:
        linhas.append(atual)
    if len(linhas) > max_linhas:
        linhas = linhas[:max_linhas]
        linhas[-1] = _cortar(linhas[-1] + "…", f, largura)
    return linhas


def cartao_hotel(h: dict, fotos: list[bytes]) -> bytes:
    """JPEG do cartão do hotel: as fotos em cima e, embaixo, nome, estrelas, cidade, nota, período e destaques."""
    import hashlib

    chave = "hotel:" + d.versao_trecho(h) + hashlib.sha1(b"".join(fotos[:3])).hexdigest()[:8]
    if chave in _cache:
        return _cache[chave]
    m = 44
    largura_texto = _x(LARGURA - 2 * m)
    f_nome = fonte("fraunces-600", round(46 * E))
    nome = _quebrar(h["nome"] or "Hotel", f_nome, largura_texto, 2)
    itens = d.itens_hotel(h)[:4]
    f_item = _f("montserrat-500", 24)
    linhas_itens = [_quebrar(i, f_item, largura_texto - _x(30), 2) for i in itens]
    altura_fotos = 560 if fotos else 0
    altura = altura_fotos + 44 + 58 * len(nome) + 52 + (70 if d.periodo_hotel(h) else 0) + 10 \
        + sum(36 * len(l) + 10 for l in linhas_itens) + 34
    img = Image.new("RGB", (_x(LARGURA), _x(altura)), BRANCO)
    if fotos:
        imagens = []
        for f in fotos[:3]:
            try:
                imagens.append(Image.open(io.BytesIO(f)))
            except OSError:
                continue
        if imagens:
            img.paste(_mosaico(imagens, _x(LARGURA), _x(altura_fotos)), (0, 0))
    else:
        img.paste(AZUL_CLARO, (0, 0, _x(LARGURA), _x(14)))
    # cantos arredondados e a borda
    mascara = Image.new("L", (img.width * 2, img.height * 2), 0)
    ImageDraw.Draw(mascara).rounded_rectangle((0, 0, img.width * 2 - 1, img.height * 2 - 1), _x(26) * 2, fill=255)
    fundo = Image.new("RGB", img.size, BRANCO)
    fundo.paste(img, (0, 0), mascara.resize(img.size, Image.LANCZOS))
    img = fundo
    dr = ImageDraw.Draw(img)
    dr.rounded_rectangle((_x(1), _x(1), img.width - _x(1), img.height - _x(1)), _x(26), outline=LINHA, width=_x(2))

    y = _x(altura_fotos + 44)
    for linha in nome:
        y += _x(46)
        dr.text((_x(m), y), linha, font=f_nome, fill=NOITE, anchor="ls")
        y += _x(12)
    # estrelas · cidade · nota
    y += _x(36)
    x = _x(m)
    if h["estrelas"]:
        for _ in range(h["estrelas"]):
            _estrela(dr, x + _x(13), y - _x(10), _x(13), OURO)
            x += _x(30)
        x += _x(12)
    f_info = _f("montserrat-500", 23)
    if h["cidade"]:
        dr.text((x, y), h["cidade"], font=f_info, fill=CINZA, anchor="ls")
        x += f_info.getlength(h["cidade"]) + _x(18)
    if h["nota"]:
        texto = f"{h['nota']:.1f}".replace(".", ",") + f"/{5 if h['nota'] <= 5 else 10}"
        f_nota = _f("montserrat-700", 20)
        w = f_nota.getlength(texto) + _x(20)
        _caixa(img, (x, y - _x(28), x + w, y + _x(6)), _x(8), AZUL)
        dr.text((x + _x(10), y - _x(4)), texto, font=f_nota, fill=BRANCO, anchor="ls")
    # período
    periodo = d.periodo_hotel(h)
    if periodo:
        y += _x(24)
        f_per = _f("montserrat-700", 23)
        w = f_per.getlength(periodo) + _x(32)
        _caixa(img, (_x(m), y, _x(m) + w, y + _x(48)), _x(12), AZUL_CLARO)
        dr.text((_x(m + 16), y + _x(32)), periodo, font=f_per, fill=AZUL, anchor="ls")
        y += _x(46)
    # destaques
    y += _x(16)
    for linhas in linhas_itens:
        for n, linha in enumerate(linhas):
            y += _x(36)
            if n == 0:
                dr.ellipse((_x(m + 2), y - _x(15), _x(m + 12), y - _x(5)), fill=LARANJA)
            dr.text((_x(m + 30), y), linha, font=f_item, fill=TINTA, anchor="ls")
        y += _x(10)
    saida = io.BytesIO()
    img.save(saida, "JPEG", quality=90, optimize=True, progressive=True)
    return _guardar(chave, saida.getvalue())
