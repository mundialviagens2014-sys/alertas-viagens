"""Hotéis: a equipe pesquisa os hotéis de uma cidade (Google Hotels, pela SerpApi) e vê as melhores opções, as
promoções e o que combina com os gostos do cliente. É só consulta interna: nada é enviado ao cliente.

- Usa a mesma SERPAPI_KEY do Google Flights. Cada pesquisa nova gasta uma busca da SerpApi e entra no mesmo limite do
  mês (Configurações → Google Flights), para o coletor de passagens saber que sobrou menos.
- A mesma pesquisa (cidade, datas, pessoas e filtros) feita de novo em até CACHE_HORAS usa a resposta guardada e não
  gasta busca. Trocar a ordem (melhores, menor preço, nota, promoções) ou o cliente também não gasta: é tudo
  calculado aqui, em cima da resposta guardada.
- Os gostos de hotel de cada cliente (estrelas, nota, preço por noite, comodidades, tipo) ficam em estado_coletor
  ("hoteis:gostos:<id do cliente>"), em JSON.
"""
import hashlib
import json
import logging
import math
from datetime import date, datetime, timedelta

import httpx
from sqlalchemy.orm import Session

from .collectors import google_flights
from .config import settings
from .servicos import gravar_estado, ler_estado

log = logging.getLogger(__name__)
URL = google_flights.URL
CACHE_HORAS = 6
MAX_NOITES = 30

# comodidade: (rótulo, palavras procuradas nas comodidades, no nome e na descrição do hotel; pt e en)
COMODIDADES: dict[str, tuple[str, tuple[str, ...]]] = {
    "cafe": ("Café da manhã", ("café da manhã", "cafe da manha", "breakfast")),
    "piscina": ("Piscina", ("piscina", "pool")),
    "praia": ("Praia perto", ("praia", "beach", "pé na areia", "beira-mar", "orla")),
    "tudo_incluido": ("Tudo incluído", ("tudo incluído", "tudo incluido", "all-inclusive", "all inclusive")),
    "wifi": ("Wi-Fi", ("wi-fi", "wifi")),
    "estacionamento": ("Estacionamento", ("estacionamento", "parking")),
    "ar": ("Ar-condicionado", ("ar-condicionado", "ar condicionado", "air conditioning")),
    "criancas": ("Bom para crianças", ("criança", "crianças", "infantil", "kid", "child")),
    "spa": ("Spa", ("spa",)),
    "academia": ("Academia", ("academia", "fitness", "ginásio", "gym")),
    "restaurante": ("Restaurante", ("restaurante", "restaurant")),
    "pet": ("Aceita pets", ("animais", "pet")),
    "acessivel": ("Acessível", ("acessível", "acessivel", "accessible", "cadeira de rodas")),
    "transfer": ("Transfer do aeroporto", ("traslado", "transfer", "aeroporto", "airport shuttle")),
}
TIPOS = {
    "": "Qualquer tipo",
    "hotel": "Hotel",
    "resort": "Resort",
    "pousada": "Pousada",
    "aluguel": "Casa / apartamento por temporada",
}
ORDENS = {
    "melhores": "Melhores para o cliente",
    "preco": "Menor preço",
    "nota": "Melhor avaliados",
    "promocoes": "Promoções primeiro",
}
_novo_cliente = httpx.Client  # os testes trocam por um cliente falso
NOTAS = {3.5: "7", 4.0: "8", 4.5: "9"}  # nota mínima → parâmetro "rating" do Google Hotels


class HoteisNaoConfigurado(RuntimeError):
    pass


class SemCota(RuntimeError):
    pass


# ---------------------------------------------------------------- gostos do cliente


def gostos_vazios() -> dict:
    return {"estrelas_min": None, "nota_min": None, "preco_max": None, "comodidades": [], "tipo": "", "observacao": ""}


def gostos(db: Session, cliente_id: int | None) -> dict:
    if not cliente_id:
        return gostos_vazios()
    try:
        dados = json.loads(ler_estado(db, f"hoteis:gostos:{cliente_id}") or "{}")
    except ValueError:
        dados = {}
    return limpar_gostos(dados if isinstance(dados, dict) else {})


