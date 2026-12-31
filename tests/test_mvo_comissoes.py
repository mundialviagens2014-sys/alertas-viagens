"""Emissor e vendedores de cada emissão, comissões do mês, clientes no Manager e página inicial do Manager."""
import io
from datetime import date, datetime

from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app.main import app
from app.models import Cliente, Usuario
from app.models_mvo import Colaborador, ContaPrograma, Emissao
from app.mvo.comissoes import comissoes_do_mes, ler_mes, mes_vizinho
from app.mvo.contas import lancar
from app.mvo.emissoes import criar_emissao
from app.mvo.migracoes import preparar_mvo
from app.servicos import gerar_hash_senha


def _usuario(db, nome, papel="emissor", **extra):
    u = Usuario(nome=nome, login=nome.split()[0].lower(), senha_hash=gerar_hash_senha("senha123"), papel=papel, **extra)
    db.add(u)
    db.commit()
    return u


def _conta(db, saldo=100_000, custo=20.0):
    conta = ContaPrograma(colaborador=Colaborador(nome="Ana Souza", cpf="52998224725"), programa="Smiles")
    db.add(conta)
    db.flush()
    lancar(db, conta, "compra", saldo, preco_milheiro=custo, data_efetivacao=date(2026, 1, 2))
    db.commit()
    return conta


def _site(login, senha="senha123"):
    site = TestClient(app)
    site.__enter__()
    site.post("/login", data={"login": login, "senha": senha})
    return site


def test_mes_e_vizinhos():
    assert ler_mes("2026-10") == (2026, 10)
    assert ler_mes("bobagem", hoje=datetime(2026, 3, 5).date()) == (2026, 3)
    assert mes_vizinho(2026, 1, -1) == "2025-12" and mes_vizinho(2026, 12, 1) == "2027-01"


