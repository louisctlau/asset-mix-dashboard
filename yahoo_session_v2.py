"""Shared bounded sessions for every Yahoo Finance call in the app.

yfinance passes no timeout of its own, so a tarpitted Yahoo request
can hang a tab indefinitely. Every Yahoo call in Portfolio Lab —
option chains, daily closes, dividend yield, risk-free rate,
earnings calendar, fund holdings — goes through one of these
sessions so each HTTP request is capped (15s by default).

Two transports (2026-12-14): since Dec 12 Yahoo has 429'd
("Crumb fetch rate-limited") every call on the plain requests
session while the Chrome-impersonating curl_cffi session — which
the option-chain fetch already used — works from the same machine
in the same minute. Yahoo is throttling the plain session's
fingerprint/crumb flow, not the IP or the endpoints. Callers
therefore try the impersonated transport first and fall back to
the plain session (the reverse of the chains' original order:
trying the proven-dead transport first just burns a failed crumb
fetch on every call). If curl_cffi is unavailable the list is
plain-only, degrading to the pre-fix behaviour.

Renamed from yahoo_session.py so Streamlit Cloud picks up the
fresh module instead of serving the stale import.
"""
from __future__ import annotations

import requests


class TimeoutSession(requests.Session):
    """requests session with a per-request timeout (seconds)."""

    def __init__(self, timeout: float = 15):
        super().__init__()
        self._timeout = timeout

    def request(self, *args, **kwargs):
        kwargs.setdefault("timeout", self._timeout)
        return super().request(*args, **kwargs)


def curl_session(timeout: float = 15):
    """Chrome-impersonating session with a per-request timeout.

    Returns None when curl_cffi is unavailable — callers then run
    the plain-session path only.
    """
    try:
        from curl_cffi.requests import Session as _CurlSession

        class _CurlTimeoutSession(_CurlSession):
            def request(self, *args, **kwargs):
                kwargs.setdefault("timeout", timeout)
                return super().request(*args, **kwargs)

        return _CurlTimeoutSession(impersonate="chrome")
    except Exception:  # noqa: BLE001 - curl_cffi missing; degrade gracefully
        return None


def yahoo_sessions(timeout: float = 15) -> list:
    """Yahoo transports to try, in order: impersonated, then plain.

    Both are timeout-bounded. Fresh sessions per call so a poisoned
    crumb/cookie state never carries across fetches.
    """
    sessions = []
    curl = curl_session(timeout)
    if curl is not None:
        sessions.append(curl)
    sessions.append(TimeoutSession(timeout))
    return sessions
