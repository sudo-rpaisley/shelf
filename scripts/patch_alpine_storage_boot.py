#!/usr/bin/env python3
"""Reproduce Shelf's one-callback local patch to Alpine CSP 3.15.9.

No download, upgrade, global storage shim or evaluator replacement. Unknown
bytes fail closed. Reversal must recover the exact official upstream asset.
--apply changes only that asset and its computed digest in static/vendor/HASHES;
the default/--check verifies both without writing. See the LOCAL PATCH record.
"""

import argparse
import base64
import hashlib
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
ASSET = ROOT / "static/vendor/alpinejs-csp-3.15.9.min.js"
HASHES = ROOT / "static/vendor/HASHES"
UPSTREAM_SHA384 = "+Plaz+5c53MWWAEUhjPxE9xRB7oJEoQ7W4kqOPeqb0TohG5uxcI9t0I3FV+lWxnD"
ORIGINAL = b'Object.getOwnPropertyNames(globalThis).forEach(t=>{t!=="styleMedia"&&un.add(globalThis[t])});'
PATCHED = b'''/* Shelf: unavailable Storage getters must not stop CSP initialization.
 * Keep readable globals denied; deny Storage aliases even if access returns. */
Object.getOwnPropertyNames(globalThis).forEach(t=>{
    if(t==="styleMedia")return;
    try{un.add(globalThis[t])}
    catch(e){
        if((t!=="localStorage"&&t!=="sessionStorage")||!(e instanceof DOMException)||e.name!=="SecurityError"||typeof Storage!=="function")throw e;
        if(typeof Storage==="function")un.has=e=>e instanceof Storage||Set.prototype.has.call(un,e);
    }
});'''


def sri(data):
    return base64.b64encode(hashlib.sha384(data).digest()).decode("ascii")


def upstream(data):
    if sri(data) == UPSTREAM_SHA384:
        return data
    if data.count(PATCHED) != 1:
        raise ValueError("Unknown Alpine bytes: expected native upstream or exactly one local patch")
    original = data.replace(PATCHED, ORIGINAL, 1)
    if sri(original) != UPSTREAM_SHA384:
        raise ValueError("Local patch does not reverse to the exact native upstream bytes")
    return original


def build(data):
    original = upstream(data)
    if original.count(ORIGINAL) != 1:
        raise ValueError("Native global-inventory anchor must occur exactly once")
    return original.replace(ORIGINAL, PATCHED, 1)


def hash_entry(text, filename):
    entries = re.findall(rf"^{re.escape(filename)} sha384-(\S+)$", text, re.M)
    if len(entries) != 1:
        raise ValueError("Expected exactly one Alpine CSP digest entry in HASHES")
    return entries[0]


def apply(asset, hashes):
    current = asset.read_bytes()
    expected = build(current)
    recorded = hashes.read_text(encoding="utf-8")
    previous = hash_entry(recorded, asset.name)
    if previous not in (sri(current), sri(expected)):
        raise ValueError("Unknown existing Alpine CSP digest; refusing to overwrite HASHES")
    updated = recorded.replace(f"{asset.name} sha384-{previous}", f"{asset.name} sha384-{sri(expected)}", 1)
    if current != expected:
        asset.write_bytes(expected)
    # Re-read the actual on-disk bytes, never treat a supplied SRI as proof.
    actual = asset.read_bytes()
    if actual != expected or sri(actual) != hash_entry(updated, asset.name):
        raise ValueError("Integrated Alpine CSP bytes/digest do not match the bounded build")
    if updated != recorded:
        hashes.write_text(updated, encoding="utf-8")
    return actual


def check(asset, hashes):
    actual = asset.read_bytes()
    if actual != build(actual):
        raise ValueError("Alpine storage boot patch is not applied")
    if hash_entry(hashes.read_text(encoding="utf-8"), asset.name) != sri(actual):
        raise ValueError("HASHES does not match the actual patched Alpine CSP bytes")
    return actual


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--check", action="store_true")
    args = parser.parse_args()
    try:
        actual = apply(ASSET, HASHES) if args.apply else check(ASSET, HASHES)
    except ValueError as error:
        parser.exit(1, str(error) + "\n")
    print(f"{ASSET.name} sha384-{sri(actual)} (computed from {len(actual)} on-disk bytes)")
    print("LOCAL PATCH: exactly one callback; reversal verifies every official upstream byte")


if __name__ == "__main__":
    main()
