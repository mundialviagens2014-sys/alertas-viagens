"""Computador virtual: passe assinado pelo MVO e conferido pelo porteiro da máquina, configuração, aviso da instalação
e permissões."""
import http.client
import importlib.util
import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models import Usuario
from app.models_mvo import Colaborador, ContaPrograma, RegistroAcesso
from app.mvo import computador
from app.servicos import gerar_hash_senha

VM = Path(__file__).resolve().parents[1] / "vm"


def _modulo(nome: str):
    spec = importlib.util.spec_from_file_location(f"vm_{nome}", VM / f"{nome}.py")
    modulo = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = modulo  # as dataclasses do porteiro procuram o próprio módulo aqui
    spec.loader.exec_module(modulo)
    return modulo


porteiro = _modulo("porteiro")
relatar = _modulo("relatar")
SEGREDO = "pc_" + "x" * 48


@pytest.fixture()
def site(db):
    with TestClient(app) as cliente:
        cliente.post("/login", data={"login": "admin", "senha": "admin123"})
        yield cliente


@pytest.fixture()
def maquina():
    """O porteiro de verdade, ouvindo numa porta local (como na máquina, atrás do Caddy)."""
    cfg = porteiro.Config(segredo=SEGREDO, mvo_url="https://mvo.exemplo.com.br", origens=["https://mvo.exemplo.com.br"],
                          dominio_base="exemplo.com.br", dominio_sslip="129-151-1-2.sslip.io", ip_publico="129.151.1.2",
                          versao="abc1234")
    servidor = porteiro.Servidor(("127.0.0.1", 0), cfg)
    threading.Thread(target=servidor.serve_forever, daemon=True).start()

    def pedir(caminho, cabecalhos=None):
        conexao = http.client.HTTPConnection("127.0.0.1", servidor.server_address[1], timeout=5)
        conexao.request("GET", caminho, headers=cabecalhos or {})
        resposta = conexao.getresponse()
        corpo = resposta.read()
        conexao.close()
        return resposta, corpo

    yield pedir
    servidor.shutdown()
    servidor.server_close()


class _Usuario:
    id, nome = 7, "Ana Emissora"


def _configurar(db, endereco="https://pc.exemplo.com.br") -> str:
    seg = computador.gerar_segredo(db)
    computador.salvar_endereco(db, endereco)
    db.commit()
    return seg


# ---------------------------------------------------------------- assinatura e porteiro


def test_passe_do_mvo_vale_no_porteiro_e_nao_vale_como_sessao():
    passe = computador.assinar(SEGREDO, "passe", {"u": 1, "n": "Ana", "exp": time.time() + 60, "j": "n1"})
    assert porteiro.conferir(SEGREDO, "passe", passe)["n"] == "Ana"
    assert porteiro.conferir(SEGREDO, "sessao", passe) is None  # o tipo faz parte da assinatura
    assert porteiro.conferir("outro" + SEGREDO, "passe", passe) is None
    corpo, sig = passe.split(".")
    assert porteiro.conferir(SEGREDO, "passe", corpo + "." + sig[:-2] + "AA") is None
    assert porteiro.conferir(SEGREDO, "passe", "lixo") is None
    assert porteiro.conferir(SEGREDO, "passe", corpo + ".çã") is None
    vencido = computador.assinar(SEGREDO, "passe", {"u": 1, "n": "Ana", "exp": time.time() - 1})
    assert porteiro.conferir(SEGREDO, "passe", vencido) is None
    # e o contrário: o que o porteiro assina, o MVO confere
    assert computador.conferir(SEGREDO, "sessao", porteiro.assinar(SEGREDO, "sessao", {"exp": time.time() + 9}))


