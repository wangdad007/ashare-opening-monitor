import unittest
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from ashare_monitor.anomaly import (
    AnomalyState, apply_daily_resets, build_calendar_rank, build_premarket_brief,
    calc_limit_down_price, calc_limit_up_price, check_stock_eligibility, evaluate_intraday_batch,
    highest_safe_price_below, lowest_safe_price_above, precompute_market_anchors, replay_stock_state,
)
from ashare_monitor.common import DataError, at, load_config
from ashare_monitor.engine import run_engines
from ashare_monitor.providers.demo import DEMO_DAY, benchmark_latency, demo_snapshot

CFG = Path(__file__).resolve().parents[1] / 'config.json'


def events(result):
    return {e['rule']: e for key in ('severe_alerts','ordinary_alerts') for item in result[key] for e in item['events']}


def observed_close(code, bars, state=None, volumes=None, float_shares=None):
    """Minimal EOD snapshot from (date, pre, close, index pre, index close) rows."""
    dates = [d for d, *_ in bars]
    benchmark = '000002.SH' if code.endswith('.SH') else '399107.SZ'
    volumes = volumes or {}
    stock_rows = [dict(date=d, pre_close=p, close=c, volume=volumes.get(d), free_float_shares=float_shares)
                  if p is not None else dict(date=d, suspended=True) for d,p,c,_,_ in bars[:-1]]
    day, pre, price, index_pre, index_close = bars[-1]
    indexes = {k:dict(pre_close=1000., price=1000.) for k in ('000002.SH','399107.SZ')}
    indexes[benchmark] = dict(pre_close=index_pre, price=index_close,
                              daily=[dict(date=d,pre_close=ip,close=ic) for d,_,_,ip,ic in bars[:-1] if ip is not None])
    stock = dict(code=code,market='MAIN', daily=stock_rows, free_float_shares=float_shares, quote=dict(pre_close=pre))
    if state is not None:
        stock['anomaly_state'] = state
    market = dict(day=day, trading_dates=dates, stocks=[stock], indexes=indexes)
    quotes = {code:dict(price=price,volume=volumes.get(day))}
    anchors = precompute_market_anchors(market)
    return events(evaluate_intraday_batch(anchors,quotes,indexes,{'push_near_trigger':False,'index_scenarios':[]}))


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
        self.idx['price']=1010.05  # exact +19.995 pp half-up cutoff
        ev = self.result(price=11.)['A1+']
        self.assertTrue(ev['triggered'] and ev['near_boundary'])
        self.assertEqual(ev['trigger_price'],11.)
        self.assertEqual(ev['safe_price'],10.99)
        self.idx['price']=1010.05000001
        above = self.result(price=11.)['A1+']
        self.assertEqual(above['safe_price'],11.)
        self.assertFalse(above['triggered'] or above['limit_up_triggers'])

    def test_official_ex_rights_000539(self):
        # SZSE jy260722.txt: 07-20~07-22 +21.00%; 07-21 ex-dividend.
        bars = [('2026-07-20', 5.31, 5.84, 2547.0334, 2513.0615),
                ('2026-07-21', 5.82, 6.05, 2513.0615, 2603.1524),
                ('2026-07-22', 6.05, 6.46, 2603.1524, 2574.3964)]
        result = observed_close('000539.SZ',bars,{})['A1+']
        self.assertEqual(result['start'],'2026-07-20')
        self.assertAlmostEqual(result['deviation_pct'],21.0010079789,places=9)
        bars[1] = ('2026-07-21', 5.84, 6.05, 2513.0615, 2603.1524)
        self.assertNotAlmostEqual(observed_close('000539.SZ',bars,{})['A1+']['deviation_pct'],21.00,places=2)

    def test_official_rounding_changes_shortest_a1_window(self):
        # SZSE jy260922.txt: 000560 +20.00% from 09-21, not the 3-day suffix.
        bars = [('2026-09-18',2.82,2.90,2585.968,2629.1492),
                ('2026-09-21',2.90,3.19,2629.1492,2656.6296),
                ('2026-09-22',3.19,3.51,2656.6296,2656.3878)]
        result = observed_close('000560.SZ',bars,{})['A1+']
        self.assertEqual(result['start'],'2026-09-21')
        self.assertAlmostEqual(result['deviation_pct'],19.9984593941,places=9)

    def test_official_rounding_recovers_s2_then_replay_resets(self):
        # SZSE jy260902.txt: 000017 +100.00% from 08-20.
        days = ['08-20','08-21','08-24','08-25','08-26','08-27','08-28','08-31','09-01','09-02']
        prices = [5.87,6.46,7.11,7.82,8.60,9.46,10.41,11.45,11.21,11.75,11.75]
        index = [2623.5413,2644.3702,2657.3048,2612.9814,2621.5914,2634.6515,
                 2680.0483,2668.4934,2684.6166,2666.6054,2628.0138]
        bars = [('2026-'+d,prices[i],prices[i+1],index[i],index[i+1]) for i,d in enumerate(days)]
        result = observed_close('000017.SZ',bars,{})['S2+']
        self.assertEqual(result['start'],'2026-08-20')
        self.assertAlmostEqual(result['deviation_pct'],99.9998820664,places=9)
        next_day = '2026-09-03'
        stock = dict(code='000017.SZ',daily=[dict(date=d,pre_close=p,close=c) for d,p,c,_,_ in bars])
        indexes = [dict(date=d,pre_close=ip,close=ic) for d,_,_,ip,ic in bars]
        rank = build_calendar_rank([d for d,*_ in bars]+[next_day])
        self.assertEqual(replay_stock_state(stock,next_day,rank,indexes).sev_reset_day,next_day)

    def test_official_crossing_s2_then_s3_keeps_thirty_day_floor(self):
        # SSE 600664: 07-23 S2+ 100.04%; 08-20 S3+ 200.04%, both start 07-10.
        start = date(2026,7,10)
        candidates = [start+timedelta(days=i) for i in range(42)]
        days = [d.isoformat() for d in candidates if d.weekday()<5]
        prices = [3.06,3.37,3.71,4.08,4.49,4.94,5.33,5.31,5.84,5.98,6.00,5.40,5.64,5.74,
                  5.36,5.56,5.89,5.99,6.45,6.77,6.22,6.84,7.52,8.27,8.81,8.86,8.91,9.01,9.12,9.06,9.08]
        index = [4232.9671,4190.5384,4104.0842,4160.0266,4147.8451,4070.9427,3946.8815,3980.492,
                 4052.0197,4054.9356,4065.0716,3999.4211,4045.5909,3998.3871,4014.1537,3989.0737,
                 4017.9961,3994.3304,4007.6042,4066.5687,4089.586,4131.376,4159.1358,4124.8587,
                 4138.087,4117.3977,4117.6447,4175.9388,4183.9544,4083.2772,4093.0499]
        bars = [(d,prices[i],prices[i+1],{4:4147.84509,28:4183.95439}.get(i,index[i]),index[i+1])
                 for i,d in enumerate(days)]
        state = AnomalyState('600664.SH')
        apply_daily_resets(state,'2026-07-23','2026-07-24',{'S2+':'2026-07-10'})
        result = observed_close('600664.SH',bars,state)['S3+']
        self.assertEqual(result['start'],'2026-07-10')
        self.assertAlmostEqual(result['deviation_pct'],200.0374428100,places=8)

    def test_official_s1_after_s2_resets_s3(self):
        # SSE 603221: prior S2 on 07-30 did not clear the next A1/S1.
        # Under an S1-keeps-S3 counterfactual 08-18 would reach 209.04%; no announcement.
        state = AnomalyState('603221.SH')
        for day, next_day, start in [('2026-07-23','2026-07-24','2026-07-22'),
                                     ('2026-07-27','2026-07-28','2026-07-24'),
                                     ('2026-07-29','2026-07-30','2026-07-28')]:
            apply_daily_resets(state,day,next_day,{'A1+':start})
        apply_daily_resets(state,'2026-07-30','2026-07-31',{'S2+':'2026-07-21'})
        self.assertEqual(len(state.a1_plus_days),3)
        self.assertEqual(state.s3_reset_day,'')
        apply_daily_resets(state,'2026-07-31','2026-08-03',{'A1+':'2026-07-30','S1+':'2026-07-22'})
        self.assertEqual(state.sev_reset_day,'2026-07-31')
        self.assertEqual(state.s3_reset_day,'2026-08-03')
        self.assertEqual(state.a1_plus_days,[])

    def test_official_a2_short_window_false_candidate(self):
        # SSE 603137 (07-08): 25.53645% at 79.60685x on one day, but no A2.
        bars = [
            ('2026-07-01',12.94,14.23,4293.77409,4312.6559),('2026-07-02',14.23,15.65,4312.6559,4224.9548),
            ('2026-07-03',15.65,17.22,4224.9548,4240.3326),('2026-07-06',17.22,18.94,4240.3326,4237.8432),
            ('2026-07-07',18.94,20.83,4237.8432,4184.3218),('2026-07-08',20.83,22.91,4184.3218,4163.9745)]
        vols = dict(zip([d for d,*_ in bars],[512000,363200,605480,724460,728947,46714685]))
        self.assertAlmostEqual(100*vols['2026-07-08']/182933334,25.5364530775,places=9)
        self.assertAlmostEqual(vols['2026-07-08']*5/sum(list(vols.values())[:-1]),79.6068504444,places=9)
        self.assertNotIn('A2',observed_close('603137.SH',bars,{'ord_reset_day':'2026-07-07'},vols,182933334))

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
