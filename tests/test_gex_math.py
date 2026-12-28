"""Pure-math tests for Portfolio Lab GEX (gex_v3) — Tier 2 item 14.

Run locally before pushing (no CI):  python -m pytest tests/ -q

These pin the CURRENT displayed convention as-is; they change no
numbers. Convention [gex-v5]: calls +, puts -, GEX(strike) =
(call_OI*call_gamma - put_OI*put_gamma) * 100 * spot, $M per 1-pt
move, nearest 3 expiries, oi>0 and gamma>0 only. Flip (zero_gamma)
is the last strike where the running total is still negative — the
level above which cumulative GEX stays positive; a negative total
or a one-signed-positive chain has no flip.

KNOWN GAP (Tier 1 item 3, deliberately NOT fixed here): USMS
gex_v8 additionally requires a material negative excursion
(> max($1M, 1% of gross |GEX|)) before printing a flip, so an
epsilon-negative dip prints no flip there. Portfolio Lab gex_v3
still uses the bare `cumsum < 0` rule and WILL print an epsilon
flip. test_epsilon_flip_pins_current_pl_behaviour documents that
divergence so the parity fix, when Louis approves it, updates this
test deliberately instead of silently changing displayed numbers.

Sizing helper: spot=100, gamma=0.01, OI=1000 gives
0.01*1000*100*100/1e6 = 0.1 ($M/pt) per row, so net GEX per strike
below is readable directly from the OI column (OI=1000 -> 0.1).
"""
import sys
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import gex_v3 as gex  # noqa: E402

EXP = pd.Timestamp("2027-01-15")


def chain(rows, spot=100.0):
    """rows: (strike, option_type, open_interest[, expiry[, gamma]])."""
    recs = []
    for r in rows:
        strike, otype, oi = r[0], r[1], r[2]
        expiry = r[3] if len(r) > 3 else EXP
        gamma = r[4] if len(r) > 4 else 0.01
        recs.append({"expiry": expiry, "option_type": otype,
                     "strike": float(strike), "open_interest": oi,
                     "cboe_gamma": gamma})
    return gex.gex_by_strike(pd.DataFrame(recs), spot)


def test_sign_convention_calls_positive_puts_negative():
    g = chain([(100, "call", 1000), (100, "put", 3000)])
    row = g["strikes"].iloc[0]
    assert row["calls"] == pytest.approx(0.1)
    assert row["puts"] == pytest.approx(-0.3)
    assert row["net_gex"] == pytest.approx(-0.2)
    assert g["total_net"] == pytest.approx(-0.2)


def test_flip_is_last_negative_strike():
    # net by strike: -0.1, -0.1, +0.3 -> cumsum -0.1, -0.2, +0.1
    g = chain([(90, "put", 1000), (95, "put", 1000),
               (105, "call", 3000)])
    assert g["zero_gamma"] == 95.0
    assert g["total_net"] == pytest.approx(0.1)


def test_flip_ignores_crossing_that_flips_back():
    # net: -0.2, +0.3, -0.2, +0.3 -> cumsum -0.2, +0.1, -0.1, +0.2.
    # First-crossing rule would say 90; stays-positive rule says 100.
    g = chain([(90, "put", 2000), (95, "call", 3000),
               (100, "put", 2000), (105, "call", 3000)])
    assert g["zero_gamma"] == 100.0


def test_negative_total_has_no_flip():
    g = chain([(90, "put", 2000), (105, "call", 1000)])
    assert g["total_net"] < 0
    assert g["zero_gamma"] is None


def test_one_signed_positive_has_no_flip():
    g = chain([(90, "call", 1000), (105, "call", 1000)])
    assert g["total_net"] > 0
    assert g["zero_gamma"] is None


def test_epsilon_flip_pins_current_pl_behaviour():
    # KNOWN GAP vs USMS materiality rule (see module docstring):
    # a -$1k cumulative dip against a +$100k total still prints a
    # flip in Portfolio Lab today. Pinning current behaviour only;
    # the Tier 1 parity fix must update this test on purpose.
    g = chain([(90, "put", 10), (105, "call", 1000)])
    assert g["zero_gamma"] == 90.0


def test_walls_are_spot_relative():
    # Call wall: largest call GEX at/above spot. Put wall: most
    # negative put GEX at/below spot. Bigger rows on the wrong side
    # of spot must not win.
    g = chain([(80, "call", 9000), (110, "call", 2000),
               (120, "call", 3000), (70, "put", 1000),
               (90, "put", 4000), (130, "put", 9000)])
    assert g["call_wall"] == 120.0
    assert g["put_wall"] == 90.0


def test_nearest_three_expiries_only():
    exps = [pd.Timestamp(d) for d in
            ("2027-01-15", "2027-01-22", "2027-01-29", "2027-02-19")]
    rows = [(100, "call", 1000, e) for e in exps[:3]]
    rows.append((100, "call", 99000, exps[3]))  # 4th expiry: excluded
    g = chain(rows)
    assert g["total_net"] == pytest.approx(0.3)
    assert len(g["expiries"]) == 3


def test_zero_oi_and_zero_gamma_rows_excluded():
    g = chain([(100, "call", 1000), (90, "put", 0),
               (95, "put", 5000, EXP, 0.0)])
    assert g["total_net"] == pytest.approx(0.1)
    assert list(g["strikes"]["strike"]) == [100.0]


def test_empty_chain_raises():
    with pytest.raises(RuntimeError):
        chain([(100, "call", 0)])


def _chart(rows, spot):
    return gex.gex_chart(chain(rows, spot=spot), "t")


def test_chart_buckets_width_by_spot():
    # spot 700 -> $5 buckets: strikes 700+704 share bucket 700-705,
    # 705 starts the next. Bar x is the bucket centre, sums add.
    fig = _chart([(700, "call", 1000), (704, "call", 1000),
                  (705, "put", 1000)], spot=700.0)
    bar = fig.data[0]
    # gamma/OI sizing at spot 700: 0.01*1000*100*700/1e6 = 0.7/row
    assert list(bar.x) == [702.5, 707.5]
    assert list(bar.y) == pytest.approx([1.4, -0.7])
    assert list(bar.customdata) == ["700–705", "705–710"]
    assert list(bar.marker.color) == ["#2ecc71", "#e74c3c"]


def test_chart_bucket_widths_mid_and_low_spot():
    # spot 200 -> $2 buckets; spot 100 -> $1 buckets.
    fig = _chart([(200, "call", 1000), (201, "call", 1000),
                  (202, "call", 1000)], spot=200.0)
    assert list(fig.data[0].x) == [201.0, 203.0]
    fig = _chart([(100, "call", 1000), (101, "call", 1000)], spot=100.0)
    assert list(fig.data[0].x) == [100.5, 101.5]


def test_chart_window_is_plus_minus_8pct():
    # Strikes outside ±8% of spot are not drawn (but still count in
    # totals/flip, which are computed on the full chain).
    g = chain([(50, "put", 1000), (100, "call", 1000),
               (200, "call", 1000)], spot=100.0)
    fig = gex.gex_chart(g, "t")
    assert list(fig.data[0].x) == [100.5]
    assert g["total_net"] == pytest.approx(0.1)


def test_gex_read_wording():
    long_g = chain([(105, "call", 3000), (90, "put", 1000)])
    read = gex.gex_read(long_g)
    assert "long gamma" in read and "γflip at 90" in read
    short_g = chain([(90, "put", 3000)])
    read = gex.gex_read(short_g)
    assert "short gamma" in read and "γflip" not in read
