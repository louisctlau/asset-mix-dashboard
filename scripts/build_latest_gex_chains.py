#!/usr/bin/env python3
"""Build data/latest_gex_chains.csv from the daily options-chain archive.

Takes the LATEST snapshot in the archive parquet files and writes the
full chains (all expiries, all tickers) as one CSV the apps can read
from the repo's raw GitHub URL. Purpose: when Yahoo Finance rate-limits
Streamlit Cloud (HTTP 429) and CBOE is Cloudflare-blocked, the GEX
charts render from yesterday's close instead of failing — the apps
fall back to this file and label the charts "as of <date> close".

Columns: snapshot_date, ticker, expiry, option_type, strike, bid, ask,
volume, open_interest, iv, delta, gamma, theta, vega, underlying_price,
fetched_at_utc. The fetched_at_utc stamp (added 2026-12-17) lets the
apps caption the archive with its actual snapshot time — the file is
rebuilt hourly intraday, so a date-only label implied a close snapshot
that might be minutes old. Older archive parquets without the column
build with NULLs and consumers fall back to date-only labels.
The greek columns are the archive's model/CBOE values; callers map
delta/gamma/theta/vega onto their own cboe_* names.

Reads:  <archive>/data/chains_YYYY-MM-DD.parquet
        (override with --archive DIR)
Writes: <repo>/data/latest_gex_chains.csv  (overwrites; rerunnable)

Robustness (2026-12-28, audit item 10): the newest parquet is
validated before anything is written — snapshot_date must be an
in-coverage NYSE session day matching the filename, all 12 archive
tickers present with usable spots, and the result must not shrink
below half the existing CSV's rows. Any failure leaves the existing
CSV byte-identical and exits non-zero, so the hourly push step must
not run. Writes are atomic (temp + rename) under a file lock. The
guard helpers are imported from the archive directory
(archive_guard.py); if they or the bot calendar are unavailable the
build refuses loudly (fail-closed) rather than publishing blind.

Requires duckdb (pyarrow is broken in this env).
"""
import argparse
import glob
import importlib.util
import math
import re
import sys
from datetime import date
from pathlib import Path

import duckdb
import pandas as pd

REPO = Path(__file__).resolve().parent.parent
DEFAULT_ARCHIVE = (Path.home() / "workspace" / "goals" /
                   "asset-mix-analysis-dashboard-and-strategy-tester" /
                   "options-chain-archive" / "data")
OUT = REPO / "data" / "latest_gex_chains.csv"

COLS = ["snapshot_date", "ticker", "expiry", "option_type", "strike",
        "bid", "ask", "volume", "open_interest", "iv", "delta", "gamma",
        "theta", "vega", "underlying_price", "fetched_at_utc"]

EXPECTED_TICKERS = ["NVDA", "AMD", "MU", "AAPL", "META", "GOOG", "SPY",
                    "QQQ", "IWM", "SPX", "RUT", "NDX"]
MIN_REWRITE_FRACTION = 0.5


