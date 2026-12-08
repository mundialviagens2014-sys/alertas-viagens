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
