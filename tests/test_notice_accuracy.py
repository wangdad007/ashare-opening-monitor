from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ashare_monitor import golden_windows as gw
from ashare_monitor.anomaly import build_calendar_rank
from ashare_monitor.anomaly_radar import load_anomaly_watchlists
from ashare_monitor.common import DataError, at
from ashare_monitor.official_notices import OfficialNotice, sync_notices_to_store
from ashare_monitor.providers.demo import DEMO_DAY
from ashare_monitor.providers.rqsdk import RqsdkProvider
from ashare_monitor.storage import Store
from tests.test_rqsdk_provider import LicensedMock


def test_notice_batch_commits_around_gap_and_retry_clears_failure(tmp_path, monkeypatch):
    first, gap, last, next_day = ('2026-12-10', '2026-12-11', '2026-12-14', '2026-12-15')
    dates = [first, gap, last, next_day]
    notices = {d: [OfficialNotice(d, '000721.SZ', 'A1+', '西安饮食', d, d, 22., 'fixture', '')]
               for d in (first, last)}

    def fetch(day, *_):
        # The first day has an independent transaction when the second is fetched.
        if day == gap:
            with closing(Store(tmp_path)) as reading:
                assert reading.get_official_notice_days() == [first]
            raise DataError('公告接口暂不可用')
        return notices[day]

    monkeypatch.setattr('ashare_monitor.official_notices.fetch_official_day', fetch)
    with closing(Store(tmp_path)) as store:
        result = sync_notices_to_store(store, dates[:-1], trading_dates=dates)
        assert result == dict(days=[first, last], notices=2, states=1, failed_days=[gap])
    with closing(Store(tmp_path)) as store:
        assert store.official_notice_status() == dict(
            synced_days=2, latest_date=last, states=1, failed_days=[gap])
        state = store.get_anomaly_states()['000721.SZ']
        assert state['ord_reset_day'] == next_day
        assert state['a1_plus_days'] == [[first, first], [last, last]]

        monkeypatch.setattr('ashare_monitor.official_notices.fetch_official_day', lambda *_: [])
        result = sync_notices_to_store(store, [gap], trading_dates=dates)
        assert result['days'] == [gap] and result['notices'] == 0
        assert result['failed_days'] == store.official_notice_status()['failed_days'] == []
        assert store.official_notice_status()['synced_days'] == 3


def test_failed_refresh_preserves_previously_verified_day(tmp_path, monkeypatch):
    day, successor = '2026-12-14', '2026-12-15'
    n = OfficialNotice(day, '000721.SZ', 'A1+', '西安饮食', day, day, 22., 'fixture', '')
    fetch = Mock(side_effect=[[n], DataError('公告接口暂不可用')])
    monkeypatch.setattr('ashare_monitor.official_notices.fetch_official_day', fetch)
    with closing(Store(tmp_path)) as store:
        sync_notices_to_store(store, [day], trading_dates=[day, successor])
        with pytest.raises(DataError, match='暂不可用'):
            sync_notices_to_store(store, [day], trading_dates=[day, successor])
        assert store.get_official_notice_days() == [day]
        assert store.official_notice_status()['failed_days'] == [day]
        assert store.get_anomaly_states()['000721.SZ']['ord_reset_day'] == successor


def test_display_metadata_cutoff_is_separate_from_strategy(tmp_path, monkeypatch):
    current = at(DEMO_DAY, '09:30:00')
    monkeypatch.setattr('ashare_monitor.providers.rqsdk.now', lambda: current)
    with closing(Store(tmp_path)) as store:
        sdk = LicensedMock()
        provider = RqsdkProvider({}, store, sdk)
        payload, display = provider.prepare_radar_display(DEMO_DAY)
        assert payload['premarket_reconstructed_at'] == current.isoformat()
        assert set(display.stocks) == {'600519.SH', '002001.SZ'}
        assert provider.anchors is None
        call_count = len(sdk.calls)
        assert provider.prepare(DEMO_DAY) is payload
        assert len(sdk.calls) == call_count
        assert not provider.anchors.stocks
        assert set(provider.anchors.exclusions.values()) == {'证券元数据在决策时点尚不可得'}
        reloaded = RqsdkProvider({}, store, Mock())
        _, restored = reloaded.prepare_radar_display(DEMO_DAY)
        assert set(restored.stocks) == set(display.stocks)
        assert not reloaded.client.mock_calls


@pytest.mark.parametrize('has_budget', [True, False])
def test_intraday_runner_cold_start_respects_quota_and_uses_display_cutoff(tmp_path, monkeypatch, has_budget):
    day = DEMO_DAY
    current = at(day, '10:15:00')
    monkeypatch.setattr('ashare_monitor.providers.rqsdk.now', lambda: current)
    rank = build_calendar_rank(start_day=(date.fromisoformat(day)-timedelta(days=90)).isoformat(), end_day=day)
    required = [d for d in rank if d < day][-30:]
    with closing(Store(tmp_path)) as store, store.db:
        store.db.executemany('INSERT INTO official_notice_days VALUES (?,0)', [(d,) for d in required])
    monkeypatch.setattr('ashare_monitor.official_notices.fetch_official_day',
                        lambda *_: pytest.fail('已验证公告不重复获取'))
    db = SimpleNamespace(rq_watchlist=lambda *_args, **_opts: [])
    live = gw.GoldenWindowLiveRunner(db, {}, {}, Mock(), Mock(), cache_dir=tmp_path/'cache',
                                    reports_dir=tmp_path, clock=lambda: current)
    guard = gw.QuotaGuard(lambda: dict(bytes_limit=0, bytes_used=0), daily_budget_mb=200 if has_budget else 63)
    guard.require_initial_quota()
    sdk = LicensedMock()
    live._prepare_anomaly_radar(sdk, day, guard)
    if has_budget:
        assert set(live.live_board.anomaly_context['precomputed'].stocks) == {'600519.SH', '002001.SZ'}
        assert live.live_board.anomaly_context['public_fallback']
        assert live.live_board.anomaly_context['notice_status']['missing_days'] == []
        assert (tmp_path/'anomaly_anchors'/(day+'.json.gz')).is_file()
        assert guard.estimated_bytes == 64*gw.MIB
        assert not any(call[0]=='snapshot' for call in sdk.calls)
    else:
        assert not live.live_board.anomaly_context and not sdk.calls
        assert guard.estimated_bytes == 0


def test_deploy_watchlist_template_is_readable(tmp_path):
    root = Path(__file__).resolve().parents[1]
    example = root/'deploy/anomaly_watch_lists.example.json'
    (tmp_path/'anomaly_watch_lists.json').write_bytes(example.read_bytes())
    watch = load_anomaly_watchlists(tmp_path)
    assert watch['key_monitoring'][0]['code'] == '603030.SH'
    assert watch['resumption_stocks'][0]['resume_date'] == '2026-12-04'
