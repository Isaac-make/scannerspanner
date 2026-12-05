"""Push notifications. Silent unless there is something to say.

Configure one or both (GitHub repo secrets):
  NTFY_TOPIC    recommended default, zero signup: install the free ntfy app,
                subscribe to a long random topic name, save it as this secret
  NTFY_SERVER   optional, defaults to https://ntfy.sh
  WEBHOOK_URL   Discord or Slack incoming-webhook URL (format auto-detected)
"""
from __future__ import annotations

import logging

from . import http
from .config import env
from .models import Evaluation

log = logging.getLogger(__name__)


def _send(title: str, body: str, urgent: bool = False) -> int:
    sent = 0
    url = env("WEBHOOK_URL")
    if url:
        try:
            text = f"**{title}**\n{body}"
            payload = {"content": text[:1990]} if "discord" in url else {"text": text[:3900]}
            http.session().post(url, json=payload, timeout=20).raise_for_status()
            sent += 1
        except Exception as exc:
            log.error("webhook failed: %s", exc)
    topic = env("NTFY_TOPIC")
    if topic:
        server = env("NTFY_SERVER") or "https://ntfy.sh"
        try:
            http.session().post(f"{server.rstrip('/')}/{topic}", data=body.encode("utf-8"), timeout=20,
                                headers={"Title": title.encode("ascii", "ignore").decode(),
                                         "Priority": "urgent" if urgent else "high",
                                         "Tags": "rotating_light" if urgent else "chart_with_upwards_trend"}
                                ).raise_for_status()
            sent += 1
        except Exception as exc:
            log.error("ntfy failed: %s", exc)
    if not sent:
        log.warning("No notification channel configured (WEBHOOK_URL / NTFY_TOPIC).")
    return sent


def alert_signals(evals: list[Evaluation], repo_url: str | None = None) -> int:
    if not evals:
        return 0  # Zero-noise rule
    lines = []
    for ev in evals:
        m = ev.metrics
        lines.append(
            f"{ev.verdict}: {ev.candidate.ticker} ${m.get('price')} ({m.get('market_cap_fmt')})\n"
            f"  Product: {ev.candidate.product} | 30d search surge +{m.get('surge_pct')}%\n"
            f"  Scarcity: {m.get('scarcity_proof')}\n"
            f"  Next earnings: {m.get('next_earnings')} | Financial news mentions: {m.get('financial_news_mentions')}")
    if repo_url:
        lines.append(f"Log: {repo_url}/blob/HEAD/data/scan_log.md")
    return _send(f"Social arbitrage: {len(evals)} signal(s)", "\n\n".join(lines))


def alert_exits(events: list[dict], repo_url: str | None = None) -> int:
    if not events:
        return 0
    urgent = any(e["type"] == "SELL_SIGNAL" for e in events)
    body = "\n\n".join(f"{e['type']}: {e['ticker']} ({e['product']}) @ ${e.get('price')} "
                       f"[{e.get('gain_pct')}% vs entry]\n  {e['message']}" for e in events)
    if repo_url:
        body += f"\n\nPositions: {repo_url}/blob/HEAD/watchlist.json"
    title = "URGENT SELL_SIGNAL" if urgent else "Position alert"
    return _send(title, body, urgent=urgent)


def test_notification() -> int:
    """`python -m scanner notify-test`: prove the channels work before a real signal."""
    return _send("Scanner test notification",
                 "If you can read this, the daily scanner can reach you. Alerts only fire on "
                 "UNDENIABLE / CONTRARIAN_TURNAROUND signals and position exits.")
