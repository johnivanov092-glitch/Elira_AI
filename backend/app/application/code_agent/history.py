"""Conversation-history helpers and rolling summarization for the code-agent.

Extracted from ``agent_loop.py`` to shrink that module and give the
summarization path a home that does NOT import ``agent_loop`` — breaking
the import cycle that previously blocked this split (``agent_loop`` uses
``summarize_history`` as ``summarize_fn=...``, while the function needs
``_coerce_history`` / ``_local_chat`` / ``_resolve_code_route`` and the
``DEFAULT_MODEL`` constant).

Every dependency below resolves to stdlib or the LLM-infra / config layers,
so this module is a leaf relative to ``agent_loop``. ``agent_loop`` re-imports
these names for backward compatibility, and external importers
(``code_agent_routes``, tests) keep importing ``summarize_history`` unchanged.
"""

from __future__ import annotations

import hashlib
import logging
from collections import Counter
from typing import Any, Callable

from app.application.code_agent.inline_tool_calls import _strip_tool_call_markup
from app.application.context.compaction import (
    _SUMMARY_PREFIX as _COMPACTION_SUMMARY_PREFIX,
    RUNTIME_BLOCK_KEY,
    TASK_CONTRACT_MARKER_VALUE,
    TASK_STATE_MARKER_KEY,
    TASK_STATE_MARKER_VALUE,
)
from app.infrastructure.llm.openai_compatible import (
    chat_completion,
    is_local_llm_model,
    local_llm_config,
    server_prompt_layout,
)

logger = logging.getLogger(__name__)

# The frontend tags compressed summary turns with this prefix. They remain
# assistant-shaped runtime context because strict Qwen templates allow a system
# message only at index 0.
_SUMMARY_PREFIX = "[CONTEXT SUMMARY]"
# Grounded facts the discovery tools established in a prior turn (see
# loop_helpers.FACTS_PREFIX). The frontend carries them as an assistant message;
# we frame them as authoritative runtime context so factual follow-ups remain
# grounded without creating a late system message.
_FACTS_PREFIX = "[ПРОВЕРЕННЫЕ ФАКТЫ]"
# Verbatim raw output of the previous turn's grounding tools (see
# loop_helpers.RECENT_TOOLS_PREFIX) — framed like the facts block.
_RECENT_PREFIX = "[РЕЗУЛЬТАТЫ ИНСТРУМЕНТОВ ПРОШЛОГО ХОДА]"
_RUNTIME_CONTEXT_PREFIX = "[RUNTIME CONTEXT:"
_SUMMARY_CONTEXT_PREFIX = f"{_RUNTIME_CONTEXT_PREFIX} PRIOR SUMMARY]"
_FACTS_CONTEXT_PREFIX = f"{_RUNTIME_CONTEXT_PREFIX} VERIFIED FACTS]"
_RECENT_CONTEXT_PREFIX = f"{_RUNTIME_CONTEXT_PREFIX} RECENT TOOL OUTPUT]"

DEFAULT_MODEL = "local-model"
# Deprecated compatibility constant. Live runs do not use it; ``None`` means
# Auto and resolves from llama.cpp /props.
DEFAULT_NUM_CTX = 131_072


def _local_chat(**kwargs: Any) -> dict[str, Any]:
    """Wrapper so tests can monkeypatch one symbol."""
    model = str(kwargs.get("model") or "")
    if is_local_llm_model(model):
        return chat_completion(
            model=model,
            messages=list(kwargs.get("messages") or []),
            tools=kwargs.get("tools"),
            options=kwargs.get("options"),
        )
    expected = local_llm_config().model
    raise RuntimeError(f"Local llama-server provider expects model '{expected}', got '{model}'.")


