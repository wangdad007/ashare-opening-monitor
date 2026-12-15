"""Replay public closing prices and exchange notices without external requests."""

from datetime import timedelta
from decimal import Decimal
import json
from pathlib import Path

import pytest

from ashare_monitor import anomaly as rules
from ashare_monitor.anomaly_radar import (
    evaluate_anomaly_radar, load_anomaly_watchlists, stale_tick, stock_quote_stale,
)
from ashare_monitor.common import at
from ashare_monitor.providers.base import to_rq_code


@pytest.fixture(scope='module')
def replay():
    raw = json.loads((Path(__file__).parent / 'fixtures' / 'radar_20261215.json').read_text())
    day = raw['day']
    dates = [d for d, _ in raw['closes']['000002.SH'] if '2026-09-15' <= d <= day]
    dates.append('2026-12-16')
    stocks, stock_quotes, indexes = [], {}, {}
    for code, quote in raw['quotes'].items():
        series = raw['closes'][code]
        daily = [dict(date=d, pre_close=prior, close=close) for (_, prior), (d, close) in zip(series, series[1:])]
        if code in rules.BENCHMARK_BY_EXCHANGE.values():
            indexes[code] = dict(quote, daily=daily)
        else:
            stocks.append(dict(code=code, market='MAIN', name=raw['names'][code], daily=daily,
                               pre_close=quote['pre_close']))
            stock_quotes[to_rq_code(code)] = quote
    market = rules.precompute_market_anchors(dict(day=day, trading_dates=dates, indexes=indexes, stocks=stocks),
                                             official_notices=raw['notices'],
                                             verified_days=[d for d in dates if '2026-10-30' <= d < day])
    return market, rules.build_calendar_rank(dates), stock_quotes, indexes, raw['notices']


def test_kpl_severe_deviation_and_both_spaces(replay):
    market, rank, quotes, indexes, notices = replay
    radar = evaluate_anomaly_radar(*replay, updated_at=at(market.day, '16:20:00'))
    expected = [
        ('000721', 81.73, 10.05, 14.64, 10.98, 11.43, '昨6连板'),
        ('002268', 75.91, 12.51, 18.80, 26.52, 27.68, None),
        ('603370', 74.54, 16.00, 14.54, 41.90, 41.90, '昨4连板'),
        ('002086', 58.29, 27.05, 32.34, 8.46, 8.84, '昨日首板'),
        ('000888', 54.88, 30.59, 28.89, 20.52, 20.52, None),
        ('000555', 52.09, 29.53, 38.49, 18.38, 19.32, None),
        ('002467', 48.59, 37.13, 38.05, 8.30, 8.49, '昨日首板'),
        ('600797', 43.08, 40.94, 46.28, 12.80, 13.37, '昨3连板'),
    ]
    rows = radar['hot_deviations']
    assert len(rows) == 8 and radar['coverage_count'] == 8 and not radar['estimated_watch']
    for row, (code, deviation, today, tomorrow, trigger, next_trigger, streak) in zip(rows, expected, strict=True):
        assert row['bare_code'] == code
        assert row['rule'] == row['tomorrow_rule'] == 'S2+'
        assert round(row['deviation_pct'], 2) == deviation
        assert round(row['today_space_pct'], 2) == today
        assert round(row['tomorrow_space_pct'], 2) == tomorrow
        assert row['trigger_price'] == trigger and row['tomorrow_trigger_price'] == next_trigger
        assert row['tomorrow_trigger_gain_pct'] == row['tomorrow_space_pct']
        assert row['trigger_gain_pct'] == pytest.approx(100 * (trigger / row['pre_close'] - 1))
        assert row['distance_to_trigger_pct'] == pytest.approx(100 * (trigger / row['price'] - 1))
        for prefix in ('', 'tomorrow_'):
            safe = Decimal(str(row[prefix+'safe_price']))
            actual = Decimal(str(row[prefix+'trigger_price']))
            theory = Decimal(str(row[prefix+'theoretical_trigger_price']))
            assert safe < theory <= actual and actual - safe == Decimal('.01')
        assert row.get('yesterday_streak_label') == streak
        assert row['quote_source'] == '公开行情' and not row['estimated']
        assert row is not radar['by_code'][row['code']]
    assert rows[2]['streak_label'] == '5连板'
    assert rows[1]['theoretical_trigger_price'] == pytest.approx(26.5111, abs=.0001)
    assert radar['by_code']['000555.XSHE']['rule'] == 'A1+'
    assert radar['by_code']['000555.XSHE']['deviation_pct'] < 0
    assert {r['bare_code'] for r in radar['recent_severe']} >= {'002685', '002148', '603278', '002724'}


