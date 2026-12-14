"""Aparência: cada conta escolhe a cor do MVO e o tamanho da letra (vale só para ela, em qualquer aparelho)."""
from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from .. import aparencia
from ..database import get_db
from ..models import Usuario
from ..web import avisar, render, usuario_atual, voltar

rotas = APIRouter()


@rotas.get("/aparencia")
def tela(request: Request, usuario: Usuario = Depends(usuario_atual)):
    return render(request, "aparencia.html", usuario, escolha=aparencia.da_conta(usuario), cores=aparencia.CORES,
                  letras=aparencia.LETRAS)


@rotas.post("/aparencia")
async def guardar(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(usuario_atual)):
    form = await request.form()
    try:
        aparencia.guardar(usuario, str(form.get("cor") or "azul"), str(form.get("letra") or "normal"))
    except ValueError as erro:
        avisar(request, str(erro), "erro")
        return voltar("/aparencia")
    db.commit()
    avisar(request, "Aparência salva. Vale para a sua conta, em qualquer aparelho.")
    return voltar("/aparencia")
