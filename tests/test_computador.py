"""Computador virtual: passe assinado pelo MVO e conferido pelo porteiro da máquina, configuração, aviso da instalação
e permissões."""
import html
import http.client
import importlib.util
import json
import shutil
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
                                                      "versao": "abc1234", "modo": "nuvem", "texto": "ligado",
                                                      "cor": "ok"}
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
        assert "Bia Lima · LATAM Pass" in tela and "data-pc-abrir" in tela
        assert "Primeira vez neste computador" not in tela  # na nuvem não tem certificado para instalar
        assert emissor.get("/computador/abrir", follow_redirects=False).status_code == 303
        assert emissor.get("/configuracoes/computador").status_code == 403
        assert emissor.get("/configuracoes/computador/inicializacao.sh").status_code == 403
    assert 'href="/computador"' in site.get("/manager").text
    assert f'/computador?conta={conta.id}' in site.get(f"/contas/{conta.id}").text


# ---------------------------------------------------------------- Mac mini da agência


def _certificado_ca() -> str:
    """Um certificado raiz de teste (como o que o Mac cria com vm/mac/raiz.cnf)."""
    from datetime import datetime, timedelta, timezone

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    chave = ec.generate_private_key(ec.SECP256R1())
    nome = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "MVO Computador virtual (teste)")])
    agora = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(nome).issuer_name(nome).public_key(chave.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(agora)
            .not_valid_after(agora + timedelta(days=30))
            .add_extension(x509.BasicConstraints(ca=True, path_length=1), critical=True)
            .sign(chave, hashes.SHA256()))
    return cert.public_bytes(serialization.Encoding.PEM).decode()


def _aviso_do_mac(seg, ip, certificado=None):
    cfg = porteiro.Config(segredo=seg, mvo_url="http://testserver", origens=["http://testserver"], modo="agencia",
                          ip_lan=ip, versao="abc1234")
    if certificado:
        arquivo = Path(__file__).parent / f"_raiz_teste_{ip}.crt"
        arquivo.write_text(certificado)
        cfg.certificado_arquivo = str(arquivo)
    try:
        return porteiro.montar_aviso(cfg, "pronto", f"Ligado na rede da agência ({ip}).")
    finally:
        if certificado:
            arquivo.unlink()


def test_mac_avisa_endereco_da_rede_e_certificado(db, site):
    seg = computador.gerar_segredo(db)
    pem = _certificado_ca()
    corpo, sig = _aviso_do_mac(seg, "192.168.0.10", pem)
    assert site.post("/api/computador/relato", content=corpo, headers={"X-Assinatura": sig}).json() == {"ok": True}
    assert computador.endereco(db) == "https://192.168.0.10" and computador.modo(db) == "agencia"
    pem = pem.strip()
    assert computador.certificado(db) == pem and len(computador.impressao_digital(pem).split(":")) == 32

    # o roteador trocou o IP do Mac: o MVO acompanha
    corpo, sig = _aviso_do_mac(seg, "192.168.0.23")
    site.post("/api/computador/relato", content=corpo, headers={"X-Assinatura": sig})
    assert computador.endereco(db) == "https://192.168.0.23"
    assert computador.certificado(db) == pem  # aviso sem certificado não apaga o que já veio

    # situação pelo aviso periódico (o MVO na internet não alcança a rede da agência)
    estado = site.get("/computador/estado").json()
    assert estado["online"] and estado["modo"] == "agencia" and estado["texto"].startswith("ligado na agência")
    relato = json.loads(computador.ler_estado(db, computador.CHAVE_RELATO))
    relato["recebido_em"] = "2020-01-01T08:00:00"
    computador.gravar_estado(db, computador.CHAVE_RELATO, json.dumps(relato))
    assert site.get("/computador/estado").json()["texto"] == "sem notícias do Mac desde 01/01 08:00"

    # certificado para os PCs da agência, com o passo a passo na tela
    arquivo = site.get("/computador/certificado.crt")
    assert arquivo.status_code == 200 and arquivo.text.strip() == pem.strip()
    assert "attachment" in arquivo.headers["content-disposition"]
    tela = site.get("/computador").text
    assert "Primeira vez neste computador" in tela and "Autoridades de Certificação Raiz Confiáveis" in tela
    assert "192.168.0.23" in tela

    # um certificado que não é de autoridade, ou lixo, não entra
    corpo, sig = _aviso_do_mac(seg, "192.168.0.23", "-----BEGIN CERTIFICATE-----\nlixo\n-----END CERTIFICATE-----")
    site.post("/api/computador/relato", content=corpo, headers={"X-Assinatura": sig})
    assert computador.certificado(db) == pem


