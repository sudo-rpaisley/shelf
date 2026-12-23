"""Exact wire, catalogue, compatibility and read-side identities on synthetic data."""

from dataclasses import FrozenInstanceError, replace
import json
from urllib.parse import quote

from fastapi import HTTPException
import httpx
import pytest

from app.services import (
    audiobookshelf, catalogue_security, holdings, komga_books, komga_libraries, komga_records,
    komga_sync, libraries, provider_series, provider_series_sync, romm_catalog, romm_client,
    romm_records, romm_sync,
)
from app.services.source_identity import ConnectionKey, RecordKey, opaque_id, path_id
from tests.conftest import _insert_item


SOURCE = ConnectionKey(shelf_library_id=1, source_id=2, provider="opds", instance_uid="ab" * 16)
PROVIDERS = ("audiobookshelf", "komga", "romm")
BASE = "https://catalogue.example.invalid"


def test_source_identity_qualifies_remote_keys_without_using_credentials_or_urls():
    a = RecordKey(connection=SOURCE, external_id=" É/09 ")
    keys = {a, replace(a, external_id="É/09"), replace(a, external_id=" é/09 "),
            replace(a, external_id=" E\u0301/09 ")}
    for field, value in [("shelf_library_id", 7), ("source_id", 7), ("instance_uid", "ef" * 16),
                         ("provider", "links")]:
        keys.add(replace(a, connection=replace(SOURCE, **{field: value})))
    assert len(keys) == 8
    assert "É/09" not in repr(a)
    with pytest.raises(FrozenInstanceError):
        a.connection.source_id = 7


@pytest.mark.parametrize("change", [
    {"shelf_library_id": True}, {"shelf_library_id": 0}, {"source_id": 2**63}, {"source_id": "1"},
    {"instance_uid": "server"}, {"provider": "OPDS"}, {"provider": "abs"},
])
def test_source_identity_refuses_unqualified_connection(change):
    with pytest.raises(ValueError):
        replace(SOURCE, **change)


@pytest.mark.parametrize("value", [None, True, False, 1.0, {}, [], "", " \u2002 ", "x\ny", "x\0", "x\x7f",
                                   "x\ud800", "x" * 513])
def test_source_identity_does_not_stringify_bad_records(value):
    assert opaque_id(value) is None
    with pytest.raises(ValueError):
        RecordKey(connection=SOURCE, external_id=value)


def test_source_identity_numeric_ids_and_path_segments():
    assert [opaque_id(x) for x in (0, 12, "012", " 12 ", "x" * 512)] == ["0", "12", "012", " 12 ", "x" * 512]
    assert path_id(".") is path_id("..") is None
    with pytest.raises(ValueError):
        RecordKey(connection=SOURCE, external_id=0)
    for key in (" /A?+#% ", " %2e ", "09"):
        encoded = quote(key, safe="")
        assert komga_libraries.browser_book_url(BASE, key) == f"{BASE}/book/{encoded}"
        assert romm_client.browser_rom_url(BASE, key) == f"{BASE}/rom/{encoded}"
        assert audiobookshelf.get_playback_url(BASE, key) == f"{BASE}/item/{encoded}"


def _persist(db, provider, key, remote, title="Catalogue"):
    if provider == "komga":
        return komga_records.persist_candidate(db, {
            "komga_id": key, "komga_library_id": remote, "title": title, "library_kind": "comic",
            "komga_series_id": " S ", "series_name": "Shared",
        })
    if provider == "romm":
        return romm_records.persist_candidate(db, {
            "romm_id": key, "romm_platform_id": remote, "title": title, "platform": "snes", "platform_name": "SNES",
        })
    return audiobookshelf.persist_candidate(db, {
        "abs_id": key, "abs_library_id": remote, "title": title, "media_type": "ebook",
    })


