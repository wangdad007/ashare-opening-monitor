"""2026 Main Board anomaly calculations. Intraday hits are not EOD determinations."""
from bisect import bisect_left
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
import re
from fractions import Fraction
from functools import lru_cache
from time import perf_counter
from typing import NamedTuple, Optional

from .common import DataError, number

RULES_VERSION = '2026-07-06'
BENCHMARK_BY_EXCHANGE = {'SH': '000002.SH', 'SZ': '399107.SZ'}
PRICE_RULES = {'A1+': (3, 20.), 'A1-': (3, -20.), 'S2+': (10, 100.),
               'S2-': (10, -50.), 'S3+': (30, 200.), 'S3-': (30, -70.)}
RULE_SPECS = {k: dict(window=n, threshold=t) for k, (n, t) in PRICE_RULES.items()}
RULE_SPECS.update(A2=dict(window=3, ratio_threshold=30., sum_threshold=20., prior_days=5))
RULE_SPECS.update({k: dict(window=10, count_threshold=4) for k in ('S1+', 'S1-')})
TICK = Decimal('0.01')
EPS = 1e-10
MAINBOARD = re.compile(r'(?:(?:600|601|603|605)\d{3}\.SH|(?:000|001|002|003)\d{3}\.SZ)')
MOCK = re.compile(r'D\d{6}\.MOCK')


@lru_cache(maxsize=8192)
def calc_limit_up_price(pre_close):
    return (Decimal(str(pre_close)) * Decimal('1.10')).quantize(TICK, rounding=ROUND_HALF_UP)


@lru_cache(maxsize=8192)
def calc_limit_down_price(pre_close):
    return (Decimal(str(pre_close)) * Decimal('0.90')).quantize(TICK, rounding=ROUND_HALF_UP)


def highest_safe_price_below(trigger_price):
    return Decimal(str(trigger_price)).quantize(TICK, rounding=ROUND_CEILING) - TICK


def lowest_safe_price_above(trigger_price):
    return Decimal(str(trigger_price)).quantize(TICK, rounding=ROUND_FLOOR) + TICK


def mainboard_exchange(code, demo=False, exchange='SH'):
    if MAINBOARD.fullmatch(code or ''):
        return code[-2:]
    if demo and MOCK.fullmatch(code or '') and exchange in BENCHMARK_BY_EXCHANGE:
        return exchange
    return None


def is_mainboard_10cm_code(code):
    return mainboard_exchange(code) is not None


class CalendarRank(dict):
    def next_trading_day(self, day):
        from bisect import bisect_right
        days = tuple(self)
        i = bisect_right(days, day)
        return days[i] if i < len(days) else None


def build_calendar_rank(trading_dates=None, calendar=None, start_day=None, end_day=None, calendar_file=None):
    """Prefer explicit session dates. Never fill missing weekdays by guessing."""
    if trading_dates is not None:
        days = set(trading_dates)
    elif calendar:
        days = {c['date'] for c in calendar if c.get('is_open')}
        days.update(c['previous'] for c in calendar if c.get('previous'))
    else:
        from .calendar import exchange_calendar
        start, end = map(date.fromisoformat, (start_day, end_day))
        days = set()
        while start <= end:
            day = start.isoformat()
            if exchange_calendar(day, calendar_file)['is_open']:
                days.add(day)
            start += timedelta(days=1)
    return CalendarRank({day: i for i, day in enumerate(sorted(days))})


