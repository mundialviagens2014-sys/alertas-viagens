"""Portal das agências: outras agências se cadastram, a Mundial aprova e elas buscam voos em milhas pelo Voe Milhas
(gastando os créditos da Mundial, até o limite do mês de cada uma). Fica fora do MVO: contas próprias, telas
próprias (em /portal ou no endereço agencias.<domínio>) e nenhum acesso aos dados do MVO.

O que a agência vê de cada voo: programa, voo, horários, paradas, milhas, taxa e o preço da Mundial para agência
(Lista de preços, tipo Agência, ou o preço próprio da agência ligada a ela). Nunca o custo nem o lucro.
"""
from __future__ import annotations

import json
import re
import secrets
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import aeroportos
from . import voemilhas as vm
from .models_mvo import Agencia, BuscaPortal, BuscaVoeMilhas, ContaPortal, PedidoEmissao
from .servicos import conferir_senha, gerar_hash_senha, gravar_estado, ler_estado

STATUS = {"pendente": "Esperando aprovação", "ativa": "Liberada", "recusada": "Recusada", "bloqueada": "Bloqueada"}
CHAVE_LIGADO = "portal_ligado"
CHAVE_LIMITE = "portal_limite_padrao"
LIMITE_PADRAO = 30            # créditos por mês, para cada agência, quando ninguém mudou
VALIDADE_LINK_SENHA = timedelta(hours=48)
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")
SENHA_MINIMA = 8


class FalhaPortal(ValueError):
    """Mensagem para a agência ver na tela."""


# ---------------------------------------------------------------- configuração (no MVO)


def ligado(db: Session) -> bool:
    return (ler_estado(db, CHAVE_LIGADO) or "1") == "1"


def limite_padrao(db: Session) -> int:
    try:
        return max(int(ler_estado(db, CHAVE_LIMITE) or LIMITE_PADRAO), 0)
    except ValueError:
        return LIMITE_PADRAO


def salvar_config(db: Session, ligar: bool, limite: int) -> None:
    gravar_estado(db, CHAVE_LIGADO, "1" if ligar else "0")
    gravar_estado(db, CHAVE_LIMITE, str(max(min(int(limite), 100000), 0)))


# ---------------------------------------------------------------- contas


def so_digitos(texto: str | None) -> str:
    return re.sub(r"\D", "", texto or "")


def cnpj_valido(cnpj: str) -> bool:
    d = so_digitos(cnpj)
    if len(d) != 14 or d == d[0] * 14:
        return False
    for tamanho in (12, 13):
        pesos = list(range(tamanho - 7, 1, -1)) + list(range(9, 1, -1))
        soma = sum(int(n) * p for n, p in zip(d[:tamanho], pesos))
        digito = 0 if soma % 11 < 2 else 11 - soma % 11
        if int(d[tamanho]) != digito:
            return False
    return True


def formatar_cnpj(cnpj: str | None) -> str:
    d = so_digitos(cnpj)
    return f"{d[:2]}.{d[2:5]}.{d[5:8]}/{d[8:12]}-{d[12:]}" if len(d) == 14 else (cnpj or "")


def conta_por_email(db: Session, email: str) -> ContaPortal | None:
    return db.scalar(select(ContaPortal).where(ContaPortal.email == (email or "").strip().lower()))


