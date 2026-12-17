"""Robô de venda de milhas no Telegram: preço (custo médio do estoque + compras a receber + margem), pedidos de
compra nos grupos, limites contra spam e interessados no MVO."""
import asyncio
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.collectors import telegram_vendas
from app.main import app
from app.models import Usuario
from app.models_mvo import (
    BloqueioVendaMilhas,
    Colaborador,
    CompraExterna,
    ContaPrograma,
    GrupoCompradores,
    InteressadoMilhas,
    RegistroAcesso,
    RespostaVendaMilhas,
)
from app.mvo import venda_milhas as vm
from app.servicos import gerar_hash_senha, gravar_estado


def _conta(db, nome, programa, saldo, custo, **extra) -> ContaPrograma:
    col = db.query(Colaborador).filter_by(nome=nome).first() or Colaborador(nome=nome)
    conta = ContaPrograma(colaborador=col, programa=programa, saldo=saldo, custo_total=custo, **extra)
    db.add(conta)
    db.commit()
    return conta


def _estoque(db):
    _conta(db, "Ana", "Smiles", 100_000, 1500.0)  # R$ 15 o milheiro
    _conta(db, "Bia", "Smiles", 50_000, 900.0)  # R$ 18
    _conta(db, "Caio", "Smiles", 30_000, 0.0)  # sem custo lançado: fora da média
    _conta(db, "Dani", "Smiles", 80_000, 400.0, uso_pessoal=True)  # uso pessoal: fora
    _conta(db, "Ana", "LATAM Pass", 40_000, 1000.0)  # R$ 25
    db.add_all([CompraExterna(programa="Smiles", pontos=50_000, valor=1000.0, status="pendente"),
                CompraExterna(programa="Smiles", pontos=10_000, valor=50.0, status="cancelada"),
                CompraExterna(programa="Smiles", pontos=10_000, valor=50.0, status="recebida"),
                CompraExterna(programa="Azul Fidelidade", pontos=20_000, valor=440.0, status="paga")])
    db.commit()


def test_preco_e_custo_medio_mais_margem(db):
    _estoque(db)
    tabela = {p.programa: p for p in vm.tabela_precos(db)}
    smiles = tabela["Smiles"]
    # (1.500 + 900 + 1.000 a receber) ÷ (100k + 50k + 50k) × 1.000 = R$ 17,00; com 12% = R$ 19,04
    assert (smiles.pontos, smiles.pontos_a_receber, smiles.pontos_sem_custo) == (150_000, 50_000, 30_000)
    assert (smiles.custo_medio, smiles.preco) == (17.0, 19.04)
    assert (tabela["LATAM Pass"].custo_medio, tabela["LATAM Pass"].preco) == (25.0, 28.0)
    assert (tabela["Azul Fidelidade"].pontos, tabela["Azul Fidelidade"].preco) == (0, 24.64)  # só a compra a receber
    vm.salvar(db, {"margem": "20", "fora": "LATAM Pass"})
    tabela = {p.programa: p for p in vm.tabela_precos(db)}
    assert tabela["Smiles"].preco == 20.4 and not tabela["LATAM Pass"].vender

    # margem de cada programa (ex.: LATAM 12%, Smiles 10%); sem margem própria, vale a padrão
    vm.salvar(db, {"margem": "12", "fora": "", "margens": {"LATAM Pass": "15", "Smiles": "10", "Azul Fidelidade": ""}})
    tabela = {p.programa: p for p in vm.tabela_precos(db)}
    assert (tabela["Smiles"].margem, tabela["Smiles"].preco) == (10, 18.7)  # 17 × 1,10
    assert (tabela["LATAM Pass"].margem, tabela["LATAM Pass"].preco) == (15, 28.75)  # 25 × 1,15
    assert (tabela["Azul Fidelidade"].margem, tabela["Azul Fidelidade"].margem_propria) == (12, False)
    vm.salvar(db, {"margem": "20", "margens": {}})  # sem margens próprias: todos com a padrão
    tabela = {p.programa: p for p in vm.tabela_precos(db)}
    conf = vm.configuracao(db)
    assert vm.montar_resposta([tabela["Smiles"]], conf) == "20,40"  # como os vendedores respondem: só o valor
    assert vm.montar_resposta([tabela["Smiles"], tabela["LATAM Pass"]], conf) == "Smiles: 20,40\nLATAM Pass: 30,00"
    vm.salvar(db, {"mensagem": vm.MENSAGEM_ANTIGA})  # quem tinha o padrão antigo passa para o novo
    assert vm.configuracao(db)["mensagem"] == "{preco}"
    vm.salvar(db, {"mensagem": "{programa} a R$ {preco}"})
    assert vm.montar_resposta([tabela["Smiles"]], vm.configuracao(db)) == "Smiles a R$ 20,40"


@pytest.mark.parametrize("texto, esperado", [
    ("Compro Smiles 100k", ["Smiles"]),
    ("COMPRO LATAM 50 mil urgente", ["LATAM Pass"]),
    ("Alguém vendendo latam?", ["LATAM Pass"]),
    ("Alguém com Smiles disponível?", ["Smiles"]),
    ("compro gol e latam", ["Smiles", "LATAM Pass"]),
    ("Compro milhas 200k", ["Smiles", "LATAM Pass"]),  # sem programa: oferece todos
    ("Compro 200k", None),  # sem programa nem "milhas": não sabe o que é
    ("compro interline  244k  2 cpf  13", None),  # produto que o robô não conhece
    ("Compro e vendo milhas", None),  # anúncio
    ("Vendo Smiles 17,50", None),
    ("Tenho 300k latam pra vender", None),
    ("compro passagem para Lisboa", None),  # passagem, não milhas
    ("Compro AA 100k", None),  # programa que o robô não vende: não oferece os outros
    ("Bom dia grupo", None),
    # o formato dos grupos de compradores, sem "compro"
    ("Smiles\n258K\n02 CPFs\nR$ 15", ["Smiles"]),
    ("LATAM 100k 1 cpf", ["LATAM Pass"]),
    ("Smiles 258.000 milhas\nR$15,50", ["Smiles"]),
    ("Vendo\nSmiles\n258K\nR$ 15", None),  # quem vende
    ("Smiles 258K disponíveis\nR$ 17", None),  # quem tem
    ("Smiles com 20% de bônus até 10/12", None),  # notícia
    ("Promoção Smiles 100k por R$ 1.500", None),
    ("AA\n100K\n2 CPFs\nR$ 30", None),  # programa que o robô não vende
    ("258K 2 CPFs R$ 15", None),  # sem "compro", precisa do programa
    # exemplos reais dos grupos (09/12)
    ("Latam (voo quarta)\n86.5k\n01 cpf\nR$ 25", ["LATAM Pass"]),
    ("Azul LIMINAR\n141.6k\nR$15\n\nVoo daqui 15 dias.", None),  # Azul fora desta lista: não oferece os outros
    ("compro smiles\n150k\n2 cpf\n16", ["Smiles"]),
    ("COMPRO LATAM\n250K\n3 CPFS", ["LATAM Pass"]),
    ("Vendo 1 voucher rt azul 28 dias\nPara cadastro\nFaz carnaval\n1400,00\nCom Rondônia", None),
    ("26,00", None),  # a resposta de um vendedor
    ("15,50 Liminar / 14,50 normal 1 CPF", None),
    ("Julia Sudeli\n26,5", None),
])
def test_le_pedidos_de_compra(texto, esperado):
    assert vm.ler_pedido(texto, ["Smiles", "LATAM Pass"]) == esperado


@pytest.mark.parametrize("texto, quantidade, cpfs, oferta", [
    ("Smiles\n258K\n02 CPFs\nR$ 15", 258_000, 2, 15.0),
    ("LATAM\n100k\n1 CPF\nR$ 25,50", 100_000, 1, 25.5),
    ("Smiles 1,5kk 4 cpfs", 1_500_000, 4, None),
    ("Compro Smiles 100 mil pago 16", 100_000, None, 16.0),
    ("cpf: 3 latam 80k valor 27", 80_000, 3, 27.0),
    ("Compro Smiles", None, None, None),
    ("compro smiles\n150k\n2 cpf\n16", 150_000, 2, 16.0),  # o valor sozinho na última linha
    ("compro smiles 150k 2 cpf 16", 150_000, 2, 16.0),  # ou no fim da mensagem
    ("Compro smiles\n30,4k\n1cpf\n16,5", 30_400, 1, 16.5),
    ("Latam (voo quarta)\n86.5k\n01 cpf\nR$ 25", 86_500, 1, 25.0),
    ("Compro Latam\n138.942\n3 Adultos e 1 bebê\nR$ 24,00", 138_942, 4, 24.0),  # passageiros contam como CPFs
    ("Compro Smiles 100k 2", 100_000, None, None),  # 2 não é preço
    # 17/12: o valor seguido de outra coisa não era lido, e o robô respondia abaixo do que o comprador ofereceu
    ("compro smiles 100k 16 reais", 100_000, None, 16.0),
    ("compro 100k smiles 16/k", 100_000, None, 16.0),
    ("compro smiles 100k 16,00 no pix", 100_000, None, 16.0),
    ("compro smiles 100k 16,00 2cpf", 100_000, 2, 16.0),
    ("compro 100k smiles 16 1cpf", 100_000, 1, 16.0),
    ("compro smiles 100k 2 cpfs 16,00 pagamento na hora", 100_000, 2, 16.0),
    ("compro smiles 100k 17 voo dia 20", 100_000, None, 17.0),
    ("compro smiles 100k para dia 20", 100_000, None, None),  # data não é preço
    ("compro smiles 100k voo 20 de janeiro", 100_000, None, None),
    ("compro smiles 100k pagamento em 30 dias", 100_000, None, None),
    ("compro smiles 100k chamar 85 99999-1234", 100_000, None, None),
])
def test_le_quantidade_cpfs_e_oferta(texto, quantidade, cpfs, oferta):
    pedido = vm.ler_pedido_completo(texto, ["Smiles", "LATAM Pass"])
    assert (pedido.quantidade, pedido.cpfs, pedido.oferta) == (quantidade, cpfs, oferta)
    assert (vm.milheiros(258_000), vm.milheiros(1_500), vm.milheiros(1_500_000)) == ("258K", "1,5K", "1,5 mi")
    azul = vm.ler_pedido_completo("Azul LIMINAR\n141.6k\nR$15\n\nVoo daqui 15 dias.", ["Azul Fidelidade"])
    assert (azul.programas, azul.quantidade, azul.oferta) == (["Azul Fidelidade"], 141_600, 15.0)


def test_formato_dos_compradores_e_estoque(db):
    _estoque(db)  # Smiles: 150K com custo + 30K sem custo + 50K a receber = 230K
    db.add(GrupoCompradores(identificador="@compradores"))
    db.commit()
    vm.salvar(db, {"ligado": "1", "fora": "Azul Fidelidade"})
    falso = TelegramFalso()
    falso.grupos["@compradores"] = [Msg(1, "bom dia", 11)]
    _rodada(db, falso)  # 1ª leitura
    falso.grupos["@compradores"] += [
        Msg(2, "Smiles\n258K\n02 CPFs\nR$ 15", 10, autor=Pessoa(10, "Ana")),  # mais do que a agência tem
        Msg(3, "Smiles\n200K\n02 CPFs\nR$ 15", 11, autor=Pessoa(11, "Bruno")),  # paga menos: responde mesmo assim
    ]
    _rodada(db, falso)
    assert falso.enviadas == [("@compradores", "19,04", 3)]
    sem, com = db.query(RespostaVendaMilhas).order_by(RespostaVendaMilhas.id).all()
    assert sem.situacao == "pulada" and sem.motivo == "sem milhas: pediu 258K, Smiles tem 230K"
    assert (com.situacao, com.quantidade, com.cpfs, com.oferta) == ("enviada", 200_000, 2, 15.0)

    # "compro milhas 200k" sem programa: responde só com os programas que têm as milhas
    falso.grupos["@compradores"].append(Msg(4, "Compro milhas 200k", 12, autor=Pessoa(12, "Caio")))
    _rodada(db, falso)
    assert falso.enviadas[-1] == ("@compradores", "19,04", 4)

    # a mesma pessoa pede de novo, logo depois: responde de novo (quantas vezes for preciso)
    falso.grupos["@compradores"] += [Msg(2001, "compro smiles\n100k\n1 cpf\n16", 11, autor=Pessoa(11, "Bruno")),
                                     Msg(2002, "compro latam 20k", 11, autor=Pessoa(11, "Bruno"))]
    _rodada(db, falso)
    assert falso.enviadas[-2:] == [("@compradores", "19,04", 2001), ("@compradores", "28,00", 2002)]

    # pediu mais do que o sistema tem: 500K de LATAM com 450K disponíveis (o reservado pelo colaborador não conta)
    _conta(db, "Gil", "LATAM Pass", 430_000, 9000.0, saldo_reservado=20_000)  # LATAM: 40K + 410K livres = 450K
    falso.grupos["@compradores"] += [Msg(2101, "Compro LATAM\n500K\n2 CPFs\nR$ 25", 31, autor=Pessoa(31, "Rui")),
                                     Msg(2102, "Compro LATAM\n450K\n2 CPFs\nR$ 25", 32, autor=Pessoa(32, "Tati"))]
    _rodada(db, falso)
    sem_latam = db.query(RespostaVendaMilhas).filter_by(mensagem_id=2101).one()
    assert sem_latam.situacao == "pulada" and sem_latam.motivo == "sem milhas: pediu 500K, LATAM Pass tem 450K"
    assert db.query(RespostaVendaMilhas).filter_by(mensagem_id=2102).one().situacao == "enviada"
    assert [e[2] for e in falso.enviadas].count(2101) == 0


