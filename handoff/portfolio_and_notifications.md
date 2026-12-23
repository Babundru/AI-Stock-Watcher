# Portfolio, Exit-Signal Watches & Notifications

Three tightly-coupled pieces: what you own, what to do about it after an
alert fires, and how you're actually told.

## Portfolio (`portfolio_manager.py`, `data/portfolio.json`)

Flat dict, `{TICKER: {"buy_price": float, "shares": float, "buy_date":
"YYYY-MM-DD"}}`. `shares`/`buy_date` were added later for the value/profit
graph (see below) - `_load_portfolio()` defaults them on old entries so
nothing has to guard for a missing key. `buy_date` defaults to today if
not supplied, so a history can still be reconstructed forward even for a
holding added without one.

Used for two things in `main.py`: tagging alerts with an `OWNED` badge,
and passing `portfolio_tickers` into every analysis call so the
prompt/keyword-matcher can treat portfolio-affecting news as
higher-priority context.

## Exit-signal watches (`watch_manager.py`, `data/watches.json`)

**The idea**: an alert tells you something might move a stock, but not
when to get back out. A watch answers that. Opened automatically in
`main.py: _process_article` for any alert with a clear direction and a
resolvable ticker (skipped silently if `price_lookup.fetch_prices` can't
price it):

- **POSITIVE -> `direction: "LONG"`** - buy now, the app later says sell.
- **NEGATIVE -> `direction: "SHORT"`** - open a short CFD now, the app
  later says buy it back.

Records written before shorting existed have no `direction`; `_load()`
defaults them to `LONG`, so old `data/watches.json` files keep working.

The rules live in `strategy.py` (pure functions); `watch_manager.py`
stores each position's state between checks. Strategy `v2` (Sep 2026)
replaced rules that closed winners at a fixed +5/10% but gave losers no
floor, or postponed their time exit until they recovered - so the closed
record hovered near zero while losers piled up in the open book. Every
watch and paper trade records `strategy` so the two can be compared.
Strategy `v3` (Sep 2026) changed only the entry: v2 skipped a stock that
had already moved half the AI's (deliberately low) expected move, measured
its reward/risk on the move *left*, and ran a second AI call that leaned
towards passing - between them, almost nothing that had started moving the
news's way was ever traded. Strategy `v4` (Sep 2026) changed only
`reward_risk`: v3 wanted the expected move to reach `MIN_REWARD_RISK` x the
stop - 1.8 daily ranges - so a HIGH story rated at 5% traded only on stocks
calmer than 2.8% a day (most mega-caps, little else), and the app went days
without a trade. It is now `MIN_MOVE_ATR_MULT` (1.2) daily ranges, the
"clearly more than an ordinary day" the rule was always described as.
Strategy `v7` (Sep 2026) came from a v6 short on QURE that lost 55%: it
opened at 07:34 ET on a pre-market print right after a 60% crash, the stock
rallied through its 8% stop within minutes, and the stop - gated to the
regular session like every exit - could first fire at 09:35. Positions now
open only in the regular session too, and a move past
`EXHAUSTED_MAX_ATR_MULT` (then 6) daily ranges is `exhausted` whatever the
AI's expected move (which had just repeated the headline's "65%").
Strategy `v9` (from the Oct 2026 strategy review) changed entries
and exits together - each part has its own setting, so it can be switched
off and judged on its own: a headline that reports the move is refused
(`reported`), `EXHAUSTED_MAX_ATR_MULT` 6 -> 4, CRITICAL sizes a position
down, takeover targets are held as merger arbitrage, entries wait 20
minutes into the session (and out-of-hours news waits for the open instead
of being dropped), the stop is wider on news day, half the position is sold
at the target, INTRADAY stories and illiquid or out-of-scope listings are
skipped, and confidence no longer sizes trades.
Strategy `v10` (Nov 2026, from v9's first 14 trades: -2.6% average, 21%
won) changed two things: out-of-hours news of a type in
`QUEUED_SKIP_EVENT_TYPES` (default `EARNINGS`) is no longer bought at the
next open - rule `queued`, followed as a skipped trade - and the break-even
stop counts every cost (below). The same release fixed European positions
never being priced (see Exit).
Strategy `v11` (Dec 2026) changed the news flow, not the rules (see
`data_sources.md`).
Strategy `v12` (Dec 2026, from the ledger, and to run a ~$214 account)
changed: `MERGER_ARB` off, a `volatility` band for longs, INTRADAY longs
inside it held over DAYS, HIGH shorts traded but not under
`SHORT_MIN_PRICE_USD`, a `wrong_company` check, positions raised to the
smallest size the fees allow, no half sold at the target on small positions,
an account start date and home currency, and the late retry for delayed
exchanges. It fixed stops booked at a level that never traded (see Exit), so
v9-v11 stop-outs are flattered next to v12's.

