"""Browse recovery through the real form, revealed pages and selection toolbar."""

from contextlib import closing
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import insert_item, live_db_connection

pytestmark = pytest.mark.e2e


@pytest.fixture(scope='module')
def collection(live_server, setup_admin):
    return [insert_item(live_server['data_dir'], title=f'Retry & return {i:03d}',
                        created_at='2026-01-10 00:00:00') for i in range(78)]


def _select(page, server, query, *ids):
    page.goto(server['url'] + '/browse?' + urlencode({'q': query, 'sort': 'newest'}))
    page.get_by_test_id('select-mode-toggle').click()
    for item in ids:
        page.locator(f'#item-grid [data-item-id="{item}"]').click()
    expect(page.locator('[x-text="selectedLabel"]')).to_have_text(f'{len(ids)} selected')


def _selected(page, item):
    expect(page.locator('[x-text="selectedLabel"]')).to_have_text('1 selected')
    expect(page.locator(f'#item-grid [data-item-id="{item}"]').get_by_text('✓', exact=True)).to_be_visible()


@pytest.mark.parametrize('failure', ['offline', 'server'])
def test_retry_real_search_keeps_the_draft_and_selection(authed_page, live_server, collection, failure):
    page = authed_page
    _select(page, live_server, 'Retry & return', collection[0])
    search = page.get_by_test_id('search-input')
    requests = []

    def interrupt(route):
        requests.append(route.request.url)
        if len(requests) > 1:
            route.continue_()
        elif failure == 'offline':
            route.abort('internetdisconnected')
        else:
            route.fulfill(status=503, body='Unavailable')

    page.route('**/api/search?*', interrupt)
    search.fill('Retry & return 000')
    search.press('Enter')
    notice = page.get_by_test_id('browse-search-error')
    expect(notice).to_be_visible()
    expect(search).to_have_value('Retry & return 000')
    assert parse_qs(urlsplit(page.url).query)['q'] == ['Retry & return']
    _selected(page, collection[0])
    assert len(requests) == 1
    with page.expect_response(lambda r: '/api/search?' in r.url and r.status == 200):
        notice.get_by_role('button', name='Retry').press('Enter')
    expect(page.locator('#item-grid a[data-item-id]')).to_have_count(1)
    expect(notice).to_be_hidden()
    assert parse_qs(urlsplit(page.url).query)['q'] == ['Retry & return 000']
    assert len(requests) == 2 and requests[0] == requests[1]
    _selected(page, collection[0])


@pytest.mark.parametrize('action', ['filter', 'view', 'columns'])
def test_pending_keyup_cannot_replace_or_retry_a_newer_request(authed_page, live_server, collection, action):
    page = authed_page
    if action == 'columns':
        page.evaluate("localStorage.setItem('shelf-view', 'list')")
    _select(page, live_server, 'Retry & return', collection[0])
    if action == 'filter':
        page.get_by_test_id('filters-toggle').click()
        expect(page.locator('#type-filter')).to_be_visible()
    search = page.get_by_test_id('search-input')
    search.fill('Retry & return 00')
    page.evaluate('''() => {
        document.body.addEventListener('htmx:confirm', e => {
            if (e.detail.elt.name === 'q' && e.detail.triggeringEvent.type === 'keyup') {
                document.body.dataset.timerCancelled = String(e.defaultPrevented);
                document.body.dataset.authorHidden = String(!document.querySelector('input[data-col=author]').checked);
            }
        });
    }''')
    requests = []
    held = []

    def interrupt(route):
        requests.append(parse_qs(urlsplit(route.request.url).query))
        if len(requests) > 1:
            route.continue_()
        elif action == 'filter':
            route.fulfill(status=503, body='Unavailable')
        else:
            held.append(route)
            page.evaluate("document.body.dataset.viewHeld = 'yes'")

    page.route('**/api/search?*', interrupt)
    notice = page.get_by_test_id('browse-search-error')
    try:
        search.press('0')
        if action == 'filter':
            page.locator('#type-filter').select_option('book')
            expect(notice).to_be_visible()
        elif action == 'columns':
            search.press('Enter')
            page.get_by_test_id('column-picker').click()
            page.locator('input[type=checkbox][data-col=author]').uncheck()
            expect(page.locator('th[data-col=author]')).to_be_hidden()
            expect(page.locator('body')).to_have_attribute('data-author-hidden', 'true')
            expect(page.locator('body')).to_have_attribute('data-view-held', 'yes')
            assert len(held) == 1
        else:
            page.get_by_test_id('view-list').click()
            expect(page.locator('body')).to_have_attribute('data-view-held', 'yes')
            assert len(held) == 1
        # Wait for HTMX's genuine delayed attempt, including when the newer
        # request has already failed and there is no active XHR to protect.
        expect(page.locator('body')).to_have_attribute('data-timer-cancelled', 'true')
        assert len(requests) == 1 and requests[0]['q'] == ['Retry & return 000']
        if action == 'filter':
            assert requests[0]['media_type_filter'] == ['book']
        else:
            assert requests[0]['view'] == ['list']
    finally:
        for route in held:
            route.fulfill(status=503, body='Unavailable')
    expect(notice).to_be_visible()
    expect(page.locator('[x-text="selectedLabel"]')).to_have_text('1 selected')
    notice.get_by_role('button', name='Retry').click()
    expect(page.locator('#item-grid [data-item-id]')).to_have_count(1)
    expect(notice).to_be_hidden()
    assert requests == [requests[0], requests[0]]
    expect(page.locator(f'#item-grid [data-item-id="{collection[0]}"]')).to_be_visible()
    expect(page.locator('[x-text="selectedLabel"]')).to_have_text('1 selected')


