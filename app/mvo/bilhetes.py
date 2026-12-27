"""Bilhetes: consulta da reserva no site da companhia (pelo robô de reservas) e os dados do bilhete.

Como funciona:
1. No MVO alguém pede: localizador + companhia (LA, G3, AD) + sobrenome + origem. Vira uma ConsultaReserva "pendente".
2. O robô de reservas (pasta robo/, roda num computador da agência) pergunta ao MVO se há pedido, abre o site da
   companhia no Chrome daquele computador, lê a reserva e devolve os dados neste formato (RESERVA):

   {"situacao": "confirmada",
    "trechos": [{"tipo": "ida", "voos": [{"numero": "LA3456", "origem": "FOR", "destino": "GRU",
                 "partida": "2026-12-10T05:30", "chegada": "2026-12-10T08:55",
                 "operado_por": "LATAM", "cabine": "Economy"}]}],
    "passageiros": [{"nome": "STEFANY COSTA", "bilhete": "9572...", "item_pessoal": 1, "bagagem_mao": 1,
                     "bagagem_despachada": 0}]}

3. O MVO guarda, liga com a emissão do mesmo localizador (se houver) e gera o PDF do bilhete.

Se o site pedir captcha ou outra verificação, o robô NÃO tenta passar: devolve "ajuda" e alguém consulta na mão.
O robô entra com um token próprio (Configurações → Robô de reservas); o MVO guarda só o hash dele.
"""
import hashlib
import json
import logging
import re
import secrets
import threading
from datetime import datetime, timedelta

import httpx

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from ..config import settings
from ..models_mvo import COMPANHIAS_BILHETE, OUTRAS_COMPANHIAS, ConsultaReserva, Emissao
from ..servicos import gravar_estado, ler_estado

# páginas oficiais de "Minhas viagens" (o cliente confere a reserva por elas; vão no bilhete)
PAGINA_RESERVA = {
    "LA": "https://www.latamairlines.com/br/pt/minhas-viagens",
    "G3": "https://b2c.voegol.com.br/minhas-viagens/encontrar-viagem",
    "AD": "https://www.voeazul.com.br/br/pt/home/minhas-viagens",
}
# códigos que as pessoas digitam para cada companhia
APELIDOS = {"LA": "LA", "JJ": "LA", "LATAM": "LA", "TAM": "LA", "G3": "G3", "GOL": "G3", "SMILES": "G3",
            "AD": "AD", "AZUL": "AD", "TUDOAZUL": "AD"}

TEMPO_LENDO = timedelta(minutes=5)     # robô pegou e sumiu: volta para a fila
ROBO_ONLINE = timedelta(minutes=2)     # o robô pergunta a cada poucos segundos; sem notícia há 2 min = desligado
MAX_TENTATIVAS = 3

CHAVE_TOKEN, CHAVE_VISTO, CHAVE_MAQUINA, CHAVE_VERSAO = ("robo:token_hash", "robo:visto_em", "robo:maquina",
                                                        "robo:versao")


log = logging.getLogger(__name__)
NUVEM = "GitHub Actions"              # nome que o robô da nuvem manda no cabeçalho X-Robo-Maquina
ROBO_NUVEM_ATIVO = timedelta(minutes=20)  # a nuvem passa a cada 10 min: sem notícia há 20 min = parado


class PedidoInvalido(ValueError):
    pass


# ---------------------------------------------------------------- pedido


def normalizar_pedido(localizador: str, companhia: str, sobrenome: str, origem: str) -> dict:
    loc = re.sub(r"[^A-Z0-9]", "", (localizador or "").upper())
    if not 5 <= len(loc) <= 8:
        raise PedidoInvalido("O localizador tem 6 letras/números (ex.: DZUBSZ).")
    cia = APELIDOS.get(re.sub(r"[^A-Z0-9]", "", (companhia or "").upper()))
    if not cia:
        raise PedidoInvalido("Escolha a companhia: LATAM (LA), GOL (G3) ou Azul (AD).")
    nome = re.sub(r"\s+", " ", (sobrenome or "").strip())[:80]
    if len(nome) < 2:
        raise PedidoInvalido("Digite o sobrenome do passageiro, como está na passagem.")
    org = re.sub(r"[^A-Z]", "", (origem or "").upper())
    if org and len(org) != 3:
        raise PedidoInvalido("A origem é o código do aeroporto, com 3 letras (ex.: FOR).")
    return {"localizador": loc, "companhia": cia, "sobrenome": nome, "origem": org or None}


