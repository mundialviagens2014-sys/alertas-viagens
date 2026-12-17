"""Computador virtual na nuvem: um computador por pessoa (vm/gerente.py) e o porteiro mandando cada sessão para o
computador da própria pessoa."""
import http.client
import importlib.util
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

VM = Path(__file__).resolve().parents[1] / "vm"
SEGREDO = "pc_" + "y" * 48


def _modulo(nome: str):
    spec = importlib.util.spec_from_file_location(f"vm_{nome}", VM / f"{nome}.py")
    modulo = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = modulo
    spec.loader.exec_module(modulo)
    return modulo


gerente = _modulo("gerente")
porteiro = _modulo("porteiro")

TCP_OUVINDO = """  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode
   0: 00000000:0BB8 00000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 1 1
   1: 0100007F:1F92 00000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 2 1
"""
TCP_CONECTADO = TCP_OUVINDO + """   2: 0300A8C0:0BB8 0200A8C0:C350 01 00000000:00000000 00:00000000 00000000     0        0 3 1
   3: 0100007F:1F92 0100007F:D2F0 01 00000000:00000000 00:00000000 00000000     0        0 4 1
"""


def test_conexoes_da_tela():
    assert gerente.conexoes_da_tela("") == (False, 0)
    assert gerente.conexoes_da_tela(TCP_OUVINDO) == (True, 0)
    assert gerente.conexoes_da_tela(TCP_CONECTADO) == (True, 1)  # a conexão interna (porta 8082) não conta
    assert gerente.conexoes_da_tela("lixo\n0: sem dois pontos\n") == (False, 0)


def test_configuracao_e_especificacao(tmp_path):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:       24379824 kB\nMemFree: 1 kB\n")
    assert gerente.maximo_padrao(gerente.memoria_da_maquina(str(meminfo))) == 9
    assert gerente.maximo_padrao(11.6) == 4 and gerente.maximo_padrao(1) == 1
    assert gerente.memoria_da_maquina(str(tmp_path / "nada")) == 0
    for ruim in ("", "0", "-3", "3a", "1234567890", None, "../1"):
        assert gerente.usuario_valido(ruim) is None, ruim
    assert gerente.usuario_valido("7") == 7 and gerente.nome_do_computador(7) == "mvo-pc-c7"

    cfg = gerente.Config({"MVO_ORIGENS": "https://mvo.exemplo.com.br/, https://x.onrender.com", "MAXIMO": "3",
                          "OCIOSO_MINUTOS": "10"})
    assert (cfg.maximo, cfg.ocioso, cfg.pasta) == (3, 600, "/opt/mvo-pc")
    spec = gerente.especificacao(cfg, 7, "mvo-pc-c7")
    assert spec["HostConfig"]["Binds"][0] == "/opt/mvo-pc/navegadores/c7:/config"
    assert spec["HostConfig"]["NetworkMode"] == "mvo-pc-c7"
    assert spec["Labels"] == {"mvo-pc.conta": "7"}  # sem rótulo do compose: o --remove-orphans não apaga
    ambiente = dict(item.split("=", 1) for item in spec["Env"])
    assert ambiente["SELKIES_FRAME_ANCESTORS"] == "'self',https://mvo.exemplo.com.br,https://x.onrender.com"
    assert ambiente["HARDEN_DESKTOP"] == "true" and ambiente["SELKIES_ENABLE_SHARED"] == "false"


