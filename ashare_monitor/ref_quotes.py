"""Read-only Tencent comparison quotes. No trading or notification dependencies."""
from datetime import datetime, timedelta, timezone
import json
import math
import re
import threading
from urllib.request import urlopen

from .live_board import BOARD_INDICES
from .surge_factors import numeric

TZ = timezone(timedelta(hours=8))
SOURCE = '腾讯公开行情（第三方参考，非同花顺原接口）'
_lock = threading.Lock()
_cache = {}
_pending = set()
_radar_revision = 0


def radar_revision():
    """Wake read-only SSE clients when an asynchronous quote batch arrives."""
    return _radar_revision


def to_tencent_symbol(code):
    if isinstance(code, str) and re.fullmatch(r'[0-9]{6}\.(XSHG|XSHE)', code):
        return ('sh' if code.endswith('XSHG') else 'sz') + code[:6]


def _local(dt):
    return dt.astimezone(TZ) if dt.tzinfo else dt.replace(tzinfo=TZ)


def parse_tencent_payload(text, received_at):
    if isinstance(text, bytes):
        text = text.decode('gbk', errors='replace')
    now = _local(received_at)
    quotes = {}
    for market, bare, body in re.findall(r'v_(sh|sz)([0-9]{6})="([^"\r\n]+)"', text):
        fields = body.split('~')

        def number(i, default=None):
            try:
                value = float(fields[i])
                return value if math.isfinite(value) else default
            except (ValueError, IndexError):
                return default

        price, pre = number(3), number(4)
        if (len(fields) <= 30 or fields[2] != bare or (price or 0) <= 0 or (pre or 0) <= 0
                or not re.fullmatch('[0-9]{14}', fields[30])):
            continue
        try:
            tick = datetime.strptime(fields[30], '%Y%m%d%H%M%S').replace(tzinfo=TZ)
        except ValueError:
            continue
        code = bare + ('.XSHG' if market == 'sh' else '.XSHE')
        lag = (now - tick).total_seconds() * 1000
        lots = number(6)
        amount = number(37)
        amount = amount * 10000 if amount is not None and amount >= 0 else None
        if len(fields) > 35:
            try:
                precise = float(fields[35].split('/')[2])
                if math.isfinite(precise) and precise >= 0:
                    amount = precise
            except (IndexError, ValueError):
                pass
        quotes[code] = dict(code=code, bare_code=bare, name=fields[1], price=price,
                            pre_close=pre, open_price=number(5), tick_time=tick.isoformat(),
                            change_pts=number(31, price-pre), gain_pct=number(32, (price-pre)/pre*100),
                            amount=amount, high=number(33), low=number(34),
                            limit_up=number(47), limit_down=number(48), quote_source='公开行情',
                            volume=lots*100 if lots is not None and 0 <= lots <= 1e15 else None,
                            received_at=now.isoformat(timespec='milliseconds'),
                            lag_ms=round(lag, 1) if now.date() == tick.date() and 0 <= lag <= 600000 else None)
    return quotes


def _download(url, timeout):
    with urlopen(url, timeout=timeout) as response:
        return response.read(256 * 1024)


