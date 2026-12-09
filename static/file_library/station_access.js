/*
 * Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
 * Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
 * See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
 */

/* Progressive enhancement only; the server always validates station authority. */
(function () {
  const initialized = new WeakSet();
  function initialize() {
    document.querySelectorAll('[data-station-selector]').forEach(function (root) {
      if (initialized.has(root) || !window.htmx) return;
      initialized.add(root);
      const input = root.querySelector('#station-combobox');
      const chosen = root.querySelector('#chosen-station-id');
      const results = root.querySelector('#station-search-results');
      const status = root.querySelector('#station-selection-status');
      const openLibrary = root.querySelector('#open-station-library');
      const publication = root.hasAttribute('data-publication-station');
      let searching = !publication || !chosen.value;
      input.disabled = false;
      root.querySelector('[data-station-enhanced]').hidden = false;
      root.querySelectorAll('[data-station-fallback]').forEach(function (el) { el.hidden = true; });
      root.querySelector('#station-select-fallback').disabled = true;
      chosen.disabled = false;
      if (openLibrary) openLibrary.disabled = !chosen.value;
      let index = -1;
      if (publication) {
        root.querySelectorAll('[data-station-fallback] input').forEach(function (el) { el.disabled = true; });
      }
      function options() { return Array.from(results.querySelectorAll('[role="option"]')); }
      function highlight(next) {
        const rows = options();
        index = next;
        rows.forEach(function (row, i) {
          row.setAttribute('aria-selected', String(i === index));
          row.classList.toggle('active', i === index);
        });
        if (rows[index]) input.setAttribute('aria-activedescendant', rows[index].id);
        else input.removeAttribute('aria-activedescendant');
      }
      function close() {
        results.hidden = true;
        input.setAttribute('aria-expanded', 'false');
        highlight(-1);
      }
      function select(row) {
        chosen.value = row.dataset.stationId;
        input.value = row.dataset.stationLabel;
        status.textContent = 'Selected: ' + row.dataset.stationLabel;
        if (openLibrary) openLibrary.disabled = false;
        searching = false;
        close();
        if (publication) chosen.form.requestSubmit();
      }
      if (!publication) {
        input.addEventListener('focus', function () {
          if (!chosen.value || !input.value) searching = true;
        });
      }
      input.addEventListener('input', function () {
        searching = true;
        // Filter searches must not change the active station until a row is chosen.
        if (!publication) {
          chosen.value = '';
          if (openLibrary) openLibrary.disabled = true;
          status.textContent = 'No station selected.';
        }
        close();
        results.querySelector('[role="listbox"]').replaceChildren();
      });
      input.addEventListener('keydown', function (event) {
        const rows = options();
        if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
          event.preventDefault();
          if (!rows.length) return;
          results.hidden = false;
          input.setAttribute('aria-expanded', 'true');
          highlight(index < 0 ? (event.key === 'ArrowDown' ? 0 : rows.length - 1)
            : (index + (event.key === 'ArrowDown' ? 1 : -1) + rows.length) % rows.length);
        } else if (event.key === 'Enter') {
          event.preventDefault();
          if (!results.hidden && rows[index]) select(rows[index]);
        } else if (event.key === 'Escape') {
          if (input.getAttribute('aria-expanded') === 'true') {
            event.preventDefault();
            event.stopPropagation();
          }
          if (!publication) searching = false;
          close();
        } else if (event.key === 'Tab') {
          if (!publication) searching = false;
          close();
        }
      });
      results.addEventListener('click', function (event) {
        const row = event.target.closest('[role="option"]');
        if (row && results.contains(row)) { select(row); input.focus(); }
      });
      root.addEventListener('htmx:beforeSwap', function (event) {
        if (event.detail.target !== results) return;
        const query = event.detail.requestConfig.parameters.q;
        if (query !== input.value || !searching) event.detail.shouldSwap = false;
      });
      root.addEventListener('htmx:afterSwap', function (event) {
        if (event.target !== results) return;
        highlight(-1);
        results.hidden = false;
        input.setAttribute('aria-expanded', String(options().length > 0));
        if (!publication && !chosen.value) status.textContent = options().length ? 'Choose a matching station.' : 'No matching active stations.';
      });
      if (openLibrary) {
        chosen.form.addEventListener('submit', function (event) {
          if (!chosen.value || openLibrary.disabled) {
            event.preventDefault();
            event.stopImmediatePropagation();
            if (!chosen.value) input.focus();
            return;
          }
          openLibrary.disabled = true;
          input.disabled = true;
        }, true);
        chosen.form.addEventListener('htmx:afterRequest', function (event) {
          if (event.detail.elt === chosen.form && !event.detail.xhr.getResponseHeader('HX-Redirect')) {
            openLibrary.disabled = !chosen.value;
            input.disabled = false;
          }
        });
      }
    });
  }
  initialize();
  document.body.addEventListener('htmx:afterSwap', initialize);
  document.body.addEventListener('htmx:historyRestore', initialize);
  window.addEventListener('pageshow', function () {
    initialize();
    const button = document.querySelector('#open-station-library');
    const chosen = button && button.form.querySelector('#chosen-station-id');
    if (chosen && !chosen.disabled) {
      button.disabled = !chosen.value;
      button.form.querySelector('#station-combobox').disabled = false;
    }
  });
})();
