"""O menu lateral: as seções e os itens de cada sistema (Alertas, Manager, CRM), com ícone, permissão e contador.

Cada conta pode organizar o próprio menu (Organizar menu): a ordem dos itens e das seções, e quais itens aparecem.
A escolha fica em `usuarios.menu` (JSON), por sistema:
    {"manager": {"ordem": ["@movimentacao", "pedidos", "emissoes", "@consulta", ...], "ocultos": ["franquias"]}}
Na ordem, "@secao" começa uma seção e os itens que vêm depois são dela. Item novo (de uma versão nova do MVO) ou
que não está na ordem guardada entra no fim da seção de sempre; o que a pessoa não tem permissão para ver nunca
aparece, esteja onde estiver.

Item de outro sistema (Trazer de outro sistema, 14/12): entra na ordem como "sistema:item" (ex.: "manager:emissoes").
Ele aparece no menu deste sistema e, ao abrir a página dele, o menu ao lado continua o deste sistema (ver
`paginas_trazidas` e web.modulo_da_pagina). Esconder um item trazido tira ele deste menu.
"""
import json
from dataclasses import dataclass


@dataclass(frozen=True)
class Item:
    id: str
    titulo: str
    href: str
    icone: str  # nome do ícone (Lucide) em _icones_menu.html
    paginas: tuple[str, ...] = ()  # o item fica marcado nestas páginas
    requer: tuple[str, ...] = ()  # permissões (todas)
    condicao: str | None = None  # "api_whatsapp": só com a API do WhatsApp configurada
    contador: str | None = None  # o número ao lado (função do menu: pedidos_abertos, contar_pendentes...)


@dataclass(frozen=True)
class Secao:
    id: str
    titulo: str  # vazio: sem título (o "Início" do Manager)
    itens: tuple[Item, ...]
    grupo: bool = False  # abre e fecha (Configuração do Manager)


PRECOS = Item("precos", "Lista de preços", "/precos", "receipt-text", ("precos",))
EQUIPE = Item("equipe", "Equipe e acessos", "/equipe", "shield-check", ("equipe", "registro"), requer=("usuarios",))
HOTEIS = Item("hoteis", "Hotéis", "/hoteis", "bed-double", ("hoteis",))
PROPOSTAS = Item("propostas", "Propostas", "/propostas", "file-text", ("propostas",))
CONFIGURACOES = Item("configuracoes", "Configurações", "/configuracoes", "settings", ("configuracoes",))
RESPOSTAS_WHATSAPP = Item("whatsapp_respostas", "Respostas do WhatsApp", "/whatsapp/respostas", "message-circle-reply",
                          ("whatsapp_respostas",), condicao="api_whatsapp", contador="respostas_whatsapp")

