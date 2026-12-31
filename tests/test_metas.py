"""Meta do mês de cada pessoa, a visão do Administrador nas comissões (equipe, metas, quem emitiu) e a de cada um
(a própria meta e as próprias emissões); a lista de emissões abre nas emissões da pessoa."""
import pytest
from datetime import date, datetime, timedelta

from app.models import Usuario
from app.models_mvo import Emissao
from app.mvo.comissoes import Meta, comissoes_do_mes, meta_do_usuario
from app.mvo.emissoes import criar_emissao
from tests.test_mvo_comissoes import _conta, _site, _usuario

# Desde a tarde de 11/12 o Gestor vê a equipe toda. Estes testes conferem a tela de quem vê só o que é seu e
# também vê custos: usam um Gestor "à moda antiga" (sem as permissões da equipe) para isso.
SO_AS_PROPRIAS = {"alertas", "milhas_ver", "emitir", "milhas_operar", "custos", "senhas", "exportar"}


@pytest.fixture
def gestor_so_as_proprias(monkeypatch):
    from app.permissoes import PAPEIS

    monkeypatch.setitem(PAPEIS["gestor"], "permissoes", SO_AS_PROPRIAS)


HOJE = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0)
MES = f"{HOJE.year:04d}-{HOJE.month:02d}"


def _equipe(db):
    """Amanda e Felype são gestores (vendem e emitem); Caio só emite (papel emissor, não vê custos)."""
    amanda = _usuario(db, "Amanda Barros", papel="gestor", comissao_pct=10, comissao_base="lucro")
    felype = _usuario(db, "Felype Allyson", papel="gestor")
    caio = _usuario(db, "Caio Emissor", papel="emissor")
    conta = _conta(db, saldo=900_000)

    def emitir(loc, emissor, venda, vendedores=(), quando=HOJE, pontos=10_000):
        return criar_emissao(
            db, conta=conta, pontos=pontos, preco_venda=venda, data_emissao=quando, forcar=True, usuario="Administrador",
            localizador=loc, emissor_id=emissor.id, emissor_nome=emissor.nome,
            vendedor_id=vendedores[0].id if vendedores else None,
            vendedor_nome=", ".join(v.nome for v in vendedores) or None,
            vendedor_ids=",".join(str(v.id) for v in vendedores) or None)

    emitir("AMA001", amanda, 1000)                         # Amanda vendeu e emitiu: lucro 800
    emitir("AMA002", caio, 600, [amanda])                  # Amanda vendeu, Caio emitiu: lucro 400
    emitir("DIV001", felype, 2000, [amanda, felype])       # metade para cada: 1000 de venda, 900 de lucro
    emitir("FEL001", felype, 500)                          # Felype sozinho: lucro 300
    db.commit()
    return amanda, felype, caio, emitir


def test_meta_conta_o_que_a_pessoa_vendeu_ou_emitiu(db):
    amanda, felype, caio, _ = _equipe(db)
    assert meta_do_usuario(db, amanda) is None             # sem meta definida, nem barra nem consulta
    amanda.meta_valor, amanda.meta_tipo = 5200, "vendido"
    felype.meta_valor, felype.meta_tipo = 600, "lucro"
    caio.meta_valor, caio.meta_tipo = 4, "emissoes"
    db.commit()
    m = meta_do_usuario(db, amanda)                        # 1000 + 600 + metade de 2000
    assert (m.tipo, m.alvo, m.feito, m.pct, m.batida, m.falta, m.unidade) == ("vendido", 5200.0, 2600.0, 50.0, False, 2600.0, "vendidos")
    m = meta_do_usuario(db, felype)                        # 300 + metade de 1800 de lucro: passou da meta
    assert (m.feito, m.batida, m.passou, m.barra, m.pct) == (1200.0, True, 600.0, 100.0, 200.0)
    m = meta_do_usuario(db, caio)                          # emitiu 1 (a venda é da Amanda, mas quem emitiu foi ele)
    assert (m.feito, m.alvo, m.em_reais, m.unidade, m.pct) == (1.0, 4.0, False, "emissões", 25.0)
    assert Meta("vendido", 0, 10).pct == 0.0               # meta zerada não divide por zero
    # meta de outro mês: nada feito
    antes = date(HOJE.year - 1, HOJE.month, 1)
    assert meta_do_usuario(db, amanda, antes.year, antes.month).feito == 0.0


