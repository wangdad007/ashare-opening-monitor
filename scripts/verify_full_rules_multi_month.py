#!/usr/bin/env python3
"""2026 沪深主板收盘异动对账。

运行：.venv/bin/python -IB scripts/verify_full_rules_multi_month.py --with-a2
需要 h5py / numpy；在线接续及股本需要项目环境的 rqdatac 授权。
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from dataclasses import asdict, replace
from datetime import date, timedelta
from hashlib import sha256
import json
from fractions import Fraction
from pathlib import Path
import sys
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
# Explicitly allow this checkout's code under Python -I, not modules in the bundle/cache.
sys.path[:0] = [str(ROOT), str(ROOT / 'scripts')]

import numpy as np
import verify_exchange_anomaly_formula as octv
from ashare_monitor import anomaly as core
from ashare_monitor.common import write_json
from ashare_monitor.providers.public_sources import exchange_calendar
from full_rules_market_data import BEGIN, BUNDLE_END, INDEX, dayint, is_main, load_inputs, standard

EFFECTIVE, LAST = 20260706, 20261210
OLD = octv.CACHE
PARSERS = dict(sse=lambda d, v: octv.parse_sse(d, v)[0],
               szse=lambda d, v: octv.parse_szse(d, v)[0], **{'sse-severe': octv.parse_sse_severe})
SOURCE_ERRORS = (OSError, AssertionError, KeyError, AttributeError, ValueError, TypeError)
RULES = ('A1+', 'A1-', 'A2', 'S1+', 'S1-', 'S2+', 'S2-', 'S3+', 'S3-')


def sessions(end):
    days = [int(d) for d in np.load(octv.BUNDLE / 'trading_dates.npy', allow_pickle=False)
            if BEGIN <= d <= min(BUNDLE_END, end)]
    day = date.fromisoformat(octv.iso(BUNDLE_END)) + timedelta(days=1)
    stop = date.fromisoformat(octv.iso(end))
    while day <= stop:
        if exchange_calendar(day.isoformat())['is_open']:
            days.append(dayint(day))
        day += timedelta(days=1)
    return days


def source_urls(day):
    return {
        'sse': (octv.SSE_DOC.format(octv.iso(day)), 'json', 'https://www.sse.com.cn/'),
        'szse': (octv.SZSE_DOC.format(str(day)[2:]), 'txt', 'https://www.szse.cn/'),
        'sse-severe': (octv.SSE_SEV + '?' + urlencode({'tradeDate': day, 'token': 'QUERY', 'flag': ''}),
                       'json', octv.SSE_PAGE),
    }


def parse_source(kind, day, raw):
    validated = octv.validate_source(kind, day, raw)
    if kind == 'sse-severe':
        obj = json.loads(raw)
        page = obj['pageHelp']
        # This public endpoint reports total=0 even with rows when unpaginated.
        unpaged = (str(obj.get('isPagination')).lower() == 'false' and not page.get('pageCount')
                   and str(obj.get('tradeDate')) == str(day) and obj.get('flag') == '')
        if not unpaged and int(page.get('total', -1)) != len(validated):
            raise ValueError('沪严页缺少未分页标记或总数与返回条数不符')
    if day < EFFECTIVE and kind == 'sse':
        validated = [line.replace('非ST、*ST和S证券连续三个交易日', '非S证券连续三个交易日') for line in validated]
    if day < EFFECTIVE and kind == 'szse':
        validated = validated.replace('累计达到12%的ST证券、*ST证券和未完成股改证券：', '累计达到12%的证券：')
    notices = PARSERS[kind](day, validated)
    if day < EFFECTIVE and kind == 'sse':
        notices = [replace(n, excerpt=n.excerpt.replace('非S证券连续三个交易日', '非ST、*ST和S证券连续三个交易日')) for n in notices]
    if len({n.key() for n in notices}) != len(notices):
        raise ValueError('同日同股同规则公告重复')
    if any(n.end not in (day, None) or (n.start and n.end and n.start > n.end) for n in notices):
        raise ValueError('公告考察区间与公告日不一致')
    return notices


def fetch_sources(days, cache, offline):
    manifest, official, available = [], [], set()
    previous = {}
    for directory in (OLD, cache):
        p = directory / 'manifest.json'
        if p.is_file():
            previous[directory] = {Path(r['path']).name: r.get('sha256') for r in json.loads(p.read_bytes())}
    last, cooldown = 0., {}
    for day in days:
        for kind, (url, ext, referer) in source_urls(day).items():
            path = cache / f'{kind}-{day}.{ext}'
            record = dict(day=day, kind=kind, url=url, path=f'cache/{path.name}', ok=False)
            errors = []
            candidates = [p for p in (path, OLD / path.name) if p.is_file()]
            if not offline:
                candidates += [None, None]
            for candidate in candidates:
                try:
                    if candidate is None:
                        time.sleep(max(0., .7 + last - time.monotonic()))
                        if time.monotonic() < cooldown.get(kind, 0):
                            raise ValueError('限流冷却中，暂缓重试')
                        last = time.monotonic()
                        with urlopen(Request(url, headers={'User-Agent': octv.UA, 'Referer': referer}), timeout=15) as res:
                            raw = res.read(8_000_001)
                            if res.status != 200 or len(raw) > 8_000_000:
                                raise ValueError('响应 HTTP 状态或长度异常')
                    else:
                        raw = candidate.read_bytes()
                    digest = sha256(raw).hexdigest()
                    expected = previous.get(candidate.parent, {}).get(candidate.name) if candidate else None
                    if expected and expected != digest:
                        raise ValueError('缓存 SHA-256 与既有清单不一致')
                    rows = parse_source(kind, day, raw)
                    if candidate != path:
                        path.write_bytes(raw)
                    record.update(ok=True, sha256=digest, bytes=len(raw), parsed=len(rows),
                                  origin='october' if digest == previous.get(OLD, {}).get(path.name) else
                                  'network' if candidate is None else 'cache')
                    official.extend(rows)
                    available.add((day, kind))
                    break
                except SOURCE_ERRORS as e:
                    errors.append(f'{"network" if candidate is None else candidate.name}: {type(e).__name__}: {str(e)[:240]}')
                    if isinstance(e, HTTPError) and e.code in (403, 429):
                        cooldown[kind] = time.monotonic() + 60
            if not record['ok'] and path.is_file():
                raw = path.read_bytes()
                record.update(bytes=len(raw), sha256=sha256(raw).hexdigest())
            if errors or not record['ok']:
                record['errors'] = errors or ['缓存缺失']
            manifest.append(record)
        print(f'公告 {day}: {sum((day, k) in available for k in PARSERS)}/3', flush=True)
    write_json(cache / 'manifest.json', manifest)
    return official, available, manifest


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--start', type=int, default=EFFECTIVE)
    cli.add_argument('--end', type=int, default=LAST)
    cli.add_argument('--with-a2', action='store_true')
    cli.add_argument('--offline', action='store_true', help='仅使用本地行情和公告缓存，不连接服务商或交易所')
    cli.add_argument('--fetch-only', action='store_true', help='只抓取和校验评估交易日的官方原文')
    cli.add_argument('--out-dir', type=Path, default=ROOT / 'reports/formula-verification-full')
    args = cli.parse_args()
    try:
        for value in (args.start, args.end):
            date.fromisoformat(octv.iso(value))
    except ValueError:
        cli.error('日期须为 YYYYMMDD')
    if not EFFECTIVE <= args.start <= args.end <= LAST:
        cli.error('日期须在 20260706 至 20261210 之间，且 start <= end')
    out = args.out_dir.resolve()
    if out.is_relative_to(octv.OUT.resolve()) or (out / 'cache').resolve().is_relative_to(octv.OUT.resolve()):
        cli.error('不能写入原 10 月报告目录')
    cache = out / 'cache'
    cache.mkdir(parents=True, exist_ok=True)
    days = sessions(args.end)
    requested = [d for d in days if d >= args.start]
    # Bring the pre-rule state forward from real disclosures, not new-rule predictions.
    official, available, manifest = fetch_sources(requested if args.fetch_only else days, cache, args.offline)
    if args.fetch_only:
        return int(any(not r['ok'] for r in manifest))
    result = reconcile(days, requested, official, available, manifest, args, cache)
    write_json(out / 'reconciliation_result.json', result)
    (out / 'verification_report.md').write_text(render_report(result), encoding='utf-8')
    return int(not result['complete'])


UNKNOWN = {'missing_bar', 'missing_bar_or_flags', 'bad_price', 'missing_index'}
FAMILY = {r: r[:2] for r in RULES}
WIDTH = {r: n for r, (n, _) in core.PRICE_RULES.items()} | {'S1+': 10, 'S1-': 10, 'A2': 3}


def source_for(exchange, rule):
    return 'szse' if exchange == 'XSHE' else 'sse-severe' if rule.startswith('S') else 'sse'


def prepare_history(history, index, rank):
    h = core._History([], [], [], [], [], [], [], [])
    for d, row in history.items():
        status = row['status']
        if status == 'eligible' and d not in index:
            row['status'] = status = 'missing_index'
        if status in UNKNOWN:
            h.unknown.append(rank[d])
        if status == 'eligible':
            close, pre = row['close'], row['prev_close']
            h.days.append(d)
            h.ranks.append(rank[d])
            h.factors.append(close / pre)
            h.price_ratios.append((close, pre))
            h.index_closes.append(index[d][0])
            h.index_pres.append(index[d][1])
            h.turnover.append(row['turnover'])
    return h


def initial_state(code):
    # Date ordinals are integers throughout this runner; the engine's reset
    # functions need only comparable dates, and use the same three floors.
    return core.AnomalyState(code, 0, 0, 0, s3_reset_day=0)


def build_candidates(h, i, d, rank, with_a2):
    ordinal = rank[d]
    windows = core._windows(h, i, d, ordinal, h.index_pres[i], 0, 30)
    vals = [(w, (w.f_hist * h.factors[i] - h.index_closes[i] / w.i_prev) * 100) for w in windows]
    turn = core._turnover_windows(h, i, d, ordinal, 0) if with_a2 else ()
    return vals, turn


def outcomes(h, i, day, rank, state, candidates, rounded=False, audit=False):
    vals, turn = candidates
    found, close_calls, trace = {}, [], {}
    for rule, (width, threshold) in core.PRICE_RULES.items():
        floor = {'A1': state.ord_reset_day, 'S2': state.sev_reset_day, 'S3': state.s3_reset_day}[FAMILY[rule]]
        rows = []
        for w, pct in vals:
            if rank[day] - rank[w.start_day] >= width or w.start_day < floor:
                break
            margin = (pct - threshold) * (1 if threshold > 0 else -1)
            # Exactly match production _scan at a numerically ambiguous tick.
            hit = margin >= 0
            if abs(margin) < 1e-7:
                ratio = Fraction(1)
                for close, pre in h.price_ratios[i+1-w.valid_days_in_window:i+1]:
                    ratio *= Fraction(str(close)) / Fraction(str(pre))
                actual = (ratio - Fraction(str(h.index_closes[i])) / Fraction(str(w.i_prev))) * 100
                hit = actual >= threshold if threshold > 0 else actual <= threshold
            if abs(margin) <= .0200000001:
                display = octv.rounded2(pct)
                display_hit = core._replay_price_hit(h, i, w, pct, threshold)
                close_calls.append(dict(rule=rule, start=w.start_day, value=pct, threshold=threshold,
                                        published_precision=display, raw_hit=hit, rounded_hit=display_hit))
                if rounded:
                    hit = display_hit
            if hit or audit:
                row = dict(start=w.start_day, pct=pct, days=w.valid_days_in_window, hit=hit, floor=floor)
                if audit:
                    rows.append(row)
                if hit and rule not in found:
                    found[rule] = row
        if audit:
            trace[rule] = rows
    for side, queue in (('+', state.a1_plus_days), ('-', state.a1_minus_days)):
        # S1 uses the announcement / trigger dates, not the A1 interval starts.
        prior = core._s1_prior(queue, day, rank, state.s1_reset_day)
        dates = list(prior)
        a1 = found.get('A1' + side)
        if a1:
            dates.append((day, a1['start']))
        if a1 and len(dates) >= 4:
            found['S1'+side] = dict(start=dates[-4][1], a1_events=dates[-4:], count=len(dates))
        if audit:
            trace['S1'+side] = dict(events=dates, floor=state.s1_reset_day)
    usable = tuple(w for w in turn if w.start_day >= state.ord_reset_day)
    turn_hit = core._a2(usable, h.turnover[i])
    if turn_hit:
        w, total, ratio = turn_hit
        found['A2'] = dict(start=w.start_day, days=w.length, total=total, ratio=ratio)
    if audit:
        trace['A2'] = [dict(start=w.start_day, days=w.length, prior_avg=w.prior_5d_avg_turnover,
                            total=w.hist_turnover_sum + h.turnover[i],
                            ratio=(w.hist_turnover_sum + h.turnover[i]) / (w.length * w.prior_5d_avg_turnover))
                       for w in usable if h.turnover[i] is not None]
    return found, close_calls, trace


def turnover_boundary(h, i, day, rank, floor):
    """Retain 3-day marginal bounds and legacy short-window false candidates."""
    out = []
    if h.turnover[i] is None:
        return out
    for length in (1, 2, 3):
        j = i+1-length
        if j < 5 or h.days[j] < floor or rank[day]-h.ranks[j] >= 3:
            break
        current = h.turnover[j:i+1]
        prior = h.turnover[j-5:j]
        if (None in current or None in prior or sum(prior) <= 0 or
                h.ranks[j-5] <= core._last_unknown(h,rank[day])):
            continue
        total = sum(current)
        ratio = total * 5 / (length * sum(prior))
        near = abs(total-20.) <= .02 or abs(ratio-30.) <= .02
        hit = total >= 20-core.EPS and ratio >= 30-core.EPS
        if length == 3 and near or length < 3 and hit:
            out.append(dict(day=day,start=h.days[j],days=length,total=total,ratio=ratio,
                            strict_hit=length==3 and hit, short_hit=length<3 and hit,
                            prior=h.days[j-5:j], current=h.days[j:i+1]))
    return out


def replay(code, h, rank, calendar, official, available, with_a2, retain):
    states = {name: initial_state(code) for name in ('raw', 'rounded', 'official_prior')}
    events = {name: {} for name in states}
    marginal, traces, a2_marginal = {}, {}, []
    present = set(h.days)
    location = {d: i for i, d in enumerate(h.days)}
    exchange = code.split('.')[1]
    for d in calendar:
        today = official.get(d, {})
        next_d = calendar[rank[d]+1] if rank[d]+1 < len(calendar) else d+1
        if d < EFFECTIVE:
            if today:
                for state in states.values():
                    core.apply_daily_resets(state, d, next_d, {r:n.start for r,n in today.items()})
            continue
        eligible = d in present
        if not eligible and not today:
            continue
        if eligible:
            i = location[d]
            cand = build_candidates(h, i, d, rank, with_a2)
        raw_today = None
        for name, state in states.items():
            anchored = name == 'official_prior'
            found, close_calls, trace = outcomes(h, i, d, rank, state, cand, name != 'raw',
                                                 audit=anchored and (d in retain or bool(raw_today))) if eligible else ({}, [], {})
            if name == 'raw':
                raw_today = found
            if name == 'rounded' and eligible and with_a2:
                a2_marginal.extend(turnover_boundary(h,i,d,rank,state.ord_reset_day))
            if close_calls and name in ('raw', 'rounded'):
                for row in close_calls:
                    key = (d, row['rule'], row['start'])
                    marginal.setdefault(key, row).setdefault('valid_in', []).append(name)
            if trace and anchored:
                traces[d] = trace
            for r, event in found.items():
                events[name][d, r] = event
            resets = {r: e['start'] for r,e in found.items()
                      if not anchored or (d, source_for(exchange, r)) not in available}
            if anchored:
                resets.update({r: n.start for r,n in today.items()})
            if resets:
                core.apply_daily_resets(state, d, next_d, resets)
    return location, events, marginal, traces, a2_marginal


def period_data(history, index, start, end):
    if start is None or end is None:
        return []
    return [dict(row, index_close=index.get(d, (None,None))[0], index_pre=index.get(d, (None,None))[1])
            for d, row in history.items() if start <= d <= end]


def fixed_price(rows, start, end):
    if (not rows or rows[0]['day'] != start or rows[-1]['day'] != end or
            any(x['status'] in UNKNOWN for x in rows) or rows[0]['status'] != 'eligible' or rows[-1]['status'] != 'eligible'):
        return None
    from math import prod
    trade = [r for r in rows if r['status'] == 'eligible']
    stock = prod(r['close']/r['prev_close'] for r in trade)
    index = rows[-1]['index_close']/rows[0]['index_pre']
    naive_pre = trade[0].get('prior_trade_close')
    naive = (trade[-1]['close']/naive_pre-index)*100 if naive_pre else None
    return dict(value=(stock-index)*100, unadjusted=naive, stock_return=(stock-1)*100,
                index_return=(index-1)*100, active_days=len(trade), market_days=len(rows))


def fixed_turnover(n, history, calendar, rank):
    bounds = [n.start] if n.start in rank else calendar[max(0, rank[n.day]-2):rank[n.day]+1]
    result = []
    for start in bounds:
        j, k = rank[start], rank[n.day]
        prior = calendar[max(0, j-5):j]
        current = calendar[j:k+1]
        rows = [history.get(d, {}) for d in prior + current]
        values = [r.get('turnover') if r.get('status') == 'eligible' else None for r in rows]
        total = ratio = None
        if len(prior) == 5 and None not in values and (prior_avg := sum(values[:5])/5) > 0:
            total = sum(values[5:])
            ratio = total / (len(current) * prior_avg)
        result.append(dict(start=start, end=n.day, days=len(current), prior=prior, current=current,
                           total=total, ratio=ratio, formula3_hit=len(current)==3 and total is not None and
                           total >= 20-core.EPS and ratio >= 30-core.EPS, rows=rows))
    return result


def scores(items):
    c = Counter(r['status'] for r in items)
    matched = [r for r in items if r['status']=='tp' and r.get('error') is not None]
    raw = [r['error'] for r in matched]
    rounded = [r['rounded_error'] for r in matched]
    return dict(**octv.scores(c['tp'], c['fn'], c['fp']), official_total=sum(r['official'] is not None for r in items),
                unassessed_official=c['unassessed_official'], unassessed_prediction=c['unassessed_prediction'],
                raw_error=octv.pct_stats(raw), rounded_error=octv.pct_stats(rounded),
                rounded_distribution=dict(sorted(Counter(f'{x:+.2f}' for x in rounded).items())),
                start_matches=sum(r['predicted']['start']==r['official']['start'] for r in items if
                                  r['status']=='tp' and r['official']['start'] is not None),
                start_comparable=sum(r['status']=='tp' and r['official']['start'] is not None for r in items))


def status_for(n, predicted, market_issue, source_ok):
    if n:
        return 'tp' if predicted is not None and not market_issue else 'unassessed_official' if market_issue else 'fn'
    if predicted is not None:
        return 'fp' if source_ok and not market_issue else 'unassessed_prediction'
    return None


def availability_issue(rule, r, h, day, rank, index, location, with_a2):
    if rule == 'A2' and not with_a2:
        return '未开启 A2'
    if r is None or r['status'] in UNKNOWN or day not in index:
        return '当日缺有效日线、状态、或法定指数'
    if r['status'] != 'eligible':
        return '官方与行情资格冲突：' + r['status']
    i = location[day]
    lookback = 12 if rule.startswith('S1') else 8 if rule=='A2' else WIDTH[rule]
    if core._last_unknown(h, rank[day]) >= rank[day]-lookback+1:
        return '考察回溯区间有日线、状态或指数缺口'
    if rule == 'A2' and any(v is None for v in h.turnover[max(0,i-7):i+1]):
        return '考察区间缺无限售流通股本'
    return None


def explain(record, anchor, near, fixed, audit):
    if record.get('issue'):
        return record['issue']
    if record.get('status') not in ('tp','fn','fp'):
        return '官方源文件缺失，不能判断是否误报'
    rule = record['rule']
    r = record['predicted']
    n = record['official']
    if record['status'] == 'tp':
        return '交易日与规则命中，但公告起点或偏离值不同'
    if anchor != r and (anchor is None) == (n is None):
        return '用先前公告重置后恢复一致：差异与前序状态有关；不把反事实记作命中'
    if near:
        return '改变阈值舍入恢复一致；需与反方向样本合看'
    if n and fixed and rule in core.PRICE_RULES:
        if fixed['market_days'] > WIDTH[rule]:
            return '公告区间超过市场日宽度，需核对停牌期间的法定计窗'
        value = fixed['value']
        threshold = core.PRICE_RULES[rule][1]
        if (value-threshold) * (1 if threshold>0 else -1) < 0:
            return '同公告区间复算未达阈值；检查精度、参考价与除权口径'
        if not any(w['start']==n['start'] for w in audit.get(rule, [])):
            return '公告起点不在生产引擎候选中；核对前序清零或资格排除'
    if rule.startswith('S1'):
        return '核对先前同向 A1 次数和 S1 清零；无唯一归因'
    if rule == 'A2':
        return '核对无限售流通股、3 日／短窗与前 5 日日均；无唯一归因'
    return '公式候选与公告选择不同；当前资料不足以唯一归因'


def matrix_evidence(notices, h, loc, calendar, rank, available):
    """Two kinds of evidence: an observed crossing, or a keep-vs-clear control.

    Controls are conditional on current rules for *other* events. A missing
    notice alone never supplies evidence and a simultaneous event can confound.
    """
    if not any(n.rule.startswith(('S1','S2','S3')) for n in notices):
        return []
    by_day = defaultdict(list)
    for n in notices:
        by_day[n.day].append(n)
    result = []
    exchange = notices[0].stock.split('.')[1]
    code = notices[0].stock
    for source in (n for n in notices if n.day>=EFFECTIVE and n.rule.startswith(('S1','S2','S3'))):
        for target in ('A1','S1','S2','S3'):
            width = WIDTH[target+'+']
            successors = [n for n in notices if n.day >= source.day and n.rule.startswith(target) and n != source]
            emitted = set()
            for idx, n in enumerate(successors):
                if idx and rank[n.day]-rank[source.day] >= width:
                    break
                s1_events = [o for o in notices if o.rule == 'A1'+n.rule[-1] and o.day <= n.day
                             and rank[n.day]-rank[o.day] < 10]
                crosses = (n.start is not None and n.start <= source.day if target != 'S1' else
                           0 < sum(o.day > source.day for o in s1_events) < 4 <= len(s1_events))
                fully_covered = all((d,source_for(exchange, 'A1+' if target=='S1' else target+'+')) in available
                                    for d in calendar[max(0,rank[n.day]-width+1):rank[n.day]+1])
                verdict = ('同日并列：不测次日清零' if n.day == source.day else
                           '支持不清' if crosses and (target != 'S1' or fully_covered) else
                           '未跨起点／证据不足')
                result.append(dict(exchange=exchange, source=asdict(source), target=target, observed=asdict(n),
                                   verdict=verdict, same_day=[o.rule for o in by_day[source.day]],
                                   a1_events=[asdict(o) for o in s1_events] if target=='S1' else []))
                emitted.add(n.day)
            for d in calendar[rank[source.day]+1:rank[source.day]+width]:
                if d in emitted or d not in loc or any(n.rule.startswith(target) for n in by_day[d]):
                    continue
                i = loc[d]
                span = calendar[max(0,rank[d]-width-2):rank[d]+1]
                if any((day, source_for(exchange, r)) not in available for day in span if day >= EFFECTIVE
                       for r in ('A1+', 'S1+')) or core._last_unknown(h, rank[d]) >= rank[span[0]]:
                    continue
                state = initial_state(code)
                for oday in sorted(by_day):
                    if oday >= d:
                        break
                    rules = {n.rule:n.start for n in by_day[oday] if n != source}
                    core.apply_daily_resets(state, oday, calendar[rank[oday]+1], rules)
                cand = build_candidates(h,i,d,rank,False)
                keep, _, _ = outcomes(h,i,d,rank,state,cand,rounded=True)
                floor = calendar[rank[source.day]+1]
                if target == 'A1':
                    state.ord_reset_day = max(floor, state.ord_reset_day)
                elif target == 'S1':
                    state.s1_reset_day = max(floor, state.s1_reset_day)
                elif target == 'S2':
                    state.sev_reset_day = max(floor, state.sev_reset_day)
                else:
                    state.s3_reset_day = max(floor, state.s3_reset_day)
                clear, _, _ = outcomes(h,i,d,rank,state,cand,rounded=True)
                for rule, value in keep.items():
                    if rule.startswith(target) and rule not in clear:
                        result.append(dict(exchange=exchange, source=asdict(source), target=target, observed=None,
                                           test_day=d, keep_rule=rule, keep=value, same_day=[o.rule for o in by_day[source.day]],
                                           verdict='支持清零（以其余正式事件和现有规则为条件）'))
    return result


def reconcile(calendar, requested, notices, available, manifest, args, cache):
    from time import perf_counter
    t0 = perf_counter()
    ranks = {d:i for i,d in enumerate(calendar)}
    requested_set = set(requested)
    histories, indexes, market = load_inputs(cache, calendar, args.with_a2, args.offline)
    print(f'加载行情：{len(histories)} 证券 / {len(calendar)} 交易日，{perf_counter()-t0:.1f}s', flush=True)
    by_stock = defaultdict(dict)
    exclusions = []
    for n in notices:
        status = histories.get(n.stock, {}).get(n.day, {}).get('status')
        if not is_main(n.stock) or 'ST' in n.name.upper() or status in ('ST','5cm_no_ST_flag','other_limit','no_limit') or n.rule.startswith('ST'):
            exclusions.append(dict(notice=asdict(n), status=status or '非目标代码／公告名称'))
        else:
            by_stock[n.stock].setdefault(n.day, {})[n.rule] = n
    # Keep verified announcements even if no corresponding entire stock series exists.
    stocks = sorted(histories.keys() | by_stock.keys())
    daily = {d: dict(sources=[k for k in PARSERS if (d,k) in available], index_count=sum(d in ind for ind in indexes.values()),
                     stock_status=Counter(), quotes_by_source=Counter(), turnover_stock_days=0, a2_scorable_stock_days=0)
             for d in requested}
    records = defaultdict(list)
    differences, boundaries, resets, ex_cases, a2_cases, fixed_audit, a2_edges = [], [], [], [], [], [], []
    for num, code in enumerate(stocks, 1):
        history = histories.get(code, {})
        exchange = code.split('.')[1]
        index = indexes[exchange]
        h = prepare_history(history,index,ranks)
        official = by_stock.get(code, {})
        loc, models, marginal, traces, a2_marginal = replay(code,h,ranks,calendar,official,available,args.with_a2,official)
        for d, row in history.items():
            if d not in requested_set:
                continue
            daily[d]['stock_status'][row['status']] += 1
            if row['status']=='eligible':
                daily[d]['quotes_by_source'][row['origin']] += 1
                daily[d]['turnover_stock_days'] += int(row['turnover'] is not None)
                daily[d]['a2_scorable_stock_days'] += int(availability_issue('A2',row,h,d,ranks,index,loc,args.with_a2) is None)
        for x in a2_marginal:
            if x['day'] in requested_set:
                steps = period_data(history,index,x['prior'][0],x['day'])
                a2_edges.append(dict(x,stock=code, rows=steps,
                            official_a2='A2' in official.get(x['day'],{}),
                            source_verified=(x['day'],source_for(exchange,'A2')) in available))
        for (d, rule, start), b in marginal.items():
            if d not in requested_set:
                continue
            n = official.get(d, {}).get(rule)
            boundaries.append(dict(b, day=d, stock=code, official=asdict(n) if n else None,
                                   verified=(d,source_for(exchange,rule)) in available,
                                   raw_event=models['raw'].get((d,rule)), rounded_event=models['rounded'].get((d,rule))))
        relevant = [n for d, rows in official.items() for n in rows.values() if n.rule in RULES]
        resets.extend(r for r in matrix_evidence(relevant,h,loc,calendar,ranks,available) if
                      (r['observed']['day'] if r['observed'] else r['test_day']) in requested_set)
        keys = {(n.day,n.rule) for n in relevant} | set().union(*(series.keys() for series in models.values()))
        for d, rule in sorted(keys):
            if d not in requested_set:
                continue
            key = (d,rule)
            n = official.get(d, {}).get(rule)
            n_dict = asdict(n) if n else None
            issue = availability_issue(rule,history.get(d),h,d,ranks,index,loc,args.with_a2)
            source_ok = (d,source_for(exchange,rule)) in available
            fixed, rows = None, []
            if n and n.pct is not None:
                rows = period_data(history,index,n.start,n.end)
                fixed = fixed_price(rows,n.start,n.end)
                if fixed:
                    err = fixed['value'] - n.pct
                    adj = [r['day'] for r in rows if r['ex_factor']]
                    diag = [r['day'] for r in rows if r['adjusted_prev'] and not r['ex_factor']]
                    item = dict(notice=n_dict, **fixed, error=err, rounded_error=round(octv.rounded2(fixed['value'])-n.pct,2),
                                ex_days=adj, reference_change_only=diag)
                    fixed_audit.append(item)
                    if adj or diag:
                        ex_cases.append(dict(item, rows=rows))
                elif any(row.get('ex_factor') for row in rows):
                    ex_cases.append(dict(notice=n_dict, value=None, ex_days=[r['day'] for r in rows if r['ex_factor']], rows=rows))
            per_model = {}
            for mode, series in models.items():
                p = series.get(key)
                status = status_for(n,p,issue,source_ok)
                if status:
                    v = p.get('pct') if p else None
                    err = v - n.pct if v is not None and n and n.pct is not None else None
                    per_model[mode] = dict(day=d, stock=code, exchange=exchange, rule=rule, official=n_dict,
                        predicted=p, issue=issue, status=status, error=err,
                        rounded_error=round(octv.rounded2(v)-n.pct,2) if err is not None else None)
                    records[mode].append(per_model[mode])
            if rule == 'A2' and n:
                a2_cases.append(dict(notice=n_dict, issue=issue, formula3=fixed_turnover(n,history,calendar,ranks) if args.with_a2 else [],
                                     candidates=traces.get(d,{}).get('A2',[]), calculated=models['raw'].get(key)))
            for mode in ('rounded','raw'):
                item = per_model.get(mode)
                if item is None or (item['status']=='tp' and (n.start is None or item['predicted']['start']==n.start)
                                    and item['rounded_error'] in (None,0.)):
                    continue
                anchor = models['official_prior'].get(key)
                alternative = models['raw' if mode=='rounded' else 'rounded'].get(key)
                trace = traces.get(d,{})
                if mode=='raw' and alternative and n and alternative['start']==n.start and alternative!=item['predicted']:
                    cause = '同公告窗口未舍入低于阈值；四舍五入后达标并恢复公告起点'
                else:
                    cause = explain(item,anchor,(alternative is None)==(n is None) and alternative!=item['predicted'],fixed,trace)
                # Entire maximum statutory window, extended if announced/selected start is earlier.
                lo = calendar[max(0,ranks[d]-(12 if rule.startswith('S1') else max(WIDTH[rule],8))+1)]
                lo = min(lo,n.start if n and n.start else d,item['predicted']['start'] if item['predicted'] else d)
                differences.append(dict(item, mode=mode, reason=cause, anchored=anchor, alternative=alternative,
                    anchor_candidates=trace.get(rule), fixed=fixed,
                    prior_notices=[asdict(o) for o in relevant if lo<=o.day<d], rows=period_data(history,index,lo,d)))
        if num % 500 == 0:
            print(f'回放 {num}/{len(stocks)}，{perf_counter()-t0:.1f}s',flush=True)

    month_groups = {str(d)[:6] for d in requested}
    periods = {'总体': requested_set,
               '样本内 10-08～10-30': {d for d in requested if 20261008<=d<=20261030},
               '样本外合计': {d for d in requested if d<=20260930 or d>=20261102},
               '样本外 07-06～09-30': {d for d in requested if d<=20260930},
               '样本外 11-02～12-10': {d for d in requested if d>=20261102},
               **{m:{d for d in requested if str(d).startswith(m)} for m in sorted(month_groups)}}
    overall = {desc: dict(sessions=len(ds), **{mode:scores([r for r in vals if r['day'] in ds])
               for mode,vals in records.items()}) for desc,ds in periods.items()}
    expected_modes = ('raw','rounded','official_prior')
    for group in overall.values():
        for mode in expected_modes:
            group.setdefault(mode,scores([]))
    by_rule = {exc:{rule:scores([r for r in records['rounded'] if r['exchange']==exc and r['rule']==rule])
                    for rule in RULES} for exc in INDEX}
    by_family = {fam:scores([r for r in records['rounded'] if FAMILY[r['rule']]==fam]) for fam in ('A1','A2','S1','S2','S3')}
    daily_metrics = {d:dict(data, **scores([r for r in records['rounded'] if r['day']==d])) for d,data in daily.items()}
    complete = bool(requested) and all(r['ok'] for r in manifest) and all(
        data['index_count']==2 and not any(data['stock_status'][k] for k in UNKNOWN) and
        (not args.with_a2 or data['turnover_stock_days']==data['stock_status']['eligible']) for data in daily.values())
    assert sum(r['official_total'] for r in by_family.values()) == overall['总体']['rounded']['official_total']
    assert sum(d['tp'] for d in daily_metrics.values()) == overall['总体']['rounded']['tp']
    for mode in ('rounded','raw'):
        assert sum(r['status'] in ('fn','fp') and r['mode']==mode for r in differences) == overall['总体'][mode]['fn']+overall['总体'][mode]['fp']
    return dict(primary_mode='rounded', request=dict(start=args.start,end=args.end,with_a2=args.with_a2,offline=args.offline),
                warmup=[d for d in calendar if d<EFFECTIVE], sessions=requested, complete=complete,
                official_files=manifest, market=market, daily=daily_metrics, overall=overall, by_rule=by_rule, by_family=by_family,
                results=records, exclusions=exclusions, reset_audit=resets, ex_rights=ex_cases, a2=a2_cases,
                boundary=boundaries, a2_boundary=a2_edges, differences=differences, fixed_intervals=fixed_audit)


def fmt(x, digits=6):
    return '—' if x is None else f'{x:.{digits}f}'


def pct(x):
    return '—' if x is None else f'{100*x:.2f}%'


def report_table(headers, rows):
    escape = lambda v: str(v).replace('|', '\\|').replace('\r\n','\n').replace('\n','<br>')
    return '\n'.join('| '+' | '.join(map(escape,row))+' |' for row in (headers,['---']*len(headers),*rows))+'\n'


def stats_cell(a):
    return (a['official_total'], a['tp'], a['fn'], a['fp'], a['unassessed_official'], a['unassessed_prediction'],
            pct(a['precision']), pct(a['recall']), fmt(a['raw_error']['mae']),fmt(a['raw_error']['max']),
            fmt(a['rounded_error']['mae']),fmt(a['rounded_error']['max']),
            ', '.join(f'{v} pp × {n}' for v,n in a['rounded_distribution'].items()) or '—')


def report_notice(n):
    return f"[{n['stock']} {n['name']} {n['rule']} {n['day']}](cache/{n['source']})"


def render_report(r):
    q = r['request']
    days = r['sessions']
    manifest = r['official_files']
    missing = [x for x in manifest if not x['ok']]
    first, last = (days[0], days[-1]) if days else (None,None)
    db = r['market']['sqlite']
    lines = [f'# 2026 沪深主板 10cm 全规则对账',
             f'请求 {q["start"]}～{q["end"]}；评估 {first}～{last}，**{len(days)} 个交易日**；',
             f'评估公告源 **{sum(x["ok"] and x["day"] in days for x in manifest)}/{3*len(days)}**；全部原文 **{len(manifest)-len(missing)}/{len(manifest)}**（含预热），',
             f'三源齐备 **{sum(len(d["sources"])==3 for d in r["daily"].values())}/{len(days)} 日**。',
             '数据文件：[原文完整性清单](cache/manifest.json) · [逐条对账与行情来源](reconciliation_result.json)。', '',
             '### 数据范围与口径',
             '- 6 月 1 日起准备行情和正式公告初始状态；7 月 6 日起完全自驱，不以当日或更晚公告喂给主回放。'
             '样本内为 10-08～10-30；其余为原 10 月报告的样本外。本文用全期发现新边界后复测，不能再把这些月份当作本次修订的独立留出。',
             f'- 预热有 {len(r["warmup"])} 个市场日；生效初期 S3 若起于 6 月 1 日前，不在本次窗口复算。评估有效股票日 '
             f'{sum(x["stock_status"].get("eligible",0) for x in r["daily"].values()):,}。',
             '- 截至 10-30 用 RQAlpha Bundle，接续用 RQDatac 未复权日线、`prev_close`、限幅、日级 '
             '`is_st_stock`、`is_suspended`、`get_ex_factor`。沪用上证 A 股指数 000002，深用深证 A 股指数 399107。'
             'ST、非 10cm、无涨跌幅日期排除；确认停牌不产生个股日收益，缺行情或标志不等同停牌。',
             f'- SQLite 只读：`snapshots` 按来源/数量/范围为 `{db.get("snapshots", [])}`，官方校验日 `{db.get("verified_notice_days")}`；'
             f'准备缓存 `{db.get("cache_key", "无")}` 含 {db.get("stocks",0)} 只股票，日线 '
             f'{next(iter(db.get("daily_dates", [])), "—")}～{(db.get("daily_dates") or ["—"])[-1]}，非完整 EOD 快照，'
             '只做精确日线与股本缺口候补，不把监控日早盘快照当收盘。',
             '- 精确率和召回率以交易日×股票×规则为键，只用可评项；未评不能算作漏报或误报。偏离误差是命中事件的预测区间与公告之差，'
             '单位百分点（pp）；最后一列为先将预测偏离值四舍五入至 0.01%，再减公告值的**有符号**误差分布。零分母显示「—」。',
             '- 主统计为当前引擎（两位半入阈值、A2 三日、S3 独立重算）的全期自驱；`raw` 仅将阈值改回未舍入作对照。`official_prior` 仅作差异归因，用截至前一日的真公告更新状态，不进入主统计。',
             '- 清单记录公告原件的 SHA-256 与日期／结构／清单对照校验；米筐查询缓存、代码集指纹及 SHA-256 在 JSON `market`。'
             '沪严使用官方不分页模式（`total=0` 不表示无返回行）。',
             '- 旧状态库只有一个数值严重重算日；如已有历史持久化状态，需重新同步原公告才能重建各自的 S2/S3 重算日。本次未改写本地数据库。', '']
    market_errors = [f"{x['query']}: {x['error']}" for x in r['market']['market_queries'] if 'error' in x]
    if market_errors or missing:
        lines.extend(['**覆盖限制：**', *[f"- {x['kind']} {x['day']}: {'; '.join(x['errors'])}" for x in missing],
                      *[f'- {e}' for e in market_errors], ''])
    headers = ['正式','命中','漏报','误报','未评公告','未评预测','精确率','召回率','原始 MAE','原始最大误差','舍入 MAE','舍入最大误差','舍入误差分布']
    lines.extend(['## 1. 总体、分月、样本内外',
                  report_table(['区间','市场日']+headers,[[g,d['sessions'],*stats_cell(d[r['primary_mode']])] for g,d in r['overall'].items()]),
                  '数据覆盖：',
                  report_table(['日期','通过校验的公告源','有效法定指数','有效股票日','缺日线/状态/指数','有股本股票日','A2 可评股票日'],
                     [[d,','.join(x['sources']) or '无',x['index_count'],x['stock_status'].get('eligible',0),
                        sum(x['stock_status'].get(k,0) for k in UNKNOWN),x['turnover_stock_days'],x['a2_scorable_stock_days']]
                        for d,x in r['daily'].items()]),
                  '## 2. 分交易所 × 分规则',
                  report_table(['交易所','规则']+headers,[[exc,rule,*stats_cell(s)] for exc,m in r['by_rule'].items() for rule,s in m.items()])])
    lines.append('## 3. 清零矩阵实证')
    matrix = []
    for exc in INDEX:
        for source in ('S1','S2','S3'):
            row = [exc,source]
            for target in ('A1','S1','S2','S3'):
                cases = [x for x in r['reset_audit'] if x['exchange']==exc and x['source']['rule'].startswith(source) and x['target']==target]
                nc = sum(x['verdict']=='支持不清' for x in cases)
                c = sum(x['verdict'].startswith('支持清零') for x in cases)
                row.append(f'不清 {nc} / 清 {c} / 非判别 {len(cases)-nc-c}' if cases else '无样本')
            matrix.append(row)
    lines.extend([report_table(['交易所','先触发','→ A1','→ S1','→ S2','→ S3'],matrix),
                  '未能区分的格子保留原处理，不推断沪深全面一致；跨交易所相同处理不等于两所各自已有实证。',
                  '只把后续正式区间跨过前触发日（S1 必须依赖此前 A1 次数）作为「不清」证据。'
                  '「清」是控制其余正式事件不变时，假设不清会触发而官方当日未发的反事实证据，不能单凭统计宣布规则成立。'
                  '同日并列、择窗即使不清也不会跨源日、以及无正例，均不能定论；重复候选不等于独立股票。',
                  report_table(['前公告','前公告原文','同日事件','后公告／对照','后公告原文／保留假设','结论'], [
                      [report_notice(x['source']),x['source']['excerpt'],', '.join(x['same_day']),
                       report_notice(x['observed']) if x['observed'] else f"{x['test_day']} {x['keep_rule']}（未披露）",
                       x['observed']['excerpt'] if x['observed'] else json.dumps(x['keep'],ensure_ascii=False),x['verdict']]
                      for x in sorted(r['reset_audit'],key=lambda x:(x['source']['day'], x['source']['stock'],x['target'],
                          x['observed']['day'] if x['observed'] else x['test_day']))])])
    lines.extend(['## 4. A2 换手率异动专项',
                  '- 分母：'+r['market']['basis'],
                  '- 公式 3：3 个交易日换手率之和 ≥20%，且 3 日日均／前 5 日均 ≥30；前均值必须大于零。'
                  '未采用 1～2 日短窗；既往引擎在 603137 产生的一日预测未被正式公告确认。',
                  f"- 官方 A2 **{len(r['a2'])}**；正式记录依赖原文，未以自造案例补正例。",
                  report_table(['公告','原文','起点','窗长','3 日累计 %','均值比','公式 3 达标','未评原因'],[
                      [report_notice(x['notice']),x['notice']['excerpt'],y.get('start','—'),y.get('days','—'),
                       fmt(y.get('total')),fmt(y.get('ratio')),y.get('formula3_hit','—'),x['issue'] or '—']
                      for x in r['a2'] for y in x['formula3'] or [{}]]),
                  f"- 旧逻辑的短窗触发 {sum(x['short_hit'] for x in r['a2_boundary'])} 窗；"
                  f"3 日候选距两条阈值任一不超过 0.02 pp / 0.02 倍的有 {sum(x['days']==3 for x in r['a2_boundary'])} 窗。",
                  report_table(['日期','证券','起点','日数','累计 %','日均比','三日达标','旧短窗达标','公告'],[
                      [x['day'],x['stock'],x['start'],x['days'],fmt(x['total'],6),fmt(x['ratio'],6),
                       int(x['strict_hit']),int(x['short_hit']),('有' if x['official_a2'] else '无') if x['source_verified'] else '未知']
                      for x in sorted(r['a2_boundary'],key=lambda x:(x['day'],x['stock'],x['days']))])])
    lines.extend(['## 5. 除权除息考察区间',
                  f"有供应商除权记录的正式偏离值区间 {sum(bool(x['ex_days']) for x in r['ex_rights'])} 条。",
                  'D = 100×[∏(收盘／当日参考前收) − 指数期末收盘／指数期初参考前收]。'
                  '以窗口内供应商除权日记录确认事件；参考前收变化但无因子记录单列，不冒充已核实的除权。',
                  report_table(['公告','公告期','除权日','仅前收变化','公告 %','连乘 %','舍入误差 pp','不调整 %'],[
                      [report_notice(x['notice']),f"{x['notice']['start']}～{x['notice']['end']}",
                       ','.join(map(str,x['ex_days'])) or '—',','.join(map(str,x.get('reference_change_only',[]))) or '—',
                       fmt(x['notice']['pct'],2),fmt(x.get('value')),fmt(x.get('rounded_error'),2),fmt(x.get('unadjusted'))]
                       for x in sorted(r['ex_rights'],key=lambda x:(x['notice']['day'],x['notice']['stock']))])])
    lines.append('## 6. 临界舍入和全部差异逐日审计')
    lines.append(report_table(['区间','口径']+headers,[[g,mode,*stats_cell(v[mode])] for g,v in r['overall'].items()
                  for mode in ('raw','rounded','official_prior')]))
    lines.extend(['下表包括阈值 ±0.02 pp 内的所有合法候选（不是仅列命中）；同日可有多个窗。'
                  '原始／舍入是该窗的阈值判定，实际选择与因历史状态不同产生的变化见 JSON。',
                  report_table(['日期','股票','规则','起点','原值 %','公示精度 %','原始触发','舍入触发','公告','合法状态'],[
                      [x['day'],x['stock'],x['rule'],x['start'],fmt(x['value'],9),fmt(x['published_precision'],2),
                       int(x['raw_hit']),int(x['rounded_hit']),report_notice(x['official']) if x['official'] else ('无' if x['verified'] else '未知'),
                       ','.join(x['valid_in'])] for x in sorted(r['boundary'],key=lambda x:(x['day'],x['stock'],x['rule'],x['start']))]),
                  '### 逐条差异（含两种自驱口径命中但起点／数值不同和未评项）',
                  f"主口径差异 {sum(x['mode']==r['primary_mode'] for x in r['differences'])} 条。"])
    for x in sorted(r['differences'],key=lambda x:(x['day'],x['stock'],x['rule'])):
        n=x['official']
        lines.extend([f"#### {x['day']} · {x['stock']} · {x['rule']} · {x['mode']} / {x['status']}",
                      x['reason'],
                      f"- 公告：{report_notice(n)} `{n['excerpt'].replace(chr(10),' ')}`" if n else '- 公告：无对应条目或未验证',
                      '- 本模式预测／先前正式清零／另一阈值口径：`'+json.dumps([x['predicted'],x['anchored'],x['alternative']],ensure_ascii=False)+'`',
                      '- 前序公告：'+('; '.join(report_notice(o) for o in x['prior_notices']) or '—'),
                      report_table(['日','股票状态','前收','收盘','指数前收','指数收盘','成交股数','流通股数','除权','行情源'],[
                          [y['day'],y['status'],fmt(y.get('prev_close'),4),fmt(y.get('close'),4),fmt(y['index_pre'],4),fmt(y['index_close'],4),
                           fmt(y.get('volume'),0),fmt(y.get('shares'),0),y.get('ex_factor'),y['origin']] for y in x['rows']])])
    return '\n'.join(lines)+'\n'


if __name__ == '__main__':
    raise SystemExit(main())
