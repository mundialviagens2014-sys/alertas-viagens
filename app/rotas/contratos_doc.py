"""Contratos feitos pelo MVO (11/12/2026): modelos com os textos da agência, os contratos preenchidos, o PDF e a
página pública em que a pessoa lê e aceita (/contrato/<token>, sem login). As regras ficam em app/mvo/contratos_doc.py.

/contratos continua sendo a lista dos contratos com os colaboradores (vigência e valor de resgate); as abas
"Documentos" e "Modelos" ficam ao lado dela."""
from __future__ import annotations

import json
import re
from datetime import datetime
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from .. import busca
from ..config import settings
from ..database import get_db
from ..limite import Limitador
from ..models import Cliente, Usuario
from ..models_mvo import (STATUS_DOCUMENTO_CONTRATO, TIPOS_DOCUMENTO_CONTRATO, Agencia, Colaborador, Contrato,
                          DocumentoContrato, Emissao, ModeloContrato)
from ..mvo import contratos_doc as cd
from ..mvo.contas import registrar
from ..servicos import link_whatsapp
from ..web import (avisar, chave_de_ip, endereco_site, exigir_uma, ip_de, limite_lista, render,
                   templates, voltar)

rotas = APIRouter()
pode_fazer = exigir_uma("milhas_operar", "emitir")
TOKEN_VALIDO = re.compile(r"[A-Za-z0-9_-]{20,64}")
falhas_link = Limitador(maximo=30, janela=15 * 60)
aceites = Limitador(maximo=10, janela=60 * 60)
MAX_ARQUIVO = 8 * 1024 * 1024
# A página de quem aceita: sem cache, fora dos buscadores, não abre dentro de outro site, sem script nenhum; o único
# formulário é o do aceite, que só pode ir para o próprio MVO.
CABECALHOS_PAGINA = {
    "Cache-Control": "no-store",
    "X-Robots-Tag": "noindex, nofollow, noarchive",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": (
        "default-src 'none'; img-src 'self'; style-src 'self' https://fonts.googleapis.com; "
        "font-src https://fonts.gstatic.com; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    ),
}

MODELOS_EXEMPLO = {
    "colaborador": ("Contrato de cessão de uso de milhas (exemplo)", """CONTRATO DE PARCERIA PARA USO DE PROGRAMA DE FIDELIDADE

De um lado, {agencia_razao_social}, inscrita no CNPJ {agencia_cnpj}, com sede em {agencia_endereco}, doravante AGÊNCIA; e de outro, {nome}, CPF {cpf}, RG {rg}, residente em {endereco}, telefone {telefone}, doravante PARCEIRO(A), ajustam o seguinte:

CLÁUSULA 1 — OBJETO

O PARCEIRO(A) autoriza a AGÊNCIA a utilizar os pontos da sua conta no programa {programa} para emissão de passagens, nos termos deste contrato.

CLÁUSULA 2 — VIGÊNCIA

Este contrato vale de {data_inicio} a {data_vencimento}.

CLÁUSULA 3 — VALOR

Pelo uso, a AGÊNCIA pagará {valor} ({valor_extenso}), pela chave PIX {pix}.

CLÁUSULA 4 — FORO

Fica eleito o foro da comarca de {agencia_cidade}/{agencia_estado}.

{local_data}"""),
    "cliente": ("Contrato de prestação de serviços de viagem (exemplo)", """CONTRATO DE PRESTAÇÃO DE SERVIÇOS DE TURISMO

CONTRATADA: {agencia_razao_social}, CNPJ {agencia_cnpj}, {agencia_endereco}.

CONTRATANTE: {nome}, CPF {cpf}, telefone {telefone}, e-mail {email}.

CLÁUSULA 1 — SERVIÇO

A CONTRATADA emite para o CONTRATANTE as passagens aéreas do trecho {trecho}, companhia {companhia}, ida em {data_ida} e volta em {data_volta}, localizador {localizador}, para os passageiros: {passageiros}.

CLÁUSULA 2 — PREÇO E PAGAMENTO

O valor total é de {valor} ({valor_extenso}), pago por {forma_pagamento}.

CLÁUSULA 3 — ALTERAÇÕES E CANCELAMENTO

Remarcações, cancelamentos e reembolsos seguem as regras da companhia aérea e da tarifa emitida, informadas ao CONTRATANTE antes da emissão.

CLÁUSULA 4 — FORO

Fica eleito o foro da comarca de {agencia_cidade}/{agencia_estado}.

{local_data}"""),
    "agencia": ("Contrato de parceria entre agências (exemplo)", """CONTRATO DE PARCERIA COMERCIAL

De um lado, {agencia_razao_social}, CNPJ {agencia_cnpj}, com sede em {agencia_endereco}; e de outro, {razao_social}, CNPJ {cnpj}, com sede em {endereco}, neste ato representada por {responsavel}, CPF {cpf_responsavel}, doravante PARCEIRA, ajustam o seguinte:

CLÁUSULA 1 — OBJETO

A {agencia_nome} fornece à PARCEIRA a emissão de passagens aéreas para os clientes da PARCEIRA, conforme os pedidos enviados.

CLÁUSULA 2 — PAGAMENTO

A PARCEIRA paga cada emissão conforme a cobrança enviada pela {agencia_nome}, no prazo informado nela.

CLÁUSULA 3 — RESPONSABILIDADES

A PARCEIRA responde pelos dados dos passageiros que informar; a {agencia_nome} responde pela emissão conforme o pedido.

CLÁUSULA 4 — VIGÊNCIA E FORO

Este contrato vale por prazo indeterminado, podendo ser encerrado por qualquer das partes com aviso de 30 dias. Fica eleito o foro da comarca de {agencia_cidade}/{agencia_estado}.

{local_data}"""),
}


