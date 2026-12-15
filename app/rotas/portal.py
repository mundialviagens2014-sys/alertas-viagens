"""Portal das agências (/portal, ou o endereço agencias.<domínio>): cadastro, entrada, busca de voos em milhas e pedido
de emissão. Login próprio (não é conta do MVO) e telas próprias, sem o menu nem os dados do MVO."""
from __future__ import annotations

from datetime import date, datetime
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy.orm import Session

from .. import aeroportos, portal
from .. import voemilhas as vm
from ..database import get_db
from ..limite import Limitador
from ..models_mvo import ContaPortal
from ..servicos import link_whatsapp, whatsapp_agencia
from ..web import Inteiro, chave_de_ip, esquecer_contadores, ler_data, templates, voltar

rotas = APIRouter()

CHAVE_SESSAO = "portal_conta"
CABECALHOS = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow", "X-Frame-Options": "DENY",
              "Referrer-Policy": "same-origin"}
tentativas_email = Limitador(maximo=8, janela=15 * 60)
tentativas_ip = Limitador(maximo=25, janela=15 * 60)
cadastros_ip = Limitador(maximo=5, janela=60 * 60)
buscas_conta = Limitador(maximo=12, janela=60)   # cliques repetidos: no máximo 12 buscas por minuto por agência
links_errados = Limitador(maximo=20, janela=15 * 60)


def _conta(request: Request, db: Session) -> ContaPortal | None:
    conta_id = request.session.get(CHAVE_SESSAO)
    conta = db.get(ContaPortal, conta_id) if isinstance(conta_id, int) else None
    if conta_id is not None and conta is None:
        request.session.pop(CHAVE_SESSAO, None)
    return conta


def _avisar(request: Request, texto: str, tipo: str = "ok") -> None:
    request.session.setdefault("portal_avisos", [])
    request.session["portal_avisos"] = request.session["portal_avisos"] + [{"texto": texto, "tipo": tipo}]


def _tela(request: Request, db: Session, nome: str, conta: ContaPortal | None = None, status_code: int = 200, **ctx):
    avisos = request.session.pop("portal_avisos", [])
    zap = whatsapp_agencia(db)
    contexto = {"conta": conta, "avisos": avisos, "zap": link_whatsapp(zap, "Olá! Sou do Portal das agências.") if zap
                else "", "status_portal": portal.STATUS, "lugar": _lugar, "cnpj": portal.formatar_cnpj, **ctx}
    if conta is not None and conta.status == "ativa":
        contexto.update(limite=portal.limite_da_conta(db, conta), usados=portal.usados_no_mes(db, conta.id))
    resposta = templates.TemplateResponse(request, nome, contexto, status_code=status_code)
    resposta.headers.update(CABECALHOS)
    return resposta


def _lugar(codigo: str | None) -> str:
    codigo = (codigo or "").upper()
    return f"{aeroportos.nome_curto(codigo)} ({codigo})" if codigo in aeroportos.AEROPORTOS else codigo


def _aeroporto(texto: str) -> str | None:
    texto = (texto or "").strip()
    codigo = aeroportos.resolver(texto)
    if codigo:
        return codigo
    return texto.upper() if len(texto) == 3 and texto.isalpha() else None


def _so_ativa(request: Request, db: Session):
    """A conta liberada, ou a resposta (ir para Entrar ou para a tela da situação)."""
    conta = _conta(request, db)
    if conta is None:
        return None, voltar("/portal/entrar")
    if conta.status != "ativa":
        return None, voltar("/portal")
    return conta, None


# ---------------------------------------------------------------- entrar, cadastro, sair


@rotas.get("/portal", response_class=HTMLResponse)
def inicio(request: Request, db: Session = Depends(get_db)):
    conta = _conta(request, db)
    if conta is None:
        return voltar("/portal/entrar")
    if conta.status == "ativa":
        return voltar("/portal/voos")
    return _tela(request, db, "portal/situacao.html", conta)


@rotas.get("/portal/entrar", response_class=HTMLResponse)
def tela_entrar(request: Request, db: Session = Depends(get_db)):
    if _conta(request, db) is not None:
        return voltar("/portal")
    return _tela(request, db, "portal/entrar.html", ligado=portal.ligado(db))


