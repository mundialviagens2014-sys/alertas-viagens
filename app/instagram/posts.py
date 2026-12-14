"""Posts do Instagram: o texto da arte e da legenda a partir da promoção, as artes guardadas, a escolha das
promoções para o automático e a limpeza das imagens antigas."""
from __future__ import annotations

import hashlib
import re
from collections import OrderedDict
from datetime import datetime, timedelta

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from .. import aeroportos
from ..config import settings
from ..models import TIPOS_PROMOCAO, FotoDestino, PostInstagram, Promocao
from ..servicos import TIPOS_VIAGEM, formatar_periodo, formatar_preco, formatar_valor, preco_reais, valor_parcela
from . import artes, fotos
from .conf import configuracao, modelos, origens, regioes, so_reais, tipos, viagem

STATUS = {
    "rascunho": ("Em edição", "neutro"), "pronto": ("Pronto para aprovar", "aviso"), "agendado": ("Agendado", "info"),
    "publicando": ("Publicando", "info"), "publicado": ("Publicado", "ok"), "falhou": ("Falhou", "falha"),
    "descartado": ("Descartado", "neutro"),
}


# ---------------------------------------------------------------- o que vai escrito


def telefone_bonito(numero: str) -> str:
    """"5585998123456" → "(85) 99812-3456"."""
    d = re.sub(r"\D", "", numero or "")
    if d.startswith("55") and len(d) in (12, 13):
        d = d[2:]
    if len(d) == 11:
        return f"({d[:2]}) {d[2:7]}-{d[7:]}"
    if len(d) == 10:
        return f"({d[:2]}) {d[2:6]}-{d[6:]}"
    return numero or ""


def contato_da_agencia(db: Session) -> str:
    from .. import whatsapp_api
    from ..servicos import whatsapp_agencia

    return telefone_bonito(whatsapp_api.configuracao(db).get("contato") or whatsapp_agencia(db))


def _valor(p: Promocao) -> tuple[str, str, str]:
    reais = preco_reais(p)
    if reais and p.parcelas:
        return f"{p.parcelas}x de R$", valor_parcela(reais), ""
    if reais:
        return "R$", formatar_preco(reais).removeprefix("R$").strip(), ""
    if p.milhas:
        return "", f"{p.milhas:,}".replace(",", "."), "milhas"
    return "", "Consulte", ""


def dados_da_promocao(db: Session, p: Promocao, conf: dict | None = None, contato: str | None = None) -> artes.Dados:
    conf = conf or configuracao(db)
    pre, valor, pos = _valor(p)
    datas = formatar_periodo(p.data_inicio, p.data_fim, p.datas_texto)
    comum = dict(valor_pre=pre, valor=valor, valor_pos=pos, viagem=TIPOS_VIAGEM.get(p.tipo_viagem or "", ""),
                 datas="" if datas == "datas a confirmar" else datas, companhia=(p.companhia or "").strip()[:40],
                 chamada=conf.get("chamada") or "Reserve pelo WhatsApp",
                 contato=contato if contato is not None else contato_da_agencia(db),
                 perfil=f"@{conf['usuario']}" if conf.get("usuario") else "")
    origem = aeroportos.nome_curto(p.origem) if p.origem else ""
    if p.passagem and p.origem and p.destino:
        destino = aeroportos.nome_curto(p.destino)
        return artes.Dados(titulo=destino, sobre_titulo=f"SAINDO DE {origem.upper()}", cod_origem=p.origem.upper(),
                           cod_destino=p.destino.upper(), cidade_origem=origem, cidade_destino=destino, **comum)
    lugar = (p.lugar or "").strip() or (aeroportos.nome_curto(p.destino) if p.destino else "")
    oferta = (p.titulo or "").strip()
    titulo = lugar or oferta or "Promoção"
    return artes.Dados(titulo=titulo, sob_titulo=oferta if lugar and oferta and oferta.lower() != lugar.lower() else "",
                       sobre_titulo=f"SAINDO DE {origem.upper()}" if origem else "", cidade_origem=origem,
                       lugar_etiqueta=lugar, selo=TIPOS_PROMOCAO.get(p.tipo or "", "Promoção").upper(), **comum)


def titulo_do_post(d: artes.Dados) -> str:
    trecho = f"{d.cidade_origem} → {d.cidade_destino}" if d.passagem else d.titulo
    valor = " ".join(x for x in (d.valor_pre, d.valor, d.valor_pos) if x)
    return f"{trecho} · {valor}"[:200]


def _hashtag(texto: str) -> str:
    limpo = re.sub(r"[^a-z0-9]", "", aeroportos.sem_acento(texto or ""))
    return f"#{limpo}" if limpo else ""


