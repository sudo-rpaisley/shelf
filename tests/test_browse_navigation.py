"""Follow the rendered links rather than reconstructing pagination in the test."""

from urllib.parse import parse_qs, urlsplit

import pytest

from app import browse_filters
from app.services import libraries
from tests.conftest import _insert_item
from tests.test_ui_phase4_contracts_20261121 import _Markup


def test_each_url_filter_round_trips_reserved_characters_as_one_value():
    value = 'C++ & Schön #1/2? = 30% &page=6'
    fields = {f.name: value for f in browse_filters.FILTERS if f.in_url}
    query = browse_filters.querystring({**fields, 'view': 'list'}, extra=['page=2'])
    assert parse_qs(urlsplit('?' + query).query) == {**{k: [value] for k in fields}, 'page': ['2']}


@pytest.mark.parametrize('sort', ['newest', 'oldest', 'title_asc', 'title_desc', 'author', 'year_asc', 'year_desc', 'recent'])
def test_follow_emitted_pages_with_tied_sort_values(viewer_client, db, sort):
    query = 'C++ & Café #3'
    ids = [_insert_item(db, title=query, authors='Equal', isbn=None, created_at='2026-01-01 00:00:00')
           for _ in range(16)]
    _insert_item(db, title='C', isbn=None)
    db.commit()
    result = viewer_client.get('/api/search', params={'q': query, 'sort': sort, 'per_page': 5})
    found = []
    for page in range(1, 5):
        assert result.status_code == 200
        tree = _Markup(result.text).root
        if page == 1:
            tree = tree.one('template', **{'x-if': "viewMode === 'grid'"})
        found.extend(int(card.attrs['data-item-id']) for card in tree.find_all('a', **{'data-item-id': None}))
        if page == 4:
            assert not tree.find_all(id='load-more')
            break
        href = tree.one(id='load-more').attrs['hx-get']
        params = parse_qs(urlsplit(href).query)
        assert params['q'] == [query] and params['page'] == [str(page + 1)] and params['per_page'] == ['5']
        assert params.get('sort', ['newest']) == [sort]
        result = viewer_client.get(href, headers={'HX-Request': 'true'})
    assert found == (ids[::-1] if sort == 'recent' else ids)


@pytest.mark.parametrize('name', ['C++ & Écho #3', '\tC++ & Écho #3\t'])
def test_series_card_detail_and_browse_share_one_name_identity(viewer_client, db, name):
    private = libraries.create_library(db, 'Another library')['id']
    def issue(title, series, library=1):
        return _insert_item(db, title=title, series_name=series, media_type='digital_comic', isbn=None,
                            created_at='2026-01-01 00:00:00', _library_id=library)

    first = issue('First', ' ' + name + ' ')
    second = issue('Second', name.replace('C++', 'c++'))
    other = issue('Additional membership', 'Other')
    issue('Different non-ASCII name', name.replace('É', 'é'))
    issue('Outside this library', name, private)
    db.executemany('INSERT INTO item_series (item_id, series_name) VALUES (?, ?)', [(other, name), (first, name)])
    db.commit()
    before = tuple(db.iterdump())
    browse = viewer_client.get('/browse?sort=newest')
    rows = browse.context['items']
    assert len(rows) == 3
    assert rows[0]['id'] == first and rows[0]['browse_series_count'] == 2
    card = _Markup(browse.text).root.one('a', **{'data-series-group': ' ' + name + ' '})
    detail = viewer_client.get(card.attrs['href'])
    assert detail.status_code == 200
    assert {i['id'] for i in detail.context['series']['items']} == {first, second, other}
    link = _Markup(detail.text).root.one('a', **{'data-testid': 'series-detail-browse'})
    result = viewer_client.get(link.attrs['href'])
    assert [i['id'] for i in result.context['items']] == [first, second, other]
    assert 'data-series-group=' not in result.text and 'Outside this library' not in result.text
    assert tuple(db.iterdump()) == before
