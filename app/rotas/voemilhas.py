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

from .. import aeroportos, voemilhas_fila
from .. import voemilhas as vm
from ..database import get_db
from ..models import Usuario
from ..models_mvo import TIPOS_NEGOCIO, BuscaVoeMilhas
from ..mvo.contas import registrar
from ..permissoes import pode
from ..web import Inteiro, _dinheiro, avisar, exigir, ip_de, ler_data, render, voltar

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
                f"{voo.saida} → {voo.chegada}" if voo.saida and voo.chegada else "", voo.paradas_texto.lower(),
                vm.CABINES.get(voo.cabine, "")]
    linhas.append("📅 " + " · ".join(d for d in detalhes if d))
    if voo.venda_por_passageiro is not None:
        linhas.append(f"💰 {_dinheiro(voo.venda_por_passageiro)} por pessoa, com a taxa de embarque")
        if voo.passageiros > 1:
            linhas.append(f"👥 {voo.passageiros} passageiros: {_dinheiro(voo.venda)}")
    linhas.append("⚠️ Valor sujeito a alteração e à disponibilidade.")
    return "\n".join(linhas)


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
def tela_voos(request: Request, ida: Inteiro = 0, volta: Inteiro = 0, origem: str = "", destino: str = "",
              data_ida: str = "", data_volta: str = "", passageiros: Inteiro = 1, cabine: str = "economy",
              programa: list[str] = Query([]), para: str = "B2C", db: Session = Depends(get_db),
              usuario: Usuario = Depends(pode_buscar)):
    conf = vm.configuracao(db)
    busca_ida, busca_volta = _busca(db, ida, "voos"), _busca(db, volta, "voos")
    para = para if para in TIPOS_NEGOCIO else "B2C"
    ver_custo = pode(usuario, "custos")
    feita = vm.parametros_de(busca_ida) if busca_ida else {}
    feita_volta = vm.parametros_de(busca_volta) if busca_volta else {}
    formulario = {
        "origem": feita.get("origin") or origem, "destino": feita.get("destination") or destino,
        "data_ida": feita.get("departureDate") or data_ida, "data_volta": feita_volta.get("departureDate") or data_volta,
        "passageiros": feita.get("passengers") or max(1, min(9, passageiros)),
        "cabine": feita.get("cabin") or (cabine if cabine in vm.CABINES else "economy"),
        "programas": feita.get("programs") or vm.programas_validos(programa) or vm.programas_padrao(conf),
    }
    ida_s = _sentido("Ida", busca_ida, vm.voos_da_busca(db, busca_ida, para, ver_custo))
    volta_s = _sentido("Volta", busca_volta, vm.voos_da_busca(db, busca_volta, para, ver_custo))
    soma = None   # o par mais barato, quando a busca foi de ida e volta e a Lista de preços cobre os dois
    if ida_s and volta_s and ida_s["melhor"] and volta_s["melhor"] \
            and ida_s["melhor"].venda is not None and volta_s["melhor"].venda is not None:
        soma = round(ida_s["melhor"].venda + volta_s["melhor"].venda, 2)
    return render(request, "mvo/voos.html", usuario, conf=conf, situacao=_situacao(db, conf), f=formulario,
                  sentidos=[s for s in (ida_s, volta_s) if s], soma=soma, para=para, tipos_negocio=TIPOS_NEGOCIO,
                  programas=vm.PROGRAMAS, cabines=vm.CABINES, ver_custo=ver_custo, hoje=date.today(), lugar=_lugar,
                  pode_configurar=pode(usuario, "configurar"))


@rotas.post("/voos/buscar")
def buscar_voos(request: Request, origem: str = Form(""), destino: str = Form(""), data_ida: str = Form(""),
                data_volta: str = Form(""), passageiros: str = Form("1"), cabine: str = Form("economy"),
                programa: list[str] = Form([]), para: str = Form("B2C"), forcar: str = Form(""),
                db: Session = Depends(get_db), usuario: Usuario = Depends(pode_buscar)):
    conf = vm.configuracao(db)
    programas = vm.programas_validos(programa)
    para = para if para in TIPOS_NEGOCIO else "B2C"
    de_volta = "/voos?" + urlencode(
        [("origem", origem), ("destino", destino), ("data_ida", data_ida), ("data_volta", data_volta),
         ("passageiros", passageiros), ("cabine", cabine), ("para", para)] + [("programa", p) for p in programas])
    if not vm.configurada(conf):
        avisar(request, "Falta a chave do Voe Milhas. O Administrador cola em Configurações → Voe Milhas.", "erro")
        return voltar(de_volta)
    if not programas:
        avisar(request, "Marque pelo menos um programa.", "erro")
        return voltar(de_volta)
    cod_origem, cod_destino = _aeroporto(origem), _aeroporto(destino)
    for texto, codigo in ((origem, cod_origem), (destino, cod_destino)):
        if not codigo:
            avisar(request, _sugestoes(conf, texto) if texto.strip() else "Escolha a origem e o destino.", "erro")
            return voltar(de_volta)
    ida, volta = ler_data(data_ida), ler_data(data_volta)
    if ida is None:
        avisar(request, "Escolha a data da ida.", "erro")
        return voltar(de_volta)
    if volta is not None and volta < ida:
        avisar(request, "A volta não pode ser antes da ida.", "erro")
        return voltar(de_volta)

    from ..portal import SO_INTERNACIONAL, nacional

    if nacional(cod_origem, cod_destino) and any(p in SO_INTERNACIONAL for p in programas):
        programas = [p for p in programas if p not in SO_INTERNACIONAL]   # a TAP não faz voo dentro do Brasil
        if not programas:
            avisar(request, "A TAP não faz voos dentro do Brasil. Marque outro programa.", "erro")
            return voltar(de_volta)
        avisar(request, "Voo dentro do Brasil: a TAP ficou de fora da busca (não faz voos nacionais).")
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
        return f"{nome}: {achados} (resposta guardada das {busca.criado_em:%H:%M}, sem gastar crédito)."
    return f"{nome}: {achados}, {busca.creditos} crédito{'s' if busca.creditos != 1 else ''}."


