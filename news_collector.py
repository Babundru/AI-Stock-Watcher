import requests
import collections
import datetime
import hashlib
import ipaddress
import re
import socket
import sys
import threading
import time
import pytz
from urllib.parse import urlparse, urlsplit, urlunsplit, parse_qsl, urlencode, urljoin
from bs4 import BeautifulSoup, SoupStrainer, XMLParsedAsHTMLWarning
import warnings
from concurrent.futures import ThreadPoolExecutor
from source_manager import SourceManager, source_trust, OPINION
from reddit_source import RedditPoller, is_reddit_url, parse_subreddit
from config import LOOKBACK_MINUTES
import config
import edgar
import feedparser

# Suppress warnings when parsing XML/RSS with html.parser (intended behavior for robustness)
warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)

# The progress lines below use ✓/✗ glyphs. On a Windows console that is not
# UTF-8 those raise UnicodeEncodeError - and one raised from inside
# scrape_article's own except-block escaped the thread pool and aborted the
# whole scan cycle. Make stdout tolerant here rather than relying on another
# module having done so; errors='replace' guarantees a print never raises.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding='utf-8', errors='replace')
    except (AttributeError, ValueError):
        pass

# feedparser fetches URLs itself through urllib, with no timeout at all, so
# one unresponsive feed host could park the scan thread indefinitely. Nothing
# here asks it to any more - every feed is downloaded through our own session
# (timeout, size cap) and handed to feedparser as bytes - but the default
# stays as a backstop for any urllib call. requests sets explicit timeouts
# and is unaffected.
if socket.getdefaulttimeout() is None:
    socket.setdefaulttimeout(30)

FEED_ACCEPT = 'application/rss+xml, application/atom+xml, application/xml;q=0.9, text/xml;q=0.9, */*;q=0.8'


class FeedUnreadable(Exception):
    """A feed download that came back, but not as a feed."""


def _strip_html(text):
    """Feed summaries frequently arrive as HTML ("<p>...</p><img ...>").
    Sent raw, the tags cost prompt tokens and give the keyword scorer
    attributes to chew on; keep the visible text only."""
    if not text or '<' not in text:
        return text or ''
    try:
        return ' '.join(BeautifulSoup(text, 'html.parser').get_text(' ').split())
    except Exception:
        return text


def _looks_like_feed(body):
    """Whether fetched bytes are an RSS/Atom document rather than HTML."""
    head = body[:2048].lstrip().lower()
    return head.startswith(b'<?xml') or b'<rss' in head or b'<feed' in head or b'<rdf:rdf' in head


_XML_DECLARED_ENCODING = re.compile(rb'^(?:\xef\xbb\xbf)?\s*<\?xml[^>]*\bencoding\s*=', re.I)


def _parse_feed(body, content_type, url):
    """feedparser over downloaded bytes. A server that sends no Content-Type
    (Business Wire, at times) got the document flagged "no Content-type
    specified"; bytes that look like a feed are XML, so say so.

    When the document declares its own encoding (<?xml ... encoding=...?>),
    the header's charset is dropped: feedparser follows RFC 3023, where an
    HTTP charset overrides the declaration, and a server that labels a
    UTF-8 feed "charset=windows-1252" then garbled every curly quote into
    "â€™". The document knows its encoding better than the server's
    default. Without a declaration the header's charset is kept."""
    if not content_type and _looks_like_feed(body):
        content_type = 'application/xml'
    elif content_type and ';' in content_type and _XML_DECLARED_ENCODING.match(body[:512]):
        content_type = content_type.split(';', 1)[0].strip()
    headers = {'content-location': url}
    if content_type:
        headers['content-type'] = content_type
    return feedparser.parse(body, response_headers=headers)


def _feed_error(error):
    """A feed failure in a few words: "HTTP 406", "did not parse: ...",
    "Timeout"."""
    status = getattr(getattr(error, 'response', None), 'status_code', None)
    if status:
        return f"HTTP {status}"
    if isinstance(error, FeedUnreadable):
        return str(error)[:120]
    return type(error).__name__


def _host(url):
    try:
        return (urlparse(url or '').hostname or '').lower()
    except ValueError:
        return ''


def _norm_url(url):
    return (url or '').strip().lower().rstrip('/')


# Query parameters that only say where a click came from. Feeds tag their
# links with them ("?mod=mw_rss_topstories", "?source=feed_all_articles"), so
# the same story reached by two routes had two URLs - and was analysed, and
# alerted on, twice.
_TRACKING_PARAMS = {'mod', 'source', 'ncid', '.tsrc', 'tsrc', 'cmpid', 'fbclid', 'gclid',
                    'mc_cid', 'mc_eid', 'guccounter', 'guce_referrer', 'guce_referrer_sig',
                    'soc_src', 'soc_trk', 'yptr'}


def clean_url(url):
    """`url` without tracking parameters or a #fragment - the key an article
    is deduplicated by. Anything unparseable is returned as it was."""
    url = (url or '').strip()
    if '?' not in url and '#' not in url:
        return url
    try:
        parts = urlsplit(url)
        query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                 if not (k.lower().startswith('utm_') or k.lower() in _TRACKING_PARAMS)]
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ''))
    except ValueError:
        return url


def title_key(title):
    """A headline reduced to its words, for spotting one story carried by
    several feeds under different URLs (Yahoo US and Yahoo UK, a wire story
    syndicated to three sites). None for a headline too short to be told
    apart from an unrelated one ("Market update")."""
    words = re.findall(r'[a-z0-9]+', (title or '').lower())
    return ' '.join(words) if len(words) >= 5 else None


# Headlines the analysis prompt already classes as irrelevant, dropped before
# they cost a page scrape and a paid model call. Deliberately narrow - only
# formats that are never a single company's new, tradable news: transcripts
# of calls that were reported when they happened, conference-appearance
# notices, funds' quarterly letters, buy/watch lists, market wraps and advice
# columns. Also the law firms' class-action solicitations that fill the
# press-release wires ("SHAREHOLDER ALERT", "What Should X Investors Know
# After 23% Stock Drop? The Law Offices of ...") - they advertise a lawsuit
# over a move that has already happened.
_NOISE_HEADLINE = re.compile(
    r'earnings call transcript|\btranscript\s*$'
    r'|\bq[1-4] \d{4} (?:commentary|letter)\b'
    r'|\bpresents? at\b.{0,80}\bconference\b'
    r'|\b(?:stocks?|shares|etfs?) to (?:buy|watch|sell|avoid|own)\b'
    r'|\bstock market today\b'
    r'|\bstocks making the biggest moves\b'
    r'|\bshould (?:i|we)\b'
    r'|\b(?:shareholder|investor)s? (?:alert|reminder|notice)\b'
    r'|\blead plaintiff\b|\blaw (?:offices?|firm)\b'
    r'|\binvestors? (?:should know|know after|who (?:lost|purchased|bought)|with (?:losses|large losses))\b'
    r'|\b(?:encourages?|reminds?) (?:investors|shareholders)\b'
    r'|\binvestigation on behalf of\b',
    re.I)


