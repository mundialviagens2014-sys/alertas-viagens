"""Porteiro do computador virtual do MVO.

Fica na frente do navegador (Chromium) da máquina na nuvem. A cada pedido, o Caddy pergunta ao porteiro se a pessoa
pode entrar (forward_auth). Só entra quem chega pelo MVO:

1. No MVO, quem tem permissão clica em "Abrir". O MVO assina um PASSE que vale 2 minutos e manda a pessoa para
   /mvo-entrar?passe=...
2. O porteiro confere a assinatura (HMAC-SHA256 com o segredo que só o MVO e esta máquina conhecem), a validade e se
   o passe já foi usado, e troca o passe por um cookie de SESSÃO de 10 horas.
3. Sem sessão válida, a pessoa volta para o MVO (que pede o login, se for preciso).

Arquivos baixados na tela: o Chromium salva na pasta Downloads dele (no Mac, dentro da pasta do computador virtual).
O porteiro lista os que terminaram de baixar (/mvo-baixados) e entrega cada um (/mvo-baixar) ao script da tela
(app/static/computador-colar.js), que salva também no PC de quem está usando. Cada arquivo vai para um PC só.

Também atende /mvo-saude (o MVO e o navegador de quem vai usar conferem se a máquina está no ar e se o segredo
confere) e /mvo-certificado (o Caddy só pede certificado HTTPS para os endereços desta máquina). E avisa o MVO a cada
5 minutos que está no ar, com o endereço atual (no Mac da agência, o IP da rede muda quando o roteador quer) e, na
rede da agência, o certificado que os computadores da equipe instalam uma vez.

Na nuvem, cada pessoa tem o próprio computador (vm/gerente.py liga um navegador por usuário do MVO): o porteiro diz
ao Caddy para qual deles mandar a sessão (X-Mvo-Navegador) e, enquanto o computador liga, mostra "Preparando".
No Mac da agência também (desde que o comando do Mac liga o gerente). Sem GERENTE, é um navegador só para todos.

No Mac, o acesso de fora da agência (opcional) é um túnel grátis da Cloudflare, sem conta: ele ganha um endereço
…trycloudflare.com cada vez que liga. O porteiro pergunta ao túnel qual é o endereço e avisa o MVO assim que muda.

Só usa a biblioteca padrão do Python: roda na imagem python:alpine sem instalar nada.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import html
import http.client
import json
import os
import re
import secrets
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlsplit

COOKIE = "mvo_pc"
SESSAO_SEGUNDOS = 10 * 3600
AVISO_SEGUNDOS = 5 * 60
PRONTO_SEGUNDOS = 20  # depois de o gerente dizer "pronto", não pergunta de novo a cada página por este tempo
TELA = "http://navegador:3000"  # a tela (Selkies) no Mac; na nuvem, o computador de cada pessoa (X-Mvo-Navegador)
NAVEGADOR_VALIDO = re.compile(r"mvo-pc-c\d{1,9}")
SCRIPT_COLAR = '<script src="/mvo-colar.js"></script>'

# Colar no computador virtual o que foi copiado fora dele. A tela (Selkies) só busca a área de transferência do
# computador de quem usa quando a janela dela ganha o foco. Dentro do MVO (e no app instalado) a tela muitas vezes já
# está com o foco quando a pessoa volta de outra aba: o aviso não vem e o Ctrl+V cola o que era antigo. Este script
# pede a mesma busca ao clicar na tela, ao apertar Ctrl (antes do V) e ao voltar para a página.
COLAR_JS = b"""(() => {
  let ultima = 0;
  const buscar = () => {
    const agora = Date.now();
    if (agora - ultima < 400 || !document.hasFocus()) return;
    ultima = agora;
    window.dispatchEvent(new Event('focus'));
  };
  addEventListener('pointerdown', buscar, true);
  addEventListener('keydown', (e) => { if (e.key === 'Control' || e.key === 'Meta') buscar(); }, true);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) buscar(); });
})();
"""
COLAR_SEGUNDOS = 60
# arquivos baixados na tela que vão também para o PC de quem usa
BAIXANDO = (".crdownload", ".part", ".tmp", ".download")  # o Chromium ainda está baixando
BAIXADO_PARADO = 1.5  # segundos sem mudar: o arquivo terminou de ser gravado
NOME_ARQUIVO = re.compile(r"[^/\\\x00-\x1f]{1,255}")
SEM_REPASSAR = {"content-length", "content-encoding", "transfer-encoding", "connection", "keep-alive", "cache-control"}


def com_script_colar(pagina: bytes) -> bytes:
    """A página da tela com o script do colar logo antes de </head> (ou no começo, se não houver)."""
    texto = pagina.decode("utf-8", errors="replace")
    if SCRIPT_COLAR in texto:
        return pagina
    achado = re.search(r"</head\s*>", texto, flags=re.IGNORECASE)
    if achado:
        texto = texto[:achado.start()] + SCRIPT_COLAR + texto[achado.start():]
    else:
        texto = SCRIPT_COLAR + texto
    return texto.encode("utf-8")


# ---------------------------------------------------------------- assinatura (a mesma do MVO: app/mvo/computador.py)


def _b64(dados: bytes) -> str:
    return base64.urlsafe_b64encode(dados).decode().rstrip("=")


def _de_b64(texto: str) -> bytes:
    return base64.urlsafe_b64decode(texto + "=" * (-len(texto) % 4))


def assinatura(segredo: str, tipo: str, corpo: bytes) -> str:
    """HMAC-SHA256 de "<tipo>.<corpo>": o tipo separa passe, sessão, relato e saúde (um não vale pelo outro)."""
    return _b64(hmac.new(segredo.encode(), tipo.encode() + b"." + corpo, hashlib.sha256).digest())


def assinar(segredo: str, tipo: str, dados: dict) -> str:
    corpo = _b64(json.dumps(dados, separators=(",", ":"), ensure_ascii=False).encode())
    return f"{corpo}.{assinatura(segredo, tipo, corpo.encode())}"


def conferir(segredo: str, tipo: str, token: str, agora: float | None = None) -> dict | None:
    """Os dados do token, se a assinatura confere e ele não venceu; senão, None."""
    try:
        corpo, sig = (token or "").split(".")
        if not hmac.compare_digest(sig, assinatura(segredo, tipo, corpo.encode())):
            return None
        dados = json.loads(_de_b64(corpo))
    except (ValueError, TypeError, binascii.Error, UnicodeDecodeError):  # TypeError: texto com acento no token
        return None
    if not isinstance(dados, dict) or not isinstance(dados.get("exp"), (int, float)):
        return None
    if dados["exp"] < (time.time() if agora is None else agora):
        return None
    return dados


# ---------------------------------------------------------------- configuração


_LETRAS_DNS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-")


def _endereco_fora(texto: str) -> str:
    """'https://nome.dominio' (o endereço do acesso de fora, ex.: https://quatro-palavras.trycloudflare.com).
    IP, porta, caminho ou qualquer outra coisa: vazio."""
    texto = (texto or "").strip().rstrip("/").lower()
    nome = texto.removeprefix("https://")
    rotulos = nome.split(".")
    valido = (texto.startswith("https://") and len(rotulos) >= 2 and len(nome) <= 253 and not rotulos[-1].isdigit()
              and all(0 < len(r) <= 63 and r[0] != "-" and r[-1] != "-" and set(r) <= _LETRAS_DNS for r in rotulos))
    return texto if valido else ""


def _tunel(texto: str) -> str:
    """O endereço interno do túnel (as métricas do cloudflared, ex.: http://tunel:2000); vazio se não é isso."""
    texto = (texto or "").strip().rstrip("/").lower()
    partes = urlsplit(texto)
    try:
        porta = partes.port
    except ValueError:
        return ""
    nome = partes.hostname or ""
    if partes.scheme == "http" and nome and porta and not partes.path and set(nome) <= _LETRAS_DNS | {"."}:
        return texto
    return ""


def _porta(texto: str) -> int:
    texto = (texto or "").strip()
    return int(texto) if texto.isdigit() and 0 < int(texto) < 65536 else 443


@dataclass
class Config:
    segredo: str
    mvo_url: str
    origens: list[str] = field(default_factory=list)  # endereços do MVO que podem mostrar a máquina dentro da página
    dominio_base: str = ""  # ex.: mundialviagens.com (pc.mundialviagens.com também ganha certificado)
    dominio_sslip: str = ""  # ex.: 129-151-1-2.sslip.io (endereço automático, sem mexer em DNS)
    ip_publico: str = ""
    versao: str = ""
    modo: str = "nuvem"  # nuvem (Oracle, endereço público) | agencia (Mac na rede da agência)
    ip_lan: str = ""
    certificado_arquivo: str = ""  # na agência: o certificado raiz (só a parte pública) que os PCs instalam
    porta_lan: int = 443  # na agência: a porta do Mac (o Docker Desktop não repassa a 443 para a rede: usa 8443)
    endereco_fora: str = ""  # na agência: o endereço na internet do acesso de fora (muda quando o túnel reinicia)
    tunel: str = ""  # na agência, com o acesso de fora: onde perguntar o endereço ao túnel (http://tunel:2000)
    gerente: str = ""  # na nuvem: um computador por pessoa, ligado pelo gerente (http://gerente:9200)
    tela: str = TELA  # no Mac: onde está a tela (Selkies), para entregar a página dela com o script do colar
    downloads: str = ""  # no Mac: a pasta Downloads do Chromium (só leitura), para mandar os arquivos ao PC de quem usa

    @property
    def endereco(self) -> str:
        if self.modo == "agencia" and self.ip_lan:
            return f"https://{self.ip_lan}" + ("" if self.porta_lan == 443 else f":{self.porta_lan}")
        return f"https://{self.dominio_sslip}" if self.dominio_sslip else ""

    @classmethod
    def do_ambiente(cls, env=os.environ) -> "Config":
        segredo = env.get("SEGREDO", "").strip()
        if len(segredo) < 32:
            sys.exit("SEGREDO ausente ou curto demais: gere o script de novo em Configurações → Computador virtual.")
        mvo = env.get("MVO_URL", "").strip().rstrip("/")
        origens = [o.strip().rstrip("/") for o in env.get("MVO_ORIGENS", "").split(",") if o.strip()] or [mvo]
        return cls(segredo=segredo, mvo_url=mvo, origens=origens,
                   dominio_base=env.get("DOMINIO_BASE", "").strip().lower().strip("."),
                   dominio_sslip=env.get("DOMINIO_SSLIP", "").strip().lower(),
                   ip_publico=env.get("IP_PUBLICO", "").strip(), versao=env.get("VERSAO", "").strip()[:12],
                   modo="agencia" if env.get("MODO", "").strip().lower() == "agencia" else "nuvem",
                   ip_lan=env.get("IP_LAN", "").strip(),
                   certificado_arquivo=env.get("CERTIFICADO_ARQUIVO", "").strip(),
                   porta_lan=_porta(env.get("PORTA_LAN", "")),
                   endereco_fora=_endereco_fora(env.get("ENDERECO_FORA", "")),
                   tunel=_tunel(env.get("TUNEL", "")), gerente=_tunel(env.get("GERENTE", "")),
                   tela=_tunel(env.get("TELA", "")) or TELA,
                   downloads=env.get("DOWNLOADS", "").strip())


class PassesUsados:
    """Cada passe entra uma vez só (quem copiar o link depois não entra)."""

    def __init__(self) -> None:
        self._vistos: dict[str, float] = {}
        self._trava = threading.Lock()

    def primeira_vez(self, nonce: str, vence: float) -> bool:
        agora = time.time()
        with self._trava:
            for chave in [c for c, v in self._vistos.items() if v < agora]:
                del self._vistos[chave]
            if not nonce or nonce in self._vistos:
                return False
            self._vistos[nonce] = vence
            return True


# ---------------------------------------------------------------- páginas


def _pagina(titulo: str, texto: str, link: str | None = None, rotulo: str = "", alvo: str = "_top",
            recarregar: int = 0) -> bytes:
    recarga = f'<meta http-equiv="refresh" content="{int(recarregar)}">' if recarregar else ""
    botao = (f'<p><a href="{html.escape(link)}" target="{alvo}" rel="noopener">{html.escape(rotulo)}</a></p>'
             if link else "")
    return f"""<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">{recarga}<title>{html.escape(titulo)}</title>
<style>body{{margin:0;min-height:100vh;display:grid;place-items:center;background:#13007a;color:#fff;
font:16px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}}main{{max-width:440px;padding:32px;margin:16px;
background:#2e3192;border-radius:24px;box-shadow:0 20px 50px -20px #000}}h1{{margin:0 0 8px;font-size:1.35rem}}
p{{margin:0 0 16px;color:#dfe2ff}}a{{display:inline-block;padding:12px 18px;border-radius:12px;background:#ff9216;
color:#fff;font-weight:700;text-decoration:none}}</style></head><body><main><h1>{html.escape(titulo)}</h1>
<p>{html.escape(texto)}</p>{botao}</main></body></html>""".encode()


# ---------------------------------------------------------------- o porteiro


class Porteiro(BaseHTTPRequestHandler):
    server_version = "porteiro-mvo"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    @property
    def cfg(self) -> Config:
        return self.server.cfg  # type: ignore[attr-defined]

    # --------------------------------------------- respostas

    def _cabecalhos_comuns(self) -> None:
        ancestrais = " ".join(["'self'", *self.cfg.origens])
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         f"default-src 'none'; style-src 'unsafe-inline'; frame-ancestors {ancestrais}; "
                         "base-uri 'none'; form-action 'none'")

    def _responder(self, status: int, corpo: bytes = b"", tipo: str = "text/html; charset=utf-8",
                   extras: list[tuple[str, str]] | None = None) -> None:
        self.send_response(status)
        self._cabecalhos_comuns()
        for nome, valor in extras or []:
            self.send_header(nome, valor)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(corpo)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(corpo)

    def _ir(self, destino: str, status: int = 303, extras: list[tuple[str, str]] | None = None) -> None:
        self._responder(status, b"", extras=[("Location", destino), *(extras or [])])

    def log_message(self, formato, *args) -> None:  # o Caddy pergunta a cada pedido: só os fatos importantes vão ao log
        pass

    def _anotar(self, texto: str) -> None:
        print(time.strftime("%Y-%m-%d %H:%M:%S"), texto, flush=True)

    # --------------------------------------------- sessão

    def _sessao(self) -> dict | None:
        try:
            biscoito = SimpleCookie(self.headers.get("Cookie", ""))
        except CookieError:
            return None
        item = biscoito.get(COOKIE)
        return conferir(self.cfg.segredo, "sessao", item.value) if item else None

    # --------------------------------------------- um computador por pessoa (gerente)

    @staticmethod
    def _usuario(sessao: dict) -> int | None:
        texto = str(sessao.get("u", ""))
        return int(texto) if texto.isdigit() and 0 < len(texto) <= 9 and int(texto) > 0 else None

    @staticmethod
    def _computador(sessao: dict) -> int | None:
        """A conta escolhida no MVO (cada conta tem o próprio computador, mvo-pc-c<id>)."""
        texto = str(sessao.get("c", ""))
        return int(texto) if texto.isdigit() and 0 < len(texto) <= 9 and int(texto) > 0 else None

    def _garantir(self, usuario: int) -> dict:
        """Pede ao gerente o computador da pessoa (cria ou liga, se preciso)."""
        prontos = self.server.prontos  # type: ignore[attr-defined]
        if time.time() - prontos.get(usuario, 0) < PRONTO_SEGUNDOS:
            return {"estado": "pronto"}
        try:
            with urllib.request.urlopen(f"{self.cfg.gerente}/garantir?u={usuario}", timeout=30) as resposta:
                dados = json.loads(resposta.read(4000) or b"{}")
        except (OSError, ValueError, http.client.HTTPException) as erro:
            return {"estado": "erro", "erro": str(erro)[:200]}
        if not isinstance(dados, dict):
            return {"estado": "erro", "erro": "resposta inesperada do gerente"}
        if dados.get("estado") == "pronto":
            prontos[usuario] = time.time()
        return dados

    def _parar(self, usuario: int) -> None:
        self.server.prontos.pop(usuario, None)  # type: ignore[attr-defined]
        try:
            with urllib.request.urlopen(f"{self.cfg.gerente}/parar?u={usuario}&vazio=1", timeout=60):
                pass
        except (OSError, http.client.HTTPException) as erro:
            self._anotar(f"não consegui desligar o computador do usuário {usuario}: {erro}")

    def _abrir_no_mvo(self) -> str:
        """Onde pegar um passe novo no MVO. Quem chegou pela internet (o Caddy marca: X-Mvo-Via) volta por ela."""
        de_fora = self.headers.get("X-Mvo-Via", "") == "fora"
        return f"{self.cfg.mvo_url}/computador/abrir" + ("?onde=fora" if de_fora else "")

    def _cookie(self, valor: str, idade: int) -> str:
        # SameSite=None + Partitioned: funciona também dentro da página do MVO (iframe), inclusive em navegadores
        # que bloqueiam cookies de terceiros (o cookie fica preso ao MVO e não segue a pessoa para outros sites).
        return f"{COOKIE}={valor}; Path=/; Max-Age={idade}; HttpOnly; Secure; SameSite=None; Partitioned"

    # --------------------------------------------- rotas

    def do_GET(self) -> None:  # noqa: N802 (nome exigido pelo http.server)
        url = urlsplit(self.path)
        consulta = parse_qs(url.query)
        rotas = {"/mvo-verificar": self._verificar, "/mvo-entrar": self._entrar, "/mvo-conferir": self._conferir,
                 "/mvo-sair": self._sair, "/mvo-saude": self._saude, "/mvo-certificado": self._certificado,
                 "/mvo-colar.js": self._colar_js, "/mvo-baixados": self._baixados, "/mvo-baixar": self._baixar,
                 "/": self._tela, "/index.html": self._tela}
        acao = rotas.get(url.path)
        if not acao:
            return self._responder(404, _pagina("Não encontrado", "Este endereço não existe."))
        try:
            acao(consulta)
        except (BrokenPipeError, ConnectionResetError):
            pass

    do_HEAD = do_GET

    def _verificar(self, consulta: dict) -> None:
        """O Caddy pergunta antes de cada pedido ao navegador: 200 = pode passar."""
        sessao = self._sessao()
        navegando = (self.headers.get("X-Forwarded-Method", "GET") == "GET" and not self.headers.get("Upgrade")
                     and "text/html" in self.headers.get("Accept", ""))
        if sessao:
            extras = [("X-Mvo-Usuario", quote(str(sessao.get("n", ""))[:60]))]
            if self.cfg.gerente:  # cada conta no próprio computador
                computador = self._computador(sessao)
                if not computador:
                    if navegando:
                        return self._ir("/mvo-conferir", status=302)
                    return self._responder(401, "Escolha a conta no MVO.".encode(), tipo="text/plain; charset=utf-8")
                if navegando and self._garantir(computador).get("estado") != "pronto":
                    return self._ir("/mvo-conferir", status=302)
                extras.append(("X-Mvo-Navegador", f"mvo-pc-c{computador}"))
            return self._responder(200, extras=extras)
        if navegando:  # abriu o endereço direto: volta para o MVO buscar um passe
            return self._ir(self._abrir_no_mvo(), status=302)
        self._responder(401, b"Sem acesso. Entre pelo MVO.", tipo="text/plain; charset=utf-8")

    def _colar_js(self, consulta: dict) -> None:
        """O script do colar vem do MVO (app/static/computador-colar.js): muda com a publicação do MVO, sem rodar o
        comando do Mac de novo. Guardado por 1 minuto; sem resposta do MVO, vale o que vem neste arquivo."""
        guardado = self.server.colar  # type: ignore[attr-defined]
        if time.time() - guardado["quando"] > COLAR_SEGUNDOS and self.cfg.mvo_url:
            try:
                with urllib.request.urlopen(f"{self.cfg.mvo_url}/static/computador-colar.js", timeout=5) as resposta:
                    corpo = resposta.read(200_000)
                if resposta.status == 200 and corpo.strip():
                    guardado["js"] = corpo
            except (OSError, http.client.HTTPException) as erro:
                self._anotar(f"não consegui buscar o script do colar no MVO: {erro}")
            guardado["quando"] = time.time()
        self._responder(200, guardado["js"] or COLAR_JS, tipo="text/javascript; charset=utf-8")

    # --------------------------------------------- arquivos baixados na tela → PC de quem usa
    def _pasta_downloads(self, sessao: dict | None) -> str:
        """A pasta Downloads da tela, se esta máquina entrega os arquivos (só no Mac). Com um computador por pessoa,
        DOWNLOADS é a pasta dos perfis e cada um só recebe os da conta aberta (c<id>/Downloads)."""
        pasta = self.cfg.downloads
        if pasta and self.cfg.gerente:
            computador = self._computador(sessao or {})
            pasta = os.path.join(pasta, f"c{computador}", "Downloads") if computador else ""
        return pasta if pasta and os.path.isdir(pasta) else ""

    def _arquivo(self, pasta: str, nome: str) -> str | None:
        """O caminho do arquivo `nome`, direto na pasta (nunca fora dela, nem em subpastas)."""
        if not NOME_ARQUIVO.fullmatch(nome or "") or nome in (".", "..") or nome.startswith("."):
            return None
        caminho = os.path.join(pasta, nome)
        if os.path.dirname(os.path.realpath(caminho)) != os.path.realpath(pasta) or not os.path.isfile(caminho):
            return None
        return caminho

    def _baixados(self, consulta: dict) -> None:
        """Os arquivos que terminaram de baixar na tela depois de `desde` (segundos) e ainda não foram para nenhum PC.
        Sem `desde`: só a hora de agora (o script começa a olhar dali em diante)."""
        sessao = self._sessao()
        if not sessao:
            return self._responder(401, b"{}", tipo="application/json")
        pasta = self._pasta_downloads(sessao)
        agora = time.time()
        dados: dict = {"ligado": bool(pasta or (self.cfg.downloads and self.cfg.gerente)), "agora": agora,
                       "arquivos": []}
        try:
            desde = float((consulta.get("desde") or [""])[0])
        except ValueError:
            desde = None
        if pasta and desde is not None:
            entregues = self.server.entregues  # type: ignore[attr-defined]
            try:
                itens = list(os.scandir(pasta))
            except OSError:
                itens = []
            for item in itens:
                nome = item.name
                if nome.startswith(".") or nome.lower().endswith(BAIXANDO) or not item.is_file(follow_symlinks=False):
                    continue
                try:
                    info = item.stat(follow_symlinks=False)
                except OSError:
                    continue
                if desde < info.st_mtime <= agora - BAIXADO_PARADO and (item.path, info.st_mtime_ns) not in entregues:
                    dados["arquivos"].append({"nome": nome, "tamanho": info.st_size, "quando": info.st_mtime})
            dados["arquivos"].sort(key=lambda a: a["quando"])
            dados["arquivos"] = dados["arquivos"][:20]
        self._responder(200, json.dumps(dados, ensure_ascii=False).encode(), tipo="application/json")

    def _baixar(self, consulta: dict) -> None:
        """Entrega um arquivo baixado na tela (uma vez só: outro PC com a tela aberta não recebe de novo)."""
        sessao = self._sessao()
        if not sessao:
            return self._responder(401, b"Sem acesso. Entre pelo MVO.", tipo="text/plain; charset=utf-8")
        pasta = self._pasta_downloads(sessao)
        caminho = self._arquivo(pasta, (consulta.get("nome") or [""])[0]) if pasta else None
        if not caminho:
            return self._responder(404, b"Arquivo n\xc3\xa3o encontrado.", tipo="text/plain; charset=utf-8")
        nome = os.path.basename(caminho)
        try:
            arquivo = open(caminho, "rb")
        except OSError:
            return self._responder(404, b"Arquivo n\xc3\xa3o encontrado.", tipo="text/plain; charset=utf-8")
        with arquivo:
            info = os.fstat(arquivo.fileno())
            chave = (caminho, info.st_mtime_ns)
            with self.server.trava_entregues:  # type: ignore[attr-defined]
                entregues = self.server.entregues  # type: ignore[attr-defined]
                if chave in entregues:
                    return self._responder(409, b"Este arquivo j\xc3\xa1 foi para outro computador.",
                                           tipo="text/plain; charset=utf-8")
                entregues.add(chave)
            self._anotar(f"arquivo baixado na tela foi para o PC de {sessao.get('n', '')}: {nome}")
            self.send_response(200)
            self._cabecalhos_comuns()
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(info.st_size))
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(nome)}")
            self.end_headers()
            if self.command == "HEAD":
                return
            while True:
                bloco = arquivo.read(256 * 1024)
                if not bloco:
                    break
                self.wfile.write(bloco)

    def _tela(self, consulta: dict) -> None:
        """A página da tela (o Caddy manda "/" para cá, depois de conferir a sessão): busca a do navegador e devolve
        com o script do colar. Os cabeçalhos são os da tela (a regra de quem pode mostrá-la dentro do MVO, etc.)."""
        if not self._sessao():
            return self._ir(self._abrir_no_mvo(), status=302)
        if self.cfg.gerente:
            nome = self.headers.get("X-Mvo-Navegador", "")
            if not NAVEGADOR_VALIDO.fullmatch(nome):
                return self._responder(502, _pagina("Computador indisponível", "Entre de novo pelo MVO."))
            base = f"http://{nome}:3000"
        else:
            base = self.cfg.tela
        pedido = urllib.request.Request(base + self.path, headers={
            "Accept": self.headers.get("Accept", "text/html"), "Accept-Encoding": "identity",
            "User-Agent": self.headers.get("User-Agent", "porteiro-mvo")})
        try:
            with urllib.request.urlopen(pedido, timeout=20) as resposta:
                status, cabecalhos, corpo = resposta.status, resposta.getheaders(), resposta.read(5_000_000)
        except urllib.error.HTTPError as erro:
            status, cabecalhos, corpo = erro.code, erro.headers.items(), erro.read(5_000_000)
        except (OSError, http.client.HTTPException) as erro:
            self._anotar(f"a tela não respondeu: {erro}")
            return self._responder(502, _pagina("A tela ainda está ligando",
                                                f"Tente de novo em instantes. (Detalhe: {str(erro)[:150]})",
                                                "/", "Tentar de novo", alvo="_self"))
        tipo = dict((k.lower(), v) for k, v in cabecalhos).get("content-type", "")
        if status == 200 and "text/html" in tipo:
            corpo = com_script_colar(corpo)
        self.send_response(status)
        for nome, valor in cabecalhos:
            if nome.lower() not in SEM_REPASSAR:
                self.send_header(nome, valor)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(corpo)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(corpo)

    def _entrar(self, consulta: dict) -> None:
        passe = (consulta.get("passe") or [""])[0]
        dados = conferir(self.cfg.segredo, "passe", passe)
        if not dados or not self.server.passes.primeira_vez(str(dados.get("j", "")), dados["exp"]):  # type: ignore
            self._anotar("entrada recusada: passe inválido, vencido ou repetido")
            return self._responder(403, _pagina(
                "Este link de entrada não vale mais",
                "Ele vale 2 minutos e uma vez só. Volte ao MVO e clique em Abrir de novo.",
                f"{self.cfg.mvo_url}/computador", "Voltar ao MVO"))
        nome = str(dados.get("n", ""))[:60]
        sessao = assinar(self.cfg.segredo, "sessao", {"u": dados.get("u"), "n": nome, "c": dados.get("c"),
                                                      "cn": str(dados.get("cn", ""))[:80],
                                                      "exp": int(time.time()) + SESSAO_SEGUNDOS,
                                                      "j": secrets.token_hex(8)})
        self._anotar(f"entrou: {nome} (usuário {dados.get('u')}) na conta {dados.get('cn', '')} ({dados.get('c')})")
        self._ir("/mvo-conferir", extras=[("Set-Cookie", self._cookie(sessao, SESSAO_SEGUNDOS))])

    def _conferir(self, consulta: dict) -> None:
        """Depois de entrar: se o navegador guardou a sessão, abre a tela; se bloqueou, explica (em vez de ficar
        indo e voltando entre o MVO e a máquina)."""
        sessao = self._sessao()
        if sessao and self.cfg.gerente:
            return self._preparando(sessao)
        if sessao:
            return self._ir("/")
        self._responder(200, _pagina(
            "O navegador não guardou a entrada",
            "Isso acontece quando o computador virtual é aberto dentro de outra página. Abra numa aba nova.",
            self._abrir_no_mvo(), "Abrir numa aba nova", alvo="_blank"))

    def _preparando(self, sessao: dict) -> None:
        """O computador da conta já está pronto? Se não, mostra "Preparando" e confere de novo sozinho."""
        usuario = self._computador(sessao)
        if not usuario:
            return self._responder(403, _pagina("Escolha a conta no MVO",
                                                "Cada conta tem o próprio navegador: escolha qual abrir no MVO.",
                                                f"{self.cfg.mvo_url}/computador", "Voltar ao MVO"))
        self.server.prontos.pop(usuario, None)  # type: ignore[attr-defined]  # aqui sempre pergunta de novo
        resultado = self._garantir(usuario)
        estado = resultado.get("estado")
        if estado == "pronto":
            return self._ir("/")
        if estado == "ligando":
            return self._responder(200, _pagina(
                f"Preparando o navegador da conta {sessao.get('cn') or ''}…".replace(" …", "…"),
                "Cada conta tem o próprio navegador, com os logins guardados. Na primeira vez leva até 1 minuto; depois, poucos "
                "segundos.", recarregar=3))
        if estado == "lotado":
            maximo = resultado.get("maximo")
            return self._responder(200, _pagina(
                "Muitas contas abertas agora",
                f"A máquina comporta {maximo} contas abertas ao mesmo tempo. Uma conta fechada libera lugar em até 30 "
                "minutos (ou abra uma das contas que já estão abertas). Esta página tenta de novo sozinha.",
                recarregar=30))
        if estado == "cheio":
            return self._responder(200, _pagina(
                "Sem espaço para uma conta nova",
                f"Os navegadores das contas já usam o limite de {resultado.get('limite_gb')} GB do disco. Avise quem "
                "configura o MVO: dá para apagar downloads antigos ou aumentar o limite. Esta página tenta de novo "
                "sozinha.", recarregar=60))
        self._anotar(f"computador do usuário {usuario} não ligou: {resultado.get('erro', '')}")
        motivo = str(resultado.get("erro") or "")[:200]
        self._responder(200, _pagina("O seu computador não ligou",
                                     "Tente de novo em alguns segundos. Se continuar, avise quem configura o MVO."
                                     + (f" Motivo: {motivo}" if motivo else ""),
                                     "/mvo-conferir", "Tentar de novo"))

    def _sair(self, consulta: dict) -> None:
        sessao = self._sessao()
        if sessao:
            self._anotar(f"saiu: {sessao.get('n', '')}")
            usuario = self._computador(sessao)
            if self.cfg.gerente and usuario:  # libera a memória se ninguém mais está nesta conta (o perfil fica)
                threading.Thread(target=self._parar, args=(usuario,), daemon=True).start()
        self._responder(200, _pagina("Você saiu do computador virtual", "Para entrar de novo, use o MVO.",
                                     f"{self.cfg.mvo_url}/computador", "Voltar ao MVO"),
                        extras=[("Set-Cookie", self._cookie("", 0))])

    def _saude(self, consulta: dict) -> None:
        """No ar? E o segredo confere? (assina o desafio que o MVO mandou; quem não sabe o segredo não consegue)."""
        desafio = (consulta.get("desafio") or [""])[0][:64]
        dados = {"ok": True, "versao": self.cfg.versao, "modo": self.cfg.modo}
        if desafio:
            dados["assinatura"] = assinatura(self.cfg.segredo, "saude", desafio.encode())
        extras = []
        origem = self.headers.get("Origin", "").rstrip("/")
        if origem and origem in self.cfg.origens:  # a página do MVO confere, do computador da pessoa, se alcança a máquina
            extras = [("Access-Control-Allow-Origin", origem), ("Vary", "Origin")]
        self._responder(200, json.dumps(dados).encode(), tipo="application/json", extras=extras)

    def _certificado(self, consulta: dict) -> None:
        """O Caddy pergunta antes de pedir um certificado HTTPS: só para os endereços que apontam para esta máquina."""
        dominio = (consulta.get("domain") or [""])[0].strip().lower().rstrip(".")
        self._responder(200 if self._dominio_permitido(dominio) else 403, b"", tipo="text/plain")

    def _dominio_permitido(self, dominio: str) -> bool:
        if not dominio or len(dominio) > 253:
            return False
        if self.cfg.dominio_sslip and dominio == self.cfg.dominio_sslip:
            return True
        base = self.cfg.dominio_base
        if not (base and dominio.endswith("." + base) and self.cfg.ip_publico):
            return False
        try:  # ex.: pc.mundialviagens.com, depois que alguém criar o registro DNS apontando para esta máquina
            enderecos = {item[4][0] for item in socket.getaddrinfo(dominio, 443, proto=socket.IPPROTO_TCP)}
        except OSError:
            return False
        return self.cfg.ip_publico in enderecos


