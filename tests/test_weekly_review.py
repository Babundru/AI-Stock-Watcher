"""Tests for the weekly reviewer: its prompt shows each strategy version on
its own, with figures that don't hide behind a few outsized winners; a failed
review is reported and retried a bounded number of times. No network.

Run from the project root:  py -m unittest discover -s tests
"""

import datetime
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import strategy  # noqa: E402
import weekly_review  # noqa: E402


def trade(version, net, closed_days_ago=1, **extra):
    closed = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=closed_days_ago)
    t = {'strategy': version, 'net_pct': net, 'direction': 'LONG', 'event_type': 'EARNINGS',
         'reason': 'stop_loss', 'closed_at': closed.isoformat()}
    t.update(extra)
    return t


class VersionSectionTests(unittest.TestCase):
    def setUp(self):
        old = [trade('v7', 0.5, 30)] + [trade('v7', -0.01, 30) for _ in range(5)]
        new = [trade('v9', -0.03) for _ in range(4)]
        self.paper = mock.Mock(closed=mock.Mock(return_value=old + new))
        self.shadows = mock.Mock(closed=mock.Mock(return_value=[
            {'strategy': 'v9', 'skip_rule': 'reported', 'net_pct': -0.02}]))

    def test_the_newest_version_comes_first_and_alone(self):
        with mock.patch.object(strategy, 'STRATEGY_VERSION', 'v9'):
            text = weekly_review.version_sections(self.paper, self.shadows)
        first = text.splitlines()[0]
        self.assertTrue(first.startswith('v9 (running now): 4 trades, average -3.00%'))
        self.assertIn('skipped, by rule: reported 1 -2.00%', text)
        self.assertLess(text.index('v9'), text.index('v7'))

    def test_outliers_are_called_out(self):
        text = weekly_review._robust([0.5, -0.01, -0.01, -0.01, -0.01, -0.01])
        self.assertIn('median -1.00%', text)
        self.assertIn('without the 3 best -1.00%', text)

    def test_recent_window(self):
        text = weekly_review.recent_section(self.paper)
        self.assertTrue(text.startswith('4 trades'))

    def test_the_prompt_carries_both_sections(self):
        paper = mock.Mock(closed=self.paper.closed, stats=mock.Mock(return_value=None))
        shadows = mock.Mock(closed=self.shadows.closed, summary=mock.Mock(return_value=None))
        prompt = weekly_review.build_prompt(paper, shadows, {})
        self.assertIn('--- BY STRATEGY VERSION', prompt)
        self.assertIn('--- LAST 14 DAYS', prompt)


UTC = datetime.timezone.utc
SAT = datetime.datetime(2026, 11, 21, 10, 0, tzinfo=UTC)


