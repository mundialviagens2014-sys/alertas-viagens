"""Conferir os Pix da Stone pelo arquivo diário da API de Conciliação (confirmação na manhã seguinte).

A chave sai do Portal Stone (titular da conta): Perfil → Chaves de Autenticação → Criar chave → "API de Conciliação
Stone". Com ela, o MVO:
1. cadastra o endereço de aviso (webhook) na Stone, uma vez, ao salvar;
2. toda madrugada (a partir das 3h20) pede o arquivo de Pix do dia anterior — a Stone só gera depois das 3h;
3. a Stone avisa no webhook com o link do arquivo (CSV, separado por ";", valores em centavos); o MVO baixa e guarda
   cada Pix (identificador E2E, valor, devolução, pagador) em pix_stone;
4. os comprovantes que estavam "aguardando a Stone" são conferidos de novo: confirmado, não encontrado ou divergente.

Autenticação de cliente Stone: Basic com a chave como usuário e senha vazia, mais o cabeçalho x-user-type: client.
Documentação: https://conciliacao.stone.com.br/reference/overview-da-api-cliente-stone
"""
from __future__ import annotations

import base64
import csv
import hmac
import io
import json
import logging
import re
import secrets
import threading
from datetime import date, datetime, timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..cripto import cifrar, decifrar
from ..servicos import gravar_estado, ler_estado

log = logging.getLogger(__name__)

BASE = "https://conciliation.stone.com.br"
TEMPO = 30.0
TAMANHO_MAX = 30 * 1024 * 1024
TRANSPORTE_TESTE: httpx.BaseTransport | None = None   # os testes trocam por uma Stone de mentira
EM_FUNDO = True                                       # os testes processam o arquivo na hora
CHAVE = "financeiro:banco_stone_arquivo"
CAMPOS = ("chave", "documento", "recebedor", "token", "webhook", "webhook_em", "testado_em", "teste", "desde")
GUARDAR_DIAS = 45
HORA_DO_ARQUIVO = 3   # a Stone gera o arquivo do dia depois das 3h da manhã seguinte
HORA_SEGURA = 6       # ...mas o FAQ dela diz que só fica completo "a partir das 5h" (recomenda depois das 6h)


class ErroStone(Exception):
    pass


# ---------------------------------------------------------------- configuração

def _bruto(db: Session) -> dict:
    try:
        dados = json.loads(ler_estado(db, CHAVE) or "{}")
    except ValueError:
        dados = {}
    return dados if isinstance(dados, dict) else {}


def ler_config(db: Session) -> dict:
    bruto = _bruto(db)
    c = {k: str(bruto.get(k) or "") for k in CAMPOS}
    c["dias"] = bruto.get("dias") if isinstance(bruto.get("dias"), dict) else {}
    return c


def _gravar(db: Session, c: dict) -> None:
    gravar_estado(db, CHAVE, json.dumps(c, ensure_ascii=False))


def configurado(db: Session) -> bool:
    c = ler_config(db)
    return bool(c["chave"] and c["documento"])


def gravar(db: Session, chave: str, documento: str, recebedor: str) -> dict:
    """Guarda a chave (cifrada; em branco mantém a que já estava), o CNPJ/CPF da conta e a conta de recebimento."""
    c = ler_config(db)
    if chave.strip():
        limpa = chave.strip()
        if len(limpa) > 300 or re.search(r"\s", limpa):
            raise ErroStone("A chave não parece a do Portal Stone: copie de novo, sem espaços.")
        c["chave"], c["testado_em"], c["teste"] = cifrar(limpa), "", ""
    documento = re.sub(r"\D", "", documento or "")
    if documento and len(documento) not in (11, 14):
        raise ErroStone("O CNPJ (ou CPF) da conta Stone precisa ter 14 (ou 11) números.")
    if documento:
        c["documento"] = documento
    c["recebedor"] = (recebedor or "").strip()[:80]
    c["token"] = c["token"] or secrets.token_urlsafe(24)
    c["desde"] = c["desde"] or date.today().isoformat()
    _gravar(db, c)
    return c


def desligar(db: Session) -> None:
    _gravar(db, {})


# ---------------------------------------------------------------- falar com a Stone

