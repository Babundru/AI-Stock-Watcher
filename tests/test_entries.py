"""Tests for the strategy v9 entry and exit changes (Oct 2026 strategy review, C7): the wait
for the session to settle, the wider first-day stop, intraday stories.
No network.

Run from the project root:  py -m unittest discover -s tests
"""

import datetime
import os
import sys
import tempfile
import unittest
from unittest import mock

import pytz

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
import strategy  # noqa: E402
from paper_trader import PaperTrader  # noqa: E402

ET = pytz.timezone("US/Eastern")


def et(day, hour, minute=0):
    """A time in New York on October `day`, 2026 (the 26th is a Monday)."""
    return ET.localize(datetime.datetime(2026, 10, day, hour, minute))


class EntryReadyTests(unittest.TestCase):

    def setUp(self):
        p = mock.patch.multiple(config, ENTRY_DELAY_AFTER_OPEN_MIN=20, ENTRY_WAIT_FOR_SESSION=True)
        p.start()
        self.addCleanup(p.stop)

    def ready(self, now, published):
        return strategy.entry_ready_at("AAPL", now, published)

    def test_news_in_the_first_minutes_waits_for_the_delay(self):
        self.assertEqual(self.ready(et(26, 9, 35), et(26, 9, 31)), et(26, 9, 50))

    def test_news_later_in_the_session_opens_now(self):
        self.assertIsNone(self.ready(et(26, 10, 0), et(26, 9, 58)))

    def test_pre_market_news_waits_for_the_open(self):
        self.assertEqual(self.ready(et(26, 7, 30), et(26, 7, 25)), et(26, 9, 50))

    def test_weekend_news_waits_for_monday(self):
        self.assertEqual(self.ready(et(24, 12, 0), et(23, 18, 0)), et(26, 9, 50))

    def test_news_from_before_the_last_close_is_not_waited_for(self):
        # Published Wednesday midday; Thursday's open is not its news day.
        self.assertIs(self.ready(et(29, 8, 0), et(28, 12, 0)), False)
        # In the session, it is simply judged now.
        self.assertIsNone(self.ready(et(29, 9, 35), et(28, 12, 0)))

    def test_no_delay_opens_at_once(self):
        config.ENTRY_DELAY_AFTER_OPEN_MIN = 0
        self.assertIsNone(self.ready(et(26, 9, 31), et(26, 9, 30)))

    def test_news_from_the_last_minutes_of_a_session_waits_for_the_next(self):
        self.assertEqual(self.ready(et(26, 16, 5), et(26, 15, 50)), et(27, 9, 50))

    def test_waiting_for_the_session_can_be_turned_off(self):
        config.ENTRY_WAIT_FOR_SESSION = False
        self.assertIs(self.ready(et(26, 7, 30), et(26, 7, 25)), False)

    def test_unknown_publish_time_still_waits(self):
        self.assertEqual(self.ready(et(26, 7, 30), None), et(26, 9, 50))


