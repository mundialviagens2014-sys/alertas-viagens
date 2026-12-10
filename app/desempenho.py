"""Medidor de desempenho: quanto tempo cada página leva no servidor, quantas consultas ao banco faz, quanto duram
as tarefas de fundo (Telegram, robô de milhas, avisos…), uso de processador e memória.

Fica só na memória do processo (zera a cada reinício). O resumo sai em /saude?detalhe=1 sem nenhum dado de cliente:
só o nome das rotas (com {id} no lugar dos números), tempos, contagens e o estado do servidor.
"""
import contextvars
import logging
import re
import threading
import time
from collections import deque
from pathlib import Path

log = logging.getLogger(__name__)

INICIO = time.time()
LENTO_MS = 3000  # página acima disso vai para o log
_pedidos: deque = deque(maxlen=600)  # (quando, método, rota, ms, consultas, status)
_tarefas: dict[str, dict] = {}
_inicio_tarefa: dict[str, float] = {}
_amostras_cpu: deque = deque(maxlen=120)  # (relógio, cpu do processo, segundos limitados pelo servidor)
_trava = threading.Lock()
_consultas: contextvars.ContextVar = contextvars.ContextVar("mvo_consultas", default=None)
_SEM_MEDIR = ("/static/", "/saude", "/sw.js", "/manifest.webmanifest", "/favicon")


def contar_consulta(*_args, **_kwargs) -> None:
    """Ligado no evento do banco (database.py): soma uma consulta ao pedido que está sendo atendido."""
    contador = _consultas.get()
    if contador is not None:
        contador[0] += 1


def _rota(scope) -> str:
    rota = scope.get("route")
    caminho = getattr(rota, "path", None) or scope.get("path", "")
    return re.sub(r"/\d+(?=/|$)", "/{id}", caminho)[:80]


