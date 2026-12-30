/*
 * Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
 * Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
 * See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
 */

document.addEventListener('alpine:init', () => {
  Alpine.data('settingsSearch', () => ({
    empty: false,

    filter() {
      const query = this.$refs.search.value.trim().toLowerCase();
      let hasMatch = false;
      for (const section of this.$root.querySelectorAll('[data-settings-keywords]')) {
        const matches = section.dataset.settingsKeywords.toLowerCase().includes(query);
        // Keep server validation feedback visible even for unrelated searches.
        section.hidden = !matches && !section.querySelector(
          '.invalid-feedback, .errorlist, .alert-danger, [aria-invalid="true"]'
        );
        if (matches) hasMatch = true;
      }
      this.empty = query !== '' && !hasMatch;
    },

    clear() {
      this.$refs.search.value = '';
      this.filter();
      this.$refs.search.focus();
    },
  }));
});
