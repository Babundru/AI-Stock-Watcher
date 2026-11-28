"""The keyword screener is gone (issue #11): it cannot be switched on, new
trades carry no verdict, and old trades that do still read. No network.

Run from the project root:  py -m unittest discover -s tests
"""

import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
import paper_trader  # noqa: E402
from paper_trader import PaperTrader  # noqa: E402


def trade(net, **extra):
    t = {'status': 'CLOSED', 'net_pct': net, 'direction': 'LONG',
         'opened_at': '2026-11-01T09:00:00+00:00', 'closed_at': '2026-11-01T10:00:00+00:00'}
    t.update(extra)
    return t


class ScreenerRemovedTests(unittest.TestCase):
    def test_no_setting_left_to_switch_on(self):
        self.assertFalse(hasattr(config, 'SCREENER_MODE'))
        self.assertNotIn('SCREENER_MODE', config.USER_SETTINGS)
        self.assertNotIn('screened_out', paper_trader.SIGNAL_FIELDS)

    def test_old_verdicts_still_split_and_new_trades_are_left_out(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        paper = PaperTrader(filename=os.path.join(tmp.name, 'paper_trades.json'))
        trades = [trade(0.02, screened_out=True), trade(-0.01, screened_out=False),
                  trade(-0.03, screened_out=False), trade(0.05, screened_out=None),
                  trade(0.01)]
        with mock.patch.object(PaperTrader, 'closed', return_value=trades):
            stats = paper.stats()
        split = stats['by_screener']
        self.assertEqual(set(split), {'would drop', 'would pass'})
        self.assertEqual(split['would drop']['trades'], 1)
        self.assertEqual(split['would pass']['trades'], 2)
        self.assertAlmostEqual(split['would pass']['expectancy'], -0.02)


if __name__ == '__main__':
    unittest.main()
