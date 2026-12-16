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
