"""Configuração do Instagram (Configurações → Instagram): a conta conectada, a chave do banco de fotos (Pixabay ou
Pexels), o automático e a legenda. Fica no estado do sistema, como a do WhatsApp; o token e as chaves ficam cifrados."""
from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import aeroportos, cripto
from ..models import EstadoColetor
from ..servicos import gravar_estado
from .artes import FORMATOS, MODELOS

PREFIXO = "instagram:"
CIFRADOS = ("token", "pexels", "pixabay", "unsplash")
CAMPOS = ("token", "api", "usuario_id", "usuario", "token_renovado_em", "pexels", "pixabay", "unsplash", "wikimedia",
          "openverse", "usar_pixabay", "usar_pexels", "usar_unsplash", "automatico", "aprovar",
          "horarios", "max_por_dia", "formatos", "modelos", "legenda", "hashtags", "chamada", "creditar_foto", "tipos",
          "proximo_modelo", "origens", "regioes", "so_reais", "viagem")
LEGENDA_PADRAO = (
    "✈️ {trecho}\n"
    "💰 {valor} {tipo_viagem}\n"
    "📅 {datas}\n"
    "🛫 {companhia}\n"
    "{resumo}\n"
    "\n"
    "📲 {chamada}: {contato}\n"
    "⚠️ Valores sujeitos a alteração e à disponibilidade.\n"
    "\n"
    "{hashtags} {hashtag_destino}\n"
    "{credito}"
)
PADROES = {
    "automatico": "0", "aprovar": "1", "horarios": "09:00, 13:00, 19:00", "max_por_dia": "3", "formatos": "feed",
    "modelos": ",".join(MODELOS), "legenda": LEGENDA_PADRAO, "chamada": "Reserve pelo WhatsApp",
    "hashtags": "#promocao #passagensaereas #viagem #ferias #mundialviagens", "creditar_foto": "1",
    "tipos": "passagem,pacote,hotel,cruzeiro",
    # 18/12: cada banco de fotos com chave tem um liga/desliga; com a chave guardada, nasce ligado (como era antes)
    "usar_pixabay": "1", "usar_pexels": "1", "usar_unsplash": "1",
    # quais promoções: de qualquer cidade, para qualquer destino, com o preço em reais
    "origens": "", "regioes": ",".join(aeroportos.REGIOES), "so_reais": "1", "viagem": "todas",
}
# Passagens por tipo de viagem: todas; só as que dizem "ida e volta"; ou todas menos as de "somente ida" (entram
# também as que não dizem o tipo). Pacote, hotel e cruzeiro não têm tipo de viagem: o filtro não mexe neles.
VIAGENS = {"todas": "Ida e volta e somente ida", "ida_volta": "Só ida e volta",
           "sem_so_ida": "Ida e volta e as que não dizem o tipo"}
VARIAVEIS_LEGENDA = {
    "trecho": "Fortaleza → Lisboa, ou o nome da oferta", "destino": "a cidade ou o lugar", "origem": "a cidade de saída",
    "valor": "R$ 2.389, 12x de R$ 389,90 ou 24.000 milhas", "tipo_viagem": "(ida e volta) ou (somente ida)",
    "datas": "as datas", "companhia": "companhia ou operadora", "resumo": "o que inclui (pacotes)",
    "chamada": "o texto da chamada", "contato": "o WhatsApp da agência", "perfil": "o @ da conta",
    "agencia": "o nome da agência", "hashtags": "as hashtags fixas", "hashtag_destino": "#lisboa (do destino)",
    "credito": "o crédito da foto (fotógrafo e banco de fotos)",
}


def configuracao(db: Session) -> dict[str, str]:
    guardado = dict(db.execute(
        select(EstadoColetor.chave, EstadoColetor.valor).where(EstadoColetor.chave.in_([PREFIXO + c for c in CAMPOS]))
    ).all())
    conf = {}
    for campo in CAMPOS:
        valor = guardado.get(PREFIXO + campo) or ""
        if campo in CIFRADOS and valor:
            try:
                valor = cripto.decifrar(valor)
            except cripto.SenhaIlegivel:
                valor = ""
        conf[campo] = valor or PADROES.get(campo, "")
    return conf


def gravar(db: Session, campo: str, valor: str) -> None:
    if campo in CIFRADOS:
        valor = cripto.cifrar(valor) or "" if valor else ""
    gravar_estado(db, PREFIXO + campo, valor)


