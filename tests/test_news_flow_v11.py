"""Strategy v11's news flow: Investing.com back, takeover scoops polled,
neither scraped, and the headline triage recorded and audited
(triage_log). No network.

Run from the project root:  python -m pytest tests -q
"""

import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cloud_analyzer  # noqa: E402
import config  # noqa: E402
import news_collector  # noqa: E402
import strategy  # noqa: E402
import triage_log  # noqa: E402
from news_collector import NewsCollector  # noqa: E402
from test_token_savers import ARTICLE, Scripted, analyzer  # noqa: E402

GOOGLE = 'https://news.google.com/rss/articles/CBMiabc?oc=5'


class FeedsTest(unittest.TestCase):

    def setUp(self):
        self._saved = config.SCAN_TAKEOVER_SCOOPS
        self.addCleanup(setattr, config, 'SCAN_TAKEOVER_SCOOPS', self._saved)

    def test_version(self):
        self.assertEqual(strategy.STRATEGY_VERSION, "v11")

    def test_takeover_scoops_follow_the_setting(self):
        collector = NewsCollector()
        config.SCAN_TAKEOVER_SCOOPS = True
        self.assertIn('Takeover scoops (Google News)', [n for _, n in collector.MARKET_RSS_FEEDS])
        config.SCAN_TAKEOVER_SCOOPS = False
        self.assertNotIn('Takeover scoops (Google News)', [n for _, n in collector.MARKET_RSS_FEEDS])

    def test_google_news_title_loses_its_publisher(self):
        self.assertEqual(
            news_collector._clean_title("Couche-Tard in talks to acquire Cumberland Farms - Reuters", GOOGLE),
            "Couche-Tard in talks to acquire Cumberland Farms")
        # Only Google's: another feed's " - " is part of the headline.
        self.assertEqual(news_collector._clean_title("Bid - for real", "https://www.cnbc.com/a"),
                         "Bid - for real")

    def test_investing_and_google_links_are_not_scraped(self):
        collector = NewsCollector()
        scraped = []
        collector._scrape_cached = lambda url: scraped.append(url) or "text"
        articles = [{'url': 'https://www.investing.com/news/stock-market-news/x'},
                    {'url': GOOGLE}, {'url': 'https://www.cnbc.com/2026/12/07/x.html'}]
        collector._scrape_many(articles)
        self.assertEqual(scraped, ['https://www.cnbc.com/2026/12/07/x.html'])
        self.assertIsNone(articles[0].get('content'))
        self.assertIsNone(articles[1].get('content'))


class TriageAuditTest(unittest.TestCase):

    def setUp(self):
        for name, value in (('CLOUD_HEADLINE_TRIAGE', True), ('CLOUD_TRIAGE_AUDIT_PCT', 0.05)):
            patcher = mock.patch.object(config, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _run(self, roll, full=None):
        p = Scripted('{"relevant": false}', **({'full': full} if full else {}))
        a = analyzer(p)
        seen = []
        a.on_triaged_out = lambda article, audit: seen.append(audit)
        with mock.patch.object(cloud_analyzer.random, 'random', return_value=roll):
            result = a.analyze_article("X", ARTICLE, [])
        return p, result, seen

    def test_a_drop_not_audited_is_recorded_without_a_verdict(self):
        p, result, seen = self._run(0.9)
        self.assertIsNone(result)
        self.assertEqual(p.asked, ["triage"])
        self.assertEqual(seen, [None])

    def test_an_audited_drop_gets_the_full_analysis_and_is_acted_on(self):
        p, result, seen = self._run(0.01)
        self.assertEqual(p.asked, ["triage", "full"])
        self.assertEqual(result['prompt_version'], "p2+t1a")
        self.assertEqual(seen[0]['relevant'], True)
        self.assertEqual(seen[0]['impact'], "HIGH")
        self.assertTrue(triage_log.missed(seen[0]))

    def test_an_audited_drop_the_full_analysis_agrees_with(self):
        p, result, seen = self._run(0.01, full='{"is_relevant": false}')
        self.assertIsNone(result)
        self.assertEqual(seen, [{'relevant': False, 'impact': None, 'sentiment': None, 'ticker': None}])
        self.assertFalse(triage_log.missed(seen[0]))

    def test_audit_off(self):
        with mock.patch.object(config, 'CLOUD_TRIAGE_AUDIT_PCT', 0):
            p, result, seen = self._run(0.0)
        self.assertEqual(p.asked, ["triage"])

    def test_a_pass_is_not_recorded(self):
        p = Scripted('{"relevant": true}')
        a = analyzer(p)
        seen = []
        a.on_triaged_out = lambda *args: seen.append(args)
        a.analyze_article("X", ARTICLE, [])
        self.assertEqual(seen, [])


class TriageLogTest(unittest.TestCase):

    def test_records_are_capped_saved_and_summarised(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'triage_skips.json')
            log = triage_log.TriageLog(filename=path, log=lambda m: None)
            with mock.patch.object(triage_log, 'MAX_RECORDS', 3):
                for i in range(4):
                    log.record(f"t{i}", {'title': f"h{i}", 'url': f"u{i}"})
                log.record("t4", {'title': "lost one"},
                           {'relevant': True, 'impact': 'HIGH', 'sentiment': 'POSITIVE', 'ticker': 'X'})
            records = triage_log.load(path)
            self.assertEqual([r['title'] for r in records], ["h2", "h3", "lost one"])
            s = triage_log.summary(records)
            self.assertEqual((s['skipped'], s['audited'], s['relevant'], s['missed']), (3, 1, 1, 1))
            self.assertEqual(s['missed_titles'], ["lost one"])


if __name__ == "__main__":
    unittest.main()