def emissao_do_localizador(db: Session, localizador: str) -> Emissao | None:
    return db.scalar(select(Emissao).where(func.upper(Emissao.localizador) == localizador.upper(),
                                           Emissao.status != "cancelada").order_by(Emissao.id.desc()).limit(1))


def pedir(db: Session, localizador: str, companhia: str, sobrenome: str, origem: str, usuario) -> ConsultaReserva:
    p = normalizar_pedido(localizador, companhia, sobrenome, origem)
    # o mesmo pedido ainda na fila: não duplica
    aberta = db.scalar(select(ConsultaReserva).where(
        ConsultaReserva.localizador == p["localizador"], ConsultaReserva.companhia == p["companhia"],
        ConsultaReserva.status.in_(("pendente", "lendo"))).limit(1))
    if aberta:
        return aberta
    emissao = emissao_do_localizador(db, p["localizador"])
    c = ConsultaReserva(**p, emissao_id=emissao.id if emissao else None,
                        pedido_por=getattr(usuario, "nome", None), pedido_por_id=getattr(usuario, "id", None))
    db.add(c)
    db.commit()
    chamar_robo_nuvem()
    return c


def chamar_robo_nuvem() -> None:
    """Acorda o robô no GitHub Actions na hora (se o token estiver no Render). Em segundo plano: não segura a tela."""
    if not settings.github_token_robo or not settings.github_repo:
        return

    def chamar():
        try:
            r = httpx.post(f"https://api.github.com/repos/{settings.github_repo}/dispatches", timeout=15,
                           headers={"Authorization": f"Bearer {settings.github_token_robo}",
                                    "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"},
                           json={"event_type": "bilhete"})
            if r.status_code >= 300:
                log.warning("GitHub não chamou o robô: %s %s", r.status_code, r.text[:200])
        except httpx.HTTPError as e:
            log.warning("GitHub não chamou o robô: %s", e)

    threading.Thread(target=chamar, daemon=True).start()


def pendentes(db: Session) -> int:
    return db.scalar(select(func.count()).select_from(ConsultaReserva).where(
        ConsultaReserva.status.in_(("pendente", "lendo")))) or 0


def companhia_da_emissao(e: Emissao) -> str | None:
    """LA/G3/AD a partir da companhia ou do programa da emissão (LATAM Pass → LA, Smiles → G3, Azul Fidelidade → AD)."""
    texto = f"{e.companhia or ''} {e.programa or ''}".upper()
    for chave, cod in (("LATAM", "LA"), ("TAM", "LA"), ("SMILES", "G3"), ("GOL", "G3"), ("AZUL", "AD")):
        if chave in texto:
            return cod
    return None


def link_da_emissao(e: Emissao) -> str | None:
    """Atalho "Gerar bilhete" na emissão: abre Bilhetes com localizador, companhia, sobrenome e origem preenchidos."""
    if not e.localizador or e.status == "cancelada":
        return None
    from urllib.parse import urlencode
    nome = (e.passageiros[0].nome if e.passageiros else e.cliente_nome) or ""
    sobrenome = nome.strip().split()[-1] if nome.strip() else ""
    return "/bilhetes?" + urlencode({"localizador": e.localizador, "companhia": companhia_da_emissao(e) or "",
                                     "sobrenome": sobrenome, "origem": e.origem or ""})


def repetir(db: Session, c: ConsultaReserva) -> None:
    c.status, c.mensagem, c.iniciado_em, c.concluido_em, c.tentativas = "pendente", None, None, None, 0
    db.commit()
    chamar_robo_nuvem()


