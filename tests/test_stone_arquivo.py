"""A receber: conferir os Pix da Stone pelo arquivo diário da API de Conciliação (Stone simulada)."""
import base64
import gzip
import json
from datetime import date, datetime, timedelta

import httpx
import pytest

from app.models_mvo import Agencia, Emissao, PixStone
from app.mvo import banco_pix as banco
from app.mvo import cobrancas as cb
from app.mvo import financeiro as fin
from app.mvo import stone_arquivo as sa

HOJE = date.today()
ONTEM = HOJE - timedelta(days=1)
E2E = "E1234567820261216103112345678901"
OUTRO = "E9999999920261216103112345678901"
DEVOLVIDO = "E5555555520261216103112345678901"
CHAVE = "chave-conciliacao-123"
CNPJ = "11222333000181"
CABECALHO = ("id;amount;status;payment_method;created_at;merchant__document;pix_transaction__type;"
             "pix_transaction__e2e_id;pix_transaction__pix_key;pix_transaction__is_pix_sale_key;"
             "pix_transaction__paid_amount;pix_transaction__canceled_amount;pix_transaction__fee_amount;"
             "pix_transaction__expires_in;pix_transaction__payer__name;pix_transaction__payer__document_type;"
             "pix_transaction__payer__document;pix_transaction__payer__ispb;pix_transaction__payer__institution_name;"
             "pix_transaction__additional_data;pix_transaction__terminal__type;pix_transaction__terminal__serial_number;"
             "pix_transaction__detail__operation;pix_transaction__detail__provider_datetime;"
             "pix_transaction__detail__operation_amount;pix_transaction__detail__qrcode_content;"
             "pix_transaction__detail__description;pix_transaction__detail__refund_id;pix_transaction__detail__reason")


def _linha(e2e, centavos, status="paid", operacao="pay", cancelado=0, pagador="AGENCIA SOL"):
    return (f"id1;{centavos};{status};pix;2026-12-16T13:31:00.000000+00:00;3,03377E+12;static;{e2e};chave;;{centavos};"
            f"{cancelado};5;;{pagador};cnpj;***;0;Banco;[];;;{operacao};2026-12-16T13:31:01.000;{centavos};;;;")


ARQUIVO = "\r\n".join([CABECALHO, _linha(E2E, 50000), _linha(DEVOLVIDO, 50000),
                       _linha(DEVOLVIDO, 50000, "canceled", "cancel", 50000)]) + "\r\n"


class StoneDeMentira:
    def __init__(self, arquivos=None, recusar=False):
        self.arquivos, self.recusar, self.pedidos, self.webhook = arquivos or {}, recusar, [], None

    def __call__(self, pedido: httpx.Request) -> httpx.Response:
        self.pedidos.append((pedido.method, str(pedido.url)))
        if pedido.url.host == "arquivos.stone.teste":   # o link pré-assinado do aviso (sem a chave)
            assert "Authorization" not in pedido.headers
            return httpx.Response(200, content=self.arquivos[pedido.url.path])
        assert pedido.headers["Authorization"] == "Basic " + base64.b64encode(f"{CHAVE}:".encode()).decode()
        assert pedido.headers["x-user-type"] == "client"
        if self.recusar:
            return httpx.Response(401, json={})
        if pedido.url.path == "/v2/webhook":
            corpo = json.loads(pedido.content)
            if pedido.method == "POST" and self.webhook is not None:
                return httpx.Response(409)
            self.webhook = corpo
            return httpx.Response(201 if pedido.method == "POST" else 204)
        if pedido.url.path.startswith(f"/v2/merchant/{CNPJ}/conciliation-file/pix/"):
            return httpx.Response(202)
        return httpx.Response(404)


@pytest.fixture()
def stone(db, monkeypatch):
    falso = StoneDeMentira()
    monkeypatch.setattr(sa, "TRANSPORTE_TESTE", httpx.MockTransport(falso))
    monkeypatch.setattr(sa, "EM_FUNDO", False)
    return falso


