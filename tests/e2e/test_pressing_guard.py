"""Exercise signed pressing forms against the local MusicBrainz fixture."""

from contextlib import closing

import pytest
from playwright.sync_api import expect

from app.services import discogs_selection, music_catalog
from tests.e2e.conftest import _MUSIC_ID, insert_item, live_db_connection

pytestmark = pytest.mark.e2e
OLD = _MUSIC_ID[:-1] + '8'


@pytest.mark.parametrize('width,locale,heading', [
    (320, 'en', 'Change MusicBrainz release'),
    (390, 'it', 'Cambia uscita di MusicBrainz'),
    (320, 'zh-CN', '更改 MusicBrainz 发行版'),
])
def test_pressing_guard_cancel_then_confirm_from_keyboard(isolated_sort_session, width, locale, heading):
    server, page = isolated_sort_session
    item = insert_item(server['data_dir'], title='My CD', media_type='cd', upc='5050505050531')
    with closing(live_db_connection(server['data_dir'])) as db:
        music_catalog.save_release(db, item, {'musicbrainz_release_id': OLD, 'media': [
            {'position': 1, 'format': 'CD', 'tracks': [{'position': 1, 'title': 'Old song'}]}]})
        discogs_selection.set_selected_release_id(db, item, 36)
        db.commit()
        page.set_viewport_size({'width': width, 'height': 800})
        page.set_extra_http_headers({'Accept-Language': locale})
        url = f"{server['url']}/music/item/{item}"
        page.goto(url)
        for cancel in (True, False):
            expect(page.locator('#discogs-panel')).to_contain_text('#36')
            page.get_by_text(heading, exact=True).press('Enter')
            search = page.locator('form[action$="/match"]').filter(has=page.locator('[name=q]'))
            search.locator('[name=q]').fill('')
            search.get_by_role('button').press('Enter')
            hit = page.locator('article').filter(has_text='CD · US')
            expect(hit).to_be_visible()
            hit.get_by_role('button').press('Enter')
            form = page.locator('form[action$="/match/save"]')
            confirm = form.locator('[name=replace]')
            expect(confirm).not_to_be_checked()
            expect(form).to_contain_text(OLD + ' → ' + _MUSIC_ID)
            expect(page.locator('#discogs-panel')).to_contain_text('#36')
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            form.get_by_role('button').press('Enter')
            expect(confirm).to_be_focused()
            assert music_catalog.get_release(db, item)['musicbrainz_release_id'] == OLD
            if cancel:
                form.locator('a').press('Enter')
                page.wait_for_url(url)
                expect(page.get_by_text('Old song', exact=True)).to_be_visible()
            else:
                confirm.press('Space')
                form.get_by_role('button').press('Enter')
                page.wait_for_url(url)
        expect(page.locator('h1')).to_have_text('My CD')
        expect(page.get_by_text('Lantern Song', exact=True)).to_be_visible()
        expect(page.locator('#discogs-panel')).to_contain_text('#36')
        assert music_catalog.get_release(db, item)['musicbrainz_release_id'] == _MUSIC_ID


@pytest.mark.parametrize('surface', ['music', 'catalogue'])
def test_pressing_guard_refresh_leaves_artist_blank(isolated_sort_session, surface):
    server, page = isolated_sort_session
    item = insert_item(server['data_dir'], title='Local title', media_type='cd', source='musicbrainz')
    with closing(live_db_connection(server['data_dir'])) as db:
        db.execute('UPDATE items SET authors=NULL WHERE id=?', (item,))
        music_catalog.save_release(db, item, {'musicbrainz_release_id': _MUSIC_ID})
        db.commit()
        url = f"{server['url']}/music/item/{item}"
        page.goto(url if surface == 'music' else f"{server['url']}/item/{item}")
        form = page.locator(f'form[action="/api/music/items/{item}/refresh"]')
        expect(form.locator('input[name=choice]')).to_have_count(1)
        form.get_by_role('button').click()
        expect(page.get_by_text('Lantern Song', exact=True)).to_be_visible()
        expect(page.locator('h1')).to_have_text('Local title')
        assert page.url == url
        assert db.execute('SELECT authors FROM items WHERE id=?', (item,)).fetchone()[0] is None
        assert music_catalog.get_release(db, item)['artist_credit'] == 'The Quiet Ferrymen'
