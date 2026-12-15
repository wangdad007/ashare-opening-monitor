"""The local UI must remain read-only, distinguish missing data, and hide secrets."""
import builtins
from contextlib import redirect_stdout, redirect_stderr
from datetime import date, datetime, timedelta
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, build_opener, ProxyHandler

from ashare_monitor.common import DataError
from ashare_monitor.storage import Store
from ashare_monitor.web import CREDENTIAL_KEYS, Dashboard, TZ, main, make_server, redact


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.config = {"provider": "kaipanla", "data_dir": "data", "reports_dir": "reports",
                       "a_threshold": 75, "email": {"enabled": False, "to": ["private@example.test"],
                       "password": "SECRET_DO_NOT_EXPOSE"}, "token": "PRIVATE_TOKEN"}
        (self.root / "config.live.json").write_text(json.dumps(self.config))
        self.store = Store(str(self.root / "data"))
        self.app = Dashboard(self.root)
        service = patch.object(Dashboard, "service", return_value={"state": "unknown", "pid": None})
        service.start()
        self.addCleanup(service.stop)

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def save(self, mode="live", phase="manual", day="2026-12-01", provider="kaipanla"):
        raw = {"day": day, "provider": provider, "mode": mode, "status": "partial",
               "asof": day+"T09:35:00+08:00", "engines": {"A": [], "B": []},
               "expected_stocks": 100, "received_stocks": 100,
               "acquisition": {"complete_same_window_stocks": 0, "minute_target_stocks": 90},
               "config": self.config, "warnings": ["contact private@example.test token=top-secret"]}
        return self.store.save_report(raw, phase)

    def test_missing_database_is_not_created(self):
        app = Dashboard(self.root / "not-installed")
        d = app.dashboard("2026-12-01")
        self.assertFalse(d["database_available"])
        self.assertIsNone(d["report"])
        self.assertFalse((self.root / "not-installed").exists())

    def test_no_demo_in_overview_including_replay(self):
        self.save(mode="demo", phase="point_in_time_replay", provider="replay:demo")
        self.save(mode="demo", phase="synthetic_demo", provider="demo")
        self.save(mode="synthetic", phase="manual")
        self.assertIsNone(self.app.dashboard("2026-12-01")["report"])
        self.assertTrue(all(x["synthetic"] for x in self.app.history()))

    def test_prefers_frozen_real_report_over_newer_manual(self):
        self.save()
        frozen = self.save(phase="frozen_0935")
        self.save()
        self.save(mode="demo", phase="synthetic_demo", provider="demo")
        d = self.app.dashboard("2026-12-01")
        self.assertEqual(d["report"]["id"], frozen["id"])
        self.assertEqual(d["report"]["acquisition"]["complete_same_window_stocks"], 0)
        self.assertIsNone(d["report"]["acquisition"]["complete_daily_history_stocks"])

    def test_statutory_fields_exposed_without_vendor_payload(self):
        from ashare_monitor.common import at, load_config
        from ashare_monitor.engine import run_engines
        from ashare_monitor.providers.demo import DEMO_DAY, demo_snapshot
        snapshot = demo_snapshot()
        cfg = load_config(Path(__file__).resolve().parents[1] / 'config.json')
        report = run_engines(snapshot,at(DEMO_DAY,'09:35:00'),cfg)
        report.update(mode='live',provider='gateway')  # Stored real-report shape, no live/network signal.
        report['engines']['A'][0]['events'][0]['private_raw_payload'] = 'VENDOR_SECRET'
        saved = self.store.save_report(report,'frozen_0935')
        for view in (self.app.dashboard(DEMO_DAY)['report'],self.app.get_report(saved['id'])):
            self.assertEqual(view['rules_version'],'2026-07-06')
            self.assertGreater(view['compute_ms'],0)
            self.assertEqual(set(view['benchmarks']),{'000002.SH','399107.SZ'})
            self.assertGreater(view['summary']['severe_triggered'],0)
            alert = view['engines']['A'][0]
            self.assertEqual(alert['primary_rule'],'S2+')
            self.assertEqual(len(alert['events'][0]['scenarios']),3)
            self.assertNotIn('VENDOR_SECRET',json.dumps(view))

    def test_no_configuration_secrets_in_api(self):
        self.save()
        payload = json.dumps(self.app.dashboard("2026-12-01"))
        for secret in ("SECRET_DO_NOT_EXPOSE", "PRIVATE_TOKEN", "private@example.test", "top-secret"):
            self.assertNotIn(secret, payload)
        self.assertNotIn("to", self.app.settings())
        self.assertTrue(self.app.settings()["read_only"])

    def test_database_connection_cannot_write(self):
        with self.app.connection() as db:
            self.assertEqual(db.execute("PRAGMA query_only").fetchone()[0], 1)
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("DELETE FROM reports")
            db.execute("PRAGMA query_only=OFF")
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("DELETE FROM reports")

    def test_checkpointed_wal_database_does_not_create_sidecars(self):
        root = self.root / "closed-runtime"
        store = Store(str(root / "data"))
        store.save_scan("2026-12-01", {}, "2026-12-01T09:30:01+08:00")
        store.close()
        folder = root / "data"
        before = {f.name: f.read_bytes() for f in folder.iterdir()}
        self.assertEqual(set(before), {"monitor.sqlite3", "monitor.readonly.sqlite3"})
        self.assertEqual(len(Dashboard(root).dashboard("2026-12-01")["scans"]), 1)
        self.assertEqual({f.name: f.read_bytes() for f in folder.iterdir()}, before)

    def test_only_opening_scans_and_exact_intervals(self):
        for stamp in ("09:29:59", "09:30:01", "09:30:03.500000", "09:35:00"):
            self.store.save_scan("2026-12-01", {}, "2026-12-01T"+stamp+"+08:00")
        scans = self.app.dashboard("2026-12-01")["scans"]
        self.assertEqual(len(scans), 2)
        self.assertIsNone(scans[0]["interval"])
        self.assertEqual(scans[1]["interval"], 2.5)

    def test_scans_do_not_read_full_quote_payloads(self):
        self.store.save_scan("2026-12-01", {"quotes": {"x": "PRIVATE_RAW_PAYLOAD"}}, "2026-12-01T09:30:01+08:00")
        self.assertNotIn("PRIVATE_RAW_PAYLOAD", json.dumps(self.app.dashboard("2026-12-01")))

    def test_logs_redacted_and_filtered(self):
        (self.root/"data/monitor.log").write_text("2026-12-01 09:30:01 CST INFO normal\n2026-12-01 09:30:02 CST ERROR token=abcd user@example.test https://example.test/key\n")
        rows = self.app.logs("ERROR")["rows"]
        self.assertEqual(len(rows), 1)
        for secret in ("abcd", "user@example.test", "https://"):
            self.assertNotIn(secret, rows[0]["message"])
        self.assertEqual(self.app.logs(query="normal")["rows"][0]["level"], "INFO")

    def test_input_date_and_report_id_validation(self):
        with self.assertRaises(ValueError):
            self.app.dashboard("2026-99-99")
        self.assertIsNone(self.app.get_report("../../config.live.json"))

    def test_acceptance_is_not_inferred_from_report(self):
        r = self.save()
        self.assertIsNone(self.app.dashboard("2026-12-01")["acceptance"])
        folder=self.root/"reports/2026-12-01"
        folder.mkdir(parents=True)
        (folder/"opening_acceptance.json").write_text(json.dumps({"status":"not_passed","checks":{"valid_frozen_report":False},"secret":"HIDDEN"}))
        d=self.app.dashboard("2026-12-01")
        self.assertEqual(d["acceptance"]["status"],"not_passed")
        self.assertNotIn("secret", d["acceptance"])