def cadastrar(db: Session, *, nome_agencia: str, cnpj: str, cidade: str, responsavel: str, email: str,
              whatsapp: str, senha: str, senha2: str) -> ContaPortal:
    """Conta nova, esperando aprovação. Levanta FalhaPortal com o que está errado."""
    nome_agencia, responsavel, cidade = nome_agencia.strip()[:160], responsavel.strip()[:160], cidade.strip()[:80]
    email = email.strip().lower()[:160]
    fone = so_digitos(whatsapp)
    if not nome_agencia or not responsavel:
        raise FalhaPortal("Preencha o nome da agência e o nome do responsável.")
    if not cnpj_valido(cnpj):
        raise FalhaPortal("Confira o CNPJ: ele não é válido.")
    if not EMAIL.match(email):
        raise FalhaPortal("Confira o e-mail.")
    if not 10 <= len(fone) <= 13:
        raise FalhaPortal("Confira o WhatsApp, com DDD.")
    if len(senha) < SENHA_MINIMA:
        raise FalhaPortal(f"A senha precisa ter pelo menos {SENHA_MINIMA} caracteres.")
    if senha != senha2:
        raise FalhaPortal("As duas senhas não são iguais.")
    if conta_por_email(db, email):
        raise FalhaPortal("Já existe um cadastro com esse e-mail. Entre com ele ou peça um link de senha nova à "
                          "Mundial Viagens.")
    conta = ContaPortal(nome_agencia=nome_agencia, cnpj=so_digitos(cnpj), cidade=cidade or None,
                        responsavel=responsavel, email=email, whatsapp=fone, senha_hash=gerar_hash_senha(senha))
    db.add(conta)
    db.flush()
    return conta


def entrar(db: Session, email: str, senha: str) -> ContaPortal | None:
    """A conta com esse e-mail e senha (qualquer situação: a tela explica pendente, recusada e bloqueada)."""
    conta = conta_por_email(db, email)
    if conta is None or not conferir_senha(senha, conta.senha_hash):
        return None
    conta.ultimo_acesso = datetime.now()
    return conta


def decidir(db: Session, conta: ContaPortal, status: str, quem: str, motivo: str = "") -> None:
    if status not in STATUS or status == "pendente":
        raise FalhaPortal("Situação inválida.")
    conta.status = status
    conta.decidido_por, conta.decidido_em = (quem or "")[:120] or None, datetime.now()
    conta.motivo = (motivo or "").strip()[:300] or None


def link_de_senha(db: Session, conta: ContaPortal) -> str:
    """Código para o link de senha nova (vale 48 horas e uma vez só). A Mundial copia e manda à agência."""
    conta.token_senha = secrets.token_urlsafe(24)
    conta.token_senha_ate = datetime.now() + VALIDADE_LINK_SENHA
    return conta.token_senha


def conta_do_link(db: Session, token: str) -> ContaPortal | None:
    if not token or len(token) > 64:
        return None
    conta = db.scalar(select(ContaPortal).where(ContaPortal.token_senha == token))
    if conta is None or not conta.token_senha_ate or conta.token_senha_ate < datetime.now():
        return None
    return conta


def trocar_senha(conta: ContaPortal, senha: str, senha2: str) -> None:
    if len(senha) < SENHA_MINIMA:
        raise FalhaPortal(f"A senha precisa ter pelo menos {SENHA_MINIMA} caracteres.")
    if senha != senha2:
        raise FalhaPortal("As duas senhas não são iguais.")
    conta.senha_hash = gerar_hash_senha(senha)
    conta.token_senha = conta.token_senha_ate = None


def pendentes(db: Session) -> int:
    return db.scalar(select(func.count(ContaPortal.id)).where(ContaPortal.status == "pendente")) or 0


# ---------------------------------------------------------------- créditos


def _inicio_do_mes(hoje: date | None = None) -> datetime:
    hoje = hoje or date.today()
    return datetime(hoje.year, hoje.month, 1)


def limite_da_conta(db: Session, conta: ContaPortal) -> int:
    return conta.limite_mes if conta.limite_mes is not None else limite_padrao(db)


def usados_no_mes(db: Session, conta_id: int, hoje: date | None = None) -> int:
    return int(db.scalar(select(func.coalesce(func.sum(BuscaPortal.creditos), 0)).where(
        BuscaPortal.conta_id == conta_id, BuscaPortal.criado_em >= _inicio_do_mes(hoje))) or 0)


def usados_por_conta(db: Session, hoje: date | None = None) -> dict[int, int]:
    linhas = db.execute(select(BuscaPortal.conta_id, func.sum(BuscaPortal.creditos))
                        .where(BuscaPortal.criado_em >= _inicio_do_mes(hoje)).group_by(BuscaPortal.conta_id)).all()
    return {c: int(s or 0) for c, s in linhas}


