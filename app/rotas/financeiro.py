"""Financeiro → A receber: quem deve (agências e clientes finais), o que falta de cada emissão e a baixa pelo
comprovante (print, foto ou PDF) lido pela IA. As regras ficam em app/mvo/financeiro.py."""
from __future__ import annotations

import json
import logging
from datetime import date, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import Usuario
from ..models_mvo import Emissao, Recebimento
from ..mvo import cobrancas as cb
from ..mvo import financeiro as fin
from ..mvo.contas import ErroMVO, registrar
from ..web import avisar, exigir, ip_de, ler_data, ler_numero, pode as tem_permissao, render, voltar

rotas = APIRouter()
pode = exigir("milhas_ver")          # qualquer pessoa do Manager vê quem deve e dá baixa (sempre com o comprovante)
MESES = ["janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto", "setembro", "outubro",
         "novembro", "dezembro"]
log = logging.getLogger(__name__)


def _admin(usuario: Usuario) -> bool:
    """O Administrador: vê o recebido no mês, confere no extrato, desfaz baixa e muda o início."""
    return tem_permissao(usuario, "pagamentos_aprovar")


def _so_admin(usuario: Usuario) -> None:
    if not _admin(usuario):
        raise HTTPException(403)


def _recebimento(db: Session, rec_id: int) -> Recebimento:
    rec = db.get(Recebimento, rec_id)
    if rec is None:
        raise HTTPException(404)
    return rec


def _link(devedor: str) -> str:
    from urllib.parse import quote

    return "/financeiro/devedor?d=" + quote(devedor, safe="")


def _ids(form, nome: str = "emissao") -> list[int]:
    return [int(v) for v in form.getlist(nome) if str(v).isdigit()]


@rotas.get("/financeiro", response_class=HTMLResponse)
def tela(request: Request, ver: str = "", q: str = "", db: Session = Depends(get_db),
         usuario: Usuario = Depends(pode)):
    hoje = date.today()
    todos = fin.titulos(db, hoje)
    devedores = fin.agrupar(todos)
    ver = ver if ver in ("agencias", "clientes", "vencidos", "hoje") else ""
    lista = [d for d in devedores if
             (ver != "agencias" or d.tipo == "agencia") and (ver != "clientes" or d.tipo == "cliente")
             and (ver != "vencidos" or d.vencido) and (ver != "hoje" or d.vence_hoje)]
    busca = fin._liso(q)
    if busca:
        lista = [d for d in lista if busca in fin._liso(d.nome)
                 or any(busca in fin._liso(t.emissao.localizador) for t in d.titulos)]
    admin = _admin(usuario)
    return render(request, "mvo/financeiro.html", usuario, pagina="financeiro", devedores=lista, resumo=fin.resumo(todos),
                  ver=ver, q=q, hoje=hoje, admin=admin, link=_link, conf=fin.configuracao(db),
                  recebido=fin.recebido_no_mes(db, hoje.year, hoje.month) if admin else None,
                  mes_nome=MESES[hoje.month - 1], a_confirmar=fin.recebimentos(db, status=("conferir",)),
                  tem_recebedor=bool(cb.ler_config(db)["recebedores"]), pode_configurar=tem_permissao(usuario, "milhas_operar"),
                  fora=fin.fora_do_periodo(db), meses=MESES)