def _texto(valor, limite: int = 200) -> str:
    return " ".join(str(valor or "").split())[:limite]


def _id(valor) -> int | None:
    try:
        return int(str(valor or "").strip()) or None
    except ValueError:
        return None


def _documento(db: Session, doc_id: int) -> DocumentoContrato:
    doc = db.get(DocumentoContrato, doc_id)
    if doc is None:
        raise HTTPException(404)
    return doc


def _link(request: Request, doc: DocumentoContrato) -> str:
    return f"{endereco_site(request)}/contrato/{doc.token}"


def _nome_arquivo(doc: DocumentoContrato) -> str:
    base = re.sub(r"[^A-Za-z0-9 _-]", "", busca.sem_acento(f"Contrato {doc.numero} {doc.parte_nome}"))
    return (" ".join(base.split()) or "Contrato")[:80] + ".pdf"


def _pdf(db: Session, doc: DocumentoContrato) -> Response:
    nome = _nome_arquivo(doc)
    return Response(cd.pdf(doc, cd.dados_agencia(db)), media_type="application/pdf", headers={
        "Content-Disposition": f"attachment; filename=\"{nome}\"; filename*=UTF-8''{quote(nome)}",
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


# ---------------------------------------------------------------- lista dos contratos feitos


@rotas.get("/contratos/documentos", response_class=HTMLResponse)
def lista(request: Request, tipo: str = "", status: str = "", q: str = "", db: Session = Depends(get_db),
          usuario: Usuario = Depends(pode_fazer)):
    consulta = select(DocumentoContrato)
    if tipo in TIPOS_DOCUMENTO_CONTRATO:
        consulta = consulta.where(DocumentoContrato.tipo == tipo)
    if status in STATUS_DOCUMENTO_CONTRATO:
        consulta = consulta.where(DocumentoContrato.status == status)
    if q.strip():
        termo = f"%{q.strip()}%"
        consulta = consulta.where(or_(DocumentoContrato.parte_nome.ilike(termo), DocumentoContrato.titulo.ilike(termo)))
    lim = limite_lista(request)
    documentos = db.scalars(consulta.order_by(DocumentoContrato.criado_em.desc()).limit(lim + 1)).all()
    contagem = dict(db.execute(select(DocumentoContrato.status, func.count()).group_by(DocumentoContrato.status)).all())
    modelos = db.scalars(select(ModeloContrato).where(ModeloContrato.ativo.is_(True))
                         .order_by(ModeloContrato.tipo, ModeloContrato.nome)).all()
    return render(request, "mvo/contratos_documentos.html", usuario, documentos=documentos, contagem=contagem,
                  modelos=modelos, tipo=tipo, status=status, q=q, tipos=TIPOS_DOCUMENTO_CONTRATO,
                  status_doc=STATUS_DOCUMENTO_CONTRATO, agencia_ok=bool(cd.dados_agencia(db).get("agencia_cnpj")))


# ---------------------------------------------------------------- fazer um contrato


@rotas.get("/contratos/documentos/novo", response_class=HTMLResponse)
def novo(request: Request, tipo: str = "cliente", modelo_id: str = "", colaborador_id: str = "", contrato_id: str = "",
         agencia_id: str = "", emissao_id: str = "", cliente_id: str = "", db: Session = Depends(get_db),
         usuario: Usuario = Depends(pode_fazer)):
    tipo = tipo if tipo in TIPOS_DOCUMENTO_CONTRATO else "cliente"
    modelos = db.scalars(select(ModeloContrato).where(ModeloContrato.ativo.is_(True))
                         .order_by(ModeloContrato.tipo, ModeloContrato.nome)).all()
    agencias = db.execute(select(Agencia.id, Agencia.nome).order_by(Agencia.nome)).all()
    emissao = db.get(Emissao, _id(emissao_id)) if _id(emissao_id) else None
    contratos = []
    if _id(colaborador_id):
        contratos = db.scalars(select(Contrato).where(Contrato.colaborador_id == _id(colaborador_id))
                               .order_by(Contrato.data_inicio.desc())).all()
    return render(request, "mvo/contrato_documento_novo.html", usuario, pagina="contratos_documentos", tipo=tipo,
                  tipos=TIPOS_DOCUMENTO_CONTRATO, modelos=modelos, modelo_id=_id(modelo_id),
                  colab_sel=db.get(Colaborador, _id(colaborador_id)) if _id(colaborador_id) else None,
                  agencias=agencias, contratos=contratos,
                  colaborador_id=_id(colaborador_id), contrato_id=_id(contrato_id), agencia_id=_id(agencia_id),
                  emissao=emissao, cliente_id=_id(cliente_id))


@rotas.post("/contratos/documentos/novo")
async def criar(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_fazer)):
    form = await request.form()
    modelo = db.get(ModeloContrato, _id(form.get("modelo_id")) or 0)
    if modelo is None:
        avisar(request, "Escolha o modelo do contrato (em Contratos → Modelos você cadastra o texto de vocês).", "erro")
        return voltar("/contratos/documentos/novo")
    tipo = modelo.tipo
    colaborador = db.get(Colaborador, _id(form.get("colaborador_id")) or 0) if tipo == "colaborador" else None
    contrato = db.get(Contrato, _id(form.get("contrato_id")) or 0) if colaborador else None
    if contrato is not None and contrato.colaborador_id != colaborador.id:
        contrato = None
    agencia = db.get(Agencia, _id(form.get("agencia_id")) or 0) if tipo == "agencia" else None
    emissao = db.get(Emissao, _id(form.get("emissao_id")) or 0) if tipo == "cliente" else None
    cliente = db.get(Cliente, _id(form.get("cliente_id")) or 0) if tipo == "cliente" else None
    if tipo == "colaborador" and colaborador is None:
        avisar(request, "Escolha o colaborador.", "erro")
        return voltar(f"/contratos/documentos/novo?tipo=colaborador&modelo_id={modelo.id}")
    if tipo == "agencia" and agencia is None:
        avisar(request, "Escolha a agência parceira.", "erro")
        return voltar(f"/contratos/documentos/novo?tipo=agencia&modelo_id={modelo.id}")

    valores = cd.valores_iniciais(db, tipo, colaborador=colaborador, contrato=contrato, agencia=agencia,
                                  emissao=emissao, cliente=cliente)
    if tipo == "cliente" and not emissao and not cliente:
        nome = _texto(form.get("parte_nome"), 160)
        if not nome:
            avisar(request, "Informe o nome do cliente (ou faça o contrato pela página da emissão).", "erro")
            return voltar(f"/contratos/documentos/novo?tipo=cliente&modelo_id={modelo.id}")
        valores["nome"] = nome
    parte = (colaborador.nome if colaborador else agencia.nome if agencia else valores.get("nome") or "")
    telefone = (colaborador.telefone if colaborador else agencia.telefone if agencia else
                (cliente.telefone if cliente else emissao.cliente.telefone if emissao and emissao.cliente else None))
    usados = set(cd.campos_do_texto(modelo.texto))
    cd.completar_pelo_cnpj(db, valores, usados)   # empresa com CNPJ: o que falta vem do cadastro ou dos dados públicos
    doc = DocumentoContrato(
        tipo=tipo, modelo_id=modelo.id, titulo=modelo.nome.replace(" (exemplo)", ""), parte_nome=parte[:160],
        parte_telefone=telefone, texto=modelo.texto,
        dados=json.dumps({k: v for k, v in valores.items() if k in usados and v}, ensure_ascii=False),
        colaborador_id=colaborador.id if colaborador else None, contrato_id=contrato.id if contrato else None,
        agencia_id=agencia.id if agencia else None, emissao_id=emissao.id if emissao else None,
        cliente_id=(cliente.id if cliente else emissao.cliente_id if emissao else None), criado_por=usuario.nome)
    db.add(doc)
    db.flush()
    registrar(db, usuario, "contrato_doc", f"contrato_doc:{doc.id}", f"Fez o contrato nº {doc.numero} ({parte})",
              ip_de(request))
    db.commit()
    return voltar(f"/contratos/documentos/{doc.id}")


@rotas.get("/contratos/documentos/{doc_id}", response_class=HTMLResponse)
def ver(doc_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_fazer)):
    doc = _documento(db, doc_id)
    if cd.completar_agencia(db, doc):   # a contratada nunca fica em branco num rascunho
        db.commit()
    dados = cd.ler_dados(doc)
    conhecidos = cd.campos_conhecidos(doc.tipo)
    campos = [(c, conhecidos.get(c, c.replace("_", " ")), dados.get(c, ""))
              for c in cd.campos_do_texto(cd.texto_do_contrato(doc)) if c != "numero_contrato"]
    ligadas = cd.opcoes_ligadas(dados)
    opcionais = [(nome, cd.rotulo_opcional(nome), nome in ligadas) for nome in cd.opcionais_do_texto(doc.texto)]
    # os da própria agência por último (vêm de Modelos → Dados da agência)
    campos.sort(key=lambda campo: campo[0] in cd.CAMPOS_AGENCIA)
    link = _link(request, doc)
    mensagem = (f"Olá! Segue o contrato da {settings.agencia_nome} para você ler e aceitar: {link}"
                if doc.status in ("enviado", "aceito") else "")
    return render(request, "mvo/contrato_documento.html", usuario, pagina="contratos_documentos", doc=doc,
                  campos=campos, texto=cd.texto_atual(doc), blocos=cd.blocos(cd.texto_atual(doc)), faltando=cd.faltando(doc), link=link,
                  whatsapp=link_whatsapp(doc.parte_telefone, mensagem) if mensagem and doc.parte_telefone else "",
                  mensagem=mensagem, tipos=TIPOS_DOCUMENTO_CONTRATO, status_doc=STATUS_DOCUMENTO_CONTRATO,
                  agencia=cd.dados_agencia(db), branco=cd.BRANCO, opcionais=opcionais, largos=cd.LARGOS,
                  previa=cd.previa_editavel(doc, conhecidos) if doc.status == "rascunho" else None)


