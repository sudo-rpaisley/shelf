"""Artwork outcomes on Add: exercise admission, receipts and the actual restart filter."""

import json
import sqlite3
from unittest.mock import AsyncMock, Mock

import pytest

from app.database import get_db
from app.routers import items_common
from app.services import cover_queue, covers, item_write, libraries
from tests.conftest import _insert_item
from tests.test_add_matches import EAN, ISBN, UPC, prompt, snapshot, submit
from tests.test_upc_manual_add import _cover_bytes


ROUTE = '/api/items/manual'
SECRET = 'https://test:fixture-password@images.invalid/one.jpg?token=private-key'


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    unexpected = AsyncMock(side_effect=AssertionError('Unexpected artwork request'))
    for name in ('download_cover', '_download', '_download_to_item'):
        monkeypatch.setattr(covers, name, unexpected)
    yield
    unexpected.assert_not_called()


def check_card(response, status, outcome):
    assert response.status_code == 200 and response.headers['Cache-Control'] == 'no-store'
    assert f'data-scan-status="{status}"' in response.text and f'data-add-artwork="{outcome}"' in response.text
    assert 'data-scan-error' not in response.text and 'hx-get=' not in response.text
    assert response.text.count('<a ') == 1 and f'href="/item/{response.context["item_id"]}"' in response.text
    assert 'pending_' not in response.text and 'preview_' not in response.text
    assert not response.context['cover_pending'] and cover_queue.stats() == {'queued': 0, 'failed': 0}


@pytest.mark.parametrize('mode,status', [('add', 'added'), ('wishlist', 'wishlisted')])
@pytest.mark.parametrize('kind,code', [('book', ISBN), ('dvd', UPC), ('cd', ''), ('cassette', '')])
def test_add_artwork_chosen_file_is_the_saved_cover(editor_client, db, kind, code, mode, status):
    image = _cover_bytes()
    response = submit(editor_client, media_type=kind, isbn=code, mode=mode, image=image)
    check_card(response, status, 'saved')
    item = response.context['item_id']
    assert f'src="/covers/{item}.jpg"' in response.text and 'Cover saved.' in response.text
    assert (covers.COVERS_DIR / f'{item}.jpg').read_bytes() == image
    row, = db.execute('SELECT cover_path,notes FROM items')
    assert row['cover_path'] == f'covers/{item}.jpg' and not row['notes']
    assert cover_queue.requeue_recent_missing() == 0


@pytest.mark.parametrize('code', ['', ISBN])
@pytest.mark.parametrize('case', ['empty', 'text', 'short', 'fake', 'oversize', 'two', 'url'])
def test_add_artwork_bad_selection_stops_before_insert(editor_client, db, code, case):
    data = {'title': 'Keep this draft', 'add_review': 'check', 'isbn': code}
    image = ('cover', ('one.jpg', _cover_bytes(), 'image/jpeg'))
    files = [image]
    if case == 'text':
        files = None
        data['cover'] = SECRET
    elif case == 'two':
        files.append(image)
    elif case == 'url':
        data['cover_url'] = SECRET
    else:
        content = {'empty': b'', 'short': b'GIF89a' + b'.' * 93, 'fake': b'RIFF' + b'.' * 140}.get(case)
        if case == 'oversize':
            content = b'GIF89a' + b'.' * (covers.MAX_COVER_SIZE - 5)
        files = [('cover', ('bad.jpg', content, 'image/jpeg'))]
    before = snapshot(db)
    response = editor_client.post(ROUTE, data=data, files=files)
    assert response.status_code == 200 and response.context['status'] == 'error'
    assert '10 MiB' in response.text and 'private-key' not in response.text
    assert snapshot(db) == before and not list(covers.COVERS_DIR.iterdir())


@pytest.mark.parametrize('change', ['same', 'replace', 'clear'])
def test_add_artwork_invalid_file_cannot_restore_or_reuse_choice(db, editor_client, change):
    item = _insert_item(db, isbn=ISBN, cover_path='covers/local.jpg')
    old = covers.COVERS_DIR / 'local.jpg'
    old.write_bytes(_cover_bytes())
    item_write.trash_item(db, item)
    db.commit()
    before = snapshot(db)
    choice = prompt(submit(editor_client, image=b'not a cover'))
    image = {'same': b'not a cover', 'replace': _cover_bytes(), 'clear': None}[change]
    response = submit(editor_client, choice, image=image)
    assert response.context['status'] == 'error'
    assert ('10 MiB' if change == 'same' else 'changed or expired') in response.text
    assert snapshot(db) == before and old.read_bytes() == _cover_bytes()


