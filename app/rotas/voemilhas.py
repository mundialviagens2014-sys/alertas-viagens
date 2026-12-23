"""Voe Milhas: Buscar voos em milhas e hotéis em milhas (Manager → Consulta) e Configurações → Voe Milhas.

Toda busca paga é um POST pedido por uma pessoa (nunca automático) e leva para uma página com a resposta guardada:
recarregar a página ou voltar nela não gasta crédito de novo.
"""
from __future__ import annotations

import json
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from sqlalchemy.orm import Session

from .. import aeroportos, comparativo, voemilhas_fila
from .. import voemilhas as vm
from ..database import get_db
from ..models import Usuario
from ..models_mvo import TIPOS_NEGOCIO, BuscaVoeMilhas
from ..mvo.contas import registrar
from ..painel_buscas import modos_de_hotel, provedores_de_hotel
from ..permissoes import pode
from ..web import Inteiro, _dinheiro, avisar, exigir, ip_de, ler_data, render, templates, voltar

log = logging.getLogger(__name__)
rotas = APIRouter()
pode_buscar = exigir("milhas_ver", "emitir")
pode_configurar = exigir("configurar")


def _busca(db: Session, busca_id: int, tipo: str) -> BuscaVoeMilhas | None:
    busca = db.get(BuscaVoeMilhas, busca_id) if busca_id else None
    return busca if busca is not None and busca.tipo == tipo and busca.erro is None else None


def _situacao(db: Session, conf: dict) -> dict:
    """Os números do topo das telas: saldo conhecido, gasto do mês e teto."""
    saldo, quando = vm.saldo_conhecido(conf)
    return {"configurada": vm.configurada(conf), "recusada": vm.recusada(conf), "saldo": saldo, "saldo_em": quando,
            "creditos_mes": vm.creditos_do_mes(db), "teto": vm.teto_mes(conf), "cache_min": vm.cache_min(conf)}


def _aeroporto(texto: str) -> str | None:
    """O código do aeroporto: pelo nome ou código que o MVO conhece; ou as 3 letras digitadas."""
    texto = (texto or "").strip()
    codigo = aeroportos.resolver(texto)
    if codigo:
        return codigo
    return texto.upper() if len(texto) == 3 and texto.isalpha() else None


def _sugestoes(conf: dict, texto: str) -> str:
    """O aeroporto não foi reconhecido: o que o autocomplete (grátis) do Voe Milhas acha com esse nome."""
    try:
        achados = vm.aeroportos_api(conf, texto)[:6]
    except vm.FalhaVoeMilhas:
        achados = []
    if not achados:
        return f"Não achei o aeroporto “{texto}”. Escreva o código de 3 letras (como FOR ou GRU)."
    lista = "; ".join(f"{a['code']} ({a.get('city') or a.get('name') or ''})" for a in achados)
    return f"Não achei o aeroporto “{texto}”. O Voe Milhas conhece: {lista}. Escreva o código de 3 letras."


# ---------------------------------------------------------------- voos


def _lugar(codigo: str | None) -> str:
    """"Fortaleza (FOR)" quando o MVO conhece o aeroporto; senão, só o código."""
    codigo = (codigo or "").upper()
    return f"{aeroportos.nome_curto(codigo)} ({codigo})" if codigo in aeroportos.AEROPORTOS else codigo


def _cotacao(voo: vm.Voo, sentido: dict) -> str:
    """O texto pronto para mandar ao cliente (botão Copiar): trecho, voo e o preço por pessoa."""
    linhas = [f"✈️ {_lugar(sentido['origem'])} → {_lugar(sentido['destino'])}"]
    detalhes = [f"{sentido['data']:%d/%m/%Y}" if sentido["data"] else "", " ".join(x for x in (voo.companhia, voo.numero) if x),
                f"{voo.saida} → {voo.chegada}" if voo.saida and voo.chegada else "",
                "direto" if voo.direto else "", vm.CABINES.get(voo.cabine, "")]
    linhas.append("📅 " + " · ".join(d for d in detalhes if d))
    tempo = [f"{voo.duracao} de viagem" if voo.duracao else "", "" if voo.direto else voo.paradas_detalhe]
    if any(tempo):
        linhas.append("⏱️ " + " · ".join(t for t in tempo if t))
    if voo.venda_por_passageiro is not None:
        linhas.append(f"💰 {_dinheiro(voo.venda_por_passageiro)} por pessoa, com a taxa de embarque")
        if voo.passageiros > 1:
            linhas.append(f"👥 {voo.passageiros} passageiros: {_dinheiro(voo.venda)}")
    linhas.append("⚠️ Valor sujeito a alteração e à disponibilidade.")
    return "\n".join(linhas)


@rotas.post("/voos/whatsapp")
def voo_pelo_whatsapp(request: Request, final: str = Form(""), resumo: str = Form(""), db: Session = Depends(get_db),
                      usuario: Usuario = Depends(pode_buscar)):
    """Anota no Registro de acessos que alguém abriu o WhatsApp com a cotação de um voo (23/12). O envio é feito pela
    própria pessoa no WhatsApp Web; do número só chega aqui o final."""
    final = "".join(c for c in final if c.isdigit())[-4:]
    registrar(db, usuario, "voo_whatsapp", f"número com final {final}" if final else "WhatsApp",
              " ".join(resumo.split())[:200] or "cotação de voo", ip_de(request))
    db.commit()
    return JSONResponse({"ok": True})