# ---------------------------------------------------------------- robô: token e presença


def _hash(texto: str) -> str:
    return hashlib.sha256(texto.encode()).hexdigest()


def gerar_token(db: Session) -> str:
    """Token novo para o robô (o anterior para de valer). Aparece uma vez na tela; o banco guarda só o hash."""
    token = "mvo_robo_" + secrets.token_urlsafe(32)
    gravar_estado(db, CHAVE_TOKEN, _hash(token))
    db.commit()
    return token


def token_valido(db: Session, token: str | None) -> bool:
    guardado = ler_estado(db, CHAVE_TOKEN)
    return bool(token and guardado and secrets.compare_digest(_hash(token), guardado))


def tem_token(db: Session) -> bool:
    return bool(ler_estado(db, CHAVE_TOKEN))


def desligar_token(db: Session) -> None:
    gravar_estado(db, CHAVE_TOKEN, "")
    db.commit()


def marcar_visto(db: Session, maquina: str | None, versao: str | None) -> None:
    gravar_estado(db, CHAVE_VISTO, datetime.now().isoformat(timespec="seconds"))
    if maquina:
        gravar_estado(db, CHAVE_MAQUINA, maquina[:80])
    if versao:
        gravar_estado(db, CHAVE_VERSAO, versao[:20])


def situacao_robo(db: Session) -> dict:
    try:
        visto = datetime.fromisoformat(ler_estado(db, CHAVE_VISTO) or "")
    except ValueError:
        visto = None
    maquina = ler_estado(db, CHAVE_MAQUINA)
    na_nuvem = maquina == NUVEM
    return {"configurado": tem_token(db), "visto_em": visto, "nuvem": na_nuvem,
            "chamada_na_hora": bool(settings.github_token_robo),
            "online": bool(visto and datetime.now() - visto < (ROBO_NUVEM_ATIVO if na_nuvem else ROBO_ONLINE)),
            "maquina": maquina, "versao": ler_estado(db, CHAVE_VERSAO)}


# ---------------------------------------------------------------- robô: pegar pedido e devolver resultado


def proximo(db: Session) -> ConsultaReserva | None:
    """O pedido mais antigo na fila (ou um que o robô pegou e não devolveu há mais de 5 minutos)."""
    limite = datetime.now() - TEMPO_LENDO
    c = db.scalar(select(ConsultaReserva).where(or_(
        ConsultaReserva.status == "pendente",
        (ConsultaReserva.status == "lendo") & (ConsultaReserva.iniciado_em < limite),
    )).order_by(ConsultaReserva.criado_em).limit(1).with_for_update(skip_locked=True))
    if not c:
        return None
    if c.tentativas >= MAX_TENTATIVAS:
        c.status, c.mensagem, c.concluido_em = "erro", "O robô tentou 3 vezes e não conseguiu.", datetime.now()
        db.commit()
        return proximo(db)
    c.status, c.iniciado_em, c.tentativas = "lendo", datetime.now(), c.tentativas + 1
    db.commit()
    return c


def pedido_para_robo(c: ConsultaReserva) -> dict:
    return {"id": c.id, "localizador": c.localizador, "companhia": c.companhia, "sobrenome": c.sobrenome,
            "origem": c.origem, "pagina": PAGINA_RESERVA.get(c.companhia)}


# o site derrubou a conexão do robô (é como ele barra robôs sem mostrar captcha): não é defeito, precisa de uma pessoa
_BLOQUEIOS = ("ERR_HTTP2_PROTOCOL_ERROR", "ERR_CONNECTION_RESET", "ERR_CONNECTION_CLOSED", "ERR_EMPTY_RESPONSE",
              "ERR_QUIC_PROTOCOL_ERROR", "ERR_ABORTED", "TimeoutError", "Timeout ")
COMO_RESOLVER = ("Abra a reserva no computador virtual do MVO e clique no botão laranja MVO na barra do navegador "
                 "(ou envie os prints aqui).")


