"""Listas do site em planilha do Excel (.xlsx) ou em CSV, com os mesmos filtros da tela.

O CSV é o do Excel em português: separado por ponto e vírgula, vírgula nos decimais, datas dd/mm/aaaa e UTF-8
com BOM (os acentos abrem certos no Excel e no Google Planilhas). Cada lista define as colunas (título, como tirar o valor de cada item e o formato). Quem exporta fica no
registro de acessos. Logins e senhas das contas só vão na planilha da Disponibilidade, para quem pode ver senhas, e o
registro e o nome do arquivo dizem que ela saiu com eles.
"""
import csv
import io
import re
import unicodedata
import zipfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime
from urllib.parse import urlencode

from fastapi import Request
from fastapi.responses import Response
from sqlalchemy.orm import Session

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
CSV = "text/csv; charset=utf-8"
ZIP = "application/zip"
LIMITE_LINHAS = 100_000
TIPOS_DE_ARQUIVO = ("xlsx", "csv")

FORMATOS = {
    "dinheiro": '"R$" #,##0.00;[Red]-"R$" #,##0.00',
    "pontos": "#,##0;[Red]-#,##0",
    "numero": "#,##0.00",
    "pct": '0.0"%"',
    "data": "DD/MM/YYYY",
    "datahora": "DD/MM/YYYY HH:MM",
}


@dataclass
class Coluna:
    titulo: str
    valor: Callable  # recebe o item e devolve o conteúdo da célula
    formato: str = ""  # dinheiro, pontos, numero, pct, data, datahora (vazio = texto/automático)
    largura: int | None = None
    literal: bool = False  # no CSV, o texto vai exatamente como é (login e senha), sem a proteção contra fórmula


def sim_nao(valor) -> str:
    return "Sim" if valor else "Não"


def _limpar_texto(texto: str) -> str:
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE

    return ILLEGAL_CHARACTERS_RE.sub("", texto)[:32000]


def _celula(valor):
    if valor is None:
        return None
    if isinstance(valor, bool):
        return sim_nao(valor)
    if isinstance(valor, (int, float, date, datetime)):
        return valor
    if isinstance(valor, (list, tuple, set)):
        valor = ", ".join(str(v) for v in valor if v not in (None, ""))
    return _limpar_texto(str(valor)) or None


