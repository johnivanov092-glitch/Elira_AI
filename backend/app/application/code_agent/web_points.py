"""Each point of a web answer must come from the page it cites (John 2026-10-11).

A mechanical provenance check, not a judgement of quality: the significant
words and numbers of a point are looked up in the text the model was shown for
the cited page, and the page's publication date is compared with the period
the user asked for ("за неделю", "сегодня"). The answer is never rewritten;
a point that fails gets one correction request, then it is removed (John 2026-10-11).
"""
from __future__ import annotations

from collections.abc import Collection
from datetime import date, timedelta
import re
from typing import Any, NamedTuple

from app.application.code_agent.run_evidence import requires_external_source

_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)")
_WORD = re.compile(r"[A-Za-zА-Яа-яЁё]{5,}")
_DATE_NUMBER = re.compile(
    r"\b\d{1,2}(?:\s*[–-]\s*\d{1,2})?\s+(?:январ|феврал|март|апрел|ма[яй]|июн|июл|август|сентябр|октябр|ноябр|декабр)",
    re.IGNORECASE)
_YEAR = re.compile(r"^(?:19|20)\d\d$")
_STOP = {
    "который", "которая", "которое", "которые", "которых", "также", "после", "через", "будет", "более", "может",
    "этого", "этому", "между", "около", "своих", "своей", "время", "сегодня", "неделю", "недели", "новости",
    "событие", "события", "сводка", "главное", "кроме", "среди", "всего", "своим", "чтобы", "потому", "стало",
    "where", "which", "there", "their", "about", "after", "these", "those", "would", "could", "other", "being",
}


def _stem(word: str) -> str:
    return word.lower().replace("ё", "е")[:5]


def _period_days(request: str) -> int | None:
    text = str(request or "").lower()
    if re.search(r"сегодня|за сутки|\btoday\b", text):
        return 1
    if re.search(r"вчера|\byesterday\b", text):
        return 2
    if re.search(r"недел|\bweek\b|7 дней|семь дней", text):
        return 7
    if re.search(r"месяц|\bmonth\b|30 дней", text):
        return 31
    return None


_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_ITEM = re.compile(r"\s*(?:[-*+•]\s|\d{1,2}[.)]\s|\|)")
_TOP_ITEM = re.compile(r"(?:[-*+•]\s|\d{1,2}[.)]\s)")
_TABLE_RULE = re.compile(r"\s*\|?\s*:?-{3,}")
_FENCE = re.compile(r"\s*(?:```|~~~)")


_LATIN_NAME = re.compile(r"(?<![A-Za-z0-9_./-])(?:[A-Z][a-z]{2,}|[A-Z]{3,})(?![A-Za-z])")
_FIGURE = re.compile(r"(?<![A-Za-zА-Яа-яЁё])\d+(?:[.,]\d+)*")


def _numbers(text: str, figures_only: bool = False) -> list[str]:
    """Figures as written: "5,4" is one number (KZ run 027209f0 matched its 5 and 4 anywhere).

    ``figures_only``: digits glued to letters (Qwen3.8, H1N1) belong to a name, not a figure.
    """
    pattern = _FIGURE if figures_only else _NUMBER
    return [re.sub(r"\.0+$", "", number.replace(",", ".")) for number in pattern.findall(text)]


class _Support(NamedTuple):
    unsupported: bool  # the page does not carry the point
    missing: list[str]
    strict: bool  # the page plainly carries it: enough to cite that page instead
    evidence: bool  # the point has something to check (3+ words in the page's script, or a figure)


