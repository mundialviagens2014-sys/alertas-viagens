"""Histórico do Manager que não é cadastro: pedidos de emissão, compras externas de milhas, lançamentos e contratos.

As planilhas são as geradas a partir da exportação do Manager (uma linha por registro, com o ID do Manager na
primeira coluna). O ID do Manager fica gravado: importar de novo não duplica, só completa o que estiver vazio.

Lançamentos do Manager entram com status "historico": aparecem na conta e na lista de lançamentos, mas não mexem no
saldo (o saldo inicial importado já é o resultado de todos eles).
"""
import json
from datetime import date, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..importacao import _texto
from ..models import ProgramaMilhas
from ..models_mvo import Colaborador, CompraExterna, ContaPrograma, Contrato, Emissao, Fornecedor, Lancamento, PedidoEmissao
from ..parser import _normalizar
from ..programas import nome_programa
from ..servicos import ajustar_nome
from .contas import so_digitos

TIPOS = {
    "pedidos": "Pedidos de emissão (histórico)",
    "compras": "Compras externas de milhas (histórico)",
    "lancamentos": "Lançamentos das contas (histórico, sem mexer no saldo)",
    "contratos": "Contratos dos colaboradores",
}

# a primeira coluna de cada planilha diz o que ela é
ID_COLUNA = {
    "pedidos": "id pedido",
    "compras": "id compra externa",
    "lancamentos": "id lancamento",
    "contratos": "id contrato",
}

REGRAS: dict[str, list[tuple[str, tuple[str, ...]]]] = {
    "pedidos": [
        ("id_manager", ("id pedido",)),
        ("id_emissao", ("id emissao",)),
        ("criado_em", ("criado em", "data do pedido")),
        ("situacao", ("situacao", "status")),
        ("requisitante", ("quem pediu", "requisitante", "solicitante")),
        ("registrado_por", ("registrado por",)),
        ("tipo_pedido", ("tipo de pedido", "tipo")),
        ("origem", ("origem",)),
        ("destino", ("destino",)),
        ("data_volta", ("data volta", "data da volta")),
        ("data_ida", ("data ida", "data da ida")),
        ("programa", ("programa",)),
        ("qtd_passageiros", ("qtd passageiros", "quantidade de passageiros")),
        ("passageiros", ("passageiro",)),
        ("preco", ("preco combinado", "valor")),
        ("observacoes", ("observ",)),
    ],
    "compras": [
        ("id_manager", ("id compra externa",)),
        ("id_emissao", ("id emissao",)),
        ("data", ("data da compra", "data")),
        ("situacao", ("situacao", "status")),
        ("documento_fornecedor", ("cpf/cnpj fornecedor", "documento do fornecedor")),
        ("fornecedor", ("fornecedor", "vendedor")),
        ("programa", ("programa",)),
        ("pontos", ("pontos", "milhas")),
        ("valor", ("valor",)),
        ("observacoes", ("observ",)),
        ("registrado_por", ("registrada por", "registrado por")),
    ],
    "lancamentos": [
        ("id_manager", ("id lancamento",)),
        ("id_emissao", ("id emissao",)),
        ("efetivacao", ("efetivacao",)),
        ("data", ("data",)),
        ("tipo", ("tipo",)),
        ("situacao", ("situacao", "status")),
        ("cpf", ("cpf",)),
        ("colaborador", ("colaborador", "titular")),
        ("programa", ("programa",)),
        ("pontos", ("pontos",)),
        ("valor", ("valor",)),
        ("observacoes", ("observ",)),
    ],
    "contratos": [
        ("id_manager", ("id contrato",)),
        ("cpf", ("cpf",)),
        ("colaborador", ("colaborador", "titular")),
        ("tipo", ("tipo",)),
        ("programa", ("programa",)),
        ("vencimento", ("vencimento",)),
        ("inicio", ("inicio",)),
        ("valor_resgate", ("valor de resgate", "resgate")),
        ("situacao", ("situacao", "status")),
        ("observacoes", ("observ",)),
    ],
}