def test_administrador_define_as_metas_e_ve_a_equipe(db):
    amanda, felype, caio, emitir = _equipe(db)
    adm = _site("admin", "admin123")
    try:
        r = adm.post("/comissoes/metas", data={
            "mes": MES, f"meta_{amanda.id}": "5.200", f"meta_tipo_{amanda.id}": "vendido",
            f"meta_{felype.id}": "600,00", f"meta_tipo_{felype.id}": "lucro",
            f"meta_{caio.id}": "4", f"meta_tipo_{caio.id}": "emissoes"})
        assert "Metas salvas." in r.text
        for u in (amanda, felype, caio):
            db.refresh(u)
        assert [(u.meta_valor, u.meta_tipo) for u in (amanda, felype, caio)] == [(5200.0, "vendido"), (600.0, "lucro"), (4.0, "emissoes")]
        tela = adm.get(f"/comissoes?mes={MES}").text
        assert "Metas da equipe" in tela and f'name="meta_{amanda.id}" value="5.200"' in tela
        assert "50%" in tela and "200%" in tela and "25%" in tela            # o progresso de cada um
        assert "Amanda Barros" in tela and "Felype Allyson" in tela and "Comissões por vendedor" in tela
        # em branco tira a meta; tipo desconhecido vira "vendido"; quem não veio no formulário fica como está
        r = adm.post("/comissoes/metas", data={"mes": MES, f"meta_{amanda.id}": "", f"meta_tipo_{amanda.id}": "vendido",
                                               f"meta_{felype.id}": "900", f"meta_tipo_{felype.id}": "qualquer"})
        for u in (amanda, felype, caio):
            db.refresh(u)
        assert [(u.meta_valor, u.meta_tipo) for u in (amanda, felype, caio)] == [(None, None), (900.0, "vendido"), (4.0, "emissoes")]
        assert "Nada mudou nas metas." in adm.post("/comissoes/metas", data={"mes": MES, f"meta_{felype.id}": "900", f"meta_tipo_{felype.id}": "vendido"}).text

        # aba "Quem emitiu": quantas emissões cada pessoa fez e quem emitiu o quê, no mês ou num período
        emitir("ANT001", caio, 700, quando=HOJE - timedelta(days=400))
        db.commit()
        emissores = adm.get(f"/comissoes?mes={MES}&ver=emissores").text
        assert "Quantas emissões cada pessoa fez" in emissores and "Quem emitiu o quê" in emissores
        assert "Metas da equipe" not in emissores and "ANT001" not in emissores
        for loc in ("AMA001", "AMA002", "DIV001", "FEL001"):
            assert loc in emissores
        assert f"emissor={felype.id}" in emissores                            # abre a lista de emissões do Felype
        dia = (HOJE - timedelta(days=400)).date()
        periodo = adm.get(f"/comissoes?mes={MES}&ver=emissores&de={dia.isoformat()}&ate={dia.isoformat()}").text
        assert "ANT001" in periodo and "AMA001" not in periodo and "Voltar para" in periodo
        vazio = adm.get(f"/comissoes?mes={MES}&ver=emissores&de=2001-01-01&ate=2001-01-31").text
        assert "Nenhuma emissão de 01/01/2001 a 31/01/2001" in vazio
        # datas trocadas ou só uma delas não quebram a página
        assert adm.get(f"/comissoes?mes={MES}&ver=emissores&de={HOJE.date().isoformat()}&ate={dia.isoformat()}").status_code == 200
        assert adm.get(f"/comissoes?mes={MES}&ver=emissores&de={dia.isoformat()}").status_code == 200
        assert adm.get(f"/comissoes?mes={MES}&ver=emissores&ate=bobagem").status_code == 200
        # a meta do próprio administrador também aparece, se ele tiver uma
        admin = db.query(Usuario).filter_by(login="admin").one()
        admin.meta_valor, admin.meta_tipo = 10, "emissoes"
        db.commit()
        for caminho in (f"/comissoes?mes={MES}", "/manager", "/emissoes"):
            assert "Sua meta de" in adm.get(caminho).text
    finally:
        adm.__exit__(None, None, None)


