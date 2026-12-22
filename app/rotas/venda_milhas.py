"""Manager → Venda de milhas: o robô que responde os compradores nos grupos do Telegram com o preço (custo médio +
margem) e a lista de quem quer comprar."""
from datetime import date, datetime, timedelta
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import coleta
from ..config import settings
from ..database import get_db
from ..models import Usuario
from ..models_mvo import (
    SITUACOES_INTERESSADO,
    CompradorMilhas,
    GrupoCompradores,
    InteressadoMilhas,
    MensagemCompradorMilhas,
    RegraVendaMilhas,
    RespostaVendaMilhas,
)
from ..mvo import avisos_aparelho
from ..mvo import venda_milhas as vm
from ..mvo.contas import registrar
from ..web import Inteiro, avisar, destino_seguro, exigir, ip_de, render, voltar

rotas = APIRouter()
pode_ver = exigir("custos")
pode_mudar = exigir("custos", "robo_milhas")  # 22/12: o Gestor também configura o robô


def _voltar_ao_programa(programa: str) -> object:
    """Depois de salvar uma personalização: a tabela de preços com o submenu do programa aberto."""
    return voltar(f"/venda-milhas?abrir={quote(programa)}#precos")


def _contas_conectadas() -> list[int]:
    """As contas do Telegram com login (com duas, a página mostra e deixa escolher a conta de cada grupo)."""
    if not (settings.telegram_api_id and settings.telegram_api_hash):
        return []
    from ..collectors import telegram

    try:
        return telegram.conectadas()
    except Exception:  # banco fora do ar, etc.: a página abre sem a escolha
        return []


@rotas.get("/venda-milhas")
def tela(request: Request, buscar: Inteiro = 0, abrir: str = "", db: Session = Depends(get_db),
         usuario: Usuario = Depends(pode_ver)):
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
                  grupos=grupos, grupos_conta=grupos_conta, contas_tg=_contas_conectadas(),
                  erro_conta=erro_conta, novos=novos, vistos=vistos, respostas=respostas,
                  rodada=vm.ultima_rodada(db), dinheiro=vm.dinheiro, situacoes=SITUACOES_INTERESSADO,
                  telegram_ok=bool(settings.telegram_api_id and settings.telegram_api_hash),
                  agendador=settings.coleta_automatica, pagina="venda_milhas", nomes_dias=vm.DIAS_SEMANA,
                  dias_ligados=vm.dias(conf), horario=vm.descrever_horario(conf), semana=_semana(conf), painel=vm.painel(db),
                  milheiros=vm.milheiros, em_mil=vm.em_mil, descrever_faixa=vm.descrever_faixa, a_venda=a_venda, preco_no_grupo=vm.preco_no_grupo,
                  descrever_precificacao=vm.descrever_precificacao, arredondar=vm.ARREDONDAR,
                  oferta_no_grupo=vm.OFERTA_NO_GRUPO, modo_oferta=vm.modo_oferta,
                  com_conversa={c.autor_id for c in vm.conversas(db, todas=True)},
                  pedem_emitido=vm.grupos_que_pedem_emitido(db, [i.autor_id for i in [*novos, *vistos]]),
                  conversas_novas=len(vm.nao_lidas(db)),
                  abrir=abrir, **_personalizacoes(db),
                  descrever_regra=vm.descrever_regra, acoes_regra=vm.ACOES_REGRA,
                  lista_bloqueados=vm.lista_de_bloqueados(db), bloqueado=_bloqueado_em(db))


def _bloqueado_em(db: Session):
    """Para os modelos: bloqueado(autor_id, usuario) diz se a pessoa está na lista do robô."""
    lista = vm.bloqueados(db)
    return lambda autor_id=None, usuario=None: vm.esta_bloqueado(lista, autor_id, usuario)