def _cliente(c: dict) -> httpx.Client:
    chave = decifrar(c["chave"]) or ""
    basic = base64.b64encode(f"{chave}:".encode()).decode()
    return httpx.Client(base_url=BASE, timeout=TEMPO, transport=TRANSPORTE_TESTE,
                        headers={"Authorization": f"Basic {basic}", "x-user-type": "client",
                                 "Content-Type": "application/json", "Accept": "application/json"})


def _erro_http(r: httpx.Response, o_que: str) -> ErroStone:
    if r.status_code in (401, 403):
        return ErroStone(f"A Stone recusou a chave ao {o_que} ({r.status_code}): confira se a chave é da “API de "
                         "Conciliação Stone”, criada pelo titular, e o CNPJ da conta.")
    detalhe = ""
    try:
        corpo = r.json()
        erros = corpo.get("errors") if isinstance(corpo, dict) else None
        detalhe = "; ".join(f"{e.get('field') or ''} {e.get('message') or ''}".strip() for e in erros or []
                            if isinstance(e, dict))
        detalhe = detalhe or (str(corpo.get("message") or corpo.get("title") or "") if isinstance(corpo, dict) else "")
    except ValueError:
        pass
    detalhe = " ".join((detalhe or r.text or "").split())[:240]
    return ErroStone(f"A Stone respondeu {r.status_code} ao {o_que}" + (f" ({detalhe})" if detalhe else "") + ".")


def endereco_do_aviso(site: str, c: dict) -> str:
    return f"{site.rstrip('/')}/api/stone/pix/{c['token']}"


def cadastrar_aviso(db: Session, site: str) -> str:
    """Cadastra (ou troca) o webhook onde a Stone avisa que o arquivo ficou pronto. A Stone testa o endereço na hora
    (o MVO precisa responder em 3 s), então isso também confere a chave."""
    c = ler_config(db)
    if not configurado(db):
        raise ErroStone("Cole a chave da API de Conciliação e o CNPJ da conta Stone.")
    url = endereco_do_aviso(site, c)
    if not url.startswith("https://"):
        raise ErroStone("O MVO precisa estar num endereço https para a Stone avisar (configure o SITE_URL).")
    corpo = {"url": url}   # o segredo vai no próprio endereço (os "headers" opcionais a Stone pode recusar)
    try:
        with _cliente(c) as http:
            r = http.post("/v2/webhook", json=corpo)
            if r.status_code == 409:   # já tinha um: troca pelo deste MVO
                r = http.put("/v2/webhook", json=corpo)
    except httpx.HTTPError as falha:
        raise ErroStone(f"Sem resposta da Stone ({falha.__class__.__name__}). Tente de novo.") from falha
    if r.status_code not in (200, 201, 204):
        erro = _erro_http(r, "cadastrar o aviso")
        if r.status_code in (400, 404):   # a Stone testa o endereço antes de aceitar: quase sempre é ele
            erro = ErroStone(f"{erro} A Stone testou o endereço de aviso {url} e não recebeu resposta certa: ele "
                             "precisa ser o endereço https do MVO, aberto na internet.")
        raise erro
    c = ler_config(db)
    c["webhook"], c["webhook_em"] = url, datetime.now().strftime("%d/%m/%Y %H:%M")
    _gravar(db, c)
    return url


def pedir_arquivo(db: Session, dia: date) -> None:
    """Pede o arquivo de Pix de um dia. A Stone responde 202 e manda o link no webhook (em até 30 min)."""
    c = ler_config(db)
    try:
        with _cliente(c) as http:
            r = http.post(f"/v2/merchant/{c['documento']}/conciliation-file/pix/{dia.isoformat()}", content=b"{}")
    except httpx.HTTPError as falha:
        _marcar_dia(db, dia, "erro", erro=f"sem resposta ({falha.__class__.__name__})")
        raise ErroStone(f"Sem resposta da Stone ({falha.__class__.__name__}).") from falha
    if r.status_code not in (200, 201, 202):
        erro = _erro_http(r, f"pedir o arquivo de {dia:%d/%m}")
        _marcar_dia(db, dia, "erro", erro=str(erro))
        raise erro
    _marcar_dia(db, dia, "pedido")


