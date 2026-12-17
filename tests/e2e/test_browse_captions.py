"""Read and use a mixed Browse grid without a mouse, including at the densest setting."""

from contextlib import closing

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import insert_item, live_db_connection

pytestmark = pytest.mark.e2e

TITLE = "Amber " + "VeryLongTitle" * 6 + " & the sea"
CREATOR = "Renée " + "LongCreatorName" * 3
SERIES = "Charts & tides"


@pytest.fixture(scope="module")
def cards(live_server, setup_admin):
    data = live_server["data_dir"]
    book = insert_item(data, title=TITLE, authors=CREATOR)
    record = insert_item(data, title="Blue", media_type="vinyl", cover_path="static/icons/icon-192.png")
    for issue in (1, 2):
        insert_item(data, title=f"Charts {issue}", media_type="digital_comic", series_name=SERIES, series_position=issue)
    root = insert_item(data, title="Delta", authors="Chris Reed")
    edition = insert_item(data, title="Delta", media_type="ebook")
    with closing(live_db_connection(data)) as db:
        db.execute("INSERT INTO item_links (item_a_id, item_b_id) VALUES (?, ?)", (root, edition))
        borrower = db.execute("INSERT INTO borrowers (name) VALUES ('Alex')").lastrowid
        db.execute("INSERT INTO checkouts (item_id, borrower_id) VALUES (?, ?)", (book, borrower))
        db.commit()
    return book, record, root


def _tab_to(page, control):
    page.keyboard.press("Tab")
    expect(control).to_be_focused()
    assert control.evaluate("""el => {
        const css = getComputedStyle(el);
        return el.matches(':focus-visible') && css.outlineStyle !== 'none' && parseFloat(css.outlineWidth) >= 2;
    }""")


@pytest.mark.parametrize("width", [320, 1366])
def test_read_and_navigate_cards_by_keyboard(live_server, authed_page, cards, width):
    book, record, root = cards
    page = authed_page
    page.set_viewport_size({"width": width, "height": 800})
    page.goto(live_server["url"] + "/browse?sort=title_asc")
    slider = page.get_by_role("slider", name="Cover size")
    slider.press("Home")
    expect(slider).to_have_attribute("aria-valuetext", "50%")
    grid = page.locator("[data-browse-cover-size]")
    captions = grid.locator("[data-browse-caption]")
    expect(captions).to_have_count(4)
    expect(captions.nth(0).locator("p")).to_have_text([TITLE, CREATOR])
    expect(captions.nth(1)).to_have_text("Blue")
    expect(captions.nth(2)).to_have_text(SERIES)
    expect(captions.nth(3).locator("p")).to_have_text(["Delta", "Chris Reed", "Book · eBook"])
    assert captions.evaluate_all("""nodes => document.documentElement.scrollWidth <= innerWidth && nodes.every(node => {
        const box = node.getBoundingClientRect(), art = node.previousElementSibling.getBoundingClientRect();
        return box.width > 0 && box.height > 0 && box.top >= art.bottom && getComputedStyle(node).opacity === '1'
            && [...node.children].every(p => p.clientWidth >= p.scrollWidth && p.clientHeight >= p.scrollHeight);
    })""")
    first = grid.locator(f'a[data-item-id="{book}"]')
    second = grid.locator(f'a[data-item-id="{record}"]')
    for card, ratio in ((first, 1.5), (second, 1)):
        art = card.locator(".cover-card").bounding_box()
        assert art and art["height"] == pytest.approx(ratio * art["width"], abs=0.25, rel=0)
    expect(second.locator("img")).to_have_attribute("alt", "")
    # A non-default sort adds the sort chip and Clear all between the
    # filter controls and the results. Both must remain keyboard reachable.
    page.keyboard.press("Tab")
    expect(page.get_by_role("button", name="Sort: Title A–Z", exact=True)).to_be_focused()
    page.keyboard.press("Tab")
    expect(page.get_by_role("button", name="Clear all", exact=True)).to_be_focused()
    _tab_to(page, first)
    badge = grid.get_by_test_id("loan-badge")
    _tab_to(page, badge)
    page.keyboard.press("Enter")
    expect(badge).to_have_attribute("aria-expanded", "true")
    expect(grid.get_by_text("To: Alex", exact=True)).to_be_visible()
    page.keyboard.press("Escape")
    expect(grid.get_by_text("To: Alex", exact=True)).to_be_hidden()
    _tab_to(page, second)
    _tab_to(page, grid.locator("a[data-series-group]"))
    _tab_to(page, grid.locator("a[data-media-group]"))
    page.keyboard.press("Enter")
    expect(page).to_have_url(live_server["url"] + f"/item/{root}")
