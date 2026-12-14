// Organizar blocos: cada conta escolhe a ordem dos blocos de uma página, a largura (inteira ou metade) e esconde o que
// não usa. No modo de organizar, cada bloco aparece inteiro (como está na página, numa prévia que não aceita cliques),
// com uma barra em cima: pegue a barra e arraste o bloco para onde quiser (mouse ou dedo). As setas fazem o mesmo
// sem arrastar. "Salvar" guarda na conta.
(() => {
  // os botões das telas com blocos próprios (Fila de envio, Venda de milhas); os das outras telas vêm de blocos-auto.js,
  // que monta os blocos e chama window.mvoOrganizarBlocos
  const botoes = [...document.querySelectorAll('[data-organizar-blocos]')].filter((b) => !b.dataset.organizarBlocos.startsWith('auto:'));

  const svg = (icone) => `<svg class="menu-icone" aria-hidden="true"><use href="#i-${icone}"/></svg>`;
  const calmo = matchMedia('(prefers-reduced-motion: reduce)').matches;

  function barra(bloco) {
    const b = document.createElement('div');
    b.className = 'bloco-barra';
    b.innerHTML = `<span class="bloco-alca" aria-hidden="true">${svg('grip-vertical')}</span>
      <b class="bloco-nome"></b>
      <span class="bloco-botoes">
        <button type="button" class="bloco-olho bloco-largura" data-largura></button>
        <button type="button" class="bloco-olho" data-olho></button>
        <span class="bloco-setas">
          <button type="button" class="org-seta" data-mover="-1">${svg('arrow-up')}</button>
          <button type="button" class="org-seta" data-mover="1">${svg('arrow-down')}</button>
        </span>
      </span>`;
    const titulo = bloco.dataset.titulo;
    b.querySelector('.bloco-nome').textContent = titulo;
    b.title = 'Segure aqui e arraste o bloco para outro lugar';
    b.querySelector('[data-mover="-1"]').setAttribute('aria-label', `Subir o bloco ${titulo}`);
    b.querySelector('[data-mover="1"]').setAttribute('aria-label', `Descer o bloco ${titulo}`);
    return b;
  }

  function olho(bloco) {
    const escondido = bloco.classList.contains('bloco-escondido');
    const botao = bloco.querySelector('[data-olho]');
    botao.innerHTML = `${svg(escondido ? 'eye-off' : 'eye')}<span>${escondido ? 'escondido' : 'aparece'}</span>`;
    botao.setAttribute('aria-pressed', String(!escondido));
    botao.setAttribute('aria-label', `${escondido ? 'Mostrar' : 'Esconder'} o bloco ${bloco.dataset.titulo}`);
  }

  function largura(bloco) {
    const meia = bloco.classList.contains('bloco-metade');
    const botao = bloco.querySelector('[data-largura]');
    botao.innerHTML = `${svg(meia ? 'columns-2' : 'rectangle-horizontal')}<span>${meia ? 'metade' : 'inteira'}</span>`;
    botao.setAttribute('aria-label', `Largura do bloco ${bloco.dataset.titulo}: ${meia ? 'metade' : 'inteira'}. Tocar para trocar`);
    botao.title = 'Largura: inteira ou metade (dois blocos de metade seguidos ficam lado a lado no computador)';
  }

  // anima a troca de lugar: cada bloco sai de onde estava e desliza até o lugar novo (FLIP)
  function animar(caixa, mudar) {
    const blocos = [...caixa.querySelectorAll(':scope > .bloco')];
    const antes = new Map(blocos.map((b) => [b, b.getBoundingClientRect()]));
    mudar();
    if (calmo) return;
    blocos.forEach((b) => {
      if (b.classList.contains('arrastando')) return;
      const a = antes.get(b), d = b.getBoundingClientRect();
      const dx = a.left - d.left, dy = a.top - d.top;
      if (!dx && !dy) return;
      b.animate([{ transform: `translate(${dx}px, ${dy}px)` }, { transform: 'none' }], { duration: 180, easing: 'cubic-bezier(.23, 1, .32, 1)' });
    });
  }

  function organizar(caixa, botao) {
    if (caixa.classList.contains('organizando')) return;
    const pagina = caixa.dataset.blocos;
    const blocos = () => [...caixa.querySelectorAll(':scope > .bloco')];
    caixa.classList.add('organizando');
    botao.disabled = true;

    const topo = document.createElement('div');
    topo.className = 'blocos-edicao';
    topo.setAttribute('role', 'region');
    topo.setAttribute('aria-label', 'Organizar blocos');
    topo.innerHTML = `<p><b>Organizando a página.</b> Segure a barra de um bloco e arraste para onde quiser (ou use as setas).
        “inteira/metade” muda a largura; o olho esconde o bloco. Só para você.</p>
      <div class="acoes"><button type="button" class="btn primario" data-salvar>Salvar</button>
        <button type="button" class="btn" data-cancelar>Cancelar</button>
        ${caixa.dataset.personalizada ? '<button type="button" class="btn fantasma" data-padrao>Voltar ao de sempre</button>' : ''}
        <span class="pequeno" data-erro role="alert" hidden></span></div>`;
    caixa.before(topo);

    blocos().forEach((bloco) => {
      bloco.prepend(barra(bloco));
      if (bloco.hasAttribute('data-oculto')) { bloco.hidden = false; bloco.classList.add('bloco-escondido'); }
      // o conteúdo vira prévia: aparece inteiro, mas não aceita clique nem foco enquanto organiza
      // (salvar e cancelar recarregam a página, então a moldura não precisa ser desfeita)
      const previa = document.createElement('div');
      previa.className = 'bloco-previa';
      previa.inert = true;
      [...bloco.children].forEach((filho) => { if (!filho.classList.contains('bloco-barra')) previa.append(filho); });
      bloco.append(previa);
      olho(bloco);
      largura(bloco);
    });
    topo.scrollIntoView({ block: 'start', behavior: calmo ? 'auto' : 'smooth' });

    caixa.addEventListener('click', (e) => {
      const seta = e.target.closest('[data-mover]');
      if (seta) {
        const bloco = seta.closest('.bloco');
        animar(caixa, () => {
          if (seta.dataset.mover === '-1' && bloco.previousElementSibling) bloco.previousElementSibling.before(bloco);
          else if (seta.dataset.mover === '1' && bloco.nextElementSibling) bloco.nextElementSibling.after(bloco);
        });
        seta.focus();
        return;
      }
      const larg = e.target.closest('[data-largura]');
      if (larg) { const bloco = larg.closest('.bloco'); animar(caixa, () => bloco.classList.toggle('bloco-metade')); largura(bloco); larg.focus(); return; }
      const ver = e.target.closest('[data-olho]');
      if (ver) { const bloco = ver.closest('.bloco'); bloco.classList.toggle('bloco-escondido'); olho(bloco); ver.focus(); }
    });

    // arrastar pela barra (mouse ou dedo): o bloco vai mudando de lugar enquanto passa por cima dos outros
    let arrastando = null, rolar = 0, ultimo = { x: 0, y: 0 };
    const reposicionar = (x, y) => {
      const sob = document.elementFromPoint(x, y);
      const alvo = sob && sob.closest('.bloco');
      if (!alvo || alvo === arrastando || alvo.parentElement !== caixa) return;
      const r = alvo.getBoundingClientRect();
      // bloco de metade, com o dedo na faixa dele: decide pelo lado (esquerda/direita); senão, por cima/baixo
      const lado = alvo.classList.contains('bloco-metade') && r.width < caixa.getBoundingClientRect().width * .75;
      const antes = lado ? x < r.left + r.width / 2 : y < r.top + r.height / 2;
      if (antes && alvo.previousElementSibling === arrastando) return;
      if (!antes && alvo.nextElementSibling === arrastando) return;
      animar(caixa, () => (antes ? alvo.before(arrastando) : alvo.after(arrastando)));
    };
    const passo = () => {   // perto da borda da tela, a página rola sozinha
      if (!arrastando) return;
      const margem = 70, h = innerHeight;
      const v = ultimo.y < margem ? -(margem - ultimo.y) / 4 : ultimo.y > h - margem ? (ultimo.y - (h - margem)) / 4 : 0;
      if (v) { scrollBy(0, v); reposicionar(ultimo.x, ultimo.y); }
      rolar = requestAnimationFrame(passo);
    };
    caixa.addEventListener('pointerdown', (e) => {
      const alca = e.target.closest('.bloco-barra');
      if (!alca || e.target.closest('button') || (e.pointerType === 'mouse' && e.button !== 0)) return;
      e.preventDefault();
      arrastando = alca.closest('.bloco');
      arrastando.classList.add('arrastando');
      caixa.classList.add('com-arraste');
      alca.setPointerCapture(e.pointerId);
      ultimo = { x: e.clientX, y: e.clientY };
      rolar = requestAnimationFrame(passo);
    });
    caixa.addEventListener('pointermove', (e) => {
      if (!arrastando) return;
      ultimo = { x: e.clientX, y: e.clientY };
      reposicionar(e.clientX, e.clientY);
    });
    const soltar = () => {
      if (!arrastando) return;
      arrastando.classList.remove('arrastando');
      caixa.classList.remove('com-arraste');
      arrastando = null;
      cancelAnimationFrame(rolar);
    };
    caixa.addEventListener('pointerup', soltar);
    caixa.addEventListener('pointercancel', soltar);

    const erro = topo.querySelector('[data-erro]');
    async function enviar(url, dados) {
      const r = await fetch(url, { method: 'POST', body: dados, headers: { 'x-requested-with': 'fetch' } });
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.erro || 'Não consegui salvar.');
      location.reload();
    }
    topo.querySelector('[data-salvar]').addEventListener('click', async () => {
      const dados = new FormData();
      dados.append('pagina', pagina);
      blocos().forEach((b) => {
        dados.append('ordem', b.dataset.bloco);
        if (b.classList.contains('bloco-escondido')) dados.append('oculto', b.dataset.bloco);
        if (b.classList.contains('bloco-metade')) dados.append('metade', b.dataset.bloco);
      });
      try { await enviar('/blocos', dados); } catch (falha) { erro.textContent = falha.message; erro.hidden = false; }
    });
    topo.querySelector('[data-cancelar]').addEventListener('click', () => location.reload());
    topo.querySelector('[data-padrao]')?.addEventListener('click', async () => {
      const dados = new FormData();
      dados.append('pagina', pagina);
      try { await enviar('/blocos/padrao', dados); } catch (falha) { erro.textContent = falha.message; erro.hidden = false; }
    });
  }

  window.mvoOrganizarBlocos = organizar;
  botoes.forEach((botao) => {
    const caixa = document.querySelector(`[data-blocos="${botao.dataset.organizarBlocos}"]`);
    if (caixa) botao.addEventListener('click', () => organizar(caixa, botao));
  });
})();