@rotas.get("/financeiro/devedor", response_class=HTMLResponse)
def tela_devedor(request: Request, d: str = "", db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    hoje = date.today()
    todos = fin.titulos(db, hoje, d, so_abertos=False)
    if not todos:
        avisar(request, "Não há emissões a receber deste nome.", "erro")
        return voltar("/financeiro")
    abertos = [t for t in todos if t.aberto]
    grupo = fin.agrupar(todos)[0]
    return render(request, "mvo/financeiro_devedor.html", usuario, pagina="financeiro", devedor=grupo, abertos=abertos,
                  pagos=[t for t in todos if not t.aberto][-30:], hoje=hoje, admin=_admin(usuario), d=d,
                  recebimentos=fin.recebimentos(db, d), credito=fin.creditos(db, d),
                  tem_recebedor=bool(cb.ler_config(db)["recebedores"]), descricao=cb.descricao_da_emissao,
                  padrao=fin.vencimento_padrao)


async def _arquivo(db: Session, form) -> tuple[bytes, str, dict]:
    """O comprovante enviado (a imagem reduzida; o PDF como veio) e o que a IA leu nele. Sem IA ou com a leitura
    falhando, a leitura volta vazia e uma pessoa preenche o valor e a data."""
    from .. import ia
    from .pagamentos_milhas import _imagem_para_leitura

    arquivo = form.get("comprovante")
    if arquivo is None or not hasattr(arquivo, "read"):
        raise ErroMVO("Anexe o comprovante (print, foto ou PDF).")
    bruto = await arquivo.read()
    if not bruto:
        raise ErroMVO("Anexe o comprovante (print, foto ou PDF).")
    if len(bruto) > fin.TAMANHO_MAX:
        raise ErroMVO("O comprovante precisa ter até 8 MB.")
    if bruto[:5] == b"%PDF-" or (arquivo.content_type or "") == "application/pdf":
        if bruto[:5] != b"%PDF-":
            raise ErroMVO("O arquivo não é um PDF de verdade.")
        dados, mime = bruto, "application/pdf"
    else:
        dados, mime = _imagem_para_leitura(bruto, arquivo.content_type)
        if not mime.startswith("image/"):
            raise ErroMVO("Anexe o comprovante como imagem (print ou foto) ou PDF.")
    lido = {"lido": False}
    if ia.configurada() and ia.cota_disponivel(db):
        try:
            lido = fin.ler_comprovante(dados, mime)
            ia.registrar_uso(db)
        except Exception as falha:   # cota, rede, resposta estranha: uma pessoa preenche
            log.warning("Financeiro: a leitura do comprovante falhou: %r", falha)
    return dados, mime, lido


@rotas.post("/financeiro/comprovante")
async def anexar(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    form = await request.form()
    devedor = str(form.get("d") or "")
    try:
        dados, mime, lido = await _arquivo(db, form)
        rec = fin.anexar(db, usuario.nome, devedor, dados, mime, lido, _ids(form))
    except ErroMVO as e:
        db.rollback()
        avisar(request, str(e), "erro")
        return voltar(_link(devedor) if devedor else "/financeiro")
    return _depois_de_anexar(request, db, usuario, rec, devedor)


def _depois_de_anexar(request: Request, db: Session, usuario: Usuario, rec: Recebimento, devedor: str):
    """O mesmo final para o comprovante anexado no devedor e no "Verificar comprovante"."""
    if rec.status == "ativo":
        registrar(db, usuario, "financeiro_baixa", f"recebimento {rec.numero}",
                  f"Baixa automática de R$ {rec.valor:.2f} de {rec.devedor_nome} (emissões "
                  f"{', '.join(str(i.emissao_id) for i in rec.itens)})", ip_de(request))
        db.commit()
        avisar(request, f"Baixa feita: {fin._reais(rec.valor)} de {rec.devedor_nome}. A IA leu o comprovante e os "
                        "quatro critérios bateram.")
        return voltar(_link(devedor))
    registrar(db, usuario, "financeiro_comprovante", f"recebimento {rec.numero}",
              f"Comprovante de {rec.devedor_nome} esperando confirmação", ip_de(request))
    db.commit()
    return voltar(f"/financeiro/recebimentos/{rec.id}")


@rotas.get("/financeiro/verificar", response_class=HTMLResponse)
def tela_verificar(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    from ..mvo import banco_pix
    return render(request, "mvo/verificar_comprovante.html", usuario, pagina="verificar_comprovante", v=None,
                  bancos=[banco_pix.BANCOS[q] for q in banco_pix.ligados(db)])


@rotas.post("/financeiro/verificar", response_class=HTMLResponse)
async def verificar(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    """Verificar comprovante: a IA lê e o banco confere. Não dá baixa nem guarda o arquivo."""
    import base64

    from ..mvo import banco_pix
    form = await request.form()
    try:
        dados, mime, lido = await _arquivo(db, form)
    except ErroMVO as e:
        avisar(request, str(e), "erro")
        return voltar("/financeiro/verificar")
    v = fin.verificar(db, lido)
    registrar(db, usuario, "financeiro_verificar", "comprovante",
              f"Verificou um comprovante: {v.titulo}" + (f" (R$ {lido['valor']:.2f})" if lido.get("valor") else ""),
              ip_de(request))
    db.commit()
    import hashlib

    arquivo = base64.b64encode(dados).decode()
    imagem = f"data:{mime};base64,{arquivo}" if mime.startswith("image/") else None
    token = _assinador().dumps({"h": hashlib.sha256(dados).hexdigest(), "m": mime, "lido": lido})
    sugestoes = fin.sugerir_devedores(db, lido) if lido.get("lido") else []
    return render(request, "mvo/verificar_comprovante.html", usuario, pagina="verificar_comprovante", v=v,
                  imagem=imagem, bancos=[banco_pix.BANCOS[q] for q in banco_pix.ligados(db)], arquivo=arquivo,
                  token=token, sugestoes=sugestoes, provavel=sugestoes[0][0].chave if sugestoes and sugestoes[0][1] >= 2 else "")


def _assinador():
    from itsdangerous import URLSafeTimedSerializer

    from ..config import settings
    return URLSafeTimedSerializer(settings.secret_key, salt="verificar-comprovante")


@rotas.post("/financeiro/verificar/baixa")
async def verificar_e_baixar(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    """Dar baixa com o comprovante que acabou de ser verificado: o arquivo volta na página e a leitura da IA vem
    assinada pelo MVO (não é lida de novo, nem pode ser trocada no navegador)."""
    import base64
    import hashlib

    from itsdangerous import BadData

    form = await request.form()
    devedor = str(form.get("d") or "")
    if not devedor:
        avisar(request, "Escolha quem pagou para dar a baixa.", "erro")
        return voltar("/financeiro/verificar")
    try:
        pacote = _assinador().loads(str(form.get("token") or ""), max_age=3 * 3600)
        dados = base64.b64decode(str(form.get("arquivo") or ""), validate=True)
    except (BadData, ValueError):
        avisar(request, "A verificação expirou: cole o comprovante de novo.", "erro")
        return voltar("/financeiro/verificar")
    if hashlib.sha256(dados).hexdigest() != pacote.get("h") or pacote.get("m") not in fin.MIMES:
        avisar(request, "O comprovante não é o mesmo que foi verificado: cole de novo.", "erro")
        return voltar("/financeiro/verificar")
    try:
        rec = fin.anexar(db, usuario.nome, devedor, dados, pacote["m"], pacote.get("lido") or {"lido": False})
    except ErroMVO as e:
        db.rollback()
        avisar(request, str(e), "erro")
        return voltar("/financeiro/verificar")
    return _depois_de_anexar(request, db, usuario, rec, devedor)


@rotas.get("/financeiro/recebimentos/{rec_id}", response_class=HTMLResponse)
def tela_recebimento(rec_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    rec = _recebimento(db, rec_id)
    hoje = date.today()
    abertos = fin.titulos(db, hoje, rec.devedor) if rec.status == "conferir" else []
    marcadas = fin._marcadas(rec.emissoes_marcadas)
    try:
        lido = json.loads(rec.lido or "{}")
    except ValueError:
        lido = {}
    return render(request, "mvo/financeiro_recebimento.html", usuario, pagina="financeiro", rec=rec, lido=lido,
                  abertos=abertos, marcadas=marcadas or [t.emissao.id for t in abertos], hoje=hoje, admin=_admin(usuario),
                  pendencias=(rec.pendencias or "").splitlines(), voltar_para=_link(rec.devedor),
                  descricao=cb.descricao_da_emissao, total_aberto=round(sum(t.falta for t in abertos), 2),
                  inter_ligado=fin.banco.configurado(db))   # algum banco ligado


@rotas.get("/financeiro/recebimentos/{rec_id}/arquivo")
def arquivo(rec_id: int, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    rec = _recebimento(db, rec_id)
    extensao = {"application/pdf": "pdf", "image/png": "png", "image/webp": "webp"}.get(rec.mime, "jpg")
    return Response(rec.arquivo, media_type=rec.mime, headers={
        "Content-Disposition": f'inline; filename="comprovante-{rec.numero}.{extensao}"',
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox"})


@rotas.post("/financeiro/recebimentos/{rec_id}/confirmar")
async def confirmar(rec_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    rec = _recebimento(db, rec_id)
    form = await request.form()
    try:
        fin.confirmar(db, rec, usuario.nome, ler_numero(form.get("valor")), ler_data(form.get("data")), _ids(form))
    except ErroMVO as e:
        db.rollback()
        avisar(request, str(e), "erro")
        return voltar(f"/financeiro/recebimentos/{rec_id}")
    registrar(db, usuario, "financeiro_baixa", f"recebimento {rec.numero}",
              f"Baixa confirmada de R$ {rec.valor:.2f} de {rec.devedor_nome} (emissões "
              f"{', '.join(str(i.emissao_id) for i in rec.itens)}); pendências: {(rec.pendencias or 'nenhuma')[:300]}",
              ip_de(request))
    db.commit()
    sobra = f" Sobraram {fin._reais(rec.sobra)} sem emissão para abater." if rec.sobra >= 0.01 else ""
    avisar(request, f"Baixa confirmada.{sobra}")
    return voltar(_link(rec.devedor))


@rotas.post("/financeiro/recebimentos/{rec_id}/descartar")
def descartar(rec_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    rec = _recebimento(db, rec_id)
    try:
        fin.descartar(db, rec, usuario.nome)
    except ErroMVO as e:
        db.rollback()
        avisar(request, str(e), "erro")
        return voltar(f"/financeiro/recebimentos/{rec_id}")
    registrar(db, usuario, "financeiro_descartar", f"recebimento {rec.numero}", f"Comprovante de {rec.devedor_nome} descartado",
              ip_de(request))
    db.commit()
    avisar(request, "Comprovante descartado: nada foi baixado.")
    return voltar(_link(rec.devedor))


@rotas.post("/financeiro/recebimentos/{rec_id}/desfazer")
async def desfazer(rec_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    _so_admin(usuario)
    rec = _recebimento(db, rec_id)
    form = await request.form()
    try:
        fin.estornar(db, rec, usuario.nome, str(form.get("motivo") or ""))
    except ErroMVO as e:
        db.rollback()
        avisar(request, str(e), "erro")
        return voltar(f"/financeiro/recebimentos/{rec_id}")
    registrar(db, usuario, "financeiro_desfazer", f"recebimento {rec.numero}",
              f"Baixa de R$ {rec.valor:.2f} de {rec.devedor_nome} desfeita: {rec.motivo_estorno}", ip_de(request))
    db.commit()
    avisar(request, "Baixa desfeita: as emissões voltaram a dever.")
    return voltar(_link(rec.devedor))


@rotas.post("/financeiro/recebimentos/{rec_id}/banco")
def no_banco(rec_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    rec = _recebimento(db, rec_id)
    try:
        conf = fin.conferir_no_banco(db, rec)
    except ErroMVO as e:
        avisar(request, str(e), "erro")
        return voltar(f"/financeiro/recebimentos/{rec_id}")
    registrar(db, usuario, "financeiro_banco", f"recebimento {rec.numero}", f"Conferência no Inter: {conf.situacao}",
              ip_de(request))
    db.commit()
    avisar(request, conf.texto, "ok" if conf.confirmado else ("alerta" if conf.situacao == "erro" else "erro"))
    return voltar(f"/financeiro/recebimentos/{rec_id}")


@rotas.post("/financeiro/recebimentos/{rec_id}/extrato")
async def no_extrato(rec_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    _so_admin(usuario)
    rec = _recebimento(db, rec_id)
    form = await request.form()
    fin.conferir_no_extrato(db, rec, usuario.nome, str(form.get("conferido") or "1") == "1")
    db.commit()
    destino = str(form.get("volta") or "")
    return voltar(destino if destino.startswith("/financeiro") else "/financeiro/recebidos")


@rotas.get("/financeiro/recebidos", response_class=HTMLResponse)
def tela_recebidos(request: Request, mes: str = "", db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    """As baixas do mês, para o Administrador conferir uma a uma no extrato do banco."""
    _so_admin(usuario)
    hoje = date.today()
    try:
        ano, numero = (int(p) for p in mes.split("-"))
        date(ano, numero, 1)
    except ValueError:
        ano, numero = hoje.year, hoje.month
    recs = [r for r in fin.recebimentos(db, status=("ativo", "estornado"), limite=2000)
            if r.data and (r.data.year, r.data.month) == (ano, numero)]
    anterior = (ano - (numero == 1), 12 if numero == 1 else numero - 1)
    seguinte = (ano + (numero == 12), numero % 12 + 1)
    return render(request, "mvo/financeiro_recebidos.html", usuario, pagina="financeiro", recs=recs,
                  recebido=fin.recebido_no_mes(db, ano, numero), mes_nome=f"{MESES[numero - 1]} de {ano}",
                  mes_iso=f"{ano:04d}-{numero:02d}", mes_anterior=f"{anterior[0]:04d}-{anterior[1]:02d}",
                  mes_seguinte=f"{seguinte[0]:04d}-{seguinte[1]:02d}" if seguinte <= (hoje.year, hoje.month) else "",
                  link=_link)


@rotas.post("/financeiro/emissoes/{emissao_id}/vencimento")
async def vencimento(emissao_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    emissao = db.get(Emissao, emissao_id)
    if emissao is None:
        raise HTTPException(404)
    form = await request.form()
    destino = _link(str(form.get("d") or "")) if form.get("d") else "/financeiro"
    try:
        dia = ler_data(form.get("vencimento"))
        fin.mudar_vencimento(db, emissao, dia)
    except ErroMVO as e:
        db.rollback()
        avisar(request, str(e), "erro")
        return voltar(destino)
    registrar(db, usuario, "financeiro_vencimento", f"emissão {emissao.id}",
              f"Vencimento do pagamento: {dia:%d/%m/%Y}" if dia else "Vencimento do pagamento voltou ao padrão", ip_de(request))
    db.commit()
    avisar(request, "Vencimento salvo.")
    return voltar(destino)


@rotas.post("/financeiro/config")
async def config(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    _so_admin(usuario)
    form = await request.form()
    try:
        fin.salvar_configuracao(db, ler_data(form.get("inicio")))
    except ErroMVO as e:
        db.rollback()
        avisar(request, str(e), "erro")
        return voltar("/financeiro#regras")
    registrar(db, usuario, "financeiro_config", "config", f"Início do Financeiro: {form.get('inicio')}", ip_de(request))
    db.commit()
    avisar(request, "Início salvo.")
    return voltar("/financeiro#regras")


# ---------------------------------------------------------------- conferência do ano (extrato OFX)

FILTROS_CONFERENCIA = {"": "Para decidir", "provavel": "Para confirmar", "nao_encontrada": "Não encontradas",
                       "encontrada": "Encontradas", "paga_manual": "Pagas por outro meio", "a_receber": "Mandadas para A receber",
                       "todas": "Todas", "entradas": "Entradas sem emissão"}


@rotas.get("/financeiro/conferencia", response_class=HTMLResponse)
def tela_conferencia(request: Request, ver: str = "", mes: str = "", q: str = "", db: Session = Depends(get_db),
                     usuario: Usuario = Depends(pode)):
    """A conferência do ano (só o Administrador): as emissões de antes do início cruzadas com o extrato OFX."""
    _so_admin(usuario)
    mes = int(mes) if mes.strip().isdigit() else 0     # o filtro pode chegar em branco
    from ..mvo import conferencia_ano as ca

    p = ca.painel(db)
    ver = ver if ver in FILTROS_CONFERENCIA else ""
    linhas = p["linhas"]
    if ver == "":
        linhas = [ln for ln in linhas if ln.situacao in ("provavel", "nao_encontrada")]
    elif ver not in ("todas", "entradas"):
        linhas = [ln for ln in linhas if ln.situacao == ver]
    if 1 <= mes <= 12:
        linhas = [ln for ln in linhas if ln.item.dia.month == mes]
    busca = fin._liso(q)
    if busca:
        linhas = [ln for ln in linhas if busca in fin._liso(ln.item.devedor_nome) or busca in fin._liso(ln.item.emissao.localizador)
                  or busca in fin._liso(" ".join(f"{l.nome or ''} {l.memo or ''}" for l in ln.lancamentos))]
    linhas.sort(key=lambda ln: ({"provavel": 0, "nao_encontrada": 1}.get(ln.situacao, 2), ln.item.dia, ln.item.emissao.id))
    entradas = p["livres"]
    if ver == "entradas":
        if 1 <= mes <= 12:
            entradas = [l for l in entradas if l.data.month == mes]
        if busca:
            entradas = [l for l in entradas if busca in fin._liso(f"{l.nome or ''} {l.memo or ''}")]
    pendentes = p["totais"]["provavel"]["emissoes"] + p["totais"]["nao_encontrada"]["emissoes"]
    mostradas = [] if ver == "entradas" else linhas[:150]
    ca.sugerir(p, mostradas)
    from ..mvo import banco_pix

    inter = {"ligado": banco_pix.inter_tem_extrato(db), "configurado": banco_pix.configurado(db, "inter"),
             "de": (p["inicio"] - timedelta(days=ca.ANTES)).isoformat(), "ate": date.today().isoformat()}
    return render(request, "mvo/financeiro_conferencia.html", usuario, pagina="financeiro", p=p, ver=ver, mes=mes, q=q,
                  inter=inter,
                  linhas=mostradas, mais=max(len(linhas) - 150, 0), entradas=entradas[:300], filtros=FILTROS_CONFERENCIA,
                  meses=MESES, pendentes=pendentes, link=_link)


def _voltar_conferencia(form) -> RedirectResponse:
    from urllib.parse import urlencode

    partes = {k: str(form.get(k)) for k in ("ver", "mes", "q") if form.get(k)}
    ancora = f"#e{form.get('ancora')}" if str(form.get("ancora") or "").isdigit() else ""
    return voltar("/financeiro/conferencia" + (("?" + urlencode(partes)) if partes else "") + ancora)


@rotas.post("/financeiro/conferencia/extrato")
async def conferencia_extrato(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    """Um ou mais arquivos OFX (uma conta por arquivo, ou vários meses da mesma conta)."""
    _so_admin(usuario)
    from ..mvo import conferencia_ano as ca

    form = await request.form()
    arquivos = [a for a in form.getlist("extrato") if hasattr(a, "read")]
    if not arquivos:
        avisar(request, "Escolha o arquivo OFX do extrato.", "erro")
        return voltar("/financeiro/conferencia")
    feitos, erros = [], []
    for arquivo in arquivos[:24]:
        nome = (getattr(arquivo, "filename", "") or "extrato.ofx")[:160]
        try:
            dados = await arquivo.read()
            reg = ca.importar(db, dados, nome, usuario.nome)
            db.commit()
            feitos.append(reg)
            registrar(db, usuario, "financeiro_extrato", reg.conta,
                      f"Extrato {nome}: {reg.entradas} entradas novas, {reg.repetidas} repetidas"
                      + (f", de {reg.inicio:%d/%m/%Y} a {reg.fim:%d/%m/%Y}" if reg.inicio and reg.fim else ""), ip_de(request))
            db.commit()
        except ErroMVO as e:
            db.rollback()
            erros.append(f"{nome}: {e}")
        except Exception:   # arquivo estranho: não derruba os outros
            db.rollback()
            log.exception("Conferência: falha ao importar %s", nome)
            erros.append(f"{nome}: não consegui ler este arquivo.")
    if feitos:
        p = ca.painel(db)
        t = p["totais"]
        avisar(request, f"{len(feitos)} extrato{'s' if len(feitos) != 1 else ''} importado{'s' if len(feitos) != 1 else ''} "
                        f"({sum(r.entradas for r in feitos)} entradas novas). Encontradas: {t['encontrada']['emissoes']}; "
                        f"para confirmar: {t['provavel']['emissoes']}; não encontradas: {t['nao_encontrada']['emissoes']}.")
    for erro in erros:
        avisar(request, erro, "erro")
    return voltar("/financeiro/conferencia")


@rotas.post("/financeiro/conferencia/inter")
async def conferencia_puxar_inter(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    """Puxa as entradas da conta do Banco Inter pela integração (no lugar do arquivo OFX)."""
    _so_admin(usuario)
    from ..mvo import conferencia_ano as ca

    form = await request.form()
    try:
        inicio = date.fromisoformat(str(form.get("de") or ""))
        fim = date.fromisoformat(str(form.get("ate") or ""))
    except ValueError:
        avisar(request, "Escolha o primeiro e o último dia do período.", "erro")
        return voltar("/financeiro/conferencia#extratos")
    try:
        r = ca.importar_do_inter(db, inicio, fim, usuario.nome)
        db.commit()
    except ErroMVO as e:
        db.rollback()
        avisar(request, str(e), "erro")
        return voltar("/financeiro/conferencia#extratos")
    registrar(db, usuario, "financeiro_extrato", r["registro"].conta,
              f"Extrato do Inter de {r['inicio']:%d/%m/%Y} a {r['fim']:%d/%m/%Y}: {r['novas']} entradas novas"
              + (f", {r['repetidas']} que já estavam no OFX" if r["repetidas"] else ""), ip_de(request))
    db.commit()
    t = ca.painel(db)["totais"]
    avisar(request, f"Extrato do Inter de {r['inicio']:%d/%m/%Y} a {r['fim']:%d/%m/%Y}: {r['novas']} "
                    f"entrada{'s' if r['novas'] != 1 else ''} nova{'s' if r['novas'] != 1 else ''}"
                    + (f" ({r['repetidas']} já estavam no OFX)" if r["repetidas"] else "")
                    + f". Encontradas: {t['encontrada']['emissoes']}; para confirmar: {t['provavel']['emissoes']}; "
                      f"não encontradas: {t['nao_encontrada']['emissoes']}."
                    + (f" {r['aviso']}" if r["aviso"] else ""), "alerta" if r["aviso"] else "ok")
    return voltar("/financeiro/conferencia#extratos")


@rotas.post("/financeiro/conferencia/extrato/{extrato_id}/apagar")
def conferencia_apagar_extrato(extrato_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    _so_admin(usuario)
    from ..models_mvo import ExtratoImportado
    from ..mvo import conferencia_ano as ca

    reg = db.get(ExtratoImportado, extrato_id)
    if reg is None:
        raise HTTPException(404)
    nome, conta = reg.arquivo_nome, reg.conta
    ca.apagar_extrato(db, reg)
    registrar(db, usuario, "financeiro_extrato_apagar", conta, f"Extrato {nome} tirado da conferência", ip_de(request))
    db.commit()
    avisar(request, f"Extrato {nome} tirado. O cruzamento foi refeito.")
    return voltar("/financeiro/conferencia#extratos")


@rotas.post("/financeiro/conferencia/{emissao_id}/{acao}")
async def conferencia_decidir(emissao_id: int, acao: str, request: Request, db: Session = Depends(get_db),
                              usuario: Usuario = Depends(pode)):
    """O que o Administrador decide sobre uma emissão: é esta entrada, não é, escolher a entrada, pago por outro
    meio, mandar para A receber ou desfazer."""
    _so_admin(usuario)
    from ..mvo import conferencia_ano as ca

    form = await request.form()
    textos = {"confirmar": "Confirmada no extrato", "recusar": "Entrada sugerida recusada", "vincular": "Entrada escolhida",
              "outro-meio": "Paga por outro meio", "a-receber": "Mandada para A receber", "desfazer": "Decisão desfeita"}
    if acao not in textos:
        raise HTTPException(404)
    try:
        if acao == "confirmar":
            ca.confirmar(db, emissao_id, usuario.nome)
        elif acao == "recusar":
            ca.recusar(db, emissao_id, usuario.nome)
        elif acao == "vincular":
            ca.vincular(db, emissao_id, _ids(form, "lancamento"), usuario.nome)
        elif acao == "outro-meio":
            ca.paga_por_outro_meio(db, emissao_id, usuario.nome, str(form.get("motivo") or ""))
        elif acao == "a-receber":
            ca.mandar_para_a_receber(db, emissao_id, usuario.nome)
        else:
            ca.desfazer(db, emissao_id)
    except ErroMVO as e:
        db.rollback()
        avisar(request, str(e), "erro")
        return _voltar_conferencia(form)
    detalhe = textos[acao] + (f": {form.get('motivo')}" if acao == "outro-meio" else "")
    registrar(db, usuario, "financeiro_conferencia", f"emissão {emissao_id}", detalhe[:300], ip_de(request))
    db.commit()
    if acao == "a-receber":
        avisar(request, "Mandada para A receber: agora aparece como dívida do devedor.")
    else:
        avisar(request, textos[acao] + ".")
    return _voltar_conferencia(form)


@rotas.post("/financeiro/conferencia/entrada/{lancamento_id}/ignorar")
async def conferencia_ignorar(lancamento_id: int, request: Request, db: Session = Depends(get_db),
                              usuario: Usuario = Depends(pode)):
    """Uma entrada que não é de emissão (repasse de cartão, transferência entre contas): sai das sugestões."""
    _so_admin(usuario)
    from ..mvo import conferencia_ano as ca

    form = await request.form()
    ignorar = str(form.get("voltar") or "") != "1"
    try:
        ca.ignorar_entrada(db, lancamento_id, ignorar)
    except ErroMVO as e:
        db.rollback()
        avisar(request, str(e), "erro")
        return _voltar_conferencia(form)
    registrar(db, usuario, "financeiro_conferencia", f"entrada {lancamento_id}",
              "Entrada marcada como não sendo de emissão" if ignorar else "Entrada voltou para o cruzamento", ip_de(request))
    db.commit()
    avisar(request, "Entrada tirada das sugestões." if ignorar else "Entrada voltou para o cruzamento.")
    return _voltar_conferencia(form)


@rotas.get("/financeiro/conferencia/planilha.xlsx")
def conferencia_planilha(db: Session = Depends(get_db), usuario: Usuario = Depends(pode)):
    """A conferência inteira em planilha, para a auditoria: uma linha por emissão e as entradas sem emissão."""
    _so_admin(usuario)
    from ..mvo import conferencia_ano as ca

    dados = ca.planilha(db)
    return Response(dados, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="conferencia-do-ano.xlsx"'})
