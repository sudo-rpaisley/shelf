"""Conflicts, two editors and lost acknowledgements on the actual Add form."""
from contextlib import closing
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import insert_item, live_db_connection

pytestmark = pytest.mark.e2e
MANUAL = '**/api/items/manual'
FILE = {'name': 'selected.jpg', 'mimeType': 'image/jpeg', 'buffer': b'draft selection'}


def draft(page, server, code, *, wishlist=False):
    page.goto(server['url'] + '/add' + ('?mode=wishlist' if wishlist else ''))
    page.select_option('#manual-media-type', 'dvd')
    form = page.locator('form[hx-post="/api/items/manual"]')
    form.locator('[name=title]').fill('My correction')
    form.locator('[name=isbn]').fill(code)
    return form


def saved(server, item):
    with closing(live_db_connection(server['data_dir'])) as db:
        return dict(db.execute('SELECT * FROM items WHERE id=?', (item,)).fetchone())


def test_cancel_correct_then_promote_the_existing_wishlist_item(authed_page, live_server):
    page = authed_page
    code = '823715591041'
    item = insert_item(live_server['data_dir'], title='Wished edition', media_type='dvd',
                       upc='0' + code, owned=0, wishlisted=True, notes='Keep this')
    original = saved(live_server, item)
    form = draft(page, live_server, code)
    cover = form.locator('[name=cover]')
    cover.set_input_files(FILE)
    save = form.get_by_role('button', name='Save', exact=True)
    save.click()
    choice = form.locator('[data-add-match]')
    expect(choice).to_contain_text('Wished edition')
    expect(page.locator('#scan-results')).to_be_empty()
    choice.get_by_role('button', name='Cancel').press('Enter')
    expect(choice).to_have_count(0)
    expect(form.locator('[name=isbn]')).to_be_focused()
    expect(form.locator('[name=title]')).to_have_value('My correction')
    assert cover.evaluate('el => el.files[0].name') == FILE['name']
    save.click()
    expect(choice).to_be_visible()
    form.locator('[name=isbn]').fill('0' + code)
    form.locator('[name=isbn]').fill(code)
    expect(choice).to_have_count(0)
    assert saved(live_server, item) == original
    save.click()
    choice.get_by_role('button', name='Mark as owned').click()
    card = page.locator('[data-scan-status=promoted]')
    expect(card.locator('a')).to_have_text('Wished edition')
    expect(card.locator('[data-stored-ownership]')).to_have_text('Owned')
    row = saved(live_server, item)
    assert row['owned'] and row['notes'] == 'Keep this' and not row['cover_path']
    with closing(live_db_connection(live_server['data_dir'])) as db:
        assert db.execute('SELECT count(*) FROM item_copies WHERE item_id=?', (item,)).fetchone()[0] == 1
        assert db.execute('SELECT count(*) FROM scan_log WHERE item_id=?', (item,)).fetchone()[0] == 1


def test_restore_from_wishlist_shows_owned_item_and_keeps_a_duplicate_draft(authed_page, live_server):
    page = authed_page
    code = '823715591058'
    item = insert_item(live_server['data_dir'], title='Original film', media_type='dvd', upc='0' + code,
                       deleted_at='2026-12-18 12:34:56', owned=1)
    form = draft(page, live_server, code, wishlist=True)
    save = form.get_by_role('button', name='Save', exact=True)
    save.click()
    match = form.locator('[data-add-match]')
    expect(match).to_contain_text('Original film')
    assert saved(live_server, item)['deleted_at']
    match.get_by_role('button', name='Restore as owned').click()
    receipt = page.locator('[data-scan-status=restored]')
    expect(receipt.locator('a')).to_have_text('Original film')
    expect(receipt.locator('[data-stored-ownership]')).to_have_text('Owned')
    row = saved(live_server, item)
    assert row['deleted_at'] is None and row['owned'] == 1
    form.locator('[name=title]').fill('Correction to keep')
    form.locator('[name=isbn]').fill(code)
    form.locator('[name=cover]').set_input_files(FILE)
    save.click()
    expect(page.locator('[data-scan-status=duplicate] a')).to_have_text('Original film')
    expect(form.locator('[name=title]')).to_have_value('Correction to keep')
    assert form.locator('[name=cover]').evaluate('el => el.files[0].name') == FILE['name']
    assert saved(live_server, item) == row


