"""Robô de venda de milhas no Telegram: o preço de cada programa e os pedidos de compra dos grupos.

O preço de venda é o custo médio das milhas (o estoque das contas, na Disponibilidade, mais as compras de
fornecedores ainda não recebidas, cada uma pesando pela quantidade) com a margem de cada programa (ex.: LATAM 12%,
Smiles 10%); programa sem margem própria usa a margem padrão (12% no começo). Nos grupos de compradores, quem escreve "compro Smiles" recebe uma resposta simples só com o preço; quem
responde à mensagem do robô ou escreve no privado da conta da agência vira um interessado no MVO.

A parte do Telegram (ler, responder) fica em collectors/telegram_vendas.py; aqui fica o que não depende dele.
"""
import json
import math
import re
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from ..aeroportos import sem_acento
from .mil import em_mil, ler_mil  # noqa: F401  (o padrão único dos campos de milhas: sempre em mil)
from ..models_mvo import (
    BloqueioVendaMilhas,
    Colaborador,
    CompradorMilhas,
    CompraExterna,
    ContaPrograma,
    GrupoCompradores,
    InteressadoMilhas,
    MensagemCompradorMilhas,
    RegraVendaMilhas,
    RespostaVendaMilhas,
)
from ..programas import PROGRAMAS_PADRAO
from ..servicos import gravar_estado, ler_estado

PREFIXO = "venda_milhas:"
MENSAGEM_PADRAO = "{preco}"  # como os vendedores respondem nos grupos: só o valor do milheiro ("19,04")
MENSAGEM_ANTIGA = "{programa}: R$ {preco} o milheiro"  # o padrão até ce289a6: quem não mudou passa para o novo
PADROES = {
    "ligado": "0",
    "margem": "12",  # % sobre o custo médio: a padrão, para programa sem margem própria
    "margens": "",  # margem de cada programa, em JSON: {"LATAM Pass": 12, "Smiles": 10}
    "precos_fixos": "",  # preço digitado de cada programa, em JSON: {"Smiles": 19.5} (não segue o custo)
    "quantidades": "",  # milhas à venda digitadas para o robô, em JSON: {"LATAM Pass": 300000} (no lugar do estoque)
    "horarios_semana": "",  # horário de cada dia, em JSON: {"0": ["09:00", "18:00"], "5": ["08:00", "12:00"]}
    "maximos": "",  # o máximo de milhas por pedido, em JSON: {"Smiles": 20000} (pedido maior fica sem resposta)
    "mensagem": MENSAGEM_PADRAO,
    # limites com nomes novos desde 09/12 ("pode mandar mensagem quantas vezes for preciso"): os valores antigos
    # (intervalo_grupo 1 min, max_hora 30, repetir_horas 12 h para a mesma pessoa) ficam para trás
    "minutos_grupo": "0",  # minutos entre duas respostas no mesmo grupo (0: responde todo pedido)
    "respostas_hora": "60",  # respostas por hora, somando os grupos: a proteção contra o bloqueio do Telegram
    "fora": "",  # programas que o robô não vende (separados por |)
    "dias": "0,1,2,3,4,5,6",  # dias em que o robô trabalha (0 = segunda)
    "hora_inicio": "00:00",  # responde os pedidos deste horário...
    "hora_fim": "23:59",  # ...até este (se o fim é antes do início, passa da meia-noite)
    "horarios_tabela": "",  # horários em que posta a tabela de preços nos grupos (vazio: só responde)
    # o comprador disse quanto paga e é mais que o nosso preço: responde com o valor dele, nunca abaixo (10/12)
    "nao_baixar_oferta": "1",
}
DIAS_SEMANA = ["seg", "ter", "qua", "qui", "sex", "sáb", "dom"]
CHAVE_TABELA = PREFIXO + "ultima_tabela"  # o último horário em que a tabela foi postada (AAAA-MM-DD HH:MM)
ATRASO_MAXIMO_TABELA = timedelta(minutes=30)  # site fora do ar no horário: a tabela daquele horário não sai depois
CHAVE_DESDE = PREFIXO + "privado_desde"  # quando o robô foi ligado: o privado só conta dali em diante
CHAVE_RODADA = PREFIXO + "ultima_rodada"
STATUS_A_RECEBER = ("pendente", "paga")  # compras de fornecedor que ainda não viraram pontos na conta
IDADE_MAXIMA = timedelta(minutes=30)  # pedido mais velho que isso (robô parado) fica sem resposta
TAMANHO_MAXIMO = 400  # mensagem maior costuma ser anúncio ou lista, não pedido


# ---------------------------------------------------------------- configuração


def configuracao(db: Session) -> dict:
    conf = {campo: ler_estado(db, PREFIXO + campo) or padrao for campo, padrao in PADROES.items()}
    if conf["mensagem"] == MENSAGEM_ANTIGA:
        conf["mensagem"] = MENSAGEM_PADRAO
    return conf


def _numero(texto, padrao: float, minimo: float, maximo: float) -> float:
    try:
        valor = float(str(texto).replace(",", ".").strip())
    except ValueError:
        return padrao
    return min(max(valor, minimo), maximo)


def margem(conf: dict) -> float:
    return _numero(conf.get("margem"), 12, 0, 300)


def margens(conf: dict) -> dict[str, float]:
    """A margem própria de cada programa (o que não está aqui usa a padrão)."""
    try:
        lidas = json.loads(conf.get("margens") or "{}")
    except ValueError:
        return {}
    return {str(p): _numero(v, 12, 0, 300) for p, v in lidas.items()} if isinstance(lidas, dict) else {}


def maximos(conf: dict) -> dict[str, int]:
    """O máximo de milhas por pedido de cada programa (pedido maior que isso fica sem resposta)."""
    return quantidades(conf, "maximos")


def quantidades(conf: dict, chave: str = "quantidades") -> dict[str, int]:
    """As milhas à venda que alguém digitou para o robô (valem no lugar do estoque do sistema)."""
    try:
        lidas = json.loads(conf.get(chave) or "{}")
    except ValueError:
        return {}
    if not isinstance(lidas, dict):
        return {}
    return {str(p): int(v) for p, v in lidas.items() if isinstance(v, (int, float)) and v >= 0}


def precos_fixos(conf: dict) -> dict[str, float]:
    """O preço que alguém digitou para o programa (vale no lugar de custo + margem)."""
    try:
        lidos = json.loads(conf.get("precos_fixos") or "{}")
    except ValueError:
        return {}
    if not isinstance(lidos, dict):
        return {}
    return {str(p): round(_numero(v, 0, 0, 10_000), 2) for p, v in lidos.items() if _numero(v, 0, 0, 10_000) > 0}


def margem_de(conf: dict, programa: str) -> float:
    return margens(conf).get(programa, margem(conf))


def ligado(conf: dict) -> bool:
    return conf.get("ligado") == "1"


def nao_baixar_oferta(conf: dict) -> bool:
    return conf.get("nao_baixar_oferta", "1") != "0"


def programas_fora(conf: dict) -> set[str]:
    return {p for p in (conf.get("fora") or "").split("|") if p}


def salvar(db: Session, valores: dict) -> None:
    """Grava a configuração (só os campos conhecidos, já conferidos). Ligar o robô marca o começo do privado."""
    atual = configuracao(db)
    if "nao_baixar_oferta" in valores:
        valores["nao_baixar_oferta"] = "1" if valores["nao_baixar_oferta"] in ("1", True) else "0"
    if "ligado" in valores:
        valores["ligado"] = "1" if valores["ligado"] in ("1", True) else "0"
        if valores["ligado"] == "1" and not ligado(atual):
            gravar_estado(db, CHAVE_DESDE, datetime.now().isoformat(timespec="seconds"))
    if "margem" in valores:
        valores["margem"] = f"{_numero(valores['margem'], 12, 0, 300):g}"
    if isinstance(valores.get("margens"), dict):
        valores["margens"] = json.dumps({str(p)[:80]: round(_numero(v, 12, 0, 300), 2)
                                         for p, v in valores["margens"].items() if str(v).strip()}, ensure_ascii=False)
    for chave in ("quantidades", "maximos"):
        if isinstance(valores.get(chave), dict):
            lidas = {str(p)[:80]: ler_mil(v) for p, v in valores[chave].items()}
            valores[chave] = json.dumps({p: min(v, 100_000_000) for p, v in lidas.items() if v is not None},
                                        ensure_ascii=False)
    if isinstance(valores.get("precos_fixos"), dict):
        valores["precos_fixos"] = json.dumps({str(p)[:80]: round(_numero(v, 0, 0, 10_000), 2)
                                              for p, v in valores["precos_fixos"].items()
                                              if _numero(v, 0, 0, 10_000) > 0}, ensure_ascii=False)
    if "mensagem" in valores:
        texto = (valores["mensagem"] or "").replace("\r\n", "\n").strip()[:300]
        valores["mensagem"] = texto if "{preco}" in texto else MENSAGEM_PADRAO
    if "dias" in valores:
        escolhidos = {d for d in re.split(r"[,\s]+", str(valores["dias"])) if d.isdigit() and int(d) < 7}
        valores["dias"] = ",".join(sorted(escolhidos)) or PADROES["dias"]
    for campo in ("hora_inicio", "hora_fim"):
        if campo in valores:
            lidas = _horarios(str(valores[campo]))
            valores[campo] = lidas[0] if lidas else PADROES[campo]
    if "horarios_tabela" in valores:
        valores["horarios_tabela"] = ", ".join(_horarios(str(valores["horarios_tabela"]))[:12])
    if isinstance(valores.get("horarios_semana"), dict):  # {dia: (início, fim)}; dia sem horário fica de fora
        semana = {}
        for dia, (inicio, fim) in valores["horarios_semana"].items():
            if str(dia).isdigit() and int(dia) < 7:
                inicio, fim = (_horarios(str(inicio)) or ["00:00"])[0], (_horarios(str(fim)) or ["23:59"])[0]
                semana[str(int(dia))] = [inicio, fim]
        valores["horarios_semana"] = json.dumps(dict(sorted(semana.items()))) if semana else ""
        if semana:
            valores["dias"] = ",".join(semana)
    for campo, (padrao, minimo, maximo) in {"minutos_grupo": (0, 0, 1440), "respostas_hora": (60, 1, 200)}.items():
        if campo in valores:
            valores[campo] = f"{int(_numero(valores[campo], padrao, minimo, maximo))}"
    for campo, valor in valores.items():
        if campo in PADROES:
            gravar_estado(db, PREFIXO + campo, str(valor))