def legenda(p: Promocao, d: artes.Dados, conf: dict, foto: FotoDestino | None = None) -> str:
    """A legenda do modelo de Configurações → Instagram. Linha com variáveis todas vazias some."""
    valor = formatar_valor(p)
    valores = {
        "trecho": f"{d.cidade_origem} → {d.cidade_destino}" if d.passagem else
                  (f"{d.titulo} · {d.sob_titulo}" if d.sob_titulo else d.titulo),
        "destino": d.cidade_destino or d.titulo, "origem": d.cidade_origem,
        "valor": "Consulte o valor" if valor == "consulte" else valor,
        "tipo_viagem": f"({d.viagem.lower()})" if d.viagem else "", "datas": d.datas, "companhia": d.companhia,
        "resumo": "" if p.passagem else (p.resumo or "").strip()[:400], "chamada": d.chamada, "contato": d.contato,
        "perfil": d.perfil, "agencia": settings.agencia_nome, "hashtags": conf.get("hashtags") or "",
        "hashtag_destino": _hashtag(d.cidade_destino or d.titulo),
        "credito": f"📷 {foto.credito}" if foto is not None and foto.credito and (
            conf.get("creditar_foto") == "1" or fotos.credito_obrigatorio(foto)) else "",
    }
    texto = aplicar_modelo(conf.get("legenda") or "", valores)
    if fotos.credito_obrigatorio(foto) and foto.credito not in texto:   # a licença exige o nome do autor
        texto = f"{texto.rstrip()}\n📷 {foto.credito}"
    return texto


FIXAS = {"chamada", "agencia", "perfil"}  # sempre preenchidas: sozinhas, não seguram a linha


def aplicar_modelo(modelo: str, valores: dict[str, str]) -> str:
    """Troca as variáveis. A linha some quando as variáveis dela estão vazias (as fixas, como {chamada}, não contam:
    "📲 {chamada}: {contato}" some sem o número)."""
    linhas = []
    for linha in modelo.replace("\r\n", "\n").split("\n"):
        nomes = re.findall(r"\{(\w+)\}", linha)
        conta = [n for n in nomes if n not in FIXAS] or nomes
        if conta and not any(valores.get(n) for n in conta):
            continue
        linhas.append(re.sub(r"\{(\w+)\}", lambda m: valores.get(m.group(1)) or "", linha).rstrip())
    texto = re.sub(r"\n{3,}", "\n\n", "\n".join(linhas)).strip()
    return texto[:2200]  # o limite de legenda do Instagram


# ---------------------------------------------------------------- artes


_cache: OrderedDict[str, bytes] = OrderedDict()


def previa(db: Session, p: Promocao, modelo: str, formato: str, conf: dict | None = None,
           buscar_foto: bool = True) -> bytes:
    """A arte sem guardar (para escolher o modelo). Guarda as últimas em memória: a tela pede as quatro de uma vez."""
    conf = conf or configuracao(db)
    foto = fotos.foto_da_promocao(db, p, conf, buscar=buscar_foto)
    d = dados_da_promocao(db, p, conf)
    chave = hashlib.sha1(repr((d, modelo, formato, foto.id if foto else None)).encode()).hexdigest()
    if chave in _cache:
        _cache.move_to_end(chave)
        return _cache[chave]
    jpeg = artes.gerar(d, modelo, formato, fotos.abrir(foto))
    _cache[chave] = jpeg
    while len(_cache) > 32:
        _cache.popitem(last=False)
    return jpeg


def criar_post(db: Session, p: Promocao, modelo: str, formato: str, quem: str, conf: dict | None = None,
               texto_legenda: str | None = None, status: str = "pronto", automatico: bool = False,
               agendado_para: datetime | None = None) -> PostInstagram:
    conf = conf or configuracao(db)
    modelo = modelo if modelo in artes.MODELOS else "destaque"
    formato = formato if formato in artes.FORMATOS else "feed"
    # o automático reveza entre as fotos pré-selecionadas do destino (o feed não repete a mesma foto)
    foto = fotos.foto_da_promocao(db, p, conf, rodizio=automatico)
    d = dados_da_promocao(db, p, conf)
    post = PostInstagram(
        promocao_id=p.id, titulo=titulo_do_post(d), modelo=modelo, formato=formato,
        legenda=(texto_legenda if texto_legenda is not None else legenda(p, d, conf, foto)).strip()[:2200],
        status=status, imagem=artes.gerar(d, modelo, formato, fotos.abrir(foto)), foto_id=foto.id if foto else None,
        automatico=automatico, criado_por=quem[:80], agendado_para=agendado_para,
    )
    db.add(post)
    db.flush()
    return post


# ---------------------------------------------------------------- escolha das promoções


def promocao_boa(p: Promocao) -> bool:
    """Dá para postar sem conferir: ativa, sem alerta, com preço ou milhas e com o lugar."""
    return (p.status == "ativa" and not p.precisa_revisao and bool(p.preco or p.milhas)
            and bool((p.origem and p.destino) or p.lugar or p.destino))


