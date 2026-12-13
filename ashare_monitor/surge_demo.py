"""Three-second monitor: offline replay, selective snapshots, or live_md push."""
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import date, datetime, time, timedelta
from itertools import groupby
import logging
from pathlib import Path
import socket
import time as wall
from uuid import uuid4

from .common import TZ, DataError, at, live_process_lock, now, read_json
from .monster_db import MonsterDB, rq_id, tier_rank
from .surge_factors import (INDEX_NAMES, LI_FIELDS, SH_INDEX, IndexReversalFactor, KeyTimeWindowFactor,
                            MarketTickContext, ProfessorLiFactorSlot, QuoteTick, RankedQuote,
                            Speed3sSurgeFactor, in_window, load_factor_plugin, numeric)
from .surge_history import backfill_ledger, fetch_replay
from .surge_mailer import SurgeAlertDispatcher, millis
from .surge_quota import QuotaGuard
from .surge_rq import live_token, quote_from_row, safe_call, sdk_connect, snapshot_rows
from .surge_ws import RqLiveWsClient, WsQuotaExceeded

LOG = logging.getLogger(__name__)
SMART_WINDOWS = {'auction': ('09:24:55', '09:26:30'), 'opening': ('09:30:00', '09:35:00'),
                 'afternoon': ('13:00:00', '13:02:00'), 'close': ('14:30:00', '14:32:00')}
LIVE_SESSIONS = (('09:15:00', '09:27:01'), ('09:30:00', '11:30:06'), ('13:00:00', '15:00:06'))


def _core_watchlist(db):
    return sorted(db.rq_watchlist(), key=lambda c: (tier_rank(db.by_obid[c]['v4_tier']), -db.by_obid[c]['lu_cnt'], c))


def load_sanbanzu_pool(path, tier_scope='s'):
    data = read_json(path)
    out = {}
    for item in data.get('stocks') or ():
        if tier_scope == 's' and item.get('tier') != 'S级':
            continue
        obid = rq_id(item.get('obid') or item.get('code'))
        if obid and obid.endswith(('.XSHG', '.XSHE')):
            out[obid] = item
    return out


def _session_interval(day, clock):
    for start, end in LIVE_SESSIONS:
        left, right = at(day, start), at(day, end)
        if clock < right:
            return left, right
    return None


def _auction_match(tick):
    return (not tick.is_virtual_auction and tick.volume is not None and tick.volume > 0
            and in_window(tick.tick_time.time(), '09:25:00', '09:27:00'))


def _quote_row(ranked):
    tick = ranked.tick
    return dict(code=tick.code, price=tick.price, gain_pct=tick.gain_pct,
                speed_pct=ranked.speed_pct, speed_per_sec=ranked.speed_per_sec,
                delta_amount=ranked.delta_amount, interval_s=ranked.interval_s, is_limit_up=tick.is_limit_up,
                is_virtual_auction=tick.is_virtual_auction, virtual_volume=tick.virtual_volume,
                tick_time=millis(tick.tick_time))