@rotas.get("/venda-milhas/painel")
def painel(db: Session = Depends(get_db), usuario: Usuario = Depends(pode_ver)):
    """A situação ao vivo dos grupos (a tela pergunta de 10 em 10 segundos)."""
    return vm.painel(db)


def _semana(conf: dict) -> list[dict]:
    """As 7 linhas de "Dias e horários": o dia, se está ligado e o horário (dia desligado mostra o mais usado)."""
    janelas = vm.janelas(conf)
    comum = max(janelas.values(), key=list(janelas.values()).count) if janelas else ("09:00", "18:00")
    return [{"dia": d, "nome": vm.DIAS_NOME[d].capitalize(), "ligado": d in janelas,
             "inicio": janelas.get(d, comum)[0], "fim": janelas.get(d, comum)[1]} for d in range(7)]


def _horarios_do_form(form) -> dict:
    """Os dias e o horário de cada um. A tela manda inicio_0..inicio_6 e fim_0..fim_6 com os dias marcados; sem
    nenhum dia marcado, vale todos (como antes). Formulário antigo (um horário só): dias + hora_inicio/hora_fim."""
    marcados = [d for d in form.getlist("dia") if d.isdigit() and int(d) < 7]
    if any(f"inicio_{d}" in form for d in range(7)):
        usados = marcados or [str(d) for d in range(7)]
        return {"horarios_semana": {d: (form.get(f"inicio_{d}") or "00:00", form.get(f"fim_{d}") or "23:59")
                                    for d in usados}}
    return {"dias": ",".join(marcados), "hora_inicio": form.get("hora_inicio") or "00:00",
            "hora_fim": form.get("hora_fim") or "23:59", "horarios_semana": {}}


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
    # as milhas à venda de cada programa (vazio: o estoque do sistema), na mesma ordem das linhas
    milhas = dict(zip(form.getlist("programa_margem"), form.getlist("quantidade_programa")))
    limites = dict(zip(form.getlist("programa_margem"), form.getlist("maximo_programa")))
    vm.salvar(db, {"ligado": "1" if form.get("ligado") else "0", "margem": form.get("margem") or "12", "margens": margens,
                   "precos_fixos": fixos, "quantidades": milhas, "maximos": limites,
                   "mensagem": form.get("mensagem") or "", "minutos_grupo": form.get("minutos_grupo") or "0",
                   "respostas_hora": form.get("respostas_hora") or "60",
                   "nao_baixar_oferta": "1" if form.get("nao_baixar_oferta") else "0",
                   "fora": "|".join(fora), **_horarios_do_form(form),
                   "horarios_tabela": form.get("horarios_tabela") or ""})
    depois = vm.configuracao(db)
    mudou = [campo for campo in vm.PADROES if antes.get(campo) != depois.get(campo)]
    if mudou:
        proprias = ", ".join([f"{p} {m:g}%" for p, m in vm.margens(depois).items()]
                             + [f"{p} R$ {vm.dinheiro(v)} fixo" for p, v in vm.precos_fixos(depois).items()]
                             + [f"{p} {vm.milheiros(v)} à venda" for p, v in vm.quantidades(depois).items()]
                             + [f"{p} até {vm.milheiros(v)} por pedido" for p, v in vm.maximos(depois).items()])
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
def adicionar_grupo(request: Request, identificador: str = Form(""), nome: str = Form(""), conta: int = Form(1),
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
    db.add(GrupoCompradores(identificador=ident, nome=nome.strip()[:200] or None, conta=conta if conta in (1, 2) else 1))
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


@rotas.post("/venda-milhas/grupos/{grupo_id}/conta")
def trocar_conta_grupo(grupo_id: int, request: Request, db: Session = Depends(get_db),
                       usuario: Usuario = Depends(pode_mudar)):
    """O grupo passa a ser lido e respondido pela outra conta (ela precisa participar do grupo)."""
    grupo = db.get(GrupoCompradores, grupo_id)
    if grupo:
        grupo.conta = 2 if (grupo.conta or 1) == 1 else 1
        grupo.peer, grupo.ultimo_erro = None, None  # o endereço guardado vale só para a conta que o achou
        registrar(db, usuario, "venda_milhas", None,
                  f"Venda de milhas: grupo {grupo.nome or grupo.identificador} pela conta {grupo.conta}", ip_de(request))
        db.commit()
        avisar(request, f"{grupo.nome or grupo.identificador} agora é lido e respondido pela conta {grupo.conta}.")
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


@rotas.post("/venda-milhas/grupos/{grupo_id}/precificacao")
def precificar_grupo(grupo_id: int, request: Request, passo: str = Form(""), arredondar: str = Form("cima"),
                     ajuste: str = Form(""), oferta: str = Form("geral"), db: Session = Depends(get_db),
                     usuario: Usuario = Depends(pode_mudar)):
    """A precificação do grupo: soma um ajuste em R$ e arredonda para o múltiplo que o grupo aceita (ex.: 0,25); e se
    o grupo proíbe responder abaixo do valor que o comprador oferece."""
    grupo = db.get(GrupoCompradores, grupo_id)
    if grupo is None:
        return voltar("/venda-milhas#grupos")
    valor_passo, valor_ajuste = _valor(passo), _valor(ajuste)
    grupo.passo_preco = round(min(valor_passo, 100), 2) if valor_passo and valor_passo >= 0.01 else None
    grupo.arredondar = arredondar if arredondar in vm.ARREDONDAR else "cima"
    grupo.ajuste_preco = round(max(min(valor_ajuste, 100), -100), 2) if valor_ajuste else None
    grupo.oferta_minima = oferta if oferta in ("sempre", "livre") else None
    descricao = vm.descrever_precificacao(grupo) or "igual à tabela"
    registrar(db, usuario, "venda_milhas", None,
              f"Venda de milhas: precificação do grupo {grupo.nome or grupo.identificador}: {descricao}", ip_de(request))
    db.commit()
    avisar(request, f"Precificação de {grupo.nome or grupo.identificador}: {descricao}.")
    return voltar("/venda-milhas#grupos")


@rotas.post("/venda-milhas/grupos/{grupo_id}/emissao")
def emissao_no_grupo(grupo_id: int, request: Request, responder: str = Form(""), mensagem: str = Form(""),
                     db: Session = Depends(get_db), usuario: Usuario = Depends(pode_mudar)):
    """Depois de emitir: este grupo pede que o pedido do comprador seja respondido ("Emitido para @fulano")?"""
    grupo = db.get(GrupoCompradores, grupo_id)
    if grupo is None:
        return voltar("/venda-milhas#grupos")
    texto = " ".join((mensagem or "").split())[:300]
    grupo.avisar_emissao = bool(responder)
    grupo.mensagem_emissao = texto if texto and texto != vm.MENSAGEM_EMISSAO_PADRAO else None
    nome = grupo.nome or grupo.identificador
    exemplo = (grupo.mensagem_emissao or vm.MENSAGEM_EMISSAO_PADRAO).replace("{comprador}", "@fulano")
    descricao = f"responde “{exemplo}”" if grupo.avisar_emissao else "não responde no grupo"
    registrar(db, usuario, "venda_milhas", None, f"Venda de milhas: depois de emitir, {nome} {descricao}", ip_de(request))
    db.commit()
    avisar(request, f"{nome}: depois de emitir, {descricao}.")
    return voltar("/venda-milhas#grupos")


# ---------------------------------------------------------------- personalizações: quando o robô responde


def _inteiro(texto, maximo: int = 100_000_000) -> int | None:
    """Milhas digitadas em mil (10 → 10.000)."""
    valor = vm.ler_mil(texto)
    return min(valor, maximo) if valor is not None else None


def _numero_inteiro(texto, maximo: int = 99) -> int | None:
    """Um número simples (CPFs)."""
    valor = _valor(texto or "")
    return min(int(valor), maximo) if valor is not None and valor >= 0 else None


@rotas.post("/venda-milhas/regras")
async def criar_regra(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_mudar)):
    form = await request.form()
    programa = str(form.get("programa") or "").strip()[:80]
    if not programa:
        avisar(request, "Escolha o programa da regra.", "erro")
        return voltar("/venda-milhas#precos")
    grupo_id = _valor(form.get("grupo_id") or "")
    preco = _valor(form.get("preco") or "")
    acao = str(form.get("acao") or "responde")
    acao = acao if acao in vm.ACOES_REGRA else "responde"
    if acao == "preco" and not (preco and preco > 0):
        avisar(request, "Para mudar o preço, informe o preço (R$ o milheiro).", "erro")
        return _voltar_ao_programa(programa)
    regra = RegraVendaMilhas(
        programa=programa, grupo_id=int(grupo_id) if grupo_id and db.get(GrupoCompradores, int(grupo_id)) else None,
        tem=", ".join(vm._palavras(str(form.get("tem") or "")))[:300] or None,
        nao_tem=", ".join(vm._palavras(str(form.get("nao_tem") or "")))[:300] or None,
        cpfs_min=_numero_inteiro(form.get("cpfs_min")), cpfs_max=_numero_inteiro(form.get("cpfs_max")),
        milhas_min=_inteiro(form.get("milhas_min")), milhas_max=_inteiro(form.get("milhas_max")),
        acao=acao, preco=round(preco, 2) if preco and preco > 0 and acao != "nao_responde" else None)
    db.add(regra)
    texto = f"{programa}: {vm.ACOES_REGRA[regra.acao].lower()} {vm.descrever_regra(regra)}" + (
        f" (R$ {vm.dinheiro(regra.preco)})" if regra.preco else "")
    registrar(db, usuario, "venda_milhas", None, f"Venda de milhas: personalização {texto}", ip_de(request))
    db.commit()
    avisar(request, f"Personalização criada: {texto}.")
    return _voltar_ao_programa(programa)