def _rows(db, item):
    return [tuple(row) for row in db.execute(
        "SELECT id, provider, external_id, library_id, format, source_url FROM digital_holdings "
        "WHERE item_id = ? ORDER BY id", (item,),
    )]


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("key,remote", [(" Item ", " 02 "), (0, 0), ("0123", 3)])
def test_source_identity_round_trip_and_scope_transition_keep_local_ids(db, provider, key, remote):
    item = _persist(db, provider, key, remote)["item_id"]
    original, = _rows(db, item)
    assert original[1:4] == (provider, str(key), str(remote))
    db.execute("UPDATE digital_holdings SET format = 'local', source_url = 'kept' WHERE item_id = ?", (item,))
    assert _persist(db, provider, key, remote)["item_id"] == item
    assert _persist(db, provider, key, "Other")["item_id"] == item
    holdings.sync_item(db, item)
    assert _rows(db, item) == [(original[0], provider, str(key), "Other", "local", "kept")]
    assert libraries.item_library_id(db, item) == 1
    if provider == "komga":
        assert komga_records.records_for_item(db, item)[0]["series_id"] == " S "
        assert db.execute("SELECT komga_series_id FROM items_live WHERE id=?", (item,)).fetchone()[0] == " S "


@pytest.mark.parametrize("provider", PROVIDERS)
def test_source_identity_rejects_unsafe_matches_before_another_insert_or_update(db, provider):
    item = _persist(db, provider, "X", "old")["item_id"]
    before = list(db.iterdump())
    for key, scope in [(" X ", "new"), ([], "new"), (True, "new"), ("X", " "), ("X", False), ("..", "new")]:
        with pytest.raises(ValueError):
            _persist(db, provider, key, scope, "Wrong")
        assert list(db.iterdump()) == before
    assert _rows(db, item)[0][2:4] == ("X", "old")


@pytest.mark.parametrize("provider", PROVIDERS)
def test_source_identity_old_lossy_projection_is_not_authority(db, provider):
    item = _persist(db, provider, " X ", "remote")["item_id"]
    db.execute("UPDATE digital_holdings SET external_id='X', format='legacy' WHERE item_id=?", (item,))
    before = list(db.iterdump())
    for key in ("X", " X "):
        with pytest.raises(ValueError, match="Ambiguous"):
            _persist(db, provider, key, "different", "Wrong")
        assert list(db.iterdump()) == before


def test_source_identity_plural_evidence_and_legacy_lengths_survive_repeat_edits(db):
    item = _insert_item(db, isbn=None, komga_id=" a ", komga_library_id=" A ", abs_id="a" * 550)
    db.executemany("INSERT INTO komga_records (item_id, komga_id, library_id, kind) VALUES (?, ?, ?, 'comic')",
                   [(item, " a ", " A "), (item, "a", "B"), (item, "A", "C")])
    holdings.sync_item(db, item)
    rows = _rows(db, item)
    assert {r[1:4] for r in rows} == {("komga", " a ", " A "), ("komga", "a", "B"),
                                       ("komga", "A", "C"), ("audiobookshelf", "a" * 550, None)}
    holdings.sync_item(db, item)
    assert _rows(db, item) == rows
    assert komga_records._attachment(db, "a")["id"] == item
    komga_records.detach_record(db, " a ")
    assert _rows(db, item) == [r for r in rows if r[2] != " a "]


