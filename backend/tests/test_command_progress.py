from __future__ import annotations

import hashlib
import json
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.application.code_agent.command_progress import CommandProgress, command_digest


def _job(job_id: str, *, status: str = "completed", content: str = "rows=1416", **changes) -> dict:
    return {
        "action": "logs", "kind": "job", "job_id": job_id,
        "status": status, "exit_code": None if status == "running" else 0,
        "command_sha256": command_digest("python transform.py"),
        "cwd": "D:/work", "output_sha256": hashlib.sha256(content.encode()).hexdigest(),
        **changes,
    }


def test_repeated_completed_attempts_ignore_pid_wrappers_and_survive_resume() -> None:
    tracker = CommandProgress()
    first = _job("a", pid=123, text="pid=123 age=1s rows=1416")
    assert tracker.observe("run_server", {}, first, epoch=7) is None
    tracker = CommandProgress.from_snapshot(json.loads(json.dumps(tracker.snapshot())))
    # Polling the terminal job is still observation, including after Resume.
    assert tracker.observe("run_server", {}, first, epoch=7) is None
    assert tracker.observe("run_server", {}, _job("b", pid=789, text="pid=789 age=2s rows=1416"), epoch=7) is None
    hint = tracker.observe("run_server", {}, _job("c"), epoch=7)
    assert hint is not None and "exit=0" in hint
    assert "3 отдельных запуска" in hint
    # The same diagnostic is not injected on every subsequent tool call.
    assert tracker.observe("run_server", {}, _job("d"), epoch=7) is None
    assert tracker.observe("run_server", {}, first, epoch=7) is None


def test_live_polling_new_output_and_terminal_transition_are_not_retries() -> None:
    tracker = CommandProgress()
    assert tracker.observe("run_server", {}, _job("a", status="running")) is None
    assert tracker.observe("run_server", {}, _job("a", status="running")) is None
    assert tracker.observe("run_server", {}, _job("a", status="running", content="rows=354")) is None
    assert tracker.observe("run_server", {}, _job("a", content="rows=354")) is None
    assert tracker.observe("run_server", {}, _job("a", content="rows=354")) is None
    # New actual output is information, even if the command is unchanged.
    assert tracker.observe("run_server", {}, _job("b", content="rows=355")) is None
    assert tracker.observe("run_server", {}, _job("c", content="rows=355")) is None
    assert tracker.observe("run_server", {}, _job("d", content="rows=355")) is not None


def test_active_recovery_context_survives_resume_until_result_or_epoch_changes() -> None:
    tracker = CommandProgress()
    assert tracker.observe("run_server", {}, _job("a"), epoch=7) is None
    assert tracker.observe("run_server", {}, _job("b"), epoch=7) is None
    hint = tracker.observe("run_server", {}, _job("c"), epoch=7)
    assert hint and tracker.context() == hint
    tracker = CommandProgress.from_snapshot(json.loads(json.dumps(tracker.snapshot())))
    assert tracker.context() == hint
    assert tracker.observe("run_server", {}, _job("b"), epoch=7) is None
    assert tracker.observe("run_server", {}, _job("c"), epoch=7) is None
    assert tracker.context() == hint
    assert tracker.observe("run_server", {}, _job("d", content="rows=270"), epoch=7) is None
    assert tracker.context() == ""
    assert tracker.observe("run_server", {}, _job("e", content="rows=270"), epoch=7) is None
    assert tracker.observe("run_server", {}, _job("f", content="rows=270"), epoch=7)
    assert tracker.context()
    # Epoch synchronization on a non-command observation also retires advice.
    assert tracker.observe("write_file", {}, {}, epoch=8) is None
    assert tracker.context() == ""
    assert CommandProgress.from_snapshot(json.loads(json.dumps(tracker.snapshot()))).context() == ""


