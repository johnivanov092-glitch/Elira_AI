"""Each web answer point must come from the page it cites and from the asked period
(KZ runs 648a0f64 / 98a78e8c, 2026-10-11)."""
from __future__ import annotations

from datetime import date

from app.application.code_agent.answer_acceptance import AnswerAcceptance
from app.application.code_agent.run_evidence import RunEvidence
from app.application.code_agent.task_outcomes import TaskOutcome
from app.application.code_agent.web_points import point_problems, remove_unverified_points

ROYAL = "https://www.zakon.kz/politika/6534612-korol-belgii-prileteli.html"
STORM = "https://www.zakon.kz/nauka/6534599-moshchnaya-magnitnaya-burya.html"
CASPIAN = "https://regtv.kz/2026/09/24/gibel-voennosluzhashchikh-na-kaspii.html"
TEXTS = {
    ROYAL: "[2] [fetched: royal] Король Бельгии Филипп и королева Матильда прилетели в Астану. "
           "Токаев встретил высоких гостей в аэропорту. Визит продлится с 11 по 14 октября.",
    STORM: "[3] [fetched: storm] Мощная магнитная буря обрушилась на Землю, учёные предупредили о последствиях "
           "для самочувствия и связи.",
    CASPIAN: "[4] [fetched: caspian] Во время учений на Каспии погибли 12 военнослужащих, возбуждено уголовное дело.",
}
DATES = {ROYAL: "2026-10-11", STORM: "2026-10-11", CASPIAN: "2026-09-24"}
TODAY = date(2026, 10, 11)


def test_a_point_from_its_page_passes_and_a_borrowed_headline_fails():
    answer = (f"- Король Филипп и королева Матильда прилетели в Астану, Токаев встретил их в аэропорту [zakon]({ROYAL}).\n"
              f"- Казахстан решительно осудил атаки хуситов на объекты Саудовской Аравии [zakon]({STORM}).")
    problems = point_problems(answer, TEXTS, DATES, "Новости Казахстана", TODAY)
    assert [problem["line"] for problem in problems] == [1]
    assert "хуситов" in problems[0]["missing"]


def test_a_number_absent_from_the_page_fails():
    answer = f"- На Каспии погибли 15 военнослужащих, возбуждено уголовное дело [regtv]({CASPIAN})."
    assert point_problems(answer, TEXTS, DATES, "Что случилось на Каспии?", TODAY)[0]["missing"] == ["15"]


def test_an_article_older_than_the_asked_week_is_out_of_period():
    answer = f"- На Каспии погибли 12 военнослужащих, возбуждено уголовное дело [regtv]({CASPIAN})."
    problems = point_problems(answer, TEXTS, DATES, "Новости Казахстана за последнюю неделю", TODAY)
    assert problems == [{"line": 0, "excerpt": problems[0]["excerpt"], "missing": [], "old": ["2026-09-24"],
                         "weak": []}]
    assert point_problems(answer, TEXTS, DATES, "Что случилось на Каспии?", TODAY) == []
    digest = f"## ЧП\n{answer}\n\n## Политика\n- Король прилетел в Астану [zakon]({ROYAL})."
    cleaned, removed = remove_unverified_points(digest, point_problems(
        digest, TEXTS, DATES, "Новости Казахстана за последнюю неделю", TODAY), set())
    assert removed == 1 and "## ЧП" not in cleaned and "Каспии" not in cleaned  # empty section goes too
    assert cleaned.startswith("## Политика\n- Король прилетел") and "Убрано пунктов" not in cleaned


