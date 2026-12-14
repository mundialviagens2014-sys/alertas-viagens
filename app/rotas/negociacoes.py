"""Negociação de milhas (Cadastro → Negociação Milhas): a lista, a ficha com a triagem, a leitura do print da
Oktoplus e a conclusão, que dá entrada no estoque. As regras ficam em app/mvo/negociacoes.py."""
from __future__ import annotations

import logging
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import ProgramaMilhas, Usuario
from ..models_mvo import (MODALIDADES_NEGOCIACAO, MOTIVOS_NEGOCIACAO, ORIGENS_NEGOCIACAO, STATUS_NEGOCIACAO,
                          NegociacaoMilhas)
from ..mvo import negociacoes as ng
from ..mvo.contas import ErroMVO, registrar, so_digitos
from ..mvo.mil import ler_mil
from ..web import avisar, exigir, ip_de, ler_data, ler_numero, limite_lista, pode as tem_permissao, render, voltar

rotas = APIRouter()
pode = exigir("milhas_operar", "custos")
MAX_IMAGENS = 4


def _texto(valor, limite: int = 160) -> str | None:
    return " ".join(str(valor or "").split())[:limite] or None


def _inteiro(valor) -> int | None:
    digitos = so_digitos(str(valor or ""))
    return int(digitos) if digitos else None


def _negociacao(db: Session, nid: int) -> NegociacaoMilhas:
    n = db.get(NegociacaoMilhas, nid)
    if n is None:
        raise HTTPException(404)
    return n


def _programas(db: Session) -> list[str]:
    return sorted(db.scalars(select(ProgramaMilhas.nome).where(ProgramaMilhas.ativo.is_not(False))), key=str.lower)


def _preencher(n: NegociacaoMilhas, form) -> None:
    """Passa o formulário para a negociação. Depois de concluída, o que mexe no estoque e no pagamento fica travado."""
    aberta = n.status != "concluida"
    if aberta:
        origem = str(form.get("origem") or "")
        n.origem = origem if origem in ORIGENS_NEGOCIACAO else n.origem or "oktoplus"
        modalidade = str(form.get("modalidade") or "")
        n.modalidade = modalidade if modalidade in MODALIDADES_NEGOCIACAO else n.modalidade or "antecipado"
        n.programa = _texto(form.get("programa"), 80)
        n.pontos = ler_mil(form.get("pontos"))
        n.valor = ler_numero(form.get("valor"))
        # a comissão da Oktoplus é uma porcentagem do valor da negociação
        n.comissao_pct = ler_numero(form.get("comissao_pct"))
        if n.comissao_pct is not None:
            n.comissao_pct = min(max(n.comissao_pct, 0.0), 100.0)
            n.comissao = round((n.valor or 0) * n.comissao_pct / 100, 2)
        else:
            n.comissao = None
        n.consulta_custo = ler_numero(form.get("consulta_custo"))
        n.vendedor_nome = _texto(form.get("vendedor_nome"))
        n.vendedor_cpf = so_digitos(str(form.get("vendedor_cpf") or ""))[:14] or None
        consulta = str(form.get("consulta_nome") or "")
        n.consulta_nome = consulta if consulta in ("limpo", "restricao") else None
        n.cpfs_usados = _inteiro(form.get("cpfs_usados"))
        n.pontuacao_confere = bool(form.get("pontuacao_confere"))
        n.sem_bloqueio = bool(form.get("sem_bloqueio"))
        teste = str(form.get("teste_emissao") or "")
        n.teste_emissao = teste if teste in ("sem_facial", "pede_facial") else None
        n.contrato_enviado = bool(form.get("contrato_enviado"))
        quando = ler_data(form.get("data_negociacao"))
        if quando and quando != n.data_negociacao.date():
            n.data_negociacao = datetime.combine(quando, n.data_negociacao.time())
    n.numero_op = so_digitos(str(form.get("numero_op") or ""))[:40] or (None if aberta else n.numero_op)
    n.vendedor_telefone = so_digitos(str(form.get("vendedor_telefone") or ""))[:30] or None
    n.chave_pix = _texto(form.get("chave_pix"))
    n.validade_pontos = ler_mil(form.get("validade_pontos"))
    n.validade_data = ler_data(form.get("validade_data"))
    n.observacao = str(form.get("observacao") or "").strip()[:4000] or None


