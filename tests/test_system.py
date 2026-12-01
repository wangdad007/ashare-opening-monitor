import copy
import json
import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch
from ashare_monitor.common import DataError, at, iso, load_config, stamp, trade_day
from ashare_monitor.engine import (A_WEIGHTS, B_WEIGHTS, complete_bars, features, relation,
                                   rated, run_engines, score_a)
from ashare_monitor.evaluation import evaluate
from ashare_monitor.mail import approve, approval_fingerprint, preview, render, send
from ashare_monitor.providers.demo import DEMO_DAY, PREVIOUS, demo_snapshot, demo_outcomes
from ashare_monitor.providers.http import JsonClient
from ashare_monitor.providers.tushare import TushareProvider
from ashare_monitor.scheduler import freeze
from ashare_monitor.storage import Store

ROOT = Path(__file__).resolve().parent.parent


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.cfg = load_config(str(ROOT/"config.json"))
        self.cfg["data_dir"] = self.temp.name+"/data"
        self.cfg["reports_dir"] = self.temp.name+"/reports"
        self.store = Store(self.cfg["data_dir"])
        self.snapshot = demo_snapshot()
        self.cutoff = stamp(self.snapshot["asof"])
    def tearDown(self):
        self.store.close()
        self.temp.cleanup()
    def run_report(self):
        return self.store.save_report(run_engines(self.snapshot,self.cutoff,self.cfg))
    def feat(self, index=0, cutoff=None):
        return features(self.snapshot["stocks"][index], DEMO_DAY, PREVIOUS, cutoff or self.cutoff)


class Indicators(Base):
    def test_exact_same_window(self):
        f = self.feat()
        self.assertAlmostEqual(f["volume_ratio_0933"],3.8,places=5)
        expected = sum(x["volume"] for x in self.snapshot["stocks"][0]["minutes"] if x["start"][:10]==DEMO_DAY and x["start"][11:16] in ("09:30","09:31","09:32"))
        self.assertEqual(f["current_volume_0933"],expected)
    def test_0933_bar_not_used_before_0934(self):
        f = self.feat(cutoff=at(DEMO_DAY,"09:33:00"))
        self.assertIsNotNone(f["volume_ratio_0933"])
        self.assertIsNone(f["minute_0933_ratio"])
    def test_0933_bar_available_after_completion(self):
        self.assertAlmostEqual(self.feat(cutoff=at(DEMO_DAY,"09:34:00"))["minute_0933_ratio"],3.8,places=5)
    def test_partial_bar_ignored(self):
        stock = self.snapshot["stocks"][0]
        stock["minutes"][-3]["end"] = iso(at(DEMO_DAY,"09:36:00"))
        self.assertIsNone(self.feat()["volume_ratio_0933"])
    def test_missing_one_minute_never_sum_partial_window(self):
        stock = self.snapshot["stocks"][0]
        stock["minutes"] = [x for x in stock["minutes"] if x["start"] != iso(at(PREVIOUS,"09:31:00"))]
        self.assertIsNone(self.feat()["volume_ratio_0933"])
    def test_zero_previous_volume_no_infinite_ratio(self):
        for b in self.snapshot["stocks"][0]["minutes"]:
            if b["start"][:10] == PREVIOUS:
                b["volume"] = 0
        self.assertIsNone(self.feat()["volume_ratio_0933"])
    def test_previous_trading_day_not_previous_calendar_day(self):
        monday = "2026-11-30"
        for stock in self.snapshot["stocks"]:
            for b in stock["minutes"]:
                for key in ("start","end","available_at"):
                    b[key] = b[key].replace(DEMO_DAY,monday).replace(PREVIOUS,DEMO_DAY)
            for key in ("timestamp","available_at"):
                stock["quote"][key] = stock["quote"][key].replace(DEMO_DAY,monday)
            stock["fund_flow"] = None
        self.snapshot["asof"] = iso(at(monday,"09:35:00"))
        self.snapshot["calendar"] = [{"date":monday,"is_open":True,"previous":DEMO_DAY}]
        report = run_engines(self.snapshot,stamp(self.snapshot["asof"]),self.cfg)
        self.assertEqual(report["previous_trade_day"],DEMO_DAY)
        self.assertTrue(report["engines"]["A"])
    def test_duplicate_bar_rejected(self):
        stock=self.snapshot["stocks"][0]
        stock["minutes"].append(copy.deepcopy(stock["minutes"][-1]))
        with self.assertRaises(DataError): self.feat()
    def test_no_current_daily_bar_leak(self):
        before = self.feat()["ma5_ma10"]
        self.snapshot["stocks"][0]["daily"].append({"date":DEMO_DAY,"volume":99999999999,"available_at":iso(at(DEMO_DAY,"09:30:00"))})
        self.assertEqual(before,self.feat()["ma5_ma10"])
    def test_future_disclosure_excluded(self):
        stock=self.snapshot["stocks"][0]
        stock["fundamentals"]["published_at"]=iso(at(DEMO_DAY,"15:00:00"))
        self.assertFalse(self.feat()["fundamentals"])
    def test_future_news_not_used(self):
        stock=self.snapshot["stocks"][0]
        stock["catalysts"][0]["published_at"]=iso(at(DEMO_DAY,"10:00:00"))
        self.assertFalse(self.feat()["catalysts"])
    def test_undocumented_catalyst_excluded(self):
        self.snapshot["stocks"][0]["catalysts"][0].pop("url")
        self.assertFalse(self.feat()["catalysts"])
    def test_stale_fund_flow_is_missing(self):
        self.snapshot["stocks"][0]["fund_flow"]["timestamp"] = iso(at(PREVIOUS,"09:35:00"))
        self.assertIsNone(self.feat()["flow"])
    def test_unknown_fund_kind_not_exchange_flow(self):
        self.snapshot["stocks"][0]["fund_flow"]["kind"]="exchange_official_fake"
        self.assertIsNone(self.feat()["flow"])


