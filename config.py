import datetime
import os

# How far back to consider an article "fresh", in minutes.
# The RSS feeds we poll only publish every 10-30 minutes, so a window
# narrower than that filters out everything and the app finds no news.
# Duplicates are not a concern: processed URLs are cached (see main.py),
# so a wider window costs nothing but catches slower-updating feeds.
#
# Counted back from when the previous scan started, not from now, so the
# window stretches to cover the whole gap between two scans - however long
# the wait (WEEKEND_CHECK_INTERVAL) or the scan itself took. See
# NewsCollector.window_start.
LOOKBACK_MINUTES = 30

# Check interval in seconds
# With 1-minute intervals: 24 hours * 60 requests/hour = 1440 requests/day
# Fast scanning to catch breaking news immediately
# Note: App tracks last 500 processed URLs to avoid duplicates
CHECK_INTERVAL = 60  # 1 minute

# Check interval on Saturdays and Sundays, New York time - the market's own
# calendar: Friday's after-hours session is over by then and Monday's
# pre-market hours away, so nothing needs reacting to within the minute.
# The longer wait skips no story (see LOOKBACK_MINUTES), and Reddit sources
# keep their own pace regardless (see StockAppBackend._wait).
WEEKEND_CHECK_INTERVAL = 25 * 60  # 25 minutes

# How often to check open watches (stocks with a pending sell signal) against
# their current price, in seconds. Coarser than CHECK_INTERVAL on purpose:
# a price target/horizon doesn't need per-minute polling, and each check is
# one more batched yfinance call per open watch.
WATCH_CHECK_INTERVAL = 300  # 5 minutes

# --- WATCHLIST SETTINGS ---
# List of companies to track specifically (Ignored if GLOBAL_SCAN = True)
TARGET_COMPANIES = [] 

# --- DISCOVERY & GLOBAL MODE ---
# If True, the app scans "Top Business Headlines" instead of just specific tickers.
# This allows finding opportunities for ANY company.
GLOBAL_SCAN = True

# Whether European listings are in scope as well as US ones.
#
# True  -> the European newswires are polled alongside the US ones, and a
#          story about a European company can open a position on its local
#          listing ("BMW.DE", "SHEL.L"), managed on that exchange's session.
# False -> those feeds are skipped and a European ticker still raises its
#          alert but never opens a trade - for a broker that can't deal
#          outside the US.
#
# European hours, sessions and the benchmark are in markets.py; only whether
# to look at all is decided here.
SCAN_EUROPE = True

# --- THE STOCKS TRADED (main._decide_trade) ---
# Which of the exchanges markets.py models positions may open on: their keys
# (US, LSE, XETRA, EURONEXT, SIX, ...), comma-separated. Empty means all of
# them - New York and the main European venues. Narrow it to what your
# broker offers as CFDs. The alert goes out either way.
ALLOWED_MARKETS = ""

# Listings anywhere else (Sydney, Seoul, Mumbai, Tokyo, Toronto...) have no
# modelled session, pay currency conversion and are unlikely to be offered
# as CFDs; until Oct 2026 the app traded them anyway. Off: never traded.
TRADE_OTHER_EXCHANGES = False

# Floors under which a stock is too small or too thinly traded to trade at a
# real broker - AIM small-caps, mostly. Rule 'illiquid', followed as a
# skipped trade. In dollars (other currencies at rough rates, costs.py); 0
# turns a floor off. A figure Yahoo doesn't report doesn't count against it.
MIN_MARKET_CAP_USD = 150e6
MIN_DAILY_TURNOVER_USD = 1e6

# Whether the press-release wires (PR Newswire, GlobeNewswire, Business Wire)
# are polled alongside the news feeds: the companies' own announcements, as
# they are published, rather than the reporting that follows them. See
# NewsCollector.PRESS_RELEASE_FEEDS.
SCAN_PRESS_RELEASES = True

# Takeover scoops - deal talks reported before any announcement, gathered
# from Google News's search feed (NewsCollector.TAKEOVER_SCOOP_FEEDS).
# Takeover targets were where the profit came from (Oct 2026 review: +12.1%
# a trade), and the wires and 8-Ks only report a deal once the jump is done.
SCAN_TAKEOVER_SCOOPS = True

# Only press releases that name a stock listing ("(NYSE: V)", or a stock
# tag on a GlobeNewswire item), and only their English copy, are analysed:
# the wires are mostly private companies' product launches, awards and
# surveys, and Business Wire sends each release once per language - every
# one an AI call that ends "not relevant". See
# news_collector.is_unlisted_wire_item. False analyses every wire item.
WIRE_LISTED_ONLY = True

# SEC 8-K filings (edgar.py) are polled only when this is set. SEC refuses
# requests that don't say who is making them: the expected form is a name
# and a contact address, "Stock Watcher you@example.com". Empty here because
# this file is committed - set it in data/settings.json.
SEC_USER_AGENT = ""

# --- LOCAL LLM (OLLAMA) SETTINGS ---
# True  -> articles are analysed by a local Ollama model (the LLM variant)
# False -> falls back to the offline weighted-keyword analyzer, which needs
#          no model and no Ollama install.
# Ignored when USE_CLOUD_AI is True (cloud AI takes priority).
USE_LOCAL_LLM = True

# Ollama's generate endpoint. Change the host if Ollama runs elsewhere.
OLLAMA_URL = "http://localhost:11434/api/generate"

# Model to run. Must already be pulled: `ollama pull <name>`.
# This is the model the local Ollama server currently serves. (The deleted
# settings.json held a 9-character name, almost certainly "llama3:8b" -
# a llama3 manifest is still in ~/.ollama - but the running server no
# longer serves it. Change this here or in SYSTEM OPTIONS.)
LOCAL_MODEL_NAME = "gemma3:12b"

