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
  let avisado = "";   // a cidade desconhecida que a pessoa já viu o aviso e manteve

  // ---- conferência da cidade: o alerta de promoção casa pelo aeroporto, então o campo pede a cidade (não o país)
  let lugares = { cidades: {}, amplos: {}, qualquer: [] };
  try { lugares = JSON.parse(form.dataset.lugares || "{}"); } catch (e) { /* sem a lista, o servidor confere */ }
  const chave = (t) => t.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase().replace(/\./g, " ").trim().replace(/\s+/g, " ");
  const separar = (t) => t.split(/\s*(?:[,;\/|\n]|\be\b|\bou\b)\s*/i).map((p) => p.replace(/^[ .]+|[ .]+$/g, "")).filter(Boolean);
  function distancia(a, b) {   // quantas letras trocadas (erro de digitação)
    const linha = Array.from({ length: b.length + 1 }, (_, i) => i);
    for (let i = 1; i <= a.length; i++) {
      let anterior = linha[0];
      linha[0] = i;
      for (let k = 1; k <= b.length; k++) {
        const guardado = linha[k];
        linha[k] = Math.min(linha[k] + 1, linha[k - 1] + 1, anterior + (a[i - 1] === b[k - 1] ? 0 : 1));
        anterior = guardado;
      }
    }
    return linha[b.length];
  }
  function parecida(c) {
    if (c.length < 4) return "";
    let melhor = "", menor = c.length >= 6 ? 3 : 2;   // até 1 letra errada (2 a partir de 6 letras: "Lisbao")
    for (const [nome, exibicao] of Object.entries(lugares.cidades || {})) {
      if (Math.abs(nome.length - c.length) >= menor) continue;
      const d = distancia(c, nome);
      if (d < menor) { menor = d; melhor = exibicao; }
    }
    return melhor;
  }
  // { erro: "…" } país, estado ou região: não passa. { aviso: "…", chave } cidade que não conhecemos: passa na 2ª vez.
  function conferirCidades(campo) {
    for (const parte of separar(campo.value)) {
      const c = chave(parte);
      if (!c || (lugares.qualquer || []).includes(c) || (lugares.cidades || {})[c]) continue;
      if ((lugares.amplos || {})[c]) return { erro: lugares.amplos[c] };
      const sugestao = parecida(c);
      return { chave: chave(campo.value), aviso: sugestao
        ? `Não achamos “${parte}”. Você quis dizer ${sugestao}? Corrija, ou toque em Próxima de novo para manter.`
        : `Não achamos “${parte}” entre as cidades com aeroporto. Confira o nome ou escreva a cidade com aeroporto mais próxima. Se estiver certo, toque em Próxima de novo.` };
    }
    return {};
  }

  // passo condicional (data-se="campo=valor"): só aparece se a resposta bater
  const ativo = (p) => {
    const se = p.dataset.se;
    if (!se) return true;
    const [campo, valor] = se.split("=");
    const marcado = form.querySelector(`[name="${campo}"]:checked`);
    return !!marcado && marcado.value === valor;
  };
  const visiveis = () => todos.filter(ativo);

  // comAvisos: também devolve o aviso da cidade desconhecida (só ao avançar; no envio e na volta do servidor, não)
  function validar(p, comAvisos) {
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
    for (const campo of p.querySelectorAll("[data-cidades]")) {
      if (campo === outro && !marcadoOutro) continue;   // "Outra cidade" só vale quando marcada
      const r = conferirCidades(campo);
      if (r.erro) { campo.classList.add("invalido"); campo.focus(); return r.erro; }
      if (r.aviso && comAvisos && avisado !== r.chave) { avisado = r.chave; campo.classList.add("invalido"); campo.focus(); return r.aviso; }
    }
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
    const msg = validar(p, true);
    if (msg) { erro.textContent = msg; return; }
    mostrar(atual + 1);
  }

  bProximo.addEventListener("click", avancar);
  // corrigiu o campo: o erro some (volta se continuar errado ao avançar)
  form.addEventListener("input", (e) => {
    if (e.target.matches(".cad-campo.invalido")) { e.target.classList.remove("invalido"); erro.textContent = ""; }
  });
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