# ---------------------------------------------------------------- o robô com um Telegram de mentira


@dataclass
class Pessoa:
    id: int
    first_name: str = ""
    last_name: str = ""
    username: str | None = None
    bot: bool = False
    access_hash: int | None = None


@dataclass
class Msg:
    id: int
    message: str
    sender_id: int
    date: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    reply_to_msg_id: int | None = None
    out: bool = False
    autor: Pessoa | None = None

    async def get_sender(self):
        return self.autor


@dataclass
class Grupo:
    identificador: str
    title: str


@dataclass
class Dialogo:
    entity: Pessoa
    date: datetime
    is_user: bool = True


class TelegramFalso:
    def __init__(self):
        self.grupos: dict[str, list[Msg]] = {}
        self.privado: dict[int, list[Msg]] = {}
        self.enviadas: list[tuple[str, str, int]] = []
        self.dialogos: list[Dialogo] = []
        self.pedidos_de_conversas: list = []
        self.proximo_id = 1000
        self.recusar: set = set()  # pessoas que não aceitam mensagem no privado

    async def get_me(self):
        return Pessoa(999, "Agência")

    async def get_dialogs(self, limit=None):
        self.pedidos_de_conversas.append(limit)
        return self.dialogos[:limit] if limit else self.dialogos

    async def get_entity(self, ident):
        return Grupo(ident, "Compradores de Milhas")

    async def iter_messages(self, alvo, min_id=0, limit=100):
        lista = self.grupos.get(alvo.identificador, []) if isinstance(alvo, Grupo) else self.privado.get(alvo.id, [])
        for m in sorted((m for m in lista if m.id > min_id), key=lambda m: -m.id)[:limit]:
            yield m

    async def send_message(self, alvo, texto, reply_to=None):
        if not isinstance(alvo, Grupo):  # no privado de alguém (InputPeerUser, @ ou id)
            pessoa = getattr(alvo, "user_id", alvo)
            if pessoa in self.recusar:
                raise type("UserPrivacyRestrictedError", (Exception,), {})("privacidade")
            self.proximo_id += 1
            self.enviadas.append((f"user:{pessoa}", texto, reply_to))
            enviada = Msg(self.proximo_id, texto, 999, out=True)
            self.privado.setdefault(pessoa, []).append(enviada)
            return enviada
        self.proximo_id += 1
        self.enviadas.append((alvo.identificador, texto, reply_to))
        enviada = Msg(self.proximo_id, texto, 999, out=True)
        self.grupos.setdefault(alvo.identificador, []).append(enviada)
        return enviada


def _rodada(db, telegram_falso):
    return asyncio.run(telegram_vendas.rodada(db, telegram_falso))


def test_robo_responde_com_o_preco_e_avisa_quem_quer_comprar(db):
    _estoque(db)
    db.add(GrupoCompradores(identificador="@compradores"))
    db.commit()
    vm.salvar(db, {"ligado": "1", "fora": "Azul Fidelidade", "minutos_grupo": "1"})  # com intervalo no grupo
    assert vm.pronto_para_rodar(db)
    falso = TelegramFalso()
    joao = Pessoa(10, "João", "Silva", "joaosilva")
    falso.grupos["@compradores"] = [Msg(1, "Compro Smiles 100k", 10, autor=joao), Msg(2, "bom dia", 11)]

    # primeira leitura: só marca onde parou (não responde o que já estava lá)
    resumo = _rodada(db, falso)
    assert falso.enviadas == [] and resumo["respondidas"] == 0
    grupo = db.query(GrupoCompradores).one()
    assert grupo.nome == "Compradores de Milhas" and grupo.ultima_leitura and not grupo.ultimo_erro

    velho = datetime.now(timezone.utc) - timedelta(hours=2)
    falso.grupos["@compradores"] += [
        Msg(3, "Compro Smiles 100k", 10, autor=joao),
        Msg(4, "Vendo Smiles 17,50", 12, autor=Pessoa(12, "Vendedor")),
        Msg(5, "compro LATAM 30k", 13, autor=Pessoa(13, "Maria")),  # mesmo grupo, logo depois: espera o intervalo
        Msg(6, "Compro smiles", 14, date=velho, autor=Pessoa(14, "Atrasado")),  # pedido velho: sem resposta
        Msg(7, "Compro Azul 30k", 15, autor=Pessoa(15, "Leo")),  # programa que o robô não vende agora
    ]
    resumo = _rodada(db, falso)
    assert falso.enviadas == [("@compradores", "19,04", 3)]
    assert (resumo["pedidos"], resumo["respondidas"], resumo["puladas"]) == (2, 1, 1)
    enviada, pulada = db.query(RespostaVendaMilhas).order_by(RespostaVendaMilhas.id).all()
    assert (enviada.situacao, enviada.autor_nome, enviada.autor_usuario, enviada.resposta_id) == (
        "enviada", "João Silva", "joaosilva", 1001)
    assert pulada.situacao == "pulada" and "menos de 1 min" in pulada.motivo and pulada.programas == "LATAM Pass"
    assert enviada.link is None or "compradores/3" in enviada.link

    # quem responde ao preço no grupo e quem chama no privado viram interessados (o resto do privado, não)
    agora = datetime.now(timezone.utc) + timedelta(seconds=5)
    falso.grupos["@compradores"].append(Msg(1002, "quero 50k, me chama", 20, reply_to_msg_id=1001,
                                            autor=Pessoa(20, "Paula", username="paulamilhas")))
    falso.privado = {10: [Msg(1, "oi, fecho as 100k", 10, date=agora)],
                     30: [Msg(1, "bom dia, tudo bem?", 30, date=agora)],
                     31: [Msg(1, "quanto o milheiro da smiles?", 31, date=agora)]}
    falso.dialogos = [Dialogo(joao, agora), Dialogo(Pessoa(30, "Primo"), agora),
                      Dialogo(Pessoa(31, "Rui", username="rui"), agora),
                      Dialogo(Pessoa(40, "Antigo"), agora - timedelta(days=3))]
    resumo = _rodada(db, falso)
    assert resumo["interessados"] == 3 and len(falso.enviadas) == 1
    assert set(falso.pedidos_de_conversas) == {20}  # só as conversas recentes, nunca a lista inteira
    interessados = {i.autor_nome: i for i in db.query(InteressadoMilhas).all()}
    assert set(interessados) == {"Paula", "João Silva", "Rui"}
    assert interessados["Paula"].origem == "grupo" and interessados["Paula"].link_conversa == "https://t.me/paulamilhas"
    assert interessados["João Silva"].origem == "privado" and interessados["Rui"].programas == "Smiles"
    assert vm.novos_interessados(db) == 3

    # mensagem nova da mesma pessoa soma ao interessado ainda sem atendimento
    falso.privado[10].append(Msg(2, "pode ser pix?", 10, date=agora + timedelta(seconds=1)))
    _rodada(db, falso)
    joao_interessado = db.query(InteressadoMilhas).filter_by(autor_id=10).one()
    assert joao_interessado.texto == "oi, fecho as 100k\npode ser pix?"


def test_endereco_do_grupo_guardado():
    from telethon.tl.types import InputPeerChannel, InputPeerChat

    texto = telegram_vendas._guardar_peer(InputPeerChannel(1234567890, -987654321))
    assert texto == "canal:1234567890:-987654321"
    assert telegram_vendas._ler_peer(texto) == InputPeerChannel(1234567890, -987654321)
    assert telegram_vendas._ler_peer(telegram_vendas._guardar_peer(InputPeerChat(42))) == InputPeerChat(42)
    assert telegram_vendas._ler_peer("lixo:1") is None and telegram_vendas._ler_peer(None) is None


def test_robo_roda_a_cada_30_segundos_e_dentro_da_leitura(db, monkeypatch):
    from app import coleta

    assert coleta.telegram_vendas_intervalo() == 30
    chamadas = []

    async def rodada_falsa(db_, client, conta=1):
        chamadas.append(client)
        return {"lidas": 0, "pedidos": 0, "respondidas": 0, "puladas": 0, "interessados": 0, "erros": []}

    monkeypatch.setattr(telegram_vendas, "rodada", rodada_falsa)
    monkeypatch.setattr(telegram_vendas, "_ultima_vez", {})
    asyncio.run(telegram_vendas.vender_se_for_hora("conexão da leitura"))
    assert chamadas == []  # robô desligado: nada
    db.add(GrupoCompradores(identificador="@compradores"))
    db.commit()
    vm.salvar(db, {"ligado": "1"})
    monkeypatch.setattr(telegram_vendas, "_ultima_vez", {})
    asyncio.run(telegram_vendas.vender_se_for_hora("conexão da leitura"))
    asyncio.run(telegram_vendas.vender_se_for_hora("conexão da leitura"))  # menos de 30 s depois: espera
    assert chamadas == ["conexão da leitura"] and vm.ultima_rodada(db)["respondidas"] == 0
    # a leitura das promoções com o Telegram não trava o robô por causa do Google Flights (outra trava)
    assert coleta._trava is not coleta._trava_telegram


def test_limites_contra_spam(db):
    db.add(GrupoCompradores(identificador="@a"))
    db.commit()
    padrao = vm.configuracao(db)
    assert (padrao["minutos_grupo"], padrao["respostas_hora"]) == ("0", "60")  # responde todo pedido
    gravar_estado(db, "venda_milhas:intervalo_grupo", "1")  # os limites antigos ficam para trás
    assert vm.configuracao(db)["minutos_grupo"] == "0"
    agora = datetime.now()
    db.add(RespostaVendaMilhas(grupo_id=1, autor_id=10, situacao="enviada", criado_em=agora - timedelta(seconds=20)))
    db.commit()
    assert vm.motivo_para_pular(db, 1, padrao, agora) is None  # a mesma pessoa, logo depois: responde de novo
    conf = {**padrao, "respostas_hora": "2", "minutos_grupo": "5"}
    assert vm.motivo_para_pular(db, 1, conf, agora) == "respondeu neste grupo há menos de 5 min"
    db.add(RespostaVendaMilhas(grupo_id=1, autor_id=21, situacao="enviada", criado_em=agora - timedelta(minutes=10)))
    db.commit()
    assert vm.motivo_para_pular(db, 1, conf, agora) == "limite de 2 respostas por hora"


@pytest.fixture
def site(db):
    db.add(Usuario(nome="Rafa Emissor", login="rafa", senha_hash=gerar_hash_senha("senha-do-rafa"), papel="emissor"))
    db.commit()
    with TestClient(app) as cliente:
        cliente.post("/login", data={"login": "admin", "senha": "admin123"})
        yield cliente