def restantes(db: Session, conta: ContaPortal) -> int:
    return max(limite_da_conta(db, conta) - usados_no_mes(db, conta.id), 0)


# ---------------------------------------------------------------- busca


def _recado_para_agencia(e: vm.FalhaVoeMilhas) -> str:
    """O erro do Voe Milhas, sem os detalhes internos da Mundial (chave, IP, teto, saldo)."""
    if e.codigo == "dados":
        return str(e)
    if e.codigo in ("limite",):
        return "Muitas buscas ao mesmo tempo. Espere um minuto e tente de novo."
    if e.codigo in ("tempo", "fora_do_ar"):
        return "As companhias demoraram para responder. Tente de novo daqui a pouco."
    return "A busca está indisponível agora. Tente mais tarde ou fale com a Mundial Viagens."


def _custa(db: Session, parametros: dict, conf: dict) -> int:
    """Quanto a busca pode gastar no limite da agência: nada, se a mesma busca acabou de ser feita (resposta guardada);
    senão, um crédito por programa pedido."""
    guardada = vm._guardada(db, "voos", vm._chave("voos", parametros), vm.cache_min(conf))
    return 0 if guardada is not None else len(parametros["programs"])


# ---------------------------------------------------------------- busca por etapas (uma companhia de cada vez)
# A tela mostra a busca acontecendo: "Buscando GOL…", "GOL concluída", "Buscando LATAM…". Cada etapa é uma consulta
# ao Voe Milhas com um programa só (o Voe Milhas cobra por programa que devolve voo, então custa o mesmo que uma
# consulta com todos). O plano fica na própria BuscaPortal; cada etapa roda uma vez só.

COMPANHIAS = {   # programa do Voe Milhas → (companhia que a agência reconhece, classe da cor)
    "Azul": ("Azul", "azul"), "Latam": ("LATAM", "latam"), "Smiles": ("GOL", "gol"), "TAP": ("TAP", "tap"),
    "AA": ("American Airlines", "aa"),
}
ORDEM = ("Azul", "Latam", "Smiles", "TAP", "AA")


SO_INTERNACIONAL = ("TAP",)   # programas que ficam de fora quando origem e destino são no Brasil


def nacional(origem: str, destino: str) -> bool:
    """Os dois aeroportos no Brasil (pela lista do MVO; código desconhecido conta como de fora)."""
    return (origem or "").upper() in aeroportos.BRASIL and (destino or "").upper() in aeroportos.BRASIL


def logo(programa: str) -> str:
    """A logo da companhia (arquivos que o dono mandou, em static/companhias)."""
    cor = COMPANHIAS.get(programa, ("", ""))[1]
    return f"/static/companhias/{cor}.png" if cor else ""


def companhia(programa: str) -> str:
    return COMPANHIAS.get(programa, (programa, ""))[0]


def _plano(linha: BuscaPortal) -> dict | None:
    try:
        plano = json.loads(linha.etapas) if linha.etapas else None
    except ValueError:
        return None
    return plano if isinstance(plano, dict) and isinstance(plano.get("etapas"), list) else None


def _parametros_da_etapa(plano: dict, etapa: dict) -> dict:
    p = plano["pedido"]
    volta = etapa["s"] == "volta"
    return vm.parametros_de_voo(p["destino"] if volta else p["origem"], p["origem"] if volta else p["destino"],
                                date.fromisoformat(p["volta"] if volta else p["ida"]), p["passageiros"], p["cabine"],
                                [etapa["p"]])


def _disponivel(db: Session, conf: dict) -> bool:
    return ligado(db) and vm.configurada(conf) and not vm.recusada(conf)


