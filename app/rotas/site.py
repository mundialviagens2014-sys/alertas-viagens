"""Site da agência: o painel do mundialviagens.com dentro do MVO (viagens, "Em destaque", cadastro por foto ou
planilha, login do site e chave do Google AI do painel). Grava direto no Firestore do site (app/site_admin.py)."""
import logging
import threading

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, Response
from sqlalchemy.orm import Session

from .. import site_admin as site
from ..config import settings
from ..database import get_db
from ..models import Promocao, Usuario
from ..web import avisar, exigir, render, voltar

log = logging.getLogger(__name__)
rotas = APIRouter()
pode_site = exigir("configurar")


def _sincronizar_mvo() -> None:
    """Depois de mexer no site, a lista de promoções do MVO (fonte "site") se atualiza sozinha em segundo plano."""
    if not settings.site_firebase_projeto:
        return

    def rodar():
        from .. import coleta
        try:
            coleta.executar("site")
        except Exception:   # noqa: BLE001 - só uma atualização a mais; a coleta agendada cobre se falhar
            log.exception("Site: falha ao atualizar a lista do MVO")

    threading.Thread(target=rodar, daemon=True).start()


def _json_erro(texto: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"ok": False, "erro": texto}, status_code=status)


async def _corpo(request: Request) -> dict:
    try:
        dados = await request.json()
    except ValueError:
        return {}
    return dados if isinstance(dados, dict) else {}


# ---------------------------------------------------------------- viagens


@rotas.get("/site", response_class=HTMLResponse)
def viagens(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_site)):
    lista, erro = [], None
    try:
        lista = site.viagens(db)
    except site.SiteErro as e:
        erro = str(e)
    filtro = request.query_params.get("ver", "no_site")
    mostradas = [p for p in lista if filtro == "todas" or (p["ativa"] if filtro == "no_site" else not p["ativa"])]
    return render(request, "site/viagens.html", usuario, pagina="site", lista=mostradas, numeros=site.numeros(lista),
                  total=len(lista), filtro=filtro, erro=erro, login_ok=site.configurado(db),
                  site_url=settings.site_agencia_url.rstrip("/"))


def _editor(request: Request, db: Session, usuario: Usuario, viagem: dict, doc_id: str | None, origem: str = ""):
    return render(request, "site/viagem.html", usuario, pagina="site", viagem=viagem,
                  doc_id=doc_id, titulo=viagem.get("lugar") or "", origem=origem, categorias=site.CATEGORIAS,
                  login_ok=site.configurado(db), hoje=site.hoje())


@rotas.get("/site/viagens/nova", response_class=HTMLResponse)
def nova_viagem(request: Request, promocao: str = "", db: Session = Depends(get_db),
                usuario: Usuario = Depends(pode_site)):
    viagem, origem = {"categoria": "promocao", "fotos": [], "blocos": []}, ""
    if promocao.strip().isdigit():
        p = db.get(Promocao, int(promocao))
        if p:
            viagem = site.de_promocao(p)
            origem = f"Preenchido com a promoção nº {p.id} do MVO ({p.fonte_detalhe or p.fonte}). Confira antes de publicar."
            try:
                if p.imagem and p.imagem.dados:
                    viagem["fotos"] = [site.reduzir(p.imagem.dados)]
                elif p.tipo == "passagem":
                    from .. import imagem_promocao
                    viagem["fotos"] = [site.reduzir(imagem_promocao.gerar(p))]   # a arte do MVO vira a foto
            except Exception:   # noqa: BLE001 - sem foto, a pessoa escolhe uma
                log.exception("Site: não consegui preparar a foto da promoção %s", p.id)
    return _editor(request, db, usuario, viagem, None, origem)


@rotas.get("/site/viagens/{doc_id}/editar", response_class=HTMLResponse)
def editar_viagem(doc_id: str, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_site)):
    try:
        viagem = site.obter(db, "promocoes", doc_id)
    except site.SiteErro as e:
        avisar(request, str(e), "erro")
        return voltar("/site")
    return _editor(request, db, usuario, viagem, doc_id)


@rotas.post("/site/viagens/salvar")
async def salvar_viagem(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_site)):
    corpo = await _corpo(request)
    doc_id = corpo.get("id") or None
    try:
        novo = site.salvar_viagem(db, corpo.get("dados") or {}, doc_id)
    except site.SiteErro as e:
        return _json_erro(str(e))
    site.esquecer_foto("promocoes", novo)
    log.info("Site: %s salvou a viagem %s", usuario.nome, novo)
    _sincronizar_mvo()
    return {"ok": True, "id": novo, "link": site.link_viagem(novo), "editada": bool(doc_id)}


