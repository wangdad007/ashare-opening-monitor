"""Deterministic statutory radar and dashboard tests. No remote services."""
from datetime import date, timedelta
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from ashare_monitor import anomaly as rules
from ashare_monitor import golden_windows as gw
from ashare_monitor.anomaly_radar import (
    STATUTORY_INDICES, evaluate_anomaly_radar, load_anchors, load_anomaly_watchlists,
    pinned_codes, save_anchors,
)
from ashare_monitor.board_static import save_static
from ashare_monitor.common import at
from ashare_monitor.live_board import BOARD_INDICES, LiveBoardTracker, build_preview_live_board, write_board
from ashare_monitor.monster_db import MonsterDB
from ashare_monitor.storage import Store
from ashare_monitor.surge_factors import QuoteTick
from ashare_monitor.web import Dashboard, public_values

DAY = '2026-12-14'
STD, RQ = '002268.SZ', '002268.XSHE'
INDEX = '399107.XSHE'
DATES = [(date.fromisoformat(DAY)-timedelta(days=i)).isoformat() for i in range(55, -1, -1)
         if (date.fromisoformat(DAY)-timedelta(days=i)).weekday() < 5]
RANK = rules.build_calendar_rank(DATES)


@pytest.fixture(scope='module')
def db():
    return MonsterDB(Path(__file__).resolve().parents[1]/'data/monster_dual_layer_db.json')


def market(closes, hits=()):
    days = DATES[-len(closes):]
    daily = [dict(date=d, pre_close=p, close=c) for d, p, c in zip(days, closes, closes[1:])]
    indexes = {c: dict(pre_close=1000., daily=[dict(date=r['date'], close=1000., pre_close=1000.) for r in daily])
               for c in rules.BENCHMARK_BY_EXCHANGE.values()}
    stock = dict(code=STD, name='电科网安', market='MAIN', pre_close=closes[-1], daily=daily)
    state = rules.AnomalyState(STD, a1_plus_days=[(DATES[-n], DATES[-n-2]) for n in hits])
    return rules.precompute_market_anchors(dict(day=DAY, trading_dates=DATES, indexes=indexes, stocks=[stock]),
                                            states={STD: state})


def quote(price, pre):
    return dict(price=price, pre_close=pre, limit_up=float(rules.calc_limit_up_price(pre)),
                limit_down=float(rules.calc_limit_down_price(pre)))


def test_exact_cent_and_denominator():
    m = market([12.3, 13.5, 14.8, 16.2, 17.8, 19.55, 21.4, 23.4])
    index = (24.59/12.30-.99995)*1000
    marks = {INDEX: dict(price=index)}
    radar = evaluate_anomaly_radar(m, RANK, {STD: quote(24.58, 23.4)}, marks)
    r = radar['today_severe'][0]
    assert r['code'] == RQ and r['std_code'] == STD and r['bare_code'] == '002268'
    assert (r['window_day_label'], r['start_day'], r['days_to_roll_off']) == ('第8日', DATES[-8], 2)
    assert r['trigger_price'] == pytest.approx(24.59) and r['safe_price'] == 24.58
    assert r['today_space_pct'] == pytest.approx(.01/23.4*100)
    assert round(r['today_space_pct'], 2) == .04 and not r['today_triggered']
    assert r['tomorrow_safe_price'] == 24.58 and r['tomorrow_window_days'] == 9
    assert r['tomorrow_limit_up_triggers'] and r['code'] in pinned_codes(radar)
    assert r['tomorrow_window_limit'] == 10 and len(r['tomorrow_scenarios']) == 3
    assert [v['index_change_pct'] for v in r['scenarios']] == [-1., 0., 1.]
    assert r['scenarios'][1]['safe_price'] == 24.59
    # Exact rational tie, including the rolled day's new ratio.
    marks = {'399107.SZ': dict(price=1000.05)}
    r = evaluate_anomaly_radar(m, RANK, {RQ: quote(24.60, 23.4)}, marks)['by_code'][RQ]
    assert r['today_triggered'] and r['trigger_price'] == 24.60 and r['safe_price'] == 24.59
    assert 'S2+' in r['tomorrow_assumed_reset']
    assert r['tomorrow_rule'] == 'S3+' and r['tomorrow_trigger_price'] > 36
    assert r['tomorrow_day'] is None


