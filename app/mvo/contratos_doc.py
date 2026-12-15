"""Contratos feitos pelo MVO (11/12/2026): o texto da agência com os campos preenchidos, o PDF e o aceite pelo link.

Pedido do dono: "adicione no sistema uma parte para fazer contratos" — com colaborador, com cliente da viagem e com
agência parceira; o texto é o que a agência já usa (Word ou PDF, importado para o modelo); sai em PDF para baixar e
num link para a pessoa ler e aceitar.

Os modelos têm campos entre chaves: {nome}, {cpf}, {valor_extenso}... O MVO preenche com os dados do cadastro
(colaborador, agência, emissão, cliente) e da própria agência; campo que o MVO não conhece vira um campo em branco
para a equipe preencher. Ao enviar para aceite, o texto final fica congelado com a impressão digital (SHA-256).
"""
from __future__ import annotations

import hashlib
import io
import json
import re
from dataclasses import dataclass
from datetime import date, datetime
from xml.sax.saxutils import escape

from sqlalchemy.orm import Session

from ..models_mvo import DocumentoContrato
from ..servicos import gravar_estado, ler_estado

CHAVE_AGENCIA = "contratos:agencia"
CAMPO = re.compile(r"\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}")
BRANCO = "____________________"
MESES = ["janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto", "setembro", "outubro",
         "novembro", "dezembro"]

# os dados da própria agência (Contratos → Modelos → Dados da agência)
CAMPOS_AGENCIA = {
    "agencia_nome": "nome da agência", "agencia_razao_social": "razão social", "agencia_cnpj": "CNPJ",
    "agencia_endereco": "endereço completo", "agencia_cidade": "cidade", "agencia_estado": "UF",
    "agencia_telefone": "telefone", "agencia_email": "e-mail", "agencia_responsavel": "quem assina pela agência",
    "agencia_cpf_responsavel": "CPF de quem assina",
}
CAMPOS_COMUNS = {
    "data_hoje": "data de hoje por extenso (11 de dezembro de 2026)", "data_hoje_curta": "data de hoje (11/12/2026)",
    "local_data": "cidade e data (Fortaleza, 11 de dezembro de 2026)", "numero_contrato": "número do contrato",
}
CAMPOS = {
    "colaborador": {
        "nome": "nome completo", "cpf": "CPF", "rg": "RG", "data_nascimento": "nascimento", "telefone": "telefone",
        "email": "e-mail", "pix": "chave PIX", "endereco": "endereço completo", "cep": "CEP", "cidade": "cidade",
        "estado": "UF", "programa": "programa (Smiles, LATAM Pass...)", "tipo_contrato": "tipo do contrato",
        "data_inicio": "início", "data_vencimento": "vencimento", "valor": "valor (R$)", "valor_extenso": "valor por extenso",
    },
    "cliente": {
        "nome": "nome do cliente", "cpf": "CPF ou CNPJ", "rg": "RG", "data_nascimento": "nascimento", "telefone": "telefone",
        "email": "e-mail", "endereco": "endereço completo", "passageiros": "passageiros", "trecho": "trecho (Fortaleza – Lisboa)",
        "data_ida": "ida", "data_volta": "volta", "companhia": "companhia aérea", "localizador": "localizador",
        "valor": "valor (R$)", "valor_extenso": "valor por extenso", "forma_pagamento": "forma de pagamento",
        "voos": "números dos voos", "entrada": "entrada: valor, data e forma (R$ 3.675,00, paga em 14/10 no cartão final 0231)",
        "saldo": "saldo: valor, forma e data (ou “não há”)",
        "parcelamento": "parcelamento no cartão: parcelas, juros e total (ou “não há”)",
        "hotel_nome": "hotel: nome e endereço", "hotel_checkin": "hotel: check-in (data e horário)",
        "hotel_checkout": "hotel: check-out (data e horário)",
        "hotel_acomodacao": "hotel: tipo de quarto, regime de alimentação e hóspedes",
        "hotel_valor": "hotel: valor, taxas incluídas ou não, forma e data do pagamento",
        "seguro_operadora": "seguro: nome e CNPJ da operadora", "seguro_apolice": "seguro: nº do certificado ou apólice",
        "seguro_vigencia": "seguro: vigência (10/01/2027 a 20/01/2027)", "seguro_passageiros": "seguro: passageiros cobertos",
        "seguro_valor": "seguro: valor por passageiro, forma e data do pagamento",
        "seguro_susep": "seguro: nº do registro da operadora na SUSEP",
    },
    "agencia": {
        "nome": "nome da agência parceira", "razao_social": "razão social", "cnpj": "CNPJ", "endereco": "endereço completo",
        "cep": "CEP", "cidade": "cidade", "estado": "UF", "telefone": "telefone", "email": "e-mail",
        "tipo_negocio": "tipo (B2B ou B2F)", "responsavel": "quem assina pela parceira", "cpf_responsavel": "CPF de quem assina",
    },
}


