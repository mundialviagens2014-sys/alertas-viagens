# Computador virtual do MVO

Um navegador (Chromium) sempre no mesmo lugar, que a equipe abre de dentro do MVO (Manager → Computador virtual).
Roda em um de dois lugares, com o mesmo porteiro:

- **No Mac mini da agência** (pasta `mac/`): os computadores da rede da agência abrem pela rede local. Docker Desktop
  no Mac, HTTPS com um certificado criado na instalação (só vale para IPs da rede local; cada PC instala uma vez) e,
  junto, o robô de bilhetes. O comando para o Terminal sai do MVO. Opcional: **acesso de fora da agência** (casa,
  celular, outra rede) por um túnel grátis da Cloudflare, sem conta e sem abrir porta no roteador: nada para instalar
  nos computadores de fora. O endereço (`…trycloudflare.com`) muda quando o túnel reinicia; o porteiro descobre o novo
  e avisa o MVO, que manda a pessoa pelo caminho certo (na agência, a rede local tem preferência).
- **Numa máquina da Oracle Cloud** (esta pasta): endereço público com HTTPS automático (Let's Encrypt), ligada 24 horas.
  **Cada pessoa tem o próprio computador** (um Chromium por usuário do MVO, ligado pelo `gerente.py`): ninguém
  atrapalha a tela de outra pessoa. Serve para entrar nas contas dos programas (LATAM Pass, Smiles, Azul) sempre pelo
mesmo "computador": as companhias reconhecem o navegador e param de pedir o código de acesso a cada login.

O passo a passo para criar a máquina está no próprio MVO: **Configurações → Computador virtual**. O MVO gera o
script de inicialização (com o segredo da máquina) para colar na Oracle; nada aqui precisa ser editado à mão.

| Arquivo | O que faz |
| --- | --- |
| `instalar.sh` | Instala tudo na máquina: swap, firewall, Docker, os arquivos abaixo e liga. Avisa o MVO de cada passo. |
| `docker-compose.yml` | Os três serviços: o gerente, o porteiro e o Caddy (HTTPS). Os navegadores ficam fora: o gerente liga um para cada pessoa. |
| `gerente.py` | Um computador (linuxserver/chromium) por pessoa, `mvo-pc-u<id>`, com o perfil em `navegadores/u<id>`, cada um numa rede só dele. Na primeira vez, o perfil é uma cópia do navegador compartilhado anterior (`navegador/`). Desliga quem fica 30 min sem ninguém conectado; liga no máximo um por 2,5 GB de memória (`MAXIMO` no `.env` muda). |
| `porteiro.py` | Só deixa entrar quem chega pelo MVO, com um passe assinado que vale 2 minutos (vira uma sessão de 10 h), e diz ao Caddy qual é o computador da pessoa. |
| `Caddyfile` | HTTPS automático (Let's Encrypt) para o endereço `x-x-x-x.sslip.io` e para um subdomínio da agência; manda cada sessão para o computador da própria pessoa. |
| `chromium-politicas.json` | Favoritos dos programas, gerenciador de senhas ligado, sem login do Google. |
| `extensao/` | O botão "Enviar reserva ao MVO" do navegador: manda o texto da reserva aberta no site da companhia para o MVO (`/api/computador/reserva`), que lê com a IA e deixa o bilhete pronto. Não clica em nada nem passa por captcha. O `config.json` (endereço do MVO e a chave da máquina, que sai do segredo) é gravado pelo porteiro. |
| `relatar.py` | Avisa o MVO de como vai a instalação (assinado com o segredo). |
| `mac/instalar.sh` | No Mac: confere o Docker, descobre o IP na rede, baixa os arquivos, cria o certificado da agência e liga. |
| `mac/docker-compose.yml` | No Mac: gerente (um navegador por pessoa, como na nuvem, com teto de 30 GB de memória e de disco: `LIMITE_GB`), porteiro, Caddy (certificado da agência, porta 8443 da rede local: o Docker Desktop não repassa a 443 para a rede), o robô de bilhetes e, com o acesso de fora (perfil `fora`), o túnel da Cloudflare (`tunel`, que entra no Caddy pela 8080, só dentro do Docker). |
| `mac/atualizar-ip.sh` | No Mac, a cada 5 minutos (LaunchAgent): se o roteador trocou o IP do Mac, religa com o novo. |
| `mac/raiz.cnf` | O certificado raiz da agência: com restrição de nomes, só vale para endereços da rede local. |

Segurança: o navegador não tem terminal nem `sudo` (HARDEN_DESKTOP), só a porta 443 (no Mac, 8443) fica aberta e toda entrada fica
registrada no MVO (Equipe e acessos → Registro). Pelo túnel, a entrada é a mesma: só com o passe do MVO (o endereço direto
manda de volta ao MVO). O segredo fica em `/opt/mvo-pc/.env` (só o root lê).
