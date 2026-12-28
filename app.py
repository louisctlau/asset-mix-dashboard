"""Portfolio Lab — hypothetical asset-mix analysis + Black-Scholes strategy tester.

Asset Mix: define a hypothetical portfolio (tickers + target weights) and see
what it would have done on Yahoo Finance total-return data.

Strategy Tester: backtest stock/option strategies on historical prices with
options priced by Black-Scholes (European, no early exercise, no bid/ask).

Options Analytics: greeks (delta, gamma, theta, vanna, charm) and the
volatility surface (smile, skew, term structure) on the live Yahoo
Finance option chain (~15 min delayed quotes; hourly archive snapshot
as fallback — CBOE is Cloudflare-blocked).
"""
import re
import time
from datetime import date, datetime, timezone
from urllib.parse import quote
from zoneinfo import ZoneInfo
from pathlib import Path

import numpy as np
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st
import yfinance as yf

import option_chains_v4 as chains
import gex_v3 as gex
import strategy_v4 as stg
import volsurface_v2 as vol
import glossary as gl
import iv_history_v3 as ivh
import montecarlo_v2 as mc
import presets
import strategy_compare_v2 as scmp
import lookthrough_v3 as lt
from yahoo_session_v2 import yahoo_sessions
import stress

st.set_page_config(page_title="Portfolio Lab", layout="wide")
# Sidebar nav is hidden: the app is tool-based, and the changelog page is
# reached via the link at the bottom of the sidebar (USMS pattern).
st.markdown("<style>[data-testid='stSidebarNav']{display:none;}</style>",
            unsafe_allow_html=True)

PERIODS = {"1Y": "1y", "3Y": "3y", "5Y": "5y", "10Y": "10y", "Max": "max"}
TRADING_DAYS = 252

DISCLAIMER = "For educational and experimental purposes only. Not investment advice."

SHARE_BASE = "https://asset-mix-dashboard-yq6uafox6qw4efjtqrnjat.streamlit.app"


def show_disclaimer():
    st.markdown(
        '<p style="color:#ff4b4b; font-size:0.85rem;">' + DISCLAIMER + "</p>",
        unsafe_allow_html=True,
    )


DEFAULT_HOLDINGS = pd.DataFrame(
    {"Ticker": ["SPY", "QQQ", "BND", "GLD"], "Weight %": [50.0, 10.0, 30.0, 10.0]}
)

_CLASS_SHARE = re.compile(r"^([A-Z]+)\.([A-Z])$")


def _norm_ticker(t) -> str:
    """Normalise a user-entered ticker for Yahoo Finance.

    Class shares use a dash on Yahoo (BRK.B -> BRK-B, BF.A -> BF-A);
    only a single-letter suffix is converted, so exchange suffixes
    where the dot is correct (RY.TO, etc.) pass through untouched.
    """
    t = str(t).strip().upper()
    m = _CLASS_SHARE.match(t)
    return f"{m.group(1)}-{m.group(2)}" if m else t


def _toronto_today() -> date:
    return datetime.now(ZoneInfo("America/Toronto")).date()


def _business_days_elapsed(d: date, today: date) -> int:
    """Weekdays in [d, today): Fri->Mon is 1, Fri->Tue is 2."""
    if today <= d:
        return 0
    return int(np.busday_count(d, today))


def _stale_archive_sources(today, hist_date, chain_date,
                           holdings_date=None):
    """Archive sources more than 2 trading days old (2026-12-12).

    Trading-day threshold, not the audited 3 calendar days: a Friday
    snapshot is 3 calendar days old every Monday and 4 after a long
    weekend, so a calendar rule false-alarms on schedule. More than
    2 trading days elapsed means at least two weekday archive runs
    were missed (Fri snapshot still latest on Wednesday), which a
    live hourly job cannot produce outside a multi-day holiday.
    The daily holdings snapshot joined the alarm 2026-12-14: it froze
    at Dec 11 on the same Yahoo 429 that took closes down, and
    nothing named it.
    """
    out = []
    for label, d in (("options history", hist_date),
                     ("archived chain", chain_date),
                     ("holdings snapshot", holdings_date)):
        if d is not None:
            age = _business_days_elapsed(d, today)
            if age > 2:
                out.append((label, d, age))
    return out


@st.cache_data(ttl=900, show_spinner=False)
def _archived_chain_snapshot_date():
    """Snapshot date of the bundled archived chain, or None.

    Reads the repo copy of data/latest_gex_chains.csv — the hourly
    archive job pushes it and Streamlit Cloud redeploys, so if the
    job dies the bundled date freezes and the alarm below fires.
    """
    try:
        df = pd.read_csv(Path(__file__).resolve().parent / "data"
                         / "latest_gex_chains.csv",
                         usecols=["snapshot_date"])
        return pd.to_datetime(df["snapshot_date"]).max().date()
    except Exception:
        return None


@st.cache_data(ttl=900, show_spinner=False)
def _holdings_snapshot_date():
    """As-of date of the bundled holdings snapshot, or None.

    Same bundled-copy logic as the archived chain: the daily job
    pushes data/latest_holdings.csv and Cloud redeploys, so a dead
    job freezes the bundled date and the alarm below fires.
    """
    try:
        df = pd.read_csv(Path(__file__).resolve().parent / "data"
                         / "latest_holdings.csv",
                         usecols=["as_of"])
        return pd.to_datetime(df["as_of"]).max().date()
    except Exception:
        return None


def _archive_dates():
    """(options_history max date, archived-chain snapshot date,
    holdings snapshot date)."""
    hist = ivh.load_history()
    hist_date = (pd.to_datetime(hist["date"]).max().date()
                 if hist is not None and not hist.empty else None)
    return (hist_date, _archived_chain_snapshot_date(),
            _holdings_snapshot_date())


_hist_date, _chain_date, _holdings_date = _archive_dates()
_stale = _stale_archive_sources(_toronto_today(), _hist_date, _chain_date,
                                _holdings_date)
_closes_asof = None  # last daily-close date, set by Asset Mix / Strategy

st.sidebar.header("Tool")
tool = st.sidebar.radio("Tool",
                        ["Asset Mix", "Strategy Tester", "Options Analytics"],
                        label_visibility="collapsed")

if _stale:
    st.sidebar.warning(
        "⚠️ Archive stale — "
        + "; ".join(f"{label} latest {d:%b %d, %Y} "
                    f"({age} trading days old)"
                    for label, d, age in _stale)
        + ". The archive job may be down; the archive fallbacks "
          "and history panels are frozen at those dates.")


# Failure-caching discipline (2026-12-28, Tier 2 item 9): a fallback
# value (rf=4%, q=0, no earnings date, missing snapshot) must never be
# cached by st.cache_data as if it were a success — previously the
# rf/div-yield/earnings fallbacks and a failed holdings-snapshot read
# were pinned for the full 24h TTL, so one Yahoo 429 at 09:00 froze
# labelled-but-wrong inputs all day with no way to force a retry.
# The pattern (same as USMS): the cached loader raises on failure
# (exceptions are never cached), the wrapper below renders the
# fallback now and remembers the failure in a short negative cache
# so widget reruns don't re-hammer Yahoo's crumb flow on every click;
# after _FAIL_RETRY_S the next visit retries, and ↻ Refresh (below)
# clears both caches immediately. Successful loads keep their TTLs
# (closes/rf/div-yield/earnings/look-through 24h, chains/archive
# 15 min) — only failures stopped being pinned.
_FAIL_RETRY_S = 120
# Process-wide Refresh throttle: the button clears shared caches, so
# without a floor every visitor could force a full Yahoo refetch
# burst at will (the crumb pressure the impersonated-session +
# negative-cache discipline exists to avoid). One forced refresh per
# _REFRESH_MIN_INTERVAL_S across all sessions; a click inside the
# window is told the data was just refreshed instead of refetching.
_REFRESH_MIN_INTERVAL_S = 120


@st.cache_resource(show_spinner=False)
def _freshness_state() -> dict:
    """Process-wide failure/refresh state. This must NOT be a plain
    module global: Streamlit re-executes app.py top-to-bottom on
    every rerun, so a module-level dict/timestamp would reset on
    each widget change — the negative cache would never span two
    reruns and the Refresh throttle would never throttle.
    cache_resource is the process-wide singleton that survives
    reruns and is shared across sessions (matching the shared
    st.cache_data loaders it guards)."""
    return {"fail_cache": {}, "last_refresh": 0.0}


_fail_cache: dict = _freshness_state()["fail_cache"]


def _fallback_load(key, loader, fallback):
    """Run a raise-on-failure cached loader; render `fallback` on
    failure, negative-cached for _FAIL_RETRY_S (see above)."""
    ent = _fail_cache.get(key)
    if ent is not None and time.monotonic() - ent[0] < _FAIL_RETRY_S:
        return ent[1]
    try:
        value = loader()
    except Exception:  # noqa: BLE001 - degraded value, labelled by caller
        _fail_cache[key] = (time.monotonic(), fallback)
        return fallback
    _fail_cache.pop(key, None)
    return value


def _raise_load(key, loader):
    """Run a raise-on-failure cached loader for callers that already
    handle the exception (archive fallback, uncovered ticker). The
    failure is negative-cached for _FAIL_RETRY_S so reruns inside the
    window re-raise instantly instead of refetching; ↻ Refresh
    clears it."""
    ent = _fail_cache.get(key)
    if ent is not None and time.monotonic() - ent[0] < _FAIL_RETRY_S:
        raise RuntimeError(ent[1])
    try:
        value = loader()
    except Exception as e:  # noqa: BLE001 - re-raised for the caller
        _fail_cache[key] = (time.monotonic(), str(e))
        raise
    _fail_cache.pop(key, None)
    return value


