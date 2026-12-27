"""Execução das coletas: manual (botão no site / linha de comando) ou agendada."""
import logging
import threading
from datetime import datetime, timezone

from .config import settings
from .database import SessionLocal

log = logging.getLogger(__name__)
_trava = threading.Lock()  # uma coleta de cada vez
# a sessão do Telegram não aceita dois acessos ao mesmo tempo: leitura das promoções, lista de grupos e o robô de
# venda de milhas se revezam por esta trava (o robô não espera o Google Flights nem o site)
_trava_telegram = threading.Lock()
ultima_execucao: dict[str, dict] = {}


def executar(fonte: str, reler: bool = False, so_canal: int | None = None) -> dict:
    """Roda um coletor ('telegram' ou 'google_flights') e devolve o resumo."""
    from . import formulario
    from .collectors import google_flights, site_agencia, telegram

    coletor = {
        "site": site_agencia.coletar,
        "telegram": lambda db: telegram.coletar(db, reler=reler, so_canal=so_canal),
        "google_flights": google_flights.coletar,
        "formulario": formulario.sincronizar,
    }[fonte]
    if not _trava.acquire(blocking=False):
        return {"erro": "Já existe uma coleta em andamento. Tente de novo em instantes."}
    com_telegram = fonte == "telegram"
    if com_telegram and not _trava_telegram.acquire(timeout=60):
        _trava.release()
        return {"erro": "O Telegram está ocupado com o robô de venda de milhas. Tente de novo em instantes."}
    db = SessionLocal()
    try:
        resumo = coletor(db)
    except Exception as erro:  # mostra o motivo na tela em vez de derrubar o site
        log.exception("Falha na coleta %s", fonte)
        resumo = {"erro": str(erro)}
    finally:
        db.close()
        if com_telegram:
            _trava_telegram.release()
        _trava.release()
    resumo["em"] = datetime.now().strftime("%d/%m %H:%M")
    ultima_execucao[fonte] = resumo
    return resumo


def trava_telegram(funcao):
    """Roda algo com a sessão do Telegram (ex.: desconectar uma conta) sem atrapalhar uma leitura em andamento.
    Devolve False se o Telegram ficou ocupado por mais de 60 segundos."""
    if not _trava_telegram.acquire(timeout=60):
        return False
    try:
        return funcao()
    finally:
        _trava_telegram.release()


def listar_grupos_telegram() -> list[dict]:
    """Grupos da conta do Telegram (usa a trava do Telegram: a sessão não aceita dois acessos)."""
    from .collectors import telegram

    if not _trava_telegram.acquire(timeout=60):
        raise RuntimeError("Uma leitura do Telegram está em andamento. Tente de novo em instantes.")
    try:
        return telegram.listar_grupos()
    finally:
        _trava_telegram.release()


def _sincronizar_formulario_se_configurado() -> None:
    from .formulario import configurado

    with SessionLocal() as db:
        if not configurado(db):
            return
    executar("formulario")


def _atualizar_saldos_do_dia() -> int:
    from .mvo.contas import recalcular_vencidos
    from .servicos import limpar_imagens_antigas

    from .instagram.carrosseis import limpar as limpar_carrosseis
    from .propostas.servico import limpar_imagens as limpar_imagens_propostas
    from .instagram.posts import limpar_imagens

    with SessionLocal() as db:
        refeitas = recalcular_vencidos(db)
        apagadas = limpar_imagens_antigas(db)
        apagadas += limpar_imagens(db)
        db.flush()
        apagadas += limpar_carrosseis(db)
        apagadas += limpar_imagens_propostas(db)
        db.commit()
    if refeitas:
        log.info("Saldos atualizados com lançamentos do dia: %s conta(s)", refeitas)
    if apagadas:
        log.info("Imagens de promoções antigas apagadas: %s", apagadas)
    return refeitas


def _enviar_whatsapp_automatico() -> None:
    """Envio automático pela API da Meta (quando ligado em Configurações → WhatsApp automático)."""
    from . import whatsapp_api

    if not settings.site_url:
        return  # sem SITE_URL não dá para montar o link da página do cliente que vai na mensagem
    with SessionLocal() as db:
        if not whatsapp_api.automatico_ligado(db):
            return
        try:
            resumo = whatsapp_api.enviar_pendentes(db, settings.site_url)
        except Exception:
            log.exception("Falha no envio automático pelo WhatsApp")
            return
    if resumo["promocoes"] or resumo["confirmacoes"] or resumo["falhas"]:
        log.info("WhatsApp automático: %s promoções, %s confirmações, %s falhas, %s para depois",
                 resumo["promocoes"], resumo["confirmacoes"], resumo["falhas"], resumo["pulados"])
    ultima_execucao["whatsapp_api"] = {**resumo, "em": datetime.now().strftime("%d/%m %H:%M")}


