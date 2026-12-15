"""Offline integration checks for board, public fallback and read-only charts."""
from datetime import timedelta
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ashare_monitor import anomaly, ref_quotes, web
from ashare_monitor.anomaly_radar import evaluate_anomaly_radar, save_anchors
from ashare_monitor.board_static import save_static
from ashare_monitor.common import at
from ashare_monitor.live_board import LiveBoardTracker, history_adjustment, write_board
from ashare_monitor.surge_factors import QuoteTick
from tests.test_anomaly_radar import DAY, DATES, INDEX, RANK, RQ, STD, market


def make_tracker(**kwargs):
    return LiveBoardTracker(SimpleNamespace(by_obid={}), day=DAY, **kwargs)


def payload(code, price, pre, tick, *, dirty=False):
    fields = ['']*49
    symbol = ref_quotes.to_tencent_symbol(code)
    fields[1:7] = ['样本', code[:6], str(price), str(pre), str(pre), '1980283']
    fields[30] = tick.strftime('%Y%m%d%H%M%S')
    fields[33:36] = [str(price), str(pre), '9.97/1980283/2036810207']
    fields[37] = '203681'
    fields[47:49] = ['99' if dirty else str(anomaly.calc_limit_up_price(pre)), str(anomaly.calc_limit_down_price(pre))]
    return 'v_'+symbol+'="'+'~'.join(fields)+'";'


def test_reference_radar_batch_bound_precision_and_rejection(monkeypatch):
    t = at(DAY, '15:00:00')
    fetch = Mock(return_value=payload(RQ, 12.01, 12, t))
    monkeypatch.setattr(ref_quotes, '_cache', {})
    result = ref_quotes.fetch_public_reference_quotes(
        [RQ, INDEX, *[f'{i:06}.XSHE' for i in range(120)]], radar=True, clock=lambda:t, fetcher=fetch)
    assert len(fetch.call_args.args[0].split(',')) == 80
    row = result['quotes'][RQ]
    assert [row[k] for k in ('amount','volume','limit_up','limit_down','high','low')] == [
        2036810207, 198028300, 13.2, 10.8, 12.01, 12]
    seed = dict(estimated_watch=[dict(code=RQ)])
    for invalid in [dict(row, limit_up=99), dict(row, price=14),
                    dict(row, tick_time=(t-timedelta(days=1)).isoformat()),
                    dict(row, tick_time=(t+timedelta(minutes=1)).isoformat())]:
        monkeypatch.setattr(ref_quotes, 'fetch_public_reference_quotes', Mock(return_value=dict(quotes={RQ:invalid})))
        assert not ref_quotes.supplement_radar(DAY, t, {}, {}, seed)[0]


def test_ws_priority_and_read_only_public_fill(tmp_path, monkeypatch):
    t = at(DAY, '15:00:00')
    m = market([8.4, 9., 9.9, 10.6, 11.3, 12.], (6, 3))
    seed = evaluate_anomaly_radar(m, RANK, {}, {})
    tracker = make_tracker(anomaly_context=dict(precomputed=m, rank=RANK, initial=seed, public_fallback=True))
    batch = Mock(return_value=dict(quotes={}))
    monkeypatch.setattr(ref_quotes, 'fetch_public_reference_quotes', batch)
    tracker.ingest([], t)
    board = tracker.build_snapshot()
    assert not board['anomaly_radar']['hot_deviations']
    assert board['anomaly_radar']['estimated_watch'][0]['stock_estimated']
    assert batch.call_args.kwargs['background']
    batch.return_value = dict(quotes=ref_quotes.parse_tencent_payload(
        payload(RQ, 12.01, 12, t)+payload(INDEX, 1001, 1000, t), t))
    fresh = tracker.build_snapshot()['anomaly_radar']
    assert fresh['coverage_count'] == 1
    assert fresh['benchmarks'][INDEX]['quote_source'] == '公开行情'
    assert fresh['hot_deviations'][0]['quote_source'] == '公开行情'
    tracker.ingest([QuoteTick(RQ, t, 12.05, 12, limit_up=13.2, limit_down=10.8)], t)
    assert tracker.build_snapshot()['anomaly_radar']['by_code'][RQ]['price'] == 12.05
    save_anchors(tmp_path/'data'/'anomaly_anchors'/(DAY+'.json.gz'), m, RANK, [])
    path = write_board(tmp_path/'reports'/'golden_windows', DAY, board)
    app = web.Dashboard(tmp_path)
    monkeypatch.setattr(web, 'selected_day', lambda d: d or DAY)
    files = {p:p.stat().st_mtime_ns for p in tmp_path.rglob('*')}
    live = app.live_board(DAY)['live_board']['anomaly_radar']
    assert live['hot_deviations'][0]['price'] == 12.01 and 'public_quotes' not in live
    assert app.stock_chart(RQ, DAY, False)['kline']['bars'][-1]['volume'] == 198028300
    assert files == {p:p.stat().st_mtime_ns for p in tmp_path.rglob('*')}
    path.write_text(json.dumps(dict(board, mode='preview')))
    batch.reset_mock()
    app.live_board(DAY)
    batch.assert_not_called()


