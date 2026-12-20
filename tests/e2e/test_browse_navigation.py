"""Browse history on a real, multi-page catalogue, with both native views."""

from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import insert_item

pytestmark = pytest.mark.e2e
SEARCH = 'C++ & Café #3'


@pytest.fixture(scope='module')
def catalogue(live_server, setup_admin):
    data = live_server['data_dir']
    ids = [insert_item(data, title=f'{SEARCH} {n:03d}', created_at='2026-01-01 00:00:00') for n in range(150)]
    insert_item(data, title='C unrelated', created_at='2026-01-01 00:00:00')
    return [str(i) for i in ids]


@pytest.mark.parametrize('width', [320, 1366])
@pytest.mark.parametrize('view', ['grid', 'list'])
def test_back_forward_reload_keep_the_same_record_and_view(authed_page, live_server, catalogue, width, view):
    page = authed_page
    page.set_viewport_size({'width': width, 'height': 800})
    page.evaluate('''view => {
        localStorage.setItem('shelf-view', view);
        localStorage.setItem('shelf-sort', 'title_desc');
    }''', view)
    url = live_server['url']
    page.goto(url + '/browse?' + urlencode({'q': SEARCH, 'sort': 'newest'}))
    selector = 'tr' if view == 'list' else 'a'
    rows = page.locator(f'#item-grid {selector}[data-item-id]')
    expect(rows).to_have_count(60)
    with page.expect_response(lambda r: '/api/search?' in r.url) as batch:
        page.evaluate('window.scrollTo(0, document.documentElement.scrollHeight)')
    params = parse_qs(urlsplit(batch.value.url).query)
    assert params['page'] == ['2'] and params['q'] == [SEARCH] and params['view'] == [view]
    expect(rows).to_have_count(120)
    expect(page.locator('.htmx-added')).to_have_count(0)
    assert rows.evaluate_all('rows => rows.map(r => r.dataset.itemId)') == catalogue[:120]
    target = rows.nth(85)
    target.evaluate("el => el.scrollIntoView({block: 'center'})")
    expect(target).to_be_in_viewport()
    y = page.evaluate('window.scrollY')
    top = target.bounding_box()['y']
    assert y > 0
    target.evaluate('el => el.click()')
    detail = url + '/item/' + catalogue[85]
    expect(page).to_have_url(detail)
    # A preference changed elsewhere should not change this history entry.
    page.evaluate("view => localStorage.setItem('shelf-view', view)", 'list' if view == 'grid' else 'grid')

    def check_place():
        expect(rows).to_have_count(120)
        expect(page.locator('.htmx-added')).to_have_count(0)
        expect(target).to_have_attribute('data-item-id', catalogue[85])
        expect(target).to_be_in_viewport()
        expect(page.get_by_test_id('sort-control')).to_have_value('newest')
        assert parse_qs(urlsplit(page.url).query) == {'q': [SEARCH], 'sort': ['newest']}
        assert abs(page.evaluate('window.scrollY') - y) <= 2
        assert abs(target.bounding_box()['y'] - top) <= 2

    page.go_back()
    check_place()
    page.go_forward()
    expect(page).to_have_url(detail)
    page.go_back()
    check_place()
    page.reload()
    check_place()


