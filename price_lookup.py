"""Shared live-price lookup, used by the watch checker (main.py) to see
whether a stock's alerted-on move has played out.

Batches all tickers into a single yfinance call - cheap when checking many
open watches at once instead of one request per ticker.

Prices come from the 1-minute chart with prepost=True, *not* from
fast_info/regularMarketPrice. Those report the last **regular session**
close, so outside 09:30-16:00 ET (which is most of the time this app runs)
they hand back a stale figure that ignores every pre-/post-market trade -
exactly the hours when news-driven stocks move most. That produced entry and
sell-signal prices visibly different from the quote the user sees on any
finance site. fast_info survives only as a fallback for tickers the
intraday chart has no data for (holidays, thin listings).

yfinance is imported inside fetch_prices rather than at module scope on
purpose: it drags in pandas + numpy, which cost well over 100MB of resident
memory, and both main.py and server.py import this module at startup. Doing
it lazily means that cost is only paid once something actually needs a
price - and never at all on a run with no watches and no portfolio. Repeat
imports are just a sys.modules dict lookup, so the per-call overhead after
the first is nil.
"""

import re

import markets

# "NASDAQ: TSLA", "ETR:BMW", "$AAPL" - the forms an LLM (or a headline)
# tends to hand back instead of a bare symbol. Which exchanges are
# recognised, and what suffix each one implies, is markets.py's table: a
# prefix that was merely stripped left "BMW", a bare symbol Yahoo prices on
# the US market - either nothing at all or an unrelated American company.
_EXCHANGE_PREFIX = re.compile(
    r'^(' + '|'.join(sorted(markets.EXCHANGE_PREFIX_SUFFIX, key=len, reverse=True)) + r')\s*:\s*',
    re.IGNORECASE)
# Class shares: Yahoo spells "BRK.B" as "BRK-B". Only a single trailing
# letter after the dot is a class; "BMW.DE" is an exchange suffix and must
# be left alone - and so must "VOD.L", which has a class share's shape but
# names London, so markets.suffix gets the last word.
_CLASS_SHARE = re.compile(r'^([A-Z0-9]+)\.([A-Z])$')

# Most tickers to put in a single yfinance call.
#
# The 1-minute chart returns ~960 rows x 6 columns per ticker, and yfinance
# builds every ticker's frame before concatenating them, so one call's peak
# cost scales with the number of symbols in it. On a 1GB VM an unbounded
# batch is what turns a slowly growing watch list into a machine that stops
# answering: the box never OOM-kills anything, it just enters permanent
# reclaim. Chunking caps the peak regardless of how many watches are open,
# at the price of one extra HTTP round trip per chunk.
MAX_BATCH = 25

# Cap on how many symbols the (much more expensive) per-ticker fallback will
# try. Without it, one empty batch download promotes every open watch into
# its own sequential request.
MAX_FALLBACK = 25


def _chunked(items, size):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def _is_class_share(ticker):
    """Whether the dotted tail of `ticker` is a share class Yahoo spells with
    a dash ("BRK.B" -> "BRK-B") rather than an exchange ("VOD.L")."""
    return bool(_CLASS_SHARE.match(ticker or '')) and not markets.suffix(ticker)


