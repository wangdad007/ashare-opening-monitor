"""Read-only, loopback-only UI for the existing monitor. No Store migrations or jobs."""
import argparse
from collections import deque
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
import subprocess
import sys
import time
from urllib.parse import parse_qs, unquote, urlsplit

TZ = timezone(timedelta(hours=8))
STATIC = Path(__file__).with_name("web_static")
PROJECT = Path(__file__).resolve().parent.parent
REPORT_ID = re.compile(r"^[a-f0-9]{16}$")
SAFE_SETTINGS = ("provider", "poll_seconds", "score_seconds", "a_threshold", "b_threshold",
                 "min_confidence", "min_market_coverage", "max_quote_age_seconds",
                 "min_listing_days", "max_candidates", "min_amount")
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
    text = re.sub(r"(?i)((?:password|token|secret|authorization|api[_-]?key)\s*[=:]\s*)[^\s,;]+", r"\1[已隐藏]", text)
    text = re.sub(r"https?://[^\s\"<>]+", "[数据源地址]", text)
    return text


def finite(value):
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {k: finite(v) for k, v in value.items()}
    if isinstance(value, list):
        return [finite(v) for v in value]
    return value


def default_runtime():
    installed = Path.home() / "Library/Application Support/AshareOpeningMonitor"
    return installed if (installed / "config.live.json").is_file() else PROJECT


