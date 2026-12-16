"""Manager: página inicial (painel), clientes (compradores) e comissões por vendedor."""
from datetime import date, datetime, time, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import extract, or_, select
from sqlalchemy.orm import Session, selectinload

from .. import busca
from .. import colunas as col_
from ..database import get_db
from ..exportar import ZIP, Coluna, exportar, quer_planilha, sim_nao
from ..models import Cliente, Usuario
from ..models_mvo import CompraExterna, ContaPrograma, Contrato, Emissao, Lancamento, PedidoEmissao
from ..mvo.comissoes import (
    BASES,
    METAS,
    OPCOES_BASE,
    OPCOES_META,
    descrever_regra,
    comissoes_do_mes,
    dias_ate_o_fim,
    emissoes_da_pessoa,
    emissoes_entre,
    linhas_por_emissor,
    linhas_por_vendedor,
    meta_de,
    metas_da_equipe,
    totais as totais_comissoes,
    em_csv,
    intervalo_do_mes,
    ler_mes,
    mes_vizinho,
    nome_do_mes,
    planilha,
    usuarios_por_id,
)
from ..mvo.contas import registrar, resumo_por_programa, so_digitos
from ..mvo.emissoes import contas_negativas, so_as_visiveis, ve_todas
from ..mvo.pagamentos_milhas import validades_proximas
from ..permissoes import pode
from ..servicos import ajustar_nome, normalizar_telefone
from ..web import avisar, checar_exportar, exigir, ip_de, ler_data, ler_numero, render, voltar

rotas = APIRouter()
pode_ver = exigir("milhas_ver")
pode_operar = exigir("milhas_ver", "milhas_operar")
pode_ver_equipe = exigir("milhas_ver", "comissoes_equipe")      # as comissões, metas e emissões de toda a equipe
pode_definir_comissao = exigir("milhas_ver", "comissoes_definir")  # o percentual e a meta de cada pessoa


def _texto(valor) -> str | None:
    valor = (valor or "").strip() if isinstance(valor, str) else ""
    return valor or None


# ---------------------------------------------------------------- início do Manager


