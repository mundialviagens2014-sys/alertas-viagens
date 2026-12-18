/* Busca de hotéis no desenho da busca de voos (pedido do dono, 15/12): a chave Em reais ⇄ Em milhas, as logos da Azul
   Viagens e da Smiles Viagens, destino com a lista do Voe Milhas (grátis), calendário que abre sozinho e hóspedes.
   Na tela Hotéis em milhas, os dois provedores buscam ao mesmo tempo e os hotéis entram na lista assim que cada um
   responde, com filtros e ordem. Formulários: form[data-busca-hoteis] (Fila de envio, Hotéis em milhas, Hotéis). */
(function () {
  'use strict';
  var $ = function (s, raiz) { return (raiz || document).querySelector(s); };
  var $$ = function (s, raiz) { return Array.prototype.slice.call((raiz || document).querySelectorAll(s)); };
  var reais = function (v) { return Number(v).toLocaleString('pt-BR', { style: 'currency', currency: 'BRL' }); };
  var pontos = function (v) { return Number(v).toLocaleString('pt-BR', { maximumFractionDigits: 0 }); };
  function abrirCalendario(campo) { try { if (campo.showPicker) campo.showPicker(); } catch (e) { /* o navegador não deixou */ } }
  function dia(iso, mais) {   /* "2027-01-10" + n dias → "2027-01-13" */
    var d = new Date(iso + 'T12:00:00'); d.setDate(d.getDate() + (mais || 0));
    return isNaN(d) ? '' : d.toISOString().slice(0, 10);
  }

  function montar(form) {
    var botao = $('[data-ht-botao]', form), erro = $('[data-ht-erro]', form);
    var texto = $('[data-destino] input[type="text"]', form), lista = $('.ht-sugestoes', form);
    var oculto = function (n) { return $('input[name="' + n + '"][type="hidden"]', form); };
    var entrada = $('[data-entrada]', form), saida = $('[data-saida]', form), noites = $('[data-noites]', form);
    var plano = form.hasAttribute('data-plano');
    function modo() { return form.dataset.modo; }
    function avisar(t) { erro.textContent = t || ''; erro.hidden = !t; }

    /* ---------- em reais ⇄ em milhas ---------- */
    function trocarModo(novo) {
      form.dataset.modo = novo;
      $$('[data-so]', form).forEach(function (el) {
        var meu = el.dataset.so === novo;
        el.hidden = el.tagName === 'INPUT' ? el.hidden : !meu;
        if ('disabled' in el && (el.tagName === 'INPUT' || el.tagName === 'SELECT' || el.tagName === 'FIELDSET')) el.disabled = !meu;
        $$('input, select, textarea', el).forEach(function (c) { if (el.tagName !== 'FIELDSET') c.disabled = !meu; });
      });
      if (novo === 'reais') { form.method = 'get'; form.action = '/hoteis'; }
      else { form.method = form.dataset.metodoMilhas || 'get'; form.action = form.dataset.acaoMilhas; }
      texto.placeholder = novo === 'milhas' ? 'Digite e escolha na lista (cidade ou hotel)' : 'Cidade ou região';
      avisar(''); fechar(); contar();
      if (novo === 'milhas' && texto.value.trim().length >= 3 && !oculto('destino_id').value) procurar();
    }
    $$('input[name="moeda"]', form).forEach(function (r) { r.addEventListener('change', function () { trocarModo(r.value); }); });

    /* ---------- créditos (em milhas) ---------- */
    var max = $('[data-ht-max]', form);
    function contar() {
      var n = $$('input[name="provedor"]:checked', form).length;
      if (max) max.textContent = n + (n === 1 ? ' crédito' : ' créditos');
    }
    form.addEventListener('change', function (ev) { if (ev.target.name === 'provedor') contar(); });

    /* ---------- datas: o calendário abre ao tocar; escolhida a entrada, abre a saída ---------- */
    function contarNoites() {
      var n = entrada.value && saida.value ? Math.round((new Date(saida.value) - new Date(entrada.value)) / 864e5) : 0;
      noites.textContent = n > 0 ? '· ' + n + (n === 1 ? ' noite' : ' noites') : '';
    }
    [entrada, saida].forEach(function (c) {
      c.addEventListener('click', function () { abrirCalendario(c); });
      c.addEventListener('focus', function () { abrirCalendario(c); });
      c.addEventListener('change', contarNoites);
    });
    $('.ht-datas', form).addEventListener('click', function (ev) {
      if (ev.target.tagName === 'INPUT') return;
      (entrada.value ? saida : entrada).focus();
    });
    entrada.addEventListener('change', function () {
      if (!entrada.value) return;
      saida.min = dia(entrada.value, 1);
      if (!saida.value || saida.value <= entrada.value) { saida.value = ''; setTimeout(function () { saida.focus(); }, 60); }
      contarNoites();
    });
    contarNoites();

    /* ---------- destino: em milhas, a lista do Voe Milhas (grátis); escolher é obrigatório ---------- */
    var espera = null, pedido = 0, achados = [], ativo = -1;
    function fechar() { lista.hidden = true; texto.setAttribute('aria-expanded', 'false'); ativo = -1; }
    /* O mesmo lugar tem um código e um nome em cada provedor: a Azul chama de "Fortaleza, Ceara, Brasil" (694) e a
       Smiles de "Fortaleza" (1131), com o rótulo "Fortaleza, Região Nordeste, Brasil". Junta pelo nome da cidade e o
       país. Hotel (tipo H) é de um provedor só. */
    function liso(t) { return (t || '').normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase().trim(); }
    function lugarDe(d) {
      var rot = (d.rotulo || '').split(' · ')[0].replace(' (hotel)', '').split(',');
      return liso(d.nome.split(',')[0]) + '|' + liso(rot[rot.length - 1]);
    }
    function juntar(destinos) {
      var grupos = [], por = {};
      destinos.forEach(function (d) {
        var chave = d.tipo === 'H' ? 'H|' + d.provedor + '|' + d.id : 'M|' + lugarDe(d);
        var g = por[chave];
        if (!g) { g = por[chave] = { tipo: d.tipo, nome: d.nome, rotulo: (d.rotulo || '').split(' · ')[0], ids: {}, nomes: {}, provedores: [], id: d.id }; grupos.push(g); }
        if (d.provedor && !g.ids[d.provedor]) { g.ids[d.provedor] = d.id; g.nomes[d.provedor] = d.nome; g.provedores.push(d.provedor); }
        if (d.nome.length > g.nome.length) { g.nome = d.nome; g.rotulo = (d.rotulo || '').split(' · ')[0]; }
      });
      return grupos;
    }
    var NOMES = { azul: 'Azul', smiles: 'Smiles' };
    function escolher(g) {
      oculto('destino_id').value = g.id; oculto('destino_nome').value = g.nome; oculto('destino_tipo').value = g.tipo;
      oculto('destino_ids').value = Object.keys(g.ids).length ? JSON.stringify(g.ids) : '';
      /* cada provedor vai com o nome DELE (18/12: a Smiles recebia "Fortaleza, Ceara, Brasil", que é o nome da Azul) */
      oculto('destino_nomes').value = Object.keys(g.nomes).length ? JSON.stringify(g.nomes) : '';
      texto.value = g.nome; fechar();
      var faltam = ['azul', 'smiles'].filter(function (p) { return !g.ids[p]; });
      avisar(faltam.length && g.provedores.length ? 'Este destino só existe na ' + g.provedores.map(function (p) { return NOMES[p] || p; }).join(' e ') + ': a busca vai só nela.' : '');
    }
    function linha(conteudo, classe) {
      var li = document.createElement('li'); li.className = classe || ''; li.textContent = conteudo; return li;
    }
    function mostrar(destinos) {
      lista.innerHTML = ''; achados = juntar(destinos); destinos = achados;
      destinos.forEach(function (d, i) {
        var li = document.createElement('li');
        li.setAttribute('role', 'option'); li.id = lista.id + '-' + i;
        var tipo = document.createElement('b'); tipo.textContent = d.tipo === 'H' ? 'Hotel' : 'Cidade';
        var nome = document.createElement('span');
        nome.textContent = d.rotulo + (d.provedores.length ? ' · ' + d.provedores.map(function (p) { return NOMES[p] || p; }).join(' e ') : '');
        li.appendChild(tipo); li.appendChild(nome);
        li.addEventListener('mousedown', function (ev) { ev.preventDefault(); escolher(d); });
        lista.appendChild(li);
      });
      if (!destinos.length) lista.appendChild(linha('Nada encontrado com esse nome.', 'ht-nada'));
      lista.hidden = false; texto.setAttribute('aria-expanded', destinos.length ? 'true' : 'false');
    }
    function procurar() {
      clearTimeout(espera);
      var termo = texto.value.trim();
      if (termo.length < 3) { fechar(); return; }
      espera = setTimeout(function () {   /* espera parar de digitar: o Voe Milhas tem limite por minuto */
        var meu = ++pedido;
        lista.innerHTML = ''; lista.appendChild(linha('Procurando…', 'ht-nada')); lista.hidden = false;
        fetch('/voos/hoteis/destinos?q=' + encodeURIComponent(termo), { credentials: 'same-origin' })
          .then(function (r) { return r.json(); })
          .then(function (dados) {
            if (meu !== pedido) return;
            if (dados.erro) { lista.innerHTML = ''; lista.appendChild(linha(dados.erro, 'ht-nada')); return; }
            mostrar(dados.destinos || []);
          })
          .catch(function () { if (meu === pedido) { lista.innerHTML = ''; lista.appendChild(linha('Não consegui procurar agora. Tente de novo.', 'ht-nada')); } });
      }, 450);
    }
    texto.addEventListener('input', function () {
      if (modo() !== 'milhas') return;
      oculto('destino_id').value = ''; oculto('destino_ids').value = ''; oculto('destino_nomes').value = '';
      procurar();
    });
    texto.addEventListener('keydown', function (ev) {
      if (lista.hidden || !achados.length) return;
      var itens = $$('li[role="option"]', lista);
      if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') {
        ev.preventDefault();
        ativo = (ativo + (ev.key === 'ArrowDown' ? 1 : -1) + itens.length) % itens.length;
        itens.forEach(function (li, k) { li.setAttribute('aria-selected', k === ativo ? 'true' : 'false'); });
        texto.setAttribute('aria-activedescendant', itens[ativo].id);
      } else if (ev.key === 'Enter' && ativo >= 0) { ev.preventDefault(); escolher(achados[ativo]); }
      else if (ev.key === 'Escape') fechar();
    });
    texto.addEventListener('blur', function () {
      if (modo() === 'milhas' && !oculto('destino_id').value && achados.length === 1) escolher(achados[0]);
      setTimeout(fechar, 120);
    });

    /* ---------- enviar ---------- */
    function ocupado(sim, rotulo) {
      botao.disabled = sim; botao.classList.toggle('carregando', sim);
      botao.querySelector('span').textContent = rotulo || 'Buscar hotéis';
    }
    form.addEventListener('submit', function (ev) {
      avisar('');
      if (modo() === 'milhas') {
        if (!$$('input[name="provedor"]:checked', form).length) { ev.preventDefault(); avisar('Marque a Azul Viagens, a Smiles Viagens ou as duas.'); return; }
        if (!oculto('destino_id').value) {
          ev.preventDefault();
          avisar('Escolha o destino numa das opções da lista (digite pelo menos 3 letras).');
          texto.focus(); procurar(); return;
        }
        oculto('destino_nome').value = oculto('destino_nome').value || texto.value.trim();
      }
      if (modo() === 'milhas' && plano && window.fetch && window.HOTEIS_INICIAR) {
        ev.preventDefault();
        ocupado(true, 'Preparando…');
        fetch(form.action, { method: 'POST', body: new FormData(form), headers: { 'x-requested-with': 'fetch' }, credentials: 'same-origin' })
          .then(function (r) { return r.json(); })
          .then(function (p) {
            if (p.erro) throw new Error(p.erro);
            ocupado(true, 'Buscando…');
            window.HOTEIS_INICIAR(p, function () { ocupado(false); });
          })
          .catch(function (falha) {
            avisar(falha && falha.message && falha.message !== 'Failed to fetch' ? falha.message : 'Sem conexão. Tente de novo.');
            ocupado(false);
          });
        return;
      }
      setTimeout(function () { ocupado(true, 'Buscando…'); }, 0);
    });
    window.addEventListener('pageshow', function () { ocupado(false); });

    trocarModo(modo());
    form.hotelBuscar = function (forcar) {
      var f = $('input[name="forcar"]', form); if (f) f.value = forcar ? '1' : '';
      if (form.requestSubmit) form.requestSubmit(); else form.submit();
      if (f) f.value = '';
    };
    return form;
  }

  var forms = $$('form[data-busca-hoteis]').map(montar);

  /* ---------- tipo de quarto (18/12): tocar no hotel abre os quartos; escolher um muda o valor, Copiar e Mandar ---------- */
  /* centavos sempre (o `reais` de baixo, da faixa de valor, arredonda) */
  var brl = function (v) { return Number(v).toLocaleString('pt-BR', { style: 'currency', currency: 'BRL' }); };
  function escolherQuarto(radio) {
    var h = radio.closest('.ht-hotel'); if (!h) return;
    var d = radio.dataset, milhas = parseFloat(d.milhas), taxa = parseFloat(d.taxa) || 0;
    var venda = d.venda === '' ? NaN : parseFloat(d.venda), emReais = d.reais === '' ? NaN : parseFloat(d.reais);
    h.dataset.milhas = d.milhas; h.dataset.venda = d.venda; h.dataset.reais = d.reais; h.dataset.taxa = d.taxa;
    $$('[data-q-nome], [data-q-resumo]', h).forEach(function (el) { el.textContent = d.rotulo; });
    var noites = (($('[data-q-valores] .pv-preco small', h) || {}).textContent || '').split(' · ')[1];
    var html = '';
    if (!isNaN(milhas)) html += '<div class="pv-milhas"><b>' + pontos(milhas) + ' pontos</b>' + (taxa ? '<small>+ ' + brl(taxa) + ' de taxas</small>' : '') + '</div>';
    html += '<div class="pv-preco">' + (!isNaN(venda) ? '<small>Venda' + (noites ? ' · ' + noites : '') + '</small><b></b>'
      : !isNaN(emReais) ? '<small>Em reais</small><b></b>' : '<small>Venda</small><b class="pv-consulta"></b>') + '</div>';
    var valores = $('[data-q-valores]', h); valores.innerHTML = html;
    $('.pv-preco b', valores).textContent = !isNaN(venda) ? brl(venda) : !isNaN(emReais) ? brl(emReais) : (isNaN(milhas) ? 'sem preço' : 'sem preço na lista');
    var copiar = $('[data-q-copiar]', h); if (copiar && d.texto) copiar.dataset.copiar = d.texto;  /* data-texto: com data-copiar o rádio viraria um botão Copiar (base.html) */
    var mandar = $('[data-q-mandar]', h);
    if (mandar) { mandar.hidden = isNaN(venda); $('[data-q-preco]', mandar).value = isNaN(venda) ? '' : d.venda; $('[data-q-quarto]', mandar).value = d.rotulo; }
    var contas = $('[data-q-contas]', h); if (contas) { contas.hidden = !d.contas; if (d.contas) contas.href = d.contas; }
    var acima = $('[data-q-acima]', h); if (acima) acima.hidden = !d.acima;
    var custo = $('[data-q-custo]', h);
    if (custo && !isNaN(milhas)) {
      custo.textContent = d.custo === '' ? 'sem custo no estoque' : 'custo no estoque ' + brl(d.custo) + (d.lucro === '' ? '' : ' · ');
      if (d.lucro !== '') { var b = document.createElement('b'); b.className = parseFloat(d.lucro) >= 0 ? 'mais' : 'menos'; b.textContent = 'lucro ' + brl(d.lucro); custo.appendChild(b); }
    }
    h.classList.remove('q-mudou'); void h.offsetWidth; h.classList.add('q-mudou');
  }
  document.addEventListener('change', function (e) {
    if (e.target.matches && e.target.matches('.ht-quartos input[type="radio"]')) escolherQuarto(e.target);
  });
  document.addEventListener('click', function (e) {   /* tocar no hotel (fora dos botões) abre ou fecha os quartos */
    var h = e.target.closest && e.target.closest('.ht-hotel.com-quartos');
    if (!h || e.target.closest('a, button, input, label, select, summary, form, .ht-quartos')) return;
    if (window.getSelection && String(window.getSelection())) return;   /* estava selecionando texto */
    var det = $('.ht-quartos', h); det.open = !det.open;
    if (det.open) { var marcado = $('input:checked', det); if (marcado) marcado.focus({ preventScroll: true }); }
  });

  /* ---------- Hotéis em milhas: a busca acontecendo e a lista ---------- */
  var raiz = $('[data-ht-resultado]');
  if (!raiz) return;
  var form = forms[0];
  var CFG = window.BUSCA_HOTEIS || {};
  var resumo = $('[data-resumo-busca]'), secaoBusca = $('[data-busca]'), alterar = $('[data-alterar]');
  var andamento = $('[data-andamento]'), titulo = $('[data-titulo]', andamento), cartoes = $('[data-cias]');
  var corpo = $('[data-corpo]'), listaH = $('[data-lista]'), contagem = $('[data-contagem]'), ordem = $('[data-ordem]');
  var vazio = $('[data-vazio]'), filtros = $('[data-filtros]'), fPontos = $('[data-f-pontos]');
  var escondidos = {}, buscando = false;
  if (filtros && matchMedia('(max-width: 900px)').matches) filtros.open = false;

  function hoteis() { return $$('.ht-hotel', listaH); }
  var reais = function (n) { return 'R$ ' + Math.round(n).toLocaleString('pt-BR'); };
  var porPontos = true;   /* a faixa de valor é em pontos; sem pontos na resposta (Smiles em reais), em reais */
  function valorDe(h) { return parseFloat(porPontos ? h.dataset.milhas : (h.dataset.venda || h.dataset.reais)); }
  function faixa() {
    porPontos = hoteis().some(function (h) { return !isNaN(parseFloat(h.dataset.milhas)); });
    $('[data-f-faixa-titulo]').textContent = porPontos ? 'Pontos' : 'Preço (R$)';
    var fmt = porPontos ? pontos : reais;
    var valores = hoteis().map(valorDe).filter(function (n) { return !isNaN(n); });
    if (!valores.length) { fPontos.disabled = true; $('[data-f-min]').textContent = '—'; $('[data-f-max]').textContent = '—'; return; }
    var min = Math.floor(Math.min.apply(null, valores)), mx = Math.ceil(Math.max.apply(null, valores));
    var noMaximo = !fPontos.dataset.mexido || parseFloat(fPontos.value) >= parseFloat(fPontos.max);
    fPontos.disabled = false; fPontos.min = min; fPontos.max = mx; fPontos.step = Math.max(1, Math.round((mx - min) / 100));
    if (noMaximo) fPontos.value = mx;
    $('[data-f-min]').textContent = fmt(min);
    $('[data-f-max]').textContent = fmt(fPontos.value);
  }

  /* ---------- filtros que dependem do que veio: regime, cancelamento, nota, distância e comodidades ---------- */
  var REGIMES = ['Somente quarto', 'Café da manhã', 'Meia pensão', 'Pensão completa', 'All inclusive'];
  var centro = null;
  function lista(h, campo) { return (h.dataset[campo] || '').split('|').filter(Boolean); }
  function km(a, b, c, d) {
    var r = Math.PI / 180, x = Math.sin((c - a) * r / 2), y = Math.sin((d - b) * r / 2);
    return 12742 * Math.asin(Math.sqrt(x * x + Math.cos(a * r) * Math.cos(c * r) * y * y));
  }
  function mediana(v) { v = v.slice().sort(function (a, b) { return a - b; }); var m = v.length >> 1; return v.length % 2 ? v[m] : (v[m - 1] + v[m]) / 2; }
  function medirDistancias() {   /* o centro = a mediana das posições (resiste a um hotel perdido longe) */
    var com = hoteis().filter(function (h) { return h.dataset.lat && h.dataset.lng; });
    centro = com.length >= 3 ? [mediana(com.map(function (h) { return +h.dataset.lat; })), mediana(com.map(function (h) { return +h.dataset.lng; }))] : null;
    hoteis().forEach(function (h) {
      var selo = h.querySelector('[data-distancia]');
      if (!centro || !h.dataset.lat) { delete h.dataset.km; if (selo) selo.hidden = true; return; }
      var d = km(centro[0], centro[1], +h.dataset.lat, +h.dataset.lng);
      h.dataset.km = d.toFixed(2);
      if (selo) { selo.hidden = false; selo.textContent = (d < 1 ? Math.round(d * 1000) + ' m' : d.toFixed(1).replace('.', ',') + ' km') + ' do centro'; }
    });
  }
  function marcados(sel) { return $$(sel + ':checked').map(function (c) { return c.value; }); }
  function caixas(alvo, nomes, contas, sel, nomeAttr) {   /* monta as opções mantendo o que estava marcado */
    var antes = marcados(sel), lugar = $(alvo);
    lugar.innerHTML = '';
    nomes.forEach(function (n) {
      var l = document.createElement('label'); l.className = 'pv-marcar';
      l.innerHTML = '<input type="checkbox" ' + nomeAttr + '><span></span>';
      var c = l.querySelector('input'); c.value = n; c.checked = antes.indexOf(n) !== -1;
      l.querySelector('span').textContent = n + ' (' + contas[n] + ')';
      lugar.appendChild(l);
    });
  }
  function montarFiltros() {
    var todos = hoteis(), contaR = {}, contaC = {}, reemb = 0, notas = 0;
    todos.forEach(function (h) {
      lista(h, 'regimes').forEach(function (r) { contaR[r] = (contaR[r] || 0) + 1; });
      lista(h, 'comodidades').forEach(function (c) { contaC[c] = (contaC[c] || 0) + 1; });
      if (h.dataset.reembolsavel) reemb++;
      if (h.dataset.nota) notas++;
    });
    var regimes = Object.keys(contaR).sort(function (a, b) { var x = REGIMES.indexOf(a), y = REGIMES.indexOf(b); return (x < 0 ? 99 : x) - (y < 0 ? 99 : y) || a.localeCompare(b); });
    caixas('[data-f-regimes]', regimes, contaR, '[data-f-regime]', 'data-f-regime');
    $('[data-f-bloco="regime"]').hidden = !regimes.length;
    var comuns = Object.keys(contaC).filter(function (c) { return contaC[c] >= 2 || todos.length < 4; })
      .sort(function (a, b) { return contaC[b] - contaC[a] || a.localeCompare(b); }).slice(0, 10);
    caixas('[data-f-comodidades]', comuns, contaC, '[data-f-comodidade]', 'data-f-comodidade');
    $('[data-f-bloco="comodidades"]').hidden = !comuns.length;
    $('[data-f-bloco="cancelamento"]').hidden = !reemb;
    $('[data-f-n-reembolsavel]').textContent = reemb ? '(' + reemb + ')' : '';
    $('[data-f-bloco="nota"]').hidden = !notas;
    medirDistancias();
    $('[data-f-bloco="distancia"]').hidden = !centro;
  }
  function aplicar() {
    var limite = parseFloat(fPontos.value), noMaximo = fPontos.disabled || limite >= parseFloat(fPontos.max);
    var estrelas = marcados('[data-f-estrelas]'), regimes = marcados('[data-f-regime]'), comod = marcados('[data-f-comodidade]');
    var soReemb = $('[data-f-reembolsavel]').checked;
    var notaMin = parseFloat(($('[data-f-nota]:checked') || {}).value || 0), distMax = parseFloat(($('[data-f-dist]:checked') || {}).value || 0);
    var nome = ($('[data-f-nome]').value || '').trim().toLowerCase();
    var visiveis = 0, longe = 0, todos = hoteis();
    todos.forEach(function (h) {
      var m = valorDe(h), e = +h.dataset.estrelas, d = parseFloat(h.dataset.km);
      var faixaE = e >= 5 ? '5' : e === 4 ? '4' : e === 3 ? '3' : '0';
      var meus = lista(h, 'regimes'), tem = lista(h, 'comodidades');
      var foraDaCidade = !isNaN(d) && d > 60;
      if (foraDaCidade) longe++;
      var ok = !escondidos[h.dataset.provedor] && estrelas.indexOf(faixaE) !== -1 && (noMaximo || isNaN(m) || m <= limite)
        && (!regimes.length || regimes.some(function (r) { return meus.indexOf(r) !== -1; }))
        && comod.every(function (c) { return tem.indexOf(c) !== -1; })
        && (!soReemb || h.dataset.reembolsavel) && (!notaMin || parseFloat(h.dataset.nota) >= notaMin)
        && (!distMax || (!isNaN(d) && d <= distMax)) && !foraDaCidade
        && (!nome || h.dataset.nome.indexOf(nome) !== -1);
      h.hidden = !ok; if (ok) visiveis++;
    });
    contagem.textContent = todos.length ? (visiveis === todos.length ? todos.length + (todos.length === 1 ? ' hotel' : ' hotéis') : visiveis + ' de ' + todos.length + ' hotéis') + (longe ? ' · ' + longe + ' longe do destino, escondido' + (longe > 1 ? 's' : '') : '') : '';
    vazio.hidden = visiveis > 0 || buscando;
    $('[data-vazio-texto]').textContent = todos.length ? 'Nenhum hotel com esses filtros. Mude os filtros.' : 'Nenhum provedor devolveu hotel nessas datas (nada foi cobrado). Tente outras datas.';
  }
  function chave(h) {
    var o = ordem.value;
    if (o === 'venda') { var v = parseFloat(h.dataset.venda || h.dataset.reais); return isNaN(v) ? 1e12 + (+h.dataset.milhas || 0) : v; }
    if (o === 'estrelas') return -(+h.dataset.estrelas);
    if (o === 'nota') return -(parseFloat(h.dataset.nota) || 0);
    if (o === 'distancia') { var d = parseFloat(h.dataset.km); return isNaN(d) ? 1e9 : d; }
    if (o === 'nome') return 0;
    var m = parseFloat(h.dataset.milhas); if (!isNaN(m)) return m;
    var r = parseFloat(h.dataset.venda || h.dataset.reais); return isNaN(r) ? 1e12 : 1e11 + r;
  }
  function ordenar() {
    hoteis().sort(function (a, b) {
      return ordem.value === 'nome' ? a.dataset.nome.localeCompare(b.dataset.nome, 'pt-BR') : chave(a) - chave(b) || a.dataset.nome.localeCompare(b.dataset.nome, 'pt-BR');
    }).forEach(function (h) { listaH.appendChild(h); });
  }
  ordem.addEventListener('change', ordenar);
  fPontos.addEventListener('input', function () { fPontos.dataset.mexido = '1'; $('[data-f-max]').textContent = (porPontos ? pontos : reais)(fPontos.value); aplicar(); });
  filtros.addEventListener('change', aplicar);
  $('[data-f-nome]').addEventListener('input', aplicar);
  $('[data-f-limpar]').addEventListener('click', function () {
    $$('[data-f-estrelas]').forEach(function (c) { c.checked = true; });
    $$('[data-f-regime], [data-f-comodidade], [data-f-reembolsavel]').forEach(function (c) { c.checked = false; });
    $$('[data-f-nota][value="0"], [data-f-dist][value="0"]').forEach(function (c) { c.checked = true; });
    $('[data-f-nome]').value = '';
    delete fPontos.dataset.mexido; escondidos = {};
    $$('.pv-cia-cartao', cartoes).forEach(function (b) { b.setAttribute('aria-pressed', 'true'); });
    faixa(); aplicar();
  });
  cartoes.addEventListener('click', function (ev) {
    var b = ev.target.closest('.pv-cia-cartao'); if (!b) return;
    var mostrarB = b.getAttribute('aria-pressed') !== 'true';
    b.setAttribute('aria-pressed', mostrarB ? 'true' : 'false');
    escondidos[b.dataset.programa] = !mostrarB; aplicar();
  });
  alterar.addEventListener('click', function () {
    var abrir = secaoBusca.hidden;
    secaoBusca.hidden = !abrir;
    alterar.setAttribute('aria-expanded', abrir ? 'true' : 'false');
    alterar.querySelector('span').textContent = abrir ? 'Fechar' : 'Alterar busca';
    if (abrir) secaoBusca.scrollIntoView({ block: 'start', behavior: 'smooth' });
  });
  var deNovo = $('[data-de-novo]');
  if (deNovo) deNovo.addEventListener('click', function () {
    form.hotelBuscar(true);
  });

  function textoProv(c) {
    if (c.estado === 'buscando') return 'Buscando…';
    if (c.estado === 'ok') return c.voos + (c.voos === 1 ? ' hotel' : ' hotéis') + (c.menor != null ? ' · desde <b>' + pontos(c.menor) + ' pts</b>' : '');
    if (c.estado === 'vazio') return 'Sem hotel nessas datas';
    if (c.estado === 'erro') return c.recado || 'Não respondeu';
    return 'Na fila';
  }
  function pintar(c) {
    var b = cartoes.querySelector('[data-programa="' + c.programa + '"]'); if (!b) return;
    var st = b.querySelector('[data-status]');
    b.dataset.estado = c.estado; st.classList.add('trocando');
    setTimeout(function () { st.innerHTML = textoProv(c); st.classList.remove('trocando'); }, 110);
  }
  function chegar(html) {
    if (!html) return;
    var molde = document.createElement('template'); molde.innerHTML = html;
    var novos = $$('.ht-hotel', molde.content);
    novos.forEach(function (h, k) { h.classList.add('chegando'); h.style.setProperty('--i', Math.min(k, 8)); listaH.appendChild(h); });
    montarFiltros(); ordenar(); faixa(); aplicar();
    setTimeout(function () { novos.forEach(function (h) { h.classList.remove('chegando'); }); }, 900);
  }

  window.HOTEIS_INICIAR = function (p, pronto) {
    buscando = true;
    var r = function (k, v) { $('[data-r="' + k + '"]').textContent = v; };
    r('destino', p.destino); r('entrada', p.entrada); r('saida', p.saida); r('hospedes', p.hospedes);
    r('noites', p.noites + (p.noites === 1 ? ' noite' : ' noites'));
    resumo.hidden = false; secaoBusca.hidden = true;
    alterar.setAttribute('aria-expanded', 'false'); alterar.querySelector('span').textContent = 'Alterar busca';
    listaH.innerHTML = ''; escondidos = {}; delete fPontos.dataset.mexido; corpo.hidden = false;
    var campos = $('[data-campos-brutos]'); if (campos) campos.hidden = true;
    cartoes.innerHTML = '';
    p.companhias.forEach(function (c, i) {
      var b = document.createElement('button');
      b.type = 'button'; b.className = 'pv-cia-cartao ht-prov-cartao'; b.dataset.programa = c.programa; b.dataset.estado = 'esperando';
      b.setAttribute('aria-pressed', 'true'); b.style.setProperty('--i', i);
      b.innerHTML = '<span class="ht-prov-topo"><img class="pv-cia-logo" alt="" draggable="false"><span class="ht-prov-nome"></span></span><span class="pv-cia-status"><span class="pt-giro" aria-hidden="true"></span><span data-status>Na fila</span></span>';
      var img = b.querySelector('img'); img.src = c.logo; img.dataset.cor = c.cor;
      b.querySelector('.ht-prov-nome').textContent = c.companhia;
      cartoes.appendChild(b);
    });
    (p.sem_destino || []).forEach(function (nome) {   /* o provedor que não tem este destino: avisa, sem buscar */
      var b = document.createElement('div');
      b.className = 'pv-cia-cartao ht-prov-cartao'; b.dataset.estado = 'vazio';
      b.innerHTML = '<span class="ht-prov-topo"><span class="ht-prov-nome"></span></span><span class="pv-cia-status"></span>';
      b.querySelector('.ht-prov-nome').textContent = nome;
      b.querySelector('.pv-cia-status').textContent = 'Não tem este destino';
      cartoes.appendChild(b);
    });
    $('[data-de]', andamento).textContent = p.entrada_curta; $('[data-para]', andamento).textContent = p.saida_curta;
    andamento.classList.remove('pronto'); andamento.hidden = false;
    andamento.style.setProperty('--p', 0);
    resumo.scrollIntoView({ block: 'start', behavior: 'smooth' });
    var total = p.etapas.length, prontas = 0, achadosT = 0, ids = [], rodando = {};
    function tituloAgora() {
      var nomes = p.companhias.filter(function (c) { return rodando[c.programa]; }).map(function (c) { return c.companhia; });
      titulo.textContent = (nomes.length ? 'Buscando ' + nomes.join(', ') + '…' : 'Buscando…') + ' (' + prontas + '/' + total + ' concluídas)';
    }
    function terminar() {
      buscando = false;
      titulo.textContent = achadosT ? 'Busca concluída · ' + achadosT + (achadosT === 1 ? ' hotel encontrado' : ' hotéis encontrados') : 'Busca concluída · nenhum hotel nessas datas';
      andamento.classList.add('pronto'); aplicar();
      if (p.endereco_base && ids.length) {
        var q = new URLSearchParams(p.endereco_base.split('?')[1] || ''); q.set('busca', ids.join(','));
        history.replaceState(null, '', p.endereco_base.split('?')[0] + '?' + q.toString());
      }
      if (pronto) pronto();
    }
    p.etapas.forEach(function (e) {
      rodando[e.programa] = true; pintar({ programa: e.programa, estado: 'buscando' }); tituloAgora();
      fetch(e.url, { method: 'POST', body: new URLSearchParams(e.dados), headers: { 'x-requested-with': 'fetch' }, credentials: 'same-origin' })
        .then(function (resp) { return resp.json(); })
        .then(function (res) {
          if (res.busca_id) ids.push(res.busca_id);
          achadosT += res.voos || 0;
          chegar(res.html);
          pintar({ programa: e.programa, estado: res.estado || 'erro', voos: res.voos || 0, menor: res.menor, recado: res.recado });
        })
        .catch(function () { pintar({ programa: e.programa, estado: 'erro', recado: 'Sem conexão' }); })
        .then(function () {
          rodando[e.programa] = false; prontas++;
          andamento.style.setProperty('--p', prontas / total);
          if (prontas >= total) terminar(); else tituloAgora();
        });
    });
    if (!total) terminar();
  };

  if (hoteis().length || (CFG.ids || []).length) { montarFiltros(); ordenar(); faixa(); aplicar(); }
  if (CFG.auto && form.checkValidity() && form.requestSubmit) setTimeout(function () { form.requestSubmit(); }, 50);
})();
