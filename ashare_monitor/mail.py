import hashlib
import html
import os
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path
from string import Template
from .common import DataError, digest, iso, now, stamp, write_json

TEMPLATE = Path(__file__).resolve().parent / "templates" / "email.html"
NAMES = {"A": "主板10cm严重异动与控异动压制价预警", "B": "主板10cm普通异常波动监控"}


def esc(value):
    return html.escape(str(value), quote=True)


def fmt(value, suffix="", decimals=2):
    return (format(value, ",." + str(decimals) + "f") + suffix) if isinstance(value, (int, float)) else "缺失"


# Status and direction use separate palettes: a green badge describes a downside
# trigger, while a signed green figure describes a negative price change.
STATUS_STYLES = {
    '已触发': ('#fee2e2', '#b91c1c'),
    '涨停将触发': ('#fef3c7', '#b45309'),
    '跌停将触发': ('#dcfce7', '#15803d'),
    '盘中临近预警': ('#e0f2fe', '#0369a1'),
}
STATUS_PRIORITY = {'已触发': 0, '涨停将触发': 1, '跌停将触发': 1, '盘中临近预警': 2}
HEADERS = {'A': ('#13243a', '#c92a2a'), 'B': ('#183454', '#1d6fa5'), 'PING': ('#1e293b', '#2563eb')}
RISK = '严重异动可能触发停牌核查与后续 10 个交易日重点监控安排。'
PRICE_NOTE = '压制价为给定指数水平下的安全收盘价，不是交易指令。A2 按实际成交量与无限售流通股数计算换手，无固定触发价。'
TABLE = 'width:100%;table-layout:fixed;border-collapse:collapse'
BREAK = 'word-wrap:break-word;overflow-wrap:anywhere'


def signed(value, decimals=2):
    if not isinstance(value, (int, float)):
        return '缺失'
    # Neutral at the precision displayed; avoid showing a red or green ±0.00%.
    return f'{round(value, decimals) or 0:+,.{decimals}f}%'


def change(value, decimals=2):
    shown = round(value, decimals) if isinstance(value, (int, float)) else 0
    color = '#cf222e' if shown > 0 else '#15803d' if shown < 0 else '#475569'
    return f'<strong class="num" style="color:{color}">{esc(signed(value, decimals))}</strong>'


def clock(value):
    if not value:
        return '不可用'
    try:
        return stamp(value).strftime('%Y-%m-%d %H:%M:%S')
    except DataError:  # Legacy archives can contain preformatted timestamps.
        return str(value)


def pill(label, background='#ffffff', color='#475569', border=None):
    edge = f';border:1px solid {border}' if border else ''
    return (f'<span style="display:inline-block;margin:1px 2px 1px 0;padding:1px 5px;'
            f'border-radius:4px;background:{background};color:{color};font-size:11px;'
            f'font-weight:bold;line-height:1.4;{BREAK}{edge}">{esc(label)}</span>')


def small(content):
    return f'<div style="font-size:11px;line-height:1.45;color:#475569">{content}</div>'


def stock_status(item):
    return item.get('alert_status') or ('已触发' if item.get('triggered') else '历史留档')


def events_for(item):
    if item.get('events'):
        return item['events']
    return [item] if item.get('rule') or item.get('primary_rule') else []


def rule_of(event):
    return event.get('rule') or event.get('primary_rule') or '—'


def primary_event(item):
    events = events_for(item)
    return next((e for e in events if rule_of(e) == item.get('primary_rule')), events[0] if events else {})


def stock_badges(item, stacked=False):
    status = stock_status(item)
    rules = dict.fromkeys(rule_of(e) for e in events_for(item))
    badges = pill(status, *STATUS_STYLES.get(status, ('#f1f5f9', '#475569')))
    return badges + (('<br>' if stacked else ' ') + ' '.join(pill(rule, border='#dbe4ef') for rule in rules) if rules else '')


def gain_of(item):
    return item.get('features', {}).get('gain_pct', item.get('gain_pct'))


def quote_value(item, key):
    return item.get(key, item.get('quote', {}).get(key))


def progress_html(item, compact=False):
    counts = item.get('s1_progress') or {}
    parts = []
    for side, label in (('+', '正'), ('-', '负')):
        count = counts.get(side)
        color = ('#b91c1c' if count >= 4 else '#92400e' if count >= 3 else '#0f172a') if isinstance(count, (int, float)) else '#475569'
        value = f'{count}/4' if count is not None else '—'
        text = label + ('' if compact else '向') + ' ' + value
        parts.append(f'<strong class="num {"" if compact else "progress-side"}" '
                     f'style="display:inline-block;color:{color}">{esc(text)}</strong>')
    return ' <span class="sm-hide">·</span> '.join(parts)