def salvar(db: Session, dados: dict[str, str]) -> None:
    """Grava o que veio da tela. Token e chaves em branco: fica o que já estava (nunca são mostrados)."""
    for campo, valor in dados.items():
        if campo not in CAMPOS:
            continue
        valor = (valor or "").strip()
        if campo in CIFRADOS and not valor:
            continue
        if campo == "horarios":
            valor = ", ".join(horarios(valor)) or PADROES["horarios"]
        elif campo == "max_por_dia":
            valor = str(min(25, max(1, _inteiro(valor, 3))))
        elif campo == "formatos":
            valor = valor if valor in ("feed", "story", "feed,story") else "feed"
        elif campo == "modelos":
            escolhidos = [m for m in re.split(r"[,\s]+", valor) if m in MODELOS]
            valor = ",".join(escolhidos) or PADROES["modelos"]
        elif campo == "legenda":
            valor = valor.replace("\r\n", "\n") or LEGENDA_PADRAO
        elif campo == "origens":
            valor = ",".join(_cidades(valor))
        elif campo == "regioes":
            escolhidas = set(re.split(r"[,\s]+", valor))
            valor = ",".join(r for r in aeroportos.REGIOES if r in escolhidas) or PADROES["regioes"]
        elif campo in ("wikimedia", "openverse", "usar_pixabay", "usar_pexels", "usar_unsplash"):
            valor = "1" if valor == "1" else "0"
        elif campo == "so_reais":
            valor = "0" if valor == "0" else "1"
        elif campo == "viagem":
            valor = valor if valor in VIAGENS else "todas"
        gravar(db, campo, valor)


def _inteiro(valor: str, padrao: int) -> int:
    try:
        return int(str(valor).strip())
    except ValueError:
        return padrao


def horarios(texto: str) -> list[str]:
    """"9h, 13:30 e 19" → ["09:00", "13:30", "19:00"] (em ordem, sem repetir)."""
    achados = set()
    for h, mnt in re.findall(r"(\d{1,2})\s*(?:[:h]\s*(\d{2}))?", texto or ""):
        hora, minuto = int(h), int(mnt or 0)
        if hora < 24 and minuto < 60:
            achados.add(f"{hora:02d}:{minuto:02d}")
    return sorted(achados)


def conectada(conf: dict) -> bool:
    return bool(conf.get("token") and conf.get("usuario_id"))


def automatico_ligado(conf: dict) -> bool:
    return conectada(conf) and conf.get("automatico") == "1"


def formatos(conf: dict) -> list[str]:
    return [f for f in (conf.get("formatos") or "feed").split(",") if f in FORMATOS] or ["feed"]


def modelos(conf: dict) -> list[str]:
    return [m for m in (conf.get("modelos") or "").split(",") if m in MODELOS] or list(MODELOS)


def tipos(conf: dict) -> list[str]:
    return [t for t in (conf.get("tipos") or "").split(",") if t] or ["passagem"]


def _cidades(texto: str) -> list[str]:
    """'FOR, SSA, GRU' → ['FOR', 'SSA', 'SAO']: o código da cidade (GRU e CGH são São Paulo), sem repetir."""
    cidades = []
    for codigo in re.split(r"[,\s]+", (texto or "").upper()):
        if codigo in aeroportos.AEROPORTOS and aeroportos.grupo(codigo) not in cidades:
            cidades.append(aeroportos.grupo(codigo))
    return cidades


def origens(conf: dict) -> list[str]:
    """As cidades de saída escolhidas (vazio: qualquer cidade)."""
    return _cidades(conf.get("origens") or "")


def regioes(conf: dict) -> list[str]:
    """As regiões de destino escolhidas (todas, se nenhuma)."""
    escolhidas = set((conf.get("regioes") or "").split(","))
    return [r for r in aeroportos.REGIOES if r in escolhidas] or list(aeroportos.REGIOES)


def so_reais(conf: dict) -> bool:
    """Só promoções com o preço em reais (as em milhas entram convertidas pela Lista de preços)."""
    return conf.get("so_reais") != "0"


def viagem(conf: dict) -> str:
    """Quais passagens entram pelo tipo de viagem: "todas", "ida_volta" ou "sem_so_ida"."""
    escolha = conf.get("viagem") or "todas"
    return escolha if escolha in VIAGENS else "todas"


AJUSTE_1412 = PREFIXO + "ajuste_fortaleza_ida_e_volta"


def ajuste_fortaleza_ida_e_volta(db: Session) -> bool:
    """Pedido do dono em 14/12/2026: os trechos do Instagram passam a ser só os que saem de Fortaleza e só ida e
    volta. Roda uma vez, num banco que já está em uso (com promoções); depois vale o que estiver em Configurações →
    Instagram → Quais promoções postar. Devolve True quando mudou os filtros."""
    from sqlalchemy import func

    from ..models import Promocao

    if db.get(EstadoColetor, AJUSTE_1412):
        return False
    em_uso = bool(db.scalar(select(func.count(Promocao.id))))
    if em_uso:
        gravar(db, "origens", "FOR")
        gravar(db, "viagem", "ida_volta")
    gravar_estado(db, AJUSTE_1412, "feito" if em_uso else "banco novo")
    return em_uso


def apagar_segredos(db: Session) -> None:
    """Desconecta a conta (token vazado, troca de conta): tira o token e desliga o automático."""
    for campo in ("token", "api", "usuario_id", "usuario", "token_renovado_em"):
        gravar_estado(db, PREFIXO + campo, "")
    gravar_estado(db, PREFIXO + "automatico", "0")
