"""Read-only, loopback-only UI for the existing monitor. No Store migrations or jobs."""
import argparse
import gzip
import zlib
import hmac
import ipaddress
import secrets
import ssl
from http.cookies import CookieError, SimpleCookie
from collections import Counter, defaultdict, deque
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import mimetypes
import os
from pathlib import Path
import re
from random import Random
import select
import sqlite3
import threading
from statistics import mean
import subprocess
import sys
import time
from urllib.parse import parse_qs, unquote, urlsplit

from .anomaly_radar import COMPACT, attach_radar, evaluate_anomaly_radar, load_anchors, load_anomaly_watchlists
from .common import DataError
from .board_static import load_static
from .live_board import BOARD_INDICES, LATENCY, QUOTA, WINDOWS, covered_market, history_adjustment
from .surge_factors import INDEX_NAMES, numeric
from .calendar import exchange_calendar
from .monster_db import MonsterDB
from .ref_quotes import fetch_public_reference_quotes, radar_revision, supplement_radar, to_tencent_symbol

from .ref_quotes import fetch_public_minute_chart as _fetch_minute, fetch_public_kline_chart as _fetch_kline, normalize_bar

_fetch_reference = fetch_public_reference_quotes

TZ = timezone(timedelta(hours=8))
STATIC = Path(__file__).with_name("web_static")
PROJECT = Path(__file__).resolve().parent.parent
REPORT_ID = re.compile(r"^[a-f0-9]{16}$")
CREDENTIAL_KEYS = ("RQDATAC_USERNAME", "RQDATAC_PASSWORD", "RQDATAC_URI", "RQDATAC_LICENSE",
                   "SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "MAIL_FROM", "MAIL_TO")
DELIVERY_FIELDS = ('day', 'engine', 'report_id', 'status', 'updated_at')
FORWARD_MODE = 'live_forward_records_only'
FORWARD_FIELDS = ('mode', 'generated_at', 'frozen_reports', 'evaluated_reports', 'pending_reports',
                  'failed_reports', 'no_candidate_days', 'note')
FORWARD_NOTE = '仅统计真实冻结报告的最新一次后续评估，合成/手动/轮询报告排除；样本少或资料不完整时不能用于校准概率，且不是可成交收益。'
GROUP_FIELDS = ('engine', 'band', 'environment', 'samples', 'limit_hit_rate', 'follow_success_rate')
EVAL_SUMMARY_FIELDS = (*GROUP_FIELDS, 'mean_highest_after_signal_pct', 'mean_drawdown_upper_pct')
EVAL_ROW_FIELDS = ('engine', 'code', 'band', 'primary_rule', 'alert_status', 'score', 'score_band', 'environment',
                   'hit_limit', 'highest_gain_from_preclose_pct', 'highest_gain_after_signal_pct',
                   'max_drawdown_lower_pct', 'max_drawdown_upper_pct', 'minutes_to_limit_lower',
                   'minutes_to_limit_upper', 'follow_success')
LATEST_EVALUATIONS = """WITH latest AS (SELECT report_id, max(rowid) AS row_id FROM evaluations GROUP BY report_id)"""
HISTORY_COVERAGE_FIELDS = ('day', 'checked_at', 'target_stocks', 'complete_history', 'all_market_history_complete',
                           'missing_previous_minutes', 'missing_daily_history', 'note')
UNIVERSE_AUDIT_FIELDS = ('target_day', 'checked_at', 'total', 'official_listing_count', 'vendor_listing_pending_exchange',
                         'kpl_matched', 'kpl_match_rate', 'timestamped_quotes')
SAFE_SETTINGS = ("provider", "poll_seconds", "score_seconds", "min_market_coverage", "max_quote_age_seconds")
ALERT_FIELDS = ('rule','primary_rule','alert_status','triggered','start','end','binding_start','window_length',
                'theoretical_trigger_price','trigger_gain_pct','today_space_pct','deviation_pct','benchmark_window_pct','trigger_price','safe_price','near_boundary',
                'distance_to_trigger_pct','s1_count','turnover_sum_pct','turnover_ratio','max_safe_gain_pct',
                'limit_up_triggers','limit_down_triggers','a1_start','today_turnover_pct')
SCENARIO_FIELDS = ('index_change_pct', 'trigger_price', 'safe_price', 'limit_up_triggers', 'limit_down_triggers')
NOTICE_FIELDS = ('day', 'code', 'rule', 'name', 'start', 'end', 'pct', 'source', 'excerpt')
CATCH_ALL_FIELDS = ('day', 'code', 'rule', 'name', 'source', 'excerpt')
RESET_FIELDS = ('ord_reset_day', 'sev_reset_day', 's1_reset_day', 's3_reset_day')
JOB_NAMES = ('prepared', 'premarket_brief', 'official_reconcile', 'opening_stream', 'checkpoint_0933',
             'frozen_0935', 'mail_attempted', 'evaluated', 'opening_acceptance')
JOB_FIELDS = ('status', 'at', 'started_at', 'preview_completed_at', 'checked_at', 'report_id', 'stocks', 'rows', 'snapshot_count', 'provider')
ACCEPTANCE_CHECKS = ('real_window_records', 'discovery_complete', 'opening_start_observed', 'opening_end_observed',
                     'snapshot_cadence_within_limit', 'no_discovery_gap_above_2_seconds', 'timestamped_quote_coverage',
                     'same_window_coverage', 'minute_0933_coverage', 'daily_history_coverage', 'complete_concept_catalogue',
                     'frozen_input_before_cutoff', 'valid_frozen_report', 'preview_by_093510', 'preview_by_0936',
                     'statutory_benchmarks')
ACQUISITION = ("discovery_matched", "discovery_expected", "fresh_timestamped_quotes",
               "timestamped_quote_records", "minute_target_stocks", "complete_same_window_stocks",
               "complete_minute_0933_stocks", "complete_daily_history_stocks",
               "stocks_with_today_minutes", "topic_partial", "topic_membership_scope")


def read_json(path, default=None):
    try:
        if path.stat().st_size > 20_000_000:
            return default
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def redact(text):
    text = re.sub(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", "[邮箱已隐藏]", str(text))
    text = re.sub(r"(?i)((?:password|token|secret|authorization|api[_-]?key|rqdatac_\w+)\s*[=:]\s*)[^\s,;]+", r"\1[已隐藏]", text)
    text = re.sub(r"https?://[^\s\"<>]+", "[数据源地址]", text)
    return text


def finite(value):
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {k: finite(v) for k, v in value.items()}
    if isinstance(value, list):
        return [finite(v) for v in value]
    return value


def pick(obj, fields):
    """Whitelist scalar fields, not arbitrary objects nested under a safe key."""
    obj = dict(obj) if isinstance(obj, sqlite3.Row) else obj if isinstance(obj, dict) else {}
    result = {}
    for k in fields:
        value = obj.get(k)
        result[k] = value if type(value) in (str, int, float, bool) else None
    return result


def safe_file(root, filename):
    try:
        path = (root / filename).resolve()
        # Reject symlink escapes and aliases to a different file type (e.g. .env).
        return path if root in path.parents and path.suffix == Path(filename).suffix and path.is_file() else None
    except (OSError, RuntimeError, ValueError):
        return None


def list_items(value):
    return value if isinstance(value, list) else []


def pick_rows(value, fields, limit=None):
    return [pick(row, fields) for row in list_items(value)[:limit] if isinstance(row, dict)]


def safe_archive_text(value):
    if not isinstance(value, str):
        return value
    # These persisted fields may include filesystem errors. Do not surface paths.
    path = (r"(?:(?<![\w/])(?:[A-Za-z]:[\\/]|/)|"
            r"(?<=[一-鿿])/(?=(?:Users|opt|home|etc|tmp|var|root|usr|app|private|mnt|srv)/))"
            r"[^\s<>\"'，；：]+")
    return re.sub(path, "[本地路径已隐藏]", redact(value))


def synthetic_report(mode, provider, phase):
    return mode in ('demo', 'synthetic') or provider in ('demo', 'replay:demo') or phase == 'synthetic_demo'


def strings(values):
    return [v for v in values if isinstance(v, str)] if isinstance(values, list) else []


def pairs(values):
    return [pair[:2] for pair in values or [] if isinstance(pair, list) and len(pair) == 2
            and isinstance(pair[0], str) and (pair[1] is None or isinstance(pair[1], str))]


def scenarios(rows):
    return [pick(row, SCENARIO_FIELDS) for row in rows or [] if isinstance(row, dict)]


def selected_day(day):
    if day is None:
        return datetime.now(TZ).date().isoformat()
    if date.fromisoformat(day).isoformat() != day:
        raise ValueError('noncanonical date')
    return day


def default_runtime():
    installed = Path.home() / "Library/Application Support/AshareOpeningMonitor"
    return installed if (installed / "config.live.json").is_file() else PROJECT


GOLDEN_IDS = ('0925', '0932', '1301', '1431')
GOLDEN_ROUTE = re.compile(r'/preview/golden/([0-9]{4}-[0-9]{2}-[0-9]{2})/(0925|0932|1301|1431)')
TICK_FIELDS = 'code bare_code name price pre_close open_price change_pts gain_pct amount volume high low b1 a1 tick_time received_at lag_ms'.split()
STOCK_FIELDS = TICK_FIELDS + 'is_margin weibi_pct now_vol_lots now_vol_dir total_vol_lots amplitude_pct open_gain_pct turnover_pct vol_ratio float_shares total_shares float_mv total_mv gain_5d_pct board_tag speed_3s_pct speed_1m_pct speed_5m_pct seal_amount limit_up limit_down is_limit_up is_limit_down identity sector role is_sanbanzu sanbanzu_tier is_v4'.split()
STOCK_FIELDS += ['anomaly_'+k for k in COMPACT]


def _live_number(value):
    # Reject booleans, numeric strings and integers that overflow a JS Number.
    if type(value) in (int, float) and -sys.float_info.max <= value <= sys.float_info.max:
        return value
    return None


def public_values(obj):
    if isinstance(obj, dict):
        return {k: _live_number(v) if k in LIVE_NUMBERS else public_values(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [public_values(v) for v in obj]
    if isinstance(obj, str):
        obj = re.sub(r'(?i)bearer\s+\S+', '[已隐藏]', obj)
        return safe_archive_text(obj)
    return finite(obj)


RADAR_COUNTS = 'today_severe_count tomorrow_severe_count multi_anomaly_count hot_count key_monitoring_count recent_severe_count alert_stock_count'.split()
MONITOR_FIELDS = 'code name bare_code std_code start_date end_date reason status day_index window_day_label remaining_days'.split()
RISK_FIELDS = """
    code std_code bare_code name sector reason price pre_close upper_limit lower_limit current_gain_pct gain_pct
    end_day tick_time estimated stock_estimated benchmark_estimated benchmark_stale s1_count s1_day
    s1_days_to_expire days_to_expire is_resumption_10d resumption_day badge level badge_tone streak_label
    today_a1_space_pct a1_trigger_price a1_safe_price a1_triggered window_day_label days_to_roll_off
    rule rule_label window_days window_limit start_day today_triggered downward_hit trigger_price safe_price
    deviation_pct trigger_gain_pct safe_gain_pct distance_to_trigger_pct today_space_pct limit_up_triggers
    valid_days_in_window a1_start_day a1_window_days tomorrow_rule tomorrow_rule_label tomorrow_window_days
    tomorrow_window_limit tomorrow_safe_gain_pct tomorrow_deviation_pct
    tomorrow_start_day tomorrow_trigger_price tomorrow_safe_price tomorrow_trigger_gain_pct tomorrow_limit_up_triggers
    tomorrow_space_pct tomorrow_day tomorrow_scenario tomorrow_upper_limit tomorrow_pre_close
    change_pts open_price high low amount lag_ms benchmark_code s1_confirmed_count s1_confirmed_day quote_source yesterday_streak_label theoretical_trigger_price tomorrow_theoretical_trigger_price
    price_start_day price_window_days price_window_limit price_days_to_roll_off
    tomorrow_price_start_day tomorrow_price_window_days tomorrow_price_window_limit tomorrow_price_days_to_roll_off
    s1_projected_count s1_start_day s1_window_days s1_window_limit resumption_start_day
    tomorrow_s1_count tomorrow_s1_day tomorrow_s1_start_day tomorrow_s1_window_days tomorrow_s1_window_limit
    tomorrow_resumption_start_day tomorrow_resumption_day
""".split()
LIVE_NUMBERS = set(QUOTA) | set(LATENCY) | set(LATENCY.values()) | set(RADAR_COUNTS) | set("""
    s1_confirmed_count s1_confirmed_day coverage_count estimated_count input_version theoretical_trigger_price tomorrow_theoretical_trigger_price
    price_window_days price_window_limit price_days_to_roll_off tomorrow_price_window_days
    tomorrow_price_window_limit tomorrow_price_days_to_roll_off s1_projected_count s1_window_days s1_window_limit
    tomorrow_s1_count tomorrow_s1_day tomorrow_s1_window_days tomorrow_s1_window_limit tomorrow_resumption_day
    schema_version subscribed_count frames tracked_stocks up down flat limit_up limit_down total strong_up
    big_drop trigger_count price pre_close open_price change_pts gain_pct amount volume high low b1 a1 lag_ms
    bid_volume ask_volume avg_price bar_vol weibi_pct now_vol_lots total_vol_lots amplitude_pct open_gain_pct turnover_pct vol_ratio
    float_shares total_shares float_mv total_mv gain_5d_pct speed_3s_pct speed_1m_pct speed_5m_pct seal_amount
    anomaly_trigger_price anomaly_safe_price anomaly_today_space_pct anomaly_tomorrow_space_pct
    move_pct window_money total_amount universe synced_days states day_index remaining_days pct
    upper_limit lower_limit current_gain_pct s1_count s1_day s1_days_to_expire days_to_expire resumption_day
    today_a1_space_pct a1_trigger_price a1_safe_price days_to_roll_off window_days window_limit trigger_price
    safe_price deviation_pct trigger_gain_pct safe_gain_pct distance_to_trigger_pct today_space_pct
    tomorrow_window_limit tomorrow_safe_gain_pct tomorrow_deviation_pct
    valid_days_in_window a1_window_days tomorrow_window_days tomorrow_trigger_price tomorrow_safe_price
    tomorrow_trigger_gain_pct tomorrow_space_pct tomorrow_upper_limit tomorrow_pre_close index_change_pct
    ws_frames ws_silent_signals requested_count accepted_count
""".split())


def _scalars(row, fields):
    return {k: v for k, v in pick(row, fields).items() if v is not None}


def _risk_row(row):
    if not isinstance(row, dict):
        return None
    result = _scalars(row, RISK_FIELDS)
    for key in ('downward_rules', 'tomorrow_assumed_reset'):
        result[key] = strings(row.get(key))
    for key in ('scenarios', 'tomorrow_scenarios'):
        result[key] = pick_rows(row.get(key), (*SCENARIO_FIELDS, 'theoretical_trigger_price'))
    if isinstance(row.get('monitoring'), dict):
        result['monitoring'] = _scalars(row['monitoring'], MONITOR_FIELDS)
    return result


def _radar_fields(obj):
    def risks(rows):
        return [_risk_row(r) for r in list_items(rows) if isinstance(r, dict)]

    def keyed(key, project):
        rows = obj.get(key)
        if not isinstance(rows, dict):
            return {}
        return {code: project(row) for code, row in rows.items()
                if isinstance(code, str) and re.fullmatch(r'[0-9]{6}\.(?:XSHG|XSHE|SH|SZ)', code)
                and isinstance(row, dict)}

    result = _scalars(obj, 'schema_version day is_demo updated_at rules_version universe coverage_count estimated_count input_version watch_updated_at premarket_estimate'.split())
    result['summary'] = _scalars(obj.get('summary'), RADAR_COUNTS)
    result['notice_status'] = _scalars(obj.get('notice_status'), ('synced_days', 'latest_date', 'states'))
    status = obj.get('notice_status')
    if isinstance(status, dict):
        for key in ('failed_days', 'missing_days', 'anchor_pending_days'):
            result['notice_status'][key] = [d for d in strings(status.get(key)) if re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', d)]
    marks = 'code name pre_close price tick_time gain_pct estimated stale status quote_source'.split()
    result['benchmarks'] = keyed('benchmarks', lambda r: _scalars(r, marks))
    result['unavailable'] = keyed('unavailable', lambda r: _scalars(r, ('status', 'tick_time')))
    result['by_code'] = keyed('by_code', _risk_row)
    result['estimated_watch'] = risks(list_items(obj.get('estimated_watch'))[:80])
    for key in ('today_severe', 'tomorrow_severe', 'hot_deviations'):
        result[key] = risks(obj.get(key))
    multi = obj.get('multi_anomaly')
    multi = multi if isinstance(multi, dict) else {}
    result['multi_anomaly'] = {k: risks(multi.get(k)) for k in ('resumption_10d', 's1_multi', 'near_s2')}
    result['key_monitoring'] = pick_rows(obj.get('key_monitoring'), MONITOR_FIELDS)
    result['recent_severe'] = pick_rows(obj.get('recent_severe'), 'code std_code bare_code name day rule start end pct'.split())
    return result


def public_board(raw):
    board = pick(raw, 'schema_version day mode is_demo radar_pending is_cached_baseline cache_label updated_at latest_tick_time tier subscribed_count frames'.split())
    board['is_demo'] = bool(board['is_demo'] or board['mode'] == 'preview')
    board['quota'] = pick(raw.get('quota'), QUOTA)
    board['counts'] = pick(raw.get('counts'), 'tracked_stocks up down flat limit_up limit_down'.split())
    latency = raw.get('latency')
    latency = latency if isinstance(latency, dict) else {}
    board['latency'] = pick(latency, LATENCY)
    board['latency']['series'] = pick_rows(latency.get('series'), ('t', 'code', 'lag_ms'), 120)
    board['indices'] = []
    for card in list_items(raw.get('indices'))[:5]:
        if isinstance(card, dict):
            points = pick_rows(card.get('sparkline'), ('t', 'tick_time', 'price', 'gain_pct', 'lag_ms', 'avg_price'), 60)
            board['indices'].append(dict(pick(card, TICK_FIELDS), sparkline=points,
                                         minutes=pick_rows(card.get('minutes'), ('t','price','avg_price','bar_vol'), 242)))
    board['index_tape'] = pick_rows(raw.get('index_tape'), TICK_FIELDS, 80)
    board['stocks'] = pick_rows(raw.get('stocks'), STOCK_FIELDS)
    if isinstance(raw.get('anomaly_radar'), dict):
        board['anomaly_radar'] = _radar_fields(raw['anomaly_radar'])
    ranks = raw.get('rankings')
    board['rankings'] = {k: pick_rows(ranks.get(k), STOCK_FIELDS, 25)
                         for k in (*WINDOWS, 'gain', 'drop')} if isinstance(ranks, dict) else {}
    return public_values(board)


def public_window(raw):
    report = pick(raw, 'window_id window_title headline subtitle move_label money_label tick_time received_at coverage'.split())
    report['is_demo'] = bool(raw.get('is_demo') or raw.get('mode') == 'preview' or '演练' in str(report['coverage']) or '演练' in str(raw.get('subject')))
    report['breadth'] = pick(raw.get('breadth'), 'total up down flat limit_up strong_up limit_down big_drop mood'.split())
    indices = raw.get('indices')
    report['indices'] = {c: pick(indices[c], TICK_FIELDS) for c in INDEX_NAMES
                         if isinstance(indices, dict) and c in indices}
    for key, alias, limit in [('active_leaders', 'active_leaders', 15), ('limit_up_benchmarks', 'limit_up_leaders', 10),
                              ('risk_drops', 'risk_warnings', 10), ('sector_cards', 'resonance_cards', 6),
                              ('sanbanzu', 'sanbanzu_alerts', 10)]:
        fields = ('sector is_curated source_label trigger_count watch_note'.split() if key == 'sector_cards'
                  else STOCK_FIELDS + 'move_pct window_money total_amount status note kind fb_tag seats advice is_benchmark'.split())
        report[key] = pick_rows(raw.get(key, raw.get(alias)), fields, limit)
    return public_values(report)


CACHE_LABELS = {
    '1431_base': '今日 14:28 尾盘基准实盘缓存',
    '1301_base': '今日 11:30 上午收盘实盘缓存（13:00 开盘自动切 3 秒逐笔）',
    '0925': '今日 09:25 竞价实盘缓存',
}


def snapshot_board(day, label, captured, rows, meta):
    indices, stocks = {}, []
    for item in rows:
        if not isinstance(item, dict) or not to_tencent_symbol(item.get('code')):
            continue
        code = item['code']
        row = pick(item, TICK_FIELDS + ['sector'])
        price, pre = row['price'], row['pre_close']
        if not isinstance(price, (int, float)) or not math.isfinite(price) or price <= 0:
            continue
        if item.get('is_virtual_auction') or (row['tick_time'] and not str(row['tick_time']).startswith(day)):
            continue
        row['bare_code'] = code[:6]
        row['received_at'] = row['received_at'] or captured
        if isinstance(pre, (int, float)) and pre > 0:
            row.update(change_pts=price-pre, gain_pct=(price-pre)/pre*100)
        if row['tick_time'] and row['received_at']:
            try:
                lag = (datetime.fromisoformat(row['received_at']) - datetime.fromisoformat(row['tick_time'])).total_seconds()*1000
                row['lag_ms'] = round(lag, 1) if lag >= 0 else None
            except (TypeError, ValueError):
                row['lag_ms'] = None
        if code in BOARD_INDICES:
            indices[code] = row
        else:
            info = meta.get(code) or {}
            row['name'] = info.get('name') or row['name'] or code[:6]
            row['sector'] = info.get('v4_sector') or info.get('sws_l2') or row['sector']
            if row['amount'] is None:
                row['amount'] = item.get('total_amount')
            stocks.append(row)
    if not indices and not stocks:
        return None

    def rank(row):
        return tuple(v if isinstance(v, (float, int)) and math.isfinite(v) else -math.inf
                     for v in (row['amount'], row['gain_pct']))

    return dict(day=day, mode='cache_snapshot', is_demo=False, is_cached_baseline=True,
                cache_label=label, updated_at=captured, latest_tick_time=max(
                    (r['tick_time'] for r in indices.values() if r['tick_time']), default=None),
                indices=[dict(indices.get(c, {}), code=c, name=name, bare_code=c[:6])
                         for c, name in BOARD_INDICES.items() if c in INDEX_NAMES or c in indices],
                stocks=sorted(stocks, key=rank, reverse=True)[:120])


def demo_minutes(tick, pre, price, row):
    if not pre or not price or not tick:
        return []
    times = [f'{m//60:02}:{m%60:02}' for m in (*range(570, 691), *range(780, 901))]
    times = [t for t in times if t <= tick]
    points = []
    weight = cost = 0
    rng = Random(row.get('code'))
    volume = numeric(row.get('volume'))
    weights = [(1+4*math.exp(-i/18)+math.exp(-abs(i-121)/10))*rng.uniform(.4, 2)
               for i in range(len(times))]
    start = numeric(row.get('open_price')) or pre
    scale = .00038 if row.get('code') in BOARD_INDICES else .002
    walk = [0]
    for _ in times:
        walk.append(walk[-1]+rng.gauss(0, scale))
    total = sum(weights)
    for i, t in enumerate(times):
        fraction = i/(len(times)-1) if len(times)>1 else 1
        value = start + (price-start)*fraction + pre*(walk[i]-walk[len(times)-1]*fraction)
        value = round(min(row.get('high') or math.inf, max(row.get('low') or 0, value)), 2)
        weight += weights[i]
        cost += value*weights[i]
        points.append(dict(t=t, price=value, avg_price=cost/weight,
                           bar_vol=volume*weights[i]/total/100 if volume is not None else None))
    return points


class Dashboard:
    def _golden_files(self, day, pattern):
        base = self._golden_root
        folder = base / day
        if base.is_symlink() or folder.is_symlink() or not folder.is_dir() or folder.resolve() != folder:
            return []
        files = []
        for path in folder.glob(pattern):
            if path.is_symlink():
                continue
            file = safe_file(folder, path.name)
            if file:
                files.append(file)
        return sorted(files, key=lambda p: p.stat().st_mtime_ns, reverse=True)

    def golden_window_preview(self, day, window_id):
        if not day or window_id not in GOLDEN_IDS:
            return None
        try:
            selected_day(day)
        except (ValueError, TypeError):
            return None
        return next(iter(self._golden_files(day, window_id + '-*.html')), None)

    def _baseline(self, day):
        root = self.data_dir / 'golden_cache'
        for key, label in CACHE_LABELS.items():
            name = f'{day}-{key}.json.gz'
            path = safe_file(root, name)
            if not path or path != root / name:
                continue
            try:
                db = safe_file(self.data_dir, 'monster_dual_layer_db.json')
                # Avoid decoding the full market and stock database every second.
                version = (path, path.stat().st_mtime_ns, db, db.stat().st_mtime_ns if db else None)
                cached = self._cached_snapshot
                if cached and cached[0] == version:
                    return cached[1]
                with gzip.open(path, 'rb') as stream:
                    obj = json.loads(stream.read(16 * 1024 * 1024))
                if (obj['day'] != day or obj['key'] != key or obj.get('is_demo') or obj.get('mode') == 'preview'
                        or datetime.fromisoformat(obj['captured_at']).date().isoformat() != day):
                    continue
                meta = {}
                if db and db.name == 'monster_dual_layer_db.json':
                    try:
                        meta = MonsterDB(db).by_obid
                    except Exception:
                        pass
                board = snapshot_board(day, label, obj['captured_at'], list_items(obj['quotes']), meta)
                if board:
                    self._cached_snapshot = version, board
                    return board
            except (OSError, zlib.error, EOFError, ValueError, KeyError, TypeError, OverflowError):
                continue

        for wid in reversed(GOLDEN_IDS):
            for path in self._golden_files(day, wid + '-*.json'):
                obj = read_json(path)
                if not isinstance(obj, dict) or obj.get('day', day) != day or obj.get('mode') == 'preview':
                    continue
                report = public_window(obj)
                if report['is_demo']:
                    continue
                rows = [dict(r, code=c) for c, r in report['indices'].items()]
                board = snapshot_board(day, '今日最新黄金窗实盘快照', report['received_at'],
                                       rows + report['active_leaders'], {})
                if board:
                    return board

    def _closing_notices(self, day, status):
        # Only open the sealed export. Never open a live WAL for an overlay.
        snapshot = self.data_dir / 'monitor.readonly.sqlite3'
        if snapshot.is_symlink() or not snapshot.is_file():
            return None
        try:
            with self.connection(sealed_only=True) as db:
                if not db or not db.execute('SELECT 1 FROM official_notice_days WHERE day=?', (day,)).fetchone():
                    return None
                rows = [json.loads(r[0]) for r in db.execute(
                    'SELECT payload FROM official_notices WHERE day=?', (day,))]
                status.update(latest_date=day, synced_days=db.execute(
                    'SELECT count(*) FROM official_notice_days WHERE day<=?', (day,)).fetchone()[0])
                return rows
        except (sqlite3.Error, ValueError, OSError):
            return None

    def _refresh_watch(self, board, day):
        radar = board.get('anomaly_radar')
        if (not isinstance(radar, dict) or radar.get('is_demo') or board.get('is_demo')
                or board.get('mode') == 'preview' or radar.get('day', day) != day):
            return
        watch = self.data_dir / 'anomaly_watch_lists.json'
        try:
            changed = watch.stat().st_mtime_ns if not watch.is_symlink() and watch.is_file() else None
            reload_watch = changed != radar.get('watch_mtime_ns')
            path = self.data_dir/'anomaly_anchors'/(day+'.json.gz')
            if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
                return
            quotes = {r['code']: r for r in board.get('stocks', [])}
            for code, item in radar.get('unavailable', {}).items():
                quotes.setdefault(code, dict(tick_time=item.get('tick_time')))
            marks = {c: q for c, q in radar['benchmarks'].items() if not q.get('estimated') or q.get('stale')}
            updated = radar.get('updated_at') or board.get('updated_at')
            today = selected_day(None)
            if (updated and (day == today or (0 < (date.fromisoformat(today)-date.fromisoformat(day)).days <= 14
                                               and day == self._board_days(None)[0]))):
                new_quotes, new_marks, updated = supplement_radar(day, updated, quotes, marks, radar)
                added = new_quotes != quotes or new_marks != marks
                quotes, marks = new_quotes, new_marks
            else:
                added = False
            status = dict(radar.get('notice_status') or {})
            closing = self._closing_notices(day, status) if updated and updated[11:16] >= '15:00' else None
            if not reload_watch and not added and closing is None:
                return
            # Keep valid pool-external prices from the producer when only
            # some public records refreshed. WS always wins.
            for code, row in radar.get('public_quotes', {}).items():
                quotes.setdefault(code, row)
            stat = path.stat()
            key = (path, stat.st_ino, stat.st_mtime_ns, stat.st_size)
            previous, cached = self._anchor_cache
            if previous != key:
                cached = load_anchors(path, day)
                self._anchor_cache = key, cached
            if cached:
                market, rank, _ = cached
                notices = [r for r in radar.get('recent_severe', []) if r.get('rule') != '停牌']
                notices.extend(n for n in radar.get('notice_inputs', []) if n.get('rule') == 'A1+' or
                               (n.get('day') == day and not n.get('rule', '').startswith('S')))
                if closing is not None:
                    notices = [r for r in notices if r.get('day') != day] + closing
                active = market if reload_watch else covered_market(market, quotes, radar)
                fresh = evaluate_anomaly_radar(active, rank, quotes, marks, notices,
                                               load_anomaly_watchlists(self.data_dir),
                                               notice_status=status, updated_at=updated,
                                               premarket=not quotes and bool(updated and updated[11:16] < '09:25'))
                fresh['estimated_count'] += len(market.stocks)-len(active.stocks)
                fresh.update(universe=len(market.stocks), watch_mtime_ns=changed,
                             public_quotes={c: q for c, q in quotes.items() if q.get('quote_source') == '公开行情'
                                            and c not in fresh['unavailable']})
                attach_radar(board, fresh)
        except (DataError, ValueError, OSError, KeyError, TypeError, AttributeError, OverflowError):
            return

    def stock_chart(self, code, day, ref):
        if not to_tencent_symbol(code):
            raise ValueError('code')
        day = selected_day(day)
        files = self._golden_files(day, 'live_board.json')
        raw = read_json(files[0]) if files else {}
        if not isinstance(raw, dict) or raw.get('day', day) != day:
            raw = {}
        fallback = {} if raw else self.live_board(day)
        board = raw or fallback['live_board'] or {}
        if raw:
            self._refresh_watch(board, day)
        radar = board.get('anomaly_radar') or {}
        overlays = radar.get('by_code') or {}
        extra = {}
        for group in ('key_monitoring', 'recent_severe', 'hot_deviations', 'tomorrow_severe', 'today_severe'):
            extra.update({r['code']: r for r in list_items(radar.get(group)) if isinstance(r, dict) and r.get('code')})
        for group in (radar.get('multi_anomaly') or {}).values():
            for r in list_items(group):
                extra.setdefault(r['code'], r)
        demo = bool(board.get('is_demo') or board.get('mode') == 'preview')
        root = self.data_dir / 'board_static'
        cache = {}
        for suffix in (['.demo.json.gz', '.json.gz'] if demo else ['.json.gz']):
            path = safe_file(root, day+suffix)
            if not path or path != root / (day+suffix):
                continue
            try:
                stat = path.stat()
                key = (path, stat.st_ino, stat.st_mtime_ns, stat.st_size)
                previous, cache = self._board_cache
                if previous != key:
                    cache = load_static(path, day)
                    self._board_cache = (key, cache)
            except (ValueError, EOFError, OSError, zlib.error):
                cache = {}
                continue
            break
        if not board:
            demo = bool(cache.get('is_demo') or any(w['is_demo'] for w in fallback['golden_windows']))
        meta = cache.get('stocks', {}) if bool(cache.get('is_demo')) == demo else {}
        if not demo and code in overlays and isinstance(meta, dict) and code not in meta:
            supplement = safe_file(root, day+'.radar.json.gz')
            if supplement and supplement == root/(day+'.radar.json.gz'):
                try:
                    extra_meta = load_static(supplement, day)
                    if not extra_meta.get('is_demo'):
                        meta = extra_meta.get('stocks', {}) | meta
                except (ValueError, EOFError, OSError, zlib.error):
                    pass
        today_day = selected_day(None)
        latest_day = self._board_days(None)[0]
        recent_latest = (day == latest_day and 0 <= (date.fromisoformat(today_day) - date.fromisoformat(day)).days <= 14)
        online = ref and not demo and (day == today_day or recent_latest)
        rows = {r.get('code'): r for key in ('indices', 'stocks')
                for r in list_items(board.get(key)) if isinstance(r, dict)}

        history_by_code = board.get('surge_history')
        if not isinstance(history_by_code, dict):
            history_by_code = {}

        def series(symbol):
            info = extra.get(symbol, {})
            overlay = overlays.get(symbol) or (info if info.get('trigger_price') else None)
            public_row = (radar.get('public_quotes') or {}).get(symbol, {}) if overlay else {}
            row = info | (overlay or {}) | public_row | rows.get(symbol, {})
            if not row.get('name') or row.get('name') == symbol[:6]:
                row['name'] = (overlay or {}).get('name') or info.get('name') or row.get('name')
            if row.get('tick_time') and not str(row['tick_time']).startswith(day):
                row = {}
            entry = meta.get(symbol) if isinstance(meta, dict) else None
            history = entry.get('daily_bars') if isinstance(entry, dict) else []
            bars = [b for item in list_items(history) if (b := normalize_bar(item)) and b['date'] <= day]
            source = '演练合成日K' if demo else '米筐日线'
            public = False
            if not bars and online:
                fallback = _fetch_kline(symbol)
                bars = [dict(b) for b in fallback.get('bars', []) if b['date'] <= day]
                if bars:
                    public = True
                    source = '公开参照日K（腾讯）'
            if not demo and symbol not in BOARD_INDICES and not row.get('stock_estimated'):
                previous = next((b['close'] for b in reversed(bars) if b['date'] < day), None)
                adj = history_adjustment(row.get('pre_close'), previous)
                if adj != 1:
                    for b in bars:
                        if b['date'] < day:
                            for field in ('open', 'high', 'low', 'close'):
                                if numeric(b.get(field)) is not None:
                                    b[field] *= adj
            current = normalize_bar([day, *(row.get(k) for k in ('open_price','price','high','low','volume'))])
            if current:
                if public:
                    current['volume'] /= 100  # Tencent bars use lots
                bars = [b for b in bars if b['date'] < day] + [current]
            kline = dict(available=bool(bars), source=source if bars else '日K暂无数据',
                         bars=bars, live_overlay=bool(current and not demo), volume_unit='手' if public else '股')
            pre = numeric(row.get('pre_close'))
            price = numeric(row.get('price'))
            tick = str(row.get('tick_time') or (board.get('latest_tick_time') if demo else '') or '')[11:16]
            points = pick_rows(row.get('minutes'), ('t','price','avg_price','bar_vol'), 242)
            label = '公开行情实时点' if public_row else '米筐实时分时'
            if demo:
                label = '演练合成分时'
                points = demo_minutes(tick, pre, price, row)
            else:
                third = _fetch_minute(symbol) if online else {}
                if third.get('points') and third.get('day') == day:
                    merged = {p['t']: pick(p, ('t','price','avg_price','bar_vol')) for p in third['points']}
                    for p in points:
                        merged.setdefault(p['t'], {}).update({k:v for k,v in p.items() if v is not None})
                    points = [merged[t] for t in sorted(merged)]
                    label = '公开参照补全(腾讯)'
                    pre = pre or numeric(third.get('pre_close'))
                if price and ('09:30' <= tick <= '11:30' or '13:00' <= tick <= '15:00'):
                    if not points or tick > points[-1]['t']:
                        points.append(dict(t=tick, price=price, avg_price=None, bar_vol=None))
                    elif tick == points[-1]['t']:
                        points[-1]['price'] = price
                    if tick == points[-1]['t'] and label.startswith('公开'):
                        label = '公开参照补全(腾讯)' if public_row else '公开分时 + 米筐实时点'
            minute = dict(available=bool(points), day=day, source=label if points else '分时暂无数据',
                          pre_close=pre, points=points)
            if not price and points:
                price = numeric(points[-1]['price'])
            gain = (price/pre-1)*100 if price and pre else row.get('gain_pct')
            return dict(code=symbol, anomaly=_risk_row(overlay), pre_close=pre, name=row.get('name') or BOARD_INDICES.get(symbol),
                        quote_source='公开行情' if public_row else '演练' if demo else '米筐',
                        minute=minute, kline=kline, price=price, gain_pct=gain,
                        book=pick_rows(row.get('book'), ('b1','bid_volume','a1','ask_volume'), 5),
                        surge=pick_rows(history_by_code.get(symbol), ('t','speed_3s_pct'), 60),
                        sparkline=pick_rows(row.get('sparkline'), ('t','price','gain_pct','tick_time'), 60))

        related = None if code in BOARD_INDICES else {
            '30':'399006.XSHE', '68':'000688.XSHG', '60':'000001.XSHG', '00':'399001.XSHE'
        }.get(code[:2])
        return public_values(dict(series(code), day=day, is_demo=demo,
                                  related_index=series(related) if related else None))

    def _board_days(self, day):
        base = self._golden_root
        days = []
        if base.is_dir() and not base.is_symlink() and base.resolve() == base:
            for folder in base.iterdir():
                try:
                    name = selected_day(folder.name)
                except ValueError:
                    continue
                if any(re.fullmatch(r'(live_board|ws_telemetry|(?:0925|0932|1301|1431)-.+)\.json', f.name)
                       for f in self._golden_files(name, '*.json')):
                    days.append(name)
        cache = self.data_dir / 'golden_cache'
        if cache.is_dir() and not cache.is_symlink():
            for path in cache.glob('*.json.gz'):
                if not re.fullmatch(r'[0-9-]{10}-(1431_base|1301_base|0925)\.json\.gz', path.name):
                    continue
                try:
                    name = selected_day(path.name[:10])
                except ValueError:
                    continue
                if name not in days and safe_file(cache, path.name) == path:
                    days.append(name)
        days.sort(reverse=True)
        today = selected_day(None)
        day = selected_day(day) if day is not None else today if today in days or not days else days[0]

        return day, days

    def live_board_signature(self, day=None):
        # Avoid walking historical directories on every poll during live trading.
        if day is None:
            today = selected_day(None)
            day = today if self._golden_files(today, 'live_board.json') else self._board_days(None)[0]
        else:
            day = selected_day(day)
        files = []
        for pattern in ('live_board.json', 'ws_telemetry.json', *(wid + '-*.json' for wid in GOLDEN_IDS)):
            files.extend(self._golden_files(day, pattern)[:1])
        cache = self.data_dir / 'golden_cache'
        for key in CACHE_LABELS:
            name = f'{day}-{key}.json.gz'
            if safe_file(cache, name) == cache / name:
                files.append(cache / name)
        watch = self.data_dir / 'anomaly_watch_lists.json'
        if not watch.is_symlink() and watch.is_file():
            files.append(watch)
        sealed = self.data_dir / 'monitor.readonly.sqlite3'
        if not sealed.is_symlink() and sealed.is_file():
            files.append(sealed)
        signature = [('radar', radar_revision())]
        for path in files:
            try:
                st = path.stat()
            except FileNotFoundError:
                continue
            signature.append((path.name, st.st_mtime_ns, st.st_size, st.st_ino))
        return day, tuple(signature)

    def live_board(self, day=None, *, include_ref=False, ref_codes=()):
        day, days = self._board_days(day)

        def latest(pattern):
            for file in self._golden_files(day, pattern):
                obj = read_json(file)
                if isinstance(obj, dict) and obj and obj.get('day', day) == day:
                    return obj
            return {}

        raw = latest('live_board.json')
        if raw:
            self._refresh_watch(raw, day)
        fallback = None if raw else self._baseline(day)
        board = public_board(raw or fallback) if raw or fallback else None
        tele = latest('ws_telemetry.json')
        telemetry = None
        if tele:
            telemetry = pick(tele, ('day', 'updated_at', 'ws_frames', 'ws_silent_signals', *QUOTA))
            telemetry['ws_latency_ms'] = pick(tele.get('ws_latency_ms'), set(LATENCY.values()) | set(LATENCY))
            if isinstance(tele.get('ws_exhausted'), bool):
                telemetry['ws_exhausted'] = tele['ws_exhausted']
            if tele.get('ws_stop_reason') in ('4003', 'quota_reserve'):
                telemetry['ws_stop_reason'] = tele['ws_stop_reason']
            telemetry['ws_tier_history'] = []
            for item in list_items(tele.get('ws_tier_history')):
                if isinstance(item, dict):
                    tier = pick(item, ('time', 'tier', 'stocks', 'requested_count', 'accepted_count', 'statutory_complete'))
                    for field in ('missing_statutory', 'missing_pins', 'missing_board'):
                        tier[field] = [c for c in strings(item.get(field)) if re.fullmatch(r'\d{6}\.XSH[EG]', c)]
                    telemetry['ws_tier_history'].append(tier)
            telemetry = public_values(telemetry)
        windows = []
        for wid in GOLDEN_IDS:
            data = latest(wid + '-*.json')
            if data:
                preview = self.golden_window_preview(day, wid)
                windows.append(dict(public_window(data), window_id=wid, preview_available=bool(preview),
                                    preview_url=f'/preview/golden/{day}/{wid}' if preview else None))
        reference = None
        demo = (board or {}).get('is_demo') or (not board and (
            tele.get('is_demo') or tele.get('mode') == 'preview' or any(w['is_demo'] for w in windows)))
        if include_ref and day == selected_day(None) and not demo:
            reference = public_values(_fetch_reference([*INDEX_NAMES, *ref_codes], background=True))
        stamp = datetime.now(TZ)
        return dict(day=day, available_days=days, server_now=stamp.isoformat(timespec='milliseconds'),
                    server_epoch_ms=int(stamp.timestamp()*1000), has_live_board=bool(raw),
                    has_cached_board=bool(fallback), reference_quotes=reference,
                    has_telemetry=bool(tele), live_board=board,
                    ws_telemetry=telemetry, golden_windows=windows)


    def __init__(self, root):
        self.root = Path(root).resolve()
        self.config = self._active_config()
        self.data_dir = (self.root / self.config.get("data_dir", "data")).resolve()
        reports = self.root / self.config.get("reports_dir", "reports")
        self.reports_dir = reports.resolve()
        self._board_cache = (None, {})
        self._anchor_cache = (None, None)
        self._cached_snapshot = None
        self._golden_root = reports / "golden_windows"
        self.db_path = self.data_dir / "monitor.sqlite3"
        self._service = None
        self._service_time = 0

    @contextmanager
    def connection(self, *, sealed_only=False):
        db = None
        try:
            snapshot = safe_file(self.data_dir, "monitor.readonly.sqlite3")
            if snapshot != self.data_dir / "monitor.readonly.sqlite3":
                snapshot = None
            db_path = snapshot if sealed_only else snapshot or safe_file(self.data_dir, self.db_path.name)
            # A read-only mount cannot initialize WAL shared memory. Wait for
            # the first export there. Only replaced, sealed files are immutable.
            if db_path and (snapshot or not os.statvfs(self.data_dir).f_flag & os.ST_RDONLY):
                uri = db_path.as_uri() + "?mode=ro"
                if snapshot:
                    uri += "&immutable=1"
                db = sqlite3.connect(uri, uri=True, timeout=3)
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA query_only=ON")
                db.execute("PRAGMA temp_store=MEMORY")
                db.execute("BEGIN")  # Keep each response on one read snapshot.
            yield db
        finally:
            if db is not None:
                db.close()

    def service(self):
        if self._service is not None and time.monotonic() - self._service_time < 10:
            return self._service
        result = {"state": "unknown", "pid": None, "label": "local.ashare.opening-monitor"}
        if sys.platform == "darwin":
            try:
                proc = subprocess.run(["launchctl", "print", "gui/%s/local.ashare.opening-monitor" % os.getuid()],
                                      capture_output=True, text=True, timeout=3)
                # A service belonging to another runtime must not be attributed to this source.
                work = re.search(r"working directory = (.+)", proc.stdout)
                if proc.returncode == 0 and work and Path(work.group(1).strip()).resolve() == self.root:
                    running = bool(re.search(r"state = running\b", proc.stdout))
                    pid = re.search(r"\n\s*pid = (\d+)", proc.stdout)
                    result.update(state="running" if running else "stopped", pid=int(pid.group(1)) if pid else None)
                else:
                    result["state"] = "unmanaged"
            except (OSError, subprocess.TimeoutExpired):
                pass
        self._service, self._service_time = result, time.monotonic()
        return result

    def _active_config(self):
        for name in ('config.live.json', 'config.json'):
            path = safe_file(self.root, name)
            if path:
                cfg = read_json(path)
                if isinstance(cfg, dict):
                    return cfg
        return {}

    def settings(self):
        cfg = self._active_config()
        anomaly = pick(cfg.get('anomaly'), ('rules_version', 'near_trigger_price_pct'))
        return dict(pick(cfg, SAFE_SETTINGS), **anomaly,
                    email_enabled=bool(cfg.get("email", {}).get("enabled")),
                    read_only=True, source_kind="installed" if self.root != PROJECT else "project")

    @staticmethod
    def candidate(item):
        fields = ("code", "name", "engine", "score", "confidence", "market", "industry", "leader_code", "leader_name")
        result = pick(item, fields)
        feat = item.get("features") or {}
        result["features"] = pick(feat, ("gain_pct", "volume_ratio_0933", "minute_0933_ratio", "limit_space_pct",
                                         "turnover_pct", "at_limit", "ma5_ma10", "amount_ratio_0933"))
        result["features"]["missing"] = strings(feat.get("missing")) if feat.get("missing") is not None else None
        result["features"]["catalysts"] = [pick(c, ("title", "source", "published_at", "strength"))
                                          for c in (feat.get("catalysts") or [])[:10] if isinstance(c, dict)]
        result["quote"] = pick(item.get("quote"), ("price", "pre_close", "upper_limit", "lower_limit", "high", "low", "open", "timestamp"))
        for k, v in pick(item, ("price", "pre_close", "upper_limit", "lower_limit")).items():
            if result["quote"][k] is None:
                result["quote"][k] = v
        result["breakdown"] = {redact(k): pick(v, ("points", "maximum", "coverage"))
                               for k, v in (item.get("breakdown") or {}).items()
                               if isinstance(v, dict) and "points" in v and "maximum" in v}
        result['concepts'] = strings(item.get('concepts', item.get('eastmoney_concepts')))[:8]
        result['chains'] = strings(item.get('chains'))[:8]
        if item.get('primary_rule'):
            result.update(pick(item, (*ALERT_FIELDS, 'benchmark_code', 'benchmark_change_pct', 'cross_reference')))
            result['rules'] = strings(item.get('rules'))
            result['s1_progress'] = pick(item.get('s1_progress'), ('+', '-'))
            result['events'] = [dict(pick(e, ALERT_FIELDS), scenarios=scenarios(e.get('scenarios')))
                                for e in item.get('events') or []]
            bounds = result['binding_prices'] = {}
            for side, bound in (item.get('binding_prices') or {}).items():
                if side not in ('upper', 'lower'):
                    continue
                bound = pick(bound, ('rule', 'trigger_price', 'safe_price', 'distance_to_trigger_pct', 'max_safe_gain_pct'))
                if bound['max_safe_gain_pct'] is None:
                    gain = next((e['max_safe_gain_pct'] for e in result['events'] if e['rule'] == bound['rule']), None)
                    prev, safe = result['quote']['pre_close'], bound['safe_price']
                    if gain is None and type(prev) in (int, float) and prev > 0 and type(safe) in (int, float):
                        gain = (safe / prev - 1) * 100
                    bound['max_safe_gain_pct'] = gain
                bounds[side] = bound
        return result

    def report(self, row):
        raw = json.loads(row["payload"])
        fields = ("id", "day", "provider", "phase", "status", "asof", "data_asof", "mode",
                  "previous_trade_day", "expected_stocks", "received_stocks", "eligible_stocks",
                  "source", "trigger_count", "disclaimer", "rules_version", "compute_ms", "history_incomplete_stocks",
                  "coverage", "environment")
        report = pick(raw, fields)
        report['benchmarks'] = {c: pick(q, ('price', 'pre_close', 'timestamp'))
                                for c, q in (raw.get('benchmarks') or {}).items() if c in ('000002.SH', '399107.SZ')}
        report['summary'] = pick(raw.get('summary'), ('severe_triggered', 'severe_warning', 'ordinary_triggered', 'ordinary_warning'))
        report['premarket_summary'] = pick(raw.get('premarket_summary'), ('A', 'B'))
        excluded = raw.get('excluded')
        excluded = excluded if isinstance(excluded, dict) else {}
        report['excluded_total'] = len(excluded)
        reasons = Counter(redact(v) for v in excluded.values() if isinstance(v, str))
        report['excluded_summary'] = dict(sorted(reasons.items(), key=lambda kv: (-kv[1], kv[0]))[:20])
        pool = raw.get('observed_pools')
        if isinstance(pool, dict):
            lu, bl = strings(pool.get('limit_up')), strings(pool.get('broken_limit'))
            report['observed_pools'] = dict(pick(pool, ('source',)), limit_up_count=len(lu), broken_limit_count=len(bl),
                                            limit_up=lu[:30], broken_limit=bl[:30])
        report["created_at"] = row["created_at"]
        report["synthetic"] = synthetic_report(raw.get("mode"), row["provider"], row["phase"])
        report["engines"] = {k: [self.candidate(x) for x in raw.get("engines", {}).get(k, [])] for k in ("A", "B")}
        report["warnings"] = [redact(x) for x in strings(raw.get("warnings"))[:30]]
        acquisition = raw.get("acquisition") or {}
        report["acquisition"] = pick(acquisition, ACQUISITION)
        report["recent_errors"] = [pick(x, ("at", "code", "field", "error"))
                                   for x in (acquisition.get("recent_errors") or [])[-20:]]
        report["previews"] = {engine: self._safe_report_file(Path(row["day"]) / row["id"] / (engine + ".html")) is not None
                              for engine in ("A", "B")}
        return report

    @staticmethod
    def _tables(db):
        return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")} if db is not None else set()

    @staticmethod
    def _job(name, payload):
        job = json.loads(payload)
        fields = JOB_FIELDS + {'official_reconcile': ('notices', 'states', 'comparison_source'),
                               'mail_attempted': ('reason', 'A', 'B')}.get(name, ())
        result = {k: v for k, v in pick(job, fields).items() if k in job}
        if name == 'mail_attempted':
            result = {k: safe_archive_text(v) for k, v in result.items()}
        if name == 'official_reconcile' and 'comparison' in job:
            comp = job['comparison']
            result['comparison'] = dict(pick(comp, ('tp', 'fn', 'fp')),
                missing=pairs((comp.get('missing') or [])[:50]), extra=pairs((comp.get('extra') or [])[:50]),
                catch_all_notices=[pick(n, CATCH_ALL_FIELDS) for n in (comp.get('catch_all_notices') or [])[:50]]
            ) if isinstance(comp, dict) else None
        return result

    def _mail_status(self, db, tables, day, attempt=None, email_enabled=False):
        status = dict(email_enabled=bool(email_enabled), approval_count=0, latest_approved_at=None,
                      last_preview_report_id=None, last_preview_at=None, last_preview_approved=None,
                      deliveries=[], attempt=attempt)
        if 'approvals' in tables:
            status['approval_count'], status['latest_approved_at'] = db.execute(
                'SELECT count(*), max(created_at) FROM approvals').fetchone()
        if 'cache' in tables:
            row = db.execute("SELECT payload FROM cache WHERE key='last_preview'").fetchone()
            raw = json.loads(row[0]) if row else None
            if isinstance(raw, dict) and raw:
                rid, when, fp = (raw.get(k) for k in ('report_id', 'created_at', 'fingerprint'))
                if isinstance(rid, str) and REPORT_ID.fullmatch(rid):
                    status['last_preview_report_id'] = rid
                if isinstance(when, str):
                    status['last_preview_at'] = safe_archive_text(when)
                if 'approvals' in tables:
                    status['last_preview_approved'] = bool(isinstance(fp, str) and fp and db.execute(
                        'SELECT 1 FROM approvals WHERE fingerprint=?', (fp,)).fetchone())
        if 'deliveries' in tables:
            status['deliveries'] = [pick(row, DELIVERY_FIELDS) for row in db.execute(
                'SELECT day,engine,report_id,status,updated_at FROM deliveries WHERE day=? '
                'ORDER BY engine ASC, updated_at DESC LIMIT 20', (day,))]
        return status

    def _safe_report_file(self, filename):
        return safe_file(self.reports_dir, filename)

    def _brief_path(self, day, extension):
        return self._safe_report_file(f'premarket-brief-{day}.{extension}')

    def premarket_preview(self, day):
        return self._brief_path(selected_day(day), 'html')

    def _brief(self, day):
        path = self._brief_path(day, 'json')
        return (read_json(path) if path else None), self.premarket_preview(day) is not None

    def _brief_days(self):
        for path in self.reports_dir.glob('premarket-brief-*.json'):
            match = re.fullmatch(r'premarket-brief-(\d{4}-\d{2}-\d{2})\.json', path.name)
            if match:
                try:
                    day = selected_day(match[1])
                except ValueError:
                    continue
                if self._brief_path(day, 'json'):
                    yield day

    def premarket(self, day=None):
        day = selected_day(day)
        brief, html_available = self._brief(day)
        result = dict(day=day, available=isinstance(brief, dict), html_available=html_available,
                      engines={'A': [], 'B': []}, scenarios=[])
        if result['available']:
            result.update(pick(brief, ('rules_version', 'universe', 'mode', 'reconstructed_at', 'note')))
            result['scenarios'] = [v for v in brief.get('scenarios') or [] if type(v) in (int, float)]
            for k in ('A', 'B'):
                result['engines'][k] = [dict(pick(r, ('code', 'name', 'benchmark_code', 'rule')),
                                             s1_progress=pick(r.get('s1_progress'), ('+', '-')),
                                             scenarios=scenarios(r.get('scenarios')))
                                        for r in (brief.get('engines') or {}).get(k, [])]
        return result

    @staticmethod
    def _notice_days_status(db, tables):
        if 'official_notice_days' in tables:
            return tuple(db.execute('SELECT count(*), max(day) FROM official_notice_days').fetchone())
        return 0, None

    @staticmethod
    def _states(db, tables):
        if 'anomaly_states' not in tables:
            return []
        states = []
        for row in db.execute('SELECT code,payload FROM anomaly_states'):
            raw = json.loads(row['payload'])
            raw.setdefault('s3_reset_day', raw.get('sev_reset_day'))
            plus, minus = pairs(raw.get('a1_plus_days')), pairs(raw.get('a1_minus_days'))
            count = max(len(plus), len(minus))
            states.append(dict(pick(raw, RESET_FIELDS), code=row['code'], a1_plus_days=plus, a1_minus_days=minus,
                               s1_plus_count=len(plus), s1_minus_count=len(minus),
                               s1_level='critical' if count >= 4 else 'watch' if count == 3 else 'normal'))
        return states

    def notices(self, day=None, q='', watch_only=False):
        day = selected_day(day)
        result = dict(day=day, database_available=False, synced_recent_days=[], notices=[], reconcile=None, states=[])
        with self.connection() as db:
            result['database_available'] = db is not None
            tables = self._tables(db)
            synced_days, latest = self._notice_days_status(db, tables)
            count = None
            if 'official_notice_days' in tables:
                row = db.execute('SELECT notice_count FROM official_notice_days WHERE day=?', (day,)).fetchone()
                count = row[0] if row else None
                result['synced_recent_days'] = [pick(r, ('day', 'notice_count')) for r in db.execute(
                    'SELECT day,notice_count FROM official_notice_days ORDER BY day DESC LIMIT 30')]
            if 'official_notices' in tables:
                result['notices'] = [pick(json.loads(r[0]), NOTICE_FIELDS) for r in db.execute(
                    'SELECT payload FROM official_notices WHERE day=? ORDER BY code,rule', (day,))]
            if 'jobs' in tables:
                row = db.execute("SELECT payload FROM jobs WHERE day=? AND name='official_reconcile'", (day,)).fetchone()
                if row:
                    result['reconcile'] = self._job('official_reconcile', row[0])
            states = self._states(db, tables)
        result['status'] = dict(synced_days=synced_days, latest_date=latest, day_synced=count is not None,
                                day_notice_count=count, total_states=len(states),
                                s1_watch_count=sum(s['s1_level'] != 'normal' for s in states))
        query = q.casefold()
        matched = [s for s in states if query in s['code'].casefold() and
                   (not watch_only or s['s1_level'] != 'normal')]
        matched.sort(key=lambda s: s['code'])
        matched.sort(key=lambda s: (max(s['s1_plus_count'], s['s1_minus_count']),
                                    max(s[k] or '' for k in RESET_FIELDS)), reverse=True)
        result['states'] = matched[:500]
        return result

    def dashboard(self, day=None):
        today = datetime.now(TZ).date().isoformat()
        day = selected_day(day)
        result = {"day": day, "today": today, "now": datetime.now(TZ).isoformat(timespec="seconds"),
                  "service": self.service(), "settings": self.settings(), "days": [], "report": None,
                  "acceptance": None, "scans": [], "scan_source": None, "jobs": {}, "database_available": False}
        days = set(self._brief_days())
        brief, html_available = self._brief(day)
        result['premarket'] = dict(available=isinstance(brief, dict), html_available=html_available)
        if result['premarket']['available']:
            result['premarket'].update(pick(brief, ('universe', 'mode', 'reconstructed_at', 'note')),
                                       **{k: len((brief.get('engines') or {}).get(k) or []) for k in ('A', 'B')})
        with self.connection() as db:
            result['database_available'] = db is not None
            tables = self._tables(db)
            for table in ('reports', 'snapshots', 'scans', 'official_notice_days'):
                if table in tables:
                    days.update(r[0] for r in db.execute(f'SELECT DISTINCT day FROM {table} WHERE day IS NOT NULL ORDER BY day DESC LIMIT 120'))
            if 'reports' in tables:
                rows = db.execute("""SELECT * FROM reports WHERE day=? AND provider!='demo' AND phase!='synthetic_demo'
                    ORDER BY CASE WHEN phase='frozen_0935' THEN 0 ELSE 1 END, rowid DESC""", (day,))
                for row in rows:
                    report = self.report(row)
                    if not report["synthetic"]:
                        result["report"] = report
                        break
            snap_rows = []
            if 'snapshots' in tables:
                snap_rows = db.execute(
                    "SELECT received_at FROM snapshots WHERE day=? AND provider!='demo' "
                    "AND substr(received_at,12,8)>='09:30:00' AND substr(received_at,12,8)<'09:35:00' "
                    "ORDER BY received_at LIMIT 5000",
                    (day,),
                ).fetchall()
            cadence_rows = snap_rows
            if cadence_rows:
                result["scan_source"] = "snapshots"
            elif 'scans' in tables:
                cadence_rows = db.execute(
                    "SELECT received_at FROM scans WHERE day=? AND substr(received_at,12,8)>='09:30:00' "
                    "AND substr(received_at,12,8)<'09:35:00' ORDER BY received_at LIMIT 5000",
                    (day,),
                ).fetchall()
                if cadence_rows:
                    result["scan_source"] = "scans"
            prev = None
            for row in cadence_rows:
                stamp = datetime.fromisoformat(row[0])
                result["scans"].append({"at": row[0], "interval": round((stamp - prev).total_seconds(), 3) if prev else None})
                prev = stamp
            if 'jobs' in tables:
                for row in db.execute("SELECT name,payload FROM jobs WHERE day=?", (day,)):
                    if row["name"] in JOB_NAMES:
                        result['jobs'][row['name']] = self._job(row['name'], row['payload'])
            if snap_rows:
                if 'opening_stream' not in result['jobs']:
                    result['jobs']['opening_stream'] = {'started_at': snap_rows[0][0], 'snapshot_count': len(snap_rows)}
                else:
                    result['jobs']['opening_stream'].setdefault('snapshot_count', len(snap_rows))
            result['mail_status'] = self._mail_status(db, tables, day, result['jobs'].get('mail_attempted'),
                                                      result['settings']['email_enabled'])
            synced_days, latest = self._notice_days_status(db, tables)
            states = self._states(db, tables)
        result['days'] = sorted(days, reverse=True)[:120]
        result['official_notice_status'] = dict(synced_days=synced_days, latest_date=latest, states=len(states),
                                                s1_watch_count=sum(s['s1_level'] != 'normal' for s in states))
        acceptance_file = self._safe_report_file(Path(day) / "opening_acceptance.json")
        acceptance = read_json(acceptance_file) if acceptance_file else None
        if acceptance:
            result["acceptance"] = pick(acceptance, ("status", "scan_count", "max_gap_seconds", "checked_at", "first_received_at",
                         "last_received_at", "median_receive_interval_seconds", "max_receive_interval_seconds"))
            result["acceptance"]['checks'] = {k: v for k, v in pick(acceptance.get('checks'), ACCEPTANCE_CHECKS).items()
                                              if type(v) is bool}
        return result

    def _forward_stats_file(self):
        path = self._safe_report_file('forward-statistics.json')
        raw = read_json(path) if path else None
        # Only accept exports explicitly scoped to real frozen reports.
        if not isinstance(raw, dict) or raw.get('mode') != FORWARD_MODE:
            return None
        stats = pick(raw, FORWARD_FIELDS)
        stats['note'] = safe_archive_text(stats['note'])
        return dict(stats, summary=pick_rows(raw.get('summary'), GROUP_FIELDS),
                    stats_source='file', real_backtest_verified=False)

    @staticmethod
    def _forward_stats_from_db(db, tables):
        if not {'reports', 'evaluations'} <= tables:
            return None
        counts = dict(frozen_reports=0, evaluated_reports=0, pending_reports=0, failed_reports=0, no_candidate_days=0)
        groups = defaultdict(list)
        for row in db.execute(LATEST_EVALUATIONS + """
                SELECT r.provider,r.phase,r.payload AS report,e.payload AS evaluation
                FROM reports r LEFT JOIN latest l ON l.report_id=r.id
                LEFT JOIN evaluations e ON e.rowid=l.row_id WHERE r.phase='frozen_0935' ORDER BY r.day"""):
            report = json.loads(row['report'])
            if report.get('mode') != 'live' or synthetic_report(report.get('mode'), row['provider'], row['phase']):
                continue
            counts['frozen_reports'] += 1
            if report.get('status') == 'failed':
                counts['failed_reports'] += 1
                continue
            if not any((report.get('engines') or {}).values()):
                counts['no_candidate_days'] += 1
            result = json.loads(row['evaluation']) if row['evaluation'] else None
            if not isinstance(result, dict) or result.get('mode') != 'live':
                counts['pending_reports'] += 1
                continue
            counts['evaluated_reports'] += 1
            counts['pending_reports'] += bool(result.get('pending'))
            seen = set()
            for item in list_items(result.get('rows')):
                if not isinstance(item, dict):
                    continue
                engine, code = item.get('engine'), item.get('code')
                if engine not in ('A', 'B') or not isinstance(code, str) or (engine, code) in seen:
                    continue
                seen.add((engine, code))
                band = item.get('band', item.get('score_band', '未分类'))
                environment = item.get('environment')
                groups[(engine, band if isinstance(band, str) else '未分类',
                        environment if isinstance(environment, str) else 'unknown')].append(item)

        def rate(items, key):
            values = [x[key] for x in items if x.get(key) in (True, False)]
            return mean(values) if values else None

        summary = [dict(engine=engine, band=band, environment=environment, samples=len(items),
                        limit_hit_rate=rate(items, 'hit_limit'), follow_success_rate=rate(items, 'follow_success'))
                   for (engine, band, environment), items in sorted(groups.items())]
        return dict(mode=FORWARD_MODE, generated_at=datetime.now(TZ).isoformat(timespec='seconds'), **counts,
                    summary=summary, note=FORWARD_NOTE, stats_source='database', real_backtest_verified=False)

    @staticmethod
    def _evaluation(row, detailed):
        raw = json.loads(row['payload'])
        result = pick(row, ('report_id', 'day', 'phase', 'provider'))
        result.update(pick(raw, ('mode', 'evaluated_at')))
        result['evaluated_at'] = result['evaluated_at'] or row['saved_at']
        result['synthetic'] = result['mode'] != 'live' or synthetic_report(result['mode'], result['provider'], result['phase'])
        point_in_time = raw.get('point_in_time_report_evaluated')
        result['point_in_time_report_evaluated'] = point_in_time if type(point_in_time) is bool else None
        if detailed:
            result.update(pick(raw, ('source',)), created_at=row['created_at'], real_backtest_verified=False,
                          notes=[safe_archive_text(note) for note in strings(raw.get('notes'))[:10]],
                          summary=pick_rows(raw.get('summary'), EVAL_SUMMARY_FIELDS),
                          rows=pick_rows(raw.get('rows'), EVAL_ROW_FIELDS, 200),
                          pending=pick_rows(raw.get('pending'), ('engine', 'code', 'reason'), 100))
            result['source'] = safe_archive_text(result['source'])
            for pending in result['pending']:
                pending['reason'] = safe_archive_text(pending['reason'])
        else:
            result.update(rows_count=len(list_items(raw.get('rows'))), pending_count=len(list_items(raw.get('pending'))))
        return result

    def evaluations(self, day=None):
        day = selected_day(day)
        with self.connection() as db:
            tables = self._tables(db)
            stats = self._forward_stats_from_db(db, tables)
            result = dict(day=day, database_available=db is not None, day_evaluations=[], recent=[])
            if {'reports', 'evaluations'} <= tables:
                query = LATEST_EVALUATIONS + """ SELECT e.report_id,e.created_at AS saved_at,e.payload,
                    r.day,r.provider,r.phase,r.created_at FROM latest l JOIN evaluations e ON e.rowid=l.row_id
                    JOIN reports r ON r.id=l.report_id"""
                result['day_evaluations'] = [self._evaluation(row, True) for row in db.execute(
                    query + ' WHERE r.day=? ORDER BY e.rowid DESC LIMIT 20', (day,))]
                result['recent'] = [self._evaluation(row, False) for row in db.execute(
                    query + ' ORDER BY e.rowid DESC LIMIT 30')]
        if not stats or not (stats['frozen_reports'] or stats['evaluated_reports']):
            stats = self._forward_stats_file()
        result['forward_stats'] = stats if stats is not None else dict(
            dict.fromkeys(FORWARD_FIELDS), summary=[], real_backtest_verified=False, stats_source='none')
        return result

    def _dated_diagnostic(self, prefix, day, fallback=None):
        exact_name = f'{prefix}-{day}.json'
        paths = [exact_name]
        for path in sorted(self.reports_dir.glob(f'{prefix}-*.json'), reverse=True):
            key = path.stem[len(prefix)+1:]
            try:
                selected_day(key)
            except ValueError:
                continue
            if path.name != exact_name:
                paths.append(path.name)
        if fallback:
            paths.append(fallback)
        for name in paths:
            file = self._safe_report_file(name)
            raw = read_json(file) if file else None
            if isinstance(raw, dict):
                return raw, name == exact_name
        return None, False

    def _calendar_diagnostic(self, cfg):
        today = selected_day(None)
        try:
            custom = cfg.get('calendar_file') or (cfg.get('kaipanla') or {}).get('calendar_file')
            if custom:
                path = self.root / custom
                # The configured directory is explicit, but do not follow an alias to a different file type or directory.
                custom = safe_file(path.parent.resolve(), path.name)
                if not custom or custom.suffix != '.json':
                    raise DataError('日历配置没有指向可读 JSON')
            cal = exchange_calendar(today, custom)
            until = cal.get('calendar_valid_until')
            remaining = (date.fromisoformat(until) - date.fromisoformat(today)).days if until else None
            return dict(available=True, date=today, is_open=bool(cal.get('is_open')), previous=cal.get('previous'),
                        calendar_valid_until=until, days_remaining=remaining,
                        warning=f'当前官方日历仅覆盖至 {until}；到期后未经核验不会猜测开市。' if until else None)
        except (DataError, OSError, ValueError, RuntimeError, KeyError, TypeError):
            return dict(available=False, date=today, is_open=None, previous=None, calendar_valid_until=None,
                        days_remaining=None, warning='当日未在已核验的年历覆盖范围内；不要猜测交易日。')

    def _probe_diagnostic(self):
        file = self._safe_report_file('provider_probe.json')
        raw = read_json(file) if file else None
        if not isinstance(raw, dict):
            return {'available': False}
        try:
            probed_at = datetime.fromtimestamp(file.stat().st_mtime, TZ).isoformat(timespec='seconds')
        except OSError:
            return {'available': False}

        def entries(key, value_type):
            source = raw.get(key)
            return {safe_archive_text(k): safe_archive_text(v) for k, v in source.items()
                    if isinstance(k, str) and type(v) is value_type} if isinstance(source, dict) else {}

        return dict(pick(raw, ('provider', 'status', 'live_verified', 'package_installed')), available=True,
                    probed_at=probed_at, credentials_present=entries('credentials_present', bool),
                    apis=dict(list(entries('apis', str).items())[:30]),
                    quota=pick(raw.get('quota'), ('bytes_limit', 'bytes_used', 'remaining_days', 'license_type')))

    def diagnostics(self, day=None):
        day = selected_day(day)
        env = self.root / '.env'
        # Metadata only. Do not parse or source the file, even if it exists.
        try:
            env_mode = (env.stat().st_mode & 0o777) == 0o600 if env.is_file() else None
        except OSError:
            env_mode = None
        history, exact_history = self._dated_diagnostic('history-coverage', day, 'current-history-coverage.json')
        history_coverage = dict(available=history is not None, exact_day=exact_history)
        if history is not None:
            history_coverage.update(pick(history, HISTORY_COVERAGE_FIELDS))
            history_coverage['note'] = safe_archive_text(history_coverage['note'])
        audit, exact_audit = self._dated_diagnostic('universe-audit', day)
        universe_audit = dict(available=audit is not None, exact_day=exact_audit)
        if audit is not None:
            counts = pick(audit.get('market_counts'), ('MAIN', 'CHINEXT', 'STAR', 'BSE'))
            universe_audit.update(pick(audit, UNIVERSE_AUDIT_FIELDS),
                                  market_counts={k: v for k, v in counts.items() if type(v) is int})
            for out, field in (('unresolved_quote_count', 'unresolved_quote_codes'),
                               ('kpl_missing_count', 'kpl_missing_codes'), ('error_count', 'errors')):
                items = audit.get(field)
                universe_audit[out] = len(items) if isinstance(items, list) else None
        return dict(day=day, calendar=self._calendar_diagnostic(self._active_config()),
                    env_file=dict(present=env_mode is not None, mode_secure=env_mode),
                    process_credentials={k: bool(os.getenv(k)) for k in CREDENTIAL_KEYS},
                    probe=self._probe_diagnostic(), history_coverage=history_coverage, universe_audit=universe_audit)

    def history(self, day=None):
        if day:
            date.fromisoformat(day)
        with self.connection() as db:
            if 'reports' not in self._tables(db):
                return []
            rows = db.execute("SELECT * FROM reports " + ("WHERE day=? " if day else "") + "ORDER BY rowid DESC LIMIT 200", (day,) if day else ()).fetchall()
            results = []
            for row in rows:
                r = self.report(row)
                results.append({k: r[k] for k in ("id", "day", "provider", "phase", "status", "created_at", "synthetic", "previews")} | {"A": len(r["engines"]["A"]), "B": len(r["engines"]["B"])})
            return results

    def get_report(self, rid):
        if not REPORT_ID.fullmatch(rid):
            return None
        with self.connection() as db:
            row = db.execute("SELECT * FROM reports WHERE id=?", (rid,)).fetchone() if 'reports' in self._tables(db) else None
            return self.report(row) if row else None

    def logs(self, level="ALL", query=""):
        path = safe_file(self.data_dir, "monitor.log")
        if not path:
            return {"rows": [], "limit": 200, "file_available": False}
        try:
            # Bound disk work even if the producer stops rotating its log.
            with path.open("rb") as handle:
                handle.seek(0, 2)
                start = max(0, handle.tell() - 256_000)
                handle.seek(start)
                if start:
                    handle.readline()
                lines = deque(handle.read().decode("utf-8", errors="replace").splitlines(), maxlen=500)
        except OSError:
            lines = []
        rows = []
        for line in reversed(lines):
            match = re.match(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)(?:,\d+)? CST (INFO|WARNING|ERROR|CRITICAL|DEBUG) (.*)$", line)
            if match:
                stamp, severity, message = match.groups()
            else:
                stamp, severity, message = "", "INFO", line
            message = redact(message)
            if level != "ALL" and severity != level:
                continue
            if query and query.casefold() not in (stamp + message).casefold():
                continue
            rows.append({"at": stamp, "level": severity, "message": message})
        return {"rows": rows[:200], "limit": 200, "file_available": path.is_file()}


class Handler(BaseHTTPRequestHandler):
    server_version = "OpeningWatch/1.0"

    def log_message(self, fmt, *args):
        pass

    def send_content(self, status, body, content_type="application/json; charset=utf-8", preview=False):
        if isinstance(body, (dict, list)):
            body = json.dumps(finite(body), ensure_ascii=False, allow_nan=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        # no-referrer turns the Origin of browser form POSTs into "null".
        form_page = self.path.partition("?")[0] in ("/live", "/live/login")
        self.send_header("Referrer-Policy", "same-origin" if form_page else "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; img-src data:; sandbox" if preview else "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'self'")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def stream_board(self, day):
        server = self.server
        app = server.dashboard
        if day is not None:
            selected_day(day)
        with server._sse_lock:
            full = server._sse_clients >= server.max_sse_clients
            if not full:
                server._sse_clients += 1
        if full:
            return self.send_content(503, {'error': '实时推送连接数已达上限，请稍后重试或切换轮询'})

        def frame():
            payload = json.dumps(finite(app.live_board(day)), ensure_ascii=False, allow_nan=False,
                                 separators=(',', ':'))
            return f'event: board\ndata: {payload}\n\n'.encode()

        try:
            signature = app.live_board_signature(day)
            first = frame()
            self.connection.settimeout(2)
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
            self.send_header('Cache-Control', 'no-cache, no-store, no-transform')
            self.send_header('X-Accel-Buffering', 'no')
            self.send_header('Connection', 'keep-alive')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.end_headers()
            self.wfile.write(first)
            self.wfile.flush()
            last = time.monotonic()
            while not server._sse_stop.wait(server.sse_poll_interval):
                # A streaming GET has no request body. Detect a closed peer even on idle days.
                if select.select([self.connection], [], [], 0)[0]:
                    break
                current = app.live_board_signature(day)
                if current != signature:
                    signature = current
                    self.wfile.write(frame())
                elif time.monotonic() - last >= server.sse_keepalive_interval:
                    self.wfile.write(b': ping\n\n')
                else:
                    continue
                self.wfile.flush()
                last = time.monotonic()
        except OSError:
            # Includes broken pipes, resets and socket timeouts.
            pass
        finally:
            self.close_connection = True
            with server._sse_lock:
                server._sse_clients -= 1

    @property
    def secure(self):
        return isinstance(self.connection, ssl.SSLSocket) or (
            self.server.trusted_proxy and self.headers.get("X-Forwarded-Proto", "").lower() == "https"
        )

    def signature(self, payload):
        key = hmac.digest(self.server.access_token.encode(), b"ashare/live/session", "sha256")
        return hmac.digest(key, payload.encode(), "sha256").hex()

    def session_valid(self):
        cookies = SimpleCookie()
        try:
            cookies.load(self.headers.get("Cookie", ""))
        except CookieError:
            return False
        cookie = cookies.get("ashare_live_session")
        if not cookie or not re.fullmatch(r"v1\.[0-9]{1,12}\.[0-9a-f]{32}\.[0-9a-f]{64}", cookie.value):
            return False
        payload, signature = cookie.value.rsplit(".", 1)
        return int(payload.split(".")[1]) > time.time() and hmac.compare_digest(signature, self.signature(payload))

    def redirect(self, target, *, login=False, remember=False, logout=False, status=303):
        self.send_response(status)
        if login or logout:
            value = ""
            if login:
                expiry = int(time.time()) + (2592000 if remember else 86400)
                payload = f"v1.{expiry}.{secrets.token_hex(16)}"
                value = payload + "." + self.signature(payload)
            attrs = "; HttpOnly; SameSite=Lax; Path=/" + ("; Secure" if self.secure else "")
            age = "; Max-Age=0" if logout else "; Max-Age=2592000" if remember else ""
            self.send_header("Set-Cookie", "ashare_live_session=" + value + attrs + age)
        self.send_header("Location", target)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def login_page(self, status=200, error=""):
        body = (STATIC / "login.html").read_text(encoding="utf-8").replace("<!--error-->", error)
        return self.send_content(status, body, "text/html; charset=utf-8")

    def login_client(self):
        if self.server.trusted_proxy:
            raw = self.headers.get("X-Real-IP") or self.headers.get("X-Forwarded-For", "").split(",")[0]
            try:
                return str(ipaddress.ip_address(raw.strip()))
            except ValueError:
                pass
        return self.client_address[0]

    def do_POST(self):
        path = self.path.partition("?")[0]
        if path not in ("/live/login", "/live/logout") or not self.server.access_token:
            return self.method_denied()
        hosts = self.headers.get_all("Host", [])
        origins = self.headers.get_all("Origin", [])
        scheme = "https" if self.secure else "http"
        if (len(hosts) != 1 or not hosts[0] or self.headers.get("Sec-Fetch-Site") == "cross-site"
                or origins and origins != [f"{scheme}://{hosts[0]}"]):
            return self.send_content(403, {"error": "仅允许同源提交"})
        if path == "/live/logout":
            return self.redirect("/live/login", logout=True)
        length = self.headers.get("Content-Length", "")
        if (not re.fullmatch("[0-9]{1,4}", length) or int(length) > 4096
                or self.headers.get_all("Content-Length") != [length] or "Transfer-Encoding" in self.headers
                or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
            return self.send_content(400, {"error": "请使用登录表单"})
        form = parse_qs(self.rfile.read(int(length)).decode("utf-8", "replace"))
        candidate = form.get("passcode", [""])[0]
        client = self.login_client()
        with self.server.login_lock:
            now = time.monotonic()
            failures = self.server.failures
            # A fixed window bounds both memory and the duration of lockouts.
            for key in list(failures):
                if failures[key][0] <= now:
                    del failures[key]
            until, count = failures.get(client, (now + 300, 0))
            limited = count >= 10 or (client not in failures and len(failures) >= 4096)
            valid = not limited and hmac.compare_digest(candidate.encode(), self.server.access_token.encode())
            if valid:
                failures.pop(client, None)
            elif not limited:
                failures[client] = (until, count + 1)
        if limited:
            return self.login_page(429, "尝试次数过多，请在 5 分钟后重试。")
        if not valid:
            return self.login_page(401, "访问口令错误，请重新输入。")
        # /live is the sole navigable live page. Never echo a supplied URL.
        return self.redirect("/live", login=True, remember="remember" in form)

    def do_GET(self):
        hosts = self.headers.get_all("Host", [])
        local = (self.client_address[0] in ("127.0.0.1", "::1") and len(hosts) == 1
                 and re.fullmatch(r"(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]{1,5})?", hosts[0], re.I))
        parsed = urlsplit(self.path)
        path = unquote(parsed.path)
        proxy = self.server.trusted_proxy
        live_only = proxy or not local
        token = self.server.access_token
        landing_navigation = (path in ("/", "/index.html", "/live", "/live/login")
                              and self.headers.get("Sec-Fetch-Mode") == "navigate"
                              and self.headers.get("Sec-Fetch-Dest") == "document")
        if ((not local and not token and not proxy)
                or (self.headers.get("Sec-Fetch-Site") == "cross-site" and not landing_navigation)):
            return self.send_content(403, {"error": "只允许本机同源访问"})
        query = parse_qs(parsed.query)
        value = lambda key, default="": query.get(key, [default])[0]
        golden = GOLDEN_ROUTE.fullmatch(path)
        html = "text/html" in self.headers.get("Accept", "").lower()
        if path == "/live/login":
            return self.login_page() if token else self.redirect("/live")
        if path == "/live/logout":
            return self.method_denied()
        root_nav = proxy and path == "/" and html
        if live_only and not root_nav and not golden and path not in (
                "/live", "/live.css", "/live.js", "/api/live-board", "/api/live-board/stream", "/api/stock-chart"):
            return self.send_content(403, {"error": "仅允许访问实时对表"})
        session = bool(token and self.session_valid())
        if token and (live_only or path.startswith(("/live", "/api/live-board"))):
            if path == "/live" and hmac.compare_digest(value("token").encode(), token.encode()):
                return self.redirect("/live", login=True, status=302)
            if not session and not hmac.compare_digest(self.headers.get("X-Access-Token", "").encode(), token.encode()):
                if html and (path == "/live" or root_nav):
                    return self.redirect("/live/login?next=/live")
                return self.send_content(401, {"error": "请输入有效访问口令"})
        if root_nav:
            return self.redirect("/live")
        app = self.server.dashboard
        try:
            if path == '/api/stock-chart':
                return self.send_content(200, app.stock_chart(value('code'), value('day') or None, value('ref') == '1'))
            if path == '/api/live-board/stream':
                if self.command == "HEAD":
                    return self.send_content(200, "", "text/event-stream")
                return self.stream_board(value('day') or None)
            if path == '/api/live-board':
                codes = [c for c in value('codes').split(',') if c][:26]
                return self.send_content(200, app.live_board(value('day') or None,
                                                             include_ref=value('ref') == '1', ref_codes=codes))
            if golden:
                file = app.golden_window_preview(*golden.groups())
                if file:
                    return self.send_content(200, file.read_bytes(), "text/html; charset=utf-8", preview=True)
                return self.send_content(404, {"error": "该窗口暂无预览"})
            if path == "/api/dashboard":
                return self.send_content(200, app.dashboard(value("day") or None))
            if path == "/api/premarket":
                return self.send_content(200, app.premarket(value("day") or None))
            if path == "/api/notices":
                return self.send_content(200, app.notices(value("day") or None, value("q")[:200], value("watch_only") == "1"))
            if path == "/api/evaluations":
                return self.send_content(200, app.evaluations(value("day") or None))
            if path == "/api/diagnostics":
                return self.send_content(200, app.diagnostics(value("day") or None))
            if path == "/api/reports":
                return self.send_content(200, app.history(value("day") or None))
            if path == "/api/logs":
                return self.send_content(200, app.logs(value("level", "ALL"), value("q")[:200]))
            if path.startswith("/api/reports/"):
                report = app.get_report(path.split("/")[-1])
                return self.send_content(200, report) if report else self.send_content(404, {"error": "报告不存在"})
            match = re.fullmatch(r"/preview/premarket/(\d{4}-\d{2}-\d{2})", path)
            if match:
                file = app.premarket_preview(match[1])
                if file:
                    return self.send_content(200, file.read_bytes(), "text/html; charset=utf-8", preview=True)
                return self.send_content(404, {"error": "尚未生成该盘前简报预览"})
            match = re.fullmatch(r"/preview/([a-f0-9]{16})/([AB])", path)
            if match:
                report = app.get_report(match[1])
                if report:
                    file = app._safe_report_file(Path(report["day"]) / match[1] / (match[2] + ".html"))
                    if file:
                        return self.send_content(200, file.read_bytes(), "text/html; charset=utf-8", preview=True)
                return self.send_content(404, {"error": "尚未生成该邮件预览"})
            allowed = {"/live": "live.html", "/live.js": "live.js", "/live.css": "live.css", "/": "index.html", "/index.html": "index.html", "/app.js": "app.js", "/styles.css": "styles.css", "/icons.svg": "icons.svg"}
            if path not in allowed:
                return self.send_content(404, {"error": "页面不存在"})
            file = safe_file(STATIC.resolve(), allowed[path])
            if not file:
                return self.send_content(404, {"error": "页面不存在"})
            body = file.read_bytes()
            if path == "/live":
                if live_only:
                    body = body.replace(b'id="legacy"', b'id="legacy" hidden')
                if session:
                    body = body.replace(b'id="logout" hidden', b'id="logout"')
            return self.send_content(200, body, (mimetypes.guess_type(str(file))[0] or "text/plain") + "; charset=utf-8")
        except ValueError:
            return self.send_content(400, {"error": "日期或参数无效，请使用 YYYY-MM-DD"})
        except (OSError, sqlite3.Error, KeyError, TypeError):
            return self.send_content(503, {"error": "暂时无法读取本地数据，请检查运行目录后重试"})

    do_HEAD = do_GET

    def method_denied(self):
        self.send_content(405, {"error": "工作台仅支持只读操作"})

    do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_TRACE = do_CONNECT = method_denied


class DashboardServer(ThreadingHTTPServer):
    def shutdown(self):
        self._sse_stop.set()
        super().shutdown()

    def server_close(self):
        self._sse_stop.set()
        super().server_close()


def make_server(root, port=8765, host="127.0.0.1", access_token=None, trusted_proxy=None):
    server = DashboardServer((host, port), Handler)
    server.failures = {}
    server.login_lock = threading.Lock()
    server._sse_stop = threading.Event()
    server._sse_lock = threading.Lock()
    server._sse_clients = 0
    server.max_sse_clients = 16
    server.sse_poll_interval = 0.15
    server.sse_keepalive_interval = 15.0
    server.access_token = os.getenv("WEB_ACCESS_TOKEN") if access_token is None else access_token
    server.trusted_proxy = os.getenv("WEB_TRUSTED_PROXY") == "1" if trusted_proxy is None else trusted_proxy
    server.dashboard = Dashboard(root)
    server.daemon_threads = True
    return server


def main(argv=None):
    parser = argparse.ArgumentParser(description="开盘监控本机只读工作台")
    parser.add_argument("--access-token")
    parser.add_argument("--trusted-proxy", action="store_true", help="仅限受控代理网络，允许无口令只读大屏")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--host", choices=("127.0.0.1", "0.0.0.0"), default="127.0.0.1",
                        help="仅在容器内使用 0.0.0.0，宿主机端口仍须绑定回环地址")
    parser.add_argument("--runtime-dir", type=Path, help="读取该目录下的配置与数据，不更改源文件")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("端口必须在 1—65535 之间")
    runtime_dir = args.runtime_dir or default_runtime()
    try:
        options = {} if args.access_token is None else {"access_token": args.access_token}
        if args.trusted_proxy:
            options["trusted_proxy"] = True
        server = make_server(runtime_dir, args.port, args.host, **options)
    except OSError as exc:
        print("无法启动工作台：端口可能已被占用，请使用 --port 指定其他端口。", file=sys.stderr)
        return 1
    print("工作台：http://127.0.0.1:%s" % server.server_port, flush=True)
    print("数据目录：%s（只读，不发送邮件）" % runtime_dir, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
