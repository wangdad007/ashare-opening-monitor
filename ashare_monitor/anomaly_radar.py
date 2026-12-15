"""Mainboard radar. Prices and hit tests always come from the statutory engine."""
from dataclasses import replace
from datetime import date, timedelta
import json
import math
import os
from pathlib import Path

from . import anomaly as rules
from .common import DataError, stamp
from .providers.base import to_rq_code, to_standard_code

STATUTORY_INDICES = {'000002.XSHG': '上证A股', '399107.XSHE': '深证A股'}
LABEL = {'S2+': '10日100%', 'S3+': '30日200%', 'S1+': '10日4次',
         'resumption_10d': '复牌10日', 'A1+': '3日20%'}
SPECS = {key: (key[:2].lower()+'_anchors', *rules.PRICE_RULES[key], rules.PRICE_RULES[key[:2]+'-'][1])
         for key in ('S2+', 'S3+', 'A1+')}
WATCH_KEYS = ('key_monitoring', 'resumption_stocks', 'recent_suspensions')


def load_anomaly_watchlists(data_dir):
    """Optional anomaly_watch_lists.json:
    {"key_monitoring":[{"code":"603030.SH","name":"全筑股份","start_date":"2026-12-04",
    "end_date":"2026-12-17","reason":"..."}],"resumption_stocks":[{"code":"603030.SH",
    "name":"全筑股份","resume_date":"2026-12-04","suspend_date":"2026-12-01"}],
    "recent_suspensions":[{"code":"603030.SH","suspend_date":"2026-12-01"}]}
    """
    path = Path(data_dir).absolute() / 'anomaly_watch_lists.json'
    try:
        if any(p.is_symlink() for p in path.parents) or not path.is_file():
            return {}
        with open(path, 'rb', opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW)) as stream:
            data = json.loads(stream.read(1024 * 1024))
        return {k: [r for r in data[k] if isinstance(r, dict)] for k in WATCH_KEYS
                if isinstance(data, dict) and isinstance(data.get(k), list)}
    except (ValueError, OSError, RecursionError):
        return {}


def _items(rows):
    for item in rows:
        r = item if isinstance(item, dict) else vars(item)
        try:
            std = to_standard_code(r.get('code'))
            if rules.is_mainboard_10cm_code(std):
                yield dict(r, code=to_rq_code(std), std_code=std, bare_code=std[:6])
        except DataError:
            continue


def _watch(day, rank, lists, notices):
    recent, monitoring, resumed = [], [], {}
    since = (date.fromisoformat(day) - timedelta(days=29)).isoformat()
    for r in _items(lists.get('resumption_stocks', [])):
        start = r.get('resume_date')
        if isinstance(start, str) and start in rank and 0 <= rank[day]-rank[start] < 10:
            resumed[r['code']] = start
    for r in _items(lists.get('key_monitoring', [])):
        start, end = r.get('start_date'), r.get('end_date')
        try:
            date.fromisoformat(start)
            date.fromisoformat(end)
        except (ValueError, TypeError):
            continue
        if start > day or end < since or end < start:
            continue
        elapsed = sum(start <= d <= min(day, end) for d in rank) if start >= min(rank) else None
        left = sum(day < d <= end for d in rank) if end <= max(rank) else None
        if left is None:
            try:
                left = len(rules.build_calendar_rank(start_day=day, end_day=end))-1
            except (DataError, ValueError, OSError):
                pass
        monitoring.append(dict(code=r['code'], name=r.get('name'), bare_code=r['bare_code'],
                               std_code=r['std_code'], start_date=start, end_date=end, reason=r.get('reason'),
                               status='已结束' if day > end else '监管中', day_index=elapsed,
                               window_day_label=f'第{elapsed}日' if elapsed else None, remaining_days=left))
    for r in _items(notices):
        if r.get('rule') in ('S1+', 'S2+', 'S3+', 'S4') and since <= str(r.get('day')) <= day:
            recent.append({k: r.get(k) for k in 'code std_code bare_code name day rule start end pct'.split()})
    for r in _items(lists.get('recent_suspensions', [])):
        stamp = r.get('suspend_date') or r.get('day')
        if isinstance(stamp, str) and since <= stamp <= day:
            recent.append(dict(code=r['code'], bare_code=r['bare_code'], std_code=r['std_code'],
                               name=r.get('name'), day=stamp, rule='停牌', start=stamp, end=r.get('resume_date')))
    return resumed, monitoring, sorted(recent, key=lambda r: r['day'], reverse=True)


