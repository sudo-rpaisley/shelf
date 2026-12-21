"""Real vendored engines with delayed native media delivery, not decoder mocks."""

from contextlib import closing

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import (
    assert_page_clean, attach_page_guard, insert_item, live_db_connection, wait_for_video_ready,
)
from tests.e2e.test_scan import IOS_UA, _insert_location

pytestmark = pytest.mark.e2e


def _context(browser, authed_page, touch):
    # The fork retains html5-qrcode on non-iOS devices and ZXing on iOS.
    return browser.new_context(has_touch=touch, user_agent=None if touch else IOS_UA,
                               storage_state=authed_page.context.storage_state())


def _wait(page, expression):
    for _ in range(100):
        if page.evaluate(expression):
            return
        page.wait_for_timeout(100)
    assert page.evaluate(expression), expression


PROBE = """({phase, touch}) => {
    const acquire = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
    const play = HTMLMediaElement.prototype.play;
    window.__overlap = {calls: 0, tracks: [], held: false, settled: false, toasts: []};
    const probe = window.__overlap;
    navigator.mediaDevices.getUserMedia = constraints => {
        const call = ++probe.calls;
        const remember = stream => {
            stream.getTracks().forEach(track => probe.tracks.push({call, track}));
            return stream;
        };
        if (phase !== 'acquisition' || call !== 1) return acquire(constraints).then(remember);
        probe.held = true;
        return new Promise((resolve, reject) => {
            probe.finish = outcome => {
                probe.settled = true;
                if (outcome === 'reject') reject(Object.assign(new Error('denied A'), {name: 'NotAllowedError'}));
                else return acquire(constraints).then(remember).then(resolve, reject);
            };
        });
    };
    let plays = 0;
    HTMLMediaElement.prototype.play = function () {
        const playing = play.apply(this, arguments);
        const call = ++plays;
        // html5-qrcode's first play is unobserved; the strategy awaits the
        // second native play. ZXing awaits its first. Delay delivery only.
        if (phase !== 'playback' || call !== (touch ? 2 : 1)) return playing;
        return playing.then(() => new Promise((resolve, reject) => {
            probe.held = true;
            probe.finish = outcome => {
                probe.settled = true;
                if (outcome === 'reject') reject(Object.assign(new Error('playback A failed'), {name: 'AbortError'}));
                else resolve();
            };
        }));
    };
    const toastRoot = document.getElementById('toast-container') || document.getElementById('verdict-note');
    new MutationObserver(() => probe.toasts.push(toastRoot.textContent)).observe(toastRoot, {childList: true, subtree: true});
}"""


