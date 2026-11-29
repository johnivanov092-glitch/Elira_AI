"""HTTP entrypoint for the tool-using code agent.

Endpoints:
  POST /api/code-agent/stream    — SSE: yields run_started / step_started /
                                   tool_call / final_response / done events
  POST /api/code-agent/cancel    — flip the cancel flag for a running run_id
  GET  /api/code-agent/project-prompt?project_root=...  — read .elira/agent.md
  PUT  /api/code-agent/project-prompt                   — write it
"""
from __future__ import annotations

from app.utils.json_values import object_dict

import json
import asyncio
import logging
import re
import uuid
from itertools import chain
from typing import Any, Callable, Iterator, Literal, Optional
from urllib.parse import urlparse, urlunparse

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from app.application.code_agent.loop_helpers import SessionInputError, queue_session_input, session_active, session_user_inputs
from starlette.background import BackgroundTask

from app.application.code_agent.agent_loop import (
    DEFAULT_MODEL,
    _CODE_AGENT_BASE_TOOLS,
    get_project_prompt,
    init_project_prompt,
    index_project,
    project_corpus_status,
    recall_from_rag,
    request_cancel,
    set_project_prompt,
    summarize_history,
)
from app.application.code_agent.delivery_session import (
    request_session_cancel,
    stream_delivery_session,
    stream_resume_session,
)
from app.application.code_agent.run_journal import RunJournal
from app.application.code_agent import sessions as session_store
from app.application.code_agent.archive import (
    ArchiveError,
    FolderEmpty,
    FolderNotFound,
    build_folder_archive,
)
from app.application.media.resource_context import (
    inject_resource_context, resolve_resource_refs, with_resource_tools,
)
from app.application.library.runtime import inject_library_context
from app.application.persona.service import PersonaPostTurnObservation
from app.core.data_files import data_subdir
from app.core.persona_defaults import DEFAULT_PROFILE
from app.application.it_ops import helpnet_agent
from app.infrastructure.it_ops import support as helpnet_store

router = APIRouter(prefix="/api/code-agent", tags=["code-agent"])
logger = logging.getLogger(__name__)


def _helpnet_checked(action, *args, **kwargs):
    try:
        return action(*args, **kwargs)
    except helpnet_store.Rejected as exc:
        raise HTTPException(exc.status, str(exc)) from exc

CodeAgentMode = Literal["code", "search"]
_FAVICON_MAX_BYTES = 128 * 1024
_ANSWER_IMAGE_MAX_BYTES = 8 * 1024 * 1024


def _base_tools_for_mode(mode: CodeAgentMode) -> tuple[str, ...] | None:
    if mode == "search":
        # Start with retrieval; mixed tasks load project/resources through the
        # same capability registry when they need to create a result.
        return ("capability_load", "read_file", "run_bash")
    return None


def _base_tools_for_request(
    mode: CodeAgentMode,
    resource_refs: list[dict] | None,
) -> tuple[str, ...] | None:
    """Add attachment-processing hints to the request capability snapshot."""
    configured = _base_tools_for_mode(mode)
    if not resource_refs:
        return configured
    return with_resource_tools(configured if configured is not None else _CODE_AGENT_BASE_TOOLS)


def _inject_library_context(message: str, *, query: str | None = None) -> str:
    """Compatibility wrapper around the Library-owned prompt formatter."""
    return inject_library_context(message, query=query)


class CodeAgentAttachment(BaseModel):
    ok: bool = True
    filename: str = ""
    kind: str = "document"
    text: str = ""
    chars: int = 0
    note: Optional[str] = None


def _inject_attachment_context(message: str, attachments: list[CodeAgentAttachment] | None) -> str:
    """Fold parsed attachment text into the core user message.

    Mirrors the old chat stream path: OCR/vision/document parsing happens before
    this request, and the code-agent receives only bounded text metadata.
    """
    blocks: list[str] = []
    for attachment in attachments or []:
        text = str(attachment.text or "").strip()
        if not text:
            continue
        kind = str(attachment.kind or "document").strip() or "document"
        filename = str(attachment.filename or "attachment").strip() or "attachment"
        if kind == "audio":
            blocks.append(
                f"[ВЛОЖЕНИЕ — аудиозапись «{filename}», УЖЕ автоматически распознанная в текст "
                f"(сервер сделал speech-to-text). Ниже — готовая расшифровка этой записи. Если "
                f"пользователь просит «расшифруй / прочитай запись / что там» — ответ это и есть: "
                f"приведи этот текст ДОСЛОВНО, слово в слово, без пересказа и без правок (чистить "
                f"повторы/слова-паразиты или сокращать — ТОЛЬКО если попросят явно). НЕ говори, что "
                f"не умеешь работать с аудио, и НЕ проси прислать файл — звук уже распознан.]\n"
                f"РАСШИФРОВКА:\n{text}"
            )
        else:
            blocks.append(f"[{kind}: {filename}]\n{text}")
    if not blocks:
        return message
    attachment_block = "\n\n".join(blocks)
    return f"{message.strip()}\n\n{attachment_block}" if message.strip() else attachment_block


class ResourceRefIn(BaseModel):
    # The client sends the ResourceRef it got from /api/media/resources. Only the
    # resource_id is trusted; the server re-derives every other field from the
    # store, so a client can't spoof the metadata shown to the model.
    model_config = {"extra": "ignore"}
    resource_id: str = ""