def test_roll_off_tenth_day_and_shorter_binding_window():
    # Yesterday's first low expires, the next local low is seven sessions back.
    m = market([9.80, 10.6, 10.3, 10., 11., 12.1, 13.3, 14.6, 16., 17.6])
    r = evaluate_anomaly_radar(m, RANK, {RQ: quote(18.612, 17.6)}, {})['by_code'][RQ]
    assert r['window_days'] == 10 and r['days_to_roll_off'] == 0
    assert r['tomorrow_window_days'] == 8 and r['tomorrow_start_day'] == DATES[-7]
    assert r['tomorrow_rule'] == 'S2+'
    assert r['tomorrow_theoretical_trigger_price'] == pytest.approx(19.9995)
    assert r['tomorrow_trigger_price'] == 20
    assert r['tomorrow_space_pct'] == pytest.approx((20/18.612-1)*100)
    assert r['tomorrow_limit_up_triggers']


@pytest.mark.parametrize('hits', [(6, 3), (9, 6, 3), (10, 7, 4)])
def test_multi_anomaly_and_expiry(hits):
    m = market([10., 11., 12.], hits)
    radar = evaluate_anomaly_radar(m, RANK, {}, {})
    r = radar['multi_anomaly']['s1_multi'][0]
    assert r['s1_day'] == hits[0] and r['days_to_expire'] == 10-hits[0]
    assert r['window_day_label'] == f'第{hits[0]}日' and r['estimated']
    assert r['rule'] == ('A1+' if len(hits) == 2 else 'S1+')
    assert bool(radar['today_severe']) == (len(hits) == 3)
    assert r['a1_triggered'] and 'A1+' in r['tomorrow_assumed_reset']
    if len(hits) == 3:
        assert 'S1+' in r['tomorrow_assumed_reset'] and r['tomorrow_rule'] == 'S2+'
    else:
        assert r['tomorrow_rule'] == 'S1+' and r['tomorrow_trigger_price'] > 14


def test_resumption_watch_and_symlinks(tmp_path):
    path = tmp_path/'anomaly_watch_lists.json'
    assert not load_anomaly_watchlists(tmp_path)
    path.write_text('{')
    assert not load_anomaly_watchlists(tmp_path)
    watch = dict(key_monitoring=[dict(code=RQ, start_date=DATES[-6], end_date='2026-12-17')],
                 resumption_stocks=[dict(code=STD, resume_date=DATES[-6])])
    path.write_text(json.dumps(watch))
    m = market([10., 11., 12.])
    radar = evaluate_anomaly_radar(m, RANK, {}, {}, watchlists=load_anomaly_watchlists(tmp_path))
    r = radar['multi_anomaly']['resumption_10d'][0]
    assert r['window_day_label'] == '第6日' and r['resumption_day'] == 6
    assert r['tomorrow_rule'] == 'resumption_10d' and r['tomorrow_window_days'] == 7
    assert r['monitoring']['remaining_days'] == 3 and r['monitoring']['day_index'] == 6
    watch['resumption_stocks'][0]['resume_date'] = DATES[-10]
    watch['key_monitoring'][0]['end_date'] = DATES[-2]
    path.write_text(json.dumps(watch))
    radar = evaluate_anomaly_radar(m, RANK, {}, {}, watchlists=load_anomaly_watchlists(tmp_path))
    assert radar['by_code'][RQ]['tomorrow_rule'] == 'S2+'
    assert radar['key_monitoring'][0]['status'] == '已结束'
    path.rename(tmp_path/'original')
    path.symlink_to(tmp_path/'original')
    assert not load_anomaly_watchlists(tmp_path)


