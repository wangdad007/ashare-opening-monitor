"""Offline only. HTTP tests bind loopback, provider and mail are replaced."""
import argparse
from contextlib import closing
from datetime import timedelta
from http.client import HTTPConnection
import json
import time
from pathlib import Path
from threading import Thread
from unittest.mock import Mock, patch

import pytest

from ashare_monitor import golden_windows as gw
from ashare_monitor.common import at
from ashare_monitor.live_board import LiveBoardTracker, build_preview_live_board, trading_minutes, write_board
from ashare_monitor.monster_db import MonsterDB
from ashare_monitor.surge_factors import INDEX_NAMES, QuoteTick
from ashare_monitor.web import Dashboard, make_server

DAY = '2026-12-14'
START = at(DAY, '09:30:00')
CODE = '300766.XSHE'
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope='module')
def db():
    return MonsterDB(ROOT / 'data/monster_dual_layer_db.json')


def feed(board, seconds, price=10, **kwargs):
    dt = START + timedelta(seconds=seconds)
    board.ingest([QuoteTick(CODE, dt, price, 10, **kwargs)], dt)


def test_nearest_and_missing(db):
    board = LiveBoardTracker(db)
    for second, price in [(0, 10), (45, 11), (59, 12)]:
        feed(board, second, price)
    assert board.latest[CODE]['speed_1m_pct'] is None
    for second, price in [(240, 12), (244, 11), (297, 13), (298, 10), (299, 10)]:
        feed(board, second, price)
    assert board.latest[CODE]['speed_5m_pct'] is None
    feed(board, 300, 14)
    row = board.latest[CODE]
    assert [row[k] for k in ('speed_3s_pct', 'speed_1m_pct', 'speed_5m_pct')] == pytest.approx([100/13, 2/12*100, 40])


@pytest.mark.parametrize('field,low,high', [('speed_3s_pct', 2, 6), ('speed_1m_pct', 45, 75),
                                            ('speed_5m_pct', 270, 330)])
def test_inclusive_windows(db, field, low, high):
    for gap in (low-.1, low, high, high+.1):
        board = LiveBoardTracker(db)
        feed(board, 0)
        feed(board, 360-gap, 11)
        feed(board, 360, 12)
        assert board.latest[CODE][field] == (pytest.approx(100/11) if low <= gap <= high else None)


def test_invalid_ticks_rollover_and_bounds(db):
    board = LiveBoardTracker(db, day=DAY)
    feed(board, -301)
    feed(board, 0, is_virtual_auction=True)
    board.ingest([QuoteTick(CODE, START, 10, 0), QuoteTick(CODE, START-timedelta(days=1), 10, 10)], START)
    assert not board.latest
    for i in range(180):
        feed(board, i)
    assert len(board.history[CODE]) == 150
    feed(board, 86400)
    assert board.latest[CODE]['speed_3s_pct'] is None
    assert len(board.latency_series) == 1
    feed(board, 0)
    assert board.day == '2026-12-15'


def test_index_duplicates_and_latency(db):
    board = LiveBoardTracker(db)
    q = QuoteTick(next(iter(INDEX_NAMES)), START, 3600, 3590, received_at=START+timedelta(milliseconds=375))
    board.ingest([q, q], START+timedelta(seconds=3), latency_stats={'samples': 92, 'median': 720})
    snap = board.build_snapshot()
    assert len(snap['index_tape']) == len(snap['indices'][0]['sparkline']) == 1
    assert snap['latency']['count'] == 92 and snap['latency']['median_ms'] == 720
    assert snap['latency']['within_1s_pct'] == 100 and snap['index_tape'][0]['lag_ms'] == 375
    feed(board, 5, received_at=START+timedelta(seconds=66))
    assert len(board.latency_series) == 1


def test_preview_command(db, tmp_path):
    parser = argparse.ArgumentParser()
    gw.add_arguments(parser)
    args = parser.parse_args(['--mode', 'preview', '--date', DAY, '--ledger-path', str(tmp_path/'ledger')])
    with patch.object(gw, 'sdk_connect', side_effect=AssertionError), patch.object(
            gw, '_send_golden_email', side_effect=AssertionError), patch.object(gw, 'RqLiveWsClient', side_effect=AssertionError):
        result = gw.run_command(args, dict(data_dir=str(ROOT/'data'), reports_dir=str(tmp_path/'reports')))
    raw = json.loads(Path(result['live_board']).read_text())
    assert raw == build_preview_live_board(db, gw.load_sanbanzu_pool(args.sanbanzu_pool, 'all'), DAY)
    assert raw['is_demo'] is True and raw['mode'] == 'preview'
    assert raw['frames'] == len(raw['latency']['series']) == 120
    assert len(raw['index_tape']) == 80 and all(len(c['sparkline']) == 60 for c in raw['indices'])
    assert len(raw['stocks']) >= 60 and any(s['seal_amount'] for s in raw['stocks'])
    assert any(s['is_sanbanzu'] for s in raw['stocks'])
    assert all(len(r) == 25 for r in raw['rankings'].values())
    windows = Dashboard(tmp_path).live_board()['golden_windows']
    assert len(windows) == 4 and windows[-1]['limit_up_benchmarks']
    assert all(w['preview_available'] and w['is_demo'] for w in windows)


