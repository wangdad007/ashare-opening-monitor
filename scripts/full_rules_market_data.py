"""Point-in-time market inputs for verify_full_rules_multi_month (never updates runtime SQLite)."""
from collections import defaultdict
from contextlib import ExitStack, closing
import gzip
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import time

import h5py
import verify_exchange_anomaly_formula as octv
from ashare_monitor import anomaly as core
from ashare_monitor.common import DataError, load_env, number
from ashare_monitor.providers.rqsdk import RqsdkProvider, _flags, _records
from ashare_monitor.providers.tushare import TushareProvider

ROOT = octv.ROOT
BEGIN, BUNDLE_END = 20260601, 20261030
INDEX = {'XSHG': '000002.XSHG', 'XSHE': '399107.XSHE'}
PRICE = ('close', 'prev_close', 'limit_up', 'limit_down', 'volume')


def dayint(value):
    return int(str(value)[:10].replace('-', ''))


def standard(code):
    return code.replace('.XSHG', '.SH').replace('.XSHE', '.SZ')


def rq(code):
    return code.replace('.SH', '.XSHG').replace('.SZ', '.XSHE')


def is_main(code):
    return core.is_mainboard_10cm_code(standard(code))


def sqlite_market():
    p = ROOT / 'data' / 'monitor.sqlite3'
    with closing(sqlite3.connect(p.as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        snapshots = db.execute('SELECT provider,count(*),min(day),max(day) FROM snapshots GROUP BY provider').fetchall()
        days = db.execute('SELECT count(*),min(day),max(day) FROM official_notice_days').fetchone()
        record = db.execute("SELECT key,payload FROM cache WHERE key LIKE 'rqsdk:prepared:v2:%' ORDER BY key DESC LIMIT 1").fetchone()
    summary = dict(tables=[t[0] for t in tables], snapshots=snapshots, verified_notice_days=days)
    if not record:
        return {}, summary
    key, raw = record
    data = json.loads(raw)
    actual_days = sorted({r['date'] for s in data['stocks'] for r in s['daily'] if r.get('close') is not None})
    summary.update(cache_key=key, sha256=sha256(raw.encode()).hexdigest(), stocks=len(data['stocks']), daily_dates=actual_days)
    return data, summary


def rq_metadata(api):
    return {r['order_book_id']: {k: r.get(k) for k in ('listed_date', 'de_listed_date', 'symbol', 'board_type')}
            for r in _records(api._call('all_instruments', type='CS', market='cn'))
            if is_main(r['order_book_id']) and r.get('board_type') in ('MainBoard', 'SME')}


def cached_query(cache, key, fetch, offline, log):
    p = cache / (key + '.json.gz')
    try:
        if p.is_file():
            raw = p.read_bytes()
            data = json.loads(gzip.decompress(raw))
        elif offline:
            raise DataError('离线缓存缺失')
        else:
            time.sleep(.12)
            data = fetch()
            raw = gzip.compress(json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode(), mtime=0)
            tmp = p.with_suffix('.tmp')
            tmp.write_bytes(raw)
            tmp.replace(p)
        log.append(dict(query=key, rows=len(data), path='cache/' + p.name, sha256=sha256(raw).hexdigest()))
        return data
    except (DataError, OSError, ValueError) as e:
        log.append(dict(query=key, error=str(e)[:180]))
        return None


def rq_rows(api, kind, ids, begin, end):
    if kind in ('st', 'halt'):
        rows = _flags(api._call('is_st_stock' if kind == 'st' else 'is_suspended', ids, begin, end), ids)
        return [[c, dayint(d), value] for (c, d), value in rows.items()]
    if kind == 'ex':
        return [[r['order_book_id'], dayint(r['ex_date']), True]
                for r in _records(api._call('get_ex_factor', ids, begin, end))]
    if kind == 'shares':
        return [[r['order_book_id'], dayint(r['date']), r['circulation_a']]
                for r in _records(api._call('get_shares', ids, begin, end, fields=['circulation_a']))
                if number(r.get('circulation_a')) and r['circulation_a'] > 0]
    return [[r['order_book_id'], dayint(r['date']), {k: r.get(k) for k in PRICE}]
            for r in api._price(ids, begin, end, '1d', list(PRICE) if kind == 'bars' else ['close', 'prev_close'])]


def fetch_market(cache, calendar, codes, with_a2, offline):
    api = RqsdkProvider({}, None)
    if not offline and (ROOT / '.env').exists():
        load_env(ROOT / '.env')
    log = []
    tail = [d for d in calendar if d > BUNDLE_END]
    meta = cached_query(cache, 'rq-instruments', lambda: rq_metadata(api), offline, log) if tail else {}
    codes = sorted(set(codes) | {c for c,m in (meta or {}).items() if
                                metadata_date(m.get('listed_date'), 99999999) <= calendar[-1]
                                and metadata_date(m.get('de_listed_date'), 99999999) >= BEGIN})
    end = calendar[-1]
    data = {kind: defaultdict(dict) for kind in ('bars', 'index', 'st', 'halt', 'ex', 'shares')}

    def query(kind, ids, begin):
        # Date + exact symbol set in key; shrinking --end cannot accidentally reuse wrong data.
        signature = sha256(','.join(ids).encode()).hexdigest()[:16]
        key = f'rq-{kind}-{begin}-{end}-{signature}'
        rows = cached_query(cache, key, lambda: rq_rows(api, kind, ids, begin, end), offline, log)
        for c, d, row in rows or ():
            data[kind][c][d] = row
        if kind == 'ex' and rows is not None:
            for c in ids:
                for d in tail:
                    data[kind][c].setdefault(d, False)

    if tail:
        rq_calendar = cached_query(cache, f'rq-calendar-{tail[0]}-{end}',
                                   lambda: [dayint(d) for d in api.trading_dates(tail[0], end)], offline, log)
        if rq_calendar is not None and rq_calendar != tail:
            raise DataError('米筐与项目交易所接续日历不一致')
        query('index', list(INDEX.values()), tail[0])
    for i in range(0, len(codes), 300):
        ids = codes[i:i+300]
        if tail:
            for kind in ('bars', 'st', 'halt', 'ex'):
                query(kind, ids, tail[0])
        if with_a2:
            query('shares', ids, BEGIN)
    return meta or {}, data, log


def metric_source(data, local, cache, calendar, with_a2, offline, log):
    """Exact SQLite fallback first; try the secondary provider only where needed."""
    tail = {d for d in calendar if d > BUNDLE_END}
    for c, info in local.get('indexes', {}).items():
        for r in info['daily']:
            if (d := dayint(r['date'])) in tail:
                data['index'][rq(c)].setdefault(d, dict(close=r.get('close'), prev_close=r.get('pre_close'), origin='SQLite/RQDatac'))
    for s in local.get('stocks', ()):
        c = rq(s['code'])
        for r in s['daily']:
            d = dayint(r['date'])
            if d in tail:
                if 'close' in r:
                    data['bars'][c].setdefault(d, dict(close=r.get('close'), prev_close=r.get('pre_close'),
                        limit_up=r.get('upper_limit'), limit_down=r.get('lower_limit'), volume=r.get('volume'), origin='SQLite/RQDatac'))
                if 'st' in r:
                    data['st'][c].setdefault(d, r['st'])
                if 'suspended' in r:
                    data['halt'][c].setdefault(d, r['suspended'])
            if with_a2 and number(r.get('free_float_shares')) and r['free_float_shares'] > 0:
                data['shares'][c].setdefault(d, r['free_float_shares'])
    gaps = {rec['query'].split('-')[1] for rec in log if 'error' in rec}
    if not (gaps & {'bars', 'index', 'st', 'halt', 'shares'}):
        return
    provider = None
    if not offline:
        try:
            provider = TushareProvider({'tushare': dict(token_env='TUSHARE_TOKEN', timeout=15, min_request_interval=.6)}, None)
        except DataError as e:
            log.append(dict(query='tushare-fallback', error=str(e)))
            return
    for d in calendar:
        if with_a2 and 'shares' in gaps:
            rows = cached_query(cache, f'ts-float_share-{d}', lambda: provider.call('daily_basic',
                'ts_code,float_share', trade_date=str(d)), offline, log)
            for r in rows or ():
                if is_main(r['ts_code']) and number(r.get('float_share')) and r['float_share'] > 0:
                    data['shares'][rq(r['ts_code'])].setdefault(d, r['float_share'] * 10000)
        if d not in tail:
            continue
        if 'index' in gaps:
            for c in INDEX.values():
                if d not in data['index'][c]:
                    rows = cached_query(cache, f'ts-index-{c}-{d}', lambda: provider.call('index_daily',
                        'ts_code,close,pre_close', ts_code=standard(c), trade_date=str(d)), offline, log)
                    if rows:
                        data['index'][c][d] = dict(close=rows[0]['close'], prev_close=rows[0]['pre_close'], origin='Tushare')
        if 'bars' in gaps:
            quotes = cached_query(cache, f'ts-daily-{d}', lambda: provider.call('daily',
                'ts_code,close,pre_close,vol', trade_date=str(d)), offline, log)
            limits = cached_query(cache, f'ts-stk_limit-{d}', lambda: provider.call('stk_limit',
                'ts_code,up_limit,down_limit', trade_date=str(d)), offline, log)
            by_code = {r['ts_code']: r for r in limits or ()}
            for r in quotes or ():
                if is_main(r['ts_code']) and (lim := by_code.get(r['ts_code'])):
                    data['bars'][rq(r['ts_code'])].setdefault(d, dict(close=r['close'], prev_close=r['pre_close'],
                        limit_up=lim['up_limit'], limit_down=lim['down_limit'], volume=r['vol'] * 100, origin='Tushare'))
        # Positive ST/suspension evidence is safe; absence in these secondary
        # event lists alone does not certify a negative status.
        for kind, endpoint, text in [('st', 'stock_st', 'ts_code'), ('halt', 'suspend_d', 'ts_code,suspend_type')]:
            if kind in gaps:
                rows = cached_query(cache, f'ts-{endpoint}-{d}', lambda: provider.call(endpoint,
                    text, trade_date=str(d)), offline, log)
                for r in rows or ():
                    if is_main(r['ts_code']) and (kind == 'st' or r.get('suspend_type') == 'S'):
                        data[kind][rq(r['ts_code'])].setdefault(d, True)


def positive(value):
    return number(value) and value > 0


def metadata_date(value, default):
    try:
        return dayint(value) or default
    except (TypeError, ValueError):
        return default


def tail_history(code, meta, history, calendar, data):
    listed = metadata_date(meta.get('listed_date'), 99999999)
    delisted = metadata_date(meta.get('de_listed_date'), 99999999)
    prior = next((r['close'] for r in reversed(history.values()) if positive(r.get('close'))
                  and positive(r.get('volume')) and not r['suspended_flag']), None)
    for d in calendar:
        q = data['bars'][code].get(d, {})
        st, halt = data['st'][code].get(d), data['halt'][code].get(d)
        ex = data['ex'][code].get(d)
        pre, close, up, down, volume = (q.get(k) for k in ('prev_close', 'close', 'limit_up', 'limit_down', 'volume'))
        entry = {'day': d, 'origin': 'RQDatac', **q}
        entry.update(st_flag=st, is_st=st, suspended_flag=halt, ex_factor=ex, prior_trade_close=prior,
                     adjusted_prev=positive(pre) and positive(volume) and prior is not None and abs(prior-pre) > 1e-5)
        if not listed <= d < delisted:
            status = 'outside_listing'
        elif halt is True or (q and volume == 0):
            status = 'suspended'
        elif st is True:
            status = 'ST'
        elif not q or st is None or halt is None or not all(positive(v) for v in (pre, close, volume)):
            status = 'missing_bar_or_flags'
        elif not positive(up) or not positive(down):
            status = 'no_limit'
        elif abs(up - float(core.calc_limit_up_price(pre))) > .005 or abs(down - float(core.calc_limit_down_price(pre))) > .005:
            status = 'other_limit'
        else:
            status = 'eligible'
        history[d] = dict(entry, status=status)
        if positive(close) and positive(volume) and not halt:
            prior = close
    return history


def load_inputs(cache, calendar, with_a2, offline):
    try:
        local, db = sqlite_market()
    except sqlite3.Error as e:
        local, db = {}, {'error': str(e)}
    tail = [d for d in calendar if d > BUNDLE_END]
    bundle_days = [d for d in calendar if d <= BUNDLE_END]
    meta = {c: m for c, m in octv.instruments().items() if is_main(c) and
            metadata_date(m.get('de_listed_date'), 99999999) >= BEGIN and
            metadata_date(m.get('listed_date'), 99999999) <= calendar[-1]}
    source_meta, data, log = fetch_market(cache, calendar, [c for c,m in meta.items()
        if tail and metadata_date(m.get('de_listed_date'), 99999999) >= tail[0] or with_a2], with_a2, offline)
    for s in local.get('stocks', ()) if tail else ():
        c = rq(s['code'])
        source_meta.setdefault(c, dict(listed_date=s['listing_date'], de_listed_date='0000-00-00' if s.get('delisted') else '2999-12-31', symbol=s['name']))
    metric_source(data, local, cache, calendar, with_a2, offline, log)
    # Filter broad RQ listing history; never backfill a post-bundle code into pre-listing sessions.
    all_codes = set(meta) | {c for c,m in source_meta.items() if tail and
        metadata_date(m.get('listed_date'), 99999999) <= tail[-1] and metadata_date(m.get('de_listed_date'), 99999999) >= tail[0]}
    indexes = {}
    with ExitStack() as stack:
        f = stack.enter_context(h5py.File(octv.BUNDLE / 'indexes.h5', 'r'))
        for exchange, c in INDEX.items():
            lookup = {int(r['datetime']//1000000): (float(r['close']), float(r['prev_close'])) for r in octv.window_rows(f[c])}
            indexes[exchange] = {d: lookup[d] for d in bundle_days if d in lookup and all(positive(v) for v in lookup[d])}
            for d, row in data['index'][c].items():
                if positive(row['close']) and positive(row['prev_close']):
                    indexes[exchange][d] = (row['close'], row['prev_close'])
        files = [stack.enter_context(h5py.File(octv.BUNDLE / name, 'r')) for name in
                 ('stocks.h5', 'st_stock_days.h5', 'suspended_days.h5', 'ex_cum_factor.h5')]
        histories = {}
        for c in sorted(all_codes):
            history = octv.trading_status(c, meta[c], bundle_days, files)[0] if c in meta else {}
            for r in history.values():
                r['origin'] = 'RQAlpha Bundle'
            tail_history(c, source_meta.get(c, meta.get(c, {})), history, tail, data)
            for d, row in history.items():
                shares = data['shares'][c].get(d)
                row['shares'] = shares
                row['turnover'] = 100 * row['volume'] / shares if positive(shares) and number(row.get('volume')) else None
            histories[c] = history
    return histories, indexes, dict(sqlite=db, market_queries=log, bundle_end=BUNDLE_END, basis='RQDatac circulation_a（股）；Tushare float_share（万股×10,000）仅作候补；不是供应商的 free_circulation/free_share。')