@pytest.mark.parametrize("touch", [False, True], ids=["zxing-ios", "html5-touch"])
@pytest.mark.parametrize("outcome", ["reject", "success"])
@pytest.mark.parametrize("phase", ["acquisition", "playback"])
def test_obsolete_camera_outcome_cannot_replace_live_restart(
        live_server, authed_page, browser, touch, outcome, phase):
    context = _context(browser, authed_page, touch)
    page = attach_page_guard(context.new_page())
    try:
        page.goto(live_server["url"] + "/scan")
        page.evaluate(PROBE, {"phase": phase, "touch": touch})
        start = page.get_by_role("button", name="Scan with Camera", exact=True)
        stop = page.get_by_role("button", name="Stop Camera", exact=True)
        start.click()
        _wait(page, "window.__overlap.held")
        stop.click()
        expect(start).to_be_visible()
        if phase == "playback":
            assert page.evaluate("window.__overlap.tracks.some(e => e.call === 1)")
            _wait(page, "window.__overlap.tracks.filter(e => e.call === 1).every(e => e.track.readyState === 'ended')")
            assert page.evaluate("!window.__overlap.settled"), "playback must remain held until after Stop releases A"
        start.click()
        selector = "#camera-reader video" if touch else "#zxing-video"
        _wait(page, "window.__overlap.calls >= 2")
        wait_for_video_ready(page, selector)
        _wait(page, """(() => {
            const video = document.querySelector(%s);
            return video && video.srcObject && window.__overlap.tracks.some(e =>
                e.call === 2 && e.track.readyState === 'live' && video.srcObject.getTracks().includes(e.track));
        })()""" % repr(selector))
        page.evaluate("""selector => {
            const p = window.__overlap;
            p.videoB = document.querySelector(selector);
            p.streamB = p.videoB.srcObject;
            if (!p.streamB || !p.streamB.getTracks().some(t => t.readyState === 'live')) throw Error('B not live');
        }""", selector)
        page.evaluate("outcome => window.__overlap.finish(outcome)", outcome)
        _wait(page, "window.__overlap.settled")
        page.wait_for_timeout(150)
        expect(stop).to_be_visible()
        assert page.evaluate("window.__overlap.toasts.every(text => !text.includes('Camera access denied'))")
        assert page.evaluate("""selector => {
            const p = window.__overlap, video = document.querySelector(selector);
            return video === p.videoB && video.srcObject === p.streamB &&
                p.streamB.getTracks().every(t => t.readyState === 'live') && video.readyState >= 2;
        }""", selector), "A replaced or stopped B's native video/stream"
        stop.click()
        _wait(page, "window.__overlap.tracks.every(e => e.track.readyState === 'ended')")
        assert_page_clean(page)
    finally:
        context.close()


@pytest.mark.parametrize('reply', ['legacy_incomplete', 'failure'])
def test_previous_scan_reply_cannot_stop_a_new_scan_or_clear_its_spinner(authed_page, live_server, reply):
    page = authed_page
    page.goto(live_server['url'] + '/scan')
    page.evaluate(PROBE, {'phase': 'response', 'touch': True})
    start = page.get_by_role('button', name='Scan with Camera', exact=True)
    stop = page.get_by_role('button', name='Stop Camera', exact=True)
    held = []

    def hold(route):
        assert route.request.method == 'POST'
        held.append(route)
        page.evaluate('n => { document.body.dataset.held = n; }', len(held))

    page.route('**/api/scan', hold)

    def scan(code, number):
        start.click()
        wait_for_video_ready(page, '#camera-reader video')
        page.evaluate('''code => {
            const reader = Alpine.$data(document.querySelector('[x-data="scanPage"]'));
            window.__overlap.response = reader.onScan(code);
        }''', code)
        expect(page.locator('body')).to_have_attribute('data-held', str(number))
        expect(page.locator('[x-show="scanLoading"]')).to_be_visible()

    scan('9780306406157', 1)
    page.evaluate('window.__overlap.old = window.__overlap.response; void 0')
    stop.click()
    _wait(page, "window.__overlap.tracks.every(e => e.track.readyState === 'ended')")
    scan('9780000000917', 2)
    assert len(held) == 2
    if reply == 'failure':
        held[0].fulfill(status=503, body='Unavailable')
    else:
        held[0].fulfill(content_type='text/html', body='<div data-scan-status="legacy_incomplete">Old scan</div>')
    page.evaluate('window.__overlap.old')
    expect(stop).to_be_visible()
    expect(page.locator('[x-show="scanLoading"]')).to_be_visible()
    expect(page.locator('#scan-results')).not_to_contain_text('Old scan')
    expect(page.get_by_text('Type the five digits below', exact=True)).to_have_count(0)
    assert page.evaluate("window.__overlap.tracks.some(e => e.call === 2 && e.track.readyState === 'live')")
    held[1].fulfill(content_type='text/html', body='<div data-scan-status="added"><p data-scan-title>New scan</p></div>')
    page.evaluate('window.__overlap.response')
    expect(page.locator('[x-show="scanPaused"]')).to_contain_text('New scan')
    expect(page.locator('[x-show="scanLoading"]')).to_be_hidden()
    stop.click()
    _wait(page, "window.__overlap.tracks.every(e => e.track.readyState === 'ended')")
    assert len(held) == 2