def test_preview_chart_and_sanitization(db, tmp_path):
    meta = {}
    b = build_preview_live_board(db, {}, DAY, static_meta=meta)
    save_static(tmp_path/'data'/'board_static'/(DAY+'.json.gz'), DAY, meta, demo=True)
    a = b['anomaly_radar']
    assert a['is_demo'] and len(a['hot_deviations']) >= 10
    assert set(a['by_code']) <= {r['code'] for r in b['stocks']} & meta.keys()
    assert {6, 9} <= {r['s1_day'] for r in a['multi_anomaly']['s1_multi']}
    assert a['multi_anomaly']['resumption_10d'][0]['resumption_day'] == 6
    assert [r['code'] for r in b['indices']] == list(BOARD_INDICES)
    assert len(BOARD_INDICES) == 5 and not BOARD_INDICES.keys() & STATUTORY_INDICES.keys()
    assert next(r for r in b['stocks'] if r['code'] == RQ)['anomaly_day_label'] == '第8日'
    a['by_code'][RQ]['sector'] = '有色金属（黄金/铜/锂矿）'
    a['by_code'][RQ]['reason'] = '/Users/private/cache token=secret_value Bearer abcdef'
    b['stocks'] = [r for r in b['stocks'] if r['code'] != RQ]
    write_board(tmp_path/'reports'/'golden_windows', DAY, b)
    ui = Dashboard(tmp_path)
    radar = ui.live_board(DAY)['live_board']['anomaly_radar']
    row = radar['by_code'][RQ]
    assert row['sector'] == public_values('有色金属（黄金/铜/锂矿）') == '有色金属（黄金/铜/锂矿）'
    assert all(x not in row['reason'] for x in ('private', 'secret_value', 'abcdef'))
    chart = ui.stock_chart(RQ, DAY, False)
    assert chart['name'] == row['name'] and chart['price'] == 24.58 and chart['minute']['points']
    assert chart['anomaly'] == row and chart['kline']['bars']
    assert chart['anomaly']['safe_price'] == 24.58


def test_live_tracker_cache_and_reload(db, tmp_path):
    m = market([10., 11., 12.])
    root = tmp_path/'data'
    path = root/'anomaly_anchors'/(DAY+'.json.gz')
    save_anchors(path, m, RANK, [])
    recovered, rank, _ = load_anchors(path, DAY)
    assert recovered == m and rank == RANK
    tracker = LiveBoardTracker(db, day=DAY, anomaly_context=dict(precomputed=recovered, rank=rank))
    dt = at(DAY, '10:00:00')
    tracker.ingest([QuoteTick(INDEX, dt, 1001, 1000), QuoteTick(RQ, dt, 12.01, 12, limit_up=13.2, limit_down=10.8)], dt,
                   mode='live')
    board = tracker.build_snapshot()
    assert len(board['indices']) == 5 and [r['code'] for r in board['stocks']] == [RQ]
    assert board['anomaly_radar']['benchmarks'][INDEX]['price'] == 1001
    assert board['anomaly_radar']['key_monitoring'] == []
    write_board(tmp_path/'reports'/'golden_windows', DAY, board)
    ui = Dashboard(tmp_path)
    before = ui.live_board_signature(DAY)
    (root/'anomaly_watch_lists.json').write_text(json.dumps(
        dict(resumption_stocks=[dict(code=STD, resume_date=DATES[-6])])))
    assert ui.live_board_signature(DAY) != before
    assert ui.stock_chart(RQ, DAY, False)['anomaly']['resumption_day'] == 6
    assert ui.live_board(DAY)['live_board']['stocks'][0]['anomaly_day_label'] == '第6日'


def test_cached_runner_without_network(tmp_path, db, monkeypatch):
    store = Store(tmp_path)
    verified = DATES[-31:-1]
    with store.db:
        store.db.executemany('INSERT INTO official_notice_days VALUES (?,0)', [(d,) for d in verified])
    store.close()
    save_anchors(tmp_path/'anomaly_anchors'/(DAY+'.json.gz'), market([10., 11., 12.], (6, 3)), RANK, verified)
    monkeypatch.setattr('ashare_monitor.official_notices.fetch_official_day', lambda *a: pytest.fail('network'))
    live = gw.GoldenWindowLiveRunner(db, {}, {}, Mock(), Mock(), cache_dir=tmp_path/'cache',
                                    reports_dir=tmp_path, clock=lambda: at(DAY, '10:00:00'))
    sdk = Mock()
    live._prepare_anomaly_radar(sdk, DAY, Mock())
    assert not sdk.mock_calls and live.anomaly_pins == (RQ,)
    tier, stocks = live._select_ws_tier(Mock(available=100*gw.MIB, persistent_degrade=True), [])
    assert tier == 'full' and RQ in stocks


