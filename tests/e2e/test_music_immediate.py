"""Activate a just-rendered local catalogue link at the first opportunity."""

import pytest
from playwright.sync_api import expect


pytestmark = pytest.mark.e2e


def test_immediate_music_navigation_keeps_unsubmitted_search(live_server, authed_page):
    page = authed_page
    url = live_server["url"] + "/music/add"
    page.goto(url)
    artist = page.locator("#music-artist")
    artist.fill("Unfinished artist")
    catalogue = page.locator("#music-catalogue")
    title = catalogue.get_by_label("Title", exact=True)
    title.fill("Music to clear")
    requests = []
    page.on("request", lambda request: requests.append(request) if request.url.split("?")[0] == url else None)
    # A driver round trip can hide the interval between replacing the
    # catalogue and activating the new links. Observe the replacement itself.
    catalogue.evaluate("""original => {
        const observer = new MutationObserver(() => {
            const current = document.getElementById('music-catalogue');
            if (!current || current === original) return;
            observer.disconnect();
            current.querySelector('form a').click();
        });
        observer.observe(original.parentNode, {childList: true});
    }""")
    catalogue.get_by_role("button", name="Search your music").press("Enter")
    expect(title).to_have_value("")
    expect(artist).to_have_value("Unfinished artist")
    expect(page).to_have_url(url)
    assert [request.resource_type for request in requests] == ["xhr", "xhr"]
