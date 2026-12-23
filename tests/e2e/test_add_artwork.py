"""Use the Add file input, real multipart saves and local image fixtures."""

from base64 import b64decode
from contextlib import closing

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import insert_item, live_db_connection

pytestmark = pytest.mark.e2e
MANUAL = '**/api/items/manual'
FIRST = {'name': 'cover.png', 'mimeType': 'image/png', 'buffer': b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAYAAAAGCAIAAABvrngfAAAAU0lEQVR4nA3IIRVEUQhAwY14NRbLwSHBfkMDGtCAdvtGzg8XXHHDAy/8'
    '+5FCKmlkkEW+aqGVNjrool+NMMoYE0wxr1ZYZY0NtthXJ5xyxgVX3PcHIc4v0X8zaP0AAAAASUVORK5CYII=')}
SECOND = {**FIRST, 'buffer': b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAkAAAAGCAIAAACepSOSAAAAcElEQVR4nA3JoRFEMQhAwV/i07GxDC6SWAwiNoM7SQd0d1m7HzrQiQq60'
    'I06etCL/j5sYBMTbGEbc+xgF3sXg5iEEIvYhBOHuMS7HOQkhVzkJp085CXf1aAmJdSiNuXUoS71rgc9aaEXvWmnD33p3x9Hg0qSTpBXGwAAAABJRU5ErkJggg==')}


def draft(server, page):
    page.add_init_script('''
        window.activePreviews = new Set();
        const create = URL.createObjectURL.bind(URL);
        const revoke = URL.revokeObjectURL.bind(URL);
        URL.createObjectURL = file => {
            const src = create(file);
            activePreviews.add(src);
            return src;
        };
        URL.revokeObjectURL = src => { activePreviews.delete(src); revoke(src); };
    ''')
    page.goto(server['url'] + '/add')
    form = page.locator('form[hx-post$="/api/items/manual"]')
    form.locator('[name=title]').fill('My own edition')
    return form, form.locator('[name=cover]'), form.locator('[data-cover-preview] img')


@pytest.mark.parametrize('width,lang,remove', [(320, 'en', 'Clear selected image'),
                                               (390, 'it', 'Cancella l’immagine selezionata'),
                                               (320, 'zh-CN', '清除所选图片')])
def test_add_artwork_local_preview_keyboard_and_reset(isolated_sort_session, width, lang, remove):
    server, page = isolated_sort_session
    page.set_viewport_size({'width': width, 'height': 800})
    page.set_extra_http_headers({'Accept-Language': lang})
    form, cover, image = draft(server, page)
    requests = []
    page.on('request', lambda r: requests.append(r.url) if r.method == 'POST' or r.resource_type == 'image' else None)
    cover.set_input_files(FIRST)
    expect(image).to_have_js_property('naturalWidth', 6)
    src = image.get_attribute('src')
    assert src.startswith('blob:') and image.get_attribute('alt')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    clear = form.get_by_role('button', name=remove, exact=True)
    clear.press('Enter')
    expect(cover).to_be_focused()
    expect(cover).to_have_value('')
    expect(image).to_have_count(0)
    assert not page.evaluate('activePreviews.size')
    cover.set_input_files(SECOND)
    expect(image).to_have_js_property('naturalWidth', 9)
    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide', {persisted:true}))")
    expect(image).to_have_count(0)
    assert not page.evaluate('activePreviews.size')
    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted:true}))")
    expect(image).to_have_js_property('naturalWidth', 9)
    form.evaluate('el => el.reset()')
    expect(image).to_have_count(0)
    expect(clear).to_have_count(0)
    assert not page.evaluate('activePreviews.size') and not [url for url in requests if not url.startswith('blob:')]


