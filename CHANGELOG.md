# Changelog — Portfolio Lab

## 2026-12-28 — Failure caching fixed, ↻ Refresh data button, GEX tests, pinned requirements (Tier 2 items 9 + 14)

- Fallbacks no longer pin for 24h. The risk-free-rate fallback (4%), dividend-yield fallback (q=0), a failed earnings-calendar fetch ("no date"), and a failed holdings-snapshot read were all returned from `@st.cache_data(ttl=86400)` loaders, so one Yahoo 429 froze the labelled-but-wrong value for a full day. Each cached loader now raises on failure (exceptions are never cached — the USMS raise-don't-cache pattern) and a wrapper renders the same fallback value immediately, negative-cached for 120s so widget reruns don't re-hammer Yahoo's crumb flow; after 120s the next visit retries, and ↻ Refresh retries at once. The archived-chain frame read got the same treatment (its failure `None` was cached for the 15-min TTL). Chain and look-through failures already raised, but retried on every rerun; they now share the 120s negative cache, falling back to the archive snapshot meanwhile. Successful loads keep their TTLs (closes/rf/div-yield/earnings/look-through 24h, chains/archive 15 min), the impersonated-first transport order is unchanged, and no displayed number changes when fetches succeed — only how long a failure sticks. A Yahoo calendar that answers with no earnings date is still a measured `None`, cached normally; only a fetch that fails on both transports is treated as a failure.
- New sidebar "↻ Refresh data" button — Portfolio Lab previously had no way to force freshness. It clears the data-loader caches (closes, chains, archived chain, rf, dividend yield, look-through, holdings snapshot, earnings, archive date stamps, options history) plus the failure negative cache, then reruns once. It is one-shot by construction (no flag stays set, so later loads return to normal TTLs — the USMS force-live bug class), input-keyed compute caches (simulate/stress/Monte Carlo/backtest) are left alone, and a process-wide 120s throttle means repeated clicks by anyone cannot burst Yahoo crumb fetches: a click inside the window is told the data was just refreshed. The sidebar stamp now says closes are "cached up to 24h (↻ Refresh data forces a refetch)".
- `tests/test_gex_math.py`: 14 pytest cases pinning the current GEX convention as-is (calls +/puts −, nearest-3 expiries, oi/gamma filters, stays-positive flip, negative-total and one-signed chains have no flip, spot-relative walls, $5/$2/$1 chart buckets by spot, ±8% chart window, read-line wording). Run locally before pushing: `python -m pytest tests/ -q`. One test deliberately pins a known divergence: Portfolio Lab still prints an epsilon flip (bare `cumsum < 0`) where USMS requires a material negative excursion — that parity fix is Tier 1 item 3, not done here, and the test is marked to be updated on purpose when it lands.
- `requirements.txt` pinned to the known-good locally verified versions (streamlit 1.67.0, yfinance 1.9.0, curl-cffi 0.17.1, pandas 3.1.1, numpy 2.5.5, plotly 7.1.0, requests 2.34.2) instead of wide ranges a Cloud rebuild could jump silently. The pins freeze the current resolution — nothing is upgraded beyond what the old ranges already allowed.
- No imported module changed (fix is in app.py, which Cloud re-executes), so no stale-module rename was needed. Verified locally: pytest 14/14; AppTest clean on all three tools with real closes through Dec 28, 2026 and the Refresh button present; Refresh click clears and refetches, second click inside 120s shows the throttled note; negative-cache harness (actual app.py functions) confirms one fetch per 120s failure window, retry after expiry, success clears the entry. Live Cloud rendering not yet checked at push time.

## 2026-12-21 — Fake holiday/weekend points removed from options history

- The hourly archive had snapshotted prior closes on non-session days, stamping them with the holiday/weekend date: Thanksgiving Nov 26, 2026 (12 ticker rows; SPY spot identical to Nov 25 but net GEX/IV distorted by one-day-shorter expiry math) and Saturday Oct 10, 2026 (7 rows, open interest identical to Oct 9). Both parquets were moved out of the archive and `data/options_history.csv` rebuilt from the remaining archive (516 → 504 → 497 rows; diffs were exactly the fake rows). The archive and GEX-feed jobs now skip NYSE holidays entirely (step-0 session check), so this cannot recur. app.py unchanged (md5 verified identical to remote before push).

## 2026-12-17 — latest_gex_chains.csv carries fetched_at_utc (archive caption honesty)

- `scripts/build_latest_gex_chains.py` now includes the archive's `fetched_at_utc` column in data/latest_gex_chains.csv. The file is rebuilt hourly intraday, but consumers could only caption it with the snapshot DATE, implying a close snapshot that might be minutes old; USMS now captions the actual snapshot time in ET. Older archive parquets without the column build with NULLs (consumers fall back to date-only). Extra column is additive — existing readers select by name.
- CSV rebuilt from the Dec 17 archive in this push: 78,279 rows, snapshot 2026-12-17, fetched_at_utc 15:58–16:00 UTC. Holdings snapshot refreshed alongside (62 rows, as of Dec 17) by the same builder run. app.py unchanged (verified byte-identical to remote before push).

## 2026-12-14 — Yahoo transport fix: impersonated session first, closes load again
- Root cause of the Dec 12–14 outage: Yahoo 429s ("Crumb fetch rate-limited") every call on the plain requests session while the Chrome-impersonating curl_cffi session — which the option-chain fetch already used — works from the same machine in the same minute. It was never an endpoint outage or an IP ban; Tier 2 bounded every Yahoo call with the plain session but only the chains had the impersonated transport, so Asset Mix and Strategy Tester (daily closes) went down while Options Analytics survived on chains with its risk-free rate and dividend yield on labelled fallbacks.
- Every Yahoo call now tries the impersonated transport first and the plain bounded session second (shared helpers in new `yahoo_session_v2.py`): daily closes, risk-free rate, dividend yield, earnings calendar, look-through holdings, and the option chains (order flipped to match). Trying the proven-dead transport first would just burn a failed crumb fetch on every call. All calls stay timeout-bounded (15s/request); a slow failure is still never retried; if curl_cffi is unavailable the app degrades to plain-only. Fallback labels, duplicate-ticker merge, archive fallback and per-tool stamps unchanged.
- The daily holdings snapshot had frozen at Dec 11 on the same 429 (its builder fetches through look-through) with no alarm naming it. The builder path is fixed by the same change, the snapshot is refreshed to Dec 14 in this push, and the archive staleness alarm now covers the holdings snapshot alongside options history and the archived chain (same >2-trading-day rule; warning now reads "Archive stale").
- Modules renamed for Streamlit Cloud freshness (old paths deleted from the repo tree in this push): yahoo_session.py → yahoo_session_v2.py, option_chains_v3.py → option_chains_v4.py, lookthrough_v2.py → lookthrough_v3.py.
- Verified: plain-vs-impersonated reproduced side by side (closes SPY/BND/GLD/QQQ empty vs 5 rows through Dec 14; ^IRX, dividend yield and earnings calendar 429 exceptions vs values; look-through "unknown" vs fund with 10 holdings); AppTest clean on all three tools with real closes — sidebar reads "prices are Yahoo Finance daily closes through Dec 14, 2026, cached up to 24h", Strategy Tester footer renders with gross/net cost wording, Options Analytics footer back to measured "r=4.3% (3M T-bill), q=0.41%" with no fallback labels; holdings builder rerun wrote the Dec 14 snapshot; staleness table checked (Dec 11 holdings quiet Mon/Tue, alarms Wed).

## 2026-12-12 — Hygiene pass: honest copy, labelled fallbacks, caching, dead code out
- Copy sweep: the Strategy Tester footer said "no commissions" directly under net-of-costs P&L — it now states gross excludes costs and net deducts the configured commission + slippage (stock legs no commission), and labels two model limits that were silent: underlying prices are dividend-adjusted closes while the pricer assumes q=0 (flattering covered-call/CSP economics on dividend payers), and "days to expiry" is trading days (30 ≈ 42 calendar days; the sidebar input says so too). The live-IV note credited a "CBOE delayed chain" though the source is Yahoo; the IV-percentile caption said "the six archived names" though the archive carries 12 — the count and names are now read from the history file. Module docstrings (app, volsurface, gex) and the README no longer describe CBOE as the chain source.
- Silent fallbacks are labelled: when the T-bill or dividend-yield fetch fails, the Options Analytics footer reads "r=4.0% (fallback — T-bill fetch failed)" / "q=0.00% (fallback — dividend-yield fetch failed)" instead of printing the defaults as measured values. A genuine zero yield (non-payer, cash index) is not flagged.
- Strategy Tester Live ATM IV now falls back to the archived chain (labelled with its snapshot date) when the live fetch fails, matching Options Analytics, instead of dropping straight to realized vol.
- Rerun cost cut: simulate(), stress episodes, Monte Carlo paths, the strategy backtest and the all-strategies comparison are cached on their inputs; the archived-chain CSV (~14 MB) is downloaded/parsed once per 15-min window and sliced per ticker instead of re-downloaded per ticker; rolling 1-year max drawdown is vectorised (identical values, verified). Same numbers out for same inputs.
- Silent window truncation named: when one holding's history starts later than the rest, a caption by the metrics (and in Compare) names the limiting ticker and the actual backtest window. Best/Worst year and sub-quarter CAGR display "—" instead of "nan%" / annualised fantasy.
- Share links percent-encode every value (benchmark "60/40 (SPY/BND)" broke pasted links); old unencoded links still parse. Fetch errors surface their cause (the missing ticker is named, so typos are fixable) instead of a generic message. Class-share tickers normalise for Yahoo (BRK.B → BRK-B; exchange suffixes like RY.TO untouched).
- Smile truncation captioned: contracts with listed IV but no bid are counted and named as excluded from the smile/greeks instead of vanishing silently.
- Dead code deleted (each verified unused): greeks.implied_vol, the option_chains TICKERS constant, the GEX by_expiry pivot computed on every call, trade_stats Avg win/loss and Best/Worst trade. Comparison/strategy max drawdown caps at -100% when equity crosses zero instead of reading below it.
- Minor state fixes: config re-upload keys on file content (same name, edited file reloads); uploaded capital is rounded to int for the int-stepped widget; pending holdings are consumed once into the editor seed instead of lingering; Monte Carlo caption now states the resampled monthly returns already embed the rebalance rule.
- requirements.txt: pandas floor raised to >=2.2 (the code uses ME/QE/YE aliases and crashes on 2.1.4), requests declared (imported by yahoo_session), sensible upper bounds added throughout.
- Modules renamed for Streamlit Cloud freshness (old paths deleted from the repo tree in this push): greeks.py → greeks_v2.py, volsurface.py → volsurface_v2.py, gex_v2.py → gex_v3.py, strategy_v3.py → strategy_v4.py, strategy_compare.py → strategy_compare_v2.py, option_chains_v2.py → option_chains_v3.py, montecarlo.py → montecarlo_v2.py.
- Verified with AppTest on synthetic closes (Yahoo was 429-ing daily closes): encoded share link round-trips with the 60/40 benchmark; window truncation names the limiting ticker; BRK.B normalises to BRK-B; Live ATM IV falls back to the archived chain (SPY 14.6%, as of 2026-12-11) with honest footer wording; forced T-bill/dividend-yield failures render the fallback labels; IV-percentile caption reads the 12 archived names; rolling-drawdown values identical to the old formula; max drawdown caps at -100% on a zero-crossing equity curve.

## 2026-12-12 — Every Yahoo call bounded; stale-archive alarm; Historical ATM IV mode deleted
- The option-chain fetch was bounded (15s/request) but the other Yahoo calls were not: daily closes (`load_closes`), fund holdings (`lookthrough`), dividend yield, risk-free rate and the earnings calendar all used bare yfinance, so one tarpitted response could hang a tab indefinitely. All of them now go through a shared `TimeoutSession` (new `yahoo_session.py`, extracted from the chain code), and `load_closes` no longer retries a slow failure — fast failures (429s) still get their three attempts, a timeout fails once instead of hanging ~45s. Fallback behaviour unchanged (risk-free 4%, dividend yield 0 on failure). `option_chains.py` → `option_chains_v2.py` and `lookthrough.py` → `lookthrough_v2.py` (renames force fresh imports on Streamlit Cloud; old paths deleted from the repo tree in this push).
- The Strategy Tester's "Historical ATM IV (archive)" volatility mode is deleted, with `load_atm_iv_30d`, `data/atm_iv_30d.csv` and `scripts/build_atm_iv_30d.py`. The archive series ended 2026-11-10 and nothing rebuilt it, so every entry after that date silently fell back to realized vol — a decaying feature presented as current. Trailing realized, Fixed IV and Live ATM IV modes are unchanged. The deletion is reversible from git history if the mode is ever wanted back with a maintained feed.
- Archive staleness alarm: if the options-history max date or the archived-chain snapshot date is more than 2 trading days old, a sidebar warning names the stale source(s) and date(s) instead of the passive stamp being the only signal. Trading-day threshold rather than 3 calendar days — a Friday snapshot is 3 calendar days old every Monday. More than 2 trading days elapsed means at least two weekday archive runs were missed, which a live hourly job cannot produce outside a multi-day holiday.
- Freshness wording is now scoped per tool. The sidebar stamp claimed "~15 min delayed" prices on every tool, but Asset Mix and Strategy Tester run on daily closes cached up to 24h — the stamp now says so, with the last close date actually loaded. Options Analytics states quotes are ~15 min delayed and cached ≤15 min, so up to ~30 min old; the chain caption says the same, and the archive fallback caption now reads "Archived chain as of <date>" instead of stamping the fetch time on old data.
- Verified: hanging-server test times out at the session cap; simulated tarpitted closes fetch fails once (~12s) with the graceful error instead of retrying; staleness table checked (Fri→Mon/Tue quiet, Fri→Wed alarms) and a forced-stale archive renders the sidebar warning; AppTest clean for Asset Mix, Strategy Tester in all three remaining vol modes, and Options Analytics (live chain caption and per-tool stamps read as written; closes tools verified on synthetic closes while Yahoo 429s this VM).

## 2026-12-12 — Duplicate tickers in Asset Mix merge instead of crashing
- Entering the same ticker twice in the holdings editor (or repeating it in a share link, preset, or uploaded config) crashed the app with a raw `InvalidIndexError`: the weights series carried a duplicate index into `simulate()`. Duplicates now merge at the holdings cleanup point, weights summed and first-occurrence order kept — SPY 30% + SPY 20% becomes SPY 50%, and the regenerated share link shows the merged mix. The compare-slot save cleanup got the same merge, since a saved slot with a repeated symbol crashed the comparison the same way. Non-duplicate mixes are unchanged (weights, ordering, normalisation verified). Fix is in `app.py` itself, so no module rename was needed for Streamlit Cloud freshness. Verified: crash reproduced before the fix on editor-style and share-link-style input; after, both merge cleanly and AppTest runs the duplicate share link with zero exceptions on live data.

## 2026-12-10 — GEX chart bars are bucketed and the γflip stops crying wolf
- The GEX by-strike chart drew ~120 hairline horizontal bars (one per $1 strike, stacked by expiry), so the shape was unreadable — the same problem USMS fixed Dec 3 by bucketing. It now mirrors the USMS chart: vertical bars binned into $5/$2/$1 strike buckets (21–23 wide bars across the ±8% window), green for dealer-long-gamma, red for short, with the same staggered line labels and solid colour backings. Walls, flip and totals are still computed on the $1 strikes; only the display is binned.
- The γflip line was the first negative-to-positive crossing of the running total from the bottom of the whole chain, so it picked up tail noise far outside the chart: NVDA read a flip at $80 (37% below spot, a ~$7k wobble against a -$52M total) and the Dec 10 snapshot gave SPY a flip at 505 and AAPL one at 170. The flip is now the level above which the running total stays positive — the last strike where it is still negative; a crossing that flips straight back is tail noise, not a regime change, and when the total is negative there is no flip at all — no line, metric reads "—", and the read line drops the flip clause. (An intermediate nearest-crossing-in-window version was replaced before pushing: it could still pick a crossing that flips back, so the rule is the stays-positive one. Same rule now in the USMS tab and the history builder.) Lines are only drawn inside the ±8% window, so a marker outside it can't stretch the axis.
- `gex.py` renamed to `gex_v2.py` (same stale-module pattern as iv_history_v2 → v3 on this morning's fix) so Streamlit Cloud picks up the fresh module; old path deleted from the repo tree in this push. Verified locally on the Dec 10 archive snapshot: NVDA total -$52M, no flip, 21 bars; SPY/AAPL bogus flips (505/170) gone. All 12 tickers checked: only META (flip 655, spot 650) and MU (flip 683, spot 739) have a flip today; the other ten are one-signed negative, so no flip.
- Same flip rule applied to the history builder (`scripts/build_options_history.py`) and `data/options_history.csv` rebuilt from the 54-day archive: 432 rows, all non-flip columns identical, 108 flip values changed vs the pushed file — far-away flips (SPX 2600/4600, RUT 1250/1600, MU 1250) now blank or near spot, blank flips 168 → 216. The GEX history panel now plots the same honest series instead of the old tail-noise flips. Future hourly archive runs rebuild with the new rule automatically.

## 2026-12-10 — Options data is live Yahoo again, at most 15 minutes delayed
- The sidebar stamp froze at "Data as of Dec 08, 2026" even as the hourly archive job pushed fresh snapshots: `load_history()` in `iv_history_v2.py` used `@lru_cache` with no TTL, a process-level cache that never re-reads the file, and Streamlit Cloud keeps the app process alive across pushes. Same bug class as `load_archived_chain`'s 24h cache and USMS `load_gex_archive`'s 1h cache, both fixed Dec 3 — this one was missed because it sits one layer deeper (IV percentile, GEX history panels, sidebar stamp). The loader is now `iv_history_v3.py` with `@st.cache_data(ttl=900)`, the same 15-minute TTL the live and archived chains use, so the stamp and history panels move within 15 minutes of each archive push. Renamed (not edited in place) so the Cloud process picks up the fresh module.
- The live Yahoo fetch also got a second transport: Yahoo rate-limits Streamlit Cloud's shared IPs (HTTP 429) most days, and the tab then fell through to the archive snapshot — yesterday's data by the time Louis looked. `_fetch_yahoo` now tries yfinance twice on two transports (plain session, then yfinance through a Chrome-impersonating curl_cffi session — the same two-transport pattern USMS uses for its ZQ history) before CBOE/archive. The raw Yahoo options endpoint 401s without a crumb, so the second transport reuses yfinance with the impersonated session rather than hitting the endpoint directly. Live chains were already cached 15 min (`load_chain_bundle` ttl=900), so a good fetch serves the window and the data is at most 15 minutes delayed from Yahoo's delayed quotes.
- `curl-cffi>=0.7` added to requirements.txt. If it is ever missing, the fetch degrades to the yfinance-only path instead of failing.
- Sidebar stamp now states the delay too: "prices via Yahoo Finance, ~15 min delayed" — "live" overstated Yahoo's free delayed quotes. Same "~15 min delayed" wording as the per-chain caption, so the two agree.

## 2026-12-03 — Archive refreshes hourly during market hours instead of once at 17:00
- Tradier is out as a live GEX source: its free sandbox carries no greeks and no index data, and a production account needs US residency, which Louis does not hold. The fresher archive is the route instead.
- The archive job now runs hourly on weekdays 10:00–17:00 ET (the 17:00 run is still the daily close snapshot; the 10:00–16:00 runs are intraday refreshes), so both apps' GEX reads at most about an hour stale instead of a day. Outside those hours the run exits immediately with no fetch and no push.
- `load_archived_chain` in `app.py` had a 24h cache, which would have pinned each snapshot for a day even as the file refreshed hourly — its TTL is now 900s. (USMS turned out to have the same problem one layer up — see follow-up.)
- Follow-up the same day: the first live check caught USMS still showing the Dec 2 snapshot — its own archive fallback was cached for 1h (`load_gex_archive` ttl=3600 in the USMS repo, now 900s). The chain banner, footer and sidebar also still said "daily archive ... close" — intraday snapshots are not closes, so the wording is now "archive, <date>" and the sidebar reads "options archive (hourly)". The sidebar/history Dec 02 stamp in that first check was the pre-redeploy container; it moves with the new deploy.

## 2026-11-29 — Look-through renders from a daily holdings snapshot when live Yahoo fails
- The look-through section showed 0% holdings coverage whenever Yahoo rate-limited Streamlit Cloud's IPs (HTTP 429): SPY/QQQ came back empty even though they publish holdings, and the 24h cache then pinned the failure for a day. It now falls back to `data/latest_holdings.csv` — top holdings + sector weights for SPY, QQQ and IWM, rebuilt daily by the 17:00 archive job (`scripts/build_latest_holdings.py`, called from `scripts/build_latest_gex_chains.py`, so no cron change) and labelled "as of <date>".
- Failed live fetches are no longer cached: `load_lookthrough` raises instead of returning an empty result, so the next visit retries live. Bond/commodity funds (BND, GLD) publish no Yahoo top-holdings and are deliberately absent from the snapshot — they stay uncovered by design, and the section states the coverage ceiling (60% for the default mix) so 60% reads as correct, not broken.
- Verified locally with AppTest: live path and live-forced-to-fail path both render 60% coverage with BND/GLD listed as uncovered and holdings/sectors populated (from the snapshot when live fails).

## 2026-11-27 — `use_container_width` migrated to `width="stretch"` (deprecated in Streamlit 1.64)
- All 26 `use_container_width=True` call sites in `app.py` (Plotly charts, dataframes, the preset/slot buttons, the holdings data editor) now use `width="stretch"` — the documented replacement. Behaviour is unchanged: charts, tables and the editor were already full-width, and the buttons keep stretching (buttons default to `width="content"`, so the explicit value matters there).
- `requirements.txt` floor raised to `streamlit>=1.47`, the version that introduced the `width` parameter. Verified locally with AppTest: no exceptions, app renders.

## 2026-11-25 — SPX/RUT/NDX join the archive so index GEX has a fallback
- Options Analytics died outright for SPX ("Couldn't load an option chain") whenever the live fetch failed: Yahoo 429s Streamlit Cloud's IPs and CBOE is Cloudflare-blocked, and the archive fallback only covered the 9 equity/ETF tickers — SPX was never in it, so `load_archived_chain("SPX")` returned nothing.
- The archive universe grew from 9 to 12 tickers: SPX, RUT and NDX joined. The archive fetcher maps them to their exchange symbols (^SPX/^RUT/^NDX on Yahoo, _SPX/_RUT/_NDX on CBOE) while stamping rows with the canonical ticker, so the apps' archive lookups match. No app change needed — the fallback path already handles any ticker in the CSV. The 17:00 archive job now fetches all 12 daily; today's snapshot was fetched early so SPX GEX renders from the archive this afternoon.

## 2026-11-23 — GEX charts render from the daily archive when live chains fail
- Yahoo now rate-limits Streamlit Cloud's shared IPs (HTTP 429) most days, so Options Analytics died outright ("Couldn't load an option chain") and the GEX, vol-surface and greeks sections never rendered.
- The daily archive now publishes `data/latest_gex_chains.csv` — the latest snapshot's full chains (all expiries, all 9 archived tickers) — and Options Analytics falls back to it when the live Yahoo/CBOE fetch fails, labelled "daily archive, <date> close — live chain unavailable". Vol smile, term structure, skew, greeks and GEX all render from the archived chain; tickers outside the archive still show the error.
- The archive universe grew from 7 to 9 tickers: QQQ and IWM joined, so the USMS GEX tab's Nasdaq/Russell proxies have archive coverage too. `scripts/build_latest_gex_chains.py` builds the CSV from the latest parquet; the 17:00 archive job rebuilds and pushes it daily. Archive fallback verified locally (AppTest, live fetch forced to fail): SPY/QQQ/IWM GEX metrics match the Nov 23 history rows exactly.

## 2026-11-20 — Option chains switched to Yahoo Finance (CBOE blocked)
- CBOE moved its delayed-quotes API to cdn-api.cboe.com behind Cloudflare bot protection: every server-side fetch (urllib, curl, even a real browser) now gets a 403 "Attention Required" page, so Options Analytics and the Strategy Tester's live-ATM-IV mode stopped loading.
- `option_chains.py` now fetches from Yahoo Finance option chains first (bid/ask, volume, open interest, IV) and fills the delta/gamma columns with Black-Scholes model values (r = 5%, q = 0); CBOE stays as a one-shot fallback. The tab, vol surface, skew, GEX and chain table are unchanged — the footer now names the source actually served.
- The daily archive fetcher (`fetch_chains.py`) switched to the same Yahoo-first order so today's 17:00 snapshot still lands; downstream history builders only consume OI, gamma, IV and spot, so the swap is transparent there.
- Yahoo fetches are now bounded instead of retrying blindly: each attempt has a 60s deadline and every request a 15s timeout, with one retry only when the first attempt failed fast, and the expiry loop gives up after 3 consecutive failures. The first retry design (3 attempts, no timeout) hung the USMS GEX tab for 6+ minutes at midday when Yahoo tarpitted instead of failing fast.

## 2026-11-12 — Chain table crash fixed (alternate-root duplicates)
- The "Chain — (model greeks)" table on Options Analytics crashed with
  "ValueError: Index contains duplicate entries, cannot reshape"
  whenever the selected expiry had duplicate contracts. Cause: CBOE's
  delayed feed returns alternate-root listings alongside the standard
  chain (B1VDA next to NVDA, B1SPY next to SPY, SPXW/SPXO next to SPX)
  that parse to the same (expiry, strike, type); the alternate rows
  carry ~zero OI/volume and stale-looking quotes. `fetch_chain` now
  keeps the most liquid contract per (expiry, strike, type) — volume,
  then OI — so the table, the Greeks-by-strike chart and the vol smile
  all see one contract per strike. GEX is unaffected in practice (the
  dropped rows had ~zero OI).

## 2026-11-12 — GEX chart: denser labelled horizontal gridlines
- The Net GEX by strike chart (Options Analytics) now draws ~12 evenly
  spaced horizontal gridlines, each labelled with its strike, instead of
  Plotly's ~5 auto ticks — bars between labelled strikes were hard to
  place. The step is picked from the visible strike window (round $1/$2/
  $5/$10/$25 steps; SPY renders every $10, 700–820). No data or
  calculation change; the x-axis is untouched. The lines are drawn as
  above-layer shapes, not axis gridlines: Plotly's gridlines render
  behind the opaque bars, so a line only showed in the gaps and read as
  sitting on a bar's edge — the new lines visibly cross each bar at its
  strike.

## 2026-11-11 — Sidebar data as-of stamp
- Sidebar (all three tools) now carries a one-line data stamp: "Data as
  of Nov 10, 2026 · options archive (daily); prices live via Yahoo
  Finance". The date is derived at runtime from the latest row of the
  bundled daily options archive (`data/options_history.csv`), never
  hardcoded, so it moves forward with each daily archive rebuild. The
  stamp names the archive explicitly: Yahoo prices are fetched live per
  tool, so the app does not claim a price date it did not measure.
  Asset Mix and Strategy Tester previously showed no data date at all
  (Options Analytics already stamps its own panels); the stamp is hidden
  silently if the archive is missing or unreadable.

## 2026-11-11 — Strategy Tester: price backtests on actual implied vol
- Strategy Tester — new "Historical ATM IV (archive)" volatility source:
  options are priced on the actual 30-day constant-maturity ATM IV from
  the daily options-chain archive (`data/atm_iv_30d.csv`, built by
  `scripts/build_atm_iv_30d.py`), instead of trailing 63d realised vol or
  a fixed IV number. The series is a VIX-style total-variance
  interpolation between the two expiries bracketing 30 DTE (an expiry
  landing exactly on 30 DTE is used directly); the bracket exists on all
  214 ticker-days in the archive, so the series never falls back to the
  nearest expiry in practice. The nearest-expiry IV in
  `data/options_history.csv` was not reused: it jumps at each front-expiry
  roll, while the 30-day constant-maturity series stays smooth and
  comparable across dates — the right vol for pricing a 30-DTE trade on
  every roll.
- Coverage limits are handled honestly, not papered over: the series
  starts 2026-09-28 for AAPL/AMD/GOOG/META/MU/NVDA but SPY only joined
  the archive on 2026-10-10, and 2026-10-19 is a permanent archive gap.
  Entry dates with no archive IV fall back to trailing 63d realised vol
  and the trade log marks those rows "realized (fallback)", so a backtest
  never prices on invented IV. SPY 30-day IV over the covered window runs
  12.1%–22.4% (mean 14.8%), inside the plausible 10–35% band.
- Default is unchanged (Trailing 63d realized) and the cost model is
  untouched ($0.65/contract/side + $0.01/share/side, open and close).
  The side-by-side comparison uses the same vol source as the selected
  strategy. Engine renamed `strategy_v2.py` → `strategy_v3.py` (old file
  deleted): the backtest signature gained the new `iv_series` parameter,
  and Streamlit Cloud has served stale modules beside fresh app.py
  before — the rename forces a fresh import.

## 2026-10-30 — 5% rebalance bands, Strategy Tester costs, put/call columns
- Asset Mix — new "5% bands" rebalance mode: holdings reset to target
  weights at the next open after any holding drifts more than 5 percentage
  points from target (calendar Monthly/Quarterly/Annual/None unchanged;
  the rebalancing check, weight-drift table, share links and stress replay
  all accept the new mode).
- Strategy Tester — commissions and slippage: sidebar inputs ($0.65 /
  contract / side commission, $0.01 / share / side slippage by default,
  charged on open and close; stock legs carry no commission). Each trade
  now shows Costs and P&L (net), the metrics add Total P&L (net) and
  Return on capital (net), and the equity curve adds a net-of-costs line.
  The side-by-side comparison stays gross of costs, stated in its caption.
- Data — options_history.csv gains put_oi / call_oi / pc_oi columns
  (total put/call open interest and their ratio per ticker per day, from
  the archive builder), feeding the USMS put/call panel; the builder
  script is now part of the push file list so it ships with the repo.

## 2026-10-25 — Changelog as its own page
- Changelog moved out of the sidebar expander into its own page
  (`pages/changelog.py`, USMS pattern), linked from the bottom of the
  sidebar, with a back link to the dashboard. Auto sidebar navigation
  is hidden so the link is the only route to it.

## 2026-10-22 — Compare mixes, look-through, stress replay, live-IV mode, share links
- Asset Mix: save the current mix to slots A/B/C and compare them in a new
  "Compare saved mixes" section — overlaid growth curves on the same
  lookback/capital/rebalance/benchmark, with a metrics table (total
  return, CAGR, volatility, Sharpe, max drawdown, best/worst year) and
  the best value in each row highlighted.
- Asset Mix: look-through exposure (new module `lookthrough.py`) — each
  fund's disclosed top holdings aggregated through the portfolio weights
  into a top-underlyings table and sector breakdown, with an explicit
  coverage line (share of portfolio weight with holdings data; any
  tickers without data are named, and the beyond-top-10 remainder is
  reported as unattributed rather than guessed).
- Asset Mix: rebalance counterfactual — when a rebalance schedule is
  selected, a callout reports the same mix never rebalanced (CAGR and
  total return deltas), computed on the existing backtest path.
- Asset Mix: stress replay (new module `stress.py`) — the current mix
  through three fixed windows (COVID crash Feb–Mar 2020 with days to
  recover the pre-crash peak, the 2022 bear market, the 2018 Q4 selloff)
  on full price history. A holding whose history starts after a window
  opens is excluded from that episode and named in a footnote; weights
  renormalize over the rest, never silently.
- Asset Mix: share links — the mix (tickers, weights, capital, lookback,
  rebalance, benchmark) is encoded in the page URL query parameters and
  shown as a copyable share link; opening a shared link prefills the
  builder. New download: metrics + weights as CSV.
- Strategy Tester: third volatility source, "Live ATM IV (CBOE chain)" —
  today's front-expiry ATM IV from the live delayed chain, applied as the
  fixed vol for the whole run and labelled as such (it is today's IV,
  not a historical IV series). If the chain can't be fetched, the tester
  falls back to trailing 63d realized vol with a warning.
- Options Analytics: the IV percentile now ranks today's LIVE ATM IV
  against the archived daily series, and the panel labels the series
  honestly — accrual start date, number of sessions, archive coverage
  (the six archived names). The term-structure chart marks the expiry
  bracketing the next earnings date (Yahoo Finance calendar, labelled
  as possibly an estimate) where one is known.

## 2026-10-18 — Strategy Tester: blank CAGR now reads "n/a" + footnote
- In the side-by-side comparison table, a strategy whose cumulative losses
  exceed its first-trade capital (equity curve crosses zero) made the CAGR
  cell blank. It now reads "n/a", with a caption explaining that CAGR is
  undefined in that case.

## 2026-10-10 — History panels, rolling metrics, Monte Carlo, presets, glossary
- New daily options-history builder (`scripts/build_options_history.py`):
  reads the options-chain archive and writes `data/options_history.csv`
  (date, ticker, net GEX, γflip, call/put walls, ATM IV, spot).
- Options Analytics: IV percentile panel — current ATM IV ranked against its
  own trailing history, with a history line chart (hides silently when the
  ticker has fewer than 5 history points).
- Options Analytics: GEX history chart — trailing net GEX and γflip from the
  daily archive.
- Asset Mix: rolling 1-year Sharpe, volatility and max drawdown charts
  (portfolio + faint benchmark).
- Asset Mix: Monte Carlo fan chart — 2,000 simulated 1-year paths from the
  portfolio's own monthly returns, with 10th/50th/90th percentile bands
  (buy-and-hold assumed within paths; rebalance not modeled).
- Strategy Tester: side-by-side comparison table running all 7 strategies on
  the same inputs (total return, CAGR, Sharpe, max DD, win rate, # trades).
- Asset Mix sidebar: one-click presets (60/40, All Equity, Conservative,
  Golden Butterfly, Permanent Portfolio) plus JSON download/upload for
  custom mixes.
- "What am I looking at?" glossary expanders in all three tools.
- CSV downloads: growth series, strategy comparison table, trade log.

## 2026-10-08 — GEX chart: legend fix + stat row
- The GEX chart legend moved to the top-right inside the plot (with a dark
  backing) — it no longer overlaps the chart title or the x-axis label.
- New stat row under the Gamma Exposure title, matching the US Market
  Sentiment app: Net GEX ($M/pt), Put wall (support), Call wall
  (resistance), γflip.
- Thin grey gridlines on the GEX chart for easier reading.
- Disclaimer under each tool's title: "For educational and experimental
  purposes only. Not investment advice." (red).

## 2026-10-05 — Options Analytics: index options
- Index tickers now work: SPX, RUT, NDX and VIX map to CBOE's
  underscore-prefixed symbols (`_SPX` …). Index options are European-style
  (cash-settled), so the Black-Scholes greeks are exact; q=0 as Yahoo
  publishes no index dividend yield. VIX options are on futures — greeks
  approximate.

## 2026-10-05 — GEX chart: expiry color-coding
- The GEX chart now stacks each strike's bar by expiry (one color per
  expiry, positive gamma right / negative left, horizontal) — the bar total
  is still the net per strike. Spot, walls and γflip overlaid as before.

## 2026-10-05 — Options Analytics: auto risk-free rate
- The manual risk-free rate input is gone — the tab now uses the live 3M
  T-bill yield (^IRX via Yahoo, 24h cache, 4% fallback), shown in the
  footer (e.g. "r=4.0% (3M T-bill)").

## 2026-10-05 — Gamma exposure (GEX)
- New GEX section in Options Analytics: net gamma exposure by strike
  ($M/pt) over the nearest 3 expiries, with call/put walls and the
  zero-gamma level — same formula and dealer-positioning convention as the
  US Market Sentiment app (`GEX = (call OI × call γ − put OI × put γ) × 100
  × spot`, CBOE listed gamma). Cross-validated bit-identical vs USMS on
  SPY (net +$754M, walls 776/770, 0γ 772).
- The zero-gamma line is labeled "γflip" (chart + read line).

## 2026-10-05 — Options Analytics: any-ticker input
- The Ticker control is now a free-text input — any US stock or ETF with
  listed options works (verified live: TSLA, QQQ, SPY). Cash index options
  (SPX, RUT, NDX, VIX) are blocked by CBOE on the free delayed endpoint;
  SPY/QQQ serve as the liquid index proxies.

## 2026-10-05 — Options Analytics tab
- New third tool: greeks (delta, gamma, theta, vanna, charm) and the
  volatility surface — smile (IV vs strike per expiry), 25Δ risk reversal
  and butterfly skew across expiries, ATM-IV term structure — on the live
  CBOE delayed option chain (~15 min, no key). New modules `greeks.py`
  (Black-Scholes, verified against finite differences), `chains.py` (chain
  fetch), `volsurface.py` (smile/skew/term structure).
- Dividend yield now uses Yahoo's `trailingAnnualDividendYield` (a true
  ratio). The old `dividendYield` field is in percent units and overstated
  q ~100× (showed q=43.00% for NVDA).

## 2026-09-28 — Strategy Tester tab
- Backtest 7 stock/option strategies (Buy & Hold, Covered Call,
  Cash-Secured Put, Bull Call Spread, Bear Put Spread, Long Straddle, Iron
  Condor) on historical prices with Black-Scholes pricing (European, no
  early exercise, no bid/ask). Strikes set by delta target at entry,
  positions held to expiry and rolled immediately.

## 2026-09-28 — App launch: Asset Mix Dashboard
- Hypothetical portfolio builder: editable ticker/weight table, allocation
  donut, growth of capital vs SPY or 60/40 benchmark, CAGR, volatility,
  Sharpe, max drawdown, best/worst year, drawdown chart, holding
  correlations, weight drift vs target.
- Fixed the weight-drift column rendering 100× too large.