def _load_guard(archive_dir: Path):
    """Import archive_guard.py from beside the archive data dir."""
    guard_path = archive_dir.parent / "archive_guard.py"
    if not guard_path.is_file():
        raise RuntimeError(
            f"archive guard not found at {guard_path} — refusing to "
            "build/publish without validation (fail-closed)")
    spec = importlib.util.spec_from_file_location("archive_guard",
                                                  guard_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def validate(df: pd.DataFrame, filename_date: str, guard, cal) -> str:
    """Completeness gate; returns snapshot date. Raises on failure."""
    snaps = sorted({str(v)[:10] for v in df["snapshot_date"].unique()})
    if snaps != [filename_date]:
        raise RuntimeError(
            f"snapshot_date values {snaps} do not match filename "
            f"date {filename_date}")
    guard.require_session_date(cal, date.fromisoformat(filename_date),
                               what="archive snapshot_date")
    got = sorted(df["ticker"].unique())
    if got != sorted(EXPECTED_TICKERS):
        raise RuntimeError(
            f"latest parquet tickers {got} != expected "
            f"{sorted(EXPECTED_TICKERS)} — partial archive, refusing "
            "to publish it as the latest snapshot")
    counts = df.groupby("ticker").size()
    if (counts == 0).any() or len(counts) != len(EXPECTED_TICKERS):
        raise RuntimeError("latest parquet has an empty ticker")
    spots = df.groupby("ticker")["underlying_price"].median()
    bad = [t for t in EXPECTED_TICKERS
           if not math.isfinite(float(spots.get(t, float("nan"))))
           or float(spots[t]) <= 0]
    if bad:
        raise RuntimeError(f"latest parquet unusable spot for {bad}")
    return filename_date



def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--archive", default=str(DEFAULT_ARCHIVE))
    ap.add_argument("--out", default=str(OUT))
    args = ap.parse_args(argv)
    archive = Path(args.archive)
    out_path = Path(args.out)

    files = sorted(glob.glob(str(archive / "chains_*.parquet")))
    if not files:
        print(f"REFUSED: no archive parquet files in {archive}",
              file=sys.stderr)
        return 2
    m = re.search(r"chains_(\d{4}-\d{2}-\d{2})\.parquet$", files[-1])
    if not m:
        print(f"REFUSED: cannot parse date from {files[-1]}",
              file=sys.stderr)
        return 2
    filename_date = m.group(1)

    try:
        guard = _load_guard(archive)
        cal = guard.load_calendar()
        with guard.file_lock(out_path.parent
                             / ".build_latest_gex_chains.lock"):
            have = {r[0] for r in duckdb.query(
                f"DESCRIBE SELECT * FROM '{files[-1]}'").fetchall()}
            cols = ", ".join(c if c in have else f"NULL AS {c}"
                             for c in COLS)
            df = duckdb.query(
                f"SELECT {cols} FROM '{files[-1]}'").fetchdf()
            snap = validate(df, filename_date, guard, cal)
            df = df.sort_values(["ticker", "expiry", "option_type",
                                 "strike"]).reset_index(drop=True)
            if out_path.exists():
                with open(out_path) as fh:
                    existing_rows = max(sum(1 for _ in fh) - 1, 0)
                if len(df) < MIN_REWRITE_FRACTION * existing_rows:
                    raise RuntimeError(
                        f"new snapshot {len(df)} rows vs "
                        f"{existing_rows} in existing {out_path.name} "
                        f"(<{MIN_REWRITE_FRACTION:.0%}) — refusing to "
                        "overwrite a good CSV with a degraded build")
            guard.atomic_write_via(
                out_path, lambda tmp: df.to_csv(tmp, index=False))
            print(f"wrote {out_path}: {len(df)} rows, snapshot {snap}, "
                  f"tickers {sorted(df['ticker'].unique())}")
    except Exception as e:  # noqa: BLE001 - loud, existing CSV kept
        print(f"BUILD REFUSED/FAILED: {e} — existing "
              f"{out_path.name} untouched; do not push",
              file=sys.stderr)
        return 1

    # Holdings snapshot for the look-through fallback (added 2026-11-29).
    # Same daily refresh, same push — the app renders holdings from
    # data/latest_holdings.csv when the live Yahoo fetch fails. Guarded:
    # a holdings failure (e.g. Yahoo 429, or yfinance missing in this
    # interpreter) must never break the GEX rebuild above, and a failed
    # build leaves yesterday's snapshot in place.
    if out_path != OUT:
        print("note: --out override, holdings snapshot not rebuilt")
        return 0
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import build_latest_holdings
        build_latest_holdings.build()
    except Exception as e:  # noqa: BLE001 - warn, don't fail the GEX job
        print(f"WARNING: holdings snapshot NOT refreshed: {e}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
