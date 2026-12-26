"""Emissões: registrar (descontando pontos e CPFs da conta), editar dados e cancelar."""
import unicodedata
from datetime import date, datetime

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.orm import Session

from ..models import Usuario
from ..parser import _normalizar
from ..permissoes import pode
from ..models_mvo import FORMAS_EMISSAO, Agencia, ContaPrograma, Emissao, EmissaoPassageiro, Lancamento
from . import cartoes, parceiros
from .contas import (
    ErroMVO,
    cancelar_lancamento,
    configuracao_programa,
    formatar_pontos,
    lancar,
    passageiros_novos,
    recalcular_conta,
    situacao,
    so_digitos,
)


class FaltaInformacao(ErroMVO):
    """Falta um dado obrigatório: "registrar mesmo assim" não resolve."""


def ler_hora(texto) -> str | None:
    """'8:40', '08h40', '0840' → '08:40'; vazio ou inválido → None."""
    import re

    achou = re.fullmatch(r"\s*(\d{1,2})\s*[:hH.]?\s*(\d{2})?\s*(?:min)?\s*", str(texto or ""))
    if not achou:
        return None
    h, m = int(achou.group(1)), int(achou.group(2) or 0)
    return f"{h:02d}:{m:02d}" if h < 24 and m < 60 else None


def opcoes_companhias(db: Session) -> list[dict]:
    """A lista suspensa de Cia Aérea: as mais usadas nas emissões primeiro, depois as outras conhecidas."""
    from ..models_mvo import COMPANHIAS_BILHETE, OUTRAS_COMPANHIAS

    usadas = db.execute(select(func.max(Emissao.companhia), func.count()).where(
        Emissao.companhia.is_not(None), func.trim(Emissao.companhia) != "")
        .group_by(func.upper(func.trim(Emissao.companhia))).order_by(func.count().desc()).limit(25)).all()
    codigos, vistos, saida = {}, set(), []
    for codigo, nome in {**COMPANHIAS_BILHETE, **OUTRAS_COMPANHIAS}.items():
        codigos.setdefault(nome.lower(), codigo)
    for nome, _ in usadas:
        nome = nome.strip()
        if nome.lower() not in vistos:
            vistos.add(nome.lower())
            saida.append({"nome": nome, "detalhe": codigos.get(nome.lower(), ""), "grupo": "Mais usadas"})
    for chave, codigo in sorted(codigos.items()):
        if chave not in vistos:
            vistos.add(chave)
            nome = next(n for n in {**COMPANHIAS_BILHETE, **OUTRAS_COMPANHIAS}.values() if n.lower() == chave)
            saida.append({"nome": nome, "detalhe": codigo, "grupo": "Companhias" if usadas else ""})
    return saida


def opcoes_contas_recebedoras(db: Session) -> list[str]:
    """A lista suspensa de "Conta que recebeu": as contas já usadas nas emissões, a mais usada primeiro."""
    linhas = db.execute(select(func.max(Emissao.conta_recebedora), func.count()).where(
        Emissao.conta_recebedora.is_not(None), func.trim(Emissao.conta_recebedora) != "")
        .group_by(func.upper(func.trim(Emissao.conta_recebedora))).order_by(func.count().desc()).limit(60)).all()
    return [nome.strip() for nome, _ in linhas]


def programa_da_companhia(companhia: str | None) -> str | None:
    """GOL → Smiles, LATAM → LATAM Pass, Azul → Azul Fidelidade… (para calcular o valor só com a companhia)."""
    from ..programas import PROGRAMA_DA_COMPANHIA

    nome = (companhia or "").strip().lower()
    if not nome:
        return None
    mapa = {k.lower(): v for k, v in PROGRAMA_DA_COMPANHIA.items()}
    return mapa.get(nome) or mapa.get(nome.split()[0]) or next((v for k, v in mapa.items() if nome.startswith(k)), None)