def planejar(db: Session, conta: ContaPortal, *, origem: str, destino: str, ida: date, volta: date | None = None,
             passageiros: int = 1, cabine: str = "economy", programas=None) -> BuscaPortal:
    """Confere tudo (dados, situação da conta, limite do mês) e monta as etapas, sem gastar nada ainda."""
    if conta.status != "ativa":
        raise FalhaPortal("Sua conta ainda não está liberada para buscar.")
    conf = vm.configuracao(db)
    if not _disponivel(db, conf):
        raise FalhaPortal("A busca está indisponível agora. Tente mais tarde ou fale com a Mundial Viagens.")
    if volta is not None and volta < ida:
        raise FalhaPortal("A volta não pode ser antes da ida.")
    try:
        base = vm.parametros_de_voo(origem, destino, ida, passageiros, cabine, programas)
        if volta is not None:
            vm.parametros_de_voo(destino, origem, volta, passageiros, cabine, programas)
    except vm.FalhaVoeMilhas as e:
        raise FalhaPortal(str(e)) from e
    escolhidos = [p for p in ORDEM if p in base["programs"]] + [p for p in base["programs"] if p not in ORDEM]
    if nacional(base["origin"], base["destination"]):   # a TAP não faz voo dentro do Brasil: não gasta consulta
        escolhidos = [p for p in escolhidos if p not in SO_INTERNACIONAL]
        if not escolhidos:
            raise FalhaPortal("A TAP não faz voos dentro do Brasil. Marque outra companhia.")
    plano = {"pedido": {"origem": base["origin"], "destino": base["destination"], "ida": ida.isoformat(),
                        "volta": volta.isoformat() if volta else None, "passageiros": base["passengers"],
                        "cabine": base["cabin"]},
             "etapas": [{"s": s, "p": p, "estado": "esperando"} for s in (("ida", "volta") if volta else ("ida",))
                        for p in escolhidos]}
    pode_gastar = sum(_custa(db, _parametros_da_etapa(plano, e), conf) for e in plano["etapas"])
    sobra = restantes(db, conta)
    if pode_gastar > sobra:
        raise FalhaPortal(
            f"Esta busca pode gastar até {pode_gastar} crédito{'s' if pode_gastar != 1 else ''} e restam {sobra} "
            "neste mês. Marque menos companhias, busque só a ida ou fale com a Mundial Viagens para aumentar o limite.")
    resumo = f"{base['origin']} → {base['destination']} · {ida:%d/%m/%Y}" + (f" a {volta:%d/%m/%Y}" if volta else "")
    linha = BuscaPortal(conta_id=conta.id, creditos=0, resumo=resumo[:160], etapas=json.dumps(plano))
    db.add(linha)
    db.flush()
    return linha


def etapas_publicas(linha: BuscaPortal) -> list[dict]:
    """As etapas como a tela mostra (sem ids internos)."""
    plano = _plano(linha) or {"etapas": []}
    return [{"i": i, "sentido": e["s"], "programa": e["p"], "companhia": companhia(e["p"]),
             "cor": COMPANHIAS.get(e["p"], ("", ""))[1], "estado": e["estado"], "voos": e.get("voos", 0),
             "menor": e.get("menor"), "recado": e.get("recado")} for i, e in enumerate(plano["etapas"])]


def _gravar_etapa(db: Session, linha: BuscaPortal, i: int, mudancas: dict, so_se: str | None = None,
                  creditos: int = 0) -> bool:
    """Grava o que mudou numa etapa, com a linha travada (as companhias rodam ao mesmo tempo, cada uma num pedido;
    sem a trava, uma resposta apagaria a outra). Com `so_se`, só grava se a etapa ainda estiver nesse estado."""
    db.commit()
    db.refresh(linha, with_for_update=True)
    plano = _plano(linha)
    if plano is None or not 0 <= i < len(plano["etapas"]):
        db.rollback()
        return False
    e = plano["etapas"][i]
    if so_se is not None and e["estado"] != so_se:
        db.rollback()
        return False
    e.update(mudancas)
    linha.etapas = json.dumps(plano)
    linha.creditos = (linha.creditos or 0) + creditos
    db.commit()
    return True