def period(event, compact=False):
    start, end = str(event.get('start') or '—'), str(event.get('end') or '—')
    if compact:
        start, end = start[-5:], end[-5:]
    if event.get('s1_count') is not None:
        bound = str(event.get('a1_start') or '—')
        binding = f"S1 {event['s1_count']}/4 · 绑定A1 {bound[-5:] if compact else bound}起"
        return binding if compact else f'{start} ~ {end} · {binding}'
    days = event.get('window_length')
    return f'{start} ~ {end}' + (f"（{days}{'日' if compact else '有效日'}）" if days is not None else '')


def safe_prices_html(item, event, compact=False):
    bounds = item.get('binding_prices') or {}
    if not bounds and event.get('safe_price') is not None:
        bounds = {'lower' if str(rule_of(event)).endswith('-') else 'upper': event}
    if not bounds:
        if rule_of(event) == 'A2':
            return '<strong>按成交量判定</strong>' + ('' if compact else small(
                esc('3日换手 ' + fmt(event.get('turnover_sum_pct'), '%', 1))))
        return '—'
    parts = []
    for direction, label in (('upper', '最高'), ('lower', '最低')):
        if direction not in bounds:
            continue
        bound = bounds[direction]
        rule = rule_of(bound)
        bound_event = next((e for e in events_for(item) if rule_of(e) == rule), {})
        gain = bound_event.get('max_safe_gain_pct')
        if gain is None:
            pre_close = quote_value(item, 'pre_close')
            price = bound.get('safe_price')
            if isinstance(pre_close, (int, float)) and pre_close > 0 and isinstance(price, (int, float)):
                gain = (price / pre_close - 1) * 100
        show_direction = not compact or direction == 'lower' or len(bounds) > 1
        prefix = ''
        if show_direction:
            prefix = esc(label) + ' ' if compact else f'<span style="font-size:11px">{esc(label)}</span> '
        sub = ('对应 ' if compact else '安全涨跌 ') + signed(gain)
        if gain is None:
            sub = '距触发 ' + signed(bound.get('distance_to_trigger_pct'))
        if not compact:
            sub += f' · 约束 {rule}'
        parts.append(f'<strong class="num" style="font-size:{14 if compact else 18}px;color:#0f172a">'
                     f'{prefix}{esc(fmt(bound.get("safe_price"), " 元"))}</strong>' + small(esc(sub)))
    return ''.join(parts)


def primary_value(item, event, compact=False):
    if not event:
        return small(esc('旧版研究评分：' + fmt(item.get('score'), '分')))
    if rule_of(event) == 'A2':
        ratio, turnover = event.get('turnover_ratio'), event.get('turnover_sum_pct')
        if compact:
            return esc(fmt(ratio, 'x', 1) + ' / ' + fmt(turnover, '%', 1))
        value = esc(fmt(ratio, ' 倍'))
    else:
        value = change(event.get('deviation_pct'))
        if compact:
            return value + small(esc(str(event['window_length']) + '日') if event.get('window_length') is not None else '—')
    return f'<strong class="num" style="font-size:16px">{value}</strong>' + small('窗口 ' + esc(period(event)))


def section_title(title, top=0):
    return f'<h2 style="margin:{top}px 0 8px;color:#13243a;font-size:16px;line-height:1.4">{esc(title)}</h2>'


def overview(items):
    columns = (
        ('overview-security', '证券', 17, 'left'), ('overview-state', '状态 / 规则', 17, 'left'),
        ('overview-quote', '现价 / 涨幅', 13, 'right'), ('sm-hide', '偏离 / 换手', 14, 'right'),
        ('overview-safe', '安全压制价', 21, 'right'), ('sm-hide', 'S1 进度 / 行业', 18, 'left'),
    )
    head = []
    for css, label, width, align in columns:
        bg = '#e4edf8' if css == 'overview-safe' else '#edf2f7'
        head.append(f'<th scope="col" class="compact {css}" align="{align}" style="width:{width}%;'
                    f'padding:8px 9px;background:{bg};border-bottom:1px solid #dbe4ef;color:#334155;{BREAK}">{label}</th>')
    rows = []
    for i, item in enumerate(items):
        event = primary_event(item)
        cross = item.get('cross_reference')
        security = (f'<strong style="font-size:13px">{esc(item["name"])}</strong>' +
                    small(f'<span style="font-family:Consolas,monospace">{esc(item["code"])}</span>') +
                    (pill(f'同见{cross}', '#eaf1f9', '#183454') if cross else ''))
        quote = f'<strong>{esc(fmt(quote_value(item, "price")))}</strong><br>{change(gain_of(item))}'
        industry = item.get('industry') or next(iter(item.get('concepts') or []), '—')
        values = (security, stock_badges(item, stacked=True), quote, primary_value(item, event, True),
                  safe_prices_html(item, event, True), progress_html(item, True) + small(esc(industry)))
        cells = []
        for (css, _, _, align), value in zip(columns, values):
            bg = ('#f0f5fc' if i % 2 == 0 else '#eaf2fb') if css == 'overview-safe' else ('#ffffff' if i % 2 == 0 else '#f8fafc')
            cells.append(f'<td class="compact num {css}" align="{align}" valign="top" style="padding:8px 9px;'
                         f'background:{bg};border-bottom:1px solid #e5ecf4;{BREAK}">{value}</td>')
        rows.append('<tr>' + ''.join(cells) + '</tr>')
    return (section_title(f'一屏速览（共 {len(items)} 只 · 按触发优先级排序）') +
            f'<table width="100%" cellspacing="0" cellpadding="0" border="0" style="{TABLE};font-size:12px;'
            f'border:1px solid #e5ecf4"><thead><tr>{"".join(head)}</tr></thead><tbody>{"".join(rows)}</tbody></table>')


