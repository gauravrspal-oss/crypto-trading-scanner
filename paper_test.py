"""Capture public scanner/quote snapshots and replay 5m/10m paper exits.

Nothing here is imported by the running web app or places orders.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
import math
import statistics
import time
from urllib.request import urlopen

SCANNER_URL = 'https://scalp360.onrender.com/api/status'
QUOTE_URL = ('https://api.india.delta.exchange/v2/tickers'
             '?contract_types=perpetual_futures')
READY = {'LONG READY', 'SHORT READY'}
HORIZONS = (300, 600)
DELAY = 8
MAX_GAP = 12
ROW_FIELDS = ('symbol', 'direction', 'status', 'quote_time', 'expires', 'decision_expires',
              'price', 'atr', 'mean', 'stop', 'target', 'trend_15m', 'reasons')


def get_json(url):
    with urlopen(url, timeout=8) as response:
        return json.load(response)


def quote_fields(tickers, symbols, now):
    result = {}
    for row in tickers:
        symbol = row.get('symbol')
        if symbol not in symbols:
            continue
        try:
            stamp = float(row['timestamp'])
            stamp /= 1e6 if stamp > 1e14 else 1e3 if stamp > 1e11 else 1
            bid = float(row['quotes']['best_bid'])
            ask = float(row['quotes']['best_ask'])
            if 0 < bid <= ask and math.isfinite(ask) and -1 <= now - stamp <= 10:
                result[symbol] = [bid, ask, stamp]
        except (KeyError, TypeError, ValueError):
            continue
    return result


def capture(path, minutes, interval):
    """Record beyond the signal window so final entries can be scored."""
    started = time.monotonic()
    symbols = set()
    with open(path, 'x', encoding='utf-8') as out, ThreadPoolExecutor(2) as pool:
        while time.monotonic() < started + minutes * 60 + HORIZONS[-1]:
            start = time.monotonic()
            scanner = pool.submit(get_json, SCANNER_URL)
            quotes = pool.submit(get_json, QUOTE_URL)
            try:
                data = scanner.result()
                rows = [{k: row.get(k) for k in ROW_FIELDS}
                        for row in data['bullish'] + data['bearish']]
                symbols.update(row['symbol'] for row in rows)
                ticks = quotes.result()['result']
                now = time.time()
                record = dict(t=now, cycle=data['decision_cycle'], limits=data['limits'],
                              cost=data.get('round_trip_cost', .002),
                              scan=(start - started) < minutes * 60,
                              rows=rows, quotes=quote_fields(ticks, symbols, now))
                print(json.dumps(record, separators=(',', ':')), file=out, flush=True)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                print(json.dumps({'t': time.time(), 'error': type(exc).__name__}),
                      file=out, flush=True)
            time.sleep(max(0, interval - (time.monotonic() - start)))


@dataclass(frozen=True)
class Position:
    symbol: str
    time: float
    direction: int
    entry: float
    stop: float
    target: float
    cost: float
    aligned: bool


def signal_key(record, row):
    return (record['cycle'], row['symbol'], row['direction'])


def try_entry(row, record, slippage):
    """Use a fresh executable-side quote within the existing entry band."""
    t, d = record['t'], row['direction']
    q = record['quotes'].get(row['symbol'])
    if not q or min(row['expires'], row['decision_expires']) <= t:
        return None
    bid, ask, stamp = q
    if not -1 <= t - stamp <= 10:
        return None
    raw = ask if d == 1 else bid
    limits = record['limits']
    price, atr, mean = row['price'], row['atr'], row['mean']
    if (ask - bid) / ((ask + bid) / 2) > limits['spread'] or atr <= 0:
        return None
    fill = raw * (1 + d * slippage)
    drift = d * (fill - price) / atr
    if not -limits['against'] <= drift <= limits['chase'] or abs(fill - mean) > 2.5 * atr:
        return None
    if not min(row['stop'], row['target']) < fill < max(row['stop'], row['target']):
        return None
    return Position(row['symbol'], t, d, fill, row['stop'], row['target'], record['cost'],
                    row.get('trend_15m') == ('up' if d == 1 else 'down'))


def evaluate_exit(position, quotes, horizon, slippage):
    """Return first observed barrier or timed exit; exclude gaps, not just losing gaps."""
    d, until = position.direction, position.time + horizon
    last_seen = position.time
    for now, quote in quotes:
        if now <= position.time or quote[2] <= position.time:
            continue
        if now - last_seen > MAX_GAP:
            break
        last_seen = now
        mark = quote[0] if d == 1 else quote[1]
        reason = ('stop' if d * (mark - position.stop) <= 0 else
                  'target' if d * (mark - position.target) >= 0 else None)
        if now > until:
            reason = 'timeout'  # Do not count a late barrier as hit within the horizon.
        elif not reason and now < until:
            continue
        price = mark * (1 - d * slippage)
        # A resting target is not assumed to get a better-than-target fill.
        if reason == 'target':
            price = position.target * (1 - d * slippage)
        return reason or 'timeout', (d * (price - position.entry) / position.entry
                                     - position.cost) * 100
    return 'unresolved', None


def report(records, slippage_bps=2.0):
    """Compare all server READY signals against a closed-15m aligned subset."""
    slip = slippage_bps / 10000
    positions, observed, considered, started, quotes = [], set(), set(), {}, defaultdict(list)
    reasons, counts = Counter(), Counter()
    for record in sorted(records, key=lambda row: row['t']):
        if 'error' in record:
            counts['capture_errors'] += 1
            started.clear()
            continue
        t = record['t']
        for symbol, q in record['quotes'].items():
            quotes[symbol].append((t, q))
        if not record['scan']:
            continue
        counts['scan_snapshots'] += 1
        rows = [x for x in record['rows'] if x['status'] in READY]
        counts['snapshots_with_server_ready'] += bool(rows)
        reasons.update(reason for x in record['rows'] if x['status'] not in READY for reason in x['reasons'])
        active = {signal_key(record, row) for row in rows}
        started = {k: v for k, v in started.items() if k in active and t-v[1] <= MAX_GAP}
        for row in rows:
            key = signal_key(record, row)
            observed.add(key)
            if key in considered:
                continue
            since, _, first_quote = started.get(key, (t, t, row.get('quote_time')))
            started[key] = (since, t, first_quote)
            if (t - since < DELAY or first_quote is None
                    or row.get('quote_time') is None or row['quote_time'] <= first_quote
                    or min(row['expires'],row['decision_expires'])-t < 5):
                continue
            position = try_entry(row, record, slip)
            if position is not None:
                considered.add(key)
                positions.append(position)
            else:
                counts['rejected_entry_attempts'] += 1
    groups = {}
    for horizon in HORIZONS:
        outcomes = [(p, *evaluate_exit(p, quotes[p.symbol], horizon, slip)) for p in positions]
        for label, subset in [('baseline', outcomes),
                              ('aligned_15m', [x for x in outcomes if x[0].aligned])]:
            returns = [net for _, _, net in subset if net is not None]
            groups[f'{horizon//60}m_{label}'] = dict(
                exits=dict(Counter(reason for _, reason, _ in subset)),
                count=len(subset), completed=len(returns),
                win_rate_pct=round(100*sum(x>0 for x in returns)/len(returns), 2) if returns else None,
                avg_net_pct=round(statistics.mean(returns), 4) if returns else None)
    return dict(snapshots=dict(counts), server_ready_signals=len(observed),
                simulated_entries=len(positions), non_ready_reasons=dict(reasons), results=groups)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    rec = sub.add_parser('capture')
    rec.add_argument('file')
    rec.add_argument('--minutes', type=int, default=30)
    rec.add_argument('--interval', type=float, default=4)
    rep = sub.add_parser('report')
    rep.add_argument('file')
    rep.add_argument('--slippage-bps', type=float, default=2)
    args = parser.parse_args()
    if args.command == 'capture':
        if not 1 <= args.minutes <= 120 or not 4 <= args.interval <= 10:
            parser.error('use 1–120 scan minutes and a 4–10 second interval')
        capture(args.file, args.minutes, args.interval)
    else:
        if not math.isfinite(args.slippage_bps) or args.slippage_bps < 0:
            parser.error('slippage must be finite and nonnegative')
        with open(args.file, encoding='utf-8') as src:
            print(json.dumps(report((json.loads(line) for line in src if line.strip()),
                                    args.slippage_bps), indent=2))


if __name__ == '__main__':
    main()