def fetch_public_reference_quotes(codes, *, timeout=2.5, ttl=1.5, fetcher=None, clock=None,
                                  background=False, radar=False):
    """Serve only fresh results. Web callers start a bounded refresh on cache miss."""
    def now():
        return _local(clock()) if clock else datetime.now(TZ)

    def result(stamp, quotes):
        return dict(available=bool(quotes), source=SOURCE, fetched_at=stamp.isoformat(timespec='milliseconds'),
                    error=None if quotes else '公开参考行情暂不可用', quotes=quotes)

    selected = {} if radar else dict.fromkeys(BOARD_INDICES)
    for code in codes or ():
        if to_tencent_symbol(code):
            selected[code] = None
            if len(selected) == (80 if radar else 30):
                break
    key = (radar, tuple(sorted(selected)))
    stamp = now()
    unavailable = result(stamp, {})
    if not selected:
        return unavailable
    if background:
        unavailable['refreshing'] = True
    with _lock:
        if key in _cache:
            saved, value = _cache[key]
            if saved.date() == stamp.date() and 0 <= (stamp-saved).total_seconds() < ttl:
                return value
            # Slow polling can exceed TTL every time. Mark the previous round
            # explicitly while refreshing, never reuse it across dates or outages.
            grace = max(5, ttl * 2) if radar else 5
            if background and saved.date() == stamp.date() and 0 <= (stamp-saved).total_seconds() <= grace:
                unavailable = dict(value, refreshing=True)
        if key in _pending or len(_pending) >= 4:
            return unavailable
        _pending.add(key)

    def refresh():
        global _radar_revision
        try:
            url = 'https://qt.gtimg.cn/q=' + ','.join(map(to_tencent_symbol, selected))
            payload = (fetcher or _download)(url, timeout=timeout)
            received = now()
            parsed = parse_tencent_payload(payload, received)
            value = result(received, {c: parsed[c] for c in selected if c in parsed})
        except Exception:
            received = now()
            value = result(received, {})
        with _lock:
            _pending.discard(key)
            if len(_cache) >= 64:
                _cache.pop(next(iter(_cache)))
            _cache[key] = received, value
            if radar and value['available']:
                _radar_revision += 1
        return value

    if not background:
        return refresh()
    try:
        threading.Thread(target=refresh, daemon=True).start()
    except RuntimeError:
        with _lock:
            _pending.discard(key)
    return unavailable


_chart_cache = {}
_chart_pending = set()


def _chart(code, count, timeout, ttl, fetcher, clock):
    sym = to_tencent_symbol(code)
    minute = count is None
    field = 'points' if minute else 'bars'
    source = '腾讯公开分时（第三方参照）' if minute else '腾讯公开日K（第三方参照）'
    empty = dict(available=False, source=source, **{field: []})
    if not sym:
        return empty
    now = (clock or (lambda: datetime.now(TZ)))()
    stamp = now.timestamp() if isinstance(now, datetime) else now
    key = (sym, count, fetcher)
    with _lock:
        if key in _chart_cache:
            saved, value = _chart_cache[key]
            if 0 <= stamp-saved < ttl:
                return value
        if key in _chart_pending or len(_chart_pending) >= 8:
            return empty
        _chart_pending.add(key)
    result = empty
    try:
        path = f'minute/query?code={sym}' if minute else f'fqkline/get?param={sym},day,,,{count},qfq'
        payload = (fetcher or _download)('https://web.ifzq.gtimg.cn/appstock/app/'+path, timeout=timeout)
        obj = payload if isinstance(payload, dict) else json.loads(payload)
        raw = obj['data'][sym]
        if minute:
            parsed = _minute(raw, sym, code in BOARD_INDICES)
        else:
            bars = [b for row in raw.get('qfqday') or raw.get('day') or [] if (b := normalize_bar(row))]
            parsed = dict(bars=bars[-count:])
        if parsed[field]:
            result = dict(available=True, source=source, **parsed)
    except Exception:
        pass
    finally:
        with _lock:
            _chart_pending.discard(key)
            if len(_chart_cache) >= 128:
                _chart_cache.pop(next(iter(_chart_cache)))
            _chart_cache[key] = stamp, result
    return result


def normalize_bar(row):
    if not isinstance(row, (list, tuple)) or len(row) < 6:
        return None
    try:
        day = datetime.strptime(str(row[0]), '%Y-%m-%d').date().isoformat()
    except ValueError:
        return None
    values = list(map(numeric, row[1:6]))
    if None in values or min(values[:4]) <= 0 or values[4] < 0:
        return None
    return dict(date=day, **dict(zip(('open', 'close', 'high', 'low', 'volume'), values)))


def _minute(raw, sym, index):
    data = raw['data']
    qt = raw.get('qt', {}).get(sym, [])
    day = str(data.get('date') or (qt[30][:8] if len(qt) > 30 else '')).replace('-', '')
    points, previous, total = [], 0, 0
    for line in data['data']:
        parts = line.split()
        if len(parts) < 3 or not re.fullmatch(r'[0-2][0-9][0-5][0-9]', parts[0]):
            continue
        t = parts[0][:2]+':'+parts[0][2:]
        price, vol = map(numeric, parts[1:3])
        amount = numeric(parts[3]) if len(parts) > 3 else None
        if not price or price <= 0 or not ('09:30' <= t <= '11:30' or '13:00' <= t <= '15:00'):
            continue
        total += price
        avg = total/(len(points)+1) if index else (
            amount/(vol*100) if amount and amount > 0 and vol and vol > 0 else None)
        delta = vol-previous if vol is not None and previous is not None and vol >= previous else None
        points.append(dict(t=t, price=price, avg_price=avg, bar_vol=delta))
        previous = vol
    return dict(points=points, day=datetime.strptime(day, '%Y%m%d').date().isoformat() if day else None,
                name=qt[1] if len(qt)>1 else None, price=numeric(qt[3]) if len(qt)>3 else None,
                pre_close=numeric(qt[4]) if len(qt)>4 else None)