# Threads the model may use. Higher is faster but competes with the rest of
# the machine; 1 keeps the app unobtrusive at the cost of slow analysis.
OLLAMA_NUM_THREADS = 1

# Context window, in tokens. Set explicitly because Ollama's default (2048
# on older builds, 4096 on newer) is smaller than the prompt this app
# sends: a 5000-character article plus the instruction block runs past
# 2000 tokens on its own. An over-long prompt is not rejected - it is
# silently truncated, and the model answers confidently on whatever
# survived. 8192 leaves headroom for the longest article llm_prompts
# will pass (_article_text caps the body at 5000 chars) so nothing is cut.
OLLAMA_NUM_CTX = 8192

# --- CLOUD AI (API KEY) SETTINGS ---
# True -> articles are analysed via a hosted AI API instead of a local
# model. Takes priority over USE_LOCAL_LLM when both are enabled - there is
# no local model to keep running once a cloud key is configured.
USE_CLOUD_AI = False

# Which backend to call - a key into the PROVIDERS registry in
# cloud_providers.py. Ships with "anthropic", "openai" (also covers any
# OpenAI-compatible third-party API via CLOUD_AI_BASE_URL below), and two
# one-key-many-models routers, "openrouter" and "routera"; add more by
# registering a provider class there.
CLOUD_AI_PROVIDER = "anthropic"

# Model to call. Configurable because this analyzer runs on every discovered
# article (potentially dozens per CHECK_INTERVAL) - a cheaper/faster model
# can be swapped in here for that volume without changing any code.
#
# May also be a comma-separated list, most preferred first, e.g.
# "openai/gpt-5.6-luna, xai/grok-4.6": when a model fails, the same article
# goes to the next one (see cloud_analyzer.py). All of them are called
# through CLOUD_AI_PROVIDER with the same key. Read it via cloud_models().
CLOUD_AI_MODEL = "claude-opus-5"

# Before the full analysis, the cloud engine asks the first model a short
# question about the headline (and the feed's one-line summary): could this
# be a stock-moving company event? Only a "yes" - or no usable answer -
# goes on to the full prompt, which is ~10x the tokens and mostly answered
# "not relevant" (98% of the articles analysed up to Dec 2026). The question
# leans to "yes" when in doubt. See cloud_analyzer.CloudAnalyzer._triage.
CLOUD_HEADLINE_TRIAGE = True

# Share of the articles the headline triage turns away that get the full
# analysis anyway, as a check on it: each one is recorded in
# data/triage_skips.json with what the full analysis said (and an audited
# article that is news is acted on like any other, its prompt_version ending
# "a"). paper_report.py shows how many of the audited ones the triage was
# wrong about. 0 turns the check off.
CLOUD_TRIAGE_AUDIT_PCT = 0.05

# API key for the selected provider. Never put a real key here - this file
# is committed. Set it in data/settings.json (gitignored) via Settings.
CLOUD_AI_API_KEY = ""

# Optional: override the provider's default API endpoint. Leave empty for
# Anthropic or OpenAI itself; set it to route CLOUD_AI_PROVIDER = "openai"
# at an OpenAI-compatible third-party host instead (Groq, Together,
# DeepSeek, OpenRouter, a local vLLM/llama.cpp server, ...).
CLOUD_AI_BASE_URL = ""

# --- PAPER TRADING (TRACK RECORD) ---
# Records every alert's round trip - the entry price the app saw when it
# opened the watch, and the exit price it saw when the sell/cover signal
# fired - to data/paper_trades.json, so the app's profitability can be
# judged from its own numbers after it has been running a while. See
# paper_trader.py, and `py paper_report.py` for the summary.
#
# This changes no behaviour: it only writes down the trades the app already
# makes. Leave it on - the ledger is the only record of what the alerts were
# worth, and none of it can be reconstructed after the fact.
PAPER_TRADING = True

# Round-trip cost of a trade on top of the bid-ask spread, as a fraction:
# commission, overnight financing on anything held for days, and whatever a
# CFD broker adds to the market's own spread. 0.002 = 0.2%. It is subtracted
# from every trade - worth setting to your broker's real numbers before
# reading the results.
#
# The market's spread itself is no longer part of this figure: every paper
# trade is filled at the side of the quote a real order would cross (buy at
# the ask, sell at the bid - see fills.py), so it is charged trade by trade,
# 0.1% on a mega-cap and several percent on a penny stock, instead of one
# flat guess that fits neither.
PAPER_COST_PCT = 0.002

# What the broker charges per order, in the account's currency (USD) -
# every trade pays it twice, opening and closing. A percentage can't model
# it: $1 is 0.1% of a $1,000 position and 4% of a $25 one, and a small
# account takes plenty of small positions. 0 turns it off. See costs.py.
PAPER_FEE_PER_ORDER = 1.0

# Currency conversion on a stock not priced in the account's own currency
# (PAPER_HOME_CURRENCY), as a fraction, charged on the way in and again on the way
# out. 0.0025 = 0.25% each way, a typical retail figure; 0 turns it off.
PAPER_FX_FEE_PCT = 0.0025

# The currency the account is held in ("USD", "EUR", "GBP"...): the
# conversion fee above is charged on listings priced in any other one, so a
# euro account pays it on US stocks and not on Frankfurt or Paris. Only the
# fee depends on it - the budget, sizes and results stay in dollars.
PAPER_HOME_CURRENCY = "USD"

