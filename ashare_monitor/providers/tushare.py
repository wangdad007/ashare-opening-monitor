"""Documented Tushare Pro HTTPS APIs only; all permissions belong to the user.

Minute label semantics are deliberately not guessed: the user must confirm them.
Historic per-symbol minute downloads are prewarmed, NEVER performed in the hot loop.
"""
import os
from datetime import datetime, timedelta
from pathlib import Path
from ..common import DataError, TZ, at, iso, now, read_json, stamp, trade_day
from .http import JsonClient


def dayfmt(day):
    return day.replace("-", "")


def datefmt(day):
    return datetime.strptime(day, "%Y%m%d").date().isoformat()


class TushareProvider:
    name = "tushare"
    def __init__(self, cfg, store):
        self.cfg, self.store = cfg, store
        self.settings = cfg["tushare"]
        self.token = os.getenv(self.settings["token_env"], "")
        if not self.token:
            raise DataError("缺少 TUSHARE_TOKEN；实时日线、实时分钟、历史分钟需分别获得授权")
        self.http = JsonClient(self.settings["min_request_interval"], self.settings["timeout"])

    def call(self, name, fields="", **params):
        result = self.http.request("https://api.tushare.pro", {"api_name": name, "token": self.token,
                                                              "params": params, "fields": fields})
        if not isinstance(result, dict) or result.get("code") != 0:
            code = result.get("code", "unknown") if isinstance(result, dict) else "unknown"
            raise DataError("Tushare " + name + " 调用失败，状态码 " + str(code) + "；请核验对应接口权限和额度")
        data = result.get("data") or {}
        fields, items = data.get("fields", []), data.get("items", [])
        if not isinstance(fields, list) or not isinstance(items, list):
            raise DataError("Tushare 响应结构异常")
        return [dict(zip(fields, row)) for row in items]

    def all_rows(self, name, fields="", **params):
        rows, seen = [], set()
        for offset in range(0, 100000, 5000):
            page = self.call(name, fields, limit=5000, offset=offset, **params)
            signature = str(page[:1])
            if page and signature in seen:
                raise DataError(name + " 分页返回重复内容，拒绝使用不完整全市场数据")
            seen.add(signature)
            rows.extend(page)
            if len(page) < 5000:
                return rows
        raise DataError(name + " 分页超过安全上限")

    def calendar_rows(self, day):
        key = "tushare:calendar:" + day
        cached = self.store.cache_get(key)
        if cached:
            return cached
        result = self.call("trade_cal", "cal_date,is_open,pretrade_date", exchange="SSE",
                           start_date=dayfmt((datetime.fromisoformat(day) - timedelta(days=45)).date().isoformat()),
                           end_date=dayfmt(day))
        rows = [{"date": datefmt(x["cal_date"]), "is_open": bool(x["is_open"]),
                 "previous": datefmt(x["pretrade_date"])} for x in result]
        self.store.cache_set(key, rows)
        return rows

    def calendar(self, day):
        return trade_day(self.calendar_rows(day), day)

    def check_semantics(self):
        if self.settings["minute_label"] not in ("start", "end") or os.getenv("MINUTE_SEMANTICS_CONFIRMED") != "1":
            raise DataError("须先核实分钟标签是 start/end、首根是否为集合竞价；配置 minute_label 并设置 MINUTE_SEMANTICS_CONFIRMED=1")

    def normalize_bar(self, row, available_at):
        label = stamp(str(row.get("trade_time") or row.get("time")) + "+08:00")
        start = label - timedelta(minutes=1) if self.settings["minute_label"] == "end" else label
        end = start + timedelta(minutes=1)
        return {"start": iso(start), "end": iso(end), "open": row["open"], "close": row["close"],
                "high": row["high"], "low": row["low"], "volume": row["vol"], "amount": row["amount"],
                "available_at": iso(available_at)}

    def prepare(self, day):
        self.check_semantics()
        calendar = self.calendar(day)
        if not calendar["is_open"]:
            return {"status": "closed", "day": day}
        previous = calendar["previous"]
        key = "tushare:prepared:" + day
        old = self.store.cache_get(key)
        if old:
            return {"status": "cached", "stocks": len(old["stocks"]), "previous": previous}
        basic = self.all_rows("stock_basic", "ts_code,name,market,industry,list_date,list_status", list_status="L")
        if not basic:
            raise DataError("stock_basic 返回空股票池")
        dates = sorted(x["date"] for x in self.calendar_rows(day) if x["is_open"] and x["date"] < day)[-12:]
        if len(dates) < 10:
            raise DataError("交易日历不足十个历史交易日")
        historical = {}
        for hist_day in dates:
            dkey = "tushare:daily:" + hist_day
            rows = self.store.cache_get(dkey)
            if rows is None:
                rows = self.all_rows("daily", "ts_code,trade_date,close,high,vol,amount", trade_date=dayfmt(hist_day))
                self.store.cache_set(dkey, rows)
            for row in rows:
                historical.setdefault(row["ts_code"], []).append({"date": hist_day, "close": row["close"],
                    "high": row["high"], "volume": row["vol"] * 100, "amount": row["amount"] * 1000,
                    "available_at": iso(at(hist_day, "23:59:59"))})
        fundamentals = self.all_rows("daily_basic", "ts_code,total_mv,circ_mv,float_share,free_share", trade_date=dayfmt(previous))
        f_lookup = {x["ts_code"]: x for x in fundamentals}
        limits = self.all_rows("stk_limit", "ts_code,up_limit", trade_date=dayfmt(day))
        limit_lookup = {x["ts_code"]: x["up_limit"] for x in limits}
        reference_path = Path(self.settings["reference_file"])
        reference = read_json(reference_path) if reference_path.exists() else {"stocks": {}, "relationships": []}
        stocks = []
        completed = 0
        for item in basic:
            code = item["ts_code"]
            # Avoid unnecessary calls for instruments that the engine excludes anyway.
            if not ((code.endswith(".SH") and code.startswith(("600", "601", "603", "605", "688", "689")))
                    or (code.endswith(".SZ") and code.startswith(("000", "001", "002", "003", "300", "301", "302")))
                    or code.endswith(".BJ")):
                continue  # A shares only: exclude B shares, funds, bonds and indices.
            listing = datefmt(item["list_date"])
            age = (datetime.fromisoformat(day) - datetime.fromisoformat(listing)).days
            if "ST" in item["name"].upper() or "退" in item["name"] or age < self.cfg["min_listing_days"]:
                continue
            mkey = "tushare:opening-minutes:" + previous + ":" + code + ":" + self.settings["minute_label"]
            minutes = self.store.cache_get(mkey)
            if minutes is None:
                raw = self.call("stk_mins", ts_code=code, freq="1min", start_date=previous + " 09:29:00", end_date=previous + " 09:36:00")
                minutes = [self.normalize_bar(x, now()) for x in raw]
                # Historical values are known now, not at their historical bar end.
                self.store.cache_set(mkey, minutes)
            market = "BSE" if code.endswith(".BJ") else "STAR" if code.startswith(("688", "689")) else "CHINEXT" if code.startswith(("300", "301", "302")) else "MAIN"
            fund = f_lookup.get(code, {})
            extra = reference.get("stocks", {}).get(code, {})
            refs = extra.get("classification", {})
            # Imported classifications must carry their own knowledge timestamp/source.
            classified = bool(refs.get("source") and refs.get("available_at"))
            stocks.append({"code": code, "name": item["name"], "market": market, "industry": item.get("industry"),
                "eastmoney_concepts": refs.get("eastmoney_concepts", []) if classified else [],
                "ths_concepts": refs.get("ths_concepts", []) if classified else [],
                "chains": refs.get("chains", []) if classified else [], "classification": refs if classified else {},
                "listing_date": listing, "st": False, "suspended": False, "delisted": False, "special_rules": False,
                "metadata_available_at": iso(now()), "minutes": minutes, "daily": historical.get(code, []),
                "upper_limit": limit_lookup.get(code),
                "fundamentals": {"total_mv": fund.get("total_mv", 0) * 10000 if fund.get("total_mv") else None,
                                 "circulating_mv": fund.get("circ_mv", 0) * 10000 if fund.get("circ_mv") else None,
                                 "free_float_shares": fund.get("free_share", 0) * 10000 if fund.get("free_share") else None,
                                 "float_shares": fund.get("float_share", 0) * 10000 if fund.get("float_share") else None,
                                 "report_period": previous, "published_at": iso(now()), "source": "Tushare daily_basic（上一交易日）"},
                "disclosures": extra.get("disclosures", []), "fund_flow": None,
                "catalysts": extra.get("catalysts", []), "events": []})
            completed += 1
            if completed % 100 == 0:
                import logging
                logging.getLogger(__name__).info("历史分钟预热进度 %s/%s", completed, len(basic))
        if not stocks:
            raise DataError("预热后股票池为空")
        data = {"stocks": stocks, "calendar": self.calendar_rows(day), "relationships": reference.get("relationships", []), "expected": len(stocks)}
        self.store.cache_set(key, data)
        return {"status": "ready", "stocks": len(stocks), "previous": previous,
                "warning": "资金流、东方财富/同花顺映射、产业链/公告需单独授权或提供带来源与时间戳的 reference.json"}

    def snapshot(self, asof):
        self.check_semantics()
        day = asof.date().isoformat()
        prepared = self.store.cache_get("tushare:prepared:" + day)
        if not prepared:
            raise DataError("今日数据尚未预热；必须提前执行 prepare，禁止在开盘热路径逐股下载历史分钟")
        codes = [x["code"] for x in prepared["stocks"]]
        size = min(500, max(1, int(self.settings["batch_size"])))
        quotes, minute_rows = {}, {}
        for start in range(0, len(codes), size):
            batch = ",".join(codes[start:start+size])
            for row in self.call("rt_k", "ts_code,name,pre_close,high,open,close,vol,amount,trade_time", ts_code=batch):
                quotes[row["ts_code"]] = row
            rows = self.call("rt_min", ts_code=batch, freq="1MIN")
            if len(rows) >= 1000:
                raise DataError("rt_min 达到1000行上限，可能截断；降低 batch_size 后重试，不使用截断行情")
            for row in rows:
                minute_rows.setdefault(row["ts_code"], []).append(row)
        received = now()
        stocks = []
        for original in prepared["stocks"]:
            code = original["code"]
            row = quotes.get(code)
            if not row:
                continue
            item = dict(original)
            mkey = "tushare:live-minutes:" + day + ":" + code
            accumulated = {x["start"]: x for x in (self.store.cache_get(mkey) or [])}
            for raw in minute_rows.get(code, []):
                bar = self.normalize_bar(raw, received)
                # Keep first-seen version: later corrections cannot rewrite a prior decision.
                if stamp(bar["end"]) <= received:
                    accumulated.setdefault(bar["start"], bar)
            self.store.cache_set(mkey, list(accumulated.values()))
            item["minutes"] = original["minutes"] + list(accumulated.values())
            value = row.get("trade_time")
            if not value:
                continue  # Never fabricate a timestamp for an undated quote.
            if len(str(value)) <= 8:
                value = day + " " + str(value)
            timestamp = iso(stamp(str(value) + "+08:00"))
            float_shares = item["fundamentals"].get("float_shares")
            item["quote"] = {"price": row["close"], "pre_close": row["pre_close"], "high": row["high"],
                "open": row["open"], "volume": row["vol"], "amount": row["amount"],
                "turnover_pct": row["vol"] / float_shares * 100 if float_shares else None,
                "upper_limit": item["upper_limit"], "timestamp": timestamp, "available_at": iso(received)}
            stocks.append(item)
        return {"schema_version": 1, "mode": "live", "asof": iso(received), "source": "Tushare Pro 授权接口",
                "environment": "unknown", "market_coverage": {"expected": prepared["expected"], "received": len(stocks)},
                "calendar": prepared["calendar"], "stocks": stocks, "relationships": prepared["relationships"]}

    def probe(self):
        # Actual credential checks, not a claim based on docs or on website reachability.
        checks = {}
        specs = [("stock_basic", {"limit": 1}), ("trade_cal", {"exchange": "SSE", "start_date": "20261127", "end_date": "20261127"}),
                 ("rt_k", {"ts_code": "600000.SH"}), ("rt_min", {"ts_code": "600000.SH", "freq": "1MIN"}),
                 ("stk_mins", {"ts_code": "600000.SH", "freq": "1min", "start_date": "2026-11-27 09:30:00", "end_date": "2026-11-27 09:35:00"})]
        for name, params in specs:
            try:
                rows = self.call(name, **params)
                checks[name] = {"status": "returned_rows" if rows else "empty_not_verified", "rows": len(rows)}
            except DataError as exc:
                checks[name] = {"status": "blocked", "reason": str(exc)}
        return {"provider": "tushare", "checked_at": iso(now()), "checks": checks,
                "note": "非交易时段空返回不能证明开盘可用；还须做全市场覆盖率、延迟、分钟标签与限频验收"}