def _horarios(texto: str) -> list[str]:
    """"9h, 13:30 e 19" → ["09:00", "13:30", "19:00"]."""
    from ..instagram.conf import horarios

    return horarios(texto)


DIAS_NOME = ["segunda", "terça", "quarta", "quinta", "sexta", "sábado", "domingo"]


def janelas(conf: dict) -> dict[int, tuple[str, str]]:
    """O horário do robô em cada dia ligado: {0: ("09:00", "18:00"), 5: ("08:00", "12:00")}. Sem o horário por dia
    (configuração de antes), os dias escolhidos com o mesmo horário."""
    try:
        semana = json.loads(conf.get("horarios_semana") or "{}")
    except ValueError:
        semana = {}
    if isinstance(semana, dict) and semana:
        saida = {}
        for dia, par in semana.items():
            if str(dia).isdigit() and int(dia) < 7 and isinstance(par, list) and len(par) == 2:
                saida[int(dia)] = (str(par[0]), str(par[1]))
        if saida:
            return dict(sorted(saida.items()))
    escolhidos = [int(d) for d in (conf.get("dias") or "").split(",") if d.isdigit() and int(d) < 7]
    inicio, fim = conf.get("hora_inicio") or "00:00", conf.get("hora_fim") or "23:59"
    return {d: (inicio, fim) for d in sorted(set(escolhidos)) or range(7)}


def dias(conf: dict) -> list[int]:
    return list(janelas(conf))


def _minutos(hhmm: str) -> int:
    hora, minuto = hhmm.split(":")
    return int(hora) * 60 + int(minuto)


def no_horario(conf: dict, agora: datetime | None = None) -> bool:
    """O robô responde pedidos agora? (dentro do horário do dia; com o fim antes do início, a janela passa da
    meia-noite e vale o dia em que ela começou: sexta das 22:00 às 02:00 vale até sábado 02:00)."""
    agora = agora or datetime.now()
    semana, minuto = janelas(conf), agora.hour * 60 + agora.minute
    hoje = semana.get(agora.weekday())
    if hoje:
        inicio, fim = _minutos(hoje[0]), _minutos(hoje[1])
        if (inicio <= fim and inicio <= minuto <= fim) or (inicio > fim and minuto >= inicio):
            return True
    ontem = semana.get((agora.weekday() - 1) % 7)
    if ontem:
        inicio, fim = _minutos(ontem[0]), _minutos(ontem[1])
        if inicio > fim and minuto <= fim:
            return True
    return False


def _lista_de_dias(numeros: list[int]) -> str:
    """[0..4] → "segunda a sexta"; [5] → "sábado"; [0, 2] → "segunda e quarta"; os 7 → "todos os dias"."""
    if len(numeros) == 7:
        return "todos os dias"
    partes, i = [], 0
    while i < len(numeros):  # dias seguidos (3 ou mais) viram "de ... a ..."
        j = i
        while j + 1 < len(numeros) and numeros[j + 1] == numeros[j] + 1:
            j += 1
        if j - i >= 2:
            partes.append(f"{DIAS_NOME[numeros[i]]} a {DIAS_NOME[numeros[j]]}")
        else:
            partes += [DIAS_NOME[d] for d in numeros[i:j + 1]]
        i = j + 1
    return partes[0] if len(partes) == 1 else ", ".join(partes[:-1]) + " e " + partes[-1]


def descrever_horario(conf: dict) -> str:
    """"segunda a sexta, das 09:00 às 18:00 · sábado, das 08:00 às 12:00" (para a tela e para o motivo de não ter
    respondido). Dias com o mesmo horário ficam juntos."""
    por_horario: dict[tuple[str, str], list[int]] = {}
    for dia, par in janelas(conf).items():
        por_horario.setdefault(par, []).append(dia)
    partes = []
    for (inicio, fim), dias_ in sorted(por_horario.items(), key=lambda item: item[1][0]):
        horario = "o dia todo" if (inicio, fim) == ("00:00", "23:59") else f"das {inicio} às {fim}"
        partes.append(f"{_lista_de_dias(dias_)}, {horario}")
    return " · ".join(partes)


def _chave_tabela(conta: int) -> str:
    return CHAVE_TABELA if conta == 1 else f"{CHAVE_TABELA}:conta{conta}"


def tabela_na_hora(db: Session, conf: dict, agora: datetime | None = None, conta: int = 1) -> datetime | None:
    """O horário da tabela de preços que está na hora de postar (None: nenhum). Só nos dias escolhidos, uma vez por
    horário (em cada conta), e até 30 minutos depois dele."""
    agora = agora or datetime.now()
    horarios_tabela = _horarios(conf.get("horarios_tabela") or "")
    if not horarios_tabela or agora.weekday() not in dias(conf):
        return None
    ultima = ler_estado(db, _chave_tabela(conta)) or ""
    devidos = []
    for hhmm in horarios_tabela:
        hora = agora.replace(hour=int(hhmm[:2]), minute=int(hhmm[3:]), second=0, microsecond=0)
        if hora <= agora and agora - hora <= ATRASO_MAXIMO_TABELA and hora.strftime("%Y-%m-%d %H:%M") > ultima:
            devidos.append(hora)
    return max(devidos) if devidos else None


def marcar_tabela(db: Session, hora: datetime, conta: int = 1) -> None:
    gravar_estado(db, _chave_tabela(conta), hora.strftime("%Y-%m-%d %H:%M"))


def pronto_para_rodar(db: Session) -> bool:
    """Ligado e com algum grupo de compradores ativo (senão a rodada nem conecta no Telegram)."""
    if not ligado(configuracao(db)):
        return False
    return bool(db.scalar(select(func.count(GrupoCompradores.id)).where(GrupoCompradores.ativo.is_(True))))


# ---------------------------------------------------------------- preço de venda por programa


@dataclass
class Preco:
    programa: str
    pontos: int = 0  # em estoque nas contas, com custo
    custo: float = 0.0
    pontos_a_receber: int = 0  # compras de fornecedor ainda não recebidas
    valor_a_receber: float = 0.0
    pontos_sem_custo: int = 0  # saldo sem custo lançado: fica fora da média
    pontos_livres: int = 0  # o disponível das contas (saldo menos o que o colaborador reservou), com ou sem custo
    custo_medio: float | None = None  # R$ por milheiro
    margem: float = 12.0  # % deste programa
    margem_propria: bool = False  # False: usa a margem padrão
    preco: float | None = None  # custo médio + margem, ou o preço digitado
    preco_fixo: bool = False  # True: alguém digitou o preço (a margem mostrada é a que esse preço dá)
    vender: bool = True

    @property
    def total(self) -> int:
        return self.pontos + self.pontos_a_receber

    quantidade_fixa: int | None = None  # milhas à venda digitadas para o robô (no lugar do estoque do sistema)
    maximo_pedido: int | None = None  # o máximo de milhas por pedido (pedido maior fica sem resposta)

    @property
    def estoque_sistema(self) -> int:
        """As milhas que o sistema mostra: o disponível das contas (como na Disponibilidade, sem o que o colaborador
        reservou) e as compras a receber."""
        return self.pontos_livres + self.pontos_a_receber

    @property
    def estoque(self) -> int:
        """As milhas que o robô pode vender: as digitadas na tabela ou, sem elas, as do sistema."""
        return self.quantidade_fixa if self.quantidade_fixa is not None else self.estoque_sistema


def tabela_precos(db: Session, conf: dict | None = None) -> list[Preco]:
    """O preço de venda de cada programa: (custo do estoque + valor das compras a receber) ÷ (milhas do estoque +
    milhas a receber) × 1.000, mais a margem do programa. Contas de uso pessoal, inativas ou de colaborador inativo
    ficam de fora, como na Disponibilidade."""
    conf = conf or configuracao(db)
    precos: dict[str, Preco] = {}
    contas = db.scalars(
        select(ContaPrograma).join(Colaborador)
        .where(ContaPrograma.ativa.is_(True), Colaborador.ativo.is_(True), ContaPrograma.uso_pessoal.is_(False),
               ContaPrograma.saldo > 0)
    ).all()
    for conta in contas:
        p = precos.setdefault(conta.programa, Preco(conta.programa))
        p.pontos_livres += conta.disponivel
        if (conta.custo_total or 0) > 0:
            p.pontos += conta.saldo
            p.custo += conta.custo_total
        else:
            p.pontos_sem_custo += conta.saldo
    compras = db.scalars(select(CompraExterna).where(CompraExterna.status.in_(STATUS_A_RECEBER),
                                                     CompraExterna.pontos > 0, CompraExterna.valor > 0)).all()
    for compra in compras:
        nome = (compra.programa or "").strip()
        if nome:
            p = precos.setdefault(nome, Preco(nome))
            p.pontos_a_receber += compra.pontos
            p.valor_a_receber += compra.valor
    proprias, fora, fixos, digitadas = margens(conf), programas_fora(conf), precos_fixos(conf), quantidades(conf)
    limites = maximos(conf)
    for p in precos.values():
        p.quantidade_fixa, p.maximo_pedido = digitadas.get(p.programa), limites.get(p.programa)
        p.margem_propria = p.programa in proprias
        p.margem = proprias.get(p.programa, margem(conf))
        if p.total > 0 and p.custo + p.valor_a_receber > 0:
            p.custo_medio = round((p.custo + p.valor_a_receber) / p.total * 1000, 2)
            p.preco = round(p.custo_medio * (1 + p.margem / 100), 2)
        if p.programa in fixos:  # preço digitado: vale ele, e a margem é a que ele dá sobre o custo
            p.preco, p.preco_fixo = fixos[p.programa], True
            if p.custo_medio:
                p.margem = round((p.preco / p.custo_medio - 1) * 100, 1)
        p.vender = p.programa not in fora
    return sorted(precos.values(), key=lambda p: (p.preco is None, -p.total, p.programa))


def dinheiro(valor: float) -> str:
    return f"{valor:,.2f}".replace(",", "x").replace(".", ",").replace("x", ".")


def milheiros(pontos: int) -> str:
    """258000 → '258K', 1500 → '1,5K', 1500000 → '1,5 mi' (como os compradores escrevem)."""
    if pontos >= 1_000_000:
        mi = pontos / 1_000_000
        return (f"{mi:.1f}" if mi % 1 else f"{mi:.0f}").replace(".", ",") + " mi"
    k = pontos / 1000
    texto = f"{k:,.1f}" if k % 1 else f"{k:,.0f}"
    return texto.replace(",", "x").replace(".", ",").replace("x", ".") + "K"