# ---------------------------------------------------------------- extensão "Enviar reserva ao MVO"


def chave_extensao(segredo: str) -> str:
    """A chave com que a extensão do navegador manda reservas ao MVO (sai do segredo; o MVO calcula a mesma)."""
    return assinatura(segredo, "extensao", b"mvo")


def gravar_config_extensao(cfg: Config, pasta: str) -> bool:
    """config.json da extensão (vm/extensao): o endereço do MVO e a chave desta máquina."""
    if not pasta or not cfg.mvo_url or not os.path.isdir(pasta):
        return False
    destino = os.path.join(pasta, "config.json")
    temporario = destino + ".novo"
    with open(temporario, "w", encoding="utf-8") as arquivo:
        json.dump({"url": cfg.mvo_url, "chave": chave_extensao(cfg.segredo)}, arquivo)
    os.chmod(temporario, 0o644)
    os.replace(temporario, destino)
    return True


# ---------------------------------------------------------------- aviso periódico ao MVO


def ler_certificado(cfg: Config) -> str:
    if not cfg.certificado_arquivo:
        return ""
    try:
        with open(cfg.certificado_arquivo, encoding="ascii") as arquivo:
            texto = arquivo.read(8000).strip()
    except (OSError, UnicodeDecodeError):
        return ""
    return texto if texto.startswith("-----BEGIN CERTIFICATE-----") else ""


