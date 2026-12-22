"""Add music from local pressing fixtures and detached shop proposals."""

from contextlib import closing
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import _MUSIC_ID, _TAPE_IDS, live_db_connection, template_env

pytestmark = pytest.mark.e2e


def open_add(page, server, media='cassette', mode='add'):
    page.goto(server['url'] + '/add?mode=' + mode)
    page.select_option('#manual-media-type', media)
    panel = page.locator('#add-music-preview')
    expect(panel).to_be_visible()
    expect(page.locator('#add-search')).to_be_hidden()
    return panel, page.locator('form[hx-post="/api/items/manual"]')


@pytest.mark.parametrize('mode,width', [('add', 320), ('wishlist', 390)])
def test_music_preview_choose_second_cassette_edit_and_save(isolated_sort_session, mode, width):
    server, page = isolated_sort_session
    page.set_viewport_size({'width': width, 'height': 844})
    requests = []
    page.on('request', lambda request: requests.append(request) if request.method == 'POST' else None)
    panel, form = open_add(page, server, mode=mode)
    panel.locator('[name=query]').fill('Copper Orchard Hours')
    panel.locator('[name=artist]').fill('The Quiet Ferrymen')
    form.locator('[name=publisher]').fill('Local label')
    page.fill('#default-tags', 'Tape')
    assert not requests
    panel.locator('button[type=submit]').click()
    choices = panel.locator('[data-music-list] article')
    expect(choices).to_have_count(2)
    expect(choices.first).to_contain_text('US · 1993')
    expect(choices.last).to_contain_text('GB · 1994')
    expect(panel.locator('[data-use-music]')).to_have_count(0)
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    choices.last.locator('button').press('Enter')
    details = panel.locator('[data-music-details]')
    expect(details).to_contain_text('B2 · Lantern Song · 3:21')
    expect(details.locator('[data-copy-field=isbn]')).to_have_count(0)
    assert len(requests) == 2 and all(urlsplit(r.url).path == '/api/music/preview' for r in requests)
    assert parse_qs(requests[1].post_data)['query'] == ['https://musicbrainz.org/release/' + _TAPE_IDS[1]]
    expect(form.locator('[name=title]')).to_have_value('')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    details.locator('[data-copy-field=publisher]').uncheck()
    details.locator('[data-use-music]').click()
    expect(form.locator('[name=title]')).to_be_focused()
    expect(form.locator('[name=title]')).to_have_value('Copper Orchard Hours')
    expect(form.locator('[name=publisher]')).to_have_value('Local label')
    expect(form.locator('[name=authors]')).to_have_value('The Quiet Ferrymen')
    expect(form.locator('[name=publish_year]')).to_have_value('1994')
    expect(page.locator('#manual-media-type')).to_have_value('cassette')
    expect(page.locator('#manual-isbn')).to_have_value('')
    expect(page.locator('#scan-mode')).to_have_value(mode)
    expect(page.locator('#default-tags')).to_have_value('Tape')
    expect(details).to_be_empty()
    with closing(live_db_connection(server['data_dir'])) as db:
        assert not db.execute('SELECT id FROM items').fetchall()
        form.locator('[name=title]').fill('My cassette')
        form.locator('button[type=submit]').click()
        status = 'added' if mode == 'add' else 'wishlisted'
        expect(page.locator(f'[data-scan-status={status}] a')).to_have_text('My cassette')
        assert len(requests) == 3 and requests[-1].url.endswith('/api/items/manual')
        assert _TAPE_IDS[1].encode() not in requests[-1].post_data_buffer
        row, = db.execute('SELECT * FROM items').fetchall()
        assert row['title'] == 'My cassette' and row['media_type'] == 'cassette' and row['source'] == 'manual'
        assert row['publisher'] == 'Local label' and str(row['publish_year']) == '1994'
        assert not row['upc'] and not row['isbn'] and not row['cover_path'] and row['owned'] == int(mode == 'add')
        assert not db.execute('SELECT item_id FROM music_releases').fetchall()
        assert not db.execute('SELECT item_id FROM music_media').fetchall()
        if mode == 'wishlist':
            assert db.execute('SELECT wishlist FROM user_item_state WHERE item_id=?', (row['id'],)).fetchone()[0] == 1


