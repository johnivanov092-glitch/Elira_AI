"""Shell tabs of the console panel; Elira has full control of them (John 2026-10-12).

One ConPTY shell per tab (pywinpty). Its output goes to the UI as is and into a
pyte screen, so Elira reads what the user sees. Prompt markers (OSC 133, as in
VS Code shell integration) tell where a command ends and with what exit code.
Elira runs commands here through run_bash(terminal=…): the same tool, approval
and Stop as any shell command; Stop sends Ctrl+C, the user's shell stays.
"""
from __future__ import annotations

import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future, TimeoutError as FutureTimeoutError
from pathlib import Path
from typing import Any

_PROMPT = "\x1b]133;A"
_EXIT = re.compile(r"\x1b\]133;D;(\d+)")
_REPLAY_LIMIT = 400_000  # characters of raw output a reconnecting tab replays
_OUTPUT_LIMIT = 30_000  # characters of one command's output returned to Elira
_SESSION_LIMIT = 8
_READY_SECONDS = 20.0
_LOG_BLOCKS = 40  # finished commands a tab remembers for Elira
_LOG_CHARS = 6000  # how much of them one read returns

# The pseudo-console starts its shell with Ctrl+C disabled (a new process group);
# children inherit that, so ^C never stopped ping -t. The shell turns it back on.
_ENABLE_CTRL_C = (
    "Add-Type -Name ConsoleCtrl -Namespace Elira -MemberDefinition '[DllImport(\"kernel32.dll\")] "
    "public static extern bool SetConsoleCtrlHandler(System.IntPtr handler, bool add);' | Out-Null;"
    "[Elira.ConsoleCtrl]::SetConsoleCtrlHandler([System.IntPtr]::Zero, $false) | Out-Null;"
)
# Save the shared tab's own environment. The next prompt samples the real
# command status before restoring it, even after a pipeline error or Ctrl+C.
_POWERSHELL_TEST_ENV = (
    "$global:__EliraTestEnv=$null;"
    "function global:__EliraBeginTest([hashtable]$vars){"
    "$global:__EliraTestEnv=@{};"
    "foreach($k in $vars.Keys){"
    "$old=[Environment]::GetEnvironmentVariable($k);$v=$vars[$k];"
    "if($k -eq 'NODE_OPTIONS' -and $old){$v=$v+' '+$old};"
    "if($k -eq 'PYTEST_PLUGINS' -and $old){if(($old -split ',') -contains $v){$v=$old}else{$v=$old+','+$v}};"
    "if($k -eq 'PYTHONPATH' -and $old){$sep=[IO.Path]::PathSeparator;"
    "if(($old -split $sep) -contains $v){$v=$old}else{$v=$v+$sep+$old}};"
    "$global:__EliraTestEnv[$k]=@($old,$v);"
    "[Environment]::SetEnvironmentVariable($k,$v)}};"
)
_POWERSHELL_RESTORE_TEST_ENV = (
    "if($global:__EliraTestEnv){foreach($k in $global:__EliraTestEnv.Keys){"
    "$pair=$global:__EliraTestEnv[$k];"
    "if([Environment]::GetEnvironmentVariable($k) -ceq $pair[1]){"
    "if($null -eq $pair[0]){Remove-Item -LiteralPath ('Env:'+$k) -ErrorAction SilentlyContinue}"
    "else{[Environment]::SetEnvironmentVariable($k,$pair[0])}}};"
    "$global:__EliraTestEnv=$null};"
)
_POWERSHELL_INIT = (
    _ENABLE_CTRL_C + _POWERSHELL_TEST_ENV + "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false);"
    "function global:prompt { $c = if ($?) { 0 } else { 1 }; "
    + _POWERSHELL_RESTORE_TEST_ENV + "\"$([char]27)]133;D;$c$([char]7)$([char]27)]133;A$([char]7)"
    "PS $($executionContext.SessionState.Path.CurrentLocation)> \" }"
)


