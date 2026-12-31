"""Registros que não se apagam (decisão do dono em 31/12/2026).

Emissão, conta de programa, colaborador, fornecedor, pedido de emissão, compra externa e negociação de milhas NÃO são
excluídos, por nenhum cargo, nem quando estão cancelados ou vazios: o histórico fica sempre. O que não serve mais é
cancelado ou desativado e continua visível, com o marcador. A disponibilidade de pontos de uma negociação só sai pelo
ajuste dela (com justificativa; pontos já pagos, só com a devolução comprovada e a liberação do Administrador).

As rotas antigas de exclusão continuam existindo só para responder com a explicação (um botão de uma tela aberta
antes da mudança não pode apagar nada).
"""

NAO_EXCLUI = {
    "emissao": "Emissão não se exclui: cancelada, ela continua na lista de emissões com o marcador “cancelada”.",
    "conta": "Conta de programa não se exclui, nem vazia. Para parar de usar, desmarque “Conta ativa”. Pontos de uma "
             "negociação saem pelo ajuste da negociação, com a justificativa.",
    "colaborador": "Colaborador não se exclui. Para parar de usar, desmarque “Colaborador ativo”.",
    "fornecedor": "Fornecedor não se exclui. Para parar de usar, desmarque “Fornecedor ativo”.",
    "pedido": "Pedido de emissão não se exclui: cancele o pedido (ele continua na lista, como cancelado).",
    "negociacao": "Negociação não se exclui: marque como não fechada, com o motivo.",
}