def _sentido(nome: str, busca: BuscaVoeMilhas | None, voos: list) -> dict | None:
    """O que a tela mostra de um sentido (ida ou volta): o que foi pedido, o que voltou e os voos."""
    if busca is None:
        return None
    p = vm.parametros_de(busca)
    pedidos = [str(x) for x in (p.get("programs") or [])]
    ok = [x.strip() for x in (busca.programas_ok or "").split(",") if x.strip()]
    sentido = {"nome": nome, "busca": busca, "voos": voos, "origem": p.get("origin"), "destino": p.get("destination"),
               "data": ler_data(p.get("departureDate")), "passageiros": p.get("passengers") or 1,
               "cabine": p.get("cabin") or "economy", "pedidos": pedidos, "ok": ok,
               "sem": [x for x in pedidos if x not in ok], "melhor": vm.mais_barato(voos),
               "programas": [x for x in vm.PROGRAMAS if any(v.programa_api == x for v in voos)]}
    sentido["cotacoes"] = [_cotacao(v, sentido) for v in voos]
    return sentido


_em_paralelo = ThreadPoolExecutor(max_workers=4, thread_name_prefix="voemilhas")


def _buscar_volta(parametros: dict) -> tuple[int | None, str]:
    """A busca da volta, numa ligação própria ao banco (roda junto com a da ida). Devolve (id da busca, "cache" ou
    "") ou (None, o recado do erro)."""
    from ..database import SessionLocal

    with SessionLocal() as outra:
        try:
            busca = vm.buscar_voos(outra, **parametros)
        except vm.FalhaVoeMilhas as e:
            return None, str(e)
        return busca.id, "cache" if busca.do_cache else ""


@rotas.get("/voos", response_class=HTMLResponse)
def tela_voos(request: Request, ida: str = "", volta: str = "", origem: str = "", destino: str = "",
              data_ida: str = "", data_volta: str = "", passageiros: Inteiro = 1, cabine: str = "economy",
              programa: list[str] = Query([]), para: str = "B2C", auto: str = "", db: Session = Depends(get_db),
              usuario: Usuario = Depends(pode_buscar)):
    from .. import aeroportos as aero
    from .. import portal

    conf = vm.configuracao(db)
    buscas_ida = [b for b in vm.buscas_da_lista(db, ida) if b.erro is None]
    buscas_volta = [b for b in vm.buscas_da_lista(db, volta) if b.erro is None]
    para = para if para in TIPOS_NEGOCIO else "B2C"
    ver_custo = pode(usuario, "custos")
    feita = vm.parametros_de(buscas_ida[0]) if buscas_ida else {}
    feita_volta = vm.parametros_de(buscas_volta[0]) if buscas_volta else {}
    programas_feitos = []
    for b in buscas_ida:
        programas_feitos += [p for p in vm.parametros_de(b).get("programs") or [] if p not in programas_feitos]
    formulario = {
        "origem": feita.get("origin") or (_aeroporto(origem) or origem), "destino": feita.get("destination") or (_aeroporto(destino) or destino),
        "data_ida": feita.get("departureDate") or data_ida, "data_volta": feita_volta.get("departureDate") or data_volta,
        "passageiros": feita.get("passengers") or max(1, min(9, passageiros)),
        "cabine": feita.get("cabin") or (cabine if cabine in vm.CABINES else "economy"),
        "programas": programas_feitos or vm.programas_validos(programa) or vm.programas_padrao(conf),
    }
    ida_s = _sentido_de("Ida", buscas_ida, vm.voos_das_buscas(db, buscas_ida, para, ver_custo))
    volta_s = _sentido_de("Volta", buscas_volta, vm.voos_das_buscas(db, buscas_volta, para, ver_custo))
    sentidos = [s for s in (ida_s, volta_s) if s]
    return render(request, "mvo/voos.html", usuario, conf=conf, situacao=_situacao(db, conf), f=formulario,
                  sentidos=sentidos, para=para, tipos_negocio=TIPOS_NEGOCIO, programas=vm.PROGRAMAS,
                  cabines=vm.CABINES, ver_custo=ver_custo, hoje=date.today(), lugar=_lugar,
                  pode_configurar=pode(usuario, "configurar"), aba="voos",
                  companhias=[(p, *portal.COMPANHIAS[p]) for p in portal.ORDEM], **_marcas(),
                  cias_busca=_companhias_da_tela(sentidos), nacionais=sorted(aero.BRASIL),
                  so_internacional=list(portal.SO_INTERNACIONAL),
                  lista_aeroportos=[[c, n] for c, n in aero.opcoes()], auto=auto == "1" and not sentidos,
                  ids={"ida": [b.id for b in buscas_ida], "volta": [b.id for b in buscas_volta]},
                  comparativo=_comparativo_guardado(db, sentidos),
                  disponivel=vm.configurada(conf) and not vm.recusada(conf))