OBRIGATORIAS = {"pedidos": ("id_manager",), "compras": ("id_manager",), "lancamentos": ("id_manager", "pontos"),
                "contratos": ("id_manager",)}

NOMES_CAMPOS = {
    "id_emissao": "ID da emissão no Manager", "criado_em": "Criado em", "requisitante": "Quem pediu",
    "registrado_por": "Registrado por", "tipo_pedido": "Tipo de pedido", "data_ida": "Data da ida",
    "preco": "Preço combinado", "data": "Data", "documento_fornecedor": "CPF/CNPJ do fornecedor",
    "fornecedor": "Fornecedor", "valor": "Valor", "efetivacao": "Efetivação", "tipo": "Tipo", "cpf": "CPF",
    "colaborador": "Colaborador", "vencimento": "Vencimento", "inicio": "Início",
    "valor_resgate": "Valor de resgate",
}

MODELOS = {
    "pedidos": (["ID pedido (Manager)", "Criado em", "Situação", "Quem pediu", "Tipo de pedido", "Origem", "Destino",
                 "Data ida", "Data volta", "Programa", "Qtd passageiros", "Passageiros", "Preço combinado",
                 "Observação", "Registrado por", "ID emissão (Manager)"],
                [[19743151, "20/01/2026 08:28", "Aguardando", "Hebert Vasconcelos", "Simples", "GRU", "CGH",
                  "09/02/2026", "", "AMERICAN_AIRLINES", 1, "HEBERT VASCONCELOS - 089.255.593-90", 884.5,
                  "IDA: G3-2095", "Hebert Vasconcelos", ""]]),
    "compras": (["ID compra externa (Manager)", "Data da compra", "Situação", "Fornecedor", "CPF/CNPJ fornecedor",
                 "Programa", "Pontos", "Valor (R$)", "Observação", "Registrada por", "ID emissão (Manager)"],
                [[56296151, "23/11/2026", "Emitida", "Fly Guru", "", "LATAM_PASS", 20002, 642.42, "Loc QGCGAN",
                  "mundial_janny", 56296601]]),
    "lancamentos": (["ID lançamento (Manager)", "Data", "Efetivação", "Tipo", "Situação", "Colaborador", "CPF",
                     "Programa", "Pontos", "Valor (R$)", "Observação", "ID emissão (Manager)"],
                    [[12651, "05/06/2025 08:40", "05/06/2025", "BUY", "ACTIVE", "Luciana Ferreira", "026.214.139-60",
                      "LATAM_PASS", 25000, 567.06, "", ""]]),
    "contratos": (["ID contrato (Manager)", "Colaborador", "CPF", "Tipo", "Programa", "Início", "Vencimento",
                   "Valor de resgate", "Situação", "Observação"],
                  [[499801, "Francisco de Assis Vale Junior", "026.883.523-01", "DIAMANTE", "", "30/03/2024",
                    "30/03/2025", 750, "ATIVO", ""]]),
}

STATUS_PEDIDO = {"aguardando": "aguardando", "waiting": "aguardando", "emitido": "emitido", "emitted": "emitido",
                 "cancelado": "cancelado", "closed": "cancelado", "canceled": "cancelado", "fechado": "cancelado"}

# (tipo no Manager, entrada?) -> tipo no MVO e o que vai na observação
_TIPO_LANC = {
    "buy": ("compra", "ajuste_saida"), "emission": ("ajuste_entrada", "emissao"),
    "expiration": ("ajuste_entrada", "expiracao"), "transference": ("transferencia_entrada", "transferencia_saida"),
    "rescue": ("ajuste_entrada", "resgate"), "personal_rescue": ("ajuste_entrada", "resgate"),
    "implantation": ("ajuste_entrada", "ajuste_saida"), "bonus": ("bonus", "ajuste_saida"),
    "accumulation": ("bonus", "ajuste_saida"), "personal_accumulation": ("bonus", "ajuste_saida"),
    "reversal": ("ajuste_entrada", "ajuste_saida"), "refund": ("ajuste_entrada", "ajuste_saida"),
}
NOME_TIPO_MANAGER = {
    "buy": "Compra", "emission": "Emissão", "expiration": "Expiração", "transference": "Transferência",
    "rescue": "Resgate", "personal_rescue": "Resgate pessoal", "implantation": "Implantação de saldo",
    "bonus": "Bônus", "accumulation": "Acúmulo", "personal_accumulation": "Acúmulo pessoal", "reversal": "Estorno",
    "refund": "Reembolso",
}