def rodar_etapa(db: Session, conta: ContaPortal, linha: BuscaPortal, i: int) -> dict:
    """Roda a etapa i (uma companhia num sentido), se ainda não rodou. Pode rodar ao mesmo tempo que as outras
    etapas da busca. Erro numa companhia não para as outras."""
    plano = _plano(linha)
    if plano is None or not 0 <= i < len(plano["etapas"]):
        raise FalhaPortal("Etapa inválida.")
    if plano["etapas"][i]["estado"] != "esperando" or not _gravar_etapa(db, linha, i, {"estado": "buscando"},
                                                                         so_se="esperando"):
        return etapas_publicas(linha)[i]
    e = _plano(linha)["etapas"][i]
    conf = vm.configuracao(db)
    parametros = _parametros_da_etapa(plano, e)
    creditos = 0
    if conta.status != "ativa" or not _disponivel(db, conf):
        mudancas = {"estado": "erro", "recado": "Busca indisponível agora."}
    elif _custa(db, parametros, conf) > restantes(db, conta):
        mudancas = {"estado": "erro", "recado": "Acabaram os créditos do mês."}
    else:
        try:
            busca = vm.buscar_voos(db, origem=parametros["origin"], destino=parametros["destination"],
                                   data=date.fromisoformat(parametros["departureDate"]),
                                   passageiros=parametros["passengers"], cabine=parametros["cabin"],
                                   programas=parametros["programs"], usuario=f"Portal: {conta.nome_agencia}"[:120],
                                   conf=conf)
        except vm.FalhaVoeMilhas as falha:
            mudancas = {"estado": "erro", "recado": _recado_para_agencia(falha)}
        else:
            creditos = 0 if busca.do_cache else busca.creditos
            lista = voos(db, conta, busca)
            precos = [v.venda_por_passageiro for v in lista if v.venda_por_passageiro is not None]
            mudancas = {"estado": "ok" if lista else "vazio", "busca": busca.id, "voos": len(lista),
                        "creditos": creditos, "menor": min(precos) if precos else None}
    _gravar_etapa(db, linha, i, mudancas, creditos=creditos)
    return etapas_publicas(linha)[i]


def voos_da_etapa(db: Session, conta: ContaPortal, linha: BuscaPortal, i: int) -> list[vm.Voo]:
    plano = _plano(linha)
    if plano is None or not 0 <= i < len(plano["etapas"]) or not plano["etapas"][i].get("busca"):
        return []
    busca = db.get(BuscaVoeMilhas, plano["etapas"][i]["busca"])
    return voos(db, conta, busca) if busca is not None else []


def companhias_da_busca(linha: BuscaPortal | None, programas=()) -> list[dict]:
    """Um cartão por companhia, juntando ida e volta: buscando, quantos voos e o menor preço por pessoa."""
    publicas = etapas_publicas(linha) if linha is not None else []
    nomes = list(dict.fromkeys([e["programa"] for e in publicas])) or [p for p in ORDEM if p in programas]
    saida = []
    for prog in nomes:
        dela = [e for e in publicas if e["programa"] == prog]
        estados = {e["estado"] for e in dela}
        precos = [e["menor"] for e in dela if e.get("menor") is not None]
        if not dela:
            estado = "pronta"
        elif estados & {"esperando", "buscando"}:
            estado = "esperando"
        elif "ok" in estados:
            estado = "ok"
        elif estados == {"erro"}:
            estado = "erro"
        else:
            estado = "vazio"
        saida.append({"programa": prog, "companhia": companhia(prog), "cor": COMPANHIAS.get(prog, ("", ""))[1],
                      "logo": logo(prog),
                      "estado": estado, "voos": sum(e.get("voos") or 0 for e in dela),
                      "menor": min(precos) if precos else None,
                      "recado": next((e.get("recado") for e in dela if e.get("recado")), None)})
    return saida


