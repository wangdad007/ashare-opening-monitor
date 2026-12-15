"""Exchange announcements and independent, authoritative reset calibration."""
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from datetime import date, datetime
import json
from pathlib import Path
import re
from typing import Optional
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .anomaly import AnomalyState, RULE_SPECS, apply_daily_resets, build_calendar_rank, is_mainboard_10cm_code
from .common import DataError

RULES = set(RULE_SPECS) - {'A2'}
SH_TYPES = dict(zip(('Z3', 'Z4', 'Z5', 'Z6', 'Z7', 'Z8'), ('S1+', 'S1-', 'S2+', 'S2-', 'S3+', 'S3-')))


def require(condition, message):
    if not condition:
        raise DataError('交易所公告格式或覆盖异常：' + str(message))


def iso(value):
    return datetime.strptime(str(value), '%Y%m%d').date().isoformat() if value else None


def parse_day(value):
    return int(re.sub(r'[^0-9]', '', value)) if value and value != '-' else None


@dataclass(frozen=True)
class OfficialNotice:
    day: str
    code: str
    rule: str
    name: str
    start: Optional[str]
    end: Optional[str]
    pct: Optional[float]
    source: str
    excerpt: str
    top_line: str = ''

    def key(self):
        return self.day, self.code, self.rule


# Keep the verifier's roster/detail cross-checks; a partial response must never reset state.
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


def parse_szse_daily(day, text):
    day = parse_day(str(day))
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
            require(period and p, (day, title, raw, lines[:4]))
        if value is not None and section.endswith('-'):
            value = -abs(value)
        sig = (code, sig_type, abs(value) if value is not None and sig_type not in ('S1+', 'S1-') else None)
        require(listed.get(sig), ('深市顶部列表未找到', day, sig, raw))
        first = listed[sig].pop(0)
        start, end = [int(datetime.strptime(s, '%Y/%m/%d').strftime('%Y%m%d')) for s in period.groups()] if period else (None, None)
        excerpt = '\n'.join([title, raw] + [l for l in lines if '异常期间' in l or '换手率' in l][:3])
        found.append(OfficialNotice(iso(day), code + '.SZ', section, name, iso(start), iso(end), value, f'szse-{day}.txt', excerpt, first))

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
                require(not ('异常' in line or '连续三个交易日' in line or '30倍' in line), (day, line))
        elif m := re.match(r'^(.+?)[（(]代码\s*[:：]?\s*(\d{6})[)）]', line):
            finish()
            all_blocks[m[2]] += 1
            buf = [(raw, m[2], m[1].strip())]
        elif buf and line:
            buf.append(raw)
    finish()
    require((set(RULES) | {'A2'}) <= seen_headings, ('深市缺少目标段落', day, set(RULES) - seen_headings))
    require(not any(listed.values()), ('深市未匹配的顶部异常列表', day, {k: v for k, v in listed.items() if v}))
    require(listed_all == all_blocks, ('深市顶部全表与明细不同', day, listed_all - all_blocks, all_blocks - listed_all))
    return found


def parse_sse_daily(day, lines):
    day = parse_day(str(day))
    headings = [i for i, l in enumerate(lines) if re.match(r'^\s*[一二三四五六七八九十]+、', l)]
    seen, found = set(), []
    for i, j in zip(headings, headings[1:] + [len(lines)]):
        title = lines[i]
        if '非S证券' in title and '连续三个交易日' in title:
            rule = 'A1-' if '跌幅' in title else 'A1+'
        elif re.search(r'^[八九]、S股连续三个交易日', title):
            rule = 'ST-' if '跌幅' in title else 'ST+'
        elif '日均换手率' in title and '30倍' in title:
            rule = 'A2'
        elif '其他严重异常波动' in title or '其它严重异常波动' in title:
            rule = 'S4'
        elif '其他异常波动' in title or '其它异常波动' in title:
            rule = 'A3'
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
            if rule.startswith(('A1', 'ST')):
                require(p and period, (day, title, line))
            start, end = (None, None)
            if period:
                sm, sd, em, ed = map(int, period.groups())
                year = day // 10000
                start, end = (year - int(sm > em))*10000 + sm*100 + sd, year*10000 + em*100 + ed
            value = float(p[1]) if p and rule.startswith(('A1', 'ST')) else None
            if value is not None and rule.endswith('-'):
                value = -abs(value)
            found.append(OfficialNotice(iso(day), code + '.SH', rule, name, iso(start), iso(end), value, f'sse-{day}.json', '\n'.join([title, ' 1、A股', line])))
        require(summary == detail, ('沪市名单与正文不同', day, title, summary, detail))
    require({'A1+', 'A1-', 'A2'} <= seen, ('沪市缺少目标段落', day, seen))
    return found