def check_stock_eligibility(stock, day, rank, demo=False):
    if stock.get('_metadata_future'):
        return '证券元数据在决策时点尚不可得'
    if stock.get('market') != 'MAIN' or not mainboard_exchange(stock.get('code'), demo, stock.get('exchange', 'SH')):
        return '非沪深10cm主板'
    reason = _day_exclusion(stock)
    if reason:
        return reason
    since = stock.get('trading_days_since_listing')
    listing = stock.get('listing_date') or stock.get('first_verified_history_date')
    if since is None and listing and day in rank:
        days = tuple(rank)
        since = rank[day] - bisect_left(days, listing) + 1 if listing >= days[0] else rank[day] + 2
    if (number(since) and since <= 5) or stock.get('no_limit'):
        return '新股上市前5个交易日无涨跌幅限制' if number(since) and 1 <= since <= 5 else '无涨跌幅限制或尚未上市'
    quote = stock.get('quote') or stock
    pre, up, down = quote.get('pre_close'), quote.get('upper_limit'), quote.get('lower_limit')
    if number(pre) and pre > 0:
        if ((number(up) and abs(up - float(calc_limit_up_price(pre))) > .005) or
                (number(down) and abs(down - float(calc_limit_down_price(pre))) > .005)):
            return '非10%涨跌幅限制'
    return None


def _day_exclusion(row):
    name = row.get('name') or ''
    if row.get('st') or name and 'ST' in name.upper():
        return 'ST/*ST'
    if row.get('s_share') or name and re.match(r'S(?![A-Z])', name.upper()):
        return 'S股特殊涨跌幅限制'
    if (row.get('suspended') or row.get('delisted') or row.get('special_rules') or
            row.get('relisting_first_day') or row.get('delisting_first_day') or '退' in name):
        return '停牌、退市或特殊交易规则'
    return None


@dataclass
class AnomalyState:
    code: str
    ord_reset_day: str = ''
    sev_reset_day: str = ''
    s1_reset_day: str = ''
    a1_plus_days: list[tuple[str, str]] = field(default_factory=list)
    a1_minus_days: list[tuple[str, str]] = field(default_factory=list)
    s3_reset_day: str = ''


def apply_daily_resets(state: AnomalyState, day: str, next_trade_day: str, triggered_rules_with_starts):
    """Apply all same-day events together. S1 clears both queues after today's A1."""
    rules = dict(triggered_rules_with_starts)
    for rule, queue in (('A1+', state.a1_plus_days), ('A1-', state.a1_minus_days)):
        if rule in rules and day >= state.s1_reset_day and not any(d == day for d, _ in queue):
            queue.append((day, rules[rule] or day))
    if rules.keys() & {'A1+', 'A1-', 'A2', 'A3'}:
        state.ord_reset_day = max(state.ord_reset_day, next_trade_day)
    if rules.keys() & {'S1+', 'S1-'} and day >= state.s1_reset_day:
        state.s1_reset_day = next_trade_day
        state.a1_plus_days.clear()
        state.a1_minus_days.clear()
    if rules.keys() & {'S2+', 'S2-', 'S3+', 'S3-', 'S4'}:
        state.sev_reset_day = max(state.sev_reset_day, next_trade_day)
    # 600664: a subsequent S3 interval crosses a prior S2. On the other
    # hand, cases with intervening S1 (603137/603221/600825) do not carry
    # the earlier returns into another S3. Keep the 30-day floor separate.
    if rules.keys() & {'S1+', 'S1-', 'S3+', 'S3-', 'S4'}:
        state.s3_reset_day = max(state.s3_reset_day, next_trade_day)
    return state


class Window(NamedTuple):
    start_day: str
    f_hist: float
    i_prev: float
    valid_days_in_window: int


class TurnoverWindow(NamedTuple):
    start_day: str
    length: int
    hist_turnover_sum: float
    prior_5d_avg_turnover: float


@dataclass
class StockAnchor:
    code: str
    benchmark_code: str
    pre_close: float
    upper_limit: float
    lower_limit: float
    free_float_shares: Optional[float]
    a1_anchors: tuple[Window, ...]
    s2_anchors: tuple[Window, ...]
    s3_anchors: tuple[Window, ...]
    a2_candidates: tuple[TurnoverWindow, ...]
    s1_plus_prior: tuple[tuple[str, str], ...]
    s1_minus_prior: tuple[tuple[str, str], ...]
    name: str = ''
    history_complete: bool = True
    price_ratios: tuple[tuple[float, float], ...] = ()


