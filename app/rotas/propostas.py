"""Propostas de viagem: lista, nova, editor (com a prévia ao lado), hotéis sugeridos, prints de voo lidos pela IA, PDF,
Word e a página do cliente (/proposta/<código>, aberta sem login).

Segurança da página do cliente: endereço com código aleatório de 144 bits; mostra só a proposta (sem telefone, e-mail
ou documento do cliente); sem scripts, sem cache, sem indexação e sem abrir dentro de outro site; link errado repetido
do mesmo endereço passa a receber "muitas tentativas".
"""
from __future__ import annotations

import io
import logging
import re
from datetime import date, datetime

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, Response
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from .. import ia
from ..config import settings
from ..database import get_db
from ..limite import Limitador
from ..models import Cliente, ImagemProposta, PropostaViagem, Usuario
from ..propostas import dados as d
from ..propostas import servico as sv
from ..servicos import link_whatsapp, whatsapp_agencia
from ..web import avisar, chave_de_ip, endereco_site, exigir, ler_data, render, templates, voltar

log = logging.getLogger(__name__)
rotas = APIRouter()
pode_alertas = exigir("alertas")
TOKEN_VALIDO = re.compile(r"[A-Za-z0-9_-]{20,64}")
falhas_link = Limitador(maximo=30, janela=15 * 60)
CABECALHOS_PAGINA = {
    "Cache-Control": "no-store",
    "X-Robots-Tag": "noindex, nofollow, noarchive",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": (
        "default-src 'none'; img-src 'self'; style-src 'self' https://fonts.googleapis.com; "
        "font-src https://fonts.gstatic.com; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
}
MAX_ARQUIVO = 15 * 1024 * 1024


def _proposta(db: Session, proposta_id: int) -> PropostaViagem:
    p = db.get(PropostaViagem, proposta_id)
    if p is None:
        raise HTTPException(404, "Proposta não encontrada")
    return p


def _cliente_id(valor: str | None) -> int | None:
    """Aceita "12" ou "Maria Souza (#12)" (o que a lista de sugestões põe no campo)."""
    achado = re.search(r"#?(\d+)\)?\s*$", valor or "")
    return int(achado.group(1)) if achado else None


def _jpeg(dados: bytes, cache: str = "private, max-age=86400") -> Response:
    return Response(dados, media_type="image/jpeg", headers={"Cache-Control": cache})


def _numero_br(valor: float | None) -> str:
    """Valor para o campo da tela: 11530 → "11.530"; 2815.5 → "2.815,50"."""
    return d.dinheiro(valor).removeprefix("R$ ") if valor is not None else ""


def link_publico(request: Request, p: PropostaViagem) -> str:
    return f"{endereco_site(request)}/proposta/{p.token}"


def _resumo(c: dict) -> dict:
    """Para o topo da página: período da viagem, noites, quantos hotéis e o valor por pessoa."""
    quadros = d.resumo(c)
    return {"quadros": [q for q in quadros if q["valor"]], **{q["chave"]: q["valor"] for q in quadros}}


def _contexto_pagina(db: Session, request: Request, p: PropostaViagem, base_imagem: str, publica: bool) -> dict:
    c = sv.conteudo(p)
    numero = whatsapp_agencia(db)
    mensagem = f"Olá! Vi a proposta \"{c['titulo']}\" e quero conversar."
    return {"v": d.vista(c), "resumo": _resumo(c), "base_imagem": base_imagem, "publica": publica,
            "agencia": settings.agencia_nome, "whatsapp": link_whatsapp(numero, mensagem) if numero else "",
            "pdf": f"/proposta/{p.token}.pdf" if publica else f"/propostas/{p.id}.pdf",
            "data": p.atualizado_em, "site": endereco_site(request)}


# ---------------------------------------------------------------- lista e nova


@rotas.get("/propostas", response_class=HTMLResponse)
def lista(request: Request, q: str = "", status: str = "", db: Session = Depends(get_db),
          usuario: Usuario = Depends(pode_alertas)):
    consulta = select(PropostaViagem).order_by(PropostaViagem.atualizado_em.desc()).limit(200)
    if status in d.STATUS:
        consulta = consulta.where(PropostaViagem.status == status)
    termo = q.strip()[:60]
    if termo:
        consulta = consulta.outerjoin(Cliente).where(or_(PropostaViagem.titulo.ilike(f"%{termo}%"),
                                                         Cliente.nome.ilike(f"%{termo}%")))
    propostas = db.scalars(consulta).all()
    return render(request, "propostas.html", usuario, propostas=propostas, q=termo, status=status,
                  nomes_status=d.STATUS, conteudos={p.id: sv.conteudo(p) for p in propostas}, resumo=_resumo)