# A position whose fixed fees (PAPER_FEE_PER_ORDER, both orders) would cost
# more than this fraction of it is not opened: the fee is a loss it starts
# with. 0.02 = 2% - with a $1 fee, no position is under $100. A small
# account's positions are raised to that size where PAPER_MAX_RISK_PCT allows.
PAPER_MAX_FEE_PCT = 0.02

# Ticker priced alongside each trade to record what the market did over the
# same window. Without it there is no telling an analyser that works from a
# month in which everything went up.
#
# One per region (markets.benchmark_for picks by the ticker's exchange): a
# German stock measured against SPY is measured against an index that was
# shut for most of its session, which shows up as noise in every alpha
# figure. ^STOXX is the STOXX Europe 600 - the continent plus the UK and
# Switzerland, so it covers every venue in markets.py.
PAPER_BENCHMARK = "SPY"
PAPER_BENCHMARK_EU = "^STOXX"

# --- PAPER ACCOUNT (position sizing) ---
# The paper record is run as a real account: it starts with PAPER_BUDGET in
# cash, every position ties up its size until it closes, and a signal that
# arrives when there isn't enough cash left is refused ("not enough cash")
# and followed as a skipped trade instead. See paper_account.py.
PAPER_BUDGET = 1000.0

# How much of the account a trade may lose if its stop-loss is hit - the
# number each position is sized from:
#
#   size = account x PAPER_RISK_PCT x conviction / stop distance
#
# The stop distance comes from the stock's own volatility (STOP_ATR_MULT x
# ATR), so a jumpy stock gets a smaller position than a calm one and every
# trade that goes wrong costs about the same. "conviction" nudges it by the
# AI's confidence and the story's impact (paper_account.conviction) - a
# nudge, not more, until the record shows its confidence means anything.
#
# This is the account that opens (or refuses) positions, whose amounts the
# phone alerts quote, and whose graph the dashboard draws.
PAPER_RISK_PCT = 0.01

# Largest single position, as a fraction of the account. Without it a very
# calm stock's tight stop would size one position at most of the account.
# Lowering it fits more positions into the same cash (the budget doesn't:
# sizes scale with it). Editable from the dashboard's Settings.
PAPER_MAX_POSITION_PCT = 0.25

# A small account's risk-sized position is often below the smallest size
# PAPER_MAX_FEE_PCT allows ($100 with a $1 fee): on $214, 1% risk is a $27
# position. It is then raised to that size - past PAPER_MAX_POSITION_PCT if
# need be - as long as the cash covers it and the loss at its stop stays
# within this fraction of the account; otherwise it is refused. 0 never
# raises a position. Replaces PAPER_RISK_PCT for those trades, so on $214 a
# stopped-out trade can cost 6% of the account, not 1%.
PAPER_MAX_RISK_PCT = 0.06

# The date the account starts, "2026-12-23" (or with a time,
# "2026-12-23T18:00", Romanian time like the dashboard's): it is replayed, and
# new positions are sized, from trades opened on or after it only. For
# starting over with a new PAPER_BUDGET instead of carrying the old trades'
# profits - and positions still open from before don't use its cash. The
# trades stay in the ledger and in its statistics. Empty counts them all, and
# so does a date in the future until it comes.
PAPER_ACCOUNT_SINCE = ""

# Positions smaller than this are not worth opening; a signal that can only
# be given less (the cash is nearly all tied up) is refused instead.
PAPER_MIN_POSITION = 20.0

# --- IBKR PAPER ACCOUNT (broker.py) ---
# Mirrors every paper trade as a real order on an Interactive Brokers paper
# (demo) account, so the fills fills.py simulates can be checked against
# fills a broker actually gave. The paper ledger stays the app's record and
# decides everything; the broker only follows it. See broker.py.
#
# IBKR has no API keys for individual accounts. The app talks to IB Gateway
# (or TWS), which you run and log in to with your *paper* username and
# password; the app then only needs where to find it. Off by default, and
# read at start: changing these takes a restart of the monitoring.
IBKR_ENABLED = False
IBKR_HOST = "127.0.0.1"
# IB Gateway listens on 4002 for a paper login (4001 live); TWS on 7497
# (7496 live).
IBKR_PORT = 4002
# Any number not used by another program connected to the same Gateway.
IBKR_CLIENT_ID = 17
# The paper account to trade in ("DU1234567"), for a login that sees more
# than one. Blank uses the only one there is.
IBKR_ACCOUNT = ""

# --- STRATEGY: RISK PER TRADE (stop-loss) ---
# Every position has a stop-loss; there is no "off" any more. The old rules
# closed winners at a fixed +5/10% target but gave losers no floor (or, with
# a stop set, postponed their time exit until they recovered) - so the
# closed record hovered around zero while the open book filled with losers.
# See strategy.py for the full set of exit rules.
#
# The stop's distance from entry is sized to the stock's own volatility:
# STOP_ATR_MULT x its 14-day average true range (ATR - roughly how far it
# moves on a normal day), clamped between STOP_MIN_PCT and STOP_LOSS_PCT. A
# calm stock gets a tight stop and a jumpy one a wide one, instead of both
# getting the same percentage and the jumpy one being stopped out by noise.
#
# STOP_LOSS_PCT is therefore the most any single trade may risk, and the
# stop used when no volatility data could be fetched. 0 - the old "off"
# value, possibly still in data/settings.json - means DEFAULT_STOP_LOSS_PCT.
STOP_LOSS_PCT = 0.08
DEFAULT_STOP_LOSS_PCT = 0.08
STOP_ATR_MULT = 1.5
STOP_MIN_PCT = 0.02

# Once a position has gained this fraction of its target, its stop moves up
# to break-even (entry plus trading costs): a trade that was clearly working
# can no longer turn into a loss.
BREAKEVEN_AT = 0.5

