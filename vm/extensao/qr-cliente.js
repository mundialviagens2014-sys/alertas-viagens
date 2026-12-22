/* MVO no computador virtual: QR Code na tela → link para o cliente.
   Sem câmera (sem-camera.js), os sites de reconhecimento facial mostram um QR Code para o cliente terminar no celular.
   O cliente não está diante do computador virtual, então aqui o QR é lido (jsqr.js) e aparece um quadro com o link e os
   botões "Enviar no WhatsApp" e "Copiar link". Só QR com link https (o QR do Pix, que não é link, é ignorado).
   Roda em todos os quadros: o QR costuma estar num iframe do serviço de biometria; o quadro de dentro manda o link para
   a página principal, que mostra o aviso. */
(function () {
  "use strict";
  if (window.__mvoQrCliente) return;
  window.__mvoQrCliente = true;
  const principal = window.top === window;
  const MARCA = "mvo-qr-cliente";

  function linkValido(t) {
    try { const u = new URL(String(t || "").trim()); return u.protocol === "https:" ? u.href : ""; } catch (e) { return ""; }
  }

  /* ---------- leitura ---------- */
  const tela = document.createElement("canvas");
  const ctx = tela.getContext("2d", { willReadFrequently: true });

  function lerPixels(fonte, w, h) {
    const lado = Math.min(480, Math.max(w, h));
    const k = lado / Math.max(w, h);
    // margem branca em volta: o QR da Unico vem colado na borda, e sem margem o jsQR não acha o QR
    const m = Math.round(lado * 0.1), lw = Math.max(1, Math.round(w * k)), lh = Math.max(1, Math.round(h * k));
    tela.width = lw + 2 * m; tela.height = lh + 2 * m;
    ctx.fillStyle = "#fff"; ctx.fillRect(0, 0, tela.width, tela.height);
    ctx.drawImage(fonte, m, m, lw, lh);
    const img = ctx.getImageData(0, 0, tela.width, tela.height);   // imagem de outro site: lança (fica de fora)
    const r = window.jsQR && window.jsQR(img.data, img.width, img.height, { inversionAttempts: "attemptBoth" });
    return r ? r.data : "";
  }

  function svgParaImagem(svg) {
    return new Promise((ok) => {
      const caixa = svg.getBoundingClientRect();
      const copia = svg.cloneNode(true);
      copia.setAttribute("xmlns", "http://www.w3.org/2000/svg");
      if (!copia.getAttribute("width")) copia.setAttribute("width", String(Math.round(caixa.width)));
      if (!copia.getAttribute("height")) copia.setAttribute("height", String(Math.round(caixa.height)));
      const url = URL.createObjectURL(new Blob([new XMLSerializer().serializeToString(copia)], { type: "image/svg+xml" }));
      const img = new Image();
      img.onload = () => { URL.revokeObjectURL(url); ok(img); };
      img.onerror = () => { URL.revokeObjectURL(url); ok(null); };
      img.src = url;
    });
  }

  function candidatos() {
    const lista = [];
    for (const el of document.querySelectorAll("canvas, img, svg")) {
      if (el === tela) continue;
      const c = el.getBoundingClientRect();
      if (c.width < 80 || c.height < 80 || c.width > 900) continue;
      const proporcao = c.width / c.height;
      if (proporcao < 0.8 || proporcao > 1.25) continue;
      if (c.bottom < 0 || c.right < 0 || c.top > innerHeight || c.left > innerWidth) continue;
      lista.push(el);
      if (lista.length >= 8) break;
    }
    return lista;
  }

  async function lerElemento(el) {
    try {
      if (el instanceof HTMLCanvasElement) return lerPixels(el, el.width, el.height);
      if (el instanceof HTMLImageElement) {
        if (!el.complete || !el.naturalWidth) return "";
        return lerPixels(el, el.naturalWidth, el.naturalHeight);
      }
      const img = await svgParaImagem(el);
      return img ? lerPixels(img, img.width || 300, img.height || 300) : "";
    } catch (e) {
      return "";
    }
  }

  let ultimo = "";
  async function procurar() {
    if (document.hidden || !window.jsQR) return;
    for (const el of candidatos()) {
      const link = linkValido(await lerElemento(el));
      if (!link) continue;
      if (link !== ultimo) { ultimo = link; avisar(link); }
      return;
    }
  }
  setInterval(procurar, 2000);
  setTimeout(procurar, 800);

  function avisar(link) {
    if (principal) mostrar(link);
    else { try { window.top.postMessage({ [MARCA]: link }, "*"); } catch (e) { /* segue */ } }
  }

  /* ---------- aviso (só na página principal) ---------- */
  if (!principal) return;
  window.addEventListener("message", (ev) => {
    const link = ev.data && typeof ev.data === "object" ? linkValido(ev.data[MARCA]) : "";
    if (link) mostrar(link);
  });

  let raiz = null, fechadoPara = "";
  function montar() {
    const host = document.createElement("div");
    host.style.cssText = "all:initial; position:fixed; z-index:2147483647; right:16px; bottom:16px;";
    document.documentElement.appendChild(host);
    raiz = host.attachShadow({ mode: "closed" });
    raiz.innerHTML = `<style>
      * { box-sizing: border-box; min-width: 0; font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
      .q { width: min(340px, calc(100vw - 32px)); background: #fff; color: #1f2933; border-radius: 12px; padding: 14px;
           box-shadow: 0 10px 30px rgba(0,0,0,.25); border-left: 5px solid #1a73e8; }
      .q[hidden] { display: none; }
      h2 { font-size: 15px; margin: 0 0 4px; }
      p { font-size: 13px; margin: 0 0 8px; line-height: 1.35; }
      code { display: block; font-size: 12px; background: #f1f3f4; padding: 6px 8px; border-radius: 6px;
             overflow-wrap: anywhere; max-height: 4.2em; overflow: hidden; margin-bottom: 10px; }
      .b { display: flex; gap: 8px; flex-wrap: wrap; }
      button { font-size: 13px; padding: 7px 12px; border-radius: 8px; border: 1px solid #c4c9cf; background: #fff;
               cursor: pointer; }
      button.p { background: #1f8f4e; border-color: #1f8f4e; color: #fff; }
      button.x { margin-left: auto; }
      .ok { font-size: 12px; color: #1f8f4e; margin-top: 6px; min-height: 1em; }
    </style>
    <div class="q" role="dialog" aria-label="QR Code para o cliente" hidden>
      <h2>QR Code para o cliente</h2>
      <p>Este QR Code é para o cliente (ex.: reconhecimento facial). Mande o link: ele abre no celular e termina por lá.</p>
      <code></code>
      <div class="b"><button class="p" data-a="zap">Enviar no WhatsApp</button><button data-a="copiar">Copiar link</button>
        <button class="x" data-a="fechar" aria-label="Fechar">Fechar</button></div>
      <div class="ok" role="status"></div>
    </div>`;
    raiz.addEventListener("click", (ev) => {
      const a = ev.target.closest && ev.target.closest("button") && ev.target.closest("button").dataset.a;
      const q = raiz.querySelector(".q"), link = q.dataset.link || "";
      if (a === "fechar") { q.hidden = true; fechadoPara = link; }
      else if (a === "copiar") copiar(link);
      else if (a === "zap") {
        const texto = "Para continuar, abra este link no seu celular e siga os passos (reconhecimento facial): " + link;
        window.open("https://api.whatsapp.com/send?text=" + encodeURIComponent(texto), "_blank", "noopener");
      }
    });
  }
  function copiar(link) {
    const ok = () => { raiz.querySelector(".ok").textContent = "Link copiado."; };
    if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(link).then(ok, () => copiarAntigo(link, ok));
    else copiarAntigo(link, ok);
  }
  function copiarAntigo(link, ok) {
    const t = document.createElement("textarea");
    t.value = link; t.style.cssText = "position:fixed; opacity:0;";
    document.body.appendChild(t); t.select();
    try { if (document.execCommand("copy")) ok(); } catch (e) { /* segue */ }
    t.remove();
  }
  function mostrar(link) {
    if (link === fechadoPara) return;
    if (!raiz) montar();
    const q = raiz.querySelector(".q");
    if (q.dataset.link === link && !q.hidden) return;
    q.dataset.link = link;
    raiz.querySelector("code").textContent = link;
    raiz.querySelector(".ok").textContent = "";
    q.hidden = false;
  }
})();
