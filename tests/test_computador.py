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
from app.models_mvo import Colaborador, ContaPrograma, PerfilComputador, RegistroAcesso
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

    r = site.get("/computador/abrir?quadro=1", follow_redirects=False)  # sem conta escolhida: volta para escolher
    assert r.status_code == 303 and r.headers["location"] == "/computador"
    r = site.post("/computador/perfis", data={"nome": "  LATAM   login X "}, follow_redirects=False)
    perfil = db.query(PerfilComputador).one()
    assert perfil.nome == "LATAM login X" and r.headers["location"] == f"/computador?perfil={perfil.id}"
    assert site.post("/computador/perfis", data={"nome": "latam login x"}).status_code == 200  # não duplica
    assert db.query(PerfilComputador).count() == 1
    tela = site.get(f"/computador?perfil={perfil.id}").text
    assert "Conta: LATAM login X" in tela and f'data-perfil="{perfil.id}"' in tela
    r = site.get(f"/computador/abrir?quadro=1&perfil={perfil.id}", follow_redirects=False)
    destino = urlsplit(r.headers["location"])
    assert r.status_code == 303 and destino.netloc == "pc.mundialviagens.com" and destino.path == "/mvo-entrar"
    passe = parse_qs(destino.query)["passe"][0]
    dados = porteiro.conferir(seg, "passe", passe)
    assert dados["n"] == "Administrador" or dados["u"]
    assert dados["c"] == perfil.id and dados["cn"] == "LATAM login X"  # o navegador desta conta
    assert 0 < dados["exp"] - time.time() <= computador.PASSE_SEGUNDOS
    registro = db.query(RegistroAcesso).filter_by(acao="computador_aberto").one()
    assert registro.detalhe == "conta LATAM login X · dentro do MVO"
    db.refresh(perfil)
    assert perfil.usado_em and perfil.usado_por
    site.post(f"/computador/perfis/{perfil.id}/renomear", data={"nome": "LATAM · Maria"})
    db.refresh(perfil)
    assert perfil.nome == "LATAM · Maria"
    # sem conta no link: abre a última que a pessoa usou
    r = site.get("/computador/abrir", follow_redirects=False)
    assert porteiro.conferir(seg, "passe", parse_qs(urlsplit(r.headers["location"]).query)["passe"][0])["c"] == perfil.id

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
        assert emissor.get("/computador/abrir", follow_redirects=False).headers["location"] == "/computador"
        emissor.post("/computador/perfis", data={"nome": "Bia Lima · LATAM Pass", "conta": str(conta.id)})
        perfil = db.query(PerfilComputador).filter_by(conta_id=conta.id).one()  # qualquer colaborador cria
        assert f'data-perfil="{perfil.id}"' in emissor.get(f"/computador?conta={conta.id}").text  # a da conta
        assert emissor.get(f"/computador/abrir?perfil={perfil.id}",
                           follow_redirects=False).headers["location"].startswith("https://")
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


# ---------------------------------------------------------------- acesso de fora da agência (túnel da Cloudflare)

FORA = "https://quatro-palavras-ao-acaso.trycloudflare.com"