def test_porteiro_troca_passe_por_sessao_uma_vez_so(maquina):
    html = {"Accept": "text/html,application/xhtml+xml"}
    r, _ = maquina("/mvo-verificar", html)
    assert r.status == 302 and r.getheader("Location") == "https://mvo.exemplo.com.br/computador/abrir"
    r, _ = maquina("/mvo-verificar", {"Accept": "*/*", "Upgrade": "websocket"})
    assert r.status == 401

    passe = computador.assinar(SEGREDO, "passe", {"u": 3, "n": "Ana Emissora", "exp": time.time() + 60, "j": "abc"})
    r, _ = maquina(f"/mvo-entrar?passe={passe}")
    assert r.status == 303 and r.getheader("Location") == "/mvo-conferir"
    cookie = r.getheader("Set-Cookie")
    for atributo in ("HttpOnly", "Secure", "SameSite=None", "Partitioned", "Max-Age=36000"):
        assert atributo in cookie
    sessao = cookie.split(";")[0]

    r, corpo = maquina(f"/mvo-entrar?passe={passe}")  # o mesmo link de novo: recusado
    assert r.status == 403 and "não vale mais" in corpo.decode()

    r, _ = maquina("/mvo-verificar", {"Cookie": sessao})
    assert r.status == 200 and r.getheader("X-Mvo-Usuario") == "Ana%20Emissora"
    r, _ = maquina("/mvo-conferir", {"Cookie": sessao})
    assert r.status == 303 and r.getheader("Location") == "/"
    r, corpo = maquina("/mvo-conferir")  # o navegador não guardou o cookie: explica em vez de ficar em vaivém
    assert r.status == 200 and "aba nova" in corpo.decode()
    assert "frame-ancestors 'self' https://mvo.exemplo.com.br" in r.getheader("Content-Security-Policy")

    r, _ = maquina("/mvo-sair", {"Cookie": sessao})
    assert "Max-Age=0" in r.getheader("Set-Cookie")
    r, _ = maquina("/mvo-verificar", {"Cookie": "mvo_pc=" + passe})  # passe não serve de sessão
    assert r.status == 401


def test_porteiro_saude_e_certificado(maquina, monkeypatch):
    r, corpo = maquina("/mvo-saude?desafio=d3saf10")
    dados = json.loads(corpo)
    assert dados["ok"] and dados["versao"] == "abc1234"
    assert dados["assinatura"] == computador.assinatura(SEGREDO, "saude", b"d3saf10")

    assert maquina("/mvo-certificado?domain=129-151-1-2.sslip.io")[0].status == 200
    assert maquina("/mvo-certificado?domain=outra-coisa.sslip.io")[0].status == 403
    assert maquina("/mvo-certificado?domain=exemplo.org")[0].status == 403
    ips = {"pc.exemplo.com.br": "129.151.1.2", "x.exemplo.com.br": "8.8.8.8"}
    original = porteiro.socket.getaddrinfo

    def resolver(nome, *args, **kwargs):  # DNS de mentira só para os nomes do teste
        if nome in ips:
            return [(2, 1, 6, "", (ips[nome], 443))]
        if nome.endswith("exemplo.com.br"):
            raise OSError("não existe")
        return original(nome, *args, **kwargs)

    monkeypatch.setattr(porteiro.socket, "getaddrinfo", resolver)
    assert maquina("/mvo-certificado?domain=pc.exemplo.com.br")[0].status == 200  # aponta para esta máquina
    assert maquina("/mvo-certificado?domain=x.exemplo.com.br")[0].status == 403   # aponta para outro lugar
    assert maquina("/mvo-certificado?domain=nada.exemplo.com.br")[0].status == 403
    assert maquina("/mvo-qualquer")[0].status == 404


# ---------------------------------------------------------------- endereços


def test_enderecos():
    assert computador.normalizar_endereco("pc.mundialviagens.com") == "https://pc.mundialviagens.com"
    assert computador.normalizar_endereco(" HTTPS://PC.Agencia.com.br/ ") == "https://pc.agencia.com.br"
    for ruim in ("http://pc.agencia.com", "pc.agencia.com/abc", "pc.agencia.com:8443", "localhost", "1.2.3.4",
                 "https://user:x@pc.agencia.com", "pc_agencia", ""):
        with pytest.raises(ValueError):
            computador.normalizar_endereco(ruim)
    assert computador.dominio_base("mvo.mundialviagens.com") == "mundialviagens.com"
    assert computador.dominio_base("mvo.agencia.com.br") == "agencia.com.br"
    assert computador.dominio_base("alertas.onrender.com") is None
    assert computador.dominio_base("129-151-1-2.sslip.io") is None
    assert computador.mesmo_site("https://pc.mundialviagens.com", "https://mvo.mundialviagens.com/")
    assert not computador.mesmo_site("https://1-2-3-4.sslip.io", "https://mvo.mundialviagens.com/")
    assert not computador.mesmo_site(None, "https://mvo.mundialviagens.com/")


