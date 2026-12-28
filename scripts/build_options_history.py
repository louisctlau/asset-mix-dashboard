#!/usr/bin/env python3
"""Build data/options_history.csv from the daily options-chain archive.

For each (snapshot_date, ticker) in the archive parquet files, computes:
  - net_gex_m : net dealer gamma exposure in $M per 1-pt move, over the
      nearest 3 expiries. Convention (same as gex_v2.py [gex-v5]):
      GEX = (call_OI * call_gamma - put_OI * put_gamma) * 100 * spot / 1e6
  - gamma_flip : zero-gamma (gamma flip) strike via cumulative-net-GEX
      sign change, same method as gex_v2.gex_by_strike
  - call_wall / put_wall : strikes with max call GEX (>= spot) / min put
      GEX (<= spot)
  - atm_iv : average of call/put CBOE IV at the strike nearest spot, on the
      nearest expiry with >= 7 days to expiry
  - spot : underlying price (median of underlying_price for the date/ticker)
  - put_oi / call_oi / pc_oi : total open interest in puts / calls across
      the full chain (all expiries, OI > 0) and the put/call OI ratio.
      pc_oi feeds the USMS put/call panel; it is a level series, so read
      it against its own recent range, not an absolute 1.0 line — SPY
      puts are structurally heavy for hedging.

Reads:  <archive>/data/chains_YYYY-MM-DD.parquet
        (override with --archive DIR)
Writes: <repo>/data/options_history.csv  (overwrites; rerunnable)

Robustness (2026-12-28, audit item 10): every archive snapshot_date
must be an in-coverage NYSE session day matching its filename (a
holiday/weekend parquet would otherwise add a fake history point —
the Nov 26 / Oct 10, 2026 incidents), the latest date must carry
all 12 tickers, and the rebuilt CSV must not lose rows or dates vs
the existing one. Any failure leaves the existing CSV
byte-identical and exits non-zero. Writes are atomic under a file
lock; guard helpers come from the archive directory
(archive_guard.py) and the bot calendar, fail-closed.

Requires duckdb (pyarrow is broken in this env).
"""
import argparse
import glob
import importlib.util
import re
import sys
from datetime import date
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parent.parent
DEFAULT_ARCHIVE = (Path.home() / "workspace" / "goals" /
                   "asset-mix-analysis-dashboard-and-strategy-tester" /
                   "options-chain-archive" / "data")
OUT = REPO / "data" / "options_history.csv"

COLS = ["snapshot_date", "ticker", "expiry", "option_type", "strike",
        "open_interest", "gamma", "iv", "underlying_price"]

EXPECTED_TICKERS = ["NVDA", "AMD", "MU", "AAPL", "META", "GOOG", "SPY",
                    "QQQ", "IWM", "SPX", "RUT", "NDX"]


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


def load_archive(archive: Path, guard=None, cal=None) -> pd.DataFrame:
    files = sorted(glob.glob(str(archive / "chains_*.parquet")))
    if not files:
        raise RuntimeError(f"no archive parquet files in {archive}")
    parts = []
    for f in files:
        m = re.search(r"chains_(\d{4}-\d{2}-\d{2})\.parquet$", f)
        if not m:
            raise RuntimeError(f"cannot parse date from {f}")
        filename_date = m.group(1)
        if guard is not None:
            # Fake-point guard: weekend/holiday or out-of-coverage
            # snapshot dates refuse the whole build, loudly.
            guard.require_session_date(
                cal, date.fromisoformat(filename_date),
                what=f"archive file {Path(f).name}")
        cols = ", ".join(COLS)
        part = duckdb.query(f"SELECT {cols} FROM '{f}'").fetchdf()
        snaps = sorted({str(v)[:10]
                        for v in part["snapshot_date"].unique()})
        if snaps != [filename_date]:
            raise RuntimeError(
                f"{Path(f).name}: snapshot_date values {snaps} do "
                f"not match filename date {filename_date}")
        parts.append(part)
    df = pd.concat(parts, ignore_index=True)
    df["expiry"] = pd.to_datetime(df["expiry"])
    df["snapshot_date"] = pd.to_datetime(df["snapshot_date"]).dt.date
    latest = df["snapshot_date"].max()
    latest_tickers = sorted(
        df.loc[df["snapshot_date"] == latest, "ticker"].unique())
    if latest_tickers != sorted(EXPECTED_TICKERS):
        raise RuntimeError(
            f"latest archive date {latest} tickers {latest_tickers} "
            f"!= expected {sorted(EXPECTED_TICKERS)} — partial "
            "archive, refusing to rebuild history from it")
    return df


