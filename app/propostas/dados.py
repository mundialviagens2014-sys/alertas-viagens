"""O conteúdo da proposta (um dicionário guardado em JSON) e a "vista": os textos prontos para mostrar, iguais na página
do cliente, no PDF e no Word.

Estrutura (tudo opcional, exceto o título):
- titulo, cliente (o nome que aparece: "Preparada para Maria"), apresentacao, pessoas, observacoes
- voos: texto + grupos (ex.: "Saindo de Goiânia" e "Passageiro que embarca em Los Angeles"), cada um com texto, prints
  (ids das imagens) e trechos (ida, volta ou trecho: cidades, data, saída, chegada, duração, conexões, voo...)
- hoteis: texto + itens (nome, cidade, entrada, saída, quarto, regime, reembolsável, destaques, descrição, fotos...)
- valores: tabelas (título, texto, pessoas, linhas com o valor por pessoa; o total sai da conta)

Nos textos, **duas estrelas** deixam o trecho em negrito.
"""
from __future__ import annotations

import copy
import json
import re
from datetime import date

SEMANA = ["segunda-feira", "terça-feira", "quarta-feira", "quinta-feira", "sexta-feira", "sábado", "domingo"]
TIPOS_TRECHO = ("Ida", "Volta", "Trecho")
REEMBOLSO = {"": "", "nao": "Tarifa não reembolsável", "sim": "Tarifa reembolsável"}
RESUMO = {"viagem": "Viagem", "hospedagem": "Hospedagem", "por_pessoa": "Por pessoa"}
MAX_PRINTS_OBS = 6
MAX_EXTRAS, MAX_IMAGENS_EXTRA = 8, 6  # "Seguro e outros serviços": itens com título, texto (com tabela) e imagens
MAX_OBSERVACOES = 30000  # na prática sem limite (era 1.500): cabe a tabela inteira de coberturas de um seguro
MAX_IMAGENS_LINHA = 4  # imagens de uma linha de valores (ex.: a cobertura do seguro)
SERVICOS_ADICIONAIS = ("Seguro viagem", "Transfer aeroporto – hotel", "Bagagem despachada", "Marcação de assento",
                       "Passeio", "Aluguel de carro", "Chip de internet", "Taxa de serviço")
MAX_GRUPOS, MAX_TRECHOS, MAX_HOTEIS, MAX_TABELAS, MAX_LINHAS, MAX_FOTOS, MAX_PRINTS = 4, 8, 12, 4, 20, 6, 4
STATUS = {"rascunho": ("Em montagem", "off"), "enviada": ("Enviada", "info"), "fechada": ("Fechada", "ok"),
          "perdida": ("Não fechou", "revisar")}


# ---------------------------------------------------------------- limpeza dos campos


def _t(valor, limite: int | None = None) -> str:
    """Texto de uma linha (sem espaços sobrando). Sem limite de tamanho: o `limite` ficou só por compatibilidade."""
    return " ".join(str(valor or "").split())


def _texto_longo(valor, limite: int | None = None) -> str:
    """Texto com parágrafos (mantém as quebras de linha, tira os espaços sobrando)."""
    # a tabulação (colado do Excel ou do Word) vira " | ", que separa as colunas de uma tabela (ver blocos)
    linhas = [" ".join(linha.replace("\t", " | ").split()) for linha in str(valor or "").replace("\r\n", "\n").split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(linhas)).strip()  # sem limite de tamanho


def numero_br(valor) -> float | None:
    """"11.530" → 11530; "2.815,50" → 2815.5; "1415" → 1415; número passa direto."""
    if isinstance(valor, bool) or valor is None:
        return None
    if isinstance(valor, (int, float)):
        return float(valor) if valor >= 0 else None
    texto = re.sub(r"[^\d,.]", "", str(valor))
    if not texto:
        return None
    if "," in texto:
        texto = texto.replace(".", "").replace(",", ".")
    elif texto.count(".") > 1 or re.fullmatch(r"\d{1,3}\.\d{3}", texto):
        texto = texto.replace(".", "")
    try:
        n = float(texto)
    except ValueError:
        return None
    return round(n, 2) if n >= 0 else None


