"""Home recents and the matching ungrouped Browse continuation."""

import pytest
from fastapi.testclient import TestClient

from app.services import author_index, item_write, libraries
from tests.conftest import _insert_item
from tests.test_ui_phase4_contracts_20261121 import _Markup


def _cards(node):
    return [int(card.attrs['data-recent-item']) for card in node.find_all('li', **{'data-recent-item': None})]


@pytest.mark.parametrize('count', [0, 1, 8, 9, 24, 25, 80])
def test_recent_row_boundaries_and_order(admin_client, db, count):
    ids = [_insert_item(db, title=f'Tied {n}', isbn=None, created_at='2026-05-01 00:00:00') for n in range(count)]
    if ids:
        db.execute("UPDATE items SET created_at = '2026-05-02 00:00:00' WHERE id = ?", (ids[0],))
    db.commit()
    before = tuple(db.iterdump())
    response = admin_client.get('/')
    assert response.status_code == 200
    assert tuple(db.iterdump()) == before
    shelf = _Markup(response.text).root.one('section', **{'data-recent-shelf': None})
    if not count:
        assert 'Your collection is empty.' in shelf.text
        assert not shelf.find_all('template') and not shelf.find_all('button')
        return
    expected = [ids[0], *ids[:0:-1]][:24]
    row = shelf.one('ul', id='home-recent-row')
    inert = shelf.one('template', **{'data-recent-overflow': None})
    assert _cards(row) == expected[:8]
    assert _cards(inert) == expected[8:]
    assert int(inert.attrs['data-recent-total']) == len(expected)
    assert [item['id'] for item in response.context['recent_items']] == expected
    row.one('li', **{'data-recent-terminal': None}).one('a', href='/browse?sort=recent')


def test_recent_visibility_precedes_the_limit_and_includes_shared_wishes_only(viewer_client, viewer_user, db):
    other = libraries.create_library(db, 'Other library')['id']
    ids = [_insert_item(db, title=f'Visible {i}', isbn=None) for i in range(22)]
    shared = _insert_item(db, title='Shared wish', isbn=None, wishlisted=True)
    mine = _insert_item(db, title='My wish', isbn=None, personal_user_id=viewer_user['id'],
                        personal_state={'wishlist': 1})
    _insert_item(db, title='Hidden title', isbn=None, _library_id=other)
    gone = _insert_item(db, title='Trashed title', isbn=None)
    item_write.trash_item(db, gone)
    db.commit()
    html = viewer_client.get('/').text
    assert 'Hidden title' not in html and 'Trashed title' not in html
    root = _Markup(html).root
    assert _cards(root) == [mine, shared, *ids[::-1]]
    assert 'Wishlist' in root.one('a', href=f'/item/{shared}').text
    assert 'Wishlist' not in root.one('a', href=f'/item/{mine}').text


def test_only_matching_indexed_credits_link_to_browse(admin_client, db):
    authors = 'First Creator, Second - narrator'
    item = _insert_item(db, title='Recent <Title>', authors=authors, isbn=None)
    author_index.reindex_item(db, item, authors)
    indexed = author_index.authors_for(db, item)[0][0]
    stale = _insert_item(db, title='Stale', authors='Current Name', isbn=None)
    author_index.reindex_item(db, stale, 'Former Name')
    _insert_item(db, title='Unindexed', authors='Plain Credit', isbn=None)
    db.commit()
    html = admin_client.get('/').text
    shelf = _Markup(html).root.one('section', **{'data-recent-shelf': None})
    link = shelf.one('a', **{'data-creator-link': None})
    assert link.attrs['href'] == f'/browse?author_filter={indexed}' and link.text == 'First Creator'
    assert not link.within(shelf.one('a', href=f'/item/{item}'))
    assert 'Full credit: ' + authors in shelf.text
    assert 'Current Name' in shelf.text and 'Plain Credit' in shelf.text and 'Former Name' not in shelf.text
    assert 'Recent &lt;Title&gt;' in html and 'Recent <Title>' not in html
    assert [row['id'] for row in admin_client.get(link.attrs['href']).context['items']] == [item]


def test_individual_additions_continue_through_browse_and_htmx_pages(admin_client, db):
    ids = [_insert_item(db, title=f'Issue {n}', isbn=None, media_type='digital_comic', series_name='Collection',
                        created_at='2026-01-01 00:00:00') for n in range(65)]
    editions = [_insert_item(db, title='Linked', isbn=None, media_type=kind,
                             created_at='2026-01-01 00:00:00') for kind in ('book', 'ebook')]
    db.execute('INSERT INTO item_links (item_a_id, item_b_id) VALUES (?, ?)', editions)
    db.commit()
    expected = (ids + editions)[::-1]
    assert _cards(_Markup(admin_client.get('/').text).root) == expected[:24]
    browse = admin_client.get('/browse?sort=recent')
    assert [i['id'] for i in browse.context['items']] == expected[:len(browse.context['items'])]
    assert 'sort=recent' in browse.context['load_more_url']
    assert '<option value="recent" selected>' in browse.text
    for view, tag in [('grid', 'a'), ('list', 'tr')]:
        actual = []
        for page in range(1, 5):
            response = admin_client.get(f'/api/search?sort=recent&view={view}&per_page=7&page={page}',
                                        headers={'HX-Request': 'true'})
            assert response.status_code == 200
            actual.extend(int(n.attrs['data-item-id']) for n in _Markup(response.text).root.find_all(
                tag, **{'data-item-id': None}))
        assert actual == expected[:28]
    ordinary = admin_client.get('/browse?sort=newest')
    assert 'data-series-group="Collection"' in ordinary.text and 'data-media-group=' in ordinary.text


def test_recent_shelf_links_follow_the_asgi_mount(admin_client, db):
    from app.main import app

    item = _insert_item(db, title='Mounted', authors='Ash', cover_path='covers/test.jpg', isbn=None)
    author_index.reindex_item(db, item, 'Ash')
    db.commit()
    mounted = TestClient(app, base_url='https://testserver', root_path='/ingress/test')
    mounted.cookies.update(admin_client.cookies)
    mounted.headers.update(admin_client.headers)
    try:
        shelf = _Markup(mounted.get('/').text).root.one('section', **{'data-recent-shelf': None})
        assert all(a.attrs['href'].startswith('/ingress/test/') for a in shelf.find_all('a'))
        shelf.one('a', href=f'/ingress/test/item/{item}')
        shelf.one('img', src='/ingress/test/covers/test.jpg')
        shelf.one('script', src='/ingress/test/static/js/home-recents.js')
    finally:
        mounted.close()
