"""Keyboard navigation of the local music list while entering a provider search."""

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import _run_setup_wizard, assert_page_clean, attach_page_guard, insert_item

pytestmark = pytest.mark.e2e


def test_page_past_250_and_back_without_losing_search(server_factory, browser):
    server = server_factory()
    url = server["url"]
    credentials = _run_setup_wizard(browser, url)
    for i in range(251):
        insert_item(server["data_dir"], title=f"Album {i:03}", authors="One Band", media_type="cd")

    context = browser.new_context(viewport={"width": 375, "height": 800})
    try:
        page = attach_page_guard(context.new_page())
        page.goto(f"{url}/login")
        page.fill("input[name=username]", credentials["username"])
        page.fill("input[name=password]", credentials["password"])
        page.click("button[type=submit]")
        page.wait_for_url(f"{url}/")
        page.goto(f"{url}/music/add")
        artist = page.locator("#music-artist")
        artist.fill("Unfinished artist")
        catalogue = page.locator("#music-catalogue")
        albums = catalogue.locator('a[href^="/music/item/"]')
        expect(albums).to_have_count(250)
        catalogue.get_by_role("link", name="Next page").press("Enter")
        expect(albums).to_have_count(1)
        expect(albums.first).to_contain_text("Album 250")
        expect(artist).to_have_value("Unfinished artist")
        catalogue.get_by_role("link", name="Previous page").press("Enter")
        expect(albums).to_have_count(250)
        expect(albums.first).to_contain_text("Album 000")
        expect(artist).to_have_value("Unfinished artist")
        assert_page_clean(page)
    finally:
        context.close()


def test_local_filter_and_clear_keep_musicbrainz_form_at_phone_width(live_server, authed_page):
    for kind in ("cd", "vinyl"):
        insert_item(live_server["data_dir"], title="Paper Orchard", authors="Moss & Shore", media_type=kind)

    page = authed_page
    page.set_viewport_size({"width": 320, "height": 800})
    page.goto(f"{live_server['url']}/music/add")
    page.locator("#music-title").fill("Unfinished lookup")
    catalogue = page.locator("#music-catalogue")
    title = catalogue.get_by_label("Title", exact=True)
    title.fill("Paper")
    catalogue.get_by_label("Artist", exact=True).fill("Moss & Shore")
    catalogue.locator("select").select_option("vinyl")
    search = catalogue.get_by_role("button", name="Search your music")
    search.press("Enter")
    albums = catalogue.locator('a[href^="/music/item/"]')
    expect(albums).to_have_count(1)
    expect(albums.first).to_contain_text("Vinyl")
    expect(title).to_have_value("Paper")
    title.fill("Unmatched Paper")
    search.press("Enter")
    expect(catalogue.get_by_role("status")).to_contain_text("No music matches")
    catalogue.get_by_role("link", name="Clear filters").press("Enter")
    expect(title).to_have_value("")
    expect(catalogue.locator("select")).to_have_value("")
    expect(page.locator("#music-title")).to_have_value("Unfinished lookup")
    assert catalogue.locator("form").evaluate(
        "form => [...form.elements].every(el => el.getBoundingClientRect().right <= window.innerWidth)"
    )