def test_tela_da_venda_de_milhas(db, site):
    _estoque(db)
    vm.registrar_interessado(db, "privado", 10, "João Silva", "joaosilva", "quero 100k de smiles", programas=["Smiles"])
    tela = site.get("/venda-milhas")
    assert tela.status_code == 200 and 'value="19.04"' in tela.text and "João Silva" in tela.text
    assert "<pre>19,04</pre>" in tela.text and "quem pede Smiles" in tela.text  # exemplo de resposta
    assert "Venda de milhas" in site.get("/manager").text and '<span class="contador">1</span>' in tela.text

    site.post("/venda-milhas/configuracao", data={"ligado": "1", "margem": "15", "mensagem": "{programa} a R$ {preco}",
                                                    "vender": ["Smiles"], "minutos_grupo": "10", "respostas_hora": "40",
                                                    "dia": ["0", "1", "2", "3", "4"],
                                                    "programa_margem": ["Smiles", "LATAM Pass", "Azul Fidelidade"],
                                                    "margem_programa": ["10", "12", ""],
                                                    "hora_inicio": "08:00", "hora_fim": "18:00",
                                                    "horarios_tabela": "9h e 15h"})
    conf = vm.configuracao(db)
    assert (conf["ligado"], conf["margem"], conf["minutos_grupo"], conf["respostas_hora"]) == ("1", "15", "10", "40")
    assert (conf["dias"], conf["hora_inicio"], conf["hora_fim"], conf["horarios_tabela"]) == (
        "0,1,2,3,4", "08:00", "18:00", "09:00, 15:00")
    assert "segunda a sexta, das 08:00 às 18:00 · tabela às 09:00, 15:00" in site.get("/venda-milhas").text
    assert vm.programas_fora(conf) == {"LATAM Pass", "Azul Fidelidade"}
    assert vm.margens(conf) == {"Smiles": 10, "LATAM Pass": 12}
    tela = site.get("/venda-milhas").text
    assert "Smiles a R$ 18,70" in tela  # 17 × 1,10 (a margem do programa, não a padrão de 15%)
    assert 'placeholder="15"' in tela and 'value="25.30"' in tela  # Azul sem margem própria: 22 × 1,15
    registro = db.query(RegistroAcesso).filter_by(acao="venda_milhas").one()
    assert "Smiles 10%" in registro.detalhe and "LATAM Pass 12%" in registro.detalhe

    site.post("/venda-milhas/grupos", data={"identificador": "https://t.me/compradoresmilhas"})
    assert db.query(GrupoCompradores).one().identificador == "@compradoresmilhas" and vm.pronto_para_rodar(db)

    interessado = db.query(InteressadoMilhas).one()
    site.post(f"/venda-milhas/interessados/{interessado.id}", data={"situacao": "atendido"})
    db.refresh(interessado)
    assert interessado.situacao == "atendido" and interessado.atendido_por == "Administrador"
    assert vm.novos_interessados(db) == 0

    # o emissor não vê custos: não vê a venda de milhas
    with TestClient(app) as emissor:
        emissor.post("/login", data={"login": "rafa", "senha": "senha-do-rafa"})
        assert emissor.get("/venda-milhas").status_code == 403
        assert "/venda-milhas" not in emissor.get("/manager").text


def test_preco_digitado_ou_pela_margem(db, site):
    """Na tabela de preços dá para mudar a margem (o preço acompanha) ou o preço (fica fixo; a margem acompanha)."""
    _estoque(db)  # custo médio: Smiles 17, LATAM 25, Azul 22
    _conta(db, "Eva", "Livelo", 20_000, 0.0)  # sem custo: só vende com preço digitado

    def linhas(*valores):  # (programa, margem, preço, modo, margem de antes, preço de antes)
        campos = ("programa_margem", "margem_programa", "preco_programa", "modo_programa", "margem_antes", "preco_antes")
        return {campo: [linha[i] for linha in valores] for i, campo in enumerate(campos)}

    def postar(*valores):
        site.post("/venda-milhas/configuracao", data={"ligado": "1", "margem": "12",
                                                        "vender": ["Smiles", "LATAM Pass", "Azul Fidelidade", "Livelo"],
                                                        **linhas(*valores)})
        return {p.programa: p for p in vm.tabela_precos(db)}

    # a tela marcou o que mudou: Smiles pelo preço (fixo), LATAM pela margem, Livelo (sem custo) pelo preço
    tabela = postar(("Smiles", "17.6", "20", "preco", "", "19.04"), ("LATAM Pass", "20", "30.00", "margem", "", "28.00"),
                    ("Azul Fidelidade", "", "24.64", "", "", "24.64"), ("Livelo", "", "30", "preco", "", ""))
    smiles, latam, azul, livelo = (tabela[p] for p in ("Smiles", "LATAM Pass", "Azul Fidelidade", "Livelo"))
    assert (smiles.preco, smiles.preco_fixo, smiles.margem) == (20.0, True, 17.6)  # 20 ÷ 17 = +17,6%
    assert (latam.preco, latam.preco_fixo, latam.margem) == (30.0, False, 20)
    assert (azul.preco, azul.preco_fixo) == (24.64, False)
    assert (livelo.preco, livelo.preco_fixo, livelo.custo_medio) == (30.0, True, None)
    assert vm.montar_resposta([smiles], vm.configuracao(db)) == "20,00"

    # o custo muda: o preço fixo fica, o da margem acompanha
    _conta(db, "Gil", "Smiles", 50_000, 1000.0)
    _conta(db, "Gil", "LATAM Pass", 40_000, 1400.0)
    tabela = {p.programa: p for p in vm.tabela_precos(db)}
    assert tabela["Smiles"].preco == 20.0 and tabela["LATAM Pass"].preco == 36.0  # LATAM: 30 × 1,20

    # sem ajuda da tela (sem modo): compara com os valores de antes; sem mudança, o preço fixo continua
    tabela = postar(("Smiles", "11.1", "20.00", "", "11.1", "20.00"), ("LATAM Pass", "20", "36.00", "", "20", "36.00"),
                    ("Azul Fidelidade", "", "24.64", "", "", "24.64"), ("Livelo", "", "32", "", "", "30.00"))
    assert tabela["Smiles"].preco_fixo and tabela["LATAM Pass"].margem == 20 and tabela["Livelo"].preco == 32.0

    # apagar o preço (ou mexer na margem) volta para custo + margem
    tabela = postar(("Smiles", "10", "", "preco", "11.1", "20.00"), ("LATAM Pass", "20", "36.00", "", "20", "36.00"),
                    ("Azul Fidelidade", "", "24.64", "", "", "24.64"), ("Livelo", "", "", "preco", "", "32.00"))
    assert (tabela["Smiles"].preco_fixo, tabela["Smiles"].margem) == (False, 10)
    assert tabela["Livelo"].preco is None and not tabela["Livelo"].preco_fixo
    tela = site.get("/venda-milhas").text
    assert 'name="preco_programa"' in tela and "sem custo: digite o preço" in tela


# ---------------------------------------------------------------- dias, horário e tabela nos horários

SEGUNDA = datetime(2026, 12, 7, 10, 0)  # 07/12/2026 é segunda-feira


def test_dias_e_horario_do_robo(db):
    conf = vm.configuracao(db)
    assert vm.no_horario(conf, SEGUNDA) and vm.descrever_horario(conf) == "todos os dias, o dia todo"
    vm.salvar(db, {"dias": "0,1,2,3,4", "hora_inicio": "8h", "hora_fim": "18:30"})
    conf = vm.configuracao(db)
    assert vm.descrever_horario(conf) == "segunda a sexta, das 08:00 às 18:30"
    assert vm.no_horario(conf, SEGUNDA) and not vm.no_horario(conf, SEGUNDA.replace(hour=7, minute=59))
    assert vm.no_horario(conf, SEGUNDA.replace(hour=18, minute=30))
    assert not vm.no_horario(conf, SEGUNDA + timedelta(days=5))  # sábado
    # passando da meia-noite: vale o dia em que a janela começou
    vm.salvar(db, {"dias": "4", "hora_inicio": "20:00", "hora_fim": "02:00"})
    conf = vm.configuracao(db)
    sexta = SEGUNDA + timedelta(days=4)
    assert vm.no_horario(conf, sexta.replace(hour=23)) and vm.no_horario(conf, (sexta + timedelta(days=1)).replace(hour=1))
    assert not vm.no_horario(conf, sexta.replace(hour=1)) and not vm.no_horario(conf, sexta.replace(hour=19))
    assert vm.descrever_horario(conf) == "sexta, das 20:00 às 02:00"
    vm.salvar(db, {"dias": "", "hora_inicio": "lixo"})  # nada marcado volta para todos os dias
    assert vm.dias(vm.configuracao(db)) == list(range(7)) and vm.configuracao(db)["hora_inicio"] == "00:00"


def test_horario_de_cada_dia_da_semana(db, site):
    """Cada dia com o seu horário: segunda a sexta das 9 às 18, sábado das 8 às 12, domingo não responde."""
    dados = {"ligado": "1", "margem": "12", "dia": ["0", "1", "2", "3", "4", "5"]}
    for d in range(7):
        dados[f"inicio_{d}"], dados[f"fim_{d}"] = ("08:00", "12:00") if d == 5 else ("09:00", "18:00")
    site.post("/venda-milhas/configuracao", data=dados)
    conf = vm.configuracao(db)
    assert vm.janelas(conf) == {0: ("09:00", "18:00"), 1: ("09:00", "18:00"), 2: ("09:00", "18:00"),
                                3: ("09:00", "18:00"), 4: ("09:00", "18:00"), 5: ("08:00", "12:00")}
    assert vm.descrever_horario(conf) == "segunda a sexta, das 09:00 às 18:00 · sábado, das 08:00 às 12:00"
    sabado, domingo = SEGUNDA + timedelta(days=5), SEGUNDA + timedelta(days=6)
    assert vm.no_horario(conf, sabado.replace(hour=11)) and not vm.no_horario(conf, sabado.replace(hour=13))
    assert vm.no_horario(conf, SEGUNDA.replace(hour=17)) and not vm.no_horario(conf, SEGUNDA.replace(hour=8, minute=30))
    assert not vm.no_horario(conf, domingo.replace(hour=10)) and vm.dias(conf) == [0, 1, 2, 3, 4, 5]

    # a tela mostra um dia por linha, com o horário de cada um; domingo desmarcado ("não responde")
    tela = site.get("/venda-milhas").text
    assert 'name="inicio_5" value="08:00"' in tela and 'name="fim_5" value="12:00"' in tela
    assert re.search(r'<div class="vm-dia desligado">\s*<label class="chip-check"><input form="precos" type="checkbox" name="dia" value="6"', tela)
    assert "sábado, das 08:00 às 12:00" in tela

    # sexta à noite passando da meia-noite: vale até a madrugada de sábado
    dados["inicio_4"], dados["fim_4"] = "20:00", "02:00"
    site.post("/venda-milhas/configuracao", data=dados)
    conf = vm.configuracao(db)
    assert vm.no_horario(conf, sabado.replace(hour=1)) and vm.no_horario(conf, sabado.replace(hour=9))

    # nenhum dia marcado: todos os dias, cada um com o horário da linha
    site.post("/venda-milhas/configuracao", data={k: v for k, v in dados.items() if k != "dia"})
    assert vm.dias(vm.configuracao(db)) == list(range(7))


def test_tabela_nos_horarios(db):
    vm.salvar(db, {"dias": "0,2", "horarios_tabela": "9h, 15:00, 9:00"})
    conf = vm.configuracao(db)
    assert conf["horarios_tabela"] == "09:00, 15:00"
    assert vm.tabela_na_hora(db, conf, SEGUNDA.replace(hour=8, minute=59)) is None
    hora = vm.tabela_na_hora(db, conf, SEGUNDA.replace(hour=9, minute=10))
    assert hora == SEGUNDA.replace(hour=9, minute=0)
    vm.marcar_tabela(db, hora)
    assert vm.tabela_na_hora(db, conf, SEGUNDA.replace(hour=9, minute=11)) is None  # uma vez por horário
    assert vm.tabela_na_hora(db, conf, SEGUNDA.replace(hour=15, minute=45)) is None  # passou de 30 min: perdeu
    assert vm.tabela_na_hora(db, conf, SEGUNDA.replace(hour=15, minute=5)) == SEGUNDA.replace(hour=15)
    assert vm.tabela_na_hora(db, conf, (SEGUNDA + timedelta(days=1)).replace(hour=9, minute=5)) is None  # terça: não


def test_robo_fora_do_horario_e_tabela_nos_grupos(db):
    _estoque(db)
    db.add(GrupoCompradores(identificador="@compradores"))
    db.commit()
    agora = datetime.now()
    outros_dias = ",".join(str(d) for d in range(7) if d != agora.weekday())
    vm.salvar(db, {"ligado": "1", "fora": "Azul Fidelidade", "dias": outros_dias})
    falso = TelegramFalso()
    falso.grupos["@compradores"] = [Msg(1, "bom dia", 11)]
    _rodada(db, falso)  # 1ª leitura
    falso.grupos["@compradores"].append(Msg(2, "Compro Smiles 100k", 10, autor=Pessoa(10, "João")))
    _rodada(db, falso)
    assert falso.enviadas == []
    pulada = db.query(RespostaVendaMilhas).one()
    assert pulada.situacao == "pulada" and pulada.motivo.startswith("fora do horário (")

    # no dia e no horário da tabela: posta em cada grupo (não é resposta a ninguém) e quem responde vira interessado
    vm.salvar(db, {"dias": "0,1,2,3,4,5,6", "horarios_tabela": agora.strftime("%H:%M")})
    resumo = asyncio.run(telegram_vendas.rodada(db, falso, agora=agora + timedelta(seconds=30)))
    assert resumo["tabelas"] == 1
    assert falso.enviadas == [("@compradores", "Smiles: 19,04\nLATAM Pass: 28,00", None)]
    tabela = db.query(RespostaVendaMilhas).filter(RespostaVendaMilhas.texto.like("Tabela das%")).one()
    assert tabela.situacao == "enviada" and tabela.resposta_id == 1001
    asyncio.run(telegram_vendas.rodada(db, falso, agora=agora + timedelta(seconds=60)))
    assert len(falso.enviadas) == 1  # o mesmo horário não posta de novo
    falso.grupos["@compradores"].append(Msg(1002, "quero a smiles", 21, reply_to_msg_id=1001, autor=Pessoa(21, "Bia")))
    _rodada(db, falso)
    assert db.query(InteressadoMilhas).filter_by(autor_id=21).one().origem == "grupo"


