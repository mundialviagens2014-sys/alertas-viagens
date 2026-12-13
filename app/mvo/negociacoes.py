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
from datetime import date, datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models_mvo import (MOTIVOS_NEGOCIACAO, Colaborador, ContaPrograma, NegociacaoMilhas)
from ..programas import PROGRAMA_DA_COMPANHIA
from .contas import ErroMVO, lancar, so_digitos
from .contratos_doc import documento_valido
from .dias_uteis import somar_dias_corridos, somar_dias_uteis

DIAS_UTEIS_ANTECIPADO = 5
DIAS_CORRIDOS_LONGO = 30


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
    if n.origem == "oktoplus" and n.comissao_pct is None and n.comissao is None:
        falta.append("Comissão da Oktoplus, em % (se não houver, preencha 0)")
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
                      func.coalesce(func.sum(NegociacaoMilhas.valor), 0)).where(NegociacaoMilhas.historico.is_not(True)) \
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


def importar_planilha(db: Session, dados: bytes, usuario: str | None) -> dict:
    """Traz a planilha limpa de negociações (aba Compras) como histórico: cada linha vira uma negociação já
    encerrada, fora do estoque e sem conta a pagar. As inconsistências da coluna Conferir vão para as observações.
    Linha já importada fica de fora (pode rodar de novo sem duplicar)."""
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

    ja = set(db.scalars(select(NegociacaoMilhas.ref_importacao).where(NegociacaoMilhas.ref_importacao.is_not(None))))
    resumo = {"criadas": 0, "repetidas": 0, "sem_dados": 0, "pendentes": 0, "com_observacao": 0}
    novas = []
    for linha in linhas:
        def v(chave):
            i = indice.get(chave)
            return linha[i] if i is not None and i < len(linha) else None

        nome = " ".join(str(v("nome") or "").split())
        numero = v("linha")
        if not nome or numero in (None, ""):
            resumo["sem_dados"] += 1
            continue
        ref = f"planilha:{int(numero) if isinstance(numero, (int, float)) else str(numero).strip()}"[:40]
        if ref in ja:
            resumo["repetidas"] += 1
            continue
        ja.add(ref)
        notas = [f"Importada da planilha antiga (linha {ref.split(':')[1]})."]
        quando = v("data")
        if isinstance(quando, datetime):
            data_neg = quando
        elif isinstance(quando, date):
            data_neg = datetime.combine(quando, datetime.min.time())
        else:
            ate = v("ate")
            data_neg = ate if isinstance(ate, datetime) else datetime(2020, 1, 1)
            notas.append("Sem data de compra na planilha" + (": usei a data do prazo." if isinstance(ate, datetime) else ": ficou 01/01/2020."))
        receb = str(v("receb") or "").strip().lower()
        modalidade = "uso_curto" if "uso" in receb or "utiliza" in receb else "antecipado"
        if not receb:
            notas.append("Sem forma de recebimento na planilha.")
        elif "1 dia" in receb:
            notas.append("Recebimento na planilha: pagamento em 1 dia útil.")
        pontos, valor = v("pontos"), v("valor")
        pontos = int(round(pontos)) if isinstance(pontos, (int, float)) and pontos > 0 else None
        valor = round(float(valor), 2) if isinstance(valor, (int, float)) else None
        cia = str(v("cia") or "").strip()
        pagamento = str(v("pagamento") or "").strip().upper()
        cancelada = pagamento == "CANCELADA"
        if pagamento in ("PAGO", "PENDENTE"):
            notas.append(f"Pagamento na planilha: {pagamento}.")
        elif not cancelada:
            notas.append("Sem situação de pagamento na planilha.")
        ate = v("ate")
        vencimento = ate.date() if isinstance(ate, datetime) else (ate if isinstance(ate, date) else None)
        banco = " ".join(str(v("banco") or "").split())
        if banco:
            notas.append(f"Banco ou anotação: {banco}.")
        conferir = " ".join(str(v("conferir") or "").split())
        if conferir:
            notas.append("Conferir: " + conferir)
            resumo["com_observacao"] += 1
        cpf = so_digitos(str(v("cpf") or ""))
        pix = v("pix")
        novas.append(NegociacaoMilhas(
            origem="outro" if str(v("fora") or "").strip().lower() == "sim" else "oktoplus", historico=True,
            ref_importacao=ref, data_negociacao=data_neg, concluida_em=None if cancelada else data_neg, contato_em=data_neg,
            status="nao_fechada" if cancelada else "concluida", motivo="desistiu_outro" if cancelada else None,
            motivo_detalhe="Cancelada na planilha" if cancelada else None, modalidade=modalidade,
            programa=programa_da_companhia(cia) or (cia.title() if cia else None), pontos=pontos, valor=valor,
            vendedor_nome=nome[:160], vendedor_cpf=cpf if len(cpf) == 11 else None,
            chave_pix=" ".join(str(pix).split())[:160] if pix not in (None, "") else None, vencimento=vencimento,
            pagamento_planilha={"PAGO": "pago", "PENDENTE": "pendente"}.get(pagamento),
            observacao=" ".join(notas)[:4000], usuario=usuario))
        resumo["criadas"] += 1
        resumo["pendentes"] += pagamento == "PENDENTE"
        if len(novas) >= 500:
            db.add_all(novas)
            db.flush()
            novas = []
    db.add_all(novas)
    db.flush()
    return resumo


def historico_em_numeros(db: Session) -> dict:
    total = db.scalar(select(func.count(NegociacaoMilhas.id)).where(NegociacaoMilhas.historico.is_(True))) or 0
    if not total:
        return {"total": 0, "pendentes": 0, "valor_pendente": 0.0}
    pendentes, valor = db.execute(select(func.count(NegociacaoMilhas.id), func.coalesce(func.sum(NegociacaoMilhas.valor), 0))
                                  .where(NegociacaoMilhas.historico.is_(True),
                                         NegociacaoMilhas.pagamento_planilha == "pendente")).one()
    return {"total": total, "pendentes": pendentes or 0, "valor_pendente": round(float(valor or 0), 2)}