def test_ws_disk_failure_recovers(db, tmp_path, monkeypatch, caplog):
    sdk, ws, runner = Mock(), Mock(wire_bytes=0), Mock(frames=2)
    runner.latency_stats.return_value = None
    live = gw.GoldenWindowLiveRunner(db, {}, {}, Mock(), runner, cache_dir=tmp_path/'cache',
                                      reports_dir=tmp_path, clock=lambda: START)
    guard = gw.QuotaGuard(lambda: dict(bytes_limit=0, bytes_used=0), daily_budget_mb=850)
    guard.require_initial_quota()
    ws.subscribe.side_effect = lambda channels: {'subscribed': channels}

    def receive():
        if ws.recv_json.call_count == 2:
            live._stop.set()
        return dict(action='feed', channel='tick_'+CODE,
                    data=dict(datetime=START-timedelta(seconds=2-ws.recv_json.call_count), last=12, prev_close=10))

    ws.recv_json.side_effect = receive
    monkeypatch.setattr(gw, 'RqLiveWsClient', Mock(return_value=ws))
    monkeypatch.setattr(gw, 'live_token', lambda: 'fake')
    monkeypatch.setattr(gw, 'wall', Mock(monotonic=Mock(side_effect=iter(range(0, 1000, 4)))))
    replace = gw.os.replace
    calls = []

    def atomic(src, dest):
        calls.append(src)
        assert Path(src).parent == dest.parent and json.loads(Path(src).read_text())['stocks']
        if len(calls) == 1:
            raise OSError('disk')
        replace(src, dest)

    monkeypatch.setattr(gw.os, 'replace', atomic)
    live._run_ws_segment(sdk, DAY, START+timedelta(minutes=1), 'full', [CODE], guard)
    assert runner.process.call_count == 2 and not sdk.mock_calls and ws.subscribe.call_count == 1
    assert '快照更新失败' in caplog.text and len(calls) == 2
    assert [p.name for p in (tmp_path/DAY).iterdir()] == ['live_board.json']


@pytest.fixture
def folder(tmp_path):
    path = tmp_path/'reports'/'golden_windows'/DAY
    path.mkdir(parents=True)
    return path


@pytest.fixture
def http(tmp_path, monkeypatch):
    monkeypatch.delenv('WEB_ACCESS_TOKEN', raising=False)
    server = make_server(tmp_path, 0)
    thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01})
    thread.start()

    def request(path, **headers):
        conn = HTTPConnection('127.0.0.1', server.server_port, timeout=4)
        try:
            conn.request('GET', path, headers=headers)
            res = conn.getresponse()
            return res.status, dict(res.getheaders()), res.read().decode()
        finally:
            conn.close()

    try:
        yield request, server
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_http_telemetry_and_whitelist(http, folder):
    request, _ = http
    for path in ('/live', '/live.js', '/live.css'):
        assert request(path)[0] == 200
    (folder/'ws_telemetry.json').write_text(json.dumps(dict(ws_frames=84, ws_latency_ms=dict(median=800),
        ws_exhausted=True, ws_stop_reason='4003',
        ws_tier_history=[dict(tier='full', token='forbidden', requested_count=8, accepted_count=7,
                              missing_pins=[CODE, 'forbidden'])], server_used_mb=52, password='forbidden')))
    (folder/'0925-a.json').write_text(json.dumps(dict(headline='token=forbidden /tmp/forbidden', active_leaders=[
        dict(name='a@example.org', price=float('nan'), secret='forbidden', sector={'x': 'forbidden'})])))
    (folder/'0925-a.html').write_text('<p>preview</p>')
    status, headers, body = request('/api/live-board')
    assert status == 200 and not any(x in body for x in ('forbidden', '/tmp', '@example', 'NaN'))
    payload = json.loads(body)
    assert not payload['has_live_board'] and payload['has_telemetry']
    assert payload['ws_telemetry']['ws_exhausted'] and payload['ws_telemetry']['ws_stop_reason'] == '4003'
    tier = payload['ws_telemetry']['ws_tier_history'][0]
    assert tier['missing_pins'] == [CODE] and (tier['requested_count'], tier['accepted_count']) == (8, 7)
    assert payload['ws_telemetry']['ws_frames'] == 84 and payload['available_days'] == [DAY]
    status, headers, body = request(payload['golden_windows'][0]['preview_url'])
    assert status == 200 and 'sandbox' in headers['Content-Security-Policy']
    (folder/'live_board.json').write_text(json.dumps(dict(mode='preview', stocks=[
        dict(name='Bearer forbidden', sector='有色金属（黄金/铜/锂矿）'),
        dict(name='顺钠股份', sector='电力资源（柴发/电网/算电协同）')],
        latency=dict(series=[dict(token='forbidden')]), secret='forbidden')))
    live_body = request('/api/live-board')[2]
    assert 'forbidden' not in live_body
    board_text = json.dumps(json.loads(live_body)['live_board'], ensure_ascii=False)
    assert '有色金属（黄金/铜/锂矿）' in board_text and '电力资源（柴发/电网/算电协同）' in board_text
    assert '本地路径已隐藏' not in board_text


def test_no_escape(http, folder, tmp_path):
    request, _ = http
    for name in ('live_board.json', 'ws_telemetry.json', '0925-x.json', '0925-x.html'):
        file = tmp_path/name
        file.write_text('{"headline":"forbidden"}')
        (folder/name).symlink_to(file)
    (folder.parent/'2026-12-15').symlink_to(tmp_path)
    assert json.loads(request('/api/live-board')[2])['available_days'] == []
    for day in (DAY, '2026-12-15', '2026-02-30', '..%2F..'):
        assert request('/preview/golden/'+day+'/0925')[0] == 404
    assert request('/api/live-board?day=..%2F..')[0] == 400
    assert request('/preview/golden/'+DAY+'/9999')[0] == 404


def test_share(http):
    request, server = http
    remote = dict(Host='board.example')
    assert request('/live', **remote)[0] == 403
    server.access_token = 'test-only'
    for path in ('/', '/api/logs', '/api/dashboard', '/api/diagnostics'):
        assert request(path, **remote, **{'X-Access-Token': 'test-only'})[0] == 403
    assert request('/live', **remote)[0] == request('/api/live-board?token=test-only', **remote)[0] == 401
    status, headers, _ = request('/live?token=test-only', **remote)
    assert status == 302 and headers['Location'] == '/live'
    cookie = headers['Set-Cookie']
    assert 'HttpOnly' in cookie and 'SameSite=Lax' in cookie
    assert request('/api/live-board', Cookie=cookie.split(';')[0], **remote)[0] == 200
    assert request('/live.css', **remote, **{'X-Access-Token': 'test-only'})[0] == 200


