"""Instagram: artes das promoções, aprovação, agendamento, publicação e Configurações → Instagram."""
from __future__ import annotations

import io
import logging
import re
from datetime import datetime, timedelta
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import aeroportos
from ..config import settings
from ..database import get_db
from ..instagram import api, artes, carrosseis, fotos, posts
from ..instagram import carrossel as cr
from ..instagram.conf import (LEGENDA_PADRAO, VARIAVEIS_LEGENDA, VIAGENS, apagar_segredos, conectada, configuracao,
                              formatos, horarios, modelos, origens, regioes, salvar, so_reais, tipos, viagem)
from ..models import TIPOS_PROMOCAO, FotoDestino, PostInstagram, Promocao, Usuario
from ..web import Inteiro, avisar, endereco_site, exigir, render, voltar

log = logging.getLogger(__name__)
rotas = APIRouter()
pode_alertas = exigir("alertas")
pode_configurar = exigir("configurar")
ACOES_STATUS = {"salvar": "pronto", "agendar": "agendado", "publicar": "publicando"}


def _promocao(db: Session, promocao_id: int) -> Promocao:
    p = db.get(Promocao, promocao_id)
    if p is None:
        raise HTTPException(404, "Promoção não encontrada")
    return p


def _post(db: Session, post_id: int) -> PostInstagram:
    post = db.get(PostInstagram, post_id)
    if post is None:
        raise HTTPException(404, "Post não encontrado")
    return post


def _jpeg(dados: bytes, nome: str | None = None, cache: str = "private, max-age=120") -> Response:
    cabecalhos = {"Cache-Control": cache}
    if nome:
        cabecalhos["Content-Disposition"] = f'attachment; filename="{nome}"'
    return Response(dados, media_type="image/jpeg", headers=cabecalhos)


def _quando(texto: str) -> datetime | None:
    try:
        return datetime.fromisoformat((texto or "").strip())
    except ValueError:
        return None


# ---------------------------------------------------------------- página principal


@rotas.get("/instagram", response_class=HTMLResponse)
def tela(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_alertas)):
    conf = configuracao(db)
    lista = lambda *status, ordem=PostInstagram.criado_em.desc(), limite=30: db.scalars(  # noqa: E731
        select(PostInstagram).where(PostInstagram.status.in_(status)).order_by(ordem).limit(limite)).all()
    semana = datetime.now() - timedelta(days=7)
    falhas = [x for x in lista("falhou", limite=10) if x.criado_em >= semana]
    foto_por_chave = dict(db.execute(select(FotoDestino.chave, FotoDestino.id)
                                     .where(FotoDestino.escolhida.is_(True)).order_by(FotoDestino.id)).all())
    postadas = posts.ja_postadas(db)
    itens = []
    for p in posts.recentes(db, conf, dias=7, limite=24):
        d = posts.dados_da_promocao(db, p, conf, contato="")
        itens.append({"p": p, "dados": d, "postada": p.id in postadas,
                      "foto_id": foto_por_chave.get(fotos.chave_e_nome(p)[0])})
    prontos, agendados = lista("pronto"), lista("agendado", "publicando", ordem=PostInstagram.agendado_para)
    rascunhos = lista("rascunho", ordem=PostInstagram.id.desc(), limite=12)
    # carrossel: a capa sai da prévia (sempre a versão atual do texto) e o número de imagens vai no selo
    carrosseis_info = {}
    for post in [*prontos, *agendados, *falhas, *rascunhos]:
        if carrosseis.eh_carrossel(post):
            c = carrosseis.conteudo(post)
            carrosseis_info[post.id] = {"capa": f"/instagram/carrossel/{post.id}/slide/0.jpg?v={cr.versao(c, 0)}",
                                        "imagens": len(cr.slides(c))}
    from ..instagram import canva

    canva_conf = canva.configuracao(db)
    canva_slides = {p.id: len(canva.slides(db, p)) for p in [*prontos, *agendados, *falhas] if canva.eh_do_canva(p)}
    return render(request, "instagram.html", usuario, conf=conf, conectada=conectada(conf),
                  canva_conectado=canva.conectado(canva_conf), canva_slides=canva_slides,
                  canva_ligados={p.id for p in prontos if canva.design_do_post(p)},
                  canva_versoes={p.id: canva.versao(p) for p in prontos if canva.versao(p)},
                  prontos=prontos, agendados=agendados, rascunhos=rascunhos, carrosseis=carrosseis_info,
                  falhas=falhas, publicados=lista("publicado", ordem=PostInstagram.publicado_em.desc(), limite=12),
                  itens=itens, status=posts.STATUS, nomes_modelos=artes.MODELOS, nomes_formatos=artes.NOMES_FORMATOS,
                  horarios=horarios(conf.get("horarios", "")), agendador=settings.coleta_automatica,
                  tipos_promocao=TIPOS_PROMOCAO, filtros=posts.resumo_filtros(conf))


