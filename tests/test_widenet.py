"""Wide-Net Discovery Engine (scanner/wide_net.py): every module on recorded-shape fixtures, no network."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

import pytest

from scanner import confluence, csvlog, heartbeat, scorecard, timing, wide_net as wn
from scanner.catalysts import DATA_MISSING, HIT, NO_SIGNAL, store
from tests.test_fast_watch import ELF_8K_TEXT, ROUTINE_8K_TEXT, never

NOW = datetime(2026, 12, 7, 14, 15, tzinfo=timezone.utc)
TODAY = NOW.date()
UNIVERSE = [{"ticker": "ELF", "name": "e.l.f. Beauty", "brands": ["e.l.f.", "elf cosmetics"]},
            {"ticker": "YETI", "name": "YETI Holdings", "brands": ["YETI"]},
            {"ticker": "TGT", "name": "Target", "brands": ["Target"]}]
SEC = [{"ticker": "PLTK", "cik": 1828016, "title": "Playtika Holding Corp."},
       {"ticker": "KTOS", "cik": 1069258, "title": "KRATOS DEFENSE & SECURITY SOLUTIONS, INC."},
       {"ticker": "AVAV", "cik": 1368622, "title": "AeroVironment, Inc."},
       {"ticker": "GME", "cik": 1326380, "title": "GameStop Corp."},
       {"ticker": "NVDA", "cik": 1045810, "title": "NVIDIA CORP"},
       {"ticker": "TTWO", "cik": 946581, "title": "TAKE TWO INTERACTIVE SOFTWARE INC"},
       {"ticker": "ELF", "cik": 1600033, "title": "e.l.f. Beauty, Inc."},
       {"ticker": "SPY", "cik": 884394, "title": "SPDR S&P 500 ETF TRUST"},
       {"ticker": "V", "cik": 1403161, "title": "VISA INC."}]
CFG = {**wn.DEFAULTS, "min_baseline_days": 3}
CALM = {"close": 20.0, "ret30": 4.0, "market_cap": 2.5e9}


def resolver():
    return wn.Resolver(UNIVERSE, SEC)


def markets(**over):
    return lambda t: {**CALM, **over.get(t, {})}


# ---------------------------------------------------------------- who is this?

def test_names_normalise_without_suffixes():
    assert wn.norm_name("Playtika Holding Corp.") == "playtika"
    assert wn.norm_name("KRATOS DEFENSE & SECURITY SOLUTIONS, INC.") == "kratos defense and security solutions"
    assert wn.norm_name("AeroVironment, Inc.") == "aerovironment"


def test_resolver_cashtags_brands_and_company_names():
    r = resolver()
    assert r.find("$GME and $gme to the moon, $SPY puts, $YOLO, $ZZZZ") == {"GME"}   # funds / chatter / unknown out
    assert r.find("my YETI cooler finally restocked") == {"YETI"}                    # universe brand in free text
    assert r.find("Target run today") == set()                                       # everyday word: never matched
    assert r.find("Will NVIDIA beat?", sec_names=True) == {"NVDA"}                    # listed name (prediction markets)
    assert r.find("Will NVIDIA beat?") == set()                                       # ... only when asked for
    assert r.find("Visa outage", sec_names=True) == set()                             # common one-word names skipped
    assert r.company("Playtika Ltd.") == "PLTK" and r.company("Kratos Defense & Security Solutions Inc") == "KTOS"
    assert r.company("Hensel Phelps Construction Co") is None
    assert r.cik_ticker[1069258] == "KTOS"


# ---------------------------------------------------------------- 1. social velocity

def test_velocity_needs_history_then_a_300pct_spike_on_enough_authors():
    days = [(TODAY - timedelta(days=i)).isoformat() for i in range(1, 8)]
    hist = {d: 2 for d in days}
    assert wn.velocity("GME", 50, {}, days[:2], TODAY, CFG)["status"] == DATA_MISSING          # warming up
    hit = wn.velocity("GME", 12, hist, days, TODAY, CFG)
    assert hit["status"] == HIT and hit["spike_pct"] == 500 and "2.0/day" in hit["reason"]
    below = wn.velocity("GME", 7, hist, days, TODAY, CFG)                                       # +250%: no
    assert below["status"] == NO_SIGNAL and 0 < below["closeness"] < 1
    tiny = wn.velocity("GME", 4, {}, days, TODAY, CFG)                                          # 0 -> 4 is not a spike
    assert tiny["status"] == NO_SIGNAL and "needs" in tiny["reason"]
    base, n = wn.baseline({days[0]: 6}, days, TODAY, 14)                                        # missing run day = 0
    assert (round(base, 3), n) == (round(6 / 7, 3), 7)


def _posts(n_gme=12, n_yeti=3):
    posts = [{"author": f"reddit:u{i}", "sub": "wallstreetbets", "text": f"$GME squeeze {i}"} for i in range(n_gme)]
    posts += [{"author": f"reddit:b{i}", "sub": "BuyItForLife", "text": "YETI tumbler still going"} for i in range(n_yeti)]
    posts += [{"author": "reddit:u0", "sub": "stocks", "text": "$GME again"}]                  # same author once
    return posts


def test_social_module_fires_on_a_spike_counts_bluesky_and_keeps_history():
    st = {"social_days": [(TODAY - timedelta(days=i)).isoformat() for i in range(1, 5)],
          "mentions": {"GME": {(TODAY - timedelta(days=i)).isoformat(): 2 for i in range(1, 5)},
                       "OLD": {(TODAY - timedelta(days=40)).isoformat(): 9}}}
    asked = []
    bsky = lambda q, days: (asked.append(q) or [{"author": "bsky:a"}, {"author": "bsky:b"}, {"author": "bsky:a"}], None)
    res, errs = wn.social_module(st, resolver(), NOW, CFG, lambda subs, since, pages: (_posts(), ["gaming"]), bsky)
    by = {r["ticker"]: r for r in res}
    assert by["GME"]["status"] == HIT and by["GME"]["mentions_24h"] == 12 and by["GME"]["bluesky_24h"] == 2
    assert "Bluesky 2 authors" in by["GME"]["reason"] and asked == ["$GME"]
    assert by["YETI"]["status"] == NO_SIGNAL                                                     # 3 authors, no history
    assert errs == ["Arctic Shift unavailable: r/gaming"]
    assert st["mentions"]["GME"][TODAY.isoformat()] == 12 and "OLD" not in st["mentions"]       # pruned to 14 days
    assert TODAY.isoformat() in st["social_days"]


def test_social_module_with_every_subreddit_down_records_nothing():
    st = {}
    res, errs = wn.social_module(st, resolver(), NOW, CFG, lambda subs, since, pages: ([], list(subs)), never)
    assert res == [] and len(errs) == 1 and "social_days" not in st or st.get("social_days") == []   # one outage, one entry


def test_reddit_posts_pages_through_arctic_shift_and_skips_deleted_authors():
    calls = []

    def fetch(source, url, params):
        calls.append(params)
        if len(calls) == 1:
            return {"data": [{"author": "a", "title": "t", "selftext": "", "created_utc": 1000 + i} for i in range(100)]}
        return {"data": [{"author": "[deleted]", "title": "x", "created_utc": 5}, {"author": "b", "title": "$GME"}]}
    posts, failed = wn.reddit_posts(["stocks"], NOW - timedelta(hours=24), 3, fetch)
    assert len(posts) == 101 and failed == [] and calls[1]["before"] == 1000
    assert calls[0]["after"] == int((NOW - timedelta(hours=24)).timestamp())


# ---------------------------------------------------------------- 2. charts + prediction markets

APPLE = {"feed": {"entry": [{"im:name": {"label": "Royal Match"}, "im:artist": {"label": "Dream Games"},
                             "id": {"attributes": {"im:id": "1"}}},
                            {"im:name": {"label": "Slotomania"}, "im:artist": {"label": "Playtika Ltd."},
                             "id": {"attributes": {"im:id": "2"}}}]}}


def test_apple_rank_jump_needs_yesterday_and_a_listed_developer():
    entries = wn.parse_apple(APPLE)
    assert [(e["id"], e["rank"], e["developer"]) for e in entries] == [("1", 1, "Dream Games"), ("2", 2, "Playtika Ltd.")]
    st = {}
    assert wn.chart_history(st, "apple_top_grossing", TODAY, {"2": 40}) == {}                 # first day: no baseline
    prev = wn.chart_history(st, "apple_top_grossing", TODAY + timedelta(days=1), {"2": 2})
    jumps = wn.rank_jumps(prev, entries, 20, 201)
    assert [(j["id"], j["prev_rank"], j["jump"]) for j in jumps] == [("1", None, 200), ("2", 40, 38)]
    res = [wn._chart_result(j, "apple", resolver()) for j in jumps]
    assert res[0]["status"] == NO_SIGNAL and "not a listed company" in res[0]["reason"]          # private studio
    assert res[1]["status"] == HIT and res[1]["ticker"] == "PLTK" and "#40 -> #2 (+38)" in res[1]["reason"]


def test_steam_weekly_rank_jump_resolves_the_publisher():
    def get(url, params=None):
        if "GetMostPlayedGames" in url:
            return {"response": {"ranks": [{"rank": 3, "appid": 730, "last_week_rank": 2},
                                           {"rank": 9, "appid": 3240220, "last_week_rank": 41},
                                           {"rank": 12, "appid": 99, "last_week_rank": 0}]}}
        return {"3240220": {"data": {"name": "Mafia: The Old Country", "publishers": ["2K"],
                                     "developers": ["Take-Two Interactive Software, Inc."]}}}
    out = wn.fetch_steam(CFG, get)
    assert [(g["id"], g["jump"]) for g in out] == [("3240220", 32)]
    r = wn._chart_result(out[0], "steam", resolver())
    assert r["ticker"] == "TTWO" and r["status"] == HIT and "#41 -> #9" in r["reason"]


def test_prediction_markets_need_a_15_point_move_on_volume_and_a_listed_name():
    poly = [{"question": "Will NVIDIA be the largest company on Dec 31?", "oneDayPriceChange": 0.18,
             "volume24hr": 250000, "lastTradePrice": 0.62, "slug": "nvda-largest"},
            {"question": "Will NVIDIA beat?", "oneDayPriceChange": 0.05, "volume24hr": 900000},          # small move
            {"question": "Fed cut in December?", "oneDayPriceChange": -0.3, "volume24hr": 1e6},          # no company
            {"question": "Will GameStop buy eBay?", "oneDayPriceChange": 0.4, "volume24hr": 50}]         # no volume
    kalshi = [{"category": "Companies", "title": "GameStop acquisition", "series_ticker": "KXGME",
               "markets": [{"title": "Will GameStop announce an acquisition?", "last_price_dollars": "0.41",
                            "previous_price_dollars": "0.22", "volume_24h_fp": "1500"}]},
              {"category": "Sports", "title": "NVIDIA Bowl", "markets": [{"title": "x", "last_price_dollars": "0.9",
                                                                        "previous_price_dollars": "0.1", "volume_24h_fp": "9e9"}]}]
    fetchers = {"apple": lambda c: [], "steam": lambda c: [], "polymarket": lambda c: poly, "kalshi": lambda c: kalshi}
    res, errs = wn.catalyst_module({}, resolver(), NOW, CFG, fetchers)
    assert errs == []
    assert sorted((r["ticker"], r["source"]) for r in res) == [("GME", "kalshi"), ("NVDA", "polymarket")]
    nv = next(r for r in res if r["ticker"] == "NVDA")
    assert "+18 pts in 24h (now 62%)" in nv["reason"] and nv["url"].endswith("/nvda-largest")


def test_a_chart_source_that_fails_is_reported_not_fatal():
    boom = lambda c: (_ for _ in ()).throw(TimeoutError("x"))
    res, errs = wn.catalyst_module({}, resolver(), NOW, CFG,
                                   {"apple": boom, "steam": lambda c: [], "polymarket": lambda c: [], "kalshi": boom})
    assert res == [] and errs == ["Apple top grossing unavailable (TimeoutError)", "Kalshi unavailable (TimeoutError)"]


# ---------------------------------------------------------------- 3. contracts + 8-Ks

AWARDS = [{"Award ID": "FA8650-27-C-0001", "Recipient Name": "KRATOS UNMANNED AERIAL SYSTEMS INC",
           "Parent Recipient Name": "KRATOS DEFENSE & SECURITY SOLUTIONS, INC.", "Award Amount": 310e6,
           "Awarding Agency": "Department of Defense", "Base Obligation Date": "2026-12-01",
           "Description": "XQ-58 production", "generated_internal_id": "CONT_AWD_X"},
          {"Award ID": "70B01C27F00000003", "Recipient Name": "HENSEL PHELPS CONSTRUCTION CO", "Award Amount": 185e6,
           "Awarding Agency": "Department of Homeland Security"},
          {"Award ID": "N00019-27-C-0002", "Recipient Name": "AeroVironment, Inc.", "Award Amount": 20e6,
           "Awarding Agency": "Department of Defense", "Base Obligation Date": "2026-12-02", "Description": "Switchblade"}]
FILINGS = [{"form": "8-K", "name": "Kratos", "cik": 1069258, "role": "Filer", "accession": "0001-26-1", "filed": "2026-12-07",
            "items": ["1.01", "9.01"], "link": "https://www.sec.gov/x"},
           {"form": "8-K", "name": "AeroVironment", "cik": 1368622, "role": "Filer", "accession": "0001-26-2",
            "filed": "2026-12-07", "items": ["7.01"], "link": "https://www.sec.gov/y"},
           {"form": "8-K", "name": "e.l.f.", "cik": 1600033, "role": "Filer", "accession": "0001-26-3", "items": ["1.01"]},
           {"form": "8-K", "name": "GameStop", "cik": 1326380, "role": "Filer", "accession": "0001-26-4", "items": ["5.02"]}]


def _filing(st, market_fn=markets(), texts=None, revenue=None):
    texts = texts or {"0001-26-1": ELF_8K_TEXT, "0001-26-2": ROUTINE_8K_TEXT}
    revenue = revenue or {"KTOS": 1.2e9, "AVAV": 0.8e9}
    cache = {}
    return wn.filing_module(st, resolver(), NOW, CFG, lambda c: wn.award_rows(AWARDS), lambda c: FILINGS,
                            lambda cik, acc: texts.get(acc, ""), lambda t: revenue.get(t),
                            lambda t: wn.context(t, market_fn, cache, 5))


def test_contract_awards_at_10pct_of_revenue_and_commercial_8ks_fire():
    st = {}
    res, errs = _filing(st)
    by = {(r["source"], r["ticker"]): r for r in res}
    k = by[("usaspending", "KTOS")]
    assert k["status"] == HIT and "= 26% of $1,200M trailing revenue" in k["reason"]          # parent name resolved
    assert by[("usaspending", "AVAV")]["status"] == NO_SIGNAL                                  # 2.5% of revenue
    assert by[("edgar_8k", "KTOS")]["status"] == HIT                                           # commercial catalyst
    assert by[("edgar_8k", "AVAV")]["status"] == NO_SIGNAL and "routine" in by[("edgar_8k", "AVAV")]["reason"]
    assert ("edgar_8k", "ELF") not in by and ("edgar_8k", "GME") not in by                     # universe / item 5.02
    assert "award:70B01C27F00000003" not in st["seen"]                                         # private: retried later
    again, _ = _filing(st)
    assert again == []                                                                         # seen once, never re-read


def test_filing_gates_market_cap_and_run_up():
    res, _ = _filing({}, market_fn=markets(KTOS={"market_cap": 14e9}, AVAV={"ret30": 35.0}))
    reasons = {(r["source"], r["ticker"]): r["reason"] for r in res}
    assert "market cap $14.0B > $10B" in reasons[("usaspending", "KTOS")]
    assert "already ran +35.0% in 30d" in reasons[("edgar_8k", "AVAV")]
    assert all(r["status"] == NO_SIGNAL for r in res)


def test_award_without_revenue_is_data_missing():
    a = wn.award_rows(AWARDS)[0]
    assert wn.award_signal(a, "KTOS", None, CFG)["status"] == DATA_MISSING


# ---------------------------------------------------------------- the run

def _scan(tmp_path, dry_run=False, sent=None, market_fn=markets(), **kw):
    days = [(TODAY - timedelta(days=i)).isoformat() for i in range(1, 5)]
    if not (tmp_path / wn.STATE_FILE).exists():
        store.save({"alerted": {}, "social_days": days, "mentions": {"GME": {d: 2 for d in days}}}, tmp_path / wn.STATE_FILE)
    sent = sent if sent is not None else []
    args = dict(dry_run=dry_run, now=NOW, cfg=CFG, data_dir=tmp_path, companies=UNIVERSE, sec_rows=SEC,
                posts_fn=lambda subs, since, pages: (_posts(), []), bsky=lambda q, d: (None, "no BLUESKY_*"),
                fetchers={"apple": lambda c: [], "steam": lambda c: [], "polymarket": lambda c: [], "kalshi": lambda c: []},
                awards_fn=lambda c: wn.award_rows(AWARDS), filings_fn=lambda c: FILINGS,
                text_fn=lambda cik, acc: {"0001-26-1": ELF_8K_TEXT}.get(acc, ROUTINE_8K_TEXT),
                revenue_fn=lambda t: {"KTOS": 1.2e9, "AVAV": 0.8e9}.get(t), market_fn=market_fn,
                send=lambda t, b: sent.append((t, b)) or 1,
                squeeze_fn=lambda t: {"status": "SQUEEZE_TENSION", "short_pct": 0.22, "short_ratio": 6.4,
                                      "tag": "[SQUEEZE_TENSION: 22% short | 6.4d cover]"} if t == "GME" else
                {"status": "NO_TENSION", "short_pct": 0.03, "short_ratio": 1.1, "tag": None, "reason": "3% short"},
                earnings_fn=lambda t, now: 20)
    args.update(kw)
    return wn.scan(**args), sent


@pytest.mark.proven_edge
def test_scan_alerts_each_type_once_and_writes_a_scorecard_ready_ledger(tmp_path):
    out, sent = _scan(tmp_path)
    s = out["summary"]
    assert sorted(s["new"]) == ["WIDENET_FILING:KTOS", "WIDENET_SOCIAL:GME"] and s["pushes_sent"] == 2
    titles = sorted(t for t, _ in sent)
    assert titles == ["[PRE-JUMP | WIDENET_FILING] KTOS",
                      "[PRE-JUMP | WIDENET_SOCIAL] GME [SQUEEZE_TENSION: 22% short | 6.4d cover]"]
    body = dict(sent)["[PRE-JUMP | WIDENET_FILING] KTOS"]
    assert "Department of Defense award" in body and "30-day return +4.0% (not yet priced in)" in body
    assert "PRE_EARNINGS_WINDOW" in body
    header, rows = csvlog.read(tmp_path / wn.LEDGER_FILE)
    assert header[:len(wn.LEDGER_FIELDS)] == wn.LEDGER_FIELDS
    gme = next(r for r in rows if r["ticker"] == "GME")
    assert (gme["type"], gme["engine"], gme["entry_price"], gme["short_float"], gme["days_to_cover"]) == \
        ("WIDENET_SOCIAL", "WIDENET", "20.0", "0.22", "6.4")
    assert gme["alert_utc"] == "2026-12-07T14:15+00:00" and gme["date"] == "2026-12-07"
    st = json.loads((tmp_path / wn.STATE_FILE).read_text(encoding="utf-8"))
    assert set(st["alerted"]) == {"WIDENET_FILING:KTOS", "WIDENET_SOCIAL:GME"} and st["last_run"]["pushes_sent"] == 2
    again, sent2 = _scan(tmp_path)                                                    # 14-day dedupe
    assert again["summary"]["new"] == [] and sent2 == []


@pytest.mark.proven_edge
def test_scan_dry_run_prints_and_writes_nothing(tmp_path, capsys):
    store.save({"alerted": {}}, tmp_path / wn.STATE_FILE)
    before = (tmp_path / wn.STATE_FILE).read_text(encoding="utf-8")
    out, sent = _scan(tmp_path, dry_run=True, send=never)
    assert sent == [] and out["summary"]["pushes_sent"] == 0
    assert (tmp_path / wn.STATE_FILE).read_text(encoding="utf-8") == before
    assert not (tmp_path / wn.LEDGER_FILE).exists()
    assert "[dry-run] would push: [PRE-JUMP | WIDENET_FILING] KTOS" in capsys.readouterr().out


def test_scan_blocks_names_that_already_ran(tmp_path):
    out, sent = _scan(tmp_path, market_fn=markets(GME={"ret30": 48.0}))
    gme = next(r for r in out["results"] if r["ticker"] == "GME" and r["type"] == wn.SOCIAL)
    assert gme["status"] == NO_SIGNAL and "already ran +48.0% in 30d" in gme["reason"]
    assert out["summary"]["new"] == ["WIDENET_FILING:KTOS"]


def test_one_module_crashing_never_stops_the_others(tmp_path):
    def broken(subs, since, pages):
        raise RuntimeError("boom")
    out, sent = _scan(tmp_path, posts_fn=broken)
    assert out["summary"]["modules"]["social"]["errors"] == ["social module failed (RuntimeError)"]
    assert out["summary"]["new"] == ["WIDENET_FILING:KTOS"]


# ---------------------------------------------------------------- confluence / scorecard / heartbeat

def test_widenet_plus_insider_is_a_pre_jump_pair_without_a_new_confluence_column(tmp_path):
    day = NOW.date() - timedelta(days=1)
    store.append_ledger([{"date": day.isoformat(), "run_utc": "x", "ticker": "KTOS", "type": "WIDENET_FILING",
                          "engine": "WIDENET", "signal_detail": "$310.0M award = 26% of revenue", "alerted": True}],
                        tmp_path / wn.LEDGER_FILE, wn.LEDGER_FIELDS)
    store.append_ledger([{"date": day.isoformat(), "run_utc": "x", "ticker": "KTOS", "type": "INSIDER_CLUSTER",
                          "insider_count": 2, "total_usd": 150000, "alerted": True}],
                        store.ledger_path(store.INSIDER, tmp_path))
    sent = []
    out = confluence.run(now=NOW, data_dir=tmp_path, cfg={}, send=lambda t, b: sent.append((t, b)) or 1,
                         earnings_fn=lambda t, n: None)
    assert [o["label"] for o in out["overlaps"]] == ["PRE_JUMP_PAIR"]
    assert sent[0][0].startswith("[CONFLUENCE | PRE_JUMP_PAIR] KTOS")
    assert "[PRE-JUMP | WIDENET]" in sent[0][1] and "WIDENET_FILING: $310.0M award" in sent[0][1]
    header, rows = csvlog.read(confluence.ledger_path(tmp_path))
    assert header[:len(confluence.LEDGER_FIELDS)] == confluence.LEDGER_FIELDS and "widenet_date" not in header
    assert rows[0]["scanners"] == "INSIDER_CLUSTER+WIDENET" and "WIDENET: WIDENET_FILING" in rows[0]["summary"]
    assert confluence.label({"PEAD", "WIDENET"}) == "2/7"
    assert confluence.label({"COMMERCE", "INSIDER_CLUSTER"}) == "PRE_JUMP_DOUBLE"            # older labels unchanged
    assert confluence.label({"PEAD", "MATERIAL_8K"}) == "2/6"


def test_scorecard_scores_the_widenet_ledger(tmp_path):
    assert ("WIDENET", "widenet_ledger.csv", "date") in scorecard.LEDGERS
    store.append_ledger([{"date": "2026-12-01", "alert_utc": "2026-12-01T14:15+00:00", "ticker": "KTOS",
                          "type": "WIDENET_FILING", "engine": "WIDENET", "alerted": True}],
                        tmp_path / wn.LEDGER_FILE, wn.LEDGER_FIELDS)
    days = [date(2026, 12, 1) + timedelta(days=i) for i in range(6) if (date(2026, 12, 1) + timedelta(days=i)).weekday() < 5]
    bars = {"KTOS": [(d, 10.0, 11.0, 9.0, 10.0 + i) for i, d in enumerate(days)]}
    out = scorecard.run(now=datetime(2026, 12, 7, 22, 45, tzinfo=timezone.utc), data_dir=tmp_path,
                        fetch=lambda t, s: {k: v for k, v in bars.items() if k in t})
    row = csvlog.read(tmp_path / wn.LEDGER_FILE)[1][0]
    assert row["price_0d"] == "10.0" and row["ret_1d_pct"] == "10.0"                         # entered at the 12-01 close
    assert any(l["scanner"] == "WIDENET" for l in out["summary"])


def test_heartbeat_lists_widenet_and_its_near_misses():
    assert "WIDENET" in heartbeat.ENGINES and heartbeat.LEDGER["WIDENET"] == ("widenet_ledger.csv", "date")
    near = heartbeat.widenet_near([{"ticker": "GME", "type": wn.SOCIAL, "status": NO_SIGNAL, "closeness": 0.8,
                                    "reason": "7 authors vs 2.0/day"},
                                   {"ticker": "X", "type": wn.SOCIAL, "status": HIT, "closeness": 1.0, "reason": "hit"}])
    assert [(n["ticker"], n["score"]) for n in near] == [("GME", 0.76)]
    assert timing.prefix(wn.CATALYST) == "[PRE-JUMP | WIDENET_CATALYST]"


def test_no_serpapi_and_no_schedule_trigger():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    src = (root / "scanner" / "wide_net.py").read_text(encoding="utf-8")
    assert "import serpapi" not in src and "serpapi." not in src and "SERPAPI_KEY" not in src  # never spends credits
    import yaml
    text = (root / ".github" / "workflows" / "widenet.yml").read_text(encoding="utf-8")
    wf = yaml.safe_load(text)
    assert set(wf.get("on", wf.get(True))) == {"workflow_dispatch"} and "cron:" not in text   # clock.yml only
    assert wf["jobs"]["widenet"]["steps"][-1]["uses"] == "./.github/actions/commit-data"      # merge3 + retry


# ---------------------------------------------------------------- precision (cases seen on the first live dry run)

def test_lowercase_words_and_odd_share_classes_are_not_companies():
    r = wn.Resolver(UNIVERSE + [{"ticker": "POST", "name": "Post Holdings", "brands": ["Post"]}],
                    SEC + [{"ticker": "TDSPRV", "cik": 1051512, "title": "TELEPHONE & DATA SYSTEMS INC"},
                           {"ticker": "TSLA", "cik": 1318605, "title": "Tesla, Inc."}])
    assert r.find("Will Elon Musk post 300-319 tweets?", sec_names=True, proper=True) == set()   # a verb, not POST
    assert r.find("Post Holdings to buy a cereal maker?", sec_names=True, proper=True) == {"POST"}
    assert r.find("Will Tesla deliver 500k?", sec_names=True, proper=True) == {"TSLA"}
    assert r.find("Will GameStop buy eBay?", sec_names=True, proper=True) == {"GME"}            # mixed case is fine
    assert "TDSPRV" not in r.sec and r.company("Telephone and Data Systems") is None


def test_near_resolved_prediction_markets_are_deadline_decay_not_news():
    poly = [{"question": "Tesla and SpaceX merger officially announced by December 31?", "oneDayPriceChange": -0.38,
             "volume24hr": 5e5, "lastTradePrice": 0.03, "slug": "x"},
            {"question": "Will Tesla deliver 500k?", "oneDayPriceChange": 0.2, "volume24hr": 5e5, "lastTradePrice": 0.55}]
    assert [m["question"] for m in wn.prob_shift_polymarket(poly, CFG)] == ["Will Tesla deliver 500k?"]
    k = [{"category": "Companies", "title": "t", "markets": [{"title": "m", "last_price_dollars": "0.99",
                                                             "previous_price_dollars": "0.60", "volume_24h_fp": "500"}]}]
    assert wn.prob_shift_kalshi(k, CFG) == []


def test_8k_needs_a_commercial_agreement_under_1_01_or_raised_guidance():
    pad = " x" * 120
    assert wn.classify_filing(ELF_8K_TEXT, ["1.01"])["status"] == HIT                                   # distribution agreement
    lp = "Item 1.01. The Partnership entered into the Amended and Restated Limited Partnership Agreement." + pad
    assert wn.classify_filing(lp, ["1.01"])["status"] == NO_SIGNAL                                       # entity paperwork
    pr = "Item 7.01 Regulation FD. The Company issued a press release: Rigetti partnering with a lab." + pad
    v = wn.classify_filing(pr, ["7.01"])
    assert v["status"] == NO_SIGNAL and v["near"] and "partnering with" in v["reason"]                  # 7.01 PR, no raise
    g = "Item 7.01. Centrus Energy Corp Raises Full Year 2026 Revenue Guidance to $450 million." + pad
    assert wn.classify_filing(g, ["7.01"]) == {"status": HIT, "catalyst": "Raises Full Year 2026 Revenue Guidance"}
    assert wn.classify_filing(ROUTINE_8K_TEXT, ["1.01"])["reason"].startswith("routine 8-K")
    assert wn.classify_filing("short", ["1.01"])["status"] == DATA_MISSING


def test_only_the_8k_and_its_press_releases_are_read_never_contract_boilerplate():
    raw = ("<SEC-DOCUMENT><DOCUMENT><TYPE>8-K<TEXT><html>Item 1.01 Entry into a Material Definitive Agreement. "
           "The Company agreed to sell its Permian assets for $1.2 billion.</html></TEXT></DOCUMENT>"
           "<DOCUMENT><TYPE>EX-2.1<TEXT>(xii) any Existing Contract that constitutes a joint development agreement, "
           "partnership agreement, supply agreement, joint venture agreement</TEXT></DOCUMENT>"
           "<DOCUMENT><TYPE>EX-99.1<TEXT><p>SM Energy &amp; partner to close in Q1.</p></TEXT></DOCUMENT></SEC-DOCUMENT>")
    body = wn.filing_body(raw)
    assert "Permian" in body and "SM Energy & partner" in body and "supply agreement" not in body
    assert wn.classify_filing(body + " x" * 120, ["1.01"])["status"] == NO_SIGNAL                     # an asset sale
    assert wn.filing_body("plain <b>text</b>") == "plain  text "                                     # no documents: all


@pytest.mark.proven_edge
def test_rvol_and_13d_modules_alert_through_widenet_and_the_poller_window_skips_edgar(tmp_path):
    rvol_hit = {"ticker": "QUIET", "type": wn.RVOL, "source": "yahoo_screener_us", "status": "HIT",
                "reason": "+6.0% on 4.1x 20-day volume, last $12.00, 1 headline(s) in 48h (quiet news)",
                "market": {"close": 12.0, "ret30": 2.0, "market_cap": None}}
    own_hit = {"ticker": "LEVR", "type": wn.OWN_13D, "source": "edgar_13d", "status": "HIT", "url": "https://sec/x",
               "reason": "New activist 13D by Lever Capital LP: \"... to unlock shareholder value\"",
               "market": {"close": 30.0, "ret30": 5.0, "market_cap": None}}
    out, sent = _scan(tmp_path, extra_modules={"rvol": lambda: ([rvol_hit], []), "ownership": lambda: ([own_hit], [])})
    assert {"WIDENET_RVOL:QUIET", "WIDENET_13D:LEVR"} <= set(out["summary"]["new"])
    assert out["summary"]["modules"]["rvol"]["hits"] == 1 and out["summary"]["modules"]["ownership"]["hits"] == 1
    titles = [t for t, _ in sent]
    assert any(t.startswith("[PRE-JUMP | WIDENET_RVOL] QUIET") for t in titles)
    assert any(t.startswith("[PRE-JUMP | WIDENET_13D] LEVR") for t in titles)
    rows = {r["ticker"]: r for r in store.read_ledger(tmp_path / wn.LEDGER_FILE)}
    assert rows["QUIET"]["type"] == "WIDENET_RVOL" and rows["LEVR"]["type"] == "WIDENET_13D"
    # weekdays 14:00-22:30 UTC the warm-loop poller owns EDGAR: the 2-hourly job skips the 8-K feed and 13D/13G
    assert wn.in_poller_window(datetime(2026, 12, 7, 14, 15, tzinfo=timezone.utc))
    assert not wn.in_poller_window(datetime(2026, 12, 7, 22, 30, tzinfo=timezone.utc))
    assert not wn.in_poller_window(datetime(2026, 12, 6, 16, 15, tzinfo=timezone.utc))   # Sunday
