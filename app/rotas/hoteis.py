"""Tela Hotéis: pesquisa de hotéis por cidade (Google Hotels pela SerpApi), com as melhores opções para o gosto do
cliente e as promoções. Consulta interna da equipe: nada vai para o cliente."""
import logging
import re
from datetime import date, timedelta
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from .. import aeroportos, hoteis
from ..config import settings
from ..database import get_db
from ..models import Cliente, Usuario
from ..web import avisar, destino_seguro, exigir, ler_data, ler_numero, render, voltar

log = logging.getLogger(__name__)
rotas = APIRouter()
pode_alertas = exigir("alertas")


def _inteiro(valor: str | None, padrao: int, minimo: int, maximo: int) -> int:
    try:
        return max(minimo, min(maximo, int(valor)))
    except (TypeError, ValueError):
        return padrao


def _cliente_id(valor: str | None) -> int | None:
    """Aceita "12" ou "Maria Souza (#12)" (o que a lista de sugestões põe no campo)."""
    achado = re.search(r"(\d+)\)?\s*$", valor or "")
    return int(achado.group(1)) if achado else None


def _sugestao_do_cliente(cliente: Cliente, hoje: date) -> tuple[str, date | None, date | None]:
    """Cidade e datas do primeiro trecho ativo do cliente que tem destino (para já abrir a pesquisa)."""
    for i in sorted(cliente.interesses, key=lambda i: i.id):
        if i.ativo and i.destino:
            entrada = i.periodo_inicio if i.periodo_inicio and i.periodo_inicio > hoje else None
            saida = None
            if entrada:
                fim = i.periodo_fim if i.periodo_fim and i.periodo_fim > entrada else entrada + timedelta(days=4)
                saida = min(fim, entrada + timedelta(days=hoteis.MAX_NOITES))
            return aeroportos.nome_curto(i.destino), entrada, saida
    return "", None, None


@rotas.get("/hoteis", response_class=HTMLResponse)
def tela(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_alertas)):
    q = request.query_params
    hoje = date.today()
    cliente = None
    cliente_id = _cliente_id(q.get("cliente"))
    if cliente_id:
        cliente = db.get(Cliente, cliente_id)
    cidade = (q.get("cidade") or "").strip()[:120]
    entrada, saida = ler_data(q.get("entrada")), ler_data(q.get("saida"))
    if cliente and not cidade:
        cidade, entrada_c, saida_c = _sugestao_do_cliente(cliente, hoje)
        entrada, saida = entrada or entrada_c, saida or saida_c
    entrada = entrada if entrada and entrada >= hoje else hoje + timedelta(days=30)
    if not saida or saida <= entrada:
        saida = entrada + timedelta(days=3)
    saida = min(saida, entrada + timedelta(days=hoteis.MAX_NOITES))
    adultos = _inteiro(q.get("adultos"), 2, 1, 10)
    criancas = _inteiro(q.get("criancas"), 0, 0, 6)
    filtros = hoteis.limpar_gostos({"estrelas_min": q.get("estrelas"), "nota_min": q.get("nota"),
                                    "preco_max": ler_numero(q.get("preco_max")), "tipo": q.get("tipo"),
                                    "comodidades": q.getlist("comodidade")})
    filtros["so_promocoes"] = q.get("promocoes") == "1"
    filtros["cancelamento"] = q.get("cancelamento") == "1"
    ordem = q.get("ordem") if q.get("ordem") in hoteis.ORDENS else "melhores"
    gostos = hoteis.gostos(db, cliente.id if cliente else None)

    resultado, lista, erro = None, [], None
    if cidade and "cidade" in q:
        params = hoteis.parametros(cidade, entrada, saida, adultos, criancas, filtros)
        try:
            resultado = hoteis.pesquisar(db, params, forcar=q.get("nova") == "1")
        except (hoteis.HoteisNaoConfigurado, hoteis.SemCota) as e:
            erro = str(e)
        except (httpx.HTTPError, RuntimeError, ValueError) as e:
            log.warning("Hotéis %s: %s", cidade, e)
            erro = "A pesquisa de hotéis não respondeu agora. Tente de novo em instantes."
        if resultado:
            lista = hoteis.ordenar(resultado["hoteis"], gostos, ordem, filtros["comodidades"])
            if filtros["tipo"]:
                do_tipo = [h for h in lista if hoteis._e_do_tipo(h, filtros["tipo"])]
                lista = do_tipo or lista   # o Google nem sempre diz o tipo: sem nenhum, mostra todos
            if filtros["so_promocoes"]:
                lista = [h for h in lista if h["promocao"]] or lista

    base = [(k, v) for k, v in q.multi_items() if k not in ("ordem", "nova")]
    links_ordem = {o: "/hoteis?" + urlencode(base + [("ordem", o)]) for o in hoteis.ORDENS}
    link_nova = "/hoteis?" + urlencode(base + [("ordem", ordem), ("nova", "1")])
    volta = "/hoteis?" + urlencode([(k, v) for k, v in q.multi_items() if k != "nova"]) if q else "/hoteis"
    return render(
        request, "hoteis.html", usuario,
        cidade=cidade, entrada=entrada, saida=saida, noites=(saida - entrada).days, adultos=adultos, criancas=criancas,
        filtros=filtros, ordem=ordem, cliente=cliente, gostos=gostos, tem_gostos=hoteis.tem_gostos(gostos),
        resultado=resultado, lista=lista, resumo=hoteis.resumo(lista), erro=erro,
        comodidades=hoteis.COMODIDADES, tipos=hoteis.TIPOS, ordens=hoteis.ORDENS, notas=sorted(hoteis.NOTAS),
        uso=hoteis.uso(db, hoje), configurado=bool(settings.serpapi_key), hoje=hoje,
        links_ordem=links_ordem, link_nova=link_nova, volta=volta,
        hb=_formulario(usuario, cidade, entrada, saida, adultos, criancas, hoje, configurado=bool(settings.serpapi_key), db=db),
    )


