"""Tabelas do MVO: colaboradores de milhas, contas nos programas, movimentação de pontos e emissões."""
from datetime import date, datetime

from sqlalchemy import (
    LargeBinary,
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .database import Base
from .models import Cliente, agora, novo_token

# ---------------------------------------------------------------- tipos de lançamento
# sinal: +1 entra pontos, -1 sai pontos. "custo_entrada": a entrada traz custo (R$) para o saldo.
TIPOS_LANCAMENTO: dict[str, dict] = {
    "compra": {"nome": "Compra", "sinal": 1, "custo_entrada": True},
    "clube": {"nome": "Clube", "sinal": 1, "custo_entrada": True},
    "transferencia_entrada": {"nome": "Transferência recebida", "sinal": 1, "custo_entrada": True},
    "bonus": {"nome": "Bônus", "sinal": 1, "custo_entrada": False},
    "saldo_inicial": {"nome": "Saldo inicial", "sinal": 1, "custo_entrada": True},
    "ajuste_entrada": {"nome": "Ajuste (entrada)", "sinal": 1, "custo_entrada": False},
    "emissao": {"nome": "Emissão", "sinal": -1},
    "resgate": {"nome": "Resgate", "sinal": -1},
    "transferencia_saida": {"nome": "Transferência enviada", "sinal": -1},
    "expiracao": {"nome": "Expiração", "sinal": -1},
    # sobra baixa demais para emitir, dada como perdida pelo Administrador (Milhas paradas); não é uso
    "baixa_sobra": {"nome": "Baixa de sobra (perda)", "sinal": -1},
    "ajuste_saida": {"nome": "Ajuste (saída)", "sinal": -1},
}
# os que a equipe lança à mão (os outros são criados pelo sistema)
TIPOS_MANUAIS = ["compra", "clube", "bonus", "resgate", "expiracao", "ajuste_entrada", "ajuste_saida",
                 "saldo_inicial"]

METODOS_PAGAMENTO = ["PIX", "PIX/Boleto", "Boleto", "Cartão de crédito", "Cartão de débito", "Transferência",
                     "Dinheiro", "Faturado"]

FORMAS_EMISSAO = {
    "programa_proprio": "Programa próprio (conta de colaborador)",
    "fornecedor": "Fornecedor / balcão (compra externa)",
    "pagante": "Consolidadora / Operadora",   # até 26/12/2026: "Tarifa paga (sem milhas)"
}

# O que o fornecedor é. Os de milhas entram em "Fornecedor / balcão"; consolidadoras e operadoras são os parceiros da
# emissão sem milhas, que pagam comissão à agência. (O cadastro "Consolidadores" é outra coisa: grupos de fidelizados.)
TIPOS_FORNECEDOR = {"milhas": "Fornecedor de milhas", "consolidadora": "Consolidadora", "operadora": "Operadora"}
TIPOS_PARCEIRO = ("consolidadora", "operadora")

# Como a consolidadora ou operadora é paga em cada emissão (26/12/2026). Faturado: a agência deve o total menos a
# comissão, na fatura do parceiro. Nos dois cartões o parceiro recebe o total e deve a comissão à agência.
PAGAMENTOS_PARCEIRO = {
    "faturado": "Faturado (entra na fatura do parceiro)",
    "cartao_agencia": "Cartão de crédito da agência",
    "cartao_cliente": "Cartão de crédito do cliente",
}


class Colaborador(Base):
    """Pessoa que cede as contas de milhas para a agência (no Manager: "fidelizado")."""

    __tablename__ = "colaboradores"

    id: Mapped[int] = mapped_column(primary_key=True)
    nome: Mapped[str] = mapped_column(String(160), index=True)
    cpf: Mapped[str | None] = mapped_column(String(14), index=True)  # só dígitos
    telefone: Mapped[str | None] = mapped_column(String(20))
    email: Mapped[str | None] = mapped_column(String(160))
    pix: Mapped[str | None] = mapped_column(String(160))
    classificacao: Mapped[str | None] = mapped_column(String(60))
    consolidador: Mapped[str | None] = mapped_column(String(120))  # quem indicou / agrupa o colaborador
    observacoes: Mapped[str | None] = mapped_column(Text)
    ativo: Mapped[bool] = mapped_column(Boolean, default=True)
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)
    rg: Mapped[str | None] = mapped_column(String(20))
    data_nascimento: Mapped[date | None] = mapped_column(Date)
    cep: Mapped[str | None] = mapped_column(String(9))
    endereco: Mapped[str | None] = mapped_column(String(200))
    numero: Mapped[str | None] = mapped_column(String(20))
    complemento: Mapped[str | None] = mapped_column(String(80))
    bairro: Mapped[str | None] = mapped_column(String(80))
    cidade: Mapped[str | None] = mapped_column(String(80))
    estado: Mapped[str | None] = mapped_column(String(2))

    contratos: Mapped[list["Contrato"]] = relationship(
        back_populates="colaborador", cascade="all, delete-orphan", order_by="Contrato.data_inicio.desc()"
    )
    contas: Mapped[list["ContaPrograma"]] = relationship(
        back_populates="colaborador", cascade="all, delete-orphan", order_by="ContaPrograma.programa"
    )


class ContaPrograma(Base):
    """Conta de um colaborador em um programa (Smiles, LATAM Pass...). Saldo e custo médio são calculados
    a partir dos lançamentos (ver mvo/contas.py) e ficam guardados aqui para as listas serem rápidas."""

    __tablename__ = "contas_programa"
    __table_args__ = (UniqueConstraint("colaborador_id", "programa", name="uq_conta_colaborador_programa"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    colaborador_id: Mapped[int] = mapped_column(ForeignKey("colaboradores.id", ondelete="CASCADE"), index=True)
    programa: Mapped[str] = mapped_column(String(80), index=True)  # nome do ProgramaMilhas
    numero: Mapped[str | None] = mapped_column(String(40))  # número de fidelidade
    login_cripto: Mapped[str | None] = mapped_column(Text)
    senha_cripto: Mapped[str | None] = mapped_column(Text)
    uso_pessoal: Mapped[bool] = mapped_column(Boolean, default=False)  # conta de uso do próprio colaborador
    pede_facial: Mapped[bool] = mapped_column(Boolean, default=False)  # a emissão pede a facial do titular (aviso)
    saldo_reservado: Mapped[int] = mapped_column(Integer, default=0)  # pontos que o colaborador guardou para si
    observacoes: Mapped[str | None] = mapped_column(Text)
    ativa: Mapped[bool] = mapped_column(Boolean, default=True)
    data_conciliacao: Mapped[date | None] = mapped_column(Date)
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)
    email_programa: Mapped[str | None] = mapped_column(String(160))  # e-mail cadastrado no programa
    codigo_conta: Mapped[str | None] = mapped_column(String(60))
    token_cripto: Mapped[str | None] = mapped_column(Text)  # token para conciliação (com criptografia)
    # computador virtual: a sessão do site do programa (cookies e localStorage, com criptografia) salva por quem
    # entrou, para qualquer pessoa entrar de novo sem o código; e quando foi salva (o prazo de acesso conta daí)
    sessao_cripto: Mapped[str | None] = mapped_column(Text)
    acesso_em: Mapped[datetime | None] = mapped_column(DateTime)
    # calculados
    saldo: Mapped[int] = mapped_column(Integer, default=0)
    saldo_futuro: Mapped[int] = mapped_column(Integer, default=0)  # lançamentos com data de efetivação futura
    custo_total: Mapped[float] = mapped_column(Float, default=0.0)  # R$ que o saldo atual custou
    calculado_em: Mapped[datetime | None] = mapped_column(DateTime)

    colaborador: Mapped[Colaborador] = relationship(back_populates="contas")
    lancamentos: Mapped[list["Lancamento"]] = relationship(
        back_populates="conta", cascade="all, delete-orphan", foreign_keys="Lancamento.conta_id"
    )

    @property
    def custo_medio(self) -> float | None:
        """R$ por milheiro do saldo atual."""
        if self.saldo and self.saldo > 0 and self.custo_total:
            return round(self.custo_total / self.saldo * 1000, 2)
        return None

    @property
    def disponivel(self) -> int:
        """Pontos que a agência pode usar (saldo menos o que o colaborador reservou)."""
        return max((self.saldo or 0) - (self.saldo_reservado or 0), 0)

    @property
    def folga(self) -> int:
        """O disponível sem cortar no zero: fica abaixo de zero quando a conta foi usada além do que tinha."""
        return (self.saldo or 0) - (self.saldo_reservado or 0)

    @property
    def negativa(self) -> int:
        """Quantos pontos a conta está devendo (saldo abaixo de zero); 0 quando não está negativa."""
        return max(-(self.saldo or 0), 0)

    @property
    def tem_credenciais(self) -> bool:
        return bool(self.login_cripto or self.senha_cripto or self.token_cripto)


class Fornecedor(Base):
    """Quem vende pontos ou emissões para a agência (no Manager: "fornecedor de pontos")."""

    __tablename__ = "fornecedores"

    id: Mapped[int] = mapped_column(primary_key=True)
    nome: Mapped[str] = mapped_column(String(160), index=True)
    documento: Mapped[str | None] = mapped_column(String(20))
    telefone: Mapped[str | None] = mapped_column(String(20))
    email: Mapped[str | None] = mapped_column(String(160))
    pix: Mapped[str | None] = mapped_column(String(160))
    dias_pagamento: Mapped[int | None] = mapped_column(Integer)
    observacoes: Mapped[str | None] = mapped_column(Text)
    ativo: Mapped[bool] = mapped_column(Boolean, default=True)
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)
    tipo: Mapped[str | None] = mapped_column(String(15), default="milhas")  # ver TIPOS_FORNECEDOR (vazio = milhas)
    # consolidadora ou operadora: a comissão de costume e o ciclo de fatura (app/mvo/parceiros.py)
    comissao_pct: Mapped[float | None] = mapped_column(Float)
    ciclo_tipo: Mapped[str | None] = mapped_column(String(8))     # "semana" | "mes" | vazio (sem ciclo)
    ciclo_dias: Mapped[str | None] = mapped_column(String(40))    # mes: "15,30"; semana: "4" (0 = segunda)
    ciclo_vence: Mapped[int | None] = mapped_column(Integer)      # dias entre o fechamento e o vencimento
    cep: Mapped[str | None] = mapped_column(String(9))
    endereco: Mapped[str | None] = mapped_column(String(200))
    numero: Mapped[str | None] = mapped_column(String(20))
    complemento: Mapped[str | None] = mapped_column(String(80))
    bairro: Mapped[str | None] = mapped_column(String(80))
    cidade: Mapped[str | None] = mapped_column(String(80))
    estado: Mapped[str | None] = mapped_column(String(2))

    @property
    def tipo_nome(self) -> str:
        return TIPOS_FORNECEDOR.get(self.tipo or "milhas", "Fornecedor de milhas")

    @property
    def e_parceiro(self) -> bool:
        return (self.tipo or "milhas") in TIPOS_PARCEIRO


# Com o que as taxas (embarque e bagagem) de uma emissão por milhas foram pagas
TAXAS_PAGAS_COM = {"cartao": "Cartão da agência", "dono": "Cartão do dono da conta", "cliente": "Cartão do cliente",
                   "outro": "Outro meio"}
CATEGORIA_TAXAS, CATEGORIA_PARCEIROS = "Taxas de embarque", "Parceiros"
CATEGORIAS_CARTAO = [CATEGORIA_TAXAS, CATEGORIA_PARCEIROS, "Compra de milhas", "Equipamentos", "Custos da empresa"]


class Cartao(Base):
    """Um cartão que a agência usa. Só o apelido e os 4 últimos números: nunca o número, a validade ou o código."""

    __tablename__ = "cartoes"

    id: Mapped[int] = mapped_column(primary_key=True)
    nome: Mapped[str] = mapped_column(String(60))
    final: Mapped[str | None] = mapped_column(String(4))
    tipo: Mapped[str] = mapped_column(String(8), default="credito")       # credito | debito
    banco: Mapped[str | None] = mapped_column(String(60))
    fecha_dia: Mapped[int | None] = mapped_column(Integer)                # crédito: dia em que a fatura fecha
    vence_dia: Mapped[int | None] = mapped_column(Integer)                # crédito: dia em que a fatura vence
    ativo: Mapped[bool] = mapped_column(Boolean, default=True)
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)

    @property
    def rotulo(self) -> str:
        return self.nome + (f" · {self.final}" if self.final else "")

    @property
    def credito(self) -> bool:
        return self.tipo != "debito"


