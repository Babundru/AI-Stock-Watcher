# Data Sources & Collection

Everything here lives in `news_collector.py`, `source_manager.py`, plus
the keyword-scoring side (`keyword_analyzer.py` + `keyword_manager.py` -
also covered here since "what counts as a signal" and "where articles
come from" are the two halves of the same discovery pipeline).

## Two independent article streams, per scan cycle

1. **Global market scan** (`fetch_general_market_news`, only when
   `GLOBAL_SCAN=True`, the default): polls the hardcoded RSS feeds in
   parallel (`NewsCollector.MARKET_RSS_FEEDS`), takes the newest
   `MAX_ARTICLES_PER_SCAN` (24) a round at a time across feeds, and *only
   then* scrapes full article text for those (scraping happens after the
   cap specifically so the app never pays for full-page fetches on articles
   that get discarded anyway). The feeds:
   - `US_RSS_FEEDS` - CNBC, MarketWatch, Seeking Alpha market news,
     Investing.com. Yahoo Finance (404 since 2026-10-06) was dropped in Oct
     2026. Investing.com was dropped with it and restored in strategy v11
     (Dec 2026): the VM's ledger showed its 25 trades averaging +4.7%, with
     all four big winners (takeover scoops it relays from Reuters), while
     the sources that replaced it averaged about -1.5%.
   - `TAKEOVER_SCOOP_FEEDS` (`SCAN_TAKEOVER_SCOOPS`, on, Dec 2026) - a
     Google News search feed for deal talks ("in talks to acquire",
     "takeover approach", "exploring a sale", ...) from the last day: the
     Reuters/Bloomberg/WSJ scoops that come before any announcement. A
     handful of items a day. Its titles lose their " - <publisher>" suffix
     (`_clean_title`), so the same story from another feed is one story.
   - Investing.com and Google News links are never scraped
     (`NO_SCRAPE_HOSTS`): Investing's pages 403 the VM and a Google News
     link is a redirect page. Their stories are judged on headline and
     feed summary.
   - `PRESS_RELEASE_FEEDS` (`SCAN_PRESS_RELEASES`, on) - PR Newswire,
     GlobeNewswire, Business Wire: the companies' own announcements, ahead
     of the reporting. The law firms' class-action solicitations that fill
     these wires are dropped by `is_noise_headline`. With
     `WIRE_LISTED_ONLY` (on, Dec 2026), `is_unlisted_wire_item` also drops,
     before any scrape or AI call, a wire item that names no stock listing
     ("(NYSE: V)" in the headline or summary, or a GlobeNewswire stock tag)
     and every non-English copy (the language is in Business Wire's and
     GlobeNewswire's links: Business Wire sends each release in up to ten).
     PR Newswire's main feed is mostly private companies' launches, awards
     and surveys - 38% of what the VM analysed - and its per-topic feeds
     return the same general list for several topics, so they are no help.
   - SEC 8-K filings (`edgar.py`) - only when `SEC_USER_AGENT` is set (SEC
     403s requests without a contact in the User-Agent). Routine items
     (vote results, bylaws, exhibit-only) are dropped by item number before
     any download; the model reads the filing's EX-99 press release.
   - `EU_RSS_FEEDS` (`SCAN_EUROPE`) - FT, Yahoo Finance UK (`rss/topstories`),
     City AM. No free LSE RNS feed exists any more; Euronews
     Business (406 to the VM on every scan) was dropped in Nov 2026.

   Each feed is downloaded with the browser headers and, if that gets an
   HTTP error or a page that isn't a feed, once more with feedparser's own
   User-Agent and none of the browser headers (`_load_feed`,
   `PLAIN_FEED_HEADERS`) - both through `_get`, so both have the 15s
   timeout and the `MAX_DOWNLOAD_BYTES` cap; feedparser is only ever handed
   bytes, never a URL to fetch itself. Whichever request worked is tried
   first next scan. A server that sends no Content-Type (Business Wire, at
   times) has feed-looking bytes parsed as XML. When the feed declares its
   own encoding (`<?xml ... encoding=...?>`), the header's charset is
   dropped before feedparser sees it (`_parse_feed`): under RFC 3023 a
   wrong HTTP charset (a UTF-8 feed labelled windows-1252) would override
   the declaration and turn curly quotes into `â€™`.

   A feed's failure is printed once, on the first scan of a run of
   failures, not every scan. A feed that returns no entries - an HTTP error
   neither request fixes, a page that isn't a feed, an empty feed - for
   `FEED_DEAD_AFTER_SCANS` (30) scans in a row is reported once - journal
   and dashboard log - and from then on gets one request a scan, silently,
   until it answers again (`_note_feed`), which is reported too.
2. **Custom sources** (`fetch_from_custom_sources`): whatever the user
   added via the dashboard/GUI, stored in `data/news_sources.json`
   (`source_manager.py`). Fetched concurrently, one thread per source.

If `GLOBAL_SCAN=False`, `fetch_news(company)` is used instead, once per
`TARGET_COMPANIES` entry - same fetch-then-cap-then-scrape shape, capped
at 10.

## Custom source types (`source_manager.py` decides + `news_collector.py` fetches)

A source is auto-classified by URL shape when added
(`_is_twitter_url`/`_is_rss_feed` in `source_manager.py`/`news_collector.py`):

- **RSS/Atom** (`_fetch_from_rss`): standard feedparser path, filters by
  `LOOKBACK_MINUTES` (default 30 - narrower would miss slower feeds, wider
  is free since dedup happens separately) and optionally by a
  company-name match string. The window is counted back from the previous
  scan's start (`NewsCollector.window_start`, set by the scan loop), so it
  stretches over a longer gap - the 25-minute weekend interval, or a slow
  scan - instead of letting stories fall between two scans.
- **Webpage** (`_fetch_from_webpage`): scrapes a page directly for
  article-shaped links, more fragile than RSS (whatever HTML structure
  the site currently has). Anything not RSS/Twitter falls here by
  default.
- **Twitter/X** (`_fetch_from_nitter`): a raw `twitter.com`/`x.com` URL
  added via the dashboard is auto-converted to a Nitter mirror URL
  (`source_manager.py: _convert_to_nitter`) - Nitter instances are
  unreliable (frequently down/blocked), so `_fetch_from_nitter` tries a
  hardcoded list of 5 instances in order and falls back through them on
  failure. Expect this source type to be the flakiest one; a 403/503 here
  is normal, not a bug to chase.
- **Reddit** (`reddit_source.py: RedditPoller`): any subreddit link -
  `r/stocks`, `old.reddit.com/r/stocks/new/`, a post inside it - is
  normalized to `https://www.reddit.com/r/<name>/` with type `reddit`
  (`source_manager.py: _reddit_subreddit`, which also refuses duplicates
  and non-subreddit links). Read through Reddit's public Atom feeds
  (`/r/<sub>/new/.rss`, `<post>/.rss` for comments), because the `.json`
  endpoints are 403 for unauthenticated clients since May 2026 and new
  OAuth apps need Reddit's approval. **The feeds allow ~1 request a
  minute per IP, shared across all feeds** (a different feed 2s later
  gets a 429), so all Reddit sources share one poller that makes at most
  one request per scan cycle and never sleeps. Each post is queued, and
  `REDDIT_COMMENT_DELAY_MIN` (30) after posting its comment feed is
  fetched once and the post + top `REDDIT_COMMENTS_PER_POST` (10)
  comments become one article (`source: "Reddit/r/<sub>"`). Posts the
  mods removed meanwhile are dropped; megathreads and bot posts are
  skipped. State lives in `data/reddit_state.json`. Downstream,
  `llm_prompts._source_note` frames these as unverified retail opinion,
  and `main._may_trade_on` keeps them alert-only unless
  `REDDIT_CAN_TRADE` is on. Throughput is roughly 40-50 analysed posts an
  hour in total, whatever the number of subreddits.

  **Off by default since Nov 2026** (`REDDIT_ENABLED = False`): from
  2026-11-17 Reddit has answered every subreddit feed with 404 from the
  VM's address - r/wallstreetbets and other real subreddits alike - and
  there is no approved OAuth app to fall back on (issue #7). The Reddit
  sources stay in `data/news_sources.json`; while the switch is off they are
  not polled, and the journal says so once. To re-enable: the "Poll Reddit
  sources" toggle in the dashboard's Settings (or `"REDDIT_ENABLED": true`
  in `data/settings.json`); it applies from the next scan. When on, a
  subreddit whose listing keeps failing (any status but 200/429, or a
  request error) is logged on its first failure only, reported once - journal
  and dashboard log - after `FEED_DEAD_AFTER_SCANS` failures in a row, then
  polled hourly and silently until it answers, which is reported too
  (`RedditPoller._listing_failed`). The failure counts are saved in
  `data/reddit_state.json` with `next_listing` (no extra write: the file
  is saved after every request anyway), so a restart doesn't report a
  dead subreddit's first failure or its death again.

## Source trust: reporting or opinion (`source_manager.py`)

Every custom source has `trust`, `reporting` or `opinion`
(`TRUST_LEVELS`). Twitter/X and Reddit sources start as opinion,
everything else as reporting; a source saved before the field existed gets
its type's default (`source_trust`). `fetch_from_custom_sources` tags each
article with its source's trust - a Reddit post with its own subreddit's -
and `article_trust()` falls back on the `source` prefix for untagged ones
(the built-in feeds are reporting). An alert from an opinion source only
trades once the price has confirmed it (`strategy.plan_trade`'s
`unconfirmed` rule, see `portfolio_and_notifications.md`); Reddit also
still needs `REDDIT_CAN_TRADE`. Platform isn't the whole story - some X
accounts are headline wires, and Seeking Alpha's feed is partly contributor
opinion - so it's set per source: the chip on each dashboard source row
(`POST /api/sources/<id>/trust`) or the button in the desktop Sources tab.

## Scraping mechanics (`news_collector.py`)

- One shared `requests.Session()` with browser-like headers
  (`BROWSER_HEADERS`) to get past basic anti-bot checks - some sites
  (investing.com, in practice) still 403 anyway; that's the site blocking
  automated clients, not an app bug. Its feed has no summaries either, so
  such a story reaches the model as its headline alone (see
  `ai_engines.md`) - it used to be dropped unread.
- A site that answers article pages with 401/403 (FT 403s and
  MarketWatch 401s the VM) `REFUSALS_BEFORE_BLOCK` (2) times in a row is
  left alone for `BLOCKED_HOST_SECONDS` (6h) and named once in the journal,
  not once per story (`_refused`). The first refusal is logged like any
  other HTTP error; a page read from the site in between starts the count
  again. The site counted is the one that refused, after redirects (the
  response URL), not the feed link's host - a finance.yahoo.com link that
  redirects to a paywalled publisher pauses the publisher, not Yahoo. After
  the pause one page is tried again; a refusal then extends the pause
  silently, a success clears it. Those stories are still analysed, on the
  feed's headline and summary (both the FT and MarketWatch feeds carry a
  summary, so they are not headline-only): they are real reporting on
  named companies, the model call is what they cost already, and the prompt
  already tells the model to lower its confidence when the detail is
  missing. Only the doomed page fetch and its error line are gone.
- A page that redirects to a cookie-consent host (`consent.` / `guce.`,
  e.g. Yahoo from EU addresses) counts as not scraped (`ConsentWall`): its
  text is the same cookie notice for every article, and fed to the model
  as the article it made every Yahoo story look irrelevant.
- Downloads are capped at `MAX_DOWNLOAD_BYTES` (3MB) via streaming reads -
  logged as "Response exceeded 3MB, truncating" when hit (routinely true
  for CNBC's homepage-style URLs); this is a safety cap, not an error.
- `MAX_SCRAPE_WORKERS = 6` - full-page scraping runs concurrently via
  `ThreadPoolExecutor`, since it's by far the slowest part of a cycle.
- `is_public_url()` is an SSRF guard applied to URLs *discovered inside*
  fetched pages (e.g. a link found while scraping) - blocks private/
  loopback/link-local/reserved IPs. It does **not** apply to sources the
  user explicitly configured, so pointing the app at a self-hosted feed
  on your own LAN still works on purpose.
- Dedup: `NewsCollector.is_seen` is wired by `main.py` to a
  `processed_set.__contains__` check, so an already-analyzed URL is
  skipped before it's even scraped, not just before it's re-analyzed.

## Keyword scoring algorithm (`keyword_analyzer.py`)

Used either as the sole engine (`USE_LOCAL_LLM=USE_CLOUD_AI=False`) or
implicitly as the fallback semantics every LLM prompt is calibrated
against. It's salience-based, not cumulative - the whole design exists to
stop a long article from out-scoring a decisive headline purely by
matching many weak keywords:

- **Field weighting**: title 3x, description 1.5x, body 1x (`FIELD_WEIGHTS`)
- **Body is truncated** to the first 2500 chars (`BODY_CHAR_LIMIT`) -
  scraped pages carry nav/footer/related-stories noise past that
- **Only the strongest 10 signals count** (`MAX_SIGNALS`) - decouples
  score from article length
- **Diminishing returns on repeats**: 1x, 1.4x, 1.8x, then flat
  (`REPEAT_BONUS`, `MAX_REPEATS`)
- **Negation handling**: scans the 4 words before a match
  (`NEGATION_WINDOW`) against a hardcoded negator list ("no", "not",
  "fails", "denies", ...); if most occurrences of a keyword are negated,
  its contribution flips sign and damps (`NEGATION_FACTOR = -0.5`)
- **Relevance gate** (`_is_relevant`): needs either one keyword with
  `|weight| >= 7` (`STRONG_KEYWORD`) or 3+ distinct matching keywords, AND
  either an explicit ticker, a strong keyword, or generic market-context
  vocabulary (`MARKET_CONTEXT` regex: "shares", "nasdaq", "earnings",
  etc.) - this is what stops random general-interest articles that
  happen to contain a scoring word from triggering
- **Thresholds**: `SENTIMENT_THRESHOLD=8.0` (|score| below this =
  NEUTRAL), `IMPACT_HIGH=18.0`, `IMPACT_CRITICAL=32.0`
- **Ticker/company-name extraction**: layered regexes against the
  original-case text (deliberately not upper-cased first - that made
  "(the)"/"(ceo)" look like tickers), with a stoplist (`TICKER_STOPLIST`)
  for common all-caps acronyms (CEO, USA, FDA, ...) that would otherwise
  false-positive as tickers

`data/keywords.json` (`keyword_manager.py`) holds ~230 default
positive/negative phrases with hand-tuned weights (e.g. `"bankruptcy":
-10`, `"fda approval": 9`, `"layoffs": -6`). Editable via the dashboard's
Keywords tab; `_reload_analyzer_keywords()` in `server.py` recompiles the
matcher's combined regex pattern after any add/remove so changes take
effect without a restart.

## Where to look for common tasks

- **Add a new RSS-only global source**: append to
  `NewsCollector.MARKET_RSS_FEEDS`.
- **Support a new source type** (a different scraping target): add
  detection logic alongside `_is_twitter_url`/`_is_rss_feed`
  in `source_manager.py`, and a `_fetch_from_X` method in
  `news_collector.py`, dispatched from `fetch_from_custom_sources`'s
  `fetch_one()`.
- **Tune what counts as relevant/high-impact for the keyword engine**:
  edit `data/keywords.json` via the dashboard (no code change needed) for
  weights, or the constants at the top of `keyword_analyzer.py` for the
  scoring mechanics themselves.
- **A source is always returning 0 articles**: check `LOOKBACK_MINUTES`
  isn't too narrow for how often that feed actually publishes, and check
  it isn't simply blocking the scraper (403/timeout in the logs) - that's
  usually the site, not a bug.
