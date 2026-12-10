/* Avisos de compradores de milhas: em qualquer tela do MVO, quem cuida da Venda de milhas vê e ouve na hora quando
   alguém quer comprar pelo robô (respondeu ao preço no grupo, chamou no privado ou mandou mensagem na conversa).

   - Pergunta ao servidor de 15 em 15 segundos (30 com a aba escondida). Com várias abas abertas, uma só pergunta
     por vez; as outras recebem o aviso pelo navegador (localStorage) e mostram o cartão sem tocar de novo.
   - O cartão some sozinho em 30 segundos (para enquanto o mouse está em cima ou a aba está escondida); dá para
     desligar isso nas configurações e deixar o cartão até alguém fechar.
   - Som feito na hora (Web Audio, sem arquivo). O navegador só deixa tocar depois de um clique na página: se ainda
     não pode, o cartão pede um clique e o som toca em seguida.
   - Notificação no aparelho (celular ou computador) mesmo com o MVO fechado: o aparelho se inscreve no serviço de
     notificações do navegador e o servidor manda o aviso (app/mvo/avisos_aparelho.py; quem mostra é o /sw.js).
   - As escolhas ficam neste navegador; a inscrição do aparelho fica no servidor. */
(function () {
  'use strict';
  var ENDERECO = '/venda-milhas/avisos';
  var CONFIG = 'mvo-avisos-config', DESDE = 'mvo-avisos-desde', VISTOS = 'mvo-avisos-vistos';
  var ULTIMA = 'mvo-avisos-ultima-consulta', ULTIMOS = 'mvo-avisos-ultimos', SINCRONIA = 'mvo-avisos-sincronia';
  var PADRAO = { ligado: true, sumir: true, som: true, volume: 0.7, sistema: true, pedidos: false, repetir: false };
  var SEGUNDOS_NA_TELA = 30;
  var TITULO = document.title;
  var raiz = document.documentElement;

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

  /* "plim" de sino: notas com um harmônico e queda suave. Quer comprar: quatro notas subindo; mensagem: duas;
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
    if (cartao.classList.contains('saindo')) return;
    cartao.classList.add('saindo');
    setTimeout(function () { cartao.remove(); atualizarTitulo(); }, 220);
  }
  /* a barrinha no pé do cartão mostra o tempo que falta; quando ela acaba, o cartão sai. Ela para com o mouse em
     cima (ou o foco dentro) e com a aba escondida, para ninguém perder o aviso. */
  function prazo(cartao) {
    if (cartao.querySelector('.aviso-tempo')) return;
    var barra = el('span', 'aviso-tempo'), resto = el('i');
    barra.setAttribute('aria-hidden', 'true');
    barra.style.setProperty('--aviso-segundos', SEGUNDOS_NA_TELA + 's');
    resto.addEventListener('animationend', function () { fechar(cartao); });
    barra.append(resto);
    cartao.append(barra);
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
    if (config.sumir || e.tipo === 'pedido') prazo(cartao);  // pedido respondido sempre sai sozinho
    p.prepend(cartao);
    var todos = p.querySelectorAll('.aviso-cartao:not(.saindo)');  // até 4 na tela
    for (var i = 4; i < todos.length; i++) fechar(todos[i]);
  }
  function esconderTempo() { raiz.classList.toggle('avisos-pausados', document.hidden); }
  esconderTempo();

  // ---------------------------------------------------------------- notificação do aparelho e título da aba
  function notificarSistema(eventos) {
    if (!config.sistema || !('Notification' in window) || Notification.permission !== 'granted') return;
    if (!document.hidden && document.hasFocus()) return;  // com o MVO na frente, o cartão basta
    eventos.slice(0, 3).forEach(function (e) {
      // mesma etiqueta do aviso que vem do servidor: se os dois chegarem, fica um só
      // como o cartão: o nome do comprador em cima, a mensagem dele e, na última linha, o que é e de onde veio
      var titulo = e.nome || e.titulo, opcoes = {
        body: [e.texto, [e.titulo, e.detalhe].filter(Boolean).join(' · ')].filter(Boolean).join('\n'), tag: 'mvo-' + e.chave,
        icon: '/static/app/icone-192.png', badge: '/static/app/aviso-badge.png', data: { link: e.link },
        requireInteraction: e.tipo === 'novo' && !config.sumir };
      var pelaPagina = function () {
        try {
          var n = new Notification(titulo, opcoes);
          n.onclick = function () { focus(); location.href = e.link; n.close(); };
        } catch (erro) { /* navegador sem notificação por aqui */ }
      };
      if (navigator.serviceWorker && navigator.serviceWorker.controller) {
        // no Android, só o service worker pode mostrar notificação
        var comBotoes = Object.assign({ actions: [
          { action: 'abrir', title: e.link.indexOf('/conversas') > -1 ? 'Abrir a conversa' : 'Ver em Venda de milhas' },
          { action: 'fechar', title: 'Fechar' }] }, opcoes);
        navigator.serviceWorker.ready.then(function (reg) { return reg.showNotification(titulo, comBotoes); }).catch(pelaPagina);
      } else pelaPagina();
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
  document.addEventListener('visibilitychange', function () { esconderTempo(); atualizarTitulo(); if (!document.hidden) rodada(true); });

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
    if (!eventos || !eventos.length || !config.ligado) return;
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
  // repetir o som enquanto houver alguém querendo comprar na tela (só quando o cartão não some sozinho)
  setInterval(function () {
    if (config.ligado && config.repetir && !config.sumir && pilha && pilha.querySelector('.aviso-cartao.novo:not(.saindo)')) tocar('novo');
  }, 60000);

  // ---------------------------------------------------------------- notificação no aparelho com o MVO fechado
  var ua = navigator.userAgent || '';
  var IOS = /iPhone|iPad|iPod/.test(ua) || (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1);
  function instalado() {
    return (window.matchMedia && matchMedia('(display-mode: standalone)').matches) || navigator.standalone === true;
  }
  function suportaPush() {
    return 'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window;
  }
  function nomeDoAparelho() {
    var sistema = /Android/.test(ua) ? 'Android' : IOS ? (/iPad/.test(ua) || !/iPhone/.test(ua) ? 'iPad' : 'iPhone')
      : /Windows/.test(ua) ? 'Windows' : /Mac/.test(ua) ? 'Mac' : /Linux/.test(ua) ? 'Linux' : 'Aparelho';
    var navegador = instalado() ? 'app do MVO' : /Edg\//.test(ua) ? 'Edge' : /Firefox|FxiOS/.test(ua) ? 'Firefox'
      : /Chrome|CriOS/.test(ua) ? 'Chrome' : /Safari/.test(ua) ? 'Safari' : 'navegador';
    return sistema + ' · ' + navegador;
  }
  function b64(buffer) {
    var bytes = new Uint8Array(buffer), s = '';
    for (var i = 0; i < bytes.length; i++) s += String.fromCharCode(bytes[i]);
    return btoa(s).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
  }
  function deB64(texto) {
    var s = atob(texto.replace(/-/g, '+').replace(/_/g, '/') + '==='.slice((texto.length + 3) % 4));
    var bytes = new Uint8Array(s.length);
    for (var i = 0; i < s.length; i++) bytes[i] = s.charCodeAt(i);
    return bytes;
  }
  function postar(url, dados) {
    return fetch(url, { method: 'POST', credentials: 'same-origin', body: JSON.stringify(dados),
                        headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'fetch' } })
      .then(function (r) {
        return r.json().catch(function () { return {}; }).then(function (d) {
          if (!r.ok || d.ok === false) throw new Error(d.erro || 'o servidor não aceitou (' + r.status + ')');
          return d;
        });
      });
  }
  function registro() {
    return navigator.serviceWorker.getRegistration('/')
      .then(function (r) { return r || navigator.serviceWorker.register('/sw.js'); })
      .then(function () { return navigator.serviceWorker.ready; });
  }
  function inscricao() {
    if (!suportaPush()) return Promise.resolve(null);
    return navigator.serviceWorker.getRegistration('/')
      .then(function (r) { return r ? r.pushManager.getSubscription() : null; })
      .catch(function () { return null; });
  }
  function enviarInscricao(s) {
    var j = s.toJSON();
    return postar('/venda-milhas/avisos/aparelho', { endpoint: j.endpoint, p256dh: j.keys.p256dh, auth: j.keys.auth,
      nome: nomeDoAparelho(), pedidos: !!config.pedidos, ativo: !!config.ligado })
      .then(function (d) { gravar(SINCRONIA, Date.now()); return d; });
  }
  /* liga a notificação neste aparelho. Chamar direto no clique: o iPhone só pergunta a permissão assim. */
  function ativarAparelho() {
    if (!suportaPush()) return Promise.reject(new Error(IOS && !instalado() ? 'iphone-sem-app' : 'sem-suporte'));
    var pedido = Notification.requestPermission();
    return Promise.resolve(pedido).then(function (permissao) {
      if (permissao !== 'granted') throw new Error(permissao === 'denied' ? 'bloqueado' : 'sem-permissao');
      return Promise.all([registro(), fetch('/venda-milhas/avisos/chave', { credentials: 'same-origin' }).then(function (r) {
        if (!r.ok) throw new Error('o servidor não respondeu (' + r.status + ')');
        return r.json();
      })]);
    }).then(function (x) {
      var reg = x[0], chave = x[1].chave;
      return reg.pushManager.getSubscription().then(function (s) {
        var dela = s && s.options && s.options.applicationServerKey;
        if (s && dela && b64(dela) !== chave) return s.unsubscribe().then(function () { return null; });  // chave antiga
        return s;
      }).then(function (s) {
        return s || reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: deB64(chave) });
      });
    }).then(function (s) {
      config.sistema = true; gravar(CONFIG, config);
      return enviarInscricao(s);
    });
  }
  function desativarAparelho() {
    config.sistema = false; gravar(CONFIG, config);
    return inscricao().then(function (s) {
      if (!s) return;
      var endereco = s.endpoint;
      return s.unsubscribe().catch(function () {}).then(function () {
        return postar('/venda-milhas/avisos/aparelho/sair', { endpoint: endereco }).catch(function () {});
      });
    });
  }
  function testarAparelho() {
    return inscricao().then(function (s) {
      if (!s) throw new Error('as notificações não estão ativas neste aparelho');
      return enviarInscricao(s).then(function () { return postar('/venda-milhas/avisos/aparelho/teste', { endpoint: s.endpoint }); });
    });
  }
  function estadoAparelho() {
    var base = { suporte: suportaPush(), ios: IOS, instalado: instalado(), nome: nomeDoAparelho(),
                 permissao: 'Notification' in window ? Notification.permission : 'indisponivel', inscrito: false };
    return inscricao().then(function (s) { base.inscrito = !!s && base.permissao === 'granted'; return base; });
  }
  // de vez em quando (e quando muda a escolha) o servidor recebe a inscrição de novo: o endereço pode mudar
  function sincronizar(forcar) {
    if (!config.sistema) return;
    if (!forcar && Date.now() - ler(SINCRONIA, 0) < 12 * 3600 * 1000) return;
    inscricao().then(function (s) { if (s && Notification.permission === 'granted') return enviarInscricao(s); })
      .catch(function () { /* tenta outro dia */ });
  }
  if (navigator.serviceWorker) {
    navigator.serviceWorker.addEventListener('message', function (e) {
      if (!e.data) return;
      if (e.data.tipo === 'mvo-aviso') rodada(true);  // chegou aviso com o MVO na frente: busca agora
      if (e.data.tipo === 'mvo-abrir' && e.data.link) location.href = e.data.link;
    });
  }

  // ---------------------------------------------------------------- para a tela de configuração dos avisos
  window.mvoAvisos = {
    config: function () { return Object.assign({}, config); },
    salvar: function (novo) {
      var antes = config;
      config = Object.assign({}, config, novo);
      gravar(CONFIG, config);
      if (config.sumir && !antes.sumir && pilha) pilha.querySelectorAll('.aviso-cartao:not(.saindo)').forEach(prazo);
      if (!config.ligado && pilha) pilha.querySelectorAll('.aviso-cartao').forEach(fechar);
      if (config.ligado !== antes.ligado || config.pedidos !== antes.pedidos) sincronizar(true);
    },
    testar: function () {
      liberar();
      var hora = new Date().toTimeString().slice(0, 5);
      var ligado = config.ligado;
      config.ligado = true;  // o teste aparece mesmo com os avisos desligados
      avisar([{ chave: 'teste' + Date.now(), tipo: 'novo', titulo: 'Quer comprar milhas', nome: 'Teste do aviso',
                detalhe: 'Smiles · respondeu no grupo', texto: 'Pode emitir 120K Smiles, 2 CPFs', link: '/venda-milhas#interessados',
                quando: hora }], true);
      config.ligado = ligado;
    },
    aparelho: estadoAparelho,
    ativarAparelho: ativarAparelho,
    desativarAparelho: desativarAparelho,
    testarAparelho: testarAparelho,
  };
  sincronizar(false);
  rodada(false);
})();
