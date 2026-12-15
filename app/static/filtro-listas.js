/* Filtros em todas as listas do MVO (como na Disponibilidade), sem mexer em cada tela.
   Em cada tabela (.tabela) com várias linhas, aparece uma barra com:
   - pesquisa na lista (sem acento, em qualquer coluna), quando a tela não tem pesquisa própria;
   - "Filtros": de… até… para colunas de números e datas, e uma lista para colunas com poucos valores diferentes;
   - ordenar clicando no título da coluna (quando o título ainda não ordena pelo servidor);
   - quantas linhas aparecem e, se a lista veio pela metade ("Mostrar mais"), o link para carregar todas.
   Fica de fora: tela com filtros próprios completos ([data-sem-filtro-auto] ou a Disponibilidade) e tabela com
   data-sem-filtro. Roda antes da organização em blocos (blocos-auto.js), para a barra andar junto com a tabela. */
(function () {
  'use strict';
  var main = document.querySelector('main');
  if (!main || document.querySelector('[data-sem-filtro-auto], form.filtros-disponibilidade')) return;
  var MIN_LINHAS = 4;
  var esc = function (s) { return String(s).replace(/[&<>"]/g, function (c) { return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]; }); };
  var semAcento = function (s) { return (s || '').normalize('NFD').replace(/[̀-ͯ]/g, '').toLowerCase(); };
  var temPesquisaPropria = !!document.querySelector('main form.filtros input[type="search"], main form.filtros input[name="q"]');
  var parcial = document.querySelector('main .mostrar-mais a[href*="limite="]');

  /* o primeiro texto da célula (o valor; o que vem embaixo, em letra pequena, é detalhe) */
  function primeiroTexto(celula) {
    var andar = document.createTreeWalker(celula, NodeFilter.SHOW_TEXT, null);
    var n;
    while ((n = andar.nextNode())) {
      var t = n.textContent.replace(/\s+/g, ' ').trim();
      if (t && !(n.parentElement && n.parentElement.closest('.so-leitor, .sr-only'))) return t;
    }
    return '';
  }
  function numero(texto) {
    var s = (texto || '').replace(/R\$|\s|%|×|x$/gi, '');
    if (!/^[-+]?(\d{1,3}(\.\d{3})+|\d+)(,\d+)?$/.test(s)) return null;
    return parseFloat(s.replace(/\./g, '').replace(',', '.'));
  }
  function data(texto) {
    var m = /^(\d{2})\/(\d{2})\/(\d{4})/.exec(texto || '');
    return m ? m[3] + '-' + m[2] + '-' + m[1] : null;
  }
  var lerNumeroDigitado = function (v) {
    v = (v || '').trim();
    if (!v) return null;
    var n = numero(v);
    return n == null ? parseFloat(v.replace(',', '.')) : n;
  };

  var icone = '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/></svg>';
  var contador = 0;

  Array.prototype.forEach.call(main.querySelectorAll('table.tabela'), function (tabela) {
    if (tabela.closest('[data-sem-filtro]') || !tabela.tBodies.length || !tabela.tHead) return;
    var corpo = tabela.tBodies[0];
    var id = 'fl' + (++contador);

    /* grupos: a linha e as linhas de detalhe (colspan) logo abaixo dela andam juntas; na tabela com um tbody por
       item (Promoções), cada tbody é um grupo */
    var grupos = [];
    if (tabela.tBodies.length > 1) {
      Array.prototype.forEach.call(tabela.tBodies, function (tb) {
        if (!tb.rows.length) return;
        grupos.push({ linha: tb.rows[0], extras: [], caixa: tb, texto: semAcento(tb.textContent.replace(/\s+/g, ' ')) });
      });
    } else {
      Array.prototype.forEach.call(corpo.rows, function (r) {
        var detalhe = r.cells.length === 1 && r.cells[0].colSpan > 1;
        if (detalhe && grupos.length) grupos[grupos.length - 1].extras.push(r);
        else if (!detalhe) grupos.push({ linha: r, extras: [], texto: semAcento(r.textContent.replace(/\s+/g, ' ')) });
      });
    }
    if (grupos.length < MIN_LINHAS) return;

    /* colunas: o que dá para filtrar em cada uma */
    var titulos = Array.prototype.slice.call(tabela.tHead.rows[0].cells);
    var colunas = [];
    var pos = 0;
    titulos.forEach(function (th) {
      var indice = pos;
      pos += th.colSpan || 1;
      var nome = (th.textContent || '').replace(/\s+/g, ' ').trim();
      if (!nome || th.querySelector('input') || th.colSpan > 1) return;
      var valores = grupos.map(function (g) { var c = g.linha.cells[indice]; return c ? primeiroTexto(c) : ''; });
      var cheios = valores.filter(function (v) { return v && v !== '—' && v !== '-'; });
      if (!cheios.length) return;
      var tipo = null;
      if (cheios.filter(data).length >= cheios.length * 0.7) tipo = 'data';
      else if (cheios.filter(function (v) { return numero(v) !== null; }).length >= cheios.length * 0.7) tipo = 'numero';
      else {
        var distintos = {};
        cheios.forEach(function (v) { distintos[v] = (distintos[v] || 0) + 1; });
        var lista = Object.keys(distintos);
        if (lista.length >= 2 && lista.length <= 14 && lista.length < cheios.length * 0.75) {
          tipo = 'lista';
          colunas.push({ th: th, indice: indice, nome: nome, tipo: tipo, valores: valores,
                         opcoes: lista.sort(function (a, b) { return a.localeCompare(b, 'pt-BR'); }) });
          return;
        }
        tipo = 'texto';
      }
      colunas.push({ th: th, indice: indice, nome: nome, tipo: tipo, valores: valores });
    });
    var filtraveis = colunas.filter(function (c) { return c.tipo !== 'texto'; });

    /* a barra */
    var grupo = document.createElement('div');
    grupo.className = 'fl-grupo';
    var barra = document.createElement('div');
    barra.className = 'fl-barra';
    barra.innerHTML = (temPesquisaPropria ? '' :
        '<label class="fl-busca">' + icone + '<span class="sr-only">Filtrar nesta lista</span><input type="search" placeholder="Filtrar nesta lista…" autocomplete="off" data-fl-busca></label>') +
      (filtraveis.length ? '<button type="button" class="fl-abrir" aria-expanded="false" aria-controls="' + id + '-painel">Filtros<span class="fl-n" hidden></span></button>' : '') +
      '<span class="fl-contagem" aria-live="polite"></span>' +
      '<button type="button" class="fl-limpar" hidden>Limpar filtros</button>';
    var painel = document.createElement('div');
    painel.className = 'fl-painel';
    painel.id = id + '-painel';
    painel.hidden = true;
    filtraveis.forEach(function (c, k) {
      var campo = document.createElement('div');
      var rotulo = id + '-c' + k;
      if (c.tipo === 'lista') {
        campo.className = 'fl-campo';
        var sel = '<label for="' + rotulo + '">' + esc(c.nome) + '</label><select id="' + rotulo + '" data-fl-col="' + k + '"><option value="">Todos</option>';
        c.opcoes.forEach(function (o) { var e = document.createElement('option'); e.value = o; e.textContent = o; sel += e.outerHTML; });
        campo.innerHTML = sel + '</select>';
      } else {
        campo.className = 'faixa-filtro fl-faixa';
        var tipoCampo = c.tipo === 'data' ? 'date' : 'text';
        var extra = c.tipo === 'data' ? '' : ' inputmode="decimal" placeholder="de"';
        var extraAte = c.tipo === 'data' ? '' : ' inputmode="decimal" placeholder="até"';
        campo.setAttribute('role', 'group');
        campo.setAttribute('aria-labelledby', rotulo);
        campo.innerHTML = '<span class="faixa-rotulo" id="' + rotulo + '">' + esc(c.nome) + '</span>' +
          '<input type="' + tipoCampo + '" data-fl-col="' + k + '" data-fl-ponta="de" aria-label="' + esc(c.nome) + ': a partir de" autocomplete="off"' + extra + '>' +
          '<span class="faixa-sep" aria-hidden="true">–</span>' +
          '<input type="' + tipoCampo + '" data-fl-col="' + k + '" data-fl-ponta="ate" aria-label="' + esc(c.nome) + ': até" autocomplete="off"' + extraAte + '>';
      }
      painel.appendChild(campo);
    });
    var embrulho = tabela.closest('.rolagem') || tabela;
    embrulho.parentNode.insertBefore(grupo, embrulho);
    grupo.appendChild(barra);
    grupo.appendChild(painel);
    grupo.appendChild(embrulho);

    var busca = barra.querySelector('[data-fl-busca]'), abrir = barra.querySelector('.fl-abrir');
    var contagem = barra.querySelector('.fl-contagem'), limpar = barra.querySelector('.fl-limpar');
    var marcador = barra.querySelector('.fl-n');

    function aplicar() {
      var termos = busca ? semAcento(busca.value).split(/\s+/).filter(Boolean) : [];
      var ativos = 0;
      var regras = filtraveis.map(function (c, k) {
        if (c.tipo === 'lista') {
          var v = painel.querySelector('select[data-fl-col="' + k + '"]').value;
          if (v) ativos++;
          return v ? function (g) { return primeiroTexto(g.linha.cells[c.indice] || document.createElement('td')) === v; } : null;
        }
        var campoDe = painel.querySelector('[data-fl-col="' + k + '"][data-fl-ponta="de"]');
        var de = campoDe.value;
        var ate = painel.querySelector('[data-fl-col="' + k + '"][data-fl-ponta="ate"]').value;
        campoDe.closest('.faixa-filtro').classList.toggle('com-valor', !!(de || ate));
        if (!de && !ate) return null;
        ativos++;
        if (c.tipo === 'data') {
          return function (g) {
            var d = data(primeiroTexto(g.linha.cells[c.indice] || document.createElement('td')));
            return d !== null && (!de || d >= de) && (!ate || d <= ate);
          };
        }
        var nDe = lerNumeroDigitado(de), nAte = lerNumeroDigitado(ate);
        return function (g) {
          var n = numero(primeiroTexto(g.linha.cells[c.indice] || document.createElement('td')));
          return n !== null && (nDe == null || n >= nDe) && (nAte == null || n <= nAte);
        };
      }).filter(Boolean);
      var visiveis = 0;
      grupos.forEach(function (g) {
        var ok = termos.every(function (t) { return g.texto.indexOf(t) !== -1; }) && regras.every(function (r) { return r(g); });
        if (g.caixa) g.caixa.hidden = !ok;
        else { g.linha.hidden = !ok; g.extras.forEach(function (x) { x.hidden = !ok; }); }
        if (ok) visiveis++;
      });
      var filtrando = termos.length || ativos;
      contagem.innerHTML = filtrando ? '<b>' + visiveis + '</b> de ' + grupos.length : '<b>' + grupos.length + '</b> na lista';
      if (parcial) contagem.innerHTML += ' carregadas · <a href="' + parcial.getAttribute('href').split('#')[0] + '">carregar todas</a>';
      limpar.hidden = !filtrando;
      if (marcador) { marcador.hidden = !ativos; marcador.textContent = ativos; }
      grupo.classList.toggle('fl-filtrando', !!filtrando);
    }
    if (busca) busca.addEventListener('input', aplicar);
    painel.addEventListener('input', aplicar);
    painel.addEventListener('change', aplicar);
    if (abrir) abrir.addEventListener('click', function () {
      var mostrar = painel.hidden;
      painel.hidden = !mostrar;
      abrir.setAttribute('aria-expanded', mostrar ? 'true' : 'false');
      if (mostrar) { var primeiro = painel.querySelector('input, select'); if (primeiro) primeiro.focus(); }
    });
    limpar.addEventListener('click', function () {
      if (busca) busca.value = '';
      Array.prototype.forEach.call(painel.querySelectorAll('input, select'), function (e) { e.value = ''; });
      aplicar();
    });

    /* ordenar pelo título da coluna (o que já ordena pelo servidor, com link, fica como está) */
    colunas.forEach(function (c) {
      if (c.th.querySelector('a, button')) return;
      var botao = document.createElement('button');
      botao.type = 'button';
      botao.className = 'fl-ordem';
      while (c.th.firstChild) botao.appendChild(c.th.firstChild);
      botao.title = 'Ordenar por ' + c.nome.toLowerCase();
      c.th.appendChild(botao);
      c.th.classList.add('fl-ordenavel');
      botao.addEventListener('click', function () {
        var asc = c.th.getAttribute('aria-sort') !== 'ascending';
        titulos.forEach(function (t) { t.removeAttribute('aria-sort'); });
        c.th.setAttribute('aria-sort', asc ? 'ascending' : 'descending');
        var chave = function (g) {
          var t = primeiroTexto(g.linha.cells[c.indice] || document.createElement('td'));
          if (c.tipo === 'numero') { var n = numero(t); return n === null ? -Infinity : n; }
          if (c.tipo === 'data') return data(t) || '';
          return semAcento(t);
        };
        grupos.sort(function (a, b) {
          var x = chave(a), y = chave(b);
          var r = typeof x === 'number' ? x - y : String(x).localeCompare(String(y), 'pt-BR', { numeric: true });
          return asc ? r : -r;
        });
        grupos.forEach(function (g) {
          if (g.caixa) { tabela.appendChild(g.caixa); return; }
          corpo.appendChild(g.linha); g.extras.forEach(function (x) { corpo.appendChild(x); });
        });
      });
    });
    aplicar();
  });
})();
