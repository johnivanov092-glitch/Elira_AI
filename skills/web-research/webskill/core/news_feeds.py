"""News from aggregator and publisher feeds: dated items that need no search engine's time filter.

Owner's request 11.11.2026: «новости … за неделю» came back empty because no search engine reachable from
the server applies a period (measured: every time-aware engine is paid or blocked from that address).
A feed carries its own publication dates, so the period is applied here, on real dates.
"""
from __future__ import annotations

import html
import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Dict, Iterable
from urllib.parse import parse_qs, urlencode, urlparse
from xml.etree import ElementTree

from webskill.infrastructure.text import truncate_text
from .redaction import redact_text

ENGINE = "news-feed"
PERIODS = {"day": timedelta(days=1, hours=2), "week": timedelta(days=7), "month": timedelta(days=31),
           "year": timedelta(days=366)}
_BING_INTERVAL = {"day": "7", "week": "8", "month": "9"}
_MAX_FEED_BYTES = 3 * 1024 * 1024
_ATOM = "{http://www.w3.org/2005/Atom}"
_WORD = re.compile(r"[0-9a-zа-яёәғқңөұүһі]+")
# Words that say «this is a news request» or name the period, not the subject.
_STOP = frozenset((
    "новости новость новостей последние последних свежие свежих главные главных сегодня вчера неделю неделя недели "
    "месяц месяца года год день дня сутки события событий что как это или для при над под про the and for from "
    "with news latest today week month year this that what"
).split())
# Publisher feeds are not query-specific: an item is kept when it carries the query's own words. A publisher's
# `region` words count as present in each of its items (a Kazakh outlet need not repeat «Казахстан»).
DEFAULT_FEEDS: tuple[dict, ...] = (
    {"url": "https://tengrinews.kz/news.rss", "region": ["казахстан", "kazakhstan", "қазақстан"]},
    {"url": "https://www.inform.kz/rss/rus.xml", "region": ["казахстан", "kazakhstan", "қазақстан"]},
    {"url": "https://kapital.kz/feed", "region": ["казахстан", "kazakhstan", "қазақстан"]},
    {"url": "https://kz.kursiv.media/feed/", "region": ["казахстан", "kazakhstan", "қазақстан"]},
)


def configured_feeds() -> list[dict]:
    """Publisher feeds from the skill's config.json (`news_feeds`), else the built-in list."""
    try:
        config = json.loads(Path(__file__).resolve().parents[2].joinpath("config.json").read_text(encoding="utf-8"))
        feeds = config.get("news_feeds") if isinstance(config, dict) else None
        if isinstance(feeds, list):
            return [{"url": item["url"], "region": [str(word) for word in item.get("region", [])]}
                    for item in feeds if isinstance(item, dict) and str(item.get("url", "")).startswith("https://")]
    except (OSError, ValueError, TypeError):
        pass
    return [dict(item) for item in DEFAULT_FEEDS]


def _stem(word: str) -> str:
    return word if len(word) <= 4 else word[: max(4, len(word) - 2)]


def subject_terms(query: str) -> list[str]:
    """The query's own words, as stems, without the request and period words."""
    stems = [_stem(word) for word in _WORD.findall(query.lower()) if len(word) >= 3 and word not in _STOP]
    return list(dict.fromkeys(stems))


def _match(terms: list[str], text: str, region: Iterable[str] = ()) -> float:
    if not terms:
        return 1.0
    words = _WORD.findall(text.lower())
    region_stems = [_stem(word.lower()) for word in region]
    # A word the item itself carries counts in full; one only implied by the publisher's region counts less,
    # so a Kazakh outlet's world news stays below its items that name Kazakhstan.
    found = sum(1.0 if any(word.startswith(term) for word in words)
                else 0.7 if any(term.startswith(stem) or stem.startswith(term) for stem in region_stems) else 0.0
                for term in terms)
    return found / len(terms)


def _plain(text: str | None) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html.unescape(text or ""))).strip()


