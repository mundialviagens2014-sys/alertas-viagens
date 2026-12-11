"""O que cada função pode fazer, como o dono da agência decidiu em 11/12/2026:
- só o Administrador configura, vê as emissões e as comissões dos colegas, define percentuais e metas;
- o Gestor altera contas, lançamentos, compras e cadastros, mas emissões só as dele;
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
    assert PAPEIS["gestor"]["permissoes"] == {"alertas", "milhas_ver", "emitir", "milhas_operar", "custos", "senhas", "exportar"}
    assert PAPEIS["emissor"]["permissoes"] == {"alertas", "milhas_ver", "emitir", "senhas", "exportar"}
    assert PAPEIS["atendente"]["permissoes"] == {"alertas"}
    so_do_admin = {"configurar", "usuarios", "emissoes_todas", "comissoes_equipe", "comissoes_definir"}
    for papel in ("gestor", "emissor", "atendente"):
        assert not PAPEIS[papel]["permissoes"] & so_do_admin, papel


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
    assert pode_abrir(db.query(Usuario).filter_by(login="admin").one(), da_colega) and not pode_abrir(gestora, da_colega)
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
        for caminho, dados in (("/lancamentos/novo", {"conta_id": conta.id, "tipo": "bonus", "pontos": "1000"}),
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


def test_gestor_altera_o_manager_mas_emissoes_so_as_dele(db):
    gestora, emissor, colega, conta, agencia, da_gestora, do_emissor, da_colega, vendida = _cenario(db)
    site = _site("gabi")
    try:
        lista = site.get("/emissoes").text
        assert ">GES001<" in lista and ">EMI001<" not in lista and ">COL001<" not in lista and 'name="de_quem"' not in lista
        assert "Essa emissão é de outra pessoa" in site.get(f"/emissoes/{do_emissor.id}").text
        assert site.post(f"/emissoes/{do_emissor.id}", data={"localizador": "EMI001"}).status_code == 403
        assert site.post(f"/emissoes/{do_emissor.id}/cancelar").status_code == 403
        assert site.post(f"/emissoes/{do_emissor.id}/excluir").status_code == 403
        # as dela: vê com custo e lucro, altera, cancela e exclui
        tela = site.get(f"/emissoes/{da_gestora.id}").text
        assert "<span>custo</span>" in tela and "<span>lucro" in tela and "GES001" in tela
        assert "Emissão salva." in site.post(f"/emissoes/{da_gestora.id}", data={"localizador": "GES001", "cliente_nome": "Outro"}).text
        assert "Emissão cancelada." in site.post(f"/emissoes/{da_gestora.id}/cancelar").text
        assert "excluída" in site.post(f"/emissoes/{da_gestora.id}/excluir").text
        # altera as informações do Manager: lançamentos e cadastros
        r = site.post("/lancamentos/novo", data={"conta_id": conta.id, "tipo": "bonus", "pontos": "1000"})
        assert r.status_code == 200
        assert site.post(f"/agencias/{agencia.id}/editar", data={"nome": "Viaje Bem Turismo"}).status_code == 200
        db.refresh(agencia)
        assert agencia.nome == "Viaje Bem Turismo"
        for caminho in ("/manager", "/venda-milhas", "/lancamentos/novo", "/comissoes", "/contas?formato=csv"):
            assert site.get(caminho).status_code == 200, caminho
        # não configura, não gerencia usuários, não vê relatórios nem as comissões da equipe
        for caminho in ("/programas/novo", "/equipe", "/relatorios", "/importar-manager", f"/comissoes/{AGORA:%Y-%m}.zip"):
            assert site.get(caminho).status_code == 403, caminho
        assert "Sua senha e seu nível de acesso" in site.get("/configuracoes").text   # só a própria senha
        comissoes = site.get("/comissoes").text
        assert "Minhas comissões" in comissoes and "Edu Emissor" not in comissoes and "Metas da equipe" not in comissoes
        # o Início é dela: nada das emissões dos colegas, nem os totais da agência
        inicio = site.get("/manager").text
        assert "Seu mês" in inicio and "EMI001" not in inicio and "COL001" not in inicio
    finally:
        site.__exit__(None, None, None)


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