class FirstDayStopTests(unittest.TestCase):

    def setUp(self):
        p = mock.patch.multiple(config, STOP_LOSS_PCT=0.08, STOP_ATR_MULT=1.5, STOP_MIN_PCT=0.02,
                                MIN_REWARD_RISK=1.2, MIN_MOVE_ATR_MULT=1.2, FIRST_DAY_STOP_MULT=1.5,
                                BREAKEVEN_AT=0.5, TRAIL_AFTER_TARGET_MULT=0.5, SKIP_INTRADAY=True,
                                REPORTED_MOVE_MAX_PCT=0.05, MERGER_ARB=True,
                                QUEUED_SKIP_EVENT_TYPES="EARNINGS")
        p.start()
        self.addCleanup(p.stop)

    def test_the_plan_widens_the_first_stop_but_not_the_target(self):
        plan = strategy.plan_trade('LONG', 'HIGH', 0.06, {'atr_pct': 0.02})
        self.assertTrue(plan['ok'])
        self.assertAlmostEqual(plan['stop_pct'], 0.045)
        self.assertAlmostEqual(plan['settled_stop_pct'], 0.03)
        self.assertAlmostEqual(plan['target_pct'], 0.06)

    def test_merger_arb_has_one_fixed_stop(self):
        plan = strategy.plan_trade('LONG', 'HIGH', 0.06, {'atr_pct': 0.02}, capped=True)
        self.assertIsNone(plan['settled_stop_pct'])

    def watch(self):
        return {'direction': 'LONG', 'entry_price': 100.0, 'target_pct': 0.06,
                'stop_pct': 0.045, 'settled_stop_pct': 0.03, 'stop_gain': -0.045,
                'first_day_until': et(26, 16, 0).isoformat(), 'let_run': True}

    def test_the_wide_stop_holds_on_news_day(self):
        w = self.watch()
        reason, _, _ = strategy.update_exit_bar(w, (97.0, 97.0, 96.0, 96.5), when=et(26, 11, 0))
        self.assertIsNone(reason)
        self.assertAlmostEqual(w['stop_gain'], -0.045)

    def test_the_stop_settles_after_the_first_session(self):
        w = self.watch()
        reason, level, _ = strategy.update_exit_bar(w, (97.0, 97.0, 96.0, 96.5), when=et(27, 9, 31))
        self.assertEqual(reason, 'stop_loss')
        self.assertAlmostEqual(level, 97.0)

    def test_a_position_without_a_first_day_stop_is_unchanged(self):
        w = {'stop_pct': 0.03}
        self.assertEqual(strategy.stop_distance(w, et(26, 11, 0)), 0.03)

    def test_the_first_session_ends_at_that_days_close(self):
        self.assertEqual(strategy.first_session_end(et(26, 10, 0), "AAPL"), et(26, 16, 0))
        # Opened on a Friday after the close: Monday's session is its first.
        self.assertEqual(strategy.first_session_end(et(30, 16, 30), "AAPL"),
                         ET.localize(datetime.datetime(2026, 11, 2, 16, 0)))

    def test_intraday_stories_are_skipped(self):
        plan = strategy.plan_trade('LONG', 'HIGH', 0.06, {'atr_pct': 0.02}, horizon='INTRADAY')
        self.assertEqual(plan['rule'], 'intraday')
        config.SKIP_INTRADAY = False
        self.assertTrue(strategy.plan_trade('LONG', 'HIGH', 0.06, {'atr_pct': 0.02},
                                            horizon='INTRADAY')['ok'])

    def test_out_of_hours_earnings_are_not_bought_at_the_open(self):
        config.QUEUED_SKIP_EVENT_TYPES = "EARNINGS"
        ctx = {'atr_pct': 0.02}
        plan = strategy.plan_trade('LONG', 'HIGH', 0.06, ctx, event_type='EARNINGS', queued=True)
        self.assertEqual(plan['rule'], 'queued')
        # Earnings that come out in the session, and other queued news, trade.
        self.assertTrue(strategy.plan_trade('LONG', 'HIGH', 0.06, ctx, event_type='EARNINGS')['ok'])
        self.assertTrue(strategy.plan_trade('LONG', 'HIGH', 0.06, ctx, event_type='GUIDANCE',
                                            queued=True)['ok'])
        config.QUEUED_SKIP_EVENT_TYPES = ""
        self.assertTrue(strategy.plan_trade('LONG', 'HIGH', 0.06, ctx, event_type='EARNINGS',
                                            queued=True)['ok'])


