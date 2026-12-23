# AI / Analysis Engines

Three interchangeable engines analyze each article. `main.py:
StockAppBackend.__init__` picks exactly one at startup, in this priority
order (see `config.py`):

```
USE_CLOUD_AI = True   -> CloudAnalyzer  (cloud_analyzer.py)
USE_LOCAL_LLM = True  -> MarketAnalyzer (analyzer.py, talks to Ollama)
(both False)           -> KeywordAnalyzer (keyword_analyzer.py, offline)
```

All three implement the same interface -
`analyze_article(company, article, market_is_open, portfolio_tickers) ->
dict | None` - and are judged against the identical output contract, so
swapping engines never changes what counts as "relevant" or "CRITICAL"
purely because of a different code path.

`None` means the article was judged and isn't relevant (or had no text to
judge). An engine that produced no verdict at all - API error, Ollama
unreachable, a reply that isn't JSON - raises
`llm_prompts.AnalysisUnavailable` instead (the keyword engine never does).
`main.py` then leaves the article off the processed-URL list so the next
scan retries it (at most `MAX_ANALYSIS_ATTEMPTS` = 3 times), and holds
back the rest of that scan's articles, so an outage costs one log line a
minute rather than one per article. Before this, a failure looked exactly
like "not relevant": the article was marked processed and never looked at
again, which is how a Routera outage on 2026-09-11 silently dropped every
article that arrived while it lasted.

## The shared prompt contract (`llm_prompts.py`)

Both LLM-based engines (local and cloud) send the exact same prompt,
built by `build_market_prompt()`. It's a single-pass conditional prompt:
the model returns `{"is_relevant": false}` and stops immediately for
noise, or a full structured object for real news:

```json
{
  "is_relevant": true,
  "reasoning": "step-by-step logic",
  "target_company": "...", "ticker": "...",
  "sentiment": "POSITIVE|NEGATIVE|NEUTRAL",
  "impact": "LOW|MEDIUM|HIGH|CRITICAL",
  "expected_move_pct": 6.5,
  "confidence": 0-100,
  "is_new_information": true,
  "is_company_specific": true,
  "value_is_capped": false,
  "event_type": "M&A|EARNINGS|GUIDANCE|CLINICAL|REGULATORY|CONTRACT|OFFERING|LEGAL|MANAGEMENT|ANALYST|PRODUCT|RESTRUCTURING|MACRO|OTHER",
  "reported_move_pct": null,
  "explanation": "...",
  "prediction": "GAP UP|GAP DOWN|RALLY|DROP|FLAT",
  "horizon": "INTRADAY|DAYS|WEEKS"
}
```

`confidence`, `is_new_information` and `is_company_specific` gate the
alert in `main.py:_alert_skip_reasons` (below `MIN_CONFIDENCE`, or either
flag explicitly `false`, drops it). A field the engine leaves out never
counts against an alert - the keyword engine has none of them.
`expected_move_pct` feeds `strategy.plan_trade` (the reward/risk check and
the target), and `value_is_capped` its `capped` rule (a cash takeover's
target is pinned to the offer price - nothing left to ride). The prompt
also gets the article's publish time and a calibration paragraph ("most
news moves a large-cap < 2%").

`event_type` (normalised by `strategy.parse_event_type`) and
`reported_move_pct` (the move the article says already happened, combined
with `strategy.headline_move_pct`'s regex) arrived with prompt `p2` (Oct
2026): the first is what results are split by (C9), the second feeds the
`reported` entry rule. The prompt also now says a reported move or dramatic
wording is not a CRITICAL catalyst. **`llm_prompts.PROMPT_VERSION`** is
recorded on every trade with the `model` of the fallback list that answered
(set by the engine on its reply) - bump it with any prompt change.