@rotas.post("/contratos/documentos/{doc_id}")
async def salvar(doc_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_fazer)):
    doc = _documento(db, doc_id)
    form = await request.form()
    if doc.status != "rascunho":
        avisar(request, "Este contrato já foi enviado: volte para rascunho para mudar o texto.", "erro")
        return voltar(f"/contratos/documentos/{doc.id}")
    if form.get("texto") is not None:
        texto = str(form.get("texto") or "").replace("\r\n", "\n").strip()
        if texto:
            doc.texto = texto[:200_000]
    doc.titulo = _texto(form.get("titulo"), 200) or doc.titulo
    doc.parte_nome = _texto(form.get("parte_nome"), 160) or doc.parte_nome
    doc.parte_telefone = re.sub(r"\D", "", str(form.get("parte_telefone") or ""))[:30] or None
    dados = cd.ler_dados(doc)
    if form.get("opcionais_enviados"):   # as cláusulas opcionais (hospedagem, seguro-viagem…) ligadas neste contrato
        for nome in cd.opcionais_do_texto(doc.texto):
            dados[cd.PREFIXO_OPCAO + nome] = "1" if form.get(f"opcional_{nome}") else ""
    for campo in cd.campos_do_texto(doc.texto):
        if f"campo_{campo}" in form:
            dados[campo] = " ".join(str(form.get(f"campo_{campo}") or "").split())[:500]
    pelo_cnpj = cd.completar_pelo_cnpj(db, dados, cd.campos_do_texto(cd.aplicar_opcionais(doc.texto, cd.opcoes_ligadas(dados))))
    doc.dados = json.dumps({k: v for k, v in dados.items() if v}, ensure_ascii=False)
    doc.atualizado_em = datetime.now()
    acao = form.get("acao")
    if acao == "enviar":
        if cd.faltando(doc) and not form.get("mesmo_assim"):
            db.commit()
            avisar(request, "Ainda há campos em branco. Preencha ou marque \"enviar mesmo assim\" (ficam linhas para preencher à mão).", "erro")
            return voltar(f"/contratos/documentos/{doc.id}")
        cd.enviar(doc)
        registrar(db, usuario, "contrato_doc", f"contrato_doc:{doc.id}", f"Enviou para aceite o contrato nº {doc.numero}",
                  ip_de(request))
        avisar(request, "Pronto: o texto ficou fixo. Mande o link para a pessoa ler e aceitar.")
    else:
        avisar(request, "Contrato salvo." + (f" Preenchi pelo CNPJ: {', '.join(pelo_cnpj)}. Confira." if pelo_cnpj else ""))
    db.commit()
    return voltar(f"/contratos/documentos/{doc.id}")


