"""Propostas: guardar, imagens, hotéis sugeridos (pesquisa de Hotéis do MVO, pelo Google Hotels), voos lidos do print e
textos escritos pela IA (Gemini).

- Hotéis: a mesma pesquisa da tela Hotéis (SerpApi, guarda a resposta 6 horas). As sugestões ficam guardadas por
  proposta: ao adicionar, a tela manda só o número da sugestão (o endereço das fotos sai da resposta guardada aqui,
  nunca da tela). Sem SerpApi (ou sem cota), a IA sugere nomes de hotéis, sem preço e sem foto.
- Print do voo: a imagem vai para o Gemini, que devolve os trechos (cidades, data, horários, duração, conexões).
- Textos: a IA escreve a apresentação, a abertura dos voos e da hospedagem e a descrição de cada hotel. Nunca
  escreve valores: os preços são da equipe.
- O que vai para a IA: os dados da viagem (cidades, datas, hotéis) e o primeiro nome do cliente; nada de telefone,
  e-mail ou documento.
"""
from __future__ import annotations

import base64
import io
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

import httpx
from PIL import Image, ImageOps
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from .. import hoteis, ia
from ..config import settings
from ..models import ImagemProposta, PropostaViagem
from ..servicos import gravar_estado, ler_estado
from . import dados as d

log = logging.getLogger(__name__)
LADO_MAX = 1600
FOTOS_POR_HOTEL = 3
TAMANHO_MAX_FOTO = 8 * 1024 * 1024


class FalhaProposta(RuntimeError):
    """Mensagem em português, para a tela."""


# ---------------------------------------------------------------- guardar


def conteudo(p: PropostaViagem) -> dict:
    return d.de_json(p.conteudo)


def gravar(p: PropostaViagem, c: dict) -> dict:
    c = d.normalizar(c)
    p.conteudo = d.para_json(c)
    p.titulo = c["titulo"][:160]
    p.atualizado_em = datetime.now()
    return c


def criar(db: Session, c: dict, quem: str, cliente_id: int | None = None) -> PropostaViagem:
    p = PropostaViagem(criado_por=quem[:80], cliente_id=cliente_id)
    gravar(p, c)
    db.add(p)
    db.flush()
    return p


def sem_acento(texto: str) -> str:
    import unicodedata

    return "".join(ch for ch in unicodedata.normalize("NFD", texto or "") if unicodedata.category(ch) != "Mn")


def primeiro_nome(nome: str) -> str:
    return (nome or "").strip().split(" ")[0] if nome else ""


# ---------------------------------------------------------------- imagens


def preparar_imagem(dados: bytes, tipo: str = "hotel") -> tuple[bytes, int, int]:
    """Qualquer imagem → JPEG de até 1600 px. Print de voo sai com qualidade maior (texto pequeno)."""
    try:
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(dados)))
        if img.mode in ("RGBA", "LA", "P"):
            img = img.convert("RGBA")
            fundo = Image.new("RGB", img.size, (255, 255, 255))
            fundo.paste(img, mask=img.getchannel("A"))
            img = fundo
        img = img.convert("RGB")
    except (OSError, ValueError, Image.DecompressionBombError) as e:
        raise FalhaProposta("O arquivo não é uma imagem que o sistema consiga abrir (use JPG ou PNG).") from e
    img.thumbnail((LADO_MAX, LADO_MAX), Image.LANCZOS)
    saida = io.BytesIO()
    img.save(saida, "JPEG", quality=92 if tipo == "print" else 85, optimize=True, progressive=True)
    return saida.getvalue(), img.width, img.height


def guardar_imagem(db: Session, p: PropostaViagem, dados: bytes, tipo: str = "hotel") -> ImagemProposta:
    jpeg, largura, altura = preparar_imagem(dados, tipo)
    img = ImagemProposta(proposta_id=p.id, tipo=tipo, largura=largura, altura=altura, dados=jpeg)
    db.add(img)
    db.flush()
    return img


def imagem(db: Session, p: PropostaViagem, imagem_id: int) -> ImagemProposta | None:
    img = db.get(ImagemProposta, imagem_id)
    return img if img is not None and img.proposta_id == p.id else None


def imagens(db: Session, p: PropostaViagem) -> dict[int, ImagemProposta]:
    return {i.id: i for i in db.scalars(select(ImagemProposta).where(ImagemProposta.proposta_id == p.id))}


