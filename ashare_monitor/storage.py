import json
import sqlite3
import uuid
from pathlib import Path
from .common import canonical, digest, iso, now, stamp, DataError


class Store:
    def __init__(self, folder):
        Path(folder).mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(Path(folder) / "monitor.sqlite3"), timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript('''
          CREATE TABLE IF NOT EXISTS scans (
            id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT, received_at TEXT, payload TEXT);
          CREATE TABLE IF NOT EXISTS snapshots (
            id TEXT PRIMARY KEY, day TEXT, provider TEXT, asof TEXT,
            received_at TEXT, hash TEXT UNIQUE, payload TEXT);
          CREATE INDEX IF NOT EXISTS snapshots_lookup ON snapshots(day,provider,received_at);
          CREATE TABLE IF NOT EXISTS reports (
            id TEXT PRIMARY KEY, day TEXT, provider TEXT, created_at TEXT,
            phase TEXT, snapshot_id TEXT, payload TEXT);
          CREATE TABLE IF NOT EXISTS candidates (
            report_id TEXT, engine TEXT, code TEXT, leader TEXT, payload TEXT,
            PRIMARY KEY(report_id,engine,code,leader));
          CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, payload TEXT);
          CREATE TABLE IF NOT EXISTS jobs (
            day TEXT, name TEXT, payload TEXT, PRIMARY KEY(day,name));
          CREATE TABLE IF NOT EXISTS approvals (fingerprint TEXT PRIMARY KEY, created_at TEXT);
          CREATE TABLE IF NOT EXISTS deliveries (
            day TEXT, engine TEXT, target TEXT, report_id TEXT, status TEXT,
            updated_at TEXT, PRIMARY KEY(day,engine,target));
          CREATE TABLE IF NOT EXISTS evaluations (report_id TEXT, created_at TEXT, payload TEXT);
        ''')
        self.db.commit()
        if not self.db.execute("SELECT 1 FROM cache WHERE key='storage:microsecond_timestamps:v1'").fetchone():
            with self.db:
                for row in self.db.execute("SELECT id,asof,received_at FROM snapshots").fetchall():
                    self.db.execute("UPDATE snapshots SET asof=?,received_at=? WHERE id=?",(
                        stamp(row['asof']).isoformat(timespec="microseconds"),
                        stamp(row['received_at']).isoformat(timespec="microseconds"),row['id']))
                self.db.execute("INSERT INTO cache VALUES (?,?)",('storage:microsecond_timestamps:v1','true'))

    def save_scan(self, day, scan, received_at):
        with self.db:
            self.db.execute("INSERT INTO scans(day,received_at,payload) VALUES (?,?,?)",
                (day,stamp(received_at).isoformat(timespec="microseconds"),canonical(scan)))

    def close(self):
        self.db.close()

    def cache_get(self, key):
        row = self.db.execute("SELECT payload FROM cache WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def cache_set(self, key, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO cache VALUES (?,?)", (key, canonical(value)))

    def snapshot(self, payload, provider, received_at=None):
        if not isinstance(payload, dict) or not payload.get("asof"):
            raise DataError("快照缺少 asof，未写入正常行情留档")
        asof = stamp(payload["asof"]).isoformat(timespec="microseconds")
        hashed = digest({"provider": provider, "payload": payload})
        sid = hashed[:24]
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO snapshots VALUES (?,?,?,?,?,?,?)", (
                sid, asof[:10], provider, asof,
                stamp(received_at or now()).isoformat(timespec="microseconds"), hashed, canonical(payload)))
        return sid

    def latest_snapshot(self, day, provider, cutoff):
        row = self.db.execute('''SELECT * FROM snapshots
            WHERE day=? AND provider=? AND received_at<=? AND asof<=?
            ORDER BY asof DESC, received_at DESC LIMIT 1''',
            (day, provider, stamp(cutoff).isoformat(timespec="microseconds"), stamp(cutoff).isoformat(timespec="microseconds"))).fetchone()
        return (row["id"], json.loads(row["payload"])) if row else None

    def save_report(self, report, phase="manual", snapshot_id=None):
        rid = uuid.uuid4().hex[:16]
        report = dict(report, id=rid, phase=phase)
        with self.db:
            self.db.execute("INSERT INTO reports VALUES (?,?,?,?,?,?,?)", (
                rid, report["day"], report["provider"], iso(now()), phase,
                snapshot_id, canonical(report)))
            for engine in ("A", "B"):
                for item in report["engines"][engine]:
                    self.db.execute("INSERT INTO candidates VALUES (?,?,?,?,?)", (
                        rid, engine, item["code"], item.get("leader_code", ""), canonical(item)))
        return report

    def get_report(self, rid=None):
        row = self.db.execute("SELECT payload FROM reports WHERE id=?", (rid,)).fetchone() if rid else self.db.execute(
            "SELECT payload FROM reports ORDER BY rowid DESC LIMIT 1").fetchone()
        if not row:
            raise DataError("尚无报告；先运行 demo 或 run")
        return json.loads(row[0])

    def job(self, day, name, payload=None):
        if payload is not None:
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO jobs VALUES (?,?,?)", (day, name, canonical(payload)))
        row = self.db.execute("SELECT payload FROM jobs WHERE day=? AND name=?", (day, name)).fetchone()
        return json.loads(row[0]) if row else None

    def claim_delivery(self, day, engine, target, report_id):
        # Committed before network I/O. A disconnect must never cause an automatic duplicate.
        try:
            with self.db:
                self.db.execute("INSERT INTO deliveries VALUES (?,?,?,?,?,?)", (
                    day, engine, target, report_id, "sending", iso(now())))
            return True
        except sqlite3.IntegrityError:
            return False

    def delivery_status(self, day, engine, target, status):
        with self.db:
            self.db.execute("UPDATE deliveries SET status=?,updated_at=? WHERE day=? AND engine=? AND target=?",
                            (status, iso(now()), day, engine, target))