class Engines(Base):
    def test_demo_both_engines_nonempty(self):
        r=self.run_report()
        self.assertTrue(r["engines"]["A"])
        self.assertTrue(r["engines"]["B"])
    def test_exclusion_rules(self):
        r=self.run_report()
        codes={x["code"] for v in r["engines"].values() for x in v}
        for i in (5,9,11,12,13,14):
            self.assertNotIn(self.snapshot["stocks"][i]["code"],codes)
    def test_no_limit_up_followers(self):
        for x in self.run_report()["engines"]["B"]:
            self.assertFalse(x["features"]["at_limit"])
            self.assertLessEqual(x["features"]["gain_pct"],self.cfg["b_max_gain_pct"])
    def test_weights_exactly_100(self):
        self.assertEqual(sum(A_WEIGHTS.values()),100)
        self.assertEqual(sum(B_WEIGHTS.values()),100)
    def test_missing_data_zero_points_and_lower_confidence(self):
        baseline=self.run_report()["engines"]["A"][0]
        for stock in self.snapshot["stocks"]:
            stock["fund_flow"]=None;stock["catalysts"]=[]
        candidates=self.run_report()["engines"]["A"]
        self.assertTrue(candidates)
        result=next(x for x in candidates if x["code"]==baseline["code"])
        self.assertLess(result["score"],baseline["score"])
        self.assertLess(result["confidence"],baseline["confidence"])
        self.assertEqual(result["breakdown"]["资金流入"]["points"],0)
    def test_same_industry_not_a_relation(self):
        a,b=self.snapshot["stocks"][0],self.snapshot["stocks"][10]
        self.assertEqual(a["industry"],b["industry"])
        self.assertEqual(relation(a,b,[],self.cutoff,self.cfg)[0],0)
    def test_market_not_a_concept(self):
        a,b=self.snapshot["stocks"][0],self.snapshot["stocks"][10]
        a["eastmoney_concepts"]=b["eastmoney_concepts"]=["创业板","沪股通"]
        a["ths_concepts"]=b["ths_concepts"]=[]
        self.assertEqual(relation(a,b,[],self.cutoff,self.cfg)[0],0)
    def test_relationship_requires_source_and_publication(self):
        a,b=self.snapshot["stocks"][0],self.snapshot["stocks"][10]
        edge={"a":a["code"],"b":b["code"],"kind":"supply_chain","weight":1}
        self.assertEqual(relation(a,b,[edge],self.cutoff,self.cfg)[0],0)
        edge.update(source="licensed",published_at="2026-01-01T00:00:00+08:00")
        self.assertEqual(relation(a,b,[edge],self.cutoff,self.cfg)[0],1)
    def test_future_relationship_excluded(self):
        edge=self.snapshot["relationships"][0]
        edge["published_at"]=iso(at(DEMO_DAY,"10:00:00"))
        a,b=self.snapshot["stocks"][0],self.snapshot["stocks"][3]
        self.assertLess(relation(a,b,[edge],self.cutoff,self.cfg)[0],.95)
    def test_separate_limit_regimes_use_provider_price(self):
        r=self.run_report()
        by={x["market"]:x for x in r["engines"]["A"]}
        self.assertIn("CHINEXT",by);self.assertIn("BSE",by)
        self.assertGreater(by["CHINEXT"]["features"]["limit_space_pct"],8)
        self.assertGreater(by["BSE"]["features"]["limit_space_pct"],15)
    def test_scores_sorted_and_bounded(self):
        for items in self.run_report()["engines"].values():
            self.assertEqual([x["score"] for x in items],sorted([x["score"] for x in items],reverse=True))
            for x in items:
                self.assertTrue(0<=x["score"]<=100)
                self.assertTrue(0<=x["confidence"]<=1)
    def test_threshold_no_forced_candidates(self):
        self.cfg["a_threshold"]=100;self.cfg["b_threshold"]=100
        r=self.run_report()
        self.assertEqual(r["engines"],{"A":[],"B":[]})
    def test_future_snapshot_rejected(self):
        with self.assertRaises(DataError): run_engines(self.snapshot,self.cutoff-timedelta(seconds=1),self.cfg)
    def test_stale_snapshot_rejected(self):
        self.snapshot["asof"]=iso(self.cutoff-timedelta(minutes=2))
        with self.assertRaises(DataError): self.run_report()
    def test_insufficient_market_coverage_rejected(self):
        self.snapshot["market_coverage"]["expected"]=6000
        with self.assertRaises(DataError): self.run_report()
    def test_all_stale_not_empty_success(self):
        for x in self.snapshot["stocks"]:
            x["quote"]["timestamp"]=iso(self.cutoff-timedelta(minutes=5))
        with self.assertRaises(DataError): self.run_report()
    def test_all_future_quotes_not_empty_success(self):
        for x in self.snapshot["stocks"]:
            x["quote"]["available_at"]=iso(self.cutoff+timedelta(seconds=1))
        with self.assertRaises(DataError): self.run_report()
    def test_duplicate_security_rejected(self):
        self.snapshot["stocks"][1]["code"]=self.snapshot["stocks"][0]["code"]
        with self.assertRaises(DataError): self.run_report()
    def test_holiday_fails_closed(self):
        self.snapshot["calendar"][0]["is_open"]=False
        with self.assertRaises(DataError): self.run_report()
    def test_unknown_calendar_not_weekday_guess(self):
        with self.assertRaises(DataError): trade_day([],"2026-11-30")
    def test_future_classification_not_leaked_in_report(self):
        stock=self.snapshot["stocks"][0]
        stock["classification"]={"source":"test fixture","available_at":iso(at(DEMO_DAY,"10:00:00"))}
        report=self.run_report()
        for item in report["engines"]["A"]:
            if item["code"]==stock["code"]:
                self.assertFalse(item["eastmoney_concepts"])
                self.assertFalse(item["ths_concepts"])
                self.assertFalse(item["chains"])

    def test_after_hours_not_opening_signal(self):
        self.snapshot["asof"]=iso(at(DEMO_DAY,"15:00:00"))
        with self.assertRaises(DataError): run_engines(self.snapshot,at(DEMO_DAY,"15:00:00"),self.cfg)