# Let winners run. On reaching its target a position is not closed; its stop
# is tightened to trail TRAIL_AFTER_TARGET_MULT x the initial stop distance
# behind the best price seen, and it closes when that is hit (or at its time
# exit). False closes at the target, as the app used to.
LET_WINNERS_RUN = True
TRAIL_AFTER_TARGET_MULT = 0.5

# With LET_WINNERS_RUN: sell half the position at the target and let only
# the other half run. Trades gave back most of their gains - an average best
# point of +8.6% against an average close of +2.2% in the Oct 2026 review -
# and half banked at the target keeps some of it whatever the rest does.
# Costs a third order's fixed fee, so it is left out on a position where three
# would cost more than PAPER_MAX_FEE_PCT (under $150 with a $1 fee).
TAKE_HALF_AT_TARGET = True

# Whether exits may only fire during the US regular session (09:30-16:00
# ET). Prices come from the 1-minute chart with extended hours included, so
# outside those times a "price" can be a handful of shares at a spread no
# real exit would have crossed. Acting on one writes a fill into the ledger
# that nobody could have got - which makes the track record a measure of
# the quote feed rather than of the strategy.
#
# Nothing is missed by waiting: an overnight gap is still there at 09:30,
# and that is the first moment it could have been traded.
#
# Turn off only if your broker really would have filled the exit out of
# hours (some CFD brokers quote extended sessions). Time exits stay gated
# on the session either way - one fired at 03:00 would close on a stale
# print regardless of who your broker is.
EXITS_REGULAR_HOURS_ONLY = True

# A position whose stock has had no price at all for this many of its
# exchange's sessions (delisted after a takeover, suspended, a ticker Yahoo
# stopped serving) is closed at its last known price, reason 'no_price',
# instead of sitting open forever - no exit can fire without a price, the
# time exit included. A holiday costs one session, hence more than one.
NO_PRICE_CLOSE_SESSIONS = 2

# The least a position aims for: no target is set closer than this x the
# stop. Also the entry bar for a stock whose normal daily range couldn't be
# fetched - its stop is then the maximum one, and the story has to beat it.
MIN_REWARD_RISK = 1.2

# A trade is skipped when the story isn't expected to move the stock clearly
# more than it moves on an ordinary day anyway: its expected move has to be
# at least this many normal daily ranges (14-day ATR). ATR is the full
# high-to-low range, gaps included - already wider than a typical day's
# close-to-close move - so 1.2 of them is a move that stands out.
#
# Until strategy v4 the bar was MIN_REWARD_RISK x the stop, which is
# 1.2 x 1.5 = 1.8 daily ranges: a HIGH story rated at 5% then needed a stock
# calmer than 2.8% a day - most mega-caps and hardly anything else - and the
# app went days without a trade.
MIN_MOVE_ATR_MULT = 1.2

# --- AGENT PANEL (C12, panel.py) ---
# A panel of agents - "priced-in" skeptic, event specialist, historian -
# each on its own model from
# CLOUD_AI_MODEL's list, run on every alert that reaches the price check.
#   "shadow" - their votes are recorded (data/panel_votes.json) and change
#              nothing; paper_report.py scores each agent once trades close.
#   "off"    - not run.
# Cloud AI only; three calls per alert, a few hundred a month.
PANEL_MODE = "shadow"

# The weekly reviewer (weekly_review.py): at the weekend, once a week, a
# model reads the closed and skipped trades and the panel's record and
# writes proposed rule changes to data/reviews/ - for a human to approve;
# nothing is applied. One call a week. Cloud AI only.
WEEKLY_REVIEW = True

# --- STRATEGY: ENTRIES ---
# The AI rates its own confidence (0-100) in direction and size. Alerts
# below this are dropped before they notify or trade.
MIN_CONFIDENCE = 60

# How far the stock has already moved on a story decides whether it is still
# worth trading, measured in multiples of its normal daily range (14-day
# ATR). "Moved" is the story's effect alone: from the price when it was
# published - or from the previous close, for news that came out while the
# market was shut - less the market's own move (PAPER_BENCHMARK) over the
# same time. See strategy.plan_trade.
#
# A move the way the news points is the market agreeing with it - stocks
# with real company news tend to keep drifting in its direction for days -
# so it is no reason to stay out, up to a point: once the move is past both
# EXHAUSTED_ATR_MULT daily ranges and the story's whole expected move, it is
# spent, and chasing it is where reversals are likeliest.
EXHAUSTED_ATR_MULT = 3.0

# Past this many daily ranges the move is spent whatever the story's
# expected move says. The expected move comes from the AI, and for a
# headline that reports the move itself ("uniQure plunges 65%") it simply
# repeats it - so a 60% crash, 11 daily ranges, still counted as "short of
# the 65% expected" and was shorted at the bottom (strategy v7).
#
# Lowered from 6 to 4 in strategy v9: closed trades whose headline already
# reported the move lost on average (Oct 2026 strategy review, C4).
EXHAUSTED_MAX_ATR_MULT = 4.0

# A headline that itself reports a move of at least this much ("jumps 30%")
# is not traded (rule 'reported', strategy.plan_trade) - unless the story is
# M&A, where a raised or rival bid can still follow. By the time an RSS
# headline reports a move, the move is done. 0 turns the rule off.
REPORTED_MOVE_MAX_PCT = 0.05

