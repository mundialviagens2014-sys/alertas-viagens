"""Manager → Venda de milhas: o robô que responde os compradores nos grupos do Telegram com o preço (custo médio +
margem) e a lista de quem quer comprar."""
from datetime import datetime

from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import coleta
from ..config import settings
from ..database import get_db
from ..models import Usuario
from ..models_mvo import SITUACOES_INTERESSADO, GrupoCompradores, InteressadoMilhas, RespostaVendaMilhas
from ..mvo import venda_milhas as vm
from ..mvo.contas import registrar
from ..web import Inteiro, avisar, exigir, ip_de, render, voltar

rotas = APIRouter()
pode_ver = exigir("custos")
pode_mudar = exigir("custos", "configurar")


@rotas.get("/venda-milhas")
def tela(request: Request, buscar: Inteiro = 0, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_ver)):
    conf = vm.configuracao(db)
    tabela = vm.tabela_precos(db, conf)
    a_venda = [p for p in tabela if p.vender and p.preco]
    grupos = db.scalars(select(GrupoCompradores).order_by(GrupoCompradores.ativo.desc(), GrupoCompradores.nome)).all()
    grupos_conta, erro_conta = None, None
    if buscar:
        try:
            cadastrados = {g.identificador for g in grupos}
            grupos_conta = [{**g, "cadastrado": g["identificador"] in cadastrados}
                            for g in coleta.listar_grupos_telegram()]
        except Exception as erro:
            erro_conta = str(erro)
    novos = db.scalars(select(InteressadoMilhas).where(InteressadoMilhas.situacao == "novo")
                       .order_by(InteressadoMilhas.id.desc())).all()
    vistos = db.scalars(select(InteressadoMilhas).where(InteressadoMilhas.situacao != "novo")
                        .order_by(InteressadoMilhas.id.desc()).limit(15)).all()
    respostas = db.scalars(select(RespostaVendaMilhas).order_by(RespostaVendaMilhas.id.desc()).limit(30)).all()
    return render(request, "mvo/venda_milhas.html", usuario, conf=conf, tabela=tabela, margem=vm.margem(conf),
                  exemplo=vm.montar_resposta(a_venda[:1], conf), exemplo_programa=a_venda[0].programa if a_venda else "",
                  grupos=grupos, grupos_conta=grupos_conta,
                  erro_conta=erro_conta, novos=novos, vistos=vistos, respostas=respostas,
                  rodada=vm.ultima_rodada(db), dinheiro=vm.dinheiro, situacoes=SITUACOES_INTERESSADO,
                  telegram_ok=bool(settings.telegram_api_id and settings.telegram_api_hash),
                  agendador=settings.coleta_automatica, pagina="venda_milhas", nomes_dias=vm.DIAS_SEMANA,
                  dias_ligados=vm.dias(conf), horario=vm.descrever_horario(conf), painel=vm.painel(db),
                  milheiros=vm.milheiros)


@rotas.get("/venda-milhas/painel")
def painel(db: Session = Depends(get_db), usuario: Usuario = Depends(pode_ver)):
    """A situação ao vivo dos grupos (a tela pergunta de 10 em 10 segundos)."""
    return vm.painel(db)


def _valor(texto) -> float | None:
    try:
        return float(str(texto).replace(",", ".").strip())
    except ValueError:
        return None


def _margens_e_precos(form, antes: dict) -> tuple[dict, dict]:
    """Cada linha da tabela de preços manda (em listas paralelas) o programa, a margem, o preço, o que a pessoa
    mexeu por último (modo, preenchido na tela) e os valores de antes. Mexeu no preço: o preço fica fixo. Mexeu na
    margem (ou apagou o preço): volta a ser custo + margem. Não mexeu: fica como estava."""
    fixos_antes = vm.precos_fixos(antes)
    programas = form.getlist("programa_margem")
    colunas = [form.getlist(nome) for nome in ("margem_programa", "preco_programa", "modo_programa", "margem_antes",
                                               "preco_antes")]
    margens, fixos = {}, {}
    for i, programa in enumerate(programas):
        margem, preco, modo, margem_antes, preco_antes = (coluna[i] if i < len(coluna) else "" for coluna in colunas)
        if modo not in ("margem", "preco"):  # sem a tela ajudar: compara com os valores de antes
            mudou_preco = _valor(preco) != _valor(preco_antes) and not (
                _valor(preco) and _valor(preco_antes) and abs(_valor(preco) - _valor(preco_antes)) < 0.005)
            modo = "preco" if mudou_preco else "margem" if _valor(margem) != _valor(margem_antes) else ""
        if modo == "preco" and (_valor(preco) or 0) > 0:
            fixos[programa] = _valor(preco)
        elif modo or programa not in fixos_antes:
            margens[programa] = margem
        else:
            fixos[programa] = fixos_antes[programa]
    return margens, fixos


