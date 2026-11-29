from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import textwrap
import threading
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from app.application.code_agent.command_progress import command_digest
from app.application.code_agent.tools._job_events import CommandEvents
from app.application.code_agent.tools._background_jobs import (
    RecoveredJobProcess,
    activate_job,
    discard_prepared_job,
    prepare_job,
    reconcile_job_records,
    update_job_runtime_metadata,
    write_terminal_result,
)
from app.application.code_agent.tools._sandbox import _truncate_middle
from app.application.code_agent.tools._test_process_exit import TestExitObserver
from app.application.code_agent.tools._test_receipt import (
    TEST_EXIT_FIELDS, include_test_receipt, job_test_fields, may_run_tests, read_test_progress, runner_env,
)
from app.application.code_agent.tools._shell import (
    _CURRENT_RUN_ID,
    _KILLED_RUN_IDS,
    _LIVE_SHELL_LOCK,
    _SHELL_STDERR_LIMIT,
    _SHELL_STDOUT_LIMIT,
    _kill_proc_tree,
    _new_process_group_kwargs,
    _register_shell_proc,
    _unregister_shell_proc,
    run_was_stopped,
)


# Canonical subprocess-output decoder (Windows console mojibake fix) lives in one
# place now; kept as _decode_console here for the existing call sites and tests.
from app.infrastructure.encoding import decode_console as _decode_console
from app.core.data_files import data_subdir
from app.core.redaction import redact_text


# Interpreters whose inline-script form (`python -c "<script>"`, `node -e …`)
# must bypass the shell. A MULTI-LINE script handed to `cmd.exe /c` on Windows is
# truncated at the first newline — the interpreter then runs an empty/garbled body
# (exit 0, no output), so the model sees nothing back and re-issues the same call
# until the loop-guard trips. Running argv directly (shell=False) delivers the
# whole script to the interpreter as ONE intact argument. Applied on every OS so
# behaviour is identical on Windows and Linux (on POSIX /bin/sh already coped, but
# uniformity beats a platform branch). Only EXACT `[interp, flag, script]` forms
# divert; pipes/redirects/`&&`/`dir` parse to more tokens and stay on the shell path.
_INLINE_SCRIPT_INTERPRETERS = frozenset(
    {"python", "python3", "py", "node", "nodejs", "deno", "ruby", "perl", "php"}
)


def _agent_child_env(overrides: dict[str, str | None] | None = None) -> dict[str, str]:
    """Full environment of Elira's current OS token for spawned tools.

    Product authorization is owned exclusively by the Workflow permission mode.
    The runtime does not silently remove credentials or Windows/toolchain state
    after the UI has authorized execution. Internal package checks may explicitly
    override interpreter search paths without mutating the backend environment.
    """
    environment = dict(os.environ)
    from app.core.config import ROOT_DIR, DATA_DIR
    environment["ELIRA_BACKEND_ROOT"] = str(ROOT_DIR / "backend")
    environment["ELIRA_SHARED_ROOT"] = str(ROOT_DIR / "shared")
    environment["ELIRA_PARENT_RUN_ID"] = str(_CURRENT_RUN_ID.get() or "")
    environment.setdefault("ELIRA_SKILLS_ROOT", str(DATA_DIR / "skills"))
    # A Python child writing to a pipe or a log file uses the ANSI code page
    # (cp1251), which the console decoder then misreads as OEM cp866: the model
    # got "╟руЁєчър" instead of "Загрузка" in its own job logs. UTF-8 unless the
    # environment explicitly says otherwise.
    environment.setdefault("PYTHONUTF8", "1")
    environment.setdefault("PYTHONIOENCODING", "utf-8")
    for key, value in (overrides or {}).items():
        if value is None:
            environment.pop(key, None)
        else:
            environment[key] = value
    from app.application.agent_kernel.runtime_context import current_runtime_context

    context = current_runtime_context()
    device = str(context.get("helpnet_device") or "")
    if device:
        data_dir = str(context.get("helpnet_data_dir") or "")
        shared_skills = str(context.get("helpnet_shared_skills") or "")
        if not data_dir.strip() or not shared_skills.strip():
            raise ValueError("Incomplete Helpnet child context")
        # Route a shared skill's own state to this PC without changing the
        # backend environment or the shared implementation/credential context.
        # This is context routing under the same OS token, not a sandbox.
        environment.update({
            "ELIRA_DATA_DIR": str(Path(data_dir).resolve()),
            "ELIRA_HELPNET_DEVICE": device,
            "ELIRA_SHARED_SKILLS_ROOT": str(Path(shared_skills).resolve()),
            "ELIRA_AGENT_RUNS_DIR": str(Path(data_dir).resolve() / "agent-runs"),
        })
    return environment
_INLINE_SCRIPT_FLAGS = frozenset({"-c", "-e", "--eval"})
_WINDOWS_CREATE_BREAKAWAY_FROM_JOB = 0x01000000


def _job_process_group_kwargs(*, allow_breakaway: bool = True) -> dict[str, Any]:
    """Detach a durable worker from the backend console/process job.

    It still owns a new process group, so ``run_server(stop)``/Workflow Stop can
    terminate its full tree. ``CREATE_BREAKAWAY_FROM_JOB`` lets the worker
    survive hosts that place uvicorn in a kill-on-close Windows Job Object; some
    locked-down hosts reject breakaway, in which case the caller retries with
    the same windowless process group inside the host job.
    """
    kwargs = _new_process_group_kwargs()
    if os.name != "nt":
        return kwargs
    flags = int(kwargs.get("creationflags") or 0)
    if allow_breakaway:
        flags |= _WINDOWS_CREATE_BREAKAWAY_FROM_JOB
    return {"creationflags": flags}


def _inline_script_argv(command: str) -> list[str] | None:
    """Return argv to run *command* WITHOUT a shell if it is a multi-line
    inline-script call (e.g. ``python -c "<script>"``); else None (keep the shell).

    Narrow by design: triggers ONLY on a newline-containing command that
    ``shlex``-parses to exactly ``[interpreter, flag, script]`` with a known
    interpreter and inline-script flag. Single-line commands are left alone (they
    already work), and anything with shell metacharacters yields extra tokens
    (``len != 3``) so pipes, redirects and ``dir`` keep flowing through the shell.
    """
    if "\n" not in command:
        return None
    try:
        argv = shlex.split(command, posix=True)
    except ValueError:
        return None
    # A trailing `2>&1` is a habit, not a need: stdout and stderr are both
    # returned. Keeping it sent the script back through cmd.exe, which cut it at
    # the first newline (golden 20261007: nine empty exit-0 runs in a row).
    if len(argv) == 4 and argv[3] == "2>&1":
        argv = argv[:3]
    if len(argv) != 3:
        return None
    interp = os.path.basename(argv[0]).lower()
    if interp.endswith(".exe"):
        interp = interp[:-4]
    if interp in _INLINE_SCRIPT_INTERPRETERS and argv[1] in _INLINE_SCRIPT_FLAGS:
        return argv
    return None


# Habits from bash that cmd.exe does not have, and what to write instead. Runs
# 7d9e1a7a, a14fefa0, cdd5f892 (Oct 2026): 20 of 59 failed tool calls in IT tasks
# were bash syntax handed to cmd.exe; `;`, head/tail and `set X=v &&` had no hint.
_UNIX_TOOL_HINTS = {
    "head": "run_bash сам сокращает длинный вывод — убери | head",
    "tail": "run_bash сам сокращает длинный вывод — убери | tail",
    "grep": 'вместо grep — findstr /i /c:"текст" или инструмент grep',
    "cat": "вместо cat — type",
    "ls": "вместо ls — dir /b",
    "rm": "вместо rm — del для файла, rmdir /s /q для папки",
    "cp": "вместо cp — copy /y",
    "mv": "вместо mv — move /y",
    "touch": "вместо touch — type nul > файл",
    "which": "вместо which — where",
    "export": 'вместо export — set "ИМЯ=значение"',
    "sleep": "вместо sleep N — ping -n N+1 127.0.0.1 >nul",
    "pwd": "вместо pwd — cd без аргументов",
}
_UNIX_TOOL_AT_COMMAND_START = re.compile(
    r"(?:^|[|&(])\s*(" + "|".join(_UNIX_TOOL_HINTS) + r")(?=\s|$)", re.IGNORECASE)
_SEMICOLON_AS_SEPARATOR = re.compile(r";\s+\S")
_UNQUOTED_SET_BEFORE_AND = re.compile(r"(?:^|[&(])\s*set\s+(?!/)\w+=[^&|\"]*\s&&", re.IGNORECASE)


def _cmd_syntax_hint(command: str) -> str:
    """Advisory only: likely cmd syntax errors, never rewrite or block a command."""
    if re.match(r'^\s*(?:"[^"\n]*[/\\])?(?:powershell|pwsh|bash|wsl|ssh)(?:\.exe)?(?:"|\s)',
                command, re.IGNORECASE):
        return ""
    notes = []
    if re.search(r"\bfindstr\b", command, re.IGNORECASE) and "\\|" in command:
        notes.append('findstr не поддерживает \\|; передай шаблоны отдельно через /c:"a" /c:"b"')
    if re.search(r"\bcurl(?:\.exe)?\b", command, re.IGNORECASE) and "%{" in command:
        notes.append("проверь проценты в curl -w; внутри .bat знак % записывается как %%")
    if "/dev/null" in command:
        notes.append("вместо /dev/null используй NUL")
    # Program code and JSON inside double quotes are data: `;` and tool names there
    # belong to the quoted program, so the checks below look only outside quotes.
    outside_quotes = re.sub(r'"[^"\n]*"', '""', command)
    if _SEMICOLON_AS_SEPARATOR.search(outside_quotes):
        notes.append("; не разделяет команды — соединяй через & (всегда) или && (после успеха)")
    for match in _UNIX_TOOL_AT_COMMAND_START.finditer(outside_quotes):
        tool = match.group(1).lower()
        note = _UNIX_TOOL_HINTS[tool]
        # A machine with GNU tools on PATH really has `head`: no advice then.
        if note not in notes and shutil.which(tool) is None:
            notes.append(note)
    if _UNQUOTED_SET_BEFORE_AND.search(outside_quotes):
        notes.append('в значение переменной перед && попал пробел — пиши set "ИМЯ=значение" && команда')
    # Skip quoted program code/JSON: apostrophes inside a double-quoted argument
    # are data, rather than shell quoting. Multiline interpreter argv is skipped
    # by the caller because it never goes through cmd.
    if any(match.group("single") for match in re.finditer(r'''"[^"\n]*"|(?P<single>'[^'\n]+')''', command)):
        notes.append("одинарные кавычки не группируют аргументы, используй двойные")
    return ("Это cmd.exe: " + "; ".join(notes) +
            ". Сложный скрипт: powershell.exe -NoProfile -Command \"...\".") if notes else ""