def montar_aviso(cfg: Config, situacao: str = "pronto", detalhe: str = "") -> tuple[bytes, str]:
    """O mesmo formato de relatar.py (instalação): o MVO confere a assinatura e guarda o endereço atual."""
    dados = {"situacao": situacao, "etapa": "no ar", "detalhe": detalhe[-600:], "ip": cfg.ip_lan or cfg.ip_publico,
             "endereco": cfg.endereco, "versao": cfg.versao, "modo": cfg.modo, "ts": int(time.time())}
    if cfg.modo == "agencia":  # vazio também vai: o MVO esquece o endereço de fora quando ele é desligado
        dados["endereco_fora"] = cfg.endereco_fora
    certificado = ler_certificado(cfg)
    if certificado:
        dados["certificado"] = certificado
    corpo = json.dumps(dados, ensure_ascii=False).encode()
    return corpo, assinatura(cfg.segredo, "relato", corpo)


def avisar_mvo(cfg: Config) -> bool:
    detalhe = (f"Ligado na rede da agência ({cfg.endereco.removeprefix('https://')})" if cfg.modo == "agencia"
               else f"Ligado em {cfg.endereco}")
    detalhe += f" e fora dela ({cfg.endereco_fora.removeprefix('https://')})." if cfg.endereco_fora else "."
    corpo, sig = montar_aviso(cfg, "pronto", detalhe)
    pedido = urllib.request.Request(f"{cfg.mvo_url}/api/computador/relato", data=corpo, method="POST",
                                    headers={"Content-Type": "application/json", "X-Assinatura": sig})
    try:
        with urllib.request.urlopen(pedido, timeout=90):
            return True
    except Exception as erro:  # noqa: BLE001 (o MVO gratuito dorme e acorda devagar: tenta na próxima)
        print(time.strftime("%Y-%m-%d %H:%M:%S"), f"aviso ao MVO falhou: {erro}", flush=True)
        return False