def test_cada_pessoa_ve_a_propria_meta_e_as_proprias_emissoes(db, gestor_so_as_proprias):
    amanda, felype, caio, _ = _equipe(db)
    amanda.meta_valor, amanda.meta_tipo = 5200, "vendido"
    caio.meta_valor, caio.meta_tipo = 1000, "lucro"       # meta de lucro para quem não vê custos: só o percentual
    caio.comissao_pct, caio.comissao_base = 10, "lucro"   # e a comissão sobre o lucro ele também não vê
    db.commit()
    gestora = _site("amanda")
    try:
        tela = gestora.get(f"/comissoes?mes={MES}").text
        assert "Minhas comissões" in tela and "Sua meta de" in tela and 'role="progressbar"' in tela
        assert "R$ 2.600" in tela and "de R$ 5.200 vendidos" in tela and "50%" in tela and "Faltam" in tela
        # as emissões dela: as que vendeu (inteiras e dividida) com o que ela fez em cada uma
        for loc in ("AMA001", "AMA002", "DIV001"):
            assert loc in tela
        assert "FEL001" not in tela and "Metas da equipe" not in tela and "Quem emitiu o quê" not in tela
        assert "1/2 da venda · com Felype Allyson" in tela and "emitiu: Caio Emissor" in tela
        assert "R$ 210,00" in tela and "10% sobre o lucro" in tela           # a comissão dela: 10% de 800 + 400 + 900
        assert comissoes_do_mes(db, HOJE.year, HOJE.month, vendedor_id=amanda.id)[0].comissao == 210.0
        # a aba do administrador não existe para ela, nem definir percentual ou meta
        assert "Quantas emissões cada pessoa fez" not in gestora.get(f"/comissoes?mes={MES}&ver=emissores").text
        assert gestora.post("/comissoes/metas", data={f"meta_{amanda.id}": "1"}).status_code == 403
        assert gestora.post("/comissoes/percentuais", data={f"pct_{amanda.id}": "99"}).status_code == 403
        assert gestora.get(f"/comissoes/{MES}.xlsx").status_code == 403
        # a barra também no Início e em Emissões, com o caminho para as comissões
        for caminho in ("/manager", "/emissoes"):
            pagina = gestora.get(caminho).text
            assert "Sua meta de" in pagina and "de R$ 5.200 vendidos" in pagina and "Ver minhas comissões" in pagina
        inicio = gestora.get("/manager").text
        assert "sua comissão do mês" in inicio and "comissões do mês</span>" not in inicio
    finally:
        gestora.__exit__(None, None, None)

    sem_meta = _site("felype")
    try:
        tela = sem_meta.get(f"/comissoes?mes={MES}").text
        assert "ainda não definiu a sua meta" in tela and 'role="progressbar"' not in tela
        assert "sem percentual definido" in tela and "FEL001" in tela and "DIV001" in tela and "AMA001" not in tela
        for caminho in ("/manager", "/emissoes"):
            assert "Sua meta de" not in sem_meta.get(caminho).text
    finally:
        sem_meta.__exit__(None, None, None)

    emissor = _site("caio")
    try:
        tela = emissor.get(f"/comissoes?mes={MES}").text
        # ele emitiu a AMA002 (a venda é da Amanda): aparece como "emitiu", sem parte na venda nem lucro
        assert "AMA002" in tela and "Emitiu" in tela and "vendeu: Amanda Barros" in tela and "AMA001" not in tela
        assert "da meta de lucro" in tela and "R$ 1.000" not in tela and "Lucro (sua parte)" not in tela
        assert "10% sobre o lucro: o Administrador ou o Gestor informa o valor" in tela
        assert "sua comissão do mês" not in emissor.get("/manager").text
        assert "da meta de lucro" in emissor.get("/manager").text
    finally:
        emissor.__exit__(None, None, None)