def rodar_todas(db: Session, conta: ContaPortal, linha: BuscaPortal) -> None:
    """Sem script na página: roda as etapas em seguida, no mesmo pedido."""
    for i in range(len((_plano(linha) or {"etapas": []})["etapas"])):
        rodar_etapa(db, conta, linha, i)


def busca_da_conta(db: Session, conta: ContaPortal, busca_portal_id: int) -> BuscaPortal | None:
    """Só as buscas da própria agência abrem."""
    linha = db.get(BuscaPortal, busca_portal_id)
    return linha if linha is not None and linha.conta_id == conta.id else None


def ultimas_buscas(db: Session, conta: ContaPortal, limite: int = 8) -> list[BuscaPortal]:
    return db.scalars(select(BuscaPortal).where(BuscaPortal.conta_id == conta.id)
                      .order_by(BuscaPortal.id.desc()).limit(limite)).all()


def _agencia_para_preco(conta: ContaPortal) -> Agencia:
    """A agência ligada no MVO (com o preço próprio dela, se tiver) ou o preço geral para agência (B2B)."""
    return conta.agencia if conta.agencia is not None else Agencia(tipo_negocio="B2B")


def voos(db: Session, conta: ContaPortal, busca: BuscaVoeMilhas | None) -> list[vm.Voo]:
    """Os voos da busca com o preço da Mundial para a agência. O custo nunca é calculado aqui."""
    lista = vm.voos_da_busca(db, busca, agencia=_agencia_para_preco(conta), ver_custo=False)
    for v in lista:
        v.custo = None
    return lista


@dataclass
class Sentido:
    nome: str
    busca: BuscaVoeMilhas
    voos: list
    origem: str
    destino: str
    data: date | None
    passageiros: int
    cabine: str
    etapas: list | None = None   # busca por etapas: como foi cada companhia neste sentido


def sentidos(db: Session, conta: ContaPortal, linha: BuscaPortal) -> list[Sentido]:
    """Ida e volta de uma busca da agência, juntando as companhias (busca por etapas) ou a busca antiga inteira."""
    plano = _plano(linha)
    if plano is None:
        return [s for s in (sentido(db, conta, "Ida", linha.busca), sentido(db, conta, "Volta", linha.volta)) if s]
    publicas = etapas_publicas(linha)
    p = plano["pedido"]
    saida = []
    for chave, nome in (("ida", "Ida"), ("volta", "Volta")):
        if chave == "volta" and not p.get("volta"):
            continue
        dessas = [(e, publicas[i]) for i, e in enumerate(plano["etapas"]) if e["s"] == chave]
        buscas = [db.get(BuscaVoeMilhas, e["busca"]) for e, _ in dessas if e.get("busca")]
        lista = [v for b in buscas if b is not None for v in voos(db, conta, b)]
        lista.sort(key=lambda v: (v.venda is None, v.venda if v.venda is not None else v.milhas, v.milhas, v.saida))
        volta = chave == "volta"
        saida.append(Sentido(nome=nome, busca=next((b for b in buscas if b is not None), None), voos=lista,
                             origem=p["destino"] if volta else p["origem"], destino=p["origem"] if volta else p["destino"],
                             data=date.fromisoformat(p["volta"] if volta else p["ida"]), passageiros=p["passageiros"],
                             cabine=p["cabine"], etapas=[pub for _, pub in dessas]))
    return saida


def sentido(db: Session, conta: ContaPortal, nome: str, busca: BuscaVoeMilhas | None) -> Sentido | None:
    if busca is None:
        return None
    p = vm.parametros_de(busca)
    try:
        dia = date.fromisoformat(str(p.get("departureDate")))
    except ValueError:
        dia = None
    return Sentido(nome=nome, busca=busca, voos=voos(db, conta, busca), origem=str(p.get("origin") or ""),
                   destino=str(p.get("destination") or ""), data=dia, passageiros=int(p.get("passengers") or 1),
                   cabine=str(p.get("cabin") or "economy"))