def fetch_public_minute_chart(code, *, timeout=3.0, ttl=10.0, fetcher=None, clock=None):
    return _chart(code, None, timeout, ttl, fetcher, clock)


def fetch_public_kline_chart(code, *, count=80, timeout=3.0, ttl=60.0, fetcher=None, clock=None):
    return _chart(code, max(1, min(320, int(count))), timeout, ttl, fetcher, clock)


def supplement_radar(day, updated, quotes, benchmarks, seed):
    """Read a bounded public batch without blocking or mutating WS inputs.

    Never replace a present stock (including quarantined references). The
    statutory engine validates both price limits again before admitting a row.
    """
    from .anomaly import calc_limit_down_price, calc_limit_up_price, is_mainboard_10cm_code
    from .anomaly_radar import STATUTORY_INDICES, stale_tick
    from .common import DataError, stamp
    from .providers.base import to_standard_code

    if not updated or not seed or seed.get('is_demo'):
        return quotes, benchmarks, updated
    instant = stamp(updated)
    if instant.date().isoformat() != day or (instant.hour, instant.minute) < (9, 25):
        return quotes, benchmarks, updated
    missing = [c for c in STATUTORY_INDICES if not benchmarks.get(c, {}).get('price')
               or benchmarks[c].get('estimated') or stale_tick(benchmarks[c].get('tick_time'), updated)]
    candidates = dict.fromkeys(missing)
    groups = [seed.get('today_severe'), seed.get('tomorrow_severe'),
              *(seed.get('multi_anomaly') or {}).values(), seed.get('hot_deviations'),
              seed.get('estimated_watch')]
    for rows in groups:
        for row in rows or ():
            code = row.get('code') if isinstance(row, dict) else None
            if to_tencent_symbol(code) and code not in quotes and is_mainboard_10cm_code(to_standard_code(code)):
                candidates[code] = None
    if not candidates:
        return quotes, benchmarks, updated
    requested = list(candidates)[:80]
    ttl = 60 if instant.hour >= 15 else 15
    try:
        batch = fetch_public_reference_quotes(requested, radar=True, background=True, timeout=3, ttl=ttl)
    except (OSError, ValueError, RuntimeError):
        return quotes, benchmarks, updated
    extra, marks = {}, {}
    for code, row in batch.get('quotes', {}).items():
        if code not in requested:
            continue
        try:
            tick = stamp(row['tick_time'])
            reference = instant
            # Tencent stamps closing snapshots after 15:00. Compare these
            # against receipt time, never advance an intraday WS snapshot.
            if instant.hour >= 15 and tick > instant:
                received = stamp(row['received_at'])
                if tick <= received + timedelta(seconds=5):
                    reference = received if received.date() == instant.date() else tick
            if stale_tick(tick, reference) or tick.date() != instant.date():
                continue
            price, pre = row['price'], row['pre_close']
            if not all(type(x) in (float, int) and math.isfinite(x) and x > 0 for x in (price, pre)):
                continue
            if code in missing:
                marks[code] = dict(row, quote_source='公开行情')
            else:
                up, down = row['limit_up'], row['limit_down']
                if not (down <= price <= up and abs(up-float(calc_limit_up_price(pre))) <= .005
                        and abs(down-float(calc_limit_down_price(pre))) <= .005):
                    continue
                extra[code] = dict(row, quote_source='公开行情')
            if tick > instant and instant.hour >= 15:
                instant = tick
        except (DataError, ArithmeticError, KeyError, TypeError, ValueError):
            continue
    return quotes | extra, benchmarks | marks, instant.isoformat()