# ---------------------------------------------------------------- criar a arte de uma promoção


@rotas.get("/instagram/promocao/{promocao_id}", response_class=HTMLResponse)
def tela_criar(request: Request, promocao_id: int, formato: str = "feed", db: Session = Depends(get_db),
               usuario: Usuario = Depends(pode_alertas)):
    p = _promocao(db, promocao_id)
    conf = configuracao(db)
    formato = formato if formato in artes.FORMATOS else "feed"
    foto = fotos.foto_da_promocao(db, p, conf)  # busca no banco de fotos antes das prévias (uma vez só)
    db.commit()
    d = posts.dados_da_promocao(db, p, conf)
    chave, nome, busca = fotos.chave_e_nome(p)
    return render(request, "instagram_criar.html", usuario, p=p, conf=conf, conectada=conectada(conf), foto=foto,
                  legenda=posts.legenda(p, d, conf, foto), dados=d, formato=formato, nomes_modelos=artes.MODELOS,
                  modelos_ligados=modelos(conf), nomes_formatos=artes.NOMES_FORMATOS, lugar=nome, busca=busca,
                  guardadas=fotos.guardadas(db, chave) if chave else [], banco=fotos.nome_bancos(conf), chave_foto=chave,
                  servico_fotos=fotos.servico(conf)[0], bancos_nomes=fotos.SERVICOS,
                  pagina="instagram", posts_da_promocao=db.scalars(select(PostInstagram).where(
                      PostInstagram.promocao_id == p.id).order_by(PostInstagram.id.desc())).all(),
                  status=posts.STATUS, tipo_nome=TIPOS_PROMOCAO.get(p.tipo or "", "Promoção"),
                  agora=(datetime.now() + timedelta(hours=1)).replace(minute=0).strftime("%Y-%m-%dT%H:%M"))


@rotas.get("/instagram/previa/{promocao_id}.jpg")
def previa(promocao_id: int, modelo: str = "destaque", formato: str = "feed", db: Session = Depends(get_db),
           usuario: Usuario = Depends(pode_alertas)):
    p = _promocao(db, promocao_id)
    return _jpeg(posts.previa(db, p, modelo, formato, buscar_foto=False))


@rotas.post("/instagram/promocao/{promocao_id}")
def criar(request: Request, promocao_id: int, acao: str = Form("salvar"), modelo: str = Form("destaque"),
          formato: str = Form("feed"), legenda: str = Form(""), quando: str = Form(""),
          db: Session = Depends(get_db), usuario: Usuario = Depends(pode_alertas)):
    p = _promocao(db, promocao_id)
    conf = configuracao(db)
    if acao == "baixar":
        return _jpeg(posts.previa(db, p, modelo, formato), f"instagram-{p.id}-{modelo}-{formato}.jpg", cache="no-store")
    if acao not in ACOES_STATUS:
        raise HTTPException(400, "Ação inválida")
    agendado = None
    if acao == "agendar":
        agendado = _quando(quando)
        if not agendado or agendado <= datetime.now():
            avisar(request, "Escolha um dia e horário no futuro para agendar.", "erro")
            return voltar(f"/instagram/promocao/{p.id}?formato={formato}")
    if acao in ("agendar", "publicar") and not conectada(conf):
        avisar(request, "Conecte a conta do Instagram em Configurações → Instagram para publicar. A arte ficou salva "
                        "em Prontos para aprovar.", "erro")
        acao = "salvar"
    post = posts.criar_post(db, p, modelo, formato, usuario.nome, conf, texto_legenda=legenda,
                            status=ACOES_STATUS[acao], agendado_para=agendado)
    db.commit()
    if acao == "publicar":
        try:
            api.publicar(db, post, endereco_site(request))
            avisar(request, "Publicado no Instagram.")
        except api.FalhaInstagram as e:
            avisar(request, str(e), "erro")
        db.commit()
    elif acao == "agendar":
        avisar(request, f"Agendado para {agendado:%d/%m às %H:%M}.")
    else:
        avisar(request, "Arte salva em Prontos para aprovar.")
    return voltar("/instagram")


