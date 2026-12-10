"""Evaluation uses outcomes AFTER freezing candidates. Outcomes never enter the engines."""
from collections import defaultdict
from datetime import timedelta
from statistics import mean
from .common import DataError, at, iso, now, number, stamp


def history_statistics(store):
    """Deduplicated forward records only; demo/manual/poll runs never count."""
    import json
    groups=defaultdict(list)
    frozen=0;evaluated=0;pending_reports=0;failed_reports=0;no_candidate_days=0
    for row in store.db.execute('''SELECT r.payload AS report,e.payload AS evaluation
        FROM reports r LEFT JOIN evaluations e ON e.rowid=(
            SELECT max(rowid) FROM evaluations WHERE report_id=r.id)
        WHERE r.phase='frozen_0935' ORDER BY r.day'''):
        report=json.loads(row['report'])
        if report.get('mode')!='live':continue
        frozen+=1
        if report.get('status')=='failed':failed_reports+=1;continue
        if not any(report['engines'].values()):no_candidate_days+=1
        result=json.loads(row['evaluation']) if row['evaluation'] else None
        if not result or result.get('mode')!='live':pending_reports+=1;continue
        evaluated+=1
        if result.get('pending'):pending_reports+=1
        seen=set()
        for item in result.get('rows',[]):
            key=(item['engine'],item['code'])
            if key in seen:continue
            seen.add(key)
            groups[(item['engine'],item.get('band', item.get('score_band', '未分类')),item['environment'])].append(item)
    summary=[]
    for (engine,band,environment),items in sorted(groups.items()):
        summary.append({'engine':engine,'band':band,'environment':environment,'samples':len(items),
            'limit_hit_rate':mean(x['hit_limit'] for x in items),
            'follow_success_rate':mean(x['follow_success'] for x in items)})
    return {'mode':'live_forward_records_only','generated_at':iso(now()),'frozen_reports':frozen,
        'evaluated_reports':evaluated,'pending_reports':pending_reports,'failed_reports':failed_reports,
        'no_candidate_days':no_candidate_days,'summary':summary,'real_backtest_verified':False,
        'note':'仅统计真实冻结报告的最新一次后续评估，合成/手动/轮询报告排除；样本少或资料不完整时不能用于校准概率，且不是可成交收益。'}


