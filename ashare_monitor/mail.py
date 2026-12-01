import hashlib
import html
import os
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path
from string import Template
from .common import DataError, canonical, digest, iso, now, write_json

TEMPLATE = Path(__file__).resolve().parent / "templates" / "email.html"
NAMES = {"A": "潜在涨停股", "B": "板块补涨股"}


def esc(value):
    return html.escape(str(value), quote=True)


def fmt(value, suffix="", decimals=2):
    return (format(value, ",." + str(decimals) + "f") + suffix) if isinstance(value, (int, float)) else "缺失"


def money(value):
    return fmt(value/100000000, "亿元") if isinstance(value, (int, float)) else "缺失"


def stock_html(item):
    q, f = item["quote"], item["features"]
    fund = f["fundamentals"]
    flow = f["flow"]
    sector = item.get("sector")
    rows = [
        ("价格 / 涨幅", fmt(q["price"], "元") + " / " + fmt(f["gain_pct"], "%")),
        ("总市值 / 流通市值", money(fund.get("total_mv")) + " / " + money(fund.get("circulating_mv"))),
        ("同窗累计量比 [09:30,09:33)", fmt(f["volume_ratio_0933"], "倍") + "（今日 " + fmt(f["current_volume_0933"], "股",0) + " / 上一交易日 " + fmt(f["previous_volume_0933"],"股",0) + "）"),
        ("9:33 单分钟量比 [09:33,09:34)", fmt(f["minute_0933_ratio"], "倍")),
        ("MA5 / MA10 成交量", fmt(f["ma5_ma10"], "倍") + "；MA5日变化 " + fmt(f["ma5_change_pct"], "%")),
        ("5日成交量标准化回归斜率", fmt(f["daily_volume_slope_normalized"], "/日",4)),
        ("价格斜率 / 冲高回落", fmt(f["price_slope_pct_per_min"], "%/分钟") + " / " + fmt(f["pullback_pct"], "%")),
        ("换手率", fmt(q.get("turnover_pct"), "%")),
        ("资金", (fmt(flow["net_inflow"], "元") + "；" + ("供应商估算" if flow["kind"]=="vendor_estimate" else "成交分类算法") + "；" + flow["source"]) if flow else "缺失：未获得资金数据权限"),
        ("市场 / 行业", item["market"] + " / " + str(item.get("industry") or "缺失")),
        ("东方财富概念", "、".join(item.get("eastmoney_concepts", [])) or "缺失"),
        ("同花顺概念", "、".join(item.get("ths_concepts", [])) or "缺失"),
        ("开盘啦题材", "、".join(item.get("kaipanla_concepts", [])) or "缺失"),
        ("新浪概念", "、".join(item.get("sina_concepts", [])) or "缺失"),
        ("产业链标签", "、".join(item.get("chains", [])) or "缺失（仅标签不作为业务证据）"),
        ("距离涨停空间 / 涨停价", fmt(f["limit_space_pct"], "%") + " / " + fmt(q["upper_limit"], "元")),
        ("股东人数 / 前十大流通股东比例", fmt(fund.get("shareholder_count"), "户",0) + " / " + fmt(fund.get("top10_float_ratio")*100 if fund.get("top10_float_ratio") is not None else None, "%")),
        ("低频数据报告期 / 发布时间", str(fund.get("report_period") or "缺失") + " / " + str(fund.get("published_at") or "缺失")),
        ("板块表现", (sector["name"] + "；均涨幅 " + fmt(sector["mean_gain_pct"],"%") + "；上涨 %s/下跌 %s/涨停 %s；有效样本 %s" % (sector["up"],sector["down"],sector["limit_count"],sector["members"])) if sector else "缺失"),
    ]
    if item.get("relationships"):
        rows.append(("与龙头的关联", "；".join(item["relationships"])))
    score = " / ".join("%s %s/%s" % (key, v["points"], v["maximum"]) for key, v in item["breakdown"].items())
    body = '<section style="border-top:1px solid #d9e2ed;margin-top:24px;padding-top:18px">'
    body += '<h3 style="font-size:19px;margin:0">%s %s · %.1f分 <span style="font-size:13px;font-weight:normal">输入覆盖 %.0f%%</span></h3>' % (esc(item["code"]),esc(item["name"]),item["score"],item["confidence"]*100)
    body += '<table style="border-collapse:collapse;table-layout:fixed;width:100%;font-size:13px"><tbody>'
    for label, value in rows:
        body += '<tr><th scope="row" style="text-align:left;vertical-align:top;padding:7px 10px 7px 0;border-bottom:1px solid #edf1f5;width:34%%;color:#53677d">%s</th><td style="padding:7px 0;border-bottom:1px solid #edf1f5;word-break:break-word">%s</td></tr>' % (esc(label),esc(value))
    body += '</tbody></table><p><strong>触发理由：</strong>%s</p><p style="font-size:12px">%s</p>' % (esc("；".join(item["reasons"])),esc(score))
    for catalyst in f["catalysts"]:
        body += '<p style="font-size:12px">催化来源：<a href="%s">%s</a> · %s · %s</p>' % (esc(catalyst["url"]), esc(catalyst["title"]), esc(catalyst["source"]),esc(catalyst["published_at"]))
    for evidence in item.get("relationship_evidence", []):
        body += '<p style="font-size:12px">业务关联证据：%s · %s</p>' % (esc(evidence["source"]), esc(evidence["published_at"]))
    body += '<p style="font-size:12px;color:#7b511e"><strong>风险：</strong>%s</p></section>' % esc("；".join(item["risks"]))
    return body


