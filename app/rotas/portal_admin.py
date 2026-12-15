"""No MVO: aprovar as agências do Portal das agências, definir o limite de créditos de cada uma e ligar ao cadastro de
Agências (para usar o preço próprio dela e pôr os pedidos no nome dela)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import portal
from .. import voemilhas as vm
from ..database import get_db
from ..models import Usuario
from ..models_mvo import Agencia, BuscaPortal, ContaPortal
from ..mvo.contas import registrar
from ..servicos import link_whatsapp
from ..web import avisar, endereco_site, esquecer_contadores, exigir, ip_de, render, voltar

rotas = APIRouter()
pode_configurar = exigir("configurar")
VOLTA = "/agencias-portal"


def _conta(db: Session, conta_id: int) -> ContaPortal:
    conta = db.get(ContaPortal, conta_id)
    if conta is None:
        raise HTTPException(404)
    return conta


def _limite(texto: str) -> int | None:
    texto = (texto or "").strip()
    if not texto:
        return None
    try:
        return max(min(int(texto), 100000), 0)
    except ValueError:
        return None


@rotas.get("/agencias-portal", response_class=HTMLResponse)
def tela(request: Request, ver: str = "", db: Session = Depends(get_db), usuario: Usuario = Depends(pode_configurar)):
    contas = db.scalars(select(ContaPortal).order_by(ContaPortal.criado_em.desc())).all()
    usados = portal.usados_por_conta(db)
    site = endereco_site(request)
    avisos_zap = {}
    for c in contas:
        if c.status == "ativa" and c.whatsapp:
            avisos_zap[c.id] = link_whatsapp(c.whatsapp, f"Olá, {c.responsavel.split()[0]}! O cadastro da {c.nome_agencia} "
                                             f"no Portal das agências da Mundial Viagens foi liberado. Entre em "
                                             f"{site}/portal com o seu e-mail ({c.email}) e a senha que você criou.")
    filtro = ver if ver in portal.STATUS else ""
    return render(request, "agencias_portal.html", usuario, contas=[c for c in contas if not filtro or c.status == filtro],
                  todas=contas, filtro=filtro, usados=usados, limite_padrao=portal.limite_padrao(db),
                  ligado=portal.ligado(db), endereco=f"{site}/portal", status=portal.STATUS, avisos_zap=avisos_zap,
                  agencias=db.scalars(select(Agencia).where(Agencia.ativo.is_(True)).order_by(Agencia.nome)).all(),
                  link_senha=request.session.pop("portal_link_senha", None), cnpj=portal.formatar_cnpj,
                  creditos_portal=sum(usados.values()), vm_pronto=vm.configurada(vm.configuracao(db)),
                  pagina="agencias_portal")


@rotas.post("/agencias-portal/config")
def salvar_config(request: Request, ligado: str = Form(""), limite: str = Form(""), db: Session = Depends(get_db),
                  usuario: Usuario = Depends(pode_configurar)):
    novo = _limite(limite)
    portal.salvar_config(db, bool(ligado), portal.limite_padrao(db) if novo is None else novo)
    registrar(db, usuario, "portal_ajuste", "portal", f"portal {'ligado' if ligado else 'desligado'}, limite padrão "
              f"{portal.limite_padrao(db)}", ip_de(request))
    db.commit()
    avisar(request, "Configuração do portal guardada.")
    return voltar(VOLTA)


@rotas.post("/agencias-portal/{conta_id}/decidir")
def decidir(conta_id: int, request: Request, status: str = Form(...), motivo: str = Form(""), ligar: str = Form(""),
            limite: str = Form(""), db: Session = Depends(get_db), usuario: Usuario = Depends(pode_configurar)):
    conta = _conta(db, conta_id)
    try:
        portal.decidir(db, conta, status, usuario.nome, motivo)
    except portal.FalhaPortal as e:
        avisar(request, str(e), "erro")
        return voltar(VOLTA)
    if status == "ativa":
        if ligar == "criar":
            portal.ligar_agencia(db, conta, None, criar=True)
        elif ligar.isdigit():
            portal.ligar_agencia(db, conta, int(ligar))
        if limite.strip():
            conta.limite_mes = _limite(limite)
    registrar(db, usuario, "portal_decisao", f"portal:{conta.id}", f"{conta.nome_agencia}: {portal.STATUS[status]}"[:250],
              ip_de(request))
    db.commit()
    esquecer_contadores()
    avisar(request, f"{conta.nome_agencia}: {portal.STATUS[status].lower()}." +
           (" Avise a agência pelo botão do WhatsApp." if status == "ativa" else ""))
    return voltar(VOLTA + f"#conta-{conta.id}")


@rotas.post("/agencias-portal/{conta_id}/ajustar")
def ajustar(conta_id: int, request: Request, limite: str = Form(""), agencia: str = Form(""),
            db: Session = Depends(get_db), usuario: Usuario = Depends(pode_configurar)):
    conta = _conta(db, conta_id)
    conta.limite_mes = _limite(limite)
    if agencia == "criar":
        portal.ligar_agencia(db, conta, None, criar=True)
    else:
        portal.ligar_agencia(db, conta, int(agencia) if agencia.isdigit() else None)
    registrar(db, usuario, "portal_ajuste", f"portal:{conta.id}",
              f"{conta.nome_agencia}: limite {conta.limite_mes if conta.limite_mes is not None else 'padrão'}, "
              f"agência {conta.agencia_id or '—'}"[:250], ip_de(request))
    db.commit()
    avisar(request, f"{conta.nome_agencia}: guardado.")
    return voltar(VOLTA + f"#conta-{conta.id}")


@rotas.post("/agencias-portal/{conta_id}/senha")
def link_senha(conta_id: int, request: Request, db: Session = Depends(get_db),
               usuario: Usuario = Depends(pode_configurar)):
    conta = _conta(db, conta_id)
    token = portal.link_de_senha(db, conta)
    registrar(db, usuario, "portal_link_senha", f"portal:{conta.id}", conta.nome_agencia[:250], ip_de(request))
    db.commit()
    link = f"{endereco_site(request)}/portal/senha/{token}"
    request.session["portal_link_senha"] = {
        "nome": conta.nome_agencia, "link": link,
        "zap": link_whatsapp(conta.whatsapp, f"Olá! Este é o link para criar uma senha nova no Portal das agências da "
                                            f"Mundial Viagens (vale por 48 horas): {link}") if conta.whatsapp else ""}
    return voltar(VOLTA)
