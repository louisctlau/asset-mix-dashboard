"""Live option chains — Yahoo Finance first, CBOE delayed as fallback.

2026-11-20: CBOE moved its delayed-quotes API to cdn-api.cboe.com and
put Cloudflare bot protection in front of it — every server-side fetch
(urllib, curl, even a real browser) now gets a 403 "Attention Required"
page, so the live CBOE feed is unusable from Streamlit Cloud. Yahoo
Finance option chains carry the same fields the app needs (bid/ask,
volume, open interest, IV) and work from here; the app computes its own
Black-Scholes greeks from IV anyway, so the Yahoo path fills the
cboe_delta / cboe_gamma columns with model values (r = 5%, q = 0) and
downstream code (volsurface skew, GEX) is untouched. CBOE stays as a
one-shot fallback in case it unblocks later.

2026-12-10: Yahoo rate-limits Streamlit Cloud's shared IPs (HTTP 429)
most days, so the live fetch fell through to the archive snapshot and
the tab showed yesterday's data. The Yahoo attempt now runs twice on
two transports — plain yfinance first, then yfinance through a
Chrome-impersonating curl_cffi session (the same two-transport pattern
USMS uses for its ZQ history) — before CBOE/archive. The raw Yahoo
options endpoint 401s without a crumb, so the second transport reuses
yfinance itself with the impersonated session rather than hitting the
endpoint directly. Live chains stay cached 15 min in the app
(load_chain_bundle ttl=900), so a good fetch serves the window and the
data is at most 15 minutes delayed.
"""
from __future__ import annotations

import json
import time
import urllib.request
from datetime import date

import pandas as pd
import requests
import yfinance as yf

import greeks as _gk

TICKERS = ["NVDA", "AMD", "MU", "AAPL", "META", "GOOG"]  # archive universe;
# the app itself accepts any ticker with a listed option chain.
CBOE_URL = "https://cdn.cboe.com/api/global/delayed_quotes/options/{}.json"

# Index options need CBOE's underscore-prefixed symbols; Yahoo quotes the
# cash indices with a ^ prefix. Plain tickers pass through unchanged.
INDEX_TICKERS = {
    "SPX": ("_SPX", "^SPX"),
    "RUT": ("_RUT", "^RUT"),
    "NDX": ("_NDX", "^NDX"),
    "VIX": ("_VIX", "^VIX"),
}

_RF = 0.05  # model-greeks risk-free rate (r barely moves delta/gamma)
_MAX_EXPIRIES = 20  # bounds the Yahoo fetch (~1s/expiry); term structure uses 12


def resolve_ticker(ticker: str) -> tuple[str, str]:
    """Map a user-entered ticker to (CBOE symbol, Yahoo symbol)."""
    t = ticker.strip().upper()
    return INDEX_TICKERS.get(t, (t, t))


def _get(url: str, tries: int = 3) -> dict:
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read())
        except Exception as e:  # noqa: BLE001 - retry then report
            last = e
            time.sleep(5 * (i + 1))
    raise RuntimeError(f"CBOE fetch failed after {tries} tries: {last}")


def _parse_occ(sym: str) -> tuple[str, str, float]:
    """OCC symbol like NVDA260928C00100000 -> (expiry, type, strike)."""
    core = sym.strip()
    expiry = f"20{core[-15:-13]}-{core[-13:-11]}-{core[-11:-9]}"
    otype = "call" if core[-9] == "C" else "put"
    strike = int(core[-8:]) / 1000.0
    return expiry, otype, strike


def _model_greeks(spot: float, strike: float, expiry: str, iv: float,
                  kind: str) -> dict:
    """BS delta/gamma/theta/vega for one contract (r=5%, q=0)."""
    d = max((date.fromisoformat(expiry) - date.today()).days, 0.5) / 365.0
    try:
        g = _gk.greeks(spot, strike, d, _RF, 0.0, max(iv, 1e-4), kind)
        return {"cboe_delta": g["delta"], "cboe_gamma": g["gamma"],
                "cboe_theta": g["theta"], "cboe_vega": g["vega"]}
    except Exception:  # noqa: BLE001 - leave greeks blank, keep the row
        return {"cboe_delta": None, "cboe_gamma": None,
                "cboe_theta": None, "cboe_vega": None}