@rotas.post("/contratos/documentos/{doc_id}/rascunho")
def para_rascunho(doc_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_fazer)):
    doc = _documento(db, doc_id)
    if doc.status == "enviado":
        cd.voltar_para_rascunho(doc)
        registrar(db, usuario, "contrato_doc", f"contrato_doc:{doc.id}", f"Voltou para rascunho o contrato nº {doc.numero}",
                  ip_de(request))
        db.commit()
        avisar(request, "Voltou para rascunho: o link fica sem aceite até você enviar de novo.")
    return voltar(f"/contratos/documentos/{doc.id}")


@rotas.post("/contratos/documentos/{doc_id}/cancelar")
def cancelar(doc_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_fazer)):
    doc = _documento(db, doc_id)
    if doc.status != "cancelado":
        doc.status = "cancelado"
        registrar(db, usuario, "contrato_doc", f"contrato_doc:{doc.id}", f"Cancelou o contrato nº {doc.numero}",
                  ip_de(request))
        db.commit()
        avisar(request, "Contrato cancelado: o link deixou de funcionar.")
    return voltar(f"/contratos/documentos/{doc.id}")


@rotas.post("/contratos/documentos/{doc_id}/excluir")
def excluir(doc_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_fazer)):
    doc = _documento(db, doc_id)
    if doc.status == "aceito":
        avisar(request, "Contrato aceito não se exclui (é o registro do aceite). Você pode cancelar.", "erro")
        return voltar(f"/contratos/documentos/{doc.id}")
    registrar(db, usuario, "contrato_doc", f"contrato_doc:{doc.id}", f"Excluiu o contrato nº {doc.numero} ({doc.parte_nome})",
              ip_de(request))
    db.delete(doc)
    db.commit()
    avisar(request, "Contrato excluído.")
    return voltar("/contratos/documentos")