@pytest.mark.parametrize('host', ['scan', 'shelf-fill'])
def test_stopped_camera_keeps_saved_shelf_receipt_for_explicit_retry(authed_page, live_server, host):
    page = authed_page
    node = _insert_location(live_server['data_dir'], 'Interrupted shelf ' + host)
    item = insert_item(live_server['data_dir'], title='Interrupted camera ' + host)
    page.goto(live_server['url'] + '/' + host)
    if host == 'scan':
        page.get_by_role('button', name='Shelf Fill', exact=True).click()
    page.locator('#shelf-fill-location').select_option(str(node))
    root = page.locator('[data-shelf-fill-origin]')
    page.evaluate(PROBE, {'phase': 'response', 'touch': True})
    start = page.get_by_role('button', name='Scan with Camera', exact=True)
    stop = page.get_by_role('button', name='Stop Camera', exact=True)
    video = '#camera-reader video' if host == 'scan' else '#shelf-fill-camera-reader video'
    scans, places = [], []

    def hold(route):
        scans.append(route)
        page.evaluate("document.body.dataset.scanHeld = 'yes'")

    def confirm(route):
        places.append(route.request.post_data)
        route.fulfill(content_type='text/html', body=(
            f'<div class="scan-result" data-scan-item-id="{item}" data-shelf-fill-placed-node="{node}">'
            '<span data-testid="shelf-fill-position">#1</span></div>'
        ))

    page.route('**/api/shelf-fill/scan', hold)
    page.route('**/api/shelf-fill/place', confirm)
    start.click()
    wait_for_video_ready(page, video)
    root.evaluate("el => { window.__overlap.response = Alpine.$data(el).onScan('9780306406157'); }")
    expect(page.locator('body')).to_have_attribute('data-scan-held', 'yes')
    assert len(scans) == 1
    stop.click()
    _wait(page, "window.__overlap.tracks.every(e => e.track.readyState === 'ended')")
    start.click()
    wait_for_video_ready(page, video)
    scans[0].fulfill(content_type='text/html', body=(
        f'<div class="scan-result" data-scan-status="added" data-scan-item-id="{item}">'
        f'<a href="/item/{item}">Interrupted camera</a></div>'
    ))
    page.evaluate('window.__overlap.response')
    expect(root).to_have_attribute('aria-busy', 'false')
    expect(stop).to_be_visible()
    expect(page.locator('[x-show="scanPaused"]')).to_be_hidden()
    retry = page.get_by_role('button', name='Retry shelving at this location', exact=True)
    expect(retry).to_be_enabled()
    assert places == []
    retry.click()
    expect(page.get_by_test_id('shelf-fill-position')).to_have_text('#1')
    assert len(scans) == len(places) == 1
    assert f'name="location_node_id"\r\n\r\n{node}\r\n' in places[0]
    assert f'name="item_id"\r\n\r\n{item}\r\n' in places[0]
    expect(retry).to_have_count(0)
    stop.click()
    _wait(page, "window.__overlap.tracks.every(e => e.track.readyState === 'ended')")