def ja_postadas(db: Session) -> set[int]:
    return set(db.scalars(select(PostInstagram.promocao_id).where(PostInstagram.promocao_id.is_not(None))))


def filtrar(q, conf: dict):
    """Os filtros de Configurações → Instagram (tipo, cidade de saída e região do destino) na consulta das promoções."""
    q = q.where(Promocao.tipo.in_(tipos(conf)))
    saida = origens(conf)
    if saida:
        codigos = sorted({c for cidade in saida for c in aeroportos.codigos_do_lugar(cidade)})
        # a passagem precisa sair de uma delas; pacote, hotel e cruzeiro sem cidade de saída também valem
        q = q.where(or_(Promocao.origem.in_(codigos), and_(Promocao.origem.is_(None), Promocao.tipo != "passagem")))
    destinos = regioes(conf)
    if len(destinos) < len(aeroportos.REGIOES):  # destino fora da tabela (ou sem código) não tem região: fica de fora
        q = q.where(Promocao.destino.in_(aeroportos.codigos_das_regioes(destinos)))
    # tipo de viagem: só vale para passagem (pacote, hotel e cruzeiro não têm ida e volta)
    modo = viagem(conf)
    if modo == "ida_volta":
        q = q.where(or_(Promocao.tipo != "passagem", Promocao.tipo_viagem == "ida_volta"))
    elif modo == "sem_so_ida":
        q = q.where(or_(Promocao.tipo != "passagem", Promocao.tipo_viagem.is_(None), Promocao.tipo_viagem != "ida"))
    return q


def recentes(db: Session, conf: dict, dias: int = 7, limite: int = 60) -> list[Promocao]:
    """As promoções que dá para postar (as mais novas primeiro), dentro dos filtros. Com "preço em reais", as em
    milhas só entram quando a Lista de preços converte (a arte sai em reais)."""
    desde = datetime.now() - timedelta(days=dias)
    q = filtrar(select(Promocao).where(Promocao.status == "ativa", Promocao.coletada_em >= desde), conf)
    q = q.order_by(Promocao.coletada_em.desc()).limit(limite * 3)
    reais = so_reais(conf)
    return [p for p in db.scalars(q) if promocao_boa(p) and (not reais or preco_reais(p))][:limite]


def cidades_de_saida(db: Session, dias: int = 60, limite: int = 20) -> list[tuple[str, int]]:
    """As cidades de saída das promoções dos últimos dias (código da cidade, quantas), das que mais aparecem para as
    que menos: as opções do filtro "Saindo de"."""
    desde = datetime.now() - timedelta(days=dias)
    contagem: dict[str, int] = {}
    for origem, quantas in db.execute(select(Promocao.origem, func.count()).where(
            Promocao.origem.is_not(None), Promocao.coletada_em >= desde).group_by(Promocao.origem)):
        cidade = aeroportos.grupo(origem)
        contagem[cidade] = contagem.get(cidade, 0) + quantas
    return sorted(contagem.items(), key=lambda x: (-x[1], aeroportos.sem_acento(aeroportos.nome_curto(x[0]))))[:limite]


def destinos_para_fotos(db: Session, conf: dict, dias: int = 60) -> list[dict]:
    """Os destinos para a pré-seleção de fotos: os das promoções recentes dentro dos filtros (com quantas promoções
    e de onde saem) e os que já têm fotos escolhidas. Primeiro os que ainda não têm pré-seleção, dos mais
    frequentes para os menos."""
    desde = datetime.now() - timedelta(days=dias)
    grupos: dict[str, dict] = {}
    q = filtrar(select(Promocao).where(Promocao.coletada_em >= desde), conf).order_by(Promocao.coletada_em.desc())
    for p in db.scalars(q.limit(4000)):
        chave, nome, busca = fotos.chave_e_nome(p)
        if not chave:
            continue
        g = grupos.setdefault(chave, {"chave": chave, "nome": nome, "busca": busca, "promocoes": 0, "saidas": []})
        g["promocoes"] += 1
        saida = aeroportos.nome_curto(p.origem) if p.origem else ""
        if saida and saida not in g["saidas"]:
            g["saidas"].append(saida)
    guardadas = db.execute(select(FotoDestino.id, FotoDestino.chave, FotoDestino.nome, FotoDestino.escolhida,
                                  FotoDestino.pre).where(FotoDestino.chave != "carrossel",
                                                         or_(FotoDestino.pre.is_(True), FotoDestino.escolhida.is_(True)))
                           .order_by(FotoDestino.escolhida.desc(), FotoDestino.id)).all()
    for foto_id, chave, nome, escolhida, pre in guardadas:
        g = grupos.setdefault(chave, {"chave": chave, "nome": nome or fotos.lugar_da_chave(db, chave)[0], "busca": "",
                                      "promocoes": 0, "saidas": []})
        if pre:
            g.setdefault("pre", []).append(foto_id)
        if escolhida:
            g["principal"] = foto_id
    for g in grupos.values():
        g.setdefault("pre", [])
        g.setdefault("principal", None)
    return sorted(grupos.values(), key=lambda g: (bool(g["pre"]), -g["promocoes"], aeroportos.sem_acento(g["nome"])))


