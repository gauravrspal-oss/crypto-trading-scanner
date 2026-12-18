"""Scalp360 V6. Public Delta India data only. No account or order endpoints."""
from __future__ import annotations

import concurrent.futures as futures
import logging
import math
import os
import statistics as st
import threading
import time

import requests
from flask import Flask, jsonify

app = Flask(__name__)
BASE = 'https://api.india.delta.exchange/v2'
MAX_SPREAD = 0.001
FRESH_SECS = 10
REFRESH_SECS = 4
READY_CONFIRMATIONS = 2
ACTIVE_SECS = 20
MAX_MARKETS = 100
SHORTLIST = 4
# Simulated-trade guardrails, measured in units of the last completed 1m ATR.
AGAINST, CHASE, PULLBACK = 0.20, 0.35, 0.50
http = threading.local()
cooldown = 0.0


def get(path, params=None):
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
    value = float(x)
    if not math.isfinite(value):
        raise ValueError('Invalid number')
    return value


def seconds(t):
    t = num(t)
    return t / 1e6 if t > 1e14 else t / 1e3 if t > 1e11 else t


def minute(now):
    return int(now) // 60 * 60


def tickers():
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
    return st.mean(max(x['high'] - x['low'], abs(x['high'] - c[i-1]['close']),
                       abs(x['low'] - c[i-1]['close'])) for i, x in enumerate(c) if i >= len(c) - 14)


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
    cost = price*.002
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
    return dict(card, status=status, stop=None, target=None, entry=None,
                reasons=[reason] if reason else card['reasons'])


def ready(x):
    return x.get('status') in ('LONG READY', 'SHORT READY')


def confirm_ready(x, consecutive):
    if not ready(x):
        return x, 0
    consecutive = min(READY_CONFIRMATIONS, consecutive + 1)
    if consecutive < READY_CONFIRMATIONS:
        return hold(x, 'Confirming with a second fresh market check', 'CHECKING'), consecutive
    return x, consecutive


def expire(card, now):
    if minute(now) != card['candle_close'] or now >= card['expires']:
        return hold(dict(card, bid=None, ask=None), 'Refreshing market data', 'EXPIRED')
    return card


def validate(plan, ticker, forming, checked, now):
    """Require an up-to-date quote and the full traded range since the reference close."""
    x = dict(plan, checked=checked, expires=min(checked + FRESH_SECS, plan['candle_close'] + 60),
             ask=None, bid=None, entry=None, quote_time=None)
    if minute(checked) != x['candle_close'] or checked > now or now >= x['expires']:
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


def assess(symbol, cache=None):
    bars, start = history_for(symbol, cache)
    one, five, forming = frames(bars, start)
    plan = evaluate(one, five)
    plan['symbol'] = symbol
    # Do not promote a partially formed bar on the next refresh.
    bars.pop(minute(start), None)
    return plan, bars, forming, start


def choose(rows):
    def ranked(direction):
        group = [x for x in rows if x['direction'] == direction]
        return sorted(group, key=lambda x: (ready(x) or x['status'] == 'CHECKING',
                                            x['status'] != 'NO TRADE', x['score']),
                      reverse=True)[:SHORTLIST]
    return ranked(1), ranked(-1)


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

    def touch(self):
        with self.lock:
            self.active_until = time.monotonic() + ACTIVE_SECS
            for attr, fn in [('broad', self.discover), ('fast', self.refresh)]:
                thread = getattr(self, attr)
                if thread is None or not thread.is_alive():
                    thread = threading.Thread(target=fn, daemon=True, name=attr)
                    setattr(self, attr, thread)
                    thread.start()

    def active(self):
        with self.lock:
            return time.monotonic() < self.active_until

    def discover(self):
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
        with self.lock:
            n, size, good = self.progress
            snap, error = self.snapshot, self.error
        asof, rows = snap or (now, [])
        bullish, bearish = choose([expire(x, now) for x in rows])
        return dict(version=6, server_time=now, asof=asof, selected=size, analyzed=good,
                    processed=n, failed=n-good, running=n<size or not size, error=error,
                    bullish=bullish, bearish=bearish,
                    limits=dict(against=AGAINST, chase=CHASE, pullback=PULLBACK, spread=MAX_SPREAD))


