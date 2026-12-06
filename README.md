# scannerspanner: Social Arbitrage Stock Scanner

A daily GitHub Action (11:00 UTC) that reads free text sources for **buying-intent markers** ("sold out", "restock", "switched to", "worth the hype", "obsessed"), pulls out the product and brand phrases that repeat across several posts, matches them to the companies in [`config/universe.yaml`](config/universe.yaml), and logs every match to a **paper ledger** so its 30/60/90-day results can be checked. It pings you via ntfy only for new **high-confidence** hits that have price data. It also watches the positions you hold and sends stop, trim and exit alerts.

> **Not investment advice.** This is a research filter. Free data sources are imperfect, and a repeated phrase is not the same as "will go up". Do your own work before you trade.

---

## The daily scan (marker-first, hands-off)

There is nothing to maintain by hand except `config/universe.yaml` (companies, their brands and products) and `watchlist.json` (your positions).

1. **Positions first.** Stops, trims and exits run before anything else, so discovery can never starve them of time.
2. **Read sources** from the last `markers.window_days` (7) days:
   - `arctic_shift`: newest posts from the shopping subreddits in `discovery` (no key);
   - `google_news`: Google News RSS, each marker plus the big retailers, US and UK;
   - `serpapi_reddit`: up to `markers.serpapi_queries` (2) `site:reddit.com` searches, only when `SERPAPI_KEY` is set, inside the `serpapi` caps (3 per run, 100 per month).
3. **Keep posts with a marker.** Posts about tickets, tours, concerts, stocks, crypto or software ("switched to Linux") are filtered out as false positives.
4. **Extract phrases** (capitalised runs and the words after "switched to"), drop stop words, and keep a phrase only if it appears in at least `min_posts` (3) marker posts across at least `min_communities` (2) subreddits or outlets.
5. **Match to the universe** with a confidence:
   - `high`: a product or brand name matched whole and unambiguous;
   - `medium`: a partial match (the phrase contains the brand plus other words) or a company-name match;
   - `low`: the alias is a common word (`honest`, `pop`, `glow`…, extend with `markers.ambiguous_aliases`), or two tickers tie. **Low matches are dropped** (listed on the site, never logged).
6. **Price check.** One batched yfinance download gives each hit its price and 30-day move. No price → `NO_PRICE_DATA`.
7. **Paper ledger.** New hits are appended to `data/paper_ledger.csv` and `data/paper_ledger.jsonl` (date, ticker, phrase, confidence, matched alias, posts, communities, markers, sources, entry price, flags, pushed or not). The same ticker + phrase is logged again only after `ledger_cooldown_days` (30). The files are only ever opened in append mode. `data/paper_ledger_review.json` is rebuilt each run with 30/60/90-day forward returns (`pending` until each date passes) and an average / hit-rate summary per horizon.
8. **Alerts.** ntfy only for new ledger rows that are `high` confidence and not `NO_PRICE_DATA`. Medium hits are logged, not pushed. A dry run (`--dry-run`, or the dry-run box on a manual run) sends nothing and writes no ledger rows.

### Missing data is not weak demand
Each source reports one status per run (`meta.source_status` in `data/runs/<date>.json`, the *Source status* table on the website):

| Status | Meaning |
|---|---|
| `SIGNAL` | Data came back and at least one post had a marker |
| `WEAK` | Data came back with no marker posts |
| `DATA_MISSING` | No data: not configured (no `SERPAPI_KEY`), request failed or rate-limited (the reason is recorded) |
| `NOT_CHECKED` | Skipped for the time budget |

### Time budget
- Target: the whole job under 12 minutes. No new source is started after `markers.soft_budget_minutes` (8).
- Every HTTP call is capped at a 5-second connect and 20-second read timeout, with 2 transport retries and no obeying of `Retry-After`. 429 backoff is capped at 3 tries and 30 seconds.
- The 18-minute hard budget and 25-minute job timeout stay as backstops.
- Fundamentals for the exit monitor (market cap, revenue YoY, earnings calendar) are cached for a week in `data/cache/fundamentals.json`.