@pytest.mark.parametrize("origin", ["holding", "inline", "sidecar"])
@pytest.mark.parametrize("trashed", [True, False])
def test_source_identity_hidden_and_trashed_exact_blockers_undo_projection(db, origin, trashed):
    library = libraries.create_library(db, "Another library")["id"]
    other = _insert_item(db, isbn=None, _library_id=library, title="Private title")
    if origin == "holding":
        holdings.reconcile_digital_holdings(db, other, "romm", [{"external_id": " X "}])
    elif origin == "inline":
        db.execute("UPDATE items SET romm_id=' X ' WHERE id=?", (other,))
    else:
        db.execute("INSERT INTO romm_records (item_id, romm_id, platform_id) VALUES (?, ' X ', 'Z')", (other,))
    if trashed:
        db.execute("UPDATE items SET deleted_at=datetime('now') WHERE id=?", (other,))
    item = _insert_item(db, isbn=None, abs_id="Earlier", romm_id=" X ", romm_platform_id=str(library))
    user = db.execute("INSERT INTO users (username, password, role) VALUES ('projector','unused','editor')").lastrowid
    libraries.set_membership(db, 1, user, "editor")
    token = catalogue_security.set_actor({"id": user, "role": "editor"})
    try:
        with pytest.raises(ValueError, match="Digital identity is unavailable") as error:
            holdings.sync_item(db, item, create_copy=True)
        assert "Private" not in str(error.value)
        assert not _rows(db, item)
        assert not db.execute("SELECT 1 FROM item_copies WHERE item_id=?", (item,)).fetchone()
        with pytest.raises(HTTPException) as denied:
            holdings.reconcile_digital_holdings(db, other, "romm", [{"external_id": "another"}])
        assert denied.value.status_code == 404
        holdings.reconcile_digital_holdings(db, item, "romm", [{"external_id": "X", "library_id": library}])
        assert _rows(db, item)[0][2:4] == ("X", str(library))
        assert libraries.item_library_id(db, item) == 1
    finally:
        catalogue_security.reset_actor(token)


def test_source_identity_exact_batch_refuses_conflicting_scopes_atomically(db):
    item = _insert_item(db)
    batch = [{"external_id": 0, "library_id": 1}, {"external_id": "0", "library_id": "1", "format": "cbz"}]
    with pytest.raises(ValueError, match="ambiguous"):
        holdings.reconcile_digital_holdings(db, item, "komga", batch + [{"external_id": "0", "library_id": " 1 "}])
    assert not _rows(db, item)
    holdings.reconcile_digital_holdings(db, item, "komga", batch)
    assert [r[2:5] for r in _rows(db, item)] == [("0", "1", "cbz")]


@pytest.mark.asyncio
async def test_source_identity_komga_discovery_and_saved_mapping_keep_exact_keys(db, respx_mock):
    rows = [{"id": " p ", "included": True, "kind": "comic"}, {"id": "p", "included": False, "kind": "manga"}]
    komga_sync.save_library_selection(rows)
    config = komga_sync.configuration()
    assert config["excluded"] == {"p"} and config["kinds"] == {" p ": "comic", "p": "manga"}
    respx_mock.get(BASE + "/api/v1/libraries").respond(200, json=rows)
    listing = respx_mock.post(BASE + "/api/v1/books/list").respond(200, json={
        "content": [{"id": key, "libraryId": " p ", "seriesId": " S ", "name": "Book"} for key in [" B ", "B", 0]],
        "number": 0, "last": True, "totalPages": 1,
    })
    async with httpx.AsyncClient() as client:
        choices = await komga_libraries.fetch_libraries(client, BASE, "fixture", configured=config["kinds"])
        assert {r["id"]: r["kind"] for r in choices} == config["kinds"]
        candidates = await komga_books.fetch_library_candidates(client, BASE, "fixture", library_id=" p ", kind="comic")
    assert json.loads(listing.calls[0].request.content)["condition"]["allOf"][0]["libraryId"]["value"] == " p "
    assert [c["komga_id"] for c in candidates] == [" B ", "B", "0"]
    assert all(c["komga_series_id"] == " S " for c in candidates)


@pytest.mark.asyncio
async def test_source_identity_abs_sync_passes_exact_ids_to_the_writer_and_link(db, respx_mock, monkeypatch):
    from unittest.mock import AsyncMock

    cover = AsyncMock(return_value=False)
    monkeypatch.setattr(audiobookshelf, "_ingest_cover", cover)
    monkeypatch.setattr(audiobookshelf, "_series_enricher", None)
    respx_mock.get(BASE + "/api/libraries").respond(200, json={"libraries": [{"id": 0}]})
    respx_mock.get(BASE + "/api/libraries/0/items").respond(200, json={"results": [
        {"id": " A ", "libraryId": 0, "media": {"metadata": {"title": "Read"}, "ebookFormat": "pdf"}},
    ]})
    result = await audiobookshelf.sync(BASE, "fixture")
    assert result["added"] == 1
    row = db.execute("SELECT id, abs_id, abs_library_id FROM items_live").fetchone()
    assert tuple(row)[1:] == (" A ", "0")
    assert _rows(db, row[0])[0][2:4] == (" A ", "0")
    assert cover.await_args.args[-2:] == (row[0], " A ")