def test_acceptance_asks_once_then_marks_the_point():
    evidence = RunEvidence()
    evidence.record_tool_result(
        tool_name="web_fetch", arguments={"urls": ["L3", "L6"], "mode": "deep"}, execution_status="ok",
        output={"ok": True, "page_numbers": {ROYAL: 1, STORM: 2},
                "page_texts": {ROYAL: TEXTS[ROYAL], STORM: TEXTS[STORM]},
                "page_dates": {ROYAL: DATES[ROYAL], STORM: DATES[STORM]},
                "pages": [{"url": ROYAL, "final_url": ROYAL, "title": "Король", "ok": True},
                          {"url": STORM, "final_url": STORM, "title": "Буря", "ok": True}],
                "sources": [{"url": ROYAL, "status": "excerpt"}, {"url": STORM, "status": "excerpt"}]},
        text_result="", state_changed=False)
    answer = ("- Король Филипп и королева Матильда прилетели в Астану, Токаев встретил их в аэропорту [1].\n"
              "- Казахстан решительно осудил атаки хуситов на объекты Саудовской Аравии [2].")
    owner = AnswerAcceptance()

    def evaluate(step):
        return owner.evaluate(
            final_text=answer, raw_user_message="Новости Казахстана", pending_redirected_jobs=(),
            active_capability_groups=set(), task_outcome=TaskOutcome(), run_evidence=evidence,
            code_input_epoch=0, quote_word_limit=None, step=step, run_id="kz-points")
    first = evaluate(4)
    assert first.action == "retry" and first.reason == "web_source" and "хуситов" in first.correction
    owner.commit(first)
    second = evaluate(5)
    assert second.action == "accept" and second.answer_status == "degraded"
    assert second.text.split("\n")[0].endswith(f"[zakon.kz, 11.10.2026]({ROYAL}).")  # the page's date
    assert "хуситов" not in second.text and "Убрано пунктов" not in second.text
    # A quick search (SWE run 16109bde, +7 s past 20 s) gets no extra model call: the point goes at once.
    quick = RunEvidence()
    quick.record_tool_result(
        tool_name="web_fetch", arguments={"urls": ["L3", "L6"], "mode": "quick"}, execution_status="ok",
        output=evidence_output(ROYAL, STORM),
        text_result="", state_changed=False)
    at_once = AnswerAcceptance().evaluate(
        final_text=answer, raw_user_message="Новости Казахстана", pending_redirected_jobs=(),
        active_capability_groups=set(), task_outcome=TaskOutcome(), run_evidence=quick,
        code_input_epoch=0, quote_word_limit=None, step=4, run_id="kz-quick")
    assert at_once.action == "accept" and "хуситов" not in at_once.text and "Король" in at_once.text


def evidence_output(*urls: str) -> dict:
    return {"ok": True, "page_numbers": {url: number for number, url in enumerate(urls, 1)},
            "page_texts": {url: TEXTS[url] for url in urls}, "page_dates": {url: DATES[url] for url in urls},
            "pages": [{"url": url, "final_url": url, "title": url, "ok": True} for url in urls],
            "sources": [{"url": url, "status": "excerpt"} for url in urls]}


def test_headlines_with_no_article_read_get_one_correction_then_go():
    # KZ run efb2e8ef: only home pages were opened; the answer cited [1]…[13] and passed untouched.
    evidence = RunEvidence()
    evidence.record_tool_result(
        tool_name="web_fetch", arguments={"urls": ["S3"], "mode": "deep"}, execution_status="ok",
        output={"ok": True, "index_pages": ["https://www.zakon.kz/"], "labels": {"L1": ROYAL},
                "pages": [{"url": "https://www.zakon.kz/", "final_url": "https://www.zakon.kz/", "ok": True}],
                "sources": [{"url": "https://www.zakon.kz/", "status": "excerpt"}]},
        text_result="", state_changed=False)
    answer = ("Сделано: собрал сводки.\nОсталось: ничего — данных достаточно.\n\n## Политика\n"
              "- Король Филипп и королева Матильда прибыли в Астану (11 окт) [1][3]\n"
              "- Казахстан осудил атаки хуситов на объекты Саудовской Аравии [3]")
    owner = AnswerAcceptance()

    def evaluate(step):
        return owner.evaluate(
            final_text=answer, raw_user_message="Новости Казахстана за неделю", pending_redirected_jobs=(),
            active_capability_groups=set(), task_outcome=TaskOutcome(), run_evidence=evidence,
            code_input_epoch=0, quote_word_limit=None, step=step, run_id="kz-nothing-read")
    first = evaluate(4)
    assert first.action == "retry" and first.reason == "web_source"
    assert "не прочитано ни одной статьи" in first.correction
    owner.commit(first)
    second = evaluate(5)
    assert second.action == "accept" and second.answer_status == "degraded"
    assert "Король" not in second.text and "[1]" not in second.text and "Осталось" not in second.text
    assert "Подтверждённых пунктов нет: все 2 убраны" in second.text and "## Политика" not in second.text


