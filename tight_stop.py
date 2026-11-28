"""A tighter stop loss, followed alongside the live one on the same positions.

Stop-loss exits are the biggest drain on the record (issue #10), and the
stop-loss study (paper_report.py --stops) says a tighter stop would have done
better - but it is read off recorded worst excursions, assumes a touched stop
always fired first, and knows nothing of the first-day stop. This measures it
forward instead: every live position gets a twin that differs only in its
stop, run bar by bar through the same exit rules (strategy.update_exit_bar)
in the same watch pass, on the same bars. The live stop is never touched.

The variant is "the live rules with STOP_LOSS_PCT at config.TIGHT_STOP_PCT":

  * settled stop  = min(live settled stop, TIGHT_STOP_PCT). The live one is
    STOP_ATR_MULT x ATR clamped to [STOP_MIN_PCT, STOP_LOSS_PCT]; lowering
    the cap gives exactly this. A calm stock whose live stop is already
    inside the cap gets an identical twin, which is what the cap would do.
  * first-day stop = the settled one x the FIRST_DAY_STOP_MULT the position
    opened with, until the same first_day_until. A position opened with the
    multiplier off has one distance throughout, like live.
  * the trail behind the best price and the tight trail past the target
    (TRAIL_AFTER_TARGET_MULT x the settled stop) follow from the stop, as
    they would live. Target, half-at-target, break-even, the time exit,
    the age limit and no_price are the live position's own.

Because every stop rule only ever raises the stop and the twin's distances
are never wider, the twin is out at or before the live position. Whatever
closes the live one - its own exit, the time exit, a manual sell - closes a
twin still open at the same price.

Costs: the size the live position was opened with, so the fixed fees are
the same; a stop fills half the spread beyond its level, as live, using the
spread paid on entry (no quote is requested for the twin).

No extra price requests: the twin rides on the bars the watch check already
fetched for its position. While open its state lives on the watch itself
(watch['tight_stop']), saved with watches.json in the one write per pass that
already happens; data/tight_stop.json is written only when a position closes,
one record each, the newest MAX_STORED kept.
"""

import json
import os

import config
import costs
import fills
import strategy

TIGHT_FILE = "data/tight_stop.json"

# The key the twin's state lives under on a watch.
KEY = 'tight_stop'

# Closed comparisons kept. Far more than the ~30 the comparison needs.
MAX_STORED = 500

# What update_exit_bar mutates on the twin, copied back after each bar.
_STATE_FIELDS = ('stop_gain', 'stop_loss_price', 'peak_gain', 'trailing', 'half_exit_gain')


def cap_pct():
    """The variant's stop cap, or None when it is switched off."""
    pct = config.TIGHT_STOP_PCT
    return pct if pct and pct > 0 else None


def variant_state(watch, cap):
    """The twin's starting exit state for live position `watch`."""
    live_settled = watch.get('settled_stop_pct') or watch.get('stop_pct') or strategy.max_stop_pct()
    settled = min(live_settled, cap)
    first_day = watch.get('settled_stop_pct') and watch.get('first_day_until')
    # The multiplier the position opened with, not today's setting.
    mult = (watch['stop_pct'] / watch['settled_stop_pct']) if first_day else 1.0
    stop = round(settled * mult, 6)
    return {
        "cap_pct": cap,
        "stop_pct": stop,
        "settled_stop_pct": round(settled, 6) if first_day else None,
        "first_day_until": watch.get('first_day_until') if first_day else None,
        "stop_gain": -stop,
        "stop_loss_price": round(strategy.price_at_gain(
            watch.get('direction', strategy.LONG), watch['entry_price'], -stop), 4),
        "peak_gain": 0.0,
        "trailing": False,
        "half_exit_gain": None,
        "status": "OPEN",
        "reason": None,
        "exit_price": None,
        "closed_at": None,
    }


def _view(watch, state):
    """The live position with the twin's stop - what the exit rules run on."""
    view = dict(watch)
    view.update({k: state[k] for k in ('stop_pct', 'settled_stop_pct', 'first_day_until')})
    view.update({k: state.get(k) for k in _STATE_FIELDS})
    if state.get('half_exit_gain') is None:
        view.pop('half_exit_gain', None)
    return view


