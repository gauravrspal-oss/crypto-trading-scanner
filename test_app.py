"""Run offline with python -m unittest -v test_app."""
import unittest
from unittest.mock import patch
import app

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
    one, five, forming = app.frames(rows, EDGE+1)
    x = app.evaluate(one, five)
    x.update(symbol='TESTUSD', underlying='TEST')
    return x, forming, rows


def ticker(price=100, stamp=EDGE+1, spread=.02):
    return dict(symbol='TESTUSD', close=price, timestamp=int(stamp*1e6),
                quotes=dict(best_bid=price-spread/2, best_ask=price+spread/2))


class TimingTest(unittest.TestCase):
    def test_theme_toggle_is_rendered_and_persisted(self):
        response = app.app.test_client().get('/')
        html = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('id="theme-toggle"', html)
        self.assertIn(':root[data-theme="light"]', html)
        self.assertIn("localStorage.setItem('scalp360-theme',theme)", html)
        self.assertIn("window.matchMedia('(prefers-color-scheme: light)')", html)

    def test_crypto_trading_copy_keeps_simulation_context(self):
        html = app.app.test_client().get('/').get_data(as_text=True)
        self.assertIn('<title>Scalp360 | Crypto trading scanner</title>', html)
        self.assertIn('>Crypto trading</span>', html)
        self.assertIn('simulated trading only', html)
        self.assertIn('No live orders are placed.', html)
        self.assertIn('Ready only after two consecutive fresh quote checks pass', html)
        self.assertIn("metric(levels,'Simulated entry')", html)

    def test_scanner_auto_starts_with_live_status(self):
        html = app.app.test_client().get('/').get_data(as_text=True)
        self.assertIn('id="auto-refresh" class="auto-refresh"', html)
        self.assertIn('>Auto-refresh on</span>', html)
        self.assertIn('active=true;startOrPause();', html)
        self.assertIn('Paused in background', html)
        self.assertIn("v.status==='CHECKING'", html)
        self.assertNotIn('Start scan', html)
        self.assertNotIn('Refresh now', html)

    def test_ready_requires_two_consecutive_fresh_checks(self):
        plan, forming, _ = sample()
        ready = app.validate(plan, ticker(), forming, EDGE+1, EDGE+2)
        self.assertTrue(app.ready(ready))
        checking, count = app.confirm_ready(ready, 0)
        self.assertEqual(checking['status'], 'CHECKING')
        self.assertIn('Confirming with a second fresh market check', checking['reasons'])
        self.assertIsNone(checking['entry'])
        self.assertIsNone(checking['stop'])
        self.assertIsNone(checking['target'])
        confirmed, count = app.confirm_ready(ready, count)
        self.assertTrue(app.ready(confirmed))
        self.assertEqual(count, app.READY_CONFIRMATIONS)
        waiting, count = app.confirm_ready(app.hold(ready, 'Quote became stale'), count)
        self.assertFalse(app.ready(waiting))
        self.assertEqual(count, 0)

    def check(self, d=1, tick=None, change=None, start=EDGE+1, end=EDGE+2):
        plan, forming, _ = sample(d)
        forming.update(change or {})
        return app.validate(plan, ticker() if tick is None else tick, forming, start, end)

    def blocked(self, row):
        self.assertFalse(app.ready(row))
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
        self.blocked(app.validate(sample()[0],ticker(),None,EDGE+1,EDGE+2))

    def test_cross_minute_and_long_running_requests(self):
        self.blocked(self.check(tick=ticker(stamp=EDGE+59),start=EDGE+59,end=EDGE+60))
        self.blocked(self.check(start=EDGE+1, end=EDGE+12))
        x = self.check(tick=ticker(stamp=EDGE+58),start=EDGE+58,end=EDGE+59)
        self.assertEqual(x['expires'], EDGE+60)
        self.blocked(app.expire(x, EDGE+60))

    def test_status_endpoint_scrubs_expired_levels(self):
        x = self.check()
        s = app.Scanner()
        s.snapshot = (EDGE+2,[x])
        with patch.object(app,'engine',s), patch.object(s,'touch'), patch.object(app.time,'time',return_value=EDGE+11):
            response = app.app.test_client().get('/api/status')
            self.assertIn('no-store', response.headers['Cache-Control'])
            self.blocked(response.get_json()['bullish'][0])
        self.assertTrue(app.ready(x))

    def test_closed_frames_skip_nontrading_prices_and_forming_bar(self):
        _, _, rows = sample()
        rows[EDGE-300].update(volume=0, high=105, low=90)
        rows[EDGE].update(high=900)
        one, five, _ = app.frames(rows, EDGE+5)
        self.assertEqual(one[-1]['time'],EDGE-60)
        self.assertEqual(five[-1]['time'],EDGE-300)
        self.assertEqual(five[-1]['volume'],160)
        self.assertLess(five[-1]['high'],101)
        self.assertGreater(five[-1]['low'],99)

    def test_missing_closed_minute_cannot_be_filled_by_partial_bar(self):
        _, _, rows = sample()
        with patch.object(app, 'get', return_value=list(rows.values())), patch.object(app.time,'time',return_value=EDGE+3):
            _, cache, _, _ = app.assess('TESTUSD')
        self.assertNotIn(EDGE,cache)
        with patch.object(app, 'get', return_value=[]), patch.object(app.time,'time',return_value=EDGE+62):
            with self.assertRaises(ValueError):
                app.assess('TESTUSD',cache)
        rows.pop(EDGE-120)
        with self.assertRaises(ValueError):
            app.frames(rows,EDGE+4)

    def test_no_ready_on_latest_reversal(self):
        _, _, rows = sample()
        rows[EDGE].update(close=99.65,low=99.61,volume=55)
        one,five,current=app.frames(rows,EDGE+62)
        plan=app.evaluate(one,five)
        self.assertIn('Waiting for 1m momentum',plan['reasons'])
        self.assertIsNone(plan['stop'])
        self.assertIsNone(current)

    def test_second_and_millisecond_timestamps(self):
        for ts in [EDGE+1,(EDGE+1)*1000,(EDGE+1)*1000000]:
            self.assertTrue(app.ready(self.check(tick=dict(ticker(),timestamp=ts))))


if __name__ == '__main__':
    unittest.main()