def _run_in_terminal(project_root: Path, command: str, terminal: str) -> dict[str, Any]:
    """John 2026-10-12: Elira works in the Console panel's shell tabs (full control).

    Same tool, approval and Stop as any command; Stop sends Ctrl+C to the tab and
    the user's shell stays. An empty command reads the tab's screen.
    """
    from app.application.terminal.sessions import manager

    try:
        session = None if terminal == "new" else manager.get(terminal)
        if session is None and terminal in ("active", "new"):
            session = manager.create("powershell", project_root, title="Elira")
    except Exception as exc:  # no pseudo-console here, or the tab limit
        return {"ok": False, "error": "terminal_unavailable", "text": f"ERROR: терминал недоступен: {exc}"}
    if session is None:
        tabs = ", ".join(f"{item['id']} ({item['title']})" for item in manager.list()) or "нет"
        return {"ok": False, "error": "terminal_not_found",
                "text": f"Вкладки терминала {terminal} нет; открыты: {tabs}."}
    header = f"[терминал «{session.title}» {session.id}]"
    run_id = _CURRENT_RUN_ID.get()
    before = session.recent(2500, unseen_only=True) if command else ""
    result = None
    if run_id:
        result = session.observe_command(command, run_id, lambda: run_was_stopped(run_id),
                                         _SHELL_REVIEW_SECONDS)
    if not command and result is None:
        return {"ok": True, "text": f"{header} экран:\n{session.read(80)}", "terminal": session.id}
    if result is None:
        result = session.run(command, should_stop=lambda: run_was_stopped(run_id))
    if result.get("status") == "running":
        return include_test_receipt({**result, "terminal": session.id, "exit_code": None,
                "text": f"{header} Команда выполняется. Проверь вывод и причину задержки. "
                        f'Прочитай эту вкладку: run_bash(command="", terminal="{session.id}").'
                        + "\n" + result["text"]}, {"test_progress": result["test_progress"]} if result.get("test_progress") else {})
    command = result.get("command", command)
    session.mark_seen()
    output = _truncate_middle(str(result.get("text") or "").rstrip(), _SHELL_STDOUT_LIMIT)
    exit_code = result.get("exit_code")
    if result.get("error") == "cancelled":
        text = f"{header} $ {command}\nПрервано пользователем (Стоп): в терминал отправлен Ctrl+C.\n{output}"
    elif result.get("error") in ("terminal_busy", "terminal_closed", "terminal_not_ready"):
        text = f"{header} {output}"
    else:
        text = f"{header} $ {command}\nexit={'—' if exit_code is None else exit_code}\n{output}"
    if before:
        text = f"{header} до этой команды пользователь выполнил во вкладке:\n{before}\n\n{text}"
    return include_test_receipt({
        "ok": bool(result.get("ok")),
        "error": result.get("error") or (None if result.get("ok") else "nonzero_exit"),
        "text": text.rstrip(),
        "exit_code": exit_code,
        "terminal": session.id,
        **({"status": result["status"]} if "status" in result else {}),
        "completed_shell": bool(run_id and exit_code is not None),
        "command": redact_text(command),
        "command_sha256": command_digest(command),
        "cwd": session.cwd,
    }, {k: result[k] for k in (*TEST_EXIT_FIELDS, "test_progress") if k in result})


_SHELL_REVIEW_SECONDS = 30.0


def tool_run_bash(
    project_root: Path, *, command: str, timeout: int = 60,
    env_overrides: dict[str, str | None] | None = None, terminal: str = "",
) -> dict[str, Any]:
    del timeout  # compatibility input; Workflow Stop owns termination
    cleaned_command = (command or "").strip()
    if str(terminal or "").strip():
        return _run_in_terminal(project_root, cleaned_command, str(terminal).strip())
    if not cleaned_command:
        return {"text": "ERROR: command is empty", "ok": False}
    run_id = _CURRENT_RUN_ID.get()
    # Multi-line inline scripts (python -c "<…>", node -e …) are mangled by
    # cmd.exe /c, so run them via argv with no shell; everything else keeps the
    # shell path. Both forms use the same observation and cancellation rules.
    _argv = _inline_script_argv(cleaned_command)
    if run_id:
        # Agent commands may yield a turn. Standalone synchronous callers retain
        # the final-result contract and do not create agent-owned jobs.
        return _tool_run_server_impl(
            project_root, command=cleaned_command, kind="job", _argv=_argv,
            _display_command=cleaned_command, _foreground_shell=True,
            _env_overrides=env_overrides,
        )
    environment = _agent_child_env(env_overrides)
    if not may_run_tests(cleaned_command, project_root):
        return _synchronous_shell(project_root, cleaned_command, _argv, environment)
    with tempfile.TemporaryDirectory(prefix="elira-shell-") as directory:
        events = Path(directory) / "tests.jsonl"
        observer = TestExitObserver(events)
        try:
            observer.start()
            return _synchronous_shell(project_root, cleaned_command, _argv,
                                      runner_env(environment, events), observer)
        finally:
            observer.close()


def _synchronous_shell(project_root: Path, cleaned_command: str, _argv: list[str] | None,
                       environment: dict[str, str], observer: TestExitObserver | None = None) -> dict[str, Any]:
    run_id = _CURRENT_RUN_ID.get()
    try:
        # Popen (not subprocess.run) so the live process is registered and can
        # be killed mid-flight by the Stop button.
        proc = subprocess.Popen(
            _argv if _argv is not None else cleaned_command,
            shell=_argv is None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            # Capture BYTES (not text=True): Windows console apps emit the OEM
            # codepage, and text=True would decode with the wrong ANSI default
            # (mojibake). Decoded via _decode_console below.
            cwd=str(project_root.resolve()),
            # Inherit the complete environment available to Elira's current
            # Windows token. Workflow permission is the authorization boundary.
            env=environment,
            # Close stdin: a shell tool must never block on input. Interactive
            # prompts (ssh host-key/password, apt, etc.) get EOF and fail fast.
            stdin=subprocess.DEVNULL,
            # Own process group so Stop can kill the whole tree, not just
            # the cmd.exe wrapper (which would orphan the real child on Windows).
            **_new_process_group_kwargs(),
        )
    except Exception as exc:
        return {"ok": False, "error": "process_start_failed", "text": f"ERROR: {exc}"}

    _register_shell_proc(run_id, proc)
    cancelled = False
    # Drain stdout/stderr in background threads so a chatty command can't fill
    # the OS pipe buffer and deadlock (child blocks on write → never exits →
    # poll() never completes). The main loop then only watches poll(),
    # which keeps the process killable mid-flight by the Stop button.
    out_buf: list[bytes] = []
    err_buf: list[bytes] = []

    def _drain(stream, sink: list[bytes]) -> None:
        try:
            for chunk in iter(lambda: stream.read(8192), b""):
                if not chunk:
                    break
                sink.append(chunk)
        except Exception:
            pass

    t_out = threading.Thread(target=_drain, args=(proc.stdout, out_buf), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, err_buf), daemon=True)
    t_out.start()
    t_err.start()
    try:
        # Poll so a Stop press (which proc.kill()s us from another thread) is
        # observed within ~0.1s.
        while True:
            if proc.poll() is not None:
                break
            time.sleep(0.1)
    except Exception as exc:
        try:
            _kill_proc_tree(proc)
        except Exception:
            pass
        return {"ok": False, "error": "process_wait_failed", "text": f"ERROR: {exc}"}
    finally:
        # Let the readers finish flushing whatever the process wrote/buffered.
        t_out.join(timeout=5)
        t_err.join(timeout=5)
        try:
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()
        except Exception:
            pass
        _unregister_shell_proc(run_id, proc)
        # Stop is detected via the explicit kill registry (taskkill on Windows
        # yields a *positive* exit code, so the returncode alone can't tell a
        # Stop from a normal failure). Fall back to a negative code for the
        # POSIX direct-kill case where no run_id was bound.
        if run_id:
            with _LIVE_SHELL_LOCK:
                if run_id in _KILLED_RUN_IDS:
                    _KILLED_RUN_IDS.discard(run_id)
                    cancelled = True
        if not cancelled and proc.returncode is not None and proc.returncode < 0:
            cancelled = True

    out, err = _decode_console(b"".join(out_buf)), _decode_console(b"".join(err_buf))

    if cancelled:
        return {
            "ok": False,
            "error": "cancelled",
            "text": f"$ {cleaned_command}\nПрервано пользователем (Стоп).",
        }

    if observer is None:
        return _shell_result(project_root, cleaned_command, proc.returncode, out, err, run_id)
    outcome = observer.finish(proc.returncode)
    progress = read_test_progress(observer.events)
    if progress:
        outcome["test_progress"] = progress
    code = outcome.get("exit_code", proc.returncode)
    if code is None:
        result = {"ok": False, "exit_code": None, "error": "test_exit_unconfirmed",
                  "text": f"$ {cleaned_command}\n{out}\n{err}".rstrip()}
    else:
        result = _shell_result(project_root, cleaned_command, code, out, err, run_id)
    return include_test_receipt(result, outcome)


