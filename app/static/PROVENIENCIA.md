# Origem dos arquivos estáticos

- `logo.png` — logo oficial da Mundial Viagens, fornecido pela agência (fundo azul #1B468F). Não alterar.
- `logo-claro.png` — derivado de `logo.png` em 04/11/2026: o fundo azul foi removido (pixels do azul da marca
  viraram transparentes, bordas desmisturadas em relação ao azul) e as margens vazias cortadas; as marcas (m-globo
  branco com o aviãozinho e "viagens" em laranja) ficaram intactas. Usado na barra lateral azul-noite e no login.
  Gerado por script Python (Pillow) a partir de `logo.png`; para refazer, repita o processo a partir do original.
- `app/logo-mvo.png`, `favicon.png`, `favicon-32.png`, `icone-180.png`, `app/icone-*.png` — marca do app MVO desde
  08/12/2026: quatro formas brancas sobre degradê azul, do arquivo "Logo MVO2.pdf" fornecido pela agência. Gerados com
  PyMuPDF + Pillow: os "any", o `logo-mvo.png` e os favicons com cantos arredondados (os pequenos com o desenho mais
  justo), os "maskable" e o do iPhone com fundo inteiro. Não substitui o logo oficial da agência (`logo.png`).
- `app/aviso-badge.png` — sino branco sobre fundo transparente, desenhado por nós com Pillow (09/12/2026): o ícone
  pequeno da notificação de quem quer comprar milhas na barra do Android (só a silhueta aparece).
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

## Logo do MVO e do assistente (10/12/2026)
- Enviadas pela agência em PDF (vetor). **MVO**: o losango azul em degradê com a estrela (`MVOLOGOASSISTENTE.pdf`;
  a agência decidiu usar esta como a logo do MVO) → `app/logo-mvo.png`, `app/icone-192.png`, `app/icone-512.png`,
  `app/icone-maskable-*.png` (fundo branco, marca a 70%), `icone-180.png` (fundo branco), `favicon.png`,
  `favicon-32.png`, `app/aviso-badge.png` (silhueta branca); a versão negativa (losango branco, estrela azul:
  `MVOLOGOASSISTENTE-negativo.pdf`) → `app/logo-mvo-negativo.png`, usada em fundo escuro (barra lateral e login).
- **Assistente**: o quadrado azul com o avião (`MVOLOGO.pdf`) → `app/assistente.png` (o botão do canto e o cabeçalho da
  conversa). Vetores em `app/*.svg`. Os recortes (estrela, avião) vão preenchidos de branco nas imagens, como no PDF.
- A logo da agência (Mundial Viagens: `logo.png`, `logo-claro.png`, `icone.png`) não mudou.