def is_noise_headline(title, url=None):
    """Whether an article is one of the formats above - by its headline, or
    by a URL filed under transcripts (Investing.com's "X at Y Summit"
    items, which read like news but are call transcripts)."""
    return (bool(_NOISE_HEADLINE.search(title or ''))
            or '/transcripts/' in (url or '').lower())


# Press-release wires carry every company's releases, listed or not. Of the
# 224 articles the VM analysed in 94 minutes on 2 Dec 2026, PR Newswire alone
# was 86, and its feed was product launches, awards, surveys and charity
# grants from private companies - each one an AI call to be told "not
# relevant". (Its per-topic feeds are no help: several of them return the
# same general list.) A release that can move a stock names the stock: the
# company's listing is in the opening line, "(NYSE: V)", "(Nasdaq: CBRL)" -
# or, on GlobeNewswire, in a stock tag on the feed item.
WIRE_HOSTS = ('prnewswire.com', 'globenewswire.com', 'businesswire.com')

_LISTING = re.compile(
    r'\b(?:NYSE(?:\s+(?:American|Arca|MKT))?|NASDAQ(?:\s*(?:GS|GM|CM|Stockholm|Copenhagen|Helsinki'
    r'|Riga|Tallinn|Vilnius|Iceland|First\s+North))?|AMEX|TSX(?:-?V)?|CSE|NEO|CBOE|OTC(?:QX|QB|\s*Pink)?'
    r'|LSE|AIM|ASX|Euronext(?:\s+(?:Paris|Amsterdam|Brussels|Lisbon|Dublin|Oslo|Milan|Growth))?'
    r'|Xetra|FWB|Frankfurt|SIX|Oslo(?:\s+B\S+)?|TASE|HKEX|SEHK|SGX|JSE|NZX|BME)'
    r'\s*:\s*[A-Z0-9][A-Z0-9.\-]{0,9}\b',
    re.I)

# Business Wire and GlobeNewswire put each translation of a release in the
# feed as an item of its own, its language in the link (/en/, /de/, /zh-CN/):
# Visa's BioCatch deal came through in seven languages, seven AI calls. The
# English copy is in the same feed.
_WIRE_LANGUAGE = re.compile(r'[a-z]{2}(?:-[a-z]{2,4})?', re.I)


def _is_wire(url):
    host = _host(url)
    return any(host == w or host.endswith('.' + w) for w in WIRE_HOSTS)


def _wire_language(url):
    """The language code in a Business Wire / GlobeNewswire link, or None.
    Business Wire: /news/home/<id>/<lang>/...; GlobeNewswire:
    /news-release/<y>/<m>/<d>/<id>/<n>/<lang>/..."""
    path = urlparse(url or '').path
    for part in path.split('/'):
        if _WIRE_LANGUAGE.fullmatch(part):
            return part.lower()
    return None


def is_unlisted_wire_item(url, title, summary, tags=()):
    """Whether a press-release wire item should be passed over before it is
    scraped or analysed: a translation of a release (its English copy comes
    through too), or a release that names no stock listing. False for
    anything not from a wire, and for every wire item when
    config.WIRE_LISTED_ONLY is off."""
    if not getattr(config, 'WIRE_LISTED_ONLY', True) or not _is_wire(url):
        return False
    language = _wire_language(url)
    if language and language != 'en':
        return True
    if any('/stock' in (t.get('scheme') or '') for t in tags or ()):
        return False
    return not _LISTING.search(f"{title or ''} {summary or ''}")


# Longest article text kept. The prompt reads the first 5000 characters
# (llm_prompts._article_text) and the keyword engine 2500, so anything past
# this was held in memory - several articles at once - for nothing.
MAX_CONTENT_CHARS = 6000

# Scraped texts remembered for articles not yet analysed, so a scan that
# couldn't analyse them (the engine down) doesn't make every later one
# download and parse the same pages again. 64 x MAX_CONTENT_CHARS is well
# under half a megabyte.
SCRAPE_CACHE_SIZE = 64
# A page that couldn't be scraped is tried again after this long, not on
# every scan.
SCRAPE_RETRY_SECONDS = 10 * 60

# A site that answers an article page with 401/403 is refusing automated
# readers or the paywall is up (FT 403s, MarketWatch 401s the VM), not having
# a bad minute: every one of its stories got a doomed fetch and an error
# line. Its pages are left alone this long, and the story goes to the model
# on what its feed gave - the headline and the summary, which the FT and
# MarketWatch feeds both carry - like any story whose page couldn't be read.
#
# The refusal that counts is the one from the site that sent it: an article
# link often redirects (finance.yahoo.com to the paywalled publisher), and
# blocking the link's host would stop every story behind it. One refusal is
# not a block - a site can 403 a single page - so the pause starts at
# REFUSALS_BEFORE_BLOCK refusals in a row from the same site (a page read
# from it in between starts the count again). After a pause, one refusal
# renews it. Hosts counted are kept to MAX_BLOCKED_HOSTS, oldest dropped.
BLOCKED_HOST_SECONDS = 6 * 3600
BLOCKING_STATUSES = (401, 403)
REFUSALS_BEFORE_BLOCK = 2
MAX_BLOCKED_HOSTS = 64

# A Nitter instance that failed is left alone this long.
NITTER_BACKOFF_SECONDS = 30 * 60


class ConsentWall(Exception):
    """A request ended on a cookie-consent page instead of the content."""


# Hosts publishers redirect to for their cookie-consent page - Yahoo does,
# from EU addresses: guce.yahoo.com -> consent.yahoo.com. The page's text is
# the same cookie notice for every article, and fed to the model as the
# article it made every Yahoo story look irrelevant.
_CONSENT_HOST_PREFIXES = ('consent.', 'guce.')

# Hosts whose article pages are not fetched: the story is judged on the
# feed's headline and summary. Investing.com's pages 403 the VM (each try
# only counted towards a block), and a Google News link is a redirect page
# with no article text on it.
NO_SCRAPE_HOSTS = ('investing.com', 'news.google.com')


def _no_scrape(url):
    host = _host(url)
    return any(host == h or host.endswith('.' + h) for h in NO_SCRAPE_HOSTS)


# Google News titles end in " - <publisher>": cut, so the same story from
# another feed is recognised as one (title_key), and the model reads the
# headline the publisher wrote.
_GOOGLE_NEWS_PUBLISHER = re.compile(r'\s+-\s+[^-]{2,60}$')


def _clean_title(title, url):
    if _host(url) == 'news.google.com':
        return _GOOGLE_NEWS_PUBLISHER.sub('', title)
    return title


def _is_consent_wall(url):
    host = (urlparse(url or '').hostname or '').lower()
    return host.startswith(_CONSENT_HOST_PREFIXES)

