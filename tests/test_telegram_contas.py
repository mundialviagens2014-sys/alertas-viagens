"""Duas contas do Telegram: o login pela página (telefone, código e a senha das duas etapas), a leitura das promoções
e o robô de milhas, cada grupo pela sua conta."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.collectors import telegram, telegram_vendas
from app.config import settings
from app.main import app
from app.models import CanalTelegram
from app.models_mvo import CompradorMilhas, GrupoCompradores
from app.mvo import venda_milhas as vm
from app.servicos import ler_estado
from tests.test_venda_milhas import Msg, Pessoa, TelegramFalso, _estoque


@pytest.fixture
def credenciais(monkeypatch):
    monkeypatch.setattr(settings, "telegram_api_id", "123")
    monkeypatch.setattr(settings, "telegram_api_hash", "abc")


class SenhaNecessaria(Exception):
    pass


class LoginFalso:
    """O Telegram do login: manda o código, pede a senha das duas etapas e entra."""
    codigos: list = []
    entradas: list = []

    def __init__(self, sessao=""):
        self.sessao = sessao or "sessao-nova"
        self.session = self

    def save(self):
        return self.sessao + "+"

    async def connect(self):
        pass

    async def disconnect(self):
        pass

    async def send_code_request(self, telefone):
        LoginFalso.codigos.append(telefone)
        return type("Enviado", (), {"phone_code_hash": "hash-1"})()

    async def sign_in(self, telefone=None, codigo=None, phone_code_hash=None, password=None):
        LoginFalso.entradas.append((telefone, codigo, phone_code_hash, password))
        if password is None:
            if codigo != "12345":
                raise type("PhoneCodeInvalidError", (Exception,), {})()
            raise SenhaNecessaria()
        if password != "segredo":
            raise type("PasswordHashInvalidError", (Exception,), {})()

    async def get_me(self):
        return Pessoa(777, "Vendas", "Mundial", "vendasmundial")


def test_conectar_a_segunda_conta_pela_pagina(db, credenciais, monkeypatch):
    import telethon.errors

    monkeypatch.setattr(telethon.errors, "SessionPasswordNeededError", SenhaNecessaria)
    monkeypatch.setattr(telegram, "_novo_cliente", LoginFalso)
    LoginFalso.codigos, LoginFalso.entradas = [], []
    telegram.salvar_sessao("sessao-principal")
    assert telegram.conectadas() == [1]

    with pytest.raises(ValueError, match="Telefone inválido"):
        telegram.pedir_codigo(2, "123")
    assert telegram.pedir_codigo(2, "(11) 91234-5678") == "+5511912345678"
    assert [c["esperando"] for c in telegram.contas()] == [None, "codigo"]
    with pytest.raises(ValueError, match="Código errado"):
        telegram.confirmar_codigo(2, "99999")
    assert telegram.confirmar_codigo(2, "12 345") == {"precisa_senha": True}  # verificação em duas etapas
    assert telegram.contas()[1]["esperando"] == "senha"
    with pytest.raises(ValueError, match="Senha errada"):
        telegram.confirmar_codigo(2, senha="errada")
    dados = telegram.confirmar_codigo(2, senha="segredo")
    assert dados["nome"] == "Vendas Mundial" and dados["telefone"] == "+5511912345678"

    assert telegram.conectadas() == [1, 2]
    assert telegram.sessao_salva(1) == "sessao-principal"  # a principal continua a mesma
    assert telegram.sessao_salva(2).startswith("sessao-nova")
    conta2 = telegram.contas()[1]
    assert conta2["conectada"] and conta2["esperando"] is None and conta2["usuario"] == "vendasmundial"
    db.expire_all()
    assert ler_estado(db, "telegram:login:2") in (None, "")  # o login pela metade some (e a senha nunca é guardada)
    assert "segredo" not in str(ler_estado(db, "telegram:conta:2"))

    monkeypatch.setattr(LoginFalso, "log_out", lambda self: asyncio.sleep(0), raising=False)
    telegram.desconectar(2)
    assert telegram.conectadas() == [1] and telegram.sessao_salva(1) == "sessao-principal"


def test_pagina_mostra_as_contas_e_pede_o_codigo(db, credenciais, monkeypatch):
    telegram.salvar_sessao("sessao-principal")
    pedidos = []
    monkeypatch.setattr(telegram, "pedir_codigo", lambda conta, tel: pedidos.append((conta, tel)) or "+5511912345678")
    with TestClient(app) as site:
        site.post("/login", data={"login": "admin", "senha": "admin123"})
        tela = site.get("/telegram")
        assert "Contas do Telegram" in tela.text and "Conta 2" in tela.text and "Receber código" in tela.text
        site.post("/telegram/contas/2/codigo", data={"telefone": "11912345678"})
        assert pedidos == [(2, "11912345678")]


def test_promocoes_de_cada_conta(db, credenciais, monkeypatch):
    telegram.salvar_sessao("sessao-principal")
    db.add_all([CanalTelegram(identificador="@alertas1"), CanalTelegram(identificador="@alertas2", conta=2)])
    db.commit()
    lidos = []

    async def conectar(conta=1):
        if conta == 2:
            raise telegram.TelegramNaoConfigurado("A conta 2 do Telegram não está conectada")
        return type("Cliente", (), {"disconnect": lambda self: asyncio.sleep(0)})()

    async def ler(db_, client, conta, canais, *resto):
        lidos.append((conta, [c.identificador for c in canais]))

    monkeypatch.setattr(telegram, "_conectar", conectar)
    monkeypatch.setattr(telegram, "_ler_canais", ler)
    monkeypatch.setattr(telegram.ia, "configurada", lambda: False)
    resumo = telegram.coletar(db)
    assert lidos == [(1, ["@alertas1"])]  # a conta 2 sem login não para a principal
    assert "conta 2" in resumo["erros"][0]
    assert "não está conectada" in db.query(CanalTelegram).filter_by(identificador="@alertas2").one().ultimo_erro


def test_robo_com_duas_contas(db):
    _estoque(db)
    db.add_all([GrupoCompradores(identificador="@grupo1"), GrupoCompradores(identificador="@grupo2", conta=2)])
    db.commit()
    vm.salvar(db, {"ligado": "1", "fora": "Azul Fidelidade"})
    conta1, conta2 = TelegramFalso(), TelegramFalso()
    joao, maria = Pessoa(10, "João", access_hash=111), Pessoa(13, "Maria", access_hash=222)

    def rodada(falso, conta):
        return asyncio.run(telegram_vendas.rodada(db, falso, conta=conta))

    rodada(conta1, 1), rodada(conta2, 2)  # 1ª leitura: só marca onde parou
    conta1.grupos["@grupo1"] = [Msg(5, "Compro Smiles 100k", 10, autor=joao)]
    conta2.grupos["@grupo2"] = [Msg(5, "compro smiles 50k", 13, autor=maria)]
    rodada(conta1, 1)
    assert conta1.enviadas == [("@grupo1", "19,04", 5)]  # cada conta só lê e responde os grupos dela
    rodada(conta2, 2)
    assert conta2.enviadas == [("@grupo2", "19,04", 5)]

    compradores = {c.autor_id: c for c in db.query(CompradorMilhas).all()}
    assert (compradores[10].conta, compradores[13].conta) == (1, 2)
    assert compradores[13].access_hash == 222

    # a mensagem escrita no MVO sai pela conta com que a pessoa falou
    vm.enfileirar(db, compradores[13], "Oi Maria, fecho em 19", "privado", "Rafa")
    rodada(conta1, 1)
    assert len(conta1.enviadas) == 1 and vm.tem_pendentes(db)
    rodada(conta2, 2)
    assert conta2.enviadas[-1] == ("user:13", "Oi Maria, fecho em 19", None) and not vm.tem_pendentes(db)

    # a mesma pessoa chama a conta 1 no privado: o endereço (hash) passa a ser o da conta 1
    db.refresh(compradores[13])
    assert vm.comprador_de(db, 13, "Maria", access_hash=999, conta=1).access_hash == 999
    assert vm.comprador_de(db, 13, "Maria", conta=2).access_hash is None  # o hash da conta 1 não serve na 2


def test_tabela_em_cada_conta(db):
    db.add_all([GrupoCompradores(identificador="@grupo1"), GrupoCompradores(identificador="@grupo2", conta=2)])
    db.commit()
    vm.salvar(db, {"ligado": "1", "horarios_tabela": "09:00", "dias": "0,1,2,3,4,5,6"})
    conf = vm.configuracao(db)
    agora = datetime.now().replace(hour=9, minute=5)
    hora = vm.tabela_na_hora(db, conf, agora, 1)
    vm.marcar_tabela(db, hora, 1)
    assert vm.tabela_na_hora(db, conf, agora, 1) is None
    assert vm.tabela_na_hora(db, conf, agora, 2) == hora  # a conta 2 ainda posta nos grupos dela


def test_rodar_conecta_cada_conta(db, monkeypatch):
    db.add_all([GrupoCompradores(identificador="@grupo1"), GrupoCompradores(identificador="@grupo2", conta=2)])
    db.commit()
    vm.salvar(db, {"ligado": "1"})
    monkeypatch.setattr(telegram, "conectadas", lambda: [1, 2])
    monkeypatch.setattr(telegram_vendas, "_ultima_vez", {1: __import__("time").monotonic()})  # a 1 acabou de rodar
    usadas = []

    async def conectar(conta=1):
        usadas.append(conta)
        return type("Cliente", (), {"disconnect": lambda self: asyncio.sleep(0)})()

    async def rodada_falsa(db_, client, so_envios=False, conta=1):
        return {"lidas": conta, "erros": []}

    monkeypatch.setattr(telegram, "_conectar", conectar)
    monkeypatch.setattr(telegram_vendas, "rodada", rodada_falsa)
    assert telegram_vendas.rodar(db)["lidas"] == 2 and usadas == [2]
    monkeypatch.setattr(telegram_vendas, "_ultima_vez", {})
    usadas.clear()
    assert telegram_vendas.rodar(db)["lidas"] == 3 and usadas == [1, 2]


def test_grupo_troca_de_conta(db, credenciais, monkeypatch):
    monkeypatch.setattr(telegram, "conectadas", lambda: [1, 2])
    grupo = GrupoCompradores(identificador="@grupo1", peer="canal:1:2")
    canal = CanalTelegram(identificador="@alertas")
    db.add_all([grupo, canal])
    db.commit()
    with TestClient(app) as site:
        site.post("/login", data={"login": "admin", "senha": "admin123"})
        assert "Usar a conta 2" in site.get("/venda-milhas").text
        site.post(f"/venda-milhas/grupos/{grupo.id}/conta")
        site.post(f"/telegram/{canal.id}/conta")
        site.post("/telegram/adicionar", data={"identificador": "@outro_canal", "conta": "2"})
    db.expire_all()
    assert (grupo.conta, grupo.peer, canal.conta) == (2, None, 2)
    assert db.query(CanalTelegram).filter_by(identificador="@outro_canal").one().conta == 2
