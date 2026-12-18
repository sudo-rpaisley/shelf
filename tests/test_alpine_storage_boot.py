"""One-callback local repair, provenance and unchanged defensive JS boundaries."""

import hashlib
import importlib.util
from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("alpine_storage_patch", ROOT / "scripts/patch_alpine_storage_boot.py")
patch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(patch)


def test_only_one_native_inventory_callback_is_changed():
    actual = patch.ASSET.read_bytes()
    original = patch.upstream(actual)
    assert patch.sri(original) == patch.UPSTREAM_SHA384
    assert hashlib.sha256(original).hexdigest() == "ba91ab71a93fa1b064f04e00c51ba9022a4974d75f5a104a846bf3b0332a3ec3"
    assert len(original) == 60527
    assert original.count(patch.ORIGINAL) == 1
    assert actual.count(patch.PATCHED) == 1
    assert actual == patch.build(original) == patch.build(actual)
    assert actual.replace(patch.PATCHED, patch.ORIGINAL, 1) == original
    assert b'||typeof Storage!=="function")throw e;' in patch.PATCHED


def test_unknown_asset_bytes_cannot_be_normalized_or_written():
    actual = patch.ASSET.read_bytes()
    with pytest.raises(ValueError, match="exact native upstream"):
        patch.build(actual + b"\n/* unexpected alteration */")
    with pytest.raises(ValueError, match="Unknown Alpine bytes"):
        patch.build(b"not the native vendor source")


def test_all_six_preserved_boundary_cases_remain_verbatim():
    source = (ROOT / "tests/js/alpine_storage_boot.test.cjs").read_bytes()
    assert hashlib.sha256(source).hexdigest() == "e6f459666934131186072217cec2576ea81b071395351acc32fd9697fb5c2227"


@pytest.mark.parametrize("case", ["readable", "local-denied", "session-denied", "both-denied",
                                  "storage-other-errors", "unrelated-security-error"])
def test_actual_inventory_keeps_sandbox_and_error_boundaries(case):
    result = subprocess.run(
        ["node", "tests/js/alpine_storage_boot.test.cjs", case],
        cwd=ROOT, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_actual_parser_and_missing_constructor_boundaries():
    result = subprocess.run(
        ["node", "--test", "tests/js/alpine_storage_parser.test.cjs"],
        cwd=ROOT, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_local_patch_provenance_and_full_mit_notice_ship_with_the_asset():
    hashes = patch.HASHES.read_text(encoding="utf-8")
    actual = patch.ASSET.read_bytes()
    assert patch.hash_entry(hashes, patch.ASSET.name) == patch.sri(actual)
    assert patch.sri(actual) != patch.UPSTREAM_SHA384
    assert "LOCAL PATCH 2026-12-11: Alpine.js CSP 3.15.9" in hashes
    assert "NOT upstream CDN bytes" in hashes
    assert "original 60527 bytes" in hashes
    assert patch.UPSTREAM_SHA384 in hashes
    assert "https://unpkg.com/@alpinejs/csp@3.15.9/dist/cdn.min.js" in hashes
    assert "https://cdn.jsdelivr.net/npm/@alpinejs/csp@3.15.9/dist/cdn.min.js" in hashes
    assert "https://raw.githubusercontent.com/alpinejs/alpine/v3.15.9/LICENSE.md" in hashes
    notice = hashes.split("# BEGIN Alpine.js 3.15.9 upstream MIT notice\n", 1)[1].split("# END Alpine.js 3.15.9 upstream MIT notice", 1)[0]
    licence = "\n".join(line[2:] if line.startswith("# ") else "" for line in notice.splitlines()) + "\n"
    assert hashlib.sha256(licence.encode()).hexdigest() == "08b7502da6e7aa1d0bbdc97d220fbf669b9366c61bd0f072238283c89bc4773a"
    assert "COPY static/ ./static/" in (ROOT / "Dockerfile").read_text()
    assert (ROOT / "docs/vendor/alpine-csp-storage-patch.md").is_file()


def test_reproduction_updates_only_the_asset_digest_and_is_idempotent(tmp_path):
    original = patch.upstream(patch.ASSET.read_bytes())
    asset = tmp_path / patch.ASSET.name
    hashes = tmp_path / "HASHES"
    asset.write_bytes(original)
    before = patch.HASHES.read_text(encoding="utf-8")
    current_digest = patch.hash_entry(before, asset.name)
    unpatched_hashes = before.replace(f"{asset.name} sha384-{current_digest}", f"{asset.name} sha384-{patch.sri(original)}", 1)
    hashes.write_text(unpatched_hashes, encoding="utf-8")
    actual = patch.apply(asset, hashes)
    assert actual == patch.build(original)
    assert patch.hash_entry(hashes.read_text(encoding="utf-8"), asset.name) == patch.sri(asset.read_bytes())
    assert hashes.read_text(encoding="utf-8") == before
    assert patch.apply(asset, hashes) == actual
    assert patch.check(asset, hashes) == actual


def test_reproduction_refuses_an_unrecognised_digest_without_writing(tmp_path):
    original = patch.upstream(patch.ASSET.read_bytes())
    asset = tmp_path / patch.ASSET.name
    hashes = tmp_path / "HASHES"
    asset.write_bytes(original)
    hashes.write_text(f"{asset.name} sha384-unrecognised\n")
    with pytest.raises(ValueError, match="Unknown existing Alpine CSP digest"):
        patch.apply(asset, hashes)
    assert asset.read_bytes() == original
    assert hashes.read_text() == f"{asset.name} sha384-unrecognised\n"


def test_reproduction_cli_checks_actual_disk_bytes():
    import sys
    result = subprocess.run(
        [sys.executable, "scripts/patch_alpine_storage_boot.py", "--check"],
        cwd=ROOT, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "sha384-" + patch.sri(patch.ASSET.read_bytes()) in result.stdout