@rotas.post("/voos/buscar")
def buscar_voos(request: Request, origem: str = Form(""), destino: str = Form(""), data_ida: str = Form(""),
                data_volta: str = Form(""), passageiros: str = Form("1"), cabine: str = Form("economy"),
                programa: list[str] = Form([]), para: str = Form("B2C"), forcar: str = Form(""),
                db: Session = Depends(get_db), usuario: Usuario = Depends(pode_buscar)):
    conf = vm.configuracao(db)
    programas = vm.programas_validos(programa)
    para = para if para in TIPOS_NEGOCIO else "B2C"
    com_script = request.headers.get("x-requested-with") == "fetch"
    de_volta = "/voos?" + urlencode(
        [("origem", origem), ("destino", destino), ("data_ida", data_ida), ("data_volta", data_volta),
         ("passageiros", passageiros), ("cabine", cabine), ("para", para)] + [("programa", p) for p in programas])
    if not vm.configurada(conf):
        return _recusar(request, com_script, "Falta a chave do Voe Milhas. O Administrador cola em Configurações → Voe Milhas.", de_volta)
    if not programas:
        return _recusar(request, com_script, "Marque pelo menos um programa.", de_volta)
    cod_origem, cod_destino = _aeroporto(origem), _aeroporto(destino)
    for texto, codigo in ((origem, cod_origem), (destino, cod_destino)):
        if not codigo:
            return _recusar(request, com_script, _sugestoes(conf, texto) if texto.strip() else "Escolha a origem e o destino.", de_volta)
    ida, volta = ler_data(data_ida), ler_data(data_volta)
    if ida is None:
        return _recusar(request, com_script, "Escolha a data da ida.", de_volta)
    if volta is not None and volta < ida:
        return _recusar(request, com_script, "A volta não pode ser antes da ida.", de_volta)

    from ..portal import SO_INTERNACIONAL, nacional

    aviso_tap = ""
    if nacional(cod_origem, cod_destino) and any(p in SO_INTERNACIONAL for p in programas):
        programas = [p for p in programas if p not in SO_INTERNACIONAL]   # a TAP não faz voo dentro do Brasil
        if not programas:
            return _recusar(request, com_script, "A TAP não faz voos dentro do Brasil. Marque outro programa.", de_volta)
        aviso_tap = "Voo dentro do Brasil: a TAP ficou de fora da busca (não faz voos nacionais)."
        if not com_script:
            avisar(request, aviso_tap)
    if com_script:   # a página roda uma companhia de cada vez (todas juntas) e mostra os voos chegando
        try:
            vm._conferir_teto(db, conf, len(programas) * (2 if volta else 1))
        except vm.FalhaVoeMilhas as e:
            return _recusar(request, True, str(e), de_volta)
        return JSONResponse(_plano(cod_origem, cod_destino, ida, volta, passageiros, cabine, programas, para,
                                   bool(forcar), aviso_tap))
    comum = dict(passageiros=passageiros, cabine=cabine, programas=programas, usuario=usuario.nome,
                 forcar=bool(forcar), conf=conf)
    # ida e volta ao mesmo tempo: a volta roda noutra linha de execução, com a própria ligação ao banco
    tarefa_volta = None
    if volta is not None:
        tarefa_volta = _em_paralelo.submit(_buscar_volta, dict(comum, origem=cod_destino, destino=cod_origem, data=volta))
    try:
        busca_ida = vm.buscar_voos(db, origem=cod_origem, destino=cod_destino, data=ida, **comum)
    except vm.FalhaVoeMilhas as e:
        if tarefa_volta is not None:
            tarefa_volta.result()
        avisar(request, str(e), "erro")
        return voltar(de_volta)
    avisar(request, _recado("Ida", busca_ida))
    destino_final = {"ida": busca_ida.id, "para": para}
    busca_volta = None
    if tarefa_volta is not None:
        volta_id, falha = tarefa_volta.result()
        busca_volta = db.get(BuscaVoeMilhas, volta_id) if volta_id else None
        if busca_volta is not None:
            busca_volta.do_cache = falha == "cache"
            destino_final["volta"] = busca_volta.id
            avisar(request, _recado("Volta", busca_volta))
        else:
            avisar(request, f"A ida foi buscada, mas a volta não: {falha}", "erro")
            destino_final["data_volta"] = volta.isoformat()
    if volta is None or busca_volta is not None:   # busca completa: o mais barato vai para a Fila de envio, para conferir
        _mais_barato_para_a_fila(request, db, busca_ida, busca_volta, usuario)
    return voltar("/voos?" + urlencode(destino_final))


def _recusar(request: Request, com_script: bool, texto: str, de_volta: str):
    if com_script:
        return JSONResponse({"erro": texto}, status_code=400)
    avisar(request, texto, "erro")
    return voltar(de_volta)


def _plano(origem: str, destino: str, ida: date, volta: date | None, passageiros, cabine: str, programas: list[str],
           para: str, forcar: bool, aviso: str = "") -> dict:
    """O plano da busca para a página: uma etapa por companhia e sentido, cada uma uma chamada a /voos/etapa."""
    from .. import portal

    try:
        pax = max(1, min(9, int(passageiros or 1)))
    except ValueError:
        pax = 1
    escolhidos = [p for p in portal.ORDEM if p in programas] + [p for p in programas if p not in portal.ORDEM]
    etapas = []
    for sentido, de, ate, dia in (("ida", origem, destino, ida), ("volta", destino, origem, volta)):
        if dia is None:
            continue
        for prog in escolhidos:
            etapas.append({"i": len(etapas), "sentido": sentido, "programa": prog, "companhia": portal.companhia(prog),
                           "cor": portal.COMPANHIAS.get(prog, ("", ""))[1], "estado": "esperando", "url": "/voos/etapa",
                           "dados": {"sentido": sentido, "origem": de, "destino": ate, "data": dia.isoformat(),
                                     "passageiros": pax, "cabine": cabine, "programa": prog, "para": para,
                                     "forcar": "1" if forcar else ""}})
    companhias = [{"programa": p, "companhia": portal.companhia(p), "cor": portal.COMPANHIAS.get(p, ("", ""))[1],
                   "logo": portal.logo(p), "estado": "esperando", "voos": 0, "menor": None} for p in escolhidos]
    comparar = [{"sentido": sentido, "dados": {"origem": de, "destino": ate, "data": dia.isoformat(), "cabine": cabine}}
                for sentido, de, ate, dia in (("ida", origem, destino, ida), ("volta", destino, origem, volta)) if dia]
    return {"id": 0, "etapas": etapas, "companhias": companhias, "endereco": "", "endereco_base": "/voos?" + urlencode({"para": para}),
            "comparativo": comparar,
            "fila_url": "/voos/fila", "aviso": aviso, "de": _lugar(origem), "para": _lugar(destino),
            "ida": ida.strftime("%d/%m/%Y"), "volta": volta.strftime("%d/%m/%Y") if volta else "", "passageiros": pax,
            "origem": origem, "destino": destino}


