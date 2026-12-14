"""Organizar menu: cada conta escolhe a ordem e os itens do próprio menu lateral, em cada sistema."""
from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from .. import menu
from ..database import get_db
from ..models import Usuario
from ..permissoes import pode
from ..web import MODULOS, api_whatsapp_pronta, avisar, render, usuario_atual, voltar

rotas = APIRouter()


def _modulos(usuario: Usuario) -> list[str]:
    """Os sistemas que a conta usa (os menus que ela pode organizar)."""
    return [m for m, dados in MODULOS.items() if pode(usuario, dados["permissao"])]


def _modulo(request: Request, usuario: Usuario, pedido: str | None) -> str:
    modulos = _modulos(usuario) or ["alertas"]
    if pedido in modulos:
        return pedido
    atual = request.session.get("modulo")
    return atual if atual in modulos else modulos[0]


@rotas.get("/menu")
def organizar(request: Request, modulo: str = "", db: Session = Depends(get_db),
              usuario: Usuario = Depends(usuario_atual)):
    escolhido = _modulo(request, usuario, modulo)
    request.session["modulo"] = escolhido  # o menu ao lado é o que está sendo organizado: o resultado aparece na hora
    linhas = menu.para_organizar(escolhido, usuario, pode, {"api_whatsapp": api_whatsapp_pronta})
    trazer = menu.para_trazer(escolhido, usuario, pode, {"api_whatsapp": api_whatsapp_pronta})
    colunas = menu.colunas(usuario, _modulos(usuario), pode, {"api_whatsapp": api_whatsapp_pronta})
    return render(request, "menu_organizar.html", usuario, escolhido=escolhido, linhas=linhas, trazer=trazer, colunas=colunas,
                  modulos_da_conta=[(m, menu.NOMES_MODULOS[m]) for m in _modulos(usuario)],
                  nome_escolhido=menu.NOMES_MODULOS[escolhido],
                  personalizado=escolhido in menu.preferencias(usuario))


@rotas.post("/menu")
async def guardar(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(usuario_atual)):
    form = await request.form()
    escolhido = _modulo(request, usuario, str(form.get("modulo") or ""))
    menu.guardar(usuario, escolhido, [str(x) for x in form.getlist("ordem")], [str(x) for x in form.getlist("visivel")])
    db.commit()
    avisar(request, f"Menu do {menu.NOMES_MODULOS[escolhido]} organizado.")
    return voltar(f"/menu?modulo={escolhido}")


@rotas.post("/menu/padrao")
async def padrao(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(usuario_atual)):
    form = await request.form()
    escolhido = _modulo(request, usuario, str(form.get("modulo") or ""))
    menu.restaurar(usuario, escolhido)
    db.commit()
    avisar(request, f"O menu do {menu.NOMES_MODULOS[escolhido]} voltou ao de sempre.")
    return voltar(f"/menu?modulo={escolhido}")


@rotas.post("/menu/trazer")
async def trazer(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(usuario_atual)):
    """Traz um item de outro sistema (ex.: Emissões, do Manager) para o fim do menu deste."""
    form = await request.form()
    escolhido = _modulo(request, usuario, str(form.get("modulo") or ""))
    chave = str(form.get("item") or "")
    disponiveis = {x["chave"]: x for x in menu.para_trazer(escolhido, usuario, pode, {"api_whatsapp": api_whatsapp_pronta})}
    if chave in disponiveis and menu.trazer(usuario, escolhido, chave):
        db.commit()
        x = disponiveis[chave]
        avisar(request, f"“{x['titulo']}” ({x['de']}) entrou no fim do menu do {menu.NOMES_MODULOS[escolhido]}. "
                        "Arraste para o lugar que quiser e salve.")
    else:
        avisar(request, "Escolha um item da lista.", "erro")
    return voltar(f"/menu?modulo={escolhido}")


@rotas.post("/menu/colunas")
async def guardar_colunas(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(usuario_atual)):
    """Os menus dos sistemas de uma vez (a tela em colunas): ordem_<sistema> e visivel_<sistema>, itens pelo id global."""
    form = await request.form()
    escolhas = {m: ([str(x) for x in form.getlist(f"ordem_{m}")], [str(x) for x in form.getlist(f"visivel_{m}")])
                for m in _modulos(usuario) if f"ordem_{m}" in form}
    menu.guardar_colunas(usuario, escolhas, pode, {"api_whatsapp": api_whatsapp_pronta})
    db.commit()
    avisar(request, "Menu organizado.")
    return voltar("/menu")


@rotas.post("/menu/padrao-todos")
async def padrao_todos(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(usuario_atual)):
    for m in _modulos(usuario):
        menu.restaurar(usuario, m)
    db.commit()
    avisar(request, "Os menus voltaram ao de sempre.")
    return voltar("/menu")
