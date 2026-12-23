"""The paper record run as an account: a budget, position sizes, cash.

The ledger (paper_trader.py) records each trade as a percentage - what the
price did between the entry and the exit signal. This module turns those
percentages into money: it replays the ledger through an account that starts
with config.PAPER_BUDGET, sizes every trade by risk, ties the cash up while
the position is open, and refuses a trade the cash can't cover.

Everything here is computed from the ledger on request rather than stored,
which is what makes it cheap to re-size the old trades under the current
rules: nothing about an account is written down
anywhere except the trades themselves and their price marks.

Sizing (position_size)
----------------------
    size = account x risk_pct x conviction / stop distance

- "account" is the budget plus realised P/L - not marked to market, so a
  position's size doesn't swing with other positions' open gains.
- The stop distance is the trade's own (strategy.stop_pct_for: 1.5x the
  stock's daily range), so volatility is priced in: a trade that goes wrong
  costs about risk_pct of the account whichever stock it was.
- conviction is a nudge by the story's impact (CRITICAL x0.85). It used to
  scale with the AI's confidence too (60 -> x0.75 .. 100 -> x1.25), until the
  ledger showed confidence predicting results backwards; that scale is now
  flat (CONVICTION_LOW/HIGH).
- Capped at PAPER_MAX_POSITION_PCT of the account and at the cash free; a
  position that would come out under PAPER_MIN_POSITION is refused.
- Where that is so small that the broker's fixed fees (costs.py) would cost
  more than PAPER_MAX_FEE_PCT of it, the position is raised to the smallest
  size they allow - past PAPER_MAX_POSITION_PCT if need be - when the cash
  covers it and its loss at the stop is at most PAPER_MAX_RISK_PCT of the
  account. Otherwise it is refused, saying which of these it failed.

A position still open keeps the size it was really opened with (the ledger's
position_usd) whatever the rules say now: excluding an earlier trade or
changing a setting can't take it out of the account and free the cash it
holds. If that leaves less than nothing, cash is negative and new entries are
refused for cash until it isn't. A closed trade is sized by today's rules;
with the settings unchanged and nothing excluded that is the size it had, as
the live decision was made on this same replay.

With PAPER_ACCOUNT_SINCE set, only trades opened from then on are in the
account: older ones - still open or not - neither use its cash nor add to it.

Every trade is costed the same way (costs.py: the fixed fee on the size
given here, currency conversion, PAPER_COST_PCT), closed ones included -
the account is the record under today's rules, as its sizes are.

Costs are charged at the entry (the spread is paid the moment a position
opens), so an open position is valued at size x (1 + move - costs - half its
spread) - its move measured from the fill it opened at, to the last trade,
less the other half of the spread closing it would pay (fills.exit_haircut)
- and a closed one at size x (1 + net_pct), the same figure once it closes.
"""

import datetime

import config
import costs
import fills
import strategy
from local_time import TIMEZONE

LONG = strategy.LONG
SHORT = strategy.SHORT

# Conviction nudge. MIN_CONFIDENCE (60 by default) is the lowest confidence
# that raises an alert at all, so that is where the scale starts.
#
# Flat since strategy v9: the model's confidence turned out inversely related
# to results (Oct 2026 review: 60-69 averaged +7.7% a trade, 80+ -10.4%), so
# leaning on it made the losers the biggest positions. The scale is kept for
# whatever replaces it - sizing by the event type's own record (issue
# #13), once there are enough trades per type to fit it.
CONFIDENCE_LOW, CONFIDENCE_HIGH = 60, 100
CONVICTION_LOW, CONVICTION_HIGH = 1.0, 1.0
# CRITICAL was x1.15 until strategy v9; the Oct 2026 review found CRITICAL
# trades averaging -9.7% (7 trades) against +4.1% for HIGH - mostly headlines
# reporting a move already made. Now a reason for a smaller position.
IMPACT_CONVICTION = {"CRITICAL": 0.85}