class BreakevenTests(unittest.TestCase):
    """The break-even stop sits where closing nets zero: fees, FX and the
    exit's half spread included, not PAPER_COST_PCT alone."""

    def setUp(self):
        p = mock.patch.multiple(config, BREAKEVEN_AT=0.5, TRAIL_AFTER_TARGET_MULT=0.5,
                                PAPER_COST_PCT=0.001, PAPER_FEE_PER_ORDER=1.0, PAPER_FX_FEE_PCT=0.0)
        p.start()
        self.addCleanup(p.stop)

    def watch(self):
        return {'ticker': 'AAA', 'direction': 'LONG', 'entry_price': 100.0, 'target_pct': 0.08,
                'stop_pct': 0.08, 'stop_gain': -0.08, 'let_run': True, 'spread_pct': 0.006,
                'position_usd': 100.0}

    def test_the_level_counts_every_cost(self):
        # 0.1% + 2 x $1 on $100 + half the 0.6% spread.
        self.assertAlmostEqual(strategy.breakeven_gain(self.watch(), 0.001), 0.001 + 0.02 + 0.003)

    def test_the_stop_moves_to_it_once_the_price_is_past_it(self):
        w = self.watch()
        strategy.update_exit_bar(w, (100.0, 105.0, 100.0, 104.5), cost_pct=0.001)
        self.assertAlmostEqual(w['stop_gain'], 0.024)

    def test_never_above_the_best_price_seen(self):
        # Half the target (4%) reached... but with $1 fees on $25 the costs
        # are 8.4%: no stop above the price, which would fill where nothing traded.
        w = dict(self.watch(), position_usd=25.0)
        reason, _, _ = strategy.update_exit_bar(w, (100.0, 104.5, 100.0, 104.0), cost_pct=0.001)
        self.assertIsNone(reason)
        self.assertLess(w['stop_gain'], 0.045)


class HalfAtTargetTests(unittest.TestCase):

    def setUp(self):
        p = mock.patch.multiple(config, BREAKEVEN_AT=0.5, TRAIL_AFTER_TARGET_MULT=0.5,
                                PAPER_COST_PCT=0.0, PAPER_FEE_PER_ORDER=1.0, PAPER_FX_FEE_PCT=0.0)
        p.start()
        self.addCleanup(p.stop)

    def watch(self, take_half=True):
        return {'id': 'w1', 'ticker': 'AAA', 'company': 'Acme', 'direction': 'LONG',
                'entry_price': 100.0, 'target_pct': 0.06, 'stop_pct': 0.03, 'stop_gain': -0.03,
                'let_run': True, 'take_half': take_half, 'spread_pct': 0.002,
                'opened_at': et(26, 10, 0).isoformat()}

    def test_half_is_sold_at_the_target(self):
        w = self.watch()
        _, _, reached = strategy.update_exit_bar(w, (105.0, 107.0, 105.0, 106.5))
        self.assertTrue(reached)
        self.assertEqual(w['half_exit_gain'], 0.06)
        # Without take_half the whole position runs, as before.
        w = self.watch(take_half=False)
        strategy.update_exit_bar(w, (105.0, 107.0, 105.0, 106.5))
        self.assertNotIn('half_exit_gain', w)

    def test_the_result_averages_both_halves(self):
        w = dict(self.watch(), half_exit_gain=0.06)
        # Half at 6% less half the 0.2% spread, half at +2%.
        self.assertAlmostEqual(strategy.blended_gain(w, 0.02), 0.5 * 0.059 + 0.5 * 0.02)
        self.assertEqual(strategy.blended_gain(self.watch(), 0.02), 0.02)

    def test_the_ledger_books_the_blend_and_a_third_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            paper = PaperTrader(filename=os.path.join(tmp, 'paper_trades.json'), cost_pct=0.0)
            w = dict(self.watch(), position_usd=100.0)
            paper.open_trade(w)
            paper.note_half_exit('w1', 0.06)
            w.update(half_exit_gain=0.06, status='CLOSED', reason='trailing_stop')
            trade = paper.close_trade(w, 102.0)
        self.assertAlmostEqual(trade['gross_pct'], 0.5 * 0.059 + 0.5 * 0.02)
        self.assertAlmostEqual(trade['cost_pct'], 3 * 1.0 / 100.0)


