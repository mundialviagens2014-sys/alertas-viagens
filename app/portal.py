"""Portal das agências: outras agências se cadastram, a Mundial aprova e elas buscam voos em milhas pelo Voe Milhas
(gastando os créditos da Mundial, até o limite do mês de cada uma). Fica fora do MVO: contas próprias, telas
próprias (em /portal ou no endereço agencias.<domínio>) e nenhum acesso aos dados do MVO.

O que a agência vê de cada voo: programa, voo, horários, paradas, milhas, taxa e o preço da Mundial para agência
(Lista de preços, tipo Agência, ou o preço próprio da agência ligada a ela). Nunca o custo nem o lucro.
"""
from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import voemilhas as vm
from .models_mvo import Agencia, BuscaPortal, BuscaVoeMilhas, ContaPortal, PedidoEmissao
from .servicos import conferir_senha, gerar_hash_senha, gravar_estado, ler_estado

STATUS = {"pendente": "Esperando aprovação", "ativa": "Liberada", "recusada": "Recusada", "bloqueada": "Bloqueada"}
CHAVE_LIGADO = "portal_ligado"
CHAVE_LIMITE = "portal_limite_padrao"
LIMITE_PADRAO = 30            # créditos por mês, para cada agência, quando ninguém mudou
VALIDADE_LINK_SENHA = timedelta(hours=48)
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")
SENHA_MINIMA = 8


class FalhaPortal(ValueError):
    """Mensagem para a agência ver na tela."""


# ---------------------------------------------------------------- configuração (no MVO)


def ligado(db: Session) -> bool:
    return (ler_estado(db, CHAVE_LIGADO) or "1") == "1"


def limite_padrao(db: Session) -> int:
    try:
        return max(int(ler_estado(db, CHAVE_LIMITE) or LIMITE_PADRAO), 0)
    except ValueError:
        return LIMITE_PADRAO


def salvar_config(db: Session, ligar: bool, limite: int) -> None:
    gravar_estado(db, CHAVE_LIGADO, "1" if ligar else "0")
    gravar_estado(db, CHAVE_LIMITE, str(max(min(int(limite), 100000), 0)))


# ---------------------------------------------------------------- contas


def so_digitos(texto: str | None) -> str:
    return re.sub(r"\D", "", texto or "")


def cnpj_valido(cnpj: str) -> bool:
    d = so_digitos(cnpj)
    if len(d) != 14 or d == d[0] * 14:
        return False
    for tamanho in (12, 13):
        pesos = list(range(tamanho - 7, 1, -1)) + list(range(9, 1, -1))
        soma = sum(int(n) * p for n, p in zip(d[:tamanho], pesos))
        digito = 0 if soma % 11 < 2 else 11 - soma % 11
        if int(d[tamanho]) != digito:
            return False
    return True


def formatar_cnpj(cnpj: str | None) -> str:
    d = so_digitos(cnpj)
    return f"{d[:2]}.{d[2:5]}.{d[5:8]}/{d[8:12]}-{d[12:]}" if len(d) == 14 else (cnpj or "")


def conta_por_email(db: Session, email: str) -> ContaPortal | None:
    return db.scalar(select(ContaPortal).where(ContaPortal.email == (email or "").strip().lower()))


def cadastrar(db: Session, *, nome_agencia: str, cnpj: str, cidade: str, responsavel: str, email: str,
              whatsapp: str, senha: str, senha2: str) -> ContaPortal:
    """Conta nova, esperando aprovação. Levanta FalhaPortal com o que está errado."""
    nome_agencia, responsavel, cidade = nome_agencia.strip()[:160], responsavel.strip()[:160], cidade.strip()[:80]
    email = email.strip().lower()[:160]
    fone = so_digitos(whatsapp)
    if not nome_agencia or not responsavel:
        raise FalhaPortal("Preencha o nome da agência e o nome do responsável.")
    if not cnpj_valido(cnpj):
        raise FalhaPortal("Confira o CNPJ: ele não é válido.")
    if not EMAIL.match(email):
        raise FalhaPortal("Confira o e-mail.")
    if not 10 <= len(fone) <= 13:
        raise FalhaPortal("Confira o WhatsApp, com DDD.")
    if len(senha) < SENHA_MINIMA:
        raise FalhaPortal(f"A senha precisa ter pelo menos {SENHA_MINIMA} caracteres.")
    if senha != senha2:
        raise FalhaPortal("As duas senhas não são iguais.")
    if conta_por_email(db, email):
        raise FalhaPortal("Já existe um cadastro com esse e-mail. Entre com ele ou peça um link de senha nova à "
                          "Mundial Viagens.")
    conta = ContaPortal(nome_agencia=nome_agencia, cnpj=so_digitos(cnpj), cidade=cidade or None,
                        responsavel=responsavel, email=email, whatsapp=fone, senha_hash=gerar_hash_senha(senha))
    db.add(conta)
    db.flush()
    return conta