ARREDONDAR = {"cima": "para cima", "baixo": "para baixo", "proximo": "para o mais próximo"}


def preco_no_grupo(valor: float, grupo: GrupoCompradores | None) -> float:
    """O preço com a precificação do grupo: soma o ajuste e arredonda para o múltiplo aceito (ex.: de R$ 0,25 em
    R$ 0,25, 12,20 vira 12,25 para cima, 12,00 para baixo)."""
    if grupo is None:
        return valor
    valor = valor + (grupo.ajuste_preco or 0)
    passo = grupo.passo_preco or 0
    if passo > 0:
        vezes = valor / passo
        if (grupo.arredondar or "cima") == "baixo":
            vezes = math.floor(vezes + 1e-9)
        elif grupo.arredondar == "proximo":
            vezes = math.floor(vezes + 0.5)
        else:
            vezes = math.ceil(vezes - 1e-9)
        valor = vezes * passo
    return round(max(valor, 0), 2)


# o valor que o comprador oferece, grupo a grupo (GrupoCompradores.oferta_minima)
OFERTA_NO_GRUPO = {
    "geral": "Igual à opção geral da tabela",
    "sempre": "Nunca responder abaixo do valor do comprador (regra do grupo)",
    "livre": "Pode responder abaixo do valor do comprador",
}


def modo_oferta(grupo: GrupoCompradores | None) -> str:
    modo = getattr(grupo, "oferta_minima", None) or "geral"
    return modo if modo in OFERTA_NO_GRUPO else "geral"


def respeita_oferta(conf: dict, grupo: GrupoCompradores | None = None) -> bool:
    """Responde no mínimo com o valor que o comprador oferece? O grupo pode exigir ("sempre", a regra dele) ou
    liberar ("livre"); sem escolha no grupo, vale a opção geral."""
    modo = modo_oferta(grupo)
    if modo == "geral":
        return nao_baixar_oferta(conf)
    return modo == "sempre"


def descrever_precificacao(grupo: GrupoCompradores) -> str:
    """'de R$ 0,25 em R$ 0,25, para cima · + R$ 0,50 · nunca abaixo do valor do comprador' (vazio: o preço da
    tabela, sem mudança)."""
    partes = []
    if grupo.passo_preco:
        partes.append(f"de R$ {dinheiro(grupo.passo_preco)} em R$ {dinheiro(grupo.passo_preco)}, "
                      f"{ARREDONDAR.get(grupo.arredondar or 'cima', 'para cima')}")
    if grupo.ajuste_preco:
        sinal = "+" if grupo.ajuste_preco > 0 else "−"
        partes.append(f"{sinal} R$ {dinheiro(abs(grupo.ajuste_preco))}")
    if modo_oferta(grupo) == "sempre":
        partes.append("nunca abaixo do valor do comprador")
    elif modo_oferta(grupo) == "livre":
        partes.append("pode ficar abaixo do valor do comprador")
    return " · ".join(partes)


OFERTA_MAXIMA = 1.5  # oferta acima de 1,5× o nosso preço costuma ser leitura errada (o valor total, uma data)


def valor_da_resposta(p: Preco, conf: dict, grupo: GrupoCompradores | None = None,
                      oferta: float | None = None) -> tuple[float, str | None]:
    """O valor do milheiro que vai na resposta e, quando o valor do comprador entrou na conta, uma nota para
    "Pedidos que o robô viu". O nosso preço segue a precificação do grupo. Com "Nunca responder abaixo do valor do
    comprador" ligado (na opção geral ou como regra do grupo, respeita_oferta): o comprador disse quanto paga (ex.: R$ 28) e é mais que o nosso preço (R$ 26,50)? Responde com
    o valor dele, exatamente como ele escreveu. Oferta acima de 1,5× o nosso preço não vale (costuma ser leitura
    errada): responde com o nosso e anota."""
    nosso = preco_no_grupo(p.preco, grupo)
    if not oferta or not respeita_oferta(conf, grupo) or oferta <= nosso:
        return nosso, None
    if oferta > nosso * OFERTA_MAXIMA:
        return nosso, (f"{p.programa}: o comprador escreveu R$ {dinheiro(oferta)}, muito acima do nosso preço "
                       f"(R$ {dinheiro(nosso)}): pode ser leitura errada, respondeu com o nosso")
    return round(oferta, 2), f"{p.programa}: pelo valor do comprador (o nosso era R$ {dinheiro(nosso)})"


def motivo_da_oferta(precos: list[Preco], conf: dict, grupo: GrupoCompradores | None = None,
                     oferta: float | None = None) -> str | None:
    """No grupo cuja regra proíbe responder abaixo do valor do comprador: se ele escreveu um valor muito acima do
    nosso (mais de 1,5×, costuma ser leitura errada), o robô não responde, porque responder com o nosso preço
    quebraria a regra e responder com o valor dele pode ser um erro. Fica em "Pedidos que o robô viu"."""
    if not oferta or modo_oferta(grupo) != "sempre":
        return None
    for p in precos:
        nosso = preco_no_grupo(p.preco, grupo) if p.preco else 0
        if nosso and oferta > nosso * OFERTA_MAXIMA:
            return (f"o comprador escreveu R$ {dinheiro(oferta)} ({p.programa}), muito acima do nosso preço "
                    f"(R$ {dinheiro(nosso)}): pode ser leitura errada, e o grupo não deixa responder abaixo do "
                    f"valor dele")[:200]
    return None


def notas_da_resposta(precos: list[Preco], conf: dict, grupo: GrupoCompradores | None = None,
                      oferta: float | None = None) -> str | None:
    """As notas de valor_da_resposta dos programas respondidos, juntas (None: respondeu com o nosso preço)."""
    notas = [nota for p in precos if p.preco for _, nota in [valor_da_resposta(p, conf, grupo, oferta)] if nota]
    return "; ".join(notas)[:200] or None


def montar_resposta(precos: list[Preco], conf: dict, grupo: GrupoCompradores | None = None,
                    oferta: float | None = None) -> str:
    """Uma linha por programa, no modelo de Venda de milhas ({programa} e {preco}). Com mais de um programa (a tabela,
    "compro milhas") e um modelo sem {programa}, cada linha começa pelo nome: "Smiles: 19,04". Com o grupo, o preço
    segue a precificação dele (ajuste e múltiplo aceito); com a oferta do comprador, nunca fica abaixo dela
    (valor_da_resposta)."""
    modelo = conf.get("mensagem") or MENSAGEM_PADRAO
    com_preco = [p for p in precos if p.preco]
    linhas = []
    for p in com_preco:
        valor, _ = valor_da_resposta(p, conf, grupo, oferta)
        linha = modelo.replace("{programa}", p.programa).replace("{preco}", dinheiro(valor))
        if len(com_preco) > 1 and "{programa}" not in modelo:
            linha = f"{p.programa}: {linha}"
        linhas.append(linha)
    return "\n".join(linhas)


# ---------------------------------------------------------------- pedidos de compra nos grupos

# como os compradores escrevem cada programa (além dos nomes de programas.py)
APELIDOS = {
    "Smiles": ("smiles", "gol"),
    "LATAM Pass": ("latam", "latampass", "multiplus"),
    "Azul Fidelidade": ("azul", "tudoazul", "tudo azul", "azul fidelidade"),
    "TAP Miles&Go": ("tap",),
    "AAdvantage": ("aadvantage", "american", "aa"),
    "Iberia Plus": ("iberia", "avios"),
    "Livelo": ("livelo",),
    "Esfera": ("esfera",),
}
TODOS_OS_PROGRAMAS = list(dict.fromkeys([*PROGRAMAS_PADRAO, *APELIDOS]))
COMPRA = re.compile(r"\b(compro|comprando|compra-se|procuro|procurando|preciso de|precisando de|quero comprar|"
                    r"busco|buscando|alguem (?:vende|vendendo|tem|com)|quem (?:vende|tem|esta vendendo)|"
                    r"tem alguem vendendo|interessad[oa] em comprar)\b")
VENDA = re.compile(r"\b(vendo|vende-se|vendendo|vende|a venda|para venda|pra venda|tenho .{0,40}(?:para|pra) vender)\b")
MILHAS = re.compile(r"\b(milhas?|pontos|milheiros?|\d+\s*(?:k|mil)\b)")
PALAVRA_MILHAS = re.compile(r"\b(milhas?|pontos|milheiros?)\b")  # "compro milhas": sem programa, oferece todos
# quem oferece (no formato sem "vendo"): "Smiles 258K disponíveis", "tenho 300k"
TENHO = re.compile(r"\b(tenho|temos|disponive(?:l|is)|estoque|pronta entrega)\b")
QUANTIDADE = re.compile(r"(?<![\d.,$])(\d+(?:[.,]\d+)?)\s*(milhoes|milhao|kk|k|mil|mi|m)(?![a-z])")
QUANTIDADE_INTEIRA = re.compile(r"(?<![\d.,$])(\d{1,3}(?:\.\d{3})+|\d{4,})(?![\d,])\s*(?:milhas|pontos)?")
CPFS = re.compile(r"(?<![\d.,])(\d{1,3})\s*cpfs?\b|\bcpfs?\s*:?\s*(\d{1,3})(?![\d.,])")
PASSAGEIROS = re.compile(r"(?<![\d.,])(\d{1,2})\s*(?:adultos?|adts?|criancas?|chds?|bebes?|infs?|pax|passageiros?|pessoas?)\b")
# o valor sozinho numa linha ("16", "16,5", "R$ 24,00") ou no fim da mensagem ("compro smiles 150k 2 cpf 16")
LINHA_VALOR = re.compile(r"^(?:r\$\s*)?(\d{1,3}(?:[.,]\d{1,2})?)\s*(?:reais)?$")
FIM_VALOR = re.compile(r"(?<![\d.,$])(\d{1,3}(?:[.,]\d{1,2})?)$")
OFERTA = re.compile(r"(?:r\$|\bvalor\b|\bpago\b|\bpagamos\b|\bpagando\b|\bpor\b)\s*:?\s*(\d{1,3}(?:[.,]\d{1,2})?)(?![\d.,])"
                    r"(?!\s*(?:k|kk|mil|mi|m|cpfs?)\b)")