# ---------------------------------------------------------------- hotéis


@rotas.get("/voos/hoteis", response_class=HTMLResponse)
def tela_hoteis(request: Request, busca: Inteiro = 0, db: Session = Depends(get_db),
                usuario: Usuario = Depends(pode_buscar)):
    conf = vm.configuracao(db)
    feita = _busca(db, busca, "hoteis")
    p = vm.parametros_de(feita) if feita else {}
    colunas, linhas = vm.hoteis_da_busca(feita)
    hoje = date.today()
    inicio, fim = ler_data(p.get("startDate")), ler_data(p.get("endDate"))
    periodo = f"{inicio:%d/%m/%Y} a {fim:%d/%m/%Y}" if inicio and fim else ""
    return render(request, "mvo/voos_hoteis.html", usuario, conf=conf, situacao=_situacao(db, conf), busca=feita, p=p,
                  periodo=periodo,
                  colunas=colunas, linhas=linhas, provedores=vm.PROVEDORES, hoje=hoje,
                  entrada=p.get("startDate") or (hoje + timedelta(days=30)).isoformat(),
                  saida=p.get("endDate") or (hoje + timedelta(days=33)).isoformat(),
                  provedores_ok=[x.strip() for x in (feita.programas_ok or "").split(",") if x.strip()] if feita else [])


@rotas.get("/voos/hoteis/destinos")
def destinos_de_hotel(q: str = "", db: Session = Depends(get_db), usuario: Usuario = Depends(pode_buscar)):
    """Autocomplete de destinos e hotéis (não gasta crédito)."""
    try:
        return {"destinos": vm.destinos_hoteis(vm.configuracao(db), q)[:20]}
    except vm.FalhaVoeMilhas as e:
        return JSONResponse({"erro": str(e)}, status_code=400)


@rotas.post("/voos/hoteis/buscar")
def buscar_hoteis(request: Request, destino_id: str = Form(""), destino_nome: str = Form(""),
                  destino_tipo: str = Form(""), entrada: str = Form(""), saida: str = Form(""),
                  adultos: str = Form("2"), criancas: str = Form("0"), provedor: list[str] = Form([]),
                  forcar: str = Form(""), db: Session = Depends(get_db), usuario: Usuario = Depends(pode_buscar)):
    try:
        feita = vm.buscar_hoteis(db, destino_id=destino_id, inicio=ler_data(entrada), fim=ler_data(saida),
                                 adultos=adultos, criancas=criancas, provedores=provedor, destino_nome=destino_nome,
                                 destino_tipo=destino_tipo, usuario=usuario.nome, forcar=bool(forcar))
    except vm.FalhaVoeMilhas as e:
        avisar(request, str(e), "erro")
        return voltar("/voos/hoteis")
    achados = f"{feita.resultados} hote{'l' if feita.resultados == 1 else 'is'}"
    if getattr(feita, "do_cache", False):
        avisar(request, f"{achados} (resposta guardada das {feita.criado_em:%H:%M}, sem gastar crédito).")
    else:
        avisar(request, f"{achados}, {feita.creditos} crédito{'s' if feita.creditos != 1 else ''}.")
    return voltar(f"/voos/hoteis?busca={feita.id}")


@rotas.get("/voos/resposta/{busca_id}.json")
def resposta_completa(busca_id: int, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_buscar)):
    """A resposta do Voe Milhas como veio (para conferir um campo ou mandar para o suporte)."""
    busca = db.get(BuscaVoeMilhas, busca_id)
    if busca is None or not busca.resposta:
        raise HTTPException(404, "A resposta desta busca não está mais guardada.")
    texto = json.dumps(vm.resposta_de(busca), ensure_ascii=False, indent=2)
    return Response(texto, media_type="application/json; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="voemilhas-{busca.id}.json"',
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
