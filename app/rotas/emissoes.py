"""Emissões (passagens emitidas) e disponibilidade (quem tem pontos e CPF livre para emitir)."""
from collections import OrderedDict
from datetime import date, datetime, time, timedelta
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import and_, false, func, or_, select
from sqlalchemy.orm import Session, selectinload

from .. import aeroportos, busca
from .. import colunas as col_
from ..database import get_db
from ..cripto import SenhaIlegivel, decifrar
from ..exportar import Coluna, exportar, quer_planilha, sim_nao
from ..models import Cliente, Match, ProgramaMilhas, Promocao, Usuario
from ..models_mvo import (
    TAXAS_PAGAS_COM,
    Cartao,
    PAGAMENTOS_PARCEIRO,
    FaturaParceiro,
    FORMAS_EMISSAO,
    METODOS_PAGAMENTO,
    Agencia,
    Colaborador,
    CompraExterna,
    ContaPrograma,
    Emissao,
    EmissaoPassageiro,
    Fornecedor,
    PedidoEmissao,
)
from ..mvo.comissoes import (dias_ate_o_fim, intervalo_do_mes, ler_mes, linhas_por_vendedor, mes_vizinho, meta_do_usuario,
                              nome_do_mes)
from ..mvo.contas import (
    ORDENS_COM_CUSTO,
    ORDENS_DISPONIBILIDADE,
    ErroMVO,
    Faixa,
    disponibilidade,
    filtrar_disponibilidade,
    formatar_pontos,
    ordenar_disponibilidade,
    por_colaborador,
    registrar,
    resumo_por_programa,
)
from ..mvo.bilhetes import link_da_emissao
from ..mvo import cartoes as regras_cartoes
from ..mvo import parceiros as regras_parceiros
from ..mvo import sugestao_b2b
from ..mvo.emissoes import (
    comissao_do_parceiro,
    VENDAS_PARA,
    alerta_de_saldo,
    condicao_cliente_final,
    condicao_minhas,
    condicao_para_agencia,
    eh_minha,
    pode_abrir,
    so_as_visiveis,
    ve_todas,
    FaltaInformacao,
    cancelar_emissao,
    criar_emissao,
    editar_emissao,
    ler_agente,
    ler_hora,
    opcoes_companhias,
    opcoes_contas_recebedoras,
    programa_da_companhia,
)
from ..mvo.exclusoes import excluir_emissao
from ..mvo.precos import sugerir_preco
from ..permissoes import pode
from ..servicos import preco_reais
from ..mvo.mil import em_mil, ler_mil
from ..web import (Inteiro, SemPermissao, templates, avisar, checar_exportar, exigir, ip_de, ler_data, ler_inteiro, ler_numero,
                   render, voltar)
from .pedidos import marcar_emitido, valores_do_pedido

from ..mvo import paradas as _paradas  # noqa: E402

rotas = APIRouter()
pode_ver = exigir("milhas_ver")
pode_operar = exigir("milhas_ver", "milhas_operar")
pode_emitir = exigir("milhas_ver", "emitir")   # registrar emissões e alterar as próprias (Emissor, Gestor, Administrador)


def _texto(valor) -> str:
    return (valor or "").strip() if isinstance(valor, str) else ""


# ---------------------------------------------------------------- disponibilidade


def _credencial(cifrado: str | None) -> str | None:
    """Login ou senha da conta, em texto, para a planilha."""
    try:
        return decifrar(cifrado)
    except SenhaIlegivel:
        return "ilegível: digite de novo na conta"


VISOES_DISPONIBILIDADE = ("conta", "colaborador")
COOKIE_VISAO = "disp_ver"  # a visão da Disponibilidade usada por último neste aparelho


def _faixa(de: str, ate: str, ler=ler_numero) -> Faixa:
    minimo, maximo = ler(de), ler(ate)
    return Faixa(None if minimo is None else max(minimo, 0), None if maximo is None else max(maximo, 0))


@rotas.post("/disponibilidade/sugestao-b2b")
async def gravar_sugestao_b2b(request: Request, db: Session = Depends(get_db),
                              usuario: Usuario = Depends(exigir("milhas_ver", "custos"))):
    """As porcentagens da sugestão B2B (mínimo, médio e ideal sobre o custo médio do programa): só quem vê custos."""
    form = await request.form()
    nomes = [str(n)[:80] for n in form.getlist("programa")]
    trio = lambda prefixo: tuple(ler_numero(form.get(f"{prefixo}_{k}")) for k in ("min", "med", "ideal"))  # noqa: E731
    try:
        sugestao_b2b.gravar(db, trio("geral"), {nome: trio(f"p{i}") for i, nome in enumerate(nomes)})
    except ErroMVO as e:
        db.rollback()
        avisar(request, str(e), "erro")
        return voltar("/disponibilidade#sugestao-b2b")
    registrar(db, usuario, "sugestao_b2b", "Sugestão B2B", "Alterou as porcentagens da sugestão B2B", ip_de(request))
    db.commit()
    avisar(request, "Sugestão B2B salva.")
    return voltar("/disponibilidade")


