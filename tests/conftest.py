import os
import tempfile

# Banco temporário só para os testes (precisa vir antes de importar o app)
_pasta = tempfile.mkdtemp()
# TEST_DATABASE_URL permite rodar os testes num PostgreSQL de testes
os.environ["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL") or f"sqlite:///{_pasta}/teste.db"
os.environ["API_KEY"] = "chave-teste"
os.environ["COLETA_AUTOMATICA"] = "false"

import pytest  # noqa: E402

from app import models_mvo  # noqa: E402,F401  (tabelas do MVO)
from app.database import Base, SessionLocal, engine, init_db  # noqa: E402
from app.limite import zerar_todos  # noqa: E402
from app.servicos import limpar_cache_programas, preparar_banco  # noqa: E402
from app import web  # noqa: E402
from app.web import esquecer_contadores  # noqa: E402

web.SEGUNDOS_CONTADORES = 0  # nos testes, o número do menu é sempre o do banco (test_desempenho liga a memória)


@pytest.fixture()
def db():
    zerar_todos()  # tentativas de login e de link errado contadas por outros testes
    limpar_cache_programas()
    esquecer_contadores()  # números do menu guardados por 30 s (web.py)
    from app.mvo import conferencia_ano
    conferencia_ano.esquecer()  # emissões da conferência do ano guardadas por 90 s
    Base.metadata.drop_all(engine)
    init_db()
    sessao = SessionLocal()
    preparar_banco(sessao)
    yield sessao
    sessao.close()


@pytest.fixture(autouse=True)
def _sem_consulta_de_cnpj(monkeypatch):
    """Nenhum teste sai para a internet atrás de CNPJ (app/mvo/cnpj.py); quem testa a consulta põe a sua no lugar."""
    from app.mvo import cnpj

    cnpj._guardado.clear()
    monkeypatch.setattr(cnpj, "consultar", lambda numero, transporte=None: None)