class WebCliTests(unittest.TestCase):
    def test_bind_host_defaults_to_loopback_and_allows_container_opt_in(self):
        runtime = Path('/app')
        with patch('ashare_monitor.web.make_server') as make, \
                patch('ashare_monitor.web.default_runtime') as default_runtime, redirect_stdout(io.StringIO()):
            self.assertEqual(main(['--runtime-dir', str(runtime)]), 0)
            make.assert_called_once_with(runtime, 8765, '127.0.0.1')
            make.reset_mock()
            self.assertEqual(main(['--runtime-dir', str(runtime), '--host', '0.0.0.0']), 0)
            make.assert_called_once_with(runtime, 8765, '0.0.0.0')
            default_runtime.assert_not_called()
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as err:
            main(['--runtime-dir', str(runtime), '--host', '192.0.2.1'])
        self.assertEqual(err.exception.code, 2)


class HttpTests(DashboardTests):
    def setUp(self):
        super().setUp()
        self.server = make_server(self.root, 0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = "http://127.0.0.1:%s" % self.server.server_port

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        super().tearDown()

    def request(self, path, **kwargs):
        return build_opener(ProxyHandler({})).open(Request(self.base+path, **kwargs), timeout=5)

    def payload(self, path):
        with self.request(path) as response:
            self.assertEqual(response.status, 200)
            return json.load(response)

    def brief_files(self, day, brief=None, html=None):
        folder = self.root / "reports"
        folder.mkdir(exist_ok=True)
        if brief is not None:
            (folder / f"premarket-brief-{day}.json").write_text(json.dumps(brief))
        if html is not None:
            (folder / f"premarket-brief-{day}.html").write_text(html)

    def write_archive(self, name, data):
        folder = self.root / 'reports'
        folder.mkdir(exist_ok=True)
        file = folder / name
        file.write_text(json.dumps(data), encoding='utf-8')
        return file

    def save_evaluation(self, report, **fields):
        timestamp = report['day']+'T15:30:00+08:00'
        raw = dict(mode=report['mode'], evaluated_at=timestamp, rows=[], pending=[], summary=[]) | fields
        with self.store.db:
            self.store.db.execute('INSERT INTO evaluations VALUES (?,?,?)', (report['id'],timestamp,json.dumps(raw)))

    def assert_no_raw_data(self, data):
        payload = json.dumps(data)
        for item in ("private_raw_payload", "VENDOR_SECRET", "private@example.test", "https://vendor.test",
                     "SECRET_DO_NOT_EXPOSE", "PRIVATE_TOKEN", "token=test-secret"):
            self.assertNotIn(item, payload)

    def assert_status(self, path, status, **kwargs):
        with self.assertRaises(HTTPError) as error:
            self.request(path, **kwargs)
        self.assertEqual(error.exception.code, status)

    def test_assets_and_api_resolve(self):
        for path in ("/", "/app.js", "/styles.css", "/icons.svg", "/api/dashboard", "/api/reports", "/api/logs",
                     "/api/evaluations", "/api/diagnostics"):
            with self.request(path) as response:
                self.assertEqual(response.status, 200)
                self.assertTrue(response.read())
                self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")

    def test_rejects_writes_cross_site_and_bad_hosts(self):
        for path in ("/api/dashboard", "/api/premarket", "/api/notices", "/api/evaluations", "/api/diagnostics",
                     "/preview/premarket/2026-12-01", "/not-found"):
            self.assert_status(path, 405, method="POST", data=b"{}", headers={"Host": "attacker.invalid"})
        for path in ("/api/premarket", "/api/notices", "/api/evaluations", "/api/diagnostics", "/preview/premarket/2026-12-01"):
            self.assert_status(path, 403, headers={"Host": "attacker.invalid"})
            self.assert_status(path, 403, headers={"Sec-Fetch-Site": "cross-site"})
        self.assert_status("/api/dashboard",403,headers={"Host":"attacker.invalid"})
        self.assert_status("/api/dashboard",403,headers={"Host":"0.0.0.0"})
        with self.request("/api/dashboard",headers={"Host":"localhost:8765"}) as response:
            self.assertEqual(response.status, 200)
        self.assert_status("/api/dashboard",403,headers={"Sec-Fetch-Site":"cross-site"})

    def test_external_link_can_open_landing_but_not_read_api(self):
        headers = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}
        with self.request("/", headers=headers) as response:
            self.assertEqual(response.status, 200)
        self.assert_status("/api/dashboard", 403, headers=headers)
        self.assert_status("/", 403, headers=dict(headers, Host="attacker.invalid"))

    def test_paths_and_invalid_dates(self):
        for path in ('/api/evaluations', '/api/diagnostics'):
            self.assert_status(path+'?day=2026-02-30', 400)
            self.assert_status(path+'?day=%2e%2e%2f.env', 400)
            with self.request(path, headers={'Host': 'localhost:8765'}) as response:
                self.assertIn("default-src 'self'", response.headers['Content-Security-Policy'])
                self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assert_status("/api/dashboard?day=invalid",400)
        self.assert_status("/%2e%2e/config.live.json",404)
        self.assert_status("/api/reports/not-an-id",404)
        self.assert_status("/not-found",404)

    def test_preview_sandbox_and_missing_preview(self):
        r=self.save()
        folder=self.root/"reports"/r["day"]/r["id"]
        folder.mkdir(parents=True)
        (folder/"A.html").write_text("<!doctype html><title>Local saved preview</title><p>Preview</p>")
        with self.request("/preview/%s/A" % r["id"]) as response:
            self.assertIn("sandbox",response.headers["Content-Security-Policy"])
            self.assertIn(b"Preview",response.read())
        self.assert_status("/preview/%s/B" % r["id"],404)


    def test_premarket_payload_whitelist_and_dashboard_summary(self):
        day = "2026-12-10"
        secret = {"private_raw_payload": "VENDOR_SECRET"}
        reconstructed_at = day + "T22:17:07+08:00"
        scenario = dict(secret, index_change_pct=0, trigger_price=11.001234, safe_price=11.0,
                        limit_up_triggers=True, limit_down_triggers=False)
        row = dict(secret, code="600001.SH", name="测试证券", rule="S1+", benchmark_code="000002.SH",
                   s1_progress={"+": 3, "-": 0, **secret}, scenarios=[scenario])
        self.brief_files(day, dict(secret, day="ignored", rules_version="2026-07-06", universe=3051,
                                   reconstructed_at=reconstructed_at, note="事后重建 https://vendor.test/private",
                                   mode="demo", scenarios=[-1, 0, 1, secret], engines={"A": [row], "B": [], **secret}),
                         "<h1>Brief</h1>")
        result = self.payload(f"/api/premarket?day={day}")
        self.assertEqual(result["day"], day)
        self.assertTrue(result["available"] and result["html_available"])
        self.assertEqual(result["universe"], 3051)
        self.assertEqual(result["rules_version"], "2026-07-06")
        self.assertEqual(result["scenarios"], [-1, 0, 1])
        self.assertEqual(result["mode"], "demo")
        self.assertEqual(result["reconstructed_at"], reconstructed_at)
        self.assertEqual(result["note"], "事后重建 [数据源地址]")
        entry = result["engines"]["A"][0]
        self.assertEqual(set(entry), {"code", "name", "benchmark_code", "rule", "s1_progress", "scenarios"})
        self.assertEqual(entry["s1_progress"], {"+": 3, "-": 0})
        self.assertEqual(entry["scenarios"][0], {k: v for k, v in scenario.items() if k not in secret})
        self.assertEqual(result["engines"]["B"], [])
        self.assert_no_raw_data(result)
        d = self.payload(f"/api/dashboard?day={day}")
        self.assertIsNone(d["report"])
        self.assertEqual(d["premarket"], dict(available=True, html_available=True, A=1, B=0, universe=3051,
                                             mode="demo", reconstructed_at=reconstructed_at, note=result["note"]))
        self.assertIn(day, d["days"])

    def test_premarket_missing_html_only_bad_paths_and_preview_sandbox(self):
        day = "2026-12-10"
        expected = {"day": day, "available": False, "html_available": False, "engines": {"A": [], "B": []}, "scenarios": []}
        self.assertEqual(self.payload(f"/api/premarket?day={day}"), expected)
        self.assertEqual(self.payload("/api/premarket")["day"], self.app.dashboard()["today"])
        self.assert_status(f"/preview/premarket/{day}", 404)
        self.brief_files(day, html="<!doctype html><h1>Standalone brief</h1>")
        expected["html_available"] = True
        self.assertEqual(self.payload(f"/api/premarket?day={day}"), expected)
        with self.request(f"/preview/premarket/{day}") as response:
            self.assertEqual(response.headers["Content-Type"], "text/html; charset=utf-8")
            csp = response.headers["Content-Security-Policy"]
            self.assertTrue(csp.endswith("; sandbox"))
            self.assertIn("default-src 'none'", csp)
            self.assertIn(b"Standalone brief", response.read())
        self.assert_status("/preview/premarket/2026-02-30", 400)
        self.assert_status("/preview/premarket/2026-12-10/extra", 404)
        self.assert_status("/preview/premarket/%2e%2e%2fconfig.live.json", 404)
        for bad_day in ("2026-02-30", "20261210", "%2e%2e%2fconfig.live.json"):
            self.assert_status(f"/api/premarket?day={bad_day}", 400)
        outside_html = self.root / "private.html"
        outside_html.write_text("PRIVATE")
        folder = self.root / "reports"
        (folder / "premarket-brief-2026-12-11.html").symlink_to(outside_html)
        (folder / "premarket-brief-2026-12-11.json").symlink_to(self.root / "config.live.json")
        escaped = self.payload("/api/premarket?day=2026-12-11")
        self.assertFalse(escaped["available"] or escaped["html_available"])
        self.assertNotIn("2026-12-11", self.payload("/api/dashboard")["days"])
        self.assert_status("/preview/premarket/2026-12-11", 404)

    def test_dashboard_date_union_deduplicates_and_caps(self):
        self.save(day="2026-12-01")
        self.store.save_scan("2026-12-02", {}, "2026-12-02T09:30:01+08:00")
        self.brief_files("2026-12-02", brief={})  # Duplicate with scans.
        self.brief_files("2026-12-04", brief={})
        self.brief_files("2026-02-30", brief={})
        self.brief_files("2026-12-05", html="<!doctype html><p>HTML only</p>")
        with self.store.db:
            self.store.db.execute("INSERT INTO official_notice_days VALUES (?,0)", ("2026-12-03",))
        result = self.payload("/api/dashboard?day=2026-12-01")
        self.assertEqual(result["days"], [f"2026-12-0{d}" for d in (4,3,2,1)])
        with self.store.db:
            self.store.db.executemany("INSERT INTO official_notice_days VALUES (?,0)",
                                     [((date(2026,7,6)+timedelta(days=i)).isoformat(),) for i in range(130)])
        dates = self.payload("/api/dashboard")["days"]
        self.assertEqual(len(dates), 120)
        self.assertEqual(dates, sorted(set(dates), reverse=True))

    def test_notice_state_has_independent_s3_reset_with_legacy_fallback(self):
        day = "2026-12-10"
        for code, fields in (("600001.SH", {"s3_reset_day": "2026-12-01"}),
                             ("600002.SH", {"s3_reset_day": ""}), ("600003.SH", {})):
            self.store.save_anomaly_state(dict(code=code, sev_reset_day=day, **fields))
        result = self.payload(f"/api/notices?day={day}")
        self.assertEqual({s["code"]: s["s3_reset_day"] for s in result["states"]}, {
            "600001.SH": "2026-12-01", "600002.SH": "", "600003.SH": day})
        with self.request("/app.js") as response:
            script = response.read().decode("utf-8")
        self.assertIn("'ord_reset_day','sev_reset_day','s1_reset_day','s3_reset_day'", script)
        self.assertIn("'S2 清零日','S1 清零日','S3 清零日'", script)

    def test_official_notices_reconciliation_and_state_sorting(self):
        day = "2026-12-10"
        secret = {"private_raw_payload": "VENDOR_SECRET"}
        notice = dict(secret, day=day, code="600001.SH", rule="A1+", name="测试证券", start="2026-12-08", end=day,
                      pct=20.5, source="上交所 https://vendor.test/notices", excerpt="邮箱 private@example.test")
        catch_all = dict(notice, code="600003.SH", rule="S4")
        self.store.save_official_notices([notice, catch_all])
        with self.store.db:
            self.store.db.executemany("INSERT INTO official_notice_days VALUES (?,?)", [(day,2), ("2026-12-09",0)])
        dates = [["2026-12-09", "2026-12-07"]] * 4
        for code, plus, minus, reset in (("600004.SH", 3, 0, "2026-12-03"), ("000004.SZ", 0, 4, "2026-12-01"),
                                        ("600002.SH", 0, 3, "2026-12-08"), ("600001.SH", 3, 0, "2026-12-08"),
                                        ("000005.SZ", 2, 1, "2026-12-11")):
            self.store.save_anomaly_state(dict(secret, code=code, a1_plus_days=dates[:plus], a1_minus_days=dates[:minus],
                                               ord_reset_day=reset, sev_reset_day=None, s1_reset_day=None))
        self.store.job(day, "official_reconcile", dict(secret, status="ready", notices=2, states=5, comparison_source="09:35 intraday",
            comparison=dict(secret, tp=1, fn=51, fp=1, missing=[["600001.SH", "A1+"]] * 51, extra=[["600004.SH", "A2"]],
                            catch_all_notices=[catch_all])))
        result = self.payload(f"/api/notices?day={day}")
        self.assertEqual(result["status"], dict(synced_days=2, latest_date=day, day_synced=True, day_notice_count=2,
                                               total_states=5, s1_watch_count=4))
        self.assertTrue(result["database_available"])
        self.assertEqual(result["synced_recent_days"], [dict(day=day, notice_count=2), dict(day="2026-12-09", notice_count=0)])
        self.assertEqual(result["notices"][0], dict(day=day, code="600001.SH", rule="A1+", name="测试证券",
                         start="2026-12-08", end=day, pct=20.5, source="上交所 [数据源地址]", excerpt="邮箱 [邮箱已隐藏]"))
        self.assertEqual([s["code"] for s in result["states"]], ["000004.SZ", "600001.SH", "600002.SH", "600004.SH", "000005.SZ"])
        self.assertEqual([s["s1_level"] for s in result["states"]], ["critical", "watch", "watch", "watch", "normal"])
        self.assertEqual(result["states"][0]["a1_minus_days"], dates)
        filtered = self.payload(f"/api/notices?day={day}&q=.sh&watch_only=1")
        self.assertEqual(filtered["status"], result["status"])
        self.assertEqual([s["code"] for s in filtered["states"]], ["600001.SH", "600002.SH", "600004.SH"])
        self.assertEqual(len(self.payload(f"/api/notices?day={day}&watch_only=1")["states"]), 4)
        self.assertEqual(result["reconcile"]["notices"], 2)
        self.assertEqual(result["reconcile"]["states"], 5)
        self.assertEqual(result["reconcile"]["comparison_source"], "09:35 intraday")
        comp = result["reconcile"]["comparison"]
        self.assertEqual((comp["tp"], comp["fn"], comp["fp"], len(comp["missing"])), (1, 51, 1, 50))
        self.assertEqual(comp["extra"], [["600004.SH", "A2"]])
        self.assertEqual(set(comp["catch_all_notices"][0]), {"day", "code", "rule", "name", "source", "excerpt"})
        self.assert_no_raw_data(result)
        dashboard = self.payload(f"/api/dashboard?day={day}")
        self.assertEqual(dashboard["official_notice_status"], dict(synced_days=2, latest_date=day, states=5, s1_watch_count=4))
        self.assertEqual(dashboard["jobs"]["official_reconcile"], result["reconcile"])
        self.assert_no_raw_data(dashboard)
        synced_empty = self.payload("/api/notices?day=2026-12-09")
        self.assertTrue(synced_empty["status"]["day_synced"])
        self.assertEqual(synced_empty["status"]["day_notice_count"], 0)
        self.assertEqual(synced_empty["notices"], [])
        self.assertIsNone(synced_empty["reconcile"])
        self.assert_status("/api/notices?day=2026-02-30", 400)

    def test_notice_caps_apply_after_filtering_without_changing_totals(self):
        latest = date(2026, 12, 10)
        with self.store.db:
            self.store.db.executemany("INSERT INTO official_notice_days VALUES (?,0)",
                                     [((latest-timedelta(days=i)).isoformat(),) for i in range(31)])
            self.store.db.executemany("INSERT INTO anomaly_states VALUES (?,?)",
                                      [(f"{600000+i}.SH", "{}") for i in range(501)])
        result = self.payload("/api/notices?day=2026-11-10")
        self.assertEqual(len(result["synced_recent_days"]), 30)
        self.assertEqual(result["synced_recent_days"][0]["day"], latest.isoformat())
        self.assertTrue(result["status"]["day_synced"])
        self.assertEqual(result["status"]["synced_days"], 31)
        self.assertEqual(result["status"]["total_states"], 501)
        self.assertEqual(len(result["states"]), 500)
        tail = self.payload("/api/notices?day=2026-11-10&q=600500.sh")
        self.assertEqual([s["code"] for s in tail["states"]], ["600500.SH"])

    def test_notices_degrades_without_optional_tables(self):
        with self.store.db:
            for name in ("official_notices", "official_notice_days", "anomaly_states", "jobs"):
                self.store.db.execute(f"DROP TABLE {name}")
        result = self.payload("/api/notices")
        self.assertEqual(result["day"], self.app.dashboard()["today"])
        self.assertTrue(result["database_available"])
        self.assertEqual(result["status"], dict(synced_days=0, latest_date=None, day_synced=False, day_notice_count=None,
                                               total_states=0, s1_watch_count=0))
        self.assertEqual(result["synced_recent_days"], [])
        self.assertEqual(result["states"], [])
        self.assertIsNone(result["reconcile"])
        self.assertEqual(self.payload("/api/dashboard")["official_notice_status"],
                         dict(synced_days=0, latest_date=None, states=0, s1_watch_count=0))
        absent = Dashboard(self.root / "missing")
        self.assertFalse(absent.notices()["database_available"])
        self.assertFalse(absent.db_path.parent.exists())

    def test_candidate_bounds_context_pools_and_exclusions_whitelisted(self):
        day = "2026-12-01"
        raw = self.save(day=day)
        secret = {"private_raw_payload": "VENDOR_SECRET"}
        catalyst = dict(secret, title="测试催化", source="厂商 https://vendor.test/private", published_at=day,
                        strength=0.8, url="https://vendor.test/private", token="PRIVATE_TOKEN")
        item = dict(secret, code="600001.SH", name="测试证券", primary_rule="S1+", upper_limit=11, lower_limit=9,
                    quote=dict(secret, price=10.5, pre_close=10, high=11, low=10, open=10.3, timestamp=day),
                    features=dict(secret, gain_pct=5.0, turnover_pct=0.0, at_limit=False, ma5_ma10=1.2,
                                  amount_ratio_0933=1.3, catalysts=[catalyst]*11, flow=secret),
                    chains=["产业链"]*9, binding_prices={"upper": dict(secret, rule="S1+", safe_price=10.99),
                    "lower": dict(secret, rule="S2-", safe_price=9.01), "unknown": secret},
                    events=[dict(secret, rule="S1+", max_safe_gain_pct=9.9, a1_start="2026-11-30"),
                            dict(rule="A2", today_turnover_pct=11.5)])
        raw.update(rules_version="2026-07-06", coverage=0.91, environment="production", engines={"A": [item], "B": []},
                   excluded={"omit1": "非10%涨跌幅限制", "omit2": "非10%涨跌幅限制", "omit3": "缺少历史", "omit4": secret},
                   observed_pools=dict(secret, limit_up=["600010.SH"]*31, broken_limit=["600020.SH"], source="有效行情"))
        saved = self.store.save_report(raw, "frozen_0935")
        for report in (self.payload(f"/api/reports/{saved['id']}"), self.payload(f"/api/dashboard?day={day}")["report"]):
            self.assert_no_raw_data(report)
            self.assertEqual(report["coverage"], 0.91)
            self.assertEqual(report["environment"], "production")
            self.assertEqual(report["excluded_total"], 4)
            self.assertEqual(list(report["excluded_summary"].items()), [("非10%涨跌幅限制",2), ("缺少历史",1)])
            self.assertNotIn("omit1", json.dumps(report))
            self.assertEqual(report["observed_pools"], dict(limit_up_count=31, broken_limit_count=1, limit_up=["600010.SH"]*30,
                                                           broken_limit=["600020.SH"], source="有效行情"))
            candidate = report["engines"]["A"][0]
            self.assertEqual(candidate["quote"], dict(price=10.5, pre_close=10, upper_limit=11, lower_limit=9, high=11, low=10, open=10.3, timestamp=day))
            self.assertEqual(candidate["chains"], ["产业链"]*8)
            self.assertEqual(set(candidate["binding_prices"]), {"upper", "lower"})
            self.assertEqual(candidate["binding_prices"]["upper"]["max_safe_gain_pct"], 9.9)
            self.assertAlmostEqual(candidate["binding_prices"]["lower"]["max_safe_gain_pct"], -9.9)
            self.assertEqual(candidate["features"]["turnover_pct"], 0.0)
            self.assertIs(candidate["features"]["at_limit"], False)
            self.assertEqual(candidate["features"]["ma5_ma10"], 1.2)
            self.assertEqual(candidate["features"]["amount_ratio_0933"], 1.3)
            self.assertEqual(len(candidate["features"]["catalysts"]), 10)
            self.assertEqual(set(candidate["features"]["catalysts"][0]), {"title", "source", "published_at", "strength"})
            self.assertEqual(candidate["events"][0]["a1_start"], "2026-11-30")
            self.assertEqual(candidate["events"][1]["today_turnover_pct"], 11.5)

    def test_legacy_scored_candidate_stays_available(self):
        raw = self.save()
        raw["engines"]["A"] = [{"code": "300001.SZ", "name": "旧版候选", "market": "CHINEXT", "score": 82.5,
                               "confidence": 0.9, "breakdown": {"活动度": {"points": 8, "maximum": 10, "coverage": 0.9,
                                                                          "private_raw_payload": "VENDOR_SECRET"}}}]
        saved = self.store.save_report(raw, "manual")
        for view in (self.payload(f"/api/reports/{saved['id']}"), self.payload("/api/dashboard?day=2026-12-01")["report"]):
            self.assertIsNone(view["rules_version"])
            c = view["engines"]["A"][0]
            self.assertEqual(c["score"], 82.5)
            self.assertEqual(c["market"], "CHINEXT")
            self.assertNotIn("primary_rule", c)
            self.assertEqual(c["breakdown"], {"活动度": {"points": 8, "maximum": 10, "coverage": 0.9}})
            self.assert_no_raw_data(view)


    def test_mail_status_counts_approval_and_deliveries_without_secrets(self):
        day = '2026-12-01'
        rid = self.save()['id']
        at = day+'T09:36:00+08:00'
        folder = '/Users/example/private preview'
        fingerprint = 'PRIVATE_FINGERPRINT'
        preview = dict(report_id=rid, created_at=at, fingerprint=fingerprint, folder=folder)
        self.store.cache_set('last_preview', preview)
        self.store.job(day,'mail_attempted',dict(status='preview_only',reason='正式邮件未启用 /Users/example/log.txt',
                                                A='sent', B='uncertain', private_raw_payload='VENDOR_SECRET'))
        with self.store.db:
            self.store.db.executemany('INSERT INTO approvals VALUES (?,?)',[(fingerprint,at),('older',day+'T09:00:00+08:00')])
            self.store.db.executemany('INSERT INTO deliveries VALUES (?,?,?,?,?,?)', [
                (day,'B','SECRET_TARGET',rid,'uncertain',at), (day,'A','PRIVATE_TARGET',rid,'sent',at),
                (day,'A','older-target',rid,'sending',day+'T09:35:00+08:00'),
                ('2026-12-02','A','other-day-target',rid,'sent',at),
            ])
        self.config['email']['enabled'] = True
        (self.root / 'config.live.json').write_text(json.dumps(self.config))
        d = self.payload(f'/api/dashboard?day={day}')
        m = d['mail_status']
        self.assertTrue(m['email_enabled'])
        self.assertEqual(m['approval_count'],2)
        self.assertEqual(m['latest_approved_at'],at)
        self.assertEqual((m['last_preview_report_id'],m['last_preview_at'],m['last_preview_approved']), (rid,at,True))
        self.assertEqual(m['attempt'], d['jobs']['mail_attempted'])
        self.assertEqual(m['attempt'], dict(status='preview_only',reason='正式邮件未启用 [本地路径已隐藏]',A='sent',B='uncertain'))
        self.assertEqual([(n['engine'],n['status']) for n in m['deliveries']], [('A','sent'),('A','sending'),('B','uncertain')])
        self.assertEqual(set(m['deliveries'][0]), {'day','engine','report_id','status','updated_at'})
        self.assert_no_raw_data(d)
        for forbidden in (folder,fingerprint,'SECRET_TARGET','PRIVATE_TARGET','"target"','"folder"','"fingerprint"','/Users/example'):
            self.assertNotIn(forbidden,json.dumps(d))
        self.store.cache_set('last_preview', preview | dict(report_id='../../.env', fingerprint='does-not-match'))
        m = self.payload(f'/api/dashboard?day={day}')['mail_status']
        self.assertIsNone(m['last_preview_report_id'])
        self.assertIs(m['last_preview_approved'],False)
        with self.store.db:
            self.store.db.execute('DROP TABLE approvals')
        m = self.payload(f'/api/dashboard?day={day}')['mail_status']
        self.assertEqual(m['last_preview_at'],at)
        self.assertIsNone(m['last_preview_approved'])

    def test_mail_status_gracefully_degrades_without_optional_tables(self):
        with self.store.db:
            for table in ('approvals','cache','deliveries','jobs','reports'):
                self.store.db.execute(f'DROP TABLE {table}')
        result = self.payload('/api/dashboard?day=2026-12-01')
        self.assertEqual(result['mail_status'],dict(email_enabled=False,approval_count=0,latest_approved_at=None,
                         last_preview_report_id=None,last_preview_at=None,last_preview_approved=None,deliveries=[],attempt=None))
        self.assertEqual(self.payload('/api/reports'),[])
        self.assert_status('/api/reports/0000000000000000',404)

    def test_evaluations_take_latest_rows_and_only_aggregate_live_frozen(self):
        day = '2026-12-01'
        frozen = self.save(phase='frozen_0935')
        stat = dict(engine='A',band='S2+',environment='trending',samples=1,limit_hit_rate=1.0,
                    follow_success_rate=0.0,mean_highest_after_signal_pct=4.2,mean_drawdown_upper_pct=1.7)
        secret = dict(private_raw_payload='VENDOR_SECRET')
        row = dict(secret,engine='A',code='600001.SH',band='S2+',environment='trending',hit_limit=True,follow_success=False,
                   max_drawdown_lower_pct=0.5, max_drawdown_upper_pct=1.7, minutes_to_limit_lower=0,minutes_to_limit_upper=1)
        pending = dict(secret,engine='B',code='600002.SH',reason='缺结果 /Users/example/secret.json')
        self.save_evaluation(frozen,rows=[row | dict(hit_limit=False,band='old-revision')])
        self.save_evaluation(frozen,rows=[row,row | dict(hit_limit=False,follow_success=True)], pending=[pending],
                             summary=[dict(stat,**secret)],point_in_time_report_evaluated=False,real_backtest_verified=True,
                             source='供应商 https://vendor.test/raw',notes=['测试 private@example.test']*11,**secret)
        next_frozen = self.save(phase='frozen_0935',day='2026-12-02')
        self.save_evaluation(next_frozen, rows=[row | dict(hit_limit=False,follow_success=True)], point_in_time_report_evaluated=True)
        failed = self.save(phase='frozen_0935',day='2026-12-03')
        with self.store.db:
            self.store.db.execute('UPDATE reports SET payload=? WHERE id=?',(json.dumps(failed | {'status':'failed'}),failed['id']))
        pending_report = self.save(phase='frozen_0935',day='2026-12-04')
        self.save_evaluation(pending_report,rows=[row])
        self.save_evaluation(pending_report,mode='demo',rows=[row | {'band':'wrong-result'}])
        for mode, phase, provider in (('demo','frozen_0935','demo'), ('live','manual','gateway'),
                                      ('live','frozen_0935','replay:demo'),('live','synthetic_demo','demo')):
            self.save_evaluation(self.save(mode=mode,phase=phase,provider=provider), rows=[row | {'band':'excluded-group'}])
        self.write_archive('forward-statistics.json',dict(mode='live_forward_records_only',frozen_reports=999,summary=[]))
        data = self.payload('/api/evaluations?day='+day)
        stats = data['forward_stats']
        self.assertTrue(data['database_available'])
        self.assertEqual(stats['stats_source'],'database')
        self.assertEqual([stats[k] for k in ('frozen_reports','evaluated_reports','pending_reports','failed_reports','no_candidate_days')],
                         [4,2,2,1,3])
        self.assertEqual(stats['summary'], [dict(engine='A',band='S2+',environment='trending',samples=2,
                                                limit_hit_rate=0.5,follow_success_rate=0.5)])
        self.assertIs(stats['real_backtest_verified'],False)
        displayed = {e['report_id']:e for e in data['day_evaluations']}
        self.assertEqual(len(displayed),5)
        result = displayed[frozen['id']]
        self.assertEqual(result['created_at'],self.app.get_report(frozen['id'])['created_at'])
        self.assertFalse(result['synthetic'])
        self.assertIs(result['real_backtest_verified'],False)
        self.assertIs(result['point_in_time_report_evaluated'],False)
        self.assertEqual(result['summary'],[stat])
        self.assertEqual([(r['band'],r['hit_limit']) for r in result['rows']],[('S2+',True),('S2+',False)])
        self.assertEqual(result['pending'][0]['reason'],'缺结果 [本地路径已隐藏]')
        self.assertEqual(result['notes'],['测试 [邮箱已隐藏]']*10)
        self.assertEqual(result['source'],'供应商 [数据源地址]')
        self.assertEqual(sum(r['synthetic'] for r in displayed.values()),3)
        recent = data['recent']
        self.assertEqual(len(recent),7)
        latest = next(e for e in recent if e['report_id']==next_frozen['id'])
        self.assertEqual((latest['rows_count'],latest['pending_count'],latest['point_in_time_report_evaluated']),(1,0,True))
        newest_selected = next(e for e in recent if e['report_id']==frozen['id'])
        self.assertEqual((newest_selected['rows_count'],newest_selected['pending_count']),(2,1))
        self.assertNotIn('rows',newest_selected)
        self.assert_no_raw_data(data)
        self.assertNotIn('/Users/example',json.dumps(data))

    def test_evaluation_export_fallback_legacy_tables_and_symlinks(self):
        with self.store.db:
            self.store.db.execute('DROP TABLE evaluations')
        stats = dict(mode='live_forward_records_only',generated_at='2026-12-01T16:00:00+08:00',
                     frozen_reports=12,evaluated_reports=11,pending_reports=1,failed_reports=0,no_candidate_days=6,
                     real_backtest_verified=True,note='本地统计',private_raw_payload='VENDOR_SECRET',
                     summary=[dict(engine='A',band='80-90',environment='unknown',samples=4,limit_hit_rate=0.25,
                                   follow_success_rate=0.5,private_raw_payload='VENDOR_SECRET')])
        file = self.write_archive('forward-statistics.json',stats)
        result = self.payload('/api/evaluations')
        self.assertTrue(result['database_available'])
        self.assertEqual(result['day'], self.app.dashboard()['today'])
        self.assertEqual(result['forward_stats']['stats_source'],'file')
        self.assertEqual(result['forward_stats']['frozen_reports'],12)
        self.assertIs(result['forward_stats']['real_backtest_verified'],False)
        self.assertEqual(result['day_evaluations'],[])
        self.assertEqual(result['recent'],[])
        self.assert_no_raw_data(result)
        file.write_text(json.dumps(stats | {'mode':'demo'}))
        self.assertEqual(self.payload('/api/evaluations')['forward_stats']['stats_source'],'none')
        external = self.root / 'not-a-report.json'
        file.rename(external)
        external.write_text(json.dumps(stats))
        file.symlink_to(external)
        with self.store.db:
            self.store.db.execute('DROP TABLE reports')
        result = self.payload('/api/evaluations')
        self.assertEqual(result['forward_stats']['stats_source'],'none')
        self.assertEqual(result['day_evaluations'],[])
        self.assertEqual(result['recent'],[])
        self.assertFalse(Dashboard(self.root/'missing').evaluations()['database_available'])

    def test_evaluations_limit_details_but_preserve_recent_counts(self):
        day = '2026-12-01'
        for _ in range(31):
            saved = self.save()
            self.save_evaluation(saved, rows=[dict(code='600001.SH')]*201, pending=[dict(code='600002.SH')]*101)
        result = self.payload(f'/api/evaluations?day={day}')
        self.assertEqual((len(result['day_evaluations']),len(result['recent'])),(20,30))
        detail, recent = result['day_evaluations'][0], result['recent'][0]
        self.assertEqual(detail['report_id'],saved['id'])
        self.assertEqual((len(detail['rows']),len(detail['pending'])),(200,100))
        self.assertEqual((recent['rows_count'],recent['pending_count']),(201,101))

    def test_diagnostics_calendar_env_metadata_probe_and_credentials(self):
        env = self.root / '.env'
        env.write_text('TUSHARE_TOKEN=SECRET_DO_NOT_EXPOSE\nMAIL_TO=private@example.test\n')
        env.chmod(0o600)
        original_open, original_io_open = builtins.open, io.open

        def no_env(opener):
            def guarded(file, *args, **kwargs):
                if not isinstance(file,int) and Path(file).resolve()==env.resolve():
                    self.fail('workbench tried to open .env')
                return opener(file,*args,**kwargs)
            return guarded

        p = self.write_archive('provider_probe.json',dict(provider='rqsdk',status='ready',live_verified=True,package_installed=True,
            credentials_present=dict(username=True,license=False,raw='SECRET_DO_NOT_EXPOSE'),
            apis={'ready_api':'ready','missing_api':'unavailable','nested':{'private_raw_payload':'VENDOR_SECRET'},
                  **{f'api_{i}':'ready' for i in range(30)}},quota=dict(bytes_limit=1024,bytes_used=512,remaining_days=7,
                                            license_type='TRIAL',password='SECRET_DO_NOT_EXPOSE'),private_raw_payload='VENDOR_SECRET'))
        today = datetime.now(TZ).date()
        until = (today+timedelta(days=14)).isoformat()
        previous = (today-timedelta(days=1)).isoformat()
        self.config['calendar_file'] = 'local-calendar.json'
        config = self.root/'config.live.json'
        config.write_text(json.dumps(self.config))
        (self.root/'local-calendar.json').write_text('{}')
        flags = {'SMTP_PASSWORD':'SECRET_DO_NOT_EXPOSE','RQDATAC_USERNAME':'rq_user','RQDATAC_LICENSE':''}
        with patch('builtins.open',no_env(original_open)), patch('io.open',no_env(original_io_open)), \
                patch.dict(os.environ, flags, clear=True), patch('ashare_monitor.web.exchange_calendar',
                    return_value=dict(is_open=False,previous=previous,calendar_valid_until=until)) as cal:
            data = self.payload('/api/diagnostics?day=2026-12-01')
            cal.assert_called_once_with(today.isoformat(), (self.root/'local-calendar.json').resolve())
            self.assertEqual(data['day'],'2026-12-01')
            self.assertEqual(data['calendar'],dict(available=True,date=today.isoformat(),is_open=False,previous=previous,
                calendar_valid_until=until,days_remaining=14,warning=f'当前官方日历仅覆盖至 {until}；到期后未经核验不会猜测开市。'))
            self.assertEqual(data['env_file'],dict(present=True,mode_secure=True))
            self.assertEqual(data['process_credentials'],{key:bool(flags.get(key)) for key in CREDENTIAL_KEYS})
            self.assertTrue(all(type(v) is bool for v in data['process_credentials'].values()))
            env.chmod(0o644)
            cal.side_effect = DataError('do not expose underlying error or path')
            warning = self.payload('/api/diagnostics')
            self.assertEqual(warning['env_file'],dict(present=True,mode_secure=False))
            self.assertFalse(warning['calendar']['available'])
            self.assertIsNone(warning['calendar']['is_open'])
            self.assertNotIn('underlying error',warning['calendar']['warning'])
        probe = data['probe']
        self.assertEqual(probe['probed_at'],datetime.fromtimestamp(p.stat().st_mtime,TZ).isoformat(timespec='seconds'))
        self.assertEqual(probe['quota'],dict(bytes_limit=1024,bytes_used=512,remaining_days=7,license_type='TRIAL'))
        self.assertEqual(probe['credentials_present'],dict(username=True,license=False))
        self.assertEqual(len(probe['apis']),30)
        self.assertEqual(probe['apis']['missing_api'],'unavailable')
        self.assert_no_raw_data(data)
        env.unlink()
        self.assertEqual(self.payload('/api/diagnostics')['env_file'],dict(present=False,mode_secure=None))

    def test_diagnostics_exact_then_latest_then_current_and_safe_file_boundaries(self):
        day = '2026-12-01'
        history = dict(day=day,checked_at=day+'T08:20:00+08:00',target_stocks=10,complete_history=2,
                       all_market_history_complete=False,missing_previous_minutes=5,missing_daily_history=4,
                       note='示例 /Users/example/private.json',stocks=[{'private_raw_payload':'VENDOR_SECRET'}],
                       report='/Users/example/private-report.json')
        audit = dict(target_day=day,checked_at=day+'T08:05:00+08:00',total=12,official_listing_count=10,
                     vendor_listing_pending_exchange=2,kpl_matched=9,kpl_match_rate=.75,timestamped_quotes=8,
                     market_counts={'MAIN':8,'STAR':2,'BSE':'2','CHINEXT':False,'private_raw_payload':'VENDOR_SECRET'},
                     unresolved_quote_codes=['not-for-output'],kpl_missing_codes=['not-for-output','also-not'],
                     errors=[{'private_raw_payload':'VENDOR_SECRET'}],stocks=[{'private_raw_payload':'VENDOR_SECRET'}])
        exact_h = self.write_archive(f'history-coverage-{day}.json',history)
        exact_a = self.write_archive(f'universe-audit-{day}.json',audit)
        latest_h = self.write_archive('history-coverage-2026-12-02.json',history | dict(day='2026-12-02',target_stocks=20))
        latest_a = self.write_archive('universe-audit-2026-12-02.json',audit | dict(target_day='2026-12-02',total=25))
        self.write_archive('history-coverage-2026-12-04.json',[])
        self.write_archive('universe-audit-2026-02-30.json',audit | dict(total=999))
        self.write_archive('current-history-coverage.json',history | dict(day='2026-11-30',target_stocks=30))
        data = self.payload(f'/api/diagnostics?day={day}')
        h,u = data['history_coverage'],data['universe_audit']
        self.assertTrue(h['available'] and h['exact_day'] and u['available'] and u['exact_day'])
        self.assertEqual((h['target_stocks'],h['complete_history'],u['total'],u['kpl_matched']),(10,2,12,9))
        self.assertEqual(u['market_counts'],dict(MAIN=8,STAR=2))
        self.assertEqual((u['unresolved_quote_count'],u['kpl_missing_count'],u['error_count']),(1,2,1))
        self.assertEqual(h['note'],'示例 [本地路径已隐藏]')
        self.assert_no_raw_data(data)
        for key in ('stocks','report','errors','unresolved_quote_codes','kpl_missing_codes'):
            self.assertNotIn(key,h)
            self.assertNotIn(key,u)
        self.assertNotIn('/Users/example',json.dumps(data))
        for file in (exact_h,exact_a):
            outside = self.root/file.name
            file.rename(outside)
            file.symlink_to(outside)
        fallback = self.payload(f'/api/diagnostics?day={day}')
        self.assertFalse(fallback['history_coverage']['exact_day'] or fallback['universe_audit']['exact_day'])
        self.assertEqual((fallback['history_coverage']['day'],fallback['history_coverage']['target_stocks']),('2026-12-02',20))
        self.assertEqual((fallback['universe_audit']['target_day'],fallback['universe_audit']['total']),('2026-12-02',25))
        latest_h.unlink()
        latest_a.unlink()
        fallback = self.payload('/api/diagnostics?day=2026-11-30')
        self.assertEqual(fallback['history_coverage']['target_stocks'],30)
        self.assertFalse(fallback['history_coverage']['exact_day'])
        self.assertEqual(fallback['universe_audit'],dict(available=False,exact_day=False))
        self.assertEqual(fallback['probe'],dict(available=False))


    def test_diagnostics_never_reads_env_aliases(self):
        env = self.root / '.env'
        env.write_text('{"private_raw_payload":"SECRET_DO_NOT_EXPOSE","status":"ready"}')
        # The configured reports directory can be the runtime root itself.
        config = self.root / 'config.live.json'
        config.write_text(json.dumps(self.config | dict(reports_dir='.', calendar_file='calendar.json')))
        for name in ('calendar.json','provider_probe.json','history-coverage-2026-12-01.json',
                     'universe-audit-2026-12-01.json','forward-statistics.json'):
            (self.root/name).symlink_to(env)
        with patch('ashare_monitor.web.exchange_calendar') as cal:
            app = Dashboard(self.root)
            diag = app.diagnostics('2026-12-01')
            cal.assert_not_called()
        self.assertTrue(diag['env_file']['present'])
        for panel in ('calendar','probe','history_coverage','universe_audit'):
            self.assertFalse(diag[panel]['available'])
        self.assertEqual(app.evaluations()['forward_stats']['stats_source'],'none')
        self.assert_no_raw_data(diag)

    def test_dashboard_derives_opening_stream_and_cadence_from_rqsdk_snapshots(self):
        day = '2026-12-11'
        store = Store(self.root / 'data')
        try:
            times = [f'{day}T09:30:01+08:00', f'{day}T09:30:16+08:00', f'{day}T09:30:31+08:00']
            for ts in times:
                store.snapshot({'mode': 'live', 'asof': ts, 'stocks': []}, 'rqsdk', ts)
        finally:
            store.close()
        data = self.payload(f'/api/dashboard?day={day}')
        self.assertEqual(data['scan_source'], 'snapshots')
        self.assertEqual(len(data['scans']), 3)
        self.assertEqual([s['interval'] for s in data['scans']], [None, 15.0, 15.0])
        self.assertIn('opening_stream', data['jobs'])
        self.assertEqual(data['jobs']['opening_stream']['snapshot_count'], 3)
        self.assertTrue(data['jobs']['opening_stream']['started_at'].startswith(f'{day}T09:30:01'))
        self.assertIn(day, data['days'])


