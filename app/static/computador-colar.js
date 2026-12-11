// Computador virtual: colar na tela o que foi copiado fora dela.
// Roda DENTRO da página da tela (Selkies), na máquina: o porteiro da máquina busca este arquivo no MVO e entrega como
// /mvo-colar.js (vm/porteiro.py). Assim ele muda com a publicação do MVO, sem rodar o comando do Mac de novo.
//
// A tela só busca a área de transferência de quem usa quando a janela dela ganha o foco. Dentro do MVO (e no app
// instalado) esse aviso muitas vezes não vem e o Ctrl+V cola o que era antigo. Aqui:
// 1. pede a mesma busca ao clicar na tela, ao apertar Ctrl (antes do V) e ao voltar para a página;
// 2. se a leitura completa (com formatação) falhar dentro da moldura do MVO, tenta a leitura só do texto;
// 3. conta para a página do MVO (moldura de cima) se a leitura deu certo ou o nome do erro — nunca o que foi copiado —
//    para a equipe do MVO conseguir ver o que acontece (aparece no console da página do MVO como [colar]).
(() => {
  if (window.__mvoColar) return;
  window.__mvoColar = true;
  const area = navigator.clipboard;
  const dentroDoMvo = window.parent !== window;

  const contar = (evento, detalhe) => {
    if (!dentroDoMvo) return;
    try { window.parent.postMessage({ tipo: 'mvo-colar', evento, detalhe: String(detalhe || '').slice(0, 120) }, '*'); }
    catch (e) { /* nada */ }
  };

  if (area && area.readText) {
    const lerTexto = area.readText.bind(area);
    const lerTudo = area.read ? area.read.bind(area) : null;
    area.readText = () => lerTexto().then(
      (texto) => { contar('lido', 'texto'); return texto; },
      (erro) => { contar('erro', 'readText: ' + (erro && (erro.name + ' ' + erro.message))); throw erro; });
    if (lerTudo && window.ClipboardItem) {
      area.read = (...args) => lerTudo(...args).then(
        (itens) => { contar('lido', 'completo'); return itens; },
        (erro) => {
          contar('erro', 'read: ' + (erro && (erro.name + ' ' + erro.message)));
          // sem a leitura completa, entrega só o texto (o que importa para colar)
          return lerTexto().then((texto) => {
            contar('lido', 'texto (depois do erro)');
            return [new ClipboardItem({ 'text/plain': new Blob([texto], { type: 'text/plain' }) })];
          });
        });
    }
  }

  let ultima = 0;
  const buscar = (motivo) => {
    const agora = Date.now();
    if (agora - ultima < 400) return;
    if (!document.hasFocus()) { contar('sem-foco', motivo); return; }
    ultima = agora;
    contar('buscar', motivo);
    window.dispatchEvent(new Event('focus'));
  };
  addEventListener('pointerdown', () => buscar('clique'), true);
  addEventListener('keydown', (e) => { if (e.key === 'Control' || e.key === 'Meta') buscar('ctrl'); }, true);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) buscar('voltou'); });
  addEventListener('message', (e) => {   // a página do MVO avisa quando a janela do app volta a ficar ativa
    if (e.source === window.parent && e.data && e.data.tipo === 'mvo-colar-buscar') buscar('mvo');
  });
  addEventListener('focus', (e) => { if (e.isTrusted) contar('foco', 'da janela'); });
  contar('pronto', 'script carregado');
})();

// Arquivos baixados na tela vão também para o PC de quem está usando.
// O Chromium da tela salva na pasta Downloads dele (no Mac). O porteiro da máquina lista os que terminaram de baixar
// (/mvo-baixados) e entrega cada um uma vez só (/mvo-baixar): se duas pessoas estão com a tela aberta, vai para quem
// está mexendo nela (aba à vista e uso nos últimos 15 minutos). Dentro do MVO, quem salva é a página do MVO (a moldura
// da tela não pode baixar sozinha); na aba própria da tela, salva aqui mesmo.
(() => {
  if (window.__mvoBaixar) return;
  window.__mvoBaixar = true;
  const dentroDoMvo = window.parent !== window;
  const USO = 15 * 60 * 1000;
  const MAXIMO = 300 * 1024 * 1024;   // maior que isso: pelo painel lateral (Arquivos)
  let desde = null, ocupado = false, ultimoUso = Date.now(), relogio = null;
  const usou = () => { ultimoUso = Date.now(); };
  addEventListener('pointerdown', usou, true);
  addEventListener('keydown', usou, true);

  const aviso = (texto) => {
    const caixa = document.createElement('div');
    caixa.textContent = texto;
    caixa.style.cssText = 'position:fixed;right:16px;bottom:16px;z-index:2147483647;max-width:360px;padding:10px 14px;' +
      'border-radius:10px;background:#13007a;color:#fff;font:14px/1.4 system-ui,sans-serif;box-shadow:0 8px 24px #0006';
    document.body.appendChild(caixa);
    setTimeout(() => caixa.remove(), 6000);
  };
  const salvar = (nome, blob) => {
    if (dentroDoMvo) {
      window.parent.postMessage({ tipo: 'mvo-arquivo', nome, blob }, '*');
      return;
    }
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = nome;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 60000);
  };
  const parar = () => { if (relogio) clearInterval(relogio); relogio = null; };

  const olhar = async () => {
    if (ocupado || document.hidden) return;
    if (desde !== null && Date.now() - ultimoUso > USO) return;
    ocupado = true;
    try {
      const r = await fetch('/mvo-baixados' + (desde === null ? '' : '?desde=' + desde),
                            { cache: 'no-store', credentials: 'same-origin' });
      if (r.status === 404) { parar(); return; }   // máquina ainda sem esta função (rodar o comando do Mac)
      if (!r.ok) return;
      const dados = await r.json();
      if (!dados.ligado) { parar(); return; }
      if (desde === null) { desde = dados.agora; return; }   // só o que for baixado daqui em diante
      for (const arq of dados.arquivos || []) {
        desde = Math.max(desde, arq.quando);
        if (arq.tamanho > MAXIMO) {
          aviso(`“${arq.nome}” é grande demais para ir sozinho: pegue pelo painel lateral da tela (Arquivos).`);
          continue;
        }
        const resposta = await fetch('/mvo-baixar?nome=' + encodeURIComponent(arq.nome),
                                     { cache: 'no-store', credentials: 'same-origin' });
        if (!resposta.ok) continue;   // 409: já foi para o PC de outra pessoa
        salvar(arq.nome, await resposta.blob());
        aviso(`Salvo também no seu computador: ${arq.nome}`);
      }
    } catch (e) { /* sem rede: tenta de novo daqui a pouco */ }
    finally { ocupado = false; }
  };
  relogio = setInterval(olhar, 3000);
  olhar();
})();
