"""Social Arbitrage Scanner — local interface.

    pip install -r requirements.txt
    streamlit run app.py
"""
from __future__ import annotations

import json
from datetime import date

import pandas as pd
import streamlit as st

from scanner import backtest, github_sync, report
from scanner.config import DATA_DIR, settings
from scanner.context import Context
from scanner.monitor import WATCHLIST, load_positions, remove_position, upsert_position
from scanner.pipeline import evaluate, resolve

st.set_page_config(page_title="Social Arbitrage Scanner", layout="wide")
st.title("Social Arbitrage Scanner")
cfg = settings()
st.caption(f"Market cap ${cfg['materiality']['min_market_cap'] / 1e6:.0f}M–"
           f"${cfg['materiality']['max_market_cap'] / 1e9:.1f}B · earnings in "
           f"{cfg['materiality']['earnings_min_days']}–{cfg['materiality']['earnings_max_days']} days · "
           f"search surge >{cfg['velocity']['surge_min_pct']}% · resale ≥{cfg['scarcity']['min_resale_markup_pct']}% "
           f"over MSRP · ≤{cfg['information_parity']['disqualify_at_articles'] - 1} minor financial-press mention")

VERDICT_COLOR = {"UNDENIABLE": "green", "CONTRARIAN_TURNAROUND": "blue", "LATE_ENTRY": "orange",
                 "REJECTED": "red", "DATA_UNAVAILABLE_RETRY": "gray"}


def show_eval(ev, forward=None):
    color = VERDICT_COLOR.get(ev.verdict, "gray")
    st.markdown(f"### {ev.candidate.product} → `{ev.candidate.ticker or 'no public parent'}` — "
                f":{color}[**{ev.verdict}**]" + (f"  _(as of {ev.as_of})_" if ev.as_of else ""))
    m = ev.metrics
    cols = st.columns(6)
    cols[0].metric("Price", f"${m.get('price')}" if m.get("price") else "—")
    cols[1].metric("Market cap", m.get("market_cap_fmt") or "—")
    cols[2].metric("30-day surge", f"{m.get('surge_pct')}%" if m.get("surge_pct") is not None else "—")
    cols[3].metric("Next earnings", m.get("next_earnings") or "—")
    cols[4].metric("Fin. news mentions", m.get("financial_news_mentions") if m.get("financial_news_mentions")
                   is not None else "—")
    cols[5].metric("30d price move", f"{m.get('return_30d_pct')}%" if m.get("return_30d_pct") is not None else "—")
    icon = {"PASS": "✅", "FAIL": "❌", "NO_DATA": "⚠️"}
    st.dataframe(pd.DataFrame([{"Gate": g.name, "Result": f"{icon.get(g.status, '')} {g.status}",
                                "Detail": g.summary} for g in ev.gates]),
                 hide_index=True, width="stretch")
    with st.expander("Evidence (raw)"):
        st.json(json.loads(json.dumps([{"gate": g.name, **g.evidence} for g in ev.gates], default=str)))
    if forward:
        st.markdown("#### What happened next")
        if "error" in forward:
            st.warning(forward["error"])
        else:
            rows = [{"Horizon": h, "Return %": v.get("return_pct"), "Peak gain %": v.get("peak_gain_pct"),
                     "Max drawdown %": v.get("max_drawdown_pct"), "Note": v.get("note", f"through {v.get('through')}")}
                    for h, v in forward["horizons"].items()]
            st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
            st.write(f"Entry {forward['entry_date']} @ ${forward['entry_price']}. Next earnings after as-of: "
                     f"**{forward.get('next_earnings')}** → return at first close after the report: "
                     f"**{forward.get('return_at_earnings_pct')}%**")


tab_lookup, tab_bt, tab_pos, tab_hist, tab_uni = st.tabs(
    ["🔎 Manual lookup", "⏪ Backtest", "📌 Positions", "📜 Scan history", "🌐 Universe"])

with tab_lookup:
    st.write("Run any product through every live gate.")
    with st.form("lookup"):
        c1, c2, c3 = st.columns([3, 1, 1])
        product = c1.text_input("Product name", placeholder="e.g. HEYDUDE Wally")
        ticker = c2.text_input("Ticker (optional)", placeholder="auto")
        msrp = c3.number_input("MSRP $ (optional)", min_value=0.0, step=1.0)
        c4, c5 = st.columns(2)
        asin = c4.text_input("Amazon ASIN (optional, for bestseller rank)")
        urls = c5.text_input("Retailer product URLs (optional, comma-separated)")
        go = st.form_submit_button("Run checks", type="primary")
    if go and product:
        with st.spinner("Checking trends, social, scarcity, fundamentals and financial news…"):
            cand = resolve(product, ticker=ticker or None, msrp=msrp or None, asin_us=asin or None,
                           retailer_urls=[u.strip() for u in urls.split(",") if u.strip()] or None)
            ev = evaluate(cand, Context(), stop_early=False)
            report.write_lookup(ev, "lookup")
        show_eval(ev)