@rotas.get("/manager", response_class=HTMLResponse)
def painel(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_ver)):
    """Início do Manager. Quem vê as emissões de todos (o Administrador) tem os números da agência; os outros,
    os próprios: as emissões em que venderam ou emitiram, a parte deles nas vendas e as últimas emissões deles."""
    hoje = date.today()
    inicio, fim = intervalo_do_mes(hoje.year, hoje.month)
    do_mes = emissoes_entre(db, inicio, fim, completas=False)
    usuarios = usuarios_por_id(db)
    vendas, emitiram = linhas_por_vendedor(do_mes, usuarios), linhas_por_emissor(do_mes, usuarios)
    minha_linha = next((l for l in vendas if l.vendedor_id == usuario.id), None)
    meu_emissor = next((l for l in emitiram if l.usuario_id == usuario.id), None)
    da_agencia = ve_todas(usuario)
    if da_agencia:
        mes = {
            "emissoes": len(do_mes),
            "passageiros": sum(e.qtd_passageiros or 0 for e in do_mes),
            "pontos": sum(e.pontos or 0 for e in do_mes if e.forma == "programa_proprio"),
            "vendido": round(sum(e.preco_venda or 0 for e in do_mes), 2),
            "lucro": round(sum(e.lucro or 0 for e in do_mes if e.lucro is not None), 2),
        }
    else:
        minhas = [i.emissao for i in emissoes_da_pessoa(minha_linha, meu_emissor)]
        mes = {
            "emissoes": len(minhas),
            "passageiros": sum(e.qtd_passageiros or 0 for e in minhas),
            "pontos": sum(e.pontos or 0 for e in minhas if e.forma == "programa_proprio"),
            "vendido": minha_linha.vendido if minha_linha else 0.0,
            "lucro": minha_linha.lucro if minha_linha else 0.0,
        }
    # as comissões da equipe são de quem pode vê-las; cada pessoa vê a sua
    mes["comissoes"] = round(sum(l.comissao or 0 for l in vendas), 2) if pode(usuario, "comissoes_equipe") else None
    mes["minha_comissao"] = ((minha_linha.comissao if minha_linha else 0.0) or 0.0) if _mostra_comissao(usuario) else None
    ultimas = db.scalars(so_as_visiveis(
        select(Emissao).options(selectinload(Emissao.conta).selectinload(ContaPrograma.colaborador)), usuario)
        .order_by(Emissao.data_emissao.desc(), Emissao.id.desc()).limit(8)
    ).all()
    a_creditar = db.scalars(
        select(Lancamento).where(Lancamento.status == "ativo", Lancamento.data_efetivacao > hoje)
        .options(selectinload(Lancamento.conta).selectinload(ContaPrograma.colaborador))
        .order_by(Lancamento.data_efetivacao).limit(8)
    ).all()
    pedidos = db.scalars(
        select(PedidoEmissao).where(PedidoEmissao.status == "aguardando")
        .options(selectinload(PedidoEmissao.agencia), selectinload(PedidoEmissao.cliente))
        .order_by(PedidoEmissao.criado_em).limit(8)
    ).all()
    contratos = db.scalars(select(Contrato).where(Contrato.status == "ativo", Contrato.data_vencimento.is_not(None),
                                                  Contrato.data_vencimento <= hoje + timedelta(days=30))).all()
    compras = db.scalars(select(CompraExterna).where(CompraExterna.status.in_(["pendente", "paga"]))).all()
    avisos_manager = {
        "contratos_vencidos": sum(1 for k in contratos if k.vencido),
        "contratos_vencem": sum(1 for k in contratos if not k.vencido),
        "compras_receber": sum(1 for c in compras), "pontos_receber": sum(c.pontos or 0 for c in compras),
        "compras_vencidas": sum(1 for c in compras if c.status == "pendente" and c.vencimento and c.vencimento < hoje),
        "negativas": contas_negativas(db),   # contas usadas além do saldo: alguém precisa lançar os pontos
        "validades": validades_proximas(db, hoje),   # milhas compradas perto de vencer: emitir nelas primeiro
        "pendencias": [], "paradas": None,
    }
    if pode(usuario, "milhas_operar", "custos"):   # pendências das contas: as da pessoa; o Administrador vê todas
        from ..mvo import paradas

        minhas = paradas.pendencias_abertas(db, None if pode(usuario, "pagamentos_aprovar") else usuario)
        avisos_manager["pendencias"] = [(p, paradas.falta_para(p.prazo, hoje)) for p in minhas
                                        if (p.prazo - hoje).days <= 7]
        avisos_manager["paradas"] = paradas.resumo(paradas.levantar(db, hoje=hoje))
    return render(request, "mvo/painel.html", usuario, programas=resumo_por_programa(db), mes=mes,
                  nome_mes=nome_do_mes(hoje.year, hoje.month), ultimas=ultimas, a_creditar=a_creditar,
                  mes_atual=f"{hoje.year:04d}-{hoje.month:02d}", pedidos=pedidos, agora=datetime.now(),
                  avisos_manager=avisos_manager,
                  minha_meta=meta_de(usuario, minha_linha, meu_emissor.quantidade if meu_emissor else 0),
                  dias_restantes=dias_ate_o_fim(hoje.year, hoje.month), da_agencia=da_agencia)


# ---------------------------------------------------------------- clientes (quem compra passagens)


def _totais_por_cliente(db: Session, usuario: Usuario, ids: list[int] | None = None) -> dict[int, dict]:
    """O que cada cliente comprou. Quem não vê as emissões dos colegas tem só as próprias na conta."""
    consulta = so_as_visiveis(select(Emissao).where(Emissao.status == "ativa", Emissao.cliente_id.is_not(None)), usuario)
    if ids is not None:
        consulta = consulta.where(Emissao.cliente_id.in_(ids or [0]))
    totais: dict[int, dict] = {}
    for e in db.scalars(consulta):
        t = totais.setdefault(e.cliente_id, {"emissoes": 0, "passageiros": 0, "vendido": 0.0, "lucro": 0.0,
                                             "ultima": None})
        t["emissoes"] += 1
        t["passageiros"] += e.qtd_passageiros or 0
        t["vendido"] += e.preco_venda or 0
        t["lucro"] += e.lucro or 0
        if t["ultima"] is None or e.data_emissao > t["ultima"]:
            t["ultima"] = e.data_emissao
    return totais