class LancamentoCartao(Base):
    """Uma compra no cartão: vinda de uma emissão (taxas ou pagamento ao parceiro), lançada à mão ou lida de um
    arquivo da fatura. As parcelas ficam em ParcelaCartao, cada uma na fatura (vencimento) em que cai."""

    __tablename__ = "cartao_lancamentos"

    id: Mapped[int] = mapped_column(primary_key=True)
    cartao_id: Mapped[int] = mapped_column(ForeignKey("cartoes.id", ondelete="CASCADE"), index=True)
    data: Mapped[date] = mapped_column(Date, index=True)                 # dia da compra
    descricao: Mapped[str] = mapped_column(String(200))
    valor_total: Mapped[float] = mapped_column(Float)
    parcelas: Mapped[int] = mapped_column(Integer, default=1)
    categoria: Mapped[str | None] = mapped_column(String(60))
    origem: Mapped[str] = mapped_column(String(10), default="manual")    # taxas | parceiro | manual | arquivo
    emissao_id: Mapped[int | None] = mapped_column(ForeignKey("emissoes.id", ondelete="CASCADE"), index=True)
    criado_por: Mapped[str | None] = mapped_column(String(120))
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)

    cartao: Mapped[Cartao] = relationship()
    itens: Mapped[list["ParcelaCartao"]] = relationship(back_populates="lancamento", cascade="all, delete-orphan",
                                                        order_by="ParcelaCartao.numero")


class ParcelaCartao(Base):
    __tablename__ = "cartao_parcelas"

    id: Mapped[int] = mapped_column(primary_key=True)
    lancamento_id: Mapped[int] = mapped_column(ForeignKey("cartao_lancamentos.id", ondelete="CASCADE"), index=True)
    cartao_id: Mapped[int] = mapped_column(ForeignKey("cartoes.id", ondelete="CASCADE"), index=True)
    numero: Mapped[int] = mapped_column(Integer, default=1)
    valor: Mapped[float] = mapped_column(Float)
    vencimento: Mapped[date] = mapped_column(Date, index=True)   # a fatura (crédito) ou o fim do mês da compra (débito)

    lancamento: Mapped[LancamentoCartao] = relationship(back_populates="itens")


class FaturaCartaoPaga(Base):
    """A fatura de um cartão (pelo vencimento) que já foi paga."""

    __tablename__ = "cartao_faturas_pagas"
    __table_args__ = (UniqueConstraint("cartao_id", "vencimento", name="uq_cartao_fatura_paga"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    cartao_id: Mapped[int] = mapped_column(ForeignKey("cartoes.id", ondelete="CASCADE"), index=True)
    vencimento: Mapped[date] = mapped_column(Date)
    valor: Mapped[float] = mapped_column(Float)
    pago_em: Mapped[date] = mapped_column(Date)
    pago_por: Mapped[str | None] = mapped_column(String(120))


class ImportacaoCartao(Base):
    """O arquivo da fatura lido e esperando a conferência (Cartões → Importar fatura). Some ao gravar ou cancelar."""

    __tablename__ = "cartao_importacoes"

    id: Mapped[int] = mapped_column(primary_key=True)
    cartao_id: Mapped[int] = mapped_column(ForeignKey("cartoes.id", ondelete="CASCADE"), index=True)
    arquivo_nome: Mapped[str | None] = mapped_column(String(200))
    vencimento: Mapped[date] = mapped_column(Date)             # a fatura que o arquivo mostra
    linhas: Mapped[str] = mapped_column(Text)                  # JSON: data, descricao, valor, parcela, parcelas
    leitura: Mapped[str | None] = mapped_column(String(10))    # planilha | ofx | ia
    criado_por: Mapped[str | None] = mapped_column(String(120))
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)

    cartao: Mapped[Cartao] = relationship()


class Checkin(Base):
    """O que já foi feito no check-in de um voo de uma emissão (ida ou volta). Sem linha = nada feito ainda.
    Bilhete de agência termina em "verificado" (reserva ok e check-in aberto); o de cliente final vai até o fim:
    "feito" (check-in feito) e depois "enviado" (cartão de embarque entregue ao cliente). Ver app/mvo/checkins.py."""

    __tablename__ = "checkins"
    __table_args__ = (UniqueConstraint("emissao_id", "sentido", name="uq_checkin_emissao_sentido"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    emissao_id: Mapped[int] = mapped_column(ForeignKey("emissoes.id", ondelete="CASCADE"), index=True)
    sentido: Mapped[str] = mapped_column(String(5))                 # ida | volta
    # "" (só o robô passou por aqui, ninguém marcou nada) | verificado | feito | enviado | dispensado
    status: Mapped[str] = mapped_column(String(12), index=True, default="")
    # verificação pelo robô de reservas (parte 2): ver ROBO_CHECKIN em app/mvo/checkins.py
    consulta_id: Mapped[int | None] = mapped_column(Integer, index=True)
    robo: Mapped[str | None] = mapped_column(String(15), index=True)
    robo_msg: Mapped[str | None] = mapped_column(String(300))
    robo_em: Mapped[datetime | None] = mapped_column(DateTime)
    observacao: Mapped[str | None] = mapped_column(String(300))
    feito_por: Mapped[str | None] = mapped_column(String(120))      # quem verificou ou fez o check-in
    feito_em: Mapped[datetime | None] = mapped_column(DateTime)
    enviado_por: Mapped[str | None] = mapped_column(String(120))
    enviado_em: Mapped[datetime | None] = mapped_column(DateTime)
    cartao: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)   # o cartão de embarque (PDF ou imagem)
    cartao_mime: Mapped[str | None] = mapped_column(String(40))
    cartao_nome: Mapped[str | None] = mapped_column(String(120))
    tem_cartao: Mapped[bool] = mapped_column(Boolean, default=False)
    atualizado_em: Mapped[datetime] = mapped_column(DateTime, default=agora, onupdate=agora)

    emissao: Mapped["Emissao"] = relationship()


class ReembolsoTaxa(Base):
    """Taxas de uma emissão por milhas pagas no cartão do dono da conta: a agência deve esse valor ao colaborador."""

    __tablename__ = "reembolsos_taxa"

    id: Mapped[int] = mapped_column(primary_key=True)
    emissao_id: Mapped[int] = mapped_column(ForeignKey("emissoes.id", ondelete="CASCADE"), unique=True)
    colaborador_id: Mapped[int | None] = mapped_column(ForeignKey("colaboradores.id", ondelete="SET NULL"), index=True)
    colaborador_nome: Mapped[str | None] = mapped_column(String(160))
    valor: Mapped[float] = mapped_column(Float)
    status: Mapped[str] = mapped_column(String(10), default="pendente")   # pendente | pago
    pago_em: Mapped[date | None] = mapped_column(Date)
    pago_por: Mapped[str | None] = mapped_column(String(120))
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)

    emissao: Mapped["Emissao"] = relationship()


class FaturaParceiro(Base):
    """A fatura de um ciclo de uma consolidadora ou operadora: as emissões faturadas (a pagar) e as comissões das
    emissões no cartão (a receber). O saldo é calculado pelas emissões enquanto ela está aberta; ao pagar, fica gravado."""

    __tablename__ = "faturas_parceiro"

    id: Mapped[int] = mapped_column(primary_key=True)
    fornecedor_id: Mapped[int] = mapped_column(ForeignKey("fornecedores.id", ondelete="CASCADE"), index=True)
    inicio: Mapped[date | None] = mapped_column(Date)
    fechamento: Mapped[date | None] = mapped_column(Date)      # vazio: parceiro sem ciclo cadastrado
    vencimento: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(10), default="aberta")   # aberta | paga
    saldo_pago: Mapped[float | None] = mapped_column(Float)    # negativo: a agência pagou; positivo: recebeu
    pago_em: Mapped[date | None] = mapped_column(Date)
    pago_por: Mapped[str | None] = mapped_column(String(120))
    observacao: Mapped[str | None] = mapped_column(String(300))
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)

    fornecedor: Mapped[Fornecedor] = relationship()


class Emissao(Base):
    __tablename__ = "emissoes"

    id: Mapped[int] = mapped_column(primary_key=True)
    data_emissao: Mapped[datetime] = mapped_column(DateTime, default=agora, index=True)
    forma: Mapped[str] = mapped_column(String(20), default="programa_proprio")  # ver FORMAS_EMISSAO
    conta_id: Mapped[int | None] = mapped_column(ForeignKey("contas_programa.id", ondelete="SET NULL"), index=True)
    fornecedor_id: Mapped[int | None] = mapped_column(ForeignKey("fornecedores.id", ondelete="SET NULL"))
    programa: Mapped[str | None] = mapped_column(String(80))
    companhia: Mapped[str | None] = mapped_column(String(80))
    localizador: Mapped[str | None] = mapped_column(String(30), index=True)
    origem: Mapped[str | None] = mapped_column(String(3))
    destino: Mapped[str | None] = mapped_column(String(3))
    tipo_viagem: Mapped[str | None] = mapped_column(String(12))  # ida, ida_volta
    data_ida: Mapped[date | None] = mapped_column(Date)
    data_volta: Mapped[date | None] = mapped_column(Date)
    hora_ida: Mapped[str | None] = mapped_column(String(5))  # horário do voo de ida (HH:MM)
    hora_volta: Mapped[str | None] = mapped_column(String(5))
    qtd_passageiros: Mapped[int] = mapped_column(Integer, default=1)
    pontos: Mapped[int | None] = mapped_column(Integer)
    preco_venda: Mapped[float | None] = mapped_column(Float)  # valor da passagem cobrado do cliente
    taxa_embarque: Mapped[float | None] = mapped_column(Float)
    taxa_bagagem: Mapped[float | None] = mapped_column(Float)
    outros_custos: Mapped[float | None] = mapped_column(Float)  # ex.: preço pago ao fornecedor/balcão
    # emissão por consolidadora ou operadora: a comissão que o parceiro repassa (é o lucro da emissão)
    comissao_parceiro: Mapped[float | None] = mapped_column(Float)
    comissao_parceiro_pct: Mapped[float | None] = mapped_column(Float)   # % sobre o valor da passagem, sem taxas
    pagamento_parceiro: Mapped[str | None] = mapped_column(String(15))   # ver PAGAMENTOS_PARCEIRO
    cartao_agencia: Mapped[str | None] = mapped_column(String(40))       # qual cartão da agência (nunca o número)
    cartao_parcelas: Mapped[int | None] = mapped_column(Integer)
    fatura_parceiro_id: Mapped[int | None] = mapped_column(ForeignKey("faturas_parceiro.id", ondelete="SET NULL"),
                                                           index=True)
    # cartões (26/12/2026): com o que as taxas da emissão por milhas foram pagas (ver TAXAS_PAGAS_COM) e o cartão da
    # agência usado, nas taxas ou no pagamento ao parceiro (app/mvo/cartoes.py)
    taxas_pagas_com: Mapped[str | None] = mapped_column(String(10))
    taxas_parcelas: Mapped[int | None] = mapped_column(Integer)
    cartao_id: Mapped[int | None] = mapped_column(ForeignKey("cartoes.id", ondelete="SET NULL"), index=True)
    custo_milhas: Mapped[float | None] = mapped_column(Float)  # calculado: custo médio dos pontos usados
    cliente_id: Mapped[int | None] = mapped_column(ForeignKey("clientes.id", ondelete="SET NULL"), index=True)
    cliente_nome: Mapped[str | None] = mapped_column(String(160))
    agencia_id: Mapped[int | None] = mapped_column(Integer, index=True)  # etapa 2: agências parceiras
    # o agente: a pessoa da agência que fez o pedido (o "Requisitante" do Manager). Só existe na venda com agência
    agente: Mapped[str | None] = mapped_column(String(120))
    pedido_id: Mapped[int | None] = mapped_column(Integer, index=True)  # etapa 2: pedidos de emissão
    promocao_id: Mapped[int | None] = mapped_column(ForeignKey("promocoes.id", ondelete="SET NULL"))
    observacao: Mapped[str | None] = mapped_column(Text)
    compra_externa_id: Mapped[int | None] = mapped_column(Integer, index=True)  # compra externa que deu o custo
    observacao_voo: Mapped[str | None] = mapped_column(Text)  # observações da ida e volta (parte 3 do registro)
    status: Mapped[str] = mapped_column(String(15), default="ativa", index=True)  # ativa, cancelada
    usuario: Mapped[str | None] = mapped_column(String(120))  # quem registrou no sistema
    # quem emitiu a passagem; normalmente quem registrou
    emissor_id: Mapped[int | None] = mapped_column(ForeignKey("usuarios.id", ondelete="SET NULL"), index=True)
    emissor_nome: Mapped[str | None] = mapped_column(String(120), index=True)
    # quem vendeu ao cliente (uma ou mais pessoas): é de quem vendeu a comissão, dividida em partes iguais.
    # Vazio = quem emitiu foi quem vendeu
    vendedor_id: Mapped[int | None] = mapped_column(Integer, index=True)
    vendedor_nome: Mapped[str | None] = mapped_column(String(120))  # um ou mais nomes, separados por vírgula
    vendedor_ids: Mapped[str | None] = mapped_column(String(120))  # ids de todos que venderam ("3,5")
    # Financeiro (17/12): até quando o cliente ou a agência paga. Vazio = 1 dia útil depois da emissão
    vencimento_pagamento: Mapped[date | None] = mapped_column(Date)
    metodo_pagamento: Mapped[str | None] = mapped_column(String(30))  # PIX, boleto, cartão...
    conta_recebedora: Mapped[str | None] = mapped_column(String(80))
    taxa_cartao: Mapped[float | None] = mapped_column(Float)  # custo da maquininha/parcelamento
    conexoes: Mapped[int | None] = mapped_column(Integer)
    # check-ins (27/12/2026): vazio = pela venda (sem agência é cliente final); True/False = marcado à mão
    checkin_cliente_final: Mapped[bool | None] = mapped_column(Boolean)
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)
    id_manager: Mapped[int | None] = mapped_column(Integer)  # emissão trazida do Manager (evita duplicar)

    conta: Mapped[ContaPrograma | None] = relationship()
    fornecedor: Mapped[Fornecedor | None] = relationship()
    cliente: Mapped[Cliente | None] = relationship()
    agencia: Mapped["Agencia | None"] = relationship(primaryjoin="foreign(Emissao.agencia_id) == Agencia.id",
                                                     viewonly=True)
    passageiros: Mapped[list["EmissaoPassageiro"]] = relationship(
        back_populates="emissao", cascade="all, delete-orphan", order_by="EmissaoPassageiro.id"
    )

    @property
    def de_agencia(self) -> bool:
        """Vendida para uma agência (B2B) ou franquia (B2F): nela só existe quem emitiu. Sem agência, ou com uma
        "agência" do tipo B2C, é venda para cliente final: tem quem emitiu e quem vendeu."""
        agencia = self.agencia if self.agencia_id else None
        return agencia is not None and (agencia.tipo_negocio or "B2B") != "B2C"

    @property
    def tipo_venda(self) -> str:
        return "Agência" if self.de_agencia else "Cliente final"

    @property
    def vendeu(self) -> str | None:
        """Nome de quem vendeu. Para agência não existe vendedor; para cliente final é o vendedor informado ou,
        sem ele, quem emitiu."""
        if self.de_agencia:
            return None
        return self.vendedor_nome or self.emissor_nome

    @property
    def ids_vendedores(self) -> list[int]:
        ids = [int(p) for p in (self.vendedor_ids or "").split(",") if p.strip().isdigit()]
        return ids or ([self.vendedor_id] if self.vendedor_id else [])

    @property
    def outro_vendedor(self) -> bool:
        """Uma pessoa emitiu e outra vendeu (só existe na venda para cliente final)."""
        return not self.de_agencia and bool(self.vendedor_nome) and self.vendedor_nome != self.emissor_nome

    @property
    def total(self) -> float:
        """Total cobrado do cliente: passagem + taxas."""
        return round(sum(v or 0 for v in (self.preco_venda, self.taxa_embarque, self.taxa_bagagem)), 2)

    @property
    def custo(self) -> float | None:
        """Custo das milhas + outros custos (fornecedor, tarifa paga) + taxa do cartão."""
        if self.custo_milhas is None and self.outros_custos is None and not self.taxa_cartao:
            return None
        return round((self.custo_milhas or 0) + (self.outros_custos or 0) + (self.taxa_cartao or 0), 2)

    @property
    def lucro_pct(self) -> float | None:
        if self.lucro is None or not self.preco_venda:
            return None
        return round(self.lucro / self.preco_venda * 100, 1)

    @property
    def lucro(self) -> float | None:
        """Passagem vendida menos o custo das milhas (as taxas só passam pela agência). Por consolidadora ou
        operadora, o lucro é a comissão que o parceiro repassa (menos a taxa do cartão, se houver); as emissões
        antigas de "tarifa paga", sem comissão lançada, seguem a conta de sempre."""
        if self.forma == "pagante" and self.comissao_parceiro is not None:
            return round(self.comissao_parceiro - (self.taxa_cartao or 0), 2)
        if self.preco_venda is None or self.custo is None:
            return None
        return round(self.preco_venda - self.custo, 2)

    @property
    def rota(self) -> str:
        if not (self.origem or self.destino):
            return ""
        seta = " ⇄ " if self.tipo_viagem == "ida_volta" else " → "
        return f"{self.origem or '?'}{seta}{self.destino or '?'}"