**Deploying v12** - the VM's `data/settings.json` overrides the defaults and
nothing migrates it. Set, in Settings or by hand:
`SHORT_MIN_IMPACT` `HIGH` (it still says CRITICAL), `PAPER_BUDGET` 214 (still
1000), `PAPER_HOME_CURRENCY` `EUR`, `PAPER_ACCOUNT_SINCE` the deploy date -
with a time ("2026-12-23T18:00", Romanian) if trades were opened earlier that
day - and take the dead model (`anthropic/claude-haiku-5.5`, 404 on Routera)
out of `CLOUD_AI_MODEL`. If `MERGER_ARB` is in the file as true, remove it.
Positions still open keep their exits and stay out of the new account.

**Entry** (`main.py:_decide_trade`, cheapest checks first):
- Only exchanges `markets.py` models (US + the European venues), narrowed by
  `ALLOWED_MARKETS`; anything else (Sydney, Seoul, Tokyo...) only with
  `TRADE_OTHER_EXCHANGES`. Not followed as a skipped trade.
- Short gates: `ALLOW_SHORTS` / `NOTIFY_SHORTS` (both off = negative news
  on an unowned stock is skipped outright) and `SHORT_MIN_IMPACT`
  (default HIGH since v12). A short refused for its impact goes through the
  price checks (and waits for its entry time) all the same and is followed as
  a skipped trade: rule `short_impact` if nothing else but sizing stood in
  its way, otherwise the rule that did. `ALLOW_SHORTS` off with `NOTIFY_SHORTS` on sends the
  setup marked "not tracked" and opens no watch.
- The stock's own exchange must be in its regular session
  (`strategy.market_open`). An exchange `markets.py` doesn't model (Sydney,
  Seoul, Tokyo, Toronto...) has its hours looked up once from Yahoo's chart
  metadata (`price_lookup.learn_market` -> `markets.learn`, saved to
  `data/exchange_sessions.json`, loaded at startup); if that fails nothing
  opens. `.T` and `.V` are exchanges, not share classes
  (`markets.OTHER_EXCHANGE_LETTERS`).