@rotas.post("/venda-milhas/faixas")
async def salvar_faixas(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_mudar)):
    """Preço por quantidade, como numa planilha: a partir de quantas milhas, qual preço (o pedido fica com a faixa
    mais alta que ele alcança; abaixo da primeira, o preço da tabela)."""
    form = await request.form()
    programa = str(form.get("programa") or "").strip()[:80]
    grupo = _valor(form.get("grupo_id") or "")
    grupo_id = int(grupo) if grupo and db.get(GrupoCompradores, int(grupo)) else None
    if not programa:
        avisar(request, "Escolha o programa das faixas.", "erro")
        return voltar("/venda-milhas#precos")
    linhas = []
    for de, ate, preco in zip(form.getlist("faixa_de"), form.getlist("faixa_ate"), form.getlist("faixa_preco")):
        minimo, maximo, valor = _inteiro(de), _inteiro(ate), _valor(preco or "")
        if (minimo is not None or maximo is not None) and valor and valor > 0:
            if minimo is not None and maximo is not None and maximo < minimo:
                minimo, maximo = maximo, minimo
            linhas.append((minimo, maximo, valor))
    novas = vm.salvar_faixas(db, programa, grupo_id, linhas)
    onde = f" em {db.get(GrupoCompradores, grupo_id).nome or 'um grupo'}" if grupo_id else ""
    texto = ", ".join(f"{vm.descrever_faixa(m, x)} R$ {vm.dinheiro(p)}" for m, x, p in novas) or "sem faixas"
    registrar(db, usuario, "venda_milhas", None, f"Venda de milhas: faixas de preço de {programa}{onde}: {texto}",
              ip_de(request))
    db.commit()
    avisar(request, f"Faixas de {programa}{onde}: {texto}.")
    return _voltar_ao_programa(programa)


