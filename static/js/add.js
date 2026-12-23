// /add and /scan share the manual form. Only /scan has quick-add actions.
(function () {
    'use strict';
    const entry = document.querySelector('[data-add-entry]');
    const search = document.getElementById('add-search');
    const query = document.getElementById('title-search-input');
    const results = document.getElementById('title-search-results');
    const type = document.getElementById(entry ? 'manual-media-type' : 'media-type');
    const mode = document.getElementById('scan-mode');
    const platform = document.getElementById('platform');
    const location = document.getElementById('location');

    // Do not close over a response's data after its input or destination
    // changes. In particular, typing A, B, A is still three separate drafts.
    let lookup = null;
    function invalidate() {
        lookup = null;
        results.replaceChildren();
    }
    function key() { return [query.value, type.value, platform.value, mode.value].join('\n'); }
    query.addEventListener('input', invalidate);
    for (const control of [type, platform, mode]) control.addEventListener('change', invalidate);
    if (!entry) document.querySelector('[x-data="scanPage"]').addEventListener('click', e => {
        if (e.target.closest('[data-scan-mode]')) invalidate();
    });

    const source = search || query;
    const endpoint = new URL(source.getAttribute('hx-get'), document.baseURI).pathname;
    source.addEventListener('htmx:configRequest', e => {
        // The optional integer query parameter may be absent but not empty.
        if (e.detail.parameters.location_id === '') delete e.detail.parameters.location_id;
    });
    source.addEventListener('htmx:beforeRequest', e => {
        invalidate();
        if (!['add', 'wishlist'].includes(mode.value) || !query.value.trim() ||
            (search && search.hidden) || type.selectedOptions[0]?.hasAttribute('data-music')) {
            return e.preventDefault();
        }
        lookup = {xhr: e.detail.xhr, key: key()};
    });
    source.addEventListener('htmx:beforeOnLoad', e => {
        const xhr = e.detail.xhr;
        if (!lookup || xhr !== lookup.xhr || lookup.key !== key()) return e.preventDefault();
        if (xhr.responseURL && new URL(xhr.responseURL).pathname !== endpoint) {
            results.textContent = results.dataset.failure;
            e.preventDefault();
        }
    });
    source.addEventListener('htmx:afterRequest', e => {
        if (lookup && lookup.xhr === e.detail.xhr && lookup.key === key() && !e.detail.successful) {
            results.textContent = results.dataset.failure;
        }
    });

    // A candidate or a genuine empty-search fallback opens one editable
    // draft. Neither a provider URL nor an artwork choice travels with it.
    document.addEventListener('click', e => {
        const button = e.target.closest('[data-review-add], [data-manual-add]');
        if (!button || !button.isConnected || !['add', 'wishlist'].includes(mode.value)) return;
        if (results.contains(button) && (!lookup || lookup.key !== key())) return invalidate();
        const d = button.dataset;
        window.dispatchEvent(new CustomEvent('shelf:manual-add', {detail: {
            title: d.title || d.manualAddTitle, media_type: d.reviewType || d.manualAddType,
            authors: d.authors, publisher: d.publisher, series_name: d.series,
            publish_year: d.year, isbn: d.isbn,
            location_id: location && !location.disabled ? location.value : '',
            platform: ['video_game', 'digital_game'].includes(type.value) ? platform.value : undefined
        }}));
    });

    // A 200 response may be a validation error. Show its text at the
    // originating form instead of replacing the not-found card (and file).
    // A newer edit also owns its DOM if the previous save succeeds late.
    const pending = new WeakMap();
    const edits = ['input', 'change', 'reset', 'shelf:reviewed', 'shelf:copied'];
    const panel = entry?.querySelector('[data-match-panel]');
    let uncertain = false;
    let resettingAfterSave = false;
    if (panel) {
        const form = panel.closest('form');
        // Any change withdraws the choice, even if the old value is typed
        // again. A plain Save always requests a fresh check.
        for (const event of edits) entry.addEventListener(event, () => panel.replaceChildren());
        form.addEventListener('submit', e => {
            if (uncertain && !window.confirm(panel.dataset.retry)) {
                e.preventDefault();
                e.stopImmediatePropagation();
            }
        }, true);
        panel.addEventListener('click', e => {
            if (e.target.closest('[data-cancel-match]')) {
                panel.replaceChildren();
                form.elements.isbn.focus();
            } else if (e.target.closest('[data-accept-match]')) {
                const field = form.elements.add_review;
                field.value = e.target.closest('[data-add-match]').dataset.addMatch;
                try { form.requestSubmit(); } finally { field.value = 'check'; }
            }
        });
    }
    document.body.addEventListener('htmx:beforeRequest', e => {
        const form = e.detail.elt;
        if (e.defaultPrevented || !form.matches('form[hx-post$="/api/items/manual"]')) return;
        const error = form.querySelector('[data-add-error]');
        error.hidden = true;
        const host = form.closest('[x-data="manualAddForm"]');
        const save = {form, host, error, edited: false, cover: form.elements.cover.files[0]};
        if (panel) panel.replaceChildren();
        pending.set(e.detail.xhr, save);
        save.edit = event => {
            save.changed = true;
            // Typing a new search doesn't edit the draft. Choosing a result does.
            if (search && (search.contains(event.target) || event.target.closest('#add-music-preview'))) return;
            save.edited = true;
        };
        for (const event of edits) host.addEventListener(event, save.edit);
    });
    document.body.addEventListener('htmx:beforeSwap', e => {
        const detail = e.detail;
        const save = pending.get(detail.xhr);
        if (!save || !detail.shouldSwap) return;
        if (panel && detail.serverResponse.includes('data-add-match=')) {
            const template = document.createElement('template');
            template.innerHTML = detail.serverResponse;
            const match = template.content.firstElementChild;
            if (match?.matches('[data-add-match]')) {
                save.reported = true;
                detail.shouldSwap = false;
                if (!save.changed) {
                    panel.replaceChildren(match);
                    match.querySelector('[data-cancel-match]').focus();
                }
                return;
            }
        }
        const card = scanResponseCard(detail.serverResponse);
        const error = card && card.querySelector('[data-scan-error]');
        save.confirmed = card && !error && scanCardOutcome(card).ok;
        if (!card || error || card.dataset.scanStatus === 'error') {
            detail.shouldSwap = false;
            save.message = error && error.textContent;
        } else {
            save.reported = true;
            // A duplicate is a receipt, but it did not save these edits.
            if ((!save.confirmed || save.edited) && detail.target === save.host &&
                !save.host.hasAttribute('data-shelf-fill-node')) {
                detail.target = document.getElementById('scan-results');
                detail.swapOverride = 'afterbegin';
            }
        }
    });
    document.body.addEventListener('htmx:afterRequest', e => {
        const save = pending.get(e.detail.xhr);
        if (!save) return;
        pending.delete(e.detail.xhr);
        for (const event of edits) save.host.removeEventListener(event, save.edit);
        const savedOnly = panel && e.detail.xhr.getResponseHeader('X-Shelf-Add') === 'saved';
        if (panel) uncertain = !savedOnly && (!e.detail.successful || (!save.reported && !save.message));
        if (savedOnly) {
            // Access can change after admission. Keep the server's refusal,
            // without presenting an acknowledged save as a reason to retry.
            save.error.textContent = panel.dataset.saved;
            save.error.hidden = false;
        } else if (!e.detail.successful || !save.reported) {
            save.error.textContent = save.message || save.error.dataset.addError;
            save.error.hidden = false;
            return;
        }
        if ((save.confirmed || savedOnly) && save.host.dataset.manualHost === 'panel') {
            const fields = save.form.elements;
            if (!save.edited && fields.cover.files[0] === save.cover) {
                // Scan keeps the format and platform inside the form. Add
                // keeps them beside the search, outside the reset boundary.
                const format = fields.media_type?.value;
                const game = fields.platform?.value;
                resettingAfterSave = true;
                try { save.form.reset(); } finally { resettingAfterSave = false; }
                if (fields.media_type) fields.media_type.value = format;
                if (fields.platform) fields.platform.value = game;
            } else if (save.cover && fields.cover.files[0] === save.cover) {
                // The submitted file belongs to the saved item, even if
                // the next format was chosen before the next result.
                fields.cover.value = '';
                // This is not a new edit. A change event would cancel a
                // barcode scan or photo chooser opened for the next item.
                if (entry) releasePreview();
            }
        }
    });

    if (!entry) {
        const music = document.getElementById('scan-music');
        const titles = document.getElementById('scan-title-search');
        function scanFormat() {
            titles.hidden = !!type.selectedOptions[0]?.hasAttribute('data-music');
            music.hidden = !titles.hidden;
        }
        // Keep Scan's search-as-you-type behaviour. An unchanged title can
        // also be submitted explicitly after a platform change or failed read.
        function searchAgain() { query.dispatchEvent(new Event('shelf-search')); }
        document.getElementById('scan-title-submit').addEventListener('click', searchAgain);
        // Run after the input's keyup handler so the explicit trigger also
        // cancels any debounced lookup (including a pasted title).
        titles.addEventListener('keyup', e => {
            if (e.target === query && e.key === 'Enter' && !e.isComposing) searchAgain();
        });
        type.addEventListener('change', scanFormat);
        document.addEventListener('alpine:initialized', scanFormat);
        return;
    }
    mode.addEventListener('change', () => {
        entry.querySelector('[data-collection-actions]').hidden = mode.value === 'wishlist';
    });
    const status = document.getElementById('default-reading-status');
    const labels = JSON.parse(entry.dataset.statusLabels);
    const music = document.getElementById('add-music-preview');
    function formatChanged() {
        invalidate();
        search.hidden = !type.selectedOptions[0]?.hasAttribute('data-searchable');
        if (music) music.hidden = !type.selectedOptions[0]?.hasAttribute('data-music');
        status.disabled = !labels[type.value];
        (labels[type.value] || labels.auto).forEach((text, i) => { status.options[i + 1].textContent = text; });
    }
    document.addEventListener('alpine:initialized', formatChanged);
    type.addEventListener('change', formatChanged);
    entry.addEventListener('shelf:copied', () => Alpine.nextTick(formatChanged));

    if (music) {
        const form = music.querySelector('form');
        const fields = form.elements;
        const cancel = music.querySelector('[data-cancel-preview]');
        const list = music.querySelector('[data-music-list]');
        const details = music.querySelector('[data-music-details]');
        let active;
        function discard(keepList = false) {
            active?.abort();
            active = null;
            if (!keepList) list.replaceChildren();
            details.replaceChildren();
            music.removeAttribute('aria-busy');
            cancel.hidden = !keepList;
        }
        function sourceChanged() {
            const link = fields.source.value === 'link';
            fields.query.disabled = fields.artist.disabled = link;
            fields.link.disabled = !link;
            music.querySelector('[data-title-fields]').hidden = link;
            music.querySelector('[data-link-field]').hidden = !link;
            discard();
        }
        sourceChanged();
        fields.source.addEventListener('change', sourceChanged);
        form.addEventListener('input', () => discard());
        for (const control of [type, mode, document.getElementById('add-library')]) {
            control.addEventListener('change', () => discard());
        }
        for (const event of ['shelf:reviewed', 'shelf:copied']) entry.addEventListener(event, () => discard());
        window.addEventListener('pagehide', () => discard());
        cancel.addEventListener('click', () => {
            discard();
            (fields.link.disabled ? fields.query : fields.link).focus();
        });
        async function preview(release) {
            if (music.hidden) return;
            const origin = document.activeElement;
            discard(!!release);
            const controller = active = new AbortController();
            const source = release ? 'link' : fields.source.value;
            const target = source === 'link' ? details : list;
            const body = new URLSearchParams({source, media_type: type.value,
                query: release || (source === 'link' ? fields.link.value : fields.query.value),
                artist: source === 'link' ? '' : fields.artist.value});
            cancel.hidden = false;
            music.setAttribute('aria-busy', 'true');
            try {
                const response = await fetch(form.action, {method: 'POST', body, redirect: 'error',
                    headers: {'X-CSRF-Token': window.csrfToken()}, signal: controller.signal});
                if (!response.ok) throw new Error();
                const template = document.createElement('template');
                template.innerHTML = await response.text();
                if (controller !== active) return;
                const result = template.content.firstElementChild;
                if (!result?.matches('[data-music-response]')) throw new Error();
                target.replaceChildren(result);
                // A response can arrive while the editor is typing below.
                if (music.contains(origin) && document.activeElement === origin) result.focus();
            } catch (error) {
                if (controller === active) target.textContent = results.dataset.failure;
            } finally {
                if (controller === active) music.removeAttribute('aria-busy');
            }
        }
        form.addEventListener('submit', event => { event.preventDefault(); preview(); });
        list.addEventListener('click', event => {
            const button = event.target.closest('[data-check-release]');
            if (button) preview(button.dataset.checkRelease);
        });
        details.addEventListener('change', event => {
            const group = event.target.closest('fieldset');
            if (group) group.querySelector('[data-use-music]').disabled = !group.querySelector(':checked');
        });
        details.addEventListener('click', event => {
            const button = event.target.closest('[data-use-music]');
            if (!button || music.hidden || !active) return;
            const detail = {musicFields: []};
            for (const box of button.closest('fieldset').querySelectorAll('[data-copy-field]:checked')) {
                detail.musicFields.push(box.dataset.copyField);
                detail[box.dataset.copyField] = box.value;
            }
            if (detail.musicFields.length) window.dispatchEvent(new CustomEvent('shelf:manual-add', {detail}));
        });
    }

    // This camera is an input device, never the operational Scan action.
    const button = document.getElementById('add-camera');
    const preview = document.getElementById('add-preview');
    const barcode = document.getElementById('manual-isbn');
    let active = null;
    function stop() {
        const previous = active;
        active = null;
        button.firstElementChild.hidden = false;
        button.lastElementChild.hidden = preview.hidden = true;
        if (previous) previous.stop();
    }
    button.addEventListener('click', async () => {
        if (active) return stop();
        const original = barcode.value;
        let scanner = null;
        try {
            scanner = window.createBarcodeScanner({
                html5ElId: 'add-reader', videoEl: 'add-video',
                html5Config: {fps: 10, qrbox: {width: 280, height: 100}, aspectRatio: 1.5},
                onDecode(code) {
                    if (active !== scanner) return;
                    stop();
                    if (barcode.value !== original) return;
                    if (original && original !== code && !window.confirm(entry.dataset.replaceCode)) return;
                    barcode.value = code;
                    barcode.dispatchEvent(new Event('input', {bubbles: true}));
                    barcode.focus();
                }
            });
            active = scanner;
            button.firstElementChild.hidden = true;
            button.lastElementChild.hidden = preview.hidden = false;
            document.getElementById('add-video').hidden = scanner.engine !== 'zxing';
            await scanner.start();
        } catch (error) {
            if (active !== scanner) return;
            stop();
            showToast(window.isSecureContext ? t('Camera access denied. Check browser permissions for this site.') :
                t('Camera requires HTTPS. Open Shelf through an HTTPS reverse proxy, or leave SHELF_TLS on.'), 'error');
        }
    });
    barcode.addEventListener('keydown', e => { if (e.key === 'Enter') e.preventDefault(); });
    for (const event of ['input', 'change', 'submit', 'shelf:copied']) entry.addEventListener(event, stop);
    window.addEventListener('shelf:manual-add', stop);
    window.addEventListener('pagehide', stop);
    document.addEventListener('visibilitychange', () => { if (document.hidden) stop(); });

    // Only the named file input is submitted. Preview and camera controls
    // never post, fetch a remote image or turn a photo into a barcode scan.
    const cover = document.getElementById('add-cover');
    const target = entry.querySelector('[data-cover-preview]');
    const warning = entry.querySelector('[data-preview-error]');
    const clear = entry.querySelector('[data-clear-cover]');
    const photo = entry.querySelector('[data-cover-photo]');
    let url = null;
    let picker = null;
    function cancelPicker() {
        picker?.remove();
        picker = null;
    }
    function releasePreview() {
        target.replaceChildren();
        warning.hidden = clear.hidden = true;
        if (url) URL.revokeObjectURL(url);
        url = null;
    }
    function showCover() {
        releasePreview();
        const file = cover.files[0];
        if (!file) return;
        clear.hidden = false;
        if (file.size < 100 || file.size > 10 * 1024 * 1024 ||
            (file.type && !/^image\/(jpeg|png|gif|webp)$/i.test(file.type))) {
            warning.hidden = false;
            return;
        }
        try {
            const image = new Image();
            const src = url = URL.createObjectURL(file);
            image.alt = target.dataset.alt;
            image.className = 'max-w-full max-h-40 rounded-lg object-contain';
            image.onload = () => {
                if (url === src && cover.files[0] === file) target.replaceChildren(image);
            };
            image.onerror = () => {
                if (url !== src || cover.files[0] !== file) return;
                URL.revokeObjectURL(src);
                url = null;
                warning.hidden = false;
            };
            image.src = src;
        } catch {
            warning.hidden = false;
        }
    }
    cover.addEventListener('change', () => {
        cancelPicker();
        showCover();
    });
    clear.addEventListener('click', () => {
        cover.value = '';
        cover.dispatchEvent(new Event('change', {bubbles: true}));
        cover.focus();
    });
    cover.form.addEventListener('reset', () => {
        if (!resettingAfterSave) cancelPicker();
        queueMicrotask(showCover);
    });
    window.addEventListener('pagehide', () => {
        cancelPicker();
        releasePreview();
    });
    window.addEventListener('pageshow', showCover);
    if ('capture' in cover) {
        photo.hidden = false;
        photo.addEventListener('click', () => {
            stop();
            cancelPicker();
            const camera = picker = document.createElement('input');
            camera.type = 'file';
            camera.accept = 'image/*';
            camera.setAttribute('capture', 'environment');
            camera.hidden = true;
            entry.append(camera);
            camera.addEventListener('change', () => {
                if (picker !== camera) return;
                if (!camera.files.length) return cancelPicker();
                try {
                    cover.files = camera.files;
                    cover.dispatchEvent(new Event('change', {bubbles: true}));
                } catch {
                    cancelPicker();
                    warning.hidden = false;
                }
            });
            camera.addEventListener('cancel', () => {
                if (picker === camera) cancelPicker();
            });
            camera.click();
        });
    }
})();
