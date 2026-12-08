"""O que roda sozinho a cada poucos minutos (agendador do site): posts agendados, o automático nos horários de
Configurações → Instagram, fotos dos destinos novos e a renovação semanal do token."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import PostInstagram
from . import api, fotos
from .conf import configuracao, conectada, formatos, horarios
from .posts import (automaticos_hoje, criar_post, proxima_para_o_automatico, proximo_modelo, recentes,
                    ultimo_automatico)

log = logging.getLogger(__name__)
INTERVALO_MINIMO = timedelta(minutes=50)  # depois de um tempo fora do ar, os horários perdidos não saem de uma vez


def publicar_agendados(db: Session, site: str, agora: datetime, cliente_http: httpx.Client | None = None) -> tuple[int, int]:
    ok = falhas = 0
    for post in db.scalars(select(PostInstagram).where(PostInstagram.status == "agendado",
                                                       PostInstagram.agendado_para <= agora)).all():
        try:
            api.publicar(db, post, site, cliente_http)
            ok += 1
        except api.FalhaInstagram as e:
            log.warning("Instagram: post agendado %s falhou: %s", post.id, e)
            falhas += 1
        db.commit()
    return ok, falhas


def vez_do_automatico(db: Session, conf: dict, agora: datetime) -> bool:
    """Já passou mais um horário do dia do que os posts automáticos de hoje (até o máximo por dia)?"""
    if conf.get("automatico") != "1":
        return False
    passados = [h for h in horarios(conf.get("horarios", "")) if h <= agora.strftime("%H:%M")]
    try:
        maximo = int(conf.get("max_por_dia") or 3)
    except ValueError:
        maximo = 3
    if automaticos_hoje(db, agora) >= min(len(passados), maximo):
        return False
    ultimo = ultimo_automatico(db)
    return not ultimo or agora - ultimo >= INTERVALO_MINIMO


def aquecer_fotos(db: Session, conf: dict, limite: int = 4, cliente_http: httpx.Client | None = None) -> int:
    """Busca no banco de fotos a foto dos destinos das promoções novas (poucos por vez), para as listas já saírem com
    foto."""
    if not fotos.servico(conf)[0]:
        return 0
    feitas, vistas = 0, set()
    for p in recentes(db, conf, dias=2, limite=30):
        chave = fotos.chave_e_nome(p)[0]
        if not chave or chave in vistas or fotos.escolhida(db, chave):
            continue
        vistas.add(chave)
        if fotos.foto_da_promocao(db, p, conf, cliente_http=cliente_http):
            feitas += 1
            db.commit()
        if len(vistas) >= limite:
            break
    return feitas


def rodar(db: Session, site: str, agora: datetime | None = None, cliente_http: httpx.Client | None = None) -> dict:
    agora = agora or datetime.now()
    conf = configuracao(db)
    resumo = {"publicados": 0, "falhas": 0, "criados": 0, "fotos": 0}
    try:
        resumo["fotos"] = aquecer_fotos(db, conf, cliente_http=cliente_http)
    except Exception:  # foto é enfeite: nunca para o resto
        log.exception("Instagram: falha ao buscar fotos dos destinos")
        db.rollback()
    if not conectada(conf):
        return resumo
    if api.renovar_token(db, cliente_http, agora=agora):
        db.commit()
        conf = configuracao(db)
    ok, falhas = publicar_agendados(db, site, agora, cliente_http)
    resumo["publicados"] += ok
    resumo["falhas"] += falhas
    if not vez_do_automatico(db, conf, agora):
        return resumo
    p = proxima_para_o_automatico(db, conf, agora)
    if p is None:
        return resumo
    aprovar = conf.get("aprovar") == "1"
    modelo = proximo_modelo(db, conf)
    for formato in formatos(conf):
        post = criar_post(db, p, modelo, formato, "automático", conf, status="pronto" if aprovar else "publicando",
                          automatico=True)
        resumo["criados"] += 1
        db.commit()
        if aprovar:
            continue
        try:
            api.publicar(db, post, site, cliente_http)
            resumo["publicados"] += 1
        except api.FalhaInstagram as e:
            log.warning("Instagram: post automático %s falhou: %s", post.id, e)
            resumo["falhas"] += 1
        db.commit()
    return resumo
