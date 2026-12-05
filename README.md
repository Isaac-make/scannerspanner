# scannerspanner: Social Arbitrage Stock Scanner

A daily GitHub Action (11:00 UTC) that ranks **consumer tags** (products, habits, ingredients, venues) by how anomalous their demand looks, lists the tickers each tag maps to, and pings you via ntfy only when a tag scores high and the stock hasn't already run. A **manual verifier** builds a full evidence dossier for any tag + ticker before you act. It also watches the positions you hold and sends stop, trim and exit alerts.

> **Not investment advice.** This is a research filter. Free data sources are imperfect, and "passes every gate" is not the same as "will go up". Do your own work before you trade.

---

## The daily ranking (tag-first)

Tags live in [`config/tags.yaml`](config/tags.yaml). Each maps to one or more tickers with a **role** (owner, licensor, supplier, retailer) and an **exposure** (high, medium, diluted: how much of the company the tag can move). The file was seeded from `config/universe.yaml` (every listed product, or each brand when a company lists none). Seeded exposure is only a brand-count heuristic (1 brand = high, 2–3 = medium, 4+ = diluted), marked `exposure_basis: brand_count`. Seeding makes no claim that any tag is in demand. Add `habit`, `ingredient` and `venue` tags by hand.

Every tag gets a **0–100 score** each day (weights in `rank.weights`):

| Part | Points | What it measures |
|---|---|---|
| Search | 40 | Google Trends: the last **4 complete weeks** vs the **same weeks in each of the 4 previous years** (5-year weekly pull, each year weighted equally, so a normal Christmas bump isn't an anomaly). The unfinished current week is dropped. Best of US / UK; 8× the seasonal norm earns full points |
| Social | 25 | Reddit mentions (keyless mirrors) and YouTube uploads in 30 days, plus whether they're accelerating (best of the two) |
| Retail friction | 20 | Sell-out / restock reports naming retailers, and sold-out retailer pages when a tag lists `retailer_urls` |
| Consensus lag | 15 | How little finance press / analyst coverage links the tag to its main ticker. Scaled by the search/social evidence, so silence about a dead tag earns nothing |

The **top 10** go to the run file, the job summary, `data/scan_log.md`, `data/rankings.csv` and the website. Tickers already **up more than 30% in 30 days** are flagged `LATE`; tickers with no price data are flagged `NO_PRICE_DATA`. A push goes out only for tags scoring **≥ 70** that are neither.

### Missing data is not weak demand
Every source on every tag reports one status, and the run records the counts per source (`meta.source_status` in `data/runs/<date>.json`, the *Source status* table on the website):

| Status | Meaning |
|---|---|
| `SIGNAL` | Data came back and shows an anomaly |
| `WEAK` | Data came back and shows little or nothing |
| `DATA_MISSING` | No data: not configured, request failed or rate-limited (the reason is counted too) |
| `NOT_CHECKED` | Skipped for the time budget |

A missing source adds 0 points and lowers the tag's **coverage** figure, so "35/100 with 40% coverage" reads differently from "35/100 with 100% coverage".

### Time budget
- Positions are checked first.
- Stage 1 searches every tag for up to 5 minutes, starting where yesterday's run stopped.
- Google Trends is skipped for the rest of the run after 3 rate-limits.
- Stage 2 adds social, retail and consensus data until the 8-minute soft budget. It works through search `SIGNAL` tags first, then tags whose search data is missing, then the rest.
- The 18-minute hard budget and 25-minute job timeout stay as backstops.

Every HTTP call is capped at a 5-second connect and 20-second read timeout, with 2 transport retries and no obeying of `Retry-After`. 429 backoff is capped at 3 tries and 30 seconds.

Fundamentals (name, market cap, revenue YoY, earnings calendar) are cached for a week in `data/cache/fundamentals.json`.

### Verify a tag (manual)
Run **Actions → Verify tag** (or `python -m scanner verify --tag "Halo Glow" --ticker ELF`). The dossier holds:
- the tag mapping;
- every source with its status;
- live fundamentals;
- the 30-day move and `LATE` flag;
- the full gate check below.

A yfinance earnings date within ±4 days of the 14-day line is flagged **`PROVISIONAL_CHECK_IR`**: yfinance often shows estimates, so confirm the date on the company's investor-relations page. Dossiers are saved to `data/dossiers/`.

---

## Gate check (used by Verify a tag, manual lookups and backtests)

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

A phone-friendly dashboard lives at **https://isaac-make.github.io/scannerspanner/** (`index.html`). It has tabs for Today, Signals, Positions, Backtests, Lookups, History and Rules. Tap any tile to see each gate's result and, for backtests, what the stock did next. Every scan, lookup, backtest and track action rewrites `data/site.json`, which is the only file the page reads, so the site updates by itself after each Action run.

One-time setup: **Settings → Pages → Build and deployment → Source: Deploy from a branch → `main` / `(root)` → Save.**

## Everything you can run

### From GitHub (phone-friendly). Results show in each run's **Summary** and are committed to `data/`
- **Daily scan:** automatic tag ranking; manual runs can be a dry run (no pushes).
- **Verify tag:** enter a tag + ticker to get the full evidence dossier.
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
python -m scanner scan --dry-run                         # full daily run (tag ranking), no pushes
python -m scanner verify --tag "Halo Glow" --ticker ELF  # evidence dossier
python -m scanner tags-seed                              # print tags seeded from universe.yaml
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
| `EXIT_T48` (urgent) | Earnings within 48h **and** a weak-revenue turnaround (thesis `turnaround`, or revenue YoY ≤ 0): full exit before the print |
| `PRE_EARNINGS_ALERT` | Earnings within 48h with growing revenue: reminder only, no forced exit |
| `POST_EARNINGS_EXIT` | Earnings-day reminder (name kept for compatibility; it is not an exit order) |

Each event alerts **once** (state in `data/monitor_state.json`), so you aren't pinged about the same trigger every day.

---

## Files written to the repo
- `data/scan_log.md`: one entry per day, newest first (top-10 tag table + source-status counts)
- `data/rankings.csv`: the daily top 10 (rank, tag, score, coverage, primary ticker, exposure, 30-day move, flags, per-source status)
- `data/dossiers/`: verifier dossiers (JSON + Markdown)
- `data/cache/fundamentals.json`, `data/cache/rank_state.json`: weekly fundamentals cache, ranker rotation point
- `data/signals.csv`: (gate-check era) every alert/LATE_ENTRY with Ticker, Price, Market Cap, Viral Product, 30-Day Surge, Scarcity/Resale Proof, Next Earnings, Financial News Mentions
- `data/runs/YYYY-MM-DD.json`: full evidence for every candidate and gate
- `data/lookup_log.md`, `data/backtest_log.md` (+ JSON per run)

## Known limits (honest list)
- **Google Trends has no official API.** pytrends gets rate-limited from GitHub IPs. Backoff and the retry queue recover most of these (`DATA_UNAVAILABLE_RETRY`, never a false pass), but heavy days can delay a signal by a run or two. `SERPAPI_KEY` covers the gap for priority candidates, within the credit cap.
- **eBay sold/completed prices** aren't available to third-party apps any more; markup uses live asking prices of new-condition listings.
- **TikTok/Instagram** have no usable public APIs. Their buzz shows up indirectly via Reddit, YouTube, consumer press and search.
- **Press-silence counts** are measured on what Google News and Yahoo's feed index. Paywalled analyst notes that never surface in news can't be seen.
- **UK companies** often report half-yearly and have sparse earnings calendars on Yahoo, so the catalyst gate is more often `NO_DATA` for LSE names.
