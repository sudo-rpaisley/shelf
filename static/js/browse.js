// Acquiring, reading and writing storage can each fail independently. Prefer
// fresh reads for cross-tab changes unless this page has an unsaved edit.
function browseStorage(open) {
    const fallback = new Map();
    const pending = new Set();
    function write(key, value) {
        fallback.set(key, value);
        try {
            if (value === null) open().removeItem(key);
            else open().setItem(key, value);
            pending.delete(key);
        } catch (e) { pending.add(key); }
    }
    return {
        getItem(key) {
            if (!pending.has(key)) {
                try { fallback.set(key, open().getItem(key)); }
                catch (e) { /* Keep the last value we could read or write. */ }
            }
            return fallback.get(key) ?? null;
        },
        setItem: write,
        removeItem(key) { write(key, null); }
    };
}
const browseDevice = browseStorage(() => localStorage);
const browseTab = browseStorage(() => sessionStorage);

// The filter form owns both replacement searches and revealed pages. HTMX's
// replace/drop policy orders requests, but a reply can still arrive during
// the typing debounce or after the view has detached its old sentinel.
function watchBrowseRequests(page, onSwap) {
    const form = document.getElementById('browse-filters');
    const grid = document.getElementById('item-grid');
    const key = () => {
        const params = new URLSearchParams(new FormData(form));
        params.set('view', page.viewMode);
        return params.toString();
    };
    let displayed = key();
    let active = null;
    const events = new AbortController();
    const options = {signal: events.signal};

    function invalidate() {
        const old = active;
        active = null;
        if (old) old.xhr.abort();
    }
    form.addEventListener('input', () => {
        if (active && active.key !== key()) invalidate();
    }, options);
    grid.addEventListener('htmx:confirm', e => {
        if (e.detail.elt.id !== 'load-more') return;
        // A queued reveal may arrive after a failed append. Only Retry
        // unhides the sentinel and can start that page again.
        if (e.detail.elt.hidden || active || displayed !== key() || page.searchFailure === 'search') {
            e.preventDefault();
        }
    }, options);
    function start(event) {
        const {elt, target, xhr} = event.detail;
        const append = elt.id === 'load-more';
        if (!append && target !== grid) return;
        const request = {xhr, key: key()};
        const path = new URL(event.detail.pathInfo.finalRequestPath, location.href).pathname;
        active = request;
        page.searchFailure = '';
        // Listen on the source itself: detached nodes do not bubble. Reject
        // stale responses before HTMX handles headers or out-of-band controls.
        function beforeLoad(e) {
            if (e.detail.xhr !== xhr) return;
            if (active !== request || !elt.isConnected || request.key !== key() ||
                (xhr.responseURL && new URL(xhr.responseURL).pathname !== path)) {
                e.preventDefault();
            }
        }
        function finish(e) {
            if (e.detail.xhr !== xhr) return;
            elt.removeEventListener('htmx:beforeOnLoad', beforeLoad);
            elt.removeEventListener('htmx:afterRequest', finish);
            if (active !== request) return;
            active = null;
            // Successful swaps already consumed the request. Never retry a
            // failed read automatically or replace a newer draft with it.
            if (elt.isConnected && request.key === key()) {
                page.searchFailure = append ? 'page' : 'search';
                if (append) elt.hidden = true;
            }
        }
        elt.addEventListener('htmx:beforeOnLoad', beforeLoad);
        elt.addEventListener('htmx:afterRequest', finish);
    }
    form.addEventListener('htmx:beforeRequest', start, options);
    grid.addEventListener('htmx:beforeRequest', start, options);
    grid.addEventListener('htmx:afterSwap', event => {
        if (!active || event.detail.xhr !== active.xhr) return;
        active = null;
        displayed = key();
        onSwap();
    }, options);
    page.retrySearch = () => {
        if (active || !page.searchFailure) return;
        const next = grid.querySelector('#load-more');
        if (page.searchFailure === 'page' && next && displayed === key()) {
            next.hidden = false;
            htmx.trigger(next, 'revealed');
        } else {
            form.requestSubmit();
        }
    };
    window.addEventListener('pagehide', () => {
        if (active) page.searchFailure = 'search';
        invalidate();
    }, options);
    return () => { events.abort(); invalidate(); };
}

