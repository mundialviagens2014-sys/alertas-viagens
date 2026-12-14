"""Organizar blocos: guarda na conta a ordem dos blocos de uma página e os escondidos (ver app/blocos.py)."""
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from .. import blocos
from ..database import get_db
from ..models import Usuario
from ..web import usuario_atual

rotas = APIRouter()


@rotas.post("/blocos")
async def guardar(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(usuario_atual)):
    form = await request.form()
    try:
        blocos.guardar(usuario, str(form.get("pagina") or ""), [str(b) for b in form.getlist("ordem")],
                       [str(b) for b in form.getlist("oculto")], [str(b) for b in form.getlist("metade")])
    except ValueError as erro:
        return JSONResponse({"erro": str(erro)}, status_code=400)
    db.commit()
    return {"ok": True}


@rotas.post("/blocos/padrao")
async def padrao(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(usuario_atual)):
    form = await request.form()
    blocos.restaurar(usuario, str(form.get("pagina") or ""))
    db.commit()
    return {"ok": True}
