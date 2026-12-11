"""Cobranças de pagamento: o código PIX (BR Code), as contas de recebimento, a cobrança de agência, de cliente
final e avulsa, o recebimento, quem vê o quê e a página de quem paga."""
import re
from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models import Usuario
from app.models_mvo import Agencia, Cobranca, Colaborador, ContaPrograma, Emissao, RegistroAcesso
from app.mvo import cobrancas as cb
from app.mvo import pix
from app.mvo.contas import ErroMVO, lancar
from app.mvo.emissoes import criar_emissao
from app.servicos import gerar_hash_senha

CONTA = {"nome": "Stone - Vale", "tipo": "cnpj", "chave": "11.222.333/0001-81", "titular": "Mundial Viagens Ltda",
         "cidade": "Fortaleza", "banco": "Stone · Ag 0001 · Conta 12345-6"}


def _site(login="admin", senha="admin123"):
    site = TestClient(app)
    site.__enter__()
    site.post("/login", data={"login": login, "senha": senha})
    return site


def _usuario(db, nome, papel="emissor"):
    u = Usuario(nome=nome, login=nome.split()[0].lower(), senha_hash=gerar_hash_senha("senha123"), papel=papel)
    db.add(u)
    db.commit()
    return u


def _emissoes(db, edu, vera):
    """Uma agência com três emissões (duas do Edu, uma da Vera) e um cliente final com uma venda do Edu."""
    conta = ContaPrograma(colaborador=Colaborador(nome="Titular Teste"), programa="Smiles")
    db.add(conta)
    db.flush()
    lancar(db, conta, "compra", 900_000, preco_milheiro=17.5)
    viaje = Agencia(nome="Viaje Bem", tipo_negocio="B2B", telefone="(85) 98888-7777")
    db.add(viaje)
    db.commit()
    agora = datetime.now()

    def emitir(loc, quem, venda, taxa=0.0, dias=1, **extra):
        return criar_emissao(db, conta=conta, pontos=10_000, preco_venda=venda, taxa_embarque=taxa, localizador=loc,
                             origem="FOR", destino="GRU", data_emissao=agora - timedelta(days=dias), emissor_id=quem.id,
                             emissor_nome=quem.nome, usuario=quem.nome, passageiros=[("Maria Lima", None)], **extra)

    a1 = emitir("AGE001", edu, 400.0, 38.84, agencia_id=viaje.id)
    a2 = emitir("AGE002", edu, 600.0, agencia_id=viaje.id, dias=3)
    a3 = emitir("AGE003", vera, 1000.0, agencia_id=viaje.id, dias=2)
    c1 = emitir("CLI001", edu, 1500.0, 80.0, cliente_nome="Carla Dias")
    db.commit()
    return viaje, (a1, a2, a3, c1)


# ---------------------------------------------------------------- o código PIX


def test_copia_e_cola_do_pix():
    # o exemplo do manual do Banco Central (BR Code): o código inteiro e o CRC conferem
    oficial = ("00020126580014br.gov.bcb.pix0136123e4567-e12b-12d1-a456-4266554400005204000053039865802BR5913Fulano de Tal"
               "6008BRASILIA62070503***63041D3D")
    assert pix.copia_e_cola("123e4567-e12b-12d1-a456-426655440000", "Fulano de Tal", "BRASILIA") == oficial
    assert pix.crc16(oficial[:-4]) == "1D3D"
    # com valor e número da cobrança; nome e cidade sem acento e no tamanho do padrão
    codigo = pix.copia_e_cola(pix.normalizar_chave("cnpj", "11.222.333/0001-81"), "Mundial Viagens e Turismo de Fortaleza",
                              "São Gonçalo do Amarante", 438.84, "MVO00000012")
    assert "011411222333000181" in codigo and "5406438.84" in codigo and "0511MVO00000012" in codigo
    assert "5925Mundial Viagens e Turismo" in codigo and "6014Sao Goncalo do" in codigo
    assert codigo.endswith(pix.crc16(codigo[:-4])) and re.fullmatch(r"[\x20-\x7e]+", codigo)
    # as chaves, cada uma no seu formato
    assert pix.normalizar_chave("cpf", "529.982.247-25") == "52998224725"
    assert pix.normalizar_chave("telefone", "(85) 99999-8888") == pix.normalizar_chave("telefone", "5585999998888") == "+5585999998888"
    assert pix.normalizar_chave("email", " Financeiro@Mundial.com ") == "financeiro@mundial.com"
    for tipo, ruim in (("cpf", "123"), ("cnpj", "52998224725"), ("telefone", "99999-8888"), ("email", "sem arroba"),
                       ("aleatoria", "abc"), ("", "11222333000181")):
        with pytest.raises(pix.ChaveInvalida):
            pix.normalizar_chave(tipo, ruim)
    assert pix.qr_png(codigo)[:4] == b"\x89PNG"