# o valor com o que vem depois dizendo que é preço: "16 reais", "16$", "16/k", "16 o milheiro", "16 cada", "16 no pix"
OFERTA_DEPOIS = re.compile(r"(?<![\d.,$a-z])(\d{1,3}(?:[.,]\d{1,2})?)\s*(?:reais\b|real\b|r\$|\$|/\s*(?:k|mil|milheiro)\b|"
                           r"(?:o|por|ao|no|cada)\s+(?:k|mil|milheiro)\b|cada\b|(?:no\s+|via\s+)?pix\b|a\s+vista\b)")
# o que é número mas não é preço: quantidade, CPFs, passageiros, datas, horas, prazos, porcentagem, telefone
NAO_E_PRECO = re.compile(r"\b\d{1,2}/\d{1,2}(?:/\d{2,4})?\b|\b\d{1,2}\s*(?:h|hs|hrs?|horas?)\b(?:\s*\d{2})?|\b\d{1,2}:\d{2}\b|"
                         r"\bdias?\s+\d{1,2}\b|\b\d{1,2}\s+de\s+(?:jan|fev|mar|abr|mai|jun|jul|ago|set|out|nov|dez)[a-z]*\b|"
                         r"\b\d{1,3}\s*(?:dias?|horas?|min(?:utos)?|d|x|anos?|vezes)\b|\d{1,3}\s*%|"
                         r"\+?\d[\d\s().-]{8,}\d")
NUMERO_SOLTO = re.compile(r"(?<![\d.,$a-z/:@#-])(\d{1,3}(?:[.,]\d{1,2})?)(?![\d.,a-z%/:])")
MULTIPLICADOR = {"k": 1_000, "mil": 1_000, "kk": 1_000_000, "mi": 1_000_000, "m": 1_000_000, "milhao": 1_000_000,
                 "milhoes": 1_000_000}
LINHAS_DO_FORMATO = 8  # o pedido sem "compro" é curto: programa, quantidade, CPFs e valor


@dataclass
class Pedido:
    """Um pedido de compra lido num grupo."""
    programas: list[str]
    quantidade: int | None = None  # milhas
    cpfs: int | None = None
    oferta: float | None = None  # R$ por milheiro que o comprador disse que paga


def _decimal(texto: str) -> float:
    return float(texto.replace(",", "."))


def ler_quantidade(normal: str) -> int | None:
    """'258k' → 258.000; '1,5kk' → 1.500.000; '100 mil' → 100.000; '258.000' → 258.000."""
    achou = QUANTIDADE.search(normal)
    if achou:
        return int(round(_decimal(achou.group(1)) * MULTIPLICADOR[achou.group(2)]))
    achou = QUANTIDADE_INTEIRA.search(re.sub(r"r\$\s*[\d.,]+", " ", normal))
    if achou:
        valor = int(achou.group(1).replace(".", ""))
        return valor if valor >= 1000 else None
    return None


def ler_cpfs(normal: str) -> int | None:
    """'02 CPFs' → 2; sem CPF, soma os passageiros: '3 adultos e 1 bebê' → 4."""
    achou = CPFS.search(normal)
    if achou:
        return int(achou.group(1) or achou.group(2))
    passageiros = sum(int(n) for n in PASSAGEIROS.findall(normal))
    return passageiros or None


def ler_oferta(normal: str, linhas: list[str] | None = None) -> float | None:
    """Quanto o comprador paga o milheiro: 'R$ 15', 'valor 27', 'pago 16', ou o número sozinho numa linha ('16,5')
    ou no fim da mensagem; também "16 reais", "16/k", "16 no pix" e o número que sobra sozinho no meio do pedido
    ("100k 16 2cpf"). Abaixo do nosso preço só informa; acima, a resposta sai com o valor dele
    (valor_da_resposta)."""
    achou = OFERTA.search(normal)
    if not achou:
        achou = next((m for m in (LINHA_VALOR.match(linha) for linha in reversed(linhas or [])) if m), None)
    if not achou and len(linhas or [normal]) == 1:
        achou = FIM_VALOR.search(normal)
        if achou and any(m.start() <= achou.start(1) < m.end() for m in NAO_E_PRECO.finditer(normal)):
            achou = None  # "para dia 20", "voo 15/02": o número do fim é data, não preço
    if not achou:
        achou = OFERTA_DEPOIS.search(normal)
    if achou:
        valor = _decimal(achou.group(1))
        return valor if 5 <= valor < 1000 else None  # "2" sozinho é CPF ou passageiro, não preço
    return _unico_valor_solto(normal)


def _unico_valor_solto(normal: str) -> float | None:
    """O valor no meio da mensagem, sem nada dizendo que é preço ("compro smiles 100k 16 2cpf", "16,00 pagamento na
    hora"): tirando quantidade, CPFs, passageiros, datas, horas e prazos, sobrou um número só com cara de preço do
    milheiro (de 5 a 99,99)? É a oferta. Com dois ou mais não dá para saber: fica sem oferta."""
    resto = normal
    for padrao in (NAO_E_PRECO, QUANTIDADE, QUANTIDADE_INTEIRA, CPFS, PASSAGEIROS):
        resto = padrao.sub(" | ", resto)
    valores = {_decimal(m.group(1)) for m in NUMERO_SOLTO.finditer(resto)}
    valores = {v for v in valores if 5 <= v < 100}
    return valores.pop() if len(valores) == 1 else None


def _normal(texto: str) -> str:
    return re.sub(r"\s+", " ", sem_acento(texto or "").lower()).strip()


def _apelidos(programa: str) -> tuple[str, ...]:
    return (_normal(programa),) + PROGRAMAS_PADRAO.get(programa, ()) + APELIDOS.get(programa, ())


def programas_citados(texto: str, programas: list[str]) -> list[str]:
    """Os programas (dos que o robô vende) que aparecem no texto, na ordem da lista."""
    normal = _normal(texto)
    return [p for p in programas
            if any(re.search(rf"(?<![a-z0-9]){re.escape(a)}(?![a-z0-9])", normal) for a in _apelidos(p))]


def ler_pedido_completo(texto: str, programas: list[str]) -> Pedido | None:
    """Um pedido de compra (programas, quantidade, CPFs e quanto paga); None se a mensagem não é pedido.

    Dois jeitos de pedir:
    - com uma palavra de compra (compro, procuro, alguém vendendo...) e um programa ou "milhas/pontos". Quem também
      vende ("compro e vendo") é anúncio: fica de fora. "Compro milhas", sem programa, leva todos;
    - no formato dos grupos de compradores, sem "compro": o programa, a quantidade e os CPFs ou o valor, numa
      mensagem curta ("Smiles / 258K / 02 CPFs / R$ 15"). Se a mensagem fala em vender ou ter milhas, é oferta."""
    normal = _normal(texto)
    if not normal or len(normal) > TAMANHO_MAXIMO or not programas:
        return None
    linhas = [_normal(linha) for linha in (texto or "").splitlines() if linha.strip()]
    quantidade, cpfs, oferta = ler_quantidade(normal), ler_cpfs(normal), ler_oferta(normal, linhas)
    if COMPRA.search(normal):
        if VENDA.search(COMPRA.sub(" ", normal)):  # "alguém vendendo" é compra; "compro e vendo" é anúncio
            return None
        generico = True
    else:
        curto = len(linhas) <= LINHAS_DO_FORMATO
        if not (curto and quantidade and (cpfs or oferta)) or VENDA.search(normal) or TENHO.search(normal):
            return None
        generico = False  # sem "compro", só vale com o programa escrito
    citados = programas_citados(normal, programas)
    if not citados:
        if not generico or programas_citados(normal, [p for p in TODOS_OS_PROGRAMAS if p not in programas]):
            return None  # pediu um programa que o robô não vende (ex.: "compro AA"): não oferece os outros
        if not PALAVRA_MILHAS.search(normal):  # "compro interline 244k": produto que o robô não conhece
            return None
        citados = list(programas)
    return Pedido(citados, quantidade, cpfs, oferta)


def ler_pedido(texto: str, programas: list[str]) -> list[str] | None:
    """Só os programas do pedido ("compro Smiles 100k" → ["Smiles"]); None se não é pedido."""
    pedido = ler_pedido_completo(texto, programas)
    return pedido.programas if pedido else None


# ---------------------------------------------------------------- personalizações: quando o robô responde

ACOES_REGRA = {"responde": "Responde", "nao_responde": "Não responde", "preco": "Muda o preço"}


def _palavras(texto: str | None) -> list[str]:
    return [p.strip() for p in (texto or "").split(",") if p.strip()]


def _tem_palavra(normal: str, palavra: str) -> bool:
    alvo = _normal(palavra)
    return bool(alvo) and bool(re.search(rf"(?<![a-z0-9]){re.escape(alvo)}(?![a-z0-9])", normal))


def _faixa(valor: int | None, minimo: int | None, maximo: int | None) -> bool:
    """Sem faixa: vale. Com faixa e sem o número no pedido (não disse os CPFs): não bate."""
    if minimo is None and maximo is None:
        return True
    if valor is None:
        return False
    return (minimo is None or valor >= minimo) and (maximo is None or valor <= maximo)


def regra_bate(regra: RegraVendaMilhas, normal: str, pedido: Pedido) -> bool:
    """O pedido tem o que a regra pede: alguma das palavras de "tem", nenhuma de "não tem", os CPFs e as milhas
    dentro da faixa."""
    if regra.tem and not any(_tem_palavra(normal, p) for p in _palavras(regra.tem)):
        return False
    if regra.nao_tem and any(_tem_palavra(normal, p) for p in _palavras(regra.nao_tem)):
        return False
    return (_faixa(pedido.cpfs, regra.cpfs_min, regra.cpfs_max)
            and _faixa(pedido.quantidade, regra.milhas_min, regra.milhas_max))


def _faixa_texto(minimo: int | None, maximo: int | None, nome: str, formato=str) -> str | None:
    if minimo is not None and maximo is not None:
        return f"{formato(minimo)} {nome}" if minimo == maximo else f"de {formato(minimo)} a {formato(maximo)} {nome}"
    if maximo is not None:
        return f"até {formato(maximo)} {nome}"
    if minimo is not None:
        return f"a partir de {formato(minimo)} {nome}"
    return None


def descrever_regra(regra: RegraVendaMilhas) -> str:
    """'com "azul viagens" · até 2 CPFs' (vazio: qualquer pedido)."""
    partes = []
    if regra.tem:
        partes.append("com " + " ou ".join(f"“{p}”" for p in _palavras(regra.tem)))
    if regra.nao_tem:
        partes.append("sem " + " nem ".join(f"“{p}”" for p in _palavras(regra.nao_tem)))
    partes += [t for t in (_faixa_texto(regra.cpfs_min, regra.cpfs_max, "CPFs"),
                           _faixa_texto(regra.milhas_min, regra.milhas_max, "milhas", milheiros)) if t]
    return " · ".join(partes) or "qualquer pedido"


