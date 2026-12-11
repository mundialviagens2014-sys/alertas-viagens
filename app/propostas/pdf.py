"""PDF da proposta (A4), com a marca da agência: faixa azul com o logo, título, resumo da viagem, voos, hotéis (com as
fotos), valores e observações. Fontes livres (OFL) de app/fontes_imagem: Fraunces nos títulos e Montserrat no texto."""
from __future__ import annotations

import io
from pathlib import Path

from PIL import Image as PILImage
from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import cm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Image, KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from xml.sax.saxutils import escape

from ..models import ImagemProposta
from . import cartoes
from . import dados as d

PASTA = Path(__file__).resolve().parent.parent
FONTES = PASTA / "fontes_imagem"
LOGO = PASTA / "static" / "logo-claro.png"
NOITE, AZUL, LARANJA = colors.HexColor("#0b1f4b"), colors.HexColor("#1b468f"), colors.HexColor("#f26b1d")
TINTA, TINTA_2, LINHA = colors.HexColor("#1a2542"), colors.HexColor("#5a6782"), colors.HexColor("#e3e8f0")
AZUL_CLARO, FUNDO = colors.HexColor("#eaf0fa"), colors.HexColor("#f6f8fb")
L, A = A4
MARGEM = 1.8 * cm
LARGURA = L - 2 * MARGEM
_fontes_ok = False


def _fontes() -> None:
    global _fontes_ok
    if _fontes_ok:
        return
    for nome in ("montserrat-400", "montserrat-500", "montserrat-600", "montserrat-700", "fraunces-600"):
        pdfmetrics.registerFont(TTFont(nome, str(FONTES / f"{nome}.ttf")))
    pdfmetrics.registerFontFamily("montserrat-400", normal="montserrat-400", bold="montserrat-700",
                                  italic="montserrat-400", boldItalic="montserrat-700")
    _fontes_ok = True


def _estilos() -> dict:
    base = dict(fontName="montserrat-400", fontSize=9.6, leading=14.2, textColor=TINTA)
    return {
        "titulo": ParagraphStyle("titulo", fontName="fraunces-600", fontSize=24, leading=28, textColor=NOITE, spaceAfter=4),
        "para": ParagraphStyle("para", fontName="montserrat-500", fontSize=9.5, leading=13, textColor=TINTA_2),
        "secao": ParagraphStyle("secao", fontName="fraunces-600", fontSize=16.5, leading=20, textColor=NOITE, spaceBefore=16,
                                spaceAfter=2),
        "sub": ParagraphStyle("sub", fontName="montserrat-700", fontSize=10.2, leading=14, textColor=NOITE, spaceBefore=8,
                              spaceAfter=1),
        "grupo": ParagraphStyle("grupo", fontName="montserrat-700", fontSize=10.5, leading=14, textColor=AZUL, spaceBefore=10),
        "hotel": ParagraphStyle("hotel", fontName="fraunces-600", fontSize=13.5, leading=17, textColor=NOITE, spaceBefore=6),
        "info": ParagraphStyle("info", fontName="montserrat-500", fontSize=8.8, leading=12, textColor=TINTA_2),
        "texto": ParagraphStyle("texto", spaceBefore=4, **base),
        "cinza": ParagraphStyle("cinza", spaceBefore=4, **{**base, "textColor": TINTA_2}),
        "item": ParagraphStyle("item", **base),
        "celula": ParagraphStyle("celula", fontName="montserrat-400", fontSize=9, leading=12, textColor=TINTA),
        "celula_dir": ParagraphStyle("celula_dir", fontName="montserrat-500", fontSize=9, leading=12, textColor=TINTA,
                                     alignment=TA_RIGHT),
        "cabeca": ParagraphStyle("cabeca", fontName="montserrat-700", fontSize=7.6, leading=10, textColor=TINTA_2),
        "cabeca_dir": ParagraphStyle("cabeca_dir", fontName="montserrat-700", fontSize=7.6, leading=10, textColor=TINTA_2,
                                     alignment=TA_RIGHT),
        "resumo_rot": ParagraphStyle("resumo_rot", fontName="montserrat-600", fontSize=7.4, leading=10, textColor=TINTA_2),
        "resumo_val": ParagraphStyle("resumo_val", fontName="montserrat-700", fontSize=11, leading=14, textColor=NOITE),
        "total_rot": ParagraphStyle("total_rot", fontName="montserrat-600", fontSize=10.5, leading=14, textColor=colors.white),
        "total_val": ParagraphStyle("total_val", fontName="montserrat-700", fontSize=15, leading=18, textColor=colors.white,
                                    alignment=TA_RIGHT),
        "total_mais": ParagraphStyle("total_mais", fontName="montserrat-600", fontSize=9.6, leading=13,
                                     textColor=colors.HexColor("#dbe4f5")),
        "total_mais_val": ParagraphStyle("total_mais_val", fontName="montserrat-700", fontSize=12, leading=15,
                                         textColor=colors.white, alignment=TA_RIGHT),
    }