# ---------------------------------------------------------------- a cobrança pelo site


def test_cobranca_de_agencia_do_link_ao_recebimento(db):
    edu, vera = _usuario(db, "Edu Emissor"), _usuario(db, "Vera Vendas")
    viaje, (a1, a2, a3, c1) = _emissoes(db, edu, vera)
    adm = _site()
    try:
        # sem chave PIX: a lista avisa; só quem configura cadastra a conta de recebimento
        assert "Falta a chave PIX" in adm.get("/cobrancas").text
        r = adm.post("/cobrancas/recebimento", data={**CONTA, "instrucoes": "Mande o comprovante.", "dias": "3"})
        assert "Contas de recebimento salvas: 1." in r.text and "11.222.333/0001-81" in r.text
        assert adm.get("/cobrancas/recebimento/teste.png").content[:4] == b"\x89PNG"
        r = adm.post("/cobrancas/recebimento", data={**CONTA, "tipo": "cpf", "instrucoes": "Mande o comprovante.", "dias": "3"})
        assert "O CPF da chave PIX precisa ter 11 dígitos" in r.text      # chave fora do formato não entra
        adm.post("/cobrancas/recebimento", data={**CONTA, "instrucoes": "Mande o comprovante.", "dias": "3"})
        config = cb.ler_config(db)
        assert [(x.nome, x.chave, x.titular, x.cidade) for x in config["recebedores"]] == [
            ("Stone - Vale", "11222333000181", "Mundial Viagens Ltda", "Fortaleza")] and config["dias"] == 3

        # a cobrança nova da agência traz as emissões dela sem cobrança, todas marcadas, com o total
        tela = adm.get(f"/cobrancas/nova?tipo=agencia&agencia={viaje.id}").text
        assert all(loc in tela for loc in ("AGE001", "AGE002", "AGE003")) and "CLI001" not in tela
        assert tela.count('name="emissao_id"') == 3 and tela.count("checked") >= 3 and "R$ 2.038,84" in tela
        r = adm.post("/cobrancas/nova", data={"tipo": "agencia", "agencia": viaje.id, "emissao_id": [a1.id, a2.id],
                                              "avulso_descricao": ["Taxa de remarcação", ""], "avulso_valor": ["50,00", ""],
                                              "devedor_nome": "Viaje Bem", "devedor_telefone": "(85) 98888-7777",
                                              "vencimento": (date.today() + timedelta(days=3)).isoformat(),
                                              "descricao": "Emissões da semana."})
        assert "criada. Mande o link para Viaje" in r.text
        c = db.query(Cobranca).one()
        assert (c.tipo, c.agencia_id, c.valor, c.status, c.devedor_telefone, c.recebedor) == (
            "agencia", viaje.id, 1088.84, "aberta", "5585988887777", "Stone - Vale")
        assert [(i.emissao_id, i.valor) for i in c.itens] == [(a2.id, 600.0), (a1.id, 438.84), (None, 50.0)]
        assert c.itens[1].descricao == "Passagem FOR → GRU · localizador AGE001 · 1 passageiro"
        assert db.query(RegistroAcesso).filter_by(acao="cobranca_criada").count() == 1

        # a emissão cobrada sai da lista da próxima cobrança e mostra a cobrança dela; a outra continua
        tela = adm.get(f"/cobrancas/nova?tipo=agencia&agencia={viaje.id}").text
        assert "AGE003" in tela and "AGE001" not in tela and "AGE002" not in tela
        assert f'href="/cobrancas/{c.id}"' in adm.get(f"/emissoes/{a1.id}").text
        assert f"/cobrancas/nova?emissao={a3.id}" in adm.get(f"/emissoes/{a3.id}").text
        r = adm.post("/cobrancas/nova", data={"tipo": "agencia", "agencia": viaje.id, "emissao_id": [a1.id],
                                              "devedor_nome": "Viaje Bem"})
        assert r.status_code == 400 and "Já existe cobrança para: AGE001" in r.text

        # a tela da cobrança: link, WhatsApp, QR Code e copia-e-cola com o valor e o número dela
        tela = adm.get(f"/cobrancas/{c.id}").text
        assert f"/cobranca/{c.token}" in tela and "api.whatsapp.com/send?phone=5585988887777" in tela
        codigo = cb.codigo_pix(db, c)
        assert "54071088.84" in codigo and f"MVO{c.id:08d}" in codigo and codigo in tela
        assert adm.get(f"/cobrancas/{c.id}/pix.png").content[:4] == b"\x89PNG"
        assert "Viaje Bem" in adm.get("/cobrancas").text and "R$ 1.088,84" in adm.get("/cobrancas").text

        # boleto e link de cartão: colados pela equipe; link que não é https não entra
        r = adm.post(f"/cobrancas/{c.id}", data={"boleto_linha": "1" * 46, "boleto_link": "", "cartao_link": ""})
        assert "47 ou 48 números" in r.text
        r = adm.post(f"/cobrancas/{c.id}", data={"boleto_linha": "", "boleto_link": "", "cartao_link": "javascript:alert(1)"})
        assert "precisa começar com https://" in r.text
        adm.post(f"/cobrancas/{c.id}", data={"boleto_linha": "23790.12345 60000.123456 78901.234567 8 90120000108884",
                                             "boleto_link": "https://banco.exemplo/boleto/123.pdf",
                                             "cartao_link": "https://pagamento.exemplo/link/abc"})
        db.refresh(c)
        assert (len(c.boleto_linha), c.cartao_link) == (47, "https://pagamento.exemplo/link/abc")

        # a página de quem paga: sem login, com o PIX, o boleto, o cartão e os itens; conta a visita
        fora = TestClient(app)
        r = fora.get(f"/cobranca/{c.token}")
        assert r.status_code == 200 and "R$ 1.088,84" in r.text and "Viaje Bem" in r.text and codigo in r.text
        assert "11.222.333/0001-81" in r.text and "Mundial Viagens Ltda" in r.text and "Mande o comprovante." in r.text
        assert "23790.12345 60000.123456 78901.234567 8 90120000108884" in r.text
        assert 'href="https://pagamento.exemplo/link/abc"' in r.text and "Taxa de remarcação" in r.text
        assert "Maria Lima" not in r.text                                   # nome de passageiro não aparece
        assert "script-src 'self'" in r.headers["content-security-policy"] and r.headers["cache-control"] == "no-store"
        assert "<script>" not in r.text and "onclick" not in r.text         # só o script do próprio MVO, em arquivo
        assert fora.get(f"/cobranca/{c.token}/pix.png").content[:4] == b"\x89PNG"
        assert fora.get("/cobranca/" + "x" * 24).status_code == 404
        interna = fora.get(f"/cobrancas/{c.id}", follow_redirects=False)       # a tela interna pede login
        assert interna.status_code in (303, 307, 401, 403) and "Viaje Bem" not in interna.text
        db.refresh(c)
        assert c.visualizacoes == 1 and c.vista_em is not None

        # o dinheiro caiu: marca como paga; a página confirma e some o PIX
        r = adm.post(f"/cobrancas/{c.id}/paga", data={"pago_em": date.today().isoformat(), "pago_valor": "1.088,84",
                                                      "pago_forma": "PIX", "pago_conta": "Stone - Vale"})
        assert "marcada como paga" in r.text
        db.refresh(c)
        assert (c.status, c.pago_valor, c.pago_forma, c.pago_conta, c.pago_por) == ("paga", 1088.84, "PIX", "Stone - Vale", "Administrador")
        pagina = fora.get(f"/cobranca/{c.token}").text
        assert "Pagamento confirmado" in pagina and "Pague com PIX" not in pagina and codigo not in pagina
        assert fora.get(f"/cobranca/{c.token}/pix.png").status_code == 404
        numeros = cb.resumo(db, db.query(Usuario).filter_by(login="admin").one())
        assert (numeros["abertas"], numeros["recebidas"], numeros["total_recebido"]) == (0, 1, 1088.84)
        assert "Cobrança paga não se cancela" in adm.post(f"/cobrancas/{c.id}/cancelar").text

        # pagamento marcado por engano: volta para em aberto; cancelada, libera as emissões e o link avisa
        adm.post(f"/cobrancas/{c.id}/reabrir")
        adm.post(f"/cobrancas/{c.id}/cancelar")
        db.refresh(c)
        assert c.status == "cancelada" and "foi cancelada" in fora.get(f"/cobranca/{c.token}").text
        assert "AGE001" in adm.get(f"/cobrancas/nova?tipo=agencia&agencia={viaje.id}").text
        # trocar o link desativa o antigo
        adm.post(f"/cobrancas/{c.id}/reabrir")
        antigo = c.token
        adm.post(f"/cobrancas/{c.id}/novo-link")
        db.refresh(c)
        assert c.token != antigo and fora.get(f"/cobranca/{antigo}").status_code == 404
        assert fora.get(f"/cobranca/{c.token}").status_code == 200
    finally:
        adm.__exit__(None, None, None)