def test_s3_and_downside_and_streak():
    # Over thirty days, the long window can bind while S2 is far away.
    closes = [round(10*1.038**i, 2) for i in range(30)]
    radar = evaluate_anomaly_radar(market(closes), RANK, {RQ: quote(29.9, 29.49)}, {INDEX: dict(price=1000)})
    assert radar['today_severe'][0]['rule'] == 'S3+'
    assert radar['today_severe'][0]['window_days'] == 30
    assert radar['tomorrow_severe'][0]['tomorrow_rule'] == 'S3+'
    assert not radar['hot_deviations']  # Steady gains without a limit-up.
    radar = evaluate_anomaly_radar(market([10, 9, 8.1]), RANK, {RQ: quote(7.3, 8.1)}, {})
    assert radar['by_code'][RQ]['downward_rules'] == ['A1-']
    assert not radar['today_severe']
    radar = evaluate_anomaly_radar(market([10.]*30+[11., 12.1]), RANK, {RQ: quote(13.31, 12.1)}, {})
    assert radar['by_code'][RQ]['streak_label'] == '3连板'


def test_one_rejected_benchmark_keeps_strategy_and_other_index(db, tmp_path, monkeypatch):
    dt = at(DAY, '10:00:00')
    runner = Mock(frames=1)
    runner.latency_stats.return_value = {}
    live = gw.GoldenWindowLiveRunner(db, {}, {}, Mock(), runner, cache_dir=tmp_path/'cache',
                                    reports_dir=tmp_path, clock=lambda: dt)
    guard = gw.QuotaGuard(lambda: dict(bytes_limit=0, bytes_used=0), daily_budget_mb=850)
    guard.require_initial_quota()
    ws = Mock(wire_bytes=0)

    def subscribe(channels):
        if 'tick_000002.XSHG' in channels:
            raise gw.DataError('unsupported')
        return dict(subscribed=channels)

    def receive():
        if ws.recv_json.call_count == 2:
            live._stop.set()
            code = RQ
        else:
            code = INDEX
        return dict(action='feed', channel='tick_'+code, data=dict(datetime=dt, last=12, prev_close=10))

    ws.subscribe.side_effect = subscribe
    ws.recv_json.side_effect = receive
    monkeypatch.setattr(gw, 'RqLiveWsClient', Mock(return_value=ws))
    monkeypatch.setattr(gw, 'live_token', lambda: 'offline')
    monkeypatch.setattr(gw, 'wall', Mock(monotonic=Mock(side_effect=iter(range(0, 1000, 4)))))
    live._run_ws_segment(Mock(), DAY, dt+timedelta(minutes=1), 'full', [RQ], guard)
    assert live.live_board.statutory_benchmarks.keys() == {INDEX}
    assert runner.process.call_count == 1
    assert [q.code for q in runner.process.call_args.args[0]] == [RQ]


def test_supplemental_history_for_radar_only_stock(tmp_path):
    m = market([10., 11., 12.], (6, 3))
    a = evaluate_anomaly_radar(m, RANK, {RQ: quote(12.01, 12)}, {})
    save_static(tmp_path/'data'/'board_static'/(DAY+'.radar.json.gz'), DAY,
                {RQ: dict(daily_bars=[[DATES[-2], 11., 12., 12., 11., 1000]])})
    write_board(tmp_path/'reports'/'golden_windows', DAY, dict(day=DAY, stocks=[], anomaly_radar=a))
    chart = Dashboard(tmp_path).stock_chart(RQ, DAY, False)
    assert chart['price'] == 12.01 and chart['kline']['bars'][0]['date'] == DATES[-2]
    assert chart['anomaly']['s1_count'] == 2 and not chart['minute']['points']


