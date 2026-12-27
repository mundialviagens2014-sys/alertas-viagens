"""Manager → Check-ins (27/12/2026): os voos das emissões que estão para partir e o que falta fazer em cada um.
As regras ficam em app/mvo/checkins.py."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.orm import Session, undefer

from ..database import get_db
from ..models import Usuario
from ..models_mvo import Checkin, Emissao
from ..mvo import bilhetes
from ..mvo import checkins as regras
from ..mvo.contas import ErroMVO, registrar
from ..mvo.emissoes import eh_minha, ve_todas
from ..web import avisar, exigir, ip_de, ler_inteiro, pode as tem_permissao, render, voltar

rotas = APIRouter()
pode_ver = exigir("milhas_ver", "emitir")                 # Emissor, Gestor e Administrador
pode_configurar = exigir("milhas_ver", "milhas_operar")   # os prazos: Gestor e Administrador
ABAS = ("fazer", "todos", "feitos")


def _emissao(db: Session, emissao_id: int, usuario) -> Emissao:
    e = db.get(Emissao, emissao_id)
    if e is None or not (ve_todas(usuario) or eh_minha(e, usuario)):
        raise HTTPException(404)
    return e


@rotas.get("/checkins", response_class=HTMLResponse)
def lista(request: Request, ver: str = "fazer", tipo: str = "", db: Session = Depends(get_db),
          usuario: Usuario = Depends(pode_ver)):
    ver = ver if ver in ABAS else "fazer"
    todas = regras.linhas(db, usuario, dias=7 if ver != "todos" else 30)
    totais = regras.resumo(regras.linhas(db, usuario) if ver == "todos" else todas)
    if tipo in ("final", "agencia"):
        todas = [l for l in todas if l.final == (tipo == "final")]
    if ver == "fazer":
        mostrar = [l for l in todas if l.fase in ("agora", "enviar", "breve", "depois")]
        mostrar.sort(key=lambda l: (not l.pede_acao, l.partida))
    elif ver == "feitos":
        mostrar = [l for l in reversed(todas) if l.concluido or l.fase == "partiu"]
    else:
        mostrar = [l for l in todas if l.fase != "partiu"]
    configura = tem_permissao(usuario, "milhas_operar")
    companhias = sorted({l.emissao.companhia for l in todas if l.emissao.companhia}) if configura else []
    return render(request, "mvo/checkins.html", usuario, pagina="checkins", linhas=mostrar, totais=totais, ver=ver,
                  tipo=tipo if tipo in ("final", "agencia") else "", configura=configura,
                  prazos=regras.prazos(db) if configura else None, companhias=companhias,
                  robo=bilhetes.situacao_robo(db), tem_robo=bilhetes.companhia_da_emissao,
                  chave_cia=regras._chave_cia, padrao=regras.HORAS_PADRAO, sites=regras.SITES)


def _volta(request_form) -> str:
    destino = str(request_form.get("volta") or "")
    return destino if destino.startswith("/checkins") else "/checkins"


@rotas.post("/checkins/prazos")
async def gravar_prazos(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_configurar)):
    form = await request.form()
    nomes = [str(n) for n in form.getlist("companhia")]
    linhas = [(nome, ler_inteiro(form.get(f"horas_{i}")), str(form.get(f"site_{i}") or "")) for i, nome in enumerate(nomes)]
    try:
        regras.gravar_prazos(db, ler_inteiro(form.get("geral")), linhas)
    except ErroMVO as e:
        db.rollback()
        avisar(request, str(e), "erro")
        return voltar("/checkins#prazos")
    registrar(db, usuario, "checkin_prazos", "Check-ins", "Alterou os prazos de abertura do check-in", ip_de(request))
    db.commit()
    avisar(request, "Prazos salvos.")
    return voltar("/checkins")


@rotas.post("/checkins/{emissao_id}/tipo")
async def definir_tipo(emissao_id: int, request: Request, db: Session = Depends(get_db),
                       usuario: Usuario = Depends(pode_ver)):
    form = await request.form()
    e = _emissao(db, emissao_id, usuario)
    final = {"final": True, "agencia": False}.get(str(form.get("tipo") or ""))
    regras.definir_tipo(db, e, final)
    registrar(db, usuario, "checkin_tipo", f"Emissão {e.id}",
              "Check-in: " + ("cliente final" if final else "agência" if final is False else "pela venda"), ip_de(request))
    db.commit()
    avisar(request, "Marcado como cliente final: o check-in vai até o cartão de embarque enviado." if final
           else "Marcado como agência: basta verificar a reserva e o check-in.")
    return voltar(_volta(form))


@rotas.post("/checkins/{emissao_id}/{sentido}/robo")
async def pedir_ao_robo(emissao_id: int, sentido: str, request: Request, db: Session = Depends(get_db),
                        usuario: Usuario = Depends(pode_ver)):
    form = await request.form()
    e = _emissao(db, emissao_id, usuario)
    try:
        regras.verificar_de_novo(db, e, sentido, usuario)
    except ErroMVO as erro:
        db.commit()        # o motivo ("faltam dados") fica anotado no voo
        avisar(request, str(erro), "erro")
        return voltar(_volta(form))
    db.commit()
    avisar(request, "Pedido ao robô: ele consulta a reserva no site da companhia e o resultado aparece aqui.")
    return voltar(_volta(form))


@rotas.post("/checkins/{emissao_id}/{sentido}")
async def marcar(emissao_id: int, sentido: str, request: Request, db: Session = Depends(get_db),
                 usuario: Usuario = Depends(pode_ver)):
    form = await request.form()
    e = _emissao(db, emissao_id, usuario)
    acao = str(form.get("acao") or "")
    arquivo, enviado = None, form.get("cartao")
    if enviado is not None and getattr(enviado, "filename", ""):
        dados = await enviado.read()
        if dados:
            arquivo = (dados, (enviado.content_type or "").split(";")[0].strip().lower(), enviado.filename)
    try:
        l = regras.marcar(db, e, sentido, acao, usuario.nome, str(form.get("observacao") or ""), arquivo)
    except ErroMVO as erro:
        db.rollback()
        avisar(request, str(erro), "erro")
        return voltar(_volta(form))
    registrar(db, usuario, "checkin", f"Emissão {e.id}", f"Check-in da {sentido} ({l.trecho}): {acao}", ip_de(request))
    db.commit()
    avisar(request, {"verificado": "Verificado: reserva ok e check-in aberto.", "feito": "Check-in marcado como feito."
                     + (" Falta mandar o cartão de embarque ao cliente." if l.final else ""),
                     "enviado": "Cartão de embarque marcado como enviado.", "dispensar": "Marcado como “não precisa”.",
                     "reabrir": "Voltou para a lista por fazer."}[acao])
    return voltar(_volta(form))


@rotas.get("/checkins/{emissao_id}/{sentido}/cartao")
def cartao(emissao_id: int, sentido: str, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_ver)):
    _emissao(db, emissao_id, usuario)
    r = db.query(Checkin).options(undefer(Checkin.cartao)).filter_by(emissao_id=emissao_id, sentido=sentido).first()
    if r is None or not r.cartao:
        raise HTTPException(404)
    extensao = {"application/pdf": "pdf", "image/png": "png", "image/webp": "webp"}.get(r.cartao_mime or "", "jpg")
    return Response(r.cartao, media_type=r.cartao_mime or "application/octet-stream",
                    headers={"Content-Disposition": f'inline; filename="cartao-de-embarque-{emissao_id}-{sentido}.{extensao}"',
                             "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})