@rotas.get("/propostas/nova", response_class=HTMLResponse)
def tela_nova(request: Request, cliente: str = "", db: Session = Depends(get_db),
              usuario: Usuario = Depends(pode_alertas)):
    cli = db.get(Cliente, _cliente_id(cliente)) if _cliente_id(cliente) else None
    clientes = db.execute(select(Cliente.id, Cliente.nome).where(Cliente.ativo.is_(True)).order_by(Cliente.nome)).all()
    return render(request, "proposta_nova.html", usuario, cliente=cli, clientes=clientes, pagina="propostas")


@rotas.post("/propostas/nova")
def criar(request: Request, cliente: str = Form(""), destinos: str = Form(""), pessoas: str = Form("2"),
          db: Session = Depends(get_db), usuario: Usuario = Depends(pode_alertas)):
    cli = db.get(Cliente, _cliente_id(cliente)) if _cliente_id(cliente) else None
    nome = cli.nome if cli else " ".join(re.sub(r"\(#\d+\)\s*$", "", cliente).split())[:120]
    destinos = " ".join(destinos.split())[:100]
    try:
        n = max(1, min(int(pessoas), 99))
    except ValueError:
        n = 2
    c = d.novo(f"Proposta de viagem: {destinos}" if destinos else "Proposta de viagem", nome, n)
    p = sv.criar(db, c, usuario.nome, cli.id if cli else None)
    db.commit()
    return voltar(f"/propostas/{p.id}")


# ---------------------------------------------------------------- PDF e Word (antes do editor: "12.pdf" não é uma proposta)


def _arquivo(db: Session, p: PropostaViagem, formato: str) -> Response:
    from ..propostas import pdf, word

    c = sv.conteudo(p)
    imagens = sv.imagens(db, p)
    nome = re.sub(r"[^A-Za-z0-9]+", "_", sv.sem_acento(c["titulo"])).strip("_")[:80] or "Proposta"
    if formato == "pdf":
        dados, tipo = pdf.gerar(c, imagens, settings.agencia_nome, whatsapp_agencia(db)), "application/pdf"
    else:
        dados = word.gerar(c, imagens, settings.agencia_nome, whatsapp_agencia(db))
        tipo = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    return Response(dados, media_type=tipo, headers={
        "Content-Disposition": f'attachment; filename="{nome}.{formato}"', "Cache-Control": "no-store"})


@rotas.get("/propostas/{proposta_id}.pdf")
def baixar_pdf(proposta_id: int, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_alertas)):
    return _arquivo(db, _proposta(db, proposta_id), "pdf")


@rotas.get("/propostas/{proposta_id}.docx")
def baixar_word(proposta_id: int, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_alertas)):
    return _arquivo(db, _proposta(db, proposta_id), "docx")


# ---------------------------------------------------------------- editor


@rotas.get("/propostas/{proposta_id}", response_class=HTMLResponse)
def editor(request: Request, proposta_id: int, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_alertas)):
    p = _proposta(db, proposta_id)
    c = sv.conteudo(p)
    imagens = sv.imagens(db, p)
    link = link_publico(request, p)
    telefone = p.cliente.telefone if p.cliente and p.cliente.telefone else ""
    primeiro = sv.primeiro_nome(c["cliente"])
    whatsapp = link_whatsapp(telefone, f"Olá{', ' + primeiro if primeiro else ''}! Segue a sua proposta de viagem: {link}") \
        if telefone else ""
    hoje = date.today()
    return render(request, "proposta_editor.html", usuario, p=p, c=c, imagens=imagens, link=link, whatsapp=whatsapp,
                  busca_hotel=_busca_hotel(c),
                  nomes_status=d.STATUS, tipos_trecho=d.TIPOS_TRECHO, reembolso=d.REEMBOLSO, br=_numero_br,
                  versao_trecho=d.versao_trecho, periodo_hotel=d.periodo_hotel,
                  total_linha=d.total_linha, contas=d.contas, dinheiro=d.dinheiro, noites=d.noites,
                  ia_ligada=ia.configurada(), hotel_google=bool(settings.serpapi_key), hoje=hoje,
                  limites={"grupos": d.MAX_GRUPOS, "trechos": d.MAX_TRECHOS, "hoteis": d.MAX_HOTEIS,
                           "tabelas": d.MAX_TABELAS, "linhas": d.MAX_LINHAS, "fotos": d.MAX_FOTOS,
                           "prints": d.MAX_PRINTS, "prints_obs": d.MAX_PRINTS_OBS, "imagens_linha": d.MAX_IMAGENS_LINHA,
                           "extras": d.MAX_EXTRAS, "imagens_extra": d.MAX_IMAGENS_EXTRA},
                  quadros=[{**q, "proprio": bool(c["resumo"][q["chave"]]["rotulo"] or c["resumo"][q["chave"]]["valor"] or not q["mostrar"])}
                           for q in d.resumo(c)],
                  servicos=d.SERVICOS_ADICIONAIS, pagina="propostas")