def _lista(itens: list[str], conjuncao: str) -> str:
    return itens[0] if len(itens) == 1 else f"{', '.join(itens[:-1])} {conjuncao} {itens[-1]}"


PLURAIS = {"passagem": "passagens", "pacote": "pacotes", "hotel": "hotéis", "cruzeiro": "cruzeiros"}


def resumo_filtros(conf: dict) -> list[str]:
    """Os filtros em poucas palavras, para mostrar acima da lista: ["saindo de Fortaleza ou Salvador", ...]."""
    saida = [aeroportos.nome_curto(c) for c in origens(conf)]
    partes = ["saindo de " + _lista(saida, "ou") if saida else "saindo de qualquer cidade"]
    destinos = regioes(conf)
    internacionais = [r for r in aeroportos.REGIOES if r != "brasil"]
    if len(destinos) == len(aeroportos.REGIOES):
        partes.append("para qualquer destino")
    elif destinos == ["brasil"]:
        partes.append("só destinos nacionais")
    elif destinos == internacionais:
        partes.append("só destinos internacionais")
    else:
        partes.append("para " + _lista([aeroportos.REGIOES_CURTAS[r] for r in destinos], "e"))
    modo = viagem(conf)
    if modo == "ida_volta":
        partes.append("só ida e volta")
    elif modo == "sem_so_ida":
        partes.append("sem as de somente ida")
    if so_reais(conf):
        partes.append("preço em reais")
    escolhidos = [t for t in PLURAIS if t in tipos(conf)]
    if len(escolhidos) < len(PLURAIS):
        partes.append("só " + _lista([PLURAIS[t] for t in escolhidos], "e"))
    return partes


def proxima_para_o_automatico(db: Session, conf: dict, agora: datetime | None = None) -> Promocao | None:
    """A promoção mais nova (até 2 dias) que ainda não virou post, sem repetir destino no mesmo dia."""
    agora = agora or datetime.now()
    postadas = ja_postadas(db)
    inicio_dia = agora.replace(hour=0, minute=0, second=0, microsecond=0)
    hoje = db.scalars(select(Promocao).join(PostInstagram, PostInstagram.promocao_id == Promocao.id)
                      .where(PostInstagram.criado_em >= inicio_dia)).all()
    lugares_hoje = {fotos.chave_e_nome(p)[0] for p in hoje}
    for p in recentes(db, conf, dias=2, limite=40):
        if p.id in postadas or fotos.chave_e_nome(p)[0] in lugares_hoje:
            continue
        return p
    return None


def proximo_modelo(db: Session, conf: dict) -> str:
    """Os modelos ligados, um de cada vez (o feed não fica todo igual)."""
    from .conf import gravar

    lista = modelos(conf)
    try:
        i = int(conf.get("proximo_modelo") or 0)
    except ValueError:
        i = 0
    gravar(db, "proximo_modelo", str((i + 1) % len(lista)))
    conf["proximo_modelo"] = str((i + 1) % len(lista))
    return lista[i % len(lista)]


def automaticos_hoje(db: Session, agora: datetime | None = None) -> int:
    """Quantas promoções o automático já usou hoje (feed e story da mesma promoção contam uma vez)."""
    agora = agora or datetime.now()
    inicio = agora.replace(hour=0, minute=0, second=0, microsecond=0)
    return db.scalar(select(func.count(func.distinct(PostInstagram.promocao_id))).where(
        PostInstagram.automatico.is_(True), PostInstagram.criado_em >= inicio)) or 0


def ultimo_automatico(db: Session) -> datetime | None:
    return db.scalar(select(func.max(PostInstagram.criado_em)).where(PostInstagram.automatico.is_(True)))


def limpar_imagens(db: Session, agora: datetime | None = None) -> int:
    """Tira a imagem dos posts publicados há mais de 30 dias e dos descartados ou com falha há mais de 7 (o
    registro, a legenda e o link ficam)."""
    agora = agora or datetime.now()
    velhos = db.scalars(select(PostInstagram).where(PostInstagram.imagem.is_not(None), (
        ((PostInstagram.status == "publicado") & (PostInstagram.criado_em < agora - timedelta(days=30)))
        | (PostInstagram.status.in_(("descartado", "falhou")) & (PostInstagram.criado_em < agora - timedelta(days=7)))
    ))).all()
    for post in velhos:
        post.imagem = None
    return len(velhos)