# ---------------------------------------------------------------- foto do destino


@rotas.get("/instagram/promocao/{promocao_id}/fotos")
def opcoes_de_foto(promocao_id: int, busca: str = "", db: Session = Depends(get_db),
                   usuario: Usuario = Depends(pode_alertas)):
    p = _promocao(db, promocao_id)
    conf = configuracao(db)
    termo = (busca or fotos.chave_e_nome(p)[2]).strip()[:80]
    try:
        nome = fotos.servico(conf)[0]
        return {"busca": termo, "servico": nome, "fotos": fotos.buscar_fotos(conf, termo, quantidade=15)}
    except fotos.FotoFalhou as e:
        return JSONResponse({"erro": str(e)}, status_code=400)


@rotas.post("/instagram/promocao/{promocao_id}/foto")
def trocar_foto(request: Request, promocao_id: int, acao: str = Form(...), foto_id: int = Form(0),
                endereco: str = Form(""), externo_id: str = Form(""), fotografo: str = Form(""),
                link: str = Form(""), servico: str = Form("pexels"), arquivo: UploadFile | None = File(None),
                formato: str = Form("feed"),
                db: Session = Depends(get_db), usuario: Usuario = Depends(pode_alertas)):
    p = _promocao(db, promocao_id)
    chave, nome, _ = fotos.chave_e_nome(p)
    volta = voltar(f"/instagram/promocao/{p.id}?formato={formato}")
    if not chave:
        avisar(request, "A promoção não diz o destino: sem lugar, não dá para guardar a foto.", "erro")
        return volta
    try:
        if acao in ("banco", "pexels"):
            if servico not in fotos.SERVICOS or not fotos.endereco_valido(servico, endereco):
                raise HTTPException(400, "Endereço de foto inválido")
            fotos.baixar(db, chave, nome, {"foto": endereco, "id": externo_id[:40], "fotografo": fotografo[:120],
                                           "link": link}, servico)
        elif acao == "enviar":
            if arquivo is None:
                raise fotos.FotoFalhou("Escolha o arquivo da foto.")
            dados = arquivo.file.read(15 * 1024 * 1024 + 1)
            if len(dados) > 15 * 1024 * 1024:
                raise fotos.FotoFalhou("A foto passa de 15 MB. Mande uma menor.")
            fotos.guardar(db, chave, nome, dados, fonte="agencia", credito=None)
        elif acao == "guardada":
            foto = db.get(FotoDestino, foto_id)
            if foto is None or foto.chave != chave:
                raise HTTPException(404, "Foto não encontrada")
            fotos.escolher_guardada(db, foto_id)
        else:
            raise HTTPException(400, "Ação inválida")
    except fotos.FotoFalhou as e:
        db.rollback()
        avisar(request, str(e), "erro")
        return volta
    db.commit()
    avisar(request, f"Foto de {nome} trocada. Vale para as próximas artes deste destino.")
    return volta


# ---------------------------------------------------------------- pré-seleção de fotos por destino


@rotas.get("/instagram/fotos", response_class=HTMLResponse)
def tela_fotos(request: Request, q: str = "", db: Session = Depends(get_db), usuario: Usuario = Depends(pode_alertas)):
    """Os destinos das promoções (dentro dos filtros) e as fotos pré-selecionadas de cada um."""
    conf = configuracao(db)
    destinos = posts.destinos_para_fotos(db, conf)
    termo = aeroportos.sem_acento(q.strip())
    if termo:
        destinos = [d for d in destinos if termo in aeroportos.sem_acento(d["nome"])]
    return render(request, "instagram_fotos.html", usuario, destinos=destinos, q=q, banco=fotos.nome_bancos(conf),
                  filtros=posts.resumo_filtros(conf), pagina="instagram",
                  cidades=sorted({aeroportos.nome_curto(c) for c in aeroportos.AEROPORTOS}, key=aeroportos.sem_acento),
                  sem_pre=sum(1 for d in destinos if d["promocoes"] and not d["pre"]))


