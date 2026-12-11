/* Site da agência: ajudas comuns às telas (imagens reduzidas no navegador, como no painel do site, e envio em JSON). */
window.siteAdmin = (() => {
  const reduzir = (arquivo, max = 1100, q = 0.72) => new Promise((ok, falha) => {
    const img = new Image(), url = URL.createObjectURL(arquivo);
    img.onload = () => {
      const k = Math.min(1, max / Math.max(img.width, img.height)), c = document.createElement("canvas");
      c.width = Math.round(img.width * k); c.height = Math.round(img.height * k);
      const g = c.getContext("2d"); g.fillStyle = "#fff"; g.fillRect(0, 0, c.width, c.height); g.drawImage(img, 0, 0, c.width, c.height);
      URL.revokeObjectURL(url); ok(c.toDataURL("image/jpeg", q));
    };
    img.onerror = () => { URL.revokeObjectURL(url); falha(new Error("imagem")); };
    img.src = url;
  });
  async function enviar(url, dados) {
    const r = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(dados), credentials: "same-origin" });
    let j = {}; try { j = await r.json(); } catch {}
    if (!r.ok || j.ok === false) throw new Error(j.erro || `O MVO respondeu ${r.status}.`);
    return j;
  }
  function aviso(el, texto, tipo = "") { el.textContent = texto; el.className = "site-msg" + (texto ? " aviso " + tipo : ""); }
  async function copiar(texto) { try { await navigator.clipboard.writeText(texto); return true; } catch { return false; } }
  return { reduzir, enviar, aviso, copiar };
})();