def _bind_run_resources(run_id: str, session_id: str | None,
                        resources: list["ResourceRefIn"] | None) -> list[dict]:
    """Resolve attached durable ids to authoritative metadata.

    ``run_id`` and ``session_id`` remain accepted for wire compatibility. Durable
    resources are no longer an authorization scope: any known resource id may be
    used by the local Workflow and the tool runtime resolves it directly.
    """
    del run_id, session_id
    return resolve_resource_refs(getattr(item, "resource_id", "") for item in resources or [])


def _unavailable_resource_ids(resources: list[ResourceRefIn] | None, refs: list[dict]) -> list[str]:
    resolved = {ref["resource_id"] for ref in refs}
    return list(dict.fromkeys(
        item.resource_id.strip() for item in resources or []
        if item.resource_id.strip() and item.resource_id.strip() not in resolved
    ))


_inject_resource_context = inject_resource_context


def _resolve_project_root(raw: str | None, session_id: object = None) -> str:
    """Default an empty/blank project_root to this chat's scratch folder.

    One root sandbox, data/agent_workspace, with a folder per chat (John
    2026-10-07): a chat's files no longer pile up with every other chat's.
    Reusable tools belong to the shared skills folder, not to a chat folder.
    Never falls back to the backend's own cwd.
    """
    p = (raw or "").strip()
    if p:
        return p
    root = data_subdir("agent_workspace")
    chat = str(session_id or "").strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{1,80}", chat):
        folder = root / "chats" / chat
        folder.mkdir(parents=True, exist_ok=True)
        return str(folder)
    return str(root)