def render(report, engine):
    title = "A股开盘异动监控｜%s｜%s" % (report["day"], NAMES[engine])
    if report["mode"] == "demo":
        title = "[模拟演示·禁止实盘] " + title
    if report["status"] == "failed":
        title = "[数据异常] " + title
    items = report["engines"][engine]
    if report["status"] == "failed":
        content = "<h2>本轮无法完成有效筛选</h2><p>数据源或监控过程异常。这不表示市场没有候选，请排查数据权限、时效或覆盖率。</p>"
    elif not items and report["status"]=="partial":
        content = "<h2>分钟数据尚不完整，不能形成全市场无候选结论</h2><p>已取得完整输入的证券中暂无符合条件者；其他证券仍待补齐，不将采集缺口解释为没有异动。</p>"
    elif not items:
        content = "<h2>本日没有符合阈值的有效候选</h2><p>不降低标准、不凑数量。缺失或未授权的数据不会被补造。</p>"
    elif engine == "A":
        content = "".join(stock_html(item) for item in items)
    else:
        groups = {}
        for item in items:
            key = (item["leader_code"], item["leader_name"], item["sector"]["name"])
            groups.setdefault(key, []).append(item)
        content = ""
        for (code, name, sector), group in groups.items():
            lead = group[0]
            content += '<h2 style="margin-top:30px">%s · 触发龙头 %s %s</h2><p>龙头行业：%s；概念：%s</p>' % (esc(sector),esc(code),esc(name),esc(lead.get("leader_industry") or "缺失"),esc("、".join(lead["leader_concepts"])))
            content += "".join(stock_html(item) for item in group)
    banner = "模拟演示：全部证券和数据均为虚构，仅用于软件验收。" if report["mode"] == "demo" else "独立研究筛选 · %s 个候选 · 非交易指令" % len(items)
    if report["status"]=="partial":
        banner += "；仅覆盖完整输入样本，尚非全市场完整选股结果"
    warnings = "".join('<p style="color:#7b511e">提示：%s</p>' % esc(x) for x in report.get("warnings", []))
    body = Template(TEMPLATE.read_text(encoding="utf-8")).substitute(
        title=esc(title), banner=esc(banner), asof=esc(report["asof"]), data_asof=esc(report.get("data_asof") or "不可用"),
        previous=esc(report.get("previous_trade_day") or "不可用"), source=esc(report["source"]),
        coverage=esc("%s/%s，%.1f%%" % (report["received_stocks"],report["expected_stocks"],report["coverage"]*100)),
        warnings=warnings, content=content, disclaimer=esc(report["disclaimer"]))
    text = title + "\n决策时间：" + report["asof"] + "\n数据来源：" + report["source"] + "\n" + banner + "\n"
    for item in items:
        text += "%s %s %.1f分；涨幅%.2f%%；量比%s；风险：%s\n" % (item["code"],item["name"],item["score"],item["features"]["gain_pct"],fmt(item["features"]["volume_ratio_0933"]),"；".join(item["risks"]))
    if not items:
        text += "数据不完整或异常，不能判断全市场无候选。\n" if report["status"] in ("failed","partial") else "没有符合阈值的有效候选。\n"
    text += "\n" + "\n".join(report.get("warnings", [])) + "\n" + report["disclaimer"]
    return title, text, body