def _destino_das_fotos(db: Session, chave: str, lugar: str = "") -> tuple[str, str, str]:
    """(chave, nome, busca) do destino pedido: pela chave de um destino já listado ou pelo nome digitado."""
    chave = (chave or "").strip()[:80]
    if chave and chave != "carrossel":
        if chave.startswith("lugar:") or chave.upper() in aeroportos.AEROPORTOS:
            chave = chave if chave.startswith("lugar:") else chave.upper()
            return (chave, *fotos.lugar_da_chave(db, chave))
    return fotos.chave_do_lugar(lugar)


@rotas.get("/instagram/fotos/destino", response_class=HTMLResponse)
def tela_fotos_destino(request: Request, chave: str = "", lugar: str = "", db: Session = Depends(get_db),
                       usuario: Usuario = Depends(pode_alertas)):
    chave, nome, busca = _destino_das_fotos(db, chave, lugar)
    if not chave:
        avisar(request, "Escreva o nome do destino (a cidade ou o lugar).", "erro")
        return voltar("/instagram/fotos")
    conf = configuracao(db)
    pre = fotos.pre_selecionadas(db, chave)
    ids_pre = {f.id for f in pre}
    return render(request, "instagram_fotos_destino.html", usuario, chave=chave, lugar=nome, busca=busca, pre=pre,
                  principal=fotos.escolhida(db, chave), outras=[f for f in fotos.guardadas(db, chave) if f.id not in ids_pre],
                  banco=fotos.nome_bancos(conf), servico_fotos=fotos.servico(conf)[0], bancos_nomes=fotos.SERVICOS,
                  pagina="instagram")


@rotas.get("/instagram/fotos/buscar")
def buscar_fotos_do_destino(busca: str = "", banco: str = "", db: Session = Depends(get_db),
                            usuario: Usuario = Depends(pode_alertas)):
    """Busca nos bancos ligados; com `banco`, só nele (o modal de cada cartão em Configurações → Instagram)."""
    conf = configuracao(db)
    termo = busca.strip()[:80]
    if not termo:
        return JSONResponse({"erro": "Escreva o que buscar."}, status_code=400)
    try:
        if banco:
            return {"busca": termo, "servico": banco, "fotos": fotos.buscar_no_banco(conf, banco, termo, quantidade=18)}
        return {"busca": termo, "servico": fotos.servico(conf)[0], "fotos": fotos.buscar_fotos(conf, termo, quantidade=18)}
    except fotos.FotoFalhou as e:
        return JSONResponse({"erro": str(e)}, status_code=400)


def _pre_json(db: Session, chave: str, nome: str, busca: str) -> dict:
    """A pré-seleção de um destino, para o modal de pré-seleção (Configurações → Instagram)."""
    return {"chave": chave, "nome": nome, "busca": busca, "max": fotos.MAX_PRE, "fotos": [
        {"id": f.id, "mini": f"/instagram/foto/{f.id}.jpg?mini=1", "banco": fotos.SERVICOS.get(f.fonte, "Foto da agência"),
         "credito": f.credito or "", "principal": bool(f.escolhida)} for f in fotos.pre_selecionadas(db, chave)]}


@rotas.get("/instagram/fotos/pre")
def ver_pre_selecao(chave: str = "", lugar: str = "", db: Session = Depends(get_db),
                    usuario: Usuario = Depends(pode_alertas)):
    chave, nome, busca = _destino_das_fotos(db, chave, lugar)
    if not chave:
        return JSONResponse({"erro": "Escreva o destino (a cidade ou o lugar)."}, status_code=400)
    return _pre_json(db, chave, nome, busca)