@rotas.get("/disponibilidade", response_class=HTMLResponse)
def tela_disponibilidade(request: Request, programa: str = "", pontos: str = "", pontos_ate: str = "",
                         passageiros: Inteiro = 0, cpfs: str = "", cpfs_ate: str = "", emissoes: str = "",
                         emissoes_ate: str = "", custo: str = "", custo_ate: str = "", margem: str = "",
                         margem_ate: str = "", ordem: str = "", q: str = "", pessoal: Inteiro = 0, zeradas: Inteiro = 0,
                         formato: str = "", ver: str = "", por: str = "", db: Session = Depends(get_db),
                         usuario: Usuario = Depends(pode_ver)):
    ve_custo = pode(usuario, "custos")
    # "por conta" (uma conta por linha) ou "por colaborador" (uma pessoa por linha, os programas lado a lado): a
    # tela abre do jeito que a pessoa usou por último neste aparelho
    pedido = ver if ver in VISOES_DISPONIBILIDADE else ""
    ver = pedido or request.cookies.get(COOKIE_VISAO, "")
    ver = ver if ver in VISOES_DISPONIBILIDADE else "conta"
    if not cpfs.strip() and passageiros > 0:  # endereço antigo: "Passageiros" virou "CPFs livres a partir de"
        cpfs = str(passageiros)
    faixas = {"disponivel": _faixa(pontos, pontos_ate, ler_mil), "cpfs": _faixa(cpfs, cpfs_ate),
              "emissoes": _faixa(emissoes, emissoes_ate)}
    if ve_custo:  # quem não vê custos não filtra por eles (o filtro mostraria o custo de cada conta)
        faixas.update(custo=_faixa(custo, custo_ate), margem=_faixa(margem, margem_ate))
    if ordem not in ORDENS_DISPONIBILIDADE or (ordem in ORDENS_COM_CUSTO and not ve_custo):
        ordem = ""
    minimo = int(faixas["disponivel"].minimo or 0)
    # as contas negativas (usadas além do saldo) aparecem sempre: alguém precisa lançar os pontos delas
    linhas = disponibilidade(db, programa=programa or None, busca=q, pontos_min=minimo,
                             incluir_pessoal=bool(pessoal), incluir_zeradas=bool(zeradas), incluir_negativas=True)
    linhas = ordenar_disponibilidade(filtrar_disponibilidade(linhas, **faixas), ordem)
    usar_antes = _paradas.prioridades(db)
    if ordem == "":   # a de sempre: as contas paradas, em alerta ou vencendo vêm antes do menor custo
        linhas = _paradas.usar_primeiro(linhas, usar_antes, _paradas.marcas(db))
    precos = {p.nome: p for p in db.scalars(select(ProgramaMilhas))}
    if quer_planilha(formato):
        checar_exportar(usuario)
        # logins e senhas na planilha: só para quem vê as senhas E opera o Manager (Gestor e Administrador). O Emissor
        # vê a senha de cada conta na tela, mas a planilha dele sai sem elas
        com_senhas = pode(usuario, "senhas", "milhas_operar")

        def preco(campo):
            return lambda l: getattr(precos[l.conta.programa], campo) if l.conta.programa in precos else None

        colunas = [
            Coluna("Colaborador", lambda l: l.conta.colaborador.nome), Coluna("CPF", lambda l: col_.documento(l.conta.colaborador.cpf)),
            Coluna("Classificação", lambda l: l.conta.colaborador.classificacao), Coluna("Programa", lambda l: l.conta.programa),
        ]
        if com_senhas:  # quem pode ver as senhas na tela leva também na planilha (o registro diz que saiu com elas)
            colunas += [Coluna("Login", lambda l: _credencial(l.conta.login_cripto), literal=True),
                        Coluna("Senha", lambda l: _credencial(l.conta.senha_cripto), literal=True)]
        colunas += [
            Coluna("Disponível", lambda l: l.conta.disponivel, "pontos"),
            Coluna("Reservado", lambda l: l.conta.saldo_reservado or 0, "pontos"),
            Coluna("A creditar", lambda l: l.conta.saldo_futuro or 0, "pontos"),
            Coluna("CPFs livres", lambda l: "sem limite" if l.situacao.cpfs_livres is None else l.situacao.cpfs_livres),
            Coluna("Limite de CPFs", lambda l: l.situacao.cpfs_limite),
            Coluna("Emissões no período", lambda l: l.situacao.emissoes_periodo),
        ]
        if ve_custo:
            colunas.append(Coluna("Custo médio (milheiro)", lambda l: l.custo_medio, "dinheiro"))
        colunas += [Coluna("Venda B2C (milheiro)", preco("preco_b2c"), "dinheiro"),
                    Coluna("Venda B2B (milheiro)", preco("preco_b2b"), "dinheiro"),
                    Coluna("Venda B2F (milheiro)", preco("preco_b2f"), "dinheiro")]
        if ve_custo:
            colunas.append(Coluna("Margem B2C (milheiro)", lambda l: round(l.preco_b2c - l.custo_medio, 2)
                                  if l.preco_b2c and l.custo_medio else None, "dinheiro"))
        colunas.append(Coluna("Uso pessoal", lambda l: sim_nao(l.conta.uso_pessoal)))
        return exportar(request, db, usuario, "Disponibilidade", colunas, linhas,
                        nota="com logins e senhas" if com_senhas else "")
    resumo = resumo_por_programa(db)
    programas = [r["programa"] for r in resumo]
    colunas, pessoas = (por_colaborador(db, linhas, incluir_pessoal=bool(pessoal), por=por)
                        if ver == "colaborador" else ([], []))
    valores = {"pontos": pontos, "pontos_ate": pontos_ate, "cpfs": cpfs, "cpfs_ate": cpfs_ate, "emissoes": emissoes,
               "emissoes_ate": emissoes_ate, "custo": custo, "custo_ate": custo_ate, "margem": margem,
               "margem_ate": margem_ate}
    ordens = {k: v for k, v in ORDENS_DISPONIBILIDADE.items() if ve_custo or k not in ORDENS_COM_CUSTO}
    filtrando = bool(programa or q or pessoal or zeradas or ordem or any(not f.vazia for f in faixas.values()))
    from ..mvo import validade as _validade

    resposta = render(request, "mvo/disponibilidade.html", usuario, validades=_validade.por_conta(db),
                      paradas=_paradas.marcas(db), usar_antes=usar_antes,
                      b2b=sugestao_b2b.sugestoes(db, resumo), b2b_regras=sugestao_b2b.regras(db) if ve_custo else None,
                      vencendo=[v for v in _validade.proximas(db) if v["urgente"]],
                      linhas=linhas, resumo=resumo, programas=programas,
                      programa=programa, minimo=minimo, valores=valores, ordem=ordem, ordens=ordens, q=q, pessoal=pessoal,
                      zeradas=zeradas, precos=precos, filtrando=filtrando, ver=ver, por=por, colunas=colunas,
                      pessoas=pessoas, servem={l.conta.id for l in linhas},
                      total_pontos=sum(max(l.conta.disponivel, 0) for l in linhas))
    if pedido:
        resposta.set_cookie(COOKIE_VISAO, pedido, max_age=365 * 24 * 3600, httponly=True, samesite="lax",
                            secure=request.url.scheme == "https")
    return resposta


# ---------------------------------------------------------------- lista de emissões


SEM_VENDEDOR = {"vendedor_id": None, "vendedor_nome": None, "vendedor_ids": None}


def venda_para_agencia(db: Session, agencia_id: int | None) -> bool:
    """A emissão é para uma agência (B2B) ou franquia (B2F)? Nela só existe quem emitiu. Sem agência, ou com uma
    "agência" do tipo B2C, é venda para cliente final: tem quem emitiu e quem vendeu."""
    agencia = db.get(Agencia, agencia_id) if agencia_id else None
    return agencia is not None and (agencia.tipo_negocio or "B2B") != "B2C"


def ler_vendedores(db: Session, valores, emissor_id: int | None) -> dict:
    """Campos de quem vendeu (uma ou mais pessoas). Só o próprio emissor, ou ninguém = vazio.

    A comissão segue os ids (vendedor_ids); os nomes ficam gravados para mostrar e para o caso de o usuário ser
    apagado depois. Nada é cortado no meio: no máximo 10 pessoas e, se os nomes não couberem, só o primeiro nome."""
    pessoas, vistos = [], set()
    for valor in valores:
        numero = ler_inteiro(valor)
        if numero and numero not in vistos and (u := db.get(Usuario, numero)):
            vistos.add(numero)
            pessoas.append(u)
    pessoas = pessoas[:10]
    if not pessoas or [u.id for u in pessoas] == [emissor_id]:
        return {"vendedor_id": None, "vendedor_nome": None, "vendedor_ids": None}
    nomes = ", ".join(u.nome.replace(",", " ").strip() for u in pessoas)
    if len(nomes) > 120:
        nomes = ", ".join((u.nome.replace(",", " ").split() or ["?"])[0][:10] for u in pessoas)
    return {"vendedor_id": pessoas[0].id, "vendedor_nome": nomes[:120],
            "vendedor_ids": ",".join(str(u.id) for u in pessoas)}


def opcoes_emissores(db: Session) -> list[tuple[str, str]]:
    """(valor do filtro, nome): usuários da equipe e nomes de emissores antigos sem usuário."""
    usuarios = db.scalars(select(Usuario).order_by(Usuario.ativo.desc(), Usuario.nome)).all()
    opcoes = [(str(u.id), u.nome) for u in usuarios]
    nomes_usuarios = {u.nome.lower() for u in usuarios}
    for nome in db.scalars(select(Emissao.emissor_nome).where(Emissao.emissor_id.is_(None),
                                                              Emissao.emissor_nome.is_not(None)).distinct()):
        if nome.lower() not in nomes_usuarios:
            opcoes.append(("n:" + nome, nome))
    return opcoes


def filtrar_emissor(consulta, emissor: str):
    if not emissor:
        return consulta
    if emissor.isdigit():
        return consulta.where(Emissao.emissor_id == int(emissor))
    if emissor == "-":
        return consulta.where(Emissao.emissor_id.is_(None), Emissao.emissor_nome.is_(None))
    if emissor.startswith("n:"):
        return consulta.where(Emissao.emissor_id.is_(None), Emissao.emissor_nome == emissor[2:])
    return consulta


def filtrar_vendedor(consulta, vendedor: str):
    """Emissões que a pessoa vendeu, sozinha ou com outras. Sem vendedor marcado, e em toda emissão para agência
    (que só tem quem emitiu), quem emitiu é quem vendeu: a mesma regra da comissão, em app/mvo/comissoes.py."""
    if not vendedor:
        return consulta
    para_agencia, cliente_final = condicao_para_agencia(), condicao_cliente_final()
    sem_vendedor = or_(para_agencia, and_(Emissao.vendedor_ids.is_(None), Emissao.vendedor_id.is_(None),
                                          Emissao.vendedor_nome.is_(None)))
    if vendedor.isdigit():
        numero = int(vendedor)
        ids = Emissao.vendedor_ids   # "3" ou "3,5,12": o número inteiro, em qualquer posição da lista
        na_lista = or_(ids == str(numero), ids.like(f"{numero},%"), ids.like(f"%,{numero}"), ids.like(f"%,{numero},%"))
        vendeu = and_(cliente_final, or_(na_lista, and_(Emissao.vendedor_ids.is_(None), Emissao.vendedor_id == numero)))
        return consulta.where(or_(vendeu, and_(sem_vendedor, Emissao.emissor_id == numero)))
    if vendedor == "-":
        return consulta.where(sem_vendedor, Emissao.emissor_id.is_(None), Emissao.emissor_nome.is_(None))
    if vendedor.startswith("n:"):
        nome = vendedor[2:]
        return consulta.where(or_(and_(sem_vendedor, Emissao.emissor_id.is_(None), Emissao.emissor_nome == nome),
                                  and_(cliente_final, Emissao.vendedor_ids.is_(None), Emissao.vendedor_id.is_(None),
                                       Emissao.vendedor_nome == nome)))
    return consulta