def _sentido_de(nome: str, buscas: list[BuscaVoeMilhas], voos: list, origem: str = "", destino: str = "",
                dia: date | None = None, passageiros: int = 1, cabine: str = "economy") -> dict | None:
    """Um sentido da tela (ida ou volta), juntando as buscas de cada companhia."""
    if not buscas:
        return None
    p = vm.parametros_de(buscas[0])
    sentido = {"nome": nome, "buscas": buscas, "ids": ",".join(str(b.id) for b in buscas), "voos": voos,
               "origem": p.get("origin") or origem, "destino": p.get("destination") or destino,
               "data": ler_data(p.get("departureDate")) or dia, "passageiros": p.get("passengers") or passageiros,
               "cabine": p.get("cabin") or cabine}
    sentido["cotacoes"] = {f"{v.programa}|{v.numero}|{v.saida}": _cotacao(v, sentido) for v in voos}
    return sentido


def _companhias_da_tela(sentidos: list[dict]) -> list[dict]:
    """Os cartões das companhias numa busca já feita: quantos voos e o menor preço de cada uma."""
    from .. import portal

    pedidos: list[str] = []
    for s in sentidos:
        for b in s["buscas"]:
            for prog in vm.parametros_de(b).get("programs") or []:
                if prog not in pedidos:
                    pedidos.append(prog)
    ordem = [p for p in portal.ORDEM if p in pedidos] + [p for p in pedidos if p not in portal.ORDEM]
    saida = []
    for prog in ordem:
        voos = [v for s in sentidos for v in s["voos"] if v.programa_api == prog]
        precos = [v.venda_por_passageiro for v in voos if v.venda_por_passageiro is not None]
        saida.append({"programa": prog, "companhia": portal.companhia(prog), "cor": portal.COMPANHIAS.get(prog, ("", ""))[1],
                      "logo": portal.logo(prog), "estado": "ok" if voos else "vazio", "voos": len(voos),
                      "menor": min(precos) if precos else None, "recado": None})
    return saida


@rotas.post("/voos/etapa")
def etapa(request: Request, sentido: str = Form("ida"), origem: str = Form(""), destino: str = Form(""),
          data: str = Form(""), passageiros: str = Form("1"), cabine: str = Form("economy"), programa: str = Form(""),
          para: str = Form("B2C"), forcar: str = Form(""), db: Session = Depends(get_db),
          usuario: Usuario = Depends(pode_buscar)):
    """Uma companhia num sentido: busca no Voe Milhas e devolve os cartões dos voos (a tela mostra enquanto as outras
    companhias ainda buscam)."""
    from .. import portal

    conf = vm.configuracao(db)
    para = para if para in TIPOS_NEGOCIO else "B2C"
    sentido = "volta" if sentido == "volta" else "ida"
    dia = ler_data(data)
    publico = {"sentido": sentido, "programa": programa, "companhia": portal.companhia(programa), "html": "",
               "voos": 0, "menor": None, "busca_id": None}
    if programa not in vm.PROGRAMAS or dia is None:
        return JSONResponse({**publico, "estado": "erro", "recado": "Busca inválida."}, status_code=400)
    try:
        busca = vm.buscar_voos(db, origem=origem, destino=destino, data=dia, passageiros=passageiros, cabine=cabine,
                               programas=[programa], usuario=usuario.nome, forcar=bool(forcar), conf=conf)
    except vm.FalhaVoeMilhas as e:
        return JSONResponse({**publico, "estado": "erro", "recado": str(e)})
    ver_custo = pode(usuario, "custos")
    voos = vm.voos_da_busca(db, busca, para, ver_custo)
    s = _sentido_de("Volta" if sentido == "volta" else "Ida", [busca], voos)
    precos = [v.venda_por_passageiro for v in voos if v.venda_por_passageiro is not None]
    html = templates.get_template("mvo/_voos_cards.html").render(
        voos=voos, sentido=sentido, s=s, ver_custo=ver_custo, pode_alertas=pode(usuario, "alertas"),
        **_marcas()) if voos else ""
    return JSONResponse({**publico, "estado": "ok" if voos else "vazio", "voos": len(voos),
                         "menor": min(precos) if precos else None, "busca_id": busca.id, "html": html,
                         "cache": bool(getattr(busca, "do_cache", False)), "creditos": busca.creditos})


@rotas.post("/voos/comparativo")
def comparativo_da_companhia(origem: str = Form(""), destino: str = Form(""), data: str = Form(""),
                             cabine: str = Form("economy"), db: Session = Depends(get_db),
                             usuario: Usuario = Depends(pode_buscar)):
    """O menor preço em dinheiro de cada companhia neste trecho e dia (Google Flights), para o comparativo "X% mais
    barato comprando na Mundial Viagens". Uma busca do Google por sentido; a resposta guardada não gasta."""
    dia = ler_data(data)
    if dia is None:
        return JSONResponse({"estado": "erro", "precos": {}}, status_code=400)
    return JSONResponse(comparativo.consultar(db, _aeroporto(origem) or origem, _aeroporto(destino) or destino, dia, cabine))


def _comparativo_guardado(db: Session, sentidos: list[dict]) -> dict:
    """Para a página de uma busca já feita: só o que está guardado (abrir a página nunca gasta busca do Google)."""
    saida = {}
    for s in sentidos:
        if s.get("data") and s.get("origem") and s.get("destino"):
            precos = comparativo.guardado(db, s["origem"], s["destino"], s["data"], s.get("cabine") or "economy")
            if precos:
                saida[s["nome"].lower()] = precos
    return saida


