# Origem dos arquivos estáticos

- `logo.png` — logo oficial da Mundial Viagens, fornecido pela agência (fundo azul #1B468F). Não alterar.
- `logo-claro.png` — derivado de `logo.png` em 04/11/2026: o fundo azul foi removido (pixels do azul da marca
  viraram transparentes, bordas desmisturadas em relação ao azul) e as margens vazias cortadas; as marcas (m-globo
  branco com o aviãozinho e "viagens" em laranja) ficaram intactas. Usado na barra lateral azul-noite e no login.
  Gerado por script Python (Pillow) a partir de `logo.png`; para refazer, repita o processo a partir do original.
- `app/logo-mvo*.png`, `app/logo-mvo*.svg`, `favicon.png`, `favicon-32.png`, `icone-180.png`, `app/icone-*.png` e
  `app/aviso-badge.png` — a marca do app MVO: ver "Logo do MVO" no fim deste arquivo. Não substitui o logo oficial da
  agência (`logo.png`).
- `icone.png` — ícone derivado do logo oficial (imagem de compartilhamento da página do cliente).
- `fontes/` — Barlow e Barlow Condensed (Jeremy Tribby), SIL Open Font License 1.1 (`LICENSE-barlow.txt`),
  subconjunto latino em woff2 obtido do pacote npm `@fontsource/barlow` / `@fontsource/barlow-condensed` 5.3.0.
- `fontes/geist-sans-*` — Geist (Vercel), SIL Open Font License 1.1 (`LICENSE-geist.txt`), pacote npm
  `@fontsource/geist-sans` 5.3.0, subconjunto latino, pesos 400/500/600: o texto do sistema desde 10/11/2026.
- `fontes/plus-jakarta-sans-*` — Plus Jakarta Sans (Tokotype), SIL Open Font License 1.1 (`LICENSE-plus-jakarta-sans.txt`),
  pacote npm `@fontsource/plus-jakarta-sans` 5.3.0, subconjunto latino, pesos 600/700: títulos e números grandes.
- Imagem da promoção ("Imagem com a logo", `cartao.js`) — gerada na hora, no navegador da equipe, a partir de `logo.png`,
  dos dados da promoção e das fontes Barlow servidas pelo site; nada vem de fora. Desenha o mesmo arco de voo com o avião
  da macro `arco` (ver DESIGN.md). Não há arquivo gravado no servidor.
- `app/fontes_imagem/*.ttf` — as mesmas Barlow (OFL) de `app/static/fontes/`, convertidas de woff2 para TTF com fontTools,
  para o servidor desenhar a "Imagem com a logo" (`app/imagem_promocao.py`) que vai no cabeçalho do modelo da Meta quando a
  promoção não tem imagem própria. Licença em `app/fontes_imagem/LICENSE-barlow.txt`.
- `app/fontes_imagem/jakarta-700.ttf`, `jakarta-800.ttf` — Plus Jakarta Sans (Tokotype), `barlow-condensed-600.ttf` e
  `barlow-condensed-800.ttf` — Barlow Condensed, e `kaushan-400.ttf` — Kaushan Script (Pablo Impallari e Igino Marini):
  todas SIL Open Font License 1.1, subconjunto latino dos pacotes npm `@fontsource/*` 5.3.1, convertidas de woff2 para TTF
  com fontTools (07/12/2026), para o servidor desenhar as artes do Instagram (`app/instagram/artes.py`). Licenças em
  `app/fontes_imagem/LICENSE-*.txt`.
- Artes do Instagram — desenhadas no servidor a partir dos dados da promoção, de `logo-claro.png` e da foto do destino:
  enviada pela agência ou baixada do Pexels (licença do Pexels: uso comercial grátis; o crédito do fotógrafo fica guardado
  e vai na legenda, se a agência deixar ligado). Sem foto, o fundo é desenhado com as cores da marca.

## Logo do MVO (14/12/2026) e do assistente
- **MVO**: o quadrado azul em degradê (#0083FD → #00094B) com o símbolo branco de quatro partes, que formam a estrela
  no meio e levam o avião vazado na parte de baixo, à direita. Enviada pela agência em PDF (vetor), arquivo
  `LogoMVO10.pdf`. O PDF virou SVG (pdftocairo), o SVG foi desenhado em 2160 px pelo Chromium e os tamanhos saíram
  do Pillow:
  - `app/logo-mvo.svg` e `app/logo-mvo.png` (256 px), `app/icone-192.png` e `app/icone-512.png`: a logo inteira, com
    cantos arredondados (22% do lado);
  - `app/icone-maskable-*.png` e `icone-180.png` (iPhone): a logo inteira com o fundo até a borda (o aparelho recorta;
    o símbolo cabe na área segura);
  - `favicon.png` (64 px) e `favicon-32.png`: cantos arredondados e o desenho mais justo, para o símbolo não sumir;
  - `app/logo-mvo-negativo.svg` e `.png`: só o símbolo branco, sem o fundo, usado em fundo escuro (barra lateral e
    login);
  - `app/aviso-badge.png` (96 px): a silhueta branca do símbolo, para a barra de notificações do Android.
- Antes (10/12 a 14/12/2026): o losango azul com a estrela (`MVOLOGOASSISTENTE.pdf`). Antes ainda (08/12): as quatro
  formas brancas sobre degradê azul ("Logo MVO2.pdf").
- **Assistente**: as estrelas laranja desenhadas no próprio código (sem arquivo), num círculo azul-noite.
- A logo da agência (Mundial Viagens: `logo.png`, `logo-claro.png`, `icone.png`) não mudou.