@rotas.post("/instagram/fotos/pre")
def incluir_na_pre_selecao(chave: str = Form(""), banco: str = Form(""), foto: list[str] = Form([]),
                           id: list[str] = Form([]), fotografo: list[str] = Form([]), link: list[str] = Form([]),
                           db: Session = Depends(get_db), usuario: Usuario = Depends(pode_alertas)):
    """Inclui na pré-seleção do destino as fotos escolhidas no modal (até completar 5). Cada foto chega como
    `foto` (endereço), `id`, `fotografo` e `link`, na mesma ordem; `banco` é o banco da busca. A tela manda uma foto
    por pedido. A rota não é async: baixar e reduzir a foto bloqueia, e assim roda à parte sem travar o servidor
    (antes travava todas as páginas enquanto baixava, e o servidor chegou a reiniciar)."""
    chave, nome, busca = _destino_das_fotos(db, chave)
    if not chave:
        return JSONResponse({"erro": "Destino inválido."}, status_code=400)
    if banco not in fotos.SERVICOS:
        return JSONResponse({"erro": "Banco de fotos desconhecido."}, status_code=400)
    enderecos, ids, autores, links = foto, id, fotografo, link
    if not enderecos:
        return JSONResponse({"erro": "Escolha ao menos uma foto."}, status_code=400)
    vagas = fotos.MAX_PRE - len(fotos.pre_selecionadas(db, chave))
    if len(enderecos) > vagas:
        return JSONResponse({"erro": f"{nome} já tem {fotos.MAX_PRE - vagas} de {fotos.MAX_PRE} fotos: escolha no máximo "
                                     f"{max(vagas, 0)}."}, status_code=400)
    incluidas, erros = 0, []
    for i, endereco in enumerate(enderecos):
        endereco = str(endereco)
        if not fotos.endereco_valido(banco, endereco):
            erros.append("Endereço de foto inválido.")
            continue
        pega = lambda lista: str(lista[i]) if i < len(lista) else ""   # noqa: E731
        try:
            fotos.baixar(db, chave, nome, {"foto": endereco, "id": pega(ids)[:40], "fotografo": pega(autores)[:120],
                                           "link": pega(links)}, banco, pre=True)
            incluidas += 1
        except fotos.FotoFalhou as e:
            erros.append(str(e))
    db.commit()
    saida = _pre_json(db, chave, nome, busca)
    saida.update(incluidas=incluidas, erros=erros)
    return saida


@rotas.post("/instagram/fotos/pre/tirar")
def tirar_da_pre_selecao(chave: str = Form(""), foto_id: int = Form(0), db: Session = Depends(get_db),
                         usuario: Usuario = Depends(pode_alertas)):
    chave, nome, busca = _destino_das_fotos(db, chave)
    foto = db.get(FotoDestino, foto_id)
    if not chave or foto is None or foto.chave != chave:
        return JSONResponse({"erro": "Foto não encontrada."}, status_code=404)
    fotos.tirar_da_pre(db, foto)
    db.commit()
    return _pre_json(db, chave, nome, busca)


@rotas.post("/instagram/fotos/destino")
def mexer_nas_fotos_do_destino(
        request: Request, chave: str = Form(...), acao: str = Form(...), foto_id: int = Form(0),
        endereco: str = Form(""), externo_id: str = Form(""), fotografo: str = Form(""), link: str = Form(""),
        servico: str = Form("pixabay"), arquivos: list[UploadFile] = File([]),
        db: Session = Depends(get_db), usuario: Usuario = Depends(pode_alertas)):
    chave, nome, _ = _destino_das_fotos(db, chave)
    if not chave:
        raise HTTPException(400, "Destino inválido")
    volta = voltar("/instagram/fotos/destino?chave=" + quote(chave))
    try:
        if acao == "banco":
            if servico not in fotos.SERVICOS or not fotos.endereco_valido(servico, endereco):
                raise HTTPException(400, "Endereço de foto inválido")
            fotos.baixar(db, chave, nome, {"foto": endereco, "id": externo_id[:40], "fotografo": fotografo[:120],
                                           "link": link}, servico, pre=True)
            avisar(request, f"Foto incluída na pré-seleção de {nome}.")
        elif acao == "enviar":
            enviados = [a for a in arquivos if a and a.filename][:10]
            if not enviados:
                raise fotos.FotoFalhou("Escolha o arquivo da foto.")
            for arquivo in enviados:
                dados = arquivo.file.read(15 * 1024 * 1024 + 1)
                if len(dados) > 15 * 1024 * 1024:
                    raise fotos.FotoFalhou(f"A foto {arquivo.filename} passa de 15 MB. Mande uma menor.")
                fotos.guardar(db, chave, nome, dados, fonte="agencia", credito=None, pre=True)
            avisar(request, f"{len(enviados)} foto(s) incluída(s) na pré-seleção de {nome}.")
        elif acao in ("principal", "tirar", "incluir"):
            foto = db.get(FotoDestino, foto_id)
            if foto is None or foto.chave != chave:
                raise HTTPException(404, "Foto não encontrada")
            if acao == "principal":
                fotos.tornar_principal(db, foto)
                avisar(request, f"Esta passa a ser a foto principal de {nome}.")
            elif acao == "tirar":
                fotos.tirar_da_pre(db, foto)
                avisar(request, "Foto tirada da pré-seleção (continua guardada, mais abaixo).")
            else:
                fotos.incluir_na_pre(db, foto)
                avisar(request, f"Foto incluída na pré-seleção de {nome}.")
        else:
            raise HTTPException(400, "Ação inválida")
    except fotos.FotoFalhou as e:
        db.rollback()
        avisar(request, str(e), "erro")
        return volta
    db.commit()
    return volta


