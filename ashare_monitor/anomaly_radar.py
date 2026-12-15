"""Mainboard radar. Prices and hit tests always come from the statutory engine."""
from collections import defaultdict
from dataclasses import replace
from datetime import date, time, timedelta
import json
import math
import os
from pathlib import Path

from . import anomaly as rules
from .anomaly import _first_trigger_tick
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
        if not isinstance(data, dict):
            return {}
        result = {k: [r for r in data[k] if isinstance(r, dict)] for k in WATCH_KEYS
                  if isinstance(data.get(k), list)}
        try:
            result['updated_at'] = date.fromisoformat(data.get('updated_at')).isoformat()
        except (ValueError, TypeError):
            pass
        return result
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
    severe_since = (date.fromisoformat(day) - timedelta(days=59)).isoformat()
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
        if r.get('rule') in ('S1+', 'S1-', 'S2+', 'S2-', 'S3+', 'S3-', 'S4') and severe_since <= str(r.get('day')) <= day:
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
    theoretical, safe = rules._reverse_fields(bound, a, w, index, up)
    trigger = _first_trigger_tick(safe, up)
    return dict(rule=key, rule_label=LABEL[key], window_days=w.valid_days_in_window,
                window_limit=width, start_day=w.start_day, today_triggered=bool(hit),
                hit_start_day=hit.start_day if hit else None,
                downward_hit=bool(negative), downward_hit_start_day=negative.start_day if negative else None,
                trigger_price=trigger, theoretical_trigger_price=theoretical, safe_price=safe,
                deviation_pct=(w.f_hist*price/a.pre_close-index/w.i_prev)*100,
                trigger_gain_pct=(trigger/a.pre_close-1)*100, safe_gain_pct=(safe/a.pre_close-1)*100,
                distance_to_trigger_pct=(trigger/price-1)*100, today_space_pct=(trigger-price)/a.pre_close*100,
                limit_up_triggers=a.upper_limit > safe)


def _price_window(row, rank, ordinal):
    if row is None:
        return None
    start = row['start_day']
    days = ordinal-rank[start]+1 if start in rank else row['window_days']
    return dict(row, valid_days_in_window=row['window_days'], window_days=days,
                price_start_day=start, price_window_days=days, price_window_limit=row['window_limit'],
                price_days_to_roll_off=max(0, row['window_limit']-days))


def _multi(a1, key, start, n):
    # Retain the legacy progress fields for old snapshots and clients.
    # A1 price, trigger and historical shading use the explicit price fields.
    return dict(a1, rule=key, rule_label=LABEL[key], window_limit=10, window_days=n, start_day=start,
                a1_start_day=a1['start_day'], a1_window_days=a1['window_days'])


def _scenarios(a, key):
    attr, _, threshold, _ = SPECS.get(key, SPECS['A1+'])
    windows = getattr(a, attr)
    pre = windows[0].i_prev
    for s in (-1., 0., 1.):
        bound, w = rules._scenario_bound(windows, pre*(1+s/100), threshold)
        theoretical, safe = rules._reverse_fields(bound, a, w, pre, threshold, s)
        yield dict(index_change_pct=s, trigger_price=_first_trigger_tick(safe, threshold),
                   theoretical_trigger_price=theoretical, safe_price=safe, limit_up_triggers=a.upper_limit > safe)


def _assumed_hits(a, scans):
    hits = {}
    for key, scan in scans.items():
        if scan and scan['today_triggered']:
            hits[key] = scan['hit_start_day']
        if scan and scan['downward_hit']:
            hits[key[:2]+'-'] = scan['downward_hit_start_day']
    for sign, queue in (('+', a.s1_plus_prior), ('-', a.s1_minus_prior)):
        if 'A1'+sign in hits and len(queue) >= 3:
            hits['S1'+sign] = queue[0][0]
    return hits


def _s1_progress(days, rank, ordinal):
    start = days[0] if days else None
    return dict(s1_count=len(days), s1_day=ordinal-rank[start]+1 if start else None,
                s1_start_day=start, s1_window_days=ordinal-rank[start]+1 if start else None, s1_window_limit=10)