### Failure modes (read before trusting a hit)
- **Coverage is thin.** Arctic Shift returns only the newest posts per subreddit and can be rate-limited; TikTok, Instagram and most of Reddit are not read at all.
- **News is noisy.** Google News marker queries catch press releases and restock stories about big brands that are already priced in.
- **The universe is small.** Only companies in `config/universe.yaml` can match, so most repeated phrases go unmatched (they're listed as *Repeated but not in the universe* so you can add them).
- **Phrase extraction is crude.** Capitalised words at the start of sentences and headline case create junk phrases; the repeat thresholds and stop words remove most but not all.
- **Common-word brands** are matched low and dropped, so a real surge in such a brand is missed unless a fuller product name repeats.
- **No `SERPAPI_KEY`** → `serpapi_reddit` is `DATA_MISSING` every day.
- **yfinance gaps** → `NO_PRICE_DATA`: logged, never pushed.
- **Cooldown** means a hit that persists for weeks is one paper trade per 30 days, not one per day.
- **Forward returns** stay `pending` until 30/60/90 days have passed, so the ledger says nothing for the first month.

---

## Gate check (used by manual lookups and backtests)

Every gate is **fail-closed**. If the scanner can't *prove* a gate (a source is down, rate-limited or not configured), the gate reports `NO_DATA` and the candidate does **not** pass. The one exception is a **rate limit (HTTP 429)**: that means "not checked yet", not "failed" (see *Rate limits & the retry queue* below). Thresholds live in [`config/settings.yaml`](config/settings.yaml).

| # | Gate | Rule (default) | Data |
|---|---|---|---|
| 1 | **Multi-channel velocity** | **Regional breakout:** Google Trends recent interest **>300%** above the **12-month baseline** (or a *Breakout* rising query) in **either the US or the UK**, since both don't have to spike together. Then **either** (a) the peak is **inside the last 30 days** and still building, **or** (b) a **sustained plateau**: the peak is up to **75 days** old **and** the whole last 30 days still averaged **≥3× (+200%)** the baseline, so demand held instead of crashing. The price guardrail and Wall Street silence still apply. It also needs **≥1 confirming signal**: Reddit mentions (≥5 posts across ≥2 subreddits, accelerating when dated), YouTube or consumer press with accelerating 14-day velocity, **or** eBay/retail scarcity proof | Google Trends, Reddit mirrors (no keys), YouTube API, Google News, eBay |
| 2 | **Scarcity / resale proof** | eBay US+UK median ask **≥50% over MSRP** (no MSRP configured? it's **discovered**: the retailer's own page price, else the median of ≥3 new-retail Google Shopping prices with eBay/StockX/Mercari/used listings removed), *or* retailer product pages showing `OutOfStock/BackOrder`, *or* ≥3 sell-out reports naming major retailers | eBay Browse API, schema.org on retailer pages, News/Reddit |
| 7.1 | **Mass-market volume** | Amazon **top-100 rank for 7+ straight days**, *or* **≥2 separate restock sell-out episodes** across ≥2 mass retailers (Amazon, Target, Walmart, Argos, Smyths…) | Keepa, News/Reddit |
| 3 | **Ownership** | Public company that sells the product; excludes private brands and royalty-only licensors | universe map, business description |
| 3 | **Market cap** | **$150M–$7.5B** | yfinance / SEC |
| 3 | **Fundamental health** | Revenue **YoY > 0** and no guidance-cut headlines in 120 days | SEC XBRL (point-in-time), yfinance, News |
| 7.2 | ↳ **Turnaround override** | Shrinking revenue still passes as `CONTRARIAN_TURNAROUND` if the stock is **down >25% over 6 months** and search is surging **>300%** | |
| 3 | **Earnings catalyst** | Next report **14–105 days** away (catches breakouts right after a quarterly report) | yfinance |
| 4 | **Information parity** | **≤1 minor mention** allowed. **2+ mainstream stories** (CNBC/Bloomberg/WSJ/FT/Yahoo Finance/Reuters/Barron's/MarketWatch…) **or any analyst note** linking product → stock in 30 days disqualifies (the same bar as the exit rule) | Google News, Yahoo ticker feed |
| 7.3 | **Don't-chase guardrail** | Stock up **>20% in 30 days** → `LATE_ENTRY` (logged, never alerted) | yfinance |

**Verdicts:** `UNDENIABLE` and `CONTRARIAN_TURNAROUND` send a push. `LATE_ENTRY`, `REJECTED` and `DATA_UNAVAILABLE_RETRY` are logged silently.

### Zero-noise rule
If nothing qualifies, the Action writes `No undeniable signals today` to [`data/scan_log.md`](data/scan_log.md) and sends nothing.

### Rate limits & the retry queue
Free sources (Google Trends via pytrends, the Reddit mirrors) answer HTTP 429 (Arctic Shift sends a 422 "slow down", which is handled the same way) when hit too hard. A 429 never rejects a ticker:
1. Every call is retried with **exponential backoff plus jitter** (about 5s → 10s → 20s → 40s).
2. If the source still refuses, the gate is marked **`DATA_UNAVAILABLE_RETRY`** and the candidate goes into a **retry queue**. A hard failure on another gate (such as the market cap) still rejects it outright, so only open questions are retried.
3. Later in the same run, the queue is re-checked in **smaller cooled-down rounds** (`settings.yaml → retry_queue`: 2 rounds, 90s cooldown, ≤15 per round).
4. Anything still rate-limited is saved to `data/cache/retry_queue.json` and checked **first** on the next daily run (for up to 3 days). Top-down brand sweeps that hit a 429 are also moved to the front of the next run.

`data/scan_log.md` lists each run's `DATA_UNAVAILABLE_RETRY` tickers, so a silent day is never a silent failure. Adding `SERPAPI_KEY` helps for the candidates that matter most (see *SerpApi credit budget*).

---

## How the full market is covered

1. **Universe** (rebuilt weekly, cached in `data/cache/universe.json`): Yahoo's equity screener is queried industry by industry for NASDAQ/NYSE/NYSE American and LSE, then kept to consumer-product industries (apparel, footwear, luxury, specialty/internet/discount retail, leisure & toys, furnishings, restaurants, packaged food, beverages, confectioners, household & personal care/beauty, consumer electronics, gaming) at **$150M–$7.5B in USD** (LSE caps converted from GBP). The NASDAQ.com screener is the US fallback. Edit the industry list in `settings.yaml → universe`.
   > On 2026-12-05 this gave **~300 companies (≈240 US + ≈60 UK)**, not the 800–1,200 you might expect. Broad "Consumer Discretionary" lists are padded with airlines, shipping, homebuilders, casinos and business services, and none of those are swung by a viral product. To widen the net, add industries in `settings.yaml`.
2. **Bottom-up (Trends → Stock):** this week's top posts in shopping subreddits (US + UK, via Arctic Shift) and rising Google queries for "sold out / restock / tiktok viral / where to buy / back in stock" are matched against every company's brand names. With `ANTHROPIC_API_KEY` set, Claude extracts product names from messy titles and names the public parent.
3. **Top-down (Stock → Trends):** bulk 4-month price/volume download for the whole universe in batches of 100 flags **unusual volume** (5-day vs 60-day avg ≥2×). Then each company's flagship brand is pre-screened on Google Trends in **5-keyword batches**. Volume-spike names go first, and the rest **rotate** through a daily request budget (≈200 brands/day, so the whole universe is covered every 1–2 days). Hits (>150% surge) go on to the full gate check.
4. **Time budget:** exit monitoring runs first, discovery stops 6 minutes before the 18-minute budget, and candidates left over are logged as deferred. The job timeout is 25 minutes.

Brand names come from `config/universe.yaml` (curated), the company name itself, and (monthly, with `ANTHROPIC_API_KEY`) Claude's list of each company's flagship brands (`data/cache/brands.json`).

---

## Setup (5 minutes)

1. Push this repo to GitHub. **Settings → Actions → General → Workflow permissions → Read and write.**
2. Add secrets under **Settings → Secrets and variables → Actions**. All are optional, but each one unlocks a data source, and because gates are fail-closed, more sources means more candidates can actually pass:

| Secret | Unlocks | Cost |
|---|---|---|
| `NTFY_TOPIC` | **Recommended default, no signup.** Phone push via the [ntfy](https://ntfy.sh) app | free |
| `WEBHOOK_URL` | Discord or Slack incoming webhook (optional, works alongside ntfy) | free |
| `EBAY_CLIENT_ID` / `EBAY_CLIENT_SECRET` | Resale-markup proof (developer.ebay.com production keyset) | free |
| `YOUTUBE_API_KEY` | YouTube velocity (Google Cloud, YouTube Data API v3) | free quota |
| `SERPAPI_KEY` | Fallback when free Google Trends is rate-limited, live Reddit mentions across all of Reddit, and MSRP discovery. Capped at **3 credits per run** (≈90/month), so the free 100/month plan is enough | free tier |
| `KEEPA_API_KEY` | Amazon bestseller-rank history (mass-market gate, works in backtests) | paid |
| `ANTHROPIC_API_KEY` | Claude product extraction, parent-company mapping, monthly brand enrichment | paid |
| `SEC_USER_AGENT` | e.g. `YourName your@email.com` — SEC asks API users to identify themselves | free |

3. **Alerts (no account needed):** install the free **ntfy** app (iOS/Android), tap **+ Subscribe**, and enter a long random topic name such as `scannerspanner-7f3k9q2x`. Anyone who knows the name can read it, so make it unguessable. Save the same name as the `NTFY_TOPIC` secret, then run **Actions → Test notification**. Your phone should buzz within seconds.
4. **Actions → Daily scan → Run workflow** once (tick *dry run*) to check everything works. After that it runs every day at 11:00 UTC.

---

## Gate order and the SerpApi credit budget

Gates run cheapest-first, and a daily scan stops at the first proven failure:

1. Ownership → Market cap → Earnings window → Fundamental health → Wall Street silence. These are the **priority gates**: free data only (yfinance, SEC, Google News RSS).
2. Multi-channel velocity → Scarcity → Mass-market volume. These are the expensive social and resale checks.
3. Don't-chase price guardrail, last, because failing it means `LATE_ENTRY`, not rejected.

`SERPAPI_KEY` credits are spent **only** on candidates that passed every priority gate, **only** where a free source fell short (pytrends rate-limited, no free confirmer for the trend, no MSRP), and at most **`serpapi.max_calls_per_run: 3`** per run, with a hard **100/month** stop. Usage is tracked in `data/cache/serpapi_usage.json` and shown on the website's Rules page. Once the cap is hit, everything falls back to the free sources.

Rejected cards still show complete numbers: price, market cap, next earnings, revenue YoY and finance-press mentions are filled in from free yfinance/SEC/RSS data even when a candidate stops at an early gate. The verdict is never affected.

## Reddit without API keys

Reddit stopped handing out self-service API keys in 2026 and blocks keyless requests from cloud IPs, so the scanner never calls Reddit directly. Reddit mentions come from whichever source covers the 30-day window, in this order:

| Source | Key | Covers | Used for |
|---|---|---|---|
| SerpApi Google search `site:reddit.com "<product>"` | `SERPAPI_KEY` | all of Reddit, live | live product mentions |
| [PullPush](https://pullpush.io) full-text search | none | all of Reddit, but the index lags a few weeks | **backtests** (and live if it catches up) |
| [Arctic Shift](https://arctic-shift.photon-reddit.com) | none | fresh posts, one subreddit at a time | newest posts in the shopping subreddits, matched locally; discovery |

Without `SERPAPI_KEY`, live Reddit coverage is limited to the subreddits in `settings.yaml → discovery`. Reddit is one *lightweight* confirming signal next to YouTube, consumer news and retail scarcity, and never the only proof.

## Website (GitHub Pages)

A phone-friendly dashboard lives at **https://isaac-make.github.io/scannerspanner/** (`index.html`). It has tabs for Today, Paper ledger, Signals, Positions, Backtests, Lookups, History and Rules. Tap any tile to see each gate's result and, for backtests, what the stock did next. Every scan, lookup, backtest and track action rewrites `data/site.json`, which is the only file the page reads, so the site updates by itself after each Action run.

One-time setup: **Settings → Pages → Build and deployment → Source: Deploy from a branch → `main` / `(root)` → Save.**

## Everything you can run

### From GitHub (phone-friendly). Results show in each run's **Summary** and are committed to `data/`
- **Daily scan:** automatic marker scan + paper ledger; manual runs can be a dry run (no pushes).
- **Manual lookup:** type a product (and optionally ticker / MSRP / ASIN), and it runs through every live gate.
- **Backtest:** tick *samples* for the pre-loaded cases, or enter ticker + product + as-of date.
- **Track position:** add/remove a holding in `watchlist.json` for exit monitoring. Choose thesis `turnaround` for weak-revenue names (full exit 48h before earnings).

### Local interface
```bash
pip install -r requirements.txt
streamlit run app.py
```
Tabs: **Manual lookup**, **Backtest** (with a one-click **Run Sample Backtests** button), **Positions** (with an **Add to Watchlist / Track Position** toggle), **Scan history**, **Universe**. Set `GITHUB_TOKEN` (fine-grained PAT, Contents read/write) and `GITHUB_REPOSITORY=Isaac-make/scannerspanner` to have position changes sync straight to the repo. Otherwise commit `watchlist.json` yourself.

### CLI
```bash
python -m scanner scan --dry-run                         # full daily run (markers + ledger), no pushes
python -m scanner lookup "HEYDUDE Wally" --msrp 64.99    # manual check
python -m scanner --backtest --ticker CROX --product HEYDUDE --as-of-date 2026-09-25
python -m scanner --backtest --samples
python -m scanner track add --ticker CROX --product HEYDUDE --entry-price 81.20 --msrp 64.99
python -m scanner monitor                                # exit checks only
python -m scanner universe                               # rebuild + preview the universe
```

---

## Backtest mode (point-in-time)

`--backtest` replays the exact rules as of a past date **without look-ahead**:
- Google Trends is requested only for the ~13 months ending on the as-of date (30-day window + 12-month baseline, weekly points).
- News queries use `before:` the as-of date, and anything dated later is dropped again in code.
- Revenue and share counts come from SEC XBRL facts **filtered by the date they were filed**. Market cap = as-of close × shares known then.
- Earnings window, 6-month and 30-day returns are all measured from the as-of date.

Sources with no free history are shown as *not available historically* rather than faked: live eBay asks and retailer pages. Reddit **is** available in backtests, through PullPush's archive. Scarcity and mass-market gates therefore rely on dated news sell-out reports (and Keepa, if configured).

It then reports what the stock did **30 / 60 / 90 days later** (return, peak gain, max drawdown) and the **return at the first close after the next earnings report**.

Pre-loaded samples: Crocs/HEYDUDE (2026-09-25), e.l.f. Beauty/Halo Glow (2022-09-20), Lululemon/Everywhere Belt Bag (2022-07-15) and Funko/Pop! Mystery (2026-12-05). The Funko date is very recent, so its 30/60/90-day forward returns show as *pending* until those dates pass. Lululemon's market cap is far above the $7.5B ceiling, so it is **expected** to be rejected at the market-cap gate. It's a useful check that the materiality rule bites.

---

## Exit monitor (`watchlist.json`)

| Signal | Fires when |
|---|---|
| `SELL_SIGNAL` (parity) | ≥2 mainstream financial outlets **or** any analyst note/upgrade link the product to the ticker since entry |
| `SELL_SIGNAL` (exhaustion) | 14-day Google Trends average is **>40% below its peak**, **or** eBay resale falls to/below MSRP **while** tracked retailer pages show back in stock |
| `STOP_WARNING` | Price **≤ −15%** from entry |
| `STOP_LOSS` (urgent) | Price **≤ −20%** from entry: exit what's left |
| `TRIM` | Price **≥ +40%** from entry: sell **50%** once. The remaining fraction is kept in `data/monitor_state.json` and shown on the website |
| `EXIT_T48` (urgent) | Earnings within 48h **and** a weak-revenue turnaround (thesis `turnaround`, or revenue YoY ≤ 0) **or** market cap under $100M: full exit before the print |
| `PRE_EARNINGS_ALERT` | Earnings within 48h with growing revenue: reminder only, no forced exit |
| `POST_EARNINGS_EXIT` | Earnings-day reminder (name kept for compatibility; it is not an exit order) |

Each event alerts **once** (state in `data/monitor_state.json`), so you aren't pinged about the same trigger every day.

---

## Files written to the repo
- `data/scan_log.md`: one entry per day, newest first (hits table + source status)
- `data/paper_ledger.csv`, `data/paper_ledger.jsonl`: append-only paper ledger; `data/paper_ledger_review.json`: 30/60/90-day results
- `data/cache/fundamentals.json`: weekly fundamentals cache for the exit monitor
- `data/signals.csv`: (gate-check era) every alert/LATE_ENTRY with Ticker, Price, Market Cap, Viral Product, 30-Day Surge, Scarcity/Resale Proof, Next Earnings, Financial News Mentions
- `data/runs/YYYY-MM-DD.json`: full evidence for every candidate and gate
- `data/lookup_log.md`, `data/backtest_log.md` (+ JSON per run)

## Known limits (honest list)
- **Google Trends has no official API.** pytrends gets rate-limited from GitHub IPs. Backoff and the retry queue recover most of these (`DATA_UNAVAILABLE_RETRY`, never a false pass), but heavy days can delay a signal by a run or two. `SERPAPI_KEY` covers the gap for priority candidates, within the credit cap.
- **eBay sold/completed prices** aren't available to third-party apps any more; markup uses live asking prices of new-condition listings.
- **TikTok/Instagram** have no usable public APIs. Their buzz shows up indirectly via Reddit, YouTube, consumer press and search.
- **Press-silence counts** are measured on what Google News and Yahoo's feed index. Paywalled analyst notes that never surface in news can't be seen.
- **UK companies** often report half-yearly and have sparse earnings calendars on Yahoo, so the catalyst gate is more often `NO_DATA` for LSE names.
