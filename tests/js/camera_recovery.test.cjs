// Deferred engine/caller models; browser tests separately exercise real media.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {test} = require('node:test');

function deferred() {
    let resolve, reject;
    const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
    return {promise, resolve, reject};
}
const tick = () => new Promise(resolve => setImmediate(resolve));

function engineHarness(touch) {
    const nodes = new Map(), attempts = [], decoded = [];
    class Node {
        constructor(id) { this.id = id; this.srcObject = null; nodes.set(id, this); }
        cloneNode() { return new Node(this.id); }
        replaceWith(node) { nodes.set(this.id, node); }
        prepend(node) { nodes.set(node.id, node); }
        remove() { this.removed = true; }
        querySelector() { return null; }
    }
    new Node('reader'); new Node('video');
    function acquisition(video, callback) {
        const pending = deferred();
        const attempt = {video, callback, pending, stopped: 0};
        attempt.handle = {stop() { attempt.stopped++; video.srcObject = null; }};
        attempts.push(attempt);
        return attempt;
    }
    class Html5Qrcode {
        constructor(id) { this.surface = nodes.get(id); }
        start(_constraints, _config, callback) {
            this.attempt = acquisition(this.surface, callback);
            return this.attempt.pending.promise;
        }
        stop() { this.attempt.handle.stop(); return Promise.resolve(); }
        pause() {}
        resume() {}
    }
    class BrowserMultiFormatReader {
        decodeFromConstraints(_constraints, video, callback) {
            const attempt = acquisition(video, callback);
            return attempt.pending.promise.then(() => attempt.handle);
        }
    }
    const context = vm.createContext({window: {matchMedia: () => ({matches: !touch})},
        document: {getElementById: id => nodes.get(id), createElement: () => new Node('')},
        navigator: {userAgent: touch ? 'model' : 'iPhone'}, console: {info() {}}, Html5Qrcode,
        ZXingBrowser: {BrowserMultiFormatReader, BarcodeFormat: {}}, Map, WeakMap, WeakSet});
    vm.runInContext(fs.readFileSync('static/js/scanner-engine.js', 'utf8'), context);
    const scanner = context.window.createBarcodeScanner({html5ElId: 'reader', videoEl: 'video',
        onDecode: code => decoded.push(code)});
    assert.equal(scanner.engine, touch ? 'html5-qrcode' : 'zxing');
    return {scanner, attempts, decoded, nodes};
}

for (const touch of [false, true]) {
    const engine = touch ? 'html5' : 'zxing';
    test(engine + ': stop/start releases late A without touching live B', async () => {
        const h = engineHarness(touch);
        const a = h.scanner.start(); await tick();
        const first = h.attempts[0];
        await h.scanner.stop();
        const b = h.scanner.start(); await tick();
        const second = h.attempts[1];
        second.video.srcObject = 'B'; second.pending.resolve(); await b;
        first.video.srcObject = 'A'; first.pending.resolve(); await a;
        first.callback(touch ? 'old' : {getText: () => 'old'});
        first.callback(touch ? 'old' : {getText: () => 'old'});
        assert.deepEqual(h.decoded, []);
        second.callback(touch ? 'new' : {getText: () => 'new'});
        assert.deepEqual(h.decoded, [], 'one frame is not confirmation');
        second.callback(touch ? 'new' : {getText: () => 'new'});
        assert.deepEqual(h.decoded, ['new']);
        assert.equal(first.stopped, 1);
        assert.equal(second.stopped, 0);
        assert.equal(second.video.srcObject, 'B');
        await h.scanner.pause();
        if (!touch) {
            second.callback({getText: () => 'paused'});
            second.callback({getText: () => 'paused'});
            assert.deepEqual(h.decoded, ['new']);
        }
        await h.scanner.stop(); await h.scanner.stop();
        assert.equal(second.stopped, 1);
    });
    test(engine + ': direct restart disposes the previously active handle', async () => {
        const h = engineHarness(touch);
        const a = h.scanner.start(); await tick(); h.attempts[0].pending.resolve(); await a;
        const b = h.scanner.start(); await tick(); h.attempts[1].pending.resolve(); await b;
        assert.equal(h.attempts[0].stopped, 1);
        await h.scanner.stop();
        assert.equal(h.attempts[1].stopped, 1);
    });
    test(engine + ': failure rejects, stop is safe, retry works', async () => {
        const h = engineHarness(touch);
        const a = h.scanner.start(); const failed = assert.rejects(a, /denied/);
        await tick(); h.attempts[0].pending.reject(new Error('denied')); await failed;
        await h.scanner.stop();
        const b = h.scanner.start(); await tick(); h.attempts[1].pending.resolve(); await b;
        await h.scanner.stop(); assert.equal(h.attempts[1].stopped, 1);
    });
}

