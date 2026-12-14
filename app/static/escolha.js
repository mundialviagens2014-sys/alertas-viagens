// Campo de escolha com busca: a lista suspensa que aceita digitar, colar e copiar (10/12).
//
// - <select data-escolha>: escolha fechada. O <select> continua no formulário (escondido) e é ele que vai com o valor;
//   por cima, um campo de texto mostra o nome escolhido (dá para selecionar e copiar). Digitar ou colar um nome filtra
//   a lista; colar um nome que só tem uma opção já escolhe.
// - <input list="id" data-escolha>: texto livre com a lista suspensa (o que for digitado continua valendo).
//
// Cada <option> pode ter data-nome (o que aparece no campo e é copiado), data-detalhe (à direita na lista e embaixo
// do campo) e data-grupo; <optgroup> vira o título do grupo. Ao escolher uma opção da lista, o campo dispara o evento
// "mvo-escolha" com os dados dela (detail.dados = os data-* da opção). Quem muda o valor por código (select.value = …, como a
// leitura do print pela IA) é acompanhado sozinho. Teclado: setas, Enter, Esc; Tab confirma a opção destacada.
(() => {
  const normal = (t) => (t || '').normalize('NFD').replace(/[̀-ͯ]/g, '').toLowerCase().replace(/\s+/g, ' ').trim();
  const seta = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 9l6 6 6-6"/></svg>';
  const LIMITE = 200;   // opções desenhadas de uma vez (o resto aparece ao digitar)
  let contador = 0;
  let avisouAgora = false;   // um aviso de campo obrigatório por envio do formulário

  function itensDe(origem) {
    const datalist = origem.tagName === 'DATALIST';
    return [...origem.querySelectorAll('option')].map((o) => {
      const valor = o.value;
      const texto = (o.textContent || '').replace(/\s+/g, ' ').trim();
      const nome = (o.dataset.nome || (datalist ? valor : texto)).trim();
      let detalhe = (o.dataset.detalhe !== undefined ? o.dataset.detalhe : (datalist ? (o.label || texto) : '')).trim();
      if (detalhe && valor) detalhe = detalhe.replace(new RegExp('\\s*\\(' + valor.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + '\\)$'), '');
      if (normal(detalhe) === normal(nome)) detalhe = '';
      const grupo = o.dataset.grupo || (o.parentElement && o.parentElement.tagName === 'OPTGROUP' ? o.parentElement.label : '');
      // dados: os data-* da opção, para quem ouve o evento "mvo-escolha" (ex.: a agência do agente escolhido)
      return { valor, nome, detalhe, grupo, dados: Object.assign({}, o.dataset), vazio: !datalist && valor === '', busca: normal([valor, nome, detalhe, grupo].join(' ')) };
    });
  }

  function montar(campo) {
    if (!campo || campo.dataset.escolhaPronto) return;
    const fechada = campo.tagName === 'SELECT';
    const origem = fechada ? campo : document.getElementById(campo.dataset.escolha || campo.getAttribute('list'));
    if (!origem) return;
    campo.dataset.escolhaPronto = '1';
    const id = 'escolha-' + (++contador);
    let itens = itensDe(origem), visiveis = [], ativo = -1, calado = false, avisoAte = 0, acabouDeFocar = false;

    const caixa = document.createElement('div');
    caixa.className = 'escolha ' + (fechada ? 'fechada' : 'livre');
    const linha = document.createElement('div'); linha.className = 'escolha-campo';
    let entrada;
    campo.before(caixa);
    if (fechada) {
      entrada = document.createElement('input');
      entrada.type = 'text';
      entrada.id = (campo.id || id) + '-busca';
      if (campo.id) document.querySelectorAll(`label[for="${CSS.escape(campo.id)}"]`).forEach((l) => { l.htmlFor = entrada.id; });
      const rotulo = campo.getAttribute('aria-label'); if (rotulo) entrada.setAttribute('aria-label', rotulo);
      campo.hidden = true; campo.tabIndex = -1;
      linha.append(entrada);
      caixa.append(linha, campo);
    } else {
      entrada = campo;
      campo.removeAttribute('list');   // a lista do navegador sai: a nossa aceita colar e mostra o detalhe
      linha.append(campo);
      caixa.append(linha);
    }
    entrada.setAttribute('role', 'combobox');
    entrada.setAttribute('aria-autocomplete', 'list');
    entrada.setAttribute('aria-expanded', 'false');
    entrada.setAttribute('aria-controls', id + '-lista');
    entrada.autocomplete = 'off'; entrada.spellcheck = false;
    const botao = document.createElement('button');
    botao.type = 'button'; botao.className = 'escolha-abrir'; botao.tabIndex = -1;
    botao.setAttribute('aria-label', 'Mostrar a lista'); botao.innerHTML = seta;
    linha.append(botao);
    const lista = document.createElement('ul');
    lista.className = 'escolha-lista'; lista.id = id + '-lista'; lista.setAttribute('role', 'listbox'); lista.hidden = true;
    const info = document.createElement('div');
    info.className = 'escolha-info'; info.hidden = true; info.setAttribute('aria-live', 'polite');
    caixa.append(lista, info);

    const vazio = () => itens.find((i) => i.vazio);
    const placeholder = () => {
      // data-escolha-dica manda no texto do campo vazio (ex.: "Agências"); sem ela, o texto da opção vazia
      if (campo.dataset.escolhaDica) return campo.dataset.escolhaDica;
      const v = vazio(); const t = v ? v.nome.replace(/^[\s—–-]+|[\s—–-]+$/g, '') : '';
      return t || 'Escolha…';
    };
    if (fechada) entrada.placeholder = placeholder();
    const escolhido = () => fechada ? itens.find((i) => !i.vazio && i.valor === campo.value) || null
      : itens.find((i) => normal(i.valor) === normal(campo.value)) || null;
    const selecionado = (it) => fechada ? it.valor === campo.value : normal(it.valor) === normal(campo.value) && campo.value !== '';
    const exato = (texto) => {
      const q = normal(texto); if (!q) return null;
      const iguais = itens.filter((i) => !i.vazio && (normal(i.valor) === q || normal(i.nome) === q));
      if (iguais.length === 1) return iguais[0];
      const porDetalhe = itens.filter((i) => !i.vazio && i.detalhe && normal(i.detalhe) === q);
      return porDetalhe.length === 1 ? porDetalhe[0] : null;
    };

    // o grupo da opção escolhida (na conta da emissão, o programa) vai em destaque: é ele que diz de onde saem os pontos
    function mostrarInfo(texto, alerta, grupo) {
      info.replaceChildren();
      if (grupo) { const g = document.createElement('b'); g.className = 'escolha-info-grupo'; g.textContent = grupo; info.append(g); }
      if (texto) info.append(document.createTextNode((grupo ? ' ' : '') + texto));
      info.hidden = !texto && !grupo; info.classList.toggle('alerta', !!alerta);
    }
    function sincronizar() {
      const it = escolhido();
      if (fechada) {
        const nome = it ? it.nome : '';
        if (entrada.value !== nome) entrada.value = nome;
        entrada.classList.toggle('preenchido-ia', campo.classList.contains('preenchido-ia'));
        entrada.readOnly = campo.disabled;
      }
      botao.hidden = campo.disabled || (!fechada && campo.readOnly);
      caixa.classList.toggle('so-leitura', campo.disabled || entrada.readOnly);
      if (Date.now() < avisoAte) return;
      mostrarInfo(it ? it.detalhe : '', false, it && fechada ? it.grupo : '');
    }
    function avisar(texto) { avisoAte = Date.now() + 5000; mostrarInfo(texto, true); setTimeout(() => { if (Date.now() >= avisoAte) sincronizar(); }, 5100); }

    function filtrar(consulta) {
      const palavras = normal(consulta).split(' ').filter(Boolean);
      let achados = itens.filter((i) => palavras.every((p) => i.busca.includes(p)));
      if (palavras.length && !itens.some((i) => i.grupo)) {   // sem grupos: quem começa com o que foi digitado vem antes
        const q = normal(consulta);
        const peso = (i) => (normal(i.valor).startsWith(q) || normal(i.nome).startsWith(q) ? 0 : 1);
        achados = achados.map((i, n) => [i, peso(i), n]).sort((a, b) => a[1] - b[1] || a[2] - b[2]).map((x) => x[0]);
      }
      return achados;
    }
    function desenhar(achados, consulta) {
      visiveis = achados.slice(0, LIMITE);
      lista.replaceChildren();
      let grupo = null;
      visiveis.forEach((it, n) => {
        if (it.grupo && it.grupo !== grupo) {
          grupo = it.grupo;
          const g = document.createElement('li'); g.className = 'escolha-grupo'; g.setAttribute('role', 'presentation'); g.textContent = it.grupo;
          lista.append(g);
        }
        const li = document.createElement('li');
        li.id = `${id}-o${n}`; li.setAttribute('role', 'option'); li.dataset.n = n;
        li.setAttribute('aria-selected', String(selecionado(it)));
        if (it.vazio) li.classList.add('opcao-vazia');
        const nome = document.createElement('span'); nome.className = 'escolha-nome'; nome.textContent = it.nome || '—';
        li.append(nome);
        if (it.detalhe) { const d = document.createElement('span'); d.className = 'escolha-detalhe'; d.textContent = it.detalhe; li.append(d); }
        lista.append(li);
      });
      if (!visiveis.length) {
        const li = document.createElement('li'); li.className = 'escolha-vazio'; li.setAttribute('role', 'presentation');
        li.textContent = consulta ? `Nada com “${consulta}” na lista` + (fechada ? '.' : ': o que você digitou fica valendo.')
          : (campo.dataset.escolhaVazia || 'Nenhuma opção ainda.');
        lista.append(li);
      } else if (achados.length > visiveis.length) {
        const li = document.createElement('li'); li.className = 'escolha-vazio'; li.setAttribute('role', 'presentation');
        li.textContent = `Mais ${achados.length - visiveis.length}: digite para achar.`;
        lista.append(li);
      }
    }
    function ativar(n) {
      lista.querySelector('.ativa')?.classList.remove('ativa');
      const li = n >= 0 ? lista.querySelector(`[data-n="${n}"]`) : null;
      ativo = li ? n : -1;   // sem opção nessa posição (nada bateu com o que foi digitado): nenhuma fica destacada
      if (!li) { entrada.removeAttribute('aria-activedescendant'); return; }
      li.classList.add('ativa'); entrada.setAttribute('aria-activedescendant', li.id);
      li.scrollIntoView({ block: 'nearest' });
    }
    function abrir(consulta, achados) {
      if (campo.disabled || entrada.readOnly) return;
      desenhar(achados || filtrar(consulta), consulta);
      lista.hidden = false; caixa.classList.add('aberta'); entrada.setAttribute('aria-expanded', 'true');
      // perto do pé da tela (ou da barra de baixo do celular), a lista abre para cima
      const barra = document.querySelector('.am-abas');
      const chao = barra && barra.offsetParent !== null ? barra.getBoundingClientRect().top : innerHeight;
      const r = linha.getBoundingClientRect();
      caixa.classList.toggle('para-cima', chao - r.bottom < 260 && r.top > chao - r.bottom);
      const n = visiveis.findIndex(selecionado);
      ativar(n >= 0 ? n : (consulta ? 0 : -1));
    }
    function fechar() {
      lista.hidden = true; caixa.classList.remove('aberta', 'para-cima'); entrada.setAttribute('aria-expanded', 'false');
      entrada.removeAttribute('aria-activedescendant'); ativo = -1;
    }
    function avisarMudanca() {
      calado = true;
      campo.dispatchEvent(new Event('input', { bubbles: true }));
      campo.dispatchEvent(new Event('change', { bubbles: true }));
      calado = false;
    }
    function escolher(it) {
      const novo = it.valor, mudou = campo.value !== novo;
      calado = true; campo.value = novo; calado = false;
      avisoAte = 0;
      sincronizar(); fechar();
      if (mudou) avisarMudanca();
      // qual opção foi escolhida (duas podem ter o mesmo texto): quem precisa dos dados dela ouve este evento
      campo.dispatchEvent(new CustomEvent('mvo-escolha', { bubbles: true, detail: { valor: it.valor, nome: it.nome, detalhe: it.detalhe, dados: it.dados } }));
    }
    function resolver() {   // saiu do campo ou deu Enter sem opção destacada
      const texto = entrada.value.trim();
      if (fechada) {
        const atual = escolhido();
        if (texto === (atual ? atual.nome : '')) { sincronizar(); return; }
        if (!texto) { const v = vazio(); if (v) escolher(v); else sincronizar(); return; }
        const it = exato(texto); if (it) { escolher(it); return; }
        const achados = filtrar(texto).filter((i) => !i.vazio);
        if (achados.length === 1) { escolher(achados[0]); return; }
        sincronizar();
        avisar(achados.length ? `“${texto}” bate com ${achados.length} opções: escolha uma na lista.` : `Nada com “${texto}” na lista.`);
      } else {
        const it = exato(texto);
        if (it && it.valor !== campo.value) escolher(it); else sincronizar();
      }
    }

    entrada.addEventListener('input', (e) => {
      if (calado) return;
      avisoAte = 0;
      const texto = entrada.value, achados = filtrar(texto);
      if (e.inputType === 'insertFromPaste' || e.inputType === 'insertFromDrop') {   // colou: se só uma opção serve, já escolhe
        const so = exato(texto) || (fechada && achados.filter((i) => !i.vazio).length === 1 ? achados.find((i) => !i.vazio) : null);
        if (so) { escolher(so); return; }
      }
      if (!texto.trim() && !fechada) { fechar(); sincronizar(); return; }
      abrir(texto, achados);
    });
    entrada.addEventListener('keydown', (e) => {
      if (entrada.readOnly) return;
      const aberta = !lista.hidden;
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        e.preventDefault();
        if (!aberta) { abrir(''); return; }
        if (!visiveis.length) return;
        const passo = e.key === 'ArrowDown' ? 1 : -1;
        ativar(ativo < 0 ? (passo > 0 ? 0 : visiveis.length - 1) : Math.min(Math.max(ativo + passo, 0), visiveis.length - 1));
      } else if (e.key === 'Enter') {
        if (aberta) { e.preventDefault(); if (ativo >= 0) escolher(visiveis[ativo]); else { resolver(); fechar(); } }
      } else if (e.key === 'Escape') {
        if (aberta) { e.preventDefault(); e.stopPropagation(); fechar(); if (fechada) sincronizar(); }
      } else if (e.key === 'Tab') {
        if (aberta && ativo >= 0 && normal(entrada.value) !== normal((escolhido() || {}).nome)) escolher(visiveis[ativo]);
      }
    });
    entrada.addEventListener('focus', () => { acabouDeFocar = true; setTimeout(() => { if (document.activeElement === entrada) entrada.select(); }, 0); });
    entrada.addEventListener('mouseup', (e) => { if (acabouDeFocar) e.preventDefault(); acabouDeFocar = false; });
    entrada.addEventListener('click', () => { if (lista.hidden) abrir(''); });
    botao.addEventListener('mousedown', (e) => e.preventDefault());   // o foco fica no campo
    botao.addEventListener('click', () => { if (lista.hidden) { entrada.focus(); abrir(''); } else fechar(); });
    lista.addEventListener('mousedown', (e) => e.preventDefault());
    lista.addEventListener('click', (e) => {
      const li = e.target.closest('[role=option]'); if (!li) return;
      escolher(visiveis[Number(li.dataset.n)]);
    });
    caixa.addEventListener('focusout', (e) => {
      if (caixa.contains(e.relatedTarget)) return;
      setTimeout(() => { if (!caixa.contains(document.activeElement)) { if (!lista.hidden || entrada.value.trim() !== ((escolhido() || {}).nome || '')) resolver(); fechar(); } }, 0);
    });
    document.addEventListener('mousedown', (e) => { if (!lista.hidden && !caixa.contains(e.target)) fechar(); });

    // quem muda o valor por código (ex.: a leitura do print) aparece no campo
    const proto = fechada ? HTMLSelectElement.prototype : HTMLInputElement.prototype;
    const nativo = Object.getOwnPropertyDescriptor(proto, 'value');
    Object.defineProperty(campo, 'value', {
      configurable: true,
      get() { return nativo.get.call(this); },
      set(v) { nativo.set.call(this, v); if (!calado) sincronizar(); },
    });
    if (fechada) campo.addEventListener('change', () => { if (!calado) sincronizar(); });
    // escolha obrigatória ainda vazia: o <select> está escondido e o navegador não consegue apontar para ele (o botão
    // de enviar parecia não fazer nada). O aviso vai para o campo que a pessoa vê.
    if (fechada) {
      campo.addEventListener('invalid', (e) => {
        e.preventDefault();
        entrada.setCustomValidity(entrada.value.trim() ? 'Escolha uma opção da lista.' : 'Preencha este campo.');
        if (avisouAgora) return;   // vários vazios no mesmo envio: o aviso fica no primeiro
        avisouAgora = true; setTimeout(() => { avisouAgora = false; }, 0);
        entrada.reportValidity();
        entrada.focus();
      });
      entrada.addEventListener('input', () => entrada.setCustomValidity(''));
      campo.addEventListener('change', () => entrada.setCustomValidity(''));
    }
    new MutationObserver(sincronizar).observe(campo, { attributes: true, attributeFilter: ['class', 'disabled', 'readonly'] });
    new MutationObserver(() => { itens = itensDe(origem); if (fechada) entrada.placeholder = placeholder(); sincronizar(); })
      .observe(origem, { childList: true, subtree: true });
    campo.form?.addEventListener('reset', () => setTimeout(sincronizar, 0));
    sincronizar();
  }

  const montarTodos = (raiz) => (raiz || document).querySelectorAll('select[data-escolha], input[data-escolha]').forEach(montar);
  window.mvoEscolha = { montar, montarTodos };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', () => montarTodos());
  else montarTodos();
})();