class DockerFalso:
    """O pedaço da API do Docker que o gerente usa, em memória."""

    def __init__(self):
        self.conteineres: dict[str, dict] = {}
        self.redes: dict[str, set] = {}
        self.tcp: dict[str, str] = {}
        self.pedidos: list[tuple[str, str]] = []
        self.imagem = "sha256:nova"

    def pedir(self, metodo, caminho, corpo=None, tempo=60, aceitar=()):
        self.pedidos.append((metodo, caminho))
        url = urlsplit(caminho)
        partes = url.path.strip("/").split("/")
        if partes[0] == "images":
            return {"Id": self.imagem}
        if partes[0] == "networks" and metodo == "GET" and len(partes) == 2:
            return {"Name": partes[1]} if partes[1] in self.redes else None
        if partes[:2] == ["networks", "create"]:
            self.redes[corpo["Name"]] = set()
            return {"Id": corpo["Name"]}
        if partes[0] == "networks" and partes[2] == "connect":
            self.redes[partes[1]].add(corpo["Container"])
            return b""
        if partes[:2] == ["containers", "json"]:
            filtros = json.loads(parse_qs(url.query)["filters"][0])
            if "com.docker.compose.service=caddy" in filtros.get("label", []):
                return [{"Id": "caddy1"}]
            if "com.docker.compose.service=porteiro" in filtros.get("label", []):
                return [{"Id": "porteiro1"}]
            return [{"Id": nome, "Labels": c["Labels"], "State": "running" if c["Running"] else "exited"}
                    for nome, c in self.conteineres.items()]
        if partes[:2] == ["containers", "create"]:
            nome = parse_qs(url.query)["name"][0]
            self.conteineres[nome] = {"Running": False, "Labels": corpo["Labels"], "Image": self.imagem, "spec": corpo}
            return {"Id": nome}
        if partes[0] == "containers" and partes[1] in ("caddy1", "porteiro1"):
            quem = partes[1]
            return {"NetworkSettings": {"Networks": {r: {} for r, cs in self.redes.items() if quem in cs}}}
        nome = partes[1]
        if metodo == "DELETE":
            self.conteineres.pop(nome, None)
            return b""
        c = self.conteineres.get(nome)
        if partes[2] == "json":
            return {"State": {"Running": c["Running"]}, "Image": c["Image"]} if c else None
        if partes[2] == "start":
            c["Running"] = True
            return b""
        if partes[2] == "stop":
            c["Running"] = False
            return b""
        raise AssertionError(caminho)

    def inspecionar(self, nome):
        return self.pedir("GET", f"/containers/{nome}/json")

    def listar(self):
        return self.pedir("GET", "/containers/json?all=1&filters=" + json.dumps({"label": ["mvo-pc.conta"]}))

    def executar(self, nome, comando, tempo=20):
        return self.tcp.get(nome, "")


@pytest.fixture()
def ger(tmp_path):
    modelo = tmp_path / "navegador"
    (modelo / ".config" / "chromium" / "Default").mkdir(parents=True)
    (modelo / ".config" / "chromium" / "Default" / "Cookies").write_text("login da LATAM")
    (modelo / ".config" / "chromium" / "SingletonLock").write_text("trava")
    cfg = gerente.Config({"PASTA": str(tmp_path), "MAXIMO": "2", "OCIOSO_MINUTOS": "30"})
    agora = [1000.0]
    g = gerente.Gerente(cfg, DockerFalso(), relogio=lambda: agora[0])
    g.agora = agora
    return g


def _preparar_ja(ger, monkeypatch):
    """No teste, o computador liga na hora (sem a thread em segundo plano)."""
    class Imediata:
        def __init__(self, target, args, daemon):
            self.alvo, self.args = target, args

        def start(self):
            self.alvo(*self.args)

    monkeypatch.setattr(gerente.threading, "Thread", Imediata)


def test_gerente_cria_um_computador_por_pessoa(ger, monkeypatch, tmp_path):
    _preparar_ja(ger, monkeypatch)
    docker = ger.docker
    assert ger.garantir(7)["estado"] == "ligando"
    assert docker.conteineres["mvo-pc-c7"]["Running"]
    # na rede da pessoa entram só o Caddy (mostra a tela) e o porteiro (busca a página da tela)
    assert docker.redes["mvo-pc-c7"] == {"caddy1", "porteiro1"}
    perfil = tmp_path / "navegadores" / "c7" / ".config" / "chromium"
    assert (perfil / "Default" / "Cookies").read_text() == "login da LATAM"  # começa com os logins compartilhados
    assert not (perfil / "SingletonLock").exists()

    assert ger.garantir(7)["estado"] == "ligando"  # ligado, mas a tela ainda não atende
    docker.tcp["mvo-pc-c7"] = TCP_OUVINDO
    assert ger.garantir(7) == {"estado": "pronto", "nome": "mvo-pc-c7"}

    ger.garantir(8)
    assert docker.conteineres["mvo-pc-c8"]["spec"]["HostConfig"]["NetworkMode"] == "mvo-pc-c8"
    assert "caddy1" not in docker.redes["mvo-pc-c7"] - {"caddy1"}  # as redes não se misturam
    assert ger.garantir(9) == {"estado": "lotado", "nome": "mvo-pc-c9", "maximo": 2}

    docker.redes["mvo-pc-c7"].discard("caddy1")  # o Caddy foi recriado (atualização): volta para a rede
    ger.garantir(7)
    assert "caddy1" in docker.redes["mvo-pc-c7"]

    (tmp_path / "navegadores" / "c7" / "meu").write_text("só meu")
    ger.parar(7)
    assert not docker.conteineres["mvo-pc-c7"]["Running"]
    docker.imagem = "sha256:mais-nova"  # o navegador foi atualizado: recria, com o mesmo perfil
    ger.garantir(7)
    assert docker.conteineres["mvo-pc-c7"]["Image"] == "sha256:mais-nova"
    assert (tmp_path / "navegadores" / "c7" / "meu").read_text() == "só meu"


