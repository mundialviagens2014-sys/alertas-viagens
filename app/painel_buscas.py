"""O painel "Buscar" da tela inicial (Fila de envio): onde procurar promoções de passagem e hotéis.

Cada busca é um botão do painel. Umas rodam na hora e trazem as promoções para a fila (Google Flights, Telegram e o
site da agência); outras abrem uma tela de pesquisa (Voe Milhas, que gasta créditos e por isso nunca roda sozinho, e
Hotéis). Só aparece o que está ligado e o que a pessoa pode usar.
"""
from dataclasses import dataclass
from datetime import date

from sqlalchemy.orm import Session

from . import coleta, voemilhas
from .config import settings
from .models import Usuario
from .permissoes import pode


@dataclass
class Busca:
    id: str            # google_flights, telegram, site, voemilhas, hoteis, hoteis_milhas
    nome: str
    faz: str           # o que ela procura, em poucas palavras
    icone: str         # símbolo de _icones_menu.html
    acao: str          # para onde vai
    agora: bool = False    # True: roda na hora (POST) e volta para a fila; False: abre a tela de pesquisa
    dica: str = ""     # a frase completa (aparece ao parar o mouse e é lida pelo leitor de tela)
    situacao: str = ""     # como está agora: a última leitura, o saldo de créditos, o que falta
    estado: str = ""   # "", "erro" ou "aviso": a cor da situação


@dataclass
class Grupo:
    titulo: str
    itens: list[Busca]


def _ultima(fonte: str, hoje: date | None = None) -> tuple[str, str]:
    """Como foi a última leitura de uma fonte que roda na hora: a hora (com o dia, se não foi hoje) e quantas
    promoções novas. Vazio se ela ainda não rodou desde que o servidor ligou."""
    r = coleta.ultima_execucao.get(fonte)
    if not r:
        return "", ""
    quando = str(r.get("em") or "")
    prefixo_de_hoje = (hoje or date.today()).strftime("%d/%m ")
    if quando.startswith(prefixo_de_hoje):
        quando = quando[len(prefixo_de_hoje):]
    if r.get("erro"):
        return f"{quando} · não concluiu", "erro"
    if r.get("sem_cota"):
        return f"{quando} · cota de hoje usada", "aviso"
    novas = int(r.get("criadas") or 0)
    return f"{quando} · {novas} nova{'' if novas == 1 else 's'}", ""


def _voemilhas(db: Session, usuario: Usuario) -> tuple[Busca, Busca] | None:
    """Os dois botões do Voe Milhas (voos e hotéis em milhas), para quem pode buscar; None para os outros."""
    if not (pode(usuario, "milhas_ver") and pode(usuario, "emitir")):
        return None
    conf = voemilhas.configuracao(db)
    configura = pode(usuario, "configurar")
    voos = Busca("voemilhas", "Voe Milhas", "voos em milhas", "plane", "/voos",
                 dica="Buscar voos em milhas no Voe Milhas, trecho por trecho (cada busca gasta créditos e a tela avisa "
                      "antes quanto)")
    hoteis = Busca("hoteis_milhas", "Em milhas", "Voe Milhas", "bed-double", "/voos/hoteis",
                   dica="Buscar diárias de hotel em milhas no Voe Milhas (Azul e Smiles; cada busca gasta créditos)")
    falta = ""
    if not voemilhas.configurada(conf):
        if not configura:      # sem chave e sem poder colar: o botão só levaria a um aviso
            return None
        falta = "falta ligar a chave"
        dica = "O Voe Milhas ainda não está ligado: cole a chave em Configurações → Voe Milhas"
    elif voemilhas.recusada(conf):
        falta = "falta liberar o IP"
        dica = "O Voe Milhas recusou o último pedido: falta liberar o IP do MVO na conta do Voe Milhas"
    if falta:
        for b in (voos, hoteis):
            b.situacao, b.estado, b.dica = falta, "aviso", dica
            if configura:      # quem pode resolver vai direto para onde se resolve
                b.acao = "/configuracoes/voemilhas"
        return voos, hoteis
    saldo, _ = voemilhas.saldo_conhecido(conf)
    if saldo is not None:
        voos.situacao = f"{saldo:,} crédito{'' if saldo == 1 else 's'}".replace(",", ".")
    return voos, hoteis


def atalhos(db: Session, usuario: Usuario) -> list[Busca]:
    """A fileira de cima da Fila de envio (desenho do dono, 14/12): Google Flights, Telegram e Site (leem na hora) e
    Hotéis (abre a pesquisa). Só o que está ligado."""
    saida: list[Busca] = []
    if settings.serpapi_key:
        situacao, estado = _ultima("google_flights")
        saida.append(Busca("google_flights", "Google Flights", "trechos dos clientes", "plane-takeoff",
                           "/coletar/google_flights", True,
                           "Buscar agora no Google Flights os trechos que os clientes querem", situacao, estado))
    if settings.telegram_api_id:
        situacao, estado = _ultima("telegram")
        saida.append(Busca("telegram", "Telegram", "grupos de promoção", "send", "/coletar/telegram", True,
                           "Ler agora as promoções dos grupos do Telegram", situacao, estado))
    if settings.site_firebase_projeto:
        situacao, estado = _ultima("site")
        saida.append(Busca("site", "Site da agência", "viagens à venda", "globe", "/coletar/site", True,
                           "Ler agora as viagens publicadas no site da agência", situacao, estado))
    if settings.serpapi_key:
        saida.append(Busca("hoteis", "Hotéis", "preços em reais", "bed-double", "/hoteis",
                           dica="Pesquisar os hotéis de uma cidade, com preços em reais (Google Hotels)"))
    return saida