@rotas.post("/voos/fila")
def fila_depois_da_busca(request: Request, ida: str = Form(""), volta: str = Form(""), db: Session = Depends(get_db),
                         usuario: Usuario = Depends(pode_buscar)):
    """Busca terminada na página: o mais barato vai para a Fila de envio, para conferir (decisão do dono, 14/12)."""
    buscas_ida, buscas_volta = vm.buscas_da_lista(db, ida), vm.buscas_da_lista(db, volta)
    if not buscas_ida:
        return JSONResponse({"recado": None})
    try:
        resultado = voemilhas_fila.por_na_fila(db, buscas_ida, buscas_volta or None, usuario.nome)
        db.commit()
    except Exception:
        log.exception("Voe Milhas: não consegui pôr o mais barato na Fila de envio")
        db.rollback()
        return JSONResponse({"recado": None})
    texto, tipo = resultado.recado or (None, None)
    return JSONResponse({"recado": texto, "tipo": tipo})


def _marcas() -> dict:
    from .. import portal

    return {"nomes_cia": {p: c[0] for p, c in portal.COMPANHIAS.items()},
            "cores": {p: c[1] for p, c in portal.COMPANHIAS.items()}}


def _mais_barato_para_a_fila(request: Request, db: Session, ida: BuscaVoeMilhas, volta: BuscaVoeMilhas | None,
                             usuario: Usuario) -> None:
    """O mais barato da busca entra na Fila de envio, marcado para conferir, se algum cliente quer o trecho (decisão
    do dono em 14/12/2026). Uma falha aqui não pode derrubar a busca, que já gastou os créditos."""
    try:
        resultado = voemilhas_fila.por_na_fila(db, ida, volta, usuario.nome)
    except Exception:
        log.exception("Voe Milhas: não consegui pôr o mais barato na Fila de envio")
        db.rollback()
        return
    repetida = getattr(ida, "do_cache", False) and (volta is None or getattr(volta, "do_cache", False))
    if resultado.situacao == "ja_estava" and repetida:   # mesma busca de novo: não precisa repetir o recado
        return
    if resultado.recado:
        avisar(request, *resultado.recado)


def _recado(nome: str, busca: BuscaVoeMilhas) -> str:
    achados = f"{busca.resultados} voo{'s' if busca.resultados != 1 else ''}"
    if getattr(busca, "do_cache", False):
        return f"{nome}: {achados} (resposta guardada das {busca.criado_em:%H:%M})."
    return f"{nome}: {achados}."


# ---------------------------------------------------------------- hotéis


def _ids_de_destino(texto: str, padrao: str) -> str:
    """{"azul": "2042", "smiles": "9911"}: o código do mesmo destino em cada provedor (o autocomplete devolve um por
    provedor). Só provedores conhecidos e códigos curtos; "" se não veio nada que preste."""
    try:
        dados = json.loads(texto or "{}")
    except ValueError:
        return padrao
    if not isinstance(dados, dict):
        return padrao
    limpo = {k: str(v).strip()[:120] for k, v in dados.items() if k in vm.PROVEDORES and isinstance(v, (str, int)) and str(v).strip()}
    return json.dumps(limpo, ensure_ascii=False) if limpo else padrao


def _noites(entrada: date | None, saida: date | None) -> int:
    return (saida - entrada).days if entrada and saida and saida > entrada else 0


def _cotacao_hotel(h: vm.Hotel, destino: str, entrada: date | None, saida: date | None, adultos, criancas,
                   quarto: vm.Quarto | None = None) -> str:
    """O texto pronto para o cliente (botão Copiar). Com `quarto`, o tipo de quarto escolhido no cartão: o nome, o
    regime, o cancelamento e o preço dele."""
    noites = _noites(entrada, saida)
    linhas = [f"🏨 {h.nome}" + (f" {'★' * h.estrelas}" if h.estrelas else "")]
    if destino or h.lugar:
        linhas.append("📍 " + (h.lugar or destino))
    quando = [f"{entrada:%d/%m} a {saida:%d/%m/%Y}" if entrada and saida else "",
              f"{noites} noite{'s' if noites != 1 else ''}" if noites else "",
              f"{adultos} adulto{'s' if str(adultos) != '1' else ''}",
              f"{criancas} criança{'s' if str(criancas) != '1' else ''}" if str(criancas) not in ("", "0") else "",
              "" if quarto else h.quarto]
    linhas.append("📅 " + " · ".join(x for x in quando if x))
    if quarto:
        linhas.append("🛏️ " + quarto.rotulo)
        if quarto.reembolsavel:
            linhas.append("✅ Cancelamento grátis" + (f" até {quarto.cancelar_ate:%d/%m/%Y}" if quarto.cancelar_ate else ""))
        else:
            linhas.append("❗ Não reembolsável")
    venda = quarto.venda if quarto else h.venda
    if venda is not None:
        linhas.append(f"💰 {_dinheiro(venda)} a hospedagem, com as taxas")
    linhas.append("⚠️ Valor sujeito a alteração e à disponibilidade.")
    return "\n".join(linhas)


def _contexto_hotel(p: dict) -> dict:
    entrada, saida = ler_data(p.get("startDate")), ler_data(p.get("endDate"))
    return {"destino": p.get("destinationName") or p.get("destinationID") or "", "entrada": entrada, "saida": saida,
            "adultos": p.get("adults") or 2, "criancas": p.get("children") or 0, "noites": _noites(entrada, saida)}


def _cartoes_hoteis(usuario: Usuario, hoteis: list, ctx: dict) -> str:
    return templates.get_template("mvo/_hoteis_cards.html").render(
        hoteis=hoteis, ctx=ctx, ver_custo=pode(usuario, "custos"), pode_alertas=pode(usuario, "alertas"),
        cotacoes={h.chave: _cotacao_hotel(h, ctx["destino"], ctx["entrada"], ctx["saida"], ctx["adultos"], ctx["criancas"])
                  for h in hoteis},
        cotacoes_quarto={f"{h.chave}:{i}": _cotacao_hotel(h, ctx["destino"], ctx["entrada"], ctx["saida"], ctx["adultos"],
                                                          ctx["criancas"], q)
                         for h in hoteis for i, q in enumerate(h.quartos)}) if hoteis else ""


