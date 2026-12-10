from collections.abc import Iterator

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import settings

_connect_args = {"check_same_thread": False} if settings.database_url.startswith("sqlite") else {}
engine = create_engine(settings.database_url, connect_args=_connect_args, pool_pre_ping=True)

if settings.database_url.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def _ligacoes_sqlite(conexao, _registro):
        # faz o SQLite respeitar as ligações entre tabelas, como o PostgreSQL
        cursor = conexao.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()
        # busca sem acento (no PostgreSQL é feita com translate; ver app/busca.py)
        from .busca import sem_acento
        conexao.create_function("sem_acento", 1, lambda texto: None if texto is None else sem_acento(texto),
                                deterministic=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def _ligar_medidor() -> None:
    from .desempenho import contar_consulta  # quantas consultas cada página faz (/saude?detalhe=1)

    event.listen(engine, "before_cursor_execute", contar_consulta)


_ligar_medidor()


class Base(DeclarativeBase):
    pass


def get_db() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def adicionar_colunas_faltantes(motor) -> list[str]:
    """Atualiza bancos criados por versões anteriores: acrescenta colunas novas sem apagar dados."""
    inspetor = inspect(motor)
    adicionadas = []
    for tabela in Base.metadata.sorted_tables:
        if not inspetor.has_table(tabela.name):
            continue
        existentes = {c["name"] for c in inspetor.get_columns(tabela.name)}
        for coluna in tabela.columns:
            if coluna.name in existentes:
                continue
            tipo = coluna.type.compile(motor.dialect)
            padrao = _valor_padrao_sql(coluna)
            with motor.begin() as conexao:
                conexao.execute(text(
                    f'ALTER TABLE {tabela.name} ADD COLUMN {coluna.name} {tipo}' + (f" DEFAULT {padrao}" if padrao else "")
                ))
            adicionadas.append(f"{tabela.name}.{coluna.name}")
    return adicionadas


def _valor_padrao_sql(coluna) -> str | None:
    """Valor padrão simples (sim/não, número, texto) da coluna, para os registros que já existem."""
    padrao = coluna.default
    if padrao is None or not getattr(padrao, "is_scalar", False):
        return None
    valor = padrao.arg
    if isinstance(valor, bool):
        return "TRUE" if valor else "FALSE"
    if isinstance(valor, (int, float)):
        return str(valor)
    if isinstance(valor, str):
        return "'" + valor.replace("'", "''") + "'"
    return None


def init_db() -> None:
    from . import models, models_mvo  # noqa: F401  (registra as tabelas)

    Base.metadata.create_all(engine)
    adicionar_colunas_faltantes(engine)
    # a coluna nova entra sem índice nos bancos que já existiam; o código da página do cliente precisa ser único
    with engine.begin() as conexao:
        conexao.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_clientes_token_pagina ON clientes (token_pagina)"))
    # promoções que não são passagem (hotel, pacote...) não têm origem nem destino: as colunas deixam de ser
    # obrigatórias nos bancos antigos (o SQLite não altera coluna; os bancos locais são recriados)
    if not settings.database_url.startswith("sqlite"):
        obrigatorias = {c["name"] for c in inspect(engine).get_columns("promocoes")
                        if c["name"] in ("origem", "destino") and not c["nullable"]}
        if obrigatorias:  # só na primeira vez: a alteração trava a tabela enquanto roda
            with engine.begin() as conexao:
                for coluna in sorted(obrigatorias):
                    conexao.execute(text(f"ALTER TABLE promocoes ALTER COLUMN {coluna} DROP NOT NULL"))
                conexao.execute(text("UPDATE promocoes SET tipo = 'passagem' WHERE tipo IS NULL"))
        # ids de mensagem da Meta (wamid) passam de 120 caracteres
        for tabela in ("envios_whatsapp", "respostas_whatsapp"):
            col = next((c for c in inspect(engine).get_columns(tabela) if c["name"] == "wamid"), None)
            if col is not None and (getattr(col["type"], "length", None) or 0) < 255:
                with engine.begin() as conexao:
                    conexao.execute(text(f"ALTER TABLE {tabela} ALTER COLUMN wamid TYPE VARCHAR(255)"))
        # o valor guardado em estado_coletor era VARCHAR(500); o token da API da Meta cifrado não cabe
        valor = next((c for c in inspect(engine).get_columns("estado_coletor") if c["name"] == "valor"), None)
        if valor is not None and getattr(valor["type"], "length", None):
            with engine.begin() as conexao:
                conexao.execute(text("ALTER TABLE estado_coletor ALTER COLUMN valor TYPE TEXT"))
