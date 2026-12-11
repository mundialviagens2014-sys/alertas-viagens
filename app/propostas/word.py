"""Word (.docx) da proposta, no mesmo formato das propostas que a agência já fazia: título, Voos, Hospedagem (com as
fotos) e Valores em tabela. Dá para abrir e ajustar no Word antes de mandar."""
from __future__ import annotations

import io
from pathlib import Path

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

from ..models import ImagemProposta
from . import cartoes
from . import dados as d

LOGO = Path(__file__).resolve().parent.parent / "static" / "logo.png"
NOITE, AZUL, LARANJA, CINZA = RGBColor(0x0B, 0x1F, 0x4B), RGBColor(0x1B, 0x46, 0x8F), RGBColor(0xF2, 0x6B, 0x1D), \
    RGBColor(0x5A, 0x67, 0x82)


def _sombrear(celula, cor: str) -> None:
    propriedades = celula._tc.get_or_add_tcPr()
    sombra = OxmlElement("w:shd")
    sombra.set(qn("w:val"), "clear")
    sombra.set(qn("w:color"), "auto")
    sombra.set(qn("w:fill"), cor)
    propriedades.append(sombra)


def _paragrafos(doc, pars: list, cor: RGBColor | None = None) -> None:
    for par in pars:
        p = doc.add_paragraph()
        for texto, forte in par:
            r = p.add_run(texto)
            r.bold = forte or None
            if cor is not None:
                r.font.color.rgb = cor


def _itens(doc, itens: list[str]) -> None:
    for item in itens:
        doc.add_paragraph(item, style="List Bullet")


def _titulo(doc, texto: str, nivel: int):
    h = doc.add_heading(texto, level=nivel)
    for r in h.runs:
        r.font.color.rgb = NOITE if nivel < 3 else AZUL
    return h


def _imagem(doc, dados: bytes, largura_cm: float) -> None:
    doc.add_picture(io.BytesIO(dados), width=Cm(largura_cm))


