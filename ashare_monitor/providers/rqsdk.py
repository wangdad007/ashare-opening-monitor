"""Lazy, optional Ricequant RQData adapter. No SDK dependency for CLI or demo."""
from datetime import date, datetime, timedelta
from importlib import import_module
from importlib.util import find_spec
from itertools import chain
import os

from ..anomaly import BENCHMARK_BY_EXCHANGE, calc_limit_down_price, calc_limit_up_price
from ..common import DataError, TZ, at, iso, now, number, stamp
from ..engine import prepare_anchors
from .base import (MarketDataProvider, calendar_bounds, is_mainboard_10cm_code,
                   normalize_daily_bar, to_rq_code, to_standard_code)

INDEX_IDS = [to_rq_code(code) for code in BENCHMARK_BY_EXCHANGE.values()]
STOCK_FIELDS = ['open', 'close', 'high', 'low', 'prev_close', 'limit_up', 'limit_down', 'volume', 'total_turnover']
INDEX_FIELDS = ['open', 'close', 'high', 'low', 'prev_close']
MINUTE_FIELDS = ['open', 'close', 'high', 'low', 'volume', 'total_turnover']
ENV = {k: 'RQDATAC_' + k.upper() for k in ('username', 'password', 'uri', 'license')}
NO_AUTH = '米筐 RQSDK 尚未配置授权凭据（RQDATAC_LICENSE、RQDATAC_URI 或 RQDATAC_USERNAME/RQDATAC_PASSWORD）；拿到授权后配置环境变量即可启用'


def _date(value):
    return str(value)[:10]


def _valid_date(value):
    try:
        return date.fromisoformat(_date(value)).isoformat()
    except ValueError:
        return None


def _time(value):
    if not value:
        return None
    try:
        if isinstance(value, datetime):
            return value.replace(tzinfo=TZ) if value.tzinfo is None else stamp(value)
        text = str(value)
        if text.isdigit() and len(text) in (14, 17):
            return datetime.strptime(text, '%Y%m%d%H%M%S' if len(text) == 14 else '%Y%m%d%H%M%S%f').replace(tzinfo=TZ)
        dt = datetime.fromisoformat(text.replace('Z', '+00:00'))
        return dt.replace(tzinfo=TZ) if dt.tzinfo is None else stamp(dt)
    except (ValueError, TypeError):
        return None


def _scalar(value):
    if hasattr(value, 'item'):
        try:
            value = value.item()
        except (TypeError, ValueError):
            pass
    if isinstance(value, (float, int)) and not isinstance(value, bool) and not number(value):
        return None
    return value


def _records(obj, fields=()):
    if obj is None:
        return []
    if hasattr(obj, 'reset_index') and hasattr(obj, 'to_dict'):
        obj = obj.reset_index().to_dict('records')
    if isinstance(obj, dict):
        obj = [obj] if any(k in obj for k in ('order_book_id', 'datetime', 'date')) else [
            dict(v, order_book_id=k) if isinstance(v, dict) else v for k, v in obj.items()]
    if not isinstance(obj, (tuple, list)):
        obj = [obj]
    result = []
    for row in obj:
        row = row if isinstance(row, dict) else {k: getattr(row, k, None) for k in fields}
        result.append({k: _scalar(v) for k, v in row.items()})
    return result


def _flags(obj, ids):
    if hasattr(obj, 'iterrows'):
        ids = set(ids)
        return {(str(c), _date(d)): bool(value) for d, r in obj.iterrows() for c, v in r.items()
                if c in ids and (value := _scalar(v)) is not None}
    out = {}
    for row in _records(obj):
        code = row.get('order_book_id')
        day = row.get('date', row.get('datetime'))
        if code and day:
            out[code, _date(day)] = bool(row.get('value', row.get('st', row.get('suspended', False))))
        elif day:
            out.update({(code, _date(day)): bool(row[code]) for code in ids if code in row and row[code] is not None})
    return out


