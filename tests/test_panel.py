"""Tests for the agent panel (panel.py, issue #12). No network: the
models are stand-ins that answer from a script.

Run from the project root:  py -m unittest discover -s tests
"""

import json
import os
import sys
import tempfile
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import panel  # noqa: E402


class FakeModel:
    """A provider whose complete() answers by which agent's prompt it got."""

    def __init__(self, answers, calls):
        self.answers = answers
        self.calls = calls

    def complete(self, prompt, system=None):
        for marker, reply in self.answers.items():
            if marker in prompt:
                self.calls.append(marker)
                return None if reply is None else json.dumps(reply)
        return None


ANSWERS = {
    "priced-in": {"vote": "TRADE", "conviction": 3, "reason": "room to run", "veto": False},
    "specialist in": {"vote": "TRADE", "conviction": 3, "reason": "fine"},
    "historian": {"vote": "PASS", "conviction": 2, "reason": "contracts did badly"},
}


class PanelTests(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.file = os.path.join(tmp.name, 'panel_votes.json')
        self.calls = []

    def panel(self, answers=ANSWERS, models=("m1", "m2")):
        providers = [(m, FakeModel(answers, self.calls)) for m in models]
        return panel.Panel(providers, log=lambda m: None, filename=self.file)

    def run_panel(self, p):
        return p.run({'title': 'Acme wins $500M contract', 'url': 'https://x/1', 'content': 'text'},
                     {'event_type': 'CONTRACT', 'explanation': 'contract', 'target_company': 'Acme'},
                     {'direction': 'LONG', 'ticker': 'ACME', 'opened': True, 'reason': None,
                      'watch': {'id': 'w1'}, 'market_cap_usd': 2e9},
                     {'change_since_close_pct': 0.03},
                     {'already_moved_pct': 0.03, 'atr_pct': 0.01, 'expected_move_pct': 0.06},
                     [{'status': 'CLOSED', 'event_type': 'CONTRACT', 'direction': 'LONG',
                       'net_pct': 0.05, 'ticker': 'X', 'headline': 'X wins deal'}])

    def test_every_agent_votes_and_the_rule_decides(self):
        record = self.run_panel(self.panel())
        self.assertEqual(set(record['votes']), {'skeptic', 'specialist', 'historian'})
        self.assertEqual(record['panel'], {'trade': True, 'agree': 2, 'voted': 3, 'vetoed': False})
        self.assertEqual(record['watch_id'], 'w1')
        # Different agents on different models where the list has several.
        self.assertEqual(record['votes']['skeptic']['model'], 'm1')
        self.assertEqual(record['votes']['specialist']['model'], 'm2')
        self.assertEqual(len(panel.Panel([], filename=self.file).load()), 1)
        # Three calls per alert: no catalyst, no devil's advocate.
        self.assertEqual(len(self.calls), 3)

    def test_a_skeptic_veto_stops_the_panel(self):
        answers = dict(ANSWERS, **{"priced-in": {"vote": "TRADE", "conviction": 5, "reason": "x",
                                                 "veto": True}})
        record = self.run_panel(self.panel(answers))
        self.assertEqual(record['panel']['agree'], 2)
        self.assertTrue(record['panel']['vetoed'])
        self.assertFalse(record['panel']['trade'])

    def test_the_skeptic_must_be_one_of_the_trade_votes(self):
        answers = dict(ANSWERS, **{"priced-in": {"vote": "PASS", "conviction": 4, "reason": "done"},
                                   "historian": {"vote": "TRADE", "conviction": 3, "reason": "ok"}})
        record = self.run_panel(self.panel(answers))
        self.assertEqual(record['panel']['agree'], 2)
        self.assertFalse(record['panel']['trade'])

    def test_the_skeptic_alone_does_not_trade(self):
        self.assertFalse(panel.decide({'skeptic': {'vote': 'TRADE'},
                                       'specialist': {'vote': 'PASS'},
                                       'historian': {'vote': 'PASS'}})['trade'])

    def test_a_failed_agent_counts_as_no_vote(self):
        answers = dict(ANSWERS, **{"specialist in": None})
        record = self.run_panel(self.panel(answers))
        self.assertIsNone(record['votes']['specialist'])
        self.assertEqual(record['panel']['voted'], 2)
        self.assertEqual(record['panel']['agree'], 1)
        self.assertFalse(record['panel']['trade'])

    def test_dropped_agents_in_old_votes_are_ignored_by_the_rule(self):
        old = {'catalyst': {'vote': 'TRADE'}, 'devil': {'vote': 'TRADE'},
               'skeptic': {'vote': 'TRADE'}, 'specialist': {'vote': 'PASS'},
               'historian': {'vote': 'PASS'}}
        self.assertEqual(panel.decide(old), {'trade': False, 'agree': 1, 'voted': 3,
                                             'vetoed': False})

    def test_the_panel_runs_as_background_work_within_its_deadline(self):
        seen = []

        class Recorder:
            def complete(self, prompt, system=None):
                seen.append((panel.cloud_providers.time_left(),
                             panel.cloud_providers._is_background()))
                return None

        self.run_panel(panel.Panel([("m", Recorder())], log=lambda m: None, filename=self.file))
        self.assertTrue(seen)
        self.assertTrue(all(bg for _, bg in seen))
        self.assertTrue(all(0 < left <= panel.PANEL_DEADLINE for left, _ in seen))
        # Nothing of it is left on the thread afterwards.
        self.assertIsNone(panel.cloud_providers.time_left())
        self.assertFalse(panel.cloud_providers._is_background())

    def test_no_calls_once_the_deadline_has_passed(self):
        calls = []

        class Slow:
            def complete(self, prompt, system=None):
                calls.append(prompt)
                return None

        with unittest.mock.patch.object(panel, 'PANEL_DEADLINE', 5):
            record = self.run_panel(panel.Panel([("m", Slow())], log=lambda m: None,
                                                filename=self.file))
        # 5s is under MIN_CALL_SECONDS: no agent gets a call, none votes.
        self.assertEqual(calls, [])
        self.assertEqual(record['panel']['voted'], 0)

    def test_no_engine_no_panel(self):
        self.assertIsNone(self.run_panel(panel.Panel([], filename=self.file)))

    def test_the_file_is_bounded(self):
        p = self.panel()
        saved = panel.MAX_RECORDS
        panel.MAX_RECORDS = 2
        try:
            for _ in range(3):
                self.run_panel(p)
        finally:
            panel.MAX_RECORDS = saved
        self.assertEqual(len(p.load()), 2)

    def test_the_skeptic_sees_the_price_context(self):
        prompts = []

        class Recorder:
            def complete(self, prompt, system=None):
                prompts.append(prompt)
                return None

        self.run_panel(panel.Panel([("m", Recorder())], filename=self.file))
        skeptic = next(p for p in prompts if "priced-in" in p)
        self.assertIn("3.0 daily ranges", skeptic)
        self.assertIn("+3.0%", skeptic)


class ScoringTests(unittest.TestCase):

    def test_base_rates(self):
        trades = [{'status': 'CLOSED', 'event_type': 'M&A', 'direction': 'LONG', 'net_pct': 0.10},
                  {'status': 'CLOSED', 'event_type': 'M&A', 'direction': 'LONG', 'net_pct': -0.02},
                  {'status': 'CLOSED', 'event_type': 'EARNINGS', 'direction': 'SHORT', 'net_pct': -0.05},
                  {'status': 'OPEN', 'event_type': 'M&A', 'direction': 'LONG', 'net_pct': None}]
        rates, examples = panel.base_rates(trades, 'M&A', 'LONG')
        self.assertIn("M&A LONGs: 2 trades, +4.0% average, 50% won", rates)
        self.assertIn("All: 3 trades", rates)
        self.assertEqual(examples.count("\n"), 1)

    def test_agent_scores(self):
        records = [
            {'url': 'a', 'votes': {'catalyst': {'vote': 'TRADE'}, 'skeptic': {'vote': 'PASS'}},
             'panel': {'trade': False}},
            {'url': 'b', 'votes': {'catalyst': {'vote': 'PASS'}, 'skeptic': {'vote': 'PASS'}},
             'panel': {'trade': False}},
            {'url': 'c', 'votes': {'catalyst': {'vote': 'TRADE'}}, 'panel': {'trade': True}},
        ]
        scores = panel.agent_scores(records, {'a': 0.10, 'b': -0.04})
        self.assertEqual(scores['catalyst']['TRADE'], {'n': 1, 'avg': 0.10})
        self.assertEqual(scores['catalyst']['PASS'], {'n': 1, 'avg': -0.04})
        self.assertAlmostEqual(scores['skeptic']['PASS']['avg'], 0.03)
        self.assertEqual(scores['panel rule']['PASS']['n'], 2)

    def test_old_five_agent_records_are_scored_under_the_current_rule(self):
        # Recorded as a 3-of-4 TRADE by the old rule (catalyst, specialist,
        # historian), but the skeptic said PASS: not a trade under the new one.
        old = {'url': 'a', 'panel': {'trade': True, 'agree': 3, 'voted': 4, 'vetoed': False},
               'votes': {'catalyst': {'vote': 'TRADE'}, 'skeptic': {'vote': 'PASS'},
                         'specialist': {'vote': 'TRADE'}, 'historian': {'vote': 'TRADE'},
                         'devil': {'vote': 'PASS', 'case_against': 'x'}}}
        new = {'url': 'b', 'panel': {'trade': True},
               'votes': {'skeptic': {'vote': 'TRADE'}, 'specialist': {'vote': 'TRADE'},
                         'historian': None}}
        scores = panel.agent_scores([old, new], {'a': -0.05, 'b': 0.02})
        self.assertEqual(scores['panel rule']['TRADE'], {'n': 1, 'avg': 0.02})
        self.assertEqual(scores['panel rule']['PASS'], {'n': 1, 'avg': -0.05})
        # The dropped agents are still scored from the records that have them.
        self.assertEqual(scores['devil']['PASS'], {'n': 1, 'avg': -0.05})
        self.assertEqual(scores['catalyst']['TRADE'], {'n': 1, 'avg': -0.05})
        # A failed vote (None) is no vote.
        self.assertEqual(scores['historian']['TRADE'], {'n': 1, 'avg': -0.05})
        self.assertEqual(scores['historian']['PASS'], {'n': 0, 'avg': None})


class WeeklyReviewTests(unittest.TestCase):

    def setUp(self):
        import weekly_review
        self.wr = weekly_review
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.saved = weekly_review.REVIEW_DIR
        weekly_review.REVIEW_DIR = os.path.join(tmp.name, 'reviews')
        self.addCleanup(setattr, weekly_review, 'REVIEW_DIR', self.saved)
        from paper_trader import PaperTrader
        from shadow_trades import ShadowBook
        self.paper = PaperTrader(filename=os.path.join(tmp.name, 'p.json'), cost_pct=0.0)
        self.shadows = ShadowBook(filename=os.path.join(tmp.name, 's.json'), cost_pct=0.0)

    def test_prompt_and_review_file(self):
        prompt = self.wr.build_prompt(self.paper, self.shadows, {})
        self.assertIn("EXHAUSTED_MAX_ATR_MULT =", prompt)
        self.assertIn("none closed yet", prompt)
        self.assertTrue(self.wr.due())

        class Model:
            def complete(self, prompt, system=None):
                return "## What the data says\nToo few trades."

        path = self.wr.write_review([("m", Model())], self.paper, self.shadows, {},
                                    log=lambda m: None)
        self.assertIn("Too few trades.", open(path, encoding='utf-8').read())
        self.assertFalse(self.wr.due())


if __name__ == '__main__':
    unittest.main()
