"""Milhas paradas: a tela das sobras, as tentativas de contato com o titular, as pendências das contas (bloqueio e
outras, com prazo) e a baixa de sobra como perda. As regras ficam em app/mvo/paradas.py."""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import Usuario
from ..models_mvo import CANAIS_CONTATO, RESULTADOS_CONTATO, TIPOS_PENDENCIA, ContaPrograma, PendenciaConta
from ..mvo import paradas as pr
from ..mvo.contas import ErroMVO, registrar
from ..mvo.mil import ler_mil
from ..web import avisar, exigir, ip_de, ler_data, pode as tem_permissao, render, voltar

rotas = APIRouter()
pode = exigir("milhas_operar", "custos")
pode_baixar = exigir("milhas_operar", "custos", "pagamentos_aprovar")   # só o Administrador
MESES = ["janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto", "setembro", "outubro",
         "novembro", "dezembro"]


def _conta(db: Session, conta_id: int) -> ContaPrograma:
    conta = db.get(ContaPrograma, conta_id)
    if conta is None:
        raise HTTPException(404)
    return conta


def _volta(form, padrao: str) -> str:
    destino = str(form.get("volta") or "")
    return destino if destino.startswith("/") and not destino.startswith("//") else padrao


def _inteiro(valor) -> int | None:
    try:
        return int(str(valor).strip())
    except (TypeError, ValueError):
        return None


def _mes(texto: str) -> tuple[int, int]:
    hoje = date.today()
    try:
        ano, mes = (int(x) for x in (texto or "").split("-")[:2])
        if 2000 <= ano <= 2100 and 1 <= mes <= 12:
            return ano, mes
    except ValueError:
        pass
    return hoje.year, hoje.month


def responsaveis(db: Session) -> list[Usuario]:
    """Quem pode cuidar de uma pendência: a equipe ativa que opera o Manager."""
    return [u for u in db.scalars(select(Usuario).where(Usuario.ativo.is_(True)).order_by(Usuario.nome))
            if tem_permissao(u, "milhas_operar")]


@rotas.get("/milhas-paradas", response_class=HTMLResponse)
def tela(request: Request, mes: str = "", db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    hoje = date.today()
    linhas = pr.levantar(db, hoje=hoje)
    ano, numero_mes = _mes(mes)
    anterior = (ano - (numero_mes == 1), 12 if numero_mes == 1 else numero_mes - 1)
    seguinte = (ano + (numero_mes == 12), numero_mes % 12 + 1)
    conf = pr.configuracao(db)
    programas = pr.programas_conhecidos(db)
    return render(request, "mvo/milhas_paradas.html", usuario, pagina="milhas_paradas", grupos=pr.agrupar(linhas),
                  resumo=pr.resumo(linhas), conf=conf, hoje=hoje, falta_para=pr.falta_para,
                  andamento_do_prazo=pr.andamento_do_prazo,
                  perdas=pr.perdas_do_mes(db, ano, numero_mes), pendencias_mes=pr.resumo_pendencias(db, ano, numero_mes),
                  mes_nome=f"{MESES[numero_mes - 1]} de {ano}", mes_iso=f"{ano:04d}-{numero_mes:02d}",
                  mes_anterior=f"{anterior[0]:04d}-{anterior[1]:02d}",
                  mes_seguinte=f"{seguinte[0]:04d}-{seguinte[1]:02d}" if seguinte <= (hoje.year, hoje.month) else "",
                  minimos=[(p, pr.minimo_do_programa(conf, p), pr.tem_minimo_de_emissao(conf, p)) for p in programas],
                  tipos_pendencia=TIPOS_PENDENCIA, canais=CANAIS_CONTATO, resultados=RESULTADOS_CONTATO,
                  responsaveis=responsaveis(db), pode_baixar=tem_permissao(usuario, "pagamentos_aprovar"))


@rotas.post("/milhas-paradas/config")
async def salvar_config(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_baixar)):
    form = await request.form()
    minimos = {}
    for programa in pr.programas_conhecidos(db):
        texto = str(form.get(f"minimo_{programa}") or "").strip()
        if texto:
            minimos[programa] = ler_mil(texto) if ler_mil(texto) is not None else None
    conf = pr.salvar_configuracao(db, minimos=minimos, minimo_outros=ler_mil(form.get("minimo_outros")),
                                  dias_alerta=_inteiro(form.get("dias_alerta")), dias_parado=_inteiro(form.get("dias_parado")),
                                  tentativas=_inteiro(form.get("tentativas")))
    registrar(db, usuario, "milhas_paradas", "config",
              f"Regras das milhas paradas: alerta {conf['dias_alerta']} dias, parada {conf['dias_parado']} dias, "
              f"{conf['tentativas']} tentativas, corte dos outros programas {conf['minimo_outros']}", ip_de(request))
    db.commit()
    avisar(request, "Regras salvas.")
    return voltar("/milhas-paradas#regras")


