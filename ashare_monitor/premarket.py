"""Shared CLI/scheduler pre-market brief, saved as local JSON and standalone HTML."""
from html import escape
from pathlib import Path

from .anomaly import build_premarket_brief
from .common import DataError, at, stamp, write_json
from .engine import prepare_anchors


def make_brief(provider, store, config, day, prepared=None):
    payload = prepared if prepared is not None else provider.prepare(day)
    if hasattr(provider, 'prepared_market'):
        payload = provider.prepared_market(day)
    if not isinstance(payload.get('stocks'), list) or not payload.get('indexes'):
        raise DataError('数据源预热结果没有主板历史/指数参考价，无法制作盘前简报')
    anchors = getattr(provider, 'anchors', None)
    if anchors is None or anchors.day != day:
        anchors = prepare_anchors(payload, day, at(day,'09:29:59'), store)
    scenarios = config.get('anomaly', {}).get('index_scenarios', [-1.,0.,1.])
    # A late RQSDK preparation cannot prove pre-open availability. Keep the
    # actual live anchors unchanged; use the dated history for a labeled model.
    reconstructed_at = payload.get('premarket_reconstructed_at')
    modeled = prepare_anchors(payload, day, stamp(reconstructed_at), store) if reconstructed_at else anchors
    brief = build_premarket_brief(modeled, scenarios)
    if reconstructed_at:
        brief['reconstructed_at'] = reconstructed_at
        brief['note'] = '事后重建的盘前情景，非盘前实测；无盘前快照时以前一交易日收盘价估算参考价。'
    brief['mode'] = payload.get('mode')
    brief['scenarios'] = scenarios
    return anchors, brief


def write_brief(brief, reports_dir, output=None):
    base = Path(reports_dir) / ('premarket-brief-' + brief['day'])
    json_path, html_path = base.with_suffix('.json'), base.with_suffix('.html')
    write_json(json_path, brief)
    def cells(tag, values):
        return ''.join('<'+tag+'>'+escape(str(v))+'</'+tag+'>' for v in values)
    blocks = []
    for key,title in (('A','严重异动预警'),('B','普通异常波动')):
        columns = ['证券','法定基准','规则','S1 正 / 负'] + [f'{s:+g}% 触发价 / 安全价' for s in brief['scenarios']]
        rows = []
        for obj in brief['engines'][key]:
            prices = [f"{s['trigger_price']:.6f} / {s['safe_price']:.2f}" for s in obj['scenarios']]
            rows.append('<tr>'+cells('td',[obj['code']+' '+obj['name'],obj['benchmark_code'],obj['rule'],
                         f"{obj['s1_progress']['+']}/4 · {obj['s1_progress']['-']}/4",*prices])+'</tr>')
        blocks.append('<h2>'+title+'</h2><div class="table"><table><thead><tr>'+cells('th',columns)+
                      '</tr></thead><tbody>'+''.join(rows)+'</tbody></table></div>' if rows else '<h2>'+title+'</h2><p>无可达阈值。</p>')
    html = '''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>主板盘前简报</title><style>:root{color-scheme:light dark}body{max-width:72rem;margin:2rem auto;padding:0 1rem;font:1rem/1.55 system-ui}.table{overflow:auto}table{width:100%;border-collapse:collapse}th,td{padding:.45rem;border-bottom:1px solid GrayText;text-align:left}</style>'''
    html += '<h1>主板盘前简报 · '+escape(brief['day'])+'</h1>'
    if brief['mode'] == 'demo':
        html += '<p><strong>模拟演示 · 数据与证券均为虚构。</strong></p>'
    if brief.get('reconstructed_at'):
        html += '<p><strong>'+escape(brief['note'])+'</strong></p>'
    html += '<p>所列规则在至少一个指数情景下可由涨停或跌停触达。压制价为严格不触发的分位价格；非正式认定或交易指令。</p>' + ''.join(blocks)
    html_path.write_text(html, encoding='utf-8')
    if output:
        target = Path(output)
        if target.suffix.lower() == '.html':
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(html, encoding='utf-8')
        else:
            write_json(target,brief)
    return json_path, html_path
