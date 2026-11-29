"""Launch an isolated copy and collect a real Windows UI Automation postcondition."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Callable, Sequence


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _finish(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    system32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    try:
        subprocess.run(
            [str(system32 / "taskkill.exe"), "/PID", str(process.pid), "/T", "/F"],
            capture_output=True, timeout=8, creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass
    if process.poll() is None:
        process.kill()
    process.wait(timeout=5)


@contextmanager
def _private_directory():
    directory = TemporaryDirectory(prefix="elira-exe-smoke-")
    try:
        yield Path(directory.name)
    finally:
        for attempt in range(8):
            try:
                directory.cleanup()
                break
            except (PermissionError, NotADirectoryError):
                if attempt == 7:
                    raise
                time.sleep(0.2)


def _client_point(point: Sequence[int]) -> tuple[int, int]:
    if (not isinstance(point, (tuple, list)) or len(point) != 2
            or any(type(value) is not int or not 0 <= value <= 32767 for value in point)):
        raise ValueError("EXE click needs two nonnegative client-coordinate integers")
    return point[0], point[1]


def exe_smoke(
    executable: str | os.PathLike,
    action: str,
    visible: str,
    *,
    args: Sequence[str] = (),
    prepare: Callable[[Path], None] | None = None,
    timeout: float = 12,
    click: tuple[int, int] | None = None,
    setup_clicks: Sequence[tuple[int, int]] = (),
    foreground: bool = False,
) -> dict:
    """Activate a control and observe new visible text from the exact EXE."""
    if os.name != "nt":
        raise AssertionError("EXE GUI evidence requires a Windows interactive desktop")
    if (not isinstance(action, str) or not isinstance(visible, str)
            or not action.strip() or not visible.strip()
            or len(action) > 256 or len(visible) > 512
            or not action.isprintable() or not visible.isprintable()):
        raise ValueError("EXE evidence needs printable accessible control and expected visible text")
    if isinstance(args, (str, bytes)) or not all(isinstance(arg, str) for arg in args):
        raise ValueError("EXE args must be a sequence of strings")
    if not isinstance(timeout, (int, float)) or not 0 < timeout <= 30:
        raise ValueError("EXE evidence timeout must be between 0 and 30 seconds")
    if not isinstance(setup_clicks, (tuple, list)) or len(setup_clicks) > 8:
        raise ValueError("EXE evidence allows up to eight setup clicks")
    points = [_client_point(point) for point in setup_clicks]
    action_point = _client_point(click) if click is not None else None
    if type(foreground) is not bool or (foreground and action_point is None):
        raise ValueError("EXE foreground input requires an explicit client-coordinate action")
    candidate = Path(executable)
    if candidate.is_symlink():
        raise ValueError("EXE evidence requires a regular executable file")
    canonical = candidate.resolve(strict=True)
    if not canonical.is_file() or canonical.suffix.casefold() != ".exe":
        raise ValueError("EXE evidence requires a regular .exe file")
    digest = _sha256(canonical)
    with _private_directory() as private:
        workspace = private / "app"
        workspace.mkdir()
        if prepare is not None:
            prepare(workspace)
        copied = workspace / canonical.name
        with canonical.open("rb") as source, copied.open("xb") as target:
            shutil.copyfileobj(source, target, length=1024 * 1024)
        if _sha256(copied) != digest or _sha256(canonical) != digest:
            raise AssertionError("EXE changed while preparing its isolated copy")
        report = private / "uia-result.json"
        env = os.environ.copy()
        env.pop("ELIRA_TEST_EVENTS", None)
        process = subprocess.Popen(
            [str(copied), *args], cwd=workspace, env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            powershell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / (
                "System32/WindowsPowerShell/v1.0/powershell.exe"
            )
            env["ELIRA_EXE_UIA"] = json.dumps(
                {"exe": str(copied), "action": action.strip(), "visible": visible.strip(),
                 "timeout": timeout, "report": str(report), "click": action_point,
                 "setup_clicks": points, "foreground": foreground}, ensure_ascii=False,
            )
            result = subprocess.run(
                [str(powershell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
                 str(Path(__file__).with_name("_elira_exe_uia.ps1"))],
                env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE, timeout=timeout + 8, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if result.returncode != 0 or not report.is_file():
                error = result.stderr.decode("utf-8", "replace").strip()[-640:]
                raise AssertionError(f"EXE GUI action or visible result was not confirmed. {error}")
            observed = json.loads(report.read_text(encoding="utf-8"))
            pid = observed.get("pid") if isinstance(observed, dict) else None
            if type(pid) is not int or pid <= 0 or _sha256(copied) != digest or _sha256(canonical) != digest:
                raise AssertionError("Tested executable identity changed before its GUI proof was captured")
            return {"path": str(canonical), "sha256": digest, "pid": pid,
                    "action": action.strip(), "visible": visible.strip()}
        finally:
            _finish(process)
