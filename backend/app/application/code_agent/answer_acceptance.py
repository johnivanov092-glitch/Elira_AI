"""Ordered final-answer checks; the coordinator applies returned effects.

This owner retains correction state, but does not call the model, executor,
memory or journal. Existing TaskOutcome/RunEvidence remain the fact owners.
"""
from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
import json
import logging
import re
from typing import Any, Literal

from app.application.code_agent.answer_contracts import (
    explicit_quote_request, normalize_quote_word_counts, quote_word_limit_correction,
    quote_word_limit_violations,
)
from app.application.code_agent.run_evidence import RunEvidence, drop_unverified_quotes
from app.application.code_agent.task_outcomes import TaskOutcome
from app.application.code_agent.taskspec import requires_native_proof
from app.application.code_agent.web_points import (
    blocking_problems, date_read_links, describe_point_problems, drop_citation_numbers, drop_site_labels,
    link_bare_urls, point_problems, prefer_written_addresses, reattribute_points, remove_unverified_points,
    resolve_web_labels, web_requested,
)
from app.application.context.compaction import RUNTIME_BLOCK_KEY

logger = logging.getLogger(__name__)

MEMORY_ANSWER_NOTE = "_Взято из памяти: в интернете для этого ответа не искала._"
DEVICE_ANSWER_NOTE = "_Без обращения к ПК: для этого ответа на ПК ничего не выполнялось и не проверялось._"
_DEVICE_ACTION_CORRECTION = (
    "[Проверка действия] В этом прогоне инструмент ПК ({tools}) не вызывался: на ПК ничего не выполнено "
    "и о его нынешнем состоянии ничего не известно. Порядок работы в чате ПК: задача → действие инструментом → "
    "ответ по его результату. Если оператор просит выполнить что-то на ПК или узнать что-то о ПК — вызови "
    "инструмент сейчас и ответь по тому, что он вернул. Если обращение к ПК для ответа не нужно — ответь "
    "без слов о выполнении и без вывода команд."
)
# Tools that cannot bring anything from outside; any other one (run_bash, MCP,
# browser, SSH…) may have, so its answer is not called "from memory".
_LOCAL_ONLY_TOOLS = frozenset({
    "todo_update", "capability_load", "ask_user", "memory", "recall", "library",
    "read_file", "glob", "grep", "project_map", "write_file", "edit_file", "math",
})

_MARKDOWN_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)")
_ANSWER_SENTENCE = re.compile(r"(?<=[.!?])(?=[ \t]+\S)")
_BARE_VERIFICATION_CLAIM = re.compile(r"провер(?:ено|ил[аи]?)[.!]?", re.IGNORECASE)
_WHOLE_RESULT_VERIFIED = re.compile(
    r"\b(?:"
    r"вс[её]\s+(?:полностью\s+)?провер(?:ен[аоы]?|ил[аи]?)"
    r"|провер(?:ен[аоы]?|ил[аи]?)\s+вс[её](?!\s+(?:тесты|файлы|примеры|ссылки)\b)"
    r"|(?:собран[аоы]?|выполнен[аоы]?|заверш[её]н[аоы]?|готов[аоы]?)\s+и\s+проверен[аоы]?"
    r"|(?:задача|работа|проект|программа|приложение|результат)\s+(?:полностью\s+)?проверен[аоы]?"
    r"|(?:задачу|работу|проект|программу|приложение|результат)\s+(?:полностью\s+)?проверил[аи]?"
    r"|все\s+(?:требования|критерии)\s+(?:подтверждены|проверены)"
    r"|проверка\s+(?:всей\s+задачи|всего\s+проекта)\s+(?:успешно\s+)?пройдена"
    r"|(?:built|completed|done)\s+and\s+(?:fully\s+)?verified"
    r"|all\s+(?:requirements|criteria)\s+(?:have\s+been\s+)?(?:verified|confirmed)"
    r")\b",
    re.IGNORECASE,
)
_NEGATED_VERIFICATION = re.compile(r"\b(?:не|ещ[её] не|пока не|not|never)\s+$", re.IGNORECASE)
_SCOPED_VERIFICATION = re.compile(r"^[, \t]*(?:не полностью|частично|только|кроме)\b", re.IGNORECASE)