def _git_bash() -> str:
    """Git for Windows bash (System32\\bash.exe is WSL, a different world)."""
    for candidate in (Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "bin" / "bash.exe",
                      Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Git" / "bin" / "bash.exe"):
        if candidate.is_file():
            return str(candidate)
    git = shutil.which("git")
    if git:
        bash = Path(git).resolve().parent.parent / "bin" / "bash.exe"
        if bash.is_file():
            return str(bash)
    return ""


def profiles() -> dict[str, dict[str, Any]]:
    """Shells the panel offers: id → title, argv, extra environment."""
    found: dict[str, dict[str, Any]] = {
        "powershell": {"title": "PowerShell",
                       "argv": ["powershell.exe", "-NoLogo", "-NoExit", "-Command", _POWERSHELL_INIT], "env": {}},
        # cmd cannot turn ^C back on itself: a short PowerShell does, then starts it.
        "cmd": {"title": "cmd", "argv": ["powershell.exe", "-NoLogo", "-NoProfile", "-Command",
                                         _ENABLE_CTRL_C + " & cmd.exe /K 'chcp 65001>nul & prompt $E]133;A$E\\$P$G'"],
                "env": {}},
    }
    pwsh = shutil.which("pwsh")
    if pwsh:
        found["pwsh"] = {"title": "PowerShell 7",
                         "argv": [pwsh, "-NoLogo", "-NoExit", "-Command", _POWERSHELL_INIT], "env": {}}
    bash = _git_bash()
    if bash:
        found["bash"] = {"title": "Git Bash", "argv": [bash, "--login", "-i"],
                         "env": {"PROMPT_COMMAND": 'printf "\\033]133;D;%s\\007\\033]133;A\\007" $?'}}
    return found


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", text)


class TerminalSession:
    """One shell in a pseudo-console; thread-safe; output fans out to listeners."""

    def __init__(self, profile: str, cwd: Path, *, cols: int = 120, rows: int = 30, title: str = "") -> None:
        import pyte
        from winpty import PtyProcess

        spec = profiles().get(profile)
        if spec is None:
            raise ValueError(f"unknown terminal profile: {profile}")
        self.id = uuid.uuid4().hex[:8]
        self.profile = profile
        self.title = title or spec["title"]
        self.cwd = str(cwd)
        self.created_at = time.time()
        env = {**os.environ, **spec["env"]} if spec["env"] else None
        self._proc = PtyProcess.spawn(spec["argv"], cwd=self.cwd, dimensions=(rows, cols), env=env)

        class _Screen(pyte.HistoryScreen):
            scrolled = 0

            def index(self) -> None:  # a line leaves the bottom: count it, rows keep absolute numbers
                if self.cursor.y == (self.margins.bottom if self.margins else self.lines - 1):
                    self.scrolled += 1
                super().index()

        self._screen = _Screen(cols, rows, history=5000)
        self._stream = pyte.Stream(self._screen)
        self._lock = threading.Condition()
        self._replay: list[str] = []
        self._replay_size = 0
        self._prompts = 0  # prompts shown so far (OSC 133;A)
        self._prompt_rows: list[int] = []  # absolute screen row of each prompt
        self._exits: list[int] = []  # exit codes reported (OSC 133;D)
        # Each finished command with its output, taken when the next prompt comes:
        # cls cannot take it away (live run b38eebd4: Elira "looked" with echo/cls,
        # cleared the user's nslookup and answered that the terminal was empty).
        self._log: deque[tuple[int, str]] = deque(maxlen=_LOG_BLOCKS)
        self._log_seq = 0
        self._agent_seen = 0  # the last block Elira was shown
        self._agent_command: tuple[str, str, Future[dict[str, Any]], Path | None] | None = None
        self._busy = False  # a command was entered and its prompt has not come back
        self._listeners: list[Callable[[str | None], None]] = []
        self._carry = ""  # an unfinished OSC held for the next read
        self._win32_input = False  # the console asked for key events (CSI ?9001h)
        self._last_output = time.monotonic()
        self._alive = True
        threading.Thread(target=self._read_loop, name=f"terminal-{self.id}", daemon=True).start()

    # -- output -------------------------------------------------------------
    def _row(self) -> int:
        return self._screen.scrolled + self._screen.cursor.y

    def _feed(self, data: str) -> None:
        """Feed the screen, noting the row and exit code at each prompt marker."""
        data, self._carry = self._carry + data, ""
        start = data.rfind("\x1b")
        if start != -1 and data[start:start + 2] in ("\x1b", "\x1b]") and "\x07" not in data[start:] \
                and "\x1b\\" not in data[start + 1:]:
            # An OSC cut between two reads: a marker must not be missed.
            data, self._carry = data[:start], data[start:]
        pieces = data.split(_PROMPT)
        for index, piece in enumerate(pieces):
            self._exits.extend(int(code) for code in _EXIT.findall(piece))
            if "\x1b[?9001" in piece:
                self._win32_input = piece.rfind("\x1b[?9001h") > piece.rfind("\x1b[?9001l")
            self._stream.feed(piece)
            if index < len(pieces) - 1:
                row = self._row() + (1 if self._screen.cursor.x else 0)
                if self._prompt_rows:
                    self._log_block(self._prompt_rows[-1], row)
                self._prompt_rows.append(row)
                self._prompts += 1
                self._busy = False
                self._stream.feed(_PROMPT)

    def _read_loop(self) -> None:
        while True:
            try:
                data = self._proc.read(65536)
            except EOFError:
                break
            except Exception:
                if not self._proc.isalive():
                    break
                continue
            if not data:
                if not self._proc.isalive():
                    break
                continue
            with self._lock:
                self._last_output = time.monotonic()
                self._replay.append(data)
                self._replay_size += len(data)
                while self._replay_size > _REPLAY_LIMIT and len(self._replay) > 1:
                    self._replay_size -= len(self._replay.pop(0))
                self._feed(data)
                listeners = list(self._listeners)
                self._lock.notify_all()
            for listener in listeners:
                listener(data)
        with self._lock:
            self._alive = False
            listeners = list(self._listeners)
            self._lock.notify_all()
        for listener in listeners:
            listener(None)

    def subscribe(self, listener: Callable[[str | None], None]) -> tuple[str, Callable[[], None]]:
        """Replay of the output so far and live chunks after it, with no gap (None = shell ended)."""
        with self._lock:
            self._listeners.append(listener)
            replay = "".join(self._replay)

        def unsubscribe() -> None:
            with self._lock:
                if listener in self._listeners:
                    self._listeners.remove(listener)
        return replay, unsubscribe

    def _rows(self, first: int, last: int) -> list[str]:
        """Rendered rows [first, last) by absolute number (only those, not the whole history)."""
        screen = self._screen
        history = screen.history.top
        dropped = screen.scrolled - len(history)
        rows = []
        for absolute in range(max(first, dropped), last):
            index = absolute - dropped
            if index < len(history):
                line = history[index]
                rows.append("".join(line[x].data for x in range(screen.columns)).rstrip())
            elif index - len(history) < screen.lines:
                rows.append(screen.display[index - len(history)].rstrip())
        return rows

    def _log_block(self, first: int, last: int) -> None:
        rows = self._rows(first, last)
        while rows and not rows[-1]:
            rows.pop()
        if not rows or (len(rows) == 1 and rows[0].rstrip().endswith((">", "$", "#"))):
            return  # an empty Enter, or a cleared screen
        self._log_seq += 1
        self._log.append((self._log_seq, "\n".join(rows)))

    def recent(self, limit: int = _LOG_CHARS, *, unseen_only: bool = False) -> str:
        """The last commands of this tab with their output (older first), as Elira should see them."""
        with self._lock:
            blocks = [text for seq, text in self._log if not unseen_only or seq > self._agent_seen]
            self._agent_seen = self._log_seq
        text = ""
        for block in reversed(blocks):
            if text and len(text) + len(block) > limit:
                break
            text = block + ("\n" + text if text else "")
        return text[-limit:]

    def mark_seen(self) -> None:
        """Elira has the tab's log up to now (her own command is not shown back to her)."""
        with self._lock:
            self._agent_seen = self._log_seq

    def _lines(self) -> tuple[int, list[str]]:
        screen = self._screen
        history = ["".join(line[x].data for x in range(screen.columns)).rstrip() for line in screen.history.top]
        return screen.scrolled - len(history), history + [line.rstrip() for line in screen.display]

    def read(self, lines: int = 80) -> str:
        """What happened in the tab: its last commands with output, then the screen now."""
        history = self.recent()
        with self._lock:
            screen = self.read_locked(lines if not history else 6)
        if not history:
            return screen
        return f"Последние команды во вкладке (раньше — выше; очистка экрана их не стирает):\n{history}\n\nЭкран сейчас:\n{screen}"

    def read_locked(self, lines: int) -> str:
        _, rows = self._lines()
        while rows and not rows[-1]:
            rows.pop()
        return "\n".join(rows[-lines:])

    # -- input --------------------------------------------------------------
    def write(self, data: str) -> None:
        if "\r" in data:
            with self._lock:
                self._busy = True
        self._proc.write(self._keys(data))

    def _keys(self, data: str) -> str:
        """Non-ASCII characters as ready key events when the console asked for win32-input-mode.

        Plain UTF-8 makes the console map each character to a key of its own
        keyboard layout; with an English one, capital Cyrillic has no key and
        PowerShell dropped it ("Привет" arrived as "ривет", "ПРИВЕТ" as "Т").
        """
        with self._lock:
            win32_input = self._win32_input
        if not win32_input or data.isascii():
            return data
        out = []
        for char in data:
            if char.isascii():
                out.append(char)
                continue
            raw = char.encode("utf-16-le")
            for index in range(0, len(raw), 2):  # a surrogate pair is two key events
                unit = int.from_bytes(raw[index:index + 2], "little")
                out.append(f"\x1b[0;0;{unit};1;0;1_\x1b[0;0;{unit};0;0;1_")
        return "".join(out)

    def resize(self, cols: int, rows: int) -> None:
        cols, rows = max(20, min(int(cols), 400)), max(5, min(int(rows), 200))
        with self._lock:
            self._screen.resize(rows, cols)
        self._proc.setwinsize(rows, cols)

    def observe_command(self, command: str, run_id: str, should_stop: Callable[[], bool],
                        wait_seconds: float) -> dict[str, Any] | None:
        """Keep a single command attached to its tab while the model inspects progress."""
        from app.application.code_agent.tools._node_test_progress import read_test_progress
        from app.application.code_agent.tools._test_receipt import may_run_tests

        with self._lock:
            pending = self._agent_command
            if command:
                if pending and not pending[2].done():
                    return {"ok": False, "error": "terminal_busy",
                            "text": "Во вкладке выполняется команда. " + self.read_locked(15)}
                result = Future()
                events = None
                if self.profile in {"powershell", "pwsh"} and may_run_tests(command, Path(self.cwd)):
                    try:
                        events = Path(tempfile.mkdtemp(prefix="elira-terminal-test-")) / "events.jsonl"
                    except OSError:
                        pass  # Observation failure must not prevent the user's command.
                pending = (run_id, command, result, events)
                self._agent_command = pending

                def execute():
                    try:
                        outcome = (self._run_observed_test(command, should_stop, events) if events
                                   else self.run(command, should_stop))
                        result.set_result(outcome)
                    except Exception as exc:
                        result.set_exception(exc)

                threading.Thread(target=execute, daemon=True).start()
            elif pending is None or pending[0] != run_id:
                return None
            _, original, future, events = pending
        try:
            outcome = future.result(timeout=wait_seconds if command else 0)
        except FutureTimeoutError:
            if future.done() and future.exception() is not None:
                raise
            progress = read_test_progress(events) if events else {}
            return {"ok": True, "status": "running", "command": original, "text": self.read(30),
                    **({"test_progress": progress} if progress else {})}
        with self._lock:
            if self._agent_command is pending:
                self._agent_command = None
        return {**outcome, "command": original,
                "status": "completed" if outcome.get("ok") else "failed"}

    def _run_observed_test(self, command: str, should_stop: Callable[[], bool], events: Path) -> dict[str, Any]:
        from app.application.code_agent.tools._test_receipt import read_test_progress, remove_test_events, runner_env
        from app.application.code_agent.tools._test_process_exit import TestExitObserver

        observer = TestExitObserver(events, owner_pid=self._proc.pid)
        try:
            variables = runner_env({}, events)
            # The absolute hook path can contain spaces or PowerShell metacharacters.
            assignments = ";".join(k + "='" + v.replace("'", "''") + "'" for k, v in variables.items())
            observer.start()
            outcome = self.run(f"__EliraBeginTest @{{{assignments}}}; {command}", should_stop)
            progress = read_test_progress(events)
            if progress:
                outcome["test_progress"] = progress
            if outcome.get("exit_code") is not None and not outcome.get("error"):
                evidence = observer.finish(outcome["exit_code"])
                if evidence:
                    outcome.update(evidence)
                    outcome["ok"] = evidence["exit_code"] == 0 and evidence["test_exit_code"] is not None
            return outcome
        finally:
            observer.close()
            remove_test_events(events)
            try:
                events.parent.rmdir()
            except OSError:
                pass

    def run(self, command: str, should_stop: Callable[[], bool] = lambda: False) -> dict[str, Any]:
        """Type a command, wait for the next prompt, return what it printed."""
        with self._lock:
            ready = self._lock.wait_for(lambda: self._prompts > 0 or not self._alive, timeout=_READY_SECONDS)
            if not self._alive:
                return {"ok": False, "error": "terminal_closed", "text": "Терминал закрыт."}
            if not ready:
                return {"ok": False, "error": "terminal_not_ready", "text": "Оболочка терминала не ответила."}
            if self._busy:
                return {"ok": False, "error": "terminal_busy",
                        "text": "В терминале ещё идёт команда. Экран:\n" + self.read_locked(15)}
            # A quiet shell first: a cancelled line may still redraw a prompt that must
            # not end this command.
            self._lock.wait_for(lambda: time.monotonic() - self._last_output > 0.15, timeout=4)
            before, start, exits = self._prompts, self._row(), len(self._exits)
            self._busy = True
        self._proc.write(self._keys(command) + "\r")
        stopped = False
        with self._lock:
            while self._prompts <= before and self._alive:
                if not stopped and should_stop():
                    stopped = True
                    # In Win32 input mode a bare ETX can leave a literal key
                    # in the next prompt on a non-Latin keyboard layout.
                    ctrl_c = "\x1b[0;0;3;1;8;1_\x1b[0;0;3;0;8;1_"
                    self._proc.write(ctrl_c if self._win32_input else "\x03")
                    if not self._lock.wait_for(lambda: self._prompts > before or not self._alive, timeout=2):
                        # ^C did not reach the program (console mode, or it ignores ^C):
                        # end what the shell started; the shell itself stays.
                        self._lock.release()
                        try:
                            self.kill_running()
                        finally:
                            self._lock.acquire()
                        self._lock.wait_for(lambda: self._prompts > before or not self._alive, timeout=5)
                    # The ^C left in the input may still cancel a line and redraw the prompt.
                    self._lock.wait_for(lambda: time.monotonic() - self._last_output > 0.8, timeout=4)
                    break
                self._lock.wait(timeout=0.2)
            end = self._prompt_rows[before] if len(self._prompt_rows) > before else self._row() + 1
            dropped, rows = self._lines()
            exit_code = self._exits[exits] if len(self._exits) > exits else None
            alive = self._alive
        body = rows[max(0, start - dropped):max(0, end - dropped)]
        # The first rows echo the prompt and the command (wrapped when long).
        echoed, seen = 0, ""
        target = _compact(command)
        while echoed < len(body) and target and target not in _compact(seen):
            seen += body[echoed]
            echoed += 1
        if target not in _compact(seen):
            echoed = min(1, len(body))  # the echo did not render as typed: drop the prompt row only
        output = body[echoed:]
        while output and not output[-1]:
            output.pop()
        text = "\n".join(output)
        if len(text) > _OUTPUT_LIMIT:
            text = "…\n" + text[-_OUTPUT_LIMIT:]
        if stopped:
            return {"ok": False, "error": "cancelled", "text": text, "exit_code": exit_code}
        if not alive:
            return {"ok": False, "error": "terminal_closed", "text": text, "exit_code": exit_code}
        return {"ok": exit_code in (0, None), "text": text, "exit_code": exit_code}

    def kill_running(self) -> int:
        """End the programs the interactive shell started (not the shell); returns how many."""
        try:
            import psutil  # optional, as in run_bash: without it only ^C stops a command
        except ImportError:
            return 0
        try:
            shell = psutil.Process(self._proc.pid)
            if self.profile == "cmd":  # a PowerShell wrapper started the cmd.exe the user types into
                shell = next((child for child in shell.children() if child.name().lower() == "cmd.exe"), shell)
            running = [child for child in shell.children()
                       if child.name().lower() not in {"conhost.exe", "openconsole.exe"}]
        except psutil.Error:
            return 0
        for child in running:
            try:
                for item in child.children(recursive=True):
                    item.kill()
                child.kill()
            except psutil.Error:
                continue
        return len(running)

    # -- lifecycle ----------------------------------------------------------
    @property
    def alive(self) -> bool:
        return self._alive and self._proc.isalive()

    def info(self) -> dict[str, Any]:
        with self._lock:
            busy = self._busy
        return {"id": self.id, "profile": self.profile, "title": self.title, "cwd": self.cwd,
                "busy": busy, "alive": self.alive}

    def close(self) -> None:
        try:
            self._proc.terminate(force=True)
        except Exception:
            pass


class TerminalManager:
    """The open tabs; "active" is the tab the user looks at (or the newest)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: dict[str, TerminalSession] = {}
        self._active = ""

    def create(self, profile: str, cwd: Path | str | None = None, *, cols: int = 120, rows: int = 30,
               title: str = "") -> TerminalSession:
        folder = Path(cwd) if cwd and Path(cwd).is_dir() else Path.home()
        with self._lock:
            self._sessions = {key: value for key, value in self._sessions.items() if value.alive}
            if len(self._sessions) >= _SESSION_LIMIT:
                raise RuntimeError(f"открыто {_SESSION_LIMIT} терминалов — закройте лишние")
        session = TerminalSession(profile, folder, cols=cols, rows=rows, title=title)
        with self._lock:
            self._sessions[session.id] = session
            self._active = session.id
        return session

    def get(self, session_id: str = "active") -> TerminalSession | None:
        with self._lock:
            live = {key: value for key, value in self._sessions.items() if value.alive}
            if session_id in ("", "active"):
                if self._active in live:
                    return live[self._active]
                return max(live.values(), key=lambda item: item.created_at) if live else None
            return live.get(session_id)

    def set_active(self, session_id: str) -> bool:
        with self._lock:
            if session_id in self._sessions:
                self._active = session_id
                return True
            return False

    def close(self, session_id: str) -> bool:
        with self._lock:
            session = self._sessions.pop(session_id, None)
        if session is None:
            return False
        session.close()
        return True

    def close_all(self) -> None:
        with self._lock:
            sessions, self._sessions = list(self._sessions.values()), {}
        for session in sessions:
            session.close()

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            sessions = list(self._sessions.values())
            active = self._active
        return [{**session.info(), "active": session.id == active} for session in sessions if session.alive]


manager = TerminalManager()


def open_tabs_note() -> str:
    """For the run's instructions, only while tabs are open: "the terminal" is this panel.

    Live run 6ec5e95a: «посмотри в терминале, что я проверил» started a fresh
    PowerShell instead of reading the user's tab.
    """
    tabs = manager.list()
    if not tabs:
        return ""
    shells = {key: value["title"] for key, value in profiles().items()}
    names = ", ".join(f"«{tab['title']}» {tab['id']} — {shells.get(tab['profile'], tab['profile'])}"
                      + (", активная" if tab["active"] else "") for tab in tabs)
    return (f"В панели «Консоль» открыт терминал пользователя: {names}. «Терминал/консоль» в просьбе — это он: "
            "что пользователь там делал и что вывелось — run_bash(command=\"\", terminal=\"active\") "
            "(его команды с выводом сохраняются и после cls; не запускай echo/cls, чтобы посмотреть, "
            "и не очищай его экран без просьбы); команду, которую пользователь хочет "
            "видеть там, — run_bash(command=…, terminal=\"active\") прямо на языке этой оболочки "
            "(в PowerShell — без обёртки powershell.exe).")
