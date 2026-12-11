"""Cobranças de pagamento: o que as agências e os clientes finais devem, com o link para pagar.

- Agência: junta as emissões dela que ainda não foram cobradas. Cliente final: as vendas dele. Avulsa: um valor
  digitado, sem emissão.
- Quem paga abre o link (sem login) e vê o valor, o que está sendo cobrado e como pagar: PIX (QR Code e
  copia-e-cola montados aqui, ver pix.py), boleto e cartão quando a equipe informa a linha digitável ou o link da
  maquininha. O MVO não emite boleto nem cobra cartão: isso precisa de um serviço de pagamento, que tem tarifa.
- Não há aviso automático de pagamento: a equipe marca como paga quando o dinheiro cai.
- As contas de recebimento (chave PIX, titular, cidade) ficam em Configurações e só quem configura muda: a
  cobrança escolhe uma delas, nunca uma chave digitada na hora.
"""
import json
import re
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload

from ..models import Cliente, Usuario
from ..models_mvo import (FORMAS_RECEBIMENTO, STATUS_COBRANCA, TIPOS_COBRANCA, Agencia, Cobranca, CobrancaItem,
                          Emissao)
from ..servicos import gravar_estado, ler_estado
from . import pix
from .contas import ErroMVO
from .emissoes import condicao_cliente_final, condicao_minhas, eh_minha, so_as_visiveis, ve_todas

CHAVE_CONFIG = "cobranca:config"
MAX_RECEBEDORES = 8
MAX_ITENS = 200
LINK = re.compile(r"^https://[^\s\"'<>]{4,490}$")


# ---------------------------------------------------------------- contas de recebimento (Configurações)


@dataclass
class Recebedor:
    """Conta que recebe os pagamentos: a chave PIX e os dados que aparecem para quem paga."""
    nome: str            # como a equipe chama a conta ("Stone - Vale")
    tipo: str            # tipo da chave (pix.TIPOS_CHAVE)
    chave: str           # já no formato do PIX
    titular: str         # nome que aparece no banco de quem paga
    cidade: str
    banco: str = ""      # texto livre: banco, agência e conta, para quem preferir transferir

    @property
    def chave_escrita(self) -> str:
        """A chave como se lê: CPF/CNPJ com pontos, telefone sem o +55."""
        d = self.chave
        if self.tipo == "cpf" and len(d) == 11:
            return f"{d[:3]}.{d[3:6]}.{d[6:9]}-{d[9:]}"
        if self.tipo == "cnpj" and len(d) == 14:
            return f"{d[:2]}.{d[2:5]}.{d[5:8]}/{d[8:12]}-{d[12:]}"
        if self.tipo == "telefone" and d.startswith("+55"):
            n = d[3:]
            return f"({n[:2]}) {n[2:-4]}-{n[-4:]}"
        return d


def ler_config(db: Session) -> dict:
    """{"recebedores": [Recebedor], "instrucoes": texto para quem paga, "dias": prazo sugerido do vencimento}."""
    try:
        bruto = json.loads(ler_estado(db, CHAVE_CONFIG) or "{}")
    except ValueError:
        bruto = {}
    recebedores = []
    for r in bruto.get("recebedores") or []:
        try:
            recebedores.append(Recebedor(**{k: str(r.get(k) or "") for k in ("nome", "tipo", "chave", "titular", "cidade", "banco")}))
        except (TypeError, AttributeError):
            continue
    dias = bruto.get("dias")
    return {"recebedores": recebedores, "instrucoes": str(bruto.get("instrucoes") or ""),
            "dias": dias if isinstance(dias, int) and 0 <= dias <= 90 else 2}


