"""Tests for the two token savers of Dec 2026: the cloud engine's headline
triage (cloud_analyzer.CloudAnalyzer._triage) and the press-release wire
filter (news_collector.is_unlisted_wire_item). No network.

Run from the project root:  python -m pytest tests -q
"""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cloud_analyzer  # noqa: E402
import config  # noqa: E402
import llm_prompts  # noqa: E402
from news_collector import is_unlisted_wire_item  # noqa: E402

FULL = '{"is_relevant": true, "ticker": "V", "impact": "HIGH"}'


class Scripted:
    """A provider that answers the triage and the full prompt from scripts,
    recording which was asked."""

    def __init__(self, triage, full=FULL):
        self.triage, self.full, self.asked = triage, full, []

    def complete(self, prompt, system=None):
        kind = "triage" if prompt.startswith(llm_prompts.TRIAGE_INSTRUCTIONS) else "full"
        self.asked.append(kind)
        return self.triage if kind == "triage" else self.full


def analyzer(*providers):
    a = cloud_analyzer.CloudAnalyzer.__new__(cloud_analyzer.CloudAnalyzer)
    a.ai_log_callback = lambda m: None
    a.providers = [(f"m{i}", p) for i, p in enumerate(providers)]
    return a


ARTICLE = {"title": "Visa completes acquisition of BioCatch", "description": "Visa (NYSE: V) ...",
           "url": "https://example.com/a"}


class HeadlineTriageTest(unittest.TestCase):

    def setUp(self):
        patcher = mock.patch.object(config, "CLOUD_HEADLINE_TRIAGE", True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_no_skips_the_full_prompt(self):
        p = Scripted('{"relevant": false}')
        self.assertIsNone(analyzer(p).analyze_article("X", ARTICLE, []))
        self.assertEqual(p.asked, ["triage"])

    def test_a_yes_goes_on_and_is_recorded_on_the_analysis(self):
        p = Scripted('{"relevant": true}')
        data = analyzer(p).analyze_article("X", ARTICLE, [])
        self.assertEqual(p.asked, ["triage", "full"])
        self.assertEqual(data["prompt_version"],
                         f"{llm_prompts.PROMPT_VERSION}+{llm_prompts.TRIAGE_VERSION}")

    def test_no_usable_answer_goes_on_to_the_full_prompt(self):
        for reply in (None, "not json", '{"something": "else"}'):
            with self.subTest(reply=reply):
                p = Scripted(reply)
                self.assertIsNotNone(analyzer(p).analyze_article("X", ARTICLE, []))
                self.assertEqual(p.asked, ["triage", "full"])

    def test_only_the_first_model_is_asked_to_triage(self):
        first, second = Scripted(None, full=None), Scripted('{"relevant": false}')
        analyzer(first, second).analyze_article("X", ARTICLE, [])
        self.assertEqual(first.asked[0], "triage")
        self.assertNotIn("triage", second.asked)

    def test_reddit_posts_are_not_triaged(self):
        p = Scripted('{"relevant": false}')
        post = dict(ARTICLE, source="Reddit/r/stocks")
        with mock.patch.object(cloud_analyzer, "is_reddit_article", return_value=True):
            data = analyzer(p).analyze_article("X", post, [])
        self.assertEqual(p.asked, ["full"])
        self.assertEqual(data["prompt_version"], llm_prompts.PROMPT_VERSION)

    def test_switched_off(self):
        p = Scripted('{"relevant": false}')
        with mock.patch.object(config, "CLOUD_HEADLINE_TRIAGE", False):
            data = analyzer(p).analyze_article("X", ARTICLE, [])
        self.assertEqual(p.asked, ["full"])
        self.assertEqual(data["prompt_version"], llm_prompts.PROMPT_VERSION)

    def test_the_triage_reads_the_summary_not_the_page(self):
        article = dict(ARTICLE, description="word " * 500, content="SCRAPED BODY " * 100)
        prompt = llm_prompts.build_triage_prompt(article, ["AAPL"])
        self.assertNotIn("SCRAPED", prompt)
        self.assertIn("AAPL", prompt)
        self.assertLess(len(prompt) - len(llm_prompts.TRIAGE_INSTRUCTIONS),
                        llm_prompts.TRIAGE_SUMMARY_CHARS + 200)
        self.assertIsNone(llm_prompts.build_triage_prompt({"title": "  "}))


class WireFilterTest(unittest.TestCase):

    def setUp(self):
        patcher = mock.patch.object(config, "WIRE_LISTED_ONLY", True, create=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    PRN = "https://www.prnewswire.com/news-releases/some-release-302955732.html"
    BW = "http://www.businesswire.com/news/home/20261130853363/{}/?feedref=x"
    GNW = "https://www.globenewswire.com/news-release/2026/12/02/3414235/0/{}/cnh-announces.html"

    def test_a_release_naming_no_listing_is_dropped(self):
        self.assertTrue(is_unlisted_wire_item(
            self.PRN, "FARM AID DISTRIBUTES MORE THAN $1.4 MILLION IN 2026 GRANTS",
            "Farm Aid announced grants to family farm organizations..."))

    def test_a_release_naming_its_listing_is_kept(self):
        for summary in ("Cracker Barrel Old Country Store, Inc. (Nasdaq: CBRL) today reported",
                        "Visa Inc. (NYSE: V) completed", "Archer Aviation (NYSE:ACHR)",
                        "Nokia (Nasdaq Helsinki: NOKIA)", "SAP SE (Xetra: SAP)",
                        "Shell plc (LSE: SHEL)", "Barrick (TSX: ABX)"):
            with self.subTest(summary=summary):
                self.assertFalse(is_unlisted_wire_item(self.PRN, "Results", summary))

    def test_a_globenewswire_stock_tag_counts_as_a_listing(self):
        tags = [{"term": "NYSE:CNH", "scheme": "https://www.globenewswire.com/rss/stock"}]
        self.assertFalse(is_unlisted_wire_item(self.GNW.format("en"), "CNH prices notes", "", tags))
        self.assertTrue(is_unlisted_wire_item(self.GNW.format("en"), "CNH prices notes", "",
                                              [{"term": "Press releases", "scheme": None}]))

    def test_translations_are_dropped_even_with_a_listing(self):
        for lang in ("de", "ja", "zh-CN", "zh-HK", "fr", "nl"):
            with self.subTest(lang=lang):
                self.assertTrue(is_unlisted_wire_item(
                    self.BW.format(lang), "Visa schließt Übernahme ab", "Visa (NYSE: V)"))
        self.assertFalse(is_unlisted_wire_item(
            self.BW.format("en"), "Visa completes acquisition", "Visa (NYSE: V)"))
        self.assertTrue(is_unlisted_wire_item(self.GNW.format("fr"), "VINCI : DECLARATION", "",
                                              [{"scheme": "https://www.globenewswire.com/rss/stock"}]))

    def test_other_sources_are_left_alone(self):
        self.assertFalse(is_unlisted_wire_item(
            "https://www.cnbc.com/2026/12/02/fed-holds-rates.html", "Fed holds rates", ""))
        self.assertFalse(is_unlisted_wire_item(
            "https://www.sec.gov/Archives/edgar/data/1/2/3.htm", "8-K: Item 1.01", ""))

    def test_switched_off(self):
        with mock.patch.object(config, "WIRE_LISTED_ONLY", False):
            self.assertFalse(is_unlisted_wire_item(self.PRN, "FARM AID GRANTS", ""))
            self.assertFalse(is_unlisted_wire_item(self.BW.format("de"), "Visa", ""))


if __name__ == "__main__":
    unittest.main()
