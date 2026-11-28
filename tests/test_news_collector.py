"""Tests for what the collector takes to be an article's text, and for which
feeds and articles a scan keeps. No network: the session is replaced by a
fake one and the feeds below are plain dicts.

Run from the project root:  py -m unittest discover -s tests
"""

import datetime
import os
import sys
import tempfile
import unittest
from unittest import mock

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
import news_collector  # noqa: E402
from news_collector import (MAX_ARTICLES_PER_SCAN, NewsCollector,  # noqa: E402
                            _interleave_newest, _is_consent_wall)
from source_manager import SourceManager  # noqa: E402


class _Response:
    def __init__(self, url, body):
        self.url = url
        self._body = body

    def raise_for_status(self):
        pass

    def iter_content(self, size):
        yield self._body

    def close(self):
        pass


class _Session:
    """Answers every GET as if it had been redirected to `final_url`."""

    def __init__(self, final_url, body):
        self.final_url = final_url
        self.body = body

    def get(self, url, **kwargs):
        return _Response(self.final_url, self.body)


class ConsentWallTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.collector = NewsCollector(source_mgr=SourceManager(os.path.join(tmp.name, 'sources.json')))

    def test_consent_hosts(self):
        self.assertTrue(_is_consent_wall("https://consent.yahoo.com/v2/collectConsent?sessionId=x"))
        self.assertTrue(_is_consent_wall("https://guce.yahoo.com/consent?done=https%3A%2F%2Ffinance.yahoo.com"))
        self.assertFalse(_is_consent_wall("https://finance.yahoo.com/news/some-story.html"))
        self.assertFalse(_is_consent_wall("https://www.cnbc.com/2026/09/14/consent-decree.html"))
        self.assertFalse(_is_consent_wall(None))

    def test_a_consent_page_is_not_the_article(self):
        # Yahoo from an EU address: every article redirects to the same
        # cookie notice, which used to be analysed as the story.
        self.collector.session = _Session("https://consent.yahoo.com/v2/collectConsent?sessionId=x",
                                          b"<p>Your privacy is important to us. We use cookies.</p>")
        self.assertIsNone(self.collector.scrape_article("https://finance.yahoo.com/news/story.html"))

    def test_an_ordinary_page_is(self):
        self.collector.session = _Session("https://finance.yahoo.com/news/story.html",
                                          b"<p>Acme beat estimates.</p><p>Shares rose.</p>")
        self.assertEqual(self.collector.scrape_article("https://finance.yahoo.com/news/story.html"),
                         "Acme beat estimates. Shares rose.")


class FeedShareTests(unittest.TestCase):
    """Which articles survive the per-scan cap when several feeds compete."""

    @staticmethod
    def _feed(prefix, count, newest_minutes_ago):
        base = datetime.datetime(2026, 9, 10, 12, tzinfo=datetime.timezone.utc)
        return [{'title': f"{prefix}{i}",
                 '_pub_dt': base - datetime.timedelta(minutes=newest_minutes_ago + i)}
                for i in range(count)]

    def titles(self, groups, limit):
        return [a['title'] for a in _interleave_newest(groups, limit)]

    def test_every_feed_gets_a_turn_before_any_gets_seconds(self):
        # The busy feed's stories are all newer than the quiet one's, which
        # under a plain newest-first cut would take the whole quota.
        busy = self._feed("us", 10, 1)
        quiet = self._feed("eu", 3, 30)
        picked = self.titles([busy, quiet], 4)
        self.assertEqual(sorted(picked), ["eu0", "eu1", "us0", "us1"])

    def test_a_short_feed_does_not_waste_the_quota(self):
        picked = self.titles([self._feed("us", 10, 1), self._feed("eu", 1, 30)], 5)
        self.assertEqual(sorted(picked), ["eu0", "us0", "us1", "us2", "us3"])

    def test_newest_first_overall(self):
        picked = _interleave_newest([self._feed("us", 3, 1), self._feed("eu", 3, 2)], 6)
        self.assertEqual([a['title'] for a in picked],
                         ["us0", "eu0", "us1", "eu1", "us2", "eu2"])

    def test_empty_feeds_are_ignored(self):
        self.assertEqual(self.titles([[], self._feed("eu", 2, 1), []], 5), ["eu0", "eu1"])
        self.assertEqual(_interleave_newest([], MAX_ARTICLES_PER_SCAN), [])


class BuiltInFeedTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.collector = NewsCollector(source_mgr=SourceManager(os.path.join(tmp.name, 'sources.json')))
        self._saved = config.SCAN_EUROPE
        self.addCleanup(setattr, config, 'SCAN_EUROPE', self._saved)

    def test_europe_is_polled_when_it_is_on(self):
        config.SCAN_EUROPE = True
        names = [name for _, name in self.collector.MARKET_RSS_FEEDS]
        self.assertIn('CNBC Top News', names)
        self.assertIn('FT Companies', names)

    def test_europe_is_skipped_when_it_is_off(self):
        config.SCAN_EUROPE = False
        names = [name for _, name in self.collector.MARKET_RSS_FEEDS]
        self.assertIn('CNBC Top News', names)
        self.assertNotIn('FT Companies', names)




class ScrapeCacheTest(unittest.TestCase):
    """A page scraped for an article that wasn't analysed yet (the engine
    down) is not downloaded again on the next scan."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.collector = NewsCollector(source_mgr=SourceManager(os.path.join(tmp.name, 'sources.json')))
        self.gets = 0
        outer = self

        class Counting(_Session):
            def get(self, url, **kwargs):
                outer.gets += 1
                return super().get(url, **kwargs)

        self.collector.session = Counting("https://news.example.com/a", b"<p>" + b"x" * 9000 + b"</p>")

    def test_second_scrape_comes_from_the_cache(self):
        first = [{'url': "https://news.example.com/a", 'content': None}]
        second = [{'url': "https://news.example.com/a", 'content': None}]
        self.collector._scrape_many(first)
        self.collector._scrape_many(second)
        self.assertEqual(self.gets, 1)
        self.assertEqual(second[0]['content'], first[0]['content'])

    def test_kept_text_is_trimmed(self):
        from news_collector import MAX_CONTENT_CHARS
        articles = [{'url': "https://news.example.com/a", 'content': None}]
        self.collector._scrape_many(articles)
        self.assertEqual(len(articles[0]['content']), MAX_CONTENT_CHARS)


RSS = (b'<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>'
       b'<item><title>Acme agrees to buy Globex for cash</title><link>https://news.example.com/a</link>'
       b'</item></channel></rss>')


class _FeedResponse:
    """A streamed response with a status code and headers."""

    def __init__(self, url, status, body=b"", content_type="application/rss+xml"):
        self.url = url
        self.status_code = status
        self.headers = {"Content-Type": content_type} if content_type else {}
        self._body = body
        self.read = 0

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(f"{self.status_code}", response=self)

    def iter_content(self, size):
        body = self._body
        while body:
            self.read += len(body[:size])
            yield body[:size]
            body = body[size:]

    def close(self):
        pass


class _FeedSession:
    """Answers the browser request with `browser` and the plain one (no
    Referer header, feedparser's User-Agent) with `plain`: (status, body)."""

    def __init__(self, browser, plain, content_type="application/rss+xml"):
        self.browser, self.plain, self.content_type = browser, plain, content_type
        self.calls = []

    def get(self, url, headers=None, **kwargs):
        plain = (headers or {}).get('User-Agent', '').startswith('feedparser')
        self.calls.append("plain" if plain else "browser")
        assert kwargs.get('timeout'), "every fetch needs a timeout"
        status, body = self.plain if plain else self.browser
        return _FeedResponse(url, status, body, self.content_type)


class FeedFallbackTest(unittest.TestCase):
    """_load_feed's second request, and what a feed that keeps failing logs."""

    URL = "https://feeds.example.com/business"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.collector = NewsCollector(source_mgr=SourceManager(os.path.join(tmp.name, 'sources.json')))
        self.collector.window_start = None
        self.warnings = []
        self.collector.on_warning = self.warnings.append
        # feedparser must only ever be handed bytes, never told to fetch a
        # URL itself (urllib: no size cap).
        real_parse = news_collector.feedparser.parse

        def bytes_only(source, *args, **kwargs):
            self.assertIsInstance(source, bytes)
            return real_parse(source, *args, **kwargs)

        patcher = mock.patch.object(news_collector.feedparser, 'parse', bytes_only)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_plain_request_rescues_a_host_that_rejects_the_browser_headers(self):
        session = _FeedSession(browser=(406, b"Not Acceptable"), plain=(200, RSS))
        self.collector.session = session
        self.assertEqual(len(self.collector._load_feed(self.URL).entries), 1)
        self.assertEqual(session.calls, ["browser", "plain"])
        # Remembered: the next scan goes straight to the request that works.
        session.calls.clear()
        self.collector._load_feed(self.URL)
        self.assertEqual(session.calls, ["plain"])

    def test_an_error_neither_request_fixes_counts_towards_dead(self):
        session = _FeedSession(browser=(406, b""), plain=(406, b""))
        self.collector.session = session
        with mock.patch('builtins.print') as printed:
            for _ in range(news_collector.FEED_DEAD_AFTER_SCANS + 10):
                self.assertEqual(self.collector._fetch_from_rss(self.URL, "Example", scrape=False), [])
        lines = [str(c.args[0]) for c in printed.call_args_list]
        # One line when it starts failing, one when it is reported dead.
        self.assertEqual(len(lines), 2, lines)
        self.assertIn("HTTP 406", lines[0])
        self.assertEqual(len(self.warnings), 1)
        self.assertEqual(self.collector.dead_feeds(), [self.URL])
        # Dead: one request a scan, not two.
        session.calls.clear()
        self.collector._fetch_from_rss(self.URL, "Example", scrape=False)
        self.assertEqual(len(session.calls), 1)

    def test_an_empty_feed_that_starts_failing_says_its_first_error(self):
        empty = (b'<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>'
                 b'</channel></rss>')
        session = _FeedSession(browser=(200, empty), plain=(200, empty))
        self.collector.session = session
        with mock.patch('builtins.print') as printed:
            for _ in range(3):
                self.collector._fetch_from_rss(self.URL, "Example", scrape=False)
            self.assertEqual(printed.call_count, 0)
            session.browser = session.plain = (503, b"")
            for _ in range(3):
                self.collector._fetch_from_rss(self.URL, "Example", scrape=False)
            self.assertEqual(printed.call_count, 1)
            self.assertIn("HTTP 503", printed.call_args.args[0])
            # Answering (even empty) ends the run: the next error is said again.
            session.browser = session.plain = (200, empty)
            self.collector._fetch_from_rss(self.URL, "Example", scrape=False)
            session.browser = session.plain = (500, b"")
            self.collector._fetch_from_rss(self.URL, "Example", scrape=False)
            self.assertEqual(printed.call_count, 2)

    def test_page_that_is_not_a_feed_is_retried_and_counted(self):
        self.collector.session = _FeedSession(browser=(200, b"<html><p>blocked</p>"),
                                              plain=(200, b"<html><p>blocked</p>"),
                                              content_type="text/html")
        with self.assertRaises(news_collector.FeedUnreadable):
            self.collector._load_feed(self.URL)

    def test_missing_content_type_still_parses(self):
        # Business Wire, at times: "did not parse (no Content-type specified)".
        session = _FeedSession(browser=(200, RSS), plain=(500, b""), content_type=None)
        self.collector.session = session
        feed = self.collector._load_feed(self.URL)
        self.assertEqual(len(feed.entries), 1)
        self.assertFalse(feed.get('bozo'))
        self.assertEqual(session.calls, ["browser"])

    def test_fallback_download_is_capped(self):
        huge = RSS + b" " * (3 * news_collector.MAX_DOWNLOAD_BYTES)
        responses = []

        class Capped(_FeedSession):
            def get(self, url, headers=None, **kwargs):
                response = super().get(url, headers=headers, **kwargs)
                responses.append(response)
                return response

        self.collector.session = Capped(browser=(403, b""), plain=(200, huge))
        with mock.patch('builtins.print'):
            self.collector._load_feed(self.URL)
        self.assertLess(responses[-1].read, news_collector.MAX_DOWNLOAD_BYTES + 8192 + 1)


class FeedCharsetTest(unittest.TestCase):
    """A wrong charset in the HTTP header must not override the encoding the
    feed declares itself (curly quotes coming out as "â€™")."""

    TITLE = "Acme’s café — “deal”"

    def body(self, declaration='<?xml version="1.0" encoding="utf-8"?>', encoding='utf-8'):
        return (f'{declaration}<rss version="2.0"><channel><title>t</title><item>'
                f'<title>{self.TITLE}</title><link>https://news.example.com/a</link>'
                f'</item></channel></rss>').encode(encoding)

    def title(self, body, content_type):
        feed = news_collector._parse_feed(body, content_type, "https://feeds.example.com/x")
        return feed.entries[0].title

    def test_declared_utf8_wins_over_a_wrong_header_charset(self):
        for content_type in ('text/xml; charset=ISO-8859-1', 'text/xml; charset=windows-1252',
                             'application/rss+xml; charset=windows-1252',
                             'application/rss+xml; charset=iso-8859-2'):
            with self.subTest(content_type=content_type):
                self.assertEqual(self.title(self.body(), content_type), self.TITLE)

    def test_header_charset_still_counts_without_a_declaration(self):
        title = "Acme Łódź deal"
        body = (f'<rss version="2.0"><channel><title>t</title><item><title>{title}</title>'
                f'<link>https://news.example.com/a</link></item></channel></rss>').encode('iso-8859-2')
        feed = news_collector._parse_feed(body, 'application/rss+xml; charset=iso-8859-2', "https://x/f")
        self.assertEqual(feed.entries[0].title, title)

    def test_a_missing_header_is_still_filled_in(self):
        feed = news_collector._parse_feed(self.body(), '', "https://x/f")
        self.assertEqual(feed.entries[0].title, self.TITLE)
        self.assertFalse(feed.get('bozo'))


class BlockedHostTest(unittest.TestCase):
    """A site that 403s/401s article pages (FT, MarketWatch) is not asked
    for every one of its stories, and is mentioned once, not per story."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.collector = NewsCollector(source_mgr=SourceManager(os.path.join(tmp.name, 'sources.json')))
        self.status = 403
        self.gets = []
        # Link -> where the site redirects it (the response's final URL).
        self.redirects = {}
        outer = self

        class Session:
            def get(self, url, **kwargs):
                outer.gets.append(url)
                final = outer.redirects.get(url, url)
                status = outer.status(final) if callable(outer.status) else outer.status
                return _FeedResponse(final, status, b"<p>Acme beat estimates and raised its outlook.</p>",
                                     "text/html")

        self.collector.session = Session()

    def scrape(self, *urls):
        articles = [{'url': u, 'content': None} for u in urls]
        self.collector._scrape_many(articles)
        return [a['content'] for a in articles]

    def test_refused_site_is_left_alone(self):
        with mock.patch('builtins.print') as printed:
            self.assertEqual(self.scrape("https://www.ft.com/content/1"), [None])
            self.assertEqual(self.scrape("https://www.ft.com/content/2"), [None])
            self.assertEqual(self.scrape("https://www.ft.com/content/3", "https://www.ft.com/content/4"),
                             [None, None])
        self.assertEqual(self.gets, ["https://www.ft.com/content/1", "https://www.ft.com/content/2"])
        # The first refusal like any HTTP error, then the pause, once.
        self.assertEqual(printed.call_count, 2)
        self.assertIn("HTTP 403 error", printed.call_args_list[0].args[0])
        self.assertIn("www.ft.com refuses", printed.call_args.args[0])

    def test_one_refusal_is_not_a_block(self):
        with mock.patch('builtins.print'):
            self.scrape("https://www.cnbc.com/a")
            self.status = 200
            self.assertTrue(self.scrape("https://www.cnbc.com/b")[0])
            # Read in between: the count starts again.
            self.status = 403
            self.scrape("https://www.cnbc.com/c")
            self.scrape("https://www.cnbc.com/d")
        self.assertEqual(len(self.gets), 4)

    def test_the_site_that_refused_is_blocked_not_the_one_linking_to_it(self):
        # Yahoo's links redirect to the publisher; the publisher refuses.
        self.redirects = {f"https://finance.yahoo.com/news/{n}": f"https://www.paywalled.example/{n}"
                          for n in range(3)}
        self.status = lambda final: 403 if 'paywalled' in final else 200
        with mock.patch('builtins.print') as printed:
            self.scrape("https://finance.yahoo.com/news/0")
            self.scrape("https://finance.yahoo.com/news/1")
            self.assertIn("www.paywalled.example refuses", printed.call_args.args[0])
            self.assertTrue(self.scrape("https://finance.yahoo.com/news/own-story")[0])
            self.assertEqual(self.scrape("https://www.paywalled.example/direct"), [None])
        self.assertNotIn("https://www.paywalled.example/direct", self.gets)

    def test_tried_again_after_the_pause_and_quiet_if_still_refused(self):
        with mock.patch('builtins.print') as printed, mock.patch.object(news_collector.time, 'time') as clock:
            clock.return_value = 1000.0
            self.scrape("https://www.marketwatch.com/story/a")
            self.scrape("https://www.marketwatch.com/story/a2")
            self.assertEqual(printed.call_count, 2)
            clock.return_value = 1000.0 + news_collector.BLOCKED_HOST_SECONDS + 1
            # After the pause one refusal renews it, silently.
            self.scrape("https://www.marketwatch.com/story/b")
            self.scrape("https://www.marketwatch.com/story/b2")
            self.assertEqual(len(self.gets), 3)
            self.assertEqual(printed.call_count, 2)
            # Answering again: scraped, and a later refusal is reported anew.
            clock.return_value += news_collector.BLOCKED_HOST_SECONDS + 1
            self.status = 200
            self.assertTrue(self.scrape("https://www.marketwatch.com/story/c")[0])
            self.status = 401
            self.scrape("https://www.marketwatch.com/story/d")
            self.scrape("https://www.marketwatch.com/story/e")
            self.assertEqual(printed.call_count, 4)
            self.assertIn("refuses", printed.call_args.args[0])

    def test_other_errors_are_not_a_block(self):
        self.status = 500
        with mock.patch('builtins.print'):
            self.scrape("https://www.cnbc.com/a")
            self.scrape("https://www.cnbc.com/b")
        self.assertEqual(len(self.gets), 2)


if __name__ == "__main__":
    unittest.main()