@rotas.get("/contratos/documentos/{doc_id}/pdf")
def baixar(doc_id: int, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_fazer)):
    return _pdf(db, _documento(db, doc_id))


# ---------------------------------------------------------------- modelos e dados da agência


@rotas.get("/contratos/modelos", response_class=HTMLResponse)
def modelos(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_fazer)):
    lista_ = db.scalars(select(ModeloContrato).order_by(ModeloContrato.ativo.desc(), ModeloContrato.tipo,
                                                        ModeloContrato.nome)).all()
    usos = dict(db.execute(select(DocumentoContrato.modelo_id, func.count()).group_by(DocumentoContrato.modelo_id)).all())
    return render(request, "mvo/contratos_modelos.html", usuario, modelos=lista_, usos=usos,
                  tipos=TIPOS_DOCUMENTO_CONTRATO, agencia=cd.dados_agencia(db), campos_agencia=cd.CAMPOS_AGENCIA)


@rotas.post("/contratos/modelos/agencia")
async def salvar_agencia(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_fazer)):
    cd.salvar_dados_agencia(db, await request.form())
    registrar(db, usuario, "contrato_doc", "contratos:agencia", "Alterou os dados da agência nos contratos", ip_de(request))
    pelo_cnpj = cd.completar_dados_agencia(db)
    db.commit()
    avisar(request, "Dados da agência salvos: entram nos contratos novos."
           + (f" Preenchi pelo CNPJ: {', '.join(pelo_cnpj)}. Confira." if pelo_cnpj else ""))
    return voltar("/contratos/modelos#agencia")