def test_suspended_day_expires_on_market_clock():
    dates = DATES[-10:]
    daily = [dict(date=d, pre_close=10, close=10.9, suspended=i == 1)
             for i, d in enumerate(dates[:-1])]
    indexes = {c: dict(pre_close=1000, daily=[dict(date=d, pre_close=1000, close=1000) for d in dates[:-1]])
               for c in rules.BENCHMARK_BY_EXCHANGE.values()}
    stock = dict(code=STD, market='MAIN', pre_close=10.9, daily=daily)
    m = rules.precompute_market_anchors(dict(day=DAY, trading_dates=DATES, indexes=indexes, stocks=[stock]),
                                        states={STD: rules.AnomalyState(STD)})
    r = evaluate_anomaly_radar(m, RANK, {RQ: quote(10.9, 10.9)}, {})['by_code'][RQ]
    assert r['valid_days_in_window'] == 9
    assert (r['window_day_label'], r['days_to_roll_off']) == ('第10日', 0)
    assert r['tomorrow_start_day'] == dates[2]
    assert r['tomorrow_safe_price'] > r['safe_price']


def test_live_ex_rights_and_unverified_reference(db):
    m = market([10., 11., 12.], (6, 3))
    t = at(DAY, '10:00:00')
    tracker = LiveBoardTracker(db, day=DAY, anomaly_context=dict(precomputed=m, rank=RANK))
    tracker.ingest([QuoteTick(INDEX, t, 1000, 1000),
                    QuoteTick(RQ, t, 6.12, 6, limit_up=6.6, limit_down=5.4)], t)
    b = tracker.build_snapshot()
    r = b['anomaly_radar']['by_code'][RQ]
    assert r['current_gain_pct'] == pytest.approx(b['stocks'][0]['gain_pct'])
    assert r['deviation_pct'] == pytest.approx(22.4)
    assert r['safe_price'] == 5.99 and r['tomorrow_pre_close'] == 6.12
    assert r['tomorrow_safe_price'] == 7.34 and m.stocks[STD].pre_close == 12
    for q in (dict(price=6.12, pre_close=6), dict(quote(6.12, 6), limit_down=0),
              dict(quote(6.12, 6), limit_up=13.2)):
        radar = evaluate_anomaly_radar(m, RANK, {RQ: q}, {})
        assert RQ not in radar['by_code'] and radar['unavailable'][RQ]['status'] == '参考价待核验'


def test_benchmark_timeout_and_recovery(db):
    m = market([10., 11., 12.], (6, 3))
    tracker = LiveBoardTracker(db, day=DAY, anomaly_context=dict(precomputed=m, rank=RANK))
    early, late = at(DAY, '10:00:00'), at(DAY, '14:30:00')
    tracker.ingest([QuoteTick(INDEX, early, 1100, 1000)], early)
    tracker.ingest([QuoteTick(RQ, late, 12, 12, limit_up=13.2, limit_down=10.8)], late)
    radar = tracker.build_snapshot()['anomaly_radar']
    b = radar['benchmarks'][INDEX]
    assert b['estimated'] and b['stale'] and b['price'] == 1000 and '10:00' in b['tick_time']
    assert radar['by_code'][RQ]['benchmark_estimated']
    tracker.ingest([QuoteTick(INDEX, late, 1001, 1000)], late)
    assert not tracker.build_snapshot()['anomaly_radar']['benchmarks'][INDEX]['estimated']
    tracker.ingest([], late+timedelta(seconds=61))
    radar = tracker.build_snapshot()['anomaly_radar']
    assert RQ not in radar['by_code'] and '陈旧' in radar['unavailable'][RQ]['status']


