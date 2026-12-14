import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ashare_monitor.common import DataError
from ashare_monitor.official_notices import (fetch_official_day, parse_sse_daily, parse_sse_severe,
    parse_szse_daily, reconcile_day, sync_notices_to_store, OfficialNotice, SZ_HEADS)
from ashare_monitor.storage import Store

CACHE = Path(__file__).resolve().parents[1] / 'reports/formula-verification-202610/cache'


class OfficialNotices(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(temp.name)
        self.addCleanup(self.store.close)

    def test_daily_roster_and_detail_cross_checks(self):
        sse = ['六、非S证券连续三个交易日内涨幅偏离值', '1、A股',
               '(1) 600825 测试 21.02% 10.8-10.9', '证券代码：600825',
               '七、非S证券连续三个交易日内跌幅偏离值','1、A股',
               '十、日均换手率比值达到30倍','1、A股']
        notice, = parse_sse_daily('2026-10-09',sse)
        self.assertEqual((notice.code,notice.rule,notice.start,notice.pct),('600825.SH','A1+','2026-10-08',21.02))
        with self.assertRaises(DataError):
            parse_sse_daily('2026-10-09',[line for line in sse if not line.startswith('证券代码')])
        lines = ['000001 测试 其他异常波动', '详细信息']
        for title, rule in SZ_HEADS.items():
            lines.append(title+'：' if title.startswith('其他') and rule=='A3' else title+'：无')
            if title.startswith('其他') and rule=='A3':
                lines.append('测试（代码：000001）')
        notice, = parse_szse_daily('2026-10-09','\n'.join(lines))
        self.assertEqual(notice.key(),('2026-10-09','000001.SZ','A3'))
        self.store.save_official_notices([notice])
        self.assertEqual(reconcile_day(self.store,'2026-10-09',[])['catch_all_notices'][0]['rule'],'A3')

    def test_severe_api_fixture(self):
        rows = [{'refType':'Z5','secType':'A','secCode':'600825','secAbbr':'新华传媒', 'secIndct':'103.12',
                 'unnormalStart':'2026-09-21','unnormalEnd':'2026-10-08'}]
        self.assertEqual(parse_sse_severe('2026-10-08',rows*2)[0].key(),('2026-10-08','600825.SH','S2+'))
        rows[0]['refType']='Z999'
        with self.assertRaises(DataError):
            parse_sse_severe('2026-10-08',rows)

    @unittest.skipUnless((CACHE/'sse-20261008.json').is_file(),'verified exchange cache unavailable')
    def test_real_offline_parsers_and_independent_state(self):
        d8,d9='2026-10-08','2026-10-09'
        first = json.loads((CACHE/'sse-20261009.json').read_bytes())
        self.assertIn(('600825.SH','A1+'),[(n.code,n.rule) for n in parse_sse_daily(d9,first['fileContents'])])
        second = (CACHE/'szse-20261009.txt').read_bytes().decode('gb18030')
        self.assertTrue(all(n.code.endswith('.SZ') for n in parse_szse_daily(d9,second)))
        earlier = ['2026-09-21','2026-09-22','2026-09-23','2026-09-24','2026-09-25','2026-09-28','2026-09-29','2026-09-30']
        # 09-25 is a closed session in the verified calendar; use only dates with official files.
        prior = [d for d in earlier if (CACHE/('sse-'+d.replace('-','')+'.json')).exists()]
        with patch('ashare_monitor.official_notices.urlopen') as network:
            sync_notices_to_store(self.store,prior+[d8],CACHE,True)
            a = self.store.get_anomaly_states(['600825.SH'])['600825.SH']
            self.assertEqual(a['sev_reset_day'],d9)
            self.assertLess(a['ord_reset_day'],d9)
            self.assertEqual(len(a['a1_plus_days']),3)
            sync_notices_to_store(self.store,[d9],CACHE,True)
            # Older/repeated imports do not rewind or duplicate the reset queues.
            sync_notices_to_store(self.store,[d8],CACHE,True)
            a = self.store.get_anomaly_states(['600825.SH'])['600825.SH']
            self.assertEqual(a['sev_reset_day'],d9)
            self.assertEqual(a['ord_reset_day'],'2026-10-12')
            self.assertEqual(a['s1_reset_day'],'2026-10-12')
            self.assertEqual(a['a1_plus_days'],[])
            self.assertEqual(self.store.official_notice_status()['latest_date'],d9)
            network.assert_not_called()
        recon = reconcile_day(self.store,d9,[{'code':'600825.SH','rule':'A1+'},('600825.SH','S1+'),('600825.SH','S3-')])
        self.assertEqual(recon['tp'],2)
        self.assertEqual(recon['extra'],[('600825.SH','S3-')])
        self.assertGreater(recon['fn'],0)

    def test_sync_rebuilds_separate_s2_and_s3_floors(self):
        code = '600664.SH'
        dates = ['2026-07-22', '2026-07-23', '2026-07-24', '2026-07-27']
        notices = {day: [OfficialNotice(day, code, rule, '测试', dates[0], day, None, 'fixture', '')]
                   for day, rule in zip(dates[1:3], ('S2+', 'S1+'))}
        self.store.save_anomaly_state(dict(code=code, sev_reset_day=dates[2]))
        with patch('ashare_monitor.official_notices.fetch_official_day', side_effect=lambda d, *_: notices[d]):
            sync_notices_to_store(self.store, dates[1:2], offline=True, trading_dates=dates)
            state = self.store.get_anomaly_states()[code]
            self.assertEqual((state['sev_reset_day'], state['s3_reset_day']), (dates[2], ''))
            sync_notices_to_store(self.store, dates[2:3], offline=True, trading_dates=dates)
        state = self.store.get_anomaly_states()[code]
        self.assertEqual((state['sev_reset_day'], state['s1_reset_day'], state['s3_reset_day']),
                         (dates[2], dates[3], dates[3]))

    def test_prepare_anchors_replays_legacy_state_only_with_prior_notices(self):
        from ashare_monitor.common import at
        from ashare_monitor.engine import prepare_anchors
        from ashare_monitor.providers.demo import DEMO_DAY, demo_snapshot

        snap = demo_snapshot()
        snap['mode'] = 'live'
        code, previous = '600664.SH', snap['trading_dates'][-2]
        stock = dict(snap['stocks'][9], code=code, exchange='SH')
        snap['stocks'] = [stock]
        legacy = dict(code=code, sev_reset_day=DEMO_DAY)
        self.store.save_anomaly_state(legacy)

        def anchored():
            return prepare_anchors(snap, DEMO_DAY, at(DEMO_DAY, '09:30:00'), self.store).stocks[code]

        # No verified sessions: ignore even an externally seeded floor.
        self.assertEqual(len(anchored().s3_anchors), 30)
        # Thirty verified empty sessions permit the legacy fallback.
        with self.store.db:
            self.store.db.executemany('INSERT OR IGNORE INTO official_notice_days VALUES (?,0)',
                                      [(d,) for d in snap['trading_dates'][-31:-1]])
        self.assertEqual([w.start_day for w in anchored().s3_anchors], [DEMO_DAY])
        # The immediately preceding session is verified, so the old fast path
        # would reuse its persisted S2/S3 floor and miss the cross-S2 window.
        notice = OfficialNotice(previous, code, 'S2+', '测试', snap['trading_dates'][-11], previous,
                                101., 'fixture', '')
        with patch('ashare_monitor.official_notices.fetch_official_day', return_value=[notice]):
            sync_notices_to_store(self.store, [previous], offline=True, trading_dates=snap['trading_dates'])
        self.store.save_anomaly_state(legacy)
        result = anchored()
        self.assertEqual([w.start_day for w in result.s2_anchors], [DEMO_DAY])
        self.assertEqual(len(result.s3_anchors), 30)
        self.assertIn(previous, [w.start_day for w in result.s3_anchors])
        self.assertEqual(self.store.get_anomaly_states()[code], legacy)  # Read path does not rewrite the DB.

        # A complete verified window permits reuse of a non-legacy floor.
        self.store.save_anomaly_state(dict(legacy, s3_reset_day=''))
        with patch.object(self.store, 'get_official_notices', wraps=self.store.get_official_notices) as load:
            self.assertEqual(len(anchored().s3_anchors), 30)
            load.assert_not_called()

    def test_source_failure_is_atomic(self):
        with tempfile.TemporaryDirectory() as folder, patch('ashare_monitor.official_notices.urlopen') as network:
            with self.assertRaisesRegex(DataError,'缓存'):
                sync_notices_to_store(self.store,['2026-10-08'],folder,True)
            self.assertEqual(self.store.get_official_notices(),[])
            self.assertEqual(self.store.official_notice_status()['synced_days'],0)
            network.assert_not_called()

    def test_wrong_date_cache_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder)/'sse-20261008.json').write_text('{"dateTx":"2026-10-09","fileContents":["错误日期"]}')
            with self.assertRaises(DataError):
                fetch_official_day('2026-10-08',folder,True)

    def test_unsynced_gap_days_still_replay_after_earlier_official_sync(self):
        from ashare_monitor.anomaly import AnomalyState
        from ashare_monitor.common import at
        from ashare_monitor.engine import prepare_anchors
        from ashare_monitor.providers.demo import DEMO_DAY, demo_snapshot
        snap = demo_snapshot()
        snap['mode'] = 'live'
        dates = snap['trading_dates']
        d_synced, d_gap = dates[-4], dates[-2]
        stock = snap['stocks'][9]
        stock['code'] = '600825.SH'
        stock['exchange'] = 'SH'
        stock.pop('anomaly_state', None)
        for row in stock['daily']:
            if row['date'] in (dates[-3], d_gap):
                row.update(close=11.0, pre_close=10.0)
        snap['stocks'] = [stock]
        # Sync an older official notice day (d_synced), leaving d_gap unsynced before DEMO_DAY.
        with self.store.db:
            self.store.db.execute("INSERT OR REPLACE INTO official_notice_days VALUES (?,?)", (d_synced, 1))
        self.store.save_official_notices([dict(day=d_synced, code='600825.SH', rule='A1+', name='测试',
            start=d_synced, end=d_synced, pct=20.5, source='fixture', excerpt='', top_line='')])
        self.store.save_anomaly_state(AnomalyState('600825.SH', ord_reset_day=dates[-3], a1_plus_days=[(d_synced, d_synced)]))
        anchors = prepare_anchors(snap, DEMO_DAY, at(DEMO_DAY, '09:30:00'), self.store)
        # Because d_gap (= PREVIOUS = dates[-2]) was unsynced, prepare_anchors replays d_gap (+21% A1+),
        # resetting ord_reset_day to dates[-1] (= DEMO_DAY) so only today's 1-day anchor remains!
        self.assertEqual([w.start_day for w in anchors.stocks['600825.SH'].a1_anchors], [DEMO_DAY])
        self.assertEqual(len(anchors.stocks['600825.SH'].s1_plus_prior), 2)


    def test_cross_year_notice_successor(self):
        last, successor = '2026-12-31', '2027-01-04'
        notice = OfficialNotice(last, '600825.SH', 'A1+', '测试', last, last, 21., 'fixture', '')
        record = dict(sources=['fixture'], verified_at=last, valid_from='2027-01-01', valid_until='2027-12-31',
                      closures=[['2027-01-01', '2027-01-03']], previous_year_last_session=last)
        with patch('ashare_monitor.official_notices.fetch_official_day', return_value=[notice]):
            with patch('ashare_monitor.calendar.read_json', side_effect=lambda path:
                       record if '2027' in path.name else json.loads(path.read_text())):
                sync_notices_to_store(self.store, [last], offline=True)
            self.assertEqual(self.store.get_anomaly_states()['600825.SH']['ord_reset_day'], successor)
            sync_notices_to_store(self.store, [last], offline=True, trading_dates=[last, '2027-01-05'])
            self.assertEqual(self.store.get_anomaly_states()['600825.SH']['ord_reset_day'], '2027-01-05')

    def test_middle_gap_replays_even_when_previous_verified(self):
        from ashare_monitor.common import at
        from ashare_monitor.engine import prepare_anchors
        from ashare_monitor.providers.demo import DEMO_DAY, demo_snapshot
        snap = demo_snapshot()
        snap['mode'] = 'live'
        dates = snap['trading_dates']
        gap, previous = dates[-3:-1]
        stock = dict(snap['stocks'][9], code='600825.SH', exchange='SH')
        snap['stocks'] = [stock]
        for row in stock['daily']:
            if row['date'] in (dates[-4], gap, previous):
                row.update(close=11., pre_close=10.)
        with self.store.db:
            self.store.db.executemany('INSERT INTO official_notice_days VALUES (?,0)',
                                      [(d,) for d in dates[-31:-1] if d != gap])
        self.store.save_anomaly_state(dict(code=stock['code'], ord_reset_day=DEMO_DAY, s3_reset_day=''))
        a = prepare_anchors(snap, DEMO_DAY, at(DEMO_DAY, '09:30:00'), self.store).stocks[stock['code']]
        self.assertEqual([d for d, _ in a.s1_plus_prior], [gap])
        self.assertEqual([w.start_day for w in a.a1_anchors], [DEMO_DAY, previous])