@rotas.post("/venda-milhas/regras/{regra_id}/alternar")
def alternar_regra(regra_id: int, request: Request, db: Session = Depends(get_db),
                   usuario: Usuario = Depends(pode_mudar)):
    regra = db.get(RegraVendaMilhas, regra_id)
    if regra is None:
        return voltar("/venda-milhas#precos")
    regra.ativa = not regra.ativa
    db.commit()
    return _voltar_ao_programa(regra.programa)


@rotas.post("/venda-milhas/regras/{regra_id}/excluir")
def excluir_regra(regra_id: int, request: Request, db: Session = Depends(get_db),
                  usuario: Usuario = Depends(pode_mudar)):
    regra = db.get(RegraVendaMilhas, regra_id)
    if regra is None:
        return voltar("/venda-milhas#precos")
    programa = regra.programa
    registrar(db, usuario, "venda_milhas", None,
              f"Venda de milhas: removeu a personalização {programa} {vm.descrever_regra(regra)}", ip_de(request))
    db.delete(regra)
    db.commit()
    avisar(request, "Personalização removida.")
    return _voltar_ao_programa(programa)


# ---------------------------------------------------------------- conversas com os compradores (mini chat)


def _personalizacoes(db: Session) -> dict:
    """O que o submenu "Personalizar" de cada programa mostra: as regras e as faixas (por grupo)."""
    regras_por_programa: dict[str, list] = {}
    for regra in db.scalars(select(RegraVendaMilhas).order_by(RegraVendaMilhas.id)):
        if not vm.eh_faixa(regra):
            regras_por_programa.setdefault(regra.programa, []).append(regra)
    faixas_json: dict[str, dict[str, list]] = {}
    for chave, lista in vm.faixas(db).items():
        programa, grupo = chave.split("|")
        faixas_json.setdefault(programa, {})[grupo] = lista
    return {"regras_por_programa": regras_por_programa, "faixas_json": faixas_json,
            "faixas_por_programa": {p: sum(len(v) for v in g.values()) for p, g in faixas_json.items()}}


