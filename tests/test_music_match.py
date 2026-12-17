"""Existing-item matches use the real client, editor gates and SQLite transaction."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from html import unescape
import json
from pathlib import Path
import re
from threading import Event
from unittest.mock import patch

import httpx
import pytest
import respx

from app import auth, features
from app.services import libraries, lists, music_catalog, music_match
from tests.conftest import _insert_item, _insert_location


RID = "c0de0000-0000-4000-8000-000000000c01"
GROUP = "9e000000-0000-4000-8000-000000000c00"
ROOT = "https://musicbrainz.org/ws/2/release/"
FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def pressing():
    return json.loads((FIXTURES / f"musicbrainz_release_{RID}.json").read_text())


@pytest.fixture
def provider(pressing):
    with respx.mock(assert_all_called=False) as stub:
        stub.get(ROOT).respond(200, json={"releases": [pressing]})
        stub.get(ROOT + RID).respond(200, json=pressing)
        yield stub


@pytest.fixture
def item(db):
    item_id = _insert_item(db, title="My pressing", authors="Local artist", publisher="My label",
                           isbn=None, media_type="cd", publish_year=2001, notes="Signed", upc="5050505050531")
    db.commit()
    return item_id


def _url(item):
    return f"/api/music/items/{item}/match"


def _local_release(db, item, title):
    # The normal provider writer deliberately requires an exact release ID.
    db.execute("INSERT INTO music_releases(item_id, edition_notes) VALUES (?, 'signed')", (item,))
    disc = db.execute("INSERT INTO music_media(item_id, position) VALUES (?, 1)", (item,)).lastrowid
    db.execute("INSERT INTO music_tracks(medium_id, position, title) VALUES (?, 1, ?)", (disc, title))


def _review_pressing(client, item, pressing):
    with respx.mock(assert_all_mocked=True, assert_all_called=True) as stub:
        stub.get(ROOT + RID).respond(200, json=pressing)
        page = client.post(_url(item), data={"release_id": RID})
    assert page.status_code == 200
    return page.text


def _preview(client, item):
    response = client.post(_url(item), data={"release_id": RID})
    assert response.status_code == 200
    assert "Lantern Song" in response.text and "TMS 303" in response.text
    assert "1999-03-08" in response.text and "CD · US" in response.text
    assert 'name="fields" value="title"' in response.text
    assert not re.search(r'<input[^>]+name="fields"[^>]*checked', response.text)
    return re.search(r'name="review" value="([^"]+)"', response.text)[1]


def _save(client, item, review, *fields):
    return client.post(_url(item) + "/save", data={"review": review, "fields": list(fields)},
                       follow_redirects=False)


def test_search_preview_then_selective_save(editor_client, db, item, provider):
    location = _insert_location(db, "Record shelf")
    db.execute("UPDATE items SET location_id=?, cover_path='covers/local.jpg' WHERE id=?", (location, item))
    db.execute("INSERT INTO lists (slug, name) VALUES ('favourites', 'Favourites')")
    lists.add(db, "favourites", item)
    collection = db.execute("INSERT INTO collections (name) VALUES ('Live recordings')").lastrowid
    db.execute("INSERT INTO collection_items(collection_id, item_id) VALUES (?, ?)", (collection, item))
    music_catalog.add_identifier(db, item, "discogs_release_id", "93")
    db.execute("INSERT INTO item_copies (item_id, copy_number, copy_barcode) VALUES (?, 1, 'MY-COPY')", (item,))
    db.commit()
    before = dict(db.execute("SELECT * FROM items WHERE id=?", (item,)).fetchone())
    response = editor_client.post(_url(item), data={
        "q": "Copper", "artist": "Ferrymen", "barcode": "5050505050531", "catalog_number": "TMS 303",
    })
    assert RID in response.text and 'name="review"' not in response.text
    query = provider.calls[0].request.url.params["query"]
    assert all(key in query for key in ('release:"Copper"', 'artist:"Ferrymen"',
                                        'barcode:"5050505050531"', 'catno:"TMS 303"'))
    token = _preview(editor_client, item)
    assert music_catalog.get_release(db, item) is None
    assert dict(db.execute("SELECT * FROM items WHERE id=?", (item,)).fetchone()) == before
    response = _save(editor_client, item, token, "authors", "publish_year")
    assert response.status_code == 303 and response.headers["location"] == f"/music/item/{item}"
    assert len(provider.calls) == 2  # search and preview only, no Save lookup or cover fetch
    after = dict(db.execute("SELECT * FROM items WHERE id=?", (item,)).fetchone())
    assert after == {**before, "authors": "The Quiet Ferrymen", "publish_year": 1999,
                     "updated_at": after["updated_at"]}
    assert after["location_id"] == location and after["cover_path"] == "covers/local.jpg"
    assert lists.is_member(db, "favourites", item)
    assert db.execute("SELECT 1 FROM collection_items WHERE collection_id=? AND item_id=?", (collection, item)).fetchone()
    release = music_catalog.get_release(db, item)
    assert release["musicbrainz_release_id"] == RID
    assert release["musicbrainz_release_group_id"] == GROUP
    assert release["media"][0]["tracks"][0]["title"] == "Lantern Song"
    assert [(r["identifier_type"], r["value"]) for r in release["identifiers"]] == [("discogs_release_id", "93")]
    assert db.execute("SELECT copy_barcode FROM item_copies WHERE item_id=?", (item,)).fetchone()[0] == "MY-COPY"
    page = editor_client.get(response.headers["location"])
    assert "Refresh metadata" in page.text and "Match MusicBrainz release" not in page.text
    assert _save(editor_client, item, token, "title").status_code == 409
    assert editor_client.post(_url(item), data={"release_id": RID}).status_code == 409
    assert len(provider.calls) == 2


def test_attach_only_leaves_all_local_values_intact(editor_client, db, item, provider):
    detail = editor_client.get(f"/api/music/items/{item}/detail")
    assert f'href="/music/item/{item}"' in detail.text
    assert f'href="/music/add?item_id={item}"' in detail.text
    page = editor_client.get(f"/music/item/{item}")
    assert f'action="{_url(item)}"' in page.text
    before = tuple(db.execute("SELECT * FROM items WHERE id=?", (item,)).fetchone())
    token = _preview(editor_client, item)
    assert _save(editor_client, item, token).status_code == 303
    assert tuple(db.execute("SELECT * FROM items WHERE id=?", (item,)).fetchone()) == before
    assert music_catalog.get_release(db, item)["musicbrainz_release_id"] == RID


def test_review_is_bound_to_reviewer_item_and_fields(editor_client, admin_user, db, item, provider):
    other = _insert_item(db, isbn=None, media_type="cd")
    db.commit()
    token = _preview(editor_client, item)
    assert _save(editor_client, other, token).status_code == 409
    assert _save(editor_client, item, token + "tampered").status_code == 409
    assert _save(editor_client, item, token, "notes").status_code == 409
    editor_client.cookies.set("access_token", auth.create_token(admin_user["id"], "admin", "admin"))
    assert _save(editor_client, item, token).status_code == 409
    assert db.execute("SELECT count(*) FROM music_releases").fetchone()[0] == 0


def test_changing_discogs_choice_invalidates_review_even_without_a_release_row(editor_client, db, item, provider):
    token = _preview(editor_client, item)
    music_catalog.add_identifier(db, item, "discogs_release_id", "91")
    db.commit()
    assert _save(editor_client, item, token, "title").status_code == 409
    assert music_catalog.get_release(db, item) is None
    assert music_catalog.get_identifiers(db, item)[0]["value"] == "91"


def test_hidden_discogs_choice_invalidates_an_unbound_release_review(editor_client, db, item, provider):
    _local_release(db, item, "Original track")
    db.commit()
    token = _preview(editor_client, item)
    music_catalog.add_identifier(db, item, "discogs_release_id", "99", source="discogs")
    db.commit()
    before = music_catalog.get_release(db, item)
    assert not before["discogs_fresh"] and not before["discogs_identifiers"]
    assert music_catalog.selected_discogs_release_id(db, item) == 99
    assert _save(editor_client, item, token, "title").status_code == 409
    assert music_catalog.get_release(db, item) == before
    assert music_catalog.selected_discogs_release_id(db, item) == 99
    assert db.execute("SELECT title FROM items WHERE id=?", (item,)).fetchone()[0] == "My pressing"


@pytest.mark.parametrize("change", ["insert", "edit"])
def test_stale_media_without_release(editor_client, db, item, provider, change):
    def add_track(title):
        medium = db.execute("INSERT INTO music_media(item_id, position) VALUES (?, 1)", (item,)).lastrowid
        db.execute("INSERT INTO music_tracks(medium_id, position, title) VALUES (?, 1, ?)", (medium, title))
        db.commit()
        return medium

    if change == "edit":
        medium = add_track("Old track")
    assert music_catalog.get_release(db, item) is None
    token = _preview(editor_client, item)
    if change == "edit":
        db.execute("UPDATE music_tracks SET title='New local track' WHERE medium_id=?", (medium,))
        db.commit()
    else:
        medium = add_track("New local track")
    assert _save(editor_client, item, token, "title").status_code == 409
    tracks = db.execute("SELECT title FROM music_tracks WHERE medium_id=?", (medium,))
    assert [row[0] for row in tracks] == ["New local track"]
    assert music_catalog.get_release(db, item) is None
    assert db.execute("SELECT title FROM items WHERE id=?", (item,)).fetchone()[0] == "My pressing"


@pytest.mark.parametrize("change", ["item", "release", "track", "expired", "trashed", "feature"])
def test_stale_or_unavailable_review(editor_client, db, item, provider, change, monkeypatch):
    _local_release(db, item, "Local")
    db.commit()
    if change == "expired":
        monkeypatch.setattr(music_match, "REVIEW_SECONDS", -1)
    token = _preview(editor_client, item)
    if change == "item":
        db.execute("UPDATE items SET authors='New edit' WHERE id=?", (item,))
    elif change == "release":
        db.execute("UPDATE music_releases SET country='GB' WHERE item_id=?", (item,))
    elif change == "track":
        db.execute("UPDATE music_tracks SET title='Later'")
    elif change == "trashed":
        db.execute("UPDATE items SET deleted_at=CURRENT_TIMESTAMP WHERE id=?", (item,))
    elif change == "feature":
        features.set_feature_enabled(db, "music", False)
    db.commit()
    before = music_catalog.get_release(db, item)
    response = _save(editor_client, item, token, "title")
    assert response.status_code == {"trashed": 404, "feature": 403}.get(change, 409)
    assert music_catalog.get_release(db, item) == before
    assert db.execute("SELECT title FROM items WHERE id=?", (item,)).fetchone()[0] == "My pressing"


@pytest.mark.parametrize("trash", [False, True])
def test_release_taken_after_preview_is_not_restored_or_rebound(editor_client, db, item, provider, trash):
    token = _preview(editor_client, item)
    other = _insert_item(db, isbn=None, media_type="cd", title="Other pressing",
                         deleted_at="2026-01-01" if trash else None)
    music_catalog.save_release(db, other, {"musicbrainz_release_id": RID})
    db.commit()
    response = _save(editor_client, item, token, "title")
    assert response.status_code == 409 and "Other pressing" not in response.text
    assert music_catalog.get_release(db, item) is None
    assert bool(db.execute("SELECT deleted_at FROM items WHERE id=?", (other,)).fetchone()[0]) == trash
    again = editor_client.post(_url(item), data={"release_id": RID})
    assert 'role="alert"' in again.text and 'name="review"' not in again.text


def test_cannot_match_item_in_another_library(editor_client, db, item, provider):
    second = libraries.create_library(db, "Other library")["id"]
    libraries.assign_item(db, item, second)
    db.commit()
    response = editor_client.post(_url(item), data={"release_id": RID})
    assert response.status_code == 404 and "My pressing" not in response.text
    assert not provider.calls


def test_global_slot_in_another_library_discloses_no_details(editor_client, db, item, provider):
    second = libraries.create_library(db, "Hidden library")["id"]
    holder = _insert_item(db, isbn=None, media_type="cd", title="Hidden title", _library_id=second)
    music_catalog.save_release(db, holder, {"musicbrainz_release_id": RID})
    db.commit()
    page = editor_client.post(_url(item), data={"release_id": RID})
    assert 'role="alert"' in page.text and 'name="review"' not in page.text
    assert "Hidden title" not in page.text and "Hidden library" not in page.text
    assert music_catalog.get_release(db, item) is None


def test_catalogue_path_to_later_music_item(editor_client, db, item):
    for i in range(250):
        _insert_item(db, title=f"CD {i}", authors="Earlier", media_type="cd", isbn=None)
    db.commit()
    link = f'href="/music/item/{item}"'
    music = editor_client.get("/music/add")
    detail = editor_client.get(f"/item/{item}")
    assert music.status_code == detail.status_code == 200
    assert link not in music.text
    assert "My pressing" in detail.text and f'hx-get="/api/music/items/{item}/detail"' in detail.text
    assert link in editor_client.get(f"/api/music/items/{item}/detail").text
    assert "Match MusicBrainz release" in editor_client.get(f"/music/item/{item}").text


def test_catalogue_link_requires_music_type_and_feature(editor_client, db, item):
    book = _insert_item(db, media_type="book")
    db.commit()
    assert f'hx-get="/api/music/items/{book}/detail"' not in editor_client.get(f"/item/{book}").text
    features.set_feature_enabled(db, "music", False)
    db.commit()
    assert f'hx-get="/api/music/items/{item}/detail"' not in editor_client.get(f"/item/{item}").text


def test_viewer_cannot_use_the_workflow(viewer_client, item, provider):
    assert f'href="/music/item/{item}"' not in viewer_client.get(f"/api/music/items/{item}/detail").text
    assert "Match MusicBrainz release" not in viewer_client.get(f"/music/item/{item}").text
    assert viewer_client.post(_url(item), data={"q": "Test"}).status_code == 403
    assert viewer_client.post(_url(item), data={"release_id": RID}).status_code == 403
    assert _save(viewer_client, item, "invalid").status_code == 403
    assert not provider.calls


def test_csrf_and_invalid_id_refused_before_lookup(editor_client, item, provider):
    assert editor_client.post(_url(item), data={"release_id": "not-an-id"}).status_code == 400
    del editor_client.headers["X-CSRF-Token"]
    assert editor_client.post(_url(item), data={"release_id": RID}).status_code == 403
    assert _save(editor_client, item, "invalid").status_code == 403
    assert not provider.calls


@pytest.mark.parametrize("problem", ["wrong-id", "group-as-release", "vinyl", "oversize", "bad-track", "miss"])
def test_refuses_bad_preview_without_a_save_form(editor_client, db, item, pressing, problem):
    if problem == "wrong-id":
        pressing["id"] = RID[:-1] + "2"
    elif problem == "group-as-release":
        pressing["release-group"]["id"] = RID
    elif problem == "vinyl":
        pressing["media"][0]["format"] = '12" Vinyl'
    elif problem == "oversize":
        pressing["ignored"] = "a" * (1024 * 1024)
    elif problem == "bad-track":
        pressing["media"][0]["tracks"][0]["length"] = "too long"
    with respx.mock() as stub:
        stub.get(ROOT + RID).respond(404 if problem == "miss" else 200, json=pressing)
        page = editor_client.post(_url(item), data={"release_id": RID})
    assert 'role="alert"' in page.text and 'name="review"' not in page.text
    assert music_catalog.get_release(db, item) is None


@pytest.mark.parametrize("lookup", [False, True], ids=["search", "review"])
@pytest.mark.parametrize("overflow", [False, True], ids=["at-limit", "over-limit"])
def test_streamed_match_response_limit(editor_client, db, item, pressing, lookup, overflow):
    # No Content-Length. A complete, valid JSON document fits exactly; accepting
    # a truncated prefix instead of refusing the larger stream would expose it.
    payload = json.dumps(pressing if lookup else {"releases": [pressing]}).encode()
    pulled = []

    class Body(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            for chunk in [payload, b" " * (music_match.MAX_RESPONSE - len(payload))]:
                pulled.append(len(chunk))
                yield chunk
            if overflow:
                pulled.append(1)
                yield b" "
                pulled.append(1)
                yield b" "

        async def aclose(self):
            self.closed = True

    body = Body()
    transport = httpx.MockTransport(lambda request: httpx.Response(200, stream=body))
    data = {"release_id": RID} if lookup else {"q": "Copper"}
    before = dict(db.execute("SELECT * FROM items WHERE id=?", (item,)).fetchone())
    with patch.object(httpx, "AsyncClient", return_value=httpx.AsyncClient(transport=transport)):
        page = editor_client.post(_url(item), data=data)
    assert page.status_code == 200 and body.closed
    assert sum(pulled) == music_match.MAX_RESPONSE + int(overflow)
    if overflow:
        assert 'role="alert"' in page.text and "MusicBrainz could not be reached." in page.text
        assert 'name="release_id"' not in page.text and 'name="review"' not in page.text
        assert f'{_url(item)}/save' not in page.text
    elif lookup:
        assert 'name="review"' in page.text and "Lantern Song" in page.text
    else:
        assert f'name="release_id" value="{RID}"' in page.text
    assert music_catalog.get_release(db, item) is None
    assert dict(db.execute("SELECT * FROM items WHERE id=?", (item,)).fetchone()) == before


@pytest.mark.parametrize("problem", [
    "media-object", "medium-entry", "missing-media", "tracks-object", "track-entry",
    "empty-tracks", "missing-tracks", "truncated", "release-total", "missing-disc", "boolean-total",
])
def test_malformed_listing_is_refused(editor_client, db, item, pressing, problem):
    _local_release(db, item, "Original track")
    db.commit()
    before = music_catalog.get_release(db, item)
    medium = pressing["media"][0]
    if problem == "media-object":
        pressing["media"] = {"format": "Vinyl", "position": 1, "tracks": []}
    elif problem == "medium-entry":
        pressing["media"].append(None)
    elif problem == "missing-media":
        del pressing["media"]
    elif problem == "tracks-object":
        medium["tracks"] = {"title": "Wrong container"}
    elif problem == "track-entry":
        medium["tracks"] = [None]
    elif problem == "empty-tracks":
        medium.update({"tracks": [], "track-count": 0})
    elif problem == "missing-tracks":
        del medium["tracks"]
    elif problem == "truncated":
        medium["track-count"] = 2
    elif problem == "release-total":
        pressing["track-count"] = 2
    elif problem == "missing-disc":
        pressing["media-count"] = 2
    else:
        pressing["track-count"] = True
    page = _review_pressing(editor_client, item, pressing)
    assert 'role="alert"' in page and 'name="review"' not in page
    assert music_catalog.get_release(db, item) == before
    assert before["media"][0]["tracks"][0]["title"] == "Original track"


def test_search_hit_does_not_need_a_track_listing(editor_client, item, pressing):
    del pressing["media"][0]["tracks"]
    with respx.mock() as stub:
        stub.get(ROOT).respond(200, json={"releases": [pressing]})
        page = editor_client.post(_url(item), data={"q": "Copper"})
    assert page.status_code == 200 and f'name="release_id" value="{RID}"' in page.text
    assert 'name="review"' not in page.text


@pytest.mark.parametrize("locale, message", [
    ("it", "Nessuna uscita corrisponde alla ricerca."),
    ("zh-CN", "未找到匹配的发行版。"),
])
def test_missing_pressing_explained_in_the_readers_language(editor_client, item, monkeypatch, locale, message):
    monkeypatch.setenv("SHELF_I18N", "on")
    with respx.mock() as stub:
        stub.get(ROOT + RID).respond(404)
        page = editor_client.post(_url(item), data={"release_id": RID}, headers={"Accept-Language": locale})
    assert page.status_code == 200
    assert 'role="alert"' in page.text and message in page.text
    assert 'name="review"' not in page.text


@pytest.mark.parametrize("bad_date", ["²²²²-04-03", "1999-02-29", "1999-13"])
def test_bad_date_declines_visibly(editor_client, item, pressing, bad_date):
    if bad_date == "1999-13":
        pressing["release-group"]["first-release-date"] = bad_date
    else:
        pressing["date"] = bad_date
    page = _review_pressing(editor_client, item, pressing)
    assert 'role="alert"' in page and 'name="review"' not in page


@pytest.mark.parametrize("release_date", ["2000", "2000-02", "2000-02-29"])
def test_review_keeps_date_precision(editor_client, db, item, pressing, release_date):
    pressing["date"] = release_date
    page = _review_pressing(editor_client, item, pressing)
    assert release_date in page
    token = re.search(r'name="review" value="([^"]+)"', page)[1]
    assert _save(editor_client, item, token, "publish_year").status_code == 303
    assert db.execute("SELECT publish_year FROM items WHERE id=?", (item,)).fetchone()[0] == 2000
    assert music_catalog.get_release(db, item)["release_date"] == release_date


@pytest.mark.parametrize("positions,expected", [
    ([2, 1], [(1, "Copper"), (2, "Amber")]),
    (["3", 3, "²"], [(3, "Amber"), (4, "Copper"), (5, "Bronze")]),
])
def test_medium_attribution_consistent(editor_client, db, item, pressing, positions, expected):
    pressing["track-count"] = len(positions)
    pressing["media"] = [
        {"position": n, "format": "CD", "track-count": 1, "tracks": [{"title": name}]}
        for n, name in zip(positions, ("Amber", "Copper", "Bronze"))
    ]
    page = _review_pressing(editor_client, item, pressing)
    shown = re.findall(r'<summary[^>]*>Medium (\d+) · CD · Track listing \(1\)</summary>.*?<li>1\. (\w+)</li>',
                       unescape(page), re.S)
    token = re.search(r'name="review" value="([^"]+)"', page)[1]
    assert _save(editor_client, item, token).status_code == 303
    saved = [(m["position"], m["tracks"][0]["title"]) for m in music_catalog.get_release(db, item)["media"]]
    assert [(int(n), name) for n, name in shown] == saved == expected


def test_mixed_pressing_needs_a_compatible_medium(editor_client, db, item, pressing):
    # Exact lookups may omit the aggregate counts entirely.
    del pressing["track-count"]
    pressing["media"][0]["format"] = "Vinyl"
    pressing["media"].append({"position": 2, "format": "Cassette", "tracks": [{"title": "Extra"}]})
    page = _review_pressing(editor_client, item, pressing)
    assert 'role="alert"' in page and 'name="review"' not in page
    pressing["media"][1]["format"] = "CD"
    page = _review_pressing(editor_client, item, pressing)
    token = re.search(r'name="review" value="([^"]+)"', page)[1]
    assert _save(editor_client, item, token).status_code == 303
    assert [m["format"] for m in music_catalog.get_media(db, item)] == ["Vinyl", "CD"]


def test_demotion_during_lookup_refuses_even_the_preview(editor_client, editor_user, db, item, pressing):
    def demote(request):
        from app.database import get_db
        with get_db() as other:
            libraries.set_membership(other, 1, editor_user["id"], "viewer")
        return httpx.Response(200, json=pressing)

    with respx.mock() as stub:
        stub.get(ROOT + RID).mock(side_effect=demote)
        response = editor_client.post(_url(item), data={"release_id": RID})
    assert response.status_code == 403 and "My pressing" not in response.text
    assert music_catalog.get_release(db, item) is None


@pytest.mark.parametrize("change", ["revoked", "role", "feature", "bound"])
def test_save_rechecks_after_waiting_for_sqlite_writer(
    editor_client, editor_user, db, item, provider, monkeypatch, change,
):
    from app.database import get_db
    from app.routers import music

    token = _preview(editor_client, item)
    waiting = Event()

    @contextmanager
    def observe_writer():
        with get_db() as conn:
            conn.set_trace_callback(lambda sql: waiting.set() if sql == "BEGIN IMMEDIATE" else None)
            yield conn

    monkeypatch.setattr(music, "get_db", observe_writer)
    db.execute("BEGIN IMMEDIATE")
    with ThreadPoolExecutor(max_workers=1) as pool:
        save = pool.submit(_save, editor_client, item, token, "title")
        try:
            assert waiting.wait(5)
            if change == "revoked":
                db.execute("UPDATE users SET token_version=token_version+1 WHERE id=?", (editor_user["id"],))
            elif change == "role":
                libraries.set_membership(db, 1, editor_user["id"], "viewer")
            elif change == "feature":
                features.set_feature_enabled(db, "music", False)
            else:
                music_catalog.save_release(db, item, {"musicbrainz_release_id": "already-bound"})
        finally:
            db.commit()
        assert save.result().status_code == (409 if change == "bound" else 403)
    assert db.execute("SELECT title FROM items WHERE id=?", (item,)).fetchone()[0] == "My pressing"
    assert (music_catalog.get_release(db, item) or {}).get("musicbrainz_release_id") == (
        "already-bound" if change == "bound" else None)


def test_track_failure_rolls_back_the_item_and_release(editor_client, db, item, provider, monkeypatch):
    from app.database import get_db
    from app.routers import music

    token = _preview(editor_client, item)

    @contextmanager
    def rejecting_writer():
        # A persistent trigger would fail the database lineage check before
        # Save can exercise its transaction. Fail on the writer connection.
        with get_db() as conn:
            conn.execute("""CREATE TEMP TRIGGER refuse_track BEFORE INSERT ON main.music_tracks
                            BEGIN SELECT RAISE(ABORT, 'simulated failure'); END""")
            yield conn

    monkeypatch.setattr(music, "get_db", rejecting_writer)
    response = _save(editor_client, item, token, "title", "authors")
    assert response.status_code == 409
    assert tuple(db.execute("SELECT title, authors FROM items WHERE id=?", (item,)).fetchone()) == (
        "My pressing", "Local artist")
    assert music_catalog.get_release(db, item) is None
    assert db.execute("SELECT COUNT(*) FROM music_media").fetchone()[0] == 0


def test_moving_between_two_editable_libraries_invalidates_review(editor_client, editor_user, db, item, provider):
    other = libraries.create_library(db, "Second library")["id"]
    libraries.set_membership(db, other, editor_user["id"], "editor")
    db.commit()
    token = _preview(editor_client, item)
    libraries.assign_item(db, item, other)
    db.commit()
    assert _save(editor_client, item, token, "title").status_code == 409
    assert music_catalog.get_release(db, item) is None
    assert _save(editor_client, item, _preview(editor_client, item)).status_code == 303


def test_library_editor_keeps_pressing_and_copy_without_linking_read_only_library(
    viewer_client, viewer_user, db, item, provider,
):
    other = libraries.create_library(db, "Records")["id"]
    libraries.set_membership(db, other, viewer_user["id"], "editor")
    local = _insert_item(db, title="My pressing", isbn=None, media_type="cd", _library_id=other)
    _local_release(db, local, "Obsolete track")
    # Retained local records may predate the exact-release prerequisite for
    # new Discogs selections. Exercise both stored representations.
    db.execute("UPDATE music_releases SET discogs_release_id=193, discogs_label='My label', "
               "discogs_updated_at=CURRENT_TIMESTAMP WHERE item_id=?", (local,))
    music_catalog.add_identifier(db, local, "discogs_release_id", "193")
    music_catalog.save_release(db, item, {"musicbrainz_release_id": "sibling", "musicbrainz_release_group_id": GROUP})
    db.commit()
    assert viewer_client.post(_url(item), data={"q": "Secret"}).status_code == 403
    assert not provider.calls
    assert "Match MusicBrainz release" in viewer_client.get(f"/music/item/{local}").text
    token = _preview(viewer_client, local)
    assert _save(viewer_client, local, token, "title").status_code == 303
    saved = music_catalog.get_release(db, local)
    assert saved["edition_notes"] == "signed"
    assert saved["discogs_release_id"] == music_catalog.selected_discogs_release_id(db, local) == 193
    assert saved["discogs_label"] == "My label" and saved["musicbrainz_release_id"] == RID
    assert not db.execute("SELECT 1 FROM item_links WHERE item_a_id=? OR item_b_id=?", (local, local)).fetchone()