def eh_faixa(regra: RegraVendaMilhas) -> bool:
    """Faixa de preço por quantidade: "de X até Y milhas, R$ Z", sem outra condição (editada na tabela de faixas)."""
    return (regra.acao == "preco" and (regra.milhas_min is not None or regra.milhas_max is not None)
            and not regra.tem and not regra.nao_tem and regra.cpfs_min is None and regra.cpfs_max is None)


def faixas(db: Session) -> dict[str, list[list]]:
    """As faixas de cada programa (e grupo), em ordem: {"Smiles|": [[10000, 20000, 27.0], [100000, None, 24.5]]}."""
    saida: dict[str, list[list]] = {}
    for regra in db.scalars(select(RegraVendaMilhas).where(RegraVendaMilhas.acao == "preco")):
        if eh_faixa(regra):
            saida.setdefault(f"{regra.programa}|{regra.grupo_id or ''}", []).append(
                [regra.milhas_min, regra.milhas_max, regra.preco])
    return {chave: sorted(lista, key=lambda f: (f[0] or 0, f[1] or 0)) for chave, lista in saida.items()}


def milhas_por_cpf(pedido: Pedido) -> int | None:
    """A quantidade que decide a faixa de preço: as milhas divididas pelos CPFs (120K para 5 CPFs = 24K, faixa de
    21 a 29 mil). Sem CPFs no pedido, ou 1 CPF, a quantidade toda. O estoque e o máximo por pedido usam o total."""
    if not pedido.quantidade or not pedido.cpfs or pedido.cpfs <= 1:
        return pedido.quantidade
    return round(pedido.quantidade / pedido.cpfs)


def faixa_do_pedido(faixas_programa: list[RegraVendaMilhas], quantidade: int | None) -> RegraVendaMilhas | None:
    """A faixa do pedido: a que contém a quantidade. No vão de até mil milhas entre uma faixa e a próxima (20,5K
    entre 10–20K e 21–29K, como na planilha), vale a de baixo. Fora disso, ou sem quantidade: nenhuma (preço da
    tabela)."""
    if quantidade is None or not faixas_programa:
        return None
    dentro = [r for r in faixas_programa
              if (r.milhas_min or 0) <= quantidade and (r.milhas_max is None or quantidade <= r.milhas_max)]
    if dentro:
        return max(dentro, key=lambda r: (r.milhas_min or 0, r.id))
    abaixo = [r for r in faixas_programa if r.milhas_max is not None and r.milhas_max < quantidade]
    acima = [r for r in faixas_programa if (r.milhas_min or 0) > quantidade]
    if not abaixo or not acima:
        return None
    de_baixo, de_cima = max(abaixo, key=lambda r: r.milhas_max), min(acima, key=lambda r: r.milhas_min or 0)
    return de_baixo if (de_cima.milhas_min or 0) - de_baixo.milhas_max <= 1000 else None


def salvar_faixas(db: Session, programa: str, grupo_id: int | None,
                  linhas: list[tuple[int | None, int | None, float]]) -> list:
    """Troca as faixas do programa (no grupo, ou em todos) pelas novas. Linha: (de, até, R$) em milhas; até vazio =
    ou mais."""
    for regra in db.scalars(select(RegraVendaMilhas).where(RegraVendaMilhas.programa == programa,
                                                            RegraVendaMilhas.grupo_id.is_(grupo_id)
                                                            if grupo_id is None else
                                                            RegraVendaMilhas.grupo_id == grupo_id)):
        if eh_faixa(regra):
            db.delete(regra)
    novas = sorted({(minimo, maximo): preco for minimo, maximo, preco in linhas}.items(),
                   key=lambda item: (item[0][0] or 0, item[0][1] or 0))
    for (minimo, maximo), preco in novas:
        db.add(RegraVendaMilhas(programa=programa, grupo_id=grupo_id, milhas_min=minimo, milhas_max=maximo,
                                acao="preco", preco=round(preco, 2)))
    db.flush()
    return [(minimo, maximo, preco) for (minimo, maximo), preco in novas]


def descrever_faixa(minimo: int | None, maximo: int | None) -> str:
    """'10–20K', '100K ou mais', 'até 20K'."""
    if minimo is not None and maximo is not None:
        return f"{em_mil(minimo)}–{milheiros(maximo)}" if minimo < 1_000_000 else f"{milheiros(minimo)}–{milheiros(maximo)}"
    if minimo is not None:
        return f"{milheiros(minimo)} ou mais"
    return f"até {milheiros(maximo)}"


def regras_ativas(db: Session) -> list[RegraVendaMilhas]:
    return list(db.scalars(select(RegraVendaMilhas).where(RegraVendaMilhas.ativa.is_(True))
                           .order_by(RegraVendaMilhas.id)))


def aplicar_regras(regras: list[RegraVendaMilhas], texto: str, pedido: Pedido, programas: list[str],
                   grupo: GrupoCompradores | None = None) -> tuple[list[str], dict[str, float], str | None]:
    """Os programas que o robô responde depois das personalizações, o preço próprio de cada um (quando a regra tem)
    e, se não sobrou nenhum, o motivo. Para cada programa: uma regra "não responde" que bate barra; se o programa tem
    regras "responde", o pedido precisa bater com alguma (a primeira que bate dá o preço). "Muda o preço" não barra
    nada: só troca o preço (ex.: a partir de 200K, R$ 17,50); se várias batem, vale a da faixa mais alta."""
    normal = _normal(texto)
    para_o_preco = replace(pedido, quantidade=milhas_por_cpf(pedido))  # o preço vai pela quantidade de cada CPF
    respondidos, especiais, motivos = [], {}, []
    for programa in programas:
        do_programa = [r for r in regras if r.programa == programa and r.ativa
                       and (r.grupo_id is None or (grupo is not None and r.grupo_id == grupo.id))]
        barra = next((r for r in do_programa if r.acao == "nao_responde" and regra_bate(r, normal, pedido)), None)
        if barra is not None:
            motivos.append(f"{programa} não responde {descrever_regra(barra)}")
            continue
        so_com = [r for r in do_programa if r.acao == "responde"]
        if so_com:
            certa = next((r for r in so_com if regra_bate(r, normal, pedido)), None)
            if certa is None:
                motivos.append(f"{programa} só responde " + " ou ".join(descrever_regra(r) for r in so_com))
                continue
            if certa.preco:
                especiais[programa] = certa.preco
        if programa not in especiais:  # "Muda o preço" por CPFs, palavras...: a mais específica que bate
            outras = [r for r in do_programa if r.acao == "preco" and r.preco and not eh_faixa(r)
                      and regra_bate(r, normal, para_o_preco)]
            if outras:
                especiais[programa] = max(outras, key=lambda r: (r.milhas_min or 0, r.cpfs_min or 0, r.id)).preco
        if programa not in especiais:  # senão, a faixa de preço por quantidade
            faixa = faixa_do_pedido([r for r in do_programa if eh_faixa(r) and r.preco], para_o_preco.quantidade)
            if faixa is not None:
                especiais[programa] = faixa.preco
        respondidos.append(programa)
    motivo = None if respondidos else ("personalização: " + "; ".join(motivos))[:200]
    return respondidos, especiais, motivo


def com_preco_da_regra(preco: Preco, especiais: dict[str, float]) -> Preco:
    """O preço do programa com o preço próprio da regra que bateu (quando tem)."""
    return replace(preco, preco=especiais[preco.programa]) if preco.programa in especiais else preco


def com_estoque(pedido: Pedido, precos: dict[str, Preco]) -> tuple[list[str], str | None]:
    """Os programas do pedido que têm as milhas pedidas (contas + a receber, ou o digitado) dentro do máximo por
    pedido e, se nenhum serve, o motivo. Pedido sem quantidade: todos servem."""
    if not pedido.quantidade:
        return pedido.programas, None
    servem, limite, falta = [], [], []
    for programa in pedido.programas:
        preco = precos[programa]
        if preco.maximo_pedido is not None and pedido.quantidade > preco.maximo_pedido:
            limite.append(f"{programa} até {milheiros(preco.maximo_pedido)} por pedido")
        elif preco.estoque < pedido.quantidade:
            falta.append(f"{programa} tem {milheiros(preco.estoque)}")
        else:
            servem.append(programa)
    if servem:
        return servem, None
    pediu = milheiros(pedido.quantidade)
    if limite:
        return [], f"acima do limite: pediu {pediu}, " + ", ".join(limite + falta)
    return [], f"sem milhas: pediu {pediu}, " + ", ".join(falta)


def fala_de_milhas(texto: str, programas: list[str]) -> bool:
    """Mensagem no privado que é sobre milhas (compra, programa, milhas/pontos): vira interessado."""
    normal = _normal(texto)
    return bool(COMPRA.search(normal) or MILHAS.search(normal) or programas_citados(normal, programas))


# ---------------------------------------------------------------- limites e registros


def motivo_para_pular(db: Session, grupo_id: int, conf: dict, agora: datetime | None = None) -> str | None:
    """Por que o robô não responde agora (None: pode responder). Os limites evitam que a conta da agência seja
    tratada como spam pelo Telegram. A mesma pessoa recebe resposta a cada pedido, quantas vezes pedir."""
    agora = agora or datetime.now()
    enviadas = select(func.count(RespostaVendaMilhas.id)).where(RespostaVendaMilhas.situacao == "enviada")
    maximo = int(_numero(conf.get("respostas_hora"), 60, 1, 200))
    if db.scalar(enviadas.where(RespostaVendaMilhas.criado_em >= agora - timedelta(hours=1))) >= maximo:
        return f"limite de {maximo} respostas por hora"
    minutos = int(_numero(conf.get("minutos_grupo"), 0, 0, 1440))
    if minutos and db.scalar(enviadas.where(RespostaVendaMilhas.grupo_id == grupo_id,
                                            RespostaVendaMilhas.criado_em >= agora - timedelta(minutes=minutos))):
        return f"respondeu neste grupo há menos de {minutos} min"
    return None


