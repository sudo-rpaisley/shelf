"""Real Add and Scan forms, local catalogue fixtures and the native manual writer."""

from contextlib import closing
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import (
    insert_item, insert_node_location, legacy_location_id, live_db_connection, template_env,
)

pytestmark = pytest.mark.e2e
MANUAL = 'form[hx-post="/api/items/manual"]'
TITLE = 'A & B: <i>caffè</i> "#3"'
FILE = {'name': 'my-cover.jpg', 'mimeType': 'image/jpeg', 'buffer': b'unsaved test selection'}


def _results(kind='book', *, review=True, isbn=None, title=TITLE):
    family = 'game' if kind in ('video_game', 'digital_game') else kind
    template = template_env().get_template(f'fragments/{family}_search_results.html')
    return template.render(media_type=kind, review_only=review, platform='ps5', results=[{
        'title': title, 'developer' if family == 'game' else 'authors': 'Taylor & Co',
        'publisher': 'Pine Press', 'publish_year': 2025,
        'isbn': isbn, 'series_name': 'New Leaf', 'igdb_id': 123, 'tmdb_id': 456,
    }])


def _requests(page):
    requests = []
    page.on('request', lambda r: requests.append((r.method, urlsplit(r.url).path)))
    return requests


def _choice(page, server, html, path='/add'):
    page.route('**/api/title-search*', lambda r: r.fulfill(content_type='text/html', body=html))
    page.goto(server['url'] + path)
    query = page.locator('#title-search-input')
    query.press_sequentially('Review me')
    if path.startswith('/add'):
        query.press('Enter')
    choice = page.locator('[data-review-add]')
    expect(choice).to_be_visible()
    return choice


@pytest.mark.parametrize('mode,kind', [('add', 'video_game'), ('wishlist', 'digital_game')])
def test_browse_search_review_correct_and_save(authed_page, live_server, kind, mode):
    page = authed_page
    page.set_viewport_size({'width': 390, 'height': 844})
    data = live_server['data_dir']
    flat = legacy_location_id(data, insert_node_location(data, 'Game shelf ' + mode))
    calls = _requests(page)
    page.goto(live_server['url'] + '/browse')
    page.get_by_test_id('browse-add').click()
    expect(page).to_have_url(live_server['url'] + '/add')
    page.select_option('#manual-media-type', kind)
    page.select_option('#platform', 'ps5')
    page.select_option('#scan-mode', mode)
    page.fill('#default-tags', 'Signed; Boxed')
    page.select_option('#default-reading-status', 'reading')
    form = page.locator(MANUAL)
    form.locator('[name=location_id]').select_option(str(flat))
    page.route('**/api/title-search*', lambda r: r.fulfill(content_type='text/html', body=_results(kind)))
    query = page.locator('#title-search-input')
    query.press_sequentially('C++ & Thé #3')
    assert ('GET', '/api/title-search') not in calls
    with page.expect_request('**/api/title-search*') as lookup:
        page.locator('#add-search button').click()
    assert parse_qs(urlsplit(lookup.value.url).query) == {
        'q': ['C++ & Thé #3'], 'media_type': [kind], 'review': ['true'], 'platform': ['ps5'],
    }
    page.locator('[data-review-add]').click()
    expect(form.locator('[name=title]')).to_have_value(TITLE)
    expect(form.locator('[name=publisher]')).to_have_value('Pine Press')
    expect(form.locator('[name=series_name]')).to_have_value('New Leaf')
    expect(form.locator('[name=publish_year]')).to_have_value('2025')
    expect(form.locator('[name=authors]')).to_have_value('Taylor & Co')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    assert not any(method == 'POST' for method, _ in calls)
    title = 'Corrected edition ' + mode
    form.locator('[name=title]').fill(title)
    page.fill('#manual-isbn', '9780306406158')
    form.locator('[name=cover]').set_input_files(FILE)
    form.locator('button[type=submit]').click()
    expect(form.locator('[data-add-error]')).to_have_text('Invalid ISBN')
    expect(form.locator('[name=title]')).to_have_value(title)
    expect(form.locator('[name=location_id]')).to_have_value(str(flat))
    expect(page.locator('#manual-isbn')).to_have_value('9780306406158')
    expect(page.locator('#default-tags')).to_have_value('Signed; Boxed')
    expect(page.locator('#manual-media-type')).to_have_value(kind)
    expect(page.locator('#platform')).to_have_value('ps5')
    expect(page.locator('#scan-mode')).to_have_value(mode)
    expect(page.locator('#default-reading-status')).to_have_value('reading')
    expect(query).to_have_value('C++ & Thé #3')
    assert form.locator('[name=cover]').evaluate('el => el.files[0].name') == FILE['name']
    expect(page.locator('#scan-results .scan-result')).to_have_count(0)
    with closing(live_db_connection(data)) as db:
        assert not db.execute('SELECT id FROM items WHERE title=?', (title,)).fetchall()
    form.locator('[name=cover]').set_input_files([])
    page.fill('#manual-isbn', '')
    form.locator('button[type=submit]').click()
    receipt = page.locator('#scan-results .scan-result')
    expect(receipt).to_have_attribute('data-scan-status', 'added' if mode == 'add' else 'wishlisted')
    expect(receipt.locator('a')).to_have_text(title)
    expect(form.locator('[data-add-error]')).to_be_hidden()
    expect(form.locator('[name=title]')).to_have_value('')
    assert [path for verb, path in calls if verb == 'POST'] == ['/api/items/manual'] * 2
    with closing(live_db_connection(data)) as db:
        row, = db.execute('SELECT * FROM items WHERE title=?', (title,)).fetchall()
        assert row['media_type'] == kind and row['owned'] == int(mode == 'add')
        assert row['location_id'] == flat and row['platform'] == 'ps5' and row['source'] == 'manual'
        assert row['reading_status'] is None
        state, = db.execute('SELECT reading_status, wishlist FROM user_item_state WHERE item_id=?', (row['id'],)).fetchall()
        assert state['reading_status'] == 'reading' and state['wishlist'] == int(mode == 'wishlist')
        assert {r[0] for r in db.execute('SELECT name FROM tags JOIN item_tags ON tags.id=item_tags.tag_id WHERE item_id=?',
                                         (row['id'],))} == {'Signed', 'Boxed'}