def test_comissao_do_mes_sem_vendedor_marcado_vale_quem_emitiu(db):
    rafa = _usuario(db, "Rafael Emissor", comissao_pct=10, comissao_base="lucro")
    julia = _usuario(db, "Julia Vendas", comissao_pct=2, comissao_base="venda")
    conta = _conta(db)
    out = datetime(2026, 10, 10, 12)

    def emitir(emissor, pontos, venda, quando=out, **extra):
        return criar_emissao(db, conta=conta, pontos=pontos, preco_venda=venda, data_emissao=quando, forcar=True,
                             emissor_id=emissor.id, emissor_nome=emissor.nome, usuario="Administrador", **extra)

    emitir(rafa, 10_000, 500)                       # custo 200, lucro 300
    emitir(rafa, 5_000, 300, taxa_cartao=10)        # custo 100 + 10, lucro 190
    emitir(julia, 20_000, 1000)                     # custo 400, lucro 600
    cancelada = emitir(julia, 1_000, 900)
    cancelada.status = "cancelada"
    emitir(julia, 1_000, 999, quando=datetime(2026, 9, 30, 23, 59))  # outro mês
    db.commit()

    linhas = {l.vendedor_nome: l for l in comissoes_do_mes(db, 2026, 10)}
    assert set(linhas) == {"Rafael Emissor", "Julia Vendas"}
    r, j = linhas["Rafael Emissor"], linhas["Julia Vendas"]
    assert (r.quantidade, r.vendido, r.lucro, r.comissao) == (2, 800.0, 490.0, 49.0)  # 10% do lucro
    assert (j.quantidade, j.vendido, j.lucro, j.comissao) == (1, 1000.0, 600.0, 20.0)  # 2% da venda

    adm = _site("admin", "admin123")
    try:
        tela = adm.get("/comissoes?mes=2026-10")
        assert tela.status_code == 200 and "outubro de 2026" in tela.text and "R$ 49,00" in tela.text
        # muda o percentual do Rafael para 15% sobre a venda
        r2 = adm.post("/comissoes/percentuais", data={"mes": "2026-10", f"pct_{rafa.id}": "15",
                                                      f"base_{rafa.id}": "venda", f"pct_{julia.id}": "2",
                                                      f"base_{julia.id}": "venda"})
        assert "Percentuais de comissão salvos" in r2.text and "R$ 120,00" in r2.text  # 15% de 800
        planilha = adm.get("/comissoes/2026-10.xlsx")
        assert planilha.status_code == 200
        wb = load_workbook(io.BytesIO(planilha.content))
        assert wb.sheetnames == ["Comissões", "Emissões"] and wb["Emissões"].max_row == 4  # cabeçalho + 3 emissões
        import zipfile

        em_csv = adm.get("/comissoes/2026-10.zip")
        assert em_csv.status_code == 200 and "/comissoes/2026-10.zip" in tela.text
        pacote = zipfile.ZipFile(io.BytesIO(em_csv.content))
        assert pacote.namelist() == ["comissoes.csv", "emissoes.csv"]
        emissoes = pacote.read("emissoes.csv").decode("utf-8-sig").splitlines()
        assert len(emissoes) == 4 and emissoes[0].startswith("Data;Vendedor;Localizador")
        resumo = pacote.read("comissoes.csv").decode("utf-8-sig")
        assert "120,00" in resumo  # vírgula nos decimais
        # lista de emissões filtrada pelo mês e pelo emissor, e pelo vendedor (sem vendedor marcado = quem emitiu)
        lista = adm.get(f"/emissoes?mes=2026-10&emissor={julia.id}&ver=ativas")
        assert "Julia Vendas" in lista.text and lista.text.count('class="codigo"') == 1
        com_cancelada = adm.get(f"/emissoes?mes=2026-10&emissor={julia.id}").text    # a cancelada não sai da lista
        assert com_cancelada.count('class="codigo"') == 2 and com_cancelada.count("em-cancelada") == 1
        assert "Comissões por vendedor" in tela.text and f"vendedor={rafa.id}" in tela.text
        lista = adm.get(f"/emissoes?mes=2026-10&vendedor={rafa.id}")
        assert lista.text.count('class="codigo"') == 2
    finally:
        adm.__exit__(None, None, None)

    emissor = _site("rafael")
    try:
        # quem não é Administrador vê a própria página: as emissões dele, nada da equipe
        tela = emissor.get("/comissoes?mes=2026-10")
        assert tela.status_code == 200 and "Minhas comissões" in tela.text
        assert "Julia Vendas" not in tela.text and "Comissões por vendedor" not in tela.text
        assert tela.text.count('class="codigo"') == 2
        # ele não vê custos (nem o lucro das vendas dele); a comissão dele, que agora é 15% da venda, ele vê
        # (sem o número de versão dos arquivos da página, "?v=…", que muda a cada publicação e pode conter "490")
        import re

        sem_versao = re.sub(r"\?v=\w+", "", tela.text)
        assert "490" not in sem_versao and "Lucro (sua parte)" not in tela.text
        assert "R$ 120,00" in tela.text and "15% sobre a venda" in tela.text
        # planilhas, percentuais e metas são só do Administrador
        assert emissor.get("/comissoes/2026-10.xlsx").status_code == 403
        assert emissor.get("/comissoes/2026-10.zip").status_code == 403
        assert emissor.post("/comissoes/percentuais", data={f"pct_{rafa.id}": "90"}).status_code == 403
        assert emissor.post("/comissoes/metas", data={f"meta_{rafa.id}": "1"}).status_code == 403
        db.refresh(rafa)
        assert (rafa.comissao_pct, rafa.meta_valor) == (15, None)
    finally:
        emissor.__exit__(None, None, None)