@pytest.mark.parametrize('action', ['duplicate', 'promoted', 'restored'])
@pytest.mark.parametrize('existing', ['none', 'available', 'missing', 'remote', 'temporary', 'blank'])
def test_add_artwork_existing_cover_stays_protected(db, editor_client, action, existing):
    stored = {'none': None, 'available': 'covers/local.jpg', 'missing': 'covers/gone.jpg',
              'remote': SECRET, 'temporary': 'covers/pending_fixture.jpg', 'blank': ''}[existing]
    item = _insert_item(db, title='Old title', isbn=None, upc=EAN, media_type='dvd', owned=int(action != 'promoted'),
                        wishlisted=action == 'promoted', cover_path=stored, notes='Private note')
    if action == 'restored':
        item_write.trash_item(db, item)
    db.commit()
    if existing in ('available', 'temporary'):
        (covers.COVERS_DIR / stored.split('/')[1]).write_bytes(_cover_bytes())
    before = {f: f.read_bytes() for f in covers.COVERS_DIR.iterdir()}
    fields = {'media_type': 'dvd', 'isbn': UPC, 'image': None if action == 'restored' else _cover_bytes() + b'changed'}
    result = submit(editor_client, **fields)
    if action != 'duplicate':
        result = submit(editor_client, prompt(result), **fields)
    outcome = 'missing' if not stored else 'retained' if existing == 'available' else 'unavailable'
    check_card(result, action, outcome)
    assert ('The selected image was not applied.' in result.text) == (action != 'restored')
    assert ('data-scan-cover' in result.text) == (existing == 'available')
    assert all(s not in result.text for s in ('private-key', 'images.invalid', 'Private note', 'fixture-password'))
    assert {f: f.read_bytes() for f in covers.COVERS_DIR.iterdir()} == before
    row, = db.execute('SELECT id,cover_path,notes FROM items')
    assert tuple(row) == (item, stored, 'Private note')


@pytest.mark.parametrize('source', ['download', 'preview', 'upload'])
def test_add_artwork_restore_shows_observed_image(db, editor_client, monkeypatch, source):
    item = _insert_item(db, isbn=ISBN)
    item_write.trash_item(db, item)
    db.commit()
    image = _cover_bytes()

    async def answer(key, code, *args):
        assert code == ISBN and key.startswith('pending_')
        (covers.COVERS_DIR / f'{key}.jpg').write_bytes(image)
        return f'covers/{key}.jpg'

    download = AsyncMock(side_effect=answer)
    monkeypatch.setattr(covers, 'download_cover', download)
    if source == 'preview':
        (covers.COVERS_DIR / f'preview_{ISBN}.jpg').write_bytes(image)
    choice = {'image': image if source == 'upload' else None}
    ticket = prompt(submit(editor_client, **choice))
    download.assert_not_called()
    response = submit(editor_client, ticket, **choice)
    check_card(response, 'restored', 'saved')
    assert download.await_count == int(source == 'download')
    assert f'src="/covers/{item}.jpg"' in response.text and not list(covers.COVERS_DIR.glob('pending_*'))
    assert (covers.COVERS_DIR / f'{item}.jpg').read_bytes() == image


@pytest.mark.parametrize('failure', ['exception', 'no file', 'invalid', 'miss', 'refused', 'disk'])
@pytest.mark.parametrize('mode,status', [('add', 'added'), ('wishlist', 'wishlisted')])
def test_add_artwork_postcommit_failures_are_receipts(db, editor_client, monkeypatch, caplog, failure, mode, status):
    async def answer(key, *args):
        if failure == 'exception':
            raise TimeoutError(SECRET)
        if failure == 'miss':
            return None
        if failure == 'invalid':
            (covers.COVERS_DIR / f'{key}.jpg').write_bytes(b'not an image')
        return SECRET

    download = AsyncMock(side_effect=answer)
    monkeypatch.setattr(covers, 'download_cover', download)
    manual = failure in ('disk', 'refused')
    if manual:
        saver = Mock(side_effect=OSError(SECRET) if failure == 'disk' else None, return_value=None)
        monkeypatch.setattr(covers, 'save_uploaded_cover', saver)
    response = submit(editor_client, isbn='' if manual else ISBN, mode=mode, image=_cover_bytes() if manual else None)
    check_card(response, status, 'missing' if failure == 'miss' else 'failed')
    assert 'Open the item' in response.text and download.await_count == int(not manual)
    if manual:
        saver.assert_called_once()
    toast = json.loads(response.headers['HX-Trigger'])['showToast']
    assert toast['type'] == ('success' if failure == 'miss' else 'warning')
    row, = db.execute('SELECT id,cover_path,notes FROM items')
    assert not row['cover_path'] and not row['notes'] and not list(covers.COVERS_DIR.iterdir())
    assert [tuple(r) for r in db.execute('SELECT item_id,result FROM scan_log')] == [(row['id'], status)]
    for value in (response.text, str(response.headers), caplog.text, str(snapshot(db))):
        assert not any(fragment in value for fragment in ('images.invalid', 'private-key', 'fixture-password'))