def test_gerente_mostra_o_erro_uma_vez_e_tenta_de_novo(ger, monkeypatch):
    _preparar_ja(ger, monkeypatch)
    original = ger.docker.pedir

    def sem_imagem(metodo, caminho, *a, **k):
        if caminho.startswith("/images/"):
            return None
        return original(metodo, caminho, *a, **k)

    ger.docker.pedir = sem_imagem
    assert ger.garantir(7)["estado"] == "ligando"
    resposta = ger.garantir(7)
    assert resposta["estado"] == "erro" and "não foi baixada" in resposta["erro"]
    ger.docker.pedir = original
    ger.garantir(7)
    assert ger.docker.conteineres["mvo-pc-c7"]["Running"]


def test_gerente_desliga_quem_nao_esta_usando(ger, monkeypatch):
    _preparar_ja(ger, monkeypatch)
    docker = ger.docker
    ger.garantir(7)
    ger.garantir(8)
    docker.tcp["mvo-pc-c7"] = TCP_CONECTADO  # a pessoa 7 está com a tela aberta
    docker.tcp["mvo-pc-c8"] = TCP_OUVINDO  # a 8 fechou a aba
    ger.agora[0] += 29 * 60
    ger.vigiar()
    assert docker.conteineres["mvo-pc-c8"]["Running"]
    ger.agora[0] += 2 * 60
    ger.vigiar()
    assert docker.conteineres["mvo-pc-c7"]["Running"] and not docker.conteineres["mvo-pc-c8"]["Running"]


# ---------------------------------------------------------------- porteiro com o gerente


@pytest.fixture()
def nuvem():
    """O porteiro de verdade com um gerente de mentira: o computador da pessoa 3 liga na segunda pergunta."""
    pedidos = []

    class GerenteFalso(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):  # noqa: N802
            url = urlsplit(self.path)
            usuario = parse_qs(url.query)["u"][0]
            pedidos.append((url.path, usuario))
            vezes = sum(1 for p in pedidos if p == ("/garantir", usuario))
            estado = {"3": "pronto" if vezes > 1 else "ligando", "4": "lotado", "5": "erro"}[usuario]
            corpo = json.dumps({"estado": estado, "maximo": 9}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(corpo)))
            self.end_headers()
            self.wfile.write(corpo)

    falso = ThreadingHTTPServer(("127.0.0.1", 0), GerenteFalso)
    threading.Thread(target=falso.serve_forever, daemon=True).start()
    cfg = porteiro.Config(segredo=SEGREDO, mvo_url="https://mvo.exemplo.com.br", origens=["https://mvo.exemplo.com.br"],
                          dominio_sslip="129-151-1-2.sslip.io", gerente=f"http://127.0.0.1:{falso.server_address[1]}")
    servidor = porteiro.Servidor(("127.0.0.1", 0), cfg)
    threading.Thread(target=servidor.serve_forever, daemon=True).start()

    def pedir(caminho, cabecalhos=None):
        conexao = http.client.HTTPConnection("127.0.0.1", servidor.server_address[1], timeout=5)
        conexao.request("GET", caminho, headers=cabecalhos or {})
        resposta = conexao.getresponse()
        corpo = resposta.read().decode()
        conexao.close()
        return resposta, corpo

    pedir.pedidos = pedidos
    yield pedir
    servidor.shutdown()
    falso.shutdown()