def test_input_code_epoch_and_working_directory_separate_attempts() -> None:
    tracker = CommandProgress()
    assert tracker.observe("run_server", {}, _job("a"), epoch="input-v1") is None
    assert tracker.observe("run_server", {}, _job("b"), epoch="input-v2") is None
    assert tracker.observe("run_server", {}, _job("c", cwd="D:/other"), epoch="input-v2") is None
    # A job started before a mutation cannot prove the new input/code version.
    assert tracker.observe("run_server", {}, _job("old", status="running"), epoch="input-v2") is None
    assert tracker.observe("run_server", {}, _job("old"), epoch="input-v3") is None
    assert tracker.observe("run_server", {}, _job("new"), epoch="input-v3") is None
    assert tracker.observe("run_server", {}, _job("again"), epoch="input-v3") is None
    assert tracker.observe("run_server", {}, _job("third"), epoch="input-v3") is not None


def test_commands_business_numbers_and_terminal_states_remain_distinct() -> None:
    tracker = CommandProgress()
    assert tracker.observe("run_server", {}, _job("a", status="failed", exit_code=2)) is None
    assert tracker.observe("run_server", {}, _job("b")) is None
    assert tracker.observe("run_server", {}, _job("c", command_sha256=command_digest("python transform.py --week 2"))) is None
    assert tracker.observe("run_server", {}, _job("d", content="rows=1417")) is None
    assert command_digest("", argv=["python", "-c", "print(1)"]) != command_digest("", argv=["python", "-c", "print(2)"])


def test_incomplete_or_rejected_receipts_are_not_inferred_from_text() -> None:
    tracker = CommandProgress()
    assert tracker.observe("run_server", {}, _job("a"), execution_status="blocked") is None
    incomplete = _job("a", output_sha256=None, text="False ERROR exit=0")
    assert tracker.observe("run_server", {}, incomplete) is None
    # A later poll can provide a sealed log after the writer finishes flushing.
    assert tracker.observe("run_server", {}, _job("a")) is None
    assert tracker.observe("run_server", {}, _job("b")) is None
    assert tracker.observe("run_server", {}, _job("c")) is not None
    restored = CommandProgress.from_snapshot({"version": 1, "results": ["invalid"], "attempts": False})
    assert restored.observe("run_server", {}, _job("a")) is None


def test_call_warning_and_answer_only_ignore_changed_results_and_code_epochs() -> None:
    tracker = CommandProgress()
    args = {"queries": ["nginx 1.27 changes"]}
    for index in range(4):
        assert tracker.before_dispatch("web_search", args, cwd="D:/work", epoch=index) is None
        hint = tracker.observe("web_search", args, {"ok": True, "text": str(index)},
                               cwd="D:/work", epoch=index)
        assert bool(hint) == (index == 2)
        if hint:
            assert "3 раза" in hint and "измени запрос/способ" in hint
    tracker = CommandProgress.from_snapshot(json.loads(json.dumps(tracker.snapshot())))
    recovery = tracker.before_dispatch("web_search", args, cwd="D:/work", epoch=10)
    # John 2026-10-12: the limit steers — no "blocked" end, the model answers.
    assert recovery["status"] == "answer_only" and recovery["consecutive_calls"] == 5
    assert recovery["business_outcome"] == "not_assessed"
    assert "Ответь пользователю" in recovery["text"]
    assert "Задача не завершена" not in recovery["text"] and "blocked" not in recovery["text"]
    assert tracker.before_dispatch("web_search", {"queries": ["different"]}, cwd="D:/work") is None
    tracker.apply_user_clarification()
    assert tracker.before_dispatch("web_search", args, cwd="D:/work") is None


@pytest.mark.parametrize("name, args", [
    ("run_bash", {"command": "python admin.py ssh --input plex_query.json --workspace ."}),
    ("read_file", {"path": "state.txt"}),
    ("capability_load", {"group": "project"}),
    ("ask_user", {"question": "Как продолжить?"}),
    ("playwright__browser_snapshot", {}),
])
def test_non_web_tools_are_never_counted_or_refused(name, args) -> None:
    # The Plex run 2026-10-12: one skill command line with a rewritten --input
    # file is six different SSH scripts, not six repeats.
    tracker = CommandProgress()
    for _ in range(12):
        assert tracker.before_dispatch(name, args, cwd="D:/work") is None
        assert tracker.observe(name, args, {"ok": True, "text": "same"}) is None
    assert tracker.snapshot()["calls"] == {}
    assert tracker.context() == ""