def limpar_imagens(db: Session, agora: datetime | None = None) -> int:
    """Apaga as imagens que nenhuma proposta usa mais (depois de 2 dias: a equipe pode ter tirado sem querer)."""
    agora = agora or datetime.now()
    apagadas = 0
    for p in db.scalars(select(PropostaViagem)):
        usadas = set(d.imagens_usadas(conteudo(p)))
        q = delete(ImagemProposta).where(ImagemProposta.proposta_id == p.id,
                                         ImagemProposta.criado_em < agora - timedelta(days=2))
        if usadas:
            q = q.where(ImagemProposta.id.not_in(usadas))
        apagadas += db.execute(q).rowcount or 0
    return apagadas


def _baixar(endereco: str, cliente_http: httpx.Client | None = None) -> bytes | None:
    if not str(endereco or "").startswith("https://"):
        return None
    cliente = cliente_http or httpx.Client(timeout=12, follow_redirects=True,
                                           headers={"User-Agent": "Mozilla/5.0 (MVO propostas)"})
    try:
        r = cliente.get(endereco)
        if r.status_code != 200 or len(r.content) > TAMANHO_MAX_FOTO or not r.content:
            return None
        return r.content
    except httpx.HTTPError:
        return None
    finally:
        if cliente_http is None:
            cliente.close()


# ---------------------------------------------------------------- hotéis sugeridos


def _chave_sugestoes(p: PropostaViagem) -> str:
    return f"propostas:sugestoes:{p.id}"