def _instagram() -> None:
    """Instagram: posts agendados, o automático nos horários de Configurações → Instagram e as fotos dos destinos."""
    from .instagram import automatico

    with SessionLocal() as db:
        try:
            resumo = automatico.rodar(db, settings.site_url)
        except Exception:
            log.exception("Falha no Instagram automático")
            return
    if resumo["criados"] or resumo["publicados"] or resumo["falhas"]:
        log.info("Instagram: %s artes, %s publicadas, %s falhas", resumo["criados"], resumo["publicados"], resumo["falhas"])
    ultima_execucao["instagram"] = {**resumo, "em": datetime.now().strftime("%d/%m %H:%M")}


def _venda_milhas() -> None:
    """Robô de venda de milhas: responde os pedidos de compra nos grupos do Telegram e avisa quem quer comprar.
    A cada 30 segundos. Se a leitura das promoções estiver com o Telegram, é ela que roda o robô no meio da leitura
    (com a mesma conexão), então a resposta não espera a leitura acabar."""
    from .collectors import telegram_vendas
    from .mvo import venda_milhas

    with SessionLocal() as db:
        pronto = venda_milhas.pronto_para_rodar(db)
        if not pronto and not venda_milhas.tem_pendentes(db):  # desligado, mas com resposta do MVO: só manda
            return
    if not _trava_telegram.acquire(blocking=False):
        return
    try:
        with SessionLocal() as db:
            resumo = telegram_vendas.rodar(db, so_envios=not pronto)
    except Exception as erro:
        log.exception("Falha no robô de venda de milhas")
        resumo = {"erro": str(erro)}
        with SessionLocal() as db:
            venda_milhas.guardar_rodada(db, {"erros": [str(erro)[:300]]})
    finally:
        _trava_telegram.release()
    if resumo.get("respondidas") or resumo.get("interessados"):
        log.info("Venda de milhas: %s respostas, %s interessados", resumo.get("respondidas"), resumo.get("interessados"))
    ultima_execucao["venda_milhas"] = {**resumo, "em": datetime.now().strftime("%d/%m %H:%M")}
    if resumo.get("interessados"):  # alguém quer comprar: o celular avisa já, sem esperar a próxima passada
        _avisos_nos_aparelhos()


def _avisos_nos_aparelhos() -> None:
    """Avisos de quem quer comprar milhas no celular e no computador, mesmo com o MVO fechado (Web Push)."""
    from .mvo import avisos_aparelho

    with SessionLocal() as db:
        try:
            resumo = avisos_aparelho.enviar_novos(db)
        except Exception:
            log.exception("Falha ao mandar os avisos de compradores para os aparelhos")
            return
    if resumo["enviados"] or resumo["falhas"]:
        log.info("Avisos nos aparelhos: %s enviados, %s falhas", resumo["enviados"], resumo["falhas"])


def _classificar_respostas_whatsapp() -> None:
    """CRM: dá intenção (interesse, dúvida, recusa...) às respostas novas dos clientes, pela IA quando houver cota."""
    from . import crm, ia

    with SessionLocal() as db:
        try:
            resumo = crm.classificar_pendentes(db, limite=10, usar_ia=ia.configurada())
        except Exception:
            log.exception("Falha ao classificar respostas do WhatsApp")
            return
    if resumo["ia"] or resumo["regras"]:
        log.info("Respostas do WhatsApp classificadas: %s pelas regras, %s pela IA", resumo["regras"], resumo["ia"])


def _google_se_for_hora():
    """Coleta automática do Google Flights: o intervalo, a quantidade e o horário vêm de Configurações."""
    from .collectors import google_flights

    with SessionLocal() as db:
        try:
            if not google_flights.na_hora(db):
                return
        except Exception:
            log.exception("Falha ao ler a agenda do Google Flights")
            return
    executar("google_flights")


_agendador = None  # o agendador do site (para adiantar o robô quando alguém responde um comprador pelo MVO)


def adiantar_venda_milhas() -> bool:
    """Roda o robô de venda de milhas já (a mensagem escrita no MVO sai em segundos, sem esperar a próxima rodada).
    Se a leitura das promoções estiver com o Telegram, é ela que manda, no meio da leitura."""
    if _agendador is None:
        return False
    try:
        _agendador.modify_job("venda_milhas", next_run_time=datetime.now(timezone.utc))
        return True
    except Exception:  # sem o robô agendado (sem Telegram configurado)
        return False


def telegram_vendas_intervalo() -> int:
    from .collectors.telegram_vendas import INTERVALO_SEGUNDOS

    return INTERVALO_SEGUNDOS


