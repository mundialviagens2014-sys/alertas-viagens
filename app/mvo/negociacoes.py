"""Negociação de milhas (13/12/2026): o ponto de entrada das milhas no estoque.

Pedido do dono: registrar toda negociação de compra de milhas com um vendedor, mesmo a que não fecha (para medir a
conversão); dizer de onde veio (Oktoplus, WhatsApp...); acompanhar o andamento (na Oktoplus a negociação fica em
espera até a agência chamar o vendedor); fazer a triagem antes de fechar; e, concluída, dar entrada no estoque
só com a quantidade que o vendedor anunciou.

Prazos (o vencimento nunca cai em sábado, domingo ou feriado: vai para o próximo dia útil):
- antecipado: paga em 5 dias úteis;
- após utilização, prazo curto: paga cada uso em 1 dia útil, proporcional ao que foi usado;
- após utilização, 30 dias corridos: no dia 30 paga o que foi usado até lá; o que for usado depois, em 1 dia útil.
As contas a pagar pelo uso são a segunda etapa (ainda não feitas aqui).
"""
from __future__ import annotations

import base64
import re
from datetime import date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models_mvo import (MOTIVOS_NEGOCIACAO, Colaborador, ContaPrograma, NegociacaoMilhas)
from ..programas import PROGRAMA_DA_COMPANHIA
from .contas import ErroMVO, lancar, so_digitos
from .contratos_doc import documento_valido
from .dias_uteis import somar_dias_corridos, somar_dias_uteis

DIAS_UTEIS_ANTECIPADO = 5
DIAS_CORRIDOS_LONGO = 30


# Comissão da Oktoplus (regra do dono, 15/12/2026): a % sai da quantidade de milhas, igual para qualquer programa, e
# não é digitada. Até 20.000 → 5%; 20.001 a 50.000 → 5,5%; 50.001 a 100.000 → 6%; acima de 100.000 → 6,6%.
FAIXAS_OKTOPLUS: tuple[tuple[int | None, float], ...] = ((20_000, 5.0), (50_000, 5.5), (100_000, 6.0), (None, 6.6))


def comissao_oktoplus_pct(pontos: int | None) -> float | None:
    """A % da comissão da Oktoplus para essa quantidade de milhas; None sem quantidade."""
    if not pontos or pontos <= 0:
        return None
    return next(pct for ate, pct in FAIXAS_OKTOPLUS if ate is None or pontos <= ate)


def aplicar_comissao(n: NegociacaoMilhas) -> None:
    """Põe na negociação a % e o valor da comissão: pela tabela na Oktoplus; nas outras origens não há comissão."""
    n.comissao_pct = comissao_oktoplus_pct(n.pontos) if n.origem == "oktoplus" else None
    n.comissao = round((n.valor or 0) * n.comissao_pct / 100, 2) if n.comissao_pct is not None else None


def eh_smiles(n: NegociacaoMilhas) -> bool:
    return "smiles" in (n.programa or "").lower()


def consulta_obrigatoria(n: NegociacaoMilhas) -> bool:
    """A consulta de nome (SPC/Serasa) só é dispensada no após utilização de 30 dias."""
    return n.modalidade != "uso_30"


def pendencias(n: NegociacaoMilhas) -> list[str]:
    """O que falta para poder concluir (lista vazia = pode concluir)."""
    falta = []
    if not (n.vendedor_nome or "").strip():
        falta.append("Nome do vendedor")
    if not documento_valido(n.vendedor_cpf or "") or len(so_digitos(n.vendedor_cpf)) != 11:
        falta.append("CPF do vendedor (válido)")
    if not n.programa:
        falta.append("Programa")
    if not n.pontos or n.pontos <= 0:
        falta.append("Quantidade de milhas")
    if n.valor is None or n.valor <= 0:
        falta.append("Valor a pagar ao vendedor")
    if n.consulta_nome == "restricao" and n.modalidade == "antecipado":
        falta.append("Nome com restrição não pode ser antecipado: proponha ao vendedor o pagamento após utilização "
                     "(se ele não aceitar, marque como não fechada)")
    if consulta_obrigatoria(n):
        if not n.consulta_nome:
            falta.append("Consulta de nome (SPC/Serasa)")
        elif n.consulta_custo is None:
            falta.append("Custo da consulta de nome (se não houve, preencha 0)")
    if n.cpfs_usados is None:
        falta.append("Conferência da conta: CPFs já utilizados")
    if not n.pontuacao_confere:
        falta.append("Conferência da conta: a pontuação existe")
    if not n.sem_bloqueio:
        falta.append("Conferência da conta: sem bloqueio nem pendência")
    if eh_smiles(n) and not n.teste_emissao:
        falta.append("Teste de emissão na Smiles (pede facial ou não)")
    if n.origem != "oktoplus" and not n.contrato_enviado:
        falta.append("Contrato enviado ao vendedor (fora da Oktoplus)")
    return falta


