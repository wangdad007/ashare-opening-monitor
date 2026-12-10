import argparse
import json
import logging
from logging.handlers import RotatingFileHandler
import time
import os
import sys
from statistics import median
from pathlib import Path
from .common import DataError, canonical, iso, load_config, load_env, now, read_json, stamp, write_json
from .engine import enrich_report, run_engines
from .anomaly import RULES_VERSION
from .evaluation import evaluate
from .mail import approve, preview, send, send_test_mail, settings
from .providers import create
from .providers.public_sources import exchange_calendar
from .providers.demo import DEMO_DAY, benchmark_latency, demo_outcomes, demo_snapshot
from .storage import Store

ROOT = Path(__file__).resolve().parent.parent


def output(value):
    print(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False))


def parser():
    p = argparse.ArgumentParser(description="A股开盘异动双引擎监控（不执行交易）")
    p.add_argument("--config", default=str(ROOT / "config.json"))
    p.add_argument("--env-file", help="只解析 KEY=VALUE，不执行文件中的命令")
    p.add_argument("--provider", choices=("demo","tushare","gateway","kaipanla","rqsdk"))
    sub = p.add_subparsers(dest="command",required=True)
    sub.add_parser("demo",help="端到端合成演示，生成两封本地邮件及评估样本")
    brief = sub.add_parser('premarket-brief', help='生成盘前触发价与压制价简报')
    brief.add_argument('--provider', choices=('demo','tushare','gateway','kaipanla','rqsdk'), default=argparse.SUPPRESS)
    brief.add_argument('--date')
    brief.add_argument('--output', help='可选：额外保存至给定 .json 或 .html 文件')
    sync = sub.add_parser('sync-notices',help='同步沪深交易所公告并校准异动状态')
    sync.add_argument('--date')
    sync.add_argument('--start-date')
    sync.add_argument('--end-date')
    sync.add_argument('--cache-dir')
    sync.add_argument('--offline',action='store_true')
    sub.add_parser('benchmark-latency',help='合成 3,051 股主板批处理基准')
    sub.add_parser("doctor",help="检查配置、凭据是否存在；不显示秘密")
    sub.add_parser("probe",help="核验配置数据源的返回、字段和时效；支持匿名来源")
    prep = sub.add_parser("prepare",help="提前预热股票池、历史日线和昨日分钟")
    prep.add_argument("--date",default=now().date().isoformat())
    run = sub.add_parser("run",help="单次采集、计算及邮件预览")
    run.add_argument("--send",action="store_true",help="满足确认与授权条件后发送两封正式邮件")
    replay = sub.add_parser("replay",help="回放受控的点时快照（不从收盘数据反推9:35）")
    replay.add_argument("file")
    replay.add_argument("--asof",required=True)
    prev = sub.add_parser("preview",help="重新渲染已有报告的两封邮件，不发送")
    prev.add_argument("--report-id")
    approval = sub.add_parser("approve-preview",help="由用户确认当前模板、策略与收件配置")
    approval.add_argument("--confirm",action="store_true")
    delivery = sub.add_parser("send",help="发送已有真实报告；要求此前已确认预览")
    delivery.add_argument("--report-id",required=True)
    testmail = sub.add_parser("test-mail",help="测试真实 SMTP 连通性与发信（默认仅验登录；加 --send 才外发测试邮件）")
    testmail.add_argument("--send",action="store_true",help="实际发送测试邮件到 MAIL_TO")
    testmail.add_argument("--mode",choices=("demo-pair","ping"),default="demo-pair",help="demo-pair 发送两封模拟样本邮件看排版；ping 发送一封连通性验证邮件")
    evaluation = sub.add_parser("evaluate",help="使用后续路径评估冻结候选")
    evaluation.add_argument("--report-id",required=True)
    evaluation.add_argument("--outcomes",required=True)
    warm = sub.add_parser("warm-history", help="限速预热真实分钟与历史日线，不进入开盘热路径")
    warm.add_argument("--date", default=now().date().isoformat())
    warm.add_argument("--limit", type=int, help="仅调试时限制数量；报告明确记录部分预热")
    topics = sub.add_parser("prepare-topics", help="下载东方财富/新浪完整成分，失败回退受限榜单，保留真实范围")
    topics.add_argument("--date", default=now().date().isoformat())
    topics.add_argument("--limit", type=int, help="仅调试时限制板块数；报告标记部分覆盖")
    scan = sub.add_parser("scan", help="仅验证真实批量扫描与时效覆盖，不生成盘后伪开盘名单")
    scan.add_argument("--count",type=int,default=3)
    outcomes = sub.add_parser("collect-outcomes", help="收盘后下载真实候选后续路径并评估")
    outcomes.add_argument("--report-id", required=True)
    audit = sub.add_parser("audit-universe", help="对当前名录、开盘啦匹配和腾讯时间戳做逐股审计")
    audit.add_argument("--date", default=now().date().isoformat())
    acceptance = sub.add_parser('opening-acceptance',help='核验真实开盘采集、冻结和预览，不发邮件')
    acceptance.add_argument('--date',default=now().date().isoformat())
    coverage = sub.add_parser('history-coverage',help='逐股核验全量历史缓存；不把样本成功当全市场成功')
    coverage.add_argument('--date',default=now().date().isoformat())
    sub.add_parser("daemon",help="按北京时间交易日历持续调度")
    sub.add_parser('statistics',help='汇总真实冻结候选的前向评估；去重且排除模拟')
    history = sub.add_parser("history",help="列出历史报告")
    history.add_argument("--limit",type=int,default=20)
    return p


