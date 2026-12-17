"""Menu "Contas" do computador virtual: quando alguém abre o site de um programa (Smiles, LATAM, Azul…) no navegador
do computador virtual, a extensão (vm/extensao/contas.js) mostra as contas daquele programa que têm login e senha.

- Quem entra numa conta salva o acesso: a sessão do site (cookies e localStorage) vai cifrada para a conta, e o prazo
  de acesso começa (DIAS_ACESSO, geralmente 20 dias: o tempo em que a companhia deixa entrar sem pedir o código).
- Qualquer outra pessoa, no navegador dela, escolhe a mesma conta e entra com a sessão salva, sem o código.
- A lista vem com quem tem menos dias primeiro; depois as que expiraram; por último as que nunca foram acessadas.

Vale a chave da extensão (sai do segredo da máquina), como o botão "Enviar reserva ao MVO".
"""
from __future__ import annotations

import json
import re
from datetime import datetime

from sqlalchemy import or_
from sqlalchemy.orm import Session, joinedload

from ..cripto import SenhaIlegivel, cifrar, decifrar
from ..models_mvo import ContaPrograma

DIAS_ACESSO = 20
SESSAO_MAXIMA = 400_000  # caracteres do JSON da sessão (cookies + localStorage)

# site → (nome do programa na tela, palavras do nome do programa no MVO, domínios do site)
SITES: list[tuple[str, tuple[str, ...], tuple[str, ...]]] = [
    ("Smiles", ("smiles",), ("smiles.com.br", "voegol.com.br")),
    ("LATAM Pass", ("latam",), ("latam.com", "latamairlines.com")),
    ("Azul Fidelidade", ("azul",), ("voeazul.com.br", "tudoazul.com", "azulfidelidade.com.br")),
    ("TAP Miles&Go", ("tap",), ("flytap.com",)),
    ("AAdvantage", ("aadvantage", "american"), ("aa.com",)),
    ("Iberia Plus", ("iberia",), ("iberia.com",)),
    ("Livelo", ("livelo",), ("livelo.com.br",)),
    ("Esfera", ("esfera",), ("esfera.com.vc",)),
]


def site_do_endereco(host: str | None) -> tuple[str, tuple[str, ...], tuple[str, ...]] | None:
    host = (host or "").strip().lower().rstrip(".")
    if not re.fullmatch(r"[a-z0-9.-]{3,253}", host):
        return None
    for site in SITES:
        if any(host == d or host.endswith("." + d) for d in site[2]):
            return site
    return None


def dias_restantes(conta: ContaPrograma, agora: datetime | None = None) -> int | None:
    """Dias que ainda faltam do prazo de acesso (0 ou menos: expirou; None: nunca acessada pelo computador)."""
    if not conta.acesso_em:
        return None
    passados = ((agora or datetime.now()) - conta.acesso_em).days
    return DIAS_ACESSO - passados


def _ordem(item: dict) -> tuple:
    dias = item["dias"]
    if dias is None:
        return (2, 0, item["titular"].lower())
    if dias <= 0:
        return (1, -dias, item["titular"].lower())  # as que expiraram há menos tempo primeiro
    return (0, dias, item["titular"].lower())


def contas_do_site(db: Session, host: str | None) -> dict:
    site = site_do_endereco(host)
    if not site:
        return {"programa": None, "contas": []}
    nome, palavras, dominios = site
    filtro = or_(*[ContaPrograma.programa.ilike(f"%{p}%") for p in palavras])
    # o titular vem na mesma consulta (antes: uma consulta ao banco por conta, lento com centenas de contas)
    consulta = (db.query(ContaPrograma).options(joinedload(ContaPrograma.colaborador))
                .filter(filtro, ContaPrograma.ativa.is_(True))
                .filter(or_(ContaPrograma.login_cripto.isnot(None), ContaPrograma.senha_cripto.isnot(None))))
    agora = datetime.now()
    contas = []
    for conta in consulta.all():
        try:
            login, senha = decifrar(conta.login_cripto), decifrar(conta.senha_cripto)
        except SenhaIlegivel:
            login, senha = None, None
        if not (login or senha):
            continue
        col = conta.colaborador
        contas.append({
            "id": conta.id, "titular": col.nome if col else "", "programa": conta.programa,
            "numero": conta.numero or "", "email": conta.email_programa or "",
            "login": login or "", "senha": senha or "", "saldo": conta.saldo or 0,
            "dias": dias_restantes(conta, agora), "tem_sessao": bool(conta.sessao_cripto),
            "acesso_em": conta.acesso_em.strftime("%d/%m/%Y %H:%M") if conta.acesso_em else "",
        })
    contas.sort(key=_ordem)
    return {"programa": nome, "dominios": list(dominios), "dias_acesso": DIAS_ACESSO, "contas": contas}


def salvar_sessao(conta: ContaPrograma, dados: dict) -> int:
    """Guarda a sessão (cookies e localStorage) e começa o prazo. Devolve os dias de acesso."""
    cookies = dados.get("cookies")
    local = dados.get("local")
    if not isinstance(cookies, list) or not cookies:
        raise ValueError("Nenhum cookie do site: entre na conta antes de salvar o acesso.")
    sessao = {"cookies": [c for c in cookies if isinstance(c, dict)][:400],
              "local": local if isinstance(local, dict) else {}}
    texto = json.dumps(sessao, ensure_ascii=False)
    if len(texto) > SESSAO_MAXIMA:
        raise ValueError("A sessão deste site é grande demais para guardar.")
    conta.sessao_cripto = cifrar(texto)
    conta.acesso_em = datetime.now()
    return DIAS_ACESSO


def ler_sessao(conta: ContaPrograma) -> dict | None:
    try:
        texto = decifrar(conta.sessao_cripto)
    except SenhaIlegivel:
        return None
    if not texto:
        return None
    try:
        dados = json.loads(texto)
    except ValueError:
        return None
    return dados if isinstance(dados, dict) else None


def conta_do_site(db: Session, conta_id: int, host: str | None) -> ContaPrograma | None:
    """A conta, se for do programa do site aberto (o menu da Smiles não mexe numa conta da LATAM)."""
    site = site_do_endereco(host)
    conta = db.get(ContaPrograma, conta_id)
    if not site or not conta or not any(p in (conta.programa or "").lower() for p in site[1]):
        return None
    return conta
