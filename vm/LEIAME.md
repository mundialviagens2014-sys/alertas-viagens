# Computador virtual do MVO

Um navegador (Chromium) numa máquina da Oracle Cloud, com endereço fixo, que a equipe abre de dentro do MVO
(Manager → Computador virtual). Serve para entrar nas contas dos programas (LATAM Pass, Smiles, Azul) sempre pelo
mesmo "computador": as companhias reconhecem o navegador e param de pedir o código de acesso a cada login.

O passo a passo para criar a máquina está no próprio MVO: **Configurações → Computador virtual**. O MVO gera o
script de inicialização (com o segredo da máquina) para colar na Oracle; nada aqui precisa ser editado à mão.

| Arquivo | O que faz |
| --- | --- |
| `instalar.sh` | Instala tudo na máquina: swap, firewall, Docker, os arquivos abaixo e liga. Avisa o MVO de cada passo. |
| `docker-compose.yml` | Os três serviços: o navegador (linuxserver/chromium), o porteiro e o Caddy (HTTPS). |
| `porteiro.py` | Só deixa entrar quem chega pelo MVO, com um passe assinado que vale 2 minutos (vira uma sessão de 10 h). |
| `Caddyfile` | HTTPS automático (Let's Encrypt) para o endereço `x-x-x-x.sslip.io` e para um subdomínio da agência. |
| `chromium-politicas.json` | Favoritos dos programas, gerenciador de senhas ligado, sem login do Google. |
| `relatar.py` | Avisa o MVO de como vai a instalação (assinado com o segredo). |

Segurança: o navegador não tem terminal nem `sudo` (HARDEN_DESKTOP), só a porta 443 fica aberta e toda entrada fica
registrada no MVO (Equipe e acessos → Registro). O segredo fica em `/opt/mvo-pc/.env` (só o root lê).