def test_whole_day_beyond_runner_buffer():
    histogram = gw.DayLatency()
    for _ in range(4000):
        histogram.add(999.9)
        histogram.add(60000)
    stats = histogram.supplement(dict(samples=4000, median=1, p95=1))
    assert stats['count'] == 8000 and stats['p95_ms'] == 60000
    assert stats['within_1s_pct'] == stats['within_3s_pct'] == 50


def test_tier_change_and_mode_isolation(db):
    board = LiveBoardTracker(db)
    feed(board, 1)
    board.retain_channels(set(INDEX_NAMES))
    assert not board.build_snapshot()['stocks']
    feed(board, 2)
    board.ingest([], START+timedelta(seconds=5), mode='preview')
    assert board.build_snapshot()['is_demo'] and not board.latest


def tencent_line(symbol, name, amount='12.34'):
    fields = [''] * 38
    fields[:6] = ['1', name, symbol[2:], '101', '100', '99']
    fields[30] = '20261214093000'
    fields[37] = amount
    return f'v_{symbol}="{"~".join(fields)}";'.encode('gbk')


def test_tencent_symbols_and_gbk():
    from ashare_monitor.ref_quotes import parse_tencent_payload, to_tencent_symbol
    assert to_tencent_symbol(CODE) == 'sz300766'
    assert to_tencent_symbol('000001.XSHG') == 'sh000001'
    for code in ['920001.XBSE', '000001.SH', '000001.XSHG\n', None, '１２３４５６.XSHE', 'x&x']:
        assert to_tencent_symbol(code) is None
    payload = tencent_line('sh000001', '上证指数') + tencent_line('sz300766', '每日互动', '-')
    quotes = parse_tencent_payload(payload, START+timedelta(milliseconds=321))
    assert quotes['000001.XSHG']['amount'] == 123400
    row = quotes[CODE]
    assert row['name'] == '每日互动' and row['amount'] is None
    assert row['lag_ms'] == 321 and row['received_at'].endswith('.321+08:00')
    assert row['tick_time'] == START.isoformat() and row['open_price'] == 99
    assert row['gain_pct'] == row['change_pts'] == 1
    for seconds in [-1, 601, 86400]:
        assert parse_tencent_payload(payload, START+timedelta(seconds=seconds))[CODE]['lag_ms'] is None
    assert not parse_tencent_payload(b'v_sh000001="bad"', START)


def test_reference_ttl_and_network_failure():
    from ashare_monitor import ref_quotes as ref
    now = START
    fetch = Mock(return_value=tencent_line('sz300766', '每日互动'))
    def read(codes):
        return ref.fetch_public_reference_quotes(codes, fetcher=fetch, clock=lambda: now)
    with patch.object(ref, '_cache', {}):
        assert read([CODE, CODE, 'BAD'])['available']
        assert fetch.call_args.args[0].count('sz300766') == 1
        assert 'sh000001' in fetch.call_args.args[0]
        now += timedelta(seconds=1.499)
        assert read(['000001.XSHG', CODE])['quotes'][CODE]['price'] == 101
        assert fetch.call_count == 1
        now += timedelta(milliseconds=1)
        fetch.side_effect = TimeoutError('secret')
        result = read([CODE])
        assert fetch.call_count == 2 and not result['available']
        assert result['error'] == '公开参考行情暂不可用' and result['quotes'] == {}
        fetch.side_effect = None
        fetch.return_value = b'invalid'
        assert not read([f'{i:06}.XSHE' for i in range(100)])['available']
        assert len(fetch.call_args.args[0].split(',')) == 30


def test_reference_background_single_flight():
    from threading import Event
    from ashare_monitor import ref_quotes as ref
    started, release = Event(), Event()
    def fetch(url, timeout):
        started.set()
        assert release.wait(2)
        return tencent_line('sz300766', '每日互动')
    with patch.object(ref, '_cache', {}), patch.object(ref, '_download', side_effect=fetch) as mock:
        worker = Thread(target=ref.fetch_public_reference_quotes, args=([CODE],))
        worker.start()
        try:
            assert started.wait(1)
            assert ref.fetch_public_reference_quotes([CODE], background=True)['refreshing']
            assert mock.call_count == 1
        finally:
            release.set()
            worker.join()
        assert ref.fetch_public_reference_quotes([CODE], background=True)['available']


def test_lunch_board_and_live_priority(tmp_path, folder):
    cache = tmp_path/'data'/'golden_cache'
    stamp = at(DAY, '11:30:00')
    ticks = [QuoteTick(c, stamp, 101, 100, amount=1234, volume=45, open_price=98,
                       received_at=stamp+timedelta(milliseconds=200)) for c in [*INDEX_NAMES, CODE]]
    gw._save_baseline(cache, DAY, '1301_base', ticks)
    (cache/f'{DAY}-1431_base.json.gz').write_bytes(b'bad')
    app = Dashboard(tmp_path)
    payload = app.live_board()
    assert payload['has_cached_board'] and not payload['has_live_board']
    board = payload['live_board']
    assert board['is_cached_baseline'] and not board['is_demo'] and '11:30' in board['cache_label']
    assert [r['code'] for r in board['indices']] == list(INDEX_NAMES)
    card = board['indices'][0]
    assert card['lag_ms'] == 200 and card['change_pts'] == 1 and card['volume'] == 45
    assert board['stocks'][0]['code'] == CODE and board['stocks'][0]['speed_3s_pct'] is None
    (folder/'live_board.json').write_text('{"mode":"live"}')
    payload = app.live_board(DAY)
    assert payload['has_live_board'] and not payload['has_cached_board']
    assert payload['live_board']['mode'] == 'live'


def test_real_report_only_and_cache_escape(tmp_path, folder):
    cache = tmp_path/'data'/'golden_cache'
    cache.parent.mkdir()
    gw._save_baseline(tmp_path/'outside', DAY, '1301_base', [QuoteTick(CODE, START, 10, 9)])
    cache.symlink_to(tmp_path/'outside')
    report = dict(indices={'000001.XSHG': dict(price=100, gain_pct=2)}, is_demo=True)
    (folder/'1431-late.json').write_text(json.dumps(report))
    app = Dashboard(tmp_path)
    assert app.live_board(DAY)['live_board'] is None
    report.update(is_demo=False, active_leaders=[dict(code=CODE, total_amount=888, price=10)])
    (folder/'0932-real.json').write_text(json.dumps(report))
    board = app.live_board(DAY)['live_board']
    assert board['indices'][0]['price'] == 100 and board['stocks'][0]['amount'] == 888
    assert board['cache_label'] == '今日最新黄金窗实盘快照'


