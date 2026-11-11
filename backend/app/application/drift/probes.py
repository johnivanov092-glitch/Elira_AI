"""Live-fact probes for the drift detector.

Ground truth comes from the running llama-server's ``/props`` over HTTP (LAN) —
it exposes ``model_path`` and ``n_ctx`` directly, which is exactly the set of
facts that stale docs got wrong (active model, context window). No ssh, no
credentials, no ``docker inspect``. A fact is ``None`` when the server is
unreachable/unparseable so the caller can tell "unknown" from "changed".
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any

import requests

from app.infrastructure.llm.openai_compatible import local_llm_config

logger = logging.getLogger(__name__)

_PROPS_TIMEOUT_S = 8.0

# Human labels for facts, used in alerts / status.
FACT_LABELS = {
    "active_model": "Active model file",
    "server_context_window": "Server context window (n_ctx)",
    "web_search_general": "Web search: general results",
    "web_search_news": "Web search: news results",
    "web_search_failing_engines": "Web search: engines that failed",
    "web_news_feed": "News feed",
}
# The facts that say whether the model server itself answered.
LLM_FACT_KEYS = ("active_model", "server_context_window")
_SEARCH_TIMEOUT_S = 10.0
_SEARCH_PROBE_QUERY = "Казахстан"
_NEWS_FEED_PROBE = "https://www.bing.com/news/search"


def _props_root(base_url: str) -> str:
    # base_url ends with /v1 (OpenAI-compat); /props lives at the server root.
    return base_url[:-3].rstrip("/") if base_url.endswith("/v1") else base_url.rstrip("/")


def fetch_server_props() -> dict[str, Any] | None:
    """Raw ``/props`` dict from the active llama-server, or None if unreachable.

    Deliberately uncached (unlike ``openai_compatible.server_context_window``):
    drift detection must see a change the moment it happens. We do NOT gate on
    ``cfg.enabled`` — that flag means "does the app route inference here", not
    "is the server alive"; the drift detector probes the physical server either
    way. The fetch fails gracefully to None on any error.
    """
    cfg = local_llm_config()
    base_url = (getattr(cfg, "base_url", "") or "").strip()
    if not base_url:
        return None
    timeout = getattr(cfg, "timeout_seconds", _PROPS_TIMEOUT_S) or _PROPS_TIMEOUT_S
    try:
        root = _props_root(base_url)
        resp = requests.get(f"{root}/props", timeout=min(_PROPS_TIMEOUT_S, timeout))
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, dict) else None
    except Exception as exc:  # unreachable / bad JSON / timeout — treat as unknown
        logger.info("drift: /props probe failed: %s", exc)
        return None


def _searxng_base() -> str:
    """The address the web skill itself uses: SEARXNG_URL, else the skill's config.json."""
    base = os.environ.get("SEARXNG_URL", "").strip()
    if not base:
        try:
            from app.core.skill_modules import skill_root

            config = json.loads((skill_root("web-research") / "config.json").read_text(encoding="utf-8"))
            base = str(config.get("searxng_url") or "").strip() if isinstance(config, dict) else ""
        except Exception:
            base = ""
    return base.rstrip("/")


def probe_search_facts() -> dict[str, str | None]:
    """Is the web search still giving results? (owner's request 11.11.2026)

    Found that day: search with a period had been empty for a while and nobody was told. One fixed query
    is asked daily without a period in the general and the news category, plus the news feed; a change
    (results -> none, a new failing engine) surfaces as a drift. Unreachable stays unknown, as for the
    model server: a server that is briefly down is not a change of fact.
    """
    facts: dict[str, str | None] = {"web_search_general": None, "web_search_news": None,
                                    "web_search_failing_engines": None, "web_news_feed": None}
    base = _searxng_base()
    if base:
        failing: set[str] = set()
        answered = False
        for key, extra in (("web_search_general", {}), ("web_search_news", {"categories": "news"})):
            try:
                resp = requests.get(f"{base}/search", timeout=_SEARCH_TIMEOUT_S,
                                    params={"q": _SEARCH_PROBE_QUERY, "format": "json", "language": "ru", **extra})
                resp.raise_for_status()
                data = resp.json()
            except Exception as exc:
                logger.info("drift: search probe %s failed: %s", key, exc)
                continue
            if not isinstance(data, dict):
                continue
            answered = True
            facts[key] = "ok" if data.get("results") else "empty"
            failing.update(str(row[0]) for row in data.get("unresponsive_engines") or []
                           if isinstance(row, (list, tuple)) and row)
        if answered:
            facts["web_search_failing_engines"] = ", ".join(sorted(failing)) or "none"
    try:
        resp = requests.get(_NEWS_FEED_PROBE, params={"q": _SEARCH_PROBE_QUERY, "format": "rss"},
                            timeout=_SEARCH_TIMEOUT_S, headers={"User-Agent": "Mozilla/5.0"})
        resp.raise_for_status()
        facts["web_news_feed"] = "ok" if b"<item" in resp.content else "empty"
    except Exception as exc:
        logger.info("drift: news feed probe failed: %s", exc)
    return facts


def probe_live_facts() -> dict[str, str | None]:
    """Ground-truth values for the registered live facts. Missing → None."""
    return {**_probe_model_facts(), **probe_search_facts()}


def _probe_model_facts() -> dict[str, str | None]:
    facts: dict[str, str | None] = {"active_model": None, "server_context_window": None}
    data = fetch_server_props()
    if not data:
        return facts

    model_path = data.get("model_path")
    if isinstance(model_path, str) and model_path.strip():
        facts["active_model"] = model_path.strip()

    gen = data.get("default_generation_settings")
    n_ctx = gen.get("n_ctx") if isinstance(gen, dict) else None
    if n_ctx is None:
        n_ctx = data.get("n_ctx")
    if isinstance(n_ctx, int) and n_ctx > 0:
        facts["server_context_window"] = str(n_ctx)

    return facts