def test_partial_ws_confirmation_retries_missing_only(db, tmp_path, monkeypatch, caplog):
    t = at(DAY, '10:00:00')
    live = gw.GoldenWindowLiveRunner(db, {}, {}, Mock(), Mock(), cache_dir=tmp_path, reports_dir=tmp_path,
                                    clock=lambda: t)
    live.anomaly_pins = (RQ,)
    live._stop.set()
    ws = Mock(wire_bytes=0)
    def subscribe(channels):
        return dict(subscribed=[c for c in channels if c != 'tick_'+INDEX
                                and (c != 'tick_'+RQ or len(channels) == 1)])
    ws.subscribe.side_effect = subscribe
    monkeypatch.setattr(gw, 'RqLiveWsClient', Mock(return_value=ws))
    monkeypatch.setattr(gw, 'live_token', lambda: 'offline')
    live._run_ws_segment(Mock(), DAY, t, 'full', ['600000.XSHG'], Mock())
    info = live.tier_history[-1]
    assert info['accepted_count'] == info['requested_count'] - 1
    assert not info['statutory_complete'] and info['missing_statutory'] == [INDEX]
    assert not info['missing_pins'] and '订阅覆盖不足' in caplog.text
    assert ws.subscribe.call_count == 4


def test_missing_preclose_invalidates_last_tick_until_recovered(db):
    from ashare_monitor.surge_rq import quote_from_row

    m = market([10., 11., 12.], (6, 3))
    t = at(DAY, '10:00:00')
    tracker = LiveBoardTracker(db, day=DAY, anomaly_context=dict(precomputed=m, rank=RANK))
    tracker.ingest([QuoteTick(RQ, t, 12, 12, limit_up=13.2, limit_down=10.8)], t)
    assert RQ in tracker.build_snapshot()['anomaly_radar']['by_code']
    t += timedelta(seconds=1)
    raw = dict(channel='tick_'+RQ, datetime=t, last=6, upper_limit=6.6, lower_limit=5.4)
    assert quote_from_row(raw, t) is None
    tracker.ingest([quote_from_row(raw, t, keep_invalid_reference=True)], t)
    radar = tracker.build_snapshot()['anomaly_radar']
    assert RQ not in radar['by_code'] and radar['unavailable'][RQ]['status'] == '参考价待核验'
    tracker.ingest([quote_from_row(dict(raw, pre_close=6), t)], t)
    r = tracker.build_snapshot()['anomaly_radar']['by_code'][RQ]
    assert r['pre_close'] == 6 and r['safe_price'] == 5.99


def test_s3_hit_resets_both_severe_windows_and_uses_supplied_successor():
    prices = [round(10*1.038**i, 2) for i in range(30)]
    m = market(prices)
    rank = rules.build_calendar_rank([*DATES, '2026-12-16'])
    r = evaluate_anomaly_radar(m, rank, {RQ: quote(30., prices[-1])}, {})['by_code'][RQ]
    assert r['tomorrow_assumed_reset'] == ['S3+']
    assert r['tomorrow_start_day'] == r['tomorrow_day'] == '2026-12-16'
    assert r['tomorrow_window_days'] == 1 and r['tomorrow_rule'] == 'S2+'
    assert r['tomorrow_safe_price'] == 59.99


def test_warmup_fills_middle_of_last_thirty_sessions(tmp_path, db, monkeypatch):
    missing = DATES[-29]
    verified = [d for d in DATES[-31:-1] if d != missing]
    store = Store(tmp_path)
    with store.db:
        store.db.executemany('INSERT INTO official_notice_days VALUES (?,0)', [(d,) for d in verified])
    store.close()
    save_anchors(tmp_path/'anomaly_anchors'/(DAY+'.json.gz'), market([10., 11., 12.]), RANK, verified)
    fetch = Mock(return_value=[])
    monkeypatch.setattr('ashare_monitor.official_notices.fetch_official_day', fetch)
    live = gw.GoldenWindowLiveRunner(db, {}, {}, Mock(), Mock(), cache_dir=tmp_path/'cache',
                                    reports_dir=tmp_path, clock=lambda: at(DAY, '10:00:00'))
    sdk = Mock()
    live._prepare_anomaly_radar(sdk, DAY, Mock(available=0))
    assert not sdk.mock_calls
    assert [call.args[0] for call in fetch.call_args_list] == [missing]
    store = Store(tmp_path)
    assert missing in store.get_official_notice_days(before=DAY)
    store.close()


