/* Campos de milhas e pontos: um padrão só, em mil (11/12/2026).

   Em todo campo de milhas do MVO se escreve em mil:
       100 = 100.000 · 24,5 = 24.500 · 267,008 = 267.008 · 0,843 = 843
   Quem ainda escreve o número inteiro não erra: com o ponto do milhar (24.000) ou de 10.000 para cima (24000,
   267008) o número já é o completo. "100k", "1,5kk" e "100 mil" também valem.

   A mesma conta é feita no servidor (app/mvo/mil.py): as duas são escritas do mesmo jeito (só com inteiros) e
   conferidas juntas em tests/test_mil.py. Mudou uma, mude a outra.

   Todo <input data-mil="pontos|milhas"> ganha:
   - o texto arrumado ao sair do campo (24000 vira 24; 100k vira 100);
   - o número completo para conferir: embaixo do campo (o elemento [data-mil-eco] logo depois da caixa .campo-mil)
     ou, nos campos apertados das tabelas e dos filtros, num balão enquanto o campo está em uso;
   - a pergunta "Eram 6.000? Usar 6" quando alguém digita 6000 (que em mil são 6 milhões);
   - o envio do formulário barrado enquanto o que está escrito não for um número.
   Os scripts das telas leem o campo com MVO.lerMil(campo.value) e escrevem com MVO.emMil(pontos). */
