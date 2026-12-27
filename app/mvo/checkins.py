"""Controle de check-ins (27/12/2026). Cada voo de uma emissão ativa (a ida e, se houver, a volta) é uma linha.

- O check-in abre um número de horas antes da partida: regra geral e, se quiser, uma por companhia (configurável).
- Bilhete de AGÊNCIA: a Mundial só confere se a reserva está ok e o check-in abriu. Termina em "verificado".
- Bilhete de CLIENTE FINAL: a Mundial faz o check-in ("feito") e manda o cartão de embarque ("enviado").
- Cliente final ou agência sai da venda (emissão sem agência = cliente final) e pode ser trocado à mão na tela.

A hora considerada é a de Fortaleza. O MVO guarda só a hora do primeiro voo da ida e da volta; sem hora, conta desde
a meia-noite do dia do voo (o aviso vem mais cedo, nunca mais tarde)."""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from urllib.parse import quote
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, selectinload

from ..models_mvo import Checkin, ConsultaReserva, Emissao
from ..servicos import gravar_estado, ler_estado
from ..busca import sem_acento
from .contas import ErroMVO, so_digitos
from .emissoes import so_as_visiveis

CHAVE = "checkin:prazos"
HORAS_PADRAO = 48
SENTIDOS = ("ida", "volta")
FINAIS = {"verificado", "feito", "enviado", "dispensado"}
LIMITE_CARTAO = 5 * 1024 * 1024
TIPOS_CARTAO = {"application/pdf", "image/jpeg", "image/png", "image/webp"}
# só o endereço do site de cada companhia; o gestor pode trocar pelo link direto do check-in
SITES = {"gol": "https://www.voegol.com.br", "latam": "https://www.latamairlines.com", "azul": "https://www.voeazul.com.br",
         "tap": "https://www.flytap.com"}


# o que o robô de reservas achou ao consultar a reserva no site da companhia (LATAM, GOL e Azul)
ROBO_CHECKIN = {
    "pedido": "Robô consultando a reserva",
    "ok": "Robô: reserva ok",
    "mudou": "Robô: o voo mudou",
    "revisar": "Robô: confira a reserva",
    "nao_encontrada": "Robô: reserva não encontrada",
    "ajuda": "Robô: o site pediu uma pessoa",
    "erro": "Robô: não conseguiu consultar",
    "sem_dados": "Robô: faltam dados para consultar",
}
ROBO_NOME = "Robô do MVO"
MAX_PEDIDOS_POR_RODADA = 6


def agora_local() -> datetime:
    return datetime.now(ZoneInfo("America/Fortaleza")).replace(tzinfo=None)


# ── prazos ───────────────────────────────────────────────────────────────────────────────────────────────────────

def prazos(db: Session) -> dict:
    """{"geral": 48, "companhias": {"gol": {"nome": "GOL", "horas": 48, "site": "https://..."}}}."""
    try:
        salvo = json.loads(ler_estado(db, CHAVE) or "{}")
    except ValueError:
        salvo = {}
    salvo = salvo if isinstance(salvo, dict) else {}
    geral = salvo.get("geral")
    cias = {}
    for chave, v in (salvo.get("companhias") or {}).items():
        if isinstance(v, dict) and v.get("nome"):
            horas = v.get("horas")
            cias[chave] = {"nome": str(v["nome"])[:80], "horas": int(horas) if isinstance(horas, (int, float)) and 1 <= horas <= 720 else None,
                           "site": str(v.get("site") or "")[:300]}
    return {"geral": int(geral) if isinstance(geral, (int, float)) and 1 <= geral <= 720 else HORAS_PADRAO, "companhias": cias}


def _chave_cia(nome: str | None) -> str:
    """"GOL Linhas Aéreas", "Gol" e "G3 - GOL" caem na mesma regra: a primeira palavra conhecida, sem acento."""
    texto = sem_acento(nome or "").lower()
    for conhecida in ("gol", "latam", "azul", "tap"):
        if conhecida in texto.split() or texto.startswith(conhecida):
            return conhecida
    return " ".join(texto.split())[:40]