def scenario_html(event):
    rule, status = rule_of(event), stock_status(event)
    label = f'{rule} · {status}'
    if rule == 'A2':
        return ('<div style="margin-top:9px;padding:8px 9px;background:#f1f5f9;border:1px solid #e2e8f0">'
                f'<strong>{esc(label)}</strong> · {esc(period(event))}<br>'
                f'换手倍数 <strong class="num">{esc(fmt(event.get("turnover_ratio"), " 倍"))}</strong> · '
                f'累计换手 <strong class="num">{esc(fmt(event.get("turnover_sum_pct"), "%", 1))}</strong>'
                f' · 当日换手 {esc(fmt(event.get("today_turnover_pct"), "%"))} · 无固定触发价</div>')
    scenarios = event.get('scenarios') or []
    matrices = []
    # Keep each matrix readable at email/mobile widths even with >3 configured scenarios.
    for offset in range(0, len(scenarios), 3):
        head = ['规则 / 区间']
        values = [f'<strong>{esc(label)}</strong>' + small(esc(period(event, True)))]
        for scenario in scenarios[offset:offset + 3]:
            pct = scenario.get('index_change_pct')
            heading = f'{pct:+g}%' if isinstance(pct, (int, float)) and pct else '0%' if pct == 0 else '缺失'
            head.append('大盘 ' + heading)
            flags = (' <strong style="display:inline-block;color:#b91c1c">涨停触</strong>'
                     if scenario.get('limit_up_triggers') else '')
            if scenario.get('limit_down_triggers'):
                flags += ' <strong style="display:inline-block;color:#92400e">跌停触</strong>'
            values.append(f'<strong>{esc(fmt(scenario.get("safe_price"), " 元"))}</strong>' +
                          small('触 ' + esc(fmt(scenario.get('trigger_price'), decimals=4)) + flags))
        heads, cells = [], []
        for i, (heading, value) in enumerate(zip(head, values)):
            align = 'right' if i else 'left'
            heads.append(f'<th scope="col" class="compact" align="{align}" style="padding:6px 8px;'
                         f'background:#f1f5f9;color:#334155;{BREAK}">{esc(heading)}</th>')
            cells.append(f'<td class="compact num" align="{align}" valign="top" style="padding:6px 8px;'
                         f'border-top:1px solid #e5ecf4;{BREAK}">{value}</td>')
        matrices.append(f'<table width="100%" cellspacing="0" cellpadding="0" border="0" style="{TABLE};'
                        f'margin-top:9px;border:1px solid #e5ecf4;font-size:12px">'
                        f'<thead><tr>{"".join(heads)}</tr></thead><tbody><tr>{"".join(cells)}</tr></tbody></table>')
    if not matrices:
        matrices.append(f'<div style="margin-top:9px"><strong>{esc(label)}</strong> · {esc(period(event))}</div>')
    note = (f'精确触发价 {fmt(event.get("trigger_price"), " 元", 6)} · '
            f'距触发空间 {signed(event.get("distance_to_trigger_pct"))} · '
            f'窗口基准涨跌 {signed(event.get("benchmark_window_pct"))}')
    boundary = ' ' + pill('⚠ 临近舍入边界', '#fef3c7', '#92400e') if event.get('near_boundary') else ''
    live = (f'复合偏离 {signed(event.get("deviation_pct"))} · '
            f'当前基准安全价 {fmt(event.get("safe_price"), " 元")}')
    return ''.join(matrices) + '<div style="padding-top:4px">' + small(esc(note) + boundary) + small(esc(live)) + '</div>'


def tags(item, key):
    return '、'.join(map(str, item.get(key) or [])) or '—'


