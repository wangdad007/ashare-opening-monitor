#!/usr/bin/env python3
"""Print the V3.0 rules manual and full-cycle reconciliation with local Chrome.

Run from any directory: python3 -I scripts/render_rules_and_report_pdfs.py
Only Python's standard library, Chrome, and the local report inputs are needed.
"""
import argparse
from datetime import datetime
from html import escape
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = Path(__file__).with_name('pdf_templates')
REPORT_DIR = ROOT / 'reports/formula-verification-full'
CHROME = Path('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome')
MANUAL = '沪深主板10cm异常波动与严重异常波动细则及计算公式'
REPORT = '沪深主板10cm异动公式官方公告回测验证报告'


def print_html(title, folio, body):
    css = (TEMPLATES / 'print.css').read_text(encoding='utf-8')
    return f'''<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><title>{escape(title)}</title>
<style>:root {{ --folio-label: "{folio}"; }}\n{css}</style>
<body>{body}</body></html>'''


def inline(text):
    # Restricted to the inline constructs emitted by the verifier. Print the
    # source label, not links to machine-local files unavailable to PDF readers.
    text = escape(text)
    text = re.sub(r'\[([^\]]+)\]\([^)]*\)', r'\1', text)
    text = re.sub(r'\*\*([^*]+)\*\*', r'<strong>\1</strong>', text)
    text = re.sub(r'`([^`]+)`', r'<code>\1</code>', text)
    return text.replace('&lt;br&gt;', '<br>')


def table(headers, rows, layout=''):
    def row(fields, tag):
        return '<tr>' + ''.join(f'<{tag}>{inline(str(v))}</{tag}>' for v in fields) + '</tr>'
    return (f'<table class="{layout}"><thead>{row(headers, "th")}</thead><tbody>'
            + ''.join(row(fields, 'td') for fields in rows) + '</tbody></table>')


def score_table(headers, rows):
    # Pair related metrics instead of squeezing 15 columns across portrait A4.
    def paired(a, b):
        def compact(v):
            return {'0.000000': '0', '100.00%': '100%'}.get(v, v)
        return f'{compact(a)} / {compact(b)}' if a != '—' or b != '—' else '—'

    def score_row(row):
        first, second, official, tp, fn, fp, ua, up, precision, recall, mae, worst, rmae, rworst, dist = row
        return (first, second, paired(tp, official), paired(fn, fp), paired(ua, up), paired(precision, recall),
                paired(mae, worst), paired(rmae, rworst), dist.replace(' pp', ''))

    metrics = ['命中／正式', '漏／误', '未评公告／预测', '精确／召回', '原始 MAE／最大', '舍入 MAE／最大', '舍入差 × 条数']
    if headers[1] == '口径':
        groups = {}
        for first, mode, *scores in map(score_row, rows):
            groups.setdefault(mode, []).append((first, *scores))
        return '<div class="mode-comparison">' + ''.join(
            f'<h3>{escape(mode)}</h3>' + table(['区间', *metrics], entries, 'stats')
            for mode, entries in groups.items()) + '</div>'
    return table([*headers[:2], *metrics], map(score_row, rows), 'stats')


def boundary_table(rows):
    def compact(row):
        day, code, rule, start, raw, rounded, raw_hit, rounded_hit, notice, valid = row
        # Date, symbol and rule have their own columns. Keep just the name in the
        # notice column instead of repeating its full citation label.
        name = re.fullmatch(r'\[\S+ (.+) \S+ \d{8}\]\([^)]+\)', notice)
        return (day, code, rule, start, raw, rounded, f'{raw_hit} / {rounded_hit}',
                name[1] if name else notice, valid.replace('raw,rounded', '两者'))

    return table(['日期', '证券', '规则', '起点', '原值 %', '公示精度 %', '原始／舍入触发', '公告', '合法状态'],
                 map(compact, rows), 'dense boundary')


def ex_rights_table(headers, rows):
    def compact(row):
        citation, interval, ex_day, *values = row
        # The end date is already printed in the interval column. Omit it from
        # the citation label to keep dates and decimal values on a single line.
        label = re.fullmatch(r'\[(.+) \d{8}\]\([^)]+\)', citation)
        return (label[1] if label else citation, interval, ex_day, *values)

    return table(headers, map(compact, rows), 'dense ex-rights')