engine = Scanner()


@app.after_request
def no_cache(response):
    response.headers['Cache-Control'] = 'no-store, max-age=0'
    return response


@app.get('/api/scan')
@app.get('/api/status')
def scan():
    engine.touch()
    return jsonify(engine.result(time.time()))


@app.get('/')
def home():
    return HTML


HTML = r"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#0b1016"><title>Scalp360 | Crypto trading scanner</title>
<script>
(function(){
 let theme;
 try{theme=localStorage.getItem('scalp360-theme')}catch(e){}
 if(theme!=='light'&&theme!=='dark')theme=window.matchMedia('(prefers-color-scheme: light)').matches?'light':'dark';
 document.documentElement.dataset.theme=theme;
})();
</script>
<style>
:root{color-scheme:dark;--bg:#0b1016;--panel:#121b25;--line:#293543;--text:#eef4fa;--muted:#9aafc2;--mint:#66e4bc;--rose:#ff958f;--gold:#f7c779;--subtle:#24313e;--subtle-text:#bed0df;--track:#25313e;--nav-active:#263746;--nav-active-text:#fff;--nav-active-line:#3e5367;--empty:#344455;--levels:#0c141c;--info:#c2d4e4;--note:#c7d4df;--link:#a7d2ff}
:root[data-theme="light"]{color-scheme:light;--bg:#f4f7fb;--panel:#fff;--line:#d8e1ea;--text:#172333;--muted:#617286;--mint:#087c63;--rose:#c94d47;--gold:#a26300;--subtle:#e8eef5;--subtle-text:#405269;--track:#dde6ef;--nav-active:#dfe9f3;--nav-active-text:#172333;--nav-active-line:#bcccdc;--empty:#b7c5d3;--levels:#edf3f8;--info:#405269;--note:#405269;--link:#1769aa}
*{box-sizing:border-box}body{background:var(--bg);color:var(--text);font:15px/1.45 system-ui,sans-serif;margin:0;font-variant-numeric:tabular-nums}
main{max-width:1080px;margin:auto;padding:0 22px 40px}header,.row,nav,.brand,.links{display:flex;align-items:center;justify-content:space-between;gap:10px}
header{border-bottom:1px solid var(--line);height:72px}.header-actions{display:flex;align-items:center;gap:10px}.brand{font-size:21px;font-weight:750;letter-spacing:-.8px}.logo{width:33px;height:33px}.version{font-size:11px;background:var(--subtle);border-radius:6px;padding:3px 6px;letter-spacing:.5px}
small,.muted,footer{color:var(--muted);font-size:13px}.tag{font-size:11px;text-transform:uppercase;font-weight:700;letter-spacing:1.2px;color:var(--mint)}
h1,h2,p{margin:0}h1{font-size:clamp(24px,4vw,36px);letter-spacing:-1.2px;line-height:1.2;margin-bottom:6px}
.hero{margin:30px 0 21px;flex-wrap:wrap;gap:16px}button,a{touch-action:manipulation}button{color:var(--muted);font:inherit;cursor:pointer;background:none;border:1px solid var(--line);padding:9px 15px;border-radius:10px;white-space:nowrap}
button.theme-toggle{width:42px;height:42px;padding:0;display:grid;place-items:center;font-size:18px;line-height:1}
button:focus-visible,a:focus-visible{outline:3px solid #7fbfff;outline-offset:3px}.auto-refresh{display:flex;align-items:center;gap:8px;color:var(--muted);font-size:13px;border:1px solid var(--line);border-radius:10px;padding:10px 14px;white-space:nowrap}
.auto-refresh:before{content:"";width:8px;height:8px;background:var(--mint);border-radius:50%}.auto-refresh.paused:before{background:var(--gold)}
.sub{font-size:13px;color:var(--muted)}
#info{display:flex;align-items:center;gap:8px;color:var(--info);font-size:13px;flex-wrap:wrap}
#light{width:8px;height:8px;background:var(--gold);border-radius:10px}#light.ok{background:var(--mint)}
.track{height:3px;background:var(--track);border-radius:6px;margin:12px 0 18px;overflow:hidden}#bar{background:var(--mint);width:0;height:100%;transition:width .25s}
nav{justify-content:flex-start;gap:7px;flex-wrap:wrap;margin:0 0 8px}nav button{font-size:13px;padding:8px 14px;border-radius:25px}nav button[aria-pressed=true]{background:var(--nav-active);color:var(--nav-active-text);border-color:var(--nav-active-line)}
#empty{padding:44px 16px;text-align:center;color:var(--muted);border:1px dashed var(--empty);border-radius:15px;margin-top:20px}
#grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px;margin-top:18px}
article{border:1px solid var(--line);background:var(--panel);border-radius:16px;padding:18px;min-width:0;--accent:var(--mint)}
article.short{--accent:var(--rose)}.side{font-size:11px;font-weight:700;letter-spacing:1px;color:var(--accent)}
h2{font-size:20px;letter-spacing:-.5px;overflow-wrap:anywhere}.badge{font-size:11px;font-weight:750;letter-spacing:.3px;border-radius:7px;padding:6px 9px;background:#24313e;color:#bed0df;white-space:nowrap}
.badge.ready{color:var(--accent);background:color-mix(in srgb,var(--accent) 12%,transparent)}
.badge.stop{color:var(--gold);background:color-mix(in srgb,var(--gold) 12%,transparent)}.quote{font-size:21px;font-weight:600;letter-spacing:-.5px}
.prices{align-items:baseline;margin-top:9px}.age{font-size:12px;color:var(--muted)}.chart{display:block;width:100%;height:99px;margin:3px 0 6px;overflow:visible}
.metrics,.levels{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:6px}.metric{color:var(--muted);font-size:12px}.metric b{font-size:14px;display:block;color:var(--text);margin-top:2px;font-weight:600;overflow-wrap:anywhere}
.levels{background:var(--levels);border-radius:10px;padding:10px;margin-top:12px}.levels .metric:nth-child(2) b{color:var(--rose)}.levels .metric:nth-child(3) b{color:var(--mint)}
article>.age{margin-top:7px}.note{font-size:13px;color:var(--note);margin-top:12px}.links{border-top:1px solid var(--line);margin-top:14px;padding-top:12px;flex-wrap:wrap}
a{font-size:13px;text-decoration:none;color:var(--link);padding:4px 0}a:hover{text-decoration:underline}.links a:first-child{font-weight:650}footer{border-top:1px solid var(--line);margin-top:26px;padding-top:17px;line-height:1.6}summary{cursor:pointer;color:var(--text);margin:8px 0}
[hidden]{display:none!important}@media(max-width:720px){#grid{grid-template-columns:1fr;gap:12px}main{padding:0 15px 32px}header{height:60px}.hero{margin:22px 0 17px}article{padding:15px}.tag{font-size:10px}.brand{font-size:19px}nav button{padding:8px 12px}}
</style></head>
<body><main><header>
<div class="brand"><svg class="logo" viewBox="0 0 34 34" fill="none" aria-hidden="true"><rect width="34" height="34" rx="10" fill="#66e4bc"/><path d="M6 22l7-9 5 6 9-11M20 8h7v7" stroke="#09251d" stroke-width="2.6" stroke-linejoin="round" stroke-linecap="round"/></svg>Scalp360 <span class="version">V6.1</span></div>
<div class="header-actions"><button id="theme-toggle" class="theme-toggle" type="button" aria-label="Switch to light theme" title="Switch theme"></button><span class="tag">Crypto trading</span></div></header>
<div class="hero row"><div><h1>Market scanner</h1><p class="sub">Delta India · Top 100 perpetuals · 1m / 5m</p></div><span id="auto-refresh" class="auto-refresh" role="status" aria-live="polite">Auto-refresh on</span></div>
<div id="info" role="status"><span id="light"></span><span id="state">Connecting to Delta…</span><span id="feed"></span></div>
<div class="track"><div id="bar"></div></div>
<nav aria-label="Signal filter"><button data-filter="all" aria-pressed="true">All</button><button data-filter="long">Long</button><button data-filter="short">Short</button><button data-filter="ready">Ready</button></nav>
<div id="empty">Loading the latest market data…</div>
<div id="grid"></div>
<footer>Crypto market scanner for simulated trading only. Prices can change between checks. A score measures direction strength, not the chance of a profit. No live orders are placed.
<details><summary>How the crypto scanner works</summary>
<p>The model uses completed candles with 60% price action and 40% candle-based volume pressure. Pressure uses candle volume and direction as a proxy. The chart shows the last 30 one-minute closes. ATR % uses 5-minute candles.</p>
<p>Trade-ready levels expire at the next minute or after 10 seconds without fresh checks. A setup is labeled Ready only after two consecutive fresh quote checks pass. During confirmation, it appears as Checking without entry levels. Watch cards can stay visible while fresh data is checked. The scanner checks the current bid, ask and traded range. A wide spread, a price reversal or a move too far from the reference close can block a setup. Live quotes can update between server checks.</p>
<p>The simulated entry uses the ask for longs and bid for shorts. The original stop and target use the reference close and a 0.20% estimated round-trip cost. Actual execution and costs vary.</p></details></footer>
</main>
<script>
'use strict';
const el=id=>document.getElementById(id);
const themeToggle=el('theme-toggle');
const themeMeta=document.querySelector('meta[name="theme-color"]');
function applyTheme(theme){
 document.documentElement.dataset.theme=theme;
 const light=theme==='light';
 themeToggle.textContent=light?'☾':'☀';
 themeToggle.setAttribute('aria-label',light?'Switch to dark theme':'Switch to light theme');
 themeToggle.setAttribute('title',light?'Switch to dark theme':'Switch to light theme');
 themeMeta.setAttribute('content',light?'#f4f7fb':'#0b1016');
}
applyTheme(document.documentElement.dataset.theme==='light'?'light':'dark');
themeToggle.addEventListener('click',()=>{
 const theme=document.documentElement.dataset.theme==='light'?'dark':'light';
 applyTheme(theme);
 try{localStorage.setItem('scalp360-theme',theme)}catch(e){}
});
const nodes=new Map(), tape=new Map(), retired=new Set();
const WATCH_GRACE=10; // Display only; never extends a usable quote or setup.
const fmt=n=>Number.isFinite(n)?Number(n.toPrecision(9)).toString():'—';
const hms=t=>new Date(t*1000).toLocaleTimeString([],{hour12:false});
let active=false, paused=false, filter='all', generation=0, reply=null, server=0, mark=0, wall=0;
let socket=null, subscriptions='', timer, controller, backoff=0, lastMessage=0, nextSocket=0;
const now=()=>server+Math.max(0,performance.now()-mark,Date.now()-wall)/1000;
const key=x=>x.symbol+'|'+x.candle_close+'|'+x.direction;
const isReady=x=>x.status==='LONG READY'||x.status==='SHORT READY';
const make=(tag,cls,text)=>{const n=document.createElement(tag);n.className=cls;if(text!==undefined)n.textContent=text;return n};
function shut(){
 if(socket){const old=socket;socket=null;old.onclose=null;old.close()}
 subscriptions='';tape.clear();
}
function connect(symbols){
 const list=symbols.slice().sort().join(',');
 if(!list){shut();return}
 if(!active||paused||!window.WebSocket||performance.now()<nextSocket)return;
 if(socket&&subscriptions===list&&performance.now()-lastMessage<15000)return;
 shut();subscriptions=list;lastMessage=performance.now();
 let ws;
 try{ws=new WebSocket('wss://public-socket.india.delta.exchange');socket=ws}
 catch{nextSocket=performance.now()+10000;return}
 ws.onopen=()=>{if(socket!==ws)return;
  ws.send(JSON.stringify({type:'subscribe',payload:{channels:['ob_l1','trades','candlestick_1m'].map(name=>({name,symbols}))}}));
 };
 ws.onmessage=ev=>{
  if(socket!==ws||!reply)return;
  let o;try{o=JSON.parse(ev.data)}catch{return}
  if(!symbols.includes(o.sy))return;
  const stamp=Number(o.ts)/1e6, t=now(), card=nodes.get(o.sy)?.data;
  if(!card||!Number.isFinite(stamp)||stamp>t+1||stamp<card.candle_close||stamp>=card.candle_close+60)return;
  let q=tape.get(o.sy);
  if(!q||q.edge!==card.candle_close)q={edge:card.candle_close,high:-Infinity,low:Infinity};
  if(o.type==='ob_l1'){
   if(stamp<(q.time||0)||stamp<t-6)return;
   const bid=Number(o.bp),ask=Number(o.ap);
   if(!(bid>0&&ask>=bid&&Number.isFinite(ask)))return;
   Object.assign(q,{bid,ask,time:stamp});
  }else if(o.type==='trades'||o.type==='candlestick_1m'){
   const trade=o.type==='trades', tick=trade?Number(o.t)/1e6:stamp;
   if(!trade&&o.cst!=null&&Number(o.cst)/1e6!==card.candle_close)return;
   if(!Number.isFinite(tick)||tick<card.candle_close||tick>=card.candle_close+60)return;
   const hi=Number(trade?o.p:o.h),lo=Number(trade?o.p:o.l),last=Number(trade?o.p:o.c);
   if(!(lo>0&&hi>=lo&&Number.isFinite(hi)&&last>=lo&&last<=hi))return;
   q.high=Math.max(q.high,hi);q.low=Math.min(q.low,lo);
   if(tick>=(q.tradeTime||0)){q.last=last;q.tradeTime=tick}
  }else return;
  lastMessage=performance.now();backoff=0;tape.set(o.sy,q);
  if(isReady(card))guard(card,t);
 };
 ws.onerror=()=>ws.close();
 ws.onclose=()=>{if(ws!==socket)return;socket=null;subscriptions='';tape.clear();
  nextSocket=performance.now()+Math.min(30000,1000*2**Math.min(5,backoff++))};
}
function guard(x,t){
 const result=(status,reason,price=null)=>({status,reason,price,ready:false});
 if(x.status==='INVALIDATED')retired.add(key(x));
 if(retired.has(key(x)))return result('INVALIDATED','Stop or target already reached');
 if(!active||paused||!reply||t>=x.expires||t>=x.candle_close+60||t<x.candle_close)
  return result('EXPIRED','Waiting for a fresh check');
 const q=tape.get(x.symbol), same=q&&q.edge===x.candle_close;
 const use=same&&q.time>=x.quote_time&&q.time>t-6;
 const b=use?q.bid:x.bid,a=use?q.ask:x.ask,d=x.direction,p=d===1?a:b;
 if(!isReady(x))return result(x.status,x.reasons.join(' · '),p);
 if(!(b>0&&a>=b&&x.stop>0&&x.target>0&&x.atr>0))return result('EXPIRED','Quote unavailable');
 const hi=Math.max(x.high,a,same?q.high:-Infinity),lo=Math.min(x.low,b,same?q.low:Infinity);
 if(lo<=Math.min(x.stop,x.target)||hi>=Math.max(x.stop,x.target)){
  retired.add(key(x));return result('INVALIDATED','Stop or target already reached',p);
 }
 const limits=reply.limits, drift=d*(p-x.price)/x.atr;
 if((a-b)/((a+b)/2)>limits.spread)return result('NO TRADE','Spread above 0.10%',p);
 if(drift < -limits.against||(same&&q.tradeTime>=x.checked&&d*(q.last-x.price)<-limits.against*x.atr))
  return result('WAIT FOR ENTRY','Price turned against the setup',p);
 if(drift>limits.chase||Math.abs(p-x.mean)>2.5*x.atr)return result('WAIT FOR ENTRY','Move extended',p);
 if((d===1?hi-b:a-lo)>limits.pullback*x.atr)return result('WAIT FOR ENTRY','Intraminute reversal',p);
 return {ready:true,status:x.status,reason:'',price:p};
}
function presentation(o,t){
 const x=o.data, missing=o.missingSince!=null;
 const v=missing?{status:'EXPIRED',reason:'',price:null,ready:false}:guard(x,t);
 const refreshing=missing||v.status==='EXPIRED'||!(v.price>0);
 const watch=s=>s==='WAIT FOR ENTRY'||s==='NO TRADE';
 if(v.ready||isReady(x))o.watch=null;
 else if(!missing&&watch(v.status))o.watch={direction:x.direction,status:v.status,reason:v.reason};
 const kept=refreshing&&!isReady(x)&&o.watch?.direction===x.direction?o.watch:null;
 const terminal=retired.has(key(x))||x.status==='INVALIDATED'||v.status==='INVALIDATED';
 return {...v,refreshing,
  status:terminal?'INVALIDATED':kept?kept.status:refreshing&&watch(x.status)?x.status:v.status,
  reason:terminal?'Stop or target already reached':kept?kept.reason:refreshing&&watch(x.status)?x.reasons.join(' · '):v.reason,
  price:refreshing?null:v.price,ready:!refreshing&&v.ready};
}
function metric(box,label){
 const n=make('div','metric',label),v=make('b','');n.append(v);box.append(n);return v
}
function create(x){
 const a=make('article',''),head=make('div','row'),title=make('div',''),side=make('div','side');
 const badge=make('span','badge'),quote=make('span','quote'),age=make('span','age'),line=make('div','row prices');
 title.append(side,make('h2','',x.symbol));head.append(title,badge);line.append(quote,age);
 const stats=make('div','metrics'),pressure=make('div','age'),levels=make('div','levels'),note=make('p','note'),links=make('div','links');
 const chart=document.createElementNS('http://www.w3.org/2000/svg','svg');
 chart.setAttribute('class','chart');chart.setAttribute('viewBox','0 0 320 99');chart.setAttribute('preserveAspectRatio','none');
 chart.setAttribute('aria-label','30 one-minute closing prices');
 const path='/app/futures/trade/'+encodeURIComponent(x.underlying)+'/'+encodeURIComponent(x.symbol);
 const url='https://www.delta.exchange'+path,appLink=make('a','','Open in Delta ↗'),web=make('a','','Website ↗');
 appLink.href=/Android/i.test(navigator.userAgent)?'intent://www.delta.exchange'+path+'#Intent;scheme=https;package=com.deltaexchangeindia;S.browser_fallback_url='+encodeURIComponent(url)+';end':url;
 web.href=url;web.target='_blank';web.rel='noopener noreferrer';links.append(appLink,web);
 a.append(head,line,chart,stats,pressure,levels,note,links);
 return {a,side,badge,quote,age,chart,levels,note,pressure,
  score:metric(stats,'Strength'),volume:metric(stats,'Rel. volume'),atr:metric(stats,'5m ATR'),
  entry:metric(levels,'Simulated entry'),stop:metric(levels,'Stop'),target:metric(levels,'Target')};
}
function graph(o,x,valid){
 const id=[x.candle_close,x.direction,x.price,valid,x.stop,x.target].join('|');
 if(id===o.graphId)return;o.graphId=id;
 const vals=x.candles.map(v=>v.close),levels=valid?[[x.stop,'#ff958f'],[x.target,'#66e4bc'],[x.price,'#89bffe']]:[];
 const points=vals.concat(levels.map(s=>s[0])),lo=Math.min(...points),hi=Math.max(...points);
 const y=v=>92-85*(v-lo)/(hi-lo||1);o.chart.replaceChildren();
 function draw(p,c,dash){
  const n=document.createElementNS(o.chart.namespaceURI,'polyline');
  for(const [k,v] of Object.entries({points:p,fill:'none',stroke:c,'stroke-width':dash?1:2,'vector-effect':'non-scaling-stroke','stroke-linejoin':'round'}))n.setAttribute(k,v);
  if(dash)n.setAttribute('stroke-dasharray','4 4');o.chart.append(n)
 }
 for(const [v,c] of levels)draw('0,'+y(v)+' 320,'+y(v),c,true);
 draw(vals.map((v,i)=>(i*320/(vals.length-1))+','+y(v)).join(' '),'var(--accent)',false);
}
function display(){
 if(!reply)return;
 let shown=0,live=0;const t=now();
 let fresh=0;
 for(const [symbol,o] of nodes){
  if(o.missingSince!=null&&t-o.missingSince>=WATCH_GRACE){o.a.remove();nodes.delete(symbol);continue}
  const x=o.data, v=presentation(o,t), dir=x.direction===1?'long':'short';
  if(!v.refreshing&&tape.get(x.symbol)?.time>t-6)live++;
  if(!v.refreshing)fresh++;
  const readyCandidate=v.ready||v.status==='CHECKING';
  o.a.hidden=!(filter==='all'||filter===dir||filter==='ready'&&readyCandidate);
  if(!o.a.hidden)shown++;
  o.badge.className='badge '+(v.ready?'ready':['EXPIRED','INVALIDATED'].includes(v.status)?'stop':'');
  o.badge.textContent=v.status;
  o.quote.textContent=(dir==='long'?'Ask  ':'Bid  ')+fmt(v.price);
  o.age.textContent=v.refreshing?'Refreshing data':Math.max(0,Math.floor(t-x.candle_close))+'s since close';
  o.levels.hidden=!v.ready;
  o.entry.textContent=v.ready?fmt(v.price):'';o.stop.textContent=v.ready?fmt(x.stop):'';o.target.textContent=v.ready?fmt(x.target):'';
  o.note.textContent=v.ready?'Ref. '+fmt(x.price)+' · Expires in '+Math.max(0,Math.ceil(x.expires-t))+'s':v.reason;
  graph(o,x,v.ready);
 }
 el('light').className=fresh?'ok':'';
 el('feed').textContent=live?'· Streaming quotes':'· Server checks';
 el('empty').hidden=shown>0;
 if(!shown)el('empty').textContent=reply.error||(!nodes.size?'Checking prices and candles…':'No matching setups. Monitoring the market…');
}
function render(d){
 reply=d;const rows=[...d.bullish,...d.bearish],symbols=new Set(rows.map(x=>x.symbol)),t=now();
 for(const k of retired)if(Number(k.split('|')[1])+60<=t)retired.delete(k);
 // Reserve only vacant slots for briefly missing cards; never keep their levels.
 const count={1:d.bullish.length,[-1]:d.bearish.length};
 for(const [sym,o] of nodes)if(!symbols.has(sym)){
  o.missingSince??=t;
  const side=o.data.direction;
  if(count[side]>=4||t-o.missingSince>=WATCH_GRACE){o.a.remove();nodes.delete(sym)}
  else count[side]++;
 }
 for(const x of rows){
  let o=nodes.get(x.symbol);if(!o){o=create(x);nodes.set(x.symbol,o)}
  o.data=x;o.missingSince=null;o.a.className=x.direction===1?'long':'short';o.side.textContent=x.direction===1?'LONG WATCH':'SHORT WATCH';
  o.pressure.textContent='Volume pressure '+(x.pressure>0?'+':'')+x.pressure;
  o.score.textContent=x.score+'/100';o.volume.textContent=x.spike+'×';o.atr.textContent=x.volatility+'%';
 }
 let i=0;
 for(const side of [1,-1])for(const o of nodes.values())if(o.data.direction===side){
  const pos=el('grid').children[i++];if(o.a!==pos)el('grid').insertBefore(o.a,pos||null);
 }
 const progress=d.selected?d.processed/d.selected:0;
 el('bar').style.width=(progress*100)+'%';
 el('state').textContent=d.error||(d.selected?(d.running?'Scanning '+d.processed+'/'+d.selected:d.analyzed+'/'+d.selected+' analyzed')+(rows.length?' · Checked '+hms(d.asof):''):'Connecting to Delta…');
 display();connect([...symbols]);
}
function clearView(message){
 reply=null;nodes.clear();el('grid').replaceChildren();el('empty').hidden=false;el('empty').textContent=message;
 el('state').textContent='Checks paused';el('light').className='';el('bar').style.width='0';el('feed').textContent='';shut()
}
async function poll(id,first=false){
 if(!active||paused||id!==generation)return;
 const begin=performance.now(),request=new AbortController();controller=request;
 const abort=setTimeout(()=>request.abort(),6500);
 try{
  const r=await fetch(first?'/api/scan':'/api/status',{cache:'no-store',signal:request.signal});
  if(!r.ok)throw Error('Unavailable');
  const d=await r.json();if(id!==generation)return;
  if(d.version!==6||!Number.isFinite(d.server_time))throw Error('Invalid response');
  const elapsed=performance.now()-begin;
  // Use a conservative upper bound for network delay, independent of device clock offsets.
  const previous=reply?Math.min(now(),d.server_time+elapsed/1000+.2):0;
  mark=performance.now();wall=Date.now();server=Math.max(previous,d.server_time+elapsed/1000);
  render(d)
 }catch(e){if(id===generation){
  if(reply)render({...reply,bullish:[],bearish:[],error:'Connection interrupted. Retrying…'});
  else clearView('Connection interrupted. Retrying…');
 }}
 finally{
  clearTimeout(abort);
  if(id===generation){
   if(active&&!paused)timer=setTimeout(()=>poll(id),1600)
  }
 }
}
function startOrPause(){
 generation++;clearTimeout(timer);controller?.abort();
 paused=document.hidden||!navigator.onLine;
 const hidden=document.hidden,online=navigator.onLine;
 el('auto-refresh').textContent=hidden?'Paused in background':!online?'Waiting for connection':'Auto-refresh on';
 el('auto-refresh').className=paused?'auto-refresh paused':'auto-refresh';
 clearView(!active?'Loading the latest market data…':paused?hidden?'Updates pause while this tab is in the background.':'Checks paused until you are online.':'Checking prices and candles…');
 if(active&&!paused){el('state').textContent='Scanning…';poll(generation,true)}
}
document.querySelectorAll('nav button').forEach(b=>b.onclick=()=>{
 filter=b.dataset.filter;document.querySelectorAll('nav button').forEach(n=>n.setAttribute('aria-pressed',String(n===b)));display()
});
document.addEventListener('visibilitychange',startOrPause);
for(const name of ['online','offline'])window.addEventListener(name,()=>{if(active)startOrPause()});
window.addEventListener('pageshow',()=>{if(active&&paused)startOrPause()});
window.addEventListener('pagehide',()=>{paused=true;el('auto-refresh').textContent='Paused in background';el('auto-refresh').className='auto-refresh paused';generation++;controller?.abort();clearTimeout(timer);clearView('Paused')});
setInterval(display,250);
active=true;startOrPause();
</script></body></html>"""

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=int(os.environ.get('PORT', 5000)))