def _dedupe(df: pd.DataFrame) -> pd.DataFrame:
    """Drop alternate-root duplicates (B1SPY next to SPY etc.) keeping the
    most liquid contract per (expiry, strike, type)."""
    if df.empty:
        return df
    return (df.assign(_vol=df["volume"].fillna(0),
                      _oi=df["open_interest"].fillna(0))
              .sort_values(["_vol", "_oi"], ascending=False)
              .drop_duplicates(subset=["expiry", "strike", "option_type"])
              .drop(columns=["_vol", "_oi"]).reset_index(drop=True))


class _TimeoutSession(requests.Session):
    """requests session with a per-request timeout. yfinance passes no
    timeout of its own, so a tarpitted Yahoo request can hang a tab
    indefinitely; every Yahoo call through this session is capped."""

    def request(self, *args, **kwargs):
        kwargs.setdefault("timeout", 15)
        return super().request(*args, **kwargs)


def _curl_session():
    """Chrome-impersonating session for the second Yahoo transport.

    Returns None when curl_cffi is unavailable — the caller then runs
    the yfinance-only path. Verified 2026-12-10: yfinance through this
    session returns expiries, chains and spot normally.
    """
    try:
        from curl_cffi.requests import Session as _CurlSession

        class _CurlTimeoutSession(_CurlSession):
            def request(self, *args, **kwargs):
                kwargs.setdefault("timeout", 15)
                return super().request(*args, **kwargs)

        return _CurlTimeoutSession(impersonate="chrome")
    except Exception:  # noqa: BLE001 - curl_cffi missing; degrade gracefully
        return None


def _fetch_yahoo(yahoo_sym: str,
                 max_expiries: int = _MAX_EXPIRIES) -> tuple[pd.DataFrame, float]:
    """Full chain from Yahoo Finance option chains (one request/expiry).

    Bounded (2026-11-20, midday): Yahoo intermittently rate-limits
    Streamlit Cloud's shared IPs and sometimes tarpits instead of
    failing fast — an unbounded 3-attempt retry hung the USMS GEX tab
    for 6+ minutes. Each attempt now has a 60s deadline and every
    request a 15s timeout, and the second attempt runs only when the
    first failed fast. A slow failure is never retried.

    Two transports (2026-12-10): the first attempt uses yfinance's
    default session; the second runs yfinance through a
    Chrome-impersonating curl_cffi session, which gets past Yahoo's
    rate-limit on the shared Cloud IPs when the plain session 429s.
    """
    sessions = [_TimeoutSession()]
    curl = _curl_session()
    if curl is not None:
        sessions.append(curl)
    last = None
    for attempt, sess in enumerate(sessions):
        t0 = time.monotonic()
        try:
            return _fetch_yahoo_once(yahoo_sym, max_expiries,
                                     time.monotonic() + 60, session=sess)
        except Exception as e:  # noqa: BLE001 - retry once if fast, else report
            last = e
            if attempt == 0 and time.monotonic() - t0 < 10:
                time.sleep(3)
                continue
            break
    raise RuntimeError(f"Yahoo failed for {yahoo_sym}: {last}")