@dataclass
class PrecomputedMarket:
    day: str
    stocks: dict[str, StockAnchor]
    index_pre_closes: dict[str, float]
    exclusions: dict[str, str] = field(default_factory=dict)


@dataclass
class _History:
    days: list[str]
    ranks: list[int]
    factors: list[float]
    index_pres: list[float]
    index_closes: list[float]
    turnover: list[Optional[float]]
    unknown: list[int]
    price_ratios: list[tuple[float, float]]


def _positive(x):
    return number(x) and x > 0


def _turnover(row, shares=None):
    if shares is None:
        shares = row.get('free_float_shares')
    volume = row.get('volume')
    if _positive(shares) and number(volume) and volume >= 0:
        return 100 * volume / shares
    # Contract: turnover_pct is computed on unrestricted circulating A shares.
    value = row.get('turnover_pct')
    return value if number(value) and value >= 0 else None


def _index_references(rows):
    return {r['date']: (r['pre_close'],r['close']) for r in rows
            if _positive(r.get('pre_close')) and _positive(r.get('close'))}


def _history(stock, index_daily, day, rank):
    history = _History([], [], [], [], [], [], [], [])
    sessions = tuple(rank)
    listing = stock.get('listing_date') or stock.get('first_verified_history_date')
    first = (bisect_left(sessions, listing) + 5) if listing and listing >= sessions[0] else 0
    # Missing or unverifiable data are not the same as a confirmed suspension.
    # Remember gaps to prevent a statutory window from crossing them silently.
    seen = set()
    expected = first
    for row in sorted(stock.get('daily', ()), key=lambda r: r['date']):
        d = row['date']
        if d >= day:
            break
        if d in seen:
            raise DataError('重复历史日线：' + stock['code'])
        seen.add(d)
        ordinal = rank.get(d, -1)
        if ordinal < first:
            continue
        if ordinal > expected:
            history.unknown.extend(range(expected, ordinal))
        expected = ordinal + 1
        if row.get('no_limit') or _day_exclusion(row):
            continue
        close, pre = row.get('close'), row.get('pre_close')
        if not (_positive(close) and _positive(pre)):
            history.unknown.append(ordinal)
            continue
        if (row.get('upper_limit') is not None or row.get('lower_limit') is not None) and check_stock_eligibility(
                dict(row, code=stock['code'], market='MAIN', exchange=stock.get('exchange', 'SH')), d, rank, True):
            continue
        idx = index_daily.get(d)
        if idx is None:
            raise DataError('缺少有效法定基准历史：%s %s' % (stock['code'], d))
        history.days.append(d)
        history.ranks.append(ordinal)
        history.factors.append(close / pre)
        history.price_ratios.append((close, pre))
        history.index_pres.append(idx[0])
        history.index_closes.append(idx[1])
        history.turnover.append(_turnover(row))
    if expected < rank[day]:
        history.unknown.extend(range(expected, rank[day]))
    return history


def _last_unknown(history, ordinal):
    i = bisect_left(history.unknown, ordinal)
    return history.unknown[i-1] if i else -1


def _price_window_fits(ordinal, start, valid_days, width):
    """Both the market calendar span and the number of eligible bars are inclusive."""
    return 1 <= valid_days <= width and 0 <= ordinal - start < width


def _price_floors(state):
    return (('A1', state.ord_reset_day), ('S2', state.sev_reset_day), ('S3', state.s3_reset_day))


