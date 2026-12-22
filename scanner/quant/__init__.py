"""Institutional quant suite: slow, rules-based engines that never push to the phone.

  qvm_portfolio   QVM core portfolio (25 uncorrelated equal weights) + 2021-2026 walk-forward backtest
  revisions       analyst earnings-revision breadth (a PRE-JUMP confluence voter, digest only)
  pairs           same-sector pair spread Z-score radar (watch-only divergences)
  position_sizer  volatility-scaled quarter-Kelly GBP sizes + the portfolio drawdown circuit breaker
"""