@st.cache_data(ttl=86400, show_spinner=False)
def load_closes(tickers: tuple, period: str) -> pd.DataFrame:
    """Adjusted closes (dividends reinvested) for the given tickers.

    Raises RuntimeError if Yahoo returns nothing for any requested ticker.
    Partial frames are never returned, so a transient single-ticker gap can
    never be cached and replayed for the full 24h TTL (exceptions raised
    here are not cached by st.cache_data — the next visit retries fresh).

    Two transports (2026-12-14): Yahoo 429s the plain requests session
    outright ("Crumb fetch rate-limited") while the Chrome-impersonating
    curl_cffi session works, so attempts run impersonated first, plain
    second, then one retry of the first transport — the same ≤3 bounded
    attempts as before, just not all on the dead transport. A slow
    failure (timeout/tarpit) is never retried on any transport.
    """
    sessions = yahoo_sessions(15)
    attempts = sessions + sessions[:1]
    last_err = None
    for session in attempts:
        _t0 = time.monotonic()
        try:
            # Bounded session (15s/request): a tarpitted Yahoo response
            # must fail, not hang the tab (2026-12-12; the chain fetch
            # was bounded first, this call was not).
            data = yf.download(list(tickers), period=period, auto_adjust=True,
                               progress=False, session=session)
        except Exception as e:  # transient Yahoo failure; next transport
            last_err = e
            if time.monotonic() - _t0 >= 10:
                # Slow failure (timeout/tarpit): never retry it — three
                # 15s timeouts would hang the tab for ~45s. Fast
                # failures (429 etc.) still get their retries.
                break
            continue
        try:
            if isinstance(data.columns, pd.MultiIndex):
                closes = data["Close"]
            else:  # single ticker
                closes = data[["Close"]].rename(
                    columns={"Close": tickers[0]})
            closes = closes.dropna(how="all")
            missing = [t for t in tickers
                       if t not in closes.columns
                       or closes[t].dropna().empty]
        except Exception:  # shapeless response — same as no data
            missing = list(tickers)
        if not missing:
            return closes
        # Empty/partial frame (the 429 shape: yf.download returns
        # nothing instead of raising) — try the next transport.
        last_err = RuntimeError(
            f"Yahoo Finance returned no data for: {', '.join(missing)}")
        if time.monotonic() - _t0 >= 10:
            break
    if isinstance(last_err, RuntimeError):
        raise last_err
    raise RuntimeError(f"Yahoo Finance fetch failed: {last_err}")


@st.cache_data(ttl=900, show_spinner=False)
def _load_chain_bundle_cached(ticker: str):
    chain, spot, src = chains.fetch_chain(ticker)
    if chain.empty or spot is None:
        raise RuntimeError(f"No chain data for {ticker}")
    return chain, spot, datetime.now(timezone.utc), src


def load_chain_bundle(ticker: str):
    """Live option chain + underlying + fetch time + source (15-min cache).

    Raises RuntimeError on fetch failure or an empty chain. The
    failure is never cached for the TTL, but is negative-cached for
    _FAIL_RETRY_S so expiry-select reruns don't refetch a dead Yahoo
    path on every click; callers fall back to the archive meanwhile
    and ↻ Refresh retries immediately.
    """
    return _raise_load(("chain", ticker),
                       lambda: _load_chain_bundle_cached(ticker))


ARCHIVED_CHAIN_URL = ("https://raw.githubusercontent.com/louisctlau/"
                      "asset-mix-dashboard/main/data/latest_gex_chains.csv")
ARCHIVED_HOLDINGS_URL = ("https://raw.githubusercontent.com/louisctlau/"
                         "asset-mix-dashboard/main/data/latest_holdings.csv")


@st.cache_data(ttl=900, show_spinner=False)
def _read_archived_chain_frame_cached():
    for src in (ARCHIVED_CHAIN_URL,
                Path(__file__).resolve().parent / "data"
                / "latest_gex_chains.csv"):
        try:
            df = pd.read_csv(src, parse_dates=["snapshot_date", "expiry"])
            if not df.empty:
                return df
        except Exception:
            continue
    # Raise instead of returning None: a None return was cached for
    # the full 15-min TTL as if it were a successful read.
    raise RuntimeError("archived chain unreadable from both sources")


def _read_archived_chain_frame():
    """Full archived-chain frame (~14 MB), downloaded/parsed once per
    15-min window and sliced per ticker by load_archived_chain —
    previously every ticker re-downloaded and re-parsed the whole CSV.
    Returns None when neither source reads; that failure is only
    negative-cached for _FAIL_RETRY_S, then retried."""
    return _fallback_load(("archived_chain_frame",),
                          _read_archived_chain_frame_cached, None)


def load_archived_chain(ticker: str):
    """Latest archived chain for one ticker (fallback when the live
    Yahoo/CBOE fetch fails — Yahoo 429s Streamlit Cloud's shared IPs
    most days now, and CBOE is Cloudflare-blocked).

    Returns (chain, spot, snapshot_date) in the app's chain schema, or
    None when the ticker is not in the archive. Reads the CSV the
    hourly archive job pushes (data/latest_gex_chains.csv); local copy
    as fallback. The archive's greek columns map onto the app's cboe_*
    names — same shape as the Yahoo path, so vol surface, greeks and
    GEX all render unchanged, just as of the snapshot close.
    """
    df = _read_archived_chain_frame()
    if df is None or df.empty:
        return None
    sub = df[df["ticker"].astype(str).str.upper()
             == ticker.upper()].copy()
    if sub.empty:
        return None
    snap = pd.to_datetime(sub["snapshot_date"].iloc[0]).date()
    spot = float(sub["underlying_price"].median())
    chain = pd.DataFrame({
        "expiry": pd.to_datetime(sub["expiry"]),
        "option_type": sub["option_type"],
        "strike": pd.to_numeric(sub["strike"], errors="coerce"),
        "bid": pd.to_numeric(sub["bid"], errors="coerce"),
        "ask": pd.to_numeric(sub["ask"], errors="coerce"),
        "volume": pd.to_numeric(sub["volume"], errors="coerce"),
        "open_interest": pd.to_numeric(sub["open_interest"],
                                       errors="coerce"),
        "iv": pd.to_numeric(sub["iv"], errors="coerce"),
        "cboe_delta": pd.to_numeric(sub["delta"], errors="coerce"),
        "cboe_gamma": pd.to_numeric(sub["gamma"], errors="coerce"),
        "cboe_theta": pd.to_numeric(sub["theta"], errors="coerce"),
        "cboe_vega": pd.to_numeric(sub["vega"], errors="coerce"),
    }).dropna(subset=["strike"]).reset_index(drop=True)
    if chain.empty:
        return None
    return chain, spot, snap


@st.cache_data(ttl=86400, show_spinner=False)
def _risk_free_rate_measured() -> tuple[float, bool]:
    for session in yahoo_sessions(15):
        try:
            hist = yf.Ticker("^IRX", session=session).history(period="5d")
            if not hist.empty:
                y = float(hist["Close"].iloc[-1]) / 100.0
                if 0.0 < y < 0.25:
                    return y, False
        except Exception:
            continue
    raise RuntimeError("T-bill fetch failed on both transports")


def risk_free_rate() -> tuple[float, bool]:
    """(3M T-bill yield as a fraction, is_fallback).

    4% on any failure, flagged so the UI can label it as a fallback
    instead of printing it as a measured T-bill yield. The fallback
    is negative-cached for _FAIL_RETRY_S only — it used to be cached
    for the full 24h TTL as if measured. Two transports
    (2026-12-14): impersonated first — the plain session 429s.
    """
    return _fallback_load(("risk_free_rate",),
                          _risk_free_rate_measured, (0.04, True))


@st.cache_data(ttl=86400, show_spinner=False)
def _div_yield_measured(ticker: str) -> tuple[float, bool]:
    _, yahoo_sym = chains.resolve_ticker(ticker)
    for session in yahoo_sessions(15):
        try:
            y = (yf.Ticker(yahoo_sym, session=session)
                 .info.get("trailingAnnualDividendYield") or 0.0)
            return min(max(float(y), 0.0), 0.25), False
        except Exception:
            continue
    raise RuntimeError(f"dividend-yield fetch failed for {ticker}")


def div_yield(ticker: str) -> tuple[float, bool]:
    """(trailing dividend yield as a fraction, is_fallback).

    Uses trailingAnnualDividendYield (a true ratio). Note: Yahoo's
    `dividendYield` field is in percent units (e.g. 0.43 for NVDA) and
    must NOT be used directly. Cash indices (^SPX etc.) publish no yield
    field, so q=0 for them (negligible except on long-dated delta) —
    that is a measured zero, not a fallback. Only a failed fetch is
    flagged: q=0 silently moves greeks on dividend payers, so the UI
    labels it. The fallback is negative-cached for _FAIL_RETRY_S
    only — it used to be cached for the full 24h TTL as if measured.
    Two transports (2026-12-14): impersonated first — the plain
    session 429s.
    """
    return _fallback_load(("div_yield", ticker),
                          lambda: _div_yield_measured(ticker),
                          (0.0, True))


@st.cache_data(ttl=86400, show_spinner=False)
def _load_lookthrough_cached(ticker: str) -> dict:
    info = lt.fetch_ticker_info(ticker)
    if info.get("kind") == "unknown":
        raise RuntimeError(f"No holdings data for {ticker}")
    return info


def load_lookthrough(ticker: str) -> dict:
    """Live holdings + sector weights for one ticker (24h cache).

    Raises RuntimeError when Yahoo returns nothing for the ticker — a
    failed fetch is never cached for the TTL, so a later visit
    retries live instead of serving the failure for a day; it is
    negative-cached for _FAIL_RETRY_S so reruns inside the window
    don't refetch every ticker on every widget change. Callers fall
    back to the daily holdings snapshot, then report the ticker
    uncovered. ↻ Refresh retries immediately.
    """
    return _raise_load(("lookthrough", ticker),
                       lambda: _load_lookthrough_cached(ticker))


@st.cache_data(ttl=86400, show_spinner=False)
def _read_holdings_snapshot_cached():
    df = None
    for src in (ARCHIVED_HOLDINGS_URL,
                Path(__file__).resolve().parent / "data"
                / "latest_holdings.csv"):
        try:
            df = pd.read_csv(src)
            break
        except Exception:
            df = None
    if df is None or df.empty or "ticker" not in df.columns:
        # Raise instead of returning (None, None): that return was
        # cached for the full 24h TTL as if the snapshot had read.
        raise RuntimeError("holdings snapshot unreadable")
    as_of = pd.to_datetime(df["as_of"].iloc[0]).date()
    return df, as_of


def _read_holdings_snapshot():
    """Full holdings snapshot (DataFrame, as-of date), or (None, None).

    Reads the CSV the daily archive job pushes
    (data/latest_holdings.csv); local copy as fallback. A failed
    read is negative-cached for _FAIL_RETRY_S only, then retried.
    """
    return _fallback_load(("holdings_snapshot",),
                          _read_holdings_snapshot_cached, (None, None))