@rotas.get("/voos/hoteis", response_class=HTMLResponse)
def tela_hoteis(request: Request, busca: str = "", auto: str = "", destino_id: str = "", destino_nome: str = "",
                destino_tipo: str = "", destino_ids: str = "", destino_nomes: str = "", cidade: str = "", entrada: str = "", saida: str = "", adultos: Inteiro = 2,
                criancas: Inteiro = 0, provedor: list[str] = Query([]), para: str = "B2C",
                db: Session = Depends(get_db), usuario: Usuario = Depends(pode_buscar)):
    conf = vm.configuracao(db)
    para = para if para in TIPOS_NEGOCIO else "B2C"
    buscas = [b for b in vm.buscas_da_lista(db, busca, "hoteis") if b.erro is None]
    p = vm.parametros_de(buscas[0]) if buscas else {}
    hoje = date.today()
    ver_custo = pode(usuario, "custos")
    hoteis = vm.hoteis_das_buscas(db, buscas, para, ver_custo)
    ctx = _contexto_hotel(p) if buscas else {}
    # o que cada provedor devolveu (cartões do alto da lista)
    pedidos: list[str] = []
    for b in buscas:
        pedidos += [x for x in vm.parametros_de(b).get("providers") or [] if x not in pedidos]
    estados = []
    for prov in provedores_de_hotel():
        if prov["provedor"] not in pedidos:
            continue
        dele = [h for h in hoteis if h.provedor == prov["provedor"]]
        pontos = [h.milhas for h in dele if h.milhas]
        falhou = not dele and any(vm.provedor_falhou(b, prov["provedor"]) for b in buscas)
        estados.append({**prov, "estado": "ok" if dele else ("erro" if falhou else "vazio"), "hoteis": len(dele),
                        "menor": min(pontos) if pontos else None})
    # a tabela "como veio", para conferir campos que a tela não reconheceu
    colunas, linhas = [], []
    for b in buscas:
        c, l = vm.hoteis_da_busca(b)
        colunas += [x for x in c if x not in colunas]
        linhas += l
    f_entrada = p.get("startDate") or (ler_data(entrada).isoformat() if ler_data(entrada) else (hoje + timedelta(days=30)).isoformat())
    f_saida = p.get("endDate") or (ler_data(saida).isoformat() if ler_data(saida) else (hoje + timedelta(days=33)).isoformat())
    formulario = {
        "destino_id": p.get("destinationID") or destino_id, "destino_nome": p.get("destinationName") or destino_nome,
        "destino_tipo": p.get("destinType") or destino_tipo, "cidade": p.get("destinationName") or destino_nome or cidade,
        "destino_ids": json.dumps({x: vm.parametros_de(b).get("destinationID") for b in buscas
                                   for x in vm.parametros_de(b).get("providers") or []}) if buscas else _ids_de_destino(destino_ids, ""),
        "destino_nomes": json.dumps({x: vm.parametros_de(b).get("destinationName") for b in buscas
                                     for x in vm.parametros_de(b).get("providers") or [] if vm.parametros_de(b).get("destinationName")},
                                    ensure_ascii=False) if buscas else _ids_de_destino(destino_nomes, ""),
        "entrada": f_entrada, "saida": f_saida, "adultos": p.get("adults") or max(1, min(9, adultos)),
        "criancas": p.get("children") if p else max(0, min(6, criancas)),
        "provedores": pedidos or [x for x in provedor if x in vm.PROVEDORES] or list(vm.PROVEDORES), "para": para,
    }
    disponivel = vm.configurada(conf) and not vm.recusada(conf)
    return render(request, "mvo/voos_hoteis.html", usuario, conf=conf, situacao=_situacao(db, conf), buscas=buscas, p=p,
                  ctx=ctx, hoteis=hoteis, cartoes=_cartoes_hoteis(usuario, hoteis, ctx) if buscas else "",
                  estados=estados, colunas=colunas[:12], linhas=linhas, hoje=hoje, f=formulario,
                  tipos_negocio=TIPOS_NEGOCIO, provedores=provedores_de_hotel(), modos=modos_de_hotel(usuario),
                  pode_configurar=pode(usuario, "configurar"), aba="hoteis", disponivel=disponivel,
                  auto=auto == "1" and not buscas and bool(formulario["destino_id"]) and disponivel,
                  ids=[b.id for b in buscas])


@rotas.get("/voos/hoteis/destinos")
def destinos_de_hotel(q: str = "", db: Session = Depends(get_db), usuario: Usuario = Depends(pode_buscar)):
    """Autocomplete de destinos e hotéis (não gasta crédito)."""
    try:
        return {"destinos": vm.destinos_hoteis(vm.configuracao(db), q)[:20]}
    except vm.FalhaVoeMilhas as e:
        return JSONResponse({"erro": str(e)}, status_code=400)