def _sessao(usuario: int) -> dict:
    sessao = porteiro.assinar(SEGREDO, "sessao", {"u": 1, "c": usuario, "cn": "LATAM X", "n": "Ana", "exp": time.time() + 60, "j": "x"})
    return {"Cookie": f"mvo_pc={sessao}"}


def test_porteiro_manda_cada_um_para_o_proprio_computador(nuvem):
    html = {"Accept": "text/html"}
    r, corpo = nuvem("/mvo-conferir", _sessao(3))
    assert r.status == 200 and "Preparando o navegador da conta LATAM X" in corpo and 'http-equiv="refresh"' in corpo
    r, _ = nuvem("/mvo-conferir", _sessao(3))
    assert r.status == 303 and r.getheader("Location") == "/"

    r, _ = nuvem("/mvo-verificar", {**_sessao(3), **html})
    assert r.status == 200 and r.getheader("X-Mvo-Navegador") == "mvo-pc-c3"
    garantias = len(nuvem.pedidos)
    r, _ = nuvem("/mvo-verificar", {**_sessao(3), "Upgrade": "websocket"})  # a tela (websocket) não pergunta ao gerente
    assert r.getheader("X-Mvo-Navegador") == "mvo-pc-c3" and len(nuvem.pedidos) == garantias

    r, corpo = nuvem("/mvo-conferir", _sessao(4))
    assert "Muitas contas abertas agora" in corpo and "9" in corpo
    r, _ = nuvem("/mvo-verificar", {**_sessao(4), **html})  # a página da tela com o computador desligado: espera
    assert r.status == 302 and r.getheader("Location") == "/mvo-conferir"
    r, corpo = nuvem("/mvo-conferir", _sessao(5))
    assert "não ligou" in corpo

    sem_usuario = porteiro.assinar(SEGREDO, "sessao", {"n": "Ana", "exp": time.time() + 60})
    r, _ = nuvem("/mvo-verificar", {"Cookie": f"mvo_pc={sem_usuario}"})
    assert r.status == 401

    r, _ = nuvem("/mvo-sair", _sessao(3))
    assert "Max-Age=0" in r.getheader("Set-Cookie")
    for _ in range(50):
        if ("/parar", "3") in nuvem.pedidos:
            break
        time.sleep(0.05)
    assert ("/parar", "3") in nuvem.pedidos


def test_porteiro_sem_gerente_continua_um_computador_para_todos():
    assert porteiro.Config.do_ambiente({"SEGREDO": SEGREDO}).gerente == ""
    assert porteiro.Config.do_ambiente({"SEGREDO": SEGREDO, "GERENTE": "http://gerente:9200"}).gerente == \
        "http://gerente:9200"


def test_arquivos_da_nuvem_um_computador_por_pessoa():
    yaml = pytest.importorskip("yaml")
    compose = yaml.safe_load((VM / "docker-compose.yml").read_text(encoding="utf-8"))
    servicos = compose["services"]
    assert "navegador" not in servicos
    assert "/var/run/docker.sock:/var/run/docker.sock" in servicos["gerente"]["volumes"]
    assert not servicos["gerente"].get("ports")  # o gerente não fica exposto
    assert servicos["porteiro"]["environment"]["GERENTE"] == "http://gerente:9200"
    assert servicos["caddy"]["environment"]["VERSAO"] == "${REF:-}"
    caddy = (VM / "Caddyfile").read_text(encoding="utf-8")
    rota = caddy.split("route {", 1)[1]
    # o cabeçalho de quem pede é apagado antes de o porteiro dizer qual é o computador
    assert rota.index("request_header -X-Mvo-Navegador") < rota.index("forward_auth") < rota.index("reverse_proxy")
    assert "reverse_proxy {http.request.header.X-Mvo-Navegador}:3000" in rota
    instalador = (VM / "instalar.sh").read_text(encoding="utf-8")
    assert "gerente.py" in instalador and "docker pull -q lscr.io/linuxserver/chromium:latest" in instalador
    # o Mac também: um computador por pessoa, com teto de 30 GB
    mac = yaml.safe_load((VM / "mac" / "docker-compose.yml").read_text(encoding="utf-8"))["services"]
    assert "navegador" not in mac and "gerente" in mac
    assert mac["gerente"]["environment"]["LIMITE_GB"] == "${LIMITE_GB:-30}"
    assert mac["porteiro"]["environment"]["GERENTE"] == "http://gerente:9200"
    # 17/12: o comando do Mac baixava o gerente.py novo, mas o gerente seguia com o antigo
    assert mac["gerente"]["environment"]["VERSAO"] == "${REF:-}"
    assert servicos["gerente"]["environment"]["VERSAO"] == "${REF:-}"


