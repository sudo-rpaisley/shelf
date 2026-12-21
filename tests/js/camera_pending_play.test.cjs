// Independent synthetic media-resource model exercising actual scanner-engine.js.
// Stop must not depend on eventual permission/playback promise settlement.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {test} = require('node:test');
const tick = () => new Promise(resolve => setImmediate(resolve));
function defer() {
    let resolve, reject;
    const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
    return {promise, resolve, reject};
}

function fixture(touch) {
    const nodes = new Map(), attempts = [];
    class Node {
        constructor(id) { this.id=id; this.srcObject=null; nodes.set(id,this); }
        cloneNode() { return new Node(this.id); }
        replaceWith(value) { nodes.set(this.id,value); }
        prepend(value) { nodes.set(value.id,value); }
        remove() { this.removed=true; }
        querySelector() { return this.video || null; }
    }
    new Node('reader'); new Node('video');
    function attempt(video) {
        const play=defer();
        const state={video,play,stops:0,startSettled:false,live:true};
        state.handle={stop(){state.stops++;state.live=false;video.srcObject=null;}};
        video.srcObject={getTracks:()=>[{stop(){state.live=false;}}]};
        video.play=()=>play.promise;
        attempts.push(state);
        return state;
    }
    class Html5Qrcode {
        constructor(id) { this.surface=nodes.get(id); }
        start() { const video=new Node('held-video');this.surface.video=video;this.state=attempt(video);
            this.state.startSettled=true;return Promise.resolve(); }
        stop() { this.state.handle.stop();return Promise.resolve(); }
    }
    class BrowserMultiFormatReader {
        decodeFromConstraints(_constraints,video) { const state=attempt(video);
            return state.play.promise.then(()=>{state.startSettled=true;return state.handle;}); }
    }
    const context=vm.createContext({window:{matchMedia:()=>({matches:!touch})},
        document:{getElementById:id=>nodes.get(id),createElement:()=>new Node('')},
        navigator:{userAgent:touch?'independent-synthetic-model':'iPhone'},console:{info(){}},Html5Qrcode,
        ZXingBrowser:{BrowserMultiFormatReader,BarcodeFormat:{}},Map,WeakMap,WeakSet});
    vm.runInContext(fs.readFileSync('static/js/scanner-engine.js','utf8'),context);
    return {scanner:context.window.createBarcodeScanner({html5ElId:'reader',videoEl:'video',onDecode(){}}),attempts};
}

for (const touch of [true,false]) {
    test((touch?'html5':'zxing') + ': Stop ends acquired tracks while playback delivery remains pending',async()=>{
        const h=fixture(touch);
        assert.equal(h.scanner.engine,touch?'html5-qrcode':'zxing');
        const started=h.scanner.start();await tick();
        const state=h.attempts[0];assert.equal(state.live,true);
        if(touch)assert.equal(state.startSettled,true,'underlying html5 start is already safe to stop');
        await h.scanner.stop();
        try { assert.equal(state.live,false,'Stop left acquired camera tracks live until the pending playback promise settles'); }
        finally { state.play.resolve();await started; }
    });
}

