"""Escaped multipart alerts, durable cooldown and a research verification ledger."""
from contextlib import contextmanager
from datetime import datetime, timedelta
import fcntl
import json
import logging
import os
from pathlib import Path
import smtplib
import ssl
from time import perf_counter
from uuid import uuid4

from .common import DataError, canonical, now, write_json
from .mail import _build_message, esc, settings
from .surge_factors import INDEX_NAMES, LI_FIELDS, SH_INDEX

LOG = logging.getLogger(__name__)
DISCLAIMER = '仅作盘中异动与题材联动研究提醒，不构成交易指令'


def millis(value):
    return value.isoformat(timespec='milliseconds')


def _number(value, precision=2, sign=False, suffix=''):
    return '—' if value is None else format(value, f'{"+" if sign else ""},.{precision}f') + suffix


def _pct(value):
    return _number(value, sign=True, suffix='%')


def _clock(value):
    return datetime.fromisoformat(value).strftime('%H:%M:%S.%f')[:-3] if value else '—'


def _table(headers, rows):
    def row(values, tag):
        return '<tr>' + ''.join(f'<{tag} style="text-align:left;padding:8px 6px;border-bottom:1px solid #e2e8f0">'
                                f'{esc(v)}</{tag}>' for v in values) + '</tr>'
    return ('<table style="width:100%;border-collapse:collapse;font-size:13px">' + row(headers, 'th')
            + ''.join(row(values, 'td') for values in rows) + '</table>')


def _li_values(row):
    parts = []
    for field, label in LI_FIELDS.items():
        value = row.get('extensions', {}).get(field)
        if value is not None:
            parts.append(f'{label}: {value}')
    return ' / '.join(parts) or '预留 / 未接入'


def render_surge_email(bundle, cfg):
    """Render both bodies and populate bundle['render_ms'] for the ledger/preview."""
    started = perf_counter()
    mode = '[实盘实时]' if bundle['mode'] in ('snapshot', 'ws') else '[演练测试]'
    labels = ' / '.join(dict.fromkeys(s['label'] for s in bundle['signals']))
    subject = ' '.join(f'{mode} 3秒异动 · {labels} · {_clock(bundle["tick_time"])}'.splitlines())
    index_text = ' ｜ '.join(f'{name} {_number(bundle["indices"].get(code, {}).get("price"))} '
                           f'{_pct(bundle["indices"].get(code, {}).get("gain_pct"))}' for code, name in INDEX_NAMES.items())
    headers = ('代码 / 名称', '现价', '日涨幅', '涨速 / 实际间隔', '区间成交额（元）', '命中层 / 等级', '触发分值', '李教授因子槽位')
    rows = []
    for row in bundle['rankings']:
        rows.append((f'{row["code"]} {row["name"]}', _number(row['price']), _pct(row['gain_pct']),
                     f"{_pct(row['speed_pct'])} / {_number(row.get('interval_s'), 1, suffix=' s')}",
                     _number(row['delta_amount'], 0),
                     f'{row["layer"] or "—"} / {row["tier"] or "—"}',
                     ' / '.join(f'{name} {_number(score)}' for name, score in row['factor_scores'].items()) or '—',
                     _li_values(row)))
    ranking_html = _table(headers, rows) if rows else '<p>当前没有可排名的股票行情。</p>'
    card_html, card_text = [], []
    for c in bundle['resonance']:
        title = f'{c["sector"]} · {c["source"]} · {len(c["triggers"])} 股指向'
        peer_rows = [(f'{p["code"]} {p["name"]}', f'{p.get("tier") or "—"} / {p.get("role") or "—"}',
                      _number(p.get('price')), _pct(p.get('gain_pct')), _pct(p.get('speed_pct')),
                      '涨停' if p.get('is_limit_up') else '—', p.get('note') or '') for p in c['peers']]
        hint = f'<p style="color:#92400e">操盘口诀：{esc(c["watch_note"])}</p>' if c['watch_note'] else ''
        peers = _table(('同板块标的', '等级 / 角色', '现价', '日涨幅', '涨速', '状态', '观察提示'), peer_rows)
        card_html.append(f'<div style="border:1px solid #cbd5e1;border-radius:8px;padding:12px;margin:12px 0">'
                         f'<strong>{esc(title)}</strong>{hint}{peers}</div>')
        card_text.extend([title, c['watch_note'], *(' ｜ '.join(p) for p in peer_rows)])
    cards = ''.join(card_html) or '<p>暂无联动主线。</p>'
    rankings_text = '\n'.join([' ｜ '.join(headers), *(' ｜ '.join(row) for row in rows)])
    cards_text = '\n'.join(card_text)
    bundle['render_ms'] = round((perf_counter() - started) * 1000, 3)
    timing = (f'行情 {_clock(bundle["tick_time"])} → 接收 {_clock(bundle["received_at"])} → '
              f'联动 {bundle["match_ms"]:.3f} ms → 邮件准备 {bundle["render_ms"]:.3f} ms')
    source = f"数据源 {bundle['source']} ｜ 行情范围 {bundle.get('coverage', '')} ｜ {bundle['day']} 北京时间"
    if bundle['mode'] == 'replay':
        source += ' ｜ 回放接收时间不是实时行情延迟'
    else:
        delay = (datetime.fromisoformat(bundle['received_at']) - datetime.fromisoformat(bundle['tick_time'])).total_seconds()
        timing += f'（行情至接收 {delay * 1000:.3f} ms）'
    text = '\n\n'.join([subject, source, index_text, timing, '3 秒涨速排名 TOP\n' + rankings_text,
                       '双层妖股联动主线作战卡片\n' + cards_text, DISCLAIMER])
    html = f'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{esc(subject)}</title></head>