function browsePage() {
    return {
        selectMode: false,
        selectedIds: [],
        bulkBusy: false,
        unconfirmedMove: false,
        searchFailure: '',
        canSelect: false,
        showSelectTip: false,
        bulkLocationVal: '',
        bulkTypeVal: '',
        bulkStatusVal: '',
        bulkWishlistVal: '',
        bulkSeriesVal: '',
        bulkLanguageVal: '',
        bulkTagVal: '',
        filterPills: [],
        viewMode: browseDevice.getItem('shelf-view') === 'list' ? 'list' : 'grid',
        // viewMode is the only thing that decides whether the list view
        // exists at all; visibleCols only decides which cells of an existing
        // list are shown. Keep that distinction straight -- it is easy to
        // gate the wrong behaviour on the wrong flag.
        visibleCols: {},
        columnsOpen: false,
        filtersOpen: false,
        // One responsive search control. Keep its value synchronized before
        // htmx serializes a filter change or a restored query.
        searchQuery: '',

        // Getters: an Alpine CSP expression can't call t().
        get selectedLabel() { return t('{count} selected').replace('{count}', this.selectedIds.length); },
        get selectModeLabel() { return this.selectMode ? t('Done') : t('Select'); },

        init() {
            // Must run before anything else touches the DOM. visibleCols needs
            // a key for EVERY registered column before Alpine's first render:
            // a missing key makes visibleCols.foo evaluate undefined (renders
            // the column hidden -- wrong, but silent), while a missing object
            // throws on every row, because the Alpine CSP build's evaluator
            // dereferences a member on something that is == null.
            // loadColumns() always returns a complete object, so it must run
            // first rather than being populated lazily.
            this.visibleCols = this.loadColumns();
            this.searchQuery = this.$el.dataset.initialQuery || '';
            this.canSelect = this.$el.dataset.canSelect === '1';
            const returningView = restoreBrowsePlace(() => this.viewMode);
            if (returningView) this.viewMode = returningView;
            this.enhanceSearchForm();
            // Sync filter pills and URL once per accepted Browse response.
            // afterSwap, not afterSettle: htmx fires afterSettle on a 20ms
            // timer, so navigating away right after changing a filter cancels
            // it and the querystring never reaches sessionStorage — which
            // would silently defeat restoreFilters(). afterSwap fires on the
            // same elements, the same number of times, but synchronously.
            this._disposeRequests = watchBrowseRequests(this, () => {
                // htmx does not re-process the filter selects swapped in via
                // hx-swap-oob — their change triggers die with the replaced
                // node, so every dropdown change after the first would
                // silently do nothing. Re-process any filter control htmx
                // doesn't know about (guarded, so live controls are
                // untouched).
                this.filterNames().forEach(function(name) {
                    document.querySelectorAll('[name="' + name + '"]').forEach(function(el) {
                        if (!el['htmx-internal-data']) htmx.process(el);
                    });
                });
                this.syncFilters();
                this.updateUrl();
            });
            if (!returningView && !this.restoreFilters()) this.restoreSort();
            this.syncFilters();
            // Persist sort preference on change
            document.querySelector('[name="sort"]')?.addEventListener('change', function(e) {
                browseDevice.setItem('shelf-sort', e.target.value);
            });
            try {
                var flash = browseTab.getItem('shelf-bulk-flash');
                if (flash) {
                    browseTab.removeItem('shelf-bulk-flash');
                    flash = JSON.parse(flash);
                    showToast(flash.message, flash.type);
                }
            } catch (e) {}
            // Show keyboard shortcut hint on first visit
            if (!browseDevice.getItem('shelf-shortcuts-seen')) {
                browseDevice.setItem('shelf-shortcuts-seen', '1');
                setTimeout(function() { showToast(t('Press ? for keyboard shortcuts'), 'info'); }, 1500);
            }
            // Browse-page keyboard shortcuts
            this._keyHandler = (e) => this.handleKey(e);
            document.addEventListener('keydown', this._keyHandler);
            this.watchGridForHtmx();
        },

        // Both branches of item_grid.html live inside <template x-if="viewMode
        // === ...">. Alpine clones that content into the DOM at runtime, and
        // htmx does not observe DOM mutations — it only wires elements it swaps
        // itself or that htmx.process() is called on. Without this, the
        // load-more sentinel's hx-trigger="revealed" is never registered and
        // infinite scroll silently does nothing, in EITHER view.
        watchGridForHtmx() {
            var grid = document.getElementById('item-grid');
            if (!grid || !window.MutationObserver) return;
            var observer = new MutationObserver(function(records) {
                records.forEach(function(rec) {
                    rec.addedNodes.forEach(function(node) {
                        // ELEMENT_NODE only; htmx.process ignores text nodes.
                        // Re-processing an already-wired element is a no-op for
                        // htmx, so overlapping mutations are safe.
                        if (node.nodeType === 1) htmx.process(node);
                    });
                });
            });
            observer.observe(grid, {childList: true, subtree: true});
            this._gridObserver = observer;
        },

        destroy() {
            if (this._disposeRequests) this._disposeRequests();
            if (this._keyHandler) document.removeEventListener('keydown', this._keyHandler);
            if (this._gridObserver) this._gridObserver.disconnect();
        },

        handleKey(e) {
            var tag = document.activeElement.tagName;
            if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') {
                // Escape blurs the focused input
                if (e.key === 'Escape') { document.activeElement.blur(); e.preventDefault(); }
                return;
            }
            // Leave Ctrl/Cmd/Alt combos to the browser (find-in-page, etc.); Escape still works.
            if (e.key !== 'Escape' && (e.ctrlKey || e.metaKey || e.altKey)) return;
            if (e.key === 'Escape') {
                if (this.selectMode) { this.selectMode = false; this.selectedIds = []; e.preventDefault(); }
            } else if (e.key === 'e' && this.canSelect) {
                this.toggleSelectMode();
                e.preventDefault();
            } else if (e.key === 'g') {
                this.setView(this.viewMode === 'grid' ? 'list' : 'grid');
                e.preventDefault();
            } else if (e.key === 'f') {
                this.filtersOpen = !this.filtersOpen;
                e.preventDefault();
            } else if (e.key === 'x') {
                this.clearAllFilters();
                e.preventDefault();
            }
        },

        // The filter set, read from the JSON block browse.html renders from
        // app/browse_filters.py. It used to be a literal here, and had already
        // drifted -- it was missing 'view', so the view mode was dropped from
        // the URL and from restoreFilters(). Server and client now read the
        // same declaration.
        filterDefs() {
            if (this._filterDefs) return this._filterDefs;
            var el = document.getElementById('browse-filter-config');
            this._filterDefs = el ? JSON.parse(el.textContent) : [];
            return this._filterDefs;
        },

        // Every filter control, for the htmx re-process loop.
        filterNames() {
            return this.filterDefs().map(function(def) { return def.name; });
        },

        // The Browse list-view column set, read from the JSON block
        // browse.html renders from app/browse_columns.py. Same shape, same
        // cache-on-this, same reason as filterDefs() above -- one shared
        // declaration instead of a second hand-maintained list that drifts.
        columnDefs() {
            if (this._columnDefs) return this._columnDefs;
            var el = document.getElementById('browse-column-config');
            this._columnDefs = el ? JSON.parse(el.textContent) : [];
            return this._columnDefs;
        },

        // {name: bool} covering every registered column. Locked columns are
        // always true. A stored value only wins when the blob parses to a
        // plain object AND holds an actual boolean for that name -- anything
        // else (missing key, wrong type, unknown name) falls back to the
        // column's defaultOn. Unknown names in the stored blob are simply
        // never looked at.
        loadColumns() {
            var stored = null;
            try {
                var raw = browseDevice.getItem('shelf-columns');
                var parsed = raw ? JSON.parse(raw) : null;
                // A blob that fails to parse, or parses to something other
                // than a plain object (null, an array, a string), is exactly
                // the failure class this is guarding against -- treat it the
                // same as "nothing stored" rather than letting it throw.
                if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) stored = parsed;
            } catch (e) { /* corrupt blob -- fall through to defaults */ }
            var cols = {};
            this.columnDefs().forEach(function(def) {
                if (def.locked) { cols[def.name] = true; return; }
                var val = stored ? stored[def.name] : undefined;
                cols[def.name] = typeof val === 'boolean' ? val : def.defaultOn;
            });
            return cols;
        },

        // Only the non-locked names are worth persisting -- locked columns
        // are always true and are cheaper to reconstruct than to store.
        //
        // Persists the object it is HANDED, not this.visibleCols, because a
        // second Browse tab is a concurrent writer of the same key: writing a
        // snapshot this tab loaded minutes ago would silently undo whatever
        // the other tab has changed since. toggleCol() passes a state built on
        // the latest stored value; resetColumns() deliberately replaces the
        // whole key and does not come through here at all.
        saveColumns(cols) {
            var out = {};
            this.columnDefs().forEach(function(def) {
                if (!def.locked) out[def.name] = cols[def.name];
            });
            browseDevice.setItem('shelf-columns', JSON.stringify(out));
        },

        toggleCol(name) {
            var def = this.columnDefs().find(function(d) { return d.name === name; });
            if (!def || def.locked) return;
            // Flip against the LATEST stored state, not this tab's in-memory
            // copy -- two open Browse tabs each hold a complete object, so
            // toggling from a stale snapshot resurrects a column the other tab
            // hid. loadColumns() re-reads localStorage and already falls back
            // to defaults for anything missing or corrupt.
            var latest = this.loadColumns();
            var next = Object.assign({}, latest, {[name]: !latest[name]});
            // Reassign the whole object rather than mutate a key in place --
            // Alpine's reactivity only picks up a change when the object
            // identity itself changes.
            this.visibleCols = next;
            this.saveColumns(next);
        },

        resetColumns() {
            var cols = {};
            this.columnDefs().forEach(function(def) {
                cols[def.name] = def.locked ? true : def.defaultOn;
            });
            this.visibleCols = cols;
            // What was just built is definitionally the all-default set, so
            // there is nothing here worth persisting -- an absent key already
            // means "use defaults" in loadColumns(), and writing the defaults
            // out explicitly would just be a slower way of saying that.
            browseDevice.removeItem('shelf-columns');
        },

        // Only those mirrored into the address bar, in the order updateUrl()
        // writes them. 'view' is excluded -- localStorage owns it.
        urlFilterNames() {
            return this.filterDefs()
                .filter(function(def) { return def.inUrl; })
                .map(function(def) { return def.name; });
        },

        // Write a value into every input sharing this name. Used instead of
        // assigning Alpine state alone because htmx serializes the form
        // synchronously on `change`, before Alpine flushes its DOM effects.
        setControlValue(name, value) {
            document.querySelectorAll('[name="' + name + '"]').forEach(function(el) {
                el.value = value;
            });
        },

        enhanceSearchForm() {
            var form = document.getElementById('browse-filters');
            if (!form) return;
            // Native type-ahead/filter requests inherit this owner; runSearch
            // uses the same form as its source. A newer search aborts the old
            // XHR before it can apply results, OOB controls or history changes.
            form.setAttribute('hx-sync', 'this:replace');
            var self = this;
            var submitted = null;
            // Keep the genuine /browse GET form usable without JavaScript.
            // With JS, Enter has the same fragment/URL/pill semantics as the
            // other filters, including every successful hidden control.
            form.addEventListener('submit', function(e) {
                e.preventDefault();
                self.setControlValue('view', self.viewMode);
                var params = new URLSearchParams(new FormData(form));
                submitted = params.toString();
                self.runSearch(params);
            });
            form.addEventListener('keydown', function(e) {
                if (e.key === 'Enter' && e.target.name === 'q' && !e.isComposing) {
                    // Suppress the browser's additional native `search` event;
                    // requestSubmit still uses the real form/submit handler.
                    e.preventDefault();
                    form.requestSubmit();
                }
            });
            // A new edit to the search text can legitimately repeat a query.
            // The column picker and sizing slider are in the same form, but
            // their input events do not change what we just asked Shelf for.
            form.addEventListener('input', function(e) {
                if (e.target.name === 'q') submitted = null;
            });
            // A filter or layout change can send the new query before the
            // delayed keyup fires. Remember that request even if it fails:
            // the reader, not the timer, decides whether to retry. A bubbling
            // change event arrives *after* HTMX has begun the request.
            form.addEventListener('htmx:beforeRequest', function(e) {
                if (e.detail.target.id === 'item-grid') {
                    submitted = new URLSearchParams(new FormData(form)).toString();
                }
            });
            form.addEventListener('htmx:confirm', function(e) {
                // Enter keyup or a pending type-ahead debounce may follow a
                // newer request. Cancel only that identical q request, not
                // a changed query/filter, a retry submit or another control.
                // confirm runs BEFORE hx-sync replacement; configRequest is
                // too late, since the duplicate would already have aborted
                // the valid submitted request before being cancelled itself.
                if (submitted !== null && e.detail.elt.name === 'q' &&
                    e.detail.path === '/api/search' &&
                    new URLSearchParams(new FormData(form)).toString() === submitted) {
                    e.preventDefault();
                }
            });
        },

        // Issue #13: the sort-only fallback set the select's value but fired the
        // request with htmx.trigger, which restoreFilters() had already learned
        // is unreliable at init time (see its comment below) -- so the dropdown
        // showed the saved sort while the rows stayed in the server's default
        // newest-first order. Same htmx.ajax route as restoreFilters().
        restoreSort() {
            // A sort in the URL was already honoured by the server-rendered page.
            if (new URLSearchParams(window.location.search).get('sort')) return;
            var saved = browseDevice.getItem('shelf-sort');
            if (!saved || saved === 'newest') return;
            var sortEl = document.querySelector('[name="sort"]');
            if (!sortEl || !/^[a-z_]+$/.test(saved) || !sortEl.querySelector('option[value="' + saved + '"]')) return;
            this.setControlValue('sort', saved);
            this.runSearch(new URLSearchParams({sort: saved}));
        },

        // Shared by restoreSort() and restoreFilters(). `view` is mandatory:
        // without it the server renders grid cards that get swapped into a list
        // table (the #7 bug).
        runSearch(params) {
            params.set('view', this.viewMode);
            this.setControlValue('view', this.viewMode);
            htmx.ajax('GET', '/api/search', {
                source: document.getElementById('browse-filters'),
                // HTMX serializes the source form too. Merge values rather
                // than putting them in the URL and sending each filter twice.
                values: Object.fromEntries(params),
                target: '#item-grid', swap: 'innerHTML'
            }).catch(function() {
                // Replacement aborts are expected. HTMX still reports actual
                // network failures through its normal request/error events.
            });
        },

        // Issue #8: filters lived only in DOM controls + history.replaceState,
        // so leaving Browse and coming back via a bare href="/browse" showed
        // stale control values with nothing re-applying them. updateUrl()
        // mirrors the querystring into sessionStorage; this replays it.
        // Returns true when a restore was performed (and a search fired).
        restoreFilters() {
            if (window.location.search) return false;
            var stored = browseTab.getItem('shelf-browse-qs');
            if (!stored) return false;
            var params = new URLSearchParams(stored);
            // #117b: the author chip's name comes from the server, which a
            // fragment replay never asks for — the chip would show an id. So
            // an author filter restores as a full page load instead.
            var author = document.querySelector('[name="author_filter"]');
            if (params.get('author_filter') && author && !author.dataset.label) {
                window.location.replace(window.location.pathname + '?' + params.toString());
                return true;
            }
            var applied = new URLSearchParams();
            var any = false;
            var self = this;
            this.urlFilterNames().forEach(function(name) {
                var val = params.get(name);
                if (val === null || val === '') return;
                if (name === 'q') {
                    self.searchQuery = val;
                    self.setControlValue('q', val);
                    applied.set('q', val);
                    any = true;
                    return;
                }
                var el = document.querySelector('[name="' + name + '"]');
                if (!el) return;
                // Skip stale values whose option no longer exists (deleted tag,
                // removed location) — otherwise the select silently blanks.
                if (el.tagName === 'SELECT') {
                    var match = Array.prototype.some.call(el.options, function(o) { return o.value === val; });
                    if (!match) return;
                }
                self.setControlValue(name, val);
                applied.set(name, val);
                any = true;
            });
            if (!any) return false;
            // htmx.ajax rather than htmx.trigger on a control: htmx wires its
            // listeners on DOMContentLoaded, which races Alpine's deferred
            // init, so a synthetic 'change' here can land before htmx is
            // listening and be silently dropped. This fires the identical
            // request (same target and swap as the filter controls) and the
            // response's OOB swaps still refresh the filter-count dropdowns.
            this.runSearch(applied);
            return true;
        },

        setView(mode) {
            browseDevice.setItem('shelf-view', mode);
            // Re-selecting the current layout must not replace the live grid
            // with page one while its next batch is loading.
            if (mode === this.viewMode) return;
            this.viewMode = mode;
            this.setControlValue('view', mode);
            // Re-trigger search to get correct template
            var trigger = document.querySelector('[name="media_type_filter"]') || document.querySelector('[name="q"]');
            if (trigger) htmx.trigger(trigger, 'change');
        },

        syncFilters() {
            var pills = [];
            this.filterDefs().forEach(function(def) {
                if (!def.chip) return;
                var el = document.querySelector('[name="' + def.name + '"]');
                if (!el || !el.value || el.value === (def.default || '')) return;
                var label;
                if (el.tagName === 'SELECT') {
                    var opt = el.options[el.selectedIndex];
                    label = opt ? opt.text.replace(/ \(\d+\)$/, '') : el.value;
                } else {
                    // A hidden control may carry a display label (the author
                    // filter's name) in place of its raw value.
                    var shown = el.dataset.label || el.value;
                    var prefix = def.prefix;
                    if (def.name === 'author_filter') {
                        // Author/Artist/Director/Developer, as the sort option
                        // already switches with the Type filter.
                        var creator = document.getElementById('sort-option-author');
                        if (creator && creator.text) prefix = creator.text;
                    }
                    label = prefix ? prefix + ': ' + shown : shown;
                }
                if (def.prefix && el.tagName === 'SELECT') label = def.prefix + ': ' + label;
                pills.push({name: def.name, label: label});
            });
            this.filterPills = pills;
        },

        updateUrl() {
            var params = new URLSearchParams();
            // An explicit newest sort must still override a saved sort on Back.
            var deviceSort = browseDevice.getItem('shelf-sort');
            var keepNewest = (deviceSort && deviceSort !== 'newest') ||
                new URLSearchParams(window.location.search).get('sort') === 'newest';
            this.urlFilterNames().forEach(function(name) {
                var el = document.querySelector('[name="' + name + '"]');
                if (!el) return;
                if (name === 'sort' && el.value === 'newest' && !keepNewest) return;
                if (el.value) params.set(name, el.value);
            });
            var qs = params.toString();
            var url = window.location.pathname + (qs ? '?' + qs : '');
            history.replaceState(history.state, '', url);
            // Session-scoped so filters survive a trip to /series and back,
            // but not a new browser session. restoreFilters() replays this.
            if (qs) browseTab.setItem('shelf-browse-qs', qs);
            else browseTab.removeItem('shelf-browse-qs');
        },

        clearFilter(name) {
            if (name === 'q') this.searchQuery = '';
            var def = this.filterDefs().find(function(d) { return d.name === name; });
            var el = document.querySelector('[name="' + name + '"]');
            if (el) {
                this.setControlValue(name, def ? def.clearTo : '');
                if (el.dataset.label) el.dataset.label = '';
                // A hidden input ignores keyup, so it listens for change like
                // a select does; text inputs keep their keyup trigger.
                var isChange = el.tagName === 'SELECT' || el.type === 'hidden';
                htmx.trigger(el, isChange ? 'change' : 'keyup');
            }
        },

        clearAllFilters() {
            var self = this;
            this.searchQuery = '';
            // clearTo is null for controls clearing must not touch (the
            // grid/list view), and 'newest' for sort -- which is why there is
            // no longer a hand-written exception for sort here.
            this.filterDefs().forEach(function(def) {
                if (def.clearTo === null) return;
                self.setControlValue(def.name, def.clearTo);
            });
            var author = document.querySelector('[name="author_filter"]');
            if (author) author.dataset.label = '';
            browseTab.removeItem('shelf-browse-qs');
            var trigger = document.querySelector('[name="media_type_filter"]') || document.querySelector('[name="q"]');
            if (trigger) htmx.trigger(trigger, 'change');
        },

        toggleSelectMode() {
            if (!this.canSelect) return;
            this.selectMode = !this.selectMode;
            if (!this.selectMode) this.selectedIds = [];
            browseDevice.setItem('shelf-select-used', '1');
        },

        maybeShowSelectTip() {
            this.showSelectTip = !browseDevice.getItem('shelf-select-used');
        },

        // item_row / item_card fragments: tap toggles selection in select
        // mode, otherwise navigates to the item detail page. Ctrl/cmd-click
        // opens a new tab instead (middle-click is handled natively by the
        // anchor markup, which never reaches this handler).
        openOrToggle(id, url, event) {
            if (this.selectMode) {
                if (this.canSelectItem(id)) this.toggleItem(id);
                else showToast(t('This item is read-only in its library.'), 'info');
                return;
            }
            if (event && (event.ctrlKey || event.metaKey)) window.open(url, '_blank');
            else window.location = url;
        },

        toggleItem(id) {
            if (!this.canSelectItem(id)) return;
            // Keep a new identity even if an item is deselected and selected
            // again while the previous bulk action is waiting for a reply.
            this.selectedIds = this.selectedIds.includes(id)
                ? this.selectedIds.filter(value => value !== id) : this.selectedIds.concat(id);
        },

        selectAll() {
            const selected = new Set(this.selectedIds);
            document.querySelectorAll('[data-item-id][data-can-edit-item="1"]').forEach(function(el) {
                selected.add(parseInt(el.dataset.itemId));
            });
            this.selectedIds = Array.from(selected);
        },

        deselectAll() {
            this.selectedIds = [];
        },

        canSelectItem(id) {
            return this.canSelect && !!document.querySelector('[data-item-id="' + id + '"][data-can-edit-item="1"]');
        },

        // Alpine's CSP evaluator has no access to browser globals, so the
        // template's bare parseInt(...) call must resolve on component scope.
        // Keep the conversion here rather than weakening script-src.
        parseInt(value) {
            return Number.parseInt(value, 10);
        },

        async bulkUpdate(updates) {
            const ids = this.selectedIds;
            if (this.bulkBusy || !ids.length) return;
            this.bulkBusy = true;
            try {
                var resp = await fetch('/api/items/bulk-update', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json', 'X-CSRF-Token': window.csrfToken()},
                    body: JSON.stringify({item_ids: ids, updates: updates})
                });
                var data = await resp.json();
                if (resp.ok && !resp.redirected && data.ok === true) {
                    showToast(t('Updated {count} items').replace('{count}', data.updated), 'success');
                    if (ids !== this.selectedIds) return;
                    this.selectedIds = [];
                    location.reload();
                } else {
                    showToast(data.message || t('Update failed'), 'error');
                }
            } catch (e) {
                showToast(t('Update failed') + ': ' + e.message, 'error');
            } finally {
                this.bulkBusy = false;
            }
        },

        async bulkTags(mode) {
            // Capture both before the await -- selectedIds/bulkTagVal can
            // change (or the component re-render) while the fetch is in
            // flight (G2).
            var name = (this.bulkTagVal || '').trim();
            if (this.bulkBusy || !name || !this.selectedIds.length) return;
            var ids = this.selectedIds;
            this.bulkBusy = true;
            try {
                var resp = await fetch('/api/items/bulk-tags', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json', 'X-CSRF-Token': window.csrfToken()},
                    body: JSON.stringify({
                        item_ids: ids,
                        add: mode === 'add' ? [name] : [],
                        remove: mode === 'remove' ? [name] : []
                    })
                });
                var data = await resp.json();
                if (resp.ok && !resp.redirected && data.ok === true) {
                    if (ids !== this.selectedIds) {
                        showToast(data.message, data.updated ? 'success' : 'info');
                        return;
                    }
                    // The reload below would wipe a toast shown now; init()
                    // shows this one after the page comes back.
                    try {
                        browseTab.setItem('shelf-bulk-flash', JSON.stringify({
                            message: data.message, type: data.updated ? 'success' : 'info'
                        }));
                    } catch (e) {}
                    this.selectedIds = [];
                    this.bulkTagVal = '';
                    location.reload();
                } else {
                    showToast(data.message || t('Tag update failed'), 'error');
                }
            } catch (e) {
                showToast(t('Tag update failed') + ': ' + e.message, 'error');
            } finally {
                this.bulkBusy = false;
            }
        },

        async bulkDelete() {
            const ids = this.selectedIds;
            if (this.bulkBusy || !ids.length || !confirm(t('Move {count} items to Trash?').replace('{count}', ids.length))) return;
            this.bulkBusy = true;
            this.unconfirmedMove = false;
            const moved = new Set();
            try {
                for (const id of ids) {
                    // Stop at the first refusal, lost reply or change of intent.
                    // Never count a redirect to sign-in as a confirmed move.
                    if (this.selectedIds !== ids) break;
                    const resp = await fetch('/api/items/' + id, {
                        method: 'DELETE',
                        headers: {'X-CSRF-Token': window.csrfToken()}
                    });
                    if (resp.redirected || !resp.ok || (await resp.json()).ok !== true) {
                        showToast(t('Delete failed for {count} items').replace('{count}', 1), 'error');
                        break;
                    }
                    moved.add(id);
                }
            } catch (e) {
                this.unconfirmedMove = true;
            } finally {
                this.bulkBusy = false;
            }
            if (!moved.size) return;
            const message = t('Moved {count} items to Trash').replace('{count}', moved.size);
            if (ids === this.selectedIds && moved.size === ids.length) {
                browseTab.setItem('shelf-bulk-flash', JSON.stringify({message, type: 'success'}));
                this.selectedIds = [];
                location.reload();
            } else {
                // Preserve failures, unattempted items and any later selection
                // in memory, including when there is no session storage.
                this.selectedIds = this.selectedIds.filter(id => !moved.has(id));
                showToast(message, 'info');
                document.getElementById('browse-filters').requestSubmit();
            }
        }
    }
}

