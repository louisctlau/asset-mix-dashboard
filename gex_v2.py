"""Gamma exposure (GEX) — same convention as the US Market Sentiment app.

    GEX(strike) = (call_OI * call_gamma - put_OI * put_gamma) * 100 * spot

in $M of delta-hedge flow per 1-pt move, summed over the nearest 3
expiries. Dealer positioning assumption (standard): dealers are long
calls / short puts, so calls add positive exposure and puts negative.
Positive net GEX = dealers long gamma (dampens moves, pinning);
negative = dealers short gamma (amplifies moves). [gex-v5]

Gamma input is CBOE's listed per-contract gamma (same source as USMS);
open interest is prior-day. The chart bins net GEX into strike
buckets ($5 for spot >= 400, $2 for 150-400, $1 below) — $1 strikes
across ±8% make ~120 hairline bars; bucketing keeps the shape while
each bar stays wide enough to read. Walls, flip and totals are still
computed on the $1 strikes, so only the display is binned.

2026-12-10: renamed from gex.py (same stale-module pattern as
iv_history_v2 -> v3) so Streamlit Cloud picks up the fresh module.
Flip rule changed at the same time: the old rule took the FIRST
negative-to-positive crossing of the running total from the bottom
of the whole chain, which picked up tail noise — NVDA Dec 10 read a
flip at $80, 37% below spot, from a ~$7k wobble against a -$52M
total, in strikes the chart never shows. The flip is now the level
above which the running total stays positive — the last strike
where it is still negative; a crossing that flips straight back is
tail noise, not a regime change, and when the total is negative
there is no flip at all (no line, metric reads "—"). Lines are
only drawn inside the ±8% window the chart shows, so a marker
outside it can't stretch the axis.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
import plotly.graph_objects as go


def gex_by_strike(chain: pd.DataFrame, spot: float,
                  n_expiries: int = 3) -> dict:
    """Aggregate GEX by strike over the nearest `n_expiries`."""
    df = chain[(chain["open_interest"].fillna(0) > 0)
               & (chain["cboe_gamma"].fillna(0) > 0)].copy()
    if df.empty:
        raise RuntimeError("no usable OI/gamma in chain")
    expiries = sorted(df["expiry"].unique())[:n_expiries]
    df = df[df["expiry"].isin(expiries)]
    df["side"] = np.where(df["option_type"] == "call", "calls", "puts")
    df["sign"] = np.where(df["option_type"] == "call", 1.0, -1.0)
    df["gex_m"] = (df["sign"] * df["cboe_gamma"] * df["open_interest"]
                   * 100.0 * spot / 1e6)

    piv = df.pivot_table(index="strike", columns="side", values="gex_m",
                         aggfunc="sum").fillna(0.0)
    for c in ("calls", "puts"):
        if c not in piv.columns:
            piv[c] = 0.0
    piv["net_gex"] = piv["calls"] + piv["puts"]  # puts already negative
    piv = piv.sort_index()

    exp_piv = df.pivot_table(index="strike", columns="expiry", values="gex_m",
                             aggfunc="sum").fillna(0.0).sort_index()

    total_net = float(piv["net_gex"].sum())
    above = piv[piv.index >= spot]
    below = piv[piv.index <= spot]
    call_wall = (float(above["calls"].idxmax())
                 if not above.empty and (above["calls"] > 0).any() else None)
    put_wall = (float(below["puts"].idxmin())
                if not below.empty and (below["puts"] < 0).any() else None)
    # Zero-gamma: the level above which the running total stays
    # positive — the last strike where it is still negative. A
    # negative→positive crossing that flips straight back is tail
    # noise, not a regime change, and a running total that ends
    # negative has no flip at all (dealers short gamma at every
    # strike). Same rule as the USMS tab and the history builder.
    # (Dec 10, 2026: the first-crossing rule put NVDA's flip at $80,
    # 37% below spot, on a ~$7k wobble against a -$52M total; the
    # nearest-crossing-in-window version that briefly replaced it
    # could still pick a crossing that flips back, so the rule is
    # the stays-positive one.)
    cumsum = piv["net_gex"].cumsum()
    neg = cumsum < 0
    if bool(neg.iloc[-1]) or not bool(neg.any()):
        zero_gamma = None
    else:
        zero_gamma = float(neg[neg].index.max())

    return {"spot": spot, "expiries": expiries,
            "strikes": piv.reset_index(),
            "by_expiry": exp_piv,  # strike-indexed, one column per expiry
            "total_net": total_net,
            "call_wall": call_wall, "put_wall": put_wall,
            "zero_gamma": zero_gamma}


def gex_chart(g: dict, title: str) -> go.Figure:
    """Net GEX by strike ($M per 1-pt move), bucketed so bars are wide
    enough to read: green = dealers long gamma, red = short gamma.
    Spot, walls, γflip overlaid. Same layout as the USMS GEX chart."""
    df = g["strikes"]
    spot = g["spot"]
    df = df[(df["strike"] >= spot * 0.92) & (df["strike"] <= spot * 1.08)]
    width = 5 if spot >= 400 else (2 if spot >= 150 else 1)
    binned = df.assign(
        bucket=(df["strike"] // width * width).astype(int)).groupby(
        "bucket", as_index=False)["net_gex"].sum()
    binned["centre"] = binned["bucket"] + width / 2
    binned["label"] = (binned["bucket"].astype(str) + "–"
                       + (binned["bucket"] + width).astype(str))
    y = binned["net_gex"]
    colors = ["#2ecc71" if v >= 0 else "#e74c3c" for v in y]
    fig = go.Figure(go.Bar(x=binned["centre"], y=y, marker_color=colors,
                           name="GEX by strike ($M/pt)",
                           customdata=binned["label"],
                           hovertemplate="Strikes %{customdata}<br>"
                                         "Net GEX $%{y:+.0f}M/pt"
                                         "<extra></extra>"))
    # The four vertical lines often sit within a strike or two of each
    # other, so their top-of-chart labels used to print on top of each
    # other. Stagger them down from the top in fixed 20px steps so each
    # label stays legible, and give each label its own line's colour as
    # the background, with the text in whichever of black/white
    # contrasts best against it (WCAG: spot blue -> white 4.8:1, put
    # green -> black 10.0:1, call red -> black 5.5:1, flip yellow ->
    # black 12.6:1). Lines are only drawn inside the ±8% window the
    # chart shows — a marker outside it would stretch the axis and
    # shrink the bars (Dec 10, 2026: a flip at $80 stretched NVDA's
    # axis down to 80 and left the bottom half empty).
    lo, hi = spot * 0.92, spot * 1.08
    fig.add_vline(x=spot, line_color="#1f77b4", line_width=2,
                  annotation_text=f"Spot {spot:.0f}",
                  annotation_position="top", annotation_yshift=0,
                  annotation_bgcolor="#1f77b4", annotation_font_color="white")
    if g["put_wall"] and lo <= g["put_wall"] <= hi:
        fig.add_vline(x=g["put_wall"], line_color="#2ecc71", line_dash="dash",
                      annotation_text=f"Put wall {g['put_wall']:.0f}",
                      annotation_position="top", annotation_yshift=-20,
                      annotation_bgcolor="#2ecc71", annotation_font_color="black")
    if g["call_wall"] and lo <= g["call_wall"] <= hi:
        fig.add_vline(x=g["call_wall"], line_color="#e74c3c", line_dash="dash",
                      annotation_text=f"Call wall {g['call_wall']:.0f}",
                      annotation_position="top", annotation_yshift=-40,
                      annotation_bgcolor="#e74c3c", annotation_font_color="black")
    if g["zero_gamma"] and lo <= g["zero_gamma"] <= hi:
        fig.add_vline(x=g["zero_gamma"], line_color="#f1c40f", line_dash="dot",
                      annotation_text=f"γflip {g['zero_gamma']:.0f}",
                      annotation_position="top", annotation_yshift=-60,
                      annotation_bgcolor="#f1c40f", annotation_font_color="black")
    fig.update_layout(title=title, height=420, margin=dict(t=40, b=10),
                      xaxis_title=f"Strike (${width} buckets)",
                      yaxis_title="Net GEX ($M per 1-pt move)",
                      bargap=0.15)
    return fig


def gex_read(g: dict) -> str:
    """One-line interpretation of the positioning."""
    t = g["total_net"]
    tone = ("dealers long gamma — moves tend to be dampened/pinned"
            if t > 0 else
            "dealers short gamma — moves tend to be amplified")
    zg = (f" γflip at {g['zero_gamma']:.0f}: below it, dealers are "
          f"short gamma and moves can accelerate." if g["zero_gamma"] else "")
    return f"Net GEX ${t:+.0f}M/pt — {tone}.{zg}"