def _inteiro(valor, minimo: int, maximo: int, padrao: int | None) -> int | None:
    try:
        n = int(float(str(valor).replace(",", ".")))
    except (TypeError, ValueError):
        return padrao
    return max(minimo, min(maximo, n))


def _data(valor) -> str:
    try:
        return date.fromisoformat(str(valor or "")[:10]).isoformat()
    except ValueError:
        return ""


def _hora(valor) -> str:
    achado = re.match(r"^\s*(\d{1,2})\s*[:hH]\s*(\d{2})", str(valor or ""))
    if not achado:
        return ""
    h, m = int(achado.group(1)), int(achado.group(2))
    return f"{h:02d}:{m:02d}" if h < 24 and m < 60 else ""


def _ids(valor, maximo: int) -> list[int]:
    lista = []
    for v in valor or []:
        try:
            n = int(v)
        except (TypeError, ValueError):
            continue
        if n > 0 and n not in lista:
            lista.append(n)
    return lista[:maximo]


def _linhas(valor, maximo: int = 8, limite: int = 160) -> list[str]:
    if isinstance(valor, str):
        valor = valor.split("\n")
    return [x for x in (_t(v, limite) for v in (valor or [])) if x][:maximo]


def _lista(valor) -> list[dict]:
    return [x for x in (valor or []) if isinstance(x, dict)] if isinstance(valor, list) else []


def _trecho(t: dict) -> dict:
    tipo = t.get("tipo") if t.get("tipo") in TIPOS_TRECHO else "Trecho"
    return {
        "tipo": tipo, "origem": _t(t.get("origem"), 60), "origem_codigo": _t(t.get("origem_codigo"), 4).upper(),
        "destino": _t(t.get("destino"), 60), "destino_codigo": _t(t.get("destino_codigo"), 4).upper(),
        "data": _data(t.get("data")), "saida": _hora(t.get("saida")), "chegada": _hora(t.get("chegada")),
        "chegada_data": _data(t.get("chegada_data")), "duracao": _t(t.get("duracao"), 20),
        "conexoes": _t(t.get("conexoes"), 160), "companhia": _t(t.get("companhia"), 80), "voo": _t(t.get("voo"), 40),
        "aeronave": _t(t.get("aeronave"), 60), "observacao": _t(t.get("observacao"), 200),
        "paradas": _inteiro(t.get("paradas"), 0, 9, None) if str(t.get("paradas") if t.get("paradas") is not None else "").strip() else None,
    }


def _hotel(h: dict) -> dict:
    nota = numero_br(h.get("nota"))
    return {
        "nome": _t(h.get("nome"), 120), "cidade": _t(h.get("cidade"), 60), "entrada": _data(h.get("entrada")),
        "saida": _data(h.get("saida")), "estrelas": _inteiro(h.get("estrelas"), 1, 5, None) if h.get("estrelas") else None,
        "nota": nota if nota is not None and nota <= 10 else None, "endereco": _t(h.get("endereco"), 200),
        "quarto": _t(h.get("quarto"), 60), "regime": _t(h.get("regime"), 60),
        "reembolsavel": h.get("reembolsavel") if h.get("reembolsavel") in REEMBOLSO else "",
        "destaques": _linhas(h.get("destaques")), "descricao": _texto_longo(h.get("descricao"), 900),
        "fotos": _ids(h.get("fotos"), MAX_FOTOS), "site": _url(h.get("site")), "mapa": _url(h.get("mapa")),
        "preco_referencia": numero_br(h.get("preco_referencia")), "observacao": _t(h.get("observacao"), 200),
    }


def _url(valor) -> str:
    texto = str(valor or "").strip()[:500]
    return texto if re.match(r"^https://[^\s\"'<>]+$", texto) else ""