def test_refused_base_stock_becoming_urgent_does_not_restart(db, tmp_path, monkeypatch):
    t = at(DAY, '10:00:00')
    pool = ['600000.XSHG', RQ]
    live = gw.GoldenWindowLiveRunner(db, {}, {}, Mock(), Mock(), cache_dir=tmp_path, reports_dir=tmp_path,
                                    clock=lambda: t)
    guard = gw.QuotaGuard(lambda: dict(bytes_limit=0, bytes_used=0), daily_budget_mb=850)
    guard.require_initial_quota()
    ws = Mock(wire_bytes=0)
    ws.subscribe.side_effect = lambda channels: dict(subscribed=[c for c in channels if c != 'tick_'+RQ])

    def receive():
        live.anomaly_pins = (RQ,)
        if ws.recv_json.call_count > 1:
            live._stop.set()

    ws.recv_json.side_effect = receive
    monkeypatch.setattr(gw, 'RqLiveWsClient', Mock(return_value=ws))
    monkeypatch.setattr(gw, 'live_token', lambda: 'offline')
    monkeypatch.setattr(gw, 'wall', Mock(monotonic=Mock(side_effect=iter(range(0, 1000, 4)))))
    live._run_ws_segment(Mock(), DAY, t+timedelta(minutes=1), 'full', pool, guard)
    assert ws.recv_json.call_count == 2
    ws.close.assert_called_once()


@pytest.mark.parametrize('fail', [True, False])
def test_late_radar_cannot_overwrite_new_generation(db, monkeypatch, fail):
    from threading import Event
    from ashare_monitor import live_board
    started, release = Event(), Event()
    m = market([10., 11., 12.])
    ctx = dict(precomputed=m, rank=RANK, background=True)
    tracker = LiveBoardTracker(db, day=DAY, anomaly_context=ctx)
    dt = at(DAY, '10:00:00')

    def delayed(*args, **kwargs):
        started.set()
        assert release.wait(3)
        if fail:
            raise ValueError()
        return evaluate_anomaly_radar(*args, **kwargs)

    monkeypatch.setattr(live_board, 'evaluate_anomaly_radar', delayed)
    tracker.ingest([], dt)
    previous = tracker.generation
    tracker.build_snapshot()
    worker = tracker._radar_worker
    assert started.wait(3)
    tracker.ingest([], dt, mode='preview')
    tracker.ingest([], dt, mode='live')
    assert tracker.generation == previous + 2
    marker = tracker._radar = {}
    tracker.anomaly_pins = ('new',)
    release.set()
    worker.join(3)
    assert not worker.is_alive() and tracker._radar is marker and tracker.anomaly_pins == ('new',)
    tracker.ingest([], dt+timedelta(days=1))
    assert tracker.generation == previous + 3 and not tracker.anomaly_pins


def test_refresh_pins_watchlist_quota_and_cooldown(db, tmp_path, monkeypatch):
    live = gw.GoldenWindowLiveRunner(db, {}, {}, Mock(), Mock(), cache_dir=tmp_path, reports_dir=tmp_path)
    tracker = live.live_board
    tracker.anomaly_context = dict(precomputed=market([10., 10.]), rank=RANK, data_dir=tmp_path)
    tracker.ingest([], at(DAY, '09:05:00'))
    tracker.build_snapshot()
    assert not live.anomaly_pins
    path = tmp_path/'anomaly_watch_lists.json'
    path.write_text(json.dumps(dict(key_monitoring=[dict(code='600000.SH', start_date=DAY, end_date=DAY)],
                                    resumption_stocks=[dict(code=STD, resume_date=DAY)])))
    tracker.build_snapshot()
    assert set(live.anomaly_pins) == {RQ, '600000.XSHG'}
    now = [100]
    monkeypatch.setattr(gw, 'wall', Mock(monotonic=lambda: now[0]))
    assert live._pins_need_reconnect(set(), set())
    path.write_text('{}')
    tracker.anomaly_context['precomputed'] = market([12.3, 13.5, 14.8, 16.2, 17.8, 19.55, 21.4, 23.4])
    tracker.build_snapshot()
    assert live.anomaly_pins == (RQ,)
    now[0] += 59
    assert not live._pins_need_reconnect(set(), set())
    now[0] += 1
    assert not live._pins_need_reconnect({RQ}, set())
    assert not live._pins_need_reconnect(set(), set())
    assert set(live._select_ws_tier(Mock(available=100*gw.MIB), [])[1]) == {RQ, '600000.XSHG'}


