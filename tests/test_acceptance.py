"""Safety cases for live outcome paths, forward statistics, and rqsdk opening acceptance."""
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from ashare_monitor.acceptance import opening_acceptance
from ashare_monitor.common import at, canonical, iso, load_config
from ashare_monitor.engine import run_engines
from ashare_monitor.evaluation import evaluate, history_statistics
from ashare_monitor.providers.demo import DEMO_DAY, demo_outcomes, demo_snapshot
from ashare_monitor.storage import Store

ROOT = Path(__file__).resolve().parent.parent


class LiveOutcomeCoverage(unittest.TestCase):
    def test_live_does_not_trust_sparse_complete_session_flag(self):
        cfg = load_config(str(ROOT / 'config.json'))
        snap = demo_snapshot()
        report = run_engines(snap, at(DEMO_DAY, '09:35:00'), cfg)
        report.update(id='offline-only', mode='live')
        outcomes = demo_outcomes(snap)
        outcomes['mode'] = 'live'
        result = evaluate(report, outcomes, cfg)
        self.assertFalse(result['rows'])
        self.assertTrue(result['pending'])

    def test_complete_live_path_accepted(self):
        cfg = load_config(str(ROOT / 'config.json'))
        snap = demo_snapshot()
        report = run_engines(snap, at(DEMO_DAY, '09:35:00'), cfg)
        report.update(id='offline-only', mode='live')
        c = report['engines']['A'][0]
        price = c['quote']['price']
        report['engines'] = {'A': [c], 'B': []}
        bars = []
        t = at(DEMO_DAY, '09:35:00')
        while t < at(DEMO_DAY, '15:00:00'):
            if t < at(DEMO_DAY, '11:30:00') or t >= at(DEMO_DAY, '13:00:00'):
                bars.append({'start': iso(t), 'end': iso(t + timedelta(minutes=1)), 'high': price, 'low': price, 'close': price})
            t += timedelta(minutes=1)
        result = evaluate(report, {'mode': 'live', 'source': 'offline-fixture', 'stocks': [{'day': DEMO_DAY, 'code': c['code'],
            'end': iso(t), 'complete_session': True, 'bars': bars}]}, cfg)
        self.assertEqual(len(result['rows']), 1)
        self.assertFalse(result['pending'])
        self.assertFalse(result['real_backtest_verified'])