def test_reviewing_a_work_without_isbn_allows_a_deliberate_replacement(authed_page, live_server):
    page = authed_page
    choice = _choice(page, live_server, _results(isbn='9780306406157'))
    choice.click()
    expect(page.locator('#manual-isbn')).to_have_value('9780306406157')
    title = page.locator(MANUAL + ' [name=title]')
    title.fill('My correction')
    page.unroute('**/api/title-search*')
    page.route('**/api/title-search*', lambda r: r.fulfill(content_type='text/html', body=_results(title='Work only')))
    page.fill('#title-search-input', 'Work only')
    page.locator('#add-search button').click()
    page.once('dialog', lambda dialog: dialog.dismiss())
    choice.click()
    expect(title).to_have_value('My correction')
    expect(page.locator('#manual-isbn')).to_have_value('9780306406157')
    page.once('dialog', lambda dialog: dialog.accept())
    choice.click()
    expect(title).to_have_value('Work only')
    expect(page.locator('#manual-isbn')).to_have_value('')
    expect(page.locator('#scan-results .scan-result')).to_have_count(0)


@pytest.mark.parametrize('change', ['query', 'format', 'platform'])
def test_late_read_cannot_offer_a_stale_candidate(authed_page, live_server, change):
    page = authed_page
    held = []
    page.route('**/api/title-search*', lambda r: held.append(r))
    page.goto(live_server['url'] + '/add')
    page.select_option('#manual-media-type', 'video_game')
    page.fill('#title-search-input', 'First')
    page.evaluate('''document.body.addEventListener('htmx:afterRequest', () => {
        document.body.dataset.completed = 'yes';
    }, {once: true})''')
    with page.expect_request('**/api/title-search*'):
        page.locator('#add-search button').click()
    if change == 'format':
        page.select_option('#manual-media-type', 'cassette')
        expect(page.locator('#add-search')).to_be_hidden()
    elif change == 'platform':
        page.select_option('#platform', 'ps5')
    else:
        page.fill('#title-search-input', 'Second')
        page.fill('#title-search-input', 'First')
    held[0].fulfill(content_type='text/html', body=_results('video_game'))
    expect(page.locator('body')).to_have_attribute('data-completed', 'yes')
    expect(page.locator('#title-search-results')).to_be_empty()


