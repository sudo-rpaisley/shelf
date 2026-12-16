"""Paging the local catalogue must not search the release provider."""

import re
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