def texto_csv(valor, formato: str = "", literal: bool = False) -> str:
    """Uma célula do CSV: números com vírgula, datas dd/mm/aaaa e texto que começa com =, +, - ou @ com um
    apóstrofo na frente (senão o Excel executa como fórmula)."""
    if valor is None:
        return ""
    if isinstance(valor, bool):
        return sim_nao(valor)
    if isinstance(valor, datetime):
        return valor.strftime("%d/%m/%Y %H:%M")
    if isinstance(valor, date):
        return valor.strftime("%d/%m/%Y")
    if isinstance(valor, int):
        return str(valor)
    if isinstance(valor, float):
        if formato in ("dinheiro", "numero"):
            texto = f"{valor:.2f}"
        elif formato == "pct":
            texto = f"{valor:.1f}"
        elif valor.is_integer():
            texto = str(int(valor))
        else:
            texto = f"{valor:.4f}".rstrip("0").rstrip(".")
        return texto.replace(".", ",")
    texto = str(valor)
    if not literal and texto[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + texto
    return texto


def csv_em_bytes(cabecalho: list[str], linhas: Iterable[list[str]]) -> bytes:
    saida = io.StringIO()
    escritor = csv.writer(saida, delimiter=";", lineterminator="\r\n")
    escritor.writerow(cabecalho)
    escritor.writerows(linhas)
    return ("\ufeff" + saida.getvalue()).encode("utf-8")


def zip_de_csvs(arquivos: dict[str, bytes]) -> bytes:
    """{nome.csv: conteúdo} num .zip (para o que tem mais de uma tabela, como os dados brutos)."""
    saida = io.BytesIO()
    with zipfile.ZipFile(saida, "w", zipfile.ZIP_DEFLATED) as pacote:
        for nome, conteudo in arquivos.items():
            pacote.writestr(nome, conteudo)
    return saida.getvalue()


def gerar_csv(colunas: list[Coluna], itens: Iterable) -> tuple[bytes, int]:
    """O CSV da lista: a linha de títulos e uma linha por item, com as mesmas colunas da planilha."""
    linhas = []
    for item in itens:
        if len(linhas) >= LIMITE_LINHAS:
            break
        linhas.append([texto_csv(_celula(c.valor(item)), c.formato, c.literal) for c in colunas])
    return csv_em_bytes([c.titulo for c in colunas], linhas), len(linhas)


def _largura(valor, formato: str) -> int:
    if valor is None:
        return 0
    if formato in ("data",):
        return 10
    if formato == "datahora":
        return 16
    if isinstance(valor, (int, float)):
        return len(f"{valor:,.2f}") + (3 if formato == "dinheiro" else 0)
    return max((len(parte) for parte in str(valor).splitlines()), default=0)


def _nome_aba(titulo: str) -> str:
    return re.sub(r"[\[\]:*?/\\]", " ", titulo)[:31] or "Planilha"


def gerar(titulo: str, colunas: list[Coluna], itens: Iterable) -> tuple[bytes, int]:
    """Planilha com a linha de títulos (azul, fixa e com filtro) e uma linha por item."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = _nome_aba(titulo)
    for i, coluna in enumerate(colunas, start=1):
        celula = ws.cell(row=1, column=i, value=coluna.titulo)
        celula.font = Font(bold=True, color="FFFFFF")
        celula.fill = PatternFill("solid", fgColor="1B468F")
        celula.alignment = Alignment(vertical="center")
    larguras = [len(c.titulo) for c in colunas]
    linha = 1
    for item in itens:
        linha += 1
        if linha > LIMITE_LINHAS + 1:
            break
        for i, coluna in enumerate(colunas, start=1):
            valor = _celula(coluna.valor(item))
            celula = ws.cell(row=linha, column=i, value=valor)
            if isinstance(valor, str) and valor.startswith("="):
                celula.data_type = "s"  # texto que começa com "=" não vira fórmula
            elif coluna.formato in FORMATOS and valor is not None and not isinstance(valor, str):
                celula.number_format = FORMATOS[coluna.formato]
            larguras[i - 1] = max(larguras[i - 1], _largura(valor, coluna.formato))
    for i, coluna in enumerate(colunas, start=1):
        ws.column_dimensions[get_column_letter(i)].width = coluna.largura or max(9, min(60, larguras[i - 1] + 2))
    ws.freeze_panes = "A2"
    if linha > 1:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(colunas))}{linha}"
    saida = io.BytesIO()
    wb.save(saida)
    return saida.getvalue(), linha - 1


def _arquivo(titulo: str, extensao: str = "xlsx") -> str:
    base = unicodedata.normalize("NFKD", titulo).encode("ascii", "ignore").decode().lower()
    base = re.sub(r"[^a-z0-9]+", "-", base).strip("-") or "planilha"
    return f"mvo-{base}-{date.today():%Y-%m-%d}.{extensao}"


def tipo_pedido(request: Request) -> str:
    """'csv' ou 'xlsx' (o padrão), conforme o ?formato= do endereço."""
    formato = (request.query_params.get("formato") or "").lower()
    return formato if formato in TIPOS_DE_ARQUIVO else "xlsx"


def exportar(request: Request, db: Session, usuario, titulo: str, colunas: list[Coluna], itens: Iterable,
             nota: str = "") -> Response:
    """Gera a planilha, registra quem exportou e devolve o arquivo para baixar. nota: o que ela leva de especial
    (ex.: "com logins e senhas"), no registro de acessos e no nome do arquivo."""
    from .mvo.contas import registrar

    tipo = tipo_pedido(request)
    conteudo, linhas = gerar_csv(colunas, itens) if tipo == "csv" else gerar(titulo, colunas, itens)
    filtros = "; ".join(f"{k}={v}" for k, v in request.query_params.multi_items() if k != "formato" and v)
    rotulo = f"{titulo} ({nota})" if nota else titulo
    registrar(db, usuario, "exportacao", None, f"{rotulo}: {linhas} linha(s)" + (" em CSV" if tipo == "csv" else "")
              + (f" ({filtros})" if filtros else ""), request.client.host if request.client else None)
    db.commit()
    return Response(conteudo, media_type=CSV if tipo == "csv" else XLSX, headers={
        "Content-Disposition": f'attachment; filename="{_arquivo(f"{titulo} {nota}".strip(), tipo)}"',
        "Cache-Control": "no-store"})


def link_planilha(request: Request, tipo: str = "xlsx") -> str:
    """Endereço da mesma lista, com os mesmos filtros, em planilha (xlsx) ou CSV."""
    parametros = [(k, v) for k, v in request.query_params.multi_items() if k not in ("formato", "limite")]
    return request.url.path + "?" + urlencode(parametros + [("formato", tipo if tipo in TIPOS_DE_ARQUIVO else "xlsx")])


def quer_planilha(formato: str) -> bool:
    """A lista foi pedida para baixar (planilha .xlsx ou CSV)?"""
    return (formato or "").lower() in TIPOS_DE_ARQUIVO