def anomaly_lines(item):
    f, progress = item.get('features', {}), item.get('s1_progress') or {}
    rows = [
        ('现价 / 涨跌幅', fmt(quote_value(item, 'price'), ' 元') + ' / ' + signed(gain_of(item))),
        ('法定基准指数', f"{item.get('benchmark_code') or '—'} · {signed(item.get('benchmark_change_pct'))}"),
        ('S1 10日同向累计', f"正向 {progress.get('+', '—')}/4 · 负向 {progress.get('-', '—')}/4"),
        ('09:33 同窗 / 单分钟量比', fmt(f.get('volume_ratio_0933'), '倍') + ' / ' + fmt(f.get('minute_0933_ratio'), '倍')),
        ('行业 / 概念 / 产业链', f"{item.get('industry') or '—'} / {tags(item, 'concepts')} / {tags(item, 'chains')}"),
    ]
    if item.get('cross_reference'):
        rows.append(('交叉提醒', f"同一股票也在邮件 {item['cross_reference']}"))
    for direction, bound in (item.get('binding_prices') or {}).items():
        label = '综合最高安全收盘价' if direction == 'upper' else '综合最低安全收盘价'
        rows.append((label, fmt(bound.get('safe_price'), ' 元') + f' · 约束规则 {rule_of(bound)}'))
    if not events_for(item):
        rows.append(('历史留档', '旧版研究评分：' + fmt(item.get('score'), '分')))
    for event in events_for(item):
        rule = rule_of(event)
        label = f'{rule} · {stock_status(event)}'
        if rule == 'A2':
            rows.append((label, f"{period(event)}；换手倍数 {fmt(event.get('turnover_ratio'), '倍')}；"
                               f"窗内累计换手 {fmt(event.get('turnover_sum_pct'), '%')}；无固定触发价，取决于成交量"))
            continue
        safe_label = '最低安全收盘价' if str(rule).endswith('-') else '最高安全收盘价（压制价）'
        rows.append((label, f"{period(event)}；复合偏离 {signed(event.get('deviation_pct'), 4)}；"
                            f"窗口基准涨跌 {signed(event.get('benchmark_window_pct'), 4)}；"
                            f"触发价 {fmt(event.get('trigger_price'), '元', 6)}；"
                            f"{safe_label} {fmt(event.get('safe_price'), '元')}；"
                            f"距触发空间 {signed(event.get('distance_to_trigger_pct'))}；"
                            f"安全价对应涨跌幅 {signed(event.get('max_safe_gain_pct'))}"
                            + ('；临近舍入边界' if event.get('near_boundary') else '')))
        if event.get('scenarios'):
            rows.append(('指数情景 · 触发价 / 安全压制价', '；'.join(
                f"{signed(s.get('index_change_pct'))}：{fmt(s.get('trigger_price'), '元', 6)} / {fmt(s.get('safe_price'), '元')}"
                for s in event['scenarios'])))
    for catalyst in f.get('catalysts') or []:
        fields = (catalyst.get('title'), catalyst.get('source'), clock(catalyst.get('published_at')),
                  catalyst.get('url') if str(catalyst.get('url', '')).startswith('https://') else None)
        rows.append(('催化', ' · '.join(str(field) for field in fields if field)))
    return rows


def stock_context(item):
    f = item.get('features', {})
    context = (f'<strong>09:33 量比</strong> {esc("同窗 " + fmt(f.get("volume_ratio_0933"), "倍"))} · '
               f'{esc("单分钟 " + fmt(f.get("minute_0933_ratio"), "倍"))} · '
               f'<strong>行业</strong> {esc(item.get("industry") or "—")} · '
               f'<strong>概念</strong> {esc(tags(item, "concepts"))} · <strong>产业链</strong> {esc(tags(item, "chains"))}')
    for catalyst in f.get('catalysts') or []:
        url = str(catalyst.get('url') or '')
        name = esc(catalyst.get('title') or '查看来源')
        link = f'<a href="{esc(url)}" style="color:#1d5c87;text-decoration:underline">{name}</a>' if url.startswith('https://') else name
        context += f'<div style="padding-top:4px"><strong>催化</strong> {link}'
        if catalyst.get('source'):
            context += ' · ' + esc(catalyst['source'])
        if catalyst.get('published_at'):
            context += ' · ' + esc(clock(catalyst['published_at']))
        context += '</div>'
    progress = item.get('s1_progress') or {}
    a1_hits = {rule_of(e) for e in events_for(item) if e.get('triggered')}
    callouts = []
    for side, label in (('+', '正向'), ('-', '负向')):
        if progress.get(side) == 3:
            detail = '留意后续同向 A1' if 'A1' + side in a1_hits else '若触发第 4 次同向 A1 将同步触及严重异动'
            callouts.append(f'S1 {label}已达 3/4，{detail}')
    if item.get('cross_reference'):
        callouts.append(f"同时出现在邮件 {item['cross_reference']}")
    if callouts:
        context += f'<div style="padding-top:5px;color:#92400e">{esc("；".join(callouts))}</div>'
    return context