def _without_whole_result_claims(text: str) -> str:
    """Drop only affirmative task-wide verification claims from an unverified answer."""
    result: list[str] = []
    fence = ""
    for line in text.split("\n"):
        stripped = line.lstrip()
        marker = stripped[:3]
        if marker in {"```", "~~~"}:
            if not fence or fence == marker:
                fence = "" if fence else marker
            result.append(line)
            continue
        if fence or stripped.startswith(">"):
            result.append(line)
            continue
        sentences = _ANSWER_SENTENCE.split(line)
        kept = []
        for sentence in sentences:
            prose = re.sub(r"`[^`]*`|«[^»]*»", "", sentence).replace("**", "").replace("__", "")
            if _BARE_VERIFICATION_CLAIM.fullmatch(prose.strip()) or any(
                not _NEGATED_VERIFICATION.search(prose[:match.start()])
                and not _SCOPED_VERIFICATION.match(prose[match.end():])
                for match in _WHOLE_RESULT_VERIFIED.finditer(prose)
            ):
                continue
            kept.append(sentence)
        result.append("".join(kept) if len(kept) == len(sentences) else "".join(kept).lstrip())
    return "\n".join(result)


def index_page_links(answer_text: str, index_pages: Collection[str]) -> list[str]:
    """Home/section pages the answer cites as a source (unique, in order)."""
    keys = {url.rstrip("/") for url in index_pages}
    return list(dict.fromkeys(match.group(2) for match in _MARKDOWN_LINK.finditer(answer_text)
                              if match.group(2).rstrip("/") in keys))

RetryReason = Literal[
    "background", "evidence", "delivery", "quote", "quote_source", "web_source",
    "device_action", "completion_claim",
]


@dataclass(frozen=True)
class AcceptanceDecision:
    action: Literal["retry", "accept"]
    text: str
    answer_status: Literal["complete", "degraded"] = "complete"
    reason: RetryReason | None = None
    correction: str = ""
    log_note: str | None = None
    activate_groups: tuple[str, ...] = ()
    event: dict[str, Any] | None = None
    event_task_outcome: bool = False
    event_runtime_activation: bool = False
    retain_rejected_answer: bool = True
    # retry: repeat the step without the chat's earlier turns; accept: put them back.
    fresh_context: bool = False
    restore_context: bool = False
    completion: dict[str, Any] | None = None

    @property
    def messages(self) -> tuple[dict[str, str], ...]:
        if self.action != "retry":
            return ()
        # Runtime corrections are projected into the system section; the
        # rejected text is quoted there, never left as the model's last reply.
        correction = {"role": "user", "content": self.correction, RUNTIME_BLOCK_KEY: "answer_correction"}
        if not self.retain_rejected_answer:
            return (correction,)
        return ({"role": "assistant", "content": self.text, RUNTIME_BLOCK_KEY: "rejected_answer"},
                correction)


