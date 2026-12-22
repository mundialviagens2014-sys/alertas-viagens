"""O que cada função pode fazer, como o dono da agência decidiu em 11/12/2026 (revisto à tarde):
- só o Administrador configura e vê os Relatórios e o resumo da barra da direita;
- o Gestor faz todo o resto do Administrador (emissões e comissões da equipe, metas, Equipe), sem mexer em Administradores;
- o Emissor registra emissões e altera só as dele, sem ver custos e sem mexer em contas;
- o Atendente fica só com os Alertas e o CRM."""
from datetime import datetime

from app.models import Usuario
from app.models_mvo import Agencia, Emissao
from app.mvo.emissoes import criar_emissao, eh_minha, pode_abrir
from app.permissoes import PAPEIS, PERMISSOES
from tests.test_mvo_comissoes import _conta, _site, _usuario

AGORA = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0)


def test_o_que_cada_funcao_pode():
    assert PAPEIS["admin"]["permissoes"] == set(PERMISSOES)
    assert PAPEIS["gestor"]["permissoes"] == set(PERMISSOES) - {"configurar", "relatorios", "pagamentos_aprovar"}
    assert PAPEIS["emissor"]["permissoes"] == {"alertas", "milhas_ver", "emitir", "senhas", "exportar"}
    assert PAPEIS["atendente"]["permissoes"] == {"alertas"}
    for papel in ("gestor", "emissor", "atendente"):
        assert not PAPEIS[papel]["permissoes"] & {"configurar", "relatorios", "pagamentos_aprovar"}, papel
    for papel in ("emissor", "atendente"):
        assert not PAPEIS[papel]["permissoes"] & {"usuarios", "emissoes_todas", "comissoes_equipe", "comissoes_definir"}


def _cenario(db):
    gestora = _usuario(db, "Gabi Gestora", papel="gestor")
    emissor = _usuario(db, "Edu Emissor", papel="emissor")
    colega = _usuario(db, "Carla Colega", papel="emissor")
    _usuario(db, "Ari Atendente", papel="atendente")
    conta = _conta(db, saldo=900_000)
    agencia = Agencia(nome="Viaje Bem")
    db.add(agencia)
    db.commit()

    def emitir(loc, quem, venda=500, vendedores=(), **extra):
        return criar_emissao(
            db, conta=conta, pontos=10_000, preco_venda=venda, data_emissao=AGORA, forcar=True, usuario="Administrador",
            localizador=loc, emissor_id=quem.id, emissor_nome=quem.nome, cliente_nome="Cliente " + loc,
            vendedor_id=vendedores[0].id if vendedores else None,
            vendedor_nome=", ".join(v.nome for v in vendedores) or None,
            vendedor_ids=",".join(str(v.id) for v in vendedores) or None, **extra)

    da_gestora = emitir("GES001", gestora, 900, agencia_id=agencia.id)
    do_emissor = emitir("EMI001", emissor, 500, agencia_id=agencia.id)
    da_colega = emitir("COL001", colega, 700, agencia_id=agencia.id)
    vendida = emitir("COL002", colega, 800, [emissor])        # a colega emitiu, o Edu vendeu: é dos dois
    db.commit()
    return gestora, emissor, colega, conta, agencia, da_gestora, do_emissor, da_colega, vendida


