# Architecture

## Entry points

| File | What it is | Runs on |
|---|---|---|
| `gui.py` | Desktop app (customtkinter/Tkinter), native window, matplotlib charts, can drive local Ollama | Your desktop (Windows-only for the Ollama auto-start feature - see `ai_engines.md`) |
| `server.py` | Headless Flask app, serves `web/index.html`, HTTP Basic Auth, no GUI deps | The GCP VM, 24/7 via systemd |

Both construct one `main.py: StockAppBackend` and pass it three callbacks
(`log_callback`, `alert_callback`, `status_callback`). `gui.py` wires these
to Tkinter queues drained on the main thread; `server.py` wires them to
`DashboardState` (an in-memory, lock-protected buffer the Flask API polls
from). Neither entry point contains any scanning/analysis logic itself -
that's entirely in `main.py`, so the two UIs can never drift in what
counts as an alert.

## The scan loop (`main.py: StockAppBackend._run_loop`)

Runs in a daemon thread, started by `.start()`. Every `CHECK_INTERVAL`
(60s, `config.py`) - `WEEKEND_CHECK_INTERVAL` (25 min) on Saturdays and
Sundays, New York time:

1. Fetch custom sources (`news_collector.py: fetch_from_custom_sources`).
   A custom source that is just a copy of a built-in feed with the same
   "reporting" trust is skipped; the built-in copy (with the per-scan cap)
   is used instead
2. If `GLOBAL_SCAN` (default on): fetch top business headlines from the
   built-in RSS feeds (`NewsCollector.MARKET_RSS_FEEDS`, US plus Europe
   when `SCAN_EUROPE`)
3. If `GLOBAL_SCAN` is off instead: fetch news for `TARGET_COMPANIES`
   (`fetch_company_news` - each feed downloaded once for all companies)

   The collector drops, before scraping: already-analysed URLs (tracking
   parameters like `?mod=`/`utm_*` stripped first, `clean_url`), headlines
   already analysed under another URL (`title_key`), and noise formats the
   prompt calls irrelevant anyway (`is_noise_headline` - transcripts,
   conference notices, buy lists, market wraps). Scraped text is capped at
   `MAX_CONTENT_CHARS` and kept in a 64-entry cache, so an article waiting
   on a retry isn't downloaded again every scan
4. All of it is analysed in one pass (`_run_pass`). Every article goes
   through `_process_article`: dedup check (last 500 processed URLs,
   `data/processed_urls.json`, plus the last 500 headlines in memory) ->
   analyze (`self.analyzer.analyze_article`, one of three interchangeable
   engines, see `ai_engines.md`; the URL is marked processed only once the
   engine has actually judged it - a failed call leaves it for a later
   pass). Two failures in a row end the pass ("engine down"); a failure is
   charged to the article (`MAX_ANALYSIS_ATTEMPTS`) only if the engine
   answered for another article in the same pass, otherwise it counts as an
   outage strike (`MAX_OUTAGE_STRIKES`). Previously failed articles go to the
   back of the pass. A Reddit post that isn't analysed goes into
   `_reddit_backlog` (the poller hands each post out once) ->
   alert if POSITIVE/NEGATIVE + impact at least
   `MIN_IMPACT` + not FLAT + confidence at least `MIN_CONFIDENCE` + new,
   company-specific news -> close any open position the news contradicts
   -> `_decide_trade` (short settings, price context, the price rules in
   `strategy.plan_trade`) opens a watch (LONG for POSITIVE, SHORT for
   NEGATIVE), queues it for its entry time (`_queue_entry` - early in the
   session or out of hours; `_run_pending_entries` runs them after each
   pass), or records why not and follows the refused signal as a skipped
   trade (`shadow_trades.py`) -> notify -> the agent panel votes on it in
   the background (`panel.py`, shadow mode)
5. Every `WATCH_CHECK_INTERVAL` (5 min) - checked between articles as
   well as after the pass, so a long pass doesn't hold exits back:
   `_check_watches` prices every
   open watch and skipped trade in one call, ratchets their stops and
   closes any whose stop, target or time exit fired - notifying for
   watches only (see `strategy.py` and `portfolio_and_notifications.md`).
   Each watch's tighter-stop twin (`tight_stop.py`) reads the same bars
   as it goes, at no extra request. Then calls `_release_memory()`