def _fetch_yahoo_once(yahoo_sym: str,
                      max_expiries: int = _MAX_EXPIRIES,
                      deadline: float = None,
                      session=None) -> tuple[pd.DataFrame, float]:
    t = yf.Ticker(yahoo_sym, session=session or _TimeoutSession())
    expiries = list(t.options or [])
    if not expiries:
        raise RuntimeError(f"Yahoo returned no expiries for {yahoo_sym}")
    if deadline is not None and time.monotonic() > deadline:
        raise RuntimeError(f"Yahoo timed out for {yahoo_sym}")
    hist = t.history(period="1d")
    if hist is not None and not hist.empty:
        spot = float(hist["Close"].iloc[-1])
    else:
        spot = float(t.fast_info.get("last_price") or 0) or None
    if not spot:
        raise RuntimeError(f"Yahoo returned no spot for {yahoo_sym}")
    rows = []
    fails = 0
    for exp in expiries[:max_expiries]:
        if deadline is not None and time.monotonic() > deadline:
            break
        try:
            chain = t.option_chain(exp)
        except Exception:  # noqa: BLE001 - skip an expiry that fails
            fails += 1
            if fails >= 3:
                break
            continue
        fails = 0
        for kind, frame in (("call", chain.calls), ("put", chain.puts)):
            for _, row in frame.iterrows():
                iv = row.get("impliedVolatility")
                if iv is None or not (0 < float(iv) < 5):
                    continue
                strike = float(row["strike"])
                rows.append({
                    "expiry": exp,
                    "option_type": kind,
                    "strike": strike,
                    "bid": row.get("bid"),
                    "ask": row.get("ask"),
                    "volume": row.get("volume"),
                    "open_interest": row.get("openInterest"),
                    "iv": float(iv),
                    **_model_greeks(spot, strike, exp, float(iv), kind),
                })
    df = pd.DataFrame(rows)
    if df.empty:
        raise RuntimeError(f"Yahoo returned no usable contracts for {yahoo_sym}")
    df["expiry"] = pd.to_datetime(df["expiry"])
    for c in ("bid", "ask", "iv", "cboe_delta", "cboe_gamma",
              "cboe_theta", "cboe_vega"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return _dedupe(df), spot


def _fetch_cboe(cboe_sym: str) -> tuple[pd.DataFrame, float | None]:
    """Full chain from CBOE delayed quotes (one quick try — used as a
    fallback now that Cloudflare blocks it from servers)."""
    data = _get(CBOE_URL.format(cboe_sym), tries=1)["data"]
    und = data.get("current_price") or data.get("close")
    rows = []
    for o in data.get("options", []):
        try:
            expiry, otype, strike = _parse_occ(o["option"])
        except Exception:  # noqa: BLE001 - skip malformed symbols
            continue
        rows.append({
            "expiry": expiry,
            "option_type": otype,
            "strike": strike,
            "bid": o.get("bid"),
            "ask": o.get("ask"),
            "volume": o.get("volume"),
            "open_interest": o.get("open_interest"),
            "iv": o.get("iv"),
            "cboe_delta": o.get("delta"),
            "cboe_gamma": o.get("gamma"),
            "cboe_theta": o.get("theta"),
            "cboe_vega": o.get("vega"),
        })
    df = pd.DataFrame(rows)
    if not df.empty:
        df["expiry"] = pd.to_datetime(df["expiry"])
        for c in ("bid", "ask", "iv", "cboe_delta", "cboe_gamma",
                  "cboe_theta", "cboe_vega"):
            df[c] = pd.to_numeric(df[c], errors="coerce")
        df = _dedupe(df)
    return df, (float(und) if und else None)


def fetch_chain(ticker: str) -> tuple[pd.DataFrame, float | None, str]:
    """Fetch the full chain for one ticker, Yahoo first, CBOE fallback.

    Yahoo runs on two transports (plain yfinance, then yfinance through
    a Chrome-impersonating curl_cffi session) before CBOE is tried.
    Returns (chain DataFrame, underlying price or None, source name).
    Raises RuntimeError if both sources fail.
    """
    cboe_sym, yahoo_sym = resolve_ticker(ticker)
    errors = []
    try:
        df, spot = _fetch_yahoo(yahoo_sym)
        if not df.empty and spot:
            return df, spot, "Yahoo Finance"
        errors.append("Yahoo: empty chain")
    except Exception as e:  # noqa: BLE001 - fall through to CBOE
        errors.append(f"Yahoo: {e}")
    try:
        df, spot = _fetch_cboe(cboe_sym)
        if not df.empty and spot:
            return df, spot, "CBOE"
        errors.append("CBOE: empty chain")
    except Exception as e:  # noqa: BLE001 - report both failures
        errors.append(f"CBOE: {e}")
    raise RuntimeError(f"No chain data for {ticker} ({'; '.join(errors)})")