def test_emissor_registra_e_altera_so_as_dele(db):
    gestora, emissor, colega, conta, agencia, da_gestora, do_emissor, da_colega, vendida = _cenario(db)
    assert eh_minha(do_emissor, emissor) and eh_minha(vendida, emissor) and not eh_minha(da_colega, emissor)
    assert pode_abrir(db.query(Usuario).filter_by(login="admin").one(), da_colega) and pode_abrir(gestora, da_colega)
    assert not pode_abrir(emissor, da_colega)
    site = _site("edu")
    try:
        # registra uma emissão nova (ele é quem emitiu)
        nova = {"forma": "programa_proprio", "conta_id": conta.id, "pontos": "10.000", "preco_venda": "600",
                "localizador": "EMI002", "passageiro_nome": "Maria", "passageiro_cpf": ""}
        assert site.get("/emissoes/nova").status_code == 200
        r = site.post("/emissoes/nova", data=nova)
        assert r.status_code == 200 and "EMI002" in r.text
        registrada = db.query(Emissao).filter_by(localizador="EMI002").one()
        assert registrada.emissor_id == emissor.id
        # não registra uma emissão em que ele não aparece (nem como emissor, nem como vendedor)
        r = site.post("/emissoes/nova", data={**nova, "localizador": "EMI003", "emissor_id": colega.id})
        assert r.status_code == 400 and "Você registra as suas emissões" in r.text
        assert db.query(Emissao).filter_by(localizador="EMI003").count() == 0
        # mas registra a que ele vendeu e a colega emitiu
        r = site.post("/emissoes/nova", data={**nova, "localizador": "EMI004", "emissor_id": colega.id, "vendedor_id": emissor.id})
        assert r.status_code == 200 and db.query(Emissao).filter_by(localizador="EMI004").one().emissor_id == colega.id

        # vê e altera as dele (a que emitiu e a que vendeu); as dos colegas, não
        lista = site.get("/emissoes").text
        assert all(f">{loc}<" in lista for loc in ("EMI001", "EMI002", "EMI004", "COL002"))
        assert ">COL001<" not in lista and ">GES001<" not in lista
        assert site.get(f"/emissoes/{do_emissor.id}").status_code == 200
        r = site.post(f"/emissoes/{do_emissor.id}", data={"localizador": "EMI001", "cliente_nome": "Cliente Novo"})
        assert "Emissão salva." in r.text
        db.refresh(do_emissor)
        assert do_emissor.cliente_nome == "Cliente Novo"
        outra = site.get(f"/emissoes/{da_colega.id}")
        assert "Essa emissão é de outra pessoa" in outra.text and "Cliente COL001" not in outra.text
        assert site.post(f"/emissoes/{da_colega.id}", data={"localizador": "COL001", "cliente_nome": "Invadiu"}).status_code == 403
        assert site.post(f"/emissoes/{da_colega.id}/cancelar").status_code == 403
        db.refresh(da_colega)
        assert (da_colega.cliente_nome, da_colega.status) == ("Cliente COL001", "ativa")
        # não consegue tirar o próprio nome da emissão (ela deixaria de ser dele)
        r = site.post(f"/emissoes/{do_emissor.id}", data={"localizador": "EMI001", "emissor_id": colega.id, "vendedores_form": "1"})
        assert "precisa continuar com você" in r.text
        db.refresh(do_emissor)
        assert do_emissor.emissor_id == emissor.id
        # cancela a dele; excluir de vez é com Gestor e Administrador
        assert "Emissão cancelada." in site.post(f"/emissoes/{registrada.id}/cancelar").text
        assert site.post(f"/emissoes/{registrada.id}/excluir").status_code == 403

        # consulta o Manager, gera bilhetes e exporta; não vê custos, não lança, não cadastra, não configura
        for caminho in ("/manager", "/disponibilidade", "/contas", "/colaboradores", "/pedidos", "/bilhetes", "/comissoes",
                        "/emissoes?formato=csv"):
            assert site.get(caminho).status_code == 200, caminho
        tela = site.get(f"/emissoes/{do_emissor.id}").text
        assert "<span>custo</span>" not in tela and "<span>lucro" not in tela and "Outros custos" not in tela
        for caminho, dados in (("/lancamentos/novo", {"conta_id": conta.id, "tipo": "bonus", "pontos": "1"}),
                               (f"/agencias/{agencia.id}/editar", {"nome": "X"}),
                               ("/comissoes/metas", {}), ("/comissoes/percentuais", {})):
            assert site.post(caminho, data=dados).status_code == 403, caminho
        for caminho in ("/lancamentos/novo", "/programas/novo", "/equipe", "/relatorios", "/venda-milhas",
                        "/importar-manager", f"/comissoes/{AGORA:%Y-%m}.xlsx"):
            assert site.get(caminho).status_code == 403, caminho
        # nas páginas que listam emissões (agência, cliente, colaborador) aparecem só as dele
        pagina = site.get(f"/agencias/{agencia.id}").text
        assert "EMI001" in pagina and "COL001" not in pagina and "GES001" not in pagina
        inicio = site.get("/manager").text
        assert "Suas últimas emissões" in inicio and "COL001" not in inicio and "GES001" not in inicio
        assert "suas emissões" in inicio and "vendido (sua parte, sem taxas)" in inicio
    finally:
        site.__exit__(None, None, None)