def test_cobranca_de_cliente_final_avulsa_e_quem_ve(db):
    edu, vera = _usuario(db, "Edu Emissor"), _usuario(db, "Vera Vendas")
    viaje, (a1, a2, a3, c1) = _emissoes(db, edu, vera)
    adm, do_edu, da_vera = _site(), _site("edu", "senha123"), _site("vera", "senha123")
    try:
        adm.post("/cobrancas/recebimento", data=CONTA)
        # cliente final: o botão Cobrar da emissão já traz a venda marcada e o nome de quem paga
        tela = do_edu.get(f"/cobrancas/nova?emissao={c1.id}").text
        assert "Vendas do cliente sem cobrança" in tela and "CLI001" in tela and 'value="Carla Dias"' in tela
        r = do_edu.post("/cobrancas/nova", data={"tipo": "cliente", "cliente": "Carla Dias", "emissao_id": [c1.id],
                                                 "devedor_nome": "Carla Dias", "devedor_telefone": "85 99999-0000"})
        assert "criada. Mande o link para Carla" in r.text
        venda = db.query(Cobranca).filter_by(tipo="cliente").one()
        assert (venda.valor, venda.criado_por, venda.devedor_telefone) == (1580.0, "Edu Emissor", "5585999990000")
        # emissão de agência não entra na cobrança de cliente final, nem a de outra pessoa na do Edu
        r = do_edu.post("/cobrancas/nova", data={"tipo": "cliente", "cliente": "X", "emissao_id": [a1.id], "devedor_nome": "X"})
        assert r.status_code == 400 and "é de agência" in r.text
        r = do_edu.post("/cobrancas/nova", data={"tipo": "agencia", "agencia": viaje.id, "emissao_id": [a3.id],
                                                 "devedor_nome": "Viaje Bem"})
        assert r.status_code == 400 and "é de outra pessoa" in r.text
        # quem não vê as emissões dos colegas só enxerga, para cobrar, as próprias
        tela = do_edu.get(f"/cobrancas/nova?tipo=agencia&agencia={viaje.id}").text
        assert "AGE001" in tela and "AGE002" in tela and "AGE003" not in tela

        # valor avulso: sem emissão, só descrição e valor
        r = da_vera.post("/cobrancas/nova", data={"tipo": "avulsa", "devedor_nome": "João Pereira",
                                                  "avulso_descricao": ["Sinal do pacote Gramado", "Seguro viagem"],
                                                  "avulso_valor": ["500", "129,90"]})
        assert "criada. Mande o link para João" in r.text
        avulsa = db.query(Cobranca).filter_by(tipo="avulsa").one()
        assert (avulsa.valor, [i.descricao for i in avulsa.itens]) == (629.9, ["Sinal do pacote Gramado", "Seguro viagem"])
        r = da_vera.post("/cobrancas/nova", data={"tipo": "avulsa", "devedor_nome": "João Pereira"})
        assert r.status_code == 400 and "pelo menos uma emissão ou de um valor" in r.text

        # cada um vê as suas cobranças; o Administrador vê todas
        assert "Carla Dias" in do_edu.get("/cobrancas").text and "João Pereira" not in do_edu.get("/cobrancas").text
        assert "João Pereira" in da_vera.get("/cobrancas").text and "Carla Dias" not in da_vera.get("/cobrancas").text
        assert da_vera.get(f"/cobrancas/{venda.id}").status_code == 403
        todas = adm.get("/cobrancas").text
        assert "Carla Dias" in todas and "João Pereira" in todas
        assert "Carla Dias" in adm.get("/cobrancas?q=CLI001").text and "João Pereira" not in adm.get("/cobrancas?q=CLI001").text
        assert "João Pereira" in adm.get(f"/cobrancas?q={avulsa.id}&ver=todas").text
        # boleto e link de cartão são do Gestor e do Administrador; conta de recebimento, só de quem configura
        r = do_edu.post(f"/cobrancas/{venda.id}", data={"boleto_linha": "", "boleto_link": "",
                                                        "cartao_link": "https://pagamento.exemplo/meu"})
        assert "postos pelo Gestor ou pelo Administrador" in r.text
        assert do_edu.get("/cobrancas/recebimento").status_code == 403
        assert do_edu.post("/cobrancas/recebimento", data=CONTA).status_code == 403
        # vencida: aparece em "Vencidas" e a página avisa
        venda.vencimento = date.today() - timedelta(days=2)
        db.commit()
        assert "Carla Dias" in adm.get("/cobrancas?ver=vencidas").text and "há 2 dias" in adm.get("/cobrancas?ver=vencidas").text
        assert "Vencida em" in TestClient(app).get(f"/cobranca/{venda.token}").text
        # o menu do Manager tem o item; o atendente (sem emissões) não entra
        assert 'href="/cobrancas"' in do_edu.get("/manager").text
    finally:
        for s in (adm, do_edu, da_vera):
            s.__exit__(None, None, None)