def alertas(n: NegociacaoMilhas) -> list[str]:
    """Avisos que não travam, mas que a pessoa precisa ver antes de fechar."""
    avisos = []
    if n.consulta_nome == "restricao":
        avisos.append("O nome do vendedor tem restrição no SPC/Serasa: só pode ser pago após utilização. Se ele não "
                      "aceitar a mudança, a negociação é recusada (motivo: nome com restrição).")
    if n.validade_data and n.status != "concluida" and (n.validade_data - date.today()).days <= 30:
        avisos.append(f"As próximas milhas desta conta vencem em {n.validade_data:%d/%m/%Y}: vocês costumam pegar só "
                      "contas com mais de 30 dias de validade.")
    if n.teste_emissao == "pede_facial":
        avisos.append("A conta pede facial na emissão: quem for emitir vê esse aviso na Disponibilidade e no "
                      "formulário da emissão.")
    return avisos


def iniciar_contato(n: NegociacaoMilhas) -> None:
    if n.status == "aguardando":
        n.status, n.contato_em = "andamento", datetime.now()


def _conta_do_vendedor(db: Session, n: NegociacaoMilhas) -> ContaPrograma:
    cpf = so_digitos(n.vendedor_cpf)
    col = db.scalar(select(Colaborador).where(Colaborador.cpf == cpf))
    if col is None:
        col = Colaborador(nome=" ".join((n.vendedor_nome or "").upper().split()), cpf=cpf,
                          telefone=so_digitos(n.vendedor_telefone) or None, pix=n.chave_pix or None)
        db.add(col)
        db.flush()
    else:
        col.telefone = col.telefone or so_digitos(n.vendedor_telefone) or None
        col.pix = col.pix or n.chave_pix or None
    conta = db.scalar(select(ContaPrograma).where(ContaPrograma.colaborador_id == col.id, ContaPrograma.programa == n.programa))
    if conta is None:
        conta = ContaPrograma(colaborador_id=col.id, programa=n.programa)
        db.add(conta)
        db.flush()
    n.colaborador_id, n.conta_id = col.id, conta.id
    return conta


def concluir(db: Session, n: NegociacaoMilhas, usuario: str | None, hoje: date | None = None) -> None:
    """Fecha a negociação e dá entrada no estoque com a quantidade anunciada e o custo real (vendedor + comissão +
    consulta). O vendedor vira colaborador (pelo CPF) com a conta do programa."""
    if n.status == "concluida":
        return
    falta = pendencias(n)
    if falta:
        raise ErroMVO("Falta para concluir: " + "; ".join(falta) + ".")
    hoje = hoje or date.today()
    conta = _conta_do_vendedor(db, n)
    origem = "Oktoplus" + (f", op. {n.numero_op}" if n.numero_op else "") if n.origem == "oktoplus" else n.origem
    lanc = lancar(db, conta, "compra", n.pontos, valor=n.custo_total, data_efetivacao=hoje, usuario=usuario,
                  observacao=f"Negociação de milhas nº {n.id} ({origem})")
    n.lancamento_id = lanc.id
    if n.teste_emissao:   # o emissor precisa saber antes de usar a conta
        conta.pede_facial = n.teste_emissao == "pede_facial"
    from .validade import registrar_lote

    registrar_lote(db, conta, n.validade_pontos, n.validade_data, usuario, n.id)   # as milhas mais perto de vencer
    n.status, n.concluida_em = "concluida", datetime.now()
    n.contato_em = n.contato_em or n.concluida_em
    n.motivo = n.motivo_detalhe = None
    if n.modalidade == "antecipado":
        n.vencimento = somar_dias_uteis(hoje, DIAS_UTEIS_ANTECIPADO)
    elif n.modalidade == "uso_30":
        n.vencimento = somar_dias_corridos(hoje, DIAS_CORRIDOS_LONGO)
    else:
        n.vencimento = None
    db.flush()
    from .pagamentos_milhas import ao_concluir

    ao_concluir(db, n, hoje)   # o antecipado inteiro e a comissão da Oktoplus viram contas a pagar


def nao_fechar(n: NegociacaoMilhas, motivo: str, detalhe: str | None) -> None:
    if n.status == "concluida":
        raise ErroMVO("Negociação concluída não vira \"não fechada\": as milhas já entraram no estoque.")
    if motivo not in MOTIVOS_NEGOCIACAO:
        raise ErroMVO("Escolha o motivo de a negociação não ter fechado.")
    detalhe = " ".join((detalhe or "").split())
    if motivo.endswith("_outro") and not detalhe:
        raise ErroMVO("Descreva o motivo no campo de detalhe.")
    n.status, n.motivo, n.motivo_detalhe = "nao_fechada", motivo, detalhe or None
    n.contato_em = n.contato_em or datetime.now()