def test_add_artwork_reject_correct_and_open_saved_item(isolated_sort_session):
    server, page = isolated_sort_session
    form, cover, image = draft(server, page)
    save = form.locator('button[type=submit]')
    page.select_option('#manual-media-type', 'cd')
    cover.set_input_files({**FIRST, 'buffer': b'bad bytes' * 80})
    expect(form.locator('[data-preview-error]')).to_be_visible()
    assert not page.evaluate('activePreviews.size')
    save.click()
    expect(form.locator('[data-add-error]')).to_contain_text('10 MiB')
    expect(form.locator('[name=title]')).to_have_value('My own edition')
    assert cover.evaluate('el => el.files[0].size') == 720
    with closing(live_db_connection(server['data_dir'])) as db:
        assert not db.execute('SELECT id FROM items').fetchall()
        cover.set_input_files(FIRST)
        expect(image).to_have_js_property('naturalWidth', 6)
        expect(form.locator('[data-preview-error]')).to_be_hidden()
        save.click()
        receipt = page.locator('[data-scan-status=added]')
        expect(receipt.locator('[data-add-artwork]')).to_have_text('Cover saved.')
        expect(receipt.locator('img')).to_have_js_property('naturalWidth', 6)
        expect(cover).to_have_value('')
        expect(image).to_have_count(0)
        assert not page.evaluate('activePreviews.size')
        row, = db.execute('SELECT id,cover_path FROM items')
        assert (server['data_dir'] / row['cover_path']).read_bytes() == FIRST['buffer']
        receipt.get_by_role('link').click()
        expect(page.get_by_role('heading', name='My own edition')).to_be_visible()
        expect(page.get_by_test_id('music-artwork-controls')).to_be_visible()


def test_add_artwork_photo_selection_cancel_and_save(isolated_sort_session):
    server, page = isolated_sort_session
    page.add_init_script("if (!('capture' in HTMLInputElement.prototype)) Object.defineProperty(HTMLInputElement.prototype, 'capture', {value: ''})")
    form, cover, image = draft(server, page)
    cover.set_input_files(FIRST)
    expect(image).to_have_js_property('naturalWidth', 6)
    original = image.get_attribute('src')
    photo = form.get_by_role('button', name='Take photo')
    with page.expect_file_chooser() as cancelled:
        photo.press('Enter')
    cancelled.value.set_files([])
    expect(image).to_have_attribute('src', original)
    with page.expect_file_chooser() as taken:
        photo.press('Enter')
    assert taken.value.element.get_attribute('capture') == 'environment'
    taken.value.set_files(SECOND)
    expect(image).to_have_js_property('naturalWidth', 9)
    assert page.evaluate('src => !activePreviews.has(src) && activePreviews.size === 1', original)
    assert cover.evaluate('el => el.files.length') == 1
    with closing(live_db_connection(server['data_dir'])) as db:
        assert not db.execute('SELECT id FROM items').fetchall()
        form.locator('button[type=submit]').click()
        expect(page.locator('[data-add-artwork=saved]')).to_be_visible()
        row, = db.execute('SELECT cover_path FROM items')
        assert (server['data_dir'] / row['cover_path']).read_bytes() == SECOND['buffer']


def test_add_artwork_stale_image_callbacks_cannot_clear_replacement(isolated_sort_session):
    server, page = isolated_sort_session
    form, cover, image = draft(server, page)
    page.evaluate('''() => {
        const NativeImage = window.Image;
        window.Image = function () { return window.firstImage = new NativeImage(); };
        window.restoreImage = () => { window.Image = NativeImage; };
    }''')
    cover.set_input_files(FIRST)
    expect(image).to_have_js_property('naturalWidth', 6)
    page.evaluate('restoreImage()')
    cover.set_input_files(SECOND)
    expect(image).to_have_js_property('naturalWidth', 9)
    page.evaluate('firstImage.onerror(); firstImage.onload()')
    expect(image).to_have_js_property('naturalWidth', 9)
    expect(form.locator('[data-preview-error]')).to_be_hidden()
    assert page.evaluate('activePreviews.size') == 1


def test_add_artwork_duplicate_cancel_and_correct_choice(isolated_sort_session):
    server, page = isolated_sort_session
    insert_item(server['data_dir'], title='My copy', isbn=None, media_type='dvd', upc='0085391163121', owned=0, wishlisted=True)
    form, cover, image = draft(server, page)
    page.select_option('#manual-media-type', 'dvd')
    form.locator('[name=isbn]').fill('085391163121')
    cover.set_input_files(FIRST)
    expect(image).to_have_js_property('naturalWidth', 6)
    save = form.locator('button[type=submit]')
    save.click()
    form.locator('[data-cancel-match]').click()
    expect(image).to_have_js_property('naturalWidth', 6)
    save.click()
    expect(form.locator('[data-add-match]')).to_be_visible()
    form.locator('[data-clear-cover]').click()
    expect(form.locator('[data-add-match]')).to_have_count(0)
    expect(image).to_have_count(0)
    cover.set_input_files(SECOND)
    page.select_option('#scan-mode', 'wishlist')
    save.click()
    card = page.locator('[data-scan-status=duplicate]')
    expect(card.locator('[data-add-artwork]')).to_contain_text('The selected image was not applied.')
    expect(image).to_have_js_property('naturalWidth', 9)
    page.select_option('#scan-mode', 'add')
    save.click()
    form.locator('[data-accept-match]').click()
    expect(page.locator('[data-scan-status=promoted] [data-add-artwork]')).to_contain_text('No cover.')
    expect(image).to_have_count(0)
    assert not page.evaluate('activePreviews.size')


