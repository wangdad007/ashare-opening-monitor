from contextlib import closing
import fcntl
import json
import logging
import os
from dataclasses import asdict, is_dataclass
from tempfile import NamedTemporaryFile
import sqlite3
import uuid
from pathlib import Path
from .common import canonical, digest, iso, now, stamp, DataError


class _PublishingConnection(sqlite3.Connection):
    """Publish committed transactions, including callers using with store.db."""

    def publish(self):
        # Serialize exporters across processes so an older backup cannot win.
        # Lock the directory, never a second descriptor for SQLite's lock file.
        try:
            fd = os.open(self.folder, os.O_RDONLY)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                with NamedTemporaryFile(dir=self.folder, delete=False) as tmp:
                    path = Path(tmp.name)
                try:
                    with closing(sqlite3.connect(path)) as copy:
                        self.backup(copy)
                        copy.execute("PRAGMA journal_mode=DELETE")
                        schema_version = self._schema_version()
                    os.replace(path, self.folder / "monitor.readonly.sqlite3")
                    self._published_schema = schema_version
                finally:
                    path.unlink(missing_ok=True)
            finally:
                os.close(fd)
        except (OSError, sqlite3.Error) as exc:
            # The transaction is already committed. Never replay a delivery.
            logging.getLogger(__name__).error("只读快照更新失败 (%s)", type(exc).__name__)

    def _schema_version(self):
        return self.execute("PRAGMA schema_version").fetchone()[0]

    def commit(self):
        pending = self.in_transaction
        super().commit()
        if pending or self._schema_version() != self._published_schema:
            self.publish()

    def __exit__(self, *args):
        # SQLite's native context manager commits without calling our override.
        pending = self.in_transaction
        result = super().__exit__(*args)
        # DDL may already have auto-committed without opening a transaction.
        if args[0] is None and (pending or self._schema_version() != self._published_schema):
            self.publish()
        return result

    def snapshot_fresh(self, had_wal):
        target = self.folder / "monitor.readonly.sqlite3"
        try:
            info = target.stat()
            if not info.st_size or target.is_symlink():
                return False
            if info.st_mtime_ns < (self.folder / "monitor.sqlite3").stat().st_mtime_ns:
                return False
            wal = self.folder / "monitor.sqlite3-wal"
            if wal.exists():
                # Opening an idle WAL database can itself create an empty log.
                log = wal.stat()
                if (had_wal or log.st_size) and log.st_mtime_ns > info.st_mtime_ns:
                    return False
            uri = target.resolve().as_uri() + "?mode=ro&immutable=1"
            with closing(sqlite3.connect(uri, uri=True)) as copy:
                schema = "SELECT name, sql FROM sqlite_master WHERE type='table' ORDER BY name"
                return (copy.execute(schema).fetchall() == [tuple(r) for r in self.execute(schema)]
                        and copy.execute("PRAGMA quick_check(1)").fetchone() == ("ok",))
        except (OSError, sqlite3.Error):
            return False


class Store:
    def __init__(self, folder):
        Path(folder).mkdir(parents=True, exist_ok=True)
        had_wal = (Path(folder) / "monitor.sqlite3-wal").exists()
        self.db = sqlite3.connect(str(Path(folder) / "monitor.sqlite3"), timeout=30, factory=_PublishingConnection)
        self.db.folder = Path(folder)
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
          CREATE TABLE IF NOT EXISTS official_notices (
            day TEXT, code TEXT, rule TEXT, payload TEXT, PRIMARY KEY(day,code,rule));
          CREATE TABLE IF NOT EXISTS official_notice_days (day TEXT PRIMARY KEY, notice_count INTEGER NOT NULL);
          CREATE TABLE IF NOT EXISTS official_notice_failures (day TEXT PRIMARY KEY);
          CREATE TABLE IF NOT EXISTS anomaly_states (code TEXT PRIMARY KEY, payload TEXT);
          CREATE TABLE IF NOT EXISTS evaluations (report_id TEXT, created_at TEXT, payload TEXT);
        ''')
        self.db._published_schema = self.db._schema_version()
        if not self.db.execute("SELECT 1 FROM cache WHERE key='storage:microsecond_timestamps:v1'").fetchone():
            with self.db:
                for row in self.db.execute("SELECT id,asof,received_at FROM snapshots").fetchall():
                    self.db.execute("UPDATE snapshots SET asof=?,received_at=? WHERE id=?",(
                        stamp(row['asof']).isoformat(timespec="microseconds"),
                        stamp(row['received_at']).isoformat(timespec="microseconds"),row['id']))
                self.db.execute("INSERT INTO cache VALUES (?,?)",('storage:microsecond_timestamps:v1','true'))
        elif not self.db.snapshot_fresh(had_wal):
            # Bootstrap an existing database even before the first new write.
            self.db.publish()

    def _write_official_notices(self, notices):
        for notice in notices:
            n = asdict(notice) if is_dataclass(notice) else notice
            self.db.execute("INSERT OR REPLACE INTO official_notices VALUES (?,?,?,?)",
                            (n['day'], n['code'], n['rule'], canonical(n)))

    def save_official_notices(self, notices):
        with self.db:
            self._write_official_notices(notices)

    def get_official_notices(self, day=None, code=None):
        filters = {k: v for k, v in (('day', day), ('code', code)) if v is not None}
        query = "SELECT payload FROM official_notices"
        if filters:
            query += " WHERE " + " AND ".join(k + "=?" for k in filters)
        return [json.loads(r[0]) for r in self.db.execute(query + " ORDER BY day,code,rule", tuple(filters.values()))]

    def _write_anomaly_states(self, states):
        for state in states:
            row = asdict(state) if is_dataclass(state) else state
            self.db.execute("INSERT OR REPLACE INTO anomaly_states VALUES (?,?)", (row['code'], canonical(row)))

    def save_anomaly_state(self, state):
        with self.db:
            self._write_anomaly_states([state])

    def get_anomaly_states(self, codes=None):
        wanted = set(codes) if codes is not None else None
        return {code: json.loads(payload) for code, payload in self.db.execute("SELECT code,payload FROM anomaly_states")
                if wanted is None or code in wanted}

    def get_official_notice_days(self, before=None):
        query = "SELECT day FROM official_notice_days"
        return [r[0] for r in self.db.execute(query + " WHERE day < ?", (before,))] if before else [
            r[0] for r in self.db.execute(query)]

    def official_notice_status(self):
        count, latest = self.db.execute("SELECT COUNT(*),MAX(day) FROM official_notice_days").fetchone()
        states = self.db.execute("SELECT COUNT(*) FROM anomaly_states").fetchone()[0]
        failed = [r[0] for r in self.db.execute("SELECT day FROM official_notice_failures ORDER BY day")]
        return dict(synced_days=count, latest_date=latest, states=states, failed_days=failed)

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