def reabrir(n: NegociacaoMilhas) -> None:
    if n.status == "nao_fechada":
        n.status, n.motivo, n.motivo_detalhe = "andamento", None, None


def conversao(db: Session, desde: date | None = None) -> dict:
    """Números do topo da lista: quantas fecharam, quantas não, a taxa e as milhas que não entraram."""
    consulta = select(NegociacaoMilhas.status, func.count(), func.coalesce(func.sum(NegociacaoMilhas.pontos), 0),
                      func.coalesce(func.sum(NegociacaoMilhas.valor), 0)).where(NegociacaoMilhas.ref_importacao.is_(None)) \
        .group_by(NegociacaoMilhas.status)
    if desde:
        consulta = consulta.where(NegociacaoMilhas.data_negociacao >= datetime.combine(desde, datetime.min.time()))
    por = {s: {"qtd": q, "pontos": int(p or 0), "valor": float(v or 0)} for s, q, p, v in db.execute(consulta)}
    vazio = {"qtd": 0, "pontos": 0, "valor": 0.0}
    fechadas, perdidas = por.get("concluida", vazio), por.get("nao_fechada", vazio)
    decididas = fechadas["qtd"] + perdidas["qtd"]
    return {"aguardando": por.get("aguardando", vazio), "andamento": por.get("andamento", vazio), "concluida": fechadas,
            "nao_fechada": perdidas, "taxa": round(fechadas["qtd"] / decididas * 100) if decididas else None}


# ---------------------------------------------------------------- ler o print da Oktoplus

_T, _N = {"type": "STRING"}, {"type": "NUMBER"}
ESQUEMA_PRINT = {
    "type": "OBJECT",
    "properties": {"negociacoes": {"type": "ARRAY", "items": {
        "type": "OBJECT",
        "properties": {"numero_op": _T, "data": _T, "hora": _T, "companhia": _T, "pontos": _N, "tipo": _T,
                       "valor_negociado": _N, "valor_a_pagar": _N, "vendedor": _T},
        "required": ["numero_op", "pontos"],
    }}},
    "required": ["negociacoes"],
}
INSTRUCOES_PRINT = """Esta imagem é uma foto ou print da lista de negociações da plataforma Oktoplus (compra de milhas).
Cada linha tem: Status, N. OP (número da operação), Data (dd/mm/aaaa e hora), Cia Aérea (logotipo: GOL, LATAM, Azul,
TAP...), Pts Negociados (número com ponto de milhar e, embaixo, "antecipado" ou "após utilização"), Valor Negociado,
Valor a Pagar e Pagar em até.
Devolva TODAS as linhas visíveis, na ordem. Em cada uma:
- numero_op: só os dígitos, exatamente como aparecem;
- data: dd/mm/aaaa; hora: hh:mm;
- companhia: o nome da companhia do logotipo (GOL, LATAM, Azul, TAP, American Airlines, Iberia...);
- pontos: o número inteiro (868.000 = 868000);
- tipo: "antecipado" ou "apos_utilizacao";
- valor_negociado e valor_a_pagar: em reais, número com ponto decimal (11.631,20 = 11631.20);
- vendedor: o nome do vendedor, só se aparecer.
Não invente linhas nem valores: o que não der para ler, deixe de fora."""

COMPANHIAS = {"GOL": "Gol", "SMILES": "Gol", "LATAM": "LATAM", "TAM": "LATAM", "AZUL": "Azul", "TAP": "TAP",
              "AA": "American Airlines", "AMERICAN": "American Airlines", "AMERICAN AIRLINES": "American Airlines",
              "IBERIA": "Iberia"}


def programa_da_companhia(companhia: str | None) -> str | None:
    chave = " ".join((companhia or "").upper().split())
    return PROGRAMA_DA_COMPANHIA.get(COMPANHIAS.get(chave, (companhia or "").strip()))