def achar_voo(lista: list[vm.Voo], chave: str) -> vm.Voo | None:
    """O voo pela chave "programa|número|saída" que vai no formulário."""
    return next((v for v in lista if f"{v.programa}|{v.numero}|{v.saida}" == chave), None)


# ---------------------------------------------------------------- pedido de emissão


def pedir_emissao(db: Session, conta: ContaPortal, ida: Sentido, voo_ida: vm.Voo, volta: Sentido | None = None,
                  voo_volta: vm.Voo | None = None, passageiros_texto: str = "", observacoes: str = "") -> PedidoEmissao:
    """O pedido cai em Pedidos de emissão no MVO, com o voo, o preço mostrado e a agência."""
    if conta.status != "ativa":
        raise FalhaPortal("Sua conta ainda não está liberada.")
    linhas = [f"Pedido feito no Portal das agências por {conta.responsavel} ({conta.nome_agencia}, "
              f"CNPJ {formatar_cnpj(conta.cnpj)})."]
    for nome, s, v in (("Ida", ida, voo_ida), ("Volta", volta, voo_volta)):
        if s is None or v is None:
            continue
        linhas.append(f"{nome}: {s.origem} → {s.destino} em {s.data:%d/%m/%Y} · {v.programa} · "
                      f"{' '.join(x for x in (v.companhia, v.numero) if x)} · {v.saida} → {v.chegada} · "
                      f"{v.paradas_texto or ''} · {v.milhas:,} milhas + R$ {v.taxa:.2f} de taxa por pessoa"
                      .replace(",", "."))
    if observacoes.strip():
        linhas.append("Observações da agência: " + observacoes.strip()[:1000])
    preco = None
    if voo_ida.venda is not None and (voo_volta is None or voo_volta.venda is not None):
        preco = round(voo_ida.venda + (voo_volta.venda if voo_volta else 0), 2)
        linhas.append(f"Preço mostrado à agência (todos os passageiros, com taxas): R$ {preco:,.2f}"
                      .replace(",", "X").replace(".", ",").replace("X", "."))
    pedido = PedidoEmissao(
        status="aguardando", requisitante_nome=conta.responsavel[:160], agencia_id=conta.agencia_id,
        contato=" · ".join(x for x in (conta.whatsapp, conta.email) if x)[:160],
        tipo_emissao="ida_volta" if voo_volta else "simples", programa=voo_ida.programa,
        companhia=voo_ida.companhia or None, origem=ida.origem[:3], destino=ida.destino[:3], data_ida=ida.data,
        data_volta=volta.data if volta and voo_volta else None, qtd_passageiros=ida.passageiros,
        passageiros=passageiros_texto.strip()[:4000] or None, observacoes="\n".join(linhas),
        preco_combinado=preco, usuario=f"Portal: {conta.nome_agencia}"[:120], portal_conta_id=conta.id)
    if conta.agencia_id is None:   # sem agência ligada, o nome aparece no lugar dela
        pedido.requisitante_nome = f"{conta.nome_agencia} · {conta.responsavel}"[:160]
    db.add(pedido)
    db.flush()
    return pedido


def pedidos_da_conta(db: Session, conta: ContaPortal, limite: int = 30) -> list[PedidoEmissao]:
    return db.scalars(select(PedidoEmissao).where(PedidoEmissao.portal_conta_id == conta.id)
                      .order_by(PedidoEmissao.id.desc()).limit(limite)).all()


def ligar_agencia(db: Session, conta: ContaPortal, agencia_id: int | None, criar: bool = False) -> None:
    """Liga a conta a uma agência do MVO (preços próprios e pedidos no nome dela), ou cria a agência com os dados
    do cadastro."""
    if criar:
        agencia = Agencia(nome=conta.nome_agencia, documento=conta.cnpj, cidade=conta.cidade,
                          telefone=conta.whatsapp, email_comercial=conta.email, tipo_negocio="B2B")
        db.add(agencia)
        db.flush()
        conta.agencia_id = agencia.id
    else:
        conta.agencia_id = agencia_id if agencia_id and db.get(Agencia, agencia_id) else None