@rotas.post("/site/viagens/{doc_id}/remover")
def remover_viagem(doc_id: str, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_site)):
    try:
        site.apagar(db, "promocoes", doc_id)
        site.esquecer_foto("promocoes", doc_id)
        avisar(request, "Viagem removida do site.")
        log.info("Site: %s removeu a viagem %s", usuario.nome, doc_id)
        _sincronizar_mvo()
    except site.SiteErro as e:
        avisar(request, str(e), "erro")
    return voltar("/site")


@rotas.post("/site/viagens/{doc_id}/destaque")
def destacar_viagem(doc_id: str, request: Request, destaque: str = Form(""), db: Session = Depends(get_db),
                    usuario: Usuario = Depends(pode_site)):
    try:
        site.atualizar(db, "promocoes", doc_id, {"destaque": destaque == "1"})
        avisar(request, "Viagem destacada (aparece primeiro, em largura total)." if destaque == "1" else "Destaque tirado.")
    except site.SiteErro as e:
        avisar(request, str(e), "erro")
    return voltar("/site")


@rotas.get("/site/foto/{colecao}/{doc_id}")
def foto(colecao: str, doc_id: str, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_site)):
    if colecao not in ("promocoes", "destaques"):
        return Response(status_code=404)
    try:
        img = site.foto(db, colecao, doc_id)
    except site.SiteErro:
        img = None
    if not img:
        return Response(status_code=404)
    return Response(img[0], media_type=img[1], headers={"Cache-Control": "private, max-age=600"})


@rotas.post("/site/ia/texto")
async def escrever_texto(request: Request, usuario: Usuario = Depends(pode_site)):
    corpo = await _corpo(request)
    try:
        return {"ok": True, **site.escrever_texto(corpo.get("dados") or {})}
    except site.SiteErro as e:
        return _json_erro(str(e))


# ---------------------------------------------------------------- bancos de fotos (os mesmos do Instagram)


def _sem_credito(f: dict) -> bool:
    """A página do site não mostra o autor da foto: só entram fotos que dispensam crédito."""
    if f.get("servico") in ("pixabay", "pexels"):
        return True
    return f.get("servico") in ("wikimedia", "openverse") and "BY" not in (f.get("licenca") or "").upper()


@rotas.get("/site/fotos/busca")
def buscar_fotos(busca: str = "", db: Session = Depends(get_db), usuario: Usuario = Depends(pode_site)):
    from ..instagram import fotos
    from ..instagram.conf import configuracao
    termo = busca.strip()[:80]
    if not termo:
        return {"fotos": []}
    conf = configuracao(db)
    try:
        achadas = [f for f in fotos.buscar_fotos(conf, termo, quantidade=18, retrato=False) if _sem_credito(f)]
    except fotos.FotoFalhou as e:
        return _json_erro(str(e))
    return {"fotos": achadas, "bancos": fotos.nome_bancos(conf), "nomes": fotos.SERVICOS}


@rotas.post("/site/fotos/baixar")
async def baixar_foto(request: Request, usuario: Usuario = Depends(pode_site)):
    from ..instagram import fotos
    corpo = await _corpo(request)
    servico, endereco = corpo.get("servico") or "", corpo.get("foto") or ""
    if servico not in fotos.SERVICOS or not fotos.endereco_valido(servico, endereco):
        return _json_erro("Endereço de foto inválido.")
    import httpx
    try:
        with httpx.Client(timeout=fotos.TIMEOUT, follow_redirects=True, headers={"User-Agent": fotos.AGENTE}) as c:
            r = c.get(endereco)
        if r.status_code != 200:
            return _json_erro(f"O banco de fotos não entregou a foto ({r.status_code}).")
        return {"ok": True, "imagem": site.reduzir(r.content)}
    except (httpx.HTTPError, site.SiteErro) as e:
        return _json_erro(f"Não consegui baixar a foto: {e}")


# ---------------------------------------------------------------- por foto ou planilha


@rotas.get("/site/importar", response_class=HTMLResponse)
def importar(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_site)):
    from .. import ia
    return render(request, "site/importar.html", usuario, pagina="site", login_ok=site.configurado(db),
                  ia_ok=ia.configurada(), categorias=site.CATEGORIAS)


@rotas.post("/site/importar/ler")
async def importar_ler(arquivo: UploadFile = File(...), usuario: Usuario = Depends(pode_site)):
    nome = arquivo.filename or "arquivo"
    conteudo = await arquivo.read()
    if len(conteudo) > 15 * 1024 * 1024:
        return _json_erro(f"{nome}: arquivo grande demais (máximo 15 MB).")
    try:
        if (arquivo.content_type or "").startswith("image/"):
            from starlette.concurrency import run_in_threadpool
            itens = await run_in_threadpool(site.ler_arte, conteudo, arquivo.content_type)
            return {"ok": True, "itens": itens, "faltam": []}
        itens, faltam = site.ler_planilha(nome, conteudo)
        return {"ok": True, "itens": itens, "faltam": faltam}
    except site.SiteErro as e:
        return _json_erro(f"{nome}: {e}" if not str(e).startswith(nome) else str(e))


