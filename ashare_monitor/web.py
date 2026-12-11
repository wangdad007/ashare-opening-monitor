"""Read-only, loopback-only UI for the existing monitor. No Store migrations or jobs."""
import argparse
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
import sqlite3
from statistics import mean
import subprocess
import sys
import time
from urllib.parse import parse_qs, unquote, urlsplit

from .common import DataError
from .calendar import exchange_calendar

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
                'deviation_pct','benchmark_window_pct','trigger_price','safe_price','near_boundary',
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
    return re.sub(r"(?<![\w/])(?:[A-Za-z]:[\\/]|/)[^\s<>\"'，；：]+", "[本地路径已隐藏]", redact(value))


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


class Dashboard:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.config = self._active_config()
        self.data_dir = (self.root / self.config.get("data_dir", "data")).resolve()
        self.reports_dir = (self.root / self.config.get("reports_dir", "reports")).resolve()
        self.db_path = self.data_dir / "monitor.sqlite3"
        self._service = None
        self._service_time = 0

    @contextmanager
    def connection(self):
        db = None
        try:
            db_path = safe_file(self.data_dir, self.db_path.name)
            if db_path:
                uri = db_path.as_uri() + "?mode=ro"
                # A checkpointed WAL database has no sidecars. Opening it normally,
                # even mode=ro, would create -wal/-shm files in a writable directory.
                wal = db_path.with_name(db_path.name + "-wal")
                shm = db_path.with_name(db_path.name + "-shm")
                if not wal.exists():
                    uri += "&immutable=1"
                elif not shm.is_file():
                    # An orphan WAL needs the writer to recover it, not the UI.
                    raise sqlite3.OperationalError("WAL shared memory is unavailable")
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
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; img-src data:; sandbox" if preview else "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'self'")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        host = self.headers.get("Host", "").split(":")[0]
        parsed = urlsplit(self.path)
        path = unquote(parsed.path)
        landing_navigation = (path in ("/", "/index.html")
                              and self.headers.get("Sec-Fetch-Mode") == "navigate"
                              and self.headers.get("Sec-Fetch-Dest") == "document")
        if host not in ("127.0.0.1", "localhost") or (self.headers.get("Sec-Fetch-Site") == "cross-site" and not landing_navigation):
            return self.send_content(403, {"error": "只允许本机同源访问"})
        query = parse_qs(parsed.query)
        value = lambda key, default="": query.get(key, [default])[0]
        app = self.server.dashboard
        try:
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
            allowed = {"/": "index.html", "/index.html": "index.html", "/app.js": "app.js", "/styles.css": "styles.css", "/icons.svg": "icons.svg"}
            if path not in allowed:
                return self.send_content(404, {"error": "页面不存在"})
            file = safe_file(STATIC.resolve(), allowed[path])
            if not file:
                return self.send_content(404, {"error": "页面不存在"})
            return self.send_content(200, file.read_bytes(), (mimetypes.guess_type(str(file))[0] or "text/plain") + "; charset=utf-8")
        except ValueError:
            return self.send_content(400, {"error": "日期或参数无效，请使用 YYYY-MM-DD"})
        except (OSError, sqlite3.Error, KeyError, TypeError):
            return self.send_content(503, {"error": "暂时无法读取本地数据，请检查运行目录后重试"})

    def do_POST(self):
        self.send_content(405, {"error": "工作台仅支持只读操作"})


def make_server(root, port=8765, host="127.0.0.1"):
    server = ThreadingHTTPServer((host, port), Handler)
    server.dashboard = Dashboard(root)
    server.daemon_threads = True
    return server


def main(argv=None):
    parser = argparse.ArgumentParser(description="开盘监控本机只读工作台")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--host", choices=("127.0.0.1", "0.0.0.0"), default="127.0.0.1",
                        help="仅在容器内使用 0.0.0.0，宿主机端口仍须绑定回环地址")
    parser.add_argument("--runtime-dir", type=Path, help="读取该目录下的配置与数据，不更改源文件")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("端口必须在 1—65535 之间")
    runtime_dir = args.runtime_dir or default_runtime()
    try:
        server = make_server(runtime_dir, args.port, args.host)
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
