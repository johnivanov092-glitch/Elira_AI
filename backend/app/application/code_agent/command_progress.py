"""Run-local tool repetition and command-result evidence in the existing loop.

Call identity is independent of output and code mutations. Terminal command
results retain their separate epoch-scoped evidence; a job poll is not another
execution in that ledger. Both survive Resume in the existing run journal.

John 2026-10-12: only the Web tools are counted. Every other tool runs without
a repeat limit, as before 2026-10-11 — a skill run with the same command line
and a rewritten --input file is new work, not a loop. The limit steers: the
repeat is not executed and the model answers from what it already has; the
notice is never the answer.

John 2026-11-09: versioned file pages already present in context also use
bounded recovery. Fresh pages, changed files and rehydration after compaction
are never counted as stale reads; their sequence is independent of Web calls.

John 2026-11-12: a pointless repeat of a command — the same run_bash command,
the same result, nothing else done in between — is turned elsewhere, not
stopped: after five such runs in a row (three when it fails with the same
error) the command is not run again, the model gets the earlier output and a
note to look elsewhere, and the task goes on; any other executed call or a
changed file lifts it. Ignored three times in a row, the model answers with
what it has. A command whose result changes (the Plex run above) is never held.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

REPEAT_LIMITED_TOOLS = frozenset({"web_search", "web_fetch"})
# John 2026-11-12 (run 95fbb32d: one command 218 times in a row, the same output, nine minutes): a pointless
# repeat is not a reason to stop the task — the command is no longer re-run and the model is told to look
# elsewhere; only when that is ignored does it answer with what it has. Any other action lifts it.
POINTLESS_REPEATS = 5      # the same run_bash command, the same result, nothing else done in between
FAILED_REPEATS = 3         # the same, when the command fails with the same error: a rerun cannot help sooner
IGNORED_REDIRECTS = 3      # redirects in a row before the turn without tools


def command_digest(command: str, *, argv: list[str] | None = None) -> str:
    """Keep arguments and business numbers exact; do not normalize shell code."""
    return _digest({"argv": argv} if argv is not None else {"command": command})


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


_VOLATILE_RESULT_FIELDS = {"record_path", "record_sha256", "started_at", "finished_at"}


def _normalized_result(value: Any) -> Any:
    """Drop receipt metadata from JSON, including JSON emitted in stdout."""
    if isinstance(value, dict):
        return {key: _normalized_result(item) for key, item in value.items()
                if key not in _VOLATILE_RESULT_FIELDS}
    if isinstance(value, list):
        return [_normalized_result(item) for item in value]
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except (ValueError, TypeError):
            return value
        if isinstance(decoded, (dict, list)):
            return _normalized_result(decoded)
    return value


def _call_key(tool_name: str, arguments: Any) -> str:
    return _digest({"tool": tool_name, "arguments": arguments})


def _valid_digest(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)

class CommandProgress:
    """Count canonical tool calls and preserve typed command observations."""

    def __init__(self) -> None:
        self._epoch: str | int | None = None
        self._results: dict[str, dict[str, Any]] = {}
        self._attempts: dict[str, dict[str, Any]] = {}
        self._notice: dict[str, str] = {}
        self._revision = 0
        self._diagnostics: dict[str, str] = {}
        self._calls: dict[str, int] = {}
        self._sequence: list[str] = []
        self._file_sequence: list[str] = []
        self._pending_call: str | None = None
        self._call_notice: dict[str, str] = {}
        self._streak: dict[str, Any] = {}

    @classmethod
    def from_snapshot(cls, value: Any) -> "CommandProgress":
        tracker = cls()
        if not isinstance(value, dict) or type(value.get("version")) is not int or value["version"] not in (1, 2):
            return tracker
        epoch = value.get("epoch")
        if type(epoch) not in (str, int, type(None)):
            return tracker
        tracker._epoch = epoch
        revision = value.get("revision", 0)
        tracker._revision = revision if type(revision) is int and revision >= 0 else 0
        diagnostics = value.get("diagnostics")
        if isinstance(diagnostics, dict):
            tracker._diagnostics = {key: result for key, result in diagnostics.items()
                                    if _valid_digest(key) and _valid_digest(result)}
        results = value.get("results")
        for key, row in results.items() if isinstance(results, dict) else ():
            if (_valid_digest(key) and isinstance(row, dict)
                    and _valid_digest(row.get("result"))
                    and type(row.get("count")) is int and row["count"] > 0
                    and type(row.get("notified")) is bool):
                tracker._results[key] = {
                    "result": row["result"], "count": row["count"], "notified": row["notified"],
                }
                for field in ("checked_revision", "rechecks", "refusals"):
                    number = row.get(field, 0)
                    tracker._results[key][field] = number if type(number) is int and number >= 0 else 0
        attempts = value.get("attempts")
        for key, row in attempts.items() if isinstance(attempts, dict) else ():
            if (_valid_digest(key) and isinstance(row, dict)
                    and type(row.get("epoch")) in (str, int)
                    and type(row.get("terminal")) is bool):
                tracker._attempts[key] = {"epoch": row["epoch"], "terminal": row["terminal"]}
        notice = value.get("notice")
        if isinstance(notice, dict) and isinstance(notice.get("text"), str):
            key, result = notice.get("key"), notice.get("result")
            row = tracker._results.get(key) if isinstance(key, str) else None
            if row and row.get("notified", bool(row.get("refusals"))) and row["result"] == result and notice["text"]:
                tracker._notice = {"key": key, "result": result, "text": notice["text"]}
        calls = value.get("calls")
        if isinstance(calls, dict):
            tracker._calls = {key: count for key, count in calls.items()
                              if _valid_digest(key) and type(count) is int and count > 0}
        sequence = value.get("sequence")
        if isinstance(sequence, list):
            tracker._sequence = [key for key in sequence[-6:] if _valid_digest(key) and key in tracker._calls]
        file_sequence = value.get("file_sequence")
        if isinstance(file_sequence, list):
            tracker._file_sequence = [key for key in file_sequence[-6:]
                                     if _valid_digest(key) and key in tracker._calls]
        call_notice = value.get("call_notice")
        if (isinstance(call_notice, dict) and isinstance(call_notice.get("text"), str)
                and _valid_digest(call_notice.get("key"))
                and tracker._calls.get(call_notice["key"], 0) >= 3):
            tracker._call_notice = {"key": call_notice["key"], "text": call_notice["text"]}
        return tracker

    def snapshot(self) -> dict[str, Any]:
        return {
            "version": 2,
            "epoch": self._epoch,
            "results": {key: dict(value) for key, value in self._results.items()},
            "attempts": {key: dict(value) for key, value in self._attempts.items()},
            "notice": dict(self._notice),
            "revision": self._revision,
            "diagnostics": dict(self._diagnostics),
            "calls": dict(self._calls),
            "sequence": list(self._sequence),
            "file_sequence": list(self._file_sequence),
            "call_notice": dict(self._call_notice),
        }

    def context(self) -> str:
        """Active advice to pin across Resume until another strategy is chosen."""
        return self._call_notice.get("text", "") or self._notice.get("text", "")

    def apply_user_clarification(self) -> None:
        """New owner-supplied inputs permit another strategy after a blocked run."""
        self._calls.clear()
        self._sequence.clear()
        self._file_sequence.clear()
        self._pending_call = None
        self._call_notice.clear()
    def _sync_epoch(self, epoch: str | int) -> None:
        if type(epoch) not in (str, int):
            raise ValueError("Command progress epoch must identify the code/input version")
        if self._epoch != epoch:
            self._epoch = epoch
            self._results.clear()
            self._notice.clear()
            self._diagnostics.clear()
            self._revision = 0
            self._streak = {}

    def before_dispatch(
        self, tool_name: str, arguments: Any, *, cwd: str, epoch: str | int = 0,
        model_turn: int | None = None,
    ) -> dict[str, Any] | None:
        """Web: warn on call three; refuse call five in a row or six overall. A command: see _pointless_repeat."""
        self._sync_epoch(epoch)
        if tool_name == "run_bash":
            return self._pointless_repeat(_call_key(tool_name, arguments))
        if tool_name not in REPEAT_LIMITED_TOOLS:
            return None
        key = _call_key(tool_name, arguments)
        return self._count_repeat(tool_name, key)

    def _pointless_repeat(self, key: str) -> dict[str, Any] | None:
        """The same command after POINTLESS_REPEATS identical results in a row is not run again.

        The task goes on: the model gets the earlier output and is told to look elsewhere. The streak ends
        with any other executed call, a changed result or changed files, so a command whose input was
        rewritten between runs (the Plex run of 12.10) is never held. Ignored IGNORED_REDIRECTS times in a
        row, the next turn has no tools and the model answers with what it has — never a "blocked" stop.
        """
        streak = self._streak
        if streak.get("key") != key or streak.get("count", 0) < streak.get("limit", POINTLESS_REPEATS):
            return None
        streak["redirects"] = streak.get("redirects", 0) + 1
        count, shown = streak["count"], streak.get("tail") or "(пусто)"
        if streak["redirects"] > IGNORED_REDIRECTS:
            text = (
                f"[ВОССТАНОВЛЕНИЕ ХОДА ЗАДАЧИ] Команда {count} раз подряд дала один и тот же результат, "
                f"{IGNORED_REDIRECTS} указания сменить способ не помогли. Инструменты на этот ход отключены. "
                "Ответь пользователю как есть: что сделано и чем это подтверждено, что не получилось и на чём "
                "именно ты остановилась, что предлагаешь дальше. Не называй сделанным то, чего результат не подтвердил."
            )
            status = "answer_only"
        else:
            text = (
                f"[ВОССТАНОВЛЕНИЕ ХОДА ЗАДАЧИ] Эта команда уже {count} раз подряд дала один и тот же результат, "
                "и между запусками ничего не менялось — снова она не запущена. Её вывод:\n"
                f"{shown}\n"
                "Посмотри в другую сторону: прочитай файл или вывод целиком и сравни с ожидаемым, измени код, "
                "данные или саму команду. После любого другого действия команда снова запустится."
            )
            status = "redirected"
        return {"status": status, "reason": "repeated_command_result", "call_sha256": key,
                "call_count": count, "consecutive_calls": count, "redirects": streak["redirects"],
                "business_outcome": "not_assessed", "text": text}

    def _track_streak(self, tool_name: str, key: str, output: dict[str, Any], execution_status: str) -> None:
        if not tool_name:
            return                                   # the per-step epoch sync, not a call
        exit_code = output.get("exit_code") if isinstance(output, dict) else None
        typed = (isinstance(output, dict) and isinstance(output.get("stdout"), str)
                 and isinstance(output.get("stderr"), str))
        if (tool_name != "run_bash" or execution_status not in {"ok", "error"} or type(exit_code) is not int
                or not (typed or _valid_digest(output.get("output_sha256")))):
            self._streak = {}                        # any other executed call is "looking elsewhere"
            return
        shown = _normalized_result({"stdout": output["stdout"], "stderr": output["stderr"]}) if typed \
            else output["output_sha256"]
        result = _digest({"exit_code": exit_code, "output": shown})
        if self._streak.get("key") == key and self._streak.get("result") == result:
            self._streak["count"] += 1
            self._streak["redirects"] = 0
            return
        tail = ((output.get("stdout") or "") + ("\n" + output["stderr"] if output.get("stderr") else "")
                if typed else str(output.get("text") or "")).strip()
        self._streak = {"key": key, "result": result, "count": 1, "redirects": 0,
                        "limit": POINTLESS_REPEATS if exit_code == 0 else FAILED_REPEATS,
                        "tail": (tail[-600:] if "exit=" in tail[-600:] else f"exit={exit_code}\n{tail[-600:]}").strip()}

    def _count_repeat(self, tool_name: str, key: str, *, file_read: bool = False) -> dict[str, Any] | None:
        """Shared bounded recovery for Web calls and proven stale file pages."""
        if self._call_notice.get("key") != key:
            self._call_notice.clear()
        count = self._calls.get(key, 0) + 1
        self._calls[key] = count
        sequence = ((self._file_sequence if file_read else self._sequence) + [key])[-6:]
        if file_read:
            self._file_sequence = sequence
        else:
            self._sequence = sequence
        consecutive = 0
        for previous in reversed(sequence):
            if previous != key:
                break
            consecutive += 1
        alternating = (len(sequence) == 6 and sequence[0] != sequence[1]
                       and sequence[::2] == [sequence[0]] * 3
                       and sequence[1::2] == [sequence[1]] * 3)
        self._pending_call = key
        if consecutive < 5 and count < 6 and not alternating:
            return None
        self._pending_call = None
        limit = "чередование A-B-A-B-A-B" if alternating else (
            f"{consecutive} подряд" if consecutive >= 5 else f"{count} за прогон")
        text = (
            f"[ВОССТАНОВЛЕНИЕ ХОДА ЗАДАЧИ] Повтор {tool_name} не исполнен: {limit}. "
            "Инструменты на этот ход отключены. Ответь пользователю текстом по уже полученному: "
            "что нашла, чего найти не удалось и что предлагаешь сделать дальше."
        )
        self._call_notice = {"key": key, "text": text}
        return {"status": "answer_only", "reason": "repeated_tool_call", "call_sha256": key,
                "call_count": count, "consecutive_calls": consecutive, "alternating_cycle": alternating,
                "business_outcome": "not_assessed", "text": text}

    def observe_file_read(self, *, path: str, sha256: str, repeated: bool) -> dict[str, Any] | None:
        """Count only pages already delivered and still present, never fresh reads.

        Line-limit/cursor variations do not buy another budget for the same
        unchanged file. A new page, a changed version or rehydration after
        compaction is progress and starts a fresh stale-read streak.
        """
        key = _call_key("read_file", {"path": path, "sha256": sha256})
        if not repeated:
            self._calls.pop(key, None)
            if self._call_notice.get("key") in self._file_sequence:
                self._call_notice.clear()
            self._file_sequence.clear()
            return None
        recovery = self._count_repeat("read_file", key, file_read=True)
        self._pending_call = None  # this read has already completed
        if recovery is not None:
            recovery["text"] = ("[ВОССТАНОВЛЕНИЕ ХОДА ЗАДАЧИ] Повторные чтения не дали новых частей файла. "
                                "Инструменты на этот ход отключены. Ответь по уже полученному тексту; "
                                "явно укажи, какие части не удалось прочитать.")
            self._call_notice = {"key": key, "text": recovery["text"]}
            return recovery
        if self._calls[key] == 3:
            text = ("[ВОССТАНОВЛЕНИЕ ХОДА ЗАДАЧИ] Три повторных чтения уже полученных частей "
                    "неизменного файла. Используй точное продолжение cursor из read_file "
                    "или ответь по уже полученному тексту.")
            self._call_notice = {"key": key, "text": text}
            return {"status": "warning", "reason": "repeated_file_page", "text": text,
                    "call_sha256": key, "call_count": self._calls[key]}
        return None

    def observe(
        self,
        tool_name: str,
        arguments: Any,
        output: dict[str, Any],
        *,
        execution_status: str = "ok",
        epoch: str | int = 0,
        cwd: str = "",
    ) -> str | None:
        call_hint = None
        key = _call_key(tool_name, arguments)
        if self._pending_call == key:
            self._pending_call = None
            count = self._calls[key]
            if count == 3:
                call_hint = (
                    f"[ВОССТАНОВЛЕНИЕ ХОДА ЗАДАЧИ] Этот вызов {tool_name} уже выполнялся "
                    f"{count} раза, результат выше; измени запрос/способ или отвечай по тому, что есть."
                )
                self._call_notice = {"key": key, "text": call_hint}
        result_hint = self._observe_command_result(
            tool_name, arguments, output, execution_status=execution_status, epoch=epoch, cwd=cwd,
        )
        self._track_streak(tool_name, key, output, execution_status)
        return call_hint or result_hint

    def _observe_command_result(
        self, tool_name: str, arguments: dict[str, Any], output: dict[str, Any], *,
        execution_status: str, epoch: str | int, cwd: str,
    ) -> str | None:
        self._sync_epoch(epoch)
        if (execution_status == "ok" and output.get("ok", True)
                and tool_name in {"read_file", "grep", "glob", "project_map"}):
            key = _digest({"tool": tool_name, "arguments": arguments, "cwd": cwd})
            result = _digest(_normalized_result(output))
            if self._diagnostics.get(key) != result:
                self._diagnostics[key] = result
                self._revision += 1
        # The kernel reports an executed nonzero process as "error". Typed
        # terminal evidence below distinguishes it from dispatch/preflight errors.
        if execution_status not in {"ok", "error"} or tool_name not in {"run_server", "run_bash"}:
            return None

        attempt = None
        if tool_name == "run_server":
            if output.get("action") not in {"start", "logs"}:
                return None
            status = output.get("status")
            # Job UUID is durable across backend restarts. Legacy server records
            # need a creation token as well as PID to avoid PID reuse collisions.
            identity = output.get("job_id") or output.get("attempt_id")
            if not isinstance(identity, str) or not identity:
                return None
            attempt_key = _digest({"tool": tool_name, "attempt": identity})
            attempt = self._attempts.setdefault(attempt_key, {"epoch": epoch, "terminal": False})
            if attempt["terminal"] or status not in {"completed", "failed", "cancelled"}:
                return None
            if status == "cancelled" or attempt["epoch"] != epoch:
                attempt["terminal"] = True
                return None
        else:
            status = "completed" if output.get("exit_code") == 0 else "failed"
            if output.get("error") == "cancelled":
                return None

        exit_code = output.get("exit_code")
        if type(exit_code) is not int:
            return None
        command_hash = output.get("command_sha256")
        if not _valid_digest(command_hash):
            command = arguments.get("command")
            if not isinstance(command, str) or not command:
                return None
            command_hash = command_digest(command)
        directory = output.get("cwd") or cwd
        if not isinstance(directory, str) or not directory:
            return None
        # Typed text takes precedence over the raw digest: skill receipt paths
        # and timestamps must not make otherwise identical results look new.
        if isinstance(output.get("stdout"), str) and isinstance(output.get("stderr"), str):
            output_hash = _digest(_normalized_result({"stdout": output["stdout"], "stderr": output["stderr"]}))
        else:
            output_hash = output.get("output_sha256")
        if not _valid_digest(output_hash):
            if not (isinstance(output.get("stdout"), str) and isinstance(output.get("stderr"), str)):
                return None
            output_hash = _digest({"stdout": output["stdout"], "stderr": output["stderr"]})
        if attempt is not None:
            attempt["terminal"] = True
        key = _digest({"tool": tool_name, "command": command_hash, "cwd": directory})
        result = _digest({"status": status, "exit_code": exit_code, "output": output_hash})
        if self._notice.get("key") == key and self._notice.get("result") != result:
            self._notice.clear()
        previous = self._results.get(key)
        if previous is None or previous["result"] != result:
            self._revision += 1
            self._results[key] = {"result": result, "count": 1, "notified": False,
                                  "checked_revision": self._revision, "rechecks": 0, "refusals": 0}
            return None
        previous["count"] += 1
        if previous["count"] == 3:
            # Recovery needs evidence observed after repetition was established.
            previous["checked_revision"] = self._revision
        if previous["count"] < 3 or previous["notified"]:
            return None
        previous["notified"] = True
        hint = (
            f"[ВОССТАНОВЛЕНИЕ ХОДА ЗАДАЧИ] {tool_name}: {previous['count']} отдельных запуска "
            f"одной команды (SHA-256 {command_hash[:16]}) в том же рабочем каталоге и версии "
            f"входов/кода дали одинаковый наблюдаемый результат: status={status}, exit={exit_code}. "
            "Новый PID не означает продвижение. Это не оценка корректности данных и не остановка задачи. "
            "Сопоставь диагностический вывод и полученные файлы с ожидаемым результатом; "
            "исправь причину либо выбери другую проверку/способ. Если повтор нужен из-за изменения "
            "внешнего состояния, сначала проверь и зафиксируй это изменение."
        )
        self._notice = {"key": key, "result": result, "text": hint}
        return hint