def gravar_prazos(db: Session, geral, linhas: list[tuple[str, int | None, str]]) -> dict:
    """`linhas`: (companhia, horas ou None, site). Companhia sem horas segue a regra geral."""
    if geral is None or not 1 <= geral <= 720:
        raise ErroMVO("Regra geral: diga quantas horas antes do voo o check-in abre (de 1 a 720).")
    cias = {}
    for nome, horas, site in linhas:
        nome, site = " ".join((nome or "").split())[:80], (site or "").strip()[:300]
        if not nome:
            continue
        if horas is not None and not 1 <= horas <= 720:
            raise ErroMVO(f"{nome}: as horas vão de 1 a 720 (ou deixe em branco para seguir a regra geral).")
        if site and not site.lower().startswith("https://"):
            raise ErroMVO(f"{nome}: o endereço do site precisa começar com https://")
        if horas is None and not site:
            continue
        cias[_chave_cia(nome)] = {"nome": nome, "horas": int(horas) if horas is not None else None, "site": site}
    gravar_estado(db, CHAVE, json.dumps({"geral": int(geral), "companhias": cias}, ensure_ascii=False))
    return prazos(db)


def horas_e_site(regras: dict, companhia: str | None) -> tuple[int, str]:
    chave = _chave_cia(companhia)
    propria = regras["companhias"].get(chave) or {}
    return propria.get("horas") or regras["geral"], propria.get("site") or SITES.get(chave, "")


# ── as linhas ────────────────────────────────────────────────────────────────────────────────────────────────────

def cliente_final(e: Emissao) -> bool:
    return (not e.de_agencia) if e.checkin_cliente_final is None else bool(e.checkin_cliente_final)


def _hora(texto: str | None) -> time | None:
    try:
        h, m = (texto or "").split(":")
        return time(int(h), int(m))
    except (ValueError, TypeError):
        return None


@dataclass
class Linha:
    emissao: Emissao
    sentido: str
    partida: datetime
    tem_hora: bool
    abre: datetime
    final: bool                  # cliente final (vai até o cartão enviado) ou agência (só verificar)
    registro: Checkin | None
    site: str
    agora: datetime

    @property
    def status(self) -> str | None:
        return (self.registro.status or None) if self.registro else None

    @property
    def robo(self) -> tuple[str, str, str] | None:
        """(rótulo, cor da etiqueta, detalhe) do que o robô achou; None se ele não passou por este voo."""
        r = self.registro
        if r is None or not r.robo:
            return None
        cor = {"ok": "ok", "pedido": "off"}.get(r.robo, "falha" if r.robo in ("mudou", "nao_encontrada") else "revisar")
        return ROBO_CHECKIN.get(r.robo, r.robo), cor, r.robo_msg or ""

    @property
    def trecho(self) -> str:
        o, d = self.emissao.origem or "?", self.emissao.destino or "?"
        return f"{o} → {d}" if self.sentido == "ida" else f"{d} → {o}"

    @property
    def concluido(self) -> bool:
        return self.status == "dispensado" or (self.status == "enviado") or (not self.final and self.status in ("verificado", "feito"))

    @property
    def fase(self) -> str:
        """concluido | enviar (feito, falta mandar o cartão) | agora (aberto) | breve (abre em até 24 h) | depois |
        partiu (o voo saiu e ficou por fazer)."""
        if self.concluido:
            return "concluido"
        if self.final and self.status == "feito":
            return "enviar"
        if self.agora >= self.partida:
            return "partiu"
        if self.agora >= self.abre:
            return "agora"
        return "breve" if self.abre - self.agora <= timedelta(hours=24) else "depois"

    @property
    def pede_acao(self) -> bool:
        return self.fase in ("agora", "enviar")

    @property
    def etiqueta(self) -> tuple[str, str]:
        """(texto, cor da etiqueta)."""
        fase = self.fase
        if fase == "concluido":
            return {"dispensado": "não precisa", "enviado": "cartão enviado", "feito": "feito"}.get(self.status, "verificado"), "ok"
        if fase == "enviar":
            return "mandar o cartão", "revisar"
        if fase == "partiu":
            return "voo já saiu", "off"
        if fase == "agora":
            return ("fazer agora" if self.final else "verificar agora"), "falha"
        return f"abre em {em_palavras(self.abre - self.agora)}", ("revisar" if fase == "breve" else "off")

    @property
    def falta_para_voo(self) -> str:
        return em_palavras(self.partida - self.agora) if self.partida > self.agora else ""

    @property
    def telefone(self) -> str:
        c = self.emissao.cliente
        return so_digitos(c.telefone) if c is not None and c.telefone else ""

    @property
    def mensagem(self) -> str:
        e = self.emissao
        nome = ((e.cliente.nome if e.cliente is not None else e.cliente_nome) or "").split()
        quando = self.partida.strftime("%d/%m") + (f" às {self.partida:%H:%M}" if self.tem_hora else "")
        return (f"Olá{', ' + nome[0].title() if nome else ''}! Seu check-in do voo {self.trecho} de {quando}"
                f"{' (' + e.companhia + ')' if e.companhia else ''} está feito."
                f"{' Localizador: ' + e.localizador + '.' if e.localizador else ''} Segue o seu cartão de embarque. Boa viagem!")

    @property
    def link_zap(self) -> str:
        base = f"https://wa.me/{self.telefone}" if self.telefone else "https://wa.me/"
        return f"{base}?text={quote(self.mensagem)}"