def colunas_emissoes(ve_custo: bool) -> list[Coluna]:
    colunas = [
        Coluna("Data", lambda e: e.data_emissao, "datahora"), Coluna("Localizador", lambda e: e.localizador),
        Coluna("Status", lambda e: "Cancelada" if e.status != "ativa" else "Ativa"),
        Coluna("Forma", lambda e: FORMAS_EMISSAO.get(e.forma, e.forma)), Coluna("Programa", lambda e: e.programa),
        Coluna("Companhia", lambda e: e.companhia), Coluna("Origem", lambda e: e.origem), Coluna("Destino", lambda e: e.destino),
        Coluna("Viagem", lambda e: {"ida": "Só ida", "ida_volta": "Ida e volta"}.get(e.tipo_viagem or "", None)),
        Coluna("Ida", lambda e: e.data_ida, "data"), Coluna("Volta", lambda e: e.data_volta, "data"),
        Coluna("Passageiros", lambda e: e.qtd_passageiros),
        Coluna("Nomes dos passageiros", lambda e: [p.nome for p in e.passageiros]),
        Coluna("CPFs dos passageiros", lambda e: [col_.documento(p.cpf) for p in e.passageiros if p.cpf]),
        Coluna("Cliente", lambda e: e.cliente_nome), Coluna("Agência", lambda e: e.agencia.nome if e.agencia else None),
        Coluna("Agente", lambda e: e.agente),   # quem pediu (quase sempre alguém da agência)
        Coluna("Conta (colaborador)", lambda e: e.conta.colaborador.nome if e.conta else None),
        Coluna("Fornecedor", lambda e: e.fornecedor.nome if e.fornecedor else None),
        Coluna("Pontos", lambda e: e.pontos, "pontos"), Coluna("Preço de venda", lambda e: e.preco_venda, "dinheiro"),
        Coluna("Taxa de embarque", lambda e: e.taxa_embarque, "dinheiro"), Coluna("Bagagem", lambda e: e.taxa_bagagem, "dinheiro"),
        Coluna("Total ao cliente", lambda e: e.total, "dinheiro"),
    ]
    if ve_custo:
        colunas += [Coluna("Custo das milhas", lambda e: e.custo_milhas, "dinheiro"),
                    Coluna("Outros custos", lambda e: e.outros_custos, "dinheiro"),
                    Coluna("Comissão do parceiro", lambda e: e.comissao_parceiro, "dinheiro"),
                    Coluna("Taxa do cartão", lambda e: e.taxa_cartao, "dinheiro"),
                    Coluna("Custo total", lambda e: e.custo, "dinheiro"), Coluna("Lucro", lambda e: e.lucro, "dinheiro"),
                    Coluna("Lucro %", lambda e: round(e.lucro_pct, 1) if e.lucro_pct is not None else None, "pct")]
    # "Vendedor" só existe na venda para cliente final (sem vendedor marcado, foi quem emitiu); para agência fica vazio
    colunas += [Coluna("Venda para", lambda e: e.tipo_venda),
                Coluna("Emissor", lambda e: e.emissor_nome), Coluna("Vendedor", lambda e: e.vendeu),
                Coluna("Pagamento do cliente", lambda e: e.metodo_pagamento),
                Coluna("Conta que recebeu", lambda e: e.conta_recebedora), Coluna("Conexões", lambda e: e.conexoes),
                Coluna("Pedido nº", lambda e: e.pedido_id), Coluna("Registrada por", lambda e: e.usuario),
                Coluna("Observação", lambda e: e.observacao),
                Coluna("Observações do voo", lambda e: e.observacao_voo)]
    return colunas


def _emissao_no_lugar(termo: str):
    """Palavra da busca que é uma cidade ou um código: emissões saindo ou chegando lá."""
    codigo = aeroportos.resolver(termo) if len(termo) >= 3 else None
    if not codigo:
        return false()
    codigos = aeroportos.codigos_do_lugar(codigo)
    return or_(Emissao.origem.in_(codigos), Emissao.destino.in_(codigos))