# ---------------------------------------------------------------- Mac: teto de 30 GB (memória e disco)


def test_teto_de_30_gb_limita_os_computadores_ligados(tmp_path):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:       67108864 kB\n")  # 64 GB: pela memória caberiam 25
    cfg = gerente.Config({"LIMITE_GB": "30"})
    assert cfg.limite_gb == 30 and cfg.maximo <= 10  # cada um pode usar até 3 GB: 30 / 3
    assert gerente.Config({"LIMITE_GB": "30", "MAXIMO": "4"}).maximo == 4  # MAXIMO menor vale
    assert gerente.Config({"LIMITE_GB": "30", "MAXIMO": "40"}).maximo == 10
    assert gerente.Config({}).limite_gb == 0  # na nuvem: sem teto
    assert gerente.Config({"LIMITE_GB": "abc"}).limite_gb == 0


def _arquivo(caminho: Path, tamanho: int, idade: float = 0, agora: float = 0) -> None:
    import os

    caminho.parent.mkdir(parents=True, exist_ok=True)
    caminho.write_bytes(b"x" * tamanho)
    if idade:
        os.utime(caminho, (agora - idade, agora - idade))


def test_disco_cheio_limpa_cache_e_downloads_antigos(ger, monkeypatch, tmp_path):
    import os

    monkeypatch.setattr(gerente, "GB", 1000)  # no teste, "1 GB" = 1000 bytes
    ger.cfg.limite_gb = 10  # 10.000 bytes
    agora = time.time()
    ger.relogio = lambda: agora
    base = tmp_path / "navegadores"
    _arquivo(base / "c7" / ".config" / "chromium" / "Default" / "Cookies", 1000)
    _arquivo(base / "c7" / ".config" / "chromium" / "Default" / "Cache" / "data_1", 4000)
    _arquivo(base / "c8" / ".config" / "chromium" / "Default" / "Cache" / "data_1", 3000)  # u8 está ligado
    _arquivo(base / "c7" / "Downloads" / "velho.pdf", 3000, idade=86400 * 3, agora=agora)
    _arquivo(base / "c8" / "Downloads" / "medio.pdf", 2000, idade=86400, agora=agora)
    _arquivo(base / "c8" / "Downloads" / "agora.pdf", 2000)  # acabou de baixar: nunca sai
    ger.docker.conteineres["mvo-pc-c8"] = {"Running": True, "Labels": {"mvo-pc.conta": "8"}, "Image": "x"}

    ger.cuidar_do_disco()  # 15.000 > 10.000: cache do u7 (desligado) sai, depois o download mais antigo
    assert not (base / "c7" / ".config" / "chromium" / "Default" / "Cache").exists()
    assert (base / "c8" / ".config" / "chromium" / "Default" / "Cache" / "data_1").exists()  # ligado: fica
    assert not (base / "c7" / "Downloads" / "velho.pdf").exists()
    assert (base / "c8" / "Downloads" / "medio.pdf").exists() and (base / "c8" / "Downloads" / "agora.pdf").exists()
    assert (base / "c7" / ".config" / "chromium" / "Default" / "Cookies").exists()  # login nunca sai
    assert ger.disco_usado == 8000 and not ger.disco_cheio

    # nada mais para apagar e ainda passa do limite: ninguém novo ganha computador; quem já tem continua
    _arquivo(base / "c8" / "perfil-grande", 5000)
    ger.cuidar_do_disco()
    assert ger.disco_cheio
    assert ger.garantir(9) == {"estado": "cheio", "nome": "mvo-pc-c9", "limite_gb": 10}
    assert ger.garantir(7)["estado"] != "cheio"
    os.remove(base / "c8" / "perfil-grande")
    ger.cuidar_do_disco()
    assert not ger.disco_cheio