def test_read_only_live_wal(tmp_path):
    folder = tmp_path / 'data'
    folder.mkdir()
    path = folder / 'monitor.sqlite3'
    writer = sqlite3.connect(path)
    try:
        writer.execute('PRAGMA journal_mode=WAL')
        writer.execute('PRAGMA wal_autocheckpoint=0')
        writer.execute('CREATE TABLE live_sample(value INTEGER)')
        writer.execute('INSERT INTO live_sample VALUES(42)')
        writer.commit()
        files = list(folder.iterdir())
        assert {p.suffix for p in files} == {'.sqlite3', '.sqlite3-shm', '.sqlite3-wal'}
        for file in files:
            file.chmod(0o400)
        folder.chmod(0o500)
        with Dashboard(tmp_path).connection() as reader:
            assert reader.execute('SELECT value FROM live_sample').fetchone()[0] == 42
            assert reader.execute('PRAGMA query_only').fetchone()[0] == 1
    finally:
        folder.chmod(0o700)
        for file in folder.iterdir():
            file.chmod(0o600)
        writer.close()


if __name__ == "__main__":
    unittest.main()


def test_snapshot_atomic_readers_and_readonly_mount(tmp_path):
    folder = tmp_path/'data'
    store = Store(folder)
    app = Dashboard(tmp_path)
    snapshot = folder/'monitor.readonly.sqlite3'
    try:
        store.cache_set('sample', 1)
        inode = snapshot.stat().st_ino
        with app.connection() as first:
            query = "SELECT payload FROM cache WHERE key='sample'"
            assert first.execute('PRAGMA database_list').fetchone()[2] == str(snapshot.resolve())
            assert first.execute(query).fetchone()[0] == '1'
            store.cache_set('sample', 2)
            assert snapshot.stat().st_ino != inode
            assert first.execute(query).fetchone()[0] == '1'
            with app.connection() as second:
                assert second.execute(query).fetchone()[0] == '2'
        assert not list(folder.glob('monitor.readonly.sqlite3-*'))
        snapshot.unlink()
        with patch('os.statvfs') as stat:
            stat.return_value.f_flag = os.ST_RDONLY
            with app.connection() as db:
                assert db is None
        with patch('sqlite3.connect', wraps=sqlite3.connect) as connect, app.connection() as db:
            assert 'immutable' not in connect.call_args.args[0]
            assert db.execute(query).fetchone()[0] == '2'
    finally:
        store.close()