# Cláusulas opcionais (pedido do dono, 15/12/2026: "tem que ser possível habilitar e desabilitar as cláusulas de
# hotel e seguro de viagens"). No texto do modelo, o trecho fica entre [[nome]] e [[/nome]] e só entra no contrato
# quando a opção está ligada nele; [[sem nome]] … [[/sem nome]] é o contrário (entra quando está desligada).
OPCIONAL = re.compile(r"\[\[\s*(sem\s+)?([a-z][a-z0-9_]*)\s*\]\](.*?)\[\[\s*/\s*(?:sem\s+)?\2\s*\]\]", re.S | re.I)
ROTULOS_OPCIONAIS = {"hospedagem": "Hospedagem (hotel)", "hotel": "Hospedagem (hotel)", "seguro": "Seguro-viagem"}
PREFIXO_OPCAO = "__opc_"
LARGOS = ("endereco", "passageiros", "trecho", "valor_extenso", "agencia_endereco", "entrada", "saldo", "parcelamento",
          "hotel_nome", "hotel_acomodacao", "hotel_valor", "seguro_operadora", "seguro_passageiros", "seguro_valor")


# A contratada já vem preenchida (pedido do dono, 15/12/2026, com o print do contrato saindo em branco): são os dados
# públicos da empresa, como estão no contrato que ele mandou. O que for salvo em Modelos → Dados da agência vale no
# lugar. O CPF de quem assina não fica no código: é digitado lá uma vez.
PADRAO_AGENCIA = {
    "agencia_razao_social": "Mundial Turismo LTDA", "agencia_cnpj": "55.461.307/0001-81",
    "agencia_endereco": "Avenida Sargento Hermínio, nº 1646, Bairro São Vicente, Crateús – CE, CEP 63700-310",
    "agencia_cidade": "Crateús", "agencia_estado": "CE", "agencia_responsavel": "Francisco de Assis Vale Júnior",
}


def campos_conhecidos(tipo: str) -> dict[str, str]:
    return {**CAMPOS.get(tipo, {}), **CAMPOS_COMUNS, **CAMPOS_AGENCIA}


# ---------------------------------------------------------------- formatos


def data_extenso(d: date | datetime | None) -> str:
    return f"{d.day} de {MESES[d.month - 1]} de {d.year}" if d else ""


def data_curta(d: date | datetime | None) -> str:
    return d.strftime("%d/%m/%Y") if d else ""


def reais(valor: float | None) -> str:
    if valor is None:
        return ""
    return "R$ " + f"{valor:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


_UNIDADES = ["zero", "um", "dois", "três", "quatro", "cinco", "seis", "sete", "oito", "nove", "dez", "onze", "doze",
             "treze", "quatorze", "quinze", "dezesseis", "dezessete", "dezoito", "dezenove"]
_DEZENAS = ["", "", "vinte", "trinta", "quarenta", "cinquenta", "sessenta", "setenta", "oitenta", "noventa"]
_CENTENAS = ["", "cento", "duzentos", "trezentos", "quatrocentos", "quinhentos", "seiscentos", "setecentos", "oitocentos",
             "novecentos"]


def _ate_mil(n: int) -> str:
    if n == 100:
        return "cem"
    partes = []
    c, resto = divmod(n, 100)
    if c:
        partes.append(_CENTENAS[c])
    if resto:
        if resto < 20:
            partes.append(_UNIDADES[resto])
        else:
            d, u = divmod(resto, 10)
            partes.append(_DEZENAS[d] + (f" e {_UNIDADES[u]}" if u else ""))
    return " e ".join(partes)


def _inteiro_extenso(n: int) -> str:
    if n == 0:
        return "zero"
    grupos = []
    for nome_um, nome_varios in (("", ""), ("mil", "mil"), ("milhão", "milhões"), ("bilhão", "bilhões")):
        n, g = divmod(n, 1000)
        grupos.append((g, nome_um, nome_varios))
        if not n:
            break
    partes = []
    for g, um, varios in reversed(grupos):
        if not g:
            continue
        if um == "mil":
            partes.append("mil" if g == 1 else f"{_ate_mil(g)} mil")
        elif um:
            partes.append(f"{_ate_mil(g)} {um if g == 1 else varios}")
        else:
            partes.append(_ate_mil(g))
    # "e" antes do último grupo quando ele é menor que 100 ou centena redonda (mil e quinhentos; dois mil e vinte)
    ultimo = grupos[0][0]
    if len(partes) > 1 and ultimo and (ultimo < 100 or ultimo % 100 == 0):
        return ", ".join(partes[:-1]) + " e " + partes[-1]
    return ", ".join(partes)