def criar_emissao(
    db: Session,
    *,
    forma: str = "programa_proprio",
    conta: ContaPrograma | None = None,
    fornecedor_id: int | None = None,
    programa: str | None = None,
    companhia: str | None = None,
    localizador: str | None = None,
    origem: str | None = None,
    destino: str | None = None,
    tipo_viagem: str | None = None,
    data_ida: date | None = None,
    data_volta: date | None = None,
    hora_ida: str | None = None,
    hora_volta: str | None = None,
    pontos: int | None = None,
    preco_venda: float | None = None,
    taxa_embarque: float | None = None,
    taxa_bagagem: float | None = None,
    outros_custos: float | None = None,
    comissao_parceiro: float | None = None,
    comissao_parceiro_pct: float | None = None,
    pagamento_parceiro: str | None = None,
    cartao_agencia: str | None = None,
    cartao_parcelas: int | None = None,
    taxas_pagas_com: str | None = None,
    taxas_parcelas: int | None = None,
    cartao_id: int | None = None,
    passageiros: list[tuple[str, str | None]] | None = None,
    qtd_passageiros: int | None = None,
    cliente_id: int | None = None,
    cliente_nome: str | None = None,
    promocao_id: int | None = None,
    observacao: str | None = None,
    observacao_voo: str | None = None,
    compra_externa_id: int | None = None,
    usuario: str | None = None,
    data_emissao: datetime | None = None,
    forcar: bool = False,
    emissor_id: int | None = None,
    emissor_nome: str | None = None,
    vendedor_id: int | None = None,
    vendedor_nome: str | None = None,
    vendedor_ids: str | None = None,
    metodo_pagamento: str | None = None,
    conta_recebedora: str | None = None,
    taxa_cartao: float | None = None,
    conexoes: int | None = None,
    agencia_id: int | None = None,
    pedido_id: int | None = None,
    agente: str | None = None,
) -> Emissao:
    """Registra a emissão. Em "programa próprio", desconta os pontos da conta (lançamento de emissão) e confere
    os CPFs livres; `forcar=True` registra mesmo assim. Faltar ponto na conta não barra: a agência usa os pontos
    assim mesmo e a conta fica negativa (quem chama mostra o alerta de `alerta_de_saldo`)."""
    if forma not in FORMAS_EMISSAO:
        raise FaltaInformacao("Forma de emissão inválida.")
    passageiros = [(n.strip(), so_digitos(c) or None) for n, c in (passageiros or []) if n and n.strip()]
    qtd = len(passageiros) or max(int(qtd_passageiros or 1), 1)
    localizador = (localizador or "").strip().upper() or None

    if localizador and not forcar:
        repetida = db.scalar(select(Emissao).where(Emissao.localizador == localizador, Emissao.status == "ativa"))
        if repetida:
            raise ErroMVO(f"Já existe uma emissão ativa com o localizador {localizador} "
                          f"({repetida.data_emissao:%d/%m/%Y}). Marque “registrar mesmo assim” se estiver certo.")

    if forma == "programa_proprio":
        if conta is None:
            raise FaltaInformacao("Escolha a conta (colaborador e programa) usada na emissão.")
        if not pontos or pontos <= 0:
            raise FaltaInformacao("Informe quantos pontos a emissão usou.")
        programa = conta.programa
    cfg = configuracao_programa(db, programa) if programa else None
    if cfg is not None and cfg.exige_descricao and not (observacao or "").strip():
        raise FaltaInformacao(f"O programa {cfg.nome} exige descrição: preencha a observação da emissão.")

    if forma == "programa_proprio":
        if not forcar:
            sit = situacao(db, conta)
            novos = passageiros_novos(db, conta, passageiros) if passageiros else qtd
            if sit.cpfs_livres is not None and novos > sit.cpfs_livres:
                raise ErroMVO(f"A conta tem {sit.cpfs_livres} CPF(s) livre(s) no período e a emissão precisa de "
                              f"{novos}. Marque “registrar mesmo assim” se estiver certo.")

    emissao = Emissao(
        data_emissao=data_emissao or datetime.now(), forma=forma,
        conta_id=conta.id if conta else None, fornecedor_id=fornecedor_id,
        programa=programa, companhia=(companhia or "").strip() or None, localizador=localizador,
        origem=(origem or "").strip().upper() or None, destino=(destino or "").strip().upper() or None,
        tipo_viagem=tipo_viagem if tipo_viagem in ("ida", "ida_volta") else None,
        data_ida=data_ida, data_volta=data_volta, hora_ida=ler_hora(hora_ida), hora_volta=ler_hora(hora_volta),
        qtd_passageiros=qtd, pontos=pontos,
        preco_venda=preco_venda, taxa_embarque=taxa_embarque, taxa_bagagem=taxa_bagagem,
        outros_custos=outros_custos, cliente_id=cliente_id,
        comissao_parceiro=comissao_parceiro if forma == "pagante" else None,
        comissao_parceiro_pct=comissao_parceiro_pct if forma == "pagante" else None,
        **_pagamento_ao_parceiro(forma, pagamento_parceiro, cartao_agencia, cartao_parcelas, metodo_pagamento),
        **_cartao_da_emissao(db, forma, pagamento_parceiro, metodo_pagamento, taxas_pagas_com, taxas_parcelas, cartao_id),
        cliente_nome=(cliente_nome or "").strip() or None, promocao_id=promocao_id,
        observacao=(observacao or "").strip() or None, usuario=usuario,
        observacao_voo=(observacao_voo or "").strip() or None, compra_externa_id=compra_externa_id,
        emissor_id=emissor_id, emissor_nome=(emissor_nome or usuario or "").strip() or None,
        vendedor_id=vendedor_id, vendedor_nome=(vendedor_nome or "").strip()[:120] or None,
        vendedor_ids=vendedor_ids or None,
        metodo_pagamento=(metodo_pagamento or "").strip() or None,
        conta_recebedora=(conta_recebedora or "").strip() or None, taxa_cartao=taxa_cartao,
        conexoes=conexoes, agencia_id=agencia_id, pedido_id=pedido_id,
        agente=ler_agente(agente),   # quem pediu: quase sempre alguém da agência, mas fica o que foi escrito
    )
    emissao.passageiros = [EmissaoPassageiro(nome=n, cpf=c) for n, c in passageiros]
    db.add(emissao)
    db.flush()

    if forma == "programa_proprio":
        texto = f"Emissão {localizador}" if localizador else "Emissão"
        if emissao.origem and emissao.destino:
            texto += f" {emissao.origem}-{emissao.destino}"
        lancar(db, conta, "emissao", pontos, data_efetivacao=emissao.data_emissao.date(),
               emissao_id=emissao.id, observacao=texto, usuario=usuario)
    elif forma == "fornecedor":
        emissao.custo_milhas = None  # custo vem em outros_custos (o que foi pago ao fornecedor)
    elif forma == "pagante":
        parceiros.colocar_na_fatura(db, emissao)   # entra na fatura do ciclo da consolidadora ou operadora
    db.flush()
    _cartao_no_texto(db, emissao)
    cartoes.sincronizar_emissao(db, emissao)       # a fatura do cartão da agência e o reembolso ao dono da conta
    return emissao


