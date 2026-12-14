"""Offline regression tests for daemon reload and atomic publication."""
import gzip
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from ashare_monitor import golden_windows as gw
from ashare_monitor.board_static import load_static
from ashare_monitor.common import at
from ashare_monitor.storage import Store, _PublishingConnection


@pytest.mark.parametrize('payload', [gzip.compress(b'{'), gzip.compress(b'{}'), gzip.compress(b'{}')[:-3]])
def test_bad_static_is_cache_miss(tmp_path, payload, caplog):
    path = tmp_path / 'cache.gz'
    path.write_bytes(payload)
    assert load_static(path, '2026-12-14') == {}
    assert '未命中' in caplog.text


def test_daemon_reload(tmp_path, monkeypatch, caplog):
    db_path = tmp_path / 'monster_dual_layer_db.json'
    pool = tmp_path / 'sanbanzu_pool.json'

    def update(code, tier):
        db_path.write_text(json.dumps(dict(meta={}, stock_index={code: dict(obid=code, layer='L2')},
                                           layer1_sectors={}, layer2_l2_industries={}, layer2_concepts={})))
        pool.write_text(json.dumps(dict(stocks=[dict(code=code, tier=tier)])))

    update('600001', 'S级')
    args = SimpleNamespace(send_email=False, daily_budget_mb=850, safety_floor_mb=80,
                           golden_reserve_mb=60, ws_scope='v4', ws_sanbanzu_scope='all',
                           db_path=db_path, sanbanzu_pool=pool)
    sdk = Mock()
    sdk.user.get_quota.return_value = dict(bytes_limit=1024*gw.MIB, bytes_used=0)
    sdk.get_trading_dates.return_value = [True]
    current = [at('2026-12-14', '09:05:00')]
    seen = []
    stop = gw.Event()
    monkeypatch.setattr(gw, 'Event', lambda: stop)
    monkeypatch.setattr(gw, '_retry_backfill', lambda *args: True)

    def run(runner, sdk, day, guard):
        assert runner.ws_runner.db is runner.db and runner.ws_runner.sanbanzu == runner.sanbanzu_all
        seen.append((runner.all_stocks, list(runner.sanbanzu_all), list(runner.sanbanzu_s)))
        if len(seen) == 1:
            update('600002', 'A级')
            os.utime(db_path, ns=(1, 1))
            os.utime(pool, ns=(1, 1))
        elif len(seen) == 2:
            db_path.write_text('{')
            pool.write_text('{}')
        else:
            stop.set()
        current[0] += gw.timedelta(days=1)
        return dict(golden_windows=[], ws_frames=0, estimated_bytes_mb=0)

    monkeypatch.setattr(gw.GoldenWindowLiveRunner, '_run_live', run)
    gw.run_daemon(args, dict(reports_dir=tmp_path), gw.MonsterDB(db_path), {}, {},
                  data_dir=tmp_path, reports_dir=tmp_path, ledger_path=tmp_path/'ledger',
                  cache_dir=tmp_path/'cache', clock=lambda: current[0], sdk_factory=lambda: sdk)
    first, second = ['600001.XSHG'], ['600002.XSHG']
    assert seen == [(first, first, first), (second, second, []), (second, second, [])]
    assert caplog.text.count('保留上一有效版本') == 2


def test_atomic_html_failure(tmp_path, monkeypatch):
    dispatcher = gw.GoldenEmailDispatcher(dict(data_dir=tmp_path, reports_dir=tmp_path))
    monkeypatch.setattr(gw, 'render_golden_email', lambda *a, **kw: ('subject', '', '完整内容'))
    folder = tmp_path/'golden_windows'/'2026-12-14'
    folder.mkdir(parents=True)
    target = folder/'am-1234567890.html'
    target.write_text('old')
    monkeypatch.setattr(gw, 'uuid4', lambda: SimpleNamespace(hex='1234567890'))

    def fail(src, dst):
        assert Path(src).parent == folder and dst == target
        assert Path(src).read_text() == '完整内容'
        raise OSError('replace failed')

    with patch.object(gw.os, 'replace', side_effect=fail), pytest.raises(OSError, match='replace failed'):
        dispatcher.dispatch(dict(day=folder.name, window_id='am'), live=False)
    assert list(folder.iterdir()) == [target] and target.read_text() == 'old'
    dispatcher.dispatch(dict(day=folder.name, window_id='am', window_title='am', entry_prices={},
                             entry_times={}, tick_time=None, received_at=None), live=False)
    assert target.read_text() == '完整内容'
    assert set(folder.iterdir()) == {target, target.with_suffix('.json')}


def test_snapshot_commit_and_restart(tmp_path):
    store = Store(tmp_path)
    db = store.db
    with patch.object(db, 'publish', wraps=db.publish) as publish:
        with db:
            db.execute("INSERT INTO cache VALUES ('a', '1')")
            db.commit()
        assert publish.call_count == 1
        with db:
            db.execute("UPDATE cache SET payload='2' WHERE key='a'")
        assert publish.call_count == 2
        with db:
            db.execute('SELECT 1')
        assert publish.call_count == 2
    store.close()
    target = tmp_path/'monitor.readonly.sqlite3'
    # Closing the last connection checkpoints the WAL and may advance the main file.
    os.utime(target, None)
    with patch.object(_PublishingConnection, 'publish', autospec=True) as publish:
        Store(tmp_path).close()
        publish.assert_not_called()
        os.utime(target, ns=(1, 1))
        Store(tmp_path).close()
        publish.assert_called_once()
        target.write_bytes(b'not sqlite')
        Store(tmp_path).close()
        assert publish.call_count == 2


def test_newer_wal_forces_snapshot(tmp_path):
    store = Store(tmp_path)
    try:
        target = tmp_path/'monitor.readonly.sqlite3'
        wal = tmp_path/'monitor.sqlite3-wal'
        newer = target.stat().st_mtime_ns + 1_000_000_000
        os.utime(wal, ns=(newer, newer))
        with patch.object(_PublishingConnection, 'publish', autospec=True) as publish:
            Store(tmp_path).close()
            publish.assert_called_once()
    finally:
        store.close()