@rotas.post("/portal/entrar")
def entrar(request: Request, email: str = Form(""), senha: str = Form(""), db: Session = Depends(get_db)):
    chave = email.strip().lower()[:160]
    if not (tentativas_ip.tentar(chave_de_ip(request)) and tentativas_email.tentar(chave)):
        _avisar(request, "Muitas tentativas erradas. Aguarde 15 minutos e tente de novo.", "erro")
        return voltar("/portal/entrar")
    conta = portal.entrar(db, email, senha)
    if conta is None:
        _avisar(request, "E-mail ou senha incorretos.", "erro")
        return voltar("/portal/entrar")
    tentativas_email.limpar(chave)
    request.session.pop(CHAVE_SESSAO, None)
    request.session[CHAVE_SESSAO] = conta.id
    db.commit()
    return voltar("/portal")


@rotas.get("/portal/cadastro", response_class=HTMLResponse)
def tela_cadastro(request: Request, db: Session = Depends(get_db)):
    if not portal.ligado(db):
        return voltar("/portal/entrar")
    return _tela(request, db, "portal/cadastro.html", f=request.session.pop("portal_form", {}))


@rotas.post("/portal/cadastro")
def cadastrar(request: Request, nome_agencia: str = Form(""), cnpj: str = Form(""), cidade: str = Form(""),
              responsavel: str = Form(""), email: str = Form(""), whatsapp: str = Form(""), senha: str = Form(""),
              senha2: str = Form(""), aceite: str = Form(""), db: Session = Depends(get_db)):
    if not portal.ligado(db):
        return voltar("/portal/entrar")
    form = {"nome_agencia": nome_agencia[:160], "cnpj": cnpj[:20], "cidade": cidade[:80], "responsavel": responsavel[:160],
            "email": email[:160], "whatsapp": whatsapp[:20]}
    if not aceite:
        _avisar(request, "Marque que leu e concorda com as condições de uso.", "erro")
        request.session["portal_form"] = form
        return voltar("/portal/cadastro")
    if not cadastros_ip.tentar(chave_de_ip(request)):
        _avisar(request, "Muitos cadastros feitos daqui. Tente de novo mais tarde.", "erro")
        return voltar("/portal/cadastro")
    try:
        conta = portal.cadastrar(db, nome_agencia=nome_agencia, cnpj=cnpj, cidade=cidade, responsavel=responsavel,
                                 email=email, whatsapp=whatsapp, senha=senha, senha2=senha2)
    except portal.FalhaPortal as e:
        _avisar(request, str(e), "erro")
        request.session["portal_form"] = form
        return voltar("/portal/cadastro")
    db.commit()
    esquecer_contadores()   # o número de cadastros esperando aprovação, no menu do MVO
    request.session[CHAVE_SESSAO] = conta.id
    return voltar("/portal")


@rotas.get("/portal/sair")
def sair(request: Request):
    request.session.pop(CHAVE_SESSAO, None)
    request.session.pop("portal_avisos", None)
    return voltar("/portal/entrar")


@rotas.get("/portal/esqueci", response_class=HTMLResponse)
def esqueci(request: Request, db: Session = Depends(get_db)):
    return _tela(request, db, "portal/esqueci.html")


@rotas.get("/portal/senha/{token}", response_class=HTMLResponse)
def tela_senha(token: str, request: Request, db: Session = Depends(get_db)):
    if not links_errados.tentar(chave_de_ip(request)) and portal.conta_do_link(db, token) is None:
        return _tela(request, db, "portal/senha.html", valido=False, status_code=429)
    conta = portal.conta_do_link(db, token)
    return _tela(request, db, "portal/senha.html", valido=conta is not None, token=token,
                 status_code=200 if conta else 404)


@rotas.post("/portal/senha/{token}")
def trocar_senha(token: str, request: Request, senha: str = Form(""), senha2: str = Form(""),
                 db: Session = Depends(get_db)):
    conta = portal.conta_do_link(db, token)
    if conta is None:
        return voltar(f"/portal/senha/{token}")
    try:
        portal.trocar_senha(conta, senha, senha2)
    except portal.FalhaPortal as e:
        _avisar(request, str(e), "erro")
        return voltar(f"/portal/senha/{token}")
    db.commit()
    request.session.pop(CHAVE_SESSAO, None)
    _avisar(request, "Senha nova guardada. Entre com ela.")
    return voltar("/portal/entrar")


# ---------------------------------------------------------------- buscar voos


