/* Avisos de compradores de milhas: em qualquer tela do MVO, quem cuida da Venda de milhas vê e ouve na hora quando
   alguém quer comprar pelo robô (respondeu ao preço no grupo, chamou no privado ou mandou mensagem na conversa).

   - Pergunta ao servidor de 15 em 15 segundos (30 com a aba escondida). Com várias abas abertas, uma só pergunta
     por vez; as outras recebem o aviso pelo navegador (localStorage) e mostram o cartão sem tocar de novo.
   - Som feito na hora (Web Audio, sem arquivo). O navegador só deixa tocar depois de um clique na página: se ainda
     não pode, o cartão pede um clique e o som toca em seguida.
   - Notificação do computador quando o MVO está em outra aba ou minimizado (precisa da permissão, que se dá em
     Venda de milhas → Querem comprar → Avisos).
   - As escolhas (som, volume, notificação, pedidos) ficam neste navegador. */
(function () {
  'use strict';
  var ENDERECO = '/venda-milhas/avisos';
  var CONFIG = 'mvo-avisos-config', DESDE = 'mvo-avisos-desde', VISTOS = 'mvo-avisos-vistos';
  var ULTIMA = 'mvo-avisos-ultima-consulta', ULTIMOS = 'mvo-avisos-ultimos';
  var PADRAO = { som: true, volume: 0.7, sistema: true, pedidos: false, repetir: false };
  var TITULO = document.title;

  function ler(chave, padrao) {
    try { var v = JSON.parse(localStorage.getItem(chave)); return v == null ? padrao : v; } catch (e) { return padrao; }
  }
  function gravar(chave, valor) { try { localStorage.setItem(chave, JSON.stringify(valor)); } catch (e) { /* aba privada */ } }
  var config = Object.assign({}, PADRAO, ler(CONFIG, {}));

  // ---------------------------------------------------------------- som
  var audio = null, somPendente = null;
  function contexto() {
    if (!audio) {
      var Contexto = window.AudioContext || window.webkitAudioContext;
      if (!Contexto) return null;
      try { audio = new Contexto(); } catch (e) { return null; }
    }
    return audio;
  }
  function liberar() {
    var c = contexto();
    if (!c) return;
    var tocarDepois = function () {
      if (somPendente) { var t = somPendente; somPendente = null; tocar(t); }
      document.querySelectorAll('.aviso-liberar').forEach(function (x) { x.remove(); });
    };
    if (c.state === 'suspended') c.resume().then(tocarDepois, function () {}); else tocarDepois();
  }
  ['pointerdown', 'keydown', 'touchstart'].forEach(function (ev) { addEventListener(ev, liberar, { capture: true, passive: true }); });

  /* "plim" de sino: notas com um harmônico e queda suave. Quer comprar: três notas subindo; mensagem: duas;
     pedido respondido pelo robô: uma. */
  function tocar(tipo) {
    if (!config.som) return true;
    var c = contexto();
    if (!c) return true;
    if (c.state !== 'running') {
      somPendente = tipo;
      c.resume().then(function () { if (somPendente) { somPendente = null; tocar(tipo); } }, function () {});
      return false;
    }
    var notas = tipo === 'novo' ? [784, 988, 1319, 1568] : tipo === 'mensagem' ? [880, 1175] : [660];
    var volume = Math.max(0.05, Math.min(1, Number(config.volume) || 0.7)) * 0.32;
    var inicio = c.currentTime + 0.03;
    notas.forEach(function (freq, i) {
      var t = inicio + i * 0.13;
      var ganho = c.createGain();
      ganho.gain.setValueAtTime(0.0001, t);
      ganho.gain.exponentialRampToValueAtTime(volume, t + 0.012);
      ganho.gain.exponentialRampToValueAtTime(0.0001, t + 1.1);
      ganho.connect(c.destination);
      [[freq, 1], [freq * 2.01, 0.22], [freq * 3.02, 0.08]].forEach(function (parcial) {
        var o = c.createOscillator(), g = c.createGain();
        o.type = 'sine';
        o.frequency.setValueAtTime(parcial[0], t);
        g.gain.value = parcial[1];
        o.connect(g); g.connect(ganho);
        o.start(t); o.stop(t + 1.15);
      });
    });
    return true;
  }

  // ---------------------------------------------------------------- cartões na tela
  var pilha = null, mostrados = {};
  function el(tag, classe, texto) {
    var x = document.createElement(tag);
    if (classe) x.className = classe;
    if (texto) x.textContent = texto;
    return x;
  }
  function criarPilha() {
    if (pilha) return pilha;
    pilha = el('div', 'aviso-pilha');
    pilha.setAttribute('aria-live', 'polite');
    pilha.setAttribute('aria-label', 'Avisos de compradores');
    document.body.append(pilha);
    return pilha;
  }
  function icone(nome) {
    var ns = 'http://www.w3.org/2000/svg';
    var svg = document.createElementNS(ns, 'svg'), uso = document.createElementNS(ns, 'use');
    svg.setAttribute('aria-hidden', 'true');
    uso.setAttribute('href', '#i-' + nome);
    svg.append(uso);
    return svg;
  }
  function fechar(cartao) {
    cartao.classList.add('saindo');
    setTimeout(function () { cartao.remove(); atualizarTitulo(); }, 220);
  }
  function mostrar(e, somBloqueado) {
    if (mostrados[e.chave]) return;
    mostrados[e.chave] = true;
    var p = criarPilha();
    var cartao = el('div', 'aviso-cartao ' + e.tipo);
    cartao.setAttribute('role', e.tipo === 'novo' ? 'alert' : 'status');
    var bolinha = el('span', 'aviso-icone');
    bolinha.append(icone(e.tipo === 'pedido' ? 'send' : e.tipo === 'mensagem' ? 'message-circle' : 'hand-coins'));
    var corpo = el('div', 'aviso-corpo');
    var topo = el('div', 'aviso-topo');
    topo.append(el('b', '', e.titulo), el('time', '', e.quando || ''));
    corpo.append(topo, el('span', 'aviso-quem', e.nome));
    if (e.detalhe) corpo.append(el('small', 'aviso-detalhe', e.detalhe));
    if (e.texto) corpo.append(el('p', 'aviso-texto', '“' + e.texto + '”'));
    var acoes = el('div', 'aviso-acoes');
    var abrir = el('a', 'btn mini primario', e.link.indexOf('/conversas') >= 0 ? 'Abrir a conversa' : 'Ver em Venda de milhas');
    abrir.href = e.link;
    var ok = el('button', 'btn mini fantasma', 'Fechar');
    ok.type = 'button';
    ok.addEventListener('click', function () { fechar(cartao); });
    acoes.append(abrir, ok);
    corpo.append(acoes);
    if (somBloqueado) {
      var liberarSom = el('button', 'aviso-liberar', '🔈 Clique aqui para ouvir o aviso');
      liberarSom.type = 'button';
      corpo.append(liberarSom);
    }
    cartao.append(bolinha, corpo);
    p.prepend(cartao);
    // até 4 na tela; os pedidos somem sozinhos, quem quer comprar fica até alguém fechar
    var todos = p.querySelectorAll('.aviso-cartao:not(.saindo)');
    for (var i = 4; i < todos.length; i++) fechar(todos[i]);
    if (e.tipo === 'pedido') setTimeout(function () { if (cartao.isConnected) fechar(cartao); }, 20000);
  }

  // ---------------------------------------------------------------- notificação do computador e título da aba
  function notificarSistema(eventos) {
    if (!config.sistema || !('Notification' in window) || Notification.permission !== 'granted') return;
    if (!document.hidden && document.hasFocus()) return;  // com o MVO na frente, o cartão basta
    eventos.slice(0, 3).forEach(function (e) {
      try {
        var n = new Notification(e.titulo + ': ' + e.nome, {
          body: [e.detalhe, e.texto].filter(Boolean).join('\n'), tag: 'mvo-' + e.chave, icon: '/static/icone.png',
          requireInteraction: e.tipo === 'novo' });
        n.onclick = function () { focus(); location.href = e.link; n.close(); };
      } catch (erro) { /* navegador sem notificação por aqui */ }
    });
  }
  var piscando = null;
  function atualizarTitulo() {
    var abertos = pilha ? pilha.querySelectorAll('.aviso-cartao.novo:not(.saindo), .aviso-cartao.mensagem:not(.saindo)').length : 0;
    if (!document.hidden || !abertos) {
      clearInterval(piscando); piscando = null; document.title = TITULO; return;
    }
    if (piscando) return;
    var liga = false;
    piscando = setInterval(function () {
      liga = !liga;
      document.title = liga ? '🔔 (' + abertos + ') Quer comprar milhas!' : TITULO;
    }, 1200);
  }
  document.addEventListener('visibilitychange', function () { atualizarTitulo(); if (!document.hidden) rodada(true); });

  // o número do menu (Venda de milhas) acompanha sem recarregar a página
  function contador(n) {
    document.querySelectorAll('a[href="/venda-milhas"]').forEach(function (a) {
      var c = a.querySelector('.contador');
      if (!n) { if (c) c.remove(); return; }
      if (!c) { c = el('span', 'contador'); a.append(' ', c); }
      if (c.textContent !== String(n)) { c.textContent = n; c.classList.remove('pulo'); void c.offsetWidth; c.classList.add('pulo'); }
    });
  }

  function avisar(eventos, principal) {
    if (!eventos || !eventos.length) return;
    var tocou = true;
    if (principal) {
      var tipo = eventos.some(function (e) { return e.tipo === 'novo'; }) ? 'novo'
        : eventos.some(function (e) { return e.tipo === 'mensagem'; }) ? 'mensagem' : 'pedido';
      tocou = tocar(tipo);
      notificarSistema(eventos);
    }
    eventos.slice().reverse().forEach(function (e) { mostrar(e, principal && !tocou && config.som); });
    atualizarTitulo();
  }

  // ---------------------------------------------------------------- a consulta ao servidor
  var espera = null, parado = false;
  function agendar() {
    clearTimeout(espera);
    if (!parado) espera = setTimeout(function () { rodada(false); }, document.hidden ? 30000 : 15000);
  }
  function consultar() {
    var agora = Date.now();
    if (agora - ler(ULTIMA, 0) < 12000) return Promise.resolve();  // outra aba acabou de perguntar
    gravar(ULTIMA, agora);
    var d = ler(DESDE, null);
    var desde = d && d.desde && agora - d.em < 10 * 60 * 1000 ? d.desde : '';
    return fetch(ENDERECO + '?desde=' + encodeURIComponent(desde) + (config.pedidos ? '&pedidos=1' : ''),
                 { credentials: 'same-origin', headers: { 'X-Requested-With': 'fetch' } })
      .then(function (r) {
        if (r.redirected || r.status === 401 || r.status === 403) { parado = true; return null; }  // saiu do sistema
        return r.ok ? r.json() : null;
      })
      .then(function (dados) {
        if (!dados) return;
        gravar(DESDE, { desde: dados.desde, em: Date.now() });
        contador(dados.contador);
        var vistos = ler(VISTOS, []);
        var novos = (dados.eventos || []).filter(function (e) { return vistos.indexOf(e.chave) < 0; });
        gravar(ULTIMOS, { eventos: novos, contador: dados.contador, em: Date.now() });
        if (!novos.length) return;
        gravar(VISTOS, vistos.concat(novos.map(function (e) { return e.chave; })).slice(-150));
        avisar(novos, true);
      })
      .catch(function () { /* sem conexão: tenta na próxima */ });
  }
  function rodada(agora) {
    if (agora) gravar(ULTIMA, 0);
    var feito = navigator.locks && navigator.locks.request
      ? navigator.locks.request('mvo-avisos', consultar) : consultar();
    Promise.resolve(feito).then(agendar, agendar);
  }
  // o que outra aba recebeu: mostra o cartão aqui também (sem tocar de novo)
  addEventListener('storage', function (e) {
    if (e.key === ULTIMOS && e.newValue) {
      try { var v = JSON.parse(e.newValue); contador(v.contador); avisar(v.eventos, false); } catch (erro) { /* ignora */ }
    }
    if (e.key === CONFIG) config = Object.assign({}, PADRAO, ler(CONFIG, {}));
  });
  // repetir o som enquanto houver alguém querendo comprar sem atendimento na tela
  setInterval(function () {
    if (config.repetir && pilha && pilha.querySelector('.aviso-cartao.novo:not(.saindo)')) tocar('novo');
  }, 60000);

  // ---------------------------------------------------------------- para a tela de configuração dos avisos
  window.mvoAvisos = {
    config: function () { return Object.assign({}, config); },
    salvar: function (novo) { config = Object.assign({}, config, novo); gravar(CONFIG, config); },
    testar: function () {
      liberar();
      var hora = new Date().toTimeString().slice(0, 5);
      avisar([{ chave: 'teste' + Date.now(), tipo: 'novo', titulo: 'Quer comprar milhas', nome: 'Teste do aviso',
                detalhe: 'Smiles · respondeu no grupo', texto: 'Pode emitir 120K Smiles, 2 CPFs', link: '/venda-milhas#interessados',
                quando: hora }], true);
    },
    permitir: function () {
      if (!('Notification' in window)) return Promise.resolve('indisponivel');
      return Notification.requestPermission();
    },
    permissao: function () { return 'Notification' in window ? Notification.permission : 'indisponivel'; },
  };
  rodada(false);
})();
