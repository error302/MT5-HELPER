# Visual setup preview

The owner selected **visual setup markers first** on 2 November 2026.
This optional display does not submit pending orders, change stops, approve
risk, predict a guaranteed move or change the running EMA demo strategy.

## What is displayed

The `XauSetupPreview` indicator works on the XAUUSD chart across timeframes and
uses closed M15 and H1 data. It applies green up candles and red down candles
by default. Its panel shows the demo bot status, H1 trend, recent M15 move,
bid and spread, plus the recent M15 range while waiting.
When there is a valid visual watch:

- Blue dashed line: conditional BUY STOP or SELL STOP watch entry.
- Red dashed line: hypothetical protective stop.
- Green dashed line: hypothetical 2R target.
- Red and green shaded boxes show the trigger-to-stop and trigger-to-target
  distances. The dotted path illustrates the conditional move to the target.
  Box width and path position on the time axis are illustrative.
- The panel shows exact prices, expiry in UTC, and an estimate of the risk at
  the broker's minimum lot, including the demo cost reserve. It reports when
  that lot exceeds the per-trade cap.
- Every line is labelled WATCH or PREVIEW; actual MT5 broker trade levels
  remain a separate display.

WAIT/BLOCKED states explain why prices are not drawn. For a single open XAUUSD
demo position, the panel shows the actual fill price, volume, SL and TP alongside
MT5's native trade lines. It suppresses previews for pending exposure,
missing/stale inputs, scheduled news, session buffers and obstructed targets.

## Explicit experimental rule

Profile `trend-breakout-watch-r1` is an unvalidated visual hypothesis:

1. Use the completed-H1 EMA trend classification. If H1 is neutral, an early
   scenario can use M15 direction when price closes above a rising M15 EMA20
   or below a falling M15 EMA20, comparing with three closed bars earlier.
2. In a bullish trend, watch the last five completed M15 highs plus 0.1 ATR.
   In a bearish trend, watch their lowest low minus 0.1 ATR.
3. Align prices to the broker tick size. Entry must remain beyond the current
   ask/bid and broker distance. A crossed level is not chased.
4. The hypothetical stop sits beyond the opposite five-candle extreme by
   0.2 ATR. Reject distances outside 0.8–3 ATR. Target is 2R. A nearby
   H1/prior-day obstacle downgrades the watch to a scenario and is named
   on the panel. Neutral-H1 ideas are scenarios as well.
5. Expire at the next M15 close. New observations may create a fresh watch.
6. Cancel the watch immediately if price trades through the hypothetical
   protective stop before the trigger is reached. The five-candle premise is
   already void at that point, and the drawn stop, 2R target and risk box no
   longer describe the structure. The collector cancels at its next sample and
   the indicator also checks the live tick every two seconds, so a breached
   watch is not left on the chart as if it were still valid.

This is **not** the current `ema-pullback-r1` bot's market-entry algorithm,
and is never fed into its executor. The watch's lot estimate applies only to
the hypothetical levels and does not pass the executor's account risk checks.
No numerical confidence or profitability is claimed.

## Liquidity cues and paper comparison

The separate `ict-sweep-r0` scanner adds prior-day and completed Asian-range
levels, then checks closed M5 candles for a sweep and reversal. It uses New York
local time with daylight saving for its reference windows. Asia is 19:00–00:00,
London is tagged at 02:00–05:00, and New York at 07:00–10:00. The last
covered prior trading day needs at least 80 M15 bars. The Asian range needs
all 20 contiguous M15 bars.

A sweep crosses a marked high or low and closes back inside. The next six
M5 candles can confirm a shift through a swing already known before the sweep,
with a directional candle body of at least one prior M5 ATR. The third candle
of the resulting three-candle gap must close before a fair value gap is known.
The plan uses a stop one tick beyond the sweep, a target just before the
nearest opposing reference level, and at least 1.5R estimated reward after
the cost reserve. These are fixed research rules. Session tags allow later
comparisons and do not alter EMA trade eligibility.

The chart labels the sweep and structure shift and marks a pending gap
midpoint and zone when the inputs permit it. Scheduled-news and data gates
withhold entry boxes while the panel can still report observed cues.
The order executor does not read any of these signals.

`var/preview/ict_shadow.sqlite3` records the confirmation and gap-midpoint
variants separately. It records observed spread and the current preview gate
with each setup. The confirmation variant enters at the first complete M5
bar after observation. A gap entry has 30 minutes from that bar to fill.
Paper positions use a four-hour exit limit. OHLC replay uses the observed
spread and the demo cost reserve, counts an ambiguous stop first, and records
missing data separately. These estimates use a fixed spread per setup and
no tick sequencing. The journal is for comparison with the EMA baseline,
and its results are separate from actual demo fills.

## Runtime and safety

- `chart_monitor/preview.py`: pure, tested watch calculation and packet format.
- `scripts/preview_worker.py`: demo-scoped market-data reads only.
- `scripts/run_setup_overlay.py`: refreshes roughly every 15 seconds through
  a bounded native subprocess; follows the demo session schedule. It stops at
  a finite deadline, or continues with an explicitly ongoing demo session.
- `overlays/XauSetupPreview.mq5`: indicator with no trading, network or file
  writing calls. Reads only its local shared CSV and draws its own objects.
- Current public observer status: `var/preview/latest.json`.
- Packet: MT5 Common/Files/XauSetupPreview/preview.csv. It is tied to the
  configured demo login/server/symbol; the indicator refuses other accounts.
- Indicator timer checks freshness every two seconds. Old, expired, future,
  malformed or crossed watches are cleared. Packet maximum age is 35 seconds.
- Removing the indicator removes only its own prefixed chart objects.

The observer and demo runner are local processes and do not make model API
calls. They can continue through chat rate limits while the PC/MT5/network
remain available. Sleep, disconnection, source changes or risk/data gates can
still pause the relevant process or block entries. No external alert delivery
or automatic chat monitoring is promised.

## Verification and limits

Full Python suite: **256 passed in 10.49s**. The new cases cover BUY/SELL
geometry, crossed triggers, expiry, stale tick/H1 data, future bars, required
calendar/news gates, existing positions and the read-only boundary.
MetaEditor compile: **0 errors, 0 warnings**.

The attached live WAIT panel, both native BUY/SELL entry/SL/TP layouts with
exact price labels, and expired-level removal were visually verified. The
price-line checks used clearly labelled synthetic display fixtures; they are
not evidence of a real trade or financial performance. The synthetic packet
was removed and the live observer restored. Evidence:
`var/reports/setup_preview_acceptance_20261102.json`.

`scripts/check_overlay_display.py` is an explicitly labelled synthetic UI
fixture helper, not a trading tool. Pause the observer before testing and
restore live data afterward. Never interpret its fixture prices as setups.