def sugerir_hoteis(db: Session, p: PropostaViagem, cidade: str, entrada: date, saida: date, adultos: int,
                   perto: str = "", estrelas_min: int | None = None, quartos: int = 1,
                   cliente_http: httpx.Client | None = None) -> dict:
    """Os hotéis da cidade para as datas, do que mais combina com o cliente para o que menos. Devolve
    {"fonte": "google"|"ia", "hoteis": [...], "aviso": str}. As sugestões ficam guardadas para o "adicionar"."""
    cidade = " ".join((cidade or "").split())[:80]
    if not cidade:
        raise FalhaProposta("Escreva a cidade do hotel.")
    if not entrada or not saida or saida <= entrada:
        raise FalhaProposta("Confira as datas de entrada e saída do hotel.")
    if (saida - entrada).days > hoteis.MAX_NOITES:
        raise FalhaProposta(f"A pesquisa de hotéis vai até {hoteis.MAX_NOITES} noites por vez.")
    gostos = hoteis.gostos(db, p.cliente_id)
    if estrelas_min:
        gostos["estrelas_min"] = estrelas_min
    busca = f"{cidade}, perto de {perto}" if perto else cidade
    por_quarto = max(1, -(-adultos // max(1, quartos)))  # a pesquisa é por quarto: 4 pessoas em 2 quartos = 2 por quarto
    filtros = {"estrelas_min": gostos.get("estrelas_min"), "nota_min": gostos.get("nota_min")}
    aviso = ""
    try:
        resposta = hoteis.pesquisar(db, hoteis.parametros(busca, entrada, saida, por_quarto, 0, filtros),
                                    cliente_http=cliente_http)
        lista = hoteis.ordenar(resposta["hoteis"], gostos, "melhores")[:12]
        fonte = "google"
    except (hoteis.HoteisNaoConfigurado, hoteis.SemCota) as e:
        lista, fonte = sugerir_hoteis_ia(cidade, perto, gostos, cliente_http=cliente_http), "ia"
        aviso = f"{e} A IA sugeriu os hotéis abaixo, sem preço e sem foto: confirme a tarifa no fornecedor."
    except (httpx.HTTPError, RuntimeError) as e:
        log.warning("Propostas: pesquisa de hotéis falhou: %s", e)
        raise FalhaProposta("A pesquisa de hotéis não respondeu agora. Tente de novo em instantes.") from e
    guardadas = {"cidade": cidade, "entrada": entrada.isoformat(), "saida": saida.isoformat(), "fonte": fonte,
                 "hoteis": lista}
    gravar_estado(db, _chave_sugestoes(p), json.dumps(guardadas, ensure_ascii=False))
    return {"fonte": fonte, "aviso": aviso, "noites": (saida - entrada).days, "por_quarto": por_quarto,
            "hoteis": [_para_tela(h, i) for i, h in enumerate(lista)]}


def _para_tela(h: dict, i: int) -> dict:
    return {"n": i, "nome": h.get("nome"), "imagem": h.get("imagem"), "estrelas": h.get("estrelas"),
            "nota": h.get("nota"), "avaliacoes": h.get("avaliacoes") or 0,
            "preco_noite": d.dinheiro(h.get("preco_noite")), "preco_total": d.dinheiro(h.get("preco_total")),
            "promocao": h.get("promocao_texto") or "", "combina": h.get("combina") or [], "falta": h.get("falta") or [],
            "perto": h.get("perto") or [], "descricao": (h.get("descricao") or h.get("por_que") or "")[:220],
            "site": h.get("site") or "", "mapa": h.get("mapa") or ""}


def sugestoes_guardadas(db: Session, p: PropostaViagem) -> dict | None:
    try:
        return json.loads(ler_estado(db, _chave_sugestoes(p)) or "null")
    except ValueError:
        return None


def adicionar_hotel(db: Session, p: PropostaViagem, c: dict, n: int, cliente_http: httpx.Client | None = None,
                    com_ia: bool = True) -> dict:
    """Põe na proposta o hotel `n` das últimas sugestões: nome, datas, fotos (até 3), nota e o texto."""
    guardadas = sugestoes_guardadas(db, p)
    if not guardadas or not 0 <= n < len(guardadas.get("hoteis") or []):
        raise FalhaProposta("Essa sugestão não está mais aqui. Pesquise os hotéis de novo.")
    if len(c["hoteis"]["itens"]) >= d.MAX_HOTEIS:
        raise FalhaProposta(f"A proposta já tem {d.MAX_HOTEIS} hotéis, o máximo.")
    h = guardadas["hoteis"][n]
    anterior = c["hoteis"]["itens"][-1] if c["hoteis"]["itens"] else {}
    destaques = []
    if h.get("perto"):
        destaques.append("Perto de " + ", ".join(h["perto"][:3]))
    novo = {
        "nome": h.get("nome"), "cidade": guardadas.get("cidade"), "entrada": guardadas.get("entrada"),
        "saida": guardadas.get("saida"), "estrelas": h.get("estrelas"), "nota": h.get("nota"),
        "quarto": anterior.get("quarto", ""), "regime": anterior.get("regime", ""),
        "reembolsavel": anterior.get("reembolsavel", ""), "destaques": destaques,
        "descricao": (h.get("descricao") or h.get("por_que") or "")[:600], "site": h.get("site") or "",
        "mapa": h.get("mapa") or "", "preco_referencia": h.get("preco_total"),
    }
    if com_ia and ia.configurada():
        try:
            texto = descrever_hotel(h, guardadas.get("cidade") or "", cliente_http=cliente_http)
            novo["descricao"] = texto["descricao"] or novo["descricao"]
            novo["destaques"] = texto["destaques"] or novo["destaques"]
        except FalhaProposta as e:
            log.info("Propostas: descrição do hotel pela IA ficou para depois: %s", e)
    enderecos = list(dict.fromkeys(x for x in (h.get("imagens") or [h.get("imagem")]) if x))[:FOTOS_POR_HOTEL + 2]
    with ThreadPoolExecutor(max_workers=3) as grupo:
        arquivos = list(grupo.map(lambda e: _baixar(e, cliente_http), enderecos))
    fotos = []
    for arquivo in arquivos:
        if arquivo and len(fotos) < FOTOS_POR_HOTEL:
            try:
                fotos.append(guardar_imagem(db, p, arquivo, "hotel").id)
            except FalhaProposta:
                continue
    novo["fotos"] = fotos
    c = d.copia(c)
    itens = c["hoteis"]["itens"]
    # entra na ordem das datas (o hotel de 19 a 24/04 fica entre o de 14/04 e o de 27/04)
    posicao = next((i for i, x in enumerate(itens) if x["entrada"] and novo["entrada"] and x["entrada"] > novo["entrada"]),
                   len(itens))
    itens.insert(posicao, novo)
    return d.normalizar(c)


def posicao_do_hotel(c: dict, nome: str, entrada: str) -> int:
    return next((i for i, h in enumerate(c["hoteis"]["itens"]) if h["nome"] == nome and h["entrada"] == entrada),
                len(c["hoteis"]["itens"]) - 1)


# ---------------------------------------------------------------- IA


def _gemini(partes: list[dict], esquema: dict, cliente_http: httpx.Client | None = None, temperatura: float = 0.4):
    if not ia.configurada():
        raise FalhaProposta("A IA não está ligada: falta a chave GEMINI_API_KEY no Render.")
    try:
        return ia.gerar_json(partes, esquema, cliente_http=cliente_http, timeout=90, temperatura=temperatura)
    except ia.CotaExcedida as e:
        raise FalhaProposta("A IA do Google atingiu o limite de uso grátis agora. Tente mais tarde.") from e
    except ia.IAFalhou as e:
        raise FalhaProposta(f"Não deu para usar a IA: {e}.") from e
    except httpx.HTTPError as e:
        raise FalhaProposta("Não consegui falar com a IA do Google agora. Tente de novo em instantes.") from e


ESQUEMA_HOTEL = {
    "type": "OBJECT",
    "properties": {"descricao": {"type": "STRING"}, "destaques": {"type": "ARRAY", "items": {"type": "STRING"}}},
    "required": ["descricao", "destaques"],
}


def descrever_hotel(h: dict, cidade: str, cliente_http: httpx.Client | None = None) -> dict:
    """Descrição curta do hotel para o cliente e até 3 destaques (localização, estrutura), a partir dos dados do
    Google Hotels."""
    dados_hotel = {k: h.get(k) for k in ("nome", "tipo", "estrelas", "nota", "avaliacoes", "descricao", "comodidades",
                                          "perto", "por_que")}
    prompt = (
        "Você escreve propostas de viagem de uma agência brasileira. Escreva sobre o hotel abaixo, em português do "
        "Brasil, para o cliente ler na proposta.\n"
        "- descricao: 2 ou 3 frases (até 320 caracteres) dizendo como é o hotel e por que é uma boa escolha. Tom "
        "profissional e simpático, sem exageros e sem preço.\n"
        "- destaques: até 3 itens curtos (até 90 caracteres cada) com o que mais ajuda a decidir: localização "
        "(metrô, centro, pontos turísticos ou de negócios perto), estrutura (piscina, academia, restaurante). Comece "
        "o de localização com \"Localização: \".\n"
        "- Use só o que está nos dados ou o que é muito conhecido sobre o hotel e a região; não invente.\n"
        f"Cidade: {cidade}\nDados do hotel (JSON): {json.dumps(dados_hotel, ensure_ascii=False)[:3500]}"
    )
    resposta = _gemini([{"text": prompt}], ESQUEMA_HOTEL, cliente_http, temperatura=0.5)
    if not isinstance(resposta, dict):
        raise FalhaProposta("A IA respondeu de um jeito inesperado.")
    return {"descricao": d._t(resposta.get("descricao"), 600),
            "destaques": [d._t(x, 120) for x in (resposta.get("destaques") or []) if isinstance(x, str) and x.strip()][:3]}


ESQUEMA_SUGESTOES = {
    "type": "OBJECT",
    "properties": {"hoteis": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
        "nome": {"type": "STRING"}, "estrelas": {"type": "INTEGER"}, "bairro": {"type": "STRING"},
        "por_que": {"type": "STRING"}}, "required": ["nome", "por_que"]}}},
    "required": ["hoteis"],
}