class EmissaoPassageiro(Base):
    __tablename__ = "emissao_passageiros"

    id: Mapped[int] = mapped_column(primary_key=True)
    emissao_id: Mapped[int] = mapped_column(ForeignKey("emissoes.id", ondelete="CASCADE"), index=True)
    nome: Mapped[str] = mapped_column(String(160))
    cpf: Mapped[str | None] = mapped_column(String(14), index=True)

    emissao: Mapped[Emissao] = relationship(back_populates="passageiros")


class Lancamento(Base):
    """Movimento de pontos de uma conta. Entradas (compra, bônus...) têm pontos positivos; saídas, negativos."""

    __tablename__ = "lancamentos"

    id: Mapped[int] = mapped_column(primary_key=True)
    conta_id: Mapped[int] = mapped_column(ForeignKey("contas_programa.id", ondelete="CASCADE"), index=True)
    tipo: Mapped[str] = mapped_column(String(25), index=True)  # ver TIPOS_LANCAMENTO
    pontos: Mapped[int] = mapped_column(Integer)
    # entradas: R$ pago (vira custo do saldo). Saídas: custo apurado pelo sistema (pontos × custo médio)
    valor: Mapped[float | None] = mapped_column(Float)
    data_lancamento: Mapped[datetime] = mapped_column(DateTime, default=agora)
    data_efetivacao: Mapped[date] = mapped_column(Date, default=date.today, index=True)
    fornecedor_id: Mapped[int | None] = mapped_column(ForeignKey("fornecedores.id", ondelete="SET NULL"))
    emissao_id: Mapped[int | None] = mapped_column(ForeignKey("emissoes.id", ondelete="SET NULL"), index=True)
    par_id: Mapped[int | None] = mapped_column(Integer, index=True)  # transferência: o lançamento da outra conta
    # transferência recebida: R$ pago para transferir (taxa do programa). Soma-se ao custo que veio da origem
    taxa: Mapped[float | None] = mapped_column(Float)
    id_manager: Mapped[int | None] = mapped_column(Integer, index=True)  # lançamento trazido do Manager (histórico)
    observacao: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(15), default="ativo", index=True)  # ativo, cancelado
    usuario: Mapped[str | None] = mapped_column(String(120))
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)

    conta: Mapped[ContaPrograma] = relationship(back_populates="lancamentos", foreign_keys=[conta_id])
    fornecedor: Mapped[Fornecedor | None] = relationship()
    emissao: Mapped[Emissao | None] = relationship()

    @property
    def nome_tipo(self) -> str:
        return TIPOS_LANCAMENTO.get(self.tipo, {}).get("nome", self.tipo)

    @property
    def entrada(self) -> bool:
        return self.pontos > 0

    @property
    def preco_milheiro(self) -> float | None:
        if self.valor is None or not self.pontos:
            return None
        return round(abs(self.valor) / abs(self.pontos) * 1000, 2)

    @property
    def futuro(self) -> bool:
        return self.data_efetivacao > date.today()


class RegistroAcesso(Base):
    """Registro de ações sensíveis (ver senha, alterar conta, excluir...). No Manager: "log de programa"."""

    __tablename__ = "registro_acessos"

    id: Mapped[int] = mapped_column(primary_key=True)
    usuario_id: Mapped[int | None] = mapped_column(Integer, index=True)
    usuario_nome: Mapped[str | None] = mapped_column(String(120))
    acao: Mapped[str] = mapped_column(String(40), index=True)
    alvo: Mapped[str | None] = mapped_column(String(80), index=True)  # ex.: conta:12
    detalhe: Mapped[str | None] = mapped_column(Text)
    ip: Mapped[str | None] = mapped_column(String(64))
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora, index=True)


# ---------------------------------------------------------------- configuração (como no menu "Programa" do Manager)

CORES = {
    "azul": "#1b468f", "verde": "#168a4a", "laranja": "#d4621c", "vermelho": "#b42318", "roxo": "#6b3fa0",
    "amarelo": "#a35a00", "rosa": "#c2185b", "cinza": "#5a6782",
}
TIPOS_NEGOCIO = {"B2B": "B2B · agências", "B2C": "B2C · cliente final", "B2F": "B2F · franquias"}


class Classificacao(Base):
    __tablename__ = "classificacoes"

    id: Mapped[int] = mapped_column(primary_key=True)
    nome: Mapped[str] = mapped_column(String(60), unique=True)
    cor: Mapped[str | None] = mapped_column(String(20), default="azul")
    ativo: Mapped[bool] = mapped_column(Boolean, default=True)
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)


class Consolidador(Base):
    """Grupo de fidelizados (quem indica ou reúne colaboradores)."""

    __tablename__ = "consolidadores"

    id: Mapped[int] = mapped_column(primary_key=True)
    nome: Mapped[str] = mapped_column(String(120), unique=True)
    ativo: Mapped[bool] = mapped_column(Boolean, default=True)
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)


class GrupoProduto(Base):
    __tablename__ = "grupos_produto"

    id: Mapped[int] = mapped_column(primary_key=True)
    nome: Mapped[str] = mapped_column(String(80))
    requer_aerea: Mapped[bool] = mapped_column(Boolean, default=False)
    tipo: Mapped[str | None] = mapped_column(String(20), default="PROGRAMA")
    ativo: Mapped[bool] = mapped_column(Boolean, default=True)
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)


class Franquia(Base):
    __tablename__ = "franquias"

    id: Mapped[int] = mapped_column(primary_key=True)
    nome: Mapped[str] = mapped_column(String(160), index=True)
    razao_social: Mapped[str | None] = mapped_column(String(200))
    documento: Mapped[str | None] = mapped_column(String(20))
    responsavel: Mapped[str | None] = mapped_column(String(120))
    telefone: Mapped[str | None] = mapped_column(String(20))
    email: Mapped[str | None] = mapped_column(String(160))
    cidade: Mapped[str | None] = mapped_column(String(80))
    estado: Mapped[str | None] = mapped_column(String(2))
    observacoes: Mapped[str | None] = mapped_column(Text)
    ativo: Mapped[bool] = mapped_column(Boolean, default=True)
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)


class Agencia(Base):
    """Agência parceira que compra emissões (B2B) ou franquia (B2F)."""

    __tablename__ = "agencias"

    id: Mapped[int] = mapped_column(primary_key=True)
    nome: Mapped[str] = mapped_column(String(160), index=True)
    razao_social: Mapped[str | None] = mapped_column(String(200))
    consolidadora: Mapped[bool] = mapped_column(Boolean, default=False)
    documento: Mapped[str | None] = mapped_column(String(20), index=True)
    data_fundacao: Mapped[date | None] = mapped_column(Date)
    cep: Mapped[str | None] = mapped_column(String(9))
    endereco: Mapped[str | None] = mapped_column(String(200))
    numero: Mapped[str | None] = mapped_column(String(20))
    complemento: Mapped[str | None] = mapped_column(String(80))
    bairro: Mapped[str | None] = mapped_column(String(80))
    cidade: Mapped[str | None] = mapped_column(String(80))
    estado: Mapped[str | None] = mapped_column(String(2))
    telefone: Mapped[str | None] = mapped_column(String(20))
    telefone2: Mapped[str | None] = mapped_column(String(20))
    email_comercial: Mapped[str | None] = mapped_column(String(160))
    email_financeiro: Mapped[str | None] = mapped_column(String(160))
    site: Mapped[str | None] = mapped_column(String(160))
    porte: Mapped[str | None] = mapped_column(String(40))
    perfil: Mapped[str | None] = mapped_column(String(60))
    tipo_negocio: Mapped[str | None] = mapped_column(String(3), default="B2B")
    limite_consultas: Mapped[int | None] = mapped_column(Integer)
    atividades: Mapped[str | None] = mapped_column(Text)
    observacoes: Mapped[str | None] = mapped_column(Text)
    franquia_id: Mapped[int | None] = mapped_column(ForeignKey("franquias.id", ondelete="SET NULL"), index=True)
    ativo: Mapped[bool] = mapped_column(Boolean, default=True)
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)

    franquia: Mapped[Franquia | None] = relationship()


class PrecoPrograma(Base):
    """Lista de preços: R$ por milheiro por programa e tipo de negócio, geral ou de uma agência."""

    __tablename__ = "precos_programa"

    id: Mapped[int] = mapped_column(primary_key=True)
    programa: Mapped[str] = mapped_column(String(80), index=True)
    agencia_id: Mapped[int | None] = mapped_column(ForeignKey("agencias.id", ondelete="CASCADE"), index=True)
    tipo_negocio: Mapped[str] = mapped_column(String(3), default="B2B")
    limite_pontos: Mapped[int | None] = mapped_column(Integer, default=0)  # 0 = sem limite
    preco_venda: Mapped[float | None] = mapped_column(Float)
    preco_compra: Mapped[float | None] = mapped_column(Float)
    ativo: Mapped[bool] = mapped_column(Boolean, default=True)
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)

    agencia: Mapped[Agencia | None] = relationship()


class Markup(Base):
    """Acréscimo sobre o preço: por programa ou por companhia aérea (tarifa paga), geral ou de uma agência."""

    __tablename__ = "markups"

    id: Mapped[int] = mapped_column(primary_key=True)
    alvo: Mapped[str] = mapped_column(String(12), default="programa")  # programa, companhia
    nome: Mapped[str] = mapped_column(String(80))  # programa ou companhia
    agencia_id: Mapped[int | None] = mapped_column(ForeignKey("agencias.id", ondelete="CASCADE"), index=True)
    taxa_pct: Mapped[float | None] = mapped_column(Float)
    valor: Mapped[float | None] = mapped_column(Float)
    ativo: Mapped[bool] = mapped_column(Boolean, default=True)
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)

    agencia: Mapped[Agencia | None] = relationship()