@dataclass
class AnswerAcceptance:
    download_delivery_correction_sent: bool = False
    evidence_answer_correction_sent: bool = False
    quote_correction_sent: bool = False
    quote_source_correction_sent: bool = False
    web_source_correction_sent: bool = False
    device_action_correction_sent: bool = False
    completion_claim_correction_sent: bool = False
    device_first_answer: str = ""

    @staticmethod
    def _with_rendered_numbers(text: str, run_evidence: RunEvidence) -> str:
        numbered = run_evidence.numbered_read_pages()
        text = resolve_web_labels(text, run_evidence.web_labels, numbered)
        if not numbered:
            # Nothing was read: a [n] in a web answer names no page.
            return drop_site_labels(drop_citation_numbers(text)) if run_evidence.web_researched else text
        from app.application.skill_services.web_answers import render_numbered_links
        return drop_site_labels(link_bare_urls(render_numbered_links(prefer_written_addresses(text, numbered),
                                                                     numbered)))

    def commit(self, decision: AcceptanceDecision) -> None:
        """Commit one-shot flags after the coordinator applies earlier effects."""
        if decision.reason == "web_source":
            self.web_source_correction_sent = True
        elif decision.reason == "evidence":
            self.evidence_answer_correction_sent = True
        elif decision.reason == "delivery":
            self.download_delivery_correction_sent = True
        elif decision.reason == "quote":
            self.quote_correction_sent = True
        elif decision.reason == "quote_source":
            self.quote_source_correction_sent = True
        elif decision.reason == "device_action":
            self.device_action_correction_sent = True
        elif decision.reason == "completion_claim":
            self.completion_claim_correction_sent = True

    def evaluate(
        self, *, final_text: str, raw_user_message: str,
        pending_redirected_jobs: Collection[int], active_capability_groups: Collection[str],
        task_outcome: TaskOutcome, run_evidence: RunEvidence,
        code_input_epoch: int, quote_word_limit: int | None,
        durable_task: str = "", criteria_rows: list[dict] | None = None,
        persistence_policy: dict[str, Any] | None = None, step: int, run_id: str,
        device_tools: Collection[str] = (), called_tools: Collection[str] = (),
    ) -> AcceptanceDecision:
        if pending_redirected_jobs:
            pending_list = ", ".join(str(pid) for pid in sorted(pending_redirected_jobs))
            return AcceptanceDecision(
                "retry", final_text, reason="background", correction=(
                    "[internal background-job correction] Задачу нельзя "
                    "завершать, пока автоматически перенесённая SSH job не "
                    "получила terminal status. Вызови "
                    "run_server(action='logs', kind='job', pid=...) для каждого PID: "
                    f"{pending_list}. Если status=running — опроси позже; "
                    "если completed/failed/cancelled — учти результат и "
                    "только затем отвечай пользователю."
                ),
                log_note="completion blocked by redirected SSH job: " + pending_list,
            )
        runtime_echo = (final_text.lstrip().startswith(("[Системный ответ]", "[ТЕКУЩИЙ КОНТРАКТ ЗАДАЧИ"))
                        and "[ТЕКУЩИЙ КОНТРАКТ ЗАДАЧИ" not in raw_user_message)
        if runtime_echo and not self.evidence_answer_correction_sent:
            return AcceptanceDecision("retry", final_text, reason="evidence", correction=(
                "Вместо ответа выведены внутренние данные runtime. Они не являются результатом задачи. "
                "Выполни исходный запрос существующими инструментами и дай содержательный ответ пользователю. "
                "Для поиска прочитай источники, изложи подтверждённое со ссылками; не печатай контракт или план вместо ответа."
            ))
        # John 2026-11-11: task → action → answer by its result. In a PC chat the PC is reached only through
        # its tool, so a run that never called it has done nothing there and knows nothing new about it
        # (run a58ee0ee printed an invented command output, the next ones wrote «выполнено»). Such an answer
        # sends the model back to the action once; a second one is accepted and says so itself (below).
        # The repeated step runs without the chat's earlier turns: measured on the real model, a chat full of
        # bare "done" answers was copied 9 times out of 9 with the note alone. If the PC is still not needed
        # (a question, not a task), the first answer stands — it was written with the whole chat in view.
        device_untouched = bool(device_tools) and not (
            (run_evidence.tool_names | frozenset(called_tools)) & frozenset(device_tools))
        if device_untouched and not self.device_action_correction_sent and not runtime_echo:
            self.device_first_answer = final_text
            return AcceptanceDecision(
                "retry", final_text, reason="device_action",
                correction=_DEVICE_ACTION_CORRECTION.format(tools=", ".join(sorted(device_tools))),
                log_note="answer without a call to the PC tool",
                event={"type": "answer_format_correction", "step": step, "contract": "device_action"},
                # The unbacked text is not kept as a reply the next step could build on.
                retain_rejected_answer=False, fresh_context=True,
            )
        if device_untouched and self.device_first_answer.strip() and not runtime_echo:
            final_text = self.device_first_answer
        if quote_word_limit is not None:
            final_text = normalize_quote_word_counts(final_text)
        # Names in «…» are typography, not quotations, unless quotes were requested.
        skip_quoted_names = not (quote_word_limit is not None or explicit_quote_request(
            raw_user_message or str(durable_task or "")))
        quote_source_problems = [item for item in run_evidence.citations(final_text, skip_names=skip_quoted_names)
                                 if item.get("status") == "unresolved"]
        if quote_source_problems and not self.quote_source_correction_sent:
            return AcceptanceDecision(
                "retry", final_text, reason="quote_source", correction=(
                    "[Проверка источников] Ссылка или дословная цитата не подтверждена показанными источниками: "
                    + json.dumps([{key: item.get(key, "source_unavailable") for key in ("source_id", "reason")}
                                  for item in quote_source_problems], ensure_ascii=False)
                    + ". Исправь только ответ: найди дословный текст в уже показанных веб-выдержках "
                    "и укажи точную [[source:id]] именно этого отрывка рядом с цитатой. "
                    "Совпадение URL страницы не подтверждает другой отрывок. Не выдумывай ID "
                    "и не повторяй успешное чтение. Если цитата не подтверждается, явно сообщи об этом. "
                    + ("Дословные цитаты пользователь не запрашивал: вместо них дай точный пересказ "
                       "прочитанного со ссылками. Верни готовый ответ на исходный вопрос без обсуждения "
                       "служебной проверки и без неподтверждённых цитат." if skip_quoted_names else "")
                ),
                log_note="exact quote does not match cited excerpt",
                event={"type": "answer_format_correction", "step": step, "contract": "quote_source"},
                retain_rejected_answer=(run_evidence.has_mutations or task_outcome.artifact_contract_seen),
            )
        quote_source_failed = bool(quote_source_problems)
        # A home/section page holds headlines, not the facts, and every point must
        # come from the page it cites (and from the asked period): in deep research
        # one chance to open the right articles; then the unverified points go.
        # A quick search (10–20 s, John 2026-10-11) gets no extra model call: they go at once.
        # Only when the user asked for the web: a search the model chose for a knowledge
        # question keeps its points and loses only the links that do not carry them.
        request_text = raw_user_message or str(durable_task or "")
        strict_web = web_requested(request_text)
        try:
            checked_text = self._with_rendered_numbers(final_text, run_evidence)
        except Exception:
            logger.warning("numbered web citations unavailable", exc_info=True)
            checked_text = final_text
        # A point another read page carries is re-cited at acceptance, not retried.
        checked_text, _ = reattribute_points(checked_text, run_evidence.web_page_texts,
                                             run_evidence.web_page_dates, request_text, link_carried=strict_web)
        index_cited = index_page_links(checked_text, run_evidence.web_index_pages)
        # A line naming a file this run changed reports the run's own work: the tool call backs it, not a page.
        own_files = run_evidence.changed_file_names
        unsupported_points = blocking_problems(point_problems(
            checked_text, run_evidence.web_page_texts, run_evidence.web_page_dates, request_text,
            researched=run_evidence.web_researched, own_files=own_files))
        if ((index_cited or unsupported_points) and strict_web and run_evidence.web_deep
                and not self.web_source_correction_sent):
            reasons = []
            if unsupported_points and not run_evidence.numbered_read_pages():
                reasons.append("в этом прогоне не прочитано ни одной статьи: главные страницы и выдача поиска "
                               "дают только заголовки, это не источник")
            if index_cited:
                reasons.append("ссылка на главную или рубрику (это заголовок, а не статья): " + ", ".join(index_cited))
            if unsupported_points:
                reasons.append("пункта нет ни в одной прочитанной статье или статья вне периода: "
                               + describe_point_problems(unsupported_points))
            return AcceptanceDecision(
                "retry", final_text, reason="web_source", correction=(
                    "[Проверка веб-источников] " + "; ".join(reasons) + ". Для каждого такого пункта открой "
                    "его статью одним web_fetch по метке (L…/S…) и сошлись номером [n] именно этой статьи, "
                    "либо убери пункт. Остальной ответ не меняй и не упоминай в нём эту проверку."
                ),
                log_note="web answer points lack their cited source",
                event={"type": "answer_format_correction", "step": step, "contract": "web_source_citation"},
            )
        missing_downloads = task_outcome.missing_deliveries()
        unbacked_downloads = task_outcome.unbacked_download_links(final_text)
        delivery_problems = {"targets": missing_downloads, "links": unbacked_downloads}
        if (missing_downloads or unbacked_downloads) and not self.download_delivery_correction_sent:
            return AcceptanceDecision(
                "retry", final_text, reason="delivery", correction=(
                    "[internal delivery correction] Для файлов, запрошенных через resource_publish, "
                    "либо выданных ссылок нет подтверждённой публикации текущих байтов: "
                    + json.dumps(delivery_problems, ensure_ascii=False)
                    + ". Проверь файлы и опубликуй через resource_publish; используй только "
                    "ссылку из успешного результата. Удали выдуманную ссылку, если файл не создан. "
                    "Не объявляй неудачную попытку публикации успешной: при невозможности восстановить "
                    "файл объясни конкретную проблему, сохранив остальной результат."
                ),
                log_note="declared/attempted file delivery lacks current publication",
                event={"type": "task_outcome_changed", "step": step},
                event_task_outcome=True,
            )
        download_delivery_failed = bool(missing_downloads or unbacked_downloads)
        if download_delivery_failed:
            final_text = task_outcome.mark_unbacked_download_links(final_text, unbacked_downloads)
            final_text = final_text.rstrip() + (
                "\n\nПубликация для скачивания не подтверждена для текущих файлов или ссылок: "
                + json.dumps(delivery_problems, ensure_ascii=False)
                + ". Успешного подтверждения доставки этих байтов нет."
            )
        unverified_document_qa_claim = run_evidence.has_unverified_document_qa_claim(final_text)
        if unverified_document_qa_claim:
            final_text = run_evidence.document_qa_backstop()
        if quote_word_limit is not None:
            final_text = normalize_quote_word_counts(final_text)
        quote_violations = quote_word_limit_violations(final_text, max_words=quote_word_limit)
        if quote_violations and not self.quote_correction_sent:
            return AcceptanceDecision(
                "retry", final_text, reason="quote",
                correction=quote_word_limit_correction(quote_violations),
                log_note="corrected explicit quote word limit",
                event={"type": "answer_format_correction", "step": step,
                       "contract": "quote_word_limit", "limit": quote_word_limit,
                       "word_counts": [item.word_count for item in quote_violations]},
            )
        quote_format_failed = bool(quote_violations)
        if quote_format_failed:
            final_text = (
                "Не удалось выполнить условие цитирования: превышен лимит "
                f"{quote_word_limit} слов или неверно указано число слов в цитате. "
                "Ответ не прошёл проверку этого условия."
            )
        # John 2026-10-06: the answer stays; a link to a page this run did not
        # read loses its address and gets a mark (lost with the 09.10 web move).
        unread_links_marked = False
        try:
            # Read pages are cited by number; the address comes from the run, never the model.
            final_text = self._with_rendered_numbers(final_text, run_evidence)
            final_text, _ = reattribute_points(final_text, run_evidence.web_page_texts,
                                               run_evidence.web_page_dates, request_text, link_carried=strict_web)
            points = point_problems(final_text, run_evidence.web_page_texts, run_evidence.web_page_dates,
                                    request_text, researched=run_evidence.web_researched, own_files=own_files)
            unread_urls = {str(item.url) for item in run_evidence.unread_web_links(final_text)}
            # John 2026-10-11: only verified points reach the chat; the rest is removed.
            final_text, removed_points = remove_unverified_points(
                final_text, points, unread_urls | run_evidence.web_index_pages, strict=strict_web,
                own_files=own_files)
            unread_links_marked = strict_web and removed_points > 0
            if removed_points:
                logger.info("run %s: web answer lost %d unverified points or links", run_id, removed_points)
            final_text = date_read_links(final_text, run_evidence.web_page_dates)
        except Exception:  # a missing/broken web skill must not lose the answer
            logger.warning("unread web link check unavailable", exc_info=True)
        # Use the same outcome for the accepted answer and every terminal consumer.
        # A failed or missing requirement remains observable without forcing a retry.
        completion = task_outcome.completion(
            run_evidence, criteria_rows=criteria_rows,
            result_incomplete=download_delivery_failed,
        )
        missing_native_proof = any(
            requires_native_proof(row) and not row.get("conditional") and row["status"] != "confirmed"
            for row in completion["criteria"]
        )
        if completion["completion_status"] == "unverified" or missing_native_proof:
            grounded_text = _without_whole_result_claims(final_text)
            if grounded_text != final_text:
                if not self.completion_claim_correction_sent:
                    return AcceptanceDecision(
                        "retry", final_text, reason="completion_claim",
                        correction=(
                            "[Итог проверки задачи] Обязательные критерии ещё не подтверждены. "
                            "Перепиши итог без утверждения, что вся задача проверена. "
                            "Сохрани фактические результаты отдельных проверок и укажи, что осталось подтвердить."
                        ),
                        log_note="whole-task verification claim contradicts the recorded outcome",
                        event={"type": "answer_format_correction", "step": step, "contract": "completion_claim"},
                        event_task_outcome=True,
                    )
                final_text = "Выполнение задачи по обязательным критериям пока не подтверждено."
                if grounded_text.strip():
                    final_text += "\n\n" + grounded_text.strip()
        answer_status = (
            "degraded" if (completion["partial"]
                           or unverified_document_qa_claim or quote_format_failed
                           or quote_source_failed or unread_links_marked or runtime_echo) else "complete"
        )
        if runtime_echo:
            final_text = "Содержательный ответ не получен: модель повторила внутренние данные задачи."
        if quote_source_failed:
            # Keep the verified answer; drop only the unconfirmed quotes.
            final_text = drop_unverified_quotes(
                final_text, run_evidence.quote_bindings(final_text, skip_names=skip_quoted_names))
            if any(item.get("status") == "unresolved" for item in run_evidence.citations(final_text)):
                final_text += "\n\nЧасть ссылок на источники не подтверждена; связанные с ними выводы требуют проверки."
        # John 2026-10-13: the user asked for the web and this answer used none —
        # the chat says it came from memory (run 815801cc wrote "я нашла" over invented CVEs).
        if (strict_web and not run_evidence.web_researched and not run_evidence.sources
                and run_evidence.tool_names <= _LOCAL_ONLY_TOOLS and final_text.strip() and not runtime_echo):
            final_text = MEMORY_ANSWER_NOTE + "\n\n" + final_text
        # The same plain statement for a PC chat: the operator sees that nothing was run on the PC, and the
        # next turn's history does not hold a bare "done" that no tool stands behind.
        if device_untouched and final_text.strip() and not runtime_echo:
            final_text = DEVICE_ANSWER_NOTE + "\n\n" + final_text
        return AcceptanceDecision("accept", final_text, answer_status=answer_status,
                                  restore_context=device_untouched, completion=completion)