def interpretar_print(lido: dict | None) -> list[dict]:
    """A resposta da IA em linhas prontas para conferir (sem gravar nada)."""
    linhas = []
    for item in (lido or {}).get("negociacoes") or []:
        op = re.sub(r"\D", "", str(item.get("numero_op") or ""))
        try:
            pontos = int(round(float(item.get("pontos") or 0)))
        except (TypeError, ValueError):
            pontos = 0
        if not op or pontos <= 0:
            continue
        quando = None
        try:
            quando = datetime.strptime(f"{str(item.get('data') or '').strip()} {str(item.get('hora') or '00:00').strip()[:5]}",
                                       "%d/%m/%Y %H:%M")
        except ValueError:
            pass
        valor = item.get("valor_a_pagar") or item.get("valor_negociado")
        try:
            valor = round(float(valor), 2) if valor else None
        except (TypeError, ValueError):
            valor = None
        tipo = str(item.get("tipo") or "").lower()
        linhas.append({"numero_op": op[:40], "data": quando, "companhia": str(item.get("companhia") or "").strip(),
                       "programa": programa_da_companhia(item.get("companhia")), "pontos": pontos, "valor": valor,
                       "modalidade": "antecipado" if "antecip" in tipo else "uso_curto",
                       "vendedor": " ".join(str(item.get("vendedor") or "").split())[:160]})
    return linhas


def ler_print(imagens: list[tuple[bytes, str]], cliente_http=None) -> list[dict]:
    from .. import ia

    partes: list[dict] = [{"text": INSTRUCOES_PRINT}]
    for dados, mime in imagens:
        partes.append({"inline_data": {"mime_type": mime, "data": base64.b64encode(dados).decode()}})
    return interpretar_print(ia.gerar_json(partes, ESQUEMA_PRINT, cliente_http=cliente_http))


def ja_registradas(db: Session, numeros: list[str]) -> set[str]:
    if not numeros:
        return set()
    return set(db.scalars(select(NegociacaoMilhas.numero_op).where(NegociacaoMilhas.numero_op.in_(numeros))))


# ---------------------------------------------------------------- print de UMA negociação (preenche a ficha)

ESQUEMA_FICHA = {
    "type": "OBJECT",
    "properties": {"numero_op": _T, "companhia": _T, "programa": _T, "pontos": _N, "tipo": _T, "valor_a_pagar": _N,
                   "valor_negociado": _N, "vendedor_nome": _T, "vendedor_cpf": _T, "vendedor_telefone": _T,
                   "chave_pix": _T},
}
INSTRUCOES_FICHA = """Esta imagem é um print da tela de UMA negociação de compra de milhas (plataforma Oktoplus ou uma
conversa). Devolva só o que estiver escrito na imagem; o que não aparecer, deixe de fora (não invente):
- numero_op: o número da operação, só dígitos;
- companhia: a companhia aérea (GOL, LATAM, Azul, TAP...) e programa: o programa de fidelidade, se aparecer;
- pontos: a quantidade de milhas negociada, número inteiro (100.000 = 100000);
- tipo: "antecipado" ou "apos_utilizacao";
- valor_a_pagar (o que o vendedor recebe) e valor_negociado: em reais, com ponto decimal;
- vendedor_nome: o nome completo do vendedor; vendedor_cpf: o CPF; vendedor_telefone: o telefone com DDD;
- chave_pix: a chave PIX, se aparecer."""


def _reais(valor) -> str:
    try:
        return f"{float(valor):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    except (TypeError, ValueError):
        return ""


def interpretar_ficha(lido: dict | None, programas: list[str] | None = None) -> dict:
    """A leitura do print nos campos do formulário da negociação (só os que vieram)."""
    lido = lido if isinstance(lido, dict) else {}
    campos: dict = {}
    op = re.sub(r"\D", "", str(lido.get("numero_op") or ""))
    if op:
        campos["numero_op"] = op[:40]
    programa = programa_da_companhia(lido.get("companhia"))
    escrito = " ".join(str(lido.get("programa") or "").split())
    for nome in programas or []:
        if escrito and (nome.lower() in escrito.lower() or escrito.lower() in nome.lower()):
            programa = nome
            break
    if programa:
        campos["programa"] = programa
    try:
        pontos = int(round(float(lido.get("pontos") or 0)))
    except (TypeError, ValueError):
        pontos = 0
    if pontos > 0:
        campos["pontos"] = pontos
    valor = lido.get("valor_a_pagar") or lido.get("valor_negociado")
    if valor and _reais(valor):
        campos["valor"] = _reais(valor)
    tipo = str(lido.get("tipo") or "").lower()
    if "antecip" in tipo:
        campos["modalidade"] = "antecipado"
    elif "utiliza" in tipo or "uso" in tipo:
        campos["modalidade"] = "uso_curto"
    nome = " ".join(str(lido.get("vendedor_nome") or "").split())
    if nome:
        campos["vendedor_nome"] = nome[:160]
    cpf = re.sub(r"\D", "", str(lido.get("vendedor_cpf") or ""))
    if len(cpf) == 11:
        campos["vendedor_cpf"] = f"{cpf[:3]}.{cpf[3:6]}.{cpf[6:9]}-{cpf[9:]}"
    telefone = re.sub(r"\D", "", str(lido.get("vendedor_telefone") or ""))
    if 10 <= len(telefone) <= 13:
        campos["vendedor_telefone"] = telefone
    pix = " ".join(str(lido.get("chave_pix") or "").split())
    if pix:
        campos["chave_pix"] = pix[:160]
    return campos


