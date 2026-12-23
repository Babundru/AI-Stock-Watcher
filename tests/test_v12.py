"""Tests for strategy v12: no merger arbitrage, a $214 account that can trade,
its start date and home currency, HIGH shorts, the volatility band, intraday
stories held over DAYS, stops that tighten between bars, delayed exchanges,
the wrong-company check and models that don't exist. No network.

Run from the project root:  py -m unittest discover -s tests
"""

import contextlib
import datetime
import io
import os
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cloud_analyzer  # noqa: E402
import cloud_providers  # noqa: E402
import company_match  # noqa: E402
import config  # noqa: E402
import costs  # noqa: E402
import fills  # noqa: E402
import paper_account  # noqa: E402
import shadow_trades  # noqa: E402
import strategy  # noqa: E402
from paper_trader import PaperTrader  # noqa: E402
from tight_stop import TightStopBook  # noqa: E402

UTC = datetime.timezone.utc
# Wednesday 30 September 2026, 10:30 New York time, 15:30 in London.
NOW = datetime.datetime(2026, 9, 30, 14, 30, tzinfo=UTC)

# The account the user starts with, and the rules v12 ships with.
SMALL = dict(PAPER_BUDGET=214.0, PAPER_RISK_PCT=0.01, PAPER_MAX_POSITION_PCT=0.25,
             PAPER_MIN_POSITION=20.0, PAPER_FEE_PER_ORDER=1.0, PAPER_FX_FEE_PCT=0.0025,
             PAPER_MAX_FEE_PCT=0.02, PAPER_MAX_RISK_PCT=0.06, PAPER_COST_PCT=0.002,
             PAPER_HOME_CURRENCY="USD", PAPER_ACCOUNT_SINCE="")
RULES = dict(MERGER_ARB=False, SKIP_INTRADAY=True, INTRADAY_IN_BAND_AS_DAYS=True,
             ENTRY_MIN_ATR_PCT=0.025, ENTRY_MAX_ATR_PCT=0.06, SHORT_MIN_IMPACT="HIGH",
             SHORT_MIN_PRICE_USD=5.0, ALLOW_SHORTS=True, NOTIFY_SHORTS=True,
             STOP_LOSS_PCT=0.08, STOP_ATR_MULT=1.5, STOP_MIN_PCT=0.02, MIN_REWARD_RISK=1.2,
             MIN_MOVE_ATR_MULT=1.2, FIRST_DAY_STOP_MULT=1.5, REPORTED_MOVE_MAX_PCT=0.05,
             ENTRY_MAX_PRICE_AGE_MIN=10, ENTRY_MAX_SPREAD_PCT=0.015, MAX_OPEN_POSITIONS=20,
             ENTRY_DELAY_AFTER_OPEN_MIN=0, ENTRY_WAIT_FOR_SESSION=True,
             MIN_MARKET_CAP_USD=150e6, MIN_DAILY_TURNOVER_USD=1e6, SCAN_EUROPE=True,
             ALLOWED_MARKETS="", QUEUED_SKIP_EVENT_TYPES="EARNINGS", LET_WINNERS_RUN=True,
             TAKE_HALF_AT_TARGET=True, BREAKEVEN_AT=0.5, TRAIL_AFTER_TARGET_MULT=0.5)


class ConfigCase(unittest.TestCase):
    """Runs under v12's settings, whatever data/settings.json says."""

    def setUp(self):
        self.set(**SMALL, **RULES)

    def set(self, **values):
        p = mock.patch.multiple(config, **values)
        p.start()
        self.addCleanup(p.stop)


def ledger_trade(wid, opened, closed=None, net=None, ticker="AAA", stop=0.08, **extra):
    t = {'watch_id': wid, 'ticker': ticker, 'company': ticker, 'direction': 'LONG',
         'entry_price': 100.0, 'stop_pct': stop, 'impact': 'HIGH', 'confidence': 80,
         'opened_at': opened.isoformat(), 'status': 'OPEN', 'net_pct': None, 'gross_pct': None}
    if closed:
        t.update(status='CLOSED', closed_at=closed.isoformat(), net_pct=net)
    t.update(extra)
    return t


class DefaultsTest(unittest.TestCase):
    def test_shipped_defaults(self):
        d = config._DEFAULTS
        self.assertEqual(strategy.STRATEGY_VERSION, "v12")
        self.assertIs(d['MERGER_ARB'], False)
        self.assertEqual(d['SHORT_MIN_IMPACT'], "HIGH")
        self.assertEqual(d['SHORT_MIN_PRICE_USD'], 5.0)
        self.assertEqual((d['ENTRY_MIN_ATR_PCT'], d['ENTRY_MAX_ATR_PCT']), (0.025, 0.06))
        self.assertIs(d['INTRADAY_IN_BAND_AS_DAYS'], True)
        self.assertEqual(d['PAPER_MAX_RISK_PCT'], 0.06)
        self.assertEqual(d['PAPER_HOME_CURRENCY'], "USD")
        self.assertEqual(d['PAPER_ACCOUNT_SINCE'], "")

    def test_coercion(self):
        read = config.USER_SETTINGS
        self.assertEqual(read['SHORT_MIN_IMPACT']("nonsense"), "HIGH")
        self.assertEqual(read['PAPER_HOME_CURRENCY'](" eur "), "EUR")
        self.assertEqual(read['PAPER_ACCOUNT_SINCE'](None), "")
        self.assertEqual(read['PAPER_ACCOUNT_SINCE']("2026-12-23"), "2026-12-23")
        for key, bad in (('PAPER_HOME_CURRENCY', "euros"), ('PAPER_ACCOUNT_SINCE', "yesterday")):
            with self.assertRaises(ValueError):
                read[key](bad)

    def test_every_rule_has_a_label(self):
        for rule in ('capped', 'cash', 'risk', 'size', 'short_impact', 'short_price', 'volatility',
                     'wrong_company'):
            self.assertIn(rule, shadow_trades.RULE_LABELS)


# --- 2 and 3: a small account's sizes --------------------------------------