def extenso(valor: float | None) -> str:
    """2389.5 → 'dois mil, trezentos e oitenta e nove reais e cinquenta centavos'."""
    if valor is None:
        return ""
    centavos_total = round(abs(valor) * 100)
    inteiro, centavos = divmod(centavos_total, 100)
    partes = []
    if inteiro:
        texto = _inteiro_extenso(inteiro)
        de = " de" if inteiro % 1_000_000 == 0 else ""   # um milhão de reais
        partes.append(f"{texto}{de} {'real' if inteiro == 1 else 'reais'}")
    if centavos:
        partes.append(f"{_inteiro_extenso(centavos)} {'centavo' if centavos == 1 else 'centavos'}")
    return " e ".join(partes) or "zero reais"


def _documento(digitos: str | None) -> str:
    d = re.sub(r"\D", "", digitos or "")
    if len(d) == 11:
        return f"{d[:3]}.{d[3:6]}.{d[6:9]}-{d[9:]}"
    if len(d) == 14:
        return f"{d[:2]}.{d[2:5]}.{d[5:8]}/{d[8:12]}-{d[12:]}"
    return digitos or ""


def _endereco(obj) -> str:
    partes = [getattr(obj, "endereco", None), getattr(obj, "numero", None), getattr(obj, "complemento", None),
              getattr(obj, "bairro", None)]
    cidade, uf = getattr(obj, "cidade", None), getattr(obj, "estado", None)
    if cidade:
        partes.append(f"{cidade}/{uf}" if uf else cidade)
    if getattr(obj, "cep", None):
        partes.append(f"CEP {obj.cep}")
    return ", ".join(p for p in partes if p)


def _telefone(t: str | None) -> str:
    from ..servicos import formatar_telefone

    return formatar_telefone(t) if t else ""


# ---------------------------------------------------------------- dados da própria agência


def dados_agencia(db: Session) -> dict[str, str]:
    from ..config import settings

    try:
        guardado = json.loads(ler_estado(db, CHAVE_AGENCIA) or "{}")
    except ValueError:
        guardado = {}
    dados = {k: str(guardado.get(k) or "") for k in CAMPOS_AGENCIA}
    # sem CNPJ salvo (ou com o mesmo), o que está em branco é o da empresa; com outro CNPJ, nada se mistura
    if re.sub(r"\D", "", dados["agencia_cnpj"]) in ("", re.sub(r"\D", "", PADRAO_AGENCIA["agencia_cnpj"])):
        dados.update({k: v for k, v in PADRAO_AGENCIA.items() if not dados[k]})
    if not dados["agencia_nome"] and settings.agencia_nome != "Agência de Viagens":
        dados["agencia_nome"] = settings.agencia_nome
    return dados


def salvar_dados_agencia(db: Session, form) -> None:
    gravar_estado(db, CHAVE_AGENCIA, json.dumps({k: " ".join(str(form.get(k) or "").split())[:200]
                                                 for k in CAMPOS_AGENCIA}, ensure_ascii=False))


# ---------------------------------------------------------------- os valores dos campos


def valores_iniciais(db: Session, tipo: str, *, colaborador=None, contrato=None, agencia=None, emissao=None,
                     cliente=None, hoje: date | None = None) -> dict[str, str]:
    """O que o MVO já sabe para preencher o contrato (o resto a equipe digita)."""
    hoje = hoje or date.today()
    v = dados_agencia(db)
    v.update(data_hoje=data_extenso(hoje), data_hoje_curta=data_curta(hoje),
             local_data=", ".join(x for x in (v.get("agencia_cidade"), data_extenso(hoje)) if x))
    if tipo == "colaborador" and colaborador is not None:
        c = colaborador
        v.update(nome=c.nome or "", cpf=_documento(c.cpf), rg=c.rg or "", data_nascimento=data_curta(c.data_nascimento),
                 telefone=_telefone(c.telefone), email=c.email or "", pix=c.pix or "", endereco=_endereco(c),
                 cep=c.cep or "", cidade=c.cidade or "", estado=c.estado or "")
        if contrato is not None:
            v.update(programa=contrato.programa or "todos os programas", tipo_contrato=contrato.tipo or "",
                     data_inicio=data_curta(contrato.data_inicio), data_vencimento=data_curta(contrato.data_vencimento),
                     valor=reais(contrato.valor_resgate), valor_extenso=extenso(contrato.valor_resgate))
    elif tipo == "agencia" and agencia is not None:
        a = agencia
        v.update(nome=a.nome or "", razao_social=a.razao_social or a.nome or "", cnpj=_documento(a.documento),
                 endereco=_endereco(a), cep=a.cep or "", cidade=a.cidade or "", estado=a.estado or "",
                 telefone=_telefone(a.telefone), email=a.email_comercial or a.email_financeiro or "",
                 tipo_negocio=a.tipo_negocio or "B2B")
    elif tipo == "cliente":
        if emissao is not None:
            e = emissao
            from .. import aeroportos

            trecho = " – ".join(aeroportos.nome_curto(x) or x for x in (e.origem, e.destino) if x)
            if trecho and e.tipo_viagem == "ida_volta":
                trecho += " (ida e volta)"
            total = (e.preco_venda or 0) + (e.taxa_embarque or 0) + (e.taxa_bagagem or 0)
            v.update(nome=e.cliente_nome or "", passageiros=", ".join(p.nome for p in e.passageiros) or "",
                     trecho=trecho, data_ida=data_curta(e.data_ida), data_volta=data_curta(e.data_volta),
                     companhia=e.companhia or "", localizador=e.localizador or "",
                     valor=reais(total) if total else "", valor_extenso=extenso(total) if total else "",
                     forma_pagamento=e.metodo_pagamento or "")
            cliente = cliente or e.cliente
        if cliente is not None:
            v.update(nome=v.get("nome") or cliente.nome or "", cpf=_documento(cliente.documento),
                     telefone=_telefone(cliente.telefone), email=cliente.email or "",
                     data_nascimento=data_curta(cliente.data_nascimento))
    return {k: val for k, val in v.items() if val is not None}


