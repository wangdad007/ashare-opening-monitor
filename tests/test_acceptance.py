"""Additional safety cases for official BSE scope, live paths and acceptance."""
import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock,patch
from ashare_monitor.common import DataError,at,iso,load_config
from ashare_monitor.providers.public_sources import bse_page,normalize_bse_rows
from ashare_monitor.providers.demo import demo_snapshot,demo_outcomes,DEMO_DAY
from ashare_monitor.storage import Store
from ashare_monitor.acceptance import opening_acceptance
from ashare_monitor.evaluation import evaluate
from ashare_monitor.engine import run_engines

ROOT=Path(__file__).resolve().parent.parent


class BseContracts(unittest.TestCase):
    def test_only_bse_classification(self):
        row={'xxzqdm':'920000','xxfcbj':'2','xxzqjc':'测试','fxssrq':'20201223','xxtpbz':'F'}
        result=normalize_bse_rows([row],'2026-12-01')[0]
        self.assertEqual(result['listing_verification'],'exchange_current_list')
        self.assertIn('predecessor',result['listing_date_kind'])
        row['xxfcbj']='1'
        with self.assertRaises(DataError):normalize_bse_rows([row],'2026-12-01')
    def test_jsonp_parsed_not_executed_and_page_checked(self):
        client=MagicMock();part={'number':0,'numberOfElements':0,'content':[]}
        client.bytes.return_value=('null('+json.dumps([part])+')').encode()
        self.assertEqual(bse_page(client,0)['content'],[])
        with self.assertRaises(DataError):bse_page(client,1)
        client.bytes.return_value=b'null([]); dangerous()'
        with self.assertRaises(DataError):bse_page(client,0)
        self.assertEqual(client.bytes.call_args.kwargs['form']['xxfcbj[]'],'2')


class LiveOutcomeCoverage(unittest.TestCase):
    def test_live_does_not_trust_sparse_complete_session_flag(self):
        cfg=load_config(str(ROOT/'config.json'));snap=demo_snapshot()
        report=run_engines(snap,at(DEMO_DAY,'09:35:00'),cfg)
        report.update(id='offline-only',mode='live')
        outcomes=demo_outcomes(snap);outcomes['mode']='live'
        result=evaluate(report,outcomes,cfg)
        self.assertFalse(result['rows'])
        self.assertTrue(result['pending'])
    def test_complete_live_path_accepted(self):
        cfg=load_config(str(ROOT/'config.json'));snap=demo_snapshot()
        report=run_engines(snap,at(DEMO_DAY,'09:35:00'),cfg)
        report.update(id='offline-only',mode='live')
        c=report['engines']['A'][0];price=c['quote']['price']
        report['engines']={'A':[c],'B':[]}
        bars=[];t=at(DEMO_DAY,'09:35:00')
        while t<at(DEMO_DAY,'15:00:00'):
            if t<at(DEMO_DAY,'11:30:00') or t>=at(DEMO_DAY,'13:00:00'):
                bars.append({'start':iso(t),'end':iso(t+timedelta(minutes=1)),'high':price,'low':price,'close':price})
            t+=timedelta(minutes=1)
        result=evaluate(report,{'mode':'live','source':'offline-fixture','stocks':[{'day':DEMO_DAY,'code':c['code'],
            'end':iso(t),'complete_session':True,'bars':bars}]},cfg)
        self.assertEqual(len(result['rows']),1)
        self.assertFalse(result['pending'])
        self.assertFalse(result['real_backtest_verified'])


class ForwardStatistics(unittest.TestCase):
    def test_only_latest_live_frozen_evaluation_counts(self):
        from ashare_monitor.evaluation import history_statistics
        from ashare_monitor.common import canonical
        with tempfile.TemporaryDirectory() as folder:
            store=Store(folder)
            try:
                base={'day':DEMO_DAY,'provider':'kaipanla','mode':'live','status':'ok','engines':{'A':[],'B':[]}}
                live=store.save_report(base,'frozen_0935')
                demo=store.save_report(dict(base,mode='demo'),'frozen_0935')
                manual=store.save_report(base,'manual')
                item={'engine':'A','code':'offline-fixture','score_band':'60-70','environment':'test','hit_limit':True,'follow_success':True}
                for rid,mode in [(live['id'],'live'),(live['id'],'live'),(demo['id'],'demo'),(manual['id'],'live')]:
                    with store.db:
                        store.db.execute('INSERT INTO evaluations VALUES (?,?,?)',(rid,iso(at(DEMO_DAY,'16:00:00')),canonical({'mode':mode,'rows':[item],'pending':[]})))
                result=history_statistics(store)
                self.assertEqual(result['frozen_reports'],1)
                self.assertEqual(result['evaluated_reports'],1)
                self.assertEqual(result['summary'][0]['samples'],1)
                self.assertFalse(result['real_backtest_verified'])
            finally:store.close()


