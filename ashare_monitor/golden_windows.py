"""Four fixed golden-window full-market emails + silent 4-hour WS push monitor."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import date, datetime, time, timedelta
import gzip
import json
import logging
import math
import os
from pathlib import Path
import re
import signal
import smtplib
import socket
import ssl
from tempfile import NamedTemporaryFile
from threading import Event, Thread, current_thread, main_thread
import time as wall
from uuid import uuid4
import zlib

from .common import DataError, at, canonical, live_process_lock, now, stamp, write_json
from .board_static import collect_static, load_static, save_static
from .anomaly_radar import evaluate_anomaly_radar, load_anchors, load_anomaly_watchlists, pinned_codes, save_anchors
from .live_board import STATUTORY_INDICES, BOARD_INDICES, DayLatency, LiveBoardTracker, build_preview_live_board, write_board
from .mail import _build_message, esc, settings
from .monster_db import BSE_NOTE, MonsterDB, tier_rank
from .surge_demo import SurgeMonitorRunner, _core_watchlist, _session_interval, load_sanbanzu_pool
from .surge_factors import INDEX_IDS, INDEX_NAMES, SH_INDEX, QuoteTick, in_window, numeric
from .surge_history import _atomic, backfill_ledger
from .surge_mailer import SurgeAlertDispatcher, ledger_lock, millis, read_ledger
from .surge_quota import MIB, QuotaGuard
from .surge_rq import live_token, quote_from_row, safe_call, sdk_connect, snapshot_rows
from .surge_ws import RqLiveWsClient, WsQuotaExceeded

LOG = logging.getLogger(__name__)
DEFAULT_SANBANZU = Path('data/sanbanzu_pool.json')
DISCLAIMER = (
    '名词小贴士：“20cm”指创业板/科创板每日20%涨跌幅；“买一封单”指涨停价排队买单估算金额；'
    '“核按钮”指高位股开盘或盘中被大单直接砸至大跌/跌停。本邮件仅为盘中公开行情与板块整理，不构成任何买卖指令。'
)
SANBANZU_EXPLAINER = (
    '什么是“三板组”？指专做冷门小盘股、擅长直线拉板、连拉两三板后常突发暴跌的短线游资资金。'
    '切忌追高接最后一棒；本区仅作情绪风向标——借它判断短线连板热度，并对照寻找同一连板高度的主线真龙头。'
)

GOLDEN_WINDOWS = (
    {
        'id': '0925',
        'short_title': '早盘竞价 09:25',
        'headline': '早盘集合竞价出炉',
        'subtitle': '交易所竞价撮合已落齐，留出 4 分钟看盘准备，重点看资金开盘抢筹方向与主线强弱。',
        'baseline_key': None,
        'baseline_start': None,
        'baseline_end': None,
        'save_as_baseline': '0925',
        'scan_start': '09:25:12',
        'scan_end': '09:28:30',
        'move_label': '竞价涨幅',
        'money_label': '竞价成交额',
        'active_heading': '竞价资金抢筹活票榜（未封涨停，开盘重点盯防）',
        'active_hint': '已过滤下跌股与一字封死买不到的票；竞价涨幅靠前且真金白银成交活跃的票优先排在前面。',
    },
    {
        'id': '0932',
        'short_title': '早盘开盘 09:32',
        'headline': '早盘开盘 2 分钟强弱确认',
        'subtitle': '开盘头 2 分钟真换手现原形，重点分辨谁是真放量进攻、谁是高开低走骗炮。',
        'baseline_key': '0925',
        'baseline_start': None,
        'baseline_end': None,
        'save_as_baseline': None,
        'scan_start': '09:32:00',
        'scan_end': '09:36:00',
        'move_label': '开盘2分钟净拉升',
        'money_label': '2分钟成交额',
        'active_heading': '开盘后放量真攻活票榜（未封涨停，防高开骗炮）',
        'active_hint': '按开盘价至今的净拉升幅度结合区间成交额排序，重点抓开盘后资金持续扫货的领涨活票。',
    },
    {
        'id': '1301',
        'short_title': '午后开盘 13:01',
        'headline': '午后开盘第一波点火扫描',
        'subtitle': '对比上午 11:30 收盘价，专抓午后刚启动的第一波偷袭资金与活跃主线。',
        'baseline_key': '1301_base',
        'baseline_start': '11:30:05',
        'baseline_end': '12:59:55',
        'save_as_baseline': None,
        'scan_start': '13:01:30',
        'scan_end': '13:06:00',
        'move_label': '午后净拉升',
        'money_label': '午后成交额',
        'active_heading': '午后点火急先锋活票榜（对比上午收盘，未封死可跟踪）',
        'active_hint': '已剔除上午早就封死的涨停板，避免死板霸榜，只看午后刚发力拉升的活票。',
    },
    {
        'id': '1431',
        'short_title': '尾盘扫描 14:31',
        'headline': '尾盘两点半抢筹异动扫描',
        'subtitle': '对比 14:28 基准价，专抓两点半后资金突然抢筹偷袭或冲击封板的活票。',
        'baseline_key': '1431_base',
        'baseline_start': '14:28:00',
        'baseline_end': '14:31:15',
        'save_as_baseline': None,
        'scan_start': '14:31:30',
        'scan_end': '14:36:00',
        'move_label': '尾盘净拉升',
        'money_label': '尾盘成交额',
        'active_heading': '尾盘两点半抢筹活票榜（对比 14:28，未封死可观察）',
        'active_hint': '重点盯两点半后突然放量拉升的票，帮助观察尾盘抢先手资金看中了哪个方向。',
    },
)
WINDOWS_BY_ID = {w['id']: w for w in GOLDEN_WINDOWS}
_JARGON_RE = re.compile(r'(?:\d+次)?[SA]\d\+(?:\+[SA]\d\+)*|双严重异动')


def _plain_note(text):
    out = str(text or '').strip()
    if not out:
        return ''
    out = re.sub(r'(\d+次)[SA]\d\+', r'\1异动', out)
    out = _JARGON_RE.sub('高频异动', out)
    out = out.replace('（2026 高频异动）', '（今年高频活跃）').replace('（2026高频异动）', '（今年高频活跃）')
    out = out.replace('(2026 高频异动)', '(今年高频活跃)').replace('(2026高频异动)', '(今年高频活跃)')
    out = out.replace('谢总点名：', '').replace('谢总重点细分：', '')
    return out


def _bare_code(code):
    return str(code).split('.')[0]


def _plain_identity(stock_meta):
    if not stock_meta:
        return '全市场活跃股'
    if stock_meta.get('layer') == 'L1_CURATED':
        tier = stock_meta.get('v4_tier')
        if tier == 'S级':
            return '核心老妖（重点关注）'
        if tier == 'A级':
            return '主线人气股'
        return '主线联动股'
    return '全市场突发活跃'


def _plain_role(role, tier=None):
    text = _plain_note(role)
    if not text or text == '机器龙头':
        return '同板块活跃龙头'
    if tier == 'S级' and '核心' not in text and '龙一' not in text and '总龙' not in text:
        return f'核心·{text}'
    return text


def _fmt_price(value):
    return '—' if value is None else f'{value:,.2f}'


def _fmt_pct(value):
    if value is None:
        return '—'
    rounded = round(float(value), 2) or 0.0
    return f'{rounded:+.2f}%'


def _pct_color(value):
    if value is None:
        return '#475569'
    rounded = round(float(value), 2) or 0.0
    if rounded > 0:
        return '#cf222e'
    if rounded < 0:
        return '#15803d'
    return '#475569'


def _pct_html(value):
    return f'<strong style="color:{_pct_color(value)}">{esc(_fmt_pct(value))}</strong>'


def _fmt_money(yuan):
    if yuan is None or yuan < 0:
        return '—'
    if yuan >= 1e8:
        return f'{yuan / 1e8:.2f} 亿元'
    if yuan >= 1e4:
        return f'{yuan / 1e4:,.0f} 万元'
    if yuan > 0:
        return '不足1万元'
    return '0 万元'


def _badge(text, bg, fg):
    return (f'<span style="display:inline-block;padding:1px 6px;border-radius:4px;'
            f'background:{bg};color:{fg};font-size:11px;font-weight:bold;white-space:nowrap">'
            f'{esc(text)}</span>')


def _mood_label(breadth):
    total = breadth['total'] or 1
    up_ratio = breadth['up'] / total
    lu = breadth['limit_up']
    ld = breadth['limit_down']
    if lu >= 70 and up_ratio >= 0.65:
        return '普涨火热（赚钱效应很强）'
    if up_ratio >= 0.60 or lu >= 50:
        return '偏强活跃（多头占优）'
    if up_ratio <= 0.30 or ld >= 25:
        return '普跌偏弱（多看少动、严防追高）'
    if lu >= 25:
        return '指数分化、局部题材活跃'
    return '震荡轮动（精选核心、不乱追跟风）'


_SCAN_MIN = {'0925': time(9, 25), '0932': time(9, 30), '1301': time(13), '1431': time(14, 30)}
_BASE_MIN = {'1301': time(11, 29), '1431': time(14, 27)}


def _suspended(tick, window_id):
    phase = str(tick.trading_phase_code or '').strip().upper()
    # Shanghai P / Shenzhen H mark a halt; SZSE 2-char T1 marks a halt; SSE 4-char T111 is normal (2nd char '0' is halt).
    if (phase in ('SUSPENDED', 'SUSPEND', 'HALT', 'HALTED', '停牌', '临时停牌')
            or phase.startswith(('P', 'H'))
            or (len(phase) == 2 and phase[1] == '1')
            or (len(phase) >= 4 and tick.code.endswith('.XSHG') and phase[1] == '0')):
        return True
    return (window_id != '0925' and tick.volume == 0 and tick.amount == 0
            and not tick.is_limit_up and not tick.is_limit_down)


def validate_golden_snapshot(quotes, day, expected_stock_count, *, window_id=None, is_baseline=False,
                             min_coverage=0.85):
    """Validate unique, real exchange prints before caching or reporting."""
    def reject(reason):
        message = f'黄金窗 {window_id} {"基准" if is_baseline else "扫描"}快照验收失败（{day}）：{reason}'
        LOG.warning(message)
        raise DataError(message)

    valid = {}
    for q in quotes or ():
        if (q.tick_time.date().isoformat() != day or q.is_virtual_auction
                or not (numeric(q.price) and q.price > 0 and numeric(q.pre_close) and q.pre_close > 0)
                or not q.code.endswith(('.XSHG', '.XSHE'))):
            continue
        if q.code not in valid or q.tick_time >= valid[q.code].tick_time:
            valid[q.code] = q
    halted = {c for c, q in valid.items() if c not in INDEX_IDS and _suspended(q, window_id)}
    # Cap exclusions so a feed full of zero-volume placeholders cannot pass.
    expected_stock_count -= min(len(halted), max(0, expected_stock_count // 10))
    valid = {c: q for c, q in valid.items() if c not in halted}
    equities = [q for c, q in valid.items() if c not in INDEX_IDS]
    if expected_stock_count <= 0 or not equities or len(equities) / expected_stock_count < min_coverage:
        reject(f'当日有效沪深个股覆盖不足 {len(equities)}/{expected_stock_count}，要求至少 {min_coverage:.0%}')
    missing = INDEX_NAMES.keys() - valid.keys()
    if missing:
        reject('缺少当日有效指数 ' + ', '.join(sorted(missing)))
    if window_id is not None:
        minimum = (_BASE_MIN if is_baseline else _SCAN_MIN).get(window_id)
        if minimum is None:
            reject('窗口时段未定义')
        spec = next(w for w in GOLDEN_WINDOWS if w['id'] == window_id)
        maximum = time.fromisoformat(spec['baseline_end' if is_baseline else 'scan_end'])
        if is_baseline and window_id == '1301':
            maximum = time(11, 30, 59)
        for code in INDEX_NAMES:
            if not minimum <= valid[code].tick_time.time() <= maximum:
                reject(f'指数 {code} 交易所时间超窗，要求 {minimum} 至 {maximum}')
        valid = {c: q for c, q in valid.items() if minimum <= q.tick_time.time() <= maximum}
        fresh = len(valid.keys() - INDEX_IDS)
        if not fresh or fresh / expected_stock_count < min_coverage:
            reject(f'交易所时间过早或超窗，仅 {fresh}/{expected_stock_count} 只在 {minimum} 至 {maximum}')
    return list(valid.values())


def _window_move_and_money(window_id, tick, base):
    if window_id == '0925':
        return tick.gain_pct, tick.amount
    if window_id == '0932':
        ref_price = tick.open_price if tick.open_price and tick.open_price > 0 else (base.price if base else None)
        move = ((tick.price - ref_price) / tick.pre_close * 100) if ref_price and tick.pre_close > 0 else None
        if base and tick.amount is not None and base.amount is not None and tick.amount >= base.amount:
            money = tick.amount - base.amount
        else:
            money = None
        return move, money
    if base and tick.pre_close > 0:
        move = (tick.price - base.price) / tick.pre_close * 100
        money = (tick.amount - base.amount) if (tick.amount is not None and base.amount is not None
                                                and tick.amount >= base.amount) else None
        return move, money
    return None, None


def _active_status(window_id, tick, move_pct, is_sbz, missing=False):
    tags = []
    gap = tick.gap_to_limit_up_pct
    if gap is not None and gap <= 2.0:
        tags.append(f'距涨停仅差 {gap:.1f}%')
    elif missing:
        tags.append('开盘后拉升' if window_id == '0932' else '今日上涨')
    elif window_id == '0925':
        tags.append('竞价高开抢筹')
    elif window_id == '0932':
        tags.append('开盘放量进攻')
    elif window_id == '1301':
        tags.append('午后资金点火')
    else:
        tags.append('尾盘抢筹异动')
    if is_sbz:
        tags.append('含三板组属性·勿追高')
    return '；'.join(tags)


def _rank_score(move_pct, window_money, stock_meta):
    base = min(float(move_pct or 0.0), 18.0)
    liq = min(2.0, math.log10(max(window_money or 0.0, 1e5) / 1e5)) if window_money else 0.0
    bonus = 0.0
    if stock_meta and stock_meta.get('layer') == 'L1_CURATED':
        tier = stock_meta.get('v4_tier')
        bonus = 1.8 if tier == 'S级' else 1.0 if tier == 'A级' else 0.5
    return round(base + liq * 0.65 + bonus, 4)


def _sanbanzu_advice(sbz, kind, day):
    if kind in ('limit_down', 'big_drop'):
        return '高位砸盘警告：短线接力情绪可能退潮，切忌盲目抄底'
    streak = sbz.get('latest_streak')
    hint = ''
    if streak and streak >= 2:
        try:
            end = date.fromisoformat(str(sbz.get('latest_end'))[:10])
        except ValueError:
            hint = f'历史曾走{streak}连板'
        else:
            age = (date.fromisoformat(day) - end).days
            hint = f'近期{streak}连板' if 0 <= age <= 15 else f'历史曾走{streak}连板（{end:%Y-%m}）'
        hint = '，' + hint
    return f'切忌追高接最后一棒{hint}；借它看连板热度，速找同高度主线真龙头'


def analyze_golden_window(window_id, scan_quotes, baseline_quotes, db, sanbanzu, *,
                          day, coverage, received_at, tick_time=None, top_active=8, top_limit_up=8,
                          top_themes=4, top_risk=6, top_sanbanzu=8):
    """Build a plain-language, zero-jargon structured report for one golden window."""
    spec = WINDOWS_BY_ID[window_id]
    by_code = {t.code: t for t in scan_quotes if t.tick_time.date().isoformat() == day}
    halted = {c for c, t in by_code.items() if c not in INDEX_IDS and _suspended(t, window_id)}
    for code in halted:
        del by_code[code]
    base_map = {t.code: t for t in (baseline_quotes or ()) if t.code in by_code and t.code not in INDEX_IDS
                and t.tick_time.date().isoformat() == day and not t.is_virtual_auction and t.price > 0}
    baseline_status = 'not_required' if not spec['baseline_key'] else ('ok' if base_map else 'missing')
    baseline_time = max((t.tick_time for t in base_map.values()), default=None)
    fallback = baseline_status == 'missing' and window_id in ('1301', '1431')
    notice = ''
    if fallback:
        notice = '未获取到基准快照，本次暂无法计算该时段净拉升，改用今日涨幅榜（未涨停活票）展示'
        spec = dict(spec, move_label='今日涨幅', money_label='今日成交额', subtitle='以下按今日累计行情展示。',
                    active_heading='今日涨幅榜（未涨停活票）', active_hint='按今日涨幅排序，同涨幅时成交额较高的排在前面。')
    elif baseline_status == 'missing':
        notice = '缺少 09:25 竞价基准，仅按开盘价计算净拉升，2分钟成交额显示为 —。'
        spec = dict(spec, active_heading='开盘后净拉升榜（未涨停活票）', active_hint='按开盘价至今的净拉升结合个股属性排序。')
    sbz_all = dict(sanbanzu or {})

    equities = [t for c, t in by_code.items() if c not in INDEX_IDS and t.gain_pct is not None and not t.is_virtual_auction]
    breadth = {
        'total': len(equities),
        'up': sum(1 for t in equities if t.gain_pct > 1e-6),
        'down': sum(1 for t in equities if t.gain_pct < -1e-6),
        'flat': sum(1 for t in equities if abs(t.gain_pct) <= 1e-6),
        'limit_up': sum(1 for t in equities if t.is_limit_up),
        'strong_up': sum(1 for t in equities if t.gain_pct >= 5.0),
        'limit_down': sum(1 for t in equities if t.is_limit_down),
        'big_drop': sum(1 for t in equities if t.gain_pct <= -5.0),
    }
    breadth['mood'] = _mood_label(breadth)

    indices = {}
    for code, name in INDEX_NAMES.items():
        if code in by_code:
            t = by_code[code]
            indices[code] = {'name': name, 'price': t.price, 'gain_pct': t.gain_pct}

    live_quote_lookup = {}
    for code, t in by_code.items():
        if code in INDEX_IDS:
            continue
        move, money = _window_move_and_money(window_id, t, base_map.get(code))
        live_quote_lookup[code] = {
            'price': t.price,
            'gain_pct': t.gain_pct,
            'speed_pct': move,
            'delta_amount': money,
            'is_limit_up': t.is_limit_up,
            'is_limit_down': t.is_limit_down,
            'tick_time': millis(t.tick_time),
        }

    # 1. Active buyable/watchable leaders (exclude limit-up dead boards and falling stocks)
    strict_pool, relaxed_pool = [], []
    for t in equities:
        if t.is_limit_up or t.gain_pct <= 0:
            continue
        if window_id == '0925' and (t.volume is not None and t.volume <= 0):
            continue
        move, money = ((t.gain_pct, t.amount) if fallback else
                       _window_move_and_money(window_id, t, base_map.get(t.code)))
        if move is None:
            continue
        meta = db.by_obid.get(t.code)
        is_sbz = t.code in sbz_all
        entry = (t, move, money, meta, is_sbz, move if fallback else _rank_score(move, money, meta))
        if fallback:
            strict_pool.append(entry)
        elif window_id == '0925':
            if t.gain_pct >= 1.5 and (money is None or money >= 5_000_000):
                strict_pool.append(entry)
            elif t.gain_pct >= 0.8 and (money is None or money >= 500_000):
                relaxed_pool.append(entry)
        elif window_id == '0932':
            if move >= 1.0 and t.gain_pct >= 0.5 and (money is None or money >= 5_000_000):
                strict_pool.append(entry)
            elif move >= 0.4 and t.gain_pct > 0:
                relaxed_pool.append(entry)
        else:
            if move >= 1.0 and t.gain_pct >= 0 and (money is None or money >= 3_000_000):
                strict_pool.append(entry)
            elif move >= 0.4 and t.gain_pct > 0:
                relaxed_pool.append(entry)

    strict_pool.sort(key=lambda x: (-x[5], -x[1], -(x[2] or 0), x[0].code))
    relaxed_pool.sort(key=lambda x: (-x[5], -x[1], -(x[2] or 0), x[0].code))
    chosen_active = strict_pool[:top_active]
    if len(chosen_active) < min(5, top_active):
        seen = {x[0].code for x in chosen_active}
        for item in relaxed_pool:
            if item[0].code not in seen:
                chosen_active.append(item)
                seen.add(item[0].code)
                if len(chosen_active) >= min(5, top_active):
                    break

    active_leaders = []
    for t, move, money, meta, is_sbz, score in chosen_active:
        match = db.match_stock(t.code, live_quote_lookup, max_peers=6)
        sector = match.sector if match else (meta.get('sws_l2') if meta else '其他板块')
        active_leaders.append({
            'code': t.code,
            'bare_code': _bare_code(t.code),
            'name': match.name if match else (meta['name'] if meta else _bare_code(t.code)),
            'price': t.price,
            'gain_pct': t.gain_pct,
            'move_pct': move,
            'window_money': money,
            'total_amount': t.amount,
            'identity': _plain_identity(meta),
            'sector': sector,
            'role': _plain_role(match.v4_role if match else None, match.v4_tier if match else None),
            'status': _active_status(window_id, t, move, is_sbz, baseline_status == 'missing'),
            'is_sanbanzu': is_sbz,
            'score': score,
            'tick_time': millis(t.tick_time),
        })

    # 2. Limit-up sentiment benchmarks (separate from active buyable list)
    limit_up_candidates = []
    for t in equities:
        if not t.is_limit_up:
            continue
        meta = db.by_obid.get(t.code)
        is_v4 = bool(meta and meta.get('layer') == 'L1_CURATED')
        tier = meta.get('v4_tier') if is_v4 else None
        seal = t.seal_amount
        lu_score = (seal or 0.0) / 1e8 + (3.0 if tier == 'S级' else 1.8 if tier == 'A级' else 0.8 if tier == 'B级' else 0.0)
        limit_up_candidates.append((lu_score, seal or 0.0, t.amount or 0.0, t, meta))
    limit_up_candidates.sort(key=lambda x: (-x[0], -x[1], -x[2], x[3].code))

    limit_up_leaders = []
    for _, _, _, t, meta in limit_up_candidates[:top_limit_up]:
        match = db.match_stock(t.code, live_quote_lookup, max_peers=6)
        limit_up_leaders.append({
            'code': t.code,
            'bare_code': _bare_code(t.code),
            'name': match.name if match else (meta['name'] if meta else _bare_code(t.code)),
            'price': t.price,
            'gain_pct': t.gain_pct,
            'seal_amount': t.seal_amount,
            'total_amount': t.amount,
            'identity': _plain_identity(meta),
            'sector': match.sector if match else (meta.get('sws_l2') if meta else '其他板块'),
            'role': _plain_role(match.v4_role if match else None, match.v4_tier if match else None),
            'is_sanbanzu': t.code in sbz_all,
            'tick_time': millis(t.tick_time),
        })

    # 3. Risk warnings (only core V4 leaders or 三板组 plunging <= -5% or limit-down)
    risk_candidates = []
    for t in equities:
        if not (t.is_limit_down or t.gain_pct <= -5.0):
            continue
        meta = db.by_obid.get(t.code)
        sbz = sbz_all.get(t.code)
        is_core = bool(meta and meta.get('layer') == 'L1_CURATED')
        if not (is_core or sbz):
            continue
        risk_candidates.append((not t.is_limit_down, t.gain_pct, t.code, t, meta, sbz))
    risk_candidates.sort(key=lambda x: (x[0], x[1], x[2]))

    risk_warnings = []
    for _, _, _, t, meta, sbz in risk_candidates[:top_risk]:
        match = db.match_stock(t.code, live_quote_lookup, max_peers=0)
        identity = '三板组短庄股' if (sbz and not (meta and meta.get('layer') == 'L1_CURATED')) else _plain_identity(meta)
        risk_warnings.append({
            'code': t.code,
            'bare_code': _bare_code(t.code),
            'name': match.name if match else (sbz.get('name') if sbz else _bare_code(t.code)),
            'price': t.price,
            'gain_pct': t.gain_pct,
            'status': '已跌停（核按钮）' if t.is_limit_down else '高位大幅砸盘',
            'sector': match.sector if match else (sbz.get('sws_l2') if sbz else '—'),
            'identity': identity,
            'note': '前期人气股重挫，注意板块分歧与接力退潮风险',
        })

    # 4. Main theme linkage cards (top 4 strongest directions from active + limit-up leaders)
    theme_seed_codes = list(dict.fromkeys(
        [r['code'] for r in active_leaders[:top_active]] + [r['code'] for r in limit_up_leaders[:6]]
    ))
    raw_cards = db.aggregate_resonance(
        (db.match_stock(c, live_quote_lookup, max_peers=6) for c in theme_seed_codes),
        live_quote_lookup,
    )
    resonance_cards = []
    for card in raw_cards[:top_themes]:
        trigger_names = []
        for c in card['triggers']:
            m = db.by_obid.get(c)
            trigger_names.append(m['name'] if m else _bare_code(c))
        peers = []
        for p in card['peers'][:6]:
            if p.get('obid') in halted:
                continue
            note = '北交所30cm，请在券商软件查看' if p.get('note') == BSE_NOTE else (p.get('note') or '')
            if not note:
                if p.get('is_limit_up'):
                    note = '已涨停'
                elif p.get('gain_pct') is not None and p['gain_pct'] >= 5.0:
                    note = '强势拉升中'
            peers.append({
                'code': p['code'],
                'name': p['name'],
                'role': _plain_role(p.get('role'), p.get('tier')),
                'price': p.get('price'),
                'gain_pct': p.get('gain_pct'),
                'is_limit_up': bool(p.get('is_limit_up')),
                'note': note or '跟踪观察',
            })
        resonance_cards.append({
            'sector': card['sector'],
            'is_curated': card['source'] == 'V4',
            'source_label': '核心主线' if card['source'] == 'V4' else f'关联方向（{card["source"]}）',
            'trigger_count': len(card['triggers']),
            'trigger_names': trigger_names,
            'watch_note': _plain_note(card.get('watch_note')) or '优先看同板块领涨龙头与大盘中军的承接力度，不盲追末端跟风。',
            'peers': peers,
        })

    # 5. Independent "三板组" barometer alerts
    sbz_candidates = []
    for code, sbz in sbz_all.items():
        t = by_code.get(code)
        if not t or t.gain_pct is None or t.is_virtual_auction:
            continue
        move, money = _window_move_and_money(window_id, t, base_map.get(code))
        kind = status = None
        if t.is_limit_up:
            kind, status = 'limit_up', '已涨停（游资点火）'
        elif t.is_limit_down:
            kind, status = 'limit_down', '已跌停（核按钮风险）'
        elif t.gain_pct <= -5.0:
            kind, status = 'big_drop', '大幅砸盘（防退潮）'
        elif t.gain_pct >= 4.0 or (move is not None and move >= 2.0):
            kind, status = 'surge', '急拉/高开异动'
        if not kind:
            continue
        is_active_dec = str(sbz.get('category', '')).startswith('①')
        sev = 0 if kind in ('limit_up', 'limit_down') else 1 if kind == 'big_drop' else 2
        sbz_candidates.append((not is_active_dec, tier_rank(sbz.get('tier')), sev, -abs(t.gain_pct), code, t, sbz, move, money, kind, status))
    sbz_candidates.sort(key=lambda x: x[:5])

    sanbanzu_alerts = []
    for _, _, _, _, code, t, sbz, move, money, kind, status in sbz_candidates[:top_sanbanzu]:
        sanbanzu_alerts.append({
            'code': code,
            'bare_code': _bare_code(code),
            'name': sbz.get('name') or _bare_code(code),
            'price': t.price,
            'gain_pct': t.gain_pct,
            'move_pct': move,
            'window_money': money,
            'kind': kind,
            'status': status,
            'fb_tag': sbz.get('fb_tag') or '短庄活跃',
            'seats': sbz.get('tag_summary') or sbz.get('top_seats') or '短线活跃游资',
            'advice': _sanbanzu_advice(sbz, kind, day),
            'is_benchmark': code == '000030.XSHE',
        })

    # Resolve timestamp & ledger entry prices (all recommended active leaders)
    relevant_ticks = [by_code[r['code']] for r in active_leaders if r['code'] in by_code]
    freshest = max(relevant_ticks, key=lambda t: t.tick_time, default=None)
    effective_tick_time = tick_time or (freshest.tick_time if freshest else received_at)
    entry_prices = {r['code']: r['price'] for r in active_leaders if r['price'] is not None}
    entry_times = {r['code']: r['tick_time'] for r in active_leaders if r['tick_time']}

    return {
        'day': day,
        'window_id': window_id,
        'window_title': spec['short_title'],
        'headline': spec['headline'],
        'subtitle': spec['subtitle'],
        'move_label': spec['move_label'],
        'money_label': spec['money_label'],
        'active_heading': spec['active_heading'],
        'active_hint': spec['active_hint'],
        'baseline_status': baseline_status,
        'baseline_time': millis(baseline_time) if baseline_time else None,
        'baseline_notice': notice,
        'coverage': coverage,
        'tick_time': millis(effective_tick_time),
        'received_at': millis(received_at),
        'indices': indices,
        'breadth': breadth,
        'active_leaders': active_leaders,
        'limit_up_leaders': limit_up_leaders,
        'risk_warnings': risk_warnings,
        'resonance_cards': resonance_cards,
        'sanbanzu_alerts': sanbanzu_alerts,
        'entry_prices': entry_prices,
        'entry_times': entry_times,
    }


def _html_table(headers, rows, *, col_styles=None):
    ths = ''.join(
        f'<th style="text-align:left;padding:8px 6px;background:#f8fafc;color:#334155;'
        f'border-bottom:2px solid #cbd5e1;font-size:12px;white-space:nowrap">{esc(h)}</th>'
        for h in headers
    )
    body_rows = []
    for idx, row in enumerate(rows):
        bg = '#ffffff' if idx % 2 == 0 else '#f8fafc'
        tds = []
        for i, cell in enumerate(row):
            extra = col_styles[i] if col_styles and i < len(col_styles) else ''
            tds.append(f'<td style="padding:8px 6px;border-bottom:1px solid #e2e8f0;vertical-align:top;{extra}">{cell}</td>')
        body_rows.append(f'<tr style="background:{bg}">' + ''.join(tds) + '</tr>')
    return f'<table style="width:100%;border-collapse:collapse;font-size:13px"><thead><tr>{ths}</tr></thead><tbody>{"".join(body_rows)}</tbody></table>'


def render_golden_email(report, *, live=True):
    """Render plain-language, mobile-friendly HTML + text email for investors."""
    prefix = '' if live else '[演练预览] '
    breadth = report['breadth']
    top_themes = '、'.join(c['sector'].split('（')[0].split(' / ')[0] for c in report['resonance_cards'][:2])
    theme_part = f'｜领涨方向：{top_themes}' if top_themes else ''
    sbz_part = f'｜三板组异动{len(report["sanbanzu_alerts"])}只' if report['sanbanzu_alerts'] else ''
    subject = f'{prefix}【{report["window_title"]}】{breadth["up"]}涨{breadth["down"]}跌·{breadth["limit_up"]}涨停{theme_part}{sbz_part}'

    # Indices bar
    idx_html_parts, idx_text_parts = [], []
    for code, name in INDEX_NAMES.items():
        item = report['indices'].get(code)
        if not item:
            continue
        idx_html_parts.append(
            f'<span style="display:inline-block;margin:2px 10px 2px 0;font-size:13px">'
            f'<span style="color:#cbd5e1">{esc(name)}</span> '
            f'<strong style="color:#ffffff">{esc(_fmt_price(item["price"]))}</strong> '
            f'<strong style="color:{"#fca5a5" if (item["gain_pct"] or 0) > 0 else "#86efac" if (item["gain_pct"] or 0) < 0 else "#e2e8f0"}">'
            f'{esc(_fmt_pct(item["gain_pct"]))}</strong></span>'
        )
        idx_text_parts.append(f'{name} {_fmt_price(item["price"])} {_fmt_pct(item["gain_pct"])}')
    idx_html = ''.join(idx_html_parts) or '<span style="color:#cbd5e1">指数行情暂缺</span>'
    idx_text = ' ｜ '.join(idx_text_parts)

    temp_text = (
        f'全市场 {breadth["up"]} 只上涨 / {breadth["down"]} 只下跌 ｜ '
        f'当前涨停 {breadth["limit_up"]} 只 ｜ 大涨超5% {breadth["strong_up"]} 只 ｜ '
        f'跌停 {breadth["limit_down"]} 只（大跌超5%共 {breadth["big_drop"]} 只）｜ 整体氛围：{breadth["mood"]}'
    )
    temp_html = (
        f'<div style="background:#f8fafc;border:1px solid #cbd5e1;border-radius:8px;padding:12px 14px;margin:12px 0;font-size:13px">'
        f'<div style="margin-bottom:4px"><strong>大盘温度计：</strong>{esc(breadth["mood"])}</div>'
        f'<div>全市场 <strong style="color:#cf222e">{breadth["up"]} 只上涨</strong> / '
        f'<strong style="color:#15803d">{breadth["down"]} 只下跌</strong> ｜ '
        f'当前涨停 <strong style="color:#cf222e">{breadth["limit_up"]} 只</strong> ｜ '
        f'大涨超5% <strong style="color:#cf222e">{breadth["strong_up"]} 只</strong> ｜ '
        f'跌停 <strong style="color:#15803d">{breadth["limit_down"]} 只</strong>（大跌超5%共 {breadth["big_drop"]} 只）</div>'
        f'</div>'
    )

    notice = report.get('baseline_notice', '')
    notice_html = (f'<div style="background:#fef3c7;color:#92400e;padding:12px;font-weight:bold">'
                   f'{esc(notice)}</div>') if notice else ''
    empty = '当前暂无符合条件的上涨活票。' if notice else '当前时段暂未出现明显放量领涨的活票，建议耐心观察盘面承接。'

    # 1. Active leaders table
    daily_rank = report['move_label'] == '今日涨幅'
    active_headers = ('股票名称', '现价' if daily_rank else '现价 / 今日涨跌',
                      report['move_label'], report['money_label'], '所属方向与地位', '看盘提示')
    active_rows_html, active_rows_text = [], []
    for r in report['active_leaders']:
        name_cell = f'<strong>{esc(r["name"])}</strong><br><span style="color:#64748b;font-size:11px">{esc(r["bare_code"])}</span>'
        price_cell = esc(_fmt_price(r['price']))
        if not daily_rank:
            price_cell += f'<br>{_pct_html(r["gain_pct"])}'
        move_cell = _pct_html(r['move_pct'])
        money_cell = esc(_fmt_money(r['window_money']))
        sector_cell = f'<strong>{esc(r["sector"])}</strong><br><span style="color:#64748b;font-size:11px">{esc(r["identity"])}</span>'
        status_cell = _badge(r['status'], '#fef3c7' if r['is_sanbanzu'] else '#fee2e2', '#92400e' if r['is_sanbanzu'] else '#b91c1c')
        active_rows_html.append((name_cell, price_cell, move_cell, money_cell, sector_cell, status_cell))
        gain_text = '' if daily_rank else f' ({_fmt_pct(r["gain_pct"])})'
        active_rows_text.append(
            f'{r["name"]}({r["bare_code"]}) ｜ 现价 {_fmt_price(r["price"])}{gain_text} ｜ '
            f'{report["move_label"]} {_fmt_pct(r["move_pct"])} ｜ {report["money_label"]} {_fmt_money(r["window_money"])} ｜ '
            f'{r["sector"]}（{r["identity"]}）｜ {r["status"]}'
        )
    active_html = (
        _html_table(active_headers, active_rows_html)
        if active_rows_html else
        f'<p style="color:#475569;padding:8px 0">{esc(empty)}</p>'
    )

    # 2. Limit-up sentiment benchmarks
    lu_headers = ('涨停标杆', '涨停价 / 涨幅', '买一封单（估算）', '今日已成交', '所属方向与地位')
    lu_rows_html, lu_rows_text = [], []
    for r in report['limit_up_leaders']:
        tag = _badge('已涨停', '#fee2e2', '#b91c1c')
        sbz_tag = ' ' + _badge('含三板组属性·勿追高', '#fef3c7', '#92400e') if r['is_sanbanzu'] else ''
        lu_rows_html.append((
            f'<strong>{esc(r["name"])}</strong> <span style="color:#64748b;font-size:11px">{esc(r["bare_code"])}</span><br>{tag}{sbz_tag}',
            f'{esc(_fmt_price(r["price"]))}<br>{_pct_html(r["gain_pct"])}',
            f'<strong>{esc(_fmt_money(r["seal_amount"]))}</strong>',
            esc(_fmt_money(r['total_amount'])),
            f'<strong>{esc(r["sector"])}</strong><br><span style="color:#64748b;font-size:11px">{esc(r["identity"])}</span>',
        ))
        lu_rows_text.append(
            f'{r["name"]}({r["bare_code"]}) ｜ 涨停价 {_fmt_price(r["price"])} ({_fmt_pct(r["gain_pct"])}) ｜ '
            f'买一封单 {_fmt_money(r["seal_amount"])} ｜ 成交 {_fmt_money(r["total_amount"])} ｜ {r["sector"]}'
            + (' ｜ 含三板组属性·勿追高' if r['is_sanbanzu'] else '')
        )
    lu_html = (
        _html_table(lu_headers, lu_rows_html)
        if lu_rows_html else
        '<p style="color:#475569;padding:4px 0">当前全市场暂未出现封死涨停的个股。</p>'
    )

    # 3. Risk warnings (conditional)
    risk_section_html = ''
    risk_text_lines = []
    if report['risk_warnings']:
        risk_headers = ('风险预警股', '现价 / 跌幅', '风险状态', '所属方向', '提醒')
        risk_rows = []
        for r in report['risk_warnings']:
            risk_rows.append((
                f'<strong>{esc(r["name"])}</strong> <span style="color:#64748b;font-size:11px">{esc(r["bare_code"])}</span>',
                f'{esc(_fmt_price(r["price"]))} {_pct_html(r["gain_pct"])}',
                _badge(r['status'], '#dcfce7', '#15803d'),
                f'{esc(r["sector"])}（{esc(r["identity"])}）',
                esc(r['note']),
            ))
            risk_text_lines.append(
                f'{r["name"]}({r["bare_code"]}) ｜ {_fmt_price(r["price"])} ({_fmt_pct(r["gain_pct"])}) ｜ {r["status"]} ｜ {r["sector"]}'
            )
        risk_section_html = (
            '<div style="border:1px solid #86efac;background:#f0fdf4;border-radius:8px;padding:12px;margin:16px 0">'
            '<h2 style="font-size:16px;margin:0 0 6px;color:#166534">高位大跌 / 核按钮风险提醒</h2>'
            '<p style="margin:0 0 8px;font-size:12px;color:#166534">以下前期人气股或短庄股出现明显砸盘，注意防范板块分歧与接力退潮。</p>'
            + _html_table(risk_headers, risk_rows) + '</div>'
        )

    # 4. Main theme linkage cards
    card_html_parts, card_text_parts = [], []
    for c in report['resonance_cards']:
        triggers_str = '、'.join(c['trigger_names'])
        peer_rows = []
        for p in c['peers']:
            st = _badge('已涨停', '#fee2e2', '#b91c1c') if p['is_limit_up'] else esc(p['note'])
            peer_rows.append((
                f'<strong>{esc(p["name"])}</strong> <span style="color:#64748b;font-size:11px">{esc(p["code"])}</span>',
                esc(p['role']),
                esc(_fmt_price(p['price'])),
                _pct_html(p['gain_pct']),
                st,
            ))
        badge = _badge(c['source_label'], '#eff6ff' if c['is_curated'] else '#f1f5f9', '#1d4ed8' if c['is_curated'] else '#475569')
        card_html_parts.append(
            f'<div style="border:1px solid #cbd5e1;border-radius:8px;padding:12px;margin:12px 0;background:#ffffff">'
            f'<div style="margin-bottom:6px">{badge} <strong style="font-size:15px">{esc(c["sector"])}</strong> '
            f'<span style="color:#cf222e;font-size:13px;font-weight:bold">（{c["trigger_count"]} 只核心股异动：{esc(triggers_str)}）</span></div>'
            f'<p style="margin:4px 0 10px;padding:8px 10px;background:#fffbeb;border-left:3px solid #f59e0b;color:#78350f;font-size:12px">'
            f'<strong>看盘口诀：</strong>{esc(c["watch_note"])}</p>'
            + (_html_table(('同板块盯盘股', '板块地位', '现价', '今日涨跌', '状态提示'), peer_rows) if peer_rows else '')
            + '</div>'
        )
        card_text_parts.append(f'【{c["sector"]}】{c["trigger_count"]}只异动（{triggers_str}）\n口诀：{c["watch_note"]}')
        for p in c['peers']:
            card_text_parts.append(f'  - {p["name"]}({p["code"]}) [{p["role"]}] 现价 {_fmt_price(p["price"])} {_fmt_pct(p["gain_pct"])} {p["note"]}')
    cards_html = ''.join(card_html_parts) or '<p style="color:#475569">当前暂无形成明显合力的主线题材，建议等待资金选出明确方向。</p>'

    # 5. Independent "三板组" barometer section
    sbz_rows_html, sbz_rows_text = [], []
    for r in report['sanbanzu_alerts']:
        is_down = r['kind'] in ('limit_down', 'big_drop')
        st_badge = _badge(r['status'], '#dcfce7' if is_down else '#fee2e2', '#15803d' if is_down else '#b91c1c')
        bench = ' ' + _badge('标杆观察', '#fef3c7', '#92400e') if r['is_benchmark'] else ''
        sbz_rows_html.append((
            f'<strong>{esc(r["name"])}</strong> <span style="color:#64748b;font-size:11px">{esc(r["bare_code"])}</span>{bench}',
            f'{esc(_fmt_price(r["price"]))}<br>{_pct_html(r["gain_pct"])}',
            st_badge,
            f'{esc(r["fb_tag"])}<br><span style="color:#64748b;font-size:11px">{esc(r["seats"])}</span>',
            f'<span style="font-size:12px;color:#78350f">{esc(r["advice"])}</span>',
        ))
        sbz_rows_text.append(
            f'{r["name"]}({r["bare_code"]}) ｜ {_fmt_price(r["price"])} ({_fmt_pct(r["gain_pct"])}) ｜ {r["status"]} ｜ '
            f'{r["fb_tag"]} ｜ {r["advice"]}'
        )
    sbz_body_html = (
        _html_table(('三板组异动股', '现价 / 涨跌', '当前动静', '历史操盘特征与席位', '看盘提醒'), sbz_rows_html)
        if sbz_rows_html else
        '<p style="margin:6px 0 0;color:#78350f;font-size:13px">当前“三板组”短庄池暂无明显异动（既无急拉封板，也无大跌核按钮）。</p>'
    )
    sbz_section_html = (
        '<div style="border:1px solid #fcd34d;background:#fffbeb;border-radius:8px;padding:12px;margin:16px 0">'
        '<h2 style="font-size:16px;margin:0 0 6px;color:#92400e">独立风向标：“三板组”短庄偷袭提醒（与主线分开看）</h2>'
        f'<p style="margin:0 0 10px;font-size:12px;color:#78350f;line-height:1.5">{esc(SANBANZU_EXPLAINER)}</p>'
        + sbz_body_html + '</div>'
    )

    clock_str = datetime.fromisoformat(report['tick_time']).strftime('%Y-%m-%d %H:%M:%S')
    footer_meta = f'行情采集时间：{clock_str}（北京时间）｜ 扫描范围：{report["coverage"]}'

    html = f'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{esc(subject)}</title></head>
<body style="margin:0;background:#f1f5f9;color:#0f172a;font:14px/1.55 -apple-system,BlinkMacSystemFont,'PingFang SC','Microsoft YaHei',Arial,sans-serif">
<div style="max-width:920px;margin:auto;padding:16px;background:#ffffff">
  <div style="background:#0f172a;color:#ffffff;padding:16px 18px;border-radius:10px">
    <div style="font-size:12px;color:#94a3b8">{esc(report["day"])} · 固定黄金窗盘中简报{"（演练预览）" if not live else ""}</div>
    <h1 style="font-size:21px;margin:4px 0 6px">{esc(report["headline"])}</h1>
    <div style="font-size:13px;color:#e2e8f0;margin-bottom:10px">{esc(report["subtitle"])}</div>
    <div style="border-top:1px solid #334155;padding-top:8px">{idx_html}</div>
  </div>
  {notice_html}
  {temp_html}
  <h2 style="font-size:16px;margin:18px 0 4px;color:#0f172a">一、{esc(report["active_heading"])}</h2>
  <p style="margin:0 0 8px;font-size:12px;color:#64748b">{esc(report["active_hint"])}</p>
  {active_html}
  <h2 style="font-size:16px;margin:18px 0 4px;color:#0f172a">二、已封涨停情绪标杆（全市场共 {breadth["limit_up"]} 只涨停，精选前 {len(report["limit_up_leaders"])} 只）</h2>
  <p style="margin:0 0 8px;font-size:12px;color:#64748b">已封死的票不占用上面的活票名额，专门用来看大资金最认可的方向和封单强弱。</p>
  {lu_html}
  {risk_section_html}
  <h2 style="font-size:16px;margin:18px 0 4px;color:#0f172a">三、今天哪些主线题材在动？（精选最强 {len(report["resonance_cards"])} 个方向）</h2>
  <p style="margin:0 0 8px;font-size:12px;color:#64748b">核心股率先启动时，对照下方同板块梯队，优先盯领涨大哥、补涨二哥和大盘中军的联动反应。</p>
  {cards_html}
  {sbz_section_html}
  <div style="color:#64748b;font-size:12px;border-top:1px solid #e2e8f0;padding-top:10px;margin-top:18px">
    <div>{esc(footer_meta)}</div>
    <div style="margin-top:4px">{esc(DISCLAIMER)}</div>
  </div>
</div></body></html>'''

    text_parts = [
        subject,
        f'{report["headline"]} — {report["subtitle"]}',
        *([notice] if notice else []),
        idx_text,
        temp_text,
        f'一、{report["active_heading"]}\n' + ('\n'.join(active_rows_text) or empty),
        f'二、已封涨停情绪标杆（共 {breadth["limit_up"]} 只）\n' + ('\n'.join(lu_rows_text) or '暂无涨停'),
    ]
    if risk_text_lines:
        text_parts.append('高位大跌/核按钮风险提醒\n' + '\n'.join(risk_text_lines))
    text_parts.append('三、主线题材联动\n' + ('\n'.join(card_text_parts) or '暂无明显合力主线'))
    text_parts.append(
        '四、独立风向标：“三板组”短庄偷袭提醒\n' + SANBANZU_EXPLAINER + '\n'
        + ('\n'.join(sbz_rows_text) or '当前“三板组”短庄池暂无明显异动。')
    )
    text_parts.append(footer_meta + '\n' + DISCLAIMER)
    return subject, '\n\n'.join(text_parts), html


_RETRY_SECONDS = 15
_MAX_EMAIL_ATTEMPTS = 3  # Initial delivery plus two retries.
# Legacy smtp_error did not distinguish a timeout after server acceptance.
_TERMINAL = {'sending', 'sent', 'partial', 'uncertain', 'smtp_error'}
_REJECTED = (DataError, smtplib.SMTPAuthenticationError, smtplib.SMTPConnectError,
             smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPDataError, ssl.SSLError)


def _send_golden_email(cfg, subject, text, html):
    connection = None
    try:
        try:
            mail = settings(cfg, require=True)
            msg = _build_message(mail, subject, text, html)
            if len(mail['recipients']) > 1:
                msg.replace_header('To', mail['sender'])
            tls = ssl.create_default_context()
            if mail['ssl']:
                connection = smtplib.SMTP_SSL(mail['host'], mail['port'], timeout=15, context=tls)
            else:
                connection = smtplib.SMTP(mail['host'], mail['port'], timeout=15)
                connection.ehlo()
                connection.starttls(context=tls)
                connection.ehlo()
            connection.login(mail['user'], os.environ['SMTP_PASSWORD'])
        except (OSError, ValueError, KeyError) as exc:
            # smtplib.SMTPException is itself an OSError. This scope ends before DATA.
            raise DataError(f'SMTP 发送前失败（{type(exc).__name__}）') from None
        try:
            refused = connection.send_message(msg, from_addr=mail['sender'], to_addrs=mail['recipients'])
        except (ssl.SSLEOFError, ssl.SSLZeroReturnError):
            raise smtplib.SMTPServerDisconnected('SMTP TLS 连接在投递期间断开') from None
        return now(), 'partial' if refused else 'sent'
    finally:
        if connection is not None:
            try:
                connection.quit()
            except OSError:
                pass
            finally:
                try:
                    connection.close()
                except OSError:
                    pass


class GoldenEmailDispatcher:
    """One durable reservation per attempt. An unresolved reservation blocks resends."""

    def __init__(self, cfg, *, send_email=False, ledger_path=None, reports_dir=None, mode='golden_live', clock=now):
        self.cfg = cfg
        self.send_email = send_email
        self.mode = mode
        self.clock = clock
        self.path = Path(ledger_path or Path(cfg['data_dir']) / 'golden_windows_ledger.jsonl')
        self.reports = Path(reports_dir or Path(cfg['reports_dir']) / 'golden_windows')

    def _delivery_state(self, ledger, day, window_id):
        attempts = [r for r in ledger if r.get('day') == day and r.get('window_id') == window_id
                    and r.get('delivery_route', 'smtp') == 'smtp']
        if any(r.get('email_status') in _TERMINAL for r in attempts):
            return 'duplicate_skipped'
        rejected = [r for r in attempts if r.get('email_status') == 'rejected']
        if len(rejected) >= _MAX_EMAIL_ATTEMPTS:
            return 'duplicate_skipped'
        if rejected and rejected[-1].get('retry_at') and self.clock() < stamp(rejected[-1]['retry_at']):
            return 'cooldown'
        return None

    def delivery_state(self, day, window_id):
        if self.send_email:
            with ledger_lock(self.path):
                return self._delivery_state(read_ledger(self.path), day, window_id)
        return None

    def already_sent(self, day, window_id):
        return self.delivery_state(day, window_id) == 'duplicate_skipped'

    def dispatch(self, report, *, live=True):
        day, window_id = report['day'], report['window_id']
        if self.send_email and not live:
            raise DataError('演练预览模式禁止真实外发邮件')
        alert_id = f'{window_id}-{uuid4().hex[:10]}'
        with ledger_lock(self.path):
            if self.send_email:
                blocked = self._delivery_state(read_ledger(self.path), day, window_id)
                if blocked:
                    return dict(alert_id=alert_id, day=day, window_id=window_id, email_status=blocked)

            subject, text, html = render_golden_email(report, live=live)
            folder = self.reports / day
            folder.mkdir(parents=True, exist_ok=True)
            html_path = folder / f'{alert_id}.html'
            json_path = folder / f'{alert_id}.json'
            tmp = NamedTemporaryFile(mode='w', encoding='utf-8', dir=folder, delete=False)
            try:
                with tmp:
                    tmp.write(html)
                    tmp.flush()
                os.replace(tmp.name, html_path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
            write_json(json_path, dict(report, subject=subject, alert_id=alert_id))
            row = {
                'alert_id': alert_id,
                'day': day,
                'mode': self.mode if live else 'preview',
                'window_id': window_id,
                'window_title': report['window_title'],
                'delivery_route': 'smtp' if self.send_email else 'preview',
                'tick_time': report['tick_time'],
                'received_at': report['received_at'],
                'baseline_status': report.get('baseline_status'),
                'baseline_time': report.get('baseline_time'),
                'sent_at': None,
                'email_status': 'sending' if self.send_email else 'preview',
                'subject': subject,
                'entry_prices': report['entry_prices'],
                'entry_times': report['entry_times'],
                'outcomes': {'5m': None, '30m': None, 'close': None},
                'html': str(html_path),
                'json': str(json_path),
            }
            with self.path.open('a+b') as stream:
                # A previous crash may have left a partial last line without a newline.
                if stream.tell():
                    stream.seek(-1, os.SEEK_END)
                    if stream.read(1) != b'\n':
                        stream.write(b'\n')
                stream.write((canonical(row) + '\n').encode())
                if self.send_email:
                    stream.flush()
                    os.fsync(stream.fileno())
        if not self.send_email:
            return row

        try:
            sent_at, status = _send_golden_email(self.cfg, subject, text, html)
            row.update(sent_at=millis(sent_at), email_status=status)
        except Exception as exc:
            status = 'rejected' if isinstance(exc, _REJECTED) else 'uncertain'
            row['email_status'] = status
            if status == 'rejected':
                row['retry_at'] = (self.clock() + timedelta(seconds=_RETRY_SECONDS)).isoformat()
            LOG.warning('黄金窗 %s 邮件投递 %s（%s）', window_id, status, type(exc).__name__)

        # Replace just our reservation, preserving concurrent deliveries and backfills.
        with ledger_lock(self.path):
            ledger = read_ledger(self.path)
            for i, item in enumerate(ledger):
                if item.get('alert_id') == alert_id:
                    ledger[i] = row
                    break
            else:
                raise DataError('黄金窗投递占位丢失，请人工核对台账')
            _atomic(self.path, ''.join(canonical(r) + '\n' for r in ledger).encode())
        return row


def _save_baseline(cache_dir, day, key, quotes):
    path = Path(cache_dir) / f'{day}-{key}.json.gz'
    serial = [dict(asdict(t), tick_time=t.tick_time.isoformat(),
                   received_at=t.received_at.isoformat() if t.received_at else None) for t in quotes]
    captured_at = max((t.received_at or t.tick_time for t in quotes), default=now())
    payload = dict(day=day, key=key, captured_at=millis(captured_at),
                   coverage_count=sum(t.code not in INDEX_IDS for t in quotes), quotes=serial)
    _atomic(path, gzip.compress(canonical(payload).encode()))
    return path


def _load_baseline(cache_dir, day, key):
    path = Path(cache_dir) / f'{day}-{key}.json.gz'
    if not path.exists():
        return None
    try:
        with gzip.open(path, 'rt', encoding='utf-8') as stream:
            payload = json.load(stream)
        rows = payload
        if isinstance(payload, dict):
            if (payload['day'] != day or payload['key'] != key
                    or stamp(payload['captured_at']).date().isoformat() != day):
                raise DataError('基准元数据不匹配')
            rows = payload['quotes']
            if payload['coverage_count'] != sum(r['code'] not in INDEX_IDS for r in rows):
                raise DataError('基准覆盖数不匹配')
        return [
            QuoteTick(**dict(r, tick_time=stamp(r['tick_time']),
                             received_at=stamp(r['received_at']) if r.get('received_at') else None))
            for r in rows
        ]
    except (DataError, OSError, EOFError, zlib.error, ValueError, KeyError, TypeError):
        LOG.warning('黄金窗 %s 基准缓存无效，忽略 %s', key, path)
        return None


class GoldenWindowLiveRunner:
    """Runs 4 full-market golden window emails + 4-hour silent WS active push for V4 + 三板组."""

    def __init__(self, db, sanbanzu_all, sanbanzu_s, golden_dispatcher, ws_runner, *,
                 cache_dir, reports_dir, golden_reserve_mb=60.0, clock=now,
                 ws_scope='v4', ws_sanbanzu_scope='all', max_snapshot_attempts=4,
                 board_flush_interval=0.35):
        self.board_flush_interval = board_flush_interval
        self.db = db
        self.sanbanzu_all = dict(sanbanzu_all or {})
        self._pin_retry_at = 0
        self._prepare_threads = []
        self.live_board = LiveBoardTracker(db, self.sanbanzu_all)
        self.board_latency = DayLatency()
        self.sanbanzu_s = dict(sanbanzu_s or {})
        self.golden_dispatcher = golden_dispatcher
        self.ws_runner = ws_runner
        self.cache_dir = Path(cache_dir)
        self.reports_dir = Path(reports_dir)
        self.golden_reserve_bytes = int(max(0.0, golden_reserve_mb) * MIB)
        self.clock = clock
        self.ws_scope = ws_scope
        self.ws_sanbanzu_scope = ws_sanbanzu_scope
        self.baselines = {}
        self.done_windows = set()
        self.window_results = []
        self.tier_history = []
        self.ws_exhausted = False
        self._last_check_mono = -1e9
        self._retry_after_mono = {}
        self.max_snapshot_attempts = max_snapshot_attempts
        self._attempts = Counter()
        self._pending_reports = {}
        self.all_stocks = self.db.rq_watchlist('all')
        self._remaining = {f"scan:{w['id']}" for w in GOLDEN_WINDOWS}
        self._remaining.update(f"base:{w['id']}" for w in GOLDEN_WINDOWS if w['baseline_start'])
        self._snapshot_slots = len(self._remaining)
        self._stop = Event()

    def _reserve_bytes(self, *, after_capture=False):
        # Six unique snapshots: 09:25 doubles as the 09:32 baseline.
        remaining = max(0, len(self._remaining) - int(after_capture))
        return max(10 * MIB * remaining, self.golden_reserve_bytes * remaining // self._snapshot_slots)

    def _ws_tiers(self):
        return self._with_anomaly_pins(*self._ws_tiers_without_pins())

    def _ws_tiers_without_pins(self):
        extra = tuple(self.sanbanzu_all if self.ws_sanbanzu_scope == 'all' else self.sanbanzu_s)
        full_pool = self.db.rq_watchlist(self.ws_scope, extra_codes=extra)
        s_pool = self.db.rq_watchlist('v4_s', extra_codes=tuple(self.sanbanzu_s))
        mini_pool = [c for c in _core_watchlist(self.db)[:20] if tier_rank(self.db.by_obid[c]['v4_tier']) == 0][:10]
        return full_pool, s_pool, mini_pool

    @property
    def anomaly_pins(self):
        return self.live_board.anomaly_pins

    @anomaly_pins.setter
    def anomaly_pins(self, pins):
        self.live_board.anomaly_pins = tuple(pins)

    def _pins_need_reconnect(self, accepted, requested, next_tier):
        missing = set(self.anomaly_pins) - accepted - requested
        if not missing or next_tier == 'paused' or wall.monotonic() < self._pin_retry_at:
            return False
        self._pin_retry_at = wall.monotonic() + 60
        return True

    def _with_anomaly_pins(self, *pools):
        return tuple(list(dict.fromkeys([*pool, *self.anomaly_pins])) for pool in pools)

    def _select_ws_tier(self, guard, full_pool, s_pool, mini_pool):
        # Compare base tiers before adding pins so watch-list churn alone
        # cannot bypass the reconnect cooldown by flipping the quota tier.
        smaller_core = len(full_pool) > len(s_pool) + 20
        full_pool, s_pool, mini_pool = self._with_anomaly_pins(full_pool, s_pool, mini_pool)
        reserve = self._reserve_bytes()
        ws_headroom = max(0, guard.available - reserve)
        if guard.persistent_degrade or ws_headroom < 120 * MIB:
            return ('mini', mini_pool) if ws_headroom >= 16 * MIB else ('paused', [])
        if smaller_core and ws_headroom < 350 * MIB:
            return 's_core', s_pool
        return 'full', full_pool

    def _ws_allows(self, guard, needed_bytes):
        reserve = self._reserve_bytes()
        return guard.allows(reserve + needed_bytes)

    def _fetch_full_market(self, sdk, guard):
        all_stocks = self.all_stocks
        requested = [*INDEX_NAMES, *all_stocks]
        # Measured full-market snapshot (5,029 symbols) is ~4-5.5 MB; cap conservative estimate at 8 MiB
        # instead of linear 9 KB/symbol (which would overcount 5,025 symbols as 43 MiB).
        cost = min(guard.snapshot_cost(len(all_stocks)), 8 * MIB)
        guard.refresh()
        if not guard.try_record(cost, reserve=self._reserve_bytes(after_capture=True)):
            LOG.warning('米筐剩余配额不足，跳过本次全市场快照（需约 %.1f MiB，剩余 %.1f MiB）',
                        cost / MIB, guard.available / MIB)
            return None, None
        rows = snapshot_rows(sdk, requested)
        received = self.clock()
        req_set = set(requested)
        quotes = [t for row in rows if (t := quote_from_row(row, received)) and t.code in req_set]
        return quotes, received

    def _baseline(self, day, spec):
        key = spec['baseline_key']
        if not key or key in self.baselines:
            return self.baselines.get(key)
        cached = _load_baseline(self.cache_dir, day, key)
        if cached:
            try:
                quotes = validate_golden_snapshot(
                    cached, day, len(self.all_stocks), window_id='0925' if key == '0925' else spec['id'],
                    is_baseline=key != '0925')
            except DataError:
                return None
            self.baselines[key] = quotes
            return quotes
        return None

    def _capture(self, sdk, day, guard, spec, *, baseline=False):
        win_id = spec['id']
        task = ('base:' if baseline else 'scan:') + win_id
        if task not in self._remaining or wall.monotonic() < self._retry_after_mono.get(task, 0):
            return None
        if baseline and self._baseline(day, spec):
            self._remaining.discard(task)
            return None
        self._attempts[task] += 1
        try:
            quotes, received = self._fetch_full_market(sdk, guard)
            quotes = validate_golden_snapshot(quotes, day, len(self.all_stocks),
                                              window_id=win_id, is_baseline=baseline)
        except Exception as exc:
            self._retry_after_mono[task] = wall.monotonic() + _RETRY_SECONDS
            exhausted = self._attempts[task] >= self.max_snapshot_attempts
            if exhausted:
                self._remaining.discard(task)
            LOG.warning('黄金窗 %s 快照第 %d 次失败（%s），%s', task, self._attempts[task],
                        type(exc).__name__, '达到上限，停止重试' if exhausted else '15 秒后重试')
            return None

        self._remaining.discard(task)
        key = spec['baseline_key'] if baseline else spec['save_as_baseline']
        if key:
            self.baselines[key] = quotes
            try:
                _save_baseline(self.cache_dir, day, key, quotes)
            except OSError:
                LOG.warning('黄金窗 %s 缓存写入失败，本进程沿用已验收的内存基准', key)
        if baseline:
            return None
        return analyze_golden_window(
            win_id, quotes, self._baseline(day, spec), self.db, self.sanbanzu_all,
            day=day, coverage=f'全市场沪深 {len(quotes) - len(INDEX_NAMES)} 只股票 + 4 大盘指数',
            received_at=received,
        )

    def check_golden_windows(self, sdk, day, guard, *, force=False):
        mono = wall.monotonic()
        if not force and mono - self._last_check_mono < 0.8:
            return []
        self._last_check_mono = mono
        clock = self.clock()
        if clock.date().isoformat() != day:
            return []
        t_now = clock.time()
        fired = []
        for spec in GOLDEN_WINDOWS:
            win_id = spec['id']
            if spec['baseline_start']:
                if t_now > time.fromisoformat(spec['baseline_end']):
                    self._remaining.discard(f'base:{win_id}')
                elif in_window(t_now, spec['baseline_start'], spec['baseline_end']):
                    self._capture(sdk, day, guard, spec, baseline=True)

            scan = f'scan:{win_id}'
            if t_now > time.fromisoformat(spec['scan_end']):
                self._remaining.discard(scan)
            if win_id in self.done_windows or not in_window(t_now, spec['scan_start'], spec['scan_end']):
                continue
            if scan not in self._remaining and win_id not in self._pending_reports:
                continue
            if mono < self._retry_after_mono.get(scan, 0):
                continue
            state = self.golden_dispatcher.delivery_state(day, win_id)
            if state == 'duplicate_skipped':
                self.done_windows.add(win_id)
                self._remaining.discard(scan)
                continue
            if state == 'cooldown':
                continue
            report = self._pending_reports.get(win_id) or self._capture(sdk, day, guard, spec)

            def expired():
                current = self.clock()
                return current.date().isoformat() != day or current.time() > time.fromisoformat(spec['scan_end'])

            late = expired()
            if not late and not report:
                continue
            if late or expired():
                self._remaining.discard(scan)
                result = dict(day=day, window_id=win_id, email_status='expired', reason='已超过黄金窗发送截止时间')
                LOG.warning('黄金窗 %s expired，停止投递', win_id)
            else:
                result = self.golden_dispatcher.dispatch(report, live=True)
            status = result['email_status']
            if status in ('rejected', 'cooldown') and not self.golden_dispatcher.already_sent(day, win_id):
                self._pending_reports[win_id] = report
                self._retry_after_mono[scan] = wall.monotonic() + _RETRY_SECONDS
            else:
                self.done_windows.add(win_id)
                self._pending_reports.pop(win_id, None)
            self.window_results.append(result)
            fired.append(result)
            LOG.info('黄金窗【%s】处理完成，状态=%s', spec['short_title'], status)
        return fired

    def write_telemetry(self, day, guard):
        folder = self.reports_dir / day
        folder.mkdir(parents=True, exist_ok=True)
        estimated, used, limit = guard.usage()
        payload = {
            'day': day,
            'updated_at': millis(self.clock()),
            'ws_frames': self.ws_runner.frames,
            'ws_latency_ms': self.ws_runner.latency_stats(),
            'ws_silent_signals': len(self.ws_runner.results),
            'ws_tier_history': self.tier_history,
            'estimated_bytes_mb': round(estimated / MIB, 2),
            'server_used_mb': round(used / MIB, 2) if used is not None else None,
            'server_limit_mb': round(limit / MIB, 2) if limit is not None else None,
            'golden_windows': self.window_results.copy(),
        }
        path = folder / 'ws_telemetry.json'
        write_json(path, payload)
        return path

    def _golden_loop(self, sdk, day, guard):
        try:
            while not self._stop.is_set():
                self.check_golden_windows(sdk, day, guard)
                guard.refresh()
                self._stop.wait(0.5)
        finally:
            self._stop.set()

    def run_live(self, sdk, day, guard):
        with live_process_lock(self.golden_dispatcher.cfg['data_dir'], 'golden-live'):
            if current_thread() is not main_thread():
                return self._run_live(sdk, day, guard)
            previous = signal.signal(signal.SIGTERM, lambda *_: self._stop.set())
            try:
                return self._run_live(sdk, day, guard)
            finally:
                signal.signal(signal.SIGTERM, previous)

    def _prepare_anomaly_radar(self, sdk, day, guard):
        from contextlib import closing
        from .anomaly import build_calendar_rank
        from .official_notices import sync_notices_to_store
        from .providers.rqsdk import RqsdkProvider
        from .storage import Store

        root = self.cache_dir.parent
        path = root / 'anomaly_anchors' / (day+'.json.gz')
        try:
            if self._stop.is_set():
                return
            cached = load_anchors(path, day)
            with closing(Store(root)) as store:
                verified = set(store.get_official_notice_days(before=day))
                try:
                    prepared = None if cached else store.cache_get('rqsdk:prepared:v2:'+day)
                    if cached:
                        dates = list(cached[1])
                    elif prepared:
                        dates = prepared['trading_dates']
                    else:
                        start = (date.fromisoformat(day)-timedelta(days=90)).isoformat()
                        dates = RqsdkProvider({}, store, client=sdk, stop=self._stop).trading_dates(start, day)
                    missing = [d for d in dates if d < day][-30:]
                    missing = [d for d in missing if d not in verified]
                    if missing:
                        # State rebuild also needs the successors of older stored notices.
                        first = min((r['day'] for r in store.get_official_notices()), default=dates[0])
                        if first < dates[0]:
                            dates = RqsdkProvider({}, store, client=sdk, stop=self._stop).trading_dates(first, day)
                        if self._stop.is_set():
                            return
                        sync_notices_to_store(store, missing, trading_dates=dates, stop=self._stop)
                        verified.update(missing)
                except Exception as exc:
                    LOG.warning('公告未补齐，保留本地记录（%s）', type(exc).__name__)
                if self._stop.is_set():
                    return
                if cached and sorted(verified) == cached[2]:
                    market, rank, _ = cached
                else:
                    if not store.cache_get('rqsdk:prepared:v2:'+day):
                        reserve = self._reserve_bytes()
                        headroom = guard.available-reserve
                        floor = next((n*MIB for n in (350, 120, 16) if headroom >= n*MIB), 0)
                        if self.clock() >= at(day, '09:30:00') or not guard.try_record(
                                64*MIB, reserve=reserve+max(floor, guard.normal_reserve)):
                            if not cached:
                                return
                            LOG.warning('公告已更新，等待盘前历史重建')
                            return
                    provider = RqsdkProvider({}, store, client=sdk, stop=self._stop)
                    if self._stop.is_set():
                        return
                    snapshot = provider.prepare(day)
                    market = provider.anchors
                    sessions = snapshot['trading_dates']
                    if not any(d > day for d in sessions):
                        try:
                            end = (date.fromisoformat(day)+timedelta(days=20)).isoformat()
                            future = provider.trading_dates(day, end)
                            sessions = [*sessions, *[d for d in future if d > day][:1]]
                        except DataError:
                            LOG.warning('下一交易日待确认，保留序号推演')
                    rank = build_calendar_rank(sessions)
                    if not market.stocks:
                        return
                    try:
                        if self._stop.is_set():
                            return
                        save_anchors(path, market, rank, verified)
                    except OSError:
                        LOG.warning('无法写入盘前雷达缓存')
                notices = store.get_official_notices()
                status = store.official_notice_status()
            radar = evaluate_anomaly_radar(market, rank, {}, {}, notices, load_anomaly_watchlists(root),
                                           notice_status=status, updated_at=millis(self.clock()))
            if self._stop.is_set():
                return
            self.anomaly_pins = pinned_codes(radar)
            self.live_board.anomaly_context = dict(precomputed=market, rank=rank, data_dir=root,
                                                   official_notices=notices, notice_status=status,
                                                   background=True, initial=radar)
            # A separate file avoids racing the main board's background writer.
            extra = set(self.anomaly_pins)-set(self._ws_tiers_without_pins()[0])
            supplement = root/'board_static'/(day+'.radar.json.gz')
            if extra and self.clock() < at(day, '09:30:00') and not supplement.exists():
                reserve = self._reserve_bytes()
                floor = next((n*MIB for n in (350, 120, 16) if guard.available-reserve >= n*MIB), 0)
                if guard.try_record(2*MIB, reserve=reserve+max(floor, guard.normal_reserve)):
                    data = collect_static(sdk, day, sorted(extra), {}, stop=self._stop)
                    if not self._stop.is_set():
                        save_static(supplement, day, data)
        except Exception as exc:
            LOG.warning('跳过异动雷达准备（%s）', type(exc).__name__)

    def _prepare_board(self, sdk, day, guard, pool):
        path = self.cache_dir.parent / 'board_static' / (day + '.json.gz')
        try:
            if self._stop.is_set():
                return
            cached = load_static(path, day)
            if (isinstance(cached.get('stocks'), dict) and cached['stocks'] and not cached.get('is_demo')
                    and all(isinstance(row, dict) for row in cached['stocks'].values())):
                if self._stop.is_set():
                    return
                self.live_board.static_meta = cached['stocks']
                return
            if self.clock() >= at(day, '09:30:00'):
                LOG.warning('已开盘，跳过米筐底表补拉')
                return
            reserve = self._reserve_bytes()
            headroom = guard.available - reserve
            # Optional history must not itself force a WS tier change.
            minimum = next((n*MIB for n in (350, 120, 16) if headroom >= n*MIB), 0)
            if not guard.try_record(8*MIB, reserve=reserve+max(minimum, guard.normal_reserve)):
                LOG.warning('配额不足，跳过行情底表')
                return
            data = collect_static(sdk, day, pool, BOARD_INDICES, stop=self._stop)
            if self._stop.is_set():
                return
            save_static(path, day, data)
            self.live_board.static_meta = data
        except Exception as exc:
            LOG.warning('跳过行情底表（%s）', type(exc).__name__)

    def _run_live(self, sdk, day, guard):
        if day != self.clock().date().isoformat():
            raise DataError('实时模式仅允许北京时间当日；演练请用 --mode preview')
        if not safe_call(sdk.get_trading_dates, day, day):
            raise DataError('米筐交易日历确认当日不开市')
        guard.require_initial_quota()
        full_pool, s_pool, mini_pool = self._ws_tiers_without_pins()
        for name, target, extra in (('anomaly-radar', self._prepare_anomaly_radar, ()),
                                    ('board-static', self._prepare_board, (full_pool,))):
            thread = Thread(target=target, args=(sdk, day, guard, *extra), name=name, daemon=True)
            try:
                thread.start()
                self._prepare_threads.append(thread)
            except RuntimeError:
                LOG.warning('准备线程 %s 不可用，跳过', name)
        LOG.info('启动【4 黄金窗邮件 + 4 小时 V4/三板组实时推送】双通道监控：WS 满配 %s 只（S级降档 %s 只，保留 %.0f MiB 给黄金窗邮件）',
                 len(full_pool), len(s_pool), self._reserve_bytes() / MIB)

        try:
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix='golden-win') as executor:
                worker = executor.submit(self._golden_loop, sdk, day, guard)
                try:
                    self._ws_loop(sdk, day, guard, full_pool, s_pool, mini_pool)
                finally:
                    self._stop.set()
                    worker.result()
        finally:
            self._stop.set()
            deadline = wall.monotonic() + 2
            for thread in self._prepare_threads:
                thread.join(max(0, deadline - wall.monotonic()))
                if thread.is_alive():
                    LOG.warning('准备线程 %s 尚未退出', thread.name)
            telemetry_path = self.write_telemetry(day, guard)
        return {
            'mode': 'golden_live',
            'day': day,
            'golden_windows': self.window_results,
            'ws_frames': self.ws_runner.frames,
            'ws_latency_ms': self.ws_runner.latency_stats(),
            'ws_silent_signals': len(self.ws_runner.results),
            'ws_tier_history': self.tier_history,
            'estimated_bytes_mb': round(guard.estimated_bytes / MIB, 2),
            'telemetry': str(telemetry_path),
        }

    def _ws_loop(self, sdk, day, guard, full_pool, s_pool, mini_pool):
        close_deadline = at(day, '15:01:00')
        while not self._stop.is_set() and self.clock() < close_deadline and self.clock().date().isoformat() == day:
            session = _session_interval(day, self.clock())
            if not session:
                break
            start, end = session
            delay = (start - self.clock()).total_seconds()
            if delay > 0:
                self._stop.wait(min(delay, 5))
                continue
            if self.ws_exhausted:
                self._stop.wait(5)
                continue
            tier_name, pool = self._select_ws_tier(guard, full_pool, s_pool, mini_pool)
            if not pool:
                LOG.warning('WS 额度已触发保护线（保留 %.0f MiB 专供黄金窗邮件），暂停 WS 推送，继续准时守候剩余黄金窗',
                            self._reserve_bytes() / MIB)
                self._stop.wait(10)
                continue
            self._run_ws_segment(sdk, day, end, tier_name, pool, guard, full_pool, s_pool, mini_pool)
            self.write_telemetry(day, guard)

    def _run_ws_segment(self, sdk, day, end, tier_name, pool, guard, full_pool, s_pool, mini_pool):
        ids = {*BOARD_INDICES, *STATUTORY_INDICES, *pool}
        pins_at_start = set(self.anomaly_pins)
        ids.update(pins_at_start)
        ws = RqLiveWsClient(timeout=5)
        accounted = 0
        self.tier_history.append({'time': millis(self.clock()), 'tier': tier_name, 'stocks': len(pool)})
        LOG.info('连接米筐 WebSocket 实时主动推送：档位=%s，订阅 %s 只股票 + 最多 7 指数（静默测延迟，不发盘中刷屏邮件）',
                 tier_name, len(pool))
        try:
            ws.connect()
            ws.authenticate(live_token())
            accepted = set()
            for channels in (ids, ids-STATUTORY_INDICES.keys(), ids-STATUTORY_INDICES.keys()-{'000688.XSHG'}):
                try:
                    subscribed = ws.subscribe(sorted('tick_' + c for c in channels)).get('subscribed') or []
                except DataError:
                    continue
                accepted.update({c.removeprefix('tick_') for c in subscribed}.intersection(ids))
                if SH_INDEX in accepted and (not pool or accepted.intersection(pool)):
                    break
            # A successful response may acknowledge only part of the request.
            # Retry each index separately and group pins to bound socket round trips.
            for _ in range(2):
                groups = [{c} for c in sorted((BOARD_INDICES.keys() | STATUTORY_INDICES.keys()) - accepted)]
                if pins_at_start - accepted:
                    groups.append(pins_at_start - accepted)
                if not groups:
                    break
                for group in groups:
                    try:
                        subscribed = ws.subscribe(sorted('tick_'+c for c in group)).get('subscribed') or ()
                        accepted.update(c.removeprefix('tick_') for c in subscribed if c.removeprefix('tick_') in group)
                    except WsQuotaExceeded:
                        raise
                    except (DataError, OSError):
                        continue
            missing_indices = sorted(STATUTORY_INDICES.keys() - accepted)
            missing_pins = sorted(pins_at_start - accepted)
            self.tier_history[-1].update(requested_count=len(ids), accepted_count=len(accepted),
                                         statutory_complete=not missing_indices, missing_statutory=missing_indices,
                                         missing_pins=missing_pins, missing_board=sorted(BOARD_INDICES.keys()-accepted))
            if ids - accepted:
                LOG.warning('WS 订阅覆盖不足 %d/%d，缺法定基准 %s，缺必盯股 %s',
                            len(accepted), len(ids), missing_indices, missing_pins)
            if SH_INDEX not in accepted or (pool and not accepted.intersection(pool)):
                raise DataError('米筐未确认上证指数或股票频道订阅')
            self.live_board.retain_channels(accepted)
            batch = {}
            step = wall.monotonic() + 3
            board_batch = {}
            board_step = wall.monotonic() + self.board_flush_interval
            last_feed = wall.monotonic()
            while not self._stop.is_set() and self.clock() < end:
                # Allow for the next 64 KiB socket read including our 25% accounting margin.
                if not self._ws_allows(guard, int((ws.wire_bytes - accounted + 65536) * 1.25)):
                    LOG.info('WS 接近预留保护线，主动断开并检查是否降档')
                    break
                ws.sock.settimeout(min(0.15, max(0.02, min(step, board_step) - wall.monotonic())))
                msg = None
                try:
                    msg = ws.recv_json()
                except socket.timeout:
                    pass
                if msg and msg.get('action') == 'feed':
                    last_feed = wall.monotonic()
                    row = msg['data'] | {'channel': msg.get('channel')} if isinstance(msg.get('data'), dict) else msg
                    feed_now = self.clock()
                    quote = quote_from_row(row, feed_now, keep_invalid_reference=True)
                    if quote and quote.code in accepted:
                        lag_ms = (feed_now - quote.tick_time).total_seconds() * 1000
                        if 0 <= lag_ms <= 60000:
                            self.ws_runner.ws_lags_ms.append(round(lag_ms, 1))
                            self.board_latency.add(round(lag_ms, 1))
                        if quote.pre_close > 0 and (quote.code not in batch or quote.tick_time > batch[quote.code].tick_time):
                            batch[quote.code] = quote
                        if quote.code not in board_batch or quote.tick_time > board_batch[quote.code].tick_time:
                            board_batch[quote.code] = quote

                estimated = int((ws.wire_bytes - accounted) * 1.25)
                due = wall.monotonic() >= step
                if estimated and (due or estimated >= 65536):
                    guard.record(estimated)
                    accounted = ws.wire_bytes
                if due:
                    received = self.clock()
                    if batch:
                        strategy_quotes = [q for c, q in batch.items() if c != '000688.XSHG' and c not in STATUTORY_INDICES]
                        if strategy_quotes:
                            self.ws_runner.process(strategy_quotes, received, received,
                                                   f'WS主动推送({tier_name}) · {len(accepted)} 频道')
                if (due and batch) or (board_batch and wall.monotonic() >= board_step):
                    flush_now = received if due else self.clock()
                    try:
                        self.live_board.ingest(
                            board_batch.values(), flush_now, mode='live', is_demo=False, tier=tier_name,
                            subscribed_count=len(accepted), frames=self.ws_runner.frames,
                            latency_stats=self.board_latency.supplement(self.ws_runner.latency_stats()),
                            quota_usage=guard.usage())
                        self.live_board.write_snapshot(self.reports_dir, day)
                    except (OSError, ValueError, TypeError) as exc:
                        LOG.warning('实时对表快照更新失败（%s）', type(exc).__name__)
                    board_batch.clear()
                    board_step = wall.monotonic() + self.board_flush_interval
                if due:
                    if batch:
                        batch.clear()
                        if self.ws_runner.frames % 20 == 0 and self.ws_runner.ws_lags_ms:
                            lat = self.ws_runner.latency_stats()
                            LOG.info('WS 4小时心跳[%s]：已处理 %s 帧，中位延迟 %.0f ms（≤3秒 %.1f%%），总估算已用 %.1f MiB',
                                     tier_name, self.ws_runner.frames, lat['median'], lat['within_3s_pct'],
                                     guard.estimated_bytes / MIB)
                            self.write_telemetry(day, guard)
                    next_tier, _ = self._select_ws_tier(guard, full_pool, s_pool, mini_pool)
                    if self._pins_need_reconnect(accepted, pins_at_start, next_tier):
                        break
                    if next_tier != tier_name:
                        LOG.warning('WS 流量保护触发自动平滑降档：%s → %s（确保全天不断流且保底 4 封邮件）',
                                    tier_name, next_tier)
                        break
                    step += 3 * (1 + int((wall.monotonic() - step) // 3))
                if wall.monotonic() - last_feed > 30 and in_window(self.clock().time(), '09:30:30', '14:59:30'):
                    raise ConnectionError('米筐行情心跳超时')
        except WsQuotaExceeded:
            if tier_name == 'mini':
                LOG.warning('米筐 WebSocket 返回 4003 配额超限，停止 WS 推送（仍守候黄金窗）')
                self.ws_exhausted = True
                return
            guard.degrade()
            LOG.warning('米筐 WebSocket 返回 4003，自动降档至核心小池保活')
        except (DataError, OSError) as exc:
            LOG.warning('米筐 WebSocket 断开（%s），3 秒后重连', type(exc).__name__)
            wall.sleep(3)
        finally:
            ws.close()
            guard.record(int((ws.wire_bytes - accounted) * 1.25))


def _synthetic_golden_snapshots(db, sanbanzu_all, day):
    """Build realistic 4-window full-market synthetic snapshots from the real 5,026-stock DB."""
    all_codes = db.rq_watchlist('all')
    featured = {
        # AI算力 / DeepSeek
        '600126.XSHG': (12.0, 4.2, 6.8, 7.1, 8.9, 10.0, 2200, 5600, 14000, 21000),
        '300766.XSHE': (36.0, 5.8, 9.4, 9.8, 12.6, 14.8, 3500, 9800, 24000, 39000),
        '002123.XSHE': (18.0, 3.1, 5.2, 5.0, 7.8, 8.4, 1500, 4200, 11000, 18500),
        '600797.XSHG': (14.5, 2.4, 4.1, 4.3, 6.2, 8.6, 1100, 3100, 9500, 16000),
        # 人形机器人
        '300718.XSHE': (54.0, 4.8, 8.1, 8.5, 9.2, 13.5, 2800, 7600, 19000, 31000),
        '000678.XSHE': (11.5, 10.0, 10.0, 10.0, 10.0, 10.0, 4200, 5800, 7200, 8100),  # 一字/秒板情绪标杆
        '603667.XSHG': (24.0, 3.4, 6.0, 5.8, 8.2, 9.1, 1800, 4900, 13500, 22000),
        # 华为昇腾 / 鸿蒙
        '000158.XSHE': (25.0, 2.9, 4.5, 4.2, 7.9, 8.5, 3100, 8900, 28000, 43000),
        '300339.XSHE': (52.0, 2.2, 3.8, 4.0, 6.8, 10.4, 2400, 7200, 21000, 35000),
        '002261.XSHE': (28.0, 10.0, 10.0, 10.0, 10.0, 10.0, 6500, 11000, 15000, 18000),
        # 低空经济 / 商业航天
        '002085.XSHE': (19.0, 1.8, 3.2, 3.1, 4.4, 7.6, 1600, 4600, 12000, 23500),
        '000547.XSHE': (10.2, 3.6, 5.9, 6.2, 8.7, 9.2, 1400, 4100, 11800, 19200),
        # 高位砸盘风险样本
        '002693.XSHE': (7.27, -6.2, -7.8, -8.5, -9.99, -9.99, 1900, 4800, 11000, 13000),
        '002229.XSHE': (8.54, -4.1, -5.6, -5.4, -6.3, -6.8, 1200, 3400, 9200, 12500),
        # 三板组标杆 & 现役先锋
        '000030.XSHE': (7.40, 4.5, 6.2, 5.8, 10.0, 10.0, 1300, 3200, 9600, 11200),
        '600280.XSHG': (4.20, -5.5, -7.2, -7.8, -10.0, -10.0, 950, 2800, 7500, 9100),
        '002868.XSHE': (16.5, 2.6, 3.8, 3.5, 4.1, 8.4, 680, 1900, 5200, 10500),
    }

    def build_frame(clock_str, stage_idx, index_gains, *, amt_scale=1.0, gain_offset=0.0):
        ts = at(day, clock_str)
        out = []
        for idx, code in enumerate(all_codes):
            is_20cm = code.startswith(('30', '68'))
            lim_mult = 1.20 if is_20cm else 1.10
            down_mult = 0.80 if is_20cm else 0.90
            if code in featured:
                f = featured[code]
                pre = f[0]
                gain = f[1 + stage_idx] + gain_offset
                amt_wan = f[6 + min(stage_idx, 3)] * amt_scale
                open_p = round(pre * (1 + f[1] / 100), 2)
            else:
                pre = round(6.0 + (idx % 35) * 0.7, 2)
                mod = (idx * 17 + stage_idx * 3) % 100
                if mod < 1:
                    gain = 20.0 if is_20cm else 10.0
                elif mod < 62:
                    gain = round(0.1 + (mod % 38) * 0.09, 2)
                elif mod < 97:
                    gain = round(-0.1 - (mod % 32) * 0.11, 2)
                else:
                    gain = round(-5.2 - (mod % 4) * 0.6, 2)
                amt_wan = (120 + (idx % 40) * 18 + stage_idx * 90) * amt_scale
                open_p = round(pre * (1 + gain * 0.6 / 100), 2)
            limit_up = round(pre * lim_mult, 2)
            limit_down = round(pre * down_mult, 2)
            raw_price = round(pre * (1 + gain / 100), 2)
            price = min(limit_up, max(limit_down, raw_price))
            is_lu = abs(price - limit_up) < 1e-6
            b1 = price if is_lu else round(price - 0.01, 2)
            b1_v = (int(1.8e8 / price) if code == '002261.XSHE' else int(9.5e7 / price) if is_lu else 2000)
            amount = round(amt_wan * 1e4, 2)
            volume = round(amount / price, 2) if price > 0 else 0.0
            out.append(QuoteTick(
                code=code, tick_time=ts, price=price, pre_close=pre, amount=amount, volume=volume,
                limit_up=limit_up, is_virtual_auction=False, received_at=ts,
                open_price=open_p, limit_down=limit_down, b1=b1, b1_v=b1_v,
            ))
        for (code, prior), ig in zip(zip(INDEX_NAMES, (3620.5, 11540.2, 2538.6, 4235.8)), index_gains):
            out.append(QuoteTick(code, ts, round(prior * (1 + ig / 100), 4), prior, received_at=ts))
        return out

    f_0925 = build_frame('09:25:12', 0, (0.28, 0.45, 0.72, 0.24))
    f_0932 = build_frame('09:32:00', 1, (0.52, 0.86, 1.34, 0.48))
    f_1130 = build_frame('11:30:00', 2, (0.48, 0.78, 1.20, 0.42), amt_scale=0.80)
    f_1301 = build_frame('13:01:30', 3, (0.76, 1.18, 1.82, 0.69), amt_scale=0.88)
    f_1428 = build_frame('14:28:00', 3, (0.71, 1.10, 1.68, 0.65), amt_scale=0.92, gain_offset=-0.2)
    f_1431 = build_frame('14:31:30', 4, (0.94, 1.46, 2.15, 0.85), amt_scale=1.15)
    return {
        '0925': (f_0925, None),
        '0932': (f_0932, f_0925),
        '1301': (f_1301, f_1130),
        '1431': (f_1431, f_1428),
    }


def add_arguments(parser):
    parser.add_argument('--mode', choices=('preview', 'live', 'daemon', 'backfill-ledger'), default='preview',
                        help='preview(本地4窗样板预览)、live(当日单次运行)、daemon(云端常驻多交易日守护)、backfill-ledger(15:05后回填准确率)')
    parser.add_argument('--date', type=lambda s: date.fromisoformat(s).isoformat())
    parser.add_argument('--db-path', type=Path)
    parser.add_argument('--sanbanzu-pool', type=Path, default=DEFAULT_SANBANZU)
    parser.add_argument('--ledger-path', type=Path)
    parser.add_argument('--reports-dir', type=Path)
    parser.add_argument('--cache-dir', type=Path)
    parser.add_argument('--ws-scope', choices=('v4', 'v4_s'), default='v4',
                        help='4小时WS主动推送股票池：v4(全V4 425只，超预算自动平滑降档至S级) 或 v4_s(S级145只)')
    parser.add_argument('--ws-sanbanzu-scope', choices=('all', 's'), default='all',
                        help='4小时WS叠加三板组档位：all(全120只) 或 s(S级57只)')
    parser.add_argument('--daily-budget-mb', type=float, default=850)
    parser.add_argument('--safety-floor-mb', type=float, default=80)
    parser.add_argument('--golden-reserve-mb', type=float, default=60,
                        help='专供 4 封全市场黄金窗邮件的保底流量额度（默认 60 MiB，WS 绝不抢占）')
    parser.add_argument('--send-email', action='store_true',
                        help='明确授权对 4 个黄金窗执行真实 SMTP 投递（盘中 WS 始终静默不发邮件）')


def run_command(args, cfg):
    day = args.date or now().date().isoformat()
    data_dir = Path(cfg['data_dir'])
    reports_dir = Path(args.reports_dir or Path(cfg['reports_dir']) / 'golden_windows')
    ledger_path = Path(args.ledger_path or data_dir / 'golden_windows_ledger.jsonl')
    cache_dir = Path(args.cache_dir or data_dir / 'golden_cache')

    if args.mode == 'backfill-ledger':
        if args.send_email:
            raise DataError('台账回填不支持邮件发送')
        return backfill_ledger(ledger_path, day, lambda: sdk_connect(cfg))
    if args.mode == 'preview' and args.send_email:
        raise DataError('本地演练预览禁止外发邮件；真实发信请使用 --mode live --send-email')
    if any(numeric(v) is None or v < 0 for v in (args.daily_budget_mb, args.safety_floor_mb, args.golden_reserve_mb)):
        raise DataError('流量配额参数必须为非负数值')

    db = MonsterDB(args.db_path or data_dir / 'monster_dual_layer_db.json')
    sbz_path = args.sanbanzu_pool
    sanbanzu_all = load_sanbanzu_pool(sbz_path, 'all') if sbz_path and Path(sbz_path).exists() else {}
    sanbanzu_s = load_sanbanzu_pool(sbz_path, 's') if sbz_path and Path(sbz_path).exists() else {}

    if args.mode == 'preview':
        dispatcher = GoldenEmailDispatcher(cfg, send_email=False, ledger_path=ledger_path,
                                           reports_dir=reports_dir, mode='preview')
        frames = _synthetic_golden_snapshots(db, sanbanzu_all, day)
        previews = []
        for spec in GOLDEN_WINDOWS:
            win_id = spec['id']
            scan_q, base_q = frames[win_id]
            ts = scan_q[0].tick_time
            report = analyze_golden_window(
                win_id, scan_q, base_q, db, sanbanzu_all,
                day=day, coverage=f'演练全市场 {len(scan_q) - len(INDEX_NAMES)} 只沪深股 + 4 指数',
                received_at=ts, tick_time=ts,
            )
            res = dispatcher.dispatch(report, live=False)
            previews.append({k: res[k] for k in ('window_id', 'window_title', 'subject', 'email_status', 'html', 'json')})
        meta = {}
        preview = build_preview_live_board(db, sanbanzu_all, day, static_meta=meta)
        path = data_dir / 'board_static' / (day + '.json.gz')
        if path.exists() and not load_static(path, day).get('is_demo'):
            path = path.parent / (day + '.demo.json.gz')
        save_static(path, day, meta, demo=True)
        board_path = write_board(reports_dir, day, preview)
        return {'mode': 'preview', 'day': day, 'live_board': str(board_path), 'board_static': str(path),
                'count': len(previews), 'previews': previews, 'ledger': str(ledger_path)}

    if args.mode == 'daemon':
        return run_daemon(args, cfg, db, sanbanzu_all, sanbanzu_s,
                          data_dir=data_dir, reports_dir=reports_dir, ledger_path=ledger_path, cache_dir=cache_dir)

    sdk = sdk_connect(cfg)
    guard = QuotaGuard(sdk.user.get_quota, args.daily_budget_mb, args.safety_floor_mb)
    golden_dispatcher = GoldenEmailDispatcher(cfg, send_email=args.send_email, ledger_path=ledger_path,
                                              reports_dir=reports_dir, mode='golden_live')
    # Silent WS dispatcher: NEVER sends emails! Strictly records intraday V4/三板组 WS telemetry & local archive.
    ws_dispatcher = SurgeAlertDispatcher(cfg, send_email=False, cooldown_seconds=180, max_emails_per_day=200,
                                         ledger_path=data_dir / 'ws_silent_ledger.jsonl',
                                         reports_dir=Path(cfg['reports_dir']) / 'ws_silent')
    ws_runner = SurgeMonitorRunner(db, ws_dispatcher, mode='ws', source='rqdatac', sanbanzu=sanbanzu_all)
    live_runner = GoldenWindowLiveRunner(
        db, sanbanzu_all, sanbanzu_s, golden_dispatcher, ws_runner,
        cache_dir=cache_dir, reports_dir=reports_dir, golden_reserve_mb=args.golden_reserve_mb,
        ws_scope=args.ws_scope, ws_sanbanzu_scope=args.ws_sanbanzu_scope,
    )
    return live_runner.run_live(sdk, day, guard)


def _retry_backfill(ledger_path, day, sdk, clock, stop):
    for attempt, delay in enumerate((0, 15, 60), 1):
        if stop.is_set() or (delay and stop.wait(delay)):
            return False
        try:
            result = backfill_ledger(ledger_path, day, lambda: sdk, clock=clock)
            if result.get('pending') == 0 and isinstance(result.get('real_outcomes'), dict):
                LOG.info('%s 盘后回填完成，第 %d 次，real_outcomes=%s', day, attempt, result['real_outcomes'])
                return True
            LOG.warning('%s 第 %d 次回填仍有缺失，pending=%s', day, attempt, result.get('pending'))
        except Exception as exc:
            LOG.warning('%s 第 %d 次回填失败（%s）', day, attempt, type(exc).__name__)
    LOG.error('%s 盘后回填未完成，已达重试上限', day)
    return False


def _load_watch_db(path):
    db = MonsterDB(path)
    if (not all(isinstance(v, dict) for v in (db.meta, db.sectors, db.industries, db.concepts))
            or None in db.by_obid or not db.rq_watchlist('all')):
        raise ValueError('股票库结构无效')
    _core_watchlist(db)  # Validate the fields used for WS tier selection.
    return db


def _load_watch_pool(path):
    pool = load_sanbanzu_pool(path, 'all')
    if not pool:
        raise ValueError('三板组池无有效股票')
    return pool, {k: v for k, v in pool.items() if v.get('tier') == 'S级'}


def _reload_watch_file(path, versions, loader, previous):
    if not path:
        return previous
    path = Path(path)
    try:
        stat = path.stat()
        version = (stat.st_mtime_ns, stat.st_size)
        if versions.get(path) == version:
            return previous
        candidate = loader(path)
        stat = path.stat()
        if version != (stat.st_mtime_ns, stat.st_size):
            raise ValueError('加载期间文件变化')
    except Exception as exc:
        LOG.warning('%s 重载失败，保留上一有效版本 (%s)', path.name, type(exc).__name__)
        return previous
    versions[path] = version
    LOG.info('%s 已重载', path.name)
    return candidate


def run_daemon(args, cfg, db, sanbanzu_all, sanbanzu_s, *,
               data_dir, reports_dir, ledger_path, cache_dir, clock=now, sdk_factory=None):
    """Long-running multi-day cloud daemon: sleeps overnight/weekends, runs live 09:05-15:01, backfills 15:06."""
    stop = Event()
    active_runner = [None]

    def _handle_stop(*_):
        stop.set()
        if active_runner[0] is not None:
            active_runner[0]._stop.set()

    def _sleep_until(target):
        while not stop.is_set():
            remaining = (target - clock()).total_seconds()
            if remaining <= 0:
                return
            stop.wait(min(30.0, remaining))

    with live_process_lock(data_dir, 'golden-daemon'):
        prev_term = prev_int = None
        if current_thread() is main_thread():
            prev_term = signal.signal(signal.SIGTERM, _handle_stop)
            prev_int = signal.signal(signal.SIGINT, _handle_stop)
        try:
            if args.send_email:
                mail = settings(cfg, require=True)
                LOG.info('云端邮件配置核验通过：SMTP=%s:%s ssl=%s，收件人数=%d（盘中仅发 4 封黄金窗邮件）',
                         mail['host'], mail['port'], mail['ssl'], len(mail['recipients']))
            sdk = (sdk_factory or (lambda: sdk_connect(cfg)))()
            q = safe_call(sdk.user.get_quota)
            limit_mb = int(q.get('bytes_limit', 0)) / MIB
            used_mb = int(q.get('bytes_used', 0)) / MIB
            LOG.info('云端米筐授权核验通过：已用 %.1f MiB / 日上限 %.1f MiB，剩余有效期 %s 天',
                     used_mb, limit_mb, q.get('remaining_days', '—'))

            versions = {}
            checked_day = None
            db_path = getattr(args, 'db_path', None) or Path(data_dir) / 'monster_dual_layer_db.json'
            pool_path = getattr(args, 'sanbanzu_pool', DEFAULT_SANBANZU)
            backfilled_days = set()
            exhausted_days = set()
            logged_wait_key = None
            while not stop.is_set():
                current = clock()
                day = current.date().isoformat()
                try:
                    is_open = bool(safe_call(sdk.get_trading_dates, day, day))
                except DataError as exc:
                    LOG.warning('查询交易日历失败，60 秒后重试：%s', exc)
                    stop.wait(60)
                    continue

                next_morning = at((current.date() + timedelta(days=1)).isoformat(), '08:50:00')
                if not is_open or (day in (backfilled_days | exhausted_days) and current >= at(day, '15:06:00')) or current >= at(day, '15:30:00'):
                    key = (day, 'sleep')
                    if logged_wait_key != key:
                        LOG.info('今日 %s %s，静默休眠至明日 08:50', day, '非交易日' if not is_open else '回填未完成' if day in exhausted_days else '已收盘')
                        logged_wait_key = key
                    _sleep_until(next_morning)
                    continue

                pre_open = at(day, '09:05:00')
                if current < pre_open:
                    key = (day, 'preopen')
                    if logged_wait_key != key:
                        LOG.info('云端守护已就绪：%s 为交易日，静默等待至 09:05 启动双通道监控（4封黄金窗邮件 + 4小时V4/三板组WS主动推送）', day)
                        logged_wait_key = key
                    _sleep_until(pre_open)
                    if stop.is_set():
                        break

                if clock() < at(day, '15:00:50'):
                    if checked_day != day:
                        db = _reload_watch_file(db_path, versions, _load_watch_db, db)
                        sanbanzu_all, sanbanzu_s = _reload_watch_file(
                            pool_path, versions, _load_watch_pool, (sanbanzu_all, sanbanzu_s))
                        checked_day = day
                    guard = QuotaGuard(sdk.user.get_quota, args.daily_budget_mb, args.safety_floor_mb)
                    golden_dispatcher = GoldenEmailDispatcher(cfg, send_email=args.send_email, ledger_path=ledger_path,
                                                              reports_dir=reports_dir, mode='golden_live', clock=clock)
                    ws_dispatcher = SurgeAlertDispatcher(cfg, send_email=False, cooldown_seconds=180, max_emails_per_day=200,
                                                         ledger_path=data_dir / 'ws_silent_ledger.jsonl',
                                                         reports_dir=Path(cfg['reports_dir']) / 'ws_silent')
                    ws_runner = SurgeMonitorRunner(db, ws_dispatcher, mode='ws', source='rqdatac', sanbanzu=sanbanzu_all, clock=clock)
                    live_runner = GoldenWindowLiveRunner(
                        db, sanbanzu_all, sanbanzu_s, golden_dispatcher, ws_runner,
                        cache_dir=cache_dir, reports_dir=reports_dir, golden_reserve_mb=args.golden_reserve_mb,
                        clock=clock, ws_scope=args.ws_scope, ws_sanbanzu_scope=args.ws_sanbanzu_scope,
                    )
                    active_runner[0] = live_runner
                    try:
                        summary = live_runner._run_live(sdk, day, guard)
                        LOG.info('当日 %s 双通道监控收市完成：黄金窗=%d，WS帧=%d，估算流量=%.1f MiB',
                                 day, len(summary['golden_windows']), summary['ws_frames'], summary['estimated_bytes_mb'])
                    except (DataError, OSError) as exc:
                        LOG.warning('当日 %s 监控出现异常，30 秒后自动恢复：%s', day, exc)
                        stop.wait(30)
                        continue
                    finally:
                        active_runner[0] = None

                if not stop.is_set() and day not in backfilled_days:
                    _sleep_until(at(day, '15:06:00'))
                    if not stop.is_set():
                        if _retry_backfill(ledger_path, day, sdk, clock, stop):
                            backfilled_days.add(day)
                        elif not stop.is_set():
                            exhausted_days.add(day)
            return {'mode': 'daemon', 'status': 'stopped'}
        finally:
            if current_thread() is main_thread():
                if prev_term is not None:
                    signal.signal(signal.SIGTERM, prev_term)
                if prev_int is not None:
                    signal.signal(signal.SIGINT, prev_int)