def gravar_config(db: Session, linhas: list[dict], instrucoes: str, dias: int | None) -> list[str]:
    """Guarda as contas de recebimento. Linha sem chave é ignorada; chave fora do formato vira aviso e não entra.
    Devolve os avisos."""
    avisos, recebedores, nomes = [], [], set()
    for linha in linhas[:MAX_RECEBEDORES * 2]:
        chave_digitada = (linha.get("chave") or "").strip()
        if not chave_digitada:
            continue
        nome = " ".join((linha.get("nome") or "").split())[:60] or "Conta principal"
        tipo = linha.get("tipo") if linha.get("tipo") in pix.TIPOS_CHAVE else ""
        try:
            chave = pix.normalizar_chave(tipo, chave_digitada)
        except pix.ChaveInvalida as erro:
            avisos.append(f"{nome}: {erro}")
            continue
        titular = pix.sem_acento(linha.get("titular") or "", 25)
        cidade = pix.sem_acento(linha.get("cidade") or "", 15)
        if not titular or not cidade:
            avisos.append(f"{nome}: preencha o nome do titular e a cidade (aparecem no banco de quem paga).")
            continue
        if nome.lower() in nomes:
            avisos.append(f"{nome}: já existe uma conta com este nome.")
            continue
        nomes.add(nome.lower())
        recebedores.append(Recebedor(nome=nome, tipo=tipo, chave=chave, titular=titular, cidade=cidade,
                                     banco=" ".join((linha.get("banco") or "").split())[:120]))
    recebedores = recebedores[:MAX_RECEBEDORES]
    dias = dias if isinstance(dias, int) and 0 <= dias <= 90 else 2
    gravar_estado(db, CHAVE_CONFIG, json.dumps({"recebedores": [asdict(r) for r in recebedores],
                                                "instrucoes": (instrucoes or "").strip()[:600], "dias": dias}))
    return avisos


def recebedor_de(db: Session, cobranca: Cobranca) -> Recebedor | None:
    """A conta de recebimento da cobrança: a escolhida ou, se ela não existe mais, a primeira."""
    recebedores = ler_config(db)["recebedores"]
    return next((r for r in recebedores if r.nome == cobranca.recebedor), recebedores[0] if recebedores else None)


def codigo_pix(db: Session, cobranca: Cobranca) -> str | None:
    """O copia-e-cola da cobrança (com o valor e o número dela); None sem conta de recebimento ou sem valor."""
    r = recebedor_de(db, cobranca)
    if r is None or not cobranca.valor or cobranca.valor <= 0 or cobranca.status != "aberta":
        return None
    return pix.copia_e_cola(r.chave, r.titular, r.cidade, cobranca.valor, f"MVO{cobranca.id:08d}")


# ---------------------------------------------------------------- quem vê o quê


def condicao_visiveis(usuario: Usuario):
    """Condição SQL: quem vê as emissões de todos (o Administrador) vê todas as cobranças; os outros, as que
    criaram e as que têm uma emissão deles."""
    delas = select(CobrancaItem.cobranca_id).join(Emissao, CobrancaItem.emissao_id == Emissao.id).where(
        condicao_minhas(usuario.id))
    return or_(Cobranca.criado_por_id == usuario.id, Cobranca.id.in_(delas))


def so_as_visiveis_cobrancas(consulta, usuario: Usuario):
    return consulta if ve_todas(usuario) else consulta.where(condicao_visiveis(usuario))


def pode_abrir(cobranca: Cobranca, usuario: Usuario) -> bool:
    return (ve_todas(usuario) or cobranca.criado_por_id == usuario.id
            or any(i.emissao is not None and eh_minha(i.emissao, usuario) for i in cobranca.itens))


# ---------------------------------------------------------------- emissões a cobrar


def _ja_cobradas():
    """Emissões que já estão numa cobrança em aberto ou paga (a cancelada libera a emissão de novo)."""
    return (select(CobrancaItem.emissao_id).join(Cobranca)
            .where(CobrancaItem.emissao_id.is_not(None), Cobranca.status != "cancelada"))


