"""CLI.

  python -m scanner scan [--dry-run]           # daily: config check, positions, commerce ladder, markers, ledger
  python -m scanner universe                   # rebuild + preview the NASDAQ/NYSE/LSE consumer universe
  python -m scanner lookup "Product" [--ticker T --msrp 29.99 --asin B0XXXX --url https://...]
  python -m scanner --backtest --ticker CROX --product HEYDUDE --as-of-date 2026-09-25
  python -m scanner --backtest --samples       # the pre-loaded sample cases
  python -m scanner monitor                    # exit checks only
  python -m scanner track add --ticker FNKO --product "Funko Pop" --entry-price 7.10 [--msrp 12.99]
  python -m scanner track remove --ticker FNKO
  python -m scanner site                       # rebuild data/site.json for the web dashboard
  python -m scanner notify-test                # send a test push (ntfy / webhook)
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
import traceback
from datetime import date, datetime, timezone

from . import notify, report
from .context import Context
from .models import ALERTABLE


def _summary(md: str) -> None:
    """Print, and append to the GitHub Actions job summary when running there."""
    print(md)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(md + "\n")


def _repo_url() -> str | None:
    repo = os.environ.get("GITHUB_REPOSITORY")
    return f"https://github.com/{repo}" if repo else None


class ZeroSources(RuntimeError):
    """No data source answered for any ticker: the run measured nothing."""


def cmd_scan(args) -> int:
    """Daily run (11:00 UTC):
    0. validate config/universe.yaml (fails fast, before any network call)
    1. position monitor (exits are never starved by discovery's time budget)
    2. commerce-first ladder: Shopify stockouts -> search surge -> social spillover
    3. marker-first discovery over free text sources
    4. paper ledger, run file, alerts
    --dry-run runs the same scan but writes nothing, sends nothing and spends no SerpApi credit."""
    import time
    from . import ledger, markers
    from .commerce import config_check
    from .commerce import run as commerce
    from .config import settings, universe
    from .monitor import run_monitor
    from .sources import serpapi

    companies = universe()
    config_check.check(companies)  # raises ConfigError listing every problem; no network yet
    dry = bool(args.dry_run)
    started = time.time()
    serpapi.reset_run()
    serpapi.set_dry_run(dry)

    reports, events = run_monitor(persist=not dry)

    cc, mc = settings()["commerce"], settings()["markers"]
    com = commerce.scan(companies, started + cc["budget_minutes"] * 60, dry_run=dry)

    result = markers.scan(started + mc["soft_budget_minutes"] * 60)
    today = datetime.now(timezone.utc).date()
    result["hits"] = markers.attach_prices(result["hits"], markers.prices(sorted({h["ticker"] for h in result["hits"]}), today))
    alerted = {h["ticker"] for h in markers.to_alert(result["hits"])}
    # A dry run never writes ledger rows: they would start the cooldown and swallow tomorrow's real push.
    rows = [] if dry else ledger.append(result["hits"], today, mc["ledger_cooldown_days"], alerted)
    new_keys = {(r["ticker"], r["phrase"]) for r in rows}
    review = {"summary": None} if dry else ledger.review(today)
    marker_ok = sum(v["status"] in (markers.SIGNAL, markers.WEAK) for v in result["source_status"].values())
    meta = {"runtime_sec": round(time.time() - started), "soft_budget_minutes": mc["soft_budget_minutes"],
            "dry_run": dry, "serpapi_credits_this_run": serpapi.run_calls(),
            "serpapi_credits_this_month": serpapi.usage()["calls"], "ledger_summary": review.get("summary"),
            "commerce_sources_ok": com["sources_ok"], "marker_sources_ok": marker_ok}

    _summary(report.commerce_table(com) + "\n## Marker hits\n\n" + report.markers_table(result["hits"])
             + "\n### Source status\n\n" + report.status_table(result["source_status"])
             + f"\nRuntime {meta['runtime_sec']}s{' (dry run: nothing written or sent)' if dry else ''}.\n")
    if dry:  # local build check: the dashboard payload this run WOULD publish, validated, not written
        from . import site
        try:
            data, problems = site.check(commerce_run=com)
            _summary("\n" + site.summary(data, problems) + " (dry run: data/site.json not written)\n")
        except Exception as exc:
            logging.exception("dashboard payload check failed")
            _summary(f"\ndashboard payload check FAILED: {type(exc).__name__}: {exc}\n")
    if not dry:
        info = report.write_markers(result, rows, reports, events, meta, commerce=com)
        logging.info("scan written: %s", info)
        notify.alert_commerce(com["alerts"], _repo_url())
        # only NEW ledger rows are pushed, so a persisting hit doesn't ping every day
        notify.alert_markers([h for h in result["hits"] if (h["ticker"], h["phrase"]) in new_keys], _repo_url())
    if events:
        _summary("## Exit events\n\n" + "\n".join(f"- **{e['type']}** {e['ticker']}: {e['message']}" for e in events))
        if not dry:
            notify.alert_exits(events, _repo_url())
    from . import heartbeat
    recs = com.get("records") or []
    c = heartbeat.counts("COMMERCE")
    heartbeat.record("COMMERCE", heartbeat.entry(
        datetime.now(timezone.utc).isoformat(timespec="minutes"), companies, com.get("watch") or [],
        sum(1 for r in recs if str(r.get("outcome") or "").startswith(("NOT_CHECKED", "DATA_MISSING"))),
        heartbeat.commerce_near(recs), c["warn"], c["error"] + (com["sources_ok"] == 0 and marker_ok == 0),
        note=f"{meta['runtime_sec']}s; {com['sources_ok']} commerce sources answered"), dry_run=dry)
    if com["sources_ok"] == 0 and marker_ok == 0:
        raise ZeroSources(f"zero data sources succeeded across {len(companies)} tickers "
                          "(commerce layers A/B/C and every marker source)")
    logging.info("scan done in %ss", meta["runtime_sec"])
    return 0


def run_scan_guarded(args, send_fatal=None) -> int:
    """Partial degradation (single tickers INVENTORY_UNAVAILABLE / DATA_MISSING) is normal and
    never gets here. A crash, or zero working sources, sends ONE fatal push; the push is in its
    own try/except so a notification failure can never mask the root cause, its traceback or
    the non-zero exit code."""
    from .commerce.config_check import ConfigError
    send_fatal = send_fatal or notify.alert_fatal
    try:
        return cmd_scan(args)
    except ConfigError as exc:  # fail fast: no scan network call ran; one ping, exit 2
        print(str(exc), file=sys.stderr)
        if not args.dry_run:
            try:
                errs = exc.errors
                detail = "\n".join(f"- {e}" for e in errs[:8]) + (f"\n... +{len(errs) - 8} more" if len(errs) > 8 else "")
                send_fatal(f"universe.yaml invalid ({len(errs)} problem{'s' * (len(errs) != 1)}); scan did not run",
                           detail, _repo_url())
            except Exception:
                logging.exception("config-failure alert itself failed (errors printed above)")
        return 2
    except ZeroSources as exc:
        logging.error("FATAL: %s", exc)
        if not args.dry_run:
            try:
                send_fatal(f"Daily scan measured nothing: {exc}", "", _repo_url())
            except Exception:
                logging.exception("fatal alert itself failed (root cause above)")
        return 3
    except Exception as exc:
        tb = traceback.format_exc()
        logging.error("FATAL: unhandled %s: %s\n%s", type(exc).__name__, exc, tb)
        if not args.dry_run:
            try:
                send_fatal(f"Daily scan crashed: {type(exc).__name__}: {exc}", tb, _repo_url())
            except Exception:
                logging.exception("fatal alert itself failed (root cause above)")
        raise


def cmd_lookup(args) -> int:
    from .pipeline import evaluate, resolve
    cand = resolve(args.product, ticker=args.ticker, msrp=args.msrp, asin_us=args.asin,
                   retailer_urls=args.url or None)
    ev = evaluate(cand, Context(), stop_early=False)
    path = report.write_lookup(ev, "lookup")
    _summary(report.gate_report(ev) + f"\nSaved: `{path.name}`\n")
    if args.notify and ev.verdict in ALERTABLE:
        notify.alert_signals([ev], _repo_url())
    return 0


def cmd_backtest(args) -> int:
    from . import backtest
    if args.samples:
        runs = backtest.run_samples()
    else:
        if not (args.ticker and args.product and args.as_of_date):
            print("--backtest needs --ticker, --product and --as-of-date (or --samples)", file=sys.stderr)
            return 2
        as_of = date.fromisoformat(args.as_of_date)
        if as_of > datetime.now(timezone.utc).date():
            print("--as-of-date cannot be in the future", file=sys.stderr)
            return 2
        runs = [backtest.run(args.ticker, args.product, as_of, msrp=args.msrp, asin_us=args.asin)]
        runs[0]["label"] = f"{args.ticker} / {args.product}"
    for r in runs:
        ev = r["evaluation"]
        report.write_lookup(ev, "backtest", r["forward"])
        _summary(f"## Backtest: {r['label']}\n\n" + report.gate_report(ev) + "\n" + report.forward_report(r["forward"]))
    return 0


def cmd_monitor(args) -> int:
    from .monitor import run_monitor
    reports, events = run_monitor()
    for r in reports:
        _summary(f"- {r['ticker']} ({r['product']}): ${r.get('price')} ({r.get('gain_pct')}% vs entry), "
                 f"next earnings {r.get('next_earnings')}, fin. mentions {r.get('financial_mentions')}")
    for e in events:
        _summary(f"- **{e['type']}** {e['ticker']}: {e['message']}")
    if events and not args.dry_run:
        notify.alert_exits(events, _repo_url())
    return 0


def cmd_track(args) -> int:
    from .monitor import load_positions, remove_position, upsert_position
    if args.action == "add":
        if not (args.ticker and args.product and args.entry_price):
            print("track add needs --ticker, --product, --entry-price", file=sys.stderr)
            return 2
        pos = {"ticker": args.ticker.upper(), "product": args.product, "entry_price": float(args.entry_price),
               "entry_date": args.entry_date or date.today().isoformat()}
        if args.msrp:
            pos["msrp"] = float(args.msrp)
        if args.url:
            pos["retailer_urls"] = args.url
        if args.thesis:
            pos["thesis"] = args.thesis
        upsert_position(pos)
    elif args.action == "remove":
        remove_position(args.ticker, args.product)
    for p in load_positions():
        print(f"{p['ticker']:6} {p['product']:30} entry ${p['entry_price']} on {p.get('entry_date')}")
    from .site import safe_build
    safe_build()
    return 0


def cmd_fast_watch(args) -> int:
    """Warm-loop intraday catalyst watcher (scanner/catalysts/fast_watch.py)."""
    import json
    from .catalysts import fast_watch, store
    if args.command == "merge-catalyst-state":  # fold a job's insider/pead files into the latest committed ones
        if not args.arg:
            print("merge-catalyst-state needs the folder holding the job's insider_/pead_ state and ledger files")
            return 2
        print(f"merged {store.merge_dir(args.arg) or 'nothing'} from {args.arg} into data/")
        return 0
    if args.command == "prepare-reporters":
        doc = fast_watch.prepare_reporters(dry_run=args.dry_run)
        print(f"{doc['date']}: {len(doc['tickers'])} reporter(s) {[t['ticker'] for t in doc['tickers']]}"
              f" | skipped {[s['ticker'] for s in doc['skipped']]} | lookup failed {doc['earnings_lookup_failed']}"
              + (" (dry run: not written)" if args.dry_run else f" -> {fast_watch.reporters_path()}"))
        return 0
    kw = {k: v for k, v in (("duration_minutes", args.duration_minutes), ("interval_seconds", args.interval_seconds),
                            ("max_iterations", args.max_iterations), ("until_utc", args.until_utc)) if v is not None}
    if args.command == "watch-insiders":  # the same loop also polls the 8-K feed for MATERIAL_8K
        kw["material"] = True
        kw["market"] = True  # ... and every US 8-K / Form 4 / 13D / 13G every 120 s (filing_poller)
    fn = fast_watch.watch_earnings if args.command == "watch-earnings" else fast_watch.watch_insiders
    out = fn(dry_run=args.dry_run, **kw)
    print(json.dumps(out, sort_keys=True, default=str))
    gh = os.environ.get("GITHUB_OUTPUT")
    if gh:
        with open(gh, "a", encoding="utf-8") as f:
            f.write(f"changed={'true' if out.get('changed') else 'false'}\n")
    return 0


def _catalyst_heartbeat(out: dict, dry_run: bool) -> None:
    """One evening catalyst scan feeds three engines: INSIDER, PEAD and MATERIAL_8K."""
    from . import heartbeat
    from .catalysts import DATA_MISSING, HIT
    res, s = out["results"], out["summary"]
    of = lambda *types: [r for r in res if r.get("type") in types]
    for eng, types, near, primary in (
            ("INSIDER", ("INSIDER_CLUSTER", "INSIDER_SINGLE_LARGE"), heartbeat.insider_near, True),
            ("PEAD", ("PEAD_BREAKOUT",), heartbeat.pead_near, False),
            ("MATERIAL_8K", ("MATERIAL_8K",), heartbeat.material_near, False)):
        rows, c = of(*types), heartbeat.counts(eng, primary)
        if eng == "MATERIAL_8K" and not rows:
            continue  # the sweep was not part of this run
        heartbeat.record(eng, heartbeat.entry(
            s["run_utc"], s["tickers"], [r for r in rows if r.get("status") == HIT],
            [r for r in rows if r.get("status") == DATA_MISSING and r.get("type") != "INSIDER_SINGLE_LARGE"],
            near(rows), c["warn"], c["error"]), dry_run=dry_run)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):  # Windows consoles default to cp1252
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    from . import heartbeat
    heartbeat.install()  # counts this run's [WARN] / [ERROR] records for data/heartbeat.json
    p = argparse.ArgumentParser(prog="scanner", description="Social Arbitrage Stock Scanner")
    p.add_argument("command", nargs="?", default=None,
                   choices=["scan", "lookup", "monitor", "track", "backtest", "universe", "notify-test", "site",
                            "catalysts", "prepare-reporters", "watch-earnings", "watch-insiders",
                            "merge-catalyst-state", "confluence", "watch-rns", "watch-options", "scorecard",
                            "watch-widenet", "watch-rns-fast", "watch-index-inclusion",
                            "watch-revisions", "watch-alpha", "watch-dual-momentum", "size-positions", "watchdog", "regime"])
    p.add_argument("arg", nargs="?", help="product (lookup) or add/remove (track)")
    p.add_argument("--backtest", action="store_true", help="historical point-in-time mode")
    p.add_argument("--samples", action="store_true", help="run the pre-loaded sample backtests")
    p.add_argument("--ticker")
    p.add_argument("--thesis", choices=["growth", "turnaround"],
                   help="track add: turnaround = full exit 48h before earnings")
    p.add_argument("--product")
    p.add_argument("--as-of-date", dest="as_of_date")
    p.add_argument("--msrp", type=float)
    p.add_argument("--asin", help="Amazon US ASIN (enables Keepa bestseller-rank check)")
    p.add_argument("--url", action="append", help="retailer product page (repeatable)")
    p.add_argument("--entry-price", dest="entry_price", type=float)
    p.add_argument("--entry-date", dest="entry_date")
    p.add_argument("--notify", action="store_true", help="lookup: send a push if it passes")
    p.add_argument("--open-trades-only", dest="open_trades_only", action="store_true",
                   help="scorecard: price the open trades and write data/open_trades.json only")
    p.add_argument("--rebalance", action="store_true", help="watch-alpha: rebuild the alpha portfolio now (else monthly)")
    p.add_argument("--mark-only", dest="mark_only", action="store_true",
                   help="watch-alpha: refresh the alpha holdings' total returns only")
    p.add_argument("--dry-run", action="store_true",
                   help="scan: full run without writing state/ledger, sending pushes or spending SerpApi credits")
    p.add_argument("--check", action="store_true",
                   help="site: build and validate data/site.json in memory without writing it")
    p.add_argument("--duration-minutes", dest="duration_minutes", type=float,
                   help="watch-earnings / watch-insiders: how long to stay warm (default 120 / 510)")
    p.add_argument("--interval-seconds", dest="interval_seconds", type=float,
                   help="watch-earnings / watch-insiders: seconds between polls (default 15 / 30)")
    p.add_argument("--max-iterations", dest="max_iterations", type=int,
                   help="watch-*: stop after this many polls (--dry-run forces 1)")
    p.add_argument("--backfill-days", dest="backfill_days", type=int, default=0,
                   help="watch-index-inclusion: also read this many days of past notices (logged as BACKFILL)")
    p.add_argument("--until-utc", dest="until_utc", help="watch-*: hard stop at HH:MM UTC today")
    p.add_argument("--no-discovery", action="store_true", help="curated universe.yaml products only")
    p.add_argument("--refresh-universe", action="store_true", help="rebuild the full-market universe now")
    p.add_argument("--enrich-brands", action="store_true", help="ask Claude for flagship brands (monthly)")
    args = p.parse_args(argv)

    if (args.backtest and args.command not in ("watch-alpha", "watch-dual-momentum")) or args.command == "backtest":  # watch-alpha --backtest: the alpha walk-forward
        return cmd_backtest(args)
    if args.command == "lookup":
        args.product = args.product or args.arg
        if not args.product:
            p.error("lookup needs a product name")
        return cmd_lookup(args)
    if args.command == "monitor":
        return cmd_monitor(args)
    if args.command == "track":
        args.action = args.arg
        if args.action not in ("add", "remove", "list", None):
            p.error("track add|remove|list")
        return cmd_track(args)
    if args.command == "site":
        from . import site
        if args.check:  # build + validate in memory; writes nothing (CI / local build check)
            data, problems = site.check()
            print(site.summary(data, problems))
            return 1 if problems else 0
        print(f"wrote {site.build()}")
        return 0
    if args.command == "catalysts":  # standalone PEAD + insider-cluster scanner (catalyst-scan.yml)
        from .catalysts import fast_watch, run as catalysts
        out = catalysts.scan(dry_run=args.dry_run, material_fn=fast_watch.material_check)
        print(catalysts.report(out))
        _catalyst_heartbeat(out, args.dry_run)
        return 0
    if args.command == "watch-alpha":  # cross-sectional alpha engine: weekly (alpha.yml, Sunday 18:00 UTC); --mark-only after the scorecard
        from .quant import alpha_model, portfolio_engine
        if args.backtest:
            doc = alpha_model.run_backtest(dry_run=args.dry_run)
            print(alpha_model.backtest_report(doc) + f"\nwritten {'none (dry run)' if args.dry_run else alpha_model.BACKTEST}")
            return 0
        if args.mark_only:
            out = portfolio_engine.mark(dry_run=args.dry_run)
            print(f"Alpha mark: {len((out['doc'] or {}).get('holdings') or [])} holdings priced; written {out['written'] or 'none'}")
            return 0
        out = portfolio_engine.run(dry_run=args.dry_run, force_rebalance=args.rebalance)
        print(portfolio_engine.report(out) + f"\nwritten {out['written'] or 'none (dry run)'}")
        return 0
    if args.command == "watch-dual-momentum":  # ETF dual momentum macro core: weekly with alpha.yml; --backtest 2018-2026
        from .quant import dual_momentum
        if args.backtest:
            doc = dual_momentum.run_backtest(dry_run=args.dry_run)
            print(dual_momentum.backtest_report(doc) + f"\nwritten {'none (dry run)' if args.dry_run else dual_momentum.BACKTEST}")
            return 0
        out = dual_momentum.run(dry_run=args.dry_run)
        print(dual_momentum.report(out) + f"\nwritten {out['written'] or 'none (dry run)'}")
        return 0
    if args.command == "watch-revisions":  # analyst revision breadth: inside the 21:30 UTC catalyst sweep, never pushes
        from .quant import revisions
        out = revisions.run(dry_run=args.dry_run)
        print(revisions.report(out))
        return 0
    if args.command == "watchdog":  # self-healing maintenance: end of the 22:45 UTC scorecard, silent unless broken
        from . import watchdog
        print(watchdog.report(watchdog.run(dry_run=args.dry_run)))
        return 0
    if args.command == "regime":  # SPY / ^FTSE market regime (data/regime.json)
        from .quant import regime
        print(regime.report(regime.run(dry_run=args.dry_run)))
        return 0
    if args.command == "size-positions":  # quarter-Kelly / ATR sizes + drawdown breaker: after the scorecard
        from .quant import position_sizer
        out = position_sizer.run(dry_run=args.dry_run)
        print(position_sizer.report(out))
        return 0
    if args.command == "scorecard":  # 30-day paper ledger forward returns (scorecard.yml)
        from . import heartbeat, scorecard
        if args.open_trades_only:  # data/open_trades.json alone (ledgers, summary and marks untouched)
            out = scorecard.run(dry_run=args.dry_run, open_trades_only=True)
            t = out["open_trades"]["totals"]
            print(f"open trades: {t['open']} open, {t['pending']} pending, value £{t['value_gbp']:,.2f} "
                  f"(P&L £{t['pnl_gbp']:+,.2f}); written {out['written'] or 'none'}")
            return 0
        out = scorecard.run(dry_run=args.dry_run)
        print(scorecard.report(out))
        c = heartbeat.counts("SCORECARD")
        heartbeat.record("SCORECARD", heartbeat.entry(out["run_utc"], out["tickers"], out["cells_filled"], 0, [],
                                                      c["warn"], c["error"], note=f"{out['priced']} tickers priced"),
                         dry_run=args.dry_run)
        heartbeat.send_digest(dry_run=args.dry_run)  # daily proof of life, signals or not
        return 0
    if args.command == "watch-rns-fast":  # Investegate live feed every 3 min, 07:00-16:35 UTC (rns-fast-watch.yml)
        import json
        from . import confluence
        from .catalysts import uk_rns
        kw = {k: v for k, v in (("duration_minutes", args.duration_minutes), ("interval_seconds", args.interval_seconds),
                                ("max_iterations", args.max_iterations), ("until_utc", args.until_utc)) if v is not None}
        out = uk_rns.fast_watch(dry_run=args.dry_run, confluence_fn=lambda: confluence.run(dry_run=False), **kw)
        print(json.dumps(out, sort_keys=True, default=str))
        return 0
    if args.command == "watch-index-inclusion":  # index additions every 5 min, 16:00-23:00 UTC (index-inclusion-watch.yml)
        from . import heartbeat
        from .catalysts import index_inclusion
        kw = {k: v for k, v in (("duration_minutes", args.duration_minutes), ("interval_seconds", args.interval_seconds),
                                ("max_iterations", args.max_iterations), ("until_utc", args.until_utc)) if v is not None}
        out = index_inclusion.watch(dry_run=args.dry_run, backfill_days=args.backfill_days, **kw)
        print(index_inclusion.report(out))
        c, down = heartbeat.counts("INDEX_INCLUSION"), [k for k, v in out["sources"].items() if v.startswith("DATA_MISSING")]
        heartbeat.record("INDEX_INCLUSION", heartbeat.entry(
            out["run_utc"], out["documents"], [r for r in out["rows"] if r["trade_mode"] != "BACKFILL"], down,
            index_inclusion.near_misses(out["rejected"]), c["warn"], c["error"] + (out["failed"] > 0),
            note=f"{out['iterations']} passes; {len(out['sources']) - len(down)}/{len(out['sources'])} sources answered"
                 + (f"; down: {', '.join(down)}" if down else "")), dry_run=args.dry_run)
        gh = os.environ.get("GITHUB_OUTPUT")
        if gh:
            with open(gh, "a", encoding="utf-8") as f:
                f.write(f"additions={'true' if out['rows'] or out['updates'] else 'false'}\n")
        return 0 if len(down) < len(out["sources"]) or not out["sources"] else 3
    if args.command == "watch-rns":  # UK RNS wire checker: the 16:45 UTC safety net (uk-rns-watch.yml)
        from . import heartbeat
        from .catalysts import uk_rns
        out = uk_rns.scan(dry_run=args.dry_run)
        print(uk_rns.report(out))
        s, c = out["summary"], heartbeat.counts("UK_RNS")
        heartbeat.record("UK_RNS", heartbeat.entry(s["run_utc"], s["tickers"], s["hits"], s["data_missing"],
                                                   heartbeat.uk_rns_near(out["results"]), c["warn"], c["error"],
                                                   note=f"{s.get('announcements_today', 0)} announcements today"),
                         dry_run=args.dry_run)
        return 0
    if args.command == "watch-options":  # US unusual call volume checker (options-watch.yml)
        from . import heartbeat
        from .catalysts import options_flow
        out = options_flow.scan(dry_run=args.dry_run)
        print(options_flow.report(out))
        s, c = out["summary"], heartbeat.counts("OPTIONS_SWEEP")
        heartbeat.record("OPTIONS_SWEEP", heartbeat.entry(s["run_utc"], s["tickers"], s["hits"], s["data_missing"],
                                                          heartbeat.options_near(out["results"]), c["warn"], c["error"]),
                         dry_run=args.dry_run)
        return 0
    if args.command == "watch-widenet":  # Wide-Net discovery, every 2 h at :15 (widenet.yml)
        from . import heartbeat, wide_net
        out = wide_net.scan(dry_run=args.dry_run)
        print(wide_net.report(out))
        s, c = out["summary"], heartbeat.counts("WIDENET")
        heartbeat.record("WIDENET", heartbeat.entry(
            s["run_utc"], s["tickers"], s["hits"], s["data_missing"], heartbeat.widenet_near(out["results"]),
            c["warn"], c["error"],   # an outside source being down is a logged warning, not an engine error
            note=f"{s['runtime_sec']}s; " + ", ".join(f"{k} {m['candidates']}" for k, m in s["modules"].items())
                 + (f"; sources down: {'; '.join(s['errors'])}" if s["errors"] else "")),
            dry_run=args.dry_run)
        return 0
    if args.command == "confluence":  # read-only cross-compare of the independent scanners
        from . import confluence, heartbeat
        out = confluence.run(dry_run=args.dry_run)
        print(confluence.report(out))
        s, c = out["summary"], heartbeat.counts("CONFLUENCE")
        heartbeat.record("CONFLUENCE", heartbeat.entry(s["run_utc"], None, s.get("new") or [], 0, [],
                                                       c["warn"], c["error"],
                                                       note=f"{len(s.get('overlaps') or [])} overlaps in {s['window_days']}d"),
                         dry_run=args.dry_run)
        return 0
    if args.command in ("prepare-reporters", "watch-earnings", "watch-insiders", "merge-catalyst-state"):
        return cmd_fast_watch(args)
    if args.command == "notify-test":
        sent = notify.test_notification()
        print(f"sent to {sent} channel(s)" if sent else "no channel configured: set NTFY_TOPIC or WEBHOOK_URL")
        return 0 if sent else 1
    if args.command == "universe":
        from . import market
        stocks = market.load_universe(force=True)
        print(market.summary(stocks))
        for st in stocks[:40]:
            print(f"{st['ticker']:8} {st['region']} {(st['industry'] or '')[:32]:32} {st['name'][:40]}")
        return 0
    if args.command in (None, "scan"):
        return run_scan_guarded(args)
    return 1


if __name__ == "__main__":
    sys.exit(main())