def stock_html(item):
    cross = item.get('cross_reference')
    primary = primary_event(item)
    metrics = (
        ('核心压制价', safe_prices_html(item, primary), '#eff5fc'),
        ('主规则偏离 / 换手', primary_value(item, primary), '#ffffff'),
        ('S1 10日同向累计', progress_html(item) + small(
            f'基准 {esc(item.get("benchmark_code") or "—")} ({change(item.get("benchmark_change_pct"))})'), '#ffffff'),
    )
    metric_cells = ''.join(
        f'<td class="compact" width="33%" valign="top" style="padding:9px 10px;background:{bg};'
        f'border-right:1px solid #e2e8f0;{BREAK}">{small(esc(label))}'
        f'<div style="margin-top:3px">{value}</div></td>' for label, value, bg in metrics)
    scenarios = ''.join(scenario_html(event) for event in events_for(item))
    rules = f'<tr><td class="gutter" style="padding:2px 14px 10px;font-size:12px;{BREAK}">{scenarios}</td></tr>' if scenarios else ''
    cross_badge = pill(f'同见邮件 {cross}', '#eaf1f9', '#183454') if cross else ''
    return f'''<table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0"
 style="width:100%;table-layout:fixed;border:1px solid #dce5f0;border-radius:8px;margin-top:16px;overflow:hidden">
 <tr><td class="gutter" style="background:#f7f9fc;border-bottom:1px solid #e2e8f0;padding:12px 16px">
   <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="{TABLE}">
     <tr><td width="68%" valign="top" style="padding-right:6px;{BREAK}">
       <strong style="font-size:16px;color:#0f172a">{esc(item['name'])}</strong>
       <span style="font-family:Consolas,monospace;font-size:13px;color:#475569">{esc(item['code'])}</span>
       <div style="margin-top:3px">{stock_badges(item)} {cross_badge}</div>
     </td><td align="right" valign="top" class="num" style="{BREAK}">
       <strong style="font-size:16px">{esc(fmt(quote_value(item, 'price')))}</strong> {change(gain_of(item))}
       {small('涨停 ' + esc(fmt(quote_value(item, 'upper_limit'))))}
     </td></tr>
   </table>
 </td></tr>
 <tr><td style="border-bottom:1px solid #e2e8f0"><table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="{TABLE}"><tr>{metric_cells}</tr></table></td></tr>
 {rules}
 <tr><td class="gutter" style="border-top:1px dashed #e2e8f0;background:#fbfcfe;padding:9px 16px;font-size:12px;color:#475569;{BREAK}">{stock_context(item)}</td></tr>
 </table>'''


def benchmark_rows(report):
    rows = []
    for name, code in (('上证A股', '000002.SH'), ('深证A股', '399107.SZ')):
        quote = (report.get('benchmarks') or {}).get(code) or {}
        price, previous = quote.get('price'), quote.get('pre_close')
        gain = ((price / previous - 1) * 100 if isinstance(price, (int, float)) and
                isinstance(previous, (int, float)) and previous > 0 else None)
        rows.append((f'{name} {code}', price, gain))
    return rows


def kpi_html(items, report):
    statuses = [stock_status(item) for item in items]
    counts = [statuses.count('已触发'), sum(statuses.count(s) for s in ('涨停将触发', '跌停将触发')),
              statuses.count('盘中临近预警')]
    # Do not turn unavailable or unclassified legacy counts into zeros.
    if report['status'] == 'failed' or (statuses and not any(s in STATUS_STYLES for s in statuses)):
        counts = ['—'] * 3
    eligible, expected = report.get('eligible_stocks'), report.get('expected_stocks')
    coverage = fmt(100 * eligible / expected, '%', 1) if isinstance(eligible, (int, float)) and expected else '—'
    cells = []
    for i, (label, value, color) in enumerate(zip(
            ('已触发', '涨停/跌停将触发', '盘中临近预警', '有效主板样本'),
            (*counts, '—' if eligible is None else eligible), ('#c92a2a', '#b45309', '#1d6fa5', '#0f172a'))):
        edge = 'border-right:1px solid #e2e8f0;' if i < 3 else ''
        sub = small('占预期 ' + esc(coverage)) if i == 3 else ''
        cells.append(f'<td class="compact num" width="25%" valign="top" style="padding:10px 12px;{edge}{BREAK}">'
                     f'{small(esc(label))}<strong style="font-size:20px;line-height:1.3;color:{color}">{esc(value)}</strong>{sub}</td>')
    return ('<tr><td style="border-bottom:1px solid #e2e8f0"><table role="presentation" width="100%" '
            f'cellspacing="0" cellpadding="0" border="0" style="{TABLE}"><tr>{"".join(cells)}</tr></table></td></tr>')


