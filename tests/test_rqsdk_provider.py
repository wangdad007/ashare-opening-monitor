from contextlib import redirect_stdout
from datetime import datetime, timedelta
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
import uuid
from unittest.mock import patch

from ashare_monitor.cli import main
from ashare_monitor.common import DataError, at, load_config
from ashare_monitor.engine import enrich_report, run_engines
from ashare_monitor.mail import preview
from ashare_monitor.premarket import make_brief, write_brief
from ashare_monitor.providers import create
from ashare_monitor.providers.base import normalize_snapshot_schema, to_rq_code, to_standard_code
from ashare_monitor.providers.demo import DEMO_DAY, PREVIOUS, demo_snapshot
from ashare_monitor.providers.rqsdk import INDEX_IDS, RqsdkProvider, _flags
from ashare_monitor.storage import Store

try:
    import pandas as pd
except ImportError:
    pd = None

ROOT = Path(__file__).resolve().parents[1]


class LicensedMock:
    def __init__(self):
        self.dates = demo_snapshot()['trading_dates']
        self.calls = []
        self.bad_timestamp = False

    def get_trading_dates(self,start,end,market):
        self.calls.append(('calendar',market))
        return [d for d in self.dates if start<=d<=end]

    def all_instruments(self, **opts):
        self.calls.append(('instruments',opts))
        return [dict(order_book_id=code,board_type=board,exchange=exchange,symbol='测试',listed_date='2020-01-01')
                for code,board,exchange in [('600519.XSHG','MainBoard','XSHG'),('000001.XSHE','MainBoard','XSHE'),
                    ('002001.XSHE','SME','XSHE'),('300001.XSHE','GEM','XSHE'),('688001.XSHG','KSH','XSHG'),('920001.XBSE','MainBoard','XBSE')]]

    def is_st_stock(self,ids,**opts):
        self.calls.append(('st',ids,opts))
        return [dict(order_book_id='000001.XSHE',date=DEMO_DAY,value=True)]

    def is_suspended(self,ids,**opts):
        self.calls.append(('suspended',ids,opts))
        return []

    def get_shares(self,ids,**opts):
        self.calls.append(('shares',ids,opts))
        return [dict(order_book_id=c,date=d,circulation_a=100_000_000) for c in ids for d in self.dates]

    def get_price(self, ids, **opts):
        self.calls.append(('price',ids,opts))
        if opts['frequency']=='1m':
            start, end = (datetime.fromisoformat(f"{opts['start_date']}T{t}") for t in opts['time_slice'])
            return [dict(order_book_id=c,datetime=start+timedelta(minutes=k),
                         open=10.7,close=10.8,high=11.,low=10.7,volume=200_000,total_turnover=2160000)
                    for c in ids for k in range(6) if start+timedelta(minutes=k)<=end]
        rows = []
        for c in ids:
            for d in self.dates:
                if not opts['start_date'] <= d <= opts['end_date']:
                    continue
                last = d == PREVIOUS and c != '002001.XSHE'
                idx = c in INDEX_IDS
                rows.append(dict(order_book_id=c,date=d,close=1000. if idx else 11. if last else 10.,
                    prev_close=1000. if idx else 10.,high=1000. if idx else 11.,low=1000. if idx else 10.,
                    open=1000. if idx else 10.,volume=100_000,total_turnover=1_000_000))
        return rows

    def current_snapshot(self,ids):
        self.calls.append(('snapshot',ids))
        return [dict(order_book_id=c,datetime=None if self.bad_timestamp else at(DEMO_DAY,'09:34:55'),
                     last=1000. if c in INDEX_IDS else 10. if c == '002001.XSHE' else 11.,prev_close=1000. if c in INDEX_IDS else 10.,
                     limit_up=11.,limit_down=9.,high=11.,volume=2_000_000,total_turnover=22_000_000) for c in ids]

    def get_industry_mapping(self,ids,**opts):
        return {ids[0]:'食品饮料'}

    def get_concept(self,ids,**opts):
        return {ids[0]:['消费样本']}


class RqsdkProviderTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cfg = load_config(ROOT/'config.rqsdk.example.json')
        self.cfg.update(data_dir=folder.name+'/data',reports_dir=folder.name+'/reports')
        self.store = Store(self.cfg['data_dir'])
        self.addCleanup(self.store.close)
        self.client = LicensedMock()
        self.provider = RqsdkProvider(self.cfg,self.store,self.client)
        self.cutoff = at(DEMO_DAY,'09:35:00')
        p = patch('ashare_monitor.providers.rqsdk.now',return_value=self.cutoff)
        p.start()
        self.addCleanup(p.stop)

    def test_contract_and_point_in_time_enrichment(self):
        provider = self.provider
        with patch('ashare_monitor.providers.rqsdk.now',return_value=at(DEMO_DAY,'09:25:00')):
            prepared = provider.prepare(DEMO_DAY)
        self.assertEqual({s['code'] for s in prepared['stocks']},{'600519.SH','000001.SZ','002001.SZ'})
        self.assertEqual(provider.trading_dates(PREVIOUS,DEMO_DAY),[PREVIOUS,DEMO_DAY])
        self.assertIn(('instruments',dict(type='CS',market='cn',date=DEMO_DAY)),self.client.calls)
        self.assertEqual(prepared['stocks'][0]['free_float_shares'],100_000_000)
        daily = [x for x in self.client.calls if x[0]=='price']
        self.assertEqual([x[2]['adjust_type'] for x in daily],['none','none'])
        self.assertTrue(all('prev_close' in x[2]['fields'] and x[2]['end_date']==PREVIOUS for x in daily))
        self.assertEqual(daily[1][1],['000002.XSHG','399107.XSHE'])
        self.assertEqual(next(x[2]['fields'] for x in self.client.calls if x[0]=='shares'),['circulation_a'])
        self.assertIsNotNone(self.store.cache_get('rqsdk:prepared:v2:'+DEMO_DAY))
        self.assertTrue(provider.anchors.stocks['600519.SH'].a1_anchors)
        data = provider.snapshot(self.cutoff)
        self.assertEqual(data['indexes']['000002.SH']['price'],1000.)
        self.assertEqual(data['stocks'][0]['quote']['timestamp'],at(DEMO_DAY,'09:34:55').isoformat())
        self.assertFalse(any(x[0]=='price' and x[2]['frequency']=='1m' for x in self.client.calls))
        report = run_engines(data,self.cutoff,self.cfg,provider.anchors,store=self.store)
        self.assertEqual({c['code'] for c in report['engines']['B']},{'600519.SH'})
        self.assertTrue(report['engines']['B'][0]['triggered'])
        enrich_report(provider,report,self.cutoff,{s['code']:s for s in data['stocks']})
        minute = [x for x in self.client.calls if x[0]=='price' and x[2]['frequency']=='1m']
        self.assertEqual([x[1] for x in minute],[['600519.XSHG'],['600519.XSHG']])
        self.assertTrue(all(x[2]['time_slice'] == ('09:31','09:35') for x in minute))
        self.assertEqual(report['engines']['B'][0]['features']['volume_ratio_0933'],1.)
        self.assertIn('消费样本',report['engines']['B'][0]['concepts'])
        folder = preview(self.store.save_report(report),self.cfg,self.store)
        self.assertIn('A1+', (folder/'B.html').read_text())
        self.assertIn('严重异动', (folder/'A.txt').read_text())

    def test_undated_quotes_rejected_not_fabricated(self):
        self.client.bad_timestamp=True
        data=self.provider.snapshot(self.cutoff)
        self.assertFalse(data['indexes']['000002.SH'].get('timestamp'))
        with self.assertRaises(DataError):
            run_engines(data,self.cutoff,self.cfg)

    def test_probe_ready_and_pending_or_uninstalled(self):
        mock_probe = self.provider.probe()
        self.assertEqual(mock_probe['status'],'ready')
        self.assertFalse(mock_probe['live_verified'])
        with patch.dict(os.environ,{},clear=True):
            p = create(self.cfg,self.store)
            with patch('ashare_monitor.providers.rqsdk.find_spec',return_value=object()):
                self.assertEqual(p.probe()['status'],'pending_authorization')
            with patch('ashare_monitor.providers.rqsdk.find_spec',return_value=None):
                self.assertEqual(p.probe()['status'],'package_not_installed')
            with self.assertRaisesRegex(DataError,'尚未配置授权凭据'):
                p.calendar(DEMO_DAY)

    def test_init_failure_redacts_secret(self):
        with patch.dict(os.environ,{'RQDATAC_URI':'rqdata://private-secret'},clear=True), \
                patch('ashare_monitor.providers.rqsdk.import_module') as load:
            load.return_value.init.side_effect=RuntimeError('private-secret')
            with self.assertRaises(DataError) as error:
                RqsdkProvider(self.cfg,self.store)._connect()
            self.assertNotIn('private-secret',str(error.exception))

    def test_symbol_and_index_normalization_preserves_stock_index_namespace(self):
        self.assertEqual(to_standard_code('sh600519'),'600519.SH')
        self.assertEqual(to_standard_code('600519.XSHG'),'600519.SH')
        self.assertEqual(to_rq_code('000001.SZ'),'000001.XSHE')
        data=normalize_snapshot_schema(dict(indexes={'000002.XSHG':{'last':1000.,'prev_close':999.}},
            stocks=[{'code':'000002.XSHE','daily':[{'trade_date':'20261126','prev_close':10.}]}]))
        self.assertEqual(data['indexes']['000002.SH']['pre_close'],999.)
        self.assertEqual(data['stocks'][0]['code'],'000002.SZ')
        self.assertEqual(data['stocks'][0]['daily'][0]['date'],PREVIOUS)

    def test_premarket_shares_carry_forward_and_shenwan_index_name(self):
        self.client.get_shares = lambda ids, **opts: [
            dict(order_book_id=c, date=PREVIOUS, circulation_a=88_000_000) for c in ids]
        self.client.shenwan_instrument_industry = lambda ids, **opts: [
            dict(order_book_id='600519.XSHG', index_name='食品饮料')]
        with patch('ashare_monitor.providers.rqsdk.now', return_value=at(DEMO_DAY, '09:20:00')):
            prepared = self.provider.prepare(DEMO_DAY)
        by_code = {s['code']: s for s in prepared['stocks']}
        self.assertEqual(by_code['600519.SH']['free_float_shares'], 88_000_000)
        self.assertEqual(by_code['600519.SH']['industry'], '食品饮料')


    @unittest.skipIf(pd is None, 'optional SDK DataFrame fixtures require pandas')
    def test_sdk_dataframe_shapes_and_point_in_time_concept_mapping(self):
        cid = '600519.XSHG'
        day = pd.Timestamp(DEMO_DAY)
        future = day + pd.Timedelta(days=1)
        industry = pd.DataFrame({'first_industry_code': ['51'], 'first_industry_name': ['食品饮料']},
                                index=pd.Index([cid], name='order_book_id'))
        concepts = pd.DataFrame({'concept': ['已纳入', '当日纳入', '未来才纳入', '无日期', '已纳入']},
            index=pd.MultiIndex.from_tuples([(cid, PREVIOUS), (cid, DEMO_DAY), (cid, future.date().isoformat()),
                                            (cid, '0000-00-00'), (cid, DEMO_DAY)],
                                           names=['order_book_id', 'inclusion_date']))
        self.client.get_stock_concept = lambda ids: concepts
        flags = pd.DataFrame({cid: [True, False]}, index=pd.DatetimeIndex([PREVIOUS, DEMO_DAY], name='date'))
        self.assertEqual(_flags(flags, [cid]), {(cid, PREVIOUS): True, (cid, DEMO_DAY): False})
        self.client.get_shares = lambda ids, **opts: pd.DataFrame({'circulation_a': [88_000_000]},
            index=pd.MultiIndex.from_tuples([(cid, pd.Timestamp(PREVIOUS))], names=['order_book_id', 'date']))
        price = self.client.get_price
        def prices(ids, **opts):
            rows = price(ids, **opts)
            if opts['frequency'] == '1m':
                return pd.DataFrame(rows).set_index(['order_book_id', 'datetime'])
            return rows
        self.client.get_price = prices
        with patch.object(self.client, 'get_instrument_industry', create=True, return_value=industry) as get, \
                patch('ashare_monitor.providers.rqsdk.now', return_value=at(DEMO_DAY, '09:25:00')):
            prepared = self.provider.prepare(DEMO_DAY)
            get.assert_called_once_with(['600519.XSHG','000001.XSHE','002001.XSHE'], source='citics_2019', level=1, date=DEMO_DAY)
            stock = next(s for s in prepared['stocks'] if s['code'] == '600519.SH')
            self.assertEqual(stock['free_float_shares'], 88_000_000)
            self.assertEqual(stock['industry'], '食品饮料')
        result = self.provider.enrich_candidates(DEMO_DAY, ['600519.SH'], at(DEMO_DAY, '09:33:15'))['600519.SH']
        self.assertCountEqual(result['concepts'], ['已纳入','当日纳入'])
        self.assertEqual(len(result['minutes']), 8)
        self.assertEqual(result['minutes'][5]['start'], at(DEMO_DAY, '09:30:00').isoformat())
        self.assertEqual(result['minutes'][-1]['end'], at(DEMO_DAY, '09:33:00').isoformat())

    def test_tick_objects_use_vendor_time_and_receive_time(self):
        valid = SimpleNamespace(order_book_id='600519.XSHG', datetime=at(DEMO_DAY, '09:34:55').replace(tzinfo=None),
                               last=11., prev_close=10., limit_up=11., limit_down=9., high=11., low=10.,
                               volume=42, total_turnover=450.)
        late = SimpleNamespace(**dict(vars(valid), order_book_id='002001.XSHE', datetime=at(DEMO_DAY, '09:35:01')))
        old = SimpleNamespace(**dict(vars(valid), order_book_id='000001.XSHE', datetime=at(PREVIOUS, '15:00:00')))
        with patch.object(self.client, 'current_snapshot', return_value=[valid,late,old]) as snap:
            ids = [tick.order_book_id for tick in (valid,late,old)]
            quotes, received = self.provider._quotes(ids, at(DEMO_DAY, '09:34:53'), live=True)
            snap.assert_called_once_with(ids)
        self.assertEqual(received,self.cutoff)
        self.assertEqual(quotes, {'600519.SH': dict(price=11., pre_close=10., upper_limit=11., lower_limit=9.,
            high=11., low=10., volume=42, amount=450., timestamp=at(DEMO_DAY, '09:34:55').isoformat(),
            available_at=self.cutoff.isoformat())})

    def test_after_close_preparation_uses_prior_close_and_labels_reconstruction(self):
        cid = '600519.XSHG'
        self.client.is_suspended = lambda ids, **opts: [dict(order_book_id=cid,date=PREVIOUS,value=True)]
        price = self.client.get_price
        self.client.get_price = lambda ids, **opts: [r for r in price(ids, **opts)
            if not (r.get('order_book_id') == cid and r.get('date') == PREVIOUS)]
        instruments = self.client.all_instruments
        def metadata(**opts):
            rows = instruments(**opts)
            rows[0].update(status='Active', de_listed_date='0000-00-00')
            rows[2].update(status='Active', listed_date='0000-00-00', special_type='StarST')
            return rows
        self.client.all_instruments = metadata
        with patch('ashare_monitor.providers.rqsdk.now', return_value=at(DEMO_DAY, '22:00:00')), \
                patch.object(self.client, 'current_snapshot', side_effect=AssertionError) as snapshot:
            data = self.provider.prepare(DEMO_DAY)
            anchors, brief = make_brief(self.provider, self.store, self.cfg, DEMO_DAY, prepared=data)
            snapshot.assert_not_called()
        stocks = {s['code']:s for s in data['stocks']}
        self.assertEqual(stocks['600519.SH']['quote']['pre_close'], 10.)
        self.assertFalse(stocks['600519.SH']['delisted'])
        self.assertIsNone(stocks['002001.SZ']['listing_date'])
        self.assertTrue(stocks['002001.SZ']['st'])
        self.assertFalse(anchors.stocks)
        self.assertEqual(brief['universe'],1)
        self.assertEqual(brief['reconstructed_at'],at(DEMO_DAY, '22:00:00').isoformat())
        _, html = write_brief(brief,self.cfg['reports_dir'])
        self.assertIn('事后重建',html.read_text())

    def test_probe_checks_live_calls_and_exposes_only_quota_fields(self):
        synthetic = uuid.uuid4().hex
        client = self.client
        client.init = lambda *a, **kw: None
        client.user = SimpleNamespace(get_quota=lambda: dict(bytes_limit=2**30, bytes_used=123,
            remaining_days=30, license_type='TRIAL', license=synthetic))
        client.is_suspended = lambda ids, **opts: [dict(order_book_id=ids[0],date=opts['end_date'],value=False)]
        with patch.dict(os.environ, {'RQDATAC_LICENSE':synthetic}, clear=True), \
                patch('ashare_monitor.providers.rqsdk.find_spec', return_value=object()), \
                patch('ashare_monitor.providers.rqsdk.import_module', return_value=client):
            provider = RqsdkProvider(self.cfg,self.store)
            probe = provider.probe()
            self.assertEqual(probe['status'],'ready')
            self.assertTrue(probe['live_verified'])
            self.assertEqual(probe['quota'],dict(bytes_limit=2**30,bytes_used=123,remaining_days=30,license_type='TRIAL'))
            self.assertNotIn(synthetic,json.dumps(probe))
            with patch.object(client,'current_snapshot',side_effect=RuntimeError(synthetic)):
                self.assertFalse(provider.probe()['live_verified'])
                with self.assertRaises(DataError) as failure:
                    provider._call('current_snapshot', ['600000.XSHG'])
                self.assertNotIn(synthetic,str(failure.exception))

    def test_cli_dispatches_collect_outcomes_to_rqsdk(self):
        report = self.store.save_report(dict(day=DEMO_DAY, mode='live', status='ok', provider='rqsdk',
            asof=self.cutoff.isoformat(), engines={'A':[], 'B':[dict(code='600519.SH')]}), 'frozen_0935')
        cfg_file = Path(self.cfg['data_dir']).parent/'config.json'
        cfg_file.write_text(json.dumps(self.cfg))
        with patch('ashare_monitor.cli.create',return_value=self.provider), \
                patch('ashare_monitor.cli.logging.basicConfig'), patch('ashare_monitor.cli.RotatingFileHandler'), \
                patch.object(self.provider,'collect_outcomes',wraps=self.provider.collect_outcomes) as collect, \
                redirect_stdout(io.StringIO()):
            result = main(['--config',str(cfg_file),'collect-outcomes','--report-id',report['id']])
        self.assertEqual(result,0)
        collect.assert_called_once_with(report)
        folder = Path(self.cfg['reports_dir'])/DEMO_DAY/report['id']
        self.assertEqual(json.loads((folder/'live_outcomes.json').read_text())['stocks'][0]['code'],'600519.SH')
        self.assertEqual(len(json.loads((folder/'evaluation.json').read_text())['pending']),1)
