"""The editor's Add page and its read-only catalogue results."""

from unittest.mock import AsyncMock

import httpx
import pytest

from app.config import MEDIA_TYPES
from app.services import igdb, openlibrary, outbound, provider_result as pr, tmdb
from tests.test_ui_phase4_contracts_20261121 import _Markup


@pytest.mark.parametrize('role', ['admin', 'editor', 'viewer'])
def test_browse_shortcut_and_page_follow_catalogue_access(request, role):
    client = request.getfixturevalue(role + '_client')
    browse = _Markup(client.get('/browse').text).root
    links = browse.find_all('a', **{'data-testid': 'browse-add'})
    for attr in ('data-nav-tab', 'data-nav-menu-tab'):
        entries = browse.find_all('a', **{attr: 'add'})
        assert [link.attrs['href'] for link in entries] == ([] if role == 'viewer' else ['/add'])
    if role == 'viewer':
        assert not links
        refused = client.get('/add', follow_redirects=False)
        assert refused.status_code == 303 and refused.headers['location'] == '/browse'
        assert client.get('/api/title-search?q=Book&review=true').status_code == 403
        assert client.post('/api/items/manual', data={'title': 'Refused'}).status_code == 403
        return
    link, = links
    assert link.attrs['href'] == '/add'
    response = client.get(link.attrs['href'])
    assert response.status_code == 200
    root = _Markup(response.text).root.one(**{'data-add-entry': None})
    assert {o.attrs['value'] for o in root.one('select', name='media_type').find_all('option')} == set(MEDIA_TYPES)
    search = root.one('form', **{'hx-get': '/api/title-search'})
    assert search.one('input', name='review').attrs['value'] == 'true'
    assert not search.find_all('input', name='title')
    root.one('button', type='button', id='add-camera')
    root.one('form', **{'hx-post': '/api/items/manual'}).one('button', type='submit')
    assert not root.find_all('form', **{'hx-post': '/api/scan'})


@pytest.fixture
def configured(db):
    for setting in ('igdb_client_id', 'igdb_client_secret', 'tmdb_api_key'):
        db.execute('INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)', (setting, 'fixture'))
    db.commit()


@pytest.mark.parametrize('kind,service,method,provider', [
    ('book', openlibrary, 'search_books', 'openlibrary'),
    ('manga', openlibrary, 'search_books', 'openlibrary'),
    ('dvd', tmdb, 'search_movies', 'tmdb'),
    ('video_game', igdb, 'search_games', 'igdb'),
    ('digital_game', igdb, 'search_games', 'igdb'),
])
def test_review_is_escaped_editable_data_without_provider_authority(
        db, configured, editor_client, monkeypatch, kind, service, method, provider):
    title = 'A "title" & <b>caffè</b> #2'
    candidate = {'title': title, 'publisher': "D'Arcy", 'publish_year': 2025,
                 'cover_url': 'https://unused.invalid/cover', 'igdb_id': 772111, 'tmdb_id': 992111}
    if provider == 'openlibrary':
        candidate.update(authors='A & B', isbn='9780306406157')
    if provider == 'igdb':
        candidate['developer'] = 'A & B'
    lookup = AsyncMock(return_value=pr.found(provider, [candidate]))
    monkeypatch.setattr(service, method, lookup)
    page = editor_client.get('/add')
    assert page.status_code == 200
    lookup.assert_not_awaited()
    response = editor_client.get('/api/title-search', params={
        'q': 'A & B', 'media_type': kind, 'platform': 'ps5', 'review': 'true',
    })
    assert response.status_code == 200
    lookup.assert_awaited_once()
    assert lookup.await_args.args[0] == 'A & B'
    if provider == 'igdb':
        assert lookup.await_args.kwargs['platform'] == 'ps5'
    root = _Markup(response.text).root
    button = root.one('button', type='button', **{'data-review-add': None})
    assert button.attrs['data-review-type'] == kind
    assert button.attrs['data-title'] == title
    assert button.attrs['data-authors'] == ('' if kind == 'dvd' else 'A & B')
    assert button.attrs['data-publisher'] == "D'Arcy"
    assert button.attrs['data-isbn'] == candidate.get('isbn', '')
    assert button.attrs['data-year'] == '2025'
    assert not root.find_all('b') and not root.find_all('form') and not root.find_all('img')
    assert all(s not in response.text for s in ('772111', '992111', 'unused.invalid', 'data-manual-add'))
    assert db.execute('SELECT count(*) FROM items').fetchone()[0] == 0
    assert db.execute('SELECT count(*) FROM scan_log').fetchone()[0] == 0