def test_a_russian_table_row_about_an_english_page_keeps_its_main_figure():
    # SWE run 57ad0d5a: the row was dropped for 95/256 and Russian wording.
    card = "https://huggingface.co/Qwen/Qwen3.8-Flash-Next"
    texts = {card: "[2] [fetched: card] Benchmark | Qwen3.8-Flash-Next\nSWE-Bench Multilingual | 81.0\n"
                   "SWE-Bench Pro | 62.5 (mini-SWE-agent)"}
    row = (f"| **Qwen3.8-Flash-Next** | **81.0%** (с harness mini-SWE-agent, temp=1.0, top_p=0.95, 256K контекст) "
           f"| [huggingface.co]({card}) — официальная страница модели Hugging Face / Qwen |")
    assert point_problems(row, texts, {}, "Есть ли у Qwen результаты на SWE-bench Multilingual?", TODAY) == []
    invented = f"- Qwen3.8-Flash-Next набрала 91.5% на SWE-bench Multilingual [huggingface.co]({card})."
    assert point_problems(invented, texts, {}, "Есть ли у Qwen результаты?", TODAY)[0]["missing"] == ["91.5"]


def test_an_extra_link_that_does_not_carry_the_point_is_stripped_not_the_point():
    # KZ run at 3f41a4e: a kept point carried an unrelated second article (24.kz flu).
    answer = (f"## Политика\n"
              f"- Король Филипп и королева Матильда прилетели в Астану, Токаев встретил их в аэропорту "
              f"[zakon]({ROYAL}), [zakon]({STORM}).")
    problems = point_problems(answer, TEXTS, DATES, "Новости Казахстана за неделю", TODAY)
    assert [(problem["line"], problem["missing"], problem["weak"]) for problem in problems] == [(1, [], [STORM])]
    cleaned, removed = remove_unverified_points(answer, problems, set())
    assert removed == 1 and STORM not in cleaned and ROYAL in cleaned
    assert "Король Филипп" in cleaned and "Убрано пунктов" not in cleaned  # a link went, no point did


def test_a_heading_left_empty_before_a_rule_goes_too():
    answer = (f"## Политика\n- Король прилетел в Астану [zakon]({ROYAL}).\n\n"
              f"## Прочее за неделю\n- Казахстан осудил атаки хуситов на объекты Саудовской Аравии [zakon]({STORM}).\n\n"
              f"---\nИсточники выше.")
    problems = point_problems(answer, TEXTS, DATES, "Новости Казахстана", TODAY)
    cleaned, removed = remove_unverified_points(answer, problems, set())
    assert removed == 1 and "## Прочее за неделю" not in cleaned and "хуситов" not in cleaned
    assert "## Политика" in cleaned and "---" in cleaned
    # KZ replay d5904cc4: a title over subsections stays; over emptied ones it goes.
    nested = (f"## Новости за неделю\n\n### Политика\n- Король прилетел в Астану [zakon]({ROYAL}).\n\n"
              f"## Прочее\n### Мир\n- Казахстан осудил атаки хуситов на объекты Саудовской Аравии [zakon]({STORM}).")
    cleaned, _ = remove_unverified_points(nested, point_problems(nested, TEXTS, DATES, "Новости", TODAY), set())
    assert cleaned.startswith("## Новости за неделю\n\n### Политика") and "## Прочее" not in cleaned
    assert "### Мир" not in cleaned