class SizingTest(ConfigCase):
    def size(self, account=214.0, cash=None, stop=0.08, impact="HIGH"):
        return paper_account.position_size(account, account if cash is None else cash, stop, 80,
                                           impact, paper_account.settings())

    def test_raised_to_the_smallest_size_the_fees_allow(self):
        got = self.size()
        self.assertEqual(got['size'], 100.0)          # past 25% of $214
        self.assertAlmostEqual(got['risk_usd'], 8.0)

    def test_exactly_at_the_risk_limit(self):
        # $100 x 12% = $12 against 6% of the account.
        self.assertEqual(self.size(214.0, stop=0.12)['size'], 100.0)    # $12.84
        self.assertEqual(self.size(200.0, stop=0.12)['size'], 100.0)    # $12.00, just
        got = self.size(199.99, stop=0.12)
        self.assertEqual((got['size'], got['rule']), (None, 'risk'))
        self.assertIn("12.0% stop", got['reason'])

    def test_exactly_at_the_cash_limit(self):
        self.assertEqual(self.size(cash=100.0)['size'], 100.0)
        self.assertEqual(self.size(cash=99.99999999)['size'], 100.0)    # float noise
        got = self.size(cash=99.99)
        self.assertEqual((got['size'], got['rule']), (None, 'cash'))
        self.assertIn("not enough cash", got['reason'])

    def test_an_account_under_the_smallest_position(self):
        self.assertEqual(self.size(100.0, stop=0.05)['size'], 100.0)
        got = self.size(95.0, stop=0.02)
        self.assertEqual((got['size'], got['rule']), (None, 'size'))
        self.assertIn("down to $95.00", got['reason'])

    def test_awkward_fees_still_pass_the_cap(self):
        for fee, cap in ((0.35, 0.03), (1.0, 0.03), (0.99, 0.017), (1.1, 0.02), (2.0, 0.07)):
            with self.subTest(fee=fee, cap=cap):
                self.set(PAPER_FEE_PER_ORDER=fee, PAPER_MAX_FEE_PCT=cap)
                size = costs.min_size_for_fees(cap)
                self.assertLessEqual(costs.fixed_fees_pct(size), cap + 1e-12)
                self.assertGreater(costs.fixed_fees_pct(size - 0.011), cap)

    def test_a_large_account_is_sized_by_risk_as_before(self):
        self.assertEqual(self.size(10000.0, stop=0.05)['size'], 2000.0)
        self.assertEqual(self.size(10000.0, cash=300.0, stop=0.05)['size'], 300.0)

    def test_raising_switched_off(self):
        self.set(PAPER_MAX_RISK_PCT=0.0)
        got = self.size()
        self.assertEqual((got['size'], got['rule']), (None, 'size'))
        self.assertIn("fees", got['reason'])

    def test_no_fee_no_raise(self):
        self.set(PAPER_FEE_PER_ORDER=0.0)
        self.assertAlmostEqual(self.size(stop=0.08)['size'], 26.75)
        got = self.size(stop=0.12)      # $17.83
        self.assertEqual(got['rule'], 'size')
        self.assertIn("$20.00 minimum", got['reason'])

    def test_a_skipped_trade_is_charged_fees_on_the_size_it_would_have_had(self):
        self.assertEqual(shadow_trades._nominal_size({'stop_pct': 0.08, 'impact': 'HIGH'}), 100.0)

    def test_half_at_the_target_only_where_three_fees_fit(self):
        self.assertFalse(strategy.takes_half(100.0))
        self.assertFalse(strategy.takes_half(149.99))
        self.assertTrue(strategy.takes_half(150.0))
        self.assertTrue(strategy.takes_half(None))      # no account to size it in
        self.set(TAKE_HALF_AT_TARGET=False)
        self.assertFalse(strategy.takes_half(500.0))


# --- 4: the account's currency ---------------------------------------------

class HomeCurrencyTest(ConfigCase):
    def cost(self, ticker):
        return round(costs.round_trip_pct({'ticker': ticker}, 100.0, base_pct=0.0), 6)

    def test_a_dollar_account_is_unchanged(self):
        self.assertEqual(self.cost("AAPL"), 0.02)
        self.assertEqual(self.cost("BRK.B"), 0.02)
        for foreign in ("SAP.DE", "MC.PA", "SHEL.L", "TLX.AX"):
            self.assertEqual(self.cost(foreign), 0.025, foreign)

    def test_a_euro_account_converts_for_dollars_not_euros(self):
        self.set(PAPER_HOME_CURRENCY="EUR")
        for home in ("SAP.DE", "MC.PA", "ENI.MI", "ARGX.BR"):
            self.assertEqual(self.cost(home), 0.02, home)
        for foreign in ("AAPL", "SHEL.L", "NESN.SW", "NOVO-B.CO", "TLX.AX"):
            self.assertEqual(self.cost(foreign), 0.025, foreign)


# --- 5: an account that starts later than the ledger ------------------------