def test_magazine_supplement_owns_its_dialog_after_cancelled_carrier(authed_page, live_server):
    from app.services import periodical_records

    item = insert_item(live_server['data_dir'], title='Scanner magazine', media_type='magazine')
    with closing(live_db_connection(live_server['data_dir'])) as db:
        publication = periodical_records.upsert_publication(db, title='Scanner monthly')
        periodical_records.link_issue(db, item_id=item, publication_id=publication,
                                      barcode_ean='9770161737008', barcode_supplement='05')
        db.commit()
    page = authed_page
    page.goto(f"{live_server['url']}/item/{item}/edit#edit-identifiers")
    page.evaluate(PROBE, {'phase': 'acquisition', 'touch': True})
    page.locator('[data-scan-barcode-mode="periodical-carrier"]').click()
    _wait(page, 'window.__overlap.held')
    dialog = page.locator('#edit-barcode-scanner')
    page.keyboard.press('Escape')
    expect(dialog).to_be_hidden()
    page.locator('[data-scan-barcode-mode="periodical-supplement"]').click()
    wait_for_video_ready(page, '#edit-barcode-zxing-video')
    page.evaluate("window.__overlap.finish('reject')")
    expect(dialog).to_be_visible()
    expect(page.locator('#edit-barcode-scanner-status')).to_contain_text('include the add-on')
    expect(page.locator('#magazine_barcode_ean')).to_have_value('9770161737008')
    expect(page.locator('#magazine_barcode_supplement')).to_have_value('05')
    assert page.evaluate("window.__overlap.tracks.some(e => e.call === 2 && e.track.readyState === 'live')")
    page.locator('#edit-barcode-scanner-close').click()
    expect(dialog).to_be_hidden()
    _wait(page, "window.__overlap.tracks.every(e => e.track.readyState === 'ended')")


@pytest.mark.parametrize("touch", [False, True], ids=["zxing-ios", "html5-touch"])
@pytest.mark.parametrize("phase", ["acquisition", "playback"])
def test_stop_releases_owned_tracks_before_held_playback_delivery(live_server, authed_page, browser, touch, phase):
    """Stop must release acquired tracks without waiting for the held promise."""
    context = _context(browser, authed_page, touch)
    page = attach_page_guard(context.new_page())
    try:
        page.goto(live_server["url"] + "/scan")
        page.evaluate(PROBE, {"phase": phase, "touch": touch})
        start = page.get_by_role("button", name="Scan with Camera", exact=True)
        stop = page.get_by_role("button", name="Stop Camera", exact=True)
        start.click()
        _wait(page, "window.__overlap.held")
        if phase == "playback":
            assert page.evaluate("window.__overlap.tracks.some(e => e.call === 1 && e.track.readyState === 'live')")
        stop.click()
        expect(start).to_be_visible()
        assert page.evaluate("!window.__overlap.settled")
        if phase == "playback":
            # The old test released playback before checking this property.
            # No held outcome is released until A's acquired tracks have ended.
            _wait(page, "window.__overlap.tracks.filter(e => e.call === 1).every(e => e.track.readyState === 'ended')")
        start.click()
        selector = "#camera-reader video" if touch else "#zxing-video"
        _wait(page, "window.__overlap.calls >= 2")
        wait_for_video_ready(page, selector)
        page.evaluate("""selector => {
            const p=window.__overlap;
            p.videoB=document.querySelector(selector);p.streamB=p.videoB.srcObject;
        }""", selector)
        assert page.evaluate("window.__overlap.streamB.getTracks().every(t => t.readyState === 'live')")
        page.evaluate("() => window.__overlap.finish('success')")
        _wait(page, "window.__overlap.tracks.some(e => e.call === 1)")
        _wait(page, "window.__overlap.tracks.filter(e => e.call === 1).every(e => e.track.readyState === 'ended')")
        assert page.evaluate("""selector => {
            const p=window.__overlap,video=document.querySelector(selector);
            return video===p.videoB && video.srcObject===p.streamB &&
                p.streamB.getTracks().every(t => t.readyState==='live');
        }""", selector)
        assert page.evaluate("window.__overlap.toasts.every(text => !text.includes('Camera access denied'))")
        expect(stop).to_be_visible()
        stop.click()
        _wait(page, "window.__overlap.tracks.every(e => e.track.readyState === 'ended')")
        assert_page_clean(page)
    finally:
        if not page.is_closed() and page.evaluate("!!window.__overlap && window.__overlap.held && !window.__overlap.settled"):
            page.evaluate("() => window.__overlap.finish('success')")
        context.close()


