"""Os blocos de uma página na ordem de cada conta (Organizar blocos).

Cada página organizável lista os blocos dela (id e título). A escolha da conta fica em `usuarios.blocos` (JSON):
    {"venda_milhas": {"ordem": ["grupos", "interessados", ...], "ocultos": ["respostas"], "metade": ["precos"]}}
"metade": o bloco ocupa meia largura (dois blocos de metade seguidos ficam lado a lado no computador; no celular,
todo bloco ocupa a largura inteira).
Bloco que não está na ordem guardada (novo numa versão do MVO) entra no lugar de sempre; id desconhecido é
ignorado. Esconder só tira o bloco da tela daquela conta: não muda permissão nem o que o sistema faz.
"""
import json

PAGINAS: dict[str, tuple[tuple[str, str], ...]] = {
    "fila": (
        ("buscas", "Buscar"),
        ("numeros", "Números e última leitura"),
        ("lista", "Promoções para enviar"),
    ),
    "venda_milhas": (
        ("interessados", "Querem comprar"),
        ("precos", "Preços de venda"),
        ("robo", "Robô"),
        ("grupos", "Grupos de compradores"),
        ("respostas", "Pedidos que o robô viu"),
    ),
}


def _escolhas(usuario) -> dict:
    try:
        dados = json.loads(getattr(usuario, "blocos", None) or "{}")
    except ValueError:
        return {}
    return dados if isinstance(dados, dict) else {}


def da_pagina(usuario, pagina: str) -> list[dict]:
    """Os blocos da página na ordem da conta: [{"id", "titulo", "oculto"}]."""
    padrao = PAGINAS.get(pagina, ())
    titulos = dict(padrao)
    escolha = _escolhas(usuario).get(pagina) or {}
    ordem = [b for b in dict.fromkeys(escolha.get("ordem") or []) if b in titulos]
    ordem += [b for b, _ in padrao if b not in ordem]
    ocultos = set(escolha.get("ocultos") or [])
    metade = set(escolha.get("metade") or [])
    return [{"id": b, "titulo": titulos[b], "oculto": b in ocultos, "metade": b in metade} for b in ordem]


def personalizada(usuario, pagina: str) -> bool:
    return pagina in _escolhas(usuario)


def guardar(usuario, pagina: str, ordem: list[str], ocultos: list[str], metade: list[str] | None = None) -> None:
    if pagina not in PAGINAS:
        raise ValueError("Esta página não tem blocos para organizar.")
    validos = {b for b, _ in PAGINAS[pagina]}
    ordem = [b for b in dict.fromkeys(ordem) if b in validos]
    ocultos = [b for b in dict.fromkeys(ocultos) if b in validos]
    if len(ocultos) == len(validos):
        raise ValueError("Deixe pelo menos um bloco aparecendo.")
    dados = _escolhas(usuario)
    metade = [b for b in dict.fromkeys(metade or []) if b in validos]
    dados[pagina] = {"ordem": ordem, "ocultos": ocultos, "metade": metade}
    usuario.blocos = json.dumps(dados, ensure_ascii=False)


def restaurar(usuario, pagina: str) -> None:
    dados = _escolhas(usuario)
    dados.pop(pagina, None)
    usuario.blocos = json.dumps(dados, ensure_ascii=False) if dados else None