def test_regras_da_cobranca(db):
    edu = _usuario(db, "Edu Emissor")
    with pytest.raises(ErroMVO, match="Informe de quem"):
        cb.criar(db, edu, tipo="avulsa", devedor_nome=" ", avulsos=[("x", 10.0)])
    with pytest.raises(ErroMVO, match="pelo menos uma emissão"):
        cb.criar(db, edu, tipo="avulsa", devedor_nome="Ana", avulsos=[("x", 0.0)])
    c = cb.criar(db, edu, tipo="avulsa", devedor_nome="Ana  Souza", avulsos=[("Sinal", 100.0)], devedor_telefone="123")
    db.commit()
    assert (c.devedor_nome, c.devedor_telefone, c.valor, c.numero, c.recebedor) == ("Ana Souza", None, 100.0, f"{c.id:05d}", None)
    assert cb.codigo_pix(db, c) is None                       # sem conta de recebimento não há PIX
    assert (c.vencida, c.situacao) == (False, "Em aberto")
    with pytest.raises(ErroMVO, match="futuro"):
        cb.marcar_paga(db, c, edu, quando=date.today() + timedelta(days=1))
    cb.marcar_paga(db, c, edu, forma="Boleto")
    assert (c.status, c.pago_valor, c.pago_forma) == ("paga", 100.0, "Boleto")
    cb.reabrir(db, c)
    assert (c.status, c.pago_em, c.pago_valor) == ("aberta", None, None)
    assert cb.telefone_whatsapp("(85) 99999-8888") == "5585999998888" and cb.telefone_whatsapp("999") == ""
    assert cb.ler_link("") is None and cb.ler_linha_digitavel("") is None
    assert cb.linha_escrita("2" * 48) == "2" * 48
    mensagem = cb.mensagem_whatsapp(c, "https://site/cobranca/abc", "Mundial Viagens")
    assert "Olá, Ana!" in mensagem and "R$ 100,00" in mensagem and mensagem.endswith("https://site/cobranca/abc")