- One position per ticker; at most `MAX_OPEN_POSITIONS` (20) open.
- **Entry time** (`strategy.entry_ready_at`, v9): no earlier than
  `ENTRY_DELAY_AFTER_OPEN_MIN` (20) into the session. A signal that comes
  earlier - or while its market is shut (`ENTRY_WAIT_FOR_SESSION`) - waits
  in `main._pending_entries` (max 20, one per ticker, in memory only) and is
  put through `_decide_trade` again from the top at that time, on the price
  of that moment (`_run_pending_entries`, once per scan). The alert says it
  is waiting; the BUY/SHORT notification follows when it opens. Only for the
  first session after the story (with 30 minutes' grace before a close);
  older news out of hours is passed over as before. News published while
  the market was shut whose `event_type` is in `QUEUED_SKIP_EVENT_TYPES`
  (`EARNINGS`) is refused at that point (`queued`): the opening gap has
  already priced it, and all three v9 trades bought that way (CHYM, OPK,
  CXW) were stopped out at about -7%.
- `price_lookup.fetch_context(ticker, published, benchmark=SPY)` (two
  small single-ticker requests each for the stock and for SPY), then
  `strategy.plan_trade`. "Moved" is the story's own move
  (`strategy.news_move`): from the price at publication for news published
  during the regular session, from the previous close for news published
  while the market was shut (the gap is the reaction), minus SPY's move
  over the same window. In multiples of the 14-day ATR (the "daily range",
  2% when unknown), first match wins:
  - `capped` - the screen said `value_is_capped` (a cash takeover's target)
    on a short, or with `MERGER_ARB` off (the default since v12: these
    positions tied up all the cash for weeks). With it on a long is
    **merger arbitrage** (`strategy._merger_arb`, `mode: merger_arb`): held
    over WEEKS for a raised or rival bid, fixed `MERGER_ARB_STOP_PCT` (5%)
    stop, `MERGER_ARB_TARGET_PCT` (5%) target, no `exhausted`/`reward_risk`
    check - only `against` (the market doubting the deal). A broken deal is
    negative news and closes it (`news_reversal`).
  - `reported` - the headline itself reports a move of at least
    `REPORTED_MOVE_MAX_PCT` (5%) - the model's `reported_move_pct` or
    `strategy.headline_move_pct`'s regex, whichever is larger. Not for
    `event_type` M&A.
  - `intraday` - the model's horizon is INTRADAY (`SKIP_INTRADAY`), except a
    long whose ATR is known and inside the `volatility` band: with
    `INTRADAY_IN_BAND_AS_DAYS` that one is traded over DAYS (the plan's
    `horizon`, which the watch, its time exit and the ledger all take).
  - `against` - moved more than `AGAINST_NEWS_ATR_MULT` (0.5) daily ranges
    against the news: the market reads it differently.
  - `exhausted` - moved with it past both `EXHAUSTED_ATR_MULT` (3) daily
    ranges and the whole expected move: the move is spent. (Both, so a big
    story on a calm stock isn't cut off after 3% - a plain 3x ATR limit was
    stricter than v2 there.) Or past `EXHAUSTED_MAX_ATR_MULT` (4 since v9)
    daily ranges alone - the expected move can simply echo a headline's move.
  - `unconfirmed` - a story from an opinion source (X, Reddit - see
    `data_sources.md`) that hasn't moved the price at least
    `CONFIRM_ATR_MULT` (0.5) daily ranges its way, or can't be priced.
  - `reward_risk` - the story's expected move is below `MIN_MOVE_ATR_MULT`
    (1.2) daily ranges: no more than an ordinary day. Without an ATR, below
    `MIN_REWARD_RISK` (1.2) x the stop (then the 8% maximum).

  Short of `exhausted`, a move with the news is the market agreeing and
  doesn't count against the trade. Stop = `STOP_ATR_MULT` (1.5) x ATR
  clamped to [`STOP_MIN_PCT`, `STOP_LOSS_PCT`]; target = expected move
  minus what has already happened, but at least `MIN_REWARD_RISK` x the
  stop, clamped to 1.5-20%. On news day the stop starts
  `FIRST_DAY_STOP_MULT` (1.5) x wider (`stop_pct`, what the position is
  sized on) and settles to the usual distance (`settled_stop_pct`) after
  the first session (`first_day_until`, `strategy.stop_distance`). A
  refused signal is followed as a skipped trade (below).
- Entry pricing (`fetch_prices`, with SPY in the same call), then
  `illiquid` (`main._universe_problem`): market cap under
  `MIN_MARKET_CAP_USD` ($150M) or average daily turnover under
  `MIN_DAILY_TURNOVER_USD` ($1M), from the quote and the context's
  `avg_turnover` at rough FX rates (`costs.approx_usd` - London turnover is
  in pence, its market cap in pounds). Followed as a skipped trade.
- **A delayed exchange's price from before the story** (London, ~15 min):
  `fills.entry_problem` allows for the delay in the price's age, but a price
  printed before publication can't show the news has traded. Since v12 the
  signal then waits in `_pending_entries` until publication + the delay + 3
  min (`fills.retry_entry_at`) and is judged once more on the data of that
  moment; still no trade since, or the market shut by then, is `stale`.
- After those, so that their skipped-trade results keep their meaning (v12):
  - `wrong_company` - Yahoo's name for the ticker is clearly another company
    than the analysis's `target_company` (`company_match.py`; ONC, BeOne
    Medicines, for a story on OncoC4). Uses the names, former name,
    description and web address from the entry's own quote request. Measured
    on the ledger's 513 ticker/company pairs: 7 refused, all of them really
    another company. Missing names pass, and without a description from Yahoo
    it only logs a warning (what ties Raytheon to RTX is in there).
  - `short_price` - a short under `SHORT_MIN_PRICE_USD` ($5, rough dollars).
  - `volatility` - a long whose ATR is outside `ENTRY_MIN_ATR_PCT` (2.5%) to
    `ENTRY_MAX_ATR_PCT` (6%). Not for merger arbitrage or an unknown ATR.
- An alert whose direction contradicts an open position in the same
  ticker closes it first (`news_reversal`).

**Exit** (`strategy.update_exit_bar` from `main.py:_check_watches`, v8):
- **Every 1-minute bar** since the last pass is run through the rules
  (`main._run_bars`), not just the newest price: a stop triggers on a bar's
  low (a short's high) and fills at the stop's level, or at the bar's open
  when it gapped past it; a target order likewise. The stop checked is the
  one in force when the bar opens: until v12 the settled stop only replaced
  the first-day one after the bar was read, and a next-day bar trading
  91.5-92 was booked at the 93.33 stop. Within a bar the stop is
  checked before the bar's best price may ratchet it, and a stop raised by
  the high is then checked against the close. Only finished bars from the
  stock's own regular session, after the position's opening minute;
  `last_bar_ts` on the record marks where it got to. The exit is filled
  half the spread beyond the trigger level (`fills.exit_fill(at_level=True)`),
  not at the bid/ask of the moment the pass runs.
- **Delayed feeds.** Yahoo's London, Paris and Swiss minutes arrive ~15
  minutes late. A position that has never read a bar starts at its opening
  minute (or the last two passes, for an old one), and that start is saved
  as `last_bar_ts` straight away. Until Nov 2026 it was not, so each pass
  recomputed "the last 10 minutes", every delayed bar fell before it, and
  CCC.L, MCG.L and BSLN.SW were never priced until `no_price` closed them.
  Their entries still use a price ~15 minutes old - the same delay.
- **No exit on a stale price.** Exits only read bars; the stale last close
  `fetch_prices` falls back to is never acted on.
- **Stop** always on, stored as `stop_gain` (the stop's level as a gain on
  the position) and mirrored to `stop_loss_price` for the UI. It only
  ratchets up: it trails the best price by the initial distance, jumps to
  break-even once `BREAKEVEN_AT` (50%) of the target is gained (v10: the
  level where closing nets zero, `strategy.breakeven_gain` - `PAPER_COST_PCT`,
  the fixed fees on the position's size, FX and the exit's half spread - and
  only once the price has been above it; before, `PAPER_COST_PCT` alone left
  "break-even" exits at -1.3% to -2.3% net on ~$120 positions), and - for
  a watch opened with `LET_WINNERS_RUN` (`let_run`) - tightens to
  `TRAIL_AFTER_TARGET_MULT` (0.5) x the distance once the target is hit
  (`trailing: true`, one "TARGET REACHED" notification). Fires as
  `stop_loss` below break-even, `trailing_stop` at or above it.
- **Target** closes the watch only when `let_run` is false. With
  `TAKE_HALF_AT_TARGET` (`take_half`, v9; since v12 only where three orders'
  fees stay within `PAPER_MAX_FEE_PCT` of the position - `strategy.takes_half`,
  $150 with a $1 fee) half is sold there: the target's
  level is recorded as `half_exit_gain` on the position (and the paper
  trade, `note_half_exit`), the notification says to sell half, and the
  close books `strategy.blended_gain` - half at the target less half the
  spread, half at the exit - with a third order's fee (`costs.py`). The
  IBKR mirror (`broker.py`) does not place the half order.
- **Time exit**: `expires_at` = 15:45 ET on the Nth trading day after the
  opening session (INTRADAY 0, DAYS 3, WEEKS 15; a position opened after
  12:00 ET or at a weekend counts from the next session). Time exits,
  like `max_age`, only fire while the stock's session is open, at its last
  price from today's session (`last_price` / `last_price_at` on the
  record); with none yet today they wait. Nothing is ever postponed.
- **No price at all** for `NO_PRICE_CLOSE_SESSIONS` (2) of its exchange's
  sessions (delisted after a takeover, suspended, dropped by Yahoo) closes
  the position at its last known price, reason `no_price`, flagged
  `exit_price_stale` (`main._time_exit`). Positions from before v8 start
  that clock from their newest paper mark.
- Watches from before v2 are upgraded on load (`_upgrade`): an open one
  gets its original stop or the maximum stop, and keeps closing at its
  target.
- **Only one open watch per ticker at a time, in either direction**
  (`has_open_watch` guards `add_watch`) - prevents stacking duplicate exit
  notifications if the same stock gets re-alerted while already being
  watched. Opposite-direction news closes the open one (`news_reversal`)
  before a new one can be considered.
- **Checked every `WATCH_CHECK_INTERVAL`** (5 min, coarser than the news
  scan on purpose - price doesn't need per-minute polling, and it's one
  batched `price_lookup.fetch_bars` call per check) by `main.py:
  _check_watches`, called from inside `_run_loop`. Ratcheted stops are
  saved once per pass.
- **Close reasons**, all sent through `notifier.notify_sell(...)` (a short's
  are muted when `NOTIFY_SHORTS` is off): `stop_loss`, `trailing_stop`,
  `target_hit` (only for watches without `let_run`), `news_reversal`,
  `horizon_expired`, `no_price`, and `max_age` - open longer than
  `MAX_OPEN_DAYS` (30), a safety net a working time exit never reaches. `max_postponed` only
  appears on records from before v2.

  A closed watch stays in `data/watches.json` (status `CLOSED`) for the
  dashboard's history; only the oldest *closed* ones get trimmed once
  total storage exceeds `MAX_STORED_WATCHES=200`. `_trim()` never drops an
  **open** watch.

- **Why the open set is bounded (Sep 2026 VM incident)**: it once could
  only grow - `_trim()` skips open watches, and a postponed loser was
  re-postponed forever. Every open watch is priced on every check, so the
  price call's cost grew with uptime, and on the 1GB VM that is the most
  likely cause of the whole machine freezing (see `incidents.md`). Now
  every position has a stop and a time exit, postponing is gone, and
  `MAX_OPEN_POSITIONS` (20, max 50 via the dashboard) caps the set -
  measured peak ~140MB RSS for a 20-position check plus the price-context
  fetches. If you raise the cap, watch the per-cycle `Memory in use` log
  line afterwards.

Dashboard surface: `GET /api/watches` (`server.py`) backs the "Watching"
card on the Alerts tab (open watches only) - see `ui.md`.

## Paper account (`paper_account.py`, `data/paper_marks.json`)

The ledger records trades in percentages; `paper_account.replay` turns them
into money by running them through an account that starts with
`PAPER_BUDGET` ($1,000). Nothing about the account is stored - it is
replayed from the ledger on every request - which is why old trades are
re-sized under the current rules. The dashboard draws one graph, the
trading account (`PAPER_RISK_PCT`): closed trades as green/red dots, entries
as rings, and the positions still open as filled blue rings (the curve's
`open` points carry `still_open`, `now_pct`, `now_pnl`). A refresh button
on the card re-fetches `/api/paper`. Ranges: 1D, 5D, 1W, 1M, 3M, 1Y, All.
The header's **Free funds** figure is the account's `cash` - down by a
position's size when it opens, back up by size + P/L when it closes. Every
curve point carries `cash` too, so the crosshair shows free funds (and
what's in positions, equity - cash) at that moment.
The **S&P 500** button draws SPY (`PAPER_BENCHMARK`) behind the account's
line in blue (`--bench`), both in % from the start of the range, and the
header adds the index's % and how far ahead/behind the account is. Data
from `GET /api/benchmark` -> `price_lookup.fetch_history`: regular-session
bars sized to the span (5m for 1D, 15m to 8 days, 1h to 45 days, daily
beyond), fetched a few days early so the range has a starting price, and
cached in memory (5 min intraday, 1 h daily, 12 entries). One small
single-ticker request per range, only while the button is on; its on/off is
kept in the browser's localStorage.

- **Size** = account x risk % x conviction / stop distance. The stop comes
  from the stock's ATR, so a jumpy stock gets a smaller position and every
  stopped-out trade costs about the same. Conviction is a small nudge:
  CRITICAL x0.85 (x1.15 before v9). Confidence scaled it too (60 -> x0.75 ..
  100 -> x1.25) until the ledger showed it predicting results backwards;
  that scale is flat now, waiting for sizing by event type (C9). Capped at
  `PAPER_MAX_POSITION_PCT` (25%, "Maximum per position %" in Settings) of
  the account and at the free cash;
  under `PAPER_MIN_POSITION` ($20) the trade is refused.
- **Small accounts** (v12): when that size is under the smallest one whose
  fixed fees (2 x `PAPER_FEE_PER_ORDER`) stay within `PAPER_MAX_FEE_PCT` (2%)
  - $100 with a $1 fee - the position is raised to it, past
  `PAPER_MAX_POSITION_PCT` if need be, provided the cash covers it and its
  loss at the stop is at most `PAPER_MAX_RISK_PCT` (6%) of the account. A $214
  account therefore holds two $100 positions, and risks up to 6% on each,
  not 1%. Under $200 it can't take the widest (12% first-day) stops, under
  $100 nothing at all. Refusals: `cash`, `risk` (the stop), `size` (the
  position or the account too small for the fees).
- **Starting over** (`PAPER_ACCOUNT_SINCE`, v12): only trades opened from that
  date on are in the replay and the sizing; older ones, open or closed, stay
  in the ledger and its statistics, shown without a dollar size. A
  start still to come is refused by the settings page and ignored (all trades
  count, one line in the journal) when edited in by hand.
- **Open positions keep their recorded size** (`position_usd`) in the replay,
  whatever is excluded or changed in the settings meanwhile; cash can go
  negative, and new entries are then refused for cash. Closed trades are
  re-sized under today's rules.
- **Cash**: a position ties its size up until it closes. `main._decide_trade`
  sizes every new trade from the trading account (`PAPER_RISK_PCT`) and, if
  it can't take it, refuses it and follows it as a skipped trade
  (rule `cash`, `risk` or `size`). The other accounts are replays and may skip different ones.
- **Costs** (`costs.round_trip_pct`): `PAPER_COST_PCT` + the fixed fee
  per order on both orders, as a fraction of the size + `PAPER_FX_FEE_PCT`
  each way for a listing priced in another currency than the account's
  (`PAPER_HOME_CURRENCY`, default USD; `markets.currency`): an EUR account
  pays it on US stocks and not on Frankfurt or Paris. Amounts stay in dollars
  either way. Charged at entry, so an open
  position is worth size x (1 + move - costs - half its spread). The replay
  costs closed trades the same way from their `gross_pct`, on the size it
  gave them (`nets`), so the account is under today's rules like its sizes;
  the ledger's own `net_pct` / `cost_pct` keep what was charged at close.
- **Marks**: each watch check snapshots the open positions' in-session prices
  (`PaperTrader.record_marks`), so the graphs are marked to market. Thinned
  as they age (every check for a day, hourly for a month, daily after).
- The entry alert quotes the size and the risk; the exit alert the result in
  money. `py paper_report.py` prints each account.
- **Excluding a closed trade** (the × on a closed row, dashboard or
  desktop app; `PaperTrader.exclude_trade`, `DELETE /api/paper/trades/<id>`)
  flags it `excluded` in the ledger, so it drops out of every figure and
  the graph at once - they're all replayed from `PaperTrader.counted()`.
  It stays listed, marked Excluded, with a Restore button (`POST
  /api/paper/trades/<id>/restore`), and the overview reports
  `excluded_count` and `excluded_effect_usd` (equity without them minus
  equity with them). Trades deleted before this, in
  `data/paper_trades_deleted.json`, are folded back in as excluded on load
  and the file renamed `.merged`. Open trades can't be excluded.
- A replay is only as good as the ledger: trades from before sizing existed
  had no cash limit, so a replay can skip some of them for cash.

## Skipped trades (`shadow_trades.py`, `data/shadow_trades.json`)

A signal `strategy.plan_trade` refuses is followed as if it had been
traded: opened at the context price with the plan's stop and target (the
plan is sized even when it refuses), run through exactly the exits a real
watch gets (`main._run_bars` / `main._time_exit` - the bar-checked stop,
the time exit, `max_age` and `no_price`) in the same `_check_watches` pass
and price call, and
closed silently - never notified. `ShadowBook.summary()` splits the
results by `skip_rule`: win rate, expectancy after costs (`costs.py`, the
fixed fee on the size the trade would have had), alpha
vs SPY. That is how to tell whether a rule keeps the app out of losers or
out of winners - read it before moving any of the `*_ATR_MULT` settings.
Shown under Paper trading in the dashboard (`GET /api/paper` ->
`skipped`), in the desktop app's Paper view and in `paper_report.py`.

- Kept out of `paper_trades.json` on purpose: that is what the app did.
- Only price-rule refusals are followed - not position-limit or short
  settings skips, which happen before there's a price - and only signals
  that would have been tracked (not a short with `ALLOW_SHORTS` off).
- Bounded: `MAX_SHADOW_POSITIONS` (20) open, one per ticker, the newest
  1000 closed kept. They ride in the watch check's `fetch_prices` call,
  which stays chunked at 25 tickers, so the peak per chunk is unchanged;
  a full book adds one more round trip. Follows `PAPER_TRADING`.

## Tighter-stop twin (`tight_stop.py`, `data/tight_stop.json`)

Issue #10: stop-loss exits are the biggest drain on the record, and the
`--stops` study (from recorded worst excursions, pessimistic) says a 3%
stop would have done better - but it is pooled across strategy versions
and ignores the first-day stop. So a tighter stop is followed forward on
the live positions themselves. **The live `STOP_LOSS_PCT` is untouched.**

- Each live position gets a twin on its first watch pass (before it has
  read any bar), stored on the watch as `watch['tight_stop']` and saved
  with `watches.json` in the write the pass already makes. Positions
  priced before the twin was switched on get none.
- The twin is the live rules with `STOP_LOSS_PCT` at `TIGHT_STOP_PCT`
  (default 0.03, a user setting; 0 turns it off; the cap is stored per
  twin, so changing it only affects new positions):
  - settled stop = min(live settled stop, cap) - the same as clamping
    `STOP_ATR_MULT` x ATR to the lower cap. A calm stock already inside
    the cap gets an identical twin (`differs: false` in its record).
  - first-day stop = that x the `FIRST_DAY_STOP_MULT` the position
    opened with (its `stop_pct / settled_stop_pct`), until the same
    `first_day_until`; one distance throughout if it opened without one.
  - the trail behind the best price and the tight trail past the target
    follow from the stop as they do live. Target, half at target,
    break-even (`breakeven_gain`), time exit, `max_age`, `no_price` and
    the size the fixed fees are charged on are the live position's.
- Run bar by bar through `strategy.update_exit_bar`, called from
  `main._run_bars` (its `on_bar` hook) on each in-session bar just
  before the live position reads it. A twin stop fills half the entry
  spread beyond its level (`fills.exit_fill`, no quote requested).
- Every stop rule only raises the stop and the twin's distances are
  never wider, so it is out at or before the live position. When the
  live one closes (any reason, in `_close_position`) a twin still open
  goes out at the same price and reason, and one record - live net and
  reason next to the twin's - is appended to `data/tight_stop.json`
  (newest 500 kept): the only extra write, once per closed position.
- Reported in `paper_report.py` (live vs tight: expectancy, win rate,
  stop-outs, over the same positions, excluded trades left out) and in
  the dashboard's Paper view (`GET /api/paper` -> `tight_stop`,
  "Tighter stop" card). Compare once v10 has ~30 closed; follows
  `PAPER_TRADING`. Nothing is notified.