class PersistenceAndEvaluation(Base):
    def test_snapshots_deduplicated(self):
        a=self.store.snapshot(self.snapshot,"demo");b=self.store.snapshot(self.snapshot,"demo")
        self.assertEqual(a,b)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM snapshots").fetchone()[0],1)
    def test_late_snapshot_cannot_rewrite_freeze(self):
        self.store.snapshot(self.snapshot,"demo",self.cutoff+timedelta(seconds=1))
        r=freeze(self.store,self.cfg,DEMO_DAY)
        self.assertEqual(r["status"],"failed")
        self.assertFalse(r["engines"]["A"])
    def test_on_time_freeze(self):
        self.store.snapshot(self.snapshot,"demo",self.cutoff)
        r=freeze(self.store,self.cfg,DEMO_DAY)
        self.assertEqual(r["phase"],"frozen_0935")
        self.assertTrue(r["engines"]["A"])
        self.assertEqual(self.store.job(DEMO_DAY,"frozen_0935")["report_id"],r["id"])
    def test_frozen_raw_metrics_saved(self):
        r=self.run_report()
        self.assertEqual(self.store.get_report(r["id"]),r)
        row=self.store.db.execute("SELECT payload FROM candidates WHERE report_id=? LIMIT 1",(r["id"],)).fetchone()
        self.assertIn("features",json.loads(row[0]))
    def test_evaluation_separates_synthetic_from_real(self):
        r=self.run_report(); outcomes=demo_outcomes(self.snapshot);outcomes["mode"]="live"
        with self.assertRaises(DataError):evaluate(r,outcomes,self.cfg)
    def test_synthetic_not_claimed_historical_verification(self):
        result=evaluate(self.run_report(),demo_outcomes(self.snapshot),self.cfg)
        self.assertFalse(result["real_backtest_verified"])
        self.assertTrue(result["rows"])
        self.assertEqual({x["engine"] for x in result["rows"]},{"A","B"})
    def test_incomplete_outcomes_are_pending_not_failures(self):
        r=self.run_report(); out=demo_outcomes(self.snapshot);out["stocks"]=[]
        result=evaluate(r,out,self.cfg)
        self.assertFalse(result["rows"]);self.assertTrue(result["pending"])
    def test_outcome_before_discovery_rejected(self):
        r=self.run_report();out=demo_outcomes(self.snapshot)
        for x in out["stocks"]:x["bars"][0]["start"]=iso(at(DEMO_DAY,"09:34:00"))
        with self.assertRaises(DataError):evaluate(r,out,self.cfg)
    def test_intrabar_drawdown_is_bound_not_fake_precision(self):
        result=evaluate(self.run_report(),demo_outcomes(self.snapshot),self.cfg)
        for x in result["rows"]:
            self.assertLessEqual(x["max_drawdown_lower_pct"],x["max_drawdown_upper_pct"])
            if x["hit_limit"]: self.assertLess(x["minutes_to_limit_lower"],x["minutes_to_limit_upper"])