def doctor(cfg,store):
    last = store.cache_get("last_preview")
    day=now().date().isoformat()
    try:
        calendar=exchange_calendar(day,cfg.get('kaipanla',{}).get('calendar_file'))
        expiry_warning=['当前官方日历仅覆盖至%s；下一年度未经官方安排核验前不会猜测开市。'%calendar['calendar_valid_until']]
    except DataError:
        calendar, expiry_warning = {}, ['当日未在已核验的年历覆盖范围内；不要猜测交易日。']
    return {"python":sys.version.split()[0],"timezone":"Asia/Shanghai","provider":cfg["provider"],
            "data_dir":cfg["data_dir"],"reports_dir":cfg["reports_dir"],
            "rules_version":RULES_VERSION,"official_notices":store.official_notice_status(),
            "credentials_present":{key:bool(os.getenv(key)) for key in ("TUSHARE_TOKEN","MARKET_GATEWAY_URL","MARKET_GATEWAY_TOKEN","SMTP_HOST","SMTP_USER","SMTP_PASSWORD","MAIL_FROM","MAIL_TO", "RQDATAC_USERNAME","RQDATAC_PASSWORD","RQDATAC_URI","RQDATAC_LICENSE")},
            "poll_seconds":cfg["poll_seconds"],"score_seconds":cfg.get("score_seconds",5),
            "anonymous_provider_available":True,
            "calendar":{k:v for k,v in calendar.items() if k in ("date","is_open","previous","calendar_valid_until")},
            "email_enabled":cfg["email"].get("enabled"),"last_preview":last.get("folder") if last else None,
            "warnings":["demo 是合成测试，不是真实行情；匿名来源可用 --provider kaipanla 接入，仍须核验真实数据。",
                        "首次正式发送必须先 preview 并由用户执行 approve-preview --confirm。",
                        "系统调度服务须另行安装并保持设备联网、开机不休眠；此检查不会安装服务。"]+expiry_warning}