def _favicon_url_for_source(raw_url: str) -> str:
    parsed = urlparse((raw_url or "").strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise HTTPException(status_code=400, detail="url must be an absolute http(s) URL")
    return urlunparse((parsed.scheme, parsed.netloc, "/favicon.ico", "", "", ""))


def _favicon_media_type(content_type: str, content: bytes) -> str:
    media_type = (content_type or "").split(";", 1)[0].strip().lower()
    if media_type.startswith("image/"):
        return media_type
    if content.startswith(b"\x00\x00\x01\x00"):
        return "image/x-icon"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    return ""


def _answer_image_media_type(_content_type: str, content: bytes) -> str:
    """Allow inert raster formats only; SVG/HTML never crosses the proxy."""
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(content) >= 12 and content.startswith(b"RIFF") and content[8:12] == b"WEBP":
        return "image/webp"
    if len(content) >= 12 and content[4:8] == b"ftyp" and content[8:12] in {b"avif", b"avis"}:
        return "image/avif"
    return ""


def _proxy_remote_image(
    url: str,
    *,
    max_bytes: int,
    timeout: int,
    cache_seconds: int,
    media_type_resolver: Callable[[str, bytes], str],
) -> Response:
    """Fetch one HTTP(S) raster image with bounded body/redirect handling."""
    from app.core.http_urls import check_ssrf

    ssrf_reason = check_ssrf(url)
    if ssrf_reason:
        raise HTTPException(status_code=400, detail=f"Invalid URL: {ssrf_reason}")

    try:
        import requests
        with requests.get(
            url,
            headers={"User-Agent": "EliraAI/1.0"},
            timeout=timeout,
            allow_redirects=False,
            stream=True,
        ) as resp:
            if resp.status_code != 200:
                return Response(status_code=204)
            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_content(chunk_size=64 * 1024):
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    return Response(status_code=204)
                chunks.append(chunk)
            content = b"".join(chunks)
            media_type = media_type_resolver(resp.headers.get("content-type", ""), content)
            if not content or not media_type:
                return Response(status_code=204)
            return Response(
                content=content,
                media_type=media_type,
                headers={
                    "Cache-Control": f"public, max-age={cache_seconds}",
                    "X-Content-Type-Options": "nosniff",
                },
            )
    except Exception:
        return Response(status_code=204)


class ConversationMessage(BaseModel):
    role: str = Field(..., description="user or assistant")
    content: str
    resources: list[ResourceRefIn] | None = None


def _prepare_conversation_history(
    messages: list[ConversationMessage] | None,
    *,
    run_id: str,
    session_id: str | None,
) -> tuple[list[dict], list[dict]]:
    """Resolve only explicit historical user refs, keeping metadata on its turn."""
    history: list[dict] = []
    resources: dict[str, dict] = {}
    for message in messages or []:
        content = message.content
        if message.role == "user" and message.resources:
            refs = _bind_run_resources(run_id, session_id, message.resources)
            content = _inject_resource_context(
                content, refs, historical=True,
                unavailable=_unavailable_resource_ids(message.resources, refs),
            )
            resources.update((ref["resource_id"], ref) for ref in refs)
        history.append({"role": message.role, "content": content})
    return history, list(resources.values())


class CodeAgentRequest(BaseModel):
    message: str = Field(..., description="User task for the code agent")
    project_root: str = Field(..., description="Absolute path to the project directory")
    working_dir: Optional[str] = Field(default=None, description="Optional subdirectory inside project_root")
    # P9.3: "auto" routes through the shared model order (route='code') server-side;
    # an explicit model is preserved. (CodeAgentStreamRequest inherits this.)
    model: str = Field(default="auto")
    num_ctx: Optional[int] = Field(default=None, ge=1024)
    mode: CodeAgentMode = Field(default="code", description="Composer mode: code or search")
    auto_remember: bool = Field(default=True, description="Save a short summary of successful turns into RAG")
    conversation_history: list[ConversationMessage] | None = None
    attachments: list[CodeAgentAttachment] | None = None
    session_id: Optional[str] = Field(
        default=None,
        description="Client session id retained for transcript, resource, and persona-learning provenance.",
    )
    resources: list[ResourceRefIn] | None = Field(
        default=None,
        description="Durable resource refs (by resource_id) available to this run; the "
        "model reads them via explicit resource tools, never as auto-extracted text.",
    )
    source_run_ids: list[str] = Field(default_factory=list, max_length=8)
    history_run_id: Optional[str] = Field(default=None, max_length=128)
    profile_name: str = Field(
        default="",
        description="Ignored: Elira has one live persona; kept so older clients keep working.",
    )


class CodeAgentStreamRequest(CodeAgentRequest):
    helpnet_device: str | None = Field(default=None, pattern=r"^client-[a-f0-9]{24}$")
    helpnet_service: bool = Field(
        default=False,
        description="Helpnet only: a run started by an operator-side script. It sees no PC chat history and "
        "never becomes the model's history of that chat; the operator still sees it. Confirmed by the "
        "X-Helpnet-Service response header (an older server silently drops this field).",
    )
    run_id: Optional[str] = Field(default=None, description="Client-provided ID; needed if you want to /cancel later")
    permission_mode: Literal["ask", "accept_edits", "bypass"] = Field(
        default="ask",
        description="Approval policy: ask (pause on every change), accept_edits "
        "(run ordinary edits and ask only for dangerous/unknown-impact work), bypass (the local Workflow "
        "UI choice authorizes every registered tool call without approval pauses).",
    )
    thinking: bool = Field(
        default=False,
        description="Legacy reasoning toggle. True maps to reasoning_effort=xhigh; "
        "false maps to none when reasoning_effort is omitted.",
    )
    reasoning_effort: Optional[Literal["none", "low", "medium", "xhigh"]] = Field(
        default=None,
        description="Qwen per-run reasoning depth. Overrides the legacy "
        "thinking bool. The none level fully disables reasoning. "
        "Reasoning streams as separate reasoning_delta events.",
    )


def _persona_observation(
    *,
    dialog_id: str,
    session_id: object,
    profile_name: str,
    model_name: str,
    user_input: str,
) -> PersonaPostTurnObservation | None:
    """Build an observation only for a server-owned user chat session."""
    trusted_session_id = str(session_id or "").strip()
    if not trusted_session_id:
        return None
    try:
        if session_store.get_session(trusted_session_id) is None:
            return None
    except Exception:
        logger.warning(
            "persona provenance check failed for session %s",
            trusted_session_id,
            exc_info=True,
        )
        return None
    return PersonaPostTurnObservation(
        dialog_id=dialog_id,
        session_id=trusted_session_id,
        profile_name=profile_name,
        model_name=model_name,
        user_input=user_input,
    )


class CodeAgentCancelRequest(BaseModel):
    run_id: str
    helpnet_device: str | None = Field(default=None, pattern=r"^client-[a-f0-9]{24}$")


class ProjectPromptWriteRequest(BaseModel):
    project_root: str
    content: str


class ProjectPromptInitRequest(BaseModel):
    project_root: str
    content: Optional[str] = None


class SummarizeHistoryRequest(BaseModel):
    messages: list[ConversationMessage]
    model: str = Field(default=DEFAULT_MODEL)
    num_ctx: Optional[int] = Field(default=None, ge=1024)


class SummarizeHistoryResponse(BaseModel):
    ok: bool
    summary: str
    turn_count: int
    error: Optional[str] = None


class IndexProjectRequest(BaseModel):
    project_root: str
    patterns: Optional[list[str]] = None
    replace: bool = True


class RecallRequest(BaseModel):
    query: str
    top_k: int = Field(default=10, ge=1, le=50)
    min_score: float = Field(default=0.3, ge=0.0, le=1.0)
    project_root: Optional[str] = Field(default=None, description="Optional project path for scoped recall")


def _sse_format(event: dict[str, Any]) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


def _recoverable_sse(
    events: Iterator[dict[str, Any]], *, run_id: str, session_id: str | None, attempt: int,
    persona_observation: PersonaPostTurnObservation | None = None,
) -> Iterator[str]:
    """Finish journal and public terminal projection before yielding an accepted answer."""
    journal = None
    final_response = None
    try:
        for event in events:
            kind = event.get("type")
            if kind in {"run_started", "run_resumed"}:
                if journal is None and session_id:
                    try:
                        journal = RunJournal(run_id)
                        journal.record_delivery_result(attempt)
                    except (OSError, ValueError):
                        logger.warning("Could not record delivery start for %s", run_id, exc_info=True)
                        journal = None
                if kind == "run_resumed":
                    # Internal delivery slices keep the same public attempt token.
                    event = {**event, "attempt": attempt}
            if persona_observation is not None:
                persona_observation.record_event(event)
            if kind == "final_response":
                final_response = event
                continue
            if kind == "done":
                if journal is not None and event.get("run_id") == run_id:
                    try:
                        journal.record_delivery_result(attempt, done=event, has_answer=final_response is not None)
                    except OSError:
                        logger.warning("Could not record delivery result for %s", run_id, exc_info=True)
                if final_response is not None:
                    yield _sse_format(final_response)
                yield _sse_format(event)
                return
            yield _sse_format(event)
    finally:
        close = getattr(events, "close", None)
        if callable(close):
            close()


def _composer_workflow_run_id(code_agent_run_id: str) -> str:
    from app.application.workflows.request_lifecycle import code_agent_workflow_root_run_id

    return code_agent_workflow_root_run_id(code_agent_run_id)


def _composer_workflow_attempt_run_id(
    code_agent_run_id: str,
    attempt_number: int,
) -> str:
    root_run_id = _composer_workflow_run_id(code_agent_run_id)
    return f"{root_run_id}-a{attempt_number}-{uuid.uuid4().hex[:8]}"


def _cancel_live_run(run_id: str) -> bool:
    """Stop the delivery session and whichever live slice currently owns it."""
    session_found = request_session_cancel(run_id)
    runtime_found = request_cancel(run_id)
    return session_found or runtime_found


def _stream_with_workflow_requests(
    events,
    *,
    code_agent_run_id: str,
    permission_mode: str,
    workflow_run_id: str | None = None,
    workflow_root_run_id: str | None = None,
    workflow_attempt_number: int = 1,
):
    """Project direct-stream requests into the durable Workflow control plane."""
    from app.application.workflows.db_path import get_workflow_db_path
    from app.application.workflows.request_lifecycle import (
        finish_code_agent_workflow_run,
        pause_workflow_for_request,
        start_code_agent_workflow_run,
    )
    from app.application.workflows.step_results import WorkflowRequestSpec
    from app.application.workflows.store import get_workflow_run, init_db

    db_path = get_workflow_db_path()
    init_db(db_path=db_path)
    event_iterator = iter(events)
    try:
        first_event = next(event_iterator)
    except StopIteration:
        return
    if (
        str(first_event.get("type") or "") == "done"
        and str(first_event.get("error") or "")
        == "delivery_session_already_active"
    ):
        # This response belongs to the rejected second reader, not to the
        # attempt already executing under the same code-agent run id.
        yield first_event
        return
    root_workflow_run_id = workflow_root_run_id or _composer_workflow_run_id(
        code_agent_run_id
    )
    workflow_run_id = workflow_run_id or root_workflow_run_id
    workflow_run = start_code_agent_workflow_run(
        db_path=db_path,
        workflow_run_id=workflow_run_id,
        code_agent_run_id=code_agent_run_id,
        permission_mode=permission_mode,
        workflow_root_run_id=root_workflow_run_id,
        attempt_number=workflow_attempt_number,
    )
    terminal_seen = False
    try:
        for event in chain((first_event,), event_iterator):
            event_type = str(event.get("type") or "")
            request_spec: WorkflowRequestSpec | None = None
            if event_type == "workflow_request":
                raw_request = event.get("request")
                request = raw_request if isinstance(raw_request, dict) else {}
                request_spec = WorkflowRequestSpec(
                    kind=str(request.get("kind") or "input"),
                    message=str(request.get("message") or ""),
                    schema=(
                        object_dict(request.get("schema"))
                    ),
                    sensitive=bool(request.get("sensitive")),
                    provider_ref=str(event.get("response_id") or ""),
                )
            if request_spec is not None:
                current = get_workflow_run(
                    db_path=db_path,
                    run_id=workflow_run_id,
                ) or workflow_run
                pause_workflow_for_request(
                    db_path=db_path,
                    run=current,
                    step_id="agent",
                    request_spec=request_spec,
                )
                # The global Workflow tray is the sole request UI. Keep the
                # direct transcript free of a second approval/question card.
                continue
            if event_type in {
                "question_pending",
                "question_wait",
                "workflow_request_wait",
            }:
                continue
            if event_type == "done":
                terminal_seen = True
                finish_code_agent_workflow_run(
                    db_path=db_path,
                    workflow_run_id=workflow_run_id,
                    done_event=event,
                )
            yield event
    except Exception as exc:
        terminal_seen = True
        finish_code_agent_workflow_run(
            db_path=db_path,
            workflow_run_id=workflow_run_id,
            done_event={
                "ok": False,
                "stop_reason": "error",
                "error": str(exc),
            },
        )
        raise
    finally:
        cleanup_error: Exception | None = None
        if not terminal_seen:
            # A chat switch keeps its reader alive in backgroundRuns and never
            # reaches this finalizer. Reaching it means the transport actually
            # disappeared, so stop both the delivery session and its live slice
            # before closing the durable Workflow projection.
            try:
                _cancel_live_run(code_agent_run_id)
            except Exception as exc:
                cleanup_error = exc
        # Closing at the yielded terminal event still leaves the owned iterator
        # suspended. Release it on every exit, without cancelling a finished run.
        close_events = getattr(events, "close", None)
        if callable(close_events):
            try:
                close_events()
            except Exception as exc:
                if cleanup_error is None:
                    cleanup_error = exc
                logger.warning(
                    "code-agent stream cleanup failed for %s",
                    code_agent_run_id,
                    exc_info=True,
                )
        if not terminal_seen:
            finish_code_agent_workflow_run(
                db_path=db_path,
                workflow_run_id=workflow_run_id,
                done_event={
                    "ok": False,
                    "stop_reason": "cancelled",
                    "error": "code-agent stream closed",
                },
            )
        if cleanup_error is not None:
            raise RuntimeError(
                f"code-agent stream closed with incomplete live cleanup: "
                f"{cleanup_error}"
            ) from cleanup_error


@router.post("/stream")
def stream(payload: CodeAgentStreamRequest) -> StreamingResponse:
    run_id = payload.run_id or uuid.uuid4().hex
    device = payload.helpnet_device
    if device:
        # Browser history, project paths and resource IDs cannot change the
        # server's device context. Normal agent permissions remain unchanged.
        bound = _helpnet_checked(helpnet_agent.prepare, run_id, device, payload.message,
                                 service=payload.helpnet_service)
        bound["conversation_history"] = [ConversationMessage.model_validate(row) for row in bound["conversation_history"]]
        payload = payload.model_copy(update=bound)
    else:
        if payload.helpnet_service:
            raise HTTPException(422, "Служебный запуск относится только к чату ПК.")
        _helpnet_checked(helpnet_agent.require_device, run_id, None)
        if helpnet_agent.device_for_root(payload.project_root or "."):
            raise HTTPException(403, "Для контекста поддержки требуется серверная привязка ПК.")
    history, historical_refs = _prepare_conversation_history(
        payload.conversation_history, run_id=run_id, session_id=payload.session_id,
    )
    current_refs = _bind_run_resources(run_id, payload.session_id, payload.resources)
    resource_refs = list({
        ref["resource_id"]: ref for ref in (*historical_refs, *current_refs)
    }.values())
    request_base_tools = _base_tools_for_request(payload.mode, resource_refs)
    user_message = payload.message if device else _inject_library_context(
        _inject_resource_context(
            _inject_attachment_context(payload.message, payload.attachments),
            current_refs,
            unavailable=_unavailable_resource_ids(payload.resources, current_refs),
        ),
        query=payload.message,
    )
    profile_name = DEFAULT_PROFILE  # one live persona; payload.profile_name from old clients is ignored
    persona_observation = None if device else _persona_observation(
        dialog_id=run_id,
        session_id=payload.session_id,
        profile_name=profile_name,
        model_name=payload.model,
        user_input=payload.message,
    )

    from app.application.code_agent.run_control import prepare_run

    try:
        prepare_run(run_id)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    def gen():
        try:
            # Delivery: structural and simple tasks share one user-controlled
            # run. The runtime ends naturally or through the Stop endpoint.
            events = stream_delivery_session(
                user_message=user_message,
                memory_query=payload.message,
                project_root=_resolve_project_root(payload.project_root, payload.session_id),
                working_dir=payload.working_dir,
                model=payload.model,
                conversation_history=history,
                num_ctx=payload.num_ctx,
                base_tools=request_base_tools,
                auto_remember=payload.auto_remember,
                run_id=run_id,
                session_id=payload.session_id,
                source_run_ids=payload.source_run_ids,
                history_run_id=payload.history_run_id,
                _visible_request={
                    "history": [message.model_dump(exclude_none=True) for message in payload.conversation_history or []],
                    "current": {"role": "user", "content": payload.message,
                                "resources": [{"resource_id": ref.resource_id} for ref in payload.resources or []]},
                },
                # Route Auto from the user's actual request, not from injected
                # attachment/library text. Terse continuations may use recent
                # chat history to retain the previous task profile.
                profile_name=profile_name,
                permission_mode=payload.permission_mode,
                thinking=payload.thinking,
                reasoning_effort=payload.reasoning_effort,
                resource_refs=resource_refs,
            )
            events = _stream_with_workflow_requests(
                events,
                code_agent_run_id=run_id,
                permission_mode=payload.permission_mode,
            )
            if device:
                events = helpnet_agent.track_stream(events, run_id, device)
            yield from _recoverable_sse(events, run_id=run_id, session_id=payload.session_id, attempt=0,
                                        persona_observation=persona_observation)
        except Exception as exc:
            yield _sse_format({
                "type": "done",
                "ok": False,
                "steps": 0,
                "stop_reason": "error",
                "error": str(exc),
            })
    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        background=(
            BackgroundTask(persona_observation.persist)
            if persona_observation is not None
            else None
        ),
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
            "X-Run-Id": run_id,
            **({"X-Helpnet-Service": "1"} if device and payload.helpnet_service else {}),
        },
    )