def test_music_preview_conflict_cancel_and_unchecked_fields(authed_page, live_server):
    page = authed_page
    panel, form = open_add(page, live_server, 'cd')
    cover = form.locator('[name=cover]')
    cover.set_input_files({'name': 'my-photo.jpg', 'mimeType': 'image/jpeg', 'buffer': b'local file'})
    form.locator('[name=authors]').fill('My artist')
    page.fill('#manual-isbn', '085391163121')
    panel.locator('[name=source]').select_option('link')
    panel.locator('[name=link]').fill('https://musicbrainz.org/release/' + _MUSIC_ID)
    panel.locator('button[type=submit]').click()
    copy = panel.locator('[data-use-music]')
    expect(copy).to_be_visible()
    page.once('dialog', lambda dialog: dialog.dismiss())
    copy.click()
    expect(form.locator('[name=authors]')).to_have_value('My artist')
    panel.locator('[data-copy-field=authors]').uncheck()
    page.once('dialog', lambda dialog: dialog.dismiss())
    copy.click()
    expect(form.locator('[name=title]')).to_have_value('')
    expect(page.locator('#manual-isbn')).to_have_value('085391163121')
    panel.locator('[data-copy-field=isbn]').uncheck()
    copy.click()
    expect(form.locator('[name=title]')).to_have_value('Copper Orchard Hours')
    expect(form.locator('[name=authors]')).to_have_value('My artist')
    expect(page.locator('#manual-isbn')).to_have_value('085391163121')
    assert cover.evaluate('el => el.files[0].name') == 'my-photo.jpg'
    expect(page.locator('#scan-results')).to_be_empty()


def test_music_preview_shop_variant_selection_keeps_earlier_barcode(authed_page, live_server):
    from app.services import music_preview

    page = authed_page
    page.set_viewport_size({'width': 320, 'height': 800})
    panel, form = open_add(page, live_server)
    results = [music_preview._proposal({'title': 'Same title', 'sku': sku, 'label': label, 'barcode': code},
                                      'shop', 'cassette', False)
               for sku, label, code in [('RED', 'Red Records', '5050505050531'), ('BLUE', 'Blue Records', '085391163121')]]
    fragment = template_env().get_template('fragments/music_preview.html').render(
        proposals=results, provider='shop.example.test', search=False)
    page.route('**/api/music/preview', lambda route: route.fulfill(content_type='text/html', body=fragment))
    panel.locator('[name=source]').select_option('link')
    panel.locator('[name=link]').fill('https://shop.example.test/tapes?variant=blue')
    submit = panel.locator('button[type=submit]')
    submit.click()
    cards = panel.locator('article')
    expect(cards).to_have_count(2)
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    cards.first.locator('[data-use-music]').click()
    expect(page.locator('#manual-isbn')).to_have_value('5050505050531')
    expect(form.locator('[name=publisher]')).to_have_value('Red Records')
    submit.click()
    second = cards.filter(has_text='BLUE')
    second.locator('[data-copy-field=isbn]').uncheck()
    second.locator('[data-copy-field=title]').uncheck()
    second.locator('[data-copy-field=publisher]').uncheck()
    expect(second.locator('[data-use-music]')).to_be_disabled()
    second.locator('[data-copy-field=publisher]').check()
    page.once('dialog', lambda dialog: dialog.accept())
    second.locator('[data-use-music]').click()
    expect(form.locator('[name=publisher]')).to_have_value('Blue Records')
    expect(page.locator('#manual-isbn')).to_have_value('5050505050531')
    expect(page.locator('#scan-results')).to_be_empty()