class RetryTests(unittest.TestCase):
    """A failed review is retried every RETRY_AFTER, MAX_ATTEMPTS times a
    weekend - not on every scan (issue #9)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = mock.patch.object(weekly_review, 'REVIEW_DIR', tmp.name)
        patcher.start()
        self.addCleanup(patcher.stop)
        weekly_review.clear_failures()
        self.addCleanup(weekly_review.clear_failures)

    def test_an_unwritable_failure_file_still_spaces_out_the_tries(self):
        import builtins
        real_open = builtins.open

        def refuse(path, mode='r', *a, **k):
            if 'w' in mode and str(path).endswith(weekly_review.FAILURE_FILE):
                raise OSError(28, 'No space left on device')
            return real_open(path, mode, *a, **k)

        with mock.patch('builtins.open', refuse), \
                mock.patch('builtins.print') as said, \
                mock.patch.object(weekly_review, '_write_error_said', False):
            when = SAT
            for n in range(1, weekly_review.MAX_ATTEMPTS + 1):
                self.assertEqual(weekly_review.record_failure(when), n)
                self.assertFalse(weekly_review.due(when + datetime.timedelta(minutes=25)))
                when += weekly_review.RETRY_AFTER
            self.assertFalse(weekly_review.due(when))
            # The write error is said once, not on every try.
            self.assertEqual(said.call_count, 1)
            self.assertIn('could not save', said.call_args[0][0])

    def test_due_without_reviews_or_failures(self):
        self.assertTrue(weekly_review.due(SAT))

    def test_a_failure_waits_before_the_next_try(self):
        self.assertEqual(weekly_review.record_failure(SAT), 1)
        self.assertFalse(weekly_review.due(SAT + datetime.timedelta(minutes=25)))
        self.assertTrue(weekly_review.due(SAT + weekly_review.RETRY_AFTER))

    def test_a_weekend_gets_a_bounded_number_of_tries(self):
        when = SAT
        for n in range(1, weekly_review.MAX_ATTEMPTS + 1):
            self.assertEqual(weekly_review.record_failure(when), n)
            when += weekly_review.RETRY_AFTER
        self.assertFalse(weekly_review.due(when))
        self.assertFalse(weekly_review.due(when + datetime.timedelta(hours=12)))
        self.assertIn('next weekend', weekly_review.retry_note(weekly_review.MAX_ATTEMPTS))
        # The next weekend starts afresh.
        self.assertTrue(weekly_review.due(SAT + datetime.timedelta(days=7)))
        self.assertEqual(weekly_review.record_failure(SAT + datetime.timedelta(days=7)), 1)

    def test_a_written_review_clears_the_failures(self):
        weekly_review.record_failure(SAT)
        weekly_review.clear_failures()
        self.assertTrue(weekly_review.due(SAT + datetime.timedelta(minutes=1)))

    def test_sunday_evening_new_york_is_the_same_weekend(self):
        # Sunday 20:00 in New York (EST, UTC-5) is Monday 01:00 UTC - the
        # next ISO week in UTC, but still the same weekend for is_weekend().
        sunday_evening = datetime.datetime(2026, 11, 23, 1, 0, tzinfo=UTC)
        when = SAT
        for n in range(1, weekly_review.MAX_ATTEMPTS + 1):
            weekly_review.record_failure(when)
            when += weekly_review.RETRY_AFTER
        self.assertFalse(weekly_review.due(sunday_evening))
        # A single failure on Sunday afternoon still spaces out the next try.
        weekly_review.clear_failures()
        weekly_review.record_failure(sunday_evening - datetime.timedelta(hours=1))
        self.assertFalse(weekly_review.due(sunday_evening))
        self.assertEqual(weekly_review.record_failure(sunday_evening), 2)

    def test_an_unreadable_failure_file_does_not_block_reviews(self):
        with open(os.path.join(weekly_review.REVIEW_DIR, weekly_review.FAILURE_FILE), 'w') as f:
            f.write('not json')
        self.assertTrue(weekly_review.due(SAT))


class BackendOutcomeTests(unittest.TestCase):
    """main._maybe_weekly_review: every outcome reaches stdout (journald),
    and a failure is notified too."""

    def setUp(self):
        import main
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for patcher in (mock.patch.object(weekly_review, 'REVIEW_DIR', tmp.name),
                        mock.patch.object(main, 'is_weekend', return_value=True),
                        mock.patch.object(main.config, 'WEEKLY_REVIEW', True),
                        mock.patch.object(main.panel, 'agent_scores', return_value={})):
            patcher.start()
            self.addCleanup(patcher.stop)
        b = main.StockAppBackend.__new__(main.StockAppBackend)
        b.analyzer = main.CloudAnalyzer.__new__(main.CloudAnalyzer)
        b.logs = []
        b.log_callback = b.logs.append
        b._review_running = False
        b.paper = b.shadows = None
        b.notifier = mock.Mock()
        pool = mock.Mock()
        pool.submit.side_effect = lambda job: job()
        b._panel_pool = pool
        self.b = b

    def run_review(self, answer):
        self.b.analyzer.providers = [('model-a', mock.Mock(complete=mock.Mock(side_effect=answer)))]
        with mock.patch('builtins.print') as printed:
            self.b._maybe_weekly_review()
        return [c.args[0] for c in printed.call_args_list]

    def test_no_answer_is_printed_notified_and_backed_off(self):
        printed = self.run_review(lambda prompt: None)
        self.assertEqual(len(printed), 1)
        self.assertTrue(printed[0].startswith('Weekly review no model answered - try 1 of'))
        title, message = self.b.notifier.notify_system.call_args.args
        self.assertEqual(title, 'Weekly review failed')
        self.assertFalse(self.b._review_running)
        # The next scan doesn't try again.
        self.b.analyzer.providers[0][1].complete.reset_mock()
        self.b._maybe_weekly_review()
        self.b.analyzer.providers[0][1].complete.assert_not_called()

    def test_an_error_is_printed_and_notified(self):
        def boom(prompt):
            raise RuntimeError('disk full')
        printed = self.run_review(boom)
        self.assertEqual(printed, [f'Weekly review failed: disk full - '
                                   f'try 1 of {weekly_review.MAX_ATTEMPTS}, next in 3 h'])
        self.assertEqual(self.b.notifier.notify_system.call_args.args[0], 'Weekly review failed')

    def test_a_written_review_is_printed_and_notified(self):
        weekly_review.record_failure(datetime.datetime.now(UTC) - datetime.timedelta(days=1))
        printed = self.run_review(lambda prompt: 'All good.')
        self.assertEqual(len(printed), 1)
        self.assertTrue(printed[0].startswith('Weekly review written: '))
        self.assertEqual(self.b.notifier.notify_system.call_args.args[0], 'Weekly review ready')
        self.assertFalse(os.path.exists(os.path.join(weekly_review.REVIEW_DIR,
                                                     weekly_review.FAILURE_FILE)))


if __name__ == '__main__':
    unittest.main()