@rotas.get("/manager/clientes", response_class=HTMLResponse)
def lista_clientes(request: Request, q: str = "", ver: str = "todos", ordem: str = "nome", classificacao: str = "",
                   aniversario: str = "", cadastro: str = "", formato: str = "",
                   db: Session = Depends(get_db), usuario: Usuario = Depends(pode_ver)):
    consulta = select(Cliente).order_by(Cliente.nome)
    consulta = busca.aplicar(consulta, q, [Cliente.nome, Cliente.email, Cliente.observacoes, Cliente.classificacao],
                             [Cliente.telefone, Cliente.documento])
    if classificacao:
        consulta = consulta.where(Cliente.classificacao == classificacao)
    if aniversario in ("mes", "proximo"):
        hoje = date.today()
        mes = hoje.month if aniversario == "mes" else hoje.month % 12 + 1
        consulta = consulta.where(extract("month", Cliente.data_nascimento) == mes)
    if busca.desde(cadastro):
        consulta = consulta.where(Cliente.criado_em >= busca.desde(cadastro))
    if ver == "inativos":
        consulta = consulta.where(Cliente.ativo.is_(False))
    elif ver != "todos":
        consulta = consulta.where(Cliente.ativo.is_(True))
    planilha = quer_planilha(formato)
    if planilha:
        checar_exportar(usuario)
    clientes = db.scalars(consulta if planilha else consulta.limit(3000)).all()
    totais = _totais_por_cliente(db, usuario)
    if ver == "compraram":
        clientes = [c for c in clientes if c.id in totais]
    if ordem == "vendido":
        clientes.sort(key=lambda c: -totais.get(c.id, {}).get("vendido", 0))
    elif ordem == "recentes":
        clientes.sort(key=lambda c: totais.get(c.id, {}).get("ultima") or datetime.min, reverse=True)
    if planilha:
        def total(campo):
            return lambda c: totais.get(c.id, {}).get(campo)

        colunas = [
            Coluna("Nome", lambda c: c.nome), Coluna("Telefone", lambda c: col_.telefone(c.telefone)),
            Coluna("E-mail", lambda c: c.email), Coluna("CPF / CNPJ", lambda c: col_.documento(c.documento)),
            Coluna("Nascimento", lambda c: c.data_nascimento, "data"), Coluna("Classificação", lambda c: c.classificacao),
            Coluna("Emissões", lambda c: totais.get(c.id, {}).get("emissoes", 0)),
            Coluna("Passageiros", lambda c: totais.get(c.id, {}).get("passageiros", 0)),
            Coluna("Total comprado", total("vendido"), "dinheiro"),
        ]
        if pode(usuario, "custos"):
            colunas.append(Coluna("Lucro", total("lucro"), "dinheiro"))
        colunas += [Coluna("Última emissão", total("ultima"), "data"),
                    Coluna("Autorizou WhatsApp", lambda c: sim_nao(c.consentimento)),
                    Coluna("Situação", lambda c: col_.situacao(c.ativo)), Coluna("Observações", lambda c: c.observacoes),
                    Coluna("Cadastrado em", lambda c: c.criado_em, "data")]
        return exportar(request, db, usuario, "Clientes", colunas, clientes)
    resumo = {
        "clientes": len(clientes),
        "compraram": sum(1 for c in clientes if c.id in totais),
        "vendido": round(sum(totais.get(c.id, {}).get("vendido", 0) for c in clientes), 2),
    }
    filtrando = bool(q.strip() or ver != "todos" or ordem != "nome" or classificacao or aniversario or cadastro)
    return render(request, "mvo/clientes_manager.html", usuario, clientes=clientes, totais=totais, q=q, ver=ver,
                  ordem=ordem, resumo=resumo, classificacao=classificacao, aniversario=aniversario, cadastro=cadastro,
                  filtrando=filtrando)


def _dados_cliente(form) -> dict:
    tel = so_digitos(form.get("telefone"))
    return {
        "nome": ajustar_nome(form.get("nome") or ""),
        "telefone": normalizar_telefone(tel) if tel else "",
        "email": _texto(form.get("email")),
        "documento": so_digitos(form.get("documento")) or None,
        "data_nascimento": ler_data(form.get("data_nascimento")),
        "classificacao": _texto(form.get("classificacao")),
        "observacoes": _texto(form.get("observacoes")),
    }