def _marcar_dia(db: Session, dia: date, situacao: str, quantos: int | None = None, erro: str = "",
                extra: dict | None = None) -> None:
    """Guarda a situação do arquivo de um dia. `extra`: o que o arquivo trouxe (linhas, colunas não reconhecidas).
    As vezes que o arquivo já chegou ("v") e o que ele trouxe da última vez continuam guardados enquanto se pede de novo."""
    bruto = _bruto(db)
    dias = bruto.get("dias") if isinstance(bruto.get("dias"), dict) else {}
    antes = dias.get(dia.isoformat()) if isinstance(dias.get(dia.isoformat()), dict) else {}
    novo = {"s": situacao, "em": datetime.now().strftime("%d/%m/%Y %H:%M"),
            **({"n": quantos} if quantos is not None else {}), **({"erro": erro[:200]} if erro else {})}
    for campo in ("v", "b", "cab", "tam"):       # o que se sabe do último arquivo recebido
        if campo in antes:
            novo[campo] = antes[campo]
    if situacao != "recebido" and "n" in antes and quantos is None:
        novo["n"] = antes["n"]
    novo.update(extra or {})
    dias[dia.isoformat()] = novo
    limite = (date.today() - timedelta(days=GUARDAR_DIAS)).isoformat()
    bruto["dias"] = {k: v for k, v in sorted(dias.items()) if k >= limite}
    _gravar(db, bruto)


def dia_recebido(c: dict, dia: date) -> bool:
    return (c["dias"].get(dia.isoformat()) or {}).get("s") == "recebido"


def querer_dia(db: Session, dia: date) -> None:
    """Um comprovante deste dia espera o arquivo: a próxima rodada pede (mesmo antes da data de início)."""
    c = ler_config(db)
    if dia.isoformat() not in c["dias"]:
        _marcar_dia(db, dia, "esperando")


def _ha_mais_de(estado: dict, agora: datetime, tempo: timedelta) -> bool:
    try:
        return agora - datetime.strptime(estado["em"], "%d/%m/%Y %H:%M") >= tempo
    except (KeyError, ValueError):
        return True


def pedir_pendentes(db: Session, agora: datetime | None = None) -> list[date]:
    """A rodada da madrugada: pede os dias que ainda não chegaram (ontem e os que comprovantes esperam). Não pede de
    novo o que foi pedido há menos de 50 minutos."""
    if not configurado(db):
        return []
    agora = agora or datetime.now()
    c = ler_config(db)
    ultimo = agora.date() - timedelta(days=1 if agora.hour >= HORA_DO_ARQUIVO else 2)
    inicio = max(date.fromisoformat(c["desde"]) - timedelta(days=1) if c["desde"] else ultimo, ultimo - timedelta(days=6))
    dias = {inicio + timedelta(days=i) for i in range((ultimo - inicio).days + 1)}
    dias |= {date.fromisoformat(k) for k, v in c["dias"].items() if v.get("s") != "recebido"
             and date.fromisoformat(k) <= ultimo and date.fromisoformat(k) >= ultimo - timedelta(days=30)}
    # 22/12: "quando chega os arquivos vem vazio". A Stone diz que o arquivo do dia fica completo "a partir das 5h",
    # e o MVO pedia às 3h20: o que chegou vazio é pedido mais uma vez, depois das 6h e pelo menos 2 h depois.
    repetir = set()
    if agora.hour >= HORA_SEGURA:
        for k, v in c["dias"].items():
            d = date.fromisoformat(k)
            if (v.get("s") == "recebido" and not v.get("n") and int(v.get("v") or 1) < 2
                    and ultimo - timedelta(days=6) <= d <= ultimo and _ha_mais_de(v, agora, timedelta(hours=2))):
                repetir.add(d)
    dias |= repetir
    pedidos = []
    for dia in sorted(dias):
        estado = c["dias"].get(dia.isoformat()) or {}
        if estado.get("s") == "recebido" and dia not in repetir:
            continue
        if estado.get("s") == "pedido":
            try:
                if agora - datetime.strptime(estado["em"], "%d/%m/%Y %H:%M") < timedelta(minutes=50):
                    continue
            except (KeyError, ValueError):
                pass
        try:
            pedir_arquivo(db, dia)
            pedidos.append(dia)
        except ErroStone as erro:
            log.warning("Stone: arquivo de Pix de %s não pedido: %s", dia, erro)
            if "recusou a chave" in str(erro):
                break
    return pedidos


# ---------------------------------------------------------------- o aviso e o arquivo

def token_confere(c: dict, token: str) -> bool:
    return bool(c["token"]) and hmac.compare_digest(c["token"], token or "")


