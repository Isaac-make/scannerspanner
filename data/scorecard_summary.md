# 30-day paper ledger scorecard

As of 2026-12-28 · test window 2026-12-07 → 2027-01-06 (day 21 of 30)

## Scoreboard Verdict

Virtual £1,000 per alert, bought at the entry-session close; returns net of a round-trip friction buffer of 0.15% (US) / 0.60% (UK `.L`). Trade return = net +20d once in, else net +5d. Verdict: PROVEN EDGE = expectancy > +0.50% with >= 5 scored; NO EDGE = negative expectancy with >= 5 scored; otherwise TESTING.

| Engine | Alerts | Scored / Open | Hit +5d | Hit +20d | Avg win | Avg loss | Expectancy | £1,000/alert P&L | Verdict |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| COMMERCE | 8 | 3 / 5 | 66.7% | — | +4.85% | -1.00% | +2.90% | +£87.10 | **TESTING** |
| INSIDER | 8 | 7 / 1 | 28.6% | — | +5.67% | -8.72% | -4.61% | -£322.50 | **NO EDGE** |
| PEAD | 1 | 1 / 0 | 0.0% | — | — | -12.68% | -12.68% | -£126.80 | **TESTING** |
| UK_RNS | 3 | 1 / 2 | 0.0% | — | — | -0.24% | -0.24% | -£2.40 | **TESTING** |
| OPTIONS_SWEEP | 17 | 17 / 0 | 17.6% | — | +5.20% | -7.58% | -5.33% | -£905.90 | **NO EDGE** |
| MATERIAL_8K | 2 | 2 / 0 | 100.0% | — | +3.02% | — | +3.02% | +£60.40 | **TESTING** |
| WIDENET | 28 | 25 / 3 | 8.0% | — | +5.11% | -5.59% | -4.73% | -£1,182.80 | **NO EDGE** |
| CONFLUENCE | 7 | 0 / 7 | — | — | — | — | — | +£0.00 | **TESTING** |

All engines: 11/56 winning trades, simulated P&L -£2,392.90.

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
- **OPTIONS_SWEEP** (17 scored): #1 winning sub-filter: Wins -2.6% avg when no squeeze tag vs. -17.9% when squeeze-tension tag (n=14/3) · #1 parameter adjustment: Down-weight squeeze-tension alerts (crowded shorts underperform here) **Adapt filter — do not discard engine.**
  - hold: +20d not in yet (0/2 trades)
  - run up: needs 2+ trades each side (16 / 0)
  - liquidity: needs 2+ trades each side (11 / 1)
  - squeeze: Wins -2.6% avg when no squeeze tag vs. -17.9% when squeeze-tension tag (n=14/3)
  - confluence: needs 2+ trades each side (1 / 16)
- **MATERIAL_8K**: Collecting sample (2/5 scored) — tracking hold-time decay, prior run-up & liquidity splits.
- **WIDENET** (25 scored): #1 winning sub-filter: Wins -4.6% avg when no squeeze tag vs. -6.1% when squeeze-tension tag (n=23/2) · #1 parameter adjustment: Down-weight squeeze-tension alerts (crowded shorts underperform here) **Adapt filter — do not discard engine.**
  - hold: +20d not in yet (0/2 trades)
  - run up: Wins -4.2% avg when 30d prior run > +8% vs. -4.9% when < +5% (n=2/22)
  - liquidity: needs 2+ trades each side (11 / 0)
  - squeeze: Wins -4.6% avg when no squeeze tag vs. -6.1% when squeeze-tension tag (n=23/2)
  - confluence: needs 2+ trades each side (0 / 25)
- **CONFLUENCE**: Collecting sample (0/5 scored) — tracking hold-time decay, prior run-up & liquidity splits.

Top Learning: OPTIONS_SWEEP Wins -2.6% avg when no squeeze tag vs. -17.9% when squeeze-tension tag (n=14/3) -> Down-weight squeeze-tension alerts (crowded shorts underperform here). Adapt filter — do not discard engine.

Post-Adaptation Cohort (Alerts After 2026-12-16): 1/2 scored trades won (50.0%) · simulated £1,000/alert P&L -£7.70 · 11 open of 13 alerts

## Forward returns

Return = close of the alert's entry session → close N trading sessions later (UK in GBP). Win = +5d return > 0%. Best / worst use the longest horizon each row has.

| Scanner | Alerts | Scored +5d | Win rate | Avg +5d | Avg +10d | Avg +20d | Best | Worst |
|---|---:|---:|---:|---:|---:|---:|---|---|
| COMMERCE | 8 | 3 | 66.7% | +3.20% | +0.95% | — | OXM +7.04% (10d) | SAM -3.24% (10d) |
| INSIDER | 9 | 8 | 25.0% | -5.65% | -1.27% | — | OFRM +22.14% (10d) | DDS -14.11% (10d) |
| PEAD | 1 | 1 | 0.0% | -12.53% | -11.64% | — | AOUT -11.64% (10d) | AOUT -11.64% (10d) |
| UK_RNS | 3 | 1 | 100.0% | +0.36% | +2.80% | — | PFD.L +2.80% (10d) | MARS.L +0.98% (1d) |
| OPTIONS | 17 | 17 | 17.6% | -5.18% | -9.35% | — | PTON +14.04% (5d) | LOVE -47.18% (10d) |
| MATERIAL_8K | 2 | 2 | 100.0% | +3.17% | +3.76% | — | USNA +6.73% (10d) | NUS +0.78% (10d) |
| WIDENET | 58 | 44 | 34.1% | -1.35% | -1.72% | — | XPON +62.00% (1d) | ELRY -28.93% (10d) |
| CONFLUENCE | 7 | 0 | — | — | — | — | OLLI +3.10% (1d) | BLMN -0.87% (1d) |