def test_reference_http_gate(http, tmp_path):
    from ashare_monitor.web import selected_day
    today = selected_day(None)
    path = tmp_path/'reports'/'golden_windows'/today/'live_board.json'
    path.parent.mkdir(parents=True)
    path.write_text('{"mode":"live"}')
    request, _ = http
    with patch('ashare_monitor.web._fetch_reference', return_value=dict(
            available=True, quotes={CODE: dict(name='Bearer forbidden', price=10)})) as fetch:
        assert json.loads(request('/api/live-board')[2])['reference_quotes'] is None
        assert json.loads(request('/api/live-board?ref=1&day=2001-01-01')[2])['reference_quotes'] is None
        fetch.assert_not_called()
        url = '/api/live-board?ref=1&codes='+CODE
        body = request(url)[2]
        assert 'forbidden' not in body and json.loads(body)['reference_quotes']['quotes'][CODE]['price'] == 10
        assert fetch.call_args.args[0] == [*INDEX_NAMES, CODE]
        path.write_text('{"is_demo":true}')
        assert json.loads(request(url)[2])['reference_quotes'] is None
        assert fetch.call_count == 1


def test_classic_depth_and_metrics(db):
    from ashare_monitor.surge_rq import quote_from_row
    raw = dict(order_book_id=CODE, datetime=START, last=11, prev_close=10, open=10.5,
               high=11, low=9, b1=11, b1_v=100, b2_v=200, b5_v=300,
               asks=[0], ask_vols=[0]*5+[900], volume=500)
    assert quote_from_row(raw).bid_vol_sum is None
    raw.update(b3_v=0, b4_v=0)
    q = quote_from_row(raw)
    assert (q.high, q.low, q.a1, q.a1_v, q.bid_vol_sum, q.ask_vol_sum) == (11, 9, 0, 0, 600, 0)
    assert quote_from_row(dict(raw, b3_v=None, b4_v=None, bid_vol=[100,200,50,50,300,900])).bid_vol_sum == 700
    meta = {CODE: dict(float_shares=50000, total_shares=100000, avg_5d_vol=120000, close_5d_ago=8)}
    tracker = LiveBoardTracker(db, static_meta=meta)
    tracker.ingest([q], START)
    assert tracker.latest[CODE]['weibi_pct'] == 100
    assert tracker.latest[CODE]['a1'] is None
    dt = START+timedelta(minutes=1)
    tracker.ingest([quote_from_row(dict(raw, datetime=dt, volume=1000, last=10, ask_vols=[200,0,0,0,0]))], dt)
    r = tracker.latest[CODE]
    assert (r['board_tag'], r['now_vol_dir']) == ('创', 'down')
    for key, value in dict(weibi_pct=50, now_vol_lots=5, total_vol_lots=10, amplitude_pct=20,
                           open_gain_pct=5, turnover_pct=2, vol_ratio=2, float_mv=500000,
                           total_mv=1000000, gain_5d_pct=25).items():
        assert r[key] == pytest.approx(value)
    tracker = LiveBoardTracker(db)
    feed(tracker, 0)
    for key in 'weibi_pct turnover_pct vol_ratio float_mv total_mv gain_5d_pct now_vol_lots'.split():
        assert tracker.latest[CODE][key] is None


def test_board_minutes(db):
    assert [trading_minutes(at(DAY, t+':00')) for t in ('09:30','11:30','12:30','13:00','15:00')] == [1,120,120,120,240]
    tracker = LiveBoardTracker(db)
    for i in (0, 3, 60):
        dt = START+timedelta(seconds=i)
        tracker.ingest([QuoteTick('000688.XSHG', dt, 1000+i, 1000, volume=i*100)], dt)
    minutes = tracker.build_snapshot()['indices'][-1]['minutes']
    assert len(minutes) == 2 and minutes[-1]['bar_vol'] == 57 and minutes[-1]['avg_price'] == 1031.5


def test_chart_fetchers_offline():
    from ashare_monitor.ref_quotes import fetch_public_minute_chart, fetch_public_kline_chart
    sym = 'sz300766'
    raw = dict(data=dict(date='20261214', data=['0930 10 2 2000', '0931 11 5 5300']),
               qt={sym:['','每日互动','','11','9']}, qfqday=[[DAY,'10','11','12','9','5']])
    for fn, key in [(fetch_public_minute_chart,'points'), (fetch_public_kline_chart,'bars')]:
        fetch = Mock(return_value=json.dumps(dict(data={sym:raw})).encode())
        result = fn(CODE, fetcher=fetch, clock=lambda: START)
        assert result['available'] and result == fn(CODE, fetcher=fetch, clock=lambda: START)
        assert fetch.call_count == 1
        if key == 'points':
            assert result['points'][1] == dict(price=11, t='09:31', avg_price=10.6, bar_vol=3)
            assert result['pre_close'] == 9 and result['day'] == DAY
        else:
            assert result['bars'][0] == dict(date=DAY, open=10, close=11, high=12, low=9, volume=5)
        fetch.side_effect = TimeoutError
        failed = fn(CODE, fetcher=fetch, clock=lambda: START+timedelta(minutes=2))
        assert not failed['available'] and failed[key] == [] and fetch.call_count == 2