class Dashboard:
    def __init__(self, root):
        self.root = Path(root).resolve()
        config = self.root / "config.live.json"
        if not config.exists():
            config = self.root / "config.json"
        self.config = read_json(config, {})
        self.data_dir = (self.root / self.config.get("data_dir", "data")).resolve()
        self.reports_dir = (self.root / self.config.get("reports_dir", "reports")).resolve()
        self.db_path = self.data_dir / "monitor.sqlite3"
        self._service = None
        self._service_time = 0

    @contextmanager
    def connection(self):
        db = None
        try:
            if self.db_path.is_file():
                db = sqlite3.connect(self.db_path.as_uri() + "?mode=ro", uri=True, timeout=3)
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA query_only=ON")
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

    def settings(self):
        cfg = read_json(self.root / "config.live.json", None)
        if cfg is None:
            cfg = read_json(self.root / "config.json", {})
        return dict({k: cfg.get(k) for k in SAFE_SETTINGS},
                    email_enabled=bool(cfg.get("email", {}).get("enabled")),
                    read_only=True, source_kind="installed" if self.root != PROJECT else "project")

    @staticmethod
    def candidate(item):
        fields = ("code", "name", "engine", "score", "confidence", "market", "industry", "leader_code", "leader_name")
        result = {k: item.get(k) for k in fields}
        feat = item.get("features", {})
        result["features"] = {k: feat.get(k) for k in ("gain_pct", "volume_ratio_0933", "minute_0933_ratio", "limit_space_pct", "missing")}
        result["breakdown"] = item.get("breakdown", {})
        result["concepts"] = item.get("eastmoney_concepts", [])[:8]
        return result

    def report(self, row):
        raw = json.loads(row["payload"])
        fields = ("id", "day", "provider", "phase", "status", "asof", "data_asof", "mode",
                  "previous_trade_day", "expected_stocks", "received_stocks", "eligible_stocks",
                  "source", "trigger_count", "disclaimer")
        report = {k: raw.get(k) for k in fields}
        report["created_at"] = row["created_at"]
        report["synthetic"] = raw.get("mode") == "demo" or row["provider"] == "demo" or row["phase"] == "synthetic_demo"
        report["engines"] = {k: [self.candidate(x) for x in raw.get("engines", {}).get(k, [])] for k in ("A", "B")}
        report["warnings"] = [redact(x) for x in raw.get("warnings", [])][:30]
        acquisition = raw.get("acquisition", {})
        report["acquisition"] = {k: acquisition.get(k) for k in ACQUISITION}
        report["recent_errors"] = [{k: redact(x.get(k, "")) for k in ("at", "code", "field", "error")}
                                   for x in acquisition.get("recent_errors", [])[-20:]]
        report["previews"] = {engine: (self.reports_dir / row["day"] / row["id"] / (engine + ".html")).is_file()
                              for engine in ("A", "B")}
        return report

    def dashboard(self, day=None):
        today = datetime.now(TZ).date().isoformat()
        day = day or today
        date.fromisoformat(day)
        result = {"day": day, "today": today, "now": datetime.now(TZ).isoformat(timespec="seconds"),
                  "service": self.service(), "settings": self.settings(), "days": [], "report": None,
                  "acceptance": None, "scans": [], "jobs": {}, "database_available": self.db_path.is_file()}
        with self.connection() as db:
            if db is not None:
                result["days"] = [r[0] for r in db.execute("SELECT day FROM reports UNION SELECT day FROM scans ORDER BY day DESC LIMIT 120")]
                rows = db.execute("""SELECT * FROM reports WHERE day=? AND provider!='demo' AND phase!='synthetic_demo'
                    ORDER BY CASE WHEN phase='frozen_0935' THEN 0 ELSE 1 END, rowid DESC""", (day,))
                for row in rows:
                    report = self.report(row)
                    if not report["synthetic"]:
                        result["report"] = report
                        break
                rows = db.execute("SELECT received_at FROM scans WHERE day=? AND substr(received_at,12,8)>='09:30:00' AND substr(received_at,12,8)<'09:35:00' ORDER BY received_at LIMIT 5000", (day,)).fetchall()
                prev = None
                for row in rows:
                    stamp = datetime.fromisoformat(row[0])
                    result["scans"].append({"at": row[0], "interval": round((stamp - prev).total_seconds(), 3) if prev else None})
                    prev = stamp
                # Only known non-sensitive job fields cross the UI boundary.
                for row in db.execute("SELECT name,payload FROM jobs WHERE day=?", (day,)):
                    if row["name"] in ("prepared", "opening_stream", "checkpoint_0933", "frozen_0935", "mail_attempted", "evaluated", "opening_acceptance"):
                        job = json.loads(row["payload"])
                        result["jobs"][row["name"]] = {k: job[k] for k in ("status", "at", "started_at", "preview_completed_at", "checked_at", "report_id", "stocks", "rows") if k in job}
        acceptance = read_json(self.reports_dir / day / "opening_acceptance.json")
        if acceptance:
            result["acceptance"] = {k: acceptance.get(k) for k in ("status", "checks", "scan_count", "checked_at", "first_received_at", "last_received_at", "median_receive_interval_seconds", "max_receive_interval_seconds")}
        return result

    def history(self, day=None):
        if day:
            date.fromisoformat(day)
        with self.connection() as db:
            if db is None:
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
            row = db.execute("SELECT * FROM reports WHERE id=?", (rid,)).fetchone() if db else None
            return self.report(row) if row else None

    def logs(self, level="ALL", query=""):
        path = self.data_dir / "monitor.log"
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
            if path == "/api/reports":
                return self.send_content(200, app.history(value("day") or None))
            if path == "/api/logs":
                return self.send_content(200, app.logs(value("level", "ALL"), value("q")[:200]))
            if path.startswith("/api/reports/"):
                report = app.get_report(path.split("/")[-1])
                return self.send_content(200, report) if report else self.send_content(404, {"error": "报告不存在"})
            match = re.fullmatch(r"/preview/([a-f0-9]{16})/([AB])", path)
            if match:
                report = app.get_report(match[1])
                if report:
                    file = (app.reports_dir / report["day"] / match[1] / (match[2] + ".html")).resolve()
                    if file.is_file() and app.reports_dir in file.parents:
                        return self.send_content(200, file.read_bytes(), "text/html; charset=utf-8", preview=True)
                return self.send_content(404, {"error": "尚未生成该邮件预览"})
            allowed = {"/": "index.html", "/index.html": "index.html", "/app.js": "app.js", "/styles.css": "styles.css", "/icons.svg": "icons.svg"}
            if path not in allowed:
                return self.send_content(404, {"error": "页面不存在"})
            file = STATIC / allowed[path]
            return self.send_content(200, file.read_bytes(), (mimetypes.guess_type(str(file))[0] or "text/plain") + "; charset=utf-8")
        except ValueError:
            return self.send_content(400, {"error": "日期或参数无效，请使用 YYYY-MM-DD"})
        except (OSError, sqlite3.Error, KeyError, TypeError):
            return self.send_content(503, {"error": "暂时无法读取本地数据，请检查运行目录后重试"})

    def do_POST(self):
        self.send_content(405, {"error": "工作台仅支持只读操作"})


def make_server(root, port=8765):
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.dashboard = Dashboard(root)
    server.daemon_threads = True
    return server


def main(argv=None):
    parser = argparse.ArgumentParser(description="开盘监控本机只读工作台")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--runtime-dir", type=Path, default=default_runtime(), help="读取该目录下的配置与数据，不更改源文件")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("端口必须在 1—65535 之间")
    try:
        server = make_server(args.runtime_dir, args.port)
    except OSError as exc:
        print("无法启动工作台：端口可能已被占用，请使用 --port 指定其他端口。", file=sys.stderr)
        return 1
    print("工作台：http://127.0.0.1:%s" % server.server_port, flush=True)
    print("数据目录：%s（只读，不发送邮件）" % args.runtime_dir, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