def entrar(db: Session, email: str, senha: str) -> ContaPortal | None:
    """A conta com esse e-mail e senha (qualquer situação: a tela explica pendente, recusada e bloqueada)."""
    conta = conta_por_email(db, email)
    if conta is None or not conferir_senha(senha, conta.senha_hash):
        return None
    conta.ultimo_acesso = datetime.now()
    return conta


def decidir(db: Session, conta: ContaPortal, status: str, quem: str, motivo: str = "") -> None:
    if status not in STATUS or status == "pendente":
        raise FalhaPortal("Situação inválida.")
    conta.status = status
    conta.decidido_por, conta.decidido_em = (quem or "")[:120] or None, datetime.now()
    conta.motivo = (motivo or "").strip()[:300] or None


def link_de_senha(db: Session, conta: ContaPortal) -> str:
    """Código para o link de senha nova (vale 48 horas e uma vez só). A Mundial copia e manda à agência."""
    conta.token_senha = secrets.token_urlsafe(24)
    conta.token_senha_ate = datetime.now() + VALIDADE_LINK_SENHA
    return conta.token_senha


def conta_do_link(db: Session, token: str) -> ContaPortal | None:
    if not token or len(token) > 64:
        return None
    conta = db.scalar(select(ContaPortal).where(ContaPortal.token_senha == token))
    if conta is None or not conta.token_senha_ate or conta.token_senha_ate < datetime.now():
        return None
    return conta


def trocar_senha(conta: ContaPortal, senha: str, senha2: str) -> None:
    if len(senha) < SENHA_MINIMA:
        raise FalhaPortal(f"A senha precisa ter pelo menos {SENHA_MINIMA} caracteres.")
    if senha != senha2:
        raise FalhaPortal("As duas senhas não são iguais.")
    conta.senha_hash = gerar_hash_senha(senha)
    conta.token_senha = conta.token_senha_ate = None


def pendentes(db: Session) -> int:
    return db.scalar(select(func.count(ContaPortal.id)).where(ContaPortal.status == "pendente")) or 0


# ---------------------------------------------------------------- créditos


def _inicio_do_mes(hoje: date | None = None) -> datetime:
    hoje = hoje or date.today()
    return datetime(hoje.year, hoje.month, 1)


def limite_da_conta(db: Session, conta: ContaPortal) -> int:
    return conta.limite_mes if conta.limite_mes is not None else limite_padrao(db)


def usados_no_mes(db: Session, conta_id: int, hoje: date | None = None) -> int:
    return int(db.scalar(select(func.coalesce(func.sum(BuscaPortal.creditos), 0)).where(
        BuscaPortal.conta_id == conta_id, BuscaPortal.criado_em >= _inicio_do_mes(hoje))) or 0)


def usados_por_conta(db: Session, hoje: date | None = None) -> dict[int, int]:
    linhas = db.execute(select(BuscaPortal.conta_id, func.sum(BuscaPortal.creditos))
                        .where(BuscaPortal.criado_em >= _inicio_do_mes(hoje)).group_by(BuscaPortal.conta_id)).all()
    return {c: int(s or 0) for c, s in linhas}


def restantes(db: Session, conta: ContaPortal) -> int:
    return max(limite_da_conta(db, conta) - usados_no_mes(db, conta.id), 0)


# ---------------------------------------------------------------- busca


def _recado_para_agencia(e: vm.FalhaVoeMilhas) -> str:
    """O erro do Voe Milhas, sem os detalhes internos da Mundial (chave, IP, teto, saldo)."""
    if e.codigo == "dados":
        return str(e)
    if e.codigo in ("limite",):
        return "Muitas buscas ao mesmo tempo. Espere um minuto e tente de novo."
    if e.codigo in ("tempo", "fora_do_ar"):
        return "As companhias demoraram para responder. Tente de novo daqui a pouco."
    return "A busca está indisponível agora. Tente mais tarde ou fale com a Mundial Viagens."


def _custa(db: Session, parametros: dict, conf: dict) -> int:
    """Quanto a busca pode gastar no limite da agência: nada, se a mesma busca acabou de ser feita (resposta guardada);
    senão, um crédito por programa pedido."""
    guardada = vm._guardada(db, "voos", vm._chave("voos", parametros), vm.cache_min(conf))
    return 0 if guardada is not None else len(parametros["programs"])