def _comprador(db: Session, autor_id: int) -> CompradorMilhas | None:
    return db.scalar(select(CompradorMilhas).where(CompradorMilhas.autor_id == autor_id))


def _json(m: MensagemCompradorMilhas) -> dict:
    return {"id": m.id, "de": m.de, "onde": m.onde, "grupo": m.grupo_nome, "texto": m.texto, "situacao": m.situacao,
            "erro": m.erro, "por": m.enviado_por, "hora": m.criado_em.strftime("%H:%M"),
            "dia": m.criado_em.strftime("%d/%m/%Y"), "hoje": m.criado_em.date() == date.today()}


def _no_grupo(db: Session, comprador: CompradorMilhas) -> str | None:
    """O grupo onde dá para responder a pessoa (o último onde ela escreveu)."""
    ultima = db.scalar(select(MensagemCompradorMilhas).where(
        MensagemCompradorMilhas.comprador_id == comprador.id, MensagemCompradorMilhas.onde == "grupo",
        MensagemCompradorMilhas.de == "comprador", MensagemCompradorMilhas.grupo_id.is_not(None))
        .order_by(MensagemCompradorMilhas.id.desc()))
    return ultima.grupo_nome if ultima else None


@rotas.get("/venda-milhas/avisos")
def avisos(desde: str = "", pedidos: Inteiro = 0, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_ver)):
    """Os avisos de compradores (o MVO pergunta de 15 em 15 segundos, em qualquer tela). Sem `desde`, só devolve de
    onde começar a contar (agora). Cada resposta repete o último minuto e meio (`desde` volta um pouco): o que o
    robô gravou durante a consulta não se perde, e a tela não avisa duas vezes a mesma chave."""
    agora = datetime.now()
    try:
        inicio = datetime.fromisoformat(desde) if desde else None
    except ValueError:
        inicio = None
    eventos = []
    proximo = agora
    if inicio is not None:
        inicio = max(inicio, agora - timedelta(hours=6))
        eventos = vm.avisos(db, inicio, com_pedidos=bool(pedidos))
        proximo = min(agora, max(inicio, agora - timedelta(seconds=90)))
    return JSONResponse({"desde": proximo.isoformat(), "contador": vm.para_o_menu(db), "eventos": eventos},
                        headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------- avisos no aparelho (mesmo com o MVO fechado)

class InscricaoAparelho(BaseModel):
    endpoint: str = Field(max_length=2000)
    p256dh: str = Field(default="", max_length=200)
    auth: str = Field(default="", max_length=64)
    nome: str = Field(default="", max_length=200)
    pedidos: bool = False
    ativo: bool = True


class EnderecoAparelho(BaseModel):
    endpoint: str = Field(max_length=2000)


SEM_CACHE = {"Cache-Control": "no-store"}


@rotas.get("/venda-milhas/avisos/chave")
def avisos_chave(db: Session = Depends(get_db), usuario: Usuario = Depends(pode_ver)):
    """A chave pública que o navegador usa para inscrever o aparelho."""
    return JSONResponse({"chave": avisos_aparelho.chave_publica(db)}, headers=SEM_CACHE)


@rotas.post("/venda-milhas/avisos/aparelho")
def avisos_inscrever(dados: InscricaoAparelho, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_ver)):
    try:
        aparelho = avisos_aparelho.guardar(db, usuario, dados.endpoint, dados.p256dh, dados.auth, dados.nome,
                                           pedidos=dados.pedidos, ativo=dados.ativo)
    except avisos_aparelho.AparelhoInvalido as erro:
        return JSONResponse({"ok": False, "erro": str(erro)}, status_code=400, headers=SEM_CACHE)
    return JSONResponse({"ok": True, "id": aparelho.id}, headers=SEM_CACHE)