@pytest.mark.parametrize('change', ['revoked', 'moved', 'role', 'trash'])
@pytest.mark.parametrize('answer', ['miss', 'late', 'exception'])
def test_add_artwork_hidden_receipt_acknowledges_only_the_save(
        db, editor_user, editor_client, monkeypatch, change, answer):
    other = libraries.create_library(db, 'Annex')['id']
    libraries.set_membership(db, other, editor_user['id'], 'editor')
    db.commit()

    async def lookup(key, *args):
        with get_db() as conn:
            item = conn.execute('SELECT id FROM items_live WHERE isbn=?', (ISBN,)).fetchone()[0]
            if change == 'moved':
                libraries.assign_item(conn, item, other)
            elif change == 'revoked':
                conn.execute('UPDATE users SET token_version=token_version+1 WHERE id=?', (editor_user['id'],))
            elif change == 'role':
                libraries.set_membership(conn, 1, editor_user['id'], 'viewer')
            else:
                item_write.trash_item(conn, item)
        if answer == 'exception':
            raise TimeoutError(SECRET)
        if answer == 'late':
            (covers.COVERS_DIR / f'{key}.jpg').write_bytes(_cover_bytes())
            return f'covers/{key}.jpg'
        return None

    download = AsyncMock(side_effect=lookup)
    monkeypatch.setattr(covers, 'download_cover', download)
    response = editor_client.post(ROUTE, data={'title': 'Private', 'add_review': 'check', 'isbn': ISBN})
    download.assert_awaited_once()
    assert response.status_code == (404 if change in ('moved', 'trash') else 403)
    assert response.headers['X-Shelf-Add'] == 'saved' and not response.text and 'HX-Trigger' not in response.headers
    assert response.headers['Cache-Control'] == 'no-store' and not list(covers.COVERS_DIR.iterdir())
    assert [r[0] for r in db.execute('SELECT cover_path FROM items')] == [None]
    assert not db.execute('SELECT item_id FROM scan_log').fetchall()


def test_add_artwork_history_failure_after_save_is_acknowledged(editor_client, db, monkeypatch):
    monkeypatch.setattr(items_common, '_log_scan', Mock(side_effect=sqlite3.OperationalError('History unavailable')))
    response = editor_client.post(ROUTE, data={'title': 'Saved once', 'add_review': 'check'})
    assert response.status_code == 503 and response.headers['X-Shelf-Add'] == 'saved' and not response.text
    assert [r[0] for r in db.execute('SELECT title FROM items')] == ['Saved once']


@pytest.mark.parametrize('status', ['added', 'restored', 'promoted', 'duplicate'])
def test_add_artwork_rechecks_binding_at_history_lock(db, editor_user, editor_client, monkeypatch, status):
    other = libraries.create_library(db, 'New location')['id']
    libraries.set_membership(db, other, editor_user['id'], 'editor')
    if status != 'added':
        item = _insert_item(db, isbn=None, title='Private', media_type='dvd', upc=EAN,
                            owned=int(status != 'promoted'), wishlisted=status == 'promoted')
        if status == 'restored':
            item_write.trash_item(db, item)
    db.commit()
    fields = {'title': 'Private', 'media_type': 'dvd', 'isbn': UPC, 'add_review': 'check'}
    if status in ('promoted', 'restored'):
        fields['add_review'] = prompt(editor_client.post(ROUTE, data=fields))
    log = items_common._log_scan

    def move(code, kind, result, item, mode, **kwargs):
        assert result == status
        with get_db() as conn:
            libraries.assign_item(conn, item, other)
        return log(code, kind, result, item, mode, **kwargs)

    monkeypatch.setattr(items_common, '_log_scan', move)
    response = editor_client.post(ROUTE, data=fields)
    assert response.status_code == 404 and 'Private' not in response.text
    assert response.headers.get('X-Shelf-Add') == (None if status == 'duplicate' else 'saved')
    assert not db.execute('SELECT item_id FROM scan_log').fetchall()
    row, = db.execute('SELECT owned,deleted_at FROM items')
    assert row['owned'] and not row['deleted_at']


def test_add_artwork_restart_recovers_only_eligible_books(editor_client, db):
    eligible = submit(editor_client, isbn='', title='Recent book').context['item_id']
    for kind in ('cd', 'vinyl', 'cassette', 'dvd', 'book'):
        response = submit(editor_client, media_type=kind, isbn='')
        check_card(response, 'added', 'missing')
        if kind == 'book':
            db.execute('UPDATE items SET cover_review_dismissed=1 WHERE id=?', (response.context['item_id'],))
            db.commit()
    _insert_item(db, isbn=None, created_at='2001-01-01 12:00:00')
    _insert_item(db, isbn=None, cover_path='')
    _insert_item(db, isbn=None, cover_path='covers/chosen.jpg')
    db.commit()
    assert cover_queue.requeue_recent_missing() == 1
    job = cover_queue._get_queue().get_nowait()
    assert job.item_id == eligible and job.hints is None and not cover_queue.stats()['queued']


def test_add_artwork_legacy_invalid_image_keeps_isbn_fallback(editor_client, monkeypatch):
    lookup = AsyncMock(return_value=None)
    monkeypatch.setattr(covers, 'download_cover', lookup)
    response = editor_client.post(ROUTE, data={'title': 'Legacy', 'isbn': ISBN}, files={'cover': ('file.jpg', b'bad')})
    assert response.context['status'] == 'added' and 'data-add-artwork' not in response.text
    lookup.assert_awaited_once()
