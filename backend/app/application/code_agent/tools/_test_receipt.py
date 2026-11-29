"""Test-runner evidence scoped to one local command."""
from __future__ import annotations

import json
import os
import re
import shlex
import time
from pathlib import Path

from ._node_test_progress import node_test_env, read_test_progress
from ._process_activity import read_tree_activity
from .pytest_hooks._elira_pytest_probe import enable_pytest_observer


TEST_EXIT_FIELDS = ("shell_exit_code", "test_exit_code", "test_exit_source", "test_pid")


def may_run_tests(command: str, cwd: Path) -> bool:
    """Select the child environment, never infer test progress or success from text."""
    return _may_run_tests(command, cwd, (), False)


def _may_run_tests(command: str, cwd: Path, chain: tuple, conventional: bool) -> bool:
    if len(chain) >= 8:
        return False
    lexer = shlex.shlex(command, posix=False, punctuation_chars=";&|()")
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:
        return False
    chunks: list[list[str]] = [[]]
    for token in tokens:
        if all(char in ";&|()" for char in token):
            chunks.append([])
        else:
            chunks[-1].append(token.strip("'\""))
    for chunk in chunks:
        if not chunk:
            continue
        executable, *args = chunk
        name = executable.replace("\\", "/").rsplit("/", 1)[-1].lower()
        program = re.sub(r"\.(?:exe|cmd|bat)$", "", name)
        if program in ("cd", "chdir", "set-location") and args:
            cwd = cwd / args[-1]
        elif program in ("env", "call") and args:
            return _may_run_tests(" ".join(args), cwd, (*chain, program), conventional)
        elif program in ("pytest", "py.test") or (
            (program == "py" or re.fullmatch(r"python(?:\d+(?:\.\d+)?)?", program))
            and ("-m", "pytest") in zip(args, args[1:])
        ):
            return True
        elif program in ("node", "nodejs"):
            if "--test" in args or any("node:test" in arg for arg in args):
                return True
            if any(a in ("-e", "--eval", "-p", "--print", "--check", "-c") or a.startswith(("--eval=", "--print=")) for a in args):
                continue
            entry = next((a for a in args if not a.startswith("-")), "")
            if entry and not conventional:
                return True  # direct entry points can import node:test through helpers
            if entry and _test_entry(entry, cwd):
                return True
        elif program in ("npm", "yarn", "pnpm"):
            if _package_test(program, args, cwd, chain):
                return True
        elif program in ("powershell", "pwsh", "cmd", "sh", "bash", "zsh"):
            flags = [arg.lower() for arg in args]
            if "-file" in flags or "-encodedcommand" in flags or "-enc" in flags:
                return True
            inline = next((i for i, f in enumerate(flags) if f in ("-command", "-c", "/c", "/k", "-lc")), None)
            if inline is not None:
                inner = " ".join(args[inline + 1:])
                # A shell can assign/capture a native result inside try, an
                # expression, or a pipeline. The executable needn't head a statement.
                if re.search(r"[={|;&$]", inner) and re.search(
                    r"\b(?:node(?:\.exe)?\b|(?:npm|pnpm|yarn)(?:\.cmd)?\s+(?:run\s+)?test\b|[^\s]+\.test\.[cm]?js\b)",
                    inner, re.I,
                ):
                    return True
                if _may_run_tests(inner, cwd, (*chain, program), conventional):
                    return True
            elif any(a.lower().endswith((".ps1", ".sh", ".bash", ".cmd", ".bat")) for a in args):
                return True
        elif program != "electron" and name.endswith((".ps1", ".sh", ".bash", ".cmd", ".bat")):
            return True
    return False


def _test_entry(entry: str, cwd: Path) -> bool:
    if re.search(r"(?:^|[/\\.])(?:tests?|specs?)(?:[/\\.]|$)", entry, re.I):
        return True
    try:
        with (cwd / entry).open("rb") as f:
            return b"node:test" in f.read(65536)
    except (OSError, ValueError):
        return False


def _package_test(program: str, args: list[str], cwd: Path, chain: tuple) -> bool:
    for flag in ("--prefix", "--dir", "-C", "--cwd"):
        if flag in args:
            index = args.index(flag)
            if index + 1 >= len(args):
                return False
            cwd = cwd / args[index + 1]
            args = args[:index] + args[index + 2:]
    words = [a for a in args if not a.startswith("-")]
    if not words:
        return False
    if words[0] in ("run", "run-script"):
        words = words[1:]
    elif program == "npm" and words[0] not in ("test", "t", "tst", "start"):
        return False
    if not words:
        return False
    script = words[0]
    if script in ("test", "t", "tst") or script.startswith("test:"):
        return True
    key = (cwd, script)
    if key in chain:
        return False
    try:
        with (cwd / "package.json").open("rb") as stream:
            document = json.loads(stream.read(262145))
        scripts = document.get("scripts") if isinstance(document, dict) else None
        body = scripts.get(script) if isinstance(scripts, dict) else None
    except (OSError, ValueError, RecursionError):
        return False
    return isinstance(body, str) and _may_run_tests(body, cwd, (*chain, key), script in ("dev", "start", "build"))


