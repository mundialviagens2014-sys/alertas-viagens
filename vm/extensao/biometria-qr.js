/* MVO no computador virtual: reconhecimento facial da Unico (Smiles e outros) pelo QR Code.
   Descoberto em 22/12/2026 no site da Smiles: o reconhecimento facial é da Unico (cadastro.unico.app, num quadro dentro
   da página). No Opera (Opera GX também) a Unico não abre a câmera do computador: ela mostra um QR Code ("Aponte a
   câmera do seu celular") para a pessoa terminar no celular; quando termina, a página do computador segue sozinha. Isso
   está no código dela: navegador que ela não aceita ("OPR"/"Opera", ou Chrome antigo) E aparelho de mesa → tela do QR
   Code (no celular, o mesmo navegador cai em "navegador incompatível"). Em qualquer outro navegador ela pede a câmera
   daqui, e o rosto é o do cliente, que não está diante do computador virtual.
   "Aparelho de mesa" para ela é: o nome do navegador sem Mobile/Android/iPhone, "userAgentData.mobile" falso e, num Mac,
   sem tela de toque (Mac com toque ela trata como iPad). Por isso aqui também se garante as três coisas.
   Aqui, só nos quadros da Unico, o navegador se apresenta como Opera (como faz o próprio Opera, que é um Chrome com
   "OPR/…" no fim). O reconhecimento continua sendo da pessoa, no celular dela; só muda onde ele é feito.
   Roda no mundo da página (world MAIN), antes dos scripts dela. */
(function () {
  "use strict";
  if (window.__mvoBiometriaQr) return;
  window.__mvoBiometriaQr = true;
  const ua = navigator.userAgent;
  if (/\bOPR\//.test(ua)) return;
  const chrome = parseInt((ua.match(/Chrome\/(\d+)/) || [])[1] || "0", 10);
  const opera = String(chrome > 30 ? chrome - 15 : 120);           // o Opera anda ~15 versões atrás do Chrome
  const novo = ua + " OPR/" + opera + ".0.0.0";

  function trocar(alvo, nome, valor) {
    try { Object.defineProperty(alvo, nome, { get: () => valor, configurable: true }); } catch (e) { /* segue */ }
  }
  trocar(Navigator.prototype, "userAgent", novo);
  trocar(Navigator.prototype, "appVersion", novo.replace(/^Mozilla\//, ""));
  // aparelho de mesa: sem toque (senão um Mac vira "iPad" para ela, e no tablet não há QR Code)
  trocar(Navigator.prototype, "maxTouchPoints", 0);

  // o Chrome também conta as "marcas" do navegador (userAgentData): entra o Opera, como no Opera de verdade
  const dados = navigator.userAgentData;
  const Proto = dados && Object.getPrototypeOf(dados);
  if (Proto && Array.isArray(dados.brands)) {
    const comOpera = (lista, versao) => (lista || []).some((m) => m.brand === "Opera") ? lista
      : [...(lista || []), { brand: "Opera", version: versao }];
    trocar(Proto, "brands", Object.freeze(comOpera(dados.brands, opera)));
    trocar(Proto, "mobile", false);
    const original = Proto.getHighEntropyValues;
    if (typeof original === "function") {
      try {
        Object.defineProperty(Proto, "getHighEntropyValues", {
          configurable: true, writable: true,
          value: function (dicas) {
            return original.call(this, dicas).then((v) => {
              const r = Object.assign({}, v);
              if (r.brands) r.brands = comOpera(r.brands, opera);
              if (r.fullVersionList) r.fullVersionList = comOpera(r.fullVersionList, opera + ".0.0.0");
              if ("mobile" in r) r.mobile = false;
              return r;
            });
          },
        });
      } catch (e) { /* segue */ }
    }
  }
})();