6. `_release_memory()` (`gc.collect()` + glibc `malloc_trim(0)`), then
   logs `💾 Memory in use: N MB` (RSS from `/proc/self/statm`,
   silently skipped off Linux). **This line is the first thing to check if
   the VM misbehaves** - flat at a few hundred MB is healthy; a steady
   climb across hours is the failure mode from `incidents.md`.
7. Sleeps in 1-second increments (so `.stop()` is responsive) until the
   next cycle. A weekend wait still polls Reddit sources alone every
   `CHECK_INTERVAL` (`_wait`): Reddit allows one request a minute, which
   one request per 25-minute scan could not keep up with. The other
   sources need no such thing - each scan's lookback window reaches back
   past the previous scan (`NewsCollector.window_start`)

**Log routing gotcha**: `self.log(...)` calls in `main.py` go through
whatever `log_callback` the entry point supplied - `server.py` routes
these to the dashboard's in-memory buffer only, **not** to stdout/journal.
Only raw `print()` calls (scattered in `news_collector.py`,
`price_lookup.py`, `watch_manager.py`, etc.) reach `journalctl` on the VM.
If you're debugging via SSH logs and something looks quiet, check the
dashboard's Logs tab before assuming the loop is stuck. The per-cycle
`Memory in use` line goes to both.

**Watchdog**: `server.py` pings systemd (`WatchdogSec`) while
`backend.loop_stalled()` is false. The loop beats in `_sleep`, at each article
and at the top of each scan; anything that can block it for over 30 minutes
without one of those gets the service restarted. A cloud-analysed article
is bounded to `cloud_analyzer.ARTICLE_DEADLINE` (5 min) of model calls and
waits for the shared call slot, so a hung provider can't do that (#6; see
`ai_engines.md`, "Cloud call limits").

`cloud_providers.py: _log` used to do both (print *and* callback), which
put every AI prompt preview and response into the journal as well as the
dashboard. It now prints only when there is no callback. Cloud AI *errors*
are the exception: they also go to stdout, at most once per model and kind
of error per 10 minutes, so an outage shows in the journal. Don't add new
unconditional `print()`s on a per-article path: on the VM they are journal
writes against a disk with ~45 write IOPS.

## Module map

```
main.py              StockAppBackend - the scan loop, orchestrates everything below
├── news_collector.py    Fetches/scrapes articles (RSS, webpage, Twitter/Nitter)
│   ├── reddit_source.py     Subreddit posts + comments via Reddit's rate-limited feeds (data/reddit_state.json)
│   └── edgar.py             SEC 8-K filings: item filter, headline, the filing's press release
├── source_manager.py     User-added custom sources (data/news_sources.json)
├── analyzer.py           Local Ollama analysis engine
├── cloud_analyzer.py     Cloud AI analysis engine
│   ├── cloud_providers.py   Anthropic/OpenAI/OpenRouter/Routera clients
│   └── llm_prompts.py       The shared prompt (same text for local+cloud)
├── keyword_analyzer.py   Offline weighted-keyword fallback engine
│   └── keyword_manager.py   Keyword weights (data/keywords.json)
├── ollama_manager.py     Spawns/manages a local `ollama serve` process (Windows-only)
├── notifier.py            ntfy.sh push notifications + US market-hours check
├── portfolio_manager.py  Holdings (data/portfolio.json)
├── watch_manager.py       Long/short exit watches opened after an alert (data/watches.json)
├── strategy.py            Entry and exit rules, pure functions (plan_trade, update_exit)
├── company_match.py       Is the ticker really the story's company? (rule 'wrong_company')
├── paper_trader.py        Paper-trading ledger of every watch's round trip (data/paper_trades.json)
│   └── paper_account.py     The ledger replayed as a $ account per risk level: sizing, cash, graphs
├── broker.py              The paper trades mirrored on an IBKR paper account, real fills vs simulated (data/broker_orders.json)
├── shadow_trades.py       Skipped trades: refused signals followed as if traded (data/shadow_trades.json)
├── tight_stop.py          A tighter stop followed on the live positions, for comparison (data/tight_stop.json)
├── panel.py               Agent panel in shadow mode: three agents vote on each alert (data/panel_votes.json)
├── weekly_review.py       Weekly reviewer: proposed rule changes for approval (data/reviews/)
├── price_lookup.py        Batched yfinance quote lookup, shared by watch-checking + portfolio summary
└── portfolio_history.py  Reconstructs daily portfolio value history via yfinance (server.py only)

config.py             Defaults + data/settings.json overlay (see api_keys_and_secrets.md)
local_time.py          now_local() - Europe/Bucharest, for all human-facing timestamps

gui.py                Desktop entry point
server.py              Headless entry point + Flask API + DashboardState
web/index.html          The web dashboard (vanilla JS, no build step, no framework)
```