def _busca_hotel(c: dict) -> dict:
    """O que já vem preenchido na busca de hotéis: a cidade e a entrada seguem o último hotel ou a chegada da ida."""
    hoteis_ = [h for h in c["hoteis"]["itens"] if h["nome"]]
    if hoteis_:
        return {"cidade": hoteis_[-1]["cidade"], "entrada": hoteis_[-1]["saida"], "saida": ""}
    for g in c["voos"]["grupos"]:
        for t in g["trechos"]:
            if t["tipo"] in ("Ida", "Trecho") and (t["destino"] or t["data"]):
                return {"cidade": t["destino"], "entrada": t["chegada_data"] or t["data"], "saida": ""}
    return {"cidade": "", "entrada": "", "saida": ""}


def _mexer(c: dict, acao: str) -> dict:
    """As ações de estrutura do editor: adicionar, tirar e mover grupos, trechos, hotéis, tabelas, linhas e imagens."""
    c = d.copia(c)
    nome, *nums = acao.split(":")
    n = [int(x) for x in nums if x.isdigit()]
    grupos, hoteis_, tabelas = c["voos"]["grupos"], c["hoteis"]["itens"], c["valores"]["tabelas"]

    def ok(lista, i):
        return 0 <= i < len(lista)

    if nome == "grupo" and len(grupos) < d.MAX_GRUPOS:
        grupos.append({"titulo": "", "texto": "", "prints": [], "trechos": []})
    elif nome == "tirar_grupo" and n and ok(grupos, n[0]):
        grupos.pop(n[0])
    elif nome == "trecho" and n and ok(grupos, n[0]) and len(grupos[n[0]]["trechos"]) < d.MAX_TRECHOS:
        ts = grupos[n[0]]["trechos"]
        anterior = ts[-1] if ts else {}
        volta = bool(ts) and anterior.get("tipo") == "Ida"
        ts.append({"tipo": "Volta" if volta else ("Ida" if not ts else "Trecho"),
                   "origem": anterior.get("destino", "") if volta else "", "origem_codigo": anterior.get("destino_codigo", "") if volta else "",
                   "destino": anterior.get("origem", "") if volta else "", "destino_codigo": anterior.get("origem_codigo", "") if volta else ""})
    elif nome == "tirar_trecho" and len(n) == 2 and ok(grupos, n[0]) and ok(grupos[n[0]]["trechos"], n[1]):
        grupos[n[0]]["trechos"].pop(n[1])
    elif nome == "tirar_print" and len(n) == 2 and ok(grupos, n[0]) and ok(grupos[n[0]]["prints"], n[1]):
        grupos[n[0]]["prints"].pop(n[1])
    elif nome == "hotel" and len(hoteis_) < d.MAX_HOTEIS:
        anterior = hoteis_[-1] if hoteis_ else {}
        hoteis_.append({"cidade": anterior.get("cidade", ""), "entrada": anterior.get("saida", ""),
                        "quarto": anterior.get("quarto", ""), "regime": anterior.get("regime", ""),
                        "reembolsavel": anterior.get("reembolsavel", "")})
    elif nome == "tirar_hotel" and n and ok(hoteis_, n[0]):
        hoteis_.pop(n[0])
    elif nome in ("subir_hotel", "descer_hotel") and n and ok(hoteis_, n[0]):
        j = n[0] - 1 if nome == "subir_hotel" else n[0] + 1
        if ok(hoteis_, j):
            hoteis_[n[0]], hoteis_[j] = hoteis_[j], hoteis_[n[0]]
    elif nome == "mover_hotel" and len(n) == 2 and ok(hoteis_, n[0]) and ok(hoteis_, n[1]):
        hoteis_.insert(n[1], hoteis_.pop(n[0]))  # arrastar no editor: de uma posição para outra
    elif nome == "mover_foto" and len(n) == 3 and ok(hoteis_, n[0]) and ok(hoteis_[n[0]]["fotos"], n[1]) \
            and ok(hoteis_[n[0]]["fotos"], n[2]):
        fotos = hoteis_[n[0]]["fotos"]
        fotos.insert(n[2], fotos.pop(n[1]))
    elif nome == "mover_linha" and len(n) == 3 and ok(tabelas, n[0]) and ok(tabelas[n[0]]["linhas"], n[1]) \
            and ok(tabelas[n[0]]["linhas"], n[2]):
        linhas = tabelas[n[0]]["linhas"]  # só dentro do mesmo bloco (itens ou serviços adicionais)
        if bool(linhas[n[1]].get("adicional")) == bool(linhas[n[2]].get("adicional")):
            linhas.insert(n[2], linhas.pop(n[1]))
    elif nome == "extra" and len(c["extras"]) < d.MAX_EXTRAS:
        c["extras"].append({"titulo": "Seguro viagem" if not c["extras"] else "Serviço", "texto": "", "imagens": []})
    elif nome == "tirar_extra" and n and ok(c["extras"], n[0]):
        c["extras"].pop(n[0])
    elif nome in ("subir_extra", "descer_extra") and n and ok(c["extras"], n[0]):
        j = n[0] - 1 if nome == "subir_extra" else n[0] + 1
        if ok(c["extras"], j):
            c["extras"][n[0]], c["extras"][j] = c["extras"][j], c["extras"][n[0]]
    elif nome == "tirar_imagem_extra" and len(n) == 2 and ok(c["extras"], n[0]) and ok(c["extras"][n[0]]["imagens"], n[1]):
        c["extras"][n[0]]["imagens"].pop(n[1])
    elif nome == "tirar_foto" and len(n) == 2 and ok(hoteis_, n[0]) and ok(hoteis_[n[0]]["fotos"], n[1]):
        hoteis_[n[0]]["fotos"].pop(n[1])
    elif nome == "foto_primeiro" and len(n) == 2 and ok(hoteis_, n[0]) and ok(hoteis_[n[0]]["fotos"], n[1]):
        fotos = hoteis_[n[0]]["fotos"]
        fotos.insert(0, fotos.pop(n[1]))
    elif nome == "tabela" and len(tabelas) < d.MAX_TABELAS:
        tabelas.append({"titulo": "", "texto": "Valores em reais (R$).", "pessoas": 1, "linhas": [],
                        "rotulo_total": "Valor total (aéreo + hotel)"})
    elif nome == "tirar_tabela" and n and ok(tabelas, n[0]) and len(tabelas) > 1:
        tabelas.pop(n[0])
    elif nome == "linha" and n and ok(tabelas, n[0]) and len(tabelas[n[0]]["linhas"]) < d.MAX_LINHAS:
        tabelas[n[0]]["linhas"].append({"descricao": "", "por_pessoa": None, "pessoas": None})
    elif nome == "servico" and n and ok(tabelas, n[0]) and len(tabelas[n[0]]["linhas"]) < d.MAX_LINHAS:
        tabelas[n[0]]["linhas"].append({"descricao": "", "por_pessoa": None, "pessoas": None, "adicional": True})
    elif nome == "tirar_imagem_linha" and len(n) == 3 and ok(tabelas, n[0]) and ok(tabelas[n[0]]["linhas"], n[1]) \
            and ok(tabelas[n[0]]["linhas"][n[1]]["imagens"], n[2]):
        tabelas[n[0]]["linhas"][n[1]]["imagens"].pop(n[2])
    elif nome == "tirar_print_obs" and n and ok(c["observacoes_prints"], n[0]):
        c["observacoes_prints"].pop(n[0])
    elif nome in ("subir_linha", "descer_linha") and len(n) == 2 and ok(tabelas, n[0]) and ok(tabelas[n[0]]["linhas"], n[1]):
        linhas = tabelas[n[0]]["linhas"]   # troca com a vizinha do mesmo bloco (itens ou serviços adicionais)
        j = n[1] - 1 if nome == "subir_linha" else n[1] + 1
        if ok(linhas, j) and bool(linhas[j].get("adicional")) == bool(linhas[n[1]].get("adicional")):
            linhas[n[1]], linhas[j] = linhas[j], linhas[n[1]]
    elif nome == "tirar_linha" and len(n) == 2 and ok(tabelas, n[0]) and ok(tabelas[n[0]]["linhas"], n[1]):
        tabelas[n[0]]["linhas"].pop(n[1])
    elif nome == "montar_valores" and n and ok(tabelas, n[0]):
        return d.montar_valores(c, n[0])
    else:
        raise HTTPException(400, "Ação inválida")
    return d.normalizar(c)