def ler_ficha(imagens: list[tuple[bytes, str]], programas: list[str] | None = None, cliente_http=None) -> dict:
    from .. import ia

    partes: list[dict] = [{"text": INSTRUCOES_FICHA}]
    for dados, mime in imagens:
        partes.append({"inline_data": {"mime_type": mime, "data": base64.b64encode(dados).decode()}})
    return interpretar_ficha(ia.gerar_json(partes, ESQUEMA_FICHA, cliente_http=cliente_http), programas)


# ---------------------------------------------------------------- histórico da planilha antiga

COLUNAS_PLANILHA = {"linha": "Linha original", "receb": "Recebimento", "nome": "Nome", "cpf": "CPF", "fora": "Fora da Oktoplus",
                    "data": "Data da compra", "pontos": "Pontos", "cia": "Cia", "valor": "Valor a pagar", "ate": "Pagar até",
                    "pagamento": "Pagamento", "pix": "Chave PIX", "banco": "Banco ou anotação", "conferir": "Conferir"}


CORTE_PENDENTES = date(2026, 11, 1)   # pendente anterior a isso fica só na observação (decisão do dono, 13/12/2026)
LIGADAS = ("cpf", "nome", "manual")
NOMES_LIGACAO = {"cpf": "ligada pelo CPF", "nome": "ligada pelo nome", "manual": "ligada à mão", "sem_conta": "sem conta no MVO",
                 "ambigua": "mais de uma conta parecida", "ja_existe": "já está no sistema novo", "sem_dados": "sem milhas ou valor"}
_SOLTAS = {"de", "da", "do", "dos", "das", "e"}


def _linha_da_planilha(linha, indice) -> dict | None:
    """Uma linha da planilha limpa nos campos da negociação (None quando não tem nome nem número de linha)."""
    def v(chave):
        i = indice.get(chave)
        return linha[i] if i is not None and i < len(linha) else None

    nome = " ".join(str(v("nome") or "").split())
    numero = v("linha")
    if not nome or numero in (None, ""):
        return None
    ref = f"planilha:{int(numero) if isinstance(numero, (int, float)) else str(numero).strip()}"[:40]
    notas = [f"Importada da planilha antiga (linha {ref.split(':')[1]})."]
    quando, ate = v("data"), v("ate")
    ate = ate.date() if isinstance(ate, datetime) else (ate if isinstance(ate, date) else None)
    if isinstance(quando, datetime):
        data_neg, tem_data = quando, True
    elif isinstance(quando, date):
        data_neg, tem_data = datetime.combine(quando, datetime.min.time()), True
    else:
        data_neg, tem_data = (datetime.combine(ate, datetime.min.time()) if ate else datetime(2020, 1, 1)), False
        notas.append("Sem data de compra na planilha" + (": usei a data do prazo." if ate else ": ficou 01/01/2020."))
    receb = str(v("receb") or "").strip().lower()
    apos_uso = "uso" in receb or "utiliza" in receb
    modalidade = "antecipado"
    if apos_uso:
        # o prazo dado: a diferença entre a data da negociação e a data de pagar
        dias = (ate - data_neg.date()).days if tem_data and ate else None
        if dias is None or dias < 0:
            modalidade = "uso_curto"
            notas.append("Após o uso sem prazo claro na planilha (datas faltando ou trocadas): ficou como prazo curto.")
        elif dias <= 20:
            modalidade = "uso_curto"
        else:
            modalidade = "uso_30"
            if dias > 45:
                notas.append(f"Prazo de {dias} dias na planilha (acima de 45).")
    elif not receb:
        notas.append("Sem forma de recebimento na planilha.")
    elif "1 dia" in receb:
        notas.append("Recebimento na planilha: pagamento em 1 dia útil.")
    pontos, valor = v("pontos"), v("valor")
    pontos = int(round(pontos)) if isinstance(pontos, (int, float)) and pontos > 0 else None
    valor = round(float(valor), 2) if isinstance(valor, (int, float)) else None
    cia = str(v("cia") or "").strip()
    pagamento = str(v("pagamento") or "").strip().upper()
    cancelada = pagamento == "CANCELADA"
    conta_como_pendente = pagamento == "PENDENTE" and tem_data and data_neg.date() >= CORTE_PENDENTES
    if pagamento == "PENDENTE" and not conta_como_pendente:
        notas.append("Pagamento na planilha: PENDENTE (anterior a novembro/2026 ou sem data: fica só nesta observação, "
                     "sem conta a pagar).")
    elif pagamento in ("PAGO", "PENDENTE"):
        notas.append(f"Pagamento na planilha: {pagamento}.")
    elif not cancelada:
        notas.append("Sem situação de pagamento na planilha.")
    banco = " ".join(str(v("banco") or "").split())
    if banco:
        notas.append(f"Banco ou anotação: {banco}.")
    conferir = " ".join(str(v("conferir") or "").split())
    if conferir:
        notas.append("Conferir: " + conferir)
    cpf = so_digitos(str(v("cpf") or ""))
    pix = v("pix")
    return {
        "ref": ref, "com_observacao": bool(conferir),
        "campos": dict(
            origem="outro" if str(v("fora") or "").strip().lower() == "sim" else "oktoplus",
            data_negociacao=data_neg, concluida_em=None if cancelada else data_neg, contato_em=data_neg,
            status="nao_fechada" if cancelada else "concluida", motivo="desistiu_outro" if cancelada else None,
            motivo_detalhe="Cancelada na planilha" if cancelada else None, modalidade=modalidade,
            programa=programa_da_companhia(cia) or (cia.title() if cia else None), pontos=pontos, valor=valor,
            vendedor_nome=nome[:160], vendedor_cpf=cpf if len(cpf) == 11 else None,
            chave_pix=" ".join(str(pix).split())[:160] if pix not in (None, "") else None, vencimento=ate,
            pagamento_planilha="pendente" if conta_como_pendente else ("pago" if pagamento == "PAGO" else None),
            observacao=" ".join(notas)[:4000]),
    }