def _tabela(t: dict, pessoas_padrao: int) -> dict:
    linhas = [{"descricao": _t(l.get("descricao"), 140), "por_pessoa": numero_br(l.get("por_pessoa")),
               "pessoas": _inteiro(l.get("pessoas"), 1, 99, None) if str(l.get("pessoas") or "").strip() else None,
               "adicional": l.get("adicional") in (True, "1", 1, "on"),   # serviço adicional (seguro, transfer…)
               "imagens": _ids(l.get("imagens"), MAX_IMAGENS_LINHA)}       # aparecem embaixo da tabela, com o nome
              for l in _lista(t.get("linhas"))][:MAX_LINHAS]
    linhas.sort(key=lambda l: l["adicional"])  # os serviços adicionais ficam juntos, no fim da tabela
    return {"titulo": _t(t.get("titulo"), 120), "texto": _texto_longo(t.get("texto"), 600),
            "pessoas": _inteiro(t.get("pessoas"), 1, 99, pessoas_padrao), "linhas": linhas,
            "rotulo_total": _t(t.get("rotulo_total"), 80) or "Valor por pessoa"}


def _resumo_proprio(r) -> dict:
    r = r if isinstance(r, dict) else {}
    def um(chave):
        q = r.get(chave) if isinstance(r.get(chave), dict) else {}
        # "mostrar" desmarcado tira o quadro da proposta (página, PDF e Word)
        return {"rotulo": _t(q.get("rotulo"), 30), "valor": _t(q.get("valor"), 60),
                "mostrar": q.get("mostrar", True) not in (False, 0, "0", "false", "")}

    return {chave: um(chave) for chave in RESUMO}


def normalizar(c: dict | None) -> dict:
    """O conteúdo com todos os campos, nos limites (vem da tela, da IA e de versões antigas: nada é confiado)."""
    c = c if isinstance(c, dict) else {}
    voos = c.get("voos") if isinstance(c.get("voos"), dict) else {}
    hoteis = c.get("hoteis") if isinstance(c.get("hoteis"), dict) else {}
    valores = c.get("valores") if isinstance(c.get("valores"), dict) else {}
    pessoas = _inteiro(c.get("pessoas"), 1, 99, 2)
    grupos = [{"titulo": _t(g.get("titulo"), 120), "texto": _texto_longo(g.get("texto"), 600),
               "prints": _ids(g.get("prints"), MAX_PRINTS), "mostrar_prints": g.get("mostrar_prints") in (True, "1", 1, "on"),
               "trechos": [_trecho(t) for t in _lista(g.get("trechos"))][:MAX_TRECHOS]}
              for g in _lista(voos.get("grupos"))][:MAX_GRUPOS] or [{"titulo": "", "texto": "", "prints": [], "mostrar_prints": False,
                                                                  "trechos": []}]
    tabelas = [_tabela(t, pessoas) for t in _lista(valores.get("tabelas"))][:MAX_TABELAS] or [_tabela({}, pessoas)]
    return {
        "titulo": _t(c.get("titulo"), 140) or "Proposta de viagem", "cliente": _t(c.get("cliente"), 120),
        "apresentacao": _texto_longo(c.get("apresentacao"), 1500), "pessoas": pessoas,
        "voos": {"texto": _texto_longo(voos.get("texto"), 800), "grupos": grupos},
        "hoteis": {"texto": _texto_longo(hoteis.get("texto"), 800),
                   "itens": [_hotel(h) for h in _lista(hoteis.get("itens"))][:MAX_HOTEIS]},
        "valores": {"tabelas": tabelas},
        # seguro viagem, transfer, passeio…: cada item com o título, o texto (linhas com | viram tabela) e as imagens
        "extras": [{"titulo": _t(x.get("titulo"), 120), "texto": _texto_longo(x.get("texto"), MAX_OBSERVACOES),
                    "imagens": _ids(x.get("imagens"), MAX_IMAGENS_EXTRA)}
                   for x in _lista(c.get("extras")) if isinstance(x, dict)][:MAX_EXTRAS],
        "observacoes": _texto_longo(c.get("observacoes"), MAX_OBSERVACOES),
        "observacoes_prints": _ids(c.get("observacoes_prints"), MAX_PRINTS_OBS),  # prints nas observações
        # os quadros do topo (Viagem, Hospedagem, Por pessoa): vazio = o texto que o MVO monta sozinho
        "resumo": _resumo_proprio(c.get("resumo")),
    }


