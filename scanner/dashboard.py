"""Commerce-ladder results -> dashboard cards (pure; no I/O).

Every ticker in the latest run becomes one card with five gate bars, in ladder order:

  1. Layer A · Shopify / DTC        storefront stockout held 2+ runs at a firm price
  2. Layer B · Search                free: autocomplete + Google News RSS + Bluesky/YouTube, >= 2 agree
                                    (SerpApi Trends is shown here as enrichment on WATCH finalists)
  3. Layer C · Social / recall       unique buyers vs recall / delay / discontinued chatter
  4. Wall Street lag & revenue scale muted 30-day price/volume, thin news, revenue band + source tag
  5. Earnings countdown              next report and the T-48h exit (rolled back off weekends)

Gate status -> bar colour on the page: PASS green, FAIL red; WATCH, DATA_MISSING,
INVENTORY_UNAVAILABLE and SKIPPED (legacy runs: pre-screen hit waiting for a Trends credit) amber;
NOT_RUN grey (the ladder never got that far, or the layer doesn't apply).
"""
from __future__ import annotations

import math
from datetime import date, timedelta
from typing import Any, Optional

GATES = ("Layer A · Shopify / DTC", "Layer B · Search", "Layer C · Social / recall",
         "Wall Street lag & revenue scale", "Earnings countdown")
AMBER = ("WATCH", "DATA_MISSING", "INVENTORY_UNAVAILABLE", "SKIPPED")
GATE_STATUSES = ("PASS", "FAIL", *AMBER, "NOT_RUN")
# Card verdicts, most actionable first (the page sorts by this order).
VERDICTS = ("WATCH", "RETRY", "INVENTORY_UNAVAILABLE", "DATA_MISSING", "REJECTED", "NO_SIGNAL", "NOT_CHECKED")