def ler_aviso(db: Session, dados: dict) -> tuple[date, str] | None:
    """O aviso da Stone: {"type": "pix", "url", "document", "referenceDate"}. Devolve (dia, url) do arquivo, ou None
    se for só a validação do endereço."""
    if not isinstance(dados, dict) or dados.get("type") != "pix":
        return None
    c = ler_config(db)
    if re.sub(r"\D", "", str(dados.get("document") or "")) not in ("", c["documento"]):
        raise ErroStone("Aviso de outro documento.")
    url = str(dados.get("url") or "")
    if not url.startswith("https://"):
        raise ErroStone("Aviso sem o link do arquivo.")
    try:
        dia = date.fromisoformat(str(dados.get("referenceDate") or "")[:10])
    except ValueError as falha:
        raise ErroStone("Aviso sem a data do arquivo.") from falha
    return dia, url


def _centavos(v) -> int:
    texto = str(v or "").strip().replace(",", ".")
    try:
        return int(round(float(texto))) if texto else 0
    except ValueError:
        return 0


COLUNA_E2E = "pix_transaction__e2e_id"


def _tabela(texto: str) -> tuple[list[str], list[dict]]:
    """O cabeçalho e as linhas do arquivo, qualquer que seja o separador (";", "," ou tab) e a caixa dos nomes."""
    texto = texto.lstrip("\ufeff").replace("\x00", "")
    primeira = next((ln for ln in texto.splitlines() if ln.strip()), "")
    separador = max(";,\t|", key=primeira.count) if primeira else ";"
    leitor = csv.reader(io.StringIO(texto), delimiter=separador)
    cabecalho: list[str] = []
    linhas = []
    for campos in leitor:
        if not any(c.strip() for c in campos):
            continue
        if not cabecalho:
            cabecalho = [c.strip().strip('"').lower() for c in campos]
            continue
        linhas.append({cabecalho[n]: v for n, v in enumerate(campos) if n < len(cabecalho)})
    return cabecalho, linhas


def analisar_csv(texto: str) -> tuple[list[dict], dict]:
    """Os Pix do arquivo (juntos por identificador: o Pix e o cancelamento vêm em linhas separadas) e o que o arquivo
    trouxe: quantas linhas de dados e, se o MVO não achou a coluna do identificador, os nomes das colunas — para
    separar "a Stone mandou vazio" de "o MVO não entendeu o arquivo"."""
    cabecalho, tabela = _tabela(texto)
    info = {"b": len(tabela)}
    if cabecalho and COLUNA_E2E not in cabecalho:
        info["cab"] = ";".join(cabecalho)[:300]
    por_e2e: dict[str, dict] = {}
    for linha in tabela:
        e2e = re.sub(r"[^A-Za-z0-9]", "", linha.get(COLUNA_E2E) or "").upper()
        if not e2e:
            continue
        p = por_e2e.setdefault(e2e, {"e2e": e2e, "centavos": 0, "cancelado": 0, "horario": None, "pagador": None})
        operacao = (linha.get("pix_transaction__detail__operation") or "").strip().lower()
        pago = _centavos(linha.get("pix_transaction__paid_amount")) or _centavos(linha.get("amount"))
        cancelado = _centavos(linha.get("pix_transaction__canceled_amount"))
        if operacao == "cancel" or (linha.get("status") or "").strip().lower() == "canceled":
            cancelado = cancelado or _centavos(linha.get("pix_transaction__detail__operation_amount"))
        p["centavos"] = max(p["centavos"], pago)
        p["cancelado"] = max(p["cancelado"], cancelado)
        p["horario"] = p["horario"] or (linha.get("created_at") or "").strip()[:40] or None
        p["pagador"] = p["pagador"] or (linha.get("pix_transaction__payer__name") or "").strip()[:160] or None
    return list(por_e2e.values()), info


def ler_csv(texto: str) -> list[dict]:
    return analisar_csv(texto)[0]