def _cartao_da_emissao(db: Session, forma: str, pagamento: str | None, metodo: str | None, taxas_com: str | None,
                       taxas_parcelas: int | None, cartao_id: int | None) -> dict:
    """Qual cartão da agência a emissão usa: nas taxas (emissão por milhas) ou no pagamento ao parceiro."""
    from ..models_mvo import TAXAS_PAGAS_COM, Cartao

    cartao = db.get(Cartao, cartao_id) if cartao_id else None
    if forma == "pagante":
        usa = parceiros.ler_pagamento(pagamento, metodo) == "cartao_agencia"
        return {"taxas_pagas_com": None, "taxas_parcelas": None, "cartao_id": cartao.id if usa and cartao else None}
    taxas_com = taxas_com if taxas_com in TAXAS_PAGAS_COM else None
    if taxas_com == "cartao" and cartao is None:
        taxas_com = None
    parcelas = taxas_parcelas if taxas_parcelas and 1 <= taxas_parcelas <= 24 else 1
    return {"taxas_pagas_com": taxas_com, "taxas_parcelas": parcelas if taxas_com == "cartao" else None,
            "cartao_id": cartao.id if taxas_com == "cartao" else None}


def _cartao_no_texto(db: Session, emissao: Emissao) -> None:
    """Pagamento ao parceiro com um cartão cadastrado: o apelido dele vai para o texto que a fatura do parceiro mostra."""
    from ..models_mvo import Cartao

    if emissao.forma == "pagante" and emissao.cartao_id:
        cartao = db.get(Cartao, emissao.cartao_id)
        if cartao is not None:
            emissao.cartao_agencia = cartao.rotulo[:40]


def _pagamento_ao_parceiro(forma: str, pagamento: str | None, cartao: str | None, parcelas: int | None,
                           metodo: str | None) -> dict:
    """Como a consolidadora ou operadora é paga nesta emissão. O cartão e as parcelas só valem no cartão da agência."""
    if forma != "pagante":
        return {"pagamento_parceiro": None, "cartao_agencia": None, "cartao_parcelas": None}
    pagamento = parceiros.ler_pagamento(pagamento, metodo)
    da_agencia = pagamento == "cartao_agencia"
    return {"pagamento_parceiro": pagamento,
            "cartao_agencia": (" ".join((cartao or "").split())[:40] or None) if da_agencia else None,
            "cartao_parcelas": (parcelas if parcelas and 1 <= parcelas <= 24 else 1) if da_agencia else None}


