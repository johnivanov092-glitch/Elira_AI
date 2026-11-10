"""Plain text pages preserve every character and bind continuation to exact file bytes."""
from __future__ import annotations

import hashlib
import re

import pytest

from app.application.code_agent.read_file_pages import READ_PAGE_TEXT_LIMIT, validated_read_page
from app.application.code_agent.tools._files import tool_read_file


def body(result: dict) -> str:
    content = result["text"].split("\n", 1)[1].rsplit("\n[read_file ", 1)[0]
    return re.sub(r"(?m)^ *[0-9]+\t", "", content)


def read_all(root, name: str, *, limit: int = 2000) -> tuple[str, list[dict]]:
    cursor = None
    pages = []
    chunks = []
    position = 0
    for _ in range(1000):
        result = tool_read_file(root, path=name, limit=limit, cursor=cursor)
        assert result["ok"], result
        page = validated_read_page(result["read_page"])
        assert page is not None
        assert page["start"] == position
        assert len(result["text"]) <= READ_PAGE_TEXT_LIMIT
        chunk = body(result)
        assert len(chunk) == page["end"] - page["start"]
        chunks.append(chunk)
        pages.append(page)
        if not page["has_more"]:
            assert page["next_cursor"] is None
            assert "EOF; next_read: none" in result["text"].split("\n", 1)[0]
            return "".join(chunks), pages
        assert page["end"] > position
        assert f'cursor="{page["next_cursor"]}"' in result["text"].split("\n", 1)[0]
        position, cursor = page["end"], page["next_cursor"]
    pytest.fail("paging did not reach EOF")


def test_many_lines_are_delivered_contiguously_without_a_missing_middle(tmp_path):
    text = "".join(f"строка {index:04d}: " + "данные " * 12 + "\n" for index in range(900))
    text = text.replace("строка 0450:", "УНИКАЛЬНАЯ СЕРЕДИНА:")
    target = tmp_path / "long.md"
    raw = text.encode("utf-8")
    target.write_bytes(raw)
    actual, pages = read_all(tmp_path, target.name)
    assert actual == text
    assert len(pages) > 2
    assert actual.count("УНИКАЛЬНАЯ СЕРЕДИНА") == 1
    assert all(page["sha256"] == hashlib.sha256(raw).hexdigest() for page in pages)
    assert target.read_bytes() == raw


@pytest.mark.parametrize("codec", ["utf-8-sig", "utf-16"])
def test_unicode_crlf_bom_and_no_final_newline_are_lossless(tmp_path, codec):
    text = "начало\r\n" + ("слово😀 e\u0301\r\n" * 2500) + "последняя строка"
    raw = text.encode(codec)
    target = tmp_path / "unicode.txt"
    target.write_bytes(raw)
    actual, pages = read_all(tmp_path, target.name)
    assert actual == text.replace("\r\n", "\n")
    assert len(pages) > 1
    assert all(page["sha256"] == hashlib.sha256(raw).hexdigest() for page in pages)
    assert target.read_bytes() == raw


def test_one_huge_line_continues_inside_that_line_before_the_following_line(tmp_path):
    text = "Я😀e\u0301" * 9000 + "\nAFTER-HUGE-LINE"
    (tmp_path / "huge.txt").write_text(text, encoding="utf-8")
    actual, pages = read_all(tmp_path, "huge.txt", limit=1)
    assert actual == text
    assert len(pages) > 3
    assert pages[0]["start_line"] == 0 and pages[0]["end_line"] == 1
    assert pages[1]["start_line"] == 0 and pages[1]["end_line"] == 1
    assert pages[-1]["start_line"] == 1 and pages[-1]["end_line"] == 2


@pytest.mark.parametrize("text,total_lines", [("", 0), ("\n", 1), ("\n\n", 2), ("last", 1), ("last\n", 1)])
def test_empty_blank_and_short_eof_pages(tmp_path, text, total_lines):
    (tmp_path / "short.txt").write_text(text, encoding="utf-8")
    actual, pages = read_all(tmp_path, "short.txt")
    assert actual == text
    assert len(pages) == 1
    assert pages[0]["total_lines"] == total_lines
    assert pages[0]["end"] == len(text)
    assert not pages[0]["has_more"]