@rotas.get("/portal/voos", response_class=HTMLResponse)
def tela_voos(request: Request, b: Inteiro = 0, db: Session = Depends(get_db)):
    conta, desvio = _so_ativa(request, db)
    if desvio:
        return desvio
    linha = portal.busca_da_conta(db, conta, b) if b else None
    lista = portal.sentidos(db, conta, linha) if linha else []
    ida = lista[0] if lista else None
    volta = lista[1] if len(lista) > 1 else None
    f = request.session.pop("portal_busca", None) or {}
    if ida and not f:
        programas = ([e["programa"] for e in ida.etapas] if ida.etapas is not None
                     else list(vm.parametros_de(ida.busca).get("programs") or []))
        f = {"origem": ida.origem, "destino": ida.destino, "data_ida": ida.data.isoformat() if ida.data else "",
             "data_volta": volta.data.isoformat() if volta and volta.data else "", "passageiros": ida.passageiros,
             "cabine": ida.cabine, "programas": programas}
    conf = vm.configuracao(db)
    f.setdefault("programas", vm.programas_padrao(conf))
    soma = None
    if ida and volta and ida.voos and volta.voos and ida.voos[0].venda is not None and volta.voos[0].venda is not None:
        soma = round(ida.voos[0].venda + volta.voos[0].venda, 2)
    disponivel = portal.ligado(db) and vm.configurada(conf) and not vm.recusada(conf)
    return _tela(request, db, "portal/voos.html", conta, linha=linha, sentidos=lista, novo=request.query_params.get("novo") == "1",
                 f=f, soma=soma, programas=vm.PROGRAMAS, cabines=vm.CABINES, hoje=date.today(),
                 companhias=[(p, *portal.COMPANHIAS[p]) for p in portal.ORDEM], **_marcas(),
                 cias_busca=portal.companhias_da_busca(linha) if linha else [],
                 nacionais=sorted(aeroportos.BRASIL), so_internacional=list(portal.SO_INTERNACIONAL),
                 lista_aeroportos=[[c, n] for c, n in aeroportos.opcoes()],
                 ultimas=portal.ultimas_buscas(db, conta), disponivel=disponivel, pagina_portal="voos")


@rotas.post("/portal/voos/buscar")
def buscar(request: Request, origem: str = Form(""), destino: str = Form(""), data_ida: str = Form(""),
           data_volta: str = Form(""), passageiros: str = Form("1"), cabine: str = Form("economy"),
           programa: list[str] = Form([]), db: Session = Depends(get_db)):
    conta, desvio = _so_ativa(request, db)
    if desvio:
        return desvio
    programas = vm.programas_validos(programa)
    request.session["portal_busca"] = {"origem": origem[:60], "destino": destino[:60], "data_ida": data_ida[:10],
                                       "data_volta": data_volta[:10], "passageiros": passageiros[:2],
                                       "cabine": cabine[:10], "programas": programas}
    com_script = request.headers.get("x-requested-with") == "fetch"

    def recusar(texto: str):
        if com_script:
            return JSONResponse({"erro": texto}, status_code=400)
        _avisar(request, texto, "erro")
        return voltar("/portal/voos")

    if not buscas_conta.tentar(f"conta:{conta.id}"):
        return recusar("Muitas buscas seguidas. Espere um minuto.")
    if not programas:
        return recusar("Marque pelo menos uma companhia.")
    cod_origem, cod_destino = _aeroporto(origem), _aeroporto(destino)
    for texto, codigo in ((origem, cod_origem), (destino, cod_destino)):
        if not codigo:
            return recusar(f"Não achei o aeroporto “{texto.strip()[:60]}”. Escolha na lista ou escreva o código de 3 "
                           "letras (como FOR ou GRU)." if texto.strip() else "Escolha a origem e o destino.")
    ida, volta = ler_data(data_ida), ler_data(data_volta)
    if ida is None:
        return recusar("Escolha a data da ida.")
    try:
        pax = int(passageiros or 1)
    except ValueError:
        pax = 1
    try:
        linha = portal.planejar(db, conta, origem=cod_origem, destino=cod_destino, ida=ida, volta=volta,
                                passageiros=pax, cabine=cabine, programas=programas)
    except portal.FalhaPortal as e:
        return recusar(str(e))
    request.session.pop("portal_busca", None)
    if com_script:   # a página roda as etapas uma a uma e mostra o andamento
        db.commit()
        return JSONResponse({"id": linha.id, "etapas": portal.etapas_publicas(linha), "restantes": portal.restantes(db, conta),
                             "companhias": portal.companhias_da_busca(linha), "endereco": f"/portal/voos?b={linha.id}",
                             "resultado": f"/portal/voos?b={linha.id}&novo=1",
                             "de": _lugar(cod_origem), "para": _lugar(cod_destino), "ida": ida.strftime("%d/%m/%Y"),
                             "volta": volta.strftime("%d/%m/%Y") if volta else "", "passageiros": pax,
                             "origem": cod_origem, "destino": cod_destino})
    portal.rodar_todas(db, conta, linha)
    db.commit()
    return voltar(f"/portal/voos?b={linha.id}")