def _scan(a, price, index, key):
    attr, width, up, down = SPECS[key]
    windows = getattr(a, attr)
    (bound, w, hit), (_, _, negative) = rules._scan(windows, price/a.pre_close, index, up, down, a, price)
    if not w:
        return None
    trigger, safe = rules._reverse_fields(bound, a, w, index, up)
    return dict(rule=key, rule_label=LABEL[key], window_days=w.valid_days_in_window,
                window_limit=width, start_day=w.start_day, today_triggered=bool(hit),
                downward_hit=bool(negative), trigger_price=trigger, safe_price=safe,
                deviation_pct=(w.f_hist*price/a.pre_close-index/w.i_prev)*100,
                trigger_gain_pct=(trigger/a.pre_close-1)*100, safe_gain_pct=(safe/a.pre_close-1)*100,
                distance_to_trigger_pct=(trigger/price-1)*100, today_space_pct=(trigger-price)/a.pre_close*100,
                limit_up_triggers=a.upper_limit > safe)


def _multi(a1, key, start, n):
    return dict(a1, rule=key, rule_label=LABEL[key], window_limit=10, window_days=n, start_day=start,
                a1_start_day=a1['start_day'], a1_window_days=a1['window_days'])


def _scenarios(a, key):
    attr, _, threshold, _ = SPECS.get(key, SPECS['A1+'])
    windows = getattr(a, attr)
    pre = windows[0].i_prev
    for s in (-1., 0., 1.):
        bound, w = rules._scenario_bound(windows, pre*(1+s/100), threshold)
        trigger, safe = rules._reverse_fields(bound, a, w, pre, threshold, s)
        yield dict(index_change_pct=s, trigger_price=trigger, safe_price=safe, limit_up_triggers=a.upper_limit > safe)


def _tomorrow(a, price, index, rank, day, scans, resume, n):
    next_day = rank.next_trading_day(day)
    hits = {}
    for key, scan in scans.items():
        if scan and scan['today_triggered']:
            hits[key] = scan['start_day']
        if scan and scan['downward_hit']:
            hits[key[:2]+'-'] = scan['start_day']
    for sign, queue in (('+', a.s1_plus_prior), ('-', a.s1_minus_prior)):
        if 'A1'+sign in hits and len(queue) >= 3:
            hits['S1'+sign] = queue[0][0]
    b, state = rules._roll_price_anchors(a, price, index, rank, day, next_day, hits)
    prior = [d for d, _ in state.a1_plus_days if d in rank and rank[day]+1-rank[d] < 10]
    s2 = _scan(b, price, index, 'S2+')
    options = [s2, _scan(b, price, index, 'S3+')]
    if len(prior) >= 3 or 0 < n < 10:
        ordinary = _scan(b, price, index, 'A1+')
        if 0 < n < 10:
            options.append(_multi(ordinary, 'resumption_10d', resume, n+1))
        if len(prior) >= 3:
            options.append(_multi(ordinary, 'S1+', prior[0], rank[day]+2-rank[prior[0]]))
    best = min(options, key=lambda r: r['trigger_price'])
    if best['start_day'] in rank:
        best['window_days'] = rank[day]+2-rank[best['start_day']]
    fields = ('rule rule_label window_days window_limit start_day trigger_price safe_price '
              'trigger_gain_pct safe_gain_pct deviation_pct limit_up_triggers')
    scenarios = list(_scenarios(b, best['rule'])) if best['limit_up_triggers'] or best['trigger_gain_pct'] <= 10.5 else []
    return dict({'tomorrow_'+k: best[k] for k in fields.split()}, tomorrow_space_pct=best['trigger_gain_pct'],
                tomorrow_day=next_day, tomorrow_scenarios=scenarios, tomorrow_assumed_reset=sorted(hits),
                tomorrow_scenario='按现价假设收盘，非正式认定，以收盘与公告为准',
                tomorrow_upper_limit=b.upper_limit, tomorrow_pre_close=price), s2['limit_up_triggers']