@pytest.mark.parametrize('change', ['cancel', 'query', 'format', 'mode', 'source', 'competing'])
def test_music_preview_late_response_cannot_reopen_review(authed_page, live_server, change):
    page = authed_page
    panel, form = open_add(page, live_server)
    form.locator('[name=title]').fill('Kept')
    # A body already being decoded may still resolve after cancellation.
    page.evaluate('''() => {
        const original = window.fetch;
        window.held = [];
        window.fetch = (url, options) => {
            if (!String(url).endsWith('/api/music/preview')) return original(url, options);
            return Promise.resolve({ok: true, text: () => new Promise(resolve => {
                window.held.push({resolve, signal: options.signal});
            })});
        };
        window.deliver = (n, text) => window.held[n].resolve(`<div data-music-response>${text}</div>`);
    }''')
    query = panel.locator('[name=query]')
    query.fill('First')
    submit = panel.locator('button[type=submit]')
    submit.click()
    expect(panel).to_have_attribute('aria-busy', 'true')
    if change == 'cancel':
        panel.locator('[data-cancel-preview]').click()
        expect(query).to_be_focused()
    elif change == 'query':
        query.fill('Second')
        query.fill('First')
    elif change == 'format':
        page.select_option('#manual-media-type', 'book')
        page.select_option('#manual-media-type', 'cassette')
    elif change == 'mode':
        page.select_option('#scan-mode', 'wishlist')
    elif change == 'source':
        panel.locator('[name=source]').select_option('link')
    else:
        submit.click()
        page.evaluate('window.deliver(1, "Latest")')
        expect(panel.locator('[data-music-list]')).to_have_text('Latest')
    assert page.evaluate('window.held[0].signal.aborted')
    page.evaluate('window.deliver(0, "Stale")')
    expect(panel.locator('[data-music-list]')).to_have_text('Latest' if change == 'competing' else '')
    expect(form.locator('[name=title]')).to_have_value('Kept')
    expect(page.locator('#scan-results')).to_be_empty()


def test_music_preview_failed_link_correct_and_retry(authed_page, live_server):
    page = authed_page
    panel, form = open_add(page, live_server)
    panel.locator('[name=source]').select_option('link')
    form.locator('[name=publisher]').fill('Do not replace')
    link = panel.locator('[name=link]')
    link.fill('https://musicbrainz.org/release-group/' + _TAPE_IDS[0])
    link.press('Enter')
    expect(panel.locator('[role=alert]')).to_contain_text('Use an exact release link')
    link.fill('https://musicbrainz.org/release/' + _TAPE_IDS[0])
    expect(panel.locator('[data-music-details]')).to_be_empty()
    link.press('Enter')
    expect(panel.locator('[data-music-details]')).to_contain_text('A1 · Lantern Song')
    panel.locator('[data-cancel-preview]').click()
    expect(panel.locator('[data-music-details]')).to_be_empty()
    expect(link).to_be_focused()
    expect(form.locator('[name=publisher]')).to_have_value('Do not replace')
    expect(page.locator('#manual-media-type')).to_have_value('cassette')
    expect(page.locator('#scan-results')).to_be_empty()


def test_music_preview_late_details_keep_draft_caret(authed_page, live_server):
    page = authed_page
    panel, form = open_add(page, live_server)
    link = panel.locator('[name=link]')
    panel.locator('[name=source]').select_option('link')
    link.fill('https://musicbrainz.org/release/' + _TAPE_IDS[1])
    held = []
    page.route('**/api/music/preview', lambda route: held.append(route))
    with page.expect_request('**/api/music/preview'):
        link.press('Enter')
    title = form.locator('[name=title]')
    title.fill('My tape')
    title.press('ArrowLeft')
    held[0].continue_()
    expect(panel.locator('[data-music-details]')).to_contain_text('B2 · Lantern Song')
    expect(title).to_be_focused()
    assert title.evaluate('el => el.selectionStart') == 6
    page.keyboard.type('!')
    expect(title).to_have_value('My tap!e')