def limpar_gostos(dados: dict) -> dict:
    g = gostos_vazios()
    try:
        estrelas = int(dados.get("estrelas_min") or 0)
        g["estrelas_min"] = estrelas if 2 <= estrelas <= 5 else None
    except (TypeError, ValueError):
        pass
    try:
        nota = float(dados.get("nota_min") or 0)
        g["nota_min"] = nota if nota in NOTAS else None
    except (TypeError, ValueError):
        pass
    try:
        preco = float(dados.get("preco_max") or 0)
        g["preco_max"] = round(preco, 2) if preco > 0 else None
    except (TypeError, ValueError):
        pass
    g["comodidades"] = [c for c in dict.fromkeys(dados.get("comodidades") or []) if c in COMODIDADES]
    g["tipo"] = dados.get("tipo") if dados.get("tipo") in TIPOS else ""
    g["observacao"] = str(dados.get("observacao") or "").strip()[:500]
    return g


def guardar_gostos(db: Session, cliente_id: int, dados: dict) -> dict:
    g = limpar_gostos(dados)
    gravar_estado(db, f"hoteis:gostos:{cliente_id}", json.dumps(g, ensure_ascii=False))
    return g


def tem_gostos(g: dict) -> bool:
    return any([g.get("estrelas_min"), g.get("nota_min"), g.get("preco_max"), g.get("comodidades"), g.get("tipo")])


# ---------------------------------------------------------------- a pesquisa


def parametros(cidade: str, entrada: date, saida: date, adultos: int, criancas: int, filtros: dict) -> dict:
    """Os parâmetros da SerpApi (sem a chave). Filtros que a busca entende: estrelas, nota, preço, promoções."""
    p = {
        "engine": "google_hotels",
        "q": cidade.strip(),
        "check_in_date": entrada.isoformat(),
        "check_out_date": saida.isoformat(),
        "adults": str(max(1, min(adultos, 10))),
        "currency": "BRL",
        "hl": "pt-BR",
        "gl": "br",
    }
    if criancas > 0:
        p["children"] = str(min(criancas, 6))
        p["children_ages"] = ",".join(["8"] * min(criancas, 6))  # a SerpApi pede a idade; 8 anos não muda o preço
    if filtros.get("estrelas_min"):
        p["hotel_class"] = ",".join(str(n) for n in range(int(filtros["estrelas_min"]), 6))
    if filtros.get("nota_min") in NOTAS:
        p["rating"] = NOTAS[filtros["nota_min"]]
    if filtros.get("preco_max"):
        p["max_price"] = str(int(math.ceil(filtros["preco_max"])))
    if filtros.get("so_promocoes"):
        p["special_offers"] = "true"
    if filtros.get("cancelamento"):
        p["free_cancellation"] = "true"
    if filtros.get("tipo") == "aluguel":
        p["vacation_rentals"] = "true"
    return p


def _chave_cache(params: dict) -> str:
    return "hoteis:cache:" + hashlib.sha256(json.dumps(params, sort_keys=True).encode()).hexdigest()[:32]


def _contar(db: Session, hoje: date) -> None:
    """A busca de hotéis gasta da mesma cota da SerpApi: conta no mês do Google Flights e no contador de hotéis."""
    chave_mes, _ = google_flights._chaves(hoje)
    for chave in (chave_mes, f"hoteis:usadas:{hoje:%Y-%m}"):
        gravar_estado(db, chave, str(int(ler_estado(db, chave) or 0) + 1))


def uso(db: Session, hoje: date | None = None) -> dict:
    hoje = hoje or date.today()
    orc = google_flights.orcamento(db, hoje)
    return {"hoteis_mes": int(ler_estado(db, f"hoteis:usadas:{hoje:%Y-%m}") or 0),
            "serpapi_mes": orc["usadas_mes"], "limite": orc["limite"], "restantes": orc["restantes_mes"]}


