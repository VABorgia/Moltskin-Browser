"""Tests for the in-place Windows portable self-update."""

from __future__ import annotations

import sys

from moltskin.services.core import portable_windows_update as pwu
from moltskin.services.core import updater


def _fake_portable_root(tmp_path):
    root = tmp_path / "Moltskin"
    (root / "python").mkdir(parents=True)
    (root / "Browser").mkdir(parents=True)
    (root / "moltskin").mkdir(parents=True)
    (root / "VERSION").write_text("1.0.21\n", encoding="ascii")
    (root / "python" / "pythonw.exe").write_bytes(b"")
    (root / "Browser" / "chrome.exe").write_bytes(b"")
    return root


def test_platform_picker_prefers_portable_zip_only_when_asked():
    assets = [
        {"name": "Moltskin-1.0.21-Setup-x64.exe", "browser_download_url": "https://ex/win.exe", "size": 1},
        {"name": "Moltskin-1.0.21-Windows-x64.zip", "browser_download_url": "https://ex/win.zip", "size": 2},
        {"name": "SHA256SUMS.txt", "browser_download_url": "https://ex/SHA256SUMS.txt", "size": 3},
    ]
    exe_asset, _ = updater._pick_platform_asset(assets, sys_platform="win32", machine="amd64")
    assert exe_asset is not None and exe_asset["name"] == "Moltskin-1.0.21-Setup-x64.exe"

    zip_asset, sha_asset = updater._pick_platform_asset(
        assets, sys_platform="win32", machine="amd64", prefer_portable_zip=True
    )
    assert zip_asset is not None and zip_asset["name"] == "Moltskin-1.0.21-Windows-x64.zip"
    assert sha_asset is not None and sha_asset["name"] == "SHA256SUMS.txt"


def test_detect_windows_portable_root(tmp_path, monkeypatch):
    root = _fake_portable_root(tmp_path)
    monkeypatch.setattr(updater.config, "ROOT", root)
    monkeypatch.setattr(updater.sys, "platform", "win32")
    assert updater.detect_windows_portable_root() == root

    monkeypatch.setattr(updater.sys, "platform", "darwin")
    assert updater.detect_windows_portable_root() is None

    (root / "Browser" / "chrome.exe").unlink()
    monkeypatch.setattr(updater.sys, "platform", "win32")
    assert updater.detect_windows_portable_root() is None


def test_spawn_apply_copies_helper_and_launches_extract(tmp_path, monkeypatch):
    root = _fake_portable_root(tmp_path)
    launched = []
    monkeypatch.setattr(
        pwu.subprocess, "Popen", lambda cmd, **kw: launched.append((cmd, kw)) or object()
    )
    zip_path = root / "data" / "updates" / "Moltskin-1.0.21-Windows-x64.zip"
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    zip_path.write_bytes(b"PK")

    helper = pwu.spawn_apply(zip_path, root, "1.0.21")

    assert helper == root / "data" / "updates" / "apply_update.py"
    assert helper.is_file()
    assert launched, "the extract phase must be started"
    cmd = launched[0][0]
    assert cmd[0].endswith("pythonw.exe")
    assert "--phase" in cmd and "extract" in cmd
    assert "--zip" in cmd and str(zip_path) in cmd
    assert "--root" in cmd and str(root) in cmd


def test_copy_phase_replaces_app_tree_but_never_touches_data(tmp_path, monkeypatch):
    root = _fake_portable_root(tmp_path)
    (root / "VERSION").write_text("1.0.20\n", encoding="ascii")
    (root / "data").mkdir(parents=True)
    (root / "data" / "keep.txt").write_text("keep", encoding="utf-8")

    staging = tmp_path / "staged" / "Moltskin-1.0.21-Windows-x64"
    (staging / "moltskin").mkdir(parents=True)
    (staging / "moltskin" / "app.py").write_text("new", encoding="utf-8")
    (staging / "VERSION").write_text("1.0.21\n", encoding="ascii")
    (staging / "data").mkdir(parents=True)
    (staging / "data" / "keep.txt").write_text("OVERWRITE", encoding="utf-8")

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "apply_update.py",
            "--phase",
            "copy",
            "--root",
            str(root),
            "--version",
            "1.0.21",
            "--staging",
            str(staging),
            "--no-relaunch",
        ],
    )
    assert pwu.main() == 0
    assert (root / "VERSION").read_text(encoding="ascii").strip() == "1.0.21"
    assert (root / "moltskin" / "app.py").read_text(encoding="utf-8") == "new"
    assert (root / "data" / "keep.txt").read_text(encoding="utf-8") == "keep"
