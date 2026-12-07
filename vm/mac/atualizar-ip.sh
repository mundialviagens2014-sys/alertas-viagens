#!/bin/bash
# Computador virtual do MVO no Mac: roda a cada 5 minutos (LaunchAgent com.mundialviagens.mvo-pc).
# Se o IP do Mac na rede da agência mudou, grava o novo e religa com o endereço novo (o porteiro avisa o MVO, que
# passa a abrir o endereço certo). E garante que tudo está de pé depois de o Mac reiniciar.
PASTA="$HOME/mvo-pc"
cd "$PASTA" || exit 0
export PATH="/usr/local/bin:/opt/homebrew/bin:$HOME/.docker/bin:/Applications/Docker.app/Contents/Resources/bin:$PATH"
docker info >/dev/null 2>&1 || exit 0   # o Docker Desktop ainda está abrindo: tenta de novo daqui a 5 minutos

interface=$(route -n get default 2>/dev/null | awk '/interface:/ {print $2; exit}')
ip=$(ipconfig getifaddr "${interface:-en0}" 2>/dev/null || true)
case "$ip" in
  10.*|192.168.*|172.1[6-9].*|172.2[0-9].*|172.3[0-1].*) ;;
  *) exit 0 ;;   # sem rede agora
esac

atual=$(grep '^IP_LAN=' .env | head -n 1 | cut -d= -f2)
if [ "$ip" != "$atual" ]; then
  echo "$(date '+%d/%m %H:%M') IP do Mac mudou: ${atual:-?} -> $ip"
  { grep -v '^IP_LAN=' .env; echo "IP_LAN=$ip"; } > .env.novo && mv .env.novo .env && chmod 600 .env
fi
docker compose up -d >/dev/null 2>&1 || echo "$(date '+%d/%m %H:%M') não consegui ligar (docker compose up)"