class MailAndPermissions(Base):
    def test_two_subjects_and_fields(self):
        r=self.run_report()
        a=render(r,"A");b=render(r,"B")
        self.assertIn("潜在涨停股",a[0]);self.assertIn("板块补涨股",b[0])
        self.assertIn("触发龙头",b[2]);self.assertIn("报告期",a[2]);self.assertIn("模拟演示",a[2])
    def test_html_escaping(self):
        self.snapshot["stocks"][0]["name"]='<script>alert(1)</script>'
        body=render(self.run_report(),"A")[2]
        self.assertNotIn("<script>",body)
        self.assertIn("&lt;script&gt;",body)
    def test_no_candidates_still_two_emails(self):
        self.cfg["a_threshold"]=100;self.cfg["b_threshold"]=100
        r=self.run_report();folder=preview(r,self.cfg,self.store)
        for engine in ("A","B"):
            self.assertIn("没有符合阈值",(folder/(engine+".html")).read_text())
    def test_demo_never_sent_even_if_enabled(self):
        self.cfg["email"]["enabled"]=True
        with patch("smtplib.SMTP_SSL") as smtp:
            with self.assertRaises(DataError):send(self.run_report(),self.cfg,self.store)
            smtp.assert_not_called()
    def test_unconfirmed_live_send_blocked(self):
        r=self.run_report();r["mode"]="live";self.cfg["email"]["enabled"]=True
        with patch.dict(os.environ,self.mail_env(),clear=False),patch("smtplib.SMTP_SSL") as smtp:
            with self.assertRaises(DataError):send(r,self.cfg,self.store)
            smtp.assert_not_called()
    def test_approve_requires_explicit_confirm(self):
        with self.assertRaises(DataError):approve(self.cfg,self.store,False)
    def mail_env(self):
        return {"SMTP_HOST":"smtp.example.invalid","SMTP_USER":"test@example.invalid","SMTP_PASSWORD":"TEST_ONLY_NOT_A_SECRET","MAIL_FROM":"test@example.invalid","MAIL_TO":"recipient@example.invalid"}
    def test_configuration_change_invalidates_approval(self):
        self.cfg["email"]["enabled"]=True
        with patch.dict(os.environ,self.mail_env(),clear=False):
            r=self.run_report();preview(r,self.cfg,self.store);approve(self.cfg,self.store,True)
            original=approval_fingerprint(self.cfg)
            os.environ["MAIL_TO"]="changed@example.invalid"
            self.assertNotEqual(original,approval_fingerprint(self.cfg))
            r["mode"]="live"
            with self.assertRaises(DataError):send(r,self.cfg,self.store)
    def test_smtp_mock_sends_two_independent_messages_once(self):
        self.cfg["email"]["enabled"]=True
        with patch.dict(os.environ,self.mail_env(),clear=False),patch("smtplib.SMTP_SSL") as smtp:
            connection=smtp.return_value
            connection.send_message.return_value={}
            r=self.run_report();preview(r,self.cfg,self.store);approve(self.cfg,self.store,True);r["mode"]="live"
            first=send(r,self.cfg,self.store);second=send(r,self.cfg,self.store)
            self.assertEqual(first,{"A":"sent","B":"sent"})
            self.assertEqual(connection.send_message.call_count,2)
            self.assertTrue(all("skipped" in x for x in second.values()))
            messages=[x.args[0] for x in connection.send_message.call_args_list]
            self.assertNotEqual(messages[0]["Subject"],messages[1]["Subject"])
    def test_uncertain_smtp_never_automatically_resent(self):
        self.cfg["email"]["enabled"]=True
        with patch.dict(os.environ,self.mail_env(),clear=False),patch("smtplib.SMTP_SSL",side_effect=TimeoutError):
            r=self.run_report();preview(r,self.cfg,self.store);approve(self.cfg,self.store,True);r["mode"]="live"
            first=send(r,self.cfg,self.store);second=send(r,self.cfg,self.store)
            self.assertTrue(all("uncertain" in x for x in first.values()))
            self.assertTrue(all("skipped" in x for x in second.values()))
    def test_http_requires_https_and_no_credentials_in_url(self):
        for url in ("http://example.invalid/api","https://user:password@example.invalid/api","https://example.invalid/api?token=x"):
            with self.assertRaises(DataError):JsonClient().request(url)
    def test_minute_permission_confirmation_required(self):
        with patch.dict(os.environ,{"TUSHARE_TOKEN":"TEST_ONLY"},clear=False):
            provider=TushareProvider(self.cfg,self.store)
            with self.assertRaises(DataError):provider.check_semantics()
    def test_tushare_bar_start_end_normalization(self):
        with patch.dict(os.environ,{"TUSHARE_TOKEN":"TEST_ONLY"},clear=False):
            provider=TushareProvider(self.cfg,self.store)
            provider.settings["minute_label"]="end"
            raw={"trade_time":"2026-11-27 09:33:00","open":10,"close":10.1,"high":10.2,"low":10,"vol":100,"amount":1000}
            bar=provider.normalize_bar(raw,self.cutoff)
            self.assertEqual(bar["start"],iso(at(DEMO_DAY,"09:32:00")))
            self.assertEqual(bar["end"],iso(at(DEMO_DAY,"09:33:00")))