def helpnet_compat_reply(device: str, question: str, request_id: str) -> str:
    """Retain the older JSON API while entering the same stream handler."""
    from app.application.it_ops.support_chat import request_key
    run_id = request_key(device, request_id)
    _, cached = _helpnet_checked(helpnet_store.prepare_reply, device, request_id, question)
    if cached is not None:
        return cached
    _, cached = _helpnet_checked(helpnet_store.prepare_reply, device, run_id, question)
    if cached is not None:
        return cached
    response = stream(CodeAgentStreamRequest(message=question, project_root="",
                                             helpnet_device=device, run_id=run_id))
    async def consume():
        answer = ""
        async for chunk in response.body_iterator:
            text = chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk
            event = json.loads(text.removeprefix("data: ").strip())
            if event.get("type") == "final_response":
                answer = str(event.get("text") or "")
            if event.get("type") == "done" and not event.get("ok"):
                _helpnet_checked(helpnet_store.target, device)
                raise RuntimeError(str(event.get("error") or "Прогон ожидает продолжения в интерфейсе агента."))
        if not answer:
            raise RuntimeError("Агент не вернул ответ.")
        return answer
    return asyncio.run(consume())


class CodeAgentUserInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(min_length=1, max_length=128)
    request_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    message: str = Field(min_length=1, max_length=16000)
    helpnet_device: str | None = Field(default=None, pattern=r"^client-[a-f0-9]{24}$")