def test_a_point_on_another_read_page_is_recited_there():
    # KZ run d5904cc4: the king's visit was read as [6], the answer kept [2][4].
    from app.application.code_agent.web_points import reattribute_points
    answer = (f"- Король Филипп и королева Матильда прилетели в Астану, Токаев встретил их в аэропорту "
              f"[zakon]({STORM}), [regtv]({CASPIAN}).\n"
              f"- Казахстан осудил атаки хуситов на объекты Саудовской Аравии [zakon]({STORM}).")
    request = "Новости Казахстана за неделю"
    moved_text, moved = reattribute_points(answer, TEXTS, DATES, request, TODAY)
    assert moved == 1
    assert moved_text.split("\n")[0].endswith(f"аэропорту [zakon.kz]({ROYAL}).")
    assert [problem["line"] for problem in point_problems(moved_text, TEXTS, DATES, request, TODAY)] == [1]
    # An out-of-period page is never the new source.
    caspian = f"- На Каспии погибли 12 военнослужащих, возбуждено уголовное дело [zakon]({STORM})."
    assert reattribute_points(caspian, TEXTS, DATES, request, TODAY) == (caspian, 0)
    assert reattribute_points(caspian, TEXTS, DATES, "Что случилось на Каспии?", TODAY)[1] == 1


def test_a_point_moves_only_to_a_page_that_plainly_carries_it():
    # KZ run 027209f0: "резервы сократились на 5,4%" went to a flu article (its 5 and 4 matched).
    from app.application.code_agent.web_points import reattribute_points
    flu = "https://24.kz/ru/news/798040-pervye-sluchai-grippa"
    texts = {flu: "[2] [fetched: flu] Первые случаи гриппа выявили в двух регионах в начале октября; "
                  "заболеваемость ОРВИ за неделю снизилась на 10,2%, сократились обращения. 5 случаев, 4 региона."}
    answer = f"- Международные резервы в сентябре сократились на 5,4%, с начала года выросли на 1,5% [kz]({ROYAL})."
    assert reattribute_points(answer, {**TEXTS, **texts}, DATES, "Новости Казахстана", TODAY) == (answer, 0)
    assert point_problems(answer, {**TEXTS, **texts}, DATES, "Новости", TODAY)[0]["missing"][:2] == ["5.4", "1.5"]


def test_a_list_item_without_a_link_is_checked_against_every_read_page():
    # KZ run 027209f0: "[5]" named no read page, lost its marker and the point stayed unsourced.
    from app.application.code_agent.web_points import reattribute_points
    answer = ("**Политика**\n"
              "- За неделю полицейские пресекли 201 факт пьяного вождения в Астане и Шымкенте\n\n"
              "**ЧП**\n"
              "- Во время учений на Каспии погибли 12 военнослужащих, возбуждено уголовное дело.\n"
              "  - Король Бельгии Филипп прилетел в Астану\n"
              "```\n- 999 строк кода не проверяются\n```")
    problems = point_problems(answer, TEXTS, DATES, "Что случилось в Казахстане?", TODAY)
    assert [(problem["line"], problem.get("unsourced")) for problem in problems] == [(1, True)]
    linked, moved = reattribute_points(answer, TEXTS, DATES, "Что случилось в Казахстане?", TODAY)
    assert moved == 1 and f"уголовное дело [regtv.kz]({CASPIAN})." in linked
    assert "  - Король Бельгии Филипп прилетел в Астану\n" in linked  # a nested item gets no link
    cleaned, removed = remove_unverified_points(linked, point_problems(
        linked, TEXTS, DATES, "Что случилось в Казахстане?", TODAY), set())
    assert removed == 1 and "201" not in cleaned and "**Политика**" not in cleaned  # the bold title went too
    assert cleaned.startswith("**ЧП**") and "999 строк" in cleaned