def ids_do_robo(db: Session, grupo_id: int, dias: int = 7) -> set[int]:
    """As mensagens da agência no grupo: do robô e as mandadas pelo MVO (quem responde a uma delas quer comprar)."""
    desde = datetime.now() - timedelta(days=dias)
    do_robo = set(db.scalars(select(RespostaVendaMilhas.resposta_id).where(
        RespostaVendaMilhas.grupo_id == grupo_id, RespostaVendaMilhas.resposta_id.is_not(None),
        RespostaVendaMilhas.criado_em >= desde)))
    do_mvo = set(db.scalars(select(MensagemCompradorMilhas.telegram_id).where(
        MensagemCompradorMilhas.grupo_id == grupo_id, MensagemCompradorMilhas.onde == "grupo",
        MensagemCompradorMilhas.de == "agencia", MensagemCompradorMilhas.telegram_id.is_not(None),
        MensagemCompradorMilhas.criado_em >= desde)))
    return do_robo | do_mvo


# ---------------------------------------------------------------- conversa com cada comprador (mini chat no MVO)


# ---------------------------------------------------------------- bloqueados (o robô ignora)

MOTIVO_BLOQUEADO = "pessoa bloqueada no robô"


def _usuario_limpo(usuario: str | None) -> str | None:
    u = (usuario or "").strip().lower().rstrip("/")
    u = u.rsplit("/", 1)[-1] if "t.me/" in u else u   # aceita o link t.me/fulano
    u = u.lstrip("@").split("?")[0].strip()
    return u[:80] or None


def bloqueados(db: Session) -> tuple[set[int], set[str]]:
    """Os ids e os @ de quem o robô ignora (lidos uma vez por rodada)."""
    linhas = db.execute(select(BloqueioVendaMilhas.autor_id, BloqueioVendaMilhas.usuario)).all()
    return {a for a, _ in linhas if a}, {u for _, u in linhas if u}


def esta_bloqueado(lista: tuple[set[int], set[str]], autor_id: int | None, usuario: str | None) -> bool:
    ids, usuarios = lista
    return bool((autor_id and autor_id in ids) or (_usuario_limpo(usuario) and _usuario_limpo(usuario) in usuarios))


def lista_de_bloqueados(db: Session) -> list[BloqueioVendaMilhas]:
    return db.scalars(select(BloqueioVendaMilhas).order_by(BloqueioVendaMilhas.criado_em.desc())).all()


def bloquear(db: Session, autor_id: int | None, usuario: str | None, nome: str | None, motivo: str | None,
             por: str | None) -> BloqueioVendaMilhas:
    """Põe a pessoa na lista do robô (pelo id do Telegram, pelo @ ou pelos dois). Os cartões "Querem comprar" dela
    que estão abertos saem da lista (descartados)."""
    usuario = _usuario_limpo(usuario)
    if not autor_id and not usuario:
        raise ValueError("Informe o @ da pessoa no Telegram.")
    condicoes = []
    if autor_id:
        condicoes.append(BloqueioVendaMilhas.autor_id == autor_id)
    if usuario:
        condicoes.append(func.lower(BloqueioVendaMilhas.usuario) == usuario)
    existente = db.scalar(select(BloqueioVendaMilhas).where(or_(*condicoes)).limit(1))
    if existente is None:
        existente = BloqueioVendaMilhas()
        db.add(existente)
    existente.autor_id = autor_id or existente.autor_id
    existente.usuario = usuario or existente.usuario
    existente.nome = (nome or existente.nome or "")[:160] or None
    existente.motivo = (motivo or existente.motivo or "")[:200] or None
    existente.por = (por or "")[:120] or None
    filtros = [InteressadoMilhas.situacao == "novo"]
    alvo = []
    if autor_id:
        alvo.append(InteressadoMilhas.autor_id == autor_id)
    if usuario:
        alvo.append(func.lower(InteressadoMilhas.autor_usuario) == usuario)
    for i in db.scalars(select(InteressadoMilhas).where(*filtros, or_(*alvo))).all():
        i.situacao, i.atendido_por = "descartado", "bloqueado no robô"
    db.flush()
    return existente


def desbloquear(db: Session, bloqueio_id: int) -> BloqueioVendaMilhas | None:
    item = db.get(BloqueioVendaMilhas, bloqueio_id)
    if item is not None:
        db.delete(item)
        db.flush()
    return item


def comprador_de(db: Session, autor_id: int, nome: str | None = None, usuario: str | None = None,
                 access_hash: int | None = None, grupo: GrupoCompradores | None = None,
                 conta: int | None = None) -> CompradorMilhas:
    """O comprador (cria na primeira vez) com o nome, o @ e o endereço do Telegram mais recentes. O endereço (hash)
    vale só para a conta que o viu: fica a conta com que ele falou por último (a do grupo ou a do privado)."""
    comprador = db.scalar(select(CompradorMilhas).where(CompradorMilhas.autor_id == autor_id))
    if comprador is None:
        comprador = CompradorMilhas(autor_id=autor_id, lido_ate=0)
        db.add(comprador)
    comprador.nome = (nome or "")[:160] or comprador.nome
    comprador.usuario = (usuario or "")[:80] or comprador.usuario
    conta = conta or (grupo.conta if grupo is not None else None) or 1
    if conta != (comprador.conta or 1):
        comprador.conta, comprador.access_hash = conta, access_hash  # o hash da outra conta não serve nesta
    else:
        comprador.access_hash = access_hash or comprador.access_hash
    if grupo is not None:
        comprador.grupo_id, comprador.grupo_nome = grupo.id, grupo.nome or grupo.identificador
    db.flush()
    return comprador


def anotar(db: Session, comprador: CompradorMilhas, de: str, texto: str, onde: str = "privado",
           telegram_id: int | None = None, grupo: GrupoCompradores | None = None, responde_a: int | None = None,
           situacao: str | None = None, enviado_por: str | None = None, quando: datetime | None = None,
           pedido: bool = False) -> MensagemCompradorMilhas | None:
    """Uma mensagem na conversa (a mesma mensagem do Telegram não entra duas vezes). pedido: o pedido de compra no
    grupo, que o robô respondeu; a conversa só abre quando a pessoa responde ou chama."""
    if telegram_id:  # no privado o id é da conversa com a pessoa; no grupo, do grupo
        mesma = select(MensagemCompradorMilhas.id).where(
            MensagemCompradorMilhas.comprador_id == comprador.id, MensagemCompradorMilhas.onde == onde,
            MensagemCompradorMilhas.telegram_id == telegram_id)
        if onde == "grupo" and grupo is not None:
            mesma = mesma.where(MensagemCompradorMilhas.grupo_id == grupo.id)
        if db.scalar(mesma):
            return None
    quando = quando or datetime.now()
    mensagem = MensagemCompradorMilhas(
        comprador=comprador, de=de, onde=onde, texto=(texto or "").strip()[:4000], telegram_id=telegram_id,
        grupo_id=grupo.id if grupo is not None and onde == "grupo" else None,
        grupo_nome=(grupo.nome or grupo.identificador) if grupo is not None and onde == "grupo" else None,
        responde_a=responde_a, situacao=situacao or ("recebida" if de == "comprador" else "enviada"),
        enviado_por=enviado_por, criado_em=quando)
    db.add(mensagem)
    if de == "comprador" and not pedido:
        comprador.conversa = True
    comprador.ultima_mensagem_em = max(comprador.ultima_mensagem_em or quando, quando)
    db.flush()
    if pedido:  # o robô já respondeu o pedido: não conta como mensagem nova
        comprador.lido_ate = max(comprador.lido_ate or 0, mensagem.id)
    return mensagem


def destino_no_grupo(db: Session, comprador: CompradorMilhas) -> tuple[GrupoCompradores, int | None]:
    """Onde responder a pessoa no grupo: em resposta à última mensagem dela lá."""
    ultima = db.scalar(select(MensagemCompradorMilhas).where(
        MensagemCompradorMilhas.comprador_id == comprador.id, MensagemCompradorMilhas.onde == "grupo",
        MensagemCompradorMilhas.de == "comprador", MensagemCompradorMilhas.grupo_id.is_not(None))
        .order_by(MensagemCompradorMilhas.id.desc()))
    grupo = db.get(GrupoCompradores, ultima.grupo_id) if ultima else None
    if grupo is None:
        raise ValueError("Esta pessoa ainda não escreveu em nenhum grupo: mande no privado.")
    return grupo, ultima.telegram_id


def reenviar(db: Session, mensagem: MensagemCompradorMilhas, onde: str | None = None) -> MensagemCompradorMilhas:
    """A mensagem que não saiu volta para a fila (no mesmo lugar, ou agora no grupo/no privado)."""
    if onde == "grupo" and mensagem.onde != "grupo":
        grupo, mensagem.responde_a = destino_no_grupo(db, mensagem.comprador)
        mensagem.onde, mensagem.grupo_id, mensagem.grupo_nome = "grupo", grupo.id, grupo.nome or grupo.identificador
    elif onde == "privado" and mensagem.onde != "privado":
        mensagem.onde, mensagem.grupo_id, mensagem.grupo_nome, mensagem.responde_a = "privado", None, None, None
    mensagem.situacao, mensagem.erro = "pendente", None
    db.commit()
    return mensagem


def enfileirar(db: Session, comprador: CompradorMilhas, texto: str, onde: str, por: str) -> MensagemCompradorMilhas:
    """Mensagem escrita no MVO: fica "enviando" até o robô mandar (em segundos). No grupo, vai em resposta à última
    mensagem do comprador lá. Responder já conta como atender: o cartão sai de "Querem comprar"."""
    grupo, responde_a = destino_no_grupo(db, comprador) if onde == "grupo" else (None, None)
    mensagem = anotar(db, comprador, "agencia", texto, onde=onde, grupo=grupo, responde_a=responde_a,
                      situacao="pendente", enviado_por=por)
    atender_quem_respondeu(db, comprador, f"{por} · respondeu pelo MVO" if por else "respondeu pelo MVO")
    db.commit()
    return mensagem


def atender_quem_respondeu(db: Session, comprador: CompradorMilhas, por: str) -> int:
    """A agência respondeu o comprador (pelo MVO ou pelo Telegram no celular): os cartões dele em "Querem comprar"
    passam a atendidos, com quem respondeu. Devolve quantos."""
    abertos = db.scalars(select(InteressadoMilhas).where(InteressadoMilhas.autor_id == comprador.autor_id,
                                                         InteressadoMilhas.situacao == "novo")).all()
    for interessado in abertos:
        interessado.situacao, interessado.atendido_por = "atendido", (por or "")[:120] or None
        interessado.atualizado_em = datetime.now()
    return len(abertos)


# ---------------------------------------------------------------- depois de emitir: "Emitido para @fulano" no grupo

MENSAGEM_EMISSAO_PADRAO = "Emitido para {comprador}"