@rotas.post("/propostas/{proposta_id}")
async def salvar(request: Request, proposta_id: int, db: Session = Depends(get_db),
                 usuario: Usuario = Depends(pode_alertas)):
    """O editor manda o conteúdo inteiro (JSON) a cada mudança; com `acao`, faz também a ação (e a tela recarrega)."""
    p = _proposta(db, proposta_id)
    try:
        corpo = await request.json()
    except ValueError:
        raise HTTPException(400, "Envio inválido") from None
    if not isinstance(corpo, dict):
        raise HTTPException(400, "Envio inválido")
    c = d.normalizar(corpo["conteudo"]) if isinstance(corpo.get("conteudo"), dict) else sv.conteudo(p)
    if corpo.get("status") in d.STATUS:
        p.status = corpo["status"]
    acao = str(corpo.get("acao") or "")
    aviso = ""
    if acao == "ia_textos":
        try:
            c = sv.escrever_textos(c)
            ia.registrar_uso(db)
            aviso = "Textos escritos pela IA. Confira antes de mandar."
        except sv.FalhaProposta as e:
            sv.gravar(p, c)
            db.commit()
            return JSONResponse({"erro": str(e)}, status_code=400)
    elif acao:
        c = _mexer(c, acao)
    sv.gravar(p, c)
    db.commit()
    if aviso:
        avisar(request, aviso)
    return {"ok": True, "recarregar": bool(acao), "atualizado": f"{p.atualizado_em:%H:%M}"}