class TightStopBook:
    def __init__(self, filename=TIGHT_FILE, cost_pct=0.0):
        self.filename = filename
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
            print(f"Warning: could not read {self.filename}; starting with no tight-stop results")
            return []
        return [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []

    def save(self):
        try:
            os.makedirs(os.path.dirname(self.filename) or '.', exist_ok=True)
            with open(self.filename, 'w', encoding='utf-8') as f:
                json.dump(self.records, f, indent=2)
        except OSError as e:
            print(f"Error saving tight-stop results: {e}")

    # --- following -----------------------------------------------------

    @staticmethod
    def attach(watch):
        """Give a live position its twin, on its first watch pass (before
        any bar has been read - the twin has to see every bar the live one
        does). A position already priced when the variant was switched on
        is left without one. Returns the twin's state or None."""
        state = watch.get(KEY)
        if state is not None:
            return state
        cap = cap_pct()
        if cap is None or watch.get('last_bar_ts') is not None or watch.get('status') != 'OPEN':
            return None
        watch[KEY] = variant_state(watch, cap)
        return watch[KEY]

    def step(self, watch, bar, cost_pct, when, in_session=True):
        """Run one in-session 1-minute bar through the twin's exits. Called
        for each bar the live position reads, before it reads it. Mutates
        watch[KEY]; saved with the watch."""
        state = watch.get(KEY)
        if not state or state.get('status') != 'OPEN':
            return None
        view = _view(watch, state)
        reason, level, _ = strategy.update_exit_bar(view, bar, cost_pct, when)
        state.update({k: view.get(k) for k in _STATE_FIELDS})
        if reason:
            fill = fills.exit_fill(watch.get('direction', strategy.LONG), level, {}, in_session,
                                   fallback_spread=watch.get('spread_pct'), at_level=True)
            state.update(status='CLOSED', reason=reason, exit_price=fill['price'],
                         closed_at=when.isoformat())
        return reason

    def settle(self, watch, live_trade=None, exit_price=None, now=None):
        """The live position has closed: book how its twin did next to it.
        A twin still open goes out with it, at the same price and reason.
        `live_trade` is the paper ledger's closed trade, when there is one.
        Returns the record, or None for a position without a twin."""
        state = watch.get(KEY)
        if not state:
            return None
        exit_price = exit_price if exit_price is not None else watch.get('exit_price')
        if state.get('status') == 'OPEN':
            state.update(status='CLOSED', reason=watch.get('reason'), exit_price=exit_price,
                         closed_at=watch.get('closed_at') or (now.isoformat() if now else None))
        view = _view(watch, state)
        direction = watch.get('direction', strategy.LONG)
        gross = strategy.blended_gain(view, strategy.pct_move(
            direction, watch['entry_price'], state['exit_price']))
        cost = costs.round_trip_pct(view, base_pct=self.cost_pct)
        live_settled = watch.get('settled_stop_pct') or watch.get('stop_pct')
        record = {
            "id": watch['id'],
            "ticker": watch['ticker'],
            "direction": direction,
            "strategy": watch.get('strategy'),
            "opened_at": watch.get('opened_at'),
            "closed_at": watch.get('closed_at'),
            "cap_pct": state['cap_pct'],
            "live_stop_pct": live_settled,
            "tight_stop_pct": state['settled_stop_pct'] or state['stop_pct'],
            # Whether the cap changed anything: a calm stock's live stop may
            # already sit inside it, and its twin is then the live trade.
            "differs": state['stop_pct'] < (watch.get('stop_pct') or strategy.max_stop_pct()) - 1e-9,
            "live_reason": (live_trade or {}).get('reason') or watch.get('reason'),
            "live_net_pct": (live_trade or {}).get('net_pct'),
            "tight_reason": state['reason'],
            "tight_exit_price": state['exit_price'],
            "tight_closed_at": state['closed_at'],
            "tight_gross_pct": round(gross, 6),
            "tight_net_pct": round(gross - cost, 6),
        }
        self.records = [r for r in self.records if r.get('id') != record['id']]
        self.records.append(record)
        if len(self.records) > MAX_STORED:
            self.records.sort(key=lambda r: r.get('closed_at') or '')
            self.records = self.records[-MAX_STORED:]
        self.save()
        return record

    # --- reporting -----------------------------------------------------

    def summary(self, exclude=()):
        """Live against the tighter stop on the same closed positions.
        `exclude` - ids of trades excluded from the paper record."""
        rows = [r for r in self.records
                if r.get('live_net_pct') is not None and r.get('id') not in set(exclude)]
        if not rows:
            return {"trades": 0, "differs": 0, "caps": [], "live": None, "tight": None}
        return {
            "trades": len(rows),
            "differs": sum(1 for r in rows if r.get('differs')),
            "caps": sorted({r['cap_pct'] for r in rows if r.get('cap_pct')}),
            "live": _stats([r['live_net_pct'] for r in rows],
                           [r.get('live_reason') for r in rows]),
            "tight": _stats([r['tight_net_pct'] for r in rows],
                            [r.get('tight_reason') for r in rows]),
        }


def _stats(rets, reasons):
    return {
        "expectancy": sum(rets) / len(rets),
        "win_rate": sum(1 for x in rets if x > 0) / len(rets),
        "stopped_out": sum(1 for r in reasons if r == 'stop_loss'),
    }