def gerar(c: dict, imagens: dict[int, ImagemProposta], agencia: str = "", whatsapp: str = "") -> bytes:
    v = d.vista(c)
    doc = Document()
    secao = doc.sections[0]
    secao.page_width, secao.page_height = Cm(21), Cm(29.7)
    for lado in ("left_margin", "right_margin"):
        setattr(secao, lado, Cm(2.2))
    secao.top_margin, secao.bottom_margin = Cm(2), Cm(2)
    normal = doc.styles["Normal"]
    normal.font.name, normal.font.size = "Aptos", Pt(11)
    for nome in ("Heading 1", "Heading 2", "Heading 3", "Title"):
        doc.styles[nome].font.name = "Aptos Display"
    largura = 21 - 4.4

    if LOGO.exists():
        doc.add_picture(str(LOGO), width=Cm(4.2))
    _titulo(doc, v["titulo"], 1)
    if v["cliente"]:
        p = doc.add_paragraph()
        r = p.add_run(f"Preparada para {v['cliente']}")
        r.font.color.rgb = CINZA
    _paragrafos(doc, v["apresentacao"])

    if v["voos"]["grupos"] or v["voos"]["texto"]:
        _titulo(doc, "Voos", 2)
        _paragrafos(doc, v["voos"]["texto"])
        for g in v["voos"]["grupos"]:
            if g["titulo"]:
                p = doc.add_paragraph()
                r = p.add_run(g["titulo"])
                r.bold, r.font.color.rgb = True, AZUL
            _paragrafos(doc, g["texto"])
            for i in g["prints"]:
                if i in imagens:
                    _imagem(doc, imagens[i].dados, min(12.5, largura))
            for t in g["trechos"]:
                _titulo(doc, t["titulo"], 3)
                _imagem(doc, cartoes.cartao_voo(t["dados"]), min(14.5, largura))
                if t["dados"]["observacao"]:
                    doc.add_paragraph(t["dados"]["observacao"])

    if v["hoteis"]["itens"] or v["hoteis"]["texto"]:
        _titulo(doc, "Hospedagem", 2)
        _paragrafos(doc, v["hoteis"]["texto"])
        for h in v["hoteis"]["itens"]:
            _titulo(doc, h["titulo"], 3)
            fotos = [imagens[i].dados for i in h["fotos"] if i in imagens]
            _imagem(doc, cartoes.cartao_hotel(h["dados"], fotos), min(12.5, largura))
            _paragrafos(doc, h["descricao"])

    for x in v.get("extras", []):   # seguro e outros serviços
        _titulo(doc, x["titulo"], 2)
        for b in x["blocos"]:
            if b["tipo"] == "tabela":
                tabela = doc.add_table(rows=0, cols=b["colunas"])
                tabela.style = "Table Grid"
                for linha in b["linhas"]:
                    for celula, texto in zip(tabela.add_row().cells, linha):
                        celula.text = texto
                        for r in celula.paragraphs[0].runs:
                            r.font.size = Pt(9)
                doc.add_paragraph()
            else:
                _paragrafos(doc, [b["texto"]], CINZA)
        for i in x["imagens"]:
            if i in imagens:
                _imagem(doc, imagens[i].dados, 15)

    if v["valores"]:
        _titulo(doc, "Valores", 2)
        for t in v["valores"]:
            if t["titulo"]:
                p = doc.add_paragraph()
                r = p.add_run(t["titulo"])
                r.bold, r.font.color.rgb = True, AZUL
            _paragrafos(doc, t["texto"])
            mostra_total = t["mostra_total"]
            colunas = ["Item", "Valor por pessoa"] + ([t["coluna_total"]] if mostra_total else [])
            tabela = doc.add_table(rows=1, cols=len(colunas))
            tabela.style = "Table Grid"
            tabela.alignment = WD_TABLE_ALIGNMENT.CENTER
            for celula, texto in zip(tabela.rows[0].cells, colunas):
                celula.text = ""
                r = celula.paragraphs[0].add_run(texto)
                r.bold = True
                _sombrear(celula, "EAF0FA")
            for linha in t["linhas"]:
                celulas = tabela.add_row().cells
                vazio = "" if linha.get("titulo") else "—"
                valores = [linha["descricao"], linha["por_pessoa"] or vazio] + ([linha["total"] or vazio] if mostra_total else [])
                for n, (celula, texto) in enumerate(zip(celulas, valores)):
                    celula.text = texto
                    if linha.get("titulo") and celula.paragraphs[0].runs:
                        celula.paragraphs[0].runs[0].bold = True
                    if n:
                        celula.paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.RIGHT
            larguras = [Cm(8.4), Cm(3.6), Cm(4.6)] if mostra_total else [Cm(11), Cm(5.6)]
            tabela.autofit = False
            for coluna, w in zip(tabela.columns, larguras):
                coluna.width = w
            for linha in tabela.rows:
                for celula, w in zip(linha.cells, larguras):
                    celula.width = w
            if t["por_pessoa"]:
                p = doc.add_paragraph()
                p.paragraph_format.space_before = Pt(10)
                r = p.add_run(f"{t['rotulo_total']}: {t['por_pessoa']}")
                r.bold, r.font.size, r.font.color.rgb = True, Pt(12.5), NOITE
                if t["total"] and mostra_total:   # o total da viagem, logo abaixo do valor por pessoa
                    p = doc.add_paragraph()
                    r = p.add_run(f"{t['coluna_total']}: {t['total']}")
                    r.bold, r.font.size, r.font.color.rgb = True, Pt(11.5), NOITE
            for anexo in t.get("anexos", []):  # imagens de uma linha (ex.: a cobertura do seguro), com o nome dela
                figuras = [imagens[i].dados for i in anexo["imagens"] if i in imagens]
                if figuras:
                    _titulo(doc, anexo["descricao"], 3)
                    for dados_imagem in figuras:
                        _imagem(doc, dados_imagem, 14)

    prints_obs = [imagens[i].dados for i in v.get("observacoes_prints", []) if i in imagens]
    if v["observacoes"] or prints_obs:
        _titulo(doc, "Observações", 2)
        for b in v.get("observacoes_blocos", []):
            if b["tipo"] == "tabela":
                tabela = doc.add_table(rows=0, cols=b["colunas"])
                tabela.style = "Table Grid"
                for linha in b["linhas"]:
                    for celula, texto in zip(tabela.add_row().cells, linha):
                        celula.text = texto
                        for r in celula.paragraphs[0].runs:
                            r.font.size = Pt(9)
                doc.add_paragraph()
            else:
                _paragrafos(doc, [b["texto"]], CINZA)
        for dados_print in prints_obs:
            _imagem(doc, dados_print, 14)

    rodape = secao.footer.paragraphs[0]
    rodape.text = " · ".join(x for x in (agencia, f"WhatsApp {_telefone(whatsapp)}" if whatsapp else "") if x)
    rodape.alignment = WD_ALIGN_PARAGRAPH.CENTER
    for r in rodape.runs:
        r.font.size, r.font.color.rgb = Pt(8.5), CINZA
    doc.core_properties.title = v["titulo"][:255]  # propriedade do arquivo (o Word aceita até 255); no texto vai inteiro
    doc.core_properties.author = agencia[:255]
    saida = io.BytesIO()
    doc.save(saida)
    return saida.getvalue()


def _telefone(numero: str) -> str:
    from .pdf import _telefone as formatar

    return formatar(numero)
