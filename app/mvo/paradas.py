"""Milhas paradas: as sobras das contas e por que cada uma está parada.

Regras do dono (16/12/2026):
- **Sobra baixa**: saldo abaixo do mínimo para emitir (LATAM 6.000, Smiles 15.000, TAP 38.000; os outros programas não
  têm mínimo de emissão, mas a sobra pequena também entra aqui, "para dar celeridade no uso": a da Azul em geral vira
  prejuízo, as outras viram resgate de produto barato). Dar baixa como perda é só do Administrador, e a tela mostra
  quanto se perdeu no mês, por programa e no total.
- **Sem movimentação**: alerta a partir de 15 dias; o ciclo ideal de uso é de até 30 dias.
- **Valor parado**: conta a partir de 30 dias sem movimentação.
- **Titular não responde**: duas tentativas de contato seguidas sem resultado.
- **Pendência** (bloqueio e outras): justificativa e prazo escritos à mão; um bloqueio pode levar até 6 meses, então a
  tela mostra quanto falta para o prazo.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from ..busca import sem_acento
from ..models import ProgramaMilhas, Usuario
from ..models_mvo import (CANAIS_CONTATO, RESULTADOS_CONTATO, TIPOS_LANCAMENTO, TIPOS_PENDENCIA, AndamentoPendencia,
                          Colaborador, ContaPrograma, ContatoTitular, Lancamento, PendenciaConta)
from ..servicos import gravar_estado, ler_estado
from .contas import ErroMVO, lancar

CHAVE = "milhas_paradas"
# mínimo de milhas para emitir passagem, pelo nome do programa (o que não está aqui usa `minimo_outros`)
MINIMOS_PADRAO = (("latam", 6_000), ("smiles", 15_000), ("tap", 38_000))
PADRAO = {"minimo_outros": 5_000, "dias_alerta": 15, "dias_parado": 30, "tentativas": 2, "minimos": {}}

SITUACOES = {
    "pendencia": "Com pendência",
    "titular": "Titular não responde",
    "baixa": "Sobra baixa",
    "parada": "Parada (30 dias ou mais)",
    "alerta": "Sem movimentação (alerta)",
    "disponivel": "Em uso",
}
SAIDAS = ("emissao", "transferencia_saida", "resgate")
SEM_RESULTADO = ("sem_resposta", "sem_token")


# ---------------------------------------------------------------- configuração


def configuracao(db: Session) -> dict:
    try:
        guardado = json.loads(ler_estado(db, CHAVE) or "{}")
    except ValueError:
        guardado = {}
    conf = {**PADRAO, **{k: v for k, v in guardado.items() if k in PADRAO}}
    conf["minimos"] = {str(k): int(v) for k, v in (conf.get("minimos") or {}).items() if isinstance(v, (int, float))}
    return conf


def salvar_configuracao(db: Session, *, minimos: dict[str, int | None], minimo_outros: int | None,
                        dias_alerta: int | None, dias_parado: int | None, tentativas: int | None) -> dict:
    atual = configuracao(db)
    alerta = max(1, min(365, dias_alerta or atual["dias_alerta"]))
    conf = {
        "minimos": {p: max(0, int(v)) for p, v in minimos.items() if v is not None},
        "minimo_outros": max(0, minimo_outros if minimo_outros is not None else atual["minimo_outros"]),
        "dias_alerta": alerta,
        "dias_parado": max(alerta, min(730, dias_parado or atual["dias_parado"])),
        "tentativas": max(1, min(10, tentativas or atual["tentativas"])),
    }
    gravar_estado(db, CHAVE, json.dumps(conf, ensure_ascii=False))
    return conf


def minimo_do_programa(conf: dict, programa: str) -> int:
    """O saldo abaixo do qual a conta é "sobra baixa": o que foi configurado para o programa; senão o mínimo de
    emissão conhecido (LATAM, Smiles, TAP); senão o corte dos outros programas."""
    if programa in conf["minimos"]:
        return conf["minimos"][programa]
    nome = sem_acento(programa or "").lower()
    for trecho, pontos in MINIMOS_PADRAO:
        if trecho in nome:
            return pontos
    return conf["minimo_outros"]


def tem_minimo_de_emissao(conf: dict, programa: str) -> bool:
    nome = sem_acento(programa or "").lower()
    return programa in conf["minimos"] or any(t in nome for t, _ in MINIMOS_PADRAO)


# ---------------------------------------------------------------- a situação de cada conta


@dataclass
class Parada:
    conta: ContaPrograma
    situacao: str
    minimo: int
    ultimo_movimento: date | None      # None: a conta nunca teve lançamento
    dias: int                          # dias sem movimentação
    pendencia: PendenciaConta | None = None
    tentativas: int = 0                # tentativas de contato seguidas sem resultado
    ultimo_contato: ContatoTitular | None = None
    validade: date | None = None       # o lote que vence primeiro, quando há

    @property
    def nome_situacao(self) -> str:
        return SITUACOES[self.situacao]

    @property
    def pontos(self) -> int:
        return self.conta.saldo or 0

    @property
    def valor(self) -> float:
        return round(self.conta.custo_total or 0.0, 2)

    @property
    def sobra_baixa(self) -> bool:
        return 0 < self.pontos < self.minimo

    @property
    def conta_como_parada(self) -> bool:
        """Entra no "valor parado": tem saldo e não é usada (ou não pode ser) no ciclo de 30 dias."""
        return self.pontos > 0 and self.situacao != "disponivel" and self.situacao != "alerta"


def falta_para(prazo: date, hoje: date | None = None) -> dict:
    """Quanto falta para o prazo de uma pendência (ou há quanto venceu), em dias e por extenso."""
    hoje = hoje or date.today()
    dias = (prazo - hoje).days
    n = abs(dias)
    meses, resto = divmod(n, 30)
    if n == 0:
        texto = "vence hoje"
    else:
        partes = ([f"{meses} {'mês' if meses == 1 else 'meses'}"] if meses else []) + (
            [f"{resto} dia{'s' if resto != 1 else ''}"] if resto or not meses else [])
        texto = ("faltam " if dias > 0 else "venceu há ") + " e ".join(partes)
        if dias > 0 and n == 1:
            texto = "falta 1 dia"
    return {"dias": dias, "texto": texto, "vencida": dias < 0, "perto": 0 <= dias <= 7}


def andamento_do_prazo(p: PendenciaConta, hoje: date | None = None) -> int:
    """De 0 a 100: quanto do tempo entre a abertura e o prazo já passou (a barra da tela)."""
    hoje = hoje or date.today()
    total = (p.prazo - p.aberta_em.date()).days
    if total <= 0:
        return 100
    return max(0, min(100, round((hoje - p.aberta_em.date()).days * 100 / total)))


def _ultimos_movimentos(db: Session, ids: list[int], hoje: date) -> tuple[dict[int, date], dict[int, date]]:
    """Por conta: a data do último lançamento (qualquer um) e a da última saída de uso."""
    if not ids:
        return {}, {}
    base = (Lancamento.conta_id.in_(ids), Lancamento.status == "ativo", Lancamento.data_efetivacao <= hoje)
    todos = dict(db.execute(select(Lancamento.conta_id, func.max(Lancamento.data_efetivacao)).where(*base)
                            .group_by(Lancamento.conta_id)).all())
    usos = dict(db.execute(select(Lancamento.conta_id, func.max(Lancamento.data_efetivacao))
                           .where(*base, Lancamento.tipo.in_(SAIDAS)).group_by(Lancamento.conta_id)).all())
    return todos, usos


def _tentativas(contatos: list[ContatoTitular], ultimo_uso: date | None) -> int:
    """Quantas tentativas seguidas sem resultado, das mais recentes para trás. Uma resposta, ou a conta ter sido
    usada depois, zera a contagem."""
    n = 0
    for c in sorted(contatos, key=lambda c: (c.quando, c.id), reverse=True):
        if c.resultado not in SEM_RESULTADO or (ultimo_uso and ultimo_uso > c.quando.date()):
            break
        n += 1
    return n


def levantar(db: Session, conta_ids: list[int] | None = None, hoje: date | None = None) -> list[Parada]:
    """A situação de cada conta ativa da agência com saldo (ou com pendência aberta). A primeira que valer:
    pendência, titular não responde, sobra baixa, parada (30 dias), alerta (15 dias), em uso."""
    from .validade import restos

    hoje = hoje or date.today()
    conf = configuracao(db)
    abertas: dict[int, PendenciaConta] = {}
    consulta_p = select(PendenciaConta).where(PendenciaConta.resolvida_em.is_(None)).order_by(PendenciaConta.prazo)
    if conta_ids is not None:
        consulta_p = consulta_p.where(PendenciaConta.conta_id.in_(conta_ids or [0]))
    for p in db.scalars(consulta_p):
        abertas.setdefault(p.conta_id, p)
    consulta = (select(ContaPrograma).join(Colaborador)
                .where(ContaPrograma.ativa.is_(True), Colaborador.ativo.is_(True), ContaPrograma.uso_pessoal.is_(False))
                .options(selectinload(ContaPrograma.colaborador)))
    if conta_ids is not None:
        consulta = consulta.where(ContaPrograma.id.in_(conta_ids or [0]))
    else:
        consulta = consulta.where((ContaPrograma.saldo > 0) | ContaPrograma.id.in_(list(abertas) or [0]))
    contas = db.scalars(consulta).all()
    ids = [c.id for c in contas]
    movimentos, usos = _ultimos_movimentos(db, ids, hoje)
    contatos: dict[int, list[ContatoTitular]] = {}
    if ids:
        for c in db.scalars(select(ContatoTitular).where(ContatoTitular.conta_id.in_(ids))):
            contatos.setdefault(c.conta_id, []).append(c)
    lotes = restos(db, ids) if ids else {}
    linhas = []
    for conta in contas:
        ultimo = movimentos.get(conta.id)
        referencia = ultimo or (conta.criado_em.date() if conta.criado_em else hoje)
        dias = max(0, (hoje - referencia).days)
        dela = contatos.get(conta.id, [])
        tentativas = _tentativas(dela, usos.get(conta.id))
        minimo = minimo_do_programa(conf, conta.programa)
        saldo = conta.saldo or 0
        if conta.id in abertas:
            situacao = "pendencia"
        elif tentativas >= conf["tentativas"]:
            situacao = "titular"
        elif 0 < saldo < minimo:
            situacao = "baixa"
        elif dias >= conf["dias_parado"]:
            situacao = "parada"
        elif dias >= conf["dias_alerta"]:
            situacao = "alerta"
        else:
            situacao = "disponivel"
        vivos = [i["lote"].data for i in lotes.get(conta.id, []) if i["resto"] > 0]
        linhas.append(Parada(conta, situacao, minimo, ultimo, dias, abertas.get(conta.id), tentativas,
                             max(dela, key=lambda c: (c.quando, c.id)) if dela else None, min(vivos) if vivos else None))
    return sorted(linhas, key=lambda l: (-l.dias, -l.valor, l.conta.colaborador.nome))


def da_conta(db: Session, conta: ContaPrograma) -> Parada | None:
    linhas = levantar(db, [conta.id])
    return linhas[0] if linhas else None


@dataclass
class Marca:
    """O aviso que as outras telas mostram na conta (Disponibilidade, nova emissão)."""
    situacao: str                      # "pendencia" ou "titular"
    pendencia: PendenciaConta | None = None
    tentativas: int = 0


def marcas(db: Session) -> dict[int, Marca]:
    """As contas com pendência aberta ou com o titular sem responder: é o que quem vai emitir precisa saber. Leve:
    olha só as contas que têm pendência ou tentativa de contato registrada."""
    saida: dict[int, Marca] = {}
    for p in db.scalars(select(PendenciaConta).where(PendenciaConta.resolvida_em.is_(None)).order_by(PendenciaConta.prazo)):
        saida.setdefault(p.conta_id, Marca("pendencia", p))
    contatos: dict[int, list[ContatoTitular]] = {}
    for c in db.scalars(select(ContatoTitular)):
        contatos.setdefault(c.conta_id, []).append(c)
    falta = [i for i in contatos if i not in saida]
    if falta:
        _, usos = _ultimos_movimentos(db, falta, date.today())
        minimo = configuracao(db)["tentativas"]
        for conta_id in falta:
            n = _tentativas(contatos[conta_id], usos.get(conta_id))
            if n >= minimo:
                saida[conta_id] = Marca("titular", tentativas=n)
    return saida


@dataclass
class Prioridade:
    """Conta que deve ser usada antes das outras: está parada, em alerta ou com milhas perto de vencer."""
    dias: int                  # dias sem movimentação
    parada: bool               # passou do ciclo (30 dias)
    vence: date | None = None  # milhas que vencem nos próximos 30 dias

    @property
    def ordem(self) -> tuple:
        # vencendo primeiro (a data mais próxima na frente); depois a parada há mais tempo
        return (0, self.vence.toordinal(), -self.dias) if self.vence else (1, 0, -self.dias)

    @property
    def texto(self) -> str:
        partes = []
        if self.vence:
            partes.append(f"vence em {self.vence:%d/%m}")
        if self.parada:
            partes.append(f"parada há {self.dias} dias")
        elif self.dias:
            partes.append(f"{self.dias} dias sem uso")
        return ", ".join(partes)


def prioridades(db: Session, hoje: date | None = None) -> dict[int, Prioridade]:
    """As contas para usar primeiro (decisão do dono, 16/12: girar o estoque parado vale mais do que a margem de uma
    emissão, "quanto mais tempo a gente demora para utilizar, mais fácil ter problemas para usar"). Entram as contas
    com saldo útil paradas há 15 dias ou mais, ou com milhas vencendo em 30 dias. Ficam de fora as que não dá para
    usar agora (pendência, titular sem responder) e as sobras abaixo do mínimo."""
    from .validade import proximas

    hoje = hoje or date.today()
    conf = configuracao(db)
    travadas = marcas(db)
    contas = db.execute(
        select(ContaPrograma.id, ContaPrograma.programa, ContaPrograma.saldo, ContaPrograma.criado_em).join(Colaborador)
        .where(ContaPrograma.ativa.is_(True), Colaborador.ativo.is_(True), ContaPrograma.uso_pessoal.is_(False),
               ContaPrograma.saldo > 0)).all()
    uteis = {c.id: c for c in contas if c.id not in travadas and c.saldo >= minimo_do_programa(conf, c.programa)}
    movimentos, _ = _ultimos_movimentos(db, list(uteis), hoje)
    vencendo: dict[int, date] = {}
    for v in proximas(db, hoje):
        if v["conta"].id in uteis and not v["vencida"]:
            vencendo.setdefault(v["conta"].id, v["data"])
    saida = {}
    for conta_id, c in uteis.items():
        referencia = movimentos.get(conta_id) or (c.criado_em.date() if c.criado_em else hoje)
        dias = max(0, (hoje - referencia).days)
        if dias >= conf["dias_alerta"] or conta_id in vencendo:
            saida[conta_id] = Prioridade(dias, dias >= conf["dias_parado"], vencendo.get(conta_id))
    return saida


def usar_primeiro(linhas: list, prioridade: dict[int, Prioridade], travadas: dict[int, Marca]) -> list:
    """A lista de contas com as de usar primeiro na frente e, no fim, as que não dá para usar agora (pendência,
    titular sem responder). Dentro de cada parte fica a ordem que já vinha (menor custo)."""
    def chave(l):
        conta_id = l.conta.id
        if conta_id in travadas:
            return (2, ())
        return (0, prioridade[conta_id].ordem) if conta_id in prioridade else (1, ())
    return sorted(linhas, key=chave)


@dataclass
class Grupo:
    chave: str
    nome: str
    linhas: list[Parada] = field(default_factory=list)

    @property
    def pontos(self) -> int:
        return sum(l.pontos for l in self.linhas)

    @property
    def valor(self) -> float:
        return round(sum(l.valor for l in self.linhas), 2)


def agrupar(linhas: list[Parada]) -> list[Grupo]:
    grupos = {k: Grupo(k, nome) for k, nome in SITUACOES.items() if k != "disponivel"}
    for l in linhas:
        if l.situacao in grupos:
            grupos[l.situacao].linhas.append(l)
    grupos["pendencia"].linhas.sort(key=lambda l: l.pendencia.prazo)
    return list(grupos.values())


def resumo(linhas: list[Parada]) -> dict:
    paradas = [l for l in linhas if l.conta_como_parada]
    alerta = [l for l in linhas if l.situacao == "alerta"]
    return {"parado_valor": round(sum(l.valor for l in paradas), 2), "parado_pontos": sum(l.pontos for l in paradas),
            "parado_contas": len(paradas), "alerta_valor": round(sum(l.valor for l in alerta), 2),
            "alerta_pontos": sum(l.pontos for l in alerta), "alerta_contas": len(alerta)}


# ---------------------------------------------------------------- contato com o titular


def registrar_contato(db: Session, conta: ContaPrograma, *, canal: str, resultado: str, observacao: str | None,
                      usuario: str | None) -> ContatoTitular:
    c = ContatoTitular(conta_id=conta.id, canal=canal if canal in CANAIS_CONTATO else "whatsapp",
                       resultado=resultado if resultado in RESULTADOS_CONTATO else "sem_resposta",
                       observacao=(observacao or "").strip()[:500] or None, por=usuario)
    db.add(c)
    db.flush()
    return c


def contatos_da_conta(db: Session, conta_id: int, limite: int = 12) -> list[ContatoTitular]:
    return list(db.scalars(select(ContatoTitular).where(ContatoTitular.conta_id == conta_id)
                           .order_by(ContatoTitular.quando.desc(), ContatoTitular.id.desc()).limit(limite)))


# ---------------------------------------------------------------- pendências


def abrir_pendencia(db: Session, conta: ContaPrograma, *, tipo: str, justificativa: str, prazo: date | None,
                    responsavel: Usuario | None, usuario: str | None) -> PendenciaConta:
    justificativa = " ".join((justificativa or "").split())
    if not justificativa:
        raise ErroMVO("Escreva a justificativa da pendência (o que aconteceu com a conta).")
    if prazo is None:
        raise ErroMVO("Informe o prazo para a pendência ser resolvida.")
    if prazo < date.today():
        raise ErroMVO("O prazo da pendência é de hoje em diante.")
    if db.scalar(select(PendenciaConta.id).where(PendenciaConta.conta_id == conta.id, PendenciaConta.resolvida_em.is_(None))):
        raise ErroMVO("Esta conta já tem uma pendência aberta: registre o andamento nela ou resolva antes de abrir outra.")
    p = PendenciaConta(conta_id=conta.id, tipo=tipo if tipo in TIPOS_PENDENCIA else "outro", justificativa=justificativa[:2000],
                       prazo=prazo, responsavel_id=responsavel.id if responsavel else None,
                       responsavel_nome=responsavel.nome if responsavel else None, aberta_por=usuario)
    db.add(p)
    db.flush()
    return p


def anotar(db: Session, p: PendenciaConta, texto: str, usuario: str | None, novo_prazo: date | None = None) -> AndamentoPendencia:
    """Um andamento. Mudar o prazo exige o texto (o motivo), para a prorrogação não virar hábito."""
    texto = " ".join((texto or "").split())
    if not p.aberta:
        raise ErroMVO("Esta pendência já foi resolvida.")
    if not texto:
        raise ErroMVO("Escreva o que foi feito" + (" e o motivo do novo prazo." if novo_prazo else "."))
    muda = novo_prazo is not None and novo_prazo != p.prazo
    if muda and novo_prazo < date.today():
        raise ErroMVO("O novo prazo é de hoje em diante.")
    a = AndamentoPendencia(pendencia_id=p.id, texto=texto[:2000], por=usuario,
                           prazo_antigo=p.prazo if muda else None, prazo_novo=novo_prazo if muda else None)
    if muda:
        p.prazo = novo_prazo
    db.add(a)
    db.flush()
    return a


def resolver(db: Session, p: PendenciaConta, resolucao: str, usuario: str | None) -> None:
    resolucao = " ".join((resolucao or "").split())
    if not p.aberta:
        raise ErroMVO("Esta pendência já foi resolvida.")
    if not resolucao:
        raise ErroMVO("Escreva como a pendência foi resolvida.")
    p.resolvida_em, p.resolvida_por, p.resolucao = datetime.now(), usuario, resolucao[:2000]
    db.flush()


def pendencias_da_conta(db: Session, conta_id: int) -> list[PendenciaConta]:
    return list(db.scalars(select(PendenciaConta).where(PendenciaConta.conta_id == conta_id)
                           .options(selectinload(PendenciaConta.andamentos))
                           .order_by(PendenciaConta.resolvida_em.is_not(None), PendenciaConta.aberta_em.desc())))


def pendencias_abertas(db: Session, usuario: Usuario | None = None) -> list[PendenciaConta]:
    """As pendências abertas, a de prazo mais próximo primeiro. Com `usuario`, só as dele."""
    consulta = (select(PendenciaConta).where(PendenciaConta.resolvida_em.is_(None))
                .options(selectinload(PendenciaConta.conta).selectinload(ContaPrograma.colaborador))
                .order_by(PendenciaConta.prazo))
    if usuario is not None:
        consulta = consulta.where(PendenciaConta.responsavel_id == usuario.id)
    return list(db.scalars(consulta))


def vencidas(db: Session) -> int:
    return db.scalar(select(func.count(PendenciaConta.id)).where(PendenciaConta.resolvida_em.is_(None),
                                                                PendenciaConta.prazo < date.today())) or 0


def resumo_pendencias(db: Session, ano: int, mes: int) -> dict:
    """O mês das pendências: abertas, resolvidas (no prazo e fora) e o tempo médio para resolver."""
    inicio = datetime(ano, mes, 1)
    fim = datetime(ano + (mes == 12), mes % 12 + 1, 1)
    abertas = db.scalar(select(func.count(PendenciaConta.id)).where(PendenciaConta.aberta_em >= inicio,
                                                                   PendenciaConta.aberta_em < fim)) or 0
    resolvidas = list(db.scalars(select(PendenciaConta).where(PendenciaConta.resolvida_em >= inicio,
                                                              PendenciaConta.resolvida_em < fim)))
    no_prazo = sum(1 for p in resolvidas if p.resolvida_em.date() <= p.prazo)
    dias = [(p.resolvida_em - p.aberta_em).days for p in resolvidas]
    return {"abertas": abertas, "resolvidas": len(resolvidas), "no_prazo": no_prazo,
            "fora_do_prazo": len(resolvidas) - no_prazo, "media_dias": round(sum(dias) / len(dias)) if dias else None}


# ---------------------------------------------------------------- baixa como perda e as perdas do mês


def dar_baixa(db: Session, conta: ContaPrograma, motivo: str, usuario: str | None) -> Lancamento:
    """A sobra inteira sai do estoque como perda (só o Administrador; a rota confere). Vale só para sobra baixa."""
    motivo = " ".join((motivo or "").split())
    saldo = conta.saldo or 0
    if saldo <= 0:
        raise ErroMVO("Esta conta não tem sobra para dar baixa.")
    if saldo >= minimo_do_programa(configuracao(db), conta.programa):
        raise ErroMVO("Só se dá baixa em sobra abaixo do mínimo do programa: esta conta ainda tem milhas para usar.")
    if not motivo:
        raise ErroMVO("Escreva o motivo da baixa.")
    return lancar(db, conta, "baixa_sobra", saldo, observacao=f"Baixa de sobra como perda: {motivo[:400]}", usuario=usuario)


def perdas_do_mes(db: Session, ano: int, mes: int) -> dict:
    """O que se perdeu no mês, por programa e no total: as sobras baixadas e, à parte, as milhas que expiraram."""
    inicio = date(ano, mes, 1)
    fim = date(ano + (mes == 12), mes % 12 + 1, 1)
    linhas = db.execute(
        select(ContaPrograma.programa, Lancamento.tipo, func.count(Lancamento.id), func.coalesce(func.sum(-Lancamento.pontos), 0),
               func.coalesce(func.sum(Lancamento.valor), 0))
        .join(ContaPrograma, ContaPrograma.id == Lancamento.conta_id)
        .where(Lancamento.tipo.in_(("baixa_sobra", "expiracao")), Lancamento.status == "ativo",
               Lancamento.data_efetivacao >= inicio, Lancamento.data_efetivacao < fim)
        .group_by(ContaPrograma.programa, Lancamento.tipo)).all()
    vazio = lambda: {"qtd": 0, "pontos": 0, "valor": 0.0}   # noqa: E731
    programas: dict[str, dict] = {}
    total = {"baixa": vazio(), "expiracao": vazio(), "tudo": vazio()}
    for programa, tipo, qtd, pontos, valor in linhas:
        p = programas.setdefault(programa, {"programa": programa, "baixa": vazio(), "expiracao": vazio(), "tudo": vazio()})
        for alvo in (p["baixa" if tipo == "baixa_sobra" else "expiracao"], p["tudo"],
                     total["baixa" if tipo == "baixa_sobra" else "expiracao"], total["tudo"]):
            alvo["qtd"] += qtd
            alvo["pontos"] += int(pontos or 0)
            alvo["valor"] = round(alvo["valor"] + float(valor or 0), 2)
    return {"programas": sorted(programas.values(), key=lambda p: -p["tudo"]["valor"]), "total": total}


def programas_conhecidos(db: Session) -> list[str]:
    nomes = set(db.scalars(select(ProgramaMilhas.nome))) | set(db.scalars(select(ContaPrograma.programa).distinct()))
    return sorted(n for n in nomes if n)


assert "baixa_sobra" in TIPOS_LANCAMENTO
