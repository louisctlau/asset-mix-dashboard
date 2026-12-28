#!/usr/bin/env python3
"""Build data/latest_holdings.csv from live Yahoo Finance fund data.

Writes the top holdings + sector weightings for the equity ETFs the
look-through section can actually cover (SPY, QQQ, IWM). Purpose: when
Yahoo Finance rate-limits Streamlit Cloud (HTTP 429), the look-through
section renders from this snapshot instead of showing 0% coverage —
the app falls back to it and labels the section "as of <date>".

Bond/commodity funds (BND, GLD) publish no Yahoo top-holdings, so they
are deliberately NOT in the snapshot: they stay uncovered by design,
and the app states the coverage ceiling instead of treating them as a
fetch failure.

Columns: as_of, ticker, row_type, symbol, name, pct
  row_type "holding": symbol/name/pct (fraction of the fund) of one of
      the fund's disclosed top-10 holdings.
  row_type "sector":  name = sector label, pct = sector weight
      (fraction of the fund); symbol is empty.

Reads:  live Yahoo Finance (yfinance funds_data) for SPY, QQQ, IWM.
Writes: <repo>/data/latest_holdings.csv (overwrites; rerunnable).

All-or-nothing (2026-12-28, audit item 10): if ANY of SPY/QQQ/IWM
returns no holdings, exits non-zero and leaves any existing
snapshot untouched — a partial snapshot must not overwrite a good
one (the as_of label would claim freshness for missing tickers).
Writes are atomic (temp + rename). Called by scripts/build_latest_gex_chains.py
so the 17:00 archive job refreshes it daily without a cron change;
also runnable standalone.

Requires yfinance — run with the USMS venv python
(~/workspace/projects/us-market-sentiment/.venv/bin/python); system
python3 does not have it.
"""
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
OUT = REPO / "data" / "latest_holdings.csv"

TICKERS = ["SPY", "QQQ", "IWM"]


def build(out: Path = OUT) -> tuple[Path, str, list[str]]:
    """Fetch holdings + sectors for TICKERS, write the snapshot CSV.

    Returns (path, as_of, tickers_written). Raises RuntimeError if
    any ticker returned no holdings (existing file left untouched).
    """
    import lookthrough_v3 as lt

    as_of = datetime.now(ZoneInfo("America/Toronto")).date().isoformat()
    rows: list[dict] = []
    written: list[str] = []
    for ticker in TICKERS:
        info = lt.fetch_ticker_info(ticker)
        if info.get("kind") != "fund" or info.get("holdings") is None:
            raise RuntimeError(
                f"no holdings for {ticker} — refusing to overwrite "
                "the snapshot with a partial one")
        for _, r in info["holdings"].iterrows():
            rows.append({"as_of": as_of, "ticker": ticker,
                         "row_type": "holding", "symbol": r["symbol"],
                         "name": r["name"], "pct": float(r["pct"])})
        for sec, w in (info.get("sectors") or {}).items():
            rows.append({"as_of": as_of, "ticker": ticker,
                         "row_type": "sector", "symbol": "",
                         "name": sec, "pct": float(w)})
        written.append(ticker)
    if written != TICKERS:
        raise RuntimeError(
            f"holdings fetched for {written}, expected {TICKERS}; "
            "snapshot not written")
    df = pd.DataFrame(rows, columns=["as_of", "ticker", "row_type",
                                     "symbol", "name", "pct"])
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=out.parent,
                               prefix=out.name + ".tmp.")
    os.close(fd)
    try:
        df.to_csv(tmp, index=False)
        with open(tmp, "rb") as fh:
            os.fsync(fh.fileno())
        os.replace(tmp, out)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    print(f"wrote {out}: {len(df)} rows, as of {as_of}, "
          f"tickers {written}")
    return out, as_of, written


def main() -> None:
    build()


if __name__ == "__main__":
    main()