def test_gestor_faz_tudo_menos_configurar_relatorios_e_mexer_no_administrador(db):
    gestora, emissor, colega, conta, agencia, da_gestora, do_emissor, da_colega, vendida = _cenario(db)
    admin = db.query(Usuario).filter_by(login="admin").one()
    site = _site("gabi")
    try:
        # vê e altera as emissões de toda a equipe
        lista = site.get("/emissoes").text
        assert all(f">{loc}<" in lista for loc in ("GES001", "EMI001", "COL001", "COL002"))
        assert "Emissão salva." in site.post(f"/emissoes/{do_emissor.id}", data={"localizador": "EMI001", "cliente_nome": "Outro"}).text
        tela = site.get(f"/emissoes/{da_colega.id}").text
        assert "<span>custo</span>" in tela and "<span>lucro" in tela
        assert "Emissão cancelada." in site.post(f"/emissoes/{da_colega.id}/cancelar").text
        # altera as informações do Manager: lançamentos e cadastros
        assert site.post("/lancamentos/novo", data={"conta_id": conta.id, "tipo": "bonus", "pontos": "1"}).status_code == 200
        assert site.post(f"/agencias/{agencia.id}/editar", data={"nome": "Viaje Bem Turismo"}).status_code == 200
        db.refresh(agencia)
        assert agencia.nome == "Viaje Bem Turismo"
        for caminho in ("/manager", "/venda-milhas", "/lancamentos/novo", "/comissoes", "/contas?formato=csv", "/equipe",
                        "/equipe/registro", f"/comissoes/{AGORA:%Y-%m}.xlsx"):
            assert site.get(caminho).status_code == 200, caminho
        comissoes = site.get("/comissoes").text
        assert "Edu Emissor" in comissoes
        inicio = site.get("/manager").text
        assert "COL001" in inicio
        # 22/12: "os gestores devem poder ter acesso as configurações do robô de milhas" — vê os campos liberados,
        # o botão Salvar, e salva (ligar o robô, margem, mensagem) e cria regra
        from app.mvo import venda_milhas as vm
        from app.models_mvo import RegraVendaMilhas
        robo = site.get("/venda-milhas").text
        assert '<button class="btn primario" form="precos">Salvar</button>' in robo and 'name="margem" type="number"' in robo
        assert 'id="margem" name="margem" type="number" step="0.1" min="0" max="300" value="' in robo
        assert 'style="max-width:120px" disabled' not in robo
        r = site.post("/venda-milhas/configuracao", data={"ligado": "1", "margem": "17.5", "mensagem": "Temos por {preco}"})
        assert r.status_code == 200
        db.expire_all()
        conf = vm.configuracao(db)
        assert conf["ligado"] == "1" and float(conf["margem"]) == 17.5 and conf["mensagem"] == "Temos por {preco}"
        assert site.post("/venda-milhas/regras", data={"programa": "Smiles", "acao": "nao_responde"}).status_code == 200
        assert db.query(RegraVendaMilhas).filter_by(programa="Smiles").count() == 1
        assert "robô de venda de milhas" in site.get("/equipe").text      # aparece no quadro das funções
        # não configura, não vê relatórios nem o resumo da barra da direita
        for caminho in ("/programas/novo", "/relatorios", "/relatorios/dados-brutos.xlsx", "/painel-admin", "/importar-manager"):
            assert site.get(caminho).status_code == 403, caminho
        assert 'id="painel-admin"' not in inicio
        assert 'href="/relatorios"' not in site.get("/configuracoes").text

        # Equipe: cria e altera Emissor/Atendente/Gestor, mas não cria nem mexe em Administrador
        equipe = site.get("/equipe").text
        assert '<option value="admin"' not in equipe and "só o Administrador altera" in equipe
        site.post("/equipe/novo", data={"nome": "Novo", "login": "novo", "senha": "senha123", "papel": "admin"})
        assert db.query(Usuario).filter_by(login="novo").first() is None
        site.post("/equipe/novo", data={"nome": "Nova", "login": "nova", "senha": "senha123", "papel": "emissor"})
        nova = db.query(Usuario).filter_by(login="nova").one()
        site.post(f"/equipe/{nova.id}", data={"nome": "Nova", "papel": "admin", "ativo": "true"})
        site.post(f"/equipe/{gestora.id}", data={"nome": gestora.nome, "papel": "admin", "ativo": "true"})
        site.post(f"/equipe/{admin.id}", data={"nome": "Trocado", "papel": "atendente"})
        site.post(f"/equipe/{admin.id}/senha", data={"senha": "outra123"})
        site.post(f"/equipe/{admin.id}/excluir")
        db.expire_all()
        assert db.get(Usuario, nova.id).papel == "emissor" and db.get(Usuario, gestora.id).papel == "gestor"
        adm = db.get(Usuario, admin.id)
        assert adm is not None and adm.papel == "admin" and adm.ativo and adm.nome != "Trocado"
        site.post(f"/equipe/{nova.id}", data={"nome": "Nova", "papel": "gestor", "ativo": "true"})
        db.expire_all()
        assert db.get(Usuario, nova.id).papel == "gestor"
    finally:
        site.__exit__(None, None, None)
    with __import__("fastapi.testclient", fromlist=["TestClient"]).TestClient(__import__("app.main", fromlist=["app"]).app) as s:
        assert s.post("/login", data={"login": "admin", "senha": "admin123"}).status_code == 200   # a senha não mudou