# Merger arbitrage. The target of an agreed cash takeover ("capped" - its
# price pinned just under the offer) used to be refused, and those refusals,
# followed as skipped trades, did better than anything the app traded: the
# first bid is often raised, or topped by a rival. On: such a story opens a
# long held for that, over a WEEKS horizon, with a fixed stop under the
# post-bid price (a broken deal falls back towards the pre-bid price) and a
# target at a typical bump, past which the stop trails. Longs only - a short
# against an agreed deal is not this trade.
#
# Off since strategy v12: these positions sit for weeks and tied up all the
# account's cash, which a small account can't spare. The refusals are followed
# as skipped trades (rule 'capped'). Positions already open run their course.
MERGER_ARB = False
MERGER_ARB_STOP_PCT = 0.05
MERGER_ARB_TARGET_PCT = 0.05

# Entries wait this many minutes into the session on news day: the first
# minutes after the open swing hardest, and the Oct 2026 review had 5
# stop-outs within 6 hours of the news. A signal that comes in earlier waits
# (main._pending_entries) and has its price rules checked then, on the price
# of that moment. 0 opens as soon as the session does.
ENTRY_DELAY_AFTER_OPEN_MIN = 20

# Whether news that arrives while its market is shut - before the open, as
# most results do, or overnight - waits for the next session (and the delay
# above) instead of being passed over. Only for the first session after the
# story. Before strategy v9 such news raised its alert but never traded.
ENTRY_WAIT_FOR_SESSION = True

# Event types (comma-separated, strategy.parse_event_type's names) whose
# out-of-hours news is NOT bought at the next open: the overnight gap has
# already done the work by then. All three closed v9 entries queued on
# out-of-hours earnings (CHYM, OPK, CXW, Nov 2026) were stopped out at about
# -7%. Refused as rule 'queued' and followed as skipped trades, so the cost of
# the rule shows up. "" queues every type.
QUEUED_SKIP_EVENT_TYPES = "EARNINGS"

# On news day the stop starts this many times wider than usual and settles
# to the usual STOP_ATR_MULT distance after the first session. The position
# is sized on the wider stop, so the money at risk is unchanged - it is
# smaller instead. 1 turns it off.
FIRST_DAY_STOP_MULT = 1.5

# Whether stories rated INTRADAY (an effect gone within the session) are
# skipped. They averaged -0.4% a trade in the Oct 2026 review - too little
# time for the move to beat the costs. Followed as skipped trades either way.
SKIP_INTRADAY = True

# With SKIP_INTRADAY: a long on such a story is opened after all, held over
# DAYS, when the stock's daily range is known and inside the band below.
INTRADAY_IN_BAND_AS_DAYS = True

# The normal daily range (14-day ATR, as a fraction of the price) a stock has
# to have for a long. The ledger's longs only made money between about 2.5%
# and 6% (Dec 2026 review), on calmer and on wilder stocks they lost. Rule
# 'volatility', followed as a skipped
# trade. 0 turns a side off; an unknown range doesn't count against a stock.
# Not applied to shorts or merger arbitrage.
ENTRY_MIN_ATR_PCT = 0.025
ENTRY_MAX_ATR_PCT = 0.06

# A move the other way is the warning sign: the market reads the story
# differently. Beyond this many daily ranges against it, the trade is skipped.
AGAINST_NEWS_ATR_MULT = 0.5

# Stories from sources marked "opinion" (X and Reddit by default, see
# source_manager.py) can't be taken at their word, so the price has to have
# confirmed them already: at least this many daily ranges the news's way.
# News reporting needs no confirmation.
CONFIRM_ATR_MULT = 0.5

# --- STRATEGY: FILLS ---
# A paper trade is only as honest as its entry price. The last trade on the
# chart is not a price anyone can buy at: a buyer pays the ask and a seller
# gets the bid, and on a small stock straight after news the gap between the
# two can be several percent. Nor is a last trade from before the story broke
# - a takeover bid announced at 16:27 doesn't move a price last printed at
# 16:12. Both used to go into the ledger as if they had been fills. See
# fills.py; signals refused here are followed as skipped trades like every
# other refusal.
#
# Widest bid-ask spread, as a fraction of the mid price, a trade may be
# opened across. Past this the spread alone eats most of a typical target.
ENTRY_MAX_SPREAD_PCT = 0.015

# Oldest the last trade may be when a position opens, in minutes, on top of
# the delay Yahoo reports for that exchange (15-20 minutes on most of Europe,
# none on US listings). The price must also postdate the article: a price
# that hasn't seen the story yet is not one the story's trade could get.
ENTRY_MAX_PRICE_AGE_MIN = 10

# Most positions open at once. Also a memory guard for the 1GB VM: every
# open position is priced on every watch check (see price_lookup.MAX_BATCH).
MAX_OPEN_POSITIONS = 20

# Signals the entry rules turned down are followed as if they had been traded
# (data/shadow_trades.json, see shadow_trades.py) - the only way to tell
# whether a rule is keeping the app out of losers or out of winners. At most
# this many are followed at once; they are priced alongside the real
# positions on every watch check, so this is a memory bound too.
MAX_SHADOW_POSITIONS = 20

# A tighter stop loss followed alongside the live one, on the same positions
# (tight_stop.py, issue #10): each position gets a twin run through the same
# exits with its stop capped at this instead of STOP_LOSS_PCT, the first-day
# multiplier applied on top as live. Only reported (paper_report.py, the
# Paper view) - the live STOP_LOSS_PCT is not affected. 0 turns it off.
TIGHT_STOP_PCT = 0.03

# --- SHORT SELLING ---
# Whether negative news on a stock you don't own opens a SHORT position
# (sell a CFD short, buy it back on the cover signal) and records it in the
# paper-trading ledger. Off suits anyone who doesn't use CFDs or shorting.
ALLOW_SHORTS = True

# Whether short setups - and the cover signals of short positions - are
# pushed to your phone. Independent of ALLOW_SHORTS: on while shorts are not
# traded still tells you about the setup (marked as not tracked); off keeps
# them out of your notifications but still paper-trades them if allowed.
# Negative news about a stock you own is a risk warning, not a short setup,
# and is always notified.
NOTIFY_SHORTS = True