def test_porteiro_le_o_endereco_do_tunel_e_avisa_quando_muda():
    assert porteiro._endereco_fora(" HTTPS://Quatro-Palavras-Ao-Acaso.trycloudflare.com/ ") == FORA
    for ruim in ("http://x.trycloudflare.com", "https://1.2.3.4", "https://x.com:8443", "https://x.com/caminho",
                 "https://-x.com", "https://xç.com", "https://localhost", "x.trycloudflare.com", ""):
        assert porteiro._endereco_fora(ruim) == "", ruim
    assert porteiro._tunel("http://tunel:2000") == "http://tunel:2000"
    for ruim in ("https://tunel:2000", "http://tunel", "http://tunel:2000/x", "http://tú:2000", "lixo"):
        assert porteiro._tunel(ruim) == "", ruim
    ambiente = {"SEGREDO": SEGREDO, "MVO_URL": "https://mvo.exemplo.com.br", "MODO": "agencia",
                "IP_LAN": "192.168.1.108", "TUNEL": "http://tunel:2000"}
    assert porteiro.Config.do_ambiente(ambiente).tunel == "http://tunel:2000"

    class Resposta:
        def __init__(self, corpo):
            self.corpo = corpo

        def __enter__(self):
            return self

        def __exit__(self, *erro):
            return False

        def read(self, tamanho=-1):
            return self.corpo

    pedidos = []

    def abrir(url, timeout):
        pedidos.append(url)
        return Resposta(b'{"hostname":"quatro-palavras-ao-acaso.trycloudflare.com"}')

    assert porteiro.endereco_do_tunel("http://tunel:2000", abrir) == FORA
    assert pedidos == ["http://tunel:2000/quicktunnel"]
    assert porteiro.endereco_do_tunel("http://tunel:2000", lambda url, timeout: Resposta(b'{"hostname":""}')) == ""
    assert porteiro.endereco_do_tunel("http://tunel:2000", lambda url, timeout: Resposta(b"lixo")) == ""
    assert porteiro.endereco_do_tunel("", abrir) == ""

    def fora_do_ar(url, timeout):
        raise OSError("connection refused")

    assert porteiro.endereco_do_tunel("http://tunel:2000", fora_do_ar) == ""

    # o túnel reinicia com outro endereço: avisa na hora; uma falha solta não apaga, três seguidas sim
    novo = "https://outras-quatro-palavras-aqui.trycloudflare.com"
    respostas = [FORA, FORA, "", FORA, novo, "", "", "", ""]
    avisos, parar = [], threading.Event()
    cfg = porteiro.Config(segredo=SEGREDO, mvo_url="https://mvo.exemplo.com.br", modo="agencia", ip_lan="192.168.1.108",
                          tunel="http://tunel:2000")

    def perguntar(tunel):
        if len(respostas) == 1:
            parar.set()
        return respostas.pop(0)

    porteiro.vigiar_tunel(cfg, parar, intervalo=0, perguntar=perguntar, avisar=lambda c: avisos.append(c.endereco_fora))
    assert avisos == [FORA, novo, ""]

    # o aviso ao MVO leva o endereço de fora (vazio também: o MVO esquece quando o acesso de fora é desligado)
    cfg.endereco_fora = FORA
    dados = json.loads(porteiro.montar_aviso(cfg, "pronto", "Ligado.")[0])
    assert dados["endereco_fora"] == FORA and dados["endereco"] == "https://192.168.1.108"
    cfg.endereco_fora = ""
    assert json.loads(porteiro.montar_aviso(cfg, "pronto", "Ligado.")[0])["endereco_fora"] == ""
    nuvem = porteiro.Config(segredo=SEGREDO, mvo_url="https://mvo.exemplo.com.br", dominio_sslip="1-2-3-4.sslip.io")
    assert "endereco_fora" not in json.loads(porteiro.montar_aviso(nuvem, "pronto", "Ligado.")[0])


def test_porteiro_manda_quem_veio_pela_internet_de_volta_pela_internet(maquina):
    html_ = {"Accept": "text/html", "X-Mvo-Via": "fora"}
    r, _ = maquina("/mvo-verificar", html_)
    assert r.status == 302 and r.getheader("Location") == "https://mvo.exemplo.com.br/computador/abrir?onde=fora"
    r, corpo = maquina("/mvo-conferir", {"X-Mvo-Via": "fora"})
    assert "/computador/abrir?onde=fora" in corpo.decode()
    r, _ = maquina("/mvo-verificar", {"Accept": "text/html", "X-Mvo-Via": "lan"})
    assert r.getheader("Location") == "https://mvo.exemplo.com.br/computador/abrir"


def _aviso_com_fora(seg, fora):
    """O aviso de 5 em 5 minutos do porteiro no Mac, com o endereço de fora que o túnel recebeu."""
    cfg = porteiro.Config(segredo=seg, mvo_url="http://testserver", origens=["http://testserver"], modo="agencia",
                          ip_lan="192.168.1.108", porta_lan=8443, versao="abc1234", endereco_fora=fora)
    return porteiro.montar_aviso(cfg, "pronto", "Ligado.")