def test_events_path(result_path: Path) -> Path:
    return result_path.with_name(result_path.name + ".tests.jsonl")


def runner_env(env: dict[str, str], events_path: Path) -> dict[str, str]:
    child = enable_pytest_observer(node_test_env(env, events_path))
    if os.name == "nt":
        child["ELIRA_TEST_EXIT_WATCH"] = "1"
    return child


def remove_test_events(path: Path) -> None:
    for artifact in (path, path.with_name(path.name + ".runners"), *path.parent.glob(path.name + ".watch-*")):
        try:
            artifact.unlink(missing_ok=True)
        except OSError:
            pass


def job_test_fields(record: dict | None, *, activity: dict | None = None) -> dict:
    if not record:
        return {}
    fields = {k: record[k] for k in TEST_EXIT_FIELDS if k in record}
    progress = record.get("test_progress")
    if record.get("result_path"):
        result_path = Path(record["result_path"])
        if not progress:
            progress = read_test_progress(test_events_path(result_path))
        if activity is None:
            activity = read_tree_activity(result_path, str(record.get("job_id") or ""))
        if activity:
            fields["tree_activity"] = activity
    if progress:
        fields["test_progress"] = progress
    return fields


def include_test_receipt(result: dict, fields: dict) -> dict:
    """Make the same observation available to the model and to structured clients."""
    if not fields:
        return result
    progress = fields.get("test_progress") or {}
    lines = []
    running = result.get("status") == "running"
    for item in progress.get("current_tests", ()):
        if running:
            elapsed = max(0, int(time.time() - item["started_at_ms"] / 1000))
            lines.append(f"Выполняется тест: {item['name']} (PID {item['pid']}, {elapsed} с).")
        else:
            lines.append(f"Начался тест без сообщения о завершении: {item['name']} (PID {item['pid']}).")
    if running:
        others = progress.get("current_count", 0) - len(progress.get("current_tests", ()))
        if others > 0:
            lines.append(f"Других одновременно выполняющихся тестов: {others}.")
    pytest_outcomes = progress.get("pytest_outcomes")
    if progress.get("completed_count") is not None:
        observed = "проверок" if pytest_outcomes else "тел тестов"
        lines.append(f"Завершено наблюдаемых {observed}: {progress['completed_count']}, "
                     f"с исключением: {progress.get('failed_count', 0)}.")
    last = progress.get("last_completed")
    if last:
        lines.append(f"Последний завершившийся тест: {last['name']}.")
    failure = progress.get("first_failure")
    if failure:
        label = "Первая ошибка pytest" if failure.get("runner") == "pytest" else "Первая ошибка тела теста"
        if progress.get("partial"):
            label = "Ошибка в доступном фрагменте"
        where = failure.get("failure_file")
        location = f" ({where}:{failure['failure_line']})" if where and failure.get("failure_line") else ""
        lines.append(f"{label}: {failure['name']}{location} — {failure.get('message', '')}")
    if pytest_outcomes:
        lines.append("Исходы pytest: " + ", ".join(f"{status}={count}" for status, count in pytest_outcomes.items()) + ".")
    for other in progress.get("pytest_failures", ()):
        if other == failure:
            continue
        where = other.get("failure_file")
        location = f" ({where}:{other['failure_line']})" if where and other.get("failure_line") else ""
        lines.append(f"Ошибка pytest: {other['name']}{location} — {other.get('message', '')}")
    if pytest_outcomes:
        omitted = (pytest_outcomes.get("failed", 0) + pytest_outcomes.get("collection_error", 0)
                   - len(progress.get("pytest_failures", ())))
        if omitted > 0:
            lines.append(f"Других наблюдаемых ошибок pytest: {omitted}.")
    if progress.get("partial"):
        lines.append("Сведения о тестах неполные.")
    activity = fields.get("tree_activity")
    if activity:
        cpu = activity.get("observed_cpu_s")
        interval = activity.get("window_s")
        output = activity.get("output_bytes_delta")
        observations = []
        if cpu is not None:
            observations.append(f"наблюдаемые процессы использовали {cpu:.2f} с CPU")
        if output is not None:
            observations.append(f"в журнал добавлено {output} Б")
        if observations and interval is not None:
            lines.append(f"За {interval:.1f} с " + ", ".join(observations) + ".")
        if activity.get("window_basis") == "expired":
            lines.append("Предыдущий замер вышел за пределы истории. Показан сохранённый интервал.")
        top = activity.get("top_processes")
        if top:
            lines.append("Расход CPU по PID: " + ", ".join(
                f"{item['name']} (PID {item['pid']}) {item['cpu_s']:.2f} с" for item in top
            ) + ".")
        if activity.get("coverage") == "partial":
            lines.append("Измерения охватывают часть дерева процессов.")
        elif activity.get("coverage") == "unavailable":
            lines.append("Счётчики CPU дерева процессов недоступны.")
    if "test_exit_code" in fields:
        code = fields["test_exit_code"]
        lines.append(f"Код выхода тестового процесса: {code if code is not None else 'не подтверждён'}. "
                     f"Код выхода оболочки: {fields.get('shell_exit_code')}.")
    text = "\n".join([*lines, result.get("text", "")])
    return {**result, **fields, "text": text}