def _erro_cliente(db: Session, dados: dict, exceto: int | None = None) -> str | None:
    if not dados["nome"]:
        return "Informe o nome."
    if len(dados["telefone"]) < 10:
        return "Informe o WhatsApp com DDD (o cadastro de clientes é o mesmo dos alertas)."
    if dados["documento"] and len(dados["documento"]) not in (11, 14):
        return "O CPF precisa ter 11 números (CNPJ, 14)."
    consulta = select(Cliente).where(Cliente.telefone == dados["telefone"])
    if exceto:
        consulta = consulta.where(Cliente.id != exceto)
    outro = db.scalar(consulta)
    if outro:
        return f"Esse WhatsApp já é de {outro.nome}."
    return None


@rotas.get("/manager/clientes/novo", response_class=HTMLResponse)
def novo_cliente(request: Request, usuario: Usuario = Depends(pode_operar)):
    return render(request, "mvo/cliente_manager_form.html", usuario, dados={})


@rotas.post("/manager/clientes/novo")
async def criar_cliente(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_operar)):
    form = await request.form()
    dados = _dados_cliente(form)
    erro = _erro_cliente(db, dados)
    if erro:
        avisar(request, erro, "erro")
        return render(request, "mvo/cliente_manager_form.html", usuario, dados=dados)
    cliente = Cliente(**dados, consentimento=form.get("consentimento") == "true", ativo=True)
    db.add(cliente)
    db.flush()
    registrar(db, usuario, "cliente_salvo", f"cliente:{cliente.id}", cliente.nome, ip_de(request))
    db.commit()
    avisar(request, f"Cliente {cliente.nome} cadastrado.")
    return voltar(f"/manager/clientes/{cliente.id}")


@rotas.get("/manager/clientes/{cliente_id}", response_class=HTMLResponse)
def ver_cliente(cliente_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_ver)):
    cliente = db.get(Cliente, cliente_id)
    if not cliente:
        raise HTTPException(404)
    emissoes = db.scalars(
        so_as_visiveis(select(Emissao).where(Emissao.cliente_id == cliente.id), usuario)
        .options(selectinload(Emissao.passageiros), selectinload(Emissao.conta).selectinload(ContaPrograma.colaborador))
        .order_by(Emissao.data_emissao.desc())
    ).all()
    totais = _totais_por_cliente(db, usuario, [cliente.id]).get(cliente.id, {"emissoes": 0, "passageiros": 0, "vendido": 0,
                                                                     "lucro": 0, "ultima": None})
    passageiros: dict[str, dict] = {}
    for e in emissoes:
        if e.status != "ativa":
            continue
        for p in e.passageiros:
            chave = so_digitos(p.cpf) or p.nome.lower()
            passageiros.setdefault(chave, {"nome": p.nome, "cpf": p.cpf, "viagens": 0})["viagens"] += 1
    return render(request, "mvo/cliente_manager.html", usuario, cliente=cliente, emissoes=emissoes, totais=totais,
                  passageiros=sorted(passageiros.values(), key=lambda p: -p["viagens"]))


@rotas.post("/manager/clientes/{cliente_id}")
async def editar_cliente(cliente_id: int, request: Request, db: Session = Depends(get_db),
                         usuario: Usuario = Depends(pode_operar)):
    cliente = db.get(Cliente, cliente_id)
    if not cliente:
        raise HTTPException(404)
    form = await request.form()
    dados = _dados_cliente(form)
    erro = _erro_cliente(db, dados, exceto=cliente.id)
    if erro:
        avisar(request, erro, "erro")
        return voltar(f"/manager/clientes/{cliente.id}")
    for chave, valor in dados.items():
        setattr(cliente, chave, valor)
    cliente.consentimento = form.get("consentimento") == "true"
    cliente.ativo = form.get("ativo") == "true"
    registrar(db, usuario, "cliente_salvo", f"cliente:{cliente.id}", cliente.nome, ip_de(request))
    db.commit()
    avisar(request, "Cadastro salvo.")
    return voltar(f"/manager/clientes/{cliente.id}")


# ---------------------------------------------------------------- comissões por vendedor