MENUS: dict[str, tuple[Secao, ...]] = {
    "alertas": (
        Secao("alertas", "Alertas de promoções", (
            Item("fila", "Fila de envio", "/", "inbox", ("fila",), contador="contar_pendentes"),
            Item("interesses", "Por interesse", "/interesses", "target", ("interesses",)),
            Item("clientes", "Clientes", "/clientes", "users",
                 ("clientes", "cliente", "cliente_form", "importar", "formulario")),
            Item("promocoes", "Promoções", "/promocoes", "badge-percent", ("promocoes", "promocao_nova")),
            Item("site", "Site da agência", "/site", "globe", ("site",), requer=("configurar",)),
            PROPOSTAS,
            HOTEIS,
            Item("instagram", "Instagram", "/instagram", "camera", ("instagram",), contador="instagram_prontos"),
            Item("telegram", "Grupos do Telegram", "/telegram", "send", ("telegram",)),
            Item("whatsapp", "Grupos do WhatsApp", "/whatsapp", "message-circle", ("whatsapp",)),
            RESPOSTAS_WHATSAPP,
            Item("historico", "Histórico", "/historico", "history", ("historico",)),
        )),
        Secao("ajustes", "Ajustes", (Item("precos", "Lista de preços", "/precos", "receipt-text", ("precos",),
                                          requer=("milhas_ver",)), EQUIPE, CONFIGURACOES)),
    ),
    "crm": (
        Secao("crm", "CRM", (
            Item("funil", "Funil de vendas", "/crm", "filter", ("crm",)),
            Item("reengajar", "Trazer de volta", "/crm/reengajar", "rotate-ccw", ("reengajar",)),
            RESPOSTAS_WHATSAPP,
            Item("clientes", "Clientes", "/clientes", "users"),
            PROPOSTAS,
            HOTEIS,
            Item("pedidos", "Pedidos de emissão", "/pedidos", "clipboard-list", requer=("milhas_ver",)),
        )),
        Secao("ajustes", "Ajustes", (Item("precos", "Lista de preços", "/precos", "receipt-text", ("precos",),
                                          requer=("milhas_ver",)), EQUIPE, CONFIGURACOES)),
    ),
    "manager": (
        Secao("inicio", "", (Item("inicio", "Início", "/manager", "house", ("painel",)),)),
        Secao("movimentacao", "Movimentação", (
            Item("pedidos", "Pedidos de emissão", "/pedidos", "clipboard-list", ("pedidos", "pedido_form"),
                 contador="pedidos_abertos"),
            Item("emissoes", "Emissões", "/emissoes", "plane-takeoff", ("emissoes", "emissao", "emissao_form")),
            Item("lancamentos", "Lançamentos", "/lancamentos", "arrow-left-right",
                 ("lancamentos", "lancamento_form", "transferencia", "transferencias")),
            Item("cobrancas", "Cobranças", "/cobrancas", "banknote",
                 ("cobrancas", "cobranca", "cobranca_nova", "cobranca_recebimento"), requer=("emitir",)),
            Item("financeiro", "A receber", "/financeiro", "wallet", ("financeiro",), requer=("milhas_ver",),
                 contador="financeiro_a_confirmar"),
            Item("parceiros_faturas", "Faturas dos parceiros", "/parceiros/faturas", "receipt-text",
                 ("parceiros_faturas",), requer=("milhas_ver", "custos")),
            Item("cartoes", "Cartões", "/cartoes", "credit-card", ("cartoes",),
                 requer=("milhas_ver", "custos", "milhas_operar")),
            Item("verificar_comprovante", "Verificar comprovante", "/financeiro/verificar", "shield-check",
                 ("verificar_comprovante",), requer=("milhas_ver",)),
            Item("checkins", "Check-ins", "/checkins", "plane", ("checkins",), requer=("emitir",),
                 contador="checkins_pendentes"),
            Item("pagamentos_milhas", "Milhas a pagar", "/negociacoes/pagamentos", "receipt-text", ("pagamentos_milhas",),
                 requer=("milhas_operar", "custos"), contador="pagamentos_milhas_vencendo"),
            Item("milhas_paradas", "Milhas paradas", "/milhas-paradas", "hourglass", ("milhas_paradas",),
                 requer=("milhas_operar", "custos"), contador="pendencias_vencidas"),
            Item("venda_milhas", "Venda de milhas", "/venda-milhas", "hand-coins", ("venda_milhas",),
                 requer=("custos",), contador="compradores_milhas"),
        )),
        Secao("consulta", "Consulta", (
            Item("disponibilidade", "Disponibilidade", "/disponibilidade", "wallet", ("disponibilidade",),
                 contador="validades_urgentes"),
            Item("voos", "Buscar voos", "/voos", "search", ("voos", "voos_hoteis"), requer=("emitir",)),
            Item("comissoes", "Comissões", "/comissoes", "percent", ("comissoes",)),
        )),
        Secao("cadastro", "Cadastro", (
            Item("clientes", "Clientes", "/manager/clientes", "users",
                 ("clientes_manager", "cliente_manager", "cliente_manager_form")),
            Item("colaboradores", "Colaboradores", "/colaboradores", "contact",
                 ("colaboradores", "colaborador", "colaborador_form")),
            Item("contas", "Programas", "/contas", "award", ("contas", "conta", "conta_form")),
            Item("agencias", "Agências", "/agencias", "building-2", ("agencias", "agencia", "agencia_form")),
            Item("agencias_portal", "Portal das agências", "/agencias-portal", "globe", ("agencias_portal",),
                 requer=("configurar",), contador="portal_pendentes"),
            Item("franquias", "Franquias", "/franquias", "store", ("franquias",)),
            Item("contratos", "Contratos", "/contratos", "file-text", ("contratos", "contratos_documentos", "contratos_modelos")),
            Item("negociacoes", "Negociação Milhas", "/negociacoes", "handshake", ("negociacoes",),
                 requer=("milhas_operar", "custos"), contador="negociacoes_aguardando"),
            Item("compras_externas", "Compras externas", "/compras-externas", "shopping-cart",
                 ("compras_externas", "compra_externa_form")),
            Item("fornecedores", "Fornecedores", "/fornecedores", "truck", ("fornecedores", "fornecedor")),
        )),
        Secao("configuracao", "Configuração", (
            Item("programas", "Tipos de programa", "/programas", "shapes", ("programas", "programa_tipo")),
            PRECOS,
            Item("markups_programa", "Markups de programa", "/markups-programa", "trending-up", ("markups-programa",)),
            Item("markups_companhia", "Markups de companhia", "/markups-companhia", "plane", ("markups-companhia",)),
            Item("grupos_produto", "Grupos de produtos", "/grupos-produto", "boxes", ("grupos-produto",)),
            Item("classificacoes", "Classificações", "/classificacoes", "tags", ("classificacoes",)),
            Item("consolidadores", "Consolidadores", "/consolidadores", "network", ("consolidadores",)),
            Item("importar_manager", "Importar do Manager", "/importar-manager", "file-down", ("importar_manager",),
                 requer=("configurar", "milhas_operar", "custos")),
        ), grupo=True),
        Secao("ajustes", "Ajustes", (EQUIPE, CONFIGURACOES)),
    ),
}
NOMES_MODULOS = {"alertas": "Alertas", "manager": "Manager", "crm": "CRM"}
PERMISSAO_MODULO = {"alertas": "alertas", "manager": "milhas_ver", "crm": "alertas"}   # igual a web.MODULOS
INICIOS = {"fila", "painel", "crm"}   # a página inicial de cada sistema


