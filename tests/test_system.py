import copy
import json
import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch
from ashare_monitor.common import DataError, at, iso, load_config, stamp, trade_day
from ashare_monitor.engine import features, run_engines
from ashare_monitor.evaluation import evaluate
from ashare_monitor.mail import approve, approval_fingerprint, preview, render, send, send_test_mail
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
        monday = '2026-11-30'
        snapshot = demo_snapshot(monday)
        report = run_engines(snapshot,stamp(snapshot['asof']),self.cfg)
        self.assertEqual(report['previous_trade_day'],DEMO_DAY)
        self.assertTrue(report['engines']['A'])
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
    def test_demo_both_engines_have_events_and_cross_references(self):
        r = self.run_report()
        both = self.snapshot['stocks'][1]['code']
        a,b = ({c['code']:c for c in r['engines'][k]} for k in ('A','B'))
        self.assertEqual(a[both]['cross_reference'],'B')
        self.assertEqual(b[both]['cross_reference'],'A')
        self.assertIn('S1+', a[both]['rules'])
        self.assertIn('A1+', b[both]['rules'])
        self.assertTrue(a[both]['triggered'] and b[both]['triggered'])

    def test_exclusions_and_inclusion_after_ipo_window(self):
        r = self.run_report()
        for stock in self.snapshot['stocks'][10:]:
            self.assertIn(stock['code'],r['excluded'])
        self.assertIn('上市前5个交易日',r['excluded'][self.snapshot['stocks'][14]['code']])

    def test_triggered_alerts_cannot_be_truncated_or_gated_by_context(self):
        baseline = self.run_report()
        self.cfg.update(max_candidates=0, a_threshold=100, b_threshold=100)
        for s in self.snapshot['stocks']:
            s.update(minutes=[],fund_flow=None,fundamentals={},catalysts=[])
        new = self.run_report()
        for k in ('A','B'):
            self.assertEqual([x['events'] for x in baseline['engines'][k]],[x['events'] for x in new['engines'][k]])
            self.assertTrue(new['engines'][k][0]['features']['missing'])
            self.assertNotIn('score',new['engines'][k][0])

    def test_turning_off_price_warnings_does_not_suppress_triggers(self):
        self.cfg['anomaly']['push_near_trigger'] = False
        report = self.run_report()
        self.assertTrue(all(item['triggered'] for items in report['engines'].values() for item in items))
        self.assertGreater(report['summary']['severe_triggered'],0)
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
        self.assertIn("严重异动",a[0]);self.assertIn("普通异常波动",b[0])
        self.assertIn("S1 10日同向累计",b[2]);self.assertIn("压制价",a[2]);self.assertIn("模拟演示",a[2]);self.assertIn("换手倍数",b[1])
    def test_html_escaping(self):
        self.snapshot["stocks"][0]["name"]='<script>alert(1)</script>'
        body=render(self.run_report(),"A")[2]
        self.assertNotIn("<script>",body)
        self.assertIn("&lt;script&gt;",body)
    def test_brief_hierarchy_status_sorting_and_directional_values(self):
        report = self.run_report()
        report['engines']['B'].reverse()
        for engine, header, accent in (('A', '#13243a', '#c92a2a'), ('B', '#183454', '#1d6fa5')):
            _, text, body = render(report, engine)
            self.assertIn(f'background:{header};border-top:4px solid {accent}', body)
            self.assertIn('规则 2026-07-06', body)
            self.assertIn('2026-11-27 09:35:00', body)
            self.assertIn('上证A股 000002.SH', body)
            self.assertIn('深证A股 399107.SZ', body)
            self.assertIn('行情覆盖 16/16 · 100.0%', body)
            self.assertIn('有效主板样本', body)
            self.assertIn('.sm-hide { display: none !important; }', body)
            overview = body[body.index('一屏速览'):body.index('逐股控异动详情与大盘情景')]
            self.assertLess(overview.index('已触发'), overview.index('涨停将触发'))
            self.assertIn('安全压制价', overview)
            self.assertNotIn('数据提示', body)
            self.assertEqual(body.count('严重异动可能触发停牌核查'), 1)
            self.assertEqual(text.count('严重异动可能触发停牌核查'), 1)
        self.assertIn('最低 9.88 元', body)
        self.assertIn('color:#15803d">-5.00%', body)
        self.assertIn('按成交量判定', body)
        self.assertIn('累计换手 <strong class="num">21.0%', body)

    def test_custom_scenarios_and_escaped_html_fields(self):
        report = self.run_report()
        item = report['engines']['A'][0]
        attack = '<img src=x onerror="bad">'
        report.update(source=attack, warnings=[attack], rules_version=attack)
        item.update(code=attack, industry=attack, concepts=[attack], chains=[attack], cross_reference=attack)
        item['features']['catalysts'] = [
            {'title': attack, 'source': attack, 'published_at': attack,
             'url': 'https://example.invalid/?a="x"&b=<x>'},
            {'title': 'No link', 'url': 'javascript:bad()'},
            {'title': 'No insecure link', 'url': 'http://example.invalid/'},
        ]
        event = item['events'][0]
        event.update(near_boundary=True, rule=attack)
        event['scenarios'] += [dict(event['scenarios'][0], index_change_pct=2.5,
                                    limit_up_triggers=False, limit_down_triggers=True)]
        body = render(report, 'A')[2]
        self.assertNotIn('<img', body)
        self.assertGreaterEqual(body.count('&lt;img src=x onerror=&quot;bad&quot;&gt;'), 10)
        self.assertIn('href="https://example.invalid/?a=&quot;x&quot;&amp;b=&lt;x&gt;"', body)
        self.assertNotIn('href="javascript:', body)
        self.assertNotIn('href="http:', body)
        self.assertIn('数据提示', body)
        self.assertIn('大盘 +2.5%', body)
        self.assertIn('跌停触', body)
        self.assertIn('⚠ 临近舍入边界', body)

    def test_brief_handles_legacy_and_failed_reports(self):
        report = self.run_report()
        item = report['engines']['A'][0]
        item.pop('primary_rule')
        self.assertIn('S2+ · 已触发', render(report, 'A')[2])
        report['engines']['A'] = [{'code': '600000.SH', 'name': '旧版证券', 'score': 42,
                                   'quote': {'price': 12.34}, 'features': {'gain_pct': -1.25}}]
        for key in ('rules_version', 'eligible_stocks', 'benchmarks', 'compute_ms'):
            report.pop(key)
        _, text, body = render(report, 'A')
        for output in (text, body):
            self.assertIn('旧版留档', output)
            self.assertIn('旧版研究评分：42.00分', output)
            self.assertIn('12.34', output)
        self.assertNotIn('涨停触', body)
        report.update(mode='live', status='failed', engines={'A': [], 'B': []})
        subject, text, body = render(report, 'A')
        self.assertTrue(subject.startswith('[数据异常]'))
        self.assertIn('background:#fef2f2', body)
        self.assertIn('不能判断全市场无候选', body)
        self.assertNotIn('一屏速览', body)

    def test_no_candidates_still_two_emails(self):
        self.snapshot['stocks'] = [self.snapshot['stocks'][9]]
        self.snapshot['market_coverage']['expected'] = 1
        r=self.run_report();folder=preview(r,self.cfg,self.store)
        for engine in ("A","B"):
            self.assertIn("未发现符合规则",(folder/(engine+".html")).read_text())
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
    def test_send_test_mail_check_only_and_demo_pair_without_polluting_deliveries(self):
        with patch.dict(os.environ,self.mail_env(),clear=False),patch("smtplib.SMTP_SSL") as smtp:
            conn=smtp.return_value
            conn.send_message.return_value={}
            chk=send_test_mail(self.cfg,check_only=True)
            self.assertEqual(chk["status"],"login_ok")
            self.assertFalse(chk["sent"])
            conn.noop.assert_called_once()
            conn.send_message.assert_not_called()
            sent=send_test_mail(self.cfg,check_only=False,sample_report=self.run_report())
            self.assertEqual(sent["status"],"sent")
            self.assertEqual(len(sent["messages"]),2)
            self.assertEqual(conn.send_message.call_count,2)
            for call in conn.send_message.call_args_list:
                self.assertTrue(call.args[0]["Subject"].startswith("[SMTP通道测试] "))
            self.assertEqual(self.store.db.execute("SELECT count(*) FROM deliveries").fetchone()[0],0)
    def test_send_test_mail_starttls_ping_and_auth_error_redacts_password(self):
        import smtplib
        env=dict(self.mail_env(),SMTP_PORT="587",SMTP_SSL="false",SMTP_PASSWORD="SUPER_SECRET_SMTP_PASS")
        with patch.dict(os.environ,env,clear=False),patch("smtplib.SMTP") as smtp:
            conn=smtp.return_value
            conn.send_message.return_value={}
            sent=send_test_mail(self.cfg,check_only=False)
            self.assertEqual(sent["status"],"sent")
            self.assertFalse(sent["ssl"])
            conn.starttls.assert_called_once()
            self.assertEqual(conn.send_message.call_count,1)
            ping = conn.send_message.call_args.args[0].get_body(preferencelist=('html',)).get_content()
            self.assertIn('background:#1e293b;border-top:4px solid #2563eb', ping)
            self.assertNotIn('一屏速览', ping)
            self.assertIn('approve-preview --confirm', ping)
        with patch.dict(os.environ,env,clear=False),patch("smtplib.SMTP") as smtp:
            smtp.return_value.login.side_effect=smtplib.SMTPAuthenticationError(535,b"bad SUPER_SECRET_SMTP_PASS")
            with self.assertRaises(DataError) as err:
                send_test_mail(self.cfg,check_only=True)
            self.assertIn("授权码",str(err.exception))
            self.assertNotIn("SUPER_SECRET_SMTP_PASS",str(err.exception))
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
        self.assertFalse(f['ma5_continuously_rising'])
        self.assertFalse(f['intraday_volume_rising'])
        self.assertEqual(f['volume_price_resonance_ratio'],0)
    def test_limit_pool_is_derived_and_labeled(self):
        r=self.run_report()
        self.assertIn(self.snapshot["stocks"][4]["code"],r["observed_pools"]["limit_up"])
        self.assertIn("主板",r["observed_pools"]["source"])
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
        for index in self.snapshot['indexes'].values():
            index.update(timestamp=iso(current),available_at=iso(current))
        provider.enrich_candidates.return_value={}

        times=[current,current,at(DEMO_DAY,"09:35:00"),at(DEMO_DAY,"09:35:01"),at(DEMO_DAY,"09:35:02"),at(DEMO_DAY,"09:36:00"),KeyboardInterrupt]
        with patch("ashare_monitor.scheduler.now",side_effect=times),patch("ashare_monitor.scheduler.time.sleep"),patch("ashare_monitor.scheduler.signal.signal"),patch("smtplib.SMTP_SSL") as smtp:
            with self.assertRaises(KeyboardInterrupt):daemon(self.cfg,self.store,provider)
            smtp.assert_not_called()
        self.assertIsNotNone(self.store.job(DEMO_DAY,"checkpoint_0933"))
        job=self.store.job(DEMO_DAY,"frozen_0935")
        self.assertEqual(job["status"],"ok")
        provider.enrich_candidates.assert_called_once()
        report = self.store.get_report(job["report_id"])
        self.assertEqual(set(provider.enrich_candidates.call_args.args[1]),{r["code"] for items in report["engines"].values() for r in items})
        self.assertEqual(self.store.job(DEMO_DAY,"mail_attempted")["status"],"preview_only")
        self.assertEqual(self.store.get_report(job["report_id"])["phase"],"frozen_0935")


if __name__ == "__main__": unittest.main()
