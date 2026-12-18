"""Offline tests for the Flask app and scanner package."""
import unittest
from unittest.mock import patch
import app
from scanner import market_data, signals
from scanner.config import READY_CONFIRMATIONS
from scanner.service import Scanner, assess

EDGE = 1800000000


def sample(direction=1):
    rows = {}
    for i in range(225):
        p = round(100 + direction * .1 * (i - 224), 4)
        o = round(p - .1 * direction, 4)
        t = EDGE - (225 - i)*60
        rows[t] = dict(time=t, open=o, high=max(o, p)+.08, low=min(o, p)-.08,
                       close=p, volume=40)
    rows[EDGE] = dict(time=EDGE, open=100, high=100.01, low=99.99, close=100, volume=1)
    one, five, forming = market_data.frames(rows, EDGE+1)
    x = signals.evaluate(one, five)
    x.update(symbol='TESTUSD', underlying='TEST')
    return x, forming, rows


def ticker(price=100, stamp=EDGE+1, spread=.02):
    return dict(symbol='TESTUSD', close=price, timestamp=int(stamp*1e6),
                quotes=dict(best_bid=price-spread/2, best_ask=price+spread/2))


class TimingTest(unittest.TestCase):
    def asset_text(self, client, path):
        response = client.get(path)
        self.assertEqual(response.status_code, 200)
        content = response.get_data(as_text=True)
        response.close()
        return content

    def test_theme_toggle_is_rendered_and_persisted(self):
        client = app.app.test_client()
        response = client.get('/')
        html = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('id="theme-toggle"', html)
        self.assertIn(':root[data-theme="light"]', self.asset_text(client, '/static/css/scanner.css'))
        self.assertIn("localStorage.setItem('scalp360-theme',theme)", self.asset_text(client, '/static/js/scanner.js'))
        self.assertIn("window.matchMedia('(prefers-color-scheme: light)')", html)

    def test_crypto_trading_copy_keeps_simulation_context(self):
        html = app.app.test_client().get('/').get_data(as_text=True)
        self.assertIn('<title>Scalp360 | Crypto trading scanner</title>', html)
        self.assertIn('>Crypto trading</span>', html)
        self.assertIn('simulated trading only', html)
        self.assertIn('No live orders are placed.', html)
        self.assertIn('Ready only after two consecutive fresh quote checks pass', html)
        self.assertIn("metric(levels,'Simulated entry')", self.asset_text(app.app.test_client(), '/static/js/scanner.js'))

    def test_scanner_auto_starts_with_live_status(self):
        client = app.app.test_client()
        html = client.get('/').get_data(as_text=True)
        script = self.asset_text(client, '/static/js/scanner.js')
        self.assertIn('id="auto-refresh" class="auto-refresh"', html)
        self.assertIn('>Auto-refresh on</span>', html)
        self.assertIn('active=true;startOrPause();', script)
        self.assertIn('Paused in background', script)
        self.assertIn("v.status==='CHECKING'", script)
        self.assertIn('STATUS_POLL_MS=4000', script)
        self.assertNotIn('Start scan', html)
        self.assertNotIn('Refresh now', html)

    def test_static_assets_are_served(self):
        client = app.app.test_client()
        for path in ('/static/css/scanner.css', '/static/js/scanner.js'):
            with self.subTest(path=path):
                response = client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertIn('no-store', response.headers['Cache-Control'])
                response.get_data()
                response.close()

    def test_scan_route_aliases_return_uncached_json(self):
        class FakeScanner:
            def touch(self):
                pass

            def result(self, now):
                return {'running': True}

        client = app.create_app(FakeScanner()).test_client()
        for path in ('/api/scan', '/api/status'):
            with self.subTest(path=path):
                response = client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.get_json(), {'running': True})
                self.assertIn('no-store', response.headers['Cache-Control'])

    def test_scanner_keeps_ranked_candidates_stable_for_the_candle(self):
        scanner = Scanner()

        def card(symbol, score, candle_close=EDGE):
            return dict(
                symbol=symbol,
                direction=1,
                score=score,
                status='WAIT FOR ENTRY',
                candle_close=candle_close,
                expires=candle_close + 30,
                reasons=[],
                entry=None,
                stop=None,
                target=None,
            )

        scanner.snapshot = (EDGE + 1, [
            card('A', 90), card('B', 80), card('C', 70), card('D', 60), card('E', 50),
        ])
        first = scanner.result(EDGE + 2)
        self.assertEqual([x['symbol'] for x in first['bullish']], ['A', 'B', 'C', 'D'])

        scanner.snapshot = (EDGE + 4, [
            card('NEW', 100), card('A', 91), card('B', 81), card('C', 71), card('E', 61),
        ])
        same_candle = scanner.result(EDGE + 5)
        self.assertEqual([x['symbol'] for x in same_candle['bullish']], ['A', 'B', 'C', 'D'])

        next_candle = EDGE + 60
        scanner.snapshot = (next_candle + 1, [card('NEXT', 99, next_candle)])
        next_result = scanner.result(next_candle + 2)
        self.assertEqual([x['symbol'] for x in next_result['bullish']], ['NEXT'])

    def test_scanner_removes_cached_levels_when_market_check_is_missing(self):
        scanner = Scanner()
        scanner.snapshot = (EDGE + 1, [{
            'symbol': 'READYUSD',
            'direction': 1,
            'score': 90,
            'status': 'LONG READY',
            'candle_close': EDGE,
            'expires': EDGE + 20,
            'reasons': [],
            'entry': 100.01,
            'stop': 99.0,
            'target': 102.0,
        }])

        first = scanner.result(EDGE + 2)['bullish'][0]
        self.assertEqual(first['status'], 'LONG READY')

        scanner.snapshot = None
        missing = scanner.result(EDGE + 3)['bullish'][0]
        self.assertEqual(missing['status'], 'EXPIRED')
        self.assertIsNone(missing['entry'])
        self.assertIsNone(missing['stop'])
        self.assertIsNone(missing['target'])

    def test_ready_requires_two_consecutive_fresh_checks(self):
        plan, forming, _ = sample()
        ready = signals.validate(plan, ticker(), forming, EDGE+1, EDGE+2)
        self.assertTrue(signals.ready(ready))
        checking, count = signals.confirm_ready(ready, 0)
        self.assertEqual(checking['status'], 'CHECKING')
        self.assertIn('Confirming with a second fresh market check', checking['reasons'])
        self.assertIsNone(checking['entry'])
        self.assertIsNone(checking['stop'])
        self.assertIsNone(checking['target'])
        confirmed, count = signals.confirm_ready(ready, count)
        self.assertTrue(signals.ready(confirmed))
        self.assertEqual(count, READY_CONFIRMATIONS)
        waiting, count = signals.confirm_ready(signals.hold(ready, 'Quote became stale'), count)
        self.assertFalse(signals.ready(waiting))
        self.assertEqual(count, 0)

    def check(self, d=1, tick=None, change=None, start=EDGE+1, end=EDGE+2):
        plan, forming, _ = sample(d)
        forming.update(change or {})
        return signals.validate(plan, ticker() if tick is None else tick, forming, start, end)

    def blocked(self, row):
        self.assertFalse(signals.ready(row))
        self.assertIsNone(row['entry'])
        self.assertIsNone(row['stop'])
        self.assertIsNone(row['target'])

    def test_valid_long_and_short_use_executable_side(self):
        for d, side in [(1, 'LONG READY'), (-1, 'SHORT READY')]:
            x = self.check(d)
            self.assertEqual(x['status'], side)
            self.assertEqual(x['entry'], 100 + d*.01)
            self.assertGreater(d*(x['target']-x['entry']), 0)
            self.assertGreater(d*(x['entry']-x['stop']), 0)

    def test_stop_and_target_breached_in_both_directions(self):
        for d in [1, -1]:
            for p in [100-d, 100+2*d]:
                x = self.check(d, ticker(p))
                self.blocked(x)
                self.assertEqual(x['status'], 'INVALIDATED')

    def test_touch_then_return_does_not_restore_ready(self):
        for d in [1, -1]:
            plan, _, _ = sample(d)
            for p in [plan['stop'], plan['target']]:
                x = self.check(d, change={'low' if p<100 else 'high': p})
                self.blocked(x)
                self.assertEqual(x['status'], 'INVALIDATED')

    def test_rejects_chase_reversal_and_spread(self):
        for d in [1, -1]:
            for t in [ticker(100+d*.18), ticker(100-d*.08), ticker(spread=.12)]:
                self.blocked(self.check(d, t))
            self.blocked(self.check(d, change={'high':100.2} if d==1 else {'low':99.8}))

    def test_bad_quote_missing_current_or_wrong_symbol(self):
        for t in [{}, ticker(stamp=EDGE-1), ticker(stamp=EDGE+90),
                  ticker(float('nan')), ticker(spread=-1), dict(ticker(),symbol='WRONG')]:
            self.blocked(self.check(tick=t))
        self.blocked(self.check(change={'time':EDGE-60}))
        self.blocked(signals.validate(sample()[0],ticker(),None,EDGE+1,EDGE+2))

    def test_cross_minute_and_long_running_requests(self):
        self.blocked(self.check(tick=ticker(stamp=EDGE+59),start=EDGE+59,end=EDGE+60))
        self.blocked(self.check(start=EDGE+1, end=EDGE+12))
        x = self.check(tick=ticker(stamp=EDGE+58),start=EDGE+58,end=EDGE+59)
        self.assertEqual(x['expires'], EDGE+60)
        self.blocked(signals.expire(x, EDGE+60))

    def test_status_endpoint_scrubs_expired_levels(self):
        x = self.check()
        s = Scanner()
        s.snapshot = (EDGE+2,[x])
        with patch.object(s,'touch'), patch.object(app.time,'time',return_value=EDGE+11):
            response = app.create_app(s).test_client().get('/api/status')
            self.assertIn('no-store', response.headers['Cache-Control'])
            self.blocked(response.get_json()['bullish'][0])
        self.assertTrue(signals.ready(x))

    def test_closed_frames_skip_nontrading_prices_and_forming_bar(self):
        _, _, rows = sample()
        rows[EDGE-300].update(volume=0, high=105, low=90)
        rows[EDGE].update(high=900)
        one, five, _ = market_data.frames(rows, EDGE+5)
        self.assertEqual(one[-1]['time'],EDGE-60)
        self.assertEqual(five[-1]['time'],EDGE-300)
        self.assertEqual(five[-1]['volume'],160)
        self.assertLess(five[-1]['high'],101)
        self.assertGreater(five[-1]['low'],99)

    def test_missing_closed_minute_cannot_be_filled_by_partial_bar(self):
        _, _, rows = sample()
        with patch.object(market_data, 'get', return_value=list(rows.values())), patch.object(app.time,'time',return_value=EDGE+3):
            _, cache, _, _ = assess('TESTUSD')
        self.assertNotIn(EDGE,cache)
        with patch.object(market_data, 'get', return_value=[]), patch.object(app.time,'time',return_value=EDGE+62):
            with self.assertRaises(ValueError):
                assess('TESTUSD',cache)
        rows.pop(EDGE-120)
        with self.assertRaises(ValueError):
            market_data.frames(rows,EDGE+4)

    def test_no_ready_on_latest_reversal(self):
        _, _, rows = sample()
        rows[EDGE].update(close=99.65,low=99.61,volume=55)
        one,five,current=market_data.frames(rows,EDGE+62)
        plan=signals.evaluate(one,five)
        self.assertIn('Waiting for 1m momentum',plan['reasons'])
        self.assertIsNone(plan['stop'])
        self.assertIsNone(current)

    def test_second_and_millisecond_timestamps(self):
        for ts in [EDGE+1,(EDGE+1)*1000,(EDGE+1)*1000000]:
            self.assertTrue(signals.ready(self.check(tick=dict(ticker(),timestamp=ts))))


if __name__ == '__main__':
    unittest.main()
