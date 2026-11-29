"""Focused verification of SQLite rollback and a safe retry in a pytest fixture."""
from __future__ import annotations

from contextlib import closing
from pathlib import Path
import re
import sqlite3
from typing import Any, Callable, Iterable
from uuid import uuid4


def _read_snapshot(connection: sqlite3.Connection, sql: str) -> tuple[tuple[Any, ...], ...]:
    return tuple(tuple(row) for row in connection.execute(sql))


def sqlite_rollback_retry(
    tmp_path: Path,
    connection: sqlite3.Connection,
    action: Callable[[], Any],
    *,
    table: str,
    snapshot: str,
    expected: Iterable[Iterable[Any]],
    operation: str = "INSERT",
) -> dict[str, str]:
    """Fault a real write after earlier changes, then verify rollback and idempotence.

    Use the application's own connection and callback. The connection must point
    to a disposable on-disk database under this pytest case's tmp_path. Snapshot
    is an ordered SELECT over the state whose commit and rollback matter.
    """
    if not isinstance(connection, sqlite3.Connection):
        raise AssertionError("Atomic proof needs the application's SQLite connection")
    if not isinstance(table, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", table):
        raise AssertionError("Atomic proof needs a simple SQLite table name")
    if operation not in ("INSERT", "UPDATE", "DELETE"):
        raise AssertionError("Atomic proof needs an INSERT, UPDATE or DELETE fault")
    if not isinstance(snapshot, str) or not re.match(r"^\s*SELECT\b", snapshot, re.IGNORECASE):
        raise AssertionError("Atomic proof snapshot must be a SELECT")
    database = next((file for _, schema, file in connection.execute("PRAGMA database_list")
                     if schema == "main"), "")
    path = Path(database).resolve()
    if not database or not path.is_file() or not path.is_relative_to(tmp_path.resolve()):
        raise AssertionError("Atomic proof needs an on-disk database under this pytest case's tmp_path")
    if connection.in_transaction:
        raise AssertionError("Commit the SQLite fixture before running the atomic proof")

    def committed_snapshot() -> tuple[tuple[Any, ...], ...]:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as reader:
            return _read_snapshot(reader, snapshot)

    before = committed_snapshot()
    expected = tuple(tuple(row) for row in expected)
    assert expected != before, "The expected retry must change measured state"

    # The TEMP trigger belongs to this connection. No trigger is left in the
    # database file and a callback using a different connection cannot pass.
    marker = f"elira_sqlite_fault_{uuid4().hex}"
    fault_states: list[tuple[tuple[Any, ...], ...]] = []

    def observe_fault() -> None:
        fault_states.append(_read_snapshot(connection, snapshot))

    connection.create_function(marker, 0, observe_fault)
    try:
        connection.execute(
            f'CREATE TEMP TRIGGER "{marker}" BEFORE {operation} ON main."{table}" '
            f"BEGIN SELECT {marker}(); SELECT RAISE(ABORT, '{marker}'); END"
        )
        try:
            action()
        except sqlite3.DatabaseError as error:
            if str(error) != marker:
                raise
        assert fault_states and all(state != before for state in fault_states), (
            "The injected SQLite fault must be reached after a real intermediate change"
        )
        assert not connection.in_transaction, "The failed action left a SQLite transaction open"
        assert committed_snapshot() == before, "Failed action changed committed SQLite state"
    finally:
        if connection.in_transaction:
            connection.rollback()
        connection.execute(f'DROP TRIGGER IF EXISTS temp."{marker}"')
        connection.create_function(marker, 0, None)

    action()
    assert not connection.in_transaction, "The retry left a SQLite transaction open"
    assert committed_snapshot() == expected, "Retry did not commit the expected SQLite state"
    action()
    assert not connection.in_transaction, "The repeated action left a SQLite transaction open"
    assert committed_snapshot() == expected, "Repeating the action changed committed SQLite state"
    return {"kind": "sqlite_rollback_retry", "table": table, "operation": operation}