def test_comissao_por_passagem_e_sobre_o_valor_total(db):
    """Quem vende para agência ganha um valor fixo por passagem; quem vende ao cliente final, % do valor todo."""
    from app.mvo.comissoes import descrever_regra
    agencias = _usuario(db, "Bruno Agencias", comissao_pct=30, comissao_base="passagem")
    final = _usuario(db, "Carla Final", comissao_pct=5, comissao_base="total")
    conta = _conta(db)
    out = datetime(2026, 10, 10, 12)
    for emissor, pax, venda, taxa in ((agencias, 2, 1000, 100), (agencias, 1, 500, 50), (final, 1, 2000, 200)):
        criar_emissao(db, conta=conta, pontos=1_000, preco_venda=venda, taxa_embarque=taxa, data_emissao=out, forcar=True,
                      emissor_id=emissor.id, emissor_nome=emissor.nome, usuario="Administrador",
                      passageiros=[(f"Passageiro {i}", None) for i in range(pax)])
    db.commit()
    linhas = {l.vendedor_nome: l for l in comissoes_do_mes(db, 2026, 10)}
    b, c = linhas["Bruno Agencias"], linhas["Carla Final"]
    assert (b.passageiros, b.comissao, b.regra) == (3, 90.0, "R$ 30,00 por passagem")   # 3 passagens × R$ 30
    assert (c.total, c.comissao, c.regra) == (2200.0, 110.0, "5% sobre o valor total")   # 5% de passagem + taxas
    assert descrever_regra(None, "lucro") == ""

    adm = _site("admin", "admin123")
    try:
        tela = adm.get("/comissoes?mes=2026-10").text
        assert "R$ por passagem vendida" in tela and "% do valor total (com taxas)" in tela
        adm.post("/comissoes/percentuais", data={"mes": "2026-10", f"pct_{agencias.id}": "25", f"base_{agencias.id}": "passagem",
                                                 f"pct_{final.id}": "5", f"base_{final.id}": "total"})
        db.expire_all()
        assert (db.get(Usuario, agencias.id).comissao_pct, db.get(Usuario, agencias.id).comissao_base) == (25, "passagem")
    finally:
        adm.__exit__(None, None, None)


def test_formulario_grava_quem_emitiu_e_pagamento(db):
    julia = _usuario(db, "Julia Vendas")
    conta = _conta(db)
    adm = _site("admin", "admin123")
    try:
        tela = adm.get(f"/emissoes/nova?conta={conta.id}")
        assert "1. Quem emitiu" in tela.text and "Julia Vendas" in tela.text
        r = adm.post("/emissoes/nova", data={
            "forma": "programa_proprio", "conta_id": conta.id, "pontos": "10.000", "preco_venda": "500",
            "localizador": "ZZT123", "emissor_id": julia.id, "metodo_pagamento": "PIX", "conta_recebedora": "Stone",
            "taxa_cartao": "12,50", "conexoes": "1", "passageiro_nome": "Maria", "passageiro_cpf": "",
        })
        assert "Emissão registrada" in r.text and "emitida por <b>Julia Vendas</b>" in r.text
        e = db.query(Emissao).one()
        db.refresh(e)
        assert (e.emissor_id, e.emissor_nome, e.metodo_pagamento, e.taxa_cartao, e.conexoes) == (julia.id, "Julia Vendas", "PIX", 12.5, 1)
        assert e.lucro == 500 - 200 - 12.5
        # troca o emissor depois
        adm.post(f"/emissoes/{e.id}", data={"emissor_id": str(db.query(Usuario).filter_by(login="admin").one().id),
                                            "metodo_pagamento": "Boleto", "localizador": "ZZT123"})
        db.refresh(e)
        assert (e.emissor_nome, e.metodo_pagamento, e.taxa_cartao) == ("Administrador", "Boleto", 12.5)
    finally:
        adm.__exit__(None, None, None)


def test_emissoes_antigas_ganham_emissor(db):
    rafa = _usuario(db, "Rafael Emissor")
    conta = _conta(db)
    e = criar_emissao(db, conta=conta, pontos=1000, usuario="Rafael Emissor", forcar=True)
    e.emissor_id = e.emissor_nome = None
    db.commit()
    preparar_mvo(db)
    db.refresh(e)
    assert (e.emissor_id, e.emissor_nome) == (rafa.id, "Rafael Emissor")


