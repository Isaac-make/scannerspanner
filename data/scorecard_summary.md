# 30-day paper ledger scorecard

As of 2026-12-15 · test window 2026-12-07 → 2027-01-06 (day 8 of 30)

## Scoreboard Verdict

Virtual £1,000 per alert, bought at the entry-session close; returns net of a round-trip friction buffer of 0.15% (US) / 0.60% (UK `.L`). Trade return = net +20d once in, else net +5d. Verdict: PROVEN EDGE = expectancy > +0.50% with >= 5 scored; NO EDGE = negative expectancy with >= 5 scored; otherwise TESTING.

| Engine | Alerts | Scored / Open | Hit +5d | Hit +20d | Avg win | Avg loss | Expectancy | £1,000/alert P&L | Verdict |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| COMMERCE | 3 | 3 / 0 | 66.7% | — | +4.85% | -1.00% | +2.90% | +£87.10 | **TESTING** |
| INSIDER | 8 | 4 / 4 | 50.0% | — | +5.67% | -9.93% | -2.13% | -£85.00 | **TESTING** |
| PEAD | 1 | 1 / 0 | 0.0% | — | — | -12.68% | -12.68% | -£126.80 | **TESTING** |
| UK_RNS | 1 | 1 / 0 | 0.0% | — | — | -0.24% | -0.24% | -£2.40 | **TESTING** |
| OPTIONS_SWEEP | 17 | 4 / 13 | 0.0% | — | — | -6.91% | -6.91% | -£276.50 | **TESTING** |
| MATERIAL_8K | 2 | 1 / 1 | 100.0% | — | +6.00% | — | +6.00% | +£60.00 | **TESTING** |
| WIDENET | 40 | 17 / 23 | 0.0% | — | — | -4.83% | -4.83% | -£820.50 | **NO EDGE** |
| CONFLUENCE | 0 | 0 / 0 | — | — | — | — | — | +£0.00 | **TESTING** |

All engines: 5/31 winning trades, simulated P&L -£1,164.10.

## Engine Learnings & Recommended Adaptations

Why each engine wins or loses, from its scored trades (net of friction): hold-time decay (+1d / +5d / +20d), 30-day run-up before the alert (< +5% vs > +8%), liquidity (< $500M / < £400M or London vs mid / large cap), squeeze-tension tag, and confluence (a second engine within 45 days). Engines are adapted, never discarded.

- **COMMERCE**: Collecting sample (3/5 scored) — tracking hold-time decay, prior run-up & liquidity splits.
- **INSIDER**: Collecting sample (4/5 scored) — tracking hold-time decay, prior run-up & liquidity splits.
- **PEAD**: Collecting sample (1/5 scored) — tracking hold-time decay, prior run-up & liquidity splits.
- **UK_RNS**: Collecting sample (1/5 scored) — tracking hold-time decay, prior run-up & liquidity splits.
- **OPTIONS_SWEEP**: Collecting sample (4/5 scored) — tracking hold-time decay, prior run-up & liquidity splits.
- **MATERIAL_8K**: Collecting sample (1/5 scored) — tracking hold-time decay, prior run-up & liquidity splits.
- **WIDENET** (17 scored): #1 winning sub-filter: Wins -4.7% avg when no squeeze tag vs. -6.1% when squeeze-tension tag (n=15/2) · #1 parameter adjustment: Down-weight squeeze-tension alerts (crowded shorts underperform here) **Adapt filter — do not discard engine.**
  - hold: +20d not in yet (0/2 trades)
  - run up: needs 2+ trades each side (16 / 1)
  - liquidity: needs 2+ trades each side (4 / 0)
  - squeeze: Wins -4.7% avg when no squeeze tag vs. -6.1% when squeeze-tension tag (n=15/2)
  - confluence: needs 2+ trades each side (0 / 17)
- **CONFLUENCE**: Collecting sample (0/5 scored) — tracking hold-time decay, prior run-up & liquidity splits.

Top Learning: WIDENET Wins -4.7% avg when no squeeze tag vs. -6.1% when squeeze-tension tag (n=15/2) -> Down-weight squeeze-tension alerts (crowded shorts underperform here). Adapt filter — do not discard engine.

## Forward returns

Return = close of the alert's entry session → close N trading sessions later (UK in GBP). Win = +5d return > 0%. Best / worst use the longest horizon each row has.

| Scanner | Alerts | Scored +5d | Win rate | Avg +5d | Avg +10d | Avg +20d | Best | Worst |
|---|---:|---:|---:|---:|---:|---:|---|---|
| COMMERCE | 3 | 3 | 66.7% | +3.20% | — | — | OXM +9.50% (5d) | SAM -0.85% (5d) |
| INSIDER | 8 | 4 | 50.0% | -1.98% | — | — | OFRM +8.61% (5d) | BLMN -10.63% (5d) |
| PEAD | 1 | 1 | 0.0% | -12.53% | — | — | AOUT -12.53% (5d) | AOUT -12.53% (5d) |
| UK_RNS | 1 | 1 | 100.0% | +0.36% | — | — | PFD.L +0.36% (5d) | PFD.L +0.36% (5d) |
| OPTIONS | 17 | 4 | 0.0% | -6.76% | — | — | CELH +0.38% (1d) | LOVE -50.26% (1d) |
| MATERIAL_8K | 2 | 1 | 100.0% | +6.15% | — | — | USNA +6.15% (5d) | NUS +1.16% (1d) |
| WIDENET | 40 | 17 | 0.0% | -4.65% | — | — | VAC +1.63% (1d) | USAR -13.31% (1d) |
| CONFLUENCE | 0 | 0 | — | — | — | — | — | — |