@rotas.post("/milhas-paradas/lote")
async def em_lote(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    """Várias contas de uma vez (para classificar as antigas): tentativa de contato sem resposta ou pendência."""
    form = await request.form()
    ids = [i for i in (_inteiro(v) for v in form.getlist("conta")) if i]
    contas = [c for c in (db.get(ContaPrograma, i) for i in dict.fromkeys(ids)) if c is not None]
    acao = str(form.get("acao") or "")
    if not contas:
        avisar(request, "Marque pelo menos uma conta na lista.", "erro")
        return voltar("/milhas-paradas")
    feitas, recusas = 0, []
    if acao == "contato":
        for conta in contas:
            pr.registrar_contato(db, conta, canal=str(form.get("canal") or ""), resultado=str(form.get("resultado") or ""),
                                 observacao=str(form.get("observacao") or ""), usuario=usuario.nome)
            feitas += 1
        recado = f"Tentativa de contato registrada em {feitas} conta(s)."
    elif acao == "pendencia":
        responsavel = db.get(Usuario, _inteiro(form.get("responsavel_id")) or 0) or usuario
        for conta in contas:
            try:
                pr.abrir_pendencia(db, conta, tipo=str(form.get("tipo") or ""), justificativa=str(form.get("justificativa") or ""),
                                   prazo=ler_data(form.get("prazo")), responsavel=responsavel, usuario=usuario.nome)
                feitas += 1
            except ErroMVO as e:
                recusas.append(str(e))
        recado = f"Pendência aberta em {feitas} conta(s)."
    else:
        raise HTTPException(400)
    if feitas:
        registrar(db, usuario, "milhas_paradas", "lote", f"{recado} Contas: {', '.join(str(c.id) for c in contas)}", ip_de(request))
        db.commit()
        avisar(request, recado + (f" {len(recusas)} não entraram: {recusas[0]}" if recusas else ""))
    else:
        db.rollback()
        avisar(request, recusas[0] if recusas else "Nada foi feito.", "erro")
    return voltar("/milhas-paradas")


@rotas.post("/contas/{conta_id:int}/contatos")
async def novo_contato(conta_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    conta = _conta(db, conta_id)
    form = await request.form()
    c = pr.registrar_contato(db, conta, canal=str(form.get("canal") or ""), resultado=str(form.get("resultado") or ""),
                             observacao=str(form.get("observacao") or ""), usuario=usuario.nome)
    registrar(db, usuario, "milhas_paradas", f"conta:{conta.id}", f"Contato com o titular: {c.nome_resultado} ({c.nome_canal})",
              ip_de(request))
    db.commit()
    linha = pr.da_conta(db, conta)
    if linha and linha.situacao == "titular":
        avisar(request, f"Contato registrado. São {linha.tentativas} tentativas seguidas sem resultado: a conta está como "
                        "“titular não responde”.")
    else:
        avisar(request, "Contato registrado.")
    return voltar(_volta(form, f"/contas/{conta_id}#parada"))


@rotas.post("/contas/{conta_id:int}/pendencias")
async def nova_pendencia(conta_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    conta = _conta(db, conta_id)
    form = await request.form()
    responsavel = db.get(Usuario, _inteiro(form.get("responsavel_id")) or 0) or usuario
    try:
        p = pr.abrir_pendencia(db, conta, tipo=str(form.get("tipo") or ""), justificativa=str(form.get("justificativa") or ""),
                               prazo=ler_data(form.get("prazo")), responsavel=responsavel, usuario=usuario.nome)
    except ErroMVO as e:
        avisar(request, str(e), "erro")
        return voltar(_volta(form, f"/contas/{conta_id}#parada"))
    registrar(db, usuario, "milhas_paradas", f"conta:{conta.id}",
              f"Abriu pendência ({p.nome_tipo}) com prazo em {p.prazo:%d/%m/%Y}, responsável {p.responsavel_nome}", ip_de(request))
    db.commit()
    avisar(request, f"Pendência aberta. Prazo: {p.prazo:%d/%m/%Y} ({pr.falta_para(p.prazo)['texto']}).")
    return voltar(_volta(form, f"/contas/{conta_id}#parada"))


def _pendencia(db: Session, pendencia_id: int) -> PendenciaConta:
    p = db.get(PendenciaConta, pendencia_id)
    if p is None:
        raise HTTPException(404)
    return p


@rotas.post("/pendencias/{pendencia_id:int}/andamento")
async def andamento(pendencia_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    p = _pendencia(db, pendencia_id)
    form = await request.form()
    try:
        a = pr.anotar(db, p, str(form.get("texto") or ""), usuario.nome, ler_data(form.get("prazo")))
    except ErroMVO as e:
        avisar(request, str(e), "erro")
        return voltar(_volta(form, f"/contas/{p.conta_id}#parada"))
    registrar(db, usuario, "milhas_paradas", f"conta:{p.conta_id}",
              "Andamento da pendência" + (f": prazo de {a.prazo_antigo:%d/%m/%Y} para {a.prazo_novo:%d/%m/%Y}" if a.prazo_novo else ""),
              ip_de(request))
    db.commit()
    avisar(request, "Andamento registrado." + (f" Novo prazo: {p.prazo:%d/%m/%Y}." if a.prazo_novo else ""))
    return voltar(_volta(form, f"/contas/{p.conta_id}#parada"))


@rotas.post("/pendencias/{pendencia_id:int}/resolver")
async def resolver(pendencia_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    p = _pendencia(db, pendencia_id)
    form = await request.form()
    try:
        pr.resolver(db, p, str(form.get("resolucao") or ""), usuario.nome)
    except ErroMVO as e:
        avisar(request, str(e), "erro")
        return voltar(_volta(form, f"/contas/{p.conta_id}#parada"))
    registrar(db, usuario, "milhas_paradas", f"conta:{p.conta_id}", f"Resolveu a pendência ({p.nome_tipo})", ip_de(request))
    db.commit()
    avisar(request, "Pendência resolvida: a conta volta a ser usada normalmente.")
    return voltar(_volta(form, f"/contas/{p.conta_id}#parada"))


@rotas.post("/contas/{conta_id:int}/baixa-sobra")
async def baixa(conta_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_baixar)):
    conta = _conta(db, conta_id)
    form = await request.form()
    try:
        l = pr.dar_baixa(db, conta, str(form.get("motivo") or ""), usuario.nome)
    except ErroMVO as e:
        avisar(request, str(e), "erro")
        return voltar(_volta(form, "/milhas-paradas"))
    registrar(db, usuario, "milhas_paradas", f"conta:{conta.id}",
              f"Deu baixa em {-l.pontos} milhas de sobra como perda (R$ {l.valor or 0:.2f})", ip_de(request))
    db.commit()
    avisar(request, f"Baixa feita: {-l.pontos:,} milhas saíram do estoque como perda".replace(",", ".")
           + (f" (R$ {l.valor:.2f})".replace(".", ",") if l.valor else "") + ". Entra nas perdas do mês.")
    return voltar(_volta(form, "/milhas-paradas"))
