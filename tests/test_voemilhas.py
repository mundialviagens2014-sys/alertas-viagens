"""Voe Milhas: assinatura, buscas de voos e hotéis (com o Voe Milhas simulado), créditos, teto e as telas."""
import hashlib
import hmac
import json
import time
from datetime import date, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from app import voemilhas as vm
from app.main import app
from app.models import ProgramaMilhas, Usuario
from app.models_mvo import BuscaVoeMilhas, Colaborador, ContaPrograma, PrecoPrograma
from app.mvo.contas import lancar
from app.servicos import gerar_hash_senha

PREFIXO, SEGREDO = "vm_live_a1b2c3d4", "vm_live_a1b2c3d4_segredo_de_teste_que_nunca_viaja"
IDA = date.today() + timedelta(days=40)
VOLTA = IDA + timedelta(days=7)


class VoeMilhasFalso:
    """O Voe Milhas simulado: confere a assinatura como a documentação descreve (prefixo, hora em até 60 s, nonce de
    uso único, HMAC do caminho canônico com o corpo), a lista de IPs e o saldo, e cobra 1 crédito por programa ou
    provedor que devolve resultado."""

    def __init__(self, saldo=500, com_voo=("Smiles", "Latam"), ip_liberado=True, falha=None):
        self.saldo, self.usados, self.com_voo, self.ip_liberado, self.falha = saldo, 0, set(com_voo), ip_liberado, falha
        self.pedidos: list[httpx.Request] = []
        self.nonces: set[str] = set()
        self.respostas: dict = {}   # caminho → resposta fixa (para simular um provedor fora do ar)

    def cliente(self, **k):
        return httpx.Client(transport=httpx.MockTransport(self), **k)

    def _assinatura_confere(self, pedido: httpx.Request) -> bool:
        c = pedido.headers
        if c.get("x-api-client") != PREFIXO or abs(time.time() * 1000 - int(c.get("x-api-timestamp", "0"))) > 60_000:
            return False
        nonce = c.get("x-api-nonce", "")
        if len(nonce) < 12 or nonce in self.nonces:
            return False
        self.nonces.add(nonce)
        caminho = "/api" + pedido.url.path          # chama /v1/..., assina /api/v1/... (sem os parâmetros)
        canonico = f"{pedido.method}:{caminho}:{c['x-api-timestamp']}:{nonce}:{hashlib.sha256(pedido.content).hexdigest()}"
        esperado = hmac.new(SEGREDO.encode(), canonico.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(esperado, c.get("x-api-signature", ""))

    def __call__(self, pedido: httpx.Request) -> httpx.Response:
        self.pedidos.append(pedido)
        assert SEGREDO not in str(pedido.url) and SEGREDO not in pedido.content.decode() \
            and SEGREDO not in json.dumps(dict(pedido.headers)), "a chave secreta nunca pode viajar"
        if self.falha == "tempo":
            raise httpx.ReadTimeout("demorou", request=pedido)
        if self.falha:
            return httpx.Response(self.falha, json={"success": False, "error": "falha simulada"})
        if not self._assinatura_confere(pedido):
            return httpx.Response(401, json={"success": False, "error": "assinatura inválida"})
        if not self.ip_liberado:
            return httpx.Response(403, json={"success": False, "error": "IP não liberado"})
        caminho = pedido.url.path
        if caminho == "/v1/account/credits":
            return httpx.Response(200, json={"success": True, "account": {
                "id": "uuid", "name": "Mundial Teste", "credits_balance": self.saldo, "total_credits_used": self.usados,
                "rate_limit_per_min": 60, "allowed_ips": ["177.22.10.5"]}})
        if caminho == "/v1/geo/airports":
            q = pedido.url.params["q"].lower()
            achados = [a for a in ({"code": "BYO", "name": "Aeroporto de Bonito", "city": "Bonito", "country": "Brasil",
                                    "description": "Aeroporto de Bonito - Bonito, Brasil"},) if q in a["city"].lower()]
            return httpx.Response(200, json={"success": True, "credits_charged": 0, "results": achados})
        if caminho == "/v1/geo/hotels":
            return httpx.Response(200, json={"success": True, "credits_charged": 0, "zones": [
                {"id": "2042", "name": "Maceió", "completeNameZone": "Maceió, Alagoas, Brasil", "type": "zone",
                 "provider": "smiles", "destinType": "M", "lat": -9.66, "lng": -35.73}],
                "hotels": [{"id": "H77", "name": "Hotel Praia Azul", "provider": "azul", "destinType": "H"}]})
        if self.saldo <= 0:
            return httpx.Response(402, json={"success": False, "error": "sem créditos"})
        corpo = json.loads(pedido.content)
        if caminho == "/v1/flights/search":
            ok = [p for p in corpo["programs"] if p in self.com_voo]
            voos = {"Smiles": ("G3 1612", "08:15", "11:25", 190, 0, 24500, 48.92),
                    "Latam": ("LA 3308", "06:00", "10:40", 280, 1, 31000, 52.10),
                    "Azul": ("AD 4021", "13:30", "16:45", 195, 0, 28000, 50.00)}
            resultados = [{"program": p, "flightNumber": voos[p][0], "origin": corpo["origin"],
                           "destination": corpo["destination"], "departureTime": voos[p][1], "arrivalTime": voos[p][2],
                           "durationMinutes": voos[p][3], "stops": voos[p][4], "miles": voos[p][5], "tax": voos[p][6],
                           "cabin": corpo.get("cabin", "economy"),
                           # o formato da documentação: a cidade em `connections` e os horários em `segments`
                           **({"connections": ["BSB"], "duration": "4h 40min", "segments": [
                               {"departureTime": "06:00", "departureAirport": corpo["origin"], "arrivalTime": "08:10",
                                "arrivalAirport": "BSB", "flightNumber": "LA3308", "durationMinutes": 130},
                               {"departureTime": "09:30", "departureAirport": "BSB", "arrivalTime": "10:40",
                                "arrivalAirport": corpo["destination"], "flightNumber": "LA3310", "durationMinutes": 70}]}
                              if voos[p][4] else {})} for p in ok]
            self.saldo -= len(ok)
            self.usados += len(ok)
            return httpx.Response(200, json={"success": True, "meta": {
                **{k: corpo.get(k) for k in ("origin", "destination", "departureDate", "passengers", "cabin")},
                "programs_requested": corpo["programs"], "programs_succeeded": ok, "credits_charged": len(ok),
                "remaining_credits": self.saldo, "total_results": len(resultados), "latency_ms": 2340},
                "results": resultados})
        if caminho == "/v1/hotels/search" and "/hotels/search" in self.respostas:
            return httpx.Response(200, json=self.respostas["/hotels/search"])
        if caminho == "/v1/hotels/search":
            ok = [p for p in corpo["providers"] if p == "azul"]
            self.saldo -= len(ok)
            return httpx.Response(200, json={"success": True, "meta": {
                "providers_succeeded": ok, "credits_charged": len(ok), "remaining_credits": self.saldo},
                "results": [{"hotelName": "Hotel Praia Azul", "provider": "azul", "points": 45000, "taxes": 120.5,
                             "stars": 4, "image": "https://exemplo.com/foto.jpg", "rooms": [{"name": "Duplo"}]}] if ok else []})
        return httpx.Response(404, json={"success": False})


class ServicoDeIp:
    """Os serviços "qual é o meu IP" simulados: cada consulta devolve o próximo endereço da lista (o último se repete).
    Sem endereço nenhum, ficam fora do ar."""

    def __init__(self, *ips):
        self.ips, self.consultas = list(ips), []

    def cliente(self, **k):
        return httpx.Client(transport=httpx.MockTransport(self), **k)

    def __call__(self, pedido: httpx.Request) -> httpx.Response:
        self.consultas.append(pedido)
        assert not pedido.content and not pedido.url.query and "x-api-client" not in pedido.headers \
            and "mundial" not in json.dumps(dict(pedido.headers)).lower(), "nada do MVO vai para o serviço de IP"
        if not self.ips:
            raise httpx.ConnectError("fora do ar", request=pedido)
        return httpx.Response(200, text=self.ips[min(len(self.consultas), len(self.ips)) - 1] + "\n")


@pytest.fixture(autouse=True)
def meu_ip(monkeypatch):
    """Nenhum teste pergunta o IP na internet de verdade: o servidor "sai" sempre por 74.220.49.37."""
    servico = ServicoDeIp("74.220.49.37")
    monkeypatch.setattr(vm, "_novo_cliente_ip", servico.cliente)
    return servico


@pytest.fixture()
def falso(db, monkeypatch):
    servidor = VoeMilhasFalso()
    monkeypatch.setattr(vm, "_novo_cliente", servidor.cliente)
    vm.salvar(db, {"prefixo": PREFIXO, "segredo": SEGREDO})
    db.commit()
    return servidor


def _site(login="admin", senha="admin123"):
    site = TestClient(app)
    site.__enter__()
    assert site.post("/login", data={"login": login, "senha": senha}).status_code == 200
    return site


@pytest.fixture()
def equipe(db):
    for login, papel in (("gestora", "gestor"), ("emissor", "emissor"), ("atendente", "atendente")):
        db.add(Usuario(nome=login.title(), login=login, senha_hash=gerar_hash_senha("senha123"), papel=papel))
    db.commit()
    sites = {"admin": _site(), **{u: _site(u, "senha123") for u in ("gestora", "emissor", "atendente")}}
    yield sites
    for s in sites.values():
        s.__exit__(None, None, None)


# ---------------------------------------------------------------- assinatura


def test_assinatura_igual_a_da_documentacao():
    """Os mesmos dados na fórmula em Node.js da documentação dão estas assinaturas (calculadas com o Node)."""
    comum = dict(prefixo="p", segredo="vm_live_segredo_de_teste", agora_ms=1797250000000,
                 nonce="0b0e5d4e-2f0f-4a57-9b0a-1c2d3e4f5a6b")
    corpo = json.dumps({"destinationID": "2042", "destinationName": "Maceió", "destinType": "M"}, ensure_ascii=False,
                       separators=(",", ":"))
    post = vm.assinar("POST", "/hotels/search", corpo, **comum)
    assert post["x-api-signature"] == "2d0788c7d3ca4f913ea29e83de0a5b62bb1d516b424f2bca22029285045dcdc7"
    get = vm.assinar("GET", "/geo/airports", "", **comum)   # GET: corpo vazio e caminho sem os parâmetros
    assert get["x-api-signature"] == "6ddc25129890d3d293e8abc55aaa66ed1ab9ad202aa162b5c6ac4f346bf11a24"
    assert (post["x-api-client"], post["x-api-timestamp"], post["x-api-nonce"]) == ("p", "1797250000000", comum["nonce"])
    # cada pedido leva um nonce novo, e a chave secreta não aparece em nenhum cabeçalho
    a, b = (vm.assinar("GET", "/account/credits", "", "p", "segredo-x") for _ in range(2))
    assert a["x-api-nonce"] != b["x-api-nonce"] and len(a["x-api-nonce"]) >= 12
    assert "segredo-x" not in json.dumps(a)


# ---------------------------------------------------------------- buscas, créditos e teto


def test_busca_de_voos_registra_creditos_e_nao_gasta_de_novo(db, falso):
    busca = vm.buscar_voos(db, origem="for", destino="GRU", data=IDA, programas=["Smiles", "latam", "Azul", "xx"],
                           usuario="Ana")
    # 3 programas pedidos, 2 devolveram voo: 2 créditos (o Azul, sem voo, não é cobrado)
    assert (busca.creditos, busca.saldo_restante, busca.resultados, busca.programas_ok) == (2, 498, 2, "Smiles, Latam")
    assert (busca.usuario, busca.ms, busca.do_cache) == ("Ana", 2340, False)
    enviado = json.loads(falso.pedidos[-1].content)
    assert enviado == {"origin": "FOR", "destination": "GRU", "departureDate": IDA.isoformat(), "passengers": 1,
                       "cabin": "economy", "programs": ["Smiles", "Latam", "Azul"]}
    assert vm.creditos_do_mes(db) == 2 and vm.saldo_conhecido(vm.configuracao(db))[0] == 498

    # a mesma busca em seguida usa a resposta guardada: nenhum pedido novo, nenhum crédito
    de_novo = vm.buscar_voos(db, origem="FOR", destino="GRU", data=IDA, programas=["Azul", "Latam", "Smiles"])
    assert de_novo.id == busca.id and de_novo.do_cache and len(falso.pedidos) == 1
    # outra data é outra busca; "buscar de novo" consulta outra vez
    vm.buscar_voos(db, origem="FOR", destino="GRU", data=VOLTA, programas=["Smiles"])
    forcada = vm.buscar_voos(db, origem="FOR", destino="GRU", data=IDA, programas=["Smiles", "Latam", "Azul"], forcar=True)
    assert forcada.id != busca.id and len(falso.pedidos) == 3 and vm.creditos_do_mes(db) == 5
    # com "guardar por 0 minutos", toda busca consulta de novo
    vm.salvar(db, {"cache_min": "0"})
    vm.buscar_voos(db, origem="FOR", destino="GRU", data=IDA, programas=["Smiles", "Latam", "Azul"])
    assert len(falso.pedidos) == 4


def test_dados_conferidos_antes_de_gastar(db, falso):
    for dados, trecho in (
        (dict(origem="FORT", destino="GRU", data=IDA), "código de 3 letras"),
        (dict(origem="FOR", destino="FOR", data=IDA), "mesmo aeroporto"),
        (dict(origem="FOR", destino="GRU", data=date.today() - timedelta(days=1)), "de hoje em diante"),
    ):
        with pytest.raises(vm.FalhaVoeMilhas, match=trecho):
            vm.buscar_voos(db, **dados)
    with pytest.raises(vm.FalhaVoeMilhas, match="Escolha o destino"):
        vm.buscar_hoteis(db, destino_id="", inicio=IDA, fim=VOLTA)
    with pytest.raises(vm.FalhaVoeMilhas, match="Confira as datas"):
        vm.buscar_hoteis(db, destino_id="2042", inicio=VOLTA, fim=IDA)
    assert falso.pedidos == [] and db.query(BuscaVoeMilhas).count() == 0


def test_erros_viram_recado_e_nao_contam_credito(db, falso, monkeypatch):
    busca = dict(origem="FOR", destino="GRU", data=IDA, programas=["Smiles"], forcar=True)
    for ajuste, codigo, trecho in (
        (dict(ip_liberado=False), "ip", "não liberou o IP"),
        (dict(saldo=0), "creditos", "créditos do Voe Milhas acabaram"),
        (dict(falha=429), "limite", "Espere um minuto"),
        (dict(falha=504), "fora_do_ar", "erro 504"),
        (dict(falha=400), "dados", "recusou os dados"),
        (dict(falha="tempo"), "tempo", "demorou demais"),
    ):
        servidor = VoeMilhasFalso(**ajuste)
        monkeypatch.setattr(vm, "_novo_cliente", servidor.cliente)
        with pytest.raises(vm.FalhaVoeMilhas, match=trecho) as erro:
            vm.buscar_voos(db, **busca)
        assert erro.value.codigo == codigo
    # chave errada: a assinatura não confere
    vm.salvar(db, {"segredo": "outra-chave"})
    monkeypatch.setattr(vm, "_novo_cliente", VoeMilhasFalso().cliente)
    with pytest.raises(vm.FalhaVoeMilhas, match="recusou a assinatura"):
        vm.buscar_voos(db, **busca)
    # as tentativas ficam registradas com o erro, sem crédito, e não servem de resposta guardada
    linhas = db.query(BuscaVoeMilhas).all()
    assert len(linhas) == 7 and all(l.erro and l.creditos == 0 for l in linhas) and vm.creditos_do_mes(db) == 0
    # sem chave nenhuma, nem tenta
    vm.desconectar(db)
    with pytest.raises(vm.FalhaVoeMilhas, match="Falta a chave"):
        vm.buscar_voos(db, **busca)


def test_recusa_por_ip_diz_o_que_o_voe_milhas_respondeu_e_por_onde_o_mvo_saiu(db, falso, meu_ip, monkeypatch):
    # a recusa da API: o recado traz a resposta dela e o endereço pelo qual o servidor está saindo
    falso.ip_liberado = False
    with pytest.raises(vm.FalhaVoeMilhas) as erro:
        vm.consultar_saldo(db)
    recado = str(erro.value)
    assert "resposta do Voe Milhas: “IP não liberado”" in recado and "saindo agora pelo IP 74.220.49.37" in recado
    assert (erro.value.codigo, erro.value.status, erro.value.ips, erro.value.da_api) == ("ip", 403, ["74.220.49.37"], True)
    assert len(meu_ip.consultas) == 3                       # três serviços, cada um numa conexão nova
    # quem chama se identifica, e isso não mexe na assinatura (o simulado só chega no 403 depois de conferi-la)
    assert falso.pedidos[-1].headers["user-agent"] == "MVO/1.0"

    # o provedor alternando: os endereços diferentes aparecem todos, sem repetir
    monkeypatch.setattr(vm, "_novo_cliente_ip", ServicoDeIp("74.220.49.37", "74.220.57.9", "74.220.49.37").cliente)
    with pytest.raises(vm.FalhaVoeMilhas, match="mais de um endereço \\(74.220.49.37, 74.220.57.9\\)") as erro:
        vm.consultar_saldo(db)
    assert erro.value.ips == ["74.220.49.37", "74.220.57.9"]

    # se a própria API diz qual IP recusou, esse vem primeiro (é o que ela viu)
    class DizOIp(VoeMilhasFalso):
        def __call__(self, pedido):
            return httpx.Response(403, json={"success": False, "error": {"message": "IP 74.220.57.200 not allowed"}})

    monkeypatch.setattr(vm, "_novo_cliente", DizOIp().cliente)
    monkeypatch.setattr(vm, "_novo_cliente_ip", ServicoDeIp("74.220.49.37").cliente)
    with pytest.raises(vm.FalhaVoeMilhas) as erro:
        vm.consultar_saldo(db)
    assert erro.value.ips == ["74.220.57.200", "74.220.49.37"] and "IP 74.220.57.200 not allowed" in str(erro.value)

    # recusa que não vem no formato da API (um firewall na frente dela): outro recado, com o começo do que veio
    class Firewall(VoeMilhasFalso):
        def __call__(self, pedido):
            return httpx.Response(403, html="<html><head><style>b{color:red}</style></head><body><h1>Access "
                                            "denied</h1><p>error code: 1010</p><script>x()</script></body></html>")

    monkeypatch.setattr(vm, "_novo_cliente", Firewall().cliente)
    with pytest.raises(vm.FalhaVoeMilhas, match="barrado antes de chegar à API") as erro:
        vm.consultar_saldo(db)
    assert "“Access denied error code: 1010”" in str(erro.value) and not erro.value.da_api
    assert "color:red" not in str(erro.value) and "x()" not in str(erro.value) and erro.value.ips == ["74.220.49.37"]

    # os serviços de IP fora do ar: o recado antigo, sem endereço, e nada quebra
    monkeypatch.setattr(vm, "_novo_cliente", VoeMilhasFalso(ip_liberado=False).cliente)
    monkeypatch.setattr(vm, "_novo_cliente_ip", ServicoDeIp().cliente)
    with pytest.raises(vm.FalhaVoeMilhas, match="Cadastre os IPs de saída do servidor do MVO") as erro:
        vm.consultar_saldo(db)
    assert erro.value.ips == [] and vm.ips_de_saida() == []
    # resposta que não é um endereço (página de erro do serviço) também não vira IP
    class Lixo(ServicoDeIp):
        def __call__(self, pedido):
            return httpx.Response(200, text="<html>503</html>")

    monkeypatch.setattr(vm, "_novo_cliente_ip", Lixo().cliente)
    assert vm.ips_de_saida() == []


def test_lista_de_ips_de_saida_e_o_que_esta_liberado(db):
    # endereço avulso ou faixa: os dois contam como liberado
    liberados = ["177.22.10.5", "74.220.49.0/24", "lixo", ""]
    assert vm.ip_liberado("177.22.10.5", liberados) and vm.ip_liberado("74.220.49.201", liberados)
    assert not vm.ip_liberado("74.220.57.9", liberados) and not vm.ip_liberado("não é ip", liberados)
    assert vm._ips_no_texto("recusado: 74.220.49.37, 74.220.49.37 e 999.1.1.1; v6 2001:db8::1; versão 1.2.3") == [
        "74.220.49.37", "2001:db8::1"]

    # a lista lembra de cada endereço, quando foi visto e quantas vezes; o mais recente vem primeiro
    from datetime import datetime

    vm.anotar_ips_de_saida(db, ["74.220.49.37"], agora=datetime(2026, 12, 14, 10, 0))
    vm.anotar_ips_de_saida(db, ["74.220.57.9", "74.220.49.37"], agora=datetime(2026, 12, 14, 11, 30))
    vm.anotar_ips_de_saida(db, [], agora=datetime(2026, 12, 14, 12, 0))          # nada visto: nada muda
    gravar = vm.gravar_estado
    gravar(db, "voemilhas:ips", "74.220.57.0/24")
    vistos = vm.ips_de_saida_vistos(vm.configuracao(db))
    assert [(x["ip"], x["vezes"], x["liberado"]) for x in vistos] == [("74.220.57.9", 1, True), ("74.220.49.37", 2, False)]
    assert vistos[1]["primeiro"] == datetime(2026, 12, 14, 10, 0) and vistos[1]["ultimo"] == datetime(2026, 12, 14, 11, 30)
    # não cresce sem fim
    vm.anotar_ips_de_saida(db, [f"10.0.0.{n}" for n in range(1, 60)])
    assert len(vm.ips_de_saida_vistos(vm.configuracao(db))) == vm.MAX_IPS_VISTOS
    # valor estragado no banco não derruba a tela
    gravar(db, "voemilhas:ips_saida", "{quebrado")
    assert vm.ips_de_saida_vistos(vm.configuracao(db)) == []
    vm.anotar_ips_de_saida(db, ["74.220.49.37"])
    assert [x["ip"] for x in vm.ips_de_saida_vistos(vm.configuracao(db))] == ["74.220.49.37"]


def test_sem_teto_do_mes(db, falso):
    """23/12: "não quero que tenha nenhuma limitação... quero as buscas sem limite". O teto do mês saiu: um teto salvo
    antes não barra mais nada, e o campo não aparece em Configurações."""
    vm.salvar(db, {"teto_mes": "3"})
    vm.buscar_voos(db, origem="FOR", destino="GRU", data=IDA, programas=["Smiles", "Latam", "Azul"])   # gasta 2
    vm.buscar_voos(db, origem="FOR", destino="REC", data=IDA, programas=["Smiles", "Latam"])           # mais 2: passa
    vm.buscar_voos(db, origem="FOR", destino="SSA", data=IDA, programas=["Smiles", "Latam"])
    assert vm.creditos_do_mes(db) == 6 and len(falso.pedidos) == 3 and vm.teto_mes(vm.configuracao(db)) == 0
    # a resposta guardada continua valendo (não gasta)
    assert vm.buscar_voos(db, origem="FOR", destino="REC", data=IDA, programas=["Smiles", "Latam"]).do_cache


def test_preco_pela_lista_e_custo_do_estoque(db, falso):
    db.add_all([PrecoPrograma(programa="Smiles", tipo_negocio="B2C", preco_venda=20.0, limite_pontos=0),
                PrecoPrograma(programa="Smiles", tipo_negocio="B2B", preco_venda=18.0, limite_pontos=20_000)])
    conta = ContaPrograma(colaborador=Colaborador(nome="Ana Souza", cpf="52998224725"), programa="Smiles")
    db.add(conta)
    db.flush()
    lancar(db, conta, "compra", 100_000, preco_milheiro=15)
    db.commit()
    busca = vm.buscar_voos(db, origem="FOR", destino="GRU", data=IDA, passageiros=2, programas=["Smiles", "Latam"])

    voos = vm.voos_da_busca(db, busca, "B2C", ver_custo=True)
    smiles = next(v for v in voos if v.programa_api == "Smiles")
    latam = next(v for v in voos if v.programa_api == "Latam")
    assert (smiles.programa, smiles.companhia, smiles.numero, smiles.duracao, smiles.paradas_texto) == (
        "Smiles", "GOL", "G3 1612", "3h10", "Direto")
    # 2 passageiros: 49.000 milhas a R$ 20 o milheiro = R$ 980 + 2 taxas de R$ 48,92
    assert (smiles.milhas_total, smiles.valor_milhas, smiles.taxa_total, smiles.venda) == (49_000, 980.0, 97.84, 1077.84)
    assert smiles.venda_por_passageiro == 538.92
    assert (smiles.custo, smiles.lucro) == (735.0, 245.0)          # 49 milheiros a R$ 15 de custo médio
    # LATAM sem preço na lista e sem estoque: aparece, sem valor; e fica depois do que tem preço
    assert (latam.programa, latam.venda, latam.custo, latam.paradas_texto) == ("LATAM Pass", None, None, "1 parada")
    assert voos[0] is smiles and vm.mais_barato(voos) is smiles

    # para agência (B2B) vale o preço B2B e o aviso do limite de pontos; quem não vê custos não recebe custo
    b2b = next(v for v in vm.voos_da_busca(db, busca, "B2B") if v.programa_api == "Smiles")
    assert (b2b.valor_milhas, b2b.acima_do_limite, b2b.custo) == (882.0, True, None)

    # programa cadastrado com outro nome é achado pelo apelido
    db.query(ProgramaMilhas).filter_by(nome="LATAM Pass").one().nome = "Latam Fidelidade"
    db.commit()
    assert vm.programa_do_mvo(db, "Latam") == "Latam Fidelidade" and vm.programa_do_mvo(db, "Smiles") == "Smiles"


def test_consultas_gratis_e_hoteis(db, falso):
    conta = vm.consultar_saldo(db)
    conf = vm.configuracao(db)
    assert conta["credits_balance"] == 500 and (conf["conta"], conf["limite_min"], conf["ips"]) == (
        "Mundial Teste", "60", "177.22.10.5")
    assert [a["code"] for a in vm.aeroportos_api(conf, "Bonito")] == ["BYO"] and vm.aeroportos_api(conf, "b") == []
    destinos = vm.destinos_hoteis(conf, "Maceio")
    assert destinos[0] == {"id": "2042", "nome": "Maceió", "tipo": "M", "provedor": "smiles",
                           "rotulo": "Maceió, Alagoas, Brasil · Smiles Viagens"}
    assert destinos[1]["rotulo"] == "Hotel Praia Azul (hotel) · Azul Viagens" and destinos[1]["tipo"] == "H"
    assert vm.creditos_do_mes(db) == 0                      # nada disso gasta crédito

    busca = vm.buscar_hoteis(db, destino_id="2042", inicio=IDA, fim=VOLTA, destino_nome="Maceió", destino_tipo="M",
                             usuario="Ana")
    assert json.loads(falso.pedidos[-1].content) == {
        "destinationID": "2042", "startDate": IDA.isoformat(), "endDate": VOLTA.isoformat(), "adults": 2, "children": 0,
        "providers": ["azul", "smiles"], "destinationName": "Maceió", "destinType": "M"}
    assert (busca.creditos, busca.programas_ok, busca.resultados, busca.saldo_restante) == (1, "azul", 1, 499)
    # a tabela usa os campos simples que vierem (sem o endereço da imagem nem as listas)
    colunas, linhas = vm.hoteis_da_busca(busca)
    assert colunas == ["hotelName", "provider", "points", "taxes", "stars"]
    assert linhas == [{"hotelName": "Hotel Praia Azul", "provider": "azul", "points": 45000, "taxes": 120.5, "stars": 4}]
    assert vm.resumo_da_busca(busca).startswith("Maceió · ")


# ---------------------------------------------------------------- telas


def test_quem_pode_buscar_e_configurar(db, equipe, falso):
    for nome in ("admin", "gestora", "emissor"):
        assert equipe[nome].get("/voos").status_code == 200, nome
        assert equipe[nome].get("/voos/hoteis").status_code == 200, nome
    assert equipe["atendente"].get("/voos").status_code == 403
    assert equipe["atendente"].post("/voos/buscar", data={"origem": "FOR", "destino": "GRU",
                                                         "data_ida": IDA.isoformat()}).status_code == 403
    # a chave é só do Administrador (o Gestor não mexe nas Configurações)
    assert equipe["gestora"].get("/configuracoes/voemilhas").status_code == 403
    assert equipe["emissor"].post("/configuracoes/voemilhas", data={"acao": "desconectar"}).status_code == 403
    assert vm.configurada(vm.configuracao(db))
    assert "Buscar voos" in equipe["emissor"].get("/manager").text
    assert falso.pedidos == []          # abrir as telas não chama o Voe Milhas


def test_configuracoes_pela_tela(db, monkeypatch):
    servidor = VoeMilhasFalso()
    monkeypatch.setattr(vm, "_novo_cliente", servidor.cliente)
    adm = _site()
    try:
        tela = adm.get("/configuracoes/voemilhas").text
        assert "sem chave" in tela and "Como ligar" in tela and "Outbound" in tela
        assert "Voe Milhas" in adm.get("/configuracoes").text
        # sem chave, a busca não sai e explica
        r = adm.post("/voos/buscar", data={"origem": "FOR", "destino": "GRU", "data_ida": IDA.isoformat(),
                                           "programa": ["Smiles"]})
        assert "Falta a chave do Voe Milhas" in r.text and servidor.pedidos == []

        # colar a chave já testa (consulta o saldo, grátis) e guarda cifrada; ela nunca volta para a tela
        r = adm.post("/configuracoes/voemilhas", data={"acao": "salvar", "prefixo": PREFIXO, "segredo": SEGREDO,
                                                       "teto_mes": "200", "cache_min": "30",
                                                       "programa": ["Smiles", "Latam"]})
        assert "Conectado ao Voe Milhas: 500 créditos de saldo" in r.text and "chave guardada" in r.text
        assert SEGREDO not in r.text and "177.22.10.5" in r.text and "Mundial Teste" in r.text
        conf = vm.configuracao(db)
        assert (conf["prefixo"], conf["segredo"], conf["teto_mes"], conf["cache_min"], conf["programas"]) == (
            PREFIXO, SEGREDO, "200", "30", "Smiles,Latam")
        from app.models import EstadoColetor

        assert db.get(EstadoColetor, "voemilhas:segredo").valor != SEGREDO          # cifrada no banco
        # salvar de novo sem a chave mantém a que estava
        adm.post("/configuracoes/voemilhas", data={"acao": "salvar", "prefixo": PREFIXO, "teto_mes": "0",
                                                   "programa": ["Smiles"]})
        db.expire_all()
        assert vm.configuracao(db)["segredo"] == SEGREDO and vm.configuracao(db)["teto_mes"] == "0"

        # IP não liberado: o teste explica o que fazer, diz por onde o MVO saiu e guarda o endereço na tela
        servidor.ip_liberado = False
        tela = adm.post("/configuracoes/voemilhas", data={"acao": "testar"}).text
        assert "não liberou o IP deste servidor" in tela and "saindo agora pelo IP 74.220.49.37" in tela
        assert 'data-copiar="74.220.49.37"' in tela and "liberado no Voe Milhas" not in tela
        # a recusa fica anotada: a tela de configurações e as de busca avisam até a API voltar a responder
        assert '<span class="etiqueta revisar">falta liberar o IP</span>' in tela
        for caminho in ("/voos", "/voos/hoteis"):
            assert "O Voe Milhas recusou o último pedido do MVO" in adm.get(caminho).text
        # "Ver o IP de saída agora" não precisa da chave nem chama o Voe Milhas
        antes = len(servidor.pedidos)
        tela = adm.post("/configuracoes/voemilhas", data={"acao": "ver_ip"}).text
        assert "O MVO está saindo agora pelo IP 74.220.49.37" in tela and len(servidor.pedidos) == antes
        assert "2 vezes" in tela
        monkeypatch.setattr(vm, "_novo_cliente_ip", ServicoDeIp("74.220.49.37", "74.220.57.9").cliente)
        tela = adm.post("/configuracoes/voemilhas", data={"acao": "ver_ip"}).text
        assert "mais de um endereço: 74.220.49.37, 74.220.57.9" in tela and "Copiar todos" in tela
        monkeypatch.setattr(vm, "_novo_cliente_ip", ServicoDeIp().cliente)
        assert "Não consegui descobrir o IP de saída agora" in adm.post("/configuracoes/voemilhas",
                                                                        data={"acao": "ver_ip"}).text
        # liberado lá (a conta informa uma faixa que cobre o endereço): a tela marca
        class ComFaixa(VoeMilhasFalso):
            def __call__(self, pedido):
                r = super().__call__(pedido)
                if pedido.url.path == "/v1/account/credits":
                    dados = r.json()
                    dados["account"]["allowed_ips"] = ["74.220.49.0/24"]
                    return httpx.Response(200, json=dados)
                return r

        monkeypatch.setattr(vm, "_novo_cliente", ComFaixa().cliente)
        tela = adm.post("/configuracoes/voemilhas", data={"acao": "testar"}).text
        assert "Conectado ao Voe Milhas" in tela and tela.count("liberado no Voe Milhas") == 1
        assert "falta liberar o IP" not in tela and "recusou o último pedido" not in adm.get("/voos").text
        monkeypatch.setattr(vm, "_novo_cliente", servidor.cliente)
        r = adm.post("/configuracoes/voemilhas", data={"acao": "desconectar"})
        assert "Chave do Voe Milhas apagada" in r.text
        db.expire_all()
        assert not vm.configurada(vm.configuracao(db))
    finally:
        adm.__exit__(None, None, None)


def test_busca_de_voos_pela_tela(db, equipe, falso):
    db.add(PrecoPrograma(programa="Smiles", tipo_negocio="B2C", preco_venda=20.0, limite_pontos=0))
    db.commit()
    emissor, adm = equipe["emissor"], equipe["admin"]
    tela = emissor.get("/voos").text
    assert 'name="programa" value="Smiles" checked' in tela and 'name="programa" value="TAP"' in tela
    assert 'name="programa" value="TAP" checked' not in tela and "Pode gastar até" not in tela and "rédito" not in tela

    # ida e volta: duas consultas (FOR → GRU e GRU → FOR), créditos nos dois sentidos
    r = emissor.post("/voos/buscar", data={"origem": "Fortaleza", "destino": "gru", "data_ida": IDA.isoformat(),
                                           "data_volta": VOLTA.isoformat(), "passageiros": "1",
                                           "programa": ["Smiles", "Latam", "Azul"]})
    assert r.status_code == 200 and len(falso.pedidos) == 2
    assert sorted(json.loads(p.content)["origin"] for p in falso.pedidos) == ["FOR", "GRU"]   # ida e volta juntas
    assert "Ida: 2 voos." in r.text and "Volta: 2 voos." in r.text and "rédito" not in r.text
    # o desenho novo (15/12): resumo da busca, abas Ida/Volta, cartões de companhia e de voo
    assert 'data-r="de">Fortaleza (FOR)' in r.text and 'data-r="para">São Paulo (GRU)' in r.text
    assert 'data-aba-rotulo="ida">FOR → GRU' in r.text and 'data-aba-rotulo="volta">GRU → FOR' in r.text
    assert "Alterar busca" in r.text and "Buscar de novo" in r.text and "/static/busca-voos.js" in r.text
    assert "G3 1612" in r.text and "24.500" in r.text and "R$ 538,92" in r.text     # 24,5 milheiros × R$ 20 + R$ 48,92
    assert "sem preço na lista" in r.text and 'data-programa="Azul" data-estado="vazio"' in r.text and "Sem voo nesta data" in r.text
    assert 'data-total="538.92"' in r.text and 'data-total="538.92"' in r.text.split('data-lista="volta"')[1]   # o par de R$ 1.077,84
    assert "/disponibilidade?programa=Smiles&pontos=24%2C5&passageiros=1" in r.text
    assert "por pessoa, com a taxa de embarque" in r.text                           # o texto do botão Copiar
    assert "no estoque" not in r.text                                               # o Emissor não vê custos
    assert "no estoque" in adm.get(str(r.url).replace("http://testserver", "")).text

    # recarregar a página dos resultados não consulta de novo; repetir a busca usa a resposta guardada
    emissor.get(str(r.url).replace("http://testserver", ""))
    r2 = emissor.post("/voos/buscar", data={"origem": "FOR", "destino": "GRU", "data_ida": IDA.isoformat(),
                                            "programa": ["Smiles", "Latam", "Azul"]})
    assert len(falso.pedidos) == 2 and "resposta guardada das" in r2.text
    assert db.query(BuscaVoeMilhas).count() == 2 and vm.creditos_do_mes(db) == 4

    # aeroporto que o MVO não conhece: mostra o que o autocomplete (grátis) do Voe Milhas acha
    r = emissor.post("/voos/buscar", data={"origem": "FOR", "destino": "Bonito", "data_ida": IDA.isoformat(),
                                           "programa": ["Smiles"]})
    assert "O Voe Milhas conhece: BYO (Bonito)" in r.text and 'value="Bonito"' in r.text
    assert db.query(BuscaVoeMilhas).count() == 2
    # sem programa marcado e volta antes da ida: nem consulta
    antes = len(falso.pedidos)
    assert "Marque pelo menos um programa" in emissor.post("/voos/buscar", data={
        "origem": "FOR", "destino": "GRU", "data_ida": IDA.isoformat()}).text
    assert "A volta não pode ser antes da ida" in emissor.post("/voos/buscar", data={
        "origem": "FOR", "destino": "GRU", "data_ida": VOLTA.isoformat(), "data_volta": IDA.isoformat(),
        "programa": ["Smiles"]}).text
    assert len(falso.pedidos) == antes

    # a resposta completa, como veio; e o uso aparece para o Administrador
    busca = db.query(BuscaVoeMilhas).order_by(BuscaVoeMilhas.id).first()
    completa = emissor.get(f"/voos/resposta/{busca.id}.json")
    assert completa.status_code == 200 and completa.json()["meta"]["credits_charged"] == 2
    uso = adm.get("/configuracoes/voemilhas").text
    assert "Emissor: 4 créditos em 2 buscas" in uso and "FOR → GRU" in uso
    assert adm.get("/voos?ida=&volta=&origem=&destino=&data_ida=&data_volta=&passageiros=&cabine=&programa=&para=").status_code == 200


def test_hoteis_pela_tela(db, equipe, falso):
    emissor = equipe["emissor"]
    assert emissor.get("/voos/hoteis/destinos?q=Maceio").json()["destinos"][0]["id"] == "2042"
    assert emissor.get("/voos/hoteis/destinos?q=").json() == {"destinos": []}
    r = emissor.post("/voos/hoteis/buscar", data={"destino_id": "2042", "destino_nome": "Maceió", "destino_tipo": "M",
                                                  "entrada": IDA.isoformat(), "saida": VOLTA.isoformat(),
                                                  "adultos": "2", "criancas": "0", "provedor": ["azul", "smiles"]})
    assert "1 hotel." in r.text and "rédito" not in r.text and "Hotel Praia Azul" in r.text and "45.000" in r.text
    assert "hotelName" in r.text and "Baixar a resposta completa" in r.text
    # sem escolher o destino na lista, não consulta
    antes = len(falso.pedidos)
    r = emissor.post("/voos/hoteis/buscar", data={"destino_id": "", "entrada": IDA.isoformat(), "saida": VOLTA.isoformat()})
    assert "Escolha o destino na lista" in r.text and len(falso.pedidos) == antes
    assert emissor.get("/voos/hoteis?busca=").status_code == 200


def test_resposta_fora_do_formato_nao_vira_resultado(db, falso, monkeypatch):
    """Página de erro no lugar do JSON, ou "success": false com 200: vira recado, sem crédito e sem resposta guardada."""
    for resposta, trecho in ((httpx.Response(200, text="<html>manutenção</html>"), "não entendeu"),
                             (httpx.Response(200, json={"success": False, "message": "origem inválida"}), "origem inválida")):
        monkeypatch.setattr(vm, "_novo_cliente", lambda r=resposta, **k: httpx.Client(
            transport=httpx.MockTransport(lambda pedido: r), **k))
        with pytest.raises(vm.FalhaVoeMilhas, match=trecho):
            vm.buscar_voos(db, origem="FOR", destino="GRU", data=IDA, programas=["Smiles"])
    assert vm.creditos_do_mes(db) == 0 and all(l.erro for l in db.query(BuscaVoeMilhas))


# ---------------------------------------------------------------- o mais barato vai para a Fila de envio


def _cliente(db, nome, telefone, **interesse):
    from app.models import Cliente, Interesse

    c = Cliente(nome=nome, telefone=telefone, consentimento=True)
    c.interesses.append(Interesse(**interesse))
    db.add(c)
    db.commit()
    return c


def _do_voemilhas(db):
    from app.models import Promocao

    db.expire_all()
    return db.query(Promocao).filter_by(fonte="voemilhas").order_by(Promocao.id).all()


def test_mais_barato_da_busca_vai_para_a_fila_para_conferir(db, equipe, falso):
    from app.models import Cliente
    from app.servicos import visivel_na_pagina

    db.add(PrecoPrograma(programa="Smiles", tipo_negocio="B2C", preco_venda=20.0, limite_pontos=0))
    db.commit()
    _cliente(db, "Ana Lima", "5585981110001", origem="FOR", destino="GRU")                        # qualquer data, sem teto
    _cliente(db, "Bia Souza", "5585981110002", origem="FOR", destino="GRU", preco_maximo=400.0)   # o preço passa do teto
    _cliente(db, "Caio Reis", "5585981110003", origem="FOR", destino="GRU",
             periodo_inicio=IDA + timedelta(days=60), periodo_fim=IDA + timedelta(days=90))       # quer outra época
    _cliente(db, "Duda Melo", "5585981110004", origem="FOR", destino="LIS")                       # quer outro destino
    _cliente(db, "Edu Paz", "5585981110005", origem="FOR", destino="GRU", periodo_inicio=IDA, periodo_fim=IDA)
    emissor, adm = equipe["emissor"], equipe["admin"]
    so_ida = {"origem": "FOR", "destino": "GRU", "data_ida": IDA.isoformat(), "programa": ["Smiles", "Latam"]}

    # só ida: o voo mais barato (Smiles, 24.500 milhas; pela Lista de preços, R$ 490 + R$ 48,92 de taxa)
    r = emissor.post("/voos/buscar", data=so_ida)
    assert ("O mais barato (Smiles, 24.500 milhas, R$ 538,92 por pessoa) entrou na Fila de envio para conferir: "
            "2 clientes querem esse trecho") in r.text
    (promo,) = _do_voemilhas(db)
    busca = db.query(BuscaVoeMilhas).one()
    assert (promo.origem, promo.destino, promo.milhas, promo.programa, promo.preco) == ("FOR", "GRU", 24500, "Smiles", 538.92)
    assert (promo.data_inicio, promo.data_fim, promo.tipo_viagem, promo.companhia) == (IDA, IDA, "ida", "GOL")
    assert (promo.link_fonte, promo.fonte_detalhe, promo.status) == (f"/voos?ida={busca.id}", "busca de Emissor", "ativa")
    assert "G3 1612" in promo.texto_original and "24.500 milhas + R$ 48,92 de taxa" in promo.texto_original
    assert "Preço de venda pela Lista de preços (cliente final): R$ 538,92 por pessoa" in promo.texto_original
    assert {m.cliente.nome for m in promo.matches} == {"Ana Lima", "Edu Paz"}
    # para conferir: fora da página do cliente e do envio automático (que pula o que precisa de revisão) até o "Conferida"
    assert promo.precisa_revisao and promo.alerta.startswith("Voo achado no Voe Milhas (o mais barato da busca)")
    assert not any(visivel_na_pagina(m) for m in promo.matches)
    fila = adm.get("/?ver=revisar").text
    assert "Revisar antes de enviar" in fila and "Voo achado no Voe Milhas" in fila
    assert '<span class="etiqueta voemilhas">Voe Milhas</span> busca de Emissor' in fila
    assert f'href="/voos?ida={busca.id}"' in fila and "Abrir a busca no Voe Milhas" in fila
    assert '<option value="voemilhas"' in fila                                # o filtro "Toda fonte" ganhou a opção
    # a equipe vê as milhas por trás do preço e, com uma conta que tem os pontos, quem pode emitir
    assert "24.500 milhas Smiles + taxas, pelo preço da Lista de preços" in fila
    assert "Quem pode emitir" in fila and "Nenhuma conta Smiles com 24.500 pontos" in fila
    conta = ContaPrograma(colaborador=Colaborador(nome="Marcos Prado", cpf="12345678909"), programa="Smiles")
    db.add(conta)
    db.flush()
    lancar(db, conta, "compra", 300000, preco_milheiro=15.0)
    db.commit()
    fila = adm.get("/?ver=revisar").text
    assert "Marcos Prado" in fila and "Nenhuma conta Smiles" not in fila
    # a página do cliente não mostra a promoção antes da conferência
    ana = db.query(Cliente).filter_by(nome="Ana Lima").one()
    assert "538,92" not in adm.get(f"/para-voce/{ana.token_pagina}").text

    # a mesma busca de novo (resposta guardada): nada em dobro e sem repetir o recado
    r = emissor.post("/voos/buscar", data=so_ida)
    assert "resposta guardada das" in r.text and "Fila de envio para conferir" not in r.text and "já tinha ido" not in r.text
    assert len(_do_voemilhas(db)) == 1
    # buscar de novo de verdade (gasta crédito): o mesmo preço na mesma data continua sendo uma promoção só
    r = emissor.post("/voos/buscar", data={**so_ida, "forcar": "1"})
    assert "O mais barato (Smiles, 24.500 milhas, R$ 538,92 por pessoa) já tinha ido para a Fila de envio" in r.text
    assert len(_do_voemilhas(db)) == 1

    # alguém confere: a promoção segue o caminho das outras
    assert "Promoção marcada como conferida" in adm.post(f"/promocoes/{promo.id}/conferir").text
    (promo,) = _do_voemilhas(db)
    assert not promo.precisa_revisao and all(visivel_na_pagina(m) for m in promo.matches)
    # na página do cliente vai o preço; nada do que é interno (de onde veio, as milhas, a Lista de preços)
    pagina = adm.get(f"/para-voce/{ana.token_pagina}").text
    assert "538,92" in pagina and "Lista de preços" not in pagina and "Voe Milhas" not in pagina and "24.500" not in pagina
    # executiva é cotação sob medida: não vira alerta
    r = emissor.post("/voos/buscar", data={**so_ida, "cabine": "business", "data_ida": (IDA + timedelta(days=9)).isoformat()})
    assert "Ida: 2 voos" in r.text and "Fila de envio para conferir" not in r.text and len(_do_voemilhas(db)) == 1

    # trecho que ninguém pediu: nada vai para a fila
    r = emissor.post("/voos/buscar", data={**so_ida, "destino": "REC"})
    assert "Nenhum cliente cadastrado quer FOR → REC nessas datas" in r.text and len(_do_voemilhas(db)) == 1

    # programa sem preço na Lista de preços: a promoção vai com as milhas (e o texto de conferência avisa)
    r = emissor.post("/voos/buscar", data={**so_ida, "data_ida": (IDA + timedelta(days=1)).isoformat(), "programa": ["Latam"]})
    assert "O mais barato (LATAM Pass, 31.000 milhas) entrou na Fila de envio para conferir" in r.text
    latam = _do_voemilhas(db)[-1]
    assert (latam.milhas, latam.programa, latam.preco, latam.companhia) == (31000, "LATAM Pass", None, "LATAM")
    assert "Sem preço na Lista de preços" in latam.texto_original
    assert {m.cliente.nome for m in latam.matches} == {"Ana Lima", "Bia Souza"}   # sem valor em reais, o teto não corta


def test_ida_e_volta_vira_uma_promocao_so_do_mesmo_programa(db, equipe, falso, monkeypatch):
    from app import voemilhas_fila

    db.add_all([PrecoPrograma(programa="Smiles", tipo_negocio="B2C", preco_venda=20.0, limite_pontos=0),
                PrecoPrograma(programa="LATAM Pass", tipo_negocio="B2C", preco_venda=25.0, limite_pontos=0)])
    db.commit()
    _cliente(db, "Ana Lima", "5585981110001", origem="FOR", destino="GRU")
    _cliente(db, "Gil Rocha", "5511981110006", origem="GRU", destino="FOR")       # mora em São Paulo: a volta não é para ele
    emissor = equipe["emissor"]
    ida_e_volta = {"origem": "FOR", "destino": "GRU", "data_ida": IDA.isoformat(), "data_volta": VOLTA.isoformat(),
                   "passageiros": "3", "programa": ["Smiles", "Latam"]}

    r = emissor.post("/voos/buscar", data=ida_e_volta)
    # o par mais barato do mesmo programa, pelo preço de UMA pessoa (a busca foi para 3): 2 × (R$ 490 + R$ 48,92)
    assert ("O mais barato (Smiles, 49.000 milhas, R$ 1.077,84 por pessoa) entrou na Fila de envio para conferir: "
            "1 cliente quer esse trecho") in r.text
    (promo,) = _do_voemilhas(db)
    # ida e volta buscam juntas: qualquer uma pode gravar primeiro; a ida é a que sai de FOR
    ida, volta = sorted(db.query(BuscaVoeMilhas).all(), key=lambda b: vm.parametros_de(b)["origin"] != "FOR")
    assert (promo.origem, promo.destino, promo.milhas, promo.preco, promo.tipo_viagem) == ("FOR", "GRU", 49000, 1077.84, "ida_volta")
    assert (promo.data_inicio, promo.data_fim, promo.link_fonte) == (IDA, VOLTA, f"/voos?ida={ida.id}&volta={volta.id}")
    assert [m.cliente.nome for m in promo.matches] == ["Ana Lima"]
    assert "Ida: FOR → GRU" in promo.texto_original and "Volta: GRU → FOR" in promo.texto_original
    assert "49.000 milhas + R$ 97,84 de taxas, por pessoa" in promo.texto_original

    # ida e volta sem programa em comum: não dá para montar uma promoção de um programa só
    class CadaSentidoUmPrograma(VoeMilhasFalso):
        def __call__(self, pedido):
            if pedido.url.path == "/v1/flights/search":
                self.com_voo = {"Smiles"} if json.loads(pedido.content)["origin"] == "FOR" else {"Latam"}
            return super().__call__(pedido)

    monkeypatch.setattr(vm, "_novo_cliente", CadaSentidoUmPrograma().cliente)
    outro_dia = {**ida_e_volta, "data_ida": (IDA + timedelta(days=2)).isoformat(),
                 "data_volta": (VOLTA + timedelta(days=2)).isoformat()}       # outras datas: nada de resposta guardada
    r = emissor.post("/voos/buscar", data=outro_dia)
    assert "A ida e a volta não têm voo do mesmo programa: nada foi para a Fila de envio." in r.text
    assert len(_do_voemilhas(db)) == 1

    # a volta falhou: a busca ficou pela metade e nada vai para a fila
    class VoltaFalha(VoeMilhasFalso):
        def __call__(self, pedido):
            if pedido.url.path == "/v1/flights/search" and json.loads(pedido.content)["origin"] == "GRU":
                return httpx.Response(429, json={"success": False})
            return super().__call__(pedido)

    monkeypatch.setattr(vm, "_novo_cliente", VoltaFalha().cliente)
    r = emissor.post("/voos/buscar", data={**ida_e_volta, "data_ida": (IDA + timedelta(days=3)).isoformat(),
                                           "data_volta": (VOLTA + timedelta(days=3)).isoformat()})
    assert "A ida foi buscada, mas a volta não" in r.text and "Fila de envio para conferir" not in r.text
    assert len(_do_voemilhas(db)) == 1

    # um defeito na hora de pôr na fila não derruba a busca (os créditos já foram gastos)
    monkeypatch.setattr(vm, "_novo_cliente", VoeMilhasFalso().cliente)
    monkeypatch.setattr(voemilhas_fila, "por_na_fila", lambda *a, **k: 1 / 0)
    r = emissor.post("/voos/buscar", data={"origem": "FOR", "destino": "GRU", "data_ida": (IDA + timedelta(days=5)).isoformat(),
                                           "programa": ["Smiles"]})
    assert r.status_code == 200 and "Ida: 1 voo." in r.text and "G3 1612" in r.text
    assert len(_do_voemilhas(db)) == 1


def test_o_mais_barato_compara_em_reais_quando_a_lista_tem_preco(db, falso):
    from app import voemilhas_fila

    # Smiles custa mais milhas que a Azul, mas só a Smiles tem preço na lista: ela vem primeiro (não dá para comparar
    # reais com milhas); entre as que têm preço, vale o menor valor em reais
    falso.com_voo = {"Smiles", "Azul", "Latam"}
    db.add(PrecoPrograma(programa="LATAM Pass", tipo_negocio="B2C", preco_venda=10.0, limite_pontos=0))
    db.commit()
    busca = vm.buscar_voos(db, origem="FOR", destino="GRU", data=IDA, programas=["Smiles", "Azul", "Latam"])
    achado = voemilhas_fila.mais_barato(db, busca)
    assert (achado.ida.programa, achado.milhas, achado.preco) == ("LATAM Pass", 31000, 362.10)   # 31 × R$ 10 + R$ 52,10
    db.add(PrecoPrograma(programa="Smiles", tipo_negocio="B2C", preco_venda=10.0, limite_pontos=0))
    db.commit()
    achado = voemilhas_fila.mais_barato(db, busca)
    assert (achado.ida.programa, achado.preco) == ("Smiles", 293.92)                             # 24,5 × R$ 10 + R$ 48,92
    dados = voemilhas_fila.dados_da_promocao(achado)
    assert (dados.completa, dados.passagem, dados.tipo_viagem, dados.data_inicio, dados.data_fim) == (True, True, "ida", IDA, IDA)
    assert voemilhas_fila.clientes_que_querem(db, dados) == 0
    assert voemilhas_fila.por_na_fila(db, busca).situacao == "sem_cliente"
    assert voemilhas_fila.por_na_fila(db, None).situacao == "sem_voo" and voemilhas_fila.NaFila("sem_voo").recado is None


# ---------------------------------------------------------------- "redondo": do voo achado até os clientes (14/12)


def test_voo_vira_promocao_e_vai_para_os_clientes_escolhidos(db, equipe, falso):
    from app.models import Cliente, Match, Promocao

    db.add(PrecoPrograma(programa="Smiles", tipo_negocio="B2C", preco_venda=20.0, limite_pontos=0))
    db.commit()
    ana = _cliente(db, "Ana Lima", "5585981110001", origem="FOR", destino="GRU")                   # quer o trecho
    bia = _cliente(db, "Bia Souza", "5585981110002", origem="REC", destino="GRU")                  # outra saída
    caio = _cliente(db, "Caio Reis", "5585981110003", origem="FOR", destino="LIS")                 # outro destino
    adm = equipe["admin"]
    adm.post("/voos/buscar", data={"origem": "FOR", "destino": "GRU", "data_ida": IDA.isoformat(), "cabine": "business",
                                   "programa": ["Smiles", "Latam"]})          # executiva: nada vai sozinho para a fila
    busca = db.query(BuscaVoeMilhas).one()
    tela = adm.get(f"/voos?ida={busca.id}").text
    assert tela.count("Mandar para clientes</button>") == 2 and 'name="voo" value="Smiles|G3 1612|' in tela

    # o voo escolhido vira promoção (sem conferência: a pessoa escolheu) e abre a escolha dos clientes
    chave = tela.split('name="voo" value="')[1].split('"')[0]
    r = adm.post("/voos/promocao", data={"ida": busca.id, "voo": chave})
    assert "Mandar para clientes" in r.text and str(r.url).endswith("/mandar")
    promo = db.query(Promocao).filter_by(fonte="voemilhas").one()
    assert (promo.milhas, promo.programa, promo.preco, promo.precisa_revisao) == (24500, "Smiles", 538.92, False)
    assert promo.fonte_detalhe == "escolhido por Administrador"
    # quem quer o trecho já está na fila; quem quer o destino por outra saída aparece como sugestão, com o porquê
    assert [m.cliente.nome for m in promo.matches] == ["Ana Lima"]
    assert "Já na fila (1)" in r.text and "Bia Souza" in r.text and "sai de Recife" in r.text
    assert f'value="{caio.id}"' not in r.text.split("Outro cliente")[0]          # outro destino não é sugerido

    # escolher a Bia (sugestão) e o Caio (pela busca): os dois entram na fila dessa promoção
    r = adm.post(f"/promocoes/{promo.id}/mandar", data={"cliente": [str(bia.id)], "cliente_busca": [f"Caio Reis (#{caio.id})"]})
    assert "2 clientes na Fila de envio com esta promoção" in r.text
    db.expire_all()
    nomes = {m.cliente.nome: m for m in db.query(Match).filter_by(promocao_id=promo.id)}
    assert set(nomes) == {"Ana Lima", "Bia Souza", "Caio Reis"}
    assert nomes["Bia Souza"].interesse.origem == "REC" and nomes["Caio Reis"].interesse is None
    fila = adm.get("/").text
    assert f'id="promo-{promo.id}"' in fila and "Caio Reis" in fila and f'href="/promocoes/{promo.id}/mandar"' in fila
    # de novo os mesmos: não duplica; sem ninguém: avisa
    assert "já estavam na fila" in adm.post(f"/promocoes/{promo.id}/mandar", data={"cliente": [str(bia.id)]}).text
    assert "Escolha pelo menos um cliente." in adm.post(f"/promocoes/{promo.id}/mandar", data={}).text

    # o caminho de volta: na página do cliente, busca de voos e hotéis pelo trecho e promoções para os destinos dele
    davi = _cliente(db, "Davi Melo", "5585981110004", origem="FOR", destino="GRU")
    pagina = adm.get(f"/clientes/{davi.id}").text
    assert "/voos?origem=FOR&destino=GRU" in pagina and "/hoteis?cliente=" in pagina
    assert "Promoções para os destinos dele" in pagina and f'action="/promocoes/{promo.id}/mandar"' in pagina
    adm.post(f"/promocoes/{promo.id}/mandar", data={"cliente": [str(davi.id)]})
    assert "Promoções para os destinos dele" not in adm.get(f"/clientes/{davi.id}").text
    # voo que sumiu da busca
    assert "não está mais na busca" in adm.post("/voos/promocao", data={"ida": busca.id, "voo": "X|Y|Z"}).text
    assert db.query(Cliente).count() == 4


def test_hotel_da_pesquisa_vira_promocao_para_mandar(db, equipe):
    from app.models import Cliente, Interesse, Match, Promocao

    ana = Cliente(nome="Ana Lima", telefone="5585981119991", ativo=True)
    ana.interesses.append(Interesse(origem="FOR", destino="GRU", ativo=True))
    db.add(ana)
    db.commit()
    adm = equipe["admin"]
    r = adm.post("/hoteis/promocao", data={"nome": "Hotel Exemplo Paulista", "cidade": "São Paulo", "entrada": IDA.isoformat(),
                                           "saida": VOLTA.isoformat(), "preco_total": "2100.5", "preco_noite": "300.07",
                                           "estrelas": "4", "adultos": "2", "cliente": str(ana.id)})
    assert str(r.url).endswith(f"/mandar?cliente={ana.id}")
    p = db.query(Promocao).one()
    assert (p.tipo, p.titulo, p.destino, p.preco, p.data_inicio) == ("hotel", "Hotel Exemplo Paulista", "SAO", 2100.5, IDA)
    assert "7 noites" in p.resumo and "preço total" in p.resumo
    assert "Ana Lima" in r.text                         # quer São Paulo: já entrou ou vem marcada
    adm.post(f"/promocoes/{p.id}/mandar", data={"cliente": [str(ana.id)]})
    assert db.query(Match).filter_by(promocao_id=p.id, cliente_id=ana.id).count() == 1
    # sem preço não vira promoção
    assert "não tem preço" in adm.post("/hoteis/promocao", data={"nome": "Sem preço", "cidade": "Recife"}).text
    assert db.query(Promocao).count() == 1 and db.query(Cliente).count() == 1


def test_mvo_tira_a_tap_de_voo_nacional(db, equipe, falso):
    emissor = equipe["emissor"]
    r = emissor.post("/voos/buscar", data={"origem": "FOR", "destino": "GRU", "data_ida": IDA.isoformat(),
                                           "programa": ["Smiles", "TAP"]})
    assert "a TAP ficou de fora" in r.text
    assert [json.loads(p.content)["programs"] for p in falso.pedidos] == [["Smiles"]]
    r = emissor.post("/voos/buscar", data={"origem": "FOR", "destino": "GRU", "data_ida": IDA.isoformat(), "programa": ["TAP"]})
    assert "A TAP não faz voos dentro do Brasil" in r.text and len(falso.pedidos) == 1
    emissor.post("/voos/buscar", data={"origem": "FOR", "destino": "LIS", "data_ida": IDA.isoformat(),
                                       "programa": ["Smiles", "TAP"]})
    assert json.loads(falso.pedidos[-1].content)["programs"] == ["Smiles", "TAP"]


def test_mvo_busca_companhia_por_companhia(db, equipe, falso):
    """O MVO no desenho do portal (15/12): plano, uma consulta por companhia, os cartões chegando, o mais barato na
    Fila de envio no fim e a tela reaberta com as buscas de cada sentido."""
    from app.models import Promocao

    db.add(PrecoPrograma(programa="Smiles", tipo_negocio="B2C", preco_venda=20.0, limite_pontos=0))
    db.commit()
    _cliente(db, "Ana Lima", "5585981110001", origem="FOR", destino="GRU")
    adm, fetch = equipe["admin"], {"x-requested-with": "fetch"}
    dados = {"origem": "Fortaleza", "destino": "GRU", "data_ida": IDA.isoformat(), "data_volta": VOLTA.isoformat(),
             "passageiros": "1", "cabine": "economy", "para": "B2C", "programa": ["Smiles", "Latam", "TAP"]}
    plano = adm.post("/voos/buscar", data=dados, headers=fetch).json()
    assert [(e["sentido"], e["programa"]) for e in plano["etapas"]] == [
        ("ida", "Latam"), ("ida", "Smiles"), ("volta", "Latam"), ("volta", "Smiles")]   # nacional: sem a TAP
    assert "a TAP ficou de fora" in plano["aviso"] and plano["fila_url"] == "/voos/fila" and falso.pedidos == []
    respostas = [adm.post(e["url"], data=e["dados"], headers=fetch).json() for e in plano["etapas"]]
    assert [r["estado"] for r in respostas] == ["ok", "ok", "ok", "ok"] and len(falso.pedidos) == 4
    assert all(r["busca_id"] for r in respostas) and 'data-chave="Smiles|G3 1612|08:15"' in respostas[1]["html"]
    assert "Mandar para clientes" in respostas[1]["html"] and "Contas" in respostas[1]["html"]
    assert "R$ 538,92" in respostas[1]["html"] and "por pessoa, com a taxa de embarque" in respostas[1]["html"]
    ida = ",".join(str(r["busca_id"]) for r in respostas[:2])
    volta = ",".join(str(r["busca_id"]) for r in respostas[2:])
    # fim da busca: o par mais barato do mesmo programa vai para a Fila de envio, para conferir
    fila = adm.post("/voos/fila", data={"ida": ida, "volta": volta}, headers=fetch).json()
    assert "entrou na Fila de envio para conferir" in fila["recado"]
    promo = db.query(Promocao).filter_by(fonte="voemilhas").one()
    assert promo.link_fonte == f"/voos?ida={ida}&volta={volta}" and promo.precisa_revisao
    # a tela reaberta com as buscas de cada sentido junta as companhias
    tela = adm.get(f"/voos?ida={ida}&volta={volta}&para=B2C").text
    assert tela.count('name="escolha-ida"') == 2 and tela.count('name="escolha-volta"') == 2
    assert 'data-programa="Smiles" data-estado="ok"' in tela and "LA 3308" in tela
    # Mandar para clientes com o par escolhido (cada sentido com as buscas dele)
    r = adm.post("/voos/promocao", data={"ida": ida, "voo": "Smiles|G3 1612|08:15", "volta": volta,
                                         "voo_volta": "Smiles|G3 1612|08:15"})
    assert str(r.url).endswith("/mandar")
    # a mesma companhia de novo logo depois: resposta guardada, sem gastar
    de_novo = adm.post(plano["etapas"][1]["url"], data=plano["etapas"][1]["dados"], headers=fetch).json()
    assert de_novo["cache"] is True and len(falso.pedidos) == 4
    # com "Buscar de novo", consulta outra vez
    forcado = adm.post(plano["etapas"][1]["url"], data={**plano["etapas"][1]["dados"], "forcar": "1"}, headers=fetch).json()
    assert forcado["cache"] is False and len(falso.pedidos) == 5
    # recusas do plano vêm como recado; o cartão da Fila abre a tela já buscando
    r = adm.post("/voos/buscar", data={**dados, "destino": ""}, headers=fetch)
    assert r.status_code == 400 and "Escolha a origem e o destino" in r.json()["erro"]
    tela = adm.get("/voos?origem=FOR&destino=GRU&data_ida=" + IDA.isoformat() + "&programa=Smiles&auto=1").text
    assert "auto: true" in tela and 'name="destino" value="GRU"' in tela


def test_hoteis_em_milhas_provedor_por_provedor(db, equipe, falso):
    """Hotéis em milhas no desenho da busca de voos (15/12): plano, um provedor de cada vez, os cartões com pontos,
    taxas e o preço pela Lista de preços, e a tela reaberta juntando as buscas."""
    db.add(PrecoPrograma(programa="Azul Fidelidade", tipo_negocio="B2C", preco_venda=20.0, limite_pontos=0))
    db.commit()
    adm, fetch = equipe["admin"], {"x-requested-with": "fetch"}
    dados = {"destino_id": "2042", "destino_nome": "Maceió", "destino_tipo": "M", "entrada": IDA.isoformat(),
             "saida": VOLTA.isoformat(), "adultos": "2", "criancas": "1", "provedor": ["smiles", "azul"], "para": "B2C"}
    plano = adm.post("/voos/hoteis/buscar", data=dados, headers=fetch).json()
    assert [e["programa"] for e in plano["etapas"]] == ["azul", "smiles"] and falso.pedidos == []
    assert plano["hospedes"] == "2 adultos, 1 criança" and plano["destino"] == "Maceió" and plano["noites"] == 7
    assert [c["logo"] for c in plano["companhias"]] == ["/static/companhias/azul.png", "/static/companhias/gol.png"]
    respostas = [adm.post(e["url"], data=e["dados"], headers=fetch).json() for e in plano["etapas"]]
    assert [r["estado"] for r in respostas] == ["ok", "vazio"] and len(falso.pedidos) == 2
    html = respostas[0]["html"]
    assert "Hotel Praia Azul" in html and "45.000 pontos" in html and "+ R$ 120,50 de taxas" in html
    assert "R$ 1.020,50" in html and "7 noites" in html and 'src="https://exemplo.com/foto.jpg"' in html
    assert "Duplo" in html and 'action="/hoteis/promocao"' in html and 'name="preco_total" value="1020.5"' in html
    assert respostas[0]["menor"] == 45000 and respostas[1]["html"] == ""
    ids = ",".join(str(r["busca_id"]) for r in respostas)
    tela = adm.get(f"/voos/hoteis?busca={ids}&para=B2C").text
    assert 'data-programa="azul" data-estado="ok"' in tela and 'data-programa="smiles" data-estado="vazio"' in tela
    assert tela.count('class="ht-hotel"') == 1 and "Conferir a resposta do Voe Milhas" in tela and "hotelName" in tela
    assert 'value="2042"' in tela and "ids: [" in tela
    # o mesmo destino tem um código em cada provedor: cada etapa leva o seu
    outro = adm.post("/voos/hoteis/buscar", headers=fetch,
                     data={**dados, "destino_ids": '{"azul": "2042", "smiles": "9911", "x": "1"}'}).json()
    assert [e["dados"]["destino_id"] for e in outro["etapas"]] == ["2042", "9911"]
    # e o nome de cada um: o mais comprido ("Fortaleza, Ceara, Brasil", da Azul) ia para os dois
    nomes = adm.post("/voos/hoteis/buscar", headers=fetch,
                     data={**dados, "destino_nome": "Fortaleza, Ceara, Brasil", "destino_ids": '{"azul": "694", "smiles": "1131"}',
                           "destino_nomes": '{"azul": "Fortaleza, Ceara, Brasil", "smiles": "Fortaleza"}'}).json()
    assert [(e["dados"]["destino_id"], e["dados"]["destino_nome"]) for e in nomes["etapas"]] == [
        ("694", "Fortaleza, Ceara, Brasil"), ("1131", "Fortaleza")]
    assert [e["dados"]["destino_nome"] for e in outro["etapas"]] == [dados["destino_nome"]] * 2   # sem nomes: o de sempre
    # 18/12: provedor sem código próprio fica de fora (antes ia com o código do outro e voltava hotel de outra cidade)
    so_azul = adm.post("/voos/hoteis/buscar", headers=fetch, data={**dados, "destino_ids": '{"azul": "694"}'}).json()
    assert [(e["programa"], e["dados"]["destino_id"]) for e in so_azul["etapas"]] == [("azul", "694")]
    assert so_azul["sem_destino"] == ["Smiles Viagens"]
    nenhum = adm.post("/voos/hoteis/buscar", headers=fetch, data={**dados, "provedor": ["smiles"], "destino_ids": '{"azul": "694"}'})
    assert nenhum.status_code == 400 and "não tem esse destino" in nenhum.json()["erro"]
    assert 'name="destino_ids" value="{&#34;azul&#34;: &#34;2042&#34;, &#34;smiles&#34;: &#34;2042&#34;}"' in tela
    # recusas do plano vêm como recado, sem consultar
    r = adm.post("/voos/hoteis/buscar", data={**dados, "destino_id": ""}, headers=fetch)
    assert r.status_code == 400 and "Escolha o destino" in r.json()["erro"]
    r = adm.post("/voos/hoteis/buscar", data={**dados, "provedor": []}, headers=fetch)
    assert r.status_code == 400 and "Marque pelo menos um" in r.json()["erro"]
    assert len(falso.pedidos) == 2
    # o cartão da Fila e a tela em reais abrem esta tela já buscando
    tela = adm.get("/voos/hoteis?destino_id=2042&destino_nome=Maceió&cidade=Maceió&entrada=" + IDA.isoformat()
                   + "&saida=" + VOLTA.isoformat() + "&provedor=azul&auto=1").text
    assert "auto: true" in tela and 'value="azul" checked' in tela and 'value="smiles" checked' not in tela


def test_cartoes_de_hotel_leem_formatos_diferentes(db):
    """A documentação não mostra a resposta dos hotéis: os cartões acham os campos pelos nomes prováveis."""
    from app.models_mvo import BuscaVoeMilhas

    resposta = {"success": True, "hotels": [
        {"hotel": {"name": "Pousada Maré", "address": {"city": "Maragogi", "street": "Rua A"}},
         "price": {"points": "38.500", "taxes": "R$ 89,90"}, "starRating": 3, "images": [{"url": "https://x.com/a.jpg"}],
         "provider": "smiles"},
        {"name": "Resort Sol", "rooms": [{"roomName": "Luxo", "points": 90000, "tax": 300},
                                         {"roomName": "Standard", "points": 70000, "tax": 210.5}], "stars": "5"},
        {"name": "Sem preço", "stars": 9},
        "lixo"]}
    busca = BuscaVoeMilhas(tipo="hoteis", chave="x", parametros=json.dumps({"providers": ["azul"]}),
                           resposta=json.dumps(resposta))
    db.add(busca)
    db.commit()
    hoteis = vm.hoteis_cartoes(db, busca)
    assert [(h.nome, h.milhas, h.taxa, h.estrelas, h.provedor) for h in hoteis] == [
        ("Pousada Maré", 38500, 89.9, 3, "smiles"), ("Resort Sol", 70000, 210.5, 5, "azul"),
        ("Sem preço", None, 0.0, None, "azul")]
    assert hoteis[0].foto == "https://x.com/a.jpg" and "Maragogi" in hoteis[0].lugar and hoteis[1].quarto == "Standard"
    assert hoteis[0].venda is None   # sem preço na lista


def test_hoteis_em_reais_com_a_chave_para_milhas(db, equipe, monkeypatch):
    """A tela Hotéis (em reais) no desenho novo: a chave Em reais ⇄ Em milhas para quem pode buscar no Voe Milhas,
    e os filtros e o cliente em "Filtros e cliente"."""
    from app.config import settings

    monkeypatch.setattr(settings, "serpapi_key", "x")
    tela = equipe["admin"].get("/hoteis").text
    assert 'name="moeda" value="reais" checked' in tela and 'name="moeda" value="milhas"' in tela
    assert 'method="get" action="/hoteis"' in tela and "Filtros e cliente" in tela and 'name="comodidade"' in tela
    assert 'name="cidade"' in tela and 'data-acao-milhas="/voos/hoteis"' in tela and "/static/busca-hoteis.js" in tela


def test_hotel_com_o_formato_real_da_smiles():
    """18/12: a resposta real da Smiles traz preço em reais (miles nulo), regime por quarto, cancelamento, nota,
    comodidades e posição; tudo isso vira filtro na tela."""
    from app import voemilhas as vm

    item = {"id": "smiles-1", "provider": "smiles", "name": "Hotel Beira Mar", "stars": 4, "address": "Av. Beira Mar 1, Fortaleza BR",
            "city": "", "lat": -3.72, "lng": -38.49, "thumb": "https://media.exemplo.com/1.jpg", "rating": 4.6,
            "facilities": ["Piscina", "Wi-Fi grátis", "Piscina"], "roomName": "Standard Twin", "boardTypes": ["Somente Apartamento"],
            "refundable": False, "miles": None, "milesClub": None, "taxes": 39.48, "price": 948.8, "pricePerThousand": 16,
            "rooms": [{"name": "TWC - Quarto", "boardTypes": ["BreakFast"], "refundable": True, "miles": None, "price": 1094.4},
                      {"name": "Suíte", "boardTypes": ["Café da manhã + jantar"], "price": 2000}]}
    h = vm._hotel_de(item, "smiles")
    assert (h.milhas, h.reais, h.taxa, h.estrelas, h.nota) == (None, 948.8, 39.48, 4, 4.6)
    assert h.regimes == ["Somente quarto", "Café da manhã", "Meia pensão"] and h.reembolsavel is True
    assert h.comodidades == ["Piscina", "Wi-Fi grátis"] and (h.lat, h.lng) == (-3.72, -38.49) and h.quarto == "Standard Twin"
    assert [vm.regime(t) for t in ("All Inclusive", "Full Board", "Room only", "Half Board", "Café da manhã", "Somente hospedagem")] == [
        "All inclusive", "Pensão completa", "Somente quarto", "Meia pensão", "Café da manhã", "Somente quarto"]
    assert vm._hotel_de(dict(item, lat=0, lng=0, rating=9), "smiles").lat is None and vm._hotel_de(dict(item, rating=9), "smiles").nota == 4.5


def test_azul_fora_do_ar_nao_vira_sem_hotel_e_nao_fica_guardada(db, equipe, falso):
    """18/12: a Azul voltava vazia (providers_succeeded sem ela, ~29 s). A tela dizia "Sem hotel nessas datas" e a
    resposta vazia era repetida por 20 minutos. Agora aparece como falha e a próxima busca consulta de novo."""
    from app.models_mvo import BuscaVoeMilhas

    falso.respostas["/hotels/search"] = {"success": True, "meta": {"providers_requested": ["azul"], "providers_succeeded": [],
                                                                    "credits_charged": 0, "total_results": 0, "latency_ms": 28686},
                                         "results": []}
    adm, fetch = equipe["admin"], {"x-requested-with": "fetch"}
    dados = {"provedor": "azul", "destino_id": "694", "destino_nome": "Fortaleza, Ceara, Brasil", "destino_tipo": "M",
             "entrada": IDA.isoformat(), "saida": VOLTA.isoformat(), "adultos": "2", "criancas": "0", "para": "B2C"}
    r = adm.post("/voos/hoteis/etapa", data=dados, headers=fetch).json()
    assert r["estado"] == "erro" and "Voltou vazio do Voe Milhas em 29 s" in r["recado"]
    adm.post("/voos/hoteis/etapa", data=dados, headers=fetch)
    assert len(falso.pedidos) == 2                       # a vazia não é reaproveitada: consulta de novo
    tela = adm.get(f"/voos/hoteis?busca={r['busca_id']}").text
    assert 'data-programa="azul" data-estado="erro"' in tela and "falha do provedor" in tela
    b = db.get(BuscaVoeMilhas, r["busca_id"])
    assert vm.provedor_falhou(b, "azul") and not vm.provedor_falhou(b, "smiles")
    # vazio rápido (a Smiles sem hotel, ~1 s) continua sendo "sem hotel nessas datas"
    falso.respostas["/hotels/search"]["meta"]["latency_ms"] = 1252
    assert adm.post("/voos/hoteis/etapa", data=dados, headers=fetch).json()["estado"] == "vazio"


def test_escolher_o_tipo_de_quarto_no_cartao_do_hotel(db, equipe, falso):
    """18/12: "quando achar hotel quero que na parte de clicar no hotel seja possivel selecioanr o tipo do querto".
    Cada quarto da resposta (formato real da Smiles, com repetidos) vira uma opção com regime, cancelamento e preço;
    o escolhido muda o valor, o texto do Copiar e o que vai para Mandar para clientes."""
    db.add(PrecoPrograma(programa="Azul Fidelidade", tipo_negocio="B2C", preco_venda=20.0, limite_pontos=0))
    db.commit()
    multa = {"refundable": True, "penalties": [{"name": "Multa", "price": {"currency": "BRL", "amount": 263.2}}]}
    quartos = [
        {"code": "1", "name": "TWC - Quarto padrão com 2 camas de solteiro", "boardTypes": ["Somente Apartamento"], "refundable": True,
         "cancelUntil": "2027-01-14T21:00:00-03:00", "cancellationPolicies": multa, "points": 30000},
        {"code": "1", "name": "TWC - Quarto padrão com 2 camas de solteiro", "boardTypes": ["Somente Apartamento"], "refundable": True,
         "cancelUntil": "2027-01-14T21:00:00-03:00", "cancellationPolicies": multa, "points": 30000},       # repetido
        {"code": "2", "name": "DBC - Quarto padrão com 1 cama de casal", "boardTypes": ["BreakFast"], "refundable": False,
         "points": 36000},
        {"code": "3", "name": "Suíte", "boardTypes": ["BreakFast"], "available": False, "points": 50000},      # esgotado
    ]
    falso.respostas["/hotels/search"] = {"success": True, "meta": {"providers_requested": ["azul"], "providers_succeeded": ["azul"],
                                                                    "credits_charged": 1, "total_results": 1, "latency_ms": 3000},
                                         "results": [{"name": "Hotel Beira Mar", "provider": "azul", "points": 30000, "taxes": 50,
                                                      "roomName": "Standard Twin", "rooms": quartos}]}
    adm, fetch = equipe["admin"], {"x-requested-with": "fetch"}
    dados = {"provedor": "azul", "destino_id": "694", "destino_nome": "Fortaleza", "destino_tipo": "M",
             "entrada": IDA.isoformat(), "saida": VOLTA.isoformat(), "adultos": "2", "criancas": "0", "para": "B2C"}
    html = adm.post("/voos/hoteis/etapa", data=dados, headers=fetch).json()["html"]
    assert 'class="ht-hotel com-quartos"' in html and "2 opções" in html and "Tipo de quarto" in html
    assert html.count('type="radio"') == 2 and "Suíte" not in html and "TWC -" not in html
    assert "Quarto padrão com 2 camas de solteiro · Somente quarto" in html and "Cancelamento grátis até 14/01" in html
    assert "Não reembolsável" in html and "Café da manhã" in html
    # venda pela Lista de preços em cada quarto: 30.000 × R$ 20 + R$ 50 = R$ 650; 36.000 → R$ 770
    assert 'data-venda="650.0"' in html and 'data-venda="770.0"' in html and "venda R$ 770,00" in html
    assert 'value="0" checked' in html and 'name="quarto" value="Quarto padrão com 2 camas de solteiro · Somente quarto"' in html
    # o texto do Copiar de cada quarto leva o quarto, o cancelamento e o preço dele
    import html as h
    texto = h.unescape(html)
    assert "🛏️ Quarto padrão com 1 cama de casal · Café da manhã\n❗ Não reembolsável\n💰 R$ 770,00" in texto
    assert "🛏️ Quarto padrão com 2 camas de solteiro · Somente quarto\n✅ Cancelamento grátis até 14/01/2027\n💰 R$ 650,00" in texto
    # o quarto escolhido vai no resumo da promoção
    r = adm.post("/hoteis/promocao", data={"nome": "Hotel Beira Mar", "cidade": "Fortaleza", "entrada": IDA.isoformat(),
                                           "saida": VOLTA.isoformat(), "preco_total": "770", "adultos": "2",
                                           "quarto": "Quarto padrão com 1 cama de casal · Café da manhã"}, follow_redirects=False)
    from app.models import Promocao
    assert r.status_code in (302, 303) and "Café da manhã" in db.query(Promocao).order_by(Promocao.id.desc()).first().resumo


def test_preco_do_hotel_fora_da_lista_de_quartos_entra_como_opcao():
    from app import voemilhas as vm

    item = {"name": "Hotel", "provider": "smiles", "price": 948.8, "roomName": "Standard Twin", "boardTypes": ["Somente Apartamento"],
            "refundable": False, "rooms": [{"name": "Suíte", "boardTypes": ["BreakFast"], "price": 1094.4},
                                           {"name": "Sem preço"}]}
    h = vm._hotel_de(item, "smiles")
    assert [(q.nome, q.reais, q.regime) for q in h.quartos] == [("Standard Twin", 948.8, "Somente quarto"), ("Suíte", 1094.4, "Café da manhã")]


def test_paradas_cidade_e_tempo_de_espera():
    """23/12: "preciso que mostre o tempo total de viagem, o tempo da parada e a cidade onde vai ter parada"."""
    trecho = lambda sai, de, chega, em, minutos=None: {"departureTime": sai, "departureAirport": de, "arrivalTime": chega,   # noqa: E731
                                                       "arrivalAirport": em, **({"durationMinutes": minutos} if minutos else {})}
    uma = vm.paradas_do_voo({"stops": 1, "connections": ["BSB"], "segments": [trecho("09:05", "GRU", "10:50", "BSB"),
                                                                             trecho("12:10", "BSB", "16:55", "SSA")]})
    assert [(p.aeroporto, p.minutos, p.cidade, p.espera, p.lugar) for p in uma] == [("BSB", 80, "Brasília", "1h20", "Brasília (BSB)")]
    # a espera atravessa a meia-noite; duas paradas; aeroporto que o MVO não conhece fica com o código
    duas = vm.paradas_do_voo({"stops": 2, "segments": [trecho("20:00", "FOR", "23:30", "GRU"), trecho("00:45", "GRU", "04:00", "XQZ"),
                                                       trecho("04:50", "XQZ", "07:00", "GIG")]})
    assert [(p.aeroporto, p.minutos) for p in duas] == [("GRU", 75), ("XQZ", 50)] and duas[1].lugar == "XQZ"
    # como no exemplo da documentação: um trecho só para um voo com parada → vale `connections`, sem inventar a espera
    so_cidade = vm.paradas_do_voo({"stops": 1, "connections": ["BSB"], "segments": [trecho("09:05", "GRU", "10:50", "BSB")]})
    assert [(p.aeroporto, p.minutos, p.espera) for p in so_cidade] == [("BSB", None, "")]
    # sem horário de um dos trechos, mas com as durações: espera = total − tempo voado
    pela_conta = vm.paradas_do_voo({"stops": 1, "duration": "7h 50min", "connections": ["BSB"],
                                    "segments": [{"arrivalAirport": "BSB", "durationMinutes": 105},
                                                 {"departureAirport": "BSB", "durationMinutes": 285}]})
    assert pela_conta[0].minutos == 80
    assert vm.paradas_do_voo({"stops": 0, "segments": [trecho("08:00", "FOR", "11:00", "GRU")]}) == []
    assert vm.paradas_do_voo({"stops": 1}) == [] and vm._duracao_minutos({"duration": "45min"}) == 45
    v = vm.Voo("Smiles", "Smiles", "G31456", "GOL", "GRU", "SSA", "09:05", "16:55", 470, 1, 18600, 35.75, "economy", conexoes=uma)
    assert v.duracao == "7h50" and v.paradas_detalhe == "1 parada em Brasília (1h20 de espera)"
    v.conexoes, v.paradas = duas, 2
    assert v.paradas_detalhe == "2 paradas: São Paulo (1h15) e XQZ (50 min)"
    v.conexoes, v.paradas = [], 1
    assert v.paradas_detalhe == "1 parada"


def test_cartao_e_texto_do_voo_mostram_a_parada(db, equipe, falso):
    db.add(PrecoPrograma(programa="LATAM Pass", tipo_negocio="B2C", preco_venda=30.0, limite_pontos=0))
    db.commit()
    import html as h

    tela = equipe["admin"].post("/voos/buscar", data={"origem": "FOR", "destino": "GRU", "data_ida": IDA.isoformat(), "passageiros": "1",
                                                     "cabine": "economy", "programa": ["Latam", "Smiles"], "para": "B2C"}).text
    texto = h.unescape(tela)
    assert "<b>4h40</b> no total" in tela and "1 parada" in tela
    assert '<b>Brasília</b> <span class="pv-escala-cod">BSB</span> · 1h20' in tela and 'title="Parada em Brasília (BSB): 1h20 de espera"' in tela
    assert "⏱️ 4h40 de viagem · 1 parada em Brasília (1h20 de espera)" in texto
    assert "⏱️ 3h10 de viagem\n" in texto and "· direto ·" in texto          # o voo direto da Smiles


def test_mandar_pelo_whatsapp_na_busca_de_voos(db, equipe, falso):
    """23/12: "queria poder enviar sem ser do mesmo programa e quando apertar para enviar ele manda para o whatsapp;
    o mvo pergunta o numero e abre o whatsapp web" (a busca de voos da Fila de envio e a de Buscar voos)."""
    from app.models_mvo import RegistroAcesso

    adm = equipe["admin"]
    for pagina in ("/", "/voos"):
        tela = adm.get(pagina).text
        assert "data-zap-caixa" in tela and 'id="zap-numero" type="tel"' in tela and "Abrir o WhatsApp" in tela, pagina
        assert '<span class="pv-longo">Mandar pelo WhatsApp</span>' in tela and "data-form-fila hidden" in tela
        assert "pôr na Fila de envio" in tela and "busca-voos.js" in tela
    # cada voo tem o botão WhatsApp, com o texto pronto no cartão
    tela = adm.post("/voos/buscar", data={"origem": "FOR", "destino": "GRU", "data_ida": IDA.isoformat(), "passageiros": "1",
                                          "cabine": "economy", "programa": ["Latam", "Smiles"], "para": "B2C"}).text
    assert tela.count("data-zap-voo") == 2 and 'data-cotacao="✈️' in tela
    # o que fica no Registro de acessos: quem, o resumo e só o final do número
    r = adm.post("/voos/whatsapp", data={"final": "5585999991234", "resumo": "Azul 02:30 → 07:20 + GOL 09:10 → 12:25"})
    assert r.json() == {"ok": True}
    reg = db.query(RegistroAcesso).filter_by(acao="voo_whatsapp").one()
    assert reg.alvo == "número com final 1234" and "GOL 09:10" in reg.detalhe and "99999" not in (reg.alvo + reg.detalhe)
    assert equipe["atendente"].post("/voos/whatsapp", data={"final": "1234"}).status_code == 403
    # o script monta a mensagem das duas pernas (de qualquer programa), abre o WhatsApp Web e confere o número
    js = open("app/static/busca-voos.js", encoding="utf-8").read()
    assert "https://web.whatsapp.com/send?phone=" in js and "https://api.whatsapp.com/send?phone=" in js
    assert "function textoDoPar" in js and "Total da ida e volta" in js and "function numeroDoZap" in js