def _support(prose: str, page: str) -> _Support:
    """Whether the page carries the point, and what of it is missing there."""
    page_numbers: set[str] = set()
    for number in _numbers(page):
        page_numbers.update((number, number.split(".")[0]))
    # A Russian point about an English page (and vice versa) cannot share its
    # wording: only words in the page's script count; names and numbers decide.
    cyrillic = len(re.findall(r"[а-яё]", page))
    latin = len(re.findall(r"[a-z]", page))
    page_script = "cyrillic" if cyrillic >= latin else "latin"
    words: dict[str, str] = {}
    for word in _WORD.findall(prose):
        script = "cyrillic" if re.match(r"[А-Яа-яЁё]", word) else "latin"
        if word.lower() not in _STOP and script == page_script:
            words.setdefault(_stem(word), word)
    missing = [word for stem, word in words.items() if stem not in page]
    numbers = list(dict.fromkeys(number for number in _numbers(_DATE_NUMBER.sub(" ", prose), figures_only=True)
                                 if len(number) >= 2 and not _YEAR.match(number)))
    missing_numbers = [number for number in numbers if number not in page_numbers]
    # Latin names (Lenovo, QAIRU, Halyk) are written so on Russian pages too: they
    # count on any page (KZ golden 9abf2b1d: a Lenovo point went to a royal-visit article).
    names = list(dict.fromkeys(_LATIN_NAME.findall(prose)))
    missing_names = [name for name in names if name.lower() not in page]
    strong_words = len(words) >= 3 and len(missing) * 3 <= len(words)
    # The point's own figures: unsupported when none of them is on the page
    # (an auxiliary setting such as 256K may come from elsewhere on the page);
    # its names likewise, unless its wording plainly matches.
    unsupported = ((len(words) >= 3 and len(missing) * 2 > len(words))
                   or bool(numbers and len(missing_numbers) == len(numbers))
                   or bool(names and len(missing_names) == len(names) and not strong_words))
    strict = (not missing_numbers and not missing_names
              and (strong_words if len(words) >= 3 else len(numbers) + len(names) >= 2))
    return _Support(unsupported, [*missing_numbers, *missing_names, *missing][:5], strict,
                    len(words) >= 3 or bool(numbers) or bool(names))


# A list item's number («10.», «3)») and a table's numbering column («| 12 |») are the answer's
# own layout, not a figure the page must carry (Python 3.13 «Improved Modules», 2026-12-02: the
# model listed all 51 modules and 19 true points were removed for their item numbers).
_LIST_NUMBER = re.compile(r"^\s*\d{1,3}[.)]\s+")
_ROW_NUMBER = re.compile(r"^\s*\|\s*\d{1,3}\s*(?=\|)")


def _prose(line: str) -> str:
    line = _ROW_NUMBER.sub("", _LIST_NUMBER.sub("", line, count=1), count=1)
    return re.sub(r"[*_`#>|]", " ", _LINK.sub(" ", line))


def _outside_code(lines: list[str]) -> list[tuple[int, str]]:
    """(index, line) of the answer lines outside fenced code blocks."""
    result, in_code = [], False
    for index, line in enumerate(lines):
        if _FENCE.match(line):
            in_code = not in_code
        elif not in_code:
            result.append((index, line))
    return result


def names_own_file(line: str, own_files: Collection[str]) -> bool:
    """The line names a file this run itself wrote or edited: its report of the work, not a web point."""
    return any(re.search(r"(?<![\w.\-])" + re.escape(name) + r"(?![\w\-]|\.\w)", line) for name in own_files)


def point_problems(answer_text: str, page_texts: dict[str, str], page_dates: dict[str, str],
                   user_request: str, today: date | None = None, *,
                   researched: bool = False, own_files: Collection[str] = ()) -> list[dict[str, Any]]:
    """Points (answer lines) whose cited read page does not carry them or is out of period.

    A point carried by one of its pages keeps it; its other links that do not
    carry the point are listed as ``weak`` (removed from the answer, no retry).
    A list item or table row with no link at all is ``unsourced`` when no read
    page carries it (KZ run 027209f0: a made-up [5] vanished with its link);
    ``researched`` with nothing read, no page carries it (KZ run efb2e8ef: only
    home pages were opened and the answer cited [1]…[13]).

    ``own_files`` — names of the files the run changed with the file tools. A
    line that names one is the run's account of that change, backed by the tool
    call and not by a page (practice run 2026-11-11: «добавь раздел в README и
    проверь версию в интернете» lost the whole report of the edit).
    """
    texts = {url.rstrip("/"): text.lower().replace("ё", "е") for url, text in page_texts.items()}
    pages = list(texts.values()) or ([""] if researched else [])
    dates = {url.rstrip("/"): value for url, value in page_dates.items()}
    days = _period_days(user_request)
    start = (today or date.today()) - timedelta(days=days) if days else None
    problems: list[dict[str, Any]] = []
    for index, line in _outside_code(str(answer_text or "").split("\n")):
        cited = [match.group(2).rstrip("/") for match in _LINK.finditer(line)]
        shown = [url for url in dict.fromkeys(cited) if url in texts]
        prose = _prose(line)
        if own_files and names_own_file(line, own_files):
            continue
        if not cited and pages and _ITEM.match(line) and not _TABLE_RULE.match(line):
            checks = [_support(prose, text) for text in pages]
            if all(check.unsupported for check in checks):
                problems.append({"line": index, "excerpt": prose.strip()[:90], "old": [], "weak": [],
                                 "missing": min((check.missing for check in checks), key=len),
                                 "unsourced": True})
            continue
        if not shown:
            continue
        unsupported, missing, *_ = _support(prose, " ".join(texts[url] for url in shown))
        weak = [] if unsupported or len(shown) < 2 else [url for url in shown
                                                         if _support(prose, texts[url]).unsupported]
        old = []
        if start is not None:
            for url in cited:
                value = dates.get(url, "")
                try:
                    if value and date.fromisoformat(value) < start:
                        old.append(value)
                except ValueError:
                    continue
        if unsupported or old or weak:
            problems.append({"line": index, "excerpt": prose.strip()[:90],
                             "missing": missing if unsupported else [], "old": sorted(set(old)),
                             "weak": weak})
    return problems