# ---------------------------------------------------------------- grupos ao vivo: lendo e quantos achou

def test_painel_ao_vivo_dos_grupos(db, site):
    _estoque(db)
    db.add_all([GrupoCompradores(identificador="@compradores"),
                GrupoCompradores(identificador="@parado", nome="Grupo pausado", ativo=False)])
    db.commit()
    vm.salvar(db, {"ligado": "1", "fora": "Azul Fidelidade"})
    painel = {g["identificador"]: g for g in vm.painel(db)["grupos"]}
    assert painel["@compradores"]["situacao"] == "começando a ler" and painel["@parado"]["situacao"] == "pausado"

    falso = TelegramFalso()
    falso.grupos["@compradores"] = [Msg(1, "bom dia", 11)]
    _rodada(db, falso)  # 1ª leitura: só marca onde parou
    g = vm.painel(db)["grupos"][0]
    assert (g["situacao"], g["pulsando"], g["lidas"], g["pedidos_hoje"], g["ha_texto"]) == ("lendo", True, 0, 0, "agora")

    falso.grupos["@compradores"] += [Msg(2, "Compro Smiles 100k", 10, autor=Pessoa(10, "João")),
                                     Msg(3, "bom dia pessoal", 11), Msg(4, "compro LATAM 50k", 13, autor=Pessoa(13, "Maria"))]
    _rodada(db, falso)
    g = vm.painel(db)["grupos"][0]
    # a última leitura: 3 mensagens novas (a resposta do robô não conta), 2 pedidos; hoje: 2 pedidos, 1 respondido
    assert (g["lidas"], g["pedidos_ultima"], g["pedidos_hoje"], g["respondidos_hoje"]) == (3, 2, 2, 1)

    falso.grupos["@compradores"].append(Msg(1002, "quero, me chama", 20, reply_to_msg_id=1001, autor=Pessoa(20, "Paula")))
    _rodada(db, falso)
    g = vm.painel(db)["grupos"][0]
    assert (g["lidas"], g["pedidos_ultima"], g["interessados_hoje"]) == (1, 0, 1)
    assert db.query(InteressadoMilhas).one().grupo_id == g["id"]

    # sem ler há minutos: parado; fora do horário: lê, mas não pulsa; com erro e com o robô desligado
    grupo = db.query(GrupoCompradores).filter_by(identificador="@compradores").one()
    assert vm.painel(db, agora=grupo.ultima_leitura + timedelta(minutes=5))["grupos"][0]["situacao"] == "parado"
    assert vm.painel(db, agora=grupo.ultima_leitura + timedelta(minutes=2))["grupos"][0]["ha_texto"] == "há 2 min"
    outros_dias = ",".join(str(d) for d in range(7) if d != datetime.now().weekday())
    vm.salvar(db, {"dias": outros_dias})
    g = vm.painel(db)["grupos"][0]
    assert g["situacao"] == "lendo · fora do horário" and not g["pulsando"]
    grupo.ultimo_erro = "o grupo não existe mais"
    db.commit()
    assert vm.painel(db)["grupos"][0]["situacao"] == "com erro"
    vm.salvar(db, {"ligado": "0"})
    assert {g["situacao"] for g in vm.painel(db)["grupos"]} == {"robô desligado"}

    # a tela mostra os números e pergunta o painel sozinha
    vm.salvar(db, {"ligado": "1", "dias": "0,1,2,3,4,5,6"})
    grupo.ultimo_erro = None
    db.commit()
    tela = site.get("/venda-milhas").text
    assert 'data-campo="pedidos_hoje">2<' in tela and 'data-campo="interessados_hoje">1<' in tela
    assert "nenhum pedido" in tela and "/venda-milhas/painel" in tela and "lendo" in tela
    resposta = site.get("/venda-milhas/painel").json()
    assert resposta["ligado"] and resposta["novos"] == 1 and resposta["grupos"][0]["respondidos_hoje"] == 1
    with TestClient(app) as emissor:  # quem não vê custos não vê o painel
        emissor.post("/login", data={"login": "rafa", "senha": "senha-do-rafa"})
        assert emissor.get("/venda-milhas/painel").status_code == 403


# ---------------------------------------------------------------- precificação de cada grupo


def test_precificacao_do_grupo(db, site):
    def grupo(passo=None, arredondar=None, ajuste=None):
        return GrupoCompradores(identificador="@x", passo_preco=passo, arredondar=arredondar, ajuste_preco=ajuste)

    assert vm.preco_no_grupo(12.20, grupo(0.25)) == 12.25  # de R$ 0,25 em R$ 0,25, para cima (padrão)
    assert vm.preco_no_grupo(12.20, grupo(0.25, "baixo")) == 12.0
    assert vm.preco_no_grupo(12.20, grupo(0.25, "proximo")) == 12.25 and vm.preco_no_grupo(12.10, grupo(0.25, "proximo")) == 12.0
    assert vm.preco_no_grupo(12.25, grupo(0.25)) == 12.25  # já é múltiplo: fica
    assert vm.preco_no_grupo(19.04, grupo(0.25, ajuste=0.5)) == 19.75 and vm.preco_no_grupo(19.04, grupo()) == 19.04
    assert vm.descrever_precificacao(grupo(0.25, ajuste=-0.3)) == "de R$ 0,25 em R$ 0,25, para cima · − R$ 0,30"

    _estoque(db)
    db.add_all([GrupoCompradores(identificador="@quarto"), GrupoCompradores(identificador="@livre")])
    db.commit()
    quarto = db.query(GrupoCompradores).filter_by(identificador="@quarto").one()
    site.post(f"/venda-milhas/grupos/{quarto.id}/precificacao", data={"passo": "0.25", "arredondar": "cima", "ajuste": ""})
    db.refresh(quarto)
    assert (quarto.passo_preco, quarto.arredondar, quarto.ajuste_preco) == (0.25, "cima", None)
    tela = site.get("/venda-milhas").text
    assert "Preço neste grupo:</span> de R$ 0,25 em R$ 0,25, para cima" in tela and "→ <b>R$ 19,25</b>" in tela

    # o robô responde com o preço do grupo (19,04 vira 19,25 no grupo que só aceita de 0,25 em 0,25)
    vm.salvar(db, {"ligado": "1", "fora": "Azul Fidelidade", "horarios_tabela": ""})
    falso = TelegramFalso()
    falso.grupos = {"@quarto": [Msg(1, "oi", 11)], "@livre": [Msg(1, "oi", 11)]}
    _rodada(db, falso)
    falso.grupos["@quarto"].append(Msg(2, "Compro Smiles 100k", 10, autor=Pessoa(10, "Ana")))
    falso.grupos["@livre"].append(Msg(2, "Compro Smiles 100k", 12, autor=Pessoa(12, "Bia")))
    _rodada(db, falso)
    assert sorted(falso.enviadas) == [("@livre", "19,04", 2), ("@quarto", "19,25", 2)]

    # a tabela nos horários também sai com o preço de cada grupo
    agora = datetime.now()
    vm.salvar(db, {"horarios_tabela": agora.strftime("%H:%M")})
    asyncio.run(telegram_vendas.rodada(db, falso, agora=agora + timedelta(seconds=30)))
    assert ("@quarto", "Smiles: 19,25\nLATAM Pass: 28,00", None) in falso.enviadas
    assert ("@livre", "Smiles: 19,04\nLATAM Pass: 28,00", None) in falso.enviadas


# ---------------------------------------------------------------- conversa com o comprador pelo MVO


def test_conversa_com_o_comprador_pelo_mvo(db, site):
    from app.models_mvo import CompradorMilhas, MensagemCompradorMilhas

    _estoque(db)
    db.add(GrupoCompradores(identificador="@compradores", nome="Balcão"))
    db.commit()
    vm.salvar(db, {"ligado": "1", "fora": "Azul Fidelidade"})
    falso = TelegramFalso()
    ana = Pessoa(10, "Ana", "Souza", "anamilhas", access_hash=555)
    falso.grupos["@compradores"] = [Msg(1, "bom dia", 11)]
    _rodada(db, falso)
    falso.grupos["@compradores"].append(Msg(2, "Smiles\n100k\n1 CPF\nR$ 16", 10, autor=ana))
    _rodada(db, falso)

    # o pedido e o preço do robô abrem o histórico; a conversa só aparece quando ela responde
    comprador = db.query(CompradorMilhas).one()
    assert (comprador.autor_id, comprador.nome, comprador.access_hash, comprador.conversa) == (10, "Ana Souza", 555, False)
    assert [(m.de, m.texto) for m in comprador.mensagens] == [("comprador", "Smiles\n100k\n1 CPF\nR$ 16"), ("robo", "19,04")]
    assert vm.conversas(db) == [] and vm.conversas(db, todas=True) == [comprador]

    falso.grupos["@compradores"].append(Msg(3, "vamos, me chama", 10, reply_to_msg_id=1001, autor=ana))
    _rodada(db, falso)
    db.refresh(comprador)
    assert comprador.conversa and vm.nao_lidas(db) == {comprador.id: 1} and vm.para_o_menu(db) == 2  # cartão + conversa
    tela = site.get("/venda-milhas/conversas").text
    assert "vamos, me chama" in tela and "Robô · no grupo Balcão" in tela and vm.nao_lidas(db) == {}  # abriu: lida
    assert "Responder pelo MVO" in site.get("/venda-milhas").text

    # escrito no MVO: fica "enviando" e o robô manda no privado dela (pelo endereço guardado)
    r = site.post("/venda-milhas/conversas/10/enviar", data={"texto": "Pode emitir! Me passa os dados", "onde": "privado"},
                  headers={"x-requested-with": "fetch"})
    assert r.status_code == 200 and r.json()["mensagem"]["situacao"] == "pendente" and vm.tem_pendentes(db)
    _rodada(db, falso)
    assert falso.enviadas[-1] == ("user:10", "Pode emitir! Me passa os dados", None)
    enviada = db.query(MensagemCompradorMilhas).filter_by(de="agencia").one()
    assert (enviada.situacao, enviada.telegram_id, enviada.enviado_por) == ("enviada", 1002, "Administrador")

    # no grupo: vai em resposta à última mensagem dela lá
    site.post("/venda-milhas/conversas/10/enviar", data={"texto": "Te chamei no privado", "onde": "grupo"},
              headers={"x-requested-with": "fetch"})
    _rodada(db, falso)
    assert falso.enviadas[-1] == ("@compradores", "Te chamei no privado", 3)

    # o privado entra na conversa: o que ela manda e o que a agência responde pelo celular (sem repetir o do MVO)
    depois = datetime.now(timezone.utc) + timedelta(seconds=5)
    falso.privado[10] += [Msg(2001, "Ana Souza, CPF 000", 10, date=depois, autor=ana),
                          Msg(2002, "recebido, emitindo", 999, out=True, date=depois)]
    falso.dialogos = [Dialogo(ana, depois)]
    _rodada(db, falso)
    textos = [(m.de, m.onde, m.texto) for m in db.query(MensagemCompradorMilhas).order_by(MensagemCompradorMilhas.id)]
    assert textos[-2:] == [("comprador", "privado", "Ana Souza, CPF 000"), ("agencia", "privado", "recebido, emitindo")]
    assert sum(1 for t in textos if t[2] == "Pode emitir! Me passa os dados") == 1
    novas = site.get(f"/venda-milhas/conversas/10/novas?depois={enviada.id}&vendo=1").json()
    assert [m["texto"] for m in novas["mensagens"]][-1] == "recebido, emitindo" and novas["estados"]

    # quem não aceita mensagem no privado: "não enviada", com o motivo, e dá para mandar no grupo
    falso.recusar.add(10)
    site.post("/venda-milhas/conversas/10/enviar", data={"texto": "Conseguiu?", "onde": "privado"})
    _rodada(db, falso)
    falhou = db.query(MensagemCompradorMilhas).filter_by(texto="Conseguiu?").one()
    assert falhou.situacao == "falhou" and "responda no grupo" in falhou.erro
    r = site.post(f"/venda-milhas/conversas/mensagens/{falhou.id}/reenviar", data={"onde": "grupo"})
    assert r.json()["mensagem"]["onde"] == "grupo"
    db.expire_all()  # (o site mexeu no banco por outra sessão)
    _rodada(db, falso)
    assert falso.enviadas[-1] == ("@compradores", "Conseguiu?", 3)

    # com o robô desligado, a mensagem do MVO ainda sai (só os envios)
    vm.salvar(db, {"ligado": "0"})
    falso.recusar.clear()
    site.post("/venda-milhas/conversas/10/enviar", data={"texto": "Emitido!", "onde": "privado"})
    asyncio.run(telegram_vendas.rodada(db, falso, so_envios=True))
    assert falso.enviadas[-1] == ("user:10", "Emitido!", None)

    with TestClient(app) as emissor:  # quem não vê custos não vê as conversas
        emissor.post("/login", data={"login": "rafa", "senha": "senha-do-rafa"})
        assert emissor.get("/venda-milhas/conversas").status_code == 403
        assert emissor.post("/venda-milhas/conversas/10/enviar", data={"texto": "x"}).status_code == 403


