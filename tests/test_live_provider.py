import copy
import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch
from concurrent.futures import Future
from ashare_monitor.common import DataError, at, iso, load_config
from ashare_monitor.engine import features, run_engines, complete_bars
from ashare_monitor.providers.public_sources import (numeric,code_for,parse_tencent,
    normalize_em_minutes,normalize_szse_rows,exchange_calendar,kpl_quotes,PublicClient)
from ashare_monitor.providers.kaipanla import KaipanlaProvider
from ashare_monitor.providers.demo import demo_snapshot,DEMO_DAY,PREVIOUS
from ashare_monitor.storage import Store

ROOT=Path(__file__).resolve().parent.parent


class SourceNormalization(unittest.TestCase):
    def tencent(self,code='600000',time='20261130093459'):
        f=['']*70
        for index,value in {1:'测试银行',2:code,3:'10.23',4:'10.55',5:'10.48',6:'1356664',
            30:time,33:'10.55',34:'10.10',35:'10.23/1356664/1392568653',37:'139257',38:'.41',
            44:'3407.19',45:'3407.19',47:'11.61',48:'9.50'}.items():f[index]=value
        return 'v_sh'+code+'="'+'~'.join(f)+'";'
    def test_quote_units_limits_and_supplier_timestamp(self):
        received=at('2026-11-30','09:35:00')
        q=parse_tencent(self.tencent(),{'600000.SH'},received)['600000.SH']
        self.assertEqual(q['volume'],135666400)
        self.assertEqual(q['amount'],1392568653)
        self.assertEqual(q['upper_limit'],11.61)
        self.assertEqual(q['timestamp'],iso(at('2026-11-30','09:34:59')))
        self.assertNotEqual(q['timestamp'],q['available_at'])
    def test_undated_quote_is_not_retrieval_dated(self):
        self.assertFalse(parse_tencent(self.tencent(time=''),{'600000.SH'}))
    def test_wrong_market_prefix_quote_rejected(self):
        self.assertFalse(parse_tencent(self.tencent().replace('v_sh','v_sz'),{'600000.SH'}))
    def test_wrong_symbol_not_in_requested_set(self):
        self.assertFalse(parse_tencent(self.tencent(),{'000001.SZ'}))
    def test_partial_supplier_payload_not_counted(self):
        self.assertFalse(parse_tencent('v_sh600000="1~测试~600000";',{'600000.SH'}))
    def test_a_share_prefixes_only(self):
        for raw in ('810013','900901','200001','510300','00000x'):
            with self.assertRaises(DataError):code_for(raw)
        self.assertEqual(code_for('920002'),'920002.BJ')
        self.assertEqual(code_for('688981'),'688981.SH')
    def test_nan_infinity_missing(self):
        self.assertIsNone(numeric('nan'));self.assertIsNone(numeric('inf'));self.assertIsNone(numeric('-'))
    def test_auction_removed_end_label_and_volume_units(self):
        rows=['2026-11-30 09:30,0,10,10,10,5,5000,10',
              '2026-11-30 09:31,0,10.1,10.2,10,20,20200,10.1']
        bars=normalize_em_minutes(rows,at('2026-11-30','09:31:01'))
        self.assertEqual(len(bars),1)
        self.assertEqual(bars[0]['start'],iso(at('2026-11-30','09:30:00')))
        self.assertEqual(bars[0]['volume'],2000)
        self.assertIsNone(bars[0]['open'])
        self.assertEqual(bars[0]['amount'],20200)
    def test_unfinished_minute_not_exposed(self):
        self.assertFalse(normalize_em_minutes(['2026-11-30 09:34,0,10,10,10,1,100,10'],at('2026-11-30','09:33:59')))
    def test_szse_html_name_and_listing_date(self):
        row={'agdm':'000001','agjc':"<a><u>银行&amp;测试</u></a>",'agssrq':'1991-04-03','sshymc':'金融'}
        item=normalize_szse_rows([row])[0]
        self.assertEqual(item['name'],'银行&测试')
        self.assertEqual(item['listing_verification'],'exchange_current_list')
    def test_calendar_cny_weekday_closed(self):
        self.assertFalse(exchange_calendar('2026-02-23')['is_open'])
        self.assertEqual(exchange_calendar('2026-02-24')['previous'],'2026-02-13')
    def test_calendar_makeup_weekend_remains_closed(self):
        self.assertFalse(exchange_calendar('2026-10-10')['is_open'])
        self.assertEqual(exchange_calendar('2026-11-30')['previous'],'2026-11-27')
    def test_calendar_out_of_year_fails_closed(self):
        with self.assertRaises(DataError):exchange_calendar('2027-01-04')
    def test_empty_kpl_rows_are_missing_not_full_coverage(self):
        client=MagicMock();client.json.return_value={'errcode':'0','StockList':[{'StockID':''},{'StockID':'600000','last_px':10}]}
        value=kpl_quotes(client,['600000.SH','000001.SZ'])
        self.assertEqual(value['matched'],1)
        self.assertEqual(value['blank_rows'],1)
        self.assertIsNone(value['quotes']['600000.SH']['timestamp'])
    def test_duplicate_kpl_codes_fail(self):
        client=MagicMock();client.json.return_value={'errcode':'0','StockList':[{'StockID':'600000'}]*2}
        with self.assertRaises(DataError):kpl_quotes(client,['600000.SH'])
    def test_public_transport_forbids_http_and_secret_urls(self):
        for url in ('http://example.invalid','https://user:password@example.invalid'):
            with self.assertRaises(DataError):PublicClient().bytes(url)