@rotas.post("/contratos/modelos/exemplos")
def criar_exemplos(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_fazer)):
    existentes = set(db.scalars(select(ModeloContrato.nome)).all())
    novos = 0
    for tipo, (nome, texto) in MODELOS_EXEMPLO.items():
        if nome not in existentes:
            db.add(ModeloContrato(nome=nome, tipo=tipo, texto=texto, criado_por=usuario.nome))
            novos += 1
    db.commit()
    avisar(request, f"{novos} modelo(s) de exemplo criados. Revise o texto ou troque pelo de vocês." if novos
           else "Os modelos de exemplo já existem.")
    return voltar("/contratos/modelos")


MODELOS_PRONTOS = {
    "passagens_cliente": ("Contrato de compra de transporte aéreo de passageiros", "cliente"),
}


@rotas.post("/contratos/modelos/pronto")
async def criar_pronto(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_fazer)):
    """O contrato da agência já passado para o MVO (campos entre chaves e cláusulas opcionais): entra em Modelos."""
    chave = str((await request.form()).get("modelo") or "")
    if chave not in MODELOS_PRONTOS:
        raise HTTPException(404)
    nome, tipo = MODELOS_PRONTOS[chave]
    existente = db.scalar(select(ModeloContrato).where(ModeloContrato.nome == nome))
    if existente is not None:
        avisar(request, "Esse modelo já está na lista. Se quiser o texto original de volta, exclua ou renomeie o atual e adicione de novo.")
        return voltar(f"/contratos/modelos/{existente.id}")
    m = ModeloContrato(nome=nome, tipo=tipo, texto=cd.modelo_pronto(chave), criado_por=usuario.nome)
    db.add(m)
    db.flush()
    registrar(db, usuario, "contrato_doc", f"contrato_modelo:{m.id}", f"Adicionou o modelo pronto \"{nome}\"", ip_de(request))
    db.commit()
    avisar(request, "Modelo adicionado. Confira o texto e os Dados da agência antes de fazer o primeiro contrato.")
    return voltar(f"/contratos/modelos/{m.id}")