def _roll_price_anchors(a, price, index, rank, day, next_day, hits):
    state = AnomalyState(a.code, a1_plus_days=list(a.s1_plus_prior), a1_minus_days=list(a.s1_minus_prior))
    # Only the presence of a new floor matters here. Never publish a made-up session.
    apply_daily_resets(state, day, next_day or 'pending', hits)
    rolled = {}
    for group, floor in _price_floors(state):
        attr = group.lower() + '_anchors'
        width = PRICE_RULES[group + '+'][0]
        rolled[attr] = (Window(next_day, 1., index, 1),) + tuple(
            Window(w.start_day, w.f_hist*(price/a.pre_close), w.i_prev, w.valid_days_in_window+1)
            for w in getattr(a, attr) if not floor and _price_window_fits(
                rank[day]+1, rank[w.start_day], w.valid_days_in_window+1, width))
    rolled_anchor = replace(a, **rolled, pre_close=price, upper_limit=float(calc_limit_up_price(price)),
                            lower_limit=float(calc_limit_down_price(price)),
                            price_ratios=((price, a.pre_close),)+a.price_ratios)
    return rolled_anchor, state


def _windows(history, i, day, ordinal, index_pre, floor, width):
    if day < floor:
        return ()
    result = [Window(day, 1., index_pre, 1)]
    product = 1.
    missing = _last_unknown(history, ordinal)
    for j in range(i - 1, max(-1, i - width), -1):
        d = history.days[j]
        if d < floor or history.ranks[j] <= missing or not _price_window_fits(
                ordinal, history.ranks[j], i - j + 1, width):
            break
        product *= history.factors[j]
        result.append(Window(d, product, history.index_pres[j], i - j + 1))
    return tuple(result)


def _turnover_windows(history, i, day, ordinal, floor):
    missing = _last_unknown(history, ordinal)
    length = 3
    j = i - length + 1
    if j < 5 or ordinal - history.ranks[j] >= length:
        return ()
    start = history.days[j]
    if start < floor or history.ranks[j-5] <= missing:
        return ()
    prior = history.turnover[j-5:j]
    current = history.turnover[j:i]
    if None not in prior and None not in current and sum(prior) > 0:
        return (TurnoverWindow(start, length, sum(current), sum(prior) / 5),)
    return ()


def _a2(candidates, today):
    if today is not None:
        for w in candidates:
            total = w.hist_turnover_sum + today
            ratio = total / (w.length * w.prior_5d_avg_turnover)
            if total + EPS >= 20 and ratio + EPS >= 30:
                return w, total, ratio
    return None


def _s1_prior(queue, day, rank, floor):
    return tuple(sorted((d, s) for d, s in queue if floor <= d < day and d in rank and rank[day] - rank[d] < 10))


def _price_cutoff(threshold):
    # Exchange notices at 19.998459% and 99.999882% reach 20% and 100%.
    # Half-up at two decimal places is equivalent to these signed raw cutoffs.
    return threshold - (.005 if threshold > 0 else -.005)


def _replay_price_hit(history, i, w, deviation, threshold):
    cutoff = _price_cutoff(threshold)
    if abs(deviation - cutoff) < EPS:
        stock = Fraction(1)
        for close, pre in history.price_ratios[i+1-w.valid_days_in_window:i+1]:
            stock *= Fraction(str(close)) / Fraction(str(pre))
        deviation = (stock - Fraction(str(history.index_closes[i])) / Fraction(str(w.i_prev))) * 100
        cutoff = Fraction(str(cutoff))
    return deviation >= cutoff if threshold > 0 else deviation <= cutoff