def test_scan_quick_refusal_keeps_choices_for_manual_review(authed_page, live_server):
    page = authed_page
    choice = _choice(page, live_server, _results(review=False, isbn='9780306406158'), '/scan?mode=add')
    page.locator('#title-search-results [type=submit]').click()
    expect(page.locator('#scan-results .scan-result').first).to_have_attribute('data-scan-status', 'error')
    expect(page.locator('#title-search-input')).to_have_value('Review me')
    choice.click()
    expect(page.locator('#manual-isbn')).to_be_visible()
    expect(page.locator('#manual-isbn')).to_have_value('9780306406158')
    expect(page.locator('[data-manual-host=panel] [name=title]')).to_have_value(TITLE)


def test_scan_wishlist_search_passes_the_destination_and_digital_platform(authed_page, live_server):
    page = authed_page
    page.route('**/api/title-search*', lambda route: route.fulfill(content_type='text/html', body=_results('digital_game')))
    page.goto(live_server['url'] + '/scan')
    page.get_by_role('main').get_by_role('button', name='Wishlist', exact=True).click()
    page.select_option('#media-type', 'digital_game')
    expect(page.locator('#platform')).to_be_visible()
    page.select_option('#platform', 'ps5')
    with page.expect_request('**/api/title-search*') as lookup:
        page.locator('#title-search-input').press_sequentially('New game')
    assert parse_qs(urlsplit(lookup.value.url).query, keep_blank_values=True) == {
        'q': ['New game'], 'media_type': ['digital_game'], 'platform': ['ps5'], 'mode': ['wishlist'],
    }
    page.locator('[data-review-add]').click()
    panel = page.locator('[data-manual-host=panel]')
    expect(panel.locator('[name=platform]')).to_have_value('ps5')
    expect(panel.locator('[name=media_type]')).to_have_value('digital_game')
    expect(panel.locator('button[type=submit]')).to_have_accessible_name('Add to Wishlist')


def test_scanned_miss_keeps_the_real_card_file_and_wishlist_on_refusal(authed_page, live_server):
    page = authed_page
    page.goto(live_server['url'] + '/scan')
    page.get_by_role('main').get_by_role('button', name='Wishlist', exact=True).click()
    page.select_option('#media-type', 'dvd')
    # A dedicated UPC for the stub's empty-list response. The recorded 400
    # fixtures must stay available for later repeated-miss checks.
    page.fill('#isbn-input', '823715591027')
    page.press('#isbn-input', 'Enter')
    card = page.locator('.scan-result[data-scan-status=not_found]')
    expect(card).to_have_count(1)
    card.locator('[name=title]').fill('   ')
    card.locator('[name=publisher]').fill('Handwritten label')
    card.locator('[name=cover]').set_input_files(FILE)
    card.locator('[type=submit]').click()
    expect(card.locator('[data-add-error]')).to_have_text('Title is required')
    expect(card.locator('[name=publisher]')).to_have_value('Handwritten label')
    expect(card.locator('[name=isbn]')).to_have_value('823715591027')
    assert card.locator('[name=cover]').evaluate('el => el.files[0].name') == FILE['name']
    card.locator('[name=cover]').set_input_files([])
    card.locator('[name=title]').fill('Wishlist correction')
    card.locator('[type=submit]').click()
    expect(card).to_have_count(0)
    expect(page.locator('#scan-results .scan-result').first).to_have_attribute('data-scan-status', 'wishlisted')
    with closing(live_db_connection(live_server['data_dir'])) as db:
        row, = db.execute('SELECT upc, owned FROM items WHERE title=?', ('Wishlist correction',)).fetchall()
        assert row['upc'] == '0823715591027' and row['owned'] == 0


