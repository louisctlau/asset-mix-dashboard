# Portfolio Lab

Three tools in one Streamlit app:

**Asset Mix Dashboard** — define a hypothetical asset mix (tickers + target
weights) and see what it would have done: allocation, growth of capital vs
benchmark, risk stats (CAGR, volatility, Sharpe, max drawdown), drawdowns,
holding correlations, and weight drift.

**Strategy Tester** — backtest stock/option strategies on historical prices
with options priced by Black-Scholes (European, no early exercise, no
bid/ask). Strategies: Buy & Hold, Covered Call, Cash-Secured Put, Bull Call
Spread, Bear Put Spread, Long Straddle, Iron Condor. Strikes are set by delta
target at entry; positions are held to expiry and rolled immediately.
Gross figures exclude costs; net figures deduct commission + slippage per
side (defaults $0.65/contract/side + $0.01/share/side; stock legs carry no
commission).

**Options Analytics** — greeks and the volatility surface on the live Yahoo
Finance option chain (quotes ~15 min delayed, cached ≤15 min; hourly
archive snapshot as fallback when the live fetch fails — CBOE is
Cloudflare-blocked) for any US stock, ETF, or index option — type any
ticker (SPX/RUT/NDX/VIX map to Yahoo's `^`-prefixed index symbols):
- Greeks: delta, gamma, theta, vanna, charm per contract (`greeks_v2.py`,
  Black-Scholes with dividend yield; theta/charm per calendar day, vanna per
  vol point). Vanna and charm are computed here, not published by the chain
  source.
- Volatility: smile (IV vs strike per expiry), 25-delta risk reversal and
  butterfly skew across expiries, ATM-IV term structure (`volsurface_v2.py`,
  using the chain's listed IVs).
- Gamma exposure: net GEX by strike ($M/pt) over the nearest 3 expiries,
  bucketed into wide green/red bars, with call/put walls and γflip
  (`gex_v3.py`) — same convention as the US Market Sentiment app.

## Run locally

```bash
pip install -r requirements.txt
streamlit run app.py
```

## Deploy (Streamlit Community Cloud)

New app → existing repo `louisctlau/asset-mix-dashboard`, branch `main`,
main file `app.py`.

## Notes

- Data: Yahoo Finance adjusted closes (dividends reinvested), cached 24h.
- Rebalancing: monthly / quarterly / annual / none.
- Benchmarks: SPY or a monthly-rebalanced 60/40 SPY/BND.
- Options Analytics: chain cached 15 min; expiries under 1 day out are
  excluded (0DTE smiles are degenerate). Greeks verified against finite
  differences (delta, gamma, theta, vega, vanna, charm, call/put parity).
  Listed equity options are American-style, so deep-ITM model greeks are
  approximate.
- Hypothetical backtest — not investment advice.