_miniaturas: dict[int, bytes] = {}


@rotas.get("/instagram/foto/{foto_id}.jpg")
def ver_foto(foto_id: int, mini: Inteiro = 0, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_alertas)):
    """A foto guardada do destino (mini=1: 520 px, para as listas)."""
    if mini and foto_id in _miniaturas:
        return _jpeg(_miniaturas[foto_id], cache="private, max-age=86400")
    foto = db.get(FotoDestino, foto_id)
    if foto is None:
        raise HTTPException(404)
    if not mini:
        return _jpeg(foto.dados, cache="private, max-age=86400")
    img = fotos.abrir(foto)
    if img is None:
        raise HTTPException(404)
    img = img.convert("RGB")
    img.thumbnail((520, 520))
    saida = io.BytesIO()
    img.save(saida, "JPEG", quality=80, optimize=True)
    if len(_miniaturas) > 200:
        _miniaturas.clear()
    _miniaturas[foto_id] = saida.getvalue()
    return _jpeg(_miniaturas[foto_id], cache="private, max-age=86400")


# ---------------------------------------------------------------- posts guardados


@rotas.get("/instagram/post/{post_id}.jpg")
def ver_post(post_id: int, baixar: Inteiro = 0, db: Session = Depends(get_db),
             usuario: Usuario = Depends(pode_alertas)):
    post = _post(db, post_id)
    if not post.imagem:
        raise HTTPException(404, "A imagem deste post não está mais guardada")
    return _jpeg(post.imagem, f"instagram-post-{post.id}.jpg" if baixar else None)


@rotas.post("/instagram/post/{post_id}")
def mexer_no_post(request: Request, post_id: int, acao: str = Form(...), legenda: str | None = Form(None),
                  quando: str = Form(""), db: Session = Depends(get_db), usuario: Usuario = Depends(pode_alertas)):
    post = _post(db, post_id)
    if legenda is not None and post.status in ("pronto", "agendado", "falhou"):
        post.legenda = legenda.replace("\r\n", "\n").strip()[:2200]
    if acao == "publicar":
        try:
            api.publicar(db, post, endereco_site(request))
            avisar(request, "Publicado no Instagram.")
        except api.FalhaInstagram as e:
            avisar(request, str(e), "erro")
    elif acao == "agendar":
        quando_dt = _quando(quando)
        if not quando_dt or quando_dt <= datetime.now():
            avisar(request, "Escolha um dia e horário no futuro para agendar.", "erro")
        elif not conectada(configuracao(db)):
            avisar(request, "Conecte a conta do Instagram em Configurações → Instagram para agendar.", "erro")
        else:
            post.status, post.agendado_para, post.erro = "agendado", quando_dt, None
            avisar(request, f"Agendado para {quando_dt:%d/%m às %H:%M}.")
    elif acao == "descartar":
        if post.status != "publicado":
            post.status, post.agendado_para = "descartado", None
            avisar(request, "Post descartado.")
    elif acao == "voltar":  # agendado → volta para aprovação
        if post.status == "agendado":
            post.status, post.agendado_para = "pronto", None
    elif acao == "legenda":
        avisar(request, "Legenda salva.")
    else:
        raise HTTPException(400, "Ação inválida")
    db.commit()
    return voltar("/instagram")