@rotas.post("/propostas/{proposta_id}/excluir")
def excluir(request: Request, proposta_id: int, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_alertas)):
    p = _proposta(db, proposta_id)
    db.query(ImagemProposta).filter(ImagemProposta.proposta_id == p.id).delete()
    db.delete(p)
    db.commit()
    avisar(request, "Proposta excluída.")
    return voltar("/propostas")


@rotas.post("/propostas/{proposta_id}/novo-link")
def novo_link(request: Request, proposta_id: int, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_alertas)):
    from ..models import novo_token

    p = _proposta(db, proposta_id)
    p.token = novo_token()
    db.commit()
    avisar(request, "Link trocado: o link antigo parou de funcionar.")
    return voltar(f"/propostas/{p.id}")


# ---------------------------------------------------------------- hotéis


@rotas.post("/propostas/{proposta_id}/hoteis/sugerir")
def sugerir(proposta_id: int, cidade: str = Form(""), entrada: str = Form(""), saida: str = Form(""),
            pessoas: str = Form("2"), quartos: str = Form("1"), perto: str = Form(""), estrelas: str = Form(""),
            db: Session = Depends(get_db), usuario: Usuario = Depends(pode_alertas)):
    p = _proposta(db, proposta_id)
    try:
        n_pessoas, n_quartos = max(1, min(int(pessoas or 2), 20)), max(1, min(int(quartos or 1), 10))
        estrelas_min = int(estrelas) if estrelas.strip() else None
    except ValueError:
        return JSONResponse({"erro": "Confira o número de pessoas e de quartos."}, status_code=400)
    try:
        resultado = sv.sugerir_hoteis(db, p, cidade, ler_data(entrada), ler_data(saida), n_pessoas,
                                      perto=" ".join(perto.split())[:80], estrelas_min=estrelas_min, quartos=n_quartos)
    except sv.FalhaProposta as e:
        db.rollback()
        return JSONResponse({"erro": str(e)}, status_code=400)
    db.commit()
    return resultado


@rotas.post("/propostas/{proposta_id}/hoteis/adicionar")
def adicionar_hotel(request: Request, proposta_id: int, n: int = Form(...), db: Session = Depends(get_db),
                    usuario: Usuario = Depends(pode_alertas)):
    p = _proposta(db, proposta_id)
    try:
        c = sv.adicionar_hotel(db, p, sv.conteudo(p), n)
    except sv.FalhaProposta as e:
        db.rollback()
        return JSONResponse({"erro": str(e)}, status_code=400)
    sv.gravar(p, c)
    db.commit()
    guardadas = sv.sugestoes_guardadas(db, p) or {}
    nome = ((guardadas.get("hoteis") or [{}])[n] if n < len(guardadas.get("hoteis") or []) else {}).get("nome", "")
    return {"ok": True, "hotel": sv.posicao_do_hotel(c, d._t(nome, 120), guardadas.get("entrada", ""))}


