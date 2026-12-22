"""The QVM multi-sector universe: config/qvm_universe.yaml (the largest 400 S&P 500 names + FTSE 100).

Kept apart from config/universe.yaml, the 260-ticker consumer universe the commerce scanner and
the other engines use. Every entry carries its GICS sector (S&P 500: Wikipedia's GICS column;
FTSE 100: Yahoo's sector, which uses the same eleven sectors under other names) so the QVM
portfolio can cap any one sector at 4 of its 25 holdings.

Refresh the checked-in list (network: Wikipedia + Yahoo):
    python -m scanner.quant.universe
It writes config/qvm_universe.yaml only; review the diff before committing it.
"""
from __future__ import annotations

import io
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import yaml

from ..config import CONFIG_DIR

FILE = "qvm_universe.yaml"
SECTORS = ("Information Technology", "Health Care", "Financials", "Industrials", "Energy", "Consumer Staples",
           "Consumer Discretionary", "Materials", "Utilities", "Real Estate", "Communication Services")
YAHOO_SECTOR = {"Technology": "Information Technology", "Healthcare": "Health Care",
                "Financial Services": "Financials", "Industrials": "Industrials", "Energy": "Energy",
                "Consumer Defensive": "Consumer Staples", "Consumer Cyclical": "Consumer Discretionary",
                "Basic Materials": "Materials", "Utilities": "Utilities", "Real Estate": "Real Estate",
                "Communication Services": "Communication Services"}
US_KEEP = 400                           # the largest S&P 500 members by market cap (+ FTSE 100 = ~500)
SECOND_CLASS = {"GOOG", "FOX", "NWS"}  # the S&P 500 lists both share classes: keep GOOGL, FOXA, NWSA


def path(config_dir=None) -> Path:
    return Path(config_dir or CONFIG_DIR) / FILE


def companies(config_dir=None) -> list[dict]:
    """[{ticker, name, sector, index}] from config/qvm_universe.yaml."""
    with open(path(config_dir), encoding="utf-8") as f:
        return (yaml.safe_load(f) or {}).get("companies", []) or []


def tickers(config_dir=None) -> list[str]:
    return sorted({c["ticker"] for c in companies(config_dir)})


def sectors(config_dir=None) -> dict[str, str]:
    return {c["ticker"]: c.get("sector") or "Unknown" for c in companies(config_dir)}


def yahoo_us(sym: str) -> str:
    return sym.strip().replace(".", "-")             # BRK.B -> BRK-B


def yahoo_uk(epic: str) -> str:
    e = epic.strip().rstrip(".").replace(".", "-")   # RR. -> RR.L, BT.A -> BT-A.L
    return f"{e}.L"


def _tables(url: str):
    import pandas as pd
    import requests
    r = requests.get(url, headers={"User-Agent": "scannerspanner-universe/1.0"}, timeout=30)
    r.raise_for_status()
    return pd.read_html(io.StringIO(r.text))


def build(info_fn=None) -> dict:
    """Network: the current S&P 500 (GICS sectors; the largest US_KEEP by Yahoo market cap) + FTSE 100
    (Yahoo sectors, mapped to GICS)."""
    if info_fn is None:
        from .. import marketdata
        info_fn = marketdata.info
    out, missing = [], []
    sp = _tables("https://en.wikipedia.org/wiki/List_of_S%26P_500_companies")[0]
    for _, r in sp.iterrows():
        if str(r["Symbol"]).strip() in SECOND_CLASS:
            continue
        out.append({"ticker": yahoo_us(str(r["Symbol"])), "name": str(r["Security"]), "sector": str(r["GICS Sector"]),
                    "index": "S&P 500"})

    def cap(t):
        try:
            return float((info_fn(t) or {}).get("marketCap") or 0)
        except Exception:
            return 0.0
    import concurrent.futures as cf
    with cf.ThreadPoolExecutor(max_workers=8) as ex:
        caps = dict(zip([c["ticker"] for c in out], ex.map(cap, [c["ticker"] for c in out])))
    out = sorted(out, key=lambda c: -caps[c["ticker"]])[:US_KEEP]
    ft = next(t for t in _tables("https://en.wikipedia.org/wiki/FTSE_100_Index") if "Ticker" in t.columns)
    for _, r in ft.iterrows():
        t = yahoo_uk(str(r["Ticker"]))
        try:
            sec = YAHOO_SECTOR.get((info_fn(t) or {}).get("sector") or "")
        except Exception:
            sec = None
        if not sec:
            missing.append(t)
            continue
        out.append({"ticker": t, "name": str(r["Company"]), "sector": sec, "index": "FTSE 100"})
    return {"companies": sorted(out, key=lambda c: c["ticker"]), "missing": missing}


def write(doc: dict, config_dir=None) -> Path:
    counts = {s: sum(c["sector"] == s for c in doc["companies"]) for s in SECTORS}
    head = ["# QVM multi-sector universe (scanner/quant/universe.py). NOT the consumer universe.yaml.",
            f"# Built {datetime.now(timezone.utc):%Y-%m-%d} from Wikipedia's S&P 500 (GICS sector; the largest {US_KEEP} by Yahoo",
            "# market cap) and FTSE 100 constituent lists; FTSE sectors from Yahoo, mapped onto the eleven GICS sectors.",
            f"# {len(doc['companies'])} companies: " + ", ".join(f"{s} {n}" for s, n in counts.items()),
            "# Refresh: python -m scanner.quant.universe   (review the diff before committing)", ""]
    p = path(config_dir)
    p.write_text("\n".join(head) + yaml.safe_dump({"companies": doc["companies"]}, sort_keys=False,
                                                  allow_unicode=True, width=200), encoding="utf-8", newline="\n")
    return p


if __name__ == "__main__":
    d = build()
    print(f"{len(d['companies'])} companies; FTSE tickers without a Yahoo sector (left out): {d['missing'] or 'none'}")
    print(f"wrote {write(d)}")
