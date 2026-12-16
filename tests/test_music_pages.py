"""Paging the local catalogue must not search the release provider."""

import html
import re
from urllib.parse import parse_qs, urlsplit
from unittest.mock import AsyncMock

import pytest

from app.config import MUSIC_MEDIA_TYPES
from app.services import item_write, libraries, musicbrainz
from tests.conftest import _insert_item


def _album(db, title="Same", artist="Artist", kind="cd", library=1):
    return _insert_item(db, title=title, authors=artist, isbn=None, media_type=kind, _library_id=library)


def _ids(response):
    assert response.status_code == 200
    return [int(value) for value in re.findall(r'href="/music/item/(\d+)"', response.text)]


def test_all_formats_and_tied_titles_cross_multiple_pages_once(db, viewer_client, monkeypatch):
    lookup = AsyncMock()
    monkeypatch.setattr(musicbrainz, "search_releases", lookup)
    kinds = sorted(MUSIC_MEDIA_TYPES)
    last = _album(db, artist="Zed")
    middle = [
        _album(db, "Same" if i % 2 else "SAME", "artist", kinds[i % len(kinds)]) for i in range(499)
    ]
    first = _album(db, artist=None)
    db.commit()

    one = viewer_client.get("/music/add")
    two = viewer_client.get("/music/add?page=2")
    three = viewer_client.get("/music/add?page=3")
    assert _ids(one) == [first, *middle[:249]]
    assert _ids(two) == middle[249:]
    assert _ids(three) == [last]
    assert 'rel="prev"' not in one.text and 'rel="next"' not in three.text
    assert 'href="/music/add?page=2#music-catalogue"' in one.text
    assert 'href="/music/add?page=1#music-catalogue"' in two.text
    assert 'href="/music/add?page=3#music-catalogue"' in two.text
    lookup.assert_not_awaited()


def test_only_live_accessible_music_counts_towards_pages(db, viewer_client):
    private = libraries.create_library(db, "Private")
    _album(db, "Hidden album", library=private["id"])
    _album(db, "Printed book", kind="book")
    removed = _album(db, "Trashed album")
    item_write.trash_item(db, removed)
    ids = [_album(db) for _ in range(250)]
    db.commit()

    response = viewer_client.get("/music/add?page=2")
    assert _ids(response) == ids
    assert response.context["page"] == response.context["pages"] == 1
    assert 'rel="next"' not in response.text
    assert "Hidden album" not in response.text and "Trashed album" not in response.text


def test_empty_catalogue_handles_stale_bookmark(viewer_client):
    response = viewer_client.get("/music/add?page=999999999999999999999")
    assert _ids(response) == []
    assert "No music releases are catalogued yet" in response.text


@pytest.mark.parametrize("page", ["0", "-1", "abc"])
def test_invalid_page_is_rejected(viewer_client, page):
    assert viewer_client.get("/music/add", params={"page": page}).status_code == 422


def test_local_filters_together_and_separately_use_literal_unicode_text(db, viewer_client, monkeypatch):
    lookup = AsyncMock()
    monkeypatch.setattr(musicbrainz, "search_releases", lookup)
    cd = _album(db, "100%_Hits", "Björk", "cd")
    vinyl = _album(db, "100%_Hits", "Björk", "vinyl")
    other = _album(db, "100 More Hits", "Björk", "cd")
    cover = _album(db, "100%_Hits", "The Covers", "cd")
    db.commit()

    def find(**params):
        return set(_ids(viewer_client.get("/music/add", params=params)))

    assert find(local_title=" 100%_ ") == {cd, vinyl, cover}
    assert find(local_artist=" BJÖRK ") == {cd, vinyl, other}
    assert find(local_format="cd") == {cd, other, cover}
    assert find(local_title="100%_", local_artist="jör", local_format="vinyl") == {vinyl}
    assert find(local_title="  ", local_artist="") == {cd, vinyl, other, cover}
    lookup.assert_not_awaited()


def test_page_links_retain_only_the_local_filters(db, viewer_client):
    params = {"local_title": "Hits #1", "local_artist": "A&B + C", "local_format": "vinyl"}
    ids = [_album(db, "Hits #1", "A&B + C", "vinyl") for _ in range(251)]
    _album(db, "Hits #1", "A&B + C", "cd")
    db.commit()
    first = viewer_client.get("/music/add", params=params)
    assert _ids(first) == ids[:250]
    href = html.unescape(re.search(r'rel="next" href="([^"]+)"', first.text)[1])
    assert parse_qs(urlsplit(href).query) == {k: [v] for k, v in {**params, "page": "2"}.items()}
    second = viewer_client.get(href)
    assert _ids(second) == [ids[-1]]
    back = html.unescape(re.search(r'rel="prev" href="([^"]+)"', second.text)[1])
    assert _ids(viewer_client.get(back)) == ids[:250]


def test_hidden_and_trashed_matches_give_a_filter_empty_state(db, viewer_client):
    private = libraries.create_library(db, "Private")
    _album(db, "Hidden album", "Local singer", library=private["id"])
    removed = _album(db, "Removed album", "Local singer")
    item_write.trash_item(db, removed)
    _album(db, "Other album")
    db.commit()
    response = viewer_client.get("/music/add?local_artist=Local+singer")
    assert _ids(response) == []
    assert "No music matches these filters" in response.text and "Clear filters" in response.text
    assert "Hidden album" not in response.text and "Removed album" not in response.text


@pytest.mark.parametrize("params", [{"local_format": "book"}, {"local_artist": "a" * 201}, {"local_title": "t" * 201}])
def test_rejects_non_music_format_or_overlong_terms(viewer_client, params):
    assert viewer_client.get("/music/add", params=params).status_code == 422