def buscar(db: Session, conta: ContaPortal, *, origem: str, destino: str, ida: date, volta: date | None = None,
           passageiros: int = 1, cabine: str = "economy", programas=None) -> BuscaPortal:
    """Busca de voos da agência (ida e, se pedir, volta). Confere o limite do mês dela antes de gastar."""
    if conta.status != "ativa":
        raise FalhaPortal("Sua conta ainda não está liberada para buscar.")
    conf = vm.configuracao(db)
    if not ligado(db) or not vm.configurada(conf) or vm.recusada(conf):
        raise FalhaPortal("A busca está indisponível agora. Tente mais tarde ou fale com a Mundial Viagens.")
    if volta is not None and volta < ida:
        raise FalhaPortal("A volta não pode ser antes da ida.")
    try:
        p_ida = vm.parametros_de_voo(origem, destino, ida, passageiros, cabine, programas)
        p_volta = vm.parametros_de_voo(destino, origem, volta, passageiros, cabine, programas) if volta else None
    except vm.FalhaVoeMilhas as e:
        raise FalhaPortal(str(e)) from e
    pode_gastar = _custa(db, p_ida, conf) + (_custa(db, p_volta, conf) if p_volta else 0)
    sobra = restantes(db, conta)
    if pode_gastar > sobra:
        raise FalhaPortal(
            f"Esta busca pode gastar até {pode_gastar} crédito{'s' if pode_gastar != 1 else ''} e restam {sobra} "
            "neste mês. Marque menos programas, busque só a ida ou fale com a Mundial Viagens para aumentar o limite.")
    quem = f"Portal: {conta.nome_agencia}"[:120]
    comum = dict(passageiros=passageiros, cabine=cabine, programas=p_ida["programs"], usuario=quem, conf=conf)
    try:
        b_ida = vm.buscar_voos(db, origem=p_ida["origin"], destino=p_ida["destination"], data=ida, **comum)
    except vm.FalhaVoeMilhas as e:
        raise FalhaPortal(_recado_para_agencia(e)) from e
    creditos = 0 if b_ida.do_cache else b_ida.creditos
    b_volta = None
    if p_volta:
        try:
            b_volta = vm.buscar_voos(db, origem=p_volta["origin"], destino=p_volta["destination"], data=volta, **comum)
            creditos += 0 if b_volta.do_cache else b_volta.creditos
        except vm.FalhaVoeMilhas:
            b_volta = None   # a ida vale; a tela avisa que a volta não veio
    resumo = f"{p_ida['origin']} → {p_ida['destination']} · {ida:%d/%m/%Y}" + (f" a {volta:%d/%m/%Y}" if volta else "")
    linha = BuscaPortal(conta_id=conta.id, busca_id=b_ida.id, volta_id=b_volta.id if b_volta else None,
                        creditos=creditos, resumo=resumo[:160])
    db.add(linha)
    db.flush()
    linha.volta_faltou = bool(p_volta and b_volta is None)
    return linha


def busca_da_conta(db: Session, conta: ContaPortal, busca_portal_id: int) -> BuscaPortal | None:
    """Só as buscas da própria agência abrem."""
    linha = db.get(BuscaPortal, busca_portal_id)
    return linha if linha is not None and linha.conta_id == conta.id else None


def ultimas_buscas(db: Session, conta: ContaPortal, limite: int = 8) -> list[BuscaPortal]:
    return db.scalars(select(BuscaPortal).where(BuscaPortal.conta_id == conta.id)
                      .order_by(BuscaPortal.id.desc()).limit(limite)).all()


def _agencia_para_preco(conta: ContaPortal) -> Agencia:
    """A agência ligada no MVO (com o preço próprio dela, se tiver) ou o preço geral para agência (B2B)."""
    return conta.agencia if conta.agencia is not None else Agencia(tipo_negocio="B2B")


def voos(db: Session, conta: ContaPortal, busca: BuscaVoeMilhas | None) -> list[vm.Voo]:
    """Os voos da busca com o preço da Mundial para a agência. O custo nunca é calculado aqui."""
    lista = vm.voos_da_busca(db, busca, agencia=_agencia_para_preco(conta), ver_custo=False)
    for v in lista:
        v.custo = None
    return lista


@dataclass
class Sentido:
    nome: str
    busca: BuscaVoeMilhas
    voos: list
    origem: str
    destino: str
    data: date | None
    passageiros: int
    cabine: str