@rotas.get("/emissoes", response_class=HTMLResponse)
def lista_emissoes(request: Request, de: str = "", ate: str = "", q: str = "", programa: str = "", forma: str = "",
                   ver: str = "ativas", mes: str = "", emissor: str = "", vendedor: str = "", agencia: Inteiro = 0,
                   formato: str = "", de_quem: str = "", venda: str = "",
                   db: Session = Depends(get_db), usuario: Usuario = Depends(pode_ver)):
    hoje = date.today()
    if mes:
        ano_mes = ler_mes(mes)
        inicio_dt, fim_dt = intervalo_do_mes(*ano_mes)
        inicio, fim = inicio_dt.date(), fim_dt.date() - timedelta(days=1)
        mes = f"{ano_mes[0]:04d}-{ano_mes[1]:02d}"
    else:
        inicio = ler_data(de) if de else hoje - timedelta(days=30)
        fim = ler_data(ate) if ate else None
    consulta = (select(Emissao).outerjoin(ContaPrograma, Emissao.conta_id == ContaPrograma.id)
                .outerjoin(Colaborador, ContaPrograma.colaborador_id == Colaborador.id)
                .outerjoin(Agencia, Emissao.agencia_id == Agencia.id)
                .options(selectinload(Emissao.passageiros), selectinload(Emissao.fornecedor), selectinload(Emissao.agencia),
                         selectinload(Emissao.conta).selectinload(ContaPrograma.colaborador)))
    if inicio:
        consulta = consulta.where(Emissao.data_emissao >= datetime.combine(inicio, time.min))
    if fim:
        consulta = consulta.where(Emissao.data_emissao < datetime.combine(fim + timedelta(days=1), time.min))
    if programa:
        consulta = consulta.where(Emissao.programa == programa)
    if forma in FORMAS_EMISSAO:
        consulta = consulta.where(Emissao.forma == forma)
    if ver in ("ativas", "canceladas"):
        consulta = consulta.where(Emissao.status == ("ativa" if ver == "ativas" else "cancelada"))
    consulta = busca.aplicar(
        consulta, q,
        [Emissao.localizador, Emissao.cliente_nome, Colaborador.nome, Emissao.emissor_nome, Emissao.vendedor_nome, Agencia.nome,
         Emissao.agente,
         Emissao.companhia, Emissao.observacao, _emissao_no_lugar,
         lambda termo: Emissao.passageiros.any(busca.sem_acento_sql(EmissaoPassageiro.nome).contains(termo, autoescape=True))],
        [lambda numero: Emissao.passageiros.any(EmissaoPassageiro.cpf.contains(numero, autoescape=True))])
    if agencia:
        consulta = consulta.where(Emissao.agencia_id == agencia)
    venda = venda if venda in VENDAS_PARA else ""
    if venda:   # os dois tipos de emissão: para agência (só quem emitiu) e para cliente final (emitiu e vendeu)
        consulta = consulta.where(condicao_para_agencia() if venda == "agencia" else condicao_cliente_final())
    consulta = filtrar_emissor(consulta, emissor)
    consulta = filtrar_vendedor(consulta, vendedor)
    # de quem: só quem vê as emissões dos colegas (o Administrador) tem a opção "Todas"; os outros ficam nas que
    # emitiram ou venderam
    todas_liberadas = ve_todas(usuario)
    if not todas_liberadas or de_quem not in ("minhas", "todas"):
        de_quem = "todas" if todas_liberadas else "minhas"
    if de_quem == "minhas":
        consulta = consulta.where(condicao_minhas(usuario.id))
    if quer_planilha(formato):
        checar_exportar(usuario)
        itens = db.scalars(consulta.order_by(Emissao.data_emissao.desc(), Emissao.id.desc())).all()
        return exportar(request, db, usuario, "Emissões", colunas_emissoes(pode(usuario, "custos")), itens)
    emissoes = db.scalars(consulta.order_by(Emissao.data_emissao.desc(), Emissao.id.desc()).limit(1000)).all()
    ativas = [e for e in emissoes if e.status == "ativa"]
    resumo = {
        "emissoes": len(ativas),
        "passageiros": sum(e.qtd_passageiros or 0 for e in ativas),
        "pontos": sum(e.pontos or 0 for e in ativas if e.forma == "programa_proprio"),
        "vendido": round(sum(e.preco_venda or 0 for e in ativas), 2),
        "custo": round(sum(e.custo or 0 for e in ativas), 2),
        "lucro": round(sum(e.lucro or 0 for e in ativas if e.lucro is not None), 2),
        "sem_venda": sum(1 for e in ativas if e.preco_venda is None),
        "para_agencias": sum(1 for e in ativas if e.de_agencia),
    }
    # quem vendeu, no período filtrado (para conferir a comissão): a venda de mais de uma pessoa entra dividida
    # o resumo da equipe é de quem vê as comissões de todos; cada pessoa vê a própria meta no topo
    ve_equipe = pode(usuario, "comissoes_equipe")
    por_vendedor = linhas_por_vendedor(ativas, {u.id: u for u in db.scalars(select(Usuario))}) if ve_equipe else []
    if vendedor:   # filtrando por uma pessoa, o resumo mostra só ela (e não quem dividiu a venda com ela)
        por_vendedor = [l for l in por_vendedor if l.filtro == vendedor]
    # os links "Minhas emissões | Todas" guardam os filtros que já estão na tela
    filtros = {k: v for k, v in request.query_params.items() if k not in ("de_quem", "formato") and v}
    links_de_quem = {valor: "/emissoes?" + urlencode({**filtros, "de_quem": valor}) for valor in ("minhas", "todas")}
    programas = sorted(set(db.scalars(select(Emissao.programa).where(Emissao.programa.is_not(None)).distinct())))
    meses = [mes_vizinho(hoje.year, hoje.month, -i) for i in range(0, 13)]
    agencias = db.scalars(select(Agencia).where(Agencia.id.in_(
        select(Emissao.agencia_id).where(Emissao.agencia_id.is_not(None)).distinct())).order_by(Agencia.nome)).all()
    return render(request, "mvo/emissoes.html", usuario, emissoes=emissoes, resumo=resumo, programas=programas,
                  de=inicio.isoformat() if inicio else "", ate=fim.isoformat() if fim else "", q=q,
                  programa=programa, forma=forma, ver=ver, mes=mes, meses=meses, emissor=emissor, vendedor=vendedor,
                  emissores=opcoes_emissores(db), agencias=agencias, agencia_filtro=agencia,
                  por_vendedor=por_vendedor, de_quem=de_quem, links_de_quem=links_de_quem, ve_equipe=ve_equipe,
                  todas_liberadas=todas_liberadas, venda=venda, vendas_para=VENDAS_PARA,
                  minha_meta=meta_do_usuario(db, usuario), nome_mes_atual=nome_do_mes(hoje.year, hoje.month),
                  dias_restantes=dias_ate_o_fim(hoje.year, hoje.month))


# ---------------------------------------------------------------- nova emissão


def _contas_para_emitir(db: Session, todas: bool = False) -> "OrderedDict[str, list]":
    """Contas para o campo de escolha, por programa: as que têm pontos primeiro (a de menor custo na frente) e,
    depois, as negativas (usadas além do saldo: a agência continua emitindo por elas). `todas` traz também as
    zeradas, para a conta que tem pontos na companhia mas ainda está sem saldo no MVO."""
    grupos: OrderedDict[str, list] = OrderedDict()
    contas = disponibilidade(db, incluir_zeradas=todas, incluir_negativas=True)
    for linha in sorted(contas, key=lambda l: l.conta.programa):
        grupos.setdefault(linha.conta.programa, []).append(linha)
    # dentro do programa: as contas para usar primeiro (paradas, em alerta, vencendo), depois a de menor custo; as
    # que não dá para usar agora (pendência, titular sem responder) e as sem pontos ficam no fim
    prioridade, travadas = _paradas.prioridades(db), _paradas.marcas(db)
    for programa, linhas in grupos.items():
        linhas.sort(key=lambda l: (l.conta.disponivel <= 0, l.custo_medio is None, l.custo_medio or 0, -l.conta.folga))
        com = _paradas.usar_primeiro([l for l in linhas if l.conta.disponivel > 0], prioridade, travadas)
        linhas[:] = com + [l for l in linhas if l.conta.disponivel <= 0]
    return grupos


def _conta_na_lista(db: Session, grupos: "OrderedDict[str, list]", conta_escolhida: ContaPrograma | None) -> None:
    """A conta escolhida entra na lista mesmo sem saldo (ex.: emissão forçada), para não perder a escolha."""
    if not conta_escolhida or any(l.conta.id == conta_escolhida.id for ls in grupos.values() for l in ls):
        return
    from ..mvo.contas import LinhaDisponibilidade, situacao

    cfg = db.scalar(select(ProgramaMilhas).where(ProgramaMilhas.nome == conta_escolhida.programa))
    grupos.setdefault(conta_escolhida.programa, []).append(
        LinhaDisponibilidade(conta_escolhida, situacao(db, conta_escolhida, cfg), cfg.preco_b2c if cfg else None))


def _id_conta(valor) -> int | None:
    try:
        return int(valor) if valor else None
    except (TypeError, ValueError):
        return None


@rotas.get("/emissoes/nova/contas", response_class=HTMLResponse)
def contas_para_emitir(request: Request, todas: str = "", conta: str = "", db: Session = Depends(get_db),
                       usuario: Usuario = Depends(pode_emitir)):
    """As opções do campo "Conta usada" (só as <optgroup>/<option>). A página da nova emissão pede isto depois de
    aparecer: calcular saldo, CPFs livres e custo de todas as contas deixava a tela lenta (15/12)."""
    grupos = _contas_para_emitir(db, todas=todas == "1")
    conta_id = _id_conta(conta)
    _conta_na_lista(db, grupos, db.get(ContaPrograma, conta_id) if conta_id else None)
    sem_controle = {p.nome for p in db.scalars(select(ProgramaMilhas)) if p.controla_saldo is False}
    return templates.TemplateResponse(request, "mvo/_contas_emissao.html", {
        "usuario": usuario, "grupos": grupos, "v": {"conta_id": conta_id}, "sem_controle": sem_controle,
        "validades": _validades(db), "pagar_ao_usar": _pagar_ao_usar(db), "paradas": _paradas.marcas(db),
        "usar_antes": _paradas.prioridades(db)}, headers={"Cache-Control": "no-store"})