def test_comando_do_mac_com_robo(db, site, tmp_path):
    from app.mvo import bilhetes

    r = site.post("/configuracoes/computador", data={"acao": "gerar_mac", "robo": "1"})
    assert r.status_code == 200 and "Instalar no Mac mini" in r.text and r.headers["cache-control"] == "no-store"
    comando = r.text.split('id="pc-script"', 1)[1].split(">", 1)[1].split("</textarea>", 1)[0]
    comando = html.unescape(comando)
    seg = computador.segredo(db)
    assert f"SEGREDO={seg}" in comando and "vm/mac/instalar.sh" in comando and "~/mvo-pc" in comando
    token = comando.split("ROBO_TOKEN=", 1)[1].split("\n", 1)[0]
    assert bilhetes.token_valido(db, token)
    script = tmp_path / "comando.sh"
    script.write_text(comando)
    assert subprocess.run(["bash", "-n", str(script)], capture_output=True).returncode == 0
    for arquivo in ("instalar.sh", "atualizar-ip.sh"):
        assert subprocess.run(["bash", "-n", str(VM / "mac" / arquivo)], capture_output=True).returncode == 0

    # sem o robô: o token do robô não muda e o comando não leva token
    r = site.post("/configuracoes/computador", data={"acao": "gerar_mac"})
    assert "ROBO_TOKEN" not in r.text and bilhetes.token_valido(db, token)
    assert computador.segredo(db) == seg  # o mesmo segredo


def test_endereco_da_rede_local():
    assert computador.normalizar_endereco("192.168.0.10") == "https://192.168.0.10"
    assert computador.normalizar_endereco("https://10.1.2.3/") == "https://10.1.2.3"
    # o Mac usa a 8443 (o Docker Desktop não repassa a 443 para a rede)
    assert computador.normalizar_endereco("192.168.0.10:8443") == "https://192.168.0.10:8443"
    assert computador.normalizar_endereco("https://192.168.0.10:443/") == "https://192.168.0.10"
    for ruim in ("8.8.8.8", "127.0.0.1", "169.254.1.1", "100.64.0.1", "8.8.8.8:8443", "pc.exemplo.com.br:8443",
                 "192.168.0.10:0", "192.168.0.10:99999", "192.168.0.10:abc"):
        with pytest.raises(ValueError):
            computador.normalizar_endereco(ruim)


def _relato_do_instalador(seg, situacao, detalhe):
    """O que o relatar() do vm/mac/instalar.sh manda."""
    corpo = json.dumps({"situacao": situacao, "etapa": "conferir o endereço https://192.168.1.108:8443 pela rede",
                        "detalhe": detalhe, "ip": "192.168.1.108", "endereco": "https://192.168.1.108:8443",
                        "versao": "abc1234", "modo": "agencia", "ts": int(time.time())}).encode()
    return corpo, computador.assinatura(seg, "relato", corpo)


def test_mac_na_porta_8443_e_problema_da_instalacao_fica_na_tela(db, site):
    seg = computador.gerar_segredo(db)
    ambiente = {"SEGREDO": seg, "MVO_URL": "http://testserver", "MODO": "agencia", "IP_LAN": "192.168.1.108"}
    cfg = porteiro.Config.do_ambiente({**ambiente, "PORTA_LAN": "8443"})
    assert cfg.endereco == "https://192.168.1.108:8443"
    for porta in ("443", "", "lixo", "70000"):
        assert porteiro.Config.do_ambiente({**ambiente, "PORTA_LAN": porta}).endereco == "https://192.168.1.108"

    # o instalador avisa que o endereço não respondeu pela rede: o próprio aviso já é o que aparece
    corpo, sig = _relato_do_instalador(seg, "falhou", "Ligou, mas https://192.168.1.108:8443 não responde pela rede.")
    assert site.post("/api/computador/relato", content=corpo, headers={"X-Assinatura": sig}).json() == {"ok": True}
    assert computador.problema_na_instalacao(db) is None

    # o porteiro continua avisando que está ligado: vale o endereço com a porta, e o problema continua na tela
    corpo, sig = porteiro.montar_aviso(cfg, "pronto", "Ligado na rede da agência.")
    assert site.post("/api/computador/relato", content=corpo, headers={"X-Assinatura": sig}).json() == {"ok": True}
    assert computador.endereco(db) == "https://192.168.1.108:8443"
    assert computador.problema_na_instalacao(db)["situacao"] == "falhou"
    tela = site.get("/configuracoes/computador").text
    assert "A última instalação avisou um problema" in tela and "não responde pela rede" in tela
    assert "192.168.1.108:8443" in site.get("/computador").text

    # a instalação seguinte terminou bem: o aviso some
    for corpo, sig in (_relato_do_instalador(seg, "pronto", "Instalado no Mac."),
                       porteiro.montar_aviso(cfg, "pronto", "Ligado na rede da agência.")):
        site.post("/api/computador/relato", content=corpo, headers={"X-Assinatura": sig})
    assert computador.problema_na_instalacao(db) is None
    assert "A última instalação avisou um problema" not in site.get("/configuracoes/computador").text