def test_bare_addresses_become_links_the_checks_see():
    # NGINX runs 091ef13b / f30050e9: "— https://my.f5.com/…" named an unread page past every check.
    from app.application.code_agent.web_points import link_bare_urls
    text = ("1. Бюллетень — https://nginx.org/en/security_advisories.html (обновлено).\n"
            "2. NVD: https://nvd.nist.gov/vuln/detail/CVE-2026-42530, `curl https://x.org/a` и [ok](https://ok.org/b)\n"
            "```\nhttps://code.org/c\n```")
    assert link_bare_urls(text) == (
        "1. Бюллетень — [nginx.org](https://nginx.org/en/security_advisories.html) (обновлено).\n"
        "2. NVD: [nvd.nist.gov](https://nvd.nist.gov/vuln/detail/CVE-2026-42530), `curl https://x.org/a` "
        "и [ok](https://ok.org/b)\n```\nhttps://code.org/c\n```")
    twice = f"- [zakon.kz]({ROYAL}) https://www.zakon.kz/politika/6534612-korol-belgii-prileteli.html — визит"
    assert link_bare_urls(twice) == f"- [zakon.kz]({ROYAL}) — визит"  # the list marker stays
    answer = f"Проверено: данные с официальной страницы [zakon]({ROYAL}) и вторым источником [x]({STORM})."
    cleaned, _ = remove_unverified_points(answer, [], {STORM})
    assert cleaned.endswith("вторым источником.")  # no gap where the link was


def test_a_written_address_beats_a_wrong_number():
    # SWE run 16109bde: "[2] https://www.swebench.com/" — page 2 was a model card, the home page had no number.
    from app.application.code_agent.web_points import prefer_written_addresses
    pages = [(ROYAL, "Король"), (STORM, "Буря")]
    text = (f"- [2] https://www.swebench.com/ — официальный сайт\n- [1] {ROYAL} — визит\n"
            f"- [2] — {CASPIAN} — Каспий")
    assert prefer_written_addresses(text, pages) == (
        f"- https://www.swebench.com/ — официальный сайт\n- [1] {ROYAL} — визит\n- {CASPIAN} — Каспий")


def test_read_links_show_the_publication_date_and_a_false_verified_line_goes():
    from app.application.code_agent.web_points import date_read_links
    text = f"- Визит [zakon.kz]({ROYAL}), буря [Буря, 2026-10-11]({STORM}), прочее [x](https://x.kz/a)."
    assert date_read_links(text, DATES) == (
        f"- Визит [zakon.kz, 11.10.2026]({ROYAL}), буря [Буря, 2026-10-11]({STORM}), прочее [x](https://x.kz/a).")
    answer = (f"Проверено: визит и атаки хуситов подтверждены.\n\n## Политика\n"
              f"- Король Филипп прилетел в Астану, Токаев встретил его в аэропорту [zakon]({ROYAL}).\n"
              f"- Казахстан осудил атаки хуситов на объекты Саудовской Аравии [zakon]({STORM}).")
    cleaned, removed = remove_unverified_points(
        answer, point_problems(answer, TEXTS, DATES, "Новости Казахстана", TODAY), set())
    assert removed == 1 and "Проверено" not in cleaned and cleaned.startswith("## Политика")


def test_search_labels_become_numbers_or_unread_links():
    from app.application.code_agent.web_points import resolve_web_labels
    labels = {"S9": ROYAL, "S10": STORM}
    text = resolve_web_labels("- Визит короля [S9, S10].", labels, [(ROYAL, "Король")])
    assert text == f"- Визит короля [1], [S10]({STORM})."