def test_price_window_roll_span_and_independent_resets():
    a = market([10.] * 12).stocks[STD]
    tomorrow = '2026-12-15'
    # A suspension leaves two valid bars spanning four market sessions tomorrow.
    a.a1_anchors = (a.a1_anchors[0], rules.Window(DATES[-3], 1., 1000., 2),
                    rules.Window(DATES[-2], 1., 1000., 3))
    rolled, state = rules._roll_price_anchors(a, 11., 1010., RANK, DAY, tomorrow, {'S2+': DAY})
    assert rolled.a1_anchors == (rules.Window(tomorrow, 1., 1010., 1), rules.Window(DAY, 1.1, 1000., 2))
    assert state.sev_reset_day == tomorrow and len(rolled.s2_anchors) == 1
    assert len(rolled.s3_anchors) == len(a.s3_anchors) + 1
    assert rolled.price_ratios[0] == (11., 10.) and a.pre_close == 10.


def test_hot_boundary_never_reconnects_and_urgent_requests_are_sticky(db, tmp_path, monkeypatch):
    live = gw.GoldenWindowLiveRunner(db, {}, {}, Mock(), Mock(), cache_dir=tmp_path, reports_dir=tmp_path)
    now = [0]
    monkeypatch.setattr(gw, 'wall', Mock(monotonic=lambda: now[0]))
    hot = [dict(code=f'600{i:03}.XSHG', estimated=True) for i in range(26)]
    radar = dict(today_severe=[], tomorrow_severe=[], multi_anomaly={}, hot_deviations=hot)
    for _ in range(77):
        now[0] += 60
        hot[24], hot[25] = hot[25], hot[24]
        live.anomaly_pins = pinned_codes(radar)
        assert not live._pins_need_reconnect(set(), set())
        assert len(radar['hot_deviations']) == 26

    guard = Mock(available=100*gw.MIB)
    for minute, i in enumerate((24, 25, 24, 25)):
        now[0] += 60
        radar['today_severe'] = [hot[i]]
        live.anomaly_pins = pinned_codes(radar)
        assert live._pins_need_reconnect(set(), set()) == (minute < 2)
        _, pool = live._select_ws_tier(guard, [RQ])
        assert not live._pins_need_reconnect({RQ}, set(pool))
    assert set(pool) == {RQ, hot[24]['code'], hot[25]['code']}


@pytest.mark.parametrize('closes,price,expected', [
    ([10, 10.7, 11.4, 12.2, 13, 13.5], 14, False),  # 40%, no limit-up
    ([10, 10.5, 11.55, 12, 12.6, 13.3], 13.99, False),
    ([10, 10.7, 11.4, 12.2, 13], 14.3, True),  # today's first limit-up
    ([10, 10.5, 11.55, 12, 12.6, 13.3], 14, True),  # fourth prior session
    ([10, 11, 11.55, 12, 12.6, 13.3], 14, False),  # fifth prior session
])
def test_hot_deviation_threshold_and_five_sessions(closes, price, expected):
    m = market(closes)
    marks = {INDEX: dict(price=1000)}
    seed = evaluate_anomaly_radar(m, RANK, {}, marks, premarket=True)
    assert seed['estimated_watch'][0]['code'] == RQ and not seed['hot_deviations']
    radar = evaluate_anomaly_radar(m, RANK, {RQ: quote(price, closes[-1])}, marks)
    assert bool(radar['hot_deviations']) is expected
