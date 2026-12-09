/*
 * Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
 * Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
 * See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
 */

document.addEventListener('alpine:init', () => {
  Alpine.data('stationCombobox', () => ({
    enhanced: false,
    filter: false,
    unavailable: false,
    stationId: '',
    selectionLabel: '',
    query: '',
    searching: false,
    searchVersion: 0,
    resultsVisible: false,
    options: [],
    highlighted: -1,
    submitting: false,

    init() {
      const { mode, stationId, stationLabel, stationQuery, unavailable } = this.$el.dataset;
      this.filter = mode === 'filter';
      this.unavailable = unavailable === 'true';
      this.stationId = stationId || '';
      this.selectionLabel = stationLabel || '';
      this.query = this.selectionLabel || stationQuery || '';
      this.enhanced = Boolean(window.htmx);
    },

    get expanded() {
      return this.resultsVisible && this.options.length > 0;
    },

    get activeOption() {
      return this.expanded ? this.options[this.highlighted]?.id : null;
    },

    get selectionStatus() {
      if (this.selectionLabel) return 'Selected: ' + this.selectionLabel;
      if (this.filter) return this.unavailable ? 'Station unavailable.' : 'Showing all stations';
      return this.resultStatus || 'Type to search for an active station.';
    },

    get resultStatus() {
      if (!this.resultsVisible) return '';
      if (!this.options.length) return 'No matching active stations.';
      return this.options.length === 1 ? '1 matching station.' : this.options.length + ' matching stations.';
    },

    focusSearch() {
      if (!this.selectionLabel || this.query !== this.selectionLabel) {
        this.searching = true;
        this.$dispatch('station-search-focus');
      }
    },

    editQuery(value) {
      this.query = value;
      this.closeResults();
      this.options = [];
      this.searching = true;
      if (!this.filter && value !== this.selectionLabel) {
        this.stationId = '';
        this.selectionLabel = '';
      }
    },

    startSearch(event) {
      if (!this.enhanced || !this.searching || this.submitting) {
        event.preventDefault();
        return;
      }
      event.detail.requestConfig.stationSearchVersion = this.searchVersion;
    },

    checkResponse(event) {
      const request = event.detail.requestConfig;
      // A response can arrive during debounce or after Escape, even before HTMX can abort it.
      if (!this.searching || this.submitting || request.stationSearchVersion !== this.searchVersion ||
          request.parameters.q !== this.query) {
        event.preventDefault();
      }
    },

    showResults(event) {
      this.options = Array.from(event.target.querySelectorAll('[data-result-station-id]'), row => ({
        id: row.id,
        stationId: row.dataset.resultStationId,
        label: row.dataset.resultStationLabel,
      }));
      this.highlighted = -1;
      this.resultsVisible = true;
    },

    closeResults() {
      this.searching = false;
      this.searchVersion++;
      this.resultsVisible = false;
      this.highlighted = -1;
    },

    escapeSearch(event) {
      if (this.resultsVisible) {
        event.preventDefault();
        event.stopPropagation();
      }
      this.closeResults();
    },

    highlight(step) {
      const count = this.options.length;
      if (!count) return;
      this.resultsVisible = true;
      this.highlighted = this.highlighted === -1
        ? (step === 1 ? 0 : count - 1)
        : (this.highlighted + step + count) % count;
    },

    pickHighlighted() {
      if (!this.expanded || this.highlighted === -1) return;
      const option = this.options[this.highlighted];
      this.selectStation(option.stationId, option.label);
    },

    selectStation(id, label) {
      if (!this.expanded || this.submitting) return;
      this.stationId = id;
      this.selectionLabel = label;
      this.query = label;
      this.closeResults();
      this.options = [];
      if (this.filter) {
        this.$nextTick(() => this.$root.requestSubmit());
      }
    },

    submitNavigation(event) {
      if (!this.enhanced) return;
      if (!this.stationId || this.submitting) {
        event.preventDefault();
        event.stopImmediatePropagation();
        return;
      }
      this.submitting = true;
      this.closeResults();
    },

    finishNavigation(event) {
      if (!event.detail.xhr.getResponseHeader('HX-Redirect')) this.submitting = false;
    },
  }));
});