def load_archived_lookthrough(ticker: str):
    """Holdings + sectors for one ticker from the daily snapshot.

    Returns (info, as_of) in fetch_ticker_info's shape, or None when
    the ticker is not in the snapshot. Bond/commodity funds (BND, GLD)
    publish no Yahoo top-holdings, so they are deliberately absent —
    they stay uncovered by design, not as a fetch failure.
    """
    df, as_of = _read_holdings_snapshot()
    if df is None:
        return None
    sub = df[df["ticker"].astype(str).str.upper() == ticker.upper()]
    if sub.empty:
        return None
    hold = sub[sub["row_type"] == "holding"]
    holdings = pd.DataFrame({
        "symbol": hold["symbol"].astype(str),
        "name": hold["name"].astype(str),
        "pct": pd.to_numeric(hold["pct"], errors="coerce"),
    }).dropna(subset=["pct"]).reset_index(drop=True) \
        if not hold.empty else None
    sec = sub[sub["row_type"] == "sector"]
    sectors = {str(r["name"]): float(r["pct"]) for _, r in sec.iterrows()} \
        if not sec.empty else None
    if (holdings is None or holdings.empty) and not sectors:
        return None
    return ({"kind": "fund", "holdings": holdings, "sectors": sectors,
             "sector": None}, as_of)


@st.cache_data(ttl=86400, show_spinner=False)
def _next_earnings_measured(ticker: str):
    _, yahoo_sym = chains.resolve_ticker(ticker)
    answered = False
    for session in yahoo_sessions(15):
        try:
            cal = yf.Ticker(yahoo_sym, session=session).calendar
            answered = True
            dates = []
            if isinstance(cal, dict):
                dates = list(cal.get("Earnings Date") or [])
            elif cal is not None and hasattr(cal, "loc"):
                try:
                    dates = list(cal.loc["Earnings Date"])
                except Exception:
                    dates = []
            for d in dates:
                dd = d.date() if hasattr(d, "date") else d
                if isinstance(dd, date):
                    return dd
        except Exception:
            continue
    if answered:
        # Yahoo answered and published no date (index, unconfirmed
        # quarter) — a measured None, cacheable for the TTL.
        return None
    raise RuntimeError(f"earnings-calendar fetch failed for {ticker}")


def next_earnings(ticker: str):
    """Next earnings date (datetime.date) via Yahoo calendar, or None.

    Never raises. The date may be Yahoo's estimate for an unconfirmed
    quarter — callers must label it as such. A failed fetch also
    reads None, but is negative-cached for _FAIL_RETRY_S only — it
    used to pin "no earnings date" for the full 24h TTL. Two
    transports (2026-12-14): impersonated first — the plain session
    429s.
    """
    return _fallback_load(("next_earnings", ticker),
                          lambda: _next_earnings_measured(ticker), None)


# ↻ Refresh (2026-12-28, Tier 2 item 9): Portfolio Lab had no way to
# force freshness — closes/rf/div-yield/earnings/look-through sit in
# 24h caches and chains/archive in 15-min ones, so a stale or
# fallback value could only be waited out. The button clears the
# data-loader caches (not the input-keyed compute caches — simulate/
# stress/Monte Carlo/backtest recompute on their own when the inputs
# change) plus the failure negative cache, then reruns once. It is
# one-shot by construction: no session/process flag stays set, so
# later loads return to the normal TTLs instead of bypassing them
# until container restart (the USMS force-live bug, item 2). The
# process-wide throttle above keeps repeated clicks — by anyone —
# from bursting Yahoo crumb fetches; the impersonated-first
# transport order and per-loader negative cache still apply to the
# refetch itself.
_REFRESH_CLEAR = (load_closes, _load_chain_bundle_cached,
                  _read_archived_chain_frame_cached,
                  _risk_free_rate_measured, _div_yield_measured,
                  _load_lookthrough_cached,
                  _read_holdings_snapshot_cached,
                  _next_earnings_measured,
                  _archived_chain_snapshot_date,
                  _holdings_snapshot_date, ivh.load_history)
if st.sidebar.button("↻ Refresh data", width="stretch"):
    _now = time.monotonic()
    _state = _freshness_state()
    if _now - _state["last_refresh"] < _REFRESH_MIN_INTERVAL_S:
        st.session_state["_refresh_note"] = (
            "Data was refreshed moments ago — showing that fresh "
            "fetch instead of refetching.")
    else:
        _state["last_refresh"] = _now
        for _cached_fn in _REFRESH_CLEAR:
            _cached_fn.clear()
        _fail_cache.clear()
        st.session_state["_refresh_note"] = (
            "Caches cleared — data below is refetched fresh "
            "(Yahoo quotes ~15 min delayed).")
    st.rerun()
_refresh_note = st.session_state.pop("_refresh_note", None)
if _refresh_note:
    st.sidebar.caption(_refresh_note)


@st.cache_data(show_spinner=False)
def simulate(prices: pd.DataFrame, target_w: pd.Series,
             rebalance: str) -> tuple[pd.Series, pd.DataFrame]:
    """Backtest a target-weight portfolio.

    Returns (daily portfolio returns, DataFrame of evolving weights).
    """
    rets = prices.pct_change().dropna()
    if rebalance == "Monthly":
        marks = set(rets.resample("ME").last().index.date)
    elif rebalance == "Quarterly":
        marks = set(rets.resample("QE").last().index.date)
    elif rebalance == "Annual":
        marks = set(rets.resample("YE").last().index.date)
    else:
        marks = set()

    w = target_w / target_w.sum()
    cur = w.copy()
    port_rets, weight_rows = [], []
    for dt, r in rets.iterrows():
        if dt.date() in marks:
            cur = w.copy()
        elif rebalance == "5% bands" and (cur - w).abs().max() > 0.05:
            cur = w.copy()
        port_rets.append(float((cur * r).sum()))
        cur = cur * (1 + r)
        cur = cur / cur.sum()
        weight_rows.append(cur.copy())
    port = pd.Series(port_rets, index=rets.index, name="portfolio")
    whist = pd.DataFrame(weight_rows, index=rets.index)
    return port, whist


@st.cache_data(show_spinner=False)
def _stress_results(prices: pd.DataFrame, weights: pd.Series,
                    rebalance: str) -> list:
    """Stress episodes, cached on inputs (simulate is cached too)."""
    return stress.episode_results(prices, weights, rebalance, simulate)


@st.cache_data(show_spinner=False)
def _mc_paths(monthly: pd.Series) -> pd.DataFrame:
    return mc.simulate(monthly)


@st.cache_data(show_spinner=False)
def _backtest_cached(prices: pd.Series, strat_name: str, dte: int,
                     rf: float, mode: str, eff_iv: float,
                     commission: float, slippage: float) -> pd.DataFrame:
    return stg.backtest(prices, strat_name, dte, rf, mode, eff_iv,
                        commission, slippage)


@st.cache_data(show_spinner=False)
def _compare_cached(prices: pd.Series, dte: int, rf: float, mode: str,
                    eff_iv: float) -> pd.DataFrame:
    return scmp.compare_all(prices, dte, rf, mode, eff_iv)


def _rolling_max_dd(growth: pd.Series) -> pd.Series:
    """Trailing-252d max drawdown, vectorised per window with numpy
    (the old raw=False apply was O(n*252) of Python-level work).
    Identical values: min of w / running-max(w) - 1 inside each
    trailing window."""
    return growth.rolling(TRADING_DAYS).apply(
        lambda w: float(np.min(w / np.maximum.accumulate(w) - 1.0)),
        raw=True)


def _pct(v) -> str:
    return f"{v:.1%}" if v is not None and pd.notna(v) else "—"


def _window_note(raw: pd.DataFrame, used: pd.DataFrame) -> str | None:
    """Name the ticker that truncates the backtest window, if any.

    dropna() inner-joins tickers, so the youngest holding silently
    sets the start date for the whole mix. Returns a caption naming
    the limiting ticker(s) when one history starts later than the
    rest; None when every history covers the window start.
    """
    if raw.empty or used.empty:
        return None
    firsts = {t: raw[t].first_valid_index() for t in raw.columns}
    firsts = {t: d for t, d in firsts.items() if d is not None}
    if len(firsts) < 2:
        return None
    latest = max(firsts.values())
    if latest <= min(firsts.values()):
        return None
    limiting = sorted(t for t, d in firsts.items() if d == latest)
    return (f"Backtest window {used.index[0].date()} → "
            f"{used.index[-1].date()} — limited by "
            f"{', '.join(limiting)}, whose price history starts "
            f"{latest.date()}; earlier data for the other holdings "
            f"is excluded.")


def mix_stats(growth: pd.Series, port_rets: pd.Series) -> dict:
    n = len(port_rets)
    yrs = n / TRADING_DAYS if n else np.nan
    total = growth.iloc[-1] / growth.iloc[0] - 1
    # Annualising a sub-quarter window produces fantasy CAGRs; below
    # ~63 trading days report CAGR as undefined (displayed "—").
    cagr = ((growth.iloc[-1] / growth.iloc[0]) ** (1 / yrs) - 1
            if yrs and n >= 63 else np.nan)
    vol = port_rets.std() * np.sqrt(TRADING_DAYS)
    sharpe = (port_rets.mean() / port_rets.std() * np.sqrt(TRADING_DAYS)
              if port_rets.std() else np.nan)
    dd = growth / growth.cummax() - 1
    yearly = growth.resample("YE").last().pct_change().dropna()
    return {
        "Total return": total,
        "CAGR": cagr,
        "Volatility (ann.)": vol,
        "Sharpe (rf=0)": sharpe,
        "Max drawdown": dd.min(),
        "Best year": yearly.max() if len(yearly) else np.nan,
        "Worst year": yearly.min() if len(yearly) else np.nan,
    }