@pytest.mark.parametrize('outcome', ['added', 'unconfirmed'])
def test_pending_save_keeps_later_edits_and_cannot_queue_another_write(authed_page, live_server, outcome):
    page = authed_page
    held = []
    page.route('**/api/items/manual', lambda route: held.append(route))
    page.goto(live_server['url'] + '/add')
    form = page.locator(MANUAL)
    title = form.locator('[name=title]')
    title.fill('Previous draft')
    with page.expect_request('**/api/items/manual'):
        form.locator('button[type=submit]').click()
    title.fill('Newer work')
    form.locator('[name=cover]').set_input_files(FILE)
    form.evaluate('form => form.requestSubmit()')
    if outcome == 'added':
        held[0].fulfill(content_type='text/html', body=(
            '<div class="scan-result" data-scan-status="added" data-scan-item-id="1">Previous draft</div>'
        ))
        expect(page.locator('#scan-results')).to_have_text('Previous draft')
    else:
        held[0].fulfill(status=204)
        expect(form.locator('[data-add-error]')).to_have_text('Save could not be confirmed. Check your library before trying again.')
    expect(title).to_have_value('Newer work')
    assert form.locator('[name=cover]').evaluate('el => el.files[0].name') == FILE['name']
    expect(form.locator('button[type=submit]')).to_be_enabled()
    assert len(held) == 1


def test_late_copy_does_not_overwrite_a_newer_correction(authed_page, live_server):
    page = authed_page
    insert_item(live_server['data_dir'], title='Copyable story', authors='Original author')
    held = []
    page.route('**/api/items/*/copy-template', lambda r: held.append(r))
    page.goto(live_server['url'] + '/add')
    page.locator('input[placeholder^="Copy from"]').fill('Copyable')
    with page.expect_request('**/api/items/*/copy-template'):
        page.locator(MANUAL).get_by_role('button', name='Copyable story', exact=False).click()
    author = page.locator(MANUAL + ' [name=authors]')
    author.fill('Corrected author')
    with page.expect_response('**/api/items/*/copy-template') as response:
        held[0].continue_()
    assert response.value.json()['authors'] == 'Original author'
    page.evaluate('new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))')
    expect(author).to_have_value('Corrected author')


def test_capture_and_keyboard_scanner_never_submit_or_overwrite_edits(authed_page, live_server):
    page = authed_page
    calls = _requests(page)
    page.goto(live_server['url'] + '/add')
    # Deliver already confirmed decodes at the shared engine's public seam.
    page.evaluate('''() => {
        window.captures = [];
        window.createBarcodeScanner = options => {
            const attempt = {decode: options.onDecode, stopped: false};
            captures.push(attempt);
            return {engine:'zxing', start: async () => {}, stop: async () => { attempt.stopped = true; }};
        };
    }''')
    page.fill(MANUAL + ' [name=title]', 'Draft with a title')
    button = page.locator('#add-camera')
    button.click()
    page.fill('#manual-isbn', 'newer')
    page.evaluate("captures[0].decode('late')")
    expect(page.locator('#manual-isbn')).to_have_value('newer')
    page.fill('#manual-isbn', '')
    button.click()
    page.evaluate("captures[0].decode('stale'); captures[1].decode('085391163121')")
    expect(page.locator('#manual-isbn')).to_have_value('085391163121')
    page.press('#manual-isbn', 'Enter')
    assert page.evaluate('captures.length === 2 && captures.every(a => a.stopped)')
    assert not any(method == 'POST' or path == '/api/title-search' for method, path in calls)
    expect(page.locator('#scan-results')).to_be_empty()


