"""The local UI must remain read-only, distinguish missing data, and hide secrets."""
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, build_opener, ProxyHandler

from ashare_monitor.storage import Store
from ashare_monitor.web import Dashboard, make_server, redact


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
        self.app._service = {"state": "unknown", "pid": None}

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

    def test_no_configuration_secrets_in_api(self):
        self.save()
        payload = json.dumps(self.app.dashboard("2026-12-01"))
        for secret in ("SECRET_DO_NOT_EXPOSE", "PRIVATE_TOKEN", "private@example.test", "top-secret"):
            self.assertNotIn(secret, payload)
        self.assertNotIn("to", self.app.settings())
        self.assertTrue(self.app.settings()["read_only"])

    def test_database_connection_cannot_write(self):
        with self.app.connection() as db:
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("DELETE FROM reports")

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

    def assert_status(self, path, status, **kwargs):
        with self.assertRaises(HTTPError) as error:
            self.request(path, **kwargs)
        self.assertEqual(error.exception.code, status)

    def test_assets_and_api_resolve(self):
        for path in ("/", "/app.js", "/styles.css", "/icons.svg", "/api/dashboard", "/api/reports", "/api/logs"):
            with self.request(path) as response:
                self.assertEqual(response.status, 200)
                self.assertTrue(response.read())
                self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")

    def test_rejects_writes_cross_site_and_bad_hosts(self):
        self.assert_status("/api/dashboard",405,method="POST",data=b"{}")
        self.assert_status("/api/dashboard",403,headers={"Host":"attacker.invalid"})
        self.assert_status("/api/dashboard",403,headers={"Sec-Fetch-Site":"cross-site"})

    def test_external_link_can_open_landing_but_not_read_api(self):
        headers = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}
        with self.request("/", headers=headers) as response:
            self.assertEqual(response.status, 200)
        self.assert_status("/api/dashboard", 403, headers=headers)
        self.assert_status("/", 403, headers=dict(headers, Host="attacker.invalid"))

    def test_paths_and_invalid_dates(self):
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


if __name__ == "__main__":
    unittest.main()