def opcionais_do_texto(texto: str) -> list[str]:
    """As cláusulas opcionais que o texto tem, na ordem em que aparecem (sem repetir)."""
    return list(dict.fromkeys(m.group(2).lower() for m in OPCIONAL.finditer(texto or "")))


def rotulo_opcional(nome: str) -> str:
    return ROTULOS_OPCIONAIS.get(nome) or nome.replace("_", " ").capitalize()


def opcoes_ligadas(dados: dict[str, str]) -> set[str]:
    return {k[len(PREFIXO_OPCAO):] for k, v in dados.items() if k.startswith(PREFIXO_OPCAO) and v == "1"}


_REFERENCIA = re.compile(
    r"(?m)(?P<titulo>^CL[ÁA]USULA\s+)(?P<t>\d+)\b"                     # o título da cláusula
    r"|(?P<item>^)(?P<i>\d+)(?=\.\d)"                                   # 12.1. no começo do parágrafo
    r"|(?P<faixa>\b[Cc]láusulas\s+)(?P<f1>\d+)(?P<meio>\s+(?:a|e)\s+)(?P<f2>\d+)\b"   # Cláusulas 5 a 7
    r"|(?P<ref>\b(?:[Cc]láusulas?|itens|item)\s+)(?P<r>\d+)\b")         # Cláusula 6.3, item 9.2.2


def renumerar(texto: str) -> str:
    """Sem uma cláusula no meio, as seguintes sobem (a 12 vira 10), nos títulos, nos itens (12.1 → 10.1) e nas
    citações ("Cláusula 12", "item 12.3"). Só mexe quando os títulos CLÁUSULA N estão em ordem e com um buraco."""
    numeros = [int(n) for n in re.findall(r"(?m)^CL[ÁA]USULA\s+(\d+)\b", texto)]
    if not numeros or numeros != sorted(set(numeros)) or numeros == list(range(numeros[0], numeros[0] + len(numeros))):
        return texto
    novo = {antigo: numeros[0] + i for i, antigo in enumerate(numeros)}

    def n(valor: str) -> str:
        return str(novo.get(int(valor), valor))

    def troca(m: re.Match) -> str:
        if m.group("t"):
            return m.group("titulo") + n(m.group("t"))
        if m.group("i"):
            return n(m.group("i"))
        if m.group("f1"):
            return m.group("faixa") + n(m.group("f1")) + m.group("meio") + n(m.group("f2"))
        return m.group("ref") + n(m.group("r"))
    return _REFERENCIA.sub(troca, texto)


def aplicar_opcionais(texto: str, ligadas: set[str] | None) -> str:
    """Tira as cláusulas opcionais desligadas (e as marcas das ligadas) e acerta a numeração das seguintes."""
    if not OPCIONAL.search(texto or ""):
        return texto or ""
    ligadas = ligadas or set()

    def troca(m: re.Match) -> str:
        fica = (m.group(2).lower() in ligadas) != bool(m.group(1))
        return m.group(3).strip() if fica else ""
    limpo = OPCIONAL.sub(troca, texto)
    limpo = "\n".join(linha.rstrip() for linha in limpo.split("\n"))
    return renumerar(re.sub(r"\n{3,}", "\n\n", limpo).strip())


def texto_do_contrato(doc: DocumentoContrato) -> str:
    """O texto do rascunho com as cláusulas opcionais resolvidas (os campos ainda entre chaves)."""
    return aplicar_opcionais(doc.texto, opcoes_ligadas(ler_dados(doc)))


def modelo_pronto(nome: str) -> str:
    from pathlib import Path

    return (Path(__file__).parent / "modelos_prontos" / f"{nome}.txt").read_text(encoding="utf-8").strip()


# ---------------------------------------------------------------- dados da empresa pelo CNPJ

# Pedido do dono (15/12/2026): "sempre que houver os dados da empresa, tipo contratada e contratante, e tiver o CNPJ,
# os outros dados serem preenchidos automaticamente com os dados da empresa". Vale para a agência (contratada) e para
# a outra parte quando ela é empresa. Só entra no que está em branco; nada digitado é trocado.
ROTULOS_EMPRESA = {"razao_social": "razão social", "nome": "nome", "endereco": "endereço", "cep": "CEP", "cidade": "cidade",
                   "estado": "UF", "telefone": "telefone", "email": "e-mail"}