@rotas.post("/portal/voos/{busca_id}/etapa/{i}")
def etapa(busca_id: int, i: int, request: Request, db: Session = Depends(get_db)):
    conta = _conta(request, db)
    if conta is None:
        return JSONResponse({"erro": "Entre de novo."}, status_code=401)
    linha = portal.busca_da_conta(db, conta, busca_id)
    if linha is None:
        return JSONResponse({"erro": "Busca não encontrada."}, status_code=404)
    try:
        resultado = portal.rodar_etapa(db, conta, linha, i)
    except portal.FalhaPortal as e:
        return JSONResponse({"erro": str(e)}, status_code=400)
    db.commit()
    html = ""
    if resultado["estado"] == "ok":
        html = templates.get_template("portal/_voos_lista.html").render(
            voos=portal.voos_da_etapa(db, conta, linha, i), sentido=resultado["sentido"], **_marcas())
    return JSONResponse({**resultado, "restantes": portal.restantes(db, conta), "html": html})


def _marcas() -> dict:
    return {"nomes_cia": {p: c[0] for p, c in portal.COMPANHIAS.items()},
            "cores": {p: c[1] for p, c in portal.COMPANHIAS.items()}}


# ---------------------------------------------------------------- pedido de emissão


def _escolha(db: Session, conta: ContaPortal, b: int, voo: str, voo_volta: str):
    linha = portal.busca_da_conta(db, conta, b)
    if linha is None:
        return None
    lista = portal.sentidos(db, conta, linha)
    ida = lista[0] if lista else None
    volta = lista[1] if len(lista) > 1 else None
    v_ida = portal.achar_voo(ida.voos, voo) if ida else None
    v_volta = portal.achar_voo(volta.voos, voo_volta) if volta and voo_volta else None
    if v_ida is None and v_volta is not None:   # só a volta escolhida: vira um pedido só de volta
        ida, v_ida, volta, v_volta = volta, v_volta, None, None
    if v_ida is None:
        return None
    return linha, ida, v_ida, (volta if v_volta else None), v_volta


@rotas.get("/portal/pedir", response_class=HTMLResponse)
def tela_pedir(request: Request, b: Inteiro = 0, voo: str = "", voo_volta: str = "", db: Session = Depends(get_db)):
    conta, desvio = _so_ativa(request, db)
    if desvio:
        return desvio
    escolha = _escolha(db, conta, b, voo, voo_volta)
    if escolha is None:
        _avisar(request, "Esse voo não está mais na busca. Busque de novo.", "erro")
        return voltar(f"/portal/voos?b={b}" if b else "/portal/voos")
    linha, ida, v_ida, volta, v_volta = escolha
    total = None
    if v_ida.venda is not None and (v_volta is None or v_volta.venda is not None):
        total = round(v_ida.venda + (v_volta.venda if v_volta else 0), 2)
    return _tela(request, db, "portal/pedir.html", conta, linha=linha, ida=ida, v_ida=v_ida, volta=volta,
                 v_volta=v_volta, total=total, voo=voo, voo_volta=voo_volta, pagina_portal="voos")


@rotas.post("/portal/pedir")
def pedir(request: Request, b: Inteiro = Form(0), voo: str = Form(""), voo_volta: str = Form(""),
          passageiros: str = Form(""), observacoes: str = Form(""), db: Session = Depends(get_db)):
    conta, desvio = _so_ativa(request, db)
    if desvio:
        return desvio
    escolha = _escolha(db, conta, b, voo, voo_volta)
    if escolha is None:
        _avisar(request, "Esse voo não está mais na busca. Busque de novo.", "erro")
        return voltar("/portal/voos")
    _, ida, v_ida, volta, v_volta = escolha
    pedido = portal.pedir_emissao(db, conta, ida, v_ida, volta, v_volta, passageiros, observacoes)
    db.commit()
    esquecer_contadores()
    _avisar(request, f"Pedido nº {pedido.id} enviado à Mundial Viagens. Vamos confirmar a disponibilidade e o valor "
                     "com você pelo WhatsApp antes de emitir.")
    return voltar("/portal/pedidos")


@rotas.get("/portal/pedidos", response_class=HTMLResponse)
def meus_pedidos(request: Request, db: Session = Depends(get_db)):
    conta, desvio = _so_ativa(request, db)
    if desvio:
        return desvio
    from ..models_mvo import STATUS_PEDIDO

    return _tela(request, db, "portal/pedidos.html", conta, pedidos=portal.pedidos_da_conta(db, conta),
                 status_pedido=STATUS_PEDIDO, pagina_portal="pedidos")