def _tela_emissao(request: Request, db: Session, usuario: Usuario, v: dict, passageiros: list[tuple[str, str]],
                  status_code: int = 200):
    conta_id = _id_conta(v.get("conta_id"))
    conta_escolhida = db.get(ContaPrograma, conta_id) if conta_id else None
    todas_as_contas = request.query_params.get("contas") == "todas"
    # na página vai só a conta já escolhida; as outras chegam depois (contas_para_emitir)
    grupos: OrderedDict[str, list] = OrderedDict()
    _conta_na_lista(db, grupos, conta_escolhida)
    todos = db.scalars(select(Fornecedor).where(Fornecedor.ativo.is_(True)).order_by(Fornecedor.nome)).all()
    fornecedores = [f for f in todos if not f.e_parceiro]     # de milhas: "Fornecedor / balcão"
    parceiros = [f for f in todos if f.e_parceiro]            # consolidadoras e operadoras
    ciclos = {f.id: regras_parceiros.proxima(f) for f in parceiros}   # em que fatura cai uma emissão de hoje
    cartoes = db.scalars(select(Cartao).where(Cartao.ativo.is_(True)).order_by(Cartao.nome)).all()
    faturas_cartao = {c.id: regras_cartoes.vencimento_da_compra(c, date.today()) for c in cartoes}
    compras = db.scalars(select(CompraExterna).options(selectinload(CompraExterna.fornecedor))
                         .where(CompraExterna.status != "cancelada", CompraExterna.valor > 0)
                         .order_by(CompraExterna.data_compra.desc(), CompraExterna.id.desc()).limit(200)).all()
    programas = sorted(db.scalars(select(ProgramaMilhas.nome)))
    todos_programas = db.scalars(select(ProgramaMilhas)).all()
    precos = {p.nome: p.preco_b2c for p in todos_programas if p.preco_b2c}
    sem_controle = {p.nome for p in todos_programas if p.controla_saldo is False}   # programas que não controlam saldo
    equipe = db.scalars(select(Usuario).where(Usuario.ativo.is_(True)).order_by(Usuario.nome)).all()
    agencias = db.scalars(select(Agencia).where(Agencia.ativo.is_not(False)).order_by(Agencia.nome)).all()
    pedido = db.get(PedidoEmissao, ler_inteiro(str(v.get("pedido_id") or "")) or 0) if v.get("pedido_id") else None
    resposta = render(request, "mvo/emissao_form.html", usuario, v=v, passageiros=passageiros or [("", "")],
                      grupos=grupos, fornecedores=fornecedores, parceiros=parceiros, compras=compras, programas=programas,
                      ciclos=ciclos, cartoes=cartoes, faturas_cartao=faturas_cartao, pagamentos_parceiro=PAGAMENTOS_PARCEIRO,
                      precos=precos, formas=FORMAS_EMISSAO, equipe=equipe, metodos=METODOS_PAGAMENTO,
                      agencias=agencias, pedido=pedido, companhias=opcoes_companhias(db),
                      contas_recebedoras=opcoes_contas_recebedoras(db), todas_as_contas=todas_as_contas,
                      sem_controle=sem_controle, pagar_ao_usar={}, validades={})
    resposta.status_code = status_code
    return resposta


@rotas.get("/emissoes/nova", response_class=HTMLResponse)
def nova_emissao(request: Request, conta: Inteiro = 0, match: Inteiro = 0, promocao: Inteiro = 0, cliente: Inteiro = 0,
                 pedido: Inteiro = 0, agencia: Inteiro = 0, db: Session = Depends(get_db),
                 usuario: Usuario = Depends(pode_emitir)):
    v: dict = {"forma": "programa_proprio", "data_emissao": date.today().isoformat(), "emissor_id": usuario.id}
    if agencia and db.get(Agencia, agencia):
        v["agencia_id"] = agencia
    if pedido and (p := db.get(PedidoEmissao, pedido)):
        if p.status != "aguardando":
            avisar(request, f"O pedido nº {p.id} está {p.status}.", "erro")
        valores, passageiros = valores_do_pedido(p)
        v.update(valores)
        if conta and (c := db.get(ContaPrograma, conta)):
            v.update(conta_id=c.id, programa=c.programa)
        return _tela_emissao(request, db, usuario, v, passageiros)
    if conta:
        c = db.get(ContaPrograma, conta)
        if c:
            v.update(conta_id=c.id, programa=c.programa)
    m = db.get(Match, match) if match else None
    promo = m.promocao if m else (db.get(Promocao, promocao) if promocao else None)
    if promo:
        v.update(origem=promo.origem, destino=promo.destino, tipo_viagem=promo.tipo_viagem or "",
                 companhia=promo.companhia or "", promocao_id=promo.id)
        if promo.milhas and not promo.preco:
            v.update(pontos=promo.milhas, programa=promo.programa or v.get("programa"))
        reais = preco_reais(promo)
        if reais:
            v["preco_venda"] = reais
        if promo.preco and not promo.milhas:
            v["forma"] = "pagante"
    if m:
        v.update(cliente_nome=m.cliente.nome, cliente_id=m.cliente.id)
    elif cliente and (c := db.get(Cliente, cliente)):
        v.update(cliente_nome=c.nome, cliente_id=c.id)
    return _tela_emissao(request, db, usuario, v, [])


