"""The Add form must resolve the same visible item at review and at Save."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.routers import manual_matches
from app.services import covers, item_copies, item_write, libraries, lists, tags, user_state
from tests.conftest import _insert_item, _insert_node_location, _legacy_location, _seed_personal_state


ISBN = '9780306406157'
UPC = '085391163121'
EAN = '0' + UPC


def submit(client, choice='check', *, image=None, **fields):
    data = {'title': 'Submitted spelling', 'mode': 'add', 'isbn': ISBN, 'media_type': 'book',
            'add_review': choice, **fields}
    files = {'cover': ('cover.jpg', image, 'image/jpeg')} if image else None
    response = client.post('/api/items/manual', data=data, files=files)
    assert response.status_code == 200
    return response


def prompt(response):
    assert 'data-add-match=' in response.text and 'data-scan-status' not in response.text
    assert response.headers['Cache-Control'] == 'no-store' and 'HX-Trigger' not in response.headers
    return response.context['choice']


def snapshot(db):
    tables = ('items', 'item_copies', 'checkouts', 'item_tags', 'list_items', 'scan_log', 'user_item_state')
    return {t: [tuple(row) for row in db.execute('SELECT * FROM ' + t)] for t in tables}


@pytest.mark.parametrize('owned,wishlisted,state', [(1, False, 'owned'), (0, True, 'wishlist'), (0, False, 'neither')])
def test_duplicate_shows_actual_shared_state_without_replacing_metadata(db, editor_client, owned, wishlisted, state):
    item = _insert_item(db, isbn=ISBN, title='Stored title', owned=owned, wishlisted=wishlisted, notes='Local note')
    db.commit()
    before = snapshot(db)
    for spelling in ('0306406152', ISBN):
        response = submit(editor_client, isbn=spelling, mode='wishlist', tags='Unapplied', reading_status='reading')
        assert response.context['status'] == 'duplicate' and response.context['item_id'] == item
        assert f'data-stored-ownership="{state}"' in response.text
        assert 'Stored title' in response.text and 'Submitted spelling' not in response.text
    after = snapshot(db)
    assert len(after.pop('scan_log')) == 2 and before.pop('scan_log') == []
    assert before == after


@pytest.mark.parametrize('legacy', [False, True])
def test_promotion_requires_current_review_and_never_makes_an_extra_copy(db, editor_client, legacy):
    item = _insert_item(db, title='Local & Co', media_type='dvd', isbn=EAN if legacy else None,
                        upc=None if legacy else EAN, owned=0, wishlisted=True, cover_path='local.jpg')
    db.commit()
    draft = {'isbn': UPC, 'media_type': 'dvd', 'image': b'unapplied image'}
    before = snapshot(db)
    question = submit(editor_client, **draft)
    assert 'Mark as owned' in question.text and 'Local &amp; Co' in question.text
    choice = prompt(question)
    assert before == snapshot(db)
    receipt = submit(editor_client, choice, **draft)
    assert receipt.context['status'] == 'promoted' and receipt.context['manual_ownership'] == 'owned'
    assert not lists.is_member(db, lists.WISHLIST, item)
    assert tuple(db.execute('SELECT id,title,cover_path,owned FROM items').fetchone()) == (item, 'Local & Co', 'local.jpg', 1)
    assert db.execute('SELECT count(*) FROM item_copies WHERE item_id=?', (item,)).fetchone()[0] == 1
    saved = snapshot(db)
    assert submit(editor_client, choice, **draft).context['status'] == 'error'
    assert snapshot(db) == saved
    assert submit(editor_client, isbn=EAN, media_type='dvd').context['status'] == 'duplicate'
    assert snapshot(db)['item_copies'] == saved['item_copies']


@pytest.mark.parametrize('kind', ['book', 'kids_book'])
def test_restore_owned_from_wishlist_keeps_copies_loan_and_private_history(
        db, editor_client, editor_user, viewer_user, kind, monkeypatch):
    shelf = _insert_node_location(db, 'Original shelf')
    new = _insert_node_location(db, 'Unapplied shelf')
    item = _insert_item(db, isbn=ISBN, title='Saved edition', media_type=kind, authors='Local credit',
                        notes='Gift', source='abs', abs_id='binding', cover_path='covers/selected.jpg',
                        location_id=_legacy_location(db, shelf))
    first = item_copies.insert_copy(db, {'item_id': item, 'copy_number': 1, 'is_primary': 1,
                                       'location_id': shelf, 'copy_barcode': 'MATCH-001', 'notes': 'Signed'})
    second = item_copies.insert_copy(db, {'item_id': item, 'copy_number': 2, 'is_primary': 0,
                                        'location_id': shelf, 'copy_barcode': 'MATCH-002'})
    item_copies.trash_copy(db, second)
    borrower = db.execute("INSERT INTO borrowers(name) VALUES ('Friend')").lastrowid
    db.execute('INSERT INTO checkouts(item_id, borrower_id) VALUES (?,?)', (item, borrower))
    _seed_personal_state(db, viewer_user['id'], item, reading_status='read', personal_notes='Just mine')
    tags.attach_tags(db, item, ['Gift'])
    item_write.trash_item(db, item)
    db.commit()
    download = AsyncMock(return_value=None)
    monkeypatch.setattr(covers, 'download_cover', download)
    draft = {'mode': 'wishlist', 'location_id': str(_legacy_location(db, new)), 'tags': 'Checked'}
    before = snapshot(db)
    question = submit(editor_client, **draft)
    assert 'Restore as owned' in question.text and 'Just mine' not in question.text
    assert snapshot(db) == before
    response = submit(editor_client, prompt(question), **draft)
    assert response.context['status'] == 'restored' and response.context['manual_ownership'] == 'owned'
    assert response.context['item_id'] == item and response.context['media_type'] == kind
    assert json.loads(response.headers['HX-Trigger'])['showToast']['message'] == 'Restored from Trash: Saved edition'
    assert 'Submitted spelling' not in response.text and 'Local credit' in response.text
    assert not lists.is_member(db, lists.WISHLIST, item)
    assert not user_state.get_state(db, editor_user['id'], item)['wishlist']
    assert {r['name'] for r in tags.get_item_tags(db, item)} == {'Gift', 'Checked'}
    restored = db.execute('SELECT * FROM items_live WHERE id=?', (item,)).fetchone()
    assert (restored['location_id'], restored['notes'], restored['abs_id'], restored['cover_path']) == (
        _legacy_location(db, shelf), 'Gift', 'binding', 'covers/selected.jpg')
    after = snapshot(db)
    for table in ('item_copies', 'checkouts', 'user_item_state'):
        assert before[table] and before[table] == after[table]
    assert [r[0] for r in db.execute('SELECT id FROM copies_live WHERE item_id=?', (item,))] == [first]
    download.assert_not_awaited()


@pytest.mark.parametrize('owned,wished,mode,outcome', [
    (0, True, 'add', 'owned'), (0, False, 'add', 'owned'),
    (0, False, 'wishlist', 'wishlist'), (0, True, 'wishlist', 'wishlist'),
])
def test_trash_choice_respects_both_ownership_and_private_wishlist(
        db, editor_client, editor_user, viewer_user, owned, wished, mode, outcome):
    item = _insert_item(db, isbn=None, upc=EAN, media_type='dvd', owned=owned, wishlisted=wished)
    item_write.trash_item(db, item)
    db.commit()
    draft = {'media_type': 'dvd', 'isbn': UPC, 'mode': mode}
    question = submit(editor_client, **draft)
    assert ('Restore as owned' if outcome == 'owned' else 'Restore to Wishlist') in question.text
    receipt = submit(editor_client, prompt(question), **draft)
    assert receipt.context['item_id'] == item and receipt.context['status'] == 'restored'
    assert receipt.context['manual_ownership'] == outcome
    assert lists.is_member(db, lists.WISHLIST, item) == (outcome == 'wishlist')
    assert bool(user_state.get_state(db, editor_user['id'], item)['wishlist']) == (outcome == 'wishlist')
    assert not user_state.get_state(db, viewer_user['id'], item)['persisted']


@pytest.mark.parametrize('change', [
    'title', 'mode', 'format', 'no barcode', 'file', 'account', 'expiry', 'malformed', 'edited', 'restored', 'moved code',
])
def test_changed_decision_cannot_insert_restore_or_promote(
        db, editor_client, editor_user, request, monkeypatch, change):
    download = AsyncMock(side_effect=AssertionError('A stale decision must stop before cover lookup'))
    monkeypatch.setattr(covers, 'download_cover', download)
    item = _insert_item(db, isbn=ISBN, title='Exact match', owned=0, wishlisted=True)
    item_write.trash_item(db, item)
    db.commit()
    clock = SimpleNamespace(time=lambda: 100)
    monkeypatch.setattr(manual_matches, 'time', clock)
    fields = {'image': b'image A'}
    question = submit(editor_client, **fields)
    choice = prompt(question)
    assert question.context['request'].state.user['id'] == editor_user['id']
    if change == 'title':
        fields['title'] = 'Different draft'
    elif change == 'mode':
        fields['mode'] = 'wishlist'
    elif change == 'format':
        fields['media_type'] = 'ebook'
    elif change == 'no barcode':
        fields['isbn'] = ''
    elif change == 'file':
        fields['image'] = b'image B'
    elif change == 'expiry':
        clock.time = lambda: 700
    elif change == 'malformed':
        choice = 'not a choice'
    elif change == 'edited':
        db.execute("UPDATE items SET title='Revised title' WHERE id=?", (item,))
    elif change == 'restored':
        item_write.restore_item(db, item)
    elif change == 'moved code':
        db.execute('UPDATE items SET isbn=NULL WHERE id=?', (item,))
    db.commit()
    before = snapshot(db)
    # Both authenticated fixtures use the same client. Sign in as the
    # second user only after the first user has received the question.
    client = request.getfixturevalue('admin_client') if change == 'account' else editor_client
    result = submit(client, choice, **fields)
    if change == 'account':
        assert result.context['request'].state.user['id'] != editor_user['id']
    assert result.context['status'] == 'error' and 'changed or expired' in result.text
    assert snapshot(db) == before
    download.assert_not_called()


@pytest.mark.parametrize('collision', ['hidden live', 'hidden trash', 'legacy trash', 'both', 'aliases'])
def test_unknown_or_ambiguous_match_never_reveals_a_candidate(db, editor_client, collision):
    draft = {'media_type': 'dvd', 'isbn': UPC}
    if collision.startswith('hidden'):
        library = libraries.create_library(db, 'Other library')
        item = _insert_item(db, title='Private title', isbn=None, upc=EAN, media_type='dvd', _library_id=library['id'])
        if collision.endswith('trash'):
            item_write.trash_item(db, item)
    elif collision == 'aliases':
        draft = {}
        for media_type in ('book', 'kids_book'):
            _insert_item(db, title='Private title', isbn=ISBN, media_type=media_type)
    else:
        item = _insert_item(db, title='Private title', isbn=EAN, media_type='dvd')
        if collision == 'both':
            _insert_item(db, title='Other title', isbn=None, upc=EAN, media_type='dvd')
        else:
            item_write.trash_item(db, item)
    db.commit()
    before = snapshot(db)
    response = submit(editor_client, **draft)
    assert response.context['status'] == 'error' and 'This identifier is unavailable' in response.text
    assert all(s not in response.text for s in ('Private title', 'Other title', 'data-add-match=', 'data-scan-item-id'))
    assert before == snapshot(db)


def test_same_title_is_not_an_identity_and_a_different_format_stays_separate(db, editor_client):
    _insert_item(db, title='Submitted spelling', isbn=None, upc=EAN, media_type='dvd')
    db.commit()
    for kind, code in [('cd', UPC), ('dvd', ''), ('dvd', '')]:
        assert submit(editor_client, media_type=kind, isbn=code).context['status'] == 'added'
    assert db.execute('SELECT count(*) FROM items').fetchone()[0] == 4
    assert db.execute('SELECT count(*) FROM items WHERE upc=?', (EAN,)).fetchone()[0] == 2


@pytest.mark.parametrize('spelling', ['isbn10', 'kids_book', 'upc12', 'misfiled'])
@pytest.mark.parametrize('scenario', ['live', 'trash', 'hidden', 'conflict', 'trashed twin'])
def test_older_spellings_cannot_create_or_promote_a_second_holder(
        db, editor_client, monkeypatch, spelling, scenario):
    download = AsyncMock(side_effect=AssertionError('No lookup on an existing barcode'))
    monkeypatch.setattr(covers, 'download_cover', download)
    book = spelling in ('isbn10', 'kids_book')
    kind = 'book' if book else 'dvd'
    short, canonical = ('0441172717', '9780441172719') if book else (UPC, EAN)
    fields = {'isbn': None, 'upc': None}
    fields['upc' if spelling == 'upc12' else 'isbn'] = short
    library = libraries.create_library(db, 'Elsewhere')['id'] if scenario == 'hidden' else 1
    item = _insert_item(db, title='Historical title', media_type='kids_book' if spelling == 'kids_book' else kind,
                        _library_id=library, cover_path='covers/historical.jpg', **fields)
    if scenario in ('trash', 'trashed twin'):
        item_write.trash_item(db, item)
    if scenario in ('conflict', 'trashed twin'):
        _insert_item(db, title='Another holder', media_type=kind, owned=0, wishlisted=True,
                     isbn=canonical if book else None, upc=None if book else canonical)
    db.commit()
    before = snapshot(db)
    for code in (canonical, short):
        result = submit(editor_client, media_type=kind, isbn=code)
        assert 'data-add-match=' not in result.text
        if scenario == 'live':
            assert result.context['status'] == 'duplicate' and result.context['item_id'] == item
            assert 'Historical title' in result.text
        else:
            assert result.context['status'] == 'error' and 'This identifier is unavailable' in result.text
            assert 'Historical title' not in result.text and 'Another holder' not in result.text
            assert ('Restore it from Trash' in result.text) == (scenario == 'trash')
    after = snapshot(db)
    if scenario == 'live':
        assert len(after.pop('scan_log')) == 2 and not before.pop('scan_log')
    assert before == after
    download.assert_not_called()


def test_a_second_spelling_arriving_during_review_prevents_promotion(db, editor_client):
    item = _insert_item(db, title='Stored DVD', isbn=None, upc=UPC, media_type='dvd', owned=0, wishlisted=True)
    db.commit()
    draft = {'isbn': EAN, 'media_type': 'dvd'}
    choice = prompt(submit(editor_client, **draft))
    _insert_item(db, title='Later DVD', isbn=None, upc=EAN, media_type='dvd', owned=0, wishlisted=True)
    db.commit()
    before = snapshot(db)
    assert submit(editor_client, choice, **draft).context['status'] == 'error'
    assert lists.is_member(db, lists.WISHLIST, item)
    assert snapshot(db) == before