def sugerir_hoteis_ia(cidade: str, perto: str, gostos: dict, cliente_http: httpx.Client | None = None) -> list[dict]:
    """Sem a pesquisa do Google Hotels: a IA lembra hotéis conhecidos da cidade (sem preço; a equipe confirma)."""
    pedido = [f"Cidade: {cidade}"]
    if perto:
        pedido.append(f"Perto de: {perto}")
    if gostos.get("estrelas_min"):
        pedido.append(f"Pelo menos {gostos['estrelas_min']} estrelas")
    prompt = ("Sugira até 6 hotéis reais e conhecidos, que existem hoje, para uma proposta de viagem de agência "
              "brasileira. Para cada um: nome exato, estrelas, bairro e por_que (1 frase, até 160 caracteres, com a "
              "localização). Não invente hotel; se não tiver certeza, sugira menos.\n" + "\n".join(pedido))
    resposta = _gemini([{"text": prompt}], ESQUEMA_SUGESTOES, cliente_http, temperatura=0.3)
    lista = []
    for h in (resposta or {}).get("hoteis") or []:
        if isinstance(h, dict) and h.get("nome"):
            lista.append({"nome": d._t(h["nome"], 120), "estrelas": h.get("estrelas") if isinstance(h.get("estrelas"), int)
                          and 1 <= h["estrelas"] <= 5 else None, "por_que": d._t(h.get("por_que"), 300),
                          "perto": [d._t(h["bairro"], 60)] if h.get("bairro") else []})
    return lista[:6]