def emissoes_a_cobrar(db: Session, usuario: Usuario, *, agencia_id: int | None = None, cliente_id: int | None = None,
                      cliente_nome: str = "", inicio: date | None = None, fim: date | None = None) -> list[Emissao]:
    """Emissões válidas, ainda sem cobrança, de uma agência ou de um cliente final, da mais antiga para a mais nova.
    Quem não vê as emissões dos colegas só cobra as próprias."""
    consulta = (select(Emissao).options(selectinload(Emissao.passageiros), selectinload(Emissao.agencia))
                .where(Emissao.status == "ativa", Emissao.id.not_in(_ja_cobradas())))
    if agencia_id:
        consulta = consulta.where(Emissao.agencia_id == agencia_id)
    else:
        nome = " ".join((cliente_nome or "").split()).lower()
        do_cliente = [Emissao.cliente_id == cliente_id] if cliente_id else []
        if nome:
            do_cliente.append(func.lower(Emissao.cliente_nome) == nome)
        if not do_cliente:
            return []
        consulta = consulta.where(condicao_cliente_final(), or_(*do_cliente))
    if inicio:
        consulta = consulta.where(Emissao.data_emissao >= datetime.combine(inicio, datetime.min.time()))
    if fim:
        consulta = consulta.where(Emissao.data_emissao < datetime.combine(fim + timedelta(days=1), datetime.min.time()))
    consulta = so_as_visiveis(consulta, usuario).order_by(Emissao.data_emissao, Emissao.id).limit(MAX_ITENS)
    return list(db.scalars(consulta))


def descricao_da_emissao(e: Emissao) -> str:
    """Como a emissão aparece na cobrança: trecho, localizador, passageiros, a data do voo e o agente (quem pediu
    na agência). Sem nomes de passageiros nem CPFs."""
    partes = ["Passagem " + e.rota if e.rota else "Passagem"]
    if e.localizador:
        partes.append(f"localizador {e.localizador}")
    partes.append(f"{e.qtd_passageiros or 1} passageiro{'s' if (e.qtd_passageiros or 1) != 1 else ''}")
    if e.data_ida:
        partes.append(f"voo em {e.data_ida:%d/%m/%Y}")
    if e.agencia_id and e.agente:      # quem pediu na agência: a agência sabe de quem é cada passagem
        partes.append(f"agente {e.agente}")
    return " · ".join(partes)[:200]


def cobranca_da_emissao(db: Session, emissao_id: int) -> Cobranca | None:
    """A cobrança (em aberto ou paga) em que a emissão está."""
    return db.scalar(select(Cobranca).join(CobrancaItem).where(CobrancaItem.emissao_id == emissao_id,
                                                               Cobranca.status != "cancelada")
                     .order_by(Cobranca.id.desc()))


# ---------------------------------------------------------------- criar, receber, cancelar


def telefone_whatsapp(numero: str | None) -> str:
    """Só dígitos, com o 55 na frente; "" quando não é um telefone com DDD."""
    digitos = re.sub(r"\D", "", numero or "")
    if len(digitos) in (10, 11):
        digitos = "55" + digitos
    return digitos if 12 <= len(digitos) <= 13 else ""


def telefone_escrito(numero: str | None) -> str:
    """O WhatsApp guardado (5585988887777) como se escreve: (85) 98888-7777."""
    digitos = re.sub(r"\D", "", numero or "")
    if digitos.startswith("55") and len(digitos) in (12, 13):
        digitos = digitos[2:]
    return f"({digitos[:2]}) {digitos[2:-4]}-{digitos[-4:]}" if len(digitos) in (10, 11) else (numero or "")


def ler_link(valor: str | None) -> str | None:
    """Endereço do boleto ou do link de pagamento: só https. Vazio = sem link; fora do formato = erro."""
    texto = (valor or "").strip()
    if not texto:
        return None
    if not LINK.fullmatch(texto):
        raise ErroMVO("O link precisa começar com https:// e não ter espaços.")
    return texto