def _tomorrow(a, price, index, rank, day, scans, resume, n, confirmed=None):
    next_day = rank.next_trading_day(day)
    ordinal = rank[day] + 1
    hits = _assumed_hits(a, scans) if confirmed is None else confirmed
    b, state = rules._roll_price_anchors(a, price, index, rank, day, next_day, hits)
    prior = [d for d, _ in state.a1_plus_days if d in rank and ordinal-rank[d] < 10]
    s2 = _price_window(_scan(b, price, index, 'S2+'), rank, ordinal)
    options = [s2, _price_window(_scan(b, price, index, 'S3+'), rank, ordinal)]
    if len(prior) >= 3 or 0 < n < 10:
        ordinary = _price_window(_scan(b, price, index, 'A1+'), rank, ordinal)
        if 0 < n < 10:
            options.append(_multi(ordinary, 'resumption_10d', resume, n+1))
        if len(prior) >= 3:
            options.append(_multi(ordinary, 'S1+', prior[0], ordinal+1-rank[prior[0]]))
    best = min(options, key=lambda r: r['theoretical_trigger_price'])
    fields = ('rule rule_label window_days window_limit start_day '
              'price_start_day price_window_days price_window_limit price_days_to_roll_off '
              'trigger_price theoretical_trigger_price safe_price trigger_gain_pct safe_gain_pct '
              'deviation_pct limit_up_triggers')
    progress = {'tomorrow_'+k: v for k, v in _s1_progress(prior, rank, ordinal).items()}

    def forecast(risk):
        scenarios = list(_scenarios(b, risk['rule'])) if _near_tomorrow(risk) else []
        return dict(progress, **{'tomorrow_'+k: risk[k] for k in fields.split()},
                    tomorrow_space_pct=risk['trigger_gain_pct'], tomorrow_day=next_day,
                    tomorrow_scenarios=scenarios, tomorrow_assumed_reset=sorted(hits),
                    tomorrow_scenario=('按今日公告重置，假设次日基准不变' if confirmed is not None
                                       else '按现价假设收盘，非正式认定，以收盘与公告为准'),
                    tomorrow_upper_limit=b.upper_limit, tomorrow_pre_close=price,
                    tomorrow_resumption_day=n+1 if 0 < n < 10 else None,
                    tomorrow_resumption_start_day=resume if 0 < n < 10 else None)

    nearest = forecast(best)
    return nearest, forecast(s2) if best is not s2 else nearest


def _near_tomorrow(risk):
    return risk['limit_up_triggers'] or risk['trigger_gain_pct'] <= 10.5


def _valid(v):
    return type(v) in (int, float) and math.isfinite(v) and v > 0


def stale_tick(tick_time, updated_at, *, sealed=False, feed_time=None):
    if not updated_at:
        return False
    try:
        tick, now = stamp(tick_time), stamp(updated_at)
    except DataError:
        return True
    if tick.date() != now.date() or tick > now + timedelta(seconds=5):
        return True
    # The stock's last accepted trade can precede the closing print while still
    # belonging to the closing auction. Earlier ticks keep the 60-second rule.
    if now.time() >= time(15) and tick.time() >= time(14, 58, 59):
        return False
    if sealed and feed_time and not stale_tick(feed_time, updated_at):
        return False

    def elapsed(t):
        seconds = t.hour*3600 + t.minute*60 + t.second
        return sum(max(0, min(seconds, end)-start) for start, end in
                   ((9*3600+1800, 11*3600+1800), (13*3600, 15*3600)))

    return elapsed(now)-elapsed(tick) > 60


def stock_quote_stale(quote, updated_at, *, feed_time=None):
    price = quote.get('price')
    up = quote.get('limit_up', quote.get('upper_limit'))
    down = quote.get('limit_down', quote.get('lower_limit'))
    b1, a1 = quote.get('b1'), quote.get('a1')
    sealed = _valid(price) and (
        price == up == b1 and not _valid(a1) or price == down == a1 and not _valid(b1)
    )
    return stale_tick(quote.get('tick_time'), updated_at, sealed=sealed, feed_time=feed_time)


