from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from ashare_monitor.common import DataError, at
from ashare_monitor.monster_db import BSE_NOTE, MonsterDB
from ashare_monitor.surge_demo import QuotaGuard, RqLiveWsClient, SurgeMonitorRunner, load_sanbanzu_pool
from ashare_monitor.surge_factors import (INDEX_NAMES, LI_FIELDS, SH_INDEX, IndexReversalFactor,
    KeyTimeWindowFactor, MarketTickContext, ProfessorLiFactorSlot, QuoteTick, Speed3sSurgeFactor,
    TriggerSignal, load_factor_plugin, resolve_tick_price)
from ashare_monitor.surge_history import backfill_ledger, fetch_replay
from ashare_monitor.surge_mailer import SurgeAlertDispatcher, millis, read_ledger
from ashare_monitor.surge_rq import SNAPSHOT_FIELDS, quote_from_row
from ashare_monitor.providers.rqsdk import _records
from ashare_monitor.surge_ws import WsQuotaExceeded

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / 'data/monster_dual_layer_db.json'
DAY = '2026-12-11'
HUAWEI = '000158.XSHE'


def tick(clock, price=10, *, code=HUAWEI, last_close=10, amount=100, volume=100, limit=11, day=DAY):
    return QuoteTick(code, at(day, clock), price, last_close, amount, volume, limit)


def context(quote, previous=None, frame=None):
    return MarketTickContext(frame or quote.tick_time, quote.tick_time, {quote.code: quote},
                             {quote.code: previous} if previous else {})


class TestMonsterDB(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db = MonsterDB(DB)

    def test_curated_aliases_and_beijing_observation(self):
        db = self.db
        for alias in ('000158', '000158.SZ', '000158.XSHE'):
            m = db.match_stock(alias, {'000062.XSHE': {'price': 19, 'gain_pct': 2.2, 'speed_pct': 0.4}})
            self.assertEqual(m.layer, 'L1_CURATED')
            self.assertEqual(m.sector, '华为昇腾 / 鸿蒙')
            self.assertEqual(m.v4_tier, 'S级')
            self.assertTrue(m.v4_role and m.v4_sub and m.watch_note and m.v4_related)
            self.assertEqual(next(p for p in m.peers if p['code'] == '000062')['gain_pct'], 2.2)
            self.assertEqual(next(p for p in m.peers if p['code'] == '920799')['note'], BSE_NOTE)
        self.assertEqual(db.match_stock('920799.XBSE').note, BSE_NOTE)
        self.assertEqual(len(db.rq_watchlist('v4')), 425)
        self.assertEqual(len(db.rq_watchlist('v4_s')), 145)
        self.assertFalse(any(c.startswith('920799.') for c in db.rq_watchlist('v4_s')))
        all_ids = db.rq_watchlist('all', ['920799.BJ', '920799.XBSE', '920799', SH_INDEX, '000001.SH'])
        self.assertEqual(len(all_ids), 5026)
        self.assertTrue(all(c.endswith(('.XSHG', '.XSHE')) for c in all_ids))
        self.assertFalse(any(c.startswith('920799.') for c in all_ids))
        self.assertIsNone(db.match_stock('000158.SH'))

    def test_machine_industry_concept_and_full_coverage(self):
        db = self.db
        fallback, industry = next((db.normalize(c), s['sws_l2']) for c, s in db.stock_index.items()
                                  if s['layer'] == 'L2_MACHINE' and set(s['concepts']).intersection(db.concepts))
        self.assertEqual(db.match_stock(fallback).source, '申万二级')
        # Every machine stock has an industry in the current file; simulate a missing mapping.
        subset = {name: board for name, board in db.industries.items() if name != industry}
        with patch.object(db, 'industries', subset):
            m = db.match_stock(fallback)
        self.assertEqual(m.source, '核心概念')
        self.assertEqual(m.layer, 'L2_MACHINE')
        self.assertTrue(m.peers)
        self.assertTrue(all(db.match_stock(c, max_peers=0).source != '未覆盖' for c in db.stock_index))

    def test_resonance_deduplicates_and_keeps_bse(self):
        a, b = self.db.match_stock(HUAWEI), self.db.match_stock('000062.SZ')
        cards = self.db.aggregate_resonance([a, b, a])
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]['triggers'], ['000062.XSHE', HUAWEI])
        self.assertTrue(any(p['note'] == BSE_NOTE for p in cards[0]['peers']))
        self.assertTrue(set(cards[0]['triggers']).isdisjoint(p['obid'] for p in cards[0]['peers']))

    def test_l2_concept_resonance_across_industries(self):
        groups = {}
        pair = None
        for code, stock in self.db.stock_index.items():
            if stock['layer'] != 'L2_MACHINE':
                continue
            for concept in set(stock['concepts']).intersection(self.db.concepts):
                other = groups.setdefault(concept, (stock['sws_l2'], code))
                if other[0] != stock['sws_l2']:
                    pair = (concept, code, other[1])
                    break
            if pair:
                break
        self.assertIsNotNone(pair)
        concept, a, b = pair
        cards = self.db.aggregate_resonance([self.db.match_stock(a), self.db.match_stock(b)])
        hint = next(c for c in cards if c['source'] == '核心概念' and c['sector'] == concept)
        self.assertEqual(hint['triggers'], sorted([self.db.normalize(a), self.db.normalize(b)]))
        self.assertTrue(hint['peers'])