def _shell_result(project_root: Path, cleaned_command: str, exit_code: int,
                  stdout: str, stderr: str, run_id: str | None) -> dict[str, Any]:
    parts = [f"$ {cleaned_command}", f"exit={exit_code}"]
    if stdout:
        parts.append(f"STDOUT:\n{_truncate_middle(stdout.rstrip(), _SHELL_STDOUT_LIMIT)}")
    if stderr:
        parts.append(f"STDERR:\n{_truncate_middle(stderr.rstrip(), _SHELL_STDERR_LIMIT)}")
    # exit_code is the shell command's explicit completion contract. Commands
    # such as grep/findstr that use non-zero as a domain result should be handled
    # by their dedicated tools or explicitly normalized by the command itself.
    ok = exit_code == 0
    if not ok and os.name == "nt" and _inline_script_argv(cleaned_command) is None:
        syntax_hint = _cmd_syntax_hint(cleaned_command)
        if syntax_hint:
            parts.append(syntax_hint)
    from app.application.code_agent.skill_result import read_skill_sources, read_skill_job
    from app.application.code_agent.legacy_sources import format_source
    skill_job = read_skill_job(stdout, project_root, run_id) if ok else {}
    if skill_job:
        recover_background_jobs()
    sources, receipt_error = read_skill_sources(stdout, project_root) if ok else ([], '')
    if receipt_error:
        parts.append(receipt_error)
    if sources:
        parts.append("Источники навыка: проверена целостность квитанции; сетевое чтение и извлечение выполнены навыком.")
        parts.extend(format_source(source) for source in sources)
    return {
        **({'sources': sources} if sources else {}),
        **skill_job,
        "ok": ok,
        "error": None if ok else "nonzero_exit",
        "text": "\n".join(parts),
        "exit_code": exit_code,
        "command": redact_text(cleaned_command),
        "command_sha256": command_digest(cleaned_command),
        "cwd": str(project_root.resolve()),
        "output_sha256": hashlib.sha256(json.dumps(
            {"stdout": stdout, "stderr": stderr}, ensure_ascii=False,
            sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")).hexdigest(),
    }


# ─── run_server: background process launcher ────────────────────────────────
# run_server starts a managed process and returns immediately. The process is
# tracked in a module-level registry keyed by pid (tagged with the OWNING run_id)
# so it can be listed and stopped explicitly. Servers survive across turns and
# after a natural model answer. They stop only through run_server(action='stop')
# or an explicit Workflow Stop, which kills every process owned by that run.
# They are not in _LIVE_SHELL_PROCS; their own registry handles lifecycle.
# Output stays in runtime data, namespaced by the resolved project path. Starting
# a process must not mutate a sealed release or a read-only project checkout.
# Existing handles/journal records retain their original log_path for reads.

_SERVER_STARTUP_GRACE = 1.5  # seconds to let the process crash-or-bind before reporting
_SERVER_URL_WAIT = 6.0       # extra seconds to wait for a dev server to PRINT its URL
_SERVER_LOG_TAIL_CHARS = 4000

# A dev server prints the URL it ACTUALLY bound — which differs from the requested
# port when it was taken (Vite auto-increments 5173→5174). Parsing the real URL is
# what lets the loopback verifier reach the agent's OWN server instead of guessing
# ports (or hitting a different app already on the requested port).
_SERVER_URL_RE = re.compile(
    r"https?://(localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\]|[\w.-]+):(\d{2,5})", re.IGNORECASE
)
_LOOPBACK_URL_HOSTS = frozenset({"localhost", "127.0.0.1", "0.0.0.0", "[::1]"})


def _parse_server_url(log_text: str) -> tuple[str, int] | None:
    """Extract the (canonical loopback URL, port) a dev server printed. Prefers a
    loopback 'Local:' URL over a LAN 'Network:' one, and the LAST match (so a Vite
    auto-increment to 5174 wins over the initial 5173 attempt). 0.0.0.0 is normalised
    to localhost for verification."""
    loopback: tuple[str, int] | None = None
    other: tuple[str, int] | None = None
    for m in _SERVER_URL_RE.finditer(log_text or ""):
        host, port = m.group(1).lower(), int(m.group(2))
        if host in _LOOPBACK_URL_HOSTS:
            loopback = (f"http://localhost:{port}", port)   # last loopback wins
        elif other is None:
            other = (f"http://{host}:{port}", port)
    return loopback or other


_WEB_DEV_MARKERS = (
    "vite", "next", "nuxt", "npm run dev", "yarn dev", "pnpm dev", "npm start",
    "webpack", "ng serve", "astro", "remix", "serve", "http-server", "live-server",
    "uvicorn", "flask run", "runserver", "gunicorn", "rails s", "php -s",
)


def _expects_web_url(command: str, port: int | None) -> bool:
    """Whether a run_server start is likely to bind an HTTP URL worth waiting for."""
    if port:
        return True
    low = (command or "").lower()
    return any(m in low for m in _WEB_DEV_MARKERS)


def _await_server_url(log_path: Path, deadline: float) -> tuple[str, int] | None:
    """Poll the server log for its bound URL until `deadline` (monotonic seconds)."""
    while True:
        found = _parse_server_url(_read_log_tail(log_path))
        if found:
            return found
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.3)


class _ServerHandle:
    __slots__ = (
        "pid", "command", "proc", "log_path", "port", "url", "started_at",
        "run_id", "kind", "job_id", "job_record", "status", "exit_code",
        "finished_at", "recovered",
        "cwd", "command_sha256", "log_fingerprint",
    )

    def __init__(self, pid: int, command: str, proc: Any,
                 log_path: Path, port: int | None, url: str | None = None,
                 run_id: str | None = None, kind: str = "server",
                 job_record: dict[str, Any] | None = None,
                 started_at: float | None = None,
                 recovered: bool = False, cwd: str = "",
                 command_sha256: str | None = None) -> None:
        self.pid = pid
        self.command = command
        self.proc = proc
        self.log_path = log_path
        self.port = port
        self.url = url
        self.started_at = float(started_at or time.time())
        # The run that started this server owns it, so explicit Workflow Stop can
        # terminate the correct process tree without affecting unrelated servers.
        self.run_id = run_id
        self.kind = "job" if kind == "job" else "server"
        self.job_record = dict(job_record) if job_record else None
        self.job_id = str((job_record or {}).get("job_id") or "") or None
        self.status = str((job_record or {}).get("status") or "running")
        self.exit_code = (job_record or {}).get("exit_code")
        self.finished_at = (job_record or {}).get("finished_at")
        self.recovered = bool(recovered)
        self.cwd = str((job_record or {}).get("cwd") or cwd)
        self.command_sha256 = str(
            (job_record or {}).get("command_sha256") or command_sha256 or command_digest(command)
        )
        self.log_fingerprint: tuple[int, int, str] | None = None


_LIVE_SERVERS: dict[int, _ServerHandle] = {}
_SERVERS_LOCK = threading.Lock()
_COMPLETED_JOB_RETENTION_SECONDS = 7 * 24 * 60 * 60
_COMPLETED_JOB_RETAIN_LIMIT = 32
_REMOTE_PID_CAPTURE_WAIT_SECONDS = 1.5
_REMOTE_PID_LOG_PREFIX_BYTES = 64_000


def _read_remote_pid_output(log_path: Path) -> str:
    """Read the stable log prefix where the managed wrapper emits its PID."""
    try:
        with log_path.open("rb") as handle:
            return _decode_console(handle.read(_REMOTE_PID_LOG_PREFIX_BYTES))
    except OSError:
        return ""


def _remote_cleanup_metadata(handle: _ServerHandle) -> dict[str, Any] | None:
    metadata = (handle.job_record or {}).get("runtime_metadata")
    if not isinstance(metadata, dict):
        return None
    cleanup = metadata.get("remote_cleanup")
    return cleanup if isinstance(cleanup, dict) else None


def _capture_remote_pid(handle: _ServerHandle) -> int | None:
    cleanup = _remote_cleanup_metadata(handle)
    if cleanup is None:
        return None
    try:
        remote_pid = int(cleanup.get("remote_pid") or 0)
    except (TypeError, ValueError):
        remote_pid = 0
    existing_remote_pid = remote_pid
    try:
        started_ticks = int(cleanup.get("remote_process_started_ticks") or 0)
    except (TypeError, ValueError):
        started_ticks = 0
    if remote_pid > 0 and started_ticks > 0:
        return remote_pid
    marker = str(cleanup.get("remote_pid_marker") or "")
    if not marker or not handle.log_path:
        return remote_pid or None
    match = re.search(
        re.escape(marker) + r"(?P<pid>\d+)(?::(?P<started_ticks>\d+))?",
        _read_remote_pid_output(handle.log_path),
    )
    if match is None:
        return remote_pid or None
    remote_pid = int(match.group("pid"))
    matched_started_ticks = match.group("started_ticks")
    if (
        remote_pid == existing_remote_pid
        and matched_started_ticks is None
    ):
        return remote_pid
    metadata = dict((handle.job_record or {}).get("runtime_metadata") or {})
    captured_cleanup = {**cleanup, "remote_pid": remote_pid}
    if matched_started_ticks is not None:
        captured_cleanup["remote_process_started_ticks"] = int(
            matched_started_ticks
        )
    metadata["remote_cleanup"] = captured_cleanup
    stored = update_job_runtime_metadata(str(handle.job_id or ""), metadata)
    if stored is not None:
        handle.job_record = stored
    return remote_pid


def _remote_job_fields(handle: _ServerHandle) -> dict[str, Any]:
    cleanup = _remote_cleanup_metadata(handle)
    if cleanup is None:
        return {}
    remote_pid = _capture_remote_pid(handle)
    cleanup = _remote_cleanup_metadata(handle) or cleanup
    fields = {
        "remote_pid": remote_pid,
        "remote_pid_pending": remote_pid is None and handle.status == "running",
        "remote_cleanup_supported": (
            cleanup.get("kind") == "ssh_windows_process_tree"
        ),
        "remote_process_identity_captured": bool(
            cleanup.get("remote_process_started_ticks")
        ),
        "remote_cleanup_ready": bool(
            remote_pid and cleanup.get("remote_process_started_ticks")
        ),
    }
    if cleanup.get("remote_cleanup_status"):
        fields["remote_cleanup_status"] = cleanup["remote_cleanup_status"]
    return fields


def _apply_job_record(handle: _ServerHandle, record: dict[str, Any]) -> str:
    handle.job_record = record
    handle.status = str(record.get("status") or "failed")
    handle.exit_code = record.get("exit_code")
    handle.finished_at = record.get("finished_at")
    return handle.status


_MAX_LOG_WAIT_SECONDS = 600.0


def _log_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return -1


def _wait_for_process(handle: _ServerHandle, wait_seconds: Any) -> float:
    """run_server(logs, wait_seconds): block until a job finishes, a server exits or
    prints new output, or the time is up — the model no longer polls with sleep
    commands (`timeout /t` even fails without a console). Returns seconds waited."""
    try:
        limit = min(max(float(wait_seconds or 0), 0.0), _MAX_LOG_WAIT_SECONDS)
    except (TypeError, ValueError):
        limit = 0.0
    if not limit:
        return 0.0
    started = time.monotonic()

    def output_size() -> int:
        size = _log_size(handle.log_path)
        if _is_shell_job(handle):
            size += _log_size(handle.log_path.with_suffix(".stderr"))
        return size

    if _CURRENT_RUN_ID.get() or _is_shell_job(handle):
        limit = min(limit, _SHELL_REVIEW_SECONDS)
    initial_size = output_size()
    while time.monotonic() - started < limit:
        if handle.kind == "job":
            if _refresh_job_handle(handle) != "running":
                break
        elif handle.proc.poll() is not None:
            break
        if output_size() != initial_size:
            break
        time.sleep(min(1.0, max(0.0, limit - (time.monotonic() - started))))
    return time.monotonic() - started


def _refresh_job_handle(handle: _ServerHandle) -> str:
    if handle.kind != "job":
        return "running" if handle.proc.poll() is None else "failed"
    if handle.job_id:
        records, _summary = reconcile_job_records()
        record = next(
            (item for item in records if item.get("job_id") == handle.job_id),
            None,
        )
        if record is not None:
            status = _apply_job_record(handle, record)
            _capture_remote_pid(handle)
            return status
    returncode = handle.proc.poll()
    handle.exit_code = returncode
    handle.status = "running" if returncode is None else (
        "completed" if returncode == 0 else "failed"
    )
    if returncode is not None and handle.finished_at is None:
        handle.finished_at = time.time()
    _capture_remote_pid(handle)
    return handle.status


def _command_events(handle: _ServerHandle) -> CommandEvents:
    result_path = (handle.job_record or {}).get("result_path")
    return CommandEvents(handle.job_id or f"{handle.pid}:{handle.started_at!r}",
                         Path(result_path) if result_path else None,
                         handle.log_path.with_suffix(".stderr") if _is_shell_job(handle) else None)


def _with_events(result: dict, handle: _ServerHandle, observation: dict | None = None) -> dict:
    observation = observation or _command_events(handle).snapshot()
    reason = observation.get("wake_reason")
    event = observation.get("wake_event", {})
    if reason == "test_started":
        note = f"Начался тест {event.get('name')} (PID {event.get('pid')})."
    elif reason == "test_error":
        note = f"Ошибка тела теста (PID {event.get('pid')}): {event.get('message')}"
    elif reason == "stderr_output":
        note = f"Новый вывод в stderr: {event.get('bytes_added')} Б."
    elif reason == "process_exited":
        note = f"Завершился дочерний {event.get('name')} (PID {event.get('pid')}, код {event.get('exit_code')})."
    elif reason == "resync":
        note = "Позиция в журнале недоступна. Возвращены текущие наблюдения и новый курсор."
    elif reason == "timeout":
        note = "За время ожидания новых событий не наблюдалось."
    elif reason == "command_finished":
        note = "Команда завершена."
    else:
        note = ""
    if result.get("status") == "running":
        note += (f" Следующее событие: run_server(action='logs', pid={handle.pid}, "
                 f"after_event='{observation['event_cursor']}', wait_seconds=30).")
    record = handle.job_record or {}
    expected = record.get("expected_artifacts")
    if expected:
        receipt = record.get("artifact_receipt")
        if not isinstance(receipt, dict) or receipt.get("attempt_id") != handle.job_id:
            receipt = {"attempt_id": handle.job_id, "expected_artifacts": expected,
                       "status": "pending" if handle.status == "running" else "unavailable"}
        result["artifact_receipt"] = receipt
        note += "\nНаблюдение файлов до и после команды: " + json.dumps(receipt, ensure_ascii=False)
    return {**result, **observation, "text": "\n".join(filter(None, (note.strip(), result.get("text"))))}


def recover_background_jobs() -> dict[str, Any]:
    """Rebuild in-memory handles from the machine-local durable job journal."""
    records, summary = reconcile_job_records(wait_for_starting_s=5.0)
    recovered = 0
    with _SERVERS_LOCK:
        # A historical terminal record may share a reused PID with a newer live
        # worker. PID-addressed controls must always resolve to the live identity;
        # among terminal collisions retain the newest audit record.
        ordered = sorted(
            records,
            key=lambda item: (
                item.get("status") == "running",
                float(item.get("started_at") or 0),
            ),
            reverse=True,
        )
        for record in ordered:
            pid = int(record.get("pid") or 0)
            if pid <= 0:
                continue
            existing = _LIVE_SERVERS.get(pid)
            if existing is not None:
                if existing.kind == "job" and existing.job_id == record.get("job_id"):
                    existing.job_record = record
                    existing.status = str(record.get("status") or "failed")
                    existing.exit_code = record.get("exit_code")
                    existing.finished_at = record.get("finished_at")
                continue
            _LIVE_SERVERS[pid] = _ServerHandle(
                pid=pid,
                command=str(record.get("command") or ""),
                proc=RecoveredJobProcess(record),
                log_path=Path(str(record.get("log_path") or "")),
                port=None,
                run_id=str(record.get("run_id") or "") or None,
                kind="job",
                job_record=record,
                started_at=float(record.get("started_at") or time.time()),
                recovered=True,
            )
            recovered += 1
    return {"ok": True, "recovered": recovered, **summary}


def tracked_background_processes(run_id: str | None = None) -> list[dict[str, Any]]:
    """Structured observability view used by the API and Workflow UI."""
    _reap_dead_servers()
    with _SERVERS_LOCK:
        handles = list(_LIVE_SERVERS.values())
    processes: list[dict[str, Any]] = []
    for handle in handles:
        if run_id is not None and handle.run_id != run_id:
            continue
        if handle.kind == "job":
            status = handle.status
            exit_code = handle.exit_code
        else:
            exit_code = handle.proc.poll()
            status = "running" if exit_code is None else "failed"
        processes.append(
            {
                "pid": handle.pid,
                "job_id": handle.job_id,
                "kind": handle.kind,
                "status": status,
                "exit_code": exit_code,
                "port": handle.port,
                "url": handle.url,
                "command": handle.command,
                "run_id": handle.run_id,
                "log_path": str(handle.log_path),
                "age_s": max(0, int(time.time() - handle.started_at)),
                "recovered": handle.recovered,
                **_remote_job_fields(handle),
            }
        )
    return sorted(processes, key=lambda item: int(item["age_s"]), reverse=True)


def _reap_dead_servers() -> None:
    """Drop exited servers; retain a bounded tail of completed job results."""
    with _SERVERS_LOCK:
        snapshot = list(_LIVE_SERVERS.values())
    job_handles = [handle for handle in snapshot if handle.kind == "job" and handle.job_id]
    if job_handles:
        records, _summary = reconcile_job_records()
        records_by_id = {str(record.get("job_id") or ""): record for record in records}
        for handle in job_handles:
            record = records_by_id.get(str(handle.job_id))
            if record is not None:
                _apply_job_record(handle, record)
    with _SERVERS_LOCK:
        now = time.time()
        dead = {
            pid for pid, h in _LIVE_SERVERS.items()
            if (h.proc.poll() is not None or h.status != "running") and (
                h.kind == "server"
                or now - float(h.finished_at or h.started_at)
                > _COMPLETED_JOB_RETENTION_SECONDS
            )
        }
        retained_jobs = sorted(
            (
                (pid, h) for pid, h in _LIVE_SERVERS.items()
                if pid not in dead and h.kind == "job" and h.status != "running"
            ),
            key=lambda item: float(item[1].finished_at or item[1].started_at),
            reverse=True,
        )
        dead.update(pid for pid, _ in retained_jobs[_COMPLETED_JOB_RETAIN_LIMIT:])
        for pid in dead:
            _LIVE_SERVERS.pop(pid, None)


def active_server_ports() -> set[int]:
    """Ports of dev servers this agent started and that are still alive."""
    _reap_dead_servers()
    with _SERVERS_LOCK:
        return {int(h.port) for h in _LIVE_SERVERS.values() if h.port}


# ─── R2 Server Lifecycle: runtime owns what it started ──────────────────────

def _port_listening(port: int, timeout: float = 0.5, host: str = "127.0.0.1") -> bool:
    import socket
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def run_owned_servers(run_id: str) -> list[dict[str, Any]]:
    """Alive background processes owned by this run, for reporting and Stop."""
    if not run_id:
        return []
    _reap_dead_servers()
    with _SERVERS_LOCK:
        handles = [h for h in _LIVE_SERVERS.values() if h.run_id == run_id]
    return [{
                "pid": h.pid, "port": h.port, "url": h.url,
                "command": h.command, "kind": h.kind,
            }
            for h in handles
            if (h.kind == "job" and h.status == "running")
            or (h.kind == "server" and h.proc.poll() is None)]


def _mark_job_cancelled(handle: _ServerHandle) -> None:
    if handle.kind != "job" or not handle.job_record:
        return
    payload = write_terminal_result(
        handle.job_record,
        status="cancelled",
        exit_code=None,
        error="cancelled by Workflow Stop or run_server(stop)",
    )
    handle.status = "cancelled"
    handle.exit_code = None
    handle.finished_at = payload["finished_at"]
    handle.job_record.update(payload)


def _persist_remote_cleanup_result(
    handle: _ServerHandle,
    result: dict[str, Any],
) -> None:
    cleanup = _remote_cleanup_metadata(handle)
    if cleanup is None or not handle.job_id:
        return
    metadata = dict((handle.job_record or {}).get("runtime_metadata") or {})
    updated_cleanup = {
        **cleanup,
        "remote_cleanup_status": str(
            result.get("remote_cleanup_status") or "failed"
        ),
        "remote_cleanup_updated_at": time.time(),
    }
    try:
        remote_pid = int(result.get("remote_pid") or 0)
    except (TypeError, ValueError):
        remote_pid = 0
    if remote_pid > 0:
        updated_cleanup["remote_pid"] = remote_pid
    metadata["remote_cleanup"] = updated_cleanup
    try:
        stored = update_job_runtime_metadata(str(handle.job_id), metadata)
    except Exception:
        # Cancellation must not depend on journal availability. The remote
        # cleanup result is still returned to the caller for this attempt.
        return
    if stored is not None:
        handle.job_record = stored


def _stop_remote_job_process(handle: _ServerHandle) -> dict[str, Any]:
    metadata = (
        (handle.job_record or {}).get("runtime_metadata")
        if handle.kind == "job"
        else None
    )
    cleanup = (
        metadata.get("remote_cleanup")
        if isinstance(metadata, dict)
        else None
    )
    if not isinstance(cleanup, dict):
        return {"required": False, "ok": True}
    if cleanup.get("kind") != "ssh_windows_process_tree":
        return {
            "required": True,
            "ok": False,
            "remote_cleanup_status": "unsupported",
            "text": "unsupported remote cleanup kind",
        }
    if cleanup.get("remote_cleanup_status") in {"stopped", "already_stopped"}:
        return {
            "required": True,
            "ok": True,
            "remote_pid": cleanup.get("remote_pid"),
            "remote_cleanup_status": cleanup["remote_cleanup_status"],
            "text": "remote process-tree cleanup was already verified",
        }
    host = str(cleanup.get("host") or "").strip()
    try:
        remote_pid = int(cleanup.get("remote_pid") or 0)
    except (TypeError, ValueError):
        remote_pid = 0
    try:
        remote_started_ticks = int(
            cleanup.get("remote_process_started_ticks") or 0
        )
    except (TypeError, ValueError):
        remote_started_ticks = 0
    if not host or remote_pid <= 0:
        result = {
            "required": True,
            "ok": False,
            "remote_pid": remote_pid or None,
            "remote_cleanup_status": "missing_remote_pid",
            "text": "remote cleanup metadata has no captured PID",
        }
        _persist_remote_cleanup_result(handle, result)
        return result
    if remote_started_ticks <= 0:
        result = {
            "required": True,
            "ok": False,
            "remote_pid": remote_pid,
            "remote_cleanup_status": "missing_remote_identity",
            "text": (
                "remote cleanup metadata has no process-start identity; "
                "refusing to stop a potentially reused PID"
            ),
        }
        _persist_remote_cleanup_result(handle, result)
        return result
    try:
        from app.application.skill_services.ssh import (
            stop_remote_windows_process_tree,
        )

        result = stop_remote_windows_process_tree(
            host=host,
            remote_pid=remote_pid,
            remote_started_ticks=remote_started_ticks or None,
        )
    except Exception as exc:
        result = {
            "required": True,
            "ok": False,
            "remote_pid": remote_pid,
            "remote_cleanup_status": "error",
            "text": f"remote cleanup crashed: {exc}",
        }
        _persist_remote_cleanup_result(handle, result)
        return result
    merged = {"required": True, **result}
    _persist_remote_cleanup_result(handle, merged)
    return merged


def stop_run_servers(run_id: str) -> list[dict[str, Any]]:
    """Stop every live process owned by ``run_id``; retain cancelled job audit."""
    if not run_id:
        return []
    recover_background_jobs()
    with _SERVERS_LOCK:
        owned = [(pid, h) for pid, h in _LIVE_SERVERS.items() if h.run_id == run_id]
    stopped: list[dict[str, Any]] = []
    for pid, h in owned:
        was_alive = False
        remote_cleanup = {"required": False, "ok": True}
        try:
            was_alive = h.proc.poll() is None
            if was_alive:
                if h.kind == "job":
                    _refresh_job_handle(h)
                    remote_cleanup = _stop_remote_job_process(h)
                _kill_proc_tree(h.proc)
                try:
                    h.proc.wait(timeout=5)
                except Exception:
                    pass
        except Exception:
            pass
        if h.proc.poll() is None:
            # The kill FAILED — keep the handle: an unkillable process must stay
            # tracked (list/stop_all), not silently leak.
            continue
        if was_alive:
            item = {
                "pid": pid,
                "port": h.port,
                "url": h.url,
                "command": h.command,
            }
            if remote_cleanup.get("required"):
                item.update({
                    "remote_pid": remote_cleanup.get("remote_pid"),
                    "remote_cleanup_status": remote_cleanup.get(
                        "remote_cleanup_status"
                    ),
                })
            stopped.append(item)
        if h.kind == "job" and was_alive:
            _mark_job_cancelled(h)
        else:
            with _SERVERS_LOCK:
                _LIVE_SERVERS.pop(pid, None)
    return stopped


def _is_shell_job(handle: _ServerHandle) -> bool:
    return handle.kind == "job" and bool(
        ((handle.job_record or {}).get("runtime_metadata") or {}).get("foreground_shell")
    )


def _shell_job_result(handle: _ServerHandle, original_command: str | None = None,
                      *, activity: dict | None = None) -> dict[str, Any] | None:
    status = _refresh_job_handle(handle)
    if status == "cancelled":
        return {"ok": False, "error": "cancelled", "text": "Прервано пользователем (Стоп)."}
    fields = job_test_fields(handle.job_record, activity=activity)
    if status == "failed" and handle.exit_code is None and "test_exit_code" in fields:
        return include_test_receipt({"ok": False, "status": status, "exit_code": None,
                                     "error": "test_exit_unconfirmed",
                                     "text": "Задание завершилось без подтверждённого результата теста."}, fields)
    if status not in {"completed", "failed"} or handle.exit_code is None:
        return None
    stdout = _decode_console(handle.log_path.read_bytes())
    stderr = _decode_console(handle.log_path.with_suffix(".stderr").read_bytes())
    result = _shell_result(Path(handle.cwd), original_command or handle.command, handle.exit_code, stdout, stderr, handle.run_id)
    result["completed_shell"] = True
    return include_test_receipt(result, fields)


def _read_log_tail(log_path: Path, limit: int = _SERVER_LOG_TAIL_CHARS) -> str:
    try:
        # The server child writes RAW bytes to the log fd (OEM codepage on
        # Windows) — decode like every other console output, not as fixed UTF-8.
        with log_path.open("rb") as stream:
            # Bound I/O even when repeatedly observing a very noisy process.
            size = stream.seek(0, os.SEEK_END)
            if size > limit * 8:
                stream.seek(0)
                head = _decode_console(stream.read(limit * 4))
                stream.seek(-limit * 4, os.SEEK_END)
                data = head + "\n…\n" + _decode_console(stream.read(limit * 4))
            else:
                stream.seek(0)
                data = _decode_console(stream.read())
    except Exception:
        return ""
    return _truncate_middle(data.rstrip(), limit)


# ─── GUI auto-verification after run_server ─────────────────────────────────
# When the agent starts a GUI (a web dev-server *or* a native desktop window),
# it is blind to what actually rendered: a process that didn't crash can still
# have launched a broken/blank window. So right after a successful `start` we
# capture ONE screenshot and feed it back into the run, closing the perception
# loop the model otherwise lacks (this is the gap that made it "fix one error,
# create another" during GUI bring-up — it could not see the result of an edit).
#
#   * port set  → web app: screenshot http://localhost:<port> via Playwright
#                 (reuses skills.runtime.screenshot_url).
#   * no port   → native window: full-screen grab via Pillow.ImageGrab.
#
# Delivery is "screenshot + vision, with fallback": the PNG is described by the
# configured vision model (:8004) and that text goes back to the agent so it can
# read what it built. If vision is unreachable, we degrade
# gracefully to the screenshot path + process status — never an exception, since
# this is best-effort instrumentation, not a gate.

_GUI_VERIFY_SETTLE = 1.0  # extra seconds for a window/page to paint before the shot


def _process_window_rect(pid: int) -> tuple[int, int, int, int] | None:
    """Screen rectangle of the started process's own foreground window, or None.

    Only the window of this process (or its children: `cmd /c app.exe`) that is
    currently in the foreground counts; a background process (bot, worker,
    watcher) has none. Capturing anything else would send the user's other
    windows (messengers, documents) to the vision model and the run journal.
    """
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        pids = {int(pid)}
        try:
            import psutil  # optional: resolve `cmd /c app.exe` children

            pids |= {child.pid for child in psutil.Process(int(pid)).children(recursive=True)}
        except Exception:
            pass
        user32 = ctypes.windll.user32
        window = user32.GetForegroundWindow()
        if not window or not user32.IsWindowVisible(window) or user32.IsIconic(window):
            return None
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(window, ctypes.byref(owner))
        if owner.value not in pids:
            return None
        rect = wintypes.RECT()
        if not user32.GetWindowRect(window, ctypes.byref(rect)):
            return None
        if rect.right - rect.left < 8 or rect.bottom - rect.top < 8:
            return None
        return rect.left, rect.top, rect.right, rect.bottom
    except Exception:
        return None


def _native_screenshot(bbox: tuple[int, int, int, int]) -> dict[str, Any]:
    """Grab one window's rectangle to a PNG in the shared generated-files dir.

    Mirrors the dict shape of skills.runtime.screenshot_url (ok/path/filename)
    so the caller treats web and native captures uniformly. Best-effort: returns
    {"ok": False, "error": ...} instead of raising when Pillow is missing or the
    grab fails (e.g. headless / no display). Never the whole desktop."""
    try:
        from PIL import ImageGrab
    except Exception as exc:  # pragma: no cover - optional dependency
        return {"ok": False, "error": f"native screenshot needs Pillow: {exc}"}
    try:
        from app.application.skills.runtime import OUTPUT_DIR
    except Exception as exc:  # pragma: no cover - import guard
        return {"ok": False, "error": f"output dir unavailable: {exc}"}

    fname = f"gui_native_{int(time.time())}.png"
    path = OUTPUT_DIR / fname
    try:
        img = ImageGrab.grab(bbox=bbox, all_screens=True)
        img.save(str(path))
    except Exception as exc:
        return {"ok": False, "error": f"native grab failed: {exc}"}
    return {
        "ok": True,
        "path": str(path),
        "filename": fname,
        "download_url": f"/api/skills/download/{fname}",
        "view_url": f"/api/skills/view/{fname}",
    }


def _auto_verify_gui(handle: "_ServerHandle") -> str:
    """Capture + (optionally) describe the GUI a just-started server renders.

    Returns a human-readable block to append to the run_server result, or "" if
    capture is impossible. Never raises — GUI verification is best-effort and
    must not turn a healthy `start` into an error."""
    # Let the window/page paint a little past the bare crash-grace already spent.
    try:
        time.sleep(_GUI_VERIFY_SETTLE)
    except Exception:
        pass

    if handle.port:
        return "Web UI: use the web-research skill to check the HTTP response and page behavior.\n"
    else:
        bbox = _process_window_rect(handle.pid)
        if bbox is None:
            # No window of this process in the foreground (background bot,
            # worker, or a dev server that did not print its URL in time).
            # The rest of the desktop belongs to the user and is not captured.
            return (
                "🖼 GUI verification: no foreground window of this process and no web port — "
                "screen not captured. For a web UI pass port=…; for a desktop window use "
                f"run_server(action='logs', pid={handle.pid}) or an explicit screenshot."
            )
        shot = _native_screenshot(bbox)
        kind = "native window"

    if not shot.get("ok"):
        return (
            f"🖼 GUI verification: could not capture {kind} "
            f"({shot.get('error') or 'unknown error'}). Process is running — "
            f"use run_server(action='logs', pid={handle.pid}) to inspect output."
        )

    shot_path = str(shot.get("path") or "")
    title = shot.get("title")
    header = f"🖼 GUI verification ({kind}): screenshot saved at {shot_path}"
    if title:
        header += f"\n  page title: {title}"

    # Vision channel with graceful fallback. Read the PNG bytes and describe via
    # the same :8004 path the vision skill uses; if unavailable, return the path +
    # status so the agent can still retry later with the vision skill.
    try:
        from app.application.skill_services.vision import describe_image
    except Exception:
        describe_image = None  # type: ignore[assignment]

    if describe_image is not None:
        try:
            contents = Path(shot_path).read_bytes()
        except Exception:
            contents = b""
        description = describe_image(Path(shot_path).name, contents) if (describe_image and contents) else None
        if description:
            return (
                f"{header}\n  vision sees:\n"
                f"{textwrap.indent(description.strip(), '    ')}"
            )
        return (
            f"{header}\n  (vision returned no description — service "
            f"unreachable or empty. Try the vision skill on {shot_path} to retry.)"
        )

    return (
        f"{header}\n  (vision support could not be loaded; call "
        f"the vision skill on {shot_path} to retry.)"
    )


def stop_all_servers() -> int:
    """Kill every tracked background server. Returns the count actually stopped.
    Intended for process/app shutdown, not the per-run Stop button. A handle whose
    kill FAILED stays in the registry — an unkillable process must remain tracked
    (list/stop), never silently leak (the old code
    cleared the registry unconditionally, reporting 'Stopped' for a live process)."""
    with _SERVERS_LOCK:
        handles = list(_LIVE_SERVERS.items())
    killed = 0
    for pid, h in handles:
        was_alive = False
        try:
            was_alive = h.proc.poll() is None
            if was_alive:
                if h.kind == "job":
                    _refresh_job_handle(h)
                    _stop_remote_job_process(h)
                _kill_proc_tree(h.proc)
                try:
                    h.proc.wait(timeout=5)
                except Exception:
                    pass
        except Exception:
            pass
        if h.proc.poll() is None:
            continue   # kill failed → keep it tracked
        if was_alive:
            killed += 1
        if h.kind == "job" and was_alive:
            _mark_job_cancelled(h)
        else:
            with _SERVERS_LOCK:
                _LIVE_SERVERS.pop(pid, None)
    return killed


def _process_observation(
    handle: _ServerHandle, *, action: str, status: str, exit_code: int | None,
) -> dict[str, Any]:
    """Machine-readable execution facts, excluding PID/time from output identity."""
    fields: dict[str, Any] = {
        "action": action,
        "kind": handle.kind,
        "status": status,
        "exit_code": exit_code,
        "command": handle.command,
        "command_sha256": handle.command_sha256,
        "cwd": handle.cwd,
        "attempt_id": handle.job_id or f"{handle.pid}:{handle.started_at!r}",
    }
    if status not in {"completed", "failed"}:
        return fields
    # A complete log, not its formatted tail, identifies the observed outcome.
    # Cache by stat so polling an already-completed large job does not rehash it.
    try:
        stat = handle.log_path.stat()
        signature = (stat.st_size, stat.st_mtime_ns)
        cached = handle.log_fingerprint
        if cached is None or cached[:2] != signature:
            digest = hashlib.sha256()
            with handle.log_path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
            after = handle.log_path.stat()
            if (after.st_size, after.st_mtime_ns) != signature:
                return fields  # The writer is still flushing; do not seal a partial log.
            cached = (*signature, digest.hexdigest())
            handle.log_fingerprint = cached
        fields["output_sha256"] = cached[2]
    except OSError:
        pass  # Missing evidence is not an identical empty result.
    return fields


def _server_verdict(text: str, handle: "_ServerHandle | None", action: str) -> dict[str, Any]:
    """Promote a tracked local URL only after TCP accepts a connection."""
    if handle is None or not handle.port:
        return {"text": text, "ok": True}
    url = handle.url or f"http://localhost:{handle.port}"
    host = urlsplit(url).hostname
    local = host in {"localhost", "127.0.0.1", "::1"}
    listening = _port_listening(handle.port, host=host) if local else None
    endpoint = {"pid": handle.pid, "tcp_listening": listening, "http_verified": False}
    if not listening:
        reason = "TCP-соединение пока не принято" if listening is False else "TCP для этого адреса не проверялся"
        return {"text": f"{text}\n  Кандидат URL: {url}. {reason}.",
                "ok": True, "candidate_url": url, **endpoint}
    return {
        "text": f"{text}\n  TCP: {url} принимает соединения. HTTP и состояние приложения ещё не проверены.",
        "ok": True, "verifier": True, "action": action,
        "server_started": True, "actual_port": handle.port, "actual_url": url,
        "evidence": f"Tracked process PID {handle.pid}; TCP accepted a connection at {url}.",
        **endpoint,
    }


def _tool_run_server_impl(
    project_root: Path,
    *,
    action: str = "start",
    command: str = "",
    port: int | None = None,
    pid: int | None = None,
    kind: str = "server",
    wait_seconds: float = 0,
    after_event: str | None = None,
    expected_artifacts: list[str] | None = None,
    _argv: list[str] | None = None,
    _display_command: str | None = None,
    _runtime_metadata: dict[str, Any] | None = None,
    _foreground_shell: bool = False,
    _env_overrides: dict[str, str | None] | None = None,
) -> dict[str, Any]:
    """Manage background servers and finite jobs through one process runtime.

    action:
        start  — launch `command` in the background, return immediately (pid + log).
        list   — show every running server this agent started (pid, port, command).
        logs   — tail the captured output of the server with the given `pid`.
        stop   — terminate the server with the given `pid`.
        stop_all — terminate live tracked processes; retain terminal job audit.
    """
    act = (action or "start").strip().lower()
    process_kind = (kind or "server").strip().lower()
    if process_kind not in {"server", "job"}:
        return {"text": "ERROR: kind must be 'server' or 'job'.", "ok": False}
    artifact_paths: list[str] = []
    if expected_artifacts is not None:
        if act != "start" or process_kind != "job":
            return {"text": "ERROR: expected_artifacts requires action='start' and kind='job'.", "ok": False}
        if not isinstance(expected_artifacts, list) or any(
            not isinstance(path, str) or not path.strip() or "\x00" in path for path in expected_artifacts
        ):
            return {"text": "ERROR: expected_artifacts must be an array of exact file paths.", "ok": False}
        artifact_paths = list(dict.fromkeys(os.path.abspath(project_root / path) for path in expected_artifacts))
    # A cursor reader can observe a server that exited between this call and
    # the previous one. Jobs have their normal durable retention/recovery.
    tracked = None
    if act == "logs" and after_event is not None and pid is not None:
        with _SERVERS_LOCK:
            tracked = _LIVE_SERVERS.get(int(pid))
    _reap_dead_servers()

    if act == "list":
        with _SERVERS_LOCK:
            handles = list(_LIVE_SERVERS.values())
        if not handles:
            return {"text": "No background processes are tracked.", "ok": True, "processes": []}
        lines = ["Tracked background processes:"]
        processes: list[dict[str, Any]] = []
        canonical = None
        for h in sorted(handles, key=lambda x: x.started_at):
            age = int(time.time() - h.started_at)
            if h.kind == "job":
                status = h.status
                returncode = h.exit_code
            else:
                returncode = h.proc.poll()
                status = "running" if returncode is None else "failed"
            port_s = f" port={h.port}" if h.port else ""
            exit_s = "" if returncode is None else f" exit={returncode}"
            lines.append(
                f"  pid={h.pid} kind={h.kind} status={status}{exit_s}{port_s} "
                f"age={age}s — {h.command}"
            )
            processes.append(
                {
                    "pid": h.pid,
                    "job_id": h.job_id,
                    "kind": h.kind,
                    "status": status,
                    "exit_code": returncode,
                    "port": h.port,
                    "url": h.url,
                    "command": h.command,
                    "run_id": h.run_id,
                    "log_path": str(h.log_path),
                    "recovered": h.recovered,
                    **_remote_job_fields(h),
                }
            )
            if h.kind == "server" and h.port and returncode is None:
                canonical = h
        result = _server_verdict("\n".join(lines), canonical, "list")
        result["processes"] = processes
        return result

    if act == "stop_all":
        n = stop_all_servers()
        return {
            "ok": True,
            "text": (
                f"Stopped/cancelled {n} running background process(es); "
                "terminal job records remain available for audit."
            )
        }

    if act == "logs":
        if pid is None:
            return {"text": "ERROR: action 'logs' requires a pid.", "ok": False}
        with _SERVERS_LOCK:
            h = _LIVE_SERVERS.get(int(pid)) or tracked
        if h is None:
            return {"text": f"ERROR: no tracked server with pid={pid}.", "ok": False}
        events = _command_events(h)
        if after_event is None:
            waited = _wait_for_process(h, wait_seconds)
            observation = events.snapshot()
        else:
            # Process status is reconciled below. The worker returns only after
            # writing its result; recovered handles read that same journal.
            def finished() -> bool:
                return h.status != "running" or h.proc.poll() is not None

            waited, observation = events.wait(after_event, wait_seconds, finished)
        tail = _read_log_tail(h.log_path)
        if h.kind == "job":
            status = _refresh_job_handle(h)
            running = status == "running"
            exit_code = h.exit_code
        else:
            running = h.proc.poll() is None
            exit_code = h.proc.returncode
            status = "running" if running else ("completed" if exit_code == 0 else "failed")
        if _is_shell_job(h):
            stderr_tail = _read_log_tail(h.log_path.with_suffix(".stderr"))
            if stderr_tail:
                tail += "\nSTDERR:\n" + stderr_tail
        body = tail or "(no output captured yet)"
        # A log tail may reveal the URL a still-running server bound (e.g. Vite's
        # "Local:" line) — adopt it so the verifier reaches the right port.
        if running and not h.url:
            parsed = _parse_server_url(tail)
            if parsed:
                h.url, h.port = parsed
        text = (
            f"{h.kind} pid={pid} [{status}]"
            + ("" if running else f" exit={exit_code}")
            + (f" (ожидание {waited:.0f} с)" if waited else "")
            + f"\n$ {h.command}\n\n{body}"
        )
        if h.kind == "server":
            return _with_events({
                **_server_verdict(text, h if (running and h.port) else None, "logs"),
                **_process_observation(h, action="logs", status=status, exit_code=exit_code),
            }, h, observation)
        remote_fields = _remote_job_fields(h)
        if remote_fields:
            feedback: dict[str, Any] = {
                "action": "logs",
                "kind": "job",
                "pid": h.pid,
                "status": status,
                "terminal": status in {"completed", "failed", "cancelled"},
                **remote_fields,
            }
            if running:
                feedback["next_actions"] = [
                    {
                        "when": "monitor",
                        "tool": "run_server",
                        "arguments": {
                            "action": "logs",
                            "kind": "job",
                            "pid": h.pid,
                        },
                    },
                    {
                        "when": "cancel",
                        "tool": "run_server",
                        "arguments": {
                            "action": "stop",
                            "kind": "job",
                            "pid": h.pid,
                        },
                    },
                ]
            text += (
                "\n\nSTRUCTURED_TOOL_RESULT:\n"
                + json.dumps(feedback, ensure_ascii=False, indent=2)
            )
        result = {
            "text": text,
            "ok": status in {"running", "completed"},
            "action": "logs",
            "kind": "job",
            "pid": h.pid,
            "job_id": h.job_id,
            "status": status,
            "exit_code": exit_code,
            "log_path": str(h.log_path),
            "recovered": h.recovered,
            **remote_fields,
            **_process_observation(h, action="logs", status=status, exit_code=exit_code),
        }
        if _is_shell_job(h) and not running:
            shell_result = _shell_job_result(h, activity=observation.get("tree_activity", {}))
            if shell_result:
                return _with_events({**result, **shell_result}, h, observation)
        fields = job_test_fields(h.job_record, activity=observation.get("tree_activity", {}))
        return _with_events(include_test_receipt(result, fields), h, observation)

    if act == "stop":
        if pid is None:
            return {"text": "ERROR: action 'stop' requires a pid.", "ok": False}
        with _SERVERS_LOCK:
            h = _LIVE_SERVERS.get(int(pid))
        if h is None:
            return {"text": f"ERROR: no tracked server with pid={pid}.", "ok": False}
        # The handle leaves the registry only AFTER the process is confirmed dead —
        # otherwise a failed taskkill reported "Stopped" while the process lived on,
        # untracked and unstoppable (John's P1a review; same rule as stop_run_servers).
        if h.kind == "job" and _refresh_job_handle(h) != "running":
            cleanup = _remote_cleanup_metadata(h)
            cleanup_status = str(
                (cleanup or {}).get("remote_cleanup_status") or ""
            )
            remote_cleanup = {"required": False, "ok": True}
            if (
                cleanup is not None
                and h.status in {"failed", "cancelled"}
                and cleanup_status not in {"stopped", "already_stopped"}
            ):
                remote_cleanup = _stop_remote_job_process(h)
            text = f"job pid={pid} already {h.status}; no local process to stop."
            if remote_cleanup.get("required"):
                text += f"\n{remote_cleanup.get('text') or ''}"
            result = {
                "text": text,
                "ok": (
                    h.status in {"completed", "cancelled"}
                    and bool(remote_cleanup.get("ok"))
                ),
                "action": "stop",
                "kind": "job",
                "pid": h.pid,
                "job_id": h.job_id,
                "status": h.status,
                "exit_code": h.exit_code,
                "log_path": str(h.log_path),
                "recovered": h.recovered,
                **_remote_job_fields(h),
            }
            if remote_cleanup.get("required"):
                result.update({
                    "remote_pid": remote_cleanup.get("remote_pid"),
                    "remote_cleanup_status": remote_cleanup.get(
                        "remote_cleanup_status"
                    ),
                    "remote_cleanup_supported": True,
                })
            return result
        remote_cleanup = _stop_remote_job_process(h)
        if remote_cleanup.get("required") and not remote_cleanup.get("ok"):
            return {
                "text": (
                    f"ERROR: remote cleanup failed for job pid={pid}: "
                    f"{remote_cleanup.get('text') or 'unknown error'}. "
                    "The managed SSH job remains running and tracked."
                ),
                "ok": False,
                "action": "stop",
                "kind": "job",
                "pid": h.pid,
                "job_id": h.job_id,
                "status": "running",
                "remote_pid": remote_cleanup.get("remote_pid"),
                "remote_cleanup_status": remote_cleanup.get(
                    "remote_cleanup_status"
                ),
                "remote_cleanup_supported": True,
                "recovered": h.recovered,
            }
        was_alive = h.proc.poll() is None
        try:
            if was_alive:
                _kill_proc_tree(h.proc)
                try:
                    h.proc.wait(timeout=5)
                except Exception:
                    pass
        except Exception as exc:
            if h.proc.poll() is None:
                return {"text": f"ERROR stopping pid={pid}: {exc} — процесс ЖИВ и остаётся "
                                f"в списке (run_server list).", "ok": False}
        if h.proc.poll() is None:
            return {"text": f"ERROR: не удалось остановить pid={pid} — процесс ЖИВ и "
                            f"остаётся в списке (run_server list). Попробуй ещё раз или "
                            f"останови вручную.", "ok": False}
        if h.kind == "job":
            _refresh_job_handle(h)
            if was_alive and h.exit_code is None:
                _mark_job_cancelled(h)
            remote_text = (
                f"\n{remote_cleanup.get('text')}"
                if remote_cleanup.get("required")
                and remote_cleanup.get("text")
                else ""
            )
            result = {
                "text": (
                    f"Stopped job pid={pid} [{h.status}] — {h.command}"
                    f"{remote_text}"
                ),
                "ok": True,
                "action": "stop",
                "kind": "job",
                "pid": h.pid,
                "job_id": h.job_id,
                "status": h.status,
                "exit_code": h.exit_code,
                "log_path": str(h.log_path),
                "recovered": h.recovered,
            }
            if remote_cleanup.get("required"):
                result.update({
                    "remote_pid": remote_cleanup.get("remote_pid"),
                    "remote_cleanup_status": remote_cleanup.get(
                        "remote_cleanup_status"
                    ),
                    "remote_cleanup_supported": True,
                })
            return result
        with _SERVERS_LOCK:
            _LIVE_SERVERS.pop(int(pid), None)
        return {"ok": True, "text": f"Stopped {h.kind} pid={pid} — {h.command}"}

    if act != "start":
        return {
            "text": f"ERROR: unknown action '{action}'. Use start|list|logs|stop|stop_all.",
            "ok": False,
        }

    command_argv: list[str] | None = None
    if _argv is not None:
        if process_kind != "job":
            return {
                "text": "ERROR: argv launch is supported only for kind='job'.",
                "ok": False,
            }
        if (
            not isinstance(_argv, list)
            or not _argv
            or not all(
                isinstance(item, str) and "\x00" not in item
                for item in _argv
            )
            or not _argv[0]
        ):
            return {
                "text": "ERROR: _argv must be a non-empty string array.",
                "ok": False,
            }
        command_argv = list(_argv)
        if _display_command is not None and not isinstance(_display_command, str):
            return {
                "text": "ERROR: _display_command must be a string.",
                "ok": False,
            }
        cleaned_command = str(_display_command or shlex.join(command_argv)).strip()
    else:
        cleaned_command = (command or "").strip()
    if not cleaned_command:
        return {"text": "ERROR: action 'start' requires a command.", "ok": False}
    display_command = redact_text(cleaned_command)
    try:
        project_key = hashlib.sha256(
            os.path.normcase(str(project_root.resolve())).encode("utf-8")
        ).hexdigest()
        log_dir = data_subdir("background_jobs") / "logs" / project_key
        log_dir.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        return {"text": f"ERROR: cannot create server log dir: {exc}", "ok": False}
    log_prefix = "job" if process_kind == "job" else "server"
    log_path = log_dir / f"{log_prefix}-{uuid.uuid4().hex}.log"
    started_at = time.time()
    run_id = _CURRENT_RUN_ID.get()

    # R2 attribution: if the REQUESTED port is already taken by another process
    # BEFORE our start, our child cannot be the one bound there — the requested-port
    # fallback below must not adopt it, or liveness/verification would bless a
    # FOREIGN app on that port (review #2/#7/#19).
    _pre_bound = _port_listening(int(port)) if (process_kind == "server" and port) else False

    prepared_job: dict[str, Any] | None = None
    stderr_fh = None
    try:
        if process_kind == "job":
            prepared_job = prepare_job(
                display_command if command_argv is not None else cleaned_command,
                project_root,
                log_path=log_path,
                run_id=run_id,
                started_at=started_at,
                command_argv=command_argv,
                runtime_metadata={"foreground_shell": True} if _foreground_shell else _runtime_metadata,
                expected_artifacts=artifact_paths,
            )
        # Binary: the server child writes its raw bytes straight to this fd; we
        # decode on read (_read_log_tail) so Windows OEM output isn't mangled.
        log_fh = open(log_path, "xb")
        if _foreground_shell:
            try:
                stderr_fh = log_path.with_suffix(".stderr").open("xb")
            except OSError:
                log_fh.close()
                log_path.unlink(missing_ok=True)
                raise
    except Exception as exc:
        if prepared_job:
            discard_prepared_job(prepared_job)
        return {"text": f"ERROR: cannot open log file: {exc}", "ok": False}

    spawn_kwargs = (
        _job_process_group_kwargs()
        if prepared_job
        else _new_process_group_kwargs()
    )
    try:
        proc = subprocess.Popen(
            prepared_job["argv"] if prepared_job else cleaned_command,
            shell=prepared_job is None,
            stdout=log_fh,
            stderr=stderr_fh or subprocess.STDOUT,
            cwd=str(project_root.resolve()),
            # Apply the same runtime context and environment as the foreground shell.
            env=_agent_child_env(_env_overrides),
            # Background servers never read stdin; close it so they don't block.
            stdin=subprocess.DEVNULL,
            # Own process group so `stop` kills the whole server tree, not just
            # the cmd.exe wrapper (which would orphan the real server process).
            **spawn_kwargs,
        )
    except OSError as exc:
        if not (
            prepared_job
            and os.name == "nt"
            and getattr(exc, "winerror", None) in {5, 87}
        ):
            if prepared_job:
                discard_prepared_job(prepared_job)
            try:
                log_fh.close()
            except Exception:
                pass
            return {"text": f"ERROR: {exc}", "ok": False}
        try:
            proc = subprocess.Popen(
                prepared_job["argv"],
                shell=False,
                stdout=log_fh,
                stderr=stderr_fh or subprocess.STDOUT,
                cwd=str(project_root.resolve()),
                env=_agent_child_env(_env_overrides),
                stdin=subprocess.DEVNULL,
                **_job_process_group_kwargs(allow_breakaway=False),
            )
        except Exception as retry_exc:
            discard_prepared_job(prepared_job)
            try:
                log_fh.close()
            except Exception:
                pass
            return {"text": f"ERROR: {retry_exc}", "ok": False}
    except Exception as exc:
        if prepared_job:
            discard_prepared_job(prepared_job)
        try:
            log_fh.close()
        except Exception:
            pass
        return {"text": f"ERROR: {exc}", "ok": False}
    finally:
        if stderr_fh is not None:
            stderr_fh.close()
    # Popen inherited/duplicated the descriptor it needs. Keeping the parent's
    # Python file object open locks the log on Windows even after a finite job
    # exits, so release the parent handle immediately.
    try:
        log_fh.close()
    except Exception:
        pass

    # R2: tag ownership — the executor's worker thread binds the run_id ContextVar,
    # so the runtime later knows which servers THIS run launched (report/stop them).
    job_record: dict[str, Any] | None = None
    if prepared_job:
        try:
            job_record = activate_job(
                prepared_job,
                pid=proc.pid,
            )
        except Exception as exc:
            try:
                _kill_proc_tree(proc)
                proc.wait(timeout=5)
            except Exception:
                pass
            discard_prepared_job(prepared_job)
            return {"text": f"ERROR: cannot persist background job: {exc}", "ok": False}
    handle = _ServerHandle(
        proc.pid,
        display_command,
        proc,
        log_path,
        port if process_kind == "server" else None,
        run_id=run_id,
        kind=process_kind,
        job_record=job_record,
        started_at=started_at,
        cwd=str(project_root.resolve()),
        command_sha256=command_digest(cleaned_command, argv=command_argv),
    )
    with _SERVERS_LOCK:
        _LIVE_SERVERS[proc.pid] = handle

    if _foreground_shell:
        # Ownership is already in the background registry before yielding. The
        # shell registration also covers a Stop racing with process launch.
        _register_shell_proc(run_id, proc)
        handed_off = False
        try:
            try:
                proc.wait(timeout=_SHELL_REVIEW_SECONDS)
            except subprocess.TimeoutExpired:
                result = _tool_run_server_impl(project_root, action="logs", pid=proc.pid)
                if result.get("status") == "running":
                    handed_off = True
                    result.update(backgrounded=True, redirected_from="run_bash")
                    result["text"] += (
                        f"\nКоманда ещё выполняется. Проверь вывод и причину задержки. "
                        "Для тихого теста изучи исходник или состояние процесса. "
                        "Повторный запуск этой команды создаст второй процесс."
                    )
                    return result
                # The process can finish between the wait and log inspection.
                return result
            if run_was_stopped(run_id):
                return {"ok": False, "error": "cancelled", "text": "Прервано пользователем (Стоп)."}
            observation = _command_events(handle).snapshot()
            result = _shell_job_result(handle, cleaned_command, activity=observation.get("tree_activity", {}))
            if result is None:
                return {"ok": False, "error": "process_result_missing",
                        "text": "Процесс завершился без подтверждённого кода выхода."}
            return _with_events(result, handle, observation)
        finally:
            _unregister_shell_proc(run_id, proc)
            if not handed_off and proc.poll() is not None:
                with _SERVERS_LOCK:
                    if _LIVE_SERVERS.get(proc.pid) is handle:
                        _LIVE_SERVERS.pop(proc.pid)
                discard_prepared_job(prepared_job)
                for capture in (log_path, log_path.with_suffix(".stderr")):
                    try:
                        capture.unlink(missing_ok=True)
                    except OSError as exc:
                        # On Windows a descendant may still hold an inherited fd.
                        logging.getLogger(__name__).warning("Shell capture cleanup %s: %s", capture, exc)

    # Give it a moment to either bind its port or crash, so we can report
    # something useful instead of a bare "started" for a command that died.
    time.sleep(_SERVER_STARTUP_GRACE if process_kind == "server" else 0.05)
    if process_kind == "job":
        _refresh_job_handle(handle)
        if _remote_cleanup_metadata(handle) is not None:
            capture_deadline = time.monotonic() + _REMOTE_PID_CAPTURE_WAIT_SECONDS
            while (
                handle.status == "running"
                and _capture_remote_pid(handle) is None
                and time.monotonic() < capture_deadline
            ):
                time.sleep(0.05)
                _refresh_job_handle(handle)
    if proc.poll() is not None or (process_kind == "job" and handle.status != "running"):
        if process_kind == "server":
            with _SERVERS_LOCK:
                _LIVE_SERVERS.pop(proc.pid, None)
        try:
            log_fh.close()
        except Exception:
            pass
        tail = _read_log_tail(log_path)
        body = f"\n{tail}" if tail else ""
        if process_kind == "job":
            status = handle.status
            exit_code = handle.exit_code
            observation = _command_events(handle).snapshot()
            return _with_events(include_test_receipt({
                "text": (
                    f"job pid={proc.pid} [{status}] exit={exit_code}\n"
                    f"$ {display_command}{body}"
                ),
                "ok": status == "completed",
                "action": "start",
                "kind": "job",
                "pid": proc.pid,
                "job_id": handle.job_id,
                "status": status,
                "exit_code": exit_code,
                "log_path": str(log_path),
                "recovered": handle.recovered,
                **_remote_job_fields(handle),
                **_process_observation(handle, action="start", status=status, exit_code=exit_code),
            }, job_test_fields(handle.job_record, activity=observation.get("tree_activity", {}))), handle, observation)
        # A server start that died (incl. "Port … is already in use") is NOT ok — otherwise
        # the loop reads a missing `ok` as True and a failed start looks like success,
        # and a server_started criterion would falsely confirm.
        return {"text": (
            f"ERROR: server exited immediately (code={proc.returncode}).\n"
            f"$ {display_command}{body}"
        ), "ok": False,
            **_process_observation(
                handle, action="start", status="failed", exit_code=proc.returncode,
            ),
        }

    # Learn the URL the server ACTUALLY bound (Vite may have auto-incremented off a
    # taken port). This becomes the canonical URL, so the verifier reaches THIS
    # server — not a guessed port or a
    # different app already on the requested one. Only wait when a web URL is expected
    # (a port was requested or the command is a known dev server) so a plain
    # background process doesn't pay the poll.
    parsed = None
    if process_kind == "server" and _expects_web_url(cleaned_command, port):
        parsed = _await_server_url(handle.log_path, time.monotonic() + _SERVER_URL_WAIT)
    if parsed and not (_pre_bound and parsed[1] == port):
        actual_url, actual_port = parsed
        handle.url, handle.port = actual_url, actual_port
    elif port and not _pre_bound:
        handle.url = f"http://localhost:{port}"
    elif port and _pre_bound:
        # The requested port was listening BEFORE this start — whatever answers there
        # is NOT our child. No URL adopted: verification must not target a foreign app.
        handle.port = None
    actual_url = handle.url
    actual_port = handle.port

    if process_kind == "job":
        observation = _command_events(handle).snapshot()
        return _with_events(include_test_receipt({
            "text": (
                "Job started in background.\n"
                f"  pid={proc.pid}\n"
                f"  log={log_path}\n"
                f"  $ {display_command}\n"
                f"Use run_server(action='logs', pid={proc.pid}) for status/output, "
                f"run_server(action='stop', pid={proc.pid}) to stop it."
            ),
            "ok": True,
            "action": "start",
            "kind": "job",
            "pid": proc.pid,
            "job_id": handle.job_id,
            "status": "running",
            "log_path": str(log_path),
            "recovered": handle.recovered,
            **_remote_job_fields(handle),
            **_process_observation(handle, action="start", status="running", exit_code=None),
        }, job_test_fields(handle.job_record, activity=observation.get("tree_activity", {}))), handle, observation)

    if actual_url:
        url_line = ""
        if port and actual_port and int(actual_port) != int(port):
            url_line += (
                f"  (note: requested port {port} was taken — the server bound "
                f"{actual_port} was reported instead)\n"
            )
    elif port and _pre_bound:
        url_line = (
            f"  ⚠ порт {port} был занят ЧУЖИМ процессом ещё до старта — URL не принят. "
            f"Проверь run_server(action='logs', pid={proc.pid}): сервер мог упасть или "
            f"подняться на другом порту.\n"
        )
    else:
        url_line = ""
    text = (
        f"Server process started in background.\n"
        f"{url_line}"
        f"  pid={proc.pid}\n"
        f"  $ {display_command}\n"
        f"Use run_server(action='logs', pid={proc.pid}) to read output, "
        f"run_server(action='stop', pid={proc.pid}) to stop it. "
        f"It keeps running until run_server(action='stop') or explicit Workflow Stop."
    )

    # Auto GUI verification: capture what just launched and feed it back so the
    # model can "see" its build instead of flying blind through UI bring-up.
    try:
        gui_block = _auto_verify_gui(handle)
    except Exception as exc:  # never let instrumentation break a healthy start
        gui_block = f"🖼 GUI verification skipped (internal error: {exc})."
    if gui_block:
        text = f"{text}\n\n{gui_block}"

    returncode = proc.poll()
    if returncode is not None:
        tail = _read_log_tail(log_path)
        return _with_events({
            "ok": False,
            "text": f"ERROR: server process exited before verification (code={returncode}).\n$ {display_command}\n{tail}",
            "pid": proc.pid,
            **_process_observation(handle, action="start", status="failed", exit_code=returncode),
        }, handle)
    verdict = _server_verdict(text, handle, "start")
    return _with_events({
        **verdict,
        "pid": proc.pid,
        "port": actual_port,
        "local_url": verdict.get("actual_url"),
        **_process_observation(handle, action="start", status="running", exit_code=None),
    }, handle)


def tool_run_server(
    project_root: Path,
    *,
    action: str = "start",
    command: str = "",
    port: int | None = None,
    pid: int | None = None,
    kind: str = "server",
    wait_seconds: float = 0,
    after_event: str | None = None,
    expected_artifacts: list[str] | None = None,
) -> dict[str, Any]:
    """Public model-facing background process tool."""
    return _tool_run_server_impl(
        project_root,
        action=action,
        command=command,
        port=port,
        pid=pid,
        kind=kind,
        wait_seconds=wait_seconds,
        after_event=after_event,
        expected_artifacts=expected_artifacts,
    )


def start_background_argv_job(
    project_root: Path,
    *,
    argv: list[str],
    display_command: str,
    runtime_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Internal argv-safe adapter into the canonical durable job runtime."""
    return _tool_run_server_impl(
        project_root,
        action="start",
        kind="job",
        _argv=argv,
        _display_command=display_command,
        _runtime_metadata=runtime_metadata,
    )
