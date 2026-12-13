"""Normalize the SDK's TickObject, dataframe and live_md feed to one model."""
from datetime import datetime

from .common import TZ, DataError
from .monster_db import rq_id
from .providers.rqsdk import RqsdkProvider, _records, _time
from .surge_factors import QuoteTick, numeric, resolve_tick_price

TICK_FIELDS = ('last', 'price', 'open', 'prev_close', 'pre_close', 'volume', 'total_turnover', 'amount',
               'limit_up', 'limit_down', 'a1', 'b1', 'a1_v', 'b1_v', 'asks', 'bids', 'ask_vols', 'bid_vols',
               'ask', 'bid', 'ask_vol', 'bid_vol', 'trading_phase_code')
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


def quote_from_row(row, received_at=None):
    channel = str(row.get('channel', '')).removeprefix('tick_')
    code = next((c for value in (row.get('order_book_id'), row.get('code'), channel) if (c := rq_id(value))), None)
    tick_time = exchange_time(row.get('datetime')) or exchange_time(row.get('tick_time')) or exchange_time(row.get('timestamp'))
    preclose = numeric(row.get('prev_close')) or numeric(row.get('pre_close'))
    if not code or not tick_time or not preclose or preclose <= 0:
        return None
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
    return QuoteTick(code, tick_time.astimezone(TZ), price, preclose, amount, numeric(row.get('volume')),
                     numeric(row.get('limit_up')), virtual, volume, received_at,
                     open_price=numeric(raw.get('open')), limit_down=numeric(raw.get('limit_down')),
                     b1=numeric(raw.get('b1')), b1_v=numeric(raw.get('b1_v')),
                     trading_phase_code=row.get('trading_phase_code'))