def source_html(source):
    """Render the verifier's headings, lists, paragraphs and pipe tables."""
    out, lines = [], source.strip().splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith('| '):
            rows = []
            while i < len(lines) and lines[i].startswith('| '):
                rows.append([cell.strip() for cell in lines[i].strip().strip('|').split('|')])
                i += 1
            headers, _, *values = rows
            if any(len(row) != len(headers) for row in values):
                raise ValueError(f'对账 Markdown 表格列数不一致：{headers}')
            if headers[-1] == '舍入误差分布':
                out.append(score_table(headers, values))
            elif headers[-1] == '合法状态':
                out.append(boundary_table(values))
            elif headers[-1] == '不调整 %':
                out.append(ex_rights_table(headers, values))
            elif values:  # The empty official A2 table is described in the preceding text.
                out.append(table(headers, values, 'dense audit' if headers[0] == '前公告' else 'dense'))
        elif line.startswith('- '):
            items = []
            while i < len(lines) and lines[i].startswith('- '):
                items.append(f'<li>{inline(lines[i][2:])}</li>')
                i += 1
            out.append('<ul>' + ''.join(items) + '</ul>')
        elif line:
            head = re.fullmatch(r'(#{2,4}) (.*)', line)
            if head:
                level = len(head[1])
                out.append(f'<h{level}>{inline(head[2])}</h{level}>')
                i += 1
            else:
                paragraph = []
                while i < len(lines) and lines[i] and not lines[i].startswith(('| ', '- ', '##')):
                    paragraph.append(lines[i])
                    i += 1
                if not paragraph:
                    raise ValueError(f'未知的对账 Markdown 段落：{line}')
                out.append(f'<p>{inline(" ".join(paragraph))}</p>')
        else:
            i += 1
    return '\n'.join(out)


def day_string(day):
    return datetime.strptime(str(day), '%Y%m%d').date().isoformat()


def section(label, heading, content, *, new_page=True):
    page_class = ' class="new-page"' if new_page else ''
    return (f'<section{page_class}><span class="eyebrow">{escape(label)}</span>'
            f'<h2>{escape(heading)}</h2>{content}</section>')


