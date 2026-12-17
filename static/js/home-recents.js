/* Enhance the single Home row. The first eight cards and View all work without JS. */
(function () {
    'use strict';
    const shelf = document.querySelector('[data-recent-shelf]');
    if (!shelf) return;
    const row = shelf.querySelector('#home-recent-row');
    const buffer = shelf.querySelector('template[data-recent-overflow]');
    const previous = shelf.querySelector('[data-recent-action="previous"]');
    const next = shelf.querySelector('[data-recent-action="next"]');
    if (!row || !buffer || !previous || !next) return;

    // Validate the entire batch before moving any of the server-rendered nodes.
    const terminal = row.lastElementChild;
    if (!terminal || !terminal.hasAttribute('data-recent-terminal')) return;
    const total = Number(buffer.dataset.recentTotal);
    const live = Array.from(row.children).slice(0, -1);
    const cards = live.concat(Array.from(buffer.content.children));
    if (total !== cards.length || total < 1 || total > 24 || live.length !== Math.min(8, total)) return;
    const ids = new Set();
    for (const card of cards) {
        const id = card.dataset.recentItem;
        if (card.tagName !== 'LI' || !/^[1-9][0-9]*$/.test(id) || ids.has(id)) return;
        ids.add(id);
    }
    row.insertBefore(buffer.content, terminal);
    buffer.remove();
    if (typeof row.scrollBy !== 'function') return;

    function refresh() {
        const extent = row.scrollWidth - row.clientWidth;
        const position = Math.abs(row.scrollLeft);
        // Retain focus when a key press reaches the edge of the row.
        previous.setAttribute('aria-disabled', String(position <= 1));
        next.setAttribute('aria-disabled', String(position >= extent - 1));
    }
    function move(button, direction) {
        refresh();
        if (button.getAttribute('aria-disabled') === 'true') return;
        const step = Math.abs(row.children[1].offsetLeft - row.children[0].offsetLeft);
        if (!step) return;
        const count = Math.max(1, Math.floor(row.clientWidth / step));
        const sign = getComputedStyle(row).direction === 'rtl' ? -1 : 1;
        row.scrollBy({left: direction * sign * count * step, behavior: 'instant'});
        refresh();
    }
    previous.addEventListener('click', () => move(previous, -1));
    next.addEventListener('click', () => move(next, 1));
    row.addEventListener('scroll', refresh, {passive: true});
    window.addEventListener('resize', refresh);
    window.addEventListener('pageshow', refresh);
    if (typeof ResizeObserver === 'function') new ResizeObserver(refresh).observe(row);
    refresh();
    previous.hidden = next.hidden = false;
}());
