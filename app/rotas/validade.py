"""Lotes de validade das milhas de uma conta: registrar e apagar (na página da conta)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import Usuario
from ..models_mvo import ContaPrograma, LoteValidade
from ..mvo.contas import registrar
from ..mvo.mil import ler_mil
from ..mvo.validade import registrar_lote
from ..web import avisar, exigir, ip_de, ler_data, voltar

rotas = APIRouter()
pode = exigir("milhas_operar")


@rotas.post("/contas/{conta_id:int}/lotes")
async def novo_lote(conta_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    conta = db.get(ContaPrograma, conta_id)
    if conta is None:
        raise HTTPException(404)
    form = await request.form()
    lote = registrar_lote(db, conta, ler_mil(form.get("pontos")), ler_data(form.get("data")), usuario.nome)
    if lote is None:
        avisar(request, "Informe quantas milhas vencem e em que data.", "erro")
    else:
        registrar(db, usuario, "validade", f"conta:{conta.id}", f"Registrou {lote.pontos} milhas vencendo em {lote.data:%d/%m/%Y}",
                  ip_de(request))
        db.commit()
        avisar(request, "Validade registrada: as primeiras saídas desta conta abatem dessas milhas.")
    return voltar(f"/contas/{conta_id}#validade")


@rotas.post("/contas/{conta_id:int}/lotes/{lote_id:int}/excluir")
def excluir_lote(conta_id: int, lote_id: int, request: Request, db: Session = Depends(get_db),
                 usuario: Usuario = Depends(pode)):
    lote = db.get(LoteValidade, lote_id)
    if lote is None or lote.conta_id != conta_id:
        raise HTTPException(404)
    registrar(db, usuario, "validade", f"conta:{conta_id}", f"Apagou o lote de {lote.pontos} milhas que vencia em {lote.data:%d/%m/%Y}",
              ip_de(request))
    db.delete(lote)
    db.commit()
    avisar(request, "Lote de validade apagado.")
    return voltar(f"/contas/{conta_id}#validade")