def pesquisar(db: Session, params: dict, cliente_http: httpx.Client | None = None,
              agora: datetime | None = None, forcar: bool = False) -> dict:
    """A resposta enxuta da pesquisa: {"hoteis": [...], "link": ..., "quando": ..., "do_cache": bool}."""
    if not settings.serpapi_key:
        raise HoteisNaoConfigurado("Preencha SERPAPI_KEY (a mesma do Google Flights) para pesquisar hotéis.")
    agora = agora or datetime.now()
    chave = _chave_cache(params)
    if not forcar:
        try:
            guardado = json.loads(ler_estado(db, chave) or "null")
        except ValueError:
            guardado = None
        if guardado and agora - datetime.fromisoformat(guardado["quando"]) < timedelta(hours=CACHE_HORAS):
            return {**guardado, "do_cache": True}
    if uso(db, agora.date())["restantes"] <= 0:
        raise SemCota("As buscas da SerpApi deste mês acabaram (o limite fica em Configurações → Google Flights).")
    proprio = cliente_http is None
    cliente_http = cliente_http or _novo_cliente()
    try:
        r = cliente_http.get(URL, params={**params, "api_key": settings.serpapi_key}, timeout=60)
        _contar(db, agora.date())
        r.raise_for_status()
        resposta = r.json()
    finally:
        if proprio:
            cliente_http.close()
    if resposta.get("error") and not resposta.get("properties"):
        erro = str(resposta["error"])
        if "hasn't returned any results" in erro or "no results" in erro.lower():
            resposta = {}
        else:
            raise RuntimeError(erro)
    enxuta = {
        "hoteis": [h for h in (normalizar(p) for p in resposta.get("properties") or []) if h],
        "link": (resposta.get("search_metadata") or {}).get("google_hotels_url"),
        "quando": agora.isoformat(timespec="seconds"),
    }
    gravar_estado(db, chave, json.dumps(enxuta, ensure_ascii=False))
    return {**enxuta, "do_cache": False}


def _numero(valor) -> float | None:
    return float(valor) if isinstance(valor, (int, float)) and not isinstance(valor, bool) else None


def normalizar(p: dict) -> dict | None:
    nome = (p.get("name") or "").strip()
    if not nome:
        return None
    imagens = p.get("images") or []
    gps = p.get("gps_coordinates") or {}
    lat, lng = _numero(gps.get("latitude")), _numero(gps.get("longitude"))
    noite = p.get("rate_per_night") or {}
    total = p.get("total_rate") or {}
    return {
        "nome": nome,
        "tipo": p.get("type") or "",
        "descricao": (p.get("description") or "").strip(),
        "site": p.get("link") or None,
        "imagem": (imagens[0].get("thumbnail") or imagens[0].get("original_image")) if imagens else None,
        # as fotos maiores, para a proposta de viagem (as primeiras do hotel)
        "imagens": [x.get("original_image") or x.get("thumbnail") for x in imagens[:6]
                    if isinstance(x, dict) and (x.get("original_image") or x.get("thumbnail"))],
        "estrelas": int(p["extracted_hotel_class"]) if _numero(p.get("extracted_hotel_class")) else None,
        "nota": _numero(p.get("overall_rating")),
        "avaliacoes": int(p["reviews"]) if _numero(p.get("reviews")) else 0,
        "nota_local": _numero(p.get("location_rating")),
        "preco_noite": _numero(noite.get("extracted_lowest")),
        "preco_total": _numero(total.get("extracted_lowest")),
        "promocao": bool(p.get("deal") or p.get("deal_description")),
        "promocao_texto": " · ".join(x for x in (p.get("deal"), p.get("deal_description")) if x),
        "eco": bool(p.get("eco_certified")),
        "comodidades": [str(a) for a in (p.get("amenities") or [])][:40],
        "perto": [n.get("name") for n in (p.get("nearby_places") or []) if n.get("name")][:3],
        "mapa": f"https://www.google.com/maps/search/?api=1&query={lat},{lng}" if lat is not None and lng is not None else None,
        "entrada": p.get("check_in_time"),
        "saida": p.get("check_out_time"),
    }


# ---------------------------------------------------------------- o que combina com o cliente


NA_DESCRICAO = {"praia", "tudo_incluido"}  # o resto só vale se estiver na lista de comodidades do hotel


def _texto(h: dict, com_descricao: bool) -> str:
    partes = [h["nome"], h["tipo"], *h["comodidades"]] + ([h["descricao"]] if com_descricao else [])
    return " ".join(partes).lower()