class TestFactors(unittest.TestCase):
    def test_speed_start_price_and_threshold(self):
        factor = Speed3sSurgeFactor()
        current = tick('09:31:03', 12.1)
        ranked = factor.measure(current, tick('09:31:00', 11))
        self.assertAlmostEqual(ranked.speed_pct, 10)
        self.assertAlmostEqual(ranked.tick.gain_pct, 21)
        for invalid in (0, -1):
            self.assertIsNone(factor.measure(current, tick('09:31:00', invalid)))
        # 0.12 / 10.25 falls below the default 1.2% trigger.
        self.assertEqual(factor.evaluate(context(tick('09:31:03', 10.37), tick('09:31:00', 10.25))), [])

    def test_speed_and_minima(self):
        a, b = tick('09:31:00', 10.25, amount=120), tick('09:31:03', 10.38, amount=410)
        ctx = context(b, a)
        signals = Speed3sSurgeFactor().evaluate(ctx)
        ranked = ctx.rankings[0]
        self.assertAlmostEqual(ranked.speed_pct, .13/10.25*100)
        self.assertAlmostEqual(ranked.speed_per_sec, .13/10.25*100/3)
        self.assertAlmostEqual(ranked.tick.gain_pct, 3.8)
        self.assertEqual(ranked.delta_amount, 290)
        self.assertEqual(signals[0].codes, (HUAWEI,))
        self.assertEqual(Speed3sSurgeFactor(min_gain_pct=4).evaluate(ctx), [])
        self.assertEqual(Speed3sSurgeFactor(min_amount_delta=300).evaluate(ctx), [])
        self.assertIsNone(Speed3sSurgeFactor().measure(b, tick('09:30:50', 10.25)))
        self.assertIsNone(Speed3sSurgeFactor().measure(b, b))

    def test_virtual_and_official_auction(self):
        raw = dict(order_book_id=HUAWEI, last=10, open=0, prev_close=10, volume=0,
                   total_turnover=0, a1=10.25, b1=10.25, a1_v=8000, b1_v=8000)
        self.assertEqual(resolve_tick_price(raw, '09:15:00'), (10.25, True, 8000))
        self.assertEqual(resolve_tick_price(raw | {'a1': 11}, '09:24:59'), (10, False, None))
        self.assertEqual(resolve_tick_price(raw, '09:25:00'), (10, False, None))
        arrays = dict(raw, a1=None, b1=None, a1_v=None, ask=[10.25], bid=[10.25], ask_vol=[8000])
        a = quote_from_row(dict(arrays, datetime=at(DAY, '09:24:59')))
        tick_obj = SimpleNamespace(order_book_id=HUAWEI, datetime=at(DAY, '09:24:59'), last=10, prev_close=10,
                                   volume=0, total_turnover=0, limit_up=11, asks=[10.25, 0], bids=[10.25, 0],
                                   ask_vols=[8000, 0], bid_vols=[8000, 0])
        a_obj = quote_from_row(_records(tick_obj, SNAPSHOT_FIELDS)[0])
        self.assertEqual((a_obj.price, a_obj.is_virtual_auction, a_obj.virtual_volume), (10.25, True, 8000))
        b = quote_from_row(dict(raw, datetime=at(DAY, '09:25:02'), last=10.5, open=10.5, volume=5000,
                                total_turnover=52500))
        self.assertEqual((a.price, a.is_virtual_auction, a.virtual_volume), (10.25, True, 8000))
        self.assertEqual((b.price, b.is_virtual_auction, b.virtual_volume), (10.5, False, None))
        self.assertEqual(Speed3sSurgeFactor().evaluate(context(b, a)), [])
        ctx = context(b, a)
        self.assertTrue(Speed3sSurgeFactor(allow_auction=True).evaluate(ctx))
        self.assertAlmostEqual(ctx.rankings[0].speed_pct, .25/10.25*100)
        self.assertIsNone(ctx.rankings[0].delta_amount)

    def test_seal_requires_matching_bid_and_phase_is_preserved(self):
        row = dict(order_book_id=HUAWEI, datetime=at(DAY, '09:32:00'), last=11, prev_close=10,
                   limit_up=11, b1=10.99, b1_v=3000, trading_phase_code='H0')
        quote = quote_from_row(_records(SimpleNamespace(**row), SNAPSHOT_FIELDS)[0])
        self.assertEqual(quote.trading_phase_code, 'H0')
        self.assertIsNone(quote.seal_amount)
        self.assertEqual(quote_from_row(dict(row, b1=11)).seal_amount, 33000)
        self.assertIsNone(quote_from_row(dict(row, b1=11, last=10.99)).seal_amount)

    def test_speed_label_uses_actual_interval(self):
        factor = Speed3sSurgeFactor()
        for seconds, label in [(3, '3秒急拉启动'), (4, '3秒急拉启动'), (5, '短窗急拉启动'), (6, '短窗急拉启动')]:
            signal = factor.evaluate(context(tick(f'09:31:0{seconds}', 10.2), tick('09:31:00')))
            self.assertEqual(signal[0].label, label)

    def test_index_long_gap_disarms_morning_reversal(self):
        for start, after, confirm in [('11:30:00', '13:00:00', '13:00:03'),
                                      ('10:15:00', '10:15:07', '10:15:10')]:
            factor = IndexReversalFactor()
            factor.evaluate(context(tick(start, 9.9, code=SH_INDEX)))
            self.assertTrue(factor.armed)
            self.assertFalse(factor.evaluate(context(tick(after, 10.1, code=SH_INDEX))))
            self.assertFalse(factor.armed)
            self.assertFalse(factor.evaluate(context(tick(confirm, 10.1, code=SH_INDEX))))

    def test_unchanged_limit_filtered_but_first_touch_retained(self):
        f = Speed3sSurgeFactor()
        b = tick('09:31:03', 11)
        ctx = context(b, tick('09:31:00', 11))
        self.assertEqual(f.evaluate(ctx), [])
        self.assertEqual(ctx.rankings, [])
        self.assertTrue(f.evaluate(context(b, tick('09:31:00', 10.8))))

    def test_three_key_windows_once_per_day_and_actual_auction(self):
        f = KeyTimeWindowFactor()
        self.assertFalse(f.evaluate(context(tick('09:25:00', volume=0), frame=at(DAY, '09:25:02'))))
        m = f.evaluate(context(tick('09:25:00'), frame=at(DAY, '09:25:02')))
        self.assertEqual([s.window for s in m], ['09:25'])
        self.assertFalse(f.evaluate(context(tick('09:25:03'))))
        for clock, label, repeated in [('13:00:00', '13:00', '13:00:03'), ('14:30:00', '14:30', '14:31:00')]:
            self.assertEqual([s.window for s in f.evaluate(context(tick(clock)))], [label])
            self.assertFalse(f.evaluate(context(tick(repeated))))
        self.assertTrue(f.evaluate(context(tick('13:00:00', day='2026-12-14'))))

    def test_index_confirmation_and_no_duplicate_ticks(self):
        f = IndexReversalFactor(confirm_ticks=2)
        def push(clock, price):
            return f.evaluate(context(tick(clock, price, code='000001.SH', last_close=100)))
        self.assertFalse(push('10:15:02', 99.9))
        self.assertFalse(push('10:15:05', 100.03))
        self.assertFalse(push('10:15:05', 100.03))
        self.assertEqual(push('10:15:08', 100.04)[0].label, '上证由跌转涨')
        self.assertFalse(push('10:15:11', 100.05))

    def test_index_short_window_spike_without_cross(self):
        f = IndexReversalFactor(short_seconds=30, short_rise_pct=.18)
        for n in range(10):
            q = tick(f'10:00:{n * 3:02d}', 100.01, code=SH_INDEX, last_close=100)
            self.assertFalse(f.evaluate(context(q)))
        q = tick('10:00:30', 100.20, code=SH_INDEX, last_close=100)
        self.assertIn('30秒急拉', f.evaluate(context(q))[0].label)
        self.assertFalse(f.evaluate(context(tick('10:00:33', 100.20, code=SH_INDEX, last_close=100))))