def _formulario(usuario: Usuario, cidade: str, entrada: date, saida: date, adultos: int, criancas: int, hoje: date,
                configurado: bool, db: Session) -> dict:
    """A busca no desenho da busca de voos, com a chave Em reais ⇄ Em milhas (quem pode buscar no Voe Milhas)."""
    from .. import painel_buscas, voemilhas

    modos = painel_buscas.modos_de_hotel(usuario)
    if "reais" not in modos:   # sem a SerpApi: a tela ainda abre, com o aviso no alto
        modos.insert(0, "reais")
    disponivel = False
    if "milhas" in modos:
        conf = voemilhas.configuracao(db)
        disponivel = voemilhas.configurada(conf) and not voemilhas.recusada(conf)
    return {"id": "form-hoteis", "modos": modos, "modo": "reais", "acao_milhas": "/voos/hoteis", "plano": False,
            "auto_milhas": True, "compacto": False, "provedores": painel_buscas.provedores_de_hotel(),
            "tipos_negocio": None, "hoje": hoje, "disponivel": disponivel,
            "f": {"cidade": cidade, "entrada": entrada.isoformat(), "saida": saida.isoformat(), "adultos": min(adultos, 9),
                  "criancas": criancas, "provedores": list(voemilhas.PROVEDORES), "para": "B2C"}}


@rotas.post("/hoteis/gostos/{cliente_id}")
async def salvar_gostos(cliente_id: int, request: Request, db: Session = Depends(get_db),
                        usuario: Usuario = Depends(pode_alertas)):
    cliente = db.get(Cliente, cliente_id)
    form = await request.form()
    volta = destino_seguro(form.get("volta"), f"/hoteis?cliente={cliente_id}")
    if not cliente:
        avisar(request, "Cliente não encontrado.", "erro")
        return voltar("/hoteis")
    hoteis.guardar_gostos(db, cliente.id, {
        "estrelas_min": form.get("estrelas_min"), "nota_min": form.get("nota_min"),
        "preco_max": ler_numero(form.get("preco_max")), "comodidades": form.getlist("comodidades"),
        "tipo": form.get("tipo"), "observacao": form.get("observacao"),
    })
    avisar(request, f"Gostos de hotel de {cliente.nome.split()[0]} guardados.")
    return voltar(volta)
