"""Gerente dos computadores virtuais do MVO: um navegador (Chromium) para cada CONTA.

As contas (ex.: "LATAM · login X") são criadas por qualquer colaborador no MVO. Cada uma ganha o próprio computador:
um contêiner `mvo-pc-c<id da conta>` com o perfil em <PASTA>/navegadores/c<id> (sessão, cookies, "lembrar este
dispositivo", downloads). Qualquer PC da empresa abre qualquer conta e a encontra como ficou; duas pessoas na mesma
conta ao mesmo tempo dividem a mesma tela. (Os ids que chegam aqui, no parâmetro "u", são os das contas.)

- O porteiro pergunta aqui (GET /garantir?u=7) antes de abrir a tela: se o computador da pessoa não existe, o gerente
  cria; se está desligado, liga. Responde "pronto", "ligando", "lotado" ou "erro".
- No primeiro uso, o perfil começa como cópia do navegador compartilhado da versão anterior (/opt/mvo-pc/navegador),
  se ele existir: os logins já salvos nos programas continuam valendo para todos.
- Cada computador fica numa rede só dele (mvo-pc-u<id>), em que só entram o Caddy e o porteiro (que busca a página
  da tela): um navegador não alcança a tela de outra pessoa, nem este gerente.
- Quem fecha a tela libera a máquina: sem ninguém conectado por OCIOSO_MINUTOS, o computador é desligado (o perfil
  fica guardado e volta na próxima entrada).
- Cabem MAXIMO computadores ligados ao mesmo tempo (padrão: um para cada 2,5 GB de memória da máquina).
- LIMITE_GB (no Mac: 30) é o teto de memória E de disco: no máximo LIMITE_GB / 3 computadores ligados (cada um pode
  usar até 3 GB) e no máximo LIMITE_GB de perfis guardados. Passou do limite de disco, o gerente apaga o cache dos
  computadores desligados e depois os downloads mais antigos; se ainda assim não couber, ninguém novo ganha computador
  (quem já tem continua entrando) até liberar espaço.

Fala com o Docker pelo socket (/var/run/docker.sock) e só atende dentro da rede do Docker (sem porta para fora).
Só usa a biblioteca padrão do Python: roda na imagem python:alpine sem instalar nada.
"""
from __future__ import annotations

import http.client
import json
import os
import shutil
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlsplit

SOCKET_DOCKER = "/var/run/docker.sock"
PORTA_TELA = 3000  # onde a imagem da linuxserver serve a tela (Selkies)
ROTULO = "mvo-pc.conta"
ROTULO_ANTIGO = "mvo-pc.usuario"  # a versão de um computador por pessoa (17/12): o gerente apaga esses contêineres
UID = GID = 1000
MEMORIA_POR_COMPUTADOR = 3 << 30  # limite de cada computador (o Chromium com várias abas)
GB_POR_COMPUTADOR = 2.5  # para o padrão do MAXIMO: quanto cada um usa de fato, com folga para o sistema
GB = 1 << 30
MEDIR_DISCO_SEGUNDOS = 600  # de quanto em quanto tempo o gerente mede (e limpa, se preciso) os perfis guardados
# o que o Chromium refaz sozinho: não vai na cópia do perfil novo e é o primeiro a sair quando o disco enche
PASTAS_DE_CACHE = ("Cache", "Code Cache", "GPUCache", "CacheStorage", "ScriptCache", "GrShaderCache",
                   "ShaderCache", "GraphiteDawnCache", "DawnCache", "component_crx_cache", "Crashpad", ".cache")


# ---------------------------------------------------------------- Docker (API pelo socket)


class _ConexaoUnix(http.client.HTTPConnection):
    def __init__(self, caminho: str, timeout: float):
        super().__init__("docker", timeout=timeout)
        self._caminho = caminho

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._caminho)


class ErroDocker(Exception):
    def __init__(self, status: int, texto: str):
        super().__init__(f"Docker respondeu {status}: {texto[:300]}")
        self.status = status