def importar_planilha(db: Session, dados: bytes, usuario: str | None) -> dict:
    """Traz a planilha limpa de negociações (aba Compras) como histórico: cada linha vira uma negociação já
    encerrada, fora do estoque e sem conta a pagar; as inconsistências da coluna Conferir vão para as observações.
    As pendentes de novembro/2026 em diante são ligadas à conta que já existe no MVO (sem nova entrada de milhas)
    e passam a gerar as contas a pagar pelo uso. Enviar de novo não duplica: só refaz o que ainda é histórico."""
    import io

    import openpyxl

    try:
        livro = openpyxl.load_workbook(io.BytesIO(dados), read_only=True, data_only=True)
    except Exception as erro:
        raise ErroMVO("Não consegui abrir o arquivo: envie a planilha limpa em Excel (.xlsx).") from erro
    aba = livro["Compras"] if "Compras" in livro.sheetnames else livro.worksheets[0]
    linhas = aba.iter_rows(values_only=True)
    cabecalho = [str(c or "").strip() for c in next(linhas, [])]
    indice = {chave: cabecalho.index(titulo) for chave, titulo in COLUNAS_PLANILHA.items() if titulo in cabecalho}
    faltam = [COLUNAS_PLANILHA[c] for c in ("linha", "nome", "pontos", "valor", "pagamento") if c not in indice]
    if faltam:
        raise ErroMVO("Esta não parece a planilha limpa: faltam as colunas " + ", ".join(faltam) + ".")

    existentes = {n.ref_importacao: n for n in db.scalars(select(NegociacaoMilhas).where(
        NegociacaoMilhas.ref_importacao.is_not(None)))}
    resumo = {"criadas": 0, "repetidas": 0, "sem_dados": 0, "pendentes": 0, "com_observacao": 0}
    novas, vistas = [], set()
    for linha in linhas:
        lida = _linha_da_planilha(linha, indice)
        if lida is None:
            resumo["sem_dados"] += 1
            continue
        ref = lida["ref"]
        if ref in vistas:
            continue
        vistas.add(ref)
        antiga = existentes.get(ref)
        if antiga is not None:
            resumo["repetidas"] += 1
            if antiga.historico and not antiga.conta_id:   # ainda é só histórico: refaz com as regras de agora
                for campo, valor in lida["campos"].items():
                    setattr(antiga, campo, valor)
            continue
        novas.append(NegociacaoMilhas(historico=True, ref_importacao=ref, usuario=usuario, **lida["campos"]))
        resumo["criadas"] += 1
        resumo["com_observacao"] += lida["com_observacao"]
        if len(novas) >= 500:
            db.add_all(novas)
            db.flush()
            novas = []
    db.add_all(novas)
    db.flush()
    resumo["pendentes"] = db.scalar(select(func.count(NegociacaoMilhas.id)).where(
        NegociacaoMilhas.ref_importacao.is_not(None), NegociacaoMilhas.pagamento_planilha == "pendente")) or 0
    resumo["cruzamento"] = cruzar_pendentes(db)
    return resumo