An article with no text at all - no scraped body and no feed summary -
is analysed on its headline alone, with `HEADLINE_ONLY` in place of the
text telling the model so. That is every Investing.com story (its feed has
no summaries and its pages 403 the scraper) and some Seeking Alpha ones.
Until Sep 2026 `build_market_prompt` returned None for these, which
`main.py` takes as "not relevant" and marks processed: they were thrown
away unread. Only an article without even a headline is skipped.

### No trade-confirmation call

Until strategy v3 a second call (`build_trade_prompt` / `confirm_trade`,
switch `AI_TRADE_CONFIRM`) re-read the article with the live price context
and could veto a trade. It was removed. The price rules in
`strategy.plan_trade` now do that job - a move against the news, a move
already spent, the market's own move - deterministically, and each rule
can be judged from its skipped trades (`shadow_trades.py`). For X and
Reddit a second read of the same text couldn't verify a rumour anyway;
those need the price to confirm the story instead. The one judgement the
rules can't make, news that caps the price, is the screen's
`value_is_capped` field - no extra call. An `AI_TRADE_CONFIRM` left in an
old `data/settings.json` is ignored.

`horizon` feeds `watch_manager.py`'s sell-signal expiry window - see
`portfolio_and_notifications.md`. `parse_json_response()` tolerates a
``` ```json ``` fence some models wrap responses in.

**KeywordAnalyzer does NOT use this prompt** - it's a from-scratch
salience-weighted regex scorer (see `data_sources.md` for its algorithm),
returning the same shape but computed from `data/keywords.json` weights
instead of model reasoning.

## Screener (removed), agent panel, weekly reviewer (Oct 2026; issues #11, #12)

- **Screener - removed (Nov 2026, issue #11).** The keyword engine's
  relevance test ran in shadow in front of the model (`SCREENER_MODE`) and
  had it backwards: of 36 trades with a verdict, the 23 it would have passed
  made -2.49% each (26% won), the 13 it would have dropped +0.57% (54%
  won). `SCREENER_MODE`, `main._screen` and its `stats.json` counters are
  gone; `keyword_analyzer.py` stays as the "Keyword" analysis engine. Trades
  from that period still carry `screened_out`, and `paper_report.py` shows
  their split ("By screener verdict (removed, old trades)") from those
  records alone. A small-model "is this a company event?" pass was not
  built: it would add a model call per article.
- **Agent panel** (`panel.py`, `PANEL_MODE`, default `shadow`): for every
  alert that reaches the price check, three short calls - "priced-in"
  skeptic (gets the price context the screening prompt never sees, may
  veto), event specialist (per-`event_type` prompt), historian (base rates
  from the ledger) - each on its own model of `CLOUD_AI_MODEL`'s list (2
  tried at most). A fixed rule gives the panel's call: TRADE when the
  skeptic votes TRADE without a veto and at least `PANEL_MIN_AGREE` (2) of
  the 3 agree. Runs on a worker thread as background work (yields the call
  slot to the scan loop, `PANEL_DEADLINE` 240s per alert), writes
  `data/panel_votes.json` (newest 1000), changes no trade. `paper_report.py`
  scores each agent: average result when it said TRADE vs PASS.
  - Nov 2026 (#12): the catalyst analyst and the devil's advocate were
    dropped. Over 272 alerts with a result the devil never voted TRADE and
    the catalyst's TRADEs (-4.10%) did worse than its PASSes (-3.37%); the
    skeptic separated best (-2.85% vs -4.45%). The old rule was 3 of 4 with
    no veto. Old records still hold catalyst/devil votes and are still
    scored; "panel rule" in the report is the *current* rule applied to
    every record's votes, so it re-scores the old records too.
  - Step 3 (switching the panel live) waits until the trimmed panel's
    TRADEs show a positive expectancy over ~30 trades.

## Cloud call limits (Nov 2026; issue #6)

On 2026-11-15 the service stalled on every start for ~5.5 hours (10
watchdog restarts), most likely because the provider hung: one article
could cost 4 models x 2 attempts x 3 SDK tries x 120s. Now
(`cloud_providers.py`, `cloud_analyzer.py`):

- `max_retries=0` (`MAX_RETRIES`) on the openai/anthropic clients; the
  fallback list and `MODEL_ATTEMPTS` are the retry. The panel and the
  weekly review go through `cloud_providers.complete_retrying()`: one more
  call to the same model (`SAME_MODEL_RETRIES`, after `RETRY_PAUSE` 2s),
  only after a transient failure (timeout, connection, rate limit, 408/409/
  429/5xx - not a bad key or other 4xx), and only while the thread's budget
  leaves room for it. The panel's budget is `PANEL_DEADLINE` (240s per
  alert); the weekly review now runs within `weekly_review.REVIEW_DEADLINE`
  (600s) as background work too, giving way to the scan loop.
- `ARTICLE_DEADLINE` (300s): every call for one article - attempts,
  fallbacks and waits for the call slot - fits in it; after that the
  article fails like any other (retried at a later pass). Each request's
  timeout is cut to the budget left; no call starts with under
  `MIN_CALL_SECONDS` (10s) left. Set per thread with
  `cloud_providers.budget()`.
- `_CALL_LOCK` is a gate, not a plain lock: one request in flight, waits
  bounded by the caller's budget, and background calls (the panel) don't
  take the slot while the scan loop is waiting, so the panel delays an
  article by one call at most.
- Cloud AI errors (never prompts or replies) also go to stdout, so to
  journald: once per model and kind of error per 10 minutes
  (`ERROR_PRINT_INTERVAL`). `journalctl -u <service> | grep "Cloud AI"`.
- **Weekly reviewer** (`weekly_review.py`, `WEEKLY_REVIEW`): at the weekend,
  once a week, one call with the ledger's breakdowns, the skipped trades by
  rule and the panel scores; writes proposed rule changes to
  `data/reviews/review-<date>.md` and notifies. Nothing is applied. The
  prompt shows each strategy version on its own (newest first, with median
  and the average without the 3 best trades) and the last 14 days, and tells
  the model to judge the running version: the Nov 7 review called the
  pooled +2.24% "encouraging" while v9 stood at -2.6% over 14 trades.
  `py weekly_review.py` writes one now. Its outcome goes to stdout
  (journald) as one line - `Weekly review written: ...`, `Weekly review
  no model answered - ...` or `Weekly review failed: <error> - ...` - and
  a failure notifies too (issue #9: the Nov 21 review was missing with
  nothing in journald). After a failure it waits `RETRY_AFTER` (3 h) and
  tries `MAX_ATTEMPTS` (4) times a weekend at most, counted in
  `data/reviews/failures.json` so a restart doesn't reset them. The weekend
  is the New York one (as `main.is_weekend()` sees it), so Sunday evening
  New York time - already Monday in UTC - still counts against the same
  weekend. If that file can't be written, the count is kept in memory
  (until a restart) and the write error is printed once.

## Engine 1: Local (`analyzer.py` + `ollama_manager.py`)

Talks to a local Ollama server (`OLLAMA_URL`, default
`http://localhost:11434/api/generate`, model `LOCAL_MODEL_NAME`).
`ollama_manager.py` auto-starts `ollama serve` if not already running -
**this uses a Windows `tasklist` check, so it's desktop-only**. Never
worked, and was never meant to, on the Linux VM - that's exactly why
`USE_CLOUD_AI` exists as the server-appropriate path.

