"""Actual first-party JS with deferred engine/consumer lifecycle models."""

from pathlib import Path
import subprocess


def test_camera_recovery_js():
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        ["node", "--test", "tests/js/camera_recovery.test.cjs"],
        cwd=root, text=True, capture_output=True, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_camera_stop_releases_pending_playback_resources():
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        ["node", "--test", "tests/js/camera_pending_play.test.cjs"],
        cwd=root, text=True, capture_output=True, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
