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
                           "cabin": corpo.get("cabin", "economy")} for p in ok]
            self.saldo -= len(ok)
            self.usados += len(ok)
            return httpx.Response(200, json={"success": True, "meta": {
                **{k: corpo.get(k) for k in ("origin", "destination", "departureDate", "passengers", "cabin")},
                "programs_requested": corpo["programs"], "programs_succeeded": ok, "credits_charged": len(ok),
                "remaining_credits": self.saldo, "total_results": len(resultados), "latency_ms": 2340},
                "results": resultados})
        if caminho == "/v1/hotels/search":
            ok = [p for p in corpo["providers"] if p == "azul"]
            self.saldo -= len(ok)
            return httpx.Response(200, json={"success": True, "meta": {
                "providers_succeeded": ok, "credits_charged": len(ok), "remaining_credits": self.saldo},
                "results": [{"hotelName": "Hotel Praia Azul", "provider": "azul", "points": 45000, "taxes": 120.5,
                             "stars": 4, "image": "https://exemplo.com/foto.jpg", "rooms": [{"name": "Duplo"}]}]})
        return httpx.Response(404, json={"success": False})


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


def test_teto_do_mes(db, falso):
    vm.salvar(db, {"teto_mes": "3"})
    vm.buscar_voos(db, origem="FOR", destino="GRU", data=IDA, programas=["Smiles", "Latam", "Azul"])   # gasta 2
    assert vm.creditos_do_mes(db) == 2
    with pytest.raises(vm.FalhaVoeMilhas, match="teto do mês é 3") as erro:   # 2 usados + até 2 passaria do teto
        vm.buscar_voos(db, origem="FOR", destino="REC", data=IDA, programas=["Smiles", "Latam"])
    assert erro.value.codigo == "teto" and len(falso.pedidos) == 1
    vm.buscar_voos(db, origem="FOR", destino="REC", data=IDA, programas=["Smiles"])   # 2 + 1 cabe
    assert vm.creditos_do_mes(db) == 3
    # a resposta guardada continua valendo mesmo com o teto cheio (não gasta)
    assert vm.buscar_voos(db, origem="FOR", destino="REC", data=IDA, programas=["Smiles"]).do_cache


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

        # IP não liberado: o teste explica o que fazer
        servidor.ip_liberado = False
        assert "não liberou o IP deste servidor" in adm.post("/configuracoes/voemilhas", data={"acao": "testar"}).text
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
    assert 'name="programa" value="TAP" checked' not in tela and "Pode gastar até" in tela

    # ida e volta: duas consultas (FOR → GRU e GRU → FOR), créditos nos dois sentidos
    r = emissor.post("/voos/buscar", data={"origem": "Fortaleza", "destino": "gru", "data_ida": IDA.isoformat(),
                                           "data_volta": VOLTA.isoformat(), "passageiros": "1",
                                           "programa": ["Smiles", "Latam", "Azul"]})
    assert r.status_code == 200 and len(falso.pedidos) == 2
    assert [json.loads(p.content)["origin"] for p in falso.pedidos] == ["FOR", "GRU"]
    assert "Ida: 2 voos, 2 créditos." in r.text and "Volta: 2 voos, 2 créditos." in r.text
    assert "Ida · Fortaleza (FOR) → São Paulo (GRU)" in r.text and "Volta · São Paulo (GRU) → Fortaleza (FOR)" in r.text
    assert "G3 1612" in r.text and "24.500" in r.text and "R$ 538,92" in r.text     # 24,5 milheiros × R$ 20 + R$ 48,92
    assert "sem preço na lista" in r.text and "Azul Fidelidade: sem voo" in r.text
    assert "Mais barato na ida e na volta" in r.text and "R$ 1.077,84" in r.text
    assert "/disponibilidade?programa=Smiles&pontos=24%2C5&passageiros=1" in r.text
    assert "por pessoa, com a taxa de embarque" in r.text                           # o texto do botão Copiar
    assert "Custo no estoque" not in r.text                                         # o Emissor não vê custos
    assert "Custo no estoque" in adm.get(str(r.url).replace("http://testserver", "")).text

    # recarregar a página dos resultados não consulta de novo; repetir a busca usa a resposta guardada
    emissor.get(str(r.url).replace("http://testserver", ""))
    r2 = emissor.post("/voos/buscar", data={"origem": "FOR", "destino": "GRU", "data_ida": IDA.isoformat(),
                                            "programa": ["Smiles", "Latam", "Azul"]})
    assert len(falso.pedidos) == 2 and "sem gastar crédito" in r2.text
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
    assert "1 hotel, 1 crédito." in r.text and "Hotel Praia Azul" in r.text and "45.000" in r.text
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