# ---------------------------------------------------------------- cadastros e movimentação


class Contrato(Base):
    """Contrato com o fidelizado (ex.: tipo DIAMANTE, valor de resgate, vencimento)."""

    __tablename__ = "contratos"

    id: Mapped[int] = mapped_column(primary_key=True)
    colaborador_id: Mapped[int] = mapped_column(ForeignKey("colaboradores.id", ondelete="CASCADE"), index=True)
    programa: Mapped[str | None] = mapped_column(String(80))
    tipo: Mapped[str | None] = mapped_column(String(60))
    status: Mapped[str] = mapped_column(String(15), default="ativo")  # ativo, encerrado, cancelado
    data_inicio: Mapped[date | None] = mapped_column(Date)
    data_vencimento: Mapped[date | None] = mapped_column(Date)
    valor_resgate: Mapped[float | None] = mapped_column(Float)
    id_manager: Mapped[int | None] = mapped_column(Integer)  # contrato trazido do Manager
    observacoes: Mapped[str | None] = mapped_column(Text)
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)

    colaborador: Mapped[Colaborador] = relationship(back_populates="contratos")

    @property
    def vencido(self) -> bool:
        return bool(self.data_vencimento and self.data_vencimento < date.today())

    @property
    def vence_logo(self) -> bool:
        return bool(self.data_vencimento and 0 <= (self.data_vencimento - date.today()).days <= 30)


STATUS_CONTRATO = {"ativo": "Ativo", "encerrado": "Encerrado", "cancelado": "Cancelado"}
STATUS_COMPRA = {"pendente": "Pendente", "paga": "Paga", "recebida": "Pontos recebidos", "cancelada": "Cancelada"}


class CompraExterna(Base):
    """Compra de pontos fora (fornecedor, balcão, banco). Ao receber, vira compra na conta de destino."""

    __tablename__ = "compras_externas"

    id: Mapped[int] = mapped_column(primary_key=True)
    data_compra: Mapped[date] = mapped_column(Date, default=date.today, index=True)
    fornecedor_id: Mapped[int | None] = mapped_column(ForeignKey("fornecedores.id", ondelete="SET NULL"), index=True)
    programa: Mapped[str | None] = mapped_column(String(80))
    pontos: Mapped[int | None] = mapped_column(Integer)
    valor: Mapped[float | None] = mapped_column(Float)
    forma_pagamento: Mapped[str | None] = mapped_column(String(30))
    vencimento: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(15), default="pendente", index=True)
    conta_id: Mapped[int | None] = mapped_column(ForeignKey("contas_programa.id", ondelete="SET NULL"))
    lancamento_id: Mapped[int | None] = mapped_column(Integer)
    id_manager: Mapped[int | None] = mapped_column(Integer)  # compra trazida do Manager
    observacao: Mapped[str | None] = mapped_column(Text)
    usuario: Mapped[str | None] = mapped_column(String(120))
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)

    fornecedor: Mapped[Fornecedor | None] = relationship()
    conta: Mapped[ContaPrograma | None] = relationship()

    @property
    def preco_milheiro(self) -> float | None:
        if not self.valor or not self.pontos:
            return None
        return round(self.valor / self.pontos * 1000, 2)


STATUS_PEDIDO = {"aguardando": "Aguardando", "emitido": "Emitido", "cancelado": "Cancelado"}
TIPOS_PEDIDO = {"simples": "Simples (só ida)", "ida_volta": "Ida e volta", "multitrecho": "Multitrecho"}


class PedidoEmissao(Base):
    """Pedido de emissão de uma agência ou cliente, aguardando alguém emitir."""

    __tablename__ = "pedidos_emissao"

    id: Mapped[int] = mapped_column(primary_key=True)
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora, index=True)
    status: Mapped[str] = mapped_column(String(15), default="aguardando", index=True)
    requisitante_nome: Mapped[str | None] = mapped_column(String(160))
    agencia_id: Mapped[int | None] = mapped_column(ForeignKey("agencias.id", ondelete="SET NULL"), index=True)
    cliente_id: Mapped[int | None] = mapped_column(ForeignKey("clientes.id", ondelete="SET NULL"), index=True)
    contato: Mapped[str | None] = mapped_column(String(160))
    tipo_emissao: Mapped[str | None] = mapped_column(String(20), default="simples")
    programa: Mapped[str | None] = mapped_column(String(80))
    companhia: Mapped[str | None] = mapped_column(String(80))
    origem: Mapped[str | None] = mapped_column(String(3))
    destino: Mapped[str | None] = mapped_column(String(3))
    data_ida: Mapped[date | None] = mapped_column(Date)
    data_volta: Mapped[date | None] = mapped_column(Date)
    qtd_passageiros: Mapped[int | None] = mapped_column(Integer, default=1)
    passageiros: Mapped[str | None] = mapped_column(Text)  # nomes e CPFs, um por linha
    observacoes: Mapped[str | None] = mapped_column(Text)
    preco_combinado: Mapped[float | None] = mapped_column(Float)
    id_manager: Mapped[int | None] = mapped_column(Integer)  # pedido trazido do Manager
    portal_conta_id: Mapped[int | None] = mapped_column(Integer, index=True)  # pedido feito no Portal das agências
    emissao_id: Mapped[int | None] = mapped_column(Integer)
    usuario: Mapped[str | None] = mapped_column(String(120))
    atendido_por: Mapped[str | None] = mapped_column(String(120))
    atendido_em: Mapped[datetime | None] = mapped_column(DateTime)

    agencia: Mapped[Agencia | None] = relationship()
    cliente: Mapped[Cliente | None] = relationship()

    @property
    def nome_requisitante(self) -> str:
        if self.agencia:
            return self.agencia.nome + (f" · {self.requisitante_nome}" if self.requisitante_nome else "")
        if self.cliente:
            return self.cliente.nome
        return self.requisitante_nome or "—"

    def minutos_aberto(self, agora_: datetime | None = None) -> int:
        fim = self.atendido_em or agora_ or datetime.now()
        return max(int((fim - self.criado_em).total_seconds() // 60), 0)

    def tempo_aberto(self, agora_: datetime | None = None, curto: bool = False) -> str:
        """Quanto tempo o pedido esperou (até ser atendido ou até agora): "5 horas e 20 minutos" ou "5h 20min"."""
        dias, resto = divmod(self.minutos_aberto(agora_), 24 * 60)
        horas, mins = divmod(resto, 60)
        partes = []
        if curto:
            partes = [f"{dias}d" if dias else "", f"{horas}h" if horas else "", f"{mins}min" if mins and not dias else ""]
            return " ".join(p for p in partes if p) or "agora"
        if dias:
            partes.append(f"{dias} dia{'s' if dias > 1 else ''}")
        if horas:
            partes.append(f"{horas} hora{'s' if horas > 1 else ''}")
        if not dias and mins:
            partes.append(f"{mins} minuto{'s' if mins > 1 else ''}")
        return " e ".join(partes) or "agora"


# ---------------------------------------------------------------- bilhetes: consulta da reserva pelo robô

COMPANHIAS_BILHETE: dict[str, str] = {"LA": "LATAM", "G3": "GOL", "AD": "Azul"}
# bilhete pelo print: qualquer companhia (o robô só consulta as três acima)
OUTRAS_COMPANHIAS: dict[str, str] = {
    "AV": "Avianca", "CM": "Copa Airlines", "AR": "Aerolíneas Argentinas", "H2": "Sky Airline", "JA": "JetSMART",
    "TP": "TAP Air Portugal", "AA": "American Airlines", "UA": "United Airlines", "DL": "Delta", "AF": "Air France",
    "KL": "KLM", "IB": "Iberia", "UX": "Air Europa", "LH": "Lufthansa", "EK": "Emirates", "QR": "Qatar Airways",
    "TK": "Turkish Airlines", "ET": "Ethiopian", "AC": "Air Canada", "BA": "British Airways", "AM": "Aeroméxico",
    "2Z": "Voepass", "LX": "Swiss", "AZ": "ITA Airways", "VS": "Virgin Atlantic", "B6": "JetBlue", "NK": "Spirit",
    "Y4": "Volaris", "P5": "Wingo", "XL": "LATAM Equador", "4M": "LATAM Argentina", "JJ": "LATAM", "LP": "LATAM Peru"}
SITUACOES_CONSULTA: dict[str, str] = {
    "pendente": "Na fila do robô",
    "lendo": "Robô consultando",
    "pronta": "Reserva lida",
    "nao_encontrada": "Reserva não encontrada",
    "ajuda": "Precisa de uma pessoa",
    "erro": "Não deu certo",
}


class ConsultaReserva(Base):
    """Pedido de consulta de reserva no site da companhia, feito no MVO e atendido pelo robô de reservas (que roda
    num computador da agência). Quando o robô devolve os dados, o MVO gera o bilhete para o cliente."""

    __tablename__ = "consultas_reserva"

    id: Mapped[int] = mapped_column(primary_key=True)
    localizador: Mapped[str] = mapped_column(String(10), index=True)
    companhia: Mapped[str] = mapped_column(String(2))  # LA, G3, AD
    sobrenome: Mapped[str] = mapped_column(String(80))
    origem: Mapped[str | None] = mapped_column(String(3))
    status: Mapped[str] = mapped_column(String(15), default="pendente", index=True)  # ver SITUACOES_CONSULTA
    dados: Mapped[str | None] = mapped_column(Text)   # JSON da reserva lida (trechos, voos, passageiros, bagagem)
    mensagem: Mapped[str | None] = mapped_column(Text)   # o que o robô disse quando não conseguiu
    tentativas: Mapped[int] = mapped_column(Integer, default=0)
    emissao_id: Mapped[int | None] = mapped_column(ForeignKey("emissoes.id", ondelete="SET NULL"), index=True)
    pedido_por: Mapped[str | None] = mapped_column(String(120))
    pedido_por_id: Mapped[int | None] = mapped_column(Integer)
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora, index=True)
    iniciado_em: Mapped[datetime | None] = mapped_column(DateTime)
    concluido_em: Mapped[datetime | None] = mapped_column(DateTime)

    emissao: Mapped["Emissao | None"] = relationship()

    @property
    def nome_companhia(self) -> str:
        return COMPANHIAS_BILHETE.get(self.companhia) or OUTRAS_COMPANHIAS.get(self.companhia, self.companhia)

    @property
    def nome_status(self) -> str:
        return SITUACOES_CONSULTA.get(self.status, self.status)


# ---------------------------------------------------------------- robô de venda de milhas (Telegram)

SITUACOES_INTERESSADO = {"novo": "Novo", "atendido": "Atendido", "emitido": "Emitido", "descartado": "Descartado"}


class GrupoCompradores(Base):
    """Grupo do Telegram onde há compradores de milhas: o robô lê os pedidos ("compro Smiles") e responde com o preço."""

    __tablename__ = "grupos_compradores"

    id: Mapped[int] = mapped_column(primary_key=True)
    identificador: Mapped[str] = mapped_column(String(120), unique=True)  # @grupo ou -100...
    nome: Mapped[str | None] = mapped_column(String(200))
    ativo: Mapped[bool] = mapped_column(Boolean, default=True)
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)
    ultima_leitura: Mapped[datetime | None] = mapped_column(DateTime)
    ultimo_erro: Mapped[str | None] = mapped_column(String(300))
    # o endereço do grupo no Telegram (tipo:id:hash), guardado na 1ª leitura: as rodadas de 30 em 30 segundos não
    # precisam carregar a lista inteira de conversas da conta para achar o grupo
    peer: Mapped[str | None] = mapped_column(String(80))
    conta: Mapped[int] = mapped_column(Integer, default=1)  # a conta do Telegram que lê e responde o grupo (1 ou 2)
    lidas_ultima: Mapped[int | None] = mapped_column(Integer)  # mensagens novas na última leitura
    pedidos_ultima: Mapped[int | None] = mapped_column(Integer)  # pedidos de compra encontrados na última leitura
    # precificação deste grupo: alguns só aceitam valores de R$ 0,25 em R$ 0,25 (o bot do grupo apaga o resto)
    ajuste_preco: Mapped[float | None] = mapped_column(Float)  # R$ somados ao preço neste grupo (pode ser negativo)
    passo_preco: Mapped[float | None] = mapped_column(Float)  # o preço vira múltiplo disto (ex.: 0,25)
    arredondar: Mapped[str | None] = mapped_column(String(8))  # cima (padrão), baixo, proximo
    # o valor que o comprador oferece: alguns grupos proíbem responder abaixo dele. Vazio ("geral"): segue a opção
    # geral "Nunca responder abaixo do valor do comprador"; "sempre": regra do grupo; "livre": pode responder abaixo
    oferta_minima: Mapped[str | None] = mapped_column(String(8))
    # alguns grupos pedem que, depois de emitir, o pedido do comprador seja respondido ("Emitido para @fulano")
    avisar_emissao: Mapped[bool] = mapped_column(Boolean, default=False)
    mensagem_emissao: Mapped[str | None] = mapped_column(String(300))  # vazio: "Emitido para {comprador}"