def novo(titulo: str = "", cliente: str = "", pessoas: int = 2) -> dict:
    return normalizar({
        "titulo": titulo or "Proposta de viagem", "cliente": cliente, "pessoas": pessoas,
        "valores": {"tabelas": [{"texto": "Valores em reais (R$).", "pessoas": pessoas,
                                 "rotulo_total": "Valor por pessoa (aéreo + hotel)"}]},
        "observacoes": "Valores e disponibilidade sujeitos a alteração até a emissão.",
    })


def para_json(c: dict) -> str:
    return json.dumps(c, ensure_ascii=False)


def de_json(texto: str | None) -> dict:
    try:
        return normalizar(json.loads(texto or "{}"))
    except ValueError:
        return normalizar({})


def copia(c: dict) -> dict:
    return copy.deepcopy(c)


def resumo(c: dict) -> list[dict]:
    """Os quadros do topo da proposta: Viagem (período), Hospedagem (noites) e Por pessoa. Cada um mostra o texto
    que o MVO monta ou o que foi escrito por cima no editor; "automatico" é o que apareceria sem mexer."""
    datas = [t["data"] for g in c["voos"]["grupos"] for t in g["trechos"] if t["data"]]
    datas += [x for h in c["hoteis"]["itens"] for x in (h["entrada"], h["saida"]) if x]
    n = sum(noites(h) or 0 for h in c["hoteis"]["itens"])
    hoteis = len([h for h in c["hoteis"]["itens"] if h["nome"]])
    soma = contas(c["valores"]["tabelas"][0])["por_pessoa"] if c["valores"]["tabelas"] else None
    de, ate = (dia(min(datas)), dia(max(datas))) if datas else ("", "")
    automatico = {
        "viagem": de + (f" a {ate}" if ate and ate != de else ""),
        "hospedagem": (f"{n} noite{'s' if n != 1 else ''}" + (f" · {hoteis} hotéis" if hoteis > 1 else "")) if n else "",
        "por_pessoa": dinheiro(soma) if soma is not None else "",
    }
    quadros = []
    for chave, rotulo in RESUMO.items():
        proprio = c.get("resumo", {}).get(chave, {})
        mostrar = proprio.get("mostrar", True)
        quadros.append({"chave": chave, "rotulo": proprio.get("rotulo") or rotulo, "rotulo_padrao": rotulo, "mostrar": mostrar,
                        "valor": (proprio.get("valor") or automatico[chave]) if mostrar else "",
                        "automatico": automatico[chave]})
    return quadros


def imagens_usadas(c: dict) -> list[int]:
    ids = [i for g in c["voos"]["grupos"] for i in g["prints"]]
    ids += c.get("observacoes_prints", [])
    ids += [i for x in c.get("extras", []) for i in x["imagens"]]
    ids += [i for h in c["hoteis"]["itens"] for i in h["fotos"]]
    ids += [i for t in c["valores"]["tabelas"] for l in t["linhas"] for i in l.get("imagens", [])]
    return list(dict.fromkeys(ids))


# ---------------------------------------------------------------- formatação


def dinheiro(valor: float | None) -> str:
    if valor is None:
        return ""
    texto = f"{valor:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return "R$ " + (texto[:-3] if texto.endswith(",00") else texto)


def _d(iso: str) -> date | None:
    try:
        return date.fromisoformat(iso) if iso else None
    except ValueError:
        return None


def dia(iso: str) -> str:
    d = _d(iso)
    return f"{d:%d/%m}" if d else ""


