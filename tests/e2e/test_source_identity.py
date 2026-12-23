"""Browse must take each identical-looking Komga card to its own issues."""

from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import insert_item


pytestmark = pytest.mark.e2e


@pytest.fixture(scope="module")
def editions(live_server, setup_admin):
    for run, key in enumerate((" S/+ ", "S/+")):
        for position in (1, 2):
            insert_item(live_server["data_dir"], title=f"Run {run} issue {position}", series_name="Shared",
                        source="komga", media_type="digital_manga", komga_id=f"{run}:{position}",
                        series_position=position, komga_series_id=key, komga_library_id="remote")


@pytest.mark.parametrize("width", [320, 1366])
def test_source_identity_distinct_series_links(live_server, authed_page, editions, width):
    page = authed_page
    page.set_viewport_size({"width": width, "height": 800})
    for run, key in enumerate((" S/+ ", "S/+")):
        page.goto(live_server["url"] + "/browse?media_type_filter=digital_manga")
        cards = page.locator('[data-browse-cover-size] a[data-series-group="Shared"]')
        expect(cards).to_have_count(2)
        by_id = {parse_qs(urlsplit(card.get_attribute("href")).query)["komga_series_id"][0]: card for card in cards.all()}
        assert set(by_id) == {" S/+ ", "S/+"}
        by_id[key].press("Enter")
        issues = page.locator("[data-series-position]")
        expect(issues).to_have_count(2)
        expect(issues).to_contain_text([f"Run {run} issue 1", f"Run {run} issue 2"])
        assert parse_qs(urlsplit(page.url).query)["komga_series_id"] == [key]


def test_source_identity_review_before_romm_cleanup(live_server, authed_page):
    page = authed_page
    writes = []

    def platforms(route):
        if route.request.method == "GET":
            route.fulfill(json={"ok": True, "platforms": [
                {"id": " p ", "name": "My platform", "rom_count": 1, "review_required": True, "included": False},
            ]})
        else:
            writes.append((route.request.url, route.request.post_data_json))
            route.fulfill(json={"ok": True})

    page.route("**/api/sync/romm/platforms**", platforms)
    page.goto(live_server["url"] + "/settings")
    page.get_by_test_id("tab-integrations").click()
    page.locator("#romm-load-platforms").click()
    panel = page.get_by_test_id("romm-sync-card")
    expect(panel.get_by_role("checkbox", name="My platform")).not_to_be_checked()
    panel.get_by_role("button", name="Move Excluded Items to Trash").click()
    expect(panel).to_contain_text("Review and save the exact platform choices")
    page.once("dialog", lambda dialog: dialog.dismiss())
    page.locator("#romm-save-platforms").click()
    assert not writes
    page.once("dialog", lambda dialog: dialog.accept())
    page.locator("#romm-save-platforms").click()
    expect(page.locator("#romm-load-platforms")).to_be_visible()
    assert writes == [(live_server["url"] + "/api/sync/romm/platforms", {"excluded": [" p "]})]