def test_total_call_count_spans_intervening_tools_and_resume() -> None:
    tracker = CommandProgress()
    args = {"url": "https://nginx.org/en/CHANGES"}
    for index in range(5):
        assert tracker.before_dispatch("web_fetch", args, cwd="D:/work") is None
        tracker.observe("web_fetch", args, {"ok": True, "text": str(index)})
        assert tracker.before_dispatch("web_search", {"queries": [f"q{index}"]}, cwd="D:/work") is None
        tracker.observe("web_search", {"queries": [f"q{index}"]}, {"text": "new"})
        tracker = CommandProgress.from_snapshot(json.loads(json.dumps(tracker.snapshot())))
    recovery = tracker.before_dispatch("web_fetch", args, cwd="D:/work")
    assert recovery["status"] == "answer_only" and recovery["call_count"] == 6
    assert recovery["consecutive_calls"] == 1 and not recovery["alternating_cycle"]


def test_alternating_web_calls_use_the_same_counter() -> None:
    tracker = CommandProgress()
    cycle = [("web_search", {"queries": ["a"]}), ("web_fetch", {"url": "https://example.org"})]
    for index in range(5):
        name, args = cycle[index % 2]
        assert tracker.before_dispatch(name, args, cwd="D:/work") is None
        tracker.observe(name, args, {"ok": True})
    name, args = cycle[1]
    recovery = tracker.before_dispatch(name, args, cwd="D:/work")
    assert recovery["status"] == "answer_only" and recovery["alternating_cycle"]
    assert recovery["call_count"] == 3


def test_kernel_failed_process_repeats_but_rejected_receipts_do_not_count(tmp_path: Path) -> None:
    from app.application.agent_kernel import executor
    from app.application.code_agent.tools import _run

    command = f'"{sys.executable}" -c "import sys; print(1416); sys.exit(2)"'
    request = executor.ToolExecutionRequest(
        run_id="command-progress-failure", agent_id="code_agent", project_scope_id="",
        tool_name="run_bash", args={"command": command}, source="code_agent",
        permission_mode="bypass",
    )
    tracker = CommandProgress()
    with mock.patch("app.application.tool_registry.runtime.get_tool", return_value=None), \
            mock.patch.object(executor, "_emit_executed"):
        first = executor.execute_tool(request, lambda _name, args: _run.tool_run_bash(tmp_path, **args))
        assert first.status == "error" and first.output["exit_code"] == 2
        for status in ("rejected", "waiting_approval", "cancelled"):
            assert tracker.observe("run_bash", request.args, first.output, execution_status=status) is None
        assert tracker.snapshot()["results"] == {}
        assert tracker.observe("run_bash", request.args, first.output, execution_status=first.status) is None

        second = executor.execute_tool(request, lambda _name, args: _run.tool_run_bash(tmp_path, **args))
        assert tracker.observe("run_bash", request.args, second.output, execution_status=second.status) is None
        third = executor.execute_tool(request, lambda _name, args: _run.tool_run_bash(tmp_path, **args))
        hint = tracker.observe("run_bash", request.args, third.output, execution_status=third.status)
        assert hint is not None and "exit=2" in hint and "3 отдельных запуска" in hint


