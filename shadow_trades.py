"""Signals the entry rules turned down, followed as if they had been traded.

The paper ledger (paper_trader.py) says how the trades the app took went.
It can't say whether a rule that kept the app out of a trade was right to,
and the entry rules in strategy.plan_trade are guesses until something
measures them. This does: a signal a rule refuses is opened here at the
price it was refused at, run under the same exits a real position gets
(strategy.update_exit and the time exit, applied by main.py:_check_watches),
and closed when one of them fires. Grouped by the rule that refused it, the
result says what each rule is saving the app from - or costing it.

Kept out of paper_trades.json on purpose: that file is what the app did,
and mixing in what it didn't do would make its record say something else.
Nothing here is ever notified.

Bounded, because every open one is priced on every watch check on a 1GB VM
(see handoff/architecture.md): at most config.MAX_SHADOW_POSITIONS open, one
per ticker, and only the newest MAX_STORED_CLOSED closed ones are kept.
"""

import json
import os
import uuid

import config
import costs
import markets
import paper_account
import strategy
from local_time import now_local
from paper_trader import SIGNAL_FIELDS

SHADOW_FILE = "data/shadow_trades.json"

# Closed records kept. Plenty for any per-rule comparison worth making;
# unlike the real ledger this isn't the record of anything that happened, so
# it can forget its oldest.
MAX_STORED_CLOSED = 1000

# Readable names for strategy.plan_trade's refusal rules, for the reports.
RULE_LABELS = {
    'against': "moved against the news",
    'exhausted': "move already spent",
    'unconfirmed': "opinion source, unconfirmed",
    'capped': "price capped by the news",
    'reported': "headline already reports the move",
    'intraday': "intraday story",
    'queued': "out-of-hours earnings, bought after the gap",
    'illiquid': "too small or thinly traded",
    'reward_risk': "story too small for the stock",
    'cash': "not enough cash in the paper account",
    'risk': "smallest position risks too much of the account",
    'size': "position too small for the fees",
    'short_impact': "short, impact too low",
    'short_price': "short, share price too low",
    'volatility': "stock too calm or too erratic for a long",
    'wrong_company': "ticker belongs to another company",
    # fills.entry_problem. A 'stale' record opened at the old price it was
    # refused for, so its results flatter it - the price hadn't caught up.
    'stale': "no fresh price (results optimistic)",
    'spread': "bid-ask spread too wide",
}