def avisar_sempre(cfg: Config, parar: threading.Event) -> None:
    while not parar.is_set():
        parar.wait(AVISO_SEGUNDOS if avisar_mvo(cfg) else 60)


# ---------------------------------------------------------------- acesso de fora da agência (túnel da Cloudflare)


def endereco_do_tunel(tunel: str, abrir=urllib.request.urlopen) -> str:
    """O endereço na internet que o túnel recebeu ao ligar (o cloudflared responde {"hostname": "…"}); vazio se o
    túnel ainda não ligou ou não respondeu."""
    if not tunel:
        return ""
    try:
        with abrir(f"{tunel}/quicktunnel", timeout=5) as resposta:
            dados = json.loads(resposta.read(4000) or b"{}")
    except (OSError, ValueError, http.client.HTTPException):
        return ""
    nome = str(dados.get("hostname") or "") if isinstance(dados, dict) else ""
    return _endereco_fora("https://" + nome) if nome else ""


def vigiar_tunel(cfg: Config, parar: threading.Event, intervalo: float = 15, tolerancia: int = 3,
                 perguntar=endereco_do_tunel, avisar=None) -> None:
    """O túnel ganha um endereço novo cada vez que reinicia: assim que muda, o MVO fica sabendo (e passa a mandar quem
    está fora para o endereço novo). Uma falha solta não apaga o endereço: só depois de `tolerancia` seguidas."""
    avisar = avisar or avisar_mvo
    falhas = 0
    while not parar.is_set():
        try:
            novo = perguntar(cfg.tunel)
            falhas = 0 if novo else falhas + 1
            if (novo or falhas >= tolerancia) and novo != cfg.endereco_fora:
                cfg.endereco_fora = novo
                print(time.strftime("%Y-%m-%d %H:%M:%S"), f"acesso de fora: {novo or 'desligado'}", flush=True)
                avisar(cfg)
        except Exception as erro:  # noqa: BLE001 (o vigia não pode morrer: sem ele, o endereço novo não chega ao MVO)
            print(time.strftime("%Y-%m-%d %H:%M:%S"), f"vigia do túnel: {erro}", flush=True)
        parar.wait(intervalo)