@rotas.get(api.CAMINHO_ARTE + "{token}.jpg")
def arte_publica(token: str, db: Session = Depends(get_db)):
    """A imagem que o Instagram baixa para publicar: sem login, pelo código impossível de adivinhar."""
    post = db.scalar(select(PostInstagram).where(PostInstagram.token == token))
    if post is None or not post.imagem or post.status == "descartado":
        raise HTTPException(404)
    return _jpeg(post.imagem, cache="public, max-age=600")


# ---------------------------------------------------------------- Configurações → Instagram


def _cidades_para_escolher(db: Session, conf: dict) -> list[dict]:
    """As opções de "Saindo de": as escolhidas primeiro e, depois, as cidades das promoções recentes."""
    escolhidas = origens(conf)
    contagem = dict(posts.cidades_de_saida(db))
    lista = escolhidas + [c for c in contagem if c not in escolhidas]
    return [{"codigo": c, "nome": aeroportos.nome_curto(c), "quantas": contagem.get(c, 0), "ligada": c in escolhidas}
            for c in lista]


@rotas.get("/configuracoes/instagram", response_class=HTMLResponse)
def tela_config(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_configurar)):
    conf = configuracao(db)
    from ..instagram import canva

    canva_conf = canva.configuracao(db)
    return render(request, "instagram_config.html", usuario, conf=conf, conectada=conectada(conf),
                  canva_conf=canva_conf, canva_conectado=canva.conectado(canva_conf),
                  canva_retorno=canva.endereco_de_retorno(endereco_site(request)), canva_escopos=canva.ESCOPOS.split(),
                  cidades=_cidades_para_escolher(db, conf), nomes_regioes=aeroportos.REGIOES,
                  regioes_ligadas=regioes(conf), so_reais=so_reais(conf), filtros=posts.resumo_filtros(conf),
                  viagens=VIAGENS, viagem_ligada=viagem(conf),
                  passam=len(posts.recentes(db, conf, dias=7, limite=200)),
                  tem_token=bool(conf.get("token")), tem_pexels=bool(conf.get("pexels")),
                  tem_pixabay=bool(conf.get("pixabay")), tem_unsplash=bool(conf.get("unsplash")),
                  banco=fotos.nome_bancos(conf), bancos_fotos=fotos.cartoes(conf), max_pre=fotos.MAX_PRE,
                  destinos_fotos=posts.destinos_para_fotos(db, conf)[:24],
                  todas_cidades=sorted({aeroportos.nome_curto(c) for c in aeroportos.AEROPORTOS}, key=aeroportos.sem_acento),
                  nomes_modelos=artes.MODELOS, modelos_ligados=modelos(conf), formatos_ligados=formatos(conf),
                  tipos_ligados=tipos(conf), tipos_promocao=TIPOS_PROMOCAO, variaveis=VARIAVEIS_LEGENDA,
                  legenda_padrao=LEGENDA_PADRAO, site=endereco_site(request), site_definido=bool(settings.site_url),
                  agendador=settings.coleta_automatica, pagina="configuracoes")