def tem_comodidade(h: dict, chave: str) -> bool:
    """Ex.: "piscinas naturais" na descrição não quer dizer que o hotel tem piscina."""
    texto = _texto(h, chave in NA_DESCRICAO)
    palavras = COMODIDADES[chave][1]
    if chave == "spa":  # "spa" sozinho, não dentro de "espaço"
        return any(f" {p}" in f" {texto}" for p in palavras)
    return any(p in texto for p in palavras)


def _e_do_tipo(h: dict, tipo: str) -> bool:
    texto = (h["nome"] + " " + h["tipo"]).lower()
    if tipo == "aluguel":
        return "aluguel" in texto or "vacation" in texto or "temporada" in texto
    return tipo in texto


def avaliar(h: dict, g: dict, preco_ref: float | None) -> dict:
    """Pontos para ordenar "melhores" e os motivos (o que combina e o que falta para o cliente)."""
    combina, falta = [], []
    pontos = 0.0
    if h["nota"]:
        pontos += h["nota"] * 10
    pontos += math.log10(h["avaliacoes"] + 1) * 4
    if h["promocao"]:
        pontos += 8
    if h["preco_noite"] and preco_ref:
        pontos += max(-6.0, (1 - h["preco_noite"] / preco_ref) * 8)  # mais barato que a média da cidade ganha pontos
    for chave in g.get("comodidades") or []:
        rotulo = COMODIDADES[chave][0]
        if tem_comodidade(h, chave):
            pontos += 6
            combina.append(rotulo)
        else:
            pontos -= 4
            falta.append(rotulo)
    if g.get("estrelas_min"):
        if h["estrelas"] and h["estrelas"] >= g["estrelas_min"]:
            combina.append(f"{h['estrelas']} estrelas")
        else:
            pontos -= 15
            falta.append(f"{g['estrelas_min']}+ estrelas")
    if g.get("nota_min"):
        if h["nota"] and h["nota"] >= g["nota_min"]:
            combina.append(f"nota {h['nota']:.1f}".replace(".", ","))
        else:
            pontos -= 12
            falta.append(f"nota {g['nota_min']:.1f}+".replace(".", ","))
    if g.get("preco_max") and h["preco_noite"]:
        if h["preco_noite"] <= g["preco_max"]:
            combina.append("no orçamento")
        else:
            pontos -= 20
            falta.append("acima do orçamento")
    if g.get("tipo"):
        if _e_do_tipo(h, g["tipo"]):
            pontos += 5
            combina.append(TIPOS[g["tipo"]])
        else:
            pontos -= 3
    return {"pontos": round(pontos, 1), "combina": combina, "falta": falta}


def ordenar(hoteis: list[dict], g: dict, ordem: str, comodidades_filtro: list[str] | None = None) -> list[dict]:
    """Junta a avaliação a cada hotel, aplica o filtro de comodidades (feito aqui, sem gastar busca) e ordena."""
    precos = sorted(h["preco_noite"] for h in hoteis if h["preco_noite"])
    preco_ref = precos[len(precos) // 2] if precos else None   # a mediana da cidade
    lista = [{**h, **avaliar(h, g, preco_ref)} for h in hoteis]
    if comodidades_filtro:
        lista = [h for h in lista if all(tem_comodidade(h, c) for c in comodidades_filtro)]
    if ordem == "preco":
        lista.sort(key=lambda h: (h["preco_noite"] is None, h["preco_noite"] or 0))
    elif ordem == "nota":
        lista.sort(key=lambda h: (-(h["nota"] or 0), -h["avaliacoes"]))
    elif ordem == "promocoes":
        lista.sort(key=lambda h: (not h["promocao"], -h["pontos"]))
    else:
        lista.sort(key=lambda h: -h["pontos"])
    return lista


def resumo(lista: list[dict]) -> dict:
    precos = [h["preco_noite"] for h in lista if h["preco_noite"]]
    return {"total": len(lista), "promocoes": sum(1 for h in lista if h["promocao"]),
            "menor": min(precos) if precos else None, "media": sum(precos) / len(precos) if precos else None}