@rotas.post("/venda-milhas/avisos/aparelho/sair")
def avisos_sair(dados: EnderecoAparelho, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_ver)):
    return JSONResponse({"ok": avisos_aparelho.remover(db, usuario, dados.endpoint)}, headers=SEM_CACHE)


@rotas.post("/venda-milhas/avisos/aparelho/teste")
def avisos_teste(dados: EnderecoAparelho, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_ver)):
    """Manda uma notificação de teste para este aparelho (pelo mesmo caminho dos avisos de verdade)."""
    aparelho = avisos_aparelho.do_usuario(db, usuario, dados.endpoint)
    if aparelho is None:
        return JSONResponse({"ok": False, "erro": "este aparelho não está inscrito: ative de novo"}, status_code=404,
                            headers=SEM_CACHE)
    erro = avisos_aparelho.enviar(db, aparelho, avisos_aparelho.MENSAGEM_TESTE)
    db.commit()
    return JSONResponse({"ok": erro is None, "erro": erro}, headers=SEM_CACHE)


@rotas.get("/venda-milhas/conversas")
def conversas(request: Request, c: Inteiro = 0, todas: Inteiro = 0, db: Session = Depends(get_db),
              usuario: Usuario = Depends(pode_ver)):
    lista = vm.conversas(db, todas=bool(todas))
    escolhido = _comprador(db, c) if c else (lista[0] if lista else None)
    if escolhido is not None and escolhido not in lista:
        lista.insert(0, escolhido)
    if escolhido is not None:
        vm.marcar_lida(db, escolhido)
    ultimas = {}
    for comprador in lista:
        ultimas[comprador.id] = db.scalar(select(MensagemCompradorMilhas).where(
            MensagemCompradorMilhas.comprador_id == comprador.id).order_by(MensagemCompradorMilhas.id.desc()))
    return render(request, "mvo/venda_milhas_conversas.html", usuario, conversas=lista, escolhido=escolhido,
                  escolhido_bloqueado=bool(escolhido) and vm.esta_bloqueado(vm.bloqueados(db), escolhido.autor_id,
                                                                            escolhido.usuario),
                  aberta=bool(c), todas=bool(todas), nao_lidas=vm.nao_lidas(db), ultimas=ultimas, hoje=date.today(),
                  no_grupo=_no_grupo(db, escolhido) if escolhido else None, agendador=settings.coleta_automatica,
                  emissao=vm.estado_emissao(db, escolhido),
                  telegram_ok=bool(settings.telegram_api_id and settings.telegram_api_hash), pagina="venda_milhas")