def test_mac_com_acesso_de_fora(db, site, monkeypatch):
    seg = computador.gerar_segredo(db)
    agencia = {"cf-connecting-ip": "200.150.10.20"}
    corpo, sig = _aviso_com_fora(seg, FORA)
    assert site.post("/api/computador/relato", content=corpo,
                     headers={"X-Assinatura": sig, **agencia}).json() == {"ok": True}
    assert computador.endereco(db) == "https://192.168.1.108:8443" and computador.endereco_fora(db) == FORA
    assert computador.na_agencia(db, "200.150.10.20") == "sim"

    # a página diz à tela os dois caminhos e se quem abre parece estar na agência (mesmo IP do Mac)
    tela = site.get("/computador", headers=agencia).text
    assert f'data-fora="{FORA}"' in tela and 'data-dentro="sim"' in tela and "Usar a rede da agência" in tela
    assert "Esteja na rede da agência" in tela and "de fora, ele abre pela internet" in tela  # os passos da rede local
    assert 'data-dentro="nao"' in site.get("/computador", headers={"cf-connecting-ip": "177.10.20.30"}).text
    assert 'data-dentro=""' in site.get("/computador", headers={"cf-connecting-ip": "2804:14c::1"}).text

    # abrir: pela internet quando a página escolheu, ou quando claramente não está na agência
    perfil = computador.criar_perfil(db, "LATAM · login X", "Administrador")
    db.commit()

    def destino(caminho, headers=None):
        caminho += ("&" if "?" in caminho else "?") + f"perfil={perfil.id}"
        r = site.get(caminho, headers=headers or {}, follow_redirects=False)
        assert r.status_code == 303
        partes = urlsplit(r.headers["location"])
        assert porteiro.conferir(seg, "passe", parse_qs(partes.query)["passe"][0])
        return f"{partes.scheme}://{partes.netloc}"

    assert destino("/computador/abrir?onde=fora&quadro=1") == FORA
    assert destino("/computador/abrir?onde=lan") == "https://192.168.1.108:8443"
    assert destino("/computador/abrir", {"cf-connecting-ip": "177.10.20.30"}) == FORA
    assert destino("/computador/abrir", agencia) == "https://192.168.1.108:8443"
    detalhes = {r.detalhe for r in db.query(RegistroAcesso).filter_by(acao="computador_aberto")}
    assert "conta LATAM · login X · dentro do MVO · de fora da agência" in detalhes
    assert "conta LATAM · login X · em aba nova" in detalhes

    # a configuração mostra o endereço de fora e já deixa a opção marcada para o próximo comando
    config = site.get("/configuracoes/computador").text
    assert "Acesso de fora da agência" in config and 'name="fora" value="1" checked' in config

    # o MVO confere pela internet (e o segredo)
    class Resposta:
        status_code = 200

        def __init__(self, url):
            self.url = url

        def json(self):
            desafio = parse_qs(urlsplit(self.url).query)["desafio"][0]
            return {"ok": True, "versao": "abc1234", "assinatura": porteiro.assinatura(seg, "saude", desafio.encode())}

    def buscar(url):
        if url.startswith(FORA + "/mvo-saude"):
            return Resposta(url)
        raise computador.httpx.ConnectError("sem rota")

    monkeypatch.setattr(computador, "_buscar_saude", buscar)
    estado = site.get("/computador/estado").json()
    assert estado["fora"] == {"endereco": FORA, "online": True} and estado["texto"].endswith("de fora também")
    relato = json.loads(computador.ler_estado(db, computador.CHAVE_RELATO))
    relato["recebido_em"] = "2020-01-01T08:00:00"  # o aviso atrasou, mas pela internet responde
    computador.gravar_estado(db, computador.CHAVE_RELATO, json.dumps(relato))
    estado = site.get("/computador/estado").json()
    assert estado["online"] and estado["cor"] == "ok" and estado["texto"] == "ligado · respondeu pela internet"
    monkeypatch.setattr(computador, "_buscar_saude", lambda url: (_ for _ in ()).throw(computador.httpx.ConnectError("x")))
    estado = site.get("/computador/estado").json()
    assert estado["fora"]["online"] is False and estado["texto"].endswith("de fora sem resposta")

    # o aviso do instalador (sem o campo) não mexe; o porteiro com o túnel desligado (vazio) apaga; lixo não entra
    corpo, sig = _relato_do_instalador(seg, "pronto", "Instalado no Mac.")
    site.post("/api/computador/relato", content=corpo, headers={"X-Assinatura": sig})
    assert computador.endereco_fora(db) == FORA
    for ruim in ("http://x.trycloudflare.com", "https://1.2.3.4", "https://x.com/caminho", ""):
        corpo, sig = _aviso_com_fora(seg, ruim)
        site.post("/api/computador/relato", content=corpo, headers={"X-Assinatura": sig})
        assert computador.endereco_fora(db) is None, ruim
    assert destino("/computador/abrir?onde=fora") == "https://192.168.1.108:8443"  # sem acesso de fora: rede local
    assert 'data-fora=""' in site.get("/computador").text

    computador.apagar(db)
    assert computador.ler_estado(db, computador.CHAVE_IPS_AGENCIA) == ""