def comissao_do_parceiro(preco_venda: float | None, pct: float | None, valor: float | None) -> tuple[float | None, float | None]:
    """A comissão da consolidadora ou operadora, em reais e em % do valor da passagem (sem taxas). Vale o valor em
    reais quando ele vem; só com a porcentagem, o valor é calculado; e a porcentagem que falta sai do valor."""
    pct = pct if pct is not None and pct >= 0 else None
    valor = valor if valor is not None and valor >= 0 else None
    if valor is None and pct is not None and preco_venda:
        valor = round(preco_venda * pct / 100, 2)
    if valor is not None and preco_venda and (pct is None or abs(preco_venda * pct / 100 - valor) > 0.01):
        pct = round(valor / preco_venda * 100, 2)
    return (round(valor, 2) if valor is not None else None), pct


def ler_agente(valor) -> str | None:
    """O nome do agente (quem pediu na agência) como fica gravado: sem espaços sobrando, até 120 letras."""
    return " ".join(str(valor or "").split())[:120] or None


def agentes_por_agencia(db: Session, limite: int = 3000) -> dict[int, list[str]]:
    """Os agentes já usados em cada agência (dos mais recentes para os mais antigos): viram as sugestões do campo
    "Agente", para o mesmo nome não ser escrito de dois jeitos."""
    linhas = db.execute(select(Emissao.agencia_id, Emissao.agente)
                        .where(Emissao.agencia_id.is_not(None), Emissao.agente.is_not(None), Emissao.agente != "")
                        .order_by(Emissao.data_emissao.desc()).limit(limite))
    mapa: dict[int, list[str]] = {}
    for agencia_id, nome in linhas:
        nomes = mapa.setdefault(agencia_id, [])
        if nome not in nomes and len(nomes) < 30:
            nomes.append(nome)
    return mapa


def alerta_de_saldo(db: Session, conta: ContaPrograma | None, pontos: int | None) -> str | None:
    """O alerta de quando a emissão usa mais pontos do que a conta tem (chamar ANTES de registrar).

    A emissão não é barrada: a agência usa os pontos assim mesmo. O texto diz quanto a conta fica negativa ou,
    se o saldo ainda cobre, quanto a emissão entra nos pontos que o colaborador reservou para si. None quando
    os pontos cabem no disponível ou o programa não controla saldo."""
    if conta is None or not pontos or pontos <= 0:
        return None
    cfg = configuracao_programa(db, conta.programa)
    if cfg is not None and cfg.controla_saldo is False:
        return None
    saldo, de_quem = conta.saldo or 0, f"A conta de {conta.colaborador.nome} ({conta.programa})"
    if pontos > saldo:
        falta = pontos - saldo
        tinha = (f"tinha {formatar_pontos(saldo)} e a emissão usou {formatar_pontos(pontos)}" if saldo > 0
                 else f"já estava em {formatar_pontos(saldo)} e a emissão usou {formatar_pontos(pontos)}")
        return (f"{de_quem} ficou negativa em {formatar_pontos(falta)} pontos: {tinha}. "
                "Lance a compra ou a transferência dos pontos para acertar o saldo.")
    if pontos > conta.disponivel:
        return (f"{de_quem} tinha {formatar_pontos(conta.disponivel)} pontos disponíveis: a emissão entrou em "
                f"{formatar_pontos(pontos - conta.disponivel)} dos {formatar_pontos(conta.saldo_reservado or 0)} "
                "pontos que o colaborador reservou para si.")
    return None


def contas_negativas(db: Session) -> list[ContaPrograma]:
    """Contas ativas com o saldo abaixo de zero (usadas além do que tinham), a mais negativa primeiro."""
    from sqlalchemy.orm import selectinload

    from ..models_mvo import Colaborador

    return list(db.scalars(select(ContaPrograma).join(Colaborador).options(selectinload(ContaPrograma.colaborador))
                           .where(ContaPrograma.saldo < 0, ContaPrograma.ativa.is_(True))
                           .order_by(ContaPrograma.saldo, Colaborador.nome)))