def render_shell(kind, title, headline, badges, context, content, footer, *, context_color='#f8fafc', kpis='', warnings=''):
    # Only trusted HTML fragments from the render helpers enter the raw slots.
    header_color, accent = HEADERS[kind]
    return Template(TEMPLATE.read_text(encoding='utf-8')).substitute(
        title=esc(title), headline=esc(headline), header_color=header_color, accent=accent, badges=badges,
        context=context, context_color=context_color, kpis=kpis, warnings=warnings, content=content, footer=footer)


def render(report, engine):
    title = 'A股开盘异动监控｜%s｜%s' % (report['day'], NAMES[engine])
    demo, failed = report['mode'] == 'demo', report['status'] == 'failed'
    if demo:
        title = '[模拟演示·禁止实盘] ' + title
    if failed:
        title = '[数据异常] ' + title
    items = sorted(report['engines'][engine], key=lambda item: STATUS_PRIORITY.get(stock_status(item), 3))
    incomplete = report['status'] in ('partial', 'failed', 'degraded')
    empty = '输入缺失或异常，不能判断全市场无候选。' if incomplete else '本次留档未发现符合规则的提醒。'
    if items:
        content = (overview(items) + section_title('逐股控异动详情与大盘情景', 18) +
                   ''.join(stock_html(item) for item in items))
    else:
        content = f'<p style="margin:0;color:#334155">{esc(empty)}</p>'
    banner = '模拟演示：全部证券和数据均为虚构，仅用于软件验收。' if demo else '法定规则盘中监控 · 非正式认定'
    if incomplete:
        banner += ' · 输入缺失或异常'
    version = report.get('rules_version')
    badges = pill('规则 ' + str(version) if version else '旧版留档', '#eef4fb', '#183454')
    if demo:
        badges += ' ' + pill('模拟演示', '#fef3c7', '#92400e')
    if failed:
        badges += ' ' + pill('数据异常', '#fee2e2', '#b91c1c')
    coverage = report.get('coverage')
    received, expected = report.get('received_stocks', '—'), report.get('expected_stocks', '—')
    received_text = f'{received}/{expected} · ' + (fmt(100 * coverage, '%', 1) if isinstance(coverage, (int, float)) and expected else '—')
    context_lines = [banner, f"决策 {clock(report['asof'])} · 行情 {clock(report.get('data_asof'))}",
                     f"数据来源 {report['source']} · 上一交易日 {report.get('previous_trade_day') or '不可用'}",
                     f"行情覆盖 {received_text} · 计算耗时 {fmt(report.get('compute_ms'), ' ms')}"]
    benchmarks = benchmark_rows(report)
    market = ' '.join(f'<span class="num" style="display:inline-block;padding-right:12px">'
                      f'{esc(label)} {esc(fmt(price))} {change(gain)}</span>' for label, price, gain in benchmarks)
    context = (f'<div style="font-weight:bold;color:#334155">{esc(context_lines[0])}</div>' +
               f'<div class="num">{esc(context_lines[1])}</div><div style="padding:3px 0">{market}</div>' +
               '<div>' + '</div><div>'.join(esc(line) for line in context_lines[2:]) + '</div>')
    warning_messages = report.get('warnings') or []
    warnings = ''
    if warning_messages:
        warnings = ('<div style="margin:0 0 12px;padding:7px 10px;background:#fffbeb;border-left:2px solid #d97706;'
                    f'color:#78350f;font-size:12px;{BREAK}"><strong>数据提示</strong>' +
                    ''.join(f'<div>{esc(message)}</div>' for message in warning_messages) + '</div>')
    footer = (f'<strong style="color:#334155">监管风险与口径</strong><br>{esc(RISK)}<br>'
              f'{esc(report["disclaimer"])}<br>{esc(PRICE_NOTE)}')
    body = render_shell(engine, title, NAMES[engine], badges, context, content, footer,
                        context_color='#fef2f2' if failed else '#fff7ed' if demo or incomplete else '#f8fafc',
                        kpis=kpi_html(items, report), warnings=warnings)
    lines = [title, *context_lines, '规则版本：' + str(version or '旧版留档'),
             ' · '.join(f'{label} {fmt(price)} {signed(gain)}' for label, price, gain in benchmarks)]
    for item in items:
        lines.append(f"\n{item['code']} {item['name']} · {stock_status(item)}")
        lines.extend(f'{label}：{value}' for label, value in anomaly_lines(item))
    if not items:
        lines.append(empty)
    lines.extend(warning_messages)
    lines.extend(('', RISK, report['disclaimer'], PRICE_NOTE))
    return title, '\n'.join(lines), body


