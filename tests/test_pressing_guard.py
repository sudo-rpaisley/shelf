"""A signed pressing review belongs to one current copy and one editor."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import re
from threading import Event
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from app import features
from app.database import get_db, set_setting
from app.routers import music
from app.services import discogs, discogs_selection, libraries, music_catalog, music_match, musicbrainz, provider_result
from tests.conftest import _insert_item, _insert_location
from tests.test_add_matches import snapshot
from tests.test_author_index_callers import _expected_keys, _index_keys
from tests.test_music_match import FIXTURES, GROUP, RID, ROOT


OLD = RID[:-1] + '8'
OLD_GROUP = GROUP[:-1] + '3'
TOKEN = 'local-pressing-fixture'
DC = 'https://api.discogs.com/'


def details(rid=RID, group=GROUP):
    release = json.loads((FIXTURES / f'musicbrainz_release_{RID}.json').read_bytes())
    release['id'] = rid
    release['release-group']['id'] = group
    return release


def pressing(rid=77):
    return {'id': rid, 'master_id': 151, 'title': 'Exact pressing', 'formats': [{'name': 'CD'}],
            'identifiers': [{'type': 'Matrix / Runout', 'value': 'From provider'}],
            'labels': [{'name': 'New pressing label', 'catno': 'CAT77'}]}


def saved(db):
    tables = ('music_releases', 'music_media', 'music_tracks', 'music_identifiers', 'item_links',
              'library_items', 'item_authors')
    return {**snapshot(db), **{t: [tuple(row) for row in db.execute('SELECT * FROM ' + t)] for t in tables}}


@pytest.fixture(autouse=True)
def local_only(monkeypatch):
    # No real release, artwork or account traffic, including failure paths.
    monkeypatch.setattr(musicbrainz, 'cover_art', AsyncMock(side_effect=AssertionError('Unexpected artwork call')))
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as stub:
        yield stub


@pytest.fixture
def record(db):
    item = _insert_item(db, title='Local edition', authors='Local artist', source='musicbrainz', media_type='cd',
                        isbn=None, upc='5050505050531', notes='Signed', cover_path='covers/kept.jpg', owned=0,
                        wishlisted=True)
    old = details(OLD, OLD_GROUP)
    old['media'][0]['tracks'][0]['title'] = 'Old song'
    music_catalog.save_release(db, item, musicbrainz.normalise_release(old))
    music_catalog.update_copy_details(db, item, media_condition='VG+', edition_notes='First issue',
                                      packaging_condition='VG', condition_notes='Spine worn')
    music_catalog.add_identifier(db, item, 'matrix_runout', 'Handwritten')
    music_catalog.save_discogs_enrichment(db, item, discogs.normalise_release(pressing(36)))
    set_setting(db, 'discogs_token', TOKEN)
    db.commit()
    return item


def api(item, action):
    return f'/api/music/items/{item}/{action}'


def hidden(response, name, action):
    assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
    assert TOKEN not in response.text
    form = re.search(r'<form [^>]*action="' + re.escape(action) + r'"[^>]*>(.*?)</form>', response.text, re.S)[1]
    return re.search(f'name="{name}" value="([^"]+)"', form)[1]


def change(client, item):
    page = client.get(f'/music/item/{item}')
    return hidden(page, 'choice', api(item, 'match'))


def review(client, item, stub):
    choice = change(client, item)
    target = api(item, 'match')
    stub.get(ROOT + RID).respond(200, json=details())
    response = client.post(target, data={'choice': choice, 'release_id': RID})
    assert all(s in response.text for s in (OLD, OLD_GROUP, RID, GROUP, 'Old song', 'Lantern Song'))
    assert f'name="replace" value="{OLD}" required' in response.text
    assert not re.search(r'<input[^>]+name="(?:fields|replace)"[^>]*checked', response.text)
    return hidden(response, 'review', target + '/save')


def post(client, item, action, **data):
    return client.post(api(item, action), data=data, follow_redirects=False)


def test_pressing_guard_switch_keeps_copy_private_data_discogs_and_links(editor_client, record, db, local_only):
    siblings = []
    for index, group in enumerate((OLD_GROUP, GROUP.upper())):
        other = _insert_item(db, title='Other edition', media_type='vinyl', isbn=None)
        music_catalog.save_release(db, other, {'musicbrainz_release_id': 'sibling' + str(index),
                                               'musicbrainz_release_group_id': group})
        siblings.append(other)
    db.commit()
    before = saved(db)
    token = review(editor_client, record, local_only)
    assert saved(db) == before
    result = post(editor_client, record, 'match/save', review=token, replace=OLD, fields=['authors'])
    assert result.status_code == 303 and result.headers['location'] == f'/music/item/{record}'
    assert len(local_only.calls) == 1
    after = saved(db)
    for key in ('music_identifiers', 'item_copies', 'user_item_state', 'item_tags', 'library_items', 'list_items'):
        assert after[key] == before[key]
    row = db.execute('SELECT * FROM items WHERE id=?', (record,)).fetchone()
    assert row['authors'] == 'The Quiet Ferrymen' and _index_keys(db, record) == _expected_keys(row['authors'])
    assert row['title'] == 'Local edition' and not row['owned'] and row['notes'] == 'Signed'
    assert row['cover_path'] == 'covers/kept.jpg' and row['upc'] == '5050505050531'
    release = music_catalog.get_release(db, record)
    assert release['musicbrainz_release_id'] == RID and release['musicbrainz_release_group_id'] == GROUP
    assert release['media'][0]['tracks'][0]['title'] == 'Lantern Song'
    assert release['discogs_release_id'] == 36 and release['discogs_master_id'] == 151
    assert release['edition_notes'] == 'First issue' and release['condition_notes'] == 'Spine worn'
    assert release['media_condition'] == 'VG+' and release['packaging_condition'] == 'VG'
    assert {tuple(r) for r in db.execute('SELECT item_a_id, item_b_id FROM item_links')} == {(record, i) for i in siblings}
    assert post(editor_client, record, 'match/save', review=token, replace=OLD).status_code == 409
    assert saved(db) == after


@pytest.mark.parametrize('problem', ['unchecked', 'wrong', 'ambiguous', 'field', 'button', 'other', 'expired',
                                     'identifier', 'track', 'cache', 'choice', 'group', 'copy', 'held', 'trashed'])
def test_pressing_guard_refuses_stale_or_unconfirmed_switch(editor_client, record, db, local_only, problem, monkeypatch):
    token = review(editor_client, record, local_only)
    data = {'review': token, 'replace': OLD, 'fields': ['title']}
    if problem == 'unchecked':
        del data['replace']
    elif problem in ('wrong', 'ambiguous'):
        data['replace'] = RID if problem == 'wrong' else [RID, OLD]
    elif problem == 'field':
        data['fields'].append('owned')
    elif problem == 'button':
        data['review'] = change(editor_client, record)
    elif problem == 'other':
        record = _insert_item(db, title='Other', isbn=None, media_type='cd')
    elif problem == 'expired':
        choice = change(editor_client, record)
        monkeypatch.setattr(music_match, 'REVIEW_SECONDS', -1)
        # Sign a fresh preview with an already expired save deadline.
        page = editor_client.post(api(record, 'match'), data={'release_id': RID, 'choice': choice})
        data['review'] = hidden(page, 'review', api(record, 'match/save'))
    elif problem == 'identifier':
        music_catalog.add_identifier(db, record, 'barcode', 'new local identifier')
    elif problem == 'track':
        db.execute("UPDATE music_tracks SET title='Intervening correction'")
    elif problem == 'cache':
        db.execute("UPDATE music_releases SET discogs_updated_at='1990-01-01', discogs_notes='New notes'")
    elif problem == 'choice':
        discogs_selection.set_selected_release_id(db, record, 84)
    elif problem == 'group':
        db.execute('UPDATE music_releases SET musicbrainz_release_group_id=?', (GROUP,))
    elif problem == 'copy':
        db.execute("UPDATE music_releases SET edition_notes='Updated'")
    else:
        other = _insert_item(db, title='Hidden title', media_type='cd', isbn=None)
        music_catalog.save_release(db, other, {'musicbrainz_release_id': RID.upper()})
        if problem == 'trashed':
            db.execute('UPDATE items SET deleted_at=CURRENT_TIMESTAMP WHERE id=?', (other,))
    db.commit()
    before = saved(db)
    failed = post(editor_client, record, 'match/save', **data)
    assert failed.status_code == 409 and 'Hidden title' not in failed.text and before == saved(db)


@pytest.mark.parametrize('case', ['missing', 'wrong', 'viewer', 'group', 'mixed-up', 'release-as-group', 'incompatible'])
def test_pressing_guard_before_save(editor_client, record, local_only, db, case, request):
    before = saved(db)
    choice = change(editor_client, record)
    if case == 'viewer':
        viewer = request.getfixturevalue('viewer_client')
        assert 'Change MusicBrainz release' not in viewer.get(f'/music/item/{record}').text
        assert post(viewer, record, 'match', choice=choice, release_id=RID).status_code == 403
    elif case in ('missing', 'wrong'):
        assert post(editor_client, record, 'match', choice='' if case == 'missing' else 'wrong', release_id=RID).status_code == 409
    else:
        release = details()
        if case == 'group':
            del release['release-group']
        elif case == 'mixed-up':
            release['id'] = OLD_GROUP
        elif case == 'release-as-group':
            release['release-group']['id'] = OLD
        else:
            release['media'][0]['format'] = 'Cassette'
        local_only.get(ROOT + release['id']).respond(200, json=release)
        response = post(editor_client, record, 'match', choice=choice, release_id=release['id'])
        assert response.status_code == 200 and 'role="alert"' in response.text and 'name="review"' not in response.text
    assert len(local_only.calls) == int(case not in ('missing', 'wrong', 'viewer')) and saved(db) == before


def test_pressing_guard_switch_failure_rolls_back_all_changes(editor_client, db, record, local_only, monkeypatch):
    token = review(editor_client, record, local_only)
    before = saved(db)

    @contextmanager
    def writer():
        with get_db() as conn:
            conn.execute("CREATE TEMP TRIGGER refuse BEFORE INSERT ON main.music_tracks "
                         "BEGIN SELECT RAISE(ABORT, 'fixture'); END")
            yield conn

    monkeypatch.setattr(music, 'get_db', writer)
    assert post(editor_client, record, 'match/save', review=token, replace=OLD, fields=['title', 'authors']).status_code == 409
    assert saved(db) == before


@pytest.mark.parametrize('form', ['item', 'detail', 'legacy'])
@pytest.mark.parametrize('artist', [None, 'Local spelling'])
def test_pressing_guard_refresh_keeps_edited_and_empty_fields(editor_client, record, db, local_only, form, artist):
    db.execute('UPDATE items SET authors=?, publisher=NULL, publish_year=NULL WHERE id=?', (artist, record))
    db.execute('UPDATE music_releases SET musicbrainz_release_id=?, musicbrainz_release_group_id=?',
               (OLD.upper(), OLD_GROUP.upper()))
    db.commit()
    before = saved(db)
    local_only.get(ROOT + OLD.upper()).respond(200, json=details(OLD, OLD_GROUP))
    for _ in range(2):
        data = {}
        if form != 'legacy':
            page = editor_client.get(f'/music/item/{record}' if form == 'item' else api(record, 'detail'))
            data['choice'] = hidden(page, 'choice', api(record, 'refresh'))
        assert post(editor_client, record, 'refresh', **data).status_code == 303
        release = music_catalog.get_release(db, record)
        assert release['musicbrainz_release_id'] == OLD.upper() and release['musicbrainz_release_group_id'] == OLD_GROUP.upper()
        assert release['media'][0]['tracks'][0]['title'] == 'Lantern Song'
        after = saved(db)
        for key in before.keys() - {'music_releases', 'music_media', 'music_tracks'}:
            assert before[key] == after[key]
    assert len(local_only.calls) == 2


def test_pressing_guard_reviewed_refresh_does_not_infer_missing_credit(editor_client, db, local_only):
    item = _insert_item(db, title='Old Title', isbn=None, media_type='cd', authors=None, source='musicbrainz')
    music_catalog.save_release(db, item, {'musicbrainz_release_id': RID, 'title': 'Old Title'})
    db.commit()
    choice = hidden(editor_client.get(f'/music/item/{item}'), 'choice', api(item, 'refresh'))
    local_only.get(ROOT + RID).respond(200, json=details())
    assert post(editor_client, item, 'refresh', choice=choice).status_code == 303
    assert tuple(db.execute('SELECT title, authors, cover_path FROM items WHERE id=?', (item,)).fetchone()) == ('Old Title', None, None)
    assert _index_keys(db, item) == []
    assert music_catalog.get_release(db, item)['artist_credit'] == 'The Quiet Ferrymen'


@pytest.mark.parametrize('case', ['wrong', 'group', 'missing', 'shape', 'tracks', 'empty', 'format', 'date', 'size', 'offline'])
def test_pressing_guard_bad_refresh_retains_previous_tree(editor_client, db, record, local_only, case):
    release = details(OLD, OLD_GROUP)
    if case == 'wrong':
        release['id'] = RID
    elif case == 'group':
        release['release-group']['id'] = GROUP
    elif case == 'missing':
        del release['release-group']
    elif case == 'shape':
        release['releases'] = []
    elif case == 'tracks':
        release['media'][0]['track-count'] = 2
    elif case == 'empty':
        release['media'] = []
    elif case == 'format':
        release['media'][0]['format'] = 'Vinyl'
    elif case == 'date':
        release['date'] = '2024-02-30'
    elif case == 'size':
        release['ignored'] = 'x' * music_match.MAX_RESPONSE
    if case == 'offline':
        local_only.get(ROOT + OLD).mock(side_effect=httpx.ConnectError('local fixture'))
    else:
        local_only.get(ROOT + OLD).respond(200, json=release)
    before = saved(db)
    assert post(editor_client, record, 'refresh').status_code == (409 if case == 'format' else 502)
    assert before == saved(db) and len(local_only.calls) == 1


@pytest.mark.parametrize('enrich', [False, True])
def test_pressing_guard_discogs_choice_is_explicit_and_bound_to_method(editor_client, db, record, local_only, enrich):
    local_only.get(DC + 'database/search').respond(200, json={'results': [
        {'id': 77, 'type': 'master', 'title': 'Wrong master'},
        {'id': 77, 'type': 'release', 'title': 'Correct', 'format': ['CD']},
        {'id': 78, 'type': 'release', 'title': 'Other pressing', 'format': ['Vinyl']},
    ]})
    local_only.get(DC + 'releases/77').respond(200, json=pressing())
    page = editor_client.get(f'/music/item/{record}/discogs' if enrich else api(record, 'discogs?search=1'))
    action, other = ('discogs', 'discogs/select') if enrich else ('discogs/select', 'discogs')
    choice = hidden(page, 'choice', api(record, action))
    assert 'Wrong master' not in page.text and 'Correct' in page.text and 'Other pressing' in page.text
    assert page.text.count('Use this pressing') == 1 and 'does not match this item' in page.text
    assert '#36 → #77' in page.text and 'name="replace" value="36" required' in page.text
    before = saved(db)
    data = dict(release_id='77', choice=choice, replace='36')
    assert post(editor_client, record, other, **data).status_code == 409
    for bad in (dict(release_id='77'), dict(release_id='77', choice=choice),
                dict(data, replace='37'), dict(data, release_id='78'), dict(data, choice=['', choice])):
        assert post(editor_client, record, action, **bad).status_code == 409
    assert saved(db) == before and len(local_only.calls) == 1
    assert post(editor_client, record, action, **data).status_code == 303
    release = music_catalog.get_release(db, record)
    assert release['musicbrainz_release_id'] == OLD and release['musicbrainz_release_group_id'] == OLD_GROUP
    assert release['discogs_release_id'] == music_catalog.selected_discogs_release_id(db, record) == 77
    assert release['discogs_label'] == ('New pressing label' if enrich else None)
    assert bool(release['discogs_identifiers']) == enrich
    assert any(row['value'] == 'Handwritten' for row in release['identifiers'])
    after = saved(db)
    for table in before.keys() - {'music_releases', 'music_identifiers'}:
        assert before[table] == after[table]
    assert post(editor_client, record, action, **data).status_code == 409
    assert len(local_only.calls) == 2 and saved(db) == after


@pytest.mark.parametrize('case', ['wrong', 'master', 'wrong_master', 'missing_master', 'invalid_master', 'format',
                                  'formats', 'echo', 'rejected', 'network', 'busy'])
def test_pressing_guard_discogs_refresh_refuses_unverified_answers(editor_client, record, db, local_only, case):
    result = pressing(36)
    if case == 'wrong':
        result['id'] = 37
    elif case == 'master':
        result['main_release'] = 36
    elif case == 'wrong_master':
        result['master_id'] += 1
    elif case == 'missing_master':
        del result['master_id']
    elif case == 'invalid_master':
        result['master_id'] = 2**64
    elif case == 'format':
        result['formats'] = [{'name': 'Vinyl'}]
    elif case == 'formats':
        result['formats'] = 'Cassette'
    elif case == 'echo':
        result['notes'] = 'Echo: ' + TOKEN
    lookup = local_only.get(DC + 'releases/36')
    if case == 'network':
        lookup.mock(side_effect=httpx.ConnectError('fixture'))
    else:
        lookup.respond({'rejected': 401, 'busy': 429}.get(case, 200), json=result)
    before = saved(db)
    response = post(editor_client, record, 'discogs/refresh')
    assert response.status_code == 502 and TOKEN not in response.text and saved(db) == before
    assert len(local_only.calls) == 1 and local_only.calls[0].request.headers['authorization'] == 'Discogs token=' + TOKEN


@pytest.mark.parametrize('action', ['discogs/clear', 'discogs/refresh', 'refresh'])
def test_pressing_guard_stale_detail_form_stops_before_lookup(editor_client, db, record, local_only, action):
    choice = hidden(editor_client.get(api(record, 'detail')), 'choice', api(record, action))
    discogs_selection.set_selected_release_id(db, record, 99)
    db.commit()
    before = saved(db)
    assert post(editor_client, record, action, choice=choice).status_code == 409
    assert saved(db) == before and not local_only.calls


@pytest.mark.parametrize('action', ['discogs/clear', 'discogs/refresh', 'discogs/select', 'discogs'])
def test_pressing_guard_conflicting_markers_cannot_win_by_order(editor_client, db, record, action, local_only):
    music_catalog.add_identifier(db, record, 'discogs_release_id', '99')
    db.commit()
    before = saved(db)
    assert post(editor_client, record, action, release_id=99).status_code == 409
    assert saved(db) == before and not local_only.calls


def intervene(conn, uid, record, edit):
    if edit == 'membership':
        libraries.set_membership(conn, 1, uid, 'viewer')
    elif edit == 'move':
        other = libraries.create_library(conn, 'Annex')['id']
        libraries.set_membership(conn, other, uid, 'editor')
        libraries.assign_item(conn, record, other)
    elif edit == 'archive':
        conn.execute('UPDATE libraries SET is_archived=1 WHERE id=1')
    elif edit == 'account':
        conn.execute('UPDATE users SET token_version=token_version+1 WHERE id=?', (uid,))
    elif edit == 'role':
        conn.execute("UPDATE users SET role='viewer' WHERE id=?", (uid,))
    elif edit == 'feature':
        features.set_feature_enabled(conn, 'music', False)
    elif edit == 'token':
        set_setting(conn, 'discogs_token', 'new-fixture')
    elif edit == 'selection':
        discogs_selection.set_selected_release_id(conn, record, 99)
    elif edit == 'track':
        conn.execute("UPDATE music_tracks SET title='New local title'")
    elif edit == 'item':
        conn.execute("UPDATE items SET title='New local album' WHERE id=?", (record,))
    elif edit == 'trash':
        conn.execute('UPDATE items SET deleted_at=CURRENT_TIMESTAMP WHERE id=?', (record,))
    else:
        raise AssertionError(edit)


@pytest.mark.parametrize('action', ['refresh', 'discogs/refresh', 'discogs/select', 'discogs'])
@pytest.mark.parametrize('edit', ['membership', 'move', 'archive', 'account', 'role', 'feature', 'selection',
                                  'track', 'item', 'trash', 'token'])
def test_pressing_guard_during_provider_wait(editor_client, editor_user, db, record, monkeypatch, action, edit):
    intervening = []

    async def answer(*args, **kwargs):
        with get_db() as conn:
            intervene(conn, editor_user['id'], record, edit)
            intervening.append(saved(conn))
        if action == 'refresh':
            return provider_result.found('musicbrainz', musicbrainz.normalise_release(details(OLD, OLD_GROUP)))
        return provider_result.found('discogs', discogs.normalise_release(pressing(36)))

    monkeypatch.setattr(musicbrainz if action == 'refresh' else discogs, 'lookup_release', answer)
    response = post(editor_client, record, action, **({'release_id': '36'} if not action.endswith('refresh') else {}))
    assert response.status_code in (403, 404, 409) and 'New local' not in response.text
    assert intervening == [saved(db)]


@pytest.mark.parametrize('url', ['panel', 'details', 'page'])
@pytest.mark.parametrize('edit', ['account', 'token', 'move', 'selection'])
def test_pressing_guard_stale_search_withholds_results(editor_client, editor_user, db, record, monkeypatch, url, edit):
    async def change_access(*args, **kwargs):
        with get_db() as conn:
            intervene(conn, editor_user['id'], record, edit)
        row = discogs.normalise_release(pressing(36))
        return provider_result.found('discogs', row if url == 'details' else [row])

    monkeypatch.setattr(discogs, 'lookup_release' if url == 'details' else 'search_releases', change_access)
    path = {'panel': api(record, 'discogs?search=1'), 'details': api(record, 'discogs?details=1'),
            'page': f'/music/item/{record}/discogs'}[url]
    result = editor_client.get(path)
    assert result.status_code in (403, 409) and 'Exact pressing' not in result.text and 'Local edition' not in result.text


@pytest.mark.parametrize('action', ['match/save', 'refresh', 'discogs/clear', 'discogs/refresh'])
@pytest.mark.parametrize('edit', ['account', 'selection', 'move', 'track'])
def test_pressing_guard_after_sqlite_wait(editor_client, editor_user, db, record, local_only, monkeypatch, edit, action):
    data = {}
    if action == 'match/save':
        data = dict(review=review(editor_client, record, local_only), replace=OLD, fields=['title'])
    elif action == 'refresh':
        monkeypatch.setattr(musicbrainz, 'lookup_release', AsyncMock(return_value=provider_result.found(
            'musicbrainz', musicbrainz.normalise_release(details(OLD, OLD_GROUP)))))
    elif action == 'discogs/refresh':
        monkeypatch.setattr(discogs, 'lookup_release', AsyncMock(return_value=provider_result.found(
            'discogs', discogs.normalise_release(pressing(36)))))
    waiting = Event()

    @contextmanager
    def writer():
        with get_db() as conn:
            conn.set_trace_callback(lambda sql: waiting.set() if sql == 'BEGIN IMMEDIATE' else None)
            yield conn

    monkeypatch.setattr(music, 'get_db', writer)
    db.execute('BEGIN IMMEDIATE')
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(post, editor_client, record, action, **data)
        try:
            assert waiting.wait(5)
            intervene(db, editor_user['id'], record, edit)
            before = saved(db)
        finally:
            db.commit()
        assert result.result().status_code == (403 if edit == 'account' else 409)
    assert saved(db) == before


@pytest.mark.parametrize('edit', ['account', 'role', 'feature', 'removed', 'membership', 'archive', 'move', 'trash', 'item'])
def test_pressing_guard_music_search_rechecks_target(editor_client, editor_user, record, monkeypatch, edit):
    async def answer(*args, **kwargs):
        assert kwargs['barcode'] == '5050505050531'
        with get_db() as conn:
            if edit == 'removed':
                libraries.remove_membership(conn, 1, editor_user['id'])
            else:
                intervene(conn, editor_user['id'], record, edit)
        return provider_result.found('musicbrainz', [{'title': 'Provider result', 'musicbrainz_release_id': RID}])

    search = AsyncMock(side_effect=answer)
    monkeypatch.setattr(musicbrainz, 'search_releases', search)
    page = editor_client.get(f'/music/add?item_id={record}', follow_redirects=False)
    search.assert_awaited_once()
    assert page.status_code == {'removed': 404, 'archive': 404, 'trash': 404, 'move': 409, 'item': 409}.get(edit, 403)
    assert not any(s in page.text for s in ('Local edition', 'New local album', '5050505050531', 'Provider result'))


@pytest.mark.parametrize('edit', ['account', 'feature', 'removed'])
def test_pressing_guard_general_search_rechecks_access(editor_client, editor_user, record, monkeypatch, edit):
    async def answer(*args, **kwargs):
        with get_db() as conn:
            if edit == 'removed':
                libraries.remove_membership(conn, 1, editor_user['id'])
            else:
                intervene(conn, editor_user['id'], record, edit)
        return provider_result.transport_failed('musicbrainz')

    search = AsyncMock(side_effect=answer)
    monkeypatch.setattr(musicbrainz, 'search_releases', search)
    page = editor_client.get('/music/add?q=Album', follow_redirects=False)
    search.assert_awaited_once()
    assert page.status_code == 403 and 'Local edition' not in page.text


def test_pressing_guard_search_reloads_visible_rows(editor_client, editor_user, record, db, monkeypatch):
    lid = libraries.create_library(db, 'Second collection')['id']
    libraries.set_membership(db, lid, editor_user['id'], 'viewer')
    other = _insert_item(db, title='Before search', media_type='cd', isbn=None, _library_id=lid)
    loc = _insert_location(db, 'Former location')
    db.commit()

    async def answer(*args, **kwargs):
        with get_db() as conn:
            libraries.remove_membership(conn, 1, editor_user['id'])
            libraries.set_membership(conn, lid, editor_user['id'], 'editor')
            conn.execute("UPDATE items SET title='Current title' WHERE id=?", (other,))
            conn.execute("UPDATE locations SET name='Current location' WHERE id=?", (loc,))
        return provider_result.found('musicbrainz', [musicbrainz.normalise_release(details())])

    monkeypatch.setattr(musicbrainz, 'search_releases', answer)
    page = editor_client.get('/music/add?q=Album')
    assert page.status_code == 200 and page.headers['cache-control'] == 'no-store'
    assert [row['id'] for row in page.context['items']] == [other]
    assert [row['id'] for row in page.context['destinations']] == [lid]
    assert all(s in page.text for s in ('Current title', 'Second collection', 'Current location'))
    assert not any(s in page.text for s in ('Before search', 'Local edition', 'Former location'))


@pytest.mark.parametrize('surface', ['panel', 'page'])
def test_pressing_guard_only_typed_search_hits_get_choices(editor_client, record, local_only, surface):
    local_only.get(DC + 'database/search').respond(200, json={'results': [
        {'title': 'Untyped master', 'id': 77, 'uri': '/master/77'},
        {'title': 'No type marker', 'id': 78},
        {'title': 'Contradictory type', 'id': 79, 'type': 'release', 'resource_url': DC + 'masters/79'},
        {'title': 'Real release', 'id': 77, 'type': 'release', 'uri': '/release/77'},
    ]})
    path = api(record, 'discogs?search=1') if surface == 'panel' else f'/music/item/{record}/discogs'
    page = editor_client.get(path)
    assert page.status_code == 200 and len(local_only.calls) == 1
    assert not any(s in page.text for s in ('Untyped master', 'No type marker', 'Contradictory type'))
    assert 'Real release' in page.text and page.text.count('Use this pressing') == 1
    assert page.text.count('name="choice"') == (2 if surface == 'panel' else 1)


@pytest.mark.parametrize('case', ['changed', 'missing', 'same'])
def test_pressing_guard_live_details_respect_saved_master(editor_client, db, record, local_only, case):
    live = pressing(36)
    if case == 'changed':
        live['master_id'] += 1
    elif case == 'missing':
        del live['master_id']
    local_only.get(DC + 'releases/36').respond(200, json=live)
    before = saved(db)
    page = editor_client.get(api(record, 'discogs?details=1'))
    assert page.status_code == 200 and '#36' in page.text and len(local_only.calls) == 1
    assert ('Exact pressing' in page.text) == (case == 'same')
    assert ('Could not load results.' in page.text) == (case != 'same')
    assert saved(db) == before


@pytest.mark.parametrize('case', ['feature', 'self', 'case', 'release_as_group', 'group_as_release'])
@pytest.mark.parametrize('purpose', ['add', 'scan'])
def test_pressing_guard_music_add_validates_before_mutation(editor_client, record, db, monkeypatch, case, purpose):
    rid = OLD_GROUP.upper() if case == 'group_as_release' else RID
    group = {'self': RID, 'case': RID.upper(), 'release_as_group': OLD.upper()}.get(case, GROUP)
    data = {'release_id': rid, 'media_type': 'cd'}
    if purpose == 'scan':
        data['target_item_id'] = _insert_item(db, title='Scan', media_type='cd', isbn=None)
    db.commit()

    async def answer(*args, **kwargs):
        if case == 'feature':
            with get_db() as conn:
                features.set_feature_enabled(conn, 'music', False)
        result = musicbrainz.normalise_release(details(rid, group))
        result['barcode'] = None
        return provider_result.found('musicbrainz', result)

    lookup = AsyncMock(side_effect=answer)
    monkeypatch.setattr(musicbrainz, 'lookup_release', lookup)
    before = saved(db)
    page = editor_client.post('/api/music/add', data=data, follow_redirects=False)
    lookup.assert_awaited_once()
    assert page.status_code == (403 if case == 'feature' else 502)
    musicbrainz.cover_art.assert_not_awaited()
    assert saved(db) == before


def test_pressing_guard_feature_disabled_during_final_add_lock(editor_client, db, monkeypatch):
    looked_up, waiting = Event(), Event()

    @contextmanager
    def writer():
        with get_db() as conn:
            if looked_up.is_set():
                conn.set_trace_callback(lambda sql: waiting.set() if sql == 'BEGIN IMMEDIATE' else None)
            yield conn

    async def answer(*args, **kwargs):
        looked_up.set()
        assert locked.wait(5)
        return provider_result.found('musicbrainz', musicbrainz.normalise_release(details()))

    locked = Event()
    monkeypatch.setattr(music, 'get_db', writer)
    monkeypatch.setattr(musicbrainz, 'lookup_release', answer)
    before = saved(db)
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(editor_client.post, '/api/music/add', data={'release_id': RID}, follow_redirects=False)
        assert looked_up.wait(5)
        db.execute('BEGIN IMMEDIATE')
        try:
            features.set_feature_enabled(db, 'music', False)
            locked.set()
            assert waiting.wait(5)
        finally:
            db.commit()
        assert result.result().status_code == 403
    musicbrainz.cover_art.assert_not_awaited()
    assert saved(db) == before