## Live prices (`price_lookup.py`)

Single shared helper, `fetch_prices(tickers) -> {ticker: price|None}`,
used by watch-checking, entry pricing, the paper ledger (`/api/paper`) and
the portfolio summary endpoint. Three stages:

1. **`_intraday_prices`** - `yf.download(period="1d", interval="1m",
   prepost=True)`, newest 1-minute close. Includes extended hours, which
   is the point: `fast_info`/`regularMarketPrice` report the last
   regular-session close and were visibly stale outside 09:30-16:00 ET.
   **Chunked to `MAX_BATCH` (25) tickers per call** - each ticker is ~960
   rows x 6 columns and yfinance builds them all before concatenating, so
   an unchunked call's peak memory scaled with the number of open
   watches.
2. Class-share retry - `BRK.B` is retried as `BRK-B` (same chunking).
3. **`_regular_session_prices`** fallback for whatever is still missing -
   `fast_info['lastPrice']` only, **at most `MAX_FALLBACK` (25) tickers**.
   It used to fall back further to `.info` (a full quote-summary fetch per
   symbol) with no cap; when Yahoo rate-limits a big download it returns
   empty, so every ticker landed here at once and the scan thread stalled
   on hundreds of sequential heavy requests. Don't reintroduce `.info`
   here.