def replay_stock_state(stock, day, rank, index_daily, official_notices=(), *, history=None, verified_days=()):
    """Warm up from local eligible bars; verified notices replace that day's estimates."""
    state = AnomalyState(stock['code'])
    if history is None:
        rows = (dict(r, date=d) for d,r in index_daily.items()) if isinstance(index_daily,dict) else index_daily
        history = _history(stock, _index_references(rows), day, rank)
    official = {}
    for notice in official_notices:
        row = notice if isinstance(notice, dict) else vars(notice)
        if row['code'] == state.code and row['day'] < day:
            official.setdefault(row['day'], {})[row['rule']] = row.get('start')
    sessions = tuple(rank)
    loc = {d: i for i, d in enumerate(history.days)}
    for d in sorted(loc.keys() | official.keys()):
        if d not in rank:
            continue
        rules = official.get(d, {} if d in verified_days else None)
        if rules is None:
            i, r = loc[d], rank[d]
            rules = {}
            for group, floor in _price_floors(state):
                width = PRICE_RULES[group + '+'][0]
                for w in _windows(history, i, d, r, history.index_pres[i], floor, width):
                    deviation = (history.factors[i] * w.f_hist - history.index_closes[i] / w.i_prev) * 100
                    for rule, (_, threshold) in PRICE_RULES.items():
                        if rule.startswith(group) and _replay_price_hit(history, i, w, deviation, threshold):
                            rules.setdefault(rule, w.start_day)
            turn = _a2(_turnover_windows(history, i, d, rank[d], state.ord_reset_day), history.turnover[i])
            if turn:
                rules['A2'] = turn[0].start_day
            for side, q in (('+', state.a1_plus_days), ('-', state.a1_minus_days)):
                prior = _s1_prior(q, d, rank, state.s1_reset_day)
                if 'A1' + side in rules and len(prior) >= 3:
                    rules['S1' + side] = prior[-3][1]
        if rules and rank[d] + 1 < len(sessions):
            apply_daily_resets(state, d, sessions[rank[d] + 1], rules)
    return state


def precompute_market_anchors(snapshot, day=None, *, states=None, official_notices=(), verified_days=()):
    day = day or snapshot.get('day') or snapshot['asof'][:10]
    rank = build_calendar_rank(snapshot.get('trading_dates'), snapshot.get('calendar'))
    if day not in rank:
        raise DataError('交易日历缺少计算日期：' + day)
    index_pres, index_history = {}, {}
    notices_by_code = {}
    for r in official_notices:
        code = r.get('code') if isinstance(r,dict) else r.code
        notices_by_code.setdefault(code, []).append(r)
    verified_days = frozenset(verified_days)
    for code in BENCHMARK_BY_EXCHANGE.values():
        q = snapshot.get('indexes', {}).get(code, {})
        if not _positive(q.get('pre_close')):
            raise DataError('缺少法定基准指数参考前收：' + code)
        index_pres[code] = q['pre_close']
        history = q.get('daily', snapshot.get('index_daily', {}).get(code, []))
        index_history[code] = _index_references(row for row in history if row['date'] < day)
    result = PrecomputedMarket(day, {}, index_pres)
    states = states or {}
    for stock in snapshot.get('stocks', ()):
        code = stock['code']
        reason = check_stock_eligibility(stock, day, rank, snapshot.get('mode') == 'demo')
        if reason:
            result.exclusions[code] = reason
            continue
        quote = stock.get('quote') or stock
        pre = quote.get('pre_close')
        if not _positive(pre):
            result.exclusions[code] = '缺少参考前收盘价'
            continue
        benchmark = BENCHMARK_BY_EXCHANGE[mainboard_exchange(code, snapshot.get('mode') == 'demo', stock.get('exchange', 'SH'))]
        idx = index_history[benchmark]
        history = _history(stock, idx, day, rank)
        state = stock.get('anomaly_state', states.get(code))
        if state is None:
            state = replay_stock_state(stock, day, rank, idx, notices_by_code.get(code, ()), history=history, verified_days=verified_days)
        elif isinstance(state, dict):
            # Old persisted states combined S2/S3. Keep their conservative floor
            # until official notices can be resynced and the state rebuilt.
            state = AnomalyState(**{'code': code, 's3_reset_day': state.get('sev_reset_day', ''), **state})
        i, r = len(history.days), rank[day]
        ip = index_pres[benchmark]
        ordinary = _windows(history, i, day, r, ip, state.ord_reset_day, PRICE_RULES['A1+'][0])
        long = _windows(history, i, day, r, ip, state.s3_reset_day, PRICE_RULES['S3+'][0])
        short = _windows(history, i, day, r, ip, state.sev_reset_day, PRICE_RULES['S2+'][0])
        up = quote.get('upper_limit') or float(calc_limit_up_price(pre))
        down = quote.get('lower_limit') or float(calc_limit_down_price(pre))
        result.stocks[code] = StockAnchor(code, benchmark, pre, up, down,
            stock.get('free_float_shares') or quote.get('free_float_shares'), ordinary, short, long,
            _turnover_windows(history, i, day, r, state.ord_reset_day),
            _s1_prior(state.a1_plus_days, day, rank, state.s1_reset_day),
            _s1_prior(state.a1_minus_days, day, rank, state.s1_reset_day), stock.get('name', ''),
            not history.unknown or r - history.unknown[-1] >= 30, tuple(reversed(history.price_ratios[-29:])))
    return result


