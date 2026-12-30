/* Catalyst scanners for the dashboard (index.html, "Catalysts" tab).

Reads the files the scanners already commit under data/ (GitHub Pages rebuilds on every data
commit, so this is as fresh as the last run): each scanner's state file for its last run, and
the six paper ledgers for alerts and forward returns. Nothing here is written anywhere.

The scorecard maths mirrors scanner/scorecard.py summarize() (tests/test_catalysts_page.py runs
this file in Node and checks the two agree on the same ledger rows). A file that is missing
(a scanner that has never alerted has no ledger yet) is simply empty, never an error.

No 404s for files that do not exist yet: load() first reads assets/data-files.json, which GitHub
Pages (Jekyll) builds on every deploy from the files actually under data/, and only asks for files
on that list. If the list cannot be read (opened without Jekyll, or it looks wrong) every file is
tried as before, and a missing one is still just empty. */
(function (root) {
  "use strict";

  // key = scanner/scorecard.py LEDGERS name
  const SCANNERS = [
    { key: "COMMERCE", name: "Commerce", ledger: "paper_ledger.csv", date: "entry_date" },
    { key: "INSIDER", name: "Insider buying", ledger: "insider_ledger.csv", date: "date",
      state: "insider_state.json", workflow: "catalyst-scan.yml" },
    { key: "PEAD", name: "Earnings drift (PEAD)", ledger: "pead_ledger.csv", date: "date",
      state: "pead_state.json", workflow: "catalyst-scan.yml" },
    { key: "UK_RNS", name: "UK RNS", ledger: "uk_rns_ledger.csv", date: "date",
      state: "uk_rns_state.json", workflow: "uk-rns-watch.yml" },
    { key: "OPTIONS", name: "Options flow", ledger: "options_ledger.csv", date: "date",
      state: "options_state.json", workflow: "options-watch.yml" },
    { key: "MATERIAL_8K", name: "Material 8-K", ledger: "material_8k_ledger.csv", date: "date",
      state: "material_8k_state.json", workflow: "fast-catalyst-watch.yml" },
    { key: "WIDENET", name: "Wide-Net discovery", ledger: "widenet_ledger.csv", date: "date",
      state: "widenet_state.json", workflow: "widenet.yml" },
    { key: "INDEX_INCLUSION", name: "Index inclusion", ledger: "index_inclusion_ledger.csv", date: "date",
      state: "index_inclusion_state.json", workflow: "index-inclusion-watch.yml" },
    { key: "CONFLUENCE", name: "Confluence", ledger: "confluence_ledger.csv", date: "date" },
  ];
  const WINDOW_END = "2027-01-06"; // = scanner/scorecard.py WINDOW_END
  const HORIZONS = [1, 5, 10, 20];

  // RFC 4180 CSV (quoted fields, "" escapes, commas / newlines inside quotes) -> [{header: value}]
  function parseCSV(text) {
    const recs = [];
    let row = [], field = "", q = false, i = 0;
    const s = String(text || "").replace(/^﻿/, "");
    while (i < s.length) {
      const c = s[i];
      if (q) {
        if (c === '"') {
          if (s[i + 1] === '"') { field += '"'; i++; } else q = false;
        } else field += c;
      } else if (c === '"') q = true;
      else if (c === ",") { row.push(field); field = ""; }
      else if (c === "\n" || c === "\r") {
        if (c === "\r" && s[i + 1] === "\n") i++;
        row.push(field); recs.push(row); row = []; field = "";
      } else field += c;
      i++;
    }
    if (field !== "" || row.length) { row.push(field); recs.push(row); }
    const rows = recs.filter(r => !(r.length === 1 && r[0] === ""));
    if (!rows.length) return [];
    const header = rows[0];
    return rows.slice(1).map(r => Object.fromEntries(header.map((h, j) => [h, r[j] ?? ""])));
  }

  // = scorecard._f_any: a number, or null for blank / non-numeric / NaN
  function num(x) {
    if (x == null || String(x).trim() === "") return null;
    const v = Number(x);
    return Number.isNaN(v) ? null : v;
  }
  // like Python's round(x, d): on the binary value, exact halves to even
  const round = (x, d) => {
    const f = 10 ** d, y = x * f;
    return (Math.abs(y % 1) === 0.5 ? 2 * Math.round(y / 2) : Math.round(y)) / f;
  };

  // like Python 3.12+ sum() over floats: Neumaier compensated summation
  function fsum(xs) {
    let s = 0, c = 0;
    for (const x of xs) {
      const t = s + x;
      c += Math.abs(s) >= Math.abs(x) ? (s - t) + x : (x - t) + s;
      s = t;
    }
    return c && Number.isFinite(c) ? s + c : s;
  }

  function bestRet(r) {
    for (const n of [...HORIZONS].reverse()) {
      const v = num(r[`ret_${n}d_pct`]);
      if (v != null) return [v, n];
    }
    return null;
  }

  // = scorecard.summarize: one scanner's scorecard line; best / worst = [ret, horizon, ticker]
  const modeOf = r => String(r.trade_mode || "").trim().toUpperCase();
  // index-inclusion rows found after the fact (BACKFILL) and date-change notes are records, not alerts
  const isRecord = r => modeOf(r) === "BACKFILL" || String(r.type || "").endsWith("_UPDATE");
  function summarize(name, rows) {
    rows = rows.filter(r => !isRecord(r));
    const vals = n => rows.map(r => num(r[`ret_${n}d_pct`])).filter(v => v != null);
    const avg = n => { const xs = vals(n); return xs.length ? round(fsum(xs) / xs.length, 2) : null; };
    const r5 = vals(5);
    const ranked = rows.map(r => { const b = bestRet(r); return b && [b[0], b[1], r.ticker]; })
      .filter(Boolean).sort((a, b) => a[0] - b[0]);
    return {
      scanner: name, alerts: rows.length, scored_5d: r5.length,
      win_rate_pct: r5.length ? round(100 * r5.filter(v => v > 0).length / r5.length, 1) : null,
      avg_5d: avg(5), avg_10d: avg(10), avg_20d: avg(20),
      best: ranked.length ? ranked[ranked.length - 1] : null, worst: ranked.length ? ranked[0] : null,
    };
  }

  // = scorecard.verdict: the Scoreboard Verdict (friction-adjusted hit rates, expectancy, £1,000/alert P&L)
  const FRICTION_PCT = { US: 0.15, UK: 0.60 }, STAKE_GBP = 1000, MIN_SCORED = 5, EDGE_PCT = 0.5;
  const ENGINE_NAME = { OPTIONS: "OPTIONS_SWEEP" };
  const friction = t => FRICTION_PCT[String(t || "").toUpperCase().endsWith(".L") ? "UK" : "US"];
  function netRet(r, n) { const v = num(r[`ret_${n}d_pct`]); return v == null ? null : v - friction(r.ticker); }
  const isInclusion = r => r.type === "INDEX_INCLUSION";  // exits at its effective-date close (scorecard.score_inclusion)
  function tradeRet(r) { if (isInclusion(r)) return num(r.net_inclusion_pct); const v = netRet(r, 20); return v != null ? v : netRet(r, 5); }
  function verdictBadge(scored, exp) {
    if (scored < MIN_SCORED || exp == null) return "TESTING";
    if (exp > EDGE_PCT) return "PROVEN EDGE";
    return exp < 0 ? "NO EDGE" : "TESTING";
  }
  // = scorecard.trade_rows: no trade_mode WATCH row (Wide-Net confluence-only), one per ticker + alert
  // date (the earliest run_utc of a duplicate group stands); returned in the rows' own order
  const DATE_COL = { COMMERCE: "entry_date" };
  function tradeRows(rows, dateCol = "date") {
    const live = (rows || []).map((r, i) => [i, r]).filter(([, r]) => !["WATCH", "BACKFILL"].includes(modeOf(r)));
    const first = new Map();
    for (const [i, r] of live) {
      const t = String(r.ticker || "").trim().toUpperCase(), d = String(r[dateCol] || "").trim().slice(0, 10);
      const k = t && d ? `${t}|${d}` : `#${i}`, cur = first.get(k), ru = String(r.run_utc || "");
      if (!cur || ru < String(cur[1].run_utc || "") || (ru === String(cur[1].run_utc || "") && i < cur[0])) first.set(k, [i, r]);
    }
    const keep = new Set([...first.values()].map(([i]) => i));
    return live.filter(([i]) => keep.has(i)).map(([, r]) => r);
  }
  function verdict(name, rows) {
    rows = tradeRows(rows, DATE_COL[name] || "date");
    const rate = xs => xs.length ? round(100 * xs.filter(v => v > 0).length / xs.length, 1) : null;
    const mean = xs => xs.length ? round(fsum(xs) / xs.length, 2) : null;
    const keep = xs => xs.filter(v => v != null);
    const n5 = keep(rows.map(r => netRet(r, 5))), n20 = keep(rows.map(r => netRet(r, 20)));
    const trades = keep(rows.map(tradeRet));
    const wins = trades.filter(v => v > 0), losses = trades.filter(v => v <= 0);
    const exp = mean(trades);
    return { engine: ENGINE_NAME[name] || name, alerts: rows.length, scored: trades.length,
             open: rows.length - trades.length, scored_20d: n20.length, wins: wins.length,
             hit_5d_pct: rate(n5), hit_20d_pct: rate(n20), avg_win_pct: mean(wins), avg_loss_pct: mean(losses),
             expectancy_pct: exp, pnl_gbp: round(fsum(trades.map(v => STAKE_GBP * v / 100)), 2),
             verdict: verdictBadge(trades.length, exp) };
  }

  // = scorecard.markdown's "day N of 30"
  function windowDay(today) {
    const end = Date.parse(WINDOW_END + "T00:00:00Z"), t = Date.parse(today.slice(0, 10) + "T00:00:00Z");
    const start = end - 30 * 864e5;
    return Math.min(Math.max(Math.round((t - start) / 864e5), 0), 30);
  }

  // last_run counts are ints in some state files and lists in others
  const count = x => Array.isArray(x) ? x.length : (x == null ? null : Number(x));

  function lastRun(state) {
    const L = (state || {}).last_run;
    if (!L) return null;
    return { run_utc: L.run_utc || null, tickers: count(L.tickers), hits: count(L.hits),
             data_missing: count(L.data_missing), dry_run: !!L.dry_run,
             pushes_sent: L.pushes_sent ?? null };
  }

  // newest first by the ledger's date column, then by run time
  function newestFirst(rows, dateCol) {
    return [...rows].sort((a, b) => String(b[dateCol] || "").localeCompare(String(a[dateCol] || "")) ||
                                    String(b.run_utc || "").localeCompare(String(a.run_utc || "")));
  }

  // ---- System heartbeat (data/heartbeat.json, written by scanner/heartbeat.py) ----
  // engine key -> [display name, ledger scanner key whose rows are its signals to date]
  const ENGINES = [["COMMERCE", "Commerce", "COMMERCE"], ["INSIDER", "Insider buying", "INSIDER"],
    ["UK_RNS", "UK RNS", "UK_RNS"], ["OPTIONS_SWEEP", "Options sweep", "OPTIONS"], ["PEAD", "Earnings drift (PEAD)", "PEAD"],
    ["MATERIAL_8K", "Material 8-K", "MATERIAL_8K"], ["WIDENET", "Wide-Net discovery", "WIDENET"],
    ["INDEX_INCLUSION", "Index inclusion", "INDEX_INCLUSION"], ["CONFLUENCE", "Confluence", "CONFLUENCE"], ["SCORECARD", "Scorecard", null]];

  function engineStatus(e) {
    if (!e || !e.run_utc) return "NO_RUN";
    if (Number(e.error) > 0) return "ERROR";
    if (Number(e.warn) > 0) return "WARN";
    return "OK";
  }

  // one row per engine: last run, tickers, warn / error, signals logged to date (ledger rows;
  // the scorecard's = ledger rows with an entry price filled in)
  function heartbeatRows(hb, scanners) {
    const eng = (hb && hb.engines) || {};
    const rows = key => ((scanners || []).find(s => s.key === key) || { rows: [] }).rows;
    return ENGINES.map(([key, name, ledger]) => {
      const e = eng[key] || null;
      const total = ledger ? rows(ledger).filter(r => !isRecord(r)).length
        : (scanners || []).reduce((n, s) => n + s.rows.filter(r => num(r.price_0d) != null).length, 0);
      return { engine: key, name, status: engineStatus(e), run_utc: e ? e.run_utc || null : null,
               tickers: e ? count(e.tickers) : null, hits: e ? count(e.hits) : null,
               data_missing: e ? count(e.data_missing) : null, warn: e ? Number(e.warn) || 0 : null,
               error: e ? Number(e.error) || 0 : null, total_signals: total, note: e ? e.note || "" : "" };
    });
  }

  // every engine's near-misses, closest to firing first
  function nearMisses(hb, n = 10) {
    const eng = (hb && hb.engines) || {};
    const all = [];
    for (const [key, name] of ENGINES) {
      for (const m of ((eng[key] || {}).near_misses || [])) {
        const score = num(m.score);
        if (m && m.ticker && score != null) all.push({ engine: key, name, ticker: m.ticker, score, detail: m.detail || "",
                                                       run_utc: (eng[key] || {}).run_utc || null });
      }
    }
    return all.sort((a, b) => b.score - a.score || String(b.run_utc).localeCompare(String(a.run_utc))).slice(0, n);
  }

  // assets/data-files.json -> Set of file names under data/, or null when unknown (then try every
  // file). Raw Liquid (no Jekyll) is not JSON; a list without site.json (always committed) is not trusted.
  async function dataFiles(url, fetchFn) {
    if (!url) return null;
    try {
      const res = await fetchFn(`${url}?t=${Date.now()}`, { cache: "no-store" });
      if (!res.ok) return null;
      const files = ((await res.json()) || {}).files;
      if (!Array.isArray(files)) return null;
      const names = new Set(files.filter(f => typeof f === "string" && f));
      return names.has("site.json") ? names : null;
    } catch (e) {
      return null;
    }
  }

  async function load(base, fetchFn, manifestUrl) {
    const present = await dataFiles(manifestUrl, fetchFn);
    const get = async (file, kind) => {
      if (present && !present.has(file)) return null;  // not created yet: do not ask (no 404)
      try {
        const res = await fetchFn(`${base}${file}?t=${Date.now()}`, { cache: "no-store" });
        if (!res.ok) return null;
        return kind === "json" ? await res.json() : await res.text();
      } catch (e) {
        return null;
      }
    };
    const scanners = await Promise.all(SCANNERS.map(async s => {
      const [csv, state] = await Promise.all([get(s.ledger, "text"), s.state ? get(s.state, "json") : null]);
      const rows = newestFirst(parseCSV(csv), s.date);
      return { ...s, rows, last_run: lastRun(state), ledger_found: csv != null };
    }));
    const [heartbeat, marks, openTradesDoc, learningsDoc, alphaDoc, alphaBtDoc, revisionsDoc, sizesDoc] =
      await Promise.all([get("heartbeat.json", "json"), get("scorecard_marks.json", "json"), get("open_trades.json", "json"),
        get("learnings.json", "json"), get("alpha_portfolio.json", "json"), get("alpha_backtest.json", "json"),
        get("revisions_state.json", "json"), get("position_sizes.json", "json")]);
    return { scanners, summary: scanners.map(s => summarize(s.key, s.rows)),
             verdicts: scanners.map(s => verdict(s.key, s.rows)), heartbeat, marks: (marks && marks.marks) || [],
             openTrades: openTradesDoc || null, learnings: learningsDoc || null, alpha: alphaDoc || null,
             alphaBacktest: alphaBtDoc || null, revisions: revisionsDoc || null, sizes: sizesDoc || null,
             data_files: present ? [...present].sort() : null };
  }

  // ---- Cross-sectional alpha engine: data/alpha_portfolio.json + alpha_backtest.json (scanner/quant/alpha_model.py, portfolio_engine.py) ----
  function alphaView(doc) {
    if (!doc || !Array.isArray(doc.holdings)) return { empty: true, holdings: [] };
    return { empty: !doc.holdings.length, run_utc: doc.run_utc || null, rebalanced: doc.rebalanced_utc || null, next: doc.next_rebalance || null,
             scored: num(doc.scored), qualified: num(doc.qualified), universe: num(doc.universe), invested: num(doc.invested_pct),
             account: num(doc.account_gbp), alpha_min: num(doc.alpha_min), coverage: doc.coverage || {}, marked: doc.marked_utc || doc.run_utc || null,
             holdings: doc.holdings.map(h => ({ ticker: h.ticker, sector: h.sector || null, alpha: num(h.alpha_score), zm: num(h.z_resid_mom),
               zs: num(h.z_sue), za: num(h.z_accruals), weight: num(h.weight_pct), gbp: num(h.gbp), idio: num(h.idio_vol_pct),
               ret: num(h.return_pct), since: h.entry_date || null, index: h.index || null, catalysts: h.catalysts || [] })) };
  }
  function alphaBacktestView(doc) {
    if (!doc || doc.cagr_pct == null) return null;
    const t = (doc.periods || {}).test_2024_2026 || {};
    return { start: doc.start || null, end: doc.end || null, cagr: num(doc.cagr_pct), excess: num(doc.excess_alpha_pct),
             ir: num(doc.information_ratio), sortino: num(doc.sortino), mdd: num(doc.max_drawdown_pct), turnover: num(doc.monthly_turnover_pct),
             bench_cagr: num((doc.benchmark || {}).cagr_pct), bench_mdd: num((doc.benchmark || {}).max_drawdown_pct),
             invested: num(doc.avg_invested_pct), held: num(doc.avg_held), ew_cagr: num((doc.equal_weight_universe || {}).cagr_pct),
             oos: { cagr: num(t.cagr_pct), excess: num(t.excess_alpha_pct), ir: num(t.information_ratio) } };
  }
  // ---- Primary alpha catalyst engines (scanner/quant/position_sizer.py PRIMARY_ENGINES): their live vs-benchmark alpha ----
  const PRIMARY = ["COMMERCE", "MATERIAL_8K"], DISABLED = ["WIDENET", "OPTIONS_SWEEP"];
  const isPrimary = e => PRIMARY.includes(ENGINE_NAME[e] || e), isDisabled = e => DISABLED.includes(ENGINE_NAME[e] || e);
  function primaryView(openTradesDoc, sizesDoc) {
    const names = (sizesDoc && sizesDoc.primary_engines) || PRIMARY, a = (openTradesDoc && openTradesDoc.alpha_vs_benchmark) || {};
    return names.map(e => { const s = (a.scored || {})[e] || {}, o = (a.open || {})[e] || {};
      return { engine: e, trades: s.trades || 0, alpha: num(s.alpha_pct), net: num(s.net_pct), bench: num(s.bench_pct), beat: num(s.beat_pct),
               open_trades: o.trades || 0, open_alpha: num(o.alpha_pct) }; });
  }
  // ---- vs-benchmark alpha of the catalyst engines: data/open_trades.json alpha_vs_benchmark (scanner/scorecard.py) ----
  function benchAlphaView(doc) {
    const a = doc && doc.alpha_vs_benchmark;
    if (!a) return null;
    const rows = k => Object.entries(a[k] || {}).filter(([e]) => e !== "ALL").map(([e, v]) => ({ engine: e, trades: v.trades, net: num(v.net_pct),
      bench: num(v.bench_pct), alpha: num(v.alpha_pct), beat: num(v.beat_pct) }));
    return { scored: rows("scored"), open: rows("open"), all: (a.scored || {}).ALL || null, all_open: (a.open || {}).ALL || null,
             silent: doc.silent_engines || [] };
  }
  // data/learnings.json index_inclusion: closed index-addition trades by tier, forward (live) and backfill apart
  function indexTierView(doc) {
    const ix = (doc && doc.index_inclusion) || {};
    const rows = k => Object.entries(ix[k] || {}).flatMap(([name, m]) => Object.entries(m).map(([mode, v]) => ({ name, mode, trades: v.trades,
      win: num(v.win_pct), net: num(v.net_pct), bench: num(v.bench_pct), alpha: num(v.alpha_pct), beat: num(v.beat_pct), auction: num(v.auction_net_pct) })))
      .sort((a, b) => (b.mode === "live") - (a.mode === "live") || (b.alpha ?? -Infinity) - (a.alpha ?? -Infinity));
    return { tiers: rows("tiers"), indexes: rows("indexes") };
  }
  function revisionsView(doc) {
    const s = (doc && doc.last_run) || null;
    return { hits: ((s && s.top) || []).map(h => ({ ticker: h.ticker, breadth: num(h.breadth_pct), up: num(h.up_30d),
      down: num(h.down_30d), runup: num(h.runup_30d_pct) })), run_utc: (s && s.run_utc) || null };
  }
  // the recommended size of one signal (data/position_sizes.json): its engine's row, else the ticker's
  // largest, else the engine's default for that market (a row too old to be listed still shows a £ size)
  function sizeFor(doc, ticker, engine) {
    if (!doc || !ticker) return null;
    const eng = ENGINE_NAME[engine] || engine;
    const r = (doc.signals || []).find(x => x.ticker === ticker && x.engine === eng) || (doc.by_ticker || {})[ticker];
    if (r) return { gbp: num(r.gbp), verdict: r.verdict, basis: r.basis || "", atr: num(r.atr_pct), reason: r.zero_reason || zeroReason(r.basis), est: false };
    const m = /\.L$/i.test(ticker) ? "UK" : "US", d = ((doc.defaults || {})[m] || {})[eng];
    return d == null ? null : { gbp: num(d), verdict: ((doc.engines || {})[eng] || {}).verdict || null, basis: "engine default (not sized yet)",
      atr: null, reason: ((doc.default_reasons || {})[m] || {})[eng] || null, est: true };
  }
  // why a size is £0, from the sizer's basis text when the file predates zero_reason
  function zeroReason(basis) {
    const b = String(basis || "");
    if (/^DISABLED/.test(b)) return "DISABLED";
    if (/^QUARANTINED/.test(b)) return "QUARANTINED";
    if (/^NO EDGE/.test(b)) return "NO EDGE";
    const g = b.match(/^(BEAR|CAUTION) regime/);
    if (g) return `${g[1]} REGIME`;
    return /Kelly <= 0/.test(b) ? "KELLY <= 0" : null;
  }
  function breakerView(doc) {
    const b = doc && doc.breaker;
    return b ? { active: !!b.active, dd: num(b.drawdown_pct), equity: num(b.equity_gbp), mult: num(b.multiplier) } : null;
  }

  // ---- Post-Adaptation Cohort (scorecard.cohort / cohort_line): alerts dated after ADAPTED_ON, all engines but
  // CONFLUENCE (its trades repeat its sources'), scored exactly as the Scoreboard Verdict scores them ----
  const ADAPTED_ON = "2026-12-16";
  function cohort(scanners, since) {
    since = since || ADAPTED_ON;
    const vs = (scanners || []).filter(s => s.key !== "CONFLUENCE").map(s => {
      const col = DATE_COL[s.key] || "date";
      return verdict(s.key, (s.rows || []).filter(r => String(r[col] || "").slice(0, 10) > since));
    });
    const sum = k => vs.reduce((a, v) => a + v[k], 0);
    const alerts = sum("alerts"), scored = sum("scored"), wins = sum("wins");
    const engines = {};
    vs.forEach(v => { if (v.alerts) engines[v.engine] = v.alerts; });
    return { since, alerts, scored, open: alerts - scored, wins,
             win_rate_pct: scored ? round(100 * wins / scored, 1) : null,
             pnl_gbp: round(fsum(vs.map(v => v.pnl_gbp)), 2), engines };
  }
  function cohortLine(c) {
    if (!c) return "";
    const head = `Post-Adaptation Cohort (Alerts After ${c.since}): `;
    if (!c.alerts) return head + "no alerts yet under the adapted rules.";
    const money = v => `${v < 0 ? "-" : "+"}£${Math.abs(v).toLocaleString("en-GB", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
    const rate = c.win_rate_pct == null ? "—" : `${c.win_rate_pct.toFixed(1)}%`;
    return head + `${c.wins}/${c.scored} scored trades won (${rate}) · simulated £${STAKE_GBP.toLocaleString("en-GB")}/alert P&L ` +
      `${money(c.pnl_gbp)} · ${c.open} open of ${c.alerts} alerts`;
  }

  // ---- Engine Learnings & Recommended Adaptations: data/learnings.json (scanner/learnings.py, 22:45 UTC) ----
  // The sample count comes from the live verdicts (the ledgers as loaded), the diagnosis from the file.
  const ADAPT_NOTE = "Adapt filter — do not discard engine.";
  const sampleText = n => `Collecting sample (${n}/${MIN_SCORED} scored) — tracking hold-time decay, prior run-up & liquidity splits.`;
  function learningCards(doc, verdicts) {
    const by = Object.fromEntries(((doc && doc.engines) || []).map(c => [c.engine, c]));
    const cards = (verdicts || []).map(v => {
      const c = by[v.engine];
      if (v.scored < MIN_SCORED) return { engine: v.engine, status: "collecting", scored: v.scored, message: sampleText(v.scored) };
      if (c && c.status === "adapt") return { engine: v.engine, status: "adapt", scored: c.scored, subfilter: c.top_subfilter || null,
        adjustment: c.top_adjustment || null, message: c.message || null, note: ADAPT_NOTE };
      return { engine: v.engine, status: "adapt", scored: v.scored, subfilter: null, adjustment: null,
               message: "Diagnostics update at the 22:45 UTC scorecard.", note: ADAPT_NOTE };
    });
    return { cards, top: (doc && doc.top_learning) || null, as_of: (doc && doc.as_of) || null };
  }

  // ---- Open Trades table: data/open_trades.json (scorecard.open_trade, written at 22:45 UTC) ----
  // Prices, net % and £ values come precomputed (no Yahoo call in the browser); only the wording of
  // a pending entry is redone against the viewer's clock ("Pending today's close" on the day).
  function pendingText(closeIso, now) {
    const c = Date.parse(closeIso || ""), n = Date.parse(now);
    if (!Number.isFinite(c)) return "Pending the next close";
    const d = new Date(c);
    if (c > n) return d.toISOString().slice(0, 10) === new Date(n).toISOString().slice(0, 10)
      ? "Pending today's close" : `Pending the ${WD[d.getUTCDay()]} ${d.getUTCDate()} ${MO[d.getUTCMonth()]} close`;
    return "Pending: entry priced at the 22:45 UTC scorecard";
  }
  function openTrades(doc, now) {
    const trades = ((doc && doc.trades) || []).map(t => ({ ...t, uk: /\.L$/i.test(t.ticker || ""), sym: symbolOf(t.ticker),
      effective: t.effective_date ? `${t.index_name} · ${effectiveText(t.effective_date, now)}` : null,
      note: t.status === "pending" ? pendingText(t.entry_close_utc, now) : t.note }));
    const stake = (doc && num(doc.stake_gbp)) || STAKE_GBP;
    const value = round(fsum(trades.map(t => num(t.current_value_gbp) ?? stake)), 2);
    const pnl = round(fsum(trades.map(t => num(t.pnl_gbp) ?? 0)), 2);
    const staked = round(stake * trades.length, 2);
    return { trades, as_of: (doc && doc.as_of) || null,
             totals: { count: trades.length, open: trades.filter(t => t.status === "open").length,
                       pending: trades.filter(t => t.status === "pending").length, stake_gbp: staked, value_gbp: value,
                       pnl_gbp: pnl, ret_pct: staked ? round(pnl / staked * 100, 2) : 0 } };
  }

  // ---- Open trades: mark-to-market between the entry close and the +5d close ----
  // Entry = the close of the first session closing after the alert (= scorecard.entry_index), US
  // 16:00 New York / London 16:30, DST-aware via Intl; weekends skipped (holidays are not known
  // here: the 22:45 UTC scorecard decides, this only words the wait).
  function tzOffsetMs(ms, tz) {
    const p = Object.fromEntries(new Intl.DateTimeFormat("en-US", { timeZone: tz, hourCycle: "h23", year: "numeric",
      month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit" })
      .formatToParts(new Date(ms)).map(x => [x.type, x.value]));
    return Date.UTC(+p.year, +p.month - 1, +p.day, +p.hour % 24, +p.minute, +p.second) - ms;
  }
  // = scorecard.EXCHANGES: the other exchanges an index addition can list on
  const EXCHANGES = { ".LS": ["Europe/Lisbon", 16, 30, "€"], ".IR": ["Europe/Dublin", 16, 28, "€"], ".HE": ["Europe/Helsinki", 18, 25, "€"],
    ".AT": ["Europe/Athens", 17, 0, "€"], ".SW": ["Europe/Zurich", 17, 20, "CHF "], ".ST": ["Europe/Stockholm", 17, 25, "SEK "],
    ".CO": ["Europe/Copenhagen", 16, 55, "DKK "], ".OL": ["Europe/Oslo", 16, 20, "NOK "], ".WA": ["Europe/Warsaw", 16, 50, "PLN "],
    ".T": ["Asia/Tokyo", 15, 25, "¥"], ".HK": ["Asia/Hong_Kong", 16, 0, "HK$"], ".KS": ["Asia/Seoul", 15, 20, "₩"], ".NS": ["Asia/Kolkata", 15, 30, "₹"],
    ".TW": ["Asia/Taipei", 13, 25, "NT$"], ".TO": ["America/Toronto", 16, 0, "C$"], ".AX": ["Australia/Sydney", 16, 0, "A$"] };
  for (const s of [".DE", ".PA", ".AS", ".BR", ".MI", ".MC", ".VI"]) EXCHANGES[s] = ["Europe/Paris", 17, 30, "€"];
  const exchangeOf = t => EXCHANGES[(String(t || "").toUpperCase().match(/\.[A-Z]+$/) || [""])[0]] || null;
  const symbolOf = t => (exchangeOf(t) || [0, 0, 0, /\.L$/i.test(t || "") ? "£" : "$"])[3];
  // "effective Mon 4 Jan (in 5 days)": the countdown of an index addition
  function effectiveText(date, now) {
    const d = Date.parse(`${String(date || "").slice(0, 10)}T00:00:00Z`), n = Date.parse(String(now).slice(0, 10) + "T00:00:00Z");
    if (!Number.isFinite(d) || !Number.isFinite(n)) return "";
    const x = new Date(d), k = Math.round((d - n) / 864e5);
    return `effective ${WD[x.getUTCDay()]} ${x.getUTCDate()} ${MO[x.getUTCMonth()]} (${k > 1 ? `in ${k} days` : k === 1 ? "tomorrow" : k === 0 ? "today" : "passed"})`;
  }
  function sessionCloseUtc(day, uk, ex = null) {  // "YYYY-MM-DD" -> ms of that session's close
    const [y, m, d] = day.split("-").map(Number);
    const [tz, h, mi] = ex ? ex : uk ? ["Europe/London", 16, 30] : ["America/New_York", 16, 0];
    const guess = Date.UTC(y, m - 1, d, h, mi);
    return guess - tzOffsetMs(guess, tz);
  }
  function entryCloseUtc(alertMs, uk, ex = null) {
    const a = new Date(alertMs);
    for (let i = 0, day = Date.UTC(a.getUTCFullYear(), a.getUTCMonth(), a.getUTCDate()); i < 10; i++, day += 864e5) {
      const wd = new Date(day).getUTCDay();
      if (wd === 0 || wd === 6) continue;
      const c = sessionCloseUtc(new Date(day).toISOString().slice(0, 10), uk, ex);
      if (c > alertMs) return c;
    }
    return null;
  }
  const WD = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
  const MO = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  function waitingText(closeMs, nowMs, uk, ex = null) {
    const mkt = ex ? ex[0].split("/")[1].replace("_", " ") : uk ? "London" : "US";
    if (!Number.isFinite(closeMs)) return `Enters at the next ${mkt} close`;
    const d = new Date(closeMs), hhmm = d.toISOString().slice(11, 16);
    if (closeMs > nowMs) {
      if (d.toISOString().slice(0, 10) === new Date(nowMs).toISOString().slice(0, 10))
        return `Enters at ${uk || ex ? "today's" : "tonight's"} ${mkt} close (${hhmm} UTC)`;
      return `Enters at the ${mkt} close on ${WD[d.getUTCDay()]} ${d.getUTCDate()} ${MO[d.getUTCMonth()]} (${hhmm} UTC)`;
    }
    return `Entered at the ${mkt} close (${hhmm} UTC) · priced by the 22:45 UTC scorecard`;
  }

  // One open trade now: null once scored (its +5d / +20d result is shown instead); "waiting" until
  // the scorecard records the entry close (price_0d, or the marks file); then "marked" at the latest
  // close: data/scorecard_marks.json (written every scorecard run) > price_1d > ret_1d_pct > entry.
  // Return and £1,000 P&L are net of the same friction buffer as the Scoreboard Verdict.
  function markToMarket(r, alertMs, mark, now) {
    if (tradeRet(r) != null) return null;
    const uk = /\.L$/i.test(r.ticker || ""), ex = exchangeOf(r.ticker);
    const entry = num(r.price_0d) ?? (mark ? num(mark.entry_close) : null);
    if (entry == null || entry <= 0) {
      const close = Number.isFinite(alertMs) ? entryCloseUtc(alertMs, uk, ex) : null;
      return { status: "waiting", entry_close_utc: close == null ? null : new Date(close).toISOString(),
               note: waitingText(close, Date.parse(now), uk, ex) };
    }
    let last = entry, sessions = 0, lastDate = mark ? mark.entry_date || null : null, source = "entry";
    if (mark && num(mark.last_close) != null) {
      last = num(mark.last_close); sessions = num(mark.sessions) ?? 0; lastDate = mark.last_date || null; source = "marks";
    } else if (num(r.price_1d) != null) { last = num(r.price_1d); sessions = 1; lastDate = null; source = "ledger"; }
    else if (num(r.ret_1d_pct) != null) { last = entry * (1 + num(r.ret_1d_pct) / 100); sessions = 1; lastDate = null; source = "ledger"; }
    const ret = (last / entry - 1) * 100, net = ret - friction(r.ticker);
    return { status: "marked", entry, last: round(last, 4), last_date: lastDate, sessions, change: round(last - entry, 4),
             ret_pct: round(ret, 2), net_pct: round(net, 2), pnl_gbp: round(STAKE_GBP * net / 100, 2), source };
  }

  // the summary strip's "Open P&L": every marked open trade's £1,000 P&L, summed
  function openPnl(feed) {
    const marked = (feed || []).filter(f => f.mtm && f.mtm.status === "marked");
    return { pnl_gbp: round(fsum(marked.map(f => f.mtm.pnl_gbp)), 2), marked: marked.length,
             waiting: (feed || []).filter(f => f.mtm && f.mtm.status === "waiting").length };
  }

  // ---- Dashboard: live signals feed, health pill, last update ----
  const sgn = v => `${v > 0 ? "+" : ""}${v.toFixed(1)}%`;
  // one line saying what fired, from each ledger's own columns
  function catalystSummary(key, r, now = null) {
    const n = c => num(r[c]);
    const j = (...xs) => xs.filter(Boolean).join(" · ");
    switch (key) {
      case "INSIDER": return j(r.type, n("insider_count") != null && `${n("insider_count")} insider${n("insider_count") === 1 ? "" : "s"}`,
                               n("total_usd") != null && `$${Math.round(n("total_usd")).toLocaleString("en-US")} bought`);
      case "PEAD": return j(n("eps_surprise_pct") != null && `EPS surprise ${sgn(n("eps_surprise_pct"))}`,
                            n("reaction_gain_pct") != null && `reaction ${sgn(n("reaction_gain_pct"))}`,
                            n("volume_multiple") != null && `${n("volume_multiple")}× volume`) || r.reason || "";
      case "UK_RNS": return j(r.type, r.headline);
      case "OPTIONS": return j(r.trigger || r.type, n("call_volume") != null && `${n("call_volume").toLocaleString("en-US")} calls`,
                               n("volume_oi_ratio") != null && `vol/OI ${n("volume_oi_ratio")}`);
      case "MATERIAL_8K": return j(r.items && `Items ${r.items}`, r.catalyst, n("move_pct") != null && `move ${sgn(n("move_pct"))}`);
      case "INDEX_INCLUSION": return j(`Joins the ${r.index_name || "index"}`, now && effectiveText(r.effective_date, now), r.effective_stated === "no" && "date assumed: +5 trading days");
      case "WIDENET": return j(r.type, r.signal_detail);
      case "CONFLUENCE": return j(r.label, r.scanners, r.summary);
      case "COMMERCE": return j(r.layer, r.phrase);
      default: return r.type || "";
    }
  }

  // every ledger row of every engine, newest alert first; is_new = alerted within `newHours` of `now`;
  // mtm = markToMarket for open trades (marks = data/scorecard_marks.json "marks", optional)
  function signalFeed(scanners, now, newHours = 72, marks = null) {
    const t0 = Date.parse(now), out = [];
    const byKey = new Map((marks || []).map(m => [`${m.engine}|${m.ticker}|${m.date}`, m]));
    for (const s of scanners || []) {
      const trades = new Set(tradeRows(s.rows || [], s.date || "date"));
      for (const r of s.rows || []) {
        if (isRecord(r)) continue;
        const date = r[s.date] || r.date || "";
        const watch = modeOf(r) === "WATCH", trade = trades.has(r);
        const at = r.run_utc || r.accepted_utc || (date ? `${date.slice(0, 10)}T00:00:00+00:00` : "");
        const inc = isInclusion(r), exit = inc ? num(r.net_inclusion_pct) : null;
        const ms = Date.parse(at), best = inc ? (exit == null ? null : [exit, "exit"]) : bestRet(r), tag = ENGINE_NAME[s.key] || s.key;
        const mark = byKey.get(`${tag}|${r.ticker || ""}|${date}`) || null;
        const scored = num(r.price_0d) ?? (mark ? num(mark.entry_close) : null);
        out.push({ engine: s.key, tag, ticker: r.ticker || "", uk: /\.L$/i.test(r.ticker || ""),
                   sym: symbolOf(r.ticker), ref_major: inc, summary: catalystSummary(s.key, r, now), effective_date: r.effective_date || null, alert_utc: at || null, ms: Number.isFinite(ms) ? ms : null,
                   entry: scored ?? num(r.close) ?? num(r.entry_price) ?? num(r.spot), entry_ref: scored == null,
                   stop: num(r.stop_loss), last_close: best ? num(inc ? r.exit_price : r[`price_${best[1]}d`]) : null,
                   ret_pct: best ? best[0] : null, ret_horizon: best ? best[1] : null, net_pct: tradeRet(r),
                   mtm: trade ? markToMarket(r, ms, mark, now) : null, watch, duplicate: !watch && !trade,
                   alerted: String(r.alerted || "").toLowerCase() === "true",
                   is_new: Number.isFinite(ms) && Number.isFinite(t0) && t0 - ms <= newHours * 3600e3 && ms - t0 <= 3600e3 });
      }
    }
    return out.sort((a, b) => (b.ms ?? -Infinity) - (a.ms ?? -Infinity) || a.ticker.localeCompare(b.ticker));
  }

  // header pill: X of N engines OK; alert = any engine reporting WARN / ERROR (opens the heartbeat drawer)
  function healthSummary(rows) {
    const c = k => (rows || []).filter(r => r.status === k).length;
    const total = (rows || []).length, warn = c("WARN"), error = c("ERROR");
    return { total, ok: c("OK"), warn, error, ran: total - c("NO_RUN"), alert: warn + error > 0 };
  }

  // newest of a list of timestamps (ISO strings; blanks / junk ignored), as an ISO string, or null
  function newestUtc(list) {
    const ms = (list || []).map(s => Date.parse(s || "")).filter(Number.isFinite);
    return ms.length ? new Date(Math.max(...ms)).toISOString() : null;
  }

  const api = { SCANNERS, WINDOW_END, ENGINES, FRICTION_PCT, STAKE_GBP, parseCSV, num, summarize, verdict, verdictBadge,
                windowDay, lastRun, newestFirst, engineStatus, heartbeatRows, nearMisses, dataFiles, load,
                catalystSummary, signalFeed, healthSummary, newestUtc,
                sessionCloseUtc, entryCloseUtc, waitingText, markToMarket, openPnl, pendingText, openTrades,
                learningCards, tradeRows, cohort, cohortLine, ADAPTED_ON, alphaView, alphaBacktestView,
                benchAlphaView, indexTierView, effectiveText, symbolOf, primaryView, zeroReason, isPrimary, isDisabled, PRIMARY, revisionsView, sizeFor, breakerView };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.Catalysts = api;
})(typeof window !== "undefined" ? window : globalThis);
