#!/usr/bin/env python3
"""Read-only October 2026 main-board reconciliation; run with the bundle Python -IB."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import ExitStack
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import html
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
import pickle
import re
import struct
import subprocess
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import h5py
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'reports/formula-verification-202610'
CACHE = OUT / 'cache'
CHARTS = OUT / 'charts'
PDF = ROOT / '沪深主板10cm异动公式官方公告回测验证报告.pdf'
CHROME = Path('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome')
BEGIN, SELF, ANCHOR, EVAL, END = 20260601, 20260701, 20260921, 20261008, 20261030
SSE_PAGE = 'https://www.sse.com.cn/disclosure/diclosure/ycjyxx/main/'
SSE_SEV = 'https://query.sse.com.cn/marketdata/tradedata/queryAllTradeOpenDate.do'
SZSE_DOC = 'https://reportdocs.static.szse.cn/files/text/jy/jy{}.txt'
SSE_DOC = 'https://query.sse.com.cn/infodisplay/showTradePublicFile.do?dateTx={}'
UA = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36'
RULES = {'A1+': (3, 20), 'A1-': (3, -20), 'S1+': (10, 4), 'S1-': (10, -4),
         'S2+': (10, 100), 'S2-': (10, -50), 'S3+': (30, 200), 'S3-': (30, -70)}
SH_TYPES = dict(zip(('Z3', 'Z4', 'Z5', 'Z6', 'Z7', 'Z8'), tuple(RULES)[2:]))


def iso(d):
    s = str(d)
    return f'{s[:4]}-{s[4:6]}-{s[6:]}'


def dump(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + '\n', encoding='utf-8')


def parse_day(s):
    return int(re.sub(r'[^0-9]', '', s))


def validate_source(kind, day, raw):
    if kind == 'szse':
        text = raw.decode('gb18030')
        assert '深圳证券市场主板A股（含CDR）交易公开信息' in text and '证券列表' in text
        stamp = re.search(r'(\d{4}年\d{1,2}月\d{1,2}日)', text).group(1)
        assert int(datetime.strptime(stamp, '%Y年%m月%d日').strftime('%Y%m%d')) == day
        return text
    j = json.loads(raw)
    assert not any(j.get(k) for k in ('fieldErrors', 'actionErrors', 'actionMessages')), j
    if kind == 'sse':
        assert j['dateTx'] == iso(day) and isinstance(j['fileContents'], list) and j['fileContents']
        stamp = re.search(r'交易日期\s*[:：]\s*(\d{4}年\d{1,2}月\d{1,2}日)', '\n'.join(j['fileContents'])).group(1)
        assert int(datetime.strptime(stamp, '%Y年%m月%d日').strftime('%Y%m%d')) == day
        return j['fileContents']
    assert j.get('tradeDate') in (None, '', str(day)), j.keys()
    page = j['pageHelp']
    assert isinstance(page['data'], list) and all(str(row['tradeDate']) == str(day) for row in page['data'])
    if page.get('total') is not None:
        assert int(page['total']) <= len(page['data']), '沪市严重异动返回分页未读完'
    return page['data']


def fetch_sources(days, offline=False):
    data, manifest, last = {}, [], 0.0
    for day in days:
        for kind, url, suffix, referer in (
            ('sse', SSE_DOC.format(iso(day)), 'json', 'https://www.sse.com.cn/'),
            ('szse', SZSE_DOC.format(str(day)[2:]), 'txt', 'https://www.szse.cn/'),
            ('sse-severe', SSE_SEV + '?' + urlencode({'tradeDate': day, 'token': 'QUERY', 'flag': ''}), 'json', SSE_PAGE),
        ):
            path = CACHE / f'{kind}-{day}.{suffix}'
            rec = dict(day=day, kind=kind, url=url, path=str(path.relative_to(OUT)))
            errors = []
            try:
                raw = path.read_bytes()
                value = validate_source(kind, day, raw)
            except (OSError, ValueError, KeyError, AttributeError, TypeError, AssertionError) as err:
                value = None
                if path.exists() or offline:
                    errors.append(f'cache: {str(err)[:280]}')
                if not offline:
                    for attempt in range(3):
                        time.sleep(max(0, 0.65 - (time.monotonic() - last)))
                        last = time.monotonic()
                        try:
                            with urlopen(Request(url, headers={'User-Agent': UA, 'Referer': referer}), timeout=15) as res:
                                assert res.status == 200
                                raw = res.read()
                            value = validate_source(kind, day, raw)
                            path.write_bytes(raw)
                            break
                        except (OSError, ValueError, KeyError, AttributeError, TypeError, AssertionError) as err:
                            errors.append(f'attempt {attempt + 1}: {str(err)[:280]}')
            if value is not None:
                data[kind, day] = value
                rec.update(ok=True, sha256=hashlib.sha256(raw).hexdigest(), bytes=len(raw))
            else:
                rec.update(ok=False)
                print(f'缺失：{kind} {day}: {errors}', flush=True)
            if errors:
                rec['errors'] = errors
            manifest.append(rec)
        print(f'源文件 {day}: ' + ', '.join(k for k, d in data if d == day), flush=True)
    dump(CACHE / 'manifest.json', manifest)
    return data, manifest


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--offline', action='store_true', help='只读已缓存的交易所响应')
    cli.add_argument('--fetch-only', action='store_true', help='只拉取并校验官方源文件')
    cli.add_argument('--no-render', action='store_true', help='只重算对账 JSON')
    cli.add_argument('--render-only', action='store_true', help='从已生成的 JSON 重新渲染本地报告')
    cli.add_argument('--bundle', type=Path, default=ROOT / 'bundle', help='本地行情 bundle 目录')
    args = cli.parse_args()
    if args.render_only:
        render(json.loads((OUT / 'reconciliation_result.json').read_bytes()))
        return 0
    if not (args.bundle / 'trading_dates.npy').is_file():
        cli.error('请通过 --bundle 指定含 trading_dates.npy 的本地行情目录')
    CACHE.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    dates = np.load(args.bundle / 'trading_dates.npy', allow_pickle=False)
    calendar = [int(d) for d in dates if BEGIN <= d <= END]
    sessions = [d for d in calendar if d >= ANCHOR]
    assert len(sessions) == 24 and sum(d >= EVAL for d in sessions) == 17
    sources, manifest = fetch_sources(sessions, args.offline)
    if args.fetch_only:
        return int(not all(r['ok'] for r in manifest))
    result = reconcile(calendar, sources, manifest, args.bundle)
    dump(OUT / 'reconciliation_result.json', result)
    if not args.no_render:
        render(result)
    return int(not all(r['ok'] for r in manifest))


class PlainPickle(pickle.Unpickler):
    def find_class(self, module, name):
        raise ValueError(f'Unexpected pickle global: {module}.{name}')


def instruments(bundle):
    with (bundle / 'instruments.pk').open('rb') as fp:
        records = PlainPickle(fp).load()
    pairs = [(r['order_book_id'], r) for r in records
             if r['type'] == 'CS' and r['board_type'] == 'MainBoard' and r['exchange'] in ('XSHE', 'XSHG')]
    assert len(dict(pairs)) == len(pairs)
    return dict(pairs)


@dataclass(frozen=True)
class Notice:
    day: int
    stock: str
    rule: str
    name: str
    start: int | None
    end: int | None
    pct: float | None
    source: str
    excerpt: str
    top_line: str = ''

    def key(self):
        return self.day, self.stock, self.rule


NUM = r'([+-]?\d+(?:\.\d+)?)'
SZ_HEADS = {
    '连续三个交易日内，涨幅偏离值累计达到20%的证券': 'A1+',
    '连续三个交易日内，跌幅偏离值累计达到20%的证券': 'A1-',
    '连续三个交易日内，涨幅偏离值累计达到12%的证券': 'ST+',
    '连续三个交易日内，跌幅偏离值累计达到12%的证券': 'ST-',
    '日均换手率与前五个交易日的日均换手率的比值达到30倍，且换手率累计达20%的证券': 'A2',
    '其它异常波动的证券': 'A3',
    '其他异常波动的证券': 'A3',
    '严重异常期间4次出现正向异常波动的证券': 'S1+',
    '严重异常期间4次出现负向异常波动的证券': 'S1-',
    '严重异常期间日收盘价格涨幅偏离值累计达到100%的证券': 'S2+',
    '严重异常期间日收盘价格跌幅偏离值累计达到50%的证券': 'S2-',
    '严重异常期间日收盘价格涨幅偏离值累计达到200%的证券': 'S3+',
    '严重异常期间日收盘价格跌幅偏离值累计达到70%的证券': 'S3-',
    '其它严重异常波动的证券': 'S4',
    '其他严重异常波动的证券': 'S4',
}


def reason_signature(reason):
    percent = re.search(r'(?:偏离值累计达到|偏离值\s*[:：])\s*' + NUM + '%', reason)
    if '4次' in reason and '异常波动' in reason:
        return 'S1-' if '负向' in reason else 'S1+', None
    if '严重异常期间' in reason and percent:
        return 'S-' if '跌幅' in reason else 'S+', abs(float(percent[1]))
    if '异常期间' in reason and percent:
        return 'A1-' if '跌幅' in reason else 'A1+', abs(float(percent[1]))
    if ('30倍' in reason or '日均换手率' in reason or '换手率比值' in reason):
        return 'A2', None
    if '严重异常' in reason:
        return 'S4', None
    if '异常波动' in reason:
        return 'A3', None
    return None


def parse_szse(day, text):
    top, detail = re.split(r'^详细信息\s*$', text, maxsplit=1, flags=re.M)
    listed = defaultdict(list)
    listed_all = Counter()
    for raw in top.splitlines():
        if m := re.match(r'^\s*(\d{6})\s+(\S+)\s+(.+)$', raw):
            listed_all[m[1]] += 1
            if sig := reason_signature(m[3]):
                listed[m[1], *sig].append(raw)
    section, title, buf, found = None, '', [], []
    all_blocks = Counter()
    seen_headings = set()

    def finish():
        if not buf:
            return
        raw, code, name = buf[0]
        if not section:
            return
        lines = [line for line in buf[1:] if not isinstance(line, tuple)]
        body = '\n'.join(lines)
        period = re.search(r'(\d{4}/\d{1,2}/\d{1,2})\s*至\s*(\d{4}/\d{1,2}/\d{1,2})', body + '\n' + raw)
        p = re.search(r'累计[涨跌]幅偏离值\s*[:：]\s*' + NUM + '%', body)
        value = float(p[1]) if p else None
        sig_type = ('S' + section[-1] if section.startswith(('S2', 'S3')) else
                    'A1' + section[-1] if section.startswith('ST') else section)
        if section.startswith(('A1', 'ST', 'S2', 'S3')):
            assert period and p, (day, title, raw, lines[:4])
        if value is not None and section.endswith('-'):
            value = -abs(value)
        sig = (code, sig_type, abs(value) if value is not None and sig_type not in ('S1+', 'S1-') else None)
        assert listed.get(sig), ('深市顶部列表未找到', day, sig, raw)
        first = listed[sig].pop(0)
        start, end = [int(datetime.strptime(s, '%Y/%m/%d').strftime('%Y%m%d')) for s in period.groups()] if period else (None, None)
        excerpt = '\n'.join([title, raw] + [l for l in lines if '异常期间' in l or '换手率' in l][:3])
        found.append(Notice(day, code + '.XSHE', section, name, start, end, value, f'szse-{day}.txt', excerpt, first))

    for raw in detail.splitlines():
        line = raw.strip()
        if m := re.fullmatch(r'(.+?证券)\s*[：:]\s*(无)?', line):
            finish()
            buf = []
            title = raw
            section = SZ_HEADS.get(m[1])
            if section:
                seen_headings.add(section)
            else:
                assert not ('异常' in line or '连续三个交易日' in line or '30倍' in line), (day, line)
        elif m := re.match(r'^(.+?)[（(]代码\s*[:：]?\s*(\d{6})[)）]', line):
            finish()
            all_blocks[m[2]] += 1
            buf = [(raw, m[2], m[1].strip())]
        elif buf and line:
            buf.append(raw)
    finish()
    assert (set(RULES) | {'A2'}) <= seen_headings, ('深市缺少目标段落', day, set(RULES) - seen_headings)
    assert not any(listed.values()), ('深市未匹配的顶部异常列表', day, {k: v for k, v in listed.items() if v})
    assert listed_all == all_blocks, ('深市顶部全表与明细不同', day, listed_all - all_blocks, all_blocks - listed_all)
    return found, sum(all_blocks.values())


def parse_sse(day, lines):
    headings = [i for i, l in enumerate(lines) if re.match(r'^\s*[一二三四五六七八九十]+、', l)]
    seen, found, severe_headers = set(), [], []
    for i, j in zip(headings, headings[1:] + [len(lines)]):
        title = lines[i]
        if '严重异常' in title:
            severe_headers.append(title)
        if '非S证券' in title and '连续三个交易日' in title:
            rule = 'A1-' if '跌幅' in title else 'A1+'
        elif re.search(r'^[八九]、S股连续三个交易日', title):
            rule = 'ST-' if '跌幅' in title else 'ST+'
        elif '日均换手率' in title and '30倍' in title:
            rule = 'A2'
        else:
            continue
        seen.add(rule)
        a_share = False
        summary, detail = set(), set()
        for line in lines[i + 1:j]:
            if m := re.match(r'^\s*\d+、\s*(\S+)', line):
                a_share = m[1] == 'A股'
            if not a_share:
                continue
            if m := re.match(r'^\s*证券代码\s*[:：]\s*(\d{6})', line):
                detail.add(m[1])
            if not (m := re.match(r'^\s*\(\d+\)\s+(\d{6})\s+(\S+)(.*)$', line)):
                continue
            code, name, tail = m.groups()
            summary.add(code)
            p = re.search(NUM + r'\s*%', tail)
            period = re.search(r'(\d{1,2})\.(\d{1,2})\s*[-－至]\s*(\d{1,2})\.(\d{1,2})', tail)
            if rule != 'A2':
                assert p and period, (day, title, line)
            start, end = (None, None)
            if period:
                sm, sd, em, ed = map(int, period.groups())
                year = day // 10000
                start, end = (year - int(sm > em))*10000 + sm*100 + sd, year*10000 + em*100 + ed
            value = float(p[1]) if p and rule != 'A2' else None
            if value is not None and rule.endswith('-'):
                value = -abs(value)
            found.append(Notice(day, code + '.XSHG', rule, name, start, end, value, f'sse-{day}.json', '\n'.join([title, ' 1、A股', line])))
        assert summary == detail, ('沪市名单与正文不同', day, title, summary, detail)
    assert {'A1+', 'A1-', 'A2'} <= seen, ('沪市缺少目标段落', day, seen)
    return found, severe_headers


def parse_sse_severe(day, rows):
    found = {}
    for r in rows:
        tag = r['refType']
        if not tag.startswith('Z'):
            continue
        assert tag in SH_TYPES, (day, tag)
        if r['secType'] != 'A':
            continue
        rule = SH_TYPES[tag]
        value = float(r['secIndct']) if r.get('secIndct') not in ('', None, '-') and not rule.startswith('S1') else None
        if value is not None and rule.endswith('-'):
            value = -abs(value)
        start, end = [parse_day(r[k]) for k in ('unnormalStart', 'unnormalEnd')]
        excerpt = json.dumps({k: r.get(k) for k in ('secCode', 'secAbbr', 'refType', 'secIndct', 'unnormalStart', 'unnormalEnd')}, ensure_ascii=False)
        n = Notice(day, r['secCode'] + '.XSHG', rule, r['secAbbr'], start, end, value, f'sse-severe-{day}.json', excerpt)
        assert n.key() not in found or found[n.key()] == n, (day, n, found[n.key()])
        found[n.key()] = n
    return list(found.values())


def window_rows(ds):
    # Binary search on the dataset itself; never load the multi-GB bundle into memory.
    lo, hi = 0, len(ds)
    while lo < hi:
        mid = (lo + hi) // 2
        if ds[mid]['datetime'] // 1000000 < BEGIN:
            lo = mid + 1
        else:
            hi = mid
    return ds[max(0, lo - 40):]


def load_indexes(f, calendar):
    keys = {'XSHG': ('000002.XSHG', '000001.XSHG'), 'XSHE': ('399107.XSHE', '399001.XSHE')}
    out = {}
    for exchange, codes in keys.items():
        arrays = []
        for code in codes:
            a = window_rows(f[code])
            rows = {int(r['datetime'] // 1000000): r for r in a}
            assert all(d in rows for d in calendar), code
            arrays.append({d: (float(rows[d]['close']), float(rows[d]['prev_close'])) for d in calendar})
        out[exchange] = arrays
    return out


def trading_status(stock, meta, calendar, files):
    quotes, st, suspended, adjusted = files
    a = window_rows(quotes[stock]) if stock in quotes else []
    bars = {int(r['datetime'] // 1000000): r for r in a}
    flags = set(map(int, st[stock][:])) if stock in st else set()
    halts = set(map(int, suspended[stock][:])) if stock in suspended else set()
    ex = {int(r['start_date'] // 1000000) for r in adjusted[stock]} if stock in adjusted else set()
    listed = parse_day(meta['listed_date'])
    delisted = parse_day(meta['de_listed_date'])
    traded_prev = next((float(bars[d]['close']) for d in reversed(sorted(bars)) if d < BEGIN and bars[d]['volume'] > 0), None)
    history, transitions, last_st = {}, [], None
    for day in calendar:
        row = bars.get(day)
        entry = dict(day=day, status='eligible', st_flag=day in flags, st_fallback=False, suspended_flag=day in halts,
                     ex_factor=day in ex, adjusted_prev=False)
        if row is not None:
            for field in ('close', 'prev_close', 'limit_up', 'limit_down', 'volume'):
                x = float(row[field])
                entry[field] = x if math.isfinite(x) else None
            pre, up, down, close = (entry[k] for k in ('prev_close', 'limit_up', 'limit_down', 'close'))
            if pre and pre > 0 and up and up > 0:
                entry['up_pct'] = (up / pre - 1) * 100
                entry['st_fallback'] = day not in flags and (abs(up - 1.05*pre) <= .005001 and down is not None and abs(down - .95*pre) <= .005001
                                                           and abs(up - 1.10*pre) > .005001)
            if traded_prev is not None and pre and (entry['volume'] or 0) > 0 and day not in halts:
                entry['prior_trade_close'] = traded_prev
                entry['adjusted_prev'] = abs(pre - traded_prev) > .00001
            if close and (entry['volume'] or 0) > 0 and day not in halts:
                traded_prev = close
        entry['is_st'] = entry['st_flag'] or entry['st_fallback']
        if (listed and day < listed) or (delisted and day >= delisted):
            entry['status'] = 'outside_listing'
        elif day in halts or row is None or (entry.get('volume') or 0) <= 0:
            entry['status'] = 'suspended' if day in halts or row is not None else 'missing_bar'
        elif not up or up <= 0 or not down or down <= 0:
            entry['status'] = 'no_limit'
        elif not pre or pre <= 0 or not close or close <= 0:
            entry['status'] = 'bad_price'
        elif entry['is_st']:
            entry['status'] = 'ST' if day in flags else '5cm_no_ST_flag'
        elif abs(up - 1.10*pre) > .005001 or abs(down - .90*pre) > .005001:
            entry['status'] = 'other_limit'
        if entry['status'] != 'outside_listing':
            if last_st is not None and entry['is_st'] != last_st:
                transitions.append(dict(day=day, stock=stock, is_st=entry['is_st'], dated=day in flags,
                                        fallback=entry['st_fallback'], status=entry['status']))
            last_st = entry['is_st']
        history[day] = entry
    return history, transitions


@dataclass(frozen=True)
class Mode:
    label: str
    anchor: bool = False
    additive: bool = False
    wrong_index: bool = False
    rounded: bool = False
    ord_on_sev: bool = True
    gap_index: bool = False
    official_diagnostic: bool = False
    calendar_window: bool = False
    severity_only_calendar: bool = False
    keep_s1_on_numeric: bool = False


MODES = (
    Mode('pure'), Mode('anchored', anchor=True), Mode('additive', anchor=True, additive=True),
    Mode('wrong_index', anchor=True, wrong_index=True),
    Mode('severe_independent', anchor=True, ord_on_sev=False), Mode('gap_matched_index', anchor=True, gap_index=True),
    Mode('calendar_window', anchor=True, calendar_window=True),
    Mode('severe_calendar', anchor=True, severity_only_calendar=True),
    Mode('severe_calendar_separate', anchor=True, severity_only_calendar=True, ord_on_sev=False, keep_s1_on_numeric=True),
    Mode('rounded_threshold', anchor=True, rounded=True),
    Mode('revised_pure', calendar_window=True, ord_on_sev=False, keep_s1_on_numeric=True),
    Mode('revised_anchored', anchor=True, calendar_window=True, ord_on_sev=False, keep_s1_on_numeric=True),
    Mode('official_reset_diagnostic', anchor=True, official_diagnostic=True),
)


def rounded2(value):
    return float(Decimal(str(value)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))


def matrices(history, indexes):
    days = [d for d, r in history.items() if r['status'] == 'eligible']
    if not days:
        return days, {}
    stock = np.array([history[d]['close'] / history[d]['prev_close'] for d in days])
    prefix = np.r_[1., np.cumprod(stock)]
    s_end, lengths = np.arange(len(days))[:, None], np.arange(1, 31)[None, :]
    s = np.maximum(s_end + 1 - lengths, 0)
    stock_multi = prefix[1:, None]/prefix[s]
    out = {}
    for alt, idx in enumerate(indexes):
        close, prev = np.array([idx[d] for d in days]).T
        idx_multi = close[:, None]/prev[s]
        out['wrong_index' if alt else 'compound'] = (stock_multi - idx_multi) * 100
        if not alt:
            i = np.r_[1., np.cumprod(close/prev)]
            out['gap_matched_index'] = (stock_multi - i[1:, None]/i[s]) * 100
            a = np.r_[0., np.cumsum(stock - close/prev)]
            out['additive'] = (a[1:, None] - a[s]) * 100
    return days, out


def engine(days, matrix, mode, official, coverage=None, calendar=None, retain=()):
    checks, hits, resets = {}, {}, []
    if not days:
        return hits, checks, resets
    ord_floor = sev_floor = s1_floor = 0
    ord_reset = sev_reset = s1_reset = None
    a1_queue = {'+': [], '-': []}
    for t, day in enumerate(days):
        if day < SELF:
            continue
        trace = {} if day in retain else None
        matched = []
        for rule, (width, threshold) in RULES.items():
            direction = rule[-1]
            if rule.startswith('S1'):
                lo = max(s1_floor, t - 9)
                if mode.calendar_window or mode.severity_only_calendar:
                    lo = next((i for i in range(lo, t + 1) if calendar[day] - calendar[days[i]] < width), t)
                dates = [(i, s) for i, s in a1_queue[direction] if lo <= i <= t]
                trigger = len(dates) >= 4 and dates[-1][0] == t
                event = dict(start=dates[-4][1] if trigger else None, end=day, pct=None,
                             a1_days=[days[i] for i, _ in dates], count=len(dates), threshold=threshold,
                             floor=days[s1_floor], last_reset=s1_reset)
            else:
                floor = ord_floor if rule.startswith('A') else sev_floor
                n = min(width, t - floor + 1)
                if mode.calendar_window or (mode.severity_only_calendar and rule.startswith('S')):
                    while n > 1 and calendar[day] - calendar[days[t + 1 - n]] >= width:
                        n -= 1
                values = matrix[t, :n]
                cmp_threshold = abs(threshold) - (0.005 if mode.rounded else 0)
                signed = values if direction == '+' else -values
                eligible = np.flatnonzero(signed + 1e-10 >= cmp_threshold)
                trigger = len(eligible) > 0
                if trigger:
                    selected = int(eligible[0])  # shortest qualifying suffix; retain every other suffix for audit
                    if rule.startswith('A'):
                        a1_queue[direction].append((t, days[t - selected]))
                else:
                    selected = int(np.argmax(signed))
                event = dict(start=days[t - selected], end=day, pct=float(values[selected]), length=selected + 1,
                             threshold=threshold, floor=days[floor], last_reset=ord_reset if rule.startswith('A') else sev_reset)
                if trace is not None or trigger:
                    event['candidates'] = [dict(start=days[t - j], length=j + 1, pct=float(v), qualifies=bool(signed[j] + 1e-10 >= cmp_threshold)) for j, v in enumerate(values)]
            if trace is not None:
                trace[rule] = {**event, 'trigger': trigger}
            if trigger:
                matched.append(rule)
                hits[day, rule] = event
        if trace is not None:
            checks[day] = trace
        true_rows = official.get(day, ())
        official_price = [r for r in true_rows if r.rule.startswith('A1')]
        use_official = (mode.anchor and ANCHOR <= day < EVAL) or (mode.official_diagnostic and day >= EVAL)
        ord_override = use_official and (day, 'ordinary') in coverage
        sev_override = use_official and (day, 'severe') in coverage
        if ord_override:
            for d in ('+', '-'):
                if a1_queue[d] and a1_queue[d][-1][0] == t:
                    a1_queue[d].pop()
            for r in official_price:
                a1_queue[r.rule[-1]].append((t, r.start))
        ord_hit = any(r.rule.startswith('A') for r in true_rows) if ord_override else any(k.startswith('A') for k in matched)
        sev_hit = any(r.rule.startswith('S') and not r.rule.startswith('ST') for r in true_rows) if sev_override else any(k.startswith('S') for k in matched)
        if ord_hit or sev_hit:
            resets.append(dict(day=day, ordinary=ord_hit, severe=sev_hit,
                               ord_source='official' if ord_override else 'formula', sev_source='official' if sev_override else 'formula',
                               candidates=matched, official=[r.rule for r in true_rows] if use_official else []))
        if sev_hit:
            sev_floor, sev_reset = t + 1, day
            hit_rules = [r.rule for r in true_rows] if sev_override else matched
            if not mode.keep_s1_on_numeric or any(r.startswith('S1') for r in hit_rules):
                s1_floor, s1_reset = t + 1, day
                a1_queue = {'+': [], '-': []}
        if ord_hit or (sev_hit and mode.ord_on_sev):
            ord_floor, ord_reset = t + 1, day
    return hits, checks, resets


def window_math(history, index, start, end, method='compound', statuses=('eligible',)):
    if start is None or end is None or start not in history or end not in history:
        return None
    rows = [r for d, r in history.items() if start <= d <= end and r['status'] in statuses]
    if not rows or rows[0]['day'] != start or rows[-1]['day'] != end:
        return None
    r = math.prod(x['close']/x['prev_close'] for x in rows)
    i = index[end][0] / index[start][1]
    add = sum(x['close']/x['prev_close'] - index[x['day']][0]/index[x['day']][1] for x in rows)
    return dict(n=len(rows), pct=(add if method == 'additive' else r-i)*100, stock_pct=(r-1)*100,
                index_pct=(i-1)*100, simple_pct=add*100, start=start, end=end,
                skipped=[dict(day=d, status=x['status']) for d, x in history.items() if start <= d <= end and x['status'] not in statuses],
                adjusted=[x['day'] for x in rows if x['adjusted_prev'] or x['ex_factor']])


def pct_stats(errors):
    a = np.abs(errors)
    if not len(a):
        return dict(n=0, mae=None, median=None, p95=None, max=None)
    return dict(n=len(a), mae=float(np.mean(a)), median=float(np.median(a)), p95=float(np.percentile(a, 95)), max=float(np.max(a)))


def scores(tp, fn, fp):
    return dict(tp=tp, fn=fn, fp=fp, official=tp+fn, predicted=tp+fp,
                precision=tp/(tp+fp) if tp+fp else None, recall=tp/(tp+fn) if tp+fn else None,
                miss_rate=fn/(tp+fn) if tp+fn else None, false_alert_rate=fp/(tp+fp) if tp+fp else None)


def run_mode(days, calc, mode, per_stock, coverage, rank, retain=()):
    method = 'additive' if mode.additive else 'wrong_index' if mode.wrong_index else 'gap_matched_index' if mode.gap_index else 'compound'
    # Do not pass even same-day evaluation disclosures to either forward simulation.
    allowed = per_stock if mode.official_diagnostic else {d: r for d, r in per_stock.items() if d < EVAL} if mode.anchor else {}
    return engine(days, calc.get(method), mode, allowed, coverage, rank, retain)


def fmt_num(v, decimals=2):
    return '—' if v is None else f'{v:.{decimals}f}'


def cause(k, side, label, trace, comparisons, official_value, day_status, history):
    day, stock, rule = k
    evidence = []
    if day_status != 'eligible':
        return '标的当日不在模型有效池', [f'本地当日状态={day_status}']
    base = trace.get(label, {}).get(day, {}).get(rule, {})
    raw = trace.get('anchored', {}).get(day, {}).get(rule, {}) or base
    diag = trace.get('official_reset_diagnostic', {}).get(day, {}).get(rule, {})
    for other in comparisons:
        t = trace.get(other, {}).get(day, {}).get(rule, {})
        if t and base.get('trigger') != t.get('trigger'):
            evidence.append(f'{other} 触发={t["trigger"]}；起点={t.get("start")}；偏离={fmt_num(t.get("pct"), 6)}；上次重算={t.get("last_reset")}')
    cal = trace.get('calendar_window', {}).get(day, {}).get(rule, {})
    start = base.get('start')
    if side == '误报' and start and cal and not cal.get('trigger'):
        skipped = [md_day(x['day']) for x in history if start <= x['day'] <= day and x['status'] in ('suspended', 'missing_bar')]
        if skipped and sum(start <= x['day'] <= day for x in history) > RULES[rule][0]:
            return '跨停牌拼接超出市场窗口', ['跨过停牌市场日 ' + '、'.join(skipped), *evidence]
    if rule.startswith('S1') and (base.get('count', 0) < 4) and base.get('last_reset'):
        return '严重指标全清零后同向计数不足', [f'严重重算前一触发日={base["last_reset"]}；可计同向 A1={base.get("a1_days", [])}', *evidence]
    rounded = trace.get('rounded_threshold', {}).get(day, {}).get(rule, {})
    if raw and rounded and raw.get('trigger') != rounded.get('trigger') and raw.get('floor') == rounded.get('floor'):
        return '阈值精度边界', evidence
    if diag and bool(base.get('trigger')) != bool(diag.get('trigger')) and diag.get('last_reset') != base.get('last_reset'):
        return '重算状态传导', [f'自驱上次重算={base.get("last_reset")}；公告状态反事实={diag.get("last_reset")}', *evidence]
    if official_value and official_value['skipped']:
        return '停牌／非有效日窗口差异', [f'公告区间被跳过日={official_value["skipped"]}', *evidence]
    if rule.startswith(('S2', 'S3')):
        return '严重窗口触发口径差异', evidence + ['检查更短窗口提前触线、固定 10/30 日基期、以及对应规则的独立重算。']
    if side == '漏报' and official_value and base and official_value['start'] < base['floor']:
        return '公告窗口跨模型重算边界', [f'公告起点={official_value["start"]}，模型可用起点≥{base["floor"]}', *evidence]
    if side == '误报' and base and base.get('pct') is not None and abs(abs(base['pct']) - abs(base['threshold'])) < .005001:
        return '阈值精度边界', evidence
    return '待解释：公告与候选不一致', evidence


def reconcile(calendar, sources, manifest, bundle):
    universe = instruments(bundle)
    notices = {}
    parsing = defaultdict(dict)
    out_scope = []
    for (kind, day), raw in sources.items():
        if kind == 'szse':
            found, top = parse_szse(day, raw)
            parsing[day].update(szse_top_detail_rows=top, szse_target_rows=len(found))
        elif kind == 'sse':
            found, headers = parse_sse(day, raw)
            parsing[day].update(sse_target_rows=len(found), sse_daily_severe_headings=headers)
        else:
            found = parse_sse_severe(day, raw)
            parsing[day].update(sse_api_total_rows=len(raw), sse_api_severe_A_rows=len(found),
                                sse_api_types=dict(Counter(row['refType'] for row in raw)))
        for n in found:
            assert n.key() not in notices, n
            assert n.end in (None, day) and (n.start is None or n.start <= day), n
            notices[n.key()] = n
    for (kind, day), rows in sources.items():
        if kind != 'sse-severe' or ('sse', day) not in sources:
            continue
        keys = {(r['secCode']+'.XSHG', 'A1+' if r['refType']=='1' else 'A1-', int(r['abnormalStart']), int(r['abnormalEnd']), float(r['secValue']))
                for r in rows if r['secType']=='A' and r['refType'] in ('1','2')}
        daily = {(r.stock,r.rule,r.start,r.end,r.pct) for r in notices.values() if r.day==day and r.stock.endswith('.XSHG') and r.rule.startswith('A1')}
        assert keys == daily, (day, '沪市日报与结构化 API A1 对账不符', keys-daily, daily-keys)
        parsing[day]['sse_A1_cross_check_rows'] = len(keys)
    by_stock = defaultdict(list)
    for n in notices.values():
        if n.stock in universe:
            by_stock[n.stock].append(n)
        else:
            out_scope.append(dict(notice=asdict(n), reason='标的不在本地主板 CS 元数据范围'))
    rank = {d: i for i, d in enumerate(calendar)}
    targets = [d for d in calendar if d >= EVAL]
    cover_keys = {(exchange, day, level) for ex, exchange, level in (('sse', 'XSHG', 'ordinary'), ('sse-severe', 'XSHG', 'severe'),
                 ('szse', 'XSHE', 'ordinary'), ('szse', 'XSHE', 'severe')) for k, day in sources if k == ex}
    status_counts, eligible_universe, transitions = defaultdict(Counter), set(), []
    boundary_examples, official_rows, side_rows = defaultdict(list), [], []
    official_map, predicted, audits, official_calc = {}, defaultdict(dict), {}, {}
    selection, matched_math, prewarm_prediction, rounding_examples = [], [], [], []
    audited_modes = ('pure', 'anchored', 'revised_pure', 'revised_anchored')
    with ExitStack() as stack:
        open_h5 = lambda name: stack.enter_context(h5py.File(bundle / (name + '.h5'), 'r'))
        files = [open_h5(n) for n in ('stocks', 'st_stock_days', 'suspended_days', 'ex_cum_factor')]
        indexes = load_indexes(open_h5('indexes'), calendar)
        for stock, meta in sorted(universe.items()):
            ex = meta['exchange']
            market_idx = indexes[ex]
            history, switches = trading_status(stock, meta, calendar, files)
            transitions.extend(switches)
            coverage = {(d, lv) for e, d, lv in cover_keys if e == ex}
            per_stock = defaultdict(list)
            official_eval = {}
            for n in by_stock[stock]:
                x = history[n.day]
                st_name = bool(re.match(r'(?i)^(?:S\*?ST|\*?ST)', n.name))
                reason = '公告证券为 ST' if st_name or n.rule.startswith('ST') else '本地历史 ST' if x['is_st'] else None
                if reason:
                    out_scope.append(dict(notice=asdict(n), reason=reason, local=x))
                    continue
                # Keep official price anomalies even if the bundle says missing/no-limit, so they can be audited as misses.
                official_rows.append(asdict(n))
                if n.rule not in RULES:
                    side_rows.append(asdict(n))
                if n.day >= EVAL and n.rule in RULES:
                    official_map[n.key()] = n
                    official_eval[n.day, n.rule] = n
                per_stock[n.day].append(n)
                if n.pct is not None and abs(n.pct) == 20:
                    check = window_math(history, market_idx[0], n.start, n.end)
                    rounding_examples.append(dict(notice=asdict(n), calculation=check))
            for d in targets:
                x = history[d]
                status_counts[d, ex][x['status']] += 1
                if x['is_st'] and x['status'] != 'outside_listing':
                    status_counts[d, ex]['dated_ST' if x['st_flag'] else 'fallback_ST'] += 1
                    if x.get('up_pct') is not None and abs(x['up_pct'] - 10) < 0.6:
                        status_counts[d, ex]['ST_limit_near_10'] += 1
                if x['status'] == 'eligible':
                    eligible_universe.add(stock)
                    if x['ex_factor'] or x['adjusted_prev']:
                        status_counts[d, ex]['eligible_adjustment'] += 1
                for k in ('no_limit', '5cm_no_ST_flag', 'other_limit', 'suspended', 'missing_bar', 'adjustment'):
                    hit = x['status'] == k if k != 'adjustment' else x['status'] == 'eligible' and (x['adjusted_prev'] or x['ex_factor'])
                    if hit and (len(boundary_examples[k]) < 8 or k == '5cm_no_ST_flag'):
                        boundary_examples[k].append(dict(stock=stock, name=meta['symbol'], **x))
            days, calc = matrices(history, market_idx)
            if not any(d >= EVAL for d in days) and not official_eval:
                continue
            per_mode, traces, states = {}, {}, {}
            for mode in MODES:
                hs, _, _ = run_mode(days, calc, mode, per_stock, coverage, rank)
                if mode.label in audited_modes:
                    prewarm_prediction.extend(dict(mode=mode.label, key=(d, stock, r), **e) for (d,r),e in sorted(hs.items())
                                              if ANCHOR <= d < EVAL and r.startswith('S'))
                per_mode[mode.label] = {(d, r): e for (d, r), e in hs.items() if d >= EVAL}
                predicted[mode.label].update({(d, stock, r): e for (d, r), e in per_mode[mode.label].items()})
            all_keys = set(official_eval).union(*(v.keys() for v in per_mode.values()))
            if not all_keys:
                continue
            main_keys = set(official_eval).union(*(per_mode[m].keys() for m in audited_modes))
            diff_days = {d for d, r in main_keys if any(((d, r) in per_mode[m]) != ((d, r) in official_eval) for m in audited_modes)}
            for mode in MODES:
                if diff_days:
                    retain = {d for d in calendar if min(rank[x] for x in diff_days) - 32 <= rank[d] <= max(rank[x] for x in diff_days)}
                    _, traces[mode.label], states[mode.label] = run_mode(days, calc, mode, per_stock, coverage, rank, retain if mode.label in audited_modes else diff_days)
            for d, r in all_keys:
                k = d, stock, r
                n = official_eval.get((d, r))
                if n and n.pct is not None:
                    w = window_math(history, market_idx[0], n.start, n.end)
                    wa = window_math(history, market_idx[1], n.start, n.end)
                    official_calc[k] = dict(compound=w, wrong_index=wa)
                    long_values = []
                    if w and d in days and r.startswith(('A1', 'S2', 'S3')):
                        pos = days.index(d)
                        for j in range(min(RULES[r][0], pos+1)):
                            val = float(calc['compound'][pos, j])
                            if (val if r.endswith('+') else -val) + 1e-10 >= abs(RULES[r][1]):
                                long_values.append(dict(start=days[pos-j], length=j+1, pct=val))
                    selection.append(dict(key=k, start=n.start, candidates_no_reset=long_values,
                                          selected=per_mode['anchored'].get((d, r), {}).get('start'),
                                          candidates_anchored=per_mode['anchored'].get((d, r), {}).get('candidates', [])))
                if (d, r) not in main_keys:
                    continue
                benchmark_case = (stock, d) in (('002724.XSHE', END), ('603703.XSHG', END), ('605598.XSHG', END),
                                                  ('600825.XSHG', 20261008), ('600825.XSHG', 20261009), ('603278.XSHG', END))
                if d not in diff_days and not benchmark_case:
                    continue
                context = []
                for dd in calendar[max(0, rank[d]-32):rank[d]+1]:
                    z = history[dd]
                    v, p = market_idx[0][dd]
                    ctx = dict(**z, index_close=v, index_prev_close=p, index_return_pct=(v/p-1)*100,
                               official=[asdict(x) for x in per_stock.get(dd, [])])
                    if z.get('close') and z.get('prev_close'):
                        ctx['stock_return_pct'] = (z['close']/z['prev_close']-1)*100
                    context.append(ctx)
                w = official_calc.get(k, {}).get('compound')
                audit = dict(key=k, name=n.name if n else meta['symbol'], age_days=rank[d], notice=asdict(n) if n else None,
                             official_window=w, day_status=history[d]['status'], history=context,
                             modes={mode.label: (traces.get(mode.label, {}).get(d, {}).get(r) or per_mode[mode.label].get((d, r))) for mode in MODES},
                             daily_states={mode.label: {dd: v[r] for dd, v in traces.get(mode.label, {}).items() if dd <= d}
                                           for mode in MODES if mode.label in audited_modes},
                             resets={m: [x for x in rset if context[0]['day'] <= x['day'] <= d] for m, rset in states.items()})
                audits[k] = audit
    print(f'合格股票 {len(eligible_universe)}，评估目标公告 {len(official_map)}，开始对账汇总', flush=True)

    def market(k):
        return k[1].split('.')[1]

    def covered(k):
        return (market(k), k[0], 'ordinary' if k[2].startswith('A') else 'severe') in cover_keys

    official_keys = set(official_map)
    returns = {}
    for mode in MODES:
        label = mode.label
        p = predicted[label]
        pk = set(p)
        hit = official_keys & pk
        missing, false = official_keys - pk, {k for k in pk - official_keys if covered(k)}
        unknown = pk - official_keys - false
        def part(predicate):
            return scores(*(sum(predicate(k) for k in data) for data in (hit, missing, false)))
        if label in audited_modes:
            for side, group in (('漏报', missing), ('误报', false), ('未核验', unknown)):
                for k in sorted(group):
                    a = audits[k]
                    trace = {m: {k[0]: {k[2]: v}} for m, v in a['modes'].items() if v}
                    root, evidence = cause(k, side, label, trace, ('rounded_threshold','official_reset_diagnostic','calendar_window','gap_matched_index','severe_independent','severe_calendar','severe_calendar_separate','revised_anchored'), a['official_window'], a['day_status'], a['history'])
                    a.setdefault('discrepancies', {})[label] = dict(side=side, cause=root if side != '未核验' else '缺官方覆盖', evidence=evidence)
        errors = []
        for k in sorted(hit):
            n, e = official_map[k], p[k]
            if n.pct is not None and e['pct'] is not None:
                errors.append(dict(key=k, official=n.pct, formula=e['pct'], error=e['pct']-n.pct,
                                   official_start=n.start, formula_start=e['start'], rounded_match=rounded2(e['pct']) == n.pct))
        returns[label] = dict(settings=asdict(mode), total=part(lambda k: True), by_rule={r: part(lambda k: k[2] == r) for r in RULES},
                              by_exchange={ex: part(lambda k: market(k) == ex) for ex in indexes},
                              daily=[dict(day=d, **part(lambda k: k[0] == d), unknown=sum(k[0] == d for k in unknown)) for d in targets],
                              matched=[list(k) for k in sorted(hit)], missed=[list(k) for k in sorted(missing)], false=[list(k) for k in sorted(false)],
                              unknown=[list(k) for k in sorted(unknown)], deviations=errors, error_stats=pct_stats([e['error'] for e in errors]),
                              printed_matches=sum(e['rounded_match'] for e in errors), predictions=[dict(key=k, **e) for k, e in sorted(p.items())])
    for k, a in sorted(official_calc.items()):
        if a['compound'] is None or a['wrong_index'] is None:
            continue
        n = official_map[k]
        matched_math.append(dict(key=k, official=n.pct, compound=a['compound']['pct'], additive=a['compound']['simple_pct'],
                                 wrong_index=a['wrong_index']['pct'], official_window=a['compound']))
    fixed_stats = {m: pct_stats([e[m] - e['official'] for e in matched_math]) for m in ('compound','additive','wrong_index')}
    return dict(generated_utc=datetime.now(timezone.utc).isoformat(), evaluation_days=targets, calendar=calendar,
                source_manifest=manifest, parsing=parsing, universe_size=len(universe), eligible_universe=len(eligible_universe),
                eligibility=[dict(day=d, exchange=ex, **c) for (d, ex), c in sorted(status_counts.items())],
                st_transitions=transitions, boundary_examples=boundary_examples, official_out_of_scope=out_scope,
                threshold_examples=rounding_examples, prewarm_severe_predictions=prewarm_prediction,
                official_notices=sorted(official_rows, key=lambda x: (x['day'], x['stock'], x['rule'])), side_notices=side_rows,
                runs=returns, fixed_window_errors=fixed_stats, fixed_window=matched_math, window_selection=selection,
                audits=[a for _, a in sorted(audits.items())])


MODE_CN = {
    'pure': '纯公式自驱', 'anchored': '预热锚定', 'additive': '日偏离简单累加', 'wrong_index': '上证综指 / 深证成指',
    'rounded_threshold': '先舍入至两位再判阈值', 'severe_independent': '严重触发不清普通',
    'gap_matched_index': '指数也只乘个股有效日', 'calendar_window': '普通和严重均按市场日限窗',
    'severe_calendar': '仅严重按市场日限窗', 'severe_calendar_separate': '严重按市场日；数值严重不清 S1 或普通',
    'official_reset_diagnostic': '评估期公告逐日重算（反事实）',
    'revised_pure': '实证修订 · 纯公式', 'revised_anchored': '实证修订 · 预热锚定',
}
RULE_CN = {'A1+':'3 日内 +20%', 'A1-':'3 日内 −20%', 'S1+':'10 日 4 次同向上涨', 'S1-':'10 日 4 次同向下跌',
           'S2+':'10 日内 +100%', 'S2-':'10 日内 −50%', 'S3+':'30 日内 +200%', 'S3-':'30 日内 −70%'}
STATUS_CN = {'eligible':'有效', 'suspended':'停牌／零量', 'missing_bar':'无行情', 'no_limit':'不限幅',
             'ST':'历史 ST', '5cm_no_ST_flag':'疑似 5cm', 'other_limit':'非 10cm',
             'outside_listing':'未上市／已退出', 'bad_price':'无有效价'}
CHART_FILES = ('01_daily_reconciliation', '02_deviation_precision', '03_official_vs_formula_cases', '04_discrepancy_breakdown')
SSE_RULES = 'https://www.sse.com.cn/lawandrules/sselawsrules2025/stocks/exchange/c/c_20260424_10816482.shtml'
SZSE_RULES = 'https://www.szse.cn/lawrules/rule/trade/current/t20260424_620190.html'

CSS = '''
/* Research brief: white paper, one-column narrative, tabular audit annex. */
:root{--bg:#f1f4f6;--paper:#fff;--ink:#182637;--muted:#495b6d;--accent:#174e85;--hair:#cbd6df;--wash:#f3f7fb;
--s1:#257de0;--s2:#f47230;--s3:#00b894;--display:"Songti SC",serif;--body:"PingFang SC","Hiragino Sans GB",sans-serif;--data:"SF Mono",Menlo,monospace;color-scheme:light}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.6 var(--body);font-variant-numeric:tabular-nums}
main{max-width:1120px;margin:32px auto;padding-left:max(16px,env(safe-area-inset-left,0px));padding-right:max(16px,env(safe-area-inset-right,0px))}
section.page,.sheet{background:var(--paper);padding:34px 42px;margin:0 0 22px;min-width:0} section.page{border-top:3px solid var(--accent)}
.eyebrow,.folio{color:var(--accent);font:700 12px/1.6 var(--data);letter-spacing:.1em}
h1,h2{font-family:var(--display);line-height:1.15;margin:10px 0 14px;text-wrap:balance}h1{font-size:46px}h2{font-size:34px}h3{font-size:17px;margin:16px 0 7px}p{margin:6px 0 11px}p,li{max-width:75em}ul{padding-left:1.3em}
a{color:var(--accent);text-underline-offset:2px}small,.muted,figcaption{color:var(--muted)}
.kpis{display:grid;grid-template-columns:repeat(4,1fr);gap:14px;border-block:1px solid var(--hair);margin:20px 0;padding:12px 0}.kpis div{min-width:0}.kpis b{display:block;font:700 30px/1.2 var(--data);margin:3px 0}.callout{padding:10px 14px;background:var(--wash);border-left:3px solid var(--accent);margin:12px 0}
figcaption{font-size:.86em;margin:7px 0 0}figure{margin:8px 0 12px}figure img{width:100%;object-fit:contain;display:block}svg{display:block;width:100%;height:auto;overflow:visible}svg text{font:13px var(--body);fill:var(--muted)}svg .grid{stroke:var(--hair);stroke-width:1}svg .reference{stroke:var(--muted);stroke-dasharray:5 4;stroke-width:1.4}
.legend{display:flex;gap:14px;flex-wrap:wrap;font-size:.88em;color:var(--muted);margin:4px 0 5px}.legend i{display:inline-block;width:16px;height:9px;background:var(--c);margin-right:4px}.legend .dash{background:transparent;border-top:2px dashed var(--c)}
.table-wrap{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:.9em}td,th{padding:5px 8px;border-bottom:1px solid var(--hair);text-align:left;vertical-align:top}th{background:var(--wash);white-space:nowrap}tr{break-inside:avoid}.compact td,.compact th{padding:3px 5px}
pre{white-space:pre-wrap;overflow-wrap:anywhere;margin:6px 0;padding:8px 11px;background:var(--wash);border:1px solid var(--hair);color:var(--ink);font:12px/1.48 var(--data),var(--body)}
.case{border-top:1px solid var(--hair);padding:8px 0;break-inside:avoid}.casegrid{display:grid;grid-template-columns:minmax(0,1.35fr) minmax(0,1fr);gap:15px}.casegrid>div{min-width:0}
.chartgrid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:18px}.chartgrid>div{min-width:0}.folio{border-bottom:1px solid var(--hair);padding-bottom:5px}.small{font-size:.85em}
.evidence li{break-inside:avoid}.chart-source{font-size:.8em}.sheet{margin:0}.sheet h1{font-size:35px}.sheet h2{font-size:24px}.sheet h3{margin-top:9px}.sheet svg{margin-bottom:4px}
@media(max-width:650px){main{margin:0}.kpis,.chartgrid,.casegrid{grid-template-columns:1fr 1fr}.casegrid,.chartgrid{grid-template-columns:1fr}section.page,.sheet{padding:22px 16px}h1{font-size:34px}}
@page{size:A4;margin:13mm 13mm 14mm}
@media print{html,body{background:var(--paper);print-color-adjust:exact;-webkit-print-color-adjust:exact}body{font-size:11px}main{max-width:none;margin:0;padding:0}section.page{padding:0;margin:0;border-top:0}section.page+section.page{break-before:page}h1{font-size:38px}h2{font-size:26px}h3{font-size:13px}h1,h2,h3{break-after:avoid}figure{break-inside:avoid}figure img{max-height:217mm}pre{font-size:9px}thead{display:table-header-group}.chart-source{display:none}.audit .compact td,.audit .compact th{padding-block:2px;line-height:1.28}.audit .evidence{columns:2;column-gap:22px;margin-block:4px}.audit .evidence li{margin-bottom:2px}.audit p{margin-bottom:7px}}
'''


def esc(x):
    return html.escape(str(x), quote=True)


def pct(x):
    return '—' if x is None else f'{x:.2%}'


def md_day(day):
    return iso(day)[5:] if day else '—'


def table(headers, rows, compact=False):
    cells = lambda xs, tag: ''.join(f'<{tag}>{esc(x)}</{tag}>' for x in xs)
    cls = ' class="compact"' if compact else ''
    return f'<div class="table-wrap"><table{cls}><thead><tr>{cells(headers,"th")}</tr></thead><tbody>' + ''.join('<tr>' + cells(r,'td') + '</tr>' for r in rows) + '</tbody></table></div>'


def markdown_table(headers, rows):
    line = lambda xs: '| ' + ' | '.join(str(x).replace('|','\\|').replace('\n',' ') for x in xs) + ' |\n'
    return line(headers) + line(['---']*len(headers)) + ''.join(line(r) for r in rows)


def document(title, body, screenshot=False):
    return ('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">'
            f'<title>{esc(title)}</title><style>{CSS}</style></head><body>' + (body if screenshot else '<main>'+body+'</main>') + '</body></html>')


def legend(entries):
    return '<div class="legend">' + ''.join(f'<span><i {"class=\"dash\"" if dashed else ""} style="--c:var(--{color})"></i>{esc(name)}</span>'
                                              for name, color, dashed in entries) + '</div>'


def svg_text(x, y, value, anchor='start'):
    return f'<text x="{x:.2f}" y="{y:.2f}" text-anchor="{anchor}">{esc(value)}</text>'


def svg_plot(labels, series, ticks, height=220, width=990, bars=False, unit=''):
    left, right, top, lower = 63, width - 21, 18, height - 28
    ys = lambda v: lower - (lower-top)*(v-ticks[0])/(ticks[-1]-ticks[0])
    step = (right-left)/max(1,len(labels))
    xs = lambda i: left + step*(i+.5)
    s = [f'<svg role="img" aria-label="{esc(unit)}" viewBox="0 0 {width} {height}">']
    for v in ticks:
        y=ys(v)
        s.append(f'<line class="grid" x1="{left}" x2="{right}" y1="{y:.2f}" y2="{y:.2f}"/>')
        s.append(svg_text(left-7,y+4,f'{v:g}{unit}','end'))
    for i, label in enumerate(labels):
        s.append(svg_text(xs(i),height-6,label,'middle'))
    for j,(name, vals, color, dashed) in enumerate(series):
        if bars:
            w = min(19,step/(len(series)+1)-1)
            for i,v in enumerate(vals):
                if v is None or not v:
                    continue
                x = xs(i) + (j-(len(series)-1)/2)*(w+2) - w/2
                y = ys(v)
                s.append(f'<rect x="{x:.2f}" y="{y:.2f}" width="{w:.2f}" height="{lower-y:.2f}" rx="3" fill="var(--{color})"><title>{esc(labels[i])} · {esc(name)} {v:g}{unit}</title></rect>')
        else:
            segment = []
            def flush():
                if segment:
                    p = ' '.join(f'{x:.2f},{y:.2f}' for x,y in segment)
                    s.append(f'<polyline points="{p}" fill="none" stroke="var(--{color})" stroke-width="2" '+('stroke-dasharray="6 4"' if dashed else '')+'/>')
                    segment.clear()
            for i,v in enumerate(vals):
                if v is None:
                    flush()
                else:
                    segment.append((xs(i),ys(v)))
            flush()
            for i,v in enumerate(vals):
                if v is not None:
                    s.append(f'<circle cx="{xs(i):.2f}" cy="{ys(v):.2f}" r="4.3" fill="var(--{color})" stroke="var(--paper)" stroke-width="1.4"><title>{esc(labels[i])} · {esc(name)} {v:.4g}{unit}</title></circle>')
    return ''.join(s) + '</svg>'


def scatter(rows, residual=False):
    W,H,L,R,T,B=490,258,70,472,18,216
    if residual:
        values=[x['error'] for x in rows]
        v=max(.005, max((abs(v) for v in values),default=0))
        # Keep the 0.005 pp rounding reference visible even if a wider error exists.
        lim=math.ceil(v*200)/200
        ticks=[-lim,-lim/2,0,lim/2,lim]
        xp=lambda i,r:L+(R-L)*(i+.5)/max(1,len(rows))
        yp=lambda i,r:r['error']
        xlab='匹配事件（按日期、代码排序）'
    else:
        values=[r[k] for r in rows for k in ('official','formula')]
        lo=min(-20,math.floor(min(values,default=0)/25)*25)
        hi=max(25,math.ceil(max(values,default=0)/25)*25)
        tick_step=50 if hi-lo>125 else 25
        ticks=list(range(lo,hi+1,tick_step))
        if ticks[-1] != hi: ticks.append(hi)
        xp=lambda i,r:L+(R-L)*(r['official']-ticks[0])/(ticks[-1]-ticks[0])
        yp=lambda i,r:r['formula']
        xlab='官方公布偏离值（%）'
    yy=lambda x:B-(B-T)*(x-ticks[0])/(ticks[-1]-ticks[0])
    s=[f'<svg role="img" aria-label="{esc(xlab)}" viewBox="0 0 {W} {H}">']
    for v in ticks:
        y=yy(v)
        s.append(f'<line class="grid" x1="{L}" x2="{R}" y1="{y}" y2="{y}"/>'+svg_text(L-9,y+4,fmt_num(v,4 if residual else 0),'end'))
        if not residual:
            x=xp(0,{'official':v})
            s.append(svg_text(x,B+19,fmt_num(v,0),'middle'))
    if residual:
        for v in (-.005, 0, .005):
            s.append(f'<line class="reference" x1="{L}" x2="{R}" y1="{yy(v)}" y2="{yy(v)}"/>')
    else:
        s.append(f'<line class="reference" x1="{L}" x2="{R}" y1="{B}" y2="{T}"/>')
    for i,r in enumerate(rows):
        d,stock,rule=r['key']
        s.append(f'<circle cx="{xp(i,r):.3f}" cy="{yy(yp(i,r)):.3f}" r="3.6" fill="var(--s1)" fill-opacity=".77" stroke="var(--paper)" stroke-width=".6"><title>{iso(d)} {stock} {rule}：官方 {r["official"]:.2f}；公式 {r["formula"]:.6f}；残差 {r["error"]:+.6f} pp</title></circle>')
    return ''.join(s)+svg_text((L+R)/2,H-4,xlab,'middle')+'</svg>'


def delta_rows(a):
    out=[]
    running_stock=1.
    start=(a.get('notice') or {}).get('start') or (a['modes']['anchored'] or {}).get('start') or a['key'][0]
    idx_prev=None
    for h in a['history']:
        if h['day']<start:
            continue
        if idx_prev is None:
            idx_prev=h['index_prev_close']
        if h['status']=='eligible':
            running_stock *= h['close'] / h['prev_close']
            out.append((h['day'], (running_stock-1)*100, (h['index_close']/idx_prev-1)*100,
                        (running_stock-h['index_close']/idx_prev)*100))
    return out


def chart_content(r):
    main=r['runs']['anchored']
    daily=main['daily']
    labels=[md_day(x['day']) for x in daily]
    n=max((max(x['tp'],x['fn'],x['fp']) for x in daily),default=0)
    unit=max(1,math.ceil(n/4))
    series=[(cn,[x[m] for x in daily],c,False) for cn,m,c in [('命中','tp','s1'),('漏报','fn','s2'),('误报','fp','s3')]]
    a=legend([(name,c,d) for name,_,c,d in series])+svg_plot(labels,series,list(range(0,unit*4+1,unit)),bars=True,height=225,unit='')
    pr=[(cn,[None if x[k] is None else x[k]*100 for x in daily],c,ds) for cn,k,c,ds in [('精确率','precision','s1',False),('召回率','recall','s2',True)]]
    a+=legend([(name,c,d) for name,_,c,d in pr])+svg_plot(labels,pr,[0,25,50,75,100],height=158,unit='%')
    a+='<p class="small muted">预热锚定模式｜逐日按日期 × 代码 × 规则方向计数；分母为零时不画点。数值详见报告逐日表。</p>'
    stats=r['fixed_window_errors']; dev=main['deviations']
    b='<div class="chartgrid"><div><h3>公式偏离值（%） · 与官方公布值比较</h3>'+scatter(dev)+'</div><div><h3>残差（pp） · 公式减公告</h3>'+scatter(dev,True)+'</div></div>'
    vals=[stats[k]['mae'] or 0 for k in ('compound','additive','wrong_index')]
    upper=max(.01,math.ceil(max(vals)*4)/4)
    b+='<h3>固定公告窗口：平均绝对误差（pp）</h3>'
    for label,k,v in zip(('复利 × A 指','简单累加 × A 指','复利 × 非 A 指'),('compound','additive','wrong_index'),vals):
        b+=f'<div style="display:grid;grid-template-columns:167px 1fr 100px;gap:8px;align-items:center;margin:6px 0"><span>{label}</span><div style="height:12px;background:var(--wash)"><div style="height:12px;border-radius:0 4px 4px 0;width:{100*v/upper:.6f}%;background:var(--s1)" title="{v:.6f} pp"></div></div><strong>{v:.6f}</strong></div>'
    b+=f'<p class="small muted">同公告窗口 {stats["compound"]["n"]} 条；残差对应独立触发且同时有数值的 {len(dev)} 条；虚线为 ±0.005 pp（及零线）。</p>'
    wanted=[('002724.XSHE','S2+'),('603703.XSHG','A1+'),('605598.XSHG','A1+')]
    cases={tuple(a['key']):a for a in r['audits']}
    c=''
    for stock,rule in wanted:
        au=cases.get((END,stock,rule))
        if not au or not au['notice']:
            c+=f'<div class="case">{esc(stock)} · 未取得可核验公告，不代填。</div>'
            continue
        n=au['notice']; e=au['modes']['anchored']; w=au['official_window']; history=delta_rows(au)
        exact=fmt_num(w['pct'],6) if w else '—'
        c+=f'<div class="case"><h3>{esc(stock[:6])} · {esc(n["name"])} <span class="muted">{rule} / {RULE_CN[rule]}</span></h3><pre>{esc(n["excerpt"])}</pre>'
        c+=f'<p>官方 <b>{fmt_num(n["pct"])}%</b> ／同公告区间复利 <b>{exact}%</b> ／自驱选窗 {md_day(e.get("start") if e else None)}–{md_day(END)}、{fmt_num(e.get("pct") if e else None,6)}%。原始文件：{esc(n["source"])}</p>'
        if rule=='S2+' and history:
            p=[(name,[x[j] for x in history],color,dashed) for j,name,color,dashed in [(1,'个股区间复利','s1',False),(2,'A 指区间涨幅','s2',True),(3,'偏离值','s3',False)]]
            c+=legend([(name,color,dashed) for name,_,color,dashed in p])+svg_plot([md_day(x[0]) for x in history],p,[-25,0,25,50,75,100,125],height=165,unit='%')
        if e and e.get('candidates'):
            c+='<p class="small muted">候选窗口：'+esc('；'.join(f'{x["length"]} 日 {x["pct"]:.4f}%'+(' 达标' if x['qualifies'] else '') for x in e['candidates'] if rule=='A1+'))+'</p>' if rule=='A1+' else ''
        c+='</div>'
    ca=Counter(a['discrepancies']['anchored']['cause'] for a in r['audits'] if 'anchored' in a.get('discrepancies', {}))
    da=[]
    for key,n in ca.most_common():
        parts=Counter(a['discrepancies']['anchored']['side'] for a in r['audits'] if a.get('discrepancies',{}).get('anchored',{}).get('cause')==key)
        da.append((key,parts['漏报'],parts['误报'],parts['未核验'],n))
    if not da:
        da=[(rule,0,0,0,0) for rule in RULES]
    d='<p class="muted">预热锚定模式｜按事件归因，每条只计入一个主类别；反事实证据另列。</p>'
    cap=max(1,max(x[-1] for x in da))
    for label,fn,fp,unknown,num in da:
        d+=f'<div style="display:grid;grid-template-columns:290px 1fr 140px;gap:10px;align-items:center;margin:7px 0"><span>{esc(label)}</span><div style="height:12px;background:var(--wash)"><div style="height:12px;border-radius:0 4px 4px 0;width:{num/cap:.5%};background:var(--s1)"></div></div><b>{num} 条</b></div>'
    d+=table(('归因','漏报','误报','未核验'),[x[:4] for x in da],True)
    examples=[a for a in r['audits'] if a['key'][1]=='600825.XSHG' and a.get('discrepancies')]
    if examples:
        d+='<h3>新华传媒 · 同一条重算链</h3>'+table(('日期','规则','公告','锚定公式','锚定结果'),[(md_day(x['key'][0]),x['key'][2],fmt_num((x['notice'] or {}).get('pct')) if x['notice'] else '无',fmt_num((x['modes']['anchored'] or {}).get('pct'),5),x['discrepancies'].get('anchored',{}).get('side','命中' if x['notice'] else '未触发')) for x in examples],True)
    return [a,b,c,d]


AUDIT_MODES = ('pure','anchored','revised_pure','revised_anchored')


def deviation_table(r):
    rows=[]
    for k,z in [('触发 · 纯公式',r['runs']['pure']['error_stats']),('触发 · 预热锚定',r['runs']['anchored']['error_stats']),
                ('触发 · 修订锚定',r['runs']['revised_anchored']['error_stats'])]+[(name,r['fixed_window_errors'][k]) for k,name in
                [('compound','固定期 · 复利/A 指'),('additive','固定期 · 累加/A 指'),('wrong_index','固定期 · 复利/非 A 指')]]:
        rows.append((k,z['n'],*(fmt_num(z[m],6) for m in ('mae','median','p95','max'))))
    return ('计算样本','条数','MAE（pp）','中位绝差','P95 绝差','最大绝差'),rows


def overview_rows(r, modes):
    rows=[]
    for k in modes:
        v=r['runs'][k]['total']
        rows.append((MODE_CN[k],v['official'],v['predicted'],v['tp'],v['fn'],v['fp'],pct(v['precision']),pct(v['recall'])))
    return ('模式','公告','公式','命中','漏报','误报','精确率','召回率'), rows


def rule_summary(r):
    return ('规则','阈值','官方·沪','官方·深','原锚命中','漏报','误报','修订锚命中'),[
        (rule,RULE_CN[rule],*[sum(n['day']>=EVAL and n['rule']==rule and n['stock'].endswith(ex) for n in r['official_notices']) for ex in ('XSHG','XSHE')],
         *[r['runs']['anchored']['by_rule'][rule][key] for key in ('tp','fn','fp')],r['runs']['revised_anchored']['by_rule'][rule]['tp']) for rule in RULES]


def daily_summary(r):
    return ('日期','有效股票','沪日/深日/沪严','官方','命中','漏报','误报','精确率','召回率'),[
        (md_day(v['day']),sum(s.get('eligible',0) for s in r['eligibility'] if s['day']==v['day']),
         '/'.join('✓' if any(x['day']==v['day'] and x['kind']==k and x['ok'] for x in r['source_manifest']) else '缺' for k in ('sse','szse','sse-severe')),
         v['official'],v['tp'],v['fn'],v['fp'],pct(v['precision']),pct(v['recall'])) for v in r['runs']['anchored']['daily']]


def event_value(v):
    if not v:
        return '—'
    if 'count' in v:
        return f'{v["count"]} 次' + (' ✓' if v.get('trigger') else '')
    return f'{fmt_num(v.get("pct"),4)}' + (' ✓' if v.get('trigger') else '')


def audit_fields(a):
    day, code, rule=a['key']; n=a['notice']; w=a['official_window']
    capable=[]
    for mode in AUDIT_MODES:
        e=a['modes'].get(mode)
        status=a.get('discrepancies',{}).get(mode,{}).get('side','命中' if n else '未触发')
        row=(MODE_CN[mode],status,md_day(e.get('start') if e else None),
             f'{e["count"]} 次' if e and 'count' in e else fmt_num(e.get('pct') if e else None,6),
             md_day(e.get('floor') if e else None),md_day(e.get('last_reset') if e else None))
        capable.append(row)
    states=a['daily_states']
    starts=[d for d in [*(v.get('start') for v in a['modes'].values() if v), n.get('start') if n else None] if d is not None]
    floor=min(starts,default=day)
    if rule.startswith('S1'):
        floor=min(floor, *(n.get('start') for h in a['history'] for n in h['official'] if n['rule']=='A1+' and n['start'] and n['day']>=20260921), day)
    h=a['history']; i=next((i for i,z in enumerate(h) if z['day']>=floor),0)
    rows=[]
    for z in h[max(0, min(i-2,len(h)-6)):]:
        d=z['day']
        timed=[states.get(m,{}).get(d) or states.get(m,{}).get(str(d)) for m in ('pure','anchored','revised_anchored')]
        rows.append((md_day(d),STATUS_CN.get(z['status'],z['status']),fmt_num(z.get('prev_close'))+' → '+fmt_num(z.get('close')),
                     fmt_num(z.get('stock_return_pct'),4),fmt_num(z['index_return_pct'],4),*(event_value(v) for v in timed),
                     ' / '.join(n['rule']+(' '+fmt_num(n['pct']) if n['pct'] is not None else '') for n in z['official']) or '—'))
    if n and n['pct'] is not None and w:
        headline=f'公告 {n["pct"]:.2f}%（{md_day(n["start"])} 至 {md_day(n["end"])}）；同公告区间计算 {w["pct"]:.6f}%；残差 {w["pct"]-n["pct"]:+.6f} pp。'
    elif n and rule.startswith('S1'):
        headline=f'公告为 4 次同向异动，期间 {md_day(n["start"])} 至 {md_day(n["end"])}。S1 不与偏离值阈值混算。'
    elif not n:
        headline='同日同规则的官方名单无此证券，公告偏离值无可比项。下表保留公式候选，不以 0 代填。'
    else:
        headline='没有可比较的官方区间偏离值。'
    return headline, capable, rows


def audit_section(a, j):
    day, code, rule=a['key']; n=a['notice']
    headline, capable, rows=audit_fields(a)
    causes=[]
    for mode,z in a['discrepancies'].items():
        causes.append(f'{MODE_CN[mode]}：{z["side"]} · {z["cause"]}')
    evidence=list(dict.fromkeys(e for z in a['discrepancies'].values() for e in z['evidence']))
    alt=a['modes'].get('revised_anchored') or {}
    info=''
    if alt.get('a1_days'):
        info='<p>修订版同向 A1 计数日期：'+esc('、'.join(md_day(d) for d in alt['a1_days']))+'。</p>'
    lines=[]
    for m in ('pure','anchored'):
        e=a['modes'].get(m) or {}
        if cs:=e.get('candidates'):
            lines.append(MODE_CN[m]+'：'+'；'.join(f'{x["length"]}日 {fmt_num(x["pct"],4)}'+(' ✓' if x['qualifies'] else '') for x in cs))
    candidate='<p class="small muted">'+esc('｜'.join(lines))+'</p>' if lines else ''
    excerpt=f'<pre>{esc(n["excerpt"])}</pre><p class="small">缓存：{esc(n["source"])}</p>' if n else (
        f'<p class="small">复核源：{esc(("sse" if code.endswith("XSHG") else "szse")+"-"+str(day)+(".json" if code.endswith("XSHG") else ".txt"))}；沪市严重另查专用缓存。</p>')
    return section(f'差异审计 / {j:02d}',f'{md_day(day)} · {code[:6]} {a["name"]} · {rule}',
        '<div class="callout">'+esc('；'.join(causes))+'</div><p>'+esc(headline)+'</p>'+excerpt+
        table(('模式','结果','最强/选中起点','偏离%/计数','最早可用日','上次重算'),capable,True)+info+candidate+
        '<h3>逐交易日复核</h3>'+table(('日期','状态','前收→收','个股%','A 指%','纯公式','原锚定','修订锚定','公告'),rows,True)+
        '<p class="small muted">公式列为实际触发的最短窗口，或未触发时的方向最大绝对候选；✓ 表示当日触发。指数列为单日收益，不与表中区间偏离相加。</p>'+
        ('<h3>可复核证据</h3><ul class="small evidence">'+''.join(f'<li>{esc(x)}</li>' for x in evidence)+'</ul>' if evidence else ''), audit=True)


def section(tag, title, body, audit=False):
    cls = "page audit" if audit else "page"
    return f'<section class="{cls}"><div class="folio">{esc(tag)}</div><h2>{esc(title)}</h2>{body}</section>'


def report(r):
    src=r['source_manifest']; ok=sum(v['ok'] for v in src)
    ds=r['evaluation_days']; w=r['runs']['anchored']; old=w['total']; fix=r['runs']['revised_anchored']; new=fix['total']
    final_coverage='两所每日公告与沪市严重专用接口全部到齐' if ok==len(src) else '部分官方来源缺失；不可把未覆盖预测算作误报'
    cnt=Counter(); [cnt.update({k:v for k,v in x.items() if k not in ('day','exchange')}) for x in r['eligibility']]
    st_excluded=[x for x in r['official_out_of_scope'] if x['notice']['day']>=EVAL]
    side=[n for n in r['side_notices'] if n['day']>=EVAL]
    severe=[n for n in r['official_notices'] if n['day']>=EVAL and n['rule'].startswith('S')]
    audited=[a for a in r['audits'] if a.get('discrepancies')]
    sel=[x for x in r['window_selection'] if x['key'][2].startswith('A1') and sum(c['qualifies'] for c in x['candidates_anchored'])>1]
    sel=[x for x in sel if {2,3} <= {c['length'] for c in x['candidates_anchored'] if c['qualifies']}]
    shortmatch=sum(x['start']==x['selected'] for x in sel)
    adjs=sum(bool(x['official_window']['adjusted']) for x in r['fixed_window'])
    warm90=next((x for x in r['prewarm_severe_predictions'] if x['mode']=='pure' and tuple(x['key'])==(20260930,'600825.XSHG','S2+')),None)
    sse_sz_counts=Counter(x['kind'] for x in src if x['ok'])
    tag='量化规则审计 / 2026.10'
    title='沪深主板 10cm 异动公式验证'
    dates=f'{iso(ds[0])} 至 {iso(ds[-1])} · {len(ds)} 个交易日'
    body=f'<section class="page"><div class="eyebrow">{tag}</div><h1>{title}</h1><p class="muted">{dates}｜交易所公告与 RQAlpha 历史行情逐条对账</p>'
    limits=(f'复利差的数值口径得到支持，但原设定不能原样复现公告。原版纯自驱与预热锚定各命中 {old["tp"]}/{old["official"]} 条、'
            f'各漏报 {old["fn"]} 条、误报 {old["fp"]} 条。实证修订后，锚定版命中 {new["tp"]}/{new["official"]} 条、漏报 {new["fn"]} 条、误报 {new["fp"]} 条。'
            '修订是在本窗口发现并重跑，不能当作样本外验证。')
    body+=f'<div class="callout">{esc(limits)}</div><div class="kpis">'+''.join(f'<div><small>{esc(k)}</small><b>{esc(v)}</b></div>' for k,v in
        [('有效标的',f'{r["eligible_universe"]:,}'),('有效股票日',f'{cnt["eligible"]:,}'),('官方规则事件',old['official']),('原锚定精确率 / 召回率',pct(old['precision']))])+'</div>'
    body+='<h3>按原设定与实证修订分列</h3>'+table(*overview_rows(r,AUDIT_MODES))
    body+=f'<p>原锚定漏报率 {pct(old["miss_rate"])}，误报占预测 {pct(old["false_alert_rate"])}；{len(audited)} 个不同的差异事件键在附录逐一列示。{esc(final_coverage)}（源响应 {ok}/{len(src)}）。</p>'
    body+='<h3>怎样使用这个结果</h3><ol><li>价格计算用同区间累计复利差，沪用上证 A 指，深用深证 A 指。单日龙虎榜的触板比例替代不用于多日价差。</li><li>停牌日不提供股票收益；不能因此把法定窗口向停牌前无限延展。实证修订使用市场日历限制最早起点。</li><li>新华传媒的公告直接反证了“价格型严重异动后同时清空普通 A1 和同向计数”的强假设。S3 及严重负向在本期没有正例，不能据此认证所有重算路径。</li></ol></section>'

    fig=lambda i, caption: f'<figure><img src="charts/{CHART_FILES[i-1]}.png" alt="{esc(caption)}"><figcaption>{esc(caption)} <a class="chart-source" href="charts/{CHART_FILES[i-1]}.html">打开矢量图及读数</a></figcaption></figure>'
    body+=section('对账 / 01','逐日名单交叉验证',fig(1,'图 1｜原设定 · 预热锚定模式')+table(*daily_summary(r),compact=True)+
                  '<p class="small">主键为披露交易日 × 证券代码 × 规则方向。精确率 = 命中 ÷ 预测，召回率 = 命中 ÷ 公告；误报占预测 = 误报 ÷ 预测，不是以全部负样本为分母的 FPR。A2 与 ST 公告不进入分母。</p>')
    fixed=r['fixed_window_errors']; precision_notes=(f'原锚定有 {w["error_stats"]["n"]} 条日期/方向均匹配、且公告提供偏离值的记录；'
           f'{w["printed_matches"]} 条四舍五入至 0.01% 后与公告相同。A1 中有 {len(sel)} 条 2 日和 3 日合法窗口同时触线，'
           f'官方起点与模型最短达标窗一致 {shortmatch} 条。该证据支持样本内最短窗，不等于每条规则都必须有两种候选。')
    body+=section('数值 / 02','复利差与基准指数',fig(2,'图 2｜匹配事件散点、偏离值残差与固定区间误差')+
                  table(*deviation_table(r),compact=True)+f'<p>{esc(precision_notes)}</p>'+
                  '<p>触发样本误差按各模式自己选窗计算；固定期结果以同一公告区间计算，包含可复算的漏报，避免因不同方法命中下来的是不同事件而误判公式优劣。S1 用次数判定，不进入百分比误差。</p>')
    severe_rows=[]
    for n in severe:
        key=(n['day'],n['stock'],n['rule']); a=next(a for a in r['audits'] if tuple(a['key'])==key) if any(tuple(a['key'])==key for a in r['audits']) else None
        pred=next((x for x in fix['predictions'] if tuple(x['key'])==key),None)
        severe_rows.append((md_day(n['day']),n['stock'][:6]+' '+n['name'],n['rule'],md_day(n['start'])+'–'+md_day(n['end']),
                            fmt_num(n['pct']) if n['pct'] is not None else '4 次',fmt_num(pred['pct'],6) if pred and pred['pct'] is not None else str(pred.get('count','—'))+' 次' if pred else '—'))
    body+=section('案例 / 03','官方原文与公式选窗',fig(3,'图 3｜官方文件原文节选与模型独立计算，不是重写公告')+
                  '<h3>评估期内全部沪深严重公告</h3>'+table(('日期','标的','规则','公告期间','公告%/次数','修订锚定%/次数'),severe_rows,True)+
                  f'<p class="small">原文：<a href="{SZSE_DOC.format("261030")}">深交所 jy261030.txt</a> · <a href="{SSE_DOC.format("2026-10-30")}">上交所 10-30 日报</a> · <a href="{SSE_PAGE}">上交所主板严重异常波动</a>。</p>')
    if warm90:
        warm_note=(f'新华传媒在 09-30 的原版纯公式 S2+ 可从 {md_day(warm90["start"])} 向前跨停牌拼成 {warm90["length"]} 个有效股票日，'
                   f'得到 {warm90["pct"]:.6f}%。上交所当日没有该条严重公告。提前清零导致纯公式漏掉 10-08 的 117.06%。')
    else:
        warm_note='预热期严重候选与公告校准记录见 JSON。'
    cross_notes=warm_note+' 10-08 的 S2 公告之后，10-09 仍披露从 10-08 开始的 A1，以及从 09-22 开始的四次同向 S1。合并清零会丢失这两项，继而在 10-12 产生迁移误报。'
    audit_by_key = {tuple(a['key']): a for a in audited}
    rf = audit_by_key.get((20261013, '000668.XSHE', 'A1+'), {}).get('modes',{}).get('anchored') or {}
    xs = audit_by_key.get((20261014, '002860.XSHE', 'A1+'), {}).get('modes',{}).get('anchored') or {}
    pause_note=f'荣丰控股和星帅尔在复牌首日，原版分别跨停牌拼出 {fmt_num(rf.get("pct"),6)}% 与 {fmt_num(xs.get("pct"),6)}%。两只股票的当日官方没有 A1；按市场日限窗消除两条误报，并恢复荣丰控股 10-14 官方 22.77% 的两日 A1。新华传媒 10-16 也不能把 10-12 拼回三日市场窗口。'
    body+=section('差异 / 04','差异如何产生、如何修订',fig(4,'图 4｜原锚定模式差异类别及新华传媒重算链')+
                  f'<p>{esc(cross_notes)}</p><p>{esc(pause_note)}</p>'+
                  '<p><strong>修订范围。</strong>股票收益仍只取有效日、指数仍取端点。增加市场日历 3/10/30 上限；严重公告不清 t_ord，S2/S3 触发不清 S1 的 A1 队列。S2/S3 间和 S1 对数值严重的其余独立性本期没有足够样本，以实现选择标示，不作交易所全规则结论。</p>')
    not_core=tuple(m.label for m in MODES if m.label not in AUDIT_MODES)
    body+=section('方法 / 05','全量对照实验与覆盖界限',table(*overview_rows(r,not_core),compact=True)+table(*rule_summary(r),compact=True)+
                  '<p class="small">评估期公告重算只作为事后反事实：先对当日信号判分，再用已披露当日信息影响之后状态。它不属于任何前向分数；原版或修订两种自驱模式都不读评估期公告。</p>'+
                  f'<p>A2：评估期官方采集到 {sum(n["rule"]=="A2" for n in side)} 条。不计算 A2，因为缺少每日流通股本；不计算 A3/S4 兜底。S1− / S2− / S3± 的官方命中样本为零，报告只说明未观测触发，不把它们说成有正例的验证。</p>')

    timing='从 06-01 构造历史，07-01 起允许公式触发重算。锚定分支仅在 09-21 至 09-30 同源覆盖时，用公告决定对应级别是否重算并更新 A1 队列；没有公告也用作不重算的证据。自 10-08 起完全自驱。普通触发只清 t_ord；原指定严重触发清 t_sev、t_ord 与 S1 队列，复牌后的首个有效日使用更新后的状态。'
    adjustment=r['boundary_examples'].get('adjustment',[])
    adj_table=[(x['stock'][:6]+' '+x['name'],md_day(x['day']),fmt_num(x.get('prior_trade_close')),fmt_num(x.get('prev_close')),fmt_num(x.get('close')),fmt_num((x['close']/x['prev_close']-1)*100,4), '有' if x['ex_factor'] else '未见') for x in adjustment[:4]]
    equation='D(s,t) = 100 × [∏(股票收盘价 ÷ 当日参考前收) − 指数期末收盘 ÷ 起点前一市场日指数收盘]。沪市 000002.XSHG，深市 399107.XSHE；累加对照为 ∑(个股日收益 − 指数日收益)，非 A 指对照为 000001.XSHG、399001.XSHE。'
    edge='阈值精度诊断：'+'；'.join(f'{x["notice"]["name"]} {md_day(x["notice"]["day"])} 的公告 {x["notice"]["pct"]:.2f}%，未舍入 {x["calculation"]["pct"]:.6f}%' for x in r['threshold_examples'] if x['calculation'])+'。两位舍入敏感性实验未改变本期原锚定指标；保留未舍入阈值主口径。'
    st_notes=(f'按日历史 ST 标记有 {cnt["dated_ST"]} 个股票日（含停牌、不限幅日）；约 10cm 的历史 ST 报价日 {cnt["ST_limit_near_10"]} 个。'
              f'日报范围内排除 {len(st_excluded)} 条 ST/范围外公告。另有 {cnt["fallback_ST"]} 个限幅约 5cm 但无 ST 标记日，来自 S佳通 600182；'
              '核实这是未完成股改的差异化限幅，不是 ST 数据漏标。保留 5cm 诊断，按非 10cm 排除。')
    adj_notes=f'有效池有 {cnt["eligible_adjustment"]} 个除权因子记录或参考前收异于上次实际收盘的股票日，以下由原始字段独立核对。这批 {fixed["compound"]["n"]} 个可复算公告区间实测含调整项 {adjs} 条；不能用公告样本的百分比误差单独认证除权。'
    boundary='摘帽边界：绝味食品 603517 的历史 ST 在 10-20 首个有效日报消失；四通股份 603838 的历史标记在 10-19 停牌日变化，两股都于 10-20 首次进入有效池。5 个不限幅股票日来自力勤资源与萃华退；停牌/零量日不纳入收益或有效序列。'
    body+=section('口径 / 06','数据、入池与状态边界',f'<p>{esc(equation)}</p><p>{esc(timing)}</p><p>{esc(edge)}</p><p>{esc(st_notes)}</p><p>{esc(boundary)}</p><p>{esc(adj_notes)}</p>'+
                  table(('标的','日期','上次实际收盘','参考前收','当日收盘','复算日涨跌%','因子'),adj_table,True)+
                  '<h3>采集、校验与再现</h3>'+f'<p>上交所日报 {sse_sz_counts["sse"]} 份，深交所主板原文 {sse_sz_counts["szse"]} 份，上交所严重查询 {sse_sz_counts["sse-severe"]} 份。深市逐日核对顶部证券列表（包括非目标类型）与明细的代码多重集，再按披露原因与数值交叉校验异常明细；沪市 A1 名单、区间、偏离值同时核对两套官方源。沪市额外以天普股份 2025-09-03 的 Z3 正例验证接口。</p>'+
                  f'<p><a href="{SSE_RULES}">上交所 2026 交易规则</a>（§5.4.1–5.4.5） · <a href="{SZSE_RULES}">深交所 2026 交易规则</a>（§5.4.1–5.4.5） · <a href="https://www.sse.com.cn/lawandrules/sselawsrules2025/stocks/reform/c/c_20250520_10779478.shtml">未股改股票限幅通知</a>。2026 年规则自 07-06 起替代 2023 版。</p>'+
                  '<p class="small">原始响应与 SHA-256 见 cache/manifest.json；逐条公告、全部试验预测和偏离值见 reconciliation_result.json。结果时间：'+esc(r['generated_utc'])+'。</p>')
    for j,a in enumerate(audited,1):
        body+=audit_section(a,j)

    md=f'# {title}\n\n{dates}。{final_coverage}，{ok}/{len(src)}。\n\n{limits}\n\n有效标的 **{r["eligible_universe"]:,}** 只；有效 **{cnt["eligible"]:,}** 股票日。\n\n'
    md+=markdown_table(*overview_rows(r,AUDIT_MODES))
    md+=f'\n原锚定精确率 **{pct(old["precision"])}**、召回率 **{pct(old["recall"])}**、漏报率 **{pct(old["miss_rate"])}**、误报占预测 **{pct(old["false_alert_rate"])}**。主键是交易日 × 证券 × 规则方向；误报占预测与 FPR 不同。\n\n'
    for i,name in enumerate(('逐日对账','数值精度','原文对照','差异归因'),1):
        md+=f'## {i}. {name}\n\n![{name}](charts/{CHART_FILES[i-1]}.png)\n\n'
        if i==1: md+=markdown_table(*daily_summary(r))+'\n'
        if i==2: md+=markdown_table(*deviation_table(r))+f'\n{precision_notes}\n\n'
        if i==3: md+=markdown_table(('日期','证券','规则','区间','官方%/次数','修订锚定%/次数'),severe_rows)+'\n'
        if i==4: md+=f'{cross_notes}\n\n{pause_note}\n\n'
    md+='## 5. 对照试验与验证范围\n\n'+markdown_table(*overview_rows(r,not_core))+'\n'+markdown_table(*rule_summary(r))
    md+=f'\n{equation}\n\n{timing}\n\n{edge}\n\n{st_notes}\n\n{boundary}\n\n{adj_notes}\n\n'+markdown_table(('证券','日期','上次实际收盘','参考前收','当日收盘','复算%','因子'),adj_table)
    md+=f'\nA2 只作公告列示，本期 {sum(n["rule"]=="A2" for n in side)} 条。A3/S4 兜底不回测。未观测到 S1−、S2−、S3± 的正式公告，不能推断对这些分支的正例表现。\n\n'
    md+=f'原文：[上交所 2026 规则]({SSE_RULES}) · [深交所 2026 规则]({SZSE_RULES}) · [上交所严重异动栏目]({SSE_PAGE}) · [深交所 10-30 原文]({SZSE_DOC.format("261030")})。\n\n'
    md+='## 6. 逐条差异审计\n\n完整候选、逐日状态、ST 排除和 SHA-256 位于 [对账 JSON](reconciliation_result.json) 与 [原文清单](cache/manifest.json)。\n\n'
    for a in audited:
        day,code,rule=a['key']; headline, modes, rows=audit_fields(a); n=a['notice']
        md+=f'### {iso(day)} · {code[:6]} {a["name"]} · {rule}\n\n{headline}\n\n'
        if n: md+='```text\n'+n['excerpt']+'\n```\n\n'
        md+=markdown_table(('模式','结果','起点','偏离%/次数','最早可用日','上次重算'),modes)+'\n'
        for lab,x in a['discrepancies'].items():
            md+=f'- {MODE_CN[lab]}：{x["side"]} · {x["cause"]}。'+(' / '.join(x['evidence']))+'\n'
        md+='\n'+markdown_table(('日期','状态','前收→收','个股%','A 指%','纯公式','原锚定','修订锚定','公告'),rows)+'\n'
    return document(title,body),md


def render(r):
    if not CHROME.is_file():
        raise FileNotFoundError(CHROME)
    report_html, md = report(r)
    (OUT / 'report.html').write_text(report_html, encoding='utf-8')
    (OUT / 'verification_report.md').write_text(md, encoding='utf-8')
    titles=('逐日对账','偏离值精度','公告原文与复算','差异归因')
    dimensions={}
    with TemporaryDirectory(prefix='chrome-render-',dir=OUT) as tmp:
        work=Path(tmp)
        settings=[str(CHROME),'--headless=new','--no-first-run','--no-default-browser-check','--disable-background-networking',
                  '--disable-sync','--disable-component-update','--disable-breakpad','--disable-crash-reporter',
                  '--user-data-dir='+str(work/'profile')]

        def chrome(args, timeout=65):
            cp=subprocess.run(settings+args, capture_output=True, text=True, timeout=timeout)
            if cp.returncode:
                raise RuntimeError(f'Chrome exit {cp.returncode}: {cp.stderr[-2500:]}')
            return cp.stdout

        for i,(name,title,content) in enumerate(zip(CHART_FILES,titles,chart_content(r)),1):
            measure=('<script>document.body.dataset.contentHeight = Math.ceil(document.querySelector(".sheet").getBoundingClientRect().height);'
                     'document.body.dataset.contentWidth = document.querySelector(".sheet").scrollWidth;</script>')
            source=CHARTS/(name+'.html')
            source.write_text(document(title,f'<section class="sheet"><div class="eyebrow">沪深主板公式验证 / 图 {i:02d}</div><h1>{title}</h1>{content}</section>'+measure,True),encoding='utf-8')
            dom=chrome(['--dump-dom','--window-size=1120,800',source.as_uri()])
            body_height=int(re.search(r'data-content-height="(\d+)"',dom)[1])
            assert int(re.search(r'data-content-width="(\d+)"',dom)[1]) <= 1120, name
            height=body_height+26
            png=CHARTS/(name+'.png')
            chrome([f'--window-size=1120,{height}','--force-device-scale-factor=2',f'--screenshot={png}',source.as_uri()])
            with png.open('rb') as f:
                sig=f.read(24)
            assert sig[:8]==b'\x89PNG\r\n\x1a\n' and sig[12:16]==b'IHDR'
            w,h=struct.unpack('>II',sig[16:24])
            assert (w,h)==(2240,2*height) and png.stat().st_size>15000, (png,w,h)
            dimensions[png.name]={'width':w,'height':h,'bytes':png.stat().st_size}
        chrome(['--no-pdf-header-footer',f'--print-to-pdf={PDF}',(OUT/'report.html').as_uri()])
        with PDF.open('rb') as fp:
            assert PDF.stat().st_size>30000 and fp.read(5)==b'%PDF-'
    print('PNG dimensions:',dimensions,flush=True)
    print(f'PDF {PDF.name}: {PDF.stat().st_size:,} bytes',flush=True)


if __name__ == '__main__':
    raise SystemExit(main())