def conviction(confidence, impact):
    """Multiplier on the risk a trade is given, from its confidence and
    impact. 1.0 when neither is known (the keyword engine has no confidence)."""
    mult = 1.0
    if confidence is not None:
        c = min(max(float(confidence), CONFIDENCE_LOW), CONFIDENCE_HIGH)
        f = (c - CONFIDENCE_LOW) / (CONFIDENCE_HIGH - CONFIDENCE_LOW)
        mult = CONVICTION_LOW + f * (CONVICTION_HIGH - CONVICTION_LOW)
    return mult * IMPACT_CONVICTION.get((impact or '').upper(), 1.0)


def settings(risk_pct=None):
    """The account settings, read live from config."""
    return {
        'budget': float(config.PAPER_BUDGET),
        'risk_pct': float(config.PAPER_RISK_PCT if risk_pct is None else risk_pct),
        'max_position_pct': float(config.PAPER_MAX_POSITION_PCT),
        'min_position': float(config.PAPER_MIN_POSITION),
        'max_fee_pct': float(config.PAPER_MAX_FEE_PCT or 0),
        'max_risk_pct': float(config.PAPER_MAX_RISK_PCT or 0),
    }


def start_time(text):
    """A PAPER_ACCOUNT_SINCE value in epoch seconds; ValueError when it isn't
    a date. One without a time or a timezone is local, like the timestamps in
    the ledger."""
    since = datetime.datetime.fromisoformat(str(text).strip())
    if since.tzinfo is None:
        since = TIMEZONE.localize(since)
    return since.timestamp()


# The future start last warned about, so that it is said once and not at
# every replay.
_warned_since = None


def account_since():
    """When the account starts (config.PAPER_ACCOUNT_SINCE), in epoch
    seconds, or None when it counts every trade. A start still to come (the
    settings page refuses one, a hand edit doesn't) is ignored until then:
    no trade would be in the account, so none would use its cash."""
    global _warned_since
    text = str(config.PAPER_ACCOUNT_SINCE or '').strip()
    if not text:
        return None
    try:
        since = start_time(text)
    except ValueError:
        return None
    if since > datetime.datetime.now(datetime.timezone.utc).timestamp():
        if _warned_since != text:
            _warned_since = text
            print(f"[paper account] PAPER_ACCOUNT_SINCE {text} is in the future - ignored until "
                  f"then, every trade counts", flush=True)
        return None
    return since


def risk_levels():
    """The risk levels drawn as graphs: just the one that trades."""
    return [float(config.PAPER_RISK_PCT)]


def wanted_size(account, stop, conv, s):
    """The size a trade should get, cash aside: (dollars, whether it was
    raised to the smallest size the fixed fees allow)."""
    size = min(account * s['risk_pct'] * conv / stop, account * s['max_position_pct'])
    floor = costs.min_size_for_fees(s.get('max_fee_pct'))
    if size < floor and s.get('max_risk_pct'):
        return max(floor, s['min_position']), True
    return size, False


