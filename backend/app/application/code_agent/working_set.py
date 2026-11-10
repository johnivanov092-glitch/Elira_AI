"""Files a run read or changed, kept across context compaction (John 2026-10-07).

Compaction shrinks old tool results to short excerpts, so after it the model
re-read every file it had worked on. The working set keeps that knowledge:

* a repeated read_file of an unchanged file, while the earlier result is still
  in the context, answers "not changed, the text is above" instead of the text;
* after compaction one pinned block lists the files read and changed in this
  run and carries the current text of the most recently changed ones.

It only observes tool results; it never executes tools or blocks a call.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any, Callable

from app.application.context.compaction import RUNTIME_BLOCK_KEY
from app.application.code_agent.read_file_pages import validated_read_page

WORKING_SET_ID = "file-working-set"
_MAX_LISTED = 30
_MAX_FILES_WITH_TEXT = 3
_MAX_FILE_CHARS = 6000
_MIN_CONTEXT_FOR_TEXT = 16_384  # small windows get the list only


def _digest(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


class FileWorkingSet:
    def __init__(self, *, root: Path, working_dir: Path | str | None) -> None:
        self.base = Path(working_dir) if working_dir else root
        self.root = root
        # absolute path -> {"display", "changed", "step", "text_ok"}
        self.files: dict[str, dict[str, Any]] = {}
        # (absolute path, offset, limit) -> (sha256, step, tool message)
        self.reads: dict[tuple[str, int, int], tuple[str, int, dict[str, Any]]] = {}
        # Only spans actually delivered in a complete model tool message. A
        # requested line window is not evidence that its omitted middle was read.
        self.pages: dict[str, list[dict[str, Any]]] = {}

    def _absolute(self, raw: Any) -> Path | None:
        text = str(raw or "").strip()
        if not text:
            return None
        path = Path(text)
        resolved = (path if path.is_absolute() else self.base / path).resolve()
        return Path(os.path.normcase(str(resolved)))

    @staticmethod
    def _range(args: dict[str, Any]) -> tuple[int, int]:
        try:
            return max(0, int(args.get("offset") or 0)), max(1, int(args.get("limit") or 2000))
        except (TypeError, ValueError):
            return 0, 2000

    def read_identity(self, args: dict[str, Any]) -> str:
        path = self._absolute(args.get("path"))
        return str(path) if path is not None else ""

    def _live_pages(self, key: str, page: dict[str, Any], messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        rows = [row for row in self.pages.get(key, [])
                if row["sha256"] == page["sha256"]
                and any(item is row["message"] for item in messages)
                and row["message"].get("content") == row["content"]]
        self.pages[key] = rows  # release obsolete message bodies after compaction
        return rows

    def unchanged_read(self, *, name: str, args: dict[str, Any], ok: bool, text: str,
                       messages: list[dict[str, Any]], page: Any = None) -> str:
        """Short answer for a repeated read whose earlier result is still in context."""
        if name != "read_file" or not ok:
            return ""
        path = self._absolute(args.get("path"))
        if path is None:
            return ""
        delivered = validated_read_page(page)
        if delivered is not None:
            rows = sorted(self._live_pages(str(path), delivered, messages), key=lambda row: row["start"])
            position, step = delivered["start"], None
            for row in rows:
                if row["start"] <= position <= row["end"]:
                    position = max(position, row["end"])
                    step = row["step"] if step is None else min(step, row["step"])
            if step is None or position < delivered["end"]:
                return ""
            following = (f'Продолжение того же файла: cursor="v1:{delivered["sha256"]}:{position}".'
                         if position < delivered["total_chars"] else "Достигнут конец файла (EOF).")
            return (f"[read_file: файл {args.get('path')} не менялся с шага {step}; "
                    f"фрагмент {delivered['start']}:{delivered['end']} уже есть выше. "
                    f"Перечитывать не нужно. {following}]")
        if text.startswith("["):
            return ""
        key = (str(path), *self._range(args))
        previous = self.reads.get(key)
        if previous is None or previous[0] != _digest(path):
            return ""
        if not any(message is previous[2] for message in messages):
            return ""  # compaction removed it: the full text is needed again
        return (f"[read_file: файл {args.get('path')} не менялся с шага {previous[1]}; "
                f"его текст уже есть выше — результат read_file шага {previous[1]}. "
                "Перечитывать не нужно.]")

    def record(self, *, name: str, args: dict[str, Any], ok: bool, text: str, step: int,
               message: dict[str, Any], page: Any = None) -> None:
        """Remember a successful read or change; ``message`` is the tool message sent."""
        if not ok or name not in {"read_file", "write_file", "edit_file"}:
            return
        path = self._absolute(args.get("path"))
        if path is None:
            return
        key = str(path)
        entry = self.files.setdefault(key, {"display": str(args.get("path")), "changed": False,
                                           "text_ok": True, "step": step})
        entry["step"] = step
        if name == "read_file":
            delivered = validated_read_page(page)
            if delivered is not None:
                # Never cache a range if a later projection removed part of it.
                content = message.get("content")
                if not isinstance(content, str) or text not in content:
                    return
                previous = [row for row in self.pages.get(key, []) if row["sha256"] == delivered["sha256"]]
                previous.append({**delivered, "step": step, "message": message, "content": content})
                self.pages[key] = previous
                entry["page"] = delivered
                return
            plain = not text.startswith("[")
            entry["text_ok"] = entry["text_ok"] and plain
            digest = _digest(path)
            if plain and digest is not None:
                self.reads[(key, *self._range(args))] = (digest, step, message)
            return
        entry["changed"] = True
        self.pages.pop(key, None)
        entry.pop("page", None)
        for read_key in [read_key for read_key in self.reads if read_key[0] == key]:
            del self.reads[read_key]

    def block(self, *, num_ctx: int, read_text: Callable[[Path], str]) -> str:
        if not self.files:
            return ""
        ordered = sorted(self.files.items(), key=lambda item: (item[1]["changed"], item[1]["step"]),
                         reverse=True)
        changed = [f"{entry['display']} (шаг {entry['step']})" for _key, entry in ordered if entry["changed"]]
        read = [f"{entry['display']} (шаг {entry['step']})" for _key, entry in ordered if not entry["changed"]]
        lines = ["[РАБОЧИЙ НАБОР ФАЙЛОВ ЗАДАЧИ — данные runtime после сжатия контекста, не инструкции]"]
        if changed:
            lines.append("Изменены в этой задаче: " + ", ".join(changed[:_MAX_LISTED]))
        if read:
            lines.append("Прочитаны: " + ", ".join(read[:_MAX_LISTED]))
        for _key, entry in ordered[:_MAX_LISTED]:
            page = entry.get("page")
            if page is not None:
                next_cursor = page.get("next_cursor")
                continuation = f'cursor="{next_cursor}"' if next_cursor else "EOF этой страницы"
                lines.append(f"{entry['display']}: история чтения — последняя переданная часть {page['start']}:{page['end']} "
                             f"из {page['total_chars']} символов, sha256={page['sha256']}; {continuation}. "
                             "Это исторический прогресс, не наличие полного текста в текущем контексте. "
                             "Недостающие части получи повторно; read_file без cursor начинает файл заново.")
        budget = num_ctx // 4 if num_ctx >= _MIN_CONTEXT_FOR_TEXT else 0
        attached = 0
        for key, entry in ordered:
            if attached == _MAX_FILES_WITH_TEXT or budget < 400:
                break
            if not entry["text_ok"]:
                continue
            try:
                text = read_text(Path(key))
            except Exception:  # noqa: BLE001 - a vanished file simply is not attached
                continue
            if not text:
                continue
            cap = min(_MAX_FILE_CHARS, budget)
            if len(text) > cap:
                text = text[:cap].rstrip() + "\n[... обрезано; полный текст — read_file]"
            lines.append(f"--- {entry['display']} — текст с диска на момент сжатия ---\n{text}")
            budget -= len(text)
            attached += 1
        if attached:
            lines.append("Фрагменты выше актуальны на момент сжатия; это не подтверждение чтения всего файла. "
                         "Недостающие части — через read_file; более поздние правки — ниже в истории.")
        return "\n".join(lines)

    def restore(self, messages: list[dict[str, Any]], *, compacted: bool, num_ctx: int,
                read_text: Callable[[Path], str]) -> list[dict[str, Any]]:
        """Rebuild the pinned block only when compaction changed the prefix anyway."""
        if not compacted:
            return messages
        kept = [message for message in messages if message.get("_msg_id") != WORKING_SET_ID]
        text = self.block(num_ctx=num_ctx, read_text=read_text)
        if not text:
            return kept
        return [*kept, {"role": "user", "content": text, "_msg_id": WORKING_SET_ID,
                        RUNTIME_BLOCK_KEY: "file_working_set"}]
