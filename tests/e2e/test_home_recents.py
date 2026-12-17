"""Exercise the actual Home row, including the inert HTML fallback."""

from contextlib import closing

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import assert_page_clean, attach_page_guard, insert_item, live_db_connection

pytestmark = pytest.mark.e2e


@pytest.fixture(scope='module')
def additions(live_server, setup_admin):
    from app.services import author_index

    data = live_server['data_dir']
    ids = [insert_item(data, title=f'Addition {n}', created_at='2026-01-01 00:00:00',
                       authors='Chris Reed' if n == 25 else None, media_type='vinyl' if n == 25 else 'book',
                       wishlisted=n == 9) for n in range(26)]
    with closing(live_db_connection(data)) as db:
        author_index.reindex_item(db, ids[-1], 'Chris Reed')
        db.commit()
    return [str(i) for i in ids[::-1]]


def _login(page, url, admin):
    page.goto(url + '/login')
    page.fill('input[name=username]', admin['username'])
    page.fill('input[name=password]', admin['password'])
    page.click('button[type=submit]')
    page.wait_for_url(url + '/')
    page.wait_for_load_state('networkidle')


@pytest.mark.parametrize('width,touch', [(320, True), (1366, False)])
def test_navigate_the_whole_recent_row(live_server, setup_admin, additions, browser, width, touch):
    ctx = browser.new_context(viewport={'width': width, 'height': 900}, has_touch=touch)
    page = attach_page_guard(ctx.new_page())
    try:
        url = live_server['url']
        _login(page, url, setup_admin)
        row = page.get_by_test_id('home-recent-items')
        items = row.locator('[data-recent-item]')
        expect(items).to_have_count(24)
        assert items.evaluate_all('nodes => nodes.map(n => n.dataset.recentItem)') == additions[:24]
        expect(items.nth(16).get_by_text('Wishlist', exact=True)).to_be_visible()
        assert row.evaluate('''el => el.scrollLeft === 0 && document.documentElement.scrollWidth <= innerWidth
            && [...el.children].every(li => li.offsetTop === el.children[0].offsetTop)''')
        for i, ratio in ((0, 1), (1, 1.5)):
            art = items.nth(i).locator('.cover-card').bounding_box()
            assert art and art['height'] == pytest.approx(ratio * art['width'], abs=0.25, rel=0)
        previous = page.get_by_role('button', name='Previous recently added items')
        forward = page.get_by_role('button', name='Next recently added items')
        expect(previous).to_have_attribute('aria-disabled', 'true')
        expect(forward).to_have_attribute('aria-disabled', 'false')
        requests = []
        page.on('request', lambda request: requests.append(request.url))
        for control in (forward, previous):
            for _ in range(25):
                if control.get_attribute('aria-disabled') == 'true':
                    break
                if touch:
                    control.tap()
                else:
                    control.press('Enter')
                    expect(control).to_be_focused()
            expect(control).to_have_attribute('aria-disabled', 'true')
            if control is forward:
                expect(row.locator('[data-recent-terminal] a')).to_be_in_viewport(ratio=1)
                expect(previous).to_have_attribute('aria-disabled', 'false')
            else:
                assert row.evaluate('el => el.scrollLeft') == 0
        assert requests == []
        if touch:
            items.first.get_by_role('link', name='Chris Reed').tap()
            expect(page.locator('[data-browse-cover-size] a[data-item-id]')).to_have_count(1)
            expect(page.locator('[data-browse-cover-size] a[data-item-id]')).to_have_attribute('data-item-id', additions[0])
        else:
            row.locator('[data-recent-terminal] a').press('Enter')
            expect(page).to_have_url(url + '/browse?sort=recent')
            expect(page.get_by_test_id('sort-control')).to_have_value('recent')
            cards = page.locator('[data-browse-cover-size] a[data-item-id]')
            expect(cards).to_have_count(26)
            assert cards.evaluate_all('nodes => nodes.map(n => n.dataset.itemId)') == additions
        assert_page_clean(page)
    finally:
        ctx.close()


@pytest.mark.parametrize('javascript', [False, True])
def test_recent_row_without_script_or_with_invalid_buffer(live_server, setup_admin, additions, browser, javascript):
    ctx = browser.new_context(java_script_enabled=javascript)
    page = attach_page_guard(ctx.new_page())
    try:
        url = live_server['url']
        _login(page, url, setup_admin)
        if javascript:
            def mismatch(route):
                response = route.fetch()
                body = response.text().replace('data-recent-total="24"', 'data-recent-total="23"')
                route.fulfill(response=response, body=body)

            page.route(url + '/', mismatch)
            page.goto(url + '/')
            expect(page.locator('template[data-recent-overflow]')).to_have_attribute('data-recent-total', '23')
        row = page.get_by_test_id('home-recent-items')
        items = row.locator('[data-recent-item]')
        expect(items).to_have_count(8)
        assert items.evaluate_all('nodes => nodes.map(n => n.dataset.recentItem)') == additions[:8]
        expect(page.locator('[data-recent-action]:visible')).to_have_count(0)
        row.locator('[data-recent-terminal] a').click()
        expect(page).to_have_url(url + '/browse?sort=recent')
        assert_page_clean(page)
    finally:
        ctx.close()