class MoreRuntimeChecks(Base):
    def test_ma5_continuous_trend_and_volume_resonance(self):
        f=self.feat()
        self.assertTrue(f["ma5_continuously_rising"])
        self.assertTrue(f["intraday_volume_rising"])
        self.assertEqual(f["volume_price_resonance_ratio"],1)
    def test_limit_pool_is_derived_and_labeled(self):
        r=self.run_report()
        self.assertIn(self.snapshot["stocks"][5]["code"],r["observed_pools"]["limit_up"])
        self.assertIn("不等同",r["observed_pools"]["source"])
    def test_freeze_idempotent_across_restart(self):
        self.store.snapshot(self.snapshot,"demo",self.cutoff)
        first=freeze(self.store,self.cfg,DEMO_DAY)
        second=freeze(self.store,self.cfg,DEMO_DAY)
        self.assertEqual(first["id"],second["id"])
    def test_snapshot_timestamp_normalized_for_lookup(self):
        self.snapshot["asof"]="2026-11-27T01:35:00+00:00"
        sid=self.store.snapshot(self.snapshot,"demo",self.cutoff)
        self.assertEqual(self.store.latest_snapshot(DEMO_DAY,"demo",self.cutoff)[0],sid)
    def test_malformed_snapshot_fails_safely(self):
        with self.assertRaises(DataError):self.store.snapshot({},"gateway")
    def test_gateway_real_local_http_and_bearer(self):
        from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
        from threading import Thread
        from ashare_monitor.providers.gateway import GatewayProvider
        requests=[]
        fixture=self.snapshot
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_POST(self):
                body=json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.path,self.headers.get("Authorization"),body))
                payload={"calendar":fixture["calendar"]} if self.path.endswith("calendar") else {"ok":True}
                encoded=json.dumps(payload).encode()
                self.send_response(200);self.send_header("Content-Type","application/json");self.send_header("Content-Length",str(len(encoded)));self.end_headers();self.wfile.write(encoded)
        server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
        thread=Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            with patch.dict(os.environ,{"MARKET_GATEWAY_URL":"http://127.0.0.1:%s"%server.server_address[1],"MARKET_GATEWAY_TOKEN":"LOCAL_TEST_TOKEN"},clear=False):
                provider=GatewayProvider(self.cfg,self.store)
                self.assertEqual(provider.calendar(DEMO_DAY)["previous"],PREVIOUS)
                self.assertEqual(requests[0][1],"Bearer LOCAL_TEST_TOKEN")
                self.assertEqual(requests[0][2],{"date":DEMO_DAY})
        finally:
            server.shutdown();server.server_close();thread.join()
    def test_recipient_newline_rejected(self):
        from ashare_monitor.mail import settings
        with patch.dict(os.environ,{"MAIL_TO":"x@example.invalid\nBcc:other@example.invalid"},clear=False):
            with self.assertRaises(DataError):settings(self.cfg)