@rotas.post("/manager/clientes/{cliente_id}/excluir")
def excluir_cliente(cliente_id: int, request: Request, db: Session = Depends(get_db),
                    usuario: Usuario = Depends(pode_operar)):
    cliente = db.get(Cliente, cliente_id)
    if not cliente:
        raise HTTPException(404)
    nome = cliente.nome
    db.delete(cliente)  # interesses e fila de alertas dele vão junto; emissões ficam com o nome
    registrar(db, usuario, "exclusao", f"cliente:{cliente_id}", f"Cliente {nome}", ip_de(request))
    db.commit()
    avisar(request, f"Cliente {nome} excluído. As emissões dele continuam registradas com o nome.")
    return voltar("/manager/clientes")


def _mostra_comissao(usuario: Usuario, linha=None) -> bool:
    """A pessoa vê o valor da própria comissão; quem não pode ver custos só não vê a que é calculada sobre o lucro
    (o valor entregaria o lucro das vendas dela)."""
    base = usuario.comissao_base if usuario.comissao_base in BASES else "lucro"
    return bool(usuario.comissao_pct) and (pode(usuario, "custos") or base != "lucro")


def _periodo_escolhido(de: str, ate: str, ano: int, m: int) -> dict:
    """O período da aba "Quem emitiu": as duas datas, ou o mês inteiro quando nenhuma foi informada."""
    inicio_mes, fim_mes = intervalo_do_mes(ano, m)
    d1, d2 = ler_data(de), ler_data(ate)
    if not d1 and not d2:
        ultimo = (fim_mes - timedelta(days=1)).date()
        return {"inicio": inicio_mes, "fim": fim_mes, "de": inicio_mes.date(), "ate": ultimo, "proprio": False}
    d1 = d1 or (d2.replace(day=1) if d2 else None)
    d2 = d2 or max(d1, date.today())
    if d2 < d1:
        d1, d2 = d2, d1
    return {"inicio": datetime.combine(d1, time.min), "fim": datetime.combine(d2 + timedelta(days=1), time.min),
            "de": d1, "ate": d2, "proprio": True}


@rotas.get("/comissoes", response_class=HTMLResponse)
def tela_comissoes(request: Request, mes: str = "", ver: str = "", de: str = "", ate: str = "",
                   db: Session = Depends(get_db), usuario: Usuario = Depends(pode_ver)):
    """Administrador: a equipe inteira (comissões, metas e quem emitiu). Os outros: a própria meta e as próprias
    emissões, sem os números dos colegas."""
    ano, m = ler_mes(mes)
    hoje = date.today()
    inicio, fim = intervalo_do_mes(ano, m)
    usuarios = usuarios_por_id(db)
    do_mes = emissoes_entre(db, inicio, fim)
    linhas, emitiram = linhas_por_vendedor(do_mes, usuarios), linhas_por_emissor(do_mes, usuarios)
    minha_linha = next((l for l in linhas if l.vendedor_id == usuario.id), None)
    meu_emissor = next((l for l in emitiram if l.usuario_id == usuario.id), None)
    comum = dict(
        ano=ano, m=m, mes=f"{ano:04d}-{m:02d}", nome_mes=nome_do_mes(ano, m), anterior=mes_vizinho(ano, m, -1),
        proximo=mes_vizinho(ano, m, 1), eh_atual=(ano, m) == (hoje.year, hoje.month),
        dias_restantes=dias_ate_o_fim(ano, m), opcoes_meta=OPCOES_META,
        minha_meta=meta_de(usuario, minha_linha, meu_emissor.quantidade if meu_emissor else 0),
    )
    if not pode(usuario, "comissoes_equipe"):
        return render(request, "mvo/minhas_comissoes.html", usuario, pagina="comissoes", linha=minha_linha,
                      emitidas=meu_emissor, minhas=emissoes_da_pessoa(minha_linha, meu_emissor),
                      mostra_comissao=_mostra_comissao(usuario),
                      comissao=(minha_linha.comissao if minha_linha else 0.0) or 0.0,
                      regra=descrever_regra(usuario.comissao_pct, usuario.comissao_base or "lucro"), **comum)
    aba = "emissores" if ver == "emissores" else "comissoes"
    periodo = _periodo_escolhido(de, ate, ano, m)
    if aba == "emissores" and periodo["proprio"]:
        emitiram_periodo = linhas_por_emissor(emissoes_entre(db, periodo["inicio"], periodo["fim"]), usuarios)
    else:
        emitiram_periodo = emitiram
    equipe = sorted((u for u in usuarios.values() if u.ativo), key=lambda u: u.nome.lower())
    return render(request, "mvo/comissoes.html", usuario, linhas=linhas, totais=totais_comissoes(linhas),
                  bases=BASES, opcoes_base=OPCOES_BASE, equipe=equipe, aba=aba,
                  pode_definir=pode(usuario, "comissoes_definir"),
                  metas=metas_da_equipe(usuarios, linhas, emitiram), emitiram=emitiram_periodo, periodo=periodo,
                  total_emitidas=sum(l.quantidade for l in emitiram_periodo), **comum)