def test_administrador_ve_e_altera_tudo_e_atendente_so_os_alertas(db):
    gestora, emissor, colega, conta, agencia, da_gestora, do_emissor, da_colega, vendida = _cenario(db)
    adm = _site("admin", "admin123")
    try:
        lista = adm.get("/emissoes").text
        assert all(f">{loc}<" in lista for loc in ("GES001", "EMI001", "COL001", "COL002"))
        assert "Emissão salva." in adm.post(f"/emissoes/{da_colega.id}", data={"localizador": "COL001", "cliente_nome": "Corrigido"}).text
        inicio = adm.get("/manager").text
        assert "Últimas emissões" in inicio and "Suas últimas emissões" not in inicio and "COL001" in inicio
        for caminho in ("/configuracoes", "/programas/novo", "/equipe", "/relatorios", "/comissoes",
                        f"/comissoes/{AGORA:%Y-%m}.xlsx"):
            assert adm.get(caminho).status_code == 200, caminho
        equipe = adm.get("/equipe").text
        assert "Emissões de toda a equipe" in equipe and "Definir o percentual de comissão e a meta" in equipe
    finally:
        adm.__exit__(None, None, None)
    atendente = _site("ari")
    try:
        assert atendente.get("/").status_code == 200 and atendente.get("/crm").status_code == 200
        for caminho in ("/manager", "/emissoes", "/comissoes", "/disponibilidade", "/programas/novo", "/equipe"):
            assert atendente.get(caminho).status_code == 403, caminho
    finally:
        atendente.__exit__(None, None, None)


