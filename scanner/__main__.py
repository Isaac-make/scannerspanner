"""CLI.

  python -m scanner scan                       # daily: position monitor + tag anomaly ranking (the Action)
  python -m scanner verify --tag "Halo Glow" --ticker ELF   # evidence dossier for one tag + ticker
  python -m scanner tags-seed                  # print tags seeded from config/universe.yaml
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
from datetime import date, datetime, timezone
from pathlib import Path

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


def cmd_scan(args) -> int:
    """Daily run: position monitor first, then the tag-first anomaly ranker."""
    import time
    from . import rank
    from .config import settings
    from .monitor import run_monitor
    from .sources import serpapi

    started = time.time()
    rc = settings()["rank"]
    hard_deadline = started + settings()["runtime"]["max_minutes"] * 60
    soft_deadline = min(hard_deadline, started + rc["soft_budget_minutes"] * 60)

    # Position monitor first: exit alerts must never be starved by the ranker's time budget.
    reports, events = run_monitor()

    result = rank.run(soft_deadline, hard_deadline)
    meta = {"runtime_sec": round(time.time() - started),
            "soft_budget_minutes": rc["soft_budget_minutes"], "hard_budget_minutes": settings()["runtime"]["max_minutes"],
            "serpapi_credits_this_run": serpapi.run_calls(), "serpapi_credits_this_month": serpapi.usage()["calls"]}
    info = report.write_rank(result, reports, events, meta)

    _summary("## Top tags\n\n" + report.ranked_table(result["ranked"]) + "\n### Source status\n\n"
             + report.status_table(result["source_status"]))
    if not args.dry_run:
        notify.alert_ranked(result["ranked"], rc["alert_min_score"], _repo_url())
    if events:
        _summary("## Exit events\n\n" + "\n".join(f"- **{e['type']}** {e['ticker']}: {e['message']}" for e in events))
        if not args.dry_run:
            notify.alert_exits(events, _repo_url())
    logging.info("scan done in %ss: %s", meta["runtime_sec"], info)
    return 0


def cmd_verify(args) -> int:
    from . import verify
    if not (args.tag and args.ticker):
        print("verify needs --tag and --ticker", file=sys.stderr)
        return 2
    dossier = verify.build(args.tag, args.ticker)
    jp, _ = verify.save(dossier)
    _summary(verify.markdown(dossier) + f"\nSaved: `{Path(jp).name}`\n")
    return 0


def cmd_tags_seed(args) -> int:
    """Print tags seeded from universe.yaml (does not overwrite config/tags.yaml)."""
    import yaml
    from .config import universe
    from .tags import seed_from_universe
    print(yaml.safe_dump({"tags": seed_from_universe(universe())}, sort_keys=False, allow_unicode=True, width=110))
    return 0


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


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):  # Windows consoles default to cp1252
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(prog="scanner", description="Social Arbitrage Stock Scanner")
    p.add_argument("command", nargs="?", default=None,
                   choices=["scan", "lookup", "monitor", "track", "backtest", "universe", "notify-test", "site",
                            "verify", "tags-seed"])
    p.add_argument("arg", nargs="?", help="product (lookup) or add/remove (track)")
    p.add_argument("--backtest", action="store_true", help="historical point-in-time mode")
    p.add_argument("--samples", action="store_true", help="run the pre-loaded sample backtests")
    p.add_argument("--ticker")
    p.add_argument("--tag", help="verify: consumer tag from config/tags.yaml (or any search term)")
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
    p.add_argument("--dry-run", action="store_true", help="never send notifications")
    p.add_argument("--no-discovery", action="store_true", help="curated universe.yaml products only")
    p.add_argument("--refresh-universe", action="store_true", help="rebuild the full-market universe now")
    p.add_argument("--enrich-brands", action="store_true", help="ask Claude for flagship brands (monthly)")
    args = p.parse_args(argv)

    if args.backtest or args.command == "backtest":
        return cmd_backtest(args)
    if args.command == "lookup":
        args.product = args.product or args.arg
        if not args.product:
            p.error("lookup needs a product name")
        return cmd_lookup(args)
    if args.command == "monitor":
        return cmd_monitor(args)
    if args.command == "verify":
        return cmd_verify(args)
    if args.command == "tags-seed":
        return cmd_tags_seed(args)
    if args.command == "track":
        args.action = args.arg
        if args.action not in ("add", "remove", "list", None):
            p.error("track add|remove|list")
        return cmd_track(args)
    if args.command == "site":
        from .site import build
        print(f"wrote {build()}")
        return 0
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
        return cmd_scan(args)
    return 1


if __name__ == "__main__":
    sys.exit(main())
