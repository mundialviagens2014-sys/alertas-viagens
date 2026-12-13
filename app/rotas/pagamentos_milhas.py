"""Contas a pagar das negociações de milhas: a tela de pendências (lista e calendário), a baixa com o comprovante
do PIX, a fila do Administrador e o ajuste de saldo. As regras ficam em app/mvo/pagamentos_milhas.py."""
from __future__ import annotations

import logging
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from ..database import get_db
from ..models import Usuario
from ..models_mvo import AjusteNegociacao, ComprovanteMilhas, NegociacaoMilhas, PagamentoMilhas
from ..mvo import pagamentos_milhas as pm
from ..mvo.contas import ErroMVO, registrar
from ..mvo.mil import ler_mil
from ..web import avisar, exigir, ip_de, ler_numero, pode as tem_permissao, render, voltar
from .negociacoes import _imagem_para_leitura

rotas = APIRouter()
pode = exigir("milhas_operar", "custos")
pode_aprovar = exigir("milhas_operar", "custos", "pagamentos_aprovar")
MESES = ["janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto", "setembro", "outubro",
         "novembro", "dezembro"]


async def _comprovante(db: Session, form) -> tuple[bytes | None, str, float | None, date | None]:
    """A imagem enviada (reduzida) e o que a IA leu nela. Sem IA ou sem leitura, o valor fica em branco e o
    pagamento vai para o Administrador conferir."""
    from .. import ia
    from ..leitura import TAMANHO_MAX_IMAGEM

    arquivo = form.get("comprovante")
    if arquivo is None or not hasattr(arquivo, "read"):
        return None, "", None, None
    bruto = await arquivo.read()
    if not bruto:
        return None, "", None, None
    if len(bruto) > TAMANHO_MAX_IMAGEM:
        raise ErroMVO("O comprovante precisa ser uma imagem de até 8 MB.")
    dados, mime = _imagem_para_leitura(bruto, arquivo.content_type)
    if not mime.startswith("image/"):
        raise ErroMVO("Anexe o comprovante como imagem (print ou foto).")
    valor, quando = None, None
    if ia.configurada() and ia.cota_disponivel(db):
        try:
            valor, quando = pm.ler_comprovante(dados, mime)
            ia.registrar_uso(db)
        except Exception as falha:  # cota, rede, resposta estranha: fica para o Administrador conferir
            logging.getLogger(__name__).warning("Leitura do comprovante falhou: %r", falha)
    return dados, mime, valor, quando


def _reais(valor: float | None) -> str:
    return "R$ " + f"{valor or 0:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


@rotas.get("/negociacoes/pagamentos", response_class=HTMLResponse)
def pendencias(request: Request, ver: str = "lista", mes: str = "", tipo: str = "", db: Session = Depends(get_db),
               usuario: Usuario = Depends(pode)):
    hoje = date.today()
    todas = pm.abertas(db)
    pendentes = [p for p in todas if p.status == "pendente" and (not tipo or p.tipo == tipo)]
    try:
        ano, numero_mes = (int(x) for x in mes.split("-"))
        date(ano, numero_mes, 1)
    except ValueError:
        ano, numero_mes = hoje.year, hoje.month
    anterior = (ano - 1, 12) if numero_mes == 1 else (ano, numero_mes - 1)
    seguinte = (ano + 1, 1) if numero_mes == 12 else (ano, numero_mes + 1)
    fila = db.scalars(select(ComprovanteMilhas).where(ComprovanteMilhas.status == "conferir")
                      .order_by(ComprovanteMilhas.enviado_em)).all()
    por_comprovante: dict[int, list[PagamentoMilhas]] = {}
    for p in todas:
        if p.status == "conferir" and p.comprovante_id:
            por_comprovante.setdefault(p.comprovante_id, []).append(p)
    ajustes = db.scalars(select(AjusteNegociacao).options(selectinload(AjusteNegociacao.negociacao),
                                                          selectinload(AjusteNegociacao.comprovante))
                         .order_by((AjusteNegociacao.status == "conferir").desc(), AjusteNegociacao.criado_em.desc())
                         .limit(30)).all()
    pagos = db.scalars(select(PagamentoMilhas).where(PagamentoMilhas.status == "pago")
                       .options(selectinload(PagamentoMilhas.negociacao))
                       .order_by(PagamentoMilhas.pago_em.desc(), PagamentoMilhas.id.desc()).limit(15)).all()
    return render(request, "mvo/pagamentos_milhas.html", usuario, pendentes=pendentes, numeros=pm.numeros(db, todas, hoje),
                  ver="calendario" if ver == "calendario" else "lista", tipo=tipo, hoje_=hoje,
                  semanas=pm.calendario(pendentes, ano, numero_mes, hoje), nome_mes=f"{MESES[numero_mes - 1]} de {ano}",
                  mes=f"{ano:04d}-{numero_mes:02d}", mes_anterior=f"{anterior[0]:04d}-{anterior[1]:02d}",
                  mes_seguinte=f"{seguinte[0]:04d}-{seguinte[1]:02d}", fila=fila, por_comprovante=por_comprovante,
                  ajustes=[a for a in ajustes], pagos=pagos, aprova=tem_permissao(usuario, "pagamentos_aprovar"),
                  destinatario=pm.destinatario, meses=MESES)