# ============================ ASSET MIX ============================
if tool == "Asset Mix":
    st.title("Asset Mix Dashboard")
    st.caption("Hypothetical portfolio — what would this asset mix have done?")
    show_disclaimer()
    gl.show_glossary("Asset Mix")

    # Share-link prefill (once per session, before the widgets below are
    # created): ?tickers=SPY:50,QQQ:10&capital=10000&lookback=5Y&...
    if not st.session_state.get("_qp_loaded"):
        st.session_state["_qp_loaded"] = True
        qp = st.query_params
        if qp.get("tickers") and "_pending_holdings" not in st.session_state:
            try:
                pairs = [p.split(":") for p in qp["tickers"].split(",")
                         if ":" in p]
                frame = pd.DataFrame(
                    {"Ticker": [_norm_ticker(a) for a, _ in pairs],
                     "Weight %": [float(b) for _, b in pairs]})
                frame = frame[(frame["Ticker"] != "")
                              & (frame["Weight %"] > 0)]
                if not frame.empty:
                    st.session_state["_pending_holdings"] = frame
            except Exception:
                pass
        for _key, _allowed in (
                ("lookback", list(PERIODS)),
                ("rebalance", ["Monthly", "Quarterly", "Annual", "5% bands",
                                "None"]),
                ("benchmark", ["SPY", "60/40 (SPY/BND)", "None"])):
            if qp.get(_key) in _allowed and _key not in st.session_state:
                st.session_state[_key] = qp[_key]
        if qp.get("capital") and "capital" not in st.session_state:
            try:
                _cap = int(float(qp["capital"]))
                if _cap >= 100:
                    st.session_state["capital"] = _cap
            except Exception:
                pass

    def _set_holdings(frame):
        """Replace the editor's contents.

        data_editor state is read-only via session_state assignment, so
        the editor is re-created under a fresh key (epoch bump) seeded
        with this frame as its data argument.
        """
        st.session_state["_pending_holdings"] = frame
        st.session_state["_editor_epoch"] = (
            st.session_state.get("_editor_epoch", 0) + 1)

    st.sidebar.header("Hypothetical portfolio")
    with st.sidebar.expander("Presets & saved mixes", expanded=False):
        cols = st.columns(3)
        for i, name in enumerate(presets.PRESETS):
            if cols[i % 3].button(name, key=f"preset_{i}",
                                  width="stretch"):
                _set_holdings(presets.preset_frame(name))
        up = st.file_uploader("Load config (JSON)", type="json",
                              key="cfg_upload")
        # Key on content, not filename: re-uploading an edited file
        # under the same name must reload it.
        _up_key = None
        if up is not None:
            import hashlib
            _up_key = (up.name, up.size,
                       hashlib.md5(up.getvalue()).hexdigest())
        if up is not None and st.session_state.get("_cfg_loaded") != _up_key:
            try:
                cfg = presets.config_from_json(
                    up.getvalue().decode("utf-8"))
                _set_holdings(cfg["holdings"])
                # capital widget is int-stepped; config stores a float.
                st.session_state["capital"] = int(round(cfg["capital"]))
                for k, allowed in (
                        ("lookback", list(PERIODS)),
                        ("rebalance", ["Monthly", "Quarterly", "Annual",
                                       "5% bands", "None"]),
                        ("benchmark", ["SPY", "60/40 (SPY/BND)", "None"])):
                    if cfg[k] in allowed:
                        st.session_state[k] = cfg[k]
                st.session_state["_cfg_loaded"] = _up_key
            except Exception:
                st.warning("Could not read that config file.")
    with st.sidebar.expander("Compare mixes (slots A / B / C)",
                             expanded=False):
        st.caption("Save the mix currently in the editor to a slot, then "
                   "compare slots at the bottom of the page.")
        _slots = st.session_state.setdefault("mix_slots", {})
        for _slot in "ABC":
            if st.button(f"Save current mix → {_slot}",
                         key=f"save_slot_{_slot}",
                         width="stretch"):
                _raw = st.session_state.get("_last_edited",
                                            DEFAULT_HOLDINGS)
                _cf = _raw.copy()
                _cf["Ticker"] = _cf["Ticker"].map(_norm_ticker)
                _cf = _cf[(_cf["Ticker"] != "") & (_cf["Ticker"] != "NAN")]
                _cf["Weight %"] = pd.to_numeric(
                    _cf["Weight %"], errors="coerce").fillna(0)
                _cf = _cf[_cf["Weight %"] > 0]
                # Same duplicate-ticker merge as the main cleanup below:
                # a saved slot with a repeated symbol would crash the
                # comparison's simulate() the same way.
                _cf = (_cf.groupby("Ticker", sort=False, as_index=False)
                       ["Weight %"].sum())
                if not _cf.empty:
                    _slots[_slot] = {
                        "holdings": _cf.reset_index(drop=True),
                        "label": " + ".join(
                            f"{t} {w:g}%" for t, w in
                            zip(_cf["Ticker"], _cf["Weight %"])),
                    }
                    st.session_state["mix_slots"] = _slots
            _cur = _slots.get(_slot)
            st.caption(f"{_slot}: {_cur.get('label') if _cur else 'empty'}")
    # Consume a pending frame (preset / config / share link) once into
    # the stable editor seed, then clear it — leaving _pending_holdings
    # set forever meant it was never distinguishable from a fresh one.
    _pending = st.session_state.pop("_pending_holdings", None)
    if _pending is not None:
        st.session_state["_editor_seed"] = _pending
    edited = st.sidebar.data_editor(
        st.session_state.get("_editor_seed", DEFAULT_HOLDINGS),
        num_rows="dynamic", width="stretch",
        column_config={
            "Ticker": st.column_config.TextColumn("Ticker", max_chars=10),
            "Weight %": st.column_config.NumberColumn("Weight %", min_value=0,
                                                      max_value=100, step=5),
        },
        key=f"holdings_e{st.session_state.get('_editor_epoch', 0)}",
    )
    st.session_state["_last_edited"] = edited.copy()
    capital = st.sidebar.number_input("Initial capital ($)", min_value=100,
                                      value=10000, step=1000, key="capital")
    lookback = st.sidebar.selectbox("Lookback", list(PERIODS), index=2,
                                    key="lookback")
    rebalance = st.sidebar.selectbox(
        "Rebalance", ["Monthly", "Quarterly", "Annual", "5% bands", "None"],
        index=1,
        key="rebalance")
    benchmark = st.sidebar.selectbox(
        "Benchmark", ["SPY", "60/40 (SPY/BND)", "None"], index=0,
        key="benchmark")

    hold = edited.copy()
    hold["Ticker"] = hold["Ticker"].map(_norm_ticker)
    hold = hold[(hold["Ticker"] != "") & (hold["Ticker"] != "NAN")]
    hold["Weight %"] = pd.to_numeric(hold["Weight %"], errors="coerce").fillna(0)
    hold = hold[hold["Weight %"] > 0]
    # Merge duplicate tickers (same symbol entered twice in the editor,
    # or repeated via share link / preset / config upload) by summing
    # weights, keeping first-occurrence order. Unmerged, weights gets a
    # duplicate index and simulate() dies with InvalidIndexError.
    hold = (hold.groupby("Ticker", sort=False, as_index=False)["Weight %"]
            .sum())
    if hold.empty:
        st.warning("Add at least one holding with a positive weight.")
        st.stop()

    tickers = hold["Ticker"].tolist()
    weights = pd.Series(hold["Weight %"].values, index=tickers, dtype=float)
    if abs(weights.sum() - 100) > 1e-9:
        st.sidebar.caption(
            f"Weights sum to {weights.sum():.1f}% — normalized to 100%.")
    weights = weights / weights.sum()
    st.sidebar.download_button(
        "Download config (JSON)",
        presets.config_to_json(hold, capital, lookback, rebalance,
                               benchmark),
        file_name="portfolio_config.json", mime="application/json")

    _tickers_q = ",".join(f"{t}:{w:g}" for t, w in
                          zip(hold["Ticker"], hold["Weight %"]))
    _new_qp = {"tickers": _tickers_q, "capital": str(capital),
               "lookback": lookback, "rebalance": rebalance,
               "benchmark": benchmark}
    if any(st.query_params.get(k) != v for k, v in _new_qp.items()):
        for _k, _v in _new_qp.items():
            st.query_params[_k] = _v
    # Percent-encode every value: benchmark "60/40 (SPY/BND)" carries
    # spaces and a slash that break the pasted link unencoded.
    # st.query_params decodes on read, so old unencoded links still parse.
    _share_url = SHARE_BASE + "/?" + "&".join(
        f"{_k}={quote(str(_v), safe='')}" for _k, _v in _new_qp.items())
    st.sidebar.caption("Share link (encodes this mix):")
    st.sidebar.code(_share_url, language=None)

    needed = set(tickers)
    if benchmark == "60/40 (SPY/BND)":
        needed |= {"SPY", "BND"}
    elif benchmark == "SPY":
        needed.add("SPY")

    with st.spinner("Fetching market data…"):
        try:
            _raw_closes = load_closes(tuple(sorted(needed)),
                                      PERIODS[lookback])
        except RuntimeError as e:
            # load_closes raises on total failure or a partial frame (the
            # latter is never cached, so the next visit retries fresh).
            # Surface the cause — it names the missing ticker, so a typo
            # is fixable instead of a generic dead end.
            st.error(f"Market data is temporarily unavailable — {e} "
                     "Please check the tickers and try again in a minute.")
            st.stop()

    closes = _raw_closes.dropna()
    if closes.empty:
        st.error("Market data is temporarily unavailable — please try again "
                 "in a minute.")
        st.stop()
    _closes_asof = closes.index.max().date()

    prices = closes[[t for t in weights.index]]
    port_rets, whist = simulate(prices, weights, rebalance)
    growth = (1 + port_rets).cumprod() * capital

    bench_series = {}
    if benchmark == "SPY" and "SPY" in closes.columns:
        spy_rets = closes["SPY"].pct_change().dropna()
        spy_rets = spy_rets.reindex(port_rets.index).dropna()
        bench_series["SPY"] = (1 + spy_rets).cumprod() * capital
    elif benchmark == "60/40 (SPY/BND)" and {"SPY", "BND"} <= set(closes.columns):
        w6040 = pd.Series([0.6, 0.4], index=["SPY", "BND"])
        b_rets, _ = simulate(closes[["SPY", "BND"]].dropna(), w6040, "Monthly")
        b_rets = b_rets.reindex(port_rets.index).dropna()
        bench_series["60/40"] = (1 + b_rets).cumprod() * capital

    s = mix_stats(growth, port_rets)
    _wnote = _window_note(_raw_closes, closes)
    if _wnote:
        st.caption(_wnote)
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Total return", _pct(s['Total return']))
    c2.metric("CAGR", _pct(s['CAGR']))
    c3.metric("Volatility", _pct(s['Volatility (ann.)']))
    c4.metric("Max drawdown", _pct(s['Max drawdown']))
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Sharpe (rf=0)", f"{s['Sharpe (rf=0)']:.2f}"
              if pd.notna(s['Sharpe (rf=0)']) else "—")
    c2.metric("Best year", _pct(s['Best year']))
    c3.metric("Worst year", _pct(s['Worst year']))
    c4.metric("Holdings", f"{len(weights)}")

    if rebalance != "None":
        _nr_rets, _ = simulate(prices, weights, "None")
        _nr_growth = (1 + _nr_rets).cumprod() * capital
        _ns = mix_stats(_nr_growth, _nr_rets)
        _cagr_txt = (f"CAGR {_pct(s['CAGR'])} vs {_pct(_ns['CAGR'])} "
                     f"({s['CAGR'] - _ns['CAGR']:+.1%}), "
                     if pd.notna(s['CAGR']) and pd.notna(_ns['CAGR'])
                     else "")
        st.info(
            f"**Rebalancing check** — {rebalance.lower()} rebalancing vs "
            f"never rebalancing, same mix and window: {_cagr_txt}"
            f"total return "
            f"{s['Total return']:.1%} vs {_ns['Total return']:.1%} "
            f"({s['Total return'] - _ns['Total return']:+.1%}).")

    left, right = st.columns([1, 2])
    with left:
        st.subheader("Target allocation")
        fig = px.pie(names=weights.index, values=weights.values, hole=0.45)
        fig.update_layout(showlegend=True, margin=dict(t=10, b=10, l=10, r=10),
                          height=320)
        st.plotly_chart(fig, width="stretch")
    with right:
        st.subheader(f"Growth of ${capital:,}")
        gfig = go.Figure()
        gfig.add_trace(go.Scatter(x=growth.index, y=growth.values,
                                  name="Portfolio", line=dict(width=2.5)))
        for name, bs in bench_series.items():
            gfig.add_trace(go.Scatter(x=bs.index, y=bs.values, name=name,
                                      line=dict(dash="dash")))
        gfig.update_layout(yaxis_title="$", margin=dict(t=10, b=10, l=10, r=10),
                           height=320, legend=dict(orientation="h", y=1.05))
        st.plotly_chart(gfig, width="stretch")

    st.subheader("Drawdown")
    dd = growth / growth.cummax() - 1
    dfig = px.area(x=dd.index, y=dd.values, labels={"x": "", "y": ""})
    dfig.update_traces(fillcolor="rgba(239,68,68,0.25)",
                       line=dict(color="rgb(239,68,68)"))
    dfig.update_layout(yaxis_tickformat=".0%", height=240,
                       margin=dict(t=10, b=10, l=10, r=10))
    st.plotly_chart(dfig, width="stretch")

    c1, c2 = st.columns(2)
    with c1:
        st.subheader("Correlation of holdings")
        corr = prices.pct_change().corr()
        hfig = px.imshow(corr, text_auto=".2f", aspect="auto",
                         color_continuous_scale="RdBu_r", zmin=-1, zmax=1)
        hfig.update_layout(height=380, margin=dict(t=10, b=10, l=10, r=10))
        st.plotly_chart(hfig, width="stretch")
    with c2:
        st.subheader("Weight drift (latest vs target)")
        drift = pd.DataFrame({
            "Target %": weights * 100,
            "Current %": whist.iloc[-1] * 100,
        })
        drift["Drift (pp)"] = drift["Current %"] - drift["Target %"]
        drift = drift.round(1)
        st.dataframe(drift.sort_values("Drift (pp)", key=abs, ascending=False),
                     width="stretch")
        st.caption(f"Rebalancing: {rebalance.lower()} · "
                   f"{growth.index[0].date()} → {growth.index[-1].date()}")

    st.subheader("Look-through exposure")
    st.caption("What the mix actually owns: each fund's disclosed top "
               "holdings aggregated through the portfolio weights. Live "
               "Yahoo Finance fund data first; when that fails, the daily "
               "archive snapshot. Single stocks look through to "
               "themselves. Bond and commodity funds publish no Yahoo "
               "top-holdings, so they are uncovered by design.")
    with st.spinner("Fetching fund holdings…"):
        _infos = {}
        _archived = []
        _snap_date = None
        for t in weights.index:
            try:
                _infos[t] = load_lookthrough(t)
            except Exception:
                _arch = load_archived_lookthrough(t)
                if _arch is not None:
                    _infos[t], _snap_date = _arch
                    _archived.append(t)
                else:
                    _infos[t] = {"kind": "unknown", "holdings": None,
                                 "sectors": None, "sector": None}
    _agg = lt.aggregate(weights, _infos)
    _cov = [f"Holdings data covers {_agg.get('coverage', 0):.0%} of "
            f"portfolio weight."]
    if _archived:
        _cov.append(f"{', '.join(_archived)} from the archive "
                    f"snapshot (as of {_snap_date}) — live Yahoo fetch "
                    "unavailable.")
    if _agg.get("uncovered"):
        _cov.append("No holdings data for: "
                    + ", ".join(_agg["uncovered"]) + ".")
        _snap_df, _ = _read_holdings_snapshot()
        _snap_ticks = (set(_snap_df["ticker"].astype(str).str.upper())
                      if _snap_df is not None else set())
        _ceiling = sum(
            float(w) for t, w in weights.items()
            if _infos.get(t, {}).get("kind") != "unknown"
            or t in _snap_ticks)
        if _ceiling < 1.0:
            _cov.append(f"Bond and commodity funds publish no Yahoo "
                        f"top-holdings, so the most this mix can cover "
                        f"is {_ceiling:.0%}.")
    if _agg.get("unattributed", 0) > 0.005:
        _cov.append(f"A further {_agg['unattributed']:.0%} of portfolio "
                    "weight sits inside funds beyond their top-10 "
                    "disclosures (other holdings and cash) and is not "
                    "attributed to a named underlying.")
    st.caption(" ".join(_cov))
    _lh, _rh = st.columns(2)
    with _lh:
        st.markdown("**Top underlying holdings**")
        _h = _agg.get("holdings")
        if _h is not None and not _h.empty:
            _hd = _h.head(15).copy()
            _hd["Portfolio %"] = (_hd["weight"] * 100).round(2)
            st.dataframe(_hd[["symbol", "name", "Portfolio %"]].rename(
                columns={"symbol": "Underlying", "name": "Name"}),
                width="stretch", hide_index=True)
        else:
            st.caption("No holdings data available for this mix.")
    with _rh:
        st.markdown("**Sector breakdown**")
        _sec = _agg.get("sectors")
        if _sec is not None and not _sec.empty:
            _sd = _sec.copy()
            _sd["Portfolio %"] = (_sd["weight"] * 100).round(1)
            _sfig = px.bar(_sd, x="Portfolio %", y="sector",
                           orientation="h")
            _sfig.update_layout(height=320, margin=dict(t=10, b=10, l=10,
                                                        r=10),
                                yaxis_title="", xaxis_title="% of portfolio")
            _sfig.update_traces(marker_color="#636EFA")
            st.plotly_chart(_sfig, width="stretch")
        else:
            st.caption("No sector data available for this mix.")

    st.subheader("Rolling 1-year risk metrics")
    st.caption("Each stat recomputed on a trailing 252-trading-day window.")
    roll = port_rets.rolling(TRADING_DAYS)
    roll_sharpe = roll.mean() / roll.std() * np.sqrt(TRADING_DAYS)
    roll_vol = roll.std() * np.sqrt(TRADING_DAYS)
    roll_dd = _rolling_max_dd(growth)
    bench_roll = {}
    for name, bs in bench_series.items():
        br = bs.pct_change().dropna()
        broll = br.rolling(TRADING_DAYS)
        bg = bs
        bench_roll[name] = (
            broll.mean() / broll.std() * np.sqrt(TRADING_DAYS),
            broll.std() * np.sqrt(TRADING_DAYS),
            _rolling_max_dd(bg),
        )
    for title, pser, bidx, fmt in (
            ("Sharpe", roll_sharpe, 0, ".2f"),
            ("Volatility (ann.)", roll_vol, 1, ".1%"),
            ("Max drawdown", roll_dd, 2, ".1%")):
        rfig = go.Figure()
        rfig.add_trace(go.Scatter(x=pser.index, y=pser.values,
                                  name="Portfolio", line=dict(width=2.5)))
        for name, bro in bench_roll.items():
            rfig.add_trace(go.Scatter(x=bro[bidx].index, y=bro[bidx].values,
                                      name=name, line=dict(dash="dash",
                                                           width=1.2,
                                                           color="rgba(160,160,160,0.7)")))
        rfig.update_layout(title=title, yaxis_tickformat=fmt, height=260,
                           margin=dict(t=40, b=10, l=10, r=10),
                           legend=dict(orientation="h", y=1.05))
        st.plotly_chart(rfig, width="stretch")

    st.subheader("Monte Carlo — 1 year forward")
    monthly = port_rets.resample("ME").apply(lambda x: (1 + x).prod() - 1)
    if len(monthly) < 12:
        st.caption("Not enough history for a 12-month simulation — "
                   "pick a longer lookback.")
    else:
        paths = _mc_paths(monthly)
        b = mc.bands(paths)
        mstats = mc.ending_stats(paths, capital)
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("Median outcome", f"${mstats['p50']:,.0f}")
        m2.metric("10th percentile", f"${mstats['p10']:,.0f}")
        m3.metric("90th percentile", f"${mstats['p90']:,.0f}")
        m4.metric("Chance of profit", f"{mstats['prob_profit']:.0%}")
        mfig = go.Figure()
        mfig.add_trace(go.Scatter(x=b.index, y=b["p90"] * capital,
                                  line=dict(width=0), showlegend=False,
                                  hoverinfo="skip"))
        mfig.add_trace(go.Scatter(x=b.index, y=b["p10"] * capital,
                                  line=dict(width=0), showlegend=False,
                                  hoverinfo="skip",
                                  fill="tonexty",
                                  fillcolor="rgba(99,110,250,0.20)"))
        sample = paths.sample(min(20, paths.shape[1]), axis=1, random_state=7)
        for col in sample.columns:
            mfig.add_trace(go.Scatter(x=sample.index,
                                      y=sample[col] * capital,
                                      line=dict(width=0.7,
                                                color="rgba(150,150,150,0.35)"),
                                      showlegend=False, hoverinfo="skip"))
        mfig.add_trace(go.Scatter(x=b.index, y=b["p50"] * capital,
                                  name="Median path",
                                  line=dict(width=2.5, color="#636EFA")))
        mfig.update_layout(yaxis_title="$", xaxis_title="Months ahead",
                           height=360, margin=dict(t=10, b=10, l=10, r=10),
                           legend=dict(orientation="h", y=1.05))
        st.plotly_chart(mfig, width="stretch")
        st.caption("2,000 paths; monthly steps resampled with replacement "
                   "from this portfolio's own history — those monthly "
                   "returns already embed the selected rebalance rule; "
                   "no further rebalancing is modeled inside a simulated "
                   "month. No fees, taxes, or contributions. A planning "
                   "range, not a prediction.")

    st.subheader("Stress replay — named regimes")
    st.caption("This mix, at its target weights with the selected "
               "rebalance setting, through fixed historical windows — "
               "computed on full available price history, independent of "
               "the lookback above.")
    try:
        _maxcloses = load_closes(tuple(sorted(weights.index)), "max")
        _stress_err = None
    except RuntimeError as e:
        _maxcloses, _stress_err = None, e
    if _maxcloses is None:
        st.caption(f"Full-history data is unavailable right now "
                   f"({_stress_err}) — stress replay skipped.")
    else:
        with st.spinner("Replaying stress episodes…"):
            _eps = _stress_results(_maxcloses, weights, rebalance)
        _erows = []
        for _r in _eps:
            _erows.append({
                "Episode": _r.get("name"),
                "Window": (f"{_r.get('start').date()} → "
                           f"{_r.get('end').date()}"),
                "Mix return": (f"{_r['return']:.1%}" if _r.get("ok")
                               else "—"),
                "Max drawdown in window": (f"{_r['max_dd']:.1%}"
                                           if _r.get("ok") else "—"),
                "Recovery to pre-window peak": (
                    f"{_r['recovery_days']} days "
                    f"({_r['recovery_date']})"
                    if _r.get("recovery_days") is not None else "—"),
            })
        st.dataframe(pd.DataFrame(_erows), width="stretch",
                     hide_index=True)
        for _r in _eps:
            if _r.get("note"):
                st.caption(f"{_r.get('name')}: {_r['note']}")
        st.caption("Recovery is shown for the COVID episode only: "
                   "calendar days from the window's opening peak until "
                   "the mix first regained that level.")

    _slots_now = {k: v for k, v in
                  (st.session_state.get("mix_slots") or {}).items() if v}
    if _slots_now:
        st.subheader("Compare saved mixes")
        st.caption("Same lookback, capital, rebalance and benchmark for "
                   "every mix. Best value in each metric row is "
                   "highlighted.")
        _picks = [k for k in "ABC" if k in _slots_now]
        # Key changes whenever the filled-slot set changes, so a newly
        # saved mix is included by default instead of the widget keeping
        # its previous selection.
        _chosen = st.multiselect(
            "Mixes to compare", _picks, default=_picks,
            key=f"compare_pick_{''.join(_picks)}")
        if not _chosen:
            st.caption("Pick at least one saved mix.")
        else:
            _union = sorted({t for k in _chosen
                             for t in _slots_now[k]["holdings"]["Ticker"]})
            _need = set(_union)
            if benchmark == "60/40 (SPY/BND)":
                _need |= {"SPY", "BND"}
            elif benchmark == "SPY":
                _need.add("SPY")
            try:
                _craw = load_closes(tuple(sorted(_need)),
                                    PERIODS[lookback])
                _cerr = None
            except RuntimeError as e:
                _craw, _cerr = None, e
            if _craw is None:
                st.caption(f"Market data is unavailable for the "
                           f"comparison right now ({_cerr}).")
            else:
                _ccloses = _craw.dropna()
                _cwnote = _window_note(_craw, _ccloses)
                if _cwnote:
                    st.caption(_cwnote)
                _curves, _mrows = {}, {}
                for _k in _chosen:
                    _hf = _slots_now[_k]["holdings"]
                    _w = pd.Series(_hf["Weight %"].values,
                                   index=_hf["Ticker"], dtype=float)
                    _w = _w / _w.sum()
                    _rets_k, _ = simulate(_ccloses[list(_w.index)], _w,
                                          rebalance)
                    _g_k = (1 + _rets_k).cumprod() * capital
                    _lbl = _slots_now[_k].get("label", _k)
                    _disp = (f"{_k} — {_lbl}" if len(_lbl) <= 56
                             else f"{_k} — {_lbl[:53]}…")
                    _curves[_disp] = _g_k
                    _mrows[_disp] = mix_stats(_g_k, _rets_k)
                _cfig = go.Figure()
                for _nm, _g_k in _curves.items():
                    _cfig.add_trace(go.Scatter(
                        x=_g_k.index, y=_g_k.values, name=_nm,
                        line=dict(width=2.2)))
                for _nm, _bs in bench_series.items():
                    _cfig.add_trace(go.Scatter(
                        x=_bs.index, y=_bs.values, name=_nm,
                        line=dict(dash="dash")))
                _cfig.update_layout(
                    yaxis_title="$", height=340,
                    margin=dict(t=10, b=10, l=10, r=10),
                    legend=dict(orientation="h", y=1.05))
                st.plotly_chart(_cfig, width="stretch")
                _morder = ["Total return", "CAGR", "Volatility (ann.)",
                           "Sharpe (rf=0)", "Max drawdown", "Best year",
                           "Worst year"]
                _higher = {"Total return": True, "CAGR": True,
                           "Volatility (ann.)": False, "Sharpe (rf=0)": True,
                           "Max drawdown": True, "Best year": True,
                           "Worst year": True}
                _mdf = pd.DataFrame(_mrows).reindex(_morder)
                _dispdf = pd.DataFrame(index=_mdf.index,
                                       columns=_mdf.columns, dtype=object)
                for _idx in _mdf.index:
                    if _idx == "Sharpe (rf=0)":
                        _dispdf.loc[_idx] = _mdf.loc[_idx].map(
                            lambda v: f"{v:.2f}" if pd.notna(v) else "—")
                    else:
                        _dispdf.loc[_idx] = _mdf.loc[_idx].map(
                            lambda v: f"{v:.1%}" if pd.notna(v) else "—")
                _styles = pd.DataFrame("", index=_mdf.index,
                                       columns=_mdf.columns)
                for _idx in _mdf.index:
                    _vals = _mdf.loc[_idx].dropna()
                    if len(_vals) >= 2:
                        _win = (_vals.max() if _higher.get(_idx, True)
                                else _vals.min())
                        _styles.loc[_idx] = [
                            "background-color: rgba(46, 160, 67, 0.35)"
                            if v == _win else "" for v in _mdf.loc[_idx]]
                st.dataframe(_dispdf.style.apply(lambda _d: _styles,
                                                 axis=None),
                             width="stretch")

    gdf = pd.DataFrame({"Portfolio": growth})
    for name, bs in bench_series.items():
        gdf[name] = bs
    _met_rows = [{"Item": "Setting — capital", "Value": capital},
                 {"Item": "Setting — lookback", "Value": lookback},
                 {"Item": "Setting — rebalance", "Value": rebalance},
                 {"Item": "Setting — benchmark", "Value": benchmark},
                 {"Item": "Period", "Value": (
                     f"{growth.index[0].date()} to "
                     f"{growth.index[-1].date()}")}]
    _met_rows += [{"Item": f"Weight — {t}", "Value": round(float(w), 4)}
                  for t, w in weights.items()]
    _met_rows += [{"Item": k,
                   "Value": (round(float(v), 6)
                             if isinstance(v, float) else v)}
                  for k, v in s.items()]
    _dl1, _dl2 = st.columns(2)
    _dl1.download_button("Download growth series (CSV)", gdf.to_csv(),
                         "growth_series.csv", "text/csv")
    _dl2.download_button(
        "Download metrics + weights (CSV)",
        pd.DataFrame(_met_rows).to_csv(index=False),
        "portfolio_metrics.csv", "text/csv")

    st.caption("Data: Yahoo Finance adjusted closes (dividends reinvested), "
               "daily. Hypothetical backtest — not investment advice.")