# ---------------------------------------------------------------- imagens (fotos de hotel e prints de voo)


@rotas.post("/propostas/{proposta_id}/imagem")
def enviar_imagem(request: Request, proposta_id: int, destino: str = Form("auto"), arquivo: UploadFile = File(...),
                  ler: str = Form(""), db: Session = Depends(get_db), usuario: Usuario = Depends(pode_alertas)):
    """Um print ou foto. destino "auto" (a IA vê se é voo, hotel ou foto e põe no lugar), "print:0" (voos do 1º grupo)
    ou "hotel:2" (fotos e dados do 3º hotel). Com a IA ligada, lê o print; sem ela, guarda a imagem no destino."""
    p = _proposta(db, proposta_id)
    tipo, _, numero = destino.partition(":")
    valido = (tipo in ("hotel", "print", "extra", "extra_tabela") and numero.isdigit()) \
        or (tipo == "linha" and re.fullmatch(r"\d+:\d+", numero))
    if destino not in ("auto", "observacoes", "observacoes_tabela") and not valido:
        raise HTTPException(400, "Destino inválido")
    dados = arquivo.file.read(MAX_ARQUIVO + 1)
    if len(dados) > MAX_ARQUIVO:
        return JSONResponse({"erro": "A imagem passa de 15 MB. Mande uma menor."}, status_code=400)
    try:
        sv.preparar_imagem(dados)  # confere se é imagem antes de gastar a IA
    except sv.FalhaProposta as e:
        return JSONResponse({"erro": str(e)}, status_code=400)
    c = sv.conteudo(p)
    if destino == "observacoes":  # print nas observações: vai como está, no fim da proposta
        if len(c["observacoes_prints"]) >= d.MAX_PRINTS_OBS:
            return JSONResponse({"erro": f"As observações levam até {d.MAX_PRINTS_OBS} prints."}, status_code=400)
        c["observacoes_prints"].append(sv.guardar_imagem(db, p, dados, "print").id)
        sv.gravar(p, c)
        db.commit()
        return {"ok": True, "resumo": "Print nas observações"}
    if tipo in ("extra", "extra_tabela"):  # seguro e outros serviços: a imagem como está, ou a tabela dela em texto
        if int(numero) >= len(c["extras"]):
            raise HTTPException(404, "Item não encontrado")
        extra = c["extras"][int(numero)]
        if tipo == "extra":
            if len(extra["imagens"]) >= d.MAX_IMAGENS_EXTRA:
                return JSONResponse({"erro": f"Cada item leva até {d.MAX_IMAGENS_EXTRA} imagens."}, status_code=400)
            extra["imagens"].append(sv.guardar_imagem(db, p, dados, "print").id)
            resumo = f"Imagem em {extra['titulo'] or 'serviço'}"
        else:
            if not ia.configurada():
                return JSONResponse({"erro": "Para ler a tabela falta a chave da IA. Cole como imagem."}, status_code=400)
            try:
                linhas = sv.ler_tabela(dados, arquivo.content_type or "image/png")
                ia.registrar_uso(db)
            except sv.FalhaProposta as e:
                return JSONResponse({"erro": str(e)}, status_code=400)
            texto = "\n".join(" | ".join(l) if len(l) > 1 else l[0] for l in linhas)
            extra["texto"] = (extra["texto"] + "\n\n" if extra["texto"] else "") + texto
            resumo = f"Tabela lida: {len(linhas)} linhas em {extra['titulo'] or 'serviço'}. Confira os valores."
        sv.gravar(p, c)
        db.commit()
        return {"ok": True, "resumo": resumo}
    if destino == "observacoes_tabela":  # a IA transcreve a tabela do print para o texto das observações
        if not ia.configurada():
            return JSONResponse({"erro": "Para ler a tabela falta a chave da IA. Cole a imagem em “Print nas observações”."},
                                status_code=400)
        try:
            linhas = sv.ler_tabela(dados, arquivo.content_type or "image/png")
            ia.registrar_uso(db)
        except sv.FalhaProposta as e:
            return JSONResponse({"erro": str(e)}, status_code=400)
        texto = "\n".join(" | ".join(l) if len(l) > 1 else l[0] for l in linhas)
        c["observacoes"] = (c["observacoes"] + "\n\n" if c["observacoes"] else "") + texto
        sv.gravar(p, c)
        db.commit()
        return {"ok": True, "resumo": f"Tabela lida: {len(linhas)} linhas nas observações. Confira os valores."}
    if tipo == "linha":  # imagem de uma linha de valores (ex.: a cobertura do seguro): vai como está, embaixo da tabela
        t, _, li = numero.partition(":")
        tabelas = c["valores"]["tabelas"]
        if not (t.isdigit() and li.isdigit() and int(t) < len(tabelas) and int(li) < len(tabelas[int(t)]["linhas"])):
            raise HTTPException(404, "Linha não encontrada")
        linha = tabelas[int(t)]["linhas"][int(li)]
        if len(linha["imagens"]) >= d.MAX_IMAGENS_LINHA:
            return JSONResponse({"erro": f"Cada linha leva até {d.MAX_IMAGENS_LINHA} imagens."}, status_code=400)
        linha["imagens"].append(sv.guardar_imagem(db, p, dados, "print").id)
        sv.gravar(p, c)
        db.commit()
        return {"ok": True, "resumo": f"Imagem em {linha['descricao'] or 'linha'}"}
    if destino != "auto":
        lista = c["hoteis"]["itens"] if tipo == "hotel" else c["voos"]["grupos"]
        if not 0 <= int(numero) < len(lista):
            raise HTTPException(404, "Item não encontrado")
    analise = None
    if ler and ia.configurada():
        try:
            analise = sv.analisar_print(dados, arquivo.content_type or "image/png")
            ia.registrar_uso(db)
        except sv.FalhaProposta as e:
            if destino == "auto":
                return JSONResponse({"erro": str(e)}, status_code=400)
    elif destino == "auto":
        return JSONResponse({"erro": "Para ler os prints, falta a chave da IA (GEMINI_API_KEY no Render). Cole o print "
                                     "direto no voo ou no hotel."}, status_code=400)
    try:
        c, resumo = sv.aplicar_print(db, p, c, dados, analise, destino)
    except sv.FalhaProposta as e:
        db.rollback()
        return JSONResponse({"erro": str(e)}, status_code=400)
    sv.gravar(p, c)
    db.commit()
    return {"ok": True, "resumo": resumo}