def test_enter_in_copy_picker_does_not_submit_but_suggestion_accepts_enter(authed_page, live_server):
    page = authed_page
    insert_item(live_server['data_dir'], title='Keyboard model', authors='Copied credit')
    calls = _requests(page)
    page.route('**/api/items/manual', lambda route: route.fulfill(status=204))
    page.goto(live_server['url'] + '/add')
    form = page.locator(MANUAL)
    form.locator('[name=title]').fill('Draft, not ready')
    picker = form.locator('[data-copy-query]')
    picker.fill('Keyboard model')
    suggestion = form.get_by_role('button', name='Keyboard model Copied credit')
    expect(suggestion).to_be_visible()
    picker.press('Enter')
    suggestion.press('Enter')
    expect(form.locator('[name=authors]')).to_have_value('Copied credit')
    expect(form.locator('[name=title]')).to_have_value('Draft, not ready')
    assert not any(method == 'POST' for method, _ in calls)


@pytest.mark.parametrize('path', ['/add', '/scan?add=manual'])
def test_submitted_cover_is_cleared_without_losing_the_next_search(authed_page, live_server, path):
    page = authed_page
    held = []
    page.route('**/api/items/manual', lambda route: held.append(route))
    page.route('**/api/title-search*', lambda r: r.fulfill(content_type='text/html', body=_results()))
    page.goto(live_server['url'] + path)
    form = page.locator('[data-manual-host=panel]').locator(MANUAL)
    title = form.locator('[name=title]')
    cover = form.locator('[name=cover]')
    title.fill('First volume')
    cover.set_input_files(FILE)
    with page.expect_request('**/api/items/manual'):
        form.locator('button[type=submit]').click()
    query = page.locator('#title-search-input')
    query.press_sequentially('Second volume')
    if path == '/add':
        query.press('Enter')
    review = page.locator('[data-review-add]')
    expect(review).to_be_visible()
    held[0].fulfill(content_type='text/html', body=(
        '<div class="scan-result" data-scan-status="added" data-scan-item-id="88801">First volume</div>'
    ))
    expect(page.locator('[data-scan-item-id="88801"]')).to_have_text('First volume')
    expect(title).to_have_value('')
    expect(query).to_have_value('Second volume')
    expect(cover).to_have_value('')
    review.click()
    expect(title).to_have_value(TITLE)
    assert cover.evaluate('el => el.files.length') == 0
    assert len(held) == 1


@pytest.mark.parametrize('new_cover', [False, True])
def test_previous_receipt_only_clears_its_own_file_after_review(authed_page, live_server, new_cover):
    page = authed_page
    held = []
    page.route('**/api/items/manual', lambda route: held.append(route))
    choice = _choice(page, live_server, _results(title='Next edition'))
    form = page.locator(MANUAL)
    title = form.locator('[name=title]')
    cover = form.locator('[name=cover]')
    title.fill('Submitted edition')
    cover.set_input_files(FILE)
    with page.expect_request('**/api/items/manual'):
        form.locator('button[type=submit]').click()
    page.once('dialog', lambda dialog: dialog.accept())
    choice.click()
    expect(title).to_have_value('Next edition')
    if new_cover:
        # Different image, same filename: compare the selected file itself.
        cover.set_input_files({**FILE, 'buffer': b'next edition image'})
    held[0].fulfill(content_type='text/html', body=(
        '<div class="scan-result" data-scan-status="added" data-scan-item-id="88803">Submitted edition</div>'
    ))
    expect(page.locator('[data-scan-item-id="88803"]')).to_have_text('Submitted edition')
    expect(title).to_have_value('Next edition')
    assert cover.evaluate('el => el.files.length') == int(new_cover)
    if new_cover:
        assert cover.evaluate('el => el.files[0].text()') == 'next edition image'
    assert len(held) == 1


