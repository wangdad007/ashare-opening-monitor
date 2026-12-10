"""Point-in-time provider contract; dates are ISO, volume is shares, amounts CNY."""
from abc import ABC, abstractmethod
from datetime import date, timedelta
import re

from ..anomaly import BENCHMARK_BY_EXCHANGE, is_mainboard_10cm_code
from ..common import DataError


def to_standard_code(value):
    value = str(value).strip().upper()
    if re.fullmatch(r'D\d{6}\.MOCK', value):
        return value
    m = re.fullmatch(r'(\d{6})\.(SH|SZ|BJ|XSHG|XSHE|XBSE)', value)
    if m:
        code, exchange = m.groups()
    else:
        m = re.fullmatch(r'(SH|SZ|BJ)(\d{6})', value)
        if not m:
            raise DataError('证券代码必须携带交易所')
        exchange, code = m.groups()
    return code + '.' + {'XSHG': 'SH', 'XSHE': 'SZ', 'XBSE': 'BJ'}.get(exchange, exchange)


def to_rq_code(value):
    code, exchange = to_standard_code(value).split('.')
    if exchange not in ('SH', 'SZ'):
        raise DataError('RQSDK 主板适配器只支持沪深证券')
    return code + '.' + {'SH': 'XSHG', 'SZ': 'XSHE'}[exchange]


def normalize_daily_bar(raw):
    row = dict(raw)
    for field, alias in (('date', 'trade_date'), ('pre_close', 'prev_close'), ('amount', 'total_turnover'),
                         ('upper_limit', 'limit_up'), ('lower_limit', 'limit_down')):
        if field not in row and alias in row:
            row[field] = row[alias]
    if row.get('date'):
        day = str(row['date'])[:10]
        row['date'] = date.fromisoformat(day if '-' in day else f'{day[:4]}-{day[4:6]}-{day[6:]}').isoformat()
    for key in ('close', 'pre_close', 'high', 'low', 'volume', 'amount', 'turnover_pct'):
        row.setdefault(key, None)
    for key in ('suspended', 'no_limit', 'st'):
        row.setdefault(key, False)
    return row


def normalize_quote(raw):
    q = dict(raw)
    for field, aliases in {'price': ('last', 'close'), 'pre_close': ('prev_close',),
                            'amount': ('total_turnover',), 'upper_limit': ('limit_up',),
                            'lower_limit': ('limit_down',), 'timestamp': ('datetime',)}.items():
        if q.get(field) is None:
            for alias in aliases:
                if q.get(alias) is not None:
                    q[field] = q[alias]
                    break
    if 'daily' in q:
        q['daily'] = [normalize_daily_bar(r) for r in q['daily']]
    return q


def normalize_index_quotes(raw_indexes):
    result = {}
    for code, row in raw_indexes.items():
        code = to_standard_code(code)
        if code in BENCHMARK_BY_EXCHANGE.values():
            if code in result:
                raise DataError('重复法定基准指数：' + code)
            result[code] = normalize_quote(row)
    return result


def normalize_snapshot_schema(payload):
    result = dict(payload, indexes=normalize_index_quotes(payload.get('indexes', {})))
    stocks = []
    for raw in payload.get('stocks', []):
        code = to_standard_code(raw['code'])
        stock = dict(raw, code=code, quote=normalize_quote(raw.get('quote', {})),
                     daily=[normalize_daily_bar(r) for r in raw.get('daily', [])])
        if is_mainboard_10cm_code(code):
            stock.setdefault('market', 'MAIN')
            stock.setdefault('exchange', code[-2:])
        stocks.append(stock)
    result['stocks'] = stocks
    return result


def public_trading_dates(start_day, end_day, calendar_file=None):
    from ..anomaly import build_calendar_rank
    return list(build_calendar_rank(start_day=start_day, end_day=end_day, calendar_file=calendar_file))


def calendar_bounds(day, lookback=90):
    """Bounds for querying an authoritative history calendar, not a calendar itself."""
    d = date.fromisoformat(day)
    return (d - timedelta(days=lookback)).isoformat(), day


class MarketDataProvider(ABC):
    """Six required operations. `prepare` can return a prepared snapshot payload.

    A prepared payload has stocks, trading_dates and benchmark histories/pre-closes;
    it need not have live prices. `snapshot` adds actual vendor-timestamped quotes.
    Never map generic/free-float turnover onto the statutory turnover_pct field.
    `enrich_candidates` returns {standard_code: auxiliary fields}, not price inputs.
    Only completed bars and information known by asof may be returned.
    """
    @abstractmethod
    def calendar(self, day): ...

    @abstractmethod
    def trading_dates(self, start_day, end_day): ...

    @abstractmethod
    def prepare(self, day): ...

    @abstractmethod
    def snapshot(self, asof): ...

    @abstractmethod
    def enrich_candidates(self, day, codes, asof): ...

    @abstractmethod
    def probe(self): ...