ESQUEMA_VOO = {
    "type": "OBJECT",
    "properties": {
        "trechos": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
            "tipo": {"type": "STRING", "enum": ["Ida", "Volta", "Trecho"]},
            "origem": {"type": "STRING", "description": "cidade de saída, em português (ex.: Goiânia)"},
            "origem_codigo": {"type": "STRING", "description": "código IATA de 3 letras"},
            "destino": {"type": "STRING", "description": "cidade de chegada, em português (ex.: Hong Kong)"},
            "destino_codigo": {"type": "STRING"},
            "data": {"type": "STRING", "description": "data da saída, AAAA-MM-DD"},
            "saida": {"type": "STRING", "description": "HH:MM"},
            "chegada": {"type": "STRING", "description": "HH:MM"},
            "chegada_data": {"type": "STRING", "description": "data da chegada, AAAA-MM-DD (+1 = dia seguinte)"},
            "duracao": {"type": "STRING", "description": "ex.: 28h45"},
            "paradas": {"type": "INTEGER"},
            "conexoes": {"type": "STRING", "description": "ex.: com conexão de 1h em São Paulo; vazio se não aparecer"},
            "companhia": {"type": "STRING", "description": "companhias que operam, ex.: LATAM e Cathay Pacific"},
            "voo": {"type": "STRING", "description": "número do voo, se aparecer (ex.: CX881)"},
            "aeronave": {"type": "STRING"},
        }, "required": ["tipo", "origem", "destino", "data", "saida", "chegada"]}},
        "bagagem": {"type": "STRING", "description": "o que a tarifa inclui de bagagem, se aparecer"},
    },
    "required": ["trechos"],
}


def ler_print_voo(imagem: bytes, mime: str = "image/jpeg", hoje: date | None = None,
                  cliente_http: httpx.Client | None = None) -> dict:
    """Os trechos do print (site da companhia, Google Voos, consolidadora...). Devolve {"trechos": [...], "bagagem"}."""
    hoje = hoje or date.today()
    prompt = (
        "A imagem é o print de um itinerário de voo (site de companhia aérea, Google Voos, consolidadora ou sistema de "
        "agência). Extraia cada trecho exatamente como aparece; não invente.\n"
        f"- Hoje é {hoje:%d/%m/%Y}. Datas sem ano são as próximas a partir de hoje.\n"
        "- O primeiro trecho é a Ida e o que volta para a cidade de saída é a Volta; outros são Trecho.\n"
        "- Horário +1 ou +2 na chegada: some os dias à data da saída para a chegada_data.\n"
        "- duracao no formato 28h45 (ou 33h). Sem escala: paradas 0 e conexoes \"voo direto\". Com escalas e as "
        "cidades à vista: conexoes como \"com conexão de 1h em São Paulo e conexão de 2h em Bruxelas\"; sem as "
        "cidades: \"com 2 conexões\".\n"
        "- Cidades em português, sem o nome do aeroporto."
    )
    partes = [{"text": prompt}, {"inline_data": {"mime_type": mime, "data": base64.b64encode(imagem).decode()}}]
    resposta = _gemini(partes, ESQUEMA_VOO, cliente_http, temperatura=0.0)
    if not isinstance(resposta, dict):
        raise FalhaProposta("A IA não conseguiu ler o print. Confira se a imagem mostra os horários do voo.")
    trechos = []
    for t in resposta.get("trechos") or []:
        if not isinstance(t, dict):
            continue
        t = dict(t)
        t["duracao"] = _duracao(t.get("duracao"))
        trechos.append(d._trecho(t))
    if not trechos:
        raise FalhaProposta("Não achei voo no print. Confira se a imagem mostra os horários.")
    return {"trechos": trechos, "bagagem": d._t(resposta.get("bagagem"), 200)}