def test_porteiro_responde_a_checagem_so_para_o_mvo(maquina):
    r, _ = maquina("/mvo-saude", {"Origin": "https://mvo.exemplo.com.br"})
    assert r.getheader("Access-Control-Allow-Origin") == "https://mvo.exemplo.com.br"
    r, _ = maquina("/mvo-saude", {"Origin": "https://outro-site.com"})
    assert r.getheader("Access-Control-Allow-Origin") is None


@pytest.mark.skipif(not shutil.which("openssl"), reason="sem openssl")
def test_certificado_da_agencia_so_vale_na_rede_local(tmp_path):
    """O certificado raiz que o Mac cria (vm/mac/raiz.cnf) assina o IP da rede, mas não um site da internet."""
    def rodar(*args):
        return subprocess.run(["openssl", *args], cwd=tmp_path, capture_output=True, text=True)

    shutil.copy(VM / "mac" / "raiz.cnf", tmp_path / "raiz.cnf")
    assert rodar("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-sha256", "-days", "30", "-config", "raiz.cnf",
                 "-keyout", "raiz.key", "-out", "raiz.crt").returncode == 0
    (tmp_path / "ext.cnf").write_text("[inter]\nbasicConstraints=critical,CA:true,pathlen:0\n"
                                      "keyUsage=critical,keyCertSign,cRLSign\n"
                                      "[rede]\nsubjectAltName=IP:192.168.0.10\n"
                                      "[internet]\nsubjectAltName=DNS:www.google.com\n")
    rodar("req", "-new", "-newkey", "rsa:2048", "-nodes", "-keyout", "inter.key", "-subj", "/CN=inter", "-out", "inter.csr")
    rodar("x509", "-req", "-in", "inter.csr", "-CA", "raiz.crt", "-CAkey", "raiz.key", "-CAcreateserial", "-days", "7",
          "-extfile", "ext.cnf", "-extensions", "inter", "-out", "inter.crt")
    resultado = {}
    for nome in ("rede", "internet"):
        rodar("req", "-new", "-newkey", "rsa:2048", "-nodes", "-keyout", f"{nome}.key", "-subj", "/", "-out", f"{nome}.csr")
        rodar("x509", "-req", "-in", f"{nome}.csr", "-CA", "inter.crt", "-CAkey", "inter.key", "-CAcreateserial",
              "-days", "1", "-extfile", "ext.cnf", "-extensions", nome, "-out", f"{nome}.crt")
        resultado[nome] = rodar("verify", "-CAfile", "raiz.crt", "-untrusted", "inter.crt", f"{nome}.crt").returncode
    assert resultado == {"rede": 0, "internet": 2}


def test_robo_le_a_configuracao_do_ambiente(monkeypatch):
    pasta = Path(__file__).resolve().parents[1] / "robo"
    monkeypatch.syspath_prepend(str(pasta))
    spec = importlib.util.spec_from_file_location("robo_reservas_teste", pasta / "robo_reservas.py")
    robo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(robo)
    monkeypatch.setenv("MVO_URL", "https://mvo.exemplo.com.br/")
    monkeypatch.setenv("ROBO_TOKEN", "mvo_robo_abc")
    monkeypatch.setenv("ROBO_MAQUINA", "Mac mini da agência")
    assert robo.ler_config() == {"mvo": "https://mvo.exemplo.com.br", "token": "mvo_robo_abc", "visivel": True}
    assert robo.cliente_mvo(robo.ler_config()).headers["X-Robo-Maquina"] == "Mac mini da agencia"  # só ASCII