@router.post("/runs/{run_id}/input")
def user_input(run_id: str, payload: CodeAgentUserInput) -> dict:
    device = _helpnet_checked(helpnet_agent.require_device, run_id, payload.helpnet_device)
    if device and payload.session_id != "helpnet:" + device:
        raise HTTPException(403, "Уточнение не принадлежит чату ПК.")
    try:
        return queue_session_input(run_id, payload.session_id, payload.request_id, payload.message)
    except SessionInputError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/runs/{run_id}/inputs")
def user_inputs(run_id: str, session_id: str, helpnet_device: str | None = None) -> dict:
    device = _helpnet_checked(helpnet_agent.require_device, run_id, helpnet_device)
    if device and session_id != "helpnet:" + device:
        raise HTTPException(403, "Уточнение не принадлежит чату ПК.")
    try:
        return {"items": session_user_inputs(run_id, session_id)}
    except SessionInputError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/runs/{run_id}/result")
def run_result(run_id: str, session_id: str = Query(min_length=1, max_length=128),
               attempt: int = Query(default=0, ge=0), helpnet_device: str | None = None) -> dict:
    device = _helpnet_checked(helpnet_agent.require_device, run_id, helpnet_device, active=False)
    if device and session_id != "helpnet:" + device:
        raise HTTPException(403, "Прогон не принадлежит выбранному чату ПК.")
    try:
        result, project_root = RunJournal(run_id).delivery_result(session_id, attempt)
    except FileNotFoundError as exc:
        if session_active(run_id):
            # A queued delivery already owns the session, before journal.start.
            try:
                session_user_inputs(run_id, session_id)
            except SessionInputError:
                pass
            else:
                return {"status": "pending"}
        raise HTTPException(404, "Журнал прогона недоступен.") from exc
    except PermissionError as exc:
        raise HTTPException(403, "Прогон не принадлежит выбранному чату.") from exc
    except ValueError as exc:
        raise HTTPException(404, "Журнал прогона недоступен.") from exc
    if project_root is not None and _helpnet_checked(helpnet_agent.device_for_root, project_root) != device:
        raise HTTPException(403, "Контекст прогона не совпадает с чатом ПК.")
    return result