@rotas.post("/voos/hoteis/buscar")
def buscar_hoteis(request: Request, destino_id: str = Form(""), destino_nome: str = Form(""),
                  destino_tipo: str = Form(""), destino_ids: str = Form(""), destino_nomes: str = Form(""),
                  entrada: str = Form(""), saida: str = Form(""),
                  adultos: str = Form("2"), criancas: str = Form("0"), provedor: list[str] = Form([]),
                  para: str = Form("B2C"), forcar: str = Form(""), db: Session = Depends(get_db),
                  usuario: Usuario = Depends(pode_buscar)):
    com_script = request.headers.get("x-requested-with") == "fetch"
    para = para if para in TIPOS_NEGOCIO else "B2C"
    if com_script:   # a página busca um provedor de cada vez (os dois juntos) e mostra os hotéis chegando
        conf = vm.configuracao(db)
        inicio, fim = ler_data(entrada), ler_data(saida)
        provedores = [x for x in vm.PROVEDORES if x in {str(v).strip().lower() for v in provedor}]
        if not vm.configurada(conf):
            return _recusar(request, True, "Falta a chave do Voe Milhas. O Administrador cola em Configurações → Voe Milhas.", "")
        if not destino_id.strip():
            return _recusar(request, True, "Escolha o destino numa das opções da lista (digite a cidade ou o hotel).", "")
        if inicio is None or fim is None or inicio < date.today() or fim <= inicio:
            return _recusar(request, True, "Confira as datas: a entrada é de hoje em diante e a saída vem depois dela.", "")
        if not provedores:
            return _recusar(request, True, "Marque pelo menos um: Azul Viagens ou Smiles Viagens.", "")
        try:
            vm._conferir_teto(db, conf, len(provedores))
        except vm.FalhaVoeMilhas as e:
            return _recusar(request, True, str(e), "")
        dados = {"destino_id": destino_id, "destino_nome": destino_nome, "destino_tipo": destino_tipo,
                 "entrada": inicio.isoformat(), "saida": fim.isoformat(), "adultos": adultos, "criancas": criancas,
                 "para": para, "forcar": "1" if forcar else ""}
        por_provedor = json.loads(_ids_de_destino(destino_ids, "") or "{}")
        # e o nome DELE: o mais comprido dos dois ia para os dois ("Fortaleza, Ceara, Brasil", da Azul, ia para a Smiles)
        nomes = json.loads(_ids_de_destino(destino_nomes, "") or "{}")
        # 18/12: cada provedor busca só com o código DELE. Antes, o provedor sem código ia com o do outro (o 694 da
        # Azul na Smiles é Cascavel/Izumo, no Japão). Provedor sem esse destino fica de fora, com aviso.
        sem_destino = [x for x in provedores if por_provedor and x not in por_provedor]
        provedores = [x for x in provedores if not por_provedor or x in por_provedor]
        if not provedores:
            nomes = " e ".join(vm.PROVEDORES[x] for x in sem_destino)
            return _recusar(request, True, f"{nomes} não tem esse destino. Escolha outra opção da lista.", "")
        etapas = [{"i": i, "programa": prov["provedor"], "companhia": prov["nome"], "url": "/voos/hoteis/etapa",
                   "dados": {**dados, "provedor": prov["provedor"],
                             "destino_id": por_provedor.get(prov["provedor"]) or destino_id,
                             "destino_nome": nomes.get(prov["provedor"]) or destino_nome}}
                  for i, prov in enumerate(x for x in provedores_de_hotel() if x["provedor"] in provedores)]
        try:
            n_adultos, n_criancas = max(1, min(9, int(adultos))), max(0, min(6, int(criancas)))
        except ValueError:
            n_adultos, n_criancas = 2, 0
        hospedes = f"{n_adultos} adulto{'s' if n_adultos != 1 else ''}" + (
            f", {n_criancas} criança{'s' if n_criancas != 1 else ''}" if n_criancas else "")
        return JSONResponse({"etapas": etapas, "companhias": [{**x, "programa": x["provedor"], "companhia": x["nome"]}
                                                              for x in provedores_de_hotel() if x["provedor"] in provedores],
                             "destino": destino_nome or destino_id, "entrada": inicio.strftime("%d/%m/%Y"),
                             "saida": fim.strftime("%d/%m/%Y"), "entrada_curta": inicio.strftime("%d/%m"),
                             "saida_curta": fim.strftime("%d/%m"), "hospedes": hospedes, "noites": _noites(inicio, fim),
                             "endereco_base": "/voos/hoteis?" + urlencode({"para": para}),
                             "sem_destino": [vm.PROVEDORES[x] for x in sem_destino]})
    try:
        feita = vm.buscar_hoteis(db, destino_id=destino_id, inicio=ler_data(entrada), fim=ler_data(saida),
                                 adultos=adultos, criancas=criancas, provedores=provedor, destino_nome=destino_nome,
                                 destino_tipo=destino_tipo, usuario=usuario.nome, forcar=bool(forcar))
    except vm.FalhaVoeMilhas as e:
        avisar(request, str(e), "erro")
        return voltar("/voos/hoteis")
    achados = f"{feita.resultados} hote{'l' if feita.resultados == 1 else 'is'}"
    if getattr(feita, "do_cache", False):
        avisar(request, f"{achados} (resposta guardada das {feita.criado_em:%H:%M}).")
    else:
        avisar(request, f"{achados}.")
    return voltar(f"/voos/hoteis?busca={feita.id}&para={para}")


@rotas.post("/voos/hoteis/etapa")
def etapa_hotel(request: Request, provedor: str = Form(""), destino_id: str = Form(""), destino_nome: str = Form(""),
                destino_tipo: str = Form(""), entrada: str = Form(""), saida: str = Form(""), adultos: str = Form("2"),
                criancas: str = Form("0"), para: str = Form("B2C"), forcar: str = Form(""),
                db: Session = Depends(get_db), usuario: Usuario = Depends(pode_buscar)):
    """Um provedor (Azul Viagens ou Smiles Viagens): busca no Voe Milhas e devolve os cartões dos hotéis."""
    provedor = provedor.strip().lower()
    publico = {"programa": provedor, "companhia": vm.PROVEDORES.get(provedor, provedor), "html": "", "voos": 0,
               "menor": None, "busca_id": None}
    if provedor not in vm.PROVEDORES:
        return JSONResponse({**publico, "estado": "erro", "recado": "Busca inválida."}, status_code=400)
    para = para if para in TIPOS_NEGOCIO else "B2C"
    try:
        feita = vm.buscar_hoteis(db, destino_id=destino_id, inicio=ler_data(entrada), fim=ler_data(saida),
                                 adultos=adultos, criancas=criancas, provedores=[provedor], destino_nome=destino_nome,
                                 destino_tipo=destino_tipo, usuario=usuario.nome, forcar=bool(forcar))
    except vm.FalhaVoeMilhas as e:
        return JSONResponse({**publico, "estado": "erro", "recado": str(e)})
    hoteis = vm.hoteis_cartoes(db, feita, para, pode(usuario, "custos"))
    pontos = [h.milhas for h in hoteis if h.milhas]
    if not hoteis and vm.provedor_falhou(feita, provedor):
        segundos = f" em {round(feita.ms / 1000)} s" if feita.ms else ""
        return JSONResponse({**publico, "estado": "erro", "busca_id": feita.id,
                             "recado": f"Voltou vazio do Voe Milhas{segundos}, sem erro: costuma ser falha do provedor (nada cobrado)."})
    return JSONResponse({**publico, "estado": "ok" if hoteis else "vazio", "voos": len(hoteis),
                         "menor": min(pontos) if pontos else None, "busca_id": feita.id,
                         "html": _cartoes_hoteis(usuario, hoteis, _contexto_hotel(vm.parametros_de(feita))),
                         "cache": bool(getattr(feita, "do_cache", False)), "creditos": feita.creditos})