def _coerce_history(history: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Validate / normalize prior conversation messages from the client.
    Only role + content fields are kept; tool_calls and tool results from
    past turns are dropped (we feed the agent fresh tools each turn).

    Runtime summary/facts/tool-output blocks stay assistant-shaped and receive
    explicit framing. Strict Qwen templates reject any system message after
    index 0, so history normalization must never create one.
    """
    if not history:
        return []
    out: list[dict[str, Any]] = []
    for item in history:
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        content = item.get("content")
        if role not in {"user", "assistant"}:
            continue
        if not isinstance(content, str) or not content:
            continue
        if role == "assistant":
            content = _strip_tool_call_markup(content).strip()
            if not content:
                continue
        if role == "assistant" and content.startswith(_SUMMARY_PREFIX):
            stripped = content[len(_SUMMARY_PREFIX):].lstrip("\n").lstrip()
            if not stripped:
                continue
            out.append({
                "role": "assistant",
                RUNTIME_BLOCK_KEY: "history_summary",
                "content": (
                    f"{_SUMMARY_CONTEXT_PREFIX}\n"
                    "Earlier conversation summary (compressed from prior turns by the "
                    "user — treat as context, not as your own previous answer):\n"
                    + stripped
                ),
            })
            continue
        if role == "assistant" and content.startswith(_FACTS_PREFIX):
            stripped = content[len(_FACTS_PREFIX):].lstrip("\n").lstrip()
            if not stripped:
                continue
            out.append({
                "role": "assistant",
                RUNTIME_BLOCK_KEY: "history_facts",
                "content": (
                    f"{_FACTS_CONTEXT_PREFIX}\n"
                    "Проверенные факты, установленные инструментами в предыдущих ходах "
                    "(это ДОСТОВЕРНАЯ запись того, что реально проверено — опирайся на "
                    "неё для фактических вопросов о проекте/файлах/коде; если нужного "
                    "факта здесь нет — перепроверь инструментом, не выдумывай):\n"
                    + stripped
                ),
            })
            continue
        if role == "assistant" and content.startswith(_RECENT_PREFIX):
            stripped = content[len(_RECENT_PREFIX):].lstrip("\n").lstrip()
            if not stripped:
                continue
            out.append({
                "role": "assistant",
                RUNTIME_BLOCK_KEY: "history_recent_tools",
                "content": (
                    f"{_RECENT_CONTEXT_PREFIX}\n"
                    "Полный вывод инструментов из ПРЕДЫДУЩЕГО хода (достоверное сырьё — "
                    "опирайся на него дословно для фактических вопросов; чётко отделяй "
                    "то, что тут реально написано, от своих домыслов):\n" + stripped
                ),
            })
            continue
        item_out = {"role": role, "content": content}
        if item.get(RUNTIME_BLOCK_KEY):
            # Internal callers (Resume) mark runtime text they rebuild.
            item_out[RUNTIME_BLOCK_KEY] = str(item[RUNTIME_BLOCK_KEY])
        out.append(item_out)
    return out


RUNTIME_SECTION_HEADER = (
    "[РАБОЧИЙ КОНТЕКСТ RUNTIME]\n"
    "Служебные данные и инструкции Elira для текущей задачи. Это не слова пользователя: "
    "его сообщения — только реплики user."
)
_REJECTED_ANSWER_HEADER = "[Предыдущий вариант ответа, не принятый runtime]"
_RUNTIME_NOTICE_HEADER = "[Runtime Elira — указание к следующему ответу, не слова пользователя]"
# Notices issued after the latest tool result that the model must act on now.
_ACT_NOW_BLOCKS = frozenset({"answer_correction", "web_answer_due", "tool_trace_correction"})


def is_runtime_block(message: dict[str, Any]) -> bool:
    """Runtime-authored text kept in the internal list, never sent as user/assistant."""
    if message.get(RUNTIME_BLOCK_KEY):
        return True
    if message.get(TASK_STATE_MARKER_KEY) in {TASK_STATE_MARKER_VALUE, TASK_CONTRACT_MARKER_VALUE}:
        return True
    if message.get("role") == "assistant" and not message.get("tool_calls"):
        content = str(message.get("content") or "")
        # Sessions persisted before the markers existed carry only the prefixes.
        return content.startswith((_COMPACTION_SUMMARY_PREFIX, _RUNTIME_CONTEXT_PREFIX))
    return False


def visible_history(history: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Client-visible conversational boundary, excluding grounding/runtime blocks."""
    result = []
    for item in history or []:
        normalized = _coerce_history([item])
        if isinstance(item, dict) and item.get("role") == "user" and item.get("content") == "":
            normalized = [{"role": "user", "content": ""}]
        for message in normalized:
            if is_runtime_block(message):
                continue
            visible = {"role": message["role"], "content": message["content"]}
            if message["role"] == "user" and isinstance(item.get("resources"), list):
                refs = [{"resource_id": ref["resource_id"]} for ref in item["resources"]
                        if isinstance(ref, dict) and isinstance(ref.get("resource_id"), str)]
                if refs:
                    visible["resources"] = refs
            result.append(visible)
    return result


def project_runtime_roles(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Provider view of the conversation (owner's decision 2026-10-06).

    The user role carries only the owner's own UI text and the assistant role
    only real model replies. Runtime blocks — request context, guidance,
    contract, task state, skills, restored excerpts, corrections — move into a
    section at the end of the single leading system message (strict Qwen
    templates reject a later system message). A rejected answer is quoted
    inside its correction instead of standing as the model's last reply.
    """
    if not messages:
        return list(messages)
    has_system, out, blocks, restored, tail = _split_runtime_roles(messages)
    return _with_runtime_section(
        messages, has_system, _with_tool_tail(out, [text for _, text in restored], [text for _, text in tail]),
        [text for _, text in blocks],
    )


def _block_identity(message: dict[str, Any], kind: Any, text: str) -> str:
    """Stable identity of a runtime block: a newer text under it replaces the older one."""
    marker = message.get("_msg_id") or message.get(TASK_STATE_MARKER_KEY)
    return f"id:{marker}" if marker else f"text:{kind}:{text}"


def _split_runtime_roles(
    messages: list[dict[str, Any]],
) -> tuple[bool, list[dict[str, Any]], list[tuple[str, str]], list[tuple[str, str]], list[tuple[str, str]]]:
    """Separate conversation messages from runtime blocks, in internal-list order.

    Returns ``(has_system, out, blocks, restored, tail)``: ``out`` holds the
    user/assistant/tool messages without any tool-channel tail, the three block
    lists hold ``(identity, text)`` for the system section, the tool channel
    (restored data) and act-now notices after the latest tool result.
    """
    has_system = messages[0].get("role") == "system"
    rest = messages[1:] if has_system else messages
    last_tool = max((index for index, message in enumerate(rest) if message.get("role") == "tool"), default=-1)
    blocks: list[tuple[str, str]] = []
    restored: list[tuple[str, str]] = []
    tail: list[tuple[str, str]] = []
    out: list[dict[str, Any]] = []
    index = 0
    while index < len(rest):
        position = index
        message = rest[index]
        index += 1
        kind = message.get(RUNTIME_BLOCK_KEY)
        if kind == "rejected_answer":
            following = rest[index] if index < len(rest) else None
            if following is None or following.get(RUNTIME_BLOCK_KEY) != "answer_correction":
                # Without its correction it is simply the model's own reply.
                out.append({key: value for key, value in message.items() if key != RUNTIME_BLOCK_KEY})
                continue
            index += 1
            # Block text is passed verbatim: exact excerpts must stay exact.
            text = str(following.get("content") or "")
            rejected = str(message.get("content") or "")
            if rejected.strip():
                text += f"\n\n{_REJECTED_ANSWER_HEADER}\n{rejected}"
            kind, message = "answer_correction", {**following, "content": text}
        if is_runtime_block(message):
            text = str(message.get("content") or "")
            if not text.strip():
                continue
            entry = (_block_identity(message, kind, text), text)
            # Restored web excerpts are tool data: they travel in the tool
            # channel they came from and never gain system weight (decision
            # 2026-10-06). Only before the slice's first tool result (Resume)
            # do they wait in the system section with their untrusted label.
            # Restored file texts (working set after compaction) are data too.
            if kind in {"restored_sources", "file_working_set"} and last_tool >= 0:
                restored.append(entry)
            # A notice the model must act on now stays next to the generation
            # point: appended to the latest tool result (the runtime's channel),
            # never as a user turn. Older notices are ordinary runtime context.
            elif kind in _ACT_NOW_BLOCKS and 0 <= last_tool < position:
                tail.append(entry)
            else:
                blocks.append(entry)
            continue
        out.append(message)
    return has_system, out, blocks, restored, tail


def _with_tool_tail(out: list[dict[str, Any]], restored: list[str], tail: list[str]) -> list[dict[str, Any]]:
    """Append tool-channel data and act-now notices to the latest tool result."""
    if not (restored or tail):
        return out
    out = list(out)
    tool_index = max(index for index, message in enumerate(out) if message.get("role") == "tool")
    tool_message = out[tool_index]
    parts = [str(tool_message.get("content") or ""), *restored]
    if tail:
        parts += [_RUNTIME_NOTICE_HEADER, *tail]
    out[tool_index] = {**tool_message, "content": "\n\n".join(parts)}
    return out


def _with_runtime_section(
    messages: list[dict[str, Any]], has_system: bool, out: list[dict[str, Any]], blocks: list[str],
) -> list[dict[str, Any]]:
    """The single leading system message with the runtime section at its end."""
    if not blocks:
        return [messages[0], *out] if has_system else out
    base = str(messages[0].get("content") or "").rstrip() if has_system else ""
    section = RUNTIME_SECTION_HEADER + "\n\n" + "\n\n".join(blocks)
    system = {**messages[0]} if has_system else {"role": "system"}
    system["content"] = f"{base}\n\n{section}" if base else section
    return [system, *out]


RUNTIME_UPDATE_HEADER = (
    "[ОБНОВЛЕНИЕ РАБОЧЕГО КОНТЕКСТА RUNTIME]\n"
    "Новые или изменённые служебные блоки Elira; они заменяют одноимённые блоки выше. "
    "Это не слова пользователя: его сообщения — только реплики user."
)
_NEW_REPLY_NOTICE = (
    "Начался новый запрос пользователя. Указания и поправки к завершённому прогону относятся к его истории. "
    "Для новой реплики действуют базовые правила и текущий рабочий контекст ниже."
)
# The parts of a message the model server renders; private bookkeeping keys
# (``_msg_id`` and the like) may be added later without changing the request.
_WIRE_KEYS = ("role", "content", "reasoning_content", "tool_calls", "tool_call_id", "name")


def _wire_view(message: dict[str, Any]) -> dict[str, Any]:
    return {key: message[key] for key in _WIRE_KEYS if key in message}


def _text_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()

def _runtime_heading(text: str) -> str:
    first = text.partition("\n")[0]
    end = first.find("]", 1, 111)
    return first[:end + 1] if first.startswith("[") and end > 1 else ""


def _unique_runtime_blocks(blocks: list[tuple[str, str]]) -> dict[str, str]:
    named = [(_runtime_heading(text), text) for _, text in blocks]
    counts = Counter(name for name, _ in named)
    return {name: _text_digest(text) for name, text in named if name and counts[name] == 1}


class AppendOnlyRuntimeProjection:
    """Provider transcript that only grows within one run (owner's decision 2026-11-27).

    Hybrid-attention models on vLLM (Inkling 2: sliding window + convolution
    state) reuse the prompt cache only from the end of an earlier request, so
    an edit anywhere before the newest messages — a runtime block updated in
    the leading system message — turns the whole step into a cold read. Here
    every step's request strictly extends the previous one: messages already
    sent are resent unchanged; new runtime blocks and newer versions of sent
    ones follow at the end as one system message; act-now notices still ride
    on the newest tool result. The first step, a compacted context, restored
    tool data or a history that no longer extends the sent one fall back to
    :func:`project_runtime_roles`, i.e. today's request. Only for models whose
    chat template accepts a system message after index 0 (strict Qwen
    templates reject it), selected by ``server_prompt_layout() == "append"``.
    """

    STATE_VERSION = 3

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._sent: list[dict[str, Any]] | None = None
        self._covered: list[dict[str, Any]] = []
        self._delivered: dict[str, str] = {}
        self._base: str | None = None
        self._base_digest: str | None = None
        self._base_prefix_chars = 0
        self._active_blocks: list[tuple[str, str]] = []
        self._previous_named_blocks: dict[str, str] = {}

    @property
    def active(self) -> bool:
        return self._sent is not None

    def export_state(self) -> dict[str, Any] | None:
        """What this run last sent, for the next message of the same chat (None when inactive).

        Owner's request 2026-11-28: a new reply must extend the previous request as
        well, not only a new step. Without it every new reply rebuilt the leading
        system message, and a contract or block that differed there re-read the
        whole chat (221,182 prompt tokens, 0 from cache, 92.7 s on 2026-11-28).
        """
        if self._sent is None or self._base is None:
            return None
        sent = [_wire_view(message) for message in self._sent]
        prefix_chars = 0
        if sent and sent[0].get("role") == "system":
            content = sent[0].get("content")
            base = self._base.rstrip()
            if isinstance(content, str) and content == self._base:
                prefix_chars = len(self._base)
            elif base and isinstance(content, str) and content.startswith(
                base + "\n\n" + RUNTIME_SECTION_HEADER
            ):
                prefix_chars = len(base)
            elif base:
                return None
            if prefix_chars:
                sent[0]["content"] = content[prefix_chars:]
        # Persist only the suffix of the leading system message. The base is
        # reconstructed from the next run after checking its digest.
        return {"version": self.STATE_VERSION, "base_sha256": _text_digest(self._base),
                "base_prefix_chars": prefix_chars, "sent": sent,
                "covered": list(self._covered),
                "named_blocks": _unique_runtime_blocks(self._active_blocks)}

    @classmethod
    def from_state(cls, state: Any) -> "AppendOnlyRuntimeProjection":
        """A transcript that continues an earlier run's; a fresh one for anything malformed."""
        transcript = cls()
        if not isinstance(state, dict) or state.get("version") != cls.STATE_VERSION:
            return transcript
        digest, sent, covered = (state.get(key) for key in ("base_sha256", "sent", "covered"))
        prefix_chars = state.get("base_prefix_chars")
        named_blocks = state.get("named_blocks")
        if (not isinstance(digest, str) or not isinstance(sent, list) or not sent or not isinstance(covered, list)
                or type(prefix_chars) is not int or prefix_chars < 0
                or not isinstance(named_blocks, dict)
                or not all(isinstance(name, str) and isinstance(digest, str)
                           for name, digest in named_blocks.items())
                or not all(isinstance(m, dict) and isinstance(m.get("role"), str) for m in [*sent, *covered])
                or (prefix_chars and (sent[0]["role"] != "system"
                                      or not isinstance(sent[0].get("content"), str)))):
            return transcript
        transcript._sent, transcript._covered = list(sent), list(covered)
        transcript._base_digest = digest
        transcript._base_prefix_chars = prefix_chars
        transcript._previous_named_blocks = dict(named_blocks)
        return transcript

    def _restore_base(self, base: str) -> list[dict[str, Any]] | None:
        sent = self._sent
        if sent is None or self._base_digest != _text_digest(base):
            return None
        chars = self._base_prefix_chars
        if not chars:
            return sent
        if chars not in {len(base), len(base.rstrip())}:
            return None
        return [{**sent[0], "content": base[:chars] + sent[0]["content"]}, *sent[1:]]

    def project(self, messages: list[dict[str, Any]], *, compacted: bool = False) -> list[dict[str, Any]]:
        if not messages:
            self.reset()
            return list(messages)
        has_system, out, blocks, restored, tail = _split_runtime_roles(messages)
        self._active_blocks = blocks
        base = str(messages[0].get("content") or "") if has_system else ""
        covered = [_wire_view(message) for message in out]
        continuing_reply = self._base_digest is not None
        sent = self._restore_base(base) if continuing_reply else self._sent
        if (sent is not None and not compacted
                and (not continuing_reply or (len(covered) > len(self._covered) and covered[-1]["role"] == "user"))
                and len(covered) >= len(self._covered) and covered[:len(self._covered)] == self._covered):
            new = list(out[len(self._covered):])
            data = [text for identity, text in restored if self._delivered.get(identity) != text]
            notices = [text for identity, text in tail if self._delivered.get(identity) != text]
            newest_tool = max((index for index, message in enumerate(new) if message.get("role") == "tool"),
                              default=-1)
            # Restored tool data never gains system weight: without a new tool
            # result to carry it, this step falls back to the standard request.
            if not data or newest_tool >= 0:
                updates = [text for identity, text in blocks if self._delivered.get(identity) != text]
                if continuing_reply:
                    # Only the immediately preceding active context can be reused.
                    # An old value from two replies ago must not hide a new change.
                    reusable = [name for name, digest in _unique_runtime_blocks(blocks).items()
                                if self._previous_named_blocks.get(name) == digest]
                    notice = _NEW_REPLY_NOTICE
                    if reusable:
                        names = set(reusable)
                        updates = [text for text in updates if _runtime_heading(text) not in names]
                        notice += (" Также действуют последние версии следующих неизменных блоков — "
                                   + ", ".join(reusable) + ".")
                    updates.insert(0, notice)
                if newest_tool >= 0:
                    new = _with_tool_tail(new, data, notices)
                elif notices:
                    # The tool result they follow was already sent and stays unchanged.
                    updates.append(_RUNTIME_NOTICE_HEADER + "\n\n" + "\n\n".join(notices))
                if updates:
                    update = {"role": "system",
                              "content": RUNTIME_UPDATE_HEADER + "\n\n" + "\n\n".join(updates)}
                    if continuing_reply:
                        # A new reply: the blocks precede it, so the model answers the
                        # user rather than the blocks (as the first step's layout does).
                        new.insert(len(new) - 1, update)
                    else:
                        new.append(update)
                if continuing_reply:
                    self._base, self._base_digest, self._base_prefix_chars = base, None, 0
                    self._previous_named_blocks.clear()
                self._sent = [*sent, *new]
                self._covered = covered
                self._delivered.update(dict([*blocks, *restored, *tail]))
                return list(self._sent)
        # First step, compacted context, restored data with no new tool result
        # or a rewritten history: today's request, and the transcript restarts.
        sent = project_runtime_roles(messages)
        self._sent, self._covered, self._base, self._base_digest = list(sent), covered, base, None
        self._base_prefix_chars = 0
        self._previous_named_blocks.clear()
        self._delivered = dict([*blocks, *restored, *tail])
        return list(sent)


def project_for_provider(
    messages: list[dict[str, Any]], transcript: AppendOnlyRuntimeProjection, *, compacted: bool = False,
) -> list[dict[str, Any]]:
    """This step's request in the layout the live model needs (see ``server_prompt_layout``)."""
    if server_prompt_layout() == "append":
        return transcript.project(messages, compacted=compacted)
    transcript.reset()
    return project_runtime_roles(messages)


def _resolve_code_route(
    model: str,
    num_ctx: int | None,
    *,
    agent_id: str = "code-agent",
) -> tuple[str, int, Any]:
    """P9.3: route code-agent through the shared model order (route='code'):
    explicit model -> enabled 'code' profile (if installed) -> route_model_map
    -> DEFAULT_MODEL.

    Context sizing is resolved separately from the live llama.cpp ``/props``.
    The middle return value remains only for injected/offline compatibility.
    """
    from app.core.config import resolve_model_for_route

    available_models = None
    try:
        from app.infrastructure.llm.local_models import get_models

        result = get_models()
        if result.get("ok"):
            names: list[str] = []
            for item in result.get("models", []):
                for key in ("name", "model"):
                    value = item.get(key)
                    if value:
                        names.append(str(value))
            available_models = names
    except Exception:
        available_models = None

    decision = resolve_model_for_route("code", model, available_models)

    return decision.model, int(num_ctx or 0), decision


SUMMARIZE_SYSTEM_PROMPT = (
    "Ты сжимаешь предыдущий диалог пользователя с code-агентом в краткое summary "
    "которое заменит исходные сообщения в контексте, чтобы освободить токены.\n"
    "Сохрани:\n"
    "- пути к файлам и модули которые обсуждались\n"
    "- архитектурные решения и договорённости\n"
    "- состояние задач (что сделано, что не доделано)\n"
    "- какие инструменты вызывались и их краткие итоги: созданные/правленные "
    "файлы, выполненные команды и их ok/exit-статус\n"
    "- конвенции/стиль/правила которые пользователь упоминал\n"
    "- найденные баги и их статус\n"
    "Не пиши:\n"
    "- полное содержимое файлов\n"
    "- полные выводы инструментов\n"
    "- общие фразы и вежливость\n"
    "Блоки с пометкой PRIOR_SUMMARY / [PRIOR SUMMARY] — это прежние сжатия: "
    "интегрируй их факты в итог, не дублируя.\n"
    "Формат: маркированный список 5-15 строк, плотный, без воды. На русском."
)


def summarize_history(
    messages: list[dict[str, Any]],
    model: str = DEFAULT_MODEL,
    num_ctx: int | None = None,
    chat_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Ask the LLM to summarize the given user/assistant messages into a
    compact bulleted summary. Returns {'ok': bool, 'summary': str,
    'error': str | None, 'turn_count': int}.

    The summary is one assistant-shaped text block intended to replace
    the original messages in conversation_history on the next agent
    invocation.
    """
    cleaned = _coerce_history(messages)
    if not cleaned:
        return {"ok": True, "summary": "", "error": None, "turn_count": 0}

    # P9.3: never let the "auto" sentinel reach the provider as a literal model name —
    # resolve it through the same code route first (concrete callers are a no-op).
    from app.core.config import is_auto_route

    if is_auto_route(model):
        model = _resolve_code_route(model, num_ctx)[0]

    chat = chat_fn or _local_chat
    from app.application.context.profile import resolve_context_window

    context_profile = resolve_context_window(
        num_ctx,
        model=model,
        live=chat_fn is None,
        fresh=True,
    )
    effective_num_ctx = int(context_profile["ctx_size"])

    safe_input_tokens = max(1, int(context_profile["safe_input_budget"]))
    transcript_cap = max(4_096, safe_input_tokens * 2)
    per_message_cap = max(1_024, transcript_cap // 16)

    # First pass: walk newest -> oldest, take as much as fits.
    rev_lines: list[str] = []
    total = 0
    dropped_any = False
    for m in reversed(cleaned):
        role = m["role"]
        content = m["content"]
        if role == "system" or content.startswith(_RUNTIME_CONTEXT_PREFIX):
            # Runtime context from earlier turns stays assistant-shaped for the
            # main Qwen call, but the summarizer must still treat it as prior
            # context rather than as a normal agent answer.
            prefix = "PRIOR_SUMMARY:"
        elif role == "user":
            prefix = "USER:"
        else:
            prefix = "AGENT:"
        if len(content) > per_message_cap:
            content = content[:per_message_cap] + " [...]"
        line = f"{prefix} {content}"
        # +2 for the "\n\n" separator we'll add when joining
        if rev_lines and total + len(line) + 2 > transcript_cap:
            dropped_any = True
            break
        rev_lines.append(line)
        total += len(line) + 2

    lines = list(reversed(rev_lines))
    if dropped_any:
        lines.insert(
            0,
            "[... earlier messages dropped to stay under transcript cap; "
            "only most recent shown ...]",
        )
    transcript = "\n\n".join(lines)

    try:
        response = chat(
            model=model,
            messages=[
                {"role": "system", "content": SUMMARIZE_SYSTEM_PROMPT},
                {"role": "user", "content": "Диалог для сжатия:\n\n" + transcript},
            ],
            options={
                "num_ctx": effective_num_ctx,
                "active_context_limit": effective_num_ctx,
            },
        )
    except Exception as exc:
        logger.exception("Summarize history failed")
        return {"ok": False, "summary": "", "error": str(exc), "turn_count": len(cleaned)}

    msg = (response or {}).get("message") or {}
    text = (msg.get("content") or "").strip()
    return {"ok": True, "summary": text, "error": None, "turn_count": len(cleaned)}