def test_responder_o_comprador_conta_como_atendido(db, site):
    """Respondeu pelo MVO ou pelo Telegram no celular: o cartão sai de "Querem comprar" como atendido, com quem
    respondeu. Se o comprador escreve depois da resposta, o cartão continua esperando."""
    from app.models_mvo import InteressadoMilhas

    _estoque(db)
    db.add(GrupoCompradores(identificador="@compradores", nome="Balcão"))
    db.commit()
    vm.salvar(db, {"ligado": "1"})
    falso = TelegramFalso()
    ana = Pessoa(10, "Ana", "Souza", "anamilhas", access_hash=555)
    falso.grupos["@compradores"] = [Msg(1, "bom dia", 11)]
    _rodada(db, falso)
    falso.grupos["@compradores"].append(Msg(2, "Smiles\n100k\n1 CPF\nR$ 16", 10, autor=ana))
    _rodada(db, falso)
    falso.grupos["@compradores"].append(Msg(3, "vamos, me chama", 10, reply_to_msg_id=1001, autor=ana))
    _rodada(db, falso)
    cartao = db.query(InteressadoMilhas).filter_by(autor_id=10).one()
    assert cartao.situacao == "novo" and vm.para_o_menu(db) >= 1

    # pelo MVO: na hora de mandar, já conta como atendido (com o nome de quem respondeu)
    site.post("/venda-milhas/conversas/10/enviar", data={"texto": "Pode emitir!", "onde": "privado"},
              headers={"x-requested-with": "fetch"})
    db.expire_all()
    cartao = db.get(InteressadoMilhas, cartao.id)
    assert (cartao.situacao, cartao.atendido_por) == ("atendido", "Administrador · respondeu pelo MVO")
    assert "Atendido · Administrador · respondeu pelo MVO" in site.get("/venda-milhas").text
    _rodada(db, falso)  # o robô manda; nada volta para "novo"
    assert db.get(InteressadoMilhas, cartao.id).situacao == "atendido"

    # pelo celular: a Bia chama no privado e a agência responde no Telegram do celular
    bia = Pessoa(20, "Bia", "Lima", "bialima", access_hash=777)
    depois = datetime.now(timezone.utc) + timedelta(seconds=5)
    falso.privado[20] = [Msg(3001, "oi, quero comprar 50k smiles", 20, date=depois, autor=bia)]
    falso.dialogos = [Dialogo(bia, depois)]
    _rodada(db, falso)
    cartao_bia = db.query(InteressadoMilhas).filter_by(autor_id=20).one()
    assert cartao_bia.situacao == "novo"
    mais_tarde = depois + timedelta(seconds=5)
    falso.privado[20].append(Msg(3002, "Oi Bia! Fica R$ 19,04 o milheiro", 999, out=True, date=mais_tarde))
    falso.dialogos = [Dialogo(bia, mais_tarde)]
    _rodada(db, falso)
    db.expire_all()
    cartao_bia = db.get(InteressadoMilhas, cartao_bia.id)
    assert (cartao_bia.situacao, cartao_bia.atendido_por) == ("atendido", "respondeu pelo Telegram")

    # o Caio escreve e a agência responde, mas ele manda outra mensagem depois: o cartão continua esperando
    caio = Pessoa(30, "Caio", "Reis", "caioreis", access_hash=888)
    ainda = mais_tarde + timedelta(seconds=5)
    falso.privado[30] = [Msg(4001, "tem latam? quero 80k", 30, date=ainda, autor=caio),
                         Msg(4002, "Tem sim, já te passo", 999, out=True, date=ainda),
                         Msg(4003, "e o valor?", 30, date=ainda, autor=caio)]
    falso.dialogos = [Dialogo(caio, ainda)]
    _rodada(db, falso)
    assert db.query(InteressadoMilhas).filter_by(autor_id=30).one().situacao == "novo"


def test_milhas_a_venda_digitadas(db, site):
    """Na tabela dá para mudar a quantidade de milhas que o robô vende (vazio: o estoque do sistema)."""
    _estoque(db)
    _conta(db, "Gil", "LATAM Pass", 410_000, 9000.0)  # LATAM no sistema: 40K + 410K = 450K
    db.add(GrupoCompradores(identificador="@compradores"))
    db.commit()

    def postar(latam):
        site.post("/venda-milhas/configuracao", data={
            "ligado": "1", "margem": "12", "vender": ["Smiles", "LATAM Pass"],
            "programa_margem": ["Smiles", "LATAM Pass", "Azul Fidelidade"], "margem_programa": ["", "", ""],
            "quantidade_programa": ["", latam, ""]})
        return {p.programa: p for p in vm.tabela_precos(db)}

    assert [vm.ler_mil(x) for x in ("10", "23,68", "86.5", "1500", "10k", "10.000", "300000", "")] == [
        10_000, 23_680, 86_500, 1_500_000, 10_000, 10_000, 300_000, None]  # os campos de milhas são em mil
    tabela = postar("600")  # tem mais chegando: o robô pode vender 600 mil
    assert (tabela["LATAM Pass"].estoque_sistema, tabela["LATAM Pass"].estoque) == (450_000, 600_000)
    assert tabela["Smiles"].quantidade_fixa is None and tabela["Smiles"].estoque == 230_000
    tela = site.get("/venda-milhas").text
    assert 'value="600"' in tela and 'placeholder="450"' in tela and "sistema: 450K" in tela  # campos em mil

    falso = TelegramFalso()
    falso.grupos["@compradores"] = [Msg(1, "oi", 11)]
    _rodada(db, falso)
    falso.grupos["@compradores"].append(Msg(2, "Compro LATAM\n500K\n2 CPFs\nR$ 25", 10, autor=Pessoa(10, "Ana")))
    _rodada(db, falso)
    assert falso.enviadas == [("@compradores", "24,89", 2)]  # 500K cabe nos 600K digitados (custo 22,22 + 12%)

    postar("300.000")  # só quer vender 300K: pedido de 400K fica sem resposta
    falso.grupos["@compradores"].append(Msg(3, "Compro LATAM\n400K\n1 CPF", 12, autor=Pessoa(12, "Bia")))
    _rodada(db, falso)
    assert len(falso.enviadas) == 1
    pulada = db.query(RespostaVendaMilhas).filter_by(mensagem_id=3).one()
    assert pulada.motivo == "sem milhas: pediu 400K, LATAM Pass tem 300K"

    postar("")  # apagou: volta o estoque do sistema
    assert vm.quantidades(vm.configuracao(db)) == {}
    assert db.query(RegistroAcesso).filter(RegistroAcesso.detalhe.like("%LATAM Pass 300K à venda%")).count() == 1


# ---------------------------------------------------------------- personalizações: quando o robô responde


def test_personalizacoes_pelo_que_o_pedido_diz(db, site):
    from app.models_mvo import RegraVendaMilhas

    _estoque(db)  # Smiles 19,04 · LATAM 28,00 · Azul 24,64 (230K, 40K e 20K)
    _conta(db, "Gil", "Azul Fidelidade", 900_000, 19800.0)  # Azul com milhas para os pedidos grandes
    db.add(GrupoCompradores(identificador="@compradores"))
    db.commit()
    vm.salvar(db, {"ligado": "1"})

    def regra(**campos):
        site.post("/venda-milhas/regras", data={k: v for k, v in campos.items()})

    regra(programa="Azul Fidelidade", tem="azul viagens", acao="responde", preco="14.5")  # Azul: só Azul Viagens
    regra(programa="Azul Fidelidade", tem="liminar", acao="nao_responde")
    regra(programa="LATAM Pass", cpfs_max="2", acao="responde")  # LATAM: só até 2 CPFs
    regras = db.query(RegraVendaMilhas).order_by(RegraVendaMilhas.id).all()
    assert [vm.descrever_regra(r) for r in regras] == ["com “azul viagens”", "com “liminar”", "até 2 CPFs"]
    assert regras[0].preco == 14.5 and regras[1].preco is None
    tela = site.get("/venda-milhas").text
    assert "Quando responder · Azul Fidelidade" in tela and "R$ 14,50" in tela and "2 regras" in tela

    falso = TelegramFalso()
    falso.grupos["@compradores"] = [Msg(1, "oi", 11)]
    _rodada(db, falso)
    pedidos = ["Compro azul viagens\n650k\n13", "Compro Azul\n100k\n1 CPF\nR$ 15",
               "Azul viagens LIMINAR\n141.6k\nR$15", "Compro LATAM\n30k\n2 CPFs", "Compro LATAM\n30k\n3 CPFs",
               "Compro LATAM 30k", "Smiles\n100k\n02 CPFs\nR$ 15"]
    falso.grupos["@compradores"] += [Msg(10 + i, t, 100 + i, autor=Pessoa(100 + i, f"P{i}")) for i, t in enumerate(pedidos)]
    _rodada(db, falso)
    respondidos = {m: t for _, t, m in falso.enviadas}
    assert respondidos == {10: "14,50", 13: "28,00", 16: "19,04"}  # Azul Viagens (preço próprio), LATAM 2 CPFs, Smiles
    motivos = {r.mensagem_id: r.motivo for r in db.query(RespostaVendaMilhas).filter_by(situacao="pulada")}
    assert motivos[11] == "personalização: Azul Fidelidade só responde com “azul viagens”"
    assert motivos[12] == "personalização: Azul Fidelidade não responde com “liminar”"
    assert motivos[14] == motivos[15] == "personalização: LATAM Pass só responde até 2 CPFs"  # 3 CPFs; sem dizer os CPFs

    # pausar a regra: volta a responder
    site.post(f"/venda-milhas/regras/{regras[2].id}/alternar")
    falso.grupos["@compradores"].append(Msg(30, "Compro LATAM\n30k\n3 CPFs", 130, autor=Pessoa(130, "Q")))
    _rodada(db, falso)
    assert falso.enviadas[-1] == ("@compradores", "28,00", 30)

    # regra de um grupo só vale nele; excluir remove
    outro = GrupoCompradores(identificador="@outro")
    db.add(outro)
    db.commit()
    regra(programa="Smiles", acao="nao_responde", grupo_id=str(outro.id))
    so_outro = db.query(RegraVendaMilhas).filter_by(programa="Smiles").one()
    pedido = vm.ler_pedido_completo("Compro Smiles 100k", ["Smiles"])
    assert vm.aplicar_regras([so_outro], "Compro Smiles 100k", pedido, ["Smiles"], outro)[0] == []
    assert vm.aplicar_regras([so_outro], "Compro Smiles 100k", pedido, ["Smiles"], None)[0] == ["Smiles"]
    site.post(f"/venda-milhas/regras/{so_outro.id}/excluir")
    assert db.query(RegraVendaMilhas).filter_by(programa="Smiles").count() == 0
    with TestClient(app) as emissor:
        emissor.post("/login", data={"login": "rafa", "senha": "senha-do-rafa"})
        assert emissor.post("/venda-milhas/regras", data={"programa": "Smiles"}).status_code == 403