def clean(x: Any) -> Any:
    """NaN / inf (yfinance loves them) are not valid JSON: turn them into null, recursively."""
    if isinstance(x, float):
        return None if math.isnan(x) or math.isinf(x) else x
    if isinstance(x, dict):
        return {str(k): clean(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [clean(v) for v in x]
    return x


def _g(i: int, status: str, summary: str) -> dict:
    return {"name": GATES[i], "status": status, "summary": summary}


def _money_m(v: Optional[float], sym: str = "$") -> str:
    return f"{sym}{v / 1e6:,.0f}M" if v else "—"


def gate_a(r: dict) -> dict:
    a = r.get("layer_a")
    if r.get("channel") != "SHOPIFY":
        return _g(0, "NOT_RUN", "Wholesale only: no storefront to poll, straight to search.")
    if not a:
        return _g(0, "NOT_RUN", "Not checked on this run.")
    if a.get("status") == "OK" and r.get("discovery") == "DTC_STOCKOUT":
        return _g(0, "PASS", f"Stockout: {r.get('detail')}")
    if a.get("status") == "OK":
        return _g(0, "FAIL", f"{a.get('products') or 0} products read; nothing sold out for 2+ runs at a firm price.")
    return _g(0, "INVENTORY_UNAVAILABLE", f"Store unreadable ({a.get('reason') or 'unknown'}); routed to Layer B.")


def _trends_note(r: dict) -> str:
    t = r.get("trends")
    if not t:
        return ""
    if t.get("status") in ("SIGNAL", "WEAK"):
        return f" · Trends enrichment {t['status']} ×{t.get('ratio')}"
    return f" · Trends enrichment {t.get('status')} ({t.get('reason')})"


def gate_b_free(r: dict, b: dict) -> dict:
    """Layer B on the free multi-source design (records that carry `sources`)."""
    term, geo, srcs, hits = b.get("term"), b.get("geo"), b.get("sources") or {}, b.get("hits") or []
    pre, nw = b.get("prescreen") or {}, b.get("news") or {}
    parts = [f"autocomplete {srcs.get('autocomplete')}" + (f" ({'; '.join(pre.get('matched', [])[:1])})" if pre.get("matched") else ""),
             f"news {srcs.get('news')} ({nw.get('outlets', 0)} outlets)", f"social {srcs.get('social')}"]
    text = f"'{term}' {geo}: " + " · ".join(parts) + _trends_note(r)
    st = b.get("status")
    if st == "SIGNAL":
        real = [h for h in hits if h in srcs] if srcs else hits
        boost = " Consumer / trade buzz with a quiet Wall Street counts twice." if b.get("press_boost") else ""
        return _g(1, "PASS", f"{len(real)}/3 free sources agree.{boost} {text}")
    if st == "NEGATIVE":
        return _g(1, "FAIL", f"Recall / delay chatter. {text}")
    if st == "DATA_MISSING":
        return _g(1, "DATA_MISSING", f"No free source answered. {text}")
    return _g(1, "FAIL", f"{len(hits)}/3 free sources (needs {b.get('min_sources', 2)}). {text}")


def gate_b(r: dict, surge_ratio: float = 2.0) -> dict:
    b = r.get("layer_b")
    if not b:
        why = "Not needed: found by Layer A." if r.get("discovery") == "DTC_STOCKOUT" else "Not reached on this run."
        return _g(1, "NOT_RUN", why + _trends_note(r))
    if "sources" in b:
        return gate_b_free(r, b)
    term, geo = b.get("term"), b.get("geo")
    pre = b.get("prescreen") or {}
    matched = "; ".join((pre.get("matched") or [])[:2])
    tr = b.get("trends") or {}
    st = b.get("status")
    if st == "SIGNAL":
        return _g(1, "PASS", f"'{term}' {geo} 7-day Trends ×{tr.get('ratio')}; autocomplete: {matched}")
    if st == "WEAK" and tr:
        return _g(1, "FAIL", f"Autocomplete hit ({matched}), but 7-day Trends ×{tr.get('ratio')} in {geo} "
                             f"(needs ×{surge_ratio}).")
    if st == "WEAK":
        return _g(1, "FAIL", f"Autocomplete ({geo}): no restock / sold-out / where-to-buy suggestion for '{term}'.")
    if st == "NOT_SPENT":
        return _g(1, "NOT_RUN", f"Autocomplete hit ({matched}); Trends credit not spent: {b.get('reason')}.")
    if st == "SKIPPED":
        return _g(1, "SKIPPED", f"Autocomplete hit ({matched}); paid Trends check waiting: {b.get('reason')}.")
    return _g(1, "DATA_MISSING", f"Search unreadable: {b.get('reason') or 'no answer'}.")


def gate_c(r: dict) -> dict:
    c = r.get("layer_c")
    if not c:
        return _g(2, "NOT_RUN", "Runs with Layer B for every wholesale / blocked-DTC name, and for Layer A finalists.")
    pos, neg = c.get("positive_authors", 0), c.get("negative_authors", 0)
    st = c.get("status")
    if st == "CONFIRMED":
        return _g(2, "PASS", f"{pos} independent buyers / restock posts, {neg} negative.")
    if st == "NEGATIVE":
        return _g(2, "FAIL", f"Recall / shipping-delay / discontinued chatter ({neg} of {pos + neg} authors).")
    if st == "UNCONFIRMED":
        return _g(2, "WATCH", f"Only {pos} independent buyers so far: watched, not pushed.")
    return _g(2, "DATA_MISSING", "Bluesky / Reddit / YouTube unreadable (no credentials, blocked or no answer).")


def gate_lag_revenue(r: dict) -> dict:
    lg, rv = r.get("lag") or r.get("lag_precheck"), r.get("revenue") or {}
    if not lg:
        return _g(3, "NOT_RUN", "Runs only for names a layer discovered.")
    pv = lg.get("price_volume") or {}
    nw = lg.get("news") or {}
    parts = []
    if pv.get("move_30d_pct") is not None:
        parts.append(f"30d move {pv['move_30d_pct']:+.1f}%, volume ×{pv.get('volume_ratio')}")
    if nw.get("stories") is not None:
        parts.append(f"{nw['stories']} mainstream stories")
    if rv:
        val = _money_m(rv.get("value_usd")) if rv.get("value_usd") else "revenue unknown"
        parts.append(f"{val} TTM → {rv.get('band')} ({rv.get('source')})")
    text = "; ".join(parts) or "—"
    if lg.get("status") == "FAIL":
        return _g(3, "FAIL", f"Wall Street already moving: {lg.get('reason')}.")
    if rv.get("band") == "TOO_LARGE":
        return _g(3, "FAIL", f"Too big for one product to move: {text}.")
    if lg.get("status") == "DATA_MISSING" or rv.get("source") == "DATA_MISSING" or not rv:
        return _g(3, "DATA_MISSING", text)
    return _g(3, "PASS", text)


def gate_earnings(r: dict) -> dict:
    e = r.get("earnings")
    if not e:
        return _g(4, "NOT_RUN", "Checked only for finalists.")
    if e.get("status") == "OK":
        roll = " (rolled back from the weekend)" if e.get("rolled_from_weekend") else ""
        return _g(4, "PASS", f"Earnings {e['earnings_utc'][:16]}Z · T-48h exit {e['t48_exit_utc'][:16]}Z{roll}.")
    return _g(4, "DATA_MISSING", f"Earnings date: DATA_MISSING ({e.get('reason')}).")


def verdict(r: dict) -> str:
    out = str(r.get("outcome") or "")
    if out == "WATCH":
        return "WATCH"
    if out.startswith("REJECTED"):
        return "REJECTED"
    if out.startswith("NOT_CHECKED"):
        return "NOT_CHECKED"
    if out.startswith("DATA_MISSING"):
        return "DATA_MISSING"
    if (r.get("layer_b") or {}).get("status") == "SKIPPED":
        return "RETRY"
    if (r.get("layer_b") or {}).get("status") == "DATA_MISSING":
        return "DATA_MISSING"
    if (r.get("layer_a") or {}).get("status") == "INVENTORY_UNAVAILABLE":
        return "INVENTORY_UNAVAILABLE"
    return "NO_SIGNAL"


def reject_reason(r: dict) -> Optional[str]:
    out = str(r.get("outcome") or "")
    if out.startswith("REJECTED_LAG"):
        if "ran up" in out:
            return "Price already ran up"
        return "Price already moved" if "price already moved" in out else "Volume already spiking"
    if out.startswith("REJECTED_SCALE"):
        return "Too large to move"
    if out.startswith("REJECTED_SOCIAL"):
        return "Recall / delay chatter"
    return None


def card(r: dict, company: Optional[dict] = None, surge_ratio: float = 2.0) -> dict:
    co = company or {}
    t = r["ticker"]
    gates = [gate_a(r), gate_b(r, surge_ratio), gate_c(r), gate_lag_revenue(r), gate_earnings(r)]
    e, s, rv = r.get("earnings") or {}, r.get("sizing") or {}, r.get("revenue") or {}
    pv = (r.get("lag") or r.get("lag_precheck") or {}).get("price_volume") or {}
    return clean({
        "ticker": t, "name": r.get("name"), "market": "UK" if t.endswith(".L") else "US",
        "channel": r.get("channel"), "currency": co.get("currency"),
        "verdict": verdict(r), "reject_reason": reject_reason(r),
        "credit_saved": (r.get("layer_b") or {}).get("status") == "NOT_SPENT",
        "free_sources": (r.get("layer_b") or {}).get("hits"),
        "trends": r.get("trends"),
        "discovery": r.get("discovery"), "detail": r.get("detail"),
        "outcome": r.get("outcome"), "gates": gates,
        "first_issue": next((g["name"] for g in gates if g["status"] not in ("PASS", "NOT_RUN")), None),
        "price": pv.get("price"), "move_30d_pct": pv.get("move_30d_pct"),
        "revenue": {k: rv.get(k) for k in ("band", "source", "value", "currency", "value_usd", "basis")} if rv else None,
        "earnings": {"status": e.get("status"), "earnings_utc": e.get("earnings_utc"),
                     "t48_exit_utc": e.get("t48_exit_utc"), "reason": e.get("reason"),
                     "rolled_from_weekend": e.get("rolled_from_weekend")} if e else None,
        "sizing": {k: s.get(k) for k in ("status", "shares", "price", "currency", "quoted_in", "budget", "cost",
                                         "note", "fx_source", "reason")} if s else None,
        "alert": r.get("alert"), "alert_skip": r.get("alert_skip"),
    })


SOURCES = ("Shopify DTC", "Google Autocomplete", "Google News RSS", "Bluesky / Reddit / YouTube",
           "SerpApi Google Trends", "yfinance Earnings")
SOURCE_STATUSES = ("SIGNAL", "OK", "PARTIAL", "SKIPPED", "DATA_MISSING", "NOT_RUN")


def _src(name: str, layer: str, checked: int, answered: int, hits: int, note: str = "",
         waiting: Optional[str] = None) -> dict:
    if checked == 0:
        status = "SKIPPED" if waiting else "NOT_RUN"
    elif answered == 0:
        status = "DATA_MISSING"
    elif hits:
        status = "SIGNAL"
    elif answered < checked:
        status = "PARTIAL"
    else:
        status = "OK"
    return {"source": name, "layer": layer, "status": status, "checked": checked, "answered": answered,
            "hits": hits, "note": note or (waiting or "")}


def commerce_sources(records: list[dict]) -> list[dict]:
    """Health of the live commerce data sources on one run, from its per-ticker records.
    SIGNAL = answered and found something; OK = answered, nothing found; PARTIAL = some calls
    failed; DATA_MISSING = none answered; SKIPPED = not called (budget, key, dry run); NOT_RUN =
    nothing reached it."""
    recs = records or []
    shop = [r for r in recs if r.get("channel") == "SHOPIFY"]
    read = [r for r in shop if (r.get("layer_a") or {}).get("status") == "OK"]
    blocked = [r for r in shop if (r.get("layer_a") or {}).get("status") == "INVENTORY_UNAVAILABLE"]
    out = [_src("Shopify DTC", "A", len(shop), len(read), sum(r.get("discovery") == "DTC_STOCKOUT" for r in shop),
                "; ".join(f"{r['ticker']}: {(r['layer_a'] or {}).get('reason')}" for r in blocked))]

    lb = [r for r in recs if r.get("layer_b")]
    pre = [(r["layer_b"].get("prescreen") or {}).get("status") for r in lb]
    out.append(_src("Google Autocomplete", "B (free)", len(lb), sum(s not in (None, "DATA_MISSING") for s in pre),
                    sum(s == "SIGNAL" for s in pre)))
    nw = [r["layer_b"]["news"] for r in lb if r["layer_b"].get("news")]
    out.append(_src("Google News RSS", "B (free)", len(nw), sum(n.get("status") != "DATA_MISSING" for n in nw),
                    sum(n.get("status") == "SIGNAL" for n in nw),
                    f"{sum(n.get('status') == 'NEGATIVE' for n in nw)} with recall / delay headlines"
                    if any(n.get("status") == "NEGATIVE" for n in nw) else ""))

    lc = [r["layer_c"] for r in recs if r.get("layer_c")]
    per = {k: sum((c.get("sources") or {}).get(k) == "ok" for c in lc) for k in ("bluesky", "reddit", "youtube")}
    rd_run = sum((c.get("sources") or {}).get("reddit") not in (None, "NOT_RUN") for c in lc)
    whys = sorted({w for c in lc for k, w in (c.get("why") or {}).items()})
    yt_run = sum((c.get("sources") or {}).get("youtube") != "NOT_RUN" for c in lc)
    out.append(_src("Bluesky / Reddit / YouTube", "B (free) + C", len(lc), sum(c.get("status") != "DATA_MISSING" for c in lc),
                    sum(c.get("status") == "CONFIRMED" for c in lc),
                    f"Bluesky answered {per['bluesky']}/{len(lc)}, Reddit fallback {per['reddit']}/{rd_run}, "
                    f"YouTube {per['youtube']}/{yt_run} " + (f"[{'; '.join(whys)[:160]}] " if whys else "") +
                    f"(YouTube only after another source hit)" if lc else ""))

    enr = [r["trends"] for r in recs if r.get("trends")]
    if enr or any("sources" in r["layer_b"] for r in lb):  # free-source design: Trends is enrichment on WATCH only
        skipped_e = [t for t in enr if t.get("status") == "SKIPPED"]
        note = "enrichment on WATCH finalists only; never blocks" + (
            f"; {len(skipped_e)} not enriched ({skipped_e[0].get('reason')})" if skipped_e else "")
        ran = [t for t in enr if t.get("status") != "SKIPPED"]
        out.append(_src("SerpApi Google Trends", "enrichment", len(ran),
                        sum(t.get("status") in ("SIGNAL", "WEAK") for t in ran),
                        sum(t.get("status") == "SIGNAL" for t in ran), note, waiting=note))
        _earnings(out, recs)
        return out

    paid = [r for r in lb if r["layer_b"].get("trends") is not None
            or (r["layer_b"].get("status") == "DATA_MISSING" and (r["layer_b"].get("prescreen") or {}).get("status") == "SIGNAL")]
    skipped = [r for r in lb if r["layer_b"].get("status") == "SKIPPED"]
    saved = [r for r in lb if r["layer_b"].get("status") == "NOT_SPENT"]
    why = skipped[0]["layer_b"].get("reason") if skipped else None
    note = "; ".join(x for x in (f"{len(skipped)} waiting ({why})" if skipped else "",
                                 f"{len(saved)} rejected before Trends, no credit spent" if saved else "") if x)
    out.append(_src("SerpApi Google Trends", "B (paid, legacy run)", len(paid),
                    sum(r["layer_b"].get("trends") is not None for r in paid),
                    sum(r["layer_b"].get("status") == "SIGNAL" for r in paid), note,
                    waiting=note or "enrichment on WATCH finalists only; no finalist this run"))
    _earnings(out, recs)
    return out


def _earnings(out: list, recs: list[dict]) -> None:
    ev = [r["earnings"] for r in recs if r.get("earnings")]
    reasons = sorted({str(e.get("reason")) for e in ev if e.get("status") != "OK"})
    out.append(_src("yfinance Earnings", "finalists", len(ev), sum(e.get("status") == "OK" for e in ev), 0,
                    ("DATA_MISSING: " + ", ".join(reasons)) if reasons else ""))


def watch_list(st: dict, today: date, ttl_days: int) -> list[dict]:
    out = []
    for t, w in sorted((st.get("watch") or {}).items()):
        try:
            expires = (date.fromisoformat(w["first_seen"][:10]) + timedelta(days=ttl_days)).isoformat()
        except Exception:
            expires = None
        out.append({"ticker": t, "first_seen": w.get("first_seen"), "last_seen": w.get("last_seen"),
                    "layer": w.get("layer"), "detail": w.get("detail"), "alerted_at": w.get("alerted_at"),
                    "expires": expires})
    return out


def commerce_block(run: Optional[dict], run_date: Optional[str], timestamp: Optional[str], companies: list[dict],
                   st: dict, cfg: dict, today: date) -> Optional[dict]:
    """The `commerce` section of site.json, or None if no run has a commerce ladder yet."""
    com = (run or {}).get("commerce")
    if not com:
        return None
    by_t = {c["ticker"]: c for c in companies}
    ratio = (cfg.get("search") or {}).get("surge_ratio", 2.0)
    cards = [card(r, by_t.get(r["ticker"]), ratio) for r in com.get("records") or []]
    order = {v: i for i, v in enumerate(VERDICTS)}
    cards.sort(key=lambda c: (order.get(c["verdict"], 99), c["market"], c["ticker"]))
    counts = {v: sum(c["verdict"] == v for c in cards) for v in VERDICTS}
    fx = com.get("fx") or [None, None]
    return clean({
        "date": run_date, "timestamp": timestamp, "dry_run": bool((run.get("meta") or {}).get("dry_run")),
        "cards": cards, "counts": counts, "sources_ok": com.get("sources_ok"),
        "source_status": commerce_sources(com.get("records") or []),
        "alerts": [r["ticker"] for r in com.get("alerts") or []], "pruned": com.get("pruned") or [],
        "fx": {"gbpusd": fx[0], "source": fx[1]}, "serpapi_month": com.get("serpapi_month"),
        "watch_active": watch_list(st, today, int(cfg.get("watch_ttl_days", 14))),
        "universe": {"total": len(companies), "uk": sum(c["ticker"].endswith(".L") for c in companies),
                     "us": sum(not c["ticker"].endswith(".L") for c in companies),
                     "shopify": sum(c.get("channel") == "SHOPIFY" for c in companies),
                     "config_revenue": sorted(c["ticker"] for c in companies if c.get("trailing_revenue"))},
        "in_run_not_in_universe": sorted({c["ticker"] for c in cards} - set(by_t)),
        "in_universe_not_in_run": sorted(set(by_t) - {c["ticker"] for c in cards}),
    })


def validate(payload: dict, expected_tickers: Optional[set] = None) -> list[str]:
    """Problems with a site.json payload (empty list = the page can render it)."""
    import json
    errs = []
    try:
        json.loads(json.dumps(payload, allow_nan=False))
    except (TypeError, ValueError) as exc:
        errs.append(f"not valid JSON: {exc}")
    for k in ("generated", "rules", "history", "ledger"):
        if k not in payload:
            errs.append(f"missing top-level key `{k}`")
    com = payload.get("commerce")
    if com is None:
        return errs + (["no commerce block, but tickers were expected"] if expected_tickers else [])
    seen = set()
    for i, c in enumerate(com.get("cards") or []):
        t = c.get("ticker")
        if not t or not isinstance(t, str):
            errs.append(f"card {i}: missing ticker")
            continue
        if t in seen:
            errs.append(f"{t}: duplicate card")
        seen.add(t)
        if c.get("verdict") not in VERDICTS:
            errs.append(f"{t}: unknown verdict {c.get('verdict')!r}")
        if c.get("market") not in ("UK", "US"):
            errs.append(f"{t}: market must be UK or US")
        gs = c.get("gates") or []
        if [g.get("name") for g in gs] != list(GATES):
            errs.append(f"{t}: gates must be the 5 ladder gates in order")
        for g in gs:
            if g.get("status") not in GATE_STATUSES:
                errs.append(f"{t}: gate {g.get('name')!r} has unknown status {g.get('status')!r}")
            if not isinstance(g.get("summary"), str) or not g["summary"]:
                errs.append(f"{t}: gate {g.get('name')!r} has no summary")
        if c["verdict"] == "WATCH":
            rv, sz = c.get("revenue") or {}, c.get("sizing") or {}
            if rv.get("source") not in ("SEC_VERIFIED", "CONFIG_ESTIMATE", "DATA_MISSING"):
                errs.append(f"{t}: WATCH card without a revenue source tag")
            if not c.get("earnings"):
                errs.append(f"{t}: WATCH card without earnings / T-48h")
            if not sz:
                errs.append(f"{t}: WATCH card without sizing")
    srcs = com.get("source_status") or []
    if [s.get("source") for s in srcs] != list(SOURCES):
        errs.append("source_status must list the 6 commerce sources in order")
    for s in srcs:
        if s.get("status") not in SOURCE_STATUSES:
            errs.append(f"source {s.get('source')!r} has unknown status {s.get('status')!r}")
    if expected_tickers is not None and seen != set(expected_tickers):
        miss, extra = sorted(set(expected_tickers) - seen), sorted(seen - set(expected_tickers))
        errs.append(f"commerce cards do not match the universe: missing {miss}, extra {extra}")
    return errs