def evaluate(report, outcomes, cfg):
    if report["mode"] != outcomes.get("mode"):
        raise DataError("真实候选不得使用模拟结果评估，反之亦然")
    if report["status"] == "failed":
        raise DataError("不能评估数据失败报告")
    cutoff = stamp(report["asof"])
    indexed = {}
    for row in outcomes.get("stocks", []):
        if row.get("day") != report["day"]:
            continue
        if row.get("code") in indexed:
            raise DataError("结果文件有重复股票")
        indexed[row["code"]] = row
    rows, pending = [], []
    for engine in ("A", "B"):
        for candidate in report["engines"][engine]:
            outcome = indexed.get(candidate["code"])
            if not outcome or not outcome.get("complete_session") or stamp(outcome.get("end")) < at(report["day"], "15:00:00"):
                pending.append({"engine": engine, "code": candidate["code"], "reason": "缺少完整后续交易时段"})
                continue
            bars = sorted(outcome.get("bars", []), key=lambda x: x.get("start", ""))
            if not bars:
                pending.append({"engine": engine, "code": candidate["code"], "reason": "结果路径为空"})
                continue
            valid = True
            for bar in bars:
                if (stamp(bar.get("start")) < cutoff or stamp(bar.get("end")) > at(report["day"], "15:00:00")
                        or stamp(bar["end"]) <= stamp(bar["start"])
                        or any(not number(bar.get(f)) or bar[f] <= 0 for f in ("high", "low", "close"))
                        or (bar.get("open") is not None and (not number(bar["open"]) or bar["open"]<=0))
                        or bar["high"] < max(bar.get("open") or bar["close"],bar["close"])
                        or bar["low"] > min(bar.get("open") or bar["close"],bar["close"])):
                    valid = False
                    break
            if not valid:
                raise DataError("结果路径包含发现前数据、跨日数据或无效 OHLC")
            if any(stamp(a["end"]) > stamp(b["start"]) for a,b in zip(bars,bars[1:])):
                raise DataError("结果路径区间重叠")
            if report['mode']=='live':
                expected=set();t=at(report['day'],'09:30:00')
                while t<at(report['day'],'15:00:00'):
                    if t>=cutoff and (t<at(report['day'],'11:30:00') or t>=at(report['day'],'13:00:00')):
                        expected.add(iso(t))
                    t+=timedelta(minutes=1)
                if ({iso(stamp(b['start'])) for b in bars}!=expected or
                        any(stamp(b['end'])-stamp(b['start'])!=timedelta(minutes=1) for b in bars)):
                    pending.append({'engine':engine,'code':candidate['code'],'reason':'真实结果路径缺根；不信任complete_session自声明'})
                    continue
            price = candidate["quote"]["price"]
            preclose = candidate["quote"]["pre_close"]
            limit = candidate["quote"]["upper_limit"]
            hits = [b for b in bars if b["high"] >= limit - .005]
            peak, drawdown_lower, drawdown_upper = price, 0., 0.
            for b in bars:
                # OHLC cannot tell whether the within-bar high preceded the low.
                drawdown_lower = max(drawdown_lower, max(0., (peak-b["low"])/peak))
                upper_peak = max(peak,b["high"])
                drawdown_upper = max(drawdown_upper,(upper_peak-b["low"])/upper_peak)
                peak = upper_peak
            highest = max(b["high"] for b in bars)
            score = candidate.get('score')
            if candidate.get('primary_rule'):
                label = dict(band=candidate['primary_rule'] + ' / ' + candidate['alert_status'],
                             primary_rule=candidate['primary_rule'], alert_status=candidate['alert_status'])
            else:
                band = '%d-%d' % (min(90,int(score//10)*10), min(100,int(score//10)*10+10)) if number(score) else '未分类'
                label = dict(score=score, score_band=band, band=band)
            rows.append({"engine": engine, "code": candidate["code"], **label,
                         "environment": report.get("environment","unknown"), "hit_limit": bool(hits),
                         "highest_gain_from_preclose_pct": (highest/preclose-1)*100,
                         "highest_gain_after_signal_pct": (highest/price-1)*100,
                         "max_drawdown_lower_pct": drawdown_lower*100, "max_drawdown_upper_pct": drawdown_upper*100,
                         "minutes_to_limit_lower": (stamp(hits[0]["start"])-cutoff).total_seconds()/60 if hits else None,
                         "minutes_to_limit_upper": (stamp(hits[0]["end"])-cutoff).total_seconds()/60 if hits else None,
                         "follow_success": (highest/price-1)*100 >= cfg["follow_success_pct"]})
    groups = defaultdict(list)
    for row in rows:
        groups[(row["engine"],row["band"],row["environment"])].append(row)
    summary = []
    for (engine, band, environment), items in sorted(groups.items()):
        summary.append({"engine": engine, "band": band, "environment": environment, "samples": len(items),
                        "limit_hit_rate": mean(x["hit_limit"] for x in items),
                        "follow_success_rate": mean(x["follow_success"] for x in items),
                        "mean_highest_after_signal_pct": mean(x["highest_gain_after_signal_pct"] for x in items),
                        "mean_drawdown_upper_pct": mean(x["max_drawdown_upper_pct"] for x in items)})
    return {"report_id": report["id"], "evaluated_at": iso(now()), "mode": report["mode"], "source": outcomes.get("source"),
            "rows": rows, "pending": pending, "summary": summary,
            "real_backtest_verified": False,
            "point_in_time_report_evaluated": bool(rows) and not pending,
            "notes": ["合成样本结果仅验证程序，不证明策略有效。" if report["mode"]=="demo" else "仅评估已留档的当时可得候选，不能代表总体策略收益。",
                      "涨停命中=发现后价格曾触及当日官方涨停价，不等于收盘封板。",
                      "分钟OHLC的最大回撤、首次触及时间输出上下界，不伪造逐笔精度。",
                      "后续涨幅达标=发现后最高涨幅达到配置的 %.2f%%；不包含成交可实现性、费用与滑点。" % cfg["follow_success_pct"]]}