def _scan(windows, factor, index, up, down, a, price):
    """One traversal: tightest reverse bound and shortest qualifying window per side."""
    high, low = float('inf'), -float('inf')
    hit_high = hit_low = bound_high = bound_low = None
    upper, lower = _price_cutoff(up), _price_cutoff(down)
    for w in windows:
        f, benchmark = w.f_hist, index / w.i_prev
        p, n = (benchmark + upper / 100) / f, (benchmark + lower / 100) / f
        if p < high:
            high, bound_high = p, w
        if n > low:
            low, bound_low = n, w
        if hit_high is None and factor >= p - EPS:
            if factor > p + EPS or Fraction(str(price)) >= _exact_boundary(a, w, index, upper):
                hit_high = w
        if hit_low is None and factor <= n + EPS:
            if factor < n - EPS or Fraction(str(price)) <= _exact_boundary(a, w, index, lower):
                hit_low = w
    return (high, bound_high, hit_high), (low, bound_low, hit_low)


def _scenario_bound(windows, index, threshold):
    vals = (((index / w.i_prev + _price_cutoff(threshold) / 100) / w.f_hist, w) for w in windows)
    return (min if threshold > 0 else max)(vals, key=lambda pair: pair[0])


def _exact_boundary(anchor, window, index, threshold, scenario=None):
    fraction = lambda v: Fraction(str(v))
    mark = fraction(index) if scenario is None else fraction(index) * (1 + fraction(scenario) / 100)
    exact = fraction(anchor.pre_close) * (mark / fraction(window.i_prev) + fraction(threshold) / 100)
    for close, prev in anchor.price_ratios[:window.valid_days_in_window-1]:
        exact *= fraction(prev) / fraction(close)
    return exact


