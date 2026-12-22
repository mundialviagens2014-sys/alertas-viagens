#!/bin/bash
# Computador virtual do MVO (e robô de bilhetes) no Mac mini da agência. Roda no Terminal do Mac, sem sudo, e pode
# rodar de novo (atualiza sem perder os logins salvos nem o certificado).
# Quem chama: o comando que o MVO gera em Configurações → Computador virtual → No Mac da agência. Ele grava
# ~/mvo-pc/.env (MVO_URL, MVO_ORIGENS, SEGREDO, REPO, REF e, com o robô, ROBO_TOKEN; com o acesso de fora da
# agência, FORA=1) e chama este arquivo.
# Compatível com o bash 3.2 do macOS.
set -Eeuo pipefail

PASTA="$HOME/mvo-pc"
cd "$PASTA"
exec > >(tee -a "$PASTA/instalacao.log") 2>&1
set -a
# shellcheck disable=SC1091
. ./.env
set +a
export PATH="/usr/local/bin:/opt/homebrew/bin:$HOME/.docker/bin:/Applications/Docker.app/Contents/Resources/bin:$PATH"
RAW="https://raw.githubusercontent.com/${REPO}/${REF}"
ETAPA="começo"
IP_LAN=""
ENDERECO=""   # https://IP:PORTA na rede da agência (a porta é a 8443: o Docker Desktop não repassa a 443 para a rede)

# ---------------------------------------------------------------- aviso ao MVO (assinado com o segredo)
json_texto() {
  local t
  t=$(printf '%s' "$1" | tr '\n\r\t' '   ' | LC_ALL=C tr -d '\000-\037')
  t=${t//\\/\\\\}
  t=${t//\"/\\\"}
  printf '%s' "$t"
}

relatar() {
  local situacao="$1" detalhe="${2:-}" endereco="$ENDERECO" corpo assinatura
  if [ ${#detalhe} -gt 600 ]; then detalhe=${detalhe:$((${#detalhe} - 600))}; fi   # os últimos 600 caracteres
  corpo=$(printf '{"situacao":"%s","etapa":"%s","detalhe":"%s","ip":"%s","endereco":"%s","versao":"%s","modo":"agencia","ts":%s}' \
    "$situacao" "$(json_texto "$ETAPA")" "$(json_texto "$detalhe")" "$IP_LAN" "$endereco" "${REF:0:12}" "$(date +%s)")
  assinatura=$(printf 'relato.%s' "$corpo" | openssl dgst -sha256 -hmac "$SEGREDO" -binary | base64 | tr '+/' '-_' | tr -d '=\n')
  curl -fsS --max-time 90 --retry 2 -X POST -H "Content-Type: application/json" -H "X-Assinatura: $assinatura" \
    --data-binary "$corpo" "${MVO_URL%/}/api/computador/relato" >/dev/null 2>&1 || echo "(não consegui avisar o MVO agora)"
}

falhou() {
  relatar falhou "Parou em: $ETAPA (linha $1). $(tail -n 4 "$PASTA/instalacao.log" | tr '\n' ' ' | cut -c1-400)"
}
trap 'falhou $LINENO' ERR

ip_da_rede() {
  local interface
  interface=$(route -n get default 2>/dev/null | awk '/interface:/ {print $2; exit}')
  ipconfig getifaddr "${interface:-en0}" 2>/dev/null || true
}

gravar_env() {  # gravar_env NOME valor (troca a linha, sem duplicar)
  { grep -v "^$1=" .env || true; if [ -n "$2" ]; then echo "$1=$2"; fi; } > .env.novo
  mv .env.novo .env
  chmod 600 .env
}

echo "=== $(date '+%d/%m/%Y %H:%M') computador virtual do MVO no Mac (versão ${REF:0:7}) ==="

ETAPA="conferir o Docker Desktop"
if ! command -v docker >/dev/null 2>&1; then
  echo "Não achei o Docker. Instale o Docker Desktop (docker.com, Download para Mac), abra uma vez e rode o comando de novo."
  false
fi
if ! docker info >/dev/null 2>&1; then
  echo "Abrindo o Docker Desktop…"
  open -a Docker || true
  for _ in $(seq 1 60); do
    if docker info >/dev/null 2>&1; then break; fi
    sleep 3
  done
  if ! docker info >/dev/null 2>&1; then
    echo "O Docker Desktop não abriu. Abra ele pelo Launchpad e rode o comando de novo."
    false
  fi
fi

ETAPA="descobrir o endereço do Mac na rede da agência"
IP_LAN=$(ip_da_rede)
case "$IP_LAN" in
  10.*|192.168.*|172.1[6-9].*|172.2[0-9].*|172.3[0-1].*) ;;
  *) echo "Não achei o IP do Mac na rede da agência (achei: '${IP_LAN}'). Ligue o Mac no cabo ou no Wi-Fi da agência."
     false ;;
esac
gravar_env IP_LAN "$IP_LAN"
PORTA_LAN="${PORTA_LAN:-8443}"
case "$PORTA_LAN" in ''|*[!0-9]*) PORTA_LAN=8443 ;; esac
gravar_env PORTA_LAN "$PORTA_LAN"
gravar_env PASTA "$PASTA"   # o gerente monta o perfil de cada pessoa por este caminho do Mac
LIMITE_GB="${LIMITE_GB:-30}"
case "$LIMITE_GB" in ''|*[!0-9]*) LIMITE_GB=30 ;; esac
gravar_env LIMITE_GB "$LIMITE_GB"   # teto de memória e de disco dos computadores virtuais
MAXIMO="${MAXIMO:-6}"
case "$MAXIMO" in ''|*[!0-9]*) MAXIMO=6 ;; esac
gravar_env MAXIMO "$MAXIMO"   # computadores ligados ao mesmo tempo (uma pessoa em cada)
ENDERECO="https://$IP_LAN"
if [ "$PORTA_LAN" != 443 ]; then ENDERECO="$ENDERECO:$PORTA_LAN"; fi
echo "Endereço na rede da agência: $ENDERECO"
relatar instalando "Começou a instalar no Mac"