def test_chart_local_http(http, tmp_path):
    from ashare_monitor.board_static import save_static
    from ashare_monitor.web import selected_day
    today = selected_day(None)
    folder = tmp_path/'reports'/'golden_windows'/today
    folder.mkdir(parents=True, exist_ok=True)
    tick = dict(code=CODE, price=11, pre_close=10, open_price=10, high=12, low=9,
                tick_time=today+'T09:35:00+08:00', volume=200)
    board = folder/'live_board.json'
    board.write_text(json.dumps(dict(mode='live', stocks=[tick])))
    request, server = http
    url = '/api/stock-chart?ref=1&code='+CODE
    assert request(url+'x')[0] == 400
    server.access_token = 'test-only'
    assert request(url, Host='board.example')[0] == 401
    path = tmp_path/'data'/'board_static'/(today+'.json.gz')
    bars = [['2001-01-02',9,10,11,8,100]]
    meta = {k:dict(daily_bars=bars) for k in (CODE,'399006.XSHE')}
    save_static(path, today, meta)
    with (
        patch('ashare_monitor.web._fetch_kline', return_value=dict(bars=[dict(date='2001-01-02', close=10)])) as k,
        patch('ashare_monitor.web._fetch_minute', return_value=dict(day=today, points=[dict(t='09:30', price=10)])) as m,
    ):
        status, _, body = request(url, Host='board.example', **{'X-Access-Token':'test-only'})
        result = json.loads(body)
        assert status == 200 and result['related_index']['code'] == '399006.XSHE'
        assert result['kline']['source'] == '米筐日线' and result['kline']['bars'][-1]['close'] == 11
        assert result['minute']['source'] == '公开分时 + 米筐实时点'
        k.assert_not_called()
        path.unlink()
        assert json.loads(request(url)[2])['kline']['source'] == '公开参照日K（腾讯）'
        assert k.call_count == 2
        board.write_text(json.dumps(dict(mode='preview', stocks=[tick])))
        save_static(path, today, meta, demo=True)
        k.reset_mock()
        m.reset_mock()
        result = json.loads(request(url)[2])
        assert result['kline']['source'] == '演练合成日K' and len(result['minute']['points']) == 6
        assert result['related_index']['kline']['bars']
        k.assert_not_called()
        m.assert_not_called()


def test_static_cache_and_quota(db, tmp_path, caplog):
    from ashare_monitor.board_static import load_static
    from ashare_monitor.live_board import BOARD_INDICES
    sdk = Mock()
    sdk.get_shares.return_value = [dict(order_book_id=CODE, total=20000, circulation_a=10000)]
    sdk.get_price.return_value = [
        dict(order_book_id=CODE, date=(START-timedelta(days=i)).date(), open=9,
             close=10+i/100, high=12, low=8, volume=i*100) for i in range(64)]
    live = gw.GoldenWindowLiveRunner(db, {}, {}, Mock(), Mock(), cache_dir=tmp_path/'cache',
                                    reports_dir=tmp_path, clock=lambda: START)
    live._prepare_board(sdk, DAY, Mock(), [CODE])
    assert not sdk.mock_calls and '已开盘' in caplog.text
    live.clock = lambda: START-timedelta(minutes=25)
    guard = gw.QuotaGuard(lambda: dict(bytes_limit=0, bytes_used=0), daily_budget_mb=850)
    live._prepare_board(sdk, DAY, guard, [CODE])
    assert not sdk.mock_calls and '配额不足' in caplog.text
    guard.require_initial_quota()
    path = tmp_path/'board_static'/(DAY+'.json.gz')
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(b'broken gzip')
    live._prepare_board(sdk, DAY, guard, [CODE])
    assert '视为未命中' in caplog.text
    cache = load_static(path, DAY)
    assert not cache['is_demo'] and set(cache['stocks']) == {CODE, *BOARD_INDICES}
    r = cache['stocks'][CODE]
    assert len(r['daily_bars']) == 60 and r['daily_bars'][-1][0] < DAY
    assert r['avg_5d_vol'] == 300 and r['close_5d_ago'] == 10.05
    assert r['float_shares'] == 10000 and r['total_shares'] == 20000
    live.live_board.static_meta = {}
    live._prepare_board(sdk, DAY, guard, [CODE])
    assert live.live_board.static_meta[CODE] == r
    assert sdk.get_shares.call_count == 1 and sdk.get_price.call_count == 2
    sdk.get_shares.side_effect = TimeoutError('sensitive')
    live._prepare_board(sdk, '2026-12-15', guard, [CODE])
    assert '跳过行情底表' in caplog.text and 'sensitive' not in caplog.text


def test_chart_history_and_symlink(http, tmp_path):
    from ashare_monitor.board_static import save_static
    request, _ = http
    day = '2020-01-02'
    target = tmp_path/'elsewhere'/f'{day}.json.gz'
    save_static(target, day, {CODE:dict(daily_bars=[[day, 8,9,10,7,1]])})
    root = tmp_path/'data'/'board_static'
    root.mkdir(parents=True)
    (root/target.name).symlink_to(target)
    with patch('ashare_monitor.web._fetch_kline') as k, patch('ashare_monitor.web._fetch_minute') as m:
        url = '/api/stock-chart?ref=1&day='+day+'&code='
        result = json.loads(request(url+CODE)[2])
        assert not result['kline']['bars']
        assert json.loads(request(url+'000688.XSHG')[2])['related_index'] is None
        k.assert_not_called()
        m.assert_not_called()