@pytest.fixture()
def base(db):
    cb.gravar_config(db, [{"nome": "Stone", "tipo": "cnpj", "chave": "11.222.333/0001-81",
                           "titular": "Mundial Turismo LTDA", "cidade": "Crateus", "banco": "Stone"}], "", 2)
    agencia = Agencia(nome="Agência Sol", tipo_negocio="B2B")
    db.add(agencia)
    db.flush()
    db.add(Emissao(data_emissao=datetime.combine(ONTEM - timedelta(days=3), datetime.min.time()), preco_venda=500,
                   agencia_id=agencia.id, localizador="AAA111", origem="FOR", destino="GRU", status="ativa"))
    db.commit()
    return f"a:{agencia.id}"


def _lido(e2e=E2E, valor=500):
    return fin.arrumar_leitura({
        "e_comprovante": True, "concluido": True, "agendamento": False, "tipo": "pix", "valor": valor,
        "data": ONTEM.strftime("%d/%m/%Y"), "hora": "10:31", "pagador": "AGENCIA SOL", "recebedor": "MUNDIAL TURISMO LTDA",
        "recebedor_documento": "11.222.333/0001-81", "id_transacao": e2e})


def _receber(db, stone, dia, conteudo=ARQUIVO, comprimir=False):
    caminho = f"/pix/{dia.isoformat()}.csv"
    dados = conteudo.encode("utf-8")
    stone.arquivos[caminho] = gzip.compress(dados) if comprimir else dados
    return sa.processar_arquivo(db, dia, "https://arquivos.stone.teste" + caminho)


def test_le_o_arquivo_juntando_o_pix_e_o_cancelamento():
    linhas = {x["e2e"]: x for x in sa.ler_csv("\ufeff" + ARQUIVO)}
    assert linhas[E2E]["centavos"] == 50000 and linhas[E2E]["cancelado"] == 0
    assert linhas[E2E]["pagador"] == "AGENCIA SOL" and linhas[E2E]["horario"].startswith("2026-12-16T13:31")
    assert linhas[DEVOLVIDO]["cancelado"] == 50000


def test_chave_cifrada_cnpj_conferido_e_campo_vazio_mantem(db):
    sa.gravar(db, CHAVE, "11.222.333/0001-81", "")
    c = sa.ler_config(db)
    assert sa.configurado(db) and c["documento"] == CNPJ and CHAVE not in c["chave"] and len(c["token"]) >= 20
    sa.gravar(db, "", "", "Stone")
    assert sa.configurado(db) and sa.ler_config(db)["recebedor"] == "Stone"
    with pytest.raises(sa.ErroStone):
        sa.gravar(db, "", "123", "")
    assert banco.configurado(db) and "stone_arquivo" in banco.ligados(db)


def test_comprovante_espera_a_stone_e_e_confirmado_no_arquivo_da_manha(db, base, stone):
    sa.gravar(db, CHAVE, CNPJ, "")
    db.commit()
    rec = fin.anexar(db, "Ana", base, b"print-ok", "image/png", _lido(), hoje=HOJE)
    db.commit()
    assert rec.banco_situacao == "aguardando" and "manhã seguinte" in rec.banco_texto
    assert rec.status == "ativo" and rec.conferido_em is None          # os critérios deram a baixa; o banco ainda não
    assert banco.qual_conferir(db, _lido(), "Stone") == ["stone_arquivo"]
    # a rodada da madrugada pede o arquivo de ontem
    pedidos = sa.pedir_pendentes(db, agora=datetime.combine(HOJE, datetime.min.time()).replace(hour=3, minute=20))
    assert ONTEM in pedidos and any(f"/conciliation-file/pix/{ONTEM.isoformat()}" in u for _, u in stone.pedidos)
    assert sa.pedir_pendentes(db, agora=datetime.now()) == []        # pedido há pouco: não repete
    # o aviso chega e o arquivo (gzip) é baixado: o comprovante fica confirmado sozinho
    assert _receber(db, stone, ONTEM, comprimir=True) == 2
    db.refresh(rec)
    assert rec.banco_situacao == "confirmado" and rec.conferido_por == "Stone (automático)"
    assert "AGENCIA SOL" in rec.banco_texto and db.query(PixStone).count() == 2