def processar_arquivo(db: Session, dia: date, url: str) -> int:
    """Baixa o arquivo do link do aviso, guarda os Pix e confere de novo os comprovantes que esperavam."""
    from ..models_mvo import PixStone

    try:
        with httpx.Client(timeout=60.0, transport=TRANSPORTE_TESTE, follow_redirects=True) as http:
            with http.stream("GET", url) as r:
                if r.status_code != 200:
                    raise ErroStone(f"O link do arquivo respondeu {r.status_code}.")
                partes, total = [], 0
                for parte in r.iter_bytes():
                    total += len(parte)
                    if total > TAMANHO_MAX:
                        raise ErroStone("O arquivo da Stone veio grande demais.")
                    partes.append(parte)
    except httpx.HTTPError as falha:
        _marcar_dia(db, dia, "erro", erro=f"download falhou ({falha.__class__.__name__})")
        db.commit()
        raise ErroStone("Não deu para baixar o arquivo da Stone.") from falha
    except ErroStone as erro:
        _marcar_dia(db, dia, "erro", erro=str(erro))
        db.commit()
        raise
    bruto = b"".join(partes)
    if bruto[:2] == b"\x1f\x8b":
        import gzip
        bruto = gzip.decompress(bruto)
    linhas, info = analisar_csv(bruto.decode("utf-8", "replace"))
    info["tam"] = len(bruto)
    info["v"] = int((ler_config(db)["dias"].get(dia.isoformat()) or {}).get("v") or 0) + 1
    if "cab" not in info:
        info["cab"] = ""
    existentes = {p.e2e: p for p in db.scalars(select(PixStone).where(PixStone.e2e.in_([x["e2e"] for x in linhas])))} \
        if linhas else {}
    for x in linhas:
        p = existentes.get(x["e2e"])
        if p is None:
            db.add(PixStone(dia=dia, **x))
        else:   # o cancelamento pode chegar no arquivo de outro dia: guarda o maior
            p.centavos, p.cancelado = max(p.centavos, x["centavos"]), max(p.cancelado, x["cancelado"])
            p.pagador, p.horario = p.pagador or x["pagador"], p.horario or x["horario"]
    _marcar_dia(db, dia, "recebido", len(linhas), extra=info)
    db.commit()
    reconferir_aguardando(db)
    db.commit()
    return len(linhas)


def processar_em_fundo(dia: date, url: str) -> None:
    def tarefa():
        from ..database import SessionLocal
        with SessionLocal() as db:
            try:
                n = processar_arquivo(db, dia, url)
                log.info("Stone: arquivo de Pix de %s com %d Pix", dia, n)
            except Exception:   # noqa: BLE001 — fica registrado no dia e no log
                log.exception("Stone: arquivo de Pix de %s falhou", dia)
    if EM_FUNDO:
        threading.Thread(target=tarefa, name="stone-pix", daemon=True).start()
    else:
        tarefa()


def reconferir_aguardando(db: Session) -> int:
    """Os comprovantes que esperavam a Stone: pergunta de novo (agora com o arquivo do dia)."""
    from ..models_mvo import Recebimento
    from . import financeiro

    feitos = 0
    for rec in db.scalars(select(Recebimento).where(Recebimento.banco_situacao == "aguardando",
                                                    Recebimento.status.in_(("conferir", "ativo")))):
        try:
            financeiro.conferir_no_banco(db, rec)
            feitos += 1
        except Exception:   # noqa: BLE001 — um comprovante com problema não para os outros
            log.exception("Stone: não deu para reconferir o recebimento %s", rec.id)
    db.flush()
    return feitos


# ---------------------------------------------------------------- conferir um comprovante

SITUACOES_DIA = {"recebido": "recebido", "pedido": "pedido, esperando a Stone", "esperando": "na fila", "erro": "falhou"}


def vazio_de(info: dict) -> str:
    """Por que o arquivo de um dia não tem Pix: "sem_movimento" (a Stone mandou só o cabeçalho), "nao_entendido" (veio
    com linhas, mas o MVO não achou os Pix nelas) ou "" (arquivo antigo, sem o registro do que trouxe)."""
    if info.get("b") is None:
        return ""
    return "nao_entendido" if (info.get("b") or info.get("cab")) else "sem_movimento"


