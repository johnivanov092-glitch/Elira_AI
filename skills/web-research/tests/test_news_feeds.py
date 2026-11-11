"""News feeds give dated items, and a period that no engine applies no longer empties the search."""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

SKILL_ROOT = Path(__file__).resolve().parents[1]
if str(SKILL_ROOT) not in sys.path:
    sys.path.insert(0, str(SKILL_ROOT))

from webskill.core import news_feeds, web_engines
from webskill.core.news_feeds import parse_date, parse_feed, search_news_feeds, subject_terms

NOW = datetime(2026, 11, 11, 12, 0, tzinfo=timezone.utc)


def rss(*items: str) -> bytes:
    return ("<?xml version='1.0' encoding='utf-8'?><rss version='2.0'><channel><title>t</title>"
            + "".join(items) + "</channel></rss>").encode("utf-8")


def item(title: str, link: str, date: str, description: str = "", source: str = "") -> str:
    return (f"<item><title>{title}</title><link>{link}</link><pubDate>{date}</pubDate>"
            f"<description>{description}</description>{source}</item>")


PUBLISHER = rss(
    item("Тенге укрепился к доллару", "https://outlet.kz/a1", "Tue, 10 Nov 2026 09:00:00 +0500", "Курс &lt;b&gt;тенге&lt;/b&gt; вырос"),
    item("В Алматы открыли новую станцию метро", "https://outlet.kz/a2", "Mon, 09 Nov 2026 09:00:00 +0500"),
    item("Казахстан и соседи договорились о воде", "https://outlet.kz/a3", "Sat, 07 Nov 2026 09:00:00 +0500"),
    item("Старый материал о тенге и долларе", "https://outlet.kz/old", "Thu, 01 Oct 2026 09:00:00 +0500"),
)
BING = rss(
    item("Курс тенге к доллару на неделе", "http://www.bing.com/news/apiclick.aspx?ref=FexRss&amp;url=https%3a%2f%2fwww.zakon.kz%2fn1&amp;c=1",
         "Sun, 08 Nov 2026 10:00:00 GMT", "Нацбанк сообщил курс"),
    item("Тенге укрепился к доллару", "http://www.bing.com/news/apiclick.aspx?url=https%3a%2f%2fmirror.kz%2fdup", "Tue, 10 Nov 2026 05:00:00 GMT"),
)


def fake_fetch(pages: dict[str, bytes]):
    def fetch(url: str) -> bytes:
        for marker, raw in pages.items():
            if marker in url:
                if isinstance(raw, Exception):
                    raise raw
                return raw
        raise AssertionError("unexpected feed " + url)
    return fetch


@pytest.fixture(autouse=True)
def one_publisher(monkeypatch):
    monkeypatch.setattr(news_feeds, "configured_feeds",
                        lambda: [{"url": "https://outlet.kz/rss", "region": ["казахстан", "kazakhstan"]}])


def test_subject_terms_drop_request_and_period_words():
    assert subject_terms("Новости Казахстана за неделю") == ["казахста"]
    assert subject_terms("последние новости") == []
    assert subject_terms("курс тенге к доллару") == ["курс", "тенг", "долла"]


def test_dates_in_both_common_formats_and_naive_values():
    assert parse_date("Tue, 10 Nov 2026 09:00:00 +0500") == datetime(2026, 11, 10, 4, 0, tzinfo=timezone.utc)
    assert parse_date("2026-11-10T09:00:00+06:00").utcoffset().total_seconds() == 6 * 3600
    assert parse_date("2026-11-10T09:00:00").tzinfo is timezone.utc
    assert parse_date("yesterday") is None and parse_date("") is None


def test_week_period_is_applied_on_real_dates_with_real_addresses_first():
    rows, failures = search_news_feeds("курс тенге к доллару", time_range="week", now=NOW,
                                       fetch=fake_fetch({"outlet.kz": PUBLISHER, "bing.com": BING}))
    assert failures == []
    urls = [row["href"] for row in rows]
    assert "https://outlet.kz/old" not in urls                      # outside the week
    assert "https://outlet.kz/a2" not in urls                       # another subject
    assert "https://www.zakon.kz/n1" in urls                        # Bing's wrapper is opened
    assert "https://mirror.kz/dup" not in urls                      # same headline as the publisher's own item
    assert urls[0] == "https://outlet.kz/a1"
    assert all(row["engine"] == "news-feed" and row["filter_time_range"] == "week" and row["filter_categories"] == "news"
               and row["date"].endswith("UTC") for row in rows)
    assert not any("news.google.com" in url for url in urls)        # only addresses a reader can open
    assert rows[0]["body"] == "Курс тенге вырос"                     # markup removed


