"""Manager → Faturas dos parceiros: a conta com cada consolidadora e operadora, por ciclo de fatura (26/12/2026).
As regras ficam em app/mvo/parceiros.py."""
from __future__ import annotations

import csv
import io

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import Usuario
from ..models_mvo import FaturaParceiro
from ..mvo import parceiros as regras
from ..mvo.contas import ErroMVO, registrar
from ..web import avisar, exigir, ip_de, ler_data, pode as tem_permissao, render, voltar

rotas = APIRouter()
pode_ver = exigir("milhas_ver", "custos")          # a fatura mostra a comissão (o lucro): só quem vê custos
pode_pagar = exigir("milhas_ver", "custos", "milhas_operar")


def _fatura(db: Session, fatura_id: int) -> FaturaParceiro:
    fatura = db.get(FaturaParceiro, fatura_id)
    if fatura is None:
        raise HTTPException(404)
    return fatura


@rotas.get("/parceiros/faturas", response_class=HTMLResponse)
def lista(request: Request, ver: str = "", db: Session = Depends(get_db), usuario: Usuario = Depends(pode_ver)):
    pagas = ver == "pagas"
    faturas = regras.faturas(db, pagas=pagas)
    abertas = faturas if not pagas else regras.faturas(db)
    totais = {"pagar": round(-sum(r.saldo for r in abertas if r.saldo < 0), 2),
              "receber": round(sum(r.saldo for r in abertas if r.saldo > 0), 2),
              "vencidas": sum(1 for r in abertas if r.situacao == "vencida")}
    return render(request, "mvo/parceiros_faturas.html", usuario, pagina="parceiros_faturas", faturas=faturas,
                  pagas=pagas, totais=totais)


@rotas.get("/parceiros/faturas/{fatura_id}", response_class=HTMLResponse)
def ver_fatura(fatura_id: int, request: Request, formato: str = "", db: Session = Depends(get_db),
               usuario: Usuario = Depends(pode_ver)):
    fatura = _fatura(db, fatura_id)
    r = regras.resumo(db, fatura)
    if formato == "csv":
        saida = io.StringIO()
        w = csv.writer(saida, delimiter=";")
        w.writerow(["Emissão", "Data", "Localizador", "Trecho", "Cliente", "Cliente pagou", "Total", "Comissão",
                    "A pagar", "A receber"])
        br = lambda v: f"{v:.2f}".replace(".", ",")   # noqa: E731
        for l in r.linhas:
            e = l.emissao
            w.writerow([e.id, e.data_emissao.strftime("%d/%m/%Y") if e.data_emissao else "", e.localizador or "",
                        f"{e.origem or ''}-{e.destino or ''}".strip("-"), e.cliente_nome or "", l.pagamento, br(e.total),
                        br(e.comissao_parceiro or 0), br(-l.valor) if l.valor < 0 else "", br(l.valor) if l.valor > 0 else ""])
        nome = f"fatura-{fatura.fornecedor.nome}-{fatura.fechamento or 'sem-ciclo'}".lower().replace(" ", "-")
        return Response("\ufeff" + saida.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{nome}.csv"'})
    from datetime import date
    return render(request, "mvo/parceiros_fatura.html", usuario, pagina="parceiros_faturas", r=r, f=fatura,
                  hoje_iso=date.today().isoformat(),
                  ciclo=regras.ciclo_em_palavras(fatura.fornecedor),
                  pode_pagar=tem_permissao(usuario, "milhas_operar"))


@rotas.post("/parceiros/faturas/{fatura_id}/pagar")
async def pagar(fatura_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_pagar)):
    fatura = _fatura(db, fatura_id)
    form = await request.form()
    try:
        r = regras.pagar(db, fatura, usuario.nome, ler_data(form.get("dia")), form.get("observacao"))
    except ErroMVO as e:
        db.rollback()
        avisar(request, str(e), "erro")
        return voltar(f"/parceiros/faturas/{fatura.id}")
    feito = "recebida" if r.saldo > 0 else "paga"
    registrar(db, usuario, "parceiro_fatura_paga", fatura.fornecedor.nome,
              f"Fatura {feito}: {regras._reais(abs(r.saldo))} em {fatura.pago_em:%d/%m/%Y} ({len(r.linhas)} emissões)",
              ip_de(request))
    db.commit()
    avisar(request, f"Fatura marcada como {feito}: {regras._reais(abs(r.saldo))}.")
    return voltar(f"/parceiros/faturas/{fatura.id}")


@rotas.post("/parceiros/faturas/{fatura_id}/reabrir")
def reabrir(fatura_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_pagar)):
    fatura = _fatura(db, fatura_id)
    try:
        regras.reabrir(db, fatura)
    except ErroMVO as e:
        db.rollback()
        avisar(request, str(e), "erro")
        return voltar(f"/parceiros/faturas/{fatura.id}")
    registrar(db, usuario, "parceiro_fatura_reaberta", fatura.fornecedor.nome, "Fatura reaberta", ip_de(request))
    db.commit()
    avisar(request, "Fatura reaberta.")
    return voltar(f"/parceiros/faturas/{fatura.id}")
