"""Tests for the tighter-stop twin (tight_stop.py): built from the live
position's own stop and first-day rule, run on the bars the watch check
already has, closed with the live position, reported next to it - and the
live position left exactly as it would have been. No network.

Run from the project root:  py -m pytest tests -q
"""

import copy
import datetime
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
import tight_stop  # noqa: E402
from paper_trader import PaperTrader  # noqa: E402
from tight_stop import TightStopBook  # noqa: E402

UTC = datetime.timezone.utc
# Wednesday 30 September 2026, 10:30 New York time - the US session.
NOW = datetime.datetime(2026, 9, 30, 14, 30, tzinfo=UTC)
NOFEES = dict(PAPER_FEE_PER_ORDER=0.0, PAPER_FX_FEE_PCT=0.0, PAPER_MAX_FEE_PCT=0.0)


def bar(at, minutes_ago, o, h, l, c):
    return ((at - datetime.timedelta(minutes=minutes_ago)).timestamp(), o, h, l, c)


def watch(**extra):
    w = {'id': 'w1', 'ticker': 'AAA', 'company': 'Acme', 'direction': 'LONG', 'status': 'OPEN',
         'entry_price': 100.0, 'stop_pct': 0.05, 'stop_gain': -0.05, 'target_pct': 0.10,
         'peak_gain': 0.0, 'let_run': True, 'trailing': False}
    w.update(extra)
    return w


class VariantStateTest(unittest.TestCase):
    def test_the_cap_applies_to_the_settled_stop_and_the_first_day_multiplier_on_top(self):
        w = watch(stop_pct=0.09, settled_stop_pct=0.06, first_day_until=NOW.isoformat())
        s = tight_stop.variant_state(w, 0.03)
        self.assertAlmostEqual(s['settled_stop_pct'], 0.03)
        self.assertAlmostEqual(s['stop_pct'], 0.045)
        self.assertAlmostEqual(s['stop_gain'], -0.045)
        self.assertEqual(s['first_day_until'], NOW.isoformat())

    def test_a_stop_already_inside_the_cap_is_unchanged(self):
        w = watch(stop_pct=0.036, settled_stop_pct=0.024, first_day_until=NOW.isoformat())
        s = tight_stop.variant_state(w, 0.03)
        self.assertAlmostEqual(s['stop_pct'], 0.036)
        self.assertAlmostEqual(s['settled_stop_pct'], 0.024)

    def test_without_a_first_day_stop_there_is_one_distance(self):
        s = tight_stop.variant_state(watch(), 0.03)
        self.assertAlmostEqual(s['stop_pct'], 0.03)
        self.assertIsNone(s['settled_stop_pct'])
        self.assertAlmostEqual(s['stop_loss_price'], 97.0)

    def test_attached_only_before_the_first_bar_and_only_when_on(self):
        with mock.patch.object(config, 'TIGHT_STOP_PCT', 0.03):
            self.assertIsNone(TightStopBook.attach(watch(last_bar_ts=123.0)))
            w = watch()
            self.assertIsNotNone(TightStopBook.attach(w))
            self.assertIn(tight_stop.KEY, w)
        with mock.patch.object(config, 'TIGHT_STOP_PCT', 0):
            self.assertIsNone(TightStopBook.attach(watch()))

    def test_the_first_day_stop_is_respected(self):
        book = TightStopBook(filename='no-such-file.json')
        until = NOW + datetime.timedelta(hours=1)
        w = watch(stop_pct=0.09, stop_gain=-0.09, settled_stop_pct=0.06,
                  first_day_until=until.isoformat(), spread_pct=0.002)
        w[tight_stop.KEY] = tight_stop.variant_state(w, 0.03)
        # -4% on day one is inside the 4.5% first-day stop...
        self.assertIsNone(book.step(w, (100, 100, 96, 99), 0.0, NOW))
        # ...but past the settled 3% once the first session is over - which,
        # as live, the stop ratchets to on the first bar after it.
        later = until + datetime.timedelta(hours=20)
        self.assertIsNone(book.step(w, (99, 99, 98.5, 98.5), 0.0, later))
        self.assertAlmostEqual(w[tight_stop.KEY]['stop_gain'], -0.03)
        self.assertEqual(book.step(w, (98.5, 98.5, 96.5, 98), 0.0, later), 'stop_loss')
        self.assertAlmostEqual(w[tight_stop.KEY]['exit_price'], 97.0 * (1 - 0.001))