def test_missing_stock_and_one_exchange_isolated(replay):
    market, rank, quotes, indexes, notices = replay
    now = at(market.day, '16:20:00')
    quotes = {code: quote for code, quote in quotes.items() if code != '002268.XSHE'}
    radar = evaluate_anomaly_radar(market, rank, quotes, indexes, notices, updated_at=now)
    official_lists = [radar['today_severe'], radar['tomorrow_severe'], radar['hot_deviations'],
                      *radar['multi_anomaly'].values()]
    assert all(r['code'] != '002268.XSHE' for rows in official_lists for r in rows)
    estimate, = radar['estimated_watch']
    assert estimate['code'] == '002268.XSHE' and estimate['stock_estimated']
    assert estimate['quote_source'] == '昨收估算' and estimate['tomorrow_space_pct'] < 10.5
    assert radar['coverage_count'] == 7 and radar['estimated_count'] == 1
    index = dict(indexes)
    index['000002.SH'] = dict(index['000002.SH'], tick_time=at(market.day, '14:40:00').isoformat())
    radar = evaluate_anomaly_radar(market, rank, quotes, index, notices, updated_at=now)
    assert radar['benchmarks']['000002.XSHG']['stale']
    assert not radar['benchmarks']['399107.XSHE']['stale']
    assert all(r['code'].endswith('.XSHE') for r in radar['hot_deviations'])
    assert len(radar['hot_deviations']) == 5 and radar['summary']['hot_count'] == 5
    assert radar['by_code']['603370.XSHG']['benchmark_estimated']


def test_premarket_estimates_are_a_separate_live_state(replay):
    market, rank, _, _, notices = replay
    preview = evaluate_anomaly_radar(market, rank, {}, {}, notices, premarket=True)
    assert preview['premarket_estimate'] and preview['coverage_count'] == 0
    assert preview['estimated_count'] == len(market.stocks)
    assert preview['estimated_watch'] and all(r['quote_source'] == '盘前估算' for r in preview['estimated_watch'])
    assert preview['hot_deviations'] and not any(not r['estimated'] for r in preview['hot_deviations'])
    active = evaluate_anomaly_radar(market, rank, {}, {}, notices, premarket=False)
    assert not active['premarket_estimate'] and not active['by_code']
    assert not active['today_severe'] and not active['tomorrow_severe'] and not active['hot_deviations']
    assert active['estimated_watch']


def test_price_window_separate_from_s1_progress_and_confirmed_today(replay):
    market, rank, quotes, indexes, notices = replay
    radar = evaluate_anomaly_radar(market, rank, quotes, indexes, [r for r in notices if r['day'] < market.day])
    multi = next(r for r in radar['multi_anomaly']['s1_multi'] if r['bare_code'] == '603370')
    assert multi['s1_start_day'] == '2026-12-10' and multi['s1_window_days'] == 4
    assert multi['price_start_day'] == '2026-12-15' and multi['price_window_days'] == 1
    assert multi['s1_window_limit'] == 10 and multi['price_window_limit'] == 3
    hot = next(r for r in radar['hot_deviations'] if r['bare_code'] == '000888')
    assert (hot['s1_count'], hot['s1_confirmed_count'], hot['s1_projected_count']) == (1, 1, 2)
    assert hot['tomorrow_s1_count'] == 2 and hot['tomorrow_s1_day'] == 5
    radar = evaluate_anomaly_radar(*replay)
    hot = next(r for r in radar['hot_deviations'] if r['bare_code'] == '000888')
    assert (hot['s1_count'], hot['s1_confirmed_count'], hot['s1_projected_count']) == (1, 2, 2)
    missing = [r for r in notices if r['code'] != '000888.SZ']
    radar = evaluate_anomaly_radar(market, rank, quotes, indexes, missing)
    hot = next(r for r in radar['hot_deviations'] if r['bare_code'] == '000888')
    assert (hot['s1_count'], hot['s1_confirmed_count'], hot['s1_projected_count']) == (1, 0, 2)


