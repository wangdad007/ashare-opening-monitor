"""Unit tests for the 4 golden-window plain-language mailer and silent 4h WS monitor."""
from dataclasses import replace
from datetime import timedelta
import gzip
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import signal
import smtplib
import ssl
from threading import Event
import unittest
from unittest.mock import Mock, patch

from ashare_monitor.common import DataError, at, live_process_lock
from ashare_monitor.scheduler import daemon
from ashare_monitor.golden_windows import (
    GOLDEN_WINDOWS,
    GoldenEmailDispatcher,
    GoldenWindowLiveRunner,
    _load_baseline,
    _save_baseline,
    _synthetic_golden_snapshots,
    analyze_golden_window,
    render_golden_email,
    run_daemon,
    validate_golden_snapshot,
)
from ashare_monitor.monster_db import MonsterDB
from ashare_monitor.surge_demo import SurgeMonitorRunner, load_sanbanzu_pool
from ashare_monitor.surge_factors import INDEX_NAMES, QuoteTick
from ashare_monitor.surge_mailer import SurgeAlertDispatcher, read_ledger
from ashare_monitor.surge_quota import MIB, QuotaGuard

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / 'data' / 'monster_dual_layer_db.json'
SBZ_PATH = ROOT / 'data' / 'sanbanzu_pool.json'
DAY = '2026-12-14'


