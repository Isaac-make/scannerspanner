"""Push notifications. Silent unless there is something to say.

Configure one or both (GitHub repo secrets):
  NTFY_TOPIC    recommended default, zero signup: install the free ntfy app,
                subscribe to a long random topic name, save it as this secret
  NTFY_SERVER   optional, defaults to https://ntfy.sh
  WEBHOOK_URL   Discord or Slack incoming-webhook URL (format auto-detected)

Two-tier routing (push_signal): a scanner signal pings the phone the moment it fires ONLY when it is
high-conviction:
  CONFLUENCE        2+ independent engines on one ticker within 45 days
  INSIDER_CLUSTER   2+ insiders buying >= $100k
  PEAD_BREAKOUT     the PEAD breakout (and the intraday EARNINGS 8-K jump the PEAD watcher pushes:
                    it has no ledger, so holding it would lose it)
  UK_RNS_UPGRADE    "ahead of expectations" trading update
  UK_PDMR_BUY       director / PDMR open-market buy >= £100k
  INDEX_INCLUSION   the company is being added to a passively tracked index
  or any signal whose engine holds PROVEN EDGE on the Scoreboard Verdict (scorecard.verdicts).
Everything else (WIDENET_*, COMMERCE, OPTIONS_SWEEP, MATERIAL_8K, UK_RNS_COMMERCIAL, smaller PDMR
buys, INSIDER_SINGLE_LARGE) is HELD: its dedupe stamp and ledger row land exactly as before (alerted
= False: no phone push), the dashboard shows it, and the 22:45 UTC digest lists the top 5.
"""
from __future__ import annotations

import logging

from . import http
from .config import env
from .models import Evaluation

log = logging.getLogger(__name__)


def redact(text: str, *secrets: str | None) -> str:
    """Pure: `text` with every secret value (ntfy topic, webhook URL) replaced, for logging. A
    requests error message carries the full URL, and the topic name is the only credential ntfy has."""
    out = str(text)
    for s in secrets:
        if s:
            out = out.replace(s, "<redacted>")
    return out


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
            log.error("webhook failed: %s", redact(exc, url, env("NTFY_TOPIC")))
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
            log.error("ntfy failed: %s", redact(exc, topic, url))
    if not sent:
        log.warning("No notification channel configured (WEBHOOK_URL / NTFY_TOPIC).")
    return sent


# ---------------------------------------------------------------- two-tier routing

PRIORITY_TYPES = {"CONFLUENCE", "INSIDER_CLUSTER", "PEAD_BREAKOUT", "EARNINGS_8K", "UK_RNS_UPGRADE", "UK_PDMR_BUY",
                  "INDEX_INCLUSION"}
PRIORITY_PDMR_GBP = 100_000.0
# signal type -> Scoreboard Verdict engine (scorecard.LEDGERS names, OPTIONS as OPTIONS_SWEEP)
_ENGINE = {"INSIDER_CLUSTER": "INSIDER", "INSIDER_SINGLE_LARGE": "INSIDER", "PEAD_BREAKOUT": "PEAD",
           "EARNINGS_8K": "PEAD", "UK_RNS": "UK_RNS", "UK_RNS_UPGRADE": "UK_RNS", "UK_PDMR_BUY": "UK_RNS",
           "UK_RNS_COMMERCIAL": "UK_RNS", "OPTIONS_SWEEP": "OPTIONS_SWEEP", "MATERIAL_8K": "MATERIAL_8K",
           "COMMERCE": "COMMERCE", "CONFLUENCE": "CONFLUENCE"}


def engine_of(sig_type: str) -> str:
    """Pure: the Scoreboard Verdict engine a signal type is scored under."""
    t = str(sig_type or "")
    return "WIDENET" if t.startswith("WIDENET") else _ENGINE.get(t, t)


def proven_engines(data_dir=None) -> set[str]:
    """Engines holding PROVEN EDGE right now, from the committed ledgers (no network). Never raises:
    an unreadable scoreboard routes by signal type alone."""
    try:
        from . import scorecard
        return {v["engine"] for v in scorecard.verdicts(data_dir) if v["verdict"] == scorecard.PROVEN}
    except Exception as exc:
        log.warning("[WARN] scoreboard verdicts unavailable for routing: %s", type(exc).__name__)
        return set()


