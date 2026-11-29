"""Process wrapper used only by the canonical ``run_server(kind='job')`` path."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any


def _atomic_json(path: Path, payload: dict[str, Any], *, durable: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2 if durable else None, sort_keys=True)
            handle.write("\n")
            handle.flush()
            if durable:
                os.fsync(handle.fileno())
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        print("ERROR: durable job worker requires one spec path", flush=True)
        return 2
    try:
        spec_path = Path(args[0])
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        job_id = str(spec["job_id"])
        command = str(spec["command"])
        raw_command_argv = spec.get("command_argv")
        if raw_command_argv is None:
            command_argv = None
        elif (
            isinstance(raw_command_argv, list)
            and raw_command_argv
            and all(
                isinstance(item, str) and "\x00" not in item
                for item in raw_command_argv
            )
            and raw_command_argv[0]
        ):
            command_argv = list(raw_command_argv)
        else:
            raise TypeError("command_argv must be a non-empty string array")
        cwd = str(spec["cwd"])
        launch_path = Path(str(spec["launch_path"]))
        result_path = Path(str(spec["result_path"]))
        log_path = Path(spec["log_path"]) if spec.get("log_path") else None
        expected_artifacts = [Path(path) for path in spec.get("expected_artifacts", ())]
    except (OSError, UnicodeError, json.JSONDecodeError, KeyError, TypeError) as exc:
        print(f"ERROR: invalid durable job spec: {exc}", flush=True)
        return 2
    # Publish the worker PID + OS creation identity before launching the shell
    # command. The backend journal already contains a ``starting`` record, so a
    # backend crash between Popen() and activation can be reconciled safely.
    backend_root = Path(__file__).resolve().parents[4]
    if str(backend_root) not in sys.path:
        sys.path.insert(0, str(backend_root))
    try:
        from app.application.code_agent.tools._background_jobs import (
            job_artifact_receipt, observe_job_artifact, process_identity,
        )
        from app.application.code_agent.tools._process_activity import activity_baseline, wait_with_tree_activity
        from app.application.code_agent.tools._test_process_exit import TestExitObserver
        from app.application.code_agent.tools._test_receipt import (
            may_run_tests, read_test_progress, runner_env, test_events_path,
        )

        identity = process_identity(os.getpid())
        if identity is None:
            raise RuntimeError("could not read worker process identity")
        _atomic_json(
            launch_path,
            {
                "schema_version": 1,
                "job_id": job_id,
                "pid": os.getpid(),
                "process_identity": identity,
                "launched_at": time.time(),
            },
        )
    except Exception as exc:  # noqa: BLE001 - launch must fail closed
        print(f"ERROR: durable job launch handshake failed: {exc}", flush=True)
        return 2
    finally:
        try:
            spec_path.unlink(missing_ok=True)
        except OSError:
            pass

    exit_code: int | None = None
    error: str | None = None
    test_outcome: dict[str, Any] = {}
    artifact_receipt = None
    events_path = test_events_path(result_path)
    observer = TestExitObserver(events_path) if may_run_tests(command, Path(cwd)) else None
    try:
        if observer is not None:
            observer.start()
        baseline = activity_baseline(log_path)
        artifacts_before = {path: observe_job_artifact(path) for path in expected_artifacts}
        child = subprocess.Popen(
            command_argv if command_argv is not None else command,
            shell=command_argv is None,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            env=runner_env(os.environ, events_path) if observer is not None else None,
        )
        try:
            shell_code = wait_with_tree_activity(
                child, result_path, job_id, log_path, baseline,
                lambda path, data: _atomic_json(path, data, durable=False),
            )
        except Exception:  # noqa: BLE001 - observation cannot change command execution
            shell_code = child.wait()
        if artifacts_before:
            artifact_receipt = job_artifact_receipt(job_id, artifacts_before)
        test_outcome = observer.finish(shell_code) if observer is not None else {}
        exit_code = test_outcome.get("exit_code", shell_code)
        if test_outcome and test_outcome["test_exit_code"] is None:
            error = "Test process registered, but its exit code could not be verified."
        progress = read_test_progress(events_path) if observer is not None else {}
        if progress:
            test_outcome["test_progress"] = progress
    except Exception as exc:  # noqa: BLE001 - the sidecar must survive launch failures
        error = f"job launch failed: {type(exc).__name__}: {exc}"
        print(f"ERROR: {error}", flush=True)
        exit_code = 127
    finally:
        if observer is not None:
            observer.close()

    status = "completed" if exit_code == 0 else "failed"
    _atomic_json(
        result_path,
        {
            "schema_version": 1,
            "job_id": job_id,
            "status": status,
            "exit_code": exit_code,
            "finished_at": time.time(),
            "error": error,
            **test_outcome,
            **({"artifact_receipt": artifact_receipt} if artifact_receipt else {}),
        },
    )
    return exit_code if exit_code is not None and 0 <= exit_code <= 255 else 1


if __name__ == "__main__":
    raise SystemExit(main())