def editar_emissao(db: Session, emissao: Emissao, **campos) -> Emissao:
    """Altera dados que não mexem em pontos (para trocar conta ou pontos: cancele e registre de novo)."""
    permitidos = {"localizador", "companhia", "origem", "destino", "tipo_viagem", "data_ida", "data_volta",
                  "hora_ida", "hora_volta",
                  "preco_venda", "taxa_embarque", "taxa_bagagem", "outros_custos", "cliente_id",
                  "comissao_parceiro", "comissao_parceiro_pct", "fornecedor_id", "pagamento_parceiro",
                  "cartao_agencia", "cartao_parcelas", "taxas_pagas_com", "taxas_parcelas", "cartao_id",
                  "cliente_nome", "observacao", "observacao_voo", "emissor_id", "emissor_nome", "vendedor_id", "vendedor_nome", "vendedor_ids",
                  "metodo_pagamento",
                  "conta_recebedora", "taxa_cartao", "conexoes", "agencia_id", "agente"}
    for chave, valor in campos.items():
        if chave in permitidos:
            if chave == "localizador" and valor:
                valor = valor.strip().upper()
            if chave in ("origem", "destino") and valor:
                valor = valor.strip().upper()
            if chave in ("hora_ida", "hora_volta"):
                valor = ler_hora(valor)
            setattr(emissao, chave, valor)
    if emissao.forma == "pagante":   # parceiro trocado: a emissão muda de fatura (se a dela não foi paga)
        parceiros.colocar_na_fatura(db, emissao)
    db.flush()
    _cartao_no_texto(db, emissao)
    cartoes.sincronizar_emissao(db, emissao)
    return emissao


def cancelar_emissao(db: Session, emissao: Emissao) -> None:
    """Cancela a emissão e devolve os pontos à conta (o lançamento de emissão é cancelado)."""
    if emissao.status != "ativa":
        return
    emissao.status = "cancelada"
    lancs = db.scalars(select(Lancamento).where(Lancamento.emissao_id == emissao.id, Lancamento.status == "ativo")).all()
    for l in lancs:
        cancelar_lancamento(db, l)
    if emissao.conta and not lancs:
        recalcular_conta(db, emissao.conta)
    db.flush()
    cartoes.sincronizar_emissao(db, emissao)   # sai da fatura do cartão e do que se deve ao dono da conta


def custo_pela_compra(compra, pontos: int | None) -> float | None:
    """Custo da emissão tirado de uma compra externa: os pontos usados pelo preço do milheiro da compra;
    sem pontos informados (ou compra sem pontos), o valor inteiro da compra."""
    if not compra or not compra.valor:
        return None
    if pontos and compra.pontos:
        return round(pontos * compra.valor / compra.pontos, 2)
    return round(compra.valor, 2)


def usuario_do_nome(nome: str | None, equipe) -> int | None:
    """Qual usuário do MVO é a pessoa deste nome (gravado numa emissão ou vindo do Manager): mesmo primeiro nome e os
    nomes do mais curto contidos no mais longo ("Amanda Santos" = "Amanda Ketlen Barros dos Santos"), sem ligar para
    maiúsculas e acentos. Só vale se exatamente um usuário bater. `equipe` = pares (id, nome)."""
    def palavras(texto) -> list[str]:   # NFC antes: acento digitado "solto" (letra + sinal) conta como a letra acentuada
        return _normalizar(unicodedata.normalize("NFC", texto or "")).split()

    partes = palavras(nome)
    if not partes:
        return None
    achados = []
    for uid, unome in equipe:
        outras = palavras(unome)
        if not outras or outras[0] != partes[0]:
            continue
        curto, longo = sorted((partes, outras), key=len)
        if set(curto) <= set(longo):
            achados.append(uid)
    return achados[0] if len(achados) == 1 else None


def ligar_emissores(db: Session) -> int:
    """Emissões que guardam só o nome de quem emitiu passam a apontar para o usuário dessa pessoa.

    Acontece com emissão importada do Manager antes de a pessoa ter acesso ao MVO e quando o acesso dela é excluído
    e criado de novo (a emissão fica com o nome e sem usuário, ou apontando para o usuário que não existe mais).
    Sem a ligação, a pessoa aparece nas comissões como "sem acesso ao sistema", separada do próprio usuário.
    Devolve quantas emissões foram ligadas; quem chama grava (commit)."""
    db.flush()   # o nome que acabou de ser criado ou corrigido precisa estar no banco para a busca abaixo
    sem_usuario = or_(Emissao.emissor_id.is_(None), Emissao.emissor_id.not_in(select(Usuario.id)))
    nomes = db.scalars(select(Emissao.emissor_nome).where(sem_usuario, Emissao.emissor_nome.is_not(None)).distinct()).all()
    equipe = [(uid, unome) for uid, unome in db.execute(select(Usuario.id, Usuario.nome))]
    ligadas = 0
    for nome in nomes:
        uid = usuario_do_nome(nome, equipe)
        if uid:
            ligadas += db.execute(update(Emissao).where(sem_usuario, Emissao.emissor_nome == nome)
                                  .values(emissor_id=uid).execution_options(synchronize_session=False)).rowcount or 0
    ligadas += _ligar_vendedores(db, equipe)
    if ligadas:
        db.expire_all()   # as emissões já carregadas nesta sessão passam a mostrar o usuário novo
    return ligadas


