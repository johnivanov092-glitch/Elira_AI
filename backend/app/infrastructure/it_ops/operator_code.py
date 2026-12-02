"""Does the Helpnet operator still run the backend code it started with, and its on-demand restart.

Owner 2026-12-01: a button in Helpnet instead of restarting the operator by hand or from Elira.bat.
The operator keeps the Python code it imported at start in memory, so a backend change in the shared
working tree reaches the PC chats only after a restart; the UI (frontend/dist) is read from disk on
every request and needs none. The operator cannot safely restart itself (stopping its scheduled task
ends its own process tree), so the button runs a separate scheduled task. That task calls the same
checked procedure as the manual restart (quiet check, settings and database copies, device list and
catalog check, rollback on failure) and writes its outcome to ``operator-restart.json`` in the
operator's data folder, which ``status`` reports.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

RESTART_TASK = "Helpnet-Elira-Pilot-Operator-Restart"
STATUS_FILE = "operator-restart.json"
# The code a running operator holds in memory; skills, the UI and data are read live.
CODE_DIRS = ("backend/app", "shared")
CODE_FILES = ("backend/.env.local",)
_ROOT = Path(__file__).resolve().parents[4]
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class RestartRefused(RuntimeError):
    """The restart was not requested; the message says why, for the operator."""


def _run(args: list[str], timeout: int = 15) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=timeout, creationflags=_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return None


# A file changed this close to a scan may be rewritten with the same size inside one tick of the
# Windows file clock; its size and mtime then prove nothing ("racy" entries, as git calls them).
_RACY_NS = 2_000_000_000


class CodeFingerprint:
    """Content hash of the backend code; a file is re-read only when its size or mtime changed,
    or when it was modified within _RACY_NS of the scan that cached it."""

    def __init__(self, root: Path = _ROOT) -> None:
        self.root = root
        self._seen: dict[str, tuple[int, int, str]] = {}
        self._scanned_ns = 0

    def files(self) -> list[Path]:
        found = [path for folder in CODE_DIRS for path in (self.root / folder).rglob("*.py")
                 if "__pycache__" not in path.parts]
        found += [self.root / name for name in CODE_FILES if (self.root / name).is_file()]
        return sorted(found)

    def __call__(self) -> str:
        digest = hashlib.sha256()
        seen: dict[str, tuple[int, int, str]] = {}
        settled_before = self._scanned_ns - _RACY_NS
        self._scanned_ns = time.time_ns()
        for path in self.files():
            name = path.relative_to(self.root).as_posix()
            try:
                stat = path.stat()
                cached = self._seen.get(name)
                if cached and cached[:2] == (stat.st_size, stat.st_mtime_ns) and stat.st_mtime_ns < settled_before:
                    content = cached[2]
                else:
                    content = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError:
                continue
            seen[name] = (stat.st_size, stat.st_mtime_ns, content)
            digest.update(f"{name}\0{content}\n".encode("utf-8"))
        self._seen = seen
        return digest.hexdigest()


def git_commit(root: Path = _ROOT) -> str | None:
    result = _run(["git", "-C", str(root), "rev-parse", "--short", "HEAD"])
    if not result or result.returncode != 0:
        return None
    return result.stdout.strip() or None


def uncommitted_code(root: Path = _ROOT) -> int | None:
    """Tracked backend files with uncommitted edits: a restart would load someone's unfinished work."""
    result = _run(["git", "-C", str(root), "status", "--porcelain", "--untracked-files=no", "--", *CODE_DIRS])
    if not result or result.returncode != 0:
        return None
    return sum(1 for line in result.stdout.splitlines() if line.strip())


def task_installed() -> bool:
    result = _run(["schtasks", "/Query", "/TN", RESTART_TASK])
    return bool(result and result.returncode == 0)


def run_task() -> None:
    result = _run(["schtasks", "/Run", "/TN", RESTART_TASK], timeout=30)
    if not result or result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()[:200] if result else "schtasks не запустился"
        raise RestartRefused(f"Не удалось запустить задачу перезапуска: {detail}")


def last_restart(data_dir: Path) -> dict[str, Any] | None:
    try:
        value = json.loads((data_dir / STATUS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(value, dict):
        return None
    keep = ("status", "reason", "operation", "requested_at", "started", "finished")
    return {key: value[key] for key in keep if key in value}


class OperatorCode:
    """Created once per operator process: what it loaded, compared with the working tree now."""

    def __init__(self, data_dir: Path, root: Path = _ROOT) -> None:
        self.data_dir = data_dir
        self.root = root
        self.fingerprint = CodeFingerprint(root)
        self.loaded = self.fingerprint()
        self.loaded_commit = git_commit(root)
        self.started_at = time.time()

    def status(self) -> dict[str, Any]:
        stale = self.fingerprint() != self.loaded
        return {
            "stale": stale,
            "loaded_commit": self.loaded_commit,
            "current_commit": git_commit(self.root),
            "uncommitted": uncommitted_code(self.root) if stale else 0,
            "started_at": self.started_at,
            "restart": {"task_installed": task_installed(), "last": last_restart(self.data_dir)},
        }

    def request_restart(self) -> dict[str, Any]:
        if self.fingerprint() == self.loaded:
            raise RestartRefused("Код бэкенда не менялся с запуска — перезапуск не нужен.")
        dirty = uncommitted_code(self.root)
        if dirty is None:
            raise RestartRefused("Не удалось проверить рабочую папку через git — перезапуск не запущен.")
        if dirty:
            raise RestartRefused(f"В рабочей папке есть незакоммиченные правки бэкенда ({dirty} файл.): "
                                 "перезапуск загрузил бы незаконченную работу. Сначала закоммитьте или отмените их.")
        if not task_installed():
            raise RestartRefused("Задача перезапуска не установлена: "
                                 "shared_backend.py --install-task (навык helpnet-private-switch).")
        requested = {"status": "requested", "requested_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
        self._write_status(requested)
        run_task()
        self._spawn(self._confirm_start, requested["requested_at"])
        return requested

    # schtasks /Run says «SUCCESS: Attempted to run» even when the task does not start (owner's button,
    # 2026-12-02 22:14: the request waited 3 minutes for nothing). The restart script marks the status
    # «running» first thing; without that mark the task is started once more, then the failure is
    # reported at once. If the task did start, it stops this process and the check dies with it.
    start_wait_s = 15.0

    def _spawn(self, target: Any, *args: Any) -> None:
        threading.Thread(target=target, args=args, name="helpnet-restart-confirm", daemon=True).start()

    def _write_status(self, value: dict[str, Any]) -> None:
        (self.data_dir / STATUS_FILE).write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")

    def _still_requested(self, requested_at: str) -> bool:
        last = last_restart(self.data_dir)
        return bool(last and last.get("status") == "requested" and last.get("requested_at") == requested_at)

    def _started_within(self, requested_at: str, seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if not self._still_requested(requested_at):
                return True
            time.sleep(min(0.5, max(0.01, seconds / 10)))
        return not self._still_requested(requested_at)

    def _confirm_start(self, requested_at: str) -> None:
        if self._started_within(requested_at, self.start_wait_s):
            return
        try:
            run_task()
        except RestartRefused:
            pass
        if self._started_within(requested_at, self.start_wait_s):
            return
        if self._still_requested(requested_at):
            self._write_status({"status": "failed", "reason": "restart task did not start",
                                "requested_at": requested_at, "finished": time.strftime("%Y-%m-%dT%H:%M:%S%z")})