def test_a_search_the_model_chose_for_a_knowledge_question_keeps_its_points():
    # Golden chat-list-compare (2026-10-12): "Сравни три фреймворка" — the model searched on
    # its own; a point from its own knowledge was removed and the answer marked degraded.
    from app.application.code_agent.web_points import web_requested
    assert not web_requested("Сравни три фреймворка: React, Vue, Svelte")
    assert web_requested("Новости Казахстана за неделю") and web_requested("https://github.com/a/b — что это?")
    assert web_requested("Найди в интернете результаты Qwen и ответь с источником")
    evidence = RunEvidence()
    evidence.record_tool_result(
        tool_name="web_fetch", arguments={"urls": ["S1"], "mode": "deep"}, execution_status="ok",
        output=evidence_output(ROYAL), text_result="", state_changed=False)
    answer = ("- Король Филипп и королева Матильда прилетели в Астану, Токаев встретил их в аэропорту [1].\n"
              "- Казахстан решительно осудил атаки хуситов на объекты Саудовской Аравии [1].\n"
              "- Хорошая практика — сравнивать экосистемы и порог входа фреймворков самостоятельно.")
    decision = AnswerAcceptance().evaluate(
        final_text=answer, raw_user_message="Расскажи про визит короля Бельгии в Астану",
        pending_redirected_jobs=(), active_capability_groups=set(), task_outcome=TaskOutcome(),
        run_evidence=evidence, code_input_epoch=0, quote_word_limit=None, step=4, run_id="chat-knowledge")
    assert decision.action == "accept" and decision.answer_status == "complete"
    lines = decision.text.split("\n")
    assert lines[0].endswith(f"[zakon.kz, 11.10.2026]({ROYAL}).")
    assert lines[1] == "- Казахстан решительно осудил атаки хуситов на объекты Саудовской Аравии."  # link went
    assert "Хорошая практика" in decision.text and "Убрано" not in decision.text


def test_a_site_name_in_brackets_is_not_a_link_and_a_carried_point_gets_the_real_one():
    # KZ golden 9abf2b1d: "- **Lenovo и QAIRU** … [informburo.kz]" stayed with no link and no date.
    from app.application.code_agent.web_points import drop_site_labels, reattribute_points
    answer = ("- Король Филипп прилетел в Астану, обсуждали инвестиции и транзит [zakon.kz]\n"
              "- `pip install x [extra.io]`")
    dropped = drop_site_labels(answer)
    assert dropped == ("- Король Филипп прилетел в Астану, обсуждали инвестиции и транзит\n"
                       "- `pip install x [extra.io]`")
    loose, moved = reattribute_points(dropped, TEXTS, DATES, "Новости Казахстана", TODAY, link_carried=True)
    assert moved == 1 and loose.split("\n")[0].endswith(f"транзит [zakon.kz]({ROYAL})")
    assert reattribute_points(dropped, TEXTS, DATES, "Новости Казахстана", TODAY) == (dropped, 0)  # not plain


PYPI = "https://pypi.org/pypi/pytest/json"
MIXED_REQUEST = "Добавь в README раздел «Требования» и проверь в интернете последнюю версию pytest"
MIXED_ANSWER = ("- README.md: добавлен раздел «Требования» с версиями Python и pytest\n"
                f"- Последняя версия pytest — 9.2.0 [PyPI]({PYPI})\n"
                f"- В README.md записана версия pytest 9.2.0 [PyPI]({PYPI})\n"
                f"- Король Филипп и королева Матильда прилетели в Астану, Токаев встретил их в аэропорту [zakon]({ROYAL})")


def test_a_line_about_a_file_the_run_changed_is_its_report_not_a_web_point():
    # Practice run 2026-11-11: the task was an edit plus a web lookup; the strict check removed the whole
    # account of the edit and the chat got one line about a read page.
    assert [problem["line"] for problem in point_problems(MIXED_ANSWER, TEXTS, DATES, MIXED_REQUEST, TODAY)] == [0]
    problems = point_problems(MIXED_ANSWER, TEXTS, DATES, MIXED_REQUEST, TODAY, own_files={"README.md"})
    assert problems == []
    cleaned, removed = remove_unverified_points(MIXED_ANSWER, problems, {PYPI}, own_files={"README.md"})
    lines = cleaned.split("\n")
    assert lines[0] == "- README.md: добавлен раздел «Требования» с версиями Python и pytest"
    assert lines[1] == "- В README.md записана версия pytest 9.2.0"      # the report stays, the unread link goes
    assert "Последняя версия pytest" not in cleaned and PYPI not in cleaned  # a web point with an unread link: as before
    assert lines[2].endswith(f"[zakon]({ROYAL})") and removed == 2
    # without the run's own files nothing changes: both lines about the edit go
    plain, _ = remove_unverified_points(MIXED_ANSWER, point_problems(MIXED_ANSWER, TEXTS, DATES, MIXED_REQUEST, TODAY), {PYPI})
    assert "README.md" not in plain and ROYAL in plain


