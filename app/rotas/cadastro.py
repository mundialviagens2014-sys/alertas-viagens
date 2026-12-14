"""Cadastro do cliente por link (/cadastro): o mesmo formulário do Google, dentro do MVO, uma pergunta por vez.

A resposta entra pelo mesmo caminho das respostas do formulário do Google (importacao.interpretar/aplicar com
confirmar=True): vira cliente dos alertas, os trechos viram interesses e a mensagem de confirmação vai para a fila do
WhatsApp. Telefone já cadastrado só ganha os trechos novos.

Segurança (a página abre sem login):
- só grava; não mostra nada do que já existe (nem se o telefone já estava cadastrado);
- no máximo 6 envios por endereço a cada 15 minutos, e um campo escondido que só robôs preenchem;
- sem cache, sem indexação, sem abrir dentro de outro site; scripts e estilos só do próprio MVO.
"""
import calendar
import json
from datetime import date
from functools import lru_cache

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from .. import aeroportos, importacao
from ..config import settings
from ..database import get_db
from ..limite import Limitador
from ..web import chave_de_ip, endereco_site, templates

rotas = APIRouter()

envios = Limitador(maximo=6, janela=15 * 60)

ORIGENS = ["Fortaleza", "São Paulo", "Rio de Janeiro"]
SERVICOS = ["Passagem aérea", "Pacote", "Cruzeiro", "Expedição"]

CABECALHOS = {
    "Cache-Control": "no-store",
    "X-Robots-Tag": "noindex, nofollow, noarchive",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": (
        "default-src 'none'; img-src 'self'; style-src 'self'; script-src 'self'; font-src 'self'; "
        "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    ),
}


@lru_cache(maxsize=1)
def lugares_json() -> str:
    """O que o cadastro.js precisa para conferir a cidade antes de passar à próxima pergunta, sem consultar o
    servidor: as cidades com aeroporto que o sistema conhece, os países, estados e regiões (com a mensagem pronta,
    pedindo a cidade) e as respostas que valem como "qualquer destino"."""
    cidades = aeroportos.cidades_conhecidas()
    for codigo in aeroportos.AEROPORTOS:
        cidades.setdefault(codigo.lower(), aeroportos.nome_curto(codigo))
    amplos = {chave: aeroportos.pedir_cidade(chave) for chave in aeroportos.LUGARES_AMPLOS}
    return json.dumps({"cidades": cidades, "amplos": {k: v for k, v in amplos.items() if v},
                       "qualquer": sorted(q for q in importacao._QUALQUER if q)}, ensure_ascii=False,
                      separators=(",", ":"))


def conferir_lugares(texto: str) -> tuple[list[str], list[str]]:
    """(erros, não reconhecidos) do que a pessoa escreveu. País, estado ou região no lugar da cidade é erro: o
    alerta casa pelo aeroporto. Cidade que o sistema não conhece passa, mas fica anotada para a equipe."""
    erros, desconhecidos = [], []
    for lugar in importacao._lugares(texto):
        if importacao._normalizar(lugar) in importacao._QUALQUER or aeroportos.resolver(lugar):
            continue
        pedido = aeroportos.pedir_cidade(lugar)
        if pedido:
            erros.append(pedido)
        else:
            desconhecidos.append(lugar[:60])
    return erros, desconhecidos


def _pagina(request: Request, contexto: dict, status: int = 200):
    contexto = {"agencia": settings.agencia_nome, "site": endereco_site(request), "origens": ORIGENS,
                "servicos": SERVICOS, "dados": {}, "erros": [], "lugares": lugares_json(), **contexto}
    resposta = templates.TemplateResponse(request, "cadastro_cliente.html", contexto, status_code=status)
    resposta.headers.update(CABECALHOS)
    return resposta


@rotas.get("/cadastro", response_class=HTMLResponse)
def formulario(request: Request):
    return _pagina(request, {})