# ---------------------------------------------------------------- pendentes da planilha × contas do MVO


def _palavras(nome: str | None) -> list[str]:
    from ..busca import sem_acento

    return [p for p in "".join(c if c.isalnum() else " " for c in sem_acento(nome)).split()
            if len(p) > 2 and p not in _SOLTAS and not p.isdigit()]


def achar_conta(db: Session, n: NegociacaoMilhas, colaboradores: list | None = None) -> tuple[ContaPrograma | None, str, str]:
    """A conta do MVO que corresponde a esta negociação da planilha: pelo CPF; senão, pelo nome e sobrenome (no
    MVO o nome costuma vir com códigos no fim). Devolve (conta, como, detalhe)."""
    if not n.pontos or not n.valor or not n.programa:
        return None, "sem_dados", "a planilha não traz milhas, valor ou programa"
    if colaboradores is None:
        colaboradores = db.execute(select(Colaborador.id, Colaborador.nome, Colaborador.cpf)).all()

    def conta_de(col_id):
        return db.scalar(select(ContaPrograma).where(ContaPrograma.colaborador_id == col_id, ContaPrograma.programa == n.programa))

    if n.vendedor_cpf:
        for col_id, nome, cpf in colaboradores:
            if so_digitos(cpf) == n.vendedor_cpf:
                conta = conta_de(col_id)
                if conta:
                    return conta, "cpf", nome
                return None, "sem_conta", f"{nome} está no MVO (mesmo CPF), mas sem conta de {n.programa}"
    alvo = _palavras(n.vendedor_nome)
    if len(alvo) < 2:
        return None, "sem_conta", "nome curto demais para cruzar"
    candidatos = []
    for col_id, nome, _cpf in colaboradores:
        partes = _palavras(nome)
        if not partes or partes[0] != alvo[0]:
            continue
        iguais = len(set(partes[1:]) & set(alvo[1:]))   # o nome e pelo menos um sobrenome
        if iguais:
            candidatos.append((iguais, col_id, nome))
    com_conta = [(pontos, conta, nome) for pontos, col_id, nome in candidatos if (conta := conta_de(col_id))]
    if not com_conta:
        if candidatos:
            return None, "sem_conta", f"{candidatos[0][2]} parece ser a pessoa, mas não tem conta de {n.programa}"
        return None, "sem_conta", "nenhum colaborador com esse CPF ou com esse nome e sobrenome"
    melhor = max(p for p, _, _ in com_conta)
    melhores = [(conta, nome) for p, conta, nome in com_conta if p == melhor]
    if len(melhores) > 1:
        return None, "ambigua", "parecidos: " + "; ".join(nome for _, nome in melhores[:4])
    return melhores[0][0], "nome", melhores[0][1]


def ligar_a_conta(db: Session, n: NegociacaoMilhas, conta: ContaPrograma, como: str, detalhe: str = "") -> None:
    """Liga a negociação da planilha à conta que já existe: as milhas NÃO entram de novo no estoque. A partir daí
    as saídas da conta desde a data da negociação geram as contas a pagar (considera que nada foi pago ainda)."""
    from .pagamentos_milhas import ao_concluir, sincronizar_conta

    n.conta_id, n.colaborador_id, n.historico, n.ligacao_planilha = conta.id, conta.colaborador_id, False, como
    n.concluida_em = n.concluida_em or n.data_negociacao
    n.observacao = ((n.observacao or "") + f" Ligada à conta do MVO ({NOMES_LIGACAO[como]}{': ' + detalhe if detalhe else ''}); "
                    "as milhas já estavam no estoque, sem nova entrada.")[:4000]
    db.flush()
    ao_concluir(db, n, n.concluida_em.date())   # o antecipado vira conta inteira; após utilização nasce pelos usos
    sincronizar_conta(db, conta)