def _duracao(texto) -> str:
    """"28 h 45 min" → "28h45"; "33 h" → "33h"."""
    achado = re.search(r"(\d{1,2})\s*h(?:oras?)?\s*(\d{1,2})?", str(texto or ""))
    if not achado:
        return d._t(texto, 20)
    h, m = achado.group(1), achado.group(2)
    return f"{int(h)}h{int(m):02d}" if m else f"{int(h)}h"


ESQUEMA_TEXTOS = {
    "type": "OBJECT",
    "properties": {
        "apresentacao": {"type": "STRING"}, "voos_texto": {"type": "STRING"}, "hoteis_texto": {"type": "STRING"},
        "hoteis": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
            "n": {"type": "INTEGER"}, "descricao": {"type": "STRING"}}, "required": ["n", "descricao"]}},
    },
    "required": ["apresentacao", "voos_texto", "hoteis_texto"],
}


def escrever_textos(c: dict, cliente_http: httpx.Client | None = None) -> dict:
    """A IA escreve a apresentação, a abertura dos voos e da hospedagem e a descrição dos hotéis que estão sem.
    Os valores não vão para a IA."""
    resumo = {
        "titulo": c["titulo"], "cliente": primeiro_nome(c["cliente"]), "pessoas": c["pessoas"],
        "voos": [{"titulo": g["titulo"], "trechos": [d.descrever_trecho(t) for t in g["trechos"]]}
                 for g in c["voos"]["grupos"] if g["trechos"]],
        "hoteis": [{"n": i, "nome": h["nome"], "cidade": h["cidade"], "periodo": d.titulo_hotel(h), "quarto": h["quarto"],
                    "regime": h["regime"], "reembolsavel": d.REEMBOLSO[h["reembolsavel"]], "destaques": h["destaques"],
                    "tem_descricao": bool(h["descricao"])}
                   for i, h in enumerate(c["hoteis"]["itens"]) if h["nome"]],
    }
    prompt = (
        "Você escreve propostas de viagem de uma agência brasileira, em português do Brasil, num tom profissional e "
        "próximo, sem exageros. Escreva:\n"
        "- apresentacao: 2 ou 3 frases para o cliente (pelo primeiro nome, se houver) apresentando a viagem: destinos, "
        "período e o que a proposta traz.\n"
        "- voos_texto: 1 ou 2 frases resumindo os voos (ex.: \"Ida e volta entre Goiânia (GYN) e Hong Kong (HKG), com "
        "conexões. Horários locais.\"). Fale de bagagem só se estiver nos dados.\n"
        "- hoteis_texto: 1 ou 2 frases resumindo a hospedagem (ex.: \"Quatro hotéis em sequência, de 14/04 a 29/04. "
        "Todas as tarifas incluem café da manhã e quarto duplo, e **não são reembolsáveis**.\"); use **negrito** só "
        "para o que o cliente não pode deixar de ver. Só diga o que está nos dados.\n"
        "- hoteis: para cada hotel com tem_descricao = false, uma descricao de 2 frases (até 300 caracteres) sobre o "
        "hotel, sem preço; use o n do hotel.\n"
        "- Nunca escreva valores em reais.\n"
        f"Dados (JSON): {json.dumps(resumo, ensure_ascii=False)[:6000]}"
    )
    resposta = _gemini([{"text": prompt}], ESQUEMA_TEXTOS, cliente_http, temperatura=0.5)
    if not isinstance(resposta, dict):
        raise FalhaProposta("A IA respondeu de um jeito inesperado. Tente de novo.")
    c = d.copia(c)
    for campo, alvo in (("apresentacao", c), ("voos_texto", c["voos"]), ("hoteis_texto", c["hoteis"])):
        texto = str(resposta.get(campo) or "").strip()
        if texto:
            alvo["apresentacao" if campo == "apresentacao" else "texto"] = texto
    for item in resposta.get("hoteis") or []:
        if isinstance(item, dict) and isinstance(item.get("n"), int) and 0 <= item["n"] < len(c["hoteis"]["itens"]):
            h = c["hoteis"]["itens"][item["n"]]
            if not h["descricao"]:
                h["descricao"] = str(item.get("descricao") or "")[:600]
    return d.normalizar(c)