@pytest.mark.parametrize('interval', [.35, .08])
def test_ws_board_flush_before_strategy(db, tmp_path, monkeypatch, interval):
    elapsed = 0
    ws, runner = Mock(wire_bytes=0), Mock(frames=0)
    runner.latency_stats.return_value = None
    ws.subscribe.side_effect = lambda channels: {'subscribed': channels}
    monkeypatch.setattr(gw, 'RqLiveWsClient', Mock(return_value=ws))
    monkeypatch.setattr(gw, 'live_token', lambda: 'offline')
    monkeypatch.setattr(gw, 'wall', Mock(monotonic=lambda: elapsed))
    live = gw.GoldenWindowLiveRunner(db, {}, {}, Mock(), runner, cache_dir=tmp_path/'cache',
                                    reports_dir=tmp_path, clock=lambda: START+timedelta(seconds=elapsed),
                                    board_flush_interval=interval)
    guard = gw.QuotaGuard(lambda: dict(bytes_limit=0, bytes_used=0), daily_budget_mb=850)
    guard.require_initial_quota()
    path = tmp_path/DAY/'live_board.json'
    events = iter([(0.01, 11), (0.04, 12), (interval, None), (3, None), (6, 13)])
    settlements = []

    def process(quotes, *_):
        settlements.append((elapsed, quotes[0].price))
        runner.frames += 1

    def receive():
        nonlocal elapsed
        if elapsed == interval:
            early = json.loads(path.read_text())
            assert early['stocks'][0]['price'] == 12 and early['frames'] == 0
            assert not settlements
        elif elapsed == 3:
            assert json.loads(path.read_text())['frames'] == 1
        else:
            assert not path.exists()
        elapsed, price = next(events)
        if elapsed == 6:
            live._stop.set()
        if price:
            return dict(action='feed', channel='tick_'+CODE,
                        data=dict(datetime=live.clock(), last=price, prev_close=10))

    runner.process.side_effect = process
    ws.recv_json.side_effect = receive
    live._run_ws_segment(Mock(), DAY, START+timedelta(minutes=1), 'full', [CODE], guard)
    assert settlements == [(3, 12), (6, 13)]
    assert json.loads(path.read_text())['frames'] == 2
    assert ws.subscribe.call_count == 1
    assert all(.02 <= call.args[0] <= .15 for call in ws.sock.settimeout.call_args_list)


def test_board_fast_trend_and_long_windows(db):
    board = LiveBoardTracker(db)
    for i in range(1001):
        feed(board, i*.35, 10+i/1000)
    assert len(board.latency_series) == 120
    assert board.latency_series[0]['t'] < '09:30:20'
    row = board.latest[CODE]
    assert row['price'] == 11
    assert [row[k] for k in ('speed_3s_pct', 'speed_1m_pct', 'speed_5m_pct')] == pytest.approx(
        [(11-start)/start*100 for start in (10.991, 10.829, 10.143)])
    for i in range(5):
        dt = START + timedelta(milliseconds=i*100)
        board.ingest([QuoteTick(CODE, dt, 10, 10)], dt, mode='preview')
    assert len(board.latency_series) == 5


def test_sse_updates_and_shutdown(http, folder, db):
    request, server = http
    path = '/api/live-board/stream?day='+DAY
    assert request('/api/live-board/stream?day=2026-02-30')[0] == 400
    server.max_sse_clients = 1
    board = LiveBoardTracker(db)
    feed(board, 0)
    board.write_snapshot(folder.parent, DAY)
    with closing(HTTPConnection('127.0.0.1', server.server_port, timeout=2)) as conn:
        start = time.monotonic()
        conn.request('GET', path)
        with conn.getresponse() as res:
            assert res.status == 200
            assert res.getheader('Content-Type') == 'text/event-stream; charset=utf-8'
            assert res.getheader('X-Accel-Buffering') == 'no'
            assert res.getheader('Cache-Control') == 'no-cache, no-store, no-transform'
            assert res.getheader('Connection') == 'keep-alive'
            assert res.getheader('Referrer-Policy') == 'no-referrer'
            assert res.getheader('X-Content-Type-Options') == 'nosniff'

            def price():
                assert res.readline() == b'event: board\n'
                line = res.readline()
                assert line.startswith(b'data: ') and res.readline() == b'\n'
                return json.loads(line[6:])['live_board']['stocks'][0]['price']

            assert price() == 10 and time.monotonic()-start < 1
            status, _, body = request(path)
            assert status == 503 and '连接数已达上限' in json.loads(body)['error']
            feed(board, .35, 11)
            start = time.monotonic()
            board.write_snapshot(folder.parent, DAY)
            assert price() == 11
            delay = time.monotonic()-start
            print(f'原子更新至 SSE 第二帧 {delay*1000:.1f} ms')
            assert delay < 1
            server.sse_poll_interval = 30
            start = time.monotonic()
            server.shutdown()
            assert res.readline() == b'' and time.monotonic()-start < 1
            assert server._sse_clients == 0


def test_sse_share_ping_and_disconnect(http):
    request, server = http
    server.access_token = 'test-only'
    server.sse_poll_interval = .01
    server.sse_keepalive_interval = .03
    path = '/api/live-board/stream'
    remote = {'Host': 'board.example'}
    assert request(path, **remote)[0] == 401
    with closing(HTTPConnection('127.0.0.1', server.server_port, timeout=2)) as conn:
        conn.request('GET', path, headers=remote | {'X-Access-Token': 'test-only'})
        with conn.getresponse() as res:
            assert res.status == 200 and res.readline() == b'event: board\n'
            assert json.loads(res.readline()[6:])['day']
            assert res.readline() == b'\n'
            assert res.readline() == b': ping\n' and res.readline() == b'\n'
            assert server._sse_clients == 1
    deadline = time.monotonic()+1
    while server._sse_clients and time.monotonic() < deadline:
        time.sleep(.01)
    assert server._sse_clients == 0


def test_board_signature_stat_only(tmp_path, folder):
    app = Dashboard(tmp_path)
    cache = tmp_path/'data/golden_cache'
    cache.mkdir(parents=True)
    with patch('ashare_monitor.web.read_json', side_effect=AssertionError):
        previous = app.live_board_signature(DAY)
        for file in (folder/'ws_telemetry.json', folder/'0932-a.json', cache/(DAY+'-0925.json.gz')):
            file.write_bytes(b'{}')
            signature = app.live_board_signature(DAY)
            assert signature != previous
            previous = signature
        write_board(folder.parent, DAY, {})
        assert app.live_board_signature(DAY) != previous


@pytest.mark.parametrize('seconds,field', [(3, 'speed_3s_pct'), (60, 'speed_1m_pct'), (300, 'speed_5m_pct')])
def test_speed_uses_window_start_price(db, seconds, field):
    board = LiveBoardTracker(db)
    feed(board, 0, 11)
    feed(board, seconds, 12.1)
    assert board.latest[CODE][field] == pytest.approx(10)
    assert board.latest[CODE]['gain_pct'] == pytest.approx(21)