class UniverseTests(unittest.TestCase):
    """C8: only the exchanges and the sizes a broker would deal in."""

    def setUp(self):
        import main
        self.main = main
        p = mock.patch.multiple(config, MIN_MARKET_CAP_USD=150e6, MIN_DAILY_TURNOVER_USD=1e6,
                                ALLOWED_MARKETS="", TRADE_OTHER_EXCHANGES=False, SCAN_EUROPE=True)
        p.start()
        self.addCleanup(p.stop)

    def problem(self, cap, turnover, currency="USD"):
        return self.main.StockAppBackend._universe_problem(
            {'avg_turnover': turnover}, {'market_cap': cap, 'currency': currency})

    def test_floors(self):
        self.assertIsNone(self.problem(2e9, 5e7))
        self.assertIn("market cap", self.problem(5e7, 5e7))
        self.assertIn("traded a day", self.problem(2e9, 5e5))
        # Unknown figures don't count against a stock.
        self.assertIsNone(self.problem(None, None))

    def test_london_turnover_is_in_pence_and_market_cap_in_pounds(self):
        # 86.7M pence a day is about $1.1M; a GBP 529M market cap ~$670M.
        self.assertIsNone(self.problem(529e6, 86.7e6, "GBp"))
        self.assertIn("traded a day", self.problem(529e6, 50e6, "GBp"))

    def test_approx_usd(self):
        import costs
        self.assertAlmostEqual(costs.approx_usd(100, "GBp"), 1.27)
        self.assertAlmostEqual(costs.approx_usd(100, "GBp", minor_units=False), 127.0)
        self.assertIsNone(costs.approx_usd(100, "XYZ"))

    def decide(self, ticker):
        b = self.main.StockAppBackend.__new__(self.main.StockAppBackend)
        b.status_callback = b.log_callback = None
        return b._decide_trade(ticker, "Acme", "LONG", "HIGH", "RALLY", 0.08, 80,
                               {'horizon': 'DAYS'}, {}, "u", "t")

    def test_other_exchanges_are_not_traded(self):
        for ticker in ("TLX.AX", "005930.KS", "6594.T"):
            self.assertIn("outside the ones traded", self.decide(ticker)['reason'], ticker)

    def test_allowed_markets_narrows_the_list(self):
        config.ALLOWED_MARKETS = "US, lse"
        self.assertEqual(config.allowed_markets(), {"US", "LSE"})
        self.assertIn("not among the exchanges traded", self.decide("BMW.DE")['reason'])