def position_size(account, cash, stop_pct, confidence, impact, s):
    """How much to put into a new trade: {'size', 'risk_usd', 'conviction'},
    or {'size': None, 'rule', 'reason'} when it can't be opened - for want of
    cash ('cash'), because the smallest position the fees allow would risk
    too much ('risk'), or because the position or the account is too small
    ('size'). `s` is settings()."""
    # To the cent, as the account reports them: the replay has to reach the
    # same answer later as the live decision did.
    account, cash = round(account, 2), round(cash, 2)
    stop = stop_pct if stop_pct and stop_pct > 0 else strategy.max_stop_pct()
    conv = conviction(confidence, impact)
    floor = costs.min_size_for_fees(s.get('max_fee_pct'))
    size, raised = wanted_size(account, stop, conv, s)
    fee_text = (f"${float(config.PAPER_FEE_PER_ORDER or 0):,.2f} an order may cost at most "
                f"{(s.get('max_fee_pct') or 0) * 100:.1f}% of it")

    def no(rule, reason):
        return {'size': None, 'conviction': conv, 'rule': rule, 'reason': reason}

    if raised:
        if account < size:
            return no('size', f"the paper account is down to ${max(account, 0):,.2f}, under the "
                              f"${size:,.2f} the smallest position takes ({fee_text})")
        risk, limit = size * stop, account * s['max_risk_pct']
        if risk > limit + 1e-9:
            return no('risk', f"the smallest position the broker's fees allow (${size:,.2f}) would "
                              f"lose ${risk:,.2f} at its {stop * 100:.1f}% stop - over "
                              f"{s['max_risk_pct'] * 100:.1f}% of the ${account:,.2f} paper account")
    elif size < floor:
        return no('size', f"a ${size:,.2f} position is too small for the broker's fees - "
                          f"{fee_text}, which takes ${floor:,.2f}")
    elif size < s['min_position']:
        return no('size', f"a ${size:,.2f} position is under the ${s['min_position']:,.2f} minimum - "
                          f"the ${account:,.2f} paper account is too small for this stock's stop")
    need = max(floor, s['min_position'])
    if cash < need:
        why = "the least the broker's fees allow" if floor > s['min_position'] else "the minimum"
        return no('cash', f"not enough cash in the paper account (${max(cash, 0):,.2f} free of "
                          f"${account:,.2f}; a position takes ${need:,.2f}, {why})")
    size = min(size, cash)
    return {'size': round(size, 2), 'risk_usd': round(size * stop, 2), 'conviction': round(conv, 3)}


def _open_gain(trade, price):
    """An open trade's gain at `price` - on the whole position, when half of
    it was already sold at the target (strategy.blended_gain)."""
    return strategy.blended_gain(trade, strategy.pct_move(trade['direction'], trade['entry_price'], price))


def _epoch(value):
    try:
        return datetime.datetime.fromisoformat(value).timestamp()
    except (TypeError, ValueError):
        return None


def _iso(ts):
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).isoformat()