def test_freshness_tolerates_closing_auction_and_confirmed_seal():
    now = at('2026-12-15', '16:15:00')
    assert not stale_tick(at('2026-12-15', '14:58:59'), now)
    assert stale_tick(at('2026-12-15', '14:58:58'), now)
    assert stale_tick(now-timedelta(days=1), now)
    assert stale_tick(now+timedelta(seconds=6), now)
    now = at('2026-12-15', '14:30:00')
    tick = now-timedelta(seconds=61)
    assert not stale_tick(tick+timedelta(seconds=1), now)
    assert stale_tick(tick, now)
    q = dict(price=11, limit_up=11, limit_down=9, tick_time=tick, b1=11, a1=None)
    assert not stock_quote_stale(q, now, feed_time=now)
    assert stock_quote_stale(q, now, feed_time=tick)
    assert stock_quote_stale(dict(q, a1=11), now, feed_time=now)


def test_watchlist_carries_update_date(tmp_path, replay):
    market, rank, quotes, indexes, notices = replay
    path = tmp_path / 'anomaly_watch_lists.json'
    path.write_text(json.dumps({'updated_at': '2026-12-15', 'key_monitoring': [
        dict(code='603030.SH', name='全筑股份', start_date='2026-12-04', end_date='2026-12-17'),
    ]}))
    radar = evaluate_anomaly_radar(market, rank, quotes, indexes, notices, load_anomaly_watchlists(tmp_path))
    assert radar['watch_updated_at'] == market.day
    assert radar['key_monitoring'][0]['day_index'] == 8


def test_public_batch_recovers_pool_external_and_both_indices(replay, monkeypatch):
    from ashare_monitor import ref_quotes

    market, rank, quotes, indexes, notices = replay
    now = at(market.day, '16:20:00')
    external = {'603370.XSHG','000888.XSHE','002467.XSHE','600797.XSHG'}
    ws = {c: dict(q, quote_source='米筐') for c,q in quotes.items() if c not in external}
    seed = evaluate_anomaly_radar(market, rank, ws, {}, notices, updated_at=now)
    assert not seed['hot_deviations']
    public = {to_rq_code(c):q for c,q in indexes.items()} | {c:quotes[c] for c in external}

    def batch(codes, **options):
        assert options['background'] and options['radar']
        assert set(codes) == set(public)
        return dict(quotes=public)
    monkeypatch.setattr(ref_quotes, 'fetch_public_reference_quotes', batch)
    filled, marks, updated = ref_quotes.supplement_radar(market.day, now, ws, {}, seed)
    result = evaluate_anomaly_radar(market, rank, filled, marks, notices, updated_at=updated)
    rows = result['hot_deviations']
    assert result['coverage_count'] == len(rows) == 8
    assert {r['code'] for r in rows if r['quote_source']=='公开行情'} == external
    assert [round(r['deviation_pct'],2) for r in rows] == [81.73,75.91,74.54,58.29,54.88,52.09,48.59,43.08]


def test_hot_ranking_truncates_after_sorting(replay):
    from dataclasses import replace
    market, rank, quotes, indexes, _ = replay
    a = market.stocks['000721.SZ']
    candidates = {f'000{i:03}.SZ': replace(a, code=f'000{i:03}.SZ') for i in range(1, 51)}
    sample = {to_rq_code(c): dict(quotes['000721.XSHE'], price=9.90+i/100)
              for i,c in enumerate(candidates)}
    radar = evaluate_anomaly_radar(replace(market, stocks=candidates), rank, sample, indexes)
    assert [r['bare_code'] for r in radar['hot_deviations']] == [f'000{i:03}' for i in range(50,10,-1)]


def test_public_backfill_accepts_closing_quotes_after_midnight(replay, monkeypatch):
    from ashare_monitor import ref_quotes
    market, rank, quotes, indexes, notices = replay
    closing = at(market.day, '15:45:00')
    external = {'603370.XSHG'}
    ws = {c: dict(q, quote_source='米筐') for c, q in quotes.items() if c not in external}
    seed = evaluate_anomaly_radar(market, rank, ws, indexes, notices, updated_at=closing)
    next_midnight = '2026-12-16T00:15:00+08:00'
    public = {'603370.XSHG': dict(quotes['603370.XSHG'], tick_time=market.day+'T16:14:33+08:00', received_at=next_midnight)}
    monkeypatch.setattr(ref_quotes, 'fetch_public_reference_quotes', lambda codes, **kw: dict(quotes=public))
    filled, _, updated = ref_quotes.supplement_radar(market.day, closing, ws, indexes, seed)
    assert '603370.XSHG' in filled and filled['603370.XSHG']['quote_source'] == '公开行情'
    assert updated.startswith(market.day + 'T16:14:33')