# ---------------------------------------------------------------- MVO: configurar, abrir, aviso da instalação


def test_configurar_gera_script_e_abrir_manda_com_passe(db, site, tmp_path):
    assert "Ainda não configurado" in site.get("/computador").text
    r = site.get("/configuracoes/computador")
    assert r.status_code == 200 and "Gerar o script" in r.text

    site.post("/configuracoes/computador", data={"acao": "gerar"})
    seg = computador.segredo(db)
    assert seg and seg.startswith("pc_")
    pagina = site.get("/configuracoes/computador").text
    assert f"SEGREDO={seg}" in pagina and "MVO_URL=http://testserver" in pagina
    site.post("/configuracoes/computador", data={"acao": "gerar"})  # não troca o segredo sem querer
    assert computador.segredo(db) == seg

    arquivo = site.get("/configuracoes/computador/inicializacao.sh")
    assert arquivo.status_code == 200 and "attachment" in arquivo.headers["content-disposition"]
    script = tmp_path / "inicializacao.sh"
    script.write_text(arquivo.text)
    assert subprocess.run(["bash", "-n", str(script)], capture_output=True).returncode == 0
    assert subprocess.run(["bash", "-n", str(VM / "instalar.sh")], capture_output=True).returncode == 0
    assert "vm/instalar.sh" in arquivo.text and "def corpo_e_assinatura" in arquivo.text

    r = site.post("/configuracoes/computador", data={"acao": "endereco", "endereco": "http://pc.x.com"},
                  follow_redirects=False)
    assert r.status_code == 303 and computador.endereco(db) is None
    site.post("/configuracoes/computador", data={"acao": "endereco", "endereco": "pc.mundialviagens.com"})
    assert computador.endereco(db) == "https://pc.mundialviagens.com"

    r = site.get("/computador/abrir?quadro=1", follow_redirects=False)
    destino = urlsplit(r.headers["location"])
    assert r.status_code == 303 and destino.netloc == "pc.mundialviagens.com" and destino.path == "/mvo-entrar"
    passe = parse_qs(destino.query)["passe"][0]
    dados = porteiro.conferir(seg, "passe", passe)
    assert dados["n"] == "Administrador" or dados["u"]
    assert 0 < dados["exp"] - time.time() <= computador.PASSE_SEGUNDOS
    registro = db.query(RegistroAcesso).filter_by(acao="computador_aberto").one()
    assert registro.detalhe == "dentro do MVO"

    site.post("/configuracoes/computador", data={"acao": "apagar"})
    assert not computador.pronto(db) and computador.segredo(db) is None


