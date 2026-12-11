// Página da cobrança: os botões "Copiar" (código PIX e linha digitável). Sem o script, o campo continua
// selecionável à mão.
document.addEventListener('click', function (evento) {
  var botao = evento.target.closest('[data-copiar-de]');
  if (!botao) return;
  var campo = document.getElementById(botao.getAttribute('data-copiar-de'));
  if (!campo) return;
  var texto = (campo.value || campo.textContent || '').trim();
  var rotulo = botao.textContent;
  function feito() {
    botao.textContent = 'Copiado ✓';
    setTimeout(function () { botao.textContent = rotulo; }, 1800);
  }
  function selecionar() {
    campo.focus();
    if (campo.select) campo.select();
    try { if (document.execCommand('copy')) feito(); } catch (erro) { /* o texto fica selecionado para copiar à mão */ }
  }
  if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(texto).then(feito, selecionar);
  else selecionar();
});