@rotas.post("/cadastro", response_class=HTMLResponse)
def enviar(
    request: Request,
    nome: str = Form(""),
    whatsapp: str = Form(""),
    origem: str = Form(""),
    origem_outra: str = Form(""),
    destino: str = Form(""),
    servicos: list[str] = Form([]),
    tem_data: str = Form(""),
    ida: str = Form(""),
    volta: str = Form(""),
    autoriza: str = Form(""),
    observacoes: str = Form(""),
    site_empresa: str = Form(""),  # escondido: gente não vê nem preenche
    db: Session = Depends(get_db),
):
    if site_empresa.strip():  # robô: finge que deu certo e não grava nada
        return _pagina(request, {"enviado": True, "primeiro_nome": ""})
    if not envios.tentar(chave_de_ip(request)):
        return _pagina(request, {"muitas_tentativas": True}, 429)

    nome, whatsapp, destino = nome.strip()[:160], whatsapp.strip()[:40], destino.strip()[:300]
    saida = (origem_outra if origem == "outro" else origem).strip()[:120]
    servicos = [s for s in servicos if s in SERVICOS + ["Todos"]]
    if "Todos" in servicos:
        servicos = ["Todos"]
    dados = {"nome": nome, "whatsapp": whatsapp, "origem": origem, "origem_outra": origem_outra.strip()[:120],
             "destino": destino, "servicos": servicos, "tem_data": tem_data, "ida": ida, "volta": volta,
             "autoriza": autoriza, "observacoes": observacoes.strip()[:1000]}

    erros = []
    if not nome:
        erros.append("Diga como podemos te chamar.")
    if not saida:
        erros.append("Diga de onde você pretende sair.")
    if not destino:
        erros.append("Diga para onde você quer viajar.")
    # país, estado ou região no lugar da cidade: pede a cidade (o cadastro.js já barra antes; aqui vale sem script)
    erros_destino, destinos_estranhos = conferir_lugares(destino)
    erros_origem, origens_estranhas = conferir_lugares(saida) if origem == "outro" else ([], [])
    erros.extend(f"De onde você sai: {e}" for e in erros_origem)
    erros.extend(f"Para onde você quer ir: {e}" for e in erros_destino)
    if not servicos:
        erros.append("Escolha pelo menos um tipo de serviço.")
    if autoriza not in ("sim", "nao"):
        erros.append("Responda se autoriza receber promoções pelo WhatsApp.")

    # só a ida: o alerta vale da ida até o fim daquele mês (um dia só deixaria passar quase toda promoção)
    if tem_data == "sim" and ida and not volta:
        try:
            d = date.fromisoformat(ida)
            volta = d.replace(day=calendar.monthrange(d.year, d.month)[1]).isoformat()
        except ValueError:
            pass
    notas = [f"Serviços: {', '.join(servicos)}"] if servicos else []
    if tem_data == "sim" and not (ida or volta):
        notas.append("Tem data em mente (não informou)")
    elif tem_data == "nao":
        notas.append("Sem data em mente")
    if dados["observacoes"]:
        notas.append(dados["observacoes"])
    # cidade que o sistema não conhece: o cliente entra sem alerta para ela; a equipe vê e acerta o trecho
    if origens_estranhas:
        notas.append(f"Saída não reconhecida: {', '.join(origens_estranhas)}")
    if destinos_estranhos:
        notas.append(f"Destino não reconhecido: {', '.join(destinos_estranhos)}")
    notas.append("Cadastro pelo link do MVO")
    linha = [nome, whatsapp, saida, destino, ida if tem_data == "sim" else "", volta if tem_data == "sim" else "",
             "Sim" if autoriza == "sim" else "Não", " · ".join(notas)]
    _, itens = importacao.interpretar(
        db, ["Nome", "WhatsApp", "Origem", "Destino", "Data de ida", "Data de volta", "Autoriza promoções",
             "Observações"], [linha], origem_padrao=None, consentimento_padrao=False)
    item = itens[0] if itens else None
    if item and any("telefone" in e for e in item.erros):
        erros.append("Confira o número do WhatsApp, com DDD (exemplo: 88 98887-0400).")
    if erros:
        return _pagina(request, {"dados": dados, "erros": erros}, 400)

    importacao.aplicar(db, itens, confirmar=True)
    return _pagina(request, {"enviado": True, "primeiro_nome": nome.split()[0].title()})