def _reverse_fields(bound, anchor, window, index, threshold, scenario=None):
    p = bound * anchor.pre_close
    cents = p * 100
    positive = threshold > 0
    if abs(cents - round(cents)) < 1e-7:
        # A floating result arbitrarily close to a cent must not move the safe
        # tick by one cent. Use rational arithmetic for these rare ties only.
        exact = _exact_boundary(anchor, window, index, _price_cutoff(threshold), scenario)
        n, d = (exact * 100).as_integer_ratio()
        safe_ticks = -(-n // d) - 1 if positive else n // d + 1
        return float(exact), safe_ticks / 100
    safe = highest_safe_price_below(p) if positive else lowest_safe_price_above(p)
    return p, float(safe)


def _first_trigger_tick(safe, cutoff):
    """First tradable tick beyond the safe price, on either side."""
    return float(Decimal(str(safe)) + (TICK if cutoff > 0 else -TICK))


def _price_alert(rule, scan, a, price, index, windows, threshold, scenarios, warning_pct, push, day, prior=()):
    boundary, binding, hit = scan
    if binding is None:
        return None
    positive = threshold > 0
    raw = boundary * a.pre_close
    distance = (raw / price - 1) * 100
    up = positive and a.upper_limit + EPS >= raw
    down = not positive and a.lower_limit - EPS <= raw
    near = abs(distance) <= warning_pct
    if hit is None and not (push and (up or down or near)):
        return None
    w = hit or binding
    deviation = (w.f_hist * price / a.pre_close - index / w.i_prev) * 100
    theoretical, safe = _reverse_fields(boundary, a, binding, index, threshold)
    trigger = _first_trigger_tick(safe, threshold)
    up = positive and a.upper_limit > safe
    down = not positive and a.lower_limit < safe
    if hit is None and not (up or down or near):
        return None
    sensitivities = []
    for s in scenarios:
        mark = windows[0].i_prev * (1 + s / 100)
        bound, w_scenario = _scenario_bound(windows, mark, threshold)
        target, suppress = _reverse_fields(bound, a, w_scenario, windows[0].i_prev, threshold, s)
        sensitivities.append(dict(index_change_pct=s, theoretical_trigger_price=target,
                                  trigger_price=_first_trigger_tick(suppress, threshold), safe_price=suppress,
                                  limit_up_triggers=positive and a.upper_limit > suppress,
                                  limit_down_triggers=not positive and a.lower_limit < suppress))
    return dict(rule=rule, triggered=hit is not None, alert_status=('已触发' if hit else
        '涨停将触发' if up else '跌停将触发' if down else '盘中临近预警'),
        start=(prior[-3][1] if prior else w.start_day), end=day, binding_start=binding.start_day,
        window_length=w.valid_days_in_window, deviation_pct=deviation, threshold=threshold,
        near_boundary=abs(abs(deviation) - abs(threshold)) <= .005 + EPS,
        benchmark_window_pct=(index / w.i_prev - 1) * 100,
        theoretical_trigger_price=theoretical, trigger_price=trigger, safe_price=safe,
        trigger_gain_pct=(trigger/a.pre_close-1)*100, today_space_pct=(trigger-price)/a.pre_close*100,
        max_safe_gain_pct=(safe / a.pre_close - 1) * 100,
        distance_to_trigger_pct=(trigger/price-1)*100, limit_up_triggers=up, limit_down_triggers=down, scenarios=sensitivities,
        **(dict(s1_count=len(prior) + bool(hit), count_threshold=4, a1_start=w.start_day, a1_days=[d for d, _ in prior] + ([day] if hit else [])) if prior else {}))


def evaluate_intraday_batch(precomputed, quotes, indexes, config=None):
    started = perf_counter()
    cfg = config or {}
    scenarios = cfg.get('index_scenarios', [-1., 0., 1.])
    warning = cfg.get('near_trigger_price_pct', 2.)
    push = cfg.get('push_near_trigger', True)
    index_values = {}
    for code in BENCHMARK_BY_EXCHANGE.values():
        quote = indexes.get(code, {})
        index = quote.get('price', quote.get('close'))
        if not _positive(index):
            raise DataError('缺少有效法定基准指数：' + code)
        index_values[code] = index
    severe, ordinary = [], []
    for code, a in precomputed.stocks.items():
        q = quotes.get(code)
        if not q:
            continue
        price = q.get('price')
        if not _positive(price):
            continue
        index, factor = index_values[a.benchmark_code], price / a.pre_close
        a1 = _scan(a.a1_anchors, factor, index, 20., -20., a, price)
        s2 = _scan(a.s2_anchors, factor, index, 100., -50., a, price)
        s3 = _scan(a.s3_anchors, factor, index, 200., -70., a, price)
        ord_events, sev_events = [], []
        for i, sign, prior in ((0, '+', a.s1_plus_prior), (1, '-', a.s1_minus_prior)):
            for family, scan, windows, threshold, events in (
                ('A1', a1[i], a.a1_anchors, (20., -20.)[i], ord_events),
                ('S1', a1[i], a.a1_anchors, (20., -20.)[i], sev_events),
                ('S2', s2[i], a.s2_anchors, (100., -50.)[i], sev_events),
                ('S3', s3[i], a.s3_anchors, (200., -70.)[i], sev_events),
            ):
                if family == 'S1' and len(prior) < 3:
                    continue
                event = _price_alert(family + sign, scan, a, price, index, windows, threshold,
                                     scenarios, warning, push, precomputed.day, prior if family == 'S1' else ())
                if event:
                    events.append(event)
        today_turnover = _turnover(q, a.free_float_shares)
        turnover = _a2(a.a2_candidates, today_turnover)
        if turnover:
            w, total, ratio = turnover
            ord_events.append(dict(rule='A2', triggered=True, alert_status='已触发', start=w.start_day,
                                   end=precomputed.day, window_length=w.length, turnover_sum_pct=total,
                                   turnover_ratio=ratio, today_turnover_pct=today_turnover, trigger_price=None, safe_price=None))
        if not (ord_events or sev_events):
            continue
        common = dict(code=code, name=a.name, market='MAIN', price=price, pre_close=a.pre_close,
                      upper_limit=a.upper_limit, lower_limit=a.lower_limit, benchmark_code=a.benchmark_code,
                      benchmark_change_pct=(index / precomputed.index_pre_closes[a.benchmark_code] - 1) * 100,
                      turnover_pct=today_turnover,
                      s1_progress={side: len(prior) + int(scan[2] is not None) for side, prior, scan in
                                   (('+', a.s1_plus_prior, a1[0]), ('-', a.s1_minus_prior, a1[1]))})
        for events, other, target, cross in ((sev_events, ord_events, severe, 'B'), (ord_events, sev_events, ordinary, 'A')):
            if events:
                events.sort(key=lambda e: (not e['triggered'], abs(e.get('distance_to_trigger_pct', 0))))
                main = events[0]
                binding_prices = {}
                for sign, key, choose in (('+','upper',min),('-', 'lower',max)):
                    directed = [e for e in events if e['rule'].endswith(sign)]
                    if directed:
                        bound = choose(directed, key=lambda e: e['trigger_price'])
                        binding_prices[key] = {k:bound[k] for k in ('rule','trigger_price','safe_price','distance_to_trigger_pct')}
                target.append(dict(common, **main, events=events, primary_rule=main['rule'], rules=[e['rule'] for e in events],
                                   binding_prices=binding_prices, cross_reference=cross if other else None))
    return dict(severe_alerts=severe, ordinary_alerts=ordinary, compute_ms=(perf_counter() - started) * 1000)


def build_premarket_brief(precomputed, scenarios=(-1., 0., 1.)):
    quotes = {c: {'price': a.pre_close} for c, a in precomputed.stocks.items()}
    by_code = {'A': {}, 'B': {}}
    for s in scenarios:
        indexes = {c: {'price': p * (1 + s / 100)} for c, p in precomputed.index_pre_closes.items()}
        result = evaluate_intraday_batch(precomputed, quotes, indexes, {'index_scenarios': scenarios, 'near_trigger_price_pct': 0})
        for group, key in (('A', 'severe_alerts'), ('B', 'ordinary_alerts')):
            for row in result[key]:
                for event in row['events']:
                    if event.get('limit_up_triggers') or event.get('limit_down_triggers'):
                        by_code[group][row['code'], event['rule']] = dict(code=row['code'], name=row['name'],
                            benchmark_code=row['benchmark_code'], rule=event['rule'], s1_progress={
                                '+': len(precomputed.stocks[row['code']].s1_plus_prior),
                                '-': len(precomputed.stocks[row['code']].s1_minus_prior)}, scenarios=event['scenarios'])
    return dict(day=precomputed.day, rules_version=RULES_VERSION, universe=len(quotes),
                engines={g: list(rows.values()) for g, rows in by_code.items()})
