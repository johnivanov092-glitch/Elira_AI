"""Live node:test cases must be visible even when the wrapper captures all output."""
import json
import os
import shutil
import subprocess
import time

import pytest

from app.application.code_agent.tools._node_test_progress import node_test_env, read_test_progress


@pytest.fixture(scope="module")
def node():
    executable = shutil.which("node")
    if not executable:
        pytest.skip("Node.js is unavailable")
    capability = subprocess.run(
        [executable, "-p", "typeof require('node:module').registerHooks"],
        capture_output=True, text=True, timeout=10, check=True,
    )
    if capability.stdout.strip() != "function":
        pytest.skip("This Node.js does not expose synchronous module hooks")
    return executable


@pytest.mark.parametrize("entry", ["direct", "cli", "npm"])
def test_synchronous_case_visible_before_it_finishes(node, entry, tmp_path):
    fixture = tmp_path / "cases.mjs"
    fixture.write_text(
        "import test from 'node:test';\n"
        "import {existsSync} from 'node:fs';\n"
        "test('previous case', () => {});\n"
        "test('выбор Луны', () => {\n"
        "  const deadline = Date.now() + 15000;\n"
        "  const a = new Int32Array(new SharedArrayBuffer(4));\n"
        "  while (!existsSync('finish') && Date.now() < deadline) Atomics.wait(a, 0, 0, 20);\n"
        "  throw Error('wrong selection');\n"
        "});\n", encoding="utf-8",
    )
    argv = [node, fixture.name]
    if entry == "cli":
        argv.insert(1, "--test")
    elif entry == "npm":
        npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
        if not npm:
            pytest.skip("npm is unavailable")
        (tmp_path / "package.json").write_text(
            json.dumps({"private": True, "scripts": {"test": "node cases.mjs"}}), encoding="utf-8",
        )
        argv = [npm, "--silent", "test"]
    events = tmp_path / "наблюдение с пробелами.jsonl"
    env = node_test_env({**os.environ, "NODE_OPTIONS": "--no-warnings"}, events)
    proc = subprocess.Popen(argv, cwd=tmp_path, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    with proc:
        try:
            until = time.monotonic() + 12
            while time.monotonic() < until and proc.poll() is None:
                status = read_test_progress(events)
                if [c["name"] for c in status.get("current_tests", [])] == ["выбор Луны"]:
                    break
                time.sleep(.03)
            else:
                pytest.fail(f"{entry}: no live name (exit={proc.poll()}, progress={read_test_progress(events)})")
            assert status["last_completed"]["name"] == "previous case"
            assert (status["completed_count"], status["failed_count"]) == (1, 0)
            assert status["current_tests"][0]["file"] == str(fixture)
            assert not status["first_failure"]
        finally:
            (tmp_path / "finish").touch()
            stdout, _ = proc.communicate(timeout=20)
    assert proc.returncode == 1 and b"wrong selection" in stdout
    final = read_test_progress(events)
    assert final["current_count"] == 0
    assert (final["completed_count"], final["failed_count"]) == (2, 1)
    assert final["first_failure"]["message"] == "wrong selection"
    assert final["last_completed"]["name"] == "выбор Луны"
    lifecycle = [json.loads(line) for line in events.with_suffix(".jsonl.runners").read_bytes().splitlines()]
    assert [ev["kind"] for ev in lifecycle] == ["runner_start", "runner_exit"]
    assert lifecycle[0]["pid"] == lifecycle[1]["pid"]
    assert lifecycle[1]["exit_code"] == 1


def test_named_non_test_script_preserves_output_and_exit(node, tmp_path):
    fixture = tmp_path / "unrelated.test.cjs"
    fixture.write_text(
        "const { mock } = require('node:test'); console.log('ordinary'); process.exitCode = 7;",
        encoding="utf-8",
    )
    events = tmp_path / "events"
    env = node_test_env({**os.environ, "NODE_OPTIONS": "--no-warnings"}, events)
    assert "--no-warnings" in env["NODE_OPTIONS"] and env == node_test_env(env, events)
    proc = subprocess.run([node, str(fixture)], env=env, capture_output=True, text=True, timeout=10)
    assert (proc.returncode, proc.stdout.strip(), proc.stderr) == (7, "ordinary", "")
    assert not events.exists() and not (tmp_path / "events.runners").exists()


def test_concurrent_cases_corrupt_and_partial_records(tmp_path):
    events = tmp_path / "events"
    def record(kind, pid, number, **fields):
        return json.dumps({"kind": kind, "pid": pid, "id": number, "at_ms": 1234, **fields}).encode() + b"\n"
    events.write_bytes(
        b"[]" + b" " * 18000 + b"\n" + b"broken bytes \xff\n" +
        record("test_start", 99, 1, name="first") + record("test_start", 100, 1, name="second") +
        record("test_start", 100, 2, name="third") + record("test_finish", 100, 1, message="first failure") +
        record("test_finish", 100, 2, message="later failure") + b'{"kind":',
    )
    status = read_test_progress(events)
    assert [c["name"] for c in status["current_tests"]] == ["first"]
    assert status["last_completed"]["name"] == "third"
    assert status["first_failure"]["message"] == "first failure"


def test_giant_names_files_and_messages_have_bounded_display(tmp_path):
    events = tmp_path / "events"
    records = []
    for num in range(1, 30):
        records.append({"kind": "test_start", "pid": 123, "id": num, "at_ms": num,
                        "name": "x" * 2300, "file": "f" * 3200})
    records.append({"kind": "test_finish", "pid": 123, "id": 1, "at_ms": 37, "message": "y" * 13000})
    events.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    snapshot = read_test_progress(events)
    assert snapshot["current_count"] == 28 and len(snapshot["current_tests"]) == 16
    assert all(len(row["name"]) == 512 and len(row["file"]) == 1024 for row in snapshot["current_tests"])
    assert len(snapshot["first_failure"]["message"]) == 1024


def test_gui_actions_attach_only_to_the_matching_completed_pytest_case(tmp_path):
    events = tmp_path / "events"
    name = "tests/test_preview.py::test_layout"
    canvas = {"action": "Разложить", "result_kind": "canvas", "result": "canvas"}
    text = {"action": "Открыть", "result_kind": "text", "result": "Проект открыт\nРезерв: 1"}
    records = [
        {"kind": "test_start", "pid": 1, "id": 1, "at_ms": 100, "runner": "pytest",
         "name": name, "gui_actions": [canvas]},
        {"kind": "test_start", "pid": 2, "id": 1, "at_ms": 101, "runner": "pytest", "name": name},
        {"kind": "test_finish", "pid": 3, "id": 1, "at_ms": 102,
         "name": name, "status": "passed", "gui_actions": [canvas]},
        {"kind": "test_finish", "pid": 1, "id": 1, "at_ms": 103,
         "name": "tests/test_preview.py::test_other", "status": "passed", "gui_actions": [canvas]},
        {"kind": "test_finish", "pid": 2, "id": 1, "at_ms": 104, "name": name, "status": "passed",
         "gui_actions": [
             canvas, text, {**canvas, "action": " "}, {**canvas, "action": "c" * 257},
             {**canvas, "result": True}, {**text, "result": "r" * 513},
             {**text, "result": "Скрыто\x00"}, {**canvas, "extra": "action echo"},
         ]},
        {"kind": "test_start", "pid": 2, "id": 2, "at_ms": 105, "runner": "pytest", "name": name},
        {"kind": "test_finish", "pid": 2, "id": 2, "at_ms": 106, "name": name, "status": "failed",
         "phase": "call", "message": "Подпись обрезана", "gui_actions": [text] * 9},
    ]
    events.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in records), encoding="utf-8")
    status = read_test_progress(events)

    assert status["pytest_outcomes"] == {"passed": 2, "failed": 1}
    first, proven, failed = status["pytest_cases"]
    assert first["pid"] == 1 and "gui_actions" not in first
    assert proven["pid"] == 2 and proven["started_at_ms"] == 101
    assert proven["gui_actions"] == [canvas, text]
    assert "gui_actions" not in failed and failed["message"] == "Подпись обрезана"