@rotas.get("/voos/resposta/{busca_id}.json")
def resposta_completa(busca_id: int, ver: str = "", db: Session = Depends(get_db), usuario: Usuario = Depends(pode_buscar)):
    """A resposta do Voe Milhas como veio (para conferir um campo ou mandar para o suporte). `ver=1`: abre na tela."""
    busca = db.get(BuscaVoeMilhas, busca_id)
    if busca is None or not busca.resposta:
        raise HTTPException(404, "A resposta desta busca não está mais guardada.")
    texto = json.dumps(vm.resposta_de(busca), ensure_ascii=False, indent=2)
    return Response(texto, media_type="application/json; charset=utf-8",
                    headers={"Content-Disposition": f'{"inline" if ver else "attachment"}; filename="voemilhas-{busca.id}.json"',
                             "Cache-Control": "no-store"})


# ---------------------------------------------------------------- Configurações → Voe Milhas


@rotas.get("/configuracoes/voemilhas", response_class=HTMLResponse)
def tela_config(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_configurar)):
    conf = vm.configuracao(db)
    return render(request, "voemilhas_config.html", usuario, conf=conf, situacao=_situacao(db, conf),
                  ips_saida=vm.ips_de_saida_vistos(conf),
                  tem_segredo=bool(conf.get("segredo")), uso=vm.uso(db), programas=vm.PROGRAMAS,
                  programas_ligados=vm.programas_padrao(conf), resumo=vm.resumo_da_busca, pagina="configuracoes",
                  ips=vm.ips_liberados(conf))


@rotas.post("/configuracoes/voemilhas")
def salvar_config(request: Request, acao: str = Form("salvar"), prefixo: str = Form(""), segredo: str = Form(""),
                  teto_mes: str = Form("0"), cache_min: str = Form("20"), programa: list[str] = Form([]),
                  db: Session = Depends(get_db), usuario: Usuario = Depends(pode_configurar)):
    if acao == "desconectar":
        vm.desconectar(db)
        registrar(db, usuario, "voemilhas", "configuracao", "chave apagada", ip_de(request))
        db.commit()
        avisar(request, "Chave do Voe Milhas apagada. As buscas ficam desligadas até colar outra.")
        return voltar("/configuracoes/voemilhas")
    if acao == "salvar":
        vm.salvar(db, {"prefixo": prefixo, "segredo": segredo, "teto_mes": teto_mes, "cache_min": cache_min,
                       "programas": ",".join(programa)})
        # fica registrado quem mexeu (nunca a chave): a troca da chave e o teto mudam o que a agência pode gastar
        salvo = vm.configuracao(db)
        registrar(db, usuario, "voemilhas", "configuracao",
                  ("chave trocada · " if segredo.strip() else "") + f"teto do mês: {vm.teto_mes(salvo) or 'sem teto'} · "
                  f"programas: {', '.join(vm.programas_padrao(salvo))}", ip_de(request))
        db.commit()
    if acao == "ver_ip":   # por qual endereço o servidor está saindo agora (o que tem de estar liberado no Voe Milhas)
        ips = vm.ips_de_saida()
        vm.anotar_ips_de_saida(db, ips)
        if len(ips) == 1:
            avisar(request, f"O MVO está saindo agora pelo IP {ips[0]}. É esse endereço que precisa estar na lista de IPs "
                            "liberados do Voe Milhas.")
        elif ips:
            avisar(request, f"O MVO saiu agora por mais de um endereço: {', '.join(ips)}. O Render está alternando entre "
                            "eles: todos precisam estar liberados no Voe Milhas.", "erro")
        else:
            avisar(request, "Não consegui descobrir o IP de saída agora. Veja a lista no Render: serviço do MVO → Connect "
                            "→ Outbound.", "erro")
        return voltar("/configuracoes/voemilhas")
    conf = vm.configuracao(db)
    if acao == "testar" or (acao == "salvar" and segredo.strip()):  # chave nova: já confere se funciona (é grátis)
        if not vm.configurada(conf):
            avisar(request, "Cole o prefixo e a chave secreta antes de testar.", "erro")
        else:
            try:
                conta = vm.consultar_saldo(db, conf)
                avisar(request, f"Conectado ao Voe Milhas: {conta.get('credits_balance', '?')} créditos de saldo.")
            except vm.FalhaVoeMilhas as e:
                avisar(request, f"Configuração salva, mas o teste não passou: {e}" if acao == "salvar" else str(e),
                       "erro")
    elif acao == "salvar":
        avisar(request, "Configuração do Voe Milhas salva.")
    return voltar("/configuracoes/voemilhas")
