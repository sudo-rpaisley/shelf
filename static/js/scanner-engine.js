// Shared barcode-scanner engine, consumed by the scan page and the store PWA.
//
// Framework-free on purpose: the store shell must run offline and loads no
// client-side framework at all. This module owns engine selection,
// construction, frame confirmation and teardown. Repeat-scan handling, toasts
// and page state stay with the caller.
//
// Contract:
//   window.createBarcodeScanner({ html5ElId, videoEl, html5Config, onDecode, forceZxing? })
//     -> { engine: 'zxing'|'html5-qrcode', start(), stop(), pause(), resume() }
//
//   start() and stop() return Promises under both strategies. start() rejects
//   on a start failure — the page handles the error UX; strategies never touch
//   page state and never raise toasts. stop()/pause()/resume() never reject,
//   and are safe no-ops when the engine is idle. resume() resolves to false
//   if a live scanner failed to restart, so the caller can offer Start again.
(function () {
    'use strict';

    // @zxing/browser UMD exports as ZXingBrowser (not ZXing).
    // DecodeHintType isn't re-exported — use the numeric enum values
    // from @zxing/library: POSSIBLE_FORMATS=2, TRY_HARDER=3.
    // ResultMetadataType is likewise not re-exported; UPC_EAN_EXTENSION=7.
    var HINT_POSSIBLE_FORMATS = 2;
    var HINT_TRY_HARDER = 3;
    var META_UPC_EAN_EXTENSION = 7;
    var CONFIRM_WINDOW_MS = 1800;
    var surfaceId = 0;
    var videoTargets = new WeakMap();

    function isIosDevice() {
        var ua = navigator.userAgent;
        return /iPad|iPhone|iPod/.test(ua) || (ua.includes('Macintosh') && 'ontouchend' in document);
    }

    function resolveEl(ref) {
        return typeof ref === 'string' ? document.getElementById(ref) : ref;
    }

    // Camera decoders occasionally produce a single plausible-but-wrong EAN
    // while the phone is moving or autofocus is settling. Do not submit that
    // first frame. A code must be seen twice, unchanged, within a short window.
    // USB/keyboard scans do not pass through this engine and are unaffected.
    function createDecodeGuard(onDecode) {
        var candidate = '';
        var candidateAt = 0;

        return {
            accept: function (decodedText) {
                var now = Date.now();
                if (decodedText === candidate && now - candidateAt <= CONFIRM_WINDOW_MS) {
                    candidate = '';
                    candidateAt = 0;
                    onDecode(decodedText);
                    return;
                }
                candidate = decodedText;
                candidateAt = now;
            },
            reset: function () {
                candidate = '';
                candidateAt = 0;
            }
        };
    }

    function stopStream(stream) {
        if (!stream || typeof stream.getTracks !== 'function') return;
        stream.getTracks().forEach(function (track) {
            try { track.stop(); } catch (e) {}
        });
    }

    function freshVideo(ref) {
        var target = resolveEl(ref);
        var slot = videoTargets.get(target) || {video: target};
        var video = slot.video.cloneNode(false);
        slot.video.replaceWith(video);
        slot.video = video;
        videoTargets.set(target, slot);
        videoTargets.set(video, slot);
        return video;
    }

    function createHtml5Engine(opts) {
        var scanner = false;
        var generation = 0;
        var starting = new WeakSet();
        var surfaces = new WeakMap();
        var disposing = new WeakMap();

        function dispose(handle, surface) {
            if (disposing.has(handle)) return disposing.get(handle);
            var stopped;
            // Native Stop can release tracks as soon as handle.start settles;
            // it must not wait for our additional playback promise.
            try { stopped = handle.stop(); } catch (e) {}
            var video = surface.querySelector('video');
            if (video) stopStream(video.srcObject);
            var work = Promise.resolve(stopped)
                .catch(function () {}).then(function () { surface.remove(); });
            disposing.set(handle, work);
            return work;
        }

        function stop() {
            generation++;
            if (!scanner) return Promise.resolve();
            var handle = scanner;
            scanner = false;
            var surface = surfaces.get(handle);
            surface.hidden = true;
            // html5-qrcode cannot stop until its start has settled. The late
            // continuation disposes this attempt, never a newer renderer.
            if (starting.has(handle)) {
                var video = surface.querySelector('video');
                if (video) stopStream(video.srcObject);
                return Promise.resolve();
            }
            return dispose(handle, surface);
        }

        return {
            engine: 'html5-qrcode',

            start: function () {
                var stopped = stop();
                var attempt = generation;
                var ready = false;
                var surface = document.createElement('div');
                surface.id = opts.html5ElId + '-scanner-' + (++surfaceId);
                document.getElementById(opts.html5ElId).prepend(surface);
                var initialPlay;
                // The vendored renderer appends its video, then calls play()
                // without observing the returned promise. Observe only this
                // attempt's video: Stop may abort playback before it settles.
                var append = surface.append;
                surface.append = function () {
                    Array.from(arguments).forEach(function (node) {
                        if (!node || node.tagName !== 'VIDEO') return;
                        var play = node.play;
                        node.play = function () {
                            var pending = play.apply(this, arguments);
                            var observed = Promise.resolve(pending);
                            observed.catch(function () {});
                            if (!initialPlay) initialPlay = observed;
                            return pending;
                        };
                    });
                    return append.apply(surface, arguments);
                };
                var handle = new Html5Qrcode(surface.id);
                surfaces.set(handle, surface);
                scanner = handle;
                starting.add(handle);
                return stopped.then(function () {
                    if (attempt !== generation) return;
                    return handle.start(
                        { facingMode: 'environment' },
                        opts.html5Config,
                        function (decodedText) {
                            // Frames may arrive before playback resolves. They
                            // must not begin a scan if startup can still fail.
                            if (ready && attempt === generation && scanner === handle) opts.onDecode(decodedText);
                        },
                        function () { /* per-frame decode misses are normal */ }
                    );
                }).then(function () {
                    starting.delete(handle);
                    if (attempt !== generation) return dispose(handle, surface);
                    var video = surface.querySelector('video');
                    var playing = video ? video.play() : undefined;
                    // Retain genuine current-attempt playback failures while
                    // observing the library's initial play as well as ours.
                    return Promise.all([initialPlay, playing]);
                }).then(function () {
                    if (attempt !== generation) return dispose(handle, surface);
                    ready = true;
                }, function (error) {
                    starting.delete(handle);
                    if (scanner === handle) scanner = false;
                    return dispose(handle, surface).then(function () { throw error; });
                });
            },

            stop: stop,

            pause: function () {
                var handle = scanner;
                return Promise.resolve()
                    .then(function () { if (handle && scanner === handle) return handle.pause(true); })
                    .catch(function () {});
            },

            resume: function () {
                var handle = scanner;
                return Promise.resolve()
                    .then(function () { if (handle && scanner === handle) return handle.resume(); })
                    .catch(function () { return false; });
            }
        };
    }

    function zxingDecodedText(result) {
        var text = result.getText();
        try {
            var metadata = result.getResultMetadata && result.getResultMetadata();
            var extension = metadata && metadata.get ? metadata.get(META_UPC_EAN_EXTENSION) : null;
            // EAN/UPC add-ons are either two or five digits. ZXing decodes the
            // carrier and extension separately; concatenate them before handing
            // the value to Shelf so camera scans follow the same server path as
            // USB scanners that already emit carrier+supplement as one string.
            if (typeof extension === 'string' && /^(?:\d{2}|\d{5})$/.test(extension)) {
                return text + extension;
            }
        } catch (e) {
            // Metadata is optional; a perfectly good carrier scan must still
            // succeed when a browser/device does not expose the extension.
        }
        return text;
    }

    function createZxingEngine(opts) {
        var active = false;
        var paused = false;
        var generation = 0;

        function release(state) {
            if (!state) return;
            if (state.controls) {
                var handle = state.controls;
                state.controls = false;
                try { handle.stop(); } catch (e) {}
            }
            // Controls arrive only AFTER playback. Release the owned acquisition
            // (or already attached preview) even while that delivery is pending.
            var stream = state.stream || state.video.srcObject;
            stopStream(stream);
            state.stream = false;
            if (state.video.srcObject === stream) {
                try { state.video.srcObject = null; } catch (e) {}
            }
        }

        function stop() {
            generation++;
            var state = active;
            active = false;
            release(state);
            return Promise.resolve();
        }

        function start() {
            // Single stop -> start: callers may restart a live stream (resume).
            var stopped = stop();
            var attempt = generation;
            // ZXing's controls clear their video on Stop. Give every attempt
            // its own node so a late A cannot detach B's live stream.
            var video = freshVideo(opts.videoEl);
            var state = {video: video, stream: false, controls: false};
            active = state;
            return stopped.then(function () {
                if (attempt !== generation) return;
                var formats = ZXingBrowser.BarcodeFormat;
                var hints = new Map();
                hints.set(HINT_POSSIBLE_FORMATS, [
                    formats.EAN_13,
                    formats.UPC_A,
                    formats.EAN_8,
                    formats.UPC_E,
                    formats.CODE_128
                ]);
                hints.set(HINT_TRY_HARDER, true);

                var reader = new ZXingBrowser.BrowserMultiFormatReader(hints, {
                    delayBetweenScanAttempts: 100,
                    delayBetweenScanSuccess: 250
                });
                // Native 0.1.5 calls this public stream boundary immediately
                // after permission, before attaching/awaiting playback. Capture
                // only this reader's stream, never a global stream registry.
                var decodeFromStream = reader.decodeFromStream;
                reader.decodeFromStream = function (stream, preview, callback) {
                    state.stream = stream;
                    if (attempt !== generation || active !== state) {
                        release(state);
                        return Promise.resolve();
                    }
                    return decodeFromStream.call(reader, stream, preview, callback);
                };

                var constraints = {
                    audio: false,
                    video: {
                        width: { ideal: 1920 },
                        height: { ideal: 1080 },
                        facingMode: { ideal: 'environment' }
                    }
                };

                paused = false;
                return reader.decodeFromConstraints(constraints, video, function (result) {
                    if (attempt === generation && active === state && state.controls && result && !paused) {
                        opts.onDecode(zxingDecodedText(result));
                    }
                });
            }).then(function (handle) {
                if (!handle) return;
                state.controls = handle;
                if (attempt !== generation) {
                    release(state);
                    return;
                }
            }).catch(function (error) {
                release(state);
                if (active === state) active = false;
                throw error;
            });
        }

        return {
            engine: 'zxing',
            start: start,
            stop: stop,

            // ZXing has no native pause: gate the decode callback instead.
            pause: function () {
                paused = true;
                return Promise.resolve();
            },

            resume: function () {
                if (!active || !active.controls) {
                    paused = false;
                    return Promise.resolve();
                }
                return start().catch(function () { return false; });
            }
        };
    }

    function guardedEngine(engine, guard) {
        return {
            engine: engine.engine,
            start: function () {
                guard.reset();
                return engine.start();
            },
            stop: function () {
                guard.reset();
                return engine.stop();
            },
            pause: function () {
                guard.reset();
                return engine.pause();
            },
            resume: function () {
                guard.reset();
                return engine.resume();
            }
        };
    }

    window.createBarcodeScanner = function (opts) {
        var guard = createDecodeGuard(opts.onDecode);
        var guardedOpts = Object.assign({}, opts, { onDecode: guard.accept });

        // Keep the original html5-qrcode scanner on Android and other
        // non-iOS devices. Besides being more reliable for the long 977 EAN
        // carrier in real use, it restores the compact preview, shaded mask and
        // the small 280x100 framing rectangle configured by scan.js.
        //
        // iOS retains ZXing, where that engine is the established compatibility
        // path. A caller may explicitly opt into ZXing for a targeted operation
        // such as reading UPC_EAN_EXTENSION metadata from a magazine add-on;
        // this does not change the normal Android carrier-scanning path.
        var engine = (opts.forceZxing || isIosDevice())
            ? createZxingEngine(guardedOpts)
            : createHtml5Engine(guardedOpts);
        return guardedEngine(engine, guard);
    };
})();
