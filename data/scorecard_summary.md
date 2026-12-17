# 30-day paper ledger scorecard

As of 2026-12-17 · test window 2026-12-07 → 2027-01-06 (day 10 of 30)

## Scoreboard Verdict

Virtual £1,000 per alert, bought at the entry-session close; returns net of a round-trip friction buffer of 0.15% (US) / 0.60% (UK `.L`). Trade return = net +20d once in, else net +5d. Verdict: PROVEN EDGE = expectancy > +0.50% with >= 5 scored; NO EDGE = negative expectancy with >= 5 scored; otherwise TESTING.

| Engine | Alerts | Scored / Open | Hit +5d | Hit +20d | Avg win | Avg loss | Expectancy | £1,000/alert P&L | Verdict |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| COMMERCE | 3 | 3 / 0 | 66.7% | — | +4.85% | -1.00% | +2.90% | +£87.10 | **TESTING** |
| INSIDER | 7 | 7 / 0 | 28.6% | — | +5.67% | -8.72% | -4.61% | -£322.50 | **NO EDGE** |
| PEAD | 1 | 1 / 0 | 0.0% | — | — | -12.68% | -12.68% | -£126.80 | **TESTING** |
| UK_RNS | 1 | 1 / 0 | 0.0% | — | — | -0.24% | -0.24% | -£2.40 | **TESTING** |
| OPTIONS_SWEEP | 17 | 8 / 9 | 25.0% | — | +0.86% | -14.59% | -10.73% | -£858.10 | **NO EDGE** |
| MATERIAL_8K | 2 | 2 / 0 | 100.0% | — | +3.02% | — | +3.02% | +£60.40 | **TESTING** |
| WIDENET | 26 | 21 / 5 | 0.0% | — | — | -5.82% | -5.82% | -£1,222.20 | **NO EDGE** |
| CONFLUENCE | 0 | 0 / 0 | — | — | — | — | — | +£0.00 | **TESTING** |

All engines: 8/43 winning trades, simulated P&L -£2,384.50.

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
- **UK_RNS**: Collecting sample (1/5 scored) — tracking hold-time decay, prior run-up & liquidity splits.
- **OPTIONS_SWEEP** (8 scored): #1 winning sub-filter: Wins -5.5% avg when no squeeze tag vs. -26.6% when squeeze-tension tag (n=6/2) · #1 parameter adjustment: Down-weight squeeze-tension alerts (crowded shorts underperform here) **Adapt filter — do not discard engine.**
  - hold: +20d not in yet (0/2 trades)
  - run up: needs 2+ trades each side (8 / 0)
  - liquidity: needs 2+ trades each side (4 / 1)
  - squeeze: Wins -5.5% avg when no squeeze tag vs. -26.6% when squeeze-tension tag (n=6/2)
  - confluence: needs 2+ trades each side (0 / 8)
- **MATERIAL_8K**: Collecting sample (2/5 scored) — tracking hold-time decay, prior run-up & liquidity splits.
- **WIDENET** (21 scored): #1 winning sub-filter: Wins -4.2% avg when 30d prior run > +8% vs. -6.0% when < +5% (n=2/19) · #1 parameter adjustment: Loosen the prior run-up cap: momentum pays here (allow +8% to +15% 30-day runs) **Adapt filter — do not discard engine.**
  - hold: +20d not in yet (0/2 trades)
  - run up: Wins -4.2% avg when 30d prior run > +8% vs. -6.0% when < +5% (n=2/19)
  - liquidity: needs 2+ trades each side (8 / 0)
  - squeeze: Wins -5.8% avg when no squeeze tag vs. -6.1% when squeeze-tension tag (n=19/2)
  - confluence: needs 2+ trades each side (0 / 21)
- **CONFLUENCE**: Collecting sample (0/5 scored) — tracking hold-time decay, prior run-up & liquidity splits.

Top Learning: OPTIONS_SWEEP Wins -5.5% avg when no squeeze tag vs. -26.6% when squeeze-tension tag (n=6/2) -> Down-weight squeeze-tension alerts (crowded shorts underperform here). Adapt filter — do not discard engine.

Post-Adaptation Cohort (Alerts After 2026-12-16): 0/0 scored trades won (—) · simulated £1,000/alert P&L +£0.00 · 2 open of 2 alerts

## Forward returns

Return = close of the alert's entry session → close N trading sessions later (UK in GBP). Win = +5d return > 0%. Best / worst use the longest horizon each row has.

| Scanner | Alerts | Scored +5d | Win rate | Avg +5d | Avg +10d | Avg +20d | Best | Worst |
|---|---:|---:|---:|---:|---:|---:|---|---|
| COMMERCE | 3 | 3 | 66.7% | +3.20% | — | — | OXM +9.50% (5d) | SAM -0.85% (5d) |
| INSIDER | 8 | 8 | 25.0% | -5.65% | — | — | OFRM +8.61% (5d) | DDS -14.00% (5d) |
| PEAD | 1 | 1 | 0.0% | -12.53% | — | — | AOUT -12.53% (5d) | AOUT -12.53% (5d) |
| UK_RNS | 1 | 1 | 100.0% | +0.36% | — | — | PFD.L +0.36% (5d) | PFD.L +0.36% (5d) |
| OPTIONS | 17 | 8 | 25.0% | -10.58% | — | — | URBN +1.34% (5d) | LOVE -49.83% (5d) |
| MATERIAL_8K | 2 | 2 | 100.0% | +3.17% | — | — | USNA +6.15% (5d) | NUS +0.19% (5d) |
| WIDENET | 46 | 24 | 4.2% | -5.82% | — | — | XPON +62.00% (1d) | ELRY -22.34% (5d) |
| CONFLUENCE | 0 | 0 | — | — | — | — | — | — |
