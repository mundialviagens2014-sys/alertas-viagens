// Organizar blocos em qualquer tela (14/12): as partes de cada tela (os filhos de <main class="conteudo">, menos o
// título e os avisos) viram blocos que a pessoa reordena, esconde e deixa com largura inteira ou metade.
// Roda logo depois do conteúdo (não é "defer"): a arrumação salva já aparece montada, sem a tela piscar.
// A arrumação vem em data-blocos-auto (JSON {ordem, ocultos, metade}) e é salva em /blocos com a página "auto:<tela>".
// Telas que já têm blocos próprios (data-blocos no servidor, como a Fila de envio) ficam de fora.
(() => {
  const main = document.querySelector('main.conteudo');
  if (!main || main.querySelector('[data-blocos]')) return;
  const pagina = 'auto:' + (main.dataset.pagina || location.pathname.replace(/\W+/g, '_'));
  const FORA = new Set(['SCRIPT', 'STYLE', 'TEMPLATE', 'DATALIST', 'DIALOG', 'LINK', 'META', 'INPUT', 'NOSCRIPT']);

  // o nome do bloco na barra de organizar: o título dele, se tiver; senão, pelo tipo de parte; senão "Parte N"
  const PELO_TIPO = [['.numeros, .numero', 'Números'], ['.painel-filtros, form.filtros, .filtros', 'Filtros e busca'],
    ['.segmentos', 'Abas'], ['.vazio', 'Lista'], ['table, .tabela, .rolagem', 'Tabela'], ['.quadro, .colunas-crm', 'Quadro'],
    ['.grafico, canvas, svg', 'Gráfico'], ['p.ajuda, .nota', 'Explicação'], ['form', 'Formulário']];
  const limpo = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const titulo = (el, i) => {
    const rotulo = limpo(el.getAttribute('aria-label'));
    if (rotulo) return rotulo.slice(0, 60);
    const h = el.matches('h2, h3, h4, legend, summary') ? el : el.querySelector('h2, h3, h4, legend, summary, caption');
    const texto = h && limpo(h.textContent);
    if (texto && /[a-zà-ú]{3}/i.test(texto)) return texto.slice(0, 60);
    for (const [seletor, nome] of PELO_TIPO) if (el.matches(seletor) || el.querySelector(':scope > ' + seletor.split(', ').join(', :scope > '))) return nome;
    return `Parte ${i + 1}`;
  };
  // a chave de cada parte não pode depender do que está escrito nela (números e nomes mudam todo dia): é o tipo de
  // elemento com as classes dele e a vez em que aparece na tela (#id, quando a parte tem um)
  const elegiveis = () => [...main.children].filter((el) => !FORA.has(el.tagName) && !el.hidden && !el.matches('.topo, .aviso, .blocos-rodape, [data-sem-bloco]'));
  // um título solto (h2/h3) anda junto com a parte que vem logo depois dele: os dois formam um bloco só
  function grupos() {
    const lista = elegiveis(), saida = [];
    for (let i = 0; i < lista.length; i++) {
      const el = lista[i];
      if (el.matches('h2, h3, h4') && lista[i + 1] && !lista[i + 1].matches('h2, h3, h4')) { saida.push([el, lista[i + 1]]); i++; }
      else saida.push([el]);
    }
    return saida;
  }
  function ids(lista) {
    const vistos = {};
    return lista.map((el) => {
      const classes = [...el.classList].filter((c) => !/^(ativo|aberto|fechado|carregando|vazio-|am-)/.test(c)).sort().slice(0, 3).join('.');
      const base = el.id ? '#' + el.id : `${el.tagName.toLowerCase()}${classes ? '.' + classes : ''}`.slice(0, 74);
      vistos[base] = (vistos[base] || 0) + 1;
      return vistos[base] > 1 ? `${base}~${vistos[base]}` : base;
    });
  }

  // monta a caixa de blocos com a arrumação dada (sem arrumação: na ordem da tela, tudo inteiro e à vista)
  function montar(arrumacao) {
    const partes = grupos();
    if (partes.length < 2) return null;
    const lista = partes.map((g) => g[g.length - 1]);   // a chave vem da parte (não do título que vai junto)
    const chaves = ids(lista);
    const caixa = document.createElement('div');
    caixa.className = 'blocos blocos-auto';
    caixa.dataset.blocos = pagina;
    if (arrumacao) caixa.dataset.personalizada = '1';
    partes[0][0].before(caixa);
    const porChave = new Map();
    lista.forEach((el, i) => {
      const bloco = document.createElement('div');
      bloco.className = 'bloco';
      bloco.dataset.bloco = chaves[i];
      bloco.dataset.titulo = titulo(partes[i].length > 1 ? partes[i][0] : el, i);
      bloco.append(...partes[i]);
      porChave.set(chaves[i], bloco);
    });
    const a = arrumacao || {};
    const ordem = (a.ordem || []).filter((k) => porChave.has(k));
    chaves.forEach((k) => { if (!ordem.includes(k)) ordem.push(k); });   // parte nova da tela: no fim
    const ocultos = new Set(a.ocultos || []), metade = new Set(a.metade || []);
    ordem.forEach((k) => {
      const bloco = porChave.get(k);
      if (metade.has(k)) bloco.classList.add('bloco-metade');
      if (ocultos.has(k)) { bloco.dataset.oculto = ''; bloco.hidden = true; }
      caixa.append(bloco);
    });
    return caixa;
  }

  let arrumacao = null;
  try { arrumacao = main.dataset.blocosAuto ? JSON.parse(main.dataset.blocosAuto) : null; } catch { arrumacao = null; }
  let caixa = arrumacao ? montar(arrumacao) : null;
  if (!caixa && grupos().length < 2) return;   // tela de uma parte só: nada para organizar

  // o botão "Organizar blocos" no alto da tela (nas ações do título)
  const svgIcone = '<svg class="menu-icone" aria-hidden="true"><use href="#i-sliders-horizontal"/></svg>';
  const botao = document.createElement('button');
  botao.type = 'button';
  botao.className = 'btn';
  botao.dataset.organizarBlocos = pagina;
  botao.title = 'Mudar a ordem e a largura das partes desta tela ou esconder o que você não usa (só para você)';
  const escondidos = caixa ? caixa.querySelectorAll(':scope > [data-oculto]').length : 0;
  botao.innerHTML = `${svgIcone} Organizar blocos${escondidos ? ` <span class="muted">· ${escondidos} escondido${escondidos === 1 ? '' : 's'}</span>` : ''}`;
  const topo = main.querySelector(':scope > .topo');
  if (topo) {
    let acoes = topo.lastElementChild && topo.lastElementChild !== topo.firstElementChild && topo.lastElementChild.matches('.acoes, div') ? topo.lastElementChild : null;
    if (!acoes) { acoes = document.createElement('div'); acoes.className = 'acoes'; topo.append(acoes); }
    acoes.append(botao);
  } else {
    const rodape = document.createElement('div');
    rodape.className = 'blocos-rodape';
    rodape.append(botao);
    main.append(rodape);
  }
  botao.addEventListener('click', () => {
    if (!caixa) caixa = montar(null);
    if (caixa && window.mvoOrganizarBlocos) window.mvoOrganizarBlocos(caixa, botao);
  });
})();