# Shorts carry costs longs don't (borrow/financing) and fight the market's
# long-run upward drift, so this can ask for a stronger signal than longs
# need. CRITICAL until strategy v12, when the short signals looked good enough
# to trade the HIGH ones as well. A short refused for it is followed as a
# skipped trade (rule 'short_impact').
SHORT_MIN_IMPACT = "HIGH"

# No shorts on a stock under this price, in rough dollars (costs.approx_usd):
# cheap stocks are hard to borrow and spike hardest against a short. Rule
# 'short_price', followed as a skipped trade. 0 turns it off; a price or
# currency that isn't known doesn't count against a stock.
SHORT_MIN_PRICE_USD = 5.0

# --- REDDIT SOURCES ---
# Whether subreddits added as custom sources are polled at all. Off by
# default since 2026-11-17, when Reddit started answering every subreddit
# feed with 404 from the VM's address (issue #7) - there is no OAuth app to
# fall back on. The sources stay in the list; turning this on (dashboard
# Settings, or "REDDIT_ENABLED": true in data/settings.json) polls them again
# on the next scan, and a subreddit that keeps failing is reported once and
# then muted.
REDDIT_ENABLED = False
# Subreddits added as custom sources are read through Reddit's public feeds,
# which allow only about one request a minute (see reddit_source.py). A post
# waits REDDIT_COMMENT_DELAY_MIN minutes for comments to arrive and is then
# analysed once, together with its top REDDIT_COMMENTS_PER_POST comments.
# 0 comments analyses each post as soon as it is seen - faster, but the post
# alone, with nothing to show how other traders read it.
REDDIT_COMMENTS_PER_POST = 10
REDDIT_COMMENT_DELAY_MIN = 30

# Whether an alert raised by a Reddit post may open a position - or close one
# by contradicting it. Off: Reddit posts notify you but never trade. They are
# retail opinion rather than reporting, and cheap to pump.
REDDIT_CAN_TRADE = False

# How often each subreddit's newest posts are polled, in minutes, and the
# oldest a post may be when first seen and still be worth analysing.
REDDIT_POLL_MINUTES = 10
REDDIT_MAX_POST_AGE_HOURS = 6

# --- NOTIFICATION SETTINGS ---
# Ntfy.sh topic name.
#
# On the free ntfy server a topic is a PUBLIC channel: anyone who knows or
# guesses the name can read every alert you send. The name is the only thing
# keeping it private, so it must be long and random.
#
# Set your real topic in data/settings.json (via Settings in the app). That
# file is gitignored; this file is not, so never put your real topic here -
# it would be published with the code.
#
# Empty on purpose: phone notifications stay off until you choose a topic.
# A shipped default would be a shared public channel - every user who never
# changed it would be publishing their alerts to the same place, and reading
# everyone else's.
NTFY_TOPIC = ""

# --- ALERT SENSITIVITY ---
# Impact ratings the analysers produce, weakest first. The order is what
# makes MIN_IMPACT a threshold rather than a list.
IMPACT_LEVELS = ["LOW", "MEDIUM", "HIGH", "CRITICAL"]

# The weakest impact rating that still raises an alert. Anything below it is
# analysed and logged, but neither notified nor traded on paper.
#
#   CRITICAL  15%+ expected move, game changer. A handful a month.
#   HIGH      5-15%, a significant event. The default.
#   MEDIUM    2-5%, standard news. Many more alerts, much more noise.
#   LOW       everything the analyser did not reject outright.
#
# Lowering this does not make the app smarter - it makes it louder. The
# analyser's confidence is weakest exactly where the ratings are lowest, so
# MEDIUM and below carry a far higher share of misreads. Worth trying only
# once the paper record at HIGH has enough trades to compare against.
#
# Set from the sensitivity slider in the app; both surfaces persist it to
# data/settings.json and apply it live, with no restart.
MIN_IMPACT = "HIGH"


def queued_skip_event_types():
    """QUEUED_SKIP_EVENT_TYPES as a set of upper-cased event types."""
    return {part.strip().upper() for part in str(QUEUED_SKIP_EVENT_TYPES or "").split(",")
            if part.strip()}


def allowed_markets():
    """ALLOWED_MARKETS as a set of market keys, upper-cased; empty for all."""
    return {part.strip().upper() for part in str(ALLOWED_MARKETS or "").split(",") if part.strip()}


def impact_rank(level):
    """Position of an impact rating in IMPACT_LEVELS, or -1 if unknown.

    An unrecognised rating (a model inventing its own wording, say) ranks
    below everything, so it is filtered out rather than treated as important.
    """
    try:
        return IMPACT_LEVELS.index((level or "").upper())
    except ValueError:
        return -1


def impact_passes(level):
    """Whether `level` is strong enough to alert on, per MIN_IMPACT.

    Read through this rather than comparing against a captured constant:
    the slider rewrites MIN_IMPACT on this module, so anything holding an
    old copy would keep filtering at the previous setting until a restart.
    """
    return impact_rank(level) >= impact_rank(MIN_IMPACT)


# Master switch for phone notifications.
#
# Separate from NTFY_TOPIC on purpose: this mutes alerts without making you
# clear (and later retype) the topic, so silencing the app overnight or while
# testing does not risk losing it. The app still scans, analyses, opens and
# closes watches, and records paper trades while muted - only the push to
# ntfy.sh is suppressed. Alerts still appear in the Alerts tab and the log.
#
# Toggled live from the sidebar switch (desktop) or the header toggle (web
# dashboard); both persist the choice to data/settings.json and take effect
# immediately, with no restart.
NOTIFICATIONS_ENABLED = True

