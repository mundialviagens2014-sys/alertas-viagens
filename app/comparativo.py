"""Comparativo com a companhia (Manager → Buscar voos): "X% mais barato comprando na Mundial Viagens".

O Voe Milhas não informa o preço em dinheiro da companhia. Ele vem do Google Flights (SerpApi, a mesma chave e o
mesmo teto de buscas do mês dos Alertas): uma busca por sentido, para 1 adulto, e o menor preço de cada companhia.
A resposta fica guardada (HORAS_GUARDADA): repetir a busca ou recarregar a página não gasta de novo.
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta, timezone

import httpx
from sqlalchemy import delete
from sqlalchemy.orm import Session

from .collectors import google_flights as gf
from .config import settings
from .models import EstadoColetor
from .servicos import gravar_estado, ler_estado

log = logging.getLogger(__name__)

HORAS_GUARDADA = 6
PREFIXO = "comparativo:"
# como o Google Flights escreve a companhia → o programa no Voe Milhas
NOMES = (("gol", "Smiles"), ("latam", "Latam"), ("azul", "Azul"), ("tap", "TAP"), ("american", "AA"))
CLASSES = {"economy": "1", "business": "3"}


def _agora() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _novo_cliente() -> httpx.Client:
    return httpx.Client()


def _programa(companhia: str | None) -> str | None:
    nome = (companhia or "").lower()
    return next((prog for trecho, prog in NOMES if trecho in nome), None)


def precos_da_resposta(resposta: dict) -> dict[str, float]:
    """O menor preço de cada companhia na resposta do Google Flights. Só entram os voos em que todos os trechos são
    da mesma companhia (voo de duas companhias não é "o preço da companhia")."""
    menores: dict[str, float] = {}
    for voo in (resposta.get("best_flights") or []) + (resposta.get("other_flights") or []):
        preco = voo.get("price") if isinstance(voo, dict) else None
        if not isinstance(preco, (int, float)) or isinstance(preco, bool) or preco <= 0:
            continue
        programas = {_programa(t.get("airline")) for t in voo.get("flights") or [] if isinstance(t, dict)}
        if len(programas) != 1 or None in programas:
            continue
        prog = programas.pop()
        if prog not in menores or preco < menores[prog]:
            menores[prog] = round(float(preco), 2)
    return menores


def _chave(origem: str, destino: str, dia: date, cabine: str) -> str:
    return f"{PREFIXO}{dia.isoformat()}:{origem.upper()}:{destino.upper()}:{cabine}"


def guardado(db: Session, origem: str, destino: str, dia: date, cabine: str = "economy",
             agora: datetime | None = None) -> dict[str, float] | None:
    """Os preços guardados para este trecho e dia (None: não há, ou já passou do prazo)."""
    texto = ler_estado(db, _chave(origem, destino, dia, cabine))
    if not texto:
        return None
    try:
        dados = json.loads(texto)
        quando = datetime.fromisoformat(dados["em"])
        precos = {str(k): float(v) for k, v in dados["precos"].items()}
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    if (agora or _agora()) - quando > timedelta(hours=HORAS_GUARDADA):
        return None
    return precos


def _limpar_antigos(db: Session, hoje: date) -> None:
    """As chaves começam pela data do voo: as de voos que já passaram não servem mais."""
    db.execute(delete(EstadoColetor).where(EstadoColetor.chave.like(PREFIXO + "%"),
                                           EstadoColetor.chave < PREFIXO + hoje.isoformat()))


def consultar(db: Session, origem: str, destino: str, dia: date, cabine: str = "economy", forcar: bool = False,
              cliente_http: httpx.Client | None = None, hoje: date | None = None) -> dict:
    """{"estado": "ok" | "desligado" | "sem_cota" | "erro", "precos": {programa: R$ por pessoa}, "guardado": bool}.
    Gasta uma busca do Google Flights (conta no teto do mês) só quando não há resposta guardada."""
    hoje = hoje or date.today()
    origem, destino = (origem or "").strip().upper(), (destino or "").strip().upper()
    cabine = cabine if cabine in CLASSES else "economy"
    if not origem or not destino or dia < hoje:
        return {"estado": "erro", "precos": {}, "guardado": False}
    if not forcar:
        precos = guardado(db, origem, destino, dia, cabine)
        if precos is not None:
            return {"estado": "ok", "precos": precos, "guardado": True}
    if not settings.serpapi_key:
        return {"estado": "desligado", "precos": {}, "guardado": False}
    if gf.orcamento(db, hoje)["restantes_mes"] <= 0:
        return {"estado": "sem_cota", "precos": {}, "guardado": False}
    params = {"engine": "google_flights", "api_key": settings.serpapi_key, "departure_id": gf._ids_aeroporto(origem),
              "arrival_id": gf._ids_aeroporto(destino), "outbound_date": dia.isoformat(), "type": "2", "adults": "1",
              "travel_class": CLASSES[cabine], "currency": "BRL", "hl": "pt-BR", "gl": "br"}
    proprio = cliente_http is None
    cliente_http = cliente_http or _novo_cliente()
    try:
        r = cliente_http.get(gf.URL, params=params, timeout=60)
        r.raise_for_status()
        resposta = r.json()
    except (httpx.HTTPError, ValueError) as e:
        log.warning("comparativo: o Google Flights não respondeu (%s → %s, %s): %s", origem, destino, dia,
                    type(e).__name__)   # sem a mensagem: ela traz o endereço com a chave
        return {"estado": "erro", "precos": {}, "guardado": False}
    finally:
        if proprio:
            cliente_http.close()
    gf._contar(db, hoje)
    precos = precos_da_resposta(resposta if isinstance(resposta, dict) else {})
    _limpar_antigos(db, hoje)
    gravar_estado(db, _chave(origem, destino, dia, cabine),
                  json.dumps({"em": _agora().isoformat(), "precos": precos}))
    return {"estado": "ok", "precos": precos, "guardado": False}


# ---------------------------------------------------------------- na Fila de envio: a promoção que veio da busca

def da_promocao(db: Session, promo) -> dict | None:
    """O comparativo de uma promoção que veio da busca de voos em milhas: {"cia": R$ na companhia, "pct": quanto a
    promoção está mais barata (negativo: a companhia está mais barata)}. O preço da companhia é o que estava guardado
    quando a promoção apareceu na Fila pela primeira vez (fica anotado: não muda nem gasta busca depois)."""
    from . import voemilhas as vm

    if promo is None or promo.fonte != "voemilhas" or not promo.preco or not (promo.link_fonte or "").startswith("/voos?"):
        return None
    chave = f"cmp-promo:{promo.id}"
    cia = None
    try:
        cia = float(ler_estado(db, chave) or 0) or None
    except ValueError:
        pass
    if cia is None:
        from urllib.parse import parse_qs

        ids = parse_qs(promo.link_fonte.split("?", 1)[1])
        prog = next((api for api in vm.PROGRAMAS if vm.programa_do_mvo(db, api) == promo.programa), None)
        if prog is None:
            return None
        total = 0.0
        for sentido in ("ida", "volta"):
            buscas = vm.buscas_da_lista(db, (ids.get(sentido) or [""])[0])
            if not buscas:
                if sentido == "ida":
                    return None
                continue
            p = vm.parametros_de(buscas[0])
            try:
                dia = date.fromisoformat(str(p.get("departureDate") or ""))
            except ValueError:
                return None
            precos = guardado(db, str(p.get("origin") or ""), str(p.get("destination") or ""), dia,
                              str(p.get("cabin") or "economy")) or {}
            if prog not in precos:
                return None
            total += precos[prog]
        cia = round(total, 2)
        gravar_estado(db, chave, str(cia))
    return {"cia": cia, "pct": round((cia - promo.preco) / cia * 100, 2)} if cia > 0 else None