def test_maximo_de_milhas_por_pedido(db, site):
    """Limite por pedido: o comprador quer 30K, o limite é 20K: o robô não manda a mensagem."""
    _estoque(db)  # Smiles: 230K no estoque
    db.add(GrupoCompradores(identificador="@compradores"))
    db.commit()
    site.post("/venda-milhas/configuracao", data={
        "ligado": "1", "margem": "12", "vender": ["Smiles", "LATAM Pass"],
        "programa_margem": ["Smiles", "LATAM Pass", "Azul Fidelidade"], "margem_programa": ["", "", ""],
        "quantidade_programa": ["", "", ""], "maximo_programa": ["20", "", ""]})  # em mil, sem escrever o K
    tabela = {p.programa: p for p in vm.tabela_precos(db)}
    assert tabela["Smiles"].maximo_pedido == 20_000 and tabela["LATAM Pass"].maximo_pedido is None
    tela = site.get("/venda-milhas").text
    assert 'value="20"' in tela and "acima: sem resposta" in tela  # em mil

    falso = TelegramFalso()
    falso.grupos["@compradores"] = [Msg(1, "oi", 11)]
    _rodada(db, falso)
    falso.grupos["@compradores"] += [Msg(2, "Compro Smiles\n30k\n1 CPF\n16", 10, autor=Pessoa(10, "Ana")),
                                     Msg(3, "Compro Smiles\n20k\n1 CPF\n16", 12, autor=Pessoa(12, "Bia")),
                                     Msg(4, "Compro Smiles", 13, autor=Pessoa(13, "Caio")),  # sem quantidade: responde
                                     Msg(5, "compro milhas 30k", 14, autor=Pessoa(14, "Dani"))]  # LATAM serve (40K)
    _rodada(db, falso)
    assert [(m, t) for _, t, m in falso.enviadas] == [(3, "19,04"), (4, "19,04"), (5, "28,00")]
    acima = db.query(RespostaVendaMilhas).filter_by(mensagem_id=2).one()
    assert acima.situacao == "pulada" and acima.motivo == "acima do limite: pediu 30K, Smiles até 20K por pedido"
    registro = db.query(RegistroAcesso).filter(RegistroAcesso.detalhe.like("%Smiles até 20K por pedido%")).count()
    assert registro == 1


def test_preco_por_quantidade(db, site):
    """Em pedidos grandes o preço baixa: acima de tantas milhas o preço fica X, abaixo de tantas fica Y."""
    from app.models_mvo import RegraVendaMilhas

    _estoque(db)  # Smiles: 19,04 na tabela, 230K no estoque
    db.add(GrupoCompradores(identificador="@compradores"))
    db.commit()
    vm.salvar(db, {"ligado": "1"})
    site.post("/venda-milhas/regras", data={"programa": "Smiles", "milhas_min": "100k", "acao": "preco", "preco": "17.50"})
    site.post("/venda-milhas/regras", data={"programa": "Smiles", "milhas_min": "200k", "acao": "preco", "preco": "16.80"})
    site.post("/venda-milhas/regras", data={"programa": "Smiles", "milhas_max": "20k", "acao": "preco", "preco": "20.50"})
    site.post("/venda-milhas/regras", data={"programa": "Smiles", "acao": "preco", "preco": ""})  # sem preço: recusa
    assert db.query(RegraVendaMilhas).count() == 3
    tela = site.get("/venda-milhas").text
    assert "Preço por quantidade · Smiles" in tela and "3 faixas" in tela  # no submenu do programa

    falso = TelegramFalso()
    falso.grupos["@compradores"] = [Msg(1, "oi", 11)]
    _rodada(db, falso)
    pedidos = ["Compro Smiles\n15k\n1 CPF", "Compro Smiles\n50k\n1 CPF", "Compro Smiles\n120k\n1 CPF",
               "Compro Smiles\n220k\n2 CPFs", "Compro Smiles"]
    falso.grupos["@compradores"] += [Msg(10 + i, t, 100 + i, autor=Pessoa(100 + i, f"P{i}")) for i, t in enumerate(pedidos)]
    _rodada(db, falso)
    # até 20K: 20,50 · no meio: o da tabela · a partir de 100K: 17,50 · a partir de 200K: 16,80 (a faixa mais alta)
    # · sem dizer a quantidade: o da tabela (e "Muda o preço" nunca deixa de responder)
    # (220K para 2 CPFs = 110K cada: faixa de 100K, 17,50 — os CPFs dividem)
    assert {m: t for _, t, m in falso.enviadas} == {10: "20,50", 11: "19,04", 12: "17,50", 13: "17,50", 14: "19,04"}


def test_faixas_de_preco_como_na_planilha(db, site):
    """As faixas da planilha: 10-20K R$ 27 · 21-29K R$ 26,50 · 30-49K R$ 26 · 50-70K R$ 25,50 · 71-99K R$ 25 ·
    100K ou mais R$ 24,50 (num grupo, ou em todos)."""
    from app.models_mvo import RegraVendaMilhas

    _estoque(db)
    _conta(db, "Gil", "LATAM Pass", 900_000, 22_000.0)
    db.add_all([GrupoCompradores(identificador="@asm", nome="ASM"), GrupoCompradores(identificador="@outro")])
    db.commit()
    asm = db.query(GrupoCompradores).filter_by(identificador="@asm").one()
    vm.salvar(db, {"ligado": "1"})
    # como na planilha, em mil (sem escrever o K): de 10 até 20 → R$ 27,00 ... 100 ou mais → R$ 24,50
    planilha = {"faixa_de": ["10", "21", "30", "50", "71", "100", ""], "faixa_ate": ["20", "29", "49", "70", "99", "", ""],
                "faixa_preco": ["27,00", "26,50", "26", "25.50", "25", "24,50", ""]}
    site.post("/venda-milhas/faixas", data={"programa": "LATAM Pass", "grupo_id": str(asm.id), **planilha})
    assert vm.faixas(db) == {f"LATAM Pass|{asm.id}": [
        [10_000, 20_000, 27.0], [21_000, 29_000, 26.5], [30_000, 49_000, 26.0], [50_000, 70_000, 25.5],
        [71_000, 99_000, 25.0], [100_000, None, 24.5]]}
    tela = site.get("/venda-milhas").text
    # no submenu "Personalizar" do programa: as faixas (por grupo) vão para os campos de/até/preço
    assert "Preço por quantidade · LATAM Pass" in tela and "6 faixas" in tela
    assert f'&#34;{asm.id}&#34;: [[10000, 20000, 27.0]' in tela or f'"{asm.id}": [[10000, 20000, 27.0]' in tela
    assert "a partir de 10K milhas" not in tela

    falso = TelegramFalso()
    falso.grupos = {"@asm": [Msg(1, "oi", 11)], "@outro": [Msg(1, "oi", 11)]}
    _rodada(db, falso)
    pedidos = {2: "Compro LATAM\n15k\n1 CPF", 3: "Compro LATAM\n23,68k\n1 CPF", 4: "Compro LATAM\n46k\n1 CPF",
               5: "Compro LATAM\n93k\n2 CPFs", 6: "Compro LATAM\n699k\n2 CPFs", 7: "Compro LATAM\n5k\n1 CPF",
               8: "Compro LATAM\n20,5k\n1 CPF", 9: "Compro LATAM\n99,5k\n1 CPF",
               10: "Latam\n120K\n5 CPFs", 11: "Compro LATAM\n120K", 12: "Compro LATAM\n250K\n3 CPFs"}
    for i, texto in pedidos.items():
        falso.grupos["@asm"].append(Msg(i, texto, 100 + i, autor=Pessoa(100 + i, f"P{i}")))
    falso.grupos["@outro"].append(Msg(2, "Compro LATAM\n93k\n2 CPFs", 200, autor=Pessoa(200, "Fora")))
    _rodada(db, falso)
    no_asm = {m: t for g, t, m in falso.enviadas if g == "@asm"}
    tabela = vm.dinheiro({p.programa: p for p in vm.tabela_precos(db)}["LATAM Pass"].preco)
    # 5K: abaixo da 1ª faixa (tabela) · 20,5K e 99,5K: no vão entre duas faixas, vale a de baixo
    # os CPFs dividem: 120K para 5 CPFs = 24K cada → faixa 21–29 (26,50), não a de 100K (24,50); sem CPFs, o total;
    # 250K para 3 CPFs = 83,3K cada → faixa 71–99 (25,00)
    # (93K para 2 CPFs = 46,5K cada: faixa 30–49, 26,00; 699K para 2 CPFs = 349,5K cada: 100K ou mais, 24,50)
    assert no_asm == {2: "27,00", 3: "26,50", 4: "26,00", 5: "26,00", 6: "24,50", 7: tabela, 8: "27,00", 9: "25,00",
                      10: "26,50", 11: "24,50", 12: "25,00"}
    por_cpf = vm.ler_pedido_completo("Latam\n120K\n5 CPFs", ["LATAM Pass"])
    assert (por_cpf.quantidade, vm.milhas_por_cpf(por_cpf)) == (120_000, 24_000)  # o estoque continua contando 120K
    assert "24K por CPF" in site.get("/venda-milhas").text  # em "Pedidos que o robô viu"
    assert [t for g, t, _ in falso.enviadas if g == "@outro"] == [tabela]  # as faixas são só do grupo ASM

    # salvar de novo troca as faixas; sem linhas, tira
    site.post("/venda-milhas/faixas", data={"programa": "LATAM Pass", "grupo_id": str(asm.id),
                                             "faixa_de": ["50"], "faixa_ate": [""], "faixa_preco": ["25"]})
    assert vm.faixas(db) == {f"LATAM Pass|{asm.id}": [[50_000, None, 25.0]]}
    site.post("/venda-milhas/faixas", data={"programa": "LATAM Pass", "grupo_id": str(asm.id),
                                             "faixa_de": [""], "faixa_ate": [""], "faixa_preco": [""]})
    assert vm.faixas(db) == {} and db.query(RegraVendaMilhas).count() == 0


def test_avisos_de_quem_quer_comprar(db, site):
    """O aviso com som: quem quer comprar (cartão novo), mensagem nova na conversa e, se pedido, os pedidos que o
    robô respondeu; só o que veio depois do último aviso, uma vez por pessoa."""
    comeco = site.get("/venda-milhas/avisos").json()
    assert comeco["eventos"] == [] and comeco["contador"] == 0 and comeco["desde"]
    antes = datetime.now() - timedelta(seconds=5)
    vm.registrar_interessado(db, "grupo", 10, "João Silva", "joaosilva", "Pode emitir 120K Smiles", grupo_nome="Compradores BR",
                             programas=["Smiles"])
    maria = vm.comprador_de(db, 20, "Maria", "maria")
    maria.conversa = True
    vm.anotar(db, maria, "comprador", "Pode emitir para 2 CPFs?", telegram_id=555)
    joao = vm.comprador_de(db, 10, "João Silva", "joaosilva")
    joao.conversa = True
    vm.anotar(db, joao, "comprador", "Smiles 120K", telegram_id=556)  # o João já está no aviso do cartão novo
    db.add(RespostaVendaMilhas(grupo_nome="Compradores BR", autor_id=30, autor_nome="Carlos", texto="Smiles\n258K",
                               programas="Smiles", situacao="enviada"))
    db.commit()
    eventos = vm.avisos(db, antes)
    assert [(e["tipo"], e["nome"]) for e in eventos] == [("novo", "João Silva"), ("mensagem", "Maria")]
    novo = eventos[0]
    assert novo["detalhe"] == "Smiles · respondeu no grupo Compradores BR" and novo["texto"] == "Pode emitir 120K Smiles"
    assert novo["link"] == "/venda-milhas/conversas?c=10" and eventos[1]["link"] == "/venda-milhas/conversas?c=20"
    com_pedidos = vm.avisos(db, antes, com_pedidos=True)
    assert com_pedidos[-1]["tipo"] == "pedido" and com_pedidos[-1]["nome"] == "Carlos"
    assert len({e["chave"] for e in com_pedidos}) == 3

    # pela tela: o mesmo, com o contador do menu; depois do último aviso, nada de novo
    r = site.get("/venda-milhas/avisos", params={"desde": antes.isoformat(timespec="seconds"), "pedidos": "1"}).json()
    assert len(r["eventos"]) == 3 and r["contador"] >= 2
    # a próxima consulta repete o último minuto e meio (a tela não avisa a mesma chave duas vezes)
    assert antes.replace(microsecond=0) <= datetime.fromisoformat(r["desde"]) <= datetime.now()
    repetidos = site.get("/venda-milhas/avisos", params={"desde": r["desde"], "pedidos": "1"}).json()["eventos"]
    assert {e["chave"] for e in repetidos} <= {e["chave"] for e in r["eventos"]}
    futuro = (datetime.now() + timedelta(seconds=2)).isoformat()
    assert site.get("/venda-milhas/avisos", params={"desde": futuro}).json()["eventos"] == []
    # mais uma mensagem no cartão de quem ainda espera (sem conversa aberta no MVO)
    vm.registrar_interessado(db, "privado", 40, "Ana", "ana", "quero latam", programas=["LATAM Pass"])
    cartao = vm.interessado_aberto(db, 40)
    cartao.criado_em = datetime.now() - timedelta(minutes=5)
    db.commit()
    depois = datetime.now()
    vm.registrar_interessado(db, "privado", 40, "Ana", "ana", "50 mil, 1 CPF")
    db.commit()
    mais = vm.avisos(db, depois)
    assert [(e["tipo"], e["detalhe"], e["texto"]) for e in mais] == [("mensagem", "mandou outra mensagem", "50 mil, 1 CPF")]
    # o script dos avisos vai em todas as telas de quem vê a Venda de milhas
    assert "/static/avisos.js" in site.get("/venda-milhas").text and "data-avisos-config" in site.get("/venda-milhas").text


