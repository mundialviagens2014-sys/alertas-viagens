/* MVO no computador virtual: o navegador "não tem câmera".
   Os sites com reconhecimento facial (Smiles e outros) olham se há câmera: com câmera pedem o rosto ali mesmo, o que não
   serve, porque o rosto é o do cliente e ele não está diante do computador virtual; sem câmera mostram um QR Code para o
   cliente fazer o reconhecimento no celular dele (como no PC sem webcam). Aqui a lista de aparelhos sai sem câmera e o
   pedido de vídeo volta "aparelho não encontrado", o mesmo de um PC sem webcam. O microfone não muda.
   Roda no mundo da página (world MAIN), antes dos scripts dela, em todos os quadros. */
(function () {
  "use strict";
  const md = navigator.mediaDevices;
  if (!md || md.__mvoSemCamera) return;
  try { Object.defineProperty(md, "__mvoSemCamera", { value: true }); } catch (e) { /* segue */ }

  const semCamera = () => new DOMException("Requested device not found", "NotFoundError");
  const querVideo = (c) => !!(c && c.video);

  if (typeof md.enumerateDevices === "function") {
    const listar = md.enumerateDevices.bind(md);
    md.enumerateDevices = function enumerateDevices() {
      return listar().then((lista) => lista.filter((d) => d.kind !== "videoinput"));
    };
  }
  if (typeof md.getUserMedia === "function") {
    const pedir = md.getUserMedia.bind(md);
    md.getUserMedia = function getUserMedia(c) {
      return querVideo(c) ? Promise.reject(semCamera()) : pedir(c);
    };
  }
  for (const nome of ["getUserMedia", "webkitGetUserMedia"]) {
    const antigo = navigator[nome];
    if (typeof antigo !== "function") continue;
    navigator[nome] = function (c, ok, falha) {
      if (querVideo(c)) { if (typeof falha === "function") setTimeout(() => falha(semCamera()), 0); return; }
      return antigo.call(navigator, c, ok, falha);
    };
  }
})();
