"""Use a fresh catalogue for each multi-library editor session."""
from contextlib import closing

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import (
    _run_setup_wizard, assert_page_clean, attach_page_guard, insert_item, live_db_connection,
)

pytestmark = pytest.mark.e2e


@pytest.fixture
def editor(server_factory, browser):
    from app.auth import hash_password
    from app.services import libraries

    server = server_factory()
    _run_setup_wizard(browser, server['url'])
    with closing(live_db_connection(server['data_dir'])) as db:
        uid = db.execute("INSERT INTO users (username,password,display_name,role) VALUES (?,?,?,?)",
                         ('bookseller', hash_password('bookshop-test'), 'Shop', 'editor')).lastrowid
        other = libraries.create_library(db, 'Annex')['id']
        libraries.set_membership(db, other, uid, 'editor')
        libraries.set_membership(db, 1, uid, 'viewer')
        db.commit()
        context = browser.new_context(viewport={'width': 390, 'height': 844})
        try:
            page = attach_page_guard(context.new_page())
            page.goto(server['url'] + '/login')
            page.fill('input[name=username]', 'bookseller')
            page.fill('input[name=password]', 'bookshop-test')
            page.click('button[type=submit]')
            page.wait_for_url(server['url'] + '/')
            yield page, server, db, uid, other
            assert_page_clean(page)
        finally:
            context.close()


def test_only_the_editable_library_is_offered_and_saved(editor):
    page, server, db, uid, other = editor
    page.goto(server['url'] + '/add?mode=wishlist')
    expect(page.locator('#add-library option')).to_have_text(['Annex'])
    expect(page.locator('#add-library')).to_have_value(str(other))
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    form = page.locator('form[hx-post="/api/items/manual"]')
    form.locator('[name=title]').fill('Local edition')
    page.select_option('#default-reading-status', 'reading')
    form.locator('button[type=submit]').click()
    expect(page.locator('[data-scan-status=wishlisted] a')).to_have_text('Local edition')
    state, = db.execute('SELECT library_id,user_id,reading_status,wishlist FROM library_items '
                        'JOIN user_item_state USING (item_id)').fetchall()
    assert tuple(state) == (other, uid, 'reading', 1)


def test_lost_access_keeps_values_and_file_until_another_library_is_chosen(editor):
    from app.services import libraries

    page, server, db, uid, other = editor
    libraries.set_membership(db, 1, uid, 'editor')
    db.commit()
    page.goto(server['url'] + '/add')
    library = page.locator('#add-library')
    expect(library).to_have_value('1')
    library.select_option(str(other))
    form = page.locator('form[hx-post="/api/items/manual"]')
    form.locator('[name=title]').fill('A draft worth keeping')
    cover = form.locator('[name=cover]')
    cover.set_input_files({'name': 'chosen.jpg', 'mimeType': 'image/jpeg', 'buffer': b'local selection'})
    libraries.set_membership(db, other, uid, 'viewer')
    db.commit()
    form.locator('button[type=submit]').click()
    expect(form.locator('[data-add-error]')).to_contain_text('Choose another library')
    expect(form.locator('[name=title]')).to_have_value('A draft worth keeping')
    expect(library).to_have_value(str(other))
    assert cover.evaluate('input => input.files[0].name') == 'chosen.jpg'
    assert not db.execute('SELECT id FROM items').fetchall()
    library.select_option('1')
    cover.set_input_files([])
    form.locator('button[type=submit]').click()
    expect(page.locator('[data-scan-status=added] a')).to_have_text('A draft worth keeping')
    assert [r[0] for r in db.execute('SELECT library_id FROM library_items')] == [1]


def test_changing_library_withdraws_a_pending_purchase(editor):
    from app.services import libraries

    page, server, db, uid, other = editor
    libraries.set_membership(db, 1, uid, 'editor')
    db.commit()
    item = insert_item(server['data_dir'], title='Original disc', media_type='dvd', upc='0085391163121',
                       owned=0, wishlisted=True)
    page.goto(server['url'] + '/add')
    page.select_option('#manual-media-type', 'dvd')
    form = page.locator('form[hx-post="/api/items/manual"]')
    form.locator('[name=title]').fill('My disc')
    form.locator('[name=isbn]').fill('085391163121')
    form.locator('button[type=submit]').click()
    expect(form.locator('[data-add-match]')).to_contain_text('Original disc')
    page.select_option('#add-library', str(other))
    expect(form.locator('[data-add-match]')).to_have_count(0)
    form.locator('button[type=submit]').click()
    expect(form.locator('[data-add-error]')).to_contain_text('selected library')
    expect(form.locator('[name=title]')).to_have_value('My disc')
    row, = db.execute('SELECT id,owned FROM items').fetchall()
    assert tuple(row) == (item, 0) and libraries.item_library_id(db, item) == 1
