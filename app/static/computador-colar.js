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