def test_real_command_and_durable_background_job_produce_stable_observations(tmp_path: Path) -> None:
    from app.application.code_agent.tools import _background_jobs, _run

    command = f'"{sys.executable}" -c "print(1416)"'
    direct = _run.tool_run_bash(tmp_path, command=command)
    assert direct["exit_code"] == 0
    assert direct["cwd"] == str(tmp_path.resolve())
    assert direct["command_sha256"] == command_digest(command)
    tracker = CommandProgress()
    assert tracker.observe("run_bash", {"command": command}, direct) is None
    assert tracker.observe("run_bash", {"command": command}, _run.tool_run_bash(tmp_path, command=command)) is None
    assert tracker.observe("run_bash", {"command": command}, _run.tool_run_bash(tmp_path, command=command)) is not None

    argv = [sys.executable, "-c", "print(1416)"]
    with mock.patch.object(_background_jobs, "_state_dir", return_value=tmp_path / "jobs"):
        results = []
        for index in range(3):
            started = _run.start_background_argv_job(tmp_path, argv=argv, display_command="python probe")
            assert started["command_sha256"] == command_digest("python probe", argv=argv)
            result = started
            deadline = time.monotonic() + 10
            while result["status"] == "running" and time.monotonic() < deadline:
                time.sleep(0.05)
                result = _run.tool_run_server(tmp_path, action="logs", kind="job", pid=started["pid"])
            assert result["status"] == "completed", result
            assert result["output_sha256"] == hashlib.sha256(Path(result["log_path"]).read_bytes()).hexdigest()
            results.append(result)
        assert results[0]["job_id"] != results[1]["job_id"]
        assert results[0]["command_sha256"] == results[1]["command_sha256"]
        assert results[0]["output_sha256"] == results[1]["output_sha256"]
        assert tracker.observe("run_server", {}, results[0]) is None
        assert tracker.observe("run_server", {}, results[1]) is None
        assert tracker.observe("run_server", {}, results[2]) is not None
        # Recovered handle obtains command/cwd identity from the existing journal.
        with _run._SERVERS_LOCK:
            for result in results:
                _run._LIVE_SERVERS.pop(result["pid"], None)
        _run.recover_background_jobs()
        recovered = _run.tool_run_server(tmp_path, action="logs", kind="job", pid=results[1]["pid"])
        assert recovered["command_sha256"] == results[1]["command_sha256"]
        assert recovered["cwd"] == str(tmp_path.resolve())
        with _run._SERVERS_LOCK:
            for result in results:
                _run._LIVE_SERVERS.pop(result["pid"], None)


def _search_output(text: str = "Found 3 results across 4 parallel queries") -> dict:
    return {"ok": True, "text": text, "sources": []}


def test_web_call_identity_ignores_key_order_only() -> None:
    tracker = CommandProgress()
    variants = [
        {"queries": ["a  b"], "mode": "quick"},
        {"mode": "quick", "queries": ["a  b"]},
        {"queries": ["a  b"], "mode": "quick"},
    ]
    for index, args in enumerate(variants):
        assert tracker.before_dispatch("web_search", args, cwd="D:/work") is None
        hint = tracker.observe("web_search", args, {"error": "dispatch"}, execution_status="error")
        assert bool(hint) == (index == 2)
    assert list(tracker.snapshot()["calls"].values()) == [3]
    # Spaces inside the query are data: a different query is a different call.
    assert tracker.before_dispatch("web_search", {"queries": ["a b"], "mode": "quick"}, cwd="D:/work") is None
    assert len(tracker.snapshot()["calls"]) == 2


def test_command_result_hash_ignores_nested_skill_receipt_metadata() -> None:
    tracker = CommandProgress()
    args = {"command": "python web.py fetch --url https://example.org"}
    for index in range(3):
        stdout = json.dumps({"ok": False, "record_path": f"result-{index}.json",
                             "record_sha256": str(index), "started_at": index,
                             "result": {"finished_at": index, "message": "unreachable"}})
        result = {"exit_code": 1, "stdout": stdout, "stderr": "",
                  "output_sha256": hashlib.sha256(stdout.encode()).hexdigest()}
        hint = tracker.observe("run_bash", args, result, cwd="D:/work", execution_status="error")
        assert bool(hint) == (index == 2)
    assert next(iter(tracker.snapshot()["results"].values()))["count"] == 3
    # Actual new data changes the result evidence, even though call limits do not reset.
    assert tracker.observe("run_bash", args,
                           {"exit_code": 1, "stdout": '{"result": "different"}', "stderr": ""},
                           cwd="D:/work", execution_status="error") is None
    assert next(iter(tracker.snapshot()["results"].values()))["count"] == 1