@rotas.post("/negociacoes/pagamentos/pagar")
async def pagar(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    form = await request.form()
    ids = [int(x) for x in form.getlist("ids") if str(x).isdigit()][:200]
    pagamentos = db.scalars(select(PagamentoMilhas).where(PagamentoMilhas.id.in_(ids))
                            .options(selectinload(PagamentoMilhas.negociacao))).all() if ids else []
    try:
        dados, mime, valor, quando = await _comprovante(db, form)
        if not dados:
            raise ErroMVO("Anexe o print do comprovante do PIX: sem ele a conta não é baixada.")
        comp = pm.pagar(db, list(pagamentos), dados, mime, usuario.nome, valor, quando)
    except ErroMVO as erro:
        db.rollback()
        avisar(request, str(erro), "erro")
        return voltar("/negociacoes/pagamentos")
    total = _reais(comp.valor_esperado)
    if comp.status == "bateu":
        registrar(db, usuario, "pagamento_milhas", f"comprovante:{comp.id}",
                  f"Pagou {total} de milhas ({len(pagamentos)} conta(s)), comprovante conferido", ip_de(request))
        avisar(request, f"Pago: o comprovante de {total} bate com o devido. {len(pagamentos)} conta(s) baixada(s).")
    else:
        lido = _reais(comp.valor_lido) if comp.valor_lido is not None else "um valor que não consegui ler"
        registrar(db, usuario, "pagamento_milhas", f"comprovante:{comp.id}",
                  f"Comprovante de {lido} para {total} devidos: aguardando o Administrador", ip_de(request))
        avisar(request, f"O comprovante mostra {lido} e o devido é {total}: ficou aguardando o Administrador liberar.", "erro")
    db.commit()
    return voltar("/negociacoes/pagamentos")


@rotas.get("/negociacoes/comprovantes/{comp_id:int}")
def ver_comprovante(comp_id: int, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    comp = db.get(ComprovanteMilhas, comp_id)
    if comp is None:
        raise HTTPException(404)
    return Response(comp.imagem, media_type=comp.mime if comp.mime.startswith("image/") else "application/octet-stream",
                    headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
                             "Content-Disposition": "inline"})


@rotas.post("/negociacoes/comprovantes/{comp_id:int}/decidir")
async def decidir(comp_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_aprovar)):
    comp = db.get(ComprovanteMilhas, comp_id)
    if comp is None:
        raise HTTPException(404)
    form = await request.form()
    aprovar = form.get("acao") == "aprovar"
    try:
        pm.decidir_comprovante(db, comp, aprovar, usuario.nome, form.get("observacao"),
                               valor_pago=ler_numero(form.get("valor_pago")))
    except ErroMVO as erro:
        db.rollback()
        avisar(request, str(erro), "erro")
        return voltar("/negociacoes/pagamentos")
    registrar(db, usuario, "pagamento_milhas", f"comprovante:{comp.id}",
              ("Liberou" if aprovar else "Recusou") + f" o pagamento de {_reais(comp.valor_esperado)} com comprovante de "
              + (_reais(comp.valor_lido) if comp.valor_lido is not None else "valor não lido"), ip_de(request))
    db.commit()
    avisar(request, "Pagamento liberado: as contas foram baixadas pelo valor pago (se havia diferença, ficou em Ajustes)." if aprovar
           else "Comprovante recusado: as contas voltaram para a pagar.")
    return voltar("/negociacoes/pagamentos")


@rotas.post("/negociacoes/{nid:int}/ajuste")
async def ajustar(nid: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    n = db.get(NegociacaoMilhas, nid)
    if n is None:
        raise HTTPException(404)
    form = await request.form()
    try:
        dados, mime, valor, quando = await _comprovante(db, form)
        aj = pm.ajustar(db, n, ler_mil(form.get("pontos")), form.get("motivo"), usuario.nome, dados, mime or "image/jpeg",
                        valor, quando)
    except ErroMVO as erro:
        db.rollback()
        avisar(request, str(erro), "erro")
        return voltar(f"/negociacoes/{nid}#ajuste")
    registrar(db, usuario, "ajuste_negociacao", f"negociacao:{n.id}",
              f"Ajuste de saldo da negociação nº {n.id}: {aj.pontos} pontos a menos ({aj.motivo[:120]})"
              + (f"; devolução de {_reais(aj.valor_devolucao)} aguardando o Administrador" if aj.status == "conferir" else ""),
              ip_de(request))
    db.commit()
    avisar(request, "Ajuste registrado: aguardando o Administrador conferir a devolução." if aj.status == "conferir"
           else "Saldo ajustado: as milhas saíram do estoque e da negociação.")
    return voltar(f"/negociacoes/{nid}")


@rotas.post("/negociacoes/ajustes/{aj_id:int}/decidir")
async def decidir_ajuste(aj_id: int, request: Request, db: Session = Depends(get_db),
                         usuario: Usuario = Depends(pode_aprovar)):
    aj = db.get(AjusteNegociacao, aj_id)
    if aj is None:
        raise HTTPException(404)
    form = await request.form()
    aprovar = form.get("acao") == "aprovar"
    try:
        pm.decidir_ajuste(db, aj, aprovar, usuario.nome)
    except ErroMVO as erro:
        db.rollback()
        avisar(request, str(erro), "erro")
        return voltar("/negociacoes/pagamentos#ajustes")
    registrar(db, usuario, "ajuste_negociacao", f"negociacao:{aj.negociacao_id}",
              ("Conferiu a devolução e aplicou" if aprovar else "Recusou") + f" o ajuste de saldo de {aj.pontos} pontos "
              f"da negociação nº {aj.negociacao_id}", ip_de(request))
    db.commit()
    avisar(request, "Devolução conferida: o ajuste foi aplicado." if aprovar else "Ajuste recusado: nada mudou no saldo.")
    return voltar("/negociacoes/pagamentos#ajustes")