def ler_linha_digitavel(valor: str | None) -> str | None:
    """Linha digitável do boleto: 47 dígitos (boleto de banco) ou 48 (contas). Guarda só os dígitos."""
    digitos = re.sub(r"\D", "", valor or "")
    if not digitos:
        return None
    if len(digitos) not in (47, 48):
        raise ErroMVO("A linha digitável do boleto tem 47 ou 48 números. Confira e cole de novo.")
    return digitos


def linha_escrita(digitos: str | None) -> str:
    """A linha digitável de 47 dígitos com os espaços e pontos de sempre."""
    d = digitos or ""
    if len(d) == 47:
        return f"{d[:5]}.{d[5:10]} {d[10:15]}.{d[15:21]} {d[21:26]}.{d[26:32]} {d[32]} {d[33:]}"
    return d


def criar(db: Session, usuario: Usuario, *, tipo: str, devedor_nome: str, emissoes: list[Emissao] | None = None,
          avulsos: list[tuple[str, float]] | None = None, agencia_id: int | None = None, cliente_id: int | None = None,
          devedor_telefone: str | None = None, vencimento: date | None = None, recebedor: str | None = None,
          descricao: str | None = None, observacao: str | None = None) -> Cobranca:
    """Cria a cobrança com as emissões escolhidas e/ou linhas avulsas (descrição, valor). O valor é a soma."""
    if tipo not in TIPOS_COBRANCA:
        raise ErroMVO("Tipo de cobrança inválido.")
    devedor_nome = " ".join((devedor_nome or "").split())[:160]
    if not devedor_nome:
        raise ErroMVO("Informe de quem é a cobrança.")
    emissoes = list(emissoes or [])
    ja = set(db.scalars(_ja_cobradas().where(CobrancaItem.emissao_id.in_([e.id for e in emissoes] or [0]))))
    if ja:
        locs = ", ".join(e.localizador or f"emissão {e.id}" for e in emissoes if e.id in ja)
        raise ErroMVO(f"Já existe cobrança para: {locs}. Tire da lista ou cancele a cobrança antiga.")
    itens = [CobrancaItem(emissao_id=e.id, descricao=descricao_da_emissao(e), valor=e.total) for e in emissoes]
    for texto, valor in avulsos or []:
        texto = " ".join((texto or "").split())[:200]
        if valor is None or valor <= 0:
            continue
        itens.append(CobrancaItem(descricao=texto or "Valor avulso", valor=round(valor, 2)))
    if not itens:
        raise ErroMVO("A cobrança precisa de pelo menos uma emissão ou de um valor.")
    if len(itens) > MAX_ITENS:
        raise ErroMVO(f"Uma cobrança leva até {MAX_ITENS} linhas. Divida em duas.")
    for n, item in enumerate(itens):
        item.ordem = n
    total = round(sum(i.valor or 0 for i in itens), 2)
    if total <= 0:
        raise ErroMVO("O valor da cobrança ficou zerado: confira o valor das emissões.")
    config = ler_config(db)
    nomes = [r.nome for r in config["recebedores"]]
    cobranca = Cobranca(
        tipo=tipo, agencia_id=agencia_id, cliente_id=cliente_id, devedor_nome=devedor_nome,
        devedor_telefone=telefone_whatsapp(devedor_telefone) or None, valor=total, vencimento=vencimento,
        recebedor=recebedor if recebedor in nomes else (nomes[0] if nomes else None),
        descricao=(descricao or "").strip()[:600] or None, observacao=(observacao or "").strip()[:600] or None,
        criado_por_id=usuario.id, criado_por=usuario.nome, itens=itens,
    )
    db.add(cobranca)
    db.flush()
    return cobranca


