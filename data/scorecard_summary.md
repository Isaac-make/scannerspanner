# 30-day paper ledger scorecard

As of 2026-12-30 · test window 2026-12-07 → 2027-01-06 (day 23 of 30)

## Scoreboard Verdict

Virtual £1,000 per alert, bought at the entry-session close; returns net of a round-trip friction buffer of 0.15% (US) / 0.60% (UK `.L`). Trade return = net +20d once in, else net +5d. Verdict: PROVEN EDGE = expectancy > +0.50% with >= 5 scored; NO EDGE = negative expectancy with >= 5 scored; otherwise TESTING.

| Engine | Alerts | Scored / Open | Hit +5d | Hit +20d | Avg win | Avg loss | Expectancy | £1,000/alert P&L | Verdict |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| COMMERCE | 9 | 3 / 6 | 66.7% | — | +4.85% | -1.00% | +2.90% | +£87.10 | **TESTING** |
| INSIDER | 8 | 7 / 1 | 28.6% | — | +5.67% | -8.72% | -4.61% | -£322.50 | **NO EDGE** |
| PEAD | 1 | 1 / 0 | 0.0% | — | — | -12.68% | -12.68% | -£126.80 | **TESTING** |
| UK_RNS | 3 | 2 / 1 | 50.0% | — | +0.18% | -0.24% | -0.03% | -£0.60 | **TESTING** |
| OPTIONS_SWEEP | 17 | 17 / 0 | 17.6% | — | +5.20% | -7.58% | -5.33% | -£905.90 | **NO EDGE** |
| MATERIAL_8K | 2 | 2 / 0 | 100.0% | — | +3.02% | — | +3.02% | +£60.40 | **TESTING** |
| WIDENET | 28 | 26 / 2 | 11.5% | — | +3.81% | -5.59% | -4.50% | -£1,170.60 | **NO EDGE** |
| INDEX_INCLUSION | 2 | 0 / 2 | — | — | — | — | — | +£0.00 | **TESTING** |
| CONFLUENCE | 7 | 0 / 7 | — | — | — | — | — | +£0.00 | **TESTING** |

All engines: 13/58 winning trades, simulated P&L -£2,378.90.

## Engine Learnings & Recommended Adaptations

Why each engine wins or loses, from its scored trades (net of friction): hold-time decay (+1d / +5d / +20d), 30-day run-up before the alert (< +5% vs > +8%), liquidity (< $500M / < £400M or London vs mid / large cap), squeeze-tension tag, and confluence (a second engine within 45 days). Engines are adapted, never discarded.

- **COMMERCE**: Collecting sample (3/5 scored) — tracking hold-time decay, prior run-up & liquidity splits.
- **INSIDER** (7 scored): #1 winning sub-filter: Wins -2.9% avg when no squeeze tag vs. -8.9% when squeeze-tension tag (n=5/2) · #1 parameter adjustment: Down-weight squeeze-tension alerts (crowded shorts underperform here) **Adapt filter — do not discard engine.**
  - hold: +20d not in yet (0/2 trades)
  - run up: Wins -0.3% avg when 30d prior run > +8% vs. -5.2% when < +5% (n=2/4)
  - liquidity: Wins -2.1% avg when mid/large cap vs. -4.8% when thin (< $500M / < £400M or London .L) (n=4/2)
  - squeeze: Wins -2.9% avg when no squeeze tag vs. -8.9% when squeeze-tension tag (n=5/2)
  - confluence: needs 2+ trades each side (0 / 7)
- **PEAD**: Collecting sample (1/5 scored) — tracking hold-time decay, prior run-up & liquidity splits.
- **UK_RNS**: Collecting sample (2/5 scored) — tracking hold-time decay, prior run-up & liquidity splits.
- **OPTIONS_SWEEP** (17 scored): #1 winning sub-filter: Wins -2.6% avg when no squeeze tag vs. -17.9% when squeeze-tension tag (n=14/3) · #1 parameter adjustment: Down-weight squeeze-tension alerts (crowded shorts underperform here) **Adapt filter — do not discard engine.**
  - hold: +20d not in yet (0/2 trades)
  - run up: needs 2+ trades each side (16 / 0)
  - liquidity: needs 2+ trades each side (11 / 1)
  - squeeze: Wins -2.6% avg when no squeeze tag vs. -17.9% when squeeze-tension tag (n=14/3)
  - confluence: needs 2+ trades each side (1 / 16)
