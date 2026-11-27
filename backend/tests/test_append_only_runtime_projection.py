"""Append-only provider transcript for hybrid-attention models (owner's decision 2026-11-27).

Inkling 2 on vLLM reuses its prompt cache only from the end of an earlier
request: a runtime block updated inside the leading system message made every
such step a cold read (captured Elira runs, 2026-11-27: step 2 took 0 of 13,677
prompt tokens from cache after the skill reminder entered the system message).
With layout "append" each step's request must strictly extend the previous one.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
BACKEND_ROOT = ROOT / "backend"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.application.code_agent import history as history_mod  # noqa: E402
from app.application.code_agent.history import (  # noqa: E402
    RUNTIME_SECTION_HEADER,
    RUNTIME_UPDATE_HEADER,
    AppendOnlyRuntimeProjection,
    project_for_provider,
    project_runtime_roles,
)
from app.application.context.compaction import (  # noqa: E402
    RUNTIME_BLOCK_KEY,
    TASK_CONTRACT_MARKER_VALUE,
    TASK_CONTRACT_PREFIX,
    TASK_STATE_MARKER_KEY,
)

SYSTEM = {"role": "system", "content": "Ты — Elira."}
USER = {"role": "user", "content": "Создай файл и посчитай сумму"}


def _contract(goal: str) -> dict:
    return {"role": "assistant", "content": TASK_CONTRACT_PREFIX + '{"original_goal":"' + goal + '"}',
            TASK_STATE_MARKER_KEY: TASK_CONTRACT_MARKER_VALUE}


def _block(text: str, msg_id: str, kind: str = "guidance") -> dict:
    return {"role": "user", "content": text, "_msg_id": msg_id, RUNTIME_BLOCK_KEY: kind}


def _call(call_id: str) -> list[dict]:
    return [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": call_id, "type": "function", "function": {"name": "run_bash", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": call_id, "content": f"result {call_id}"},
    ]


def _step1() -> list[dict]:
    return [SYSTEM, _contract("сумма"), _block("[Инструкции текущей задачи]\nРаботай.", "run:guidance:1"), USER]


class AppendOnlyProjectionTest(unittest.TestCase):
    def test_first_step_is_todays_request(self):
        messages = _step1()
        self.assertEqual(AppendOnlyRuntimeProjection().project(messages), project_runtime_roles(messages))

    def test_next_step_extends_previous_request_exactly(self):
        transcript = AppendOnlyRuntimeProjection()
        first = transcript.project(_step1())
        messages = [*_step1(), *_call("c1"),
                    _block("[Рабочее напоминание Elira] Проверь навыки.", "elira-skill-reminder", "pinned")]
        second = transcript.project(messages)
        self.assertEqual(second[:len(first)], first)
        self.assertEqual([m["role"] for m in second[len(first):]], ["assistant", "tool", "system"])
        update = second[-1]["content"]
        self.assertTrue(update.startswith(RUNTIME_UPDATE_HEADER))
        self.assertIn("Проверь навыки", update)
        # Blocks already sent are not repeated, and the standard layout would
        # have rewritten the leading system message instead.
        self.assertNotIn("Работай.", update)
        self.assertNotEqual(project_runtime_roles(messages)[0], first[0])

    def test_changed_block_is_appended_once_and_unchanged_steps_add_nothing(self):
        transcript = AppendOnlyRuntimeProjection()
        transcript.project(_step1())
        messages = _step1()
        messages[1] = _contract("сумма и число строк")
        messages += _call("c1")
        second = transcript.project(messages)
        self.assertIn("сумма и число строк", second[-1]["content"])
        third = transcript.project([*messages, *_call("c2")])
        self.assertEqual(third[:len(second)], second)
        self.assertEqual([m["role"] for m in third[len(second):]], ["assistant", "tool"])

    def test_act_now_notice_rides_on_the_new_tool_result(self):
        transcript = AppendOnlyRuntimeProjection()
        transcript.project(_step1())
        notice = {"role": "user", "content": "Ответь по прочитанному.", RUNTIME_BLOCK_KEY: "web_answer_due"}
        projected = transcript.project([*_step1(), *_call("c1"), notice])
        self.assertEqual(projected[-1]["role"], "tool")
        self.assertIn("Ответь по прочитанному.", projected[-1]["content"])

    def test_notice_after_an_already_sent_tool_result_goes_to_the_end(self):
        transcript = AppendOnlyRuntimeProjection()
        messages = [*_step1(), *_call("c1")]
        sent = transcript.project(messages)
        notice = {"role": "user", "content": "Исправь формат вызова.", RUNTIME_BLOCK_KEY: "tool_trace_correction"}
        projected = transcript.project([*messages, notice])
        self.assertEqual(projected[:len(sent)], sent)
        self.assertEqual(projected[-1]["role"], "system")
        self.assertIn("Исправь формат вызова.", projected[-1]["content"])

    def test_compaction_and_rewritten_history_restart_with_todays_request(self):
        transcript = AppendOnlyRuntimeProjection()
        transcript.project(_step1())
        later = [*_step1(), *_call("c1")]
        self.assertEqual(transcript.project(later, compacted=True), project_runtime_roles(later))
        rewritten = [*_step1(), *_call("c1")]
        rewritten[-1] = {**rewritten[-1], "content": "shortened result"}
        self.assertEqual(transcript.project(rewritten), project_runtime_roles(rewritten))

    def test_restored_data_without_a_new_tool_result_never_gains_system_weight(self):
        transcript = AppendOnlyRuntimeProjection()
        messages = [*_step1(), *_call("c1")]
        transcript.project(messages)
        restored = {"role": "user", "content": "[Восстановленные выдержки] текст", RUNTIME_BLOCK_KEY: "restored_sources"}
        projected = transcript.project([*messages, restored])
        self.assertEqual(projected, project_runtime_roles([*messages, restored]))
        self.assertNotIn("Восстановленные", projected[0]["content"])

    def test_private_keys_added_later_do_not_break_the_prefix(self):
        transcript = AppendOnlyRuntimeProjection()
        messages = _step1()
        first = transcript.project(messages)
        messages[-1]["_msg_id"] = "run:task-input:3"
        second = transcript.project([*messages, *_call("c1")])
        self.assertEqual(second[:len(first)], first)

    def test_layout_selects_the_transcript_and_resets_it(self):
        transcript = AppendOnlyRuntimeProjection()
        with mock.patch.object(history_mod, "server_prompt_layout", return_value="append"):
            project_for_provider(_step1(), transcript)
            self.assertTrue(transcript.active)
        with mock.patch.object(history_mod, "server_prompt_layout", return_value="system_section"):
            later = [*_step1(), *_call("c1")]
            self.assertEqual(project_for_provider(later, transcript), project_runtime_roles(later))
            self.assertFalse(transcript.active)

    def test_standard_projection_keeps_the_single_system_section(self):
        projected = project_runtime_roles([*_step1(), *_call("c1")])
        self.assertEqual([m["role"] for m in projected], ["system", "user", "assistant", "tool"])
        self.assertIn(RUNTIME_SECTION_HEADER, projected[0]["content"])


FINAL = {"role": "assistant", "content": "Готово: сумма 42."}
NEXT = {"role": "user", "content": "мало данных"}


def _finished_run() -> tuple[list[dict], dict]:
    """A run of two steps (a pinned block arrives at step 2) and its exported final transcript."""
    transcript = AppendOnlyRuntimeProjection()
    transcript.project(_step1())
    transcript.project([*_step1(), *_call("c1"),
                        _block("[Рабочее напоминание Elira] Проверь навыки.", "elira-skill-reminder", "pinned")])
    return transcript._sent, transcript.export_state()


def _next_reply(contract: str = "мало данных", system: dict = SYSTEM) -> list[dict]:
    """The next run's step 1: the earlier history, this reply's own blocks, the new user text."""
    return [system, USER, *_call("c1"), FINAL, _contract(contract),
            _block("[Инструкции текущей задачи]\nРаботай.", "run2:guidance:1"), NEXT]


class NextReplyContinuesTranscriptTest(unittest.TestCase):
    """Owner's request 2026-11-28: a new reply extends the previous run's request too."""

    def test_next_reply_extends_the_previous_runs_final_request(self):
        earlier, state = _finished_run()
        projected = AppendOnlyRuntimeProjection.from_state(state).project(_next_reply())
        self.assertEqual(projected[:len(earlier)], [history_mod._wire_view(m) for m in earlier])
        self.assertEqual([m["role"] for m in projected[len(earlier):]], ["assistant", "system", "user"])
        update = projected[-2]["content"]
        self.assertTrue(update.startswith(RUNTIME_UPDATE_HEADER))
        self.assertIn("мало данных", update)
        self.assertIn(history_mod._NEW_REPLY_NOTICE, update)
        self.assertIn("[Инструкции текущей задачи]", update)
        self.assertNotIn("Работай.", update)
        self.assertEqual(projected[-1], NEXT)

    def test_base_text_is_never_persisted_and_prefix_round_trips(self):
        import json

        base_marker = "synthetic private base only for this test"
        system = {"role": "system", "content": base_marker + " \n"}
        for old_blocks in ([], [_contract("old")]):
            with self.subTest(with_runtime=bool(old_blocks)):
                transcript = AppendOnlyRuntimeProjection()
                earlier = transcript.project([system, USER, *old_blocks])
                saved = transcript.export_state()
                encoded = json.dumps(saved, ensure_ascii=False)
                self.assertNotIn(base_marker, encoded)
                later = AppendOnlyRuntimeProjection.from_state(json.loads(encoded)).project(
                    [system, USER, FINAL, NEXT]
                )
                self.assertEqual(later[:len(earlier)], [history_mod._wire_view(message) for message in earlier])
                self.assertIn(history_mod._NEW_REPLY_NOTICE, later[-2]["content"])

    def test_a_new_turn_reissues_current_guidance_after_an_intervening_change(self):
        first = AppendOnlyRuntimeProjection()
        first.project([SYSTEM, _block("[Guidance]\nRule A", "run1:guidance"), USER])
        second = AppendOnlyRuntimeProjection.from_state(first.export_state())
        second.project([SYSTEM, USER, FINAL, _block("[Guidance]\nRule B", "run2:guidance"), NEXT])
        third = AppendOnlyRuntimeProjection.from_state(second.export_state()).project(
            [SYSTEM, USER, FINAL, NEXT, FINAL, _block("[Guidance]\nRule A", "run3:guidance"), USER]
        )
        self.assertIn("Rule A", third[-2]["content"])
        self.assertNotIn("Rule B", third[-2]["content"])

    def test_new_turn_references_an_identical_unique_block_and_expires_removed_blocks(self):
        first = AppendOnlyRuntimeProjection()
        first.project([SYSTEM, USER, _block("[Guidance]\nKeep this instruction", "run1:guidance"),
                       _block("[Obsolete]\nStop the previous job", "run1:obsolete")])
        second = AppendOnlyRuntimeProjection.from_state(first.export_state()).project(
            [SYSTEM, USER, FINAL, _block("[Guidance]\nKeep this instruction", "run2:guidance"), NEXT]
        )
        notice = second[-2]["content"]
        self.assertIn(history_mod._NEW_REPLY_NOTICE, notice)
        self.assertIn("[Guidance]", notice)
        self.assertNotIn("Keep this instruction", notice)
        self.assertNotIn("[Obsolete]", notice)

    def test_single_run_keeps_frozen_base_and_original_update_order(self):
        transcript = AppendOnlyRuntimeProjection()
        first = transcript.project(_step1())
        changed_leading_message = {"role": "system", "content": "Transient in-run system changes."}
        second = transcript.project([changed_leading_message, *_step1()[1:], NEXT, _contract("next step")])
        self.assertEqual(second[:len(first)], first)
        self.assertEqual(second[-2], NEXT)
        self.assertIn("next step", second[-1]["content"])

    def test_changed_base_prompt_rebuilds_the_request(self):
        _, state = _finished_run()
        messages = _next_reply(system={"role": "system", "content": "Ты — Elira. Новый каталог навыков."})
        self.assertEqual(AppendOnlyRuntimeProjection.from_state(state).project(messages),
                         project_runtime_roles(messages))

    def test_rewritten_history_rebuilds_the_request(self):
        _, state = _finished_run()
        messages = _next_reply()
        messages[3] = {**messages[3], "content": "другой результат"}
        self.assertEqual(AppendOnlyRuntimeProjection.from_state(state).project(messages),
                         project_runtime_roles(messages))

    def test_changed_reasoning_rebuilds_the_request(self):
        earlier = AppendOnlyRuntimeProjection()
        stored_answer = {**FINAL, "reasoning_content": "First reasoning"}
        earlier.project([SYSTEM, USER, stored_answer, NEXT])
        revised_answer = {**stored_answer, "reasoning_content": "Different reasoning"}
        messages = [SYSTEM, USER, revised_answer, NEXT, FINAL, USER]
        self.assertEqual(AppendOnlyRuntimeProjection.from_state(earlier.export_state()).project(messages),
                         project_runtime_roles(messages))

    def test_malformed_state_starts_fresh(self):
        for state in (None, {}, {"version": 2}, {"version": 1, "base_sha256": "x", "sent": [], "covered": [],
                                                  "delivered": []},
                      {"version": 1, "base_sha256": "x", "sent": [{"role": "system"}], "covered": [],
                       "delivered": {"a": "b"}}):
            self.assertFalse(AppendOnlyRuntimeProjection.from_state(state).active, state)

    def test_inactive_transcript_exports_nothing(self):
        self.assertIsNone(AppendOnlyRuntimeProjection().export_state())


class ProviderTranscriptJournalTest(unittest.TestCase):
    def test_saved_transcript_is_bound_to_the_final_history(self):
        import tempfile

        from app.application.code_agent.run_journal import RunJournal

        _, state = _finished_run()
        with tempfile.TemporaryDirectory() as tmp:
            journal = RunJournal("a" * 32, runs_root=Path(tmp))
            journal.run_dir.mkdir(parents=True)
            journal._state = {"model_history": {"schema": 1, "sha256": "f" * 64}}
            journal.checkpoint_provider_transcript(state)
            self.assertEqual(journal.load_provider_transcript(), state)
            journal._state = {"model_history": {"schema": 1, "sha256": "e" * 64}}
            self.assertIsNone(journal.load_provider_transcript())
            journal.checkpoint_provider_transcript(None)
            self.assertFalse(journal.provider_transcript_path.exists())

    def test_transcript_altered_by_journal_redaction_is_never_replayed(self):
        import tempfile

        from app.application.code_agent.run_journal import RunJournal

        transcript = AppendOnlyRuntimeProjection()
        transcript.project([SYSTEM, USER, _block("Authorization: Bearer a_fake_fixture_secret_1234", "secret")])
        with tempfile.TemporaryDirectory() as tmp:
            journal = RunJournal("b" * 32, runs_root=Path(tmp))
            journal.run_dir.mkdir(parents=True)
            journal._state = {"model_history": {"schema": 1, "sha256": "f" * 64}}
            _, clean = _finished_run()
            journal.checkpoint_provider_transcript(clean)
            self.assertTrue(journal.provider_transcript_path.exists())
            journal.checkpoint_provider_transcript(transcript.export_state())
            self.assertFalse(journal.provider_transcript_path.exists())
            self.assertIsNone(journal.load_provider_transcript())
            journal.checkpoint_provider_transcript(clean)
            journal._state["model_history_error"] = "snapshot_write_failed"
            self.assertIsNone(journal.load_provider_transcript())
            journal.checkpoint_provider_transcript(clean)
            self.assertFalse(journal.provider_transcript_path.exists())


class ServerPromptLayoutTest(unittest.TestCase):
    def _layout(self, models: list[dict], env: dict[str, str] | None = None) -> str:
        from app.infrastructure.llm import openai_compatible as oc

        def fake_get(url: str, **_kw: object) -> mock.Mock:
            resp = mock.Mock()
            if url.endswith("/props"):
                import requests

                resp.raise_for_status.side_effect = requests.HTTPError("404")
            else:
                resp.raise_for_status.return_value = None
                resp.json.return_value = {"data": models}
            return resp

        environment = {"LLAMA_SERVER_ENABLED": "true", "LLAMA_SERVER_BASE_URL": "http://srv:8011/v1",
                       "LLAMA_SERVER_MODEL": "local-model", "LLAMA_SERVER_PROMPT_LAYOUT": "", **(env or {})}
        oc._props_ctx_cache.clear()
        with mock.patch.dict("os.environ", environment), mock.patch.object(oc.requests, "get", side_effect=fake_get):
            try:
                return oc.server_prompt_layout()
            finally:
                oc._props_ctx_cache.clear()

    def test_inkling_on_vllm_uses_append(self):
        root = "/models/cache/huggingface/hub/models--mrfakename--Inkling-2-Mini-abliterated/snapshots/c81c10d"
        layout = self._layout([{"id": "local-model", "owned_by": "vllm", "root": root, "max_model_len": 1048576}])
        self.assertEqual(layout, "append")

    def test_other_vllm_models_keep_the_system_section(self):
        layout = self._layout([{"id": "local-model", "owned_by": "vllm", "root": "/models/target",
                                "max_model_len": 131072}])
        self.assertEqual(layout, "system_section")

    def test_environment_override_wins(self):
        root = "/models/Inkling-2-Mini"
        layout = self._layout([{"id": "local-model", "owned_by": "vllm", "root": root, "max_model_len": 4096}],
                              env={"LLAMA_SERVER_PROMPT_LAYOUT": "system_section"})
        self.assertEqual(layout, "system_section")


if __name__ == "__main__":
    unittest.main()
