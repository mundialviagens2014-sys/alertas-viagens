"""Menu "Contas" do computador virtual (vm/extensao/contas.js): as contas com login e senha do programa do site
aberto, o acesso salvo (sessão) que vale para todos e o prazo de 20 dias."""
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.cripto import cifrar
from app.main import app
from app.models_mvo import Colaborador, ContaPrograma, RegistroAcesso
from app.mvo import computador, contas_site

VM = Path(__file__).resolve().parents[1] / "vm"


@pytest.fixture()
def cliente(db):
    computador.gerar_segredo(db)
    computador.salvar_endereco(db, "https://pc.exemplo.com.br")
    db.commit()
    with TestClient(app) as c:
        c.headers["X-Mvo-Chave"] = computador.chave_extensao(db)
        yield c


def _conta(db, nome, programa="Smiles", login="", senha="", acesso_dias_atras=None, sessao=False, cpf=None):
    conta = ContaPrograma(colaborador=Colaborador(nome=nome, cpf=cpf), programa=programa,
                          login_cripto=cifrar(login), senha_cripto=cifrar(senha), numero="123")
    if acesso_dias_atras is not None:
        conta.acesso_em = datetime.now() - timedelta(days=acesso_dias_atras, hours=1)
    if sessao:
        conta.sessao_cripto = cifrar('{"cookies": [{"name": "s", "value": "1", "domain": ".smiles.com.br"}], "local": {}}')
    db.add(conta)
    db.flush()
    return conta


def test_site_do_endereco():
    assert contas_site.site_do_endereco("www.smiles.com.br")[0] == "Smiles"
    assert contas_site.site_do_endereco("b2c.voegol.com.br")[0] == "Smiles"
    assert contas_site.site_do_endereco("www.latamairlines.com")[0] == "LATAM Pass"
    assert contas_site.site_do_endereco("www.voeazul.com.br")[0] == "Azul Fidelidade"
    for ruim in ("", None, "smiles.com.br.golpe.com", "naosmiles.com.br", "x" * 300, "a b"):
        assert contas_site.site_do_endereco(ruim) is None, ruim


def test_lista_so_do_programa_do_site_na_ordem_dos_dias(db, cliente):
    _conta(db, "Nunca Usada", login="nunca@x.com", senha="s1")
    _conta(db, "Falta Um", login="um@x.com", senha="s2", acesso_dias_atras=19, sessao=True)
    _conta(db, "Falta Dez", login="dez@x.com", senha="s3", acesso_dias_atras=10, sessao=True)
    _conta(db, "Expirou", login="exp@x.com", senha="s4", acesso_dias_atras=25)
    _conta(db, "Sem Senha")  # sem login nem senha: fora da lista
    _conta(db, "Da Latam", programa="LATAM Pass", login="latam@x.com", senha="s5")
    inativa = _conta(db, "Inativa", login="i@x.com", senha="s6")
    inativa.ativa = False
    db.commit()

    r = cliente.get("/api/computador/contas?site=www.smiles.com.br")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    dados = r.json()
    assert dados["programa"] == "Smiles" and dados["dias_acesso"] == 20 and "smiles.com.br" in dados["dominios"]
    nomes = [c["titular"] for c in dados["contas"]]
    assert nomes == ["Falta Um", "Falta Dez", "Expirou", "Nunca Usada"]  # menos dias primeiro
    primeira = dados["contas"][0]
    assert (primeira["login"], primeira["senha"], primeira["dias"], primeira["tem_sessao"]) == ("um@x.com", "s2", 1, True)
    assert dados["contas"][2]["dias"] <= 0 and dados["contas"][3]["dias"] is None
    assert db.query(RegistroAcesso).filter_by(acao="computador_contas").count() == 1

    assert cliente.get("/api/computador/contas?site=www.google.com").json() == {"programa": None, "contas": []}
    sem_chave = cliente.get("/api/computador/contas?site=www.smiles.com.br", headers={"X-Mvo-Chave": "errada"})
    assert sem_chave.status_code == 403


