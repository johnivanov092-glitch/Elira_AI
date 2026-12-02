"""Tests for tool-output truncation in the LLM-facing messages list.

Locally we don't pay for tokens, but `num_ctx` is a hard cap. A single
50KB tool output (e.g. `run_bash('pytest -v')` on a big project, or
`read_file('package-lock.json')`) would eat the entire context window
and start truncating the system prompt off the front. These tests pin
the smart-truncation behavior that prevents that.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[2]
BACKEND_ROOT = ROOT / "backend"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.application.code_agent.agent_loop import (  # noqa: E402
    TOOL_RESULT_LLM_LIMIT,
    _truncate_for_llm,
    stream_code_agent,
)
from app.application.code_agent.read_file_pages import READ_PAGE_TEXT_LIMIT  # noqa: E402
from app.application.code_agent.tools._files import tool_read_file  # noqa: E402


class TruncateForLlmTest(unittest.TestCase):
    """Pure unit tests for the truncation helper."""

    def test_small_text_passes_through_unchanged(self) -> None:
        text = "Edited foo.py (1 replacement)"
        self.assertEqual(_truncate_for_llm(text), text)

    def test_text_at_limit_passes_through(self) -> None:
        text = "a" * TOOL_RESULT_LLM_LIMIT
        self.assertEqual(_truncate_for_llm(text), text)

    def test_oversized_text_keeps_head_and_tail(self) -> None:
        # Build a recognizable head + middle + tail, sized from the limit (12000 → 20000, owner
        # 2026-12-02): the kept head is 65% of it, the tail 35%.
        head = "HEADER_LINE_AT_START\n" + ("a" * int(TOOL_RESULT_LLM_LIMIT * 0.7))
        middle = "z" * (TOOL_RESULT_LLM_LIMIT * 2)   # filler that should be dropped
        tail = ("b" * int(TOOL_RESULT_LLM_LIMIT * 0.4)) + "\nFOOTER_LINE_AT_END"
        text = head + middle + tail

        result = _truncate_for_llm(text)
        self.assertLess(len(result), len(text))
        # Both head AND tail must survive — that's the whole point
        self.assertIn("HEADER_LINE_AT_START", result)
        self.assertIn("FOOTER_LINE_AT_END", result)
        # Middle must be dropped
        self.assertNotIn("z" * 200, result)
        # There must be an explicit truncation marker so the LLM knows
        self.assertIn("truncated", result.lower())

    def test_truncation_marker_includes_byte_count(self) -> None:
        text = "x" * 50000
        result = _truncate_for_llm(text)
        # Marker should mention how many chars were cut so the agent
        # can decide whether to do a follow-up read_file with offset.
        import re
        match = re.search(r"truncated (\d+) chars", result)
        self.assertIsNotNone(match, f"no byte count in marker: {result[-200:]}")
        cut = int(match.group(1))
        self.assertGreater(cut, 30000)  # Should have cut a meaningful chunk

    def test_result_length_within_budget(self) -> None:
        text = "x" * 100_000
        result = _truncate_for_llm(text)
        # Truncated output must be reasonably close to the limit
        # (some slack for the marker text)
        self.assertLessEqual(len(result), TOOL_RESULT_LLM_LIMIT + 200)

    def test_custom_limit_respected(self) -> None:
        text = "y" * 5000
        result = _truncate_for_llm(text, limit=1000)
        self.assertLess(len(result), 5000)
        self.assertIn("truncated", result.lower())

    def test_empty_text_passes_through(self) -> None:
        self.assertEqual(_truncate_for_llm(""), "")


class StreamFeedsTruncatedToolOutputToLlmTest(unittest.TestCase):
    """Generic output is truncated; bounded read pages reach the LLM intact.

    The visible frontend event follows its own smaller truncation.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        # Lay down a big file the agent will "read"
        self.big_file = self.root / "huge.txt"
        self.big_file.write_text("LINE_START\n" + ("X" * 80000) + "\nLINE_END\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_huge_read_file_page_reaches_second_llm_call_intact(self) -> None:
        """First step: agent calls read_file on a huge file. Second step:
        the LLM receives the entire bounded page with an exact continuation,
        without claiming the unread tail."""
        seen_messages: list[list[dict[str, Any]]] = []

        responses = iter([
            # Step 1: model asks to read the big file
            {
                "message": {
                    "content": "",
                    "tool_calls": [{
                        "function": {
                            "name": "read_file",
                            "arguments": {"path": "huge.txt"},
                        }
                    }],
                }
            },
            # Step 2: model produces final text
            {"message": {"content": "Got it.", "tool_calls": []}},
        ])

        def fake_chat(**kwargs):
            # Snapshot the messages list right before responding
            msgs = kwargs.get("messages", [])
            seen_messages.append([dict(m) for m in msgs])
            return next(responses)

        expected = tool_read_file(self.root, path="huge.txt")
        self.assertTrue(expected["ok"])
        events = list(stream_code_agent(
            user_message="read huge.txt",
            project_root=self.root,
            chat_fn=fake_chat,
            permission_mode="bypass",
        ))

        # Find the tool result in the messages list that went into the
        # SECOND LLM call (step 2 — the model that produces the answer)
        self.assertGreaterEqual(len(seen_messages), 2, "fake_chat should have been called twice")
        second_call_messages = seen_messages[1]
        tool_msgs = [m for m in second_call_messages if m.get("role") == "tool"]
        self.assertEqual(len(tool_msgs), 1, "exactly one tool result expected")
        tool_content = tool_msgs[0]["content"]
        read_events = [e for e in events if e.get("type") == "tool_call"
                       and e.get("tool") == "read_file"]
        self.assertEqual(len(read_events), 1)
        self.assertEqual(read_events[0]["read_page"], expected["read_page"])
        page = read_events[0]["read_page"]
        self.assertEqual(tool_content, expected["text"])
        self.assertLessEqual(len(tool_content), READ_PAGE_TEXT_LIMIT)
        self.assertLessEqual(len(tool_content), TOOL_RESULT_LLM_LIMIT)
        self.assertEqual(page["start"], 0)
        self.assertGreater(page["end"], page["start"])
        self.assertLess(page["end"], page["total_chars"])
        self.assertTrue(page["has_more"])
        continuation = f'next_read: same path, cursor="v1:{page["sha256"]}:{page["end"]}"'
        self.assertEqual(page["next_cursor"], f'v1:{page["sha256"]}:{page["end"]}')
        self.assertIn(continuation, tool_content.split("\n", 1)[0])
        self.assertTrue(tool_content.endswith(f"[read_file {continuation}]"))
        self.assertNotIn("truncated", tool_content.lower())
        self.assertNotIn("LINE_END", tool_content)
        self.assertNotIn("EOF;", tool_content)
        # Run finished cleanly
        done = events[-1]
        self.assertTrue(done["ok"])

    def test_small_tool_output_passes_unchanged_to_llm(self) -> None:
        """write_file produces a tiny 'Created foo.py (N chars)' message.
        That must NOT be touched by truncation."""
        seen_messages: list[list[dict[str, Any]]] = []
        responses = iter([
            {
                "message": {
                    "content": "",
                    "tool_calls": [{
                        "function": {
                            "name": "write_file",
                            "arguments": {"path": "tiny.py", "content": "x = 1\n"},
                        }
                    }],
                }
            },
            # Step 2: the model tries to close. Because files were edited but
            # nothing was verified, the soft verification gate nudges once more
            # (reminder-injection, not a hard block), so the model answers again.
            {"message": {"content": "ok", "tool_calls": []}},
            {"message": {"content": "ok", "tool_calls": []}},
        ])

        def fake_chat(**kwargs):
            seen_messages.append([dict(m) for m in kwargs.get("messages", [])])
            return next(responses)

        events = list(stream_code_agent(
            user_message="create tiny.py",
            project_root=self.root,
            chat_fn=fake_chat,
            permission_mode="bypass",
        ))
        second_call = seen_messages[1]
        tool_msgs = [m for m in second_call if m.get("role") == "tool"]
        self.assertEqual(len(tool_msgs), 1)
        # The write_file tool returns something like "Created tiny.py (6 chars)"
        # — that's tiny, must pass through unchanged
        self.assertNotIn("truncated", tool_msgs[0]["content"].lower())
        # And the run finished
        self.assertTrue(events[-1]["ok"])


if __name__ == "__main__":
    unittest.main()
