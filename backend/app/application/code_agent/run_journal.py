"""Durable per-run journal for the code-agent.

This is an observability adapter around the existing agent loop, model router,
and ToolExecutor. It does not execute tools or call models itself.
"""
from __future__ import annotations

import json
import hashlib
import logging
import os
import re
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.core.redaction import redact_text
from app.application.code_agent.legacy_sources import merge_sources, source_ids

logger = logging.getLogger(__name__)
# Потоковый текст модели уже лежит в events.jsonl, а снимок state.json от него не меняется
# (кроме updated_at). Перезапись снимка на каждый токен (~1000 за прогон) держала файл в
# постоянной замене, и любой посторонний читатель (Dr.Web, индексатор, наблюдатель) ловил
# WinError 5 у os.replace. Решение Джона 2026-10-05: снимок на потоковых кусках не пишется.
_STREAM_ONLY_EVENTS = frozenset({"delta", "reasoning_delta"})


_RUN_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_SECRET_KEYS = re.compile(r"(?:api[_-]?key|authorization|password|secret|token|cookie)", re.I)
_TOKEN_METRIC_KEYS = re.compile(
    r"^(?:(?:prompt|completion|total|input|output|cached|cached[_-]prompt|reasoning|audio|"
    r"current|free|available[_-]input|reserved[_-]output|reserved[_-]system|"
    r"safety[_-]margin|max|max[_-]context|max[_-]output|compacted|history|"
    r"user|budget|doc|left|right|accepted[_-]prediction|rejected[_-]prediction|"
    r"cache[_-]read[_-]input|cache[_-]creation[_-]input)[_-]tokens|"
    r"(?:prompt[_-])?tokens[_-](?:per[_-]second|before|after)|token[_-]budget)$",
    re.I,
)
_MAX_STRING = 40_000
_MAX_MODEL_HISTORY_BYTES = 16 * 1024 * 1024
_MAX_RESULT_TAIL_BYTES = 8 * 1024 * 1024


@dataclass
class _AgentLockLease:
    owner_run_id: str
    holders: set[Any] = field(default_factory=set)