def blocking_problems(problems: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Problems that remove a point (and earn the one correction); weak extra links do not."""
    return [problem for problem in problems if problem["missing"] or problem["old"]]


def _host(url: str) -> str:
    host = re.sub(r"^https?://", "", url).split("/", 1)[0].lower()
    return host[4:] if host.startswith("www.") else host


def reattribute_points(answer_text: str, page_texts: dict[str, str], page_dates: dict[str, str],
                       user_request: str, today: date | None = None, *,
                       link_carried: bool = False) -> tuple[str, int]:
    """A point cites the read page that plainly carries it.

    KZ run d5904cc4: the model read the article later and kept the old numbers;
    a point its cited page does not carry moves to the in-period read page that
    plainly carries it (``strict``), and a top-level list item with no link
    gets that page's link. Otherwise the line stays as it was (and the point
    check removes it later).
    """
    texts = {url.rstrip("/"): (url, text.lower().replace("ё", "е")) for url, text in page_texts.items()}
    if not texts:
        return answer_text, 0
    problems = {problem["line"]: problem
                for problem in blocking_problems(point_problems(answer_text, page_texts, page_dates,
                                                                user_request, today))}
    days = _period_days(user_request)
    start = (today or date.today()) - timedelta(days=days) if days else None

    def in_period(url: str) -> bool:
        try:
            return start is None or not page_dates.get(url) or date.fromisoformat(page_dates[url]) >= start
        except ValueError:
            return True

    def carrier(prose: str, cited: set[str], carried: bool = False) -> str:
        # ``carried``: a page that carries the point by the keep rule will do (a plain match first).
        best: tuple[int, int, str] | None = None
        for key, (url, text) in texts.items():
            if key in cited or not in_period(url):
                continue
            check = _support(prose, text)
            if check.strict or (carried and check.evidence and not check.unsupported):
                rank = (0 if check.strict else 1, len(check.missing), url)
                best = rank if best is None or rank[:2] < best[:2] else best
        return best[2] if best else ""
    lines = str(answer_text).split("\n")
    moved = 0
    for index, line in _outside_code(lines):
        links = list(_LINK.finditer(line))
        if index in problems and links:
            url = carrier(_prose(line), {match.group(2).rstrip("/") for match in links})
            read = [match for match in links if match.group(2).rstrip("/") in texts]
            if not url or not read:
                continue
            line = line.replace(read[0].group(0), f"[{_host(url)}]({url})", 1)
            for match in read[1:]:
                line = re.sub(r"(?:\s*,)?[ \t]*" + re.escape(match.group(0)), "", line, count=1)
        elif not links and index not in problems and _TOP_ITEM.match(line):
            url = carrier(_prose(line), set(), link_carried)
            if not url:
                continue
            body, end = re.match(r"(.*?)([.;]?)\s*$", line).groups()
            line = f"{body} [{_host(url)}]({url}){end}"
        else:
            continue
        lines[index] = line
        moved += 1
    return "\n".join(lines), moved


_NUMBER_THEN_ADDRESS = re.compile(r"\[(\d{1,3})\](\s*[—–:-]?\s*)(https?://[^\s<>()\[\]\"'`]+)")


def prefer_written_addresses(answer_text: str, numbered_pages: list[tuple[str, str]]) -> str:
    """"[2] https://a" where page 2 is another page: the written address decides, the number goes.

    SWE run 16109bde: the model counted an unnumbered home page as [2]; the
    number rendered to another page under the home page's description.
    """
    def keep(match: re.Match[str]) -> str:
        number = int(match.group(1))
        url = numbered_pages[number - 1][0] if 1 <= number <= len(numbered_pages) else ""
        if url and _link_key(url) == _link_key(match.group(3).rstrip(".,;:!?»")):
            return match.group(0)
        return match.group(3)
    return _NUMBER_THEN_ADDRESS.sub(keep, str(answer_text or ""))


_SITE_LABEL = re.compile(r"[ \t]*\[(?:www\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}\](?![(\[])", re.IGNORECASE)


def drop_site_labels(answer_text: str) -> str:
    """"[informburo.kz]" with no address names no page (KZ golden 9abf2b1d); it goes, outside code."""
    lines = str(answer_text or "").split("\n")
    for index, line in _outside_code(lines):
        parts = line.split("`")
        parts[::2] = [_SITE_LABEL.sub("", part) for part in parts[::2]]
        lines[index] = "`".join(parts)
    return "\n".join(lines)


_NUMBER_MARKS = re.compile(r"[ \t]*(?<![\w\]])(?:\[\d{1,3}(?:\s*[,;]\s*\d{1,3})*\])+(?![(\[:])")


def drop_citation_numbers(answer_text: str) -> str:
    """[n] markers when no page was read name nothing; they go (outside code)."""
    lines = str(answer_text or "").split("\n")
    for index, line in _outside_code(lines):
        parts = line.split("`")
        parts[::2] = [_NUMBER_MARKS.sub("", part) for part in parts[::2]]
        lines[index] = "`".join(parts)
    return "\n".join(lines)


_BARE_URL = re.compile(r"(?<![(\[<\w/=\"'])https?://[^\s<>()\[\]\"'`]+")


def link_bare_urls(answer_text: str) -> str:
    """A bare address in a web answer becomes a link, so the link checks see it.

    NGINX runs 091ef13b / f30050e9: source lists named unread pages as plain
    "— https://…", which no check read, and their words were taken for the point.
    """
    lines = str(answer_text or "").split("\n")
    for index, line in _outside_code(lines):
        parts = line.split("`")
        for at in range(0, len(parts), 2):  # outside inline code
            def link(match: re.Match[str]) -> str:
                url = match.group(0).rstrip(".,;:!?»")
                return f"[{_host(url)}]({url})" + match.group(0)[len(url):]
            parts[at] = _BARE_URL.sub(link, parts[at])
        line = "`".join(parts)
        # "[1] https://same" renders as two links to one page: a line keeps the first.
        seen: set[str] = set()
        repeats = []
        for match in _LINK.finditer(line):
            if _link_key(match.group(2)) in seen:
                repeats.append(match.span())
            seen.add(_link_key(match.group(2)))
        for start, end in reversed(repeats):
            line = line[:start].rstrip(" \t") + line[end:]
        lines[index] = line
    return "\n".join(lines)


def date_read_links(answer_text: str, page_dates: dict[str, str]) -> str:
    """Each link to a read page shows the page's publication date (the date of the event it reports)."""
    dates = {_link_key(url): value for url, value in page_dates.items()}

    def add(match: re.Match[str]) -> str:
        value = dates.get(_link_key(match.group(2)), "")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) or re.search(r"\d{4}-\d{2}-\d{2}|\d\.\d{2}\.\d{4}",
                                                                       match.group(1)):
            return match.group(0)
        year, month, day = value.split("-")
        return f"[{match.group(1)}, {day}.{month}.{year}]({match.group(2)})"
    return _LINK.sub(add, str(answer_text or ""))