class SchedulerFlow(Base):
    def test_poll_freeze_preview_without_external_mail(self):
        from ashare_monitor.scheduler import daemon
        current=at(DEMO_DAY,"09:34:45")
        self.snapshot["asof"]=iso(current)
        for stock in self.snapshot["stocks"]:
            stock["quote"]["timestamp"]=iso(current)
            stock["quote"]["available_at"]=iso(current)
            stock["fund_flow"]["timestamp"]=iso(current)
            stock["fund_flow"]["available_at"]=iso(current)
        self.cfg["provider"]="gateway"
        provider=MagicMock()
        provider.calendar.return_value=self.snapshot["calendar"][0]
        provider.snapshot.return_value=self.snapshot
        times=[current,current,at(DEMO_DAY,"09:35:00"),at(DEMO_DAY,"09:35:01"),at(DEMO_DAY,"09:36:00"),KeyboardInterrupt]
        with patch("ashare_monitor.scheduler.now",side_effect=times),patch("ashare_monitor.scheduler.time.sleep"),patch("ashare_monitor.scheduler.signal.signal"),patch("smtplib.SMTP_SSL") as smtp:
            with self.assertRaises(KeyboardInterrupt):daemon(self.cfg,self.store,provider)
            smtp.assert_not_called()
        self.assertIsNotNone(self.store.job(DEMO_DAY,"checkpoint_0933"))
        job=self.store.job(DEMO_DAY,"frozen_0935")
        self.assertEqual(job["status"],"ok")
        self.assertEqual(self.store.job(DEMO_DAY,"mail_attempted")["status"],"preview_only")
        self.assertEqual(self.store.get_report(job["report_id"])["phase"],"frozen_0935")


if __name__ == "__main__": unittest.main()