def dia_semana(iso: str) -> str:
    d = _d(iso)
    return f"{d:%d/%m} ({SEMANA[d.weekday()]})" if d else ""


def hora(hhmm: str) -> str:
    return hhmm.replace(":", "h") if hhmm else ""


def noites(h: dict) -> int | None:
    entrada, saida = _d(h.get("entrada", "")), _d(h.get("saida", ""))
    return (saida - entrada).days if entrada and saida and saida > entrada else None


def _lugar(nome: str, codigo: str) -> str:
    return f"{nome} ({codigo})" if nome and codigo else (nome or codigo)


def descrever_trecho(t: dict) -> dict:
    """{"titulo": "Ida: Goiânia para Hong Kong, 12/04 (segunda-feira)", "itens": ["Saída de Goiânia às 14h50", ...]}"""
    origem, destino = t["origem"] or t["origem_codigo"], t["destino"] or t["destino_codigo"]
    rota = f"{origem} para {destino}" if origem and destino else (origem or destino)
    titulo = f"{t['tipo']}: {rota}" if rota else t["tipo"]
    if t["data"]:
        titulo += f", {dia_semana(t['data'])}"
    itens = []
    if t["saida"]:
        itens.append(f"Saída de {_lugar(t['origem'], t['origem_codigo']) or 'origem'} às {hora(t['saida'])}")
    if t["chegada"]:
        quando = f" do dia {dia(t['chegada_data'])}" if t["chegada_data"] and t["chegada_data"] != t["data"] else ""
        itens.append(f"Chegada a {_lugar(t['destino'], t['destino_codigo']) or 'destino'} às {hora(t['chegada'])}{quando}")
    if t["voo"]:
        voo = f"Voo {t['voo']}" + (f" ({t['companhia']})" if t["companhia"] else "")
    else:
        voo = f"Operado por {t['companhia']}" if t["companhia"] else ""
    if voo or t["aeronave"]:
        itens.append(", ".join(x for x in (voo, t["aeronave"]) if x))
    if t["duracao"]:
        itens.append(f"Tempo total de viagem: {t['duracao']}" + (f", {t['conexoes']}" if t["conexoes"] else ""))
    elif t["conexoes"]:
        itens.append(t["conexoes"][:1].upper() + t["conexoes"][1:])
    if t["observacao"]:
        itens.append(t["observacao"])
    return {"titulo": titulo, "itens": itens}


def periodo_hotel(h: dict) -> str:
    """"14/04 a 19/04 (5 noites)"."""
    if not (h["entrada"] and h["saida"]):
        return dia(h["entrada"]) and f"a partir de {dia(h['entrada'])}"
    n = noites(h)
    return f"{dia(h['entrada'])} a {dia(h['saida'])}" + (f" ({n} noite{'s' if n != 1 else ''})" if n else "")


def paradas(t: dict) -> int | None:
    """Quantas paradas: o número lido do print ou o que dá para tirar do texto das conexões."""
    if t.get("paradas") is not None:
        return t["paradas"]
    texto = (t.get("conexoes") or "").lower()
    if "direto" in texto or "sem escala" in texto or "sem conex" in texto:
        return 0
    achado = re.search(r"(\d+)\s*(?:conex|parad|escala)", texto)
    if achado:
        return int(achado.group(1))
    n = len(re.findall(r"conex[aã]o|escala", texto))
    return n or None


def rotulo_paradas(t: dict) -> str:
    n = paradas(t)
    if n is None:
        return ""
    return "Voo direto" if n == 0 else f"{n} conexão" if n == 1 else f"{n} conexões"


def detalhe_conexoes(t: dict) -> str:
    """"com conexão de 1h em São Paulo e conexão de 2h em Bruxelas" → "Conexão de 1h em São Paulo e …"; vazio se
    o texto só repete o número de paradas."""
    texto = re.sub(r"^com\s+", "", (t.get("conexoes") or "").strip(), flags=re.I)
    if not texto or re.fullmatch(r"(voo direto|direto|\d+\s*(conex(ão|ões|oes|ao)|paradas?|escalas?))", texto, re.I):
        return ""
    return texto[:1].upper() + texto[1:]


