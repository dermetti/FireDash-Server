/*
 * Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
 * Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
 * See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
 */

(async function () {
  const input = document.querySelector('#station-combobox');
  const results = document.querySelector('#station-search-results');
  const chosen = document.querySelector('#chosen-station-id');
  const openLibrary = document.querySelector('#open-station-library');
  const status = document.querySelector('#station-selection-status');
  const form = chosen.form;
  const tick = () => new Promise(resolve => setTimeout(resolve, 0));
  let submissions = 0;
  let submittedStation;
  form.addEventListener('submit', event => {
    event.preventDefault();
    submissions++;
    submittedStation = new FormData(form).getAll('station_id');
  });

  function check(value, message) { if (!value) throw Error(message); }
  function key(value) {
    input.dispatchEvent(new KeyboardEvent('keydown', { key: value, bubbles: true, cancelable: true }));
  }
  async function type(value) {
    input.value = value;
    input.dispatchEvent(new Event('input', { bubbles: true }));
    await tick();
  }
  function request() {
    const requestConfig = { parameters: { q: input.value } };
    input.dispatchEvent(new CustomEvent('htmx:before-request', { detail: { requestConfig } }));
    return requestConfig;
  }
  async function respond(requestConfig, populate = true) {
    const accepted = results.dispatchEvent(new CustomEvent('htmx:before-swap', {
      cancelable: true, detail: { requestConfig },
    }));
    if (!accepted) return false;
    results.querySelector('[role="listbox"]').innerHTML = populate ? [
      ['a', 'Alpha'], ['b', 'Alpine'],
    ].map(([id, label], index) =>
      `<li id="station-option-${index}" role="option" data-result-station-id="${id}" data-result-station-label="${label}"
        x-bind:aria-selected="String(activeOption === $el.id)"
        x-on:click="selectStation($el.dataset.resultStationId, $el.dataset.resultStationLabel)">${label}</li>`
    ).join('') : '<li role="presentation">No matching active stations.</li>';
    results.dispatchEvent(new CustomEvent('htmx:after-swap'));
    await tick();
    return true;
  }

  try {
    await tick();
    check(!chosen.disabled && (!openLibrary || openLibrary.disabled === !chosen.value), 'initial state');
    if (chosen.value) check(status.textContent === 'Selected: ' + input.value && input.value, 'visible initial selection');
    await type('Al');
    check(await respond(request()), 'current results accepted');
    key('ArrowDown'); await tick();
    check(input.getAttribute('aria-activedescendant') === 'station-option-0', 'arrow down');
    key('ArrowUp'); await tick();
    check(input.getAttribute('aria-activedescendant') === 'station-option-1', 'arrow wrap');
    key('Enter'); await tick();
    check(chosen.value === 'b' && input.value === 'Alpine' && results.hidden, 'keyboard selection');
    check(submissions === (openLibrary ? 0 : 1), 'only Publications submits immediately');
    check(!openLibrary || !openLibrary.disabled, 'confirmed choice enables navigation');

    await type('Older');
    const obsolete = request();
    await type('Other');
    check((openLibrary ? !chosen.value : chosen.value === 'b') && (!openLibrary || openLibrary.disabled), 'search invalidates only a pending library choice');
    check(results.hidden && !input.hasAttribute('aria-activedescendant'), 'typing clears visible results and active highlighting');
    check(!await respond(obsolete), 'stale response rejected during debounce');
    check(await respond(request(), false), 'empty current response accepted');
    if (openLibrary) {
      check(status.textContent === 'No matching active stations.' && openLibrary.disabled, 'empty result after invalidation stays disabled');
    } else {
      check(!results.hidden && results.textContent.includes('No matching active stations.'), 'empty search shown');
      check(chosen.value === 'b' && submissions === 1, 'unsuccessful search keeps applied publication filter');
    }
    await type('Older');
    const beforeEscape = request();
    key('Escape'); await tick();
    check(!await respond(beforeEscape) && results.hidden, 'pending response must not reopen an escaped search');
    await type('Other');
    await type('Older');
    check(!await respond(obsolete), 'identical text does not authorize an older response');
    check(await respond(request()), 'latest response accepted');
    key('Tab'); await tick();
    check(input.getAttribute('aria-expanded') === 'false', 'tab closes the listbox');
    key('ArrowDown'); await tick();
    results.querySelector('[role="option"]').click(); await tick();
    check(chosen.value === 'a' && (!openLibrary || !openLibrary.disabled), 'pointer selection');
    check(new FormData(form).getAll('station_id').join() === 'a', 'only one station parameter');

    if (openLibrary) {
      form.requestSubmit();
      form.requestSubmit();
      await tick();
      check(submissions === 1 && submittedStation.join() === 'a', 'duplicate navigation blocked with UUID submitted');
      form.dispatchEvent(new CustomEvent('htmx:after-request', {
        detail: { xhr: { getResponseHeader: () => null } },
      }));
      await tick();
      check(!openLibrary.disabled && !input.disabled, 'failed modal request restores selection and submission');
    } else {
      check(submissions === 2, 'pointer selection immediately submits');
      check(input.name === 'q' && input.getAttribute('hx-params') === 'q', 'search uses a named field');
      check(!form.getAttribute('hx-params').split(',').includes('q'), 'filter excludes enhanced search text');
      const clear = document.querySelector('[data-station-clear]');
      check(clear.getAttribute('hx-get').includes('scope=station') && !clear.getAttribute('hx-get').includes('station_id'), 'clear navigates immediately to all stations');
    }
    document.querySelector('#result').textContent = 'PASS';
  } catch (error) {
    document.querySelector('#result').textContent = 'FAIL: ' + error.message;
  }
})();