class QueuedEntryTests(unittest.TestCase):
    """A signal for a shut market waits in main._pending_entries and opens,
    with its entry alert, once its time has come."""

    def setUp(self):
        import main
        from watch_manager import WatchManager
        p = mock.patch.multiple(config, PAPER_BUDGET=1000.0, PAPER_RISK_PCT=0.01,
                                PAPER_MAX_POSITION_PCT=0.25, ENTRY_MAX_PRICE_AGE_MIN=10,
                                ENTRY_MAX_SPREAD_PCT=0.015, MAX_OPEN_POSITIONS=20,
                                PAPER_FEE_PER_ORDER=0.0, PAPER_FX_FEE_PCT=0.0, PAPER_MAX_FEE_PCT=0.0,
                                FIRST_DAY_STOP_MULT=1.0, ENTRY_DELAY_AFTER_OPEN_MIN=20,
                                ENTRY_WAIT_FOR_SESSION=True, NOTIFY_SHORTS=True,
                                QUEUED_SKIP_EVENT_TYPES="EARNINGS", ENTRY_MIN_ATR_PCT=0.0)
        p.start()
        self.addCleanup(p.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        b = main.StockAppBackend.__new__(main.StockAppBackend)
        b.status_callback = b.log_callback = None
        b.paper = PaperTrader(filename=os.path.join(tmp.name, 'paper_trades.json'), cost_pct=0.001)
        b.watch_mgr = WatchManager(filename=os.path.join(tmp.name, 'watches.json'))
        b.shadows = mock.Mock()
        b.notifier = mock.Mock()
        b.portfolio_mgr = mock.Mock(has_stock=mock.Mock(return_value=False))
        b._pending_entries = []
        self.b, self.main = b, main
        import time
        self.ctx = {'price': 100.0, 'atr_pct': 0.02, 'change_since_close_pct': 0.0,
                    'market_price': 500.0, 'market_since_close_pct': 0.0,
                    'price_time': time.time() - 30}
        self.quote = {'bid': 99.9, 'ask': 100.1, 'delay_min': 0}

    def test_waits_then_opens_and_alerts(self):
        # No publish time: waits whatever the clock says (EntryReadyTests
        # covers the timing).
        args = ("AAA", "Acme", "LONG", "HIGH", "RALLY", 0.08, 80, {'horizon': 'DAYS'},
                {}, "u", "t")
        with mock.patch.object(self.main.strategy, 'market_open', return_value=False), \
             mock.patch.object(self.main.price_lookup, 'fetch_context') as fetch:
            d = self.b._decide_trade(*args)
        self.assertFalse(d['opened'])
        self.assertIn("entry waits until", d['reason'])
        self.assertTrue(d['pending_until'])
        fetch.assert_not_called()
        self.assertEqual(len(self.b._pending_entries), 1)

        # A second story on the same stock doesn't queue a second entry.
        with mock.patch.object(self.main.strategy, 'market_open', return_value=False):
            self.assertIn("already waiting", self.b._decide_trade(*args)['reason'])

        self.b._pending_entries[0]['ready_at'] = (datetime.datetime.now(datetime.timezone.utc)
                                                  - datetime.timedelta(seconds=1))
        with mock.patch.object(self.main.strategy, 'market_open', return_value=True), \
             mock.patch.object(self.main.price_lookup, 'fetch_context', return_value=self.ctx), \
             mock.patch.object(self.main.price_lookup, 'fetch_quote', return_value=self.quote):
            self.b._run_pending_entries()
        self.assertEqual(self.b._pending_entries, [])
        self.assertEqual(len(self.b.paper.trades), 1)
        decision = self.b.notifier.notify.call_args[1]['decision']
        self.assertTrue(decision['opened'])

    def test_queued_earnings_are_followed_as_skipped_not_bought(self):
        config.QUEUED_SKIP_EVENT_TYPES = "EARNINGS"
        self.b._pending_entries.append({
            'ticker': "AAA", 'ready_at': datetime.datetime.now(datetime.timezone.utc),
            'args': ("AAA", "Acme", "LONG", "HIGH", "RALLY", 0.08, 80,
                     {'horizon': 'DAYS', 'event_type': 'EARNINGS'}, {}, "u", "t")})
        with mock.patch.object(self.main.strategy, 'market_open', return_value=True),              mock.patch.object(self.main.price_lookup, 'fetch_context', return_value=self.ctx),              mock.patch.object(self.main.price_lookup, 'fetch_quote', return_value=self.quote):
            self.b._run_pending_entries()
        self.assertEqual(self.b.paper.trades, [])
        self.b.notifier.notify.assert_not_called()
        self.assertEqual(self.b.shadows.track.call_args[0][4]['rule'], 'queued')

    def test_a_queued_entry_on_a_holiday_does_not_open(self):
        self.b._pending_entries.append({
            'ticker': "AAA", 'ready_at': datetime.datetime.now(datetime.timezone.utc),
            'args': ("AAA", "Acme", "LONG", "HIGH", "RALLY", 0.08, 80, {'horizon': 'DAYS'},
                     {}, "u", "t")})
        with mock.patch.object(self.main.strategy, 'market_open', return_value=False), \
             mock.patch.object(self.main.price_lookup, 'fetch_context') as fetch:
            self.b._run_pending_entries()
        fetch.assert_not_called()
        self.assertEqual(self.b._pending_entries, [])
        self.b.notifier.notify.assert_not_called()


if __name__ == '__main__':
    unittest.main()
