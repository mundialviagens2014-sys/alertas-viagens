"""Bilhetes por e-mail: a confirmação que a companhia manda vira bilhete pronto, sem ninguém clicar.

Quem emite põe um e-mail da agência (um Gmail) como contato da reserva. Nesse Gmail roda um Google Apps Script
(grátis, nos servidores do Google) que, a cada 5 minutos, procura e-mails novos da LATAM, GOL/Smiles e Azul e manda o
texto para o MVO (/api/email/reserva). O MVO descarta o que não parece reserva (promoções) sem gastar a IA, lê o
resto com a IA (como o print) e deixa o bilhete pronto em Bilhetes, ligado à emissão pelo localizador.

O script leva um token (o banco guarda só o hash, como o do robô): gerar um novo desliga o anterior.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from ..servicos import gravar_estado, ler_estado

CHAVE_TOKEN = "email_bilhetes:token_hash"
CHAVE_VISTO = "email_bilhetes:visto_em"
CHAVE_ULTIMO = "email_bilhetes:ultimo"
ONLINE = timedelta(minutes=20)  # o script passa a cada 5 minutos
INTERVALO_MINUTOS = 5
# remetentes das companhias (o script só olha estes; o MVO ainda confere se é reserva)
REMETENTES = ("latam.com", "latamairlines.com", "latampass.com", "voegol.com.br", "smiles.com.br",
              "voeazul.com.br", "tudoazul.com.br", "azullinhasaereas.com.br")

_VOO = re.compile(r"\b(?:LA|JJ|G3|AD|TP|AV|CM|AA|UA|DL|AF|KL|IB|UX|AR|H2|2Z)\s?-?\d{2,4}\b")
_PALAVRAS = ("localizador", "codigo da reserva", "codigo de reserva", "código da reserva", "código de reserva",
             "reserva confirmada", "sua reserva", "itinerario", "itinerário", "cartao de embarque",
             "cartão de embarque", "booking", "check-in", "compra confirmada", "emissão", "e-ticket", "bilhete")


def _hash(texto: str) -> str:
    return hashlib.sha256(texto.encode()).hexdigest()


def gerar_token(db: Session) -> str:
    token = "mvo_email_" + secrets.token_urlsafe(32)
    gravar_estado(db, CHAVE_TOKEN, _hash(token))
    db.commit()
    return token


def token_valido(db: Session, token: str | None) -> bool:
    guardado = ler_estado(db, CHAVE_TOKEN)
    return bool(token and guardado and secrets.compare_digest(_hash(token), guardado))


def desligar(db: Session) -> None:
    for chave in (CHAVE_TOKEN, CHAVE_VISTO, CHAVE_ULTIMO):
        gravar_estado(db, chave, "")
    db.commit()


def marcar_visto(db: Session) -> None:
    gravar_estado(db, CHAVE_VISTO, datetime.now().isoformat(timespec="seconds"))


def lembrar_ultimo(db: Session, localizador: str, companhia: str) -> None:
    gravar_estado(db, CHAVE_ULTIMO, json.dumps({"localizador": localizador, "companhia": companhia,
                                                "em": datetime.now().isoformat(timespec="seconds")}))


def situacao(db: Session) -> dict:
    configurado = bool(ler_estado(db, CHAVE_TOKEN))
    try:
        visto = datetime.fromisoformat(ler_estado(db, CHAVE_VISTO) or "")
    except ValueError:
        visto = None
    try:
        ultimo = json.loads(ler_estado(db, CHAVE_ULTIMO) or "null")
        if isinstance(ultimo, dict):
            ultimo["em"] = datetime.fromisoformat(ultimo.get("em", ""))
        else:
            ultimo = None
    except (ValueError, TypeError):
        ultimo = None
    online = bool(configurado and visto and datetime.now() - visto < ONLINE)
    if not configurado:
        texto, cor = "não configurado", "off"
    elif online:
        texto, cor = f"lendo o e-mail · {visto:%H:%M}", "ok"
    elif visto:
        texto, cor = f"sem notícias desde {visto:%d/%m %H:%M}", "revisar"
    else:
        texto, cor = "esperando o script do Gmail", "revisar"
    return {"configurado": configurado, "online": online, "visto": visto, "ultimo": ultimo, "texto": texto,
            "cor": cor}


def parece_reserva(texto: str) -> bool:
    """Filtro barato antes da IA: tem número de voo e alguma palavra de reserva (promoção e newsletter não passam)."""
    if not texto or not _VOO.search(texto.upper()):
        return False
    minusculo = texto.lower()
    return any(p in minusculo for p in _PALAVRAS)


def tentar_de_novo(mensagem: str) -> bool:
    """Falha passageira (cota da IA, IA ocupada, rede): o script manda o mesmo e-mail na próxima passada."""
    texto = (mensagem or "").lower()
    return any(p in texto for p in ("cota", "demorou", "tente de novo", "gemini_api_key"))


def script_gmail(mvo_url: str, token: str) -> str:
    """O Google Apps Script que se cola no Gmail da agência (script.google.com)."""
    busca = "from:(" + " OR ".join(REMETENTES) + ") newer_than:3d"
    return f"""// Bilhetes por e-mail · MVO
// Lê, no Gmail, os e-mails de confirmação da LATAM, GOL/Smiles e Azul e manda para o MVO gerar o bilhete.
// Como instalar: cole tudo em script.google.com (com a conta do Gmail da agência), salve, escolha a função
// "instalar" e clique em Executar. Autorize o acesso. Depois disso roda sozinho a cada {INTERVALO_MINUTOS} minutos.
// Tem o token do MVO: não mande este texto por WhatsApp nem e-mail.

const MVO_URL = {json.dumps(mvo_url.rstrip("/"))};
const MVO_TOKEN = {json.dumps(token)};
const BUSCA = {json.dumps(busca)};

function instalar() {{
  ScriptApp.getProjectTriggers().forEach(function (t) {{ ScriptApp.deleteTrigger(t); }});
  ScriptApp.newTrigger("verificar").timeBased().everyMinutes({INTERVALO_MINUTOS}).create();
  verificar();
}}

function chamar_(caminho, dados) {{
  return UrlFetchApp.fetch(MVO_URL + caminho, {{
    method: "post", contentType: "application/json", muteHttpExceptions: true,
    headers: {{ "X-Mvo-Chave": MVO_TOKEN }}, payload: JSON.stringify(dados || {{}})
  }});
}}

function verificar() {{
  const props = PropertiesService.getScriptProperties();
  const vistos = JSON.parse(props.getProperty("vistos") || "[]");
  const resposta = chamar_("/api/email/ping", {{}});
  if (resposta.getResponseCode() === 403) throw new Error("O MVO recusou o token: gere o script de novo no MVO.");
  const conversas = GmailApp.search(BUSCA, 0, 30);
  conversas.forEach(function (conversa) {{
    conversa.getMessages().forEach(function (msg) {{
      const id = msg.getId();
      if (vistos.indexOf(id) >= 0) return;
      const r = chamar_("/api/email/reserva", {{
        id: id, assunto: msg.getSubject(), de: msg.getFrom(), data: msg.getDate().toISOString(),
        texto: msg.getPlainBody().slice(0, 60000)
      }});
      const codigo = r.getResponseCode();
      if (codigo === 403) throw new Error("O MVO recusou o token: gere o script de novo no MVO.");
      if (codigo === 200) vistos.push(id);  // 503 e falhas de rede: tenta de novo na próxima passada
    }});
  }});
  props.setProperty("vistos", JSON.stringify(vistos.slice(-400)));
}}
"""
