"""Choose the back of a record by keyboard, using only local fixtures."""

from contextlib import closing
import re
import sqlite3

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import _COVER_BACK, _COVER_EDITOR_RELEASE, _COVER_RELEASE, insert_item

pytestmark = pytest.mark.e2e


def test_pick_back_by_keyboard(live_server, authed_page):
    data = live_server["data_dir"]
    item = insert_item(data, title="Zq Archive sleeve", media_type="vinyl")
    with closing(sqlite3.connect(data / "shelf.db")) as db:
        db.execute("INSERT INTO music_releases(item_id, musicbrainz_release_id) VALUES (?, ?)", (item, _COVER_RELEASE))
        db.commit()

    page = authed_page
    page.set_viewport_size({"width": 375, "height": 800})
    page.goto(f"{live_server['url']}/item/{item}")
    page.get_by_role("button", name="Find cover", exact=True).press("Enter")
    picker = page.locator(f"#cover-picker-{item}")
    expect(picker.get_by_test_id("cover-url")).to_be_visible()
    expect(picker.get_by_test_id("cover-upload")).to_be_visible()
    front = picker.get_by_role("button", name="Front", exact=True)
    back = picker.get_by_role("button", name="Back", exact=True)
    expect(back).to_be_visible()
    back.locator("img").evaluate("img => img.decode()")
    box = back.locator("img").bounding_box()
    assert box["width"] > 0 and abs(box["width"] - box["height"]) <= 1
    front.focus()
    page.keyboard.press("Tab")
    expect(back).to_be_focused()
    page.keyboard.press("Enter")
    expect(page.locator(f'img[src="/covers/{item}.gif"]').first).to_be_visible()
    assert (data / "covers" / f"{item}.gif").read_bytes() == _COVER_BACK


def test_editor_previews_locally_and_saves_one_choice_with_dirty_fields(live_server, authed_page):
    data = live_server["data_dir"]
    item = insert_item(data, title="Zq Pending record", media_type="cd")
    with closing(sqlite3.connect(data / "shelf.db")) as db:
        db.execute("INSERT INTO music_releases(item_id, musicbrainz_release_id) VALUES (?, ?)",
                   (item, _COVER_EDITOR_RELEASE.upper()))
        db.commit()

    page = authed_page
    base = live_server["url"]
    page.goto(f"{base}/item/{item}/edit")
    page.locator("#title").fill("Zq Newly edited record")
    page.locator('a[href="#edit-artwork"]').click()
    page.get_by_role("button", name="Find artwork", exact=True).click()
    button = page.locator(f"#cover-picker-{item}").get_by_role("button", name="Back", exact=True)
    expect(button).to_be_visible()
    assert button.get_attribute("hx-post") is None
    posts = []
    page.on("request", lambda req: posts.append(req.url) if req.method == "POST" else None)
    button.press("Enter")
    expect(button).to_have_attribute("aria-pressed", "true")
    expect(page.locator("[data-edit-cover-preview]")).to_have_attribute(
        "src", re.compile(rf".*/api/items/{item}/cover-thumbnail\?"))
    page.locator("[data-edit-cover-preview]").evaluate("image => image.decode()")
    expect(page.locator("#title")).to_have_value("Zq Newly edited record")
    assert not posts
    with closing(sqlite3.connect(data / "shelf.db")) as db:
        assert db.execute("SELECT title, cover_path FROM items WHERE id=?", (item,)).fetchone() == (
            "Zq Pending record", None)
    page.get_by_test_id("save-btn").click()
    page.wait_for_url(re.compile(rf"^{re.escape(base)}/item/{item}(?:\?.*)?$"))
    assert posts == [f"{base}/api/items/{item}"]
    expect(page.get_by_role("heading", name="Zq Newly edited record", exact=True)).to_be_visible()
    assert (data / "covers" / f"{item}.gif").read_bytes() == _COVER_BACK

    # An immediate removal changes the cover version and invalidates the
    # entire gallery, including a selection awaiting the next multipart Save.
    page.goto(f"{base}/item/{item}/edit")
    page.locator("#title").fill("Still editing the record")
    page.locator('a[href="#edit-artwork"]').click()
    find = page.get_by_role("button", name="Find artwork", exact=True)
    find.click()
    button.press("Enter")
    pending = page.locator('[name="cover_choice_artwork"]')
    expect(pending).not_to_have_value("")
    page.once("dialog", lambda dialog: dialog.accept())
    page.get_by_role("button", name="Remove artwork", exact=True).click()
    expect(pending).to_have_value("")
    expect(page.locator('[name="cover_choice_url"]')).to_have_value("")
    expect(button).to_have_count(0)
    expect(page.locator('[data-edit-cover-preview]')).to_be_hidden()
    expect(page.locator('[data-edit-cover-placeholder]')).to_be_visible()
    expect(page.locator("#title")).to_have_value("Still editing the record")
    find.click()
    button.press("Enter")
    expect(page.locator('[data-edit-cover-preview]')).to_be_visible()
    page.get_by_test_id("save-btn").click()
    page.wait_for_url(re.compile(rf"^{re.escape(base)}/item/{item}(?:\?.*)?$"))
    with closing(sqlite3.connect(data / "shelf.db")) as db:
        assert db.execute("SELECT title, cover_path FROM items WHERE id=?", (item,)).fetchone() == (
            "Still editing the record", f"covers/{item}.gif")