def parse_sse_severe(day, rows):
    day = parse_day(str(day))
    found = {}
    for r in rows:
        tag = r['refType']
        if not tag.startswith('Z'):
            continue
        if r['secType'] != 'A':
            continue
        title = r.get('refTypeName') or r.get('refName') or ''
        rule = SH_TYPES.get(tag)
        if rule is None and any(t in title for t in ('其他严重异常波动','其它严重异常波动')):
            rule = 'S4'
        require(rule is not None, (day, tag))
        value = float(r['secIndct']) if r.get('secIndct') not in ('', None, '-') and rule in ('S2+','S2-','S3+','S3-') else None
        if value is not None and rule.endswith('-'):
            value = -abs(value)
        start, end = [parse_day(r.get(k)) for k in ('unnormalStart', 'unnormalEnd')]
        if rule != 'S4':
            require(start and end, (day,tag,'窗口缺失'))
        excerpt = json.dumps({k: r.get(k) for k in ('secCode', 'secAbbr', 'refType', 'secIndct', 'unnormalStart', 'unnormalEnd')}, ensure_ascii=False)
        n = OfficialNotice(iso(day), r['secCode'][:6] + '.SH', rule, r['secAbbr'], iso(start), iso(end), value, f'sse-severe-{day}.json', excerpt)
        require(n.key() not in found or found[n.key()] == n, (day, n, found.get(n.key())))
        found[n.key()] = n
    return list(found.values())



def _validate(kind, day, raw):
    compact = day.replace('-', '')
    if kind == 'szse':
        text = raw.decode('gb18030')
        require('深圳证券市场主板A股（含CDR）交易公开信息' in text and '证券列表' in text, kind)
    else:
        data = json.loads(raw)
        require(not any(data.get(k) for k in ('fieldErrors', 'actionErrors', 'actionMessages')), kind)
        if kind == 'sse-severe':
            page = data['pageHelp']
            rows = page['data']
            require(data.get('tradeDate') in (None, '', compact) and isinstance(rows, list) and
                    all(str(r['tradeDate']) == compact for r in rows) and
                    int(page.get('total', len(rows))) <= len(rows), '沪市严重异动日期或分页不完整')
            return rows
        require(data['dateTx'] == day and isinstance(data['fileContents'], list) and data['fileContents'], kind)
        text = '\n'.join(data['fileContents'])
    stamp = re.search(r'(\d{4}年\d{1,2}月\d{1,2}日)', text)
    require(stamp and datetime.strptime(stamp[1], '%Y年%m月%d日').date().isoformat() == day, kind + ' 日期不一致')
    return text if kind == 'szse' else data['fileContents']


def fetch_official_day(day, cache_dir=None, offline=False):
    """Read validated cache files when present. Never modify an imported cache."""
    day = date.fromisoformat(day).isoformat()
    compact = day.replace('-', '')
    found = []
    for kind, suffix, url, referer, parser in (
        ('sse', 'json', 'https://query.sse.com.cn/infodisplay/showTradePublicFile.do?dateTx=' + day,
         'https://www.sse.com.cn/', parse_sse_daily),
        ('sse-severe', 'json', 'https://query.sse.com.cn/marketdata/tradedata/queryAllTradeOpenDate.do?' +
         urlencode(dict(tradeDate=compact, token='QUERY', flag='')),
         'https://www.sse.com.cn/disclosure/diclosure/ycjyxx/main/', parse_sse_severe),
        ('szse', 'txt', 'https://reportdocs.static.szse.cn/files/text/jy/jy' + compact[2:] + '.txt',
         'https://www.szse.cn/', parse_szse_daily),
    ):
        filename = f'{kind}-{compact}.{suffix}'
        path = Path(cache_dir) / filename if cache_dir else None
        errors = (OSError, ValueError, KeyError, TypeError, AttributeError, DataError)
        if path is not None:
            try:
                found.extend(parser(day, _validate(kind, day, path.read_bytes())))
                continue
            except errors:
                if offline:
                    raise DataError('离线公告缓存缺失或无效：' + filename) from None
        if offline:
            raise DataError('离线同步需要 --cache-dir')
        for attempt in range(3):
            try:
                with urlopen(Request(url, headers={'User-Agent': 'Mozilla/5.0', 'Referer': referer}), timeout=15) as response:
                    raw = response.read(8_000_001)
                require(len(raw) <= 8_000_000, kind + ' 文件过大')
                found.extend(parser(day, _validate(kind, day, raw)))
                break
            except errors:
                if attempt == 2:
                    raise DataError('无法获取或验证交易所公告：' + filename) from None
                from time import sleep
                sleep(attempt + 1)
    return [r for r in found if is_mainboard_10cm_code(r.code) and not (
        r.rule.startswith('ST') or 'ST' in r.name.upper() or '退' in r.name)]