def test_source_identity_romm_filter_cleanup_and_cover_snapshot(db):
    platform = romm_client.normalise_platform({"id": " p ", "slug": "snes", "name": "SNES"})
    rom = romm_client.normalise_rom({"id": " A ", "platform_id": " p ", "name": "Game"}, platform)
    selected = romm_records.persist_candidate(db, rom)["item_id"]
    other = _persist(db, "romm", "A", "p")["item_id"]
    games, count = romm_catalog.fetch_page(db, platform_id=" p ")
    assert count == 1 and games[0]["item_id"] == selected
    assert romm_records.cover_binding(db, selected, " A ", " p ")[:2] == (" A ", " p ")
    assert romm_records.cover_binding(db, selected, "A", " p ") is None
    assert romm_records.cover_binding(db, selected, " A ", "p") is None
    assert romm_records.cleanup_excluded_platforms(db, {"p"}) == {"deleted": 1, "detached": 0}
    assert [r[0] for r in db.execute("SELECT id FROM items_live")] == [selected]
    assert _rows(db, other)[0][2:4] == ("A", "p")


def test_source_identity_romm_enrichment_does_not_cross_items(db):
    target = _persist(db, "romm", " A ", "p")["item_id"]
    _persist(db, "romm", "A", "p")
    groups = [{"name": "Series", "id": key} for key in (0, " 0 ")]
    assert provider_series_sync.enrich_romm_batch(db, [{"id": " A ", "metadatum": {"collections": groups}}]) == 2
    assert [r[0] for r in db.execute("SELECT DISTINCT item_id FROM item_series")] == [target]
    assert {r["provider_series_id"] for r in provider_series.for_series(db, "Series")} == {"collection:0", "collection: 0 "}


def test_source_identity_romm_selection_keeps_exact_exclusion(db):
    romm_sync.save_platform_selection([{"id": " p ", "included": False}, {"id": "p", "included": True}])
    assert romm_sync.configuration()["excluded"] == {" p "}
    assert not romm_sync._included(" p ", {"p"})


def test_source_identity_old_komga_endpoint_retains_two_distinct_mappings(db, admin_client):
    types = {" p ": "digital_manga", "p": "digital_comic"}
    result = admin_client.post("/api/sync/komga/libraries", json={"media_types": types}).json()
    assert result["ok"] and result["media_types"] == types
    assert komga_sync.configuration()["kinds"] == {" p ": "manga", "p": "comic"}


@pytest.mark.parametrize("provider", ["komga", "audiobookshelf"])
def test_source_identity_cleanup_refuses_contradictory_evidence_before_mutation(db, admin_client, respx_mock, provider):
    _persist(db, provider, "first", "L")
    item = _persist(db, provider, "second", " L ")["item_id"]
    db.execute("UPDATE digital_holdings SET library_id='L' WHERE item_id=?", (item,))
    if provider == "audiobookshelf":
        db.execute("INSERT INTO settings(key,value) VALUES ('abs_url',?),('abs_token','fixture')", (BASE,))
        respx_mock.get(f"{BASE}/api/libraries/L/items").respond(200, json={"results": []})
    db.commit()
    endpoint = f"/api/sync/{provider}/libraries"
    assert admin_client.post(endpoint, json={"excluded": ["L"]}).json()["ok"]
    before = list(db.iterdump())
    assert admin_client.post(endpoint + "/cleanup").json()["ok"] is False
    assert list(db.iterdump()) == before