def _valid(v):
    return type(v) in (int, float) and math.isfinite(v) and v > 0


def stale_tick(tick_time, updated_at):
    if not updated_at:
        return False
    try:
        tick, now = stamp(tick_time), stamp(updated_at)
    except DataError:
        return True
    if tick.date() != now.date() or tick > now + timedelta(seconds=5):
        return True

    def elapsed(t):
        seconds = t.hour*3600 + t.minute*60 + t.second
        return sum(max(0, min(seconds, end)-start) for start, end in
                   ((9*3600+1800, 11*3600+1800), (13*3600, 15*3600)))

    return elapsed(now)-elapsed(tick) > 60


def evaluate_anomaly_radar(precomputed, rank, quotes, benchmarks, official_notices=(), watchlists=None,
                           *, notice_status=None, is_demo=False, updated_at=None):
    day = precomputed.day
    resumed, monitoring, recent = _watch(day, rank, watchlists or {}, official_notices or ())
    active = {r['code']: r for r in monitoring if r['status'] == '监管中'}
    marks = {}
    for code, name in STATUTORY_INDICES.items():
        std = to_standard_code(code)
        q = benchmarks.get(code) or benchmarks.get(std) or {}
        pre = q.get('pre_close')
        if not _valid(pre):
            pre = precomputed.index_pre_closes.get(std)
        stale = bool(q) and stale_tick(q.get('tick_time'), updated_at)
        live = _valid(q.get('price')) and not stale
        price = q['price'] if live else pre
        marks[code] = dict(code=code, name=name, pre_close=pre, price=price, tick_time=q.get('tick_time'),
                           gain_pct=(price/pre-1)*100 if _valid(pre) else None, estimated=not live, stale=stale,
                           status='基准陈旧，待更新' if stale else '实时' if live else '昨收估算')
    today, tomorrow, hot, by_code = [], [], [], {}
    multi = dict(resumption_10d=[], s1_multi=[], near_s2=[])
    unavailable = {}
    for a in precomputed.stocks.values():
        code = to_rq_code(a.code)
        std = to_standard_code(code)
        q = quotes.get(code) or quotes.get(std) or {}
        price = q.get('price')
        if not q:
            price = a.pre_close
        elif not is_demo:
            pre = q.get('pre_close')
            up = q.get('limit_up', q.get('upper_limit'))
            down = q.get('limit_down', q.get('lower_limit'))
            if stale_tick(q.get('tick_time'), updated_at):
                unavailable[code] = dict(status='个股行情陈旧，待更新', tick_time=q.get('tick_time'))
                continue
            if (not all(map(_valid, (price, pre, up, down))) or not down <= price <= up
                    or abs(up-float(rules.calc_limit_up_price(pre))) > .005
                    or abs(down-float(rules.calc_limit_down_price(pre))) > .005):
                unavailable[code] = dict(status='参考价待核验', tick_time=q.get('tick_time'))
                continue
            a = replace(a, pre_close=pre, upper_limit=up, lower_limit=down)
        mark = marks[to_rq_code(a.benchmark_code)]
        index = mark['price']
        if not all(map(_valid, (index, price, a.pre_close))):
            continue
        scans = {k: _scan(a, price, index, k) for k in SPECS}
        for scan in scans.values():
            if scan:
                scan['valid_days_in_window'] = scan['window_days']
                scan['window_days'] = rank[day]-rank[scan['start_day']]+1
        ordinary, short = scans['A1+'], scans['S2+']
        severe = [r for r in (short, scans['S3+']) if r]
        prior = a.s1_plus_prior
        count = len(prior)
        age = rank[day]-rank[prior[0][0]]+1 if count and prior[0][0] in rank else None
        resume = resumed.get(code)
        n = rank[day]-rank[resume]+1 if resume else 0
        special = {}
        if ordinary and n:
            special['resumption_10d'] = _multi(ordinary, 'resumption_10d', resume, n)
            severe.append(special['resumption_10d'])
        if ordinary and count >= 2 and age:
            s1 = _multi(ordinary, 'S1+', prior[0][0], age)
            if count >= 3:
                severe.append(s1)
            else:
                s1.update(rule='A1+', rule_label='两次异动')
            special['s1_multi'] = s1
        if not severe:
            continue
        best = min(severe, key=lambda r: r['trigger_price'])
        forecast, next_short = _tomorrow(a, price, index, rank, day, scans, resume, n)
        now = best['today_triggered'] or best['limit_up_triggers'] or best['today_space_pct'] <= 5
        soon = forecast['tomorrow_limit_up_triggers'] or forecast['tomorrow_space_pct'] <= 10.5
        if short and (short['deviation_pct'] >= 60 or short['limit_up_triggers'] or next_short):
            special['near_s2'] = short
        negative = [k.replace('+', '-') for k, r in scans.items() if r and r['downward_hit']]
        if 'A1-' in negative and len(a.s1_minus_prior) >= 3:
            negative.append('S1-')
        meaningful = now or soon or special or best['deviation_pct'] >= 15 or best['today_space_pct'] <= 55
        if not (meaningful or negative or code in active or (ordinary and ordinary['today_triggered'])):
            continue
        primary = best
        if not now and not soon:
            if n or (count == 2 and 's1_multi' in special):
                primary = next(iter(special.values()))
            elif ordinary and (ordinary['today_triggered'] or 'A1-' in negative):
                primary = ordinary
        badge = ('已触发' if now and best['today_triggered'] else f'复牌第{n}日' if n else
                 f'{count}次·第{age}日' if count >= 2 else '监管期' if code in active else
                 '下行异动' if negative else f"第{primary['window_days']}日")
        level = 'today' if now else 'tomorrow' if soon else 'multi' if special else 'watch'
        price_estimated = q.get('price') is None
        base = dict(code=code, std_code=std, bare_code=code[:6], name=a.name or q.get('name') or code[:6], sector=q.get('sector'),
                    price=price, pre_close=a.pre_close, upper_limit=a.upper_limit, lower_limit=a.lower_limit,
                    current_gain_pct=(price-a.pre_close)/a.pre_close*100,
                    gain_pct=(price-a.pre_close)/a.pre_close*100, end_day=day, tick_time=q.get('tick_time'),
                    estimated=price_estimated or mark['estimated'], stock_estimated=price_estimated,
                    benchmark_estimated=mark['estimated'], benchmark_stale=mark['stale'], downward_rules=negative,
                    s1_count=count, s1_day=age, s1_days_to_expire=10-age if age else None,
                    days_to_expire=10-age if age else None, is_resumption_10d=bool(n), resumption_day=n or None,
                    monitoring=active.get(code), badge=badge, level=level, **forecast,
                    badge_tone='critical' if now else 'monitor' if code in active else 'amber')
        if a.history_complete and price == a.upper_limit and q.get('price') is not None:
            streak = 1
            for close, prev in a.price_ratios:
                if close != float(rules.calc_limit_up_price(prev)):
                    break
                streak += 1
            if streak >= 2:
                base['streak_label'] = f'{streak}连板'
        if ordinary:
            base.update(today_a1_space_pct=ordinary['today_space_pct'], a1_trigger_price=ordinary['trigger_price'],
                        a1_safe_price=ordinary['safe_price'], a1_triggered=ordinary['today_triggered'])

        def row(r):
            days = r['window_days']
            return dict(base | r, window_day_label=f'第{days}日', days_to_roll_off=max(0, r['window_limit']-days),
                        scenarios=list(_scenarios(a, r['rule'])))

        entry = row(primary)
        by_code[code] = entry
        if now:
            today.append(entry)
        if soon:
            tomorrow.append(entry)
        for key, risk in special.items():
            multi[key].append(entry if risk is primary else row(risk))
        if meaningful:
            hot.append(entry)
    today.sort(key=lambda r: (not r['today_triggered'], r['today_space_pct'], r['code']))
    tomorrow.sort(key=lambda r: (r['tomorrow_space_pct'], r['code']))
    multi['s1_multi'].sort(key=lambda r: (-r['s1_count'], r['today_a1_space_pct'], r['code']))
    multi['near_s2'].sort(key=lambda r: (-r['deviation_pct'], r['code']))
    hot.sort(key=lambda r: (r['today_space_pct'], -r['deviation_pct'], r['code']))
    hot = hot[:40]
    multiple = {r['code'] for group in multi.values() for r in group}
    alerts = multiple | {r['code'] for r in today+tomorrow+hot} | set(active)
    by_code = {c: r for c, r in by_code.items() if c in alerts or r['downward_rules'] or r.get('a1_triggered')}
    summary = dict(today_severe_count=len(today), tomorrow_severe_count=len(tomorrow),
                   multi_anomaly_count=len(multiple), hot_count=len(hot), key_monitoring_count=len(monitoring),
                   recent_severe_count=len(recent), alert_stock_count=len(by_code))
    return dict(schema_version=1, day=day, is_demo=is_demo, updated_at=updated_at, rules_version=rules.RULES_VERSION,
                universe=len(precomputed.stocks), unavailable=unavailable, benchmarks=marks, summary=summary, today_severe=today,
                tomorrow_severe=tomorrow, multi_anomaly=multi, hot_deviations=hot, by_code=by_code,
                recent_severe=recent, key_monitoring=monitoring, watch_codes=sorted(active.keys() | resumed.keys()),
                notice_status=notice_status or dict(synced_days=0, latest_date=None, states=0))