def test_aviso_da_instalacao_preenche_o_endereco(db, site):
    seg = computador.gerar_segredo(db)
    env = {"SEGREDO": seg, "ETAPA": "conferir o endereço", "IP_PUBLICO": "129.151.1.2",
           "ENDERECO": "https://129-151-1-2.sslip.io", "REF": "0123456789abcdef"}
    corpo, sig = relatar.corpo_e_assinatura("pronto", "Instalado", env)
    assert site.post("/api/computador/relato", content=corpo, headers={"X-Assinatura": sig}).json() == {"ok": True}
    assert computador.endereco(db) == "https://129-151-1-2.sslip.io"
    relato = computador.ler_relato(db)
    assert relato["situacao"] == "pronto" and relato["ip"] == "129.151.1.2" and relato["cor"] == "ok"

    # assinatura errada, corpo mexido ou aviso velho: recusado
    assert site.post("/api/computador/relato", content=corpo, headers={"X-Assinatura": "x"}).status_code == 403
    assert site.post("/api/computador/relato", content=corpo + b" ", headers={"X-Assinatura": sig}).status_code == 403
    velho = json.dumps({"situacao": "falhou", "ts": int(time.time()) - 3600}).encode()
    sig_velho = computador.assinatura(seg, "relato", velho)
    assert site.post("/api/computador/relato", content=velho, headers={"X-Assinatura": sig_velho}).status_code == 403

    # um endereço que alguém já escolheu não é trocado pelo aviso
    computador.salvar_endereco(db, "pc.mundialviagens.com")
    corpo, sig = relatar.corpo_e_assinatura("falhou", "Parou", {**env, "ENDERECO": "https://9-9-9-9.sslip.io"})
    site.post("/api/computador/relato", content=corpo, headers={"X-Assinatura": sig})
    assert computador.endereco(db) == "https://pc.mundialviagens.com"
    assert "A instalação parou" in site.get("/configuracoes/computador").text


def test_estado_confere_o_segredo_da_maquina(db, site, monkeypatch):
    assert site.get("/computador/estado").json()["texto"] == "não configurado"
    seg = _configurar(db)

    class Resposta:
        status_code = 200

        def __init__(self, segredo):
            self.segredo = segredo

        def json(self):
            desafio = parse_qs(urlsplit(self.url).query)["desafio"][0]
            return {"ok": True, "versao": "abc1234",
                    "assinatura": porteiro.assinatura(self.segredo, "saude", desafio.encode())}

    def falsa(segredo):
        def buscar(url):
            resposta = Resposta(segredo)
            resposta.url = url
            return resposta
        return buscar

    monkeypatch.setattr(computador, "_buscar_saude", falsa(seg))
    assert site.get("/computador/estado").json() == {"configurado": True, "online": True, "segredo_ok": True,
                                                      "versao": "abc1234", "texto": "ligado", "cor": "ok"}
    monkeypatch.setattr(computador, "_buscar_saude", falsa("outro-segredo-" + "y" * 40))
    assert site.get("/computador/estado").json()["texto"] == "segredo diferente do MVO"

    def fora_do_ar(url):
        raise computador.httpx.ConnectError("sem rota")

    monkeypatch.setattr(computador, "_buscar_saude", fora_do_ar)
    assert site.get("/computador/estado").json()["online"] is False


def test_permissoes_e_atalhos(db, site):
    db.add(Usuario(nome="Atendente", login="atendente", senha_hash=gerar_hash_senha("senha123"), papel="atendente"))
    db.add(Usuario(nome="Emissor", login="emissor", senha_hash=gerar_hash_senha("senha123"), papel="emissor"))
    conta = ContaPrograma(colaborador=Colaborador(nome="Bia Lima", cpf="52998224725"), programa="LATAM Pass")
    db.add(conta)
    db.commit()
    _configurar(db)

    with TestClient(app) as atendente:
        atendente.post("/login", data={"login": "atendente", "senha": "senha123"})
        assert atendente.get("/computador").status_code == 403
        assert atendente.get("/computador/abrir", follow_redirects=False).status_code == 403
        assert atendente.get("/configuracoes/computador").status_code == 403
    with TestClient(app) as emissor:  # emissor vê os logins: usa o computador, mas não configura
        emissor.post("/login", data={"login": "emissor", "senha": "senha123"})
        tela = emissor.get(f"/computador?conta={conta.id}").text
        assert "Bia Lima · LATAM Pass" in tela and "Abrir aqui" not in tela  # pc.exemplo.com.br ≠ testserver
        assert emissor.get("/computador/abrir", follow_redirects=False).status_code == 303
        assert emissor.get("/configuracoes/computador").status_code == 403
        assert emissor.get("/configuracoes/computador/inicializacao.sh").status_code == 403
    assert 'href="/computador"' in site.get("/manager").text
    assert f'/computador?conta={conta.id}' in site.get(f"/contas/{conta.id}").text