MESES = ["janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto", "setembro", "outubro",
         "novembro", "dezembro"]


def data_extensa(iso: str) -> str:
    """"2027-04-12" → "segunda-feira, 12 de abril de 2027"."""
    dia_ = _d(iso)
    return f"{SEMANA[dia_.weekday()]}, {dia_.day} de {MESES[dia_.month - 1]} de {dia_.year}" if dia_ else ""


def dias_a_mais(t: dict) -> int:
    """Quantos dias depois da saída o voo chega (o +1/+2 do horário de chegada)."""
    saida, chegada = _d(t.get("data", "")), _d(t.get("chegada_data", ""))
    return (chegada - saida).days if saida and chegada and chegada > saida else 0


def dados_cartao(t: dict) -> dict:
    """O que o cartão do voo mostra (a imagem e a versão em HTML da página usam o mesmo)."""
    return {"tipo": t["tipo"].upper(), "data": data_extensa(t["data"]), "companhia": t["companhia"],
            "saida": t["saida"] or "--:--", "chegada": t["chegada"] or "--:--", "mais": dias_a_mais(t),
            "origem_codigo": t["origem_codigo"], "destino_codigo": t["destino_codigo"],
            "origem": t["origem"], "destino": t["destino"], "duracao": t["duracao"], "paradas": rotulo_paradas(t),
            "direto": paradas(t) == 0, "conexoes": detalhe_conexoes(t),
            "voo": " · ".join(x for x in (f"Voo {t['voo']}" if t["voo"] else "", t["aeronave"]) if x)}