def test_clientes_no_manager_e_inicio(db):
    conta = _conta(db)
    adm = _site("admin", "admin123")
    try:
        r = adm.post("/manager/clientes/novo", data={"nome": "MARIA OLIVEIRA", "telefone": "(85) 99999-0000",
                                                     "documento": "529.982.247-25", "data_nascimento": "1990-05-02",
                                                     "classificacao": "VIP"})
        assert "Cliente Maria Oliveira cadastrado" in r.text
        cliente = db.query(Cliente).one()
        assert (cliente.documento, str(cliente.data_nascimento), cliente.classificacao) == ("52998224725", "1990-05-02", "VIP")
        assert "já é de Maria Oliveira" in adm.post("/manager/clientes/novo", data={"nome": "Outra", "telefone": "85999990000"}).text

        tela = adm.get(f"/emissoes/nova?cliente={cliente.id}")
        assert 'value="Maria Oliveira"' in tela.text
        criar_emissao(db, conta=conta, pontos=10_000, preco_venda=700, cliente_id=cliente.id, cliente_nome=cliente.nome,
                      localizador="CLI001", usuario="Administrador", passageiros=[("Maria Oliveira", "52998224725")])
        db.commit()
        ficha = adm.get(f"/manager/clientes/{cliente.id}")
        assert "CLI001" in ficha.text and "Quem já viajou" in ficha.text and "R$ 700" in ficha.text
        lista = adm.get("/manager/clientes?ordem=vendido&ver=compraram")
        assert "Maria Oliveira" in lista.text
        inicio = adm.get("/manager")
        assert inicio.status_code == 200 and "Smiles" in inicio.text and "90.000 pts" in inicio.text
        assert 'href="/manager/clientes"' in inicio.text  # menu do Manager com a área de clientes
    finally:
        adm.__exit__(None, None, None)


def test_uma_pessoa_emite_e_outra_vende(db):
    julia, caio = _usuario(db, "Julia Vendas"), _usuario(db, "Caio Emissor")
    conta = _conta(db)
    adm = _site("admin", "admin123")
    try:
        assert 'name="vendedor_id"' in adm.get(f"/emissoes/nova?conta={conta.id}").text
        r = adm.post("/emissoes/nova", data={
            "forma": "programa_proprio", "conta_id": conta.id, "pontos": "10.000", "preco_venda": "500",
            "localizador": "ZZV123", "emissor_id": caio.id, "vendedor_id": julia.id,
            "passageiro_nome": "Maria", "passageiro_cpf": "",
        })
        assert "emitida por <b>Caio Emissor</b>" in r.text and "vendida por <b>Julia Vendas</b>" in r.text
        e = db.query(Emissao).one()
        db.refresh(e)
        assert (e.emissor_nome, e.vendedor_id, e.vendedor_nome, e.vendeu, e.outro_vendedor) == (
            "Caio Emissor", julia.id, "Julia Vendas", "Julia Vendas", True)
        assert "vendeu: Julia Vendas" in adm.get("/emissoes").text
        # a comissão é de quem vendeu, não de quem emitiu
        linhas = comissoes_do_mes(db, e.data_emissao.year, e.data_emissao.month)
        assert [l.vendedor_nome for l in linhas] == ["Julia Vendas"]
        assert adm.get(f"/emissoes?vendedor={julia.id}").text.count('class="codigo"') == 1
        assert adm.get(f"/emissoes?vendedor={caio.id}").text.count('class="codigo"') == 0
        assert adm.get(f"/emissoes?emissor={caio.id}").text.count('class="codigo"') == 1
        # vendedor igual ao emissor = campo vazio
        adm.post(f"/emissoes/{e.id}", data={"emissor_id": str(caio.id), "vendedor_id": str(caio.id), "localizador": "ZZV123"})
        db.refresh(e)
        assert (e.vendedor_id, e.vendedor_nome, e.vendeu, e.outro_vendedor) == (None, None, "Caio Emissor", False)
        # mais de uma pessoa vendeu
        adm.post(f"/emissoes/{e.id}", data={"emissor_id": str(caio.id), "vendedores_form": "1",
                                            "vendedor_id": [str(julia.id), str(caio.id)], "localizador": "ZZV123"})
        db.refresh(e)
        assert (e.vendedor_nome, e.ids_vendedores) == ("Julia Vendas, Caio Emissor", [julia.id, caio.id])
        assert "vendida por <b>Julia Vendas, Caio Emissor</b>" in adm.get(f"/emissoes/{e.id}").text
        # desmarcar todos = volta a valer quem emitiu
        adm.post(f"/emissoes/{e.id}", data={"emissor_id": str(caio.id), "vendedores_form": "1", "localizador": "ZZV123"})
        db.refresh(e)
        assert (e.vendedor_nome, e.ids_vendedores) == (None, [])
    finally:
        adm.__exit__(None, None, None)