def settings(cfg, require=False):
    recipients = [x.strip() for x in os.getenv("MAIL_TO", "").split(",") if x.strip()]
    try:
        port = int(os.getenv("SMTP_PORT") or cfg["email"]["port"])
    except ValueError:
        raise DataError("SMTP_PORT 必须为整数") from None
    raw_ssl = os.getenv("SMTP_SSL")
    if raw_ssl is None or raw_ssl == "":
        use_ssl = bool(cfg["email"].get("ssl", True))
    elif raw_ssl.strip().lower() in ("1", "true", "yes", "on"):
        use_ssl = True
    elif raw_ssl.strip().lower() in ("0", "false", "no", "off"):
        use_ssl = False
    else:
        raise DataError("SMTP_SSL 只能为 true/false 或 1/0")
    values = {"host": os.getenv("SMTP_HOST", ""), "port": port, "ssl": use_ssl,
              "user": os.getenv("SMTP_USER", ""), "sender": os.getenv("MAIL_FROM", ""), "recipients": recipients}
    if any("\r" in str(v) or "\n" in str(v) for v in list(values.values()) + recipients):
        raise DataError("邮件配置不得含换行")
    if require and (not all(values[k] for k in ("host", "user", "sender", "recipients")) or not os.getenv("SMTP_PASSWORD")):
        raise DataError("缺少 SMTP_HOST/USER/PASSWORD、MAIL_FROM 或 MAIL_TO")
    if require and any("@" not in addr for addr in recipients + [values["sender"]]):
        raise DataError("发件或收件邮箱格式无效")
    return values


def approval_fingerprint(cfg):
    safe_config = {k: v for k, v in cfg.items() if k not in ("data_dir", "reports_dir")}
    return digest({"mail": settings(cfg), "config": safe_config,
                   "template_sha256": hashlib.sha256(TEMPLATE.read_bytes()).hexdigest()})


def preview(report, cfg, store):
    folder = Path(cfg["reports_dir"]) / report["day"] / report["id"]
    folder.mkdir(parents=True, exist_ok=True)
    for engine in ("A", "B"):
        title, text, body = render(report, engine)
        (folder / (engine + ".html")).write_text(body, encoding="utf-8")
        (folder / (engine + ".txt")).write_text(text, encoding="utf-8")
    write_json(folder / "report.json", report)
    fingerprint = approval_fingerprint(cfg)
    store.cache_set("last_preview", {"report_id": report["id"], "fingerprint": fingerprint,
                                      "created_at": iso(now()), "folder": str(folder)})
    return folder


def approve(cfg, store, confirmed=False):
    if not confirmed:
        raise DataError("请先阅读 A.html 与 B.html；由你本人确认后运行 approve-preview --confirm")
    if not cfg["email"].get("enabled"):
        raise DataError("先配置真实邮箱并启用 email.enabled，再重新生成预览并确认")
    settings(cfg, require=True)
    last = store.cache_get("last_preview")
    fingerprint = approval_fingerprint(cfg)
    if not last or last["fingerprint"] != fingerprint:
        raise DataError("当前收件配置或模板/策略没有对应预览；请先重新 preview")
    with store.db:
        store.db.execute("INSERT OR REPLACE INTO approvals VALUES (?,?)", (fingerprint, iso(now())))


def send(report, cfg, store):
    if report["mode"] != "live":
        raise DataError("模拟数据邮件禁止发送，只能本地预览")
    if not cfg["email"].get("enabled"):
        raise DataError("正式发送未启用；当前仅生成本地预览")
    mail = settings(cfg, require=True)
    fingerprint = approval_fingerprint(cfg)
    if not store.db.execute("SELECT 1 FROM approvals WHERE fingerprint=?", (fingerprint,)).fetchone():
        raise DataError("尚未确认当前邮件预览，或收件人/配置/模板已变化；拒绝发送")
    target = digest(mail)
    result = {}
    for engine in ("A", "B"):
        if not store.claim_delivery(report["day"], engine, target, report["id"]):
            result[engine] = "skipped_existing_delivery (sent/sending/uncertain；需人工检查)"
            continue
        title, text, body = render(report, engine)
        message = EmailMessage()
        message["Subject"], message["From"], message["To"] = title, mail["sender"], ", ".join(mail["recipients"])
        message["Date"], message["Message-ID"] = formatdate(localtime=False), make_msgid(domain="research.local")
        message.set_content(text)
        message.add_alternative(body, subtype="html")
        try:
            if mail["ssl"]:
                connection = smtplib.SMTP_SSL(mail["host"], mail["port"], timeout=25, context=ssl.create_default_context())
            else:
                connection = smtplib.SMTP(mail["host"], mail["port"], timeout=25)
            with connection:
                if not mail["ssl"]:
                    connection.ehlo()
                    connection.starttls(context=ssl.create_default_context())
                    connection.ehlo()
                connection.login(mail["user"], os.environ["SMTP_PASSWORD"])
                refused = connection.send_message(message)
                if refused:
                    raise DataError("部分收件人被拒绝，需人工核验；不会自动重发")
            store.delivery_status(report["day"], engine, target, "sent")
            result[engine] = "sent"
        except (OSError, smtplib.SMTPException, DataError):
            store.delivery_status(report["day"], engine, target, "uncertain")
            result[engine] = "uncertain (请核验邮箱和 SMTP 服务日志，不自动重发)"
    return result


