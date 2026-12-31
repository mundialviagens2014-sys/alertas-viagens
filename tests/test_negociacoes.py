"""Negociação de milhas (13/12): origem, andamento, triagem que trava a conclusão, entrada no estoque com o custo
real, prazos em dias úteis, motivos de não fechamento, conversão e a leitura do print da Oktoplus."""
from datetime import date, datetime

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models import Usuario
from app.models_mvo import Colaborador, ContaPrograma, Lancamento, NegociacaoMilhas
from app.mvo import negociacoes as ng
from app.mvo.dias_uteis import dia_util, proximo_dia_util, somar_dias_corridos, somar_dias_uteis
from app.servicos import gerar_hash_senha

CPF = "529.982.247-25"


@pytest.fixture
def admin(db):
    site = TestClient(app)
    site.__enter__()
    assert site.post("/login", data={"login": "admin", "senha": "admin123"}).status_code == 200
    yield site
    site.__exit__(None, None, None)


def test_dias_uteis_e_feriados():
    assert not dia_util(date(2026, 12, 25)) and not dia_util(date(2026, 4, 3))   # Natal e Sexta-feira Santa
    assert dia_util(date(2026, 2, 17)) and dia_util(date(2026, 6, 4))            # Carnaval e Corpus Christi: só os nacionais
    assert proximo_dia_util(date(2026, 12, 25)) == date(2026, 12, 28)          # Natal na sexta: vai para segunda
    assert somar_dias_uteis(date(2026, 12, 18), 5) == date(2026, 12, 28)       # pula o fim de semana e o Natal
    assert somar_dias_corridos(date(2026, 12, 2), 30) == date(2027, 1, 4)      # 01/01 é feriado, depois fim de semana
    assert somar_dias_corridos(date(2026, 12, 13), 30) == date(2027, 1, 12)


BASE = {"origem": "oktoplus", "numero_op": "8400782101697", "programa": "Smiles", "pontos": "100", "valor": "1.340,00",
        "modalidade": "antecipado", "vendedor_nome": "ana souza", "vendedor_cpf": CPF, "vendedor_telefone": "(85) 99999-0000",
        "chave_pix": "ana@exemplo.com"}
TRIAGEM = {"comissao_pct": "99", "consulta_nome": "limpo", "consulta_custo": "5,00", "cpfs_usados": "3",
           "pontuacao_confere": "1", "sem_bloqueio": "1", "teste_emissao": "sem_facial"}


def test_triagem_trava_e_a_conclusao_da_entrada_no_estoque(db, admin):
    r = admin.post("/negociacoes/nova", data=BASE)
    n = db.query(NegociacaoMilhas).one()
    assert n.status == "andamento" and n.pontos == 100_000 and n.valor == 1340 and "Falta para concluir" in r.text
    for trecho in ("Comissão da Oktoplus", "Consulta de nome", "CPFs já utilizados", "Teste de emissão na Smiles"):
        assert trecho in r.text
    assert "Contrato enviado ao vendedor (fora" not in r.text   # na Oktoplus o vendedor já aceitou os termos

    # sem a triagem não conclui e nada entra no estoque
    r = admin.post(f"/negociacoes/{n.id}", data={**BASE, "acao": "concluir"})
    db.refresh(n)
    assert n.status == "andamento" and "Falta para concluir" in r.text and db.query(Lancamento).count() == 0

    r = admin.post(f"/negociacoes/{n.id}", data={**BASE, **TRIAGEM, "acao": "concluir"})
    db.refresh(n)
    assert n.status == "concluida" and n.comissao_pct == 6 and n.comissao == 80.4 and n.custo_total == 1425.4 and n.milheiro == 13.4 and n.milheiro_real == 14.25
    assert n.vencimento == somar_dias_uteis(date.today(), 5)
    col = db.query(Colaborador).one()
    conta = db.query(ContaPrograma).one()
    lanc = db.query(Lancamento).one()
    assert col.nome == "ANA SOUZA" and col.cpf == "52998224725" and col.pix == "ana@exemplo.com"
    assert conta.programa == "Smiles" and conta.saldo == 100_000 and round(conta.custo_total, 2) == 1425.4
    assert lanc.tipo == "compra" and lanc.pontos == 100_000 and lanc.valor == 1425.4 and "Negociação de milhas" in lanc.observacao
    assert "entraram no estoque" in r.text and f"/contas/{conta.id}" in r.text

    # concluída: o que mexe no estoque fica travado; não vira "não fechada" nem se exclui
    admin.post(f"/negociacoes/{n.id}", data={"acao": "salvar", "pontos": "999", "valor": "1", "chave_pix": "nova@chave.com"})
    admin.post(f"/negociacoes/{n.id}", data={"acao": "nao_fechar", "motivo": "token", "chave_pix": "nova@chave.com"})
    admin.post(f"/negociacoes/{n.id}/excluir")
    db.refresh(n)
    assert n.pontos == 100_000 and n.valor == 1340 and n.chave_pix == "nova@chave.com" and n.status == "concluida"
    assert n.numero_op == "8400782101697"

    # a mesma operação não entra duas vezes
    assert "já está registrada" in admin.post("/negociacoes/nova", data=BASE).text
    assert db.query(NegociacaoMilhas).count() == 1