def test_quem_esta_na_agencia_pelo_ip(db):
    assert computador.na_agencia(db, "200.150.10.20") == ""  # o Mac ainda não avisou
    for local in ("192.168.0.5", "127.0.0.1", "testclient", None):  # não é a internet da agência: não guarda
        computador.lembrar_ip_agencia(db, local)
    assert computador.ips_agencia(db) == []
    computador.lembrar_ip_agencia(db, "2804:14c:5b8:8000::10")
    assert computador.na_agencia(db, "2804:14c:5b8:8000:abcd::1") == "sim"  # a mesma rede /64
    assert computador.na_agencia(db, "2804:14c:5b8:9000::1") == "nao"
    assert computador.na_agencia(db, "200.150.10.20") == ""  # só conhece o IPv6: não dá para saber
    computador.lembrar_ip_agencia(db, "200.150.10.20")
    computador.lembrar_ip_agencia(db, "200.150.10.20")  # repetido: um só
    assert [str(i["ip"]) for i in computador.ips_agencia(db)] == ["200.150.10.20", "2804:14c:5b8:8000::10"]
    assert computador.na_agencia(db, "200.150.10.21") == "nao"
    for final in range(10):
        computador.lembrar_ip_agencia(db, f"200.150.11.{final}")
    assert len(computador.ips_agencia(db)) == computador.IPS_AGENCIA_MAX
    velho = [{"ip": "200.150.10.20", "em": "2020-01-01T08:00:00"}, {"lixo": 1}, "x"]
    computador.gravar_estado(db, computador.CHAVE_IPS_AGENCIA, json.dumps(velho))
    assert computador.ips_agencia(db) == [] and computador.na_agencia(db, "200.150.10.20") == ""


def test_comando_do_mac_com_acesso_de_fora(db, site):
    r = site.post("/configuracoes/computador", data={"acao": "gerar_mac", "fora": "1"})
    comando = html.unescape(r.text.split('id="pc-script"', 1)[1].split(">", 1)[1].split("</textarea>", 1)[0])
    assert "\nFORA=1\n" in comando and "ROBO_TOKEN" not in comando and "trycloudflare.com" in r.text
    registro = db.query(RegistroAcesso).filter_by(acao="computador_configurado").one()
    assert registro.detalhe == "gerou o comando do Mac (com o acesso de fora da agência)"
    r = site.post("/configuracoes/computador", data={"acao": "gerar_mac", "robo": "1"})
    assert "FORA=" not in r.text and "Primeira vez neste computador" in r.text


def test_arquivos_do_mac_ligam_o_tunel_so_com_o_acesso_de_fora():
    yaml = pytest.importorskip("yaml")
    compose = yaml.safe_load((VM / "mac" / "docker-compose.yml").read_text())
    tunel = compose["services"]["tunel"]
    assert tunel["profiles"] == ["fora"] and "--url" in tunel["command"] and "http://caddy:8080" in tunel["command"]
    assert "TUNEL" in compose["services"]["porteiro"]["environment"]
    assert not any("8080" in porta for porta in compose["services"]["caddy"]["ports"])  # a 8080 não aparece no Mac
    # cada versão recria o Caddy (senão ele continua com o Caddyfile antigo: o Docker não vê o arquivo mudar)
    assert compose["services"]["caddy"]["environment"]["VERSAO"] == "${REF:-}"
    caddy = (VM / "mac" / "Caddyfile").read_text()
    lan, fora = caddy.split("https://{$IP_LAN} {", 1)[1], caddy.split("http://:8080 {", 1)[1]
    assert "request_header X-Mvo-Via lan" in lan.split("}", 1)[0] and "request_header X-Mvo-Via fora" in fora
    instalador = (VM / "mac" / "instalar.sh").read_text()
    assert 'FORA:-}" = "1"' in instalador and "/quicktunnel" in instalador and "rm -sf tunel" in instalador