def _aparelho_fake():
    """Um 'navegador' de mentira: as chaves que o aparelho manda na inscrição e o que ele faz ao receber (RFC 8291)."""
    import base64
    import os as _os

    from cryptography.hazmat.primitives import hashes, hmac, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    privada = ec.generate_private_key(ec.SECP256R1())
    publica = privada.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    auth = _os.urandom(16)
    b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()  # noqa: E731

    def mac(chave, dados):
        h = hmac.HMAC(chave, hashes.SHA256())
        h.update(dados)
        return h.finalize()

    def abrir(corpo: bytes) -> bytes:
        sal, rs, tamanho = corpo[:16], int.from_bytes(corpo[16:20], "big"), corpo[20]
        do_servidor = corpo[21:21 + tamanho]
        assert rs == 4096 and tamanho == 65
        compartilhado = privada.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), do_servidor))
        ikm = mac(mac(auth, compartilhado), b"WebPush: info\x00" + publica + do_servidor + b"\x01")
        prk = mac(sal, ikm)
        texto = AESGCM(mac(prk, b"Content-Encoding: aes128gcm\x00\x01")[:16]).decrypt(
            mac(prk, b"Content-Encoding: nonce\x00\x01")[:12], corpo[21 + tamanho:], None)
        assert texto.endswith(b"\x02")
        return texto[:-1]

    return {"p256dh": b64(publica), "auth": b64(auth)}, abrir


def test_aviso_no_aparelho_cifrado_e_assinado(db):
    """A notificação vai cifrada para o aparelho (só ele lê) e assinada com a chave do MVO (o serviço confere)."""
    import base64
    import json

    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

    from app.mvo import avisos_aparelho as aa

    chaves, abrir = _aparelho_fake()
    mensagem = {"titulo": "Quer comprar milhas: João", "corpo": "Smiles · “120K, 2 CPFs”"}
    corpo = aa.cifrar_mensagem(json.dumps(mensagem, ensure_ascii=False).encode(), chaves["p256dh"], chaves["auth"])
    assert json.loads(abrir(corpo)) == mensagem
    assert mensagem["corpo"].encode() not in corpo

    # a chave do MVO é gerada uma vez e guardada (cifrada); o cabeçalho VAPID confere com ela
    publica = aa.chave_publica(db)
    assert publica == aa.chave_publica(db) and len(base64.urlsafe_b64decode(publica + "=")) == 65
    cab = aa.cabecalho_vapid(db, "https://fcm.googleapis.com/fcm/send/abc:123")
    jwt, k = re.match(r"vapid t=([^,]+), k=(\S+)$", cab).groups()
    assert k == publica
    de = lambda t: base64.urlsafe_b64decode(t + "=" * (-len(t) % 4))  # noqa: E731
    cabecalho, dados, assinatura = jwt.split(".")
    claims = json.loads(de(dados))
    assert json.loads(de(cabecalho))["alg"] == "ES256" and claims["aud"] == "https://fcm.googleapis.com"
    assert claims["exp"] > datetime.now().timestamp() and claims["sub"]
    chave = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), de(publica))
    crua = de(assinatura)
    chave.verify(encode_dss_signature(int.from_bytes(crua[:32], "big"), int.from_bytes(crua[32:], "big")),
                 f"{cabecalho}.{dados}".encode(), ec.ECDSA(hashes.SHA256()))
    # só os serviços de notificação dos navegadores (nada de o servidor chamar endereço qualquer)
    assert aa.endereco_permitido("https://web.push.apple.com/QH5x") and aa.endereco_permitido("https://fcm.googleapis.com/x")
    assert not aa.endereco_permitido("http://fcm.googleapis.com/x") and not aa.endereco_permitido("https://127.0.0.1/x")
    assert not aa.endereco_permitido("https://fcm.googleapis.com.exemplo.com/x")


def test_aviso_no_aparelho_com_o_mvo_fechado(db, site, monkeypatch):
    """O celular se inscreve pela tela; quando alguém quer comprar, o servidor manda o aviso uma vez só para cada
    aparelho (pedidos respondidos só para quem pediu); aparelho que cancelou sai da lista."""
    import json

    import httpx

    from app.models_mvo import AparelhoAviso
    from app.mvo import avisos_aparelho as aa

    chaves, abrir = _aparelho_fake()
    assert len(site.get("/venda-milhas/avisos/chave").json()["chave"]) > 80
    celular = "https://fcm.googleapis.com/fcm/send/celular-1"
    r = site.post("/venda-milhas/avisos/aparelho", json={"endpoint": celular, **chaves, "nome": "Android · app do MVO"})
    assert r.json()["ok"] is True
    r = site.post("/venda-milhas/avisos/aparelho", json={"endpoint": "https://192.168.0.5/x", **chaves})
    assert r.status_code == 400 and r.json()["ok"] is False
    r = site.post("/venda-milhas/avisos/aparelho", json={"endpoint": celular, "p256dh": "abc", "auth": "x"})
    assert r.status_code == 400
    computador = "https://updates.push.services.mozilla.com/wpush/v2/pc-1"
    site.post("/venda-milhas/avisos/aparelho", json={"endpoint": computador, **chaves, "pedidos": True})
    assert db.query(AparelhoAviso).count() == 2

    recebidos = []

    def servico(pedido: httpx.Request) -> httpx.Response:
        assert pedido.headers["content-encoding"] == "aes128gcm" and pedido.headers["authorization"].startswith("vapid t=")
        recebidos.append((str(pedido.url), json.loads(abrir(pedido.content))))
        return httpx.Response(201)

    cliente = httpx.Client(transport=httpx.MockTransport(servico))
    assert aa.enviar_novos(db, cliente=cliente) == {"enviados": 0, "falhas": 0}  # primeira vez: daqui para frente
    vm.registrar_interessado(db, "grupo", 10, "João Silva", "joaosilva", "Pode emitir 120K Smiles", grupo_nome="Compradores BR",
                             programas=["Smiles"])
    db.add(RespostaVendaMilhas(grupo_nome="Compradores BR", autor_id=30, autor_nome="Carlos", texto="Smiles 258K",
                               programas="Smiles", situacao="enviada"))
    db.commit()
    assert aa.enviar_novos(db, cliente=cliente)["enviados"] == 3
    para_o_celular = [m for url, m in recebidos if url == celular]
    # como o cartão do MVO: o nome em cima, a mensagem dele e, embaixo, o que é e de onde veio
    assert [m["titulo"] for m in para_o_celular] == ["João Silva"]
    assert para_o_celular[0]["corpo"] == "Pode emitir 120K Smiles\nQuer comprar milhas · Smiles · respondeu no grupo Compradores BR"
    assert para_o_celular[0]["botao"] in ("Abrir a conversa", "Ver em Venda de milhas")
    assert para_o_celular[0]["link"] == "/venda-milhas#interessados" and para_o_celular[0]["tag"].startswith("mvo-i")
    assert sorted(m["tipo"] for url, m in recebidos if url == computador) == ["novo", "pedido"]
    # a mesma coisa não vai duas vezes
    recebidos.clear()
    assert aa.enviar_novos(db, cliente=cliente)["enviados"] == 0 and recebidos == []

    # avisos desligados no aparelho: não manda; aparelho que cancelou a inscrição (410) sai da lista
    site.post("/venda-milhas/avisos/aparelho", json={"endpoint": computador, **chaves, "ativo": False})
    respostas = iter([httpx.Response(410)])
    cliente = httpx.Client(transport=httpx.MockTransport(lambda pedido: next(respostas)))
    vm.registrar_interessado(db, "privado", 40, "Ana", "ana", "quero latam", programas=["LATAM Pass"])
    db.commit()
    assert aa.enviar_novos(db, cliente=cliente) == {"enviados": 0, "falhas": 1}
    assert [a.endpoint for a in db.query(AparelhoAviso)] == [computador]

    # botão "Enviar notificação de teste" e "Desativar"
    enviados = []
    monkeypatch.setattr(aa, "enviar", lambda db, aparelho, mensagem, cliente=None: enviados.append(mensagem) or None)
    assert site.post("/venda-milhas/avisos/aparelho/teste", json={"endpoint": computador}).json() == {"ok": True, "erro": None}
    assert enviados[0]["teste"] is True
    assert site.post("/venda-milhas/avisos/aparelho/teste", json={"endpoint": celular}).status_code == 404
    assert site.post("/venda-milhas/avisos/aparelho/sair", json={"endpoint": computador}).json()["ok"] is True
    assert db.query(AparelhoAviso).count() == 0
    # o service worker mostra o aviso e abre a conversa no clique; o painel tem as escolhas novas
    sw = site.get("/sw.js").text
    assert 'addEventListener("push"' in sw and 'addEventListener("notificationclick"' in sw
    tela = site.get("/venda-milhas").text
    assert 'data-aviso="sumir"' in tela and 'data-aviso="ligado"' in tela and "data-aviso-ativar" in tela


def test_nunca_responde_abaixo_do_valor_do_comprador(db, site):
    """10/12: "se o comprador oferecer a 28, não podemos abaixar o preço mesmo que o nosso seja menor"."""
    _estoque(db)  # Smiles R$ 19,04; LATAM R$ 28,00
    db.add_all([GrupoCompradores(identificador="@compradores"),
                GrupoCompradores(identificador="@quartos", passo_preco=0.25, arredondar="cima"),
                GrupoCompradores(identificador="@caro", ajuste_preco=2.5)])
    db.commit()
    vm.salvar(db, {"ligado": "1", "fora": "Azul Fidelidade"})
    assert vm.configuracao(db)["nao_baixar_oferta"] == "1"  # vem ligado
    falso = TelegramFalso()
    for g in ("@compradores", "@quartos", "@caro"):
        falso.grupos[g] = [Msg(1, "bom dia", 9)]
    _rodada(db, falso)  # 1ª leitura: só marca onde parou
    falso.grupos["@compradores"] += [
        Msg(2, "Smiles\n100K\n1 CPF\nR$ 21", 10, autor=Pessoa(10, "Ana")),  # paga mais que o nosso: vai o dele
        Msg(3, "Smiles\n100K\n1 CPF\nR$ 15", 11, autor=Pessoa(11, "Bia")),  # paga menos: vai o nosso
        Msg(4, "compro smiles\n100k\n1 cpf\n19,04", 12, autor=Pessoa(12, "Caio")),  # igual: o nosso
        Msg(5, "Smiles\n100K\n1 CPF\nR$ 250", 13, autor=Pessoa(13, "Dudu")),  # 250: leitura errada, o nosso
        Msg(6, "Compro milhas 30k pago 29", 14, autor=Pessoa(14, "Edu")),  # vários programas: cada um no seu
    ]
    falso.grupos["@quartos"].append(Msg(7, "Smiles\n100K\n1 CPF\nR$ 20,10", 15, autor=Pessoa(15, "Fê")))
    falso.grupos["@caro"].append(Msg(8, "Smiles\n100K\n1 CPF\nR$ 21", 16, autor=Pessoa(16, "Gil")))
    _rodada(db, falso)
    respostas = {msg: texto for _, texto, msg in falso.enviadas}
    assert respostas[2] == "21,00" and respostas[3] == "19,04" and respostas[4] == "19,04"
    assert respostas[5] == "19,04"
    # "compro milhas ... pago 29": LATAM (28,00) sobe para 29; para Smiles (19,04), 29 passa de 1,5× (28,56): o nosso
    assert respostas[6] == "Smiles: 19,04\nLATAM Pass: 29,00"
    assert respostas[7] == "20,10"  # o grupo arredonda o nosso para 19,25; o comprador paga 20,10: vai o dele
    assert respostas[8] == "21,54"  # o grupo soma R$ 2,50: o nosso (21,54) já é mais que os 21 dele
    notas = {r.mensagem_id: r.motivo for r in db.query(RespostaVendaMilhas)}
    assert notas[2] == "Smiles: pelo valor do comprador (o nosso era R$ 19,04)" and notas[3] is None
    assert "muito acima do nosso preço" in notas[5] and notas[8] is None

    # desligado na tela: volta a responder sempre com o nosso preço
    tela = site.get("/venda-milhas").text
    assert 'name="nao_baixar_oferta" value="1" checked' in tela and "pelo valor do comprador" in tela
    site.post("/venda-milhas/configuracao", data={"ligado": "1", "margem": "12", "vender": ["Smiles", "LATAM Pass"],
                                                    "programa_margem": ["Smiles", "LATAM Pass"],
                                                    "margem_programa": ["", ""]})
    assert vm.configuracao(db)["nao_baixar_oferta"] == "0"
    falso.grupos["@compradores"].append(Msg(9, "Smiles\n100K\n1 CPF\nR$ 21", 17, autor=Pessoa(17, "Hugo")))
    _rodada(db, falso)
    assert falso.enviadas[-1] == ("@compradores", "19,04", 9)