@rotas.post("/configuracoes/instagram")
def salvar_config(request: Request, acao: str = Form("salvar"), token: str = Form(""), pexels: str = Form(""),
                  pixabay: str = Form(""), unsplash: str = Form(""), wikimedia: str = Form(""),
                  openverse: str = Form(""), usar_pixabay: str = Form(""), usar_pexels: str = Form(""),
                  usar_unsplash: str = Form(""), bancos_enviados: str = Form(""),
                  automatico: str = Form(""), aprovar: str = Form(""), horarios_texto: str = Form("", alias="horarios"),
                  max_por_dia: str = Form("3"), formato: list[str] = Form([]), modelo: list[str] = Form([]),
                  tipo: list[str] = Form([]), legenda: str = Form(""), legenda_padrao: str = Form(""),
                  hashtags: str = Form(""), chamada: str = Form(""), creditar_foto: str = Form(""),
                  origem: list[str] = Form([]), origem_outra: str = Form(""), regiao: list[str] = Form([]),
                  preco_reais: str = Form(""), viagem_escolhida: str = Form("", alias="viagem"),
                  db: Session = Depends(get_db), usuario: Usuario = Depends(pode_configurar)):
    if acao == "conectar":
        try:
            dados = api.conectar(db, token)
            db.commit()
            avisar(request, f"Conta @{dados.get('username') or ''} conectada.")
        except api.FalhaInstagram as e:
            db.rollback()
            avisar(request, str(e), "erro")
        return voltar("/configuracoes/instagram")
    if acao == "desconectar":
        apagar_segredos(db)
        db.commit()
        avisar(request, "Conta do Instagram desconectada e automático desligado.")
        return voltar("/configuracoes/instagram")
    if acao in ("testar_fotos", "testar_pexels"):
        conf = configuracao(db)
        bancos = fotos.ligados(conf)
        if not bancos:
            avisar(request, "Ligue um banco de fotos e salve antes de testar.", "erro")
        for nome_servico, chave_api in bancos:   # testa cada banco ligado
            nome = fotos.SERVICOS[nome_servico]
            try:
                achadas = fotos._buscar_num(nome_servico, chave_api, "Lisboa", 3, None, True)
                avisar(request, f"{nome}: funcionando." if achadas else f"{nome}: responde, mas a busca não achou fotos.")
            except fotos.FotoFalhou as e:
                avisar(request, f"{nome}: {e}", "erro")
        return voltar("/configuracoes/instagram")
    if acao == "salvar_filtros":
        return _salvar_filtros(request, db, tipo, origem, origem_outra, regiao, preco_reais, viagem_escolhida)
    if acao in ("salvar_fotos", "salvar_pexels"):
        salvar(db, {"pixabay": pixabay, "pexels": pexels, "unsplash": unsplash, "wikimedia": "1" if wikimedia else "0",
                    "openverse": "1" if openverse else "0", "creditar_foto": "1" if creditar_foto else "0"})
        if bancos_enviados:   # os cartões de liga/desliga vieram no formulário: desmarcado = desligado
            salvar(db, {"usar_pixabay": "1" if usar_pixabay else "0", "usar_pexels": "1" if usar_pexels else "0",
                        "usar_unsplash": "1" if usar_unsplash else "0"})
        if acao == "salvar_fotos":
            avisar(request, f"Bancos de fotos: {fotos.nome_bancos(configuracao(db)) or 'nenhum ligado'}.")
            return voltar("/configuracoes/instagram")
    else:
        salvar(db, {
            "automatico": "1" if automatico and conectada(configuracao(db)) else "0", "aprovar": "1" if aprovar else "0",
            "horarios": horarios_texto, "max_por_dia": max_por_dia,
            "formatos": ",".join(f for f in ("feed", "story") if f in formato) or "feed",
            "modelos": ",".join(m for m in artes.MODELOS if m in modelo),
            "legenda": LEGENDA_PADRAO if legenda_padrao else legenda, "hashtags": hashtags, "chamada": chamada[:40],
        })
    db.commit()
    avisar(request, "Configuração do Instagram salva.")
    return voltar("/configuracoes/instagram")


def _salvar_filtros(request: Request, db: Session, tipo: list[str], origem: list[str], origem_outra: str,
                    regiao: list[str], preco_reais: str, viagem_escolhida: str = ""):
    """Quais promoções vão para o Instagram (o automático e a lista de Alertas → Instagram)."""
    cidades, desconhecidas = list(origem), []
    for nome in re.split(r"[,;\n]+", origem_outra or ""):
        if nome.strip():
            codigo = aeroportos.resolver(nome)
            if codigo:
                cidades.append(codigo)
            else:
                desconhecidas.append(nome.strip()[:40])
    salvar(db, {"tipos": ",".join(t for t in TIPOS_PROMOCAO if t in tipo) or "passagem", "origens": ",".join(cidades),
                "regioes": ",".join(regiao), "so_reais": "1" if preco_reais else "0",
                "viagem": viagem_escolhida or "todas"})
    db.commit()
    if desconhecidas:
        avisar(request, f"Não achei a cidade: {', '.join(desconhecidas)}. Use o nome da cidade ou o código do aeroporto "
                        "(ex.: Fortaleza ou FOR). O resto foi salvo.", "erro")
    else:
        avisar(request, "Filtros do Instagram salvos.")
    return voltar("/configuracoes/instagram#filtros")
