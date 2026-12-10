import unittest
from decimal import Decimal
from pathlib import Path

from ashare_monitor.anomaly import (
    AnomalyState, apply_daily_resets, build_calendar_rank, build_premarket_brief,
    calc_limit_down_price, calc_limit_up_price, check_stock_eligibility, evaluate_intraday_batch,
    highest_safe_price_below, lowest_safe_price_above, precompute_market_anchors,
)
from ashare_monitor.common import DataError, at, load_config
from ashare_monitor.engine import run_engines
from ashare_monitor.providers.demo import DEMO_DAY, benchmark_latency, demo_snapshot

CFG = Path(__file__).resolve().parents[1] / 'config.json'


def events(result):
    return {e['rule']: e for key in ('severe_alerts','ordinary_alerts') for item in result[key] for e in item['events']}


class AnomalyRules(unittest.TestCase):
    def setUp(self):
        self.market = demo_snapshot()
        self.stock = self.market['stocks'][9]
        self.market['stocks'] = [self.stock]
        self.market['market_coverage']['expected'] = 1
        self.stock['anomaly_state'] = {}
        self.quote = self.stock['quote']
        self.indexes = self.market['indexes']
        self.idx = self.indexes['399107.SZ']
        self.dates = self.market['trading_dates']

    def result(self, **overrides):
        self.quote.update(overrides)
        anchors = precompute_market_anchors(self.market)
        return events(evaluate_intraday_batch(anchors, {self.stock['code']:self.quote}, self.indexes))

    def history(self, n, close, pre=10.):
        for r in self.stock['daily'][-n:]:
            r.update(close=close,pre_close=pre)

    def test_compound_with_ex_rights_reference_not_yesterday_close(self):
        first, second = self.stock['daily'][-2:]
        first.update(close=11.,pre_close=10.)
        second.update(close=5.5,pre_close=5.)  # 2:1 split; still +10%
        self.idx['price'] = 999.
        r = self.result(price=11.)['A1+']
        self.assertEqual(r['start'], second['date'])  # shortest 2d window is sufficient
        self.assertAlmostEqual(r['deviation_pct'],21.1,places=11)
        self.assertNotAlmostEqual(r['deviation_pct'],20.1)

    def test_shortest_window_even_with_larger_three_day_deviation(self):
        self.history(2,11.)
        r = self.result(price=11.)['A1+']
        self.assertEqual(r['window_length'],2)
        self.assertAlmostEqual(r['deviation_pct'],21.)

    def test_required_live_benchmarks_and_correct_exchange_index(self):
        self.history(1,11.)
        self.indexes['000002.SH']['price']=900.
        self.idx['price']=1020.
        self.assertFalse(self.result(price=11.)['A1+']['triggered'])  # 19%, not 31%
        del self.indexes['399107.SZ']
        with self.assertRaisesRegex(DataError,'399107.SZ'):
            run_engines(self.market,at(DEMO_DAY,'09:35:00'),load_config(CFG))

    def test_market_span_cap_and_explicit_suspension(self):
        self.history(3,11.)
        self.stock['daily'][-2]['suspended']=True
        self.stock['daily'][-1]['suspended']=True
        anchors = precompute_market_anchors(self.market)
        a = anchors.stocks[self.stock['code']]
        self.assertEqual(len(a.a1_anchors),1)
        self.assertIn(self.stock['daily'][-3]['date'],[w.start_day for w in a.s2_anchors])
        self.assertNotIn('A1+',self.result(price=11.))

    def test_unverified_missing_bar_is_not_a_suspension(self):
        self.history(2,11.)
        self.stock['daily'].pop()
        a = precompute_market_anchors(self.market).stocks[self.stock['code']]
        self.assertFalse(a.history_complete)
        self.assertEqual(len(a.a1_anchors),1)
        self.assertNotIn('A1+',self.result(price=11.))

    def test_independent_resets(self):
        d0,d1,d2,d3,d4,d5,d6 = self.dates[-7:]
        state = AnomalyState('600000.SH')
        apply_daily_resets(state,d0,d1,{'A1+':d0})
        apply_daily_resets(state,d0,d1,{'A1+':d0})
        apply_daily_resets(state,d1,d2,{'S2+':d0})
        self.assertEqual((state.ord_reset_day,state.sev_reset_day,state.s1_reset_day),(d1,d2,''))
        self.assertEqual(state.a1_plus_days,[(d0,d0)])
        apply_daily_resets(state,d2,d3,{'A2':d1})
        self.assertEqual((state.ord_reset_day,state.sev_reset_day,state.s1_reset_day),(d3,d2,''))
        self.assertEqual(state.a1_plus_days,[(d0,d0)])
        apply_daily_resets(state,d3,d4,{'S1+':d0})
        self.assertEqual((state.ord_reset_day,state.sev_reset_day,state.s1_reset_day),(d3,d2,d4))
        self.assertFalse(state.a1_plus_days or state.a1_minus_days)
        apply_daily_resets(state,d4,d5,{'A3':None,'S4':None})
        self.assertEqual((state.ord_reset_day,state.sev_reset_day,state.s1_reset_day),(d5,d5,d4))
        apply_daily_resets(state,d5,d6,{'A1-':d5,'S1-':d5,'S3-':d5})
        self.assertEqual((state.ord_reset_day,state.sev_reset_day,state.s1_reset_day),(d6,d6,d6))
        self.assertFalse(state.a1_minus_days)

    def test_all_numeric_severe_and_negative_a1(self):
        for rule, length, prior, price in (('S2+',9,10.8,10.5),('S2-',9,9.25,9.9),
                ('S3+',29,10.4,10.4),('S3-',29,9.6,9.6),('A1-',2,9.,9.5)):
            with self.subTest(rule=rule):
                self.history(35,10.)
                self.history(length,prior)
                self.assertTrue(self.result(price=price)[rule]['triggered'])

    def test_s1_both_directions_only_on_today_a1_with_live_prior_events(self):
        prior = [(self.dates[-8],self.dates[-9]),(self.dates[-6],self.dates[-7]),(self.dates[-4],self.dates[-5])]
        for side, state_key, prior_close, price in (('+','a1_plus_days',11.,11.),('-','a1_minus_days',9.,9.5)):
            with self.subTest(side=side):
                self.stock['anomaly_state']={state_key:prior,'ord_reset_day':self.dates[-3]}
                self.history(2,prior_close)
                severe = self.result(price=price)['S1'+side]
                self.assertTrue(severe['triggered'])
                self.assertEqual(severe['s1_count'],4)
                self.assertEqual(severe['start'],prior[0][1])
                self.stock['anomaly_state']['s1_reset_day']=self.dates[-6]
                self.assertNotIn('S1'+side,self.result(price=price))

    def test_a2_uses_unrestricted_float_for_both_conditions(self):
        for r in self.stock['daily']:
            r.update(volume=200_000,free_float_shares=100_000_000,turnover_pct=99.)
        for r in self.stock['daily'][-2:]:
            r['volume']=7_000_000
        self.stock.update(free_float_shares=100_000_000, float_shares=1_000_000_000)
        ev = self.result(volume=7_000_000,turnover_pct=.001)['A2']
        self.assertEqual(ev['window_length'],3)
        self.assertAlmostEqual(ev['turnover_sum_pct'],21.)
        self.assertAlmostEqual(ev['turnover_ratio'],35.)
        self.assertIsNone(ev['trigger_price'])
        self.assertNotIn('A2',self.result(volume=4_000_000))  # 30x, but <20% total
        for r in self.stock['daily'][:-2]:
            r['volume']=300_000
        self.assertNotIn('A2',self.result(volume=7_000_000))  # 21%, but <30x prior

    def test_s1_warning_binds_a1_and_scenario_prices(self):
        s = demo_snapshot()
        a = precompute_market_anchors(s)
        code = s['stocks'][2]['code']
        current = evaluate_intraday_batch(a,{code:s['stocks'][2]['quote']},s['indexes'])
        rules = events(current)
        self.assertEqual(rules['S1+']['alert_status'],'涨停将触发')
        self.assertEqual(rules['S1+']['safe_price'],rules['A1+']['safe_price'])
        self.assertEqual(rules['S1+']['s1_count'],3)
        self.assertEqual([x['index_change_pct'] for x in rules['S1+']['scenarios']],[-1.,0.,1.])
        self.assertEqual([x['safe_price'] for x in rules['S1+']['scenarios']],[10.81,10.9,11.])
        brief = build_premarket_brief(a)
        self.assertIn(code,{x['code'] for x in brief['engines']['A'] if x['rule']=='S1+'})

    def test_exact_tick_limits_and_signed_boundary(self):
        self.assertEqual(calc_limit_up_price('10.05'),Decimal('11.06'))
        self.assertEqual(calc_limit_down_price('10.05'),Decimal('9.05'))
        for fn,value,expected in ((highest_safe_price_below,'12.3400','12.33'),
            (highest_safe_price_below,'12.341','12.34'),(lowest_safe_price_above,'8.5000','8.51'),
            (lowest_safe_price_above,'8.499','8.50')):
            self.assertEqual(fn(Decimal(value)),Decimal(expected))
        self.history(1,11.)
        self.idx['price']=1010.
        ev = self.result(price=11.)['A1+']
        self.assertTrue(ev['triggered'] and ev['near_boundary'])
        self.assertEqual(ev['trigger_price'],11.)
        self.assertEqual(ev['safe_price'],10.99)
        self.idx['price']=1010.00000001
        above = self.result(price=11.)['A1+']
        self.assertEqual(above['safe_price'],11.)
        self.assertFalse(above['triggered'] or above['limit_up_triggers'])

    def test_first_five_market_days_but_not_sixth_or_60_days(self):
        rank = build_calendar_rank(self.dates)
        stock = self.stock
        for n in range(1,7):
            stock['listing_date'] = self.dates[-n]
            reason = check_stock_eligibility(stock,DEMO_DAY,rank,True)
            self.assertEqual(bool(reason),n<=5)
        self.assertIsNone(check_stock_eligibility(stock,DEMO_DAY,rank,True))
        for flags in (dict(market='STAR'),dict(market='CHINEXT'),dict(market='BSE'),dict(st=True),
            dict(name='*ST测试'),dict(suspended=True),dict(delisted=True),dict(special_rules=True),
            dict(no_limit=True),dict(relisting_first_day=True),dict(quote=dict(self.quote,upper_limit=10.5))):
            self.assertIsNotNone(check_stock_eligibility(dict(stock,**flags),DEMO_DAY,rank,True),flags)

    def test_batch_performance(self):
        timings = benchmark_latency(repeats=3)
        self.assertEqual(timings['stocks'],3051)
        self.assertLess(timings['median_intraday_ms'],50.)
        self.assertLess(timings['precompute_ms']+timings['median_intraday_ms'],200.)