def _build_message(mail, subject, text, body):
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = mail["sender"]
    message["To"] = ", ".join(mail["recipients"])
    message["Date"] = formatdate(localtime=False)
    message["Message-ID"] = make_msgid(domain="research.local")
    message.set_content(text)
    message.add_alternative(body, subtype="html")
    return message


def send_test_mail(cfg, *, check_only=False, sample_report=None):
    """Verify real SMTP TLS/auth and optionally send clearly labeled test email(s).

    Does not touch production approvals or the deliveries idempotency table.
    """
    mail = settings(cfg, require=True)
    messages = []
    if not check_only:
        if sample_report is not None:
            for engine in ("A", "B"):
                title, text, body = render(sample_report, engine)
                subject = "[SMTP通道测试] " + title
                messages.append((engine, subject, _build_message(mail, subject, text, body)))
        else:
            ts = iso(now())
            subject = "[SMTP通道测试] A股主板10cm异动监控系统邮件连通性验证"
            text = (
                f"{subject}\n"
                f"发送时间：{ts}\n"
                f"SMTP：{mail['host']}:{mail['port']} (SSL={mail['ssl']})\n"
                "说明：本邮件仅用于验证发信通道是否可用，不含任何行情信号或投资建议。"
            )
            body = render_shell(
                'PING', subject, '邮件连通性验证', pill('SMTP 通道测试', '#eff6ff', '#1e3a8a'),
                '<strong>SMTP 连通性测试邮件 · 不含真实行情或交易指令</strong><br>发送时间 ' + esc(clock(ts)),
                '<p style="margin:0 0 8px">收到这封邮件说明 SMTP 发信通道可用。</p>'
                '<p style="margin:0">正式投递仍需启用 <code>email.enabled=true</code>，'
                '并通过 <code>approve-preview --confirm</code> 确认预览。</p>',
                '仅用于系统邮件通道连通性测试，不构成投资建议。',
            )
            messages.append(("PING", subject, _build_message(mail, subject, text, body)))
    try:
        if mail["ssl"]:
            connection = smtplib.SMTP_SSL(mail["host"], mail["port"], timeout=25, context=ssl.create_default_context())
        else:
            connection = smtplib.SMTP(mail["host"], mail["port"], timeout=25)
        with connection:
            if not mail["ssl"]:
                connection.ehlo()
                connection.starttls(context=ssl.create_default_context())
                connection.ehlo()
            connection.login(mail["user"], os.environ["SMTP_PASSWORD"])
            if check_only:
                connection.noop()
                return {"status": "login_ok", "sent": False, "host": mail["host"], "port": mail["port"],
                        "ssl": mail["ssl"], "recipients_count": len(mail["recipients"]),
                        "note": "SMTP 握手与认证成功；加 --send 参数可实际发送测试邮件。"}
            sent_items = []
            for label, subject, message in messages:
                refused = connection.send_message(message)
                if refused:
                    raise DataError(f"测试邮件 {label} 部分收件人被拒收，请核对收件地址和发件权限")
                sent_items.append({"kind": label, "subject": subject, "status": "sent"})
            return {"status": "sent", "sent": True, "host": mail["host"], "port": mail["port"],
                    "ssl": mail["ssl"], "recipients_count": len(mail["recipients"]), "messages": sent_items}
    except smtplib.SMTPAuthenticationError:
        raise DataError("SMTP 认证失败：请确认使用的是邮箱 SMTP 授权码/应用专用密码（非网页密码），且 SMTP_USER 与 MAIL_FROM 匹配") from None
    except (ssl.SSLError, smtplib.SMTPConnectError, TimeoutError):
        raise DataError(f"SMTP 连接或 TLS 握手失败（{mail['host']}:{mail['port']} ssl={mail['ssl']}）：请核对主机、端口与 SSL/STARTTLS 设置（465 通常 ssl=true，587 通常 ssl=false）") from None
    except smtplib.SMTPException as exc:
        raise DataError("SMTP 发送失败：" + exc.__class__.__name__ + "；请核对发件人域名、收件人格式与邮箱风控限制") from None
    except OSError:
        raise DataError(f"无法连接到 SMTP 服务器 {mail['host']}:{mail['port']}；请检查网络或防火墙") from None