class Docker:
    def __init__(self, caminho: str = SOCKET_DOCKER):
        self.caminho = caminho

    def pedir(self, metodo: str, caminho: str, corpo=None, tempo: float = 60, aceitar=()) -> object:
        conexao = _ConexaoUnix(self.caminho, tempo)
        try:
            dados = json.dumps(corpo).encode() if corpo is not None else None
            conexao.request(metodo, caminho, body=dados,
                            headers={"Content-Type": "application/json"} if dados is not None else {})
            resposta = conexao.getresponse()
            texto = resposta.read()
        finally:
            conexao.close()
        if resposta.status >= 400 and resposta.status not in aceitar:
            raise ErroDocker(resposta.status, texto.decode(errors="replace"))
        if resposta.status in aceitar:
            return None
        tipo = resposta.getheader("Content-Type", "")
        return json.loads(texto) if texto and "json" in tipo else texto

    def inspecionar(self, nome: str) -> dict | None:
        return self.pedir("GET", f"/containers/{quote(nome)}/json", aceitar=(404,))

    def listar(self) -> list[dict]:
        filtro = quote(json.dumps({"label": [ROTULO]}))
        return self.pedir("GET", f"/containers/json?all=1&filters={filtro}") or []

    def executar(self, nome: str, comando: list[str], tempo: float = 20) -> str:
        """Roda um comando dentro do contêiner e devolve o que ele escreveu (com Tty: sem os cabeçalhos do Docker)."""
        execucao = self.pedir("POST", f"/containers/{quote(nome)}/exec",
                              {"AttachStdout": True, "AttachStderr": True, "Tty": True, "Cmd": comando})
        saida = self.pedir("POST", f"/exec/{execucao['Id']}/start", {"Detach": False, "Tty": True}, tempo=tempo)
        return saida.decode(errors="replace") if isinstance(saida, bytes) else ""


# ---------------------------------------------------------------- conexões da tela (/proc/net/tcp do contêiner)


ESTABELECIDA, OUVINDO = "01", "0A"


def conexoes_da_tela(texto: str, porta: int = PORTA_TELA) -> tuple[bool, int]:
    """(a tela já atende?, quantas pessoas conectadas) a partir de /proc/net/tcp e tcp6 do contêiner."""
    alvo = f"{porta:04X}"
    ouvindo, conectadas = False, 0
    for linha in texto.splitlines():
        campos = linha.split()
        if len(campos) < 4 or ":" not in campos[1]:
            continue
        if campos[1].rsplit(":", 1)[1].upper() != alvo:
            continue
        estado = campos[3].upper()
        if estado == OUVINDO:
            ouvindo = True
        elif estado == ESTABELECIDA:
            conectadas += 1
    return ouvindo, conectadas


# ---------------------------------------------------------------- configuração


def _inteiro(texto: str | None, padrao: int, minimo: int = 1) -> int:
    texto = (texto or "").strip()
    return max(minimo, int(texto)) if texto.isdigit() else padrao


def memoria_da_maquina(arquivo: str = "/proc/meminfo") -> float:
    """GB de memória da máquina (no contêiner, /proc/meminfo mostra a da máquina)."""
    try:
        with open(arquivo, encoding="ascii") as entrada:
            for linha in entrada:
                if linha.startswith("MemTotal:"):
                    return int(linha.split()[1]) / (1024 * 1024)
    except (OSError, ValueError, IndexError):
        pass
    return 0.0