def texto_emissao(grupo: GrupoCompradores | None, comprador: CompradorMilhas) -> str:
    """A resposta do grupo depois de emitir: o modelo do grupo com {comprador} = o @ da pessoa (sem @, o nome) e
    {nome} = o nome dela."""
    modelo = ((grupo.mensagem_emissao if grupo is not None else None) or MENSAGEM_EMISSAO_PADRAO).strip()
    nome = (comprador.nome or "").strip() or "comprador"
    quem = f"@{comprador.usuario}" if comprador.usuario else nome
    return modelo.replace("{comprador}", quem).replace("{nome}", nome)[:4000]


def pedido_no_grupo(db: Session, comprador: CompradorMilhas) -> tuple[GrupoCompradores, int] | None:
    """O último pedido de compra da pessoa num grupo (o que o robô viu, respondido ou não): é ele que recebe o
    "Emitido para @fulano". Sem pedido registrado, a última mensagem dela num grupo. None: ela nunca escreveu num
    grupo do robô."""
    visto = db.scalar(select(RespostaVendaMilhas).where(
        RespostaVendaMilhas.autor_id == comprador.autor_id, RespostaVendaMilhas.mensagem_id.is_not(None),
        RespostaVendaMilhas.grupo_id.is_not(None)).order_by(RespostaVendaMilhas.id.desc()))
    if visto is not None:
        grupo = db.get(GrupoCompradores, visto.grupo_id)
        if grupo is not None:
            return grupo, visto.mensagem_id
    try:
        grupo, mensagem_id = destino_no_grupo(db, comprador)
    except ValueError:
        return None
    return (grupo, mensagem_id) if mensagem_id else None


def grupo_que_pede_emitido(db: Session, comprador: CompradorMilhas | None) -> GrupoCompradores | None:
    """O grupo do último pedido da pessoa, se ele pede o "Emitido para @fulano" depois de emitir."""
    if comprador is None:
        return None
    achado = pedido_no_grupo(db, comprador)
    return achado[0] if achado and achado[0].avisar_emissao else None


def avisar_emissao(db: Session, comprador: CompradorMilhas, por: str) -> MensagemCompradorMilhas:
    """Emitiu para o comprador: o robô responde o pedido dele no grupo com a mensagem do grupo ("Emitido para
    @fulano"), em segundos, e o cartão dele em "Querem comprar" fica como emitido. Clicar duas vezes não manda
    duas vezes."""
    achado = pedido_no_grupo(db, comprador)
    if achado is None:
        raise ValueError("Esta pessoa não pediu em nenhum grupo do robô: não há pedido para responder.")
    grupo, pedido_id = achado
    if not grupo.avisar_emissao:
        raise ValueError(f"O grupo {grupo.nome or grupo.identificador} não está marcado para responder depois de "
                         "emitir (Grupos de compradores → Depois de emitir).")
    texto = texto_emissao(grupo, comprador)
    mesma = db.scalar(select(MensagemCompradorMilhas).where(
        MensagemCompradorMilhas.comprador_id == comprador.id, MensagemCompradorMilhas.de == "agencia",
        MensagemCompradorMilhas.onde == "grupo", MensagemCompradorMilhas.grupo_id == grupo.id,
        MensagemCompradorMilhas.responde_a == pedido_id, MensagemCompradorMilhas.texto == texto,
        MensagemCompradorMilhas.situacao.in_(["pendente", "enviada"])))
    if mesma is not None:
        return mesma
    mensagem = anotar(db, comprador, "agencia", texto, onde="grupo", grupo=grupo, responde_a=pedido_id,
                      situacao="pendente", enviado_por=por)
    marcar_emitido(db, comprador, f"{por} · emitido" if por else "emitido")
    db.commit()
    return mensagem


def estado_emissao(db: Session, comprador: CompradorMilhas | None) -> dict | None:
    """Para a conversa: o grupo que pede o "Emitido para @fulano", o texto que vai e, se já foi, a mensagem."""
    if comprador is None:
        return None
    achado = pedido_no_grupo(db, comprador)
    if achado is None or not achado[0].avisar_emissao:
        return None
    grupo, pedido_id = achado
    texto = texto_emissao(grupo, comprador)
    feita = db.scalar(select(MensagemCompradorMilhas).where(
        MensagemCompradorMilhas.comprador_id == comprador.id, MensagemCompradorMilhas.de == "agencia",
        MensagemCompradorMilhas.grupo_id == grupo.id, MensagemCompradorMilhas.responde_a == pedido_id,
        MensagemCompradorMilhas.texto == texto, MensagemCompradorMilhas.situacao.in_(["pendente", "enviada"])))
    return {"grupo": grupo.nome or grupo.identificador, "texto": texto, "mensagem": feita}


def grupos_que_pedem_emitido(db: Session, autor_ids) -> dict[int, str]:
    """Para os cartões de "Querem comprar": de cada pessoa, o grupo do último pedido dela quando ele pede o "Emitido
    para @fulano" (autor → nome do grupo). Sem grupo marcado, nem consulta os pedidos."""
    grupos = {g.id: g for g in db.scalars(select(GrupoCompradores).where(GrupoCompradores.avisar_emissao.is_(True)))}
    autor_ids = [a for a in set(autor_ids) if a]
    if not grupos or not autor_ids:
        return {}
    ultimos = db.execute(select(func.max(RespostaVendaMilhas.id)).where(
        RespostaVendaMilhas.autor_id.in_(autor_ids), RespostaVendaMilhas.mensagem_id.is_not(None),
        RespostaVendaMilhas.grupo_id.is_not(None)).group_by(RespostaVendaMilhas.autor_id)).scalars().all()
    if not ultimos:
        return {}
    pares = db.execute(select(RespostaVendaMilhas.autor_id, RespostaVendaMilhas.grupo_id)
                       .where(RespostaVendaMilhas.id.in_(ultimos))).all()
    return {autor: grupos[g].nome or grupos[g].identificador for autor, g in pares if g in grupos}


def marcar_emitido(db: Session, comprador: CompradorMilhas, por: str) -> None:
    """O cartão mais recente da pessoa em "Querem comprar" vira "Emitido"; os outros que ainda esperavam, atendidos."""
    atender_quem_respondeu(db, comprador, por)
    db.flush()
    ultimo = db.scalar(select(InteressadoMilhas).where(InteressadoMilhas.autor_id == comprador.autor_id,
                                                       InteressadoMilhas.situacao != "descartado")
                       .order_by(InteressadoMilhas.id.desc()))
    if ultimo is not None:
        ultimo.situacao, ultimo.atendido_por, ultimo.atualizado_em = "emitido", (por or "")[:120] or None, datetime.now()


def pendentes(db: Session) -> list[MensagemCompradorMilhas]:
    return list(db.scalars(select(MensagemCompradorMilhas).where(MensagemCompradorMilhas.situacao == "pendente")
                           .order_by(MensagemCompradorMilhas.id)))


def tem_pendentes(db: Session) -> bool:
    return bool(db.scalar(select(func.count(MensagemCompradorMilhas.id))
                          .where(MensagemCompradorMilhas.situacao == "pendente")))


def nao_lidas(db: Session) -> dict[int, int]:
    """Quantas mensagens novas cada comprador mandou que ninguém viu no MVO (id do comprador → quantas)."""
    linhas = db.execute(select(MensagemCompradorMilhas.comprador_id, func.count(MensagemCompradorMilhas.id))
                        .join(CompradorMilhas, CompradorMilhas.id == MensagemCompradorMilhas.comprador_id)
                        .where(MensagemCompradorMilhas.de == "comprador",
                               MensagemCompradorMilhas.id > CompradorMilhas.lido_ate)
                        .group_by(MensagemCompradorMilhas.comprador_id)).all()
    return dict(linhas)


def marcar_lida(db: Session, comprador: CompradorMilhas) -> None:
    ultima = db.scalar(select(func.max(MensagemCompradorMilhas.id))
                       .where(MensagemCompradorMilhas.comprador_id == comprador.id))
    if ultima and ultima > (comprador.lido_ate or 0):
        comprador.lido_ate = ultima
        db.commit()


def conversas(db: Session, todas: bool = False) -> list[CompradorMilhas]:
    """Os compradores com conversa (responderam ou chamaram), a mais recente primeiro; todas: também quem só
    recebeu o preço."""
    consulta = select(CompradorMilhas).where(CompradorMilhas.ultima_mensagem_em.is_not(None))
    if not todas:
        consulta = consulta.where(CompradorMilhas.conversa.is_(True))
    return list(db.scalars(consulta.order_by(CompradorMilhas.ultima_mensagem_em.desc()).limit(200)))


def compradores_recentes(db: Session, dias: int = 7) -> set[int]:
    """Quem recebeu o preço nos últimos dias (a mensagem deles no privado conta como interesse)."""
    desde = datetime.now() - timedelta(days=dias)
    return set(db.scalars(select(RespostaVendaMilhas.autor_id).where(
        RespostaVendaMilhas.situacao == "enviada", RespostaVendaMilhas.autor_id.is_not(None),
        RespostaVendaMilhas.criado_em >= desde)))


def interessado_aberto(db: Session, autor_id: int | None) -> InteressadoMilhas | None:
    """O cartão da pessoa em "Querem comprar" que ninguém atendeu ainda (dos últimos 2 dias)."""
    if not autor_id:
        return None
    return db.scalar(select(InteressadoMilhas).where(
        InteressadoMilhas.autor_id == autor_id, InteressadoMilhas.situacao == "novo",
        InteressadoMilhas.criado_em >= datetime.now() - timedelta(days=2)).order_by(InteressadoMilhas.id.desc()))


def registrar_interessado(db: Session, origem: str, autor_id: int | None, autor_nome: str | None,
                          autor_usuario: str | None, texto: str, grupo_nome: str | None = None,
                          programas: list[str] | None = None, link: str | None = None,
                          grupo_id: int | None = None) -> InteressadoMilhas:
    """Um interessado novo, ou a mensagem nova somada ao interessado da mesma pessoa ainda sem atendimento."""
    texto = (texto or "").strip()
    aberto = interessado_aberto(db, autor_id)
    if aberto:
        aberto.texto = ((aberto.texto or "") + "\n" + texto).strip()[-2000:]
        aberto.atualizado_em = datetime.now()
        if programas:
            atuais = [p for p in (aberto.programas or "").split(", ") if p]
            aberto.programas = ", ".join(atuais + [p for p in programas if p not in atuais])[:300]
        aberto.link = link or aberto.link
        if origem == "privado":
            aberto.origem = "privado"
        db.commit()
        return aberto
    interessado = InteressadoMilhas(origem=origem, grupo_id=grupo_id, grupo_nome=grupo_nome, autor_id=autor_id,
                                    autor_nome=(autor_nome or "")[:160] or None,
                                    autor_usuario=(autor_usuario or "")[:80] or None, texto=texto[:2000],
                                    programas=", ".join(programas or [])[:300] or None, link=link,
                                    atualizado_em=datetime.now())
    db.add(interessado)
    db.commit()
    return interessado