@rotas.get("/site/importar/modelo.xlsx")
def modelo(usuario: Usuario = Depends(pode_site)):
    return Response(site.modelo_planilha(),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="modelo-viagens-site.xlsx"'})


# ---------------------------------------------------------------- Em destaque (página inicial)


@rotas.get("/site/destaques", response_class=HTMLResponse)
def destaques(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_site)):
    itens, viagens_site, erro = [], [], None
    try:
        itens = site.destaques(db)
        viagens_site = [p for p in site.viagens(db) if p["ativa"]]
    except site.SiteErro as e:
        erro = str(e)
    return render(request, "site/destaques.html", usuario, pagina="site", itens=itens, erro=erro,
                  tipos=site.TIPOS_DESTAQUE, hoje_iso=site.hoje(),
                  viagens_site=[{k: p.get(k) for k in ("id", "lugar", "categoria", "descricao", "preco_texto")}
                                for p in viagens_site],
                  login_ok=site.configurado(db))


@rotas.get("/site/destaques/{doc_id}/imagem")
def destaque_imagem_dados(doc_id: str, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_site)):
    """A imagem do item como data URL, para o formulário de edição manter a mesma imagem."""
    try:
        return {"ok": True, "imagem": site.obter(db, "destaques", doc_id, ("imagem",)).get("imagem") or ""}
    except site.SiteErro as e:
        return _json_erro(str(e))


@rotas.get("/site/viagens/{doc_id}/primeira-foto")
def viagem_primeira_foto(doc_id: str, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_site)):
    try:
        fotos = site.obter(db, "promocoes", doc_id, ("fotos",)).get("fotos") or []
        return {"ok": True, "imagem": fotos[0] if fotos else ""}
    except site.SiteErro as e:
        return _json_erro(str(e))


@rotas.post("/site/destaques/salvar")
async def salvar_destaque(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_site)):
    corpo = await _corpo(request)
    doc_id = corpo.get("id") or None
    try:
        novo = site.salvar_destaque(db, corpo.get("dados") or {}, doc_id)
    except site.SiteErro as e:
        return _json_erro(str(e))
    site.esquecer_foto("destaques", novo)
    return {"ok": True, "id": novo, "editado": bool(doc_id)}


@rotas.post("/site/destaques/{doc_id}/remover")
def remover_destaque(doc_id: str, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_site)):
    try:
        site.apagar(db, "destaques", doc_id)
        site.esquecer_foto("destaques", doc_id)
        avisar(request, "Item removido do bloco da página inicial.")
    except site.SiteErro as e:
        avisar(request, str(e), "erro")
    return voltar("/site/destaques")


# ---------------------------------------------------------------- login do site e chave do Google AI do painel


@rotas.get("/site/configuracao", response_class=HTMLResponse)
def configuracao(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_site)):
    email, senha = site.credenciais(db)
    chave = site.chave_ia_do_painel(db) if email and senha else ""
    from .. import cripto
    return render(request, "site/configuracao.html", usuario, pagina="site", email=email, tem_senha=bool(senha),
                  senha_do_render=bool(settings.site_admin_senha), chave_mascarada=cripto.mascarar(chave) if chave else "",
                  site_url=settings.site_agencia_url.rstrip("/"))


@rotas.post("/site/configuracao")
def salvar_configuracao(request: Request, acao: str = Form("login"), email: str = Form(""), senha: str = Form(""),
                        chave: str = Form(""), db: Session = Depends(get_db), usuario: Usuario = Depends(pode_site)):
    try:
        if acao == "login":
            if not email.strip():
                avisar(request, "Preencha o e-mail de administrador do site.", "erro")
                return voltar("/site/configuracao")
            atual = site.credenciais(db)[1]
            site.entrar(email.strip(), senha or atual)   # confere antes de guardar
            site.salvar_credenciais(db, email, senha)
            avisar(request, "Login do site conferido e guardado. O MVO já pode publicar no site.")
        elif acao == "esquecer":
            site.apagar_senha(db)
            avisar(request, "Senha do site apagada do MVO.")
        elif acao == "chave_ia":
            site.salvar_chave_ia_do_painel(db, chave)
            avisar(request, "Chave do Google AI do painel do site salva." if chave.strip() else "Chave removida do painel do site.")
    except site.SiteErro as e:
        avisar(request, str(e), "erro")
    return voltar("/site/configuracao")