@pytest.mark.parametrize("native", [True, False])
def test_source_identity_romm_saved_scope_rediscovery_and_cleanup(db, admin_client, respx_mock, native):
    romm_sync.save_configuration(url=BASE, token="fixture")
    keep = _persist(db, "romm", "keep", " p ")["item_id"]
    _persist(db, "romm", "remove", "p")
    db.commit()
    choices = [{"id": "p", "included": False}, {"id": " p ", "included": True}]
    respx_mock.get(f"{BASE}/api/platforms").respond(200, json=[{**r, "slug": "snes"} for r in choices])
    endpoint = "/api/sync/romm/platforms"
    assert admin_client.post(endpoint, json={"platforms": choices} if native else {"excluded": ["p"]}).json()["ok"]
    platforms = admin_client.get(endpoint).json()["platforms"]
    assert {p["id"]: p["included"] for p in platforms} == {"p": False, " p ": True}
    config = romm_sync.configuration()
    assert romm_sync._included(" p ", config["excluded"], exact=config["exact_exclusions"])
    assert admin_client.post(endpoint, json={"excluded": [r["id"] for r in platforms if not r["included"]]}).json()["ok"]
    assert admin_client.post(endpoint + "/cleanup").json() == {"ok": True, "deleted": 1, "detached": 0}
    assert [r[0] for r in db.execute("SELECT id FROM items_live")] == [keep]


def test_source_identity_full_length_platform_and_collection_ids(db, admin_client):
    key = "a" * 512
    _persist(db, "romm", "game", key, "Maximum ID game")
    groups = [{"id": key, "name": "Maximum collection"}]
    assert provider_series_sync.enrich_romm_batch(db, [{"id": "game", "metadatum": {"collections": groups}}]) == 1
    row, = provider_series.for_series(db, "Maximum collection")
    assert row["provider_series_id"] == "collection:" + key
    db.commit()
    result = admin_client.get("/romm/library", params={"platform": key})
    assert result.status_code == 200 and "Maximum ID game" in result.text


def test_source_identity_legacy_exclusion_cannot_silently_enable_sync(db, admin_client, respx_mock):
    romm_sync.save_configuration(url=BASE, token="fixture")
    db.execute("INSERT INTO settings (key,value) VALUES ('romm_excluded_platforms','[\"p\"]')")
    db.commit()
    respx_mock.get(f"{BASE}/api/platforms").respond(200, json=[{"id": " p ", "slug": "snes"}])
    choice, = admin_client.get("/api/sync/romm/platforms").json()["platforms"]
    assert choice["id"] == " p " and choice["review_required"] and not choice["included"]
    assert romm_sync.configuration()["excluded"] == {"p"}
    assert not romm_sync.configuration()["exact_exclusions"]


@pytest.mark.parametrize("provider", ["audiobookshelf", "komga"])
def test_source_identity_cleanup_keeps_other_sidecar_even_without_projection(db, admin_client, respx_mock, provider):
    item = _persist(db, provider, "record", "L")["item_id"]
    db.execute("INSERT INTO romm_records (romm_id,item_id,platform_id) VALUES ('game',?,'remote')", (item,))
    if provider == "komga":
        db.execute("UPDATE items SET komga_library_id=NULL WHERE id=?", (item,))
    else:
        db.execute("UPDATE items SET abs_library_id=NULL WHERE id=?", (item,))
        db.execute("INSERT INTO settings(key,value) VALUES ('abs_url',?),('abs_token','fixture')", (BASE,))
        respx_mock.get(f"{BASE}/api/libraries/L/items").respond(200, json={"results": []})
    db.commit()
    endpoint = f"/api/sync/{provider}/libraries"
    assert admin_client.post(endpoint, json={"excluded": ["L"]}).json()["ok"]
    assert admin_client.post(endpoint + "/cleanup").json() == {"ok": True, "deleted": 0, "detached": 1}
    assert romm_records.records_for_item(db, item) == [{"romm_id": "game", "platform_id": "remote"}]
    assert [r[1:4] for r in _rows(db, item)] == [("romm", "game", "remote")]


def test_source_identity_romm_name_only_collections_retain_distinct_non_latin_names(db):
    item = _persist(db, "romm", "game", "p")["item_id"]
    groups = ["東京", "大阪", "東京"]
    assert provider_series_sync.enrich_romm_batch(db, [{"id": "game", "metadatum": {"collections": groups}}]) == 2
    assert {r[0] for r in db.execute("SELECT series_name FROM item_series WHERE item_id=?", (item,))} == set(groups)