ETAPA="baixar os arquivos do MVO"
mkdir -p robo/perfil-chrome navegador navegadores extensao caddy/dados caddy/config raiz
baixar() {
  curl -fsSL --retry 5 --retry-delay 5 "$RAW/$1" -o "$2.novo"
  mv "$2.novo" "$2"
  chmod 644 "$2"
}
baixar vm/porteiro.py porteiro.py
baixar vm/gerente.py gerente.py
baixar vm/chromium-politicas.json chromium-politicas.json
# a extensão "Enviar reserva ao MVO" (o config.json, com a chave desta máquina, quem grava é o porteiro)
for arquivo in manifest.json fundo-3.js icone.png contas.js sem-camera.js biometria-qr.js jsqr.js qr-cliente.js; do
  baixar "vm/extensao/$arquivo" "extensao/$arquivo"
done
baixar vm/mac/docker-compose.yml docker-compose.yml
baixar vm/mac/Caddyfile Caddyfile
baixar vm/mac/atualizar-ip.sh atualizar-ip.sh
baixar vm/mac/reiniciador.py reiniciador.py
baixar vm/mac/raiz.cnf raiz/raiz.cnf
baixar vm/mac/Dockerfile.robo robo/Dockerfile
for arquivo in robo_reservas.py companhias.py leitura.py; do
  baixar "robo/$arquivo" "robo/$arquivo"
done
chmod 755 atualizar-ip.sh
printf 'perfil-chrome\n' > robo/.dockerignore

ETAPA="criar o certificado da rede da agência"
if [ ! -s raiz/raiz.crt ] || [ ! -s raiz/raiz.key ]; then
  docker run --rm -v "$PASTA/raiz:/raiz" python:3.12-alpine sh -c \
    'apk add --no-cache -q openssl >/dev/null && openssl req -x509 -newkey rsa:2048 -nodes -sha256 -days 3650 -config /raiz/raiz.cnf -keyout /raiz/raiz.key -out /raiz/raiz.crt'
  chmod 600 raiz/raiz.key
  echo "Certificado novo criado: cada computador da equipe instala uma vez (o MVO mostra como)."
fi

ETAPA="robô de bilhetes e acesso de fora"
PERFIS=""
if [ -n "${ROBO_TOKEN:-}" ]; then
  PERFIS="robo"
  echo "Robô de bilhetes: ligado."
fi
TUNEL=""
if [ "${FORA:-}" = "1" ]; then   # túnel grátis da Cloudflare, sem conta: nada a instalar nos computadores de fora
  PERFIS="${PERFIS:+$PERFIS,}fora"
  TUNEL="http://tunel:2000"
  echo "Acesso de fora da agência: ligado (túnel grátis da Cloudflare)."
fi
gravar_env COMPOSE_PROFILES "$PERFIS"
gravar_env TUNEL "$TUNEL"
export COMPOSE_PROFILES="$PERFIS" TUNEL   # vale o que foi escolhido agora, não o que veio do .env antigo

ETAPA="baixar e ligar (na primeira vez leva alguns minutos)"
docker compose pull --ignore-buildable -q
docker pull -q lscr.io/linuxserver/chromium:latest >/dev/null   # a imagem dos computadores (o gerente não baixa)
docker compose up -d --build --remove-orphans
if [ "${FORA:-}" != "1" ]; then   # sem acesso de fora: o túnel (se estava ligado) para, e o MVO esquece o endereço
  docker compose --profile fora rm -sf tunel >/dev/null 2>&1 || true
