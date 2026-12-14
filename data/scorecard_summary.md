# 30-day paper ledger scorecard

As of 2026-12-14 · test window 2026-12-07 → 2027-01-06 (day 7 of 30)

## Scoreboard Verdict

Virtual £1,000 per alert, bought at the entry-session close; returns net of a round-trip friction buffer of 0.15% (US) / 0.60% (UK `.L`). Trade return = net +20d once in, else net +5d. Verdict: PROVEN EDGE = expectancy > +0.50% with >= 5 scored; NO EDGE = negative expectancy with >= 5 scored; otherwise TESTING.

| Engine | Alerts | Scored / Open | Hit +5d | Hit +20d | Avg win | Avg loss | Expectancy | £1,000/alert P&L | Verdict |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| COMMERCE | 3 | 1 / 2 | 100.0% | — | +9.35% | — | +9.35% | +£93.50 | **TESTING** |
| INSIDER | 8 | 0 / 8 | — | — | — | — | — | +£0.00 | **TESTING** |
| PEAD | 1 | 1 / 0 | 0.0% | — | — | -12.68% | -12.68% | -£126.80 | **TESTING** |
| UK_RNS | 1 | 0 / 1 | — | — | — | — | — | +£0.00 | **TESTING** |
| OPTIONS_SWEEP | 17 | 1 / 16 | 0.0% | — | — | -0.98% | -0.98% | -£9.80 | **TESTING** |
| MATERIAL_8K | 2 | 0 / 2 | — | — | — | — | — | +£0.00 | **TESTING** |
| WIDENET | 33 | 9 / 24 | 0.0% | — | — | -3.28% | -3.28% | -£294.90 | **NO EDGE** |
| CONFLUENCE | 0 | 0 / 0 | — | — | — | — | — | +£0.00 | **TESTING** |

All engines: 1/12 winning trades, simulated P&L -£338.00.

## Engine Learnings & Recommended Adaptations

Why each engine wins or loses, from its scored trades (net of friction): hold-time decay (+1d / +5d / +20d), 30-day run-up before the alert (< +5% vs > +8%), liquidity (< $500M / < £400M or London vs mid / large cap), squeeze-tension tag, and confluence (a second engine within 45 days). Engines are adapted, never discarded.

- **COMMERCE**: Collecting sample (1/5 scored) — tracking hold-time decay, prior run-up & liquidity splits.
- **INSIDER**: Collecting sample (0/5 scored) — tracking hold-time decay, prior run-up & liquidity splits.
- **PEAD**: Collecting sample (1/5 scored) — tracking hold-time decay, prior run-up & liquidity splits.
- **UK_RNS**: Collecting sample (0/5 scored) — tracking hold-time decay, prior run-up & liquidity splits.
- **OPTIONS_SWEEP**: Collecting sample (1/5 scored) — tracking hold-time decay, prior run-up & liquidity splits.
- **MATERIAL_8K**: Collecting sample (0/5 scored) — tracking hold-time decay, prior run-up & liquidity splits.
- **WIDENET** (9 scored): 9 scored, no split decisive yet: each side of a split needs 2+ trades. **Adapt filter — do not discard engine.**
  - hold: +20d not in yet (0/2 trades)
  - run up: needs 2+ trades each side (9 / 0)
  - liquidity: needs 2+ trades each side (0 / 0)
  - squeeze: needs 2+ trades each side (1 / 8)
  - confluence: needs 2+ trades each side (0 / 9)
- **CONFLUENCE**: Collecting sample (0/5 scored) — tracking hold-time decay, prior run-up & liquidity splits.

## Forward returns

Return = close of the alert's entry session → close N trading sessions later (UK in GBP). Win = +5d return > 0%. Best / worst use the longest horizon each row has.

| Scanner | Alerts | Scored +5d | Win rate | Avg +5d | Avg +10d | Avg +20d | Best | Worst |
|---|---:|---:|---:|---:|---:|---:|---|---|
| COMMERCE | 3 | 1 | 100.0% | +9.50% | — | — | OXM +9.50% (5d) | SAM -0.05% (1d) |
| INSIDER | 8 | 0 | — | — | — | — | BOOT +2.31% (1d) | CTRN -5.68% (1d) |
| PEAD | 1 | 1 | 0.0% | -12.53% | — | — | AOUT -12.53% (5d) | AOUT -12.53% (5d) |
| UK_RNS | 1 | 0 | — | — | — | — | PFD.L +0.15% (1d) | PFD.L +0.15% (1d) |
| OPTIONS | 17 | 1 | 0.0% | -0.83% | — | — | TPR +2.66% (1d) | LOVE -50.26% (1d) |
| MATERIAL_8K | 2 | 0 | — | — | — | — | NUS +1.16% (1d) | USNA +0.75% (1d) |
| WIDENET | 33 | 9 | 0.0% | -3.13% | — | — | RYAM +4.35% (1d) | NAVN -6.94% (1d) |
| CONFLUENCE | 0 | 0 | — | — | — | — | — | — |