@pytest.mark.parametrize("touch", [False, True], ids=["zxing-ios", "html5-touch"])
def test_current_camera_acquisition_failure_still_reports_denial(live_server, authed_page, browser, touch):
    context = _context(browser, authed_page, touch)
    page = attach_page_guard(context.new_page())
    try:
        page.goto(live_server["url"] + "/scan")
        page.evaluate(PROBE, {"phase": "acquisition", "touch": touch})
        start = page.get_by_role("button", name="Scan with Camera", exact=True)
        start.click()
        _wait(page, "window.__overlap.held")
        page.evaluate("() => window.__overlap.finish('reject')")
        expect(start).to_be_visible()
        expect(page.locator("#toast-container")).to_contain_text("Camera access denied")
        start.click()
        wait_for_video_ready(page, "#camera-reader video" if touch else "#zxing-video")
        page.get_by_role("button", name="Stop Camera", exact=True).click()
        _wait(page, "window.__overlap.tracks.every(e => e.track.readyState === 'ended')")
        assert_page_clean(page)
    finally:
        context.close()


@pytest.mark.parametrize('host', ['scan', 'shelf-fill'])
@pytest.mark.parametrize('restart_first', [False, True])
def test_zxing_resume_denial_belongs_to_its_own_attempt(live_server, authed_page, browser, host, restart_first):
    context = _context(browser, authed_page, False)
    page = attach_page_guard(context.new_page())
    try:
        shelf = host == 'shelf-fill'
        if shelf:
            node = _insert_location(live_server['data_dir'], f'Resume shelf {restart_first}')
        page.goto(live_server['url'] + '/' + host)
        if shelf:
            page.locator('#shelf-fill-location').select_option(str(node))
        root = page.locator('[data-shelf-fill-origin]')
        video = '#shelf-fill-zxing-video' if shelf else '#zxing-video'
        start = page.get_by_role('button', name='Scan with Camera', exact=True)
        stop = page.get_by_role('button', name='Stop Camera', exact=True)
        start.click()
        wait_for_video_ready(page, video)
        _wait(page, "!Alpine.$data(document.querySelector('[data-shelf-fill-origin]')).scanLoading")
        page.route('**/api/shelf-fill/scan' if shelf else '**/api/scan', lambda route: route.fulfill(
            content_type='text/html', body='<div class="scan-result" data-scan-status="lookup">Found</div>'))
        root.evaluate("el => Alpine.$data(el).onScan('9780140328721')")
        expect(page.locator('[x-show="scanPaused"]')).to_be_visible()
        page.evaluate(PROBE, {'phase': 'acquisition', 'touch': False})
        page.locator('[x-show="scanPaused"] button').click()
        _wait(page, 'window.__overlap.held')
        if restart_first:
            stop.click()
            start.click()
            wait_for_video_ready(page, video)
        page.evaluate("window.__overlap.finish('reject')")
        if restart_first:
            assert page.evaluate("window.__overlap.toasts.every(text => !text.includes('Camera access'))")
        else:
            expect(start).to_be_visible()
            expect(page.locator('#toast-container')).to_contain_text('Camera access failed' if shelf else 'Camera access denied')
            start.click()
            wait_for_video_ready(page, video)
        expect(stop).to_be_visible()
        assert page.evaluate("window.__overlap.tracks.some(e => e.call === 2 && e.track.readyState === 'live')")
        _wait(page, "!Alpine.$data(document.querySelector('[data-shelf-fill-origin]')).scanLoading")
        assert root.evaluate('el => !Alpine.$data(el).scanPaused && !Alpine.$data(el).scanLoading')
        stop.click()
        _wait(page, "window.__overlap.tracks.every(e => e.track.readyState === 'ended')")
        assert_page_clean(page)
    finally:
        context.close()