def test_radar_selected_rule_survives_async_chart():
    import subprocess
    script = Path(__file__).resolve().parents[1]/'ashare_monitor/web_static/live.js'
    # Run the actual render and fetch handlers with an offline DOM and deferred chart.
    setup = """
const assert=require('node:assert/strict'), nodes={};
const window={addEventListener(){}}, localStorage={getItem(){},setItem(){}};
const setInterval=()=>{}, ResizeObserver=class{observe(){}};
const document={documentElement:{classList:{toggle(){}}},querySelectorAll:()=>[],addEventListener(){},
  getElementById:id=>nodes[id]??={children:[],value:'',clientWidth:400,clientHeight:200,classList:{toggle(){}}}};
let respond;
const fetch=()=>new Promise(resolve=>respond=resolve);
"""
    checks = """
data={day:'2026-12-14'};
const base={code:'600000.XSHG',name:'样例',trigger_price:10,rule_label:'复牌',s1_count:3,
  start_day:'2026-12-10',end_day:data.day,window_days:3,window_limit:10,limit_up_triggers:true};
const other={...base,rule_label:'临近百分百',deviation_pct:68.4,trigger_price:12,start_day:'2026-12-11'};
board={is_demo:true,anomaly_radar:{by_code:{[base.code]:base},today_severe:[base],
  tomorrow_severe:[{...base,tomorrow_limit_up_triggers:true,tomorrow_rule:'S3+',tomorrow_window_days:19,
    tomorrow_trigger_price:11,tomorrow_start_day:'2026-12-01'}],
  multi_anomaly:{resumption_10d:[base],s1_multi:[base],near_s2:[other]}}};
group=7;
classic();
assert.match($('quotes').innerHTML,/今日将触.*明日将触/);
radarTab=1;
classic();
assert.equal(visible.length,1);
assert.match($('quotes').innerHTML,/复牌10日.*10日3次.*10日偏离68%/);
$('quotes').onclick({target:{closest:s=>s==='button'?null:{dataset:{index:0,tier:2}}}});
respond({ok:true,json:()=>({code:base.code,anomaly:base,minute:{source:'mock',points:[{t:'10:00',price:10}]},
  kline:{source:'mock',bars:[{date:data.day,open:10,high:11,low:9,close:10}]}})});
setImmediate(()=>{
  assert.match($('risk').innerHTML,/临近百分百/);
  for(const id of ['intraday','candles'])assert.match($(id).innerHTML,/异动 12.00/);
  assert.match($('candles').innerHTML,/12-11起/);
  radarTab=0;
  classic();
  $('quotes').onclick({target:{closest:s=>s==='button'?null:{dataset:{index:0,tier:1}}}});
  assert.match($('risk').innerHTML,/明日推演 · S3/);
  for(const id of ['intraday','candles'])assert.match($(id).innerHTML,/明日推演 11.00/);
  assert.match($('candles').innerHTML,/30日窗.*12-01起/);
  radarTab=3;
  board.anomaly_radar.key_monitoring=[{code:base.code,status:'监管中'}];
  classic();
  assert.ok($('risk').hidden);
  assert.doesNotMatch($('candles').innerHTML,/日窗|异动 10.00/);
});
"""
    subprocess.run(['node'], input=setup+script.read_text().rstrip().removesuffix('refresh();')+checks,
                   text=True, check=True, timeout=10)
