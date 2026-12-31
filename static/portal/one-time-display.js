/* Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
 * See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md. */
(() => {
  // A cached document can retain the live DOM even with no-store. Never reload a POST.
  const clear = () => document.querySelector("main")?.replaceChildren();
  window.addEventListener("pagehide", clear);
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) {
      clear();
      window.location.replace(document.body.dataset.returnUrl);
    }
  });
})();
