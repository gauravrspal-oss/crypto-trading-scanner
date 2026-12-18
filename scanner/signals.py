"""Reusable signal scoring and trade-readiness validation functions."""
from __future__ import annotations

import statistics as st

from .config import (
    AGAINST, CHASE, FRESH_SECS, MAX_SPREAD, PULLBACK, READY_CONFIRMATIONS, ROUND_TRIP_COST, SHORTLIST,
)
from .market_data import atr, minute, num, seconds

def evaluate(c, m):
    """The V5 60/40 model produces candidates. Only validate() can release a READY card."""
    price, a, b = c[-1]['close'], atr(c), atr(m)
    if min(price, a, b) <= 0:
        raise ValueError('Insufficient price movement')

    def clamp(x):
        return max(-1, min(1, x))

    def strength(x):
        return clamp((x['close'] - x['open']) / max(x['high'] - x['low'], 1e-12))

    def pressure(rows):
        return sum(x['volume'] * strength(x) for x in rows) / max(sum(x['volume'] for x in rows), 1e-12)

    recent, prior = m[-5:], m[-10:-5]
    structure = clamp(((max(x['high'] for x in recent) - max(x['high'] for x in prior)) +
                       (min(x['low'] for x in recent) - min(x['low'] for x in prior))) / (2*b))
    momentum = clamp((m[-1]['close'] - m[-4]['close']) / (2*b))
    action = .4*structure + .4*momentum + .2*st.mean(strength(x) for x in m[-3:])
    proxy = .7*pressure(m[-6:]) + .3*pressure(c[-10:])
    spike = c[-1]['volume'] / max(st.mean(x['volume'] for x in c[-21:-1]), 1e-12)
    volume = clamp(proxy * min(1.5, max(.5, spike)))
    signed = .6*action + .4*volume
    d = (signed > 0) - (signed < 0)
    score = round(100 * abs(signed))
    reasons = []
    level = st.mean(x['close'] for x in c[-6:-1])
    if score < 20 or d*action <= 0 or d*volume <= 0:
        reasons.append('Price and volume lack confirmation')
    if c[-1]['volume'] <= 0 or d*(price-c[-2]['close']) <= 0 or d*strength(c[-1]) < .15:
        reasons.append('Waiting for 1m momentum')
    if abs(price-level) > 2.5*a:
        reasons.append('Extended move')
    if d == 1:
        stop = min(min(x['low'] for x in c[-5:]) - .2*a, price-a)
    else:
        stop = max(max(x['high'] for x in c[-5:]) + .2*a, price+a)
    risk = abs(price-stop)
    cost = price * ROUND_TRIP_COST
    target = price + d*(1.5*(risk+cost)+cost)
    blocked = risk > 3.5*a or cost > risk or min(stop, target) <= 0 or not d
    if blocked:
        reasons.append('Risk or estimated cost outside limits')
    status = 'NO TRADE' if blocked else 'WAIT FOR ENTRY' if reasons else 'CHECKING'
    return dict(status=status, direction=d, score=score, reasons=reasons,
                price=price, stop=None if reasons else stop, target=None if reasons else target,
                candle_close=c[-1]['time'] + 60, atr=a, mean=level, volatility=round(100*b/price, 3),
                pressure=round(proxy, 2), spike=round(spike, 2), candles=c[-30:])

def hold(card, reason, status='WAIT FOR ENTRY'):
    """Return a non-actionable card with entry, stop, and target levels cleared."""
    return dict(card, status=status, stop=None, target=None, entry=None,
                reasons=[reason] if reason else card['reasons'])

def ready(x):
    """Check whether a signal is currently in a confirmed Ready state."""
    return x.get('status') in ('LONG READY', 'SHORT READY')

def confirm_ready(x, consecutive):
    """Require consecutive passing checks before revealing actionable levels."""
    if not ready(x):
        return x, 0
    consecutive = min(READY_CONFIRMATIONS, consecutive + 1)
    if consecutive < READY_CONFIRMATIONS:
        return hold(x, 'Confirming with a second fresh market check', 'CHECKING'), consecutive
    return x, consecutive

def expire(card, now):
    """Remove actionable levels when their quote or decision window expires."""
    if now >= card['expires'] or now >= card.get('decision_expires', float('inf')):
        return hold(dict(card, bid=None, ask=None), 'Refreshing market data', 'EXPIRED')
    return card

def validate(plan, ticker, forming, checked, now):
    """Require an up-to-date quote and the full traded range since the reference close."""
    x = dict(plan, checked=checked,
             expires=min(checked + FRESH_SECS, plan.get('decision_expires', float('inf'))),
             ask=None, bid=None, entry=None, quote_time=None)
    if (minute(checked) != x['candle_close'] or minute(now) != x['candle_close']
            or checked > now or now >= x['expires']):
        return hold(x, 'A new candle or quote is due', 'EXPIRED')
    try:
        if ticker['symbol'] != x['symbol']:
            raise ValueError('Wrong market')
        q = ticker['quotes']
        bid, ask = num(q['best_bid']), num(q['best_ask'])
        qt = seconds(ticker['timestamp'])
        last = num(ticker['close'])
        if not 0 < bid <= ask or last <= 0 or qt > now+1 or qt < x['candle_close'] or now-qt >= FRESH_SECS:
            raise ValueError('Quote missing or old')
    except (KeyError, TypeError, ValueError):
        return hold(x, 'Waiting for a fresh quote')
    x.update(bid=bid, ask=ask, quote_time=qt, expires=min(x['expires'], qt + FRESH_SECS))
    wide = (ask-bid)/((ask+bid)/2) > MAX_SPREAD
    if x['status'] != 'CHECKING':
        return hold(x, 'Spread above 0.10%', 'NO TRADE') if wide else x
    if not forming or forming['time'] != x['candle_close']:
        return hold(x, 'Current minute unavailable')
    lo, hi = min(forming['low'], last, bid), max(forming['high'], last, ask)
    x.update(low=lo, high=hi)
    d, ref, a = x['direction'], x['price'], x['atr']
    entry = ask if d == 1 else bid
    if lo <= min(x['stop'], x['target']) or hi >= max(x['stop'], x['target']):
        return hold(x, 'Stop or target already reached', 'INVALIDATED')
    if wide:
        return hold(x, 'Spread above 0.10%', 'NO TRADE')
    if d*(entry-ref) < -AGAINST*a or d*(last-ref) < -AGAINST*a:
        return hold(x, 'Price turned against the setup')
    if d*(entry-ref) > CHASE*a or abs(entry-x['mean']) > 2.5*a:
        return hold(x, 'Price moved too far from the entry')
    if (hi-bid if d == 1 else ask-lo) > PULLBACK*a:
        return hold(x, 'Intraminute reversal')
    return dict(x, status='LONG READY' if d == 1 else 'SHORT READY', entry=entry)

def choose(rows):
    """Rank and shortlist candidates independently for long and short setups."""
    def ranked(direction):
        group = [x for x in rows if x['direction'] == direction]
        return sorted(group, key=lambda x: (ready(x) or x['status'] == 'CHECKING',
                                            x['status'] != 'NO TRADE', x['score']),
                      reverse=True)[:SHORTLIST]
    return ranked(1), ranked(-1)