# Whether to mark alerts about stocks you own with an "[OWNED]" tag in the
# notification itself.
#
# Off by default: the tag would tell anyone reading the public topic which
# stocks you actually hold. The app still shows an "Owned" badge on the
# Alerts tab, which stays on this machine.
NOTIFY_OWNERSHIP = False

# --- DASHBOARD LOGIN (server.py only) ---
# HTTP Basic Auth for the web dashboard. gui.py ignores these - they only
# gate server.py, which is meant to run 24/7 on a remote machine reachable
# over Tailscale (see DEPLOY.md). Tailscale already keeps the port off the
# public internet; this is a second layer so a compromised Tailscale peer -
# or anyone else on the tailnet - still needs a password.
#
# Empty on purpose: set both in data/settings.json (via Settings, or by
# hand) before running server.py anywhere reachable by more than just you.
# Leaving DASHBOARD_PASSWORD empty disables the login prompt entirely.
DASHBOARD_USERNAME = ""
DASHBOARD_PASSWORD = ""

# --- DYNAMIC SETTINGS LOADING ---
import json
SETTINGS_FILE = "data/settings.json"

# Which keys data/settings.json may override, and how to coerce each one.
# Anything not listed here is ignored on load and refused by save_settings,
# so a typo in the file (or a stray key posted to the dashboard) can never
# shadow an unrelated module global.
_STR = lambda v: str(v)
def _BOOL(v):
    """bool("false") is True - a hand-edited file can hold strings."""
    if isinstance(v, str):
        s = v.strip().lower()
        if s in ("true", "yes", "on", "1"):
            return True
        if s in ("false", "no", "off", "0", ""):
            return False
        raise ValueError(f"not a yes/no value: {v!r}")
    return bool(v)



_INT = lambda v: int(v)
_FLOAT = lambda v: float(v)
_IMPACT = lambda v: str(v).upper() if str(v).upper() in IMPACT_LEVELS else MIN_IMPACT
_SHORT_IMPACT = lambda v: str(v).upper() if str(v).upper() in IMPACT_LEVELS else "HIGH"


def _CURRENCY(v):
    """A three-letter currency code, "eur" -> "EUR"."""
    code = str(v).strip().upper()
    if len(code) != 3 or not code.isalpha():
        raise ValueError(f"not a currency code: {v!r}")
    return code


def _DATE(v):
    """An ISO date, or date and time, kept as text; "" for none."""
    text = str(v or "").strip()
    if text:
        datetime.datetime.fromisoformat(text)  # raises ValueError
    return text


def _split_models(value):
    """Split a model list - "a, b", one per line, or a JSON array - into
    names, trimmed, with blanks and repeats dropped."""
    parts = value if isinstance(value, (list, tuple)) else str(value).replace("\n", ",").split(",")
    models = []
    for part in parts:
        name = str(part).strip()
        if name and name not in models:
            models.append(name)
    return models


def _MODELS(value):
    """A model priority list, stored as one "a, b" string."""
    models = _split_models(value)
    if not models:
        raise ValueError("at least one model name is needed")
    return ", ".join(models)


USER_SETTINGS = {
    "SCAN_EUROPE": _BOOL,
    "SCAN_PRESS_RELEASES": _BOOL,
    "WIRE_LISTED_ONLY": _BOOL,
    "CLOUD_HEADLINE_TRIAGE": _BOOL,
    "CLOUD_TRIAGE_AUDIT_PCT": _FLOAT,
    "SCAN_TAKEOVER_SCOOPS": _BOOL,
    "ALLOWED_MARKETS": _STR,
    "TRADE_OTHER_EXCHANGES": _BOOL,
    "MIN_MARKET_CAP_USD": _FLOAT,
    "MIN_DAILY_TURNOVER_USD": _FLOAT,
    "SEC_USER_AGENT": _STR,
    "NTFY_TOPIC": _STR,
    "NOTIFICATIONS_ENABLED": _BOOL,
    "NOTIFY_OWNERSHIP": _BOOL,
    "MIN_IMPACT": _IMPACT,
    "STOP_LOSS_PCT": _FLOAT,
    "STOP_ATR_MULT": _FLOAT,
    "LET_WINNERS_RUN": _BOOL,
    "TAKE_HALF_AT_TARGET": _BOOL,
    "WEEKLY_REVIEW": _BOOL,
    "PANEL_MODE": lambda v: "off" if str(v).strip().lower() == "off" else "shadow",
    "EXITS_REGULAR_HOURS_ONLY": _BOOL,
    "ENTRY_MAX_SPREAD_PCT": _FLOAT,
    "ENTRY_MAX_PRICE_AGE_MIN": _FLOAT,
    "MIN_CONFIDENCE": _INT,
    "REPORTED_MOVE_MAX_PCT": _FLOAT,
    "MERGER_ARB": _BOOL,
    "ENTRY_MIN_ATR_PCT": _FLOAT,
    "ENTRY_MAX_ATR_PCT": _FLOAT,
    "ENTRY_DELAY_AFTER_OPEN_MIN": _INT,
    "ENTRY_WAIT_FOR_SESSION": _BOOL,
    "QUEUED_SKIP_EVENT_TYPES": _STR,
    "FIRST_DAY_STOP_MULT": _FLOAT,
    "TIGHT_STOP_PCT": _FLOAT,
    "SKIP_INTRADAY": _BOOL,
    "INTRADAY_IN_BAND_AS_DAYS": _BOOL,
    "MAX_OPEN_POSITIONS": _INT,
    "ALLOW_SHORTS": _BOOL,
    "NOTIFY_SHORTS": _BOOL,
    "SHORT_MIN_IMPACT": _SHORT_IMPACT,
    "SHORT_MIN_PRICE_USD": _FLOAT,
    "REDDIT_ENABLED": _BOOL,
    "REDDIT_COMMENTS_PER_POST": _INT,
    "REDDIT_COMMENT_DELAY_MIN": _INT,
    "REDDIT_CAN_TRADE": _BOOL,
    "USE_LOCAL_LLM": _BOOL,
    "LOCAL_MODEL_NAME": _STR,
    "OLLAMA_NUM_THREADS": _INT,
    "OLLAMA_NUM_CTX": _INT,
    "OLLAMA_URL": _STR,
    "USE_CLOUD_AI": _BOOL,
    "CLOUD_AI_PROVIDER": _STR,
    "CLOUD_AI_MODEL": _MODELS,
    "CLOUD_AI_API_KEY": _STR,
    "CLOUD_AI_BASE_URL": _STR,
    "DASHBOARD_USERNAME": _STR,
    "DASHBOARD_PASSWORD": _STR,
    "PAPER_TRADING": _BOOL,
    "PAPER_COST_PCT": _FLOAT,
    "PAPER_BUDGET": _FLOAT,
    "PAPER_RISK_PCT": _FLOAT,
    "PAPER_MAX_POSITION_PCT": _FLOAT,
    "PAPER_MAX_RISK_PCT": _FLOAT,
    "PAPER_ACCOUNT_SINCE": _DATE,
    "PAPER_HOME_CURRENCY": _CURRENCY,
    "PAPER_FEE_PER_ORDER": _FLOAT,
    "PAPER_FX_FEE_PCT": _FLOAT,
    "PAPER_MAX_FEE_PCT": _FLOAT,
    "IBKR_ENABLED": _BOOL,
    "IBKR_HOST": _STR,
    "IBKR_PORT": _INT,
    "IBKR_CLIENT_ID": _INT,
    "IBKR_ACCOUNT": _STR,
}