def detectar(norm_titulos: list[str]) -> str | None:
    primeira = norm_titulos[0] if norm_titulos else ""
    for tipo, chave in ID_COLUNA.items():
        if chave in primeira:
            return tipo
    return None


def _num(valor) -> float | None:
    if valor in (None, ""):
        return None
    if isinstance(valor, (int, float)):
        return float(valor)
    texto = _texto(valor).replace("R$", "").replace(" ", "")
    if "," in texto:
        texto = texto.replace(".", "").replace(",", ".")
    try:
        return float(texto)
    except ValueError:
        return None


def _inteiro(valor) -> int | None:
    n = _num(valor)
    return int(round(n)) if n is not None else None


def _chave(nome: str | None) -> str:
    return " ".join(_normalizar(nome or "").split())


def analisar(db: Session, tipo: str, mapa: dict[str, int], corpo: list[tuple[int, list]], linha_cls,
             data_hora, data) -> list:
    """Confere a planilha sem gravar. `linha_cls`, `data_hora` e `data` vêm do importar_manager (evita import
    circular)."""

    def celula(linha, campo):
        i = mapa.get(campo)
        return linha[i] if i is not None and i < len(linha) else None

    modelo = {"pedidos": PedidoEmissao, "compras": CompraExterna, "lancamentos": Lancamento,
              "contratos": Contrato}[tipo]
    ja = set(db.scalars(select(modelo.id_manager).where(modelo.id_manager.is_not(None))))
    emissoes = dict(db.execute(select(Emissao.id_manager, Emissao.id).where(Emissao.id_manager.is_not(None))).all())
    programas = list(db.scalars(select(ProgramaMilhas.nome)))
    contas: dict[tuple, int] = {}
    colab_cpf: dict[str, int] = {}
    if tipo in ("lancamentos", "contratos"):
        for conta_id, programa, cpf in db.execute(
                select(ContaPrograma.id, ContaPrograma.programa, Colaborador.cpf).join(Colaborador)
                .order_by(ContaPrograma.ativa.desc(), ContaPrograma.id)):
            if cpf:
                contas.setdefault((cpf, programa), conta_id)
        colab_cpf = dict(db.execute(select(Colaborador.cpf, Colaborador.id).where(Colaborador.cpf.is_not(None))).all())
    fornecedores = []
    if tipo == "compras":
        fornecedores = db.execute(select(Fornecedor.id, Fornecedor.nome, Fornecedor.documento)).all()
    forn_doc = {f.documento: f.id for f in fornecedores if f.documento}
    forn_nome = {_chave(f.nome): f.id for f in fornecedores}

    itens = []
    vistos: set[int] = set()
    for numero, bruta in corpo:
        if not any(_texto(c) for c in bruta):
            continue
        item = linha_cls(numero=numero, destino=tipo)
        d = item.dados
        id_m = _inteiro(celula(bruta, "id_manager"))
        d["id_manager"] = id_m
        d["observacoes"] = _texto(celula(bruta, "observacoes")) or None
        id_em = _inteiro(celula(bruta, "id_emissao"))
        d["emissao_id"] = emissoes.get(id_em) if id_em else None
        if not id_m:
            item.acao = "erro"
            item.mensagens.append("sem o ID do Manager")
            itens.append(item)
            continue
        if id_m in vistos:
            item.acao = "ignorar"
            item.mensagens.append("repetida na planilha")
            itens.append(item)
            continue
        vistos.add(id_m)
        if id_m in ja:
            item.acao = "ignorar"
            item.mensagens.append("já importado")
            itens.append(item)
            continue
        item.acao = "criar"
        if id_em and not d["emissao_id"]:
            item.mensagens.append(f"emissão {id_em} do Manager não está no MVO: fica sem o vínculo")

        if tipo == "pedidos":
            situacao = _normalizar(_texto(celula(bruta, "situacao")))
            d["status"] = STATUS_PEDIDO.get(situacao, "aguardando")
            d["criado_em"] = data_hora(celula(bruta, "criado_em"))
            d["requisitante_nome"] = _texto(celula(bruta, "requisitante"))[:160] or None
            d["usuario"] = _texto(celula(bruta, "registrado_por"))[:120] or None
            tp = _normalizar(_texto(celula(bruta, "tipo_pedido")))
            d["tipo_emissao"] = "ida_volta" if "volta" in tp else "multitrecho" if "multi" in tp else "simples"
            d["origem"] = _texto(celula(bruta, "origem")).upper()[:3] or None
            d["destino"] = _texto(celula(bruta, "destino")).upper()[:3] or None
            d["data_ida"] = data(celula(bruta, "data_ida"))
            d["data_volta"] = data(celula(bruta, "data_volta"))
            d["programa"] = nome_programa(_texto(celula(bruta, "programa")), programas) or None
            d["qtd_passageiros"] = _inteiro(celula(bruta, "qtd_passageiros")) or 1
            d["passageiros"] = _texto(celula(bruta, "passageiros")) or None
            d["preco_combinado"] = _num(celula(bruta, "preco"))
        elif tipo == "compras":
            situacao = _normalizar(_texto(celula(bruta, "situacao")))
            d["status"] = "cancelada" if "cancel" in situacao else "paga"
            d["data_compra"] = data(celula(bruta, "data")) or date.today()
            nome_f = " ".join(_texto(celula(bruta, "fornecedor")).split())
            doc_f = so_digitos(_texto(celula(bruta, "documento_fornecedor")))
            d["fornecedor_id"] = (forn_doc.get(doc_f) if doc_f else None) or forn_nome.get(_chave(nome_f))
            if nome_f and not d["fornecedor_id"]:
                item.mensagens.append(f"fornecedor “{nome_f}” não está no MVO: fica só o nome na observação")
                d["observacoes"] = "; ".join(x for x in (f"Fornecedor {nome_f}", d["observacoes"]) if x)
            d["programa"] = nome_programa(_texto(celula(bruta, "programa")), programas) or None
            d["pontos"] = _inteiro(celula(bruta, "pontos"))
            d["valor"] = _num(celula(bruta, "valor"))
            d["usuario"] = _texto(celula(bruta, "registrado_por"))[:120] or None
        elif tipo == "lancamentos":
            cpf = so_digitos(_texto(celula(bruta, "cpf")))[:11]
            programa = nome_programa(_texto(celula(bruta, "programa")), programas)
            d["conta_id"] = contas.get((cpf, programa)) if cpf and programa else None
            if not d["conta_id"]:
                item.acao = "erro"
                quem = _texto(celula(bruta, "colaborador")) or cpf or "sem nome"
                item.mensagens.append(f"conta de {quem} na {programa or 'programa não informado'} não está no MVO")
                itens.append(item)
                continue
            pontos = _inteiro(celula(bruta, "pontos")) or 0
            chave = _normalizar(_texto(celula(bruta, "tipo"))).replace(" ", "_")
            entrada, saida = _TIPO_LANC.get(chave, ("ajuste_entrada", "ajuste_saida"))
            d["tipo"] = entrada if pontos >= 0 else saida
            d["pontos"] = pontos
            valor = _num(celula(bruta, "valor"))
            d["valor"] = abs(valor) if valor is not None else None
            d["data_lancamento"] = data_hora(celula(bruta, "data"))
            d["data_efetivacao"] = (data(celula(bruta, "efetivacao")) or
                                    (d["data_lancamento"].date() if d["data_lancamento"] else None))
            if not d["data_efetivacao"]:
                item.acao = "erro"
                item.mensagens.append("sem data")
                itens.append(item)
                continue
            situacao = _normalizar(_texto(celula(bruta, "situacao")))
            d["status"] = "cancelado" if "cancel" in situacao else "historico"
            nome_tipo = NOME_TIPO_MANAGER.get(chave, _texto(celula(bruta, "tipo")))
            d["observacoes"] = " · ".join(x for x in (f"Manager: {nome_tipo}", d["observacoes"]) if x)
        elif tipo == "contratos":
            cpf = so_digitos(_texto(celula(bruta, "cpf")))[:11]
            d["colaborador_id"] = colab_cpf.get(cpf) if cpf else None
            if not d["colaborador_id"]:
                item.acao = "erro"
                item.mensagens.append(f"colaborador {_texto(celula(bruta, 'colaborador')) or cpf} não está no MVO")
                itens.append(item)
                continue
            d["tipo"] = ajustar_nome(_texto(celula(bruta, "tipo")))[:60] or None
            d["programa"] = nome_programa(_texto(celula(bruta, "programa")), programas) or None
            d["data_inicio"] = data(celula(bruta, "inicio"))
            d["data_vencimento"] = data(celula(bruta, "vencimento"))
            d["valor_resgate"] = _num(celula(bruta, "valor_resgate"))
            situacao = _normalizar(_texto(celula(bruta, "situacao")))
            d["status"] = ("cancelado" if "cancel" in situacao else
                           "encerrado" if any(s in situacao for s in ("encerr", "inativ", "venc")) else "ativo")
        itens.append(item)
    return itens