@rotas.get("/propostas/{proposta_id}/imagem/{imagem_id}.jpg")
def ver_imagem(proposta_id: int, imagem_id: int, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_alertas)):
    img = sv.imagem(db, _proposta(db, proposta_id), imagem_id)
    if img is None:
        raise HTTPException(404)
    return _jpeg(img.dados)


# ---------------------------------------------------------------- cartões (as imagens organizadas de voo e hotel)


def _png(dados: bytes, nome: str | None = None, cache: str = "private, max-age=86400") -> Response:
    cabecalhos = {"Cache-Control": cache}
    if nome:
        cabecalhos["Content-Disposition"] = f'attachment; filename="{nome}"'
    return Response(dados, media_type="image/png", headers=cabecalhos)


def _cartao_voo(p: PropostaViagem, g: int, t: int) -> bytes:
    from ..propostas import cartoes

    grupos = sv.conteudo(p)["voos"]["grupos"]
    if not 0 <= g < len(grupos) or not 0 <= t < len(grupos[g]["trechos"]):
        raise HTTPException(404)
    return cartoes.cartao_voo(grupos[g]["trechos"][t])


def _cartao_hotel(db: Session, p: PropostaViagem, h: int) -> bytes:
    from ..propostas import cartoes

    itens = sv.conteudo(p)["hoteis"]["itens"]
    if not 0 <= h < len(itens):
        raise HTTPException(404)
    imagens = sv.imagens(db, p)
    return cartoes.cartao_hotel(itens[h], [imagens[i].dados for i in itens[h]["fotos"] if i in imagens])


@rotas.get("/propostas/{proposta_id}/voo/{g}/{t}.png")
def ver_cartao_voo(proposta_id: int, g: int, t: int, baixar: str = "", db: Session = Depends(get_db),
                   usuario: Usuario = Depends(pode_alertas)):
    p = _proposta(db, proposta_id)
    return _png(_cartao_voo(p, g, t), f"voo-{g + 1}-{t + 1}.png" if baixar else None)


@rotas.get("/propostas/{proposta_id}/hotel/{h}.jpg")
def ver_cartao_hotel(proposta_id: int, h: int, baixar: str = "", db: Session = Depends(get_db),
                     usuario: Usuario = Depends(pode_alertas)):
    p = _proposta(db, proposta_id)
    resposta = _jpeg(_cartao_hotel(db, p, h))
    if baixar:
        resposta.headers["Content-Disposition"] = f'attachment; filename="hotel-{h + 1}.jpg"'
    return resposta