## Config layering

`config.py` defines every setting with a safe default (committed to git,
no secrets). At import time it reads `data/settings.json` (gitignored) and
overrides anything present there. Every module imports settings directly
from `config` (`from config import X`) rather than through a passed-around
object - simple, but means changing a setting requires either restarting
the process or (for a few settings exposed via the dashboard, like
keywords) an explicit reload call. See `api_keys_and_secrets.md` for the
full settings list and how to add a new one.

## Data persistence

Everything in `data/` is flat JSON, no database. Pattern used consistently
across `portfolio_manager.py`, `source_manager.py`, `keyword_manager.py`,
`watch_manager.py`: load whole file into memory on construction, mutate,
write whole file back on every change. Fine at this scale (a handful of
tickers/sources/keywords/watches, single-process access).

| File | Managed by | In git? |
|---|---|---|
| `data/settings.json` | `config.py` (read-only there) | No - secrets |
| `data/portfolio.json` | `portfolio_manager.py` | No - personal holdings |
| `data/watches.json` | `watch_manager.py` | No - personal |
| `data/paper_trades.json` | `paper_trader.py` | No - personal, never trimmed |
| `data/paper_marks.json` | `paper_trader.py` | No - open-position price snapshots, thinned with age |
| `data/shadow_trades.json` | `shadow_trades.py` | No - runtime, newest 1000 closed |
| `data/tight_stop.json` | `tight_stop.py` | No - runtime, one record per closed position, newest 500 |
| `data/panel_votes.json` | `panel.py` | No - runtime, newest 1000 |
| `data/reviews/*.md` | `weekly_review.py` | No - one a week |
| `data/reviews/failures.json` | `weekly_review.py` | No - this weekend's failed tries, removed by the next review |
| `data/processed_urls.json` | `main.py` directly | No - runtime cache |
| `data/stats.json` | `main.py` directly | No - runtime counters |
| `data/keywords.json` | `keyword_manager.py` | Yes - just tuning, no secrets |
| `data/news_sources.json` | `source_manager.py` | Yes |

## Dependencies split

Two requirements files on purpose:
- `requirements.txt` - everything, including `customtkinter`/`matplotlib`
  (GUI-only) and `yfinance`/`pandas` (now needed server-side too, for
  sell-signal watches and the portfolio graph - see
  `portfolio_and_notifications.md`).
- `requirements-server.txt` - same minus the GUI-only packages, since the
  VM is a 1GB `e2-micro` and every unnecessary package is real RAM
  pressure. Keep this file's comment block up to date if you add a new
  dependency - it explains *why* each exclusion/inclusion exists, which
  matters more than the list itself when memory gets tight again.

## Memory budget on the VM

It already got tight once - see `incidents.md`. Rules that came out of it:

- **Anything whose cost scales with the number of open watches, holdings
  or tickers must be chunked or capped.** That was the bug: one unbounded
  `yf.download` over a set that only ever grew.
- **Never call `yf.download` with `threads=True`.** Its threads are never
  joined, so each one leaves its stack behind (see `incidents.md`, 2026-10-31).
- Everything else in the process is deliberately bounded - `DashboardState`
  deques (`MAX_LOG_LINES=2000`, `MAX_ALERTS=500`), 500 processed URLs and 500
  headlines, the 64-entry scrape cache, the 60-post Reddit backlog, the
  3MB download cap and `SoupStrainer('p')` + `decompose()` in
  `news_collector.py`, lazy yfinance/pandas imports. Keep new state the
  same way.
- The systemd unit must carry `MemoryMax` (see `DEPLOY.md` section 6).
  Without it, this process outgrowing the box doesn't get *it* killed -
  the kernel can go into permanent reclaim and take sshd/tailscaled down
  with it.