class AccountSinceTest(ConfigCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paper = PaperTrader(filename=os.path.join(tmp.name, 'paper_trades.json'),
                                 cost_pct=0.002)
        day = datetime.timedelta(days=1)
        self.paper.trades = [
            ledger_trade("won", NOW - 9 * day, NOW - 8 * day, 0.5, gross_pct=0.52),
            ledger_trade("held", NOW - 7 * day, ticker="OLD"),
            ledger_trade("late", NOW - 6 * day, NOW - day / 2, 0.4, gross_pct=0.42),
            ledger_trade("new", NOW - day, ticker="NEW")]
        self.paper._by_id = {t['watch_id']: t for t in self.paper.trades}
        self.paper.marks = [((NOW - 7 * day).timestamp(), {"held": 101.0}),
                            ((NOW - day / 4).timestamp(), {"held": 90.0, "new": 102.0})]

    def test_only_trades_since_then_are_in_the_account(self):
        self.set(PAPER_ACCOUNT_SINCE="2026-09-29")
        acct = self.paper.accounts()[0]
        self.assertEqual(set(acct['sizes']), {"new"})
        self.assertEqual(acct['before'], {"won", "held", "late"})
        self.assertEqual((acct['realised_pnl'], acct['cash'], acct['open']), (0.0, 114.0, 1))
        self.assertGreaterEqual(acct['curve'][0]['t'], "2026-09-28T21:00")
        # Old positions leave the new account's cash alone; $114 still fits one.
        self.assertEqual(self.paper.size_new_trade(0.08, 80, "HIGH")['size'], 100.0)

    def test_the_date_is_local(self):
        self.set(PAPER_ACCOUNT_SINCE="2026-09-29")
        # Midnight in Bucharest is 21:00 UTC the day before.
        self.assertEqual(paper_account.account_since(),
                         datetime.datetime(2026, 9, 28, 21, 0, tzinfo=UTC).timestamp())
        self.set(PAPER_ACCOUNT_SINCE="2026-09-29T18:30")
        self.assertEqual(paper_account.account_since(),
                         datetime.datetime(2026, 9, 29, 15, 30, tzinfo=UTC).timestamp())

    def test_the_dashboard_copes(self):
        self.set(PAPER_ACCOUNT_SINCE="2026-09-29")
        self.paper.trades[0]['excluded'] = True
        data = self.paper.overview({"OLD": 101.0, "NEW": 103.0})
        rows = {p['watch_id']: p for p in data['positions']}
        self.assertIsNone(rows['held']['position_usd'])
        self.assertIsNone(rows['held']['unrealised_usd'])
        self.assertIn("2026-09-29", rows['held']['skipped_reason'])
        self.assertEqual(rows['new']['position_usd'], 100.0)
        self.assertIsNone(rows['new']['skipped_reason'])
        closed = {t['watch_id']: t for t in data['closed_recent']}
        self.assertIsNone(closed['late']['pnl_usd'])
        self.assertEqual(closed['late']['net_pct'], 0.4)
        self.assertEqual(data['excluded_effect_usd'], 0.0)
        self.assertEqual(data['stats']['trades'], 1)        # the record is untouched
        import json
        json.dumps(data)

    def test_an_account_nothing_has_traded_in_yet(self):
        self.set(PAPER_ACCOUNT_SINCE="2026-09-30")
        self.paper.trades.pop()
        acct = self.paper.accounts()[0]
        self.assertEqual((acct['equity'], acct['cash'], acct['taken']), (214.0, 214.0, 0))

    def test_a_start_still_to_come_is_ignored_and_said_once(self):
        ahead = datetime.datetime.now(paper_account.TIMEZONE) + datetime.timedelta(hours=2)
        self.set(PAPER_ACCOUNT_SINCE=ahead.strftime("%Y-%m-%dT%H:%M"))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertIsNone(paper_account.account_since())
            acct = self.paper.accounts()[0]
        self.assertEqual((acct['before'], acct['since']), (set(), ""))
        self.assertIn("won", acct['sizes'])
        self.assertEqual(out.getvalue().count("in the future"), 1)

    def test_empty_counts_everything(self):
        acct = self.paper.accounts()[0]
        self.assertEqual(acct['before'], set())
        self.assertIn("won", acct['sizes'])


class LivePositionTest(ConfigCase):
    """What the replay makes of positions while they are open and after."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paper = PaperTrader(filename=os.path.join(tmp.name, 'paper_trades.json'),
                                 cost_pct=0.002)

    def hold(self):
        """C opened with a 12% stop at $203.80, after A made and B lost."""
        day = datetime.timedelta(days=1)
        self.paper.trades = [
            ledger_trade("A", NOW - 9 * day, NOW - 8 * day, 0.074, position_usd=100.0),
            ledger_trade("B", NOW - 7 * day, NOW - 6 * day, -0.176, position_usd=100.0),
            ledger_trade("C", NOW - day, stop=0.12, position_usd=100.0)]
        self.assertAlmostEqual(self.paper.accounts()[0]['cash'], 103.8)

    def test_excluding_an_earlier_trade_does_not_free_a_live_positions_cash(self):
        self.hold()
        self.paper.trades[0]['excluded'] = True
        acct = self.paper.accounts()[0]
        self.assertEqual((acct['sizes']['C'], acct['cash'], acct['open']), (100.0, 96.4, 1))
        got = self.paper.size_new_trade(0.05, 80, "HIGH")
        self.assertEqual((got['size'], got['rule']), (None, 'cash'))

    def test_nor_does_changing_the_settings(self):
        self.hold()
        for change in (dict(PAPER_MAX_RISK_PCT=0.0), dict(PAPER_FEE_PER_ORDER=3.0),
                       dict(PAPER_RISK_PCT=0.05), dict(PAPER_BUDGET=100.0)):
            with self.subTest(**change), mock.patch.multiple(config, **change):
                acct = self.paper.accounts()[0]
                self.assertEqual((acct['sizes']['C'], acct['invested']), (100.0, 100.0))

    def test_cash_may_go_negative(self):
        self.hold()
        self.set(PAPER_BUDGET=60.0)
        self.assertLess(self.paper.accounts()[0]['cash'], 0)
        self.assertIsNone(self.paper.size_new_trade(0.02, 80, "HIGH")['size'])

    def test_a_size_does_not_jump_when_the_position_closes(self):
        # A run with settings unchanged: whatever each trade was opened with,
        # the replay gives it the same size open, closed and long after.
        import random
        rng = random.Random(12)
        refused = 0
        for budget, fee in ((214.0, 1.0), (1000.0, 1.0), (1000.0, 0.0), (5000.0, 1.0)):
            self.set(PAPER_BUDGET=budget, PAPER_FEE_PER_ORDER=fee)
            self.paper.trades, self.paper._by_id = [], {}
            when, recorded = NOW - datetime.timedelta(days=60), {}
            for i in range(120):
                when += datetime.timedelta(minutes=rng.randint(1, 600))
                live = [t for t in self.paper.trades if t['status'] == 'OPEN']
                if live and rng.random() < 0.5:
                    gross = round(rng.uniform(-0.12, 0.13), 6)
                    rng.choice(live).update(status='CLOSED', closed_at=when.isoformat(),
                                            gross_pct=gross, net_pct=gross - 0.022)
                else:
                    stop = round(rng.uniform(0.02, 0.12), 6)
                    impact = rng.choice(("HIGH", "CRITICAL"))
                    got = self.paper.size_new_trade(stop, 80, impact)
                    if got['size'] is None:
                        refused += 1
                        continue
                    recorded[f"t{i}"] = got['size']
                    self.paper.trades.append(ledger_trade(
                        f"t{i}", when, stop=stop, impact=impact, position_usd=got['size'],
                        ticker=rng.choice(("AAA", "SAP.DE")), spread_pct=0.002))
                self.assertEqual(self.paper.accounts(curve=False)[0]['sizes'], recorded)
            self.assertGreater(len(recorded), 5)
        self.assertGreater(refused, 0)


# --- 7 and 8: the rules -----------------------------------------------------

class RulesTest(ConfigCase):
    def plan(self, direction="LONG", atr=0.03, expected=0.10, **kw):
        return strategy.plan_trade(direction, 'HIGH', expected, {'atr_pct': atr} if atr else {}, **kw)

    def test_a_capped_story_is_refused(self):
        self.assertEqual(self.plan(capped=True, event_type="M&A")['rule'], 'capped')

    def test_the_band_and_its_edges(self):
        for atr, inside in ((0.0249, False), (0.025, True), (0.04, True), (0.06, True),
                            (0.0601, False), (None, None)):
            with self.subTest(atr=atr):
                self.assertIs(strategy.in_volatility_band(atr), inside)
                got = strategy.volatility_problem("LONG", {'atr_pct': atr})
                self.assertEqual(got[0] if got else None, 'volatility' if inside is False else None)
        self.set(ENTRY_MIN_ATR_PCT=0.0)
        self.assertIsNone(strategy.volatility_problem("LONG", {'atr_pct': 0.001}))
        self.set(ENTRY_MAX_ATR_PCT=0.0)
        self.assertIsNone(strategy.volatility_problem("LONG", {'atr_pct': 0.5}))

    def test_the_band_is_for_ordinary_longs(self):
        self.assertIsNone(strategy.volatility_problem("SHORT", {'atr_pct': 0.01}))
        self.assertIsNone(strategy.volatility_problem("LONG", {'atr_pct': 0.01,
                                                               'mode': 'merger_arb'}))

    def test_an_intraday_long_in_the_band_is_held_for_days(self):
        plan = self.plan(horizon="INTRADAY")
        self.assertTrue(plan['ok'], plan['reason'])
        self.assertEqual(plan['horizon'], "DAYS")

    def test_other_intraday_stories_are_still_refused(self):
        for kw in (dict(atr=0.02), dict(atr=0.07), dict(atr=None), dict(direction="SHORT")):
            with self.subTest(**kw):
                self.assertEqual(self.plan(horizon="INTRADAY", **kw)['rule'], 'intraday')
        self.set(INTRADAY_IN_BAND_AS_DAYS=False)
        self.assertEqual(self.plan(horizon="INTRADAY")['rule'], 'intraday')

    def test_a_cheap_short(self):
        self.assertEqual(strategy.short_price_problem("SHORT", 4.99)[0], 'short_price')
        self.assertIsNone(strategy.short_price_problem("SHORT", 5.0))
        self.assertIsNone(strategy.short_price_problem("SHORT", None))
        self.assertIsNone(strategy.short_price_problem("LONG", 1.0))
        self.set(SHORT_MIN_PRICE_USD=0.0)
        self.assertIsNone(strategy.short_price_problem("SHORT", 0.5))


# --- 9: stops that tighten between two bars ---------------------------------

FIRST_DAY_END = datetime.datetime(2026, 9, 29, 20, 0, tzinfo=UTC)


def position(direction="LONG", **extra):
    """Opened yesterday with a 10% first-day stop, settled at 6.67% today."""
    p = {'id': 'w1', 'ticker': 'AAA', 'company': 'Acme', 'direction': direction, 'status': 'OPEN',
         'entry_price': 100.0, 'stop_pct': 0.10, 'settled_stop_pct': 0.066667,
         'first_day_until': FIRST_DAY_END.isoformat(), 'stop_gain': -0.10, 'peak_gain': 0.0,
         'target_pct': 0.10, 'let_run': True, 'trailing': False,
         'opened_at': (NOW - datetime.timedelta(days=1)).isoformat()}
    p.update(extra)
    return p


class TightenedStopTest(ConfigCase):
    def test_a_bar_wholly_beyond_the_settled_stop_fills_at_its_open(self):
        reason, price, _ = strategy.update_exit_bar(position(), (91.8, 92.0, 91.5, 91.7), 0.0, NOW)
        self.assertEqual((reason, price), ('stop_loss', 91.8))

    def test_the_same_for_a_short(self):
        reason, price, _ = strategy.update_exit_bar(position("SHORT"), (108.2, 108.5, 108.0, 108.3),
                                                    0.0, NOW)
        self.assertEqual((reason, price), ('stop_loss', 108.2))

    def test_an_open_beyond_the_stop_in_a_bar_that_recovers(self):
        reason, price, _ = strategy.update_exit_bar(position(), (92.0, 97.0, 91.5, 96.0), 0.0, NOW)
        self.assertEqual((reason, price), ('stop_loss', 92.0))

    def test_a_stop_that_did_trade_still_fills_at_its_level(self):
        reason, price, _ = strategy.update_exit_bar(position(), (95.0, 95.5, 92.0, 94.0), 0.0, NOW)
        self.assertEqual(reason, 'stop_loss')
        self.assertAlmostEqual(price, 93.3333, places=3)

    def test_a_stop_the_bar_itself_raised_fills_at_its_level(self):
        # Peak 8% -> the stop trails to 101.33, crossed on the way down to 99.
        reason, price, _ = strategy.update_exit_bar(position(), (98.0, 108.0, 98.0, 99.0), 0.0, NOW)
        self.assertEqual(reason, 'trailing_stop')
        self.assertAlmostEqual(price, 101.3333, places=3)

    def test_the_first_day_stop_still_holds_on_the_first_day(self):
        when = FIRST_DAY_END - datetime.timedelta(minutes=5)
        self.assertIsNone(strategy.update_exit_bar(position(), (91.8, 92.0, 91.5, 91.7), 0.0, when)[0])

    def test_a_level_raised_past_the_bar_never_traded(self):
        # The break-even rule switched on harder between two passes.
        self.set(BREAKEVEN_AT=0.1)
        p = position(settled_stop_pct=None, first_day_until=None, peak_gain=0.03, stop_gain=-0.07)
        reason, price, _ = strategy.update_exit_bar(p, (99.0, 99.5, 98.8, 99.2), 0.0, NOW)
        self.assertEqual((reason, price), ('trailing_stop', 99.0))

    def test_the_tight_twin_too(self):
        p = position(spread_pct=0.0)
        with mock.patch.object(config, 'TIGHT_STOP_PCT', 0.03):
            TightStopBook.attach(p)
        book = TightStopBook.__new__(TightStopBook)
        book.step(p, (91.8, 92.0, 91.5, 91.7), 0.0, NOW)
        self.assertEqual(p['tight_stop']['reason'], 'stop_loss')
        self.assertLessEqual(p['tight_stop']['exit_price'], 91.8)

    def test_the_watch_pass(self):
        import main
        ts = (NOW - datetime.timedelta(minutes=5)).timestamp()
        p = position(last_bar_ts=ts - 60)
        seen = main.StockAppBackend._run_bars(p, [(ts, 91.8, 92.0, 91.5, 91.7)], NOW, 0.0)
        self.assertEqual((seen['reason'], seen['price']), ('stop_loss', 91.8))


# --- 10: exchanges whose prices arrive late ---------------------------------

class DelayedPriceTest(unittest.TestCase):
    def at(self, minutes):
        return NOW - datetime.timedelta(minutes=minutes)

    def test_waits_until_the_data_can_postdate_the_story(self):
        self.assertEqual(fills.retry_entry_at(self.at(17), 15, self.at(5), NOW),
                         self.at(5) + datetime.timedelta(minutes=18))

    def test_not_when_waiting_cannot_help(self):
        self.assertIsNone(fills.retry_entry_at(self.at(17), 0, self.at(5), NOW))     # live feed
        self.assertIsNone(fills.retry_entry_at(self.at(17), 15, self.at(18), NOW))   # traded since
        self.assertIsNone(fills.retry_entry_at(self.at(25), 15, self.at(20), NOW))   # waited already
        self.assertIsNone(fills.retry_entry_at(self.at(17), 15, self.at(-60), NOW))  # a wrong clock
        self.assertIsNone(fills.retry_entry_at(self.at(17), 15, None, NOW))


# --- the whole decision -----------------------------------------------------

class DecideTest(ConfigCase):
    def setUp(self):
        super().setUp()
        import main
        from watch_manager import WatchManager
        self.main = main
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        b = main.StockAppBackend.__new__(main.StockAppBackend)
        b.status_callback = b.log_callback = None
        b.paper = PaperTrader(filename=os.path.join(tmp.name, 'paper_trades.json'), cost_pct=0.002)
        b.watch_mgr = WatchManager(filename=os.path.join(tmp.name, 'watches.json'))
        b.shadows = shadow_trades.ShadowBook(filename=os.path.join(tmp.name, 'shadow.json'))
        b.notifier = mock.Mock()
        b.portfolio_mgr = mock.Mock(has_stock=mock.Mock(return_value=False))
        b._pending_entries = []
        self.b = b
        self.ctx = {'price': 100.0, 'atr_pct': 0.03, 'change_since_close_pct': 0.0,
                    'market_price': 500.0, 'market_since_close_pct': 0.0, 'avg_turnover': 5e7,
                    'price_time': time.time() - 30}
        self.quote = {'bid': 99.95, 'ask': 100.05, 'market_cap': 5e9, 'currency': 'USD',
                      'delay_min': 0, 'names': ["Acme Corporation", None, None], 'about': ''}

    @contextlib.contextmanager
    def prices(self, market_open=True):
        lookup, strat = self.main.price_lookup, self.main.strategy
        with mock.patch.object(lookup, 'fetch_context', side_effect=lambda *a, **k: dict(self.ctx)), \
             mock.patch.object(lookup, 'fetch_quote', side_effect=lambda t: dict(self.quote)), \
             mock.patch.object(strat, 'market_open', return_value=market_open):
            yield

    def decide(self, ticker="AAA", direction="LONG", impact="HIGH", analysis=None, article=None,
               market_open=True, company="Acme", expected=0.10):
        with self.prices(market_open):
            return self.b._decide_trade(ticker, company, direction, impact, "RALLY", expected, 80,
                                        dict({'horizon': 'DAYS'}, **(analysis or {})),
                                        article or {}, "u", "t")

    def rules(self):
        return [r['skip_rule'] for r in self.b.shadows.records]

    def test_the_first_two_positions_open_and_the_third_finds_no_cash(self):
        for ticker in ("AAA", "BBB"):
            d = self.decide(ticker)
            self.assertTrue(d['opened'], d['reason'])
            self.assertEqual(d['position_usd'], 100.0)
        d = self.decide("CCC")
        self.assertFalse(d['opened'])
        self.assertIn("not enough cash", d['reason'])
        self.assertEqual(self.rules(), ['cash'])
        # The replay agrees with what was decided live.
        acct = self.b.paper.accounts()[0]
        self.assertEqual((acct['taken'], acct['skipped_cash'], acct['cash']), (2, 0, 14.0))
        self.assertFalse(self.b.watch_mgr.watches[0]['take_half'])

    def test_a_12_percent_stop(self):
        self.ctx['atr_pct'] = 0.055     # 1.5 x ATR is over 8%, x1.5 on the first day
        d = self.decide()
        self.assertTrue(d['opened'], d['reason'])
        self.assertAlmostEqual(d['stop_pct'], 0.12)
        self.set(PAPER_BUDGET=190.0)
        self.b.watch_mgr.watches, self.b.paper.trades = [], []
        self.assertIn("12.0% stop", self.decide()['reason'])
        self.assertEqual(self.rules(), ['risk'])

    def test_a_large_position_does_sell_half(self):
        self.set(PAPER_BUDGET=10000.0)
        self.assertTrue(self.decide()['opened'])
        self.assertTrue(self.b.watch_mgr.watches[0]['take_half'])

    def test_takeover_targets_are_followed_not_held(self):
        d = self.decide(analysis={'value_is_capped': True, 'event_type': 'M&A'})
        self.assertFalse(d['opened'])
        self.assertEqual(self.rules(), ['capped'])

    def test_a_calm_stock_is_followed_not_bought(self):
        self.ctx['atr_pct'] = 0.015
        self.assertIn("too calm", self.decide()['reason'])
        self.assertEqual(self.rules(), ['volatility'])

    def test_the_more_specific_refusals_come_first(self):
        self.ctx['atr_pct'] = 0.015
        self.quote['market_cap'] = 2e7
        self.quote.update(bid=99.7, ask=100.3)
        self.decide()
        self.assertEqual(self.rules(), ['illiquid'])

    def test_an_intraday_story_runs_over_days_everywhere(self):
        d = self.decide(analysis={'horizon': 'INTRADAY'})
        self.assertTrue(d['opened'], d['reason'])
        watch, trade = self.b.watch_mgr.watches[0], self.b.paper.trades[0]
        self.assertEqual((watch['horizon'], trade['horizon']), ("DAYS", "DAYS"))
        opened = datetime.datetime.fromisoformat(watch['opened_at'])
        self.assertEqual(watch['expires_at'],
                         strategy.time_exit_at(opened, "DAYS", "AAA").isoformat())
        self.assertEqual(trade['expires_at'], watch['expires_at'])
        self.assertEqual(d['expires_at'], watch['expires_at'])

    # shorts

    def test_a_high_short_opens(self):
        d = self.decide(direction="SHORT")
        self.assertTrue(d['opened'], d['reason'])

    def test_a_short_refused_for_impact_is_followed(self):
        self.set(SHORT_MIN_IMPACT="CRITICAL")
        d = self.decide(direction="SHORT")
        self.assertFalse(d['opened'])
        self.assertIn("CRITICAL impact", d['reason'])
        self.assertEqual(self.rules(), ['short_impact'])

    def test_one_from_a_shut_market_is_followed_at_the_open(self):
        self.set(SHORT_MIN_IMPACT="CRITICAL")
        d = self.decide(direction="SHORT", market_open=False)
        self.assertIn("CRITICAL impact", d['reason'])
        self.assertNotIn('pending_until', d)
        self.assertEqual(self.rules(), [])
        self.b._pending_entries[0]['ready_at'] = datetime.datetime.now(UTC)
        with self.prices():
            self.b._run_pending_entries()
        self.assertEqual(self.rules(), ['short_impact'])
        self.b.notifier.notify.assert_not_called()

    def test_it_gives_its_place_to_a_signal_that_can_open(self):
        self.set(SHORT_MIN_IMPACT="CRITICAL")
        self.decide(direction="SHORT", market_open=False)
        self.assertIn("entry waits until", self.decide(market_open=False)['reason'])
        self.assertEqual([p['args'][2] for p in self.b._pending_entries], ["LONG"])

    def test_short_impact_is_only_for_shorts_nothing_else_refused(self):
        self.set(SHORT_MIN_IMPACT="CRITICAL")
        ctx, quote = dict(self.ctx), dict(self.quote)
        for rule, c, q in (
                ('exhausted', dict(change_since_close_pct=-0.30), {}),
                ('stale', dict(price_time=time.time() - 3600), {}),
                ('illiquid', {}, dict(market_cap=2e7, bid=99.7, ask=100.3)),
                ('short_price', dict(price=4.0), dict(bid=3.99, ask=4.01)),
                ('short_impact', {}, {})):
            with self.subTest(rule=rule):
                self.b.shadows.records = []
                self.ctx, self.quote = dict(ctx, **c), dict(quote, **q)
                self.assertFalse(self.decide(direction="SHORT")['opened'])
                self.assertEqual(self.rules(), [rule])

    def test_a_signal_already_waiting_costs_no_other_its_place(self):
        def entry(ticker, follow_only):
            return {'ticker': ticker, 'ready_at': NOW, 'args': (ticker,), 'follow_only': follow_only}
        waiting = [entry(f"F{i}", True) for i in range(self.main.MAX_PENDING_ENTRIES - 1)]
        waiting.append(entry("AAA", False))
        self.b._pending_entries = list(waiting)
        self.assertIn("already waiting", self.b._queue_entry(NOW, {}, ("AAA",)))
        self.assertEqual(self.b._pending_entries, waiting)
        # A new one does take the place of one that is only followed.
        self.b._queue_entry(NOW, {}, ("BBB",))
        self.assertEqual(len(self.b._pending_entries), self.main.MAX_PENDING_ENTRIES)
        self.assertIn("BBB", [p['ticker'] for p in self.b._pending_entries])

    def test_a_cheap_short_is_followed_not_opened(self):
        self.ctx['price'] = 4.0
        self.quote.update(bid=3.99, ask=4.01)
        self.assertIn("$5.00", self.decide(direction="SHORT")['reason'])
        self.assertEqual(self.rules(), ['short_price'])

    def test_london_prices_are_in_pence(self):
        # 300p is ~$3.81; 500p ~$6.35.
        self.ctx['avg_turnover'] = 5e9
        for pence, opens in ((300.0, False), (500.0, True)):
            self.ctx['price'] = pence
            self.quote.update(bid=pence * 0.9995, ask=pence * 1.0005, currency='GBp')
            self.assertEqual(self.decide("ABC.L", direction="SHORT")['opened'], opens)
        self.assertEqual(self.rules(), ['short_price'])

    def test_an_unknown_currency_does_not_refuse(self):
        self.ctx['price'] = 4.0
        self.quote.update(bid=3.99, ask=4.01, currency=None)
        self.assertTrue(self.decide(direction="SHORT")['opened'])

    # the wrong company

    def test_another_companys_ticker_is_followed_not_traded(self):
        self.quote.update(names=["BeOne Medicines AG", "BeOne Medicines Ltd.", "BeiGene, Ltd."],
                          about="BeOne Medicines AG, an oncology company, develops treatments.")
        d = self.decide("ONC", company="OncoC4 Inc.")
        self.assertEqual(d['reason'], "ONC is BeOne Medicines AG, not OncoC4 Inc.")
        self.assertEqual(self.rules(), ['wrong_company'])

    def test_without_a_description_it_only_warns(self):
        self.quote.update(names=["RTX Corporation", None, None], about='')
        self.b.log_callback = said = mock.Mock()
        self.assertTrue(self.decide("RTX", company="Raytheon")['opened'])
        self.assertTrue(any("maybe not Raytheon" in str(c) for c in said.call_args_list))

    def test_an_address_is_not_a_description(self):
        for info, about in (({'website': "https://rtx.com"}, ''),
                            ({'website': "https://rtx.com", 'longBusinessSummary': "Makes jets."},
                             "Makes jets. https://rtx.com")):
            with mock.patch('yfinance.Ticker', return_value=mock.Mock(info=dict(info, bid=1.0))):
                self.assertEqual(self.main.price_lookup.fetch_quote("RTX")['about'], about)

    def test_no_names_no_refusal(self):
        self.quote = {}
        self.assertTrue(self.decide()['opened'])

    # a delayed exchange

    def london(self, printed_min_ago, published_min_ago):
        now = datetime.datetime.now(UTC)
        self.ctx['price_time'] = time.time() - printed_min_ago * 60
        self.ctx['avg_turnover'] = 5e9
        self.quote.update(delay_min=15, currency='GBp')
        published = now - datetime.timedelta(minutes=published_min_ago)
        return {'published_ts': published.isoformat()}, published

    def test_a_delayed_price_from_before_the_story_waits(self):
        article, published = self.london(17, 5)
        d = self.decide("ABC.L", article=article)
        self.assertFalse(d['opened'])
        self.assertIn("arrive 15 min late", d['reason'])
        self.assertEqual(self.rules(), [])
        self.assertNotIn('_context', d)
        entry = self.b._pending_entries[0]
        self.assertEqual(entry['ready_at'], published + datetime.timedelta(minutes=18))
        # By then a trade from after the story has come through.
        entry['ready_at'] = datetime.datetime.now(UTC)
        self.ctx['price_time'] = time.time() - 60
        with self.prices():
            self.b._run_pending_entries()
        self.assertEqual(len(self.b.paper.trades), 1)
        self.assertEqual(self.b._pending_entries, [])

    def test_it_waits_only_once(self):
        article, _ = self.london(24, 19)
        self.assertIn("no trade since", self.decide("ABC.L", article=article)['reason'])
        self.assertEqual((self.rules(), self.b._pending_entries), (['stale'], []))

    def test_a_live_exchange_does_not_wait(self):
        article, _ = self.london(8, 5)
        self.quote['delay_min'] = 0
        self.decide(article=article)
        self.assertEqual((self.rules(), self.b._pending_entries), (['stale'], []))


# --- 11: names --------------------------------------------------------------

class CompanyMatchTest(unittest.TestCase):
    def test_another_company(self):
        for company, ticker, name in (
                ("OncoC4 Inc.", "ONC", "BeOne Medicines AG"),
                ("NewGenIvf Group Limited", "NGEN", "NervGen Pharma Corp."),
                ("Steyr Motors AG", "STR.VI", "Strabag SE"),
                ("Norse Atlantic Airways ASA", "NAS.OL", "Norwegian Air Shuttle ASA"),
                ("Anthropic", "ANTH", "Anthera Pharmaceuticals, Inc.")):
            with self.subTest(company=company):
                self.assertEqual(company_match.mismatch(company, ticker, [name]), name)

    def test_one_company_two_names(self):
        for company, ticker, name in (
                ("Google", "GOOGL", "Alphabet Inc."), ("Facebook", "META", "Meta Platforms, Inc."),
                ("TSMC", "TSM", "Taiwan Semiconductor Manufacturing Company Limited"),
                ("BMW", "BMW.DE", "Bayerische Motoren Werke Aktiengesellschaft"),
                ("VW", "VOW3.DE", "Volkswagen AG"), ("P&G", "PG", "The Procter & Gamble Company"),
                ("Nestlé S.A.", "NESN.SW", "Nestle AG"), ("Maersk", "X", "A.P. Møller - Mærsk A/S"),
                ("Hafni", "HAFNI.OL", "Hafnia Limited"), ("MindGym PLC", "MIND.L", "Mind Gym plc"),
                ("General Electric", "GE", "GE Aerospace"),
                ("Acme Holdings Ltd", "ACM", "ACME PLC ORD 1P")):
            with self.subTest(company=company):
                self.assertIsNone(company_match.mismatch(company, ticker, [name]))

    def test_a_former_name_or_a_mention_connects(self):
        self.assertIsNone(company_match.mismatch(
            "Modine Manufacturing Company", "MOD", ["Modexus Solutions, Inc.", None,
                                                    "Modine Manufacturing Company"]))
        self.assertIsNone(company_match.mismatch(
            "Raytheon", "RTX", ["RTX Corporation"], "It was formerly known as Raytheon Technologies."))

    def test_nothing_to_compare_passes(self):
        for company, names in (("", ["Acme"]), (None, ["Acme"]), ("ONC", ["BeOne Medicines AG"]),
                               ("OncoC4", []), ("OncoC4", None), ("OncoC4", [None, ""]),
                               ("腾讯", ["Tencent Holdings Limited"])):
            with self.subTest(company=company, names=names):
                self.assertIsNone(company_match.mismatch(company, "ONC", names))
        self.assertIsNone(company_match.mismatch("ABC", "ABC.L", ["Something Else plc"]))


# --- 12: models the provider doesn't have ------------------------------------

class APIStatusError(Exception):
    def __init__(self, message, status_code):
        super().__init__(message)
        self.message, self.status_code, self.body = message, status_code, None


NOT_FOUND = ("Error code: 404 - {'error': {'message': 'The requested Routera model was not "
             "found.', 'code': 'model_not_found'}}")


class MissingModelTest(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        self.calls = []
        for p in (mock.patch.object(cloud_providers.time, 'monotonic', lambda: self.now),
                  mock.patch.dict(cloud_providers._printed, clear=True),
                  mock.patch.object(config, 'CLOUD_HEADLINE_TRIAGE', False)):
            p.start()
            self.addCleanup(p.stop)

    def provider(self, name, reply='{"is_relevant": true}', error=None):
        never = type('Never', (Exception,), {})
        sdk = types.SimpleNamespace(AuthenticationError=never, RateLimitError=never,
                                    APITimeoutError=never, APIConnectionError=never,
                                    APIStatusError=APIStatusError)

        def create(**kwargs):
            self.calls.append(name)
            if error:
                raise error
            return types.SimpleNamespace(choices=[types.SimpleNamespace(
                message=types.SimpleNamespace(content=reply), finish_reason="stop")])

        p = cloud_providers.OpenAIProvider.__new__(cloud_providers.OpenAIProvider)
        cloud_providers.BaseCloudProvider.__init__(p, "k", name, log_callback=lambda m: None)
        p._sdk = sdk
        p._client = types.SimpleNamespace(chat=types.SimpleNamespace(
            completions=types.SimpleNamespace(create=create)))
        return p

    def analyzer(self, *providers):
        a = cloud_analyzer.CloudAnalyzer.__new__(cloud_analyzer.CloudAnalyzer)
        a.ai_log_callback = lambda m: None
        a.providers = [(p.model, p) for p in providers]
        return a

    def test_called_once_a_day_and_said_once(self):
        a = self.analyzer(self.provider("dead", error=APIStatusError(NOT_FOUND, 404)),
                          self.provider("alive"))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            for _ in range(3):
                self.assertEqual(a._ask_models("q")[0], "alive")
        self.assertEqual(self.calls, ["dead", "alive", "alive", "alive"])
        self.assertEqual(out.getvalue().count("dead"), 1)
        self.now += cloud_providers.MISSING_MODEL_SECONDS
        with contextlib.redirect_stdout(out):
            a._ask_models("q")
        self.assertEqual(self.calls[-2:], ["dead", "alive"])

    def test_the_last_model_is_always_asked(self):
        a = self.analyzer(self.provider("one", error=APIStatusError(NOT_FOUND, 404)),
                          self.provider("two", error=APIStatusError(NOT_FOUND, 404)))
        with contextlib.redirect_stdout(io.StringIO()):
            a._ask_models("q")
            self.now += 1
            a._ask_models("q")
        self.assertEqual(self.calls[:2], ["one", "two"])
        self.assertEqual(len(self.calls), 3)

    def test_other_errors_do_not_take_a_model_out(self):
        for error in (APIStatusError("Not Found", 404), APIStatusError("overloaded", 529)):
            p = self.provider("m", error=error)
            with contextlib.redirect_stdout(io.StringIO()):
                p.complete("q")
            self.assertIsNone(p.missing_since())

    def test_routera_asks_its_delegate(self):
        p = cloud_providers.RouteraProvider("k", "x/dead", log_callback=lambda m: None)
        self.assertIsNone(p.missing_since())
        p._delegate = self.provider("x/dead", error=APIStatusError(NOT_FOUND, 404))
        with contextlib.redirect_stdout(io.StringIO()):
            p.complete("q")
        self.assertIsNotNone(p.missing_since())
        self.assertEqual(cloud_providers.usable([("x/dead", p), ("b", object())])[0][0], "b")


# --- the settings dialog ------------------------------------------------------

class SettingsApiTest(ConfigCase):
    def setUp(self):
        super().setUp()
        try:
            import server
        except ImportError as e:
            self.skipTest(f"server.py can't be imported here: {e}")
        self.saved = {}
        for p in (mock.patch.object(server, 'backend', mock.Mock(
                      engine_description=lambda: "x", broker_status=lambda: {})),
                  mock.patch.object(config, 'save_settings', self.saved.update),
                  mock.patch.object(config, 'DASHBOARD_PASSWORD', "")):
            p.start()
            self.addCleanup(p.stop)
        self.client = server.app.test_client()

    def test_saves_what_is_valid(self):
        good = {"PAPER_HOME_CURRENCY": "EUR", "PAPER_ACCOUNT_SINCE": "2026-01-02",
                "PAPER_MAX_RISK_PCT": 0.06, "SHORT_MIN_PRICE_USD": 5}
        r = self.client.post("/api/settings", json=good)
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(self.saved, good)
        self.assertIn("PAPER_ACCOUNT_SINCE", r.get_json())

    def test_a_start_later_today_is_refused(self):
        now = datetime.datetime.now(paper_account.TIMEZONE)
        for minutes, status in ((2, 400), (-2, 200)):
            text = (now + datetime.timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%S")
            r = self.client.post("/api/settings", json={"PAPER_ACCOUNT_SINCE": text})
            self.assertEqual(r.status_code, status, text)

    def test_refuses_what_is_not(self):
        for bad in ({"PAPER_HOME_CURRENCY": "XXX"}, {"PAPER_ACCOUNT_SINCE": "soon"},
                    {"PAPER_ACCOUNT_SINCE": "2999-01-01"}, {"PAPER_MAX_RISK_PCT": 0.5},
                    {"SHORT_MIN_PRICE_USD": -1}):
            with self.subTest(**bad):
                self.assertEqual(self.client.post("/api/settings", json=bad).status_code, 400)
        self.assertEqual(self.saved, {})


if __name__ == "__main__":
    unittest.main()