def _da_empresa(db: Session, cnpj: str, consultar) -> dict[str, str] | None:
    """A empresa pelo CNPJ: primeiro o cadastro de agências parceiras do MVO, depois a consulta pública."""
    from sqlalchemy import select

    from ..models_mvo import Agencia
    from . import cnpj as cnpj_publico

    d = cnpj_publico.digitos(cnpj)
    if not cnpj_publico.valido(d):
        return None
    a = db.scalar(select(Agencia).where(Agencia.documento == d))
    publico = None
    if a is None or not (a.endereco and a.cidade):
        publico = (consultar or cnpj_publico.consultar)(d)
    if a is None:
        return publico and {**publico, "nome": publico.get("nome_fantasia") or publico["razao_social"]}
    publico = publico or {}
    return {"razao_social": a.razao_social or publico.get("razao_social") or a.nome or "", "nome": a.nome or "",
            "endereco": _endereco(a) if a.endereco else publico.get("endereco", ""), "cep": a.cep or publico.get("cep", ""),
            "cidade": a.cidade or publico.get("cidade", ""), "estado": a.estado or publico.get("estado", ""),
            "telefone": _telefone(a.telefone) or publico.get("telefone", ""),
            "email": a.email_comercial or a.email_financeiro or publico.get("email", "")}


def completar_pelo_cnpj(db: Session, dados: dict[str, str], usados, consultar=None) -> list[str]:
    """Preenche em `dados` o que está em branco, pelo CNPJ da contratada ({agencia_cnpj}) e da outra parte ({cnpj}, ou
    {cpf} quando o número é um CNPJ). `usados` são os campos que o texto tem. Devolve o que preencheu, para o recado."""
    usados = set(usados)
    preenchidos: list[str] = []

    def vazio(campo: str) -> bool:
        return campo in usados and not str(dados.get(campo) or "").strip()

    for chave_cnpj, prefixo in (("agencia_cnpj", "agencia_"), ("cnpj", ""), ("cpf", "")):
        campos = [c for c in ROTULOS_EMPRESA if vazio(prefixo + c)]
        if prefixo:
            campos = [c for c in campos if c != "nome"]   # o nome da agência nos contratos é o que o dono escolheu
        if not campos or not str(dados.get(chave_cnpj) or "").strip():
            continue
        empresa = _da_empresa(db, dados[chave_cnpj], consultar)
        if not empresa:
            continue
        for c in campos:
            valor = empresa.get(c) or (empresa.get("razao_social") if c == "nome" else "")
            if valor:
                dados[prefixo + c] = str(valor)[:500]
                preenchidos.append(("da agência: " if prefixo else "") + ROTULOS_EMPRESA[c])
    return list(dict.fromkeys(preenchidos))


def completar_dados_agencia(db: Session, consultar=None) -> list[str]:
    """Em Modelos → Dados da agência: com o CNPJ salvo, o que ficou em branco vem dos dados públicos da empresa."""
    dados = dados_agencia(db)
    usados = {k for k in CAMPOS_AGENCIA if k != "agencia_nome"} | {"agencia_cnpj"}
    feitos = completar_pelo_cnpj(db, dados, usados, consultar)
    if feitos:
        gravar_estado(db, CHAVE_AGENCIA, json.dumps({k: dados.get(k, "") for k in CAMPOS_AGENCIA}, ensure_ascii=False))
    return [f.replace("da agência: ", "") for f in feitos]


def completar_agencia(db: Session, doc: DocumentoContrato) -> bool:
    """Rascunho com dado da agência em branco (feito antes de os Dados da agência existirem): entra o de agora."""
    if doc.status != "rascunho":
        return False
    dados, agencia = ler_dados(doc), dados_agencia(db)
    faltam = [c for c in campos_do_texto(doc.texto) if c in CAMPOS_AGENCIA and not dados.get(c) and agencia.get(c)]
    for c in faltam:
        dados[c] = agencia[c]
    if faltam:
        doc.dados = json.dumps({k: v for k, v in dados.items() if v}, ensure_ascii=False)
    return bool(faltam)


def campos_do_texto(texto: str) -> list[str]:
    """Os campos que o texto usa, na ordem em que aparecem (sem repetir)."""
    return list(dict.fromkeys(m.group(1).lower() for m in CAMPO.finditer(texto or "")))


def preencher(texto: str, dados: dict[str, str]) -> str:
    """Troca {campo} pelo valor; campo sem valor vira uma linha em branco para preencher à mão."""
    def troca(m: re.Match) -> str:
        valor = str(dados.get(m.group(1).lower()) or "").strip()
        return valor or BRANCO
    return CAMPO.sub(troca, texto or "")