def build_preview_anomaly_radar(db, day, stocks, static_meta):
    """Use the same synthetic closes for the chart, historical replay and the radar."""
    from .board_static import _history
    rows = sorted((r for r in stocks if rules.is_mainboard_10cm_code(to_standard_code(r['code']))
                   and r['code'] in static_meta and 'ST' not in r['name'].upper()),
                  key=lambda r: (r['code'] != '002268.XSHE', r['code']))[:16]
    dates = [b[0] for b in next(iter(static_meta.values()))['daily_bars']]+[day]
    rank = rules.build_calendar_rank(dates)
    indexes = {k: dict(pre_close=1000., price=1000., tick_time=day+'T14:36:00+08:00',
                       daily=[dict(date=d, pre_close=1000., close=1000.) for d in dates[:-1]])
               for k in rules.BENCHMARK_BY_EXCHANGE.values()}
    # A flat 12.30 base and seven gains ending at 23.40. Set the synthetic
    # benchmark so the exact 99.995 cutoff lands on 24.59.
    indexes['399107.SZ']['price'] = (24.59/12.30-.99995)*1000
    history, watch, recent = [], {}, []
    for i, r in enumerate(rows):
        code = r['code']
        pre = r['pre_close']
        length = [7, 9, 9, 9, 6, 2][i] if i < 6 else 9
        offset = int(i in (3, 4))
        ratio = [pre/12.30, 1.855, 1.86, 1.07**9*1.065, 1.07**6*1.065, 1.18][i] if i < 6 else 1.815-i*.003
        bars, daily = [], []
        prior_rally = i in (6, 7)
        last = round(pre/ratio/(2.01/1.5 if prior_rally else 1), 2)
        for j, (stamp, *_, volume) in enumerate(static_meta[code]['daily_bars']):
            remaining = min(length, max(0, len(dates)-2-j-offset))
            if i in (3, 4):
                factor = 1 if j == len(dates)-2 else 1.065*1.07**remaining
            elif i in (1, 2) or i >= 6:
                # Slow first six sessions, then a three-session acceleration.
                tail = ratio/1.42
                factor = tail**(remaining/3) if remaining <= 3 else tail*1.42**((remaining-3)/6)
            else:
                factor = ratio**(remaining/length)
            if prior_rally:
                # Earlier ten-session rally, then six sessions of retracement.
                distance = len(dates)-17-j
                factor *= 2.01**(min(10, max(0, distance))/10)/1.5**(min(6, max(0, distance+6))/6)
            close = round(pre/factor, 2)
            bars.append([stamp, last, close, max(last, close), min(last, close), volume])
            daily.append(dict(date=stamp, close=close, pre_close=last, volume=volume))
            last = close
        static_meta[code].update(_history(bars))
        r['gain_5d_pct'] = (r['price']/bars[-5][2]-1)*100
        history.append(dict(code=to_standard_code(code), name=r['name'], market='MAIN', pre_close=pre, daily=daily))
        identity = dict(code=code, name=r['name'])
        if i == 5:
            watch = dict(resumption_stocks=[dict(identity, resume_date=dates[-6])],
                         key_monitoring=[dict(identity, start_date=dates[-6], end_date=day, reason='演练')])
        if i in (6, 7):
            recent.append(dict(identity, day=dates[-17], rule='S2+', pct=(daily[-16]['close']/daily[-25]['pre_close']-1)*100,
                               start=dates[-26], end=dates[-17]))
    market = rules.precompute_market_anchors(dict(day=day, trading_dates=dates, stocks=history, indexes=indexes))
    return evaluate_anomaly_radar(market, rank, {r['code']: r for r in rows}, indexes, recent, watch,
                                  is_demo=True, updated_at=day+'T14:36:00+08:00')