class SurgeMonitorRunner:
    def __init__(self, db, dispatcher, *, factors=(), speed=None, mode='replay', source='synthetic', clock=now,
                 extension_provider=None, sanbanzu=None):
        self.db, self.dispatcher = db, dispatcher
        self.mode, self.source, self.clock = mode, source, clock
        self.extension_provider = extension_provider
        self.sanbanzu = dict(sanbanzu or {})
        self.speed = speed or Speed3sSurgeFactor()
        self.key_time, self.index = KeyTimeWindowFactor(self.speed.top_n), IndexReversalFactor(top_n=self.speed.top_n)
        self.plugins = list(factors)
        self.previous = {}
        self.day = None
        self.frames, self.results = 0, []
        self.ws_lags_ms = deque(maxlen=4000)
        self.delivery = None
        self.pending_deliveries = deque()
        self.ws_exhausted = False
        self.replay_id = uuid4().hex if mode == 'replay' else None

    def collect_frame(self, quotes, frame_time, received_at, *, hold_key=False):
        day = frame_time.date()
        if day != self.day:
            self.previous.clear()
            self.day = day
        fresh = {}
        for t in quotes:
            old = fresh.get(t.code) or self.previous.get(t.code)
            age = (frame_time - t.tick_time).total_seconds()
            if t.tick_time.date() == day and -2 <= age and (age <= 12 or
                    (_auction_match(t) and in_window(frame_time.time(), '09:25:00', '09:27:00'))):
                if old is None or t.tick_time > old.tick_time:
                    fresh[t.code] = t
        # Some exchanges timestamp the official print at 09:25:00 and send no more before 09:30.
        # Use it for the 09:25 section, never as a new speed/index tick.
        extensions = self.extension_provider(fresh, frame_time) if self.extension_provider else {}
        ctx = MarketTickContext(frame_time, received_at, fresh, self.previous, extensions=extensions)
        flags = self.speed.evaluate(ctx)
        index = self.index.evaluate(ctx)
        if index:
            tick = fresh.get(SH_INDEX) or fresh['000001.SH']
            index[0].metrics['index_tick_time'] = millis(tick.tick_time)
            index[0].metrics['index_received_at'] = millis(tick.received_at or received_at)
        flags.extend(s for plugin in self.plugins for s in plugin.evaluate(ctx))
        self.previous.update(fresh)
        if not hold_key:
            key_quotes = fresh
            if in_window(frame_time.time(), '09:25:02', '09:27:00'):
                key_quotes = dict(fresh)
                for c, t in self.previous.items():
                    if c not in key_quotes and _auction_match(t):
                        key_quotes[c] = t
            key_ctx = MarketTickContext(frame_time, received_at, key_quotes, rankings=ctx.rankings)
            flags.extend(self.key_time.evaluate(key_ctx))
        self.frames += 1
        return ctx, flags, index

    def emit(self, ctx, signals, coverage):
        if not signals:
            return None
        detect_time = self.clock()
        match_started = wall.perf_counter()
        ranks = {r.code: r for r in ctx.rankings}
        codes = []
        normalized = []
        extensions = {c: dict(ctx.extensions.get(c, {}) or {}) for c in ctx.quotes}
        for signal in signals:
            s = asdict(signal)
            s['codes'] = list(dict.fromkeys(c for value in signal.codes if (c := self.db.normalize(value))))
            if s['trigger_type'] == 'index_reversal' and not s['codes']:
                s['codes'] = [r.code for r in ctx.rankings if r.speed_pct > 0][:self.speed.top_n]
            if not s['codes'] and signal.codes and s['trigger_type'] not in ('index_reversal', 'key_window'):
                continue
            codes.extend(s['codes'])
            for c in s['codes']:
                extensions.setdefault(c, {}).update({k: v for k, v in s['metrics'].items() if k in LI_FIELDS})
            if self.sanbanzu and any(c in self.sanbanzu for c in s['codes']) and '三板组' not in s['label']:
                s['label'] = '【三板组先锋·盯同身位】' + s['label']
            normalized.append(s)
        if not normalized:
            return None
        selected = set(codes)
        display = sorted(selected | {r.code for r in ctx.rankings[:self.speed.top_n]},
                         key=lambda c: (c not in ranks, -ranks[c].speed_pct if c in ranks else 0,
                                        -(self.previous[c].gain_pct or 0) if c in self.previous else 0, c))
        live = {}
        for c, t in self.previous.items():
            age = (ctx.tick_time - t.tick_time).total_seconds()
            if -2 <= age <= 12 or (_auction_match(t) and in_window(ctx.tick_time.time(), '09:25:02', '09:27:00')):
                live[c] = _quote_row(ranks.get(c, RankedQuote(t)))
        matches = {c: self.db.match_stock(c, live) for c in display}
        ranking_rows = []
        for c in display:
            match = matches[c]
            quote = live.get(c, dict.fromkeys(('price', 'gain_pct', 'speed_pct', 'speed_per_sec', 'delta_amount', 'tick_time')))
            sbz = self.sanbanzu.get(c)
            note = match.note if match else ''
            if sbz:
                sbz_tag = f"三板组{sbz.get('tier', '')}({sbz.get('fb_tag', '先锋')})"
                note = f'{sbz_tag}；{note}' if note else sbz_tag
            ranking_rows.append(dict(quote, code=c, name=match.name if match else '—',
                                     layer=('三板组' if sbz and (not match or match.layer != 'L1_CURATED')
                                            else 'V4' if match and match.layer == 'L1_CURATED' else 'L2') if (match or sbz) else None,
                                     tier=(sbz.get('tier') if sbz and (not match or match.layer != 'L1_CURATED')
                                           else match.tier if match else None),
                                     sector=match.sector if match else None,
                                     note=note,
                                     factor_scores={s['factor']: s['score'] for s in normalized if c in s['codes']},
                                     extensions={k: extensions.get(c, {}).get(k) for k in LI_FIELDS}))
        cards = self.db.aggregate_resonance((matches[c] for c in sorted(selected)), live)
        relevant_ticks = [self.previous[c] for c in selected if c in live]
        if any(s['trigger_type'] == 'index_reversal' for s in normalized) and SH_INDEX in live:
            relevant_ticks.append(self.previous[SH_INDEX])
        freshest = max(relevant_ticks, key=lambda t: t.tick_time, default=None)
        # When an index scan was deferred for the wide pair, measure from the original index event.
        index_times = [s['metrics']['index_tick_time'] for s in normalized if 'index_tick_time' in s['metrics']]
        tick_time = min(index_times) if index_times else millis(freshest.tick_time if freshest else ctx.tick_time)
        received_at = min((s['metrics']['index_received_at'] for s in normalized if 'index_received_at' in s['metrics']),
                          default=millis(freshest.received_at if freshest and freshest.received_at else ctx.received_at))
        bundle = dict(day=ctx.tick_time.date().isoformat(), mode=self.mode, source=self.source,
                      coverage=coverage, replay_id=self.replay_id, tick_time=tick_time, received_at=received_at,
                      detect_time=millis(detect_time), match_ms=round((wall.perf_counter() - match_started) * 1000, 3),
                      rankings=ranking_rows, signals=normalized, resonance=cards,
                      indices={c: live[c] for c in INDEX_NAMES if c in live})
        if self.delivery:
            self.pending_deliveries.append(self.delivery.submit(self.dispatcher.dispatch, bundle))
            while self.pending_deliveries and (self.pending_deliveries[0].done() or len(self.pending_deliveries) >= 120):
                self.results.append(self.pending_deliveries.popleft().result())
        else:
            result = self.dispatcher.dispatch(bundle)
            self.results.append(result)
            return result

    def process(self, quotes, frame_time, received_at, coverage):
        ctx, flags, index = self.collect_frame(quotes, frame_time, received_at)
        return self.emit(ctx, [*flags, *index], coverage)

    def replay(self, quotes):
        for bucket, events in groupby(quotes, key=lambda t: int(t.tick_time.timestamp()) // 3):
            batch = list(events)
            # Evaluation clock is the end of the exchange-time bucket; no wall sleeps needed.
            end = datetime.fromtimestamp(bucket * 3 + 3, TZ) - timedelta(microseconds=1)
            self.process(batch, end, self.clock(), '历史/回放精选池')

    def run_live(self, sdk, day, scope, core_limit, wide_scope, guard):
        if self.mode not in ('snapshot', 'ws'):
            raise DataError('仅 snapshot / ws 支持实时监控')
        with live_process_lock(self.dispatcher.cfg['data_dir'], f'surge-{self.mode}'):
            return self._run_live(sdk, day, scope, core_limit, wide_scope, guard)

    def _run_live(self, sdk, day, scope, core_limit, wide_scope, guard):
        if day != self.clock().date().isoformat():
            raise DataError('实时模式仅允许北京时间当日；历史数据请用 replay')
        if not safe_call(sdk.get_trading_dates, day, day):
            raise DataError('米筐交易日历确认当日不开市')
        guard.require_initial_quota()
        small = _core_watchlist(self.db)[:core_limit]
        degraded = [c for c in small if tier_rank(self.db.by_obid[c]['v4_tier']) == 0][:2]
        wide = self.db.rq_watchlist(wide_scope)
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix='surge-mail') as delivery:
            self.delivery = delivery
            try:
                while (session := _session_interval(day, self.clock())) and self.clock().date().isoformat() == day:
                    start, end = session
                    if (delay := (start - self.clock()).total_seconds()) > 0:
                        wall.sleep(min(delay, 30))
                        continue
                    if self.ws_exhausted:
                        break
                    if self.mode == 'snapshot':
                        self.snapshot_session(sdk, end, scope, small, degraded, wide, guard)
                    else:
                        ws_scope = 'v4_s' if scope == 'smart' else scope
                        stocks = self.db.rq_watchlist(ws_scope, extra_codes=tuple(self.sanbanzu))
                        LOG.info('启动 WebSocket 实时流：scope=%s，订阅股票 %s 只（含三板组 %s 只）+ 4 指数，日预算 %.0f MiB',
                                 ws_scope, len(stocks), len(self.sanbanzu), guard.daily_budget / 1024**2)
                        self.ws_session(end, stocks, degraded, guard)
            finally:
                self.delivery = None
                while self.pending_deliveries:
                    self.results.append(self.pending_deliveries.popleft().result())

    def snapshot_session(self, sdk, end, scope, core, degraded, wide, guard):
        continuous = self.db.rq_watchlist(scope) if scope != 'smart' else core
        used_windows = set()
        pair_remaining = 0
        pending_index = []
        next_frame = wall.monotonic()
        errors = 0
        was_degraded = False
        wide_label = '全库沪深' if len(wide) > len(self.db.rq_watchlist()) else 'V4'
        pair_budget = 2 * guard.snapshot_cost(len(wide))
        while self.clock() < end:
            wall.sleep(max(0, next_frame - wall.monotonic()))
            clock = self.clock()
            if clock >= end:
                break
            next_frame = wall.monotonic() + 3
            guard.refresh()
            window = next((w for w, (start, stop) in SMART_WINDOWS.items()
                           if in_window(clock.time(), start, stop)), None)
            # Seed the opening pair just before the official auction print, not two virtual frames.
            due = bool(window and window not in used_windows and
                       (window != 'auction' or clock.time() >= time(9, 24, 59)))
            if scope == 'smart' and not pair_remaining and (due or pending_index):
                if guard.allows(pair_budget, normal=True):
                    pair_remaining = 2
                if due:
                    used_windows.add(window)
            target = wide if pair_remaining else continuous
            cost = guard.snapshot_cost(len(target))
            if not guard.allows(cost, normal=True):
                pair_remaining = 0
                target, cost = degraded, guard.snapshot_cost(len(degraded))
            is_degraded = target is degraded
            if not guard.allows(cost):
                target, cost, is_degraded = [], guard.snapshot_cost(0), True
            if is_degraded and not was_degraded:
                LOG.warning('快照配额保护：降为指数和少量核心 S 级标的')
            was_degraded = is_degraded
            if not guard.allows(cost):
                continue
            guard.record(cost)
            requested = [*INDEX_NAMES, *target]
            try:
                rows = snapshot_rows(sdk, requested)
                errors = 0
            except DataError:
                errors += 1
                pair_remaining = 0
                if errors >= 3:
                    next_frame = wall.monotonic() + min(60, 2 ** min(errors, 6))
                    LOG.warning('米筐快照请求连续失败；退避后重新检查配额')
                continue
            received = self.clock()
            requested_ids = set(requested)
            quotes = [t for row in rows if (t := quote_from_row(row, received)) and t.code in requested_ids]
            before_second = pair_remaining == 2
            pair_remaining = max(0, pair_remaining - 1)
            ctx, flags, index = self.collect_frame(quotes, received, received, hold_key=before_second)
            if before_second:
                pending_index.extend(index)
                index = []
            elif pending_index:
                index = [*pending_index, *index]
                pending_index = []
            elif index and scope == 'smart' and target is not wide and guard.allows(pair_budget, normal=True):
                pending_index = index
                index = []
            scope_label = '降级核心 S 池' if is_degraded else wide_label if target is wide else scope
            self.emit(ctx, [*flags, *index], f'{scope_label} · 请求 {len(target)} 只股票 / 4 指数')

    def ws_session(self, end, stocks, degraded, guard):
        delay = 1
        while self.clock() < end:
            guard.refresh()
            normal = guard.allows(128 * 1024, normal=True)
            if not guard.allows(64 * 1024):
                wall.sleep(min(5, max(0, (end - self.clock()).total_seconds())))
                continue
            pool = stocks if normal else degraded
            ids = {*INDEX_NAMES, *pool}
            ws = RqLiveWsClient(timeout=5)
            accounted = 0
            try:
                ws.connect()
                ws.authenticate(live_token())
                subscribed = ws.subscribe(sorted('tick_' + c for c in ids)).get('subscribed') or []
                accepted = {c.removeprefix('tick_') for c in subscribed}.intersection(ids)
                if SH_INDEX not in accepted or (pool and not accepted.intersection(pool)):
                    raise DataError('米筐未确认上证指数或股票频道订阅')
                if accepted != ids:
                    LOG.warning('WebSocket 仅确认 %s / %s 个频道', len(accepted), len(ids))
                batch = {}
                step = wall.monotonic() + 3
                last_feed = wall.monotonic()
                while self.clock() < end:
                    ws.sock.settimeout(min(0.5, max(0.01, step - wall.monotonic())))
                    msg = None
                    try:
                        msg = ws.recv_json()
                    except socket.timeout:
                        pass
                    if msg and msg.get('action') == 'feed':
                        last_feed = wall.monotonic()
                        delay = 1
                        row = msg['data'] | {'channel': msg.get('channel')} if isinstance(msg.get('data'), dict) else msg
                        feed_now = self.clock()
                        quote = quote_from_row(row, feed_now)
                        if quote and quote.code in accepted:
                            lag_ms = (feed_now - quote.tick_time).total_seconds() * 1000
                            if 0 <= lag_ms <= 60000:
                                self.ws_lags_ms.append(round(lag_ms, 1))
                            if quote.code not in batch or quote.tick_time > batch[quote.code].tick_time:
                                batch[quote.code] = quote
                    estimated = int((ws.wire_bytes - accounted) * 1.25)
                    if not guard.allows(estimated + 65536, normal=normal):
                        break  # Close promptly before the next step. Reopen downsized if possible.
                    if wall.monotonic() >= step:
                        guard.record(estimated)
                        accounted = ws.wire_bytes
                        guard.refresh()
                        received = self.clock()
                        if batch:
                            self.process(batch.values(), received, received, f'WebSocket · {len(accepted)} 已订阅频道')
                            batch.clear()
                            if self.frames % 20 == 0 and self.ws_lags_ms:
                                lat = self.latency_stats()
                                LOG.info('WS 心跳：已处理 %s 帧，中位延迟 %.0f ms（≤3秒 %.1f%%），估算已用 %.1f MiB',
                                         self.frames, lat['median'], lat['within_3s_pct'], guard.estimated_bytes / 1024**2)
                        step += 3 * (1 + int((wall.monotonic() - step) // 3))
                    if wall.monotonic() - last_feed > 30 and in_window(self.clock().time(), '09:30:30', '14:59:30'):
                        raise ConnectionError('米筐行情心跳超时')
            except WsQuotaExceeded:
                if not normal:
                    LOG.warning('米筐 WebSocket 已返回 4003；停止实时行情')
                    self.ws_exhausted = True
                    return
                guard.degrade()
                LOG.warning('米筐 WebSocket 返回 4003；退避后尝试小池降级')
            except (DataError, OSError):
                LOG.warning('米筐 WebSocket 断开或鉴权失败；%s 秒后重试', delay)
            finally:
                ws.close()
                guard.record(int((ws.wire_bytes - accounted) * 1.25))
            wall.sleep(min(delay, max(0, (end - self.clock()).total_seconds())))
            delay = min(30, delay * 2)

    def latency_stats(self):
        if not self.ws_lags_ms:
            return None
        ordered = sorted(self.ws_lags_ms)
        n = len(ordered)
        return dict(
            samples=n,
            median=ordered[n // 2],
            p95=ordered[min(n - 1, int(n * 0.95))],
            max=ordered[-1],
            within_3s_pct=round(sum(x <= 3000 for x in ordered) / n * 100, 1),
        )

    def summary(self):
        counts = Counter(row['email_status'] for row in self.results)
        out = dict(mode=self.mode, source=self.source, frames=self.frames, statuses=dict(counts),
                   previews=[{k: r[k] for k in ('alert_id', 'trigger_type', 'tick_time', 'email_status', 'html', 'json')}
                             for r in self.results if 'html' in r], ledger=str(self.dispatcher.path))
        lat = self.latency_stats()
        if lat:
            out['latency_ms'] = lat
        return out


def synthetic_frames(db, day):
    huawei = [s['code'] for s in db.sectors['华为昇腾 / 鸿蒙']['stocks'] if s['code'] != '920799'][:3]
    robot = [s['code'] for s in db.sectors['人形机器人 / 具身智能']['stocks']][:2]
    ids = list(dict.fromkeys(db.normalize(c) for c in huawei + robot))
    # Deliberately below speed threshold except for two Huawei leaders and one robot leader at 09:31.
    stages = [('09:24:56', -.12, [.3, .2, .1, .45, .35], True),
              ('09:24:59', -.16, [.4, .3, .2, .55, .4], True),
              ('09:25:02', -.15, [.6, .5, .4, .8, .6], False),
              ('09:30:59', -.20, [.8, .6, .5, .9, .65], False),
              ('09:31:02', -.19, [2.25, 1.9, .55, 2.4, .7], False),
              ('10:15:02', -.1, [2.6, 2.2, .6, 2.5, 1.0], False),
              ('10:15:05', .03, [2.8, 2.3, .7, 2.7, 1.1], False),
              ('10:15:08', .06, [3.0, 2.55, .75, 2.8, 1.15], False),
              ('12:59:59', .12, [3.1, 2.6, .8, 2.9, 1.2], False),
              ('13:00:02', .13, [3.4, 2.7, .9, 3.1, 1.3], False),
              ('14:29:59', .21, [3.6, 3.0, 1.0, 3.4, 1.5], False),
              ('14:30:02', .23, [3.9, 3.2, 1.1, 3.75, 1.6], False)]
    for seq, (clock, index_gain, gains, auction) in enumerate(stages):
        ts = at(day, clock)
        for i, (code, gain) in enumerate(zip(ids, gains)):
            price, prior = round((20 + i * 10) * (1 + gain / 100), 2), 20 + i * 10
            raw = dict(order_book_id=code, datetime=ts, prev_close=prior, last=prior if auction else price,
                       volume=0 if auction else seq * 50000, total_turnover=0 if auction else seq * 1000000,
                       limit_up=round(prior * (1.2 if code.startswith(('30', '68')) else 1.1), 2))
            if auction:
                raw.update(a1=price, b1=price, a1_v=40000 + seq * 5000)
            yield quote_from_row(raw)
        for code, prior in zip(INDEX_NAMES, (3610, 11500, 2530, 4230)):
            yield QuoteTick(code, ts, round(prior * (1 + index_gain / 100), 4), prior)


def add_arguments(parser):
    parser.add_argument('--mode', choices=('replay', 'snapshot', 'ws', 'backfill-ledger'), default='replay')
    parser.add_argument('--source', choices=('synthetic', 'rqdatac'), default='synthetic', help='仅用于 replay')
    parser.add_argument('--date', type=lambda s: date.fromisoformat(s).isoformat())
    parser.add_argument('--db-path', type=Path)
    parser.add_argument('--ledger-path', type=Path)
    parser.add_argument('--reports-dir', type=Path)
    parser.add_argument('--cache-dir', type=Path)
    parser.add_argument('--scope', choices=('smart', 'v4_s', 'v4', 'all'), default='smart',
                        help='smart(快照省流/WS默认S级145只)、v4_s(S级145只)、v4(425只)、all(5025只)')
    parser.add_argument('--wide-scope', choices=('v4_s', 'v4', 'all'), default='v4', help='smart 扩围范围')
    parser.add_argument('--sanbanzu-pool', type=Path, help='可选：附加独立三板组股票池 JSON（如 data/sanbanzu_pool.json）')
    parser.add_argument('--sanbanzu-scope', choices=('s', 'all'), default='s', help='附加三板组池档位：s(57只) 或 all(120只)')
    parser.add_argument('--core-limit', type=int, default=6, help='smart / 真实回放核心股数（默认 6，试用配额下更稳妥）')
    parser.add_argument('--daily-budget-mb', type=float, default=350)
    parser.add_argument('--safety-floor-mb', type=float, default=150)
    parser.add_argument('--cooldown-seconds', type=int, default=180)
    parser.add_argument('--max-emails-per-day', type=int, default=60)
    parser.add_argument('--top-n', type=int, default=10)
    parser.add_argument('--speed-threshold-pct', type=float, default=1.2)
    parser.add_argument('--min-gain-pct', type=float)
    parser.add_argument('--min-amount-delta', type=float)
    parser.add_argument('--allow-auction', action='store_true')
    parser.add_argument('--factor-plugin', action='append', default=[], metavar='MODULE:CLASS')
    parser.add_argument('--send-email', action='store_true', help='明确授权使用 SMTP 投递；默认仅本地预览')


def run_command(args, cfg):
    day = args.date or ('2026-12-11' if args.mode == 'replay' and args.source == 'synthetic' else now().date().isoformat())
    data_dir = Path(cfg['data_dir'])
    connect = lambda: sdk_connect(cfg)
    if args.mode == 'backfill-ledger':
        if args.send_email:
            raise DataError('台账回填不支持邮件发送')
        return backfill_ledger(args.ledger_path or data_dir / 'surge_alerts_ledger.jsonl', day, connect)
    if args.mode == 'replay' and args.send_email:
        raise DataError('回放仅允许本地预览，不发送邮件')
    if not 1 <= args.core_limit <= 100 or not 1 <= args.top_n <= 100:
        raise DataError('core-limit 与 top-n 必须在 1 至 100 之间')
    if any(v is not None and numeric(v) is None for v in (args.speed_threshold_pct, args.min_gain_pct,
            args.min_amount_delta, args.daily_budget_mb, args.safety_floor_mb)):
        raise DataError('阈值和配额必须为有限数值')
    db = MonsterDB(args.db_path or data_dir / 'monster_dual_layer_db.json')
    dispatcher = SurgeAlertDispatcher(cfg, send_email=args.send_email, cooldown_seconds=args.cooldown_seconds,
                                      max_emails_per_day=args.max_emails_per_day, ledger_path=args.ledger_path,
                                      reports_dir=args.reports_dir)
    plugins = [load_factor_plugin(spec) for spec in args.factor_plugin]
    if not any(p.name == ProfessorLiFactorSlot.name for p in plugins):
        plugins.append(ProfessorLiFactorSlot())
    speed = Speed3sSurgeFactor(args.speed_threshold_pct, top_n=args.top_n, min_gain_pct=args.min_gain_pct,
                              min_amount_delta=args.min_amount_delta, allow_auction=args.allow_auction)
    sanbanzu = load_sanbanzu_pool(args.sanbanzu_pool, args.sanbanzu_scope) if args.sanbanzu_pool else {}
    source = args.source if args.mode == 'replay' else 'rqdatac'
    runner = SurgeMonitorRunner(db, dispatcher, factors=plugins, speed=speed, mode=args.mode, source=source,
                                sanbanzu=sanbanzu)
    if args.mode == 'replay':
        details = {}
        if source == 'synthetic':
            quotes = synthetic_frames(db, day)
        else:
            codes = _core_watchlist(db)[:args.core_limit]
            quotes, cache, hit = fetch_replay(day, [*INDEX_NAMES, *codes], args.cache_dir or data_dir / 'replay_cache', connect)
            details = dict(cache=str(cache), cache_hit=hit)
        runner.replay(quotes)
        return dict(runner.summary(), day=day, **details)
    sdk = connect()
    guard = QuotaGuard(sdk.user.get_quota, args.daily_budget_mb, args.safety_floor_mb)
    runner.run_live(sdk, day, args.scope, args.core_limit, args.wide_scope, guard)
    return dict(runner.summary(), day=day, estimated_bytes=guard.estimated_bytes)