def _de_fora(modulo: str) -> dict[str, Item]:
    """Os itens dos outros sistemas, pela chave "sistema:item" (o que dá para trazer para o menu deste)."""
    saida = {}
    for outro, secoes in MENUS.items():
        if outro == modulo:
            continue
        for secao in secoes:
            for item in secao.itens:
                saida.setdefault(f"{outro}:{item.id}", item)
    return saida


# ---------------------------------------------------------------- a escolha de cada conta


def preferencias(usuario) -> dict:
    """O que a conta escolheu, por sistema ({} = o menu de sempre)."""
    try:
        dados = json.loads(getattr(usuario, "menu", None) or "{}")
    except ValueError:
        return {}
    return dados if isinstance(dados, dict) else {}


def _organizado(modulo: str, escolha: dict) -> list[tuple[Secao, list[tuple[str, Item]]]]:
    """As seções na ordem escolhida, cada uma com os itens que a pessoa pôs nela, como (chave, item); a chave é o id
    do item ou, para item trazido de outro sistema, "sistema:item". Sem filtrar nada."""
    padrao = MENUS[modulo]
    secoes = {s.id: s for s in padrao}
    itens = {**_de_fora(modulo), **{i.id: i for s in padrao for i in s.itens}}
    de_sempre = {i.id: s.id for s in padrao for i in s.itens}
    ordem = [x for x in escolha.get("ordem", []) if isinstance(x, str)]
    saida: list[tuple[Secao, list[tuple[str, Item]]]] = []
    atual: list[tuple[str, Item]] | None = None
    usados_s, usados_i = set(), set()
    for chave in ordem:
        if chave.startswith("@"):
            secao = secoes.get(chave[1:])
            if secao and secao.id not in usados_s:
                atual = []
                saida.append((secao, atual))
                usados_s.add(secao.id)
        elif chave in itens and chave not in usados_i:
            if atual is None:  # item antes de qualquer seção: vai para a primeira
                atual = []
                saida.append((padrao[0], atual))
                usados_s.add(padrao[0].id)
            atual.append((chave, itens[chave]))
            usados_i.add(chave)
    for secao in padrao:  # seções que não estão na ordem guardada: no lugar de sempre, no fim
        if secao.id not in usados_s:
            saida.append((secao, []))
            usados_s.add(secao.id)
    por_id = {secao.id: lista for secao, lista in saida}
    for item_id, secao_id in de_sempre.items():  # itens novos ou fora da ordem: no fim da seção de sempre
        if item_id not in usados_i:
            por_id[secao_id].append((item_id, itens[item_id]))
    return saida