class RqsdkProvider(MarketDataProvider):
    name = 'rqsdk'

    def __init__(self, cfg, store, client=None, *, stop=None):
        self.stop = stop
        self.cfg, self.store, self.client = cfg, store, client
        self.injected = client is not None
        self.settings = cfg.get('rqsdk', {})
        self.prepared = None
        self.anchors = None
        self._anchor_payload = None

    def _credentials(self):
        return {k: os.getenv(self.settings.get(k + '_env', env), '') for k, env in ENV.items()}

    def _connect(self):
        if self.client is not None:
            return self.client
        c = self._credentials()
        if not (c['uri'] or c['license'] or (c['username'] and c['password'])):
            raise DataError(NO_AUTH)
        try:
            sdk = import_module('rqdatac')
        except ImportError:
            raise DataError('未安装可选 rqdatac；请在授权环境安装米筐 RQSDK 后重试') from None
        try:
            kwargs = {'timeout': self.settings.get('timeout', 20)}
            if c['uri']:
                sdk.init(uri=c['uri'], **kwargs)
            elif c['license']:
                sdk.init('license', c['license'], **kwargs)
            else:
                sdk.init(c['username'], c['password'], **kwargs)
        except Exception:
            raise DataError('米筐 RQSDK 初始化失败；请核对授权、连接和 SDK 版本') from None
        self.client = sdk
        return sdk

    def _check_stop(self):
        if self.stop is not None and self.stop.is_set():
            raise DataError('行情准备已停止')

    def _call(self, api, *args, **kwargs):
        self._check_stop()
        client = self._connect()
        try:
            namespace, sep, method = api.rpartition('.')
            return getattr(getattr(client, namespace) if sep else client, method)(*args, **kwargs)
        except Exception:
            raise DataError('RQSDK %s 调用失败；请核对 API 权限、网络或客户端版本' % api) from None

    def trading_dates(self, start_day, end_day):
        return [_date(d) for d in self._call('get_trading_dates', start_day, end_day, market='cn')]

    def calendar(self, day):
        days = self.trading_dates(*calendar_bounds(day, 30))
        previous = max((d for d in days if d < day), default=None)
        if previous is None:
            raise DataError('RQSDK 交易日历缺少上一交易日')
        return dict(date=day, is_open=day in days, previous=previous, source='rqdatac.get_trading_dates')

    def _price(self, ids, start, end, frequency, fields, **kwargs):
        return _records(self._call('get_price', ids, start_date=start, end_date=end, frequency=frequency,
                                   adjust_type='none', fields=fields, **kwargs))

    def _optional(self, api, *args, **kwargs):
        try:
            return self._call(api, *args, **kwargs)
        except DataError:
            return None

    def _quotes(self, ids, asof, live=False):
        raw = self._call('current_snapshot', ids)
        observed = now()
        available = observed if live and observed.date() == asof.date() and observed >= asof else asof
        fields = ('order_book_id', 'datetime', 'timestamp', 'last', 'price', 'prev_close', 'pre_close', 'limit_up',
                  'limit_down', 'high', 'low', 'volume', 'total_turnover')
        result = {}
        for row in _records(raw, fields):
            timestamp = _time(row.get('datetime') or row.get('timestamp'))
            if not timestamp or timestamp > available or not row.get('order_book_id'):
                continue
            if timestamp.date() != asof.date():
                continue
            code = to_standard_code(row['order_book_id'])
            result[code] = dict(price=row.get('last') or row.get('price'),
                pre_close=row.get('prev_close') or row.get('pre_close'), high=row.get('high'), low=row.get('low'),
                upper_limit=row.get('limit_up'), lower_limit=row.get('limit_down'), volume=row.get('volume'),
                amount=row.get('total_turnover'), timestamp=timestamp.isoformat(), available_at=available.isoformat() if live else timestamp.isoformat())
        return result, available

    def _industries(self, ids, day):
        data = self._optional('get_instrument_industry', ids, source='citics_2019', level=1, date=day)
        if data is None:
            data = self._optional('shenwan_instrument_industry', ids, date=day, level=1)
        if data is None and self.injected:
            data = self._optional('get_industry_mapping', ids, date=day)
        if isinstance(data, dict) and all(isinstance(v,str) for v in data.values()):
            return data
        result = {}
        for r in _records(data):
            code = r.get('order_book_id')
            name = r.get('industry_name') or r.get('first_industry_name') or r.get('index_name') or r.get('industry')
            if code and isinstance(name,str):
                result[code] = name
        return result

    def _concepts(self, ids, day):
        if self.injected and not callable(getattr(self.client, 'get_stock_concept', None)):
            return self._optional('get_concept', ids, date=day)
        data = self._optional('get_stock_concept', ids)
        result = {}
        for row in _records(data):
            code, label = row.get('order_book_id'), row.get('concept')
            included = _valid_date(row.get('inclusion_date'))
            if code in ids and isinstance(label, str) and label and included and included <= day:
                result.setdefault(code, set()).add(label)
        return {code: sorted(labels) for code, labels in result.items()}

    def prepare(self, day):
        payload, fetched = self._prepare_payload(day)
        if self._anchor_payload is not payload:
            anchors = prepare_anchors(payload, day, at(day, '09:29:59'), self.store)
            self._remember_payload(payload, fetched)
            self.anchors = anchors
            self._anchor_payload = payload
        return payload

    def prepare_radar_display(self, day):
        """Use current-day metadata for display without advancing the strategy cutoff."""
        payload, fetched = self._prepare_payload(day)
        current = now()
        decision = at(day, '09:29:59')
        cutoff = max(decision, current) if current.date().isoformat() == day else decision
        anchors = prepare_anchors(payload, day, cutoff, self.store)
        self._remember_payload(payload, fetched)
        return payload, anchors

    def _remember_payload(self, payload, fetched):
        if fetched:
            self._check_stop()
            self.store.cache_set('rqsdk:prepared:v2:' + payload['day'], payload)
        self.prepared = payload

    def _prepare_payload(self, day):
        if self.prepared and self.prepared['day'] == day:
            return self.prepared, False
        key = 'rqsdk:prepared:v2:' + day
        cached = self.store.cache_get(key)
        if cached:
            return cached, False
        calendar = self.calendar(day)
        if not calendar['is_open']:
            raise DataError('当日为交易所休市日')
        previous = calendar['previous']
        length = max(35, int(self.settings.get('history_days', 45)))
        dates = self.trading_dates(*calendar_bounds(day, length * 3))[-length-1:]
        if len(dates) <= 1 or dates[-1] != day:
            raise DataError('RQSDK 交易日历没有覆盖监控日期')
        start = dates[0]
        raw = self._call('all_instruments', type='CS', market='cn', date=day)
        meta = {}
        for row in _records(raw, ('order_book_id', 'board_type', 'exchange', 'symbol', 'listed_date', 'de_listed_date',
                                  'special_type','status','special_rules','no_limit','relisting_first_day','delisting_first_day')):
            if (row.get('board_type') not in ('MainBoard', 'SME') or row.get('exchange') not in ('XSHG', 'XSHE')
                    or not row.get('order_book_id')):
                continue
            code = to_standard_code(row['order_book_id'])
            if is_mainboard_10cm_code(code):
                meta[row['order_book_id']] = row
        if not meta:
            raise DataError('RQSDK 主板股票名录为空')
        ids = list(meta)
        st = _flags(self._call('is_st_stock', ids, start_date=start, end_date=day), ids)
        suspended = _flags(self._call('is_suspended', ids, start_date=start, end_date=day), ids)
        shares_by_id = {}
        for r in _records(self._call('get_shares', ids, start_date=start, end_date=day, fields=['circulation_a'])):
            cid, sd, val = r.get('order_book_id'), _valid_date(r.get('date') or r.get('datetime')), r.get('circulation_a')
            if cid and sd and number(val) and val > 0:
                shares_by_id.setdefault(cid, {})[sd] = val
        def share_on(cid, target_day):
            series = shares_by_id.get(cid)
            if not series:
                return None
            if target_day in series:
                return series[target_day]
            prior_days = [sd for sd in series if sd <= target_day]
            return series[max(prior_days)] if prior_days else None
        stock_history = {c: [] for c in ids}
        for raw in self._price(ids, start, previous, '1d', STOCK_FIELDS):
            c, d = raw['order_book_id'], _date(raw.get('date') or raw.get('datetime'))
            if c not in stock_history or d not in dates or d >= day:
                continue
            bar = normalize_daily_bar(dict(raw, date=d, suspended=suspended.get((c,d),False), st=st.get((c,d),False),
                free_float_shares=share_on(c, d), available_at=iso(at(d, '15:00:00'))))
            # JSON payload uses canonical scalar fields only (no pandas timestamps).
            stock_history[c].append({k: bar[k] for k in ('date','close','pre_close','high','low','volume','amount','turnover_pct',
                'suspended','no_limit','st','free_float_shares','available_at') + tuple(k for k in ('upper_limit','lower_limit') if k in bar)})
        for c in ids:
            have = {r['date'] for r in stock_history[c]}
            stock_history[c].extend(dict(date=d,suspended=True) for d in dates[:-1]
                                    if d not in have and suspended.get((c,d)))
        indexes = {c: dict(daily=[]) for c in BENCHMARK_BY_EXCHANGE.values()}
        for raw in self._price(INDEX_IDS, start, previous, '1d', INDEX_FIELDS):
            c, d = to_standard_code(raw['order_book_id']), _date(raw.get('date') or raw.get('datetime'))
            if c in indexes and d in dates and d < day:
                indexes[c]['daily'].append(dict(date=d, close=raw.get('close'), pre_close=raw.get('prev_close'),
                                                 available_at=iso(at(d, '15:00:00'))))
        cutoff = at(day, '09:29:59')
        current_time = now()
        prequotes = {}
        # This endpoint cannot retrieve a past auction snapshot. Outside the
        # window, use the previous session's close rather than a late tick.
        if at(day, '09:15:00') <= current_time <= cutoff:
            prequotes, _ = self._quotes(ids + INDEX_IDS, current_time, live=True)
            prequotes = {c: q for c, q in prequotes.items() if stamp(q['available_at']) <= cutoff}
        for c in indexes:
            last = max(indexes[c]['daily'], key=lambda r: r['date'], default={})
            indexes[c]['pre_close'] = prequotes.get(c, {}).get('pre_close') or last.get('close')
        industry = self._industries(ids, day)
        metadata_at = now()
        same_day = metadata_at.date().isoformat() == day
        stocks = []
        for c, row in meta.items():
            code = to_standard_code(c)
            last = max((r for r in stock_history[c] if number(r.get('close')) and r['close'] > 0), key=lambda r: r['date'], default={})
            raw_q = prequotes.get(code, {})
            pre = raw_q.get('pre_close') or last.get('close')
            quote = dict(pre_close=pre, upper_limit=(raw_q.get('upper_limit') or float(calc_limit_up_price(pre))) if pre else None,
                         lower_limit=(raw_q.get('lower_limit') or float(calc_limit_down_price(pre))) if pre else None)
            delisted_on = _valid_date(row.get('de_listed_date'))
            stocks.append(dict(code=code, name=row.get('symbol') or code, market='MAIN', exchange=code[-2:],
                listing_date=_valid_date(row.get('listed_date')),
                st=st.get((c,day), same_day and row.get('special_type') in ('ST','StarST')),
                suspended=suspended.get((c,day),False),
                **{k:bool(row.get(k)) for k in ('special_rules','no_limit','relisting_first_day','delisting_first_day')},
                delisted=delisted_on <= day if delisted_on else same_day and row.get('status') == 'Delisted',
                daily=stock_history[c], free_float_shares=share_on(c, day), quote=quote,
                industry=industry.get(c), metadata_available_at=iso(metadata_at)))
        payload = dict(schema_version=1, mode='live', source='米筐 rqdatac', day=day, calendar=[calendar],
                       trading_dates=dates, indexes=indexes, stocks=stocks, market_coverage={'expected':len(stocks)})
        if metadata_at > cutoff:
            payload['premarket_reconstructed_at'] = iso(metadata_at)
        return payload, True

    def snapshot(self, asof):
        cutoff = stamp(asof)
        day = cutoff.date().isoformat()
        payload = self.prepare(day)
        quotes, received = self._quotes([to_rq_code(s['code']) for s in payload['stocks']] + INDEX_IDS, cutoff, live=True)
        stocks = [dict(s, quote=quotes.get(s['code'], {})) for s in payload['stocks'] if s['code'] in quotes or s['suspended']]
        indexes = {c: dict(quotes.get(c, {}), daily=q['daily']) for c, q in payload['indexes'].items()}
        fresh = sum(1 for s in stocks if number((s.get('quote') or {}).get('price')) and (s.get('quote') or {}).get('price', 0) > 0)
        with_daily = sum(1 for s in stocks if s.get('daily'))
        acquisition = {
            'discovery_expected': len(payload['stocks']),
            'discovery_matched': len(stocks),
            'fresh_timestamped_quotes': fresh,
            'complete_daily_history_stocks': with_daily,
        }
        return dict(payload, asof=received.isoformat(), stocks=stocks, indexes=indexes, acquisition=acquisition)

    def _minutes(self, codes, day, start, end):
        result = {c: [] for c in codes}
        first_end = (start + timedelta(minutes=1)).replace(second=0, microsecond=0)
        if first_end - timedelta(minutes=1) < start:
            first_end += timedelta(minutes=1)
        if not codes or first_end > end:
            return result
        # Date arguments are reduced to trading days by rqdatac. time_slice
        # selects the end labels, and the local check enforces full closed bars.
        times = (first_end.strftime('%H:%M'), end.strftime('%H:%M'))
        for row in self._price([to_rq_code(c) for c in codes], day, day, '1m', MINUTE_FIELDS, time_slice=times):
            c, e = to_standard_code(row['order_book_id']), _time(row.get('datetime') or row.get('date'))
            if c not in result or not e:
                continue
            s = e - timedelta(minutes=1)  # RQ minute labels are the bar's end.
            if s < start or e > end or s.date().isoformat() != day:
                continue
            result[c].append(dict(start=iso(s), end=iso(e), available_at=iso(e),
                amount=row.get('total_turnover'), **{k: row.get(k) for k in ('open','high','low','close','volume')}))
        return result

    def enrich_candidates(self, day, codes, asof):
        if not codes:
            return {}
        cutoff = stamp(asof)
        previous = self.prepare(day)['calendar'][0]['previous']
        today = self._minutes(codes, day, at(day,'09:30:00'), min(cutoff, at(day,'09:35:00')))
        prior = self._minutes(codes, previous, at(previous,'09:30:00'), at(previous,'09:35:00'))
        ids = [to_rq_code(c) for c in codes]
        industry = self._industries(ids, day)
        concepts = self._concepts(ids, day)
        # Optional vendor-specific supply-chain/news feeds are not assumed available.
        chains = self._optional('get_supply_chain', ids, date=day)
        def lookup(data, code, default):
            return data.get(to_rq_code(code), default) if isinstance(data, dict) else default
        def labels(value):
            return [value] if isinstance(value, str) else [str(x) for x in value] if isinstance(value, (tuple,list)) else []
        return {c: dict(minutes=prior[c]+today[c], industry=lookup(industry,c,None),
                        concepts=labels(lookup(concepts,c,[])), chains=labels(lookup(chains,c,[]))) for c in codes}

    def collect_outcomes(self, report):
        day = report['day']
        codes = sorted({r['code'] for r in chain.from_iterable(report['engines'].values())})
        end = at(day,'15:00:00')
        bars = self._minutes(codes, day, stamp(report['asof']), min(end, now()))
        return dict(mode='live', stocks=[dict(code=c, day=day, end=iso(end), bars=b,
            complete_session=any(r['end'] == iso(end) for r in b)) for c,b in bars.items()])

    def _quota(self):
        data = self._optional('user.get_quota')
        if not isinstance(data, dict):
            return {}
        quota = {k: data[k] for k in ('bytes_limit','bytes_used','remaining_days') if number(data.get(k))}
        if data.get('license_type') in ('FULL', 'TRIAL', 'EDU', 'OTHER'):
            quota['license_type'] = data['license_type']
        return quota

    def probe(self):
        env = self._credentials()
        configured = bool(env['uri'] or env['license'] or (env['username'] and env['password']))
        try:
            installed = self.injected or find_spec('rqdatac') is not None
        except (ValueError, ImportError):
            installed = False
        result = dict(provider=self.name, package_installed=installed,
                      credentials_present={k: bool(v) for k,v in env.items()}, live_verified=False)
        methods = ('all_instruments','get_trading_dates','is_st_stock','is_suspended','get_price','get_shares',
                   'current_snapshot','get_instrument_industry','shenwan_instrument_industry','get_stock_concept','get_supply_chain')
        if not installed or (not configured and not self.injected):
            result['status'] = 'package_not_installed' if not installed else 'pending_authorization'
            result['apis'] = dict.fromkeys(methods, result['status'])
        else:
            try:
                client = self._connect()
                observed = now()
                cal = self.calendar(observed.date().isoformat())
                result['status'] = 'ready'
                result['apis'] = {k: ('available_not_verified' if callable(getattr(client,k,None)) else 'unavailable')
                                  for k in methods}
                result['apis']['get_trading_dates'] = 'ready'
                if self.injected:
                    # An injected client advertises mock capabilities without live requests.
                    result['apis'] = {k:'ready' if callable(getattr(client,k,None)) else 'unavailable' for k in methods}
                else:
                    code = '600000.XSHG'
                    previous = cal['previous']
                    snap_ids = [code, *INDEX_IDS]
                    core = {
                        'all_instruments': lambda: _records(self._call('all_instruments',type='CS',market='cn',date=previous)),
                        'is_st_stock': lambda: _flags(self._call('is_st_stock',[code],start_date=previous,end_date=previous),[code]),
                        'is_suspended': lambda: _flags(self._call('is_suspended',[code],start_date=previous,end_date=previous),[code]),
                        'get_price': lambda: (self._price([code],previous,previous,'1d',STOCK_FIELDS)
                            and set(INDEX_IDS) <= {r.get('order_book_id') for r in self._price(INDEX_IDS,previous,previous,'1d',INDEX_FIELDS)}
                            and self._minutes([to_standard_code(code)],previous,at(previous,'09:30:00'),at(previous,'09:35:00'))[to_standard_code(code)]),
                        'get_shares': lambda: _records(self._call('get_shares',[code],start_date=previous,end_date=previous,fields=['circulation_a'])),
                        'current_snapshot': lambda: set(snap_ids) <= {row.get('order_book_id') for row in
                            _records(self._call('current_snapshot',snap_ids), ('order_book_id','datetime','last'))
                            if _time(row.get('datetime')) and number(row.get('last')) and row['last'] > 0},
                    }
                    enrichment = {
                        'get_instrument_industry': lambda: _records(self._call('get_instrument_industry',[code],source='citics_2019',level=1,date=previous)),
                        'shenwan_instrument_industry': lambda: _records(self._call('shenwan_instrument_industry',[code],date=previous,level=1)),
                        'get_stock_concept': lambda: _records(self._call('get_stock_concept',[code])),
                    }
                    for api, check in {**core, **enrichment}.items():
                        if result['apis'][api] == 'unavailable':
                            continue
                        try:
                            result['apis'][api] = 'ready' if check() else 'empty'
                        except DataError:
                            result['apis'][api] = 'pending_authorization'
                    result['live_verified'] = all(result['apis'][api] == 'ready' for api in core)
                    if not result['live_verified']:
                        result['status'] = 'pending_authorization'
                quota = self._quota()
                if quota:
                    result['quota'] = quota
            except DataError as exc:
                result.update(status='pending_authorization', message=str(exc), apis=dict.fromkeys(methods,'pending_authorization'))
        return result
