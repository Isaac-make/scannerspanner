"""Google News RSS: shared jittered pacing, 429 / 503 retry with backoff, in-run cache. No network."""
import threading

import pytest
import requests

from scanner.sources import news

RSS_OK = (b'<?xml version="1.0"?><rss><channel><item><title>Hero sold out</title><link>https://x</link>'
          b'<pubDate>Mon, 07 Dec 2026 09:00:00 GMT</pubDate><source url="https://wwd.com">WWD</source></item>'
          b'</channel></rss>')


class FakeResp:
    def __init__(self, code=200, content=RSS_OK):
        self.status_code, self.content = code, content

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Client Error: Too Many Requests", response=self)


@pytest.fixture
def env(monkeypatch):
    """Fake clock + sleep + http.get; records every request and every sleep."""
    news.clear_cache()
    monkeypatch.setattr(news, "_next_at", 0.0)
    t = {"now": 1000.0, "sleeps": [], "gets": [], "codes": []}

    def sleep(s):
        t["sleeps"].append(round(s, 3))
        t["now"] += s

    def get(url, params=None, headers=None, **kw):
        t["gets"].append((params or {}).get("q"))
        r = FakeResp(t["codes"].pop(0) if t["codes"] else 200)
        r.raise_for_status()
        return r
    monkeypatch.setattr(news.time, "monotonic", lambda: t["now"])
    monkeypatch.setattr(news.time, "sleep", sleep)
    monkeypatch.setattr(news.http, "get", get)
    monkeypatch.setattr(news.random, "uniform", lambda a, b: (a + b) / 2)
    yield t
    news.clear_cache()


def test_429_is_retried_with_backoff_and_returns_the_items(env, caplog):
    env["codes"] = [429, 429]                      # two 429s, then 200
    items = news.search('"Hero"', days=7)
    assert [i["title"] for i in items] == ["Hero sold out"] and len(env["gets"]) == 3
    backoffs = [s for s in env["sleeps"] if s >= 1]
    assert backoffs == [2.5, 5.0]                  # 2s then 4s, each + jitter (mid-point here)
    assert "Google News search failed" not in caplog.text


def test_503_is_retried_too_but_gives_up_after_two_retries(env, caplog):
    env["codes"] = [503, 429, 429]
    assert news.search('"Hero"') is None and len(env["gets"]) == 3      # 1 try + 2 retries, then DATA_MISSING
    assert "Google News search failed" in caplog.text


def test_other_http_errors_are_not_retried(env):
    env["codes"] = [404]
    assert news.search('"Hero"') is None and len(env["gets"]) == 1


def test_requests_are_spaced_by_a_shared_jittered_gap(env):
    for q in ("A", "B", "C"):
        news.search(f'"{q}"')
    gaps = [s for s in env["sleeps"] if s < 1]
    assert gaps == [0.55, 0.55]                    # 0.35-0.75s between starts; the first request never waits


def test_identical_query_in_one_run_is_answered_from_memory(env):
    a = news.search('"Hero"', days=7, geo="GB")
    b = news.search('"Hero"', days=7, geo="GB")
    c = news.search('"Hero"', days=7, geo="US")     # another edition: its own request
    assert len(env["gets"]) == 2 and a == b and a is not b and c is not None
    b[0]["title"] = "changed"                      # callers get copies, never the cached list
    assert news.search('"Hero"', days=7, geo="GB")[0]["title"] == "Hero sold out"


def test_failures_are_not_cached(env):
    env["codes"] = [404]
    assert news.search('"Hero"') is None
    assert news.search('"Hero"')[0]["title"] == "Hero sold out" and len(env["gets"]) == 2


def test_parallel_workers_share_one_pace(monkeypatch):
    """Real threads, real clock: 6 workers x 2 requests never start closer than MIN_GAP[0] apart."""
    import time
    news.clear_cache()
    monkeypatch.setattr(news, "_next_at", 0.0)
    monkeypatch.setattr(news, "MIN_GAP", (0.06, 0.07))
    starts, lock = [], threading.Lock()

    def get(url, params=None, headers=None, **kw):
        with lock:
            starts.append(time.monotonic())
        return FakeResp()
    monkeypatch.setattr(news.http, "get", get)
    ths = [threading.Thread(target=lambda i=i: [news.search(f'"{i}-{j}"') for j in range(2)]) for i in range(6)]
    [t.start() for t in ths]
    [t.join() for t in ths]
    starts.sort()
    assert len(starts) == 12 and min(b - a for a, b in zip(starts, starts[1:])) >= 0.045
    news.clear_cache()
