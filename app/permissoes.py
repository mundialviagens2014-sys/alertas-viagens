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
    "robo_milhas": "Configurar o robô de venda de milhas: ligar e pausar, preços e margens, horários, grupos, regras e faixas",
    "exportar": "Exportar as listas em planilha (fica registrado quem exportou)",
    "comissoes_equipe": "Comissões, metas e emissões de toda a equipe (os outros veem só as próprias)",
    "comissoes_definir": "Definir o percentual de comissão e a meta de cada pessoa",
    "usuarios": "Equipe e acessos: criar e alterar usuários e ver o registro de acessos",
    "relatorios": "Relatórios, dados brutos e o resumo da agência na barra da direita (telas largas)",
    "pagamentos_aprovar": "Liberar pagamento de milhas cujo comprovante não bate com o valor e conferir a devolução "
                          "nos ajustes de saldo",
}

# O que cada função pode fazer foi decidido pelo dono da agência (ver as notas do projeto). Em 11/12/2026, à tarde:
# "os gestores têm todas as funções que os adms têm, menos alterar as configurações e poder ver os relatórios e
# essa barra lateral" — o Gestor passou a ver e alterar as emissões e comissões de toda a equipe, definir
# percentuais e metas e cuidar da Equipe (sem mexer em Administradores). O Emissor registra emissões e altera só
# as dele, sem ver custos; o Atendente fica só com os Alertas e o CRM.
# Em 22/12/2026: "os gestores devem poder ter acesso as configurações do robô de milhas" — o robô ganhou a permissão
# própria `robo_milhas` (Administrador e Gestor); o resto das Configurações continua só do Administrador.
PAPEIS: dict[str, dict] = {
    "admin": {
        "nome": "Administrador",
        "descricao": "Acesso total: configurações, usuários, relatórios e o resumo da barra da direita, as emissões e "
                     "as comissões de toda a equipe, percentuais e metas.",
        "permissoes": set(PERMISSOES),
    },
    "gestor": {
        "nome": "Gestor",
        "descricao": "Tudo o que o Administrador faz (emissões e comissões de toda a equipe, metas, Equipe e acessos), "
                     "menos mudar as Configurações (as do robô de venda de milhas ele muda) e ver os Relatórios e o resumo da "
                     "barra da direita. Não cria nem "
                     "altera Administradores e não libera pagamento de milhas com comprovante que não bate.",
        "permissoes": set(PERMISSOES) - {"configurar", "relatorios", "pagamentos_aprovar"},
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