def marcar_paga(db: Session, cobranca: Cobranca, usuario: Usuario, *, quando: date | None = None,
                valor: float | None = None, forma: str | None = None, conta: str | None = None) -> None:
    if cobranca.status == "cancelada":
        raise ErroMVO("Esta cobrança foi cancelada: reabra antes de marcar como paga.")
    dia = quando or date.today()
    if dia > date.today():
        raise ErroMVO("A data do pagamento não pode ser no futuro.")
    cobranca.status = "paga"
    cobranca.pago_em = datetime.combine(dia, datetime.now().time())
    cobranca.pago_valor = round(valor, 2) if valor and valor > 0 else cobranca.valor
    cobranca.pago_forma = forma if forma in FORMAS_RECEBIMENTO else "PIX"
    cobranca.pago_conta = " ".join((conta or "").split())[:80] or cobranca.recebedor
    cobranca.pago_por = usuario.nome
    cobranca.atualizado_em = datetime.now()
    db.flush()


def reabrir(db: Session, cobranca: Cobranca) -> None:
    """Volta para "em aberto" (pagamento marcado por engano ou cobrança cancelada por engano)."""
    if cobranca.status == "cancelada":
        ocupadas = set(db.scalars(_ja_cobradas().where(
            CobrancaItem.emissao_id.in_([i.emissao_id for i in cobranca.itens if i.emissao_id] or [0]))))
        if ocupadas:
            raise ErroMVO("Uma emissão desta cobrança já entrou em outra cobrança: crie uma nova em vez de reabrir.")
    cobranca.status = "aberta"
    cobranca.pago_em = cobranca.pago_valor = cobranca.pago_forma = cobranca.pago_conta = cobranca.pago_por = None
    cobranca.atualizado_em = datetime.now()
    db.flush()


def cancelar(db: Session, cobranca: Cobranca) -> None:
    if cobranca.status == "paga":
        raise ErroMVO("Cobrança paga não se cancela: reabra primeiro, se o pagamento foi marcado por engano.")
    cobranca.status = "cancelada"
    cobranca.atualizado_em = datetime.now()
    db.flush()


# ---------------------------------------------------------------- lista e números


def resumo(db: Session, usuario: Usuario, hoje: date | None = None) -> dict:
    """Os números do topo da lista: em aberto, vencidas e recebido no mês (só o que a pessoa pode ver)."""
    hoje = hoje or date.today()
    base = so_as_visiveis_cobrancas(select(func.count(Cobranca.id), func.coalesce(func.sum(Cobranca.valor), 0.0)), usuario)
    abertas = db.execute(base.where(Cobranca.status == "aberta")).one()
    vencidas = db.execute(base.where(Cobranca.status == "aberta", Cobranca.vencimento < hoje)).one()
    inicio_mes = datetime(hoje.year, hoje.month, 1)
    recebido = db.execute(so_as_visiveis_cobrancas(
        select(func.count(Cobranca.id), func.coalesce(func.sum(func.coalesce(Cobranca.pago_valor, Cobranca.valor)), 0.0)),
        usuario).where(Cobranca.status == "paga", Cobranca.pago_em >= inicio_mes)).one()
    return {"abertas": abertas[0], "total_aberto": round(abertas[1] or 0, 2), "vencidas": vencidas[0],
            "total_vencido": round(vencidas[1] or 0, 2), "recebidas": recebido[0],
            "total_recebido": round(recebido[1] or 0, 2)}


def mensagem_whatsapp(cobranca: Cobranca, link: str, agencia: str) -> str:
    """O texto que acompanha o link no WhatsApp."""
    primeiro = (cobranca.devedor_nome or "").split()[0] if cobranca.devedor_nome else ""
    valor = f"R$ {cobranca.valor:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    linhas = [f"Olá{', ' + primeiro if primeiro else ''}! Segue a cobrança nº {cobranca.numero} da {agencia}: {valor}"
              + (f", com vencimento em {cobranca.vencimento:%d/%m/%Y}" if cobranca.vencimento else "") + ".",
              "No link estão os detalhes e o PIX (QR Code e copia-e-cola):", link]
    return "\n".join(linhas)