@pytest.mark.parametrize('failure', ['getter', 'localStorage', 'sessionStorage', 'read', 'write'])
def test_blocked_storage_keeps_current_selection_and_view_usable(authed_page, live_server, catalogue, failure):
    page = authed_page
    page.add_init_script('''(() => {
        function deny() { throw new DOMException('Storage unavailable', 'SecurityError'); }
        if (MODE === 'getter') {
            for (const key of ['localStorage', 'sessionStorage']) Object.defineProperty(window, key, {get: deny});
        } else if (MODE === 'localStorage' || MODE === 'sessionStorage') {
            Object.defineProperty(window, MODE, {get: deny});
        } else if (MODE === 'read') Storage.prototype.getItem = deny;
        else Storage.prototype.setItem = Storage.prototype.removeItem = deny;
    })()'''.replace('MODE', repr(failure)))
    page.goto(live_server['url'] + '/browse?sort=newest')
    page.get_by_test_id('select-mode-toggle').click()
    page.locator(f'a[data-item-id="{catalogue[0]}"]').click()
    selected = page.locator('[x-text="selectedLabel"]')
    expect(selected).to_have_text('1 selected')
    with page.expect_response(lambda r: '/api/search?' in r.url):
        page.get_by_test_id('view-list').click()
    expect(page.locator(f'tr[data-item-id="{catalogue[0]}"]')).to_be_visible()
    expect(selected).to_have_text('1 selected')
    page.get_by_test_id('column-picker').click()
    expect(page.get_by_test_id('column-menu')).to_be_visible()
    author = page.locator('th[data-col=author]')
    location = page.locator('th[data-col=location]')
    expect(author).to_be_visible()
    expect(location).to_be_visible()
    page.locator('input[type=checkbox][data-col=author]').uncheck()
    expect(author).to_be_hidden()
    page.locator('input[type=checkbox][data-col=location]').uncheck()
    expect(author).to_have_count(1)
    expect(author).to_be_hidden()
    expect(location).to_have_count(1)
    expect(location).to_be_hidden()
    page.get_by_test_id('columns-reset').click()
    expect(author).to_be_visible()
    expect(location).to_be_visible()
    expect(selected).to_have_text('1 selected')
    with page.expect_response(lambda r: '/api/search?' in r.url):
        page.get_by_test_id('sort-control').select_option('title_asc')
    expect(selected).to_have_text('1 selected')
    with page.expect_response(lambda r: '/api/search?' in r.url):
        page.get_by_test_id('view-grid').click()
    expect(page.locator(f'a[data-item-id="{catalogue[0]}"]').get_by_text('✓', exact=True)).to_be_visible()
    expect(selected).to_have_text('1 selected')


@pytest.mark.parametrize('input_kind', ['keyboard', 'wheel'])
def test_returning_reader_can_change_course_while_waiting_for_a_batch(authed_page, live_server, catalogue, input_kind):
    page = authed_page
    page.goto(live_server['url'] + '/browse?sort=newest')
    cards = page.locator('#item-grid a[data-item-id]')
    expect(cards).to_have_count(60)
    page.evaluate('scrollTo(0, document.documentElement.scrollHeight)')
    expect(cards).to_have_count(120)
    searches = []
    page.on('request', lambda request: searches.append(request.url)
            if urlsplit(request.url).path == '/api/search' else None)
    page.get_by_test_id('view-grid').click()
    expect(cards).to_have_count(120)
    cards.nth(85).evaluate("el => el.scrollIntoView({block: 'center'})")
    assert searches == []
    goal = page.evaluate('scrollY')
    held = []

    def hold(route):
        held.append(route)
        page.evaluate("document.body.dataset.batchHeld = 'yes'")

    page.route(lambda url: parse_qs(urlsplit(url).query).get('page') == ['2'], hold)
    page.reload()
    expect(page.locator('body')).to_have_attribute('data-batch-held', 'yes')
    assert len(held) == 1
    try:
        assert 0 < page.evaluate('scrollY') < goal
        if input_kind == 'keyboard':
            page.keyboard.press('Control+Home')
        else:
            page.mouse.move(100, 200)
            page.mouse.wheel(0, -goal)
        expect(page.locator('html')).to_have_js_property('scrollTop', 0)
        assert page.evaluate('scrollY') == 0
    finally:
        held[0].continue_()
    expect(cards).to_have_count(120)
    expect(page.locator('.htmx-added')).to_have_count(0)
    # Let the afterSettle callback and its animation frame both finish.
    page.evaluate('new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))')
    assert page.evaluate('scrollY') == 0
    expect(cards.first).to_be_in_viewport()


