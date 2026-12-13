from contextlib import contextmanager
import fcntl
import hashlib
import json
import math
import os
from datetime import datetime, date, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")

class DataError(Exception):
    """An actionable data/configuration failure, with no secret-bearing payload."""


@contextmanager
def live_process_lock(data_dir, owner):
    path = Path(data_dir) / "scheduler.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise DataError(f"已有实盘进程运行，无法启动 {owner}（{path}）") from None
        yield  # Closing the descriptor releases the lock, including on exceptions.


def now():
    return datetime.now(TZ)


def stamp(value):
    if isinstance(value, datetime):
        result = value
    else:
        try:
            result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            raise DataError("时间必须为带时区的 ISO 8601 时间") from None
    if result.tzinfo is None:
        raise DataError("时间缺少时区；请使用 +08:00")
    return result.astimezone(TZ)


def at(day, clock):
    return datetime.combine(date.fromisoformat(str(day)), time.fromisoformat(clock), TZ)


def iso(value):
    return value.astimezone(TZ).isoformat(timespec="seconds")


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def read_json(path):
    try:
        with open(path, encoding="utf-8") as stream:
            return json.load(stream, parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    except (OSError, ValueError):
        raise DataError("无法读取有效 JSON：" + str(path)) from None


def write_json(path, data):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(target.suffix + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    temporary.replace(target)


def number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def clamp(value, lower=0.0, upper=1.0):
    return max(lower, min(upper, value))


def load_env(path):
    if not path:
        return
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise DataError("环境文件必须使用 KEY=VALUE，不执行 shell 语句")
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if not key.replace("_", "").isalnum():
            raise DataError("无效环境变量名")
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key, value)


def load_config(path):
    cfg = read_json(path)
    root = Path(path).resolve().parent
    cfg.setdefault("provider", "demo")
    for field, default in (("data_dir", "data"), ("reports_dir", "reports")):
        cfg.setdefault(field, default)
        cfg[field] = str((root / cfg[field]).resolve())
    if cfg.get('calendar_file'):
        cfg['calendar_file'] = str((root / cfg['calendar_file']).resolve())
    anomaly = cfg.setdefault('anomaly', {})
    for key, value in {'rules_version':'2026-07-06', 'mainboard_only':True, 'near_trigger_price_pct':2.,
                       'index_scenarios':[-1.,0.,1.], 'push_all_triggered':True, 'push_near_trigger':True}.items():
        anomaly.setdefault(key, value)
    if anomaly['rules_version'] != '2026-07-06' or anomaly['push_all_triggered'] is not True:
        raise DataError('仅支持 2026-07-06 规则；已触发证券不可关闭推送')
    if (not number(anomaly['near_trigger_price_pct']) or anomaly['near_trigger_price_pct'] < 0 or
            not isinstance(anomaly['index_scenarios'], list) or
            any(not number(s) or s <= -100 for s in anomaly['index_scenarios'])):
        raise DataError('异动预警距离或指数情景无效')
    rqsdk = cfg.setdefault('rqsdk', {})
    for key,value in {'username_env':'RQDATAC_USERNAME','password_env':'RQDATAC_PASSWORD','uri_env':'RQDATAC_URI',
                      'license_env':'RQDATAC_LICENSE','history_days':45,'timeout':20}.items():
        rqsdk.setdefault(key,value)
    cfg.setdefault('poll_seconds', 1)
    cfg.setdefault('max_quote_age_seconds', 60)
    cfg.setdefault('min_market_coverage', .9)
    cfg.setdefault('follow_success_pct', 3.)
    cfg.setdefault('email', {'enabled':False,'port':465,'ssl':True})
    if not number(cfg['min_market_coverage']) or not 0 < cfg['min_market_coverage'] <= 1:
        raise DataError('min_market_coverage 必须在 (0, 1] 之间')
    if not number(cfg["poll_seconds"]) or cfg["poll_seconds"] < 1:
        raise DataError("轮询间隔不得小于1秒；使用独立后台采集与全局限速")
    cfg.setdefault("score_seconds", 5)
    if not number(cfg["score_seconds"]) or cfg["score_seconds"] < cfg["poll_seconds"]:
        raise DataError("评分周期必须不短于行情轮询周期")
    return cfg


def trade_day(calendar, day):
    records = [x for x in calendar if x.get("date") == day]
    if len(records) != 1 or type(records[0].get("is_open")) is not bool:
        raise DataError("交易日历缺失或重复，拒绝按自然日猜测交易日：" + day)
    item = records[0]
    previous = item.get("previous")
    if item["is_open"] and (not previous or previous >= day):
        raise DataError("交易日历缺少有效的上一交易日")
    return item


def listing_age(stock, day):
    """Use a reported IPO date, or a conservative observed-history age bound.

    The first observed trade is not relabeled as an IPO date. It only proves the
    instrument has existed for at least this long; unknown stays unknown.
    """
    value=stock.get("listing_date") or stock.get("first_verified_history_date")
    try:
        return (date.fromisoformat(day)-date.fromisoformat(value)).days
    except (ValueError,TypeError):
        return None