@rotas.post("/venda-milhas/configuracao")
async def salvar_configuracao(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_mudar)):
    form = await request.form()
    antes = vm.configuracao(db)
    vender = set(form.getlist("vender"))
    fora = [p.programa for p in vm.tabela_precos(db, antes) if p.programa not in vender]
    margens, fixos = _margens_e_precos(form, antes)
    vm.salvar(db, {"ligado": "1" if form.get("ligado") else "0", "margem": form.get("margem") or "12", "margens": margens,
                   "precos_fixos": fixos,
                   "mensagem": form.get("mensagem") or "", "minutos_grupo": form.get("minutos_grupo") or "0",
                   "respostas_hora": form.get("respostas_hora") or "60",
                   "fora": "|".join(fora), "dias": ",".join(form.getlist("dia")),
                   "hora_inicio": form.get("hora_inicio") or "00:00", "hora_fim": form.get("hora_fim") or "23:59",
                   "horarios_tabela": form.get("horarios_tabela") or ""})
    depois = vm.configuracao(db)
    mudou = [campo for campo in vm.PADROES if antes.get(campo) != depois.get(campo)]
    if mudou:
        proprias = ", ".join([f"{p} {m:g}%" for p, m in vm.margens(depois).items()]
                             + [f"{p} R$ {vm.dinheiro(v)} fixo" for p, v in vm.precos_fixos(depois).items()])
        texto = (f"margem padrão {depois['margem']}%" + (f" ({proprias})" if proprias else "")
                 + f", robô {'ligado' if vm.ligado(depois) else 'desligado'}")
        registrar(db, usuario, "venda_milhas", None, f"Venda de milhas: {texto}", ip_de(request))
        db.commit()
    if vm.ligado(depois) and not vm.pronto_para_rodar(db):
        avisar(request, "Robô ligado, mas sem grupo de compradores ativo: adicione um grupo abaixo.", "erro")
    else:
        avisar(request, "Configuração da venda de milhas salva.")
    return voltar("/venda-milhas")


@rotas.post("/venda-milhas/grupos")
def adicionar_grupo(request: Request, identificador: str = Form(""), nome: str = Form(""),
                    db: Session = Depends(get_db), usuario: Usuario = Depends(pode_mudar)):
    ident = identificador.strip().replace("https://t.me/", "@")[:120]
    if not ident:
        avisar(request, "Informe o @ ou o número do grupo.", "erro")
        return voltar("/venda-milhas#grupos")
    if not ident.startswith("@") and not ident.lstrip("-").isdigit():
        ident = "@" + ident
    if db.scalar(select(GrupoCompradores).where(GrupoCompradores.identificador == ident)):
        avisar(request, "Este grupo já está na lista.", "erro")
        return voltar("/venda-milhas#grupos")
    db.add(GrupoCompradores(identificador=ident, nome=nome.strip()[:200] or None))
    registrar(db, usuario, "venda_milhas", None, f"Venda de milhas: grupo de compradores {nome or ident}", ip_de(request))
    db.commit()
    avisar(request, f"Grupo {nome or ident} adicionado. O robô começa a ler na próxima rodada.")
    return voltar("/venda-milhas#grupos")


@rotas.post("/venda-milhas/grupos/{grupo_id}/alternar")
def alternar_grupo(grupo_id: int, request: Request, db: Session = Depends(get_db),
                   usuario: Usuario = Depends(pode_mudar)):
    grupo = db.get(GrupoCompradores, grupo_id)
    if grupo:
        grupo.ativo = not grupo.ativo
        db.commit()
    return voltar("/venda-milhas#grupos")


@rotas.post("/venda-milhas/grupos/{grupo_id}/excluir")
def excluir_grupo(grupo_id: int, request: Request, db: Session = Depends(get_db),
                  usuario: Usuario = Depends(pode_mudar)):
    grupo = db.get(GrupoCompradores, grupo_id)
    if grupo:
        registrar(db, usuario, "venda_milhas", None,
                  f"Venda de milhas: removeu o grupo {grupo.nome or grupo.identificador}", ip_de(request))
        db.delete(grupo)
        db.commit()
        avisar(request, "Grupo removido.")
    return voltar("/venda-milhas#grupos")


@rotas.post("/venda-milhas/interessados/{interessado_id}")
def marcar_interessado(interessado_id: int, request: Request, situacao: str = Form(...),
                       db: Session = Depends(get_db), usuario: Usuario = Depends(pode_ver)):
    interessado = db.get(InteressadoMilhas, interessado_id)
    if interessado and situacao in SITUACOES_INTERESSADO:
        interessado.situacao = situacao
        interessado.atualizado_em = datetime.now()
        interessado.atendido_por = usuario.nome if situacao != "novo" else None
        db.commit()
    return voltar("/venda-milhas#interessados")
