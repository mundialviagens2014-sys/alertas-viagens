"""Dias úteis para os prazos de pagamento: o vencimento nunca cai em sábado, domingo ou feriado — vai para o
próximo dia útil (regra do dono, 13/12/2026). Feriados nacionais e os dias em que os bancos não funcionam
(Carnaval, Sexta-feira Santa, Corpus Christi)."""
from __future__ import annotations

from datetime import date, timedelta
from functools import lru_cache

FIXOS = ((1, 1), (4, 21), (5, 1), (9, 7), (10, 12), (11, 2), (11, 15), (11, 20), (12, 25))


def pascoa(ano: int) -> date:
    a, b, c = ano % 19, ano // 100, ano % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    mes, dia = divmod(h + l - 7 * m + 114, 31)
    return date(ano, mes, dia + 1)


@lru_cache(maxsize=64)
def feriados(ano: int) -> frozenset[date]:
    p = pascoa(ano)
    moveis = {p - timedelta(days=48), p - timedelta(days=47), p - timedelta(days=2), p + timedelta(days=60)}
    return frozenset({date(ano, m, d) for m, d in FIXOS} | moveis)


def dia_util(d: date) -> bool:
    return d.weekday() < 5 and d not in feriados(d.year)


def proximo_dia_util(d: date) -> date:
    """O próprio dia, se for útil; senão o próximo dia útil."""
    while not dia_util(d):
        d += timedelta(days=1)
    return d


def somar_dias_uteis(d: date, n: int) -> date:
    while n > 0:
        d += timedelta(days=1)
        if dia_util(d):
            n -= 1
    return d


def somar_dias_corridos(d: date, n: int) -> date:
    """n dias corridos; se cair em fim de semana ou feriado, vai para o próximo dia útil."""
    return proximo_dia_util(d + timedelta(days=n))