@rotas.get("/propostas/{proposta_id}/imagens.zip")
def baixar_imagens(proposta_id: int, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_alertas)):
    """Os cartões de todos os voos e hotéis, na ordem, para mandar no WhatsApp."""
    import zipfile

    p = _proposta(db, proposta_id)
    c = sv.conteudo(p)
    saida = io.BytesIO()
    n = 0
    with zipfile.ZipFile(saida, "w", zipfile.ZIP_STORED) as z:
        for gi, g in enumerate(c["voos"]["grupos"]):
            for ti, t in enumerate(g["trechos"]):
                n += 1
                z.writestr(f"{n:02d}-voo-{sv.sem_acento(t['origem_codigo'] or t['origem'])[:20]}-"
                           f"{sv.sem_acento(t['destino_codigo'] or t['destino'])[:20]}.png".replace(" ", "-"),
                           _cartao_voo(p, gi, ti))
        for hi, h in enumerate(c["hoteis"]["itens"]):
            if h["nome"]:
                n += 1
                z.writestr(f"{n:02d}-hotel-{re.sub(r'[^A-Za-z0-9]+', '-', sv.sem_acento(h['nome']))[:40]}.jpg",
                           _cartao_hotel(db, p, hi))
    nome = re.sub(r"[^A-Za-z0-9]+", "_", sv.sem_acento(c["titulo"])).strip("_")[:60] or "Proposta"
    return Response(saida.getvalue(), media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{nome}_imagens.zip"', "Cache-Control": "no-store"})


# ---------------------------------------------------------------- prévia, PDF e Word


@rotas.get("/propostas/{proposta_id}/previa", response_class=HTMLResponse)
def previa(request: Request, proposta_id: int, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_alertas)):
    p = _proposta(db, proposta_id)
    contexto = _contexto_pagina(db, request, p, f"/propostas/{p.id}/imagem/", publica=False)
    return templates.TemplateResponse(request, "proposta_pagina.html", contexto,
                                      headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------- a página do cliente (sem login)


def _da_pagina(request: Request, db: Session, token: str) -> PropostaViagem | None:
    p = db.scalar(select(PropostaViagem).where(PropostaViagem.token == token)) if TOKEN_VALIDO.fullmatch(token) else None
    if p is None:
        falhas_link.tentar(chave_de_ip(request))
    return p


def _indisponivel(request: Request, status: int):
    resposta = templates.TemplateResponse(request, "proposta_pagina.html", {
        "indisponivel": True, "muitas_tentativas": status == 429, "agencia": settings.agencia_nome}, status_code=status)
    resposta.headers.update(CABECALHOS_PAGINA)
    return resposta


@rotas.get("/proposta/{token}.pdf")
def pdf_publico(request: Request, token: str, db: Session = Depends(get_db)):
    if falhas_link.excedeu(chave_de_ip(request)):
        raise HTTPException(429)
    p = _da_pagina(request, db, token)
    if p is None:
        raise HTTPException(404)
    resposta = _arquivo(db, p, "pdf")
    resposta.headers["X-Robots-Tag"] = "noindex"
    return resposta


@rotas.get("/proposta/{token}", response_class=HTMLResponse)
def pagina(request: Request, token: str, db: Session = Depends(get_db)):
    if falhas_link.excedeu(chave_de_ip(request)):
        return _indisponivel(request, 429)
    p = _da_pagina(request, db, token)
    if p is None:
        return _indisponivel(request, 404)
    if not request.session.get("usuario_id"):  # a equipe abrindo para conferir não conta
        p.visualizacoes = (p.visualizacoes or 0) + 1
        p.vista_em = p.vista_em or datetime.now()
        db.commit()
    contexto = _contexto_pagina(db, request, p, f"/proposta/{p.token}/imagem/", publica=True)
    resposta = templates.TemplateResponse(request, "proposta_pagina.html", contexto)
    resposta.headers.update(CABECALHOS_PAGINA)
    return resposta


@rotas.get("/proposta/{token}/imagem/{imagem_id}.jpg")
def imagem_publica(request: Request, token: str, imagem_id: int, db: Session = Depends(get_db)):
    p = _da_pagina(request, db, token)
    img = sv.imagem(db, p, imagem_id) if p else None
    if img is None or imagem_id not in d.imagens_usadas(sv.conteudo(p)):
        raise HTTPException(404)
    resposta = _jpeg(img.dados, cache="private, max-age=3600")
    resposta.headers["X-Robots-Tag"] = "noindex"
    return resposta