def _ligar_vendedores(db: Session, equipe: list) -> int:
    """O mesmo para quem vendeu: a emissão que guarda só os nomes dos vendedores (vinda do Manager antes de a
    pessoa ter acesso) ganha os usuários quando todos os nomes são de alguém da equipe. Sem isso a comissão já
    acha a pessoa pelo nome, mas a emissão não aparece para ela em "as minhas"."""
    so_nome = (Emissao.vendedor_nome.is_not(None), Emissao.vendedor_ids.is_(None), Emissao.vendedor_id.is_(None))
    ligadas = 0
    for texto in db.scalars(select(Emissao.vendedor_nome).where(*so_nome).distinct()).all():
        nomes = [n.strip() for n in texto.split(",") if n.strip()]
        ids = [usuario_do_nome(n, equipe) for n in nomes]
        if nomes and all(ids) and len(set(ids)) == len(ids):
            ligadas += db.execute(update(Emissao).where(*so_nome, Emissao.vendedor_nome == texto)
                                  .values(vendedor_id=ids[0], vendedor_ids=",".join(str(i) for i in ids))
                                  .execution_options(synchronize_session=False)).rowcount or 0
    return ligadas


# ---------------------------------------------------------------- agência ou cliente final
# Dois tipos de emissão. Para agência (B2B) ou franquia (B2F) só existe quem emitiu. Para cliente final (sem
# agência, ou com uma "agência" do tipo B2C) existe quem emitiu e quem vendeu. A mesma regra, emissão por emissão,
# está em Emissao.de_agencia.

VENDAS_PARA = {"agencia": "Agências", "cliente_final": "Cliente final"}


def _ids_de_agencias():
    return select(Agencia.id).where(func.coalesce(Agencia.tipo_negocio, "B2B") != "B2C")


def condicao_para_agencia():
    """Condição SQL: a emissão é para agência ou franquia."""
    return and_(Emissao.agencia_id.is_not(None), Emissao.agencia_id.in_(_ids_de_agencias()))


def condicao_cliente_final():
    """Condição SQL: a emissão é para cliente final (sem agência, agência apagada ou "agência" B2C)."""
    return or_(Emissao.agencia_id.is_(None), Emissao.agencia_id.not_in(_ids_de_agencias()))


# ---------------------------------------------------------------- de quem é a emissão
# Só quem tem a permissão "emissoes_todas" (o Administrador) vê e altera as emissões dos colegas. Os outros veem
# as próprias: as que emitiram e as que venderam (sozinhos ou junto com alguém).


def ve_todas(usuario) -> bool:
    return pode(usuario, "emissoes_todas")


def condicao_minhas(usuario_id: int):
    """Condição SQL: as emissões que a pessoa emitiu ou vendeu."""
    ids, n = Emissao.vendedor_ids, usuario_id
    vendeu = or_(ids == str(n), ids.like(f"{n},%"), ids.like(f"%,{n}"), ids.like(f"%,{n},%"),
                 (ids.is_(None)) & (Emissao.vendedor_id == n))
    return or_(Emissao.emissor_id == n, vendeu)


def so_as_visiveis(consulta, usuario):
    """A consulta de emissões como a pessoa pode ver: inteira para quem vê as de todos; senão, só as dela."""
    return consulta if ve_todas(usuario) else consulta.where(condicao_minhas(usuario.id))


def eh_minha(emissao: Emissao, usuario) -> bool:
    return bool(usuario) and (emissao.emissor_id == usuario.id or usuario.id in emissao.ids_vendedores)


def pode_abrir(usuario, emissao: Emissao) -> bool:
    """A pessoa pode ver (e, tendo a permissão de emitir, alterar) esta emissão."""
    return ve_todas(usuario) or eh_minha(emissao, usuario)