def test_prazos_por_modalidade_e_regras_por_origem(db, admin):
    # WhatsApp, 30 dias: sem consulta de nome e sem comissão, mas com contrato enviado; LATAM não pede teste de emissão
    dados = {**BASE, "origem": "whatsapp", "numero_op": "", "programa": "LATAM Pass", "modalidade": "uso_30",
             "cpfs_usados": "0", "pontuacao_confere": "1", "sem_bloqueio": "1"}
    admin.post("/negociacoes/nova", data=dados)
    n = db.query(NegociacaoMilhas).one()
    assert ng.pendencias(n) == ["Contrato enviado ao vendedor (fora da Oktoplus)"]
    admin.post(f"/negociacoes/{n.id}", data={**dados, "contrato_enviado": "1", "acao": "concluir"})
    db.refresh(n)
    assert n.status == "concluida" and n.vencimento == somar_dias_corridos(date.today(), 30) and n.custo_total == 1340

    curto = NegociacaoMilhas(origem="oktoplus", modalidade="uso_curto", programa="LATAM Pass", pontos=50_000, valor=1100,
                             comissao=0, consulta_nome="restricao", consulta_custo=0, cpfs_usados=1, pontuacao_confere=True,
                             sem_bloqueio=True, vendedor_nome="Bia Lima", vendedor_cpf="11144477735")
    db.add(curto)
    db.flush()
    assert ng.pendencias(curto) == [] and "restrição" in ng.alertas(curto)[0]
    # nome com restrição não pode ser antecipado: só após utilização
    curto.modalidade = "antecipado"
    assert any("não pode ser antecipado" in f for f in ng.pendencias(curto))
    with pytest.raises(Exception, match="não pode ser antecipado"):
        ng.concluir(db, curto, "teste")
    curto.modalidade = "uso_curto"
    ng.concluir(db, curto, "teste")
    assert curto.vencimento is None and curto.status == "concluida"   # paga a cada uso: sem data fixa


def test_conta_que_pede_facial_avisa_quem_emite(db, admin):
    admin.post("/negociacoes/nova", data=BASE)
    n = db.query(NegociacaoMilhas).one()
    admin.post(f"/negociacoes/{n.id}", data={**BASE, **TRIAGEM, "teste_emissao": "pede_facial", "acao": "concluir"})
    conta = db.query(ContaPrograma).one()
    assert conta.pede_facial is True
    assert "pede facial" in admin.get("/disponibilidade").text
    form = admin.get("/emissoes/nova").text + admin.get("/emissoes/nova/contas").text   # as contas chegam depois
    assert 'data-facial="1"' in form and "PEDE FACIAL" in form and 'id="alerta-facial"' in form
    assert "pede facial" in admin.get(f"/contas/{conta.id}").text
    # o titular resolveu a facial: desmarca na conta
    admin.post(f"/contas/{conta.id}/editar", data={"ativa": "true"})
    db.refresh(conta)
    assert conta.pede_facial is False and 'data-facial="1"' not in admin.get("/emissoes/nova/contas").text


def test_print_preenche_a_ficha(db, admin, monkeypatch):
    lido = {"numero_op": "8400-782101697", "companhia": "GOL", "pontos": 868000, "tipo": "após utilização",
            "valor_a_pagar": 11631.2, "vendedor_nome": "Ana  Souza Lima", "vendedor_cpf": "52998224725",
            "vendedor_telefone": "(85) 99999-0000"}
    assert ng.interpretar_ficha(lido, ["Smiles", "LATAM Pass"]) == {
        "numero_op": "8400782101697", "programa": "Smiles", "pontos": 868000, "valor": "11.631,20", "modalidade": "uso_curto",
        "vendedor_nome": "Ana Souza Lima", "vendedor_cpf": "529.982.247-25", "vendedor_telefone": "85999990000"}
    assert ng.interpretar_ficha({"programa": "latam pass", "vendedor_cpf": "123"}, ["Smiles", "LATAM Pass"]) == {"programa": "LATAM Pass"}

    from io import BytesIO

    from PIL import Image

    from app import ia
    monkeypatch.setattr(ia, "configurada", lambda: True)
    monkeypatch.setattr(ia, "cota_disponivel", lambda db: True)
    monkeypatch.setattr(ia, "registrar_uso", lambda db: None)
    monkeypatch.setattr(ia, "gerar_json", lambda *a, **k: lido)
    png = BytesIO()
    Image.new("RGB", (40, 20), "white").save(png, "PNG")
    r = admin.post("/negociacoes/ler-ficha", files={"imagens": ("print.png", png.getvalue(), "image/png")})
    assert r.status_code == 200 and r.json()["campos"]["vendedor_cpf"] == "529.982.247-25"
    assert admin.post("/negociacoes/ler-ficha", data={}).status_code == 400
    assert db.query(NegociacaoMilhas).count() == 0   # ler não grava nada
    assert "Preencher pelo print" in admin.get("/negociacoes/nova").text