def em_palavras(falta: timedelta) -> str:
    minutos = max(int(falta.total_seconds() // 60), 0)
    if minutos < 60:
        return f"{minutos} min"
    horas = minutos // 60
    if horas < 48:
        return f"{horas} h"
    return f"{horas // 24} dias"


def _linhas_da_emissao(e: Emissao, regras: dict, registros: dict, agora: datetime) -> list[Linha]:
    horas, site = horas_e_site(regras, e.companhia)
    final, saida = cliente_final(e), []
    for sentido, dia, hora in (("ida", e.data_ida, e.hora_ida), ("volta", e.data_volta, e.hora_volta)):
        if dia is None:
            continue
        h = _hora(hora)
        partida = datetime.combine(dia, h or time(0, 0))
        saida.append(Linha(e, sentido, partida, h is not None, partida - timedelta(hours=horas), final,
                           registros.get((e.id, sentido)), site, agora))
    return saida


def linhas(db: Session, usuario=None, dias: int = 7, agora: datetime | None = None, atras: int = 1) -> list[Linha]:
    """Os voos das emissões ativas que partem de `atras` dias atrás até daqui a `dias` dias, em ordem de partida.
    Com `usuario`, só as emissões que a pessoa pode ver."""
    agora = agora or agora_local()
    de, ate = agora.date() - timedelta(days=atras), agora.date() + timedelta(days=dias)
    consulta = (select(Emissao).where(Emissao.status == "ativa",
                                      or_(Emissao.data_ida.between(de, ate), Emissao.data_volta.between(de, ate)))
                .options(selectinload(Emissao.passageiros), selectinload(Emissao.cliente)))
    if usuario is not None:
        consulta = so_as_visiveis(consulta, usuario)
    emissoes = list(db.scalars(consulta))
    registros = {}
    if emissoes:
        for r in db.scalars(select(Checkin).where(Checkin.emissao_id.in_([e.id for e in emissoes]))):
            registros[(r.emissao_id, r.sentido)] = r
    regras = prazos(db)
    todas = [l for e in emissoes for l in _linhas_da_emissao(e, regras, registros, agora) if de <= l.partida.date() <= ate]
    return sorted(todas, key=lambda l: (l.partida, l.emissao.id))


def linha(db: Session, e: Emissao, sentido: str, agora: datetime | None = None) -> Linha:
    if sentido not in SENTIDOS:
        raise ErroMVO("Voo não reconhecido.")
    registros = {(r.emissao_id, r.sentido): r for r in db.scalars(select(Checkin).where(Checkin.emissao_id == e.id))}
    for l in _linhas_da_emissao(e, prazos(db), registros, agora or agora_local()):
        if l.sentido == sentido:
            return l
    raise ErroMVO("Esta emissão não tem a data desse voo.")


def resumo(todas: list[Linha]) -> dict:
    agora = todas[0].agora if todas else agora_local()
    semana = agora - timedelta(days=7)
    return {"agora": sum(1 for l in todas if l.fase == "agora"),
            "enviar": sum(1 for l in todas if l.fase == "enviar"),
            "breve": sum(1 for l in todas if l.fase == "breve"),
            "proximos": sum(1 for l in todas if l.fase in ("agora", "breve", "depois", "enviar")),
            "feitos": sum(1 for l in todas if l.concluido and l.registro and (l.registro.feito_em or l.registro.atualizado_em) >= semana)}


def pendentes(db: Session) -> int:
    """Para o número do menu: check-ins abertos por fazer ou verificar e cartões por mandar."""
    return sum(1 for l in linhas(db, dias=4, atras=0) if l.pede_acao)


# ── ações ────────────────────────────────────────────────────────────────────────────────────────────────────────

def marcar(db: Session, e: Emissao, sentido: str, acao: str, usuario_nome: str, observacao: str = "",
           arquivo: tuple[bytes, str, str] | None = None, agora: datetime | None = None) -> Linha:
    """`acao`: verificado | feito | enviado | dispensar | reabrir. `arquivo`: (dados, mime, nome) do cartão."""
    if e.status != "ativa":
        raise ErroMVO("Esta emissão foi cancelada.")
    agora = agora or agora_local()
    l = linha(db, e, sentido, agora)
    r = l.registro
    if acao == "reabrir":
        if r is not None and r.robo:       # o que o robô achou continua valendo: só a marcação sai
            r.status, r.observacao = "", None
            r.feito_por = r.feito_em = r.enviado_por = r.enviado_em = None
            r.cartao = r.cartao_mime = r.cartao_nome = None
            r.tem_cartao = False
        elif r is not None:
            db.delete(r)
        db.flush()
        return linha(db, e, sentido, agora)
    if acao not in ("verificado", "feito", "enviado", "dispensar"):
        raise ErroMVO("Ação não reconhecida.")
    if acao == "enviado" and not l.final:
        raise ErroMVO("Este bilhete é de agência: basta verificar. Para mandar o cartão, marque como cliente final.")
    if acao in ("verificado", "feito") and agora < l.abre:
        raise ErroMVO(f"O check-in deste voo ainda não abriu (abre em {em_palavras(l.abre - agora)}).")
    if arquivo is not None:
        dados, mime, nome = arquivo
        if len(dados) > LIMITE_CARTAO:
            raise ErroMVO("O cartão de embarque passa de 5 MB. Envie o PDF ou uma foto menor.")
        if mime not in TIPOS_CARTAO:
            raise ErroMVO("O cartão de embarque precisa ser PDF ou imagem (JPG, PNG).")
    if r is None:
        r = Checkin(emissao_id=e.id, sentido=sentido, status="")
        db.add(r)
    if acao == "enviado":
        if r.feito_em is None:
            r.feito_por, r.feito_em = usuario_nome, agora
        r.status, r.enviado_por, r.enviado_em = "enviado", usuario_nome, agora
    else:
        r.status = "dispensado" if acao == "dispensar" else acao
        r.feito_por, r.feito_em = usuario_nome, agora
        r.enviado_por = r.enviado_em = None
    if observacao.strip():
        r.observacao = " ".join(observacao.split())[:300]
    if arquivo is not None:
        r.cartao, r.cartao_mime, r.cartao_nome, r.tem_cartao = arquivo[0], arquivo[1], (arquivo[2] or "cartao")[:120], True
    db.flush()
    return linha(db, e, sentido, agora)


def definir_tipo(db: Session, e: Emissao, final: bool | None) -> None:
    """True = cliente final, False = agência, None = volta a seguir a venda."""
    e.checkin_cliente_final = final
    db.flush()


# ── parte 2: o robô de reservas confere a reserva quando o check-in abre ─────────────────────────────────────────
# O MVO põe a reserva na fila do robô (a mesma dos Bilhetes). Com a resposta, compara o voo da reserva com o da
# emissão. O robô NÃO faz o check-in: só lê a reserva. Se o site barrar (captcha), fica para uma pessoa.

def _registro(db: Session, l: Linha) -> Checkin:
    if l.registro is None:
        l.registro = Checkin(emissao_id=l.emissao.id, sentido=l.sentido, status="")
        db.add(l.registro)
    return l.registro


def _anotar(r: Checkin, situacao: str, mensagem: str, agora: datetime) -> None:
    r.robo, r.robo_msg, r.robo_em = situacao, (mensagem or "")[:300] or None, agora


def pedir_ao_robo(db: Session, l: Linha, agora: datetime, usuario=None) -> str:
    """Põe a reserva deste voo na fila do robô. Devolve a situação anotada ("pedido" ou "sem_dados")."""
    from . import bilhetes

    e, r = l.emissao, _registro(db, l)
    cia = bilhetes.companhia_da_emissao(e)
    nome = (e.passageiros[0].nome if e.passageiros else e.cliente_nome) or ""
    if not cia:
        _anotar(r, "sem_dados", "O robô só consulta LATAM, GOL e Azul.", agora)
    elif not e.localizador or not nome.strip():
        _anotar(r, "sem_dados", "A emissão está sem localizador ou sem passageiro.", agora)
    else:
        try:
            c = bilhetes.pedir(db, e.localizador, cia, nome.strip().split()[-1], e.origem or "", usuario)
            if c.emissao_id is None:
                c.emissao_id = e.id
            r.consulta_id = c.id
            _anotar(r, "pedido", "", agora)
        except bilhetes.PedidoInvalido as erro:
            _anotar(r, "sem_dados", str(erro), agora)
    db.flush()
    return r.robo


def pedir_verificacoes(db: Session, agora: datetime | None = None) -> int:
    """Roda de tempos em tempos: cada voo com o check-in aberto, ainda por fazer, que o robô não olhou, entra na fila
    dele (poucos por rodada). Só com o robô configurado. Devolve quantos pediu."""
    from . import bilhetes

    if not bilhetes.tem_token(db):
        return 0
    agora = agora or agora_local()
    pedidos = 0
    for l in linhas(db, dias=4, atras=0, agora=agora):
        if l.fase != "agora" or (l.registro is not None and l.registro.robo):
            continue
        if bilhetes.companhia_da_emissao(l.emissao) is None:
            continue          # outra companhia: não anota nada, fica só o controle manual
        if pedidos >= MAX_PEDIDOS_POR_RODADA:
            break
        if pedir_ao_robo(db, l, agora) == "pedido":
            pedidos += 1
    db.flush()
    return pedidos


def _voo_da_reserva(dados: dict, l: Linha) -> dict | None:
    """O primeiro voo do trecho da reserva que corresponde a este voo da emissão (ida ou volta)."""
    e = l.emissao
    saida = (e.origem if l.sentido == "ida" else e.destino) or ""
    primeiros = [(t.get("tipo"), t["voos"][0]) for t in dados.get("trechos") or [] if t.get("voos")]
    da_origem = [v for _, v in primeiros if saida and v.get("origem") == saida]
    no_dia = [v for v in da_origem if str(v.get("partida") or "")[:10] == l.partida.date().isoformat()]
    if no_dia or da_origem:
        return (no_dia or da_origem)[0]
    do_tipo = [v for tipo, v in primeiros if tipo == l.sentido]
    return do_tipo[0] if do_tipo and not saida else None


def _comparar(dados: dict, l: Linha) -> tuple[str, str]:
    voo = _voo_da_reserva(dados, l)
    if voo is None:
        return "revisar", f"A reserva existe, mas não achei nela o voo {l.trecho} da emissão."
    try:
        partida = datetime.fromisoformat(voo["partida"])
    except (KeyError, TypeError, ValueError):
        return "revisar", "A reserva existe, mas não deu para ler o horário do voo."
    como = partida.strftime("%d/%m às %H:%M")
    if partida.date() != l.partida.date():
        return "mudou", f"Na companhia o voo {l.trecho} sai em {como}; na emissão está {l.partida:%d/%m}."
    if l.tem_hora and abs((partida - l.partida).total_seconds()) > 5 * 60:
        return "mudou", f"Na companhia o voo sai às {partida:%H:%M}; na emissão está {l.partida:%H:%M}."
    partes = [f"voo de {como} confere"]
    esperados, achados = len(l.emissao.passageiros), len(dados.get("passageiros") or [])
    if esperados and achados and esperados != achados:
        return "revisar", f"O voo de {como} confere, mas a reserva tem {achados} passageiro(s) e a emissão, {esperados}."
    aberto = dados.get("checkin_aberto")
    partes.append("check-in aberto no site" if aberto is True else "o site ainda não mostra o check-in" if aberto is False
                  else "não deu para ver no site se o check-in abriu")
    return "ok", "Reserva encontrada, " + ", ".join(partes) + "."


def conferir_resultados(db: Session, agora: datetime | None = None) -> int:
    """Lê as respostas do robô para os voos que estavam esperando. Bilhete de agência com reserva ok e check-in
    aberto no site fica verificado sozinho. Devolve quantos voos tiveram resposta."""
    from . import bilhetes

    agora = agora or agora_local()
    esperando = list(db.scalars(select(Checkin).where(Checkin.robo == "pedido", Checkin.consulta_id.is_not(None))))
    resolvidos = 0
    for r in esperando:
        c = db.get(ConsultaReserva, r.consulta_id)
        if c is None:
            _anotar(r, "erro", "O pedido ao robô foi apagado.", agora)
            resolvidos += 1
            continue
        if c.status in ("pendente", "lendo"):
            continue
        e = db.get(Emissao, r.emissao_id)
        if e is None:
            continue
        try:
            l = linha(db, e, r.sentido, agora)
        except ErroMVO:
            _anotar(r, "erro", "A emissão não tem mais a data deste voo.", agora)
            resolvidos += 1
            continue
        if c.status == "pronta":
            situacao, mensagem = _comparar(bilhetes.reserva(c) or {}, l)
            _anotar(r, situacao, mensagem, agora)
            aberto = (bilhetes.reserva(c) or {}).get("checkin_aberto") is True
            if situacao == "ok" and aberto and not l.final and not r.status and agora >= l.abre and e.status == "ativa":
                r.status, r.feito_por, r.feito_em = "verificado", ROBO_NOME, agora
        elif c.status == "nao_encontrada":
            _anotar(r, "nao_encontrada", "A companhia não achou a reserva com este localizador e sobrenome. Confira já.", agora)
        else:
            _anotar(r, "ajuda" if c.status == "ajuda" else "erro",
                    "O site da companhia não deixou o robô consultar. Verifique à mão." if c.status == "ajuda"
                    else "O robô não conseguiu ler a reserva. Verifique à mão.", agora)
        resolvidos += 1
    db.flush()
    return resolvidos


def verificar_de_novo(db: Session, e: Emissao, sentido: str, usuario=None, agora: datetime | None = None) -> str:
    """Botão "Pedir ao robô": consulta a reserva agora, mesmo antes de o check-in abrir."""
    from . import bilhetes

    if e.status != "ativa":
        raise ErroMVO("Esta emissão foi cancelada.")
    if not bilhetes.tem_token(db):
        raise ErroMVO("O robô de reservas não está configurado (Configurações → Robô de reservas).")
    agora = agora or agora_local()
    situacao = pedir_ao_robo(db, linha(db, e, sentido, agora), agora, usuario)
    if situacao != "pedido":
        raise ErroMVO(linha(db, e, sentido, agora).registro.robo_msg or "Não deu para pedir ao robô.")
    return situacao
