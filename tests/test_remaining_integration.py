"""Offline contracts for complete board members, OHLC and opening acceptance."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from ashare_monitor.common import DataError, at, iso, load_config
from ashare_monitor.providers.sina import sina_boards, sina_members
from ashare_monitor.providers.public_sources import normalize_tencent_kline
from ashare_monitor.providers.kaipanla import KaipanlaProvider
from ashare_monitor.engine import run_engines
from ashare_monitor.providers.demo import demo_snapshot, DEMO_DAY
from ashare_monitor.storage import Store

ROOT=Path(__file__).resolve().parent.parent


class SinaContracts(unittest.TestCase):
    def test_catalogue_json_not_executed(self):
        client=MagicMock()
        client.bytes.return_value='var S_Finance_bankuai_class = {"gn_test":"gn_test,测试板块,3"};'.encode('gb18030')
        self.assertEqual(sina_boards(client),[{'node':'gn_test','name':'测试板块'}])
        client.bytes.return_value=b'var S_Finance_bankuai_class = {}; dangerous();'
        with self.assertRaises(DataError):sina_boards(client)
    def test_members_independent_count_verified_twice(self):
        client=MagicMock()
        client.json.side_effect=['1',[{'code':'600000','symbol':'sh600000'}],'1']
        self.assertEqual(sina_members(client,'gn_test')['codes'],['600000.SH'])
        self.assertEqual(client.json.call_count,3)
    def test_duplicate_page_cannot_pass_count(self):
        client=MagicMock();client.json.side_effect=['2',[{'code':'600000','symbol':'sh600000'}]*2]
        with self.assertRaises(DataError):sina_members(client,'gn_test')
    def test_changing_count_rejected(self):
        client=MagicMock();client.json.side_effect=['1',[{'code':'600000','symbol':'sh600000'}],'2']
        with self.assertRaises(DataError):sina_members(client,'gn_test')
    def test_truncated_page_rejected(self):
        client=MagicMock();client.json.side_effect=['2',[{'code':'600000','symbol':'sh600000'}]]
        with self.assertRaises(DataError):sina_members(client,'gn_test')
    def test_market_tag_must_match(self):
        client=MagicMock();client.json.side_effect=['1',[{'code':'600000','symbol':'sz600000'}]]
        with self.assertRaises(DataError):sina_members(client,'gn_test')
    def test_no_request_with_invalid_node(self):
        client=MagicMock()
        with self.assertRaises(DataError):sina_members(client,'gn_test&x=1')
        client.json.assert_not_called()


class SinaDailyContracts(unittest.TestCase):
    def test_daily_volume_is_shares_and_today_excluded(self):
        from ashare_monitor.providers.sina import normalize_sina_daily
        row={'day':'2026-11-30','open':'10','close':'10.1','high':'10.2','low':'9.9','volume':'12345'}
        result=normalize_sina_daily([row],'2026-12-01',at('2026-11-30','20:00:00'))
        self.assertEqual(result[0]['volume'],12345)
        self.assertIsNone(result[0]['amount'])
        with self.assertRaises(DataError):normalize_sina_daily([row],'2026-11-30',at('2026-11-30','20:00:00'))
    def test_bad_or_duplicate_daily_rejected(self):
        from ashare_monitor.providers.sina import normalize_sina_daily
        row={'day':'2026-11-30','open':'10','close':'10','high':'10','low':'10','volume':'100'}
        with self.assertRaises(DataError):normalize_sina_daily([row,row],'2026-12-01',at('2026-11-30','20:00:00'))
        row['low']='11'
        with self.assertRaises(DataError):normalize_sina_daily([row],'2026-12-01',at('2026-11-30','20:00:00'))
    def test_daily_server_failure_does_not_block_minutes_but_access_denial_does(self):
        from urllib.error import HTTPError
        from ashare_monitor.providers.public_sources import PublicClient
        import time
        minute=PublicClient();daily=PublicClient(pacer=minute)
        self.assertIs(daily.pacer,minute)
        with patch('urllib.request.build_opener') as opener:
            opener.return_value.open.side_effect=HTTPError('https://example.invalid',501,'unavailable',{},None)
            with self.assertRaises(DataError):daily.bytes('https://example.invalid')
        self.assertEqual(minute.blocked_until,0)
        daily.blocked_until=0
        with patch('urllib.request.build_opener') as opener:
            opener.return_value.open.side_effect=HTTPError('https://example.invalid',403,'denied',{},None)
            with self.assertRaises(DataError):daily.bytes('https://example.invalid')
        self.assertGreater(minute.blocked_until,time.monotonic()+290)
        with self.assertRaises(DataError):minute.bytes('https://example.invalid')

    def test_server_error_opens_circuit(self):
        from urllib.error import HTTPError
        from ashare_monitor.providers.public_sources import PublicClient
        import time
        client=PublicClient()
        with patch('urllib.request.build_opener') as opener:
            opener.return_value.open.side_effect=HTTPError('https://example.invalid',501,'unavailable',{},None)
            with self.assertRaises(DataError):client.bytes('https://example.invalid')
        self.assertGreater(client.blocked_until,time.monotonic()+50)


class TencentOHLC(unittest.TestCase):
    def test_actual_high_low_auction_and_end_label(self):
        rows=[['202611300930','10','10','10','10','100'],
              ['202611300931','10','10.1','10.2','9.9','12.5']]
        bars=normalize_tencent_kline(rows,at('2026-11-30','09:31:01'))
        self.assertEqual(len(bars),1)
        self.assertEqual(bars[0]['start'],iso(at('2026-11-30','09:30:00')))
        self.assertEqual(bars[0]['high'],10.2)
        self.assertEqual(bars[0]['volume'],1250)
        self.assertIsNone(bars[0]['amount'])
    def test_unfinished_not_returned(self):
        self.assertFalse(normalize_tencent_kline([['202611300931','10','10','10','10','1']],at('2026-11-30','09:30:59')))
    def test_bad_prices_or_duplicates_rejected(self):
        row=['202611300931','10','10','9','10','1']
        with self.assertRaises(DataError):normalize_tencent_kline([row],at('2026-11-30','16:00:00'))
        row[3]='10'
        with self.assertRaises(DataError):normalize_tencent_kline([row,row],at('2026-11-30','16:00:00'))


class CoverageAndCaches(unittest.TestCase):
    def test_shareholding_buckets_cannot_establish_business_relation(self):
        from ashare_monitor.engine import concept_tags
        cfg=load_config(str(ROOT/'config.json'))
        stock={'sina_concepts':['QFII重仓','本月解禁','含H股','机器人概念']}
        self.assertEqual(concept_tags(stock,at(DEMO_DAY,'09:35:00'),cfg),{'机器人概念'})

    def test_sina_tags_used_and_shown(self):
        from ashare_monitor.mail import render
        snap=demo_snapshot();cfg=load_config(str(ROOT/'config.json'))
        for s in snap['stocks']:
            s['sina_concepts']=s.pop('eastmoney_concepts');s['ths_concepts']=[]
        result=run_engines(snap,at(DEMO_DAY,'09:35:00'),cfg)
        self.assertTrue(result['engines']['B'])
        self.assertIn('新浪概念',render(result,'B')[2])
    def test_incomplete_quote_denominator_blocks_breadth(self):
        snap=demo_snapshot();cfg=load_config(str(ROOT/'config.json'))
        for s in snap['stocks']:
            s['classification']={'available_at':'2026-11-26T18:00:00+08:00','source':'offline-test',
                'sector_member_counts':{tag:1000 for tag in s['eastmoney_concepts']+s['ths_concepts']}}
        result=run_engines(snap,at(DEMO_DAY,'09:35:00'),cfg)
        self.assertFalse(result['sectors'])
        self.assertFalse(result['engines']['B'])
    def test_previous_day_cache_carried_but_future_history_never_loaded(self):
        cfg=load_config(str(ROOT/'config.json'))
        with tempfile.TemporaryDirectory() as folder:
            store=Store(folder);p=KaipanlaProvider(cfg,store)
            try:
                stock=demo_snapshot()['stocks'][0];previous=demo_snapshot()['calendar'][0]['previous']
                p.prepared={'day':DEMO_DAY,'stocks':[stock],'calendar':[{'previous':previous}]}
                detail={'minutes':stock['minutes'],'daily':stock['daily']}
                store.cache_set('kaipanla:history:'+stock['code'],{'day':previous,'detail':detail})
                p._load_detail_cache()
                self.assertTrue(p.details[stock['code']]['minutes'])
                self.assertTrue(all(b['start'][:10]==previous for b in p.details[stock['code']]['minutes']))
                store.cache_set('kaipanla:history:'+stock['code'],{'day':'2099-01-01','detail':detail})
                p.details.clear();p._load_detail_cache()
                self.assertFalse(p.details)
            finally:p.close();store.close()
    def test_warm_skips_optional_profile_and_reports_partial(self):
        cfg=load_config(str(ROOT/'config.json'))
        with tempfile.TemporaryDirectory() as folder:
            store=Store(folder);p=KaipanlaProvider(cfg,store)
            try:
                snap=demo_snapshot();stock=snap['stocks'][0]
                p.prepared={'day':DEMO_DAY,'stocks':[stock],'calendar':snap['calendar']}
                with patch.object(p,'prepare'),patch.object(p,'_fetch_detail',return_value={'minutes':[],'daily':[]}) as fetch:
                    report=p.warm_history(DEMO_DAY,limit=1)
                self.assertEqual(fetch.call_args.args,(stock['code'],DEMO_DAY,True,True,False))
                self.assertEqual(report['partial'],1)
                self.assertFalse(report['all_market_history_complete'])
                self.assertEqual(report['not_attempted'],0)
            finally:p.close();store.close()
    def test_detail_rotation_reserves_slot_outside_focus(self):
        from concurrent.futures import Future
        cfg=load_config(str(ROOT/'config.json'))
        with tempfile.TemporaryDirectory() as folder:
            store=Store(folder);p=KaipanlaProvider(cfg,store)
            try:
                codes=['600000.SH','600100.SH','600101.SH','600102.SH']
                stocks=[{'code':c,'st':False,'listing_date':'2020-01-01'} for c in codes]
                p.prepared={'day':DEMO_DAY,'stocks':stocks,'calendar':demo_snapshot()['calendar']}
                scan={'quotes':{c:{'code':c,'gain_pct':0 if c==codes[0] else 5} for c in codes}}
                with patch('ashare_monitor.providers.kaipanla.time.monotonic',return_value=.01),patch.object(p.quote_pool,'submit',side_effect=lambda *a:Future()),patch.object(p.pool,'submit',side_effect=lambda *a:Future()):
                    p._schedule(scan)
                selected=[key for kind,key in p.futures.values() if kind=='detail']
                self.assertEqual(len(selected),4)
                self.assertEqual(selected[-1],codes[0])
            finally:p.close();store.close()

    def test_complete_board_cache_can_resume_without_network(self):
        cfg=load_config(str(ROOT/'config.json'))
        with tempfile.TemporaryDirectory() as folder:
            store=Store(folder);p=KaipanlaProvider(cfg,store)
            try:
                p.prepared={'day':'2026-12-01','stocks':[{'code':'600000.SH'}]}
                store.cache_set('sina:boards:2026-12-01',[{'node':'gn_test','name':'测试'}])
                store.cache_set('sina:members:2026-12-01:gn_test',{'codes':['600000.SH'],'expected_count':1,'complete':True})
                with patch('ashare_monitor.providers.kaipanla.sina_members') as fetch:
                    result=p._prepare_sina_topics('2026-12-01')
                fetch.assert_not_called()
                self.assertFalse(result['partial'])
                self.assertEqual(result['sector_member_counts'],{'测试':1})
            finally:p.close();store.close()
