"""Voe Milhas: busca em tempo real de voos e hotéis em milhas (API v1, https://voemilhas.app/documentacao).

- Autenticação: cada pedido leva uma assinatura HMAC-SHA256 de uso único. A chave secreta nunca viaja: vão só o
  prefixo público, a hora (em milissegundos, vale 60 s), um código único (nonce) e a assinatura de
  "MÉTODO:caminho:hora:nonce:sha256(corpo)". O caminho assinado é o canônico (/api/v1/...), sem os parâmetros.
- O Voe Milhas só atende os IPs liberados na conta: os IPs de saída do servidor do MVO têm de estar na lista de lá.
- Cobrança: 1 crédito por programa (voos) ou provedor (hotéis) que devolver resultado. O autocomplete e a consulta
  de saldo são grátis. Por isso o MVO nunca busca sozinho: toda busca é pedida por uma pessoa, a tela avisa antes
  quanto pode gastar, a mesma busca repetida em poucos minutos usa a resposta guardada e há um teto por mês.
- Cada busca fica registrada (quem, o quê, quantos créditos) em buscas_voemilhas.
- A documentação mostra a resposta da busca de voos, mas não a da busca de hotéis: os hotéis são mostrados com os
  campos que vierem, sem supor nomes.
"""
from __future__ import annotations

import hashlib
import hmac
import html
import ipaddress
import json
import logging
import re
import unicodedata
import time
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import httpx
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from . import aeroportos, cripto
from .models import EstadoColetor, ProgramaMilhas
from .models_mvo import TIPOS_NEGOCIO, Agencia, BuscaVoeMilhas
from .servicos import gravar_estado

log = logging.getLogger(__name__)

BASE = "https://api.voemilhas.app/v1"
CANONICO = "/api/v1"  # o caminho que entra na assinatura (a documentação assina "/api/v1/..." e chama ".../v1/...")
# a busca consulta as companhias na hora: a companhia lenta não fica de fora por demora (o dono pediu); só desiste
# se o Voe Milhas não responder em 5 minutos ou nem atender a ligação
TIMEOUT = httpx.Timeout(300, connect=20)
GUARDAR_DIAS = 7      # as respostas saem do banco depois disso (o registro da busca fica)
MAX_IPS_VISTOS = 24     # endereços de saída que a tela de configurações lembra

# nome do programa na API -> nome do programa no MVO (o da Lista de preços e das contas) e como reconhecê-lo
PROGRAMAS: dict[str, str] = {"Smiles": "Smiles", "Latam": "LATAM Pass", "Azul": "Azul Fidelidade", "AA": "AAdvantage",
                             "TAP": "TAP Miles&Go"}
APELIDOS_PROGRAMA = {"Smiles": ("smiles",), "Latam": ("latam",), "Azul": ("azul",), "AA": ("aadvantage", "american"),
                     "TAP": ("tap", "miles&go")}
PROGRAMAS_PADRAO = ("Smiles", "Latam", "Azul")
CABINES = {"economy": "Econômica", "business": "Executiva"}
PROVEDORES = {"azul": "Azul Viagens", "smiles": "Smiles Viagens"}
COMPANHIAS = {"G3": "GOL", "LA": "LATAM", "JJ": "LATAM", "AD": "Azul", "AA": "American Airlines", "TP": "TAP"}

PREFIXO = "voemilhas:"
CIFRADOS = ("segredo",)
CAMPOS = ("prefixo", "segredo", "teto_mes", "cache_min", "programas", "saldo", "saldo_em", "conta", "limite_min", "ips",
          "ips_saida", "recusa_em")
PADROES = {"teto_mes": "0", "cache_min": "20", "programas": ",".join(PROGRAMAS_PADRAO)}
# Serviços públicos que só devolvem o IP de quem chama (texto puro, grátis, sem chave). Servem para o MVO dizer por
# qual endereço o servidor está saindo, que é o que precisa estar na lista de IPs liberados do Voe Milhas.
SERVICOS_DE_IP = ("https://api.ipify.org", "https://checkip.amazonaws.com", "https://icanhazip.com")
AGENTE = "MVO/1.0"   # nome genérico do sistema nos pedidos à API (sem dados da agência)

_novo_cliente = httpx.Client  # os testes trocam por um cliente falso
_novo_cliente_ip = httpx.Client  # idem, para a consulta do IP de saída


class FalhaVoeMilhas(RuntimeError):
    """Mensagem em português, para mostrar na tela. `codigo` diz o tipo: sem_chave, dados, assinatura, creditos, ip,
    limite, teto, tempo, fora_do_ar."""

    def __init__(self, mensagem: str, codigo: str = "erro", status: int | None = None, detalhe: str = "",
                 ips: list[str] | None = None, da_api: bool = True):
        super().__init__(mensagem)
        self.codigo = codigo
        self.status = status
        self.detalhe = detalhe   # o texto que a API mandou junto com o erro, se mandou
        self.ips = list(ips or [])   # recusa por IP: os endereços pelos quais o servidor estava saindo
        self.da_api = da_api     # False: a recusa não veio no formato da API (firewall na frente dela, por exemplo)


# ---------------------------------------------------------------- configuração


def configuracao(db: Session) -> dict[str, str]:
    guardado = dict(db.execute(
        select(EstadoColetor.chave, EstadoColetor.valor).where(EstadoColetor.chave.in_([PREFIXO + c for c in CAMPOS]))
    ).all())
    conf = {}
    for campo in CAMPOS:
        valor = guardado.get(PREFIXO + campo) or ""
        if campo in CIFRADOS and valor:
            try:
                valor = cripto.decifrar(valor) or ""
            except cripto.SenhaIlegivel:
                valor = ""
        conf[campo] = valor or PADROES.get(campo, "")
    return conf


def configurada(conf: dict) -> bool:
    return bool(conf.get("prefixo") and conf.get("segredo"))


def _inteiro(valor, padrao: int, minimo: int, maximo: int) -> int:
    try:
        return max(minimo, min(maximo, int(str(valor).strip())))
    except (TypeError, ValueError):
        return padrao


def _gravar(db: Session, campo: str, valor: str) -> None:
    if campo in CIFRADOS and valor:
        valor = cripto.cifrar(valor) or ""
    gravar_estado(db, PREFIXO + campo, valor)


def salvar(db: Session, dados: dict[str, str]) -> None:
    """Grava o que veio da tela. A chave secreta em branco fica como estava (ela nunca é mostrada)."""
    for campo, valor in dados.items():
        if campo not in ("prefixo", "segredo", "teto_mes", "cache_min", "programas"):
            continue
        valor = (valor or "").strip()
        if campo == "segredo" and not valor:
            continue
        if campo == "prefixo":
            valor = valor[:80]
        elif campo == "teto_mes":
            valor = str(_inteiro(valor, 0, 0, 1_000_000))
        elif campo == "cache_min":
            valor = str(_inteiro(valor, 20, 0, 180))
        elif campo == "programas":
            valor = ",".join(programas_validos(valor.split(","))) or PADROES["programas"]
        _gravar(db, campo, valor)


def desconectar(db: Session) -> None:
    """Apaga a chave e o que se sabia da conta (o registro das buscas e os IPs de saída vistos ficam)."""
    for campo in ("prefixo", "segredo", "saldo", "saldo_em", "conta", "limite_min", "ips", "recusa_em"):
        gravar_estado(db, PREFIXO + campo, "")


def teto_mes(conf: dict) -> int:
    """Não há mais teto do mês (23/12, o dono: "não quero que tenha nenhuma limitação, mesmo que desconte valores no
    cartão... quero as buscas sem limite"). Um teto salvo antes é ignorado; o único limite que sobra é o saldo da
    conta no Voe Milhas, que o MVO não controla."""
    return 0


def cache_min(conf: dict) -> int:
    return _inteiro(conf.get("cache_min"), 20, 0, 180)


def programas_validos(nomes) -> list[str]:
    """Os programas pedidos que a API conhece, na ordem dela e sem repetir ("latam" → "Latam")."""
    pedidos = {str(n).strip().lower() for n in (nomes or [])}
    return [p for p in PROGRAMAS if p.lower() in pedidos]


def programas_padrao(conf: dict) -> list[str]:
    return programas_validos((conf.get("programas") or "").split(",")) or list(PROGRAMAS_PADRAO)


# ---------------------------------------------------------------- assinatura e pedidos


def assinar(metodo: str, caminho: str, corpo: str, prefixo: str, segredo: str, agora_ms: int | None = None,
            nonce: str | None = None) -> dict[str, str]:
    """Os cabeçalhos de um pedido. `caminho` é o do endpoint sem os parâmetros ("/flights/search")."""
    hora = str(int(time.time() * 1000) if agora_ms is None else agora_ms)
    nonce = nonce or str(uuid.uuid4())
    resumo = hashlib.sha256((corpo or "").encode("utf-8")).hexdigest()
    canonico = f"{metodo.upper()}:{CANONICO}{caminho}:{hora}:{nonce}:{resumo}"
    assinatura = hmac.new(segredo.encode("utf-8"), canonico.encode("utf-8"), hashlib.sha256).hexdigest()
    return {"x-api-client": prefixo, "x-api-timestamp": hora, "x-api-nonce": nonce, "x-api-signature": assinatura,
            "Content-Type": "application/json"}