def report_html(data, source):
    # Keep the source's detailed tables intact, moving long audit ledgers to
    # appendices so that evidence and conclusions can be read together first.
    intro, overview, rules, resets, a2, ex_rights, rounding = re.split(r'^## [1-6]\. [^\n]+\n', source, flags=re.M)
    overview, daily = overview.split('\n数据覆盖：\n', 1)
    matrix, evidence = resets.split('\n| 前公告 |', 1)
    a2_text, a2_audit = a2.split('\n- 旧逻辑的短窗', 1)
    modes, candidates = rounding.split('\n下表包括', 1)
    candidates, cases = candidates.split('\n### 逐条差异', 1)

    sessions = data['sessions']
    session_set = set(sessions)
    date_range = f'{day_string(sessions[0])} ~ {day_string(sessions[-1])}'
    total = data['overall']['总体'][data['primary_mode']]
    raw_error, rounded_error = total['raw_error'], total['rounded_error']
    source_count = sum(row['ok'] for row in data['official_files'] if row['day'] in session_set)
    expected_count = 3 * len(sessions)
    all_sources = sum(row['ok'] for row in data['official_files'])
    stock_days = sum(row['stock_status']['eligible'] for row in data['daily'].values())
    if not data['complete'] or len(sessions) != len(data['daily']) or data['primary_mode'] != 'rounded':
        raise ValueError('JSON 不是完整的全周期舍入主口径结果')
    stats_line = re.search(r'^\| 总体 \| ([^\n]+)', overview, re.M)
    if not stats_line or [int(v.strip()) for v in stats_line[1].split('|')[:5]] != [
            len(sessions), total['official_total'], total['tp'], total['fn'], total['fp']]:
        raise ValueError('Markdown 与 JSON 的全期对账计数不一致')

    scope = source_html(intro[intro.index('### 数据范围与口径'):])
    banner = f'''<header class="banner">
      <span class="kicker">2026 · FULL-CYCLE OFFICIAL NOTICE RECONCILIATION</span>
      <h1>沪深主板 10cm 异动公式<br>官方公告回测验证报告</h1>
      <p class="version">V3.0 全周期实证版　／　{date_range}</p>
      <p>{len(sessions)} 个交易日 · {stock_days:,} 有效股票日 · {source_count}/{expected_count} 评估期官方原文
      （含预热 {all_sources}/{len(data['official_files'])}）</p>
    </header>
    <div class="callout"><p><b>{total['tp']:,}/{total['official_total']:,} 条命中；漏报 {total['fn']}，误报 {total['fp']}。</b>
    {rounded_error['n']:,} 条数值型命中舍入后 MAE 为 {rounded_error['mae']:.2f} pp，最大误差 {rounded_error['max']:.2f} pp；
    舍入前 MAE 为 {raw_error['mae']:.6f} pp，最大误差 {raw_error['max']:.6f} pp。</p></div>'''
    source_note = '''<p class="note">源文件：<code>verification_report.md</code>、<code>reconciliation_result.json</code>；
    官方原文及校验清单见同目录 <code>cache/</code>。公告日期和股票代码用于回查原件。
    发布后的运行台账：有历史官方公告时，计算会自动重放旧状态；重新同步可持久化新状态。</p>'''
    contents = '''<h3>阅读顺序</h3><ul class="doc-index">
    <li><b>01–02</b> 总体、分月、样本内外与两所 × 九类规则对账</li>
    <li><b>03–05</b> 清零矩阵、A2 短窗反例及九条除权除息事件</li>
    <li><b>06</b> 舍入决定性案例与逐日复算</li>
    <li><b>A–E</b> 数据覆盖、清零逐条证据、换手率临界、口径对照、舍入候选</li></ul>'''

    s1_changes = sorted((r for r in data['reset_audit'] if r['source']['rule'].startswith('S1')
                         and r['target'] == 'S3' and r.get('keep')), key=lambda r: r['test_day'])
    reset_examples = table(['证券', 'S1 公告日', 'S3 对照日', '若不清 S3，起点', '偏离 %'], (
        (r['source']['stock'], day_string(r['source']['day']), day_string(r['test_day']),
         day_string(r['keep']['start']), f"{r['keep']['pct']:.6f}") for r in s1_changes))
    reset_summary = f'''<div class="callout"><p><b>S2 不清 A1／S1／S3：</b>沪市新华传媒、恒尚节能、爱丽家居的 A1/S1 跨 S2；
    深市高争民爆 A1 跨 S2。哈药股份 07-23 公布 S2+ 后，08-20 公布的 S3+ 仍从 07-10 起算（200.04%）。</p>
    <p><b>S1 清 S3：</b>三只沪市股票共有 {len(s1_changes)} 次反事实对照。若不清 S3，下表会预测到 S3+，
    但官方当日未披露。深市 S1/S3 与「先 S3 后 S2」没有可判定样本。</p></div>{reset_examples}'''

    short = [r for r in data['a2_boundary'] if r['short_hit'] and r['days'] < 3]
    short_view = table(['日期', '证券', '窗长', '累计换手', '日均比', '官方 A2'], (
        (day_string(r['day']), r['stock'], f"{r['days']} 日", f"{r['total']:.2f}%", f"{r['ratio']:.2f} 倍",
         '有' if r['official_a2'] else '无') for r in short))
    decisions = []
    for case in data['differences']:
        notice, predicted, corrected = case['official'], case['predicted'], case['alternative']
        comparison = (f"raw 取 {predicted['days']} 日窗（{predicted['pct']:.6f}%），起点错误" if predicted else 'raw 未触发，漏报')
        decisions.append((day_string(case['day']), f"{notice['stock'].split('.')[0]} {notice['name']} {notice['rule']}",
                          f"{corrected['pct']:.6f}% → {notice['pct']:.2f}%", comparison))
    decisions_view = table(['公告日', '证券／规则', '正确窗口原值 → 披露值', '未舍入口径后果'], decisions)
    modes_view = table(['运行口径', '命中／正式', '漏报／误报', '原始 MAE (pp)', '舍入 MAE (pp)'], (
        (m, f"{v['tp']:,}/{v['official_total']:,}", f"{v['fn']} / {v['fp']}",
         f"{v['raw_error']['mae']:.6f}", f"{v['rounded_error']['mae']:.6f}")
        for m, v in data['overall']['总体'].items() if m != 'sessions'))
    case_intro, *case_details = re.split(r'(?=^#### )', '### 逐条差异' + cases, flags=re.M)
    case_audit = source_html(case_intro) + ''.join(
        f'<article class="case">{source_html(case)}</article>' for case in case_details)
    ex_events = data['ex_rights']
    ex_matched = sum(r['rounded_error'] == 0 for r in ex_events)
    missing_note = '<p class="note">A2、S1−、S2−、S3− 全期无官方正例。零分母显示「—」，不据此声称相应规则已经过正例验证。</p>'
    return '<main class="report">' + ''.join([
        banner, scope, source_note, contents,
        section('01 · PERFORMANCE', '1　总体、分月、样本内外', source_html(overview) +
                '<p class="note">偏离误差单位为 pp；“样本内／外”沿用原 10 月报告分法，不构成 V3.0 独立留出。</p>'),
        section('02 · RULE COVERAGE', '2　分交易所 × 分规则', source_html(rules) + missing_note, new_page=False),
        section('03 · RESET MATRIX', '3　清零矩阵实证', source_html(matrix) + reset_summary),
        section('04 · TURNOVER', '4　A2 换手率异动专项', source_html(a2_text) + short_view +
                '<p class="note">恒尚节能 603137：旧逻辑仅该短窗过线，交易所未发 A2；三日候选另见附录 C。</p>'),
        section('05 · CORPORATE ACTIONS', '5　除权除息考察区间', source_html(ex_rights) +
                f'<p class="note">{ex_matched}/{len(ex_events)} 条公告偏离值精确到 0.01%，舍入误差为 0.00 pp。</p>',
                new_page=False),
        section('06 · ROUNDING', '6　临界舍入与决定性案例', modes_view + decisions_view + case_audit),
        section('APPENDIX A', 'A　逐日数据覆盖 · 108 个交易日', source_html(daily)),
        section('APPENDIX B', 'B　清零证据 · 原文摘录与反事实', source_html('| 前公告 |' + evidence)),
        section('APPENDIX C', 'C　换手率临界候选', source_html('- 旧逻辑的短窗' + a2_audit)),
        section('APPENDIX D', 'D　分期阈值口径对照',
                '<p class="note">两组误差统计与舍入差均以 pp 为单位。</p>' + source_html(modes)),
        section('APPENDIX E', f"E　舍入临界候选 · {len(data['boundary'])} 个", source_html('下表包括' + candidates)),
    ]) + '</main>'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--chrome', type=Path, default=CHROME, help='Chrome 可执行文件路径')
    parser.add_argument('--report-dir', type=Path, default=REPORT_DIR, help='全周期 Markdown 与 JSON 所在目录')
    parser.add_argument('--output-dir', type=Path, default=ROOT, help='PDF 输出目录（默认项目根目录）')
    args = parser.parse_args()
    chrome = args.chrome.expanduser().resolve()
    if not chrome.is_file():
        parser.error(f'未找到 Chrome：{chrome}')
    folder = args.report_dir.expanduser()
    data = json.loads((folder / 'reconciliation_result.json').read_text(encoding='utf-8'))
    source = (folder / 'verification_report.md').read_text(encoding='utf-8')
    manual = (TEMPLATES / '10cm_rules_v3.html').read_text(encoding='utf-8')
    documents = [(MANUAL, '10cm 异动规则与公式 · V3.0', manual),
                 (REPORT, '10cm 异动全周期实证报告 · V3.0', report_html(data, source))]
    output = args.output_dir.expanduser().resolve()
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.pdf-render-', dir=output) as tmp:
        staging = Path(tmp)
        for i, (title, folio, body) in enumerate(documents):
            html = staging / f'print-{i}.html'
            pdf = staging / f'{title}.pdf'
            html.write_text(print_html(title, folio, body), encoding='utf-8')
            subprocess.run([str(chrome), '--headless', '--no-first-run', '--no-default-browser-check',
                            '--disable-background-networking', '--disable-component-update', '--disable-sync',
                            f'--user-data-dir={staging / "chrome"}', '--no-pdf-header-footer',
                            f'--print-to-pdf={pdf}', html.as_uri()], check=True, timeout=120)
            if not pdf.is_file() or not pdf.stat().st_size:
                raise RuntimeError(f'Chrome 未生成 PDF：{title}')
            if title == MANUAL and (pdfinfo := shutil.which('pdfinfo')):
                info = subprocess.check_output([pdfinfo, str(pdf)], text=True)
                if not re.search(r'^Pages:\s+4\s*$', info, re.M):
                    raise RuntimeError('规则手册必须恰好 4 页，输出未替换')
        for title, _, _ in documents:
            name = f'{title}.pdf'
            target = (staging / name).replace(output / name)
            print(f'{target.name} · {target.stat().st_size:,} bytes')


if __name__ == '__main__':
    main()