@pytest.mark.parametrize("snapshot", [
    {"version": {}}, {"version": True},
    {"version": 2, "calls": {"x": True}, "sequence": [{}], "call_notice": {"key": [], "text": "bad"}},
])
def test_malformed_call_snapshots_are_discarded(snapshot) -> None:
    tracker = CommandProgress.from_snapshot(snapshot)
    assert tracker.snapshot()["calls"] == {} and tracker.context() == ""


PROBE = {"command": "python -c \"import summary; print(summary.run('in.log', 'out.csv'))\""}


def _ran(tracker: CommandProgress, args: dict, stdout: str, *, exit_code: int = 0, epoch: int = 0) -> dict | None:
    """One executed run_bash call: asked, run, observed. Returns what the tracker said before the run."""
    held = tracker.before_dispatch("run_bash", args, cwd="D:/work", epoch=epoch)
    if held is None:
        tracker.observe("run_bash", args, {"ok": exit_code == 0, "exit_code": exit_code, "stdout": stdout, "stderr": ""},
                        execution_status="ok" if exit_code == 0 else "error", epoch=epoch, cwd="D:/work")
    return held


def test_a_command_repeated_with_the_same_result_is_turned_elsewhere_not_stopped() -> None:
    # Run 95fbb32d (installed Elira, 2026-11-12): one probe 218 times in a row, the same output, nine minutes.
    # John: not a stop of the task — look elsewhere; if that does not help, answer with what there is.
    tracker = CommandProgress()
    assert [_ran(tracker, PROBE, "0\nhour,error,warn\n") for _ in range(5)] == [None] * 5     # five real runs
    turned = [_ran(tracker, PROBE, "0\nhour,error,warn\n") for _ in range(3)]
    assert [item["status"] for item in turned] == ["redirected"] * 3
    assert "hour,error,warn" in turned[0]["text"] and "другую сторону" in turned[0]["text"]  # the earlier output is given
    last = _ran(tracker, PROBE, "0\nhour,error,warn\n")
    assert last["status"] == "answer_only" and last["reason"] == "repeated_command_result"
    assert "Не называй сделанным" in last["text"]


def test_any_other_step_or_change_lets_the_same_command_run_again() -> None:
    tracker = CommandProgress()
    for _ in range(5):
        assert _ran(tracker, PROBE, "same") is None
    assert _ran(tracker, PROBE, "same")["status"] == "redirected"
    tracker.observe("read_file", {"path": "summary.py"}, {"ok": True, "text": "code"})       # she looked elsewhere
    assert _ran(tracker, PROBE, "same") is None                                              # the command runs again
    for _ in range(4):
        assert _ran(tracker, PROBE, "same") is None
    assert _ran(tracker, PROBE, "same")["status"] == "redirected"
    assert _ran(tracker, PROBE, "same", epoch=1) is None                                     # a file was changed: a new state
    other = {"command": "python summary.py --selftest"}
    for _ in range(4):                                                                       # a new streak: five runs in all
        assert _ran(tracker, PROBE, "same", epoch=1) is None
    assert _ran(tracker, other, "ok", epoch=1) is None                                       # another command is never held
    assert _ran(tracker, PROBE, "same", epoch=1) is None                                     # and it ends the streak


def test_a_command_whose_result_changes_is_never_held() -> None:
    # The Plex run 2026-10-12: one command line with a rewritten --input file — six different scripts.
    tracker = CommandProgress()
    plex = {"command": "python admin.py ssh --input plex_query.json --workspace ."}
    held = []
    for number in range(12):
        tracker.observe("write_file", {"path": "plex_query.json", "content": f'{{"query": {number}}}'},
                        {"ok": True, "text": "written"}, epoch=number, cwd="D:/work")     # the input is rewritten
        held.append(_ran(tracker, plex, f"sessions={number}", epoch=number))
    assert held == [None] * 12
    installer = {"command": "powershell -c \"(Get-Service DrWebSvc).Status\""}
    states = ["Missing", "Installing", "StartPending", "Stopped", "Running", "Missing", "Installing", "Running"]
    assert [_ran(tracker, installer, state) for state in states] == [None] * 8          # its words change