@pytest.mark.parametrize('kind,empty', [('book', {'docs': []}), ('dvd', {'results': []}), ('video_game', [])])
def test_unreadable_success_is_not_an_empty_catalogue(configured, editor_client, monkeypatch, kind, empty):
    fetch = AsyncMock(side_effect=[httpx.Response(200, json={}), httpx.Response(200, json=empty)])
    monkeypatch.setattr(igdb, '_get_token', AsyncMock(return_value=pr.found('igdb', 'fixture')))
    monkeypatch.setattr(outbound, 'fetch', fetch)
    monkeypatch.setattr(httpx.AsyncClient, 'get', fetch)
    params = {'q': 'Missing', 'media_type': kind, 'review': True}
    unreadable = editor_client.get('/api/title-search', params=params)
    assert unreadable.status_code == 200 and 'data-search-status="offline"' in unreadable.text
    assert 'data-manual-add' not in unreadable.text
    miss = editor_client.get('/api/title-search', params=params)
    assert miss.status_code == 200 and 'data-search-status' not in miss.text
    assert 'data-manual-add-title="Missing"' in miss.text
    assert fetch.await_count == 2


@pytest.mark.parametrize('kind', ['auto', 'unknown', 'cd', 'vinyl', 'magazine', 'cassette'])
def test_review_cannot_fall_back_to_book_search(editor_client, monkeypatch, kind):
    lookup = AsyncMock()
    monkeypatch.setattr(openlibrary, 'search_books', lookup)
    response = editor_client.get('/api/title-search', params={'q': 'Another title', 'media_type': kind, 'review': True})
    assert response.status_code == 400
    lookup.assert_not_awaited()


@pytest.mark.parametrize('result,notice', [
    (pr.transport_failed('openlibrary'), 'offline'),
    (pr.no_match('openlibrary', status=503), 'offline'),
    (pr.rejected('openlibrary', status=403), 'rejected'),
    (pr.rate_limited('openlibrary'), 'quota'),
    (pr.no_match('openlibrary', status=200), None),
])
def test_only_a_real_miss_offers_the_query_as_a_title(editor_client, monkeypatch, result, notice):
    monkeypatch.setattr(openlibrary, 'search_books', AsyncMock(return_value=result))
    response = editor_client.get('/api/title-search', params={'q': 'A & B', 'review': True})
    assert response.status_code == 200
    root = _Markup(response.text).root
    assert not root.find_all('form') and 'data-review-add' not in response.text
    if notice:
        root.one(**{'data-search-status': notice})
        assert 'data-manual-add' not in response.text and 'No books found' not in response.text
    else:
        button = root.one('button', **{'data-manual-add': None})
        assert button.attrs['data-manual-add-title'] == 'A & B'


@pytest.mark.parametrize('mode', ['add', 'wishlist'])
def test_work_without_isbn_can_be_reviewed_but_only_collection_has_quick_add(editor_client, monkeypatch, mode):
    books = [{'title': 'Work only'}, {'title': 'Edition', 'isbn': '9780306406157'}]
    monkeypatch.setattr(openlibrary, 'search_books', AsyncMock(return_value=pr.found('openlibrary', books)))
    response = editor_client.get('/api/title-search', params={'q': 'Work', 'mode': mode})
    assert response.status_code == 200
    root = _Markup(response.text).root
    assert [b.attrs['data-isbn'] for b in root.find_all('button', **{'data-review-add': None})] == ['', '9780306406157']
    quick = root.find_all('form', **{'hx-post': '/api/books/add'})
    assert len(quick) == (1 if mode == 'add' else 0)
    if quick:
        assert quick[0].one('input', name='isbn').attrs['value'] == '9780306406157'


def test_game_search_requests_and_transfers_the_developer_credit(configured, editor_client, monkeypatch):
    fetch = AsyncMock(return_value=httpx.Response(200, json=[{
        'id': 201, 'name': 'Game with credits', 'involved_companies': [
            {'company': {'name': 'First studio'}, 'developer': True},
            {'company': {'name': 'Second studio'}, 'publisher': True},
        ],
    }]))
    monkeypatch.setattr(igdb, '_get_token', AsyncMock(return_value=pr.found('igdb', 'fixture')))
    monkeypatch.setattr(outbound, 'fetch', fetch)
    response = editor_client.get('/api/title-search', params={'media_type': 'video_game', 'q': 'credits', 'review': True})
    assert response.status_code == 200
    fetch.assert_awaited_once()
    assert 'involved_companies.developer' in fetch.await_args.kwargs['content']
    button = _Markup(response.text).root.one('button', **{'data-review-add': None})
    assert button.attrs['data-authors'] == 'First studio'
    assert button.attrs['data-publisher'] == 'Second studio'
