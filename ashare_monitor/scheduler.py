import fcntl
import logging
import signal
import time
from pathlib import Path
from .common import DataError, at, iso, now
from .engine import failure_report, run_engines
from .mail import preview, send

LOG = logging.getLogger(__name__)


def freeze(store, cfg, day, phase="frozen_0935"):
    existing = store.job(day, "frozen_0935")
    if existing:
        return store.get_report(existing["report_id"])
    cutoff = at(day, "09:35:00")
    snapshot = store.latest_snapshot(day, cfg["provider"], cutoff)
    if not snapshot:
        report = failure_report(day, cfg, "9:35之前没有收到可用行情快照；未用晚到数据改写9:35候选")
        sid = None
    else:
        sid, payload = snapshot
        try:
            report = run_engines(payload, cutoff, cfg)
        except DataError as exc:
            report = failure_report(day, cfg, str(exc))
    report = store.save_report(report, phase, sid)
    preview(report, cfg, store)
    store.job(day, "frozen_0935", {"report_id": report["id"], "status": report["status"],
        'preview_completed_at':now().isoformat(timespec='microseconds')})
    return report


def daemon(cfg, store, provider):
    if cfg["provider"] == "demo":
        raise DataError("自动交易日监控禁止使用 demo；先配置真实行情源")
    lock = open(Path(cfg["data_dir"]) / "scheduler.lock", "a+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        raise DataError("已有调度进程在运行") from None
    stopped = [False]
    def stop(*_):
        stopped[0] = True
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    LOG.info("调度已启动，时区 Asia/Shanghai；正式邮件 enabled=%s", cfg["email"].get("enabled"))
    next_poll = 0.
    next_score = 0.
    next_calendar = 0.
    calendar_day, calendar = None, None
    try:
        while not stopped[0]:
            current = now()
            day, clock = current.date().isoformat(), current.strftime("%H:%M:%S")
            if calendar_day != day:
                calendar, calendar_day, next_calendar = None, day, 0.
            if calendar is None and time.monotonic() >= next_calendar:
                try:
                    calendar = provider.calendar(day)
                    LOG.info("交易日历 %s open=%s", day, calendar["is_open"])
                except DataError as exc:
                    LOG.error("日历不可用，暂停选股：%s", exc)
                    next_calendar = time.monotonic() + 300
            if not calendar or not calendar["is_open"]:
                time.sleep(5)
                continue
            # Cold full-market minute history may take >1 hour; prepare early.
            if "07:30:00" <= clock < "09:29:30" and not store.job(day, "prepared"):
                retry = store.job(day, "prepare_retry") or {}
                if time.time() >= retry.get("after", 0):
                    try:
                        result = provider.prepare(day)
                        store.job(day, "prepared", result)
                        LOG.info("当日证券元数据就绪；分钟/日线覆盖另行核验")
                    except DataError as exc:
                        LOG.error("预热失败：%s", exc)
                        store.job(day, "prepare_retry", {"after": time.time()+300})
                time.sleep(5)
                continue
            if "07:30:00" <= clock < "09:20:00" and hasattr(provider,"warm_history") and store.job(day,"prepared"):
                retry=store.job(day,"data_warm_retry") or {}
                if time.time()>=retry.get("after",0):
                    try:
                        # Classifications go first, so a cold full-market history
                        # download cannot consume their entire preparation window.
                        topics=store.job(day,'topics_warmed')
                        topic_retry=store.job(day,'topics_retry') or {}
                        if (not topics or (topics.get('partial') and clock<'08:00:00')) and time.time()>=topic_retry.get('after',0):
                            result=provider.prepare_topics(day,stop_before=at(day,"08:00:00"))
                            store.job(day,"topics_warmed",result)
                            store.job(day,'topics_retry',{'after':time.time()+300})
                            LOG.info("概念预热：%s个板块 partial=%s",result.get("completed_boards"),result.get("partial"))
                            continue
                        history=store.job(day,'history_warmed')
                        history_retry=store.job(day,'history_retry') or {}
                        if (not history or not history.get('all_market_history_complete')) and time.time()>=history_retry.get('after',0):
                            result=provider.warm_history(day,stop_before=at(day,"09:20:00"))
                            store.job(day,"history_warmed",result)
                            store.job(day,'history_retry',{'after':time.time()+300})
                            LOG.info("历史预热：完整=%s 请求=%s 失败=%s",result.get("complete_history"),result.get("requested"),result.get("failed"))
                            continue
                    except DataError as exc:
                        LOG.error("资料预热未完成：%s",exc)
                        store.job(day,"data_warm_retry",{"after":time.time()+300})
            if "09:30:00" <= clock < "09:35:00" and time.monotonic() >= next_poll:
                started = time.monotonic()
                try:
                    if cfg["provider"]=="kaipanla":
                        if not provider.streaming:
                            provider.start_stream(day)
                            store.job(day,'opening_stream',{'stream_id':provider.stream_id,'started_at':iso(now())})
                    payload = provider.snapshot(current)
                    received = now()
                    # Keep fast discovery raw, but avoid serializing all historic
                    # minute/daily context once per second. Score snapshots use
                    # an independent, configurable cadence.
                    if cfg["provider"]=="kaipanla" and provider.last_scan and not provider.streaming:
                        store.save_scan(day,provider.last_scan,received)
                    score_due = time.monotonic() >= next_score
                    sid = store.snapshot(payload, cfg["provider"], received) if score_due else None
                    LOG.info("收到行情快照 %s，耗时 %.1fs", sid, time.monotonic()-started)
                    if score_due and received < at(day,"09:35:00"):
                        next_score = time.monotonic()+cfg.get("score_seconds",5)
                        # Evaluate every poll, not only at 09:35. Early incomplete
                        # windows remain missing rather than being extrapolated.
                        interim = run_engines(payload, received, cfg)
                        interim = store.save_report(interim,"poll",sid)
                        LOG.info("实时评分 A=%s B=%s",len(interim["engines"]["A"]),len(interim["engines"]["B"]))
                        if received >= at(day,"09:33:00") and not store.job(day,"checkpoint_0933"):
                            store.job(day,"checkpoint_0933",{"report_id":interim["id"]})
                except DataError as exc:
                    LOG.error("行情轮询失败：%s", exc)
                    store.job(day,"last_error",{"at":iso(now()),"error":str(exc)})
                next_poll = max(started+cfg["poll_seconds"],time.monotonic()+.1)
                continue
            if clock>="09:35:00" and cfg["provider"]=="kaipanla" and provider.streaming:
                provider.stop_stream(wait=True)
            if "09:35:00" <= clock <= "09:37:00" and not store.job(day,"frozen_0935"):
                report = freeze(store,cfg,day)
                LOG.info("9:35候选已冻结 status=%s A=%s B=%s",report["status"],len(report["engines"]["A"]),len(report["engines"]["B"]))
            if "09:36:00" <= clock <= "09:37:00" and store.job(day,"frozen_0935") and not store.job(day,"mail_attempted"):
                job = store.job(day,"frozen_0935")
                report = store.get_report(job["report_id"])
                try:
                    if cfg["email"].get("enabled"):
                        result = send(report,cfg,store)
                    else:
                        result = {"status":"preview_only", "reason":"正式邮件未启用"}
                    LOG.info("邮件处理结果：%s",result)
                    store.job(day,"mail_attempted",result)
                except DataError as exc:
                    LOG.error("正式邮件被安全门槛阻止：%s",exc)
                    store.job(day,"mail_attempted",{"status":"blocked","reason":str(exc)})
            if "15:15:00" <= clock <= "18:00:00" and hasattr(provider,"collect_outcomes") and not store.job(day,"evaluated"):
                frozen=store.job(day,"frozen_0935")
                retry=store.job(day,"evaluation_retry") or {}
                if frozen and time.time()>=retry.get("after",0):
                    from .evaluation import evaluate
                    from .common import write_json, canonical
                    try:
                        report=store.get_report(frozen["report_id"])
                        if report["status"]=="failed":
                            store.job(day,"evaluated",{"status":"skipped_failed_signal"})
                        else:
                            outcomes=provider.collect_outcomes(report)
                            result=evaluate(report,outcomes,cfg)
                            folder=Path(cfg["reports_dir"])/day/report["id"]
                            write_json(folder/"live_outcomes.json",outcomes)
                            write_json(folder/"evaluation.json",result)
                            with store.db:
                                store.db.execute("INSERT INTO evaluations VALUES (?,?,?)",(report["id"],iso(now()),canonical(result)))
                            from .evaluation import history_statistics
                            write_json(Path(cfg['reports_dir'])/'forward-statistics.json',history_statistics(store))
                            if result["pending"]:
                                store.job(day,"evaluation_retry",{"after":time.time()+300})
                            else:
                                store.job(day,"evaluated",{"report_id":report["id"],"rows":len(result["rows"])})
                    except DataError as exc:
                        LOG.error("后续路径评估失败：%s",exc)
                        store.job(day,"evaluation_retry",{"after":time.time()+300})
            # Do not send stale reports when the machine wakes up after the agreed window.
            if clock > "09:37:00" and not store.job(day,"missed_checked"):
                if not store.job(day,"frozen_0935"):
                    LOG.warning("错过今日开盘窗口，不事后补造9:35候选")
                store.job(day,"missed_checked",{"at":iso(current)})
            if clock>='09:35:00' and cfg['provider']=='kaipanla' and not store.job(day,'opening_acceptance'):
                from .acceptance import opening_acceptance
                from .common import write_json
                result=opening_acceptance(store,cfg,day)
                write_json(Path(cfg['reports_dir'])/day/'opening_acceptance.json',result)
                store.job(day,'opening_acceptance',{'status':result['status'],'checked_at':result['checked_at']})
                LOG.info('开盘采集验收：%s；未通过项=%s',result['status'],[k for k,v in result['checks'].items() if not v])
            time.sleep(.05 if "09:29:00" <= clock <= "09:37:00" else 10)
    finally:
        fcntl.flock(lock,fcntl.LOCK_UN)
        lock.close()
