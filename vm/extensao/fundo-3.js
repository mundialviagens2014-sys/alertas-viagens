// ATENÇÃO: este arquivo muda de nome a cada versão que mexe nele (fundo-2.js, fundo-3.js…): o Chrome guarda o
// service worker antigo no perfil e, com o mesmo nome, continua rodando a versão velha (17/12: "Receiving end does
// not exist" no menu Contas). Troque também no manifest.json e nos dois instalar.sh.
// Enviar reserva ao MVO: no computador virtual, quem está com a reserva aberta no site da companhia clica no botão
// da extensão. O texto da página vai para o MVO, que lê com a IA e deixa o bilhete pronto em Bilhetes.
// Não clica em nada no site e não passa por captcha: só lê a página que a pessoa abriu.
// config.json é gravado pelo porteiro da máquina quando ele liga (endereço do MVO e a chave desta máquina): é lido a
// cada clique, porque o navegador pode ter ligado antes do porteiro.
async function configuracao() {
  try {
    const resposta = await fetch(chrome.runtime.getURL("config.json"), { cache: "no-store" });
    return resposta.ok ? await resposta.json() : {};
  } catch (erro) {
    return {};
  }
}

function aviso(tabId, texto, ok) {
  return chrome.scripting.executeScript({
    target: { tabId },
    args: [texto, ok],
    func: (texto, ok) => {
      const antigo = document.getElementById("mvo-aviso");
      if (antigo) antigo.remove();
      const caixa = document.createElement("div");
      caixa.id = "mvo-aviso";
      caixa.textContent = texto;
      Object.assign(caixa.style, {
        position: "fixed", top: "16px", right: "16px", zIndex: 2147483647, maxWidth: "380px",
        padding: "14px 18px", borderRadius: "14px", font: "600 15px/1.4 system-ui, sans-serif", color: "#fff",
        background: ok === true ? "#0f6b38" : ok === false ? "#b3261e" : "#1b468f",
        boxShadow: "0 12px 30px -10px rgba(0,0,0,.5)",
      });
      document.body.appendChild(caixa);
      if (ok !== null) setTimeout(() => caixa.remove(), ok ? 9000 : 15000);
    },
  }).catch(() => {});
}

chrome.action.onClicked.addListener(async (aba) => {
  const cfg = await configuracao();
  if (!cfg.url || !cfg.chave) {
    await aviso(aba.id, "Extensão sem configuração: reinstale o computador virtual pelo MVO.", false);
    return;
  }
  await aviso(aba.id, "Enviando a reserva ao MVO…", null);
  let pagina;
  try {
    const [resultado] = await chrome.scripting.executeScript({
      target: { tabId: aba.id },
      func: () => ({ texto: document.body.innerText, titulo: document.title, url: location.href }),
    });
    pagina = resultado.result;
  } catch (erro) {
    await aviso(aba.id, "Não consegui ler esta página. Abra a reserva no site da companhia e tente de novo.", false);
    return;
  }
  try {
    const resposta = await fetch(cfg.url + "/api/computador/reserva", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Mvo-Chave": cfg.chave },
      body: JSON.stringify({ texto: (pagina.texto || "").slice(0, 60000), titulo: pagina.titulo, url: pagina.url }),
    });
    const dados = await resposta.json().catch(() => ({}));
    if (resposta.ok && dados.ok) {
      await aviso(aba.id, `Bilhete ${dados.localizador} (${dados.companhia}) pronto no MVO, em Bilhetes.`, true);
    } else {
      await aviso(aba.id, dados.erro || `O MVO não aceitou (${resposta.status}).`, false);
    }
  } catch (erro) {
    await aviso(aba.id, "Não consegui falar com o MVO. Confira a internet e tente de novo.", false);
  }
});

// ---------------------------------------------------------------- menu "Contas" (contas.js, nos sites dos programas)
// O contas.js roda na página da companhia e pede aqui o que precisa do MVO e dos cookies: a página não alcança o MVO
// (outro endereço) nem os cookies protegidos (HttpOnly) do próprio site.

