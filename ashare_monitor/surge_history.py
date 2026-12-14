"""Bounded real-history replay cache and post-close ledger outcomes."""
from bisect import bisect_left
from collections import defaultdict
from dataclasses import asdict
from datetime import timedelta, time
import gzip
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from .common import DataError, at, digest, now, stamp
from .monster_db import rq_id
from .providers.rqsdk import _records
from .surge_factors import QuoteTick, numeric
from .surge_mailer import ledger_lock, millis, read_ledger
from .surge_rq import LIVE_FIELDS, exchange_time, quote_from_row, safe_call


def _atomic(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, prefix='.surge-', delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(content)
            stream.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def fetch_replay(day, codes, cache_dir, connect):
    path = Path(cache_dir) / f'{day}-{digest(list(codes))[:12]}-v1.json.gz'
    if path.exists():
        with gzip.open(path, 'rt', encoding='utf-8') as stream:
            rows = json.load(stream)
        return [QuoteTick(**dict(row, tick_time=stamp(row['tick_time']))) for row in rows], path, True
    sdk = connect()
    official = safe_call(sdk.get_open_auction_info, codes, day, day, fields=LIVE_FIELDS)
    quotes = {(t.code, t.tick_time): t for row in _records(official) if (t := quote_from_row(row)) }
    live = None
    try:
        live = safe_call(sdk.get_live_ticks, codes, start_dt=f'{day} 09:15:00', end_dt=f'{day} 15:00:05', fields=LIVE_FIELDS)
    except DataError:
        pass  # Historical tick entitlement can differ from the intraday API.
    ticks = [t for row in _records(live) if (t := quote_from_row(row)) and t.tick_time.date().isoformat() == day]
    missing = sorted(set(codes) - {t.code for t in ticks if t.tick_time.time() >= time(9, 30)})
    if missing:
        history = safe_call(sdk.get_price, missing, day, day, frequency='tick', adjust_type='none', fields=LIVE_FIELDS)
        ticks += [t for row in _records(history) if (t := quote_from_row(row)) and t.tick_time.date().isoformat() == day]
    if not ticks:
        raise DataError('米筐未返回所选日期的历史 tick；不写空回放缓存')
    for t in ticks:
        quotes.setdefault((t.code, t.tick_time), t)
    ordered = sorted(quotes.values(), key=lambda t: (t.tick_time, t.code))
    serial = [dict(asdict(t), tick_time=t.tick_time.isoformat()) for t in ordered]
    _atomic(path, gzip.compress(json.dumps(serial, ensure_ascii=False, allow_nan=False).encode()))
    return ordered, path, False


def _minute_outcome(bars, target, entry, *, close=False):
    index = bisect_left(bars, (target,))
    if index == len(bars):
        return None
    ts, price = bars[index]
    if ts - target > (timedelta(0) if close else timedelta(minutes=1)):
        return None
    return {'time': millis(ts), 'price': price, 'return_pct': round((price / entry - 1) * 100, 6)}


def backfill_ledger(path, day, connect, *, clock=now):
    """Backfill real delivered/previewed alerts; return per-horizon success rates."""
    path = Path(path)
    if clock() < at(day, '15:05:00'):
        raise DataError('仅在目标交易日北京时间 15:05 后回填台账')
    summary = {h: {'samples': 0, 'positive': 0} for h in ('5m', '30m', 'close')}
    real = {h: {'samples': 0, 'positive': 0} for h in summary}
    with ledger_lock(path):
        ledger = read_ledger(path)
        eligible = [r for r in ledger if r['day'] == day and r['mode'] in ('snapshot', 'ws', 'golden_live')
                    and r['email_status'] in ('sent', 'partial', 'preview', 'smtp_error') and r.get('entry_prices')]
        ids = sorted({obid for r in eligible for c in r['entry_prices']
                      if (obid := rq_id(c)) and obid.endswith(('.XSHG', '.XSHE'))})
        bars = defaultdict(list)
        if ids:
            sdk = connect()
            for start in range(0, len(ids), 80):
                frame = safe_call(sdk.get_price, ids[start:start + 80], day, day, frequency='1m',
                                  fields=['close'], adjust_type='none', skip_suspended=True)
                for r in _records(frame):
                    ts, price = exchange_time(r.get('datetime')), numeric(r.get('close'))
                    if ts and ts.date().isoformat() == day and price and price > 0:
                        bars[r.get('order_book_id')].append((ts, price))
            for series in bars.values():
                series.sort()
        pending = 0
        updated = 0
        for row in eligible:
            offsets = {'5m': timedelta(minutes=5), '30m': timedelta(minutes=30), 'close': None}
            changed = False
            entries = row.get('entry_times', {})
            for h, offset in offsets.items():
                outcomes = dict(row['outcomes'].get(h) or {})
                for code, entry in row['entry_prices'].items():
                    if code in outcomes or not entry or entry <= 0:
                        continue
                    entry_time = stamp(entries.get(code, row['tick_time']))
                    horizon = entry_time + offset if offset else at(day, '15:00:00')
                    if horizon <= entry_time:
                        continue
                    value = _minute_outcome(bars[rq_id(code)], horizon, entry, close=h == 'close')
                    if not value and horizon <= at(day, '15:00:00') and not (
                            at(day, '11:30:00') < horizon < at(day, '13:00:00')):
                        pending += 1
                    if value:
                        outcomes[code] = value
                        changed = True
                if outcomes:
                    row['outcomes'][h] = outcomes
                    positive = sum(v['return_pct'] > 0 for v in outcomes.values())
                    summary[h]['samples'] += len(outcomes)
                    summary[h]['positive'] += positive
                    if row['email_status'] in ('sent', 'partial'):
                        real[h]['samples'] += len(outcomes)
                        real[h]['positive'] += positive
            updated += changed
        if updated:
            _atomic(path, ''.join(json.dumps(r, ensure_ascii=False, allow_nan=False, separators=(',', ':')) + '\n'
                                  for r in ledger).encode())
    for counts in (*summary.values(), *real.values()):
        counts['positive_rate'] = counts['positive'] / counts['samples'] if counts['samples'] else None
    return {'mode': 'backfill-ledger', 'day': day, 'eligible_alerts': len(eligible), 'updated_alerts': updated, 'pending': pending,
            'outcomes': summary, 'real_outcomes': real, 'ledger': str(path)}