def test_porteiro_entrega_a_tela_com_o_script_do_colar():
    """A página da tela passa pelo porteiro, que acrescenta o script que faz o colar funcionar (copiar fora do
    computador virtual e colar nele) e mantém os cabeçalhos da tela; sem sessão, volta para o MVO."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    pedidos = []

    class Tela(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path == "/static/computador-colar.js":   # o mesmo servidor faz o papel do MVO
                corpo = b"// script do colar vindo do MVO"
                self.send_response(200)
                self.send_header("Content-Length", str(len(corpo)))
                self.end_headers()
                self.wfile.write(corpo)
                return
            pedidos.append((self.path, self.headers.get("Accept-Encoding")))
            corpo = b"<!doctype html><html><head><title>Selkies</title></head><body>tela</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Security-Policy", "frame-ancestors 'self' https://mvo.exemplo.com.br")
            self.send_header("Content-Length", str(len(corpo)))
            self.end_headers()
            self.wfile.write(corpo)

        def log_message(self, *args):
            pass

    tela = ThreadingHTTPServer(("127.0.0.1", 0), Tela)
    threading.Thread(target=tela.serve_forever, daemon=True).start()
    local = f"http://127.0.0.1:{tela.server_address[1]}"
    cfg = porteiro.Config(segredo=SEGREDO, mvo_url=local, origens=["https://mvo.exemplo.com.br"], tela=local)
    servidor = porteiro.Servidor(("127.0.0.1", 0), cfg)
    threading.Thread(target=servidor.serve_forever, daemon=True).start()

    def pedir(caminho, cabecalhos=None):
        conexao = http.client.HTTPConnection("127.0.0.1", servidor.server_address[1], timeout=5)
        conexao.request("GET", caminho, headers=cabecalhos or {})
        resposta = conexao.getresponse()
        corpo = resposta.read()
        conexao.close()
        return resposta, corpo

    try:
        r, _ = pedir("/", {"Accept": "text/html"})
        assert r.status == 302 and pedidos == []   # sem sessão: nem chega à tela
        sessao = porteiro.assinar(SEGREDO, "sessao", {"u": 3, "n": "Ana", "exp": time.time() + 60})
        r, corpo = pedir("/?x=1", {"Cookie": f"{porteiro.COOKIE}={sessao}", "Accept": "text/html"})
        assert r.status == 200 and pedidos == [("/?x=1", "identity")]
        assert corpo.decode().count('<script src="/mvo-colar.js"></script></head>') == 1
        assert r.getheader("Content-Security-Policy") == "frame-ancestors 'self' https://mvo.exemplo.com.br"
        assert r.getheader("Cache-Control") == "no-store" and int(r.getheader("Content-Length")) == len(corpo)
        r, corpo = pedir("/mvo-colar.js")   # o script vem do MVO (muda sem rodar o comando do Mac de novo)
        assert r.status == 200 and "javascript" in r.getheader("Content-Type")
        assert corpo == b"// script do colar vindo do MVO"
        servidor.colar.update(js=b"", quando=time.time())   # MVO fora do ar: vale o script que vem no porteiro
        assert b"dispatchEvent(new Event('focus'))" in pedir("/mvo-colar.js")[1]
    finally:
        for s in (servidor, tela):
            s.shutdown()
            s.server_close()
    assert porteiro.com_script_colar(b"<p>sem head</p>").startswith(b'<script src="/mvo-colar.js">')
    feito = porteiro.com_script_colar(b"<HEAD></HEAD>")
    assert porteiro.com_script_colar(feito) == feito   # não acrescenta duas vezes


def test_caddy_manda_a_pagina_da_tela_pelo_porteiro():
    for arquivo in (VM / "Caddyfile", VM / "mac" / "Caddyfile"):
        texto = arquivo.read_text(encoding="utf-8")
        assert "/mvo-saude /mvo-colar.js" in texto
        pagina = texto.index("reverse_proxy @pagina porteiro:9100")
        assert texto.index("forward_auth") < pagina < texto.index(":3000 {")   # depois do login, antes da tela


def test_arquivo_baixado_na_tela_vai_para_o_pc_de_quem_usa(tmp_path):
    """11/12: "quando o computador virtual baixar um arquivo, que fique salvo também no PC" de quem está usando."""
    import os

    pasta = tmp_path / "Downloads"
    pasta.mkdir()
    (tmp_path / "segredo.txt").write_text("não pode sair")
    cfg = porteiro.Config(segredo=SEGREDO, mvo_url="https://mvo.exemplo.com.br", origens=["https://mvo.exemplo.com.br"],
                          downloads=str(pasta))
    servidor = porteiro.Servidor(("127.0.0.1", 0), cfg)
    threading.Thread(target=servidor.serve_forever, daemon=True).start()
    sessao = porteiro.assinar(SEGREDO, "sessao", {"u": 3, "n": "Ana", "exp": time.time() + 60})
    biscoito = {"Cookie": f"{porteiro.COOKIE}={sessao}"}

    def pedir(caminho, cabecalhos=None):
        conexao = http.client.HTTPConnection("127.0.0.1", servidor.server_address[1], timeout=5)
        conexao.request("GET", caminho, headers=cabecalhos or {})
        resposta = conexao.getresponse()
        corpo = resposta.read()
        conexao.close()
        return resposta, corpo

    try:
        assert pedir("/mvo-baixados")[0].status == 401   # sem sessão: nada
        assert pedir("/mvo-baixar?nome=a.pdf")[0].status == 401
        r, corpo = pedir("/mvo-baixados", biscoito)
        inicio = json.loads(corpo)
        assert r.status == 200 and inicio["ligado"] and inicio["arquivos"] == []

        antes = time.time() - 60
        for nome, conteudo in (("bilhete ação.pdf", b"%PDF-1"), ("antigo.pdf", b"x"), ("meio.pdf.crdownload", b"y"),
                               (".escondido", b"z"), ("agora.pdf", b"w")):
            (pasta / nome).write_bytes(conteudo)
        os.utime(pasta / "bilhete ação.pdf", (antes + 30, antes + 30))
        os.utime(pasta / "antigo.pdf", (antes - 100, antes - 100))   # já estava lá antes de abrir a tela
        os.utime(pasta / "meio.pdf.crdownload", (antes + 30, antes + 30))  # ainda baixando
        os.utime(pasta / ".escondido", (antes + 30, antes + 30))
        # agora.pdf acabou de ser gravado: espera parar de mudar
        r, corpo = pedir(f"/mvo-baixados?desde={antes}", biscoito)
        assert [a["nome"] for a in json.loads(corpo)["arquivos"]] == ["bilhete ação.pdf"]

        r, corpo = pedir("/mvo-baixar?nome=" + porteiro.quote("bilhete ação.pdf"), biscoito)
        assert r.status == 200 and corpo == b"%PDF-1"
        assert r.getheader("Content-Disposition") == "attachment; filename*=UTF-8''bilhete%20a%C3%A7%C3%A3o.pdf"
        # outro PC com a tela aberta: não recebe de novo
        assert pedir("/mvo-baixar?nome=" + porteiro.quote("bilhete ação.pdf"), biscoito)[0].status == 409
        assert json.loads(pedir(f"/mvo-baixados?desde={antes}", biscoito)[1])["arquivos"] == []

        for nome in ("../segredo.txt", "..", ".escondido", "sub/x", "nao-existe.pdf", ""):
            assert pedir("/mvo-baixar?nome=" + porteiro.quote(nome, safe=""), biscoito)[0].status == 404, nome

        cfg.downloads = ""   # máquina sem a pasta (na nuvem): o script para de olhar
        assert json.loads(pedir("/mvo-baixados", biscoito)[1])["ligado"] is False
    finally:
        servidor.shutdown()
        servidor.server_close()


def test_mac_entrega_os_downloads_ao_porteiro():
    compose = (VM / "mac" / "docker-compose.yml").read_text(encoding="utf-8")
    assert "./navegadores:/navegadores:ro" in compose and "DOWNLOADS: /navegadores" in compose
    assert "navegadores" in (VM / "mac" / "instalar.sh").read_text(encoding="utf-8")
    for arquivo in (VM / "Caddyfile", VM / "mac" / "Caddyfile"):
        assert "/mvo-baixados /mvo-baixar" in arquivo.read_text(encoding="utf-8")
    script = (VM.parent / "app" / "static" / "computador-colar.js").read_text(encoding="utf-8")
    assert "/mvo-baixados" in script and "mvo-arquivo" in script