def test_reprice_pending_and_mixed_stale_rows():
    from dataclasses import replace
    t = at(DAY, '10:00:00')
    m = market([10., 11., 12.], (6, 3))
    m.stocks['000721.SZ'] = replace(m.stocks[STD], code='000721.SZ')
    tr = make_tracker(anomaly_context=dict(precomputed=m, rank=RANK, initial=evaluate_anomaly_radar(m, RANK, {}, {})))
    tr.ingest([QuoteTick(c, t, 12.01, 12, limit_up=13.2, limit_down=10.8)
               for c in [RQ, '000721.XSHE']] + [QuoteTick(INDEX,t,1001,1000)], t)
    old = tr.build_snapshot()['anomaly_radar']
    tr._radar_worker = Mock()
    tr._radar_worker.is_alive.return_value = True
    tr._radar = None
    assert tr.build_snapshot()['radar_pending']
    tr._radar = old
    t += timedelta(seconds=61)
    tr.ingest([QuoteTick(RQ,t,11.99,12,limit_up=13.2,limit_down=10.8),QuoteTick(INDEX,t,1000,1000)], t)
    b = tr.build_snapshot()
    radar = b['anomaly_radar']
    assert radar['by_code'][RQ]['price'] == b['stocks'][0]['price'] == 11.99
    assert radar['input_version'] > old['input_version']
    assert '000721.XSHE' in radar['unavailable'] and '000721.XSHE' not in radar['by_code']
    assert radar['coverage_count'] == 1 and radar['universe'] == 2


@pytest.mark.parametrize('reference', [5, 9.5, 4.75])
def test_ex_rights_price_only_rebase(tmp_path, reference):
    t = at(DAY, '14:59:00')
    bars = [[d, 9, 8 if i == 0 else 10, 11, 7, 12300] for i,d in enumerate(DATES[-6:-1])]
    meta = {RQ:dict(daily_bars=bars, close_5d_ago=8)}
    tr = make_tracker(static_meta=meta)
    tr.ingest([QuoteTick(RQ,t,reference,reference,volume=20000,open_price=reference,
                         high=reference,low=reference)], t)
    board = tr.build_snapshot()
    assert board['stocks'][0]['gain_5d_pct'] == pytest.approx(25)
    save_static(tmp_path/'data'/'board_static'/(DAY+'.json.gz'),DAY,meta)
    write_board(tmp_path/'reports'/'golden_windows',DAY,board)
    app = web.Dashboard(tmp_path)
    for _ in range(2):
        result = app.stock_chart(RQ, DAY, False)['kline']['bars']
        assert result[-2]['close'] == reference and result[-2]['volume'] == 12300
        assert [result[0][k] for k in ('open','close','high','low')] == pytest.approx(
            [p*reference/10 for p in (9,8,11,7)])
        assert result[-1]['volume'] == 20000 and result[-1]['close'] == reference
    assert history_adjustment(10.01,10) == 1


