"""Robô de venda de milhas no Telegram: o preço de cada programa e os pedidos de compra dos grupos.

O preço de venda é o custo médio das milhas (o estoque das contas, na Disponibilidade, mais as compras de
fornecedores ainda não recebidas, cada uma pesando pela quantidade) com a margem de cada programa (ex.: LATAM 12%,
Smiles 10%); programa sem margem própria usa a margem padrão (12% no começo). Nos grupos de compradores, quem escreve "compro Smiles" recebe uma resposta simples só com o preço; quem
responde à mensagem do robô ou escreve no privado da conta da agência vira um interessado no MVO.

A parte do Telegram (ler, responder) fica em collectors/telegram_vendas.py; aqui fica o que não depende dele.
"""
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..aeroportos import sem_acento
from ..models_mvo import (
    Colaborador,
    CompraExterna,
    ContaPrograma,
    GrupoCompradores,
    InteressadoMilhas,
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


def programas_fora(conf: dict) -> set[str]:
    return {p for p in (conf.get("fora") or "").split("|") if p}


def salvar(db: Session, valores: dict) -> None:
    """Grava a configuração (só os campos conhecidos, já conferidos). Ligar o robô marca o começo do privado."""
    atual = configuracao(db)
    if "ligado" in valores:
        valores["ligado"] = "1" if valores["ligado"] in ("1", True) else "0"
        if valores["ligado"] == "1" and not ligado(atual):
            gravar_estado(db, CHAVE_DESDE, datetime.now().isoformat(timespec="seconds"))
    if "margem" in valores:
        valores["margem"] = f"{_numero(valores['margem'], 12, 0, 300):g}"
    if isinstance(valores.get("margens"), dict):
        valores["margens"] = json.dumps({str(p)[:80]: round(_numero(v, 12, 0, 300), 2)
                                         for p, v in valores["margens"].items() if str(v).strip()}, ensure_ascii=False)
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


def dias(conf: dict) -> list[int]:
    escolhidos = [int(d) for d in (conf.get("dias") or "").split(",") if d.isdigit() and int(d) < 7]
    return sorted(set(escolhidos)) or list(range(7))


def _minutos(hhmm: str) -> int:
    hora, minuto = hhmm.split(":")
    return int(hora) * 60 + int(minuto)


def no_horario(conf: dict, agora: datetime | None = None) -> bool:
    """O robô responde pedidos agora? (dia escolhido e dentro do horário; com o fim antes do início, a janela passa
    da meia-noite e vale o dia em que ela começou)."""
    agora = agora or datetime.now()
    inicio, fim = _minutos(conf.get("hora_inicio") or "00:00"), _minutos(conf.get("hora_fim") or "23:59")
    minuto = agora.hour * 60 + agora.minute
    if inicio <= fim:
        return agora.weekday() in dias(conf) and inicio <= minuto <= fim
    if minuto >= inicio:
        return agora.weekday() in dias(conf)
    return minuto <= fim and (agora.weekday() - 1) % 7 in dias(conf)


def _lista_de_dias(numeros: list[int]) -> str:
    if len(numeros) == 7:
        return "todos os dias"
    if numeros == [0, 1, 2, 3, 4]:
        return "segunda a sexta"
    if numeros == [0, 1, 2, 3, 4, 5]:
        return "segunda a sábado"
    nomes = [DIAS_SEMANA[d] for d in numeros]
    return nomes[0] if len(nomes) == 1 else ", ".join(nomes[:-1]) + " e " + nomes[-1]


def descrever_horario(conf: dict) -> str:
    """"segunda a sexta, das 08:00 às 18:00" (para a tela e para o motivo de não ter respondido)."""
    inicio, fim = conf.get("hora_inicio") or "00:00", conf.get("hora_fim") or "23:59"
    horario = "o dia todo" if (inicio, fim) == ("00:00", "23:59") else f"das {inicio} às {fim}"
    return f"{_lista_de_dias(dias(conf))}, {horario}"


def tabela_na_hora(db: Session, conf: dict, agora: datetime | None = None) -> datetime | None:
    """O horário da tabela de preços que está na hora de postar (None: nenhum). Só nos dias escolhidos, uma vez por
    horário, e até 30 minutos depois dele."""
    agora = agora or datetime.now()
    horarios_tabela = _horarios(conf.get("horarios_tabela") or "")
    if not horarios_tabela or agora.weekday() not in dias(conf):
        return None
    ultima = ler_estado(db, CHAVE_TABELA) or ""
    devidos = []
    for hhmm in horarios_tabela:
        hora = agora.replace(hour=int(hhmm[:2]), minute=int(hhmm[3:]), second=0, microsecond=0)
        if hora <= agora and agora - hora <= ATRASO_MAXIMO_TABELA and hora.strftime("%Y-%m-%d %H:%M") > ultima:
            devidos.append(hora)
    return max(devidos) if devidos else None


def marcar_tabela(db: Session, hora: datetime) -> None:
    gravar_estado(db, CHAVE_TABELA, hora.strftime("%Y-%m-%d %H:%M"))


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
    custo_medio: float | None = None  # R$ por milheiro
    margem: float = 12.0  # % deste programa
    margem_propria: bool = False  # False: usa a margem padrão
    preco: float | None = None  # custo médio + margem, ou o preço digitado
    preco_fixo: bool = False  # True: alguém digitou o preço (a margem mostrada é a que esse preço dá)
    vender: bool = True

    @property
    def total(self) -> int:
        return self.pontos + self.pontos_a_receber

    @property
    def estoque(self) -> int:
        """As milhas que a agência tem para vender: nas contas (com ou sem custo lançado) e a receber."""
        return self.pontos + self.pontos_sem_custo + self.pontos_a_receber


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
    proprias, fora, fixos = margens(conf), programas_fora(conf), precos_fixos(conf)
    for p in precos.values():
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


def montar_resposta(precos: list[Preco], conf: dict) -> str:
    """Uma linha por programa, no modelo de Venda de milhas ({programa} e {preco}). Com mais de um programa (a tabela,
    "compro milhas") e um modelo sem {programa}, cada linha começa pelo nome: "Smiles: 19,04"."""
    modelo = conf.get("mensagem") or MENSAGEM_PADRAO
    com_preco = [p for p in precos if p.preco]
    linhas = []
    for p in com_preco:
        linha = modelo.replace("{programa}", p.programa).replace("{preco}", dinheiro(p.preco))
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
    ou no fim da mensagem. Só informa (o robô responde com o nosso preço)."""
    achou = OFERTA.search(normal)
    if not achou:
        achou = next((m for m in (LINHA_VALOR.match(linha) for linha in reversed(linhas or [])) if m), None)
    if not achou and len(linhas or [normal]) == 1:
        achou = FIM_VALOR.search(normal)
    if not achou:
        return None
    valor = _decimal(achou.group(1))
    return valor if 5 <= valor < 1000 else None  # "2" sozinho é CPF ou passageiro, não preço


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


def com_estoque(pedido: Pedido, precos: dict[str, Preco]) -> tuple[list[str], str | None]:
    """Os programas do pedido que têm as milhas pedidas (contas + a receber) e, se nenhum tem, o motivo."""
    if not pedido.quantidade:
        return pedido.programas, None
    tem = [p for p in pedido.programas if precos[p].estoque >= pedido.quantidade]
    if tem:
        return tem, None
    quanto = ", ".join(f"{p} tem {milheiros(precos[p].estoque)}" for p in pedido.programas)
    return [], f"sem milhas: pediu {milheiros(pedido.quantidade)}, {quanto}"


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
    """As mensagens do robô no grupo (quem responde a uma delas quer comprar)."""
    desde = datetime.now() - timedelta(days=dias)
    return set(db.scalars(select(RespostaVendaMilhas.resposta_id).where(
        RespostaVendaMilhas.grupo_id == grupo_id, RespostaVendaMilhas.resposta_id.is_not(None),
        RespostaVendaMilhas.criado_em >= desde)))


def compradores_recentes(db: Session, dias: int = 7) -> set[int]:
    """Quem recebeu o preço nos últimos dias (a mensagem deles no privado conta como interesse)."""
    desde = datetime.now() - timedelta(days=dias)
    return set(db.scalars(select(RespostaVendaMilhas.autor_id).where(
        RespostaVendaMilhas.situacao == "enviada", RespostaVendaMilhas.autor_id.is_not(None),
        RespostaVendaMilhas.criado_em >= desde)))


def registrar_interessado(db: Session, origem: str, autor_id: int | None, autor_nome: str | None,
                          autor_usuario: str | None, texto: str, grupo_nome: str | None = None,
                          programas: list[str] | None = None, link: str | None = None,
                          grupo_id: int | None = None) -> InteressadoMilhas:
    """Um interessado novo, ou a mensagem nova somada ao interessado da mesma pessoa ainda sem atendimento."""
    texto = (texto or "").strip()
    aberto = None
    if autor_id:
        aberto = db.scalar(select(InteressadoMilhas).where(
            InteressadoMilhas.autor_id == autor_id, InteressadoMilhas.situacao == "novo",
            InteressadoMilhas.criado_em >= datetime.now() - timedelta(days=2)).order_by(InteressadoMilhas.id.desc()))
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


def novos_interessados(db: Session) -> int:
    return db.scalar(select(func.count(InteressadoMilhas.id)).where(InteressadoMilhas.situacao == "novo")) or 0


def guardar_rodada(db: Session, resumo: dict) -> None:
    gravar_estado(db, CHAVE_RODADA, json.dumps({**resumo, "em": datetime.now().strftime("%d/%m %H:%M")}))


def ultima_rodada(db: Session) -> dict | None:
    try:
        return json.loads(ler_estado(db, CHAVE_RODADA) or "null")
    except ValueError:
        return None