def main(argv=None):
    args = parser().parse_args(argv)
    store = None
    provider = None
    try:
        load_env(args.env_file)
        cfg = load_config(args.config)
        if args.provider:
            cfg["provider"] = args.provider
        Path(cfg["data_dir"]).mkdir(parents=True,exist_ok=True)
        logging.Formatter.converter = staticmethod(lambda seconds: time.gmtime(seconds + 8*3600))
        logging.basicConfig(level=logging.INFO,format="%(asctime)s CST %(levelname)s %(message)s",
                            handlers=[logging.StreamHandler(),RotatingFileHandler(Path(cfg["data_dir"])/"monitor.log",maxBytes=10000000,backupCount=5,encoding="utf-8")])
        store = Store(cfg["data_dir"])
        command = args.command
        if command == "doctor":
            output(doctor(cfg,store))
        elif command == 'benchmark-latency':
            output(benchmark_latency())
        elif command == 'premarket-brief':
            from datetime import date
            from .premarket import make_brief, write_brief
            day = args.date or (DEMO_DAY if cfg['provider'] == 'demo' else now().date().isoformat())
            try:
                day = date.fromisoformat(day).isoformat()
            except ValueError:
                raise DataError('日期必须为 YYYY-MM-DD') from None
            provider = create(cfg,store)
            _, brief = make_brief(provider,store,cfg,day)
            js, html = write_brief(brief,cfg['reports_dir'],args.output)
            output(dict(brief, files={'json':str(js),'html':str(html)}))
        elif command == 'sync-notices':
            from datetime import date
            from .anomaly import build_calendar_rank
            from .official_notices import sync_notices_to_store
            if args.date and (args.start_date or args.end_date) or bool(args.start_date) != bool(args.end_date):
                raise DataError('使用 --date 或完整的 --start-date 与 --end-date')
            try:
                start = date.fromisoformat(args.date or args.start_date or now().date().isoformat()).isoformat()
                end = date.fromisoformat(args.end_date or start).isoformat()
            except ValueError:
                raise DataError('日期必须为 YYYY-MM-DD') from None
            if start > end:
                raise DataError('起始日期晚于结束日期')
            days = list(build_calendar_rank(start_day=start,end_day=end,calendar_file=cfg.get('kaipanla',{}).get('calendar_file')))
            dates = None
            if cfg.get('kaipanla',{}).get('calendar_file') and days:
                from datetime import timedelta
                first = min([start] + [r['day'] for r in store.get_official_notices()])
                last = max([end] + [r['day'] for r in store.get_official_notices()])
                dates = list(build_calendar_rank(start_day=first,end_day=(date.fromisoformat(last)+timedelta(days=14)).isoformat(),
                                                 calendar_file=cfg['kaipanla']['calendar_file']))
            output(sync_notices_to_store(store,days,args.cache_dir,args.offline,dates))
        elif command == "demo":
            cfg["provider"] = "demo"
            snapshot = demo_snapshot()
            cutoff = stamp(snapshot["asof"])
            sid = store.snapshot(snapshot,"demo")
            report = store.save_report(run_engines(snapshot,cutoff,cfg),"synthetic_demo",sid)
            folder = preview(report,cfg,store)
            outcomes = demo_outcomes(snapshot)
            write_json(folder/"synthetic_snapshot.json",snapshot)
            write_json(folder/"synthetic_outcomes.json",outcomes)
            result = evaluate(report,outcomes,cfg)
            write_json(folder/"synthetic_evaluation.json",result)
            with store.db:
                store.db.execute("INSERT INTO evaluations VALUES (?,?,?)",(report["id"],iso(now()),canonical(result)))
            output({"mode":"demo","warning":"全部为合成数据；不是历史回测或实际选股。没有发送邮件。",
                    "report_id":report["id"],"engine_A":len(report["engines"]["A"]),"engine_B":len(report["engines"]["B"]),
                    "email_A":str(folder/"A.html"),"email_B":str(folder/"B.html"),"evaluation":str(folder/"synthetic_evaluation.json")})
        elif command == 'opening-acceptance':
            from .acceptance import opening_acceptance
            result=opening_acceptance(store,cfg,args.date)
            write_json(Path(cfg['reports_dir'])/args.date/'opening_acceptance.json',result)
            output(result)
        elif command in ("probe","prepare","run","daemon","warm-history","prepare-topics","scan","collect-outcomes","audit-universe","history-coverage"):
            provider = create(cfg,store)
            if command == "probe":
                result = provider.probe()
                path = Path(cfg["reports_dir"])/"provider_probe.json"
                write_json(path,result)
                output(result)
            elif command == "prepare":
                data = provider.prepare(args.date)
                if isinstance(data.get('stocks'),list):
                    output(dict(status='ready',day=args.date,stocks=len(data['stocks'])))
                else:
                    output(data)
            elif command in ("warm-history", "prepare-topics"):
                if cfg["provider"] != "kaipanla":
                    raise DataError("该命令当前适用于 --provider kaipanla")
                if args.limit is not None and args.limit <= 0:
                    raise DataError("limit必须为正数")
                result = (provider.warm_history(args.date,args.limit) if command=="warm-history"
                          else provider.prepare_topics(args.date,args.limit))
                write_json(Path(cfg["reports_dir"])/(command+"-"+args.date+".json"),result)
                output(result)
            elif command == "scan":
                if cfg["provider"] != "kaipanla" or not 1<=args.count<=60:
                    raise DataError("scan使用kaipanla来源，count须为1—60")
                provider.prepare(now().date().isoformat())
                rows=[]
                starts=[]
                for _ in range(args.count):
                    started=time.monotonic()
                    starts.append(started)
                    data=provider.snapshot(now())
                    acquired=now()
                    store.save_scan(data['asof'][:10],provider.last_scan,acquired)
                    status=dict(data["acquisition"],observed_at=data["asof"],
                        acquisition_and_raw_store_seconds=round(time.monotonic()-started,4))
                    rows.append(status)
                    time.sleep(max(0,cfg["poll_seconds"]-(time.monotonic()-started)))
                intervals=[b-a for a,b in zip(starts,starts[1:])]
                result={"provider":"kaipanla","mode":"live","scans":rows,
                        "timing":{"count":len(rows),"start_intervals_seconds":[round(x,4) for x in intervals],
                                  "median_interval_seconds":round(median(intervals),4) if intervals else None,
                                  "max_interval_seconds":round(max(intervals),4) if intervals else None},
                        "note":"仅采集检查，不是开盘筛选；盘后时效不足是正常而非伪造时间戳。"}
                write_json(Path(cfg["reports_dir"])/"live-scan.json",result)
                output(result)
            elif command == "collect-outcomes":
                collect = getattr(provider, "collect_outcomes", None)
                if not callable(collect):
                    raise DataError("当前数据源不支持 collect-outcomes")
                report=store.get_report(args.report_id)
                outcomes=collect(report)
                result=evaluate(report,outcomes,cfg)
                folder=Path(cfg["reports_dir"])/report['day']/report['id']
                write_json(folder/'live_outcomes.json',outcomes)
                write_json(folder/'evaluation.json',result)
                with store.db:
                    store.db.execute("INSERT INTO evaluations VALUES (?,?,?)",(report['id'],iso(now()),canonical(result)))
                output(result)
            elif command == 'history-coverage':
                if cfg['provider']!='kaipanla':raise DataError('history-coverage适用于kaipanla组合源')
                result=provider.history_coverage(args.date)
                path=Path(cfg['reports_dir'])/('history-coverage-'+args.date+'.json')
                write_json(path,result)
                output(dict({k:v for k,v in result.items() if k!='stocks'},report=str(path)))
            elif command == "audit-universe":
                if cfg["provider"]!="kaipanla":
                    raise DataError("audit-universe适用于kaipanla组合源")
                result=provider.audit_universe(args.date)
                path=Path(cfg["reports_dir"])/("universe-audit-"+args.date+".json")
                write_json(path,result)
                output(dict({k:v for k,v in result.items() if k!="stocks"},report=str(path)))
            elif command == "daemon":
                from .scheduler import daemon
                daemon(cfg,store,provider)
            else:
                snapshot = provider.snapshot(now())
                received = now()
                cutoff = stamp(snapshot["asof"]) if snapshot["mode"]=="demo" else received
                sid = store.snapshot(snapshot,cfg["provider"],received)
                report = run_engines(snapshot,cutoff,cfg,getattr(provider,'anchors',None),store=store)
                enrich_report(provider,report,cutoff,{s['code']:s for s in snapshot['stocks']})
                report = store.save_report(report,"manual",sid)
                folder = preview(report,cfg,store)
                result = {"report_id":report["id"],"status":report["status"],"preview":str(folder),
                          "A":len(report["engines"]["A"]),"B":len(report["engines"]["B"])}
                if args.send:
                    result["delivery"] = send(report,cfg,store)
                output(result)
        elif command == "replay":
            from .providers.base import normalize_snapshot_schema
            snapshot = normalize_snapshot_schema(read_json(args.file))
            cutoff = stamp(args.asof)
            cfg["provider"] = "replay:"+snapshot.get("mode","unknown")
            sid = store.snapshot(snapshot,cfg["provider"])
            report = store.save_report(run_engines(snapshot,cutoff,cfg,store=store),"point_in_time_replay",sid)
            folder = preview(report,cfg,store)
            output({"report_id":report["id"],"preview":str(folder),"warning":"回放文件的来源、可得时间及成分股历史须由数据提供方担保，不能仅改时间戳构造回测。"})
        elif command == "preview":
            report = store.get_report(args.report_id)
            output({"preview":str(preview(report,cfg,store)),"sent":False})
        elif command == "approve-preview":
            approve(cfg,store,args.confirm)
            output({"status":"approved","note":"仅批准当前收件配置、策略及模板；未发送邮件。"})
        elif command == "send":
            report = store.get_report(args.report_id)
            if report["day"] != now().date().isoformat():
                raise DataError("拒绝发送非今日的正式研究提醒，避免把过期候选当成当前信号")
            output(send(report,cfg,store))
        elif command == "test-mail":
            sample = None
            if args.send and args.mode == "demo-pair":
                demo_cfg = dict(cfg, provider="demo")
                snap = demo_snapshot()
                sample = run_engines(snap, stamp(snap["asof"]), demo_cfg)
            output(send_test_mail(cfg, check_only=not args.send, sample_report=sample))
        elif command == "evaluate":
            report = store.get_report(args.report_id)
            result = evaluate(report,read_json(args.outcomes),cfg)
            with store.db:
                store.db.execute("INSERT INTO evaluations VALUES (?,?,?)",(report["id"],iso(now()),canonical(result)))
            path = Path(cfg["reports_dir"])/report["day"]/report["id"]/"evaluation.json"
            write_json(path,result)
            output(result)
        elif command == 'statistics':
            from .evaluation import history_statistics
            result=history_statistics(store)
            write_json(Path(cfg['reports_dir'])/'forward-statistics.json',result)
            output(result)
        elif command == "history":
            rows = store.db.execute("SELECT id,day,provider,created_at,phase FROM reports ORDER BY rowid DESC LIMIT ?",(max(1,min(500,args.limit)),)).fetchall()
            output([dict(row) for row in rows])
    except (DataError, OSError, ValueError) as exc:
        print("错误：" + (str(exc) if isinstance(exc,DataError) else "本地文件、数值或配置无效；请检查路径和权限"),file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("已停止",file=sys.stderr)
        return 130
    finally:
        if provider and hasattr(provider,"close"):
            provider.close()
        if store:
            store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