def test_tick_on_both_sides_and_field_whitelist():
    assert anomaly._first_trigger_tick(26.51,100) == 26.52
    assert anomaly._first_trigger_tick(26.51,-50) == 26.50
    bad = dict(secret='NOT_PUBLIC')
    obj = dict(estimated_watch=[dict(code=RQ, quote_source='公开行情', theoretical_trigger_price=bad, **bad)],
               notice_status=dict(failed_days=[DAY, 'NOT_PUBLIC',bad]), watch_updated_at=bad)
    output = web.public_board(dict(anomaly_radar=obj))['anomaly_radar']
    assert 'NOT_PUBLIC' not in json.dumps(output) and output['notice_status']['failed_days'] == [DAY]


def test_closing_notice_overlay_from_sealed_snapshot(tmp_path, monkeypatch):
    from contextlib import closing
    from ashare_monitor.storage import Store
    root = tmp_path/'data'
    t = at(DAY, '15:01:00')
    m = market([10., 11., 12.], (6, 3))
    prior = [dict(code=STD, day=DATES[-i], start=DATES[-i-2], rule='A1+') for i in (6,3)]
    tracker = make_tracker(anomaly_context=dict(precomputed=m, rank=RANK, official_notices=prior))
    tracker.ingest([QuoteTick(RQ,t,12,12,limit_up=13.2,limit_down=10.8),
                    QuoteTick(INDEX,t,1000,1000)],t)
    saved = tracker.build_snapshot()
    assert saved['anomaly_radar']['by_code'][RQ]['s1_confirmed_count'] == 2
    write_board(tmp_path/'reports'/'golden_windows',DAY,saved)
    save_anchors(root/'anomaly_anchors'/(DAY+'.json.gz'),m,RANK,[])
    with closing(Store(root)) as store, store.db:
        store._write_official_notices([dict(day=DAY, code=STD, rule='A1+', start=DAY)])
        store.db.execute('INSERT INTO official_notice_days VALUES (?,1)',(DAY,))
    monkeypatch.setattr(ref_quotes, 'fetch_public_reference_quotes', Mock(return_value=dict(quotes={})))
    files = {p:p.stat().st_mtime_ns for p in tmp_path.rglob('*')}
    radar = web.Dashboard(tmp_path).live_board(DAY)['live_board']['anomaly_radar']
    assert radar['by_code'][RQ]['s1_confirmed_count'] == 3
    assert radar['by_code'][RQ]['tomorrow_s1_count'] == 3
    assert 'notice_inputs' not in radar
    assert files == {p:p.stat().st_mtime_ns for p in tmp_path.rglob('*')}


def test_cached_public_quote_does_not_request_ws_channels():
    from ashare_monitor.anomaly_radar import pinned_codes
    row = dict(code=RQ, quote_source='公开行情')
    assert not pinned_codes(dict(today_severe=[row], tomorrow_severe=[row], multi_anomaly={'near_s2':[row]}))


def test_public_minute_merge_preserves_real_minute(tmp_path, monkeypatch):
    monkeypatch.setattr(web, 'selected_day',lambda d:d or DAY)
    row = dict(code=RQ, price=9.98, pre_close=10.05, tick_time=at(DAY,'15:00:00').isoformat(),
               minutes=[dict(t='15:00',price=9.98,avg_price=None,bar_vol=None)])
    write_board(tmp_path/'reports'/'golden_windows',DAY,dict(day=DAY,mode='live',stocks=[row]))
    monkeypatch.setattr(web,'_fetch_kline',lambda _: {})
    monkeypatch.setattr(web,'_fetch_minute',lambda _:dict(day=DAY,points=[
        dict(t='15:00',price=9.97,avg_price=10.285449,bar_vol=50555)]))
    chart = web.Dashboard(tmp_path).stock_chart(RQ, DAY, True)
    assert chart['minute']['points'] == [dict(t='15:00',price=9.98,avg_price=10.285449,bar_vol=50555)]