@rotas.post("/contratos/modelos/importar")
async def importar(request: Request, arquivo: UploadFile = File(...), db: Session = Depends(get_db),
                   usuario: Usuario = Depends(pode_fazer)):
    form = await request.form()
    tipo = str(form.get("tipo") or "cliente")
    tipo = tipo if tipo in TIPOS_DOCUMENTO_CONTRATO else "cliente"
    dados = await arquivo.read(MAX_ARQUIVO + 1)
    if len(dados) > MAX_ARQUIVO:
        avisar(request, "Arquivo grande demais (até 8 MB).", "erro")
        return voltar("/contratos/modelos")
    try:
        texto = cd.texto_de_arquivo(dados, arquivo.filename or "")
    except ValueError as erro:
        avisar(request, str(erro), "erro")
        return voltar("/contratos/modelos")
    except Exception:
        avisar(request, "Não consegui ler esse arquivo. Abra no Word e salve como .docx, ou cole o texto.", "erro")
        return voltar("/contratos/modelos")
    nome = re.sub(r"\.(docx|pdf|txt)$", "", arquivo.filename or "Contrato", flags=re.I)
    pronto = cd.reconhecer_pronto(texto)
    if pronto:   # é um contrato já preenchido de um modelo do MVO: entra o modelo, com os campos e as opcionais
        texto, tipo = cd.modelo_pronto(pronto), MODELOS_PRONTOS[pronto][1]
        recado = ("Reconheci o contrato de passagens da agência: os dados de exemplo do arquivo viraram os campos do MVO "
                  f"({len(cd.campos_do_texto(texto))} campos) e as cláusulas de hospedagem e seguro-viagem ligam e desligam em cada contrato.")
    else:
        texto, marcados = cd.marcar_lacunas(texto, tipo)
        recado = (f"Texto importado, com {marcados} campo(s) reconhecido(s) nos colchetes e nas linhas para preencher. "
                  "Confira e troque os outros dados da pessoa pelos campos (botões ao lado do texto)." if marcados else
                  "Texto importado. Não achei campos marcados (colchetes ou linhas para preencher): troque os dados da "
                  "pessoa pelos campos, com os botões ao lado do texto.")
    m = ModeloContrato(nome=_texto(nome, 120) or "Contrato", tipo=tipo, texto=texto, criado_por=usuario.nome)
    db.add(m)
    db.commit()
    avisar(request, recado)
    return voltar(f"/contratos/modelos/{m.id}")


@rotas.get("/contratos/modelos/novo", response_class=HTMLResponse)
def modelo_novo(request: Request, tipo: str = "cliente", usuario: Usuario = Depends(pode_fazer)):
    tipo = tipo if tipo in TIPOS_DOCUMENTO_CONTRATO else "cliente"
    return render(request, "mvo/contrato_modelo.html", usuario, pagina="contratos_modelos", m=None, tipo=tipo,
                  tipos=TIPOS_DOCUMENTO_CONTRATO, campos={t: cd.campos_conhecidos(t) for t in TIPOS_DOCUMENTO_CONTRATO})


@rotas.get("/contratos/modelos/{modelo_id}", response_class=HTMLResponse)
def modelo(modelo_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_fazer)):
    m = db.get(ModeloContrato, modelo_id)
    if m is None:
        raise HTTPException(404)
    desconhecidos = [c for c in cd.campos_do_texto(m.texto) if c not in cd.campos_conhecidos(m.tipo)]
    return render(request, "mvo/contrato_modelo.html", usuario, pagina="contratos_modelos", m=m, tipo=m.tipo,
                  tipos=TIPOS_DOCUMENTO_CONTRATO, campos={t: cd.campos_conhecidos(t) for t in TIPOS_DOCUMENTO_CONTRATO},
                  desconhecidos=desconhecidos, opcionais=cd.opcionais_do_texto(m.texto))


@rotas.post("/contratos/modelos/{modelo_id}")
async def salvar_modelo(modelo_id: int, request: Request, db: Session = Depends(get_db),
                        usuario: Usuario = Depends(pode_fazer)):
    form = await request.form()
    m = db.get(ModeloContrato, modelo_id) if modelo_id else None
    if modelo_id and m is None:
        raise HTTPException(404)
    if form.get("acao") == "excluir" and m is not None:
        db.delete(m)
        db.commit()
        avisar(request, "Modelo excluído (os contratos feitos com ele continuam).")
        return voltar("/contratos/modelos")
    texto = str(form.get("texto") or "").replace("\r\n", "\n").strip()
    nome = _texto(form.get("nome"), 120)
    if not nome or not texto:
        avisar(request, "Dê um nome e escreva o texto do modelo.", "erro")
        return voltar(f"/contratos/modelos/{modelo_id}" if m else "/contratos/modelos/novo")
    if m is None:
        m = ModeloContrato(criado_por=usuario.nome)
        db.add(m)
    tipo = str(form.get("tipo") or "")
    m.nome, m.texto, m.tipo = nome, texto[:200_000], (tipo if tipo in TIPOS_DOCUMENTO_CONTRATO else m.tipo or "cliente")
    m.ativo = bool(form.get("ativo"))
    m.atualizado_em = datetime.now()
    db.commit()
    avisar(request, "Modelo salvo.")
    return voltar(f"/contratos/modelos/{m.id}")