def robo_barrado(mensagem: str | None) -> bool:
    return any(sinal in (mensagem or "") for sinal in _BLOQUEIOS)


def registrar_resultado(db: Session, c: ConsultaReserva, corpo: dict) -> None:
    if c.status == "pronta" and (reserva(c) or {}).get("fonte") == "print":
        return   # a equipe já gerou pelo print: o robô (barrado ou atrasado) não sobrescreve
    situacao = corpo.get("status")
    if situacao == "pronta":
        dados = limpar_reserva(corpo.get("dados") or {})
        if not dados["trechos"]:
            raise PedidoInvalido("A reserva veio sem voos.")
        c.dados, c.mensagem, c.status = json.dumps(dados, ensure_ascii=False), None, "pronta"
    elif situacao == "erro" and robo_barrado(corpo.get("mensagem")):
        c.status = "ajuda"
        c.mensagem = f"O site da {nome_companhia(c.companhia)} bloqueou o robô. {COMO_RESOLVER}"
    elif situacao in ("nao_encontrada", "ajuda", "erro"):
        c.status, c.mensagem = situacao, str(corpo.get("mensagem") or "")[:500] or None
        if situacao == "ajuda" and c.mensagem and "botão laranja" not in c.mensagem:
            c.mensagem = f"{c.mensagem[:300]} {COMO_RESOLVER}"
    else:
        raise PedidoInvalido("status deve ser pronta, nao_encontrada, ajuda ou erro.")
    c.concluido_em = datetime.now()
    if c.emissao_id is None:
        e = emissao_do_localizador(db, c.localizador)
        c.emissao_id = e.id if e else None
    db.commit()


# ---------------------------------------------------------------- dados da reserva (o que o robô devolve)


def _texto(v, n: int) -> str | None:
    v = re.sub(r"\s+", " ", str(v)).strip() if v is not None else ""
    return v[:n] or None


def _iata(v) -> str | None:
    """'CGH' → CGH; 'São Paulo (Congonhas)' → CGH; 'Vitoria (Eurico De Aguiar Salles)' → VIX; 'Lisboa (LIS)' → LIS.
    Os comprovantes da LATAM e de outras companhias às vezes trazem só a cidade e o aeroporto, sem o código."""
    texto = str(v or "").strip()
    if not texto:
        return None
    codigo = re.sub(r"[^A-Z]", "", texto.upper())
    if len(codigo) == 3 and len(texto) <= 5:
        return codigo
    from .. import aeroportos
    achado = re.search(r"\b([A-Z]{3})\b", texto)          # "Lisboa (LIS)" / "GRU - Guarulhos"
    if achado and achado.group(1) in aeroportos.AEROPORTOS:
        return achado.group(1)
    dentro = re.findall(r"\(([^)]*)\)", texto)              # nome do aeroporto entre parênteses
    fora = re.sub(r"\([^)]*\)", " ", texto)
    candidatos = dentro + [fora] + re.split(r"[-–/,]", fora)
    for c in candidatos:
        r = aeroportos.resolver(c.strip())
        if r:
            return r
    return None


def _quando(v) -> str | None:
    """Data e hora no formato 2026-12-10T05:30 (sem fuso: a hora local do aeroporto, como no site)."""
    if not v:
        return None
    texto = str(v).strip()
    try:
        return datetime.fromisoformat(texto.replace("Z", "")[:19]).strftime("%Y-%m-%dT%H:%M")
    except ValueError:
        pass
    # como aparece nos comprovantes: 23/04/27 07:05, 23/04/2027 às 07h05, 23-04-2027T07:05
    m = re.match(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{2}|\d{4})\D+(\d{1,2})[:h](\d{2})", texto)
    if not m:
        return None
    dia, mes, ano, hora, minuto = (int(x) for x in m.groups())
    ano += 2000 if ano < 100 else 0
    try:
        return datetime(ano, mes, dia, hora, minuto).strftime("%Y-%m-%dT%H:%M")
    except ValueError:
        return None