def test_pix_ausente_so_vira_nao_encontrado_com_os_dois_arquivos_e_devolvido_diverge(db, base, stone):
    sa.gravar(db, CHAVE, CNPJ, "")
    db.commit()
    _receber(db, stone, ONTEM)
    assert sa.conferir(db, DEVOLVIDO, 500, ONTEM).situacao == "divergente"
    assert sa.conferir(db, E2E, 450, ONTEM).situacao == "divergente"     # valor diferente do comprovante
    rec = fin.anexar(db, "Ana", base, b"print-falso", "image/png", _lido(OUTRO), hoje=HOJE)
    db.commit()
    assert rec.banco_situacao == "aguardando"   # o Pix de perto da meia-noite pode estar no arquivo de hoje
    _receber(db, stone, HOJE, CABECALHO + "\r\n")
    db.refresh(rec)
    assert rec.banco_situacao == "nao_encontrado" and "NÃO tem este Pix" in rec.banco_texto


def test_aviso_da_stone_pelo_webhook(db, base, stone):
    from fastapi.testclient import TestClient

    from app.main import app

    sa.gravar(db, CHAVE, CNPJ, "")
    db.commit()
    token = sa.ler_config(db)["token"]
    rec = fin.anexar(db, "Ana", base, b"print-webhook", "image/png", _lido(), hoje=HOJE)
    db.commit()
    stone.arquivos["/pix/x.csv"] = ARQUIVO.encode()
    with TestClient(app) as site:
        assert site.post("/api/stone/pix/errado", json={"type": "validation_notification"}).status_code == 404
        assert site.post(f"/api/stone/pix/{token}", json={"type": "validation_notification"}).json() == {"ok": True}
        assert site.post(f"/api/stone/pix/{token}", json={"type": "pix", "url": "http://x", "document": CNPJ,
                                                           "referenceDate": ONTEM.isoformat()}).status_code == 400
        r = site.post(f"/api/stone/pix/{token}", json={"type": "pix", "url": "https://arquivos.stone.teste/pix/x.csv",
                                                       "document": CNPJ, "referenceDate": ONTEM.isoformat()})
        assert r.status_code == 200
    db.expire_all()
    assert sa.dia_recebido(sa.ler_config(db), ONTEM)
    assert db.get(type(rec), rec.id).banco_situacao == "confirmado"


def test_pela_tela_ligar_cadastra_o_aviso_e_pede_o_arquivo(db, monkeypatch, stone):
    from fastapi.testclient import TestClient

    from app.config import settings
    from app.main import app

    monkeypatch.setattr(settings, "site_url", "https://buscas.outro-site.teste")   # o SITE_URL não é o MVO
    with TestClient(app, base_url="https://mvo.teste") as site:
        assert site.post("/login", data={"login": "admin", "senha": "admin123"}).status_code == 200
        assert "API de Conciliação" in site.get("/cobrancas/recebimento").text
        r = site.post("/cobrancas/recebimento/stone-arquivo", data={"chave": CHAVE, "documento": "11.222.333/0001-81"},
                      follow_redirects=False)
        assert r.status_code == 303
        db.expire_all()
        token = sa.ler_config(db)["token"]
        assert stone.webhook == {"url": f"https://mvo.teste/api/stone/pix/{token}"}
        assert any(f"/pix/{ONTEM.isoformat()}" in u for _, u in stone.pedidos)
        tela = site.get("/cobrancas/recebimento").text
        assert "Stone ligada" in tela and CHAVE not in tela and "Pedir o arquivo de ontem agora" in tela
        # salvar de novo troca o aviso (a Stone responde 409 ao segundo cadastro)
        site.post("/cobrancas/recebimento/stone-arquivo", data={"chave": "", "documento": CNPJ})
        assert ("PUT", "https://conciliation.stone.com.br/v2/webhook") in stone.pedidos
        assert site.post("/cobrancas/recebimento/stone-arquivo", data={"acao": "pedir"},
                         follow_redirects=False).status_code == 303
        # chave recusada: aparece o erro, sem quebrar
        stone.recusar = True
        site.post("/cobrancas/recebimento/stone-arquivo", data={"chave": CHAVE, "documento": CNPJ})
        assert "recusou a chave" in site.get("/cobrancas/recebimento").text
        site.post("/cobrancas/recebimento/stone-arquivo", data={"acao": "desligar"})
        db.expire_all()
        assert not sa.configurado(db)