def arquivos(db: Session, hoje: date | None = None, quantos: int = 45) -> list[dict]:
    """Os arquivos dos últimos dias, o mais novo primeiro: situação do pedido, quantos Pix e o total recebido."""
    from sqlalchemy import func

    from ..models_mvo import PixStone

    hoje = hoje or date.today()
    desde = hoje - timedelta(days=quantos)
    soma = {d: (n, c, x) for d, n, c, x in db.execute(
        select(PixStone.dia, func.count(PixStone.id), func.sum(PixStone.centavos), func.sum(PixStone.cancelado))
        .where(PixStone.dia >= desde).group_by(PixStone.dia))}
    dias = {date.fromisoformat(k): v for k, v in ler_config(db)["dias"].items() if k >= desde.isoformat()}
    lista = []
    for d in sorted(set(dias) | set(soma), reverse=True):
        info, (n, c, x) = dias.get(d) or {}, soma.get(d, (0, 0, 0))
        s = info.get("s") or ("recebido" if n else "")
        lista.append({"dia": d, "s": s, "situacao": SITUACOES_DIA.get(s, s or "—"), "em": info.get("em") or "",
                      "erro": info.get("erro") or "", "n": n, "total": ((c or 0) - (x or 0)) / 100, "devolvido": (x or 0) / 100,
                      "vezes": int(info.get("v") or 0), "brutas": info.get("b"), "colunas": info.get("cab") or "",
                      "vazio": vazio_de(info) if s == "recebido" and not n else ""})
    return lista


def pix_do_dia(db: Session, dia: date) -> list[dict]:
    """Cada Pix do arquivo de um dia, com o comprovante do MVO que usou esse Pix (se algum usou)."""
    from ..models_mvo import PixStone, Recebimento

    lista = db.scalars(select(PixStone).where(PixStone.dia == dia).order_by(PixStone.horario, PixStone.id)).all()
    usados = {}
    if lista:
        for r in db.scalars(select(Recebimento).where(Recebimento.id_transacao.in_([p.e2e for p in lista]))):
            usados.setdefault(r.id_transacao, r)
    return [{"e2e": p.e2e, "valor": p.centavos / 100, "devolvido": p.cancelado / 100, "pagador": p.pagador or "",
             "hora": _hora(p.horario), "recebimento": usados.get(p.e2e)} for p in lista]


def _hora(horario: str | None) -> str:
    """O horário do arquivo vem em UTC ("2026-12-21T14:03:11Z"): mostra o de Brasília."""
    if not horario:
        return ""
    try:
        h = datetime.fromisoformat(horario.replace("Z", "+00:00"))
    except ValueError:
        return horario[:16]
    if h.tzinfo is not None:
        h = (h - timedelta(hours=3)).replace(tzinfo=None)
    return h.strftime("%H:%M")


def conferir(db: Session, alvo: str, valor: float | None, dia: date | None):
    """Procura o Pix nos arquivos já recebidos. Não achou e o arquivo do dia ainda não chegou: "aguardando"."""
    from ..models_mvo import PixStone
    from .banco_pix import AVISO_FALSO, Conferencia, _brl

    p = db.scalar(select(PixStone).where(PixStone.e2e == alvo))
    if p is not None:
        recebido = round(p.centavos / 100, 2)
        if p.cancelado:
            return Conferencia("divergente", f"O Pix entrou na Stone, mas R$ {_brl(p.cancelado / 100)} foram devolvidos "
                                             "ao pagador.", recebido, p.horario, p.pagador, "stone_arquivo")
        if valor and abs(recebido - valor) >= 0.01:
            return Conferencia("divergente", f"O Pix existe na Stone, mas de R$ {_brl(recebido)}, não de R$ {_brl(valor)} "
                                             "como diz o comprovante: confira (o comprovante pode ter sido alterado).",
                               recebido, p.horario, p.pagador, "stone_arquivo")
        return Conferencia("confirmado", f"Confirmado na Stone (arquivo de {p.dia:%d/%m}): o Pix entrou na conta da "
                                         f"agência (R$ {_brl(recebido)}" + (f", de {p.pagador}" if p.pagador else "")
                           + ").", recebido, p.horario, p.pagador, "stone_arquivo")
    c = ler_config(db)
    base = dia or date.today()
    # o arquivo é por dia; um Pix perto da meia-noite pode cair no do dia seguinte
    dias = [base, base + timedelta(days=1)]
    faltam = [d for d in dias if not dia_recebido(c, d)]
    if faltam:
        for d in faltam:
            if d < date.today():
                querer_dia(db, d)
        return Conferencia("aguardando", f"Aguardando a Stone: o arquivo com os Pix de {base:%d/%m} chega na manhã "
                                         f"seguinte (depois das 3h). O MVO confere sozinho e mostra o resultado aqui.",
                           banco="stone_arquivo")
    return Conferencia("nao_encontrado", f"A Stone NÃO tem este Pix (ID {alvo}) nos arquivos de {dias[0]:%d/%m} e "
                                         f"{dias[1]:%d/%m}. {AVISO_FALSO}", banco="stone_arquivo")