def sentido(db: Session, conta: ContaPortal, nome: str, busca: BuscaVoeMilhas | None) -> Sentido | None:
    if busca is None:
        return None
    p = vm.parametros_de(busca)
    try:
        dia = date.fromisoformat(str(p.get("departureDate")))
    except ValueError:
        dia = None
    return Sentido(nome=nome, busca=busca, voos=voos(db, conta, busca), origem=str(p.get("origin") or ""),
                   destino=str(p.get("destination") or ""), data=dia, passageiros=int(p.get("passengers") or 1),
                   cabine=str(p.get("cabin") or "economy"))


def achar_voo(lista: list[vm.Voo], chave: str) -> vm.Voo | None:
    """O voo pela chave "programa|número|saída" que vai no formulário."""
    return next((v for v in lista if f"{v.programa}|{v.numero}|{v.saida}" == chave), None)


# ---------------------------------------------------------------- pedido de emissão


def pedir_emissao(db: Session, conta: ContaPortal, ida: Sentido, voo_ida: vm.Voo, volta: Sentido | None = None,
                  voo_volta: vm.Voo | None = None, passageiros_texto: str = "", observacoes: str = "") -> PedidoEmissao:
    """O pedido cai em Pedidos de emissão no MVO, com o voo, o preço mostrado e a agência."""
    if conta.status != "ativa":
        raise FalhaPortal("Sua conta ainda não está liberada.")
    linhas = [f"Pedido feito no Portal das agências por {conta.responsavel} ({conta.nome_agencia}, "
              f"CNPJ {formatar_cnpj(conta.cnpj)})."]
    for nome, s, v in (("Ida", ida, voo_ida), ("Volta", volta, voo_volta)):
        if s is None or v is None:
            continue
        linhas.append(f"{nome}: {s.origem} → {s.destino} em {s.data:%d/%m/%Y} · {v.programa} · "
                      f"{' '.join(x for x in (v.companhia, v.numero) if x)} · {v.saida} → {v.chegada} · "
                      f"{v.paradas_texto or ''} · {v.milhas:,} milhas + R$ {v.taxa:.2f} de taxa por pessoa"
                      .replace(",", "."))
    if observacoes.strip():
        linhas.append("Observações da agência: " + observacoes.strip()[:1000])
    preco = None
    if voo_ida.venda is not None and (voo_volta is None or voo_volta.venda is not None):
        preco = round(voo_ida.venda + (voo_volta.venda if voo_volta else 0), 2)
        linhas.append(f"Preço mostrado à agência (todos os passageiros, com taxas): R$ {preco:,.2f}"
                      .replace(",", "X").replace(".", ",").replace("X", "."))
    pedido = PedidoEmissao(
        status="aguardando", requisitante_nome=conta.responsavel[:160], agencia_id=conta.agencia_id,
        contato=" · ".join(x for x in (conta.whatsapp, conta.email) if x)[:160],
        tipo_emissao="ida_volta" if voo_volta else "simples", programa=voo_ida.programa,
        companhia=voo_ida.companhia or None, origem=ida.origem[:3], destino=ida.destino[:3], data_ida=ida.data,
        data_volta=volta.data if volta and voo_volta else None, qtd_passageiros=ida.passageiros,
        passageiros=passageiros_texto.strip()[:4000] or None, observacoes="\n".join(linhas),
        preco_combinado=preco, usuario=f"Portal: {conta.nome_agencia}"[:120], portal_conta_id=conta.id)
    if conta.agencia_id is None:   # sem agência ligada, o nome aparece no lugar dela
        pedido.requisitante_nome = f"{conta.nome_agencia} · {conta.responsavel}"[:160]
    db.add(pedido)
    db.flush()
    return pedido


def pedidos_da_conta(db: Session, conta: ContaPortal, limite: int = 30) -> list[PedidoEmissao]:
    return db.scalars(select(PedidoEmissao).where(PedidoEmissao.portal_conta_id == conta.id)
                      .order_by(PedidoEmissao.id.desc()).limit(limite)).all()


def ligar_agencia(db: Session, conta: ContaPortal, agencia_id: int | None, criar: bool = False) -> None:
    """Liga a conta a uma agência do MVO (preços próprios e pedidos no nome dela), ou cria a agência com os dados
    do cadastro."""
    if criar:
        agencia = Agencia(nome=conta.nome_agencia, documento=conta.cnpj, cidade=conta.cidade,
                          telefone=conta.whatsapp, email_comercial=conta.email, tipo_negocio="B2B")
        db.add(agencia)
        db.flush()
        conta.agencia_id = agencia.id
    else:
        conta.agencia_id = agencia_id if agencia_id and db.get(Agencia, agencia_id) else None