def test_observacoes_no_registro_e_na_lista(db):
    conta = _conta(db)
    adm = _site("admin", "admin123")
    try:
        assert '<textarea id="observacao"' in adm.get(f"/emissoes/nova?conta={conta.id}").text
        adm.post("/emissoes/nova", data={
            "forma": "programa_proprio", "conta_id": conta.id, "pontos": "10.000", "preco_venda": "500",
            "localizador": "ZZO123", "observacao": "Cliente paga a bagagem na volta",
            "passageiro_nome": "Maria", "passageiro_cpf": "",
        })
        assert db.query(Emissao).one().observacao == "Cliente paga a bagagem na volta"
        assert "Obs.: Cliente paga a bagagem na volta" in adm.get("/emissoes").text
    finally:
        adm.__exit__(None, None, None)


def test_comissao_e_so_de_quem_vendeu_e_dividida_entre_os_vendedores(db):
    """Quem só emitiu não ganha; a venda de duas pessoas vale metade para cada uma, pela regra de cada uma."""
    caio = _usuario(db, "Caio Emissor", comissao_pct=10, comissao_base="lucro")
    julia = _usuario(db, "Julia Vendas", comissao_pct=10, comissao_base="lucro")
    bia = _usuario(db, "Bia Balcao", comissao_pct=2, comissao_base="venda")
    duda = _usuario(db, "Duda Passagem", comissao_pct=30, comissao_base="passagem")
    conta = _conta(db)
    out = datetime(2026, 10, 10, 12)

    def emitir(pontos, venda, vendedores=(), pax=1):
        return criar_emissao(
            db, conta=conta, pontos=pontos, preco_venda=venda, data_emissao=out, forcar=True, usuario="Administrador",
            emissor_id=caio.id, emissor_nome=caio.nome, passageiros=[(f"Passageiro {i}", None) for i in range(pax)],
            vendedor_id=vendedores[0].id if vendedores else None,
            vendedor_nome=", ".join(v.nome for v in vendedores) or None,
            vendedor_ids=",".join(str(v.id) for v in vendedores) or None)

    emitir(10_000, 500)                               # sem vendedor: Caio emitiu e vendeu. Lucro 300
    emitir(10_000, 600, [julia])                      # Julia vendeu sozinha. Lucro 400
    dividida = emitir(20_000, 1000, [julia, bia])     # Julia e Bia: 500 de venda e 300 de lucro para cada
    emitir(5_000, 900, [duda, caio, julia], pax=3)    # três vendedores: 1 passageiro, 300 de venda e ~266,67 de lucro cada
    db.commit()

    linhas = {l.vendedor_nome: l for l in comissoes_do_mes(db, 2026, 10)}
    assert set(linhas) == {"Caio Emissor", "Julia Vendas", "Bia Balcao", "Duda Passagem"}
    c, j, b, d = (linhas[n] for n in ("Caio Emissor", "Julia Vendas", "Bia Balcao", "Duda Passagem"))
    # Caio: a emissão sem vendedor (inteira) + 1/3 da última. Nada das que ele só emitiu
    assert (c.quantidade, c.divididas, c.vendido, c.lucro, c.comissao) == (2, 1, 800.0, 566.67, 56.67)
    # Julia: 600 inteira + metade de 1000 + 1/3 de 900
    assert (j.quantidade, j.divididas, j.vendido, j.lucro, j.comissao) == (3, 2, 1400.0, 966.67, 96.67)
    # Bia: metade da venda de 1000, 2% sobre a venda
    assert (b.quantidade, b.vendido, b.comissao) == (1, 500.0, 10.0)
    # Duda: R$ 30 por passagem, 1 dos 3 passageiros
    assert (d.passageiros, d.comissao) == (1, 30.0)
    parte = next(p for p in j.partes if p.emissao.id == dividida.id)
    assert (parte.rotulo, parte.com, parte.venda, parte.lucro, parte.percentual) == ("1/2", ("Bia Balcao",), 500.0, 300.0, 50)

    from app.mvo.comissoes import tabelas, totais
    t = totais(list(linhas.values()))
    assert (t["emissoes"], t["passageiros"], t["vendido"], t["divididas"]) == (4, 6, 3000.0, 2)   # cada emissão uma vez
    assert t["comissao"] == round(56.67 + 96.67 + 10.0 + 30.0, 2)
    assert [l.vendedor_nome for l in comissoes_do_mes(db, 2026, 10, vendedor_id=bia.id)] == ["Bia Balcao"]
    _, resumo, cab, emissoes = tabelas(list(linhas.values()))
    assert cab[-4:] == ["Emitida por", "Parte do vendedor (%)", "Dividiu com", "Venda inteira (R$)"]
    assert cab[-7:-4] == ["Venda para", "Agência", "Agente"]   # agência (com quem pediu) ou cliente final
    assert len(emissoes) == 7                         # 1 + 1 + 2 + 3: a emissão dividida aparece para cada vendedor
    da_bia = next(l for l in emissoes if l[1] == "Bia Balcao")
    assert (da_bia[9], da_bia[-4], da_bia[-3], da_bia[-2], da_bia[-1]) == (500.0, "Caio Emissor", 50, "Julia Vendas", 1000)
    assert (da_bia[-7], da_bia[-6], da_bia[-5]) == ("Cliente final", "", "")
    assert round(sum(l[9] for l in emissoes), 2) == 3000.0   # as partes somam as vendas do mês

    adm = _site("admin", "admin123")
    try:
        tela = adm.get("/comissoes?mes=2026-10").text
        assert "Comissões por vendedor" in tela and "2 dividida(s) entre vendedores" in tela
        assert "R$ 96,67" in tela and "com Bia Balcao" in tela and "1/3" in tela
        # a lista de emissões: filtro por vendedor acha a pessoa em qualquer posição; por emissor, só quem emitiu
        assert adm.get(f"/emissoes?mes=2026-10&vendedor={julia.id}").text.count('class="codigo"') == 3
        da_bia = adm.get(f"/emissoes?mes=2026-10&vendedor={bia.id}").text
        assert da_bia.count('class="codigo"') == 1 and "Quem vendeu no período" in da_bia
        assert f"vendedor={julia.id}\"" not in da_bia        # o resumo filtrado mostra só a Bia
        assert adm.get(f"/emissoes?mes=2026-10&vendedor={caio.id}").text.count('class="codigo"') == 2
        assert adm.get(f"/emissoes?mes=2026-10&emissor={caio.id}").text.count('class="codigo"') == 4
        lista = adm.get("/emissoes?mes=2026-10").text
        assert "Quem vendeu no período" in lista and "Todos os vendedores" in lista
        planilha = adm.get("/comissoes/2026-10.xlsx")
        wb = load_workbook(io.BytesIO(planilha.content))
        assert wb["Emissões"].max_row == 8 and wb["Comissões"]["A2"].value == "Vendedor"
        assert adm.get("/manager").status_code == 200
    finally:
        adm.__exit__(None, None, None)