@router.post("/runs/{run_id}/resume")
def resume_run(run_id: str, helpnet_device: str | None = None) -> StreamingResponse:
    """Continue a persisted interrupted/partial run with the same run id."""
    device = _helpnet_checked(helpnet_agent.require_device, run_id, helpnet_device)

    try:
        journal = RunJournal.load(run_id)
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    state = journal.state
    if not state.get("resumable"):
        raise HTTPException(status_code=409, detail=f"run is not resumable: {run_id}")
    request_data = state.get("request") or {}
    if not isinstance(request_data, dict):
        raise HTTPException(status_code=409, detail=f"run request is invalid: {run_id}")
    if helpnet_agent.device_for_root(request_data.get("project_root") or ".") != device:
        raise HTTPException(403, "Контекст прогона не совпадает с чатом ПК.")
    if device:
        _helpnet_checked(helpnet_store.resume_agent_run, run_id, device)
    attempt_number = int(state.get("resume_count") or 0) + 2
    root_workflow_run_id = _composer_workflow_run_id(run_id)
    workflow_run_id = _composer_workflow_attempt_run_id(run_id, attempt_number)
    profile_name = DEFAULT_PROFILE
    persona_observation = None if device else _persona_observation(
        dialog_id=f"{run_id}:attempt-{attempt_number}",
        session_id=request_data.get("session_id"),
        profile_name=profile_name,
        model_name=str(request_data.get("model") or "auto"),
        user_input=str(request_data.get("user_message") or ""),
    )

    from app.application.code_agent.run_control import prepare_run

    try:
        prepare_run(run_id, resume=True)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    def gen():
        # Delivery: manual Resume is one user action — it gets the enriched
        # server-owned continuation context (checklist completed/open items,
        # touched files, criteria state) and the same bounded session as a
        # fresh submission. build_continuation_kwargs reads the persisted
        # request, so project_root/permission_mode/thinking stay those of the
        # original run.
        events = stream_resume_session(run_id)
        permission_mode = str(request_data.get("permission_mode") or "ask")
        events = _stream_with_workflow_requests(
            events,
            code_agent_run_id=run_id,
            permission_mode=permission_mode,
            workflow_run_id=workflow_run_id,
            workflow_root_run_id=root_workflow_run_id,
            workflow_attempt_number=attempt_number,
        )
        if device:
            events = helpnet_agent.track_stream(events, run_id, device)
        yield from _recoverable_sse(events, run_id=run_id, session_id=request_data.get("session_id"),
                                    attempt=attempt_number - 1, persona_observation=persona_observation)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        background=(
            BackgroundTask(persona_observation.persist)
            if persona_observation is not None
            else None
        ),
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
            "X-Run-Id": run_id,
        },
    )


@router.post("/cancel")
def cancel(payload: CodeAgentCancelRequest) -> dict[str, Any]:
    _helpnet_checked(helpnet_agent.require_device, payload.run_id, payload.helpnet_device, active=False)
    # Delivery: a Stop must terminate the WHOLE session (all remaining slices),
    # not just the live slice — the session flag covers the between-slice gap.
    try:
        found = _cancel_live_run(payload.run_id)
    except Exception as exc:
        logger.warning("run cancellation cleanup failed for %s", payload.run_id, exc_info=True)
        return {"ok": False, "state": "cancel_failed", "run_id": payload.run_id, "error": str(exc)}
    return {"ok": True, "found": found, "state": "stopped", "run_id": payload.run_id}