// CSP build has no global fallback — register so x-data="browsePage" resolves.
document.addEventListener('alpine:init', function () {
    Alpine.data('browsePage', browsePage);
});

// Adapt Shelf 0.134's per-entry restoration to the fork's account and mount.
// Only the existing revealed sentinel loads batches; no parallel fetcher.
function restoreBrowsePlace(currentView) {
    const shell = document.documentElement.dataset;
    const account = shell.coverSizeAccount;
    if (!/^[1-9][0-9]*$/.test(account) || typeof shell.coverSizeMount !== 'string') return null;
    const key = 'shelf.browsePlace.v1:' + encodeURIComponent(shell.coverSizeMount) + ':u:' + account;
    const here = () => location.pathname + location.search;
    function places() {
        try {
            const saved = JSON.parse(browseTab.getItem(key));
            return Array.isArray(saved) ? saved.slice(-10).filter(p => p && typeof p.id === 'string') : [];
        } catch (e) { return []; }
    }
    let id = history.state && history.state.shelfBrowseId;
    if (typeof id !== 'string' || !id) {
        id = Date.now().toString(36) + Math.random().toString(36).slice(2);
        try { history.replaceState({...history.state, shelfBrowseId: id}, ''); }
        catch (e) { return null; }
    }
    const nav = performance.getEntriesByType('navigation')[0];
    const returning = nav && (nav.type === 'back_forward' || nav.type === 'reload');
    const place = returning && places().find(p => p.id === id && p.url === here() &&
        (p.view === 'grid' || p.view === 'list') && Number.isSafeInteger(p.y) && p.y >= 0);
    let armed = Boolean(place && place.y > 0);
    window.addEventListener('pagehide', () => {
        const kept = places().filter(p => p.id !== id);
        // A reload halfway through a restore should keep its original goal.
        const y = armed ? place.y : Math.max(0, Math.round(window.scrollY));
        kept.push({id, url: here(), view: currentView(), y});
        browseTab.setItem(key, JSON.stringify(kept.slice(-10)));
    });
    if (!armed) return place ? place.view : null;

    const inputs = ['wheel', 'touchstart', 'pointerdown'];
    function end() {
        armed = false;
        window.removeEventListener('load', queueStep);
        document.removeEventListener('htmx:afterSettle', queueStep);
        inputs.forEach(name => window.removeEventListener(name, end));
        window.removeEventListener('keydown', onKey);
    }
    function onKey(event) {
        const k = event.key;
        if (['Shift', 'Control', 'Alt', 'Meta', 'F5'].includes(k)) return;
        if ((event.ctrlKey || event.metaKey) && k.toLowerCase() === 'r') return;
        if (event.altKey && (k === 'ArrowLeft' || k === 'ArrowRight')) return;
        if (event.metaKey && (k === '[' || k === ']')) return;
        end();
    }
    let queued = false;
    function queueStep() {
        if (queued) return;
        queued = true;
        requestAnimationFrame(() => {
            queued = false;
            if (!armed) return;
            window.scrollTo(0, place.y);
            const next = document.getElementById('load-more');
            if (Math.abs(window.scrollY - place.y) <= 1 || !next) return end();
            // Back can already be at the end of this batch. Scrolling to
            // that same limit emits no new scroll event for HTMX to see.
            // Use the normal sentinel and its in-flight and retry guards.
            if (!next.hidden) htmx.trigger(next, 'revealed');
        });
    }
    // Wait for Alpine to install the active grid/list template before deciding
    // whether there is another batch. Reader input always takes precedence.
    window.addEventListener('load', queueStep);
    document.addEventListener('htmx:afterSettle', queueStep);
    inputs.forEach(name => window.addEventListener(name, end, {passive: true}));
    window.addEventListener('keydown', onKey);
    return place.view;
}