def test_tela_dos_arquivos_recebidos_da_stone(db):
    """22/12: em Cobranças, ver os arquivos que a Stone mandou e cada Pix de um dia (com o comprovante que o usou)."""
    from datetime import date

    from fastapi.testclient import TestClient

    from app.main import app
    from app.models_mvo import PixStone, Recebimento

    dia = date(2026, 12, 21)
    db.add_all([PixStone(e2e="E1", dia=dia, centavos=50000, cancelado=0, horario="2026-12-21T14:03:11Z", pagador="AGENCIA SOL"),
                PixStone(e2e="E2", dia=dia, centavos=12000, cancelado=2000, horario="2026-12-21T16:10:00Z", pagador="JOSE")])
    db.add(Recebimento(devedor="a:1", devedor_nome="Agência Sol", valor=500, data=dia, arquivo=b"x", impressao="h1",
                       id_transacao="E1", status="ativo"))
    sa._marcar_dia(db, dia, "recebido", 2)
    sa._marcar_dia(db, date(2026, 12, 20), "erro", erro="A Stone recusou")
    db.commit()
    lista = sa.arquivos(db, hoje=date(2026, 12, 22))
    assert [a["dia"] for a in lista] == [dia, date(2026, 12, 20)]
    assert lista[0]["n"] == 2 and lista[0]["total"] == 600 and lista[1]["situacao"] == "falhou"
    with TestClient(app) as site:
        assert site.post("/login", data={"login": "admin", "senha": "admin123"}).status_code == 200
        assert "Pix recebidos na Stone" in site.get("/cobrancas").text
        r = site.get("/cobrancas/pix-stone")
        assert r.status_code == 200 and "21/12/2026" in r.text
        assert "11:03" in r.text and "AGENCIA SOL" in r.text and "Agência Sol" in r.text and "1 sem comprovante" in r.text
        assert "devolvido" in r.text
        assert "A Stone recusou" in site.get("/cobrancas/pix-stone?dia=2026-12-20").text
        csv = site.get("/cobrancas/pix-stone?dia=2026-12-21&formato=csv")
        assert csv.headers["content-type"].startswith("text/csv") and "JOSE;120,00;20,00;E2" in csv.text