@rotas.post("/emissoes/nova")
async def salvar_emissao(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_emitir)):
    form = await request.form()
    v = {k: form.get(k) for k in (
        "forma", "conta_id", "fornecedor_id", "programa", "companhia", "localizador", "origem", "destino",
        "tipo_viagem", "data_ida", "data_volta", "hora_ida", "hora_volta", "observacao_voo", "compra_externa_id", "pontos", "preco_venda", "taxa_embarque",
        "taxa_bagagem",
        "outros_custos", "cliente_nome", "cliente_id", "promocao_id", "observacao", "data_emissao", "qtd_passageiros",
        "parceiro_id", "comissao_pct", "comissao_valor", "pagamento_parceiro", "cartao_agencia", "cartao_parcelas",
        "taxas_pagas_com", "taxas_parcelas", "cartao_id", "cartao_parceiro_id",
        "emissor_id", "vendedor_id", "metodo_pagamento", "conta_recebedora", "taxa_cartao", "conexoes", "pedido_id",
        "agencia_id", "agente",
    )}
    v["forcar"] = form.get("forcar") == "true"
    nomes, cpfs = form.getlist("passageiro_nome"), form.getlist("passageiro_cpf")
    passageiros = [(_texto(n), _texto(c)) for n, c in zip(nomes, cpfs) if _texto(n)]

    forma = v["forma"] if v["forma"] in FORMAS_EMISSAO else "programa_proprio"
    conta = db.get(ContaPrograma, ler_inteiro(v["conta_id"])) if forma == "programa_proprio" and v["conta_id"] else None
    cliente_id = ler_inteiro(v["cliente_id"])
    cliente_nome = _texto(v["cliente_nome"])
    if cliente_nome and not cliente_id:
        achado = db.scalar(select(Cliente).where(func.lower(Cliente.nome) == cliente_nome.lower()))
        cliente_id = achado.id if achado else None
    elif cliente_id and not db.get(Cliente, cliente_id):
        cliente_id = None
    data_emissao = ler_data(v["data_emissao"])
    promocao_id = ler_inteiro(v["promocao_id"])
    emissor = db.get(Usuario, ler_inteiro(v["emissor_id"])) if ler_inteiro(v["emissor_id"]) else None
    emissor = emissor or usuario
    v["emissor_id"] = emissor.id
    # quem vendeu: uma ou mais pessoas; só fica gravado quando não é só quem emitiu
    vendeu = ler_vendedores(db, form.getlist("vendedor_id"), emissor.id)
    v["vendedor_ids"] = [int(p) for p in (vendeu["vendedor_ids"] or "").split(",") if p]
    agencia_id = ler_inteiro(v["agencia_id"])
    agencia_id = agencia_id if agencia_id and db.get(Agencia, agencia_id) else None
    if venda_para_agencia(db, agencia_id):   # para agência só existe quem emitiu: o que veio em "Quem vendeu" não vale
        vendeu, v["vendedor_ids"] = dict(SEM_VENDEDOR), []
    # compra externa vinculada (só em "fornecedor"): dá o fornecedor, o programa e o custo, se não vieram preenchidos
    compra = db.get(CompraExterna, ler_inteiro(v["compra_externa_id"]) or 0) if forma == "fornecedor" else None
    if compra and compra.status == "cancelada":
        compra = None
    if compra:
        v["fornecedor_id"] = v["fornecedor_id"] or (str(compra.fornecedor_id) if compra.fornecedor_id else None)
        v["programa"] = _texto(v["programa"]) or compra.programa
        if ler_numero(v["outros_custos"]) is None:
            from ..mvo.emissoes import custo_pela_compra
            custo = custo_pela_compra(compra, ler_mil(v["pontos"]))
            v["outros_custos"] = str(custo).replace(".", ",") if custo is not None else v["outros_custos"]
    # quem só cuida das próprias emissões precisa estar nela: como quem emitiu ou como um dos vendedores
    if not ve_todas(usuario) and emissor.id != usuario.id and usuario.id not in v["vendedor_ids"]:
        avisar(request, "Você registra as suas emissões: ponha o seu nome em “Quem emitiu” ou, na venda para cliente final, "
                        "marque-se em “Quem vendeu”.", "erro")
        return _tela_emissao(request, db, usuario, v, passageiros, status_code=400)
    # faltar ponto na conta não barra a emissão: a agência usa os pontos assim mesmo e a conta fica negativa.
    # O alerta é montado antes (com o saldo de agora) e aparece depois de registrar
    alerta = alerta_de_saldo(db, conta, ler_mil(v["pontos"])) if forma == "programa_proprio" else None
    # por consolidadora ou operadora: quem é o parceiro e a comissão dele; não há pontos, programa nem outros custos
    parceiro, comissao, comissao_pct = None, None, None
    if forma == "pagante":
        parceiro = db.get(Fornecedor, ler_inteiro(v["parceiro_id"]) or 0)
        if parceiro is None or not parceiro.e_parceiro:
            avisar(request, "Escolha a consolidadora ou operadora da emissão.", "erro")
            return _tela_emissao(request, db, usuario, v, passageiros, status_code=400)
        comissao, comissao_pct = comissao_do_parceiro(ler_numero(v["preco_venda"]), ler_numero(v["comissao_pct"]),
                                                      ler_numero(v["comissao_valor"]))
        v["pontos"], v["programa"], v["outros_custos"] = "", "", ""
    taxas_com = str(v["taxas_pagas_com"] or "")
    do_cartao = taxas_com.startswith("c") and taxas_com[1:].isdigit()
    try:
        emissao = criar_emissao(
            db, forma=forma, conta=conta,
            fornecedor_id=(parceiro.id if parceiro else ler_inteiro(v["fornecedor_id"]) if forma == "fornecedor" else None),
            comissao_parceiro=comissao, comissao_parceiro_pct=comissao_pct,
            pagamento_parceiro=v["pagamento_parceiro"], cartao_agencia=v["cartao_agencia"],
            cartao_parcelas=ler_inteiro(v["cartao_parcelas"]),
            # "Taxas pagas com": c<id> = um cartão da agência; dono, cliente ou outro
            taxas_pagas_com="cartao" if do_cartao else taxas_com,
            taxas_parcelas=ler_inteiro(v["taxas_parcelas"]),
            cartao_id=(ler_inteiro(v["cartao_parceiro_id"]) if forma == "pagante"
                       else ler_inteiro(taxas_com[1:]) if do_cartao else None),
            programa=_texto(v["programa"]) or None, companhia=v["companhia"], localizador=v["localizador"],
            origem=(_texto(v["origem"])[:3] or None), destino=(_texto(v["destino"])[:3] or None),
            tipo_viagem=v["tipo_viagem"], data_ida=ler_data(v["data_ida"]), data_volta=ler_data(v["data_volta"]),
            hora_ida=v["hora_ida"], hora_volta=v["hora_volta"], observacao_voo=v["observacao_voo"],
            compra_externa_id=compra.id if compra else None,
            pontos=ler_mil(v["pontos"]), preco_venda=ler_numero(v["preco_venda"]),
            taxa_embarque=ler_numero(v["taxa_embarque"]), taxa_bagagem=ler_numero(v["taxa_bagagem"]),
            outros_custos=ler_numero(v["outros_custos"]), passageiros=passageiros,
            qtd_passageiros=ler_inteiro(v["qtd_passageiros"]), cliente_id=cliente_id, cliente_nome=cliente_nome,
            promocao_id=promocao_id if promocao_id and db.get(Promocao, promocao_id) else None,
            observacao=v["observacao"], usuario=usuario.nome,
            data_emissao=datetime.combine(data_emissao, datetime.now().time()) if data_emissao else None,
            forcar=v["forcar"], emissor_id=emissor.id, emissor_nome=emissor.nome,
            **vendeu,
            metodo_pagamento=_texto(v["metodo_pagamento"]) or None,
            conta_recebedora=_texto(v["conta_recebedora"]) or None,
            taxa_cartao=ler_numero(v["taxa_cartao"]) if pode(usuario, "custos") else None,
            conexoes=ler_inteiro(v["conexoes"]), pedido_id=ler_inteiro(v["pedido_id"]), agencia_id=agencia_id,
            agente=v["agente"],
        )
    except ErroMVO as erro:
        db.rollback()
        avisar(request, str(erro), "erro")
        v["pode_forcar"] = not isinstance(erro, FaltaInformacao)
        return _tela_emissao(request, db, usuario, v, passageiros, status_code=400)
    resumo = f"{emissao.localizador or 'sem localizador'} {emissao.rota}".strip()
    if emissao.conta:
        resumo += f" · {formatar_pontos(emissao.pontos)} pontos de {emissao.conta.programa} de {emissao.conta.colaborador.nome}"
    registrar(db, usuario, "emissao", f"emissao:{emissao.id}", resumo, ip_de(request))
    if alerta:   # fica no registro de acessos: quem usou pontos além do saldo, em qual conta e quanto
        registrar(db, usuario, "emissao_alem_do_saldo", f"conta:{emissao.conta_id}", alerta[:250], ip_de(request))
    pedido = marcar_emitido(db, emissao.pedido_id, emissao.id, usuario)
    db.commit()
    # a confirmação diz de quem e de qual programa saíram os pontos (para ninguém descobrir depois que foi a conta errada)
    avisar(request, "Emissão registrada" + (f": {formatar_pontos(emissao.pontos)} pontos descontados de "
                                            f"{emissao.conta.colaborador.nome} ({emissao.conta.programa})."
                                            if emissao.conta else ".")
           + (f" Pedido nº {pedido.id} marcado como emitido." if pedido else ""))
    if alerta:
        avisar(request, "Atenção: " + alerta[0].lower() + alerta[1:], "alerta")
    # milhas que vencem antes do voo: se a passagem for cancelada depois, elas voltam vencidas
    lotes = _validades(db, ignorar_emissao_id=emissao.id).get(emissao.conta_id) if emissao.conta_id else None
    if lotes and lotes["lotes"]:
        from ..mvo.validade import risco_na_emissao

        voo = emissao.data_volta or emissao.data_ida
        risco = risco_na_emissao(lotes["lotes"], emissao.pontos or 0, voo)
        if risco:
            texto = (f"{formatar_pontos(risco['pontos'])} das milhas desta emissão vencem em {risco['data']:%d/%m/%Y}, antes "
                     f"do voo ({voo:%d/%m/%Y}). Se a passagem for cancelada depois dessa data, essas milhas voltam vencidas.")
            registrar(db, usuario, "emissao_validade", f"emissao:{emissao.id}", texto[:250], ip_de(request))
            db.commit()
            avisar(request, "Atenção à validade: " + texto, "alerta")
    devido = _pagar_ao_usar(db).get(emissao.conta_id) if emissao.conta_id else None
    if devido:   # compra antecipada ainda não paga: começou a usar, o valor inteiro vence hoje
        avisar(request, f"Pagamento imediato: esta conta é de compra antecipada ainda não paga. Com o uso, os "
                        f"{_em_reais(devido['valor'])} de {devido['vendedor']} vencem hoje (Milhas a pagar).", "alerta")
    return voltar(f"/emissoes/{emissao.id}")


def _validades(db: Session, ignorar_emissao_id: int | None = None) -> dict:
    from ..mvo.validade import por_conta

    return por_conta(db, ignorar_emissao_id=ignorar_emissao_id)


def _pagar_ao_usar(db: Session) -> dict:
    from ..mvo.pagamentos_milhas import a_pagar_ao_usar

    return a_pagar_ao_usar(db)


def _em_reais(valor: float) -> str:
    return "R$ " + f"{valor:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