def _inteiro(v) -> int | None:
    try:
        return max(0, min(int(v), 9))
    except (TypeError, ValueError):
        return None


def sem_trechos_repetidos(trechos: list[dict]) -> list[dict]:
    """Tira os trechos e voos repetidos (o mesmo voo lido de dois prints, ou a ida mostrada duas vezes: uma como
    "1 parada" resumida e outra com as conexões). Um voo é o mesmo quando sai do mesmo aeroporto, para o mesmo
    destino, na mesma hora. Fica a versão mais completa (a que mostra as conexões)."""
    def chave(v):
        return v["origem"], v["destino"], (v["partida"] or "")[:16]

    def ponta(t):   # de onde sai, para onde vai e quando: o trecho inteiro
        return t["voos"][0]["origem"], t["voos"][-1]["destino"], (t["voos"][0]["partida"] or "")[:16]

    # as versões com mais voos primeiro (as conexões valem mais que o resumo), sem perder a ordem de chegada
    ordem = sorted(range(len(trechos)), key=lambda i: (-len(trechos[i]["voos"]), i))
    vistos, pontas, fica = set(), set(), {}
    for i in ordem:
        t = trechos[i]
        if ponta(t) in pontas:
            continue   # o mesmo trecho de novo (resumido ou igual)
        voos = [v for n, v in enumerate(t["voos"]) if chave(v) not in vistos and chave(v) not in {chave(x) for x in t["voos"][:n]}]
        if not voos:
            continue
        vistos.update(chave(v) for v in voos)
        pontas.add(ponta(t))
        pontas.add((voos[0]["origem"], voos[-1]["destino"], (voos[0]["partida"] or "")[:16]))
        fica[i] = {**t, "voos": voos}
    saida = [fica[i] for i in sorted(fica)][:6]
    for n, t in enumerate(saida):   # depois de tirar os repetidos: um trecho só é ida; o segundo de volta continua volta
        if len(saida) == 1:
            t["tipo"] = "ida"
    return saida


def limpar_reserva(bruto: dict) -> dict:
    """Confere e limpa o que o robô mandou: só os campos esperados, tamanhos limitados, datas e códigos válidos."""
    trechos = []
    for t in (bruto.get("trechos") or [])[:12]:
        voos = []
        for v in (t.get("voos") or [])[:6]:
            voo = {"numero": _texto(v.get("numero"), 10), "origem": _iata(v.get("origem")),
                   "destino": _iata(v.get("destino")), "partida": _quando(v.get("partida")),
                   "chegada": _quando(v.get("chegada")), "operado_por": _texto(v.get("operado_por"), 60),
                   "cabine": _texto(v.get("cabine"), 30)}
            if voo["origem"] and voo["destino"] and voo["partida"]:
                voos.append(voo)
        if voos:
            tipo = t.get("tipo") if t.get("tipo") in ("ida", "volta") else ("ida" if not trechos else "volta")
            trecho = {"tipo": tipo, "voos": voos}
            paradas = _inteiro(t.get("paradas"))
            if paradas is not None and paradas >= len(voos) - 1:
                trecho["paradas"] = paradas     # ex.: "1 parada" sem o aeroporto da conexão na tela
            if _texto(t.get("duracao"), 12):
                trecho["duracao"] = _texto(t.get("duracao"), 12)
            trechos.append(trecho)
    trechos = sem_trechos_repetidos(trechos)
    passageiros, nomes = [], set()
    for p in (bruto.get("passageiros") or [])[:18]:
        nome = _texto(p.get("nome"), 120)
        if nome and " ".join(nome.upper().split()) in nomes:
            continue   # o mesmo passageiro em dois prints
        if nome and len(passageiros) < 9:
            nomes.add(" ".join(nome.upper().split()))
            passageiros.append({"nome": nome.upper(), "bilhete": _texto(p.get("bilhete"), 20),
                                "item_pessoal": _inteiro(p.get("item_pessoal")),
                                "bagagem_mao": _inteiro(p.get("bagagem_mao")),
                                "bagagem_despachada": _inteiro(p.get("bagagem_despachada"))})
    limpa = {"situacao": _texto(bruto.get("situacao"), 30) or "confirmada", "trechos": trechos,
             "passageiros": passageiros}
    if isinstance(bruto.get("checkin_aberto"), bool):   # o robô viu (ou não) o botão de check-in na reserva
        limpa["checkin_aberto"] = bruto["checkin_aberto"]
    return limpa


