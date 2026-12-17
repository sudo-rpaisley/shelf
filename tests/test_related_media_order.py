"""An editor can find another edition without changing the catalogue."""

import re

import pytest

from app.services import author_index, item_write, libraries, media_groups
from tests.conftest import _insert_item


def _item(db, title, authors=None, **fields):
    # Seed unlinked editions, independent of import-time automatic grouping.
    item = _insert_item(db, title=title, isbn=None, authors=authors, **fields)
    author_index.reindex_item(db, item, authors)
    return item


def test_editor_sees_co_creator_before_the_cut_off_without_linking(editor_client, db):
    source = _item(db, "North Star", "J. Cole, Zoë Day")
    others = [_item(db, f"A Star {i:03}", "J. Cole") for i in range(105)]
    edition = _item(db, "NORTH STAR", "Sam Reed, Zoe Day", media_type="ebook")
    db.commit()

    response = editor_client.get(f"/api/related-media/items/{source}/search", params={"q": "star"})

    assert response.status_code == 200
    ids = re.findall(r'name="other_item_id" value="(\d+)"', response.text)
    assert [int(item_id) for item_id in ids] == [edition, *others[:19]]
    assert response.text.index("NORTH STAR") < response.text.index("A Star 000")
    assert media_groups.related_ids(db, source) == []


def test_multiple_shared_creators_keep_each_result_once_and_ties_stable(db):
    source = _item(db, "Beacon", "Li Wu, Jo Moss - illustrations", subtitle="Home")
    earlier = _item(db, "Another Beacon", "Jo Moss")
    different = _item(db, "Beacon", "Li Wu", subtitle="Away")
    partial = _item(db, "Beacon", "Jo Mossley", subtitle="Home")
    ebook = _item(db, "Beacon", "Jo Moss, Li Wu", subtitle="Home", media_type="ebook")
    first = _item(db, "Beacon", "Li Wu", subtitle="Home", media_type="book")
    second = _item(db, "Beacon", "Jo Moss - illustrator", subtitle="Home", media_type="book")

    results = media_groups.search_candidates(db, source, "Beacon")

    assert [row["id"] for row in results] == [ebook, first, second, different, partial, earlier]
    blank = media_groups.search_candidates(db, source, "   ")
    assert [row["id"] for row in blank] == [first, second, ebook, different, partial]

    # The fork drops leading articles for loose matches, but the shared
    # creator boost still needs the whole title.
    article = _item(db, "A Beacon", "Jo Moss", subtitle="Home")
    blank = media_groups.search_candidates(db, source, "")
    assert [row["id"] for row in blank] == [first, second, ebook, article, different, partial]


@pytest.mark.parametrize(("mine", "theirs", "first"), [
    ("A Novel", None, True), (None, "A Novel", True), ("  ", "A Novel", True),
    ("A Novel", "  ", True), ("A Novel", "a novel", True), ("A Novel", "A Memoir", False),
])
def test_only_conflicting_subtitles_rule_out_the_creator_boost(db, mine, theirs, first):
    source = _item(db, "Night", "Lee Park", subtitle=mine)
    earlier = _item(db, "Night", "Sam Day")
    same = _item(db, "Night", "Lee Park", subtitle=theirs)
    before = db.total_changes
    expected = [same, earlier] if first else [earlier, same]
    for query in ("Night", ""):
        assert [r["id"] for r in media_groups.search_candidates(db, source, query)] == expected
    assert db.total_changes == before


@pytest.mark.parametrize(("credit", "other"), [
    (None, None), ("Unknown Artist", "Unknown Artist"), ("Various Artists", "Various Artists"),
    ("Kai Nox - translator", "Kai Nox"), ("Kai Nox", "Kai Nox - narrator"),
    ("J. Cole", "John Cole"),
])
def test_missing_or_incidental_credit_keeps_the_original_order(db, credit, other):
    source = _item(db, "Night", credit)
    earlier = _item(db, "Night")
    same = _item(db, "Night", other)

    assert [r["id"] for r in media_groups.search_candidates(db, source, "Night")] == [earlier, same]


def test_ranking_stays_inside_the_query_and_the_unlinked_live_catalogue(db):
    source = _item(db, "Port", "Lee Park")
    direct, indirect, trashed, outside, match = [_item(db, "Port", "Lee Park") for _ in range(5)]
    media_groups.link_items(db, source, direct, link_type="related")
    media_groups.link_items(db, direct, indirect, link_type="adaptation")
    for item in (direct, indirect, trashed, match):
        item_write.update_item_fields(db, item, {"series_name": "Voyages"})
    item_write.trash_item(db, trashed)
    earlier = _item(db, "At Sea", "Lee Park", series_name="Voyages")
    before = db.total_changes

    assert [r["id"] for r in media_groups.search_candidates(db, source, "Voyages")] == [match, earlier]
    assert [r["id"] for r in media_groups.search_candidates(db, source, "Lee")] == [outside, match, earlier]
    assert [r["id"] for r in media_groups.search_candidates(db, source, "   ")] == [outside, match]
    assert db.total_changes == before


@pytest.mark.parametrize("path", ["/api/items/{}/related/search", "/api/related-media/items/{}/search"])
def test_only_editable_editions_compete_for_the_result_limit(db, viewer_client, viewer_user, path):
    libraries.set_membership(db, 1, viewer_user["id"], "editor")
    readonly = libraries.create_library(db, "Read-only editions")
    libraries.set_membership(db, readonly["id"], viewer_user["id"], "viewer")
    hidden = libraries.create_library(db, "Private editions")
    source = _item(db, "Seasons", "Kai Rowe")
    _item(db, "Seasons", "Kai Rowe, Private", _library_id=hidden["id"])
    for _ in range(101):
        _item(db, "Seasons", "Kai Rowe, Read Only", _library_id=readonly["id"])
    other = _item(db, "Seasons", "Una Lane")
    edition = _item(db, "Seasons", "Kai Rowe")
    db.commit()

    for query in ("Seasons", ""):
        response = viewer_client.get(path.format(source), params={"q": query})
        assert response.status_code == 200
        assert [row["id"] for row in response.context["candidates"]] == [edition, other]
        assert "Private" not in response.text and "Read Only" not in response.text
