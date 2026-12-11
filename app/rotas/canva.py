"""Canva no Instagram (11/12/2026): conectar a conta, editar as artes do MVO no Canva e publicar o que a equipe fez lá.
A lógica fica em app/instagram/canva.py."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from ..database import get_db
from ..instagram import canva
from ..instagram.conf import conectada, configuracao
from ..models import PostInstagram, Usuario
from ..web import avisar, endereco_site, exigir, render, voltar

rotas = APIRouter()
pode_alertas = exigir("alertas")
pode_configurar = exigir("configurar")


def _fora(endereco: str) -> RedirectResponse:
    """Abre o Canva (endereço de fora do MVO)."""
    return RedirectResponse(endereco, status_code=303)


def _post(db: Session, post_id: int) -> PostInstagram:
    post = db.get(PostInstagram, post_id)
    if post is None:
        raise HTTPException(404, "Post não encontrado")
    return post


# ---------------------------------------------------------------- designs do Canva → posts


@rotas.get("/instagram/canva", response_class=HTMLResponse)
def tela(request: Request, q: str = "", db: Session = Depends(get_db), usuario: Usuario = Depends(pode_alertas)):
    conf = canva.configuracao(db)
    lista, erro = [], None
    if canva.conectado(conf):
        try:
            lista = canva.designs(db, q)
        except canva.FalhaCanva as e:
            erro = str(e)
    return render(request, "instagram_canva.html", usuario, conf=conf, conectado=canva.conectado(conf),
                  designs=lista, erro=erro, q=q, instagram_conectado=conectada(configuracao(db)), pagina="instagram")


@rotas.post("/instagram/canva/novo")
def novo_design(request: Request, formato: str = Form("feed"), titulo: str = Form(""), db: Session = Depends(get_db),
                usuario: Usuario = Depends(pode_alertas)):
    """Um design em branco do tamanho do post, aberto no Canva (numa aba nova)."""
    formato = formato if formato in canva.TAMANHOS else "feed"
    try:
        d = canva.criar_design(db, titulo.strip() or ("Story" if formato == "story" else "Post") + " da agência", formato)
    except canva.FalhaCanva as e:
        avisar(request, str(e), "erro")
        return voltar("/instagram/canva")
    if not d.editar:
        avisar(request, "O Canva criou o design, mas não devolveu o endereço para editar. Procure-o na lista.", "erro")
        return voltar("/instagram/canva")
    return _fora(d.editar)


@rotas.post("/instagram/canva/importar")
def importar(request: Request, design_id: str = Form(...), legenda: str = Form(""), db: Session = Depends(get_db),
             usuario: Usuario = Depends(pode_alertas)):
    try:
        post = canva.importar(db, design_id.strip()[:60], usuario.nome, legenda)
        db.commit()
    except canva.FalhaCanva as e:
        db.rollback()
        avisar(request, str(e), "erro")
        return voltar("/instagram/canva")
    paginas = len(canva.slides(db, post)) or 1
    tipo = f"carrossel com {paginas} imagens" if paginas > 1 else ("story" if post.formato == "story" else "post")
    avisar(request, f"“{post.titulo}” virou um {tipo} em Prontos para aprovar. Confira a legenda e publique ou agende.")
    return voltar(f"/instagram#post-{post.id}")


# ---------------------------------------------------------------- arte do MVO ↔ Canva


@rotas.post("/instagram/post/{post_id}/canva")
def editar_no_canva(request: Request, post_id: int, db: Session = Depends(get_db),
                    usuario: Usuario = Depends(pode_alertas)):
    """Abre a arte no Canva: na primeira vez, a imagem sobe e vira um design do tamanho do post."""
    post = _post(db, post_id)
    try:
        ligado = canva.design_do_post(post)
        if ligado:
            d = canva.design(db, ligado)
        else:
            if not post.imagem:
                raise canva.FalhaCanva("A imagem deste post não está mais guardada.")
            d = canva.criar_design(db, post.titulo or "Post do Instagram", post.formato or "feed", post.imagem)
            canva.ligar_design(post, d.id)
            db.commit()
    except canva.FalhaCanva as e:
        avisar(request, str(e), "erro")
        return voltar("/instagram")
    return _fora(d.editar) if d.editar else voltar("/instagram")


@rotas.post("/instagram/post/{post_id}/canva/trazer")
def trazer_do_canva(request: Request, post_id: int, db: Session = Depends(get_db),
                    usuario: Usuario = Depends(pode_alertas)):
    """Exporta o design do Canva ligado ao post e troca a imagem dele."""
    post = _post(db, post_id)
    if post.status not in ("pronto", "agendado", "falhou"):
        avisar(request, "Só dá para trocar a imagem de um post que ainda não foi publicado.", "erro")
        return voltar("/instagram")
    ligado = canva.design_do_post(post)
    if not ligado:
        avisar(request, "Abra o post no Canva primeiro (botão “Editar no Canva”).", "erro")
        return voltar(f"/instagram#post-{post.id}")
    try:
        canva.guardar_paginas(db, post, canva.exportar(db, ligado))
        post.modelo, post.erro = canva.MODELO, None
        db.commit()
    except canva.FalhaCanva as e:
        db.rollback()
        avisar(request, str(e), "erro")
        return voltar(f"/instagram#post-{post.id}")
    avisar(request, "A imagem do Canva entrou no post. Confira e publique ou agende.")
    return voltar(f"/instagram#post-{post.id}")


# ---------------------------------------------------------------- Configurações → Instagram → Canva


@rotas.post("/configuracoes/instagram/canva")
def salvar(request: Request, acao: str = Form("salvar"), client_id: str = Form(""), client_secret: str = Form(""),
           db: Session = Depends(get_db), usuario: Usuario = Depends(pode_configurar)):
    if acao == "desconectar":
        canva.desconectar(db)
        db.commit()
        avisar(request, "Canva desconectado.")
        return voltar("/configuracoes/instagram#canva")
    canva.salvar_credenciais(db, client_id, client_secret)
    db.commit()
    if acao == "conectar":
        try:
            endereco = canva.endereco_para_conectar(db, endereco_site(request))
            db.commit()
            return _fora(endereco)
        except canva.FalhaCanva as e:
            avisar(request, str(e), "erro")
            return voltar("/configuracoes/instagram#canva")
    avisar(request, "Dados do Canva salvos.")
    return voltar("/configuracoes/instagram#canva")


@rotas.get(canva.CAMINHO_RETORNO)
def retorno(request: Request, code: str = "", state: str = "", error: str = "", db: Session = Depends(get_db),
            usuario: Usuario = Depends(pode_configurar)):
    """O Canva volta para cá depois que a pessoa autoriza (ou recusa) o MVO."""
    if error or not code:
        avisar(request, "A conexão com o Canva não foi autorizada." if error == "access_denied"
               else f"O Canva não completou a conexão ({error or 'sem código'}).", "erro")
        return voltar("/configuracoes/instagram#canva")
    try:
        nome = canva.concluir_conexao(db, code, state, endereco_site(request))
        avisar(request, f"Canva conectado{' (' + nome + ')' if nome else ''}. Em Alertas → Instagram aparecem os botões do Canva.")
    except canva.FalhaCanva as e:
        db.rollback()
        avisar(request, str(e), "erro")
    return voltar("/configuracoes/instagram#canva")