def ler_dados(doc: DocumentoContrato) -> dict[str, str]:
    try:
        dados = json.loads(doc.dados or "{}")
    except ValueError:
        return {}
    return {str(k): str(v) for k, v in dados.items()} if isinstance(dados, dict) else {}


def texto_atual(doc: DocumentoContrato) -> str:
    """O texto como está: o congelado (depois de enviado) ou o preenchido na hora (rascunho)."""
    return doc.texto_final if doc.texto_final else preencher(texto_do_contrato(doc),
                                                             {**ler_dados(doc), "numero_contrato": doc.numero})


def faltando(doc: DocumentoContrato) -> list[str]:
    dados = ler_dados(doc)
    return [c for c in campos_do_texto(texto_do_contrato(doc))
            if c != "numero_contrato" and not str(dados.get(c) or "").strip()]


def impressao_digital(texto: str) -> str:
    return hashlib.sha256((texto or "").encode("utf-8")).hexdigest()


def enviar(doc: DocumentoContrato) -> None:
    """Congela o texto (o que a pessoa vai aceitar não muda mais) e marca como esperando o aceite."""
    doc.texto_final = texto_atual(doc)
    doc.impressao = impressao_digital(doc.texto_final)
    doc.status, doc.enviado_em = "enviado", doc.enviado_em or datetime.now()


def voltar_para_rascunho(doc: DocumentoContrato) -> None:
    if doc.status == "enviado":
        doc.texto_final, doc.impressao, doc.status = None, None, "rascunho"


def aceitar(doc: DocumentoContrato, nome: str, documento: str, ip: str | None, navegador: str | None) -> None:
    doc.aceito_em = datetime.now()
    doc.aceito_nome = " ".join((nome or "").split())[:160]
    doc.aceito_documento = re.sub(r"\D", "", documento or "")[:20]
    doc.aceito_ip = (ip or "")[:60]
    doc.aceito_navegador = (navegador or "")[:300]
    doc.status = "aceito"


def documento_valido(documento: str) -> bool:
    """CPF (11 dígitos, com dígitos verificadores) ou CNPJ (14 dígitos)."""
    d = re.sub(r"\D", "", documento or "")
    if len(d) == 14:
        return len(set(d)) > 1
    if len(d) != 11 or len(set(d)) == 1:
        return False
    for posicao in (9, 10):
        soma = sum(int(d[i]) * (posicao + 1 - i) for i in range(posicao))
        if (soma * 10 % 11) % 10 != int(d[posicao]):
            return False
    return True


# ---------------------------------------------------------------- importar o texto da agência (Word ou PDF)


def texto_de_arquivo(dados: bytes, nome: str) -> str:
    """O texto de um .docx, .pdf ou .txt, com um parágrafo por linha e uma linha em branco entre eles."""
    nome = (nome or "").lower()
    if nome.endswith(".docx"):
        from docx import Document

        d = Document(io.BytesIO(dados))
        blocos = [p.text.strip() for p in d.paragraphs]
        for tabela in d.tables:
            for linha in tabela.rows:
                blocos.append(" | ".join(c.text.strip() for c in linha.cells))
    elif nome.endswith(".pdf"):
        from pypdf import PdfReader

        blocos = []
        for pagina in PdfReader(io.BytesIO(dados)).pages:
            blocos.extend((pagina.extract_text() or "").split("\n\n"))
    elif nome.endswith(".txt"):
        blocos = dados.decode("utf-8", errors="replace").split("\n\n")
    else:
        raise ValueError("Envie o contrato em Word (.docx), PDF ou texto (.txt). Arquivo .doc antigo: abra no Word e salve como .docx.")
    texto = "\n\n".join(" ".join(b.split()) for b in blocos if b and b.strip())
    if not texto.strip():
        raise ValueError("Não achei texto no arquivo (PDF escaneado como imagem não dá para ler). Cole o texto no campo.")
    return texto


# ---------------------------------------------------------------- reconhecer os campos de um arquivo importado

PRONTOS = ("passagens_cliente",)
_LACUNA = re.compile(r"\[([^\[\]{}\n]{2,80})\]|_{4,}")


def _so_letras(texto: str) -> str:
    return re.sub(r"[^a-z0-9à-ú]+", " ", (texto or "").lower()).strip()


def reconhecer_pronto(texto: str) -> str | None:
    """O arquivo é um contrato já feito a partir de um modelo pronto do MVO (o Word ou o PDF de um contrato
    preenchido)? Então o modelo é o próprio, com os campos e as cláusulas opcionais: devolve a chave dele. Vale
    quando todos os trechos fixos do modelo (com qualquer combinação das cláusulas opcionais) estão no arquivo, na
    ordem."""
    from itertools import combinations

    alvo = _so_letras(texto)
    for chave in PRONTOS:
        modelo = modelo_pronto(chave)
        nomes = opcionais_do_texto(modelo)
        for n in range(len(nomes), -1, -1):
            for ligadas in combinations(nomes, n):
                # sem renumerar e sem os números: "Cláusula 10" e "12.1." mudam conforme as opcionais ligadas
                partes = [_so_letras(re.sub(r"\d+", " ", p)) for p in CAMPO.split(OPCIONAL.sub(
                    lambda m: m.group(3) if (m.group(2).lower() in ligadas) != bool(m.group(1)) else "", modelo))[::2]]
                partes = [p for p in partes if len(p) >= 30]
                sem_numeros, pos = _so_letras(re.sub(r"\d+", " ", texto)), 0
                for p in partes:
                    pos = sem_numeros.find(p, pos)
                    if pos < 0:
                        break
                    pos += len(p)
                else:
                    if partes and alvo:
                        return chave
    return None