COMPACT = dict(badge='badge', tone='badge_tone', day_label='window_day_label', level='level',
               trigger_price='trigger_price', safe_price='safe_price', today_space_pct='today_space_pct',
               tomorrow_space_pct='tomorrow_space_pct')


def attach_radar(board, radar):
    board['anomaly_radar'] = radar
    for r in board.get('stocks', []):
        item = radar['by_code'].get(r['code'])
        unavailable = radar.get('unavailable', {}).get(r['code'])
        for field, key in COMPACT.items():
            if item:
                r['anomaly_'+field] = item.get(key)
            else:
                r.pop('anomaly_'+field, None)
        if unavailable:
            r['anomaly_badge'] = unavailable['status']
    return board


def pinned_codes(radar):
    rows = radar['today_severe'] + radar['tomorrow_severe']
    for group in radar['multi_anomaly'].values():
        rows.extend(group)
    # Hot rankings include estimated prices and are display-only.
    return tuple(dict.fromkeys([*radar.get('watch_codes', ()), *(r['code'] for r in rows)]))[:50]


def save_anchors(path, market, rank, verified):
    import gzip
    from tempfile import NamedTemporaryFile
    if path.parent.is_symlink():
        raise OSError('无效缓存目录')
    path.parent.mkdir(exist_ok=True, parents=True)
    payload = dict(version=2, day=market.day, dates=list(rank), verified=sorted(verified),
                   indexes=market.index_pre_closes, stocks={c: vars(a) for c, a in market.stocks.items()})
    with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        try:
            with gzip.GzipFile(fileobj=temp, mode='wb', compresslevel=2) as stream:
                stream.write(json.dumps(payload, allow_nan=False, separators=(',', ':')).encode())
            temp.close()
            os.replace(temp.name, path)
        finally:
            Path(temp.name).unlink(missing_ok=True)


def load_anchors(path, day):
    import gzip
    import zlib
    if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
        return None
    try:
        with gzip.open(path, 'rb') as stream:
            raw = json.loads(stream.read(64*1024*1024))
        if raw['version'] != 2 or raw['day'] != day:
            return None
        stocks = {}
        for code, fields in raw['stocks'].items():
            for attr, *_ in SPECS.values():
                fields[attr] = tuple(rules.Window(*w) for w in fields[attr])
            fields['a2_candidates'] = tuple(rules.TurnoverWindow(*w) for w in fields['a2_candidates'])
            for attr in ('s1_plus_prior', 's1_minus_prior', 'price_ratios'):
                fields[attr] = tuple(map(tuple, fields[attr]))
            stocks[code] = rules.StockAnchor(**fields)
        return rules.PrecomputedMarket(day, stocks, raw['indexes']), rules.build_calendar_rank(raw['dates']), raw['verified']
    except (KeyError, ValueError, TypeError, OSError, EOFError, zlib.error, AttributeError):
        return None