def route(s: dict, proven: set[str] | None = None) -> tuple[bool, str]:
    """Pure (given `proven`): (push now?, why) for one signal dict (needs "type"; PDMR also "value_gbp")."""
    t = str(s.get("type") or "")
    proven = proven_engines() if proven is None else proven
    if engine_of(t) in proven:
        return True, f"{engine_of(t)} holds PROVEN EDGE"
    if t == "UK_PDMR_BUY":
        try:
            v = float(s.get("value_gbp") or 0)
        except (TypeError, ValueError):
            v = 0.0
        if v >= PRIORITY_PDMR_GBP:
            return True, f"PDMR buy £{v:,.0f} >= £{PRIORITY_PDMR_GBP:,.0f}"
        return False, f"PDMR buy £{v:,.0f} < £{PRIORITY_PDMR_GBP:,.0f}"
    if t in PRIORITY_TYPES:
        return True, f"{t} is high-conviction"
    return False, f"{t or 'signal'} is logged for the 22:45 UTC digest"


def push_signal(send, s: dict, title: str, body: str, proven: set[str] | None = None) -> int:
    """Send `title`/`body` via `send` only if route() says so; a held signal returns 0 (no push, so
    its ledger row records alerted = False) and is listed by the 22:45 UTC digest instead."""
    ok, why = route(s, proven)
    if not ok:
        log.info("held for the 22:45 UTC digest (%s): %s", why, title)
        return 0
    return send(title, body)


def dry_run_line(s: dict, title: str, proven: set[str] | None = None, tag: str = "") -> str:
    """The dry-run print of a signal: what WOULD happen to it under route()."""
    ok, why = route(s, proven)
    return f"[dry-run] would push{tag}: {title}" if ok else f"[dry-run] would hold for the 22:45 UTC digest ({why}): {title}"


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


def alert_markers(hits: list[dict], repo_url: str | None = None) -> int:
    """Push only high-confidence marker hits that have price data (see markers.to_alert)."""
    from .markers import to_alert
    send = to_alert(hits)
    if not send:
        return 0  # Zero-noise rule
    if not route({"type": "COMMERCE"})[0]:
        log.info("held for the 22:45 UTC digest: %d marker hit(s) (COMMERCE is not PROVEN EDGE)", len(send))
        return 0
    lines = []
    for h in send:
        lines.append(f"{h['ticker']}: \"{h['phrase']}\" ({h['confidence']} match to {h.get('alias')})\n"
                     f"  {h['posts']} posts in {len(h.get('communities') or [])} communities, markers: "
                     f"{', '.join(h.get('markers') or [])}\n  Price {h.get('entry_price')}, 30d move "
                     f"{h.get('move_30d_pct')}%. Logged to the paper ledger.")
    if repo_url:
        lines.append(f"Ledger: {repo_url}/blob/HEAD/data/paper_ledger.csv")
    from .timing import COMMERCE, PREFIX
    return _send(f"{PREFIX[COMMERCE]} Buying-intent markers: {len(send)} hit(s)", "\n\n".join(lines))


def alert_commerce(watch: list[dict], repo_url: str | None = None) -> int:
    """One push per new WATCH (state.json dedupes: an active WATCH is never pushed twice), only
    while COMMERCE holds PROVEN EDGE; otherwise held for the 22:45 UTC digest (route())."""
    from .commerce.run import alert_text
    sent = 0
    proven = proven_engines() if watch else set()
    for r in watch:
        title, body = alert_text(r)
        if repo_url:
            body += f"\nLedger: {repo_url}/blob/HEAD/data/paper_ledger.csv"
        sent += push_signal(_send, {"type": "COMMERCE"}, title, body, proven)
    return sent


def alert_fatal(reason: str, detail: str = "", repo_url: str | None = None) -> int:
    """Run-level failure. Callers wrap this in try/except so a failed push never hides the
    original error or its exit code."""
    body = reason + (f"\n\n{detail[-1500:]}" if detail else "")
    if repo_url:
        body += f"\n\nActions: {repo_url}/actions"
    return _send("Scanner FAILED", body, urgent=True)


def alert_exits(events: list[dict], repo_url: str | None = None) -> int:
    from .monitor import URGENT
    if not events:
        return 0
    urgent = any(e["type"] in URGENT for e in events)
    body = "\n\n".join(f"{e['type']}: {e['ticker']} ({e['product']}) @ ${e.get('price')} "
                       f"[{e.get('gain_pct')}% vs entry]\n  {e['message']}" for e in events)
    if repo_url:
        body += f"\n\nPositions: {repo_url}/blob/HEAD/watchlist.json"
    kinds = sorted({e["type"] for e in events if e["type"] in URGENT})
    title = f"URGENT {' / '.join(kinds)}" if urgent else "Position alert"
    return _send(title, body, urgent=urgent)


def test_notification() -> int:
    """`python -m scanner notify-test`: prove the channels work before a real signal."""
    return _send("Scanner test notification",
                 "If you can read this, the daily scanner can reach you. Alerts only fire on "
                 "high-confidence buying-intent marker hits and position exits.")