@router.get("/context-profile")
def read_context_profile(model: str = DEFAULT_MODEL, num_ctx: Optional[int] = None) -> dict[str, Any]:
    """Return empty-history usage for the exact live server context window."""
    from app.application.context.profile import (
        ContextResolutionError,
        resolve_context_window,
    )
    from app.application.context.usage import get_context_usage

    try:
        profile = resolve_context_window(None, model=model, live=True, fresh=True)
    except ContextResolutionError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    usage = get_context_usage(
        [],
        ctx_size=int(profile["ctx_size"]),
        reserved_output_tokens=int(profile["reserved_output_tokens"]),
        reserved_system_tokens=int(profile["reserved_system_tokens"]),
        safety_margin_tokens=int(profile["safety_margin_tokens"]),
    )
    return {
        "ok": True,
        "context": usage,
        "source": profile.get("source"),
        "requested_context_mode": profile.get("requested_context_mode"),
        "requested_context_cap": profile.get("requested_context_cap"),
        "server_context_window": profile.get("server_context_window"),
        "effective_context_window": profile.get("effective_context_window"),
        "limiting_source": profile.get("limiting_source"),
        "context_profile_source": profile.get("context_profile_source"),
        "compaction_thresholds": profile.get("compaction_thresholds"),
    }


@router.get("/favicon")
def favicon(url: str) -> Response:
    favicon_url = _favicon_url_for_source(url)
    return _proxy_remote_image(
        favicon_url,
        max_bytes=_FAVICON_MAX_BYTES,
        timeout=3,
        cache_seconds=86400,
        media_type_resolver=_favicon_media_type,
    )


@router.get("/image")
def answer_image(url: str) -> Response:
    """Bounded image proxy for answer galleries.

    The WebView never loads model/search supplied URLs directly. Redirects,
    oversized bodies, SVG, and non-image payloads are rejected; LAN/loopback
    HTTP(S) targets are valid runtime destinations.
    """
    return _proxy_remote_image(
        url,
        max_bytes=_ANSWER_IMAGE_MAX_BYTES,
        timeout=8,
        cache_seconds=21600,
        media_type_resolver=_answer_image_media_type,
    )


@router.get("/project-prompt")
def read_project_prompt(project_root: str) -> dict[str, Any]:
    if not project_root:
        raise HTTPException(status_code=400, detail="project_root is required")
    return get_project_prompt(project_root)


@router.put("/project-prompt")
def write_project_prompt(payload: ProjectPromptWriteRequest) -> dict[str, Any]:
    result = set_project_prompt(payload.project_root, payload.content)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "failed to write"))
    return result


@router.post("/project-prompt/init")
def init_project_prompt_endpoint(payload: ProjectPromptInitRequest) -> dict[str, Any]:
    result = init_project_prompt(payload.project_root, payload.content)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "failed to initialize"))
    return result


@router.post("/summarize-history", response_model=SummarizeHistoryResponse)
def summarize(payload: SummarizeHistoryRequest) -> SummarizeHistoryResponse:
    messages = [m.model_dump() for m in payload.messages]
    result = summarize_history(messages=messages, model=payload.model, num_ctx=payload.num_ctx)
    return SummarizeHistoryResponse(**result)


@router.post("/index-project")
def index_project_endpoint(payload: IndexProjectRequest) -> dict[str, Any]:
    result = index_project(
        project_root=payload.project_root,
        patterns=payload.patterns,
        replace=payload.replace,
    )
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "indexing failed"))
    return result


@router.get("/corpus/status")
def corpus_status(project_root: str) -> dict[str, Any]:
    result = project_corpus_status(project_root)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "corpus status failed"))
    return result


@router.post("/recall")
def recall(payload: RecallRequest) -> dict[str, Any]:
    return recall_from_rag(
        query=payload.query,
        top_k=payload.top_k,
        min_score=payload.min_score,
        project_root=payload.project_root,
    )


# ── File watcher (realtime auto-reindex on edits) ────────────────────────

class WatcherRequest(BaseModel):
    project_root: str


@router.post("/watcher/start")
def watcher_start(payload: WatcherRequest) -> dict[str, Any]:
    from app.application.code_agent.file_watcher import start_watcher
    result = start_watcher(payload.project_root)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "watcher start failed"))
    return result


@router.post("/watcher/stop")
def watcher_stop(payload: WatcherRequest) -> dict[str, Any]:
    from app.application.code_agent.file_watcher import stop_watcher
    return stop_watcher(payload.project_root)


@router.get("/watcher/status")
def watcher_status_endpoint(project_root: Optional[str] = None) -> dict[str, Any]:
    from app.application.code_agent.file_watcher import watcher_status
    return watcher_status(project_root)


@router.post("/web-corpus/promote")
@router.delete("/web-corpus/{run_id}")
def web_corpus_cleanup(run_id: str) -> dict[str, Any]:
    raise HTTPException(status_code=410, detail="Web corpus moved to data/skills/web-research")


class WebCorpusPromoteRequest(BaseModel):
    run_id: str
    doc_id: str




@router.get("/servers")
def servers_list(run_id: Optional[str] = None) -> dict[str, Any]:
    """Structured run_server view, including recovered and terminal jobs."""
    from app.application.code_agent.tools._run import tracked_background_processes

    servers = tracked_background_processes(run_id)
    return {"servers": servers, "count": len(servers)}


# -- Sessions --------------------------------------------------------------


class ChatFolderInitRequest(BaseModel):
    model_config = {"extra": "forbid"}
    state: session_store.ChatFolderState


@router.get("/chat-folders")
def read_chat_folders() -> dict[str, Any]:
    return {"ok": True, "state": session_store.get_chat_folders()}


@router.put("/chat-folders")
def initialize_chat_folders(payload: ChatFolderInitRequest) -> dict[str, Any]:
    return {"ok": True, "state": session_store.init_chat_folders(payload.state.model_dump())}


