"""Manager → Cartões: os cartões da agência, a fatura de cada um, as parcelas futuras, os lançamentos à mão e a
importação do arquivo da fatura (26/12/2026). As regras ficam em app/mvo/cartoes.py."""
from __future__ import annotations

import base64
import csv
import io
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import Usuario
from ..models_mvo import Cartao, ImportacaoCartao, LancamentoCartao, ReembolsoTaxa
from ..mvo import cartoes as regras
from ..mvo.contas import ErroMVO, registrar
from ..web import avisar, exigir, ip_de, ler_data, ler_inteiro, ler_numero, render, voltar

rotas = APIRouter()
pode = exigir("milhas_ver", "custos", "milhas_operar")     # Gestor e Administrador


def _cartao(db: Session, cartao_id: int) -> Cartao:
    cartao = db.get(Cartao, cartao_id)
    if cartao is None:
        raise HTTPException(404)
    return cartao


def _erro(request: Request, db: Session, erro: Exception, para: str):
    db.rollback()
    avisar(request, str(erro), "erro")
    return voltar(para)


@rotas.get("/cartoes", response_class=HTMLResponse)
def lista(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    paineis = regras.paineis(db)
    inativos = db.scalars(select(Cartao).where(Cartao.ativo.is_(False)).order_by(Cartao.nome)).all()
    totais = {"atual": round(sum(p.total_atual for p in paineis if p.cartao.credito), 2),
              "futuras": round(sum(p.futuras for p in paineis), 2),
              "aberto": round(sum(p.em_aberto for p in paineis), 2),
              "ano": round(sum(p.no_ano for p in paineis), 2)}
    return render(request, "mvo/cartoes.html", usuario, pagina="cartoes", paineis=paineis, inativos=inativos,
                  totais=totais, categorias=regras.categorias(db), ano=date.today().year, meses=regras.MESES)


@rotas.post("/cartoes/novo")
async def novo(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    form = await request.form()
    try:
        cartao = regras.gravar_cartao(db, None, form.get("nome"), form.get("final"), form.get("tipo"), form.get("banco"),
                                      ler_inteiro(form.get("fecha_dia")), ler_inteiro(form.get("vence_dia")))
    except ErroMVO as e:
        return _erro(request, db, e, "/cartoes#novo")
    registrar(db, usuario, "cartao_cadastro", cartao.rotulo, "Cadastrou o cartão", ip_de(request))
    db.commit()
    avisar(request, f"Cartão {cartao.rotulo} cadastrado.")
    return voltar(f"/cartoes/{cartao.id}")


@rotas.post("/cartoes/categorias")
async def salvar_categorias(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    form = await request.form()
    regras.gravar_categorias(db, form.get("categorias"))
    registrar(db, usuario, "cartao_categorias", "Categorias dos cartões", "Alterou as categorias", ip_de(request))
    db.commit()
    avisar(request, "Categorias salvas.")
    return voltar("/cartoes#categorias")


@rotas.get("/cartoes/{cartao_id:int}", response_class=HTMLResponse)
def ver(cartao_id: int, request: Request, venc: str = "", formato: str = "", db: Session = Depends(get_db),
        usuario: Usuario = Depends(pode)):
    cartao = _cartao(db, cartao_id)
    p = regras.painel(db, cartao)
    escolhida = ler_data(venc) if venc else None
    fatura = next((f for f in p.faturas if f.vencimento == escolhida), None) if escolhida else None
    if fatura is None:   # a atual; sem ela, a primeira em aberto; sem nenhuma, a última
        fatura = p.fatura_atual or next(iter(p.proximas), None) or (p.faturas[-1] if p.faturas else None)
    if formato == "csv" and fatura is not None:
        saida = io.StringIO()
        w = csv.writer(saida, delimiter=";")
        w.writerow(["Data da compra", "Lançamento", "Categoria", "Parcela", "Valor", "De onde veio"])
        for x in fatura.parcelas:
            l = x.lancamento
            w.writerow([l.data.strftime("%d/%m/%Y"), l.descricao, l.categoria or "", f"{x.numero}/{l.parcelas}",
                        f"{x.valor:.2f}".replace(".", ","), {"taxas": "emissão (taxas)", "parceiro": "emissão (parceiro)",
                                                              "arquivo": "arquivo", "manual": "manual"}.get(l.origem, l.origem)])
        nome = f"cartao-{cartao.final or cartao.id}-{fatura.vencimento.isoformat()}"   # só letras simples: o nome vai num cabeçalho
        return Response("\ufeff" + saida.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{nome}.csv"'})
    maior = max((f.total for f in p.proximas), default=0) or 1
    pendente = db.scalar(select(ImportacaoCartao).where(ImportacaoCartao.cartao_id == cartao.id)
                         .order_by(ImportacaoCartao.id.desc()))
    return render(request, "mvo/cartao.html", usuario, pagina="cartoes", c=cartao, p=p, fatura=fatura, maior=maior,
                  categorias=regras.categorias(db), hoje_iso=date.today().isoformat(), meses=regras.MESES,
                  pendente=pendente, venc_padrao=p.atual.isoformat())


@rotas.post("/cartoes/{cartao_id:int}")
async def editar(cartao_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    cartao = _cartao(db, cartao_id)
    form = await request.form()
    try:
        regras.gravar_cartao(db, cartao, form.get("nome"), form.get("final"), form.get("tipo"), form.get("banco"),
                             ler_inteiro(form.get("fecha_dia")), ler_inteiro(form.get("vence_dia")))
    except ErroMVO as e:
        return _erro(request, db, e, f"/cartoes/{cartao.id}#cadastro")
    cartao.ativo = form.get("ativo") == "true"
    registrar(db, usuario, "cartao_cadastro", cartao.rotulo, "Alterou o cadastro do cartão", ip_de(request))
    db.commit()
    avisar(request, "Cadastro do cartão salvo. As parcelas já lançadas continuam nas faturas em que estavam.")
    return voltar(f"/cartoes/{cartao.id}")


@rotas.post("/cartoes/{cartao_id:int}/lancar")
async def lancar(cartao_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    cartao = _cartao(db, cartao_id)
    form = await request.form()
    try:
        compra = ler_data(form.get("data"))
        if compra is None or compra > date.today():
            raise ErroMVO("Diga o dia da compra (não pode ser no futuro).")
        l = regras.lancar(db, cartao, compra, form.get("descricao"), ler_numero(form.get("valor")) or 0,
                          ler_inteiro(form.get("parcelas")) or 1, form.get("categoria"), "manual", None, usuario.nome,
                          ja_pagas=ler_inteiro(form.get("ja_pagas")) or 0)
    except ErroMVO as e:
        return _erro(request, db, e, f"/cartoes/{cartao.id}#lancar")
    registrar(db, usuario, "cartao_lancamento", cartao.rotulo,
              f"Lançou {l.descricao}: {regras._reais(l.valor_total)} em {l.parcelas}x", ip_de(request))
    db.commit()
    avisar(request, f"Lançado: {l.descricao}, {regras._reais(l.valor_total)}" + (f" em {l.parcelas}x." if l.parcelas > 1 else "."))
    return voltar(f"/cartoes/{cartao.id}")


@rotas.post("/cartoes/lancamentos/{lanc_id:int}/categoria")
async def categoria(lanc_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    l = db.get(LancamentoCartao, lanc_id)
    if l is None:
        raise HTTPException(404)
    form = await request.form()
    nome = str(form.get("categoria") or "").strip()[:60]
    l.categoria = nome if nome in regras.categorias(db) else None
    db.commit()
    if request.headers.get("x-requested-with") == "fetch":
        return Response(status_code=204)
    return voltar(str(form.get("volta") or f"/cartoes/{l.cartao_id}"))


@rotas.post("/cartoes/lancamentos/{lanc_id:int}/apagar")
async def apagar(lanc_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    l = db.get(LancamentoCartao, lanc_id)
    if l is None:
        raise HTTPException(404)
    cartao_id, descricao, valor = l.cartao_id, l.descricao, l.valor_total
    try:
        regras.apagar_lancamento(db, l)
    except ErroMVO as e:
        return _erro(request, db, e, f"/cartoes/{cartao_id}")
    registrar(db, usuario, "cartao_lancamento", db.get(Cartao, cartao_id).rotulo,
              f"Apagou {descricao}: {regras._reais(valor)}", ip_de(request))
    db.commit()
    avisar(request, "Lançamento apagado, com todas as parcelas dele.")
    return voltar(f"/cartoes/{cartao_id}")


@rotas.post("/cartoes/{cartao_id:int}/fatura/{acao}")
async def fatura(cartao_id: int, acao: str, request: Request, db: Session = Depends(get_db),
                 usuario: Usuario = Depends(pode)):
    cartao = _cartao(db, cartao_id)
    form = await request.form()
    venc = ler_data(form.get("vencimento"))
    para = f"/cartoes/{cartao.id}?venc={venc.isoformat() if venc else ''}"
    try:
        if venc is None or acao not in ("pagar", "reabrir"):
            raise ErroMVO("Fatura não encontrada.")
        if acao == "pagar":
            valor = regras.pagar_fatura(db, cartao, venc, usuario.nome, ler_data(form.get("dia")))
            texto = f"Fatura que vence em {venc:%d/%m/%Y} paga: {regras._reais(valor)}"
        else:
            regras.reabrir_fatura(db, cartao, venc)
            texto = f"Fatura que vence em {venc:%d/%m/%Y} reaberta"
    except ErroMVO as e:
        return _erro(request, db, e, para)
    registrar(db, usuario, "cartao_fatura", cartao.rotulo, texto, ip_de(request))
    db.commit()
    avisar(request, texto + ".")
    return voltar(para)


@rotas.post("/cartoes/{cartao_id:int}/importar")
async def importar(cartao_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    cartao = _cartao(db, cartao_id)
    form = await request.form()
    arquivo = form.get("arquivo")
    try:
        if arquivo is None or not getattr(arquivo, "filename", ""):
            raise ErroMVO("Escolha o arquivo da fatura.")
        venc = ler_data(form.get("vencimento")) or regras.vencimento_da_compra(cartao, date.today())
        dados = await arquivo.read()

        def com_ia(conteudo: bytes, mime: str):
            from .. import ia
            if not ia.configurada():
                raise ErroMVO("A leitura pela IA não está ligada. Mande a fatura em CSV, Excel ou OFX.")
            try:
                return ia.gerar_json([{"text": regras.INSTRUCOES_IA},
                                      {"inline_data": {"mime_type": mime, "data": base64.b64encode(conteudo).decode()}}],
                                     regras.ESQUEMA_IA, timeout=120)
            except Exception as erro:   # cota, rede, resposta estranha
                raise ErroMVO("A IA não conseguiu ler este arquivo agora. Mande a fatura em CSV, Excel ou OFX, que o "
                              "MVO lê sem a IA.") from erro

        linhas, leitura = regras.ler_arquivo(dados, arquivo.filename, arquivo.content_type or "", venc.year, com_ia)
        imp = regras.guardar_importacao(db, cartao, arquivo.filename, venc, linhas, leitura, usuario.nome)
    except ErroMVO as e:
        return _erro(request, db, e, f"/cartoes/{cartao.id}#importar")
    db.commit()
    return voltar(f"/cartoes/importacao/{imp.id}")


@rotas.get("/cartoes/importacao/{imp_id:int}", response_class=HTMLResponse)
def conferir(imp_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    imp = db.get(ImportacaoCartao, imp_id)
    if imp is None:
        raise HTTPException(404)
    linhas = regras.conferir_importacao(db, imp)
    return render(request, "mvo/cartao_importacao.html", usuario, pagina="cartoes", imp=imp, c=imp.cartao, linhas=linhas,
                  categorias=regras.categorias(db), novas=sum(1 for l in linhas if l["ja"] is None),
                  total=round(sum(l["valor"] for l in linhas), 2))


@rotas.post("/cartoes/importacao/{imp_id:int}")
async def gravar(imp_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    imp = db.get(ImportacaoCartao, imp_id)
    if imp is None:
        raise HTTPException(404)
    form = await request.form()
    cartao = imp.cartao
    if form.get("acao") == "cancelar":
        db.delete(imp)
        db.commit()
        avisar(request, "Importação cancelada. Nada foi gravado.")
        return voltar(f"/cartoes/{cartao.id}")
    validas = regras.categorias(db)
    escolhas, parcelas, vencimento = {}, {}, imp.vencimento
    for chave in form.getlist("linha"):
        if str(chave).isdigit():
            nome = str(form.get(f"categoria_{chave}") or "")
            escolhas[int(chave)] = nome if nome in validas else ""
            if f"parcela_{chave}" in form:          # o campo da tela: "3/10", ou vazio para compra à vista
                qual, total = regras.parcela_no_texto("", str(form.get(f"parcela_{chave}") or "").strip()[:9])
                parcelas[int(chave)] = (qual, total)
    try:
        novas = regras.gravar_importacao(db, imp, escolhas, usuario.nome, parcelas)
    except ErroMVO as e:
        return _erro(request, db, e, f"/cartoes/importacao/{imp_id}")
    registrar(db, usuario, "cartao_importacao", cartao.rotulo, f"Importou a fatura: {novas} lançamentos novos", ip_de(request))
    db.commit()
    avisar(request, f"{novas} lançamento{'s' if novas != 1 else ''} gravado{'s' if novas != 1 else ''} do arquivo.")
    return voltar(f"/cartoes/{cartao.id}?venc={vencimento.isoformat()}")


@rotas.post("/cartoes/reembolsos/{reembolso_id:int}/pagar")
def pagar_reembolso(reembolso_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    r = db.get(ReembolsoTaxa, reembolso_id)
    if r is None:
        raise HTTPException(404)
    try:
        regras.pagar_reembolso(db, r, usuario.nome)
    except ErroMVO as e:
        return _erro(request, db, e, "/negociacoes/pagamentos#taxas-dono")
    registrar(db, usuario, "reembolso_taxa", r.colaborador_nome or "dono da conta",
              f"Pagou as taxas da emissão {r.emissao.localizador or r.emissao_id}: {regras._reais(r.valor)}", ip_de(request))
    db.commit()
    avisar(request, f"Marcado como pago: {regras._reais(r.valor)}.")
    return voltar("/negociacoes/pagamentos#taxas-dono")