class Servidor(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, endereco, cfg: Config):
        super().__init__(endereco, Porteiro)
        self.cfg = cfg
        self.passes = PassesUsados()
        self.prontos: dict[int, float] = {}  # usuário → quando o gerente disse que o computador dele está pronto
        self.colar = {"js": b"", "quando": 0.0}  # o script do colar buscado no MVO (_colar_js)
        self.entregues: set[tuple[str, int]] = set()  # (arquivo, data) baixados na tela que já foram para um PC
        self.trava_entregues = threading.Lock()


def main() -> None:
    cfg = Config.do_ambiente()
    porta = int(os.environ.get("PORTA", "9100"))
    print(f"porteiro no ar na porta {porta} · {cfg.modo} · "
          f"{'um computador por pessoa' if cfg.gerente else 'um computador para todos'} · {cfg.endereco or 'sem endereço'} · MVO {cfg.mvo_url} · "
          f"versão {cfg.versao or '?'}", flush=True)
    try:
        if gravar_config_extensao(cfg, os.environ.get("EXTENSAO", "").strip()):
            print("extensão \"Enviar reserva ao MVO\" configurada", flush=True)
    except OSError as erro:
        print(f"não consegui configurar a extensão: {erro}", flush=True)
    if cfg.modo == "agencia" and cfg.tunel:  # o primeiro aviso já sai com o endereço de fora, se o túnel já ligou
        cfg.endereco_fora = endereco_do_tunel(cfg.tunel)
    if cfg.mvo_url and cfg.endereco:
        threading.Thread(target=avisar_sempre, args=(cfg, threading.Event()), daemon=True).start()
        if cfg.modo == "agencia" and cfg.tunel:
            threading.Thread(target=vigiar_tunel, args=(cfg, threading.Event()), daemon=True).start()
    Servidor(("0.0.0.0", porta), cfg).serve_forever()


if __name__ == "__main__":
    main()