class OpeningAcceptance(unittest.TestCase):
    def test_offhours_and_manual_probe_cannot_pass(self):
        cfg=load_config(str(ROOT/'config.json'));cfg['provider']='kaipanla'
        with tempfile.TemporaryDirectory() as folder:
            store=Store(folder)
            try:
                store.job(DEMO_DAY,'opening_stream',{'stream_id':'production-fixture'})
                store.save_scan(DEMO_DAY,{'stream_id':'manual-fixture','matched':10,'requested':10},at(DEMO_DAY,'09:31:00'))
                store.save_scan(DEMO_DAY,{'stream_id':'production-fixture','matched':10,'requested':10},at(DEMO_DAY,'16:00:00'))
                with patch('ashare_monitor.acceptance.now',return_value=at(DEMO_DAY,'16:01:00')):
                    result=opening_acceptance(store,cfg,DEMO_DAY)
                self.assertEqual(result['scan_count'],0)
                self.assertEqual(result['status'],'not_passed')
                self.assertFalse(result['hard_one_second_bound_observed'])
            finally:store.close()
    def test_statutory_acceptance_no_longer_requires_universe_minute_enrichment(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(folder)
            try:
                day = '2026-11-27'
                cutoff = at(day,'09:35:00')
                snapshot = {'mode':'live','asof':iso(cutoff),'acquisition':{'minute_target_stocks':3051}}
                sid = store.snapshot(snapshot,'kaipanla',cutoff)
                r = store.save_report(dict(day=day,provider='kaipanla',mode='live',status='ok',asof=iso(cutoff),
                    rules_version='2026-07-06',history_incomplete_stocks=0,engines={'A':[],'B':[]},
                    benchmarks={'000002.SH':{'price':3000},'399107.SZ':{'price':1800}}),'frozen_0935',sid)
                store.job(day,'frozen_0935',dict(report_id=r['id'],preview_completed_at=iso(at(day,'09:35:45'))))
                res = opening_acceptance(store,{'provider':'kaipanla','min_market_coverage':.9},day)
                self.assertTrue(res['checks']['statutory_benchmarks'] and res['checks']['preview_by_0936'])
                self.assertNotIn('same_window_coverage',res['checks'])
                self.assertFalse(res['checks']['real_window_records'])
            finally:
                store.close()

    def test_actual_window_metrics_and_late_scan_exclusion(self):
        cfg=load_config(str(ROOT/'config.json'));cfg['provider']='kaipanla'
        with tempfile.TemporaryDirectory() as folder:
            store=Store(folder)
            try:
                store.job(DEMO_DAY,'opening_stream',{'stream_id':'test-fixture'})
                start=at(DEMO_DAY,'09:30:00');cutoff=at(DEMO_DAY,'09:35:00')
                for i in range(300):
                    store.save_scan(DEMO_DAY,{'stream_id':'test-fixture','matched':10,'requested':10},start+timedelta(seconds=i))
                store.save_scan(DEMO_DAY,{'stream_id':'test-fixture','matched':0,'requested':10},cutoff+timedelta(microseconds=1))
                payload={'mode':'live','asof':iso(cutoff-timedelta(seconds=1)),'acquisition':{
                    'minute_target_stocks':10,'discovery_expected':10,'fresh_timestamped_quotes':10,
                    'complete_same_window_stocks':10,'complete_minute_0933_stocks':10,
                    'complete_daily_history_stocks':10,'topic_partial':False}}
                store.snapshot(payload,'kaipanla',cutoff-timedelta(seconds=1))
                report=store.save_report({'day':DEMO_DAY,'provider':'kaipanla','status':'ok','engines':{'A':[],'B':[]}})
                store.job(DEMO_DAY,'frozen_0935',{'report_id':report['id'],'preview_completed_at':iso(cutoff+timedelta(seconds=2))})
                with patch('ashare_monitor.acceptance.now',return_value=at(DEMO_DAY,'16:00:00')):
                    result=opening_acceptance(store,cfg,DEMO_DAY)
                self.assertEqual(result['scan_count'],300)
                self.assertEqual(result['max_receive_interval_seconds'],1)
                self.assertEqual(result['status'],'passed')
            finally:store.close()