# ========================== STRATEGY TESTER ==========================
elif tool == "Strategy Tester":
    st.title("Strategy Tester")
    st.caption("Black-Scholes backtest — modeled option prices on historical "
               "stock data.")
    show_disclaimer()
    gl.show_glossary("Strategy Tester")

    st.sidebar.header("Strategy")
    ticker = _norm_ticker(st.sidebar.text_input("Ticker", value="SPY"))
    strat_name = st.sidebar.selectbox("Strategy", list(stg.STRATEGIES))
    dte = st.sidebar.number_input(
        "Days to expiry (trading days)", min_value=7, max_value=365,
        value=30, step=5,
        help="Trading days, not calendar days: 30 trading days is "
             "about 42 calendar days.")
    lookback = st.sidebar.selectbox("Lookback", list(PERIODS), index=2)
    vol_mode = st.sidebar.radio(
        "Volatility",
        ["Trailing 63d realized", "Fixed IV", "Live ATM IV (option chain)"],
        index=0)
    fixed_iv = st.sidebar.number_input("Fixed IV %", min_value=1.0,
                                       max_value=200.0, value=25.0,
                                       step=1.0) / 100.0
    rf = st.sidebar.number_input("Risk-free rate %", min_value=0.0,
                                 max_value=20.0, value=4.0, step=0.25) / 100.0
    commission = st.sidebar.number_input("Commission $/contract/side",
                                          min_value=0.0, value=0.65, step=0.05)
    slippage = st.sidebar.number_input("Slippage $/share/side",
                                        min_value=0.0, value=0.01, step=0.01)

    if not ticker:
        st.warning("Enter a ticker.")
        st.stop()

    with st.spinner("Fetching market data…"):
        try:
            closes = load_closes((ticker,), PERIODS[lookback])
        except RuntimeError as e:
            st.error(f"Couldn't fetch data for {ticker} — {e} "
                     "Please check the symbol and try again in a minute.")
            st.stop()
    prices = closes[ticker].dropna()
    _closes_asof = prices.index.max().date()

    mode = "fixed" if vol_mode == "Fixed IV" else "realized"
    eff_iv = fixed_iv
    live_note = None
    _iv_desc = None
    if vol_mode == "Live ATM IV (option chain)":
        _live_iv, _iv_src = None, None
        try:
            _lchain, _lspot, _, _src = load_chain_bundle(ticker)
            _lexps = [e for e in vol.expiries(_lchain) if vol.dte(e) >= 1]
            if _lexps and _lspot:
                _live_iv = vol.atm_iv(_lchain, _lexps[0], _lspot)
                _iv_src = f"{_src} chain, quotes ~15 min delayed"
        except RuntimeError:
            _live_iv = None
        if not _live_iv:
            # Same archive fallback Options Analytics has: on Yahoo-429
            # days the archived chain still gives an ATM IV, labelled
            # with its snapshot date instead of dropping to realized.
            _arch = load_archived_chain(ticker)
            if _arch is not None:
                _achain, _aspot, _asnap = _arch
                _aexps = [e for e in vol.expiries(_achain)
                          if vol.dte(e) >= 1]
                if _aexps and _aspot:
                    _live_iv = vol.atm_iv(_achain, _aexps[0], _aspot)
                    _iv_src = f"archived chain as of {_asnap}"
        if _live_iv:
            mode, eff_iv = "fixed", float(_live_iv)
            _iv_desc = f"ATM IV {eff_iv:.1%} ({_iv_src}) held fixed"
            live_note = (
                f"ATM IV for {ticker}: {_live_iv:.1%} (front expiry, "
                f"{_iv_src}). It is applied as the fixed vol for "
                "the whole run — that IV held constant, not a "
                "historical IV series.")
            st.sidebar.success(f"ATM IV: {_live_iv:.1%} ({_iv_src})")
        else:
            st.sidebar.warning(
                f"Couldn't fetch a chain IV for {ticker} (live or "
                "archived) — falling back to trailing 63d realized vol.")
    with st.spinner("Running backtest…"):
        trades = _backtest_cached(prices, strat_name, int(dte), rf, mode,
                                  eff_iv, commission, slippage)
    if trades.empty:
        st.warning("Not enough history for these settings.")
        st.stop()
    s = stg.trade_stats(trades)
    if live_note:
        st.info(live_note)

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Trades", f"{s['Trades']}")
    c2.metric("Win rate", f"{s['Win rate']:.0%}")
    c3.metric("Total P&L", f"${s['Total P&L']:,.0f}")
    c4.metric("Return on capital", f"{s['Return on capital']:.1%}")
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Avg P&L / trade", f"${s['Avg P&L / trade']:,.0f}")
    c2.metric("Profit factor",
              f"{s['Profit factor']:.2f}" if np.isfinite(s['Profit factor'])
              else "∞")
    c3.metric("Max drawdown", f"{s['Max drawdown']:.1%}")
    c4.metric("Capital (first trade)", f"${s['Capital (first trade)']:,.0f}")
    c1, c2 = st.columns(2)
    c1.metric("Total P&L (net of costs)", f"${s['Total P&L (net)']:,.0f}")
    c2.metric("Return on capital (net)",
              f"{s['Return on capital (net)']:.1%}")
    st.caption(f"Costs: ${commission:.2f}/contract/side commission + "
               f"${slippage:.2f}/share/side slippage, charged on open and "
               f"close; stock legs carry no commission. Gross Total P&L "
               f"${s['Total P&L']:,.0f} less "
               f"${s['Total P&L'] - s['Total P&L (net)']:,.0f} costs.")

    st.subheader("Equity curve")
    c0 = s["Capital (first trade)"]
    equity = c0 + trades.set_index("Expiry")["P&L"].cumsum()
    first_px = prices.loc[prices.index <= pd.Timestamp(trades["Entry"].iloc[0])].iloc[-1]
    bh = c0 * prices / first_px
    bh = bh[bh.index >= pd.Timestamp(trades["Entry"].iloc[0])]
    efig = go.Figure()
    efig.add_trace(go.Scatter(x=equity.index, y=equity.values,
                              name=strat_name, line=dict(width=2.5)))
    if commission or slippage:
        equity_net = c0 + trades.set_index("Expiry")["P&L (net)"].cumsum()
        efig.add_trace(go.Scatter(x=equity_net.index, y=equity_net.values,
                                  name=f"{strat_name} (net of costs)",
                                  line=dict(dash="dot")))
    efig.add_trace(go.Scatter(x=bh.index, y=bh.values, name=f"Buy & Hold {ticker}",
                              line=dict(dash="dash")))
    efig.update_layout(yaxis_title="$", height=360,
                       margin=dict(t=10, b=10, l=10, r=10),
                       legend=dict(orientation="h", y=1.05))
    st.plotly_chart(efig, width="stretch")

    st.subheader("All strategies — side by side")
    st.caption("Same ticker, lookback, expiry and volatility settings for "
               "every strategy. Comparison figures are gross of commissions "
               "and slippage; net figures are shown per strategy above.")
    with st.spinner("Running all strategies…"):
        comp = _compare_cached(prices, int(dte), rf, mode, eff_iv)
    if not comp.empty:
        disp = comp.copy()
        for pc in ["Total return", "CAGR", "Max drawdown", "Win rate"]:
            disp[pc] = (disp[pc] * 100).round(1).astype(str) + "%"
        # CAGR is undefined once cumulative losses exceed first-trade
        # capital (equity curve crosses zero) — show "n/a", not a blank.
        disp["CAGR"] = disp["CAGR"].where(comp["CAGR"].notna(), "n/a")
        disp["Sharpe"] = disp["Sharpe"].round(2)
        st.dataframe(disp, width="stretch")
        if comp["CAGR"].isna().any():
            st.caption("n/a — CAGR is undefined when cumulative losses "
                       "exceed first-trade capital (the equity curve "
                       "crosses zero).")
        st.download_button("Download comparison (CSV)",
                           comp.to_csv(index=False),
                           "strategy_comparison.csv", "text/csv")

    with st.expander(f"Trade log ({len(trades)} trades)"):
        show = trades.copy()
        for col in ["S", "S_T", "Net premium", "P&L", "Costs", "P&L (net)",
                    "Capital"]:
            show[col] = show[col].round(2)
        show["IV"] = (show["IV"] * 100).round(1).astype(str) + "%"
        st.dataframe(show, width="stretch")
        st.download_button(
            "Download trade log (CSV)", trades.to_csv(index=False),
            f"trade_log_{ticker}_{strat_name}.csv".replace(" ", "_"),
            "text/csv")

    _vol_desc = ("trailing 63-day realized vol" if mode == "realized"
                 else f"fixed {eff_iv:.0%} IV")
    if _iv_desc:
        _vol_desc = _iv_desc + " across the run"
    st.caption(
        "Modeled with Black-Scholes (European options, "
        f"{_vol_desc}, "
        f"r={rf:.1%}, dividend yield q=0). Underlying prices are "
        "dividend-adjusted closes, so with q=0 in the pricer, "
        "covered-call and cash-secured-put economics on dividend "
        "payers are flattered. Strikes set by delta target at entry; "
        f"positions held to expiry ({int(dte)} trading days, about "
        f"{round(int(dte) * 7 / 5)} calendar days), rolled immediately. "
        "Gross figures exclude costs; net figures deduct "
        f"${commission:.2f}/contract/side commission + "
        f"${slippage:.2f}/share/side slippage on open and close "
        "(stock legs carry no commission). No bid/ask spread beyond "
        "that slippage, no early exercise. Fixed size (1 contract / "
        "100 shares), non-compounded. Hypothetical backtest — not "
        "investment advice.")