def test_legacy_offset_limit_are_lines_and_keep_their_clamping(tmp_path):
    (tmp_path / "lines.txt").write_text("a\nb\nc", encoding="utf-8")
    result = tool_read_file(tmp_path, path="lines.txt", offset=1, limit=1)
    assert body(result) == "b\n"
    assert "    2\tb\n" in result["text"]
    assert result["read_page"]["start"] == 2
    assert result["read_page"]["end"] == 4
    clamped = tool_read_file(tmp_path, path="lines.txt", offset=-10, limit=0)
    assert body(clamped) == "a\n"
    after = tool_read_file(tmp_path, path="lines.txt", offset=100)
    assert body(after) == "" and after["read_page"]["start"] == 5
    assert after["read_page"]["next_cursor"] is None


def test_cursor_overrides_line_offset_and_eof_cursor_is_valid(tmp_path):
    text = "a" * 25000
    (tmp_path / "cursor.txt").write_text(text, encoding="utf-8")
    first = tool_read_file(tmp_path, path="cursor.txt")
    page = first["read_page"]
    continued = tool_read_file(tmp_path, path="cursor.txt", offset=9999, cursor=page["next_cursor"])
    assert continued["read_page"]["start"] == page["end"]
    eof = tool_read_file(tmp_path, path="cursor.txt", cursor=f"v1:{page['sha256']}:{len(text)}")
    assert eof["ok"] and body(eof) == "" and eof["read_page"]["next_cursor"] is None


@pytest.mark.parametrize("cursor", ["", "v2:" + "a" * 64 + ":0", "v1:" + "A" * 64 + ":0",
    "v1:" + "a" * 64 + ":-1", "v1:" + "a" * 64 + ":01", "v1:" + "a" * 64 + ":" + "1" * 100,
    1, True, {}, []])
def test_malformed_cursor_returns_an_explicit_error(tmp_path, cursor):
    (tmp_path / "source.txt").write_text("content", encoding="utf-8")
    result = tool_read_file(tmp_path, path="source.txt", cursor=cursor)
    assert result["ok"] is False and result["error"] == "invalid_read_cursor"
    assert "read_page" not in result


def test_cursor_beyond_current_text_is_refused(tmp_path):
    raw = b"content"
    (tmp_path / "source.txt").write_bytes(raw)
    result = tool_read_file(tmp_path, path="source.txt", cursor=f"v1:{hashlib.sha256(raw).hexdigest()}:8")
    assert result["ok"] is False and result["error"] == "invalid_read_cursor"


def test_raw_file_changes_invalidate_cursor_even_when_normalized_text_is_the_same(tmp_path):
    target = tmp_path / "changed.txt"
    target.write_bytes(b"first\r\nsecond")
    first = tool_read_file(tmp_path, path=target.name, limit=1)
    target.write_bytes(b"first\nsecond")
    result = tool_read_file(tmp_path, path=target.name, cursor=first["read_page"]["next_cursor"])
    assert result["ok"] is False and result["error"] == "stale_read_cursor"
    assert result["sha256"] == hashlib.sha256(target.read_bytes()).hexdigest()
    restarted = tool_read_file(tmp_path, path=target.name)
    assert restarted["ok"] and body(restarted) == "first\nsecond"


@pytest.mark.parametrize("offset,limit", [(None, 1), (0, None), ("bad", 1), (0, float("inf"))])
def test_invalid_line_range_is_an_error_not_a_cursor_or_file_failure(tmp_path, offset, limit):
    (tmp_path / "source.txt").write_text("content", encoding="utf-8")
    result = tool_read_file(tmp_path, path="source.txt", offset=offset, limit=limit)
    assert result["ok"] is False and result["error"] == "invalid_read_range"


@pytest.mark.parametrize("change", [{"version": True}, {"start": True}, {"end": -1}, {"has_more": "yes"},
    {"next_cursor": "v1:" + "a" * 64 + ":1"}, {"sha256": "invalid"}, {"end_line": 0}])
def test_metadata_validator_rejects_inconsistent_or_wrongly_typed_pages(tmp_path, change):
    (tmp_path / "source.txt").write_text("a\nb\n", encoding="utf-8")
    page = tool_read_file(tmp_path, path="source.txt", limit=1)["read_page"]
    assert validated_read_page(page) == page
    assert validated_read_page({**page, **change}) is None
    assert validated_read_page(None) is None