@pytest.mark.parametrize('replace', [True, False])
@pytest.mark.parametrize('response', ['added', 'refusal', 'unconfirmed'])
def test_add_artwork_late_acknowledgement(isolated_sort_session, replace, response):
    server, page = isolated_sort_session
    form, cover, image = draft(server, page)
    held = []
    page.route(MANUAL, lambda r: held.append(r))
    cover.set_input_files(FIRST)
    expect(image).to_have_js_property('naturalWidth', 6)
    with page.expect_request(MANUAL):
        form.locator('button[type=submit]').click()
    form.locator('[name=title]').fill('Next draft')
    if replace:
        cover.set_input_files(SECOND)
        expect(image).to_have_js_property('naturalWidth', 9)
    if response == 'added':
        held[0].fulfill(content_type='text/html', body=(
            '<div class="scan-result" data-scan-status="added" data-scan-item-id="1">Saved</div>'))
        expect(page.locator('#scan-results')).to_have_text('Saved')
    elif response == 'refusal':
        held[0].fulfill(status=404, headers={'X-Shelf-Add': 'saved'})
        expect(form.locator('[data-add-error]')).to_contain_text('Item saved.')
    else:
        held[0].fulfill(status=204)
        expect(form.locator('[data-add-error]')).to_contain_text('Save could not be confirmed.')
    expect(form.locator('[name=title]')).to_have_value('Next draft')
    if replace or response == 'unconfirmed':
        expect(image).to_have_js_property('naturalWidth', 9 if replace else 6)
        assert page.evaluate('activePreviews.size') == 1
    else:
        expect(image).to_have_count(0)
        assert not page.evaluate('activePreviews.size')
    assert len(held) == 1


@pytest.mark.parametrize('capture', ['photo', 'photo-first', 'barcode'])
@pytest.mark.parametrize('response', ['added', 'refusal'])
def test_add_artwork_receipt_preserves_open_capture(isolated_sort_session, capture, response):
    server, page = isolated_sort_session
    page.add_init_script("if (!('capture' in HTMLInputElement.prototype)) Object.defineProperty(HTMLInputElement.prototype, 'capture', {value: ''})")
    form, cover, image = draft(server, page)
    held = []
    page.route(MANUAL, lambda route: held.append(route))
    cover.set_input_files(FIRST)
    expect(image).to_have_js_property('naturalWidth', 6)
    with page.expect_request(MANUAL):
        form.locator('button[type=submit]').click()
    title = form.locator('[name=title]')
    if capture != 'photo-first':
        title.fill('Next draft')
    if capture == 'barcode':
        page.evaluate('''() => {
            window.createBarcodeScanner = options => {
                window.decodeNext = options.onDecode;
                return {engine: 'zxing', start: async () => {}, stop() { window.stoppedNext = true; }};
            };
        }''')
        page.locator('#add-camera').click()
        expect(page.locator('#add-preview')).to_be_visible()
    else:
        with page.expect_file_chooser() as opened:
            form.get_by_role('button', name='Take photo').press('Enter')
        chooser = opened.value
    if response == 'added':
        held[0].fulfill(content_type='text/html', body=(
            '<div class="scan-result" data-scan-status="added" data-scan-item-id="1">Saved</div>'))
        expect(page.locator('#scan-results')).to_have_text('Saved')
    else:
        held[0].fulfill(status=404, headers={'X-Shelf-Add': 'saved'})
        expect(form.locator('[data-add-error]')).to_contain_text('Item saved.')
    expect(title).to_have_value('' if capture == 'photo-first' else 'Next draft')
    expect(cover).to_have_value('')
    expect(image).to_have_count(0)
    assert not page.evaluate('activePreviews.size')
    if capture == 'barcode':
        expect(page.locator('#add-preview')).to_be_visible()
        assert not page.evaluate('window.stoppedNext')
        page.evaluate("decodeNext('085391163121')")
        expect(form.locator('[name=isbn]')).to_have_value('085391163121')
        assert page.evaluate('window.stoppedNext')
    else:
        assert chooser.element.evaluate('el => el.isConnected')
        chooser.set_files(SECOND)
        expect(image).to_have_js_property('naturalWidth', 9)
        assert cover.evaluate('el => el.files[0].size') == len(SECOND['buffer'])
    assert len(held) == 1