def _mensagem_da_api(dados) -> str:
    """O texto de erro que a API mandou, se houver (o formato não está na documentação: tenta os nomes comuns)."""
    if not isinstance(dados, dict):
        return ""
    for nome in ("error", "message", "detail", "erro"):
        valor = dados.get(nome)
        if isinstance(valor, dict):
            valor = valor.get("message") or valor.get("detail")
        if isinstance(valor, str) and valor.strip():
            return valor.strip()[:200]
    return ""


def _texto_curto(r: httpx.Response) -> str:
    """Resposta que não é JSON (página de firewall, texto solto): o começo dela, sem as marcas de HTML."""
    texto = re.sub(r"<(script|style)\b.*?</\1>", " ", r.text or "", flags=re.S | re.I)
    texto = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", texto)).split())
    return texto[:140]


def _ips_no_texto(texto: str) -> list[str]:
    """Endereços IP escritos num texto (a API às vezes diz qual IP ela recusou)."""
    achados = []
    for pedaco in re.findall(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])|(?<![\w:])[0-9a-fA-F]{1,4}(?::[0-9a-fA-F]{0,4}){2,7}(?![\w:])",
                             texto or ""):
        try:
            ip = str(ipaddress.ip_address(pedaco))
        except ValueError:
            continue
        if ip not in achados:
            achados.append(ip)
    return achados


def ips_de_saida() -> list[str]:
    """Os endereços pelos quais este servidor saiu para a internet agora. Pergunta a três serviços públicos que só
    devolvem o IP de quem chama, cada um numa conexão nova; nada do MVO é enviado. Um endereço só: a saída está
    estável. Mais de um: o provedor está alternando entre os da faixa dele. Vazio: nenhum respondeu."""
    vistos: list[str] = []
    for endereco in SERVICOS_DE_IP:
        try:
            with _novo_cliente_ip(timeout=4) as cliente:
                texto = cliente.get(endereco, headers={"Accept": "text/plain"}).text.strip()
            ip = str(ipaddress.ip_address(texto))
        except (httpx.HTTPError, ValueError):
            continue
        if ip not in vistos:
            vistos.append(ip)
    return vistos


def _recado_do_ip(detalhe: str, ips: list[str], da_api: bool = True) -> str:
    """O recado da recusa 403 (IP fora da lista ou chave desativada), com o que o Voe Milhas respondeu e o IP de
    saída deste servidor, quando deu para descobrir."""
    if da_api:
        inicio = "O Voe Milhas não liberou o IP deste servidor, ou a chave está desativada"
        inicio += f" (resposta do Voe Milhas: “{detalhe}”)." if detalhe else "."
    else:   # nem chegou na API: quem respondeu foi outra coisa na frente dela
        inicio = ("O pedido foi barrado antes de chegar à API do Voe Milhas: a recusa não veio no formato da API"
                  + (f" (“{detalhe}”)" if detalhe else "") + ". Isso costuma ser um bloqueio do lado deles: mande este "
                  "recado ao suporte do Voe Milhas.")
    if len(ips) == 1:
        return (f"{inicio} O MVO está saindo agora pelo IP {ips[0]}: é esse endereço que precisa estar na lista de IPs "
                "liberados da sua conta do Voe Milhas.")
    if ips:
        return (f"{inicio} O MVO está saindo agora por mais de um endereço ({', '.join(ips)}): todos precisam estar na "
                "lista de IPs liberados da sua conta do Voe Milhas.")
    return (f"{inicio} Cadastre os IPs de saída do servidor do MVO na sua conta do Voe Milhas (o passo a passo está em "
            "Configurações → Voe Milhas).")


def anotar_ips_de_saida(db: Session, ips: list[str], agora: datetime | None = None) -> None:
    """Guarda os endereços pelos quais o servidor já saiu (o provedor pode trocar entre os da faixa dele): a tela
    mostra todos, do visto por último para o mais antigo, para a agência liberar cada um."""
    if not ips:
        return
    item = db.get(EstadoColetor, PREFIXO + "ips_saida")
    try:
        vistos = json.loads(item.valor if item and item.valor else "[]")
    except ValueError:
        vistos = []
    vistos = [x for x in vistos if isinstance(x, dict) and x.get("ip")] if isinstance(vistos, list) else []
    momento = (agora or datetime.now()).isoformat(timespec="seconds")
    for ip in ips:
        atual = next((x for x in vistos if x["ip"] == ip), None)
        if atual:
            atual["ultimo"] = momento
            atual["vezes"] = int(atual.get("vezes") or 1) + 1
        else:
            vistos.append({"ip": ip, "primeiro": momento, "ultimo": momento, "vezes": 1})
    # o visto por último primeiro; no empate, o que apareceu há menos tempo (o endereço novo é o que falta liberar)
    vistos = sorted(vistos, key=lambda x: (str(x.get("ultimo") or ""), str(x.get("primeiro") or "")),
                    reverse=True)[:MAX_IPS_VISTOS]
    gravar_estado(db, PREFIXO + "ips_saida", json.dumps(vistos))


def _anotar_recusa(db: Session, erro: FalhaVoeMilhas) -> None:
    """Recusa por IP: guarda quando foi e os endereços de saída, para as telas avisarem que falta liberar."""
    if erro.codigo != "ip":
        return
    anotar_ips_de_saida(db, erro.ips)
    gravar_estado(db, PREFIXO + "recusa_em", datetime.now().isoformat(timespec="seconds"))


def _anotar_resposta_boa(db: Session, conf: dict) -> None:
    """A API respondeu: a recusa anotada antes já não vale."""
    if conf.get("recusa_em"):
        gravar_estado(db, PREFIXO + "recusa_em", "")
        conf["recusa_em"] = ""


def recusada(conf: dict) -> bool:
    """A última conversa com o Voe Milhas terminou em recusa por IP (ou chave desativada)?"""
    return bool(conf.get("recusa_em"))


def ip_liberado(ip: str, liberados: list[str]) -> bool:
    """O endereço está na lista que o Voe Milhas informou? A lista pode ter endereços avulsos ou faixas (a.b.c.0/24)."""
    try:
        alvo = ipaddress.ip_address(ip)
    except ValueError:
        return False
    for item in liberados:
        try:
            if alvo in ipaddress.ip_network(str(item).strip(), strict=False):
                return True
        except ValueError:
            continue
    return False


def ips_liberados(conf: dict) -> list[str]:
    """A lista de IPs liberados que o Voe Milhas informou no último teste que passou."""
    return [i.strip() for i in (conf.get("ips") or "").split(",") if i.strip()]


def ips_de_saida_vistos(conf: dict) -> list[dict]:
    """[{ip, primeiro, ultimo, vezes, liberado}] do que já foi visto, do mais recente para o mais antigo."""
    try:
        vistos = json.loads(conf.get("ips_saida") or "[]")
    except ValueError:
        return []
    liberados, saida = ips_liberados(conf), []
    for x in vistos if isinstance(vistos, list) else []:
        if not isinstance(x, dict) or not x.get("ip"):
            continue
        try:
            saida.append({"ip": str(x["ip"]), "primeiro": datetime.fromisoformat(str(x.get("primeiro") or "")),
                          "ultimo": datetime.fromisoformat(str(x.get("ultimo") or "")),
                          "vezes": int(x.get("vezes") or 1), "liberado": ip_liberado(str(x["ip"]), liberados)})
        except ValueError:
            continue
    return saida


def _resposta(r: httpx.Response) -> dict:
    try:
        dados = r.json()
    except ValueError:
        dados = None
    detalhe = _mensagem_da_api(dados)
    entre = f" ({detalhe})" if detalhe else ""
    if r.status_code == 200 and isinstance(dados, dict) and dados.get("success") is not False:
        return dados
    if r.status_code == 200 and not isinstance(dados, dict):   # respondeu, mas não no formato da API
        raise FalhaVoeMilhas("O Voe Milhas respondeu de um jeito que o MVO não entendeu. Tente de novo em instantes.",
                             "fora_do_ar", 200)
    if r.status_code in (200, 400):
        raise FalhaVoeMilhas(f"O Voe Milhas recusou os dados da busca{entre}. Confira os aeroportos e as datas.",
                             "dados", r.status_code)
    if r.status_code == 401:
        raise FalhaVoeMilhas("O Voe Milhas recusou a assinatura: confira o prefixo e a chave secreta em Configurações → "
                             f"Voe Milhas{entre}.", "assinatura", 401)
    if r.status_code == 402:
        raise FalhaVoeMilhas("Os créditos do Voe Milhas acabaram. Recarregue na sua conta do Voe Milhas para voltar a "
                             "buscar.", "creditos", 402)
    if r.status_code == 403:
        da_api = isinstance(dados, dict)
        detalhe = detalhe if da_api else _texto_curto(r)
        raise FalhaVoeMilhas(_recado_do_ip(detalhe, [], da_api), "ip", 403, detalhe=detalhe, da_api=da_api)
    if r.status_code == 429:
        raise FalhaVoeMilhas("Muitas buscas no mesmo minuto. Espere um minuto e tente de novo.", "limite", 429)
    raise FalhaVoeMilhas(f"O Voe Milhas não conseguiu responder agora (erro {r.status_code}){entre}. Tente de novo em "
                         "instantes.", "fora_do_ar", r.status_code)