## Engine 2: Cloud (`cloud_analyzer.py` + `cloud_providers.py`)

`CloudAnalyzer.__init__` builds a `BaseCloudProvider` subclass from the
`PROVIDERS` registry in `cloud_providers.py`, keyed by `CLOUD_AI_PROVIDER`:

| Key | Class | Notes |
|---|---|---|
| `anthropic` | `AnthropicProvider` | Official `anthropic` SDK, direct |
| `openai` | `OpenAIProvider` | Official `openai` SDK; also covers any OpenAI-compatible host via `CLOUD_AI_BASE_URL` |
| `openrouter` | `OpenRouterProvider` | `OpenAIProvider` with a defaulted base URL |
| `routera` | `RouteraProvider` | See below - not a simple `OpenAIProvider` subclass |

If `CLOUD_AI_API_KEY` is empty, `CloudAnalyzer.provider` stays `None` (the
constructor warns once) and `analyze_article` raises `AnalysisUnavailable`,
so each scan logs one failure and the article is retried like any other
engine failure (see above).

### Model fallback

`CLOUD_AI_MODEL` may be a comma-separated list, most preferred first
(`config.cloud_models()` parses it; the dashboard edits it one per line).
`CloudAnalyzer` builds one provider per model - same `CLOUD_AI_PROVIDER`,
key and base URL - and `_ask_models()` sends each article's full prompt
down the list until one returns parseable JSON. A
model whose call fails outright is retried once (`MODEL_ATTEMPTS` = 2)
before the request moves to the next model - hosted APIs fail transiently,
and a retry is cheaper than sending the whole scan to a pricier fallback.
A call that came back is already paid for, so it is never repeated: a
reply that merely isn't JSON moves that one request straight on. No model
is benched for a passing error - every request starts again at the preferred
model, so one doesn't cost a fallback's tokens for the next 5 minutes. The
exception (Dec 2026) is a model the provider doesn't have, a 404
`model_not_found`: it is skipped for 24 hours (`cloud_providers.usable`, in
memory on the provider object, so a restart or a saved setting tries it
again), said once on stdout, by the scan, the triage, the panel and the
weekly review alike. The last remaining model is always called. `AnalysisUnavailable` is raised only when every model has
failed. Mind the price of what you list second: it runs whenever the
first model fails twice in a row.