@pytest.mark.parametrize('view', ['grid', 'list'])
def test_retry_revealed_page_appends_once_in_place(authed_page, live_server, collection, view):
    page = authed_page
    page.evaluate("view => localStorage.setItem('shelf-view', view)", view)
    _select(page, live_server, 'Retry & return', collection[0])
    items = page.locator('#item-grid [data-item-id]')
    expect(items).to_have_count(60)
    first = items.first.element_handle()
    requests = []

    def interrupt(route):
        requests.append(parse_qs(urlsplit(route.request.url).query))
        if len(requests) == 1:
            route.fulfill(status=503, body='Unavailable')
        else:
            route.continue_()

    page.route('**/api/search?*', interrupt)
    page.evaluate('scrollTo(0, document.documentElement.scrollHeight)')
    retry = page.get_by_test_id('browse-search-error')
    expect(retry).to_be_visible()
    expect(items).to_have_count(60)
    assert len(requests) == 1 and requests[0]['page'] == ['2'] and requests[0]['view'] == [view]
    retry.get_by_role('button', name='Retry').click()
    expect(items).to_have_count(78)
    assert first.evaluate('el => el.isConnected')
    assert requests == [requests[0], requests[0]]
    assert items.evaluate_all('nodes => nodes.map(el => Number(el.dataset.itemId))') == collection
    expect(retry).to_be_hidden()
    expect(page.locator('[x-text="selectedLabel"]')).to_have_text('1 selected')


def test_input_cancels_an_older_batch_before_another_submit(authed_page, live_server, collection):
    page = authed_page
    _select(page, live_server, 'Retry & return', collection[0])
    held = []

    def hold(route):
        held.append(route)
        page.evaluate("document.body.dataset.pageHeld = 'yes'")

    page.route(lambda url: parse_qs(urlsplit(url).query).get('page') == ['2'], hold)
    page.evaluate('scrollTo(0, document.documentElement.scrollHeight)')
    expect(page.locator('body')).to_have_attribute('data-page-held', 'yes')
    assert len(held) == 1
    search = page.get_by_test_id('search-input')
    try:
        # fill emits input, but no keyup. The old page must already lose ownership.
        with page.expect_event('requestfailed', predicate=lambda req: req.url == held[0].request.url) as ended:
            search.fill('Retry & return 000')
        assert ended.value.failure == 'net::ERR_ABORTED'
    finally:
        held[0].continue_()
    expect(page.locator('#item-grid a[data-item-id]')).to_have_count(60)
    expect(page.get_by_test_id('browse-search-error')).to_be_hidden()
    assert parse_qs(urlsplit(page.url).query)['q'] == ['Retry & return']
    search.press('Enter')
    expect(page.locator('#item-grid a[data-item-id]')).to_have_count(1)
    _selected(page, collection[0])


def _confirm(page, count, accept=True):
    dialogs = []

    def respond(dialog):
        dialogs.append(dialog.message)
        if accept:
            dialog.accept()
        else:
            dialog.dismiss()

    page.once('dialog', respond)
    page.get_by_role('button', name='Delete Selected', exact=True).click()
    assert dialogs == [f'Move {count} items to Trash?']