def test_regra_do_grupo_nunca_abaixo_do_valor_do_comprador(db, site):
    """11/12: "em alguns grupos os compradores enviam um valor e não podemos mandar um valor menor por regras do
    grupo": cada grupo pode exigir (mesmo com a opção geral desligada) ou liberar."""
    _estoque(db)  # Smiles R$ 19,04; LATAM R$ 28,00
    db.add_all([GrupoCompradores(identificador="@rigido"), GrupoCompradores(identificador="@livre"),
                GrupoCompradores(identificador="@comum")])
    db.commit()
    vm.salvar(db, {"ligado": "1", "fora": "Azul Fidelidade", "nao_baixar_oferta": "0"})  # geral: pode baixar
    rigido, livre = (db.query(GrupoCompradores).filter_by(identificador=i).one() for i in ("@rigido", "@livre"))

    # a tela do grupo salva a regra e ela aparece no botão "Preço neste grupo"
    site.post(f"/venda-milhas/grupos/{rigido.id}/precificacao", data={"passo": "", "arredondar": "cima",
                                                                       "ajuste": "", "oferta": "sempre"})
    site.post(f"/venda-milhas/grupos/{livre.id}/precificacao", data={"passo": "", "arredondar": "cima",
                                                                      "ajuste": "", "oferta": "livre"})
    db.refresh(rigido), db.refresh(livre)
    assert rigido.oferta_minima == "sempre" and livre.oferta_minima == "livre"
    assert vm.descrever_precificacao(rigido) == "nunca abaixo do valor do comprador"
    tela = site.get("/venda-milhas").text
    assert "nunca abaixo do valor do comprador" in tela and 'name="oferta"' in tela
    assert vm.respeita_oferta({"nao_baixar_oferta": "0"}, rigido)
    assert not vm.respeita_oferta({"nao_baixar_oferta": "1"}, livre)
    assert not vm.respeita_oferta({"nao_baixar_oferta": "0"}, None)

    falso = TelegramFalso()
    for g in ("@rigido", "@livre", "@comum"):
        falso.grupos[g] = [Msg(1, "bom dia", 9)]
    _rodada(db, falso)  # 1ª leitura: só marca onde parou
    falso.grupos["@rigido"] += [Msg(2, "Smiles\n100K\n1 CPF\nR$ 21", 10, autor=Pessoa(10, "Ana")),
                                Msg(3, "Smiles\n100K\n1 CPF\nR$ 250", 11, autor=Pessoa(11, "Bia"))]
    falso.grupos["@comum"].append(Msg(4, "Smiles\n100K\n1 CPF\nR$ 21", 12, autor=Pessoa(12, "Caio")))
    _rodada(db, falso)
    respostas = {msg: texto for _, texto, msg in falso.enviadas}
    assert respostas[2] == "21,00"  # regra do grupo: vai o valor dele, mesmo com a opção geral desligada
    assert 3 not in respostas  # 250 parece leitura errada: no grupo rígido, não responde (nem com o nosso)
    assert respostas[4] == "19,04"  # grupo sem regra própria: segue a geral (desligada)
    pulada = db.query(RespostaVendaMilhas).filter_by(mensagem_id=3).one()
    assert pulada.situacao == "pulada" and "não deixa responder abaixo" in pulada.motivo

    # com a geral ligada, o grupo liberado ainda responde com o nosso preço
    vm.salvar(db, {"nao_baixar_oferta": "1"})
    falso.grupos["@livre"].append(Msg(5, "Smiles\n100K\n1 CPF\nR$ 21", 13, autor=Pessoa(13, "Dudu")))
    _rodada(db, falso)
    assert falso.enviadas[-1] == ("@livre", "19,04", 5)

    # "geral" de novo: apaga a regra do grupo
    site.post(f"/venda-milhas/grupos/{rigido.id}/precificacao", data={"oferta": "geral"})
    db.refresh(rigido)
    assert rigido.oferta_minima is None and vm.descrever_precificacao(rigido) == ""


def test_emitido_responde_o_pedido_no_grupo(db, site):
    """10/12: "em certos grupos, depois de emitir para o comprador, é preciso responder a mensagem com 'emitido para
    @comprador'"."""
    from app.models_mvo import InteressadoMilhas, MensagemCompradorMilhas

    _estoque(db)
    balcao = GrupoCompradores(identificador="@compradores", nome="Balcão")
    outro = GrupoCompradores(identificador="@outro", nome="Outro grupo")
    db.add_all([balcao, outro])
    db.commit()
    vm.salvar(db, {"ligado": "1"})
    falso = TelegramFalso()
    ana = Pessoa(10, "Ana", "Souza", "anamilhas", access_hash=555)
    caio = Pessoa(30, "Caio", "", None, access_hash=556)  # sem @ no Telegram
    falso.grupos["@compradores"] = [Msg(1, "bom dia", 11)]
    falso.grupos["@outro"] = [Msg(1, "bom dia", 11)]
    _rodada(db, falso)
    falso.grupos["@compradores"] += [Msg(2, "Smiles\n100k\n1 CPF\nR$ 16", 10, autor=ana),
                                     Msg(3, "Smiles\n50k\n1 CPF\nR$ 16", 30, autor=caio)]
    _rodada(db, falso)
    falso.grupos["@compradores"] += [Msg(4, "vamos, me chama", 10, reply_to_msg_id=1001, autor=ana),
                                     Msg(5, "fechado", 30, reply_to_msg_id=1002, autor=caio)]
    _rodada(db, falso)

    # o grupo ainda não pede: sem botão, e o pedido direto é recusado
    assert "/venda-milhas/conversas/10/emitido" not in site.get("/venda-milhas").text
    r = site.post("/venda-milhas/conversas/10/emitido", headers={"x-requested-with": "fetch"})
    assert r.status_code == 400 and "não está marcado" in r.json()["erro"]

    # marca o grupo (com a mensagem padrão) e o botão aparece no cartão e na conversa
    site.post(f"/venda-milhas/grupos/{balcao.id}/emissao", data={"responder": "1", "mensagem": "Emitido para {comprador}"})
    db.expire_all()
    assert db.get(GrupoCompradores, balcao.id).avisar_emissao and db.get(GrupoCompradores, balcao.id).mensagem_emissao is None
    tela = site.get("/venda-milhas").text
    assert "/venda-milhas/conversas/10/emitido" in tela and "Depois de emitir:</span> responde “Emitido para @fulano”" in tela
    conversa = site.get("/venda-milhas/conversas?c=10").text
    assert "data-emitido" in conversa and "Emitido para @anamilhas" in conversa

    # emitido: vai em resposta ao pedido (mensagem 2), não ao "vamos"; clicar de novo não duplica
    r = site.post("/venda-milhas/conversas/10/emitido", headers={"x-requested-with": "fetch"})
    assert r.status_code == 200 and r.json()["mensagem"]["texto"] == "Emitido para @anamilhas"
    site.post("/venda-milhas/conversas/10/emitido", headers={"x-requested-with": "fetch"})
    nossas = db.query(MensagemCompradorMilhas).filter_by(de="agencia").all()
    assert len(nossas) == 1 and (nossas[0].onde, nossas[0].responde_a, nossas[0].situacao) == ("grupo", 2, "pendente")
    cartao = db.query(InteressadoMilhas).filter_by(autor_id=10).one()
    assert (cartao.situacao, cartao.atendido_por) == ("emitido", "Administrador · emitido")
    _rodada(db, falso)
    assert ("@compradores", "Emitido para @anamilhas", 2) in falso.enviadas
    assert "Emitido ✓" in site.get("/venda-milhas/conversas?c=10").text

    # sem @: vai o nome; mensagem do grupo personalizada; pelo cartão (formulário) volta para a lista
    site.post(f"/venda-milhas/grupos/{balcao.id}/emissao", data={"responder": "1", "mensagem": "✅ Emitido p/ {comprador}"})
    r = site.post("/venda-milhas/conversas/30/emitido", data={"voltar": "/venda-milhas#interessados"},
                  follow_redirects=False)
    assert r.status_code in (302, 303) and r.headers["location"].startswith("/venda-milhas")
    _rodada(db, falso)
    assert ("@compradores", "✅ Emitido p/ Caio", 3) in falso.enviadas

    # desmarcado: volta a não responder
    site.post(f"/venda-milhas/grupos/{balcao.id}/emissao", data={"mensagem": "Emitido para {comprador}"})
    db.expire_all()
    assert not db.get(GrupoCompradores, balcao.id).avisar_emissao
    from app.models_mvo import CompradorMilhas
    assert vm.estado_emissao(db, db.query(CompradorMilhas).filter_by(autor_id=10).one()) is None


def test_bloquear_pessoa_no_robo(db, site):
    """Bloqueado no robô (14/12): não responde os pedidos, não cria "Querem comprar"; no Telegram nada muda."""
    _estoque(db)
    db.add(GrupoCompradores(identificador="@compradores"))
    db.commit()
    vm.salvar(db, {"ligado": "1", "fora": "Azul Fidelidade"})
    falso = TelegramFalso()
    chato, ana = Pessoa(50, "Concorrente", username="ConcorrenteMilhas"), Pessoa(51, "Ana")
    falso.grupos["@compradores"] = [Msg(1, "bom dia", 51, autor=ana)]
    _rodada(db, falso)  # 1ª leitura: só marca onde parou

    # bloqueado pelo @ (digitado na tela, com @ e maiúsculas), antes de o robô conhecer o id
    r = site.post("/venda-milhas/bloqueios", data={"usuario": "https://t.me/@concorrentemilhas", "motivo": "concorrente"})
    assert "bloqueado no robô" in r.text and "No Telegram nada muda" in r.text
    falso.grupos["@compradores"] += [Msg(2, "Compro Smiles 100k", 50, autor=chato), Msg(3, "Compro Smiles 50k", 51, autor=ana)]
    resumo = _rodada(db, falso)
    assert [e[2] for e in falso.enviadas] == [3]                      # só a Ana recebeu o preço
    pulada = db.query(RespostaVendaMilhas).filter_by(mensagem_id=2).one()
    assert (pulada.situacao, pulada.motivo, pulada.autor_id) == ("pulada", vm.MOTIVO_BLOQUEADO, 50)
    assert resumo["puladas"] == 1

    # responder ao preço e chamar no privado também não viram "Querem comprar"
    agora = datetime.now(timezone.utc) + timedelta(seconds=5)
    preco_da_ana = falso.enviadas[0]
    falso.grupos["@compradores"].append(Msg(4, "fecho", 50, reply_to_msg_id=1001, autor=chato))
    falso.privado = {50: [Msg(1, "quanto o milheiro da smiles?", 50, date=agora)]}
    falso.dialogos = [Dialogo(chato, agora)]
    _rodada(db, falso)
    assert db.query(InteressadoMilhas).filter_by(autor_id=50).count() == 0 and preco_da_ana

    # a tela: a lista de bloqueados, a etiqueta no registro e o desbloqueio
    tela = site.get("/venda-milhas").text
    assert 'id="bloqueados"' in tela and "@concorrentemilhas" in tela and "concorrente" in tela
    assert "bloqueado no robô</span>" in tela
    bloqueio = db.query(BloqueioVendaMilhas).one()
    assert (bloqueio.usuario, bloqueio.por) == ("concorrentemilhas", "Administrador")
    assert "desbloqueado" in site.post(f"/venda-milhas/bloqueios/{bloqueio.id}/desbloquear").text
    assert db.query(BloqueioVendaMilhas).count() == 0
    falso.grupos["@compradores"].append(Msg(2000, "Compro Smiles 30k", 50, autor=chato))   # depois das mensagens do robô
    _rodada(db, falso)
    assert 2000 in [e[2] for e in falso.enviadas]                    # desbloqueado: volta a receber o preço

    # pelo botão (id e @): o cartão "Querem comprar" aberto dessa pessoa sai da lista
    vm.registrar_interessado(db, "grupo", 51, "Ana", None, "quero 50k")
    db.commit()
    site.post("/venda-milhas/bloqueios", data={"autor_id": "51", "nome": "Ana", "voltar": "/venda-milhas#interessados"})
    assert db.query(InteressadoMilhas).filter_by(autor_id=51).one().situacao == "descartado"
    assert "Informe o @" in site.post("/venda-milhas/bloqueios", data={"usuario": "  "}).text
    # bloquear a mesma pessoa de novo não duplica
    site.post("/venda-milhas/bloqueios", data={"autor_id": "51"})
    assert db.query(BloqueioVendaMilhas).count() == 1