class WatchPassTest(unittest.TestCase):
    """The twin through the real watch check, with the price feed mocked."""

    def setUp(self):
        import main
        from watch_manager import WatchManager
        p = mock.patch.multiple(config, EXITS_REGULAR_HOURS_ONLY=True, NOTIFY_SHORTS=True,
                                TIGHT_STOP_PCT=0.03, **NOFEES)
        p.start()
        self.addCleanup(p.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.main = main
        self.b = self.backend(with_tight=True)

    def backend(self, with_tight):
        from watch_manager import WatchManager
        main = self.main
        sub = os.path.join(self.tmp, 'tight' if with_tight else 'plain')
        os.makedirs(sub, exist_ok=True)
        b = main.StockAppBackend.__new__(main.StockAppBackend)
        b.status_callback = b.log_callback = b.alert_callback = None
        b.paper = PaperTrader(filename=os.path.join(sub, 'paper_trades.json'), cost_pct=0.0)
        b.watch_mgr = WatchManager(filename=os.path.join(sub, 'watches.json'))
        b.shadows = None
        b.notifier = mock.Mock()
        b.tight_stops = (TightStopBook(filename=os.path.join(sub, 'tight_stop.json'))
                         if with_tight else None)
        opened = NOW - datetime.timedelta(hours=1)
        with mock.patch.object(main, 'now_local', return_value=opened), \
             mock.patch('watch_manager.now_local', return_value=opened):
            w = b.watch_mgr.add_watch("AAA", "Acme", 100.0, "HIGH", "DAYS", "RALLY",
                                      stop_pct=0.05, target_pct=0.10,
                                      extra={'spread_pct': 0.002})
        b.paper.open_trade(w)
        return b

    def check(self, b, rows, now):
        lookup = self.main.price_lookup
        with mock.patch.object(self.main, 'now_local', return_value=now), \
             mock.patch.object(lookup, 'fetch_bars', return_value={'AAA': rows, 'SPY': rows}), \
             mock.patch.object(lookup, 'fetch_quote', return_value={}), \
             mock.patch.object(self.main, '_release_memory'):
            b._check_watches()

    def test_the_twin_stops_out_first_and_is_reported_with_the_live_close(self):
        first = [bar(NOW, 7, 100, 100, 99, 99.5), bar(NOW, 4, 99, 99, 96.5, 98),
                 bar(NOW, 2, 98, 98, 97.5, 98)]
        self.check(self.b, first, NOW)
        w = self.b.watch_mgr.get_open_watches()[0]
        twin = w[tight_stop.KEY]
        self.assertEqual(twin['status'], 'CLOSED')
        self.assertEqual(twin['reason'], 'stop_loss')
        self.assertAlmostEqual(twin['exit_price'], 97.0 * (1 - 0.001))
        # Saved with the watch, nothing booked until the live one closes.
        with open(self.b.watch_mgr.filename, encoding='utf-8') as f:
            self.assertEqual(json.load(f)[0][tight_stop.KEY]['status'], 'CLOSED')
        self.assertEqual(self.b.tight_stops.records, [])

        later = NOW + datetime.timedelta(minutes=10)
        self.check(self.b, first + [bar(later, 3, 98, 98, 94, 95)], later)
        self.assertEqual(self.b.paper.trades[0]['status'], 'CLOSED')
        rec, = TightStopBook(filename=self.b.tight_stops.filename).records
        self.assertEqual(rec['id'], w['id'])
        self.assertTrue(rec['differs'])
        self.assertAlmostEqual(rec['live_net_pct'], self.b.paper.trades[0]['net_pct'])
        self.assertAlmostEqual(rec['live_net_pct'], 0.95 * 0.999 - 1, places=6)
        self.assertAlmostEqual(rec['tight_net_pct'], 0.97 * 0.999 - 1, places=6)

        s = self.b.tight_stops.summary()
        self.assertEqual((s['trades'], s['differs']), (1, 1))
        self.assertEqual(s['tight']['stopped_out'], 1)
        self.assertGreater(s['tight']['expectancy'], s['live']['expectancy'])
        self.assertEqual(self.b.tight_stops.summary(exclude={w['id']})['trades'], 0)

    def test_the_live_position_is_unchanged_by_its_twin(self):
        plain = self.backend(with_tight=False)
        # The twin trails 3% behind the 102 high and is out at 98; the live
        # stop, 5% behind, holds.
        rows = [bar(NOW, 7, 100, 102, 99.5, 101), bar(NOW, 4, 101, 103, 98, 102),
                bar(NOW, 2, 102, 102.5, 101, 102)]
        self.check(self.b, copy.deepcopy(rows), NOW)
        self.check(plain, copy.deepcopy(rows), NOW)
        a = dict(self.b.watch_mgr.get_open_watches()[0])
        a.pop(tight_stop.KEY)
        b = plain.watch_mgr.get_open_watches()[0]
        self.assertEqual(self.b.watch_mgr.get_open_watches()[0][tight_stop.KEY]['status'], 'CLOSED')
        for key in ('stop_pct', 'stop_gain', 'stop_loss_price', 'peak_gain', 'trailing',
                    'last_bar_ts', 'last_price'):
            self.assertEqual(a.get(key), b.get(key), key)

    def test_a_twin_still_open_goes_out_with_the_live_position(self):
        self.check(self.b, [bar(NOW, 3, 100, 101, 99.5, 100.5)], NOW)
        w = self.b.watch_mgr.get_open_watches()[0]
        self.assertEqual(w[tight_stop.KEY]['status'], 'OPEN')
        with mock.patch.object(self.main.price_lookup, 'fetch_quote', return_value={}):
            price = self.b._close_position(w, 'manual', 101.0, None, NOW)
        rec, = self.b.tight_stops.records
        self.assertEqual(rec['tight_reason'], 'manual')
        self.assertAlmostEqual(rec['tight_exit_price'], price)
        self.assertAlmostEqual(rec['tight_net_pct'], rec['live_net_pct'])

    def test_a_position_priced_before_the_twin_existed_gets_none(self):
        self.check(self.b, [bar(NOW, 3, 100, 101, 99.5, 100.5)], NOW)
        w = self.b.watch_mgr.get_open_watches()[0]
        del w[tight_stop.KEY]
        self.assertIsNone(TightStopBook.attach(w))


class StorageTest(unittest.TestCase):
    def test_only_the_newest_are_kept(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(tight_stop, 'MAX_STORED', 3), \
                mock.patch.multiple(config, **NOFEES):
            book = TightStopBook(filename=os.path.join(tmp, 't.json'))
            for i in range(5):
                w = watch(id=f'w{i}', closed_at=f'2026-10-0{i + 1}T15:00:00+00:00',
                          exit_price=101.0, reason='horizon_expired')
                w[tight_stop.KEY] = tight_stop.variant_state(w, 0.03)
                book.settle(w, {'net_pct': 0.01, 'reason': 'horizon_expired'})
            self.assertEqual([r['id'] for r in TightStopBook(filename=book.filename).records],
                             ['w2', 'w3', 'w4'])


if __name__ == '__main__':
    unittest.main()