def test_save_finishes_between_changing_format_and_reviewing_next_result(authed_page, live_server):
    page = authed_page
    held = []
    page.route('**/api/items/manual', lambda route: held.append(route))
    page.route('**/api/title-search*', lambda r: r.fulfill(
        content_type='text/html', body=_results('dvd', title='Film adaptation')))
    page.goto(live_server['url'] + '/add')
    form = page.locator(MANUAL)
    title = form.locator('[name=title]')
    cover = form.locator('[name=cover]')
    title.fill('Original novel')
    cover.set_input_files(FILE)
    with page.expect_request('**/api/items/manual'):
        form.locator('button[type=submit]').click()
    page.select_option('#manual-media-type', 'dvd')
    query = page.locator('#title-search-input')
    query.fill('Adaptation')
    query.press('Enter')
    review = page.locator('[data-review-add]')
    expect(review).to_be_visible()
    assert cover.evaluate('el => el.files[0].name') == FILE['name']
    held[0].fulfill(content_type='text/html', body=(
        '<div class="scan-result" data-scan-status="added" data-scan-item-id="88804">Original novel</div>'
    ))
    expect(page.locator('[data-scan-item-id="88804"]')).to_have_text('Original novel')
    expect(cover).to_have_value('')
    expect(query).to_have_value('Adaptation')
    expect(page.locator('#manual-media-type')).to_have_value('dvd')
    page.once('dialog', lambda dialog: dialog.accept())
    review.click()
    expect(title).to_have_value('Film adaptation')
    assert cover.evaluate('el => el.files.length') == 0
    assert len(held) == 1


def test_wishlist_music_stays_in_the_manual_wishlist_flow(authed_page, live_server):
    page = authed_page
    page.goto(live_server['url'] + '/add?mode=wishlist')
    expect(page.locator('[data-collection-actions]')).to_be_hidden()
    page.select_option('#scan-mode', 'add')
    expect(page.locator('[data-collection-actions]')).to_be_visible()
    page.select_option('#scan-mode', 'wishlist')
    expect(page.locator('[data-collection-actions]')).to_be_hidden()
    page.goto(live_server['url'] + '/scan?mode=add')
    page.select_option('#media-type', 'cd')
    expect(page.locator('#scan-add-music')).to_be_visible()
    page.get_by_role('main').get_by_role('button', name='Wishlist', exact=True).click()
    expect(page.locator('#scan-add-music')).to_be_hidden()
    page.locator('#scan-music').get_by_role('button', name='Add to Wishlist').click()
    panel = page.locator('[data-manual-host=panel]')
    expect(panel.locator('#manual-media-type')).to_have_value('cd')
    panel.locator('[name=title]').fill('Disc wanted')
    panel.get_by_role('button', name='Add to Wishlist').click()
    receipt = page.locator('#scan-results .scan-result').filter(has_text='Disc wanted')
    expect(receipt).to_have_attribute('data-scan-status', 'wishlisted')
    with closing(live_db_connection(live_server['data_dir'])) as db:
        row, = db.execute('SELECT id, media_type, owned FROM items WHERE title=?', ('Disc wanted',)).fetchall()
        assert row['media_type'] == 'cd' and row['owned'] == 0
        assert db.execute('SELECT wishlist FROM user_item_state WHERE item_id=?', (row['id'],)).fetchone()[0] == 1
        assert db.execute('SELECT 1 FROM list_items li JOIN lists l ON li.list_id=l.id WHERE li.item_id=? AND l.slug=?',
                          (row['id'], 'wishlist')).fetchone()


def test_scan_platform_change_rejects_late_results_and_allows_the_same_title(authed_page, live_server):
    page = authed_page
    held = []

    def respond(route):
        # A request event can precede its route callback. Only the first
        # response needs delaying; serve both retries as they arrive.
        held.append(route)
        params = parse_qs(urlsplit(route.request.url).query)
        if params.get('platform') == ['ps5']:
            page.evaluate("document.body.dataset.heldSearch = 'yes'")
            return
        title = 'PC choice' if params.get('platform') == ['pc'] else 'All platforms'
        route.fulfill(content_type='text/html', body=_results('video_game', title=title))

    page.route('**/api/title-search*', respond)
    page.goto(live_server['url'] + '/scan?mode=add')
    page.select_option('#media-type', 'video_game')
    page.select_option('#platform', 'ps5')
    query = page.locator('#title-search-input')
    with page.expect_request('**/api/title-search*'):
        query.press_sequentially('Same title')
    expect(page.locator('body')).to_have_attribute('data-held-search', 'yes')
    page.select_option('#platform', 'pc')
    page.evaluate('''document.querySelector('#title-search-input').addEventListener(
        'htmx:afterRequest', () => { document.body.dataset.finishedSearch = 'yes'; }, {once: true})''')
    held[0].fulfill(content_type='text/html', body=_results('video_game', title='Old choice'))
    expect(page.locator('body')).to_have_attribute('data-finished-search', 'yes')
    expect(page.locator('#title-search-results')).to_be_empty()
    with page.expect_request('**/api/title-search*') as pc:
        query.press('Enter')
    assert parse_qs(urlsplit(pc.value.url).query)['platform'] == ['pc']
    expect(page.locator('#title-search-results')).to_contain_text('PC choice')
    page.select_option('#platform', '')
    expect(page.locator('#title-search-results')).to_be_empty()
    with page.expect_request('**/api/title-search*') as any_platform:
        page.locator('#scan-title-submit').click()
    assert 'platform' not in parse_qs(urlsplit(any_platform.value.url).query)
    expect(page.locator('#title-search-results')).to_contain_text('All platforms')
    expect(query).to_have_value('Same title')
    assert len(held) == 3
    assert all(parse_qs(urlsplit(r.request.url).query)['q'] == ['Same title'] for r in held)