# ========================= OPTIONS ANALYTICS =========================
elif tool == "Options Analytics":
    st.title("Options Analytics")
    st.caption("Greeks and the volatility surface on the option chain "
               "(Yahoo quotes ~15 min delayed; labelled archive fallback "
               "when the live fetch fails).")
    show_disclaimer()
    gl.show_glossary("Options Analytics")

    st.sidebar.header("Chain")
    oa_ticker = _norm_ticker(st.sidebar.text_input("Ticker", value="NVDA"))

    if not oa_ticker:
        st.warning("Enter a ticker.")
        st.stop()

    with st.spinner(f"Fetching {oa_ticker} option chain…"):
        try:
            chain, spot, fetched_at, src = load_chain_bundle(oa_ticker)
            _chain_caption = (
                f"Chain fetched {fetched_at:%H:%M} UTC ({src} — quotes "
                "~15 min delayed; fetch cached ≤15 min, so up to "
                "~30 min old)")
        except RuntimeError:
            # Live Yahoo/CBOE fetch failed (Yahoo 429s Streamlit Cloud's
            # shared IPs most days now; CBOE is Cloudflare-blocked) —
            # fall back to the latest daily archive snapshot so the tool
            # still renders, labelled as archived. Tickers outside the
            # archive still hit the error below.
            arch = load_archived_chain(oa_ticker)
            if arch is None:
                st.error(f"Couldn't load an option chain for {oa_ticker} — "
                         "check the symbol (US stocks, ETFs and index options) "
                         "and try again in a minute.")
                st.stop()
            chain, spot, snap = arch
            _chain_caption = (f"Archived chain as of {snap} — live chain "
                              "unavailable")
            st.info(f"Live chain unavailable — showing the latest archived "
                    f"chain (as of {snap}).")
        q, _q_fallback = div_yield(oa_ticker)
        rf, _rf_fallback = risk_free_rate()

    exp_list = [e for e in vol.expiries(chain) if vol.dte(e) >= 1]
    if not exp_list:
        st.error("No expiries in the chain — please try again in a minute.")
        st.stop()
    front = exp_list[0]
    ts = vol.term_structure(chain, spot)
    sk = vol.skew(chain, front, spot)

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Underlying", f"${spot:,.2f}")
    c2.metric(f"ATM IV ({vol.dte(front)}d)",
              f"{sk['atm_iv']:.1%}" if sk["atm_iv"] else "—")
    rr = sk["risk_reversal_25"]
    c3.metric("25Δ risk reversal", f"{rr:+.1%}" if rr is not None else "—")
    slope = None
    atm_series = ts["atm_iv"].dropna()
    if len(atm_series) >= 2:
        slope = atm_series.iloc[-1] - atm_series.iloc[0]
    c4.metric("Term slope (ATM IV)", f"{slope:+.1%}"
              if slope is not None else "—")

    exp = st.selectbox("Expiry", exp_list,
                       format_func=lambda e: f"{e.date()} ({vol.dte(e)}d)")

    left, right = st.columns(2)
    with left:
        st.subheader(f"Vol smile — {exp.date()}")
        sm = vol.smile(chain, exp)
        sfig = go.Figure()
        sfig.add_trace(go.Scatter(x=sm["strike"], y=sm["call_iv"] * 100,
                                  name="Calls", mode="lines+markers"))
        sfig.add_trace(go.Scatter(x=sm["strike"], y=sm["put_iv"] * 100,
                                  name="Puts", mode="lines+markers"))
        sfig.add_vline(x=spot, line_dash="dash", line_color="gray")
        sfig.update_layout(yaxis_title="IV %", xaxis_title="Strike",
                           height=340, margin=dict(t=10, b=10, l=10, r=10),
                           legend=dict(orientation="h", y=1.05))
        st.plotly_chart(sfig, width="stretch")
        _exp_chain = chain[chain["expiry"] == exp]
        _no_bid = int(((_exp_chain["iv"].notna())
                       & (_exp_chain["iv"] > 0) & (_exp_chain["iv"] < 5)
                       & (_exp_chain["bid"].fillna(0) <= 0)).sum())
        if _no_bid:
            st.caption(f"{_no_bid} contracts for this expiry carry a "
                       "listed IV but no bid and are excluded from the "
                       "smile and greeks — the no-bid wings are not "
                       "plotted.")
    with right:
        st.subheader("Term structure — ATM IV")
        tfig = go.Figure()
        tfig.add_trace(go.Scatter(x=ts["dte"], y=ts["atm_iv"] * 100,
                                  mode="lines+markers", name="ATM IV"))
        _earn = next_earnings(oa_ticker)
        _earn_note = None
        if (_earn is not None and _earn >= date.today()
                and not ts.empty):
            _future = ts[pd.to_datetime(ts["expiry"]).dt.date >= _earn]
            if not _future.empty:
                _brow = _future.iloc[0]
                tfig.add_vline(x=int(_brow["dte"]), line_dash="dot",
                               line_color="#f1c40f",
                               annotation_text=(
                                   f"Earnings ~{_earn.isoformat()}"))
                _earn_note = (
                    f"Yellow marker: the expiry bracketing the next "
                    f"earnings date ({_earn.isoformat()}, Yahoo Finance "
                    f"calendar — may be an estimate). IV usually kinks "
                    f"up into the print and crushes after it.")
        tfig.update_layout(yaxis_title="IV %", xaxis_title="Days to expiry",
                           height=340, margin=dict(t=10, b=10, l=10, r=10),
                           showlegend=False)
        st.plotly_chart(tfig, width="stretch")
        if _earn_note:
            st.caption(_earn_note)

    st.subheader("Skew — 25Δ risk reversal & butterfly by expiry")
    kfig = go.Figure()
    kfig.add_trace(go.Scatter(x=ts["dte"], y=ts["risk_reversal_25"] * 100,
                              mode="lines+markers", name="Risk reversal 25Δ"))
    kfig.add_trace(go.Scatter(x=ts["dte"], y=ts["butterfly_25"] * 100,
                              mode="lines+markers", name="Butterfly 25Δ"))
    kfig.add_hline(y=0, line_dash="dash", line_color="gray")
    kfig.update_layout(yaxis_title="Vol points",
                       xaxis_title="Days to expiry", height=300,
                       margin=dict(t=10, b=10, l=10, r=10),
                       legend=dict(orientation="h", y=1.05))
    st.plotly_chart(kfig, width="stretch")
    st.caption("Risk reversal < 0: downside puts pricier than upside calls — "
               "the usual equity put skew. Butterfly: smile convexity.")

    ivp = ivh.iv_percentile_row(oa_ticker,
                                current_iv=sk.get("atm_iv"))
    if ivp is not None:
        st.subheader("IV percentile — trailing history")
        i1, i2 = st.columns(2)
        i1.metric("Current ATM IV", f"{ivp['current_iv']:.1%}")
        i2.metric("IV percentile", f"{ivp['percentile']:.0f}")
        st.progress(min(max(ivp["percentile"] / 100.0, 0.0), 1.0),
                    text=f"{ivp['percentile']:.0f} of 100 — "
                         f"{'rich' if ivp['percentile'] >= 70 else 'cheap' if ivp['percentile'] <= 30 else 'mid-range'} vs history")
        pfig = go.Figure()
        pfig.add_trace(go.Scatter(x=ivp["series"]["date"],
                                  y=ivp["series"]["atm_iv"] * 100,
                                  mode="lines+markers", name="ATM IV",
                                  line=dict(width=2.5)))
        pfig.add_hline(y=ivp["current_iv"] * 100, line_dash="dash",
                       line_color="gray")
        pfig.update_layout(yaxis_title="IV %", height=260,
                           margin=dict(t=10, b=10, l=10, r=10),
                           showlegend=False)
        st.plotly_chart(pfig, width="stretch")
        _rank_src = ("today's live" if ivp.get("live")
                     else "the latest archived")
        _hist = ivh.load_history()
        _arch_names = (sorted(_hist["ticker"].astype(str).unique())
                       if _hist is not None and not _hist.empty else [])
        st.caption(f"ATM IV vs its own history — series accrues from "
                   f"{ivp.get('start', ivp['as_of'])}: {ivp['n']} daily "
                   f"chain snapshots, as of {ivp['as_of']}. The percentile "
                   f"ranks {_rank_src} ATM IV against that series. "
                   f"0 = cheapest on record, 100 = richest. History covers "
                   f"the {len(_arch_names)} archived names "
                   f"({', '.join(_arch_names)}); other tickers show no "
                   f"panel.")

    st.subheader("Gamma exposure (GEX)")
    st.caption("Dealer positioning: long calls / short puts. Positive GEX "
               "dampens moves (pinning); negative GEX amplifies them.")
    with st.spinner("Computing gamma exposure…"):
        try:
            gg = gex.gex_by_strike(chain, spot)
        except RuntimeError:
            gg = None
    if gg is None:
        st.warning("No usable open interest / gamma in the chain.")
    else:
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("Net GEX", f"${gg['total_net']:+.0f}M/pt")
        m2.metric("Put wall (support)",
                  f"{gg['put_wall']:.0f}" if gg["put_wall"] else "—")
        m3.metric("Call wall (resistance)",
                  f"{gg['call_wall']:.0f}" if gg["call_wall"] else "—")
        m4.metric("γflip",
                  f"{gg['zero_gamma']:.0f}" if gg["zero_gamma"] else "—")
        gfig = gex.gex_chart(gg, f"Net GEX by strike — {oa_ticker} ($M/pt)")
        st.plotly_chart(gfig, width="stretch")
        exp_str = ", ".join(pd.Timestamp(e).strftime("%b %d")
                            for e in gg["expiries"])
        st.caption(gex.gex_read(gg) + f" Nearest 3 expiries: {exp_str}.")

    gh = ivh.gex_history_rows(oa_ticker)
    if gh is not None:
        st.subheader("GEX history")
        hfig = go.Figure()
        hfig.add_trace(go.Scatter(x=gh["gex"]["date"],
                                  y=gh["gex"]["net_gex_m"],
                                  name="Net GEX ($M/pt)",
                                  line=dict(width=2.5)))
        hfig.add_hline(y=0, line_dash="dash", line_color="gray")
        if not gh["flip"].empty:
            hfig.add_trace(go.Scatter(x=gh["flip"]["date"],
                                      y=gh["flip"]["gamma_flip"],
                                      name="γflip", yaxis="y2",
                                      line=dict(width=2, dash="dot",
                                                color="#f1c40f")))
            hfig.update_layout(yaxis2=dict(title="γflip strike",
                                           overlaying="y", side="right",
                                           showgrid=False))
        hfig.update_layout(yaxis_title="Net GEX ($M/pt)", height=300,
                           margin=dict(t=10, b=10, l=10, r=10),
                           legend=dict(orientation="h", y=1.05))
        st.plotly_chart(hfig, width="stretch")
        st.caption(f"Daily chain snapshots, as of {gh['as_of']}. Net GEX "
                   f"from the nearest 3 expiries each day.")

    st.subheader("Greeks by strike")
    gname = st.selectbox("Greek", ["Delta", "Gamma", "Theta", "Vanna", "Charm"],
                         index=1)
    gkey = gname.lower()
    glabel = {"delta": "Δ (per share)", "gamma": "Γ (per $1 move)",
              "theta": "Θ ($/day)", "vanna": "dΔ per vol point",
              "charm": "dΔ per day"}[gkey]
    with st.spinner("Computing greeks…"):
        cg = vol.chain_greeks(chain, exp, spot, rf, q)
    if cg.empty:
        st.warning("No quoted contracts for this expiry.")
    else:
        gfig = go.Figure()
        for otype, nm in (("call", "Calls"), ("put", "Puts")):
            sub = cg[cg["type"] == otype]
            gfig.add_trace(go.Scatter(x=sub["strike"], y=sub[gkey],
                                      mode="lines+markers", name=nm))
        gfig.update_layout(yaxis_title=glabel, xaxis_title="Strike",
                           height=340, margin=dict(t=10, b=10, l=10, r=10),
                           legend=dict(orientation="h", y=1.05))
        st.plotly_chart(gfig, width="stretch")
        if gkey == "vanna":
            st.caption("Vanna > 0: the position's delta grows if vol rises — "
                       "long-vol positions get longer into a spike.")
        elif gkey == "charm":
            st.caption("Charm: delta bleed per passing day, all else equal.")

        st.subheader(f"Chain — {exp.date()} (model greeks)")
        wide = cg.pivot(index="strike", columns="type")
        wide.columns = [f"{c}_{t}" for c, t in wide.columns]
        disp = pd.DataFrame(index=wide.index)
        for t in ("call", "put"):
            T = t[0].upper()
            if f"iv_{t}" in wide:
                disp[f"{T} IV %"] = (wide[f"iv_{t}"] * 100).round(1)
            for g_, dec in (("delta", 3), ("gamma", 4), ("theta", 4),
                            ("vanna", 4), ("charm", 4)):
                col = f"{g_}_{t}"
                if col in wide:
                    disp[f"{T} {g_}"] = wide[col].round(dec)
            if f"open_interest_{t}" in wide:
                disp[f"{T} OI"] = wide[f"open_interest_{t}"].fillna(0).astype(int)
            if f"volume_{t}" in wide:
                disp[f"{T} vol"] = wide[f"volume_{t}"].fillna(0).astype(int)
        disp.index.name = "Strike"
        st.dataframe(disp, width="stretch")

    if oa_ticker == "VIX":
        exercise_note = ("VIX options are on futures — greeks approximate.")
    elif oa_ticker in ("SPX", "RUT", "NDX"):
        exercise_note = ("Index options are European-style (cash-settled).")
    else:
        exercise_note = ("Listed equity options are American-style, so "
                         "deep-ITM greeks are approximate.")
    _rf_txt = (f"r={rf:.1%} (fallback — T-bill fetch failed)"
               if _rf_fallback else f"r={rf:.1%} (3M T-bill)")
    _q_txt = (f"q={q:.2%} (fallback — dividend-yield fetch failed)"
              if _q_fallback else f"q={q:.2%}")
    st.caption(f"{_chain_caption} · "
               f"{_rf_txt}, {_q_txt} · Greeks via Black-Scholes "
               f"(European); {exercise_note} Not investment advice.")