def describe_point_problems(problems: list[dict[str, Any]], limit: int = 6) -> str:
    parts = []
    for problem in problems[:limit]:
        reasons = []
        if problem.get("unsourced"):
            reasons.append("без ссылки, и ни в одной прочитанной статье нет: " + ", ".join(problem["missing"]))
        elif problem["missing"]:
            reasons.append("на странице нет: " + ", ".join(problem["missing"]))
        if problem["old"]:
            reasons.append("статья от " + ", ".join(problem["old"]) + " — раньше запрошенного периода")
        parts.append(f"«{problem['excerpt']}…» — " + "; ".join(reasons))
    return "; ".join(parts)


_LABELS = re.compile(r"\[((?:[SL]\d{1,4})(?:\s*[,;]\s*[SL]\d{1,4})*)\]")


def resolve_web_labels(answer_text: str, labels: dict[str, str], numbered_pages: list[tuple[str, str]]) -> str:
    """[S9] / [L3] in an answer: the number of the read page, or a link to the unread one."""
    if not labels:
        return answer_text
    numbers = {url.rstrip("/"): number for number, (url, _) in enumerate(numbered_pages, 1) if url}

    def replace(match: re.Match[str]) -> str:
        parts = []
        for name in re.split(r"\s*[,;]\s*", match.group(1)):
            url = labels.get(name.upper())
            if url:
                number = numbers.get(url.rstrip("/"))
                parts.append(f"[{number}]" if number else f"[{name.upper()}]({url})")
        return ", ".join(parts) if parts else match.group(0)
    return _LABELS.sub(replace, answer_text)