# Settings whose value must not be emptied by a blank entry: a blank model
# name or thread count in the dialog means "leave the default", not "none".
_KEEP_DEFAULT_IF_BLANK = {"LOCAL_MODEL_NAME", "OLLAMA_NUM_THREADS", "OLLAMA_NUM_CTX",
                          "OLLAMA_URL", "CLOUD_AI_PROVIDER", "CLOUD_AI_MODEL",
                          "IBKR_HOST", "IBKR_PORT", "IBKR_CLIENT_ID", "PAPER_HOME_CURRENCY"}

# The shipped defaults, captured before the file is applied, so a key that
# is later removed from the file (or blanked) falls back to them.
_DEFAULTS = {key: globals()[key] for key in USER_SETTINGS}


def _read_settings_file():
    if not os.path.exists(SETTINGS_FILE):
        return {}
    try:
        with open(SETTINGS_FILE, 'r', encoding='utf-8') as f:
            loaded = json.load(f)
        return loaded if isinstance(loaded, dict) else {}
    except (ValueError, OSError) as e:
        print(f"Error loading {SETTINGS_FILE}: {e}")
        return {}


def reload_from_disk(verbose=True):
    """(Re)apply data/settings.json on top of the shipped defaults.

    Runs once at import, and again when the dashboard's "Reload config"
    asks for files edited by hand to be picked up. Every key starts from its
    default, so deleting a line from the file reverts that setting too.
    """
    user_settings = _read_settings_file()
    for key, coerce in USER_SETTINGS.items():
        value = _DEFAULTS[key]
        if key in user_settings:
            raw = user_settings[key]
            blank = raw is None or (isinstance(raw, str) and not raw.strip())
            if not (blank and key in _KEEP_DEFAULT_IF_BLANK):
                try:
                    value = coerce(raw)
                except (TypeError, ValueError):
                    print(f"Ignoring invalid {key} in {SETTINGS_FILE}: {raw!r}")
        globals()[key] = value
    if verbose and user_settings:
        # Never log the API key or the topic itself: the topic is the only
        # thing keeping a public ntfy channel private, and stdout is journald
        # on the VM.
        print(f"Loaded custom settings: Topic={'set' if NTFY_TOPIC else 'none'}, "
              f"Model={LOCAL_MODEL_NAME}, "
              f"CloudAI={'on (' + CLOUD_AI_PROVIDER + '/' + CLOUD_AI_MODEL + ')' if USE_CLOUD_AI else 'off'}")


reload_from_disk()


def save_settings(values):
    """Persist several settings to data/settings.json and apply them live.

    Merges into the existing file rather than replacing it: a fresh dict
    would drop every setting the caller did not pass, silently reverting
    things like the ntfy topic or the API key to their defaults.

    Updating the module globals too is what makes a live change work - code
    that reads config.<KEY> after this call sees the new value without a
    restart. Returns the applied {key: value}.
    """
    applied = {}
    for key, raw in values.items():
        if key not in USER_SETTINGS:
            raise KeyError(f"unknown setting {key}")
        applied[key] = USER_SETTINGS[key](raw)

    existing = _read_settings_file()
    existing.update(applied)
    os.makedirs(os.path.dirname(SETTINGS_FILE) or '.', exist_ok=True)
    with open(SETTINGS_FILE, 'w', encoding='utf-8') as f:
        json.dump(existing, f, indent=4)

    globals().update(applied)
    return applied


def save_setting(key, value):
    """Persist one setting (see save_settings)."""
    return save_settings({key: value})[key]


def cloud_models():
    """CLOUD_AI_MODEL as a list, most preferred first. Read live, like the
    other settings, so a saved change applies when the engine is rebuilt."""
    return _split_models(CLOUD_AI_MODEL)
