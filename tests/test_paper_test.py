import unittest

from paper_test import Position, evaluate_exit, quote_fields, report


def sample(t, *, bid=99.99, ask=100.01, status='LONG READY', trend='up', scan=True):
    row = dict(symbol='TEST', direction=1, price=100, atr=1, mean=100, trend_15m=trend,
               stop=99, target=101, quote_time=t, status=status, expires=t+10,
               decision_expires=300, reasons=[] if status=='LONG READY' else ['Waiting for 1m momentum'])
    return dict(t=t, cycle=1, rows=[row], quotes={'TEST': [bid,ask,t]},
                scan=scan, cost=.002, limits=dict(spread=.001, against=.2, chase=.35))


class PaperTest(unittest.TestCase):
    def test_both_horizons_and_aligned_group(self):
        data = [sample(t) for t in (100,104,108,112)]
        data.append(sample(116,bid=101.1,ask=101.12,scan=False))
        result = report(data)
        self.assertEqual(result['server_ready_signals'], 1)
        self.assertEqual(result['simulated_entries'], 1)
        for window in ('5m','10m'):
            self.assertEqual(result['results'][f'{window}_baseline']['exits'], {'target': 1})
            self.assertGreater(result['results'][f'{window}_aligned_15m']['avg_net_pct'], 0)

    def test_specific_gap_and_rejected_fill(self):
        blocked = report([sample(t,bid=100.49,ask=100.51) for t in (100,104,108)])
        self.assertEqual(blocked['simulated_entries'],0)
        self.assertEqual(blocked['snapshots']['rejected_entry_attempts'],1)
        data = [sample(t,trend='down') for t in (100,104,108)]
        data.append(sample(121,bid=101.1,ask=101.12,scan=False))
        result = report(data)['results']
        self.assertEqual(result['5m_baseline']['exits'], {'unresolved': 1})
        self.assertIsNone(result['5m_baseline']['win_rate_pct'])
        self.assertEqual(result['5m_aligned_15m']['count'], 0)

    def test_status_failure_and_repeated_quote_reset_or_prevent_entry(self):
        data = [sample(100), sample(104,status='WAIT FOR ENTRY'), sample(108), sample(112)]
        self.assertEqual(report(data)['simulated_entries'],0)
        data = [sample(t) for t in (100,104,108,112)]
        for row in data:
            row['rows'][0]['quote_time'] = 100
        self.assertEqual(report(data)['simulated_entries'],0)

    def test_short_exits_use_ask_and_after_deadline_is_timeout(self):
        p = Position('TEST',100,-1,100,101,99,.002,True)
        result = evaluate_exit(p, [(104,[98.99,99.01,104]),(108,[101.01,101.03,108])],300,0)
        self.assertEqual(result[0],'stop')
        p = Position('TEST',100,1,100,99,101,.002,True)
        quotes = [(t,[100,100.02,t]) for t in range(104,400,4)] + [(401,[102,102.02,401])]
        self.assertEqual(evaluate_exit(p,quotes,300,0)[0], 'timeout')

    def test_stale_and_invalid_quotes_are_ignored(self):
        make = lambda s,t,b,a: dict(symbol=s,timestamp=t,quotes=dict(best_bid=b,best_ask=a))
        now=1800000000
        result=quote_fields([make('A', now*1e6,100,100.01),make('B',now-11,100,100.01),
                             make('C',now,100,99)],{'A','B','C'},now)
        self.assertEqual(set(result),{'A'})


if __name__ == '__main__':
    unittest.main()