# ============================== CHANGELOG ==============================
st.sidebar.divider()
# Data as-of stamp: latest date in the bundled options archive
# (data/options_history.csv, via the already-cached ivh loader) — derived
# at runtime, never hardcoded, so it moves forward with each archive
# rebuild. The price-freshness claim is scoped per tool (2026-12-12):
# only Options Analytics sees ~15-min-delayed quotes (and even those
# sit in a 15-min cache, so up to ~30 min old); Asset Mix and Strategy
# Tester run on daily closes cached up to 24h, stamped with the last
# close date actually loaded. Hidden silently if the archive is
# missing/unreadable.
if _hist_date is not None:
    if tool == "Options Analytics":
        _price_note = ("live chains via Yahoo Finance — quotes ~15 min "
                       "delayed, cached ≤15 min (up to ~30 min old)")
    elif _closes_asof is not None:
        _price_note = (f"prices are Yahoo Finance daily closes through "
                       f"{_closes_asof:%b %d, %Y}, cached up to 24h "
                       "(↻ Refresh data forces a refetch)")
    else:
        _price_note = ("prices are Yahoo Finance daily closes, "
                       "cached up to 24h (↻ Refresh data forces a refetch)")
    st.sidebar.caption(
        f"Data as of {_hist_date:%b %d, %Y} · options archive (hourly); "
        f"{_price_note}"
    )
st.sidebar.page_link("pages/changelog.py", label="Changelog")
