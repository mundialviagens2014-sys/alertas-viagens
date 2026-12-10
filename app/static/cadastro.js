// Cadastro do cliente por link: mostra uma pergunta por vez. Sem este script, todas aparecem e o formulário funciona.
document.addEventListener("DOMContentLoaded", () => {
  const form = document.querySelector("form[data-passos]");
  if (!form) return;
  document.body.classList.add("cad-js");

  const todos = [...form.querySelectorAll("[data-passo]")];
  const barra = form.querySelector("[data-barra]");
  const contagem = form.querySelector("[data-contagem]");
  const erro = form.querySelector("[data-erro]");
  const bVoltar = form.querySelector("[data-voltar]");
  const bProximo = form.querySelector("[data-proximo]");
  const bEnviar = form.querySelector("[data-enviar]");
  const outro = form.querySelector("[data-campo-outro]");
  let atual = 0;

  // passo condicional (data-se="campo=valor"): só aparece se a resposta bater
  const ativo = (p) => {
    const se = p.dataset.se;
    if (!se) return true;
    const [campo, valor] = se.split("=");
    const marcado = form.querySelector(`[name="${campo}"]:checked`);
    return !!marcado && marcado.value === valor;
  };
  const visiveis = () => todos.filter(ativo);

  function validar(p) {
    for (const c of p.querySelectorAll(".cad-campo")) c.classList.remove("invalido");
    for (const c of p.querySelectorAll("input[required], textarea[required]")) {
      if (!c.value.trim()) { c.classList.add("invalido"); c.focus(); return "Responda para continuar."; }
    }
    const tel = p.querySelector("[data-telefone]");
    if (tel) {
      const d = tel.value.replace(/\D/g, "");
      if (d.length < 10 || d.length > 13) { tel.classList.add("invalido"); tel.focus(); return "Confira o número, com DDD. Exemplo: 88 98887-0400"; }
    }
    const grupo = p.querySelector("[data-obrigatorio]");
    if (grupo && !grupo.querySelector("input:checked")) return "Escolha uma opção.";
    const marcadoOutro = p.querySelector("[data-outro]:checked");
    if (marcadoOutro && outro && !outro.value.trim()) { outro.classList.add("invalido"); outro.focus(); return "Diga qual cidade."; }
    return "";
  }

  function mostrar(i, voltando) {
    const lista = visiveis();
    atual = Math.max(0, Math.min(i, lista.length - 1));
    for (const p of todos) p.classList.remove("atual", "voltando");
    const p = lista[atual];
    p.classList.add("atual");
    if (voltando) p.classList.add("voltando");
    erro.textContent = "";
    const perguntas = lista.length - 1; // a primeira é a apresentação
    barra.style.width = `${Math.round((atual / perguntas) * 100)}%`;
    contagem.textContent = atual === 0 ? "" : `Pergunta ${atual} de ${perguntas}`;
    const ultimo = atual === lista.length - 1;
    bVoltar.hidden = atual === 0;
    bProximo.hidden = ultimo;
    bEnviar.hidden = !ultimo;
    bProximo.textContent = atual === 0 ? "Começar" : "Próxima →";
    // campo de texto ganha o cursor (no celular já abre o teclado)
    const foco = p.querySelector("input.cad-campo:not(.cad-outro), textarea");
    if (foco && atual > 0) foco.focus({ preventScroll: true });
    form.scrollIntoView({ block: "start", behavior: "smooth" });
  }

  function avancar() {
    const p = visiveis()[atual];
    const msg = validar(p);
    if (msg) { erro.textContent = msg; return; }
    mostrar(atual + 1);
  }

  bProximo.addEventListener("click", avancar);
  bVoltar.addEventListener("click", () => mostrar(atual - 1, true));

  // Enter no campo de texto vai para a próxima (no último, envia)
  form.addEventListener("keydown", (e) => {
    if (e.key !== "Enter" || e.target.tagName === "TEXTAREA" || e.target.tagName === "BUTTON") return;
    if (!bProximo.hidden) { e.preventDefault(); avancar(); }
  });

  // escolha única: avança sozinha depois de um instante
  form.addEventListener("change", (e) => {
    const c = e.target;
    if (c.name === "origem" && outro) {
      outro.classList.toggle("mostrar", c.matches("[data-outro]"));
      if (c.matches("[data-outro]")) { outro.focus(); return; }
    }
    if (c.name === "servicos") {
      const marcas = [...form.querySelectorAll('[name="servicos"]')];
      if (c.matches("[data-todos]") && c.checked) marcas.forEach((m) => { if (m !== c) m.checked = false; });
      else if (c.checked) marcas.forEach((m) => { if (m.matches("[data-todos]")) m.checked = false; });
    }
    if (c.matches("[data-avanca]")) setTimeout(() => { if (!bProximo.hidden) avancar(); }, 280);
  });

  form.addEventListener("submit", (e) => {
    const lista = visiveis();
    for (let i = 0; i < lista.length; i++) {
      const msg = validar(lista[i]);
      if (msg) { e.preventDefault(); mostrar(i); erro.textContent = msg; return; }
    }
    bEnviar.disabled = true;
    bEnviar.textContent = "Enviando…";
  });

  if (outro && form.querySelector("[data-outro]:checked")) outro.classList.add("mostrar");
  // voltou do servidor com erro: abre na primeira pergunta que falta
  if (form.hasAttribute("data-com-erro")) {
    const lista = visiveis();
    const i = lista.findIndex((p, n) => n > 0 && validar(p));
    mostrar(i > 0 ? i : 1);
  } else {
    mostrar(0);
  }
});
