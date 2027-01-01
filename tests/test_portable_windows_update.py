"""Tests for the in-place Windows portable self-update."""

from __future__ import annotations

import hashlib
from pathlib import Path
import sys

import httpx
import pytest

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


@pytest.mark.parametrize("installed", [False, True], ids=["portable", "inno-setup"])
def test_windows_update_uses_only_the_matching_handoff(data_dir, monkeypatch, installed):
    root = _fake_portable_root(data_dir)
    if installed:
        (root / "unins000.exe").touch()
    monkeypatch.setattr(updater.config, "ROOT", root)
    monkeypatch.setattr(updater.sys, "platform", "win32")
    setup = "Moltskin-99.0.0-Setup-x64.exe"
    archive = "Moltskin-99.0.0-Windows-x64.zip"
    payload = b"test release"
    digest = hashlib.sha256(payload).hexdigest()
    assets = [
        {"name": name, "browser_download_url": f"https://example.org/{name}"}
        for name in (setup, archive, "SHA256SUMS.txt")
    ]

    def respond(request):
        if request.url.path.endswith("/SHA256SUMS.txt"):
            return httpx.Response(200, text=f"{digest}  {setup}\n{digest}  {archive}\n")
        if request.url.path in (f"/{setup}", f"/{archive}"):
            return httpx.Response(200, content=payload)
        return httpx.Response(200, json=[{"tag_name": "v99.0.0", "assets": assets}])

    client = httpx.Client
    monkeypatch.setattr(updater.httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(respond)))
    manager = updater.UpdateManager()
    events = []
    monkeypatch.setattr(pwu, "spawn_apply", lambda path, dest, version: events.append((path.name, dest, version)))
    monkeypatch.setattr(updater.launcher, "stop_all_active", lambda actor: events.append(actor))
    monkeypatch.setattr(updater.os, "startfile", lambda path: events.append(Path(path).name), raising=False)
    monkeypatch.setattr(manager, "_schedule_windows_installer_handoff_exit", lambda: events.append("exit"))
    # Exercise the real installer handoff condition with shutdown stubbed out.
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)

    info = manager.check_for_updates()
    assert info["asset_name"] == (setup if installed else archive)
    assert info["can_auto_install"] is (not installed)
    assert manager.current_info()["can_auto_replace"] is (not installed)
    manager._run_download_and_apply(info)
    if installed:
        assert events == ["self-update", setup, "exit"]
        assert manager.current_info()["job"]["state"] == "ready_manual"
    else:
        assert events == ["self-update", (archive, root, "99.0.0")]
        assert manager.current_info()["job"]["state"] == "applying"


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


def test_safe_extract_zip_blocks_traversal_and_symlinks(tmp_path):
    import zipfile

    bad_traversal = tmp_path / "traversal.zip"
    with zipfile.ZipFile(bad_traversal, "w") as zf:
        zf.writestr("../escape.txt", "boom")
    with pytest.raises(ValueError, match="traversal|unsafe"):
        pwu._safe_extract_zip(bad_traversal, tmp_path / "stage1")
    assert not (tmp_path / "escape.txt").exists()

    bad_symlink = tmp_path / "symlink.zip"
    with zipfile.ZipFile(bad_symlink, "w") as zf:
        info = zipfile.ZipInfo("Moltskin/link")
        info.external_attr = (0o120777) << 16
        zf.writestr(info, "/etc/passwd")
    with pytest.raises(ValueError, match="symlink"):
        pwu._safe_extract_zip(bad_symlink, tmp_path / "stage2")

    good_zip = tmp_path / "good.zip"
    with zipfile.ZipFile(good_zip, "w") as zf:
        zf.writestr("Moltskin-1.0.22-Windows-x64/", "")
        zf.writestr("Moltskin-1.0.22-Windows-x64/VERSION", "1.0.22\n")
    pwu._safe_extract_zip(good_zip, tmp_path / "stage3")
    assert (tmp_path / "stage3" / "Moltskin-1.0.22-Windows-x64" / "VERSION").read_text(encoding="ascii").strip() == "1.0.22"


def test_relaunch_prefers_native_launcher_exe_over_vbs(tmp_path, monkeypatch):
    root = _fake_portable_root(tmp_path)
    (root / "Moltskin.exe").write_bytes(b"MZ")
    (root / "Start Moltskin.vbs").write_text("WScript.Quit", encoding="ascii")
    launched = []
    monkeypatch.setattr(pwu.subprocess, "Popen", lambda cmd, **kw: launched.append(cmd) or object())

    pwu._relaunch(root, root / "data" / "updates" / "apply_update.log")
    assert launched == [[str(root / "Moltskin.exe")]]


def test_cleanup_stale_staging_reclaims_old_dirs_and_keeps_active_interpreter(tmp_path, monkeypatch):
    root = _fake_portable_root(tmp_path)
    old_stage = root / "data" / "updates" / "staging-1.0.21"
    active_stage = root / "data" / "updates" / "staging-1.0.22"
    (old_stage / "python").mkdir(parents=True)
    (active_stage / "python").mkdir(parents=True)
    active_exe = active_stage / "python" / "pythonw.exe"
    active_exe.write_bytes(b"")
    monkeypatch.setattr(pwu.sys, "executable", str(active_exe))

    removed = pwu.cleanup_stale_staging_for_root(root)
    assert removed == 1
    assert not old_stage.exists()
    assert active_stage.exists()