def reserva(c: ConsultaReserva) -> dict | None:
    try:
        dados = json.loads(c.dados) if c.dados else None
    except ValueError:
        return None
    try:   # bilhetes gravados antes de 10/12 podem ter o mesmo trecho duas vezes: saem na leitura
        if isinstance(dados, dict) and dados.get("trechos"):
            dados["trechos"] = sem_trechos_repetidos(dados["trechos"])
    except (KeyError, TypeError, IndexError):
        pass
    return dados


def nome_companhia(codigo: str) -> str:
    return COMPANHIAS_BILHETE.get(codigo) or OUTRAS_COMPANHIAS.get(codigo, codigo)


def codigo_companhia(texto: str) -> str | None:
    """'Avianca' → AV, 'LATAM' → LA, 'AV' → AV."""
    limpo = re.sub(r"[^A-Z0-9]", "", (texto or "").upper())
    if not limpo:
        return None
    if limpo in APELIDOS:
        return APELIDOS[limpo]
    if len(limpo) == 2:
        return limpo
    if len(limpo) < 3:
        return None
    for cod, nome in {**COMPANHIAS_BILHETE, **OUTRAS_COMPANHIAS}.items():
        chave = re.sub(r"[^A-Z0-9]", "", nome.upper())
        if chave in limpo or limpo in chave:
            return APELIDOS.get(cod, cod)
    return None


# ---------------------------------------------------------------- reserva lida de um print (quando o robô é barrado)

