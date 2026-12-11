"""Milhas e pontos digitados: um padrão só, em mil (11/12/2026).

Em todo campo de milhas do MVO se escreve em mil:

    100 = 100.000 · 24,5 = 24.500 · 267,008 = 267.008 · 0,843 = 843

Quem ainda escreve o número inteiro não erra: com o ponto do milhar (24.000) ou de 10.000 para cima (24000, 267008)
o número já é o completo. "100k", "1,5kk" e "100 mil" também valem.

A tela faz a mesma conta em static/mil.js: as duas são escritas do mesmo jeito (só com inteiros, sem ponto
flutuante) e conferidas juntas em tests/test_mil.py. Mudou uma, mude a outra.
"""
import re
import unicodedata

COMPLETO_A_PARTIR_DE = 10_000  # inteiro sem vírgula deste tamanho para cima já é o número de pontos (24000 = 24.000)
MAXIMO = 2_000_000_000  # cabe na coluna de inteiros do banco
EXEMPLO = "24,5"  # o exemplo que as telas mostram embaixo do campo: "em mil: 24,5 = 24.500 pontos"

_MULTIPLICADOR = {"k": 1_000, "mil": 1_000, "kk": 1_000_000, "mi": 1_000_000, "m": 1_000_000,
                  "milhao": 1_000_000, "milhoes": 1_000_000}
_COM_LETRAS = re.compile(r"([\d.,]+)(milhoes|milhao|kk|k|mil|mi|m)")
_MILHAR = re.compile(r"\d{1,3}(?:\.\d{3})+")  # 24.000 · 1.500.000
_MILHAR_E_VIRGULA = re.compile(r"(\d{1,3}(?:\.\d{3})+),(\d+)")  # 24.000,00 · 1.234,5
_INTEIRO = re.compile(r"\d+")
_DECIMAL = re.compile(r"(\d*)[.,](\d+)")


def _limpo(texto) -> str:
    """Sem acento, sem espaço, em minúsculas e sem a vírgula solta do fim ("24," enquanto a pessoa digita)."""
    sem_acento = "".join(c for c in unicodedata.normalize("NFD", str(texto)) if unicodedata.category(c) != "Mn")
    return re.sub(r"[.,]+$", "", re.sub(r"\s", "", sem_acento.lower()))


def _partes(texto: str) -> tuple[str, str, bool] | None:
    """(parte inteira, casas depois da vírgula, veio com o ponto do milhar) ou None se não é um número."""
    if _MILHAR.fullmatch(texto):
        return texto.replace(".", ""), "", True
    achou = _MILHAR_E_VIRGULA.fullmatch(texto)
    if achou:
        return achou.group(1).replace(".", ""), achou.group(2), True
    if _INTEIRO.fullmatch(texto):
        return texto, "", False
    achou = _DECIMAL.fullmatch(texto)
    if achou:
        return achou.group(1) or "0", achou.group(2), False
    return None


def _vezes(inteiro: str, casas: str, zeros: int) -> int:
    """O número vezes 1.000 (zeros = 3) ou 1.000.000 (zeros = 6), arredondando a casa que sobra (5 para cima)."""
    usadas, sobra = (casas + "0" * zeros)[:zeros], casas[zeros:]
    return int(inteiro) * 10 ** zeros + int(usadas) + (1 if sobra and sobra[0] >= "5" else 0)


def ler_mil(texto) -> int | None:
    """O que foi escrito num campo de milhas → pontos. Vazio ou sem sentido → None.

    Um número (int ou float) que já vem do sistema passa direto: já são os pontos."""
    if isinstance(texto, bool) or texto is None:
        return None
    if isinstance(texto, (int, float)):
        return int(round(texto))
    limpo = _limpo(texto)
    if not limpo:
        return None
    com_letras = _COM_LETRAS.fullmatch(limpo)
    partes = _partes(com_letras.group(1) if com_letras else limpo)
    if partes is None or len(partes[0]) > 12:
        return None
    inteiro, casas, com_milhar = partes
    if com_letras:  # 100k · 1,5kk · 100 mil
        pontos = _vezes(inteiro, casas, 6 if _MULTIPLICADOR[com_letras.group(2)] == 1_000_000 else 3)
    elif com_milhar and not casas.strip("0"):  # 24.000 · 1.500.000 · 24.000,00: o número completo
        pontos = int(inteiro)
    elif not casas:  # 100 = 100.000; de 10.000 para cima já é o número completo
        pontos = int(inteiro) if int(inteiro) >= COMPLETO_A_PARTIR_DE else int(inteiro) * 1000
    else:  # 24,5 · 267,008 · 0,843
        pontos = _vezes(inteiro, casas, 3)
    return pontos if pontos <= MAXIMO else None


def em_mil(pontos) -> str:
    """Os pontos do jeito que se escreve no campo: 100000 → '100' · 24500 → '24,5' · 267008 → '267,008' ·
    843 → '0,843'. Sem ponto de milhar (1500000 → '1500'), para o campo ler de volta o mesmo número."""
    if pontos is None or pontos == "" or isinstance(pontos, bool):
        return ""
    n = int(pontos)
    inteiro, resto = divmod(abs(n), 1000)
    texto = str(inteiro)
    if resto:
        texto += "," + f"{resto:03d}".rstrip("0")
    elif inteiro >= COMPLETO_A_PARTIR_DE:
        texto += ",0"  # 12.000.000: sem a vírgula, "12000" seria lido como o número completo
    return ("-" if n < 0 else "") + texto


def campo_mil(valor) -> str:
    """O valor que preenche o campo: os pontos do sistema (int) ou o que a pessoa escreveu, já arrumado em mil.
    O que não deu para entender volta como foi escrito, para a pessoa corrigir."""
    if valor is None or valor == "" or isinstance(valor, bool):
        return ""
    pontos = ler_mil(valor)
    return em_mil(pontos) if pontos is not None else str(valor).strip()


def pontos_por_extenso(pontos: int, unidade: str = "pontos") -> str:
    """'24.500 pontos' · '1 ponto' · '10.000 milhas'."""
    nome = unidade[:-1] if abs(pontos) == 1 and unidade.endswith("s") else unidade
    return f"{pontos:,}".replace(",", ".") + " " + nome


def eco_mil(valor, unidade: str = "pontos") -> str:
    """O número completo que aparece embaixo do campo para conferir: '= 24.500 pontos'. Vazio se não há número."""
    pontos = ler_mil(valor)
    return "= " + pontos_por_extenso(pontos, unidade) if pontos is not None else ""


def dica_mil(unidade: str = "pontos", exemplo: str = EXEMPLO) -> str:
    """O lembrete do campo vazio: 'em mil: 24,5 = 24.500 pontos'."""
    return f"em mil: {exemplo} = {pontos_por_extenso(ler_mil(exemplo) or 0, unidade)}"