# Browser-like headers to get past basic anti-bot checks.
BROWSER_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8',
    'Accept-Language': 'en-US,en;q=0.9',
    # No 'br': requests can only decode Brotli with the brotli package, which
    # isn't installed (and isn't worth its RAM on the VM). Advertising it got
    # undecodable bytes back from servers that prefer it - City AM does.
    'Accept-Encoding': 'gzip, deflate',
    'DNT': '1',
    'Connection': 'keep-alive',
    'Upgrade-Insecure-Requests': '1',
    'Sec-Fetch-Dest': 'document',
    'Sec-Fetch-Mode': 'navigate',
    'Sec-Fetch-Site': 'none',
    'Sec-Fetch-User': '?1',
    'Cache-Control': 'max-age=0',
    'Referer': 'https://www.google.com/'
}

# The second way a feed is asked for, when the browser disguise above gets an
# HTTP error or a page that isn't a feed: feedparser's own identity and none
# of the browser's headers (None drops a session header from the request).
# It used to be feedparser.parse(url) itself - urllib, no size cap and a 30s
# timeout - paid on every scan for a feed that rejected both.
PLAIN_FEED_HEADERS = dict(
    {k: None for k in BROWSER_HEADERS if k not in ('Accept-Encoding', 'Connection')},
    **{'User-Agent': getattr(feedparser, 'USER_AGENT', 'feedparser'), 'Accept': FEED_ACCEPT})

# Stop reading a response after this much HTML. Without a cap, a single very
# large (or deliberately endless) URL would be pulled entirely into memory.
#
# Kept at 3MB deliberately. Lowering it looks like an easy memory win, but it
# is the only knob here that can cost article text rather than just bytes: a
# page carrying a large inline script/JSON blob ahead of its body would get
# truncated before the paragraphs we actually want, quietly giving the
# analyzer less to work with. It also buys much less than it used to now that
# ARTICLE_STRAINER (below) keeps the parse tree small regardless of page size
# - the difference is a couple of MB per concurrent scrape, not the tens of MB
# the tree used to cost. Not worth the trade.
MAX_DOWNLOAD_BYTES = 3 * 1024 * 1024

# scrape_article only ever reads <p> tags, so tell BeautifulSoup to build tree
# nodes for those alone. On a news page the discarded nav/script/style/div
# scaffolding is the overwhelming majority of the document, and skipping it is
# where most of the parse-time memory saving comes from.
ARTICLE_STRAINER = SoupStrainer('p')

# Scraping (network fetch + parse of a full article page) is by far the
# slowest part of a scan cycle. Doing it concurrently instead of one URL at a
# time turns "N articles * ~1-3s each" into roughly the slowest single fetch.
MAX_SCRAPE_WORKERS = 6

# Articles taken from the built-in feeds per scan, across all of them. Each
# one costs a page fetch, a parse and an LLM call, so this is what bounds a
# cycle's cost; the ones left behind are not marked processed and are still
# offered next cycle, while they remain inside the lookback window.
MAX_ARTICLES_PER_SCAN = 24

# A feed that has returned no entries at all - an HTTP error, a page that
# isn't a feed, an empty one - this many scans in a row is reported once as
# dead (at the weekday scan interval, half an hour). Both Yahoo Finance feeds
# 404'd for three weeks in October 2026 with nothing but a per-scan line in
# the journal to show for it. Its per-scan error lines are muted from then
# on, until it answers again.
FEED_DEAD_AFTER_SCANS = 30


def _interleave_newest(groups, limit):
    """Up to `limit` articles taken a round at a time - each group's newest
    unused article, then each group's next - so every feed is represented
    before any feed gets a second helping. Within a round the newest goes
    first; the result is sorted newest-first overall.

    Ties and short feeds look after themselves: a group that runs out simply
    stops contributing, and the remaining quota goes to the others.
    """
    queues = [sorted(g, key=lambda a: a['_pub_dt'], reverse=True) for g in groups if g]
    picked = []
    while queues and len(picked) < limit:
        round_ = []
        for queue in queues:
            if queue:
                round_.append(queue.pop(0))
        round_.sort(key=lambda a: a['_pub_dt'], reverse=True)
        picked.extend(round_[:limit - len(picked)])
        queues = [q for q in queues if q]
    picked.sort(key=lambda a: a['_pub_dt'], reverse=True)
    return picked


def is_public_url(url):
    """Whether a URL points at a public host.

    Applied to URLs discovered *inside* fetched pages, which the operator
    never chose. Sources the user configured themselves are exempt, so
    pointing the app at a self-hosted feed on the LAN still works.
    """
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname:
            return False
        infos = socket.getaddrinfo(parsed.hostname, None)
        for info in infos:
            ip = ipaddress.ip_address(info[4][0])
            if (ip.is_private or ip.is_loopback or ip.is_link_local
                    or ip.is_reserved or ip.is_multicast):
                return False
        return True
    except Exception:
        return False


