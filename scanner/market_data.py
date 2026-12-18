"""Delta public market-data access and reusable candle/time utilities."""
from __future__ import annotations

import math
import statistics as st
import threading
import time

import requests

from .config import BASE

http = threading.local()
cooldown = 0.0

def get(path, params=None):
    """Fetch a public Delta API result and honor the shared rate-limit cooldown."""
    global cooldown
    if time.monotonic() < cooldown:
        raise ValueError("Rate limited")
    if not hasattr(http, 'client'):
        http.client = requests.Session()
    r = http.client.get(BASE + path, params=params, timeout=(5, 8))
    if r.status_code == 429:
        try:
            delay = float(r.headers.get('X-RATE-LIMIT-RESET', 15000)) / 1000
        except ValueError:
            delay = 15
        cooldown = max(cooldown, time.monotonic() + max(delay, 1))
    r.raise_for_status()
    return r.json()['result']

def num(x):
    """Convert input to a finite float, rejecting invalid market values."""
    value = float(x)
    if not math.isfinite(value):
        raise ValueError('Invalid number')
    return value

def seconds(t):
    """Normalize timestamps supplied in seconds, milliseconds, or microseconds."""
    t = num(t)
    return t / 1e6 if t > 1e14 else t / 1e3 if t > 1e11 else t

def minute(now):
    """Return the epoch timestamp at the start of the UTC minute."""
    return int(now) // 60 * 60

def tickers():
    """Return active, liquid perpetual tickers indexed by symbol."""
    rows = get('/tickers', {'contract_types': 'perpetual_futures'})
    out = {}
    for row in rows:
        try:
            if (row.get('contract_type') == 'perpetual_futures'
                    and row.get('product_trading_status', 'operational') == 'operational'
                    and num(row['turnover_usd']) > 0):
                out[row['symbol']] = row
        except (KeyError, TypeError, ValueError):
            continue
    if not out:
        raise ValueError('No active contracts')
    return out

def normalize(row):
    """Validate a Delta candle and convert its numeric fields to consistent types."""
    x = {k: num(row[k]) for k in ('open', 'high', 'low', 'close', 'volume')}
    x['time'] = int(row['time'])
    if (x['time'] % 60 or x['volume'] < 0 or x['low'] <= 0
            or not (x['low'] <= min(x['open'], x['close'])
                    <= max(x['open'], x['close']) <= x['high'])):
        raise ValueError('Bad candle')
    return x

def frames(history, now):
    """Exact UTC boundaries. The developing minute is never used for scoring."""
    edge = minute(now)
    five_edge = edge // 300 * 300
    begin = five_edge - 45 * 300
    if any(t not in history for t in range(begin, edge, 60)):
        raise ValueError('Missing closed minute')
    closed = [history[t] for t in range(begin, edge, 60)]
    five = []
    for i in range(0, 225, 5):
        block = closed[i:i+5]
        # Zero-volume carry-forward prices do not set a traded bar's open or range.
        trades = [x for x in block if x['volume'] > 0] or block
        five.append(dict(time=block[0]['time'], open=trades[0]['open'],
                         high=max(x['high'] for x in trades), low=min(x['low'] for x in trades),
                         close=trades[-1]['close'], volume=sum(x['volume'] for x in trades)))
    return closed[-45:], five, history.get(edge)

def trend_15m(five):
    """Classify six complete UTC-aligned 15-minute bars without another API call."""
    if not five:
        return None
    end = len(five) - ((five[-1]['time'] + 300) % 900) // 300
    bars = five[max(0, end - 18):end]
    if len(bars) != 18 or bars[0]['time'] % 900:
        return None
    if any(right['time'] - left['time'] != 300 for left, right in zip(bars, bars[1:])):
        return None
    if not any(row['volume'] > 0 for row in bars):
        return None
    grouped = []
    for i in range(0, 18, 3):
        block = bars[i:i+3]
        traded = [row for row in block if row['volume'] > 0] or block
        grouped.append((max(row['high'] for row in traded),
                        min(row['low'] for row in traded), traded[-1]['close']))
    prior, recent = grouped[:3], grouped[3:]
    high_shift = max(h for h, _, _ in recent) - max(h for h, _, _ in prior)
    low_shift = min(l for _, l, _ in recent) - min(l for _, l, _ in prior)
    close_shift = recent[-1][2] - prior[-1][2]
    if min(high_shift, low_shift, close_shift) > 0:
        return 'up'
    if max(high_shift, low_shift, close_shift) < 0:
        return 'down'
    return 'sideways'


def range_since(history, forming, decision_start, now):
    """Return the full traded range from a decision candle through the forming bar."""
    edge = minute(now)
    if not forming or forming['time'] != edge:
        raise ValueError('Current minute unavailable')
    closed_times = range(decision_start, edge, 60)
    if any(timestamp not in history for timestamp in closed_times):
        raise ValueError('Missing closed candle since decision')
    candles = [history[timestamp] for timestamp in closed_times]
    candles.append(forming)
    return dict(time=edge, low=min(row['low'] for row in candles),
                high=max(row['high'] for row in candles))

def history_for(symbol, cached=None):
    """Merge only closed cached bars. Always request the current and prior minutes."""
    start = time.time()
    edge = minute(start)
    first = edge - 235 * 60
    data = {k: v for k, v in (cached or {}).items() if first <= k < edge}
    since = first if not data or max(data) < edge - 360 else edge - 30 * 60
    updates = get('/history/candles', dict(symbol=symbol, resolution='1m',
                                          start=since, end=int(start)))
    # The API can omit leading zero-volume minutes. Keep only confirmed history.
    # Demand the most recent closed row again, even when the minute is unchanged.
    data.pop(edge - 60, None)
    for row in updates:
        x = normalize(row)
        if first <= x['time'] <= edge:
            data[x['time']] = x
    if minute(time.time()) != edge:
        raise ValueError('Minute changed during fetch')
    return data, start

def atr(c):
    """Calculate the average true range over the latest 14 candles."""
    return st.mean(max(x['high'] - x['low'], abs(x['high'] - c[i-1]['close']),
                       abs(x['low'] - c[i-1]['close'])) for i, x in enumerate(c) if i >= len(c) - 14)
