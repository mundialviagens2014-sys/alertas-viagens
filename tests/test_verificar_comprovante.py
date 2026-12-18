"""Financeiro → Verificar comprovante: a IA lê, o banco confere e a tela mostra o veredito (sem dar baixa)."""
import io
from datetime import date, timedelta

import httpx
import pytest

from app.models_mvo import Recebimento
from app.mvo import cobrancas as cb
from app.mvo import financeiro as fin
from app.mvo import stone_arquivo as sa
from tests.test_stone_arquivo import ARQUIVO, CHAVE, CNPJ, DEVOLVIDO, E2E, OUTRO, StoneDeMentira

ONTEM = date.today() - timedelta(days=1)


def _lido(e2e=E2E, valor=500, **troca):
    bruto = {"e_comprovante": True, "concluido": True, "agendamento": False, "tipo": "pix", "valor": valor,
             "data": ONTEM.strftime("%d/%m/%Y"), "hora": "10:31", "pagador": "AGENCIA SOL",
             "recebedor": "MUNDIAL TURISMO LTDA", "recebedor_documento": "11.222.333/0001-81", "id_transacao": e2e}
    bruto.update(troca)
    return fin.arrumar_leitura(bruto)


@pytest.fixture()
def stone(db, monkeypatch):
    cb.gravar_config(db, [{"nome": "Stone", "tipo": "cnpj", "chave": "11.222.333/0001-81",
                           "titular": "Mundial Turismo LTDA", "cidade": "Crateus", "banco": "Stone"}], "", 2)
    falso = StoneDeMentira()
    monkeypatch.setattr(sa, "TRANSPORTE_TESTE", httpx.MockTransport(falso))
    sa.gravar(db, CHAVE, CNPJ, "")
    db.commit()
    falso.arquivos["/pix/ontem.csv"] = ARQUIVO.encode()
    sa.processar_arquivo(db, ONTEM, "https://arquivos.stone.teste/pix/ontem.csv")
    return falso


def test_vereditos(db, stone):
    v = fin.verificar(db, _lido())
    assert v.veredito == "verdadeiro" and v.conta == "Stone" and v.banco.pagador == "AGENCIA SOL"
    assert fin.verificar(db, _lido(valor=450)).veredito == "suspeito"            # valor alterado
    assert fin.verificar(db, _lido(DEVOLVIDO)).veredito == "suspeito"             # Pix devolvido
    assert fin.verificar(db, _lido(OUTRO)).veredito == "aguardando"               # o arquivo de hoje ainda não veio
    outro = fin.verificar(db, _lido(recebedor="FULANO DE TAL", recebedor_documento="999"))
    assert outro.veredito == "suspeito" and any("não é uma das contas" in a for a in outro.avisos)
    assert fin.verificar(db, {"lido": False}).veredito == "ilegivel"
    assert db.query(Recebimento).count() == 0                                     # só verifica: nada guardado


def test_pela_tela_cola_o_print_e_ve_o_veredito(db, stone, monkeypatch):
    from fastapi.testclient import TestClient

    from app import ia
    from app.main import app

    monkeypatch.setattr(ia, "configurada", lambda: True)
    monkeypatch.setattr(ia, "cota_disponivel", lambda db: True)
    monkeypatch.setattr(ia, "registrar_uso", lambda db: None)
    leituras = [_lido(), _lido(valor=450)]
    monkeypatch.setattr(fin, "ler_comprovante", lambda dados, mime, cliente_http=None: leituras.pop(0))
    from PIL import Image
    png = io.BytesIO()
    Image.new("RGB", (40, 60), "white").save(png, "PNG")
    with TestClient(app) as site:
        assert site.post("/login", data={"login": "admin", "senha": "admin123"}).status_code == 200
        assert 'href="/financeiro/verificar"' in site.get("/financeiro").text          # botão no A receber e no menu
        tela = site.get("/financeiro/verificar").text
        assert "Verificar comprovante" in tela and "data-colar" in tela and "Stone" in tela
        r = site.post("/financeiro/verificar", files={"comprovante": ("print.png", png.getvalue(), "image/png")})
        assert r.status_code == 200 and "Comprovante verdadeiro" in r.text and "vc-verdadeiro" in r.text
        assert "AGENCIA SOL" in r.text and "data:image/" in r.text and E2E in r.text
        r = site.post("/financeiro/verificar", files={"comprovante": ("print.png", png.getvalue(), "image/png")})
        assert "Não confere com o banco" in r.text and "R$ 450,00" in r.text
        assert site.post("/financeiro/verificar", follow_redirects=False).status_code == 303   # sem arquivo
    assert db.query(Recebimento).count() == 0