class BloqueioVendaMilhas(Base):
    """Pessoa que o robô de venda de milhas ignora (14/12): não responde os pedidos dela nos grupos e não cria
    "Querem comprar" com o que ela escreve. Não bloqueia no Telegram. Vale pelo id do Telegram ou pelo @usuário."""

    __tablename__ = "bloqueios_venda_milhas"

    id: Mapped[int] = mapped_column(primary_key=True)
    autor_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    usuario: Mapped[str | None] = mapped_column(String(80), index=True)   # sem @, minúsculo
    nome: Mapped[str | None] = mapped_column(String(160))
    motivo: Mapped[str | None] = mapped_column(String(200))
    por: Mapped[str | None] = mapped_column(String(120))
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)


class RespostaVendaMilhas(Base):
    """Cada pedido de compra que o robô viu num grupo: o que a pessoa escreveu e o que o robô fez (respondeu com o
    preço ou pulou, e por quê)."""

    __tablename__ = "respostas_venda_milhas"

    id: Mapped[int] = mapped_column(primary_key=True)
    grupo_id: Mapped[int | None] = mapped_column(ForeignKey("grupos_compradores.id", ondelete="SET NULL"), index=True)
    grupo_nome: Mapped[str | None] = mapped_column(String(200))
    mensagem_id: Mapped[int | None] = mapped_column(Integer)  # a mensagem do comprador no grupo
    autor_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    autor_nome: Mapped[str | None] = mapped_column(String(160))
    autor_usuario: Mapped[str | None] = mapped_column(String(80))
    texto: Mapped[str | None] = mapped_column(Text)
    programas: Mapped[str | None] = mapped_column(String(300))
    quantidade: Mapped[int | None] = mapped_column(BigInteger)  # milhas pedidas ("258K" → 258.000)
    cpfs: Mapped[int | None] = mapped_column(Integer)  # quantos CPFs (passageiros) o comprador vai emitir
    oferta: Mapped[float | None] = mapped_column(Float)  # quanto o comprador disse que paga o milheiro (R$)
    resposta: Mapped[str | None] = mapped_column(Text)
    resposta_id: Mapped[int | None] = mapped_column(Integer, index=True)  # a mensagem do robô no grupo
    situacao: Mapped[str] = mapped_column(String(12), default="enviada", index=True)  # enviada, pulada, falhou
    motivo: Mapped[str | None] = mapped_column(String(200))
    link: Mapped[str | None] = mapped_column(String(300))
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora, index=True)

    grupo: Mapped[GrupoCompradores | None] = relationship()


class InteressadoMilhas(Base):
    """Alguém que quer comprar: respondeu à mensagem do robô no grupo ou escreveu no privado da conta da agência."""

    __tablename__ = "interessados_milhas"

    id: Mapped[int] = mapped_column(primary_key=True)
    origem: Mapped[str] = mapped_column(String(10), default="grupo")  # grupo, privado
    grupo_id: Mapped[int | None] = mapped_column(ForeignKey("grupos_compradores.id", ondelete="SET NULL"), index=True)
    grupo_nome: Mapped[str | None] = mapped_column(String(200))
    autor_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    autor_nome: Mapped[str | None] = mapped_column(String(160))
    autor_usuario: Mapped[str | None] = mapped_column(String(80))
    texto: Mapped[str | None] = mapped_column(Text)
    programas: Mapped[str | None] = mapped_column(String(300))
    link: Mapped[str | None] = mapped_column(String(300))
    situacao: Mapped[str] = mapped_column(String(12), default="novo", index=True)
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora, index=True)
    atualizado_em: Mapped[datetime | None] = mapped_column(DateTime)
    atendido_por: Mapped[str | None] = mapped_column(String(120))

    @property
    def nome_situacao(self) -> str:
        return SITUACOES_INTERESSADO.get(self.situacao, self.situacao)

    @property
    def link_conversa(self) -> str | None:
        """Abrir a conversa com a pessoa no Telegram (quando ela tem @)."""
        return f"https://t.me/{self.autor_usuario}" if self.autor_usuario else None


class RegraVendaMilhas(Base):
    """Personalização de quando o robô responde, pelo que o pedido diz. Ex.: Azul só com "azul viagens"; LATAM só
    até 2 CPFs; Azul com "liminar" não responde; Smiles com "azul viagens"... Regras "responde" de um programa fazem
    o robô responder só os pedidos que batem com alguma delas (e podem ter um preço próprio); "não responde" vale
    antes de tudo."""

    __tablename__ = "regras_venda_milhas"

    id: Mapped[int] = mapped_column(primary_key=True)
    programa: Mapped[str] = mapped_column(String(80))
    grupo_id: Mapped[int | None] = mapped_column(ForeignKey("grupos_compradores.id", ondelete="CASCADE"))  # vazio: todos
    tem: Mapped[str | None] = mapped_column(String(300))  # palavras (separadas por vírgula): basta uma aparecer
    nao_tem: Mapped[str | None] = mapped_column(String(300))  # palavras que não podem aparecer
    cpfs_min: Mapped[int | None] = mapped_column(Integer)
    cpfs_max: Mapped[int | None] = mapped_column(Integer)
    milhas_min: Mapped[int | None] = mapped_column(Integer)
    milhas_max: Mapped[int | None] = mapped_column(Integer)
    acao: Mapped[str] = mapped_column(String(12), default="responde")  # responde, nao_responde
    preco: Mapped[float | None] = mapped_column(Float)  # responde com este preço (vazio: o da tabela)
    ativa: Mapped[bool] = mapped_column(Boolean, default=True)
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)

    grupo: Mapped[GrupoCompradores | None] = relationship()


class CompradorMilhas(Base):
    """Uma pessoa do Telegram que pediu milhas, recebeu o preço ou chamou a agência: a conversa com ela fica no MVO
    (Venda de milhas → Conversas), para responder dali."""

    __tablename__ = "compradores_milhas"

    id: Mapped[int] = mapped_column(primary_key=True)
    autor_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True)  # o id da pessoa no Telegram
    nome: Mapped[str | None] = mapped_column(String(160))
    usuario: Mapped[str | None] = mapped_column(String(80))
    access_hash: Mapped[int | None] = mapped_column(BigInteger)  # para mandar mensagem no privado dela (pela conta)
    conta: Mapped[int] = mapped_column(Integer, default=1)  # a conta do Telegram com que ela falou por último
    grupo_id: Mapped[int | None] = mapped_column(ForeignKey("grupos_compradores.id", ondelete="SET NULL"))
    grupo_nome: Mapped[str | None] = mapped_column(String(200))  # o último grupo onde ela pediu
    conversa: Mapped[bool] = mapped_column(Boolean, default=False, index=True)  # respondeu ou chamou: quer comprar
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)
    ultima_mensagem_em: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    lido_ate: Mapped[int] = mapped_column(Integer, default=0)  # a última mensagem dela que alguém viu no MVO

    mensagens: Mapped[list["MensagemCompradorMilhas"]] = relationship(
        back_populates="comprador", cascade="all, delete-orphan", order_by="MensagemCompradorMilhas.id")

    @property
    def link_telegram(self) -> str | None:
        return f"https://t.me/{self.usuario}" if self.usuario else None


class MensagemCompradorMilhas(Base):
    """Uma mensagem da conversa com o comprador: dele (no grupo ou no privado), do robô (o preço) ou da agência
    (mandada pelo MVO, que o robô envia, ou pelo celular)."""

    __tablename__ = "mensagens_compradores_milhas"

    id: Mapped[int] = mapped_column(primary_key=True)
    comprador_id: Mapped[int] = mapped_column(ForeignKey("compradores_milhas.id", ondelete="CASCADE"), index=True)
    de: Mapped[str] = mapped_column(String(10))  # comprador, robo, agencia
    onde: Mapped[str] = mapped_column(String(10), default="privado")  # privado, grupo
    grupo_id: Mapped[int | None] = mapped_column(ForeignKey("grupos_compradores.id", ondelete="SET NULL"))
    grupo_nome: Mapped[str | None] = mapped_column(String(200))
    telegram_id: Mapped[int | None] = mapped_column(Integer, index=True)  # a mensagem no Telegram (no grupo ou no privado)
    responde_a: Mapped[int | None] = mapped_column(Integer)  # no grupo: a mensagem do comprador que ela responde
    texto: Mapped[str] = mapped_column(Text, default="")
    situacao: Mapped[str] = mapped_column(String(10), default="recebida")  # recebida, pendente, enviada, falhou
    erro: Mapped[str | None] = mapped_column(String(300))
    enviado_por: Mapped[str | None] = mapped_column(String(120))  # quem escreveu no MVO ("pelo celular" se não foi)
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora, index=True)

    comprador: Mapped[CompradorMilhas] = relationship(back_populates="mensagens")


class AparelhoAviso(Base):
    """Celular ou computador que recebe os avisos de quem quer comprar milhas mesmo com o MVO fechado (Web Push).
    O endereço e as chaves vêm do navegador do aparelho; quem entrega é o serviço de notificações dele (Google,
    Apple, Mozilla, Microsoft), sem custo."""

    __tablename__ = "aparelhos_aviso"

    id: Mapped[int] = mapped_column(primary_key=True)
    usuario_id: Mapped[int] = mapped_column(ForeignKey("usuarios.id", ondelete="CASCADE"), index=True)
    chave: Mapped[str] = mapped_column(String(64), unique=True, index=True)  # sha256 do endereço
    endpoint: Mapped[str] = mapped_column(Text)
    p256dh: Mapped[str] = mapped_column(String(200))
    auth: Mapped[str] = mapped_column(String(64))
    nome: Mapped[str | None] = mapped_column(String(80))  # "Android · app", "Windows · Chrome"
    ativo: Mapped[bool] = mapped_column(Boolean, default=True)  # avisos desligados neste aparelho
    pedidos: Mapped[bool] = mapped_column(Boolean, default=False)  # avisar também os pedidos respondidos pelo robô
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)
    atualizado_em: Mapped[datetime | None] = mapped_column(DateTime)
    ultimo_envio: Mapped[datetime | None] = mapped_column(DateTime)
    ultimo_erro: Mapped[str | None] = mapped_column(String(300))
    falhas: Mapped[int] = mapped_column(Integer, default=0)


# ---------------------------------------------------------------- cobranças (o que os clientes e as agências devem)

TIPOS_COBRANCA = {"agencia": "Agência", "cliente": "Cliente final", "avulsa": "Valor avulso"}
STATUS_COBRANCA = {"aberta": "Em aberto", "paga": "Paga", "cancelada": "Cancelada"}
FORMAS_RECEBIMENTO = ["PIX", "Boleto", "Cartão de crédito", "Cartão de débito", "Transferência", "Dinheiro"]


class Cobranca(Base):
    """Cobrança de pagamento: o que uma agência ou um cliente final deve (emissões ou um valor avulso).

    Quem paga abre pelo link /cobranca/<token> (sem login): vê o valor, o que está sendo cobrado e como pagar
    (PIX com QR Code e copia-e-cola, boleto e cartão quando a agência informar). Não há serviço de pagamento
    ligado: a agência marca como paga quando o dinheiro cai."""

    __tablename__ = "cobrancas"

    id: Mapped[int] = mapped_column(primary_key=True)
    token: Mapped[str] = mapped_column(String(40), unique=True, default=novo_token)
    tipo: Mapped[str] = mapped_column(String(10), default="avulsa", index=True)  # ver TIPOS_COBRANCA
    agencia_id: Mapped[int | None] = mapped_column(ForeignKey("agencias.id", ondelete="SET NULL"), index=True)
    cliente_id: Mapped[int | None] = mapped_column(ForeignKey("clientes.id", ondelete="SET NULL"), index=True)
    devedor_nome: Mapped[str] = mapped_column(String(160), default="")  # quem paga (fica gravado)
    devedor_telefone: Mapped[str | None] = mapped_column(String(30))  # para mandar o link pelo WhatsApp
    descricao: Mapped[str | None] = mapped_column(Text)  # aparece na página de quem paga
    valor: Mapped[float] = mapped_column(Float, default=0.0)
    vencimento: Mapped[date | None] = mapped_column(Date, index=True)
    status: Mapped[str] = mapped_column(String(10), default="aberta", index=True)  # ver STATUS_COBRANCA
    recebedor: Mapped[str | None] = mapped_column(String(80))  # conta de recebimento escolhida (Configurações)
    boleto_linha: Mapped[str | None] = mapped_column(String(80))  # linha digitável do boleto emitido no banco
    boleto_link: Mapped[str | None] = mapped_column(String(500))  # endereço do boleto (PDF do banco)
    cartao_link: Mapped[str | None] = mapped_column(String(500))  # link de pagamento da maquininha
    pago_em: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    pago_valor: Mapped[float | None] = mapped_column(Float)
    pago_forma: Mapped[str | None] = mapped_column(String(30))  # ver FORMAS_RECEBIMENTO
    pago_conta: Mapped[str | None] = mapped_column(String(80))  # conta que recebeu
    pago_por: Mapped[str | None] = mapped_column(String(80))  # quem marcou como paga
    observacao: Mapped[str | None] = mapped_column(Text)  # interna: não aparece para quem paga
    criado_por_id: Mapped[int | None] = mapped_column(Integer, index=True)
    criado_por: Mapped[str] = mapped_column(String(80), default="")
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora, index=True)
    atualizado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)
    vista_em: Mapped[datetime | None] = mapped_column(DateTime)  # a primeira vez que quem paga abriu o link
    visualizacoes: Mapped[int] = mapped_column(Integer, default=0)

    agencia: Mapped["Agencia | None"] = relationship()
    cliente: Mapped["Cliente | None"] = relationship()
    itens: Mapped[list["CobrancaItem"]] = relationship(
        back_populates="cobranca", cascade="all, delete-orphan", order_by="CobrancaItem.ordem"
    )

    @property
    def vencida(self) -> bool:
        return self.status == "aberta" and self.vencimento is not None and self.vencimento < date.today()

    @property
    def situacao(self) -> str:
        """Em aberto, Vencida, Paga ou Cancelada."""
        return "Vencida" if self.vencida else STATUS_COBRANCA.get(self.status, self.status)

    @property
    def numero(self) -> str:
        return f"{self.id:05d}" if self.id else ""