def evaluate_anomaly_radar(precomputed, rank, quotes, benchmarks, official_notices=(), watchlists=None,
                           *, notice_status=None, is_demo=False, updated_at=None, premarket=None):
    day = precomputed.day
    watchlists = watchlists or {}
    official_notices = tuple(official_notices or ())
    notice_status = notice_status or dict(synced_days=0, latest_date=None, states=0)
    if premarket is None:
        premarket = not updated_at or stamp(updated_at).time() < time(9, 25)
    premarket = not quotes and premarket and not is_demo
    resumed, monitoring, recent = _watch(day, rank, watchlists, official_notices)
    active = {r['code']: r for r in monitoring if r['status'] == '监管中'}
    today_notices = defaultdict(dict)
    official_a1 = defaultdict(set)
    official_s1_reset = defaultdict(str)
    ordinal = rank[day]
    for r in _items(official_notices):
        event_day, code, rule = r.get('day'), r['code'], r.get('rule')
        if event_day == day and rule:
            today_notices[code][rule] = r.get('start')
        elif event_day in rank and 0 < ordinal-rank[event_day] < 10:
            if rule == 'A1+':
                official_a1[code].add(event_day)
            elif rule in ('S1+', 'S1-'):
                official_s1_reset[code] = max(event_day, official_s1_reset[code])
    today_verified = notice_status.get('latest_date') == day and day not in (notice_status.get('failed_days') or ())
    marks = {}
    for code, name in STATUTORY_INDICES.items():
        std = to_standard_code(code)
        q = benchmarks.get(code) or benchmarks.get(std) or {}
        pre = q.get('pre_close')
        if not _valid(pre):
            pre = precomputed.index_pre_closes.get(std)
        stale = bool(q) and stale_tick(q.get('tick_time'), updated_at)
        live = _valid(q.get('price')) and _valid(pre) and not stale
        price = q['price'] if live else pre
        source = (q.get('quote_source') or ('演练' if is_demo else '米筐')) if live else '昨收估算'
        marks[code] = dict(code=code, name=name, pre_close=pre, price=price, tick_time=q.get('tick_time'),
                           gain_pct=(price/pre-1)*100 if _valid(pre) else None, estimated=not live, stale=stale,
                           quote_source=source,
                           status='基准陈旧，待更新' if stale else '公开行情' if live and source == '公开行情'
                           else '实时' if live else '昨收估算')
    today, tomorrow, hot, by_code = [], [], [], {}
    multi = dict(resumption_10d=[], s1_multi=[], near_s2=[])
    unavailable, estimated_watch = {}, []
    coverage_count = estimated_count = 0
    for a in precomputed.stocks.values():
        code = to_rq_code(a.code)
        std = to_standard_code(code)
        benchmark_code = to_rq_code(a.benchmark_code)
        mark = marks[benchmark_code]
        q = quotes.get(code) or quotes.get(std) or {}
        price_estimated = not q
        price = a.pre_close if price_estimated else q.get('price')
        if q and not is_demo:
            pre = q.get('pre_close')
            up = q.get('limit_up', q.get('upper_limit'))
            down = q.get('limit_down', q.get('lower_limit'))
            if stock_quote_stale(q, updated_at, feed_time=None if mark['estimated'] else mark['tick_time']):
                unavailable[code] = dict(status='个股行情陈旧，待更新', tick_time=q.get('tick_time'))
                continue
            if (not all(map(_valid, (price, pre, up, down))) or not down <= price <= up
                    or abs(up-float(rules.calc_limit_up_price(pre))) > .005
                    or abs(down-float(rules.calc_limit_down_price(pre))) > .005):
                unavailable[code] = dict(status='参考价待核验', tick_time=q.get('tick_time'))
                continue
            a = replace(a, pre_close=pre, upper_limit=up, lower_limit=down)
        coverage_count += int(not price_estimated)
        uncertain = price_estimated or mark['estimated']
        estimated_count += int(uncertain)
        rankable = not uncertain or premarket or is_demo
        index = mark['price']
        if not all(map(_valid, (index, price, a.pre_close))):
            continue
        scans = {k: _price_window(_scan(a, price, index, k), rank, ordinal) for k in SPECS}
        ordinary, short = scans['A1+'], scans['S2+']
        severe = [r for r in (short, scans['S3+']) if r]
        prior = [d for d, _ in a.s1_plus_prior]
        s1_progress = _s1_progress(prior, rank, ordinal)
        count, age = s1_progress['s1_count'], s1_progress['s1_day']
        resume = resumed.get(code)
        n = ordinal-rank[resume]+1 if resume else 0
        special = {}
        if ordinary and n:
            special['resumption_10d'] = _multi(ordinary, 'resumption_10d', resume, n)
            severe.append(special['resumption_10d'])
        if ordinary and count >= 2 and age:
            s1 = _multi(ordinary, 'S1+', prior[0], age)
            if count >= 3:
                severe.append(s1)
            else:
                s1.update(rule='A1+', rule_label='两次异动')
            special['s1_multi'] = s1
        if not severe:
            continue
        best = min(severe, key=lambda r: r['theoretical_trigger_price'])
        confirmed = today_notices.get(code)
        if confirmed is None and today_verified:
            confirmed = {}
        forecast, short_forecast = _tomorrow(a, price, index, rank, day, scans, resume, n, confirmed)
        now = best['today_triggered'] or best['limit_up_triggers'] or best['today_space_pct'] <= 5
        soon = forecast['tomorrow_limit_up_triggers'] or forecast['tomorrow_space_pct'] <= 10.5
        if short and (short['deviation_pct'] >= 60 or short['limit_up_triggers'] or short_forecast['tomorrow_limit_up_triggers']):
            special['near_s2'] = short
        negative = [k.replace('+', '-') for k, r in scans.items() if r and r['downward_hit']]
        if 'A1-' in negative and len(a.s1_minus_prior) >= 3:
            negative.append('S1-')
        detail_candidate = short and (short['deviation_pct'] >= 15 or short['today_space_pct'] <= 55)
        if not (now or soon or special or detail_candidate or negative or code in active or
                (ordinary and ordinary['today_triggered']) or (uncertain and short)):
            continue
        detail_risk = best
        if not now and not soon:
            if n or (count == 2 and 's1_multi' in special):
                detail_risk = next(iter(special.values()))
            elif ordinary and (ordinary['today_triggered'] or 'A1-' in negative):
                detail_risk = ordinary
        badge = ('已触发' if now and best['today_triggered'] else f'复牌第{n}日' if n else
                 f'{count}次·第{age}日' if count >= 2 else '监管期' if code in active else
                 '下行异动' if negative else None)
        level = 'today' if now else 'tomorrow' if soon else 'multi' if special else 'watch'
        source = ('盘前估算' if premarket else '昨收估算') if price_estimated else (
            q.get('quote_source') or ('演练' if is_demo else '米筐'))
        projected = count + int('A1+' in (_assumed_hits(a, scans) if confirmed is None else confirmed))
        confirmed_days = sorted(d for d in official_a1.get(code, ()) if d > official_s1_reset.get(code, ''))
        if confirmed and 'A1+' in confirmed:
            confirmed_days.append(day)
        confirmed_progress = _s1_progress(confirmed_days, rank, ordinal)
        base = dict(code=code, std_code=std, bare_code=code[:6], name=a.name or q.get('name') or code[:6], sector=q.get('sector'),
                    price=price, pre_close=a.pre_close, upper_limit=a.upper_limit, lower_limit=a.lower_limit,
                    change_pts=price-a.pre_close, open_price=q.get('open_price'), high=q.get('high'), low=q.get('low'),
                    amount=q.get('amount'), lag_ms=q.get('lag_ms'),
                    current_gain_pct=(price-a.pre_close)/a.pre_close*100,
                    gain_pct=(price-a.pre_close)/a.pre_close*100, end_day=day, tick_time=q.get('tick_time'),
                    estimated=uncertain, stock_estimated=price_estimated, quote_source=source, benchmark_code=benchmark_code,
                    benchmark_estimated=mark['estimated'], benchmark_stale=mark['stale'], downward_rules=negative,
                    **s1_progress, s1_projected_count=projected,
                    s1_confirmed_count=confirmed_progress['s1_count'], s1_confirmed_day=confirmed_progress['s1_day'],
                    s1_days_to_expire=10-age if age else None,
                    days_to_expire=10-age if age else None, is_resumption_10d=bool(n), resumption_day=n or None,
                    resumption_start_day=resume, monitoring=active.get(code), level=level,
                    badge_tone='critical' if now else 'monitor' if code in active else 'amber')
        if a.history_complete:
            streak = 0
            for close, prev in a.price_ratios:
                if close != float(rules.calc_limit_up_price(prev)):
                    break
                streak += 1
            if streak:
                base['yesterday_streak_label'] = f'昨{streak}连板' if streak > 1 else '昨日首板'
            if not price_estimated and price == a.upper_limit:
                base['streak_label'] = f'{streak+1}连板' if streak else '首板'
        if ordinary:
            base.update(today_a1_space_pct=ordinary['today_space_pct'], a1_trigger_price=ordinary['trigger_price'],
                        a1_safe_price=ordinary['safe_price'], a1_triggered=ordinary['today_triggered'])

        def row(r, prediction=forecast):
            days = r['window_days']
            return dict(base | r | prediction, badge=badge or f'第{days}日',
                        window_day_label=f'第{days}日', days_to_roll_off=max(0, r['window_limit']-days),
                        scenarios=list(_scenarios(a, r['rule'])))

        if uncertain and short:
            estimated_watch.append(row(short, short_forecast))
        if not rankable:
            # A valid stock with a missing benchmark can still show its
            # explicitly estimated detail, outside all the ranking counts.
            if not price_estimated:
                by_code[code] = row(detail_risk)
            continue
        by_code[code] = row(detail_risk)
        if now:
            today.append(row(best))
        if soon:
            tomorrow.append(row(best))
        for key, risk in special.items():
            multi[key].append(row(risk, short_forecast if key == 'near_s2' else forecast))
        # Keep the broad detail and public-quote candidate pools independent of the ranking.
        # Remove floating-point noise at the exact 40% boundary.
        if (short and not uncertain and round(short['deviation_pct'], 10) >= 40
                and (price == a.upper_limit or any(
                    close == float(rules.calc_limit_up_price(prev)) for close, prev in a.price_ratios[:4]))):
            hot.append(row(short, short_forecast))
    today.sort(key=lambda r: (not r['today_triggered'], r['today_space_pct'], r['code']))
    tomorrow.sort(key=lambda r: (r['tomorrow_space_pct'], r['code']))
    multi['s1_multi'].sort(key=lambda r: (-r['s1_count'], r['today_a1_space_pct'], r['code']))
    multi['near_s2'].sort(key=lambda r: (-r['deviation_pct'], r['code']))
    hot.sort(key=lambda r: (-r['deviation_pct'], r['code']))
    hot = hot[:40]
    estimated_watch.sort(key=lambda r: (not r['stock_estimated'], -r['deviation_pct'], r['code']))
    estimated_watch = estimated_watch[:80]
    multiple = {r['code'] for group in multi.values() for r in group}
    alerts = multiple | {r['code'] for r in today+tomorrow+hot} | set(active)
    by_code = {c: r for c, r in by_code.items()
               if c in alerts or r['downward_rules'] or r.get('a1_triggered') or
               (r['benchmark_estimated'] and not r['stock_estimated'])}
    summary = dict(today_severe_count=len(today), tomorrow_severe_count=len(tomorrow),
                   multi_anomaly_count=len(multiple), hot_count=len(hot), key_monitoring_count=len(monitoring),
                   recent_severe_count=len(recent),
                   alert_stock_count=sum(not r['estimated'] or premarket or is_demo for r in by_code.values()))
    return dict(schema_version=1, day=day, is_demo=is_demo, updated_at=updated_at, rules_version=rules.RULES_VERSION,
                universe=len(precomputed.stocks), coverage_count=coverage_count, estimated_count=estimated_count,
                estimated_watch=estimated_watch, premarket_estimate=premarket,
                unavailable=unavailable, benchmarks=marks, summary=summary, today_severe=today,
                tomorrow_severe=tomorrow, multi_anomaly=multi, hot_deviations=hot, by_code=by_code,
                recent_severe=recent, key_monitoring=monitoring, watch_codes=sorted(active.keys() | resumed.keys()),
                watch_updated_at=watchlists.get('updated_at'), notice_status=notice_status)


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
            if i >= 6 and remaining == 2:  # One limit-up in the synthetic three-session rally.
                close = float(rules.calc_limit_up_price(last))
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
    # Never turn free public backfill into a new WS subscription.
    candidates = [r['code'] for r in rows if r.get('quote_source') != '公开行情']
    return tuple(dict.fromkeys([*radar.get('watch_codes', ()), *candidates]))[:50]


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