<body style="margin:0;background:#f1f5f9;color:#0f172a;font:14px/1.55 -apple-system,BlinkMacSystemFont,Arial,sans-serif">
<div style="max-width:940px;margin:auto;padding:16px;background:#fff">
<div style="background:#0f172a;color:#fff;padding:16px;border-radius:8px"><strong>{esc(mode)} 3秒异动</strong>
<h1 style="font-size:20px;margin:4px 0">{esc(labels)}</h1><div>{esc(index_text)}</div></div>
<p>{esc(source)}</p><p style="padding:8px;background:#eff6ff">{esc(timing)}</p>
<h2 style="font-size:17px">3 秒涨速排名 TOP / 触发股</h2>{ranking_html}
<h2 style="font-size:17px">双层妖股联动主线作战卡片</h2>{cards}
<p style="color:#475569;border-top:1px solid #e2e8f0;padding-top:12px">{esc(DISCLAIMER)}</p></div></body></html>'''
    return subject, text, html


@contextmanager
def ledger_lock(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(path.suffix + '.lock').open('a', encoding='utf-8') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def read_ledger(path):
    try:
        rows = []
        with Path(path).open('rb') as stream:
            for number, line in enumerate(stream, 1):
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    LOG.warning('跳过损坏的台账行 %s:%d', path, number)
                    continue
                if isinstance(row, dict):
                    rows.append(row)
        return rows
    except FileNotFoundError:
        return []


def _cooldown_keys(signal):
    if signal.get('window'):
        return [f"window:{signal['window']}"]
    if signal['trigger_type'] == 'index_reversal':
        return ['index_reversal']
    return [f'code:{c}' for c in signal['codes']] or [f"factor:{signal['factor']}"]


def _send(cfg, subject, text, html):
    mail = settings(cfg, require=True)
    message = _build_message(mail, subject, text, html)
    tls = ssl.create_default_context()
    if mail['ssl']:
        connection = smtplib.SMTP_SSL(mail['host'], mail['port'], timeout=15, context=tls)
    else:
        connection = smtplib.SMTP(mail['host'], mail['port'], timeout=15)
    try:
        if not mail['ssl']:
            connection.ehlo()
            connection.starttls(context=tls)
            connection.ehlo()
        connection.login(mail['user'], os.environ['SMTP_PASSWORD'])
        refused = connection.send_message(message)
        accepted_at = now()
    finally:
        try:
            connection.quit()
        except (OSError, smtplib.SMTPException):
            pass
        finally:
            connection.close()
    return accepted_at, 'partial' if refused else 'sent'


class SurgeAlertDispatcher:
    def __init__(self, cfg, *, send_email=False, cooldown_seconds=180, max_emails_per_day=60,
                 ledger_path=None, reports_dir=None):
        if cooldown_seconds < 0 or max_emails_per_day < 0:
            raise ValueError('邮件冷却与单日上限必须非负')
        self.cfg, self.send_email = cfg, send_email
        self.cooldown = timedelta(seconds=cooldown_seconds)
        self.max_per_day = max_emails_per_day
        self.path = Path(ledger_path or Path(cfg['data_dir']) / 'surge_alerts_ledger.jsonl')
        self.reports = Path(reports_dir or Path(cfg['reports_dir']) / 'surge_demo')
        if send_email:
            settings(cfg, require=True)  # Preflight settings only; no login yet.

    def dispatch(self, bundle):
        clock, day = datetime.fromisoformat(bundle['tick_time']), bundle['day']
        alert_id = clock.strftime('%H%M%S') + '-' + uuid4().hex[:16]
        signals = bundle['signals']
        mode = bundle['mode']
        if self.send_email and mode not in ('snapshot', 'ws'):
            raise DataError('仅实时模式允许邮件投递')
        route = 'smtp' if self.send_email else 'preview'
        live_or_replay = ('live' if mode in ('snapshot', 'ws') else
                          bundle.get('replay_id') or bundle['source'])
        budget_day = now().date().isoformat() if self.send_email else day
        archived = {}
        with ledger_lock(self.path):
            ledger = read_ledger(self.path)
            relevant = [r for r in ledger if r['day'] == day and r.get('delivery_route') == route
                        and r.get('cooldown_group') == live_or_replay and r['email_status'] not in ('cooldown', 'daily_limit')]
            blocked = {key for r in relevant if timedelta(0) <= clock - datetime.fromisoformat(r['tick_time']) < self.cooldown
                       for s in r['signals'] for key in _cooldown_keys(s)}
            eligible = []
            for s in signals:
                keys = _cooldown_keys(s)
                if all(k in blocked for k in keys):
                    continue
                if keys[0].startswith('code:'):
                    s = dict(s, codes=[c for c in s['codes'] if f'code:{c}' not in blocked])
                eligible.append(s)
            status = 'preview'
            sent_at = None
            # SMTP budget is shared by all instruments and both live transports, including failures.
            attempted = sum(r.get('budget_day', r['day']) == budget_day and r.get('delivery_route') == route
                            and (self.send_email or r.get('cooldown_group') == live_or_replay)
                            and r['email_status'] not in ('cooldown', 'daily_limit') for r in ledger)
            if not eligible:
                status = 'cooldown'
            elif attempted >= self.max_per_day:
                status = 'daily_limit'
            else:
                bundle = dict(bundle, signals=eligible, alert_id=alert_id)
                subject, text, html = render_surge_email(bundle, self.cfg)
                folder = self.reports / day
                folder.mkdir(parents=True, exist_ok=True)
                html_path, json_path = folder / (alert_id + '.html'), folder / (alert_id + '.json')
                html_path.write_text(html, encoding='utf-8')
                write_json(json_path, bundle)
                archived = {'html': str(html_path), 'json': str(json_path)}
                if self.send_email:
                    try:
                        sent_at, status = _send(self.cfg, subject, text, html)
                    except (DataError, OSError, smtplib.SMTPException, ValueError):
                        status = 'smtp_error'
            delivery_clock = sent_at or now()
            included = {c for s in eligible or signals for c in s['codes']}
            entries = [r for r in bundle['rankings'] if r['code'] in included and r['price'] is not None]
            row = dict(alert_id=alert_id, day=day, mode=mode, source=bundle['source'], delivery_route=route,
                       cooldown_group=live_or_replay, budget_day=budget_day, trigger_type='+'.join(dict.fromkeys(s['trigger_type'] for s in eligible or signals)),
                       tick_time=bundle['tick_time'], received_at=bundle['received_at'], detect_time=bundle['detect_time'],
                       sent_at=millis(sent_at) if sent_at else None, match_ms=bundle['match_ms'],
                       render_ms=bundle.get('render_ms'), email_status=status,
                       end_to_end_ms=round((delivery_clock - clock).total_seconds() * 1000, 3)
                       if mode in ('snapshot', 'ws') and status not in ('cooldown', 'daily_limit', 'smtp_error') else None,
                       index_000001_pct=bundle['indices'].get(SH_INDEX, {}).get('gain_pct'), signals=eligible or signals,
                       entry_prices={r['code']: r['price'] for r in entries},
                       entry_times={r['code']: r['tick_time'] for r in entries},
                       outcomes={'5m': None, '30m': None, 'close': None}, **archived)
            with self.path.open('a', encoding='utf-8') as stream:
                stream.write(canonical(row) + '\n')
        return row