def _states(notices, rank):
    states = {}
    grouped = defaultdict(dict)
    for row in notices:
        grouped[row['day'], row['code']][row['rule']] = row['start']
    next_days = dict(zip(rank, list(rank)[1:]))
    for (day, code), rules in sorted(grouped.items()):
        if day not in next_days:
            raise DataError('交易日历缺少公告后下一交易日：' + day)
        apply_daily_resets(states.setdefault(code, AnomalyState(code)), day, next_days[day], rules)
    return states


def sync_notices_to_store(store, days, cache_dir=None, offline=False, trading_dates=None, *, stop=None):
    days = sorted(set(days))
    existing = store.get_official_notices()
    if not days:
        return dict(days=[], notices=0, states=len(store.get_anomaly_states()), failed_days=[])
    bounds = days + [r['day'] for r in existing]
    if trading_dates is None:
        start, last = min(bounds), max(bounds)
        from .calendar import next_exchange_session
        end = next_exchange_session(last)
        rank = build_calendar_rank(start_day=start, end_day=end)
    else:
        rank = build_calendar_rank(trading_dates)
    for day in days:
        if rank.next_trading_day(day) is None or day not in rank:
            raise DataError('公告同步需要交易日及下一交易日：' + day)
    succeeded, failed = [], []
    count = 0
    states_count = len(store.get_anomaly_states())
    for day in days:
        if stop is not None and stop.is_set():
            raise DataError('公告准备已停止')
        try:
            imported = [asdict(row) for row in fetch_official_day(day, cache_dir, offline)]
        except (DataError, OSError, ValueError):
            if stop is not None and stop.is_set():
                raise DataError('公告准备已停止') from None
            with store.db:
                store.db.execute('INSERT OR IGNORE INTO official_notice_failures VALUES (?)', (day,))
            failed.append(day)
            # Existing single-day callers use DataError to schedule a retry.
            if len(days) == 1:
                raise
            continue
        if stop is not None and stop.is_set():
            raise DataError('公告准备已停止')
        with store.db:
            store.db.execute('BEGIN IMMEDIATE')
            existing = store.get_official_notices()
            states = _states([row for row in existing if row['day'] != day] + imported, rank)
            store.db.execute('DELETE FROM official_notices WHERE day=?', (day,))
            store._write_official_notices(imported)
            # Rebuild all notice-derived states, preserving externally seeded rows
            # for codes absent from both the old and the imported notices.
            store.db.executemany('DELETE FROM anomaly_states WHERE code=?', {(r['code'],) for r in existing})
            store._write_anomaly_states(states.values())
            store.db.execute('INSERT OR REPLACE INTO official_notice_days VALUES (?,?)', (day, len(imported)))
            store.db.execute('DELETE FROM official_notice_failures WHERE day=?', (day,))
        succeeded.append(day)
        count += len(imported)
        states_count = len(states)
    return dict(days=succeeded, notices=count, states=states_count, failed_days=failed)


def reconcile_day(store, day, predicted_events):
    official = store.get_official_notices(day=day)
    observed = {(n['code'], n['rule']) for n in official if n['rule'] in RULE_SPECS}
    predicted = {(r['code'], r['rule']) if isinstance(r, dict) else tuple(r) for r in predicted_events
                 if not isinstance(r, dict) or r.get('triggered', True)}
    missing, extra = sorted(observed - predicted), sorted(predicted - observed)
    return dict(tp=len(predicted & observed), fn=len(missing), fp=len(extra), missing=missing, extra=extra,
                catch_all_notices=[n for n in official if n['rule'] in ('A3', 'S4')])