### Headline triage (`CLOUD_HEADLINE_TRIAGE`, on; Dec 2026)

Before the full prompt (~2,000-2,800 tokens), `CloudAnalyzer._triage` asks
the first (usable) model of the list a short question - `llm_prompts.
build_triage_prompt`: the headline and up to 400 characters of the feed's
summary, never the scraped page, ~500 tokens - whether the item could be a
stock-moving event. Only `{"relevant": false}` stops the article (logged as
"Headline triage: ... skipped", counted as skipped like any irrelevant
article); a yes, an unparsable reply or a failed call all go on to the full
prompt, so an outage costs nothing extra but one call. One call, not
retried, no fallback models, inside the same `ARTICLE_DEADLINE`. Reddit
posts skip it (their titles say little). Why: 98% of the articles the full
prompt read up to Dec 2026 came back "not relevant".

An analysis that came through the triage carries `prompt_version`
`"p2+t1"` (`PROMPT_VERSION` + `TRIAGE_VERSION`), so `paper_report`'s
by-prompt split shows whether the triage passes over stories that used to
trade. Bump `TRIAGE_VERSION` with any change to `TRIAGE_INSTRUCTIONS`.

Every article the triage turns away is counted (`stats.json`
`triaged_out`) and recorded in `data/triage_skips.json` (`triage_log.py`,
newest 500). A share of them, `CLOUD_TRIAGE_AUDIT_PCT` (5%), gets the full
analysis anyway: its record carries that verdict, and if it is news it is
acted on like any other article, with `prompt_version` `"p2+t1a"`.
`paper_report.py` ends with the count of audited articles the full analysis
called relevant at an alerting impact - stories the triage loses. A few
weeks of that says whether to keep it, loosen it or turn it off.

### Routera specifics - **read this before changing the model**