def tempo_atras(segundos: int | None) -> str:
    """'há 12 s', 'há 3 min'... (a tela usa a mesma conta para o relógio andar sozinho)."""
    if segundos is None:
        return "—"
    if segundos < 5:
        return "agora"
    if segundos < 60:
        return f"há {segundos} s"
    if segundos < 3600:
        return f"há {segundos // 60} min"
    if segundos < 86400:
        return f"há {segundos // 3600} h"
    dias = segundos // 86400
    return f"há {dias} dia{'s' if dias != 1 else ''}"


PARADO_DEPOIS = timedelta(minutes=3)  # sem leitura há mais que isso: o robô parou (site fora do ar, Telegram)


def painel(db: Session, agora: datetime | None = None) -> dict:
    """O que a tela mostra ao vivo: a situação do robô e, para cada grupo, se está lendo, a última leitura e o que
    achou hoje (pedidos, respostas e quem quer comprar)."""
    agora = agora or datetime.now()
    conf = configuracao(db)
    hoje = agora.replace(hour=0, minute=0, second=0, microsecond=0)
    ligado_ = ligado(conf)
    dentro = no_horario(conf, agora)

    def por_grupo(consulta):
        return dict(db.execute(consulta.group_by(RespostaVendaMilhas.grupo_id)).all())

    base = select(RespostaVendaMilhas.grupo_id, func.count(RespostaVendaMilhas.id)).where(
        RespostaVendaMilhas.criado_em >= hoje, RespostaVendaMilhas.autor_id.is_not(None))
    pedidos = por_grupo(base)
    respondidos = por_grupo(base.where(RespostaVendaMilhas.situacao == "enviada"))
    interessados = dict(db.execute(select(InteressadoMilhas.grupo_id, func.count(InteressadoMilhas.id)).where(
        InteressadoMilhas.criado_em >= hoje, InteressadoMilhas.grupo_id.is_not(None))
        .group_by(InteressadoMilhas.grupo_id)).all())
    grupos = []
    for g in db.scalars(select(GrupoCompradores).order_by(GrupoCompradores.ativo.desc(), GrupoCompradores.nome)):
        if not ligado_:
            situacao, tom = "robô desligado", "off"
        elif not g.ativo:
            situacao, tom = "pausado", "off"
        elif g.ultimo_erro:
            situacao, tom = "com erro", "falha"
        elif not g.ultima_leitura:
            situacao, tom = "começando a ler", "revisar"
        elif agora - g.ultima_leitura > PARADO_DEPOIS:
            situacao, tom = "parado", "revisar"
        elif dentro:
            situacao, tom = "lendo", "ok"
        else:
            situacao, tom = "lendo · fora do horário", "off"
        if g.ultimo_erro:
            achou = "não conseguiu ler"
        elif not g.ativo:
            achou = "não está lendo"
        elif not g.ultima_leitura:
            achou = "ainda não leu"
        elif g.pedidos_ultima:
            achou = f"encontrou {g.pedidos_ultima} pedido{'s' if g.pedidos_ultima != 1 else ''}"
        elif g.lidas_ultima:
            achou = f"{g.lidas_ultima} mensage{'ns novas' if g.lidas_ultima != 1 else 'm nova'}, nenhum pedido"
        else:
            achou = "nenhuma mensagem nova"
        grupos.append({
            "id": g.id, "nome": g.nome or g.identificador, "identificador": g.identificador, "ativo": g.ativo,
            "situacao": situacao, "tom": tom, "pulsando": tom == "ok", "erro": g.ultimo_erro,
            "ultima_leitura": g.ultima_leitura.isoformat(timespec="seconds") if g.ultima_leitura else None,
            # segundos desde a leitura, contados no servidor (a tela só soma o tempo que passa, sem fuso)
            "ha_segundos": max(0, int((agora - g.ultima_leitura).total_seconds())) if g.ultima_leitura else None,
            "ha_texto": tempo_atras(max(0, int((agora - g.ultima_leitura).total_seconds())) if g.ultima_leitura else None),
            "lidas": g.lidas_ultima or 0, "achou": achou,
            "achou_destaque": bool(g.pedidos_ultima and g.ativo and not g.ultimo_erro), "pedidos_ultima": g.pedidos_ultima or 0,
            "pedidos_hoje": pedidos.get(g.id, 0), "respondidos_hoje": respondidos.get(g.id, 0),
            "interessados_hoje": interessados.get(g.id, 0),
        })
    return {"ligado": ligado_, "no_horario": dentro, "horario": descrever_horario(conf),
            "agora": agora.isoformat(timespec="seconds"), "novos": novos_interessados(db), "grupos": grupos}


def para_o_menu(db: Session) -> int:
    """O número no menu: quem quer comprar e ninguém atendeu, mais as conversas com mensagem nova."""
    com_mensagem = {c for c in nao_lidas(db)}
    return novos_interessados(db) + len(com_mensagem)


def _curto(texto: str | None, limite: int = 140) -> str:
    texto = " ".join((texto or "").split())
    return texto if len(texto) <= limite else texto[:limite - 1].rstrip() + "…"


def avisos(db: Session, desde: datetime, com_pedidos: bool = False, limite: int = 10) -> list[dict]:
    """O que aconteceu depois de `desde`, para o aviso na tela (com som): quem quer comprar (cartão novo em
    "Querem comprar"), mensagem nova numa conversa e, se pedido, cada pedido que o robô respondeu nos grupos.
    Cada aviso tem uma chave única (a tela não avisa duas vezes a mesma coisa)."""
    eventos: list[dict] = []
    conversa = set(db.scalars(select(CompradorMilhas.autor_id).where(CompradorMilhas.conversa.is_(True))))

    def link(autor_id: int | None) -> str:
        return f"/venda-milhas/conversas?c={autor_id}" if autor_id and autor_id in conversa else "/venda-milhas#interessados"

    novos = db.scalars(select(InteressadoMilhas).where(InteressadoMilhas.criado_em > desde,
                                                       InteressadoMilhas.situacao == "novo")
                       .order_by(InteressadoMilhas.id)).all()
    avisados = set()
    for i in novos:
        avisados.add(i.autor_id)
        onde = "chamou no privado" if i.origem == "privado" else f"respondeu no grupo {i.grupo_nome}" if i.grupo_nome \
            else "respondeu no grupo"
        eventos.append({"chave": f"i{i.id}", "tipo": "novo", "titulo": "Quer comprar milhas",
                        "nome": i.autor_nome or (f"@{i.autor_usuario}" if i.autor_usuario else "Alguém"),
                        "detalhe": " · ".join(x for x in (i.programas, onde) if x), "texto": _curto(i.texto),
                        "link": link(i.autor_id), "quando": f"{i.criado_em:%H:%M}"})
    # mensagem nova numa conversa (uma por pessoa: a mais recente)
    mensagens = db.execute(select(MensagemCompradorMilhas, CompradorMilhas)
                           .join(CompradorMilhas, CompradorMilhas.id == MensagemCompradorMilhas.comprador_id)
                           .where(MensagemCompradorMilhas.de == "comprador", MensagemCompradorMilhas.criado_em > desde,
                                  CompradorMilhas.conversa.is_(True))
                           .order_by(MensagemCompradorMilhas.id.desc())).all()
    for m, comprador in mensagens:
        if comprador.autor_id in avisados:
            continue
        avisados.add(comprador.autor_id)
        eventos.append({"chave": f"m{m.id}", "tipo": "mensagem", "titulo": "Mensagem de comprador",
                        "nome": comprador.nome or (f"@{comprador.usuario}" if comprador.usuario else "Comprador"),
                        "detalhe": "no grupo " + m.grupo_nome if m.onde == "grupo" and m.grupo_nome else "no privado",
                        "texto": _curto(m.texto), "link": link(comprador.autor_id), "quando": f"{m.criado_em:%H:%M}"})
    # mais uma mensagem somada ao cartão de quem ainda espera atendimento (sem conversa aberta no MVO)
    for i in db.scalars(select(InteressadoMilhas).where(InteressadoMilhas.atualizado_em > desde,
                                                        InteressadoMilhas.criado_em <= desde,
                                                        InteressadoMilhas.situacao == "novo")):
        if i.autor_id in avisados:
            continue
        avisados.add(i.autor_id)
        ultima = (i.texto or "").strip().split("\n")[-1]
        eventos.append({"chave": f"i{i.id}-{i.atualizado_em:%H%M%S}", "tipo": "mensagem", "titulo": "Quer comprar milhas",
                        "nome": i.autor_nome or "Alguém", "detalhe": "mandou outra mensagem", "texto": _curto(ultima),
                        "link": link(i.autor_id), "quando": f"{i.atualizado_em:%H:%M}"})
    if com_pedidos:
        for r in db.scalars(select(RespostaVendaMilhas).where(RespostaVendaMilhas.criado_em > desde,
                                                             RespostaVendaMilhas.situacao == "enviada")
                            .order_by(RespostaVendaMilhas.id.desc()).limit(5)):
            eventos.append({"chave": f"p{r.id}", "tipo": "pedido", "titulo": "O robô respondeu um pedido",
                            "nome": r.autor_nome or "Comprador",
                            "detalhe": " · ".join(x for x in (r.programas, r.grupo_nome) if x),
                            "texto": _curto(r.texto), "link": "/venda-milhas#respostas", "quando": f"{r.criado_em:%H:%M}"})
    return eventos[:limite]


def novos_interessados(db: Session) -> int:
    return db.scalar(select(func.count(InteressadoMilhas.id)).where(InteressadoMilhas.situacao == "novo")) or 0


def guardar_rodada(db: Session, resumo: dict) -> None:
    gravar_estado(db, CHAVE_RODADA, json.dumps({**resumo, "em": datetime.now().strftime("%d/%m %H:%M")}))


def ultima_rodada(db: Session) -> dict | None:
    try:
        return json.loads(ler_estado(db, CHAVE_RODADA) or "null")
    except ValueError:
        return None