def settings(cfg, require=False):
    recipients = [x.strip() for x in os.getenv("MAIL_TO", "").split(",") if x.strip()]
    try:
        port = int(os.getenv("SMTP_PORT") or cfg["email"]["port"])
    except ValueError:
        raise DataError("SMTP_PORT 必须为整数") from None
    values = {"host": os.getenv("SMTP_HOST", ""), "port": port, "ssl": bool(cfg["email"].get("ssl", True)),
              "user": os.getenv("SMTP_USER", ""), "sender": os.getenv("MAIL_FROM", ""), "recipients": recipients}
    if any("\r" in str(v) or "\n" in str(v) for v in list(values.values()) + recipients):
        raise DataError("邮件配置不得含换行")
    if require and (not all(values[k] for k in ("host", "user", "sender", "recipients")) or not os.getenv("SMTP_PASSWORD")):
        raise DataError("缺少 SMTP_HOST/USER/PASSWORD、MAIL_FROM 或 MAIL_TO")
    if require and any("@" not in addr for addr in recipients + [values["sender"]]):
        raise DataError("发件或收件邮箱格式无效")
    return values


def approval_fingerprint(cfg):
    safe_config = {k: v for k, v in cfg.items() if k not in ("data_dir", "reports_dir")}
    return digest({"mail": settings(cfg), "config": safe_config,
                   "template_sha256": hashlib.sha256(TEMPLATE.read_bytes()).hexdigest()})


def preview(report, cfg, store):
    folder = Path(cfg["reports_dir"]) / report["day"] / report["id"]
    folder.mkdir(parents=True, exist_ok=True)
    for engine in ("A", "B"):
        title, text, body = render(report, engine)
        (folder / (engine + ".html")).write_text(body, encoding="utf-8")
        (folder / (engine + ".txt")).write_text(text, encoding="utf-8")
    write_json(folder / "report.json", report)
    fingerprint = approval_fingerprint(cfg)
    store.cache_set("last_preview", {"report_id": report["id"], "fingerprint": fingerprint,
                                      "created_at": iso(now()), "folder": str(folder)})
    return folder


def approve(cfg, store, confirmed=False):
    if not confirmed:
        raise DataError("请先阅读 A.html 与 B.html；由你本人确认后运行 approve-preview --confirm")
    if not cfg["email"].get("enabled"):
        raise DataError("先配置真实邮箱并启用 email.enabled，再重新生成预览并确认")
    settings(cfg, require=True)
    last = store.cache_get("last_preview")
    fingerprint = approval_fingerprint(cfg)
    if not last or last["fingerprint"] != fingerprint:
        raise DataError("当前收件配置或模板/策略没有对应预览；请先重新 preview")
    with store.db:
        store.db.execute("INSERT OR REPLACE INTO approvals VALUES (?,?)", (fingerprint, iso(now())))


def send(report, cfg, store):
    if report["mode"] != "live":
        raise DataError("模拟数据邮件禁止发送，只能本地预览")
    if not cfg["email"].get("enabled"):
        raise DataError("正式发送未启用；当前仅生成本地预览")
    mail = settings(cfg, require=True)
    fingerprint = approval_fingerprint(cfg)
    if not store.db.execute("SELECT 1 FROM approvals WHERE fingerprint=?", (fingerprint,)).fetchone():
        raise DataError("尚未确认当前邮件预览，或收件人/配置/模板已变化；拒绝发送")
    target = digest(mail)
    result = {}
    for engine in ("A", "B"):
        if not store.claim_delivery(report["day"], engine, target, report["id"]):
            result[engine] = "skipped_existing_delivery (sent/sending/uncertain；需人工检查)"
            continue
        title, text, body = render(report, engine)
        message = EmailMessage()
        message["Subject"], message["From"], message["To"] = title, mail["sender"], ", ".join(mail["recipients"])
        message["Date"], message["Message-ID"] = formatdate(localtime=False), make_msgid(domain="research.local")
        message.set_content(text)
        message.add_alternative(body, subtype="html")
        try:
            if mail["ssl"]:
                connection = smtplib.SMTP_SSL(mail["host"], mail["port"], timeout=25, context=ssl.create_default_context())
            else:
                connection = smtplib.SMTP(mail["host"], mail["port"], timeout=25)
            with connection:
                if not mail["ssl"]:
                    connection.ehlo()
                    connection.starttls(context=ssl.create_default_context())
                    connection.ehlo()
                connection.login(mail["user"], os.environ["SMTP_PASSWORD"])
                refused = connection.send_message(message)
                if refused:
                    raise DataError("部分收件人被拒绝，需人工核验；不会自动重发")
            store.delivery_status(report["day"], engine, target, "sent")
            result[engine] = "sent"
        except (OSError, smtplib.SMTPException, DataError):
            store.delivery_status(report["day"], engine, target, "uncertain")
            result[engine] = "uncertain (请核验邮箱和 SMTP 服务日志，不自动重发)"
    return result
