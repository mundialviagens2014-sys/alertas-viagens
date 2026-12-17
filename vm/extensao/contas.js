// Menu "Contas" do MVO nos sites dos programas (Smiles, LATAM, Azul…), dentro do navegador do computador virtual.
// Mostra as contas do programa que têm login e senha no MVO, com busca e filtro, na ordem de quem tem menos dias de
// acesso. "Entrar": com acesso salvo, o navegador entra com a sessão de quem entrou antes (sem o código); sem acesso
// salvo, preenche o login e a senha e, depois de entrar, a pessoa clica em "Salvar acesso" (o prazo de 20 dias começa
// e os outros passam a entrar sem o código). Quem fala com o MVO e mexe nos cookies é o fundo-N.js (service worker).
(() => {
  if (window.top !== window || document.getElementById("mvo-contas")) return;

  const pedir = (pedido) => new Promise((ok, falha) => {
    chrome.runtime.sendMessage(pedido, (r) => {
      if (chrome.runtime.lastError) {
        const msg = chrome.runtime.lastError.message || "";
        return falha(new Error(/Receiving end|establish connection/i.test(msg)
          ? "A extensão do MVO está desatualizada neste navegador. Peça para reiniciar o computador virtual (Configurações → Computador virtual → Reiniciar)."
          : msg));
      }
      return r && r.ok ? ok(r.dados) : falha(new Error((r && r.erro) || "Sem resposta da extensão."));
    });
  });

  const host = document.createElement("div");
  host.id = "mvo-contas";
  Object.assign(host.style, { position: "fixed", zIndex: 2147483646, left: "0", top: "0", width: "0", height: "0" });
  const raiz = host.attachShadow({ mode: "closed" });
  raiz.innerHTML = `
  <style>
    :host { all: initial; }
    * { box-sizing: border-box; min-width: 0; font-family: system-ui, -apple-system, "Segoe UI", sans-serif; }
    .botao { position: fixed; left: 16px; bottom: 16px; display: flex; align-items: center; gap: 8px; padding: 11px 16px;
      border: 0; border-radius: 999px; background: #0b1f4b; color: #fff; font: 700 14px/1 inherit; cursor: pointer;
      box-shadow: 0 10px 28px -8px rgba(0,0,0,.55); }
    .botao:hover { background: #1b468f; }
    .botao b { min-width: 22px; padding: 3px 7px; border-radius: 999px; background: #ff914d; color: #0b1f4b; font-size: 12px; text-align: center; }
    .painel { position: fixed; top: 0; right: 0; bottom: 0; width: min(420px, 100vw); max-width: 100vw; overflow: hidden; display: flex; flex-direction: column;
      background: #f2f5f9; color: #13234a; box-shadow: -18px 0 40px -18px rgba(0,0,0,.5); transform: translateX(105%);
      transition: transform .22s cubic-bezier(.23,1,.32,1); }
    .painel.aberto { transform: none; }
    .topo { padding: 16px 16px 12px; background: #0b1f4b; color: #fff; }
    .topo h2 { margin: 0; font-size: 17px; display: flex; justify-content: space-between; align-items: center; gap: 8px; }
    .topo p { margin: 4px 0 0; font-size: 12.5px; color: #c2d2ea; overflow-wrap: anywhere; }
    .fechar { flex: none; border: 0; background: transparent; color: #fff; font-size: 22px; cursor: pointer; line-height: 1; padding: 2px 6px; }
    .atual { margin: 12px 12px 0; padding: 12px; border-radius: 12px; background: #fff; border: 1px solid #e0e6ef; font-size: 13px; overflow-wrap: anywhere; }
    .atual strong { display: block; font-size: 14px; color: #0b1f4b; }
    .atual .acoes { margin-top: 8px; display: flex; gap: 8px; flex-wrap: wrap; }
    .busca { padding: 12px 12px 0; display: grid; gap: 8px; }
    .busca input { width: 100%; padding: 10px 12px; border: 1px solid #c6d1e0; border-radius: 10px; font-size: 14px; background: #fff; color: #13234a; }
    .busca input:focus { outline: 2px solid #1b468f; outline-offset: 1px; }
    .filtros { display: flex; gap: 6px; flex-wrap: wrap; }
    .filtros button { padding: 6px 10px; border: 1px solid #c6d1e0; border-radius: 999px; background: #fff; color: #13234a; font-size: 12.5px; cursor: pointer; }
    .filtros button[aria-pressed="true"] { background: #1b468f; border-color: #1b468f; color: #fff; }
    .lista { flex: 1; overflow-y: auto; overflow-x: hidden; padding: 10px 12px 16px; display: grid; grid-template-columns: minmax(0, 1fr); gap: 8px; align-content: start; }
    .conta { padding: 12px; border-radius: 12px; background: #fff; border: 1px solid #e0e6ef; display: grid; grid-template-columns: minmax(0, 1fr); gap: 6px; }
    .conta.em-uso { border-color: #1b468f; box-shadow: inset 3px 0 0 #ff914d; }
    .linha { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
    .nome { flex: 1; font-weight: 700; font-size: 14px; color: #0b1f4b; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .dias { flex: none; padding: 3px 8px; border-radius: 999px; font-size: 12px; font-weight: 700; }
    .dias.ok { background: #dff3e7; color: #0f6b38; } .dias.pouco { background: #fff4d6; color: #9a6700; }
    .dias.fim { background: #fde7e4; color: #b42318; } .dias.nunca { background: #e8edf5; color: #5a6782; }
    .campo { display: grid; grid-template-columns: 52px minmax(0, 1fr) auto; align-items: center; gap: 6px; font-size: 13px; }
    .campo span:first-child { color: #5a6782; font-size: 11.5px; text-transform: uppercase; letter-spacing: .04em; }
    .campo code { display: block; font: 13px/1.3 ui-monospace, Menlo, Consolas, monospace; overflow-wrap: anywhere; }
    .campo > span:last-child { display: flex; gap: 4px; }
    .mini { flex: none; white-space: nowrap; padding: 4px 9px; border: 1px solid #c6d1e0; border-radius: 8px; background: #fff; color: #13234a; font-size: 12px; cursor: pointer; }
    .mini:hover { border-color: #1b468f; }
    .entrar, .salvar { max-width: 100%; white-space: normal; text-align: center; padding: 9px 12px; border: 0; border-radius: 10px; background: #1b468f; color: #fff; font-weight: 700; font-size: 13px; cursor: pointer; }
    .salvar { background: #ff914d; color: #0b1f4b; }
    .entrar:disabled, .salvar:disabled { opacity: .6; cursor: default; }
    .info { font-size: 12px; color: #5a6782; overflow-wrap: anywhere; }
    .aviso { overflow-wrap: anywhere; margin: 10px 12px 0; padding: 10px 12px; border-radius: 10px; font-size: 13px; background: #e4ecf8; color: #12326a; }
    .aviso.erro { background: #fde7e4; color: #b42318; } .aviso.bom { background: #dff3e7; color: #0f6b38; }
    .vazio { overflow-wrap: anywhere; padding: 20px 8px; text-align: center; color: #5a6782; font-size: 13px; }
    .rapido { position: fixed; left: 16px; bottom: 70px; max-width: min(360px, calc(100vw - 32px)); padding: 10px 14px;
      border-radius: 12px; background: #0f6b38; color: #fff; font-size: 13px; box-shadow: 0 10px 28px -8px rgba(0,0,0,.5); }
    .rapido[hidden] { display: none; }
    @media (max-width: 360px) { .campo { grid-template-columns: minmax(0, 1fr) auto; } .campo span:first-child { grid-column: 1 / -1; } .botao { left: 8px; bottom: 8px; padding: 9px 12px; } }
    @media (prefers-reduced-motion: reduce) { .painel { transition: none; } }
  </style>
  <div class="rapido" role="status" hidden></div>
  <button class="botao" type="button" hidden>Contas MVO <b>…</b></button>
  <section class="painel" aria-label="Contas do MVO" role="dialog">
    <div class="topo"><h2><span data-titulo>Contas</span><button class="fechar" type="button" aria-label="Fechar">×</button></h2>
      <p data-sub>Login e senha das contas no MVO.</p></div>
    <div class="aviso" data-aviso hidden></div>
    <div class="atual" data-atual hidden></div>
    <div class="busca">
      <input type="search" placeholder="Buscar por titular, login, e-mail ou número" aria-label="Buscar conta">
      <div class="filtros" role="group" aria-label="Filtrar">
        <button type="button" data-filtro="todas" aria-pressed="true">Todas</button>
        <button type="button" data-filtro="acesso" aria-pressed="false">Com acesso</button>
        <button type="button" data-filtro="expiradas" aria-pressed="false">Expiradas</button>
        <button type="button" data-filtro="nunca" aria-pressed="false">Nunca acessadas</button>
      </div>
    </div>
    <div class="lista" role="list"></div>
  </section>`;
  (document.body || document.documentElement).appendChild(host);

  const $ = (s) => raiz.querySelector(s);
  const botao = $(".botao"), painel = $(".painel"), lista = $(".lista"), busca = $("input[type=search]");
  const avisoEl = $("[data-aviso]"), atualEl = $("[data-atual]");
  let dados = null, filtro = "todas", atual = null;

  const aviso = (texto, tipo = "") => {
    avisoEl.textContent = texto || "";
    avisoEl.className = "aviso " + tipo;
    avisoEl.hidden = !texto;
  };
  const chaveAtual = () => "mvo-atual:" + (dados && dados.programa);
  // conta que está entrando (login e senha digitados): quando o site mostrar que entrou, o acesso é salvo sozinho
  const chavePendente = () => "mvo-pendente:" + (dados && dados.programa);
  const PENDENTE_MS = 30 * 60 * 1000;
  const textoDias = (d) => (d === null || d === undefined) ? ["nunca acessada", "nunca"]
    : d <= 0 ? ["expirou", "fim"] : [d === 1 ? "1 dia" : d + " dias", d <= 3 ? "pouco" : "ok"];

  const copiar = async (texto, rotulo) => {
    try { await navigator.clipboard.writeText(texto); }
    catch (e) {
      const t = document.createElement("textarea"); t.value = texto; document.body.appendChild(t); t.select();
      document.execCommand("copy"); t.remove();
    }
    aviso(rotulo + " copiado.", "bom");
  };

  // preenche login e senha nos campos visíveis do site (o site pode pedir em duas etapas: o que achar, preenche)
  const visivel = (el) => el && el.offsetParent !== null && !el.disabled && !el.readOnly;
  const preencher = (campo, valor) => {
    if (!campo || !valor) return false;
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
    campo.focus(); setter.call(campo, valor);
    campo.dispatchEvent(new Event("input", { bubbles: true })); campo.dispatchEvent(new Event("change", { bubbles: true }));
    return true;
  };
  const preencherLogin = (conta) => {
    const entradas = [...document.querySelectorAll("input")].filter(visivel);
    const senha = entradas.find(e => e.type === "password");
    const login = entradas.find(e => e.type === "email" || /user|login|email|cpf|documento|fidelidade|smiles|cliente/i
      .test(`${e.name} ${e.id} ${e.autocomplete} ${e.placeholder}`)) || entradas.find(e => e.type === "text" || e.type === "tel");
    const a = preencher(login, conta.login), b = preencher(senha, conta.senha);
    return a || b;
  };

  const desenharAtual = () => {
    const conta = atual && dados && dados.contas.find(c => c.id === atual.id);
    atualEl.hidden = !conta;
    if (!conta) return;
    const [dias] = textoDias(conta.dias);
    atualEl.innerHTML = "";
    const titulo = document.createElement("strong");
    titulo.textContent = "Conta em uso: " + conta.titular;
    const texto = document.createElement("div");
    texto.className = "info";
    texto.textContent = conta.dias > 0 ? `Você tem ${dias} de acesso (acesso salvo em ${conta.acesso_em}).`
      : "Depois de entrar no site com esta conta, o acesso é salvo sozinho (ou clique em Salvar acesso): os outros "
        + `entram sem o código e o prazo de ${dados.dias_acesso} dias começa.`;
    const acoes = document.createElement("div");
    acoes.className = "acoes";
    const salvar = document.createElement("button");
    salvar.className = "salvar"; salvar.type = "button"; salvar.textContent = "Salvar acesso (já entrei)";
    salvar.addEventListener("click", () => salvarAcesso(conta, salvar));
    acoes.appendChild(salvar);
    atualEl.append(titulo, texto, acoes);
  };

  const passaFiltro = (c) => filtro === "todas" || (filtro === "acesso" && c.dias > 0)
    || (filtro === "expiradas" && c.dias !== null && c.dias <= 0) || (filtro === "nunca" && c.dias === null);

  const desenhar = () => {
    lista.innerHTML = "";
    if (!dados) return;
    const termo = busca.value.trim().toLowerCase();
    const contas = dados.contas.filter(passaFiltro).filter(c => !termo
      || [c.titular, c.login, c.email, c.numero].some(v => (v || "").toLowerCase().includes(termo)));
    if (!contas.length) {
      const v = document.createElement("div"); v.className = "vazio";
      v.textContent = dados.contas.length ? "Nenhuma conta com esse filtro." : "Nenhuma conta deste programa tem login e senha no MVO.";
      lista.appendChild(v);
    }
    for (const c of contas) {
      const item = document.createElement("div");
      item.className = "conta" + (atual && atual.id === c.id ? " em-uso" : "");
      item.setAttribute("role", "listitem");
      const [dias, cor] = textoDias(c.dias);
      const cab = document.createElement("div"); cab.className = "linha";
      const nome = document.createElement("span"); nome.className = "nome"; nome.textContent = c.titular || "(sem titular)";
      const selo = document.createElement("span"); selo.className = "dias " + cor;
      selo.textContent = c.dias > 0 ? `${dias} de acesso` : dias;
      cab.append(nome, selo);
      item.appendChild(cab);
      const campo = (rotulo, valor, secreto) => {
        if (!valor) return;
        const l = document.createElement("div"); l.className = "campo";
        const r = document.createElement("span"); r.textContent = rotulo;
        const v = document.createElement("code"); v.textContent = secreto ? "••••••••" : valor;
        const acoes = document.createElement("span");
        if (secreto) {
          const ver = document.createElement("button"); ver.className = "mini"; ver.type = "button"; ver.textContent = "ver";
          ver.addEventListener("click", () => { const mostrando = v.textContent === valor;
            v.textContent = mostrando ? "••••••••" : valor; ver.textContent = mostrando ? "ver" : "esconder"; });
          acoes.appendChild(ver);
        }
        const cp = document.createElement("button"); cp.className = "mini"; cp.type = "button"; cp.textContent = "copiar";
        cp.addEventListener("click", () => copiar(valor, rotulo));
        acoes.appendChild(cp);
        l.append(r, v, acoes);
        item.appendChild(l);
      };
      campo("Login", c.login, false);
      campo("Senha", c.senha, true);
      if (c.numero || c.email) {
        const info = document.createElement("div"); info.className = "info";
        info.textContent = [c.numero && "Nº " + c.numero, c.email].filter(Boolean).join(" · ");
        item.appendChild(info);
      }
      const entrar = document.createElement("button");
      entrar.className = "entrar"; entrar.type = "button";
      entrar.textContent = c.tem_sessao && c.dias > 0 ? "Entrar (sem código)" : "Entrar com login e senha";
      entrar.addEventListener("click", () => entrarNaConta(c, entrar));
      item.appendChild(entrar);
      lista.appendChild(item);
    }
  };

  const guardarAtual = async (conta) => {
    atual = { id: conta.id, titular: conta.titular };
    await chrome.storage.local.set({ [chaveAtual()]: atual });
  };
  const marcarPendente = async (conta) => {
    await guardarAtual(conta);
    await chrome.storage.local.set({ [chavePendente()]: { id: conta.id, desde: Date.now() } });
    vigiarEntrada();
  };

  // quem digita o login de uma conta do MVO (com ou sem o menu) e manda entrar: a conta fica pendente
  const normal = (v) => String(v || "").toLowerCase().replace(/[^a-z0-9@]/g, "");
  const digitos = (v) => String(v || "").replace(/\D/g, "");
  const contaDoLogin = (valor) => {
    const n = normal(valor), d = digitos(valor);
    if (!dados || n.length < 4) return null;
    return dados.contas.find(c => [c.login, c.email, c.numero].some(x => x && (normal(x) === n
      || (d.length >= 6 && digitos(x) === d && !/[a-z]/i.test(String(valor)))))) || null;
  };
  const conferirLoginDigitado = () => {
    if (!dados || !document.querySelector('input[type="password"]')) return;
    for (const e of document.querySelectorAll("input")) {
      if (e.type === "password" || e.type === "hidden" || !e.value) continue;
      const conta = contaDoLogin(e.value);
      if (conta) { marcarPendente(conta).then(() => { desenharAtual(); desenhar(); }); return; }
    }
  };
  document.addEventListener("submit", conferirLoginDigitado, true);
  document.addEventListener("click", (e) => { if (e.target.closest && e.target.closest("button, [role=button], input[type=submit], a"))
    conferirLoginDigitado(); }, true);
  document.addEventListener("keydown", (e) => { if (e.key === "Enter") conferirLoginDigitado(); }, true);

  // parece que entrou: sem campo de senha na tela e com "Sair", "Olá, …", "Meus pontos"…
  const pareceLogado = () => {
    if ([...document.querySelectorAll('input[type="password"]')].some(visivel)) return false;
    const texto = (document.body && document.body.innerText || "").slice(0, 200000);
    return /\b(sair|logout|log out|sign out|cerrar sesi[oó]n|terminar sess[aã]o|encerrar sess[aã]o)\b/i.test(texto)
      || /\bol[áa],?\s+\p{Lu}/u.test(texto) || /\b(meus pontos|minhas milhas|meu saldo|saldo de (pontos|milhas))\b/i.test(texto);
  };
  let vigia = null;
  async function vigiarEntrada() {
    if (vigia || !dados) return;
    const conferir = async () => {
      const pendente = (await chrome.storage.local.get(chavePendente()))[chavePendente()];
      if (!pendente || Date.now() - pendente.desde > PENDENTE_MS) {
        clearInterval(vigia); vigia = null;
        if (pendente) await chrome.storage.local.remove(chavePendente());
        return;
      }
      if (Date.now() - pendente.desde < 4000 || !pareceLogado()) return;
      const conta = dados.contas.find(c => c.id === pendente.id);
      clearInterval(vigia); vigia = null;
      await chrome.storage.local.remove(chavePendente());
      if (conta) await salvarAcesso(conta, null, true);
    };
    vigia = setInterval(conferir, 3000);
    conferir();
  }

  async function entrarNaConta(conta, el) {
    el.disabled = true;
    try {
      if (conta.tem_sessao && conta.dias > 0) {
        aviso("Entrando com o acesso salvo…");
        const r = await pedir({ tipo: "entrar", id: conta.id, dominios: dados.dominios });
        const local = r.local || {};
        if (local.origem === location.origin && local.itens && typeof local.itens === "object") {
          try { localStorage.clear(); Object.entries(local.itens).forEach(([k, v]) => localStorage.setItem(k, v)); } catch (e) { /* sem localStorage */ }
        }
        await guardarAtual(conta);
        aviso(`Pronto: ${conta.titular}. Recarregando o site…`, "bom");
        setTimeout(() => location.reload(), 600);
        return;
      }
      await marcarPendente(conta);
      const preencheu = preencherLogin(conta);
      if (!preencheu) await copiar(conta.login || conta.senha, conta.login ? "Login" : "Senha");
      aviso((preencheu ? "Login e senha preenchidos." : "Abra a tela de login do site: o login foi copiado.")
        + " Depois de entrar (e digitar o código, se pedir), o acesso é salvo sozinho para os outros.");
      desenharAtual(); desenhar();
    } catch (erro) {
      aviso(erro.message, "erro");
    } finally {
      el.disabled = false;
    }
  }

  async function salvarAcesso(conta, el, automatico) {
    if (el) el.disabled = true;
    try {
      const itens = {};
      try {
        for (let i = 0; i < localStorage.length; i++) {
          const k = localStorage.key(i), v = localStorage.getItem(k);
          if (v && v.length <= 50000) itens[k] = v;
        }
      } catch (e) { /* sem localStorage */ }
      const r = await pedir({ tipo: "salvar", id: conta.id, dominios: dados.dominios,
                              local: { origem: location.origin, itens } });
      aviso(`Acesso salvo${automatico ? " sozinho" : ""}: ${conta.titular}. Você tem ${r.dias} dias de acesso; `
        + "os outros entram sem o código.", "bom");
      if (automatico) mostrarAvisoRapido(`MVO: acesso de ${conta.titular} salvo para todos (${r.dias} dias).`);
      await carregar();
    } catch (erro) {
      aviso((automatico ? "Não consegui salvar o acesso sozinho: " : "") + erro.message
        + (automatico ? " Clique em Salvar acesso." : ""), "erro");
      if (automatico) painel.classList.add("aberto");
    } finally {
      if (el) el.disabled = false;
    }
  }

  // carregando: o botão aparece na hora (o MVO pode levar uns segundos, ou acordar no Render)
  const carregando = (sim) => {
    if (sim && !dados) {
      botao.hidden = false;
      botao.querySelector("b").textContent = "…";
      lista.innerHTML = '<div class="vazio">Carregando as contas do MVO…</div>';
    }
    $("[data-sub]").textContent = sim ? (dados ? "Atualizando a lista…" : "Carregando as contas do MVO…") : $("[data-sub]").textContent;
  };

  async function mostrar(novos) {
    if (!novos || !novos.programa) return false;
    dados = novos;
    $("[data-titulo]").textContent = "Contas " + dados.programa;
    $("[data-sub]").textContent = `${dados.contas.length} contas com login e senha no MVO · quem tem menos dias primeiro`;
    botao.querySelector("b").textContent = String(dados.contas.length);
    botao.hidden = false;
    atual = (await chrome.storage.local.get(chaveAtual()))[chaveAtual()] || null;
    desenharAtual();
    desenhar();
    vigiarEntrada();
    return true;
  }

  async function carregar() {
    carregando(true);
    const guardada = await pedir({ tipo: "contas", guardada: true }).catch(() => null);
    if (guardada) await mostrar(guardada);  // a última lista, na hora
    try {
      const nova = await pedir({ tipo: "contas" });
      if (!(await mostrar(nova)) && !dados) botao.hidden = true;  // site sem programa no MVO
    } catch (erro) {
      if (dados) {  // ficou a lista guardada: avisa sem atrapalhar
        $("[data-sub]").textContent = `${dados.contas.length} contas (lista guardada: ${erro.message})`;
        return;
      }
      botao.hidden = false;
      botao.querySelector("b").textContent = "!";
      lista.innerHTML = "";
      $("[data-sub]").textContent = "Não carregou.";
      aviso(erro.message + " ", "erro");
      const deNovo = document.createElement("button");
      deNovo.className = "mini"; deNovo.type = "button"; deNovo.textContent = "Tentar de novo";
      deNovo.addEventListener("click", () => { aviso(""); carregar(); });
      avisoEl.appendChild(deNovo);
    }
  }

  const mostrarAvisoRapido = (texto) => {
    const t = raiz.querySelector(".rapido");
    t.textContent = texto; t.hidden = false;
    clearTimeout(t._fim); t._fim = setTimeout(() => { t.hidden = true; }, 6000);
  };

  botao.addEventListener("click", () => { painel.classList.toggle("aberto"); if (painel.classList.contains("aberto")) busca.focus(); });
  $(".fechar").addEventListener("click", () => painel.classList.remove("aberto"));
  busca.addEventListener("input", desenhar);
  raiz.querySelectorAll("[data-filtro]").forEach(b => b.addEventListener("click", () => {
    filtro = b.dataset.filtro;
    raiz.querySelectorAll("[data-filtro]").forEach(x => x.setAttribute("aria-pressed", String(x === b)));
    desenhar();
  }));
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") painel.classList.remove("aberto"); });
  carregar();
})();