class FixtureProfessorFactor(ProfessorLiFactorSlot):
    description = 'Local <plugin> fixture'

    def evaluate(self, ctx):
        return [TriggerSignal(self.name, 'li_test', '<script>alert(3)</script>', (HUAWEI,), .99,
                              metrics={'limit_up_count': 8, 'turning_point_signal': True})]


class TestDelivery(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        self.cfg = {'data_dir': str(self.folder), 'reports_dir': str(self.folder), 'email': {'port': 465, 'ssl': True}}

    def test_plugin_pipeline_escaping_and_ledger(self):
        self.assertEqual(ProfessorLiFactorSlot.extension_fields, tuple(LI_FIELDS))
        f = load_factor_plugin(__name__ + ':FixtureProfessorFactor')
        with self.assertRaises(DataError):
            load_factor_plugin('invalid_spec')
        d = SurgeAlertDispatcher(self.cfg)
        r = SurgeMonitorRunner(MonsterDB(DB), d, factors=[f])
        q = tick('10:15:02')
        result = r.process([q], q.tick_time, q.tick_time, 'unit test')
        body = Path(result['html']).read_text()
        self.assertIn('&lt;script&gt;alert(3)&lt;/script&gt;', body)
        self.assertNotIn('<script>', body)
        self.assertIn('涨停家数: 8', body)
        self.assertIn('华为昇腾', body)
        self.assertIn(BSE_NOTE, body)
        self.assertIn('邮件准备', body)
        rows = read_ledger(d.path)
        self.assertEqual(rows[0]['entry_prices'], {HUAWEI: 10})
        self.assertEqual(rows[0]['outcomes'], {'5m': None, '30m': None, 'close': None})
        self.assertEqual(rows[0]['email_status'], 'preview')
        self.assertEqual(rows[0]['sent_at'], None)
        self.assertGreaterEqual(rows[0]['render_ms'], 0)

    def bundle(self, clock, code=HUAWEI, *, window=None, trigger='surge'):
        ts = millis(at(DAY, clock))
        return dict(day=DAY, mode='snapshot', source='rqdatac', tick_time=ts, detect_time=ts, received_at=ts,
                    rankings=[dict(code=code, name='<img>', price=10, gain_pct=1, speed_pct=1.2, delta_amount=1000,
                                   layer='V4', tier='S', factor_scores={'speed': 1.2}, tick_time=ts)],
                    signals=[dict(factor='speed', trigger_type=trigger, label='急拉', codes=[code], window=window)],
                    match_ms=.03, indices={SH_INDEX: {'price': 3615., 'gain_pct': .2}}, resonance=[])

    def test_cooldown_persisted_daily_cap_and_window_dedup(self):
        d = SurgeAlertDispatcher(self.cfg, max_emails_per_day=2)
        self.assertEqual(d.dispatch(self.bundle('09:30:00'))['email_status'], 'preview')
        d = SurgeAlertDispatcher(self.cfg, max_emails_per_day=2)
        self.assertEqual(d.dispatch(self.bundle('09:30:03'))['email_status'], 'cooldown')
        self.assertEqual(d.dispatch(self.bundle('13:00:00', window='13:00', trigger='key_window'))['email_status'], 'preview')
        self.assertEqual(d.dispatch(self.bundle('13:00:06', '000062.XSHE', window='13:00', trigger='key_window'))['email_status'], 'cooldown')
        self.assertEqual(d.dispatch(self.bundle('13:04:00'))['email_status'], 'daily_limit')
        self.assertEqual(len(list((self.folder / 'surge_demo' / DAY).glob('*.html'))), 2)
        self.assertEqual(len(read_ledger(d.path)), 5)

    def test_mock_smtp_ssl_and_starttls_only_opt_in(self):
        env = {'SMTP_HOST': 'smtp.invalid', 'SMTP_PORT': '465', 'SMTP_SSL': 'true', 'SMTP_USER': 'mock',
               'SMTP_PASSWORD': os.urandom(12).hex(), 'MAIL_FROM': 'from@example.invalid', 'MAIL_TO': 'to@example.invalid'}
        with patch.dict(os.environ, env, clear=True), patch('ashare_monitor.surge_mailer.smtplib.SMTP_SSL') as ssl_smtp:
            ssl_smtp.return_value.send_message.return_value = {}
            SurgeAlertDispatcher(self.cfg).dispatch(self.bundle('09:30:00'))
            ssl_smtp.assert_not_called()
            d = SurgeAlertDispatcher(self.cfg, send_email=True)
            row = d.dispatch(self.bundle('09:30:00'))
            self.assertEqual(row['email_status'], 'sent')
            self.assertIsNotNone(row['sent_at'])
            mail = ssl_smtp.return_value.send_message.call_args.args[0]
            self.assertEqual(mail.get_body(('html',)).get_content_charset(), 'utf-8')
            ssl_smtp.return_value.login.assert_called_once_with('mock', env['SMTP_PASSWORD'])
        with patch.dict(os.environ, dict(env, SMTP_PORT='587', SMTP_SSL='false'), clear=True), patch(
                'ashare_monitor.surge_mailer.smtplib.SMTP') as starttls:
            starttls.return_value.send_message.return_value = {}
            d = SurgeAlertDispatcher(self.cfg, send_email=True)
            self.assertEqual(d.dispatch(self.bundle('09:33:00'))['email_status'], 'sent')
            starttls.return_value.starttls.assert_called_once()

    def test_partial_jsonl_and_auction_first_minute_real_outcomes(self):
        path = self.folder / 'partial.jsonl'
        rows = [dict(day=DAY, mode='golden_live', email_status=status, tick_time=millis(at(DAY, '09:25:00')),
                     entry_prices={HUAWEI: entry}, outcomes={'5m': None, '30m': None, 'close': None})
                for status, entry in [('sent', 10), ('partial', 11), ('preview', 12), ('smtp_error', 12),
                                      ('uncertain', 10), ('sending', 10), ('rejected', 10)]]
        data = [json.dumps(row) for row in rows]
        data.insert(1, '{"broken":')
        path.write_bytes(('\n'.join(data) + '\n{"x":"').encode() + b'\xe4')
        with self.assertLogs('ashare_monitor.surge_mailer', level='WARNING') as captured:
            self.assertEqual(read_ledger(path), rows)
        self.assertEqual(len(captured.output), 2)
        sdk = Mock()
        sdk.get_price.return_value = [
            dict(order_book_id=HUAWEI, datetime=at(DAY, '09:31:00'), close=10.5),
            dict(order_book_id=HUAWEI, datetime=at(DAY, '09:56:01'), close=10.5),
            dict(order_book_id=HUAWEI, datetime=at(DAY, '15:00:01'), close=10.5)]
        for expected_updates in (4, 0):
            result = backfill_ledger(path, DAY, lambda: sdk, clock=lambda: at(DAY, '15:05:00'))
            self.assertEqual(result['updated_alerts'], expected_updates)
            self.assertEqual(result['outcomes']['5m']['samples'], 4)
            self.assertEqual(result['real_outcomes']['5m'], dict(samples=2, positive=1, positive_rate=.5))
            self.assertIsNone(result['real_outcomes']['30m']['positive_rate'])
            self.assertIsNone(result['real_outcomes']['close']['positive_rate'])
        self.assertEqual(read_ledger(path)[0]['outcomes']['5m'][HUAWEI]['time'], millis(at(DAY, '09:31:00')))

    def test_minute_backfill_from_entry_not_previous_close(self):
        d = SurgeAlertDispatcher(self.cfg)
        d.dispatch(self.bundle('09:31:02'))
        def bar(clock, value):
            return dict(order_book_id=HUAWEI, datetime=at(DAY, clock), close=value)
        sdk = SimpleNamespace(get_price=Mock(return_value=[bar('09:36:00', 100), bar('09:37:00', 10.5),
                         bar('10:02:00', 9.5), bar('15:00:00', 11)]))
        result = backfill_ledger(d.path, DAY, lambda: sdk, clock=lambda: at(DAY, '15:05:00'))
        row = read_ledger(d.path)[0]
        self.assertEqual(row['outcomes']['5m'][HUAWEI]['return_pct'], 5)
        self.assertEqual(row['outcomes']['30m'][HUAWEI]['return_pct'], -5)
        self.assertEqual(row['outcomes']['close'][HUAWEI]['return_pct'], 10)
        self.assertEqual(result['outcomes']['close']['positive_rate'], 1)
        self.assertEqual(sdk.get_price.call_args.kwargs['frequency'], '1m')


class TestTransport(unittest.TestCase):
    def test_guard_retains_pending_for_35_seconds_and_atomic_debit(self):
        seconds = [0]
        guard = QuotaGuard(lambda: dict(bytes_limit=0, bytes_used=10 * 1024**2),
                           daily_budget_mb=20, safety_floor_mb=0, refresh_seconds=1, clock=lambda: seconds[0])
        guard.refresh()
        guard.record(1024**2)
        seconds[0] = 35
        guard.refresh()
        self.assertEqual(guard.available, 9 * 1024**2)
        seconds[0] = 36
        guard.refresh()
        self.assertEqual(guard.available, 10 * 1024**2)
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: guard.try_record(1024**2, reserve=2 * 1024**2), range(50)))
        self.assertEqual(sum(results), 8)
        self.assertEqual(guard.available, 2 * 1024**2)

    def test_quota_forecast_delayed_posting_degrades_then_blocks(self):
        sec = [0]
        sdk = Mock(return_value=dict(bytes_limit=500 * 1024**2, bytes_used=100 * 1024**2))
        g = QuotaGuard(sdk, daily_budget_mb=350, safety_floor_mb=150, clock=lambda: sec[0], refresh_seconds=10)
        g.require_initial_quota()
        self.assertTrue(g.allows(g.snapshot_cost(425) * 2, normal=True))
        g.record(230 * 1024**2)
        self.assertFalse(g.allows(g.snapshot_cost(425) * 2, normal=True))
        self.assertTrue(g.allows(g.snapshot_cost(2)))
        sec[0] = 10
        g.refresh()  # server still has not posted our spend
        self.assertFalse(g.allows(20 * 1024**2 + 1))
        g.degrade()
        self.assertFalse(g.allows(1, normal=True))
        sec[0] = 30
        sdk.return_value.update(bytes_used=352 * 1024**2)
        g.refresh()
        self.assertFalse(g.allows(g.snapshot_cost(0)))
        self.assertEqual(sdk.call_count, 3)

    def test_quota_fail_closed(self):
        g = QuotaGuard(Mock(side_effect=ConnectionError))
        with self.assertLogs('ashare_monitor.surge_quota', level='WARNING'), self.assertRaises(DataError):
            g.require_initial_quota()
        self.assertFalse(g.allows(1))

    def test_socketpair_ping_partial_fragment_lengths_masking_and_quota_close(self):
        client, server = socket.socketpair()
        self.addCleanup(client.close)
        self.addCleanup(server.close)
        client.settimeout(.06)
        server.settimeout(.3)
        ws = RqLiveWsClient(client)

        def server_frame(opcode, payload, fin=True):
            count = len(payload)
            field = (bytes([count]) if count < 126 else b'\x7e' + struct.pack('!H', count) if count < 65536
                     else b'\x7f' + struct.pack('!Q', count))
            return bytes([opcode | (0x80 if fin else 0)]) + field + payload

        def exact(length):
            buf = bytearray()
            while len(buf) < length:
                part = server.recv(length - len(buf))
                self.assertTrue(part)
                buf.extend(part)
            return bytes(buf)

        def client_frame():
            a, b = exact(2)
            self.assertTrue(b & 0x80)
            count = b & 127
            count = int.from_bytes(exact(2 if count == 126 else 8), 'big') if count >= 126 else count
            mask, msg = exact(4), exact(count)
            return a & 15, bytes(v ^ mask[i % 4] for i, v in enumerate(msg))

        data = server_frame(1, b'{"data":"' + b'x' * 150, fin=False)
        server.sendall(data[:3])
        with self.assertRaises(socket.timeout):
            ws.recv_json()
        server.sendall(data[3:] + server_frame(9, b'test') + server_frame(0, b'"}'))
        self.assertEqual(ws.recv_json()['data'], 'x' * 150)
        self.assertEqual(client_frame(), (10, b'test'))
        huge = json.dumps({'data': 'y' * 66000}).encode()
        with ThreadPoolExecutor(max_workers=1) as peer:
            sent = peer.submit(server.sendall, server_frame(2, huge))
            self.assertEqual(ws.recv_json()['data'], 'y' * 66000)
            sent.result()
            incoming = peer.submit(client_frame)
            ws.send_frame(2, huge)
            self.assertEqual(incoming.result(), (2, huge))
        server.sendall(server_frame(8, struct.pack('!H', 4003)))
        with self.assertRaises(WsQuotaExceeded):
            ws.recv_json()
        self.assertEqual(client_frame(), (8, struct.pack('!H', 4003)))

    def test_ws_4003_retries_degraded_then_stops(self):
        from datetime import timedelta
        start = at(DAY, '10:00:00')
        elapsed = [0]
        def clock():
            return start + timedelta(seconds=elapsed[0])
        guard = QuotaGuard(lambda: {'bytes_limit': 0, 'bytes_used': 0}, clock=lambda: elapsed[0])
        r = SurgeMonitorRunner(MonsterDB(DB), Mock(path='mock'), mode='ws', clock=clock)
        ws = Mock(wire_bytes=0)
        ws.connect.side_effect = WsQuotaExceeded(4003)
        with patch('ashare_monitor.surge_demo.RqLiveWsClient', return_value=ws), patch(
                'ashare_monitor.surge_demo.wall.sleep', side_effect=lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds)), self.assertLogs(
                    'ashare_monitor.surge_demo', level='WARNING'):
            r.ws_session(start + timedelta(minutes=1), ['000158.XSHE', '000062.XSHE'], ['000158.XSHE'], guard)
        self.assertEqual(ws.connect.call_count, 2)
        self.assertEqual(elapsed[0], 1)
        self.assertTrue(r.ws_exhausted and guard.persistent_degrade)

    def test_real_history_cache_avoids_sdk_on_second_read(self):
        def row(clock):
            return dict(order_book_id=HUAWEI, datetime=at(DAY, clock), last=10, open=10, prev_close=9.8, volume=10)
        sdk = SimpleNamespace(get_open_auction_info=Mock(return_value=[row('09:25:00')]),
                              get_live_ticks=Mock(return_value=None), get_price=Mock(return_value=[row('09:30:02')]))
        with TemporaryDirectory() as tmp:
            first, path, hit = fetch_replay(DAY, [HUAWEI], tmp, lambda: sdk)
            self.assertFalse(hit)
            self.assertEqual(path.suffix, '.gz')
            sdk.get_price.assert_called_once()
            never = Mock(side_effect=AssertionError('offline cache must not connect'))
            again, _path, hit = fetch_replay(DAY, [HUAWEI], tmp, never)
            self.assertTrue(hit)
            self.assertEqual(len(again), 2)
            self.assertEqual(first, again)
            never.assert_not_called()

    def test_smart_snapshot_uses_one_wide_pair_and_flushed_auction(self):
        from datetime import timedelta
        start = at(DAY, '09:24:59')
        elapsed = [0.0]
        clock = lambda: start + timedelta(seconds=elapsed[0])
        stock_ids = ['000158.XSHE', '000062.XSHE', '002261.XSHE']
        runner = SurgeMonitorRunner(MonsterDB(DB), Mock(path='fixture'), mode='snapshot', clock=clock)
        runner.emit = Mock()
        def snapshot(_sdk, ids):
            return [dict(order_book_id=c, datetime=clock(), prev_close=10, last=10.1, volume=100) for c in ids]
        guard = QuotaGuard(lambda: {'bytes_limit': 0, 'bytes_used': 0}, clock=lambda: elapsed[0])
        with patch('ashare_monitor.surge_demo.wall.monotonic', side_effect=lambda: elapsed[0]), patch(
                'ashare_monitor.surge_demo.wall.sleep', side_effect=lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds)), patch(
                'ashare_monitor.surge_demo.snapshot_rows', side_effect=snapshot) as calls:
            runner.snapshot_session(None, start + timedelta(seconds=7), 'smart', stock_ids[:2], stock_ids[:1], stock_ids, guard)
        requested = [call.args[1] for call in calls.call_args_list]
        self.assertEqual(requested, [[*INDEX_NAMES, *stock_ids], [*INDEX_NAMES, *stock_ids], [*INDEX_NAMES, *stock_ids[:2]]])
        self.assertEqual([s.window for call in runner.emit.call_args_list for s in call.args[1]], ['09:25'])


