"""Catalogue admission through real requests, with only local provider answers."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from app.database import get_db
from app.routers import items_catalog, items_common, manual_matches, store
from app.services import catalogue_security, cover_queue, covers, item_write, libraries, music_catalog
from app.services import musicbrainz, provider_result as pr, user_state
from tests.conftest import _insert_item
from tests.test_add_matches import ISBN, EAN, UPC, prompt, snapshot, submit
from tests.test_ui_phase4_contracts_20261121 import _Markup
from tests.test_upc_manual_add import _cover_bytes


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    unexpected = AsyncMock(side_effect=AssertionError('This writer must not reach a provider'))
    for owner, method in [(covers, 'download_cover'), (covers, '_download_to_item'),
                          (items_common, '_lookup_metadata'), (items_common, '_search_isbn_for_item'),
                          (items_common.upcitemdb, 'lookup'), (items_common.title_lookup, 'lookup_by_title'),
                          (items_catalog.igdb, 'lookup_game'), (items_catalog.tmdb, 'lookup_movie'),
                          (musicbrainz, 'lookup_release'), (musicbrainz, 'cover_art')]:
        monkeypatch.setattr(owner, method, unexpected)
    yield
    unexpected.assert_not_called()


def _library(db, user, name='Second', role='editor'):
    lid = libraries.create_library(db, name)['id']
    libraries.set_membership(db, lid, user['id'], role)
    return lid


@pytest.mark.parametrize('main', ['editor', 'viewer'])
@pytest.mark.parametrize('mode', ['add', 'wishlist'])
def test_only_editable_destinations_and_personal_defaults(db, editor_client, editor_user, viewer_user, main, mode):
    libraries.set_membership(db, 1, editor_user['id'], main)
    second = _library(db, editor_user, 'A room')
    libraries.set_membership(db, second, viewer_user['id'], 'viewer')
    _library(db, editor_user, 'Read only', 'viewer')
    _library(db, viewer_user, 'Hidden')
    archived = _library(db, editor_user, 'Archived')
    db.execute('UPDATE libraries SET is_archived=1 WHERE id=?', (archived,))
    db.commit()
    page = editor_client.get('/add')
    select = _Markup(page.text).root.one('select', name='library_id')
    options = select.find_all('option')
    assert [o.attrs['value'] for o in options] == [str(second)] + (['1'] if main == 'editor' else [])
    assert [o.attrs['value'] for o in options if 'selected' in o.attrs] == (['1'] if main == 'editor' else [])
    saved = submit(editor_client, library_id=second, isbn='', reading_status='reading', tags='Personal pick', mode=mode)
    item = saved.context['item_id']
    assert saved.context['status'] == ('wishlisted' if mode == 'wishlist' else 'added')
    assert libraries.item_library_id(db, item) == second
    assert db.execute('SELECT reading_status FROM items WHERE id=?', (item,)).fetchone()[0] is None
    assert db.execute('SELECT security_library_id FROM scan_log WHERE item_id=?', (item,)).fetchone()[0] == second
    state = user_state.get_state(db, editor_user['id'], item)
    assert state['reading_status'] == 'reading' and state['wishlist'] == int(mode == 'wishlist')
    assert not user_state.get_state(db, viewer_user['id'], item)['persisted']


@pytest.mark.parametrize('change', ['archived', 'downgraded', 'removed'])
def test_stale_library_does_not_fall_back_to_main(db, editor_client, editor_user, change):
    lid = _library(db, editor_user)
    db.commit()
    assert lid in [r['id'] for r in editor_client.get('/add').context['destinations']]
    if change == 'archived':
        db.execute('UPDATE libraries SET is_archived=1 WHERE id=?', (lid,))
    elif change == 'removed':
        libraries.remove_membership(db, lid, editor_user['id'])
    else:
        libraries.set_membership(db, lid, editor_user['id'], 'viewer')
    db.commit()
    before = snapshot(db)
    result = submit(editor_client, isbn='', library_id=lid, mode='wishlist', image=_cover_bytes())
    assert result.context['status'] == 'error' and 'Choose another library' in result.text
    assert snapshot(db) == before and not list(covers.COVERS_DIR.iterdir())


@pytest.mark.parametrize('kind', ['book', 'kids_book', 'dvd'])
@pytest.mark.parametrize('deleted', [True, False])
def test_selected_library_must_match_the_holder_even_when_both_are_editable(
        db, editor_client, editor_user, kind, deleted):
    lid = _library(db, editor_user)
    disc = kind == 'dvd'
    item = _insert_item(db, title='Original edition', isbn=None if disc else ISBN, upc=EAN if disc else None,
                        media_type=kind, _library_id=lid, owned=0, wishlisted=True, cover_path='covers/stored.jpg')
    if deleted:
        item_write.trash_item(db, item)
    db.commit()
    draft = dict(isbn=UPC if disc else ISBN, media_type='dvd' if disc else 'book')
    before = snapshot(db)
    choice = prompt(submit(editor_client, library_id=lid, **draft))
    for action in ('check', choice):
        rejected = submit(editor_client, action, library_id=1, **draft)
        assert rejected.context['status'] == 'error' and 'Original edition' not in rejected.text
        assert 'selected library' in rejected.text and snapshot(db) == before
    result = submit(editor_client, choice, library_id=lid, **draft)
    assert result.context['status'] == ('restored' if deleted else 'promoted')
    assert result.context['item_id'] == item and libraries.item_library_id(db, item) == lid


@pytest.mark.parametrize('field,value,notice', [
    ('mode', 'move', 'Collection or Wishlist'), ('media_type', 'auto', 'Unknown media type'),
    ('library_id', '', 'Choose a library'), ('library_id', '0', 'Choose a library'),
    ('library_id', '9223372036854775808', 'Choose another library'), ('library_id', 'abc', 'Choose a library'),
    ('publish_year', '-1', 'Invalid publish year'), ('publish_year', '999999999999999999999', 'Invalid publish year'),
    ('isbn', '085391163122', 'Invalid barcode'), ('isbn', '0085391163122', 'Invalid barcode'),
    ('isbn', 'text' + UPC, 'Invalid barcode'), ('isbn', '0441172718', 'Invalid ISBN'),
    ('isbn', UPC + '34', 'Invalid barcode'), ('isbn', '9780306406158', 'Invalid ISBN'),
    ('location_id', 'x', 'Location'), ('location_id', '0', 'Shelf location no longer exists'),
    ('location_id', '9223372036854775808', 'Location'), ('platform', 'gone', 'Unknown game platform'),
    ('platform', 'ps5', 'Unrecognised game platform'), ('reading_status', 'later', 'Invalid reading status'),
])
def test_invalid_drafts_stop_before_a_question_or_write(db, editor_client, field, value, notice):
    _insert_item(db, title='Old copy', isbn=ISBN, owned=0, wishlisted=True)
    db.commit()
    before = snapshot(db)
    result = submit(editor_client, **{field: value})
    assert result.context['status'] == 'error' and notice in result.text and 'data-add-match=' not in result.text
    assert snapshot(db) == before


def test_status_must_apply_to_the_format(db, editor_client):
    result = submit(editor_client, isbn='', media_type='cd', reading_status='read')
    assert result.context['status'] == 'error' and 'does not support a status' in result.text
    assert not db.execute('SELECT id FROM items').fetchall()


def _change(conn, uid, change):
    if change == 'membership':
        libraries.set_membership(conn, 1, uid, 'viewer')
    elif change == 'role':
        # The library membership itself remains editable.
        assert conn.execute("UPDATE users SET role='viewer' WHERE id=?", (uid,)).rowcount == 1
    else:
        assert change == 'version'
        assert conn.execute('UPDATE users SET token_version=token_version+1 WHERE id=?', (uid,)).rowcount == 1


def _book():
    meta = {'title': 'Incoming book', 'cover_id': 4242, 'cover_url': 'https://example.test/book'}
    return meta, 'openlibrary', {'cover_url': 'https://example.test/hc'}, pr.found('openlibrary', meta)


def _album(release_id='release'):
    return {'title': 'Album', 'musicbrainz_release_id': release_id, 'media': [{'format': 'CD'}]}


@pytest.mark.parametrize('change', ['membership', 'role', 'version'])
@pytest.mark.parametrize('surface', ['manual', 'isbn', 'book', 'dvd', 'game', 'disc', 'console', 'cd',
                                     'music', 'store', 'bare'])
def test_writer_checks_account_and_membership_after_the_wait(
        db, editor_client, editor_user, monkeypatch, surface, change):
    # Each external answer commits a real change on a different connection.
    # This also proves the admission lock is not held during the lookup.
    observed = []

    def boundary(owner, method, result):
        async def answer(*args, **kwargs):
            actor = catalogue_security.current_actor()
            assert actor['id'] == editor_user['id'] and 'token_version' in actor
            with get_db() as other:
                _change(other, actor['id'], change)
            observed.append(method)
            return result
        monkeypatch.setattr(owner, method, answer)

    before = snapshot(db)
    if surface == 'manual':
        boundary(manual_matches, 'draft_key', None)
        response = editor_client.post('/api/items/manual', data={'title': 'Manual', 'add_review': 'check', 'library_id': 1})
    elif surface in ('isbn', 'book', 'store', 'bare'):
        boundary(items_common, '_lookup_metadata', _book() if surface != 'bare' else (None, None, {}, pr.no_match('openlibrary')))
        if surface in ('store', 'bare'):
            response = editor_client.post('/api/store/queue', json={'isbns': [ISBN]})
        else:
            response = editor_client.post('/api/scan' if surface == 'isbn' else '/api/books/add', data={'isbn': ISBN})
    elif surface in ('game', 'dvd'):
        monkeypatch.setattr(items_catalog, 'get_setting', lambda *args: 'fixture')
        if surface == 'game':
            boundary(items_catalog.igdb, 'lookup_game', {'title': 'Game'})
            response = editor_client.post('/api/games/add', data={'igdb_id': 3})
        else:
            boundary(items_catalog.tmdb, 'lookup_movie', pr.found('tmdb', {'title': 'Film'}))
            response = editor_client.post('/api/dvds/add', data={'title': 'Film', 'tmdb_id': 3})
    elif surface == 'music':
        boundary(musicbrainz, 'lookup_release', pr.found('musicbrainz', _album()))
        response = editor_client.post('/api/music/add', data={'release_id': 'release'}, follow_redirects=False)
    else:
        kind = {'disc': 'dvd', 'console': 'video_game', 'cd': 'cd'}[surface]
        boundary(items_common.upcitemdb, 'lookup', pr.found('upcitemdb', {'title': 'Red Harbour'}))
        response = editor_client.post('/api/scan', data={'media_type': kind, 'isbn': UPC})
    assert len(observed) == 1
    if surface == 'manual' and change == 'membership':
        assert response.context['status'] == 'error' and 'Choose another library' in response.text
    else:
        assert response.status_code == 403
    assert snapshot(db) == before and cover_queue.stats()['queued'] == 0
    assert not db.execute('SELECT item_id FROM music_releases').fetchall()


@pytest.mark.parametrize('change', ['move', 'edit', 'trash', 'attach'])
def test_music_target_is_still_the_scanned_item(db, editor_client, editor_user, monkeypatch, change):
    lid = _library(db, editor_user)
    item = _insert_item(db, title='Scanned', isbn=None, upc=EAN, media_type='cd')
    db.commit()

    async def answer(*args):
        with get_db() as other:
            if change == 'move':
                libraries.assign_item(other, item, lid)
            elif change == 'edit':
                item_write.update_item_fields(other, item, {'title': 'Corrected'})
            elif change == 'trash':
                item_write.trash_item(other, item)
            else:
                music_catalog.save_release(other, item, _album('chosen'))
        return pr.found('musicbrainz', _album())

    monkeypatch.setattr(musicbrainz, 'lookup_release', answer)
    result = editor_client.post('/api/music/add', data={'release_id': 'release', 'target_item_id': item},
                                follow_redirects=False)
    assert result.status_code == (404 if change in ('move', 'trash') else 409)
    row, = db.execute('SELECT title, upc, deleted_at FROM items').fetchall()
    assert row['title'] == ('Corrected' if change == 'edit' else 'Scanned') and row['upc'] == EAN
    assert bool(row['deleted_at']) == (change == 'trash')
    assert libraries.item_library_id(db, item) == (lid if change == 'move' else 1)
    assert [r[0] for r in db.execute('SELECT musicbrainz_release_id FROM music_releases')] == (
        ['chosen'] if change == 'attach' else [])


def test_music_release_is_bound_to_the_editable_library(db, editor_client, editor_user, monkeypatch):
    lid = _library(db, editor_user)
    libraries.set_membership(db, 1, editor_user['id'], 'viewer')
    db.commit()
    monkeypatch.setattr(musicbrainz, 'search_releases', AsyncMock(return_value=pr.found('musicbrainz', [_album()])))
    page = editor_client.get('/music/add?q=Album')
    selector = _Markup(page.text).root.one('select', name='library_id')
    assert selector.one('option').attrs['value'] == str(lid)
    monkeypatch.setattr(musicbrainz, 'lookup_release', AsyncMock(return_value=pr.found('musicbrainz', _album())))
    monkeypatch.setattr(musicbrainz, 'cover_art', AsyncMock(return_value=pr.found('coverartarchive', [])))
    response = editor_client.post('/api/music/add', data={'release_id': 'release', 'library_id': lid}, follow_redirects=False)
    assert response.status_code == 303
    item, = db.execute('SELECT item_id FROM music_releases').fetchone()
    assert libraries.item_library_id(db, item) == lid
    libraries.set_membership(db, 1, editor_user['id'], 'editor')
    item_write.trash_item(db, item)
    db.commit()
    result = editor_client.post('/api/music/add', data={'release_id': 'release', 'library_id': 1}, follow_redirects=False)
    assert result.status_code == 409
    assert db.execute('SELECT deleted_at FROM items WHERE id=?', (item,)).fetchone()[0]
    assert libraries.item_library_id(db, item) == lid


@pytest.mark.parametrize('fields', [{'owned': -1}, {'media_type': 'dvd'}, {'location_id': 99999}])
def test_invalid_release_input_stops_before_lookup(db, editor_client, fields):
    result = editor_client.post('/api/music/add', data={'release_id': 'release', **fields}, follow_redirects=False)
    assert result.status_code == 400 and not db.execute('SELECT id FROM items').fetchall()


@pytest.mark.parametrize('release', [_album('different'), {'musicbrainz_release_id': 'release', 'title': ' '}])
def test_incomplete_or_different_music_answer_cannot_file(db, editor_client, monkeypatch, release):
    monkeypatch.setattr(musicbrainz, 'lookup_release', AsyncMock(return_value=pr.found('musicbrainz', release)))
    result = editor_client.post('/api/music/add', data={'release_id': 'release', 'media_type': 'cd'})
    assert result.status_code == 502 and not db.execute('SELECT id FROM items').fetchall()


@pytest.mark.parametrize('change', ['membership', 'role', 'version', 'moved', 'hidden', 'trash', 'archived'])
@pytest.mark.parametrize('when', ['before', 'during'])
def test_bound_scan_worker_stops_with_no_retry(db, editor_client, editor_user, monkeypatch, change, when):
    monkeypatch.setattr(items_common, '_lookup_metadata', AsyncMock(return_value=_book()))
    response = editor_client.post('/api/scan', data={'isbn': ISBN})
    assert response.context['status'] == 'added'
    item = response.context['item_id']
    assert catalogue_security.current_actor() is None
    old = covers.COVERS_DIR / f'{item}.jpg'
    old.write_bytes(b'previous bytes')

    def alter():
        with get_db() as other:
            if change in ('moved', 'hidden'):
                lid = libraries.create_library(other, 'Other')['id']
                if change == 'moved':
                    libraries.set_membership(other, lid, editor_user['id'], 'editor')
                libraries.assign_item(other, item, lid)
            elif change == 'trash':
                item_write.trash_item(other, item)
            elif change == 'archived':
                other.execute('UPDATE libraries SET is_archived=1 WHERE id=1')
            else:
                _change(other, editor_user['id'], change)

    if when == 'before':
        alter()

    async def local(download_id, *args, **kwargs):
        assert download_id < 0
        pending = covers.COVERS_DIR / f'{download_id}.jpg'
        pending.write_bytes(_cover_bytes())
        alter()
        return 'covers/' + pending.name

    download = AsyncMock(side_effect=local)
    monkeypatch.setattr(covers, 'download_cover', download)
    assert cover_queue.stats()['queued'] == 1
    assert asyncio.run(cover_queue.process_one(None)) is False
    assert download.await_count == int(when == 'during')
    assert cover_queue.stats() == {'queued': 0, 'failed': 1}
    assert db.execute('SELECT cover_path FROM items WHERE id=?', (item,)).fetchone()[0] is None
    assert list(covers.COVERS_DIR.iterdir()) == [old] and old.read_bytes() == b'previous bytes'


def test_scan_enqueues_only_after_commit_with_original_hints(db, editor_client, editor_user, monkeypatch):
    monkeypatch.setattr(items_common, '_lookup_metadata', AsyncMock(return_value=_book()))
    enqueue = cover_queue.enqueue
    seen = []

    def observe(item_id, *, hints, authority):
        with get_db() as other:
            assert libraries.item_library_id(other, item_id) == authority.library_id == 1
            assert other.execute('SELECT isbn FROM items_live WHERE id=?', (item_id,)).fetchone()[0] == ISBN
        assert authority.user['id'] == editor_user['id'] and authority.user['token_version'] == 1
        seen.append(item_id)
        enqueue(item_id, hints=hints, authority=authority)

    monkeypatch.setattr(cover_queue, 'enqueue', observe)
    saved = editor_client.post('/api/scan', data={'isbn': ISBN})
    item = saved.context['item_id']
    assert seen == [item]
    job = cover_queue._get_queue().get_nowait()
    assert job.hints == {'cover_url': 'https://example.test/book', 'cover_id': 4242,
                         'hardcover_cover_url': 'https://example.test/hc'}
    cover_queue._get_queue().put_nowait(job)

    async def local(download_id, *args, **kwargs):
        assert download_id < 0
        (covers.COVERS_DIR / f'{download_id}.jpg').write_bytes(_cover_bytes())
        return f'covers/{download_id}.jpg'

    download = AsyncMock(side_effect=local)
    monkeypatch.setattr(covers, 'download_cover', download)
    assert asyncio.run(cover_queue.process_one(None)) is True
    assert download.await_args.args[1:] == (ISBN, 'https://example.test/book', 4242, None)
    assert download.await_args.kwargs == {'hardcover_cover_url': 'https://example.test/hc'}
    assert db.execute('SELECT cover_path FROM items WHERE id=?', (item,)).fetchone()[0] == f'covers/{item}.jpg'
    assert (covers.COVERS_DIR / f'{item}.jpg').read_bytes() == _cover_bytes()


def test_manual_file_and_restoration_follow_the_stored_path(db, editor_client):
    original = _cover_bytes()
    draft = {'isbn': UPC, 'media_type': 'dvd'}
    first = submit(editor_client, **draft, image=original)
    item = first.context['item_id']
    path = covers.COVERS_DIR / f'{item}.jpg'
    assert first.context['cover_path'] == f'covers/{item}.jpg' and path.read_bytes() == original
    item_write.trash_item(db, item)
    db.commit()
    draft['image'] = original + b'replacement'
    choice = prompt(submit(editor_client, **draft))
    assert path.read_bytes() == original
    receipt = submit(editor_client, choice, **draft)
    assert receipt.context['status'] == 'restored' and receipt.context['item_id'] == item
    assert path.read_bytes() == draft['image']
    assert db.execute('SELECT cover_path FROM items_live WHERE id=?', (item,)).fetchone()[0] == first.context['cover_path']


def test_manual_cover_refuses_a_move_to_another_editable_library(db, editor_user, editor_client, monkeypatch):
    lid = _library(db, editor_user)
    db.commit()
    moved = []

    async def download(key, *args):
        with get_db() as other:
            item = other.execute('SELECT id FROM items_live WHERE isbn=?', (ISBN,)).fetchone()[0]
            libraries.assign_item(other, item, lid)
            moved.append(item)
        (covers.COVERS_DIR / f'{key}.jpg').write_bytes(_cover_bytes())
        return f'covers/{key}.jpg'

    monkeypatch.setattr(covers, 'download_cover', download)
    result = editor_client.post('/api/items/manual', data={'add_review': 'check', 'title': 'Moved', 'isbn': ISBN,
                                                            'library_id': 1, 'mode': 'wishlist'})
    assert result.status_code == 404
    item, = moved
    assert libraries.item_library_id(db, item) == lid
    assert user_state.get_state(db, editor_user['id'], item)['wishlist']
    assert not list(covers.COVERS_DIR.iterdir())


def test_store_never_replaces_an_uncertain_save_with_a_bare_insert(editor_client, monkeypatch):
    monkeypatch.setattr(items_common, '_lookup_metadata', AsyncMock(return_value=_book()))
    fallback = Mock(side_effect=AssertionError('A writer error is not a lookup failure'))
    monkeypatch.setattr(store, 'insert_item', fallback)
    monkeypatch.setattr(items_common, '_save_item', Mock(side_effect=OSError('uncertain write')))
    with pytest.raises(OSError, match='uncertain write'):
        editor_client.post('/api/store/queue', json={'isbns': [ISBN]})
    fallback.assert_not_called()


@pytest.mark.parametrize('answer', ['bare', 'metadata'])
def test_store_library_archived_during_lookup(db, editor_client, monkeypatch, answer):
    async def archive(*args, **kwargs):
        with get_db() as other:
            other.execute('UPDATE libraries SET is_archived=1 WHERE id=1')
        return _book() if answer == 'metadata' else (None, None, {}, pr.no_match('openlibrary'))

    monkeypatch.setattr(items_common, '_lookup_metadata', archive)
    before = snapshot(db)
    response = editor_client.post('/api/store/queue', json={'isbns': [ISBN]})
    assert response.status_code == 404 and snapshot(db) == before
    assert db.execute('SELECT is_archived FROM libraries WHERE id=1').fetchone()[0] == 1
    assert not db.execute('SELECT * FROM library_items').fetchall()


@pytest.mark.parametrize('surface', ['store', 'store_restore', 'manual', 'scan', 'scan_restore', 'upc'])
def test_existing_archived_items_are_not_acquisitions(db, editor_client, editor_user, surface):
    _library(db, editor_user)  # Keep the editor's other catalogue access.
    disc = surface == 'upc'
    item = _insert_item(db, media_type='dvd' if disc else 'kids_book' if surface.endswith('_restore') else 'book',
                        isbn=None if disc else ISBN, upc=EAN if disc else None, owned=0,
                        wishlisted=not surface.startswith('store'))
    if surface.endswith('_restore'):
        item_write.trash_item(db, item)
    db.execute('UPDATE libraries SET is_archived=1 WHERE id=1')
    db.commit()
    before = snapshot(db)
    if surface.startswith('store'):
        response = editor_client.post('/api/store/queue', json={'isbns': [ISBN]})
    elif surface == 'manual':
        response = editor_client.post('/api/items/manual', data={'title': 'Old manual client', 'isbn': ISBN})
    else:
        response = editor_client.post('/api/scan', data={'isbn': UPC if disc else ISBN})
    assert response.status_code == 404 and snapshot(db) == before


@pytest.mark.parametrize('mode', ['add', 'wishlist', 'lookup', 'inventory'])
def test_confirmed_legacy_mapping_needs_current_access(db, editor_client, editor_user, monkeypatch, mode):
    from app.routers import items
    from app.services import legacy_book
    from tests.test_legacy_book_scan import KRISTY_ISBN13, KRISTY_UPC5

    if mode == 'wishlist':
        _library(db, editor_user)  # Still an editor, just not at the destination.
        db.commit()

    async def verify(raw):
        assert raw == KRISTY_UPC5
        with get_db() as other:
            _change(other, editor_user['id'], 'membership')
        match = legacy_book.LegacyBookMatch(KRISTY_ISBN13, *_book())
        return legacy_book.LegacyBookResolution('found', matches=(match,))

    monkeypatch.setattr(items, '_verify_legacy_book_barcode', verify)
    before = snapshot(db)
    result = editor_client.post('/api/scan', data={'isbn': KRISTY_UPC5, 'legacy_confirm_isbn13': KRISTY_ISBN13,
                                                  'mode': mode})
    assert result.status_code == 403 and snapshot(db) == before
    assert libraries.membership_role(db, editor_user, 1) == 'viewer'
    assert not db.execute('SELECT * FROM legacy_book_mappings').fetchall()
    assert cover_queue.stats()['queued'] == 0


@pytest.mark.parametrize('edit', ['track', 'identifier'])
def test_music_lookup_protects_standalone_edits(db, editor_client, monkeypatch, edit):
    item = _insert_item(db, title='Unbound', media_type='cd', isbn=None)
    medium = db.execute('INSERT INTO music_media(item_id, position) VALUES (?, 1)', (item,)).lastrowid
    db.execute("INSERT INTO music_tracks(medium_id, position, title) VALUES (?, 1, 'Local')", (medium,))
    db.commit()
    before = snapshot(db)

    async def answer(*args):
        with get_db() as other:
            if edit == 'track':
                other.execute("UPDATE music_tracks SET title='Correction' WHERE medium_id=?", (medium,))
            else:
                other.execute("INSERT INTO music_identifiers(item_id, identifier_type, value) VALUES (?, 'catalog', 'ABC')",
                              (item,))
        return pr.found('musicbrainz', _album())

    monkeypatch.setattr(musicbrainz, 'lookup_release', answer)
    result = editor_client.post('/api/music/add', data={'release_id': 'release', 'target_item_id': item},
                                follow_redirects=False)
    assert result.status_code == 409 and snapshot(db) == before
    assert music_catalog.get_release(db, item) is None
    assert music_catalog.get_media(db, item)[0]['tracks'][0]['title'] == ('Correction' if edit == 'track' else 'Local')
    assert [r['value'] for r in music_catalog.get_identifiers(db, item)] == (['ABC'] if edit == 'identifier' else [])


MBID = '6c4aba5c-b262-47a4-92e3-b3ff5893d9a5'


def test_music_case_equivalent_provider_answer(db, editor_client, monkeypatch):
    monkeypatch.setattr(musicbrainz, 'lookup_release', AsyncMock(return_value=pr.found('musicbrainz', _album(MBID))))
    monkeypatch.setattr(musicbrainz, 'cover_art', AsyncMock(return_value=pr.found('coverartarchive', [])))
    result = editor_client.post('/api/music/add', data={'release_id': MBID.upper()}, follow_redirects=False)
    assert result.status_code == 303
    row, = db.execute('SELECT musicbrainz_release_id FROM music_releases').fetchall()
    assert row[0] == MBID


@pytest.mark.parametrize('state', ['live', 'trash', 'ambiguous', 'concurrent'])
def test_music_checks_case_equivalent_holders(db, editor_client, monkeypatch, state):
    item = _insert_item(db, title='Stored', media_type='cd', isbn=None)
    if state == 'concurrent':
        async def claim(*args):
            with get_db() as other:
                music_catalog.save_release(other, item, _album(MBID.upper()))
            return pr.found('musicbrainz', _album(MBID))
        monkeypatch.setattr(musicbrainz, 'lookup_release', claim)
    else:
        music_catalog.save_release(db, item, _album(MBID.upper()))
    if state in ('trash', 'ambiguous'):
        item_write.trash_item(db, item)
    if state == 'ambiguous':
        second = _insert_item(db, title='Another', media_type='cd', isbn=None)
        music_catalog.save_release(db, second, _album(MBID))
        item_write.trash_item(db, second)
    db.commit()
    before = snapshot(db)
    result = editor_client.post('/api/music/add', data={'release_id': MBID}, follow_redirects=False)
    if state in ('live', 'trash'):
        assert result.status_code == 303
        assert result.headers['location'] == f'/music/item/{item}' + ('?restored=1' if state == 'trash' else '')
        assert db.execute('SELECT title FROM items_live WHERE id=?', (item,)).fetchone()[0] == 'Stored'
    else:
        assert result.status_code == 409 and snapshot(db) == before
    ids = [r[0] for r in db.execute('SELECT musicbrainz_release_id FROM music_releases ORDER BY item_id')]
    assert ids == [MBID.upper()] + ([MBID] if state == 'ambiguous' else [])