(function () {
  'use strict';

  var COMPLETO = 10000;        // inteiro sem vírgula deste tamanho para cima já é o número de pontos
  var MAXIMO = 2000000000;     // cabe na coluna de inteiros do banco
  var ZEROS = { k: 3, mil: 3, kk: 6, mi: 6, m: 6, milhao: 6, milhoes: 6 };
  var COM_LETRAS = /^([\d.,]+)(milhoes|milhao|kk|k|mil|mi|m)$/;
  var MILHAR = /^\d{1,3}(?:\.\d{3})+$/;                    // 24.000 · 1.500.000
  var MILHAR_E_VIRGULA = /^(\d{1,3}(?:\.\d{3})+),(\d+)$/;  // 24.000,00 · 1.234,5
  var INTEIRO = /^\d+$/;
  var DECIMAL = /^(\d*)[.,](\d+)$/;
  var ERRO = 'Não entendi. Escreva em mil: 24,5 = 24.500';

  // sem acento, sem espaço, em minúsculas e sem a vírgula solta do fim ("24," enquanto a pessoa digita)
  function limpo(texto) {
    return String(texto == null ? '' : texto).normalize('NFD').replace(/[̀-ͯ]/g, '').toLowerCase()
      .replace(/\s/g, '').replace(/[.,]+$/, '');
  }

  // [parte inteira, casas depois da vírgula, veio com o ponto do milhar] ou null se não é um número
  function partes(t) {
    var m;
    if (MILHAR.test(t)) return [t.replace(/\./g, ''), '', true];
    if ((m = MILHAR_E_VIRGULA.exec(t))) return [m[1].replace(/\./g, ''), m[2], true];
    if (INTEIRO.test(t)) return [t, '', false];
    if ((m = DECIMAL.exec(t))) return [m[1] || '0', m[2], false];
    return null;
  }

  // o número vezes 1.000 (zeros = 3) ou 1.000.000 (zeros = 6), arredondando a casa que sobra (5 para cima)
  function vezes(inteiro, casas, zeros) {
    var usadas = (casas + '000000').slice(0, zeros), sobra = casas.slice(zeros);
    return parseInt(inteiro, 10) * Math.pow(10, zeros) + parseInt(usadas, 10) + (sobra && sobra.charAt(0) >= '5' ? 1 : 0);
  }

  // o que foi escrito num campo de milhas → pontos; vazio ou sem sentido → null
  function lerMil(texto) {
    if (typeof texto === 'number') return isFinite(texto) ? Math.round(texto) : null;
    var t = limpo(texto);
    if (!t) return null;
    var letras = COM_LETRAS.exec(t), p = partes(letras ? letras[1] : t);
    if (!p || p[0].length > 12) return null;
    var inteiro = parseInt(p[0], 10), pontos;
    if (letras) pontos = vezes(p[0], p[1], ZEROS[letras[2]]);                 // 100k · 1,5kk · 100 mil
    else if (p[2] && !p[1].replace(/0/g, '')) pontos = inteiro;               // 24.000 · 24.000,00: o número completo
    else if (!p[1]) pontos = inteiro >= COMPLETO ? inteiro : inteiro * 1000;  // 100 = 100.000
    else pontos = vezes(p[0], p[1], 3);                                       // 24,5 · 267,008 · 0,843
    return pontos <= MAXIMO ? pontos : null;
  }

  // os pontos do jeito que se escreve no campo: 100000 → '100' · 24500 → '24,5' · 267008 → '267,008'
  function emMil(pontos) {
    if (pontos === null || pontos === undefined || pontos === '' || isNaN(pontos)) return '';
    var n = Math.round(Number(pontos)), abs = Math.abs(n), inteiro = Math.floor(abs / 1000), resto = abs % 1000;
    var texto = String(inteiro);
    if (resto) texto += ',' + ('00' + resto).slice(-3).replace(/0+$/, '');
    else if (inteiro >= COMPLETO) texto += ',0';   // 12.000.000: sem a vírgula, "12000" seria lido como o número completo
    return (n < 0 ? '-' : '') + texto;
  }

  function agrupar(n) { return String(Math.round(n)).replace(/\B(?=(\d{3})+(?!\d))/g, '.'); }
  function unidade(campo, n) {
    var nome = campo.getAttribute('data-mil') || 'pontos';
    return Math.abs(n) === 1 && /s$/.test(nome) ? nome.slice(0, -1) : nome;
  }

  window.MVO = window.MVO || {};
  window.MVO.lerMil = lerMil;
  window.MVO.emMil = emMil;
  if (typeof document === 'undefined' || !document.addEventListener) return;   // usado fora da página (testes)

  // ------------------------------------------------------------ o número completo para conferir

  function ehCampo(el) { return !!(el && el.matches && el.matches('input[data-mil]')); }

  // o elemento embaixo do campo, quando a tela tem um (formulários); sem ele, o balão
  function ecoDe(campo) {
    var caixa = campo.closest('.campo-mil'), eco = caixa && caixa.nextElementSibling;
    return eco && eco.hasAttribute('data-mil-eco') ? eco : null;
  }

  function leitura(campo) {
    var t = limpo(campo.value);
    if (!t) return { vazio: true };
    var n = lerMil(campo.value);
    if (n === null) return { erro: true };
    // 6000 escrito pela pessoa: em mil são 6 milhões. Costuma ser o costume antigo (6.000 pontos): pergunta
    var antigo = campo._milDigitado && INTEIRO.test(t) && parseInt(t, 10) >= 1000 && parseInt(t, 10) < COMPLETO;
    return { n: n, antigo: antigo ? parseInt(t, 10) : null };
  }

  function montar(destino, campo, l) {
    destino.textContent = '';
    destino.classList.toggle('erro', !!l.erro);
    if (l.vazio) { destino.textContent = destino.getAttribute('data-dica') || ''; return; }
    if (l.erro) { destino.textContent = ERRO; return; }
    var numero = document.createElement('b');
    numero.textContent = agrupar(l.n);
    destino.appendChild(document.createTextNode('= '));
    destino.appendChild(numero);
    destino.appendChild(document.createTextNode(' ' + unidade(campo, l.n)));
    if (l.antigo !== null) {
      var botao = document.createElement('button');
      botao.type = 'button';
      botao.className = 'mil-usar';
      botao.textContent = 'Eram ' + agrupar(l.antigo) + '? Usar ' + emMil(l.antigo);
      botao._milCampo = campo;
      botao._milTexto = emMil(l.antigo);
      destino.appendChild(document.createTextNode(' '));
      destino.appendChild(botao);
    }
  }

  // ------------------------------------------------------------ o balão dos campos apertados

  var balao = null, campoDoBalao = null;

  function posicionar() {
    if (!balao || balao.hidden || !campoDoBalao) return;
    var r = campoDoBalao.getBoundingClientRect();
    var altura = (window.visualViewport && window.visualViewport.height) || window.innerHeight;
    var x = Math.max(8, Math.min(r.left, window.innerWidth - balao.offsetWidth - 8));
    var cabeEmbaixo = r.bottom + 6 + balao.offsetHeight <= altura;
    var y = cabeEmbaixo ? r.bottom + 6 : Math.max(4, r.top - balao.offsetHeight - 6);
    // dentro de uma folha do celular (um <dialog> que desliza), "fixo" é contado a partir da folha, não da tela
    var casa = balao.parentNode;
    if (casa && casa !== document.body) {
      var d = casa.getBoundingClientRect();
      balao.style.position = 'absolute';
      x += casa.scrollLeft - d.left - casa.clientLeft;
      y += casa.scrollTop - d.top - casa.clientTop;
    } else balao.style.position = '';
    balao.style.left = x + 'px';
    balao.style.top = y + 'px';
  }

  function mostrarBalao(campo, l) {
    if (!balao) {
      balao = document.createElement('div');
      balao.className = 'mil-balao';
      balao.setAttribute('role', 'status');
      balao.addEventListener('mousedown', function (e) { e.preventDefault(); });   // clicar no balão não tira o foco do campo
    }
    var casa = campo.closest('dialog[open]') || document.body;   // dentro de uma janela aberta, o balão fica nela
    if (balao.parentNode !== casa) casa.appendChild(balao);
    montar(balao, campo, l);
    balao.hidden = false;
    campoDoBalao = campo;
    posicionar();
  }

  function esconderBalao() {
    if (balao) balao.hidden = true;
    campoDoBalao = null;
  }

  // ------------------------------------------------------------ cada campo

  function conferir(campo) {
    if (!ehCampo(campo)) return;
    var l = leitura(campo), eco = ecoDe(campo);
    if (l.erro) campo.setAttribute('aria-invalid', 'true'); else campo.removeAttribute('aria-invalid');
    if (eco) montar(eco, campo, l);
    else if (document.activeElement === campo && !l.vazio) mostrarBalao(campo, l);
    else if (campoDoBalao === campo) esconderBalao();
  }

  // ao sair do campo, o texto fica do jeito padrão: 24000 → 24 · 100k → 100 · 24,50 → 24,5
  function arrumar(campo) {
    var n = lerMil(campo.value);
    // o texto mudou (1,5kk virou 1500): a pergunta "Eram 1.500?" é só para quem digitou 1500 mesmo
    if (n !== null) { var certo = emMil(n); if (campo.value !== certo) { campo.value = certo; campo._milDigitado = false; } }
    else if (!limpo(campo.value)) campo.value = '';
  }

  window.MVO.conferirMil = conferir;

  document.addEventListener('input', function (e) {
    if (!ehCampo(e.target)) return;
    if (e.isTrusted) e.target._milDigitado = true;
    conferir(e.target);
  }, true);   // na captura: roda antes dos scripts da tela, que já encontram o campo conferido
  document.addEventListener('change', function (e) {
    if (ehCampo(e.target)) { arrumar(e.target); conferir(e.target); }
  }, true);
  document.addEventListener('focusin', function (e) { if (ehCampo(e.target)) conferir(e.target); });
  document.addEventListener('focusout', function (e) {
    if (!ehCampo(e.target)) return;
    arrumar(e.target);
    conferir(e.target);
    if (campoDoBalao === e.target) esconderBalao();
  });
  document.addEventListener('click', function (e) {
    var botao = e.target.closest && e.target.closest('.mil-usar');
    if (!botao || !botao._milCampo) return;
    e.preventDefault();
    var campo = botao._milCampo;
    campo.value = botao._milTexto;
    campo._milDigitado = false;
    campo.focus();
    conferir(campo);
    campo.dispatchEvent(new Event('input', { bubbles: true }));   // os resumos da tela refazem a conta
  });
  // o formulário não sai com um campo de milhas que não é número (o que está escondido não segura o envio)
  document.addEventListener('submit', function (e) {
    var form = e.target;
    if (!form || !form.elements || form.noValidate || (e.submitter && e.submitter.formNoValidate)) return;
    var errado = null;
    Array.prototype.forEach.call(form.elements, function (campo) {
      if (!ehCampo(campo) || campo.disabled) return;
      arrumar(campo);
      if (!errado && leitura(campo).erro && campo.offsetParent !== null) errado = campo;
    });
    if (!errado) return;
    e.preventDefault();
    e.stopImmediatePropagation();
    errado.focus();
    conferir(errado);
  }, true);
  window.addEventListener('scroll', posicionar, true);
  window.addEventListener('resize', posicionar);

  function conferirTodos() { document.querySelectorAll('input[data-mil]').forEach(conferir); }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', conferirTodos);
  else conferirTodos();
})();