@pytest.mark.parametrize('clock,minutes', [
    ('09:25:00', None), ('09:30:10', 1), ('09:30:59', 1), ('09:30:03', 1), ('09:31:30', 1.5), ('11:30:00', 120),
    ('12:15:00', 120), ('13:00:00', 120), ('13:01:30', 121.5), ('15:00:00', 240), ('15:10:00', 240)])
def test_volume_ratio_elapsed_time(db, clock, minutes):
    dt = at(DAY, clock)
    assert trading_minutes(dt) == minutes
    board = LiveBoardTracker(db, static_meta={CODE: dict(avg_5d_vol=24000)})
    board.ingest([QuoteTick(CODE, dt, 10, 10, volume=1200)], dt)
    assert board.latest[CODE]['vol_ratio'] == (pytest.approx(12/minutes) if minutes else None)


@pytest.mark.parametrize('bid,ask,expected', [
    (500, 0, 100), (500, None, None), (0, 500, -100), (None, 500, None),
    (0, 0, None), (-1, 500, None), (500, -1, None)])
def test_weibi_requires_both_sides(db, bid, ask, expected):
    board = LiveBoardTracker(db)
    feed(board, 0, bid_vol_sum=bid, ask_vol_sum=ask)
    assert board.latest[CODE]['weibi_pct'] == expected


@pytest.mark.parametrize('case', ['split', 'timeout', 'incomplete', 'invalid', 'empty'])
def test_static_unadjusted_volume(case):
    from ashare_monitor.board_static import collect_static
    sdk = Mock()
    sdk.get_shares.return_value = []
    index = '000001.XSHG'
    dates = ['2026-12-04', '2026-12-07', '2026-12-08', '2026-12-09', '2026-12-10', '2026-12-11']
    bars = [dict(order_book_id=CODE, date=d, open=10, close=10+i, high=16, low=9, volume=200*i)
            for i, d in enumerate(dates)]
    volumes = [dict(order_book_id=CODE, date=d, volume=100*i) for i, d in enumerate(dates)]
    raw = {'split': volumes[::-1], 'timeout': TimeoutError(), 'incomplete': volumes[-4:],
           'invalid': volumes[-4:]+[dict(volumes[1], volume=float('nan'))], 'empty': []}[case]
    if isinstance(raw, list):
        raw.extend([volumes[-1], dict(volumes[-1], date=DAY, volume=99999),
                    dict(volumes[-1], date='2026-12-15', volume=99999)])
    other = '000678.XSHE'
    sdk.get_price.side_effect = [bars + [dict(b, order_book_id=other) for b in bars], raw]
    data = collect_static(sdk, DAY, [CODE, other], [index])
    assert data[other]['avg_5d_vol'] is None
    row = data[CODE]
    assert sdk.get_price.call_args_list[0].kwargs['adjust_type'] == 'pre'
    sdk.get_price.assert_called_with([CODE, other], start_date='2026-11-30', end_date='2026-12-13',
                                     frequency='1d', adjust_type='none', fields=['volume'])
    assert row['daily_bars'][-1][-1] == 1000 and row['close_5d_ago'] == 11
    assert row['avg_5d_vol'] == (300 if case == 'split' else None)
    assert row['volume_basis'] == ('none' if case == 'split' else 'unavailable')


@pytest.mark.parametrize('start,end,visible', [('09:25:00','09:29:59',True), ('11:30:00','13:00:30',True),
                                             ('11:29:30','13:00:31',False), ('15:00:00','17:30:00',True)])
def test_expiry_counts_trading_seconds_only(db, start, end, visible):
    tracker = LiveBoardTracker(db)
    t = at(DAY, start)
    tracker.ingest([QuoteTick(CODE, t, 10, 10)], t)
    tracker.ingest([], at(DAY, end))
    board = tracker.build_snapshot()
    assert bool(board['stocks']) == bool(board['rankings']['gain']) == visible
    assert board['counts']['tracked_stocks'] == int(visible)


def test_remote_peer_cannot_spoof_loopback(tmp_path, monkeypatch):
    with make_server(tmp_path, 0, host='0.0.0.0', access_token='', trusted_proxy=False) as server:
        accept = server.get_request
        monkeypatch.setattr(server, 'get_request', lambda: (accept()[0], ('192.0.2.1', 1234)))
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01})
        thread.start()

        def status(path, host='127.0.0.1'):
            with closing(HTTPConnection('127.0.0.1', server.server_port, timeout=3)) as conn:
                conn.request('GET', path, headers={'Host': host, 'X-Forwarded-For': '127.0.0.1',
                                                   'X-Access-Token': 'test-only'})
                response = conn.getresponse()
                response.read()
                return response.status

        try:
            for host in ('127.0.0.1', 'localhost:8765', '[::1]', 'board.example'):
                assert status('/api/dashboard', host) == status('/live', host) == 403
            server.trusted_proxy = True
            assert status('/live') == status('/api/live-board') == 200
            assert status('/') == status('/api/dashboard') == 403
            server.access_token = 'different'
            assert status('/live') == 401
            server.access_token = 'test-only'
            server.trusted_proxy = False
            assert status('/live') == 200
            assert status('/api/dashboard') == 403
        finally:
            server.shutdown()
            thread.join()


def test_archive_paths_and_business_slashes():
    from ashare_monitor.web import safe_archive_text

    for prefix, path in [('目录', '/Users/foo/bar'), ('日志', '/opt/secret/file'),
                         ('路径', '/home/alice/x'), ('配置', '/etc/hosts'), ('位于', '/tmp/x')]:
        assert safe_archive_text(prefix + path) == prefix + '[本地路径已隐藏]'
    for label in ('有色金属（黄金/铜/锂矿）', 'AI/机器人', '量子科技 / 信创安全', '3/4', '第8/10日'):
        assert safe_archive_text(label) == label


