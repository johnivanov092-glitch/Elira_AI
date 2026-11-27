"""Bounded CPU/output windows and OS-confirmed child exits of durable jobs."""
import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from app.application.code_agent.tools import _process_activity as activity


def test_measured_window_removes_old_cpu_and_preserves_unknown_output():
    window = activity._Window(0, 8)
    proc = (41, 10, "node.exe")
    window.add(1.5, 11, {proc: 20_000_000}, "sampled", ())
    window.add(15.1, 13, {proc: 70_000_000}, "sampled", ())
    report = window.add(31.6, 21, {proc: 50_000_000}, "sampled", ())
    assert report["window_s"] == 30.1
    assert report["observed_cpu_s"] == 12
    assert report["output_bytes_delta"] == 10
    assert report["top_processes"] == [{"pid": 41, "name": "node.exe", "cpu_s": 12}]
    partial = window.add(33, 2, {}, "unavailable", ())
    assert partial["coverage"] == "partial"
    assert partial["output_bytes_delta"] is None
    unknown = window.add(64, 2, {}, "unavailable", ())
    assert unknown["coverage"] == "unavailable"
    assert unknown["observed_cpu_s"] is None


def test_invalid_foreign_and_oversized_sidecar_is_ignored(tmp_path):
    result_path = tmp_path / "job.result.json"
    activity_file = activity.activity_path(result_path)
    row = activity._Window(0, 0).add(2, 0, {}, "unavailable", ())
    payload = {"job_id": "job", "tree_activity": row}
    activity_file.write_text(json.dumps(payload))
    assert activity.read_tree_activity(result_path, "job") == row
    assert activity.read_tree_activity(result_path, "another_job") == {}
    for field, value in [("sample_seq", True), ("window_s", "soon"), ("sampled_at", float("nan")),
                         ("top_processes", ["a"]), ("child_exits", [{"seq": 20}])]:
        activity_file.write_text(json.dumps({**payload, "tree_activity": {**row, field: value}}))
        assert not activity.read_tree_activity(result_path, "job"), field
    activity_file.write_text(json.dumps(payload) + " " * 65536)
    assert activity.read_tree_activity(result_path, "job") == {}


def test_cursor_uses_actual_interval_and_stderr_even_while_open(tmp_path):
    result_path = tmp_path / "job.result.json"
    log = tmp_path / "console.log"
    log.touch()
    window = activity._Window(100, activity._log_size(log))
    child = (42, 31, "node.exe")
    window.add(114, 0, {child: 60_000_000}, "sampled", ())
    with log.with_suffix(".stderr").open("wb") as stderr:
        stderr.write(b"error")
        stderr.flush()
        row = window.add(117, activity._log_size(log), {child: 10_000_000}, "sampled", ())
    sidecar = activity.activity_path(result_path)
    sidecar.write_text(json.dumps({"job_id": "job", "tree_activity": row, "spans": window.spans()}))
    delta = activity.read_tree_activity(result_path, "job", after_sample=1)
    assert delta["window_basis"] == "after_sample" and delta["window_s"] == 3
    assert delta["sample_seq"] == 2 and delta["output_bytes_delta"] == 5
    assert delta["observed_cpu_s"] == delta["top_processes"][0]["cpu_s"] == 1
    same = activity.read_tree_activity(result_path, "job", after_sample=2)
    assert same["window_s"] == same["observed_cpu_s"] == same["output_bytes_delta"] == 0
    row = window.add(150, 5, {child: 0}, "sampled", ())
    sidecar.write_text(json.dumps({"job_id": "job", "tree_activity": row, "spans": window.spans()}))
    expired = activity.read_tree_activity(result_path, "job", after_sample=1)
    assert expired["window_basis"] == "expired" and expired["window_s"] == row["window_s"]


def test_short_job_avoids_sampling_and_sidecars(monkeypatch, tmp_path):
    monkeypatch.setattr(activity, "_WindowsTree", lambda _: pytest.fail("sampled a short command"))
    with subprocess.Popen([sys.executable, "-c", "pass"]) as child:
        assert activity.wait_with_tree_activity(
            child, tmp_path / "result", "short", None, activity.activity_baseline(None),
            lambda *_: pytest.fail("published a short command"),
        ) == 0


