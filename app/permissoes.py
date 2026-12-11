"""Níveis de acesso do MVO.

Cada usuário tem um papel; cada papel libera um conjunto de permissões.
Na atualização, o primeiro usuário (o administrador original) vira Administrador e os outros que já
existiam viram Atendente (só alertas); o administrador ajusta em Equipe e acessos.
"""

PERMISSOES: dict[str, str] = {
    "alertas": "Alertas e CRM: fila de envio, clientes, promoções, propostas, hotéis e funil de vendas",
    "milhas_ver": "Manager: ver contas, saldos, disponibilidade, pedidos, a própria meta e as próprias emissões",
    "emitir": "Emissões: registrar emissões, gerar bilhetes e alterar as próprias (as que emitiu ou vendeu)",
    "milhas_operar": "Manager: lançar compras e lançamentos, cuidar de pedidos e editar contas e cadastros",
    "emissoes_todas": "Emissões de toda a equipe: ver e alterar as dos colegas e ver os números da agência no Início",
    "custos": "Ver custos, valores pagos, preços de compra e lucro, e usar a Venda de milhas",
    "senhas": "Ver login e senha das contas dos colaboradores e usar o Computador virtual (fica registrado)",
    "configurar": "Configurações: programas e preços, grupos do Telegram, WhatsApp, mensagens, importar planilhas",
    "exportar": "Exportar as listas em planilha (fica registrado quem exportou)",
    "comissoes_equipe": "Comissões, metas e emissões de toda a equipe (os outros veem só as próprias)",
    "comissoes_definir": "Definir o percentual de comissão e a meta de cada pessoa",
    "usuarios": "Gerenciar usuários, ver o registro de acessos e os Relatórios",
}

# O que cada função pode fazer foi decidido pelo dono da agência em 11/12/2026 (ver as notas do projeto):
# só o Administrador configura, vê as emissões e as comissões dos colegas e define percentuais e metas; o Gestor
# altera contas, lançamentos, compras e cadastros, mas emissões só as dele; o Emissor registra emissões e altera
# só as dele, sem ver custos; o Atendente fica só com os Alertas e o CRM.
PAPEIS: dict[str, dict] = {
    "admin": {
        "nome": "Administrador",
        "descricao": "Acesso total: configurações, usuários, relatórios, as emissões e as comissões de toda a equipe, "
                     "percentuais e metas.",
        "permissoes": set(PERMISSOES),
    },
    "gestor": {
        "nome": "Gestor",
        "descricao": "Opera o Manager (contas, lançamentos, compras, pedidos, cadastros), vê custos e lucro, senhas e "
                     "exporta. Emissões, comissão e meta: só as dele. Não muda configurações nem usuários.",
        "permissoes": {"alertas", "milhas_ver", "emitir", "milhas_operar", "custos", "senhas", "exportar"},
    },
    "emissor": {
        "nome": "Emissor",
        "descricao": "Consulta o Manager, registra emissões, gera bilhetes e altera só as emissões dele; vê os logins "
                     "das contas e exporta. Não vê custos nem lucro e não altera contas, lançamentos ou cadastros.",
        "permissoes": {"alertas", "milhas_ver", "emitir", "senhas", "exportar"},
    },
    "atendente": {
        "nome": "Atendente",
        "descricao": "Somente Alertas e CRM: fila de envio, clientes, promoções, propostas e funil.",
        "permissoes": {"alertas"},
    },
}

PAPEL_SEGURO = "atendente"  # papel desconhecido ou vazio: o mínimo de acesso


def papel_de(usuario) -> str:
    papel = getattr(usuario, "papel", None)
    return papel if papel in PAPEIS else PAPEL_SEGURO


def nome_papel(usuario_ou_papel) -> str:
    papel = usuario_ou_papel if isinstance(usuario_ou_papel, str) else papel_de(usuario_ou_papel)
    return PAPEIS.get(papel, PAPEIS[PAPEL_SEGURO])["nome"]


def permissoes_de(usuario) -> set[str]:
    return PAPEIS[papel_de(usuario)]["permissoes"]


def pode(usuario, *permissoes: str) -> bool:
    """Tem todas as permissões pedidas."""
    if usuario is None:
        return False
    dono = permissoes_de(usuario)
    return all(p in dono for p in permissoes)


def pode_algum(usuario, *permissoes: str) -> bool:
    """Tem pelo menos uma das permissões pedidas."""
    if usuario is None:
        return False
    dono = permissoes_de(usuario)
    return any(p in dono for p in permissoes)