def _trashed(server, ids):
    with closing(live_db_connection(server['data_dir'])) as db:
        return [i for i in ids if db.execute('SELECT deleted_at FROM items WHERE id=?', (i,)).fetchone()[0]]


@pytest.mark.parametrize('failure', ['refusal', 'lost', 'unconfirmed'])
def test_cancel_then_retry_only_remaining_moves(authed_page, live_server, failure):
    page = authed_page
    query = f'Partial move {failure}'
    ids = [insert_item(live_server['data_dir'], title=f'{query} {i}') for i in range(3)]
    page.add_init_script('''Object.defineProperty(window, 'sessionStorage', {get() {
        throw new DOMException('Refused', 'SecurityError');
    }})''')
    _select(page, live_server, query, *ids)
    calls = []

    def interrupt(route):
        assert route.request.method == 'DELETE'
        calls.append(int(urlsplit(route.request.url).path.split('/')[-1]))
        if len(calls) != 2:
            route.continue_()
        elif failure == 'refusal':
            route.fulfill(status=403, json={'ok': False})
        elif failure == 'lost':
            route.abort('internetdisconnected')
        else:
            route.fulfill(status=200, json={'ok': False})

    page.route('**/api/items/*', interrupt)
    _confirm(page, 3, accept=False)
    assert not calls and not _trashed(live_server, ids)
    expect(page.locator('[x-text="selectedLabel"]')).to_have_text('3 selected')
    _confirm(page, 3)
    expect(page.locator('[x-text="selectedLabel"]')).to_have_text('2 selected')
    expect(page.locator('#item-grid a[data-item-id]')).to_have_count(2)
    if failure == 'lost':
        expect(page.get_by_text('Shelf could not confirm the move', exact=False)).to_be_visible()
    else:
        expect(page.get_by_text('Delete failed for 1 items', exact=True)).to_be_visible()
    assert calls == ids[:2] and _trashed(live_server, ids) == ids[:1]
    for item in ids[1:]:
        expect(page.locator(f'a[data-item-id="{item}"]').get_by_text('✓', exact=True)).to_be_visible()
    with page.expect_navigation():
        _confirm(page, 2)
    assert calls == [ids[0], ids[1], ids[1], ids[2]]
    assert _trashed(live_server, ids) == ids


@pytest.mark.parametrize('action', ['bulk-tags', 'bulk-update', 'trash'])
def test_late_success_does_not_clear_the_next_selection(authed_page, live_server, action):
    page = authed_page
    query = f'Late response {action}'
    first, second = [insert_item(live_server['data_dir'], title=f'{query} {i}') for i in range(2)]
    _select(page, live_server, query, first)
    held = []

    def delay(route):
        response = route.fetch(max_redirects=0)
        held.append((route, response))
        page.evaluate("document.body.dataset.actionHeld = 'yes'")

    page.route('**/api/items/*', delay)
    controls = page.get_by_test_id('bulk-controls')
    if action == 'bulk-tags':
        page.get_by_test_id('bulk-tag-input').fill('Borrowed')
        page.get_by_test_id('bulk-tag-add').click()
    elif action == 'bulk-update':
        page.locator('#bulk-language-select').select_option('en')
        page.get_by_test_id('bulk-language-apply').click()
    else:
        _confirm(page, 1)
    expect(page.locator('body')).to_have_attribute('data-action-held', 'yes')
    assert len(held) == 1
    route, response = held[0]
    try:
        assert response.status == 200 and response.json()['ok'] is True
        expect(controls.get_by_role('button', name='Delete Selected')).to_be_disabled()
        page.locator(f'a[data-item-id="{first}"]').click()
        page.locator(f'a[data-item-id="{second}"]').click()
        _selected(page, second)
    finally:
        route.fulfill(response=response)
        response.dispose()
    expect(controls.get_by_role('button', name='Delete Selected')).to_be_enabled()
    if action == 'trash':
        expect(page.locator(f'a[data-item-id="{first}"]')).to_have_count(0)
        assert _trashed(live_server, [first, second]) == [first]
    else:
        assert route.request.post_data_json['item_ids'] == [first]
    assert len(held) == 1
    _selected(page, second)