def marcar_lacunas(texto: str, tipo: str) -> tuple[str, int]:
    """No texto importado, [nome do cliente] e ______ viram campos: o que está entre colchetes dá o nome do campo
    (um campo conhecido, quando bate); a linha para preencher vira {preencher_1}, {preencher_2}… Devolve o texto e
    quantos campos marcou."""
    from ..busca import sem_acento

    conhecidos = campos_conhecidos(tipo)
    apelidos = {"nome completo": "nome", "nome do cliente": "nome", "nome": "nome", "cpf": "cpf", "cnpj": "cnpj", "rg": "rg",
                "endereco": "endereco", "endereco completo": "endereco", "telefone": "telefone", "email": "email",
                "e mail": "email", "valor": "valor", "valor total": "valor", "valor por extenso": "valor_extenso",
                "data": "data_hoje_curta", "local e data": "local_data", "local data": "local_data", "trecho": "trecho",
                "passageiros": "passageiros", "companhia": "companhia", "companhia aerea": "companhia"}
    feitos, linhas = 0, 0

    def troca(m: re.Match) -> str:
        nonlocal feitos, linhas
        feitos += 1
        if m.group(1) is None:
            linhas += 1
            return "{preencher_%d}" % linhas
        chave = re.sub(r"[^a-z0-9]+", " ", sem_acento(m.group(1)).lower()).strip()
        nome = apelidos.get(chave) or chave.replace(" ", "_")
        nome = nome if nome in conhecidos or re.fullmatch(r"[a-z_][a-z0-9_]*", nome) else "preencher"
        return "{" + nome[:40].strip("_") + "}"
    return _LACUNA.sub(troca, texto or ""), feitos


# ---------------------------------------------------------------- a prévia em que se escreve


def previa_editavel(doc: DocumentoContrato, rotulos: dict[str, str]) -> list[tuple[str, str]]:
    """Os blocos do rascunho com cada campo virando um trecho em que se clica e escreve (pedido do dono, 15/12: "clicar
    na visualização para poder escrever"). O conteúdo dos parágrafos já vem em HTML seguro."""
    from markupsafe import Markup

    dados = ler_dados(doc)
    saida = []
    for tipo, conteudo in blocos(texto_do_contrato(doc)):
        if tipo == "titulo":
            saida.append((tipo, preencher(conteudo, {**dados, "numero_contrato": doc.numero})))
            continue
        html, pos = [], 0
        for m in CAMPO.finditer(conteudo):
            html.append(escape(conteudo[pos:m.start()]))
            campo, pos = m.group(1).lower(), m.end()
            if campo == "numero_contrato":
                html.append(escape(doc.numero or ""))
                continue
            rotulo = rotulos.get(campo) or campo.replace("_", " ")
            html.append('<span class="campo-vivo" contenteditable="plaintext-only" spellcheck="false" role="textbox" '
                        f'data-campo="{escape(campo)}" data-rotulo="{escape(rotulo, {chr(34): "&quot;"})}" '
                        f'aria-label="{escape(rotulo, {chr(34): "&quot;"})}">{escape(str(dados.get(campo) or "").strip())}</span>')
        html.append(escape(conteudo[pos:]))
        saida.append((tipo, Markup("".join(html).replace("\n", "<br>"))))
    return saida


# ---------------------------------------------------------------- PDF


@dataclass
class Assinaturas:
    agencia: str
    parte: str


def _eh_titulo(linha: str) -> bool:
    letras = [c for c in linha if c.isalpha()]
    return 3 <= len(letras) and all(c.isupper() for c in letras) and len(linha) <= 120


def blocos(texto: str) -> list[tuple[str, str]]:
    """O texto em blocos para mostrar: ("titulo", linha) para linha toda em maiúsculas, ("paragrafo", texto)."""
    saida = []
    for bloco in re.split(r"\n\s*\n", (texto or "").strip()):
        linhas = [linha.strip() for linha in bloco.split("\n") if linha.strip()]
        if not linhas:
            continue
        if len(linhas) == 1 and _eh_titulo(linhas[0]):
            saida.append(("titulo", linhas[0]))
        else:
            saida.append(("paragrafo", "\n".join(linhas)))
    return saida


def comeca_com_titulo(texto: str) -> bool:
    """O texto já abre com o título (linha em maiúsculas)? Então o título do contrato não se repete em cima."""
    b = blocos(texto)
    return bool(b) and b[0][0] == "titulo"