fi

ETAPA="atualizar o IP sozinho"
PLIST="$HOME/Library/LaunchAgents/com.mundialviagens.mvo-pc.plist"
mkdir -p "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<FIM
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.mundialviagens.mvo-pc</string>
  <key>ProgramArguments</key><array><string>/bin/bash</string><string>$PASTA/atualizar-ip.sh</string></array>
  <key>StartInterval</key><integer>300</integer>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>$PASTA/atualizar-ip.log</string>
  <key>StandardErrorPath</key><string>$PASTA/atualizar-ip.log</string>
</dict>
</plist>
FIM
launchctl unload "$PLIST" 2>/dev/null || true
launchctl load -w "$PLIST" || echo "(não consegui ligar o atualizador de IP agora: ele liga sozinho no próximo login do Mac)"

# o mesmo caminho dos PCs da agência: pelo IP do Mac na rede (não pelo 127.0.0.1)
ETAPA="conferir o endereço $ENDERECO pela rede"
LAN_OK=""
for _ in $(seq 1 36); do
  if curl -fsSk --max-time 10 "$ENDERECO/mvo-saude" >/dev/null 2>&1; then LAN_OK=1; break; fi
  sleep 5
done

# de fora: o túnel ganha um endereço …trycloudflare.com ao ligar (o porteiro avisa o MVO). Confere pela internet.
ENDERECO_FORA=""
FORA_TEXTO=""
if [ "${FORA:-}" = "1" ]; then
  ETAPA="conferir o acesso de fora da agência"
  nome=""
  codigo=""
  for _ in $(seq 1 24); do
    resposta=$(docker compose exec -T porteiro wget -qO- -T 5 http://tunel:2000/quicktunnel 2>/dev/null || true)
    nome=$(printf '%s' "$resposta" | sed -n 's/.*"hostname": *"\([a-z0-9.-]*\)".*/\1/p')
    if [ -n "$nome" ]; then
      codigo=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 10 "https://$nome/mvo-saude" 2>/dev/null || true)
      if [ "$codigo" = 200 ]; then
        ENDERECO_FORA="https://$nome"
        break
      fi
    fi
    sleep 5
  done
  if [ -n "$ENDERECO_FORA" ]; then
    FORA_TEXTO=" De fora da agência: $ENDERECO_FORA (muda quando o Mac reinicia; o MVO acompanha sozinho)."
  else
    FORA_TEXTO=" O acesso de fora ainda não respondeu (túnel: ${nome:-sem endereço}; resposta: ${codigo:-nenhuma}): o Mac continua tentando sozinho e avisa o MVO quando ligar."
    echo "Últimas linhas do túnel:"
    docker compose logs --no-color --tail 8 tunel 2>/dev/null || true
  fi
fi

if [ -n "$LAN_OK" ]; then
  echo "=== pronto: $ENDERECO ==="
  if [ -n "$ENDERECO_FORA" ]; then echo "=== de fora da agência: $ENDERECO_FORA ==="; fi
  if [ -z "$ENDERECO_FORA" ] && [ -n "$FORA_TEXTO" ]; then echo "${FORA_TEXTO# }"; fi
  relatar pronto "Instalado no Mac. Endereço na rede da agência: $ENDERECO.$FORA_TEXTO"
  exit 0
fi
ETAPA="conferir o endereço $ENDERECO pela rede"
if curl -fsSk --max-time 10 -H "Host: $IP_LAN" "https://127.0.0.1:$PORTA_LAN/mvo-saude" >/dev/null 2>&1; then
  aviso="Ligou, mas $ENDERECO não responde pela rede (pelo próprio Mac, no 127.0.0.1, responde). No Mac: Ajustes do Sistema → Rede → Firewall → Opções: desligue \"Bloquear todas as conexões de entrada\"; Privacidade e Segurança → Rede Local: ligue o Docker. Se o Mac perguntar se o Docker pode receber conexões, clique em Permitir. Depois feche e abra o Docker Desktop e rode o comando de novo."
else
  aviso="Instalei, mas o computador virtual não respondeu nem no próprio Mac. Situação: $(docker compose ps -a --format '{{.Service}}={{.State}}' 2>/dev/null | tr '\n' ' ' || true)"
fi
echo "$aviso"
if [ -n "$ENDERECO_FORA" ]; then echo "(De fora da agência ele abre: $ENDERECO_FORA)"; fi
relatar falhou "$aviso$FORA_TEXTO"
exit 1
