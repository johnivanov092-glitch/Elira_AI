"""Contiguous, bounded plain-text pages; cursors bind normalized positions to raw bytes."""
from __future__ import annotations

from bisect import bisect_right
import hashlib
import re
from typing import Any

READ_PAGE_TEXT_LIMIT = 10_000
_SHA256 = re.compile(r"[a-f0-9]{64}\Z")
_CURSOR = re.compile(r"v1:([a-f0-9]{64}):(0|[1-9][0-9]{0,19})\Z")
_PAGE_FIELDS = frozenset({"version", "sha256", "start", "end", "total_chars", "total_lines",
                          "has_more", "next_cursor", "start_line", "end_line"})


class ReadPageError(ValueError):
    def __init__(self, code: str, message: str, sha256: str) -> None:
        super().__init__(message)
        self.code = code
        self.sha256 = sha256


def _cursor_position(cursor: Any, sha256: str, total_chars: int) -> int:
    match = _CURSOR.fullmatch(cursor) if isinstance(cursor, str) else None
    if match is None:
        raise ReadPageError("invalid_read_cursor", "cursor must be v1:<raw-sha256>:<normalized-char-offset>", sha256)
    if match[1] != sha256:
        raise ReadPageError("stale_read_cursor", "file changed; start a new read without the old cursor", sha256)
    position = int(match[2])
    if position > total_chars:
        raise ReadPageError("invalid_read_cursor", "cursor position is outside this file", sha256)
    return position


def validated_read_page(value: Any) -> dict[str, Any] | None:
    """Validate authoritative tool metadata without parsing the display text.

    Character bounds and source-line bounds are half-open. A partial line is
    included in the touched line range, so a page inside line zero has 0:1.
    """
    if not isinstance(value, dict) or not _PAGE_FIELDS <= value.keys():
        return None
    if type(value["version"]) is not int or value["version"] != 1:
        return None
    if not isinstance(value["sha256"], str) or not _SHA256.fullmatch(value["sha256"]):
        return None
    numbers = ("start", "end", "total_chars", "total_lines", "start_line", "end_line")
    if any(type(value[key]) is not int or value[key] < 0 for key in numbers):
        return None
    if not 0 <= value["start"] <= value["end"] <= value["total_chars"]:
        return None
    if not 0 <= value["start_line"] <= value["end_line"] <= value["total_lines"]:
        return None
    if (value["total_chars"] == 0) != (value["total_lines"] == 0):
        return None
    if value["end"] > value["start"] and value["end_line"] <= value["start_line"]:
        return None
    more = value["end"] < value["total_chars"]
    if type(value["has_more"]) is not bool or value["has_more"] != more:
        return None
    if more and value["end"] <= value["start"]:
        return None
    expected = f"v1:{value['sha256']}:{value['end']}" if more else None
    if value["next_cursor"] != expected:
        return None
    return {key: value[key] for key in _PAGE_FIELDS}


def build_read_file_page(raw: bytes, text: str, *, offset: int = 0, limit: int = 2000,
                         cursor: str | None = None) -> dict[str, Any]:
    """Render at most 10,000 characters, including numbering and progress text.

    ``text`` is decoded with the existing file reader and normalized to LF.
    Without a cursor, offset/limit retain their legacy zero-based line units
    and clamping. With a cursor, its absolute character position takes priority
    over offset; limit still bounds the number of touched source lines.
    """
    sha256 = hashlib.sha256(raw).hexdigest()
    try:
        first_line = max(0, int(offset))
        line_limit = max(1, int(limit))
    except (TypeError, ValueError, OverflowError) as exc:
        raise ReadPageError("invalid_read_range", "offset and limit must be integer line counts", sha256) from exc
    lines = text.splitlines(keepends=True)
    starts = [0]
    for line in lines:
        starts.append(starts[-1] + len(line))
    total_lines, total_chars = len(lines), len(text)
    if cursor is None:
        first_line = min(first_line, total_lines)
        start = starts[first_line]
    else:
        start = _cursor_position(cursor, sha256, total_chars)
        first_line = min(bisect_right(starts, start) - 1, total_lines)
    target_end = starts[min(total_lines, first_line + line_limit)]

    def render(end: int) -> dict[str, Any]:
        end_line = bisect_right(starts, end - 1) if end > start else first_line
        has_more = end < total_chars
        next_cursor = f"v1:{sha256}:{end}" if has_more else None
        page = {"version": 1, "sha256": sha256, "start": start, "end": end,
                "total_chars": total_chars, "total_lines": total_lines,
                "has_more": has_more, "next_cursor": next_cursor,
                "start_line": first_line, "end_line": end_line}
        continuation = f'next_read: same path, cursor="{next_cursor}"' if has_more else "EOF; next_read: none"
        header = (f"[read_file chars={start}:{end}/{total_chars}; "
                  f"lines={first_line}:{end_line}/{total_lines}; sha256={sha256}; {continuation}]\n")
        body = "".join(f"{index + 1:>5}\t{text[max(start, starts[index]):min(end, starts[index + 1])]}"
                       for index in range(first_line, end_line))
        footer = f"\n[read_file {continuation}]"
        return {"text": header + body + footer, "read_page": page}

    # Raw content alone cannot exceed the complete display budget. This bounds
    # rendering work even for a single enormous source line.
    candidate_end = min(target_end, start + READ_PAGE_TEXT_LIMIT)
    candidate = render(candidate_end)
    if len(candidate["text"]) <= READ_PAGE_TEXT_LIMIT:
        return candidate
    low, high = start, candidate_end
    while low < high:
        middle = (low + high + 1) // 2
        if len(render(middle)["text"]) <= READ_PAGE_TEXT_LIMIT:
            low = middle
        else:
            high = middle - 1
    if low == start and start < target_end:
        raise ReadPageError("read_page_budget", "page metadata leaves no room for source content", sha256)
    return render(low)