def test_verificar_e_dar_baixa_como_no_a_receber(db, stone, monkeypatch):
    import re
    from datetime import datetime

    from fastapi.testclient import TestClient

    from app import ia
    from app.main import app
    from app.models_mvo import Agencia, Emissao

    agencia = Agencia(nome="Agência Sol", tipo_negocio="B2B")
    outra = Agencia(nome="Agência Lua", tipo_negocio="B2B")
    db.add_all([agencia, outra])
    db.flush()
    for a, valor, loc in ((agencia, 500, "SOL111"), (outra, 300, "LUA222")):
        db.add(Emissao(data_emissao=datetime.combine(ONTEM - timedelta(days=3), datetime.min.time()), preco_venda=valor,
                       agencia_id=a.id, localizador=loc, origem="FOR", destino="GRU", status="ativa"))
    fin.salvar_configuracao(db, ONTEM - timedelta(days=30))
    db.commit()
    monkeypatch.setattr(ia, "configurada", lambda: True)
    monkeypatch.setattr(ia, "cota_disponivel", lambda db: True)
    monkeypatch.setattr(ia, "registrar_uso", lambda db: None)
    lidas = []
    monkeypatch.setattr(fin, "ler_comprovante", lambda dados, mime, cliente_http=None: lidas.append(1) or _lido())
    from PIL import Image
    png = io.BytesIO()
    Image.new("RGB", (40, 60), "white").save(png, "PNG")
    with TestClient(app) as site:
        assert site.post("/login", data={"login": "admin", "senha": "admin123"}).status_code == 200
        r = site.post("/financeiro/verificar", files={"comprovante": ("print.png", png.getvalue(), "image/png")})
        assert "Dar baixa com este comprovante" in r.text
        escolhido = re.search(r'<option value="([^"]+)" selected>([^<]+)', r.text)
        assert escolhido and escolhido.group(2).startswith("Agência Sol") and "combina" in escolhido.group(2)
        token = re.search(r'name="token" value="([^"]+)"', r.text).group(1)
        arquivo = re.search(r'name="arquivo" value="([^"]+)"', r.text).group(1)
        # arquivo trocado no navegador: recusa
        assert site.post("/financeiro/verificar/baixa", data={"d": escolhido.group(1), "token": token,
                                                              "arquivo": "AAAA"}, follow_redirects=False).status_code == 303
        assert db.query(Recebimento).count() == 0
        r = site.post("/financeiro/verificar/baixa", data={"d": escolhido.group(1), "token": token, "arquivo": arquivo},
                      follow_redirects=False)
        assert r.status_code == 303 and "/financeiro/devedor" in r.headers["location"]
        db.expire_all()
        rec = db.query(Recebimento).one()
        assert rec.status == "ativo" and rec.devedor_nome == "Agência Sol" and rec.valor == 500
        assert rec.banco_situacao == "confirmado" and rec.conferido_por == "Stone (automático)"
        assert len(lidas) == 1                        # a IA leu uma vez só
        # o mesmo comprovante de novo: recusa (já usado)
        site.post("/financeiro/verificar/baixa", data={"d": escolhido.group(1), "token": token, "arquivo": arquivo})
        assert db.query(Recebimento).count() == 1