def _stone_arquivos() -> int:
    """Pede à Stone o arquivo de Pix dos dias que ainda não chegaram (a Stone gera depois das 3h); o aviso com o link
    chega no webhook e os comprovantes que esperavam são conferidos."""
    from .mvo import stone_arquivo

    with SessionLocal() as db:
        pedidos = stone_arquivo.pedir_pendentes(db)
        db.commit()
    return len(pedidos)


def _inter_extrato() -> int:
    """Puxa do Banco Inter as entradas dos últimos dias para a Conferência (se a integração tiver o extrato)."""
    from .mvo import conferencia_ano

    with SessionLocal() as db:
        novas = conferencia_ano.puxar_inter_do_dia(db)
        db.commit()
    return novas


def _reconferir_pix() -> int:
    """De 15 em 15 minutos: os comprovantes das últimas 24 horas que o banco ainda não tinha achado."""
    from .mvo import financeiro

    with SessionLocal() as db:
        achados = financeiro.reconferir_recentes(db)
        db.commit()
    return achados


def _checkins_robo() -> int:
    """De 10 em 10 minutos: os voos com check-in aberto entram na fila do robô de reservas, e as respostas dele
    são conferidas com as emissões (app/mvo/checkins.py)."""
    from .mvo import checkins

    with SessionLocal() as db:
        lidos = checkins.conferir_resultados(db)
        pedidos = checkins.pedir_verificacoes(db)
        db.commit()
    return lidos + pedidos


def iniciar_agendador():
    """Agenda as coletas dentro do processo do site (COLETA_AUTOMATICA=true)."""
    from apscheduler.schedulers.background import BackgroundScheduler

    agendador = BackgroundScheduler(timezone="America/Sao_Paulo")
    from .desempenho import ligar_no_agendador

    ligar_no_agendador(agendador)  # quanto dura cada tarefa (/saude?detalhe=1)
    agora = datetime.now(timezone.utc)  # com fuso: "agora" sem fuso era lido como horário de Brasília (3h depois)
    if settings.telegram_api_id:
        agendador.add_job(executar, "interval", args=["telegram"], minutes=settings.intervalo_telegram_min,
                          next_run_time=agora, id="telegram", max_instances=1, coalesce=True)
        agendador.add_job(_venda_milhas, "interval", seconds=telegram_vendas_intervalo(), id="venda_milhas",
                          max_instances=1, coalesce=True)
        agendador.add_job(_avisos_nos_aparelhos, "interval", seconds=20, id="avisos_aparelhos", max_instances=1,
                          coalesce=True)
    if settings.serpapi_key:
        agendador.add_job(_google_se_for_hora, "interval", minutes=5, id="google_flights", max_instances=1, coalesce=True)
    if settings.site_firebase_projeto:
        agendador.add_job(executar, "interval", args=["site"], minutes=settings.intervalo_site_min,
                          next_run_time=agora, id="site", max_instances=1, coalesce=True)
    agendador.add_job(_sincronizar_formulario_se_configurado, "interval", minutes=settings.intervalo_formulario_min,
                      next_run_time=agora, id="formulario", max_instances=1, coalesce=True)
    agendador.add_job(_enviar_whatsapp_automatico, "interval", minutes=settings.intervalo_whatsapp_api_min,
                      id="whatsapp_api", max_instances=1, coalesce=True)
    agendador.add_job(_classificar_respostas_whatsapp, "interval", minutes=5, id="crm_intencoes", max_instances=1,
                      coalesce=True)
    agendador.add_job(_instagram, "interval", minutes=5, id="instagram", max_instances=1, coalesce=True)
    # pontos com data futura (ex.: bônus que cai no dia 15) entram no saldo na data
    agendador.add_job(_atualizar_saldos_do_dia, "cron", hour=0, minute=5, id="saldos", max_instances=1, coalesce=True)
    # Pix da Stone (API de Conciliação): o arquivo do dia anterior fica pronto depois das 3h; tenta de hora em hora
    agendador.add_job(_stone_arquivos, "cron", hour="3-12", minute=20, id="stone_pix", max_instances=1, coalesce=True)
    agendador.add_job(_inter_extrato, "cron", hour="6,12,18", minute=40, id="inter_extrato", max_instances=1, coalesce=True)
    agendador.add_job(_reconferir_pix, "interval", minutes=15, id="reconferir_pix", max_instances=1, coalesce=True)
    agendador.add_job(_checkins_robo, "interval", minutes=10, id="checkins_robo", max_instances=1, coalesce=True)
    agendador.start()
    global _agendador
    _agendador = agendador
    log.info("Coleta automática ligada: %s", [j.id for j in agendador.get_jobs()])
    return agendador