def replay(trades, cost_pct, risk_pct=None, marks=(), prices=None, now=None, curve=True):
    """Run the ledger's `trades` through a fresh account at `risk_pct`.

    `marks` are (epoch seconds, {watch_id: price}) snapshots of the open
    positions (PaperTrader.marks) and `prices` today's {ticker: price}, for
    valuing open positions along the way and now. Without them an open
    position is valued at its entry, less the cost.

    Returns the account: equity (marked to market), cash (the free funds -
    down by a position's size when it opens, back up by size + P/L when it
    closes; every curve point carries it too), what is invested,
    realised and unrealised P/L, max drawdown, the position each trade got
    (`sizes`, by watch id) or why it got none (`skipped`), and - unless
    curve=False - the points of its equity curve. An open trade has the size
    recorded when it opened, a closed one the size today's rules give it. Trades from before
    PAPER_ACCOUNT_SINCE aren't in it at all: no size, no reason, only listed
    in `before`.
    """
    s = settings(risk_pct)
    since = account_since()
    before = set()
    now_ts = (now or datetime.datetime.now(datetime.timezone.utc)).timestamp()

    # Closes before opens at the same moment (the cash comes back first),
    # and marks last.
    events = []
    for t in trades:
        opened = _epoch(t.get('opened_at'))
        if opened is None or t.get('entry_price') in (None, 0):
            continue
        if since is not None and opened < since:
            before.add(t.get('watch_id'))
            continue
        events.append((opened, 1, 'open', t))
        if t.get('status') == 'CLOSED' and t.get('net_pct') is not None:
            closed = _epoch(t.get('closed_at'))
            if closed is not None:
                events.append((max(closed, opened), 0, 'close', t))
    for ts, snapshot in marks:
        if since is not None and ts < since:
            continue
        events.append((ts, 2, 'mark', snapshot))
    events.sort(key=lambda e: (e[0], e[1]))

    cash = s['budget']
    realised = 0.0
    held = {}          # watch_id -> {'size', 'trade', 'pct'}
    sizes, skipped, nets = {}, {}, {}
    points = []
    peak = s['budget']
    max_dd = 0.0

    def equity():
        return cash + sum(p['size'] * (1 + p['pct']) for p in held.values())

    def point(ts, kind, **extra):
        nonlocal peak, max_dd
        value = equity()
        peak = max(peak, value)
        if peak > 0:
            max_dd = max(max_dd, (peak - value) / peak)
        if curve:
            points.append(dict(t=_iso(ts), equity=round(value, 2), cash=round(cash, 2),
                               kind=kind, **extra))

    if events:
        point(events[0][0], 'start')

    for ts, _, kind, item in events:
        if kind == 'mark':
            moved = False
            for wid, price in item.items():
                p = held.get(wid)
                if p and price:
                    t = p['trade']
                    p['pct'] = (_open_gain(t, price) - p['cost'] - fills.exit_haircut(t))
                    moved = True
            if moved:
                point(ts, 'mark', open=len(held))
            continue

        t = item
        wid = t.get('watch_id')
        if kind == 'open':
            # A live position is a fact, not a decision to make again.
            if t.get('status') == 'OPEN' and t.get('position_usd'):
                got = {'size': t['position_usd']}
            else:
                got = position_size(s['budget'] + round(realised, 2), cash, t.get('stop_pct'),
                                    t.get('confidence'), t.get('impact'), s)
            if got['size'] is None:
                skipped[wid] = got['reason']
                continue
            sizes[wid] = got['size']
            cash -= got['size']
            # Worth, the moment it opens, what selling it straight back would
            # get: the whole spread and the cost down.
            cost = costs.round_trip_pct(t, got['size'], cost_pct)
            held[wid] = {'size': got['size'], 'trade': t, 'cost': cost,
                         'pct': -cost - 2 * fills.exit_haircut(t)}
            point(ts, 'open', ticker=t.get('ticker'), dir=t.get('direction'), size=got['size'])
            if curve:
                held[wid]['point'] = points[-1]
        elif wid in held:
            p = held.pop(wid)
            # Costed like it was sized: under today's rules, on the size the
            # replay gave it (costs.py) - not with whatever flat cost was
            # charged when it closed. A trade with no gross recorded keeps
            # its net.
            net = (t['gross_pct'] - p['cost'] if t.get('gross_pct') is not None
                   else t['net_pct'])
            nets[wid] = round(net, 6)
            pnl = p['size'] * net
            realised += pnl
            cash += p['size'] + pnl
            point(ts, 'close', ticker=t.get('ticker'), dir=t.get('direction'),
                  size=p['size'], net_pct=round(net, 6), pnl=round(pnl, 2))

    # Now: open positions at today's prices, where there are any.
    for p in held.values():
        price = (prices or {}).get(p['trade']['ticker'])
        if price:
            t = p['trade']
            p['pct'] = (_open_gain(t, price) - p['cost'] - fills.exit_haircut(t))
    if events:
        point(max(now_ts, events[-1][0]), 'now', open=len(held))
    # The entries of the positions still open, flagged with where they
    # stand now, so the graph can mark them apart from the closed ones.
    for p in held.values():
        if 'point' in p:
            p['point'].update(still_open=True, now_pct=round(p['pct'], 6),
                              now_pnl=round(p['size'] * p['pct'], 2))

    invested = sum(p['size'] for p in held.values())
    unrealised = sum(p['size'] * p['pct'] for p in held.values())
    value = equity()
    return {
        'risk_pct': s['risk_pct'],
        'budget': s['budget'],
        'equity': round(value, 2),
        'cash': round(cash, 2),
        'invested': round(invested, 2),
        'realised_pnl': round(realised, 2),
        'unrealised_pnl': round(unrealised, 2),
        'total_return': (value - s['budget']) / s['budget'] if s['budget'] else 0.0,
        'max_drawdown': max_dd,
        'taken': len(sizes),
        'open': len(held),
        'skipped_cash': len(skipped),
        'sizes': sizes,
        # Each closed trade's return after the costs above, by watch id.
        'nets': nets,
        'skipped': skipped,
        'before': before,
        # When it starts, as set ("" for the whole ledger).
        'since': config.PAPER_ACCOUNT_SINCE if since is not None else "",
        'curve': points,
    }