def _p(texto: str, estilo) -> Paragraph:
    return Paragraph(escape(texto or "").replace("→", "–"), estilo)


def _pars(paragrafos: list, estilo) -> list:
    """Parágrafos com **negrito**."""
    saida = []
    for par in paragrafos:
        html = "".join(f"<b>{escape(t)}</b>" if forte else escape(t) for t, forte in par)
        saida.append(Paragraph(html, estilo))
    return saida


def _imagem(dados: bytes, largura_max: float, altura_max: float) -> Image:
    img = PILImage.open(io.BytesIO(dados))
    w, h = img.size
    escala = min(largura_max / w, altura_max / h)
    return Image(io.BytesIO(dados), width=w * escala, height=h * escala, hAlign="LEFT")


def _proporcao(t: dict) -> float:
    """Altura / largura do cartão do voo (com ou sem a faixa de baixo)."""
    return (410 if d.detalhe_conexoes(t) or t["voo"] or t["aeronave"] else 330) / 1080


def _resumo(c: dict, e: dict) -> Table | None:
    celulas = [(q["rotulo"].upper(), q["valor"]) for q in d.resumo(c) if q["valor"]]
    if not celulas:
        return None
    t = Table([[[_p(r, e["resumo_rot"]), _p(v, e["resumo_val"])] for r, v in celulas]],
              colWidths=[LARGURA / len(celulas)] * len(celulas))
    t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), FUNDO), ("BOX", (0, 0), (-1, -1), .6, LINHA),
                           ("LINEAFTER", (0, 0), (-2, -1), .6, LINHA), ("TOPPADDING", (0, 0), (-1, -1), 7),
                           ("BOTTOMPADDING", (0, 0), (-1, -1), 8), ("LEFTPADDING", (0, 0), (-1, -1), 10)]))
    return t


def _tabela_texto(b: dict, e: dict) -> Table:
    """A tabela escrita no texto (colunas separadas por |): primeira coluna mais larga, linhas alternadas."""
    n = b["colunas"]
    tabela = Table([[_p(escape(celula), e["celula"]) for celula in linha] for linha in b["linhas"]],
                   colWidths=[LARGURA * .46] + [LARGURA * .54 / (n - 1)] * (n - 1))
    tabela.setStyle(TableStyle(
        [("LINEBELOW", (0, 0), (-1, -1), .5, LINHA), ("VALIGN", (0, 0), (-1, -1), "TOP"),
         ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
         ("LEFTPADDING", (0, 0), (-1, -1), 4), ("RIGHTPADDING", (0, 0), (-1, -1), 4)]
        + [("BACKGROUND", (0, i), (-1, i), FUNDO) for i in range(1, len(b["linhas"]), 2)]))
    return tabela


def _secao(titulo: str, e: dict) -> list:
    linha = Table([[""]], colWidths=[1.4 * cm], rowHeights=[2.2])
    linha.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), LARANJA), ("LEFTPADDING", (0, 0), (-1, -1), 0)]))
    linha.hAlign = "LEFT"
    return [_p(titulo, e["secao"]), linha, Spacer(1, 4)]


def _tabela_valores(t: dict, e: dict) -> list:
    mostra_total = t["mostra_total"]
    cabeca = [_p("ITEM", e["cabeca"]), _p("POR PESSOA", e["cabeca_dir"])] + \
        ([_p(t["coluna_total"].upper(), e["cabeca_dir"])] if mostra_total else [])
    def vazio(l):   # a linha de título "Serviços adicionais" não tem valores
        return "" if l.get("titulo") else "—"

    linhas = [cabeca] + [[_p(f"<b>{l['descricao']}</b>" if l.get("titulo") else l["descricao"], e["celula"]),
                          _p(l["por_pessoa"] or vazio(l), e["celula_dir"])]
                         + ([_p(l["total"] or vazio(l), e["celula_dir"])] if mostra_total else []) for l in t["linhas"]]
    larguras = [LARGURA * .52, LARGURA * .2, LARGURA * .28] if mostra_total else [LARGURA * .7, LARGURA * .3]
    tabela = Table(linhas, colWidths=larguras, repeatRows=1)
    estilo = [("LINEBELOW", (0, 0), (-1, 0), 1.2, LINHA), ("LINEBELOW", (0, 1), (-1, -1), .5, LINHA),
              ("VALIGN", (0, 0), (-1, -1), "TOP"), ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
              ("LEFTPADDING", (0, 0), (-1, -1), 4), ("RIGHTPADDING", (0, 0), (-1, -1), 4)]
    estilo += [("BACKGROUND", (0, i), (-1, i), FUNDO) for i in range(2, len(linhas), 2)]
    tabela.setStyle(TableStyle(estilo))
    saida = [tabela]
    if t["por_pessoa"]:
        # a faixa escura: o valor por pessoa e, quando existe, o total numa linha própria (o mesmo do editor)
        faixa = [[_p(t["rotulo_total"], e["total_rot"]), _p(t["por_pessoa"], e["total_val"])]]
        estilo = [("BACKGROUND", (0, 0), (-1, -1), NOITE), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                  ("TOPPADDING", (0, 0), (-1, -1), 9), ("BOTTOMPADDING", (0, 0), (-1, -1), 10),
                  ("LEFTPADDING", (0, 0), (-1, -1), 12), ("RIGHTPADDING", (0, 0), (-1, -1), 12)]
        if t["total"] and mostra_total:
            faixa.append([_p(t["coluna_total"], e["total_mais"]), _p(t["total"], e["total_mais_val"])])
            estilo += [("LINEABOVE", (0, 1), (-1, 1), .6, colors.HexColor("#3a4d7a")),
                       ("TOPPADDING", (0, 1), (-1, 1), 7), ("BOTTOMPADDING", (0, 1), (-1, 1), 8)]
        total = Table(faixa, colWidths=[LARGURA * .62, LARGURA * .38])
        total.setStyle(TableStyle(estilo))
        saida += [Spacer(1, 8), total]
    return saida