@pytest.mark.skipif(os.name != "nt", reason="Windows process handle accounting")
def test_recycled_parent_id_access_denied_and_missed_cpu_baseline(monkeypatch):
    import _winapi

    counters = {10: (100, 0, 9), 20: (80, 0, 500), 30: (115, 0, 2)}

    def read(handle):
        row = counters.get(handle)
        if row is None:
            raise PermissionError
        return row

    monkeypatch.setattr(activity, "_times", read)
    monkeypatch.setattr(activity, "windows_process_table",
                        lambda: {10: (5, "root"), 20: (10, "stale"), 30: (10, "child"), 40: (10, "denied")})
    monkeypatch.setattr(_winapi, "OpenProcess", lambda _rights, _inherit, pid: pid)
    monkeypatch.setattr(_winapi, "CloseHandle", lambda _: None)
    tree = activity._WindowsTree(SimpleNamespace(pid=10, _handle=10))
    deltas, coverage = tree.sample(100)
    assert coverage == "partial" and set(tree.live) == {10, 30}
    assert sum(deltas.values()) == 11
    counters[30] = None
    tree.sample(120)
    counters[30] = (115, 0, 19)
    deltas, coverage = tree.sample(130)
    assert coverage == "partial" and sum(deltas.values()) == 0
    counters[30] = (115, 0, 25)
    assert sum(tree.sample(140)[0].values()) == 6
    assert not tree.exits
    tree.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows process handle accounting")
def test_windows_silent_child_cpu_and_native_exit_match_its_witness(tmp_path, monkeypatch):
    monkeypatch.setattr(activity, "_SAMPLE_S", 0.08)
    child_script = tmp_path / "busy.py"
    child_script.write_text(
        "import json, os, time\nfrom pathlib import Path\n"
        "Path('pid').write_text(str(os.getpid()))\n"
        "deadline = time.monotonic()+6\n"
        "while not Path('observed').exists() and time.monotonic()<deadline: time.sleep(.02)\n"
        "end = time.process_time()+.22\n"
        "while time.process_time()<end: pass\n"
        "Path('witness').write_text(json.dumps([os.getpid(),time.process_time()]))\n"
        "os._exit(37)\n",
        encoding="utf-8",
    )
    wrapper = (
        "import subprocess,sys,time; "
        "subprocess.run([sys.executable,'busy.py']); time.sleep(.24); sys.exit(0)"
    )
    log = tmp_path / "console"
    log.touch()
    result = tmp_path / "result.json"
    file = activity.activity_path(result)
    baseline = activity.activity_baseline(log)

    def publish(path, data):
        assert path == file
        path.write_text(json.dumps(data), encoding="utf-8")
        latest = activity.read_tree_activity(result, "job")
        assert latest == data["tree_activity"]
        pidfile = tmp_path / "pid"
        if pidfile.exists() and pidfile.read_text() in {str(p["pid"]) for p in latest["top_processes"]}:
            (tmp_path / "observed").touch()

    with subprocess.Popen([sys.executable, "-c", wrapper], cwd=tmp_path) as process:
        assert activity.wait_with_tree_activity(process, result, "job", log, baseline, publish) == 0
    pid, cpu = json.loads((tmp_path / "witness").read_text())
    assert (tmp_path / "observed").exists()
    final = activity.read_tree_activity(result, "job")
    assert 0 < final["window_s"] < 10
    assert final["coverage"] in ("sampled", "partial")
    assert final["output_bytes_delta"] == 0
    child_row = next(p for p in final["top_processes"] if p["pid"] == pid)
    assert child_row["cpu_s"] == pytest.approx(cpu, abs=.07)
    assert final["observed_cpu_s"] >= child_row["cpu_s"]
    assert os.getpid() not in [p["pid"] for p in final["top_processes"]]
    exits = [p for p in final["child_exits"] if p["pid"] == pid]
    assert len(exits) == 1 and exits[0]["exit_code"] == 37
    assert exits[0]["process_identity"].startswith("win:")