// Both review cases use the fork's native engine selection. The additional
// model below follows the native public decodeFromConstraints -> decodeFromStream
// acquisition boundary and HTML5's unawaited initial play, then wrapper play.
function acquisitionFixture(touch, failFirstPlay = false) {
    const nodes = new Map(), attempts = [], decoded = [];
    class Node {
        constructor(id) { this.id = id; this.srcObject = null; this.tagName = 'DIV'; nodes.set(id, this); }
        cloneNode() { return new Node(this.id); }
        replaceWith(node) { nodes.set(this.id, node); }
        prepend(node) { nodes.set(node.id, node); }
        append(node) { this.video = node; }
        remove() { this.removed = true; }
        querySelector() { return this.video || null; }
    }
    new Node('reader'); new Node('video');
    function createAttempt() {
        const permission = defer(), play = defer();
        const track = {readyState: 'live', stop() { this.readyState = 'ended'; }};
        const stream = {getTracks: () => [track], getVideoTracks: () => [track]};
        const state = {permission, play, track, stream, attached: false, playCalls: 0, controlsStopped: 0};
        state.controls = {stop() { state.controlsStopped++; track.stop(); state.video.srcObject = null; }};
        attempts.push(state);
        return state;
    }
    function attach(state, video) {
        state.video = video; state.attached = true; video.srcObject = state.stream;
    }
    function configurePlay(state, video) {
        video.tagName = 'VIDEO';
        video.play = () => {
            state.playCalls++;
            if (touch && state.playCalls === 1) {
                return failFirstPlay ? Promise.reject(new Error('initial native play failed')) : Promise.resolve();
            }
            return state.play.promise;
        };
    }
    class Html5Qrcode {
        constructor(id) { this.surface = nodes.get(id); }
        start(_constraints, _config, callback) {
            const state = this.state = createAttempt(); state.callback = callback;
            return state.permission.promise.then(() => {
                const video = new Node('acquired-video'); configurePlay(state, video);
                this.surface.append(video); attach(state, video);
                video.play(); // Intentionally unawaited, matching the vendored library.
            });
        }
        stop() { this.state.controls.stop(); return Promise.resolve(); }
    }
    class BrowserMultiFormatReader {
        decodeFromConstraints(_constraints, video, callback) {
            const state = createAttempt(); state.callback = callback; configurePlay(state, video);
            return state.permission.promise.then(() => this.decodeFromStream(state.stream, video, callback));
        }
        decodeFromStream(stream, video) {
            const state = attempts.find(candidate => candidate.stream === stream);
            attach(state, video);
            return video.play().then(() => state.controls);
        }
    }
    const context = vm.createContext({window: {matchMedia: () => ({matches: !touch})},
        document: {getElementById: id => nodes.get(id), createElement: () => new Node('')},
        navigator: {userAgent: touch ? 'public-acquisition-model' : 'iPhone'}, console: {info() {}}, Html5Qrcode,
        ZXingBrowser: {BrowserMultiFormatReader, BarcodeFormat: {}}, Map, WeakMap, WeakSet});
    vm.runInContext(fs.readFileSync('static/js/scanner-engine.js', 'utf8'), context);
    return {scanner: context.window.createBarcodeScanner({html5ElId: 'reader', videoEl: 'video',
        onDecode: value => decoded.push(value)}), attempts, decoded};
}

for (const touch of [true, false]) {
    for (const phase of ['permission', 'playback']) {
        test((touch ? 'html5' : 'zxing') + ': cancelled ' + phase + ' releases only A before held playback delivery', async () => {
            const h = acquisitionFixture(touch);
            assert.equal(h.scanner.engine, touch ? 'html5-qrcode' : 'zxing');
            const first = h.scanner.start(); await tick(); const a = h.attempts[0];
            if (phase === 'playback') { a.permission.resolve(); await tick(); assert.equal(a.attached, true); }
            await h.scanner.stop();
            const second = h.scanner.start(); await tick(); const b = h.attempts[1];
            b.permission.resolve(); await tick(); assert.equal(b.attached, true);
            if (phase === 'permission') { a.permission.resolve(); await tick(); }
            try {
                assert.equal(a.track.readyState, 'ended', 'A remains live before any held play delivery is released');
                assert.equal(b.track.readyState, 'live', 'A cleanup must never release B');
                const value = 'stale';
                a.callback(touch ? value : {getText: () => value});
                a.callback(touch ? value : {getText: () => value});
                assert.deepEqual(h.decoded, []);
                await h.scanner.stop();
                assert.equal(b.track.readyState, 'ended', 'B Stop also releases its pending playback stream');
            } finally {
                a.play.resolve(); b.play.resolve();
                await Promise.all([first, second]);
            }
        });
    }
}

test('html5 observes the unawaited native play and reports a genuine current-attempt failure', async () => {
    const h = acquisitionFixture(true, true);
    const started = h.scanner.start();
    const failure = assert.rejects(started, /initial native play failed/);
    await tick(); h.attempts[0].permission.resolve(); h.attempts[0].play.resolve();
    await failure;
    assert.equal(h.attempts[0].track.readyState, 'ended');
    await h.scanner.stop();
});

test('two early frames cannot submit a Shelf Fill scan before playback succeeds', async () => {
    const h = acquisitionFixture(true);
    const started = h.scanner.start();
    const failure = assert.rejects(started, /playback refused/);
    await tick();
    const first = h.attempts[0];
    first.permission.resolve(); await tick();
    assert.equal(first.playCalls, 2);
    first.callback('9780306406157'); first.callback('9780306406157');
    first.play.reject(new Error('playback refused'));
    await failure;
    assert.deepEqual(h.decoded, []);
    assert.equal(first.track.readyState, 'ended');
    const retry = h.scanner.start(); await tick();
    const second = h.attempts[1];
    second.permission.resolve(); second.play.resolve(); await retry;
    second.callback('9780306406157'); second.callback('9780306406157');
    assert.deepEqual(h.decoded, ['9780306406157']);
    await h.scanner.stop();
    assert.equal(second.track.readyState, 'ended');
});