class CobrancaItem(Base):
    """Uma linha da cobrança: uma emissão (com o valor dela) ou um item escrito à mão."""

    __tablename__ = "cobranca_itens"

    id: Mapped[int] = mapped_column(primary_key=True)
    cobranca_id: Mapped[int] = mapped_column(ForeignKey("cobrancas.id", ondelete="CASCADE"), index=True)
    emissao_id: Mapped[int | None] = mapped_column(ForeignKey("emissoes.id", ondelete="SET NULL"), index=True)
    descricao: Mapped[str] = mapped_column(String(200), default="")
    valor: Mapped[float] = mapped_column(Float, default=0.0)
    ordem: Mapped[int] = mapped_column(Integer, default=0)

    cobranca: Mapped[Cobranca] = relationship(back_populates="itens")
    emissao: Mapped["Emissao | None"] = relationship()


# ---------------------------------------------------------------- contratos (documentos) — 11/12/2026

TIPOS_DOCUMENTO_CONTRATO = {"colaborador": "Com colaborador", "cliente": "Com cliente da viagem", "agencia": "Com agência parceira"}
STATUS_DOCUMENTO_CONTRATO = {"rascunho": "Rascunho", "enviado": "Esperando o aceite", "aceito": "Aceito",
                             "cancelado": "Cancelado"}


class ModeloContrato(Base):
    """O texto de um tipo de contrato, com os campos entre chaves ({nome}, {cpf}...) que o MVO preenche."""

    __tablename__ = "modelos_contrato"

    id: Mapped[int] = mapped_column(primary_key=True)
    nome: Mapped[str] = mapped_column(String(120))
    tipo: Mapped[str] = mapped_column(String(12), default="cliente", index=True)  # ver TIPOS_DOCUMENTO_CONTRATO
    texto: Mapped[str] = mapped_column(Text, default="")
    ativo: Mapped[bool] = mapped_column(Boolean, default=True)
    criado_por: Mapped[str] = mapped_column(String(80), default="")
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)
    atualizado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)


class DocumentoContrato(Base):
    """Um contrato feito pelo MVO a partir de um modelo: os dados preenchidos, o texto e o aceite pelo link.

    Quando vai para aceite, o texto final fica congelado (texto_final) com a impressão digital (SHA-256): o aceite
    registra nome, CPF, data, hora, IP e navegador de quem aceitou, sobre exatamente aquele texto."""

    __tablename__ = "documentos_contrato"

    id: Mapped[int] = mapped_column(primary_key=True)
    token: Mapped[str] = mapped_column(String(40), unique=True, default=novo_token)
    tipo: Mapped[str] = mapped_column(String(12), default="cliente", index=True)
    modelo_id: Mapped[int | None] = mapped_column(ForeignKey("modelos_contrato.id", ondelete="SET NULL"))
    titulo: Mapped[str] = mapped_column(String(200), default="Contrato")
    parte_nome: Mapped[str] = mapped_column(String(160), default="")   # com quem é o contrato (para as listas)
    parte_telefone: Mapped[str | None] = mapped_column(String(30))   # para mandar o link pelo WhatsApp
    texto: Mapped[str] = mapped_column(Text, default="")   # o texto do modelo, com os campos (editável no rascunho)
    dados: Mapped[str] = mapped_column(Text, default="{}")   # os valores dos campos (JSON)
    texto_final: Mapped[str | None] = mapped_column(Text)   # congelado ao enviar para aceite
    impressao: Mapped[str | None] = mapped_column(String(64))   # SHA-256 do texto_final
    status: Mapped[str] = mapped_column(String(10), default="rascunho", index=True)
    colaborador_id: Mapped[int | None] = mapped_column(ForeignKey("colaboradores.id", ondelete="SET NULL"), index=True)
    contrato_id: Mapped[int | None] = mapped_column(ForeignKey("contratos.id", ondelete="SET NULL"))
    agencia_id: Mapped[int | None] = mapped_column(ForeignKey("agencias.id", ondelete="SET NULL"), index=True)
    cliente_id: Mapped[int | None] = mapped_column(ForeignKey("clientes.id", ondelete="SET NULL"), index=True)
    emissao_id: Mapped[int | None] = mapped_column(ForeignKey("emissoes.id", ondelete="SET NULL"), index=True)
    enviado_em: Mapped[datetime | None] = mapped_column(DateTime)
    aceito_em: Mapped[datetime | None] = mapped_column(DateTime)
    aceito_nome: Mapped[str | None] = mapped_column(String(160))
    aceito_documento: Mapped[str | None] = mapped_column(String(20))   # CPF ou CNPJ de quem aceitou (só dígitos)
    aceito_ip: Mapped[str | None] = mapped_column(String(60))
    aceito_navegador: Mapped[str | None] = mapped_column(String(300))
    vista_em: Mapped[datetime | None] = mapped_column(DateTime)
    visualizacoes: Mapped[int] = mapped_column(Integer, default=0)
    criado_por: Mapped[str] = mapped_column(String(80), default="")
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora, index=True)
    atualizado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)

    modelo: Mapped["ModeloContrato | None"] = relationship()
    colaborador: Mapped["Colaborador | None"] = relationship()
    agencia: Mapped["Agencia | None"] = relationship()
    emissao: Mapped["Emissao | None"] = relationship()

    @property
    def numero(self) -> str:
        return f"{self.id:04d}" if self.id else "—"


# ---------------------------------------------------------------- negociação de milhas — 13/12/2026

ORIGENS_NEGOCIACAO = {"oktoplus": "Oktoplus", "whatsapp": "WhatsApp", "indicacao": "Indicação", "outro": "Outra origem"}
MODALIDADES_NEGOCIACAO = {
    "antecipado": "Antecipado (paga em 5 dias úteis)",
    "uso_curto": "Após utilização: paga cada uso em 1 dia útil",
    "uso_30": "Após utilização: 30 dias corridos",
}
STATUS_NEGOCIACAO = {"aguardando": "Aguardando contato", "andamento": "Em andamento", "concluida": "Concluída",
                     "nao_fechada": "Não fechada"}
# por que não fechou: o vendedor desistiu ou a agência recusou na triagem (o painel separa os dois)
MOTIVOS_NEGOCIACAO = {
    "facial": ("desistiu", "Não quis enviar a facial"),
    "token": ("desistiu", "Não quis mandar o token"),
    "formato": ("desistiu", "Não concordou com o formato ou o método de emissão"),
    "preco": ("desistiu", "Não concordou com o preço ou o prazo"),
    "sem_resposta": ("desistiu", "Não respondeu ao contato"),
    "desistiu_outro": ("desistiu", "Desistiu por outro motivo"),
    "nome_sujo": ("recusamos", "Nome com restrição (SPC/Serasa)"),
    "conta_bloqueada": ("recusamos", "Conta com bloqueio ou pendência"),
    "pontuacao": ("recusamos", "A pontuação não confere"),
    "cpfs": ("recusamos", "Sem CPFs livres na conta"),
    "recusa_outro": ("recusamos", "Recusada por outro motivo"),
}


class NegociacaoMilhas(Base):
    """Uma negociação de compra de milhas com um vendedor (pessoa física): o ponto de entrada das milhas no
    estoque. Toda negociação é registrada, mesmo a que não fecha, para medir a conversão. Ao concluir, os pontos
    anunciados entram na conta do vendedor (lançamento de compra) com o custo real: vendedor + comissão + consulta."""

    __tablename__ = "negociacoes_milhas"

    id: Mapped[int] = mapped_column(primary_key=True)
    origem: Mapped[str] = mapped_column(String(15), default="oktoplus", index=True)  # ver ORIGENS_NEGOCIACAO
    numero_op: Mapped[str | None] = mapped_column(String(40), index=True)  # nº da operação na plataforma
    data_negociacao: Mapped[datetime] = mapped_column(DateTime, default=agora, index=True)
    status: Mapped[str] = mapped_column(String(12), default="aguardando", index=True)
    modalidade: Mapped[str] = mapped_column(String(12), default="antecipado")  # ver MODALIDADES_NEGOCIACAO
    programa: Mapped[str | None] = mapped_column(String(80))
    pontos: Mapped[int | None] = mapped_column(Integer)  # o que o vendedor anunciou (não o saldo todo dele)
    valor: Mapped[float | None] = mapped_column(Float)  # o que vai para o vendedor (o valor da plataforma)
    comissao_pct: Mapped[float | None] = mapped_column(Float)  # % sobre o valor da negociação (define a comissão)
    comissao: Mapped[float | None] = mapped_column(Float)  # R$ pagos à Oktoplus, em separado (valor × %)
    pontos_ajustados: Mapped[int] = mapped_column(Integer, default=0)  # retirados depois por ajuste de saldo
    # acerto do uso feito pelo Administrador ao liberar um comprovante que não bate: usou menos (negativo) ou
    # mais (positivo) milhas do que as emissões registram. Soma ao uso para as contas a pagar.
    uso_ajuste: Mapped[int] = mapped_column(Integer, default=0)
    # trazida da planilha antiga: fica só como histórico (não entra no estoque nem gera conta a pagar)
    historico: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    pagamento_planilha: Mapped[str | None] = mapped_column(String(10))  # pago, pendente (como estava na planilha)
    ref_importacao: Mapped[str | None] = mapped_column(String(40), index=True)  # para não importar duas vezes
    # pendente da planilha (nov/2026 em diante): como foi ligada à conta que já existe no MVO
    # cpf, nome, manual (ligada) · sem_conta, ambigua, ja_existe, sem_dados (não ligada)
    ligacao_planilha: Mapped[str | None] = mapped_column(String(12))
    consulta_custo: Mapped[float | None] = mapped_column(Float)  # custo da consulta de nome
    # vendedor
    vendedor_nome: Mapped[str | None] = mapped_column(String(160), index=True)
    vendedor_cpf: Mapped[str | None] = mapped_column(String(14), index=True)  # só dígitos
    vendedor_telefone: Mapped[str | None] = mapped_column(String(30))
    chave_pix: Mapped[str | None] = mapped_column(String(160))
    # triagem
    consulta_nome: Mapped[str | None] = mapped_column(String(10))  # limpo, restricao
    cpfs_usados: Mapped[int | None] = mapped_column(Integer)
    pontuacao_confere: Mapped[bool] = mapped_column(Boolean, default=False)
    sem_bloqueio: Mapped[bool] = mapped_column(Boolean, default=False)
    teste_emissao: Mapped[str | None] = mapped_column(String(12))  # sem_facial, pede_facial (Smiles)
    contrato_enviado: Mapped[bool] = mapped_column(Boolean, default=False)  # fora da Oktoplus
    validade_pontos: Mapped[int | None] = mapped_column(Integer)  # próximas milhas a vencer na conta
    validade_data: Mapped[date | None] = mapped_column(Date)
    # desfecho
    motivo: Mapped[str | None] = mapped_column(String(20))  # ver MOTIVOS_NEGOCIACAO
    motivo_detalhe: Mapped[str | None] = mapped_column(Text)
    observacao: Mapped[str | None] = mapped_column(Text)
    vencimento: Mapped[date | None] = mapped_column(Date)  # antecipado: 5 dias úteis; 30 dias: a data dos 30 dias
    contato_em: Mapped[datetime | None] = mapped_column(DateTime)
    concluida_em: Mapped[datetime | None] = mapped_column(DateTime)
    colaborador_id: Mapped[int | None] = mapped_column(ForeignKey("colaboradores.id", ondelete="SET NULL"), index=True)
    conta_id: Mapped[int | None] = mapped_column(ForeignKey("contas_programa.id", ondelete="SET NULL"), index=True)
    lancamento_id: Mapped[int | None] = mapped_column(Integer)
    usuario: Mapped[str | None] = mapped_column(String(120))
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)

    colaborador: Mapped["Colaborador | None"] = relationship()
    conta: Mapped["ContaPrograma | None"] = relationship()

    @property
    def custo_total(self) -> float:
        return round((self.valor or 0) + (self.comissao or 0) + (self.consulta_custo or 0), 2)

    @property
    def milheiro(self) -> float | None:
        return round(self.valor / self.pontos * 1000, 2) if self.valor and self.pontos else None

    @property
    def milheiro_real(self) -> float | None:
        return round(self.custo_total / self.pontos * 1000, 2) if self.pontos and self.custo_total else None

    @property
    def apos_uso(self) -> bool:
        return self.modalidade in ("uso_curto", "uso_30")

    @property
    def capacidade(self) -> int:
        """Os pontos da negociação que contam hoje: os anunciados menos os retirados por ajuste."""
        return max((self.pontos or 0) - (self.pontos_ajustados or 0), 0)

    @property
    def por_ponto(self) -> float:
        """R$ ao vendedor por ponto (o proporcional de cada uso sai daqui)."""
        return (self.valor or 0) / self.pontos if self.pontos else 0.0