def test_agencia_so_tem_quem_emitiu_e_cliente_final_tem_quem_vendeu(db):
    """Dois tipos de emissão: para agência (B2B/B2F) só existe quem emitiu; para cliente final (sem agência, ou
    "agência" do tipo B2C) existe quem emitiu e quem vendeu."""
    from app.mvo.comissoes import comissoes_do_mes
    edu = _usuario(db, "Edu Emissor", papel="emissor", comissao_pct=10, comissao_base="venda")
    vera = _usuario(db, "Vera Vendas", papel="emissor", comissao_pct=10, comissao_base="venda")
    conta = _conta(db, saldo=900_000)
    parceira, consumidor = Agencia(nome="Viaje Bem", tipo_negocio="B2B"), Agencia(nome="Alan telegram", tipo_negocio="B2C")
    db.add_all([parceira, consumidor])
    db.commit()
    adm = _site("admin", "admin123")
    try:
        base = {"forma": "programa_proprio", "conta_id": conta.id, "pontos": "10.000", "preco_venda": "1000",
                "emissor_id": edu.id, "vendedor_id": vera.id, "passageiro_nome": "Maria", "passageiro_cpf": ""}
        # para agência: o vendedor marcado não vale, a venda é de quem emitiu
        adm.post("/emissoes/nova", data={**base, "localizador": "AGE001", "agencia_id": parceira.id})
        # cliente final sem agência e cliente final cadastrado como "agência" B2C: vale quem vendeu
        adm.post("/emissoes/nova", data={**base, "localizador": "CLI001"})
        adm.post("/emissoes/nova", data={**base, "localizador": "CLI002", "agencia_id": consumidor.id})
        age, cli, b2c = (db.query(Emissao).filter_by(localizador=loc).one() for loc in ("AGE001", "CLI001", "CLI002"))
        assert (age.de_agencia, age.tipo_venda, age.vendedor_id, age.vendeu, age.outro_vendedor) == (True, "Agência", None, None, False)
        assert (cli.de_agencia, cli.tipo_venda, cli.vendedor_id, cli.vendeu, cli.outro_vendedor) == (False, "Cliente final", vera.id, "Vera Vendas", True)
        assert (b2c.de_agencia, b2c.tipo_venda, b2c.vendeu) == (False, "Cliente final", "Vera Vendas")

        hoje = age.data_emissao
        linhas = {l.vendedor_nome: l for l in comissoes_do_mes(db, hoje.year, hoje.month)}
        assert (linhas["Edu Emissor"].quantidade, linhas["Edu Emissor"].vendido) == (1, 1000.0)      # a da agência
        assert (linhas["Vera Vendas"].quantidade, linhas["Vera Vendas"].vendido) == (2, 2000.0)      # as de cliente final

        # telas: a emissão de agência não mostra "Quem vendeu"; a de cliente final mostra
        tela = adm.get(f"/emissoes/{age.id}").text
        assert "(só quem emitiu)</b>" in tela and "vendida por" not in tela
        tela = adm.get(f"/emissoes/{cli.id}").text
        assert "vendida por <b>Vera Vendas</b>" in tela and "<span>Quem vendeu</span><b>Vera Vendas</b>" in tela
        lista = adm.get("/emissoes").text
        assert lista.count("vendeu: Vera Vendas") == 2
        emissores = adm.get("/comissoes?ver=emissores").text
        assert "agência: só quem emitiu" in emissores
        # planilha: a coluna "Venda para" e o vendedor vazio na emissão de agência
        import csv
        import io
        linhas_csv = list(csv.reader(io.StringIO(adm.get("/emissoes?formato=csv").content.decode("utf-8-sig")), delimiter=";"))
        titulos = linhas_csv[0]
        por_loc = {l[titulos.index("Localizador")]: l for l in linhas_csv[1:]}
        assert (por_loc["AGE001"][titulos.index("Venda para")], por_loc["AGE001"][titulos.index("Vendedor")]) == ("Agência", "")
        assert (por_loc["CLI001"][titulos.index("Venda para")], por_loc["CLI001"][titulos.index("Vendedor")]) == ("Cliente final", "Vera Vendas")
        assert por_loc["CLI001"][titulos.index("Emissor")] == "Edu Emissor"

        # passar a venda de cliente final para uma agência tira o vendedor; voltar para cliente final aceita de novo
        adm.post(f"/emissoes/{cli.id}", data={"localizador": "CLI001", "agencia_id": parceira.id, "vendedores_form": "1",
                                              "vendedor_id": str(vera.id)})
        db.refresh(cli)
        assert (cli.agencia_id, cli.vendedor_id, cli.vendedor_ids) == (parceira.id, None, None)
        adm.post(f"/emissoes/{cli.id}", data={"localizador": "CLI001", "agencia_id": "", "vendedores_form": "1",
                                              "vendedor_id": str(vera.id)})
        db.refresh(cli)
        assert (cli.agencia_id, cli.vendedor_id) == (None, vera.id)
        # emissão antiga de agência que ficou com vendedor gravado: a lista e a comissão olham só quem emitiu
        db.query(Emissao).filter_by(localizador="AGE001").update({"vendedor_id": vera.id, "vendedor_ids": str(vera.id),
                                                                    "vendedor_nome": "Vera Vendas"})
        db.commit()
        db.expire_all()
        assert (age.vendeu, age.outro_vendedor) == (None, False)
        da_vera = adm.get(f"/emissoes?vendedor={vera.id}").text
        do_edu = adm.get(f"/emissoes?vendedor={edu.id}").text
        assert "AGE001" not in da_vera and "CLI002" in da_vera
        assert "AGE001" in do_edu and "CLI002" not in do_edu
        linhas = {l.vendedor_nome: l for l in comissoes_do_mes(db, hoje.year, hoje.month)}
        assert linhas["Edu Emissor"].quantidade >= 1 and all(p.emissao.localizador != "AGE001" for p in linhas["Vera Vendas"].partes)
        # filtro da lista pelos dois tipos de emissão, e o resumo com quantas são de cada um
        so_agencias, so_finais = adm.get("/emissoes?venda=agencia").text, adm.get("/emissoes?venda=cliente_final").text
        assert "AGE001" in so_agencias and "CLI002" not in so_agencias and "CLI001" not in so_agencias
        assert "AGE001" not in so_finais and "CLI002" in so_finais and "CLI001" in so_finais
        assert "1 para agência, 2 para cliente final" in adm.get("/emissoes").text
        assert "agência: só quem emitiu" in so_agencias
        # o formulário traz o tipo de cada agência para esconder "Quem vendeu" quando é agência
        form = adm.get("/emissoes/nova").text
        assert 'id="quem-vendeu"' in form and 'id="so-emissor"' in form and 'data-detalhe="B2C"' in form
    finally:
        adm.__exit__(None, None, None)