def _link_key(url: str) -> str:
    return url.split("#", 1)[0].rstrip("/")


def _heading_level(line: str) -> int:
    """#…###### headings, and a line that is wholly bold (a heading in effect) as the lowest level."""
    match = re.match(r"\s*(#{1,6})\s", line)
    if match:
        return len(match.group(1))
    return 7 if re.fullmatch(r"\s*(\*\*|__)[^*_\n]+\1\s*:?\s*", line) else 0


def web_requested(user_request: str) -> bool:
    """The user asked for the web (sources, news, an address) — not only the model chose to search."""
    text = str(user_request or "")
    return requires_external_source(text) or bool(re.search(r"https?://|\bновост\w*|\bnews\b", text, re.IGNORECASE))


def remove_unverified_points(answer_text: str, problems: list[dict[str, Any]],
                             bad_urls: set[str], *, strict: bool = True,
                             own_files: Collection[str] = ()) -> tuple[str, int]:
    """John 2026-10-11: only verified points reach the chat.

    A line is dropped when its point is not on its cited page or is out of the
    asked period, or when every link it has is unread / a home page. In a kept
    line a bad link is removed. Sections left empty lose their heading. Returns
    the text and how many points and links were removed.

    ``strict=False`` — the user did not ask for the web, the model searched on
    its own (golden chat-list-compare, 2026-10-12): no point is removed; a link
    that does not carry its point or names an unread page goes, the point stays
    as the model's own knowledge.

    ``own_files`` — a line that names a file the run changed stays (it reports
    the run's own work); an unread link in it still loses its address.
    """
    bad = {_link_key(url) for url in bad_urls}
    blocking = {problem["line"] for problem in blocking_problems(problems)}
    drop = blocking if strict else set()
    weak = {problem["line"]: {_link_key(url) for url in problem.get("weak", ())} for problem in problems}
    lines = str(answer_text or "").split("\n")
    kept: list[str] = []
    removed = stripped = 0
    for index, line in enumerate(lines):
        links = [match for match in _LINK.finditer(line)]
        broken = [match for match in links
                  if _link_key(match.group(2)) in bad or _link_key(match.group(2)) in weak.get(index, ())
                  or (not strict and index in blocking)]
        own = bool(own_files) and names_own_file(line, own_files)
        if not own and (index in drop or (strict and links and len(broken) == len(links))):
            removed += 1
            continue
        for match in broken:
            line = re.sub(r"(?:\s*,)?[ \t]*" + re.escape(match.group(0)), "", line, count=1)
            stripped += 1
        kept.append(line)
    if not removed:
        return ("\n".join(kept), stripped) if stripped else (answer_text, 0)
    # Built from the end, so a heading sees what is left under it ("## A / ### B / ## C":
    # A goes only when B went too).
    result: list[str] = []
    following = ""
    for line in reversed(kept):
        if re.match(r"\s*\**(?:Проверено|Осталось)\**\s*:", line):
            continue  # the model's "verified … / nothing left" no longer holds; the closing line says what went
        level = _heading_level(line)
        if level and (not following or 0 < _heading_level(following) <= level
                      or re.fullmatch(r"\s*([-*_])\1{2,}\s*", following)):
            continue  # a heading with nothing left under it (same-level heading, a rule or the end)
        result.append(line)
        following = line if line.strip() else following
    verified = any(_LINK.search(line) or (_ITEM.match(line) and not _TABLE_RULE.match(line)) for line in result)
    if not verified:  # nothing left to structure: the headings go too
        result = [line for line in result if not _heading_level(line)]
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(reversed(result))).strip()
    # John 2026-10-13: the count of removed points goes to the log, not into the chat.
    if not verified:  # nothing confirmed is left: without this line the answer would say nothing
        text += (f"\n\n_Подтверждённых пунктов нет: все {removed} убраны — не подтверждены прочитанными статьями "
                 "или вне запрошенного периода._")
    return text, removed + stripped
