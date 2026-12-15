"""Readouts from completed WS batches. No provider or mail dependencies."""
from array import array
from bisect import bisect_left
from collections import defaultdict, deque
from dataclasses import replace
from datetime import date, time, timedelta
import json
import logging
import math
import os
from pathlib import Path
from statistics import median
from tempfile import NamedTemporaryFile
from threading import Lock, Thread
from time import monotonic

from .anomaly_radar import (STATUTORY_INDICES, attach_radar, build_preview_anomaly_radar,
                            evaluate_anomaly_radar, load_anomaly_watchlists, pinned_codes, stock_quote_stale)
from .common import DataError, TZ, at
from .providers.base import to_standard_code
from .surge_factors import INDEX_NAMES, QuoteTick

BOARD_INDICES = {**INDEX_NAMES, '000688.XSHG': '科创50'}
QUOTA = ('estimated_bytes_mb', 'server_used_mb', 'server_limit_mb')
WINDOWS = {'speed_3s': (2, 3, 6), 'speed_1m': (45, 60, 75), 'speed_5m': (270, 300, 330)}
LATENCY = {'count': 'samples', 'median_ms': 'median', 'p95_ms': 'p95', 'max_ms': 'max',
           'min_ms': 'min', 'within_3s_pct': 'within_3s_pct', 'within_1s_pct': 'within_1s_pct'}


def local(dt):
    return dt.astimezone(TZ) if dt.tzinfo else dt.replace(tzinfo=TZ)


def iso(dt):
    return local(dt).isoformat(timespec='milliseconds')