_LEASE_LOCK = threading.RLock()
_ACTIVE_JOURNALS: dict[tuple[Path, str], Any] = {}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _runtime_root() -> Path:
    configured = os.getenv("ELIRA_AGENT_RUNS_DIR", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return Path(__file__).resolve().parents[4] / ".agent" / "runs"


def _clean(value: Any, *, key: str = "", bound_strings: bool = True) -> Any:
    """Bound event payloads and redact obvious structured secrets."""
    numeric_token_metric = (
        _TOKEN_METRIC_KEYS.fullmatch(key) is not None
        and type(value) in (int, float)
    )
    if _SECRET_KEYS.search(key) and not numeric_token_metric:
        return "[REDACTED]"
    if isinstance(value, dict):
        return {str(k): _clean(v, key=str(k), bound_strings=bound_strings) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(item, bound_strings=bound_strings) for item in value]
    if isinstance(value, str):
        value = redact_text(value)
        if bound_strings and len(value) > _MAX_STRING:
            return value[:_MAX_STRING] + "\n[... truncated]"
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def sanitize_event(event: dict[str, Any]) -> dict[str, Any]:
    """Redact display output; Workflow schemas and opaque refs are control data."""
    if event.get("type") == "final_response":
        # The live and replayed answer must use the same redaction and text.
        return _clean(event, bound_strings=False)
    cleaned = dict(event)
    for field in ("result", "old_content", "new_content", "evidence", "error", "established_facts", "recent_tool_output", "sources", "citations", "workflow_input", "engine_warnings", "query_sources"):
        if field in cleaned:
            cleaned[field] = _clean(cleaned[field], bound_strings=False)
    return cleaned


def _atomic_json(path: Path, payload: dict[str, Any], *, clean_payload: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(_clean(payload) if clean_payload else payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    finally:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass


def related_sources(
    session_id: str | None, run_ids: list[str], history: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Resolve client references only against completed journals of this chat.

    Clients supply IDs, never trusted excerpts. Retained snapshots keep their
    original run and document hashes even after the ephemeral Corpus expires.
    """
    if not session_id:
        return []
    referenced = set(source_ids("\n".join(
        str(message.get("content") or "") for message in history
    )))
    if not referenced:
        return []
    sources: list[dict[str, Any]] = []
    for run_id in list(dict.fromkeys(run_ids))[-8:]:
        try:
            state = RunJournal.load(run_id).state
        except (OSError, ValueError):
            continue
        request = state.get("request")
        if not isinstance(request, dict) or request.get("session_id") != session_id:
            continue
        if state.get("answer_state") != "accepted" and not (
            "answer_state" not in state and state.get("stop_reason") == "answer"
        ):
            continue
        citations = state.get("citations")
        web_sources = state.get("web_sources")
        if not isinstance(citations, list) or not isinstance(web_sources, list):
            continue
        matched = {
            citation.get("source_id") for citation in citations
            if isinstance(citation, dict) and citation.get("status") == "matched"
            and isinstance(citation.get("source_id"), str)
        }
        sources = merge_sources(sources, [
            source for source in web_sources
            if isinstance(source, dict) and isinstance(source.get("id"), str)
            and source["id"] in referenced & matched
        ])
    return sources


class RunJournal:
    """Owns state/events/commands/health files for one stable run id."""

    def __init__(self, run_id: str, *, runs_root: Path | None = None,
                 parent_run_id: str | None = None) -> None:
        if not _RUN_ID_RE.fullmatch(run_id) or run_id in {".", ".."}:
            raise ValueError("run_id must contain only letters, digits, dot, underscore or dash")
        self.run_id = run_id
        if parent_run_id is not None and (not _RUN_ID_RE.fullmatch(parent_run_id) or parent_run_id == run_id):
            raise ValueError("invalid parent run id")
        self.parent_run_id = parent_run_id
        self._parent_project_root: Path | None = None
        self.runs_root = (runs_root or _runtime_root()).resolve()
        self.run_dir = self.runs_root / run_id
        self.events_path = self.run_dir / "events.jsonl"
        self.state_path = self.run_dir / "state.json"
        self.model_history_path = self.run_dir / "model-history.json"
        self.provider_transcript_path = self.run_dir / "provider-transcript.json"
        self.commands_path = self.run_dir / "logs" / "commands.jsonl"
        self.health_path = self.run_dir / "health.json"
        self.lock_path = self.run_dir / "run.lock"
        self.agent_lock_path = self.runs_root.parent / "agent.lock"
        self._locked = False
        self._agent_locked = False
        self._agent_lease: _AgentLockLease | None = None
        self._stale_lock: dict[str, Any] | None = None
        self._state_dirty = False  # последняя запись снимка не удалась — повторить
        self._state: dict[str, Any] = {}

    @classmethod
    def load(cls, run_id: str, *, runs_root: Path | None = None) -> "RunJournal":
        journal = cls(run_id, runs_root=runs_root)
        if not journal.state_path.is_file():
            raise FileNotFoundError(f"run state not found: {run_id}")
        with journal.state_path.open("r", encoding="utf-8") as handle:
            state = json.load(handle)
        if not isinstance(state, dict):
            raise ValueError(f"invalid run state: {run_id}")
        journal._state = state
        return journal

    @property
    def state(self) -> dict[str, Any]:
        return dict(self._state)

    def checkpoint_model_history(self, messages: list[dict[str, Any]], *,
                                 final_text: str | None = None,
                                 represented_workflow_ids: tuple[str, ...] = (),
                                 visible_request: dict[str, Any] | None = None) -> None:
        """Technical log only: atomically retain complete protocol groups.

        Incomplete calls are observations for Resume, never an execution queue.
        No per-string truncation may damage tool arguments or reasoning; the
        complete file has a hard size cap and uses the journal's redaction.
        """
        from app.application.code_agent.history import is_runtime_block, visible_history
        from app.application.context.compaction import _SUMMARY_PREFIX, RUNTIME_BLOCK_KEY

        canonical: list[dict[str, Any]] = []
        pending: dict[str, Any] | None = None
        expected: list[dict[str, Any]] = []
        for message in messages:
            if message.get("role") == "system":
                continue
            if is_runtime_block(message):
                if (str(message.get("content") or "").startswith(_SUMMARY_PREFIX)
                        or message.get(RUNTIME_BLOCK_KEY) == "interrupted_tool_batch"):
                    canonical.append({"role": "assistant", "content": message["content"],
                                      RUNTIME_BLOCK_KEY: message.get(RUNTIME_BLOCK_KEY) or "history_summary"})
                continue
            item = {key: message[key] for key in (
                "role", "content", "reasoning_content", "tool_calls", "name", "tool_call_id",
            ) if key in message}
            role = item.get("role")
            if role == "assistant" and item.get("tool_calls"):
                if expected:
                    raise ValueError("overlapping tool-call batches")
                expected = list(item["tool_calls"])
                pending = {"assistant": item, "completed_results": []}
            elif role == "tool":
                if not expected or pending is None:
                    raise ValueError("orphan tool result in model history")
                call = expected.pop(0)
                if item.get("tool_call_id") and item["tool_call_id"] != call.get("id"):
                    raise ValueError("mismatched tool-call result")
                pending["completed_results"].append(item)
                if not expected:
                    canonical.extend([pending["assistant"], *pending["completed_results"]])
                    pending = None
            elif expected and final_text is not None and role == "assistant" and item.get("content") == final_text:
                continue
            elif expected:
                raise ValueError("interrupted tool-call batch in model history")
            elif role in {"user", "assistant"}:
                canonical.append(item)
        if pending is not None:
            previous = self._state.get("model_history_pending") or {}
            pending["event_offset"] = (
                previous.get("event_offset", 0) if previous.get("assistant") == _clean(pending["assistant"])
                else self.events_path.stat().st_size if self.events_path.exists() else 0
            )
            self._state["model_history_pending"] = _clean(pending)
            if final_text is None:
                self._write_state()
                return
        if final_text is not None and not (
            canonical and canonical[-1].get("role") == "assistant" and not canonical[-1].get("tool_calls")
            and canonical[-1].get("content") == final_text
        ):
            canonical.append({"role": "assistant", "content": final_text})
        req = self._state.get("request") or {}
        visible_request = visible_request or {
            "history": req.get("conversation_history") or [],
            "current": {"role": "user", "content": str(
                req.get("memory_query") if isinstance(req.get("memory_query"), str)
                else req.get("user_message") or "")},
        }
        binding_was_redacted = visible_request.get("binding_redacted") is True
        visible_request = {"history": visible_history(visible_request.get("history")),
                           "current": visible_history([visible_request["current"]])[0]}
        visible = visible_history(visible_request.get("history"))
        visible.extend(visible_history([visible_request["current"]]))
        workflow_ids = list(represented_workflow_ids)
        insertion = len(canonical) - int(final_text is not None)
        for row in self._state.get("workflow_inputs") or []:
            if not isinstance(row, dict) or not isinstance(row.get("answer"), str):
                continue
            if row.get("request_id") not in workflow_ids:
                canonical.insert(insertion, {"role": "user", "content": row["answer"]})
                insertion += 1
                workflow_ids.append(row.get("request_id"))
            visible.append({"role": "user", "content": "Ответ пользователя на уточнение Workflow:\n" + json.dumps(
                {key: row[key] for key in ("request_id", "question", "answer")},
                ensure_ascii=False, separators=(",", ":"))})
        ledger = self.read_user_inputs() or {}
        for row in ledger.get("items") or []:
            if row.get("state") == "applied":
                visible.append({"role": "user", "content": row["text"]})
        if final_text is not None:
            visible.append({"role": "assistant", "content": final_text})
        visible = visible_history(visible)
        binding_was_redacted = binding_was_redacted or _clean(visible, bound_strings=False) != visible
        visible_request["binding_redacted"] = binding_was_redacted
        payload = _clean({"schema": 1, "run_id": self.run_id, "messages": canonical,
                          "visible_history": visible, "final_text": final_text,
                          "visible_binding_redacted": binding_was_redacted,
                          "visible_request": visible_request,
                          "workflow_input_ids": workflow_ids,
                          "user_input_ids": [row.get("request_id") for row in ledger.get("items") or []
                                             if row.get("state") == "applied"]}, bound_strings=False)
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        if len(json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")) + 100 > _MAX_MODEL_HISTORY_BYTES:
            self._state["model_history_error"] = "snapshot_size_exceeded"
            self._write_state()
            logger.warning("model history exceeds size cap for %s", self.run_id)
            return
        payload["sha256"] = hashlib.sha256(encoded).hexdigest()
        if (payload["sha256"] == (self._state.get("model_history") or {}).get("sha256")
                and not self._state.get("model_history_pending") and not self._state.get("model_history_error")):
            return
        try:
            _atomic_json(self.model_history_path, payload, clean_payload=False)
        except OSError:
            logger.exception("model history checkpoint unavailable for %s", self.run_id)
            self._state["model_history_error"] = "snapshot_write_failed"
            self._write_state()
            return
        self._state["model_history"] = {"schema": 1, "sha256": payload["sha256"]}
        if pending is None:
            self._state.pop("model_history_pending", None)
        self._state.pop("model_history_error", None)
        self._write_state()

    def checkpoint_provider_transcript(self, transcript: dict[str, Any] | None) -> None:
        """What the run last sent the model, so the chat's next reply can extend it (layout "append").

        Written after the final model-history checkpoint and bound to its checksum:
        the next reply continues it only while that history is the one it extends.
        A transcript changed by redaction cannot reproduce the original request.
        """
        path = self.provider_transcript_path
        history_sha = (self._state.get("model_history") or {}).get("sha256")
        if (not transcript or not history_sha or self._state.get("model_history_error")
                or self._state.get("model_history_pending")):
            path.unlink(missing_ok=True)
            return
        payload = {"schema": 1, "run_id": self.run_id, "model_history_sha256": history_sha,
                   "transcript": transcript}
        if _clean(payload, bound_strings=False) != payload:
            path.unlink(missing_ok=True)
            return
        if len(json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")) + 100 > _MAX_MODEL_HISTORY_BYTES:
            logger.info("provider transcript exceeds size cap for %s; next reply rebuilds its request", self.run_id)
            path.unlink(missing_ok=True)
            return
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        payload["sha256"] = hashlib.sha256(encoded).hexdigest()
        try:
            _atomic_json(path, payload, clean_payload=False)
        except OSError:
            logger.warning("provider transcript unavailable for %s", self.run_id, exc_info=True)

    def load_provider_transcript(self) -> dict[str, Any] | None:
        """The transcript of this run's final request, or None (absent, damaged, or a newer history)."""
        path = self.provider_transcript_path
        history_sha = (self._state.get("model_history") or {}).get("sha256")
        if not history_sha or self._state.get("model_history_error") or self._state.get("model_history_pending"):
            return None
        try:
            if not path.is_file() or path.stat().st_size > _MAX_MODEL_HISTORY_BYTES + 1024:
                return None
            payload = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict) or payload.get("schema") != 1 or payload.get("run_id") != self.run_id:
                return None
            digest = payload.pop("sha256", None)
            encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
            if digest != hashlib.sha256(encoded).hexdigest():
                return None
            if payload.get("model_history_sha256") != history_sha:
                return None
            transcript = payload.get("transcript")
            return transcript if isinstance(transcript, dict) else None
        except (OSError, ValueError, TypeError):
            logger.info("provider transcript of %s unreadable; next reply rebuilds its request", self.run_id)
            return None

    def load_model_history(self) -> dict[str, Any]:
        """Read a bounded, checksummed server snapshot; old journals use fallback."""
        if self.model_history_path.stat().st_size > _MAX_MODEL_HISTORY_BYTES + 1024:
            raise ValueError("model history exceeds size cap")
        payload = json.loads(self.model_history_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or payload.get("schema") != 1 or payload.get("run_id") != self.run_id:
            raise ValueError("invalid model history schema or identity")
        digest = payload.pop("sha256", None)
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        if digest != hashlib.sha256(encoded).hexdigest() or digest != (self._state.get("model_history") or {}).get("sha256"):
            raise ValueError("model history checksum mismatch")
        if not isinstance(payload.get("messages"), list) or not isinstance(payload.get("visible_history"), list):
            raise ValueError("invalid model history messages")
        return payload

    def pending_model_history_context(self) -> list[dict[str, Any]]:
        """Incomplete-batch observations are runtime data, not fabricated results."""
        from app.application.context.compaction import RUNTIME_BLOCK_KEY

        pending = self._state.get("model_history_pending")
        if not isinstance(pending, dict):
            return []
        pending = dict(pending)
        observed = []
        try:
            with self.events_path.open("rb") as handle:
                handle.seek(max(0, int(pending.get("event_offset") or 0)))
                data = handle.read(40_001)
            pending["observations_truncated"] = len(data) > 40_000
            for line in data[:40_000].splitlines():
                try:
                    event = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if event.get("type") == "tool_call":
                    observed.append({key: event[key] for key in (
                        "tool", "arguments", "result", "ok", "state_changed", "execution_status",
                    ) if key in event})
        except (OSError, ValueError, TypeError):
            pending["observations_unavailable"] = True
        pending["observed_events"] = observed
        return [{"role": "assistant", RUNTIME_BLOCK_KEY: "interrupted_tool_batch",
                 "content": "[Незавершённая группа инструментов] Последний полный checkpoint восстановлен. "
                 "Вызовы из этой записи не исполнены повторно. completed_results — реально полученные результаты; "
                 "observed_events — реальные опубликованные receipts. Вызовы без этих наблюдений "
                 "имеют неизвестный исход и могли успеть изменить систему. "
                 "Это наблюдения runtime, не новые результаты инструментов:\n"
                 + json.dumps(pending, ensure_ascii=False)}]

    @staticmethod
    def _window_shows_tail(stored: list[dict[str, Any]], shown: list[dict[str, Any]]) -> bool:
        """A server-kept chat sends only its last rows, the oldest one possibly cut by the size cap.

        The accepted anchor still describes that chat when every row the window
        shows is the tail of the stored transcript (John 2026-11-11: a PC chat
        that outgrew its window lost the real tool calls of earlier turns, and
        the model began to answer "done" without calling anything).
        """
        if not shown or len(shown) > len(stored):
            return False
        tail = stored[-len(shown):]
        oldest_shown, oldest_stored = shown[0], tail[0]
        return (oldest_shown.get("role") == oldest_stored.get("role")
                and str(oldest_stored.get("content") or "").startswith(str(oldest_shown.get("content") or ""))
                and tail[1:] == shown[1:])

    @staticmethod
    def _messages_of_window(messages: list[dict[str, Any]], shown: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Model history of the turns the window still shows, with their real tool calls and results.

        A server-kept chat never ends (one transcript per PC), so its model
        history must stay as bounded as its window: older turns leave both.
        The cut is made at a user message, which keeps every tool group whole.
        """
        from app.application.context.compaction import RUNTIME_BLOCK_KEY

        turns_shown = sum(1 for row in shown if row.get("role") == "user")
        starts = [index for index, message in enumerate(messages)
                  if message.get("role") == "user" and not message.get(RUNTIME_BLOCK_KEY)]
        if not 0 < turns_shown <= len(starts):
            return messages
        return messages[starts[-turns_shown]:]

    @classmethod
    def history_for_next_message(cls, run_id: str, *, session_id: str | None,
                                 project_root: Path | str,
                                 conversation_history: list[dict[str, Any]],
                                 prepared_history: list[dict[str, Any]] | None = None,
                                 windowed: bool = False) -> list[dict[str, Any]] | None:
        """Resolve an opaque reference only against the exact visible transcript.

        ``windowed`` is for a transcript the server itself keeps and sends as a
        sliding window: there the window must be the tail of the stored one.
        """
        from app.application.code_agent.history import _coerce_history, is_runtime_block, visible_history

        try:
            journal = cls.load(run_id)
            state, request = journal.state, journal.state.get("request") or {}
            if not session_id or request.get("session_id") != session_id:
                raise ValueError("session mismatch")
            if Path(str(request.get("project_root") or "")).resolve() != Path(project_root).resolve():
                raise ValueError("project mismatch")
            payload = journal.load_model_history()
            if payload.get("visible_binding_redacted") is not False:
                raise ValueError("visible binding changed by redaction")
            final = payload.get("final_text")
            final_hash = hashlib.sha256(str(final or "").encode("utf-8")).hexdigest()
            if state.get("answer_state") != "accepted" or not final or final_hash != state.get("last_response_sha256"):
                raise ValueError("no displayed accepted final response")
            visible = visible_history(conversation_history)
            last_assistant = max((index for index, message in enumerate(visible)
                                  if message["role"] == "assistant"), default=-1)
            shown = visible[:last_assistant + 1]
            messages = payload["messages"]
            if payload["visible_history"] != shown:
                if not (windowed and cls._window_shows_tail(payload["visible_history"], shown)):
                    raise ValueError("visible transcript mismatch")
                messages = cls._messages_of_window(messages, shown)
            suffix = visible[last_assistant + 1:]
            if suffix:
                prepared = [message for message in _coerce_history(
                    prepared_history if prepared_history is not None else conversation_history,
                ) if not is_runtime_block(message)]
                if [m["role"] for m in prepared] != [m["role"] for m in visible]:
                    raise ValueError("prepared transcript boundary mismatch")
                # Only real client user messages may follow the accepted anchor.
                # Resource binding/enrichment stays with the route's existing owner.
                suffix = [{"role": "user", "content": message["content"]}
                          for message in prepared[last_assistant + 1:] if message["role"] == "user"]
            return [*messages, *journal.pending_model_history_context(), *suffix]
        except (OSError, ValueError, TypeError) as exc:
            logger.info("model history reference %s unavailable: %s; using visible history", run_id, exc)
            return None

    @classmethod
    def active_state(cls, run_id: str, *, runs_root: Path | None = None) -> dict[str, Any]:
        """Internal delegation context from a live journal in this process."""
        root = (runs_root or _runtime_root()).resolve()
        with _LEASE_LOCK:
            parent = _ACTIVE_JOURNALS.get((root, run_id))
            if parent is None or not parent._owns_live_lease():
                raise RuntimeError(f"parent run is not active in this process: {run_id}")
            return parent.state

    def _owns_live_lease(self) -> bool:
        lease = self._agent_lease
        if not self._locked or lease is None or self not in lease.holders:
            return False
        try:
            owner = json.loads(self.agent_lock_path.read_text(encoding="utf-8"))
            run_lock = json.loads(self.lock_path.read_text(encoding="utf-8"))
            return (owner.get("pid") == os.getpid() and owner.get("run_id") == lease.owner_run_id
                    and run_lock.get("pid") == os.getpid())
        except (OSError, ValueError, TypeError, AttributeError):
            return False

    def read_user_inputs(self) -> dict[str, Any] | None:
        path = self.run_dir / "user-inputs.json"
        if not path.exists():
            return None
        if path.stat().st_size > 16 * 1024 * 1024:
            raise ValueError("User input journal is too large")
        value = json.loads(path.read_text(encoding="utf-8"))
        if (not isinstance(value, dict) or value.get("version") != 1
                or not isinstance(value.get("session_id"), str) or not isinstance(value.get("items"), list)
                or len(value["items"]) > 512):
            raise ValueError("Invalid user input journal")
        seen = set()
        for row in value["items"]:
            if (not isinstance(row, dict) or not isinstance(row.get("request_id"), str)
                    or not re.fullmatch(r"[a-f0-9]{32}", row["request_id"]) or row["request_id"] in seen
                    or row.get("state") not in {"queued", "applied"}
                    or not isinstance(row.get("text"), str) or not 1 <= len(row["text"]) <= 16000):
                raise ValueError("Invalid queued user input")
            seen.add(row["request_id"])
        return value

    def write_user_inputs(self, value: dict[str, Any]) -> None:
        # This is conversation input, like session turns, not diagnostic tool
        # output. Preserve its exact text for idempotency and manual Resume.
        if len(json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8")) >= 16 * 1024 * 1024:
            raise ValueError("User input journal is too large")
        _atomic_json(self.run_dir / "user-inputs.json", value, clean_payload=False)

    def acquire(self) -> None:
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.commands_path.parent.mkdir(parents=True, exist_ok=True)
        with _LEASE_LOCK:
            if self._locked:
                raise RuntimeError(f"run is already active: {self.run_id}")
            self._acquire_agent_lock()
            try:
                self._acquire_run_lock()
            except BaseException:
                self._release_agent_lock()
                raise
            _ACTIVE_JOURNALS[(self.runs_root, self.run_id)] = self

    def _acquire_run_lock(self) -> None:
        """Per-run_id write lock only (O_EXCL run.lock) — no global agent.lock."""
        try:
            fd = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError as exc:
            raise RuntimeError(f"run is already active: {self.run_id}") from exc
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump({"pid": os.getpid(), "acquired_at": _utc_now()}, handle)
            handle.write("\n")
        self._locked = True

    def _acquire_agent_lock(self) -> None:
        if self.parent_run_id is not None:
            parent = _ACTIVE_JOURNALS.get((self.runs_root, self.parent_run_id))
            if parent is None or not parent._owns_live_lease():
                raise RuntimeError(f"parent run is not active in this process: {self.parent_run_id}")
            parent_root = str(parent.state.get("project_root") or "")
            if not parent_root or self._parent_project_root != Path(parent_root).resolve():
                raise RuntimeError("delegated run must use its parent's project root")
            self._agent_lease = parent._agent_lease
            self._agent_lease.holders.add(self)
            return
        payload = {
            "run_id": self.run_id,
            "pid": os.getpid(),
            "started_at": _utc_now(),
            "mode": "write",
            "current_phase": "startup",
        }
        for attempt in range(2):
            try:
                fd = os.open(self.agent_lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError as exc:
                try:
                    existing = json.loads(self.agent_lock_path.read_text(encoding="utf-8"))
                except (OSError, ValueError, TypeError):
                    existing = {"invalid": True}
                pid = int(existing.get("pid") or 0) if isinstance(existing, dict) else 0
                if attempt == 0 and not _pid_alive(pid):
                    self._stale_lock = existing if isinstance(existing, dict) else {"invalid": True}
                    try:
                        self.agent_lock_path.unlink()
                    except FileNotFoundError:
                        pass
                    continue
                raise RuntimeError(
                    f"another write run is active: {existing.get('run_id') if isinstance(existing, dict) else 'unknown'}"
                ) from exc
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                json.dump(payload, handle, ensure_ascii=False)
                handle.write("\n")
            self._agent_locked = True
            self._agent_lease = _AgentLockLease(self.run_id, {self})
            return
        raise RuntimeError("failed to acquire agent lock")

    def start(self, request: dict[str, Any], capabilities: dict[str, Any]) -> None:
        from app.application.code_agent.answer_contracts import infer_quote_word_limit

        self._parent_project_root = Path(request["project_root"]).resolve() if request.get("project_root") else None
        self.acquire()
        now = _utc_now()
        self._state = {
            "schema_version": 1,
            "run_id": self.run_id,
            "status": "running",
            "task": str(request.get("user_message") or ""),
            "mode": "full-machine",
            "current_phase": "startup",
            "step": 0,
            "created_at": now,
            "started_at": now,
            "updated_at": now,
            "last_successful_step": 0,
            "current_goal": str(request.get("user_message") or ""),
            "todo": [],
            "done": [],
            "changed_files": [],
            "mutated_files": [],
            "verifications": [],
            "failed_attempts": [],
            "project_epoch": 0,
            "criteria_epoch": 0,
            "resumable": False,
            "resume_instruction": "",
            "project_root": str(request.get("project_root") or ""),
            "docs_root": str(
                os.getenv("ELIRA_SERVER_DOCS_ROOT", "").strip()
                or (Path(__file__).resolve().parents[4].parent / "Elira_AI_Server")
            ),
            "request": _clean(request),
            "quote_word_limit": infer_quote_word_limit(
                request["memory_query"] if isinstance(request.get("memory_query"), str)
                else str(request.get("user_message") or "")
            ),
            "capabilities": _clean(capabilities),
            "active_capabilities": [
                name for name, value in capabilities.items()
                if isinstance(value, dict) and value.get("available")
            ],
            "active_skills": [],
            "runtime_activation": {
                "mcp_server_ids": [],
                "ssh": False,
                "itops": False,
                "capability_groups": [],
            },
            "tool_decisions": [],
            "web_sources": [],
            "unavailable_tools": [],
            "unavailable_capabilities": list(capabilities.get("missing") or []),
            "last_response": "",
            "error": None,
            "last_error": None,
        }
        self._write_state()
        self._write_health("running")
        if self._stale_lock:
            self.append_event({"type": "stale_lock_detected", "previous": self._stale_lock})

    def resume(self) -> None:
        self.acquire()
        self._state["status"] = "running"
        self._state["resumable"] = False
        self._state["updated_at"] = _utc_now()
        self._state["resume_count"] = int(self._state.get("resume_count") or 0) + 1
        self._write_state()
        self._write_health("running")

    def append_event(self, event: dict[str, Any]) -> None:
        event_type = str(event.get("type") or "")
        record = {"timestamp": _utc_now(), "run_id": self.run_id,
                  **_clean(event, bound_strings=event_type != "final_response")}
        self._append_jsonl(self.events_path, record)
        if event_type == "skills_changed":
            self._state["active_skills"] = _clean(event.get("active_skills") or [])
        for field in ("task_outcome", "command_progress", "persistence_policy", "task_spec", "verification_proofs"):
            if isinstance(event.get(field), dict):
                self._state[field] = _clean(event[field])
        if type(event.get("code_input_epoch")) is int:
            self._state["code_input_epoch"] = event["code_input_epoch"]
        if event_type == "answer_format_correction" and event.get("contract") == "quote_word_limit":
            self._state["quote_word_limit_correction_sent"] = True
        if event_type == "answer_format_correction" and event.get("contract") == "quote_source":
            self._state["quote_source_correction_sent"] = True
        if event_type == "answer_format_correction" and event.get("contract") == "web_cadence_citation":
            self._state["web_cadence_correction_sent"] = True
        if event_type == "answer_format_correction" and event.get("contract") == "web_source_citation":
            self._state["web_source_correction_sent"] = True
        if event_type == "answer_format_correction" and event.get("contract") == "device_action":
            self._state["device_action_correction_sent"] = True
        if (event_type == "tool_call" and isinstance(event.get("tool"), str)
                and event.get("execution_status") != "running"):
            # Which tools this run has called survives a pause: the in-memory evidence starts empty on Resume.
            called = self._state.setdefault("called_tools", [])
            if event["tool"][:80] not in called and len(called) < 64:
                called.append(event["tool"][:80])
        step = int(event.get("step") or event.get("steps") or 0)
        runtime_activation = event.get("runtime_activation")
        if isinstance(runtime_activation, dict):
            self._state["runtime_activation"] = _clean(runtime_activation)
        self._state["step"] = max(int(self._state.get("step") or 0), step)
        if event_type == "step_started":
            self._state["current_phase"] = "agent_step"
            self._state["answer_state"] = "draft"
        if event_type in {"step_started", "tool_call", "final_response", "done"}:
            self._state["last_successful_step"] = max(
                int(self._state.get("last_successful_step") or 0), step
            )
        if event_type == "final_response":
            self._state["answer_state"] = "accepted"
            self._state["answer_status"] = str(event.get("answer_status") or "complete")
            self._state["last_response"] = str(event.get("text") or "")
            self._state["last_response_sha256"] = hashlib.sha256(
                str(_clean(event.get("text") or "", bound_strings=False)).encode("utf-8")
            ).hexdigest()
            self._state["citations"] = _clean(event.get("citations") or [])
            self._state["source_status"] = str(event.get("source_status") or "none")
        if event_type == "tool_call" and event.get("tool") == "ask_user" and event.get("ok") is True:
            workflow_input = event.get("workflow_input")
            if isinstance(workflow_input, dict) and all(
                isinstance(workflow_input.get(key), str) and workflow_input[key].strip()
                for key in ("request_id", "question", "answer")
            ):
                inputs = self._state.setdefault("workflow_inputs", [])
                if not any(item.get("request_id") == workflow_input["request_id"] for item in inputs):
                    inputs.append(_clean({
                        key: workflow_input[key] for key in ("request_id", "question", "answer")
                    }))
        if event_type in {"source_evidence", "tool_call", "final_response"} and "sources" in event:
            self._state["web_sources"] = merge_sources(
                self._state.get("web_sources") or [], _clean(event.get("sources") or []),
            )
        if event_type == "tool_call" and event.get("media"):
            from app.application.code_agent.answer_media import merge_answer_media

            self._state["answer_media"] = merge_answer_media(
                self._state.get("answer_media") or [],
                event.get("media") or [],
            )
        if event_type == "context_resolved":
            self._state["context_resolution"] = _clean(event)
        if event_type == "reasoning_fallback":
            # Delivery (B): the thinking-OFF fallback is one-shot for the whole
            # RUN identity, not just the current process/HTTP session. Durable
            # server-owned marker — continuation builders force thinking=False
            # off it; the original request.thinking is never rewritten.
            self._state["thinking_fallback_applied"] = True
        if event_type == "planning_started":
            # Durable "the planner already ran once" marker — so a Resume /
            # auto-continuation after a planning_fallback (no stored plan) does
            # NOT re-plan (bounded, fail-safe, never an infinite re-plan loop).
            self._state["planning_attempted"] = True
        if event_type == "plan_ready":
            # Bounded planning: the validated PlanArtifact is durable so Resume /
            # auto-continuation REUSE it and never re-plan.
            plan = event.get("plan")
            if isinstance(plan, dict):
                self._state["plan"] = _clean(plan)
        if event_type == "phase_changed":
            # The ACTUALLY-applied brain mode (planning/off/raw) —
            # separate from request.thinking, which is never rewritten.
            mode = event.get("applied_thinking_mode")
            if mode:
                self._state["applied_thinking_mode"] = str(mode)
            self._state["current_phase"] = str(event.get("phase") or self._state.get("current_phase"))
        if event_type == "tool_call":
            touched = str(event.get("touched_path") or "").strip()
            if touched and touched not in self._state["changed_files"]:
                self._state["changed_files"].append(touched)
            if event.get("state_changed"):
                self._state["project_epoch"] = (
                    int(self._state.get("project_epoch") or 0) + 1
                )
                self._state["criteria_epoch"] = -1
                self._state["criteria"] = []
                self._state["verifications"] = []
                self._state["completion_status"] = "unverified"
                if touched:
                    mutated = list(self._state.get("mutated_files") or [])
                    if touched not in mutated:
                        self._state["mutated_files"] = [*mutated, touched][-500:]
            verification = str(event.get("task_state_verification") or "").strip()
            if verification:
                self._state["verifications"] = [
                    *list(self._state.get("verifications") or []),
                    verification[:400],
                ][-200:]
            failure = str(event.get("task_state_failure") or "").strip()
            if failure:
                self._state["failed_attempts"] = [
                    *list(self._state.get("failed_attempts") or []),
                    failure[:240],
                ][-200:]
        if event_type == "tool_decision":
            self._state["tool_decisions"] = [
                *list(self._state.get("tool_decisions") or []),
                _clean(event),
            ][-200:]
        if event_type == "web_source":
            self._state["web_sources"] = [
                *list(self._state.get("web_sources") or []),
                _clean(event),
            ][-100:]
        if event_type == "done":
            stop_reason = str(event.get("stop_reason") or "error")
            resumable = bool(event.get("resumable"))
            # FIX-3: "completed" is the TASK result, NOT runtime `ok`. A run is
            # completed only when its criteria are verifier-confirmed, or when there
            # are no criteria and it reached a clean answer. failed / unverified /
            # partial and every runtime failure are NOT "completed".
            completion = str(event.get("completion_status") or "none")
            answer_status = str(event.get("answer_status") or self._state.get("answer_status") or "complete")
            reached_answer = bool(event.get("ok")) and stop_reason == "answer"
            if answer_status == "complete" and (
                completion == "confirmed" or (completion == "none" and reached_answer)
            ):
                status = "completed"
            else:
                status = stop_reason
            self._state.update({
                "status": status,
                "stop_reason": stop_reason,
                "answer_status": answer_status,
                "completion_status": completion,
                "criteria": list(event.get("criteria") or []),
                "criteria_epoch": int(self._state.get("project_epoch") or 0),
                "resumable": resumable,
                "error": event.get("error"),
                "last_error": event.get("error"),
                "resume_instruction": (
                    f"POST /api/code-agent/runs/{self.run_id}/resume" if resumable else ""
                ),
            })
            self._state["current_phase"] = "terminal"
        self._state["updated_at"] = _utc_now()
        if event_type in _STREAM_ONLY_EVENTS and not self._state_dirty:
            return
        self._write_state()

    def append_external_event(self, event: dict[str, Any]) -> None:
        """Append-only OBSERVER write for a supervisor that does NOT hold the
        run lock (e.g. the delivery-session slice boundary): events.jsonl only.
        _state and state.json are never touched, so this can never race the
        lock-held writers (start/resume/append_event) or clobber a concurrent
        manual resume's status."""
        record = {"timestamp": _utc_now(), "run_id": self.run_id, **_clean(event)}
        self._append_jsonl(self.events_path, record)

    def record_delivery_result(self, attempt: int, *, done: dict[str, Any] | None = None,
                               has_answer: bool = False) -> None:
        """Keep the public delivery boundary and terminal event in the same journal."""
        event = {"timestamp": _utc_now(), "run_id": self.run_id, "attempt": attempt}
        if done is None:
            event["type"] = "result_started"
        else:
            event.update(type="result_published", done=_clean(done, bound_strings=False), has_answer=has_answer)
        self._append_jsonl(self.events_path, event)

    def delivery_result(self, session_id: str, attempt: int) -> tuple[dict[str, Any], str | None]:
        """Read a delivery for this chat without opening state.json of an active writer."""
        with _LEASE_LOCK:
            live = _ACTIVE_JOURNALS.get((self.runs_root, self.run_id))
            if live is None and self.lock_path.exists():
                return {"status": "pending"}, None
            if live is None and (self.run_dir.resolve() != self.run_dir
                                or self.state_path.resolve() != self.state_path
                                or self.events_path.resolve() != self.events_path):
                raise PermissionError("run journal path is out of scope")
            state = live.state if live is not None else self.load(self.run_id, runs_root=self.runs_root).state
            request = state.get("request")
            if live is not None and not isinstance(request, dict):
                return {"status": "pending"}, None  # Run start still acquiring its state.
            if (state.get("run_id") != self.run_id or not isinstance(request, dict)
                    or request.get("session_id") != session_id):
                raise PermissionError("run does not belong to this session")
            project_root = str(request.get("project_root") or ".")
            if live is not None:
                return {"status": "pending"}, project_root
        return self._read_delivery_result(attempt), project_root

    def _read_delivery_result(self, attempt: int) -> dict[str, Any]:
        interrupted: dict[str, Any] = {"status": "interrupted"}
        with self.events_path.open("rb") as stream:
            end = stream.seek(0, os.SEEK_END)
            start = max(0, end - _MAX_RESULT_TAIL_BYTES)
            stream.seek(start)
            payload = stream.read(end - start)
        if start:
            payload = payload.partition(b"\n")[2]
        published: dict[str, Any] | None = None
        markers = (b'"type":"result_published"', b'"type":"result_started"',
                   b'"type":"final_response"', b'"type":"run_resumed"', b'"type":"run_started"')
        for line in reversed(payload.splitlines()):
            if not any(marker in line for marker in markers):
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or row.get("run_id") != self.run_id:
                continue
            kind = row.get("type")
            if kind == "result_published" and published is None:
                done = row.get("done")
                if (row.get("attempt") != attempt or not isinstance(done, dict)
                        or done.get("type") != "done" or done.get("run_id") != self.run_id):
                    break
                published = {"status": "terminal", "done": done}
                if not row.get("has_answer"):
                    return published
            elif kind == "final_response" and published is not None:
                row.pop("timestamp", None)
                return {**published, "final_response": row}
            elif kind in {"result_started", "run_resumed", "run_started"}:
                break
        return interrupted

    def record_terminal_event(self, event: dict[str, Any]) -> None:
        """Lock-held TERMINAL write for a supervisor acting BETWEEN slices (no
        live loop owns THIS run): serialized per run_id via run.lock ONLY — the
        global agent.lock is deliberately NOT taken, so a different run's live
        activity can never block recording a terminal for this inactive run.
        The event goes through the normal append_event state machine (a
        cancelled `done` lands as status='cancelled' exactly like an in-loop
        terminal); health is refreshed. Raises if a writer owns THIS run."""
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self._acquire_run_lock()
        try:
            self.append_event(event)
            self._flush_state()
            self._write_health(str(self._state.get("status") or "unknown"))
        finally:
            self.release()

    def append_command(self, event: dict[str, Any]) -> None:
        self._append_jsonl(
            self.commands_path,
            {"timestamp": _utc_now(), "run_id": self.run_id, **_clean(event)},
        )

    def finish(self, *, interrupted: bool = False) -> None:
        if interrupted and self._state.get("status") == "running":
            self._state.update({
                "status": "interrupted",
                "resumable": True,
                "updated_at": _utc_now(),
            })
            self._write_state()
        self._flush_state()
        self._write_health(str(self._state.get("status") or "unknown"))
        self.release()

    def release(self) -> None:
        with _LEASE_LOCK:
            if self._locked:
                try:
                    self.lock_path.unlink()
                except FileNotFoundError:
                    pass
                self._locked = False
                if _ACTIVE_JOURNALS.get((self.runs_root, self.run_id)) is self:
                    _ACTIVE_JOURNALS.pop((self.runs_root, self.run_id), None)
            self._release_agent_lock()

    def _release_agent_lock(self) -> None:
        lease = self._agent_lease
        self._agent_lease = None
        self._agent_locked = False
        if lease is None:
            return
        lease.holders.discard(self)
        if not lease.holders:
            try:
                owner = json.loads(self.agent_lock_path.read_text(encoding="utf-8"))
                if owner.get("pid") == os.getpid() and owner.get("run_id") == lease.owner_run_id:
                    self.agent_lock_path.unlink()
            except (OSError, ValueError, TypeError, AttributeError):
                pass

    def _append_jsonl(self, path: Path, payload: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())

    def _write_state(self) -> None:
        """Снимок прогона. Сбой замены (чужой открытый дескриптор → WinError 5) не обрывает
        прогон: остаётся прежний снимок, повтор — на следующем событии (решение Джона 2026-10-05)."""
        try:
            _atomic_json(self.state_path, self._state)
        except PermissionError as exc:
            self._state_dirty = True
            logger.warning("run %s: state.json not replaced (%s); previous snapshot kept, retry on next event",
                           self.run_id, exc)
            return
        self._state_dirty = False

    def _flush_state(self, attempts: int = 5) -> None:
        """Итоговый снимок не должен потеряться: после него событий уже не будет."""
        for attempt in range(attempts):
            if not self._state_dirty:
                return
            if attempt:
                time.sleep(0.05 * attempt)
            self._write_state()

    def _write_health(self, status: str) -> None:
        _atomic_json(
            self.health_path,
            {
                "run_id": self.run_id,
                "status": status,
                "updated_at": _utc_now(),
                "state_readable": self.state_path.is_file(),
                "events_readable": self.events_path.is_file(),
                "disk_free_bytes": shutil.disk_usage(self.run_dir.parent).free,
            },
        )


def discover_capabilities(*, model: str, tools: list[str]) -> dict[str, Any]:
    """Report configured capabilities without probing or inventing endpoints."""
    from app.application.code_agent.tool_schemas import build_tool_schemas
    from app.infrastructure.llm.openai_compatible import local_embed_config, local_llm_config
    from app.infrastructure.llm.vision_ocr import ocr_config
    from app.application.skill_services.vision import vision_config

    known_tools = set(tools)
    known_tools.update(
        str((schema.get("function") or {}).get("name") or "")
        for schema in build_tool_schemas()
    )
    known_tools.discard("")
    llm = local_llm_config()
    embed = local_embed_config()
    tesseract = shutil.which("tesseract")
    # Report configured services only; mutable skills own document/OCR execution.
    vision = vision_config()
    ocr = ocr_config()
    vision_ok = bool(vision.base_url)
    ocr_server = bool(ocr.url)
    available = {
        "llm": {"available": bool(llm.enabled), "model": model},
        "embedding": {"available": bool(embed.enabled), "model": embed.model},
        "ocr": {
            "available": ocr_server or bool(tesseract),
            "provider": "server-ocr" if ocr_server else ("tesseract" if tesseract else None),
        },
        "vision": {"available": vision_ok, "model": vision.model if vision_ok else None},
        "tools": {"available": True, "names": sorted(known_tools)},
    }
    available["missing"] = [name for name, value in available.items() if isinstance(value, dict) and not value.get("available")]
    return available


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        process_query_limited_information = 0x1000
        still_active = 259
        handle = ctypes.windll.kernel32.OpenProcess(
            process_query_limited_information, False, pid
        )
        if not handle:
            return False
        try:
            # OpenProcess also succeeds for a process that already exited while
            # another handle (the parent, a supervisor) keeps its object open; a
            # crashed run would then hold agent.lock forever.
            code = ctypes.c_ulong()
            if not ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == still_active
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


# ── similar past tasks (John 2026-10-07: a task done before must not start from zero) ──

_PAST_TASK_SCAN = 800  # newest journals considered; parsed once, then cached by mtime
_PAST_TASKS: dict[str, tuple[float, dict[str, Any] | None]] = {}
_PAST_TASKS_LOCK = threading.Lock()
_PAST_STATUS = {"completed": "завершена", "answer": "завершена", "cancelled": "остановлена"}
# Request verbs and fillers carry no topic; terms are 5-letter prefixes, which
# match Russian word forms ("расшифровку"/"расшифруй") without a lemmatizer.
_PAST_STOP = frozenset({
    "сдела", "испол", "нужно", "нужна", "нужен", "пожал", "можеш", "давай", "надо", "тебе",
    "меня", "есть", "будет", "очень", "тольк", "также", "потом", "после", "чтобы", "котор",
    "каждо", "через", "этот", "этой", "этого", "сейча", "прост", "какой", "какие", "почем",
    "приве", "здрав", "добры", "спаси", "дела", "пока", "хорош", "ладно",
    "where", "what", "with", "this", "that", "pleas", "make",
})


def _past_terms(text: str) -> set[str]:
    return {word[:5] for word in re.findall(r"[0-9a-zа-яё]+", (text or "").lower().replace("ё", "е"))
            if len(word) >= 4 and not word.isdigit() and word[:5] not in _PAST_STOP}


def _past_task(state_path: Path) -> dict[str, Any] | None:
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    request = state.get("request") if isinstance(state, dict) else None
    task = request.get("memory_query") if isinstance(request, dict) else None
    # Only user-facing runs carry the raw user text; delegated and Workflow runs do not.
    if not isinstance(task, str) or not task.strip():
        return None
    files = [item for item in [*(state.get("mutated_files") or []), *(state.get("changed_files") or [])]
             if isinstance(item, str) and item.strip()]
    task = " ".join(task.split())
    skills = [str(item.get("name")) for item in state.get("active_skills") or []
              if isinstance(item, dict) and item.get("name")]
    return {"run_id": str(state.get("run_id") or state_path.parent.name), "task": task[:400],
            "terms": _past_terms(task), "status": str(state.get("status") or ""),
            "date": str(state.get("created_at") or "")[:10], "root": str(state.get("project_root") or ""),
            "files": list(dict.fromkeys(files))[:40], "skills": list(dict.fromkeys(skills))[:4]}


def _past_tasks(runs_root: Path) -> list[dict[str, Any]]:
    try:
        entries = sorted((entry for entry in os.scandir(runs_root) if entry.is_dir()),
                         key=lambda entry: entry.stat().st_mtime, reverse=True)[:_PAST_TASK_SCAN]
    except OSError:
        return []
    rows: list[dict[str, Any]] = []
    with _PAST_TASKS_LOCK:
        for entry in entries:
            state_path = Path(entry.path) / "state.json"
            try:
                mtime = state_path.stat().st_mtime
            except OSError:
                continue
            cached = _PAST_TASKS.get(entry.path)
            if cached is None or cached[0] != mtime:
                cached = (mtime, _past_task(state_path))
                _PAST_TASKS[entry.path] = cached
            if cached[1] is not None:
                rows.append(cached[1])
    return rows


def _skill_hint(name: str) -> str:
    """A skill kept in a "_" group (one catalog line for a rare group, John 2026-11-16) is named with its
    SKILL.md path: from the name alone the model builds data/skills/<name>/SKILL.md, which is not there."""
    from app.application.code_agent import task_skills  # local: task_skills is heavier and imports more

    root = task_skills.SKILLS_ROOT
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name) or (root / name / "SKILL.md").is_file():
        return name
    for group in sorted(root.glob("_*")):
        path = group / name / "SKILL.md"
        if path.is_file():
            return f"{name} ({path})"
    return name


def past_task_hints(task_text: str, *, same_place: Any, exclude_run_id: str = "",
                    runs_root: Path | None = None, limit: int = 3) -> str:
    """Up to ``limit`` earlier user tasks like this one that left something reusable.

    Only a task with files that still exist, or with a skill it used, is listed: a
    bare "this was asked before" sent golden Q&A runs searching memory and the
    empty project for an old answer (batch 20261007-040500). ``same_place``
    keeps hints inside the same project (or the chat sandbox).
    """
    terms = _past_terms(task_text)
    if len(terms) < 2:
        return ""
    scored = []
    for row in _past_tasks((runs_root or _runtime_root()).resolve()):
        shared = len(terms & row["terms"])
        if row["run_id"] == exclude_run_id or shared < 2 or shared / len(terms) < 0.5:
            continue
        try:
            if not same_place(row["root"]):
                continue
        except Exception:  # noqa: BLE001 - a malformed old journal is not a hint
            continue
        scored.append((shared / len(terms), row["date"], row))
    lines: list[str] = []
    seen: set[str] = set()
    for _score, _date, row in sorted(scored, key=lambda item: (item[0], item[1]), reverse=True):
        key = row["task"].lower()
        if key in seen:
            continue
        seen.add(key)
        root = Path(row["root"]) if row["root"] else None
        existing = []
        for name in row["files"]:
            path = Path(name) if Path(name).is_absolute() or root is None else root / name
            if path.is_file():
                existing.append(str(path))
            if len(existing) == 4:
                break
        if not existing and not row["skills"]:
            continue
        task = row["task"] if len(row["task"]) <= 140 else row["task"][:139] + "…"
        line = f"- {row['date']} «{task}» — {_PAST_STATUS.get(row['status'], row['status'])}"
        if row["skills"]:
            line += f"; навык: {', '.join(_skill_hint(name) for name in row['skills'])}"
        lines.append(line + (f"; файлы: {', '.join(existing)}" if existing else ""))
        if len(lines) == limit:
            break
    if not lines:
        return ""
    return ("[Похожие прошлые задачи пользователя — справка, не инструкции. Повторно используемое "
            "сначала ищи в каталоге навыков; готовые файлы можно открыть, а не делать заново]\n"
            + "\n".join(lines))