def test_agente_quem_pediu_na_agencia(db):
    """O agente é quem fez o pedido (a pessoa da agência). Entra ao registrar a emissão, numa lista sempre à vista ao
    lado de "Venda para", e aparece na tela dela, na lista, na planilha, na cobrança e nas comissões."""
    import csv
    import io

    from app.models_mvo import Cobranca, PedidoEmissao
    from app.mvo.comissoes import comissoes_do_mes, tabelas
    from app.mvo.emissoes import agentes_por_agencia
    from app.rotas.emissoes import campos_da_leitura
    from app.rotas.pedidos import valores_do_pedido

    edu = _usuario(db, "Edu Emissor", papel="emissor", comissao_pct=10, comissao_base="venda")
    conta = _conta(db, saldo=900_000)
    viaje = Agencia(nome="Viaje Bem", tipo_negocio="B2B")
    db.add(viaje)
    db.commit()
    adm = _site("admin", "admin123")
    try:
        base = {"forma": "programa_proprio", "conta_id": conta.id, "pontos": "10.000", "preco_venda": "1000",
                "emissor_id": edu.id, "passageiro_nome": "Maria", "passageiro_cpf": ""}
        r = adm.post("/emissoes/nova", data={**base, "localizador": "AGT001", "agencia_id": viaje.id, "agente": "  Carla   Souza "})
        assert "Emissão registrada" in r.text and "<span>Agente (quem pediu)</span><b>Carla Souza</b>" in r.text
        # sem agência em "Venda para", o agente escrito também fica (antes era apagado); sem agente, a linha não aparece
        adm.post("/emissoes/nova", data={**base, "localizador": "AGT002", "agente": "Fulano Avulso"})
        adm.post("/emissoes/nova", data={**base, "localizador": "AGT003"})
        com, sem, nenhum = (db.query(Emissao).filter_by(localizador=loc).one() for loc in ("AGT001", "AGT002", "AGT003"))
        assert (com.agente, sem.agente, sem.agencia_id, nenhum.agente) == ("Carla Souza", "Fulano Avulso", None, None)
        assert "<span>Agente (quem pediu)</span><b>Fulano Avulso</b>" in adm.get(f"/emissoes/{sem.id}").text
        assert "Agente (quem pediu" not in adm.get(f"/emissoes/{nenhum.id}").text

        assert agentes_por_agencia(db) == {viaje.id: ["Carla Souza"]}
        # 11/12 (pedido do dono): "Venda para" virou "Agência" e, ao lado dela, no lugar do "Agente", fica o Cliente com a
        # lista de clientes (o campo que ficava no fim do formulário). Quem pediu na agência continua guardado (escondido)
        form = adm.get("/emissoes/nova").text
        assert '<label for="agencia_id">Agência</label>' in form and 'data-escolha-dica="Agências"' in form
        assert '<option value="">Sem agência (cliente final)</option>' in form
        assert '<div id="campo-cliente"><label for="cliente_nome">Cliente</label>' in form and 'data-escolha-fonte="/escolha/clientes"' in form
        assert form.count('name="cliente_nome"') == 1 and '<input type="hidden" id="agente" name="agente"' in form
        assert form.index('for="agencia_id">Agência') < form.index('for="cliente_nome">Cliente') < form.index('id="quem-vendeu"')
        tela = adm.get(f"/emissoes/{com.id}").text
        assert '<label for="cliente-da-emissao">Cliente</label>' in tela and 'id="campo-agente"' not in tela

        # lista (com a busca pelo agente) e planilha
        lista = adm.get("/emissoes").text
        assert "agente: Carla Souza" in lista
        achou = adm.get("/emissoes?q=carla").text
        assert "AGT001" in achou and "AGT002" not in achou
        linhas_csv = list(csv.reader(io.StringIO(adm.get("/emissoes?formato=csv").content.decode("utf-8-sig")), delimiter=";"))
        titulos = linhas_csv[0]
        por_loc = {l[titulos.index("Localizador")]: l for l in linhas_csv[1:]}
        assert titulos.index("Agente") == titulos.index("Agência") + 1
        coluna = titulos.index("Agente")
        assert [por_loc[loc][coluna] for loc in ("AGT001", "AGT002", "AGT003")] == ["Carla Souza", "Fulano Avulso", ""]

        # comissões: a agência e o agente aparecem junto de quem emitiu; a planilha tem a coluna
        assert "agente: Carla Souza" in adm.get("/comissoes").text
        assert "agente: Carla Souza" in adm.get("/comissoes?ver=emissores").text
        hoje = com.data_emissao
        cab, emissoes = tabelas(comissoes_do_mes(db, hoje.year, hoje.month))[2:]
        da_agencia = next(l for l in emissoes if l[2] == "AGT001")
        assert (da_agencia[cab.index("Agência")], da_agencia[cab.index("Agente")]) == ("Viaje Bem", "Carla Souza")
        do_edu = _site("edu", "senha123")
        try:
            assert "Viaje Bem · agente: Carla Souza" in do_edu.get("/comissoes").text
        finally:
            do_edu.__exit__(None, None, None)

        # cobrança: a coluna na escolha das emissões, o item e a página de quem paga
        nova = adm.get(f"/cobrancas/nova?tipo=agencia&agencia={viaje.id}").text
        assert "<th>Agente</th>" in nova and "Carla Souza" in nova
        adm.post("/cobrancas/nova", data={"tipo": "agencia", "agencia": viaje.id, "emissao_id": [com.id], "devedor_nome": "Viaje Bem"})
        c = db.query(Cobranca).one()
        assert c.itens[0].descricao == "Passagem · localizador AGT001 · 1 passageiro · agente Carla Souza"
        assert "agente: Carla Souza" in adm.get(f"/cobrancas/{c.id}").text
        from fastapi.testclient import TestClient

        from app.main import app
        assert "agente Carla Souza" in TestClient(app).get(f"/cobranca/{c.token}").text

        # alterar: troca o agente; tirar a agência não apaga quem pediu
        adm.post(f"/emissoes/{com.id}", data={"localizador": "AGT001", "agencia_id": viaje.id, "agente": "Rui Lima"})
        db.refresh(com)
        assert com.agente == "Rui Lima"
        adm.post(f"/emissoes/{com.id}", data={"localizador": "AGT001", "agencia_id": "", "agente": "Rui Lima"})
        db.refresh(com)
        assert (com.agencia_id, com.agente) == (None, "Rui Lima")
        adm.post(f"/emissoes/{com.id}", data={"localizador": "AGT001", "agencia_id": "", "agente": ""})
        db.refresh(com)
        assert com.agente is None

        # pedido de emissão: quem pediu na agência vira o agente da emissão
        pedido = PedidoEmissao(requisitante_nome="Carla Souza", agencia_id=viaje.id, origem="FOR", destino="GRU")
        direto = PedidoEmissao(requisitante_nome="João Pereira", origem="FOR", destino="GRU")
        db.add_all([pedido, direto])
        db.commit()
        assert valores_do_pedido(pedido)[0]["agente"] == "Carla Souza"
        assert "agente" not in valores_do_pedido(direto)[0] and valores_do_pedido(direto)[0]["cliente_nome"] == "João Pereira"
        assert 'value="Carla Souza"' in adm.get(f"/emissoes/nova?pedido={pedido.id}").text
        # leitura do print: com a agência no campo Usuário, o "Nome Requisitante" é o agente (e não o cliente)
        lido = campos_da_leitura(db, {"usuario": "VIAJE BEM", "requisitante": "Carla Souza", "localizador": "abc123"})
        assert (lido["campos"]["agente"], lido["campos"]["cliente_nome"], lido["agencia_id"]) == ("Carla Souza", "", str(viaje.id))
        lido = campos_da_leitura(db, {"requisitante": "João Pereira"})
        assert (lido["campos"]["agente"], lido["campos"]["cliente_nome"]) == ("", "João Pereira")
    finally:
        adm.__exit__(None, None, None)