def test_a_region_publisher_answers_a_request_that_only_names_the_region():
    rows, _ = search_news_feeds("новости Казахстана", time_range="week", now=NOW,
                                fetch=fake_fetch({"outlet.kz": PUBLISHER, "bing.com": rss()}))
    # The item that names the country comes first although it is the oldest; the rest are implied by the outlet.
    assert [row["href"] for row in rows] == ["https://outlet.kz/a3", "https://outlet.kz/a1", "https://outlet.kz/a2"]
    rows, _ = search_news_feeds("новости Казахстана", now=NOW,
                                fetch=fake_fetch({"outlet.kz": PUBLISHER, "bing.com": rss()}))
    assert len(rows) == 4 and "filter_time_range" not in rows[0]     # no period asked: nothing is cut or claimed


def test_one_failing_feed_is_reported_and_does_not_take_the_others_down():
    rows, failures = search_news_feeds("курс тенге", time_range="week", now=NOW, fetch=fake_fetch(
        {"outlet.kz": PUBLISHER, "bing.com": TimeoutError("slow")}))
    assert [row["href"] for row in rows] == ["https://outlet.kz/a1"]
    assert [failure["engine"] for failure in failures] == ["news feed www.bing.com"]
    rows, failures = search_news_feeds("курс тенге", time_range="week", now=NOW, fetch=fake_fetch(
        {"outlet.kz": b"<html>not a feed", "bing.com": BING}))
    assert [row["href"] for row in rows] == ["https://www.zakon.kz/n1", "https://mirror.kz/dup"] and len(failures) == 1


def test_a_feed_that_declares_entities_is_refused():
    with pytest.raises(ValueError):
        parse_feed(b"<?xml version='1.0'?><!DOCTYPE r [<!ENTITY a 'b'>]><rss><channel/></rss>")


def test_atom_entries_are_read():
    raw = (b"<feed xmlns='http://www.w3.org/2005/Atom'><entry><title>T</title><link href='https://a.example/x'/>"
           b"<updated>2026-11-10T00:00:00Z</updated><summary>S</summary></entry></feed>")
    assert parse_feed(raw)[0]["link"] == "https://a.example/x" and parse_feed(raw)[0]["date"].year == 2026


class Response:
    def __init__(self, payload):
        self.payload = payload
    def raise_for_status(self):
        return None
    def json(self):
        return self.payload


def searxng(by_request):
    calls = []

    class Client:
        def get(self, url, params=None, timeout=None):
            calls.append(dict(params or {}))
            return Response(by_request(dict(params or {})))
    return Client(), calls


def test_a_period_no_engine_applies_falls_back_to_one_search_without_it(monkeypatch):
    monkeypatch.setenv("SEARXNG_URL", "http://searx.test")
    client, calls = searxng(lambda params: {"results": [] if "time_range" in params else [
        {"url": "https://example.com/doc", "title": "OpenSSH server install", "content": "how to"}], "unresponsive_engines": []})
    with patch.object(web_engines, "session", return_value=client):
        rows = web_engines.search_searxng("OpenSSH server install", max_results=5, time_range="week")
    assert [row["href"] for row in rows] == ["https://example.com/doc"]
    assert "filter_time_range" not in rows[0]
    assert [("time_range" in call) for call in calls] == [True, False]
    assert any("not limited by date" in warning["error"] for warning in rows.engine_warnings)


def test_news_for_a_period_comes_from_feeds_without_a_general_search(monkeypatch):
    monkeypatch.setenv("SEARXNG_URL", "http://searx.test")
    client, calls = searxng(lambda params: {"results": [], "unresponsive_engines": [["bing news", "parsing error"]]})
    feed = [{"title": "Новости Казахстана: главное", "href": f"https://outlet.kz/{n}", "body": "", "engine": "news-feed",
             "date": "2026-11-10 04:00 UTC", "filter_time_range": "day", "filter_categories": "news"} for n in range(3)]
    with patch.object(web_engines, "session", return_value=client), \
         patch.object(news_feeds, "search_news_feeds", return_value=(feed, [])) as feeds:
        rows = web_engines.search_searxng("новости Казахстана", max_results=5, time_range="day", categories="news")
    assert feeds.call_args.kwargs["time_range"] == "day"
    assert {row["href"] for row in rows} == {row["href"] for row in feed}
    assert all(row["filter_time_range"] == "day" for row in rows)
    assert [call.get("categories") for call in calls] == ["news"]      # no second, general request
    assert rows.engine_warnings == [{"engine": "bing news", "error": "parsing error"}]


def test_when_feeds_and_news_engines_both_fail_the_reason_is_kept(monkeypatch):
    monkeypatch.setenv("SEARXNG_URL", "http://searx.test")
    client, _ = searxng(lambda params: {"results": [], "unresponsive_engines": []})
    with patch.object(web_engines, "session", return_value=client), \
         patch.object(news_feeds, "search_news_feeds",
                      return_value=([], [{"engine": "news feed www.bing.com", "error": "TimeoutError: slow"}])):
        with pytest.raises(web_engines.SearchUnavailable) as failure:
            web_engines.search_searxng("новости Казахстана", max_results=5, categories="news")
    assert failure.value.engine_warnings[0]["engine"] == "news feed www.bing.com"