STATUS_PAGAMENTO_MILHAS = {"pendente": "A pagar", "conferir": "Aguardando o Administrador", "pago": "Pago",
                           "cancelado": "Cancelado"}


class UsoNegociacao(Base):
    """Pontos de uma negociação usados por uma emissão (a emissão abate primeiro da negociação mais antiga da
    conta). Refeito a cada recálculo da conta (mvo/pagamentos_milhas.py)."""

    __tablename__ = "usos_negociacao"

    id: Mapped[int] = mapped_column(primary_key=True)
    negociacao_id: Mapped[int] = mapped_column(ForeignKey("negociacoes_milhas.id", ondelete="CASCADE"), index=True)
    lancamento_id: Mapped[int] = mapped_column(Integer, index=True)
    emissao_id: Mapped[int | None] = mapped_column(Integer, index=True)
    pontos: Mapped[int] = mapped_column(Integer)
    data_uso: Mapped[date] = mapped_column(Date)
    # milhas a mais (31/12/2026): pontos deste uso além do negociado E além do saldo que a conta tinha. Não entram
    # em `pontos`. `compra_id`: a entrada que o MVO lançou sozinho para a conta não ficar negativa.
    excedente: Mapped[int] = mapped_column(Integer, default=0)
    compra_id: Mapped[int | None] = mapped_column(Integer)


class ComprovanteMilhas(Base):
    """O comprovante (print do PIX) de um pagamento de milhas ou da devolução de um ajuste. A IA lê o valor; se
    não bater com o devido, o Administrador decide."""

    __tablename__ = "comprovantes_milhas"

    id: Mapped[int] = mapped_column(primary_key=True)
    imagem: Mapped[bytes] = mapped_column(LargeBinary)
    mime: Mapped[str] = mapped_column(String(40), default="image/jpeg")
    impressao: Mapped[str] = mapped_column(String(64), index=True)  # SHA-256: o mesmo comprovante não vale duas vezes
    valor_lido: Mapped[float | None] = mapped_column(Float)
    data_lida: Mapped[date | None] = mapped_column(Date)
    valor_esperado: Mapped[float] = mapped_column(Float, default=0.0)
    status: Mapped[str] = mapped_column(String(12), default="conferir", index=True)  # bateu, conferir, aprovado, recusado
    observacao: Mapped[str | None] = mapped_column(Text)
    enviado_por: Mapped[str | None] = mapped_column(String(120))
    enviado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)
    decidido_por: Mapped[str | None] = mapped_column(String(120))
    decidido_em: Mapped[datetime | None] = mapped_column(DateTime)


class PagamentoMilhas(Base):
    """Uma conta a pagar das negociações de milhas: ao vendedor (antecipado inteiro; após utilização, proporcional
    a cada uso) ou a comissão da Oktoplus (inteira, ao fechar; paga no dia 15 do mês seguinte)."""

    __tablename__ = "pagamentos_milhas"

    id: Mapped[int] = mapped_column(primary_key=True)
    negociacao_id: Mapped[int] = mapped_column(ForeignKey("negociacoes_milhas.id", ondelete="CASCADE"), index=True)
    tipo: Mapped[str] = mapped_column(String(10), default="vendedor", index=True)  # vendedor, comissao
    pontos: Mapped[int] = mapped_column(Integer, default=0)
    valor: Mapped[float] = mapped_column(Float, default=0.0)
    vencimento: Mapped[date] = mapped_column(Date, index=True)
    status: Mapped[str] = mapped_column(String(10), default="pendente", index=True)  # ver STATUS_PAGAMENTO_MILHAS
    lancamento_id: Mapped[int | None] = mapped_column(Integer, index=True)  # o uso que gerou (após utilização)
    emissao_id: Mapped[int | None] = mapped_column(Integer, index=True)
    # conta das milhas usadas A MAIS que o negociado, pelo mesmo milheiro (não conta nos pontos da negociação)
    excedente: Mapped[bool] = mapped_column(Boolean, default=False)
    comprovante_id: Mapped[int | None] = mapped_column(ForeignKey("comprovantes_milhas.id", ondelete="SET NULL"), index=True)
    pago_em: Mapped[date | None] = mapped_column(Date)
    pago_por: Mapped[str | None] = mapped_column(String(120))
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)

    negociacao: Mapped["NegociacaoMilhas"] = relationship()
    comprovante: Mapped["ComprovanteMilhas | None"] = relationship()


class AjusteNegociacao(Base):
    """Retirada de pontos de uma negociação concluída (o vendedor tirou a disponibilidade). Ponto sensível a
    fraude: só vale para pontos não pagos; para pontos já pagos, só com a devolução do proporcional, comprovante
    anexado e conferência do Administrador."""

    __tablename__ = "ajustes_negociacao"

    id: Mapped[int] = mapped_column(primary_key=True)
    negociacao_id: Mapped[int] = mapped_column(ForeignKey("negociacoes_milhas.id", ondelete="CASCADE"), index=True)
    pontos: Mapped[int] = mapped_column(Integer)
    pontos_pagos: Mapped[int] = mapped_column(Integer, default=0)  # a parte já paga ao vendedor (exige devolução)
    valor_devolucao: Mapped[float] = mapped_column(Float, default=0.0)
    motivo: Mapped[str] = mapped_column(Text)
    # saldo: milhas que saem da negociação. pagamento: acerto feito ao liberar um comprovante que não bate
    # (pontos com sinal: negativo = usou menos; positivo = usou mais; valor_devolucao guarda a diferença em R$)
    tipo: Mapped[str] = mapped_column(String(10), default="saldo")
    status: Mapped[str] = mapped_column(String(10), default="aplicado", index=True)  # aplicado, conferir, recusado
    comprovante_id: Mapped[int | None] = mapped_column(ForeignKey("comprovantes_milhas.id", ondelete="SET NULL"))
    lancamento_id: Mapped[int | None] = mapped_column(Integer)
    usuario: Mapped[str | None] = mapped_column(String(120))
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora, index=True)
    decidido_por: Mapped[str | None] = mapped_column(String(120))
    decidido_em: Mapped[datetime | None] = mapped_column(DateTime)

    negociacao: Mapped["NegociacaoMilhas"] = relationship()
    comprovante: Mapped["ComprovanteMilhas | None"] = relationship()


class LoteValidade(Base):
    """Um lote de milhas de uma conta com data para vencer (uma conta pode ter vários). As primeiras saídas da
    conta debitam as milhas mais velhas; emissão cancelada devolve as milhas com a validade original."""

    __tablename__ = "lotes_validade"

    id: Mapped[int] = mapped_column(primary_key=True)
    conta_id: Mapped[int] = mapped_column(ForeignKey("contas_programa.id", ondelete="CASCADE"), index=True)
    pontos: Mapped[int] = mapped_column(Integer)
    data: Mapped[date] = mapped_column(Date, index=True)   # quando vencem
    registrado_em: Mapped[date] = mapped_column(Date, default=date.today)   # saídas anteriores não abatem deste lote
    negociacao_id: Mapped[int | None] = mapped_column(Integer)
    usuario: Mapped[str | None] = mapped_column(String(120))
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)

    conta: Mapped["ContaPrograma"] = relationship()


class BuscaVoeMilhas(Base):
    """Uma busca feita no Voe Milhas (voos ou hotéis em milhas): quem pediu, o quê, quantos créditos gastou e a
    resposta, guardada por alguns dias. A mesma busca repetida em poucos minutos reaproveita esta linha (não gasta
    crédito de novo); as tentativas que falharam ficam com o `erro`."""

    __tablename__ = "buscas_voemilhas"

    id: Mapped[int] = mapped_column(primary_key=True)
    tipo: Mapped[str] = mapped_column(String(10), index=True)          # "voos" ou "hoteis"
    chave: Mapped[str] = mapped_column(String(40), index=True)         # resumo dos parâmetros: reconhece a busca repetida
    parametros: Mapped[str] = mapped_column(Text, default="{}")        # JSON do que foi pedido
    resposta: Mapped[str | None] = mapped_column(Text, deferred=True)  # JSON devolvido (sai depois de alguns dias)
    creditos: Mapped[int] = mapped_column(Integer, default=0)          # créditos cobrados por esta busca
    saldo_restante: Mapped[int | None] = mapped_column(Integer)        # saldo informado pelo Voe Milhas logo depois
    resultados: Mapped[int] = mapped_column(Integer, default=0)
    programas_ok: Mapped[str | None] = mapped_column(String(160))      # programas/provedores que devolveram resultado
    ms: Mapped[int | None] = mapped_column(Integer)                    # quanto a busca demorou
    erro: Mapped[str | None] = mapped_column(String(300))
    usuario: Mapped[str | None] = mapped_column(String(120))
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora, index=True)


class ContaPortal(Base):
    """Conta de uma agência no Portal das agências (busca de voos em milhas, fora do MVO). Nasce "pendente" e só busca
    depois que alguém da Mundial aprova. Nada daqui dá acesso ao MVO."""

    __tablename__ = "portal_contas"

    id: Mapped[int] = mapped_column(primary_key=True)
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora, index=True)
    nome_agencia: Mapped[str] = mapped_column(String(160))
    cnpj: Mapped[str | None] = mapped_column(String(20), index=True)
    cidade: Mapped[str | None] = mapped_column(String(80))
    responsavel: Mapped[str] = mapped_column(String(160))
    email: Mapped[str] = mapped_column(String(160), unique=True, index=True)   # o login, sempre em minúsculas
    whatsapp: Mapped[str | None] = mapped_column(String(20))
    senha_hash: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(12), default="pendente", index=True)  # pendente, ativa, recusada, bloqueada
    agencia_id: Mapped[int | None] = mapped_column(ForeignKey("agencias.id", ondelete="SET NULL"), index=True)
    limite_mes: Mapped[int | None] = mapped_column(Integer)    # créditos por mês; vazio = o padrão do portal
    decidido_por: Mapped[str | None] = mapped_column(String(120))
    decidido_em: Mapped[datetime | None] = mapped_column(DateTime)
    motivo: Mapped[str | None] = mapped_column(String(300))   # da recusa ou do bloqueio (a agência vê)
    ultimo_acesso: Mapped[datetime | None] = mapped_column(DateTime)
    token_senha: Mapped[str | None] = mapped_column(String(64), index=True)   # link de senha nova, de uso único
    token_senha_ate: Mapped[datetime | None] = mapped_column(DateTime)

    agencia: Mapped[Agencia | None] = relationship()


class BuscaPortal(Base):
    """Uma busca feita por uma agência no portal: qual busca do Voe Milhas e quantos créditos contam no limite dela
    (0 quando a mesma busca tinha sido feita há poucos minutos e a resposta guardada serviu)."""

    __tablename__ = "portal_buscas"

    id: Mapped[int] = mapped_column(primary_key=True)
    conta_id: Mapped[int] = mapped_column(ForeignKey("portal_contas.id", ondelete="CASCADE"), index=True)
    busca_id: Mapped[int | None] = mapped_column(ForeignKey("buscas_voemilhas.id", ondelete="SET NULL"))
    volta_id: Mapped[int | None] = mapped_column(ForeignKey("buscas_voemilhas.id", ondelete="SET NULL"))
    creditos: Mapped[int] = mapped_column(Integer, default=0)
    resumo: Mapped[str | None] = mapped_column(String(160))
    etapas: Mapped[str | None] = mapped_column(Text)   # JSON: o pedido e uma etapa por companhia e sentido
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora, index=True)

    conta: Mapped[ContaPortal] = relationship()
    busca: Mapped[BuscaVoeMilhas | None] = relationship(foreign_keys=[busca_id])
    volta: Mapped[BuscaVoeMilhas | None] = relationship(foreign_keys=[volta_id])


# ---------------------------------------------------------------- milhas paradas (16/12/2026)

TIPOS_PENDENCIA = {"bloqueio": "Bloqueio da conta", "acesso": "Senha ou acesso", "facial": "Facial",
                   "saldo": "Divergência de saldo", "outro": "Outro"}