def normalize_ticker(ticker):
    """Turn whatever the analyser returned into a symbol Yahoo will price,
    or None if nothing usable is left.

    The LLM is asked for "TSLA" but routinely returns "NASDAQ: TSLA",
    "$tsla", "BRK.B" or "N/A". Each of those used to be looked up verbatim,
    fail, and log "couldn't price" - dropping an alert's watch and paper
    trade for a formatting quibble.

    A European listing keeps (or is given) the Yahoo exchange suffix that
    prices it: "ETR: BMW" and "BMW" from a German story both want "BMW.DE",
    and only the suffixed form is a different security from whatever trades
    as "BMW" in New York. Writing the suffix is the model's job (see
    llm_prompts); supplying it from an exchange prefix is this function's.
    """
    if not ticker:
        return None
    raw = str(ticker).strip()
    exchange = _EXCHANGE_PREFIX.match(raw)
    raw = _EXCHANGE_PREFIX.sub('', raw).lstrip('$').strip()
    words = raw.split()
    if not words:
        return None
    # "TSLA (Tesla Inc)" is a ticker with a gloss; "Apple Inc" is a company
    # name that landed in the ticker field. Several words are only a ticker
    # when the first one is already written as a symbol.
    if len(words) > 1 and words[0] != words[0].upper():
        return None
    t = words[0].upper().strip('(),;:')
    if not t or t in ('N/A', 'NA', 'NONE', 'NULL', 'UNKNOWN', '???', '-'):
        return None
    # "BRK.B" is deliberately left with its dot: Yahoo wants "BRK-B", but a
    # one-letter suffix is also how it spells exchanges ("7203.T", "VOD.L"),
    # so fetch_prices tries the dashed form only when the dotted one fails.
    # Symbols are letters/digits, optionally a -X share class (Nordic
    # listings use it: "NOVO-B.CO", "ERIC-B.ST"), optionally a .XX exchange
    # suffix; anything else (a sentence, a company name) is not a ticker.
    if not re.fullmatch(r'[A-Z0-9]{1,6}(?:-[A-Z0-9]{1,2})?(?:\.[A-Z0-9]{1,4})?', t):
        return None
    # An exchange prefix names the listing, so honour it - unless the symbol
    # already carries a suffix of its own ("ETR: BMW.DE"), in which case
    # there is nothing to add. US exchanges map to no suffix at all.
    if exchange and '.' not in t:
        tail = markets.EXCHANGE_PREFIX_SUFFIX[exchange.group(1).upper()]
        if tail:
            t = f"{t}.{tail}"
    return t


def fetch_prices(tickers):
    """Return {ticker: last traded price or None} for every ticker given.

    The price includes extended-hours trading, so it matches what a quote
    page shows at the same moment rather than the last regular-session close.
    """
    prices = {}
    tickers = [t for t in (tickers or []) if t]
    if not tickers:
        return prices

    prices = {t: None for t in tickers}
    # Duplicates confuse yfinance's column layout; the result dict is keyed
    # off the caller's list either way.
    unique = list(dict.fromkeys(prices))

    for batch in _chunked(unique, MAX_BATCH):
        prices.update(_intraday_prices(batch))

    missing = [t for t in unique if prices[t] is None]
    if missing:
        # Class shares: Yahoo spells "BRK.B" as "BRK-B". The dotted form was
        # tried first because the same shape is also an exchange suffix.
        alternates = {t: t.replace('.', '-') for t in missing if _is_class_share(t)}
        if alternates:
            alt_prices = {}
            for batch in _chunked(list(alternates.values()), MAX_BATCH):
                alt_prices.update(_intraday_prices(batch))
            for ticker, alt in alternates.items():
                if alt_prices.get(alt):
                    prices[ticker] = alt_prices[alt]
            missing = [t for t in unique if prices[t] is None]

    if missing:
        prices.update(_regular_session_prices(missing))

    return prices


def _intraday_prices(tickers):
    """Newest 1-minute close (extended hours included) per ticker, or None."""
    import yfinance as yf

    prices = {t: None for t in tickers}
    if not tickers:
        return prices
    try:
        # threads=False: threaded downloads leak. yfinance starts them through
        # `multitasking`, which keeps every thread in a list and never joins
        # it, so each finished thread's stack stays mapped - the leak behind
        # the October 2026 stalls (handoff/incidents.md).
        data = yf.download(
            tickers, period="1d", interval="1m", prepost=True,
            progress=False, auto_adjust=False, threads=False,
        )
    except Exception as e:
        print(f"Price fetch failed: {e}")
        return prices

    if data is None or data.empty:
        return prices
    try:
        closes = data["Close"]
    except KeyError:
        return prices
    for ticker in tickers:
        if ticker not in closes:
            continue
        # A delisted/unknown ticker still gets a column, just an
        # all-NaN one, and the newest minute can be NaN mid-print.
        series = closes[ticker].dropna()
        if not series.empty:
            prices[ticker] = float(series.iloc[-1])
    return prices


