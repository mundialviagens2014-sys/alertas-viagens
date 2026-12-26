"""Sugestão de preço B2B na Disponibilidade (26/12/2026): mínimo, médio e ideal por milheiro, para o emissor saber por
quanto oferecer as milhas às agências parceiras. Cada faixa é uma porcentagem EM CIMA do custo médio do milheiro do
programa (custo R$ 20,00 e 10% = R$ 22,00). As porcentagens valem para todas as agências e são só orientação: não
mexem na Lista de preços. Há uma regra geral e, se o gestor quiser, uma regra própria por programa."""
from __future__ import annotations

import json

from sqlalchemy.orm import Session

from ..servicos import gravar_estado, ler_estado
from .contas import ErroMVO

CHAVE = "b2b:faixas"
NOMES = ("mínimo", "médio", "ideal")
MAXIMO = 300.0


def _trio(valor) -> tuple[float, float, float] | None:
    if not isinstance(valor, (list, tuple)) or len(valor) != 3:
        return None
    try:
        trio = tuple(round(float(x), 2) for x in valor)
    except (TypeError, ValueError):
        return None
    return trio if 0 <= trio[0] <= trio[1] <= trio[2] <= MAXIMO else None


def regras(db: Session) -> dict:
    """{"geral": (10.0, 20.0, 30.0) ou None, "programas": {"Smiles": (8.0, 15.0, 22.0)}}."""
    try:
        salvo = json.loads(ler_estado(db, CHAVE) or "{}")
    except ValueError:
        salvo = {}
    salvo = salvo if isinstance(salvo, dict) else {}
    programas = salvo.get("programas") if isinstance(salvo.get("programas"), dict) else {}
    return {"geral": _trio(salvo.get("geral")),
            "programas": {nome: t for nome, v in programas.items() if (t := _trio(v))}}


def conferir(valores, onde: str) -> tuple[float, float, float] | None:
    """As três porcentagens de um quadro do formulário. Tudo vazio = sem regra. Uma só preenchida, negativa ou fora
    de ordem: erro que diz o que arrumar."""
    if all(v is None for v in valores):
        return None
    if any(v is None for v in valores):
        raise ErroMVO(f"{onde}: preencha as três porcentagens (mínimo, médio e ideal), ou deixe as três em branco.")
    if min(valores) < 0 or max(valores) > MAXIMO:
        raise ErroMVO(f"{onde}: as porcentagens vão de 0 a {MAXIMO:.0f}.")
    if not valores[0] <= valores[1] <= valores[2]:
        raise ErroMVO(f"{onde}: o mínimo não pode passar do médio, nem o médio do ideal.")
    return tuple(round(float(v), 2) for v in valores)


def gravar(db: Session, geral, programas: dict) -> dict:
    """`geral` e cada valor de `programas`: três números (ou None). Programa sem números volta a seguir a geral."""
    novo = {"geral": conferir(geral, "Regra geral"),
            "programas": {nome: t for nome, v in programas.items() if (t := conferir(v, nome))}}
    gravar_estado(db, CHAVE, json.dumps(novo, ensure_ascii=False))
    return regras(db)


def sugestoes(db: Session, resumo) -> dict[str, tuple[float, float, float]]:
    """Para cada programa do resumo da Disponibilidade com custo médio: (mínimo, médio, ideal) em R$ por milheiro."""
    r = regras(db)
    saida = {}
    for linha in resumo:
        programa, custo = linha.get("programa"), linha.get("custo_medio")
        pct = r["programas"].get(programa) or r["geral"]
        if pct and custo and custo > 0:
            saida[programa] = tuple(round(custo * (1 + p / 100), 2) for p in pct)
    return saida