@router.patch("/chat-folders")
def update_chat_folders(payload: session_store.ChatFolderPatch) -> dict[str, Any]:
    try:
        state = session_store.patch_chat_folders(payload.model_dump(exclude_unset=True))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"folder not found: {exc.args[0]}") from None
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return {"ok": True, "state": state}


@router.get("/chat-folders/{folder_id}/archive")
def download_chat_folder_archive(folder_id: str) -> Response:
    """Download one chat folder as a ZIP of Markdown transcripts.

    Each chat of the folder becomes a single ``.md`` file with the full text of
    every user message and assistant answer. Read-only: sessions and folder
    state are never modified. Errors are surfaced with a clear Russian message.
    """
    try:
        data, filename, count = build_folder_archive(folder_id)
    except FolderNotFound as exc:
        raise HTTPException(status_code=404, detail="Папка не найдена") from exc
    except FolderEmpty as exc:
        raise HTTPException(status_code=409, detail="В папке нет чатов для экспорта") from exc
    except ArchiveError as exc:
        raise HTTPException(status_code=500, detail=f"Не удалось собрать архив: {exc}") from exc
    # RFC 5987: HTTP headers are latin-1, so the Cyrillic file name is carried
    # as filename*=UTF-8''… with an ASCII fallback for older clients.
    from urllib.parse import quote
    ascii_name = filename.encode("ascii", "replace").decode("ascii").replace("\x7f", "_")
    disposition = f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}"
    return Response(
        content=data,
        media_type="application/zip",
        headers={
            "Content-Disposition": disposition,
            "X-Chat-Count": str(count),
        },
    )


class SessionCreateRequest(BaseModel):
    title: Optional[str] = None
    project_root: Optional[str] = None
    model: Optional[str] = None
    num_ctx: Optional[int] = None


class SessionPatchRequest(BaseModel):
    title: Optional[str] = None
    project_root: Optional[str] = None
    model: Optional[str] = None
    num_ctx: Optional[int] = None
    pinned: Optional[bool] = None
    turns: Optional[list[Any]] = None
    context_state: Optional[dict[str, Any]] = None
    task_ledger: Optional[list[dict[str, Any]]] = None
    pinned_items: Optional[list[dict[str, Any]]] = None
    compression_events: Optional[list[dict[str, Any]]] = None


@router.get("/sessions")
def list_code_sessions(query: Optional[str] = None) -> dict[str, Any]:
    return {"ok": True, "sessions": session_store.list_sessions(query)}


@router.get("/sessions/{session_id}")
def read_code_session(session_id: str) -> dict[str, Any]:
    sess = session_store.get_session(session_id)
    if not sess:
        raise HTTPException(status_code=404, detail=f"session not found: {session_id}")
    return {"ok": True, "session": sess}


@router.get("/sessions/{session_id}/context")
def read_code_session_context(session_id: str) -> dict[str, Any]:
    from app.application.context.task_state import get_task_context_state

    state = get_task_context_state(session_id)
    if state is None:
        raise HTTPException(status_code=404, detail=f"session not found: {session_id}")
    return {"ok": True, "state": state}


@router.post("/sessions/{session_id}/context/compact")
def compact_code_session_context(session_id: str) -> dict[str, Any]:
    from app.application.context.task_state import compress_now

    try:
        result = compress_now(session_id)
    except KeyError:
        raise HTTPException(
            status_code=404,
            detail=f"session not found: {session_id}",
        ) from None
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=result.get("reason") or "compression rejected")
    return result


@router.delete("/sessions/{session_id}/context/pins/{item_id}")
def delete_code_session_pin(session_id: str, item_id: str) -> dict[str, Any]:
    from app.application.context.memory import unpin_item
    from app.application.context.task_state import load_task_context, save_task_context

    state = load_task_context(session_id)
    if state is None:
        raise HTTPException(status_code=404, detail=f"session not found: {session_id}")
    before = list(state.get("pinned_items") or [])
    after = unpin_item(before, item_id)
    if len(after) == len(before):
        raise HTTPException(status_code=404, detail=f"pin not found: {item_id}")
    state["pinned_items"] = after
    save_task_context(session_id, state)
    return {"ok": True, "removed": item_id, "state": state}


@router.post("/sessions")
def create_code_session(payload: SessionCreateRequest) -> dict[str, Any]:
    sess = session_store.create_session(
        title=payload.title or "Новый чат",
        project_root=payload.project_root,
        model=payload.model,
        num_ctx=payload.num_ctx,
    )
    return {"ok": True, "session": sess}


@router.patch("/sessions/{session_id}")
def patch_code_session(session_id: str, payload: SessionPatchRequest) -> dict[str, Any]:
    patch_data = {k: v for k, v in payload.model_dump().items() if v is not None}
    # Only write `pinned` when the client explicitly sent it. model_dump(...) always
    # contains the field, so the old check was always True and clobbered pinned with
    # the default (None → SQLite 0) on any unrelated PATCH (e.g. autosave of turns).
    if "pinned" in payload.model_fields_set:
        patch_data["pinned"] = payload.pinned
    sess = session_store.update_session(session_id, patch_data)
    if not sess:
        raise HTTPException(status_code=404, detail=f"session not found: {session_id}")
    return {"ok": True, "session": sess}


@router.delete("/sessions/{session_id}")
def delete_code_session(session_id: str) -> dict[str, Any]:
    removed = session_store.delete_session(session_id)
    result: dict[str, Any] = {"ok": True, "removed": removed}
    if removed:
        pass  # Corpus belongs to the skill workspace.
    return result
