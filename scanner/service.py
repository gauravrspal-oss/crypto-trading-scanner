"""Background scanner orchestration, caching, and candidate preparation."""
from __future__ import annotations

import concurrent.futures as futures
import logging
import threading
import time

import requests

from .config import (
    ACTIVE_SECS, AGAINST, CHASE, MAX_MARKETS, MAX_SPREAD, PULLBACK, REFRESH_SECS,
    SHORTLIST,
)
from .market_data import frames, history_for, minute, num, tickers
from .signals import choose, confirm_ready, evaluate, expire, hold, validate

def assess(symbol, cache=None):
    """Build a market candidate and return its reusable closed-candle cache."""
    bars, start = history_for(symbol, cache)
    one, five, forming = frames(bars, start)
    plan = evaluate(one, five)
    plan['symbol'] = symbol
    # Do not promote a partially formed bar on the next refresh.
    bars.pop(minute(start), None)
    return plan, bars, forming, start

class Scanner:
    """Shared by all tabs in a Gunicorn worker. Network I/O never holds the API lock."""
    def __init__(self):
        self.lock = threading.Lock()
        self.active_until = 0
        self.broad = self.fast = None
        self.pool = {}
        self.snapshot = None
        self.progress = (0, 0, 0)
        self.error = None
        self.wake = threading.Event()
        self.decision_cycle = None
        self.decision_roster = {1: [], -1: []}
        self.decision_cards = {}

    def touch(self):
        """Keep background workers active and start them if they are stopped."""
        with self.lock:
            self.active_until = time.monotonic() + ACTIVE_SECS
            for attr, fn in [('broad', self.discover), ('fast', self.refresh)]:
                thread = getattr(self, attr)
                if thread is None or not thread.is_alive():
                    thread = threading.Thread(target=fn, daemon=True, name=attr)
                    setattr(self, attr, thread)
                    thread.start()

    def active(self):
        """Report whether a request currently keeps the scanner running."""
        with self.lock:
            return time.monotonic() < self.active_until

    def discover(self):
        """Refresh the broad market list and publish candidates as data arrives."""
        # One broad pass per minute. Publish partial rankings as soon as data arrives.
        cache = {}
        with futures.ThreadPoolExecutor(max_workers=10) as executor:
            while self.active():
                try:
                    markets = tickers()
                    symbols = sorted(markets, key=lambda s: num(markets[s]['turnover_usd']),
                                     reverse=True)[:MAX_MARKETS]
                    with self.lock:
                        self.progress = (0, len(symbols), 0)
                        self.pool = {s: x for s, x in self.pool.items() if s in symbols}
                        self.error = None
                    pending = {executor.submit(assess, s, cache.get(s)): s for s in symbols}
                    good = 0
                    for n, f in enumerate(futures.as_completed(pending), 1):
                        if not self.active():
                            for job in pending:
                                job.cancel()
                            return
                        sym = pending[f]
                        try:
                            plan, bars, _, _ = f.result()
                            cache[sym] = bars
                            q = markets[sym].get('quotes') or {}
                            try:
                                b, a = num(q['best_bid']), num(q['best_ask'])
                                if not 0 < b <= a or (a-b)/((a+b)/2) > MAX_SPREAD:
                                    plan = hold(plan, 'Wide spread', 'NO TRADE')
                            except (KeyError, ValueError, TypeError):
                                plan = hold(plan, 'No quote', 'NO TRADE')
                            good += 1
                        except (requests.RequestException, KeyError, TypeError, ValueError, IndexError):
                            plan = None
                            cache.pop(sym, None)
                        with self.lock:
                            if plan:
                                self.pool[sym] = (plan, bars)
                            else:
                                self.pool.pop(sym, None)
                            self.progress = (n, len(symbols), good)
                            if (good == 1 and plan) or n == len(symbols):
                                self.wake.set()
                    cache = {s: cache[s] for s in symbols if s in cache}
                    if not good:
                        raise ValueError('No complete candles')
                    next_run = minute(time.time()) + 61
                except Exception as exc:
                    logging.warning('Discovery unavailable (%s)', type(exc).__name__)
                    with self.lock:
                        self.error = 'Market scan interrupted. Retrying…'
                        self.pool = {}
                        self.snapshot = None
                    next_run = time.time() + 8
                while self.active() and time.time() < next_run:
                    time.sleep(.5)

    def refresh(self):
        """Recheck shortlisted candidates and publish fresh readiness states."""
        # This independent loop never waits for the other 92 markets.
        burned = set()
        ready_checks = {}
        with futures.ThreadPoolExecutor(max_workers=9) as executor:
            while self.active():
                started = time.monotonic()
                with self.lock:
                    rows = [v[0] for v in self.pool.values()]
                    top, bottom = choose(rows)
                    subset = {r['symbol']: self.pool[r['symbol']][1] for r in top+bottom}
                if not subset:
                    ready_checks = {}
                    self.wake.wait(.5)
                    self.wake.clear()
                    continue
                try:
                    qjob = executor.submit(tickers)
                    jobs = {s: executor.submit(assess, s, data) for s, data in subset.items()}
                    quotes = qjob.result()
                    checked_rows = []
                    next_ready_checks = {}
                    for symbol, job in jobs.items():
                        try:
                            plan, bars, forming, start = job.result()
                            tick = quotes.get(symbol) or {}
                            plan['underlying'] = tick.get('underlying_asset_symbol') or symbol.removesuffix('USD')
                            x = validate(plan, tick, forming, start, time.time())
                            key = (symbol, x['candle_close'], x['direction'])
                            if x['status'] == 'INVALIDATED':
                                burned.add(key)
                            if key in burned:
                                x = hold(x, 'Stop or target already reached', 'INVALIDATED')
                            x, confirmations = confirm_ready(x, ready_checks.get(key, 0))
                            if confirmations:
                                next_ready_checks[key] = confirmations
                            checked_rows.append(x)
                            # Demote failed setups so another candidate gets a check.
                            with self.lock:
                                existing = self.pool.get(symbol)
                                if existing and existing[0]['candle_close'] <= x['candle_close']:
                                    self.pool[symbol] = (x, bars)
                        except (requests.RequestException, ValueError, KeyError, TypeError, IndexError):
                            continue
                    finished = time.time()
                    burned = {k for k in burned if k[1] >= minute(finished)}
                    ready_checks = next_ready_checks
                    with self.lock:
                        self.snapshot = (finished, [expire(r, finished) for r in checked_rows])
                except Exception as exc:
                    logging.warning('Recheck unavailable (%s)', type(exc).__name__)
                    ready_checks = {}
                    with self.lock:
                        self.snapshot = None
                self.wake.wait(max(.4, REFRESH_SECS - (time.monotonic() - started)))
                self.wake.clear()

    def result(self, now):
        """Return the current API payload with expired levels safely removed."""
        cycle = minute(now)
        with self.lock:
            n, size, good = self.progress
            snap, error = self.snapshot, self.error
            if cycle != self.decision_cycle:
                self.decision_cycle = cycle
                self.decision_roster = {1: [], -1: []}
                self.decision_cards = {}

            asof, rows = snap or (now, [])
            current = {
                (card['symbol'], card['direction']): expire(card, now)
                for card in rows
                if card['candle_close'] == cycle
            }
            top, bottom = choose(list(current.values()))
            for direction, ranked in ((1, top), (-1, bottom)):
                roster = self.decision_roster[direction]
                for card in ranked:
                    key = (card['symbol'], direction)
                    if key not in roster and len(roster) < SHORTLIST:
                        roster.append(key)
                    if key in roster:
                        self.decision_cards[key] = card

            results = {1: [], -1: []}
            for direction, roster in self.decision_roster.items():
                for key in roster:
                    card = current.get(key, self.decision_cards.get(key))
                    if not card:
                        continue
                    if snap is None:
                        card = hold(card, 'Market check unavailable', 'EXPIRED')
                    else:
                        card = expire(card, now)
                    self.decision_cards[key] = card
                    results[direction].append(card)

        bullish, bearish = results[1], results[-1]
        return dict(version=6, server_time=now, asof=asof, selected=size, analyzed=good,
                    processed=n, failed=n-good, running=n<size or not size, error=error,
                    bullish=bullish, bearish=bearish,
                    limits=dict(against=AGAINST, chase=CHASE, pullback=PULLBACK, spread=MAX_SPREAD))