@rotas.get("/venda-milhas/conversas/{autor_id}/novas")
def conversa_novas(autor_id: int, depois: Inteiro = 0, vendo: Inteiro = 0, db: Session = Depends(get_db),
                   usuario: Usuario = Depends(pode_ver)):
    """O que chegou na conversa aberta (a tela pergunta de poucos em poucos segundos) e como estão as mensagens
    mandadas pelo MVO (enviando, enviada, não enviada)."""
    comprador = _comprador(db, autor_id)
    if comprador is None:
        return JSONResponse({"erro": "Conversa não encontrada."}, status_code=404)
    novas = db.scalars(select(MensagemCompradorMilhas).where(
        MensagemCompradorMilhas.comprador_id == comprador.id, MensagemCompradorMilhas.id > depois)
        .order_by(MensagemCompradorMilhas.id)).all()
    nossas = db.scalars(select(MensagemCompradorMilhas).where(
        MensagemCompradorMilhas.comprador_id == comprador.id, MensagemCompradorMilhas.de == "agencia")
        .order_by(MensagemCompradorMilhas.id.desc()).limit(30)).all()
    if vendo:
        vm.marcar_lida(db, comprador)
    outras = {str(db.get(CompradorMilhas, cid).autor_id): n for cid, n in vm.nao_lidas(db).items() if cid != comprador.id}
    return {"mensagens": [_json(m) for m in novas], "estados": {str(m.id): _json(m) for m in nossas},
            "nao_lidas": outras}


@rotas.post("/venda-milhas/conversas/{autor_id}/enviar")
async def conversa_enviar(autor_id: int, request: Request, db: Session = Depends(get_db),
                          usuario: Usuario = Depends(pode_ver)):
    form = await request.form()
    texto = str(form.get("texto") or "").strip()[:4000]
    onde = "grupo" if form.get("onde") == "grupo" else "privado"
    pela_tela = request.headers.get("x-requested-with") == "fetch"
    comprador = _comprador(db, autor_id)
    erro = None if comprador and texto else "Escreva a mensagem." if comprador else "Conversa não encontrada."
    mensagem = None
    if not erro:
        try:
            mensagem = vm.enfileirar(db, comprador, texto, onde, usuario.nome)
        except ValueError as e:
            erro = str(e)
    if erro:
        if pela_tela:
            return JSONResponse({"erro": erro}, status_code=400)
        avisar(request, erro, "erro")
        return voltar(f"/venda-milhas/conversas?c={autor_id}")
    coleta.adiantar_venda_milhas()  # sai em segundos, sem esperar a próxima rodada
    if pela_tela:
        return {"mensagem": _json(mensagem)}
    return voltar(f"/venda-milhas/conversas?c={autor_id}")


@rotas.post("/venda-milhas/conversas/mensagens/{mensagem_id}/reenviar")
def conversa_reenviar(mensagem_id: int, request: Request, onde: str = Form(""), db: Session = Depends(get_db),
                      usuario: Usuario = Depends(pode_ver)):
    """Mensagem que não saiu: tenta de novo (no mesmo lugar, ou no grupo/no privado)."""
    mensagem = db.get(MensagemCompradorMilhas, mensagem_id)
    if mensagem is None or mensagem.de != "agencia" or mensagem.situacao != "falhou":
        return JSONResponse({"erro": "Esta mensagem não pode ser reenviada."}, status_code=400)
    try:
        mensagem = vm.reenviar(db, mensagem, onde or None)
    except ValueError as e:
        return JSONResponse({"erro": str(e)}, status_code=400)
    coleta.adiantar_venda_milhas()
    return {"mensagem": _json(mensagem)}