def test_the_same_result_up_to_numbers_is_the_same_result() -> None:
    # 2026-11-18, proposed to John: a clock, a run label or a drifting counter is not a new result.
    tracker = CommandProgress()
    waiting = {"command": "ping -n 1 192.168.88.10"}
    held = [_ran(tracker, waiting, f"Reply from 192.168.88.10: time={number}ms") for number in range(7)]
    assert held[:5] == [None] * 5 and held[5]["status"] == "redirected" and "по сути" in held[5]["text"]
    labelled = [{"command": f"python probe.py --label run={number}"} for number in range(6)]
    tracker = CommandProgress()
    held = [_ran(tracker, args, f"run={index}\nnow=2026-11-17T23:5{index}:00\nfree_mb=5327{index}")
            for index, args in enumerate(labelled)]
    assert held[:5] == [None] * 5 and held[5]["status"] == "redirected"


def _pc(tracker: CommandProgress, script: str, output: str, *, ok: bool = True, exit_code: int = 0,
        epoch: str = "0:0") -> dict | None:
    """One executed ssh_run_ps call of a PC chat, shaped as the Helpnet provider returns it."""
    args = {"script": script}
    held = tracker.before_dispatch("ssh_run_ps", args, cwd="D:/pc", epoch=epoch)
    if held is None:
        text = json.dumps({"hostname": "PC-A", "exit_code": exit_code, "output": output, "ps_errors": []},
                          ensure_ascii=False)
        tracker.observe("ssh_run_ps", args, {"ok": ok, "text": text, "exit_code": exit_code, "touched_host": "PC-A"},
                        execution_status="ok" if ok else "error", epoch=epoch, cwd="D:/pc")
    return held


def test_a_pc_command_repeated_with_the_same_result_is_turned_elsewhere() -> None:
    tracker = CommandProgress()
    script = "'now='+(Get-Date).ToString('s'); Get-WinEvent -FilterHashtable @{LogName='System';Id=41} -MaxEvents 5"
    assert [_pc(tracker, script, f"now=2026-11-17T23:5{n}:00\r\nno events\r\n") for n in range(5)] == [None] * 5
    held = _pc(tracker, script, "now=2026-11-17T23:59:00\r\nno events\r\n")
    assert held["status"] == "redirected" and held["reason"] == "repeated_command_result"
    assert "no events" in held["text"] and "другую сторону" in held["text"] and '"hostname"' not in held["text"]
    tracker.observe("todo_update", {"updates": []}, {"ok": True, "text": "checklist"})          # another step
    assert _pc(tracker, script, "now=2026-11-17T23:59:30\r\nno events\r\n") is None             # runs again
    assert _pc(tracker, script, "now=2026-11-18T00:00:00\r\nno events\r\n", epoch="1:0") is None  # a new state


def test_different_pc_scripts_or_changed_pc_output_are_never_held() -> None:
    tracker = CommandProgress()
    scripts = ["Get-Service WinDefend", "Get-MpComputerStatus", "Get-ScheduledTask", "Get-CimInstance Win32_Service",
               "Get-NetTCPConnection -State Listen", "Get-ChildItem $env:TEMP", "Get-Process", "Get-HotFix"]
    assert [_pc(tracker, script, "done\r\n") for script in scripts] == [None] * 8                # other scripts
    poll = "(Get-Service DrWebSvc -EA 0).Status"
    states = ["", "StartPending", "Running", "Stopped", "Running", "StartPending", "Running"]
    assert [_pc(tracker, poll, state) for state in states] == [None] * 7                         # words change


def test_a_failing_pc_command_is_held_after_three() -> None:
    tracker = CommandProgress()
    script = "schtasks /query /tn \\Helpnet\\Probe"
    failing = [_pc(tracker, script, "ERROR: The system cannot find the file specified.", ok=False, exit_code=1)
               for _ in range(4)]
    assert failing[:3] == [None] * 3 and failing[3]["status"] == "redirected" and "exit=1" in failing[3]["text"]