def test_perfil_novo_nao_copia_o_cache(ger, monkeypatch, tmp_path):
    _preparar_ja(ger, monkeypatch)
    _arquivo(tmp_path / "navegador" / ".config" / "chromium" / "Default" / "Cache" / "data_1", 100)
    _arquivo(tmp_path / "navegador" / ".config" / "chromium" / "Default" / "Code Cache" / "js", 100)
    ger.garantir(7)
    perfil = tmp_path / "navegadores" / "c7" / ".config" / "chromium" / "Default"
    assert (perfil / "Cookies").exists() and not (perfil / "Cache").exists() and not (perfil / "Code Cache").exists()


def test_porteiro_avisa_disco_cheio_e_entrega_downloads_so_da_pessoa(tmp_path):
    base = tmp_path / "navegadores"
    _arquivo(base / "c3" / "Downloads" / "bilhete-ana.pdf", 10, idade=5, agora=time.time())
    _arquivo(base / "c4" / "Downloads" / "bilhete-bia.pdf", 10, idade=5, agora=time.time())

    class GerenteCheio(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            corpo = json.dumps({"estado": "cheio", "limite_gb": 30}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(corpo)))
            self.end_headers()
            self.wfile.write(corpo)

    falso = ThreadingHTTPServer(("127.0.0.1", 0), GerenteCheio)
    threading.Thread(target=falso.serve_forever, daemon=True).start()
    cfg = porteiro.Config(segredo=SEGREDO, mvo_url="https://mvo.exemplo.com.br", origens=["https://mvo.exemplo.com.br"],
                          gerente=f"http://127.0.0.1:{falso.server_address[1]}", downloads=str(base))
    servidor = porteiro.Servidor(("127.0.0.1", 0), cfg)
    threading.Thread(target=servidor.serve_forever, daemon=True).start()

    def pedir(caminho, usuario):
        sessao = porteiro.assinar(SEGREDO, "sessao", {"u": 1, "c": usuario, "n": "X", "exp": time.time() + 60})
        conexao = http.client.HTTPConnection("127.0.0.1", servidor.server_address[1], timeout=5)
        conexao.request("GET", caminho, headers={"Cookie": f"{porteiro.COOKIE}={sessao}"})
        resposta = conexao.getresponse()
        return resposta, resposta.read().decode(errors="replace")

    _, corpo = pedir("/mvo-conferir", 3)
    assert "Sem espaço para uma conta nova" in corpo and "30 GB" in corpo

    _, corpo = pedir("/mvo-baixados?desde=0", 3)
    nomes = [a["nome"] for a in json.loads(corpo)["arquivos"]]
    assert nomes == ["bilhete-ana.pdf"]
    r, _ = pedir("/mvo-baixar?nome=bilhete-bia.pdf", 3)  # o arquivo da outra pessoa não sai
    assert r.status == 404
    r, corpo = pedir("/mvo-baixar?nome=bilhete-ana.pdf", 3)
    assert r.status == 200 and corpo == "x" * 10
    _, corpo = pedir("/mvo-baixados?desde=0", 5)  # quem ainda não baixou nada: continua olhando
    assert json.loads(corpo)["ligado"] is True and json.loads(corpo)["arquivos"] == []
    servidor.shutdown()
    falso.shutdown()


def test_mac_manda_cada_sessao_ao_computador_da_pessoa():
    caddy = (VM / "mac" / "Caddyfile").read_text(encoding="utf-8")
    rota = caddy.split("route {", 1)[1]
    assert rota.index("request_header -X-Mvo-Navegador") < rota.index("forward_auth") < rota.index("reverse_proxy")
    assert "reverse_proxy {http.request.header.X-Mvo-Navegador}:3000" in rota
    assert "navegador:3000" not in caddy.replace("X-Mvo-Navegador}:3000", "")
    assert "handle_errors 502 503 504" in caddy
    instalador = (VM / "mac" / "instalar.sh").read_text(encoding="utf-8")
    assert "baixar vm/gerente.py gerente.py" in instalador and 'gravar_env PASTA "$PASTA"' in instalador
    assert "LIMITE_GB:-30" in instalador and "docker pull -q lscr.io/linuxserver/chromium:latest" in instalador
    politicas = json.loads((VM / "chromium-politicas.json").read_text(encoding="utf-8"))
    assert politicas["DiskCacheSize"] == 200 * 1024 * 1024