def test_radar_nested_allowlists_and_corrupt_numbers():
    from ashare_monitor.web import public_board, public_window

    bad = '"><rect onload="forbidden">'
    hidden = {'api-key': bad, 'new_internal': bad, 'token': bad}
    row = dict(hidden, code=CODE, price=bad, sector=hidden, scenarios=[dict(hidden, safe_price=10)],
               monitoring=dict(hidden, remaining_days=3), downward_rules=[hidden, 'A1-'])
    radar = dict(hidden, by_code={CODE: row, **hidden}, benchmarks={CODE: row}, unavailable={CODE: row},
                 summary=dict(hidden, alert_stock_count=bad), notice_status=hidden, today_severe=[row],
                 recent_severe=[row], key_monitoring=[row], multi_anomaly=dict(hidden, near_s2=[row]))
    board = public_board(dict(anomaly_radar=radar, stocks=[row], counts=dict(up=True, down=10**400), frames=float('inf')))
    window = public_window(dict(breadth=dict(up=bad, down=2, flat=bad), active_leaders=[row]))
    assert 'forbidden' not in json.dumps([board, window], allow_nan=False)
    assert board['counts']['up'] is board['counts']['down'] is board['frames'] is board['stocks'][0]['price'] is None
    assert window['breadth']['up'] is window['breadth']['flat'] is None
    assert window['breadth']['down'] == 2
    public = board['anomaly_radar']
    assert public['summary']['alert_stock_count'] is None
    assert set(public['by_code']) == {CODE}
    risk = public['by_code'][CODE]
    assert risk['scenarios'][0]['safe_price'] == 10
    assert risk['monitoring'] == {'remaining_days': 3}
    assert risk['downward_rules'] == ['A1-']


@pytest.mark.parametrize('levels', [[1], [1,2,3,4], [1,2,None,4,5], [1,2,-1,4,5],
                                    [1,2,3,4,float('nan')], [float('inf'),2,3,4,5]])
def test_depth_rejects_partial_or_invalid_levels(levels):
    from ashare_monitor.surge_rq import _depth
    for side in ('bid', 'ask'):
        assert _depth({side+'_vols': levels}, side) is None
        assert _depth({side+'_vols': [0]*5}, side) == 0
        assert _depth({side[0]+'1_v': 100}, side) is None


def test_legacy_volume_basis_is_unknown(tmp_path):
    from ashare_monitor.board_static import load_static, save_static
    path = tmp_path/'static.json.gz'
    save_static(path, DAY, {CODE: dict(avg_5d_vol=500, close_5d_ago=8)})
    meta = load_static(path, DAY)['stocks'][CODE]
    assert meta == dict(avg_5d_vol=None, volume_basis='unavailable', close_5d_ago=8)


def test_chart_depth_and_surge_are_bounded_and_whitelisted(db, tmp_path, folder):
    from ashare_monitor.surge_rq import quote_from_row

    tracker = LiveBoardTracker(db)
    for i in range(65):
        dt = START + timedelta(seconds=i*3)
        quote = quote_from_row(dict(order_book_id=CODE, datetime=dt, last=10+i*.01, prev_close=10,
                                    bids=[10, 9, 8, 7, 6], bid_vols=[1, 2, 3, 4, 5],
                                    asks=[11, 12, 13, 14, 15], ask_vols=[10, 20, 30, 40, 50]))
        tracker.ingest([quote], dt)
    snapshot = tracker.build_snapshot()
    snapshot['stocks'][0]['book'][0].update(bid_volume='invalid', internal='private')
    snapshot['surge_history'][CODE][0].update(internal='private')
    (folder/'live_board.json').write_text(json.dumps(snapshot))
    app = Dashboard(tmp_path)
    chart = app.stock_chart(CODE, DAY, False)
    assert len(chart['book']) == 5 and chart['book'][0]['bid_volume'] is None
    assert chart['book'][-1] == dict(b1=6, bid_volume=5, a1=15, ask_volume=50)
    assert len(chart['surge']) == 60
    assert chart['surge'][-1]['speed_3s_pct'] == pytest.approx(.01/10.63*100)
    assert 'private' not in json.dumps(chart)
    public = app.live_board(DAY)['live_board']
    assert 'surge_history' not in public and 'book' not in public['stocks'][0]


@pytest.mark.parametrize('reason', ['4003', 'quota_reserve'])
def test_quota_stop_keeps_board_and_golden_worker_alive(db, tmp_path, monkeypatch, reason):
    runner = Mock(frames=0, results=[])
    runner.latency_stats.return_value = {}
    live = gw.GoldenWindowLiveRunner(db, {}, {}, Mock(), runner, cache_dir=tmp_path,
                                    reports_dir=tmp_path, clock=lambda: START)
    feed(live.live_board, 0)
    live.live_board.write_snapshot(tmp_path, DAY)
    path = tmp_path / DAY / 'live_board.json'
    original = path.read_bytes()
    guard = gw.QuotaGuard(lambda: dict(bytes_limit=1024*gw.MIB, bytes_used=0), 960, 40)
    guard.refresh()
    ws = Mock(wire_bytes=0)
    ws.subscribe.side_effect = gw.WsQuotaExceeded(4003)
    factory = Mock(return_value=ws)
    monkeypatch.setattr(gw, 'RqLiveWsClient', factory)
    monkeypatch.setattr(gw, 'live_token', lambda: 'offline')
    if reason == 'quota_reserve':
        guard.record(890*gw.MIB)

    def wait(seconds):
        assert live.ws_exhausted and not live._stop.is_set()
        assert guard.allows(live._reserve_bytes()) and not guard.persistent_degrade
        live._stop.set()

    monkeypatch.setattr(live._stop, 'wait', wait)
    live._ws_loop(Mock(), DAY, guard, [CODE])
    assert factory.call_count == ws.close.call_count == int(reason == '4003')
    assert path.read_bytes() == original and CODE in live.live_board.latest
    telemetry = json.loads((tmp_path / DAY / 'ws_telemetry.json').read_text())
    assert telemetry['ws_exhausted'] and telemetry['ws_stop_reason'] == reason
    assert live._select_ws_tier(Mock(available=900*gw.MIB), [CODE]) == ('paused', [])