class NewsCollector:
    # Major financial news RSS feeds (free, no API key needed).
    #
    # Yahoo Finance's US feed (finance.yahoo.com/news/rssindex) has returned
    # 404 since 2026-10-06, and no other US Yahoo feed URL answers; Seeking
    # Alpha's market news desk replaces it - short factual items, usually
    # within minutes.
    #
    # Investing.com was dropped with it (Oct 2026: its pages 403 the scraper,
    # and many headlines report a move already made) and is back since
    # strategy v11. The VM's ledger showed it was where the profit came from:
    # its 25 trades averaged +4.7% (+$131), and it carried the four biggest
    # winners - BMBL, LFCR, AT.L and GMAB.CO, takeover scoops ("in advanced
    # talks, source says") and trial results it relays from Reuters within
    # minutes. The sources that replaced it (8-Ks, press-release wires) only
    # report a deal once it is official, after the jump; their 37 trades
    # averaged about -1.5%. Its stories are judged on headline and feed
    # summary (NO_SCRAPE_HOSTS); 'reported' still refuses one whose headline
    # gives the move's size.
    US_RSS_FEEDS = [
        ('https://www.cnbc.com/id/100003114/device/rss/rss.html', 'CNBC Top News'),
        ('https://feeds.content.dowjones.io/public/rss/mw_topstories', 'MarketWatch'),
        ('https://seekingalpha.com/market_currents.xml', 'Seeking Alpha Market News'),
        ('https://www.investing.com/rss/news.rss', 'Investing.com'),
    ]

    # Takeover scoops (config.SCAN_TAKEOVER_SCOOPS): deal talks reported
    # before any announcement - "in talks to acquire", "explores a sale" -
    # which is where a takeover target's jump starts. Google News's search
    # feed gathers them from Reuters, Bloomberg, the WSJ and the FT, whose
    # own feeds are gone or paywalled; it carries a handful a day, so it
    # costs few AI calls. Its links are Google redirects (NO_SCRAPE_HOSTS).
    TAKEOVER_SCOOP_FEEDS = [
        ('https://news.google.com/rss/search?q=%22in+talks+to+acquire%22+OR+%22in+talks+to+buy%22'
         '+OR+%22takeover+approach%22+OR+%22takeover+bid%22+OR+%22buyout+talks%22'
         '+OR+%22exploring+a+sale%22+OR+%22explores+sale%22+OR+%22take+private%22+when:1d'
         '&hl=en-US&gl=US&ceid=US:en', 'Takeover scoops (Google News)'),
    ]

    # Primary sources (config.SCAN_PRESS_RELEASES): the companies' own
    # announcements as they cross the press-release wires - what the feeds
    # above report on, minutes to hours later and often after the price has
    # moved. Speed is the edge for a news strategy. GlobeNewswire's main host
    # 403s the VM; its rss. host serves the same feed. SEC 8-K filings are
    # added when config.SEC_USER_AGENT is set (see edgar.py). The London
    # Stock Exchange's RNS has no free feed left to poll.
    PRESS_RELEASE_FEEDS = [
        ('https://www.prnewswire.com/rss/news-releases-list.rss', 'PR Newswire'),
        ('https://rss.globenewswire.com/RssFeed/orgclass/1/feedTitle/'
         'GlobeNewswire%20-%20News%20about%20Public%20Companies', 'GlobeNewswire'),
        ('https://feed.businesswire.com/rss/home/?rss=G1QFDERJXkJeEFtRWA==', 'Business Wire'),
    ]

    # European coverage (config.SCAN_EUROPE). The US wires above do report
    # the largest European names, but only once a story is big enough to
    # cross the Atlantic - which is usually after the move. These carry the
    # same stories hours earlier, and the mid-caps not at all.
    #
    # English-language on purpose: the analysis prompt is in English, and a
    # local model reads a German or French article visibly less well than an
    # English one. A national feed (Handelsblatt, Les Echos, Borsa Italiana)
    # can still be added as a custom source by anyone running a model that
    # handles it - see the README.
    EU_RSS_FEEDS = [
        ('https://www.ft.com/companies?format=rss', 'FT Companies'),
        # news/rssindex 404s like the US one; topstories still answers.
        ('https://uk.finance.yahoo.com/rss/topstories', 'Yahoo Finance UK'),
        ('https://www.cityam.com/feed/', 'City AM'),
        # Euronews Business was dropped in Nov 2026: its feed answers 406 to
        # the VM on every scan, with browser headers and feedparser's alike
        # (it still answers a home connection, so the block is on the VM's
        # address range, not the URL).
    ]

    NITTER_INSTANCES = [
        'nitter.poast.org',
        'nitter.privacydev.net',
        'nitter.net',
        'nitter.lunar.icu',
        'nitter.1d4.us'
    ]

    @property
    def MARKET_RSS_FEEDS(self):
        """The built-in feeds to poll this cycle. Read live from config, so
        turning Europe off in settings takes effect on the next scan."""
        feeds = list(self.US_RSS_FEEDS)
        if getattr(config, 'SCAN_TAKEOVER_SCOOPS', True):
            feeds += self.TAKEOVER_SCOOP_FEEDS
        if getattr(config, 'SCAN_PRESS_RELEASES', True):
            feeds += self.PRESS_RELEASE_FEEDS
            if getattr(config, 'SEC_USER_AGENT', ''):
                feeds.append((edgar.FEED_URL, edgar.SOURCE_NAME))
        if getattr(config, 'SCAN_EUROPE', True):
            feeds += self.EU_RSS_FEEDS
        return feeds

    def __init__(self, source_mgr=None):
        # Shared with the UI when one is passed in, so a source added there
        # is fetched on the very next cycle instead of after a restart.
        self.source_mgr = source_mgr or SourceManager()
        # Optional callbacks set by the backend. Let us skip downloading
        # articles that were already analysed, instead of scraping them
        # every cycle and discarding them later: url -> bool, and headline
        # -> bool for the same story under another URL (see title_key).
        self.is_seen = None
        self.is_seen_title = None
        # One session for the whole app: without it every article scrape pays
        # for a fresh TCP + TLS handshake, and a cycle makes dozens of them.
        self.session = requests.Session()
        self.session.headers.update(BROWSER_HEADERS)
        # One poller for every Reddit source: Reddit's feed budget is about
        # one request a minute for the whole app, not per source.
        # A subreddit that keeps failing is reported and muted like a feed.
        self.reddit = RedditPoller(warn=self._warn, dead_after=FEED_DEAD_AFTER_SCANS)
        # Whether "Reddit sources are off" has been said (_reddit_if_enabled).
        self._reddit_off_noted = False
        # Set by the scan loop before each scan: the oldest publish time
        # (UTC) still worth fetching, LOOKBACK_MINUTES before the previous
        # scan started. None - the first scan - means LOOKBACK_MINUTES ago.
        self.window_start = None
        # url -> (time.time() scraped, text or None); see SCRAPE_CACHE_SIZE.
        # Filled from the scrape pool's threads, hence the lock.
        self._scraped = collections.OrderedDict()
        self._scraped_lock = threading.Lock()
        # Host -> time.time() its article pages may be fetched again; see
        # BLOCKED_HOST_SECONDS. Under _scraped_lock too.
        self._blocked_hosts = collections.OrderedDict()
        # Host -> refusals in a row not yet a block (REFUSALS_BEFORE_BLOCK).
        # Under _scraped_lock, bounded by MAX_BLOCKED_HOSTS.
        self._refusals = collections.OrderedDict()
        # Nitter instance -> time.time() it may be tried again, and the one
        # that answered last (tried first next time).
        self._nitter_down_until = {}
        self._nitter_last_good = None
        # Feed URL -> scans in a row it returned no entries (see
        # FEED_DEAD_AFTER_SCANS). Bounded by the number of sources.
        self._feed_misses = {}
        # Feed URLs whose last fetch raised (an HTTP error, a page that isn't
        # a feed): a run of errors is said once, on its first. Kept apart
        # from _feed_misses, which counts empty answers too - a feed that
        # was empty and then broke would never have said its error.
        # Bounded by the number of sources.
        self._feed_erroring = set()
        # Feed URLs that answer the plain request rather than the browser
        # one (see _load_feed). Bounded by the number of sources.
        self._plain_feeds = set()
        # Optional callback for a dead or recovered feed, so it shows in the
        # dashboard's log as well as the journal. Set by the backend.
        self.on_warning = None

    def _seen(self, url):
        return bool(url and self.is_seen and self.is_seen(url))

    def _seen_article(self, url, title):
        """Already analysed - under this URL, or as the same headline under
        another one."""
        if self._seen(url):
            return True
        key = title_key(title)
        return bool(key and self.is_seen_title and self.is_seen_title(key))

    def _cutoff(self, now):
        """Articles published before this are too old (see window_start)."""
        cutoff = now - datetime.timedelta(minutes=LOOKBACK_MINUTES)
        return min(cutoff, self.window_start) if self.window_start else cutoff

    def _get(self, url, timeout=15, allow_redirects=True, headers=None, with_type=False):
        """GET a URL, reading at most MAX_DOWNLOAD_BYTES of the body. With
        `with_type`, (body, the response's Content-Type or '')."""
        if edgar.is_edgar_url(url):
            # SEC 403s a browser's User-Agent; it wants one naming the caller.
            headers = dict(headers or {}, **{'User-Agent': config.SEC_USER_AGENT})
        response = self.session.get(
            url, timeout=timeout, allow_redirects=allow_redirects, stream=True,
            headers=headers,
        )
        try:
            response.raise_for_status()
            if _is_consent_wall(response.url):
                raise ConsentWall(response.url)
            chunks = []
            total = 0
            for chunk in response.iter_content(8192):
                chunks.append(chunk)
                total += len(chunk)
                if total >= MAX_DOWNLOAD_BYTES:
                    print(f"⚠ Response exceeded {MAX_DOWNLOAD_BYTES // (1024*1024)}MB, truncating: {url[:60]}...")
                    break
            body = b''.join(chunks)
            if with_type:
                return body, (getattr(response, 'headers', None) or {}).get('Content-Type') or ''
            return body
        finally:
            response.close()

    def scrape_article(self, url):
        """
        Attempts to scrape the full text of an article from its URL.

        Only failures are printed: on the VM stdout is journald, and a line
        per successful scrape was dozens of disk writes a scan.
        """
        if edgar.is_edgar_url(url):
            return self._scrape_filing(url)
        soup = None
        try:
            body = self._get(url, timeout=15)

            soup =BeautifulSoup(body, 'html.parser', parse_only=ARTICLE_STRAINER)
            # Drop the raw bytes as soon as the tree exists - with several of
            # these running concurrently, holding both at once is the peak.
            body = None
            text = ' '.join(p.get_text() for p in soup.find_all('p'))

            if text.strip():
                return text.strip()
            else:
                print(f"✗ No content extracted from: {url[:80]}...")
                return None
        except requests.exceptions.Timeout:
            print(f"✗ Timeout scraping: {url[:80]}...")
            return None
        except requests.exceptions.HTTPError as e:
            status = e.response.status_code
            if status in BLOCKING_STATUSES:
                # The site that refused, after any redirects - not
                # necessarily the one the feed linked to.
                if not self._refused(getattr(e.response, 'url', None) or url, status):
                    print(f"✗ HTTP {status} error: {url[:80]}...")
            else:
                print(f"✗ HTTP {status} error: {url[:80]}...")
            return None
        except ConsentWall:
            print(f"✗ Cookie-consent page instead of the article: {url[:80]}...")
            return None
        except Exception as e:
            print(f"✗ Failed to scrape ({type(e).__name__}): {url[:80]}...")
            return None
        finally:
            # A BeautifulSoup tree is full of parent<->child reference cycles,
            # so dropping the last name bound to it doesn't free it - it sits
            # there until the cyclic collector happens to run. decompose()
            # breaks the cycles now, which is what keeps a long-running
            # process from ratcheting upward one scan cycle at a time.
            if soup is not None:
                soup.decompose()

    def _refused(self, url, status):
        """Count a 401/403 from the site serving `url`; at
        REFUSALS_BEFORE_BLOCK in a row, leave it alone for
        BLOCKED_HOST_SECONDS. Said once per site, not once per article:
        after the pause one page is tried again, and a refusal then extends
        the pause silently. Returns whether the site is now paused (said
        or already known), so the caller prints nothing more."""
        host = _host(url)
        if not host:
            return False
        with self._scraped_lock:
            known = host in self._blocked_hosts
            if not known:
                count = self._refusals.pop(host, 0) + 1
                if count < REFUSALS_BEFORE_BLOCK:
                    self._refusals[host] = count
                    while len(self._refusals) > MAX_BLOCKED_HOSTS:
                        self._refusals.popitem(last=False)
                    return False
            self._blocked_hosts[host] = time.time() + BLOCKED_HOST_SECONDS
            self._blocked_hosts.move_to_end(host)
            while len(self._blocked_hosts) > MAX_BLOCKED_HOSTS:
                self._blocked_hosts.popitem(last=False)
        if not known:
            print(f"✗ {host} refuses article pages (HTTP {status}) - not scraping it for "
                  f"{BLOCKED_HOST_SECONDS // 3600}h; its stories are judged on the feed's "
                  f"headline and summary")
        return True

    def _scrape_filing(self, index_url):
        """The text of an 8-K's press release (or of the 8-K itself), from
        the filing index page an EDGAR feed entry links to. None on failure,
        printed like scrape_article's."""
        try:
            doc = edgar.document_url(self._get(index_url, timeout=15))
            if not doc:
                print(f"✗ No document found in filing: {index_url[:80]}...")
                return None
            return edgar.document_text(self._get(doc, timeout=15), MAX_CONTENT_CHARS)
        except requests.exceptions.HTTPError as e:
            print(f"✗ HTTP {e.response.status_code} error: {index_url[:80]}...")
        except Exception as e:
            print(f"✗ Failed to read filing ({type(e).__name__}): {index_url[:80]}...")
        return None

    def _scrape_cached(self, url):
        """scrape_article through the scrape cache: a page already scraped
        for an article still waiting to be analysed is not fetched again,
        nor is one that failed within SCRAPE_RETRY_SECONDS, nor any page on
        a site that is refusing article requests (see BLOCKED_HOST_SECONDS)."""
        now = time.time()
        host = _host(url)
        with self._scraped_lock:
            hit = self._scraped.get(url)
            if hit and (hit[1] is not None or now - hit[0] < SCRAPE_RETRY_SECONDS):
                self._scraped.move_to_end(url)
                return hit[1]
            if self._blocked_hosts.get(host, 0) > now:
                return None
        text = self.scrape_article(url)
        if text:
            text = text[:MAX_CONTENT_CHARS]
        with self._scraped_lock:
            if text:
                # Answering again: a later refusal is worth a line again.
                self._blocked_hosts.pop(host, None)
                self._refusals.pop(host, None)
            self._scraped[url] = (now, text)
            self._scraped.move_to_end(url)
            while len(self._scraped) > SCRAPE_CACHE_SIZE:
                self._scraped.popitem(last=False)
        return text

    def _scrape_many(self, articles):
        """Scrape full content for a batch of articles concurrently, in place."""
        targets = [a for a in articles
                   if a.get('url') and not a.get('content') and not _no_scrape(a['url'])]
        if not targets:
            return
        with ThreadPoolExecutor(max_workers=min(len(targets), MAX_SCRAPE_WORKERS)) as pool:
            for article, content in zip(targets, pool.map(lambda a: self._scrape_cached(a['url']), targets)):
                article['content'] = content

    def _builtin_feed_urls(self):
        return {_norm_url(url) for url, _ in self.MARKET_RSS_FEEDS}

    def _is_redundant_custom(self, source):
        """A custom source that is one of the built-in feeds and adds nothing
        to it: same URL, the built-in feeds' own "reporting" trust, and a
        global scan that fetches the built-in copy anyway. Fetching it as a
        custom source instead dodged the per-scan cap and got 10 entries
        rather than 25. One marked "opinion" does add something - its trust -
        and replaces the built-in copy instead."""
        return (config.GLOBAL_SCAN and source_trust(source) != OPINION
                and _norm_url(source.get('url')) in self._builtin_feed_urls())

    def fetch_general_market_news(self):
        """
        Fetches top business headlines from major news RSS feeds (no APIs needed).

        Feeds are polled in parallel, and only the freshest MAX_ARTICLES_PER_SCAN
        articles across all of them are scraped. Scraping every candidate and only
        afterwards slicing to that number (the previous behaviour) meant paying
        for dozens of full-page fetches that were immediately discarded.

        The survivors are picked a round at a time, newest first from each
        feed in turn, rather than by taking the newest N overall. With one
        region's wires that was the same thing; with two it is not - a busy
        hour on the US wires would fill the whole quota and the European
        stories, which are the point of polling those feeds, would be
        dropped every cycle they arrived in.
        """
        # A built-in feed the user has also added as a custom source with a
        # trust of its own is fetched there instead (see _is_redundant_custom).
        replaced = {_norm_url(s.get('url')) for s in self.source_mgr.get_sources(enabled_only=True)
                    if not self._is_redundant_custom(s)}
        feeds = [(url, name) for url, name in self.MARKET_RSS_FEEDS if _norm_url(url) not in replaced]
        if not feeds:
            return []

        by_feed = self._fetch_feeds_unscraped(feeds)
        # One story carried by two feeds (Yahoo US and Yahoo UK) is analysed
        # once: the first copy is kept, the others dropped before scraping.
        seen_titles = set()
        for name, articles in by_feed.items():
            kept = []
            for article in articles:
                key = title_key(article['title'])
                if key and key in seen_titles:
                    continue
                if key:
                    seen_titles.add(key)
                kept.append(article)
            by_feed[name] = kept

        top_articles = _interleave_newest(by_feed.values(), MAX_ARTICLES_PER_SCAN)
        self._scrape_many(top_articles)
        for article in top_articles:
            article.pop('_pub_dt', None)
        return top_articles

    def _fetch_feeds_unscraped(self, feeds, limit=25):
        """{feed name: unscraped articles} for (url, name) `feeds`, fetched
        in parallel."""
        by_feed = {}
        if not feeds:
            return by_feed
        with ThreadPoolExecutor(max_workers=len(feeds)) as pool:
            futures = {
                pool.submit(self._fetch_from_rss, feed_url, source_name, limit, None, False): source_name
                for feed_url, source_name in feeds
            }
            for future in futures:
                source_name = futures[future]
                try:
                    by_feed.setdefault(source_name, []).extend(future.result())
                except Exception as e:
                    print(f"Error fetching {source_name}: {e}")
        return by_feed

    def fetch_company_news(self, companies, per_company=10):
        """{company: recent articles mentioning it} for every company in
        `companies`. Used when GLOBAL_SCAN is off and TARGET_COMPANIES is
        populated.

        Each feed is downloaded once per scan however many companies there
        are - it used to be once per company - and a company is matched as a
        whole word, so "Meta" no longer picks up every story about metals.
        An article mentioning two companies goes to the first. Same
        fetch-then-cap-then-scrape order as fetch_general_market_news.
        """
        result = {company: [] for company in companies}
        if not companies:
            return result
        by_feed = self._fetch_feeds_unscraped(self.MARKET_RSS_FEEDS)
        pool = sorted((a for articles in by_feed.values() for a in articles),
                      key=lambda a: a['_pub_dt'], reverse=True)
        taken = set()
        for company in companies:
            pattern = re.compile(r'(?<![A-Za-z0-9])' + re.escape(company) + r'(?![A-Za-z0-9])', re.I)
            for article in pool:
                if len(result[company]) >= per_company:
                    break
                if article['url'] in taken:
                    continue
                if pattern.search(f"{article['title']} {article['description']}"):
                    result[company].append(article)
                    taken.add(article['url'])
        chosen = [a for articles in result.values() for a in articles]
        self._scrape_many(chosen)
        for article in chosen:
            article.pop('_pub_dt', None)
        return result

    def fetch_news(self, company):
        """Recent articles mentioning one company (see fetch_company_news)."""
        return self.fetch_company_news([company])[company]

    def fetch_from_custom_sources(self):
        """
        Fetch news from user-defined custom sources.
        Returns a list of articles from all enabled sources.

        Sources are fetched concurrently - each is an independent network
        round-trip (and usually a scrape on top of that), so running them one
        at a time made the whole cycle as slow as the sum of every source
        instead of the slowest one.
        """
        sources = [s for s in self.source_mgr.get_sources(enabled_only=True)
                   if not self._is_redundant_custom(s)]

        if not sources:
            return []

        def fetch_one(source):
            source_name = source.get('name', 'Unknown')
            source_url = source.get('url')
            source_type = source.get('type', 'webpage')
            try:
                if source_type == 'twitter' or self._is_nitter_url(source_url):
                    articles = self._fetch_from_nitter(source_url, source_name)
                elif source_type == 'rss' or self._is_rss_feed(source_url):
                    articles = self._fetch_from_rss(source_url, source_name)
                else:
                    articles = self._fetch_from_webpage(source_url, source_name)
            except Exception as e:
                print(f"Error fetching from {source_name}: {e}")
                return []
            # Carried to the trade decision: a story from an opinion source
            # only trades once the price has confirmed it.
            trust = source_trust(source)
            for article in articles:
                article['trust'] = trust
            return articles

        # Reddit sources go to the poller as a group - they share one request
        # budget - and it runs alongside the others as one more job.
        reddit = [s for s in sources if self._is_reddit_source(s)]
        others = [s for s in sources if s not in reddit]
        reddit = self._reddit_if_enabled(reddit)
        if not reddit and not others:
            return []

        all_articles = []
        with ThreadPoolExecutor(max_workers=min(len(sources), MAX_SCRAPE_WORKERS)) as pool:
            reddit_job = pool.submit(self._poll_reddit, reddit) if reddit else None
            for articles in pool.map(fetch_one, others):
                all_articles.extend(articles)
            if reddit_job:
                all_articles.extend(reddit_job.result())

        return all_articles

    def fetch_reddit_posts(self):
        """Poll the enabled Reddit sources alone - what the scan loop does
        between weekend scans (see StockAppBackend._wait)."""
        reddit = self._reddit_if_enabled(
            [s for s in self.source_mgr.get_sources(enabled_only=True) if self._is_reddit_source(s)])
        return self._poll_reddit(reddit) if reddit else []

    def _reddit_if_enabled(self, sources):
        """`sources` (the Reddit ones), or none while config.REDDIT_ENABLED
        is off - said once, not every scan."""
        if getattr(config, 'REDDIT_ENABLED', False):
            self._reddit_off_noted = False
            return sources
        if sources and not self._reddit_off_noted:
            self._reddit_off_noted = True
            print(f"Reddit: {len(sources)} subreddit source(s) not polled - Reddit sources are "
                  f"off (REDDIT_ENABLED, dashboard Settings)")
        return []

    def _poll_reddit(self, sources):
        """One RedditPoller.poll() over the Reddit `sources`. The poller serves
        every subreddit at once; each post takes its own subreddit's trust
        setting ("Reddit/r/<sub>")."""
        try:
            posts = self.reddit.poll(sources, self._seen)
        except Exception as e:
            print(f"Error polling Reddit: {e}")
            return []
        trust = {(parse_subreddit(s.get('url'), bare_ok=True) or '').lower(): source_trust(s)
                 for s in sources}
        for post in posts:
            sub = (post.get('source') or '').split('/r/', 1)[-1].lower()
            post['trust'] = trust.get(sub, OPINION)
        return posts

    @staticmethod
    def _is_reddit_source(source):
        return source.get('type') == 'reddit' or is_reddit_url(source.get('url'))

    def _is_nitter_url(self, url):
        """Check if URL is a Nitter instance."""
        return 'nitter' in url.lower()

    def _nitter_order(self, now):
        """Instances worth trying now: the one that answered last first, then
        the rest, leaving out any that failed within NITTER_BACKOFF_SECONDS.
        Most public instances are dead, and trying all five with a 15s
        timeout on every scan cost over a minute a scan per Twitter source."""
        order = list(self.NITTER_INSTANCES)
        if self._nitter_last_good in order:
            order.remove(self._nitter_last_good)
            order.insert(0, self._nitter_last_good)
        return [i for i in order if self._nitter_down_until.get(i, 0) <= now]

    def _fetch_from_nitter(self, nitter_url, source_name):
        """Fetch tweets from Nitter HTML page with automatic instance fallback."""
        # Extract username from the URL
        username = None
        for instance in self.NITTER_INSTANCES:
            if instance in nitter_url:
                username = nitter_url.split(instance + '/')[-1].split('/')[0].split('?')[0]
                break

        if not username:
            print(f"Could not extract username from {nitter_url}")
            return []

        for instance in self._nitter_order(time.time()):
            test_url = f"https://{instance}/{username}"
            soup = None
            try:
                soup = BeautifulSoup(self._get(test_url, timeout=15), 'html.parser')
                articles = self._parse_tweets(soup, test_url, source_name)
            except Exception as e:
                status = getattr(getattr(e, 'response', None), 'status_code', None)
                print(f"✗ Nitter {instance} failed ({status or type(e).__name__}) - "
                      f"skipping it for {NITTER_BACKOFF_SECONDS // 60} min")
                articles = None
            finally:
                if soup is not None:
                    soup.decompose()
            if articles:
                self._nitter_last_good = instance
                return articles
            self._nitter_down_until[instance] = time.time() + NITTER_BACKOFF_SECONDS

        return []

    @staticmethod
    def _parse_tweets(soup, page_url, source_name):
        """The newest tweets on a Nitter timeline page, as articles."""
        articles = []
        # Nitter uses .timeline-item for tweets
        for tweet in soup.find_all('div', class_='timeline-item')[:10]:  # 10 most recent
            try:
                tweet_content = tweet.find('div', class_='tweet-content')
                if not tweet_content:
                    continue

                text = tweet_content.get_text(strip=True)
                if not text or len(text) < 10:
                    continue

                tweet_link = tweet.find('a', class_='tweet-link')
                if tweet_link:
                    tweet_url = tweet_link.get('href', '')
                    if tweet_url.startswith('/'):
                        tweet_url = urljoin(page_url, tweet_url)
                else:
                    # Generate a unique URL based on tweet text hash
                    tweet_hash = hashlib.md5(text.encode()).hexdigest()[:8]
                    tweet_url = f"{page_url}/status/{tweet_hash}"

                tweet_date = tweet.find('span', class_='tweet-date')
                timestamp = tweet_date.get('title', '') if tweet_date else ''

                articles.append({
                    'title': text[:100] + '...' if len(text) > 100 else text,
                    'description': text,
                    'url': tweet_url,
                    'publishedAt': timestamp if timestamp else datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    'source': f"Twitter/{source_name}",
                    'content': text
                })
            except Exception as e:
                print(f"Error parsing tweet: {e}")
        return articles

    def _is_rss_feed(self, url):
        """Check if URL appears to be an RSS feed."""
        rss_indicators = ['/rss', '/feed', '.xml', '.rss', '/atom']
        return any(indicator in url.lower() for indicator in rss_indicators)

    def _fetch_from_rss(self, feed_url, source_name, limit=10, match=None, scrape=True):
        """
        Fetch articles from RSS/Atom feed.

        If `match` is given, only entries mentioning it in the title or summary
        are kept. Filtering happens before scraping so we don't download pages
        we are going to discard.

        If `scrape` is False, articles are returned with content=None and an
        extra '_pub_dt' key (the parsed publish time, for sorting) instead of
        being scraped here. Callers that fetch from several feeds and only
        keep the newest N articles overall pass scrape=False, sort by
        '_pub_dt', trim to N, and scrape only the survivors.
        """
        try:
            feed = self._load_feed(feed_url)
        except Exception as e:
            # Said once, on the first failure of a run of them: the feed is
            # then quiet until it answers again, or until it has failed
            # FEED_DEAD_AFTER_SCANS times and _note_feed reports it dead. A
            # line every scan was ~900 journal lines a day per broken feed.
            if feed_url not in self._feed_erroring:
                self._feed_erroring.add(feed_url)
                print(f"✗ Feed {source_name} failed ({_feed_error(e)}): {feed_url[:80]} - "
                      f"not repeated while it keeps failing")
            self._note_feed(feed_url, source_name, False)
            return []
        self._feed_erroring.discard(feed_url)
        self._note_feed(feed_url, source_name, bool(feed.entries))
        try:
            return self._feed_to_articles(feed, source_name, limit, match, scrape)
        except Exception as e:
            print(f"Error parsing RSS feed {feed_url}: {e}")
            return []

    def _feed_is_dead(self, feed_url):
        return self._feed_misses.get(feed_url, 0) >= FEED_DEAD_AFTER_SCANS

    def _note_feed(self, feed_url, source_name, answered):
        """Count a feed's empty fetches in a row, and say so once when the
        count reaches FEED_DEAD_AFTER_SCANS - and once when it comes back."""
        was_dead = self._feed_is_dead(feed_url)
        if answered:
            self._feed_misses.pop(feed_url, None)
            if was_dead:
                self._warn(f"✓ Feed {source_name} is returning entries again")
            return
        self._feed_misses[feed_url] = self._feed_misses.get(feed_url, 0) + 1
        if not was_dead and self._feed_is_dead(feed_url):
            self._warn(f"⚠ Feed {source_name} has returned nothing for {FEED_DEAD_AFTER_SCANS} "
                       f"scans in a row - it may have moved or died: {feed_url}")

    def dead_feeds(self):
        """URLs of the feeds currently counted as dead."""
        return [url for url in self._feed_misses if self._feed_is_dead(url)]

    def _warn(self, message):
        print(message)
        if self.on_warning:
            try:
                self.on_warning(message)
            except Exception:
                pass

    def _load_feed(self, feed_url):
        """Download a feed through the shared session and parse it.

        Asked for with the browser headers first and, when that gets an HTTP
        error or something that isn't a feed, once more with feedparser's
        own identity (PLAIN_FEED_HEADERS) - some hosts turn one away and not
        the other. Both go through _get: timeout, MAX_DOWNLOAD_BYTES cap.
        Whichever worked is tried first next scan, so a host that needs the
        plain request costs one fetch a scan, not two. A timeout, a
        connection error or a consent wall is not retried: the second
        request would fail the same way. A feed already counted dead gets
        one request a scan.

        Raises when neither request gives a readable feed - the error
        _fetch_from_rss counts towards FEED_DEAD_AFTER_SCANS.
        """
        plain_first = feed_url in self._plain_feeds
        modes = (plain_first, not plain_first)
        if self._feed_is_dead(feed_url):
            modes = modes[:1]
        error = None
        for plain in modes:
            try:
                body, content_type = self._get(
                    feed_url, timeout=15, with_type=True,
                    headers=PLAIN_FEED_HEADERS if plain else {'Accept': FEED_ACCEPT})
            except requests.exceptions.HTTPError as e:
                error = e
                continue
            feed = _parse_feed(body, content_type, feed_url)
            body = None
            if feed.entries or not feed.get('bozo'):
                if plain:
                    self._plain_feeds.add(feed_url)
                else:
                    self._plain_feeds.discard(feed_url)
                return feed
            error = FeedUnreadable(f"did not parse: {feed.get('bozo_exception')}")
        raise error

    def _feed_to_articles(self, feed, source_name, limit=10, match=None, scrape=True):
        """Turn parsed feed entries into article dicts (see _fetch_from_rss)."""
        articles = []
        cutoff = self._cutoff(datetime.datetime.now(datetime.timezone.utc))

        for entry in feed.entries[:limit]:
            # Check if recent (within lookback period)
            pub_date = entry.get('published_parsed') or entry.get('updated_parsed')
            pub_datetime = None
            if pub_date:
                try:
                    pub_datetime = datetime.datetime(*pub_date[:6], tzinfo=pytz.UTC)
                except (TypeError, ValueError):
                    pub_datetime = None
            if pub_datetime and pub_datetime < cutoff:
                continue

            link = clean_url(entry.get('link'))
            title = _clean_title(' '.join((entry.get('title') or '').split()), link)
            summary = _strip_html(entry.get('summary', ''))
            if edgar.is_edgar_url(link):
                # Routine filings are dropped by their item numbers before
                # any download; the rest get a headline saying what was filed.
                items = edgar.items(summary)
                if not edgar.is_material(items):
                    continue
                title = edgar.headline(title, items)
            if not link or self._seen_article(link, title) or is_noise_headline(title, link):
                continue
            if is_unlisted_wire_item(link, title, summary, entry.get('tags')):
                continue

            if match:
                haystack = f"{title} {summary}".lower()
                if match.lower() not in haystack:
                    continue

            article = {
                'title': title,
                'description': summary,
                'url': link,
                'publishedAt': entry.get('published', ''),
                # Parsed, UTC. Survives the '_pub_dt' cleanup below: the
                # prompt reports the article's age, and the trade check
                # measures how far the price has moved since this moment.
                'published_ts': pub_datetime.isoformat() if pub_datetime else None,
                'source': f"Custom/{source_name}",
                'content': None,
                '_pub_dt': pub_datetime or datetime.datetime.min.replace(tzinfo=pytz.UTC),
            }
            articles.append(article)

        if scrape:
            self._scrape_many(articles)
            for article in articles:
                article.pop('_pub_dt', None)

        return articles

    def _fetch_from_webpage(self, url, source_name):
        """Fetch articles from a regular webpage."""
        soup = None
        try:
            body = self._get(url, timeout=15)
            # A source typed in as "webpage" is often really a feed URL that
            # the name-based check couldn't tell apart. Parsed as HTML, a
            # feed has no <h2 a>-style links and yields nothing every cycle.
            if _looks_like_feed(body):
                return self._feed_to_articles(feedparser.parse(body), source_name)

            soup = BeautifulSoup(body, 'html.parser')
            body = None
            articles = []

            # Try to find RSS feed link first
            rss_link = soup.find('link', type='application/rss+xml')
            if rss_link and rss_link.get('href'):
                rss_url = urljoin(url, rss_link['href'])
                # This URL came out of the page we just fetched, not from the
                # user, so don't let it aim the scraper at internal hosts.
                if not is_public_url(rss_url):
                    print(f"✗ Ignoring non-public feed URL advertised by page: {rss_url[:60]}...")
                    return []
                return self._fetch_from_rss(rss_url, source_name)

            # Extract article links from page
            article_elements = self._extract_article_links(soup, url)
            soup.decompose()
            soup = None

            source_host = (urlparse(url).hostname or '').lower()
            for elem in article_elements:
                if len(articles) >= 5:  # Limit to 5 articles per source
                    break
                title = elem.get('title', '')
                link = clean_url(elem.get('url', ''))

                if not title or not link:
                    continue

                if self._seen_article(link, title) or is_noise_headline(title, link):
                    continue

                # Discovered inside the page, so held to the same rule as a
                # discovered feed link - except on the source's own host,
                # which the user chose (a self-hosted page on the LAN).
                if (urlparse(link).hostname or '').lower() != source_host and not is_public_url(link):
                    print(f"✗ Ignoring non-public article link on {source_name}: {link[:60]}...")
                    continue

                articles.append({
                    'title': title,
                    'description': '',
                    'url': link,
                    'publishedAt': datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    'source': f"Custom/{source_name}",
                    'content': None
                })

            # Scrape the survivors concurrently rather than one page at a
            # time; a page with no extractable text is dropped, as before.
            self._scrape_many(articles)
            return [a for a in articles if a['content']]

        except Exception as e:
            print(f"Error fetching webpage {url}: {e}")
            return []
        finally:
            # A full-page tree, not the <p>-only one scrape_article builds -
            # break its reference cycles now rather than at the next gc.
            if soup is not None:
                soup.decompose()

    def _extract_article_links(self, soup, base_url):
        """Extract article links from webpage using common patterns."""
        articles = []

        # Common article containers
        selectors = [
            'article a',
            'h2 a',
            'h3 a',
            '.article a',
            '.story a',
            '.news-item a',
            '[class*="headline"] a',
            '[class*="title"] a'
        ]

        seen_urls = set()

        for selector in selectors:
            links = soup.select(selector)

            for link in links:
                href = link.get('href')
                if not href:
                    continue

                # Make absolute URL
                full_url = urljoin(base_url, href)

                # Skip duplicates and non-article URLs
                if full_url in seen_urls:
                    continue
                if any(skip in full_url.lower() for skip in ['#', 'javascript:', 'mailto:', '/tag/', '/category/']):
                    continue

                # Get title
                title = link.get_text(strip=True)
                if not title or len(title) < 10:
                    continue

                articles.append({
                    'title': title,
                    'url': full_url
                })
                seen_urls.add(full_url)

                if len(articles) >= 10:
                    break

            if len(articles) >= 10:
                break

        return articles