def gerar(c: dict, imagens: dict[int, ImagemProposta], agencia: str = "", whatsapp: str = "") -> bytes:
    _fontes()
    e = _estilos()
    v = d.vista(c)
    corpo: list = []

    titulo = v["titulo"].removeprefix("Proposta de viagem: ") or v["titulo"]
    corpo.append(_p("PROPOSTA DE VIAGEM", ParagraphStyle("selo", fontName="montserrat-700", fontSize=8, leading=10,
                                                         textColor=LARANJA)))
    corpo.append(Spacer(1, 4))
    corpo.append(_p(titulo, e["titulo"]))
    if v["cliente"]:
        corpo.append(_p(f"Preparada para {v['cliente']}", e["para"]))
    resumo = _resumo(c, e)
    if resumo is not None:
        corpo += [Spacer(1, 10), resumo]
    corpo += [Spacer(1, 6)] + _pars(v["apresentacao"], e["texto"])

    # título de seção e de grupo vão junto com o primeiro bloco depois deles (não ficam sozinhos no pé da página)
    pendente: list = []

    def bloco(flowables: list) -> None:
        corpo.append(KeepTogether(pendente + flowables))
        pendente.clear()

    if v["voos"]["grupos"] or v["voos"]["texto"]:
        pendente.extend(_secao("Voos", e) + _pars(v["voos"]["texto"], e["cinza"]))
        for g in v["voos"]["grupos"]:
            if g["titulo"]:
                pendente.append(_p(g["titulo"], e["grupo"]))
            pendente.extend(_pars(g["texto"], e["texto"]))
            for i in g["prints"]:
                if i in imagens:
                    bloco([Spacer(1, 6), _imagem(imagens[i].dados, LARGURA * .78, 9 * cm)])
            for t in g["trechos"]:
                cartao = Image(io.BytesIO(cartoes.cartao_voo(t["dados"])), width=LARGURA * .86,
                               height=LARGURA * .86 * _proporcao(t["dados"]), hAlign="LEFT")
                partes = [Spacer(1, 8), cartao]
                if t["dados"]["observacao"]:
                    partes.append(_p(t["dados"]["observacao"], e["cinza"]))
                bloco(partes)

    if v["hoteis"]["itens"] or v["hoteis"]["texto"]:
        pendente.extend(_secao("Hospedagem", e) + _pars(v["hoteis"]["texto"], e["cinza"]))
        for h in v["hoteis"]["itens"]:
            fotos = [imagens[i].dados for i in h["fotos"] if i in imagens]
            dados_cartao = cartoes.cartao_hotel(h["dados"], fotos)
            largura_cartao = LARGURA * .72
            w, alt = PILImage.open(io.BytesIO(dados_cartao)).size
            partes = [Spacer(1, 10), Image(io.BytesIO(dados_cartao), width=largura_cartao,
                                           height=largura_cartao * alt / w, hAlign="LEFT")]
            partes += _pars(h["descricao"], e["cinza"])
            bloco(partes)

    for x in v.get("extras", []):   # seguro e outros serviços: cada um na sua seção
        pendente.extend(_secao(x["titulo"], e))
        for b in x["blocos"]:
            if b["tipo"] == "tabela":
                corpo.extend(pendente); pendente.clear()   # pode passar de uma página
                corpo.extend([Spacer(1, 4), _tabela_texto(b, e), Spacer(1, 6)])
            else:
                bloco(_pars([b["texto"]], e["cinza"]))
        for i in x["imagens"]:
            if i in imagens:
                bloco([Spacer(1, 6), _imagem(imagens[i].dados, LARGURA * .92, 20 * cm)])
        corpo.extend(pendente); pendente.clear()

    if v["valores"]:
        pendente.extend(_secao("Valores", e))
        for t in v["valores"]:
            parte = [_p(t["titulo"], e["grupo"])] if t["titulo"] else []
            parte += _pars(t["texto"], e["cinza"]) + [Spacer(1, 6)] + (_tabela_valores(t, e) if t["linhas"] else []) + [Spacer(1, 6)]
            bloco(parte)
            for anexo in t.get("anexos", []):  # imagens de uma linha (ex.: a cobertura do seguro), com o nome dela
                figuras = [_imagem(imagens[i].dados, LARGURA * .78, 11 * cm) for i in anexo["imagens"] if i in imagens]
                if figuras:
                    bloco([Spacer(1, 4), _p(anexo["descricao"], e["grupo"]), Spacer(1, 4), figuras[0]])
                    for figura in figuras[1:]:
                        bloco([Spacer(1, 6), figura])

    prints_obs = [imagens[i].dados for i in v.get("observacoes_prints", []) if i in imagens]
    if v["observacoes"] or prints_obs:
        pendente.extend(_secao("Observações", e))
        for b in v.get("observacoes_blocos", []):
            if b["tipo"] == "tabela":
                n = b["colunas"]
                larguras = [LARGURA * .46] + [LARGURA * .54 / (n - 1)] * (n - 1)
                tabela = Table([[_p(escape(celula), e["celula"]) for celula in linha] for linha in b["linhas"]],
                               colWidths=larguras)
                tabela.setStyle(TableStyle(
                    [("LINEBELOW", (0, 0), (-1, -1), .5, LINHA), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                     ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                     ("LEFTPADDING", (0, 0), (-1, -1), 4), ("RIGHTPADDING", (0, 0), (-1, -1), 4)]
                    + [("BACKGROUND", (0, i), (-1, i), FUNDO) for i in range(1, len(b["linhas"]), 2)]))
                corpo.extend(pendente); pendente.clear()   # a tabela pode passar de uma página: não vai num bloco inteiro
                corpo.extend([Spacer(1, 4), tabela, Spacer(1, 6)])
            else:
                bloco(_pars([b["texto"]], e["cinza"]))
        if not v.get("observacoes_blocos"):
            bloco([Spacer(1, 2)])
        for dados_print in prints_obs:
            bloco([Spacer(1, 6), _imagem(dados_print, LARGURA * .78, 11 * cm)])
    corpo.extend(pendente)

    saida = io.BytesIO()
    doc = SimpleDocTemplate(saida, pagesize=A4, leftMargin=MARGEM, rightMargin=MARGEM, topMargin=3.1 * cm,
                            bottomMargin=1.8 * cm, title=v["titulo"], author=agencia, subject="Proposta de viagem")
    rodape = " · ".join(x for x in (agencia, f"WhatsApp {_telefone(whatsapp)}" if whatsapp else "") if x)

    def pagina(canvas, documento):
        canvas.saveState()
        canvas.setFillColor(NOITE)
        canvas.rect(0, A - 2.2 * cm, L, 2.2 * cm, fill=1, stroke=0)
        if LOGO.exists():
            canvas.drawImage(str(LOGO), MARGEM, A - 1.75 * cm, width=3.9 * cm, height=1.29 * cm, mask="auto")
        canvas.setFillColor(colors.HexColor("#c9d4ea"))
        canvas.setFont("montserrat-500", 8.5)
        canvas.drawRightString(L - MARGEM, A - 1.25 * cm, "Proposta de viagem")
        canvas.setFillColor(TINTA_2)
        canvas.setFont("montserrat-400", 7.8)
        canvas.drawString(MARGEM, 1.05 * cm, rodape)
        canvas.drawRightString(L - MARGEM, 1.05 * cm, f"Página {documento.page}")
        canvas.setStrokeColor(LINHA)
        canvas.line(MARGEM, 1.45 * cm, L - MARGEM, 1.45 * cm)
        canvas.restoreState()

    doc.build(corpo, onFirstPage=pagina, onLaterPages=pagina)
    return saida.getvalue()


def _telefone(numero: str) -> str:
    digitos = "".join(ch for ch in numero or "" if ch.isdigit())
    if digitos.startswith("55") and len(digitos) in (12, 13):
        digitos = digitos[2:]
    if len(digitos) == 11:
        return f"({digitos[:2]}) {digitos[2:7]}-{digitos[7:]}"
    if len(digitos) == 10:
        return f"({digitos[:2]}) {digitos[2:6]}-{digitos[6:]}"
    return numero