def _pode_ver(item: Item, usuario, pode, condicoes: dict, chave: str = "") -> bool:
    if ":" in chave and not pode(usuario, PERMISSAO_MODULO.get(chave.split(":")[0], "configurar")):
        return False
    if item.requer and not pode(usuario, *item.requer):
        return False
    return not item.condicao or bool(condicoes.get(item.condicao, lambda: False)())


def montar(modulo: str, usuario, pagina: str, pode, contadores: dict, condicoes: dict) -> list[dict]:
    """O menu do sistema para esta conta: as seções (sem as vazias) com os itens que ela vê, na ordem dela."""
    if modulo not in MENUS:
        return []
    escolha = preferencias(usuario).get(modulo, {})
    ocultos = set(escolha.get("ocultos", []) or [])
    secoes = []
    for secao, itens in _organizado(modulo, escolha):
        visiveis = []
        for chave, item in itens:
            if chave in ocultos or not _pode_ver(item, usuario, pode, condicoes, chave):
                continue
            contador = contadores[item.contador]() if item.contador in contadores else 0
            visiveis.append({"id": item.id, "titulo": item.titulo, "href": item.href, "icone": item.icone,
                             "ativo": pagina in item.paginas, "contador": contador,
                             "de": NOMES_MODULOS[chave.split(":")[0]] if ":" in chave else ""})
        if visiveis:
            secoes.append({"id": secao.id, "titulo": secao.titulo, "grupo": secao.grupo, "itens": visiveis,
                           "aberto": any(i["ativo"] for i in visiveis)})
    return secoes


def para_organizar(modulo: str, usuario, pode, condicoes: dict) -> list[dict]:
    """A lista da tela Organizar menu: seções e itens na ordem da conta, com os escondidos (só o que ela pode ver)."""
    escolha = preferencias(usuario).get(modulo, {})
    ocultos = set(escolha.get("ocultos", []) or [])
    linhas = []
    for secao, itens in _organizado(modulo, escolha):
        linhas.append({"tipo": "secao", "id": "@" + secao.id, "titulo": secao.titulo or "Início (sem título)"})
        for chave, item in itens:
            if _pode_ver(item, usuario, pode, condicoes, chave):
                linhas.append({"tipo": "item", "id": chave, "titulo": item.titulo, "icone": item.icone,
                               "visivel": chave not in ocultos,
                               "de": NOMES_MODULOS[chave.split(":")[0]] if ":" in chave else ""})
    return linhas


def para_trazer(modulo: str, usuario, pode, condicoes: dict) -> list[dict]:
    """Os itens de outros sistemas que a conta vê e que ainda não estão no menu deste: [{chave, titulo, de}]."""
    ja = {x for x in preferencias(usuario).get(modulo, {}).get("ordem", []) if isinstance(x, str)}
    proprios = {i.href for s in MENUS[modulo] for i in s.itens}
    ja_tem = proprios | {_de_fora(modulo)[x].href for x in ja if x in _de_fora(modulo)}
    saida, vistos = [], set()
    for chave, item in _de_fora(modulo).items():
        # a mesma página em dois sistemas (ex.: Pedidos de emissão no Manager e no CRM) aparece uma vez só
        if chave in ja or item.href in ja_tem or item.href in vistos or not _pode_ver(item, usuario, pode, condicoes, chave):
            continue
        vistos.add(item.href)
        saida.append({"chave": chave, "titulo": item.titulo, "icone": item.icone, "de": NOMES_MODULOS[chave.split(":")[0]]})
    return saida