def test_arquivo_vazio_e_pedido_de_novo_e_a_tela_explica(db, stone):
    """22/12: "quando chega os arquivos vem vazio". O arquivo só com o cabeçalho fica marcado como vazio (não como
    erro do MVO), é pedido mais uma vez depois das 6h, e a tela explica as causas e deixa pedir o dia de novo."""
    from datetime import datetime, timedelta

    from fastapi.testclient import TestClient

    from app.main import app

    sa.gravar(db, CHAVE, CNPJ, "")
    db.commit()
    hoje = date.today()
    dia = hoje - timedelta(days=1)

    def chegou_as(hora: str) -> None:
        cfg = sa._bruto(db)
        cfg["dias"][dia.isoformat()]["em"] = f"{hoje:%d/%m/%Y} {hora}"
        sa._gravar(db, cfg)

    assert _receber(db, stone, dia, CABECALHO + "\r\n") == 0
    info = sa.ler_config(db)["dias"][dia.isoformat()]
    assert info["s"] == "recebido" and info["n"] == 0 and info["b"] == 0 and info["v"] == 1 and info["cab"] == ""
    assert sa.vazio_de(info) == "sem_movimento"
    chegou_as("03:25")
    as_ = lambda h, m: datetime.combine(hoje, datetime.min.time()).replace(hour=h, minute=m)   # noqa: E731
    assert dia not in sa.pedir_pendentes(db, as_(4, 20))          # antes das 6h: ainda não
    assert dia in sa.pedir_pendentes(db, as_(6, 20))              # depois das 6h (e 2 h depois de chegar): pede de novo
    assert sa.ler_config(db)["dias"][dia.isoformat()]["s"] == "pedido"
    assert _receber(db, stone, dia, CABECALHO + "\r\n") == 0
    assert sa.ler_config(db)["dias"][dia.isoformat()]["v"] == 2
    chegou_as("06:40")
    assert dia not in sa.pedir_pendentes(db, as_(12, 20))         # vazio pela segunda vez: não insiste
    db.commit()
    with TestClient(app) as site:
        assert site.post("/login", data={"login": "admin", "senha": "admin123"}).status_code == 200
        tela = site.get(f"/cobrancas/pix-stone?dia={dia.isoformat()}").text
        assert "A Stone mandou o arquivo desse dia vazio" in tela and "só o cabeçalho" in tela and "já pedido 2 vezes" in tela
        assert f"Pedir o arquivo de {dia:%d/%m} de novo" in tela and "veio vazio" in tela
        r = site.post("/cobrancas/recebimento/stone-arquivo", data={"acao": "pedir", "dia": dia.isoformat()}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].endswith(f"/cobrancas/pix-stone?dia={dia.isoformat()}")
        db.expire_all()
        assert sa.ler_config(db)["dias"][dia.isoformat()]["s"] == "pedido"
        velho = (hoje - timedelta(days=200)).isoformat()
        site.get("/cobrancas/pix-stone")      # mostra (e gasta) o aviso do pedido de cima
        assert "até 3 meses" in site.post("/cobrancas/recebimento/stone-arquivo", data={"acao": "pedir", "dia": velho}).text


def test_arquivo_com_outro_separador_ou_colunas_desconhecidas(db, stone):
    """Se a Stone mandar com vírgula, ou com nomes em maiúsculas, o MVO lê; se mudar as colunas, a tela diz que o
    arquivo veio com linhas que ele não entendeu e mostra os nomes das colunas (em vez de "sem Pix")."""
    virgula = "\n".join(",".join(parte.replace(",", ".") for parte in ln.split(";")) for ln in ARQUIVO.splitlines())
    assert {x["e2e"] for x in sa.ler_csv(virgula.replace(CABECALHO.replace(";", ","), CABECALHO.replace(";", ",").upper()))} \
        == {E2E, DEVOLVIDO}
    sa.gravar(db, CHAVE, CNPJ, "")
    db.commit()
    dia = date(2026, 12, 20)
    assert _receber(db, stone, dia, "codigo;valor;quem\r\n1;500;FULANO\r\n2;700;SICRANO\r\n") == 0
    info = sa.ler_config(db)["dias"][dia.isoformat()]
    assert info["b"] == 2 and info["cab"] == "codigo;valor;quem" and sa.vazio_de(info) == "nao_entendido"
    lista = {a["dia"]: a for a in sa.arquivos(db, hoje=date(2026, 12, 22))}
    assert lista[dia]["vazio"] == "nao_entendido" and lista[dia]["brutas"] == 2