@pytest.mark.parametrize('view', ['grid', 'list'])
def test_restore_reaches_page_three_without_fresh_scroll_notifications(authed_page, live_server, catalogue, view):
    page = authed_page
    page.set_viewport_size({'width': 1366, 'height': 800})
    page.evaluate("view => localStorage.setItem('shelf-view', view)", view)
    page.goto(live_server['url'] + '/browse?' + urlencode({'q': SEARCH, 'sort': 'newest'}))
    rows = page.locator('#item-grid [data-item-id]')
    expect(rows).to_have_count(60)
    for count in (120, 150):
        page.evaluate('scrollTo(0, document.documentElement.scrollHeight)')
        expect(rows).to_have_count(count)
        expect(page.locator('.htmx-added')).to_have_count(0)
    target = rows.nth(133)
    target.evaluate("el => el.scrollIntoView({block: 'center'})")
    expect(target).to_be_in_viewport()
    goal = page.evaluate('scrollY')
    top = target.bounding_box()['y']

    # Model the missing notification separately from the real Back cases:
    # allow layout and scrolling, but don't deliver scroll events to HTMX.
    page.add_init_script('''window.addEventListener('scroll', e => {
        window.__quietScroll = true;
        e.stopImmediatePropagation();
    }, {capture: true});''')
    requests = []
    page.on('request', lambda r: requests.append(parse_qs(urlsplit(r.url).query))
            if urlsplit(r.url).path == '/api/search' else None)
    page.reload()
    expect(rows).to_have_count(150)
    expect(page.locator('.htmx-added')).to_have_count(0)
    page.evaluate('new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))')
    assert page.evaluate('window.__quietScroll') is True
    assert [q['page'] for q in requests] == [['2'], ['3']]
    assert all(q['view'] == [view] and q['q'] == [SEARCH] for q in requests)
    assert rows.evaluate_all('rows => rows.map(r => r.dataset.itemId)') == catalogue
    expect(target).to_be_in_viewport()
    assert abs(page.evaluate('scrollY') - goal) <= 2
    assert abs(target.bounding_box()['y'] - top) <= 2


def test_delayed_reveal_after_failed_restore_waits_for_retry(authed_page, live_server, catalogue):
    page = authed_page
    page.goto(live_server['url'] + '/browse?sort=newest')
    rows = page.locator('#item-grid [data-item-id]')
    expect(rows).to_have_count(60)
    page.evaluate('scrollTo(0, document.documentElement.scrollHeight)')
    expect(rows).to_have_count(120)
    expect(page.locator('.htmx-added')).to_have_count(0)
    rows.nth(85).evaluate("el => el.scrollIntoView({block: 'center'})")
    requests = []

    def interrupt(route):
        requests.append(route.request.url)
        if len(requests) == 1:
            route.fulfill(status=503, body='Unavailable')
        else:
            route.continue_()

    page.route('**/api/search?*', interrupt)
    page.reload()
    notice = page.get_by_test_id('browse-search-error')
    expect(notice).to_be_visible()
    assert len(requests) == 1 and parse_qs(urlsplit(requests[0]).query)['page'] == ['2']
    # A scroll already queued before the 503 cannot stand in for Retry.
    page.evaluate('''() => {
        document.body.addEventListener('htmx:confirm', e => {
            document.body.dataset.revealBlocked = String(e.defaultPrevented);
        }, {once: true});
        htmx.trigger(document.getElementById('load-more'), 'revealed');
    }''')
    expect(page.locator('body')).to_have_attribute('data-reveal-blocked', 'true')
    expect(rows).to_have_count(60)
    assert len(requests) == 1
    notice.get_by_role('button', name='Retry').click()
    expect(rows).to_have_count(120)
    expect(notice).to_be_hidden()
    assert requests == [requests[0], requests[0]]