def test_vendedor_apagado_ou_so_com_nome_continua_na_comissao(db):
    from app.mvo.comissoes import vendedores_da_emissao
    julia = _usuario(db, "Julia Vendas")
    conta = _conta(db)
    e = criar_emissao(db, conta=conta, pontos=1000, preco_venda=100, usuario="Administrador", forcar=True,
                      vendedor_id=julia.id, vendedor_nome="Julia Vendas, Pedro Antigo", vendedor_ids=f"{julia.id},999")
    db.commit()
    usuarios = {u.id: u for u in db.query(Usuario)}
    assert vendedores_da_emissao(e, usuarios) == [(f"u{julia.id}", julia.id, "Julia Vendas"), ("npedro antigo", None, "Pedro Antigo")]
    e.vendedor_ids = e.vendedor_id = None              # só o nome gravado: acha o usuário pelo nome
    e.vendedor_nome = "julia vendas"
    assert vendedores_da_emissao(e, usuarios) == [(f"u{julia.id}", julia.id, "Julia Vendas")]
    e.vendedor_nome = None                             # nada marcado: quem emitiu (aqui, quem registrou)
    assert vendedores_da_emissao(e, usuarios)[0][2] == "Administrador"


def test_filtro_por_vendedor_nao_confunde_numeros_parecidos(db):
    """Vendedores "12,5": o filtro do 1 ou do 125 não pode achar a emissão; o do 12 e o do 5, sim."""
    from sqlalchemy import select

    from app.rotas.emissoes import filtrar_vendedor
    emissor = _usuario(db, "Edu Emissor")
    assert emissor.id not in (1, 5, 12)
    conta = _conta(db)
    criar_emissao(db, conta=conta, pontos=1000, preco_venda=100, usuario="Administrador", forcar=True,
                  vendedor_id=12, vendedor_nome="Doze, Cinco", vendedor_ids="12,5")
    criar_emissao(db, conta=conta, pontos=1000, preco_venda=100, usuario="Administrador", forcar=True,
                  emissor_id=emissor.id, emissor_nome=emissor.nome)          # sem vendedor: vale quem emitiu
    criar_emissao(db, conta=conta, pontos=1000, preco_venda=100, usuario="Administrador", forcar=True,
                  emissor_id=emissor.id, emissor_nome=emissor.nome,
                  vendedor_id=5, vendedor_nome="Cinco")                      # gravada antes de existir a lista de ids
    db.commit()

    def achadas(valor):
        return len(db.scalars(filtrar_vendedor(select(Emissao), valor)).all())

    assert {v: achadas(v) for v in ("1", str(emissor.id), "5", "12", "125", "")} == {
        "1": 0, str(emissor.id): 1, "5": 2, "12": 1, "125": 0, "": 3}