def test_perfil_novo_pula_os_arquivos_especiais_da_tela_antiga(ger, monkeypatch, tmp_path):
    """17/12 no Mac: a cópia parava em navegador/.XDG/wayland-0 (soquete da tela): "No such device or address"."""
    _preparar_ja(ger, monkeypatch)
    (tmp_path / "navegador" / ".XDG").mkdir()
    (tmp_path / "navegador" / ".XDG" / "wayland-0").write_text("soquete")
    ignorados = gerente.ignorar_na_copia(str(tmp_path / "navegador"), [".XDG", ".config"])
    assert ignorados == {".XDG"}
    if hasattr(__import__("socket"), "AF_UNIX") and __import__("os").name != "nt":
        import socket as soquete
        caminho = tmp_path / "navegador" / "tela.s"
        s = soquete.socket(soquete.AF_UNIX)
        s.bind(str(caminho))
        assert "tela.s" in gerente.ignorar_na_copia(str(tmp_path / "navegador"), ["tela.s"])
        s.close()
    ger.garantir(7)
    perfil = tmp_path / "navegadores" / "c7"
    assert (perfil / ".config" / "chromium" / "Default" / "Cookies").exists() and not (perfil / ".XDG").exists()


def test_gerente_apaga_os_computadores_por_pessoa_e_so_desliga_conta_vazia(ger, monkeypatch):
    chamadas = []
    original = ger.docker.pedir

    def falso(metodo, caminho, *a, **k):
        if "mvo-pc.usuario" in caminho:
            chamadas.append((metodo, caminho))
            return [{"Id": "velho1", "Names": ["/mvo-pc-u1"]}] if caminho.startswith("/containers") else [{"Id": "rede1"}]
        if caminho in ("/containers/velho1?force=1", "/networks/rede1"):
            chamadas.append((metodo, caminho))
            return b""
        return original(metodo, caminho, *a, **k)

    ger.docker.pedir = falso
    ger.apagar_antigos()
    assert ("DELETE", "/containers/velho1?force=1") in chamadas and ("DELETE", "/networks/rede1") in chamadas
    ger.docker.pedir = original

    _preparar_ja(ger, monkeypatch)
    ger.garantir(7)
    ger.docker.tcp["mvo-pc-c7"] = TCP_CONECTADO  # outra pessoa ainda está nesta conta
    ger.parar(7, so_se_vazio=True, espera=0)
    assert ger.docker.conteineres["mvo-pc-c7"]["Running"]
    ger.docker.tcp["mvo-pc-c7"] = TCP_OUVINDO  # ninguém mais
    ger.parar(7, so_se_vazio=True, espera=0)
    assert not ger.docker.conteineres["mvo-pc-c7"]["Running"]


def test_porteiro_sem_conta_manda_escolher_no_mvo():
    cfg = porteiro.Config(segredo=SEGREDO, mvo_url="https://mvo.exemplo.com.br", origens=["https://mvo.exemplo.com.br"],
                          gerente="http://127.0.0.1:9")
    servidor = porteiro.Servidor(("127.0.0.1", 0), cfg)
    threading.Thread(target=servidor.serve_forever, daemon=True).start()
    sessao = porteiro.assinar(SEGREDO, "sessao", {"u": 1, "n": "Ana", "exp": time.time() + 60})
    conexao = http.client.HTTPConnection("127.0.0.1", servidor.server_address[1], timeout=5)
    conexao.request("GET", "/mvo-conferir", headers={"Cookie": f"{porteiro.COOKIE}={sessao}"})
    corpo = conexao.getresponse().read().decode()
    assert "Escolha a conta no MVO" in corpo
    servidor.shutdown()
