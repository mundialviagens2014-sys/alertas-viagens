"""Aparência de cada conta: a cor do MVO e o tamanho da letra (o claro/escuro continua no rodapé do menu, por aparelho).

Fica em `usuarios.aparencia` (JSON): {"cor": "verde", "letra": "maior"}. Vazio = o de sempre (azul, letra normal).
A página nasce com data-cor e data-letra no <html> (base.html) e o estilo faz o resto (estilo.css, "Aparência").
"""
import json

CORES = {   # id: (nome, cor da amostra no claro, cor do fundo da barra lateral)
    "azul": ("Azul (de sempre)", "#1b468f", "#0b1f4b"),
    "verde": ("Verde-mar", "#0f6b5a", "#0b3b33"),
    "roxo": ("Roxo", "#5b3fa8", "#241a4f"),
    "vinho": ("Vinho", "#8f1d3f", "#3d0c1c"),
    "laranja": ("Laranja", "#b8501a", "#3a1d0c"),
    "grafite": ("Grafite", "#2f3a4c", "#161b24"),
}
LETRAS = {"menor": "Menor", "normal": "Normal", "maior": "Maior", "grande": "Bem maior"}


def da_conta(usuario) -> dict:
    """{"cor", "letra"} desta conta, sempre com valores válidos."""
    try:
        dados = json.loads(getattr(usuario, "aparencia", None) or "{}")
    except ValueError:
        dados = {}
    if not isinstance(dados, dict):
        dados = {}
    cor = dados.get("cor") if dados.get("cor") in CORES else "azul"
    letra = dados.get("letra") if dados.get("letra") in LETRAS else "normal"
    return {"cor": cor, "letra": letra}


def guardar(usuario, cor: str, letra: str) -> None:
    if cor not in CORES or letra not in LETRAS:
        raise ValueError("Escolha uma cor e um tamanho da lista.")
    usuario.aparencia = None if (cor, letra) == ("azul", "normal") else json.dumps({"cor": cor, "letra": letra})