Routera (`https://www.routera.one`) is a one-key-many-models router:
`CLOUD_AI_MODEL` is `"<vendor>/<model>"`, e.g. `"openai/gpt-5.6-luna"` or
`"anthropic/claude-opus-5"` - or a priority list of them (see "Model
fallback" above). One list may mix vendors: each model gets its own
Routera dispatch below.

**Routera exposes two different wire formats depending on the vendor
prefix**, confirmed against their docs and hit as a real bug during setup:

- Everything except `anthropic/*` -> OpenAI-compatible `chat.completions`
  at `https://api.routera.one/v1`
- `anthropic/*` models -> Anthropic's native Messages format at
  `https://api.routera.one` (root - the `anthropic` SDK appends
  `/v1/messages` itself)

Sending an `anthropic/*` model to the OpenAI-style endpoint fails with
`400 anthropic_requires_messages`. `RouteraProvider.complete()` dispatches
on the model prefix and builds either an internal `AnthropicProvider` or
`OpenAIProvider` lazily to handle this - if you ever see that 400, this is
why, and it means the dispatch logic broke, not that Routera changed
anything.

**Current model: `openai/gpt-5.6-luna`.** Chosen deliberately - it's the
cheapest model in Routera's catalog (0.04x credit multiplier, i.e. real
tokens consumed are ~25x the credits drawn), which matters because this
app calls the model on every scanned article continuously. Verified live
against the app's actual prompt: clean JSON every time, sound
proportionate reasoning (e.g. correctly picked HIGH not CRITICAL for a
Tesla guidance cut). 400K context, native JSON mode, supports reasoning.

Check remaining Routera balance (credits, not raw tokens):
```bash
curl "https://api.routera.one/v1/balance" -H "Authorization: Bearer $ROUTERA_KEY"
```

**A model that looked free but wasn't**: `google/gemma-4-31b-it` (the
original choice) sits behind Routera's "Free plan," which is disabled
service-wide due to abuse and returns `403 insufficient_plan` regardless
of purchased token balance. That's Routera account-side, not this app's
bug - don't spend time debugging the app if you see that error, just pick
a different (non-free-plan) model.

**`403 INSUFFICIENT_BALANCE` with a healthy balance** (2026-09-11): every
`openai/gpt-5.6-*` model returned `{"code":"INSUFFICIENT_BALANCE",
"message":"Insufficient account balance"}` on both `/v1/chat/completions`
and `/v1/responses`, while `/v1/balance` showed ~12M tokens and
`xai/grok-4.6` worked on the same key - Routera's upstream, not the
account. Routera's status page stayed green throughout. To tell the two
apart, send a 5-token request to the model and to one other vendor's model
with the same key; `GET /v1/usage` shows per-model multipliers and failure
counts.

## Engine 3: Keyword (offline, `keyword_analyzer.py`)

No model, no API key, no network call - a salience-weighted regex scorer
over `data/keywords.json` (~230 phrases with hand-tuned weights, e.g.
`"bankruptcy": -10`, `"fda approval": 9`). Full algorithm detail (field
weights, negation handling, diminishing returns on repeats, relevance
gating, ticker/company-name extraction heuristics) is documented in the
module's own docstrings/comments - it's dense but self-contained, read the
file directly if you're tuning scoring rather than duplicating it here.
Key numbers worth knowing without opening the file: `SENTIMENT_THRESHOLD
= 8.0`, `IMPACT_HIGH = 18.0`, `IMPACT_CRITICAL = 32.0`, headline matches
weighted 3x vs. 1x for body text.

This is the fallback with zero cost and zero external dependency - useful
for testing the pipeline, or as a last resort if both AI paths are
unavailable/unaffordable.

## Live testing note

There's no automated test suite for prompt/engine changes. The pattern
used during setup: instantiate the provider directly, call `.complete()`
with a realistic prompt built via `build_market_prompt()` using a real or
representative article, and inspect the raw response before trusting
`parse_json_response()`'s output. Worth doing after any model or prompt
change - a syntactically valid but semantically wrong response won't throw
anywhere, it'll just silently produce a bad or missing alert.