CANAIS_CONTATO = {"whatsapp": "WhatsApp", "ligacao": "Ligação", "outro": "Outro"}
RESULTADOS_CONTATO = {"sem_resposta": "Não respondeu", "sem_token": "Respondeu, mas não mandou o token",
                      "respondeu": "Respondeu e resolveu"}


class PendenciaConta(Base):
    """Um problema que deixa a conta parada (bloqueio, acesso…), com justificativa, responsável e prazo para
    resolver, os dois escritos por quem abre (o dono: "isso deve ser preenchido de forma manual, tanto o prazo
    quanto a justificativa"; um bloqueio pode levar até 6 meses)."""

    __tablename__ = "pendencias_conta"

    id: Mapped[int] = mapped_column(primary_key=True)
    conta_id: Mapped[int] = mapped_column(ForeignKey("contas_programa.id", ondelete="CASCADE"), index=True)
    tipo: Mapped[str] = mapped_column(String(20), default="bloqueio")
    justificativa: Mapped[str] = mapped_column(Text)
    prazo: Mapped[date] = mapped_column(Date, index=True)
    responsavel_id: Mapped[int | None] = mapped_column(Integer, index=True)
    responsavel_nome: Mapped[str | None] = mapped_column(String(120))
    aberta_em: Mapped[datetime] = mapped_column(DateTime, default=agora)
    aberta_por: Mapped[str | None] = mapped_column(String(120))
    resolvida_em: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    resolvida_por: Mapped[str | None] = mapped_column(String(120))
    resolucao: Mapped[str | None] = mapped_column(Text)

    conta: Mapped[ContaPrograma] = relationship()
    andamentos: Mapped[list["AndamentoPendencia"]] = relationship(
        back_populates="pendencia", cascade="all, delete-orphan", order_by="AndamentoPendencia.id")

    @property
    def aberta(self) -> bool:
        return self.resolvida_em is None

    @property
    def nome_tipo(self) -> str:
        return TIPOS_PENDENCIA.get(self.tipo, self.tipo)


class AndamentoPendencia(Base):
    """O que foi feito numa pendência (e as mudanças de prazo, com o motivo)."""

    __tablename__ = "andamentos_pendencia"

    id: Mapped[int] = mapped_column(primary_key=True)
    pendencia_id: Mapped[int] = mapped_column(ForeignKey("pendencias_conta.id", ondelete="CASCADE"), index=True)
    texto: Mapped[str] = mapped_column(Text)
    prazo_antigo: Mapped[date | None] = mapped_column(Date)   # quando o andamento mudou o prazo
    prazo_novo: Mapped[date | None] = mapped_column(Date)
    por: Mapped[str | None] = mapped_column(String(120))
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)

    pendencia: Mapped[PendenciaConta] = relationship(back_populates="andamentos")


class ContatoTitular(Base):
    """Uma tentativa de falar com o dono da conta (para o token, por exemplo). Duas seguidas sem resultado e a
    conta passa a "titular não responde"."""

    __tablename__ = "contatos_titular"

    id: Mapped[int] = mapped_column(primary_key=True)
    conta_id: Mapped[int] = mapped_column(ForeignKey("contas_programa.id", ondelete="CASCADE"), index=True)
    canal: Mapped[str] = mapped_column(String(15), default="whatsapp")
    resultado: Mapped[str] = mapped_column(String(15), default="sem_resposta", index=True)
    observacao: Mapped[str | None] = mapped_column(Text)
    por: Mapped[str | None] = mapped_column(String(120))
    quando: Mapped[datetime] = mapped_column(DateTime, default=agora, index=True)

    @property
    def nome_resultado(self) -> str:
        return RESULTADOS_CONTATO.get(self.resultado, self.resultado)

    @property
    def nome_canal(self) -> str:
        return CANAIS_CONTATO.get(self.canal, self.canal)



# ---------------------------------------------------------------- financeiro: a receber — 17/12/2026

STATUS_RECEBIMENTO = {"conferir": "Esperando confirmação", "ativo": "Baixado", "estornado": "Desfeito",
                      "descartado": "Descartado"}
ORIGENS_RECEBIMENTO = {"auto": "baixa automática (IA)", "confirmada": "confirmada por uma pessoa"}


class Recebimento(Base):
    """Um pagamento recebido de uma agência ou de um cliente final, sempre com o comprovante anexado (print, foto
    ou PDF). A IA lê o comprovante; se os quatro critérios batem, a baixa é automática; se não, fica "conferir"
    até uma pessoa confirmar. O valor é repartido entre as emissões em `itens` (pode ser parcial)."""

    __tablename__ = "recebimentos"

    id: Mapped[int] = mapped_column(primary_key=True)
    devedor: Mapped[str] = mapped_column(String(180), index=True)   # "a:12" (agência) ou "c:nome sem acento"
    devedor_nome: Mapped[str] = mapped_column(String(160), default="")
    valor: Mapped[float] = mapped_column(Float, default=0.0)        # o valor do comprovante
    data: Mapped[date | None] = mapped_column(Date, index=True)     # o dia do pagamento
    forma: Mapped[str] = mapped_column(String(30), default="PIX")
    conta: Mapped[str | None] = mapped_column(String(80))           # a conta de recebimento reconhecida
    arquivo: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)
    mime: Mapped[str] = mapped_column(String(40), default="image/jpeg")
    impressao: Mapped[str] = mapped_column(String(64), index=True)  # SHA-256: o mesmo arquivo não vale duas vezes
    id_transacao: Mapped[str | None] = mapped_column(String(80), index=True)  # o identificador do PIX (E2E)
    lido: Mapped[str] = mapped_column(Text, default="{}")           # JSON do que a IA leu
    pendencias: Mapped[str | None] = mapped_column(Text)            # os critérios que não bateram (um por linha)
    status: Mapped[str] = mapped_column(String(12), default="conferir", index=True)  # ver STATUS_RECEBIMENTO
    origem: Mapped[str | None] = mapped_column(String(12))          # ver ORIGENS_RECEBIMENTO
    emissoes_marcadas: Mapped[str | None] = mapped_column(String(400))  # ids escolhidos por quem anexou ("3,5")
    criado_por: Mapped[str | None] = mapped_column(String(120))
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora, index=True)
    baixado_por: Mapped[str | None] = mapped_column(String(120))
    baixado_em: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    conferido_por: Mapped[str | None] = mapped_column(String(120))  # o Administrador viu o dinheiro no extrato
    conferido_em: Mapped[datetime | None] = mapped_column(DateTime)
    # conferência no banco (API Pix do Inter): confirmado | nao_encontrado | divergente | erro (vazio = não perguntou)
    banco_situacao: Mapped[str | None] = mapped_column(String(20))
    banco_texto: Mapped[str | None] = mapped_column(Text)
    banco_em: Mapped[datetime | None] = mapped_column(DateTime)
    estornado_por: Mapped[str | None] = mapped_column(String(120))
    estornado_em: Mapped[datetime | None] = mapped_column(DateTime)
    motivo_estorno: Mapped[str | None] = mapped_column(Text)

    itens: Mapped[list["RecebimentoItem"]] = relationship(back_populates="recebimento", cascade="all, delete-orphan",
                                                          order_by="RecebimentoItem.id")

    @property
    def aplicado(self) -> float:
        return round(sum(i.valor for i in self.itens), 2)

    @property
    def sobra(self) -> float:
        """A parte do comprovante que não quitou nenhuma emissão (pagou a mais)."""
        return round(max(self.valor - self.aplicado, 0), 2)

    @property
    def situacao(self) -> str:
        return STATUS_RECEBIMENTO.get(self.status, self.status)

    @property
    def numero(self) -> str:
        return f"{self.id:05d}" if self.id else ""


class PixStone(Base):
    """Um Pix recebido na conta Stone, do arquivo diário da API de Conciliação (chega na manhã seguinte). Serve para
    conferir os comprovantes: o identificador (E2E) do comprovante tem que estar aqui, com o mesmo valor."""
    __tablename__ = "pix_stone"

    id: Mapped[int] = mapped_column(primary_key=True)
    e2e: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    dia: Mapped[date] = mapped_column(Date, index=True)          # o dia do arquivo (data de referência)
    centavos: Mapped[int] = mapped_column(Integer, default=0)    # valor pago
    cancelado: Mapped[int] = mapped_column(Integer, default=0)   # devolvido / cancelado, em centavos
    horario: Mapped[str | None] = mapped_column(String(40))
    pagador: Mapped[str | None] = mapped_column(String(160))
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)


class ExtratoImportado(Base):
    """Um extrato OFX importado para a conferência do ano (19/12: Stone e uma segunda conta). O mesmo arquivo não entra
    duas vezes; o mesmo lançamento (conta + FITID) que aparece em dois arquivos conta uma vez só."""
    __tablename__ = "extratos_importados"

    id: Mapped[int] = mapped_column(primary_key=True)
    conta: Mapped[str] = mapped_column(String(80), index=True)       # "Stone · ag 0001 · conta 123456-7"
    banco: Mapped[str | None] = mapped_column(String(60))
    arquivo_nome: Mapped[str] = mapped_column(String(160), default="")
    impressao: Mapped[str] = mapped_column(String(64), unique=True, index=True)   # SHA-256 do arquivo
    inicio: Mapped[date | None] = mapped_column(Date)
    fim: Mapped[date | None] = mapped_column(Date)
    entradas: Mapped[int] = mapped_column(Integer, default=0)        # créditos novos que este arquivo trouxe
    repetidas: Mapped[int] = mapped_column(Integer, default=0)       # créditos que já tinham vindo em outro arquivo
    criado_por: Mapped[str | None] = mapped_column(String(120))
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)


class LancamentoExtrato(Base):
    """Uma entrada (crédito) do extrato: Pix, TED, depósito, repasse de cartão. Só os créditos são guardados."""
    __tablename__ = "extrato_lancamentos"
    __table_args__ = (UniqueConstraint("conta", "fitid", name="uq_extrato_lancamento"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    extrato_id: Mapped[int] = mapped_column(ForeignKey("extratos_importados.id", ondelete="CASCADE"), index=True)
    conta: Mapped[str] = mapped_column(String(80), index=True)
    fitid: Mapped[str] = mapped_column(String(120))
    data: Mapped[date] = mapped_column(Date, index=True)
    valor: Mapped[float] = mapped_column(Float, default=0.0)
    tipo: Mapped[str | None] = mapped_column(String(20))            # TRNTYPE do OFX (CREDIT, DEP, XFER…)
    nome: Mapped[str | None] = mapped_column(String(200))           # NAME
    memo: Mapped[str | None] = mapped_column(String(400))           # MEMO (na Stone costuma ter quem pagou)
    ignorado: Mapped[bool] = mapped_column(Boolean, default=False)  # o Administrador disse que não é de emissão


SITUACOES_CONFERENCIA = {"encontrada": "Encontrada no extrato", "provavel": "Para confirmar",
                         "nao_encontrada": "Não encontrada", "paga_manual": "Paga por outro meio",
                         "a_receber": "Mandada para A receber"}


class ConferenciaEmissao(Base):
    """O resultado da conferência do ano para uma emissão de antes do início do Financeiro. `lancamentos` são os ids
    das entradas do extrato que pagam a emissão (uma entrada pode pagar várias emissões do mesmo devedor, e uma
    emissão pode ter sido paga em mais de uma entrada)."""
    __tablename__ = "conferencia_emissoes"

    id: Mapped[int] = mapped_column(primary_key=True)
    emissao_id: Mapped[int] = mapped_column(ForeignKey("emissoes.id", ondelete="CASCADE"), unique=True, index=True)
    situacao: Mapped[str] = mapped_column(String(16), default="nao_encontrada", index=True)  # SITUACOES_CONFERENCIA
    lancamentos: Mapped[str | None] = mapped_column(String(200))      # "12,15"
    valor_extrato: Mapped[float | None] = mapped_column(Float)        # a parte das entradas que cabe a esta emissão
    regra: Mapped[str | None] = mapped_column(String(300))            # como o MVO achou ("valor e nome batem…")
    recusados: Mapped[str | None] = mapped_column(String(400))        # entradas que o Administrador disse que não são
    decidido_por: Mapped[str | None] = mapped_column(String(120))     # vazio = decisão do MVO (pode mudar ao importar)
    decidido_em: Mapped[datetime | None] = mapped_column(DateTime)
    motivo: Mapped[str | None] = mapped_column(String(300))
    atualizado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)


class RecebimentoItem(Base):
    """A parte de um recebimento que quita (toda ou em parte) uma emissão."""

    __tablename__ = "recebimento_itens"

    id: Mapped[int] = mapped_column(primary_key=True)
    recebimento_id: Mapped[int] = mapped_column(ForeignKey("recebimentos.id", ondelete="CASCADE"), index=True)
    emissao_id: Mapped[int] = mapped_column(ForeignKey("emissoes.id", ondelete="CASCADE"), index=True)
    valor: Mapped[float] = mapped_column(Float, default=0.0)

    recebimento: Mapped[Recebimento] = relationship(back_populates="itens")
    emissao: Mapped["Emissao"] = relationship()