def parse_date(text: str | None) -> datetime | None:
    value = (text or "").strip()
    if not value:
        return None
    try:
        moment = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        try:
            moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def parse_feed(raw: bytes) -> list[dict]:
    """Items of an RSS or Atom document: title, link, date, description."""
    if len(raw) > _MAX_FEED_BYTES or b"<!ENTITY" in raw:
        raise ValueError("feed is too large or declares entities")
    root = ElementTree.fromstring(raw)
    items = []
    for node in root.iter("item"):
        items.append({"title": _plain(node.findtext("title")), "link": (node.findtext("link") or "").strip(),
                      "date": parse_date(node.findtext("pubDate") or node.findtext("{http://purl.org/dc/elements/1.1/}date")),
                      "description": _plain(node.findtext("description"))})
    for node in root.iter(_ATOM + "entry"):
        link = next((item.get("href", "") for item in node.findall(_ATOM + "link")
                     if item.get("rel", "alternate") == "alternate"), "")
        items.append({"title": _plain(node.findtext(_ATOM + "title")), "link": link.strip(),
                      "date": parse_date(node.findtext(_ATOM + "published") or node.findtext(_ATOM + "updated")),
                      "description": _plain(node.findtext(_ATOM + "summary"))})
    return items


def _sources(query: str, time_range: str | None) -> list[dict]:
    # Google News is left out on purpose: its feed gives only its own redirect addresses, which cannot be
    # opened as the article (checked 11.11.2026), and a source that cannot be read is not evidence here.
    bing = {"q": query, "format": "rss"}
    if time_range in _BING_INTERVAL:
        bing["qft"] = f'interval="{_BING_INTERVAL[time_range]}"'
    return [*({"kind": "publisher", **feed} for feed in configured_feeds()),
            {"kind": "bing", "url": "https://www.bing.com/news/search?" + urlencode(bing), "region": []}]


def _rows(source: dict, raw: bytes, terms: list[str], cutoff: datetime | None, now: datetime,
          time_range: str | None) -> list[tuple[float, float, dict]]:
    rows = []
    for item in parse_feed(raw):
        title, link, moment = item["title"], item["link"], item["date"]
        if source["kind"] == "bing":
            # Bing wraps the publisher's address; the address itself is what a reader can open.
            link = parse_qs(urlparse(link).query).get("url", [link])[0]
        if not title or not link.startswith("http"):
            continue
        if cutoff is not None and (moment is None or moment < cutoff):
            continue
        if moment is not None and moment > now + timedelta(days=1):
            continue
        body = item["description"]
        score = _match(terms, title + " " + item["description"], source.get("region", ()))
        if source["kind"] == "publisher" and score < 0.6:
            continue
        row: Dict[str, str] = {"title": title, "href": link, "body": truncate_text(body, 300), "engine": ENGINE,
                               "filter_categories": "news"}
        if moment is not None:
            row["date"] = moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        if time_range in PERIODS:
            row["filter_time_range"] = time_range  # applied here, on the item's own date
        rows.append((score, moment.timestamp() if moment else 0.0, row))
    return rows


def search_news_feeds(query: str, *, time_range: str | None = None, limit: int = 30,
                      now: datetime | None = None, fetch=None) -> tuple[list[Dict[str, str]], list[Dict[str, str]]]:
    """Dated news for the query from feeds. Returns (rows, failures); a failing feed never raises.

    With `time_range` only items published inside the period are returned, newest and most on-topic first.
    `fetch(url) -> bytes` is injectable for tests.
    """
    now = now or datetime.now(timezone.utc)
    cutoff = now - PERIODS[time_range] if time_range in PERIODS else None
    terms = subject_terms(query)
    if fetch is None:
        from webskill.core.web_engines import session
        from webskill.research import remaining_timeout

        def fetch(url: str) -> bytes:
            response = session().get(url, timeout=remaining_timeout(6))
            response.raise_for_status()
            return response.content

    sources = _sources(query, time_range)

    def load(source: dict):
        try:
            return _rows(source, fetch(source["url"]), terms, cutoff, now, time_range), None
        except Exception as exc:  # one feed must not take the search down
            return [], {"engine": "news feed " + (urlparse(source["url"]).netloc or "?"),
                        "error": redact_text(f"{type(exc).__name__}: {exc}")[:240]}

    with ThreadPoolExecutor(max_workers=len(sources)) as pool:
        loaded = list(pool.map(load, sources))
    failures = [failure for _, failure in loaded if failure]
    seen: set[str] = set()
    kept: list[tuple[float, float, dict]] = []
    # Publisher rows come first: on a shared headline the publisher's own address is kept.
    for rows, _ in loaded:
        for score, stamp, row in rows:
            key = "".join(_WORD.findall(row["title"].lower()))[:80]
            if key and key not in seen and row["href"] not in seen:
                seen.update((key, row["href"]))
                kept.append((score, stamp, row))
    kept.sort(key=lambda item: (-item[0], -item[1]))
    return [row for _, _, row in kept[:limit]], failures