@rotas.post("/emissoes/ler-imagem")
async def ler_imagem_emissao(request: Request, imagem: UploadFile = File(...), db: Session = Depends(get_db),
                             usuario: Usuario = Depends(pode_emitir)):
    """Lê o print de um pedido de emissão com a IA e devolve os campos para o formulário (nada é gravado aqui:
    a equipe confere e clica em Registrar emissão)."""
    import logging

    from .. import ia
    from ..leitura import TAMANHO_MAX_IMAGEM
    from ..servicos import preparar_imagem

    conteudo = await imagem.read()
    if not conteudo or len(conteudo) > TAMANHO_MAX_IMAGEM:
        return JSONResponse({"erro": "Envie uma imagem JPEG, PNG ou WebP de até 8 MB."}, status_code=400)
    if not ia.configurada():
        return JSONResponse({"erro": "A leitura de imagens precisa da chave GEMINI_API_KEY nas variáveis do Render."},
                            status_code=400)
    if not ia.cota_disponivel(db):
        return JSONResponse({"erro": "A cota gratuita de leituras por IA acabou por hoje. Preencha à mão."}, status_code=429)
    conteudo, mime = preparar_imagem(conteudo, imagem.content_type)
    try:
        dados = ia.ler_emissao(conteudo, mime)
        ia.registrar_uso(db)
    except ia.CotaExcedida:
        return JSONResponse({"erro": "A cota gratuita de leituras por IA acabou por hoje. Preencha à mão."}, status_code=429)
    except Exception as erro:  # rede, resposta estranha
        logging.getLogger(__name__).warning("Leitura do print da emissão falhou: %r", erro)
        codigo = getattr(getattr(erro, "response", None), "status_code", None)
        detalhe = f" (o Gemini respondeu {codigo})" if codigo else f" ({type(erro).__name__})"
        return JSONResponse({"erro": "Não consegui ler a imagem agora" + detalhe + ". Tente de novo ou preencha à mão."},
                            status_code=502)
    if not dados:
        return JSONResponse({"erro": "A IA não devolveu os dados da imagem. Tente de novo ou preencha à mão."}, status_code=502)
    return JSONResponse(campos_da_leitura(db, dados))


def _norm(texto) -> str:
    return " ".join(busca.sem_acento(texto).split())


def campos_da_leitura(db: Session, d: dict) -> dict:
    """Converte a leitura da IA nos campos do formulário (nomes do <form>) e acha a agência, o cliente e o emissor."""
    from ..models_mvo import Agencia

    def texto(chave) -> str:
        return str(d.get(chave) or "").strip()

    def numero(chave):
        try:
            n = float(d.get(chave) or 0)
        except (TypeError, ValueError):
            return ""
        # os pontos vão para o campo como todo campo de milhas: em mil (267008 → "267,008")
        return "" if not n else (em_mil(int(n)) if chave == "pontos" else f"{n:.2f}".replace(".", ","))

    campos = {
        "data_emissao": texto("data_pedido"), "programa": texto("programa").upper(), "companhia": texto("companhia").upper(),
        "localizador": texto("localizador").upper(), "origem": texto("origem").upper()[:3],
        "destino": texto("destino").upper()[:3], "data_ida": texto("data_ida"), "data_volta": texto("data_volta"),
        "tipo_viagem": texto("tipo_voo") if texto("tipo_voo") in ("ida", "ida_volta") else "",
        "hora_ida": ler_hora(texto("hora_ida")) or "", "hora_volta": ler_hora(texto("hora_volta")) or "",
        "pontos": numero("pontos"), "preco_venda": numero("valor_passagem"),
        "taxa_embarque": numero("taxa_embarque"), "taxa_bagagem": numero("taxa_bagagem"),
        # com agência no print (campo Usuário), quem pediu é o agente dela; sem agência, é o próprio cliente
        "cliente_nome": texto("cliente") or ("" if texto("usuario") else texto("requisitante")),
        "agente": texto("requisitante") if texto("usuario") else "", "metodo_pagamento": texto("metodo_pagamento"),
    }
    obs = [x for x in (texto("observacao"), texto("voos"), texto("tipo_emissao") and "Tipo emissão: " + texto("tipo_emissao")) if x]
    campos["observacao"] = " · ".join(dict.fromkeys(obs))
    passageiros = [{"nome": str(p.get("nome") or "").strip(), "cpf": str(p.get("cpf") or "").strip()}
                   for p in (d.get("passageiros") or []) if isinstance(p, dict) and (p.get("nome") or p.get("cpf"))]
    # agência pelo campo Usuário (ex.: UNIVERSO TURISMO), comparando sem acento nem maiúsculas
    agencia_id, nome_usuario = "", _norm(texto("usuario"))
    if nome_usuario:
        for a in db.scalars(select(Agencia).where(Agencia.ativo.is_not(False))):
            if nome_usuario in (_norm(a.nome), _norm(a.razao_social or "")):
                agencia_id = str(a.id)
                break
    emissor_id = ""
    if texto("emissor"):
        alvo = _norm(texto("emissor"))
        for u in db.scalars(select(Usuario).where(Usuario.ativo.is_(True))):
            if _norm(u.nome) == alvo or _norm(u.login or "") == alvo:
                emissor_id = str(u.id)
                break
    return {"campos": campos, "passageiros": passageiros, "qtd_passageiros": d.get("qtd_passageiros") or len(passageiros),
            "agencia_id": agencia_id, "agencia_lida": texto("usuario"), "emissor_id": emissor_id}


@rotas.get("/emissoes/sugestao")
def sugestao_de_preco(programa: str = "", pontos: str = "", agencia: Inteiro = 0, companhia: str = "",
                      db: Session = Depends(get_db), usuario: Usuario = Depends(pode_ver)):
    """Preço de venda sugerido pela lista de preços (tipo de negócio da agência) + markup."""
    ag = db.get(Agencia, agencia) if agencia else None
    programa = programa.strip() or programa_da_companhia(companhia) or ""  # só a companhia: GOL → Smiles…
    s = sugerir_preco(db, programa or None, ler_inteiro(pontos), ag, companhia.strip() or None)
    if s is None or s.total is None:
        return JSONResponse({"total": None})
    return JSONResponse({"total": s.total, "programa": programa, "tipo": s.tipo, "milheiro": s.milheiro, "base": s.base,
                         "markup_pct": s.markup_pct, "markup_valor": s.markup_valor,
                         "acima_do_limite": s.acima_do_limite, "limite_pontos": s.limite_pontos})


# ---------------------------------------------------------------- detalhe, edição e cancelamento


@rotas.get("/emissoes/{emissao_id}", response_class=HTMLResponse)
def ver_emissao(emissao_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_ver)):
    e = db.get(Emissao, emissao_id)
    if not e:
        raise HTTPException(404)
    if not pode_abrir(usuario, e):
        avisar(request, "Essa emissão é de outra pessoa: você vê as que emitiu ou vendeu.", "erro")
        return voltar("/emissoes")
    equipe = db.scalars(select(Usuario).order_by(Usuario.ativo.desc(), Usuario.nome)).all()
    agencias = db.scalars(select(Agencia).order_by(Agencia.ativo.desc(), Agencia.nome)).all()
    pedido = db.get(PedidoEmissao, e.pedido_id) if e.pedido_id else None
    from ..mvo.cobrancas import cobranca_da_emissao

    parceiros = [f for f in db.scalars(select(Fornecedor).where(Fornecedor.ativo.is_(True)).order_by(Fornecedor.nome))
                 if f.e_parceiro] if e.forma == "pagante" else []
    fatura = db.get(FaturaParceiro, e.fatura_parceiro_id) if e.fatura_parceiro_id else None
    return render(request, "mvo/emissao.html", usuario, e=e, equipe=equipe, metodos=METODOS_PAGAMENTO, parceiros=parceiros,
                  fatura_parceiro=fatura, pagamentos_parceiro=PAGAMENTOS_PARCEIRO,
                  cartoes=db.scalars(select(Cartao).where(Cartao.ativo.is_(True)).order_by(Cartao.nome)).all(),
                  na_fatura=regras_parceiros.por_extenso(e) if fatura else "",
                  agencias=agencias, pedido=pedido, link_bilhete=link_da_emissao(e),
                  cobranca=cobranca_da_emissao(db, e.id),
                  pode_alterar=pode(usuario, "emitir"), pode_excluir=pode(usuario, "milhas_operar"),
                  companhias=opcoes_companhias(db), contas_recebedoras=opcoes_contas_recebedoras(db))


