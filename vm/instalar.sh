#!/bin/bash
# Computador virtual do MVO · instalação na máquina (Ubuntu na Oracle Cloud). Roda como root e pode rodar de novo.
# Quem chama: o script de inicialização que o MVO gera (Configurações → Computador virtual), colado na Oracle ao
# criar a máquina. Ele grava /opt/mvo-pc/.env (MVO_URL, MVO_ORIGENS, DOMINIO_BASE, SEGREDO, REPO, REF) e relatar.py.
set -Eeuo pipefail

PASTA=/opt/mvo-pc
cd "$PASTA"
exec > >(tee -a "$PASTA/instalacao.log") 2>&1
set -a
# shellcheck disable=SC1091
. ./.env
set +a
umask 022
export ETAPA="começo" ENDERECO="" IP_PUBLICO="${IP_PUBLICO:-}"
RAW="https://raw.githubusercontent.com/${REPO}/${REF}/vm"

avisar() { python3 "$PASTA/relatar.py" "$@" || true; }
falhou() {
  local linha="$1"
  avisar falhou "Parou em: $ETAPA (linha $linha). $(tail -n 4 "$PASTA/instalacao.log" | tr '\n' ' ' | cut -c1-450)"
}
trap 'falhou $LINENO' ERR

echo "=== $(date '+%d/%m/%Y %H:%M') instalando o computador virtual do MVO (versão ${REF:0:7}) ==="
avisar instalando "Começou a instalar"

ETAPA="esperar o Ubuntu terminar as atualizações"
# na primeira vez que liga, o Ubuntu atualiza sozinho e segura o apt: os comandos esperam até 10 minutos
echo 'DPkg::Lock::Timeout "600";' > /etc/apt/apt.conf.d/99mvo-esperar

ETAPA="memória extra (swap)"
if ! swapon --show | grep -q .; then
  fallocate -l 4G /swapfile
  chmod 600 /swapfile
  mkswap /swapfile
  swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

ETAPA="firewall da máquina (portas 443 e 80)"
# o Ubuntu da Oracle vem com o firewall fechado para tudo menos SSH: abre antes da regra que recusa o resto
for porta in 443 80; do
  if ! iptables -C INPUT -p tcp --dport "$porta" -j ACCEPT 2>/dev/null; then
    linha=$(iptables -L INPUT --line-numbers -n | awk '$2 == "REJECT" {print $1; exit}')
    if [ -n "$linha" ]; then
      iptables -I INPUT "$linha" -p tcp --dport "$porta" -j ACCEPT
    else
      iptables -A INPUT -p tcp --dport "$porta" -j ACCEPT
    fi
  fi
done
if command -v netfilter-persistent >/dev/null; then netfilter-persistent save; fi

ETAPA="instalar o Docker"
if ! command -v docker >/dev/null; then
  curl -fsSL --retry 5 --retry-delay 10 https://get.docker.com -o /tmp/instalar-docker.sh
  sh /tmp/instalar-docker.sh
fi
systemctl enable --now docker

ETAPA="baixar os arquivos do computador virtual"
for arquivo in docker-compose.yml Caddyfile porteiro.py gerente.py chromium-politicas.json; do
  curl -fsSL --retry 5 --retry-delay 10 "$RAW/$arquivo" -o "$arquivo.novo"
  mv "$arquivo.novo" "$arquivo"
  chmod 644 "$arquivo"
done
mkdir -p navegador navegadores extensao caddy/dados caddy/config
# a extensão "Enviar reserva ao MVO" (o config.json, com a chave desta máquina, quem grava é o porteiro)
for arquivo in manifest.json fundo-3.js icone.png contas.js sem-camera.js biometria-qr.js jsqr.js qr-cliente.js; do
  curl -fsSL --retry 5 --retry-delay 10 "$RAW/extensao/$arquivo" -o "extensao/$arquivo.novo"
  mv "extensao/$arquivo.novo" "extensao/$arquivo"
  chmod 644 "extensao/$arquivo"
done

ETAPA="descobrir o endereço público"
IP_PUBLICO=$(curl -fsS --max-time 10 https://api.ipify.org || curl -fsS --max-time 10 https://ifconfig.me || true)
if ! [[ "$IP_PUBLICO" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]]; then
  echo "Não consegui descobrir o IP público da máquina."
  false
fi
DOMINIO_SSLIP="${IP_PUBLICO//./-}.sslip.io"
ENDERECO="https://$DOMINIO_SSLIP"
sed -i '/^IP_PUBLICO=/d; /^DOMINIO_SSLIP=/d' .env
printf 'IP_PUBLICO=%s\nDOMINIO_SSLIP=%s\n' "$IP_PUBLICO" "$DOMINIO_SSLIP" >> .env
export IP_PUBLICO DOMINIO_SSLIP ENDERECO
echo "Endereço: $ENDERECO (IP $IP_PUBLICO)"

ETAPA="baixar o navegador (alguns minutos)"
docker compose pull -q
# o navegador de cada pessoa é ligado pelo gerente (não está no docker-compose): baixa aqui, e cada computador
# desligado volta já na versão nova
docker pull -q lscr.io/linuxserver/chromium:latest

ETAPA="ligar o computador virtual"
docker compose up -d --remove-orphans

ETAPA="conferir o endereço de fora (porta 443)"
# o primeiro acesso pede o certificado HTTPS (Let's Encrypt): dá alguns segundos
for _ in $(seq 1 24); do
  if curl -fsS --max-time 20 "$ENDERECO/mvo-saude" >/dev/null 2>&1; then
    echo "=== pronto: $ENDERECO ==="
    avisar pronto "Instalado e respondendo em $ENDERECO"
    exit 0
  fi
  sleep 10
done
echo "Tudo instalado, mas $ENDERECO não respondeu: confira se a porta 443 está liberada na Oracle (lista de segurança)."
avisar aguardando_porta "Tudo instalado, mas o endereço não respondeu daqui de dentro. Se o MVO não mostrar 'ligado' em alguns minutos, libere a porta 443 na lista de segurança da Oracle: depois disso funciona sozinho."