class ForwardStatistics(unittest.TestCase):
    def test_only_latest_live_frozen_evaluation_counts(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(folder)
            try:
                base = {'day': DEMO_DAY, 'provider': 'rqsdk', 'mode': 'live', 'status': 'ok', 'engines': {'A': [], 'B': []}}
                live = store.save_report(base, 'frozen_0935')
                demo = store.save_report(dict(base, mode='demo'), 'frozen_0935')
                manual = store.save_report(base, 'manual')
                item = {'engine': 'A', 'code': 'offline-fixture', 'score_band': '60-70', 'environment': 'test', 'hit_limit': True, 'follow_success': True}
                for rid, mode in [(live['id'], 'live'), (live['id'], 'live'), (demo['id'], 'demo'), (manual['id'], 'live')]:
                    with store.db:
                        store.db.execute('INSERT INTO evaluations VALUES (?,?,?)', (rid, iso(at(DEMO_DAY, '16:00:00')), canonical({'mode': mode, 'rows': [item], 'pending': []})))
                result = history_statistics(store)
                self.assertEqual(result['frozen_reports'], 1)
                self.assertEqual(result['evaluated_reports'], 1)
                self.assertEqual(result['summary'][0]['samples'], 1)
                self.assertFalse(result['real_backtest_verified'])
            finally:
                store.close()


class OpeningAcceptance(unittest.TestCase):
    def test_offhours_and_demo_snapshots_cannot_pass(self):
        cfg = load_config(str(ROOT / 'config.live.json'))
        with tempfile.TemporaryDirectory() as folder:
            store = Store(folder)
            try:
                store.snapshot({'mode': 'demo', 'asof': iso(at(DEMO_DAY, '09:31:00')), 'stocks': [{}], 'market_coverage': {'expected': 1}}, 'rqsdk', at(DEMO_DAY, '09:31:00'))
                store.snapshot({'mode': 'live', 'asof': iso(at(DEMO_DAY, '16:00:00')), 'stocks': [{}], 'market_coverage': {'expected': 1}}, 'rqsdk', at(DEMO_DAY, '16:00:00'))
                with patch('ashare_monitor.acceptance.now', return_value=at(DEMO_DAY, '16:01:00')):
                    result = opening_acceptance(store, cfg, DEMO_DAY)
                self.assertEqual(result['scan_count'], 0)
                self.assertEqual(result['status'], 'not_passed')
                self.assertFalse(result['checks']['real_window_records'])
            finally:
                store.close()

    def test_single_snapshot_checks_benchmarks_and_fails_cadence(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(folder)
            try:
                day = '2026-11-27'
                cutoff = at(day, '09:35:00')
                snapshot = {'mode': 'live', 'asof': iso(cutoff), 'stocks': [{}], 'market_coverage': {'expected': 1}}
                sid = store.snapshot(snapshot, 'rqsdk', cutoff)
                r = store.save_report(dict(day=day, provider='rqsdk', mode='live', status='ok', asof=iso(cutoff),
                    rules_version='2026-07-06', expected_stocks=100, eligible_stocks=95, history_incomplete_stocks=0,
                    engines={'A': [], 'B': []},
                    benchmarks={'000002.SH': {'price': 3000}, '399107.SZ': {'price': 1800}}), 'frozen_0935', sid)
                store.job(day, 'frozen_0935', dict(report_id=r['id'], preview_completed_at=iso(at(day, '09:35:45'))))
                with patch('ashare_monitor.acceptance.now', return_value=at(day, '09:36:00')):
                    res = opening_acceptance(store, {'provider': 'rqsdk', 'min_market_coverage': .9, 'max_quote_age_seconds': 60}, day)
                self.assertTrue(res['checks']['statutory_benchmarks'] and res['checks']['preview_by_0936'])
                self.assertTrue(res['checks']['daily_history_coverage'] and res['checks']['timestamped_quote_coverage'])
                self.assertFalse(res['checks']['snapshot_cadence_within_limit'])
                self.assertEqual(res['status'], 'not_passed')
            finally:
                store.close()

    def test_actual_rqsdk_window_snapshots_pass_and_late_snapshot_excluded(self):
        cfg = load_config(str(ROOT / 'config.live.json'))
        with tempfile.TemporaryDirectory() as folder:
            store = Store(folder)
            try:
                start = at(DEMO_DAY, '09:30:00')
                cutoff = at(DEMO_DAY, '09:35:00')
                for sec in range(1, 300, 15):
                    ts = start + timedelta(seconds=sec)
                    payload = {'mode': 'live', 'asof': iso(ts), 'stocks': [{'code': f'{i:06d}.SH'} for i in range(10)],
                               'market_coverage': {'expected': 10}}
                    store.snapshot(payload, 'rqsdk', ts)
                # Late snapshot after 09:35:00 must be excluded from window cadence & coverage
                store.snapshot({'mode': 'live', 'asof': iso(cutoff + timedelta(seconds=1)), 'stocks': [],
                                'market_coverage': {'expected': 10}}, 'rqsdk', cutoff + timedelta(seconds=1))
                report = store.save_report({
                    'day': DEMO_DAY, 'provider': 'rqsdk', 'mode': 'live', 'status': 'ok',
                    'rules_version': '2026-07-06', 'expected_stocks': 10, 'eligible_stocks': 10,
                    'history_incomplete_stocks': 0, 'engines': {'A': [], 'B': []},
                    'benchmarks': {'000002.SH': {'price': 3800}, '399107.SZ': {'price': 2100}},
                }, 'frozen_0935')
                store.job(DEMO_DAY, 'frozen_0935', {'report_id': report['id'], 'preview_completed_at': iso(cutoff + timedelta(seconds=20))})
                with patch('ashare_monitor.acceptance.now', return_value=at(DEMO_DAY, '16:00:00')):
                    result = opening_acceptance(store, cfg, DEMO_DAY)
                self.assertEqual(result['scan_count'], 20)
                self.assertEqual(result['max_receive_interval_seconds'], 15)
                self.assertTrue(result['checks']['snapshot_cadence_within_limit'])
                self.assertEqual(result['status'], 'passed')
            finally:
                store.close()

    def test_large_gap_fails_cadence_check(self):
        cfg = load_config(str(ROOT / 'config.live.json'))
        with tempfile.TemporaryDirectory() as folder:
            store = Store(folder)
            try:
                start = at(DEMO_DAY, '09:30:00')
                cutoff = at(DEMO_DAY, '09:35:00')
                for sec in (1, 120, 295):
                    ts = start + timedelta(seconds=sec)
                    store.snapshot({'mode': 'live', 'asof': iso(ts), 'stocks': [{}], 'market_coverage': {'expected': 1}}, 'rqsdk', ts)
                with patch('ashare_monitor.acceptance.now', return_value=at(DEMO_DAY, '16:00:00')):
                    result = opening_acceptance(store, cfg, DEMO_DAY)
                self.assertFalse(result['checks']['snapshot_cadence_within_limit'])
                self.assertEqual(result['status'], 'not_passed')
            finally:
                store.close()
