# 30-day paper ledger scorecard

As of 2026-12-11 · test window 2026-12-07 → 2027-01-06 (day 4 of 30)

## Scoreboard Verdict

Virtual £1,000 per alert, bought at the entry-session close; returns net of a round-trip friction buffer of 0.15% (US) / 0.60% (UK `.L`). Trade return = net +20d once in, else net +5d. Verdict: PROVEN EDGE = expectancy > +0.50% with >= 5 scored; NO EDGE = negative expectancy with >= 5 scored; otherwise TESTING.

| Engine | Alerts | Scored / Open | Hit +5d | Hit +20d | Avg win | Avg loss | Expectancy | £1,000/alert P&L | Verdict |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| COMMERCE | 3 | 0 / 3 | — | — | — | — | — | +£0.00 | **TESTING** |
| INSIDER | 8 | 0 / 8 | — | — | — | — | — | +£0.00 | **TESTING** |
| PEAD | 1 | 0 / 1 | — | — | — | — | — | +£0.00 | **TESTING** |
| UK_RNS | 1 | 0 / 1 | — | — | — | — | — | +£0.00 | **TESTING** |
| OPTIONS_SWEEP | 12 | 0 / 12 | — | — | — | — | — | +£0.00 | **TESTING** |
| MATERIAL_8K | 2 | 0 / 2 | — | — | — | — | — | +£0.00 | **TESTING** |
| WIDENET | 29 | 0 / 29 | — | — | — | — | — | +£0.00 | **TESTING** |
| CONFLUENCE | 0 | 0 / 0 | — | — | — | — | — | +£0.00 | **TESTING** |

All engines: 0/0 winning trades, simulated P&L +£0.00.

## Engine Learnings & Recommended Adaptations

Why each engine wins or loses, from its scored trades (net of friction): hold-time decay (+1d / +5d / +20d), 30-day run-up before the alert (< +5% vs > +8%), liquidity (< $500M / < £400M or London vs mid / large cap), squeeze-tension tag, and confluence (a second engine within 45 days). Engines are adapted, never discarded.

- **COMMERCE**: Collecting sample (0/5 scored) — tracking hold-time decay, prior run-up & liquidity splits.
- **INSIDER**: Collecting sample (0/5 scored) — tracking hold-time decay, prior run-up & liquidity splits.
- **PEAD**: Collecting sample (0/5 scored) — tracking hold-time decay, prior run-up & liquidity splits.
- **UK_RNS**: Collecting sample (0/5 scored) — tracking hold-time decay, prior run-up & liquidity splits.
- **OPTIONS_SWEEP**: Collecting sample (0/5 scored) — tracking hold-time decay, prior run-up & liquidity splits.
- **MATERIAL_8K**: Collecting sample (0/5 scored) — tracking hold-time decay, prior run-up & liquidity splits.
- **WIDENET**: Collecting sample (0/5 scored) — tracking hold-time decay, prior run-up & liquidity splits.
- **CONFLUENCE**: Collecting sample (0/5 scored) — tracking hold-time decay, prior run-up & liquidity splits.

## Forward returns

Return = close of the alert's entry session → close N trading sessions later (UK in GBP). Win = +5d return > 0%. Best / worst use the longest horizon each row has.

| Scanner | Alerts | Scored +5d | Win rate | Avg +5d | Avg +10d | Avg +20d | Best | Worst |
|---|---:|---:|---:|---:|---:|---:|---|---|
| COMMERCE | 3 | 0 | — | — | — | — | OXM +0.95% (1d) | SAM -0.05% (1d) |
| INSIDER | 8 | 0 | — | — | — | — | BOOT +2.31% (1d) | CTRN -5.68% (1d) |
| PEAD | 1 | 0 | — | — | — | — | AOUT -3.53% (1d) | AOUT -3.53% (1d) |
| UK_RNS | 1 | 0 | — | — | — | — | PFD.L +0.15% (1d) | PFD.L +0.15% (1d) |
| OPTIONS | 12 | 0 | — | — | — | — | TPR +2.66% (1d) | LOVE -50.26% (1d) |
| MATERIAL_8K | 2 | 0 | — | — | — | — | NUS +1.16% (1d) | USNA +0.75% (1d) |
| WIDENET | 29 | 0 | — | — | — | — | RYAM +4.35% (1d) | NAVN -6.94% (1d) |
| CONFLUENCE | 0 | 0 | — | — | — | — | — | — |