def _pedir(conf: dict, metodo: str, caminho: str, params: dict | None = None, corpo: dict | None = None) -> dict:
    """Faz um pedido assinado. Nunca registra a chave nem a assinatura."""
    if not configurada(conf):
        raise FalhaVoeMilhas("Falta a chave do Voe Milhas. Peça ao Administrador para colar em Configurações → Voe "
                             "Milhas.", "sem_chave")
    texto = json.dumps(corpo, ensure_ascii=False, separators=(",", ":")) if corpo is not None else ""
    cabecalhos = {**assinar(metodo, caminho, texto, conf["prefixo"], conf["segredo"]), "User-Agent": AGENTE,
                  "Accept": "application/json"}
    try:
        with _novo_cliente(timeout=TIMEOUT) as cliente:
            r = cliente.request(metodo, BASE + caminho, params=params, headers=cabecalhos,
                                content=texto.encode("utf-8") if texto else None)
    except httpx.TimeoutException as e:
        raise FalhaVoeMilhas("O Voe Milhas demorou demais para responder. Tente de novo; se repetir, busque um "
                             "programa de cada vez.", "tempo") from e
    except httpx.HTTPError as e:
        raise FalhaVoeMilhas("Não consegui falar com o Voe Milhas agora. Tente de novo em instantes.",
                             "fora_do_ar") from e
    try:
        return _resposta(r)
    except FalhaVoeMilhas as e:
        if e.codigo != "ip":
            raise
        # recusa por IP: descobre por qual endereço o servidor está saindo, para a pessoa saber o que liberar
        # (se a própria API disse qual IP recusou, esse vem primeiro: é o que ela viu)
        ips = _ips_no_texto(e.detalhe) if e.da_api else []
        ips += [ip for ip in ips_de_saida() if ip not in ips]
        raise FalhaVoeMilhas(_recado_do_ip(e.detalhe, ips, e.da_api), "ip", 403, detalhe=e.detalhe, ips=ips,
                             da_api=e.da_api) from None


# ---------------------------------------------------------------- consultas grátis


def aeroportos_api(conf: dict, termo: str) -> list[dict]:
    """Autocomplete de aeroportos e cidades (grátis): [{code, name, city, country, description}]."""
    termo = (termo or "").strip()[:60]
    if len(termo) < 2:
        return []
    dados = _pedir(conf, "GET", "/geo/airports", params={"q": termo})
    return [r for r in (dados.get("results") or []) if isinstance(r, dict) and r.get("code")]


def destinos_hoteis(conf: dict, termo: str) -> list[dict]:
    """Autocomplete de destinos e hotéis (grátis). Junta as cidades/regiões e os hotéis numa lista só:
    [{id, nome, tipo ("M" cidade ou "H" hotel), provedor, rotulo}]."""
    termo = (termo or "").strip()[:60]
    if len(termo) < 2:
        return []
    dados = _pedir(conf, "GET", "/geo/hotels", params={"q": termo})
    opcoes = []
    for grupo, tipo_padrao in (("zones", "M"), ("hotels", "H")):
        for item in dados.get(grupo) or []:
            if not isinstance(item, dict) or item.get("id") in (None, ""):
                continue
            nome = str(item.get("name") or item.get("completeNameZone") or "").strip()
            provedor = str(item.get("provider") or "").strip().lower()
            opcoes.append({
                "id": str(item["id"]), "nome": nome, "tipo": str(item.get("destinType") or tipo_padrao),
                "provedor": provedor,
                "rotulo": str(item.get("completeNameZone") or nome) + (" (hotel)" if grupo == "hotels" else "")
                          + (f" · {PROVEDORES.get(provedor, provedor)}" if provedor else ""),
            })
    return opcoes


def consultar_saldo(db: Session, conf: dict | None = None) -> dict:
    """Saldo de créditos, limite por minuto e IPs liberados (grátis). Guarda o que veio, para as telas."""
    conf = conf or configuracao(db)
    try:
        conta = _pedir(conf, "GET", "/account/credits").get("account") or {}
    except FalhaVoeMilhas as e:
        _anotar_recusa(db, e)
        raise
    _anotar_resposta_boa(db, conf)
    if not isinstance(conta, dict):
        conta = {}
    _guardar_saldo(db, conta.get("credits_balance"))
    gravar_estado(db, PREFIXO + "conta", str(conta.get("name") or "")[:120])
    gravar_estado(db, PREFIXO + "limite_min", str(conta.get("rate_limit_per_min") or ""))
    ips = conta.get("allowed_ips") if isinstance(conta.get("allowed_ips"), list) else []
    gravar_estado(db, PREFIXO + "ips", ", ".join(str(i) for i in ips)[:1000])
    return conta


def _guardar_saldo(db: Session, saldo) -> None:
    if isinstance(saldo, bool) or not isinstance(saldo, (int, float)):
        return
    gravar_estado(db, PREFIXO + "saldo", str(int(saldo)))
    gravar_estado(db, PREFIXO + "saldo_em", datetime.now().isoformat(timespec="seconds"))


def saldo_conhecido(conf: dict) -> tuple[int | None, datetime | None]:
    """O último saldo que o Voe Milhas informou (num teste de conexão ou numa busca) e quando."""
    try:
        return int(conf.get("saldo") or ""), datetime.fromisoformat(conf.get("saldo_em") or "")
    except ValueError:
        return None, None


# ---------------------------------------------------------------- buscas pagas (registro, repetição e teto)


def _inicio_do_mes(hoje: date | None = None) -> datetime:
    hoje = hoje or date.today()
    return datetime(hoje.year, hoje.month, 1)


def creditos_do_mes(db: Session, hoje: date | None = None) -> int:
    return int(db.scalar(select(func.coalesce(func.sum(BuscaVoeMilhas.creditos), 0))
                         .where(BuscaVoeMilhas.criado_em >= _inicio_do_mes(hoje))) or 0)


