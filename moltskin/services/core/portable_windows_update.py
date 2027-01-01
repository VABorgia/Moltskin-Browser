"""In-place self-update for the portable Windows build of Moltskin.

Windows ships two artifacts: an Inno Setup ``Setup-x64.exe`` (which installs to
``%LOCALAPPDATA%\\Moltskin``) and a portable ``Moltskin-<version>-Windows-x64.zip``
that users extract anywhere. The installer never touches an extracted portable
folder, so such installs must replace themselves from the release ZIP.

The replacement runs in two phases so no interpreter file is locked while it is
replaced:

1. ``extract`` runs from the installed interpreter: unpack the verified ZIP into
   ``data\\updates\\staging-<version>``, stop every Moltskin process inside the
   install root, then hand over to phase 2.
2. ``copy`` runs from the *staged* interpreter: replace the application tree
   (``data`` is never touched) and relaunch the control panel.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import subprocess
import sys
import time
import zipfile

DATA_DIRNAME = "data"
LOG_NAME = "apply_update.log"
HELPER_NAME = "apply_update.py"


def _log(log_path: Path, message: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}"
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def _pid_alive(pid: int) -> bool:
    try:
        import psutil

        return psutil.pid_exists(pid)
    except Exception:  # noqa: BLE001
        return False


def _stop_install_processes(root: Path, log_path: Path, timeout: float = 60.0) -> None:
    """Kill every process whose executable lives inside the install root (except us)."""
    me = os.getpid()
    root_prefix = str(root).lower().rstrip("\\") + "\\"
    deadline = time.time() + timeout
    while True:
        victims: list[int] = []
        try:
            import psutil

            for proc in psutil.process_iter(["pid", "exe"]):
                try:
                    pid = int(proc.info["pid"])
                    exe = (proc.info.get("exe") or "").lower()
                except Exception:  # noqa: BLE001
                    continue
                if pid != me and exe.startswith(root_prefix):
                    victims.append(pid)
        except Exception as exc:  # noqa: BLE001
            _log(log_path, f"无法枚举进程（{exc}），跳过自动停止")
            return
        alive = [pid for pid in victims if _pid_alive(pid)]
        if not alive:
            return
        _log(log_path, f"停止 Moltskin 进程: {sorted(alive)}")
        for pid in alive:
            # No /T: this process may itself be a child of the daemon being stopped.
            subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, check=False)
        if time.time() >= deadline:
            _log(log_path, f"警告: 仍有进程未退出 {sorted(alive)}")
            return
        time.sleep(0.5)


def _copy_file(source: Path, target: Path, log_path: Path, failures: list[str]) -> None:
    last: OSError | None = None
    for attempt in range(6):
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            return
        except OSError as exc:
            last = exc
            time.sleep(0.5 + attempt * 0.5)
    failures.append(f"{target}: {last}")
    _log(log_path, f"复制失败 {target} -> {last}")


def _copy_tree(source: Path, destination: Path, log_path: Path) -> list[str]:
    failures: list[str] = []
    for item in sorted(source.iterdir(), key=lambda path: path.name.lower()):
        if item.name.lower() == DATA_DIRNAME:
            continue
        if item.is_dir():
            for path in sorted(item.rglob("*")):
                if path.is_file():
                    _copy_file(path, destination / path.relative_to(source), log_path, failures)
        elif item.is_file():
            _copy_file(item, destination / item.name, log_path, failures)
    return failures


def _wait_for_exit(pid: int, log_path: Path, timeout: float = 120.0) -> None:
    """Wait until the phase-1 process is gone so python/pythonw.exe is not locked."""
    if pid <= 0:
        return
    deadline = time.time() + timeout
    while _pid_alive(pid):
        if time.time() >= deadline:
            _log(log_path, "等待阶段一进程退出超时，继续替换（可能有个别文件被占用）")
            return
        time.sleep(0.3)
    # Give Windows a moment to release the image mapping of the old interpreter.
    time.sleep(1.5)
    _log(log_path, f"阶段一进程 {pid} 已退出，开始替换文件")


def _relaunch(root: Path, log_path: Path) -> None:
    launcher = root / "Moltskin.exe"
    vbs = root / "Start Moltskin.vbs"
    pythonw = root / "python" / "pythonw.exe"
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
        subprocess, "CREATE_NEW_PROCESS_GROUP", 0
    )
    try:
        if launcher.is_file():
            subprocess.Popen(
                [str(launcher)], cwd=str(root), close_fds=True, creationflags=flags
            )
        elif vbs.is_file():
            subprocess.Popen(
                ["wscript.exe", str(vbs)], cwd=str(root), close_fds=True, creationflags=flags
            )
        elif pythonw.is_file():
            env = dict(os.environ)
            env["MOLTSKIN_CHROMIUM_BINARY"] = str(root / "Browser" / "chrome.exe")
            env["MOLTSKIN_DATA_DIR"] = str(root / "data")
            subprocess.Popen(
                [str(pythonw), str(root / "chromium" / "open_panel.py"), "--serve"],
                cwd=str(root),
                env=env,
                close_fds=True,
                creationflags=flags,
            )
        else:
            _log(log_path, "未找到可用启动器，请手动启动 Moltskin")
            return
        _log(log_path, "已重新启动 Moltskin")
    except Exception as exc:  # noqa: BLE001
        _log(log_path, f"重新启动失败: {exc}")


def _safe_extract_zip(zip_path: str | Path, staging: Path) -> None:
    """Extract zip_path into staging after rejecting traversal, drive paths, and symlinks."""
    staging_resolved = staging.resolve()
    with zipfile.ZipFile(zip_path) as archive:
        members = archive.infolist()
        for info in members:
            raw_name = info.filename.replace("\\", "/")
            if not raw_name or raw_name.startswith("/") or ":" in raw_name.split("/", 1)[0]:
                raise ValueError(f"unsafe archive member path: {info.filename!r}")
            parts = PurePosixPath(raw_name).parts
            if any(part in ("..", "") for part in parts):
                raise ValueError(f"path traversal in archive member: {info.filename!r}")
            mode = (info.external_attr >> 16) & 0xFFFF
            if stat.S_ISLNK(mode):
                raise ValueError(f"symlink not allowed in portable archive: {info.filename!r}")
            dest = (staging_resolved / Path(*parts)).resolve()
            if dest != staging_resolved and staging_resolved not in dest.parents:
                raise ValueError(f"archive member escapes staging dir: {info.filename!r}")
        archive.extractall(staging_resolved)


def _cleanup_stale_staging(updates_dir: Path, keep: Path | None, log_path: Path | None = None) -> int:
    removed = 0
    if not updates_dir.is_dir():
        return 0
    try:
        current_exe = Path(sys.executable).resolve()
    except OSError:
        current_exe = None
    for path in updates_dir.glob("staging-*"):
        if not path.is_dir() or (keep is not None and path == keep):
            continue
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if current_exe is not None and (current_exe == resolved or resolved in current_exe.parents):
            continue
        shutil.rmtree(path, ignore_errors=True)
        if not path.exists():
            removed += 1
            if log_path is not None:
                _log(log_path, f"已清理旧的暂存目录 {path.name}")
    return removed


def cleanup_stale_staging_for_root(root: Path, *, data_dir: Path | None = None) -> int:
    """Reclaim leftover ``data/updates/staging-*`` directories after a portable upgrade relaunches."""
    base_data = Path(data_dir) if data_dir is not None else (Path(root) / DATA_DIRNAME)
    updates_dir = base_data / "updates"
    return _cleanup_stale_staging(updates_dir, keep=None, log_path=updates_dir / LOG_NAME)


def _phase_extract(args: argparse.Namespace, root: Path, log_path: Path) -> int:
    updates_dir = root / DATA_DIRNAME / "updates"
    updates_dir.mkdir(parents=True, exist_ok=True)
    staging = Path(args.staging) if args.staging else updates_dir / f"staging-{args.version or 'new'}"
    _cleanup_stale_staging(updates_dir, staging, log_path)
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True, exist_ok=True)
    _log(log_path, f"解压更新包 {Path(args.zip_path).name} -> {staging}")
    try:
        _safe_extract_zip(args.zip_path, staging)
    except Exception as exc:  # noqa: BLE001
        _log(log_path, f"更新包安全校验或解压失败，已中止: {exc}")
        shutil.rmtree(staging, ignore_errors=True)
        return 2

    tops = [path for path in staging.iterdir() if path.is_dir()]
    if len(tops) != 1:
        _log(log_path, f"更新包结构异常: {[path.name for path in staging.iterdir()]}")
        return 2
    staged_root = tops[0]
    staged_python = staged_root / "python" / "pythonw.exe"
    version_file = staged_root / "VERSION"
    if not staged_python.is_file() or not version_file.is_file():
        _log(log_path, "更新包缺少 python/pythonw.exe 或 VERSION，已中止")
        return 2
    staged_version = version_file.read_text(encoding="ascii", errors="replace").strip()
    if args.version and staged_version != args.version:
        _log(log_path, f"版本不一致（包内 {staged_version}，预期 {args.version}），已中止")
        return 2
    _log(log_path, f"更新包解压完成，版本 {staged_version}，准备替换文件")

    _stop_install_processes(root, log_path)

    child = [
        str(staged_python),
        str(Path(__file__).resolve()),
        "--phase",
        "copy",
        "--zip",
        str(args.zip_path),
        "--root",
        str(root),
        "--version",
        args.version,
        "--staging",
        str(staged_root),
        "--wait-pid",
        str(os.getpid()),
    ]
    if args.no_relaunch:
        child.append("--no-relaunch")
    subprocess.Popen(
        child,
        cwd=str(staged_root),
        close_fds=True,
        creationflags=getattr(subprocess, "DETACHED_PROCESS", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    )
    _log(log_path, "已交给新版本解释器执行文件替换")
    return 0


def _phase_copy(args: argparse.Namespace, root: Path, log_path: Path) -> int:
    staged_root = Path(args.staging or "")
    if not staged_root.is_dir():
        _log(log_path, f"暂存目录不存在: {staged_root}")
        return 2
    _wait_for_exit(int(getattr(args, "wait_pid", 0) or 0), log_path)
    failures = _copy_tree(staged_root, root, log_path)
    applied = ""
    try:
        applied = (root / "VERSION").read_text(encoding="ascii", errors="replace").strip()
    except OSError as exc:
        _log(log_path, f"读取 VERSION 失败: {exc}")
    _log(log_path, f"文件替换完成，失败 {len(failures)} 项，VERSION={applied or '?'}")
    if failures:
        _log(log_path, "更新未完全成功，请查看上面的失败项")
        return 1
    if args.zip_path:
        Path(args.zip_path).unlink(missing_ok=True)
    if not args.no_relaunch:
        _relaunch(root, log_path)
    _log(log_path, "=== 更新完成 ===")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Apply a verified Moltskin portable Windows update.")
    parser.add_argument("--phase", choices=("extract", "copy"), required=True)
    parser.add_argument("--zip", dest="zip_path", default="")
    parser.add_argument("--root", required=True)
    parser.add_argument("--version", default="")
    parser.add_argument("--staging", default="")
    parser.add_argument("--wait-pid", dest="wait_pid", type=int, default=0)
    parser.add_argument("--no-relaunch", action="store_true")
    args = parser.parse_args()

    root = Path(args.root).resolve()
    if not (root / "VERSION").is_file() or not (root / "moltskin").is_dir():
        print(f"not a Moltskin install root: {root}", file=sys.stderr)
        return 2
    log_path = root / DATA_DIRNAME / "updates" / LOG_NAME
    _log(log_path, f"=== phase={args.phase} 目标版本 {args.version or '?'} root={root} ===")
    if args.phase == "extract":
        return _phase_extract(args, root, log_path)
    return _phase_copy(args, root, log_path)


def spawn_apply(zip_path: Path, root: Path, version: str) -> Path:
    """Copy this module to the durable data dir and start the in-place upgrade.

    The helper copy must live under ``data`` because the application tree it
    replaces (everything next to ``data``) is overwritten while it runs.
    """
    root = Path(root)
    updates_dir = root / DATA_DIRNAME / "updates"
    updates_dir.mkdir(parents=True, exist_ok=True)
    helper = updates_dir / HELPER_NAME
    source = Path(__file__).resolve()
    try:
        same = helper.exists() and helper.resolve() == source
    except OSError:
        same = False
    if not same:
        shutil.copy2(source, helper)
    pythonw = root / "python" / "pythonw.exe"
    subprocess.Popen(
        [
            str(pythonw),
            str(helper),
            "--phase",
            "extract",
            "--zip",
            str(zip_path),
            "--root",
            str(root),
            "--version",
            version,
            "--staging",
            str(updates_dir / f"staging-{version or 'new'}"),
        ],
        cwd=str(root),
        close_fds=True,
        creationflags=getattr(subprocess, "DETACHED_PROCESS", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    )
    return helper


if __name__ == "__main__":
    sys.exit(main())