def cartao_voemilhas(db: Session, usuario: Usuario) -> dict | None:
    """O cartão do Voe Milhas na Fila de envio, com a busca de voos ali mesmo. None para quem não pode buscar (e, sem a
    chave, para quem também não pode colar a chave)."""
    if not (pode(usuario, "milhas_ver") and pode(usuario, "emitir")):
        return None
    from .models_mvo import TIPOS_NEGOCIO

    conf = voemilhas.configuracao(db)
    configura = pode(usuario, "configurar")
    configurada = voemilhas.configurada(conf)
    if not configurada and not configura:
        return None
    from . import aeroportos, portal

    saldo, _ = voemilhas.saldo_conhecido(conf)
    recusada = configurada and voemilhas.recusada(conf)
    return {"configurada": configurada, "recusada": recusada, "configura": configura,
            "saldo": saldo, "programas": voemilhas.PROGRAMAS, "marcados": voemilhas.programas_padrao(conf),
            "cabines": voemilhas.CABINES, "tipos": TIPOS_NEGOCIO, "hoje": date.today(),
            # o mesmo formulário da tela Buscar voos (mvo/_busca_voos_form.html)
            "companhias": [(p, *portal.COMPANHIAS[p]) for p in portal.ORDEM], "disponivel": configurada and not recusada,
            "f": {"origem": "", "destino": "", "data_ida": "", "data_volta": "", "passageiros": 1, "cabine": "economy",
                  "programas": voemilhas.programas_padrao(conf)},
            "aeroportos": [[c, n] for c, n in aeroportos.opcoes()], "nacionais": sorted(aeroportos.BRASIL),
            "so_internacional": list(portal.SO_INTERNACIONAL)}


def da_fila(db: Session, usuario: Usuario) -> list[Grupo]:
    """Os grupos de busca que esta pessoa vê na Fila de envio (grupo sem nenhuma busca não aparece)."""
    passagens: list[Busca] = []
    if settings.serpapi_key:
        situacao, estado = _ultima("google_flights")
        passagens.append(Busca("google_flights", "Google Flights", "trechos dos clientes", "plane-takeoff",
                               "/coletar/google_flights", True,
                               "Buscar agora no Google Flights os trechos que os clientes querem", situacao, estado))
    if settings.telegram_api_id:
        situacao, estado = _ultima("telegram")
        passagens.append(Busca("telegram", "Telegram", "grupos de promoção", "send", "/coletar/telegram", True,
                               "Ler agora as promoções dos grupos do Telegram", situacao, estado))
    if settings.site_firebase_projeto:
        situacao, estado = _ultima("site")
        passagens.append(Busca("site", "Site da agência", "viagens à venda", "globe", "/coletar/site", True,
                               "Ler agora as viagens publicadas no site da agência", situacao, estado))
    hoteis: list[Busca] = []
    if settings.serpapi_key:
        hoteis.append(Busca("hoteis", "Em reais", "Google Hotels", "bed-double", "/hoteis",
                            dica="Pesquisar os hotéis de uma cidade, com preços em reais (Google Hotels)"))
    em_milhas = _voemilhas(db, usuario)
    if em_milhas:
        passagens.append(em_milhas[0])
        hoteis.append(em_milhas[1])
    grupos = [Grupo("Buscar promoções de passagens", passagens), Grupo("Buscar hotéis", hoteis)]
    return [g for g in grupos if g.itens]


# ---------------------------------------------------------------- hotéis (em reais e em milhas)


def modos_de_hotel(usuario: Usuario) -> list[str]:
    """Em reais (Google Hotels, quem cuida dos alertas) e em milhas (Voe Milhas, quem busca): o que a pessoa pode usar."""
    modos = []
    if settings.serpapi_key and pode(usuario, "alertas"):
        modos.append("reais")
    if pode(usuario, "milhas_ver") and pode(usuario, "emitir"):
        modos.append("milhas")
    return modos


def provedores_de_hotel() -> list[dict]:
    """Azul Viagens e Smiles Viagens, com a logo (a da Azul e a da GOL, dona da Smiles)."""
    return [{"provedor": p, "nome": nome, "cor": voemilhas.PROVEDOR_COR.get(p, ""),
             "logo": f"/static/companhias/{voemilhas.PROVEDOR_COR.get(p, '')}.png"} for p, nome in voemilhas.PROVEDORES.items()]


def cartao_hoteis(db: Session, usuario: Usuario) -> dict | None:
    """O cartão "Buscar hotéis" da Fila de envio: a busca ali mesmo, em reais ou em milhas. None para quem não pode
    nenhuma das duas."""
    from datetime import timedelta

    modos = modos_de_hotel(usuario)
    disponivel = False
    if "milhas" in modos:
        conf = voemilhas.configuracao(db)
        disponivel = voemilhas.configurada(conf) and not voemilhas.recusada(conf)
        if not voemilhas.configurada(conf) and not pode(usuario, "configurar"):
            modos.remove("milhas")
    if not modos:
        return None
    hoje = date.today()
    return {"id": "fila-hoteis", "modos": modos, "modo": modos[0], "acao_milhas": "/voos/hoteis", "plano": False,
            "auto_milhas": True, "compacto": True, "provedores": provedores_de_hotel(), "tipos_negocio": None,
            "hoje": hoje, "disponivel": disponivel,
            "f": {"cidade": "", "entrada": (hoje + timedelta(days=30)).isoformat(),
                  "saida": (hoje + timedelta(days=33)).isoformat(), "adultos": 2, "criancas": 0,
                  "provedores": list(voemilhas.PROVEDORES), "para": "B2C"}}