@pytest.fixture(scope='module')
def store_catalogue(live_server, setup_admin):
    # Store caches titles by barcode. Its readiness check must not depend on
    # a prior test having happened to create an item with an ISBN.
    return insert_item(live_server['data_dir'], title='Camera Store shelf', isbn='9780140328721')


@pytest.mark.parametrize("host", ["shelf-fill", "isbn", "upc", "store"])
@pytest.mark.parametrize("touch", [False, True], ids=["zxing-ios", "html5-touch"])
@pytest.mark.parametrize("outcome", ["reject", "success", "current-reject"])
def test_native_camera_callers_keep_restart_ownership(live_server, authed_page, browser, store_catalogue, host, touch, outcome):
    context = _context(browser, authed_page, touch)
    page = attach_page_guard(context.new_page())
    try:
        if host in ("isbn", "upc"):
            item_id = insert_item(live_server["data_dir"], title="Camera ownership " + host,
                                  media_type="book" if host == "isbn" else "dvd")
            page.goto(f"{live_server['url']}/item/{item_id}/edit#edit-identifiers")
            start = page.get_by_role("button", name="Scan ISBN" if host == "isbn" else "Scan UPC / EAN", exact=True)
            stop = page.get_by_role("button", name="Close scanner", exact=True)
            selector = f"#edit-{host}-camera-reader video" if touch else f"#edit-{host}-zxing-video"
        else:
            location = _insert_location(live_server["data_dir"], f"Camera ownership shelf {touch}-{outcome}") if host == "shelf-fill" else None
            page.goto(live_server["url"] + "/" + host)
            if location:
                page.locator("#shelf-fill-location").select_option(str(location))
            if host == 'store':
                expect(page.get_by_test_id('status-line')).to_contain_text('titles cached', timeout=10_000)
            start = page.get_by_role("button", name="Scan with Camera", exact=True)
            stop = page.get_by_role("button", name="Stop Camera", exact=True)
            selector = ("#reader video" if touch else "#store-zxing-video") if host == "store" else (
                "#shelf-fill-camera-reader video" if touch else "#shelf-fill-zxing-video")
        page.evaluate(PROBE, {"phase": "acquisition", "touch": touch})
        start.click()
        _wait(page, "window.__overlap.held")
        if outcome == "current-reject":
            page.evaluate("() => window.__overlap.finish('reject')")
            expected = "Camera unavailable" if host == "store" else "Camera access failed" if host == "shelf-fill" else "Camera access denied"
            expect(page.locator("#verdict-note" if host == "store" else "#toast-container")).to_contain_text(expected)
        else:
            stop.click()
        expect(start).to_be_visible()
        start.click()
        _wait(page, "window.__overlap.calls >= 2")
        wait_for_video_ready(page, selector)
        _wait(page, """(() => {
            const video = document.querySelector(%s);
            return video && video.srcObject && window.__overlap.tracks.some(e =>
                e.call === 2 && e.track.readyState === 'live' && video.srcObject.getTracks().includes(e.track));
        })()""" % repr(selector))
        page.evaluate("""selector => {
            const p = window.__overlap;
            p.videoB = document.querySelector(selector); p.streamB = p.videoB.srcObject;
        }""", selector)
        if outcome != "current-reject":
            page.evaluate("outcome => window.__overlap.finish(outcome)", outcome)
            page.wait_for_timeout(150)
            assert page.evaluate("window.__overlap.toasts.every(text => !/Camera access|Camera unavailable/.test(text))")
        expect(stop).to_be_visible()
        assert page.evaluate("""selector => {
            const p = window.__overlap, video = document.querySelector(selector);
            return video === p.videoB && video.srcObject === p.streamB &&
                p.streamB.getTracks().every(t => t.readyState === 'live') && video.readyState >= 2;
        }""", selector)
        stop.click()
        _wait(page, "window.__overlap.tracks.every(e => e.track.readyState === 'ended')")
        assert_page_clean(page)
    finally:
        context.close()