class LiveIntegration(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.cfg=load_config(str(ROOT/'config.json'))
        self.cfg['data_dir']=self.temp.name+'/data';self.cfg['reports_dir']=self.temp.name+'/reports'
        self.store=Store(self.cfg['data_dir'])
        self.provider=KaipanlaProvider(self.cfg,self.store)
        self.snap=demo_snapshot();self.cutoff=at(DEMO_DAY,'09:35:00')
    def tearDown(self):
        self.provider.close();self.store.close();self.temp.cleanup()
    def test_missing_amount_does_not_destroy_real_volume(self):
        for b in self.snap['stocks'][0]['minutes']:b['amount']=None
        f=features(self.snap['stocks'][0],DEMO_DAY,PREVIOUS,self.cutoff)
        self.assertAlmostEqual(f['volume_ratio_0933'],3.8,places=5)
        self.assertIsNone(f['amount_ratio_0933'])
    def test_price_points_never_fabricated_to_ohlc(self):
        stock=self.snap['stocks'][0]
        for b in stock['minutes']:
            for key in ('open','high','low'): b.pop(key)
        bars=complete_bars(stock,DEMO_DAY,self.cutoff)
        self.assertEqual(len(bars),5)
        self.assertNotIn('open',next(iter(bars.values())))
        self.assertAlmostEqual(features(stock,DEMO_DAY,PREVIOUS,self.cutoff)['volume_ratio_0933'],3.8,places=5)
    def test_negative_optional_amount_is_invalid_not_missing(self):
        self.snap['stocks'][0]['minutes'][-3]['amount']=-1
        self.assertIsNone(features(self.snap['stocks'][0],DEMO_DAY,PREVIOUS,self.cutoff)['volume_ratio_0933'])
    def test_suspicious_provided_ohlc_rejected(self):
        self.snap['stocks'][0]['minutes'][-3]['high']=1
        self.assertIsNone(features(self.snap['stocks'][0],DEMO_DAY,PREVIOUS,self.cutoff)['volume_ratio_0933'])
    def test_kaipanla_concepts_are_separate_but_usable(self):
        for s in self.snap['stocks']:
            s['kaipanla_concepts']=s.pop('eastmoney_concepts')
            s['ths_concepts']=[]
        result=run_engines(self.snap,self.cutoff,self.cfg)
        self.assertTrue(result['engines']['B'])
        self.assertFalse(result['engines']['B'][0]['eastmoney_concepts'])
        self.assertTrue(result['engines']['B'][0]['kaipanla_concepts'])
    def test_first_received_minute_cannot_be_rewritten(self):
        self.provider.prepared={'day':DEMO_DAY}
        b=self.snap['stocks'][0]['minutes'][-1]
        self.provider._accept_detail('600000.SH',{'minutes':[b],'daily':[]})
        changed=dict(b,volume=999)
        self.provider._accept_detail('600000.SH',{'minutes':[changed]})
        self.assertEqual(self.provider.details['600000.SH']['minutes'][0]['volume'],b['volume'])
    def test_background_future_drained_in_main_thread(self):
        self.provider.prepared={'day':DEMO_DAY}
        f=Future();f.set_result({'600000.SH':{'timestamp':iso(self.cutoff)}})
        self.provider.futures[f]=('quotes','0');self.provider.queued.add(('quotes','0'))
        self.provider._drain()
        self.assertIn('600000.SH',self.provider.quotes)
        self.assertFalse(self.provider.futures)
    def test_error_cools_down_batch_preventing_starvation(self):
        f=Future();f.set_exception(DataError('temporary timeout'))
        self.provider.futures[f]=('quotes','0');self.provider.queued.add(('quotes','0'))
        self.provider._drain()
        self.assertIn('0',self.provider.last_quotes)
        self.assertTrue(self.provider.last_errors)
    def test_pending_quote_has_no_fabricated_timestamp(self):
        self.provider.prepared={'day':DEMO_DAY,'stocks':[self.snap['stocks'][0]],'calendar':self.snap['calendar'],'relationships':[]}
        scan={'quotes':{},'matched':0,'blank_rows':1,'missing':[self.snap['stocks'][0]['code']],'elapsed_seconds':.1}
        with patch.object(self.provider,'scan',return_value=scan),patch('ashare_monitor.providers.kaipanla.now',return_value=self.cutoff):
            with patch.object(self.provider,'_benchmarks',return_value={}):
                result=self.provider.snapshot(self.cutoff)
        self.assertFalse(result['stocks'][0]['quote'])
        self.assertEqual(result['acquisition']['fresh_timestamped_quotes'],0)
    def test_microsecond_late_arrival_cannot_enter_frozen_snapshot(self):
        self.store.snapshot(self.snap,'demo',self.cutoff+timedelta(microseconds=1))
        self.assertIsNone(self.store.latest_snapshot(DEMO_DAY,'demo',self.cutoff))
    def test_one_second_config_accepted_subsecond_not(self):
        path=Path(self.temp.name)/'config.json';c=json.loads((ROOT/'config.json').read_text())
        c['poll_seconds']=1;path.write_text(json.dumps(c));self.assertEqual(load_config(str(path))['poll_seconds'],1)
        c['poll_seconds']=.1;path.write_text(json.dumps(c))
        with self.assertRaises(DataError):load_config(str(path))
    def test_scans_saved_separately_from_heavy_snapshots(self):
        self.store.save_scan(DEMO_DAY,{'quotes':{},'matched':0},self.cutoff)
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM scans').fetchone()[0],1)
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM snapshots').fetchone()[0],0)



class OptionalFieldIsolation(unittest.TestCase):
    def test_daily_or_profile_failure_does_not_discard_minutes(self):
        cfg=load_config(str(ROOT/'config.json'))
        with tempfile.TemporaryDirectory() as folder:
            store=Store(folder);provider=KaipanlaProvider(cfg,store)
            bars=[{'start':'2026-11-27T09:30:00+08:00'}]
            try:
                with patch('ashare_monitor.providers.kaipanla.tencent_minutes',return_value=bars),\
                     patch('ashare_monitor.providers.kaipanla.sina_daily',side_effect=DataError('no primary daily')),\
                     patch('ashare_monitor.providers.kaipanla.tencent_daily',side_effect=DataError('no secondary daily')),\
                     patch('ashare_monitor.providers.kaipanla.em_daily',side_effect=DataError('no daily')),\
                     patch('ashare_monitor.providers.kaipanla.em_profile',side_effect=DataError('no profile')):
                    result=provider._fetch_detail('600000.SH','2026-11-30')
                self.assertEqual(result['minutes'],bars)
                self.assertEqual(len(result['field_errors']),4)
                self.assertNotIn('daily',result)
            finally:provider.close();store.close()

class CoverageReporting(unittest.TestCase):
    def test_missing_minutes_do_not_gate_statutory_triggers(self):
        from ashare_monitor.mail import render
        snap=demo_snapshot();snap['mode']='live'
        for i,s in enumerate(snap['stocks']):
            s['code']='%06d.SH'%(600000+i)
            s['minutes']=[]
        snap['acquisition']={'complete_same_window_stocks':0,'minute_target_stocks':16}
        cfg=load_config(str(ROOT/'config.json'))
        report=run_engines(snap,at(DEMO_DAY,'09:35:00'),cfg)
        self.assertTrue(report['engines']['A'])
        self.assertIn('压制价',render(report,'A')[2])
        self.assertIsNone(report['engines']['A'][0]['features']['volume_ratio_0933'])

    def test_evaluation_accepts_real_high_low_close_without_fabricated_open(self):
        from ashare_monitor.evaluation import evaluate
        from ashare_monitor.providers.demo import demo_outcomes
        snap=demo_snapshot();cfg=load_config(str(ROOT/'config.json'))
        report=run_engines(snap,at(DEMO_DAY,'09:35:00'),cfg);report['id']='offline-fixture'
        outcomes=demo_outcomes(snap)
        for stock in outcomes['stocks']:
            for b in stock['bars']:b.pop('open')
        result=evaluate(report,outcomes,cfg)
        self.assertTrue(result['rows'])
        self.assertFalse(result['real_backtest_verified'])

class TencentHistoryNormalization(unittest.TestCase):
    def test_cumulative_deltas_exclude_auction_and_keep_missing_ohlc(self):
        from ashare_monitor.providers.public_sources import normalize_tencent_minutes
        rows=[{'date':'20261130','data':['0930 10 100 100000','0931 10.1 350 352500','0932 10.2 450 454500']}]
        bars=normalize_tencent_minutes(rows,at('2026-11-30','09:33:00'))
        self.assertEqual([b['volume'] for b in bars],[25000,10000])
        self.assertEqual(bars[0]['amount'],252500)
        self.assertEqual(bars[0]['start'],iso(at('2026-11-30','09:30:00')))
        self.assertNotIn('high',bars[0]);self.assertNotIn('open',bars[0])
        self.assertIn('舍入',bars[0]['volume_precision_note'])
    def test_gap_in_cumulative_points_does_not_invent_minute(self):
        from ashare_monitor.providers.public_sources import normalize_tencent_minutes
        rows=[{'date':'20261130','data':['0930 10 100 100000','0932 10.2 450 454500']}]
        self.assertFalse(normalize_tencent_minutes(rows,at('2026-11-30','09:33:00')))
    def test_decreasing_cumulative_volume_is_rejected(self):
        from ashare_monitor.providers.public_sources import normalize_tencent_minutes
        rows=[{'date':'20261130','data':['0930 10 100','0931 10 99']}]
        with self.assertRaises(DataError):normalize_tencent_minutes(rows,at('2026-11-30','09:33:00'))
    def test_missing_amount_stays_missing(self):
        from ashare_monitor.providers.public_sources import normalize_tencent_minutes
        rows=[{'date':'20261130','data':['0930 10 100','0931 10 200']}]
        self.assertIsNone(normalize_tencent_minutes(rows,at('2026-11-30','09:33:00'))[0]['amount'])
    def test_undated_series_rejected(self):
        from ashare_monitor.providers.public_sources import normalize_tencent_minutes
        with self.assertRaises(DataError):normalize_tencent_minutes([{'data':[]}],at('2026-11-30','09:33:00'))
    def test_duplicate_counter_minute_rejected(self):
        from ashare_monitor.providers.public_sources import normalize_tencent_minutes
        with self.assertRaises(DataError):normalize_tencent_minutes([{'date':'20261130','data':['0930 10 100','0930 10 100']}],at('2026-11-30','09:33:00'))
    def test_history_age_lower_bound_does_not_invent_ipo_date(self):
        from ashare_monitor.common import listing_age
        stock={'listing_date':None,'first_verified_history_date':'2026-07-20'}
        self.assertGreaterEqual(listing_age(stock,'2026-12-01'),60)
        self.assertIsNone(stock['listing_date'])
        self.assertIsNone(listing_age({},'2026-12-01'))



class AdditionalSafetyChecks(unittest.TestCase):
    def test_ranked_topic_sample_not_used_as_full_board_breadth(self):
        cfg=load_config(str(ROOT/'config.json'));snap=demo_snapshot()
        for s in snap['stocks']:
            s['classification']={'source':'ranked','available_at':'2026-11-27T09:00:00+08:00','membership_scope':'ranked_returned_sample'}
        r=run_engines(snap,at(DEMO_DAY,'09:35:00'),cfg)
        self.assertFalse(r['sectors'])
        self.assertTrue(r['engines']['B'])
    def test_storage_normalizes_utc_received_time(self):
        from datetime import timezone
        with tempfile.TemporaryDirectory() as path:
            store=Store(path)
            try:
                snap=demo_snapshot();cutoff=at(DEMO_DAY,'09:35:00')
                sid=store.snapshot(snap,'demo',cutoff.astimezone(timezone.utc))
                self.assertEqual(store.latest_snapshot(DEMO_DAY,'demo',cutoff)[0],sid)
            finally:store.close()
    def test_observed_history_bound_does_not_extend_ipo_exclusion_to_sixty_days(self):
        from ashare_monitor.anomaly import check_stock_eligibility, build_calendar_rank
        snap = demo_snapshot()
        stock = snap['stocks'][0]
        stock['listing_date'] = None
        stock['first_verified_history_date'] = snap['trading_dates'][-6]
        self.assertIsNone(check_stock_eligibility(stock,DEMO_DAY,build_calendar_rank(snap['trading_dates']),demo=True))
    def test_frozen_quote_payload_never_uses_unstamped_fast_price(self):
        cfg=load_config(str(ROOT/'config.json'))
        with tempfile.TemporaryDirectory() as folder:
            store=Store(folder);p=KaipanlaProvider(cfg,store)
            try:
                s=demo_snapshot()['stocks'][0]
                p.prepared={'day':DEMO_DAY,'stocks':[s],'calendar':demo_snapshot()['calendar'],'relationships':[]}
                fast={'quotes':{s['code']:{'price':99,'gain_pct':900}},'matched':1,'blank_rows':0,'missing':[],'elapsed_seconds':.1}
                with patch.object(p,'scan',return_value=fast),patch.object(p,'_benchmarks',return_value={}),patch('ashare_monitor.providers.kaipanla.now',return_value=at(DEMO_DAY,'09:35:00')):
                    snap=p.snapshot(at(DEMO_DAY,'09:35:00'))
                self.assertEqual(snap['stocks'][0]['quote'],{})
            finally:p.close();store.close()

class QueueAndCoverageTests(unittest.TestCase):
    def test_universe_day_switch_clears_old_pending_results(self):
        cfg=load_config(str(ROOT/'config.json'))
        with tempfile.TemporaryDirectory() as folder:
            store=Store(folder);p=KaipanlaProvider(cfg,store)
            try:
                p.prepared={'day':'2026-12-01','stocks':[]}
                p.detail_day='2026-11-30';p.quotes={'600000.SH':{'price':1}};p.details={'old':{}}
                f=Future();p.futures[f]=('quotes','0');p.queued.add(('quotes','0'))
                p._load_detail_cache()
                self.assertFalse(p.quotes);self.assertFalse(p.details);self.assertFalse(p.futures)
                self.assertTrue(f.cancelled())
            finally:p.close();store.close()
    def test_warm_cache_does_not_fetch_minutes_for_entire_main_board(self):
        cfg=load_config(str(ROOT/'config.json'))
        with tempfile.TemporaryDirectory() as folder:
            store=Store(folder);p=KaipanlaProvider(cfg,store)
            try:
                stock=demo_snapshot()['stocks'][0]
                p.prepared={'day':DEMO_DAY,'calendar':demo_snapshot()['calendar'],'stocks':[stock]}
                p.details[stock['code']]={'daily':stock['daily'],'minutes':[]}
                result={'minutes':[], 'daily':stock['daily']}
                with patch.object(p,'prepare'),patch.object(p,'_fetch_detail',return_value=result) as fetch:
                    report=p.warm_history(DEMO_DAY,limit=1)
                fetch.assert_not_called()
                self.assertEqual(report['complete_history'],1)
                self.assertTrue(report['all_market_history_complete'])
            finally:p.close();store.close()
    def test_detail_jobs_do_not_use_quote_worker_pool(self):
        cfg=load_config(str(ROOT/'config.json'))
        with tempfile.TemporaryDirectory() as folder:
            store=Store(folder);p=KaipanlaProvider(cfg,store)
            try:
                self.assertIsNot(p.pool,p.quote_pool)
            finally:p.close();store.close()


if __name__=='__main__':unittest.main()

class DiscoveryStreamTests(unittest.TestCase):
    def setup_provider(self,folder):
        cfg=load_config(str(ROOT/'config.json'));store=Store(folder);p=KaipanlaProvider(cfg,store)
        p.prepared={'day':DEMO_DAY,'stocks':[demo_snapshot()['stocks'][0]]}
        return p,store
    def test_stream_loop_does_not_touch_sqlite(self):
        with tempfile.TemporaryDirectory() as folder:
            p,store=self.setup_provider(folder)
            try:
                result={'quotes':{},'requested':1,'matched':0,'missing':['x'],'blank_rows':1}
                def fake(*args):p.stream_stop.set();return result
                with patch('ashare_monitor.providers.kaipanla.kpl_quotes',side_effect=fake),patch.object(store,'save_scan') as save:
                    p._stream_loop(('600000.SH',))
                    save.assert_not_called()
                self.assertEqual(len(p.stream_queue),1)
                self.assertIsNotNone(p.stream_latest['received_at'])
            finally:p.close();store.close()
    def test_score_consumer_drains_every_received_scan(self):
        with tempfile.TemporaryDirectory() as folder:
            p,store=self.setup_provider(folder)
            try:
                p.streaming=True
                result={'quotes':{},'requested':1,'matched':0,'missing':['x'],'blank_rows':1,'received_at':iso(at(DEMO_DAY,'09:34:59'))}
                p.stream_latest=result;p.stream_queue.extend([dict(result),dict(result)])
                with patch('ashare_monitor.providers.kaipanla.now',return_value=at(DEMO_DAY,'09:35:00')),patch.object(p,'_schedule'):
                    p.scan()
                self.assertEqual(store.db.execute('SELECT count(*) FROM scans').fetchone()[0],2)
                self.assertFalse(p.stream_queue)
            finally:p.close();store.close()
    def test_expired_discovery_not_retrieval_relabelled(self):
        with tempfile.TemporaryDirectory() as folder:
            p,store=self.setup_provider(folder)
            try:
                p.streaming=True;p.stream_latest={'received_at':iso(at(DEMO_DAY,'09:30:00'))}
                with patch('ashare_monitor.providers.kaipanla.now',return_value=at(DEMO_DAY,'09:35:00')):
                    with self.assertRaises(DataError):p.scan()
            finally:p.close();store.close()