def trazer(usuario, modulo: str, chave: str) -> bool:
    """Põe um item de outro sistema no fim do menu deste (a pessoa arruma o lugar depois). False se não existe."""
    if modulo not in MENUS or chave not in _de_fora(modulo):
        return False
    dados = preferencias(usuario)
    escolha = dados.get(modulo) or {}
    ordem = []
    for secao, itens in _organizado(modulo, escolha):
        ordem.append("@" + secao.id)
        ordem += [c for c, _ in itens]
    if chave not in ordem:
        ordem.append(chave)
    dados[modulo] = {"ordem": ordem, "ocultos": [x for x in escolha.get("ocultos", []) or [] if x != chave]}
    usuario.menu = json.dumps(dados, ensure_ascii=False)
    return True


def paginas_trazidas(usuario, modulo: str) -> set[str]:
    """As páginas dos itens que a conta trouxe de outros sistemas para o menu deste (e não escondeu)."""
    escolha = preferencias(usuario).get(modulo, {}) if modulo in MENUS else {}
    ocultos = set(escolha.get("ocultos", []) or [])
    de_fora = _de_fora(modulo) if modulo in MENUS else {}
    # a página inicial de cada sistema não conta: o "Manager" lá em cima precisa continuar levando ao Manager
    return {p for x in escolha.get("ordem", []) or [] if x in de_fora and x not in ocultos for p in de_fora[x].paginas
            if p not in INICIOS}


def guardar(usuario, modulo: str, ordem: list[str], visiveis: list[str]) -> None:
    """Guarda a ordem e os escondidos do sistema na conta. Só entra o que existe no menu; item trazido de outro
    sistema que ficou escondido sai deste menu."""
    if modulo not in MENUS:
        return
    validos = {"@" + s.id for s in MENUS[modulo]} | {i.id for s in MENUS[modulo] for i in s.itens} | set(_de_fora(modulo))
    visiveis_set = set(visiveis)
    ordem = [x for x in dict.fromkeys(ordem) if x in validos and not (":" in x and x not in visiveis_set)]
    itens = [x for x in ordem if not x.startswith("@")]
    dados = preferencias(usuario)
    dados[modulo] = {"ordem": ordem, "ocultos": [x for x in itens if x not in visiveis_set]}
    usuario.menu = json.dumps(dados, ensure_ascii=False)


def colunas(usuario, modulos: list[str], pode, condicoes: dict) -> list[dict]:
    """A tela Organizar menu em colunas (uma por sistema): cada linha com o id global do item ("sistema:item", o
    sistema de onde ele vem) para poder ir de uma coluna para outra."""
    saida = []
    for modulo in modulos:
        linhas = []
        for linha in para_organizar(modulo, usuario, pode, condicoes):
            if linha["tipo"] == "item":
                linha = {**linha, "global": linha["id"] if ":" in linha["id"] else f"{modulo}:{linha['id']}"}
            linhas.append(linha)
        saida.append({"modulo": modulo, "nome": NOMES_MODULOS[modulo], "linhas": linhas,
                      "personalizado": modulo in preferencias(usuario)})
    return saida


def guardar_colunas(usuario, escolhas: dict[str, tuple[list[str], list[str]]], pode, condicoes: dict) -> None:
    """Guarda as colunas da tela de uma vez. `escolhas[sistema] = (ordem, visiveis)`, com os itens pelo id global.
    Item de um sistema que foi arrastado para a coluna de outro sai do dele (fica escondido lá) e entra no outro."""
    for modulo, (ordem, visiveis) in escolhas.items():
        if modulo not in MENUS:
            continue
        local = lambda g: g.split(":", 1)[1] if g.startswith(modulo + ":") else g   # noqa: E731 (o próprio: sem prefixo)
        ordem_local = [x if x.startswith("@") else local(x) for x in ordem]
        visiveis_local = [local(x) for x in visiveis]
        presentes = set(ordem_local)
        for secao, itens in _organizado(modulo, preferencias(usuario).get(modulo, {})):
            for chave, item in itens:   # foi para outra coluna: aqui ele fica escondido
                if ":" not in chave and chave not in presentes and _pode_ver(item, usuario, pode, condicoes, chave):
                    ordem_local.append(chave)
        guardar(usuario, modulo, ordem_local, visiveis_local)


def restaurar(usuario, modulo: str) -> None:
    dados = preferencias(usuario)
    dados.pop(modulo, None)
    usuario.menu = json.dumps(dados, ensure_ascii=False) if dados else None
