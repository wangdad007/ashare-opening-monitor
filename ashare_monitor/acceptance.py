"""Acceptance of received opening-window snapshots, not a synthetic SLA claim."""
from statistics import median
from .anomaly import BENCHMARK_BY_EXCHANGE
from .common import at, iso, now, number, stamp


def opening_acceptance(store, cfg, day):
    start, cutoff = at(day, '09:30:00'), at(day, '09:35:00')
    provider = cfg['provider']
    max_gap = float(cfg.get('max_snapshot_gap_seconds', min(30, cfg.get('max_quote_age_seconds', 60))))
    rows = store.db.execute(
        '''SELECT received_at,
                  json_extract(payload, '$.mode') AS mode,
                  json_extract(payload, '$.market_coverage.expected') AS expected,
                  json_array_length(payload, '$.stocks') AS received_stocks,
                  json_extract(payload, '$.acquisition.discovery_matched') AS acq_matched,
                  json_extract(payload, '$.acquisition.discovery_expected') AS acq_expected
           FROM snapshots
           WHERE day=? AND provider=? AND received_at>=? AND received_at<=?
           ORDER BY received_at, rowid''',
        (day, provider, start.isoformat(timespec='microseconds'), cutoff.isoformat(timespec='microseconds')),
    ).fetchall()
    times = []
    matches = []
    for row in rows:
        if row['mode'] != 'live':
            continue
        times.append(stamp(row['received_at']))
        expected = row['expected'] if number(row['expected']) and row['expected'] > 0 else row['acq_expected']
        matched = row['received_stocks'] if row['received_stocks'] is not None else row['acq_matched']
        if number(expected) and expected > 0 and number(matched):
            matches.append(matched / expected)
    intervals = [(b - a).total_seconds() for a, b in zip(times, times[1:])]
    frozen = store.job(day, 'frozen_0935') or {}
    report = store.get_report(frozen['report_id']) if frozen else None
    snapshot = store.latest_snapshot(day, provider, cutoff)
    payload = snapshot[1] if snapshot else {}
    acquisition = payload.get('acquisition') or {}
    min_cov = cfg['min_market_coverage']

    quote_cov_ok = False
    if report and number(report.get('expected_stocks')) and report['expected_stocks'] > 0 and number(report.get('eligible_stocks')):
        quote_cov_ok = report['eligible_stocks'] / report['expected_stocks'] >= min_cov
    elif number(acquisition.get('discovery_expected')) and acquisition['discovery_expected'] > 0:
        quote_cov_ok = (acquisition.get('fresh_timestamped_quotes') or 0) / acquisition['discovery_expected'] >= min_cov

    checks = {
        'real_window_records': bool(times) and payload.get('mode') == 'live',
        'discovery_complete': bool(matches) and min(matches) >= min_cov,
        'opening_start_observed': bool(times) and (times[0] - start).total_seconds() <= max_gap,
        'opening_end_observed': bool(times) and (cutoff - times[-1]).total_seconds() <= max_gap,
        'snapshot_cadence_within_limit': bool(intervals) and max(intervals) <= max_gap,
        'timestamped_quote_coverage': quote_cov_ok,
        'daily_history_coverage': bool(report) and report.get('history_incomplete_stocks', 0) == 0,
        'statutory_benchmarks': bool(report) and all(
            (report.get('benchmarks', {}).get(code, {}).get('price') or 0) > 0
            for code in BENCHMARK_BY_EXCHANGE.values()
        ),
        'frozen_input_before_cutoff': bool(snapshot),
        'valid_frozen_report': bool(report) and report.get('status') == 'ok',
        'preview_by_0936': bool(frozen.get('preview_completed_at')) and cutoff <= stamp(
            frozen['preview_completed_at']) <= at(day, '09:36:00'),
    }
    checked = now()
    return {
        'day': day,
        'provider': provider,
        'checked_at': iso(checked),
        'status': 'pending' if checked < cutoff else 'passed' if all(checks.values()) else 'not_passed',
        'checks': checks,
        'scan_count': len(times),
        'max_gap_seconds': max_gap,
        'median_receive_interval_seconds': round(median(intervals), 3) if intervals else None,
        'max_receive_interval_seconds': round(max(intervals), 3) if intervals else None,
        'first_received_at': times[0].isoformat(timespec='microseconds') if times else None,
        'last_received_at': times[-1].isoformat(timespec='microseconds') if times else None,
        'acquisition': acquisition,
        'report_id': report['id'] if report else None,
        'notes': [
            f'仅统计 {provider} 在真实开盘窗口 09:30—09:35 内收到的 live 快照；盘后探测与合成演示不计入。',
            f'快照轮询间隔与首尾边界检查线为 {int(max_gap)} 秒；此验收不等于策略收益或邮件到达验收。',
        ],
    }