def test_salvar_e_entrar_com_o_acesso_salvo(db, cliente):
    conta = _conta(db, "Maria", login="maria@x.com", senha="s1")
    latam = _conta(db, "João", programa="LATAM Pass", login="j@x.com", senha="s2")
    db.commit()
    url = f"/api/computador/contas/{conta.id}/sessao"
    assert cliente.get(url + "?site=www.smiles.com.br").status_code == 404  # ainda sem acesso salvo

    cookies = [{"name": "token", "value": "abc", "domain": ".smiles.com.br", "path": "/", "httpOnly": True}]
    local = {"origem": "https://www.smiles.com.br", "itens": {"user": "maria"}}
    assert cliente.post(url, json={"site": "www.smiles.com.br", "cookies": []}).status_code == 400  # não entrou
    r = cliente.post(url, json={"site": "www.smiles.com.br", "cookies": cookies, "local": local})
    assert r.json() == {"ok": True, "dias": 20}
    db.refresh(conta)
    assert conta.acesso_em and "abc" not in conta.sessao_cripto  # guardado com criptografia
    assert contas_site.dias_restantes(conta) == 20

    r = cliente.get(url + "?site=www.smiles.com.br")
    assert r.json()["cookies"] == cookies and r.json()["local"] == local and r.json()["dias"] == 20
    # a conta da LATAM não sai pelo site da Smiles (nem é salva por ele)
    assert cliente.get(f"/api/computador/contas/{latam.id}/sessao?site=www.smiles.com.br").status_code == 404
    assert cliente.post(f"/api/computador/contas/{latam.id}/sessao",
                        json={"site": "www.smiles.com.br", "cookies": cookies}).status_code == 404
    acoes = {r.detalhe.split(" (")[0] for r in db.query(RegistroAcesso).filter_by(acao="computador_conta")}
    assert acoes == {"salvou o acesso", "entrou com o acesso salvo"}
    assert cliente.get(url + "?site=www.smiles.com.br", headers={"X-Mvo-Chave": "x"}).status_code == 403


def test_extensao_tem_o_menu_nos_sites_dos_programas():
    import json

    manifesto = json.loads((VM / "extensao" / "manifest.json").read_text(encoding="utf-8"))
    script = manifesto["content_scripts"][0]
    assert script["js"] == ["contas.js"] and "https://*.smiles.com.br/*" in script["matches"]
    assert "https://*.latamairlines.com/*" in script["matches"] and "https://*.voeazul.com.br/*" in script["matches"]
    for d in {d for _, _, ds in contas_site.SITES for d in ds}:  # todo site do MVO tem o menu
        assert f"https://*.{d}/*" in script["matches"], d
    # o service worker muda de nome a cada versão: com o nome antigo, o Chrome seguia com o fundo.js velho do perfil
    servico = manifesto["background"]["service_worker"]
    assert servico != "fundo.js" and servico in (VM / "mac" / "instalar.sh").read_text(encoding="utf-8")
    fundo = (VM / "extensao" / servico).read_text(encoding="utf-8")
    assert "/api/computador/contas" in fundo and "chrome.cookies.set" in fundo


def test_extensao_sem_camera_e_qr_do_cliente_em_todos_os_sites():
    """18/12: sem câmera, os sites de reconhecimento facial mostram o QR Code para o cliente terminar no celular, e a
    extensão oferece o link dele para mandar no WhatsApp."""
    import json

    manifesto = json.loads((VM / "extensao" / "manifest.json").read_text(encoding="utf-8"))
    scripts = {tuple(s["js"]): s for s in manifesto["content_scripts"]}
    camera = scripts[("sem-camera.js",)]
    assert camera["world"] == "MAIN" and camera["run_at"] == "document_start" and camera["all_frames"]
    assert camera["matches"] == ["https://*/*"]
    qr = scripts[("jsqr.js", "qr-cliente.js")]
    assert qr["all_frames"] and qr["matches"] == ["https://*/*"]
    texto = (VM / "extensao" / "sem-camera.js").read_text(encoding="utf-8")
    assert "videoinput" in texto and "NotFoundError" in texto
    # 22/12: o reconhecimento da Smiles é da Unico, que só mostra o QR no Opera ("OPR"): nos quadros dela, e só neles,
    # o navegador se apresenta como Opera
    unico = scripts[("biometria-qr.js",)]
    assert unico["world"] == "MAIN" and unico["run_at"] == "document_start" and unico["all_frames"]
    assert set(unico["matches"]) == {"https://*.unico.app/*", "https://*.unico.io/*"}
    opera = (VM / "extensao" / "biometria-qr.js").read_text(encoding="utf-8")
    assert '" OPR/"' in opera and "userAgentData" in opera
    # 23/12: o QR só vem em aparelho de mesa (Mac com toque ela trata como iPad, e lá cai em "navegador incompatível")
    assert '"maxTouchPoints", 0' in opera and '"mobile", false' in opera
    # o QR da Unico vem sem margem branca: a leitura põe a margem
    assert "margem" in (VM / "extensao" / "qr-cliente.js").read_text(encoding="utf-8")
    # todo arquivo da extensão é baixado pelos dois instaladores
    arquivos = {f for s in manifesto["content_scripts"] for f in s["js"]}
    for instalador in ("instalar.sh", "mac/instalar.sh"):
        linha = next(x for x in (VM / instalador).read_text(encoding="utf-8").splitlines() if "for arquivo in manifest" in x)
        assert all(f in linha for f in arquivos), (instalador, linha)