def test_nao_fechada_pede_motivo_e_entra_na_conversao(db, admin):
    admin.post("/negociacoes/nova", data={**BASE, "numero_op": "1"})
    admin.post("/negociacoes/nova", data={**BASE, "numero_op": "2", "pontos": "40"})
    a, b = db.query(NegociacaoMilhas).order_by(NegociacaoMilhas.id).all()
    assert "Escolha o motivo" in admin.post(f"/negociacoes/{b.id}", data={**BASE, "numero_op": "2", "pontos": "40", "acao": "nao_fechar"}).text
    assert "Descreva o motivo" in admin.post(f"/negociacoes/{b.id}", data={**BASE, "numero_op": "2", "pontos": "40", "acao": "nao_fechar", "motivo": "desistiu_outro"}).text
    admin.post(f"/negociacoes/{b.id}", data={**BASE, "numero_op": "2", "pontos": "40", "acao": "nao_fechar", "motivo": "facial"})
    admin.post(f"/negociacoes/{a.id}", data={**BASE, **TRIAGEM, "numero_op": "1", "acao": "concluir"})
    db.expire_all()
    assert b.status == "nao_fechada" and b.motivo == "facial"
    numeros = ng.conversao(db)
    assert numeros["taxa"] == 50 and numeros["nao_fechada"]["pontos"] == 40_000 and numeros["concluida"]["pontos"] == 100_000
    lista = admin.get("/negociacoes").text
    assert "Não quis enviar a facial" in lista and "50%" in lista
    admin.post(f"/negociacoes/{b.id}", data={**BASE, "numero_op": "2", "pontos": "40", "acao": "reabrir"})
    db.expire_all()
    assert b.status == "andamento" and b.motivo is None
    # negociação não se apaga mais (31/12/2026), nem a que não foi concluída
    assert "Negociação não se exclui" in admin.post(f"/negociacoes/{b.id}/excluir").text
    db.expire_all()
    assert db.get(type(b), b.id) is not None
    assert f"/negociacoes/{b.id}/excluir" not in admin.get(f"/negociacoes/{b.id}").text