with tab_bt:
    st.write("Replay the exact rules on a past date. Only data dated on/before the as-of date is used; "
             "sources with no history (live eBay asks, Reddit search, retailer pages) are marked unavailable.")
    if st.button("▶ Run Sample Backtests", type="primary"):
        for s in backtest.SAMPLES:
            with st.spinner(f"Backtesting {s['label']}…"):
                r = backtest.run(s["ticker"], s["product"], date.fromisoformat(s["as_of"]))
                report.write_lookup(r["evaluation"], "backtest", r["forward"])
            st.subheader(s["label"])
            show_eval(r["evaluation"], r["forward"])
            st.divider()
    with st.form("bt"):
        c1, c2, c3, c4 = st.columns([1, 2, 1, 1])
        bt_ticker = c1.text_input("Ticker", "CROX")
        bt_product = c2.text_input("Product", "HEYDUDE")
        bt_date = c3.date_input("As-of date", date(2026, 9, 25), max_value=date.today())
        bt_msrp = c4.number_input("MSRP $ (optional)", min_value=0.0, step=1.0)
        go_bt = st.form_submit_button("Run backtest")
    if go_bt:
        with st.spinner("Rebuilding the world as of that date…"):
            r = backtest.run(bt_ticker, bt_product, bt_date, msrp=bt_msrp or None)
            report.write_lookup(r["evaluation"], "backtest", r["forward"])
        show_eval(r["evaluation"], r["forward"])

with tab_pos:
    st.write("Positions here are monitored by the daily Action for SELL_SIGNAL, PRE_EARNINGS_ALERT and "
             "POST_EARNINGS_EXIT.")
    with st.form("track"):
        c1, c2, c3, c4, c5 = st.columns([1, 2, 1, 1, 1])
        p_ticker = c1.text_input("Ticker")
        p_product = c2.text_input("Viral product")
        p_entry = c3.number_input("Entry price $", min_value=0.0, step=0.01)
        p_date = c4.date_input("Entry date", date.today())
        p_msrp = c5.number_input("MSRP $", min_value=0.0, step=1.0)
        p_urls = st.text_input("Retailer product URLs (optional, comma-separated — used for the restock check)")
        track = st.toggle("Add to Watchlist / Track Position", value=True)
        save = st.form_submit_button("Save", type="primary")
    if save and p_ticker and p_product:
        if track and p_entry > 0:
            pos = {"ticker": p_ticker.upper(), "product": p_product, "entry_price": p_entry,
                   "entry_date": p_date.isoformat()}
            if p_msrp:
                pos["msrp"] = p_msrp
            if p_urls.strip():
                pos["retailer_urls"] = [u.strip() for u in p_urls.split(",") if u.strip()]
            upsert_position(pos)
            st.success(f"Tracking {p_ticker.upper()}")
        elif not track:
            remove_position(p_ticker, p_product)
            st.info(f"Stopped tracking {p_ticker.upper()} / {p_product}")
        if github_sync.configured():
            try:
                url = github_sync.push_file("watchlist.json", WATCHLIST.read_text(encoding="utf-8"),
                                            f"Update watchlist: {p_ticker.upper()}")
                st.success(f"Synced to GitHub: {url}")
            except Exception as exc:
                st.error(f"GitHub sync failed: {exc}")
        else:
            st.warning("Saved locally only. Commit watchlist.json (or set GITHUB_TOKEN + GITHUB_REPOSITORY) "
                       "so the daily Action monitors it — or use the 'Track position' Action on GitHub.")
    positions = load_positions()
    if positions:
        st.dataframe(pd.DataFrame(positions), hide_index=True, width="stretch")
        if st.button("Check exits now"):
            from scanner.monitor import check_position
            for p in positions:
                with st.spinner(f"Checking {p['ticker']}…"):
                    rep = check_position(p)
                st.write(f"**{rep['ticker']}** ${rep.get('price')} ({rep.get('gain_pct')}% vs entry) · "
                         f"next earnings {rep.get('next_earnings')} · financial mentions "
                         f"{rep.get('financial_mentions')}")
                for e in rep["events"]:
                    st.error(f"{e['type']}: {e['message']}")
                if not rep["events"]:
                    st.success("No exit trigger.")
    else:
        st.info("No tracked positions yet.")

with tab_hist:
    log_path = DATA_DIR / "scan_log.md"
    sig_path = DATA_DIR / "signals.csv"
    if sig_path.exists():
        st.subheader("Signals")
        st.dataframe(pd.read_csv(sig_path).iloc[::-1], hide_index=True, width="stretch")
    if log_path.exists():
        st.subheader("Scan log")
        st.markdown(log_path.read_text(encoding="utf-8")[:20000])
    else:
        st.info("No scans yet. The GitHub Action writes data/scan_log.md daily — pull the repo to see it here.")

with tab_uni:
    cache = DATA_DIR / "cache" / "universe.json"
    if st.button("Rebuild universe now (≈1 min)"):
        from scanner import market
        with st.spinner("Pulling NASDAQ / NYSE / LSE consumer companies…"):
            market.load_universe(force=True)
    if cache.exists():
        d = json.loads(cache.read_text(encoding="utf-8"))
        df = pd.DataFrame(d["stocks"])
        st.write(f"{len(df)} companies · built {d['built'][:16]} UTC")
        df["market_cap_usd"] = (df["market_cap_usd"] / 1e9).round(2)
        st.dataframe(df[["ticker", "name", "region", "industry", "market_cap_usd", "brands"]],
                     hide_index=True, width="stretch")