def pdf(doc: DocumentoContrato, agencia: dict[str, str]) -> bytes:
    """O contrato em PDF (A4): título, texto, assinaturas e, quando aceito, o registro do aceite eletrônico."""
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_JUSTIFY
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    from ..propostas.pdf import _fontes

    _fontes()
    base = dict(fontName="montserrat-400", fontSize=10.5, leading=15.5, textColor=colors.HexColor("#1b2330"))
    corpo = ParagraphStyle("corpo", alignment=TA_JUSTIFY, spaceAfter=7, **base)
    titulo = ParagraphStyle("titulo", **{**base, "fontName": "montserrat-700", "fontSize": 13, "leading": 18},
                            alignment=TA_CENTER, spaceAfter=14)
    secao = ParagraphStyle("secao", **{**base, "fontName": "montserrat-700"}, spaceBefore=6, spaceAfter=5)
    pequeno = ParagraphStyle("pequeno", **{**base, "fontSize": 8.5, "leading": 12, "textColor": colors.HexColor("#4a5568")})
    centro = ParagraphStyle("centro", parent=pequeno, alignment=TA_CENTER)

    saida = io.BytesIO()
    nome_agencia = agencia.get("agencia_nome") or "Agência"
    documento = SimpleDocTemplate(saida, pagesize=A4, leftMargin=2.2 * cm, rightMargin=2.2 * cm, topMargin=2 * cm,
                                  bottomMargin=2 * cm, title=doc.titulo, author=nome_agencia)
    texto = texto_atual(doc)
    partes = [] if comeca_com_titulo(texto) else [Paragraph(escape(doc.titulo.upper()), titulo)]
    for i, (tipo, conteudo) in enumerate(blocos(texto)):
        if tipo == "titulo":
            partes.append(Paragraph(escape(conteudo), titulo if i == 0 else secao))
        else:
            # a fonte do PDF não tem a seta: vira travessão
            partes.append(Paragraph(escape(conteudo.replace("→", "–")).replace("\n", "<br/>"), corpo))

    if doc.status == "aceito" and doc.aceito_em:
        registro = (f"<b>Aceito eletronicamente</b> por {escape(doc.aceito_nome or '')}"
                    f" (documento {escape(_documento(doc.aceito_documento))}) em {doc.aceito_em:%d/%m/%Y às %H:%M:%S},"
                    f" pelo link enviado pela {escape(nome_agencia)}. IP {escape(doc.aceito_ip or '—')}."
                    f"<br/>Código de verificação do texto (SHA-256): {escape(doc.impressao or '')}")
        caixa = Table([[Paragraph(registro, pequeno)]], colWidths=[16.6 * cm])
        caixa.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), 0.8, colors.HexColor("#1b468f")),
                                   ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#eef3fb")),
                                   ("LEFTPADDING", (0, 0), (-1, -1), 9), ("RIGHTPADDING", (0, 0), (-1, -1), 9),
                                   ("TOPPADDING", (0, 0), (-1, -1), 7), ("BOTTOMPADDING", (0, 0), (-1, -1), 7)]))
        partes += [Spacer(1, 16), KeepTogether([caixa])]
    else:
        def linha_assinatura(nome: str, detalhe: str) -> list:
            return [Paragraph("_" * 42, centro), Paragraph(f"<b>{escape(nome)}</b>", centro), Paragraph(escape(detalhe), centro)]

        dados = ler_dados(doc)
        quem_agencia = agencia.get("agencia_responsavel") or nome_agencia
        detalhe_agencia = nome_agencia + (f" · CNPJ {agencia['agencia_cnpj']}" if agencia.get("agencia_cnpj") else "")
        quem_parte = dados.get("responsavel") if doc.tipo == "agencia" and dados.get("responsavel") else (doc.parte_nome or "Contratante")
        detalhe_parte = (dados.get("razao_social") or dados.get("nome") or "") if doc.tipo == "agencia" else (
            f"CPF {dados['cpf']}" if dados.get("cpf") else "")
        tabela = Table([[linha_assinatura(quem_agencia, detalhe_agencia), linha_assinatura(quem_parte, detalhe_parte)]],
                       colWidths=[8.3 * cm, 8.3 * cm])
        tabela.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))
        partes += [Spacer(1, 40), KeepTogether([tabela])]

    def rodape(canvas, documento_):
        canvas.saveState()
        canvas.setFont("montserrat-400", 7.5)
        canvas.setFillColor(colors.HexColor("#6b7686"))
        canvas.drawString(2.2 * cm, 1.2 * cm, f"{nome_agencia} · Contrato nº {doc.numero}")
        canvas.drawRightString(A4[0] - 2.2 * cm, 1.2 * cm, f"Página {documento_.page}")
        canvas.restoreState()

    documento.build(partes, onFirstPage=rodape, onLaterPages=rodape)
    return saida.getvalue()