# ---------------------------------------------------------------- página de quem aceita (sem login)


def _da_pagina(request: Request, db: Session, token: str) -> DocumentoContrato | None:
    doc = db.scalar(select(DocumentoContrato).where(DocumentoContrato.token == token)) if TOKEN_VALIDO.fullmatch(token) else None
    if doc is None or doc.status not in ("enviado", "aceito"):
        falhas_link.tentar(chave_de_ip(request))
        return None
    return doc


def _pagina(request: Request, contexto: dict, status: int = 200):
    resposta = templates.TemplateResponse(request, "contrato_pagina.html", {
        "agencia": settings.agencia_nome, "site": endereco_site(request), **contexto}, status_code=status)
    resposta.headers.update(CABECALHOS_PAGINA)
    return resposta


@rotas.get("/contrato/{token}", response_class=HTMLResponse)
def pagina(request: Request, token: str, db: Session = Depends(get_db)):
    if falhas_link.excedeu(chave_de_ip(request)):
        return _pagina(request, {"indisponivel": True, "muitas_tentativas": True}, 429)
    doc = _da_pagina(request, db, token)
    if doc is None:
        return _pagina(request, {"indisponivel": True}, 404)
    if not request.session.get("usuario_id"):   # a equipe abrindo para conferir não conta
        doc.visualizacoes = (doc.visualizacoes or 0) + 1
        doc.vista_em = doc.vista_em or datetime.now()
        db.commit()
    return _pagina(request, {"doc": doc, "blocos": cd.blocos(doc.texto_final or ""),
                             "com_titulo": not cd.comeca_com_titulo(doc.texto_final or ""), "erro": request.query_params.get("erro", "")})


@rotas.post("/contrato/{token}/aceitar")
async def aceitar(request: Request, token: str, db: Session = Depends(get_db)):
    chave = chave_de_ip(request)
    if falhas_link.excedeu(chave) or aceites.excedeu(chave):
        return _pagina(request, {"indisponivel": True, "muitas_tentativas": True}, 429)
    doc = _da_pagina(request, db, token)
    if doc is None:
        return _pagina(request, {"indisponivel": True}, 404)
    if doc.status == "aceito":
        return voltar(f"/contrato/{token}")
    form = await request.form()
    aceites.tentar(chave)
    nome = " ".join(str(form.get("nome") or "").split())
    documento = str(form.get("documento") or "")
    if form.get("impressao") != doc.impressao:   # o texto mudou depois que a página abriu
        return voltar(f"/contrato/{token}?erro=mudou")
    if len(nome) < 5 or " " not in nome:
        return voltar(f"/contrato/{token}?erro=nome")
    if not cd.documento_valido(documento):
        return voltar(f"/contrato/{token}?erro=documento")
    if not form.get("li_e_aceito"):
        return voltar(f"/contrato/{token}?erro=aceite")
    cd.aceitar(doc, nome, documento, ip_de(request), request.headers.get("user-agent"))
    db.commit()
    return voltar(f"/contrato/{token}")


@rotas.get("/contrato/{token}/pdf")
def pdf_publico(request: Request, token: str, db: Session = Depends(get_db)):
    if falhas_link.excedeu(chave_de_ip(request)):
        raise HTTPException(429)
    doc = _da_pagina(request, db, token)
    if doc is None:
        raise HTTPException(404)
    return _pdf(db, doc)