async function mvo(cfg, caminho, opcoes = {}) {
  // o MVO (Render) pode estar acordando: espera até `tempo` antes de desistir
  const parar = new AbortController(), relogio = setTimeout(() => parar.abort(), opcoes.tempo || 30000);
  let resposta;
  try {
    resposta = await fetch(cfg.url + caminho, {
      method: opcoes.method || "GET", body: opcoes.body, signal: parar.signal,
      headers: { "Content-Type": "application/json", "X-Mvo-Chave": cfg.chave },
    });
  } catch (erro) {
    throw new Error(erro.name === "AbortError" ? "O MVO demorou demais para responder. Tente de novo."
                                              : "Não consegui falar com o MVO. Confira a internet.");
  } finally {
    clearTimeout(relogio);
  }
  const dados = await resposta.json().catch(() => ({}));
  if (!resposta.ok) throw new Error(dados.erro || `O MVO respondeu ${resposta.status}.`);
  return dados;
}

// todos os cookies dos domínios do programa (ex.: smiles.com.br e voegol.com.br)
async function cookiesDe(dominios) {
  const vistos = new Map();
  for (const dominio of dominios) {
    for (const c of await chrome.cookies.getAll({ domain: dominio })) {
      vistos.set(`${c.domain}|${c.path}|${c.name}|${c.storeId}`, c);
    }
  }
  return [...vistos.values()];
}

function urlDoCookie(c) {
  return `${c.secure ? "https" : "http"}://${c.domain.replace(/^\./, "")}${c.path || "/"}`;
}

async function trocarCookies(dominios, novos) {
  for (const c of await cookiesDe(dominios)) {
    await chrome.cookies.remove({ url: urlDoCookie(c), name: c.name, storeId: c.storeId }).catch(() => {});
  }
  let postos = 0;
  for (const c of novos) {
    const cookie = { url: urlDoCookie(c), name: c.name, value: c.value, path: c.path || "/", secure: !!c.secure,
                     httpOnly: !!c.httpOnly };
    if (!c.hostOnly) cookie.domain = c.domain;
    if (c.sameSite && c.sameSite !== "unspecified") cookie.sameSite = c.sameSite;
    if (!c.session && c.expirationDate) cookie.expirationDate = c.expirationDate;
    if (await chrome.cookies.set(cookie).catch(() => null)) postos += 1;
  }
  return postos;
}

chrome.runtime.onMessage.addListener((pedido, remetente, responder) => {
  (async () => {
    const cfg = await configuracao();
    if (!cfg.url || !cfg.chave) throw new Error("Extensão sem configuração: reinstale o computador virtual pelo MVO.");
    const site = new URL(remetente.url || remetente.tab.url).hostname;
    if (pedido.tipo === "contas") {
      // a última lista deste site fica na memória do navegador (some ao fechar): abre na hora e a nova vem depois
      const chave = "contas:" + site;
      if (pedido.guardada) return (await chrome.storage.session.get(chave))[chave] || null;
      const dados = await mvo(cfg, `/api/computador/contas?site=${encodeURIComponent(site)}`, { tempo: 90000 });
      await chrome.storage.session.set({ [chave]: dados }).catch(() => {});
      return dados;
    }
    if (pedido.tipo === "entrar") {  // a sessão salva da conta: troca os cookies do site pelos dela
      const sessao = await mvo(cfg, `/api/computador/contas/${pedido.id}/sessao?site=${encodeURIComponent(site)}`);
      const postos = await trocarCookies(pedido.dominios, sessao.cookies || []);
      return { postos, local: sessao.local || {}, dias: sessao.dias };
    }
    if (pedido.tipo === "salvar") {  // quem entrou salva o acesso para os outros (e o prazo começa)
      const cookies = (await cookiesDe(pedido.dominios)).map(c => ({
        name: c.name, value: c.value, domain: c.domain, path: c.path, secure: c.secure, httpOnly: c.httpOnly,
        hostOnly: c.hostOnly, session: c.session, sameSite: c.sameSite, expirationDate: c.expirationDate }));
      return mvo(cfg, `/api/computador/contas/${pedido.id}/sessao`, {
        method: "POST", body: JSON.stringify({ site, cookies, local: pedido.local || {} }) });
    }
    throw new Error("Pedido desconhecido.");
  })().then(dados => responder({ ok: true, dados }), erro => responder({ ok: false, erro: String(erro.message || erro) }));
  return true;  // responde depois (assíncrono)
});

// o navegador ligou: acorda o MVO (no Render ele dorme sem uso) para o menu Contas abrir rápido
async function acordarMvo() {
  const cfg = await configuracao();
  if (cfg.url) fetch(cfg.url + "/api/computador/contas?site=acordar", { headers: { "X-Mvo-Chave": cfg.chave || "" } })
    .catch(() => {});
}
chrome.runtime.onStartup.addListener(acordarMvo);
chrome.runtime.onInstalled.addListener(acordarMvo);
