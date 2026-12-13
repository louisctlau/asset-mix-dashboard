"""Shared bounded session for every Yahoo Finance call in the app.

yfinance passes no timeout of its own, so a tarpitted Yahoo request
can hang a tab indefinitely. Every Yahoo call in Portfolio Lab —
option chains, daily closes, dividend yield, risk-free rate,
earnings calendar, fund holdings — goes through this session so
each HTTP request is capped (15s by default).

Extracted 2026-12-12 from option_chains.py (where the chain fetch
already used it) when the remaining bare-yfinance calls in app.py
and lookthrough were bounded too.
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