def per_ticker_day(g: pd.DataFrame) -> dict | None:
    spot = float(g["underlying_price"].median())
    if not np.isfinite(spot) or spot <= 0:
        return None
    oi_all = g[g["open_interest"].fillna(0) > 0]
    put_oi = float(oi_all.loc[oi_all["option_type"] == "put",
                              "open_interest"].sum())
    call_oi = float(oi_all.loc[oi_all["option_type"] == "call",
                               "open_interest"].sum())
    pc_oi = (round(put_oi / call_oi, 4) if call_oi > 0 else np.nan)
    df = g[(g["open_interest"].fillna(0) > 0)
           & (g["gamma"].fillna(0) > 0)].copy()
    if df.empty:
        return None
    expiries = sorted(df["expiry"].unique())[:3]
    df = df[df["expiry"].isin(expiries)]
    snap = df["snapshot_date"].iloc[0]

    df["sign"] = np.where(df["option_type"] == "call", 1.0, -1.0)
    df["gex_m"] = (df["sign"] * df["gamma"] * df["open_interest"]
                   * 100.0 * spot / 1e6)

    piv = df.pivot_table(index="strike", columns="option_type",
                         values="gex_m", aggfunc="sum").fillna(0.0)
    for c in ("call", "put"):
        if c not in piv.columns:
            piv[c] = 0.0
    piv["net_gex"] = piv["call"] + piv["put"]  # puts already negative
    piv = piv.sort_index()

    net_gex = float(piv["net_gex"].sum())

    above = piv[piv.index >= spot]
    below = piv[piv.index <= spot]
    call_wall = (float(above["call"].idxmax())
                 if not above.empty and (above["call"] > 0).any() else np.nan)
    put_wall = (float(below["put"].idxmin())
                if not below.empty and (below["put"] < 0).any() else np.nan)

    # Zero-gamma: the level above which the running total stays
    # positive — the last strike where it is still negative. A
    # negative→positive crossing that flips straight back is tail
    # noise, not a regime change, and a running total that ends
    # negative has no flip at all (dealers short gamma at every
    # strike). Same rule as the live tab's gex_by_strike (Dec 10,
    # 2026: the old nearest-crossing-in-window rule could still pick
    # a noise crossing, e.g. NVDA's $80 flip on a $0.007M wobble
    # against a -$52M total).
    cumsum = piv["net_gex"].cumsum()
    neg = cumsum < 0
    if bool(neg.iloc[-1]) or not bool(neg.any()):
        gamma_flip = np.nan
    else:
        gamma_flip = float(neg[neg].index.max())

    # ATM IV: nearest expiry with >= 7 days to expiry (use the FULL chain,
    # not the 3-expiry GEX subset — short-dated weeklies would miss it)
    all_exp = sorted(g["expiry"].unique())
    atm_iv = np.nan
    for e in all_exp:
        d = (e.date() - snap).days
        if d < 7:
            continue
        sub = g[(g["expiry"] == e) & (g["open_interest"].fillna(0) > 0)]
        if sub.empty:
            continue
        k0 = float(sub["strike"].iloc[(sub["strike"] - spot).abs().argsort()[:1]].iloc[0])
        ivs = sub[(sub["strike"] == k0) & (sub["iv"].fillna(0) > 0)]["iv"]
        if not ivs.empty:
            atm_iv = float(ivs.mean())
            break

    return {"date": snap.isoformat(), "ticker": g["ticker"].iloc[0],
            "net_gex_m": round(net_gex, 2),
            "gamma_flip": (round(gamma_flip, 2)
                           if np.isfinite(gamma_flip) else ""),
            "call_wall": (round(call_wall, 2)
                          if np.isfinite(call_wall) else ""),
            "put_wall": (round(put_wall, 2)
                         if np.isfinite(put_wall) else ""),
            "atm_iv": round(atm_iv, 4) if np.isfinite(atm_iv) else "",
            "spot": round(spot, 2),
            "put_oi": int(put_oi), "call_oi": int(call_oi),
            "pc_oi": pc_oi if np.isfinite(pc_oi) else ""}



def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--archive", default=str(DEFAULT_ARCHIVE))
    ap.add_argument("--out", default=str(OUT))
    args = ap.parse_args(argv)
    archive = Path(args.archive)
    out_path = Path(args.out)
    try:
        guard = _load_guard(archive)
        cal = guard.load_calendar()
        with guard.file_lock(out_path.parent
                             / ".build_options_history.lock"):
            df = load_archive(archive, guard=guard, cal=cal)
            rows = []
            for (_, _), g in df.groupby(["snapshot_date", "ticker"],
                                        sort=True):
                r = per_ticker_day(g)
                if r:
                    rows.append(r)
            out = pd.DataFrame(
                rows, columns=["date", "ticker", "net_gex_m",
                               "gamma_flip", "call_wall", "put_wall",
                               "atm_iv", "spot", "put_oi", "call_oi",
                               "pc_oi"])
            if out.empty:
                raise RuntimeError("history build produced no rows")
            out = out.sort_values(["ticker", "date"]).reset_index(
                drop=True)
            if out_path.exists():
                try:
                    existing = pd.read_csv(out_path,
                                           usecols=["date", "ticker"])
                except Exception as e:  # noqa: BLE001
                    raise RuntimeError(
                        f"existing {out_path.name} unreadable ({e}) "
                        "— refusing to overwrite it blind") from e
                lost_dates = (set(existing["date"].astype(str))
                              - set(out["date"].astype(str)))
                if lost_dates or len(out) < len(existing):
                    raise RuntimeError(
                        f"rebuilt history would lose data: "
                        f"{len(out)} rows vs {len(existing)} existing, "
                        f"lost dates {sorted(lost_dates)} — refusing "
                        "to overwrite")
            guard.atomic_write_via(
                out_path, lambda tmp: out.to_csv(tmp, index=False))
            n_dates = out["date"].nunique()
            print(f"wrote {out_path}: {len(out)} rows, "
                  f"{n_dates} dates "
                  f"({out['date'].min()} -> {out['date'].max()}), "
                  f"tickers {sorted(out['ticker'].unique())}")
            return 0
    except Exception as e:  # noqa: BLE001 - loud, existing CSV kept
        print(f"BUILD REFUSED/FAILED: {e} — existing "
              f"{out_path.name} untouched; do not push",
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