@rotas.post("/emissoes/{emissao_id}")
async def alterar_emissao(emissao_id: int, request: Request, db: Session = Depends(get_db),
                          usuario: Usuario = Depends(pode_emitir)):
    e = db.get(Emissao, emissao_id)
    if not e:
        raise HTTPException(404)
    if not pode_abrir(usuario, e):
        raise SemPermissao(("emissoes_todas",))
    form = await request.form()
    localizador = _texto(form.get("localizador")).upper() or None
    if localizador and localizador != e.localizador and db.scalar(
        select(Emissao).where(Emissao.localizador == localizador, Emissao.status == "ativa", Emissao.id != e.id)
    ):
        avisar(request, f"Já existe outra emissão ativa com o localizador {localizador}.", "erro")
        return voltar(f"/emissoes/{e.id}")
    campos = dict(
        localizador=localizador, companhia=_texto(form.get("companhia")) or None,
        origem=_texto(form.get("origem"))[:3] or None, destino=_texto(form.get("destino"))[:3] or None,
        tipo_viagem=form.get("tipo_viagem") if form.get("tipo_viagem") in ("ida", "ida_volta") else None,
        data_ida=ler_data(form.get("data_ida")), data_volta=ler_data(form.get("data_volta")),
        hora_ida=form.get("hora_ida"), hora_volta=form.get("hora_volta"),
        preco_venda=ler_numero(form.get("preco_venda")), taxa_embarque=ler_numero(form.get("taxa_embarque")),
        taxa_bagagem=ler_numero(form.get("taxa_bagagem")), cliente_nome=_texto(form.get("cliente_nome")) or None,
        observacao=_texto(form.get("observacao")) or None,
    )
    if pode(usuario, "custos") and "outros_custos" in form:  # quem não vê custos não apaga o que o gestor lançou
        campos["outros_custos"] = ler_numero(form.get("outros_custos"))
    if pode(usuario, "custos") and "taxa_cartao" in form:
        campos["taxa_cartao"] = ler_numero(form.get("taxa_cartao"))
    if e.forma != "pagante" and "taxas_pagas_com" in form:   # por milhas: com o que as taxas foram pagas
        com = str(form.get("taxas_pagas_com") or "")
        cartao = db.get(Cartao, ler_inteiro(com[1:]) or 0) if com.startswith("c") else None
        parcelas = ler_inteiro(form.get("taxas_parcelas"))
        campos.update(taxas_pagas_com="cartao" if cartao else (com if com in TAXAS_PAGAS_COM and com != "cartao" else None),
                      cartao_id=cartao.id if cartao else None,
                      taxas_parcelas=(parcelas if parcelas and 1 <= parcelas <= 24 else 1) if cartao else None)
    if e.forma == "pagante" and "comissao_valor" in form:   # consolidadora ou operadora: o parceiro e a comissão
        campos["comissao_parceiro"], campos["comissao_parceiro_pct"] = comissao_do_parceiro(
            campos["preco_venda"], ler_numero(form.get("comissao_pct")), ler_numero(form.get("comissao_valor")))
        parceiro = db.get(Fornecedor, ler_inteiro(form.get("parceiro_id")) or 0)
        if parceiro is not None and parceiro.e_parceiro:
            campos["fornecedor_id"] = parceiro.id
        if form.get("pagamento_parceiro") in PAGAMENTOS_PARCEIRO:
            da_agencia = form.get("pagamento_parceiro") == "cartao_agencia"
            parcelas = ler_inteiro(form.get("cartao_parcelas"))
            campos["cartao_id"] = ler_inteiro(form.get("cartao_parceiro_id")) if da_agencia else None
            campos.update(pagamento_parceiro=form.get("pagamento_parceiro"),
                          cartao_agencia=(_texto(form.get("cartao_agencia"))[:40] or None) if da_agencia else None,
                          cartao_parcelas=(parcelas if parcelas and 1 <= parcelas <= 24 else 1) if da_agencia else None)
    if "observacao_voo" in form:
        campos["observacao_voo"] = _texto(form.get("observacao_voo")) or None
    if "emissor_id" in form:
        emissor = db.get(Usuario, ler_inteiro(form.get("emissor_id"))) if ler_inteiro(form.get("emissor_id")) else None
        if emissor:
            campos.update(emissor_id=emissor.id, emissor_nome=emissor.nome)
    if "vendedor_id" in form or "vendedores_form" in form:
        campos.update(ler_vendedores(db, form.getlist("vendedor_id"), campos.get("emissor_id", e.emissor_id)))
    if "agencia_id" in form:
        agencia_id = ler_inteiro(form.get("agencia_id"))
        campos["agencia_id"] = agencia_id if agencia_id and db.get(Agencia, agencia_id) else None
    if "agente" in form:   # quem pediu: fica o que foi escrito, com agência ou sem
        campos["agente"] = ler_agente(form.get("agente"))
    para_agencia = venda_para_agencia(db, campos.get("agencia_id", e.agencia_id))
    if para_agencia:   # para agência só existe quem emitiu
        campos.update(SEM_VENDEDOR)
        if not ve_todas(usuario) and campos.get("emissor_id", e.emissor_id) != usuario.id:
            avisar(request, "Emissão para agência só tem quem emitiu: ela precisa continuar com você em “Quem emitiu”.", "erro")
            return voltar(f"/emissoes/{e.id}")
    if not ve_todas(usuario):   # a emissão continua sendo de quem alterou: como emissor ou entre os vendedores
        ids = campos["vendedor_ids"] if "vendedor_ids" in campos else e.vendedor_ids
        primeiro = campos["vendedor_id"] if "vendedor_id" in campos else e.vendedor_id
        vendedores = [int(p) for p in (ids or "").split(",") if p.strip().isdigit()] or ([primeiro] if primeiro else [])
        if campos.get("emissor_id", e.emissor_id) != usuario.id and usuario.id not in vendedores:
            avisar(request, "A emissão precisa continuar com você em “Quem emitiu” ou em “Quem vendeu”.", "erro")
            return voltar(f"/emissoes/{e.id}")
    if "metodo_pagamento" in form:
        campos.update(metodo_pagamento=_texto(form.get("metodo_pagamento")) or None,
                      conta_recebedora=_texto(form.get("conta_recebedora")) or None,
                      conexoes=ler_inteiro(form.get("conexoes")))
    editar_emissao(db, e, **campos)
    registrar(db, usuario, "emissao_editada", f"emissao:{e.id}", e.localizador or f"emissão {e.id}", ip_de(request))
    db.commit()
    avisar(request, "Emissão salva.")
    return voltar(f"/emissoes/{e.id}")


@rotas.post("/emissoes/{emissao_id}/cancelar")
def cancelar(emissao_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_emitir)):
    e = db.get(Emissao, emissao_id)
    if not e:
        raise HTTPException(404)
    if not pode_abrir(usuario, e):
        raise SemPermissao(("emissoes_todas",))
    if e.status != "ativa":
        avisar(request, "Esta emissão já está cancelada.", "erro")
        return voltar(f"/emissoes/{e.id}")
    cancelar_emissao(db, e)
    registrar(db, usuario, "emissao_cancelada", f"emissao:{e.id}", e.localizador or f"emissão {e.id}", ip_de(request))
    db.commit()
    avisar(request, "Emissão cancelada." + (" Os pontos voltaram para a conta." if e.conta else ""))
    return voltar(f"/emissoes/{e.id}")


@rotas.post("/emissoes/{emissao_id}/excluir")
def apagar_emissao(emissao_id: int, request: Request, db: Session = Depends(get_db),
                   usuario: Usuario = Depends(pode_operar)):
    e = db.get(Emissao, emissao_id)
    if not e:
        raise HTTPException(404)
    if not pode_abrir(usuario, e):
        raise SemPermissao(("emissoes_todas",))
    descricao = f"Emissão {e.localizador or e.id} {e.rota}".strip()
    try:
        excluir_emissao(db, e)
    except ErroMVO as erro:
        db.rollback()
        avisar(request, str(erro), "erro")
        return voltar(f"/emissoes/{emissao_id}")
    registrar(db, usuario, "exclusao", f"emissao:{emissao_id}", descricao, ip_de(request))
    db.commit()
    avisar(request, f"{descricao} excluída.")
    return voltar("/emissoes?ver=canceladas")