def test_the_same_error_three_times_in_a_row_is_enough() -> None:
    tracker = CommandProgress()
    failing = {"command": "python summary.py --selftest"}
    assert [_ran(tracker, failing, "", exit_code=1) for _ in range(3)] == [None] * 3
    held = _ran(tracker, failing, "", exit_code=1)
    assert held["status"] == "redirected" and "exit=1" in held["text"]
    assert _ran(tracker, {"command": "type summary.py"}, "def run(): ...") is None            # another step
    assert _ran(tracker, failing, "", exit_code=1) is None                                    # may be needed again


PC_RUNS = {run["run_id"][:8]: run for run in json.loads(
    (Path(__file__).parent / "fixtures" / "pc_command_repeats_20261117.json").read_text(encoding="utf-8"))["runs"]}


def _replay(run: dict) -> list[tuple[int, str]]:
    """The journaled calls of a PC chat, fed in order; a held call is not run, the next journaled call comes anyway."""
    tracker = CommandProgress()
    held = []
    for call in run["calls"]:
        recovery = tracker.before_dispatch(call["tool"], call["arguments"], cwd="D:/pc", epoch="0:0")
        if recovery is not None:
            held.append((call["step"], recovery["status"]))
            if recovery["status"] == "answer_only":
                break                                    # the next turn has no tools: the model answers
            continue
        output = {"ok": call["ok"], "text": call["text"]}
        if call["exit_code"] is not None:
            output["exit_code"] = call["exit_code"]
        tracker.observe(call["tool"], call["arguments"], output, execution_status="ok" if call["ok"] else "error",
                        epoch="0:0", cwd="D:/pc")
    return held


@pytest.mark.parametrize("run_id, held", [
    # «Майнер вернулся»: one script 18 times, only now=<clock> differs; the kernel note of step 25 starts it anew.
    ("7ce20c48", [(31, "redirected"), (32, "redirected"), (33, "redirected"), (34, "answer_only")]),
    # «Тормозит»: one script with the label 'run=slowNN', 64 times; the output echoes the label, cpu_s drifts.
    ("96338956", [(16, "redirected"), (17, "redirected"), (18, "redirected"), (19, "answer_only")]),
    # «Антивирус не ставится»: «final summary v2…v9», free_mb drifts; v8 changes a line and runs, so does v9.
    ("77aba8ef", [(41, "redirected")]),
    # «Синий экран»: one script, the very same output eight times.
    ("47ee2d3a", [(33, "redirected"), (34, "redirected"), (35, "redirected")]),
])
def test_pc_chat_loops_of_17_11_are_turned_elsewhere(run_id, held) -> None:
    # Test stands 17.11.2026 (bypass): ssh_run_ps went on until the runs were cancelled — the rule saw only run_bash
    # and compared outputs byte by byte. The same script with the same output up to numbers is held after five.
    assert _replay(PC_RUNS[run_id]) == held


def test_the_same_provider_failure_is_held_after_three() -> None:
    # Run e6a993e3, 11.11.2026: «Не удалось прочитать диагностику ПК» 176 times in a row — the script never reached
    # the PC, so there was no exit code to compare. The same error three times in a row is enough here too.
    tracker = CommandProgress()
    args = {"script": "schtasks /query /tn \\Helpnet-Maintenance /v /fo list"}
    failure = {"ok": False, "error": "provider_exception", "text": "ERROR: Не удалось прочитать диагностику ПК."}
    held = []
    for _ in range(4):
        held.append(tracker.before_dispatch("ssh_run_ps", args, cwd="D:/pc", epoch="0:0"))
        if held[-1] is None:
            tracker.observe("ssh_run_ps", args, dict(failure), execution_status="error", epoch="0:0", cwd="D:/pc")
    assert held[:3] == [None] * 3 and held[3]["status"] == "redirected"
    assert "Не удалось прочитать диагностику ПК" in held[3]["text"] and "exit=None" not in held[3]["text"]
    refused = {"ok": False, "error": "helpnet_scope", "text": "SSH-цель и учётные данные определяются сервером."}
    tracker = CommandProgress()
    for _ in range(6):                                                   # a rejected call is not a command run
        assert tracker.before_dispatch("ssh_run_ps", args, cwd="D:/pc") is None
        tracker.observe("ssh_run_ps", args, dict(refused), execution_status="rejected", cwd="D:/pc")