class Medidor:
    """Middleware ASGI: mede o tempo de cada pedido (do começo até o fim da resposta)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("path", "").startswith(_SEM_MEDIR):
            return await self.app(scope, receive, send)
        inicio = time.perf_counter()
        contador = [0]
        marca = _consultas.set(contador)
        status = {"codigo": 0}

        async def enviar(mensagem):
            if mensagem["type"] == "http.response.start":
                status["codigo"] = mensagem.get("status", 0)
            await send(mensagem)

        try:
            await self.app(scope, receive, enviar)
        finally:
            _consultas.reset(marca)
            if scope.get("method") not in ("GET", "HEAD"):
                _depois_de_gravar()
            ms = (time.perf_counter() - inicio) * 1000
            rota = _rota(scope)
            with _trava:
                _pedidos.append((time.time(), scope.get("method", ""), rota, ms, contador[0], status["codigo"]))
            if ms > LENTO_MS:
                log.warning("Página lenta: %s %s levou %.0f ms (%s consultas)", scope.get("method"), rota, ms,
                            contador[0])
            amostrar()


def _depois_de_gravar() -> None:
    """Alguém gravou algo: os números do menu guardados por 30 segundos (web.py) são refeitos na próxima página."""
    try:
        from .web import esquecer_contadores

        esquecer_contadores()
    except Exception:  # noqa: BLE001 - nunca atrapalha a resposta
        pass


# ---------------------------------------------------------------- tarefas de fundo (APScheduler)

def ligar_no_agendador(agendador) -> None:
    from apscheduler.events import (EVENT_JOB_ERROR, EVENT_JOB_EXECUTED, EVENT_JOB_MAX_INSTANCES, EVENT_JOB_MISSED,
                                    EVENT_JOB_SUBMITTED)

    def ouvir(evento):
        agora = time.time()
        with _trava:
            t = _tarefas.setdefault(evento.job_id, {"vezes": 0, "ultima_ms": 0.0, "max_ms": 0.0, "soma_ms": 0.0,
                                                    "erros": 0, "puladas": 0, "ultima": 0.0})
            if evento.code == EVENT_JOB_SUBMITTED:
                _inicio_tarefa[evento.job_id] = agora
            elif evento.code in (EVENT_JOB_EXECUTED, EVENT_JOB_ERROR):
                ms = (agora - _inicio_tarefa.pop(evento.job_id, agora)) * 1000
                t["vezes"] += 1
                t["ultima_ms"], t["max_ms"] = ms, max(t["max_ms"], ms)
                t["soma_ms"] += ms
                t["ultima"] = agora
                if evento.code == EVENT_JOB_ERROR:
                    t["erros"] += 1
            else:  # ainda rodando a anterior, ou atrasou demais: sinal de servidor sobrecarregado
                t["puladas"] += 1

    agendador.add_listener(ouvir, EVENT_JOB_SUBMITTED | EVENT_JOB_EXECUTED | EVENT_JOB_ERROR | EVENT_JOB_MISSED
                           | EVENT_JOB_MAX_INSTANCES)


# ---------------------------------------------------------------- processador e memória

def _ler(caminho: str) -> str:
    try:
        return Path(caminho).read_text()
    except OSError:
        return ""


def _limitado_seg() -> float:
    """Segundos em que o servidor segurou o processo por ter passado da cota de processador (cgroup)."""
    for linha in _ler("/sys/fs/cgroup/cpu.stat").splitlines():  # cgroup v2
        if linha.startswith("throttled_usec"):
            return int(linha.split()[1]) / 1e6
    texto = _ler("/sys/fs/cgroup/cpu/cpu.stat")  # cgroup v1
    for linha in texto.splitlines():
        if linha.startswith("throttled_time"):
            return int(linha.split()[1]) / 1e9
    return 0.0


def amostrar() -> None:
    agora = time.monotonic()
    with _trava:
        if _amostras_cpu and agora - _amostras_cpu[-1][0] < 5:
            return
        _amostras_cpu.append((agora, time.process_time(), _limitado_seg()))


def _memoria() -> dict:
    rss = next((int(l.split()[1]) // 1024 for l in _ler("/proc/self/status").splitlines() if l.startswith("VmRSS")),
               None)
    limite = _ler("/sys/fs/cgroup/memory.max").strip() or _ler("/sys/fs/cgroup/memory/memory.limit_in_bytes").strip()
    usada = _ler("/sys/fs/cgroup/memory.current").strip() or _ler("/sys/fs/cgroup/memory/memory.usage_in_bytes").strip()
    mb = lambda v: int(v) // (1024 * 1024) if v.isdigit() and int(v) < 1 << 50 else None  # noqa: E731
    return {"processo_mb": rss, "servidor_mb": mb(usada), "limite_mb": mb(limite)}


def _cpu(janela: float) -> dict:
    amostrar()
    agora = time.monotonic()
    with _trava:
        antigas = [a for a in _amostras_cpu if agora - a[0] <= janela] or list(_amostras_cpu)[-1:]
        ultima = _amostras_cpu[-1] if _amostras_cpu else None
    if not ultima or not antigas or ultima[0] - antigas[0][0] < 1:
        return {}
    tempo = ultima[0] - antigas[0][0]
    return {"janela_s": round(tempo), "uso_pct": round(100 * (ultima[1] - antigas[0][1]) / tempo, 1),
            "segurado_pct": round(100 * (ultima[2] - antigas[0][2]) / tempo, 1)}


def _percentil(valores: list[float], p: float) -> int:
    if not valores:
        return 0
    ordem = sorted(valores)
    return round(ordem[min(len(ordem) - 1, int(p * len(ordem)))])


def resumo(minutos: int = 15) -> dict:
    """O que /saude?detalhe=1 mostra."""
    agora = time.time()
    with _trava:
        recentes = [p for p in _pedidos if agora - p[0] <= minutos * 60]
        tarefas = {k: dict(v) for k, v in _tarefas.items()}
    paginas = [p for p in recentes if p[1] == "GET"]
    por_rota: dict[str, list] = {}
    for p in paginas:
        por_rota.setdefault(p[2], []).append(p)
    rotas = sorted(({"rota": r, "vezes": len(ps), "mediana_ms": _percentil([p[3] for p in ps], .5),
                     "max_ms": round(max(p[3] for p in ps)), "consultas": round(sum(p[4] for p in ps) / len(ps))}
                    for r, ps in por_rota.items()), key=lambda x: -x["max_ms"])[:12]
    lentas = [{"rota": p[2], "ms": round(p[3]), "consultas": p[4], "ha_s": round(agora - p[0])}
              for p in sorted(paginas, key=lambda p: -p[3])[:8]]
    try:
        from .database import engine

        banco = engine.pool.status()
    except Exception:  # noqa: BLE001 - só informação
        banco = None
    return {
        "no_ar_ha_min": round((agora - INICIO) / 60, 1),
        "memoria": _memoria(),
        "cpu_1min": _cpu(60), "cpu_10min": _cpu(600),
        "paginas": {"minutos": minutos, "quantidade": len(paginas),
                    "mediana_ms": _percentil([p[3] for p in paginas], .5),
                    "p90_ms": _percentil([p[3] for p in paginas], .9)},
        "rotas_mais_lentas": rotas, "pedidos_mais_lentos": lentas,
        "tarefas": {k: {"vezes": v["vezes"], "ultima_ms": round(v["ultima_ms"]), "max_ms": round(v["max_ms"]),
                        "media_ms": round(v["soma_ms"] / v["vezes"]) if v["vezes"] else 0, "erros": v["erros"],
                        "puladas": v["puladas"], "ha_s": round(agora - v["ultima"]) if v["ultima"] else None}
                    for k, v in sorted(tarefas.items())},
        "banco": banco,
    }
