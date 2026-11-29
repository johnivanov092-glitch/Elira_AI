"""The atomic proof faults an actual SQLite write and verifies committed state."""
from __future__ import annotations

from contextlib import closing
import os
import shlex
import sqlite3
import subprocess
import sys
from textwrap import dedent

import pytest

from app.application.code_agent.run_evidence import RunEvidence
from app.application.code_agent.taskspec import TaskSpec, requirement_id
from app.application.code_agent.tools import _run
from app.application.code_agent.tools.pytest_hooks._elira_sqlite_atomic import sqlite_rollback_retry


SNAPSHOT = "SELECT quantity, status, (SELECT COUNT(*) FROM cut_history) FROM stock"


@pytest.fixture
def database(tmp_path):
    with closing(sqlite3.connect(tmp_path / "stock.sqlite3")) as connection:
        connection.executescript("""
            CREATE TABLE stock (quantity INTEGER, status TEXT);
            INSERT INTO stock VALUES (2, 'reserved');
            CREATE TABLE cut_history (action TEXT);
        """)
        yield connection


def test_sqlite_atomic_proof_checks_rollback_retry_and_repeat(tmp_path, database):
    calls = []

    def confirm():
        calls.append(database.execute(SNAPSHOT).fetchone())
        if calls[-1][1] == "confirmed":
            return
        with database:
            database.execute("UPDATE stock SET quantity = quantity - 1, status = 'confirmed'")
            database.execute("INSERT INTO cut_history VALUES ('confirm')")

    proof = sqlite_rollback_retry(
        tmp_path, database, confirm, table="cut_history", snapshot=SNAPSHOT,
        expected=[(1, "confirmed", 1)],
    )

    assert proof == {"kind": "sqlite_rollback_retry", "table": "cut_history", "operation": "INSERT"}
    assert calls == [(2, "reserved", 0), (2, "reserved", 0), (1, "confirmed", 1)]
    assert database.execute("SELECT name FROM sqlite_temp_master WHERE type = 'trigger'").fetchall() == []


def test_sqlite_atomic_proof_rejects_a_partial_commit(tmp_path, database):
    def broken_confirm():
        with database:
            database.execute("UPDATE stock SET quantity = quantity - 1, status = 'confirmed'")
        with database:
            database.execute("INSERT INTO cut_history VALUES ('confirm')")

    with pytest.raises(AssertionError, match="changed committed"):
        sqlite_rollback_retry(
            tmp_path, database, broken_confirm, table="cut_history", snapshot=SNAPSHOT,
            expected=[(1, "confirmed", 1)],
        )


@pytest.mark.parametrize("mode", ["early-fault", "never-fault"])
def test_sqlite_atomic_proof_requires_fault_after_intermediate_write(tmp_path, database, mode):
    def confirm():
        with database:
            if mode == "early-fault":
                database.execute("INSERT INTO cut_history VALUES ('confirm')")
            database.execute("UPDATE stock SET quantity = quantity - 1")

    with pytest.raises(AssertionError, match="fault must be reached after a real intermediate change"):
        sqlite_rollback_retry(
            tmp_path, database, confirm, table="cut_history", snapshot=SNAPSHOT,
            expected=[(1, "confirmed", 1)],
        )


def test_sqlite_atomic_proof_rejects_double_charge_after_retry(tmp_path, database):
    def broken_confirm():
        with database:
            database.execute("UPDATE stock SET quantity = quantity - 1, status = 'confirmed'")
            database.execute("INSERT INTO cut_history VALUES ('confirm')")

    with pytest.raises(AssertionError, match="Repeating the action changed"):
        sqlite_rollback_retry(
            tmp_path, database, broken_confirm, table="cut_history", snapshot=SNAPSHOT,
            expected=[(1, "confirmed", 1)],
        )


def test_sqlite_atomic_proof_refuses_database_outside_test_directory(tmp_path, database):
    with pytest.raises(AssertionError, match="under this pytest case"):
        sqlite_rollback_retry(
            tmp_path / "different-case", database, lambda: pytest.fail("Outside test database was used"),
            table="cut_history", snapshot=SNAPSHOT, expected=[(1, "confirmed", 1)],
        )


@pytest.mark.parametrize("witnessed", [False, True], ids=["ordinary-pass", "rollback-and-retry"])
def test_tagged_pytest_needs_actual_sqlite_fault_proof_for_rollback_criterion(tmp_path, witnessed):
    criterion = "SQLite `cut_history` → rollback/retry"
    evidence = RunEvidence(task_spec=TaskSpec(success_criteria=[criterion]))
    tag = requirement_id(criterion).removeprefix("req-")
    test = tmp_path / f"test_elira_requirement_{tag}.py"
    fixture = ", elira_sqlite_atomic" if witnessed else ""
    exercise = (
        "elira_sqlite_atomic(db, confirm, table='cut_history', snapshot=select, expected=[(1, 1)])"
        if witnessed else "confirm()"
    )
    test.write_text(dedent(f"""
        from contextlib import closing
        import sqlite3

        def test_confirm(tmp_path{fixture}):
            with closing(sqlite3.connect(tmp_path / "cut.sqlite3")) as db:
                db.executescript('''
                    CREATE TABLE stock (quantity INTEGER);
                    INSERT INTO stock VALUES (2);
                    CREATE TABLE cut_history (action TEXT);
                ''')
                select = "SELECT quantity, (SELECT COUNT(*) FROM cut_history) FROM stock"

                def confirm():
                    if db.execute(select).fetchone()[1]:
                        return
                    with db:
                        db.execute("UPDATE stock SET quantity = quantity - 1")
                        db.execute("INSERT INTO cut_history VALUES ('confirm')")

                {exercise}
                assert db.execute(select).fetchone() == (1, 1)
        """), encoding="utf-8")
    invocation = [sys.executable, "-m", "pytest", "-q", test.name]
    command = subprocess.list2cmdline(invocation) if os.name == "nt" else shlex.join(invocation)
    result = _run.tool_run_bash(tmp_path, command=command)
    assert result["test_exit_code"] == 0, result["text"]
    case, = result["test_progress"]["pytest_cases"]
    proof = [{"kind": "sqlite_rollback_retry", "table": "cut_history", "operation": "INSERT"}]
    assert case.get("atomic_checks", []) == (proof if witnessed else [])
    evidence.record_criterion_check("run_bash", {"command": command}, result, result["text"], result["ok"])
    assert evidence.criteria.completion_status() == ("confirmed" if witnessed else "unverified")
