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