# Price history for the dashboard's benchmark line (fetch_history): the bar
# size per chart span, finest first. Yahoo keeps 5m/15m bars for 60 days and
# hourly ones for two years, so every span here is inside its limit.
_HISTORY_INTERVALS = (
    (1.5 * 86400, "5m"),
    (8 * 86400, "15m"),
    (45 * 86400, "1h"),
)
# Fetched a few days early, so a range that opens on a weekend or before
# the bell still has the last price before it to measure from.
_HISTORY_PAD = 4 * 86400
# {(ticker, interval, start bucket): (fetched at, points)} - the chart asks
# again on every range click and refresh, and SPY's past doesn't change.
_history_cache = {}
_HISTORY_TTL = {"5m": 300, "15m": 300, "1h": 900, "1d": 3600}
_HISTORY_CACHE_MAX = 12


def fetch_history(ticker, start, end=None):
    """Regular-session closes of `ticker` from a little before `start` to
    `end` (epoch seconds; end defaults to now), as {'interval', 'points':
    [[epoch ms, close], ...]}. The bar size follows the span - 5-minute bars
    for a day, daily ones past six weeks - so a chart gets a few hundred
    points whatever its range. Empty points when Yahoo has nothing.
    """
    import time

    now = time.time()
    end = min(end or now, now)
    span = max(end - start, 0)
    interval = next((iv for limit, iv in _HISTORY_INTERVALS if span <= limit), "1d")
    bucket = 3600 if interval != "1d" else 86400
    first = int((start - _HISTORY_PAD) // bucket * bucket)

    key = (ticker, interval, first)
    hit = _history_cache.get(key)
    if hit and now - hit[0] < _HISTORY_TTL[interval]:
        return {"interval": interval, "points": hit[1]}

    import datetime
    import yfinance as yf

    points = []
    try:
        hist = yf.Ticker(ticker).history(
            start=datetime.datetime.fromtimestamp(first, datetime.timezone.utc),
            interval=interval, prepost=False, auto_adjust=False)
        if hist is not None and not hist.empty:
            closes = hist["Close"].dropna()
            points = [[int(ts.timestamp() * 1000), round(float(v), 4)]
                      for ts, v in closes.items()]
    except Exception as e:
        print(f"Price history fetch failed for {ticker}: {e}")
        return {"interval": interval, "points": []}

    if len(_history_cache) >= _HISTORY_CACHE_MAX:
        _history_cache.pop(min(_history_cache, key=lambda k: _history_cache[k][0]))
    _history_cache[key] = (now, points)
    return {"interval": interval, "points": points}


def fetch_context(ticker, published_at=None, benchmark=None):
    """Price context for deciding how far a story has already moved a
    stock. Returns a dict with whichever of these could be worked out ({} if
    none):

      price                     last trade, extended hours included
      price_time                when that trade printed (epoch seconds)
      ref_close                 last regular-session close before the news
      change_since_close_pct    price vs ref_close (fraction)
      price_at_publish          last trade at/before `published_at`
      change_since_publish_pct  price vs price_at_publish
      change_5d_pct             ref_close vs the close five sessions earlier
      atr_pct                   14-day average true range / ref_close
      avg_turnover              average daily close x volume over the last
                                20 sessions, in the quote's currency unit
      published_in_session      whether `published_at` fell in a regular
                                session on this ticker's own exchange
                                (absent without one)
      market_price, market_since_close_pct, market_since_publish_pct
                                the same for `benchmark` (the market), when
                                given - what strategy.news_move nets out

    Only called for would-be trades - a handful a day - never per article.
    Two single-ticker requests per symbol: a month of daily bars (~21 rows)
    and five days of 1-minute bars (a few thousand rows, a few hundred KB).
    Only the columns needed are kept and the frames are dropped before
    returning, so this adds nothing lasting on top of the yfinance import.

    `published_at` is an aware datetime or ISO string; naive means UTC.
    """
    # Every close is picked by the stock's own exchange's closing time - the
    # benchmark's too, so both are measured over the same window.
    session = markets.market(ticker) or markets.MARKETS[markets.US]
    ctx = _context_for(ticker, published_at, session)
    if not ctx and _is_class_share(ticker):
        ctx = _context_for(ticker.replace('.', '-'), published_at, session)
    if ctx and benchmark:
        index = _context_for(benchmark, published_at, session)
        ctx['market_price'] = index.get('price')
        ctx['market_since_close_pct'] = index.get('change_since_close_pct')
        ctx['market_since_publish_pct'] = index.get('change_since_publish_pct')
    if ctx and published_at:
        in_session = _in_regular_session(published_at, ticker)
        if in_session is not None:
            ctx['published_in_session'] = in_session
    return ctx


def _in_regular_session(when, ticker=None):
    """Whether `when` (aware datetime or ISO string; naive = UTC) fell in a
    regular session on `ticker`'s exchange - 09:30-16:00 ET for a US symbol,
    09:00-17:30 CET for a Frankfurt one, and so on (markets.py; holidays not
    modelled). None if the time can't be read, or the exchange isn't one the
    app models. Defaults to the US session when no ticker is given."""
    import pandas as pd

    market = markets.market(ticker) if ticker else markets.MARKETS[markets.US]
    if market is None:
        return None
    try:
        ts = pd.Timestamp(when)
        if ts.tzinfo is None:
            ts = ts.tz_localize("UTC")
        local = ts.tz_convert(market.tz.zone)
    except (TypeError, ValueError):
        return None
    minutes = local.hour * 60 + local.minute
    opens = market.open_at.hour * 60 + market.open_at.minute
    closes = market.close_at.hour * 60 + market.close_at.minute
    return local.weekday() < 5 and opens <= minutes < closes


def _context_for(ticker, published_at, session=None):
    import yfinance as yf
    import pandas as pd

    ctx = {}
    try:
        t = yf.Ticker(ticker)
        daily = t.history(period="1mo", interval="1d", auto_adjust=False)
        minute = t.history(period="5d", interval="1m", prepost=True, auto_adjust=False)
    except Exception as e:
        print(f"Price context fetch failed for {ticker}: {e}")
        return ctx

    try:
        closes = None
        if minute is not None and not minute.empty:
            closes = minute["Close"].dropna()
        minute = None
        if closes is not None and not closes.empty:
            ctx['price'] = float(closes.iloc[-1])
            # When that trade printed - how fresh an entry priced off it
            # would be (fills.entry_problem).
            ctx['price_time'] = closes.index[-1].timestamp()

        if daily is None or daily.empty:
            return ctx
        if "Volume" in daily:
            # Average daily turnover over the month, in the quote's own
            # currency unit - the liquidity floor's input (main._universe_problem).
            turnover = (daily["Close"] * daily["Volume"]).dropna()
            turnover = turnover[turnover > 0]
            if not turnover.empty:
                ctx['avg_turnover'] = float(turnover.tail(20).mean())
        daily = daily[["High", "Low", "Close"]].dropna()

        pub = None
        if published_at:
            pub = pd.Timestamp(published_at)
            if pub.tzinfo is None:
                pub = pub.tz_localize("UTC")
        ref_time = pub if pub is not None else pd.Timestamp.now(tz="UTC")
        session = session or markets.MARKETS[markets.US]
        # On the exchange's own clock, whatever the frame's index is in (the
        # European benchmark's daily bars are not on London time, say).
        ref_time = ref_time.tz_convert(session.tz.zone)

        # The close the news is measured against: that day's if the news
        # came after the exchange's close (after-hours earnings), otherwise
        # the previous session's. The daily bar for a session still in
        # progress is partial, so it is excluded either way before the close.
        # The close is the exchange's own: a hard-coded 16:00 counted a
        # Frankfurt session that runs to 17:30 as finished.
        ref_date = ref_time.date()
        dates = daily.index.date
        after_close = ref_time.time() >= session.close_at
        done = daily[dates <= ref_date] if after_close else daily[dates < ref_date]
        if done.empty:
            return ctx

        ref_close = float(done["Close"].iloc[-1])
        price = ctx.get('price') or float(daily["Close"].iloc[-1])
        ctx['price'] = price
        ctx['ref_close'] = ref_close
        ctx['change_since_close_pct'] = (price - ref_close) / ref_close
        if len(done) >= 6:
            earlier = float(done["Close"].iloc[-6])
            ctx['change_5d_pct'] = (ref_close - earlier) / earlier

        prev = done["Close"].shift(1)
        true_range = pd.concat([done["High"] - done["Low"],
                                (done["High"] - prev).abs(),
                                (done["Low"] - prev).abs()], axis=1).max(axis=1)
        atr = float(true_range.tail(14).mean())
        if atr > 0:
            ctx['atr_pct'] = atr / ref_close

        if pub is not None and closes is not None and not closes.empty:
            if closes.index.tz is not None:
                pub = pub.tz_convert(closes.index.tz)
            before = closes[closes.index <= pub]
            if not before.empty:
                at_pub = float(before.iloc[-1])
                ctx['price_at_publish'] = at_pub
                ctx['change_since_publish_pct'] = (price - at_pub) / at_pub
    except Exception as e:
        print(f"Price context for {ticker} incomplete: {e}")
    return ctx


def fetch_last_trade(ticker):
    """(price, epoch seconds it printed) of `ticker`'s newest 1-minute bar,
    extended hours included, or (None, None). One small request - for the
    manual Sell, which must know the price is current before acting on it.
    """
    import yfinance as yf

    symbols = [ticker] + ([ticker.replace('.', '-')] if _is_class_share(ticker) else [])
    for symbol in symbols:
        try:
            minute = yf.Ticker(symbol).history(period="1d", interval="1m", prepost=True,
                                               auto_adjust=False)
        except Exception as e:
            print(f"Last trade fetch failed for {symbol}: {e}")
            continue
        if minute is None or minute.empty:
            continue
        closes = minute["Close"].dropna()
        if not closes.empty:
            return float(closes.iloc[-1]), closes.index[-1].timestamp()
    return None, None


def learn_market(ticker):
    """Look up the regular session of `ticker`'s exchange when markets.py
    doesn't know it (Sydney, Seoul, Toronto, Tokyo...) and register it there
    (markets.learn). Returns the Market, or None when Yahoo has no session
    for it either.

    From Yahoo's own chart metadata - the exchange's timezone and the start
    and end of its latest regular session - rather than from the AI: these
    are the hours the price feed itself keeps, they cost one small request
    per exchange, ever, and a model asked for them can be confidently wrong.
    Lunch breaks (Tokyo, Hong Kong) and holidays are not modelled.
    """
    import datetime

    import pytz
    import yfinance as yf

    known = markets.market(ticker)
    if known is not None or not markets.other_suffix(ticker):
        return known
    try:
        t = yf.Ticker(ticker)
        t.history(period="1d", interval="1m", auto_adjust=False)
        meta = t.history_metadata or {}
        tz = pytz.timezone(meta['exchangeTimezoneName'])
        regular = meta['currentTradingPeriod']['regular']
        opens = datetime.datetime.fromtimestamp(regular['start'], tz).time().replace(second=0)
        closes = datetime.datetime.fromtimestamp(regular['end'], tz).time().replace(second=0)
    except Exception as e:
        print(f"Couldn't look up the trading hours of {ticker}'s exchange: {e}")
        return None
    if opens >= closes:
        print(f"Trading hours of {ticker}'s exchange look wrong ({opens}-{closes}); not used")
        return None
    name = meta.get('fullExchangeName') or meta.get('exchangeName')
    m = markets.learn(ticker, name, tz.zone, opens, closes)
    print(f"Learned {ticker}'s exchange: {m.name}, {opens:%H:%M}-{closes:%H:%M} {tz.zone}")
    return m


def fetch_bars(tickers):
    """Today's 1-minute bars per ticker, extended hours included:
    {ticker: [(epoch seconds the bar starts, open, high, low, close), ...]},
    oldest first, [] when there are none. The newest bar is usually still
    forming.

    For the watch check, which needs every price between two passes - a
    stop order is triggered by any trade through its level, not only by the
    one that happens to be the last when the check runs.
    """
    out = {t: [] for t in tickers or [] if t}
    unique = list(dict.fromkeys(out))
    for batch in _chunked(unique, MAX_BATCH):
        out.update(_intraday_bars(batch))
    alternates = {t: t.replace('.', '-') for t in unique if not out[t] and _is_class_share(t)}
    if alternates:
        found = {}
        for batch in _chunked(list(alternates.values()), MAX_BATCH):
            found.update(_intraday_bars(batch))
        for ticker, alt in alternates.items():
            out[ticker] = found.get(alt) or []
    return out


def _intraday_bars(tickers):
    import yfinance as yf

    bars = {t: [] for t in tickers}
    if not tickers:
        return bars
    try:
        # threads=False: see _intraday_prices.
        data = yf.download(
            tickers, period="1d", interval="1m", prepost=True,
            progress=False, auto_adjust=False, threads=False, group_by="column",
        )
    except Exception as e:
        print(f"Bar fetch failed: {e}")
        return bars
    if data is None or data.empty:
        return bars
    try:
        frames = {field: data[field] for field in ("Open", "High", "Low", "Close")}
    except KeyError:
        return bars
    for ticker in tickers:
        try:
            cols = [frames[f][ticker] if hasattr(frames[f], 'columns') else frames[f]
                    for f in ("Open", "High", "Low", "Close")]
        except KeyError:
            continue
        rows = []
        for ts, o, h, l, c in zip(cols[3].index, *cols):
            # A delisted ticker gets an all-NaN column, and the newest
            # minute can be NaN mid-print.
            if c != c or o != o or h != h or l != l:
                continue
            rows.append((ts.timestamp(), float(o), float(h), float(l), float(c)))
        bars[ticker] = rows
    return bars


def fetch_quote(ticker):
    """Yahoo's quote for one ticker, for turning a last trade into a fill
    (fills.py): {'bid', 'ask', 'market_cap', 'currency', 'delay_min'}, each
    None when Yahoo has nothing - or {} if the request failed. And 'names' and
    'about', the company behind the ticker (company_match.py).

    The quote summary is the heaviest call yfinance makes, so this is only
    for the moment a position opens or closes (a few a day), never the
    per-check price loop. Yahoo's US bid/ask is often junk; fills.py decides
    whether to believe it.
    """
    import yfinance as yf

    def read(symbol):
        try:
            return yf.Ticker(symbol).info or {}
        except Exception as e:
            print(f"Quote fetch failed for {symbol}: {e}")
            return {}

    info = read(ticker)
    if not info.get('bid') and not info.get('marketCap') and _is_class_share(ticker):
        info = read(ticker.replace('.', '-'))
    if not info:
        return {}

    def num(key):
        try:
            value = float(info.get(key))
        except (TypeError, ValueError):
            return None
        return value if value > 0 else None

    return {
        'bid': num('bid'),
        'ask': num('ask'),
        'market_cap': num('marketCap'),
        'currency': info.get('currency'),
        'delay_min': num('exchangeDataDelayedBy') or 0,
        # Who Yahoo says this is, for company_match.mismatch.
        'names': [info.get('longName'), info.get('shortName'), info.get('prevName')],
        # Empty without a description: an address alone doesn't tell enough.
        'about': (' '.join(str(info[key]) for key in ('longBusinessSummary', 'website')
                           if info.get(key)) if info.get('longBusinessSummary') else ''),
    }


def _regular_session_prices(tickers):
    """Last regular-session close for tickers the intraday chart couldn't
    price. Stale by design - it's this or nothing for those.

    One request per ticker, so this is the expensive path. Two limits keep it
    from running away when the batch download comes back empty (which is what
    Yahoo does when it rate-limits a large request - and then *every* symbol
    lands here at once):

      * At most MAX_FALLBACK symbols are attempted; the rest come back None,
        which callers already handle as "couldn't price it".
      * fast_info only. The .info dict this used to fall back on is the
        heaviest call in yfinance - a full quote-summary fetch per symbol -
        and asking for it once per open watch, every WATCH_CHECK_INTERVAL,
        is what turned a slow price check into a stalled scan loop.
    """
    import yfinance as yf

    prices = {t: None for t in tickers}
    attempt = tickers[:MAX_FALLBACK]
    if len(tickers) > MAX_FALLBACK:
        print(f"Fallback price fetch: {len(tickers)} tickers needed it, "
              f"trying the first {MAX_FALLBACK} only.")
    if not attempt:
        return prices
    try:
        data = yf.Tickers(" ".join(attempt))
    except Exception as e:
        print(f"Fallback price fetch failed: {e}")
        return prices

    for ticker in attempt:
        try:
            price = data.tickers[ticker].fast_info.get('lastPrice')
        except Exception:
            price = None
        prices[ticker] = float(price) if price else None

    return prices