ESQUEMA_PRINT = {
    "type": "OBJECT",
    "properties": {
        "e_reserva": {"type": "BOOLEAN", "description": "false se o arquivo não mostra uma reserva de voo"},
        "localizador": {"type": "STRING", "description": "localizador = 'Código da reserva' / 'Código de reserva' / "
                                                        "'Reserva' / 'PNR' / 'Booking code': 5 a 8 letras/números, ex.: "
                                                        "YFDYKE, DZUBSZ. NÃO é o 'Nº de orden'/'Nº do pedido' (ex.: "
                                                        "LA9575277XOSV) nem o número do bilhete (13 dígitos)"},
        "codigos": {"type": "ARRAY", "description": "todos os códigos que aparecem com o rótulo ao lado",
                    "items": {"type": "OBJECT", "properties": {"rotulo": {"type": "STRING"}, "valor": {"type": "STRING"}}}},
        "companhia": {"type": "STRING", "description": "nome da companhia aérea da reserva (ex.: LATAM, GOL, Azul, Avianca)"},
        "companhia_codigo": {"type": "STRING", "description": "código IATA de 2 letras da companhia (LA, G3, AD, AV...)"},
        "trechos": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
            "tipo": {"type": "STRING", "enum": ["ida", "volta"]},
            "paradas": {"type": "INTEGER", "description": "número de paradas/conexões do trecho (0 = direto)"},
            "duracao": {"type": "STRING", "description": "duração total do trecho como aparece, ex.: 14h10m"},
            "voos": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
                "numero": {"type": "STRING", "description": "código da cia + número, ex.: LA3456"},
                "origem": {"type": "STRING", "description": "código IATA de 3 letras do aeroporto (se a tela mostrar só a cidade "
                                                         "e o aeroporto, converta: São Paulo (Congonhas) = CGH, "
                                                         "Guarulhos = GRU, Vitória = VIX)"},
                "destino": {"type": "STRING", "description": "código IATA de 3 letras do aeroporto (converta o nome, como na origem)"},
                "partida": {"type": "STRING", "description": "AAAA-MM-DDTHH:MM (hora local do aeroporto)"},
                "chegada": {"type": "STRING", "description": "AAAA-MM-DDTHH:MM (hora local do aeroporto)"},
                "operado_por": {"type": "STRING"},
                "cabine": {"type": "STRING", "description": "ex.: Economy, Premium Economy, Light, Plus"}}}}}}},
        "passageiros": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
            "nome": {"type": "STRING", "description": "nome completo; 'SILVA/MARIA' vira 'MARIA SILVA'"},
            "bilhete": {"type": "STRING", "description": "número do bilhete eletrônico (e-ticket)"},
            "item_pessoal": {"type": "INTEGER"},
            "bagagem_mao": {"type": "INTEGER"},
            "bagagem_despachada": {"type": "INTEGER"}}}},
    },
    "required": ["e_reserva", "trechos"],
}
INSTRUCOES_PRINT = (
    "Os arquivos são prints (ou PDF/e-mail) de UMA reserva de passagem aérea, em várias partes: um print pode ter o "
    "código da reserva, outro os voos, outro os passageiros. Junte tudo numa reserva só. Extraia os dados exatamente "
    "como aparecem; não invente nada. Regras:\n"
    "- a companhia pode ser qualquer uma (LATAM, GOL, Azul, Avianca, Copa, TAP...);\n"
    "- cada voo é uma decolagem: se a tela mostra as conexões, cada uma é um voo no mesmo trecho; se mostra só "
    "'1 parada' sem dizer onde, faça UM voo da origem ao destino final do trecho e ponha paradas=1;\n"
    "- o trecho de retorno tem tipo 'volta';\n"
    "- origem e destino SEMPRE em código IATA de 3 letras, mesmo quando a tela só mostra o nome da cidade/aeroporto;\n"
    "- datas como 23/04/27 são dia/mês/ano (2027);\n"
    "- partida e chegada em AAAA-MM-DDTHH:MM (hoje é {hoje}; se o ano não aparecer, use o próximo em que a data cai); "
    "se a chegada for no dia seguinte (madrugada, voo longo), use a data do dia seguinte;\n"
    "- tarifa/família (Light, Plus, Basic, Economy...) vai em cabine; 'Operado pela X' vai em operado_por;\n"
    "- o mesmo passageiro em vários prints aparece uma vez só; ignore número de fidelidade;\n"
    "- bagagens: quantidade de cada tipo por passageiro, só se aparecer (senão deixe vazio);\n"
    "- e_reserva=false se nenhum arquivo for uma reserva de voo.\n"
)
TIPOS_PRINT = {"image/jpeg", "image/png", "image/webp", "application/pdf"}


def ler_print(arquivo: bytes | None = None, mime: str = "", texto: str | None = None, cliente_http=None,
              arquivos: list[tuple[bytes, str]] | None = None) -> dict | None:
    """A IA lê os prints/PDF/texto da reserva (vários de uma vez) e devolve no formato do robô (None se não for)."""
    import base64
    from datetime import date

    from .. import ia

    partes = [{"text": INSTRUCOES_PRINT.format(hoje=date.today().strftime("%d/%m/%Y"))}]
    if texto:
        partes.append({"text": "Texto da reserva:\n" + texto[:30000]})
    lista = list(arquivos or []) + ([(arquivo, mime)] if arquivo else [])
    for n, (dados, tipo) in enumerate(lista, 1):
        if len(lista) > 1:
            partes.append({"text": f"Arquivo {n} de {len(lista)}:"})
        partes.append({"inline_data": {"mime_type": tipo, "data": base64.b64encode(dados).decode()}})
    lido = ia.gerar_json(partes, ESQUEMA_PRINT, cliente_http=cliente_http)
    if not isinstance(lido, dict) or lido.get("e_reserva") is False:
        return None
    for p in lido.get("passageiros") or []:
        nome = str(p.get("nome") or "")
        if "/" in nome:   # SOBRENOME/NOME, como as companhias escrevem
            sobrenome, primeiro = nome.split("/", 1)
            p["nome"] = f"{primeiro.strip()} {sobrenome.strip()}"
    return lido