def cruzar_pendentes(db: Session) -> dict:
    """Cruza as pendentes da planilha (nov/2026 em diante) com as contas do MVO. Antes de ligar, confere se a
    mesma compra já não está no sistema novo, para não gerar a pendência duas vezes."""
    pendentes = db.scalars(select(NegociacaoMilhas).where(
        NegociacaoMilhas.ref_importacao.is_not(None), NegociacaoMilhas.pagamento_planilha == "pendente",
        NegociacaoMilhas.conta_id.is_(None), NegociacaoMilhas.status == "concluida")
        .order_by(NegociacaoMilhas.data_negociacao, NegociacaoMilhas.id)).all()
    resultado = {chave: 0 for chave in NOMES_LIGACAO}
    if not pendentes:
        return resultado
    colaboradores = db.execute(select(Colaborador.id, Colaborador.nome, Colaborador.cpf)).all()
    for n in pendentes:
        conta, como, detalhe = achar_conta(db, n, colaboradores)
        if conta is not None:
            dia = n.data_negociacao.date()
            repetida = [x for x in db.scalars(select(NegociacaoMilhas).where(
                NegociacaoMilhas.conta_id == conta.id, NegociacaoMilhas.ref_importacao.is_(None),
                NegociacaoMilhas.status == "concluida", NegociacaoMilhas.pontos == n.pontos))
                if abs((x.data_negociacao.date() - dia).days) <= 5]
            if repetida:
                como, detalhe, conta = "ja_existe", f"negociação nº {repetida[0].id} do sistema novo, mesma conta e mesmas milhas", None
        n.ligacao_planilha = como
        resultado[como] += 1
        if conta is not None:
            ligar_a_conta(db, n, conta, como, detalhe)
        else:
            marca = f" Sem ligação com conta do MVO ({NOMES_LIGACAO[como]}): {detalhe}."
            if marca.strip() not in (n.observacao or ""):
                n.observacao = ((n.observacao or "") + marca)[:4000]
    db.flush()
    return resultado


def historico_em_numeros(db: Session) -> dict:
    da_planilha = NegociacaoMilhas.ref_importacao.is_not(None)
    total = db.scalar(select(func.count(NegociacaoMilhas.id)).where(da_planilha)) or 0
    if not total:
        return {"total": 0, "pendentes": 0, "valor_pendente": 0.0, "ligadas": 0, "sem_ligacao": 0}
    pendente = NegociacaoMilhas.pagamento_planilha == "pendente"
    pendentes, valor = db.execute(select(func.count(NegociacaoMilhas.id), func.coalesce(func.sum(NegociacaoMilhas.valor), 0))
                                  .where(da_planilha, pendente)).one()
    ligadas = db.scalar(select(func.count(NegociacaoMilhas.id)).where(da_planilha, pendente,
                                                                      NegociacaoMilhas.conta_id.is_not(None))) or 0
    return {"total": total, "pendentes": pendentes or 0, "valor_pendente": round(float(valor or 0), 2), "ligadas": ligadas,
            "sem_ligacao": (pendentes or 0) - ligadas}


# ---------------------------------------------------------------- vendedores recorrentes


def vendedores(db: Session, hoje: date | None = None) -> list[dict]:
    """Quem vende milhas para a agência, com a recorrência: quantas vezes, quanto, de quanto em quanto tempo e há
    quanto tempo foi a última. Junta as negociações concluídas do sistema novo e do histórico, pelo CPF (ou pelo
    nome, quando a planilha não tinha CPF)."""
    hoje = hoje or date.today()
    linhas = db.execute(select(NegociacaoMilhas.vendedor_cpf, NegociacaoMilhas.vendedor_nome, NegociacaoMilhas.data_negociacao,
                               NegociacaoMilhas.pontos, NegociacaoMilhas.valor, NegociacaoMilhas.programa)
                        .where(NegociacaoMilhas.status == "concluida", NegociacaoMilhas.vendedor_nome.is_not(None))).all()
    por: dict[str, dict] = {}
    for cpf, nome, quando, pontos, valor, programa in linhas:
        chave = cpf or " ".join(_palavras(nome))
        if not chave:
            continue
        v = por.setdefault(chave, {"cpf": cpf, "nome": nome, "datas": set(), "vendas": 0, "pontos": 0, "valor": 0.0,
                                   "programas": {}})
        v["vendas"] += 1
        v["pontos"] += pontos or 0
        v["valor"] += valor or 0
        v["datas"].add(quando.date())
        if programa:
            v["programas"][programa] = v["programas"].get(programa, 0) + 1
    lista = []
    for v in por.values():
        datas = sorted(v.pop("datas"))
        intervalos = [(b - a).days for a, b in zip(datas, datas[1:])]
        medio = round(sum(intervalos) / len(intervalos)) if intervalos else None
        v.update(primeira=datas[0], ultima=datas[-1], dias_distintos=len(datas), intervalo=medio,
                 sem_vender=(hoje - datas[-1]).days, valor=round(v["valor"], 2),
                 programas=", ".join(p for p, _ in sorted(v["programas"].items(), key=lambda x: -x[1])),
                 proxima=datas[-1] + timedelta(days=medio) if medio else None)
        v["atrasado"] = bool(v["proxima"] and v["proxima"] < hoje)
        lista.append(v)
    return sorted(lista, key=lambda v: (-v["vendas"], -v["pontos"]))


