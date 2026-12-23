/* Busca de voos em milhas, no desenho do dono (15/12): companhias com logo, todas buscando ao mesmo tempo, os voos
   chegando na lista, filtros, ida/volta e o valor total. Usada no Portal das agências e no MVO (Buscar voos).
   Configuração em window.BUSCA_VOOS: aeroportos, nacionais, soInternacional, busca (portal) e ids (MVO). */
(function () {
  'use strict';
  var CFG = window.BUSCA_VOOS || {};
  var AEROPORTOS = CFG.aeroportos || [];
  var form = document.getElementById('form-voos');
  var botao = document.getElementById('botao-buscar');
  var RAIZ = form.closest('[data-voos-raiz]') || document;   /* Fila de envio: a busca mora num bloco, ao lado de outros */
  var erro = RAIZ.querySelector('[data-erro]');
  var cias = Array.prototype.slice.call(form.querySelectorAll('input[name="programa"]'));
  var todas = form.querySelector('[data-todas]');
  var volta = form.querySelector('[data-volta]'), dataVolta = document.getElementById('data_volta');
  var dataIda = document.getElementById('data_ida');
  var NACIONAIS = CFG.nacionais || [], SO_INTERNACIONAL = CFG.soInternacional || [];
  var codigoDe = function (k) {   /* o código escolhido na lista, ou as 3 letras digitadas */
    var c = form.querySelectorAll('[data-lugar]')[k], cod = c.querySelector('input[type="hidden"]').value;
    var txt = c.querySelector('input[type="text"]').value.trim();
    return (cod || (/^[a-z]{3}$/i.test(txt) ? txt : '')).toUpperCase();
  };
  var semAcento = function (s) { return (s || '').normalize('NFD').replace(/[̀-ͯ]/g, '').toLowerCase(); };

  /* ---------- tipo de viagem e companhias ---------- */
  function tipo() { return form.querySelector('input[name="tipo"]:checked').value; }
  function atualizar() {
    var idaVolta = tipo() === 'ida_volta';
    form.dataset.tipo = tipo();
    volta.hidden = !idaVolta;
    dataVolta.required = idaVolta;
    if (!idaVolta) dataVolta.value = '';
    document.querySelector('[data-rotulo-datas]').textContent = idaVolta ? 'Ida e volta' : 'Ida';
    var nac = NACIONAIS.indexOf(codigoDe(0)) !== -1 && NACIONAIS.indexOf(codigoDe(1)) !== -1;
    cias.forEach(function (c) {   /* rota dentro do Brasil: a TAP fica de fora (não faz voo nacional) */
      if (SO_INTERNACIONAL.indexOf(c.value) === -1) return;
      var rotulo = c.closest('.pt-cia');
      if (nac && !c.disabled) { c.dataset.antes = c.checked ? '1' : ''; c.checked = false; c.disabled = true; }
      else if (!nac && c.disabled) { c.disabled = false; c.checked = c.dataset.antes === '1'; }
      rotulo.classList.toggle('fora', nac);
      rotulo.title = nac ? 'A TAP não faz voos dentro do Brasil' : '';
    });
    var aviso = form.querySelector('[data-so-internacional]');
    aviso.hidden = !nac;
    var marcadas = cias.filter(function (c) { return c.checked; }).length;
    var max = form.querySelector('[data-max]');   /* MVO: quanto a busca pode gastar */
    if (max) { var n = marcadas * (idaVolta ? 2 : 1); max.textContent = n + (n === 1 ? ' crédito' : ' créditos'); }
    var possiveis = cias.filter(function (c) { return !c.disabled; }).length;
    todas.textContent = marcadas === possiveis ? 'Desmarcar todas' : 'Marcar todas';
  }
  todas.addEventListener('click', function () {
    var livres = cias.filter(function (c) { return !c.disabled; });
    var marcar = livres.some(function (c) { return !c.checked; });
    livres.forEach(function (c) { c.checked = marcar; });
    atualizar();
  });
  form.addEventListener('change', atualizar);
  /* datas: o calendário abre assim que toca no campo; escolhida a ida, já abre o da volta */
  function abrirCalendario(campo) { try { if (campo.showPicker) campo.showPicker(); } catch (e) { /* o navegador não deixou */ } }
  [dataIda, dataVolta].forEach(function (campo) {
    campo.addEventListener('click', function () { abrirCalendario(campo); });
    campo.addEventListener('focus', function () { abrirCalendario(campo); });
  });
  form.querySelector('.pt-datas').addEventListener('click', function (ev) {
    if (ev.target.tagName === 'INPUT') return;
    var campo = !dataIda.value || volta.hidden ? dataIda : dataVolta;
    campo.focus();
  });
  dataIda.addEventListener('change', function () {
    dataVolta.min = dataIda.value || dataVolta.min;
    if (dataVolta.value && dataIda.value && dataVolta.value < dataIda.value) dataVolta.value = '';
    if (!volta.hidden && dataIda.value && !dataVolta.value) setTimeout(function () { dataVolta.focus(); }, 60);
  });

  /* ---------- De / Para: lista de aeroportos ---------- */
  var caixas = Array.prototype.slice.call(form.querySelectorAll('[data-lugar]'));
  caixas.forEach(function (caixa) {
    var texto = caixa.querySelector('input[type="text"]'), codigo = caixa.querySelector('input[type="hidden"]');
    var lista = caixa.querySelector('.pt-sugestoes'), ativo = -1, achados = [];
    function fechar() { lista.hidden = true; texto.setAttribute('aria-expanded', 'false'); ativo = -1; }
    function escolher(a) { codigo.value = a[0]; texto.value = a[1]; fechar(); atualizar(); }
    function mostrar() {
      var q = semAcento(texto.value.trim());
      codigo.value = '';
      if (!q) { fechar(); return; }
      achados = AEROPORTOS.filter(function (a) { return semAcento(a[1]).indexOf(q) !== -1 || a[0].toLowerCase() === q; })
        .map(function (a, i) {   /* código igual, depois nome que começa com o texto, depois palavra que começa */
          var nome = semAcento(a[1]), peso = a[0].toLowerCase() === q ? 0 : nome.indexOf(q) === 0 ? 1 : (' ' + nome).indexOf(' ' + q) !== -1 ? 2 : 3;
          return { a: a, peso: peso, i: i };
        })
        .sort(function (x, y) { return x.peso - y.peso || x.i - y.i; }).map(function (x) { return x.a; }).slice(0, 7);
      lista.innerHTML = '';
      achados.forEach(function (a, i) {
        var li = document.createElement('li');
        li.setAttribute('role', 'option'); li.id = lista.id + '-' + i;
        var cod = document.createElement('b'); cod.textContent = a[0];
        var nome = document.createElement('span'); nome.textContent = a[1].replace(' (' + a[0] + ')', '');
        li.appendChild(cod); li.appendChild(nome);
        li.addEventListener('mousedown', function (ev) { ev.preventDefault(); escolher(a); });
        lista.appendChild(li);
      });
      lista.hidden = !achados.length;
      texto.setAttribute('aria-expanded', achados.length ? 'true' : 'false');
    }
    function realcar(i) {
      var itens = lista.children;
      if (!itens.length) return;
      ativo = (i + itens.length) % itens.length;
      Array.prototype.forEach.call(itens, function (li, k) { li.setAttribute('aria-selected', k === ativo ? 'true' : 'false'); });
      texto.setAttribute('aria-activedescendant', itens[ativo].id);
    }
    texto.addEventListener('input', mostrar);
    texto.addEventListener('keydown', function (ev) {
      if (lista.hidden) return;
      if (ev.key === 'ArrowDown') { ev.preventDefault(); realcar(ativo + 1); }
      else if (ev.key === 'ArrowUp') { ev.preventDefault(); realcar(ativo - 1); }
      else if (ev.key === 'Enter' && ativo >= 0) { ev.preventDefault(); escolher(achados[ativo]); }
      else if (ev.key === 'Escape') fechar();
    });
    texto.addEventListener('blur', function () {
      if (!codigo.value && achados.length === 1) escolher(achados[0]);
      fechar();
    });
  });
  var trocar = form.querySelector('[data-trocar]');
  trocar.addEventListener('click', function () {
    var a = caixas[0].querySelectorAll('input'), b = caixas[1].querySelectorAll('input');
    for (var k = 0; k < 2; k++) { var t = a[k].value; a[k].value = b[k].value; b[k].value = t; }
    trocar.classList.toggle('virado');
    atualizar();
  });

  /* ---------- Fila de envio: só o formulário; a busca abre na tela Buscar voos, já buscando ---------- */
  if (CFG.soFormulario) {
    form.addEventListener('submit', function (ev) {
      caixas.forEach(function (c) {   /* digitou e não escolheu na lista: vai o texto, o servidor tenta achar */
        var cod = c.querySelector('input[type="hidden"]');
        if (!cod.value) cod.value = c.querySelector('input[type="text"]').value.trim();
      });
      if (!cias.some(function (c) { return c.checked; })) {
        ev.preventDefault();
        if (erro) { erro.textContent = 'Marque pelo menos uma companhia.'; erro.hidden = false; }
        return;
      }
      setTimeout(function () { botao.disabled = true; botao.classList.add('carregando'); botao.querySelector('span').textContent = 'Abrindo…'; }, 0);
    });
    window.addEventListener('pageshow', function () { botao.disabled = false; botao.classList.remove('carregando'); botao.querySelector('span').textContent = 'Buscar voos'; });
    atualizar();
    return;
  }

  /* ---------- resultados: lista, filtros, ordem e escolha ---------- */
  var BUSCA = CFG.busca || 0;   /* portal: o nº da busca; MVO: não usa */
  var IDS = CFG.ids || { ida: [], volta: [] };   /* MVO: as buscas do Voe Milhas de cada sentido */
  var reais = function (v) { return Number(v).toLocaleString('pt-BR', { style: 'currency', currency: 'BRL' }); };
  var $ = function (s, raiz) { return (raiz || RAIZ).querySelector(s); };
  var $$ = function (s, raiz) { return Array.prototype.slice.call((raiz || RAIZ).querySelectorAll(s)); };
  var BLOCO = CFG.naFila ? form.closest('.bloco') : null;   /* com resultado, o bloco da Fila ocupa a largura toda */
  var secaoBusca = $('[data-busca]'), resumoBusca = $('[data-resumo-busca]'), alterar = $('[data-alterar]');
  var andamento = $('[data-andamento]'), tituloAnd = $('[data-titulo]', andamento), cartoesCia = $('[data-cias]');
  var corpo = $('[data-corpo]'), listas = { ida: $('[data-lista="ida"]'), volta: $('[data-lista="volta"]') };
  var abas = $$('[data-aba]'), contagem = $('[data-contagem]'), ordem = $('[data-ordem]'), vazio = $('[data-vazio]');
  var fPreco = $('[data-f-preco]'), barra = $('[data-total-barra]');
  var filtros = $('[data-filtros]');
  var sentidoAtual = 'ida', escondidas = {}, temVolta = !$('[data-aba="volta"]').hidden;

  function mostrarRecado(texto, tipo) {   /* recado depois da busca (MVO: o mais barato e a Fila de envio) */
    var caixa = $('[data-recado-busca]');
    if (!caixa) return;
    caixa.className = 'aviso ' + (tipo || 'ok');
    caixa.textContent = texto; caixa.hidden = false;
    if (CFG.naFila && /entrou na Fila/.test(texto)) {   /* a lista desta mesma tela ainda não mostra a promoção nova */
      var b = document.createElement('button');
      b.type = 'button'; b.className = 'pt-link'; b.textContent = 'Atualizar a lista';
      b.addEventListener('click', function () { location.reload(); });
      caixa.appendChild(document.createTextNode(' ')); caixa.appendChild(b);
    }
  }
  function avisar(texto) { erro.textContent = texto; erro.hidden = !texto; if (texto) erro.scrollIntoView({ block: 'nearest', behavior: 'smooth' }); }
  if (matchMedia('(max-width: 900px)').matches) filtros.open = false;

  function cartoesVoo(sentido) { return $$('.pv-voo', sentido ? listas[sentido] : document); }
  function faixaDePreco() {
    var precos = cartoesVoo().map(function (c) { return parseFloat(c.dataset.preco); }).filter(function (n) { return !isNaN(n); });
    if (!precos.length) { fPreco.disabled = true; $('[data-f-min]').textContent = '—'; $('[data-f-max]').textContent = '—'; return; }
    var min = Math.floor(Math.min.apply(null, precos)), max = Math.ceil(Math.max.apply(null, precos));
    var noMaximo = !fPreco.dataset.mexido || parseFloat(fPreco.value) >= parseFloat(fPreco.max);
    fPreco.disabled = false; fPreco.min = min; fPreco.max = max;
    if (noMaximo) fPreco.value = max;
    $('[data-f-min]').textContent = reais(min);
    $('[data-f-max]').textContent = reais(fPreco.value);
  }
  function aplicar() {
    var limite = parseFloat(fPreco.value), noMaximo = fPreco.disabled || limite >= parseFloat(fPreco.max);
    var paradas = $$('[data-f-paradas]:checked').map(function (c) { return +c.value; });
    var horas = $$('[data-f-hora]:checked').map(function (c) { return c.value.split('-').map(Number); });
    var visiveis = 0;
    cartoesVoo().forEach(function (c) {
      var preco = parseFloat(c.dataset.preco), p = Math.min(+c.dataset.paradas, 2), s = +c.dataset.saida;
      var ok = !escondidas[c.dataset.programa] && paradas.indexOf(p) !== -1 &&
        horas.some(function (h) { return s >= h[0] && s < h[1]; }) && (noMaximo || (!isNaN(preco) && preco <= limite));
      c.hidden = !ok;
      if (ok && c.dataset.sentido === sentidoAtual) visiveis++;
    });
    var total = cartoesVoo(sentidoAtual).length;
    contagem.textContent = total ? (visiveis === total ? total + (total === 1 ? ' voo' : ' voos') : visiveis + ' de ' + total + ' voos') : '';
    vazio.hidden = visiveis > 0 || buscando;
    $('[data-vazio-texto]').textContent = total ? 'Nenhum voo com esses filtros. Mude os filtros.' : 'Nenhuma companhia devolveu voo nesta data. Tente outra data.';
  }
  function chaveOrdem(c) {
    var o = ordem.value, preco = parseFloat(c.dataset.preco);
    if (o === 'preco') return isNaN(preco) ? 1e9 + (+c.dataset.milhas) : preco;
    return +c.dataset[o === 'saida' ? 'saida' : o];
  }
  function ordenar(sentido) {
    var lista = listas[sentido];
    cartoesVoo(sentido).sort(function (a, b) { return chaveOrdem(a) - chaveOrdem(b); }).forEach(function (c) { lista.appendChild(c); });
  }
  function mostrarSentido(s) {
    sentidoAtual = s;
    abas.forEach(function (a) { a.setAttribute('aria-selected', a.dataset.aba === s ? 'true' : 'false'); });
    listas.ida.hidden = s !== 'ida'; listas.volta.hidden = s !== 'volta';
    aplicar();
  }
  abas.forEach(function (a) { a.addEventListener('click', function () { mostrarSentido(a.dataset.aba); }); });
  ordem.addEventListener('change', function () { ordenar('ida'); ordenar('volta'); });
  fPreco.addEventListener('input', function () { fPreco.dataset.mexido = '1'; $('[data-f-max]').textContent = reais(fPreco.value); aplicar(); });
  filtros.addEventListener('change', aplicar);
  $('[data-f-limpar]').addEventListener('click', function () {
    $$('[data-f-paradas], [data-f-hora]').forEach(function (c) { c.checked = true; });
    delete fPreco.dataset.mexido; fPreco.value = fPreco.max; escondidas = {};
    $$('.pv-cia-cartao').forEach(function (b) { b.setAttribute('aria-pressed', 'true'); });
    faixaDePreco(); aplicar();
  });
  cartoesCia.addEventListener('click', function (ev) {
    var b = ev.target.closest('.pv-cia-cartao');
    if (!b) return;
    var mostrar = b.getAttribute('aria-pressed') !== 'true';
    b.setAttribute('aria-pressed', mostrar ? 'true' : 'false');
    escondidas[b.dataset.programa] = !mostrar;
    aplicar();
  });

  /* escolha de ida e volta e o valor total */
  function escolhido(sentido) { var r = $('input[name="escolha-' + sentido + '"]:checked'); return r ? r.closest('.pv-voo') : null; }
  function atualizarTotal() {
    var ida = escolhido('ida'), volta = temVolta ? escolhido('volta') : null;
    cartoesVoo().forEach(function (c) { c.classList.toggle('escolhido', c === ida || c === volta); });
    if (!ida && !volta) { barra.hidden = true; document.body.classList.remove('com-total'); return; }
    $('[data-escolha-ida]').textContent = ida ? 'Ida: ' + ida.dataset.resumo : 'Ida: escolha um voo';
    var ev = $('[data-escolha-volta]'); ev.hidden = !temVolta;
    ev.textContent = volta ? 'Volta: ' + volta.dataset.resumo : 'Volta: escolha um voo';
    var completos = ida && (!temVolta || volta);
    var soma = completos && ida.dataset.total && (!volta || volta.dataset.total) ? parseFloat(ida.dataset.total) + (volta ? parseFloat(volta.dataset.total) : 0) : null;
    var valor = $('[data-total-valor]');
    valor.classList.add('trocando');
    setTimeout(function () { valor.textContent = soma != null ? reais(soma) : (completos ? 'sob consulta' : '—'); valor.classList.remove('trocando'); }, 110);
    var pax = +($('[data-r="passageiros"]').textContent || 1);
    $('[data-total-legenda]').textContent = 'Valor total' + (pax > 1 ? ' (' + pax + ' passageiros)' : '') + ', com taxas';
    var pedir = $('[data-pedir]');
    pedir.classList.toggle('desligado', !completos);
    if (pedir.tagName === 'A') {
      pedir.href = completos ? '/portal/pedir?' + new URLSearchParams(Object.assign({ b: BUSCA, voo: ida.dataset.chave }, volta ? { voo_volta: volta.dataset.chave } : {})) : '#';
    } else {   /* MVO: o botão manda pelo WhatsApp; os campos são do "pôr na Fila de envio" (o par vira promoção) */
      var campo = function (n, v) { var c = barra.querySelector('[name="' + n + '"]'); if (c) c.value = v || ''; };
      campo('ida', ida ? ida.dataset.busca : ''); campo('voo', ida ? ida.dataset.chave : '');
      campo('volta', volta ? volta.dataset.busca : ''); campo('voo_volta', volta ? volta.dataset.chave : '');
      pedir.disabled = !completos;
    }
    var copiar = barra.querySelector('[data-copiar-par]');
    if (copiar) copiar.dataset.copiar = textoDoPar(ida, volta);
    barra.hidden = false; document.body.classList.add('com-total');
  }
  document.addEventListener('change', function (ev) {
    if (!ev.target.matches || !ev.target.matches('input[name^="escolha-"]')) return;
    atualizarTotal();
    if (ev.target.name === 'escolha-ida' && temVolta && !escolhido('volta')) setTimeout(function () { mostrarSentido('volta'); }, 260);
  });
  $('[data-pedir]').addEventListener('click', function (ev) {
    if (this.classList.contains('desligado')) { ev.preventDefault(); return; }
    if (this.tagName === 'A') return;                     /* portal: segue para o pedido */
    var ida = escolhido('ida'), volta = temVolta ? escolhido('volta') : null;
    var mesmoPrograma = !volta || !ida || ida.dataset.programa === volta.dataset.programa;
    abrirZap(textoDoPar(ida, volta), [ida, volta].filter(Boolean).map(function (c) { return c.dataset.resumo; }).join(' + '),
             { fila: true, mesmoPrograma: mesmoPrograma });
  });

  /* ---------- mandar pelo WhatsApp (23/12): o MVO pergunta o número e abre o WhatsApp Web com a mensagem ---------- */
  function textoDoPar(ida, volta) {
    /* a ida e a volta (de qualquer programa) numa mensagem só: um aviso no fim e, com as duas, o total */
    var AVISO_VALOR = '\u26a0\ufe0f Valor sujeito a alteração e à disponibilidade.';
    var cartoes = [ida, volta].filter(Boolean);
    var partes = cartoes.map(function (c) {
      return (c.dataset.cotacao || '').split('\n').filter(function (l) { return l.trim() !== AVISO_VALOR; }).join('\n').trim();
    }).filter(Boolean);
    if (!partes.length) return '';
    var texto = partes.join('\n\n');
    if (cartoes.length === 2 && ida.dataset.total && volta.dataset.total) {
      var pax = +(($('[data-r="passageiros"]') || {}).textContent || 1);
      texto += '\n\n\ud83d\udcb0 Total da ida e volta' + (pax > 1 ? ' (' + pax + ' passageiros)' : '') + ': '
        + reais(parseFloat(ida.dataset.total) + parseFloat(volta.dataset.total)) + ', com as taxas';
    }
    return texto + '\n' + AVISO_VALOR;
  }
  function numeroDoZap(valor) {
    /* só os dígitos; DDD + número ganha o 55; devolve '' se não parece um telefone */
    var d = String(valor || '').replace(/\D/g, '').replace(/^0+/, '');
    if (d.length === 10 || d.length === 11) d = '55' + d;
    return d.length >= 12 && d.length <= 15 ? d : '';
  }
  var caixaZap = document.querySelector('[data-zap-caixa]'), resumoZap = '';
  function abrirZap(texto, resumo, opcoes) {
    if (!caixaZap || !caixaZap.showModal) { try { navigator.clipboard.writeText(texto); } catch (e) {} return; }
    opcoes = opcoes || {};
    resumoZap = resumo || '';
    caixaZap.querySelector('#zap-texto').value = texto;
    var erroZap = caixaZap.querySelector('[data-zap-erro]'); erroZap.hidden = true;
    var linha = caixaZap.querySelector('[data-zap-fila-linha]');
    if (linha) {
      linha.hidden = !opcoes.fila;
      linha.querySelector('[data-zap-fila]').hidden = !opcoes.mesmoPrograma;
      linha.querySelector('[data-zap-fila-nao]').hidden = !!opcoes.mesmoPrograma;
    }
    caixaZap.showModal();
    caixaZap.querySelector('#zap-numero').focus();
  }
  if (caixaZap && !caixaZap.dataset.ligado) {
    caixaZap.dataset.ligado = '1';
    caixaZap.querySelector('[data-zap-fechar]').addEventListener('click', function () { caixaZap.close(); });
    caixaZap.addEventListener('click', function (ev) { if (ev.target === caixaZap) caixaZap.close(); });   /* fora da caixa */
    caixaZap.querySelector('[data-zap-form]').addEventListener('submit', function (ev) {
      ev.preventDefault();
      var campoNumero = caixaZap.querySelector('#zap-numero'), erroZap = caixaZap.querySelector('[data-zap-erro]');
      var numero = numeroDoZap(campoNumero.value), texto = caixaZap.querySelector('#zap-texto').value.trim();
      if (!numero || !texto) {
        erroZap.textContent = !numero ? 'Digite o número com o DDD, por exemplo (85) 99999-9999.' : 'A mensagem está vazia.';
        erroZap.hidden = false; (numero ? caixaZap.querySelector('#zap-texto') : campoNumero).focus();
        return;
      }
      /* no computador, direto no WhatsApp Web; no celular, o link que abre o aplicativo */
      var noCelular = /Android|iPhone|iPad|iPod/i.test(navigator.userAgent);
      var endereco = (noCelular ? 'https://api.whatsapp.com/send?phone=' : 'https://web.whatsapp.com/send?phone=')
        + numero + '&text=' + encodeURIComponent(texto);
      window.open(endereco, '_blank', 'noopener');
      try {   /* fica no Registro de acessos quem mandou o quê (do número, só o final) */
        fetch('/voos/whatsapp', { method: 'POST', body: new URLSearchParams({ final: numero.slice(-4), resumo: resumoZap }),
                                  headers: { 'x-requested-with': 'fetch' }, credentials: 'same-origin', keepalive: true });
      } catch (e) {}
      caixaZap.close();
    });
    var filaZap = caixaZap.querySelector('[data-zap-fila]');
    if (filaZap) filaZap.addEventListener('click', function () {
      var f = document.querySelector('[data-form-fila]');
      caixaZap.close();
      if (f) { if (f.requestSubmit) f.requestSubmit(); else f.submit(); }
    });
    document.addEventListener('click', function (ev) {   /* o botão WhatsApp de cada voo (os cartões chegam depois) */
      var b = ev.target.closest && ev.target.closest('[data-zap-voo]');
      if (!b) return;
      var c = b.closest('.pv-voo');
      if (c) abrirZap(c.dataset.cotacao || '', c.dataset.resumo || '', { fila: false });
    });
  }
  var copiarPar = barra.querySelector('[data-copiar-par]');
  if (copiarPar && !window.MVO_COPIAR_GLOBAL) copiarPar.addEventListener('click', function () {
    try { navigator.clipboard.writeText(copiarPar.dataset.copiar || ''); copiarPar.textContent = 'Copiado'; setTimeout(function () { copiarPar.textContent = 'Copiar'; }, 1500); } catch (e) {}
  });
  function escolherMaisBaratos() {
    ['ida', 'volta'].forEach(function (s) {
      if (escolhido(s)) return;
      var melhor = cartoesVoo(s).filter(function (c) { return c.dataset.preco; })
        .sort(function (a, b) { return parseFloat(a.dataset.preco) - parseFloat(b.dataset.preco); })[0];
      if (melhor) melhor.querySelector('input').checked = true;
    });
    atualizarTotal();
  }

  /* alterar busca */
  alterar.addEventListener('click', function () {
    var abrir = secaoBusca.hidden;
    secaoBusca.hidden = !abrir;
    alterar.setAttribute('aria-expanded', abrir ? 'true' : 'false');
    alterar.querySelector('span').textContent = abrir ? 'Fechar' : 'Alterar busca';
    if (abrir) secaoBusca.scrollIntoView({ block: 'start', behavior: 'smooth' });
  });

  /* ---------- a busca acontecendo: uma companhia de cada vez, os voos chegando ---------- */
  var buscando = false;
  /* ---------- MVO: comparativo com a companhia ("X% mais barato comprando na Mundial Viagens") ---------- */
  var CMP = CFG.comparativo || null, cmpCaixa = $('[data-comparativo]');
  var cmpPrecos = (CMP && CMP.precos) || {}, cmpEstado = '', cmpVez = 0;
  var porCento = function (n) { return n.toLocaleString('pt-BR', { minimumFractionDigits: 2, maximumFractionDigits: 2 }) + '%'; };
  function menorDaCasa(sentido, prog) {   /* o menor preço de venda, por pessoa, entre os voos dessa companhia */
    var menor = null;
    cartoesVoo(sentido).forEach(function (c) {
      var p = parseFloat(c.dataset.preco);
      if (c.dataset.programa === prog && !isNaN(p) && (menor == null || p < menor)) menor = p;
    });
    return menor;
  }
  function pintarComparativo() {
    if (!CMP || !cmpCaixa) return;
    var caixa = $('[data-cmp-cartoes]', cmpCaixa), nota = $('[data-cmp-nota]', cmpCaixa);
    var sentidos = temVolta ? ['ida', 'volta'] : ['ida'];
    caixa.innerHTML = '';
    $$('.pv-cia-cartao', cartoesCia).forEach(function (b) {
      var prog = b.dataset.programa, casa = 0, cia = 0;
      for (var i = 0; i < sentidos.length; i++) {
        var m = menorDaCasa(sentidos[i], prog), c = (cmpPrecos[sentidos[i]] || {})[prog];
        if (m == null || c == null) return;   /* falta um dos dois preços: não compara */
        casa += m; cia += c;
      }
      var dif = (cia - casa) / cia * 100, logo = b.querySelector('.pv-cia-logo');
      var cartao = document.createElement('article');
      cartao.className = 'pv-cmp ' + (dif > 0.005 ? 'melhor' : dif < -0.005 ? 'pior' : 'igual');
      var img = document.createElement('img');
      img.className = 'pv-cia-logo'; img.src = logo.src; img.alt = logo.alt; img.dataset.cor = logo.dataset.cor || ''; img.draggable = false;
      var titulo = document.createElement('p');
      titulo.className = 'pv-cmp-titulo';
      titulo.textContent = dif > 0.005 ? porCento(dif) + ' mais barato comprando na Mundial Viagens'
        : dif < -0.005 ? 'Na companhia está ' + porCento(-dif) + ' mais barato' : 'Mesmo preço da companhia';
      var linha = function (rotulo, valor) {
        var p = document.createElement('p'), bv = document.createElement('b');
        p.className = 'pv-cmp-linha'; p.textContent = rotulo + ' '; bv.textContent = reais(valor); p.appendChild(bv);
        return p;
      };
      cartao.appendChild(img); cartao.appendChild(titulo);
      cartao.appendChild(linha('Preço Mundial Viagens:', casa)); cartao.appendChild(linha('Preço companhia:', cia));
      caixa.appendChild(cartao);
    });
    var tem = caixa.children.length > 0;
    nota.textContent = tem ? 'Menor preço de cada companhia, por pessoa' + (temVolta ? ', ida e volta somadas' : '') +
        '. O da companhia vem do Google Flights (1 adulto, só ida' + (temVolta ? ' em cada sentido' : '') + ') e pode não ser do mesmo voo nem ter a mesma bagagem.'
      : cmpEstado === 'sem_cota' ? 'Sem comparativo com a companhia: as buscas do Google Flights deste mês acabaram.' : '';
    cmpCaixa.hidden = !tem && !nota.textContent;
  }
  function buscarComparativo(pedidos) {   /* uma consulta por sentido, ao mesmo tempo que as companhias */
    var vez = ++cmpVez;
    cmpPrecos = {}; cmpEstado = ''; pintarComparativo();
    if (!CMP || !pedidos) return;
    pedidos.forEach(function (p) {
      fetch(CMP.url, { method: 'POST', body: new URLSearchParams(p.dados), headers: { 'x-requested-with': 'fetch' }, credentials: 'same-origin' })
        .then(function (r) { return r.json(); })
        .then(function (res) {
          if (vez !== cmpVez) return;   /* já começou outra busca */
          if (res.estado === 'ok') cmpPrecos[p.sentido] = res.precos || {}; else cmpEstado = res.estado || '';
          pintarComparativo();
        })
        .catch(function () {});
    });
  }

  function textoCia(c) {
    if (c.estado === 'buscando') return 'Buscando…';
    if (c.estado === 'ok') return c.voos + (c.voos === 1 ? ' voo' : ' voos') + (c.menor != null ? ' · desde <b>' + reais(c.menor) + '</b>' : '');
    if (c.estado === 'vazio') return 'Sem voo nesta data';
    if (c.estado === 'erro') return c.recado || 'Não respondeu';
    return 'Na fila';
  }
  function montarCias(lista) {
    cartoesCia.innerHTML = '';
    lista.forEach(function (c, i) {
      var b = document.createElement('button');
      b.type = 'button'; b.className = 'pv-cia-cartao'; b.dataset.programa = c.programa; b.dataset.estado = 'esperando';
      b.setAttribute('aria-pressed', 'true'); b.style.setProperty('--i', i);
      b.innerHTML = '<img class="pv-cia-logo" alt="" draggable="false"><span class="pv-cia-status"><span class="pt-giro" aria-hidden="true"></span><span data-status>Na fila</span></span>';
      var img = b.querySelector('.pv-cia-logo');
      img.src = c.logo; img.alt = c.companhia; img.dataset.cor = c.cor;
      cartoesCia.appendChild(b);
    });
  }
  function pintarCia(c) {
    var b = cartoesCia.querySelector('[data-programa="' + c.programa + '"]');
    if (!b) return;
    var st = b.querySelector('[data-status]');
    b.dataset.estado = c.estado;
    st.classList.add('trocando');
    setTimeout(function () { st.innerHTML = textoCia(c); st.classList.remove('trocando'); }, 110);
  }
  function andar(feitas, total) { andamento.style.setProperty('--p', total ? feitas / total : 0); }
  function chegar(html, sentido) {
    if (!html) return;
    var molde = document.createElement('template');
    molde.innerHTML = html;
    var novos = $$('.pv-voo', molde.content);
    novos.forEach(function (c, k) { c.classList.add('chegando'); c.style.setProperty('--i', Math.min(k, 8)); listas[sentido].appendChild(c); });
    ordenar(sentido); faixaDePreco(); aplicar(); pintarComparativo();
    setTimeout(function () { novos.forEach(function (c) { c.classList.remove('chegando'); }); }, 900);
  }

  function iniciar(plano) {
    BUSCA = plano.id; buscando = true;
    if (BLOCO) BLOCO.classList.add('com-resultado');
    if (plano.endereco && !CFG.naFila) history.replaceState(null, '', plano.endereco);
    var recado = $('[data-recado-busca]'); if (recado) recado.hidden = true;
    if (plano.aviso) mostrarRecado(plano.aviso, 'ok');
    var forcar = form.querySelector('input[name="forcar"]'); if (forcar) forcar.value = '';
    // resumo da busca no alto e a busca recolhida
    var r = function (k, v) { $('[data-r="' + k + '"]').textContent = v; };
    r('de', plano.de); r('para', plano.para); r('ida', plano.ida); r('volta', plano.volta); r('passageiros', plano.passageiros);
    $('[data-r-caixa="volta"]').hidden = !plano.volta;
    resumoBusca.hidden = false; secaoBusca.hidden = true;
    alterar.setAttribute('aria-expanded', 'false'); alterar.querySelector('span').textContent = 'Alterar busca';
    // listas limpas
    temVolta = !!plano.volta;
    listas.ida.innerHTML = ''; listas.volta.innerHTML = '';
    $('[data-aba="volta"]').hidden = !temVolta;
    $('[data-aba-rotulo="ida"]').textContent = plano.origem + ' → ' + plano.destino;
    $('[data-aba-rotulo="volta"]').textContent = plano.destino + ' → ' + plano.origem;
    escondidas = {}; delete fPreco.dataset.mexido; barra.hidden = true; document.body.classList.remove('com-total');
    corpo.hidden = false; mostrarSentido('ida');
    montarCias(plano.companhias);
    buscarComparativo(plano.comparativo);
    andamento.querySelector('[data-de]').textContent = plano.origem;
    andamento.querySelector('[data-para]').textContent = plano.destino;
    andamento.classList.remove('pronto', 'saindo'); andamento.hidden = false;
    andar(0, plano.etapas.length);
    resumoBusca.scrollIntoView({ block: 'start', behavior: 'smooth' });
    var total = plano.etapas.length, voos = 0, porCia = {}, prontas = 0, proximaEtapa = 0, rodando = 0;
    var ids = { ida: [], volta: [] };
    var AO_MESMO_TEMPO = total;   /* todas as companhias começam juntas: a lenta não segura as outras, e cada voo entra na lista assim que a companhia dele responde */
    plano.companhias.forEach(function (c) { porCia[c.programa] = { programa: c.programa, voos: 0, menor: null, feitas: 0, ok: 0, erros: 0, rodando: 0, recado: null }; });
    var quantas = function (p) { return plano.etapas.filter(function (e) { return e.programa === p; }).length; };
    function tituloAgora() {
      var buscandoAgora = plano.companhias.filter(function (c) { return porCia[c.programa].rodando > 0; })
        .map(function (c) { return c.companhia; });
      tituloAnd.textContent = (buscandoAgora.length ? 'Buscando ' + buscandoAgora.join(', ') + '…' : 'Buscando…') +
        ' (' + prontas + '/' + total + ' concluídas)';
    }
    function terminar() {
      buscando = false;
      tituloAnd.textContent = voos ? 'Busca concluída · ' + voos + (voos === 1 ? ' voo encontrado' : ' voos encontrados') : 'Busca concluída · nenhum voo nesta data';
      andamento.classList.add('pronto');
      botao.disabled = false; botao.classList.remove('carregando'); botao.querySelector('span').textContent = 'Buscar voos';
      aplicar(); escolherMaisBaratos(); pintarComparativo();
      IDS = ids;
      if (plano.endereco_base && !CFG.naFila) {   /* na Fila o endereço continua sendo o da Fila */
        var q = new URLSearchParams(plano.endereco_base.split('?')[1] || '');
        if (ids.ida.length) q.set('ida', ids.ida.join(','));
        if (ids.volta.length) q.set('volta', ids.volta.join(','));
        history.replaceState(null, '', plano.endereco_base.split('?')[0] + '?' + q.toString());
      }
      if (plano.fila_url && ids.ida.length) {
        var corpoFila = new URLSearchParams({ ida: ids.ida.join(','), volta: ids.volta.join(',') });
        fetch(plano.fila_url, { method: 'POST', body: corpoFila, headers: { 'x-requested-with': 'fetch' }, credentials: 'same-origin' })
          .then(function (r) { return r.json(); })
          .then(function (res) { if (res && res.recado) mostrarRecado(res.recado, res.tipo); })
          .catch(function () {});
      }
    }
    function rodar(i) {
      var e = plano.etapas[i], agg = porCia[e.programa];
      rodando++; agg.rodando++;
      pintarCia({ programa: e.programa, estado: 'buscando' });
      tituloAgora();
      var corpo = e.dados ? new URLSearchParams(e.dados) : null;
      fetch(e.url || ('/portal/voos/' + plano.id + '/etapa/' + i), { method: 'POST', body: corpo, headers: { 'x-requested-with': 'fetch' }, credentials: 'same-origin' })
        .then(function (resp) { return resp.json(); })
        .then(function (res) {
          if (res.erro) res = { estado: 'erro', recado: res.erro };
          if (res.busca_id) ids[e.sentido].push(res.busca_id);
          voos += res.voos || 0;
          agg.voos += res.voos || 0;
          if (res.menor != null) agg.menor = agg.menor == null ? res.menor : Math.min(agg.menor, res.menor);
          if (res.estado === 'ok') agg.ok++;
          if (res.estado === 'erro') { agg.erros++; agg.recado = res.recado; }
          chegar(res.html, e.sentido);
        })
        .catch(function () { agg.erros++; agg.recado = 'Sem conexão'; })
        .then(function () {
          rodando--; agg.rodando--; agg.feitas++; prontas++;
          var fim = agg.feitas >= quantas(e.programa);
          pintarCia({ programa: e.programa, voos: agg.voos, menor: agg.menor, recado: agg.recado,   /* a ida já trouxe voos: mostra enquanto a volta busca */
                      estado: agg.rodando ? 'buscando' : agg.ok ? 'ok' : !fim ? 'esperando' : agg.erros === agg.feitas ? 'erro' : 'vazio' });
          andar(prontas, total);
          if (prontas >= total) { terminar(); return; }
          tituloAgora();
          if (proximaEtapa < total) rodar(proximaEtapa++);
        });
    }
    if (!total) { terminar(); return; }
    while (proximaEtapa < total && rodando < AO_MESMO_TEMPO) rodar(proximaEtapa++);
  }

  form.addEventListener('submit', function (ev) {
    caixas.forEach(function (c) {   /* digitou e não escolheu na lista: vai o texto, o servidor tenta achar */
      var cod = c.querySelector('input[type="hidden"]');
      if (!cod.value) cod.value = c.querySelector('input[type="text"]').value.trim();
    });
    if (!window.fetch || !('content' in document.createElement('template'))) return;
    ev.preventDefault();
    if (!cias.some(function (c) { return c.checked; })) { avisar('Marque pelo menos uma companhia.'); return; }
    avisar('');
    botao.disabled = true; botao.classList.add('carregando'); botao.querySelector('span').textContent = 'Preparando…';
    fetch(form.action, { method: 'POST', body: new FormData(form), headers: { 'x-requested-with': 'fetch' }, credentials: 'same-origin' })
      .then(function (resp) { return resp.json(); })
      .then(function (plano) {
        if (plano.erro) throw new Error(plano.erro);
        botao.querySelector('span').textContent = 'Buscando…';
        iniciar(plano);
      })
      .catch(function (falha) {
        avisar(falha && falha.message && falha.message !== 'Failed to fetch' ? falha.message : 'Sem conexão. Tente de novo.');
        botao.disabled = false; botao.classList.remove('carregando'); botao.querySelector('span').textContent = 'Buscar voos';
      });
  });

  /* MVO: buscar de novo (sem a resposta guardada) e a busca que já chega pedida (cartão da Fila de envio) */
  var deNovo = $('[data-de-novo]');
  if (deNovo) deNovo.addEventListener('click', function () {
    var forcar = form.querySelector('input[name="forcar"]'); if (forcar) forcar.value = '1';
    if (form.requestSubmit) form.requestSubmit(); else form.submit();
  });

  atualizar();
  if (CFG.auto && form.checkValidity() && form.requestSubmit) setTimeout(function () { form.requestSubmit(); }, 50);
  if (cartoesVoo().length || BUSCA) { faixaDePreco(); ordenar('ida'); ordenar('volta'); mostrarSentido('ida'); escolherMaisBaratos(); pintarComparativo(); }
})();
