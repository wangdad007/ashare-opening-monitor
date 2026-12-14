"""Normalize the SDK's TickObject, dataframe and live_md feed to one model."""
from datetime import datetime
import math

from .common import TZ, DataError
from .monster_db import rq_id
from .providers.rqsdk import RqsdkProvider, _records, _time
from .surge_factors import QuoteTick, numeric, resolve_tick_price

TICK_FIELDS = ('last', 'price', 'open', 'prev_close', 'pre_close', 'volume', 'total_turnover', 'amount',
               'limit_up', 'limit_down', 'a1', 'b1', 'a1_v', 'b1_v', 'asks', 'bids', 'ask_vols', 'bid_vols',
               'ask', 'bid', 'ask_vol', 'bid_vol', 'trading_phase_code', 'high', 'low',
               *(f'{side}{i}{suffix}' for side in 'ab' for i in range(2, 6) for suffix in ('', '_v')))
SNAPSHOT_FIELDS = ('order_book_id', 'datetime', *TICK_FIELDS)
LIVE_FIELDS = ['last', 'open', 'prev_close', 'volume', 'total_turnover', 'limit_up', 'limit_down',
               'a1', 'b1', 'a1_v', 'b1_v']


def sdk_connect(cfg=None):
    return RqsdkProvider(cfg or {}, None)._connect()


def live_token():
    try:
        from rqdatac.client import get_client
        return get_client().execute('user.get_live_md_auth_token')
    except Exception:
        raise DataError('米筐 WebSocket 令牌获取失败；请检查授权') from None


def safe_call(func, *args, **kwargs):
    try:
        return func(*args, **kwargs)
    except Exception:
        raise DataError(f'米筐 {getattr(func, "__name__", "API")} 调用失败；请检查授权、配额和网络') from None


def snapshot_rows(sdk, codes):
    return _records(safe_call(sdk.current_snapshot, list(codes)), SNAPSHOT_FIELDS)


def exchange_time(value):
    # SDK dataframes can contain pandas.NaT, a datetime subclass that cannot be localized.
    return _time(value if type(value) is datetime else str(value)) if value is not None else None


def _levels(row, side, volume=False):
    field = side + ('_vol' if volume else '')
    levels = next((row[k] for k in (field+'s', field)
                   if isinstance(row.get(k), (list, tuple)) and len(row[k])), ())
    values = []
    for i in range(5):
        raw = row.get(f'{side[0]}{i+1}' + ('_v' if volume else ''))
        if raw is None and i < len(levels):
            raw = levels[i]
        value = numeric(raw)
        values.append(value if not isinstance(raw, bool) and value is not None and value >= 0 else None)
    return tuple(values)


def _depth(row, side):
    return _depth_sum(_levels(row, side, True))


def _depth_sum(values):
    if None in values:
        return None
    total = sum(values)
    return total if math.isfinite(total) else None


def quote_from_row(row, received_at=None, *, keep_invalid_reference=False):
    channel = str(row.get('channel', '')).removeprefix('tick_')
    code = next((c for value in (row.get('order_book_id'), row.get('code'), channel) if (c := rq_id(value))), None)
    tick_time = exchange_time(row.get('datetime')) or exchange_time(row.get('tick_time')) or exchange_time(row.get('timestamp'))
    preclose = numeric(row.get('prev_close')) or numeric(row.get('pre_close'))
    if not code or not tick_time:
        return None
    if not preclose or preclose <= 0:
        if not keep_invalid_reference:
            return None
        # Board-only invalidation event. Never pass it to strategies or snapshots.
        preclose = 0
    raw = dict(row)
    for key, arrays in [('a1', ('asks', 'ask')), ('b1', ('bids', 'bid')),
                        ('a1_v', ('ask_vols', 'ask_vol')), ('b1_v', ('bid_vols', 'bid_vol'))]:
        if raw.get(key) is None:
            for array in arrays:
                seq = raw.get(array)
                if isinstance(seq, (list, tuple)) and seq:
                    raw[key] = seq[0]
                    break
    price, virtual, volume = resolve_tick_price(raw, tick_time)
    if price is None:
        return None
    amount = numeric(row.get('total_turnover'))
    if amount is None:
        amount = numeric(row.get('amount'))
    bids, asks = _levels(row, "bid", True), _levels(row, "ask", True)
    return QuoteTick(code, tick_time.astimezone(TZ), price, preclose, amount, numeric(row.get('volume')),
                     numeric(row.get('limit_up', row.get('upper_limit'))), virtual, volume, received_at,
                     open_price=numeric(raw.get('open')), limit_down=numeric(raw.get('limit_down', raw.get('lower_limit'))),
                     b1=numeric(raw.get('b1')), b1_v=numeric(raw.get('b1_v')),
                     high=numeric(raw.get('high')), low=numeric(raw.get('low')),
                     a1=numeric(raw.get('a1')), a1_v=numeric(raw.get('a1_v')),
                     bid_vol_sum=_depth_sum(bids), ask_vol_sum=_depth_sum(asks),
                     order_book=tuple(zip(_levels(row, "bid"), bids, _levels(row, "ask"), asks)),
                     trading_phase_code=row.get('trading_phase_code'))