class TestGoldenWindows(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db = MonsterDB(DB_PATH)
        cls.sbz_all = load_sanbanzu_pool(SBZ_PATH, 'all')
        cls.sbz_s = load_sanbanzu_pool(SBZ_PATH, 's')
        cls.frames = _synthetic_golden_snapshots(cls.db, cls.sbz_all, DAY)

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.cfg = dict(data_dir=tmp.name, reports_dir=tmp.name, email=dict(port=465, ssl=True))
        self.current = at(DAY, '09:25:15')
        self.dispatcher = GoldenEmailDispatcher(self.cfg, send_email=True, clock=lambda: self.current)
        self.live = GoldenWindowLiveRunner(
            self.db, self.sbz_all, self.sbz_s, self.dispatcher,
            SurgeMonitorRunner(self.db, SurgeAlertDispatcher(self.cfg), mode='ws'),
            cache_dir=self.folder / 'cache', reports_dir=self.folder, clock=lambda: self.current)
        self.guard = QuotaGuard(lambda: dict(bytes_limit=0, bytes_used=0), daily_budget_mb=850)
        self.env = dict(SMTP_HOST='smtp.invalid', SMTP_USER='mock', SMTP_PASSWORD='mock',
                        MAIL_FROM='sender@example.invalid', MAIL_TO='a@example.invalid,b@example.invalid')

    def report(self, win='0925', quotes=None, baseline=None, sbz=None):
        return analyze_golden_window(win, quotes if quotes is not None else self.frames[win][0], baseline,
                                     self.db, sbz or {}, day=DAY, coverage='test', received_at=self.current)

    def test_snapshot_date_coverage_indices_and_exchange_time(self):
        frame = self.frames['0932'][0]
        current = frame[:17] + frame[-4:]
        old = [replace(q, tick_time=at('2026-12-11', '14:55:00')) for q in frame[17:20]]
        self.assertEqual(validate_golden_snapshot(current + old, DAY, 20, window_id='0932'), current)
        for bad in (old, current[1:] + current[1:4], current[:-1], current[:-1] + [replace(
                current[-1], price=0)], current[:-1] + [replace(current[-1], tick_time=old[0].tick_time)]):
            with self.assertRaises(DataError), self.assertLogs('ashare_monitor.golden_windows', level='WARNING'):
                validate_golden_snapshot(bad, DAY, 20, window_id='0932')
        for win, baseline, minimum in [('0925', False, '09:25:00'), ('0932', False, '09:30:00'),
                                       ('1301', False, '13:00:00'), ('1431', False, '14:30:00'),
                                       ('1301', True, '11:29:00'), ('1431', True, '14:27:00')]:
            with self.subTest(win=win, baseline=baseline):
                ts = at(DAY, minimum)
                batch = [replace(q, tick_time=ts) for q in frame[:4] + frame[-4:]]
                for i in range(2):
                    batch[i] = replace(batch[i], tick_time=ts - timedelta(seconds=1))
                with self.assertRaisesRegex(DataError, '时间过早'):
                    validate_golden_snapshot(batch, DAY, 4, window_id=win, is_baseline=baseline)
                for i in range(2):
                    batch[i] = replace(batch[i], tick_time=ts)
                self.assertTrue(validate_golden_snapshot(batch, DAY, 4, window_id=win, is_baseline=baseline))

    def test_each_index_and_pool_freshness(self):
        frame = self.frames['1431'][0]
        batch = frame[:17] + frame[-4:]
        for index in range(-4, 0):
            for ts in ('10:00:00', '14:36:01'):
                bad = batch.copy()
                bad[index] = replace(bad[index], tick_time=at(DAY, ts))
                with self.assertRaisesRegex(DataError, '指数'):
                    validate_golden_snapshot(bad, DAY, 20, window_id='1431')
        stale = [replace(q, tick_time=at(DAY, '11:30:00')) for q in frame[:8]]
        with self.assertRaisesRegex(DataError, '9/20'):
            validate_golden_snapshot(stale + batch[8:], DAY, 20, window_id='1431')
        clean = validate_golden_snapshot(stale[:1] + frame[1:20] + frame[-4:], DAY, 20, window_id='1431')
        self.assertNotIn(stale[0], clean)

    def test_expired_after_capture_or_before_dispatch(self):
        for deadline in (at(DAY, '09:28:31'), at('2026-12-15', '09:25:15')):
            for clocks in ([self.current, deadline], [self.current, self.current, deadline]):
                self.live.done_windows.clear()
                self.live._remaining.add('scan:0925')
                self.live.clock = Mock(side_effect=clocks)
                with patch.object(self.live, '_capture', return_value={'window_id': '0925'}), patch.object(
                        self.dispatcher, 'dispatch') as send:
                    result = self.live.check_golden_windows(Mock(), DAY, self.guard, force=True)
                send.assert_not_called()
                self.assertEqual(result[0]['email_status'], 'expired')
                self.assertNotIn('0925', self.live._pending_reports)

    def test_sending_visible_before_connect_and_private_envelope(self):
        d = self.dispatcher
        def connect(*args, **kwargs):
            self.assertEqual(read_ledger(d.path)[0]['email_status'], 'sending')
            self.assertTrue(GoldenEmailDispatcher(self.cfg, send_email=True).already_sent(DAY, '0925'))
            return connection

        connection = Mock()
        connection.send_message.return_value = {'refused': (550, b'no')}
        with patch.dict(os.environ, self.env, clear=True), patch(
                'ashare_monitor.golden_windows.smtplib.SMTP_SSL', side_effect=connect):
            row = d.dispatch(self.report())
        self.assertEqual(row['email_status'], 'partial')
        self.assertEqual(read_ledger(d.path), [row])
        msg = connection.send_message.call_args.args[0]
        self.assertEqual(str(msg['To']), self.env['MAIL_FROM'])
        self.assertIsNone(msg.get('Bcc'))
        self.assertNotIn('a@example.invalid', msg.as_string())
        connection.send_message.assert_called_once_with(msg, from_addr=self.env['MAIL_FROM'],
                                                        to_addrs=self.env['MAIL_TO'].split(','))
        self.assertTrue(d.already_sent(DAY, '0925'))

    def test_legacy_smtp_failure_blocks_retry_and_truncated_tail_is_isolated(self):
        d = self.dispatcher
        old = dict(day=DAY, window_id='0925', delivery_route='smtp', email_status='smtp_error')
        d.path.write_text(json.dumps(old) + '\n{"truncated":', encoding='utf-8')
        with patch('ashare_monitor.golden_windows._send_golden_email', return_value=(self.current, 'sent')) as send:
            self.assertEqual(d.dispatch(self.report())['email_status'], 'duplicate_skipped')
            self.assertEqual(d.dispatch(self.report('0932'))['email_status'], 'sent')
            send.assert_called_once()
        self.assertEqual([r['email_status'] for r in read_ledger(d.path)], ['smtp_error', 'sent'])

    def test_single_recipient_starttls_reject_before_data_and_succeed_on_retry(self):
        env = dict(self.env, SMTP_SSL='false', MAIL_TO='only@example.invalid')
        with patch.dict(os.environ, env, clear=True), patch('ashare_monitor.golden_windows.smtplib.SMTP') as smtp:
            conn = smtp.return_value
            conn.starttls.side_effect = [ssl.SSLError(), None]
            conn.send_message.return_value = {}
            report = self.report()
            self.assertEqual(self.dispatcher.dispatch(report)['email_status'], 'rejected')
            conn.send_message.assert_not_called()
            self.current += timedelta(seconds=15)
            self.assertEqual(self.dispatcher.dispatch(report)['email_status'], 'sent')
            self.assertEqual(str(conn.send_message.call_args.args[0]['To']), env['MAIL_TO'])
            self.assertTrue(self.dispatcher.already_sent(DAY, '0925'))

    def test_send_disconnect_timeout_and_unknown_never_retry(self):
        with patch.dict(os.environ, self.env, clear=True), patch(
                'ashare_monitor.golden_windows.smtplib.SMTP_SSL') as smtp:
            for win, exc in zip(('0925', '0932', '1301'), (TimeoutError(), smtplib.SMTPServerDisconnected(),
                                                         smtplib.SMTPException())):
                smtp.return_value.send_message.side_effect = exc
                report = self.report(win)
                self.assertEqual(self.dispatcher.dispatch(report)['email_status'], 'uncertain')
                self.assertTrue(self.dispatcher.already_sent(DAY, win))
                restart = GoldenEmailDispatcher(self.cfg, send_email=True)
                self.assertEqual(restart.dispatch(report)['email_status'], 'duplicate_skipped')
            smtp.return_value.send_message.side_effect = KeyboardInterrupt
            with self.assertRaises(KeyboardInterrupt):
                self.dispatcher.dispatch(self.report('1431'))
            self.assertEqual(read_ledger(self.dispatcher.path)[-1]['email_status'], 'sending')
            self.assertTrue(GoldenEmailDispatcher(self.cfg, send_email=True).already_sent(DAY, '1431'))
            self.assertEqual(smtp.return_value.send_message.call_count, 4)

    def test_rejected_backoff_survives_restart_and_reuses_scan(self):
        mono = [0]
        def run(seconds):
            self.current = at(DAY, '09:25:15') + timedelta(seconds=seconds)
            mono[0] = seconds
            return self.live.check_golden_windows(None, DAY, self.guard, force=True)

        with patch.dict(os.environ, self.env, clear=True), patch(
                'ashare_monitor.golden_windows.wall.monotonic', side_effect=lambda: mono[0]), patch(
                'ashare_monitor.golden_windows.smtplib.SMTP_SSL') as smtp, patch.object(
                self.live, '_fetch_full_market', return_value=(self.frames['0925'][0], self.current)) as fetch:
            smtp.side_effect = [ConnectionError(), smtplib.SMTPConnectError(421, b'busy'), smtp.return_value]
            smtp.return_value.login.side_effect = smtplib.SMTPAuthenticationError(535, b'no')
            self.assertEqual(run(0)[0]['email_status'], 'rejected')
            self.assertNotIn('0925', self.live.done_windows)
            self.assertFalse(run(14))
            restart = GoldenEmailDispatcher(self.cfg, send_email=True, clock=lambda: self.current)
            self.assertEqual(restart.dispatch(self.report())['email_status'], 'cooldown')
            self.assertEqual(run(15)[0]['email_status'], 'rejected')
            self.assertFalse(run(29))
            self.assertEqual(run(30)[0]['email_status'], 'rejected')
            self.assertIn('0925', self.live.done_windows)
            self.assertFalse(run(45))
            self.assertTrue(restart.already_sent(DAY, '0925'))
            self.assertEqual(smtp.call_count, 3)
            self.assertEqual(fetch.call_count, 1)
            smtp.return_value.send_message.assert_not_called()

    def test_empty_baseline_and_invalid_scans_back_off_independently(self):
        mono = [0]
        with patch('ashare_monitor.golden_windows.wall.monotonic', side_effect=lambda: mono[0]), patch.object(
                self.live, '_fetch_full_market') as fetch, patch.object(self.dispatcher, 'dispatch') as send:
            for start in ('11:30:10', '13:01:35'):
                fetch.reset_mock()
                fetch.side_effect = [([], self.current), DataError('network'), (self.frames['0925'][0], self.current),
                                     (self.frames['1301'][0][:2], self.current)]
                for seconds, count in ((0, 1), (14, 1), (15, 2), (30, 3), (45, 4), (60, 4)):
                    self.current = at(DAY, start) + timedelta(seconds=seconds)
                    mono[0] = self.current.timestamp()
                    self.assertFalse(self.live.check_golden_windows(None, DAY, self.guard, force=True))
                    self.assertEqual(fetch.call_count, count)
            send.assert_not_called()
            self.assertFalse(self.live.baselines)
            self.assertFalse(self.live.window_results)

    def test_reserve_protects_future_snapshots_even_during_retries(self):
        self.live.golden_reserve_bytes = MIB
        guard = QuotaGuard(lambda: dict(bytes_limit=0, bytes_used=0), daily_budget_mb=60)
        guard.refresh()
        self.assertFalse(self.live._ws_allows(guard, 1))
        self.assertEqual(self.live._reserve_bytes(), 60 * MIB)
        with patch('ashare_monitor.golden_windows.snapshot_rows', return_value=[]) as rows:
            self.live._fetch_full_market(None, guard)
            self.live._fetch_full_market(None, guard)
            self.assertEqual(rows.call_count, 1)
            self.assertEqual(guard.available, 52 * MIB)
        self.current = at(DAY, '13:01:35')
        with patch.object(self.live, '_fetch_full_market', return_value=(self.frames['1301'][0], self.current)), patch(
                'ashare_monitor.golden_windows._send_golden_email', return_value=(self.current, 'sent')):
            self.live.check_golden_windows(None, DAY, guard, force=True)
        self.assertEqual(self.live._reserve_bytes(), 20 * MIB)
        self.assertTrue(self.live._ws_allows(guard, 32 * MIB))
        self.assertFalse(self.live._ws_allows(guard, 32 * MIB + 1))

    def test_cache_metadata_legacy_and_wrong_day(self):
        frame = self.frames['1301'][1][:2]
        path = _save_baseline(self.folder, DAY, '1301_base', frame)
        payload = json.loads(gzip.decompress(path.read_bytes()))
        self.assertEqual((payload['day'], payload['key'], payload['coverage_count']), (DAY, '1301_base', 2))
        self.assertIn('11:30:00', payload['captured_at'])
        path.write_bytes(gzip.compress(json.dumps(payload['quotes']).encode()))
        self.assertEqual(_load_baseline(self.folder, DAY, '1301_base'), frame)
        path.write_bytes(gzip.compress(json.dumps(dict(payload, day='2026-12-11')).encode()))
        self.assertIsNone(_load_baseline(self.folder, DAY, '1301_base'))
        path.write_bytes(b'broken')
        self.assertIsNone(_load_baseline(self.folder, DAY, '1301_base'))

    def test_missing_baseline_honest_labels_sort_and_notices(self):
        report = self.report('0932')
        self.assertEqual(report['baseline_status'], 'missing')
        self.assertIsNone(report['baseline_time'])
        self.assertTrue(report['active_leaders'])
        for r in report['active_leaders']:
            self.assertIsNone(r['window_money'])
            self.assertGreater(r['move_pct'], 0)
        for body in render_golden_email(report)[1:]:
            self.assertIn('竞价基准', body)
            self.assertIn('2分钟成交额', body)
            self.assertNotIn('进场资金', body)
        for win in ('1301', '1431'):
            report = self.report(win)
            leaders = report['active_leaders']
            self.assertTrue(leaders)
            gains = [r['move_pct'] for r in leaders]
            self.assertEqual(gains, sorted(gains, reverse=True))
            self.assertTrue(all(r['window_money'] == r['total_amount'] for r in leaders))
            for body in render_golden_email(report)[1:]:
                for word in ('未获取到基准快照', '今日涨幅', '今日成交额'):
                    self.assertIn(word, body)
                self.assertNotIn('暂未出现明显放量', body)
            self.assertIn('#fef3c7', render_golden_email(report)[2])
            normal = self.report(win, baseline=self.frames[win][1])
            self.assertEqual(normal['baseline_status'], 'ok')
            self.assertTrue(normal['baseline_time'])

    def test_halts_streak_age_and_all_overlapping_stocks(self):
        overlap = sorted(set(self.db.rq_watchlist()) & self.sbz_all.keys())
        self.assertEqual(len(overlap), 19)
        sample = QuoteTick(overlap[0], self.current, 10.6, 10, 1e7, 1000, 11)
        for code in overlap:
            report = self.report(quotes=[replace(sample, code=code)], sbz=self.sbz_all)
            self.assertIn('含三板组属性·勿追高', report['active_leaders'][0]['status'])
        for end, hint in [('2026-11-29', '近期3连板'), ('2025-12-11', '历史曾走3连板（2025-12）')]:
            report = self.report(quotes=[sample], sbz={sample.code: dict(latest_end=end, latest_streak=3)})
            self.assertIn(hint, report['sanbanzu_alerts'][0]['advice'])
        halted = [replace(sample, code=c, trading_phase_code=phase) for c, phase in
                  zip(overlap, ('P', 'H0', 'T1', 'SUSPENDED'))]
        halted.append(replace(sample, code=overlap[4], volume=0, amount=0))
        limit = replace(sample, code=overlap[5], volume=0, amount=0, price=11)
        normal_sse = replace(sample, code='600126.XSHG', trading_phase_code='T111')
        normal_szse = replace(sample, code='000158.XSHE', trading_phase_code='T0')
        report = self.report('1301', halted + [limit, normal_sse, normal_szse], sbz=self.sbz_all)
        self.assertEqual(report['breadth']['total'], 3)
        self.assertEqual(report['breadth']['limit_up'], 1)
        self.assertEqual([r['code'] for r in report['sanbanzu_alerts']], [limit.code])

    def test_ws_receives_during_smtp_and_exit_waits_for_ledger(self):
        sending, received = Event(), Event()
        code = self.db.rq_watchlist()[0]
        ws = Mock(wire_bytes=0)
        ws.subscribe.return_value = {'subscribed': ['tick_000001.XSHG', 'tick_' + code]}
        def send(*_):
            sending.set()
            if not received.wait(3):
                raise TimeoutError()
            return self.current, 'sent'

        def feed():
            self.assertTrue(sending.wait(3))
            if ws.recv_json.call_count == 3:
                install_signal.call_args.args[1](signal.SIGTERM, None)
                received.set()
            return dict(action='feed', channel='tick_' + code,
                        data=dict(datetime=self.current - timedelta(milliseconds=120), last=10, prev_close=10))

        ws.recv_json.side_effect = feed
        with patch.object(self.live, '_prepare_anomaly_radar'), patch.object(self.live, '_prepare_board'), patch.object(
                self.live, '_fetch_full_market', return_value=(self.frames['0925'][0], self.current)), patch(
                'ashare_monitor.golden_windows._send_golden_email', side_effect=send), patch(
                'ashare_monitor.golden_windows.RqLiveWsClient', return_value=ws), patch(
                'ashare_monitor.golden_windows.live_token', return_value='mock'), patch(
                'ashare_monitor.golden_windows.signal.signal', return_value=signal.SIG_DFL) as install_signal:
            result = self.live.run_live(Mock(), DAY, self.guard)
            install_signal.assert_called_with(signal.SIGTERM, signal.SIG_DFL)
        self.assertTrue(self.live._stop.is_set())
        self.assertEqual(len(self.live._prepare_threads), 2)
        self.assertFalse(any(t.is_alive() for t in self.live._prepare_threads))
        self.assertEqual(list(self.live.ws_runner.ws_lags_ms), [120] * 3)
        self.assertEqual(read_ledger(self.dispatcher.path)[0]['email_status'], 'sent')
        final = json.loads(Path(result['telemetry']).read_text())
        self.assertEqual(final['golden_windows'][0]['email_status'], 'sent')
        self.assertEqual(final['ws_latency_ms']['samples'], 3)

    def test_preparation_stops_before_followup_requests_or_writes(self):
        sdk = Mock()
        self.guard.require_initial_quota()
        def stop_during_shares(*args, **kwargs):
            self.live._stop.set()
            return []
        sdk.get_shares.side_effect = stop_during_shares
        self.live._prepare_board(sdk, DAY, self.guard, ['600000.XSHG'])
        sdk.get_shares.assert_called_once()
        sdk.get_price.assert_not_called()
        self.assertFalse((self.folder/'board_static').exists())

    def test_all_live_entries_conflict_before_calendar_lookup(self):
        sdk = Mock()
        with live_process_lock(self.folder, 'test'):
            self.assertTrue((self.folder / 'scheduler.lock').exists())
            with self.assertRaisesRegex(DataError, '已有实盘进程'):
                daemon(dict(self.cfg, provider='rqsdk'), None, None)
            with self.assertRaisesRegex(DataError, '已有实盘进程'):
                self.live.run_live(sdk, DAY, self.guard)
            for mode in ('snapshot', 'ws'):
                runner = SurgeMonitorRunner(self.db, SurgeAlertDispatcher(self.cfg), mode=mode)
                with self.assertRaisesRegex(DataError, '已有实盘进程'):
                    runner.run_live(sdk, DAY, 'smart', 10, 'all', self.guard)
            sdk.get_trading_dates.assert_not_called()
        with live_process_lock(self.folder, 'released'):
            pass

    def test_four_windows_analysis_and_plain_language_email(self):
        forbidden_jargon = ('V4', 'L2', 'S级', 'A级', 'speed_pct', 'interval_s', 'match_ms', 'render_ms',
                            'rqdatac', '李教授因子槽位', 'S2+', 'S3+', 'A1+', '机器龙头')
        for spec in GOLDEN_WINDOWS:
            win_id = spec['id']
            scan_q, base_q = self.frames[win_id]
            ts = scan_q[0].tick_time
            report = analyze_golden_window(
                win_id, scan_q, base_q, self.db, self.sbz_all,
                day=DAY, coverage='全市场沪深 5,025 只股票 + 4 大盘指数',
                received_at=ts, tick_time=ts,
            )
            self.assertEqual(report['breadth']['total'], 5025)
            self.assertGreater(report['breadth']['limit_up'], 0)
            self.assertTrue(report['active_leaders'])
            # Active leaders must NEVER contain limit-up dead boards or falling stocks
            for row in report['active_leaders']:
                self.assertGreater(row['gain_pct'], 0)
                self.assertNotIn('.XSH', row['bare_code'])
                self.assertGreater(row['move_pct'], 0)
            self.assertTrue(report['limit_up_leaders'])
            self.assertGreater(report['limit_up_leaders'][0]['seal_amount'], 0)
            self.assertTrue(report['risk_warnings'])
            self.assertLessEqual(len(report['resonance_cards']), 4)
            self.assertTrue(report['sanbanzu_alerts'])
            self.assertTrue(any(a['bare_code'] == '000030' for a in report['sanbanzu_alerts']))

            subject, text, html = render_golden_email(report, live=True)
            self.assertIn(spec['short_title'], subject)
            self.assertIn('#cf222e', html)  # A-share red up
            self.assertIn('#15803d', html)  # A-share green down
            self.assertIn('什么是“三板组”', html)
            self.assertIn('买一封单', html)
            for word in forbidden_jargon:
                self.assertNotIn(word, html, f'窗口 {win_id} HTML 泄露技术术语：{word}')
                self.assertNotIn(word, text, f'窗口 {win_id} 纯文本泄露技术术语：{word}')

    def test_dispatcher_strictly_deduplicates_per_window_max_four(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            cfg = {'data_dir': str(folder), 'reports_dir': str(folder), 'email': {'port': 465, 'ssl': True}}
            env = {
                'SMTP_HOST': 'smtp.invalid', 'SMTP_PORT': '465', 'SMTP_SSL': 'true',
                'SMTP_USER': 'mock@example.invalid', 'SMTP_PASSWORD': 'secret',
                'MAIL_FROM': 'mock@example.invalid',
                'MAIL_TO': 'a@example.invalid,b@example.invalid,c@example.invalid',
            }
            with patch.dict(os.environ, env, clear=True), patch(
                'ashare_monitor.golden_windows._send_golden_email', return_value=(at(DAY, '09:25:15'), 'sent')
            ) as mock_send:
                dispatcher = GoldenEmailDispatcher(cfg, send_email=True)
                scan_q, base_q = self.frames['0925']
                report = analyze_golden_window(
                    '0925', scan_q, base_q, self.db, self.sbz_all,
                    day=DAY, coverage='全市场 5,025 只', received_at=scan_q[0].tick_time,
                )
                first = dispatcher.dispatch(report, live=True)
                self.assertEqual(first['email_status'], 'sent')
                self.assertEqual(mock_send.call_count, 1)
                # Second call (e.g. after restart) must NOT send a duplicate email!
                second = dispatcher.dispatch(report, live=True)
                self.assertEqual(second['email_status'], 'duplicate_skipped')
                self.assertEqual(mock_send.call_count, 1)
                self.assertTrue(dispatcher.already_sent(DAY, '0925'))

                # Sending all 4 windows totals strictly 4 SMTP calls
                for win_id in ('0932', '1301', '1431'):
                    sq, bq = self.frames[win_id]
                    rep = analyze_golden_window(
                        win_id, sq, bq, self.db, self.sbz_all,
                        day=DAY, coverage='全市场 5,025 只', received_at=sq[0].tick_time,
                    )
                    res = dispatcher.dispatch(rep, live=True)
                    self.assertEqual(res['email_status'], 'sent')
                self.assertEqual(mock_send.call_count, 4)
                self.assertEqual(len(read_ledger(dispatcher.path)), 4)

    def test_ws_three_tier_stepdown_preserves_golden_reserve(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            cfg = {'data_dir': str(folder), 'reports_dir': str(folder), 'email': {'port': 465, 'ssl': True}}
            g_disp = GoldenEmailDispatcher(cfg, send_email=False)
            ws_disp = SurgeAlertDispatcher(cfg, send_email=False)
            ws_runner = SurgeMonitorRunner(self.db, ws_disp, mode='ws', source='rqdatac', sanbanzu=self.sbz_all)
            live = GoldenWindowLiveRunner(
                self.db, self.sbz_all, self.sbz_s, g_disp, ws_runner,
                cache_dir=folder / 'cache', reports_dir=folder / 'reports', golden_reserve_mb=60.0,
            )
            full_p, s_p, mini_p = live._ws_tiers()
            self.assertEqual(len(full_p), 526)
            self.assertEqual(len(s_p), 198)
            self.assertEqual(len(mini_p), 10)

            used = [0]
            guard = QuotaGuard(lambda: {'bytes_limit': 1024 * MIB, 'bytes_used': used[0]},
                               daily_budget_mb=850, safety_floor_mb=80, refresh_seconds=1)
            guard.refresh()
            # Full headroom (850 - 60 = 790 MiB) -> full tier (526 stocks)
            self.assertEqual(live._select_ws_tier(guard, full_p, s_p, mini_p)[0], 'full')

            # Consumed 460 MiB -> available 390 -> ws_headroom 330 < 350 -> steps down to s_core (198 stocks)
            guard.record(460 * MIB)
            self.assertEqual(live._select_ws_tier(guard, full_p, s_p, mini_p)[0], 's_core')

            # Consumed 690 MiB -> available 160 -> ws_headroom 100 < 120 -> steps down to mini (10 stocks)
            guard.record(230 * MIB)
            self.assertEqual(live._select_ws_tier(guard, full_p, s_p, mini_p)[0], 'mini')

            # Consumed 780 MiB -> available 70 -> ws_headroom 10 < 16 -> WS pauses, golden reserve still allows 8 MiB!
            guard.record(90 * MIB)
            self.assertEqual(live._select_ws_tier(guard, full_p, s_p, mini_p)[0], 'paused')
            self.assertTrue(guard.allows(8 * MIB))

    def test_baseline_cache_roundtrip_and_scheduler_four_windows(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            cfg = {'data_dir': str(folder), 'reports_dir': str(folder), 'email': {'port': 465, 'ssl': True}}
            saved = _save_baseline(folder / 'cache', DAY, '1301_base', self.frames['1301'][1][:20])
            self.assertTrue(saved.exists())
            reloaded = _load_baseline(folder / 'cache', DAY, '1301_base')
            self.assertEqual(len(reloaded), 20)
            self.assertEqual(reloaded[0].open_price, self.frames['1301'][1][0].open_price)

            # Verify scheduler fires all 4 golden windows and saves baselines at exact schedule times
            clock_now = [at(DAY, '09:25:15')]
            g_disp = GoldenEmailDispatcher(cfg, send_email=False)
            ws_disp = SurgeAlertDispatcher(cfg, send_email=False)
            ws_runner = SurgeMonitorRunner(self.db, ws_disp, mode='ws', source='rqdatac', sanbanzu=self.sbz_all)
            live = GoldenWindowLiveRunner(
                self.db, self.sbz_all, self.sbz_s, g_disp, ws_runner,
                cache_dir=folder / 'cache', reports_dir=folder / 'reports',
                golden_reserve_mb=60.0, clock=lambda: clock_now[0],
            )
            guard = QuotaGuard(lambda: {'bytes_limit': 1024 * MIB, 'bytes_used': 0},
                               daily_budget_mb=850, safety_floor_mb=80)
            guard.refresh()

            frame_by_clock = {
                '09:25:15': self.frames['0925'][0],
                '09:32:05': self.frames['0932'][0],
                '11:30:10': self.frames['1301'][1],
                '13:01:35': self.frames['1301'][0],
                '14:28:05': self.frames['1431'][1],
                '14:31:35': self.frames['1431'][0],
            }

            def fake_fetch(sdk, g):
                key = clock_now[0].strftime('%H:%M:%S')
                g.record(8 * MIB)
                return frame_by_clock[key], clock_now[0]

            with patch.object(live, '_fetch_full_market', side_effect=fake_fetch):
                for ts_str in ('09:25:15', '09:32:05', '11:30:10', '13:01:35', '14:28:05', '14:31:35'):
                    clock_now[0] = at(DAY, ts_str)
                    live.check_golden_windows(object(), DAY, guard, force=True)

            self.assertEqual(live.done_windows, {'0925', '0932', '1301', '1431'})
            self.assertEqual(len(live.window_results), 4)
            # 6 full-market snapshots * 8 MiB conservative cap = 48 MiB <= 60 MiB reserve
            self.assertLessEqual(guard.estimated_bytes, 60 * MIB)
            tel_path = live.write_telemetry(DAY, guard)
            tel = json.loads(tel_path.read_text(encoding='utf-8'))
            self.assertEqual(len(tel['golden_windows']), 4)

    def test_daemon_preflight_standby_run_and_backfill(self):
        from types import SimpleNamespace
        args = SimpleNamespace(
            send_email=True, daily_budget_mb=850, safety_floor_mb=80,
            golden_reserve_mb=60, ws_scope='v4', ws_sanbanzu_scope='all',
        )
        sdk = Mock()
        sdk.user.get_quota.return_value = {'bytes_limit': 1024 * MIB, 'bytes_used': 0, 'remaining_days': 27}
        sdk.get_trading_dates.return_value = [DAY]
        current = [at(DAY, '02:30:00')]
        handlers = {}

        def fake_signal(sig, fn):
            handlers[sig] = fn
            return signal.SIG_DFL

        def fake_wait(self_ev, timeout=None):
            if current[0] < at(DAY, '09:05:00'):
                current[0] = at(DAY, '09:05:00')
            elif current[0] < at(DAY, '15:06:00'):
                current[0] = at(DAY, '15:06:00')
            else:
                handlers[signal.SIGTERM](signal.SIGTERM, None)
            return self_ev.is_set()

        def fake_run_live(runner, s, day, guard):
            current[0] = at(day, '15:01:00')
            return {'golden_windows': [1, 2, 3, 4], 'ws_frames': 100, 'estimated_bytes_mb': 42.0}

        with patch.dict(os.environ, self.env, clear=True), \
             patch('ashare_monitor.golden_windows.signal.signal', side_effect=fake_signal), \
             patch('ashare_monitor.golden_windows.Event.wait', new=fake_wait), \
             patch.object(GoldenWindowLiveRunner, '_run_live', autospec=True, side_effect=fake_run_live) as run_live, \
             patch('ashare_monitor.golden_windows.backfill_ledger', return_value={'pending': 0, 'real_outcomes': {}}) as backfill:
            res = run_daemon(
                args, self.cfg, self.db, self.sbz_all, self.sbz_s,
                data_dir=self.folder, reports_dir=self.folder,
                ledger_path=self.folder / 'golden_windows_ledger.jsonl',
                cache_dir=self.folder / 'cache',
                clock=lambda: current[0], sdk_factory=lambda: sdk,
            )
        self.assertEqual(res['status'], 'stopped')
        run_live.assert_called_once()
        backfill.assert_called_once()


if __name__ == '__main__':
    unittest.main()


def test_backfill_retries_incomplete_and_can_stop(tmp_path):
    from ashare_monitor import golden_windows as gw
    stop = Mock()
    stop.is_set.return_value = stop.wait.return_value = False
    args = (tmp_path/'ledger', DAY, Mock(), Mock(), stop)
    with patch.object(gw, 'backfill_ledger', side_effect=[
            TimeoutError(), dict(pending=1, real_outcomes={}), dict(pending=0, real_outcomes={})]) as fill:
        assert gw._retry_backfill(*args) and fill.call_count == 3
        assert [c.args[0] for c in stop.wait.call_args_list] == [15, 60]
    with patch.object(gw, 'backfill_ledger', side_effect=TimeoutError()) as fill:
        assert not gw._retry_backfill(*args) and fill.call_count == 3
        stop.wait.return_value = True
        assert not gw._retry_backfill(*args) and fill.call_count == 4


def test_backfill_reports_missing_then_fills_only_gaps(tmp_path):
    from ashare_monitor.surge_history import backfill_ledger
    code = '600000.XSHG'
    path = tmp_path/'ledger'
    path.write_text(json.dumps(dict(day=DAY, mode='golden_live', email_status='sent', entry_prices={code: 10},
                                    tick_time=at(DAY, '10:00:00').isoformat(), outcomes={})))
    sdk = Mock()
    def run(times):
        sdk.get_price.return_value = [dict(order_book_id=code, datetime=at(DAY, t), close=11) for t in times]
        return backfill_ledger(path, DAY, lambda: sdk, clock=lambda: at(DAY, '15:06:00'))
    assert run(['10:05:00'])['pending'] == 2
    assert run(['10:30:00', '15:00:00'])['pending'] == 0
    assert len(read_ledger(path)[0]['outcomes']) == 3