class ShadowBook:
    def __init__(self, filename=SHADOW_FILE, cost_pct=0.0):
        self.filename = filename
        # The same round-trip cost the paper ledger charges, so the two
        # records compare like for like.
        self.cost_pct = cost_pct
        self.records = self._load()

    # --- storage -------------------------------------------------------

    def _load(self):
        if not os.path.exists(self.filename):
            return []
        try:
            with open(self.filename, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError):
            print(f"Warning: could not read {self.filename}; starting with no skipped trades")
            return []
        return [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []

    def save(self):
        try:
            os.makedirs(os.path.dirname(self.filename) or '.', exist_ok=True)
            with open(self.filename, 'w', encoding='utf-8') as f:
                json.dump(self.records, f, indent=2)
        except OSError as e:
            print(f"Error saving skipped trades: {e}")

    def reload(self):
        """Re-read the file - for the desktop GUI's viewing copy, which
        doesn't do the writing."""
        self.records = self._load()

    # --- following -----------------------------------------------------

    def open_records(self):
        return [r for r in self.records if r['status'] == 'OPEN']

    def closed(self):
        return [r for r in self.records if r['status'] == 'CLOSED']

    def has_open(self, ticker):
        return any(r['ticker'] == ticker and r['status'] == 'OPEN' for r in self.records)

    def is_full(self):
        return len(self.open_records()) >= config.MAX_SHADOW_POSITIONS

    def track(self, ticker, company, direction, entry_price, plan, horizon=None,
              impact=None, confidence=None, source_trust=None, headline=None,
              url=None, benchmark_price=None, spread_pct=None, signal=None):
        """Start following a signal strategy.plan_trade refused. Returns the
        record, or None when there is no price, the ticker is already being
        followed (one story tends to arrive as several articles), or
        MAX_SHADOW_POSITIONS are open already. `entry_price` is the fill a
        real entry would have got (fills.py) and `spread_pct` the spread it
        crossed, which the exit pays again on the way out. `signal` holds
        paper_trader.SIGNAL_FIELDS - the model, prompt and timings."""
        if not ticker or not entry_price or self.has_open(ticker) or self.is_full():
            return None
        horizon = (horizon or '').upper()
        if horizon not in strategy.HORIZON_TRADING_DAYS:
            horizon = strategy.DEFAULT_HORIZON
        stop_pct = plan['stop_pct']
        opened_at = now_local()
        record = {
            "id": uuid.uuid4().hex[:12],
            "ticker": ticker,
            "company": company or ticker,
            "direction": direction,
            "strategy": strategy.STRATEGY_VERSION,
            **{key: (signal or {}).get(key) for key in SIGNAL_FIELDS},
            # Which rule refused it, and why - what the results are split by.
            "skip_rule": plan.get('rule'),
            "skip_reason": plan.get('reason'),
            "source_trust": source_trust,
            "impact": impact,
            "horizon": horizon,
            "confidence": confidence,
            "expected_move_pct": plan.get('expected_move_pct'),
            "already_moved_pct": plan.get('already_moved_pct'),
            "moved_from": plan.get('moved_from'),
            "market_move_pct": plan.get('market_move_pct'),
            "atr_pct": plan.get('atr_pct'),
            "headline": headline,
            "url": url,
            "entry_price": entry_price,
            "spread_pct": spread_pct,
            # The exit state strategy.update_exit reads and ratchets - the
            # same fields a real watch carries (watch_manager.add_watch).
            "target_pct": plan['target_pct'],
            "stop_pct": stop_pct,
            "stop_gain": round(-stop_pct, 6),
            "stop_loss_price": round(strategy.price_at_gain(direction, entry_price, -stop_pct), 4),
            # The first-day stop, as a real position has it (stop_distance).
            "settled_stop_pct": plan.get('settled_stop_pct'),
            "first_day_until": (strategy.first_session_end(opened_at, ticker).isoformat()
                                if plan.get('settled_stop_pct') else None),
            "peak_gain": 0.0,
            "let_run": bool(config.LET_WINNERS_RUN),
            "take_half": strategy.takes_half(_nominal_size(
                {'stop_pct': stop_pct, 'confidence': confidence, 'impact': impact})),
            "trailing": False,
            "opened_at": opened_at.isoformat(),
            "expires_at": strategy.time_exit_at(opened_at, horizon, ticker).isoformat(),
            "benchmark": markets.benchmark_for(ticker),
            "benchmark_entry": benchmark_price,
            "mae_pct": 0.0,
            "mfe_pct": 0.0,
            "last_price": entry_price,
            "status": "OPEN",
            "exit_price": None,
            "closed_at": None,
            "reason": None,
            "benchmark_exit": None,
            "gross_pct": None,
            "net_pct": None,
            "benchmark_pct": None,
            "alpha_pct": None,
        }
        self.records.append(record)
        self._trim()
        self.save()
        return record

    def mark_price(self, record, price):
        """Note a price seen while open. Not saved here - the watch check
        saves once per pass."""
        move = strategy.pct_move(record['direction'], record['entry_price'], price)
        record['mfe_pct'] = round(max(record['mfe_pct'], move), 6)
        record['mae_pct'] = round(min(record['mae_pct'], move), 6)
        record['last_price'] = price

    def close(self, record, reason, price, benchmark_price=None, now=None):
        """Settle a record whose exit fired. Not saved here, like mark_price."""
        gross = strategy.blended_gain(
            record, strategy.pct_move(record['direction'], record['entry_price'], price))
        cost = costs.round_trip_pct(record, size=_nominal_size(record), base_pct=self.cost_pct)
        record.update(
            status='CLOSED', reason=reason, exit_price=price,
            closed_at=(now or now_local()).isoformat(),
            gross_pct=round(gross, 6), cost_pct=round(cost, 6), net_pct=round(gross - cost, 6),
            benchmark_exit=benchmark_price,
            mfe_pct=round(max(record['mfe_pct'], gross), 6),
            mae_pct=round(min(record['mae_pct'], gross), 6),
        )
        start = record.get('benchmark_entry')
        if start and benchmark_price:
            bench = (benchmark_price - start) / start
            record['benchmark_pct'] = round(bench, 6)
            # The same market-neutral baseline as paper_trader.close_trade.
            baseline = -bench if record['direction'] == strategy.SHORT else bench
            record['alpha_pct'] = round(record['net_pct'] - baseline, 6)
        return record

    # --- reporting -----------------------------------------------------

    def summary(self):
        """How the refused signals did, per refusing rule: count, win rate,
        expectancy after costs, average alpha. A rule whose refusals would
        have made money is keeping the app out of winners."""
        closed = self.closed()
        groups = {}
        for r in closed:
            groups.setdefault(r.get('skip_rule') or '?', []).append(r)
        return {
            "open": len(self.open_records()),
            "closed": len(closed),
            "expectancy": _avg([r['net_pct'] for r in closed]),
            "by_rule": {rule: _stats(rs) for rule, rs in sorted(groups.items())},
        }

    def overview(self, recent=30):
        """Everything the Paper trading views show about skipped trades."""
        return {
            "summary": self.summary(),
            "open": sorted(self.open_records(), key=lambda r: r['opened_at'], reverse=True),
            "closed_recent": sorted(self.closed(), key=lambda r: r['closed_at'] or '',
                                    reverse=True)[:recent],
        }

    def _trim(self):
        closed = self.closed()
        excess = len(closed) - MAX_STORED_CLOSED
        if excess <= 0:
            return
        oldest = sorted(closed, key=lambda r: r['closed_at'] or '')[:excess]
        drop = {r['id'] for r in oldest}
        self.records = [r for r in self.records if r['id'] not in drop]


def _nominal_size(record):
    """The position a skipped trade would have been given in a fresh paper
    account - the size its fixed fees are charged on (costs.py), as it was
    never really sized."""
    s = paper_account.settings()
    stop = record.get('stop_pct') or strategy.max_stop_pct()
    conv = paper_account.conviction(record.get('confidence'), record.get('impact'))
    return paper_account.wanted_size(s['budget'], stop, conv, s)[0]


def _avg(values):
    return (sum(values) / len(values)) if values else None


def _stats(records):
    rets = [r['net_pct'] for r in records]
    alphas = [r['alpha_pct'] for r in records if r.get('alpha_pct') is not None]
    return {
        "trades": len(rets),
        "win_rate": sum(1 for x in rets if x > 0) / len(rets),
        "expectancy": _avg(rets),
        "avg_alpha": _avg(alphas),
    }
