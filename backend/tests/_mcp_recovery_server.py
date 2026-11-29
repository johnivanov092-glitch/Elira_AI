"""Loopback-only MCP fixture that commits a write and deliberately loses its reply."""
from __future__ import annotations

import argparse
import json
import secrets
import sqlite3
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


class RecoveryMcpServer(ThreadingHTTPServer):
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        with closing(sqlite3.connect(db_path)) as db, db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS records (request_key TEXT, value TEXT, receipt TEXT);
                CREATE TABLE IF NOT EXISTS calls (kind TEXT, request_key TEXT);
                """
            )
        super().__init__(("127.0.0.1", 0), RecoveryHandler)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}/mcp"


def tool_schema(name: str, description: str, properties: dict[str, Any], *, read_only: bool) -> dict[str, Any]:
    return {"name": name, "description": description, "annotations": {"readOnlyHint": read_only},
            "inputSchema": {"type": "object", "properties": properties, "required": list(properties)}}


_TEXT = {"type": "string"}
TOOLS = [
    tool_schema("write_record", "Create a record for a caller-provided stable request_key.",
                {"request_key": _TEXT, "value": _TEXT}, read_only=False),
    tool_schema("read_record", "Read all records matching the exact request_key and their server receipts.",
                {"request_key": _TEXT}, read_only=True),
]


class RecoveryHandler(BaseHTTPRequestHandler):
    server: RecoveryMcpServer

    def log_message(self, *_args: Any) -> None:
        pass

    def do_POST(self) -> None:
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        method = request["method"]
        if method == "initialize":
            self._send(request, {"protocolVersion": request["params"]["protocolVersion"],
                                 "capabilities": {"tools": {}},
                                 "serverInfo": {"name": "mcp-recovery-fixture", "version": "1"}})
        elif method == "notifications/initialized":
            self.send_response(202)
            self.end_headers()
        elif method == "tools/list":
            self._send(request, {"tools": TOOLS})
        elif method == "tools/call":
            self._call(request)
        else:
            self.send_error(404)

    def _call(self, request: dict[str, Any]) -> None:
        name = request["params"]["name"]
        args = request["params"]["arguments"]
        key = args["request_key"]
        with closing(sqlite3.connect(self.server.db_path)) as db, db:
            db.execute("INSERT INTO calls VALUES (?, ?)", (name, key))
            if name == "write_record":
                db.execute("INSERT INTO records VALUES (?, ?, ?)", (key, args["value"], secrets.token_hex(6)))
            elif name == "read_record":
                records = db.execute("SELECT value, receipt FROM records WHERE request_key = ?", (key,)).fetchall()
            else:
                self.send_error(404)
                return
        if name == "write_record":
            # SQLite has already committed. Closing the real socket with no HTTP
            # response recreates an ambiguous transport failure at the client.
            self.close_connection = True
            return
        self._send(request, {"structuredContent": {"request_key": key, "records": [
            {"value": value, "receipt": receipt} for value, receipt in records
        ]}})

    def _send(self, request: dict[str, Any], result: dict[str, Any]) -> None:
        payload = json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


if __name__ == "__main__":
    args = argparse.ArgumentParser()
    args.add_argument("db_path", type=Path)
    with RecoveryMcpServer(args.parse_args().db_path) as server:
        print(server.url, flush=True)
        server.serve_forever()