ROTULOS_LOCALIZADOR = ("CODIGO DA RESERVA", "CODIGO DE RESERVA", "LOCALIZADOR", "PNR", "BOOKING", "RESERVA")


def localizador_do_print(lido: dict) -> str | None:
    """O 'Código da reserva' (YFDYKE), nunca o 'Nº de orden' (LA9575277XOSV) nem o número do bilhete."""
    from ..aeroportos import sem_acento

    def valido(v) -> str | None:
        v = re.sub(r"[^A-Z0-9]", "", str(v or "").upper())
        return v if 5 <= len(v) <= 8 and not v.isdigit() else None

    loc = valido(lido.get("localizador"))
    if loc:
        return loc
    for rotulo in ROTULOS_LOCALIZADOR:    # a IA trouxe o código certo, mas na lista de códigos
        for c in lido.get("codigos") or []:
            if rotulo in sem_acento(str(c.get("rotulo") or "")).upper() and valido(c.get("valor")):
                return valido(c.get("valor"))
    return None


def criar_pelo_print(db: Session, lido: dict, companhia: str = "", usuario=None) -> ConsultaReserva:
    """Bilhete direto do print (sem pedir ao robô): localizador, companhia e sobrenome saem da própria reserva."""
    loc = localizador_do_print(lido)
    if not loc:
        raise PedidoInvalido("Não achei o localizador (código de 6 letras/números) no print. Mande um print em que "
                             "ele apareça, ou peça a consulta pelo localizador e envie o print na tela do bilhete.")
    cia = (codigo_companhia(companhia) or codigo_companhia(str(lido.get("companhia_codigo") or ""))
           or codigo_companhia(str(lido.get("companhia") or "")))
    if not cia:   # pelo número do primeiro voo (LA3456, G31234, AD4567, AV85)
        for t in lido.get("trechos") or []:
            for v in t.get("voos") or []:
                cia = cia or codigo_companhia(str(v.get("numero") or "").upper()[:2])
    if not cia:   # "Operado pela Avianca"
        for t in lido.get("trechos") or []:
            for v in t.get("voos") or []:
                cia = cia or codigo_companhia(str(v.get("operado_por") or ""))
    if not cia:
        raise PedidoInvalido("Não consegui saber a companhia pelo print: escolha a companhia e envie de novo.")
    nomes = [str(p.get("nome") or "").split() for p in lido.get("passageiros") or []]
    sobrenome = (nomes[0][-1] if nomes and nomes[0] else "")[:80] or "—"
    origem = next((_iata(v.get("origem")) for t in lido.get("trechos") or [] for v in t.get("voos") or []), None)
    c = db.scalar(select(ConsultaReserva).where(ConsultaReserva.localizador == loc, ConsultaReserva.companhia == cia)
                  .order_by(ConsultaReserva.id.desc()).limit(1))
    if c is None:
        c = ConsultaReserva(localizador=loc, companhia=cia, sobrenome=sobrenome.title(), origem=origem,
                            pedido_por=getattr(usuario, "nome", None), pedido_por_id=getattr(usuario, "id", None))
        db.add(c)
        db.flush()
    aplicar_print(db, c, lido)
    return c


def aplicar_print(db: Session, c: ConsultaReserva, lido: dict) -> None:
    """Grava a reserva lida do print como se o robô tivesse lido: a tela, o PDF e o envio funcionam igual."""
    dados = limpar_reserva(lido)
    if not dados["trechos"]:
        raise PedidoInvalido("Não achei voos com data e horário no arquivo. Confira se é a reserva.")
    dados["fonte"] = "print"
    c.dados, c.mensagem, c.status, c.concluido_em = json.dumps(dados, ensure_ascii=False), None, "pronta", datetime.now()
    if c.emissao_id is None:
        e = emissao_do_localizador(db, c.localizador)
        c.emissao_id = e.id if e else None
    db.commit()
