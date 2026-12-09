/* Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
 * See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md. */
(() => {
  const token = document.getElementById("monitoring-token");
  const button = document.getElementById("monitoring-copy");
  const feedback = document.getElementById("monitoring-copy-status");
  const settings = document.getElementById("monitoring-done");

  function clearToken() {
    token.value = "";
    token.defaultValue = "";
    token.disabled = true;
    button.hidden = true;
    feedback.textContent = "";
  }

  window.addEventListener("pagehide", clearToken);
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) {
      clearToken();
      window.location.replace(settings.href);
    }
  });
  settings.addEventListener("click", (event) => {
    event.preventDefault();
    clearToken();
    window.location.replace(settings.href);
  });

  if (navigator.clipboard?.writeText) {
    button.hidden = false;
    button.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(token.value);
        if (!token.disabled) feedback.textContent = "Token copied.";
      } catch {
        if (token.disabled) return;
        token.focus();
        token.select();
        feedback.textContent = "Copy the selected token manually.";
      }
    });
  }
})();
