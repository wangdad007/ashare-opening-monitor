"""Documented Tushare Pro HTTPS APIs only; all permissions belong to the user.

Minute label semantics are deliberately not guessed: the user must confirm them.
Historic per-symbol minute downloads are prewarmed, NEVER performed in the hot loop.
"""
import os
from datetime import datetime, timedelta
from pathlib import Path
from ..common import DataError, at, iso, now, read_json, stamp, trade_day
from .http import JsonClient
from .base import MarketDataProvider, is_mainboard_10cm_code
from ..anomaly import BENCHMARK_BY_EXCHANGE, calc_limit_up_price, calc_limit_down_price


def dayfmt(day):
    return day.replace("-", "")


def datefmt(day):
    return datetime.strptime(day, "%Y%m%d").date().isoformat()


class TushareProvider(MarketDataProvider):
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
                           start_date=dayfmt((datetime.fromisoformat(day) - timedelta(days=90)).date().isoformat()),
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

    def trading_dates(self, start_day, end_day):
        return sorted(datefmt(x['cal_date']) for x in self.call('trade_cal', 'cal_date,is_open', exchange='SSE',
                      start_date=dayfmt(start_day), end_date=dayfmt(end_day)) if int(x['is_open']))

    def _by_day(self, api, day, fields):
        key = 'tushare:statutory:' + api + ':' + day
        rows = self.store.cache_get(key)
        if rows is None:
            rows = self.all_rows(api, fields, trade_date=dayfmt(day))
            if rows:
                self.store.cache_set(key, rows)
        return rows

    def prepare(self, day):
        calendar = self.calendar(day)
        if not calendar['is_open']:
            return {'status': 'closed', 'day': day}
        key = 'tushare:statutory:prepared:' + day
        old = self.store.cache_get(key)
        if old:
            return old
        previous = calendar['previous']
        dates = sorted(x['date'] for x in self.calendar_rows(day) if x['is_open'])[-36:]
        if len(dates) < 36 or dates[-1] != day:
            raise DataError('交易日历不足35个历史交易日')
        basic = self.all_rows('stock_basic', 'ts_code,name,market,industry,list_date', list_status='L')
        main_only = self.cfg.get('anomaly', {}).get('mainboard_only', True)
        basic = [r for r in basic if not main_only or (is_mainboard_10cm_code(r['ts_code']) and r.get('market') in ('主板','MAIN'))]
        code_set = {r['ts_code'] for r in basic}
        history = {c: [] for c in code_set}
        for d in dates[:-1]:
            rows = self._by_day('daily', d, 'ts_code,trade_date,close,pre_close,high,low,vol,amount')
            floats = {r['ts_code']: r for r in self._by_day('daily_basic', d, 'ts_code,float_share,free_share,total_mv,circ_mv')}
            try:
                st = {r['ts_code'] for r in self._by_day('stock_st', d, 'ts_code,trade_date')}
            except DataError:
                st = None
            try:
                suspended = {r['ts_code'] for r in self._by_day('suspend_d', d, 'ts_code,suspend_type')
                             if r.get('suspend_type')=='S'}
            except DataError:
                suspended = set()
            for r in rows:
                code = r['ts_code']
                if code not in history:
                    continue
                # float_share is circulating capital; free_share is a different investor-float measure.
                shares = floats.get(code, {}).get('float_share')
                history[code].append(dict(date=d, close=r['close'], pre_close=r.get('pre_close'), high=r.get('high'),
                    low=r.get('low'), volume=r['vol']*100, amount=r['amount']*1000,
                    free_float_shares=shares*10_000 if shares else None, suspended=r['vol']==0,
                    st=code in st if st is not None else False, no_limit=False,
                    available_at=iso(at(d,'23:59:59'))))
            present = {r['ts_code'] for r in rows}
            for code in (suspended & code_set) - present:
                history[code].append(dict(date=d,suspended=True))
        indexes = {}
        for code in BENCHMARK_BY_EXCHANGE.values():
            hist = self.all_rows('index_daily','ts_code,trade_date,close,pre_close', ts_code=code,
                                 start_date=dayfmt(dates[0]), end_date=dayfmt(previous))
            daily = [dict(date=datefmt(r['trade_date']), close=r['close'], pre_close=r['pre_close']) for r in hist]
            last = next((r['close'] for r in daily if r['date']==previous), None)
            if not last:
                raise DataError('Tushare 指数历史缺少参考前收：' + code)
            indexes[code] = dict(daily=daily, pre_close=last)
        limits = {r['ts_code']: r for r in self._by_day('stk_limit',day,'ts_code,pre_close,up_limit,down_limit')}
        # If the licensed vendor has not published today's circulating shares yet,
        # leave A2 unevaluated rather than assume no capital change.
        try:
            today_shares = {r['ts_code']: r.get('float_share') for r in self._by_day('daily_basic',day,'ts_code,float_share,free_share,total_mv,circ_mv')}
        except DataError:
            today_shares = {}
        ref_path = Path(self.settings['reference_file'])
        refs = read_json(ref_path).get('stocks', {}) if ref_path.is_file() else {}
        observed = iso(now())
        stocks = []
        for r in basic:
            code = r['ts_code']; limit = limits.get(code,{})
            last = next((b['close'] for b in reversed(history[code]) if b.get('close')), None)
            pre = limit.get('pre_close') or last
            ref = refs.get(code, {})
            cls = ref.get('classification', {})
            shares = today_shares.get(code)
            stocks.append(dict(code=code, name=r['name'], market='MAIN' if is_mainboard_10cm_code(code) else r['market'],
                industry=r.get('industry'), listing_date=datefmt(r['list_date']), st='ST' in r['name'].upper(),
                suspended=False, delisted=False, special_rules=False, daily=history[code], metadata_available_at=observed,
                free_float_shares=shares*10_000 if shares else None, classification=cls, disclosures=ref.get('disclosures', []),
                catalysts=ref.get('catalysts', []), **{k:cls.get(k,[]) for k in ('eastmoney_concepts','ths_concepts','chains')},
                quote=dict(pre_close=pre, upper_limit=limit.get('up_limit') or (float(calc_limit_up_price(pre)) if pre else None),
                           lower_limit=limit.get('down_limit') or (float(calc_limit_down_price(pre)) if pre else None))))
        if not stocks:
            raise DataError('Tushare 主板股票池为空')
        data = dict(schema_version=1,mode='live',day=day,source='Tushare Pro 授权接口', stocks=stocks,
                    indexes=indexes, trading_dates=dates, calendar=[calendar], market_coverage={'expected':len(stocks)})
        self.store.cache_set(key,data)
        return data

    @staticmethod
    def _quote(row, day, observed, base=None, lots=False):
        base = base or {}
        value = row.get('trade_time') or row.get('datetime') or row.get('time')
        if not value:
            return None
        if len(str(value)) <= 8:
            trade_date = row.get('trade_date')
            if not trade_date:
                return None
            value = datefmt(str(trade_date).replace('-','')) + ' ' + str(value)
        timestamp = str(value)
        try:
            parsed = datetime.fromisoformat(timestamp)
            if parsed.tzinfo is None:
                parsed = stamp(timestamp + '+08:00')
        except (ValueError,DataError):
            return None
        volume = row.get('vol')
        return dict(base, price=row.get('close'), pre_close=row.get('pre_close') or base.get('pre_close'),
                    high=row.get('high'), open=row.get('open'), volume=volume*100 if lots and volume is not None else volume,
                    amount=row.get('amount'), timestamp=iso(parsed), available_at=iso(observed))

    def snapshot(self, asof):
        day = asof.date().isoformat()
        prepared = self.store.cache_get('tushare:statutory:prepared:' + day)
        if not prepared:
            raise DataError('今日数据尚未预热；请先执行 prepare')
        codes = [s['code'] for s in prepared['stocks']]
        size = min(500, max(1,int(self.settings['batch_size'])))
        quotes = {}
        for offset in range(0,len(codes),size):
            batch = ','.join(codes[offset:offset+size])
            for row in self.call('rt_k','ts_code,pre_close,high,open,close,vol,amount,trade_time,trade_date',ts_code=batch):
                quotes[row['ts_code']] = row
        live_indexes = {r['ts_code']: r for r in self.call('rt_idx_k', ts_code=','.join(BENCHMARK_BY_EXCHANGE.values()))}
        observed = now()
        stocks = []
        for s in prepared['stocks']:
            if s['code'] in quotes:
                q = self._quote(quotes[s['code']],day,observed,s['quote'])
                if q:
                    stocks.append(dict(s,quote=q))
        indexes = {c: self._quote(live_indexes.get(c,{}),day,observed,base) or base for c,base in prepared['indexes'].items()}
        return dict(prepared,asof=iso(observed),stocks=stocks,indexes=indexes)

    def enrich_candidates(self, day, codes, asof):
        self.check_semantics()
        previous = self.calendar(day)['previous']
        result = {}
        for code in codes:
            bars = []
            for d in (previous, day):
                end = min(asof.strftime('%H:%M:%S'), '09:35:00') if d == day else '09:35:00'
                rows = self.call('stk_mins', ts_code=code,freq='1min',start_date=d+' 09:30:00',end_date=d+' '+end)
                for row in rows:
                    bar = self.normalize_bar(row, asof)
                    if stamp(bar['end']) <= asof:
                        bars.append(bar)
            result[code] = dict(minutes=bars)
        return result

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