@rotas.get("/negociacoes", response_class=HTMLResponse)
def lista(request: Request, status: str = "", origem: str = "", q: str = "", historico: str = "",
          db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    consulta = select(NegociacaoMilhas)
    # o histórico da planilha antiga fica à parte: só aparece no filtro dele ou numa busca
    if historico == "pendentes":
        consulta = consulta.where(NegociacaoMilhas.ref_importacao.is_not(None), NegociacaoMilhas.pagamento_planilha == "pendente")
    elif historico == "sem_ligacao":
        consulta = consulta.where(NegociacaoMilhas.ref_importacao.is_not(None), NegociacaoMilhas.pagamento_planilha == "pendente",
                                  NegociacaoMilhas.conta_id.is_(None))
    elif historico:
        consulta = consulta.where(NegociacaoMilhas.historico.is_(True))
    elif not q.strip():
        consulta = consulta.where(NegociacaoMilhas.historico.is_not(True))
    if status in STATUS_NEGOCIACAO:
        consulta = consulta.where(NegociacaoMilhas.status == status)
    elif status == "abertas":
        consulta = consulta.where(NegociacaoMilhas.status.in_(("aguardando", "andamento")))
    if origem in ORIGENS_NEGOCIACAO:
        consulta = consulta.where(NegociacaoMilhas.origem == origem)
    if q.strip():
        termo = f"%{q.strip()}%"
        digitos = so_digitos(q)
        filtros = [NegociacaoMilhas.vendedor_nome.ilike(termo), NegociacaoMilhas.numero_op.ilike(termo)]
        if digitos:
            filtros.append(NegociacaoMilhas.vendedor_cpf.like(f"%{digitos}%"))
        consulta = consulta.where(or_(*filtros))
    lim = limite_lista(request)
    # as que esperam contato primeiro, depois as em andamento, depois o resto
    negociacoes = db.scalars(consulta.order_by(
        (NegociacaoMilhas.status == "aguardando").desc(), (NegociacaoMilhas.status == "andamento").desc(),
        NegociacaoMilhas.data_negociacao.desc()).limit(lim + 1)).all()
    # entre as que esperam contato, a que espera há mais tempo vem na frente
    esperando = sorted((n for n in negociacoes if n.status == "aguardando"), key=lambda n: n.data_negociacao)
    negociacoes = esperando + [n for n in negociacoes if n.status != "aguardando"]
    from ..mvo.pagamentos_milhas import validades_proximas

    return render(request, "mvo/negociacoes.html", usuario, negociacoes=negociacoes, numeros=ng.conversao(db),
                  validades=validades_proximas(db), historico=historico, hist=ng.historico_em_numeros(db),
                  prejuizo=_prejuizo(db), nomes_ligacao=ng.NOMES_LIGACAO,
                  pode_importar=tem_permissao(usuario, "configurar"),
                  status=status, origem=origem, q=q, origens=ORIGENS_NEGOCIACAO, status_neg=STATUS_NEGOCIACAO,
                  modalidades=MODALIDADES_NEGOCIACAO, motivos=MOTIVOS_NEGOCIACAO, agora=datetime.now())


def _prejuizo(db: Session) -> dict:
    from datetime import date, timedelta

    from ..mvo.validade import prejuizo

    return prejuizo(db, date.today() - timedelta(days=365))


@rotas.get("/negociacoes/vendedores", response_class=HTMLResponse)
def vendedores(request: Request, q: str = "", minimo: str = "", db: Session = Depends(get_db),
               usuario: Usuario = Depends(pode)):
    """Quem vende milhas com recorrência: para fidelizar os que voltam e chamar os que estão no tempo de voltar."""
    todos = ng.vendedores(db)
    minimo = max(1, min(_inteiro(minimo) or 2, 50))
    termo = q.strip().lower()
    digitos = so_digitos(q)
    lista = [v for v in todos if v["vendas"] >= minimo
             and (not termo or termo in (v["nome"] or "").lower() or (digitos and digitos in (v["cpf"] or "")))]
    recorrentes = [v for v in todos if v["vendas"] >= 2]
    intervalos = sorted(v["intervalo"] for v in recorrentes if v["intervalo"])
    resumo = {"vendedores": len(todos), "recorrentes": len(recorrentes),
              "pontos_recorrentes": sum(v["pontos"] for v in recorrentes), "pontos": sum(v["pontos"] for v in todos),
              "intervalo": intervalos[len(intervalos) // 2] if intervalos else None,
              "na_hora": sum(1 for v in recorrentes if v["atrasado"] and v["sem_vender"] <= 365)}
    lim = limite_lista(request)
    return render(request, "mvo/negociacoes_vendedores.html", usuario, pagina="negociacoes", lista=lista[:lim + 1],
                  resumo=resumo, q=q, minimo=minimo)


@rotas.post("/negociacoes/{nid:int}/ligar")
async def ligar(nid: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    """Liga à mão uma pendente da planilha à conta do MVO (quando o cruzamento automático não achou)."""
    from ..models_mvo import ContaPrograma

    n = _negociacao(db, nid)
    form = await request.form()
    conta = db.get(ContaPrograma, _inteiro(form.get("conta_id")) or 0)
    if not n.ref_importacao or n.conta_id or n.pagamento_planilha != "pendente" or conta is None or not n.pontos or not n.valor:
        avisar(request, "Escolha a conta do MVO desta negociação (ela precisa ter milhas e valor na planilha).", "erro")
        return voltar(f"/negociacoes/{nid}")
    ng.ligar_a_conta(db, n, conta, "manual", conta.colaborador.nome)
    registrar(db, usuario, "negociacao", f"negociacao:{n.id}",
              f"Ligou a negociação nº {n.id} (planilha) à conta de {conta.colaborador.nome} ({conta.programa})", ip_de(request))
    db.commit()
    avisar(request, "Negociação ligada à conta: as saídas desde a data da compra viraram contas em Milhas a pagar.")
    return voltar(f"/negociacoes/{nid}")


def _ficha(request: Request, db: Session, usuario: Usuario, n: NegociacaoMilhas, status_code: int = 200):
    from ..models_mvo import AjusteNegociacao
    from ..mvo import pagamentos_milhas as pm

    sit, ajustes = None, []
    if n.id and n.status == "concluida" and not n.historico:
        sit = pm.situacao(db, n)
        ajustes = db.scalars(select(AjusteNegociacao).where(AjusteNegociacao.negociacao_id == n.id)
                             .order_by(AjusteNegociacao.criado_em.desc())).all()
    contas_para_ligar = []
    if n.id and n.ref_importacao and not n.conta_id and n.pagamento_planilha == "pendente":
        from ..models_mvo import Colaborador, ContaPrograma

        contas_para_ligar = db.execute(select(ContaPrograma.id, Colaborador.nome, ContaPrograma.programa)
                                       .join(Colaborador, Colaborador.id == ContaPrograma.colaborador_id)
                                       .where(ContaPrograma.programa == n.programa).order_by(Colaborador.nome)).all()
    resposta = render(request, "mvo/negociacao.html", usuario, pagina="negociacoes", n=n, programas=_programas(db),
                      contas_para_ligar=contas_para_ligar, nomes_ligacao=ng.NOMES_LIGACAO,
                      origens=ORIGENS_NEGOCIACAO, status_neg=STATUS_NEGOCIACAO, modalidades=MODALIDADES_NEGOCIACAO,
                      motivos=MOTIVOS_NEGOCIACAO, falta=ng.pendencias(n) if n.status != "concluida" else [],
                      alertas=ng.alertas(n), eh_smiles=ng.eh_smiles(n), consulta_obrigatoria=ng.consulta_obrigatoria(n),
                      sit=sit, ajustes=ajustes)
    resposta.status_code = status_code
    return resposta


@rotas.get("/negociacoes/nova", response_class=HTMLResponse)
def nova(request: Request, origem: str = "whatsapp", db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    n = NegociacaoMilhas(origem=origem if origem in ORIGENS_NEGOCIACAO else "whatsapp", status="andamento",
                         modalidade="antecipado", data_negociacao=datetime.now(), pontuacao_confere=False,
                         sem_bloqueio=False, contrato_enviado=False)
    return _ficha(request, db, usuario, n)


@rotas.post("/negociacoes/nova")
async def criar(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    form = await request.form()
    n = NegociacaoMilhas(status="andamento", data_negociacao=datetime.now(), contato_em=datetime.now(), usuario=usuario.nome)
    _preencher(n, form)
    if not n.vendedor_nome and not n.numero_op:
        avisar(request, "Informe o nome do vendedor ou o número da operação.", "erro")
        return _ficha(request, db, usuario, n, 400)
    if n.numero_op and n.numero_op in ng.ja_registradas(db, [n.numero_op]):
        avisar(request, f"A operação {n.numero_op} já está registrada.", "erro")
        return _ficha(request, db, usuario, n, 400)
    db.add(n)
    db.flush()
    registrar(db, usuario, "negociacao", f"negociacao:{n.id}", f"Registrou a negociação nº {n.id}", ip_de(request))
    db.commit()
    avisar(request, "Negociação registrada.")
    return voltar(f"/negociacoes/{n.id}")


@rotas.get("/negociacoes/{nid:int}", response_class=HTMLResponse)
def ver(nid: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    return _ficha(request, db, usuario, _negociacao(db, nid))


@rotas.post("/negociacoes/{nid:int}")
async def salvar(nid: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    n = _negociacao(db, nid)
    form = await request.form()
    acao = str(form.get("acao") or "salvar")
    _preencher(n, form)
    try:
        if acao == "contato":
            ng.iniciar_contato(n)
            avisar(request, "Contato iniciado: a negociação está em andamento.")
        elif acao == "concluir":
            db.flush()
            ng.concluir(db, n, usuario.nome)
            registrar(db, usuario, "negociacao", f"negociacao:{n.id}",
                      f"Concluiu a negociação nº {n.id}: {n.pontos} pontos de {n.programa} entraram no estoque", ip_de(request))
            avisar(request, "Negociação concluída: as milhas entraram no estoque. Cadastre o login e a senha na conta.")
        elif acao == "nao_fechar":
            ng.nao_fechar(n, str(form.get("motivo") or ""), form.get("motivo_detalhe"))
            registrar(db, usuario, "negociacao", f"negociacao:{n.id}", f"Marcou a negociação nº {n.id} como não fechada",
                      ip_de(request))
            avisar(request, "Negociação marcada como não fechada.")
        elif acao == "reabrir":
            ng.reabrir(n)
            avisar(request, "Negociação reaberta.")
        else:
            avisar(request, "Negociação salva.")
    except ErroMVO as erro:
        db.commit()   # o que foi digitado fica salvo; só a ação não aconteceu
        avisar(request, str(erro), "erro")
        return voltar(f"/negociacoes/{n.id}")
    db.commit()
    return voltar(f"/negociacoes/{n.id}")


@rotas.post("/negociacoes/{nid:int}/excluir")
def excluir(nid: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    n = _negociacao(db, nid)
    if n.status == "concluida":
        avisar(request, "Negociação concluída não se exclui: as milhas já entraram no estoque.", "erro")
        return voltar(f"/negociacoes/{n.id}")
    registrar(db, usuario, "negociacao", f"negociacao:{n.id}", f"Excluiu a negociação nº {n.id}", ip_de(request))
    db.delete(n)
    db.commit()
    avisar(request, "Negociação excluída.")
    return voltar("/negociacoes")


# ---------------------------------------------------------------- print da Oktoplus


@rotas.post("/negociacoes/print", response_class=HTMLResponse)
async def print_oktoplus(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    """Lê o print da lista da Oktoplus e mostra as linhas para conferir. Nada é gravado aqui."""
    from .. import ia
    from ..leitura import TAMANHO_MAX_IMAGEM
    form = await request.form()
    imagens = []
    for arquivo in form.getlist("imagens")[:MAX_IMAGENS]:
        if not hasattr(arquivo, "read"):
            continue
        dados = await arquivo.read()
        if dados and len(dados) <= TAMANHO_MAX_IMAGEM:
            imagens.append(_imagem_para_leitura(dados, arquivo.content_type))
    erro = None
    if not imagens:
        erro = "Envie ou cole o print da lista da Oktoplus (imagem de até 8 MB)."
    elif not ia.configurada():
        erro = "A leitura de imagens precisa da chave da IA nas variáveis do Render."
    elif not ia.cota_disponivel(db):
        erro = "A cota gratuita de leituras por IA acabou por hoje. Registre à mão ou tente amanhã."
    linhas: list[dict] = []
    if not erro:
        try:
            linhas = ng.ler_print(imagens)
            ia.registrar_uso(db)
        except ia.CotaExcedida:
            erro = "A cota gratuita de leituras por IA acabou por hoje. Registre à mão ou tente amanhã."
        except Exception as falha:  # rede, resposta estranha
            logging.getLogger(__name__).warning("Leitura do print da Oktoplus falhou: %r", falha)
            erro = "Não consegui ler a imagem agora. Tente de novo ou registre à mão."
        if not erro and not linhas:
            erro = "Não achei negociações nessa imagem. Confira se é a lista da Oktoplus e se está legível."
    if erro:
        avisar(request, erro, "erro")
        return voltar("/negociacoes")
    repetidas = ng.ja_registradas(db, [l["numero_op"] for l in linhas])
    return render(request, "mvo/negociacoes_print.html", usuario, pagina="negociacoes", linhas=linhas, repetidas=repetidas,
                  programas=_programas(db), modalidades=MODALIDADES_NEGOCIACAO)


def _imagem_para_leitura(dados: bytes, mime: str | None) -> tuple[bytes, str]:
    """JPEG com até 2200 px de lado: o print tem letras pequenas e a redução padrão (1280 px) apaga os números."""
    try:
        from io import BytesIO

        from PIL import Image, ImageOps

        img = ImageOps.exif_transpose(Image.open(BytesIO(dados))).convert("RGB")
        img.thumbnail((2200, 2200))
        saida = BytesIO()
        img.save(saida, "JPEG", quality=88)
        return saida.getvalue(), "image/jpeg"
    except Exception:
        return dados, mime or "image/jpeg"


@rotas.post("/negociacoes/importar")
async def importar(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(exigir("configurar"))):
    """O histórico da planilha antiga (a versão limpa). Só o Administrador; não mexe no estoque nem nas contas a pagar."""
    form = await request.form()
    arquivo = form.get("planilha")
    dados = await arquivo.read() if arquivo is not None and hasattr(arquivo, "read") else b""
    if not dados or len(dados) > 15 * 1024 * 1024:
        avisar(request, "Envie a planilha limpa em Excel (.xlsx), de até 15 MB.", "erro")
        return voltar("/negociacoes")
    try:
        r = ng.importar_planilha(db, dados, usuario.nome)
    except ErroMVO as erro:
        db.rollback()
        avisar(request, str(erro), "erro")
        return voltar("/negociacoes")
    registrar(db, usuario, "negociacao", "negociacoes:importar",
              f"Importou o histórico da planilha: {r['criadas']} negociações ({r['repetidas']} já estavam)", ip_de(request))
    db.commit()
    c = r["cruzamento"]
    ligadas = c["cpf"] + c["nome"] + c["manual"]
    sem = sum(c.values()) - ligadas
    avisar(request, f"Histórico importado: {r['criadas']} negociações novas ({r['com_observacao']} com inconsistência anotada "
                    f"nas observações). Pendentes de novembro/2026 em diante: {r['pendentes']}. Neste cruzamento, {ligadas} "
                    f"foram ligadas a contas do MVO ({c['cpf']} pelo CPF, {c['nome']} pelo nome)"
                    + (f" e {sem} ficaram sem ligação ({c['sem_conta']} sem conta, {c['ambigua']} com mais de uma conta "
                       f"parecida, {c['ja_existe']} já estavam no sistema novo, {c['sem_dados']} sem milhas ou valor)" if sem else "")
                    + "."
           + (f" {r['repetidas']} já estavam importadas." if r["repetidas"] else "")
           + (f" {r['sem_dados']} linhas sem nome ficaram de fora." if r["sem_dados"] else ""),
           "ok" if r["criadas"] or r["repetidas"] else "erro")
    return voltar("/negociacoes?historico=pendentes")


@rotas.post("/negociacoes/ler-ficha")
async def ler_ficha(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    """Lê o print de uma negociação e devolve os campos para a ficha. Nada é gravado aqui: a pessoa confere e salva."""
    from .. import ia
    from ..leitura import TAMANHO_MAX_IMAGEM

    form = await request.form()
    imagens = []
    for arquivo in form.getlist("imagens")[:MAX_IMAGENS]:
        if hasattr(arquivo, "read"):
            dados = await arquivo.read()
            if dados and len(dados) <= TAMANHO_MAX_IMAGEM:
                imagens.append(_imagem_para_leitura(dados, arquivo.content_type))
    if not imagens:
        return JSONResponse({"erro": "Envie ou cole uma imagem de até 8 MB."}, status_code=400)
    if not ia.configurada():
        return JSONResponse({"erro": "A leitura de imagens precisa da chave da IA nas variáveis do Render."}, status_code=400)
    if not ia.cota_disponivel(db):
        return JSONResponse({"erro": "A cota gratuita de leituras por IA acabou por hoje. Preencha à mão."}, status_code=429)
    try:
        campos = ng.ler_ficha(imagens, _programas(db))
        ia.registrar_uso(db)
    except ia.CotaExcedida:
        return JSONResponse({"erro": "A cota gratuita de leituras por IA acabou por hoje. Preencha à mão."}, status_code=429)
    except Exception as falha:  # rede, resposta estranha
        logging.getLogger(__name__).warning("Leitura do print da negociação falhou: %r", falha)
        return JSONResponse({"erro": "Não consegui ler a imagem agora. Tente de novo ou preencha à mão."}, status_code=502)
    if not campos:
        return JSONResponse({"erro": "Não achei dados de negociação nessa imagem."}, status_code=422)
    return JSONResponse({"campos": campos})


@rotas.post("/negociacoes/print/confirmar")
async def confirmar_print(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    form = await request.form()
    total = min(_inteiro(form.get("total")) or 0, 60)
    criadas = puladas = 0
    for i in range(total):
        if not form.get(f"usar_{i}"):
            continue
        op = so_digitos(str(form.get(f"numero_op_{i}") or ""))[:40]
        pontos = ler_mil(form.get(f"pontos_{i}"))
        if not op or not pontos or op in ng.ja_registradas(db, [op]):
            puladas += 1
            continue
        try:
            quando = datetime.strptime(str(form.get(f"data_{i}") or ""), "%Y-%m-%dT%H:%M")
        except ValueError:
            quando = datetime.now()
        modalidade = str(form.get(f"modalidade_{i}") or "")
        db.add(NegociacaoMilhas(
            origem="oktoplus", numero_op=op, data_negociacao=quando, status="aguardando",
            modalidade=modalidade if modalidade in MODALIDADES_NEGOCIACAO else "uso_curto",
            programa=_texto(form.get(f"programa_{i}"), 80), pontos=pontos, valor=ler_numero(form.get(f"valor_{i}")),
            vendedor_nome=_texto(form.get(f"vendedor_{i}")), usuario=usuario.nome))
        db.flush()
        criadas += 1
    if criadas:
        registrar(db, usuario, "negociacao", "negociacoes:print", f"Trouxe {criadas} negociação(ões) do print da Oktoplus",
                  ip_de(request))
    db.commit()
    avisar(request, f"{criadas} negociação(ões) na lista de contatos pendentes."
           + (f" {puladas} ficaram de fora (já registradas ou sem dados)." if puladas else ""),
           "ok" if criadas else "erro")
    return voltar("/negociacoes?status=aguardando")