def maximo_padrao(gb: float) -> int:
    return max(1, int(gb // GB_POR_COMPUTADOR))


class Config:
    def __init__(self, env=os.environ):
        self.imagem = env.get("IMAGEM", "").strip() or "lscr.io/linuxserver/chromium:latest"
        self.pasta = env.get("PASTA", "").strip().rstrip("/") or "/opt/mvo-pc"
        self.projeto = env.get("PROJETO", "").strip() or "mvo-pc"
        self.origens = ",".join(o.strip().rstrip("/") for o in env.get("MVO_ORIGENS", "").split(",") if o.strip())
        self.maximo = _inteiro(env.get("MAXIMO"), maximo_padrao(memoria_da_maquina()))
        self.ocioso = _inteiro(env.get("OCIOSO_MINUTOS"), 30) * 60
        # teto de memória e de disco (0 = sem teto, como na nuvem)
        self.limite_gb = _inteiro(env.get("LIMITE_GB"), 0, minimo=0)
        if self.limite_gb:
            self.maximo = max(1, min(self.maximo, (self.limite_gb << 30) // MEMORIA_POR_COMPUTADOR))

    @property
    def navegadores(self) -> str:
        return f"{self.pasta}/navegadores"

    @property
    def modelo(self) -> str:
        """O navegador compartilhado da versão anterior: o perfil de cada pessoa começa como cópia dele."""
        return f"{self.pasta}/navegador"


def nome_do_computador(usuario: int) -> str:
    return f"mvo-pc-c{usuario}"


def pasta_do_computador(cfg: "Config", usuario: int) -> str:
    return f"{cfg.navegadores}/c{usuario}"


def usuario_valido(texto) -> int | None:
    texto = str(texto or "").strip()
    return int(texto) if texto.isdigit() and 0 < len(texto) <= 9 and int(texto) > 0 else None


def especificacao(cfg: Config, usuario: int, rede: str) -> dict:
    """O contêiner de uma pessoa: as mesmas opções do navegador compartilhado da versão anterior."""
    ambiente = {
        "PUID": str(UID), "PGID": str(GID), "TZ": "America/Sao_Paulo", "LC_ALL": "pt_BR.UTF-8",
        "TITLE": "Computador virtual · MVO",
        # --load-extension: o botão "Enviar reserva ao MVO" (pasta extensao/, configurada pelo porteiro)
        "CHROME_CLI": "--lang=pt-BR --no-first-run --no-default-browser-check --load-extension=/extensao",
        "HARDEN_DESKTOP": "true", "HARDEN_OPENBOX": "true",
        "SELKIES_FILE_TRANSFERS": "upload,download", "SELKIES_UI_SIDEBAR_SHOW_FILES": "true",
        "FILE_MANAGER_PATH": "/config/Downloads", "SELKIES_ENABLE_SHARED": "false",
        # copiar e colar nos dois sentidos, sozinho, e a caixa "Clipboard" no painel (SELKIES_CLIPBOARD_ENABLED: nome antigo)
        "SELKIES_ENABLE_CLIPBOARD": "true|locked", "SELKIES_CLIPBOARD_ENABLED": "true",
        "SELKIES_CLIPBOARD_SEAMLESS": "true|locked", "SELKIES_ENABLE_BINARY_CLIPBOARD": "true",
        "SELKIES_UI_SIDEBAR_SHOW_CLIPBOARD": "true",
        "SELKIES_AUDIO_ENABLED": "false", "NO_GAMEPAD": "true", "SELKIES_FRAMERATE": "30,8-60",
        "SELKIES_FRAME_ANCESTORS": ",".join(["'self'", *([cfg.origens] if cfg.origens else [])]),
    }
    return {
        "Image": cfg.imagem,
        "Hostname": "computador",
        "Env": [f"{k}={v}" for k, v in ambiente.items()],
        # sem os rótulos do docker compose: senão o "up --remove-orphans" da atualização apagaria os computadores
        "Labels": {ROTULO: str(usuario)},
        "HostConfig": {
            "Binds": [f"{pasta_do_computador(cfg, usuario)}:/config",
                      f"{cfg.pasta}/chromium-politicas.json:/etc/chromium/policies/managed/mvo.json:ro",
                      f"{cfg.pasta}/extensao:/extensao:ro"],
            "ShmSize": 1 << 30,
            "Memory": MEMORIA_POR_COMPUTADOR,
            "NetworkMode": rede,
            "RestartPolicy": {"Name": "no"},  # quem liga é o gerente, quando a pessoa entra
            "LogConfig": {"Type": "json-file", "Config": {"max-size": "5m", "max-file": "2"}},
        },
    }


_IGNORAR_NOMES = shutil.ignore_patterns("Singleton*", "*.log", "Downloads", ".XDG", "*.sock", *PASTAS_DE_CACHE)


def ignorar_na_copia(pasta: str, nomes: list[str]) -> set[str]:
    """O que não vai do navegador antigo para o perfil novo: travas, logs, downloads, cache e os arquivos especiais
    da tela que estava ligada (soquetes como .XDG/wayland-0, que não dá para copiar: "No such device or address").
    Só vão pastas, arquivos comuns e atalhos."""
    import stat

    fora = set(_IGNORAR_NOMES(pasta, nomes))
    for nome in nomes:
        try:
            modo = os.lstat(os.path.join(pasta, nome)).st_mode
        except OSError:
            fora.add(nome)
            continue
        if not (stat.S_ISDIR(modo) or stat.S_ISREG(modo) or stat.S_ISLNK(modo)):
            fora.add(nome)
    return fora


# ---------------------------------------------------------------- o gerente


def _anotar(texto: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), texto, flush=True)


class Gerente:
    def __init__(self, cfg: Config, docker: Docker | None = None, relogio=time.time):
        self.cfg = cfg
        self.docker = docker or Docker()
        self.relogio = relogio
        self.travas: dict[int, threading.Lock] = {}
        self.trava_geral = threading.Lock()
        self.preparando: set[int] = set()
        self.erros: dict[int, str] = {}
        self.ultimo_uso: dict[int, float] = {}
        self.disco_cheio = False
        self.disco_usado = 0  # bytes dos perfis guardados, na última medida
        self.disco_medido = 0.0

    def _trava(self, usuario: int) -> threading.Lock:
        with self.trava_geral:
            return self.travas.setdefault(usuario, threading.Lock())

    # --------------------------------------------- o que o porteiro pede

    def garantir(self, usuario: int) -> dict:
        nome = nome_do_computador(usuario)
        if usuario in self.preparando:
            return {"estado": "ligando", "nome": nome}
        info = self.docker.inspecionar(nome)
        if info and info.get("State", {}).get("Running"):
            self._ligar_caddy(usuario)  # o Caddy pode ter sido recriado (atualização) e perdido a rede
            ouvindo, _ = conexoes_da_tela(self._tcp(nome))
            if ouvindo:
                self.ultimo_uso[usuario] = self.relogio()
                return {"estado": "pronto", "nome": nome}
            return {"estado": "ligando", "nome": nome}
        if self.ligados() >= self.cfg.maximo:
            return {"estado": "lotado", "nome": nome, "maximo": self.cfg.maximo}
        if self.disco_cheio and not os.path.isdir(pasta_do_computador(self.cfg, usuario)):
            return {"estado": "cheio", "nome": nome, "limite_gb": self.cfg.limite_gb}
        erro = self.erros.pop(usuario, None)
        if erro:
            return {"estado": "erro", "nome": nome, "erro": erro}
        with self.trava_geral:
            if usuario in self.preparando:
                return {"estado": "ligando", "nome": nome}
            self.preparando.add(usuario)
        threading.Thread(target=self._preparar, args=(usuario,), daemon=True).start()
        return {"estado": "ligando", "nome": nome}

    def parar(self, usuario: int, so_se_vazio: bool = False, espera: float = 5) -> None:
        """Desliga o computador. so_se_vazio: só se ninguém mais estiver na tela (a conta pode estar aberta em outro PC);
        espera alguns segundos para a conexão de quem saiu fechar."""
        nome = nome_do_computador(usuario)
        if so_se_vazio:
            time.sleep(espera)
            if conexoes_da_tela(self._tcp(nome))[1]:
                return
        info = self.docker.inspecionar(nome)
        if info and info.get("State", {}).get("Running"):
            self.docker.pedir("POST", f"/containers/{quote(nome)}/stop?t=10", tempo=40, aceitar=(304, 404))
            _anotar(f"desligou {nome} (a pessoa saiu)")

    def lista(self) -> list[dict]:
        computadores = []
        for item in self.docker.listar():
            usuario = usuario_valido(item.get("Labels", {}).get(ROTULO))
            if usuario:
                computadores.append({"u": usuario, "ligado": item.get("State") == "running"})
        return sorted(computadores, key=lambda c: c["u"])

    def ligados(self) -> int:
        return sum(1 for c in self.lista() if c["ligado"]) + len(self.preparando)

    # --------------------------------------------- criar e ligar

    def _preparar(self, usuario: int) -> None:
        nome = nome_do_computador(usuario)
        try:
            with self._trava(usuario):
                imagem = self._id_da_imagem()
                self._perfil(usuario)
                rede = self._rede(usuario)
                info = self.docker.inspecionar(nome)
                if info and info.get("Image") != imagem:  # o navegador foi atualizado: recria
                    self.docker.pedir("DELETE", f"/containers/{quote(nome)}?force=1", aceitar=(404,))
                    info = None
                if not info:
                    self.docker.pedir("POST", f"/containers/create?name={quote(nome)}",
                                      especificacao(self.cfg, usuario, rede))
                    _anotar(f"criou {nome}")
                self.docker.pedir("POST", f"/containers/{quote(nome)}/start", tempo=60, aceitar=(304,))
                self._ligar_caddy(usuario)
                self.ultimo_uso[usuario] = self.relogio()
                _anotar(f"ligou {nome}")
        except Exception as erro:  # noqa: BLE001 (o porteiro mostra o erro e a pessoa tenta de novo)
            self.erros[usuario] = str(erro)[:300]
            _anotar(f"não consegui ligar {nome}: {erro}")
        finally:
            with self.trava_geral:
                self.preparando.discard(usuario)

    def _id_da_imagem(self) -> str:
        info = self.docker.pedir("GET", f"/images/{quote(self.cfg.imagem, safe='/:@')}/json", aceitar=(404,))
        if not info:
            raise RuntimeError(f"A imagem {self.cfg.imagem} não foi baixada (rode o instalador de novo).")
        return info["Id"]

    def _perfil(self, usuario: int) -> None:
        """A pasta da pessoa. Na primeira vez, começa como cópia do navegador compartilhado (logins já salvos)."""
        destino = pasta_do_computador(self.cfg, usuario)
        if os.path.isdir(destino):
            return
        os.makedirs(self.cfg.navegadores, exist_ok=True)
        temporario = destino + ".copiando"
        shutil.rmtree(temporario, ignore_errors=True)
        if os.path.isdir(self.cfg.modelo) and os.listdir(self.cfg.modelo):
            shutil.copytree(self.cfg.modelo, temporario, symlinks=True,
                            ignore=ignorar_na_copia)
        os.makedirs(temporario, exist_ok=True)
        dono = getattr(os, "lchown", None)  # o navegador roda como o usuário 1000 (no Windows dos testes, não há)
        for raiz, pastas, arquivos in os.walk(temporario) if dono else ():
            for item in [raiz, *(os.path.join(raiz, p) for p in pastas), *(os.path.join(raiz, a) for a in arquivos)]:
                try:
                    dono(item, UID, GID)
                except OSError:
                    pass
        os.rename(temporario, destino)

    def _rede(self, usuario: int) -> str:
        """Uma rede só para o computador da pessoa (e o Caddy, que mostra a tela)."""
        rede = nome_do_computador(usuario)
        if not self.docker.pedir("GET", f"/networks/{quote(rede)}", aceitar=(404,)):
            self.docker.pedir("POST", "/networks/create", {
                "Name": rede, "Driver": "bridge", "Labels": {ROTULO: str(usuario)},
                "Options": {"com.docker.network.bridge.enable_icc": "true"}}, aceitar=(409,))
        return rede

    def _servico(self, servico: str) -> str | None:
        filtro = quote(json.dumps({"label": [f"com.docker.compose.project={self.cfg.projeto}",
                                             f"com.docker.compose.service={servico}"]}))
        itens = self.docker.pedir("GET", f"/containers/json?filters={filtro}") or []
        return itens[0]["Id"] if itens else None

    def _ligar_caddy(self, usuario: int) -> None:
        """Põe na rede do computador da pessoa quem precisa falar com ele: o Caddy (mostra a tela) e o porteiro (busca
        a página da tela para acrescentar o script do colar). Nenhum dos dois navega: o navegador não ganha nada."""
        rede = nome_do_computador(usuario)
        for servico in ("caddy", "porteiro"):
            conteiner = self._servico(servico)
            if not conteiner:
                raise RuntimeError(f"O {servico} não está ligado.")
            info = self.docker.pedir("GET", f"/containers/{conteiner}/json")
            if rede in (info.get("NetworkSettings", {}).get("Networks") or {}):
                continue
            self.docker.pedir("POST", f"/networks/{quote(rede)}/connect", {"Container": conteiner},
                              aceitar=(403, 409))

    def _tcp(self, nome: str) -> str:
        try:
            return self.docker.executar(nome, ["sh", "-c", "cat /proc/net/tcp /proc/net/tcp6 2>/dev/null"])
        except (ErroDocker, OSError):
            return ""

    def apagar_antigos(self) -> None:
        """Apaga os contêineres e as redes da versão de um computador por pessoa (os perfis ficam guardados)."""
        filtro = quote(json.dumps({"label": [ROTULO_ANTIGO]}))
        for item in self.docker.pedir("GET", f"/containers/json?all=1&filters={filtro}") or []:
            self.docker.pedir("DELETE", f"/containers/{item['Id']}?force=1", aceitar=(404,))
            _anotar(f"apaguei o computador antigo {item.get('Names', [item['Id']])[0]}")
        for rede in self.docker.pedir("GET", f"/networks?filters={filtro}") or []:
            self.docker.pedir("DELETE", f"/networks/{rede['Id']}", aceitar=(403, 404, 409))

    # --------------------------------------------- desligar quem não está usando

    def vigiar(self) -> None:
        agora = self.relogio()
        for item in self.docker.listar():
            usuario = usuario_valido(item.get("Labels", {}).get(ROTULO))
            if not usuario or item.get("State") != "running" or usuario in self.preparando:
                continue
            _, conectadas = conexoes_da_tela(self._tcp(item["Id"]))
            if conectadas:
                self.ultimo_uso[usuario] = agora
                continue
            desde = self.ultimo_uso.setdefault(usuario, agora)  # o gerente reiniciou: conta a partir de agora
            if agora - desde >= self.cfg.ocioso:
                self.docker.pedir("POST", f"/containers/{item['Id']}/stop?t=10", tempo=40, aceitar=(304, 404))
                self.ultimo_uso.pop(usuario, None)
                _anotar(f"desligou {nome_do_computador(usuario)}: ninguém usando há {int(self.cfg.ocioso / 60)} min")

    def vigiar_sempre(self, parar: threading.Event, intervalo: float = 60) -> None:
        while not parar.is_set():
            try:
                self.vigiar()
            except Exception as erro:  # noqa: BLE001 (o vigia não pode morrer)
                _anotar(f"vigia: {erro}")
            try:
                if self.relogio() - self.disco_medido >= MEDIR_DISCO_SEGUNDOS:
                    self.cuidar_do_disco()
            except Exception as erro:  # noqa: BLE001
                _anotar(f"disco: {erro}")
            parar.wait(intervalo)

    # --------------------------------------------- teto de disco (LIMITE_GB)

    def cuidar_do_disco(self) -> None:
        """Mede os perfis guardados; passou do limite, apaga cache (dos desligados) e depois os downloads mais antigos
        até voltar a 90% do limite. Se nem assim couber, marca "cheio": ninguém novo ganha computador."""
        self.disco_medido = self.relogio()
        pasta = self.cfg.navegadores
        self.disco_usado = tamanho(pasta)
        limite = self.cfg.limite_gb * GB
        if not limite:
            self.disco_cheio = False
            return
        if self.disco_usado > limite:
            alvo = int(limite * 0.9)
            ligados = {c["u"] for c in self.lista() if c["ligado"]} | set(self.preparando)
            antes = self.disco_usado
            self.disco_usado -= apagar_caches(pasta, ligados)
            if self.disco_usado > alvo:
                self.disco_usado -= apagar_downloads_antigos(pasta, self.disco_usado - alvo, self.relogio())
            _anotar(f"disco: os perfis passaram de {self.cfg.limite_gb} GB; limpei {(antes - self.disco_usado) / GB:.1f} GB "
                    f"(agora {self.disco_usado / GB:.1f} GB)")
        cheio = self.disco_usado > limite
        if cheio != self.disco_cheio:
            _anotar("disco: cheio, ninguém novo ganha computador até liberar espaço" if cheio else "disco: voltou a caber")
        self.disco_cheio = cheio


def tamanho(pasta: str) -> int:
    """Bytes de tudo dentro da pasta (sem seguir atalhos)."""
    total = 0
    for raiz, _, arquivos in os.walk(pasta):
        for nome in arquivos:
            try:
                total += os.lstat(os.path.join(raiz, nome)).st_size
            except OSError:
                pass
    return total


def _perfis(pasta: str) -> list[tuple[int, str]]:
    try:
        nomes = os.listdir(pasta)
    except OSError:
        return []
    return [(int(n[1:]), os.path.join(pasta, n)) for n in nomes
            if n.startswith("c") and n[1:].isdigit() and os.path.isdir(os.path.join(pasta, n))]


def apagar_caches(pasta: str, ligados: set[int]) -> int:
    """Apaga as pastas de cache dos computadores desligados (o Chromium refaz). Devolve quantos bytes liberou."""
    liberado = 0
    for usuario, perfil in _perfis(pasta):
        if usuario in ligados:
            continue
        for raiz, pastas, _ in os.walk(perfil):
            for nome in list(pastas):
                if nome in PASTAS_DE_CACHE:
                    caminho = os.path.join(raiz, nome)
                    if os.path.islink(caminho):
                        continue
                    liberado += tamanho(caminho)
                    shutil.rmtree(caminho, ignore_errors=True)
                    pastas.remove(nome)
    return liberado


def apagar_downloads_antigos(pasta: str, precisa: int, agora: float, idade_minima: float = 3600) -> int:
    """Apaga os downloads mais antigos (de todos, com mais de 1 hora: quem acabou de baixar não perde) até liberar
    `precisa` bytes. Devolve quantos bytes liberou."""
    arquivos = []
    for _, perfil in _perfis(pasta):
        try:
            itens = list(os.scandir(os.path.join(perfil, "Downloads")))
        except OSError:
            continue
        for item in itens:
            try:
                if item.is_file(follow_symlinks=False):
                    info = item.stat(follow_symlinks=False)
                    if agora - info.st_mtime >= idade_minima:
                        arquivos.append((info.st_mtime, info.st_size, item.path))
            except OSError:
                continue
    liberado = 0
    for _, bytes_, caminho in sorted(arquivos):
        if liberado >= precisa:
            break
        try:
            os.remove(caminho)
            liberado += bytes_
        except OSError:
            pass
    return liberado


# ---------------------------------------------------------------- HTTP (só dentro da rede do Docker)


class Atendente(BaseHTTPRequestHandler):
    server_version = "gerente-mvo"
    sys_version = ""

    def log_message(self, formato, *args) -> None:
        pass

    def _json(self, status: int, dados) -> None:
        corpo = json.dumps(dados, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(corpo)))
        self.end_headers()
        self.wfile.write(corpo)

    def do_GET(self) -> None:  # noqa: N802
        url = urlsplit(self.path)
        gerente: Gerente = self.server.gerente  # type: ignore[attr-defined]
        consulta = parse_qs(url.query)
        try:
            if url.path == "/lista":
                return self._json(200, {"computadores": gerente.lista(), "maximo": gerente.cfg.maximo,
                                        "disco_gb": round(gerente.disco_usado / GB, 1),
                                        "limite_gb": gerente.cfg.limite_gb, "cheio": gerente.disco_cheio})
            usuario = usuario_valido((consulta.get("u") or [""])[0])
            if url.path in ("/garantir", "/parar") and not usuario:
                return self._json(400, {"estado": "erro", "erro": "usuário inválido"})
            if url.path == "/garantir":
                return self._json(200, gerente.garantir(usuario))
            if url.path == "/parar":
                gerente.parar(usuario, so_se_vazio=(consulta.get("vazio") or [""])[0] == "1")
                return self._json(200, {"estado": "parado"})
            self._json(404, {"erro": "não encontrado"})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as erro:  # noqa: BLE001
            _anotar(f"{url.path}: {erro}")
            self._json(500, {"estado": "erro", "erro": str(erro)[:300]})


class Servidor(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, endereco, gerente: Gerente):
        super().__init__(endereco, Atendente)
        self.gerente = gerente


def main() -> None:
    cfg = Config()
    porta = _inteiro(os.environ.get("PORTA"), 9200)
    gerente = Gerente(cfg)
    _anotar(f"gerente no ar na porta {porta} · até {cfg.maximo} computadores ligados · desliga após "
            f"{cfg.ocioso // 60} min sem uso · "
            f"{f'teto de {cfg.limite_gb} GB (memória e disco)' if cfg.limite_gb else 'sem teto de disco'} · {cfg.imagem}")
    try:
        gerente.apagar_antigos()
    except Exception as erro:  # noqa: BLE001
        _anotar(f"não consegui apagar os computadores antigos: {erro}")
    threading.Thread(target=gerente.vigiar_sempre, args=(threading.Event(),), daemon=True).start()
    Servidor(("0.0.0.0", porta), gerente).serve_forever()


if __name__ == "__main__":
    main()