def test_emissoes_mostra_so_as_da_pessoa_para_quem_nao_ve_as_dos_colegas(db, gestor_so_as_proprias):
    amanda, felype, caio, _ = _equipe(db)

    def localizadores(texto):
        return {loc for loc in ("AMA001", "AMA002", "DIV001", "FEL001") if f">{loc}<" in texto}

    gestora = _site("amanda")
    try:
        minhas = gestora.get("/emissoes").text
        assert localizadores(minhas) == {"AMA001", "AMA002", "DIV001"}          # emitiu ou vendeu
        assert "suas emissões no período" in minhas and "Minhas comissões" in minhas
        # sem a opção "Todas", sem o resumo da equipe e sem os filtros por pessoa
        assert "Quem vendeu no período" not in minhas and 'name="de_quem"' not in minhas
        assert "Todos os emissores" not in minhas and "Todos os vendedores" not in minhas
        # pedir "todas" na mão, buscar ou filtrar não abre as dos colegas
        assert localizadores(gestora.get("/emissoes?de_quem=todas").text) == {"AMA001", "AMA002", "DIV001"}
        assert localizadores(gestora.get("/emissoes?q=FEL001").text) == set()
        assert localizadores(gestora.get(f"/emissoes?emissor={felype.id}").text) == {"DIV001"}
        assert localizadores(gestora.get("/emissoes?programa=Smiles").text) == {"AMA001", "AMA002", "DIV001"}
        # a planilha sai com o mesmo recorte da tela
        planilha = gestora.get("/emissoes?formato=csv")
        assert planilha.status_code == 200 and "AMA001" in planilha.text and "FEL001" not in planilha.text
    finally:
        gestora.__exit__(None, None, None)

    adm = _site("admin", "admin123")
    try:
        todas = adm.get("/emissoes").text
        assert localizadores(todas) == {"AMA001", "AMA002", "DIV001", "FEL001"} and "Quem vendeu no período" in todas
        assert 'name="de_quem" value="todas"' in todas and "Comissões por vendedor" in todas
        assert localizadores(adm.get("/emissoes?de_quem=minhas").text) == set()   # o administrador não emitiu nem vendeu
        assert localizadores(adm.get(f"/emissoes?emissor={felype.id}&de_quem=todas").text) == {"DIV001", "FEL001"}
    finally:
        adm.__exit__(None, None, None)

    emissor = _site("caio")
    try:
        assert localizadores(emissor.get("/emissoes").text) == {"AMA002"}       # só a que ele emitiu
    finally:
        emissor.__exit__(None, None, None)

    db.query(Emissao).filter(Emissao.localizador.in_(["FEL001", "DIV001"])).update({"status": "cancelada"})
    db.commit()
    sem_nada = _site("felype")
    try:
        tela = sem_nada.get("/emissoes?ver=ativas").text
        assert "Nenhuma emissão sua nesse período" in tela and "Ver as de todos" not in tela
        todas = sem_nada.get("/emissoes").text               # as canceladas dela continuam na lista, marcadas
        assert "FEL001" in todas and "em-cancelada" in todas
    finally:
        sem_nada.__exit__(None, None, None)
