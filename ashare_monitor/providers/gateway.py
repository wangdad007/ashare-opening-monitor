import os
from ..common import DataError, iso, trade_day
from .http import JsonClient
from .base import MarketDataProvider, normalize_snapshot_schema, to_standard_code


class GatewayProvider(MarketDataProvider):
    """A normalized batch gateway for a user's licensed market-data service."""
    name = "gateway"

    def __init__(self, cfg, store):
        settings = cfg["gateway"]
        self.url = os.getenv(settings["url_env"], "").rstrip("/")
        self.token = os.getenv(settings["token_env"], "")
        self.http = JsonClient(settings["min_request_interval"], settings["timeout"])
        if not self.url or not self.token:
            raise DataError("缺少授权行情网关地址或 Token，请配置 MARKET_GATEWAY_URL / MARKET_GATEWAY_TOKEN")

    def call(self, action, **params):
        data = self.http.request(self.url + "/v1/" + action, params, self.token)
        if not isinstance(data, dict):
            raise DataError("行情网关必须返回 JSON 对象")
        return data

    def calendar(self, day):
        result = self.call("calendar", date=day)
        return trade_day(result.get("calendar", []), day)

    def trading_dates(self, start_day, end_day):
        data = self.call("calendar", start_date=start_day, end_date=end_day)
        return sorted(set(data.get('trading_dates', [r['date'] for r in data.get('calendar', []) if r.get('is_open')])))

    def enrich_candidates(self, day, codes, asof):
        if not codes:
            return {}
        result = self.call('enrich_candidates', date=day, codes=list(codes), asof=iso(asof))
        return {to_standard_code(code): item for code, item in result.get('stocks', result).items()}

    def prepare(self, day):
        self.calendar(day)
        data = self.call("prepare", date=day)
        return normalize_snapshot_schema(data) if isinstance(data.get("stocks"), list) else data

    def snapshot(self, asof):
        data = self.call("snapshot", asof=iso(asof))
        if data.get("mode") != "live":
            raise DataError("真实行情网关不可返回模拟数据")
        return normalize_snapshot_schema(data)

    def probe(self):
        return self.call("capabilities")