test('ZXing preserves the magazine add-on and requires two frames from the same attempt', async () => {
    const h = engineHarness(false);
    const result = {getText: () => '9770161737008', getResultMetadata: () => new Map([[7, '05']])};
    const a = h.scanner.start(); await tick(); h.attempts[0].pending.resolve(); await a;
    h.attempts[0].callback(result);
    const b = h.scanner.start(); await tick(); h.attempts[1].pending.resolve(); await b;
    h.attempts[1].callback(result);
    assert.deepEqual(h.decoded, []);
    h.attempts[1].callback(result);
    assert.deepEqual(h.decoded, ['977016173700805']);
    await h.scanner.stop();
});

function callerHarness(file, name) {
    const attempts = [], toasts = [], ready = deferred();
    const document = {addEventListener() {}, body: {addEventListener() {}}, getElementById() { return null; }};
    const context = vm.createContext({document, localStorage: {getItem() { return null; }},
        window: {isSecureContext: true, createBarcodeScanner(opts) {
            const attempt = {engine: 'zxing', pending: deferred(), stopped: 0, opts};
            attempt.start = () => attempt.pending.promise;
            attempt.stop = () => { attempt.stopped++; return Promise.resolve(); };
            attempts.push(attempt); return attempt;
        }}, t: text => text, showToast: text => toasts.push(text)});
    vm.runInContext(fs.readFileSync(file, 'utf8'), context);
    const page = context[name]();
    page.$nextTick = () => ready.promise;
    page.location = '1'; page.onScan = () => { page.decoded = true; };
    return {page, attempts, toasts, ready};
}
for (const [file, name] of [['scan.js', 'scanPage'], ['shelf-fill.js', 'shelfFillPage'],
    ['item_edit.js', 'isbnCamera'], ['item_edit.js', 'upcCamera']]) {
    test(name + ': cancel before nextTick never starts; retry owns failures/decodes', async () => {
        const h = callerHarness('static/js/' + file, name);
        const old = h.page.startCamera();
        await h.page.stopCamera();
        const retry = h.page.startCamera();
        h.ready.resolve(); await tick();
        // The cancelled nextTick must not acquire a camera or replace B.
        assert.equal(h.attempts.length, 2);
        const current = h.attempts[1]; current.pending.resolve(); await retry; await old;
        assert.equal(h.page.scanner, current);
        assert.equal(h.page.cameraActive, true);
        await h.page.stopCamera();
        const a = h.page.startCamera(); await tick();
        const first = h.attempts[2];
        await h.page.stopCamera();
        const b = h.page.startCamera(); await tick();
        const second = h.attempts[3]; second.pending.resolve(); await b;
        first.pending.reject(new Error('old denial')); await a;
        first.opts.onDecode('stale');
        assert.equal(h.page.decoded, undefined);
        assert.equal(h.page.scanner, second);
        assert.equal(h.page.cameraActive, true);
        assert.deepEqual(h.toasts, []);
        await h.page.stopCamera();
        const failure = h.page.startCamera(); await tick();
        h.attempts[4].pending.reject(new Error('current denial')); await failure;
        assert.equal(h.page.cameraActive, false);
        assert.equal(h.toasts.length, 1);
        assert.equal(h.attempts[4].stopped, 1);
    });
}

test('photo capture: cancel acquisition, restart, then release old stream', async () => {
    const attempts = [], video = {srcObject: null, play: () => Promise.resolve()};
    const context = vm.createContext({window: {}, document: {getElementById: () => video},
        navigator: {mediaDevices: {getUserMedia() { const d = deferred(); attempts.push(d); return d.promise; }}}, t: s => s});
    vm.runInContext(fs.readFileSync('static/js/intake-capture.js', 'utf8'), context);
    const capture = context.window.createPhotoCapture({videoEl: video});
    const a = capture.start(); assert.equal(capture.start(), a); await tick();
    await capture.stop();
    const b = capture.start(); await tick();
    assert.equal(attempts.length, 2);
    let stopsA = 0, stopsB = 0;
    const streamA = {getTracks: () => [{stop() { stopsA++; }}]};
    const streamB = {getTracks: () => [{stop() { stopsB++; }}]};
    attempts[1].resolve(streamB); await b;
    attempts[0].resolve(streamA); await a;
    assert.equal(stopsA, 1); assert.equal(stopsB, 0);
    assert.equal(video.srcObject, streamB); assert.equal(capture.active(), true);
    await capture.stop(); assert.equal(stopsB, 1); assert.equal(capture.active(), false);
});