class TestSurgeCli(unittest.TestCase):
    def test_end_to_end_synthetic_five_previews(self):
        with TemporaryDirectory() as tmp:
            reports, ledger = Path(tmp) / 'reports', Path(tmp) / 'ledger.jsonl'
            output = subprocess.run([sys.executable, '-m', 'ashare_monitor', '--config', 'config.live.json',
                       'surge-demo', '--mode', 'replay', '--source', 'synthetic', '--date', DAY,
                       '--reports-dir', str(reports), '--ledger-path', str(ledger)], cwd=ROOT,
                       capture_output=True, text=True, check=True, timeout=30, env={})
            result = json.loads(output.stdout)
            self.assertEqual(result['statuses'], {'preview': 5})
            self.assertEqual([r['trigger_type'] for r in result['previews']],
                             ['key_window', 'surge', 'index_reversal', 'key_window', 'key_window'])
            self.assertEqual(len(read_ledger(ledger)), 5)
            for item in result['previews']:
                self.assertIn('[演练测试]', Path(item['html']).read_text())
                self.assertGreaterEqual(json.loads(Path(item['json']).read_text())['render_ms'], 0)
            surge = json.loads(Path(result['previews'][1]['json']).read_text())
            self.assertGreaterEqual(len(surge['resonance'][0]['triggers']), 2)
            self.assertTrue(any(p['note'] == BSE_NOTE for p in surge['resonance'][0]['peers']))

    def test_sanbanzu_pool_tagging_and_latency_stats(self):
        pool_path = ROOT / 'data/sanbanzu_pool.json'
        sbz_s = load_sanbanzu_pool(pool_path, 's')
        sbz_all = load_sanbanzu_pool(pool_path, 'all')
        self.assertIn('000030.XSHE', sbz_s)
        self.assertEqual(len(sbz_all), 120)
        self.assertGreaterEqual(len(sbz_s), 30)
        with TemporaryDirectory() as tmp:
            cfg = {'data_dir': tmp, 'reports_dir': tmp, 'email': {'port': 465, 'ssl': True}}
            d = SurgeAlertDispatcher(cfg)
            r = SurgeMonitorRunner(MonsterDB(DB), d, sanbanzu=sbz_s)
            r.ws_lags_ms.extend([350.0, 820.0, 1400.0, 2900.0, 3500.0])
            lat = r.summary()['latency_ms']
            self.assertEqual(lat['samples'], 5)
            self.assertEqual(lat['within_3s_pct'], 80.0)
            a = tick('13:00:59', 3.38, code='000030.XSHE', last_close=3.37, amount=1000, limit=3.71)
            b = tick('13:01:02', 3.71, code='000030.XSHE', last_close=3.37, amount=12000000, limit=3.71)
            r.process([a], a.tick_time, a.tick_time, 'test')
            res = r.process([b], b.tick_time, b.tick_time, 'test')
            self.assertIn('【三板组先锋·盯同身位】', res['signals'][0]['label'])
            self.assertIn('三板组', Path(res['html']).read_text())
