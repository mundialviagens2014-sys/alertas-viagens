// Assistente do MVO (computador): o botão do canto inferior direito. Pergunta em /assistente/perguntar; quando a
// resposta traz "ir", a tela vai sozinha para a página. A conversa fica guardada na aba (sessionStorage), para
// continuar depois que a página muda.
(() => {
  const raiz = document.querySelector('[data-assistente]'); if (!raiz) return;
  const painel = raiz.querySelector('.assistente-painel'), botao = raiz.querySelector('[data-abrir]');
  const conversa = raiz.querySelector('[data-conversa]'), form = raiz.querySelector('[data-form]');
  const campo = form.querySelector('input'), sugestoes = raiz.querySelector('[data-sugestoes]');
  const CHAVE = 'mvo-assistente';
  let estado = { aberto: false, mensagens: [] };
  try { estado = Object.assign(estado, JSON.parse(sessionStorage.getItem(CHAVE) || '{}')); } catch (e) { /* sem armazenamento */ }
  if (!Array.isArray(estado.mensagens)) estado.mensagens = [];
  const guardar = () => { try { sessionStorage.setItem(CHAVE, JSON.stringify({ aberto: estado.aberto, mensagens: estado.mensagens.slice(-30) })); } catch (e) { /* cheio ou bloqueado */ } };

  function bolha(m) {
    const div = document.createElement('div'); div.className = 'assistente-msg ' + (m.de === 'eu' ? 'eu' : 'mvo');
    const p = document.createElement('p'); p.textContent = m.texto; div.append(p);
    if (m.detalhes && m.detalhes.length) {
      const ul = document.createElement('ul');
      m.detalhes.forEach((d) => { const li = document.createElement('li'); li.textContent = d; ul.append(li); });
      div.append(ul);
    }
    if (m.link && !m.foi) { const a = document.createElement('a'); a.href = m.link; a.textContent = 'Abrir no MVO →'; div.append(a); }
    conversa.append(div); conversa.scrollTop = conversa.scrollHeight;
    return div;
  }
  function desenhar() {
    conversa.replaceChildren();
    if (!estado.mensagens.length) bolha({ de: 'mvo', texto: 'Olá! Posso dizer números do MVO (fila, vendas, milhas, clientes) e abrir qualquer página para você.' });
    estado.mensagens.forEach(bolha);
    sugestoes.hidden = estado.mensagens.length > 0;
  }
  function abrir(sim) {
    estado.aberto = sim; painel.hidden = !sim; botao.setAttribute('aria-expanded', String(sim));
    raiz.classList.toggle('aberto', sim); guardar();
    if (sim) { desenhar(); setTimeout(() => campo.focus(), 30); }
  }
  async function perguntar(texto) {
    texto = (texto || '').trim(); if (!texto) return;
    estado.mensagens.push({ de: 'eu', texto }); desenhar(); guardar();
    campo.value = ''; campo.disabled = true;
    const espera = bolha({ de: 'mvo', texto: 'Consultando…' }); espera.classList.add('esperando');
    let m;
    try {
      const r = await fetch('/assistente/perguntar', { method: 'POST', headers: { 'X-Requested-With': 'fetch' },
        body: new URLSearchParams({ pergunta: texto }) });
      if (r.status === 401 || r.redirected) throw new Error('Sua sessão acabou: entre de novo no MVO.');
      if (!r.ok) throw new Error('Não consegui consultar agora. Tente de novo.');
      const j = await r.json();
      m = { de: 'mvo', texto: j.texto, detalhes: j.detalhes || [], link: j.link || null, foi: !!j.ir };
      estado.mensagens.push(m); guardar(); desenhar();
      if (j.ir) {   // leva sozinho para a página (a conversa reabre lá)
        const destino = new URL(j.ir, location.origin);
        setTimeout(() => {
          const mesma = destino.pathname === location.pathname && destino.search === location.search;
          location.href = destino.href; if (mesma && destino.hash) location.reload();
        }, 450);
        return;
      }
    } catch (erro) {
      espera.remove();
      bolha({ de: 'mvo', texto: erro.message || 'Não consegui consultar agora. Confira a internet e tente de novo.' });
    }
    campo.disabled = false; campo.focus();
  }

  botao.addEventListener('click', () => abrir(painel.hidden));
  raiz.querySelector('[data-fechar]').addEventListener('click', () => { abrir(false); botao.focus(); });
  raiz.querySelector('[data-limpar]').addEventListener('click', () => { estado.mensagens = []; guardar(); desenhar(); campo.focus(); });
  form.addEventListener('submit', (e) => { e.preventDefault(); perguntar(campo.value); });
  sugestoes.addEventListener('click', (e) => { const b = e.target.closest('button'); if (b) perguntar(b.textContent); });
  document.addEventListener('keydown', (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') { e.preventDefault(); abrir(painel.hidden); }
    else if (e.key === 'Escape' && !painel.hidden && painel.contains(document.activeElement)) { abrir(false); botao.focus(); }
  });
  if (estado.aberto) abrir(true);
})();