@rotas.post("/venda-milhas/conversas/{autor_id}/emitido")
async def conversa_emitido(autor_id: int, request: Request, db: Session = Depends(get_db),
                           usuario: Usuario = Depends(pode_ver)):
    """Emitiu para o comprador: o robô responde o pedido dele no grupo ("Emitido para @fulano") e o cartão fica como
    emitido."""
    form = await request.form()
    pela_tela = request.headers.get("x-requested-with") == "fetch"
    destino = str(form.get("voltar") or "")
    destino = destino if destino.startswith("/venda-milhas") else f"/venda-milhas/conversas?c={autor_id}"
    comprador = _comprador(db, autor_id)
    erro, mensagem = (None if comprador else "Conversa não encontrada."), None
    if comprador:
        try:
            mensagem = vm.avisar_emissao(db, comprador, usuario.nome)
        except ValueError as e:
            erro = str(e)
    if erro:
        if pela_tela:
            return JSONResponse({"erro": erro}, status_code=400)
        avisar(request, erro, "erro")
        return voltar(destino)
    coleta.adiantar_venda_milhas()  # sai em segundos, sem esperar a próxima rodada
    if pela_tela:
        return {"mensagem": _json(mensagem)}
    avisar(request, f"Emitido: o robô responde o pedido de {comprador.nome or 'comprador'} em {mensagem.grupo_nome} "
                    f"com “{mensagem.texto}”.")
    return voltar(destino)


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


# ---------------------------------------------------------------- bloqueados no robô (14/12)


@rotas.post("/venda-milhas/bloqueios")
async def bloquear(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_ver)):
    """O robô passa a ignorar a pessoa: não responde os pedidos dela nem cria "Querem comprar". Não mexe no Telegram."""
    form = await request.form()
    destino = destino_seguro(form.get("voltar"), "/venda-milhas#bloqueados")
    try:
        autor_id = int(str(form.get("autor_id") or "0").strip() or 0) or None
    except ValueError:
        autor_id = None
    try:
        item = vm.bloquear(db, autor_id, str(form.get("usuario") or ""), str(form.get("nome") or "") or None,
                           str(form.get("motivo") or "").strip() or None, usuario.nome)
    except ValueError as erro:
        avisar(request, str(erro), "erro")
        return voltar(destino)
    quem = item.nome or (f"@{item.usuario}" if item.usuario else f"id {item.autor_id}")
    registrar(db, usuario, "vm_bloqueio", f"telegram:{item.autor_id or item.usuario}", f"bloqueou {quem}"[:250], ip_de(request))
    db.commit()
    avisar(request, f"{quem} bloqueado no robô: ele não responde mais os pedidos dessa pessoa nem a mostra em “Querem comprar”. "
                    "No Telegram nada muda.")
    return voltar(destino)


@rotas.post("/venda-milhas/bloqueios/{bloqueio_id}/desbloquear")
def desbloquear(bloqueio_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_ver)):
    item = vm.desbloquear(db, bloqueio_id)
    if item is not None:
        quem = item.nome or (f"@{item.usuario}" if item.usuario else f"id {item.autor_id}")
        registrar(db, usuario, "vm_desbloqueio", f"telegram:{item.autor_id or item.usuario}", f"desbloqueou {quem}"[:250],
                  ip_de(request))
        db.commit()
        avisar(request, f"{quem} desbloqueado: o robô volta a responder os pedidos dessa pessoa.")
    return voltar("/venda-milhas#bloqueados")