def test_print_da_oktoplus_vira_lista_de_contatos(db, admin, monkeypatch):
    lido = {"negociacoes": [
        {"numero_op": "8400782101697", "data": "13/12/2026", "hora": "10:27:10", "companhia": "GOL", "pontos": 868000,
         "tipo": "apos_utilizacao", "valor_negociado": 11631.2, "valor_a_pagar": 11631.2},
        {"numero_op": "14287792312391", "data": "11/12/2026", "hora": "21:49", "companhia": "GOL", "pontos": 35000,
         "tipo": "antecipado", "valor_a_pagar": 447.65},
        {"numero_op": "1932291144644", "data": "11/12/2026", "hora": "20:58", "companhia": "LATAM", "pontos": 150000,
         "tipo": "apos_utilizacao", "valor_a_pagar": 3360},
        {"numero_op": "", "pontos": 10},
    ]}
    linhas = ng.interpretar_print(lido)
    assert [l["programa"] for l in linhas] == ["Smiles", "Smiles", "LATAM Pass"]
    assert linhas[0]["data"] == datetime(2026, 12, 13, 10, 27) and linhas[0]["modalidade"] == "uso_curto"
    assert linhas[1]["modalidade"] == "antecipado" and linhas[1]["valor"] == 447.65

    from app import ia
    monkeypatch.setattr(ia, "configurada", lambda: True)
    monkeypatch.setattr(ia, "cota_disponivel", lambda db: True)
    monkeypatch.setattr(ia, "registrar_uso", lambda db: None)
    monkeypatch.setattr(ia, "gerar_json", lambda *a, **k: lido)
    db.add(NegociacaoMilhas(origem="oktoplus", numero_op="1932291144644", status="andamento"))
    db.commit()
    from io import BytesIO

    from PIL import Image
    png = BytesIO()
    Image.new("RGB", (40, 20), "white").save(png, "PNG")
    r = admin.post("/negociacoes/print", files={"imagens": ("print.png", png.getvalue(), "image/png")})
    assert r.status_code == 200 and "8400782101697" in r.text and "já registrada" in r.text and 'value="868"' in r.text

    form = {"total": "3"}
    for i, l in enumerate(linhas):
        form.update({f"usar_{i}": "1", f"numero_op_{i}": l["numero_op"], f"data_{i}": l["data"].strftime("%Y-%m-%dT%H:%M"),
                     f"programa_{i}": l["programa"], f"pontos_{i}": str(l["pontos"] // 1000), f"valor_{i}": f"{l['valor']:.2f}".replace(".", ","),
                     f"modalidade_{i}": "uso_30" if i == 0 else l["modalidade"]})
    r = admin.post("/negociacoes/print/confirmar", data=form)
    assert "2 negociação(ões) na lista de contatos pendentes" in r.text and "1 ficaram de fora" in r.text
    novas = db.query(NegociacaoMilhas).filter_by(status="aguardando").order_by(NegociacaoMilhas.pontos.desc()).all()
    assert [(n.pontos, n.valor, n.modalidade, n.programa) for n in novas] == [
        (868_000, 11631.2, "uso_30", "Smiles"), (35_000, 447.65, "antecipado", "Smiles")]
    assert novas[0].data_negociacao == datetime(2026, 12, 13, 10, 27)

    # "Iniciei o contato" tira da espera
    admin.post(f"/negociacoes/{novas[0].id}", data={"acao": "contato", "origem": "oktoplus", "numero_op": novas[0].numero_op,
                                                    "programa": "Smiles", "pontos": "868", "valor": "11.631,20", "modalidade": "uso_30"})
    db.expire_all()
    assert novas[0].status == "andamento" and novas[0].contato_em and novas[0].pontos == 868_000


def test_so_quem_opera_e_ve_custos_abre(db):
    db.add(Usuario(nome="Emissor", login="emissor1", senha_hash=gerar_hash_senha("senha123"), papel="emissor"))
    db.commit()
    with TestClient(app) as site:
        site.post("/login", data={"login": "emissor1", "senha": "senha123"})
        assert site.get("/negociacoes").status_code == 403
        assert "Negociação Milhas" not in site.get("/manager").text


def test_comissao_da_oktoplus_sai_da_tabela(db, admin):
    """Regra do dono (15/12): na Oktoplus a % vem da quantidade de milhas, para qualquer programa, e não é digitada;
    nas outras origens não há comissão; a negociação concluída fica com a % que tinha."""
    assert [ng.comissao_oktoplus_pct(p) for p in (1, 20_000, 20_001, 21_000, 50_000, 50_001, 100_000, 100_001, 900_000)] == [
        5.0, 5.0, 5.5, 5.5, 5.5, 6.0, 6.0, 6.6, 6.6]
    assert ng.comissao_oktoplus_pct(None) is None and ng.comissao_oktoplus_pct(0) is None
    r = admin.post("/negociacoes/nova", data={**BASE, "pontos": "20", "valor": "300,00", "programa": "LATAM Pass", "comissao_pct": "1"})
    n = db.query(NegociacaoMilhas).one()
    assert (n.pontos, n.comissao_pct, n.comissao) == (20_000, 5.0, 15.0)
    assert 'name="comissao_pct"' not in r.text and "data-comissao-oktoplus" in r.text and "<b data-comissao-pct>5%</b>" in r.text
    assert "Comissão da Oktoplus, em %" not in r.text   # não é mais pendência: entra sozinha
    for pontos, valor, pct, comissao in (("20.001", "300,00", 5.5, 16.5), ("50", "700,00", 5.5, 38.5), ("51", "700,00", 6.0, 42.0),
                                         ("150", "2.000,00", 6.6, 132.0)):
        admin.post(f"/negociacoes/{n.id}", data={**BASE, "pontos": pontos, "valor": valor, "acao": "salvar"})
        db.refresh(n)
        assert (n.comissao_pct, n.comissao) == (pct, comissao), pontos
    # outra origem: sem comissão; voltando para a Oktoplus, a tabela de novo
    admin.post(f"/negociacoes/{n.id}", data={**BASE, "origem": "whatsapp", "pontos": "150", "valor": "2.000,00", "acao": "salvar"})
    db.refresh(n)
    assert n.comissao_pct is None and n.comissao is None
    admin.post(f"/negociacoes/{n.id}", data={**BASE, "pontos": "150", "valor": "2.000,00", "acao": "salvar"})
    db.refresh(n)
    assert (n.comissao_pct, n.comissao) == (6.6, 132.0)
    # concluída com outra % (lançada antes da tabela): não muda ao salvar
    n.status, n.comissao_pct, n.comissao = "concluida", 4.0, 80.0
    db.commit()
    admin.post(f"/negociacoes/{n.id}", data={**BASE, "pontos": "150", "valor": "2.000,00", "acao": "salvar"})
    db.refresh(n)
    assert (n.comissao_pct, n.comissao) == (4.0, 80.0)
