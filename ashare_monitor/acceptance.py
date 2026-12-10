"""Acceptance of received opening-window records, not a synthetic SLA claim."""
from statistics import median
from .common import at, iso, now, stamp


def opening_acceptance(store, cfg, day):
    start, cutoff=at(day,'09:30:00'),at(day,'09:35:00')
    stream=store.job(day,'opening_stream') or {}
    rows=store.db.execute('''SELECT received_at,
        json_extract(payload,'$.matched') AS matched,
        json_extract(payload,'$.requested') AS requested,
        json_extract(payload,'$.stream_id') AS stream_id
        FROM scans WHERE day=? AND received_at>=? AND received_at<=?
        ORDER BY received_at,id''',(day,start.isoformat(timespec='microseconds'),cutoff.isoformat(timespec='microseconds')))
    times=[];matches=[]
    for row in rows:
        if not stream.get('stream_id') or row['stream_id']!=stream['stream_id']:continue
        times.append(stamp(row['received_at']))
        matches.append((row['matched'] or 0)/max(1,row['requested'] or 0))
    intervals=[(b-a).total_seconds() for a,b in zip(times,times[1:])]
    frozen=store.job(day,'frozen_0935') or {}
    report=store.get_report(frozen['report_id']) if frozen else None
    snapshot=store.latest_snapshot(day,cfg['provider'],cutoff)
    payload=snapshot[1] if snapshot else {}
    acquisition=payload.get('acquisition',{})
    expected=acquisition.get('minute_target_stocks',0)
    ratio=lambda field:acquisition.get(field,0)/max(1,expected)
    checks={
        'real_window_records':bool(times) and payload.get('mode')=='live',
        'discovery_complete':bool(matches) and min(matches)>=cfg['min_market_coverage'],
        'opening_start_observed':bool(times) and (times[0]-start).total_seconds()<=5,
        'opening_end_observed':bool(times) and (cutoff-times[-1]).total_seconds()<=5,
        'no_discovery_gap_above_2_seconds':bool(intervals) and max(intervals)<=2,
        'timestamped_quote_coverage':acquisition.get('fresh_timestamped_quotes',0)/max(1,acquisition.get('discovery_expected',0))>=cfg['min_market_coverage'],
        'same_window_coverage':expected>0 and ratio('complete_same_window_stocks')>=cfg.get('min_same_window_coverage',.9),
        'minute_0933_coverage':expected>0 and ratio('complete_minute_0933_stocks')>=cfg.get('min_same_window_coverage',.9),
        'daily_history_coverage':expected>0 and ratio('complete_daily_history_stocks')>=cfg.get('min_same_window_coverage',.9),
        'complete_concept_catalogue':acquisition.get('topic_partial',True) is False,
        'frozen_input_before_cutoff':bool(snapshot),
        'valid_frozen_report':bool(report) and report.get('status')=='ok',
        'preview_by_093510':bool(frozen.get('preview_completed_at')) and cutoff<=stamp(frozen['preview_completed_at'])<=at(day,'09:35:10'),
    }
    if report and report.get('rules_version'):
        from .anomaly import BENCHMARK_BY_EXCHANGE
        for obsolete in ('same_window_coverage','minute_0933_coverage','complete_concept_catalogue','preview_by_093510'):
            checks.pop(obsolete)
        checks['statutory_benchmarks'] = all((report.get('benchmarks',{}).get(code,{}).get('price') or 0) > 0
                                            for code in BENCHMARK_BY_EXCHANGE.values())
        checks['daily_history_coverage'] = report.get('history_incomplete_stocks',0) == 0
        checks['preview_by_0936'] = bool(frozen.get('preview_completed_at')) and cutoff <= stamp(
            frozen['preview_completed_at']) <= at(day,'09:36:00')
    checked=now()
    return {'day':day,'checked_at':iso(checked),'status':'pending' if checked<cutoff else 'passed' if all(checks.values()) else 'not_passed',
        'checks':checks,'scan_count':len(times),'median_receive_interval_seconds':median(intervals) if intervals else None,
        'max_receive_interval_seconds':max(intervals) if intervals else None,
        'hard_one_second_bound_observed':bool(intervals) and max(intervals)<=1,
        'first_received_at':times[0].isoformat(timespec='microseconds') if times else None,
        'last_received_at':times[-1].isoformat(timespec='microseconds') if times else None,
        'acquisition':acquisition,'report_id':report['id'] if report else None,
        'notes':['仅统计已登记生产采集stream_id在真实开盘窗口内收到的记录；盘后探测不计入。',
                 '通过2秒间隔检查也不构成硬性1秒承诺；原始最大间隔另列。',
                 '未开启正式邮件；此验收不等于策略收益或邮件到达验收。']}