@pytest.mark.parametrize('origin', ['review', 'miss'])
def test_scan_game_keeps_custom_platform_through_save(authed_page, live_server, origin):
    page = authed_page
    slug = 'handheld' + origin
    title = 'Game for ' + slug
    with closing(live_db_connection(live_server['data_dir'])) as db:
        db.execute('INSERT INTO game_platforms (slug, name) VALUES (?, ?)', (slug, 'Handheld & ' + origin))
        db.commit()
    page.goto(live_server['url'] + '/scan?mode=add')
    page.select_option('#media-type', 'video_game')
    page.select_option('#platform', slug)
    if origin == 'review':
        page.route('**/api/title-search*', lambda r: r.fulfill(content_type='text/html', body=_results('video_game')))
        page.locator('#title-search-input').press_sequentially('Custom game')
        page.locator('[data-review-add]').click()
        form = page.locator('[data-manual-host=panel] form')
    else:
        page.fill('#isbn-input', '823715591034')
        page.press('#isbn-input', 'Enter')
        form = page.locator('.scan-result[data-scan-status=not_found] form')
    expect(form.locator('[name=platform]')).to_have_value(slug)
    form.locator('[name=title]').fill(title)
    form.locator('button[type=submit]').click()
    expect(page.locator('#scan-results .scan-result').filter(has_text=title)).to_have_attribute('data-scan-status', 'added')
    with closing(live_db_connection(live_server['data_dir'])) as db:
        row, = db.execute('SELECT platform, media_type FROM items WHERE title=?', (title,)).fetchall()
        assert row['platform'] == slug and row['media_type'] == 'video_game'
    if origin == 'review':
        expect(form.locator('[name=title]')).to_have_value('')
        expect(form.locator('[name=media_type]')).to_have_value('video_game')
        expect(form.locator('[name=platform]')).to_have_value(slug)


def test_quick_add_only_clears_the_search_for_its_own_receipt(authed_page, live_server):
    page = authed_page
    page.route('**/api/title-search*', lambda r: r.fulfill(content_type='text/html', body=_results('video_game', review=False)))
    replies = iter([
        '<div class="scan-result" data-scan-status="added" data-scan-item-id="88802">Earlier game</div>',
        '<p>IGDB not configured.</p>',
    ])
    page.route('**/api/games/add', lambda r: r.fulfill(content_type='text/html', body=next(replies)))
    page.goto(live_server['url'] + '/scan?mode=add')
    page.select_option('#media-type', 'video_game')
    query = page.locator('#title-search-input')
    action = page.locator('#title-search-results [type=submit]')
    query.press_sequentially('First game')
    action.click()
    expect(page.locator('#scan-results')).to_contain_text('Earlier game')
    expect(query).to_have_value('')
    query.press_sequentially('Next game')
    action.click()
    expect(page.locator('#scan-results')).to_contain_text('IGDB not configured.')
    expect(query).to_have_value('Next game')
    expect(page.locator('[data-review-add]')).to_be_visible()