def write_board(reports_dir, day, snapshot):
    if date.fromisoformat(day).isoformat() != day:
        raise ValueError('非标准日期')
    folder = Path(reports_dir) / day
    if folder.is_symlink():
        raise OSError('拒绝写入符号链接日期目录')
    folder.mkdir(parents=True, exist_ok=True)
    data = json.dumps(snapshot, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
    target = folder / 'live_board.json'
    tmp = NamedTemporaryFile(dir=folder, mode='w', encoding='utf8', delete=False)
    try:
        with tmp:
            tmp.write(data)
        os.replace(tmp.name, target)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
    return target


class DayLatency:
    """Exact 0.1 ms histogram for the day, bounded independently of feed volume."""

    def __init__(self):
        self.bins = array('I', [0]) * 600001
        self.blocks = array('I', [0]) * 601
        self.count = self.fast = self.on_time = 0
        self.low, self.high = 60000, 0

    def add(self, lag):
        index = round(lag * 10)
        self.bins[index] += 1
        self.blocks[index // 1000] += 1
        self.count += 1
        self.fast += lag <= 1000
        self.on_time += lag <= 3000
        self.low, self.high = min(self.low, lag), max(self.high, lag)

    def _at(self, rank):
        for block, size in enumerate(self.blocks):
            if rank < size:
                start = block * 1000
                for i in range(start, min(start + 1000, len(self.bins))):
                    if rank < self.bins[i]:
                        return i / 10
                    rank -= self.bins[i]
            rank -= size

    def supplement(self, stats):
        # The original runner keeps only 4,000 arrivals. Preserve its quantile
        # convention and prefer its results while it still covers the day.
        n = self.count
        result = dict(stats or {})
        if not n:
            return result
        result.update(min_ms=self.low, within_1s_pct=round(self.fast * 100 / n, 1))
        if n > (result.get('samples') or result.get('count') or 0):
            result.update(count=n, median_ms=self._at(n // 2), p95_ms=self._at(int(n * .95)),
                          max_ms=self.high, within_3s_pct=round(self.on_time * 100 / n, 1))
        return result


def trading_minutes(dt):
    seconds = dt.hour * 3600 + dt.minute * 60 + dt.second
    # 同花顺口径：09:25 不出量比，09:30:10 按 1 分钟保护，
    # 09:31:30 为 1.5 分钟，扣除午休后 13:01:30 为 121.5 分钟。
    if seconds < 9*3600 + 30*60:
        return None
    morning_sec = min(7200, max(0, seconds - (9*3600 + 30*60)))
    afternoon_sec = min(7200, max(0, seconds - 13*3600))
    return max(1.0, (morning_sec + afternoon_sec) / 60.0)


def _positive(value):
    return value if type(value) in (float, int) and value > 0 and math.isfinite(value) else None


def history_adjustment(pre_close, previous):
    """Rebase yesterday's adjusted prices once, never historical volume."""
    if _positive(previous) and _positive(pre_close) and abs(pre_close-previous) > previous*.002:
        return pre_close / previous
    return 1.


def covered_market(anchors, quotes, seed):
    """Reuse the background shortlist, but always include every current quote."""
    codes = set(quotes)
    for key in ('estimated_watch', 'hot_deviations', 'today_severe', 'tomorrow_severe'):
        codes.update(r['code'] for r in seed.get(key, ()))
    codes.update(seed.get('by_code', {}))
    codes.update(seed.get('watch_codes', ()))
    selected = {}
    for code in codes:
        if isinstance(code, str) and code.endswith(('.XSHG', '.XSHE')):
            std = to_standard_code(code)
            if std in anchors.stocks:
                selected[std] = anchors.stocks[std]
    return replace(anchors, stocks=selected)


class LiveBoardTracker:
    def __init__(self, db, sanbanzu_all=None, *, day=None, static_meta=None, anomaly_context=None, anomaly_anchors=None):
        self._state_lock = Lock()
        self._generation = 0
        self._reset(db, sanbanzu_all, day, static_meta, anomaly_context, anomaly_anchors)

    @property
    def generation(self):
        return self._generation

    def _reset(self, db, sanbanzu_all, day, static_meta=None, anomaly_context=None, anomaly_anchors=None):
        self._generation += 1
        self.anomaly_pins = ()
        self.anomaly_context = anomaly_context
        self.anomaly_anchors = anomaly_anchors
        self.statutory_benchmarks = {}
        self.invalid_references = {}
        self._radar = None
        self._input_version = 0
        self._radar_due = 0
        self._radar_worker = None
        self.static_meta = static_meta or {}
        self.minutes = defaultdict(list)
        self.db = db
        self.sbz = sanbanzu_all or {}
        self.day = str(day) if day else None
        self.history = defaultdict(lambda: deque(maxlen=150))
        self.first = {}
        self.latest = {}
        self.spark = defaultdict(lambda: deque(maxlen=60))
        self.index_tape = deque(maxlen=80)
        self.latency_series = deque(maxlen=120)
        self._last_series_ts = None
        self.long_history = defaultdict(list)
        self.stats = {}
        self.meta = dict(mode='live', is_demo=False, updated_at=None, tier='full', subscribed_count=0,
                         frames=0, quota=dict.fromkeys(QUOTA))

    def retain_channels(self, accepted):
        self._input_version += 1
        # After reconnect, only confirmed stock channels can supply live rankings.
        for code in self.invalid_references.keys() - accepted:
            del self.invalid_references[code]
        for code in self.statutory_benchmarks.keys() - accepted:
            del self.statutory_benchmarks[code]
        for code in self.latest.keys() - accepted - BOARD_INDICES.keys():
            del self.latest[code]
            self.spark.pop(code, None)
            self.history.pop(code, None)
            self.long_history.pop(code, None)
            self.first.pop(code, None)

    def _stock(self, q, row, stamp):
        code = q.code
        meta = self.db.by_obid.get(code, {})
        sb = self.sbz.get(code, {})
        curated = meta.get('layer') == 'L1_CURATED'
        identity = '三板组先锋' if sb else {
            'S级': '核心老妖', 'A级': '主线人气股'
        }.get(meta.get('v4_tier'), '主线联动股' if curated else '沪深个股')
        row.update(name=meta.get('name') or sb.get('name') or row['bare_code'],
                   sector=meta.get('v4_sector') or sb.get('sws_l2') or meta.get('sws_l2'),
                   role=meta.get('v4_role'), identity=identity, is_v4=curated,
                   is_sanbanzu=code in self.sbz, sanbanzu_tier=sb.get('tier'),
                   seal_amount=q.seal_amount, limit_up=q.limit_up, limit_down=q.limit_down,
                   is_limit_up=q.is_limit_up, is_limit_down=q.is_limit_down)
        data = self.static_meta.get(code, {})
        floating, total, avg, prior = (_positive(data.get(k)) for k in
                                      ('float_shares', 'total_shares', 'avg_5d_vol', 'close_5d_ago'))
        history = data.get('daily_bars')
        if prior and history and len(history[-1]) >= 3:
            prior *= history_adjustment(q.pre_close, history[-1][2])
        old = self.latest.get(code, {})
        prev = old.get('volume')
        vol = q.volume
        delta = vol - prev if prev is not None and vol is not None and vol >= prev else None
        move = q.price - old.get('price', q.price)
        bid, ask = q.bid_vol_sum, q.ask_vol_sum
        minutes = trading_minutes(local(q.tick_time))
        valid_depth = bid is not None and ask is not None and bid >= 0 and ask >= 0 and bid + ask > 0
        row.update(
            board_tag='创' if code.startswith('30') else '科' if code.startswith('68') else '主',
            weibi_pct=(bid-ask)/(bid+ask)*100 if valid_depth else None,
            now_vol_lots=round(delta/100, 1) if delta is not None else None,
            now_vol_dir='up' if move > 0 else 'down' if move < 0 else 'flat',
            total_vol_lots=vol/100 if vol is not None else None,
            amplitude_pct=(q.high-q.low)/q.pre_close*100 if row['low'] and row['high'] and q.high >= q.low else None,
            open_gain_pct=(q.open_price-q.pre_close)/q.pre_close*100 if _positive(q.open_price) else None,
            float_shares=floating, total_shares=total, float_mv=floating and floating*q.price,
            total_mv=total and total*q.price, is_margin=data.get('is_margin'),
            turnover_pct=vol/floating*100 if floating and vol is not None else None,
            vol_ratio=vol/(avg/240*minutes) if avg and minutes and vol is not None else None,
            gain_5d_pct=(q.price-prior)/prior*100 if prior else None)
        points = self.history[code]
        while points and stamp - points[0][0] > 360:
            points.popleft()
        # 150 fast ticks may cover less than a minute. Preserve exact tick times
        # for the long windows and search only the two nearest candidates.
        long_points = self.long_history[code]
        del long_points[:bisect_left(long_points, (stamp - 330,))]
        elapsed = stamp - self.first.setdefault(code, stamp)
        for key, (low, target, high) in WINDOWS.items():
            prev = None
            if target == 3 or elapsed >= target:
                candidates = points
                if target != 3:
                    pos = bisect_left(long_points, (stamp - target,))
                    candidates = long_points[max(0, pos-1):pos+1]
                prev = min((p for p in candidates if low <= stamp - p[0] <= high),
                           key=lambda p: abs(stamp - p[0] - target), default=None)
            row[key + '_pct'] = (q.price - prev[1]) / prev[1] * 100 if prev and prev[1] > 0 else None
        points.append((stamp, q.price))
        long_points.append(points[-1])

    def ingest(self, quotes, received_at, *, mode='live', is_demo=False, tier='full',
               subscribed_count=0, frames=0, latency_stats=None, quota_usage=None):
        day = local(received_at).date().isoformat()
        if self.day and day < self.day:
            return
        if self.day is None:
            self.day = day
        elif day != self.day or (self.meta['updated_at'] and self.meta['mode'] != mode):
            with self._state_lock:
                self._reset(self.db, self.sbz, day)
        self._input_version += 1
        quota = {k: round(v / 1048576, 2) if v is not None else None
                 for k, v in zip(QUOTA, quota_usage or (None,) * 3)}
        self.meta = dict(mode=mode, is_demo=is_demo or mode == 'preview', updated_at=iso(received_at),
                         tier=tier, subscribed_count=subscribed_count, frames=frames, quota=quota)
        self.stats = latency_stats or {}
        samples = []
        for q in quotes:
            dt, code = local(q.tick_time), q.code
            if (dt.date().isoformat() != day or dt.time() < time(9, 25) or q.is_virtual_auction
                    or not _positive(q.price)
                    or not code.endswith(('.XSHG', '.XSHE'))):
                continue
            tick = iso(dt)
            if code in self.latest and tick <= self.latest[code]['tick_time']:
                continue
            if tick < self.invalid_references.get(code, {}).get('tick_time', ''):
                continue
            if not _positive(q.pre_close):
                if code not in BOARD_INDICES and code not in STATUTORY_INDICES:
                    self.invalid_references[code] = dict(tick_time=tick, price=q.price)
                    self.latest.pop(code, None)
                continue
            self.invalid_references.pop(code, None)
            arrival = local(q.received_at or received_at)
            lag = round((arrival - dt).total_seconds() * 1000, 1)
            t = dt.strftime('%H:%M:%S')
            if 0 <= lag <= 60000:
                samples.append(dict(t=t, code=code, lag_ms=lag))
            row = dict(code=code, bare_code=code[:6], price=q.price, pre_close=q.pre_close,
                       gain_pct=q.gain_pct, tick_time=tick, received_at=iso(arrival), lag_ms=lag)
            row.update(change_pts=q.price-q.pre_close, high=_positive(q.high), low=_positive(q.low),
                       b1=_positive(q.b1), a1=_positive(q.a1), open_price=q.open_price, amount=q.amount, volume=q.volume)
            if code in STATUTORY_INDICES:
                if tick > self.statutory_benchmarks.get(code, {}).get('tick_time', ''):
                    self.statutory_benchmarks[code] = row
                continue
            if code in BOARD_INDICES:
                row.update(name=BOARD_INDICES[code], change_pts=q.price - q.pre_close)
                self.spark[code].append(dict(t=t, tick_time=tick, price=q.price,
                                             gain_pct=q.gain_pct, lag_ms=lag))
                minutes = self.minutes[code]
                if time(9, 30) <= dt.time() <= time(11, 30, 59) or time(13) <= dt.time() <= time(15, 0, 59):
                    if minutes and minutes[-1]['t'] == t[:5]:
                        minutes.pop()
                    last = minutes[-1]['volume'] if minutes else (0 if t[:5] == '09:30' else None)
                    bar = (q.volume-last)/100 if last is not None and q.volume is not None and q.volume >= last else None
                    mean = (sum(p['price'] for p in minutes)+q.price)/(len(minutes)+1)
                    minutes.append(dict(t=t[:5], price=q.price, avg_price=mean, volume=q.volume, bar_vol=bar))
                    self.spark[code][-1]['avg_price'] = mean
                self.index_tape.appendleft(row.copy())
            else:
                self._stock(q, row, dt.timestamp())
                row['book'] = [dict(b1=b, bid_volume=bv, a1=a, ask_volume=av)
                               for b, bv, a, av in q.order_book or [(q.b1, q.b1_v, q.a1, q.a1_v)]]
                if row['speed_3s_pct'] is not None:
                    self.spark[code].append(dict(t=t, speed_3s_pct=row['speed_3s_pct']))
            self.latest[code] = row
        stamp = received_at.timestamp()
        if samples and (mode == 'preview' or not self.latency_series or stamp - self._last_series_ts > 2.5):
            self._last_series_ts = stamp
            self.latency_series.append(next((s for s in samples if s['code'] in BOARD_INDICES), samples[0]))

    def _latency(self):
        values = sorted(s['lag_ms'] for s in self.latency_series)
        n = len(values)
        result = dict.fromkeys(LATENCY)
        result.update(count=n, series=list(self.latency_series))
        if n:
            result.update(median_ms=median(values), p95_ms=values[math.ceil(.95*n)-1],
                          min_ms=values[0], max_ms=values[-1])
            for sec in (1, 3):
                result[f'within_{sec}s_pct'] = round(100 * sum(v <= sec*1000 for v in values)/n, 2)
        for key, alias in LATENCY.items():
            value = self.stats.get(key, self.stats.get(alias))
            if value is not None:
                result[key] = value
        return result

    def build_snapshot(self):
        feeds = {c[-4:]: q['tick_time'] for c, q in self.statutory_benchmarks.items()}
        stocks = sorted((r.copy() for c, r in self.latest.items() if c not in BOARD_INDICES
                         and not stock_quote_stale(r, self.meta['updated_at'], feed_time=feeds.get(c[-4:]))),
                        key=lambda r: -r['gain_pct'])
        rankings = dict(gain=stocks[:25], drop=stocks[::-1][:25])
        for key in WINDOWS:
            field = key + '_pct'
            rankings[key] = sorted((r for r in stocks if r[field] is not None),
                                   key=lambda r: -r[field])[:25]
        counts = dict(tracked_stocks=len(stocks), up=sum(r['gain_pct'] > 0 for r in stocks),
                      down=sum(r['gain_pct'] < 0 for r in stocks), flat=sum(r['gain_pct'] == 0 for r in stocks),
                      limit_up=sum(r['is_limit_up'] for r in stocks), limit_down=sum(r['is_limit_down'] for r in stocks))
        indices = []
        for code, name in BOARD_INDICES.items():
            card = dict.fromkeys('price pre_close change_pts gain_pct open_price amount volume tick_time received_at lag_ms'.split())
            card.update(code=code, bare_code=code[:6], name=name, sparkline=list(self.spark[code]), minutes=list(self.minutes[code]))
            indices.append(card | self.latest.get(code, {}))
        board = dict(schema_version=1, day=self.day, **self.meta, latency=self._latency(),
                    latest_tick_time=max((r['tick_time'] for r in self.latest.values()), default=None),
                    indices=indices, index_tape=sorted(self.index_tape, key=lambda r: r['tick_time'], reverse=True),
                    counts=counts, stocks=stocks, rankings=rankings)

        # Keep per-stock history out of rankings and the broadcast payload.
        board['surge_history'] = {r['code']: list(self.spark[r['code']]) for r in stocks}
        ctx = self.anomaly_context or {}
        anchors = ctx.get('precomputed') or self.anomaly_anchors
        if anchors and anchors.day == self.day and not board['is_demo']:
            run = (self.day, self.meta['mode'], self.generation, self._input_version)
            args = (run, ctx, anchors, self.latest | self.invalid_references,
                    self.statutory_benchmarks.copy(), board['updated_at'])
            if (not ctx.get('background') or monotonic() >= self._radar_due) and not (self._radar_worker and self._radar_worker.is_alive()):
                self._radar_due = monotonic()+1
                if ctx.get('background'):
                    try:
                        self._radar_worker = Thread(target=self._refresh_radar, args=args, daemon=True)
                        self._radar_worker.start()
                    except RuntimeError:
                        self._radar_worker = None
                else:
                    self._refresh_radar(*args)
            radar = self._radar
            if radar and radar.get('input_version') != run[-1]:
                # A slow worker may finish after the next WS batch. Reprice
                # covered rows against this batch, including both benchmarks.
                try:
                    radar = self._evaluate_radar(*args, shortlist=radar)
                except (ValueError, TypeError, KeyError, OSError, DataError):
                    radar = None
            if radar and radar.get('day') == self.day and run == (self.day, self.meta['mode'], self.generation, self._input_version):
                attach_radar(board, radar)
                self.anomaly_pins = pinned_codes(radar)
            else:
                board['radar_pending'] = True
        return board

    def _evaluate_radar(self, run, ctx, anchors, quotes, benchmarks, updated, *, shortlist=None):
        watch = load_anomaly_watchlists(ctx['data_dir']) if ctx.get('data_dir') else ctx.get('watchlists')
        rank = ctx.get('rank')
        if rank is None:
            from .anomaly import build_calendar_rank
            last = date.fromisoformat(anchors.day)
            rank = build_calendar_rank(start_day=(last-timedelta(days=60)).isoformat(), end_day=anchors.day)
        seed = ctx.get('initial') or shortlist or self._radar
        if ctx.get('public_fallback') and seed:
            from .ref_quotes import supplement_radar
            quotes, benchmarks, updated = supplement_radar(anchors.day, updated, quotes, benchmarks, seed)
        universe = len(anchors.stocks)
        if shortlist and quotes:
            anchors = covered_market(anchors, quotes, shortlist)
        radar = evaluate_anomaly_radar(
            anchors, rank, quotes, benchmarks, ctx.get('official_notices'), watch,
            notice_status=ctx.get('notice_status'), updated_at=updated,
            premarket=not quotes and bool(updated and updated[11:16] < '09:25'))
        # Keep only the inputs needed for read-only recomputation of S1.
        recent = set(list(rank)[max(0, rank[anchors.day]-9):rank[anchors.day]+1])
        radar['notice_inputs'] = [{k: n.get(k) for k in ('code', 'day', 'rule', 'start')}
                                  for n in ctx.get('official_notices') or () if isinstance(n, dict)
                                  and n.get('day') in recent and (n.get('rule') == 'A1+' or n.get('day') == anchors.day)]
        radar['estimated_count'] += universe - len(anchors.stocks)
        radar.update(input_version=run[-1], universe=universe,
                     public_quotes={c: q for c, q in quotes.items() if q.get('quote_source') == '公开行情'
                                    and c not in radar['unavailable']})
        if ctx.get('data_dir'):
            path = Path(ctx['data_dir'])/'anomaly_watch_lists.json'
            if path.is_file() and not path.is_symlink():
                radar['watch_mtime_ns'] = path.stat().st_mtime_ns
        return radar

    def _refresh_radar(self, run, ctx, anchors, quotes, benchmarks, updated):
        try:
            radar = self._evaluate_radar(run, ctx, anchors, quotes, benchmarks, updated)
            pins = pinned_codes(radar)
        except Exception as exc:
            radar = None
            logging.getLogger(__name__).warning('异动雷达暂不可用（%s）', type(exc).__name__)
        with self._state_lock:
            if run[:3] != (self.day, self.meta['mode'], self.generation):
                return
            self._radar = radar
            if radar is not None and run[-1] == self._input_version:
                self.anomaly_pins = pins

    def write_snapshot(self, reports_dir, day):
        if day != self.day:
            raise ValueError('日期不匹配')
        return write_board(reports_dir, day, self.build_snapshot())


def build_preview_live_board(db, sanbanzu_all, day, *, static_meta=None):
    pool = db.rq_watchlist('v4')
    featured = [c for c in ('300766.XSHE', '000678.XSHE', '002693.XSHE', '000030.XSHE', '002268.XSHE')
                if c in db.by_obid]
    codes = list(dict.fromkeys(featured + sorted(sanbanzu_all or {})[:15] + pool[:75]))
    from .board_static import demo_meta
    bases = dict(zip(BOARD_INDICES, (3632, 11563, 2474, 4220, 1328)))
    bases.update({code: 8 + (j*17 % 65) for j, code in enumerate(codes)})
    if '002268.XSHE' in codes:
        bases['002268.XSHE'] = 23.40
    meta = demo_meta(day, bases)
    if static_meta is not None:
        static_meta.update(meta)
    board = LiveBoardTracker(db, sanbanzu_all, day=day, static_meta=meta)
    start = at(day, '14:30:00')
    for i in range(1, 121):
        dt = start + timedelta(seconds=3*i)
        lag = 2600 if i in (37, 96) else 350 + (i*391 + i*i*23) % 1551
        quotes = []
        for j, (code, base) in enumerate(zip(BOARD_INDICES, (3632, 11563, 2474, 4220, 1328))):
            gain = (.28, -.17, .42, .12, -.26)[j] + .13*math.sin(i/13+j) + .04*math.sin(i/3+j) + i*.001
            quotes.append(QuoteTick(code, dt, round(base*(1+gain/100), 2), base,
                                    amount=(3000+i)*(j+2)*55000000, volume=(3000+i)*10000000,
                                    open_price=base*1.001, high=base*1.008, low=base*.993))
        for j, code in enumerate(codes):
            base = bases[code]
            gain = 3*math.sin(j+i/55) + 1.2*math.cos(i/19+j) + .2*math.sin(i+j)
            gain = {0: 3 + max(0, i-113)*1.2, 1: 10, 2: 6-i*.13, 3: 2+i*.06}.get(j, gain)
            cap = .2 if code.startswith(('30', '68')) else .1
            price = round(base*(1+gain/100), 2)
            if code == '002268.XSHE':
                price = round(base+1.18*i/120+.12*math.sin(i*math.pi/20), 2)
            vol = (3000+i)*(15000+j*530)
            quotes.append(QuoteTick(code, dt, price, base, amount=base*vol, volume=vol,
                                    open_price=base,
                                    high=max(price, round(base*1.04, 2), board.latest.get(code, {}).get('high', 0)),
                                    low=min(price, round(base*.97, 2), board.latest.get(code, {}).get('low', base)),
                                    a1=None if j == 1 else price+.01, a1_v=0 if j == 1 else 120000,
                                    bid_vol_sum=5500000+j*30000, ask_vol_sum=0 if j == 1 else 3200000+j%9*800000,
                                    limit_up=round(base*(1+cap), 2),
                                    limit_down=round(base*(1-cap), 2), b1=price, b1_v=5000000))
        board.ingest(quotes, dt+timedelta(milliseconds=lag), mode='preview', is_demo=True,
                     frames=i, subscribed_count=len(quotes), quota_usage=(i*65536, None, 256*1048576))
    snapshot = board.build_snapshot()
    radar = build_preview_anomaly_radar(db, day, snapshot['stocks'], meta)
    return attach_radar(snapshot, radar)
