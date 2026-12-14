"""Daily board inputs. Volume is in shares, ascending bars exclude the session."""
from datetime import date, timedelta
import gzip
import json
import logging
import math
import zlib
import os
from tempfile import NamedTemporaryFile

from .providers.rqsdk import _records
from .surge_factors import numeric

FIELDS = ('open', 'close', 'high', 'low', 'volume')


def _history(bars):
    data = dict(daily_bars=bars[-60:], avg_5d_vol=None, volume_basis='unavailable')
    if len(bars) >= 5:
        data.update(close_5d_ago=bars[-5][2])
    return data


def demo_meta(day, bases):
    dates = []
    cursor = date.fromisoformat(day)
    while len(dates) < 60:
        cursor -= timedelta(days=1)
        if cursor.weekday() < 5:
            dates.insert(0, cursor.isoformat())
    result = {}
    for j, (code, base) in enumerate(bases.items()):
        bars = []
        close = base
        for i, stamp in enumerate(dates):
            start = round(close*(1+.006*math.sin(i+j)), 2)
            close = base if i == 59 else round(base*(1+.05*math.sin((i-59)/5)+.014*math.cos(i+j)), 2)
            bars.append([stamp, start, close, round(max(start, close)*1.012, 2),
                         round(min(start, close)*.989, 2), (32+(i*7+j)%36+j)*1000000])
        result[code] = dict(_history(bars), avg_5d_vol=sum(b[5] for b in bars[-5:])/5,
                            volume_basis='demo', float_shares=(42+j)*10000000, total_shares=(74+j)*10000000)
    return result


def load_static(path, day):
    try:
        if not path or path.parent.is_symlink() or path.is_symlink() or not path.is_file():
            return {}
        with gzip.open(path, 'rb') as stream:
            obj = json.loads(stream.read(16*1024*1024))
        if not isinstance(obj, dict) or not isinstance(obj['stocks'], dict) or not all(
                isinstance(row, dict) for row in obj['stocks'].values()):
            raise ValueError('无效底表结构')
        if obj.get('day', day) == day:
            # Legacy caches may contain an adjusted-volume fallback.
            if not obj.get('is_demo'):
                for row in obj['stocks'].values():
                    if row.get('volume_basis') != 'none':
                        row.update(avg_5d_vol=None, volume_basis='unavailable')
            return obj
    except (OSError, EOFError, zlib.error, ValueError, KeyError, RecursionError) as exc:
        logging.getLogger(__name__).warning('行情底表缓存读取失败，视为未命中 %s (%s)', day, type(exc).__name__)
    return {}


def save_static(path, day, data, demo=False):
    if path.parent.is_symlink():
        raise OSError('拒绝写入符号链接底表目录')
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        try:
            with gzip.GzipFile(fileobj=tmp, mode='wb', compresslevel=3) as stream:
                stream.write(json.dumps(dict(day=day, is_demo=demo, stocks=data), allow_nan=False).encode())
            tmp.close()
            os.replace(tmp.name, path)
        finally:
            if os.path.exists(tmp.name):
                os.unlink(tmp.name)


def collect_static(sdk, day, pool, indices, *, stop=None):
    pool = list(pool)
    today = date.fromisoformat(day)
    end = (today-timedelta(days=1)).isoformat()
    shares = _records(sdk.get_shares(pool, start_date=(today-timedelta(days=10)).isoformat(),
                                     end_date=end, fields=['circulation_a', 'total']))
    if stop is not None and stop.is_set():
        return {}
    codes = sorted(set(pool).union(indices))
    rows = _records(sdk.get_price(codes, start_date=(today-timedelta(days=90)).isoformat(),
                                  end_date=end, frequency='1d', adjust_type='pre', fields=list(FIELDS)))
    histories = {c: {} for c in codes}
    for row in rows:
        code = row.get('order_book_id')
        stamp = str(row.get('date', row.get('datetime')))[:10]
        values = [numeric(row.get(k)) for k in FIELDS]
        if code in histories and stamp < day and None not in values and min(values[:4]) > 0 and values[4] >= 0:
            histories[code][stamp] = [stamp, *values]
    data = {c: _history(sorted(rows.values())) for c, rows in histories.items()}
    for row in sorted(shares, key=lambda r: str(r.get('date'))):
        code = row.get('order_book_id')
        if code in data:
            data[code].update(float_shares=numeric(row.get('circulation_a')), total_shares=numeric(row.get('total')))
    if not any(histories.values()):
        raise ValueError('empty daily history')
    # Only raw shares are comparable to the live cumulative volume.
    if not pool or (stop is not None and stop.is_set()):
        return data
    start = (today-timedelta(days=14)).isoformat()
    try:
        raw = _records(sdk.get_price(pool, start_date=start, end_date=end, frequency='1d',
                                     adjust_type='none', fields=['volume']))
    except Exception:
        return data
    volumes = {code: {} for code in pool}
    for row in raw:
        code = row.get('order_book_id')
        stamp = str(row.get('date', row.get('datetime')))[:10]
        if code in volumes and start <= stamp < day:
            volumes[code][stamp] = numeric(row.get('volume'))
    for code, history in volumes.items():
        recent = [history[d] for d in sorted(history)[-5:]]
        if len(recent) == 5 and all(v is not None and v >= 0 for v in recent):
            data[code].update(avg_5d_vol=sum(recent)/5, volume_basis='none')
    return data