def test_only_the_exact_name_of_a_changed_file_marks_a_line_as_the_runs_report():
    from app.application.code_agent.web_points import names_own_file
    own = {"README.md", "pricing.py"}
    assert names_own_file("- В `shop/pricing.py` добавлена функция", own)
    assert names_own_file("Обновила README.md.", own)
    assert not names_own_file("- MYREADME.md и README.md.bak не трогала", own)
    assert not names_own_file("- test_pricing.py проходит", own)
    assert not names_own_file("- Вышла версия 9.2.0", own)


def test_only_files_changed_with_the_file_tools_count_as_the_runs_own():
    evidence = RunEvidence()
    for tool, arguments, output in (
            ("edit_file", {"path": "README.md"}, {"ok": True, "touched_path": "C:/Work/Test Project/README.md"}),
            ("write_file", {"path": "shop\\pricing.py"}, {"ok": True}),
            ("write_file", {"path": "notes"}, {"ok": True}),                       # no extension: any line could name it
            ("run_bash", {"command": "pytest -q tests/test_orders.py"}, {"ok": True})):  # a command is not a file
        evidence.record_tool_result(tool_name=tool, arguments=arguments, execution_status="ok", output=output,
                                    text_result="", state_changed=True)
    evidence.record_tool_result(tool_name="edit_file", arguments={"path": "storage.py"}, execution_status="ok",
                                output={"ok": True}, text_result="", state_changed=False)   # nothing changed
    assert evidence.changed_file_names == {"README.md", "pricing.py"}


def test_the_report_of_an_edit_survives_the_strict_web_check_of_a_mixed_task():
    evidence = RunEvidence()
    evidence.record_tool_result(
        tool_name="web_fetch", arguments={"urls": ["S1"], "mode": "quick"}, execution_status="ok",
        output=evidence_output(ROYAL), text_result="", state_changed=False)
    evidence.record_tool_result(
        tool_name="edit_file", arguments={"path": "README.md"}, execution_status="ok",
        output={"ok": True, "touched_path": "README.md"}, text_result="", state_changed=True)
    answer = ("- README.md: добавлен раздел «Требования» с версиями Python и pytest\n"
              "- Тесты проекта проходят, 77 штук\n"
              "- Король Филипп и королева Матильда прилетели в Астану, Токаев встретил их в аэропорту [1]")
    decision = AnswerAcceptance().evaluate(
        final_text=answer, raw_user_message=MIXED_REQUEST,
        pending_redirected_jobs=(), active_capability_groups=set(), task_outcome=TaskOutcome(),
        run_evidence=evidence, code_input_epoch=0, quote_word_limit=None, step=6, run_id="mixed-task")
    assert decision.action == "accept"
    assert "- README.md: добавлен раздел «Требования»" in decision.text and ROYAL in decision.text
    assert "77 штук" not in decision.text      # a point no page and no changed file stands behind still goes


