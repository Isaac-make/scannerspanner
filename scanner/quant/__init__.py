"""Institutional quant suite: slow, rules-based engines that never push to the phone.

  alpha_model       cross-sectional alpha: sector-neutral residual momentum, SUE and Sloan accrual z-scores
                    + the 2021-2026 monthly walk-forward backtest
  portfolio_engine  20-name sector-neutral, inverse-idiosyncratic-variance portfolio (monthly rebuild)
  universe          config/qvm_universe.yaml (S&P 500 + FTSE 100, 11 GICS sectors)
  revisions         analyst earnings-revision breadth (a PRE-JUMP confluence voter, digest only)
  regime            SPY / ^FTSE market regime that gates the tactical engines' sizes
  position_sizer    volatility-scaled quarter-Kelly GBP sizes + the portfolio drawdown circuit breaker
"""