@rotas.post("/comissoes/percentuais")
async def salvar_percentuais(request: Request, db: Session = Depends(get_db),
                             usuario: Usuario = Depends(pode_definir_comissao)):
    form = await request.form()
    alterados = []
    for u in db.scalars(select(Usuario)):
        if f"pct_{u.id}" not in form:
            continue
        pct = ler_numero(form.get(f"pct_{u.id}"))
        base = form.get(f"base_{u.id}") if form.get(f"base_{u.id}") in BASES else "lucro"
        pct = round(pct, 2) if pct and pct > 0 else None
        if (pct, base) != (u.comissao_pct, u.comissao_base or "lucro"):
            u.comissao_pct, u.comissao_base = pct, base
            alterados.append(f"{u.nome}: {descrever_regra(pct, base) or 'sem comissão'}")
    if alterados:
        registrar(db, usuario, "usuario_alterado", None, "Comissão — " + "; ".join(alterados), ip_de(request))
    db.commit()
    avisar(request, "Percentuais de comissão salvos." if alterados else "Nada mudou nos percentuais.")
    return voltar(f"/comissoes?mes={form.get('mes') or ''}")


@rotas.post("/comissoes/metas")
async def salvar_metas(request: Request, db: Session = Depends(get_db),
                       usuario: Usuario = Depends(pode_definir_comissao)):
    """A meta do mês de cada pessoa: o valor e o que ele mede. Em branco (ou zero) tira a meta."""
    form = await request.form()
    alteradas = []
    for u in db.scalars(select(Usuario)):
        if f"meta_{u.id}" not in form:
            continue
        valor = ler_numero(form.get(f"meta_{u.id}"))
        tipo = form.get(f"meta_tipo_{u.id}") if form.get(f"meta_tipo_{u.id}") in METAS else "vendido"
        valor = (float(int(valor)) if tipo == "emissoes" else round(valor, 2)) if valor and valor > 0 else None
        valor = valor or None   # "0,4 emissão" vira zero: sem meta
        atual = (u.meta_valor, (u.meta_tipo if u.meta_tipo in METAS else "vendido") if u.meta_valor else None)
        if (valor, tipo if valor else None) != atual:
            u.meta_valor, u.meta_tipo = valor, (tipo if valor else None)
            numero = f"{valor:.2f}".rstrip("0").rstrip(".") if valor else ""
            alteradas.append(f"{u.nome}: " + (f"{numero} {METAS[tipo]}" if valor else "sem meta"))
    if alteradas:
        registrar(db, usuario, "usuario_alterado", None, "Meta — " + "; ".join(alteradas), ip_de(request))
    db.commit()
    avisar(request, "Metas salvas." if alteradas else "Nada mudou nas metas.")
    return voltar(f"/comissoes?mes={form.get('mes') or ''}#metas")


@rotas.get("/comissoes/{mes}.xlsx")
def baixar_comissoes(mes: str, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_ver_equipe)):
    checar_exportar(usuario)
    ano, m = ler_mes(mes)
    conteudo = planilha(comissoes_do_mes(db, ano, m), ano, m)
    return Response(conteudo, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="comissoes-{ano:04d}-{m:02d}.xlsx"'})


@rotas.get("/comissoes/{mes}.zip")
def baixar_comissoes_csv(mes: str, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_ver_equipe)):
    """As comissões do mês em CSV: o resumo por vendedor e a lista das emissões, num .zip."""
    checar_exportar(usuario)
    ano, m = ler_mes(mes)
    conteudo = em_csv(comissoes_do_mes(db, ano, m))
    return Response(conteudo, media_type=ZIP,
                    headers={"Content-Disposition": f'attachment; filename="comissoes-{ano:04d}-{m:02d}-csv.zip"'})

