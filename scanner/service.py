"""Background scanner orchestration, caching, and candidate preparation."""
from __future__ import annotations

import concurrent.futures as futures
import logging
import threading
import time

import requests

from .config import (
    ACTIVE_SECS, AGAINST, CHASE, DECISION_SECS, MAX_MARKETS, MAX_SPREAD,
    PULLBACK, REFRESH_SECS, ROUND_TRIP_COST,
)
from .market_data import frames, history_for, minute, num, range_since, tickers, trend_15m
from .signals import choose, confirm_ready, evaluate, expire, hold, validate

def assess(symbol, cache=None):
    """Build a market candidate and return its reusable closed-candle cache."""
    bars, start = history_for(symbol, cache)
    one, five, forming = frames(bars, start)
    plan = evaluate(one, five)
    plan.update(symbol=symbol, trend_15m=trend_15m(five))
    # Do not promote a partially formed bar on the next refresh.
    bars.pop(minute(start), None)
    return plan, bars, forming, start

def refresh_context(symbol, plan, cache):
    """Fetch only fresh range/quote context; preserve the frozen decision plan."""
    bars, start = history_for(symbol, cache)
    edge = minute(start)
    forming = bars.get(edge)
    current_range = range_since(bars, forming, plan['candle_close'], start)
    current_plan = dict(plan, candle_close=edge)
    bars.pop(edge, None)
    return current_plan, bars, current_range, start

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
        self.next_decision_at = 0
        self.selected_symbols = []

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
        """Score and rank all markets once per decision window."""
        cache = {}
        with futures.ThreadPoolExecutor(max_workers=10) as executor:
            while self.active():
                scan_started = time.time()
                next_pool = {}
                try:
                    markets = tickers()
                    symbols = sorted(markets, key=lambda s: num(markets[s]['turnover_usd']),
                                     reverse=True)[:MAX_MARKETS]
                    with self.lock:
                        self.progress = (0, len(symbols), 0)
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
                        if plan:
                            next_pool[sym] = (plan, bars)
                        with self.lock:
                            self.progress = (n, len(symbols), good)
                            if good == 1 or n == len(symbols):
                                self.wake.set()
                    cache = {s: cache[s] for s in symbols if s in cache}
                    if not good:
                        raise ValueError('No complete candles')
                    top, bottom = choose([plan for plan, _ in next_pool.values()])
                    selected = [plan['symbol'] for plan in top + bottom]
                    published = time.time()
                    next_run = published + DECISION_SECS
                    for plan, _ in next_pool.values():
                        plan['decision_expires'] = next_run
                    with self.lock:
                        self.pool = next_pool
                        self.selected_symbols = selected
                        self.decision_cycle = int(published)
                        self.next_decision_at = next_run
                        self.snapshot = None
                        self.error = None
                        self.wake.set()
                except Exception as exc:
                    logging.warning('Discovery unavailable (%s)', type(exc).__name__)
                    next_run = time.time() + 8
                    with self.lock:
                        self.error = 'Market scan interrupted. Retrying…'
                        self.pool = {}
                        self.selected_symbols = []
                        self.decision_cycle = int(time.time())
                        self.next_decision_at = next_run
                        self.snapshot = None
                        self.wake.set()
                while self.active() and time.time() < next_run:
                    time.sleep(.5)

    def refresh(self):
        """Recheck frozen candidates frequently without rescoring or reranking."""
        burned = set()
        ready_checks = {}
        active_cycle = None
        with futures.ThreadPoolExecutor(max_workers=9) as executor:
            while self.active():
                started = time.monotonic()
                with self.lock:
                    cycle = self.decision_cycle
                    subset = {
                        symbol: self.pool[symbol]
                        for symbol in self.selected_symbols
                        if symbol in self.pool
                    }
                if cycle != active_cycle:
                    active_cycle = cycle
                    burned.clear()
                    ready_checks = {}
                if not subset:
                    ready_checks = {}
                    self.wake.wait(.5)
                    self.wake.clear()
                    continue
                try:
                    qjob = executor.submit(tickers)
                    jobs = {
                        symbol: executor.submit(refresh_context, symbol, plan, bars)
                        for symbol, (plan, bars) in subset.items()
                    }
                    quotes = qjob.result()
                    checked_rows = []
                    next_ready_checks = {}
                    for symbol, job in jobs.items():
                        try:
                            plan, bars, current_range, start = job.result()
                            tick = quotes.get(symbol) or {}
                            plan['underlying'] = tick.get('underlying_asset_symbol') or symbol.removesuffix('USD')
                            x = validate(plan, tick, current_range, start, time.time())
                            key = (symbol, cycle, x['direction'])
                            if x['status'] == 'INVALIDATED':
                                burned.add(key)
                            if key in burned:
                                x = hold(x, 'Stop or target already reached', 'INVALIDATED')
                            x, confirmations = confirm_ready(x, ready_checks.get(key, 0))
                            if confirmations:
                                next_ready_checks[key] = confirmations
                            checked_rows.append(x)
                            with self.lock:
                                existing = self.pool.get(symbol)
                                if (existing and
                                        existing[0]['decision_expires'] == plan['decision_expires']):
                                    self.pool[symbol] = (existing[0], bars)
                        except (requests.RequestException, ValueError, KeyError, TypeError, IndexError):
                            continue
                    finished = time.time()
                    ready_checks = next_ready_checks
                    with self.lock:
                        if cycle == self.decision_cycle:
                            self.snapshot = (finished, [expire(r, finished) for r in checked_rows])
                except Exception as exc:
                    logging.warning('Recheck unavailable (%s)', type(exc).__name__)
                    ready_checks = {}
                    with self.lock:
                        if cycle == self.decision_cycle:
                            self.snapshot = None
                self.wake.wait(max(.4, REFRESH_SECS - (time.monotonic() - started)))
                self.wake.clear()

    def result(self, now):
        """Return the current API payload with expired levels safely removed."""
        with self.lock:
            n, size, good = self.progress
            snap, error = self.snapshot, self.error
            selected = list(self.selected_symbols)
            plans = {symbol: self.pool[symbol][0] for symbol in selected if symbol in self.pool}
            decision_cycle = self.decision_cycle or 0
            next_decision_at = self.next_decision_at
        asof, rows = snap or (now, [])
        current = {card['symbol']: expire(card, now) for card in rows}
        if snap is not None:
            for symbol in selected:
                if symbol not in current and symbol in plans:
                    current[symbol] = expire(
                        hold(plans[symbol], 'Market check unavailable', 'EXPIRED'), now)
        bullish = [current[s] for s in selected if s in current and current[s]['direction'] == 1]
        bearish = [current[s] for s in selected if s in current and current[s]['direction'] == -1]
        return dict(version=6, server_time=now, asof=asof, selected=size, analyzed=good,
                    processed=n, failed=n-good, running=n<size or not size, error=error,
                    decision_cycle=decision_cycle, next_decision_at=next_decision_at,
                    decision_seconds=DECISION_SECS, round_trip_cost=ROUND_TRIP_COST,
                    bullish=bullish, bearish=bearish,
                    limits=dict(against=AGAINST, chase=CHASE, pullback=PULLBACK, spread=MAX_SPREAD))