- **MATERIAL_8K**: Collecting sample (2/5 scored) — tracking hold-time decay, prior run-up & liquidity splits.
- **WIDENET** (26 scored): #1 winning sub-filter: Wins -4.4% avg when no squeeze tag vs. -6.1% when squeeze-tension tag (n=24/2) · #1 parameter adjustment: Down-weight squeeze-tension alerts (crowded shorts underperform here) **Adapt filter — do not discard engine.**
  - hold: +20d not in yet (0/2 trades)
  - run up: Wins -4.2% avg when 30d prior run > +8% vs. -4.9% when < +5% (n=2/22)
  - liquidity: needs 2+ trades each side (12 / 0)
  - squeeze: Wins -4.4% avg when no squeeze tag vs. -6.1% when squeeze-tension tag (n=24/2)
  - confluence: needs 2+ trades each side (0 / 26)
- **INDEX_INCLUSION**: Collecting sample (0/5 scored) — tracking hold-time decay, prior run-up & liquidity splits.
- **CONFLUENCE**: Collecting sample (0/5 scored) — tracking hold-time decay, prior run-up & liquidity splits.

### Index inclusion by tier (first close after the notice → effective-date close, net)

| Tier / index | Mode | Trades | Win | Net | SPY / ^FTSE | Alpha | Net if sold at the funds' auction |
|---|---|---:|---:|---:|---:|---:|---:|
| **GLOBAL_MSCI_STOXX** | backfill | 6 | 33.3% | -3.84% | -1.78% | -2.06% | -2.93% |
| **UK_FTSE** | backfill | 2 | 0.0% | -4.12% | -0.79% | -3.33% | -0.52% |
| **US_LARGE** | backfill | 8 | 37.5% | +1.50% | +1.59% | -0.09% | +1.36% |
| **US_MID_SMALL** | backfill | 99 | 45.5% | +1.61% | -3.14% | +4.75% | +1.45% |
| FTSE 100 | backfill | 1 | 0.0% | -1.27% | +0.47% | -1.74% | +1.87% |
| FTSE 250 | backfill | 1 | 0.0% | -6.97% | -2.05% | -4.92% | -2.92% |
| MSCI World | backfill | 1 | 0.0% | -10.91% | -5.10% | -5.81% | -12.05% |
| Nasdaq-100 | backfill | 2 | 50.0% | +7.53% | +2.67% | +4.85% | +9.97% |
| Russell 3000 | backfill | 72 | 43.1% | +2.32% | -4.68% | +7.00% | +2.32% |
| S&P 500 | backfill | 6 | 33.3% | -0.51% | +1.23% | -1.74% | -1.51% |
| S&P MidCap 400 | backfill | 9 | 44.4% | -1.59% | +1.40% | -2.99% | -1.86% |
| S&P SmallCap 600 | backfill | 18 | 55.6% | +0.37% | +0.79% | -0.42% | -0.41% |
| STOXX Europe 600 | backfill | 5 | 40.0% | -2.43% | -1.11% | -1.31% | -1.11% |

Backfill rows were found after the fact (no forward forecast): kept out of the verdict, sizing and confluence.


Top Learning: OPTIONS_SWEEP Wins -2.6% avg when no squeeze tag vs. -17.9% when squeeze-tension tag (n=14/3) -> Down-weight squeeze-tension alerts (crowded shorts underperform here). Adapt filter — do not discard engine.

Post-Adaptation Cohort (Alerts After 2026-12-16): 3/4 scored trades won (75.0%) · simulated £1,000/alert P&L +£6.30 · 12 open of 16 alerts

## Forward returns

Return = close of the alert's entry session → close N trading sessions later (UK in GBP). Win = +5d return > 0%. Best / worst use the longest horizon each row has.

| Scanner | Alerts | Scored +5d | Win rate | Avg +5d | Avg +10d | Avg +20d | Best | Worst |
|---|---:|---:|---:|---:|---:|---:|---|---|
| COMMERCE | 9 | 3 | 66.7% | +3.20% | +0.95% | — | OXM +7.04% (10d) | W7L.L -4.32% (1d) |
| INSIDER | 9 | 8 | 25.0% | -5.65% | -1.27% | — | OFRM +22.14% (10d) | DDS -14.11% (10d) |
| PEAD | 1 | 1 | 0.0% | -12.53% | -11.64% | — | AOUT -11.64% (10d) | AOUT -11.64% (10d) |
| UK_RNS | 3 | 2 | 100.0% | +0.57% | +2.80% | — | PFD.L +2.80% (10d) | AO.L -0.27% (1d) |
| OPTIONS | 17 | 17 | 17.6% | -5.18% | -6.28% | — | PTON +9.23% (10d) | LOVE -47.18% (10d) |
| MATERIAL_8K | 2 | 2 | 100.0% | +3.17% | +3.76% | — | USNA +6.73% (10d) | NUS +0.78% (10d) |
| WIDENET | 61 | 48 | 37.5% | -0.79% | +1.73% | — | QXL +35.04% (10d) | ELRY -28.93% (10d) |
| INDEX_INCLUSION | 2 | 0 | — | — | — | — | — | — |
| CONFLUENCE | 7 | 0 | — | — | — | — | OLLI +3.10% (1d) | PTON -2.07% (1d) |