def versao_trecho(t: dict) -> str:
    import hashlib

    return hashlib.sha1(json.dumps(t, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:10]


def titulo_hotel(h: dict) -> str:
    periodo = periodo_hotel(h)
    return f"{h['nome'] or 'Hotel'}: {periodo}" if periodo else (h["nome"] or "Hotel")


def itens_hotel(h: dict) -> list[str]:
    itens = [x for x in (h["regime"], f"Quarto {h['quarto'].lower()}" if h["quarto"] and not h["quarto"].lower()
                         .startswith("quarto") else h["quarto"], REEMBOLSO[h["reembolsavel"]]) if x]
    itens += h["destaques"]
    if h["endereco"]:
        itens.append(f"Endereço: {h['endereco']}")
    if h["observacao"]:
        itens.append(h["observacao"])
    return itens


def nota_texto(nota: float | None) -> str:
    """"nota 4,6 de 5" (Google) ou "nota 8,6 de 10" (Booking e outros)."""
    if not nota:
        return ""
    return f"nota {nota:.1f} de {5 if nota <= 5 else 10}".replace(".", ",")


def total_linha(linha: dict, tabela: dict) -> float | None:
    if linha["por_pessoa"] is None:
        return None
    return round(linha["por_pessoa"] * (linha["pessoas"] or tabela["pessoas"]), 2)


def contas(tabela: dict) -> dict:
    """Soma por pessoa (o que cada uma paga, somando as linhas) e o total da tabela."""
    com_valor = [l for l in tabela["linhas"] if l["por_pessoa"] is not None]
    por_pessoa = round(sum(l["por_pessoa"] for l in com_valor), 2) if com_valor else None
    total = round(sum(total_linha(l, tabela) for l in com_valor), 2) if com_valor else None
    return {"por_pessoa": por_pessoa, "total": total}


def negrito(texto: str) -> list[tuple[str, bool]]:
    """"tarifas **não são reembolsáveis**" → [("tarifas ", False), ("não são reembolsáveis", True)]."""
    partes = re.split(r"\*\*(.+?)\*\*", texto or "")
    return [(p, i % 2 == 1) for i, p in enumerate(partes) if p]


def paragrafos(texto: str) -> list[list[tuple[str, bool]]]:
    return [negrito(p) for p in re.split(r"\n\s*\n|\n", texto or "") if p.strip()]


def _celulas(linha: str) -> list[str]:
    return [c.strip() for c in linha.strip().strip("|").split("|")]


def blocos(texto: str) -> list[dict]:
    """O texto em blocos: parágrafos e tabelas. Duas ou mais linhas seguidas com " | " viram uma tabela (uma linha do
    texto por linha da tabela; as colunas separadas por |). Linha só de traços (|---|---|) é ignorada."""
    saida, tabela = [], []

    def fechar():
        nonlocal tabela
        if len(tabela) >= 2:
            colunas = max(len(l) for l in tabela)
            saida.append({"tipo": "tabela", "linhas": [l + [""] * (colunas - len(l)) for l in tabela], "colunas": colunas})
        else:
            saida.extend({"tipo": "p", "texto": negrito(" | ".join(l))} for l in tabela)
        tabela = []

    for linha in (texto or "").split("\n"):
        if "|" in linha and len(_celulas(linha)) >= 2:
            if not re.fullmatch(r"[\s|:-]+", linha):
                tabela.append(_celulas(linha))
            continue
        fechar()
        if linha.strip():
            saida.append({"tipo": "p", "texto": negrito(linha)})
    fechar()
    return saida


def _linhas_da_vista(linhas: list[dict], t: dict, pessoas: int) -> list[dict]:
    """As linhas escritas; antes do primeiro serviço adicional entra a linha de título "Serviços adicionais"."""
    saida, abriu = [], False
    for l in linhas:
        if l.get("adicional") and not abriu:
            abriu = True
            if any(not x.get("adicional") for x in linhas):
                saida.append({"descricao": "Serviços adicionais", "por_pessoa": "", "total": "", "titulo": True})
        saida.append({"descricao": l["descricao"], "por_pessoa": dinheiro(l["por_pessoa"]), "titulo": False,
                      "total": dinheiro(total_linha(l, t)) + (f" (para {l['pessoas']} pessoa{'s' if l['pessoas'] != 1 else ''})"
                                                               if l["pessoas"] and l["pessoas"] != pessoas and l["por_pessoa"] is not None else "")})
    return saida


def vista(c: dict) -> dict:
    """O que a proposta mostra, já escrito (seções vazias somem)."""
    grupos = []
    for gi, g in enumerate(c["voos"]["grupos"]):
        trechos = [{**descrever_trecho(t), "g": gi, "t": ti, "versao": versao_trecho(t), "dados": t,
                    "rodape": bool(detalhe_conexoes(t) or t["voo"] or t["aeronave"]), "cartao": dados_cartao(t)}
                   for ti, t in enumerate(g["trechos"])]
        prints = g["prints"] if g["mostrar_prints"] else []
        if g["titulo"] or g["texto"] or prints or trechos:
            grupos.append({"titulo": g["titulo"], "texto": paragrafos(g["texto"]), "prints": prints, "trechos": trechos})
    hoteis = [{"i": i, "versao": versao_trecho(h), "dados": h, "titulo": titulo_hotel(h), "periodo": periodo_hotel(h), "nome": h["nome"], "cidade": h["cidade"], "estrelas": h["estrelas"],
               "nota": h["nota"], "nota_texto": nota_texto(h["nota"]), "itens": itens_hotel(h), "descricao": paragrafos(h["descricao"]), "fotos": h["fotos"],
               "mapa": h["mapa"], "site": h["site"], "noites": noites(h)}
              for i, h in enumerate(c["hoteis"]["itens"]) if h["nome"]]
    tabelas = []
    for t in c["valores"]["tabelas"]:
        linhas = [l for l in t["linhas"] if l["descricao"] or l["por_pessoa"] is not None]
        # imagens das linhas (ex.: a cobertura do seguro): embaixo da tabela, cada uma com o nome da linha
        anexos = [{"descricao": l["descricao"] or "Imagem", "imagens": l["imagens"]}
                  for l in t["linhas"] if l.get("imagens")]
        if not linhas and not anexos:
            continue
        soma = contas(t)
        pessoas = t["pessoas"]
        # O total aparece (coluna e linha do total, na página, no PDF e no Word) sempre que não é igual à soma
        # por pessoa: tabela para mais de uma pessoa, ou alguma linha com o seu próprio número de pessoas (a
        # tabela pode estar com 1 pessoa e as linhas dos hotéis com 2). É o mesmo "Total" que o editor mostra.
        mostra_total = pessoas > 1 or any((l["pessoas"] or pessoas) > 1 for l in linhas if l["por_pessoa"] is not None)
        tabelas.append({
            "titulo": t["titulo"], "texto": paragrafos(t["texto"]), "pessoas": pessoas,
            "coluna_total": f"Total para {pessoas} pessoas" if pessoas > 1 else "Total",
            "mostra_total": mostra_total,
            "linhas": _linhas_da_vista(linhas, t, pessoas) if linhas else [], "anexos": anexos,
            "rotulo_total": t["rotulo_total"], "por_pessoa": dinheiro(soma["por_pessoa"]),
            "total": dinheiro(soma["total"]) if mostra_total else "",
        })
    return {
        "titulo": c["titulo"], "cliente": c["cliente"], "apresentacao": paragrafos(c["apresentacao"]),
        "voos": {"texto": paragrafos(c["voos"]["texto"]), "grupos": grupos},
        "hoteis": {"texto": paragrafos(c["hoteis"]["texto"]), "itens": hoteis},
        "extras": [{"titulo": x["titulo"] or "Serviço", "blocos": blocos(x["texto"]), "imagens": x["imagens"]}
                   for x in c.get("extras", []) if x["titulo"] or x["texto"] or x["imagens"]],
        "valores": tabelas, "observacoes": paragrafos(c["observacoes"]),
        "observacoes_prints": c.get("observacoes_prints", []), "observacoes_blocos": blocos(c["observacoes"]),
    }


# ---------------------------------------------------------------- montar a tabela de valores


def linhas_sugeridas(c: dict) -> list[str]:
    """As linhas que a proposta pede: o voo de cada grupo e cada hotel (para a tabela de valores)."""
    linhas = []
    for g in c["voos"]["grupos"]:
        ts = g["trechos"]
        if not ts:
            continue
        tipos = {t["tipo"] for t in ts}
        a, b = ts[0]["origem"] or ts[0]["origem_codigo"], ts[0]["destino"] or ts[0]["destino_codigo"]
        if {"Ida", "Volta"} <= tipos:
            linhas.append(f"Voo ida e volta, {a} – {b}" if a and b else "Voo ida e volta")
        else:
            for t in ts:
                o, d = t["origem"] or t["origem_codigo"], t["destino"] or t["destino_codigo"]
                nome = {"Ida": "Voo ida", "Volta": "Voo volta"}.get(t["tipo"], "Voo")
                linhas.append(f"{nome}, {o} – {d}" + (f", {dia(t['data'])}" if t["data"] else ""))
    for h in c["hoteis"]["itens"]:
        if h["nome"]:
            linhas.append(h["nome"] + (f", {dia(h['entrada'])} a {dia(h['saida'])}" if h["entrada"] and h["saida"] else ""))
    return linhas


def montar_valores(c: dict, n_tabela: int = 0) -> dict:
    """Põe na tabela as linhas que faltam (voos e hotéis), sem mexer nas que já têm valor."""
    c = copia(c)
    tabela = c["valores"]["tabelas"][n_tabela]
    existentes = {l["descricao"] for l in tabela["linhas"]}
    vazias = [l for l in tabela["linhas"] if not l["descricao"] and l["por_pessoa"] is None and not l.get("imagens")]
    tabela["linhas"] = [l for l in tabela["linhas"] if l not in vazias]
    for descricao in linhas_sugeridas(c):
        if descricao not in existentes:
            tabela["linhas"].append({"descricao": descricao, "por_pessoa": None, "pessoas": None})
    return normalizar(c)
