"""Cobranças de pagamento: a lista interna, a cobrança nova (agência, cliente final ou valor avulso), o recebimento
e a página que quem paga abre pelo link (sem login). As regras ficam em app/mvo/cobrancas.py."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload

from .. import busca
from ..config import settings
from ..database import get_db
from ..limite import Limitador
from ..models import Cliente, Usuario, novo_token
from ..models_mvo import (FORMAS_RECEBIMENTO, STATUS_COBRANCA, TIPOS_COBRANCA, Agencia, Cobranca, CobrancaItem,
                          Emissao)
from ..mvo import cobrancas as cb
from ..mvo import banco_pix, pix, stone_arquivo
from ..mvo.contas import ErroMVO, registrar
from ..mvo.emissoes import opcoes_contas_recebedoras, pode_abrir as pode_abrir_emissao, so_as_visiveis
from ..permissoes import pode
from ..servicos import link_whatsapp, whatsapp_agencia
from ..web import (Inteiro, SemPermissao, avisar, chave_de_ip, endereco_site, exigir, ip_de, ler_data, ler_inteiro,
                   ler_numero, render, templates, voltar)

rotas = APIRouter()
pode_cobrar = exigir("milhas_ver", "emitir")   # quem registra emissões cobra as suas; o Administrador vê todas
pode_configurar = exigir("configurar")
TOKEN_VALIDO = re.compile(r"[A-Za-z0-9_-]{20,64}")
falhas_link = Limitador(maximo=30, janela=15 * 60)
# A página de quem paga: sem cache, fora dos buscadores, não abre dentro de outro site. O único script é o do
# próprio MVO (os botões "Copiar"); as imagens (logo e QR Code) também são só daqui.
CABECALHOS_PAGINA = {
    "Cache-Control": "no-store",
    "X-Robots-Tag": "noindex, nofollow, noarchive",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": (
        "default-src 'none'; img-src 'self'; script-src 'self'; style-src 'self' https://fonts.googleapis.com; "
        "font-src https://fonts.gstatic.com; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
}
PERIODO_PADRAO = 30   # dias de emissões que a cobrança nova mostra


def _texto(valor) -> str:
    return " ".join(str(valor or "").split())


def _cobranca(db: Session, cobranca_id: int, usuario: Usuario) -> Cobranca:
    c = db.scalar(select(Cobranca).where(Cobranca.id == cobranca_id)
                  .options(selectinload(Cobranca.itens).selectinload(CobrancaItem.emissao), selectinload(Cobranca.agencia)))
    if c is None:
        raise HTTPException(404)
    if not cb.pode_abrir(c, usuario):
        raise SemPermissao(("emissoes_todas",))
    return c


def _link(request: Request, c: Cobranca) -> str:
    return f"{endereco_site(request)}/cobranca/{c.token}"


# ---------------------------------------------------------------- lista


@rotas.get("/cobrancas", response_class=HTMLResponse)
def lista(request: Request, ver: str = "abertas", tipo: str = "", q: str = "", db: Session = Depends(get_db),
          usuario: Usuario = Depends(pode_cobrar)):
    hoje = date.today()
    consulta = cb.so_as_visiveis_cobrancas(
        select(Cobranca).options(selectinload(Cobranca.itens), selectinload(Cobranca.agencia)), usuario)
    if ver == "abertas":
        consulta = consulta.where(Cobranca.status == "aberta")
    elif ver == "vencidas":
        consulta = consulta.where(Cobranca.status == "aberta", Cobranca.vencimento < hoje)
    elif ver in ("pagas", "canceladas"):
        consulta = consulta.where(Cobranca.status == ("paga" if ver == "pagas" else "cancelada"))
    else:
        ver = "todas"
    if tipo in TIPOS_COBRANCA:
        consulta = consulta.where(Cobranca.tipo == tipo)
    else:
        tipo = ""
    q = _texto(q)
    if q:
        consulta = busca.aplicar(
            consulta, q, [Cobranca.devedor_nome, Cobranca.descricao, Cobranca.observacao,
                          lambda termo: Cobranca.itens.any(busca.sem_acento_sql(CobrancaItem.descricao).contains(termo, autoescape=True))],
            [lambda n: Cobranca.id == (int(n) if n.isdigit() and len(n) <= 8 else 0)])
    # as vencidas primeiro, depois as que vencem antes; as sem vencimento por último
    ordem = (Cobranca.status != "aberta", Cobranca.vencimento.is_(None), Cobranca.vencimento, Cobranca.id.desc())
    if ver in ("pagas", "todas", "canceladas"):
        ordem = (func.coalesce(Cobranca.pago_em, Cobranca.criado_em).desc(), Cobranca.id.desc())
    cobrancas = db.scalars(consulta.order_by(*ordem).limit(500)).all()
    config = cb.ler_config(db)
    return render(request, "mvo/cobrancas.html", usuario, cobrancas=cobrancas, resumo=cb.resumo(db, usuario, hoje),
                  ver=ver, tipo=tipo, q=q, tipos=TIPOS_COBRANCA, dia=hoje, tem_recebedor=bool(config["recebedores"]),
                  pode_configurar=pode(usuario, "configurar"))


# ---------------------------------------------------------------- contas de recebimento


@rotas.get("/cobrancas/recebimento", response_class=HTMLResponse)
def tela_recebimento(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_configurar)):
    config = cb.ler_config(db)
    exemplo = None
    if config["recebedores"]:
        r = config["recebedores"][0]
        exemplo = pix.copia_e_cola(r.chave, r.titular, r.cidade, 1.0, "MVOTESTE")
    return render(request, "mvo/cobranca_recebimento.html", usuario, pagina="cobrancas", config=config,
                  stone_contas=banco_pix.contas_guardadas_stone(db),
                  stone_redirect=_endereco_do_mvo(request) + banco_pix.STONE_REDIRECT,
                  stone_webhook=_endereco_do_mvo(request) + banco_pix.STONE_WEBHOOK,
                  tipos_chave=pix.TIPOS_CHAVE, vazias=max(1, 3 - len(config["recebedores"])), exemplo=exemplo,
                  whatsapp=whatsapp_agencia(db), inter=banco_pix.ler_config(db), inter_ligado=banco_pix.configurado(db, "inter"),
                  stone=banco_pix.ler_config(db, "stone"), stone_ligado=banco_pix.configurado(db, "stone"),
                  stone_arq=stone_arquivo.ler_config(db), stone_arq_ligado=stone_arquivo.configurado(db))


@rotas.get("/cobrancas/pix-stone", response_class=HTMLResponse)
def tela_pix_stone(request: Request, dia: str = "", formato: str = "", db: Session = Depends(get_db),
                   usuario: Usuario = Depends(pode_configurar)):
    """Os arquivos que a Stone mandou (API de Conciliação): escolhe o dia e vê cada Pix que entrou."""
    lista = stone_arquivo.arquivos(db)
    escolhido = ler_data(dia) if dia else None
    if escolhido is None:
        escolhido = next((a["dia"] for a in lista if a["n"]), lista[0]["dia"] if lista else None)
    pixes = stone_arquivo.pix_do_dia(db, escolhido) if escolhido else []
    if formato == "csv" and escolhido:
        import csv
        import io
        saida = io.StringIO()
        w = csv.writer(saida, delimiter=";")
        w.writerow(["Hora", "Pagador", "Valor", "Devolvido", "Identificador (E2E)", "Comprovante no MVO"])
        for p in pixes:
            r = p["recebimento"]
            w.writerow([p["hora"], p["pagador"], f"{p['valor']:.2f}".replace(".", ","),
                        f"{p['devolvido']:.2f}".replace(".", ","), p["e2e"], r.devedor_nome if r else ""])
        nome = f"pix-stone-{escolhido.isoformat()}.csv"
        return Response("\ufeff" + saida.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{nome}"'})
    return render(request, "mvo/cobranca_pix_stone.html", usuario, pagina="cobrancas", arquivos=lista,
                  escolhido=escolhido, pixes=pixes, ligado=stone_arquivo.configurado(db),
                  total=sum(p["valor"] - p["devolvido"] for p in pixes))


@rotas.get("/cobrancas/extrato-inter", response_class=HTMLResponse)
def tela_extrato_inter(request: Request, dia: str = "", ate: str = "", ver: str = "", formato: str = "",
                       atualizar: str = "", db: Session = Depends(get_db), usuario: Usuario = Depends(pode_configurar)):
    """O extrato da conta do Banco Inter, direto da integração: escolhe o dia e vê cada entrada e saída."""
    from datetime import date, timedelta

    from sqlalchemy import select

    from ..models_mvo import Recebimento

    hoje = date.today()
    fim = min(ler_data(ate) or hoje, hoje)
    escolhido = ler_data(dia) if dia else None
    if escolhido and not (fim - timedelta(days=13) <= escolhido <= fim):
        fim = min(escolhido + timedelta(days=6), hoje)
    inicio = fim - timedelta(days=13)
    ver = ver if ver in ("entradas", "saidas") else "tudo"
    erro, movimentos = "", []
    try:
        movimentos = banco_pix.movimentos_inter(db, inicio, fim, novo=bool(atualizar))
    except banco_pix.ErroBanco as e:
        erro = str(e)
    dias = []
    for n in range(14):
        d = fim - timedelta(days=n)
        do_dia = [m for m in movimentos if m["dia"] == d]
        dias.append({"dia": d, "n": len(do_dia), "entradas": sum(m["valor"] for m in do_dia if m["entrada"]),
                     "saidas": sum(m["valor"] for m in do_dia if not m["entrada"])})
    if escolhido is None:
        escolhido = next((x["dia"] for x in dias if x["n"]), fim)
    lista = [m for m in movimentos if m["dia"] == escolhido
             and (ver == "tudo" or m["entrada"] == (ver == "entradas"))]
    # o comprovante do MVO que usou cada Pix: pelo identificador, igualando as letras de mesmo desenho (l, I, 1; O, 0)
    usados: dict = {}
    if any(m["e2e"] for m in lista):
        por_id = {}
        for r in db.scalars(select(Recebimento).where(
                Recebimento.id_transacao.is_not(None), Recebimento.status != "descartado",
                Recebimento.criado_em >= datetime.combine(escolhido - timedelta(days=3), datetime.min.time()),
                Recebimento.criado_em < datetime.combine(escolhido + timedelta(days=30), datetime.min.time()))
                .order_by(Recebimento.id)):
            por_id.setdefault(banco_pix._de_olho(r.id_transacao), r)
        for m in lista:
            if m["e2e"] and banco_pix._de_olho(m["e2e"]) in por_id:
                usados[m["e2e"]] = por_id[banco_pix._de_olho(m["e2e"])]
    if formato == "csv" and not erro:
        import csv
        import io
        saida = io.StringIO()
        w = csv.writer(saida, delimiter=";")
        w.writerow(["Dia", "Hora", "Entrada ou saída", "Tipo", "Quem", "Descrição", "Valor", "Identificador (E2E)",
                    "Comprovante no MVO"])
        for m in lista:
            r = usados.get(m["e2e"])
            w.writerow([m["dia"].strftime("%d/%m/%Y"), m["hora"], "entrada" if m["entrada"] else "saída", m["tipo"],
                        m["nome"], m["descricao"] or m["titulo"],
                        ("" if m["entrada"] else "-") + f"{m['valor']:.2f}".replace(".", ","), m["e2e"],
                        r.devedor_nome if r else ""])
        return Response("\ufeff" + saida.getvalue(), media_type="text/csv; charset=utf-8", headers={
            "Content-Disposition": f'attachment; filename="extrato-inter-{escolhido.isoformat()}.csv"'})
    doc = next((x for x in dias if x["dia"] == escolhido), {"entradas": 0, "saidas": 0, "n": 0})
    return render(request, "mvo/cobranca_extrato_inter.html", usuario, pagina="cobrancas", dias=dias,
                  escolhido=escolhido, lista=lista, usados=usados, ver=ver, erro=erro, fim=fim, hoje=hoje,
                  antes=(inicio - timedelta(days=1)), depois=min(fim + timedelta(days=14), hoje),
                  do_dia=doc, ligado=banco_pix.inter_tem_extrato(db))


async def _texto_do_arquivo(form, campo: str) -> str:
    arquivo = form.get(campo)
    if arquivo is None or not hasattr(arquivo, "read"):
        return ""
    dados = await arquivo.read()
    if len(dados) > 20000:
        raise banco_pix.ErroBanco("O arquivo do certificado ou da chave é grande demais: confira se escolheu o certo.")
    return dados.decode("ascii", "ignore")


@rotas.post("/cobrancas/recebimento/banco")
async def salvar_banco(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_configurar)):
    form = await request.form()
    if form.get("acao") == "desligar":
        banco_pix.desligar(db, "inter")
        registrar(db, usuario, "financeiro_banco_config", "banco:inter", "Banco Inter desligado", ip_de(request))
        db.commit()
        avisar(request, "Banco Inter desligado: os comprovantes não são mais conferidos no banco.", "alerta")
        return voltar("/cobrancas/recebimento#banco")
    try:
        banco_pix.gravar_config(db, str(form.get("client_id") or ""), str(form.get("client_secret") or ""),
                                await _texto_do_arquivo(form, "certificado"), await _texto_do_arquivo(form, "chave"),
                                str(form.get("conta") or ""), str(form.get("recebedor") or ""))
        db.commit()
        texto = banco_pix.testar(db, "inter") if banco_pix.configurado(db, "inter") else ""
        registrar(db, usuario, "financeiro_banco_config", "banco:inter", "Banco Inter configurado", ip_de(request))
        db.commit()
        avisar(request, texto or "Salvo. Falta preencher tudo para ligar o banco.", "ok" if texto else "alerta")
    except banco_pix.ErroBanco as erro:
        db.commit()
        avisar(request, str(erro), "erro")
    return voltar("/cobrancas/recebimento#banco")


@rotas.post("/cobrancas/recebimento/stone")
async def salvar_stone(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_configurar)):
    form = await request.form()
    acao = str(form.get("acao") or "")
    if acao == "desligar":
        banco_pix.desligar(db, "stone")
        registrar(db, usuario, "financeiro_banco_config", "banco:stone", "Stone desligada", ip_de(request))
        db.commit()
        avisar(request, "Stone desligada: os comprovantes da Stone não são mais conferidos no banco.", "alerta")
        return voltar("/cobrancas/recebimento#stone")
    if acao == "consentir":   # abre a página da Stone em que o dono da conta autoriza o MVO (o link vale 2 horas)
        try:
            link = banco_pix.link_consentimento_stone(db, _endereco_do_mvo(request))
        except banco_pix.ErroBanco as erro:
            avisar(request, str(erro), "erro")
            return voltar("/cobrancas/recebimento#stone")
        registrar(db, usuario, "financeiro_banco_config", "banco:stone", "Consentimento da Stone pedido", ip_de(request))
        db.commit()
        return RedirectResponse(link, status_code=303)
    if acao == "contas":
        try:
            contas = banco_pix.contas_stone(db)
            db.commit()
            avisar(request, f"A Stone mostrou {len(contas)} conta{'s' if len(contas) != 1 else ''}: escolha o ID abaixo e salve."
                   if contas else "A Stone respondeu, mas sem nenhuma conta: falta o consentimento do dono da conta.",
                   "ok" if contas else "alerta")
        except banco_pix.ErroBanco as erro:
            db.commit()
            avisar(request, str(erro), "erro")
        return voltar("/cobrancas/recebimento#stone")
    if acao == "gerar":
        banco_pix.gerar_chave_stone(db)
        registrar(db, usuario, "financeiro_banco_config", "banco:stone", "Chave da Stone gerada", ip_de(request))
        db.commit()
        avisar(request, "Chave gerada. Copie a chave pública abaixo e mande para a Stone no formulário de integração.")
        return voltar("/cobrancas/recebimento#stone")
    try:
        banco_pix.gravar_config_stone(db, str(form.get("client_id") or ""), str(form.get("conta") or ""),
                                      str(form.get("recebedor") or ""))
        db.commit()
        texto = banco_pix.testar(db, "stone") if banco_pix.configurado(db, "stone") else ""
        registrar(db, usuario, "financeiro_banco_config", "banco:stone", "Stone configurada", ip_de(request))
        db.commit()
        avisar(request, texto or "Salvo. Falta a chave, o Client ID ou o ID da conta para ligar a Stone.",
               "ok" if texto else "alerta")
    except banco_pix.ErroBanco as erro:
        db.commit()
        avisar(request, str(erro), "erro")
    return voltar("/cobrancas/recebimento#stone")


@rotas.get("/cobrancas/recebimento/stone/consentimento")
def volta_do_consentimento_stone(request: Request, consent_result: str = "", resource_id: str = "",
                                 db: Session = Depends(get_db), usuario: Usuario = Depends(pode_configurar)):
    """A volta da página de consentimento da Stone (a "URI de redirect" do formulário)."""
    try:
        texto = banco_pix.gravar_consentimento_stone(db, consent_result, resource_id)
    except banco_pix.ErroBanco as erro:
        avisar(request, str(erro), "erro")
        return voltar("/cobrancas/recebimento#stone")
    registrar(db, usuario, "financeiro_banco_config", "banco:stone", f"Consentimento da Stone: {texto}"[:300], ip_de(request))
    db.commit()
    if consent_result == "ignored":
        avisar(request, "O consentimento foi recusado na Stone: sem ele o MVO não consegue ver a conta.", "alerta")
        return voltar("/cobrancas/recebimento#stone")
    try:      # já busca as contas liberadas, para escolher o ID
        contas = banco_pix.contas_stone(db)
        db.commit()
        avisar(request, f"Consentimento {texto.split(' em ')[0]}. " + (
            f"A Stone mostrou {len(contas)} conta{'s' if len(contas) != 1 else ''}: escolha o ID abaixo e salve." if contas
            else "Agora preencha o ID da conta e clique em Salvar e testar."))
    except banco_pix.ErroBanco as erro:
        db.commit()
        avisar(request, f"Consentimento {texto.split(' em ')[0]}, mas não deu para listar as contas: {erro}", "alerta")
    return voltar("/cobrancas/recebimento#stone")


@rotas.post("/api/stone/openbank/aviso")
async def aviso_openbank_stone(request: Request):
    """A "URI de webhooks" que o formulário da Stone pede. O MVO não usa esses avisos (vêm cifrados e ele pergunta à
    Stone quando precisa): só responde que recebeu, sem guardar nada."""
    return {"ok": True}


def _endereco_do_mvo(request: Request) -> str:
    """O endereço por onde o Administrador abriu o MVO (é o que responde ao aviso da Stone). O SITE_URL não serve: ele
    pode ser o endereço das páginas dos clientes, que é outro site."""
    base = str(request.base_url).rstrip("/")
    if base.startswith("http://") and not re.match(r"http://(localhost|127\.0\.0\.1|testserver)(:|/|$)", base):
        base = "https://" + base[len("http://"):]
    return base


@rotas.post("/cobrancas/recebimento/stone-arquivo")
async def salvar_stone_arquivo(request: Request, db: Session = Depends(get_db),
                               usuario: Usuario = Depends(pode_configurar)):
    """Stone pela API de Conciliação: a chave do Portal Stone e o CNPJ. Salvar cadastra o aviso (webhook) e já pede o
    arquivo de ontem."""
    form = await request.form()
    acao = str(form.get("acao") or "")
    destino = "/cobrancas/recebimento#stone-arquivo"
    if acao == "desligar":
        stone_arquivo.desligar(db)
        registrar(db, usuario, "financeiro_banco_config", "banco:stone_arquivo", "Stone (arquivo) desligada",
                  ip_de(request))
        db.commit()
        avisar(request, "Stone desligada: os comprovantes da Stone não são mais conferidos.", "alerta")
        return voltar(destino)
    try:
        if acao == "pedir":
            if not stone_arquivo.configurado(db):
                raise stone_arquivo.ErroStone("Salve a chave e o CNPJ primeiro.")
            ontem = date.today() - timedelta(days=1)
            dia = ler_data(str(form.get("dia") or "")) or ontem     # da tela dos arquivos: pedir um dia de novo
            if not (ontem - timedelta(days=89) <= dia <= ontem):
                raise stone_arquivo.ErroStone("A Stone só gera o arquivo de ontem para trás, até 3 meses.")
            await run_in_threadpool(stone_arquivo.pedir_arquivo, db, dia)
            registrar(db, usuario, "financeiro_banco_config", "banco:stone_arquivo",
                      f"Arquivo de Pix de {dia:%d/%m/%Y} pedido à Stone", ip_de(request))
            db.commit()
            avisar(request, f"Pedido o arquivo dos Pix de {dia:%d/%m}: a Stone manda em até 30 minutos e o MVO "
                            "confere sozinho os comprovantes que esperavam.")
            return voltar(f"/cobrancas/pix-stone?dia={dia.isoformat()}" if form.get("dia") else destino)
        stone_arquivo.gravar(db, str(form.get("chave") or ""), str(form.get("documento") or ""),
                             str(form.get("recebedor") or ""))
        db.commit()
        if not stone_arquivo.configurado(db):
            avisar(request, "Salvo. Falta a chave ou o CNPJ para ligar a Stone.", "alerta")
            return voltar(destino)
        try:
            # em outra thread: a Stone testa o aviso na mesma hora, e o MVO precisa estar livre para responder
            await run_in_threadpool(stone_arquivo.cadastrar_aviso, db, _endereco_do_mvo(request))
            ontem = date.today() - timedelta(days=1)
            await run_in_threadpool(stone_arquivo.pedir_arquivo, db, ontem)
            texto = (f"Stone ligada: aviso cadastrado e pedido o arquivo dos Pix de {ontem:%d/%m} (chega em até 30 "
                     "minutos). Daqui em diante, todo dia depois das 3h o MVO confere os comprovantes do dia anterior.")
        except stone_arquivo.ErroStone as erro:
            texto = f"Falhou: {erro}"
        c = stone_arquivo.ler_config(db)
        c["testado_em"], c["teste"] = datetime.now().strftime("%d/%m/%Y %H:%M"), texto[:300]
        stone_arquivo._gravar(db, c)
        registrar(db, usuario, "financeiro_banco_config", "banco:stone_arquivo", "Stone (arquivo) configurada",
                  ip_de(request))
        db.commit()
        avisar(request, texto, "erro" if texto.startswith("Falhou") else "ok")
    except stone_arquivo.ErroStone as erro:
        db.commit()
        avisar(request, str(erro), "erro")
    return voltar(destino)


@rotas.post("/api/stone/pix/{token}")
async def aviso_stone(token: str, request: Request, db: Session = Depends(get_db)):
    """O webhook da Stone (sem login; o endereço tem o segredo deste MVO). Responde na hora (a Stone espera 3 a 5 s) e
    baixa o arquivo em segundo plano."""
    c = stone_arquivo.ler_config(db)
    if not stone_arquivo.configurado(db) or not stone_arquivo.token_confere(c, token):
        return JSONResponse({"erro": "não encontrado"}, status_code=404)
    tamanho = request.headers.get("content-length", "")
    if tamanho.isdigit() and int(tamanho) > 20000:
        return JSONResponse({"erro": "grande demais"}, status_code=413)
    try:
        dados = await request.json()
    except ValueError:
        return JSONResponse({"erro": "json inválido"}, status_code=400)
    try:
        aviso = stone_arquivo.ler_aviso(db, dados)
    except stone_arquivo.ErroStone as erro:
        return JSONResponse({"erro": str(erro)}, status_code=400)
    if aviso is not None:
        stone_arquivo.processar_em_fundo(*aviso)
    return {"ok": True}


@rotas.post("/cobrancas/recebimento")
async def salvar_recebimento(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_configurar)):
    form = await request.form()
    campos = {k: form.getlist(k) for k in ("nome", "tipo", "chave", "titular", "cidade", "banco")}
    linhas = [{k: (campos[k][i] if i < len(campos[k]) else "") for k in campos} for i in range(len(campos["chave"]))]
    avisos = cb.gravar_config(db, linhas, str(form.get("instrucoes") or ""), ler_inteiro(str(form.get("dias") or "")))
    quantas = len(cb.ler_config(db)["recebedores"])
    registrar(db, usuario, "cobranca_recebimento", "cobranca:config", f"{quantas} conta(s) de recebimento", ip_de(request))
    db.commit()
    for texto in avisos:
        avisar(request, texto, "erro")
    avisar(request, f"Contas de recebimento salvas: {quantas}." if quantas else
           "Nenhuma conta de recebimento: as cobranças ficam sem o PIX até você cadastrar uma chave.",
           "ok" if quantas else "alerta")
    return voltar("/cobrancas/recebimento")


@rotas.get("/cobrancas/recebimento/teste.png")
def qr_de_teste(db: Session = Depends(get_db), usuario: Usuario = Depends(pode_configurar)):
    """QR de R$ 1,00 da primeira conta, para o administrador ler com o próprio banco e conferir o nome que aparece."""
    recebedores = cb.ler_config(db)["recebedores"]
    if not recebedores:
        raise HTTPException(404)
    r = recebedores[0]
    return Response(pix.qr_png(pix.copia_e_cola(r.chave, r.titular, r.cidade, 1.0, "MVOTESTE")), media_type="image/png",
                    headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------- nova cobrança


def _dados_nova(request: Request, db: Session, usuario: Usuario, v: dict) -> dict:
    """O que a tela da cobrança nova mostra, pelo tipo: a agência e as emissões dela, o cliente final e as vendas
    dele, ou os campos do valor avulso."""
    hoje = date.today()
    tipo = v.get("tipo") if v.get("tipo") in TIPOS_COBRANCA else "agencia"
    inicio = ler_data(v.get("de")) or hoje - timedelta(days=PERIODO_PADRAO)
    fim = ler_data(v.get("ate")) or hoje
    agencia = cliente = None
    emissoes: list[Emissao] = []
    marcadas: set[int] = set(v.get("marcadas") or [])
    devedor, telefone = _texto(v.get("devedor_nome")), _texto(v.get("devedor_telefone"))
    emissao = db.get(Emissao, ler_inteiro(str(v.get("emissao") or "")) or 0)
    if emissao is not None and not pode_abrir_emissao(usuario, emissao):
        emissao = None
    if emissao is not None and not v.get("tipo"):      # veio do botão "Cobrar" da emissão: o tipo é o da venda
        tipo = "agencia" if emissao.de_agencia else "cliente"
    if emissao is not None:
        inicio = min(inicio, emissao.data_emissao.date())
    if tipo == "agencia":
        agencia = db.get(Agencia, ler_inteiro(str(v.get("agencia") or "")) or (emissao.agencia_id if emissao else 0) or 0)
        if agencia:
            emissoes = cb.emissoes_a_cobrar(db, usuario, agencia_id=agencia.id, inicio=inicio, fim=fim)
            devedor, telefone = devedor or agencia.nome, telefone or (agencia.telefone or "")
    elif tipo == "cliente":
        nome = _texto(v.get("cliente")) or (emissao.cliente_nome if emissao else "") or ""
        cliente_id = ler_inteiro(str(v.get("cliente_id") or "")) or (emissao.cliente_id if emissao else None)
        cliente = db.get(Cliente, cliente_id) if cliente_id else None
        if cliente or nome:
            emissoes = cb.emissoes_a_cobrar(db, usuario, cliente_id=cliente.id if cliente else None,
                                            cliente_nome=nome or (cliente.nome if cliente else ""), inicio=inicio, fim=fim)
            devedor = devedor or (cliente.nome if cliente else nome)
            telefone = telefone or ((cliente.telefone or "") if cliente else "")
        v["cliente"] = nome or (cliente.nome if cliente else "")
    if not marcadas and "marcadas" not in v:
        # a agência: todas as emissões do período; o cliente que veio de uma emissão: só ela
        marcadas = {emissao.id} if emissao is not None and tipo == "cliente" else {e.id for e in emissoes}
    config = cb.ler_config(db)
    vencimento = ler_data(v.get("vencimento")) or hoje + timedelta(days=config["dias"])
    agencias = db.scalars(select(Agencia).where(Agencia.ativo.is_not(False)).order_by(Agencia.nome)).all() \
        if tipo == "agencia" else []
    # sugestões de nome: os clientes das vendas recentes que a pessoa pode ver (as dela, ou todas para o Administrador)
    clientes = db.scalars(so_as_visiveis(
        select(Emissao.cliente_nome).where(Emissao.cliente_nome.is_not(None), Emissao.status == "ativa",
                                           Emissao.data_emissao >= datetime.combine(hoje - timedelta(days=120), datetime.min.time())),
        usuario).distinct().order_by(Emissao.cliente_nome).limit(800)).all() if tipo == "cliente" else []
    return dict(tipo=tipo, tipos=TIPOS_COBRANCA, da_agencia=agencia, do_cliente=cliente, emissoes=emissoes, marcadas=marcadas,
                de=inicio.isoformat(), ate=fim.isoformat(), devedor=devedor, telefone=telefone, v=v, agencias=agencias,
                clientes=clientes, recebedores=config["recebedores"], vencimento=vencimento.isoformat(),
                emissao=emissao, pode_configurar=pode(usuario, "configurar"),
                total_marcado=round(sum(e.total for e in emissoes if e.id in marcadas), 2))


@rotas.get("/cobrancas/nova", response_class=HTMLResponse)
def nova(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_cobrar)):
    v = dict(request.query_params)
    return render(request, "mvo/cobranca_nova.html", usuario, pagina="cobrancas", **_dados_nova(request, db, usuario, v))


@rotas.post("/cobrancas/nova")
async def criar(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_cobrar)):
    form = await request.form()
    v = {k: str(form.get(k) or "") for k in ("tipo", "agencia", "cliente", "cliente_id", "de", "ate", "devedor_nome",
                                             "devedor_telefone", "vencimento", "recebedor", "descricao", "observacao",
                                             "emissao")}
    ids = [n for n in (ler_inteiro(x) for x in form.getlist("emissao_id")) if n]
    v["marcadas"] = set(ids)
    tipo = v["tipo"] if v["tipo"] in TIPOS_COBRANCA else "avulsa"
    avulsos = [(_texto(t), ler_numero(x)) for t, x in zip(form.getlist("avulso_descricao"), form.getlist("avulso_valor"))]
    avulsos = [(t, x) for t, x in avulsos if x]
    v["avulsos"] = avulsos
    agencia = db.get(Agencia, ler_inteiro(v["agencia"]) or 0) if tipo == "agencia" else None
    cliente = db.get(Cliente, ler_inteiro(v["cliente_id"]) or 0) if tipo == "cliente" else None
    try:
        if tipo == "agencia" and agencia is None:
            raise ErroMVO("Escolha a agência.")
        emissoes = []
        if ids and tipo != "avulsa":
            emissoes = list(db.scalars(select(Emissao).where(Emissao.id.in_(ids), Emissao.status == "ativa")
                                       .options(selectinload(Emissao.agencia)).order_by(Emissao.data_emissao, Emissao.id)))
            if any(not pode_abrir_emissao(usuario, e) for e in emissoes):
                raise ErroMVO("Uma das emissões é de outra pessoa: você cobra as suas.")
            if tipo == "agencia" and any(e.agencia_id != agencia.id for e in emissoes):
                raise ErroMVO("Uma das emissões não é desta agência.")
            if tipo == "cliente" and any(e.de_agencia for e in emissoes):
                raise ErroMVO("Uma das emissões é de agência: cobre pela aba Agência.")
        vencimento = ler_data(v["vencimento"])
        if vencimento and vencimento < date.today() - timedelta(days=365):
            raise ErroMVO("Confira o vencimento: está com mais de um ano de atraso.")
        nome = _texto(v["devedor_nome"]) or (agencia.nome if agencia else (cliente.nome if cliente else _texto(v["cliente"])))
        cobranca = cb.criar(
            db, usuario, tipo=tipo, devedor_nome=nome, emissoes=emissoes, avulsos=avulsos,
            agencia_id=agencia.id if agencia else None, cliente_id=cliente.id if cliente else None,
            devedor_telefone=v["devedor_telefone"] or (agencia.telefone if agencia else None),
            vencimento=vencimento, recebedor=v["recebedor"], descricao=v["descricao"], observacao=v["observacao"])
    except ErroMVO as erro:
        db.rollback()
        avisar(request, str(erro), "erro")
        resposta = render(request, "mvo/cobranca_nova.html", usuario, pagina="cobrancas",
                          **_dados_nova(request, db, usuario, v))
        resposta.status_code = 400
        return resposta
    registrar(db, usuario, "cobranca_criada", f"cobranca:{cobranca.id}",
              f"{TIPOS_COBRANCA[tipo]} · {cobranca.devedor_nome} · R$ {cobranca.valor:.2f} · {len(cobranca.itens)} item(ns)",
              ip_de(request))
    db.commit()
    avisar(request, f"Cobrança nº {cobranca.numero} criada. Mande o link para {cobranca.devedor_nome.split()[0]}.")
    if not cb.ler_config(db)["recebedores"]:
        avisar(request, "Ainda não há chave PIX cadastrada: a página da cobrança fica sem o QR Code até o "
                        "Administrador cadastrar em Cobranças → Contas de recebimento.", "alerta")
    return voltar(f"/cobrancas/{cobranca.id}")


# ---------------------------------------------------------------- a cobrança


@rotas.get("/cobrancas/{cobranca_id}", response_class=HTMLResponse)
def detalhe(cobranca_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_cobrar)):
    c = _cobranca(db, cobranca_id, usuario)
    link = _link(request, c)
    recebedor = cb.recebedor_de(db, c)
    telefone = c.devedor_telefone or ""
    whatsapp = link_whatsapp(telefone, cb.mensagem_whatsapp(c, link, settings.agencia_nome)) if telefone else ""
    config = cb.ler_config(db)
    return render(request, "mvo/cobranca.html", usuario, pagina="cobrancas", c=c, link=link, recebedor=recebedor,
                  codigo=cb.codigo_pix(db, c), whatsapp=whatsapp, recebedores=config["recebedores"],
                  formas=FORMAS_RECEBIMENTO, contas=opcoes_contas_recebedoras(db), dia=date.today(),
                  mensagem=cb.mensagem_whatsapp(c, link, settings.agencia_nome), tipos=TIPOS_COBRANCA,
                  status=STATUS_COBRANCA, linha_boleto=cb.linha_escrita(c.boleto_linha),
                  telefone=cb.telefone_escrito(c.devedor_telefone),
                  pode_links=pode(usuario, "milhas_operar"), pode_configurar=pode(usuario, "configurar"))


@rotas.get("/cobrancas/{cobranca_id}/pix.png")
def qr_interno(cobranca_id: int, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_cobrar)):
    codigo = cb.codigo_pix(db, _cobranca(db, cobranca_id, usuario))
    if not codigo:
        raise HTTPException(404)
    return Response(pix.qr_png(codigo), media_type="image/png", headers={"Cache-Control": "no-store"})


@rotas.post("/cobrancas/{cobranca_id}")
async def alterar(cobranca_id: int, request: Request, db: Session = Depends(get_db),
                  usuario: Usuario = Depends(pode_cobrar)):
    c = _cobranca(db, cobranca_id, usuario)
    form = await request.form()
    try:
        if c.status != "aberta":
            raise ErroMVO("Só a cobrança em aberto pode ser alterada.")
        if "vencimento" in form:
            c.vencimento = ler_data(str(form.get("vencimento") or ""))
        if "devedor_telefone" in form:
            digitado = _texto(form.get("devedor_telefone"))
            numero = cb.telefone_whatsapp(digitado)
            if digitado and not numero:
                raise ErroMVO("O WhatsApp de quem paga precisa ter DDD e número.")
            c.devedor_telefone = numero or None
        if "descricao" in form:
            c.descricao = str(form.get("descricao") or "").strip()[:600] or None
        if "observacao" in form:
            c.observacao = str(form.get("observacao") or "").strip()[:600] or None
        if "recebedor" in form:
            nomes = [r.nome for r in cb.ler_config(db)["recebedores"]]
            if form.get("recebedor") in nomes:
                c.recebedor = str(form.get("recebedor"))
        # boleto e link de cartão: só quem opera o Manager (Gestor e Administrador) põe na cobrança, porque é para
        # onde o dinheiro de quem paga vai
        if any(k in form for k in ("boleto_linha", "boleto_link", "cartao_link")):
            if not pode(usuario, "milhas_operar"):
                raise ErroMVO("O boleto e o link de cartão são postos pelo Gestor ou pelo Administrador.")
            antes = (c.boleto_linha, c.boleto_link, c.cartao_link)
            c.boleto_linha = cb.ler_linha_digitavel(str(form.get("boleto_linha") or ""))
            c.boleto_link = cb.ler_link(str(form.get("boleto_link") or ""))
            c.cartao_link = cb.ler_link(str(form.get("cartao_link") or ""))
            if antes != (c.boleto_linha, c.boleto_link, c.cartao_link):
                registrar(db, usuario, "cobranca_links", f"cobranca:{c.id}",
                          "boleto: " + ("sim" if c.boleto_linha or c.boleto_link else "não") + " · cartão: "
                          + (c.cartao_link or "não")[:200], ip_de(request))
    except ErroMVO as erro:
        db.rollback()
        avisar(request, str(erro), "erro")
        return voltar(f"/cobrancas/{c.id}")
    c.atualizado_em = datetime.now()
    db.commit()
    avisar(request, "Cobrança salva.")
    return voltar(f"/cobrancas/{c.id}")


@rotas.post("/cobrancas/{cobranca_id}/paga")
async def receber(cobranca_id: int, request: Request, db: Session = Depends(get_db),
                  usuario: Usuario = Depends(pode_cobrar)):
    c = _cobranca(db, cobranca_id, usuario)
    form = await request.form()
    try:
        cb.marcar_paga(db, c, usuario, quando=ler_data(str(form.get("pago_em") or "")),
                       valor=ler_numero(str(form.get("pago_valor") or "")), forma=str(form.get("pago_forma") or ""),
                       conta=str(form.get("pago_conta") or ""))
    except ErroMVO as erro:
        db.rollback()
        avisar(request, str(erro), "erro")
        return voltar(f"/cobrancas/{c.id}")
    registrar(db, usuario, "cobranca_paga", f"cobranca:{c.id}",
              f"{c.devedor_nome} · R$ {c.pago_valor:.2f} · {c.pago_forma} · {c.pago_conta or 'sem conta'}", ip_de(request))
    db.commit()
    avisar(request, f"Cobrança nº {c.numero} marcada como paga.")
    return voltar(f"/cobrancas/{c.id}")


@rotas.post("/cobrancas/{cobranca_id}/{acao}")
def mudar(cobranca_id: int, acao: str, request: Request, db: Session = Depends(get_db),
          usuario: Usuario = Depends(pode_cobrar)):
    c = _cobranca(db, cobranca_id, usuario)
    try:
        if acao == "cancelar":
            cb.cancelar(db, c)
            texto = f"Cobrança nº {c.numero} cancelada. As emissões dela podem entrar em outra cobrança."
        elif acao == "reabrir":
            cb.reabrir(db, c)
            texto = f"Cobrança nº {c.numero} voltou para em aberto."
        elif acao == "novo-link":
            c.token, c.visualizacoes, c.vista_em = novo_token(), 0, None
            texto = "Link trocado: o antigo parou de funcionar."
        else:
            raise HTTPException(404)
    except ErroMVO as erro:
        db.rollback()
        avisar(request, str(erro), "erro")
        return voltar(f"/cobrancas/{c.id}")
    registrar(db, usuario, f"cobranca_{acao.replace('-', '_')}", f"cobranca:{c.id}", c.devedor_nome, ip_de(request))
    db.commit()
    avisar(request, texto)
    return voltar(f"/cobrancas/{c.id}")


# ---------------------------------------------------------------- a página de quem paga (sem login)


def _da_pagina(request: Request, db: Session, token: str) -> Cobranca | None:
    c = db.scalar(select(Cobranca).where(Cobranca.token == token)
                  .options(selectinload(Cobranca.itens))) if TOKEN_VALIDO.fullmatch(token) else None
    if c is None:
        falhas_link.tentar(chave_de_ip(request))
    return c


def _indisponivel(request: Request, status: int):
    resposta = templates.TemplateResponse(request, "cobranca_pagina.html", {
        "indisponivel": True, "muitas_tentativas": status == 429, "agencia": settings.agencia_nome}, status_code=status)
    resposta.headers.update(CABECALHOS_PAGINA)
    return resposta


@rotas.get("/cobranca/{token}/pix.png")
def qr_publico(request: Request, token: str, db: Session = Depends(get_db)):
    if falhas_link.excedeu(chave_de_ip(request)):
        raise HTTPException(429)
    c = _da_pagina(request, db, token)
    codigo = cb.codigo_pix(db, c) if c else None
    if not codigo:
        raise HTTPException(404)
    return Response(pix.qr_png(codigo), media_type="image/png",
                    headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex", "X-Content-Type-Options": "nosniff"})


@rotas.get("/cobranca/{token}", response_class=HTMLResponse)
def pagina(request: Request, token: str, db: Session = Depends(get_db)):
    if falhas_link.excedeu(chave_de_ip(request)):
        return _indisponivel(request, 429)
    c = _da_pagina(request, db, token)
    if c is None:
        return _indisponivel(request, 404)
    if not request.session.get("usuario_id"):  # a equipe abrindo para conferir não conta
        c.visualizacoes = (c.visualizacoes or 0) + 1
        c.vista_em = c.vista_em or datetime.now()
        db.commit()
    recebedor = cb.recebedor_de(db, c)
    numero = whatsapp_agencia(db)
    comprovante = link_whatsapp(numero, f"Olá! Paguei a cobrança nº {c.numero} ({settings.agencia_nome}). "
                                        "Segue o comprovante.") if numero else ""
    resposta = templates.TemplateResponse(request, "cobranca_pagina.html", {
        "c": c, "agencia": settings.agencia_nome, "recebedor": recebedor, "codigo": cb.codigo_pix(db, c),
        "instrucoes": cb.ler_config(db)["instrucoes"], "comprovante": comprovante,
        "linha_boleto": cb.linha_escrita(c.boleto_linha), "site": endereco_site(request), "dia": date.today()})
    resposta.headers.update(CABECALHOS_PAGINA)
    return resposta