def gravar(db: Session, item, usuario: str | None) -> None:
    d = item.dados
    tipo = item.destino
    if tipo == "pedidos":
        db.add(PedidoEmissao(
            id_manager=d["id_manager"], criado_em=d["criado_em"] or datetime.now(), status=d["status"],
            requisitante_nome=d["requisitante_nome"], tipo_emissao=d["tipo_emissao"], programa=d["programa"],
            origem=d["origem"], destino=d["destino"], data_ida=d["data_ida"], data_volta=d["data_volta"],
            qtd_passageiros=d["qtd_passageiros"], passageiros=d["passageiros"], observacoes=d["observacoes"],
            preco_combinado=d["preco_combinado"], emissao_id=d["emissao_id"], usuario=d["usuario"] or usuario,
        ))
    elif tipo == "compras":
        db.add(CompraExterna(
            id_manager=d["id_manager"], data_compra=d["data_compra"], fornecedor_id=d["fornecedor_id"],
            programa=d["programa"], pontos=d["pontos"], valor=d["valor"], status=d["status"],
            observacao=d["observacoes"], usuario=d["usuario"] or usuario,
        ))
        # a emissão de balcão do Manager ganha o fornecedor, se ainda não tiver
        if d["emissao_id"] and d["fornecedor_id"]:
            emissao = db.get(Emissao, d["emissao_id"])
            if emissao and not emissao.fornecedor_id:
                emissao.fornecedor_id = d["fornecedor_id"]
    elif tipo == "lancamentos":
        db.add(Lancamento(
            id_manager=d["id_manager"], conta_id=d["conta_id"], tipo=d["tipo"], pontos=d["pontos"], valor=d["valor"],
            data_lancamento=d["data_lancamento"] or datetime.combine(d["data_efetivacao"], datetime.min.time()),
            data_efetivacao=d["data_efetivacao"], emissao_id=d["emissao_id"], observacao=d["observacoes"],
            status=d["status"], usuario="Manager",
        ))
    elif tipo == "contratos":
        db.add(Contrato(
            id_manager=d["id_manager"], colaborador_id=d["colaborador_id"], tipo=d["tipo"], programa=d["programa"],
            status=d["status"], data_inicio=d["data_inicio"], data_vencimento=d["data_vencimento"],
            valor_resgate=d["valor_resgate"], observacoes=d["observacoes"],
        ))


def passageiros_do_json(texto) -> str:
    """Passageiros do Manager (JSON) em linhas "NOME - CPF"."""
    try:
        lista = json.loads(texto or "[]")
    except (TypeError, ValueError):
        return ""
    linhas = []
    for p in lista:
        nome = " ".join(str(p.get("name") or "").split())
        cpf = p.get("cpf") or ""
        linhas.append(f"{nome} - {cpf}" if cpf else nome)
    return "\n".join(l for l in linhas if l)
