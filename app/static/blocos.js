// Organizar blocos: cada conta escolhe a ordem dos blocos de uma página e esconde o que não usa.
// No modo de organizar, os blocos viram barras (título, alça, setas, mostrar/esconder); "Salvar" guarda na conta.
(() => {
  const botoes = document.querySelectorAll('[data-organizar-blocos]');
  if (!botoes.length) return;

  const svg = (icone) => `<svg class="menu-icone" aria-hidden="true"><use href="#i-${icone}"/></svg>`;

  function barra(bloco) {
    const b = document.createElement('div');
    b.className = 'bloco-barra';
    b.innerHTML = `<span class="bloco-alca" aria-hidden="true">${svg('grip-vertical')}</span>
      <b class="bloco-nome"></b>
      <button type="button" class="bloco-olho bloco-largura" data-largura></button>
      <button type="button" class="bloco-olho" data-olho></button>
      <span class="bloco-setas">
        <button type="button" class="org-seta" data-mover="-1">${svg('arrow-up')}</button>
        <button type="button" class="org-seta" data-mover="1">${svg('arrow-down')}</button>
      </span>`;
    const titulo = bloco.dataset.titulo;
    b.querySelector('.bloco-nome').textContent = titulo;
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
    topo.innerHTML = `<p><b>Organizando a página.</b> Arraste pela alça ou use as setas; “inteira/metade” muda a largura e o olho esconde o bloco (só para você).</p>
      <div class="acoes"><button type="button" class="btn primario" data-salvar>Salvar</button>
        <button type="button" class="btn" data-cancelar>Cancelar</button>
        ${caixa.dataset.personalizada ? '<button type="button" class="btn fantasma" data-padrao>Voltar à ordem de sempre</button>' : ''}
        <span class="pequeno" data-erro role="alert" hidden></span></div>`;
    caixa.before(topo);

    blocos().forEach((bloco) => {
      bloco.prepend(barra(bloco));
      if (bloco.hasAttribute('data-oculto')) { bloco.hidden = false; bloco.classList.add('bloco-escondido'); }
      bloco.draggable = true;
      olho(bloco);
      largura(bloco);
    });
    topo.scrollIntoView({ block: 'start', behavior: 'smooth' });

    caixa.addEventListener('click', (e) => {
      const seta = e.target.closest('[data-mover]');
      if (seta) {
        const bloco = seta.closest('.bloco');
        if (seta.dataset.mover === '-1' && bloco.previousElementSibling) bloco.previousElementSibling.before(bloco);
        else if (seta.dataset.mover === '1' && bloco.nextElementSibling) bloco.nextElementSibling.after(bloco);
        seta.focus();
        return;
      }
      const larg = e.target.closest('[data-largura]');
      if (larg) { const bloco = larg.closest('.bloco'); bloco.classList.toggle('bloco-metade'); largura(bloco); larg.focus(); return; }
      const ver = e.target.closest('[data-olho]');
      if (ver) { const bloco = ver.closest('.bloco'); bloco.classList.toggle('bloco-escondido'); olho(bloco); ver.focus(); }
    });

    let arrastando = null;
    caixa.addEventListener('dragstart', (e) => {
      arrastando = e.target.closest('.bloco');
      if (!arrastando) return;
      arrastando.classList.add('arrastando');
      e.dataTransfer.effectAllowed = 'move';
      try { e.dataTransfer.setData('text/plain', arrastando.dataset.titulo); } catch {}
    });
    caixa.addEventListener('dragover', (e) => {
      if (!arrastando) return;
      e.preventDefault();
      const alvo = e.target.closest('.bloco');
      if (!alvo || alvo === arrastando) return;
      const r = alvo.getBoundingClientRect();
      if (e.clientY < r.top + r.height / 2) alvo.before(arrastando); else alvo.after(arrastando);
    });
    const soltar = () => { if (arrastando) arrastando.classList.remove('arrastando'); arrastando = null; };
    caixa.addEventListener('drop', (e) => { e.preventDefault(); soltar(); });
    caixa.addEventListener('dragend', soltar);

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

  botoes.forEach((botao) => {
    const caixa = document.querySelector(`[data-blocos="${botao.dataset.organizarBlocos}"]`);
    if (caixa) botao.addEventListener('click', () => organizar(caixa, botao));
  });
})();
