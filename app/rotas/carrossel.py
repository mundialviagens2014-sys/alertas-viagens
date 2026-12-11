"""Instagram → Carrossel ("Guia de viagem"): criar (à mão ou com a IA), editar com a prévia ao lado, trocar as fotos,
baixar, salvar para aprovar, agendar e publicar."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, Response
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from .. import ia
from ..database import get_db
from ..instagram import api, carrosseis, fotos
from ..instagram import carrossel as cr
from ..instagram.conf import conectada, configuracao
from ..models import PostInstagram, SlideInstagram, Usuario
from ..web import Inteiro, avisar, endereco_site, exigir, render, voltar

log = logging.getLogger(__name__)
rotas = APIRouter()
pode_alertas = exigir("alertas")
EDITAVEIS = ("rascunho", "pronto", "agendado", "falhou")


def _carrossel(db: Session, post_id: int) -> PostInstagram:
    post = db.get(PostInstagram, post_id)
    if post is None or not carrosseis.eh_carrossel(post):
        raise HTTPException(404, "Carrossel não encontrado")
    return post


def _quando(texto: str) -> datetime | None:
    try:
        return datetime.fromisoformat((texto or "").strip())
    except ValueError:
        return None


def _jpeg(dados: bytes, nome: str | None = None, cache: str = "private, max-age=300") -> Response:
    cabecalhos = {"Cache-Control": cache}
    if nome:
        cabecalhos["Content-Disposition"] = f'attachment; filename="{nome}"'
    return Response(dados, media_type="image/jpeg", headers=cabecalhos)


def _versoes(c: dict) -> list[str]:
    return [cr.versao(c, n) for n in range(len(cr.slides(c)))]


# ---------------------------------------------------------------- novo


def _tela_novo(request: Request, usuario: Usuario, erro: str = "", **valores):
    return render(request, "instagram_carrossel_novo.html", usuario, temas=cr.TEMAS, cores=cr.CORES,
                  ia_ligada=ia.configurada(), erro=erro, valores={"destino": "", "tema": cr.TEMAS[0], "tema_outro": "",
                                                                   "itens": 5, "cor": "turquesa", **valores},
                  pagina="instagram")


@rotas.get("/instagram/carrossel/novo", response_class=HTMLResponse)
def tela_novo(request: Request, usuario: Usuario = Depends(pode_alertas)):
    return _tela_novo(request, usuario)


@rotas.post("/instagram/carrossel/novo")
def criar(request: Request, destino: str = Form(""), tema: str = Form(""), tema_outro: str = Form(""),
          itens: str = Form("5"), cor: str = Form("turquesa"), acao: str = Form("ia"),
          db: Session = Depends(get_db), usuario: Usuario = Depends(pode_alertas)):
    tema_final = " ".join((tema_outro if tema == "outro" else tema).split())[:80] or cr.TEMAS[0]
    itens = max(cr.MIN_ITENS, min(int(itens) if itens.strip().isdigit() else 5, cr.MAX_ITENS))
    destino = " ".join(destino.split())[:60]
    valores = dict(destino=destino, tema=tema, tema_outro=tema_outro, itens=itens, cor=cor)
    base = cr.novo(destino, tema_final, itens, cor, carrosseis.marca_padrao())
    legenda = ""
    conf = configuracao(db)
    if acao == "ia":
        try:
            base, legenda = carrosseis.escrever_com_ia(destino, tema_final, itens, base, conf.get("hashtags") or "")
            ia.registrar_uso(db)
        except carrosseis.IAIndisponivel as e:
            return _tela_novo(request, usuario, str(e), **valores)
    post = carrosseis.criar(db, base, usuario.nome, legenda)
    c = carrosseis.conteudo(post)
    if carrosseis.preencher_fotos(db, c, conf):
        carrosseis.gravar(post, c)
    db.commit()
    if acao == "ia":
        avisar(request, "Carrossel escrito pela IA. Confira os textos (a IA pode errar um detalhe) e as fotos antes de "
                        "publicar.")
    return voltar(f"/instagram/carrossel/{post.id}")


# ---------------------------------------------------------------- editor


@rotas.get("/instagram/carrossel/{post_id}.zip")
def baixar_zip(post_id: int, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_alertas)):
    post = _carrossel(db, post_id)
    dados = carrosseis.arquivo_zip(db, post)
    db.commit()
    nome = cr.nome_do_arquivo(carrosseis.conteudo(post))
    return Response(dados, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="carrossel-{nome}.zip"', "Cache-Control": "no-store"})


@rotas.get("/instagram/carrossel/{post_id}", response_class=HTMLResponse)
def editor(request: Request, post_id: int, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_alertas)):
    post = _carrossel(db, post_id)
    conf = configuracao(db)
    c = carrosseis.conteudo(post)
    nome_servico = fotos.servico(conf)[0]
    return render(request, "instagram_carrossel.html", usuario, post=post, c=c, slides=cr.slides(c),
                  versoes=_versoes(c), cores=cr.CORES, temas=cr.TEMAS, maximo=cr.MAX_ITENS, minimo=cr.MIN_ITENS,
                  editavel=post.status in EDITAVEIS, conectada=conectada(conf), ia_ligada=ia.configurada(),
                  banco=fotos.nome_bancos(conf), servico_fotos=nome_servico, bancos_nomes=fotos.SERVICOS,
                  agora=(datetime.now() + timedelta(hours=1)).replace(minute=0).strftime("%Y-%m-%dT%H:%M"),
                  pagina="instagram")


@rotas.get("/instagram/carrossel/{post_id}/slide/{n}.jpg")
def ver_slide(post_id: int, n: int, baixar: Inteiro = 0, db: Session = Depends(get_db),
              usuario: Usuario = Depends(pode_alertas)):
    post = _carrossel(db, post_id)
    c = carrosseis.conteudo(post)
    if not 0 <= n < len(cr.slides(c)):
        raise HTTPException(404)
    nome = f"{cr.nome_do_arquivo(c)}-{n + 1:02d}.jpg" if baixar else None
    return _jpeg(carrosseis.previa(db, c, n), nome, cache="no-store" if baixar else "private, max-age=86400")


@rotas.post("/instagram/carrossel/{post_id}")
async def mexer(request: Request, post_id: int, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_alertas)):
    """Salva os campos do editor e faz a ação: sem ação (o salvamento automático da tela) devolve as versões dos
    slides para a prévia; as outras voltam para a tela."""
    post = _carrossel(db, post_id)
    form = await request.form()
    acao = str(form.get("acao") or "")
    volta = f"/instagram/carrossel/{post.id}"
    if post.status not in EDITAVEIS:
        if acao in ("", "autosalvar"):
            return JSONResponse({"erro": "Este carrossel já foi publicado: não dá para mudar."}, status_code=409)
        avisar(request, "Este carrossel já foi publicado: não dá para mudar.", "erro")
        return voltar("/instagram")
    c = carrosseis.do_formulario(carrosseis.conteudo(post), form)
    if form.get("legenda") is not None:
        post.legenda = str(form.get("legenda")).replace("\r\n", "\n").strip()[:2200]
    if acao in ("", "autosalvar"):
        carrosseis.gravar(post, c)
        db.commit()
        return {"ok": True, "versoes": _versoes(c), "titulo": post.titulo}
    if acao.partition(":")[0] in ("adicionar", "remover", "subir", "descer"):
        c, item = carrosseis.mexer_nos_itens(c, acao)
        carrosseis.gravar(post, c)
        db.commit()
        return voltar(volta + (f"#slide-{item + 1}" if item is not None else ""))
    if acao == "ia":
        try:
            c, legenda = carrosseis.escrever_com_ia(c["destino"], c["tema"] or cr.TEMAS[0], len(c["itens"]), c,
                                                    configuracao(db).get("hashtags") or "")
            ia.registrar_uso(db)
        except carrosseis.IAIndisponivel as e:
            carrosseis.gravar(post, c)
            db.commit()
            avisar(request, str(e), "erro")
            return voltar(volta)
        post.legenda = legenda
        carrosseis.preencher_fotos(db, c, configuracao(db))
        carrosseis.gravar(post, c)
        db.commit()
        avisar(request, "Textos reescritos pela IA. Confira antes de publicar.")
        return voltar(volta)
    if acao == "fotos":
        postas = carrosseis.preencher_fotos(db, c, configuracao(db))
        carrosseis.gravar(post, c)
        db.commit()
        avisar(request, f"{postas} foto(s) escolhida(s) no banco de fotos." if postas else
               "Nenhuma foto nova: os slides já têm foto, ou o banco de fotos não achou nada.", "ok" if postas else "erro")
        return voltar(volta)
    if acao == "excluir":
        db.execute(delete(SlideInstagram).where(SlideInstagram.post_id == post.id))
        db.delete(post)
        db.commit()
        avisar(request, "Carrossel excluído.")
        return voltar("/instagram")
    carrosseis.gravar(post, c)
    conf = configuracao(db)
    if acao == "salvar":
        carrosseis.garantir_slides(db, post)
        post.status, post.agendado_para, post.erro = "pronto", None, None
        db.commit()
        avisar(request, "Carrossel salvo em Prontos para aprovar.")
        return voltar("/instagram")
    if acao == "agendar":
        quando = _quando(str(form.get("quando") or ""))
        if not quando or quando <= datetime.now():
            db.commit()
            avisar(request, "Escolha um dia e horário no futuro para agendar.", "erro")
            return voltar(volta)
        if not conectada(conf):
            db.commit()
            avisar(request, "Conecte a conta do Instagram em Configurações → Instagram para agendar.", "erro")
            return voltar(volta)
        carrosseis.garantir_slides(db, post)
        post.status, post.agendado_para, post.erro = "agendado", quando, None
        db.commit()
        avisar(request, f"Carrossel agendado para {quando:%d/%m às %H:%M}.")
        return voltar("/instagram")
    if acao == "publicar":
        if not conectada(conf):
            db.commit()
            avisar(request, "Conecte a conta do Instagram em Configurações → Instagram para publicar. Até lá, baixe as "
                            "imagens e poste pelo celular.", "erro")
            return voltar(volta)
        try:
            api.publicar(db, post, endereco_site(request))
            avisar(request, "Carrossel publicado no Instagram.")
        except api.FalhaInstagram as e:
            avisar(request, str(e), "erro")
        db.commit()
        return voltar("/instagram")
    raise HTTPException(400, "Ação inválida")


# ---------------------------------------------------------------- fotos dos slides


@rotas.get("/instagram/carrossel/fotos/busca")
def buscar_fotos(busca: str = "", db: Session = Depends(get_db), usuario: Usuario = Depends(pode_alertas)):
    conf = configuracao(db)
    termo = busca.strip()[:80]
    if not termo:
        return {"busca": "", "fotos": []}
    try:
        return {"busca": termo, "servico": fotos.servico(conf)[0],
                "fotos": fotos.buscar_fotos(conf, termo, quantidade=18, retrato=False)}
    except fotos.FotoFalhou as e:
        return JSONResponse({"erro": str(e)}, status_code=400)


@rotas.post("/instagram/carrossel/{post_id}/foto")
def trocar_foto(post_id: int, slide: int = Form(0), acao: str = Form(...), endereco: str = Form(""),
                externo_id: str = Form(""), fotografo: str = Form(""), link: str = Form(""), servico: str = Form(""),
                arquivo: UploadFile | None = File(None), db: Session = Depends(get_db),
                usuario: Usuario = Depends(pode_alertas)):
    post = _carrossel(db, post_id)
    if post.status not in EDITAVEIS:
        return JSONResponse({"erro": "Este carrossel já foi publicado."}, status_code=409)
    c = carrosseis.conteudo(post)
    try:
        s = carrosseis.slide_do_formulario(c, slide)
    except IndexError:
        raise HTTPException(404, "Slide não encontrado") from None
    nome = s.get("nome") or c.get("destino") or ""
    try:
        if acao == "banco":
            if servico not in fotos.SERVICOS or not fotos.endereco_valido(servico, endereco):
                raise HTTPException(400, "Endereço de foto inválido")
            foto = carrosseis.baixar_foto(db, {"foto": endereco, "id": externo_id[:40], "fotografo": fotografo[:120],
                                               "link": link}, servico, nome)
            s["foto"], s["foco"] = foto.id, 50
        elif acao == "enviar":
            if arquivo is None:
                raise fotos.FotoFalhou("Escolha o arquivo da foto.")
            dados = arquivo.file.read(15 * 1024 * 1024 + 1)
            if len(dados) > 15 * 1024 * 1024:
                raise fotos.FotoFalhou("A foto passa de 15 MB. Mande uma menor.")
            foto = carrosseis.guardar_foto(db, dados, nome, "agencia")
            s["foto"], s["foco"] = foto.id, 50
        elif acao == "tirar":
            s["foto"] = None
        else:
            raise HTTPException(400, "Ação inválida")
    except fotos.FotoFalhou as e:
        db.rollback()
        return JSONResponse({"erro": str(e)}, status_code=400)
    c = carrosseis.gravar(post, c)
    db.commit()
    return {"ok": True, "versoes": _versoes(c), "foto": s.get("foto")}


# ---------------------------------------------------------------- endereço público (o Instagram baixa por ele)


@rotas.get(api.CAMINHO_ARTE + "{token}/{n}.jpg")
def slide_publico(token: str, n: int, db: Session = Depends(get_db)):
    post = db.scalar(select(PostInstagram).where(PostInstagram.token == token))
    if post is None or not (carrosseis.eh_carrossel(post) or post.modelo == "canva") or post.status == "descartado":
        raise HTTPException(404)
    dados = carrosseis.slide_publico(db, post, n)
    if not dados:
        raise HTTPException(404)
    return _jpeg(dados, cache="public, max-age=600")
