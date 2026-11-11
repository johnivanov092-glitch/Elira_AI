import sys
from pathlib import Path
import pytest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

@pytest.fixture(autouse=True)
def isolated_skill(tmp_path, monkeypatch):
    from webskill import context
    from webskill.infrastructure.web_corpus import store
    context.configure(tmp_path)
    monkeypatch.setattr(store, '_DB_PATH_OVERRIDE', str(tmp_path/'web.sqlite3'))
    # The suite's HTTP doubles speak SearXNG only. News feeds are a second network source with their own tests
    # (skills/web-research/tests/test_news_feeds.py); a test that wants them patches this name itself.
    from webskill.core import news_feeds
    monkeypatch.setattr(news_feeds, "search_news_feeds", lambda *args, **kwargs: ([], []))
    monkeypatch.setenv('LOCAL_EMBED_ENABLED', 'false')
    monkeypatch.setenv('LOCAL_RERANK_ENABLED', 'false')
