# Alpine CSP storage-inventory local patch

Shelf vendors **@alpinejs/csp 3.15.9** with one local callback replacement dated
2026-12-11. It is not a new upstream release and the modified bytes are not the
bytes served by either official versioned CDN:

- <https://unpkg.com/@alpinejs/csp@3.15.9/dist/cdn.min.js>
- <https://cdn.jsdelivr.net/npm/@alpinejs/csp@3.15.9/dist/cdn.min.js>

The original 60,527-byte asset has SHA384
`+Plaz+5c53MWWAEUhjPxE9xRB7oJEoQ7W4kqOPeqb0TohG5uxcI9t0I3FV+lWxnD`.
The active, locally computed digest and full upstream MIT notice are in
`static/vendor/HASHES`. Keeping the notice there also distributes it in the
container's existing `COPY static/` step; no image-build change is needed.
The notice comes from the versioned upstream
[LICENSE.md](https://raw.githubusercontent.com/alpinejs/alpine/v3.15.9/LICENSE.md).

## Scope and reproduction

Alpine inventories browser globals before component registration. A native
`SecurityError` from a denied `localStorage` or `sessionStorage` getter formerly
stopped that inventory and the entire CSP build. The patch catches only those
two native refusals, and only when the native `Storage` constructor is available
to keep Storage aliases denied. Otherwise it rethrows the original error.

The existing `styleMedia` exception is unchanged. The parser, evaluator,
Function/eval/global-value restrictions and forbidden-member checks are not
changed. No getter, Storage prototype, global error handler or CSP policy is
replaced or relaxed.

From the repository root:

```bash
python scripts/patch_alpine_storage_boot.py --check
# To reproduce the bounded replacement over exact upstream bytes:
python scripts/patch_alpine_storage_boot.py --apply
python -m pytest tests/test_alpine_storage_boot.py tests/test_vendor_integrity.py -q
```

The helper verifies the original hash, replaces exactly one inventory callback,
computes the patched digest from actual disk bytes, and updates only its HASHES
entry. Reapplying is idempotent. Its `upstream()` function reverses the local
callback and verifies that **every other byte** matches the official original;
unknown input or another mutation is refused rather than normalised.

The six retained storage/error/alias assertions and actual-parser defensive
boundary tests are isolated Node models, not browser privacy-setting proof or
a general sandbox certification. `tests/e2e/test_browse_navigation.py` exercises
the real Browse page with the local and session storage getters refused
individually and together before startup. The filesystem
integrity gate is `tests/test_vendor_integrity.py` (five checks). HASHES uses
SRI-format digests; this does not imply a browser `integrity=` attribute.