def test_late_question_cannot_offer_a_changed_match(authed_page, live_server):
    page = authed_page
    code = '823715591065'
    item = insert_item(live_server['data_dir'], title='Delayed choice', media_type='dvd',
                       upc='0' + code, owned=0, wishlisted=True)
    form = draft(page, live_server, code)
    held = []

    def delay(route):
        held.append((route, route.fetch()))
        page.evaluate("document.body.dataset.intercepted = 'yes'")

    page.route(MANUAL, delay)
    form.evaluate('''form => form.addEventListener('htmx:afterRequest', () => {
        document.body.dataset.received = 'yes';
    }, {once:true})''')
    form.get_by_role('button', name='Save', exact=True).click()
    expect(page.locator('body')).to_have_attribute('data-intercepted', 'yes')
    form.locator('[name=title]').fill('New draft')
    route, response = held[0]
    assert 'data-add-match=' in response.text()
    route.fulfill(response=response)
    expect(page.locator('body')).to_have_attribute('data-received', 'yes')
    expect(form.locator('[data-add-match]')).to_have_count(0)
    expect(form.locator('[name=title]')).to_have_value('New draft')
    assert not saved(live_server, item)['owned']


def test_another_editor_changed_the_match_while_the_question_was_open(authed_page, live_server):
    page = authed_page
    code = '823715591072'
    item = insert_item(live_server['data_dir'], title='Before edit', media_type='dvd', upc='0' + code,
                       owned=0, wishlisted=True)
    form = draft(page, live_server, code)
    save = form.get_by_role('button', name='Save', exact=True)
    save.click()
    match = form.locator('[data-add-match]')
    expect(match).to_contain_text('Before edit')
    with closing(live_db_connection(live_server['data_dir'])) as db:
        db.execute('UPDATE items SET title=? WHERE id=?', ('Another editor', item))
        db.commit()
    match.get_by_role('button', name='Mark as owned').click()
    expect(form.locator('[data-add-error]')).to_contain_text('changed or expired')
    expect(form.locator('[name=title]')).to_have_value('My correction')
    assert not saved(live_server, item)['owned']
    save.click()
    expect(match).to_contain_text('Another editor')
    expect(page.locator('#scan-results')).to_be_empty()


def test_lost_receipt_needs_a_deliberate_retry_even_without_a_barcode(authed_page, live_server):
    page = authed_page
    form = draft(page, live_server, '')
    title = 'Lost acknowledgement'
    form.locator('[name=title]').fill(title)
    calls = []
    page.on('request', lambda r: calls.append(r.method) if urlsplit(r.url).path == '/api/items/manual' else None)

    def lose_reply(route):
        response = route.fetch()
        assert 'data-scan-status="added"' in response.text()
        route.fulfill(status=204)

    page.route(MANUAL, lose_reply, times=1)
    save = form.get_by_role('button', name='Save', exact=True)
    save.click()
    expect(form.locator('[data-add-error]')).to_contain_text('Check your library')
    prompts = []

    def cancel(dialog):
        prompts.append(dialog.message)
        dialog.dismiss()

    page.once('dialog', cancel)
    form.locator('[name=title]').press('Enter')
    assert len(prompts) == 1 and 'Save again?' in prompts[0]
    expect(form.locator('[name=title]')).to_have_value(title)
    with closing(live_db_connection(live_server['data_dir'])) as db:
        assert db.execute('SELECT count(*) FROM items WHERE title=?', (title,)).fetchone()[0] == 1
    assert calls == ['POST']
    # A deliberately different edition may have the same title but no barcode.
    form.locator('[name=publisher]').fill('Second publisher')
    page.once('dialog', lambda dialog: dialog.accept())
    save.click()
    expect(page.locator('[data-scan-status=added] a')).to_have_text(title)
    page.reload()
    assert calls == ['POST', 'POST']
    with closing(live_db_connection(live_server['data_dir'])) as db:
        rows = db.execute('SELECT publisher FROM items WHERE title=? ORDER BY id', (title,)).fetchall()
        assert len(rows) == 2 and not rows[0][0] and rows[1][0] == 'Second publisher'