Returns `None` for a ticker it couldn't price - callers must handle that
(watch-checking skips that watch for the cycle; a new watch simply isn't
opened if the entry price can't be resolved). yfinance/pandas are imported
lazily inside these functions (>100MB resident) - keep it that way.

## Portfolio value/profit history (`portfolio_history.py`, server-only)

`compute_history(portfolio) -> {"dates": [...], "value": [...],
"cost_basis": [...], "profit": [...]}`, backing `GET
/api/portfolio/history` and the dashboard's canvas chart. Reconstructs
**daily** value since each holding's `buy_date` using `yfinance`
historical closes (not stored snapshots - the chart is populated
immediately for existing holdings instead of only filling in from
whenever this feature shipped). Forward/back-fills gaps (weekends,
holidays, a `buy_date` that wasn't itself a trading day) so the series has
no NaNs. This is the heaviest endpoint in the app (per-ticker historical
fetch, not a cheap quote) - `GET /api/portfolio/summary` is the cheap one
for frequent polling, `history` is only refetched when the Portfolio tab
loads.

## Notifications (`notifier.py`, ntfy.sh)

All phone notifications go through `_send_ntfy()`, which POSTs to
`https://ntfy.sh/{NTFY_TOPIC}` with a 10s timeout and returns `True`/
`False` for success (added specifically so the dashboard's test button
can report whether it actually worked, not just fire-and-forget). Header
values are transliterated to ASCII (`_header_safe`) since a company name
with a curly apostrophe or CJK characters would otherwise raise
`UnicodeEncodeError` and silently drop the alert.

Three call sites, three message shapes:
- `notify_system(title, message)` - startup ("Stocks Watcher Started") and
  the dashboard's test button. Always sends if a topic is configured, no
  gating.
- `notify(company, article, analysis, is_owned)` - regular news alerts.
  **Gated to HIGH/CRITICAL impact only** inside this method (a second,
  redundant gate on top of `main.py`'s own filtering) - `NOTIFY_OWNERSHIP`
  controls whether a NEGATIVE alert on an owned stock gets an `[OWNED]`
  tag in the *notification* itself (off by default, since ntfy topics are
  public - see `api_keys_and_secrets.md`); the dashboard's Alerts tab
  shows ownership regardless, since that stays local.
- `notify_sell(ticker, company, reason, entry_price, current_price,
  target_price, article_url, direction)` - exit-signal closes. Each of the
  five close reasons (`target_hit`, `stop_loss`, `horizon_expired`,
  `max_age`, `max_postponed`) has its own emoji and explanation line;
  an unknown reason falls through to the horizon wording. Titled
  "SELL SIGNAL" for a long and "COVER SHORT SIGNAL" for a short, and the
  body reports both the raw price move and the P/L *from the position's
  side* (a short earns when the price falls, so its percentage is
  negated). Always high priority, no impact-based gating (rarer and always
  actionable, unlike news noise).

  `notify()` (the entry alert) also spells out the implied trade on its
  last line - "Action: BUY (open a long CFD)" or "Action: SHORT (open a
  short CFD)" - so the entry notification is as actionable as the exit one
  that follows it.

**Market hours** (`is_market_open()`): NYSE/Nasdaq hours, `US/Eastern`,
Mon-Fri 9:30-16:00 - used to phrase predictions as RALLY/DROP (open) vs.
GAP UP/GAP DOWN (closed), not to suppress scanning outside those hours.

**ntfy topic privacy**: the free ntfy server makes a topic a **public**
channel - the topic name is the only thing keeping it private, which is
why it's never in `config.py` (committed) and only ever in
`data/settings.json` (gitignored). See `api_keys_and_secrets.md`.