def test_quem_tem_acesso_nao_aparece_como_pessoa_sem_acesso(db):
    """Emissão que só guarda o nome de quem emitiu (Manager, acesso recriado) conta no usuário dessa pessoa."""
    from app.mvo.emissoes import ligar_emissores
    janny = _usuario(db, "Janny Vale", comissao_pct=10)
    ana = _usuario(db, "Ana Vitória")
    conta = _conta(db)
    out = datetime(2026, 10, 10, 12)

    def so_o_nome(nome, venda=500):
        e = criar_emissao(db, conta=conta, pontos=10_000, preco_venda=venda, data_emissao=out, forcar=True,
                          usuario="Importação", emissor_nome=nome)
        assert e.emissor_id is None
        return e

    da_janny = [so_o_nome("Janny Vale"), so_o_nome("JANNY  VALE")]
    da_ana = so_o_nome("Ana Vitoria")                       # sem o acento
    de_fora = so_o_nome("Hebert Vasconcelos")
    com_acesso = criar_emissao(db, conta=conta, pontos=10_000, preco_venda=900, data_emissao=out, forcar=True,
                               usuario="Ana Vitória", emissor_id=ana.id, emissor_nome=ana.nome)
    db.commit()

    # mesmo antes de ligar no banco, a comissão já junta a pessoa numa linha só, com a regra dela
    linhas = {l.vendedor_nome: l for l in comissoes_do_mes(db, 2026, 10)}
    assert set(linhas) == {"Janny Vale", "Ana Vitória", "Hebert Vasconcelos"}
    assert (linhas["Janny Vale"].vendedor_id, linhas["Janny Vale"].quantidade, linhas["Janny Vale"].comissao) == (janny.id, 2, 60.0)
    assert (linhas["Ana Vitória"].vendedor_id, linhas["Ana Vitória"].quantidade) == (ana.id, 2)
    assert linhas["Hebert Vasconcelos"].vendedor_id is None

    # ao iniciar o site, as emissões passam a apontar para o usuário (o nome gravado continua o mesmo)
    assert ligar_emissores(db) == 3
    db.commit()
    for e in da_janny + [da_ana, de_fora, com_acesso]:
        db.refresh(e)
    assert [e.emissor_id for e in da_janny] == [janny.id, janny.id] and da_janny[1].emissor_nome == "JANNY  VALE"
    assert (da_ana.emissor_id, de_fora.emissor_id, com_acesso.emissor_id) == (ana.id, None, ana.id)
    assert ligar_emissores(db) == 0                          # nada a fazer na segunda vez

    # acesso excluído num banco antigo, sem a trava entre as tabelas: a emissão aponta para um usuário que não existe
    # (a trava é desligada e religada na MESMA conexão: pela sessão, o "ON" podia cair em outra conexão do
    # conjunto e esta voltava sem a trava para os testes seguintes, que contam com o ON DELETE SET NULL)
    from app.database import engine
    db.commit()
    with engine.connect() as conexao:
        conexao.exec_driver_sql("PRAGMA foreign_keys=OFF")
        try:
            conexao.exec_driver_sql("UPDATE emissoes SET emissor_id = 9999 WHERE id = ?", (da_ana.id,))
            conexao.commit()
        finally:
            conexao.rollback()
            conexao.exec_driver_sql("PRAGMA foreign_keys=ON")
            assert conexao.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
    db.refresh(da_ana)
    assert da_ana.emissor_id == 9999
    assert {l.vendedor_nome: l.quantidade for l in comissoes_do_mes(db, 2026, 10)}["Ana Vitória"] == 2
    assert ligar_emissores(db) == 1
    db.commit()
    db.refresh(da_ana)
    assert da_ana.emissor_id == ana.id

    adm = _site("admin", "admin123")
    try:
        tela = adm.get("/comissoes?mes=2026-10").text
        assert tela.count("pessoa sem acesso ao sistema") == 1          # só o Hebert, que não tem acesso
        assert f'name="pct_{janny.id}"' in tela and f'name="pct_{ana.id}"' in tela
        # os filtros da lista de emissões acham as emissões pelo usuário
        assert adm.get(f"/emissoes?mes=2026-10&vendedor={janny.id}").text.count('class="codigo"') == 2
        assert adm.get(f"/emissoes?mes=2026-10&emissor={ana.id}").text.count('class="codigo"') == 2
    finally:
        adm.__exit__(None, None, None)