def test_a_page_read_again_keeps_the_text_the_model_saw_first():
    # Installed Elira, 2026-11-12 (weekly digest): five articles were read, three were reopened with `find`
    # to look for the date; the later short text replaced the first one and three true points were removed.
    evidence = RunEvidence()
    evidence.record_tool_result(
        tool_name="web_fetch", arguments={"urls": ["S1"], "mode": "deep"}, execution_status="ok",
        output=evidence_output(ROYAL), text_result="", state_changed=False)
    again = evidence_output(ROYAL)
    again["page_texts"] = {ROYAL: "[1] [fetched: royal] ERROR: find phrase not found in extracted text"}
    again["page_dates"] = {ROYAL: ""}
    evidence.record_tool_result(
        tool_name="web_fetch", arguments={"urls": ["S1"], "find": "11 октября 2026", "mode": "deep"},
        execution_status="ok", output=again, text_result="", state_changed=False)
    kept = evidence.web_page_texts[ROYAL]
    assert "Токаев встретил высоких гостей" in kept and "find phrase not found" in kept
    assert evidence.web_page_dates[ROYAL] == "2026-10-11"            # an empty date does not erase a known one
    evidence.record_tool_result(                                      # the same text again is not doubled
        tool_name="web_fetch", arguments={"urls": ["S1"], "mode": "deep"}, execution_status="ok",
        output=evidence_output(ROYAL), text_result="", state_changed=False)
    assert evidence.web_page_texts[ROYAL] == kept
    answer = "- Король Филипп и королева Матильда прилетели в Астану, Токаев встретил их в аэропорту [1]"
    decision = AnswerAcceptance().evaluate(
        final_text=answer, raw_user_message="Найди в интернете новости о визите короля Бельгии в Астану",
        pending_redirected_jobs=(), active_capability_groups=set(), task_outcome=TaskOutcome(),
        run_evidence=evidence, code_input_epoch=0, quote_word_limit=None, step=5, run_id="reread")
    assert decision.action == "accept" and "Король Филипп" in decision.text and decision.answer_status == "complete"


def test_web_state_of_a_run_is_hidden_from_the_projects_git(tmp_path):
    import shutil
    import subprocess
    from app.application.code_agent.tools import _web
    _web._keep_state_out_of_git(tmp_path)
    marker = tmp_path / ".web-research" / ".gitignore"
    assert marker.read_bytes() == b"*\n"
    if shutil.which("git"):
        subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, capture_output=True)
        (tmp_path / ".web-research" / "scope").mkdir()
        (tmp_path / ".web-research" / "scope" / "research.json").write_text("{}", encoding="utf-8")
        status = subprocess.run(["git", "-C", str(tmp_path), "status", "--porcelain", "--untracked-files=all"],
                                capture_output=True, check=True).stdout
        assert status == b""
    marker.write_bytes(b"*\n# kept\n")
    _web._keep_state_out_of_git(tmp_path)
    assert marker.read_bytes() == b"*\n# kept\n"      # an existing file is left as it is


def test_a_list_or_row_number_is_layout_not_a_fact_the_page_must_carry():
    # 2026-12-02, Python 3.13 «Improved Modules»: the model listed all 51 modules and 19 true
    # points were removed — «10. ctypes» was checked for the figure 10 on the page.
    page_url = "https://docs.python.org/3/whatsnew/3.13.html"
    texts = {page_url: "[1] [fetched: whatsnew] Improved Modules: ctypes, doctest, email. "
                       "NextIT (Алматы) — 296 146 тенге за поддержку."}
    listed = "\n".join(f"{number}. {name} [docs]({page_url})" for number, name in
                       ((10, "ctypes"), (13, "doctest"), (14, "email")))
    assert point_problems(listed, texts, {}, "перечисли модули", TODAY) == []

    rows = (f"| 12 | NextIT | 296 146 тенге [docs]({page_url}) |\n"
            f"| 13 | NextIT | 999 999 тенге [docs]({page_url}) |")
    problems = point_problems(rows, texts, {}, "сравни цены", TODAY)
    # The numbering column is not checked; a price the page does not carry still is.
    assert [problem["line"] for problem in problems] == [1]
    assert "999" in problems[0]["missing"]

    # A figure inside the item itself is a fact as before.
    figure = f"3. Модулей с изменениями — 2500 [docs]({page_url})"
    assert [problem["missing"] for problem in point_problems(figure, texts, {}, "сколько", TODAY)] == [["2500"]]