def _chave(tipo: str, parametros: dict) -> str:
    return hashlib.sha1(json.dumps([tipo, parametros], sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _guardada(db: Session, tipo: str, chave: str, minutos: int) -> BuscaVoeMilhas | None:
    """A mesma busca feita há pouco e que deu certo: serve de novo, sem gastar crédito. Só a que trouxe resultado:
    a vazia (ou com o provedor fora do ar) não custou nada e é consultada de novo (18/12: a Azul falhava e o MVO
    repetia a resposta vazia por 20 minutos)."""
    if minutos <= 0:
        return None
    desde = datetime.now() - timedelta(minutes=minutos)
    return db.scalars(select(BuscaVoeMilhas).where(
        BuscaVoeMilhas.tipo == tipo, BuscaVoeMilhas.chave == chave, BuscaVoeMilhas.erro.is_(None),
        BuscaVoeMilhas.resposta.is_not(None), BuscaVoeMilhas.criado_em >= desde, BuscaVoeMilhas.resultados > 0)
        .order_by(BuscaVoeMilhas.id.desc())).first()


DEMORA_DE_FALHA_MS = 20_000


def provedor_falhou(busca: BuscaVoeMilhas | None, provedor: str) -> bool:
    """Voltou vazio depois de 20 s ou mais: o provedor demorou demais do lado do Voe Milhas (a Azul voltava vazia em
    24 a 45 s; a Smiles sem hotel responde em ~1 s). A resposta não traz erro, então é a demora que separa a falha
    de "sem hotel nessas datas" (`providers_succeeded` vem vazio nos dois casos)."""
    if busca is None or busca.resultados:
        return False
    meta = resposta_de(busca).get("meta") or {}
    pedidos = [str(p).lower() for p in meta.get("providers_requested") or parametros_de(busca).get("providers") or []]
    ok = [str(p).lower() for p in meta.get("providers_succeeded") or []]
    demora = _numero(meta.get("latency_ms")) or 0
    return provedor.lower() in pedidos and provedor.lower() not in ok and demora >= DEMORA_DE_FALHA_MS


def _conferir_teto(db: Session, conf: dict, maximo: int) -> None:
    teto = teto_mes(conf)
    if not teto:
        return
    gastos = creditos_do_mes(db)
    if gastos + maximo > teto:
        raise FalhaVoeMilhas(
            f"Esta busca pode gastar até {maximo} crédito{'s' if maximo != 1 else ''} e o teto do mês é {teto} "
            f"({gastos} já usados). Busque menos programas ou peça ao Administrador para aumentar o teto em "
            "Configurações → Voe Milhas.", "teto")


def limpar_respostas(db: Session) -> None:
    """As respostas guardadas saem depois de alguns dias (o registro de quem buscou e quanto gastou fica)."""
    db.execute(update(BuscaVoeMilhas).where(BuscaVoeMilhas.resposta.is_not(None),
                                            BuscaVoeMilhas.criado_em < datetime.now() - timedelta(days=GUARDAR_DIAS))
               .values(resposta=None))


def _numero(valor, padrao=None):
    return valor if isinstance(valor, (int, float)) and not isinstance(valor, bool) else padrao


def _buscar(db: Session, tipo: str, caminho: str, parametros: dict, maximo: int, usuario: str, forcar: bool,
            conf: dict | None) -> BuscaVoeMilhas:
    """Uma busca paga: reaproveita a resposta recente, respeita o teto, chama a API e registra o resultado.
    Devolve a linha da busca, com `do_cache` dizendo se veio da resposta guardada."""
    conf = conf or configuracao(db)
    chave = _chave(tipo, parametros)
    if not forcar:
        guardada = _guardada(db, tipo, chave, cache_min(conf))
        if guardada is not None:
            guardada.do_cache = True
            return guardada
    if not configurada(conf):
        raise FalhaVoeMilhas("Falta a chave do Voe Milhas. Peça ao Administrador para colar em Configurações → Voe "
                             "Milhas.", "sem_chave")
    _conferir_teto(db, conf, maximo)
    linha = BuscaVoeMilhas(tipo=tipo, chave=chave, parametros=json.dumps(parametros, ensure_ascii=False),
                           usuario=(usuario or "")[:120] or None)
    try:
        dados = _pedir(conf, "POST", caminho, corpo=parametros)
    except FalhaVoeMilhas as e:
        linha.erro = str(e)[:300]
        db.add(linha)
        db.commit()
        _anotar_recusa(db, e)
        raise
    _anotar_resposta_boa(db, conf)
    meta = dados.get("meta") if isinstance(dados.get("meta"), dict) else {}
    resultados = dados.get("results")
    if not isinstance(resultados, list):  # hotéis: o nome da lista não está na documentação
        resultados = next((v for k, v in dados.items() if isinstance(v, list) and k != "errors"), [])
    ok = meta.get("programs_succeeded") or meta.get("providers_succeeded") or []
    linha.resposta = json.dumps(dados, ensure_ascii=False)
    linha.creditos = int(_numero(meta.get("credits_charged"), _numero(dados.get("credits_charged"), 0)) or 0)
    saldo = _numero(meta.get("remaining_credits"), _numero(dados.get("remaining_credits")))
    linha.saldo_restante = int(saldo) if saldo is not None else None
    linha.resultados = int(_numero(meta.get("total_results"), len(resultados)) or 0)
    linha.programas_ok = ", ".join(str(p) for p in ok)[:160] if isinstance(ok, list) else None
    latencia = _numero(meta.get("latency_ms"))
    linha.ms = int(latencia) if latencia is not None else None
    db.add(linha)
    limpar_respostas(db)
    db.commit()
    _guardar_saldo(db, saldo)
    linha.do_cache = False
    return linha


def parametros_de_voo(origem: str, destino: str, data: date, passageiros: int = 1, cabine: str = "economy",
                      programas=None) -> dict:
    """O corpo da busca de voos, já conferido (levanta FalhaVoeMilhas com o que faltou)."""
    origem, destino = (origem or "").strip().upper(), (destino or "").strip().upper()
    if not (len(origem) == 3 and origem.isalpha() and len(destino) == 3 and destino.isalpha()):
        raise FalhaVoeMilhas("Escolha o aeroporto de origem e o de destino (código de 3 letras, como FOR e GRU).",
                             "dados")
    if origem == destino:
        raise FalhaVoeMilhas("A origem e o destino são o mesmo aeroporto.", "dados")
    if data is None or data < date.today():
        raise FalhaVoeMilhas("Escolha uma data de hoje em diante.", "dados")
    programas = programas_validos(programas) or list(PROGRAMAS_PADRAO)
    return {"origin": origem, "destination": destino, "departureDate": data.isoformat(),
            "passengers": _inteiro(passageiros, 1, 1, 9), "cabin": cabine if cabine in CABINES else "economy",
            "programs": programas}


def buscar_voos(db: Session, *, origem: str, destino: str, data: date, passageiros: int = 1, cabine: str = "economy",
                programas=None, usuario: str = "", forcar: bool = False, conf: dict | None = None) -> BuscaVoeMilhas:
    """Voos em milhas num dia e num sentido (ida e volta são duas buscas). Gasta 1 crédito por programa que
    devolver voo; nenhum, se a mesma busca foi feita há poucos minutos (a não ser com `forcar`)."""
    parametros = parametros_de_voo(origem, destino, data, passageiros, cabine, programas)
    return _buscar(db, "voos", "/flights/search", parametros, len(parametros["programs"]), usuario, forcar, conf)


def buscar_hoteis(db: Session, *, destino_id: str, inicio: date, fim: date, adultos: int = 2, criancas: int = 0,
                  provedores=None, destino_nome: str = "", destino_tipo: str = "", usuario: str = "",
                  forcar: bool = False, conf: dict | None = None) -> BuscaVoeMilhas:
    """Hotéis em milhas (Azul Viagens e Smiles Viagens) num destino do autocomplete. 1 crédito por provedor que
    devolver hotel."""
    destino_id = str(destino_id or "").strip()
    if not destino_id:
        raise FalhaVoeMilhas("Escolha o destino na lista (digite a cidade ou o hotel e clique numa das opções).",
                             "dados")
    if inicio is None or fim is None or inicio < date.today() or fim <= inicio:
        raise FalhaVoeMilhas("Confira as datas: a entrada é de hoje em diante e a saída vem depois dela.", "dados")
    pedidos = {str(p).strip().lower() for p in (provedores or [])}
    provedores = [p for p in PROVEDORES if p in pedidos] or list(PROVEDORES)
    parametros = {"destinationID": destino_id, "startDate": inicio.isoformat(), "endDate": fim.isoformat(),
                  "adults": _inteiro(adultos, 2, 1, 9), "children": _inteiro(criancas, 0, 0, 6), "providers": provedores}
    if destino_nome.strip():
        parametros["destinationName"] = destino_nome.strip()[:120]
    if destino_tipo.strip().upper() in ("M", "H"):
        parametros["destinType"] = destino_tipo.strip().upper()
    return _buscar(db, "hoteis", "/hotels/search", parametros, len(provedores), usuario, forcar, conf)


def resposta_de(busca: BuscaVoeMilhas | None) -> dict:
    if busca is None or not busca.resposta:
        return {}
    try:
        dados = json.loads(busca.resposta)
    except ValueError:
        return {}
    return dados if isinstance(dados, dict) else {}


def parametros_de(busca: BuscaVoeMilhas | None) -> dict:
    try:
        dados = json.loads(busca.parametros) if busca is not None else {}
    except ValueError:
        dados = {}
    return dados if isinstance(dados, dict) else {}


# ---------------------------------------------------------------- voos: o que a tela mostra


def programa_do_mvo(db: Session, nome_api: str, _cache: dict | None = None) -> str:
    """O programa do MVO (o nome usado na Lista de preços e nas contas) para o programa da API. Se a agência
    cadastrou o programa com outro nome ("Latam Pass", "TudoAzul"), acha pelo apelido."""
    if not nome_api:
        return ""
    cache = _cache if _cache is not None else {}
    if nome_api not in cache:
        padrao = PROGRAMAS.get(nome_api, nome_api)
        nomes = cache.get("") or list(db.scalars(select(ProgramaMilhas.nome)))
        cache[""] = nomes   # a lista dos programas cadastrados, lida uma vez por tela
        achado = padrao if padrao in nomes else None
        if achado is None:
            apelidos = APELIDOS_PROGRAMA.get(nome_api, (nome_api.lower(),))
            achado = next((n for n in nomes if any(a in aeroportos.sem_acento(n).replace(" ", "") for a in apelidos)),
                          None)
        cache[nome_api] = achado or padrao
    return cache[nome_api]


def _minutos_texto(minutos: int | None) -> str:
    """90 → "1h30"; 45 → "45 min"."""
    if not minutos or minutos <= 0:
        return ""
    horas, resto = divmod(int(minutos), 60)
    return f"{horas}h{resto:02d}" if horas else f"{resto} min"


@dataclass
class Parada:
    """Uma parada (conexão) do voo: onde é e quanto tempo se espera lá (23/12: o dono quer ver a cidade e o tempo)."""
    aeroporto: str                 # código (BSB)
    minutos: int | None = None     # tempo de espera; None quando a resposta não deixa calcular

    @property
    def cidade(self) -> str:
        """"Brasília" quando o MVO conhece o aeroporto; senão, o próprio código."""
        return aeroportos.nome_curto(self.aeroporto) if self.aeroporto in aeroportos.AEROPORTOS else self.aeroporto

    @property
    def lugar(self) -> str:
        """"Brasília (BSB)"; só "BSB" se o MVO não conhece o aeroporto."""
        return f"{self.cidade} ({self.aeroporto})" if self.cidade != self.aeroporto else self.aeroporto

    @property
    def espera(self) -> str:
        return _minutos_texto(self.minutos)


@dataclass
class Voo:
    programa_api: str
    programa: str            # o nome no MVO
    numero: str
    companhia: str
    origem: str
    destino: str
    saida: str
    chegada: str
    minutos: int | None
    paradas: int | None
    milhas: int              # por passageiro, como o Voe Milhas informa
    taxa: float              # taxa de embarque por passageiro, em R$
    cabine: str
    passageiros: int = 1
    milheiro: float | None = None    # R$ por milheiro da Lista de preços (para o tipo de cliente escolhido)
    valor_milhas: float | None = None  # as milhas de todos os passageiros pela Lista de preços, com o markup
    acima_do_limite: bool = False
    custo: float | None = None       # o que essas milhas custam no estoque da agência (custo médio do programa)
    busca_id: int | None = None      # a busca de onde veio (a tela junta uma busca por companhia)
    conexoes: list = field(default_factory=list)   # as paradas (Parada), na ordem

    @property
    def milhas_total(self) -> int:
        return self.milhas * self.passageiros

    @property
    def taxa_total(self) -> float:
        return round(self.taxa * self.passageiros, 2)

    @property
    def venda(self) -> float | None:
        """Preço de venda de todos os passageiros: as milhas pela Lista de preços mais as taxas de embarque."""
        return None if self.valor_milhas is None else round(self.valor_milhas + self.taxa_total, 2)

    @property
    def venda_por_passageiro(self) -> float | None:
        return None if self.venda is None else round(self.venda / self.passageiros, 2)

    @property
    def lucro(self) -> float | None:
        return None if self.valor_milhas is None or self.custo is None else round(self.valor_milhas - self.custo, 2)

    @property
    def duracao(self) -> str:
        """O tempo total da viagem, da decolagem à última chegada (com as esperas)."""
        return _minutos_texto(self.minutos)

    @property
    def paradas_detalhe(self) -> str:
        """"1 parada em Brasília (1h20 de espera)"; "2 paradas: Brasília (1h20) e Recife (50 min)"; sem os detalhes
        na resposta, só "1 parada"."""
        if not self.conexoes or not self.paradas:
            return self.paradas_texto
        if len(self.conexoes) == 1:
            p = self.conexoes[0]
            return f"1 parada em {p.cidade}" + (f" ({p.espera} de espera)" if p.espera else "")
        partes = [p.cidade + (f" ({p.espera})" if p.espera else "") for p in self.conexoes]
        return f"{len(partes)} paradas: " + ", ".join(partes[:-1]) + " e " + partes[-1]

    @property
    def paradas_texto(self) -> str:
        if self.paradas is None:
            return ""
        return "Direto" if self.paradas == 0 else ("1 parada" if self.paradas == 1 else f"{self.paradas} paradas")

    @property
    def direto(self) -> bool:
        return self.paradas == 0


def _texto(valor) -> str:
    return str(valor).strip() if valor not in (None, "") else ""


def _relogio(valor) -> int | None:
    """"10:50" ou "2027-03-15T10:50:00" → minutos desde a meia-noite."""
    m = re.search(r"(?<!\d)(\d{1,2}):(\d{2})", str(valor or ""))
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


def _codigo_aeroporto(valor) -> str:
    if isinstance(valor, dict):
        valor = valor.get("code") or valor.get("iata") or valor.get("airport") or ""
    texto = _texto(valor).upper()
    if re.fullmatch(r"[A-Z]{3}", texto):
        return texto
    m = re.search(r"\b([A-Z]{3})\b", texto)
    return m.group(1) if m else ""


def _duracao_minutos(item: dict) -> int | None:
    """`durationMinutes`, ou o texto de `duration` ("7h 50min", "1h45", "45min")."""
    n = _numero(item.get("durationMinutes"))
    if n:
        return int(n)
    m = re.fullmatch(r"\s*(?:(\d+)\s*h)?\s*(?:(\d+)\s*(?:m|min)?)?\s*", _texto(item.get("duration")).lower())
    if m and (m.group(1) or m.group(2)):
        return int(m.group(1) or 0) * 60 + int(m.group(2) or 0)
    return None


def paradas_do_voo(r: dict) -> list[Parada]:
    """As paradas de um resultado do Voe Milhas. A cidade vem de `connections` (["BSB"]) ou dos trechos (`segments`);
    o tempo de espera é a decolagem do trecho seguinte menos a chegada do anterior (os dois horários são do mesmo
    aeroporto, então o fuso não atrapalha). Com uma parada só e os trechos incompletos, a espera é o tempo total menos
    o tempo voado, quando a resposta traz os dois."""
    trechos = [t for t in (r.get("segments") or []) if isinstance(t, dict)] if isinstance(r.get("segments"), list) else []
    codigos = [_codigo_aeroporto(c) for c in (r.get("connections") or [])] if isinstance(r.get("connections"), list) else []
    codigos = [c for c in codigos if c]
    paradas: list[Parada] = []
    for antes, depois in zip(trechos, trechos[1:]):
        onde = _codigo_aeroporto(antes.get("arrivalAirport") or antes.get("destination")) \
            or _codigo_aeroporto(depois.get("departureAirport") or depois.get("origin"))
        chegou, saiu = _relogio(antes.get("arrivalTime")), _relogio(depois.get("departureTime"))
        espera = None
        if chegou is not None and saiu is not None:
            espera = (saiu - chegou) % (24 * 60)        # passou da meia-noite: soma um dia
            espera = espera if espera > 0 else None
        if onde:
            paradas.append(Parada(onde, espera))
    if codigos and [p.aeroporto for p in paradas] != codigos:
        # os trechos não contam a história inteira (a documentação mostra um voo com parada e um trecho só):
        # vale a lista de `connections`, com as esperas que deu para calcular
        esperas = {p.aeroporto: p.minutos for p in paradas}
        paradas = [Parada(c, esperas.get(c)) for c in codigos]
    quantas = _numero(r.get("stops"))
    if len(paradas) == 1 and paradas[0].minutos is None and len(trechos) == 2:
        total, voado = _duracao_minutos(r), [_duracao_minutos(t) for t in trechos]
        if total and all(voado) and 0 < total - sum(voado) < 24 * 60:
            paradas[0].minutos = total - sum(voado)
    if quantas is not None and int(quantas) == 0:
        return []
    return paradas[:6]


def voos_da_busca(db: Session, busca: BuscaVoeMilhas | None, tipo_preco: str = "B2C", ver_custo: bool = False,
                  passageiros: int | None = None, agencia: Agencia | None = None) -> list[Voo]:
    """Os voos de uma busca, com o preço de venda pela Lista de preços (para cliente final, agência ou franquia) e,
    para quem vê custos, o custo dessas milhas no estoque. Os mais baratos primeiro. `passageiros` troca a quantidade
    da busca (1 = o preço de uma pessoa viajando sozinha, que é o que vai numa promoção)."""
    from .mvo import precos
    from .mvo.contas import resumo_por_programa

    dados = resposta_de(busca)
    passageiros = passageiros or _inteiro(parametros_de(busca).get("passengers"), 1, 1, 9)
    tipo_preco = tipo_preco if tipo_preco in TIPOS_NEGOCIO else "B2C"
    if agencia is None:   # sem agência de verdade: uma de mentira só para escolher a coluna da lista
        agencia = None if tipo_preco == "B2C" else Agencia(tipo_negocio=tipo_preco)
    custos = {r["programa"]: r["custo_medio"] for r in resumo_por_programa(db)} if ver_custo else {}
    nomes: dict = {}
    sugestoes: dict[tuple[str, str], object] = {}
    voos = []
    for r in dados.get("results") or []:
        if not isinstance(r, dict):
            continue
        milhas = _numero(r.get("miles"))
        if not milhas or milhas <= 0:
            continue
        nome_api = _texto(r.get("program"))
        programa = programa_do_mvo(db, nome_api, nomes)
        numero = _texto(r.get("flightNumber"))
        voo = Voo(programa_api=nome_api, programa=programa, numero=numero,
                  companhia=COMPANHIAS.get(numero[:2].upper(), ""), origem=_texto(r.get("origin")).upper(),
                  destino=_texto(r.get("destination")).upper(), saida=_texto(r.get("departureTime")),
                  chegada=_texto(r.get("arrivalTime")), minutos=_duracao_minutos(r),
                  paradas=_numero(r.get("stops")), milhas=int(milhas), taxa=float(_numero(r.get("tax"), 0) or 0),
                  cabine=_texto(r.get("cabin")), passageiros=passageiros, busca_id=busca.id if busca is not None else None,
                  conexoes=paradas_do_voo(r))
        if voo.paradas is None and voo.conexoes:
            voo.paradas = len(voo.conexoes)
        if (programa, voo.companhia) not in sugestoes:  # o markup pode ser do programa ou da companhia
            sugestoes[programa, voo.companhia] = precos.sugerir_preco(db, programa, 1000, agencia, voo.companhia or None)
        s = sugestoes[programa, voo.companhia]
        if s is not None and s.milheiro:
            voo.milheiro = s.milheiro
            voo.valor_milhas = round(voo.milhas_total / 1000 * s.milheiro * (1 + s.markup_pct / 100) + s.markup_valor, 2)
            voo.acima_do_limite = bool(s.limite_pontos and voo.milhas_total > s.limite_pontos)
        if custos.get(programa):
            voo.custo = round(voo.milhas_total / 1000 * custos[programa], 2)
        voos.append(voo)
    return sorted(voos, key=lambda v: (v.venda is None, v.venda if v.venda is not None else v.milhas, v.milhas, v.saida))


def ids_da_lista(texto) -> list[int]:
    """ "12,13,14" (as buscas de um sentido, uma por companhia) → [12, 13, 14]."""
    saida = []
    for parte in str(texto or "").replace(" ", "").split(","):
        if parte.isdigit() and int(parte) not in saida:
            saida.append(int(parte))
    return saida[:12]


def buscas_da_lista(db: Session, texto, tipo: str = "voos") -> list[BuscaVoeMilhas]:
    buscas = [db.get(BuscaVoeMilhas, i) for i in ids_da_lista(texto)]
    return [b for b in buscas if b is not None and b.tipo == tipo]


def ordenar_voos(voos: list[Voo]) -> list[Voo]:
    return sorted(voos, key=lambda v: (v.venda is None, v.venda if v.venda is not None else v.milhas, v.milhas, v.saida))


def voos_das_buscas(db: Session, buscas, tipo_preco: str = "B2C", ver_custo: bool = False,
                    passageiros: int | None = None, agencia: Agencia | None = None) -> list[Voo]:
    """Os voos de várias buscas do mesmo sentido (uma por companhia) numa lista só, os mais baratos primeiro. Aceita
    também uma busca só (ou None)."""
    if buscas is None or isinstance(buscas, BuscaVoeMilhas):
        buscas = [buscas] if buscas is not None else []
    voos = []
    for b in buscas:
        voos += voos_da_busca(db, b, tipo_preco, ver_custo, passageiros, agencia)
    return ordenar_voos(voos)


def mais_barato(voos: list[Voo]) -> Voo | None:
    """O voo de menor preço de venda (sem preço na lista: o de menos milhas)."""
    return voos[0] if voos else None


# ---------------------------------------------------------------- hotéis: uma tabela com o que vier


def hoteis_da_busca(busca: BuscaVoeMilhas | None, limite: int = 200) -> tuple[list[str], list[dict]]:
    """(colunas, linhas) dos hotéis devolvidos. A documentação não mostra o formato desta resposta: a tela usa os
    campos simples (texto e número) que vierem, na ordem em que aparecem, sem supor nomes."""
    dados = resposta_de(busca)
    lista = dados.get("results")
    if not isinstance(lista, list):
        lista = next((v for k, v in dados.items() if isinstance(v, list) and v and isinstance(v[0], dict)), [])
    colunas: list[str] = []
    linhas = []
    for item in lista[:limite]:
        if not isinstance(item, dict):
            continue
        linha = {}
        for nome, valor in item.items():
            if isinstance(valor, bool):
                valor = "sim" if valor else "não"
            if isinstance(valor, (str, int, float)) and str(valor).strip() != "":
                texto = str(valor).strip()
                if texto.startswith(("http://", "https://")) or len(texto) > 160:
                    continue  # endereços de imagem e textos longos não cabem na tabela
                linha[nome] = valor
                if nome not in colunas:
                    colunas.append(nome)
        if linha:
            linhas.append(linha)
    return colunas[:12], linhas


# ---------------------------------------------------------------- hotéis: os cartões da tela

# de que programa são os pontos de cada provedor (para o preço pela Lista de preços) e a logo de cada um
PROVEDOR_PROGRAMA = {"azul": "Azul", "smiles": "Smiles"}
PROVEDOR_COR = {"azul": "azul", "smiles": "gol"}

# a documentação não mostra a resposta dos hotéis: a tela procura os campos pelos nomes mais prováveis
_H_NOME = ("hotelname", "name", "nome", "hotel", "title", "nomehotel")
_H_MILHAS = ("points", "miles", "pointsprice", "totalpoints", "pricepoints", "pricemiles", "pontos", "milhas", "minpoints",
             "lowestpoints", "minimumpoints", "bestpoints", "pointsvalue", "amountpoints", "totalmiles")
_H_TAXA = ("taxes", "tax", "fees", "taxa", "taxas", "cashtaxes", "taxamount", "taxesamount", "fee")
_H_REAIS = ("cashprice", "pricebrl", "totalcash", "pricecash", "amountbrl", "cash", "money", "reais", "valor", "valorreais",
            "totalprice", "price")
_H_ESTRELAS = ("stars", "starrating", "hotelstars", "estrelas", "category", "categoria")
_H_FOTO = ("image", "imageurl", "mainimage", "photo", "photourl", "thumbnail", "thumb", "picture", "img", "foto",
           "images", "photos", "pictures", "fotos")
_H_LUGAR = ("address", "addressline", "fulladdress", "endereco", "neighborhood", "bairro", "location", "zonename", "zone",
            "city", "cidade")
_H_QUARTOS = ("rooms", "offers", "rates", "options", "quartos", "roomtypes")
_H_QUARTO = ("roomname", "roomtype", "name", "nome", "description", "board", "boardname", "regime")


def _norm(chave) -> str:
    return re.sub(r"[^a-z0-9]", "", str(chave).lower())


def _valor_num(valor) -> float | None:
    """45000, 45000.0, "45.000", "R$ 120,50" → número; o resto → None."""
    if isinstance(valor, bool):
        return None
    if isinstance(valor, (int, float)):
        return float(valor)
    if isinstance(valor, dict):   # {"amount": 120.5, "currency": "BRL"} e parecidos
        for k in ("amount", "value", "total", "valor", "points", "miles"):
            achado = next((v for c, v in valor.items() if _norm(c) == k), None)
            if achado is not None:
                return _valor_num(achado)
        return None
    if isinstance(valor, str):
        texto = re.sub(r"[^\d,.\-]", "", valor)
        if not re.search(r"\d", texto):
            return None
        if "," in texto:          # formato brasileiro: 1.234,56
            texto = texto.replace(".", "").replace(",", ".")
        elif texto.count(".") > 1 or re.fullmatch(r"\d{1,3}\.\d{3}", texto):
            texto = texto.replace(".", "")
        try:
            return float(texto)
        except ValueError:
            return None
    return None


def _campo(item: dict, nomes: tuple, fundo: int = 1):
    """O primeiro campo com um destes nomes (na ordem dos nomes), no próprio item ou um nível abaixo."""
    if not isinstance(item, dict):
        return None
    por_nome = {_norm(k): v for k, v in item.items()}
    for n in nomes:
        v = por_nome.get(n)
        if v not in (None, "", [], {}):
            return v
    if fundo > 0:
        for k, v in item.items():
            if isinstance(v, dict) and _norm(k) not in _H_QUARTOS:
                achado = _campo(v, nomes, fundo - 1)
                if achado not in (None, "", [], {}):
                    return achado
    return None


def _url(valor) -> str:
    if isinstance(valor, list):
        valor = valor[0] if valor else ""
    if isinstance(valor, dict):
        valor = _campo(valor, ("url", "src", "href", "link", "large", "medium", "original", "thumbnail"), 0)
    texto = str(valor or "").strip()
    return texto if texto.startswith("https://") else ""


@dataclass
class Quarto:
    """Um tipo de quarto do hotel (18/12: o dono quer escolher o quarto ao tocar no hotel). Valores como vieram, e o
    preço de venda pela Lista de preços quando há pontos."""
    nome: str
    regime: str = ""                 # "Café da manhã", "Somente quarto"…
    reembolsavel: bool = False
    cancelar_ate: date | None = None
    multa: float | None = None       # multa de cancelamento (R$), quando a resposta informa
    milhas: int | None = None
    taxa: float = 0.0
    reais: float | None = None
    valor_milhas: float | None = None
    custo: float | None = None
    acima_do_limite: bool = False

    @property
    def venda(self) -> float | None:
        return None if self.valor_milhas is None else round(self.valor_milhas + self.taxa, 2)

    @property
    def lucro(self) -> float | None:
        return None if self.valor_milhas is None or self.custo is None else round(self.valor_milhas - self.custo, 2)

    @property
    def rotulo(self) -> str:
        """"Quarto padrão com 1 cama de casal · Café da manhã", para o texto do cliente."""
        return " · ".join(x for x in (self.nome, self.regime) if x)


@dataclass
class Hotel:
    chave: str
    nome: str
    provedor: str            # "azul" ou "smiles"
    milhas: int | None       # pontos da hospedagem, como o Voe Milhas informa
    taxa: float = 0.0        # taxas em R$
    reais: float | None = None   # preço em dinheiro, quando a resposta trouxer
    estrelas: int | None = None
    foto: str = ""
    lugar: str = ""
    quarto: str = ""
    busca_id: int | None = None
    programa: str = ""       # o programa no MVO (Lista de preços e estoque)
    valor_milhas: float | None = None
    acima_do_limite: bool = False
    custo: float | None = None
    # 18/12: o que a resposta real traz para os filtros (Smiles): regime, cancelamento, nota, comodidades, posição
    regimes: list = field(default_factory=list)     # ["Café da manhã", "Somente quarto"]
    reembolsavel: bool = False                      # algum quarto com cancelamento grátis
    nota: float | None = None                       # nota dos hóspedes, de 0 a 5
    comodidades: list = field(default_factory=list)
    lat: float | None = None
    lng: float | None = None
    quartos: list = field(default_factory=list)     # os tipos de quarto (Quarto), o mais barato primeiro
    quarto_escolhido: int = 0                       # o que o cartão mostra (o mais barato)

    @property
    def venda(self) -> float | None:
        return None if self.valor_milhas is None else round(self.valor_milhas + self.taxa, 2)

    @property
    def lucro(self) -> float | None:
        return None if self.valor_milhas is None or self.custo is None else round(self.valor_milhas - self.custo, 2)

    @property
    def nome_provedor(self) -> str:
        return PROVEDORES.get(self.provedor, self.provedor.title())

    @property
    def cor(self) -> str:
        return PROVEDOR_COR.get(self.provedor, "")


REGIMES = (   # (nome na tela, pedaços do texto que o provedor manda), na ordem em que aparecem no filtro
    ("Somente quarto", ("somente apartamento", "somente quarto", "room only", "roomonly", "sem refeicao", "sem cafe",
                        "so hospedagem", "apenas hospedagem", "somente hospedagem", "accommodation only", "sem alimentacao")),
    ("Café da manhã", ("breakfast", "cafe da manha", "bed and breakfast", "cafe incluso", "com cafe")),
    ("Meia pensão", ("half board", "halfboard", "meia pensao", "cafe da manha e jantar", "cafe da manha + jantar",
                     "breakfast and dinner", "breakfast + dinner")),
    ("Pensão completa", ("full board", "fullboard", "pensao completa")),
    ("All inclusive", ("all inclusive", "allinclusive", "tudo incluido", "all-inclusive")),
)


def regime(texto) -> str:
    """"BreakFast", "Somente Apartamento", "Half Board" → o nome do regime na tela (o mesmo para os dois provedores)."""
    bruto = str(texto or "").strip()
    liso = re.sub(r"\s+", " ", unicodedata.normalize("NFKD", bruto).encode("ascii", "ignore").decode().lower())
    # "meia pensão" e "pensão completa" contêm "café da manhã" em alguns textos: os mais completos primeiro
    for nome, pedacos in reversed(REGIMES):
        if any(p in liso for p in pedacos):
            return nome
    return bruto[:1].upper() + bruto[1:40] if bruto else ""


_SIGLA_QUARTO = re.compile(r"^[A-Z0-9]{2,5}\s+-\s+")   # "TWC - Quarto padrão…" → "Quarto padrão…"


def _data_curta(valor) -> date | None:
    try:
        return date.fromisoformat(str(valor)[:10]) if valor else None
    except ValueError:
        return None


def _quartos_de(quartos, taxa_do_hotel: float) -> list[Quarto]:
    """Os tipos de quarto da resposta, sem repetidos (a Smiles manda o mesmo quarto mais de uma vez), o mais barato
    primeiro. Quarto sem preço nenhum fica de fora."""
    saida, vistos = [], set()
    for q in quartos if isinstance(quartos, list) else []:
        if not isinstance(q, dict) or q.get("available") is False:
            continue
        nome = str(_campo(q, ("roomname", "roomtype", "name", "nome", "description"), 0) or "").strip()
        nome = _SIGLA_QUARTO.sub("", nome)[:90]
        regimes = [regime(t) for t in _textos(_campo(q, ("boardtypes", "board", "boardname", "regime", "mealplan"), 0))]
        reg = next((r for r in regimes if r), "")
        milhas = _valor_num(_campo(q, _H_MILHAS))
        milhas = int(round(milhas)) if milhas and milhas > 0 else None
        taxa = _valor_num(_campo(q, _H_TAXA))
        taxa = round(taxa, 2) if taxa and taxa > 0 else taxa_do_hotel
        reais = _valor_num(_campo(q, _H_REAIS))
        reais = reais if reais and reais > 0 and not (milhas and abs(reais - milhas) < 0.01) else None
        if not milhas and reais is None:
            continue
        reembolsavel = q.get("refundable") is True
        politicas = q.get("cancellationPolicies") if isinstance(q.get("cancellationPolicies"), dict) else {}
        multa = None
        for pen in politicas.get("penalties") or []:
            preco = pen.get("price") if isinstance(pen, dict) else None
            valor = _valor_num(preco.get("amount")) if isinstance(preco, dict) else _valor_num(preco)
            if valor and valor > 0:
                multa = round(valor, 2)
                break
        chave = (nome.lower(), reg, reembolsavel, milhas, reais)
        if chave in vistos:
            continue
        vistos.add(chave)
        saida.append(Quarto(nome=nome or "Quarto", regime=reg, reembolsavel=reembolsavel,
                            cancelar_ate=_data_curta(q.get("cancelUntil")) if reembolsavel else None, multa=multa,
                            milhas=milhas, taxa=taxa, reais=reais))
    saida.sort(key=lambda q: (q.milhas is None, q.milhas or 0, q.reais if q.reais is not None else 0, not q.reembolsavel))
    return saida[:40]


def _textos(valor) -> list[str]:
    if isinstance(valor, str):
        return [valor] if valor.strip() else []
    if isinstance(valor, list):
        return [str(v).strip() for v in valor if isinstance(v, (str, int, float)) and str(v).strip()]
    return []


def _lista_de_hoteis(dados: dict) -> list:
    lista = dados.get("results")
    if not isinstance(lista, list):
        lista = next((v for k, v in dados.items() if isinstance(v, list) and v and isinstance(v[0], dict)), [])
    return lista


def _hotel_de(item: dict, padrao_provedor: str) -> Hotel | None:
    nome = _campo(item, _H_NOME)
    if isinstance(nome, dict):
        nome = _campo(nome, ("name", "nome", "title"), 0)
    nome = str(nome or "").strip()
    milhas = _valor_num(_campo(item, _H_MILHAS))
    taxa = _valor_num(_campo(item, _H_TAXA))
    quarto = ""
    quartos = _campo(item, _H_QUARTOS, 0)
    if isinstance(quartos, list):   # cada quarto com o seu preço: vale o de menos pontos
        opcoes = []
        for q in quartos:
            if not isinstance(q, dict):
                continue
            opcoes.append((_valor_num(_campo(q, _H_MILHAS)), _valor_num(_campo(q, _H_TAXA)),
                           str(_campo(q, _H_QUARTO, 0) or "").strip()))
        com_pontos = sorted([o for o in opcoes if o[0]], key=lambda o: o[0])
        escolhido = com_pontos[0] if com_pontos else (opcoes[0] if opcoes else None)
        if escolhido:
            if not milhas and escolhido[0]:
                milhas, taxa = escolhido[0], escolhido[1] if escolhido[1] is not None else taxa
            # sem pontos nos quartos, o nome do quarto do próprio hotel (o mais barato) vale mais que o primeiro da lista
            tem_nome = _campo(item, ("roomname", "roomtype"), 0)
            quarto = "" if (not com_pontos and isinstance(tem_nome, str) and tem_nome.strip()) else (
                escolhido[2] if isinstance(escolhido[2], str) else "")
    if not nome and not milhas:
        return None
    if not quarto:   # sem lista de quartos: o quarto ou o regime (café da manhã…) do próprio hotel
        sozinho = _campo(item, ("roomname", "roomtype", "room", "board", "boardname", "regime", "mealplan"), 0)
        quarto = sozinho.strip() if isinstance(sozinho, str) else ""
    estrelas = _valor_num(_campo(item, _H_ESTRELAS))
    estrelas = int(round(estrelas)) if estrelas and 1 <= estrelas <= 5 else None
    lugar = _campo(item, _H_LUGAR)
    if isinstance(lugar, dict):
        lugar = ", ".join(str(v) for v in lugar.values() if isinstance(v, str) and v.strip())
    provedor = str(_campo(item, ("provider", "source", "program", "provedor"), 0) or padrao_provedor).strip().lower()
    provedor = next((p for p in PROVEDORES if p in provedor), provedor)
    reais = _valor_num(_campo(item, _H_REAIS))
    if reais is not None and milhas and abs(reais - milhas) < 0.01:   # "price" era os pontos
        reais = None
    milhas_int = int(round(milhas)) if milhas and milhas > 0 else None
    # regime e cancelamento: do hotel e de cada quarto
    regimes, reembolsavel = [], item.get("refundable") is True
    for texto in _textos(_campo(item, ("boardtypes", "board", "boardname", "regime", "mealplan"), 0)):
        r = regime(texto)
        if r and r not in regimes:
            regimes.append(r)
    for q in quartos if isinstance(quartos, list) else []:
        if not isinstance(q, dict):
            continue
        reembolsavel = reembolsavel or q.get("refundable") is True
        for texto in _textos(_campo(q, ("boardtypes", "board", "boardname", "regime", "mealplan"), 0)):
            r = regime(texto)
            if r and r not in regimes:
                regimes.append(r)
    ordem = [n for n, _ in REGIMES]
    regimes.sort(key=lambda r: ordem.index(r) if r in ordem else 99)
    nota = _valor_num(_campo(item, ("rating", "reviewscore", "score", "nota", "guestrating"), 0))
    nota = round(nota / 2, 1) if nota and nota > 5 else (round(nota, 1) if nota and nota > 0 else None)
    comodidades = []
    for c in _textos(_campo(item, ("facilities", "amenities", "comodidades", "services"), 0))[:40]:
        if c[:60] not in comodidades:
            comodidades.append(c[:60])
    lat, lng = _valor_num(item.get("lat") or item.get("latitude")), _valor_num(item.get("lng") or item.get("longitude"))
    posicao_ok = lat is not None and lng is not None and -90 <= lat <= 90 and -180 <= lng <= 180 and (lat, lng) != (0, 0)
    if not str(lugar or "").strip():
        lugar = item.get("city") or ""
    return Hotel(chave="", nome=nome or "Hotel sem nome", provedor=provedor, milhas=milhas_int,
                 taxa=round(taxa or 0.0, 2) if taxa and taxa > 0 else 0.0, reais=reais if reais and reais > 0 else None,
                 estrelas=estrelas, foto=_url(_campo(item, _H_FOTO)), lugar=str(lugar or "").strip()[:140],
                 quarto=quarto[:80], regimes=regimes, reembolsavel=reembolsavel, nota=nota, comodidades=comodidades,
                 lat=lat if posicao_ok else None, lng=lng if posicao_ok else None,
                 quartos=_quartos_com_o_do_hotel(item, quartos, milhas_int, reais if reais and reais > 0 else None,
                                                 round(taxa or 0.0, 2) if taxa and taxa > 0 else 0.0))


def _quartos_com_o_do_hotel(item: dict, quartos, milhas: int | None, reais: float | None, taxa: float) -> list[Quarto]:
    """Os tipos de quarto; se o preço do próprio hotel (o quarto que ele anuncia) não está entre eles, ele entra
    também, para o cartão nunca mostrar um valor que não está na lista."""
    lista = _quartos_de(quartos, taxa)
    if not lista or not (milhas or reais):
        return lista
    if any((milhas and q.milhas == milhas) or (not milhas and q.reais == reais) for q in lista):
        return lista
    proprio = _quartos_de([{"name": item.get("roomName") or item.get("roomType") or "Quarto", "boardTypes": item.get("boardTypes"),
                            "refundable": item.get("refundable"), "cancelUntil": item.get("cancelUntil"),
                            "cancellationPolicies": item.get("cancellationPolicies"), "points": milhas, "price": reais}], taxa)
    return proprio + lista


def hoteis_cartoes(db: Session, busca: BuscaVoeMilhas | None, tipo_preco: str = "B2C", ver_custo: bool = False,
                   limite: int = 200) -> list[Hotel]:
    """Os hotéis de uma busca para os cartões da tela: nome, provedor, pontos, taxas, estrelas e foto (o que a
    resposta trouxer), com o preço de venda pela Lista de preços do programa do provedor. Os de menos pontos
    primeiro."""
    from .mvo import precos
    from .mvo.contas import resumo_por_programa

    if busca is None:
        return []
    pedidos = parametros_de(busca).get("providers") or []
    padrao = str(pedidos[0]) if len(pedidos) == 1 else ""
    tipo_preco = tipo_preco if tipo_preco in TIPOS_NEGOCIO else "B2C"
    agencia = None if tipo_preco == "B2C" else Agencia(tipo_negocio=tipo_preco)
    custos = {r["programa"]: r["custo_medio"] for r in resumo_por_programa(db)} if ver_custo else {}
    nomes: dict = {}
    sugestoes: dict = {}
    hoteis = []
    for i, item in enumerate(_lista_de_hoteis(resposta_de(busca))[:limite]):
        if not isinstance(item, dict):
            continue
        h = _hotel_de(item, padrao)
        if h is None:
            continue
        h.busca_id = busca.id
        h.chave = f"{busca.id}-{i}"
        nome_api = PROVEDOR_PROGRAMA.get(h.provedor)
        h.programa = programa_do_mvo(db, nome_api, nomes) if nome_api else ""
        for alvo in [h, *h.quartos]:   # o hotel (o quarto mais barato) e cada tipo de quarto
            if not (h.programa and alvo.milhas):
                continue
            if h.programa not in sugestoes:
                sugestoes[h.programa] = precos.sugerir_preco(db, h.programa, 1000, agencia)
            s = sugestoes[h.programa]
            if s is not None and s.milheiro:
                alvo.valor_milhas = round(alvo.milhas / 1000 * s.milheiro * (1 + s.markup_pct / 100) + s.markup_valor, 2)
                alvo.acima_do_limite = bool(s.limite_pontos and alvo.milhas > s.limite_pontos)
            if custos.get(h.programa):
                alvo.custo = round(alvo.milhas / 1000 * custos[h.programa], 2)
        h.quarto_escolhido = _quarto_do_hotel(h)
        hoteis.append(h)
    return ordenar_hoteis(hoteis)


def _quarto_do_hotel(h: Hotel) -> int:
    """Qual tipo de quarto é o que o cartão mostra de saída: o de mesmo preço do hotel (o mais barato)."""
    for i, q in enumerate(h.quartos):
        if (h.milhas and q.milhas == h.milhas) or (not h.milhas and h.reais is not None and q.reais == h.reais):
            return i
    return 0


def ordenar_hoteis(hoteis: list[Hotel]) -> list[Hotel]:
    return sorted(hoteis, key=lambda h: (h.milhas is None, h.milhas or 0, h.taxa, h.nome))


def hoteis_das_buscas(db: Session, buscas, tipo_preco: str = "B2C", ver_custo: bool = False) -> list[Hotel]:
    saida: list[Hotel] = []
    for b in buscas:
        saida += hoteis_cartoes(db, b, tipo_preco, ver_custo)
    return ordenar_hoteis(saida)


# ---------------------------------------------------------------- uso


def uso(db: Session, hoje: date | None = None) -> dict:
    """O que o MVO gastou no mês: créditos, buscas, quem buscou e as últimas buscas."""
    inicio = _inicio_do_mes(hoje)
    do_mes = select(BuscaVoeMilhas).where(BuscaVoeMilhas.criado_em >= inicio)
    creditos, buscas = db.execute(select(func.coalesce(func.sum(BuscaVoeMilhas.creditos), 0), func.count(BuscaVoeMilhas.id))
                                  .where(BuscaVoeMilhas.criado_em >= inicio, BuscaVoeMilhas.erro.is_(None))).one()
    por_usuario = db.execute(
        select(BuscaVoeMilhas.usuario, func.coalesce(func.sum(BuscaVoeMilhas.creditos), 0), func.count(BuscaVoeMilhas.id))
        .where(BuscaVoeMilhas.criado_em >= inicio, BuscaVoeMilhas.erro.is_(None)).group_by(BuscaVoeMilhas.usuario)
        .order_by(func.coalesce(func.sum(BuscaVoeMilhas.creditos), 0).desc())).all()
    ultimas = db.scalars(do_mes.order_by(BuscaVoeMilhas.id.desc()).limit(25)).all()
    return {"creditos": int(creditos or 0), "buscas": int(buscas or 0),
            "por_usuario": [(nome or "—", int(c or 0), int(n or 0)) for nome, c, n in por_usuario], "ultimas": ultimas}


def resumo_da_busca(busca: BuscaVoeMilhas) -> str:
    """"GRU → REC · 15/02/2027 · 1 passageiro" (ou o destino e as datas, nos hotéis), para as listas."""
    p = parametros_de(busca)

    def dia(texto) -> str:
        try:
            return date.fromisoformat(str(texto)).strftime("%d/%m/%Y")
        except ValueError:
            return str(texto or "")

    if busca.tipo == "voos":
        pessoas = _inteiro(p.get("passengers"), 1, 1, 9)
        return (f"{p.get('origin', '?')} → {p.get('destination', '?')} · {dia(p.get('departureDate'))} · "
                f"{pessoas} passageiro{'s' if pessoas != 1 else ''}")
    return f"{p.get('destinationName') or p.get('destinationID', '?')} · {dia(p.get('startDate'))} a {dia(p.get('endDate'))}"