def test_criar_o_acesso_liga_as_emissoes_que_so_tinham_o_nome(db):
    conta = _conta(db)
    antigas = [criar_emissao(db, conta=conta, pontos=1000, preco_venda=100, forcar=True, usuario="Importação",
                             emissor_nome="Felype Allyson Silva") for _ in range(2)]
    duvida = criar_emissao(db, conta=conta, pontos=1000, preco_venda=100, forcar=True, usuario="Importação",
                           emissor_nome="Ana")
    db.commit()
    adm = _site("admin", "admin123")
    try:
        r = adm.post("/equipe/novo", data={"nome": "Felype Allyson", "login": "felype", "senha": "senha123", "papel": "gestor"})
        assert "2 emissão(ões) que estavam só com o nome da pessoa" in r.text
        felype = db.query(Usuario).filter_by(login="felype").one()
        for e in antigas:
            db.refresh(e)
        assert [e.emissor_id for e in antigas] == [felype.id, felype.id]
        # duas pessoas com o mesmo primeiro nome: "Ana" sozinho não dá para saber de quem é, fica como está
        adm.post("/equipe/novo", data={"nome": "Ana Vitória", "login": "anav", "senha": "senha123", "papel": "gestor"})
        adm.post("/equipe/novo", data={"nome": "Ana Souza", "login": "anas", "senha": "senha123", "papel": "gestor"})
        db.refresh(duvida)
        assert duvida.emissor_id is not None       # ligada quando só existia uma Ana
        # trocar o nome de um acesso também liga o que passa a bater
        solta = criar_emissao(db, conta=conta, pontos=1000, preco_venda=100, forcar=True, usuario="Importação",
                              emissor_nome="Janny Vale")
        db.commit()
        r = adm.post("/equipe/novo", data={"nome": "Jani", "login": "janny", "senha": "senha123", "papel": "gestor"})
        janny = db.query(Usuario).filter_by(login="janny").one()
        db.refresh(solta)
        assert solta.emissor_id is None
        r = adm.post(f"/equipe/{janny.id}", data={"nome": "Janny Vale", "papel": "gestor", "ativo": "on", "email": ""})
        assert "1 emissão(ões) que estavam só com o nome da pessoa" in r.text
        db.refresh(solta)
        assert solta.emissor_id == janny.id
    finally:
        adm.__exit__(None, None, None)
