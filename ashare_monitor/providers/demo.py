"""Deterministic fictional Main Board cases, never real trade recommendations."""
from datetime import date, timedelta
from ..anomaly import calc_limit_up_price, calc_limit_down_price
from ..common import DataError, at, iso, stamp
from .base import MarketDataProvider

DEMO_DAY = '2026-11-27'
PREVIOUS = '2026-11-26'


def _dates(end, count):
    current = date.fromisoformat(end)
    result = []
    while len(result) < count:
        if current.weekday() < 5:
            result.append(current.isoformat())
        current -= timedelta(days=1)
    return result[::-1]


def demo_snapshot(day=DEMO_DAY):
    sessions = _dates(day, 46)
    if sessions[-1] != day:
        raise DataError('合成日历仅支持工作日')
    previous = sessions[-2]
    days = sessions[-36:-1]
    cutoff = at(day, '09:35:00')
    stamp_text = iso(cutoff)
    stocks = []
    cases = [
        ('十日数值触发', [1.08]*9, 10.5),
        ('第四次正向', [1.10]*7, 11.),
        ('正向三缺一', [1.10]*7, 10.88),
        ('三十日红线', [1.036]*29, 10.5),
        ('普通正向', [1.10], 11.),
        ('普通负向', [.90, .90], 9.5),
        ('换手异动', [], 10.),
        ('S2 清零不影响 A1 / S3', [1.10], 11.),
        ('停牌间隔不拼接', [1.10, None, None], 11.),
        ('正常主板', [], 10.),
        ('创业板排除', [], 10.), ('科创板排除', [], 10.), ('北交所排除', [], 10.),
        ('*ST排除', [], 10.), ('IPO第三日排除', [], 10.), ('停牌排除', [], 10.),
    ]
    for i, (name, tail, price) in enumerate(cases):
        code = f'D{i+1:06d}.MOCK'
        returns = [1.] * (len(days) - len(tail)) + tail
        rows = []
        reference = 10.
        for j, (d, factor) in enumerate(zip(days, returns)):
            volume = 190_000 if i == 6 and j < len(days) - 2 else 7_000_000 if i == 6 else 500_000
            close = round(reference * (factor or 1.), 2)
            rows.append(dict(date=d, close=close, pre_close=reference, high=close, low=close,
                volume=volume if factor else 0, amount=volume*close, suspended=factor is None,
                free_float_shares=100_000_000, available_at=iso(at(d, '16:00:00'))))
            reference = close
        # Use today's normalized ex-rights reference for visually comparable alerts.
        volume = 7_001_000 if i == 6 else 1_900_000
        minutes = []
        for d, end_price, v in ((previous, rows[-1]['close'], 500_000), (day, price, volume)):
            for minute in range(5):
                b = at(d, '09:30:00') + timedelta(minutes=minute)
                e = b + timedelta(minutes=1)
                minutes.append(dict(start=iso(b), end=iso(e), open=end_price, close=end_price, high=end_price,
                                    low=end_price, volume=v//5, amount=v//5*end_price, available_at=iso(e)))
        stock = dict(code=code, name=name, market={10:'CHINEXT',11:'STAR',12:'BSE'}.get(i, 'MAIN'),
                     exchange='SZ' if i % 2 else 'SH', listing_date=sessions[-3] if i == 14 else '2018-01-01',
                     st=i==13, no_limit=i==14, suspended=i==15, delisted=False, special_rules=False,
                     industry='演示电子设备', concepts=['模拟算力'], eastmoney_concepts=['模拟算力'], ths_concepts=[], chains=['演示产业链'],
                     fundamentals=dict(total_mv=1e9, published_at=iso(at(previous,'16:00:00')),source='合成财务'),
                     fund_flow=dict(net_inflow=1000,kind='vendor_estimate',source='合成资金',timestamp=stamp_text,available_at=stamp_text),
                     catalysts=[dict(title='演示催化',source='合成新闻',url='https://example.invalid/demo',strength=.8,
                                     published_at=iso(at(day,'08:00:00')),available_at=iso(at(day,'08:00:00')))],
                     metadata_available_at=iso(at(previous, '18:00:00')), free_float_shares=100_000_000,
                     daily=rows, minutes=minutes, quote=dict(price=price, pre_close=10., upper_limit=11., lower_limit=9.,
                         high=price, volume=volume, amount=volume*price, timestamp=stamp_text, available_at=stamp_text))
        if i == 7:
            stock['anomaly_state'] = dict(code=code, sev_reset_day=day, s3_reset_day='')
        stocks.append(stock)
    # S1 warning fixture uses an authoritative 3/4 anchor and today's valid A1 start.
    prior = [(days[-8], days[-9]), (days[-6], days[-7]), (days[-3], days[-4])]
    for i in (1, 2):
        stocks[i]['anomaly_state'] = dict(code=stocks[i]['code'], a1_plus_days=prior,
            ord_reset_day=days[-2] if i == 1 else days[-1],
            sev_reset_day=day if i == 2 else '', s3_reset_day=day if i == 2 else '')
    indexes = {code: dict(pre_close=1000., price=1000., timestamp=stamp_text, available_at=stamp_text,
        daily=[dict(date=d, close=1000., pre_close=1000.) for d in days]) for code in ('000002.SH','399107.SZ')}
    return dict(schema_version=1, day=day, mode='demo', asof=stamp_text, indexes=indexes, trading_dates=sessions,
        source='完全虚构的确定性样本；非实时行情；不对应真实证券', environment='synthetic_test',
        market_coverage={'expected': len(stocks)}, calendar=[dict(date=day, is_open=True, previous=previous)], stocks=stocks)


def demo_outcomes(snapshot):
    day = snapshot['asof'][:10]
    rows = []
    for stock in snapshot['stocks']:
        q = stock['quote']
        price = q['price']
        b = at(day, '14:59:00')
        e = at(day, '15:00:00')
        high = min(q['upper_limit'], round(price * 1.02, 2))
        rows.append(dict(code=stock['code'], day=day, complete_session=True, end=iso(e),
            bars=[dict(start=iso(b), end=iso(e), open=price, high=high, low=round(price*.99,2), close=price)]))
    return dict(mode='demo', source='虚构的稀疏结果路径；不是历史回测', stocks=rows)


class DemoProvider(MarketDataProvider):
    name = 'demo'

    def __init__(self, cfg, store):
        pass

    def calendar(self, day):
        d = date.fromisoformat(day)
        days = _dates(day, 2)
        return dict(date=day, is_open=d.weekday() < 5, previous=days[-2] if days[-1] == day else days[-1])

    def trading_dates(self, start_day, end_day):
        return [d for d in _dates(end_day, (date.fromisoformat(end_day) - date.fromisoformat(start_day)).days + 1) if d >= start_day]

    def prepare(self, day):
        return demo_snapshot(day)

    def snapshot(self, asof=None):
        if asof is None:
            return demo_snapshot()
        cutoff = stamp(asof)
        payload = demo_snapshot(cutoff.date().isoformat())
        payload['asof'] = iso(cutoff)
        for q in [*payload['indexes'].values(), *(s['quote'] for s in payload['stocks'])]:
            q.update(timestamp=iso(cutoff), available_at=iso(cutoff))
        for s in payload['stocks']:
            completed = [b for b in s['minutes'] if b['start'][:10] == payload['day'] and stamp(b['end']) <= cutoff]
            q = s['quote']; q['volume'] = sum(b['volume'] for b in completed)
            q['amount'] = sum(b['amount'] for b in completed)
            if not completed:
                q['price'] = q['high'] = q['pre_close']
        return payload

    def enrich_candidates(self, day, codes, asof):
        return {s['code']: dict(minutes=[b for b in s['minutes'] if stamp(b['end']) <= asof], industry=s['industry'],
                                concepts=s['concepts'], chains=s['chains']) for s in demo_snapshot(day)['stocks'] if s['code'] in codes}

    def probe(self):
        return dict(mode='demo', status='synthetic_only', live_verified=False)


def benchmark_latency(size=3051, repeats=5):
    from statistics import median
    from time import perf_counter
    from ..anomaly import precompute_market_anchors, evaluate_intraday_batch
    payload = demo_snapshot()
    template = payload['stocks'][9]
    # Full history per synthetic symbol; official state is already known at this stage.
    payload['stocks'] = [dict(template, code=f'D{i+1:06d}.MOCK', anomaly_state={}) for i in range(size)]
    t = perf_counter()
    anchors = precompute_market_anchors(payload)
    precompute_ms = (perf_counter() - t) * 1000
    quotes = {s['code']: s['quote'] for s in payload['stocks']}
    batch = [evaluate_intraday_batch(anchors, quotes, payload['indexes'])['compute_ms'] for _ in range(repeats)]
    return dict(stocks=size, precompute_ms=precompute_ms, intraday_ms=batch, median_intraday_ms=median(batch),
                max_intraday_ms=max(batch), target_intraday_ms=50, case='35日完整历史，平静盘，公告状态已知；不含行情网络/持久化')
