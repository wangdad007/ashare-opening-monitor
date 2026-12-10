'use strict';

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const icon = (name, cls = '') => `<svg aria-hidden="true" class="${cls}"><use href="/icons.svg#${name}"/></svg>`;
const number = (value, digits = 0) => value == null || !Number.isFinite(Number(value)) ? '—' : Number(value).toLocaleString('zh-CN', {maximumFractionDigits: digits, minimumFractionDigits: digits});
const knownNumber = value => Number.isFinite(value);
const unit = (value, suffix, digits = 2) => knownNumber(value) ? number(value, digits) + suffix : '—';
const signed = (value, digits = 2) => {
  if (!knownNumber(value)) return '—';
  const shown = Number(value.toFixed(digits)) || 0;
  return `${shown > 0 ? '+' : ''}${number(shown, digits)}%`;
};
const change = (value, digits = 2) => {
  const label = signed(value, digits);
  return `<span class="${label.startsWith('+') ? 'change-up' : label.startsWith('-') ? 'change-down' : 'muted'}">${label}</span>`;
};
const gain = (price, previous) => knownNumber(price) && knownNumber(previous) && previous > 0 ? 100 * (price / previous - 1) : null;
const percent = value => value == null ? '—' : value < 1 && value > .99995 ? '<100%' : `${number(value * 100, value < 1 && value > .999 ? 2 : 1)}%`;
const time = value => {
  if (!value) return '未记录';
  const d = new Date(value);
  return Number.isNaN(d.getTime()) ? '未记录' : d.toLocaleTimeString('zh-CN', {timeZone:'Asia/Shanghai',hour12:false});
};
const dateTime = value => !value ? '未记录' : `${String(value).slice(0,10)} ${time(value)}`;
const state = {data:null, route:'overview', engine:'A', search:'', market:'', candidateStatus:'', candidateRule:'', sort:'status', historyKind:'all', logsLevel:'ALL', logsQuery:'', sequence:0, controller:null, logSequence:0, dialogSequence:0, plotTableOpen:false, plotIndex:null,
  brief:null, briefEngine:'A', briefSearch:'', briefRule:'', briefDirection:'', noticesSequence:0, stateSearch:'', watchOnly:false};
const routes = {
  overview:['监控总览','从开盘采集到双引擎筛选，每一步都有据可查。'],
  premarket:['盘前简报','查看不同指数情景下的触发价与安全压制价，不代表盘中实测或正式公告。'],
  candidates:['双引擎候选','按法定窗口显示规则、压制价和数据时点；盘中提醒不是正式公告。'],
  notices:['公告与台账','核对所选日期的交易所公告，查看当前个股异动状态台账。'],
  evaluations:['前向评估','只读查看收盘后路径评估与实盘冻结统计；演示样本不计入实盘统计。'],
  health:['数据健康','分开检查全市场发现、有效输入和开盘时点验收。'],
  reports:['历史报告','查阅所选日期的留档结果，区分真实报告与合成演示。'],
  logs:['运行日志','查看当前运行目录的最近日志，筛选级别或检索关键字。'],
  settings:['系统配置','只读查看当前运行配置；本页不修改策略或邮件授权。']
};
const phases = {frozen_0935:'09:35 冻结',manual:'手动报告',synthetic_demo:'合成演示',point_in_time_replay:'点时回放'};
const checks = {
  real_window_records:'真实开盘窗口有登记记录', discovery_complete:'全市场发现完整',
  opening_start_observed:'覆盖开盘起点', opening_end_observed:'覆盖开盘窗口终点',
  no_discovery_gap_above_2_seconds:'采集间隔无超过 2 秒的缺口', timestamped_quote_coverage:'带时戳报价覆盖',
  same_window_coverage:'上一交易日同窗分钟覆盖', minute_0933_coverage:'09:33 单分钟覆盖',
  daily_history_coverage:'历史日线覆盖', complete_concept_catalogue:'概念成分目录完整',
  frozen_input_before_cutoff:'冻结输入早于决策截止时间', valid_frozen_report:'冻结报告数据合格',
  preview_by_093510:'09:35:10 前完成预览（历史）', preview_by_0936:'09:36 前完成预览',
  statutory_benchmarks:'法定沪深 A 股基准齐全'
};
const badge = (text, kind = '', glyph = '') => `<span class="badge ${kind}">${glyph ? icon(glyph) : ''}${esc(text)}</span>`;
const empty = (heading, text, glyph = 'database', action = '') => `<div class="empty-state">${icon(glyph)}<h3>${esc(heading)}</h3><p>${esc(text)}</p>${action}</div>`;
const cliHint = (command, label = '复制命令') => `<div class="cli-hint"><code class="code">${esc(command)}</code><button class="button small" data-copy="${esc(command)}">${icon('copy')}${esc(label)}</button></div>`;
const cliCommand = (command, day) => `.venv/bin/python -m ashare_monitor ${command}${day ? ` --date ${day}` : ''}`;
const statusBadge = report => report.synthetic ? badge('合成演示','warn','info') : report.status === 'ok' ? badge('输入合格','good','check') : badge(report.status === 'partial' ? '数据不完整' : '待核验','warn','warning');
const acceptancePassed = value => ['passed','pass','ok'].includes(value?.status);
const qualified = report => report && report.status === 'ok' && !report.synthetic;

async function api(path, signal) {
  const response = await fetch(path, {signal, cache:'no-store'});
  const body = await response.json();
  if (!response.ok) throw new Error(body.error || `读取失败（${response.status}）`);
  return body;
}
function notice() {
  const d = state.data, r = d.report;
  if (!d.database_available) return `<div class="notice info">${icon('database')}<div><strong>尚未找到监控数据库</strong><p>工作台不会创建或迁移数据库。请先按项目说明运行采集，或使用 --runtime-dir 指定已有运行目录。</p>${cliHint(cliCommand('history'))}</div></div>`;
  if (!r) return `<div class="notice info">${icon('info')}<div><strong>所选日期尚无真实研究报告</strong><p>可能尚未开盘、未完成冻结，或该日期仅有演示数据。可以切换日期或在历史报告中查阅；这里不会用演示数据填充。</p>${cliHint(cliCommand('history'))}</div><a class="text-link" href="#reports">查阅留档 ${icon('arrow-right')}</a></div>`;
  const inputLabel = qualified(r) ? '报告输入合格' : r.status === 'partial' ? '报告输入不完整' : '报告输入待核验';
  const acceptanceLabel = d.acceptance ? (acceptancePassed(d.acceptance) ? '开盘验收通过' : '开盘验收未通过') : '尚无开盘验收记录';
  const needsAttention = !qualified(r) || (d.acceptance && !acceptancePassed(d.acceptance));
  return `<div class="notice ${needsAttention ? '' : 'info'}">${icon(needsAttention ? 'warning' : 'shield')}<div><strong>${inputLabel} · ${acceptanceLabel}</strong><p>${r.status === 'partial' ? '法定规则的行情或历史输入存在缺口，零候选不代表全市场没有符合条件的股票。' : '输入状态与独立开盘验收分别展示，均不代表策略收益已通过验证。'}</p></div><a class="text-link" href="#health">检查数据记录 ${icon('arrow-right')}</a></div>`;
}
function stat(label, value, foot, glyph) {
  return `<div class="stat"><div class="stat-label">${icon(glyph)}${esc(label)}</div><div class="stat-value">${value}</div><div class="stat-foot">${esc(foot)}</div></div>`;
}
function coverageRows() {
  const r = state.data.report, a = r?.acquisition || {}, n = r?.expected_stocks, target = a.minute_target_stocks;
  return [
    ['全市场发现',a.discovery_matched ?? r?.received_stocks,a.discovery_expected ?? n,'行情发现，不等于指标齐全'],
    ['带时戳新鲜报价',a.fresh_timestamped_quotes,n,'按报告截止时间检查'],
    ['同窗累计分钟',a.complete_same_window_stocks,target,'09:30—09:33，与上一交易日同比'],
    ['09:33 单分钟',a.complete_minute_0933_stocks,target,'09:33—09:34 完成后可用'],
    ['历史日线',a.complete_daily_history_stocks,target,'不使用当日未来数据']
  ];
}
function coverage() {
  if (!state.data.report) return empty('尚无输入覆盖记录','选取一个有真实报告的日期后，可查看每一类输入的有效覆盖。');
  return `<div class="panel-body">${coverageRows().map(([name,n,total,note]) => {
    const ratio = n == null || total == null || total <= 0 ? null : Math.max(0,Math.min(1,n/total));
    return `<div class="coverage-row" title="${esc(name)}：${number(n)} / ${number(total)}，${esc(note)}"><div class="coverage-label"><span>${esc(name)}</span><strong>${number(n)} <span>/ ${number(total)}</span></strong></div><div class="coverage-track" role="img" aria-label="${esc(name)}覆盖 ${ratio == null ? '未知' : percent(ratio)}"><span class="coverage-fill" style="width:${ratio == null ? 0 : ratio*100}%"></span></div><div class="coverage-foot"><span>${esc(note)}</span><span>${percent(ratio)}</span></div></div>`;
  }).join('')}</div>`;
}
function receiptPlot() {
  const scans = state.data.scans || [], values = scans.filter(s => s.interval != null);
  if (!values.length) return empty('暂无开盘接收间隔','只绘制所选日期 09:30—09:35 的真实留档，不生成模拟走势。','chart');
  const intervals = values.map(s => s.interval), sorted = [...intervals].sort((a,b)=>a-b);
  const median = (sorted[Math.floor((sorted.length-1)/2)] + sorted[Math.ceil((sorted.length-1)/2)])/2;
  const max = Math.max(...intervals), top = Math.max(4,Math.ceil(max/2)*2);
  const width = window.innerWidth <= 650 ? 360 : 710, right = width-42, span = width-84;
  const x = s => 42+(new Date(s.at).getTime()-new Date(`${state.data.day}T09:30:00+08:00`).getTime())/300000*span;
  const y = n => 163-n/top*134;
  const ticks = [0,top/4,top/2,top*3/4,top];
  const line = values.map((s,i)=>`${i?'L':'M'}${x(s).toFixed(2)},${y(s.interval).toFixed(2)}`).join(' ');
  return `<div class="chart-summary"><span><strong>${number(scans.length)}</strong>次留档</span><span><strong>${number(median,2)}</strong>秒中位间隔</span><span><strong>${number(max,2)}</strong>秒最大间隔</span></div>
    <div class="chart" id="receipt-chart"><svg class="plot" viewBox="0 0 ${width} 202" role="img" tabindex="0" aria-label="开盘接收间隔。左右方向键查看数据，Home 和 End 跳至首尾。下方可切换数据表。">
    ${ticks.map(n=>`<line class="grid" x1="42" x2="${right}" y1="${y(n)}" y2="${y(n)}"/><text class="axis-text" x="30" y="${y(n)+3}" text-anchor="end">${number(n,top%4?1:0)}</text>`).join('')}
    <text class="axis-text" x="15" y="17">秒</text>
    ${[0,1,2,3,4,5].map(m=>`<text class="axis-text" x="${42+m*span/5}" y="188" text-anchor="${m===0?'start':m===5?'end':'middle'}">09:${30+m}</text>`).join('')}
    <line class="threshold" x1="42" x2="${right}" y1="${y(2)}" y2="${y(2)}"/><text class="axis-text" x="${right-3}" y="${y(2)-5}" text-anchor="end">2 秒检查线</text>
    <path class="data-line" d="${line}"/><g id="plot-cursor" hidden><line class="crosshair" x1="42" x2="42" y1="24" y2="163"/><circle class="point" r="4" cx="42" cy="163"/></g></svg><div class="chart-tooltip" id="plot-tooltip" role="status" hidden></div></div>
    <div class="chart-footer"><span>后台收到快照的间隔，非行情涨幅<br>2 秒为验收检查线，并非硬性 1 秒承诺</span><button class="button small" data-action="plot-table" aria-expanded="${state.plotTableOpen}" aria-controls="receipt-table">${icon('table')}数据表</button></div>
    <div class="chart-table-wrap" id="receipt-table" ${state.plotTableOpen ? '' : 'hidden'}><table><caption>09:30—09:35 原始留档；首条记录无前序间隔。</caption><thead><tr><th scope="col">接收时间</th><th scope="col">与上次间隔</th></tr></thead><tbody>${scans.map(s=>`<tr><td>${time(s.at)}</td><td>${s.interval == null ? '首条记录' : `${number(s.interval,3)} 秒`}</td></tr>`).join('')}</tbody></table></div>`;
}
const engineName = k => k === 'A' ? '严重异动预警 (A)' : '普通异常波动 (B)';
const benchmarkNames = {'000002.SH':'上证A股', '399107.SZ':'深证A股'};
const ruleOptions = ['S1+', 'S1-', 'S2+', 'S2-', 'S3+', 'S3-', 'A1+', 'A1-', 'A2'];
const alertStatuses = ['已触发', '涨停将触发', '跌停将触发', '盘中临近预警'];
const alertKinds = ['danger', 'warn', 'good', 'blue'];
const alertGlyphs = ['activity', 'warning', 'target', 'info'];
const alertStatus = c => c.alert_status || (c.triggered ? '已触发' : '');
const alertBadge = c => {
  const label = alertStatus(c), i = alertStatuses.indexOf(label);
  return label ? badge(label, alertKinds[i] || '', alertGlyphs[i]) : '—';
};
const statusRank = c => ({'已触发':0, '涨停将触发':1, '跌停将触发':1, '盘中临近预警':2})[alertStatus(c)] ?? 3;
const ruleTags = rules => rules.length ? `<div class="tag-list">${rules.map(rule => badge(rule)).join('')}</div>` : '';
const stockRules = c => c.rules?.length ? c.rules : c.primary_rule ? [c.primary_rule] : [];
const primaryEvent = c => c.events?.find(e => e.rule === c.primary_rule) || c;
const s1Value = n => `<span class="${n >= 4 ? 's1-critical' : n === 3 ? 's1-watch' : ''}">${unit(n, '/4', 0)}</span>`;
const s1Progress = p => `正 ${s1Value(p?.['+'])} · 负 ${s1Value(p?.['-'])}`;
const optionList = (options, current) => options.map(([v,l])=>`<option value="${esc(v)}" ${current===v?'selected':''}>${esc(l)}</option>`).join('');
const ruleFilter = (id, current) => `<select id="${id}" aria-label="按规则筛选">${optionList([['','全部规则'], ...ruleOptions.map(rule=>[rule,rule])],current)}</select>`;
const searchControl = (id, value, label, placeholder) => `<label class="search-control">${icon('search')}<input id="${id}" type="search" aria-label="${label}" placeholder="${placeholder}" value="${esc(value)}"></label>`;
const engineToggle = (view, current, counts) => `<div class="segmented" role="group" aria-label="选择研究引擎">${['A','B'].map(k=>`<button data-engine="${k}" data-engine-view="${view}" aria-pressed="${current===k}">${engineName(k)}${counts ? ` · ${counts[k].length}` : ''}</button>`).join('')}</div>`;
function evidenceTable(headers, rows, label, cls = 'rich-table') {
  return `<div class="table-wrap" tabindex="0" role="region" aria-label="${esc(label)}"><table class="${cls}"><thead><tr>${headers.map(h=>`<th scope="col">${esc(h)}</th>`).join('')}</tr></thead><tbody>${rows.map(row=>`<tr>${row.map(cell=>`<td>${cell}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`;
}
function ruleMeta(r) {
  if (!r?.rules_version) return r ? '旧版留档' : '尚无报告';
  return `规则 ${r.rules_version} · 计算 ${unit(r.compute_ms, ' ms')}`;
}
function safePrices(c, event) {
  const given = c.binding_prices || {};
  const sides = Object.keys(given).length ? given : event.safe_price != null ?
    {[c.primary_rule?.endsWith('-') ? 'lower' : 'upper']:event} : {};
  const prices = ['upper','lower'].filter(side=>sides[side]).map(side=>{
    const b = sides[side];
    return `<div class="bound-line"><span>${side==='upper' ? '最高' : '最低'}安全价</span> <strong class="nowrap">${unit(b.safe_price, ' 元')}</strong><small>安全涨跌 ${signed(b.max_safe_gain_pct)} · 约束 ${esc(b.rule || '—')}</small></div>`;
  }).join('');
  if ((event.rule || c.primary_rule) === 'A2') return `按成交量判定${prices}`;
  return prices || '—';
}
function candidateTable(items, compact = false, modern = false) {
  if (!items.length) return '';
  const legacy = ['历史研究分', '输入覆盖', ...(compact ? [] : ['同窗量比', '所属行业'])];
  const headers = modern ? (compact ? ['状态 / 规则', '安全压制价'] :
    ['状态 / 规则', '现价 / 涨跌幅', '偏离 / 换手', '安全压制价', 'S1 进度', '行业 / 量比']) : legacy;
  const rows = items.map(c=>{
    const f = c.features, q = c.quote, e = primaryEvent(c);
    const row = [`<strong>${esc(c.name || '—')}</strong><small>${esc(c.code || '—')}</small>${!compact && c.cross_reference ? badge(`同见邮件 ${c.cross_reference}`, 'blue') : ''}`];
    if (!modern) return row.concat(number(c.score,2), percent(c.confidence), compact ? [] : [unit(f.volume_ratio_0933, ' 倍'), esc(c.industry || '未记录')]);
    const status = alertBadge(c) + ruleTags(stockRules(c)), safe = safePrices(c, e);
    if (compact) return row.concat(status, safe);
    const a2 = (e.rule || c.primary_rule) === 'A2';
    return row.concat(status,
      `<strong class="quote-price">${number(q.price,2)}</strong> ${change(f.gain_pct ?? gain(q.price,q.pre_close))}<small>涨停 ${number(q.upper_limit,2)}</small>`,
      `${a2 ? `${unit(e.turnover_ratio, '倍', 1)} / ${unit(e.turnover_sum_pct, '%', 1)}` : change(e.deviation_pct,4)}<small>${unit(e.window_length, '日', 0)}</small>`,
      safe, `<span class="nowrap">${s1Progress(c.s1_progress)}</span>`,
      `${esc(c.industry || '未记录')}<small>09:33 量比 ${unit(f.volume_ratio_0933, '倍')}</small>`);
  });
  return evidenceTable(['证券 / 代码', ...headers], rows, '双引擎候选证券');
}
function enginePanel(engine) {
  const r = state.data.report, items = r?.engines[engine];
  return `<section class="panel"><div class="panel-heading"><div class="engine-title"><span class="engine-symbol">${engine}</span><div><h2>${engineName(engine)}</h2><p>${engine==='A' ? 'S1 / S2 / S3' : 'A1 / A2'}</p></div></div>${badge(items ? `${items.length} 只` : '未出报告')}</div>${items?.length ? candidateTable(items.slice(0,3),true,Boolean(r.rules_version)) : empty(items ? '当前留档无提醒' : '等待真实报告',items && !qualified(r) ? '输入尚不完整，不能据此断言全市场无信号。' : '仅显示实际留档结果，不以演示名单代替真实数据。','layers')}<div class="panel-note">${esc(ruleMeta(r))}</div></section>`;
}
function approvalBadge(mail, short = false) {
  const approved = mail.last_preview_approved;
  const text = approved === true ? (short ? '已批准' : '最近预览已批准') : approved === false ? (short ? '未批准' : '最近预览未批准') :
    mail.last_preview_report_id || mail.last_preview_at ? '审批未核验' : '尚无预览留档';
  return badge(text, approved === true ? 'good' : approved === false ? 'warn' : '', approved === true ? 'check' : approved === false ? 'warning' : '');
}
function attemptSummary(attempt) {
  if (!attempt) return '';
  return [attempt.status, attempt.reason, ...['A','B'].filter(k=>attempt[k]).map(k=>`${k}: ${attempt[k]}`)].filter(Boolean).join(' · ');
}
function timeline() {
  const {jobs, mail_status: mail} = state.data;
  const items = [['premarket_brief','开盘准备与简报','09:20—09:29'],['opening_stream','窗口采集','09:30'],['checkpoint_0933','同窗检查点','09:33'],['frozen_0935','冻结报告','09:35'],['mail_attempted','邮件投递','09:36—09:37'],['evaluated','盘后评估','15:15—18:00'],['official_reconcile','公告校准','17:30—18:30']];
  return `<section class="panel"><div class="panel-heading timeline-heading"><div><h2>开盘流程</h2><p>计划时间与实际完成时间分别展示</p></div><div class="tag-list">${badge(mail.email_enabled?'当前邮件配置启用':'当前邮件配置关闭')}${approvalBadge(mail)}</div></div><div class="timeline">${items.map(([key,label,plan])=>{
    const job = jobs[key], stamp = job?.preview_completed_at || job?.at || job?.started_at || job?.checked_at;
    const detail = [];
    if (key==='mail_attempted') {
      if (job) detail.push(attemptSummary(job));
      if (mail.deliveries.length) {
        const latest = ['A','B'].map(k=>mail.deliveries.find(d=>d.engine===k)).filter(Boolean);
        detail.push(`投递留档 ${number(mail.deliveries.length)} 条${latest.length ? ' · '+latest.map(d=>`${d.engine}: ${d.status || '未记录'}`).join(' · ') : ''}`);
      }
    } else if (key==='evaluated' && job) {
      detail.push(knownNumber(job.rows) ? `已完成 ${number(job.rows)} 条` : job.status==='skipped_failed_signal' ? '数据异常已跳过' : job.status);
    }
    const recorded = job ? `实际 ${stamp ? time(stamp) : '已留档，时间未记录'}` : detail.length ? '' :
      key==='mail_attempted' ? '所选日期暂无投递记录' : '尚无完成记录';
    const hasRecord = Boolean(job || (key==='mail_attempted' && mail.deliveries.length));
    return `<div class="timeline-item"><div class="timeline-point">${icon(hasRecord?'check':'clock',hasRecord?'good':'')}</div><strong>${label}</strong><div class="timeline-time">计划 ${plan}</div><small>${esc([recorded,...detail].filter(Boolean).join(' · '))}</small></div>`;
  }).join('')}</div></section>`;
}
function benchmarkStrip(r) {
  if (!Object.keys(r?.benchmarks || {}).length) return '';
  return `<section class="panel benchmark-strip" aria-label="法定基准指数">${Object.entries(benchmarkNames).map(([code, name])=>{
    const q = r.benchmarks[code];
    return `<div class="benchmark-cell"><strong>${name} <small>${code}</small></strong><div><strong class="quote-price">${number(q?.price,2)}</strong>${change(gain(q?.price,q?.pre_close))}</div><time>行情时点 ${time(q?.timestamp)}</time></div>`;
  }).join('')}<div class="benchmark-cell"><span>规则版本 <strong>${esc(r.rules_version || '—')}</strong></span><small>计算耗时 ${unit(r.compute_ms, ' ms')}</small></div></section>`;
}
function briefLabels(brief) {
  return [brief.reconstructed_at && '事后重建', brief.mode === 'demo' && '模拟演示'].filter(Boolean);
}
function premarketBanner(brief) {
  if (!brief?.available) return '';
  const labels = briefLabels(brief);
  return `<div class="notice brief-banner ${labels.length ? '' : 'info'}">${icon('sunrise')}<div><strong>盘前简报：严重异动可达 ${number(brief.A)} 只 · 普通异动可达 ${number(brief.B)} 只${labels.map(l=>badge(l,'warn')).join('')}</strong><p>主板样本 ${number(brief.universe)} 只 · 可达数字按规则条目计，非盘中触发</p></div><a class="text-link" href="#premarket">查看盘前简报 ${icon('arrow-right')}</a></div>`;
}
function observedPanel(r) {
  const pools = r?.observed_pools;
  if (!r || !(r.excluded_total > 0 || pools)) return '';
  return `<section class="panel panel-body evidence-strip" aria-label="样本排除与观察池"><div><h3>样本排除 · ${r.status === 'failed' ? '—' : number(r.excluded_total)} 只</h3>${r.excluded_total > 0 ? `<div class="tag-list">${Object.entries(r.excluded_summary || {}).map(([reason,count])=>badge(`${reason} · ${number(count)}`)).join('')}</div>` : '<p>无逐股排除原因留档。</p>'}</div><div><h3>当日涨停 / 炸板观察池</h3><p>涨停 <strong>${number(r.status === 'failed' ? null : pools?.limit_up_count)}</strong> 只 · 炸板 <strong>${number(r.status === 'failed' ? null : pools?.broken_limit_count)}</strong> 只${pools?.source ? ' · '+esc(pools.source) : ''}</p></div></section>`;
}
function overview() {
  const d = state.data, r = d.report, a = r?.acquisition || {}, brief = d.premarket, sync = d.official_notice_status;
  const modern = Boolean(r?.rules_version), measured = r && r.status !== 'failed';
  const denominator = modern ? r.expected_stocks : a.discovery_expected ?? r?.expected_stocks;
  const samples = modern ? (measured ? r.eligible_stocks : null) : a.discovery_matched ?? r?.received_stocks;
  const engineStat = (k, field, glyph) => {
    if (!r && brief?.available) {
      const prefix = briefLabels(brief).join(' · ');
      return stat(engineName(k), `<small>盘前可达</small> ${number(brief[k])}`, `${prefix ? prefix+' · ' : ''}来自当日盘前简报 · 非盘中触发`, glyph);
    }
    return stat(engineName(k), `${number(measured ? r.engines[k].length : null)} <small>只</small>`, r ?
      `已触发 ${number(measured ? r.summary?.[field+'_triggered'] : null)} · 预警 ${number(measured ? r.summary?.[field+'_warning'] : null)}` : '尚无真实报告', glyph);
  };
  return notice()+benchmarkStrip(r)+`<div class="stats-row">${stat(modern?'有效主板样本':'全市场发现',`${number(samples)} <small>/ ${number(measured || !modern ? denominator : null)}</small>`,modern ? r.history_incomplete_stocks>0 ? `历史参考不完整 ${number(r.history_incomplete_stocks)} 只` : `覆盖 ${percent(denominator>0 && samples!=null ? samples/denominator : null)}` : '仅发现覆盖，不表示全部指标完整','database')}${engineStat('A','severe','activity')}${engineStat('B','ordinary','layers')}${r ? stat('报告决策时点',time(r.asof),`实际入库 ${dateTime(r.created_at)}`,'clock') : stat('公告同步状态',sync?.synced_days ? `<small>已同步</small> ${number(sync.synced_days)} <small>天</small>` : '—',sync?.latest_date ? `最新 ${sync.latest_date}` : '尚无真实报告 · 无公告同步记录','clipboard')}</div>
  ${premarketBanner(brief)}${observedPanel(r)}
  <div class="overview-grid"><section class="panel"><div class="panel-heading"><div><h2>开盘采集节奏</h2><p>09:30—09:35 · 已留档的快照接收间隔</p></div>${badge('真实留档','blue')}</div>${receiptPlot()}</section><section class="panel"><div class="panel-heading"><div><h2>有效输入覆盖</h2><p>各项独立统计，不将缺失补为合格</p></div><a class="text-link" href="#health" aria-label="查看数据健康">${icon('arrow-up-right')}</a></div>${coverage()}</section></div>
  <div class="section-heading"><div><h2>双引擎研究结果</h2><p>保留每个引擎的独立结果与输入限制</p></div><a class="text-link" href="#candidates">查看全部 ${icon('arrow-right')}</a></div><div class="engine-grid">${enginePanel('A')}${enginePanel('B')}</div>
  <div class="section-heading"><h2>时点与任务留痕</h2></div>${timeline()}`;
}
const scenarioHeading = pct => `大盘 ${signed(pct,Number.isInteger(pct) ? 0 : 2)}`;
function scenarioCell(s) {
  if (!s) return '—';
  return `<div class="scenario-cell"><strong title="安全压制价">${unit(s.safe_price,' 元')}</strong><small>触 ${number(s.trigger_price,4)}</small>${s.limit_up_triggers ? badge('涨停触','warn') : ''} ${s.limit_down_triggers ? badge('跌停触','good') : ''}</div>`;
}
function eventDetails(e) {
  const dates = `${esc(e.start || '—')} ~ ${esc(e.end || '—')}`;
  const title = `<h3>${badge(e.rule || '—')} ${alertBadge(e)} <span class="cell-meta">区间 ${dates}（${unit(e.window_length,'有效日',0)}）${e.a1_start ? ` · 绑定 A1 ${esc(e.a1_start)} 起` : ''}</span></h3>`;
  if (e.rule === 'A2') return `<section class="event-card">${title}<p>换手倍数 <strong>${unit(e.turnover_ratio,'倍')}</strong> · 累计换手 <strong>${unit(e.turnover_sum_pct,'%')}</strong> · 当日换手 <strong>${unit(e.today_turnover_pct,'%')}</strong></p><p class="muted">按成交量判定，无固定触发价。</p></section>`;
  const cases = e.scenarios || [];
  return `<section class="event-card">${title}${cases.length ? evidenceTable(cases.map(s=>scenarioHeading(s.index_change_pct)), [cases.map(scenarioCell)], `${e.rule} 指数情景安全压制价`, 'scenario-matrix') : ''}<p class="muted">复合偏离 ${signed(e.deviation_pct,4)} · 窗口基准涨跌 ${signed(e.benchmark_window_pct)} · 精确触发价 ${unit(e.trigger_price,' 元',6)} · 距触发空间 ${signed(e.distance_to_trigger_pct)} ${e.near_boundary ? badge('临近舍入边界','warn','warning') : ''}</p></section>`;
}
function stockDetails(c) {
  const f = c.features;
  if (c.primary_rule) {
    const watch = [['+','正向'],['-','负向']].filter(([side])=>c.s1_progress?.[side]===3);
    return `<details class="stock-detail"><summary>${esc(c.name)} · ${esc(c.code)} · ${esc(alertStatus(c))}</summary>${watch.length ? `<div class="notice">${icon('warning')}<div><strong>S1 ${watch.map(([,label])=>label).join('、')}已达 3/4</strong><p>留意第 4 次同向 A1；盘中提醒不等于正式公告。</p></div></div>` : ''}
    <p>法定基准 ${esc(c.benchmark_code || '—')} ${change(c.benchmark_change_pct)}${c.cross_reference ? ' · 同见邮件 '+esc(c.cross_reference) : ''}</p>${(c.events?.length ? c.events : [c]).map(eventDetails).join('')}
    <p class="context-line">09:33 同窗 ${unit(f.volume_ratio_0933,'倍')} / 单分钟量比 ${unit(f.minute_0933_ratio,'倍')} · 行业 ${esc(c.industry || '—')} · 概念 ${esc(c.concepts?.join('、') || '—')} · 产业链 ${esc(c.chains?.join('、') || '—')}</p>
    ${(f.catalysts || []).map(cat=>`<p class="context-line"><strong>催化</strong> ${esc([cat.title,cat.source,cat.published_at].filter(Boolean).join(' · ') || '—')}</p>`).join('')}</details>`;
  }
  return `<details class="stock-detail"><summary>${esc(c.name)} · ${esc(c.code)} · ${unit(c.score,' 分')}</summary><p>输入覆盖 ${percent(c.confidence)} · ${esc(c.industry || '行业未记录')}${c.leader_name ? ` · 触发龙头 ${esc(c.leader_name)}` : ''}</p><div class="score-grid">${Object.entries(c.breakdown || {}).map(([label,value])=>`<div><span>${esc(label)}</span><strong>${number(value.points,2)} / ${number(value.maximum)}</strong></div>`).join('')}</div><p>概念：${esc(c.concepts?.join('、') || '未记录')}</p><p>缺失项：${esc(f.missing?.join('、') || '无已标记缺失项；以原始报告为准')}</p></details>`;
}
function candidates() {
  const r = state.data.report, legacy = r && !r.rules_version;
  const filters = legacy ? `<select id="market-filter" aria-label="按市场筛选">${optionList([['','全部市场'],['MAIN','主板'],['CHINEXT','创业板'],['STAR','科创板'],['BSE','北交所']],state.market)}</select>` :
    `<select id="status-filter" aria-label="按状态筛选">${optionList([['','全部状态'], ...alertStatuses.map(l=>[l,l])],state.candidateStatus)}</select>${ruleFilter('rule-filter',state.candidateRule)}`;
  return notice()+`<div class="toolbar">${engineToggle('candidates',state.engine,r?.engines)}<span class="toolbar-spacer"></span>${searchControl('candidate-search',state.search,'搜索证券名称或代码','搜索名称或代码')}${filters}<select id="candidate-sort" aria-label="候选排序">${optionList([['status','先显示已触发'],['code','按证券代码排序']],state.sort)}</select></div><section class="panel" id="candidate-results">${candidateResults()}</section>`;
}
const matchesStock = (c, q) => `${c.code || ''} ${c.name || ''}`.toLowerCase().includes(q.trim().toLowerCase());
function candidateResults() {
  const r = state.data.report;
  if (!r) return empty('所选日期尚无真实候选报告','切换日期或查阅历史报告。演示名单不会自动混入研究结果。','layers');
  const modern = Boolean(r.rules_version);
  const matches = c => modern ? (!state.candidateStatus || alertStatus(c)===state.candidateStatus) && (!state.candidateRule || stockRules(c).includes(state.candidateRule)) : !state.market || c.market===state.market;
  const items = r.engines[state.engine].filter(c=>matches(c) && matchesStock(c,state.search)).sort((a,b)=>state.sort==='code' ? (a.code || '').localeCompare(b.code || '') : statusRank(a)-statusRank(b));
  const filtered = state.search || (modern ? state.candidateStatus || state.candidateRule : state.market);
  if (!items.length) return empty(filtered ? '没有匹配的候选' : '当前报告未筛出候选', filtered ? '请调整搜索或筛选条件。' : !qualified(r) ? '报告输入不完整，不能据此判断全市场没有符合条件的股票。请先检查数据健康。' : '本引擎未在当前输入与阈值下筛出候选；这不是投资结论。','search');
  return `<div class="panel-heading"><h2>${engineName(state.engine)} · ${items.length} 个匹配候选</h2>${statusBadge(r)}</div><div class="panel-body muted"><small>${esc(ruleMeta(r))}。${modern ? '展开下方条目查看法定窗口与指数情景。' : '展开下方条目查看研究分解；评分不代表概率。'}</small></div>${candidateTable(items,false,modern)}${items.map(stockDetails).join('')}`;
}
function viewLoading(label) {
  return `<section class="panel"><p class="loading-copy" role="status">正在读取${label}…</p></section>`;
}
const premarket = () => `<div id="premarket-view">${viewLoading('盘前简报')}</div>`;
const notices = () => `<div id="notices-view">${viewLoading('公告与台账')}</div>`;
const previewBriefButton = brief => brief.html_available ? `<button class="button preview-action" data-brief-preview="${esc(brief.day)}">${icon('file')}预览独立 HTML 简报</button>` : '';
function briefWarning(brief) {
  return briefLabels(brief).map(label=>`<div class="notice">${icon('warning')}<div><strong>${label === '模拟演示' ? '模拟演示：数据与证券均为虚构' : '事后重建：非盘前实测'}</strong><p>${label === '模拟演示' ? '不得作为真实盘前观察或盘中信号使用。' : `${esc(brief.note || '仅为事后推算的盘前情景。')} 重建时间：${esc(dateTime(brief.reconstructed_at))}。`}</p></div></div>`).join('');
}
function premarketView(b) {
  if (!b.available) return `<section class="panel">${empty('所选日期尚无盘前简报 JSON',b.html_available ? '独立 HTML 仍可预览；无 JSON 时不显示可达数量。' : '可在终端生成情景简报。工作台只读已有留档，不运行采集任务。','sunrise',cliHint(cliCommand('premarket-brief',b.day))+previewBriefButton(b))}</section>`;
  return briefWarning(b)+`<div class="stats-row">${stat('主板评估样本',`${number(b.universe)} <small>只</small>`,'简报评估范围','database')}${stat('严重异动可达 (A)',number(b.engines.A.length),'可达条目 · 同一证券可能有多条规则','activity')}${stat('普通异动可达 (B)',number(b.engines.B.length),'可达条目 · 非盘中触发','layers')}${stat('规则版本 / 情景数',`<span class="version-value">${esc(b.rules_version || '—')}</span> <small>/ ${number(b.scenarios.length)} 个</small>`,'大盘变动情景','sunrise')}</div>
    <div class="toolbar">${engineToggle('premarket',state.briefEngine,b.engines)}<span class="toolbar-spacer"></span>${searchControl('brief-search',state.briefSearch,'搜索盘前简报证券名称或代码','搜索名称或代码')}${ruleFilter('brief-rule',state.briefRule)}<select id="brief-direction" aria-label="按触发方向筛选">${optionList([['','全部方向'],['limit_up_triggers','涨停可触'],['limit_down_triggers','跌停可触']],state.briefDirection)}</select>${previewBriefButton(b)}</div>
    <section class="panel" id="premarket-results">${premarketResults()}</section>`;
}
function premarketResults() {
  const b = state.brief;
  const items = b.engines[state.briefEngine].filter(c=>matchesStock(c,state.briefSearch) &&
    (!state.briefRule || c.rule===state.briefRule) && (!state.briefDirection || c.scenarios.some(s=>s[state.briefDirection])));
  if (!items.length) {
    const filtered = state.briefSearch || state.briefRule || state.briefDirection;
    return empty(filtered ? '没有符合筛选条件的盘前条目' : '本引擎在简报中无可达条目',filtered ? '请调整搜索、规则或触发方向。' : '仅反映本简报样本和已配置情景，不代表盘中没有触发。','sunrise');
  }
  const cases = b.scenarios;
  const headers = ['证券 / 代码', '法定基准', '规则', 'S1 正 / 负', ...cases.map(scenarioHeading)];
  const rows = items.map(c=>[
    `<strong>${esc(c.name || '—')}</strong><small>${esc(c.code || '—')}</small>`,
    `${esc(c.benchmark_code || '—')}<small>${esc(benchmarkNames[c.benchmark_code] || '')}</small>`,
    badge(c.rule || '—'), `<span class="nowrap">${s1Progress(c.s1_progress)}</span>`,
    ...cases.map(pct=>scenarioCell(c.scenarios.find(s=>s.index_change_pct === pct)))
  ]);
  return `<div class="panel-heading"><div><h2>${items.length} 条匹配情景记录</h2><p>单元格依次为安全压制价、触发价及涨跌停可达标记。压制价不是交易指令。</p></div></div><div class="evidence-results">${evidenceTable(headers,rows,'盘前指数情景')}</div>`;
}
async function loadPremarket() {
  const seq = state.sequence, day = state.data.day;
  const brief = await api(`/api/premarket?day=${encodeURIComponent(day)}`,state.controller.signal);
  if (seq!==state.sequence || state.route!=='premarket') return;
  state.brief = brief;
  $('#premarket-view').innerHTML = premarketView(brief);
}
function showBriefPreview(day) {
  const dialog = $('#report-dialog'), b = state.brief;
  state.dialogSequence++;
  $('#dialog-title').textContent = '盘前简报 · HTML 预览';
  $('#dialog-subtitle').textContent = `${day} · 独立留档，仅查看`;
  $('#dialog-content').innerHTML = `${b?.available ? briefWarning(b) : '<p class="data-count">无 JSON 元数据可核验，请以留档自身标注为准。</p>'}<iframe title="独立盘前简报 · ${esc(day)}" sandbox src="/preview/premarket/${encodeURIComponent(day)}"></iframe>`;
  dialog.showModal();
}
function syncHint(day) { return cliHint(cliCommand('sync-notices',day)); }
function reconciliation(data) {
  const job = data.reconcile, comp = job?.comparison;
  if (!comp) return `<div class="panel-body"><div class="notice info">${icon('info')}<div><strong>所选日期无可用对账比较</strong><p>后台计划于交易日 17:30–18:30 同步公告；有合格规则版本的 09:35 冻结结果时才生成比较。终端可单独同步公告，不会补造盘中报告。</p>${syncHint(data.day)}</div></div></div>`;
  const pairs = (label, list, kind) => `<div><h3>${label}</h3>${list.length ? `<div class="tag-list">${list.map(([code,rule])=>badge(`${code} · ${rule}`,kind)).join('')}</div>` : '<p class="cell-meta">无记录</p>'}</div>`;
  return `<div class="panel-body"><div class="tag-list">${badge(`TP 匹配 ${number(comp.tp)}`,'good')}${badge(`FN 漏报 ${number(comp.fn)}`,'warn')}${badge(`FP 误报 ${number(comp.fp)}`,'danger')}</div>
    <p class="cell-meta">${esc(job.comparison_source || '对账来源未记录')} · 盘中时点与正式认定不同，差异不一定是计算错误。</p>
    <div class="reconcile-blocks">${pairs('FN · 公告有、盘中无',comp.missing,'warn')}${pairs('FP · 盘中有、公告无',comp.extra,'danger')}
    <div><h3>A3 / S4 兜底公告</h3>${comp.catch_all_notices.length ? evidenceTable(['日期 / 证券','规则','来源','摘录'],comp.catch_all_notices.map(n=>[
      `${esc(n.day || '—')}<small>${esc(n.code || '—')} · ${esc(n.name || '—')}</small>`,badge(n.rule || '—'),esc(n.source || '—'),`<span class="context-line">${esc(n.excerpt || '—')}</span>`
    ]),'兜底公告') : '<p class="cell-meta">无记录</p>'}</div></div><p class="cell-meta">各类明细最多显示 50 项。</p></div>`;
}
function noticeRows(data) {
  if (!data.notices.length) {
    return data.status.day_synced ? empty('当日已同步，无符合主板非ST规则公告','该日期已登记同步结果。','clipboard') :
      empty('当日尚未同步官方公告','无同步记录不等于当日没有公告。可在终端同步，再刷新本页。','clipboard',syncHint(data.day));
  }
  return evidenceTable(['证券 / 代码','规则','异常区间','累计偏离','来源','公告摘录'],data.notices.map(n=>[
    `<strong>${esc(n.name || '—')}</strong><small>${esc(n.code || '—')}</small>`,badge(n.rule || '—'),
    `<span class="nowrap">${esc(n.start || '—')} ~ ${esc(n.end || '—')}</span>`,change(n.pct,4),esc(n.source || '—'),
    `<div class="context-line">${esc(n.excerpt || '—')}</div>`
  ]),'所选日期官方公告','rich-table notice-table');
}
function stateRows(data) {
  if (!data.states.length) {
    const filtered = state.stateSearch || state.watchOnly;
    return empty(filtered ? '没有匹配的个股状态' : '尚无个股状态留档',filtered ? '请调整代码搜索或取消警戒筛选。' : '台账会在公告同步或已有状态导入后显示。','clipboard');
  }
  const days = entries => entries.map(([day])=>day).join('、') || '—';
  const rows = data.states.map(s=>[
    `<strong class="code">${esc(s.code)}</strong>`,s1Value(s.s1_plus_count),s1Value(s.s1_minus_count),
    ...['ord_reset_day','sev_reset_day','s1_reset_day','s3_reset_day'].map(k=>esc(s[k] || '—')),
    `<div class="state-days"><div>正 ${esc(days(s.a1_plus_days))}</div><div>负 ${esc(days(s.a1_minus_days))}</div></div>`
  ]);
  return `<p class="data-count panel-body">显示 ${number(rows.length)} 只 · 按 S1 进度、清零日与证券代码排序，最多 500 只</p>${evidenceTable(['证券代码','S1 正向','S1 负向','普通异动清零日','S2 清零日','S1 清零日','S3 清零日','有效 A1 触发日'],rows,'个股异动状态台账')}`;
}
function noticesView(data) {
  const s = data.status;
  const count = value => data.database_available ? number(value) : '—';
  const recent = data.synced_recent_days;
  return `${!data.database_available ? `<div class="notice info">${icon('database')}<div><strong>尚未找到监控数据库</strong><p>工作台不会创建或迁移数据库；公告、对账与台账暂无数据可读。</p></div></div>` : ''}
    <div class="stats-row">${stat('已同步交易日',`${count(s.synced_days)} <small>天</small>`,s.latest_date ? `最新 ${s.latest_date}` : '暂无同步记录','calendar')}${stat('当日官方公告',`${number(s.day_notice_count)} <small>条</small>`,s.day_synced ? '当日已同步' : '当日尚未同步','clipboard')}${stat('异动状态台账',`${count(s.total_states)} <small>只</small>`,'当前运行库 · 不按所选日期回溯','database')}${stat('S1 3/4 警戒池',`${count(s.s1_watch_count)} <small>只</small>`,'同向有效 A1 ≥ 3 次（含 4/4）','warning')}</div>
    ${recent.length ? `<section class="panel panel-body sync-strip"><h2>最近已同步日期</h2><div class="sync-days">${recent.map(r=>`<button id="synced-${esc(r.day)}" class="button small ${r.day===data.day ? 'active-day' : ''}" data-select-day="${esc(r.day)}" ${r.day===data.day ? 'aria-current="date"' : ''} aria-label="${esc(r.day)}，${number(r.notice_count)} 条公告">${esc(r.day.slice(5))} (${number(r.notice_count)}条)</button>`).join('')}</div></section>` : ''}
    <div class="section-heading"><h2>盘中提醒 vs 官方公告对账</h2></div><section class="panel">${reconciliation(data)}</section>
    <div class="section-heading"><h2>当日官方公告明细</h2></div><section class="panel">${noticeRows(data)}</section>
    <div class="section-heading"><div><h2>个股异动状态台账</h2><p>当前台账，不是所选日期的历史快照。</p></div></div><div class="toolbar">${searchControl('state-search',state.stateSearch,'搜索台账证券代码','搜索证券代码')}<label class="check-control"><input type="checkbox" id="state-watch-only" ${state.watchOnly ? 'checked' : ''}>仅看 S1 3/4 警戒</label></div>
    <section class="panel" id="state-results" aria-busy="false">${stateRows(data)}</section>`;
}
async function loadNotices(statesOnly = false) {
  const seq = ++state.noticesSequence, routeSeq = state.sequence, day = state.data.day;
  const target = $('#state-results');
  if (statesOnly) target?.setAttribute('aria-busy','true');
  try {
    const data = await api(`/api/notices?day=${encodeURIComponent(day)}&q=${encodeURIComponent(state.stateSearch.trim())}&watch_only=${state.watchOnly ? 1 : 0}`,state.controller.signal);
    if (seq!==state.noticesSequence || routeSeq!==state.sequence || state.route!=='notices') return;
    if (statesOnly && target) target.innerHTML = stateRows(data);
    else $('#notices-view').innerHTML = noticesView(data);
  } finally {
    if (seq===state.noticesSequence) target?.setAttribute('aria-busy','false');
  }
}
function health() {
  const d=state.data, a=d.acceptance, r=d.report;
  const checksHtml = a?.checks ? Object.entries(checks).map(([key,label])=>{
    const value=a.checks[key], known=typeof value==='boolean';
    return `<div class="check-row"><span>${icon(value===true?'check':known?'close':'clock',value===true?'good':known?'warn':'')}${esc(label)}</span>${badge(known?(value?'通过':'未通过'):'未检查',value?'good':known?'warn':'')}</div>`;
  }).join('') : empty('尚无独立开盘验收记录','报告输入状态不等同于开盘验收。此页不会自动启动验收或采集任务。','shield');
  return notice()+`<div class="detail-grid"><section class="panel"><div class="panel-heading"><div><h2>有效输入覆盖</h2><p>报告决策时点 ${r?dateTime(r.asof):'未记录'}</p></div>${r?statusBadge(r):badge('暂无报告')}</div>${coverage()}<div class="panel-note">分钟与历史数据的目标池可能小于全市场发现池；分母分别来自原报告。</div></section><section class="panel"><div class="panel-heading"><div><h2>验收观测摘要</h2><p>仅统计后台验收已登记的生产采集</p></div>${badge(a?(acceptancePassed(a)?'通过':'未通过'):'未验收',a?(acceptancePassed(a)?'good':'warn'):'',a?'shield':'clock')}</div><div class="panel-body"><dl>${settingRow('验收检查时间',dateTime(a?.checked_at))}${settingRow('登记快照数',number(a?.scan_count))}${settingRow('首条接收',time(a?.first_received_at))}${settingRow('最后接收',time(a?.last_received_at))}${settingRow('中位间隔',a?.median_receive_interval_seconds == null?'—':`${number(a.median_receive_interval_seconds,3)} 秒`)}${settingRow('最大间隔',a?.max_receive_interval_seconds == null?'—':`${number(a.max_receive_interval_seconds,3)} 秒`)}</dl></div></section></div>
    <div class="section-heading"><div><h2>开盘验收清单</h2><p>输入完整性、时间边界和预览时效分别检查</p></div></div><section class="panel"><div class="panel-body checks-grid">${checksHtml}</div></section>
    <div class="section-heading"><div><h2>报告中的数据问题</h2><p>保留来源返回的缺口与错误，不以估算填补</p></div></div><section class="panel">${r?.warnings?.length ? `<div class="panel-body"><ul>${r.warnings.map(w=>`<li>${esc(w)}</li>`).join('')}</ul></div>`:''}${r?.recent_errors?.length ? `<div class="table-wrap"><table><thead><tr><th>时间</th><th>代码 / 字段</th><th>数据问题</th></tr></thead><tbody>${r.recent_errors.map(e=>`<tr><td class="nowrap">${time(e.at)}</td><td>${esc(e.code)}<small>${esc(e.field)}</small></td><td>${esc(e.error)}</td></tr>`).join('')}</tbody></table></div>`:empty('暂无已留档的问题明细','没有错误明细不等于所有输入已通过检查，以覆盖和验收结果为准。','info')}</section><div id="health-diagnostics">${viewLoading('历史覆盖与股票池审计')}</div>`;
}
const evidenceText = value => esc(value ?? '—');
const reportButton = id => /^[a-f0-9]{16}$/.test(id ?? '') ?
  `<button class="button small code" data-report="${id}" aria-label="查看报告 ${id}">${id}</button>` : evidenceText(id);
const sectionHeading = (title, note = '') => `<div class="section-heading"><div><h2>${esc(title)}</h2>${note ? `<p>${esc(note)}</p>` : ''}</div></div>`;
const phaseName = phase => phases[phase] || phase || '未记录';
const evaluations = () => `<div id="evaluations-view">${viewLoading('前向评估')}</div>`;
function evaluationGroups(rows, forward) {
  const headers = forward ? ['引擎','规则 / 分组','市场环境','样本数','触及涨停率','后续达标率'] :
    ['引擎','规则 / 分组','样本数','涨停命中率','达标率','信号后均最高涨幅','均最大回撤上界'];
  return evidenceTable(headers, rows.map(r=>[
    evidenceText(r.engine), evidenceText(r.band), ...(forward ? [evidenceText(r.environment)] : []),
    number(r.samples), percent(r.limit_hit_rate), percent(r.follow_success_rate),
    ...(forward ? [] : [signed(r.mean_highest_after_signal_pct), unit(r.mean_drawdown_upper_pct,'%')])
  ]), forward ? '真实冻结分组统计' : '本报告分组统计', 'rich-table evaluation-data-table');
}
function forwardStatistics(stats) {
  const label = {database:'运行库实时汇总',file:'forward-statistics.json',none:'暂无统计'}[stats.stats_source];
  return `${sectionHeading('实盘冻结长期前向统计','跨交易日汇总，不随所选日期改变。')}<div class="notice info">${icon('info')}<div><strong>统计来源：${esc(label)}${stats.generated_at ? ' · '+esc(dateTime(stats.generated_at)) : ''}</strong><p>仅统计真实 09:35 冻结报告的最新一次后续评估；排除演示、手动及轮询留档。这不是经过核验的回测，也不是可成交收益。</p>${stats.stats_source==='file' && stats.note ? `<p>${esc(stats.note)}</p>` : ''}</div></div>
    <div class="stats-row">${stat('真实冻结报告',number(stats.frozen_reports),stats.failed_reports>0 ? `其中数据失败 ${number(stats.failed_reports)} 份` : '仅限真实 09:35 冻结留档','file')}${stat('已完成评估',number(stats.evaluated_reports),'已有评估结果，可能仍有股票待补全','check')}${stat('待补全评估',number(stats.pending_reports),'含尚未评估或仍缺后续路径的报告','clock')}${stat('无候选交易日',number(stats.no_candidate_days),'不含数据失败留档','calendar')}</div>
    <section class="panel">${stats.summary.length ? evaluationGroups(stats.summary,true) : empty('暂无可汇总的分组样本','可在终端查看或生成实盘冻结统计。工作台不会创建或更新统计文件。','chart',cliHint(cliCommand('statistics')))}</section>`;
}
const boolBadge = (value, yes, no) => value === true ? badge(yes,'good','check') : value === false ? badge(no) : '—';
const evalBadge = (r, short = false) => r.synthetic ? badge(short?'合成演示':'合成演示评估','warn','info') : badge(short?'真实':'真实评估','blue','check');
function evaluationCard(r) {
  const range = (a,b,suffix) => a == null && b == null ? '—' : `${unit(a,suffix)} ~ ${unit(b,suffix)}`;
  return `<section class="panel evaluation-card"><div class="panel-heading stack-heading"><div><h3>${esc(r.day)} · ${esc(phaseName(r.phase))}</h3><p>评估时间 ${esc(dateTime(r.evaluated_at))}${r.source ? ' · '+esc(r.source) : ''}</p></div><div class="tag-list">${evalBadge(r)}${r.point_in_time_report_evaluated==null ? badge('点时核验未记录') : boolBadge(r.point_in_time_report_evaluated,'点时路径已评估','点时路径未完整评估')}${reportButton(r.report_id)}</div></div>
    ${r.summary.length ? `<div class="evidence-results"><h3 class="evidence-label">分组统计</h3>${evaluationGroups(r.summary,false)}</div>` : ''}
    <div class="evidence-results"><h3 class="evidence-label">逐股路径评估 <small>最多显示 200 条</small></h3>${r.rows.length ? evidenceTable(['引擎','证券代码','规则 / 分组','触及涨停','相对昨收最高','信号后最高','最大回撤区间（下界 ~ 上界）','首次触涨停耗时（下界 ~ 上界）','达标'],r.rows.map(x=>[
      evidenceText(x.engine),evidenceText(x.code),evidenceText(x.band ?? x.primary_rule ?? x.score_band),boolBadge(x.hit_limit,'是','否'),signed(x.highest_gain_from_preclose_pct),signed(x.highest_gain_after_signal_pct),
      `<span class="nowrap">${range(x.max_drawdown_lower_pct,x.max_drawdown_upper_pct,'%')}</span>`,`<span class="nowrap">${range(x.minutes_to_limit_lower,x.minutes_to_limit_upper,' 分钟')}</span>`,boolBadge(x.follow_success,'达标','未达标')
    ]),'逐股路径评估','rich-table evaluation-data-table evaluation-table') : '<p class="evidence-label cell-meta">本次留档没有已评估的逐股记录。</p>'}</div>
    ${r.pending.length ? `<div class="evidence-results"><h3 class="evidence-label">未补全路径 <small>最多显示 100 条</small></h3>${evidenceTable(['引擎','证券代码','未补全原因'],r.pending.map(x=>[evidenceText(x.engine),evidenceText(x.code),evidenceText(x.reason)]),'未补全路径')}</div>` : ''}
    ${r.notes.length ? `<ul class="panel-note evaluation-notes">${r.notes.map(n=>`<li>${esc(n)}</li>`).join('')}</ul>` : ''}</section>`;
}
function evaluationView(data) {
  const recentTable = data.recent.length ? evidenceTable(['日期','报告编号','类型 / 来源','模式','已评估 / 待补全','评估时间'],data.recent.map(r=>[
    `<button class="button small" data-select-day="${esc(r.day)}" ${r.day===data.day ? 'aria-current="date"' : ''}>${esc(r.day)}</button>`,reportButton(r.report_id),
    `${esc(phaseName(r.phase))}<small>${esc(r.provider || '来源未记录')}</small>`,evalBadge(r,true),`${number(r.rows_count)} / ${number(r.pending_count)}`,esc(dateTime(r.evaluated_at))
  ]),'最近已评估报告','rich-table evaluation-data-table') : empty('暂无最近评估留档',data.database_available ? '当前运行库未找到关联报告的评估。' : '未找到运行数据库；统计文件不包含逐份评估记录。','file');
  return forwardStatistics(data.forward_stats)+sectionHeading('所选日期评估明细',`${data.day} · 每份报告仅展示最新评估，最多 20 份。`)+
    (data.day_evaluations.length ? data.day_evaluations.map(evaluationCard).join('') :
      `<section class="panel">${empty('所选日期暂无评估留档','替换为已有真实冻结报告编号，在收盘后从终端补采路径。此页面不会触发数据采集。','chart',cliHint(cliCommand('collect-outcomes --report-id <REPORT_ID>')))}</section>`)+
    sectionHeading('最近已评估报告','跨日期按最新入库顺序展示，最多 30 份。选择日期可查看当日评估。')+`<section class="panel">${recentTable}</section>`;
}
async function loadEvaluations() {
  const seq = state.sequence;
  const data = await api(`/api/evaluations?day=${encodeURIComponent(state.data.day)}`,state.controller.signal);
  if (seq===state.sequence && state.route==='evaluations') $('#evaluations-view').innerHTML = evaluationView(data);
}
function reports() {
  return `<div class="toolbar"><div class="data-count">所选日期 ${esc(state.data.day)} · 最多读取 200 份留档</div><span class="toolbar-spacer"></span><select id="history-kind" aria-label="筛选报告类型"><option value="all">全部类型（含已标记演示）</option><option value="real">仅非演示报告</option><option value="demo">仅合成演示</option></select></div><section class="panel" id="report-results"><p class="loading-copy">正在读取报告列表…</p></section>`;
}
async function loadReports() {
  const seq=state.sequence, kind=state.historyKind;
  const list=await api(`/api/reports?day=${encodeURIComponent(state.data.day)}`,state.controller.signal);
  if (seq!==state.sequence||state.route!=='reports'||kind!==state.historyKind) return;
  const rows=list.filter(r=>kind==='all'||(kind==='demo' ? r.synthetic : !r.synthetic));
  $('#history-kind').value=state.historyKind;
  $('#report-results').innerHTML=rows.length ? `<div class="table-wrap"><table><caption>手动报告不等于按时冻结。合成演示不代表真实证券信号。</caption><thead><tr><th scope="col">报告编号</th><th scope="col">留档时间</th><th scope="col">报告类型</th><th scope="col">输入状态</th><th scope="col">候选 A / B</th><th scope="col">操作</th></tr></thead><tbody>${rows.map(r=>`<tr><td class="code">${esc(r.id)}</td><td class="nowrap">${time(r.created_at)}</td><td>${esc(phases[r.phase]||r.phase)}<small>${esc(r.provider)}</small></td><td>${statusBadge(r)}</td><td class="nowrap">${number(r.A)} / ${number(r.B)}</td><td><button class="button small" data-report="${esc(r.id)}">查看报告 ${icon('chevron-right')}</button></td></tr>`).join('')}</tbody></table></div>` : empty('没有匹配的留档报告','请选择另一个日期或调整报告类型。工作台只读取已有报告，不在这里创建。','file');
}
function logs() {
  return `<div class="notice info">${icon('info')}<div><strong>这里是当前运行日志，不按页面日期筛选</strong><p>最多读取文件末尾 256 KB，显示最近 200 条匹配记录。邮箱、凭据和地址已在接口脱敏。</p></div></div><div class="toolbar"><select id="log-level" aria-label="按日志级别筛选">${[['ALL','全部级别'],['INFO','INFO · 信息'],['WARNING','WARNING · 警告'],['ERROR','ERROR · 错误'],['CRITICAL','CRITICAL · 严重'],['DEBUG','DEBUG · 调试']].map(([v,l])=>`<option value="${v}" ${state.logsLevel===v?'selected':''}>${l}</option>`).join('')}</select><label class="search-control">${icon('search')}<input id="log-query" aria-label="搜索运行日志" placeholder="检索日志关键字" value="${esc(state.logsQuery)}"></label><span class="toolbar-spacer"></span><span class="muted"><small>新记录在前</small></span></div><section class="panel" id="log-results"><p class="loading-copy">正在读取日志…</p></section>`;
}
async function loadLogs() {
  const seq=++state.logSequence, routeSeq=state.sequence;
  const data=await api(`/api/logs?level=${encodeURIComponent(state.logsLevel)}&q=${encodeURIComponent(state.logsQuery)}`,state.controller.signal);
  if(seq!==state.logSequence||routeSeq!==state.sequence||state.route!=='logs') return;
  $('#log-results').innerHTML=data.rows.length ? `<div class="log-list">${data.rows.map(row=>`<div class="log-entry"><time>${esc(row.at||'时间未标记')}</time>${badge(row.level,['ERROR','CRITICAL'].includes(row.level)?'danger':row.level==='WARNING'?'warn':'')}<p>${esc(row.message)}</p></div>`).join('')}</div>` : empty(data.file_available?'没有匹配日志':'尚未找到日志文件',data.file_available?'调整级别或搜索关键字后重试。':'工作台只读 monitor.log，不会创建日志文件。','terminal');
}
function evidenceRow(label, html) { return `<div class="setting-row"><dt>${esc(label)}</dt><dd>${html}</dd></div>`; }
function settingRow(label,value) { return evidenceRow(label, esc(value)); }
function mailStatusPanel(mail, day) {
  const deliveryStatus = s => badge(s || '未记录', {sent:'good',sending:'blue',uncertain:'danger'}[s] || '',
    {sent:'check',sending:'clock',uncertain:'warning'}[s] || '');
  return `<section class="panel batch-panel"><div class="panel-heading stack-heading"><div><h2>邮件审批与投递状态</h2><p>审批为当前留档；投递记录限所选日期 ${esc(day)}。</p></div>${approvalBadge(mail)}</div>
    <div class="panel-body"><dl>${settingRow('正式邮件配置',mail.email_enabled?'启用 · 仍须满足发送保护条件':'关闭')}
    ${evidenceRow('最近预览审批状态',approvalBadge(mail,true))}
    ${evidenceRow('最近一次预览',mail.last_preview_report_id ? `${reportButton(mail.last_preview_report_id)} <span class="cell-meta">${esc(dateTime(mail.last_preview_at))}</span>` : esc(dateTime(mail.last_preview_at)))}
    ${settingRow('审批库留档',`${number(mail.approval_count)} 条${mail.latest_approved_at ? ' · 最近批准 '+dateTime(mail.latest_approved_at) : ''}`)}
    ${settingRow(`所选日期 (${day}) 投递尝试`,attemptSummary(mail.attempt) || (mail.attempt?'已留档，未记录结果':'暂无尝试留档'))}</dl>
    <p class="cell-meta">基于最近一次预览指纹核对，不校验当前配置。若修改配置、模板或环境变量收件人，须重新 <code>preview</code> 并执行 <code>approve-preview --confirm</code>。</p>
    ${mail.last_preview_approved!==true ? cliHint(cliCommand('approve-preview --confirm')) : ''}</div>
    <h3 class="evidence-label">所选日期 (${esc(day)}) 投递记录</h3>${mail.deliveries.length ? evidenceTable(['引擎','投递状态','报告编号','更新时间'],mail.deliveries.map(d=>[
      evidenceText(d.engine),deliveryStatus(d.status),reportButton(d.report_id),esc(dateTime(d.updated_at))
    ]),'所选日期投递记录') : '<p class="evidence-label cell-meta">所选日期暂无投递记录。</p>'}</section>`;
}
function settings() {
  const s=state.data.settings;
  return `<div class="notice info">${icon('shield')}<div><strong>只读模式，不能从网页更改运行配置</strong><p>此页读取当前配置的安全字段，不提供密钥、SMTP 凭据或收件地址。不会启动、停止服务或发送邮件。</p></div></div><div class="detail-grid"><section class="panel"><div class="panel-heading"><h2>运行与采集</h2>${badge('当前配置','blue')}</div><div class="panel-body"><dl>${settingRow('数据目录来源',s.source_kind==='installed'?'已安装的本机运行副本':'指定目录 / 当前项目')}${settingRow('行情数据源',s.provider||'未配置')}${settingRow('全市场发现目标间隔',s.poll_seconds==null?'未配置':`${number(s.poll_seconds,1)} 秒`)}${settingRow('法定计算目标间隔',s.score_seconds==null?'未配置':`${number(s.score_seconds,1)} 秒`)}${settingRow('最低市场覆盖',percent(s.min_market_coverage))}${settingRow('报价最大年龄',s.max_quote_age_seconds==null?'未配置':`${number(s.max_quote_age_seconds)} 秒`)}</dl></div><div class="panel-note">配置间隔是调度目标，不代表实际吞吐或所有指标的更新频率。</div></section><section class="panel"><div class="panel-heading"><h2>研究筛选与邮件</h2>${badge('仅展示','blue')}</div><div class="panel-body"><dl>${settingRow('规则版本',s.rules_version || '旧版配置')}${settingRow('临近预警距离',s.near_trigger_price_pct==null?'未配置':number(s.near_trigger_price_pct,2)+'%')}${settingRow('正式邮件配置',s.email_enabled?'配置为启用（仍须满足投递保护条件）':'关闭；工作台不会启用')}</dl></div><div class="panel-note">配置修改须通过本地配置文件；首次正式邮件仍须本人确认。</div></section></div>${mailStatusPanel(state.data.mail_status,state.data.day)}<div id="settings-diagnostics">${viewLoading('环境体检与数据源探针')}</div>`;
}
function diagnosticPanel(title, status, body, extraClass = '') {
  return `<section class="panel ${extraClass}"><div class="panel-heading stack-heading"><h3>${esc(title)}</h3>${status}</div><div class="panel-body diagnostic-body">${body}</div></section>`;
}
function diagnosticRows(rows) {
  return `<dl>${rows.map(([label,value])=>settingRow(label,value ?? '—')).join('')}</dl>`;
}
function snapshotLabel(record, key) {
  return record.exact_day ? '<p class="cell-meta">所选日期留档</p>' :
    `<p class="cell-meta">最新可用留档 ${evidenceText(record[key])}，并非按所选日期匹配。</p>`;
}
function healthDiagnostics(data) {
  const h = data.history_coverage, u = data.universe_audit;
  const history = h.available ? snapshotLabel(h,'day')+diagnosticRows([
    ['核验日期',h.day],['核验时间',dateTime(h.checked_at)],['目标股数',number(h.target_stocks)],['历史完整股数',number(h.complete_history)],
    ['缺昨日分钟',number(h.missing_previous_minutes)],['缺历史日线',number(h.missing_daily_history)],['说明',h.note]
  ]) : empty('暂无历史缓存核验','此处不从报告资格或其他指标推算历史覆盖。','database',cliHint(cliCommand('history-coverage',data.day)));
  const audit = u.available ? snapshotLabel(u,'target_day')+diagnosticRows([
    ['审计目标日',u.target_day],['审计时间',dateTime(u.checked_at)],['总股数',number(u.total)],
    ['各市场分布',[['MAIN','主板'],['CHINEXT','创业板'],['STAR','科创板'],['BSE','北交所']].map(([k,l])=>`${l} ${number(u.market_counts[k])}`).join(' · ')],
    ['官方名录 / 待核验',`${number(u.official_listing_count)} / ${number(u.vendor_listing_pending_exchange)}`],
    ['开盘啦匹配率',percent(u.kpl_match_rate)],['带时戳报价',number(u.timestamped_quotes)],
    ['未解析报价 / 缺失 / 错误数',`${number(u.unresolved_quote_count)} / ${number(u.kpl_missing_count)} / ${number(u.error_count)}`]
  ]) : empty('暂无股票池审计','工作台仅展示已生成的审计摘要，不会读取或展示逐股原始明细。','clipboard',cliHint(cliCommand('audit-universe',data.day)));
  const historyBadge = !h.available ? badge('暂无记录') : h.all_market_history_complete === true ? badge('完整','good','check') :
    h.all_market_history_complete === false ? badge('存在缺口','warn','warning') : badge('完整性未记录');
  return `${sectionHeading('历史覆盖与股票池审计','分别核验历史缓存和股票名录，带时戳报价不代表开盘时点新鲜。')}<div class="detail-grid">${diagnosticPanel('全量历史缓存核验 (history-coverage)',historyBadge,history)}${diagnosticPanel('股票池与时效审计 (universe-audit)',u.available?badge('已留档','blue'):badge('暂无记录'),audit)}</div>`;
}
function calendarPanel(calendar, env) {
  const calendarExpiry = calendar.days_remaining!=null ? badge(`剩余 ${number(calendar.days_remaining)} 天`,calendar.days_remaining<=30?'warn':'',calendar.days_remaining<=30?'warning':'') : '';
  const envState = !env.present ? badge('未检测到') : env.mode_secure ? badge('已存在 · 权限 600','good','check') : badge('已存在 · 建议 chmod 600','warn','warning');
  const rows = `<dl>${settingRow('今日日期',calendar.date)}${evidenceRow('是否开市',boolBadge(calendar.is_open,'交易日','休市日'))}${settingRow('上一交易日',calendar.previous ?? '—')}${evidenceRow('日历覆盖至',`${evidenceText(calendar.calendar_valid_until)} ${calendarExpiry}`)}${evidenceRow('.env 文件',envState)}</dl>`;
  return diagnosticPanel('交易日历与环境安全',calendar.available ? badge('日历已核验','blue') : badge('日历不可用','warn','warning'),
    `${rows}<p class="cell-meta">${esc(calendar.warning || '')}</p><p class="cell-meta">.env 仅检查文件是否存在及权限，不读取文件内容。</p>${cliHint(cliCommand('doctor'))}`);
}
function byteSize(value) {
  if (!knownNumber(value)) return '—';
  const mib = 1024**2, gib = 1024**3;
  return value >= gib ? unit(value/gib,' GiB') : unit(value/mib,' MiB');
}
const probeBadge = (label, status) => badge(label, status==='ready'?'good':'warn',status==='ready'?'check':'info');
function probePanel(p) {
  if (!p.available) return diagnosticPanel('数据源探针 (provider_probe)',badge('暂无记录'),
    empty('暂无数据源探针留档','此处不会请求供应商接口或加载凭据。','activity',cliHint(cliCommand('probe'))));
  const q = p.quota, apis = Object.entries(p.apis);
  const quota = q.bytes_used!=null || q.bytes_limit!=null ? [`${byteSize(q.bytes_used)} / ${byteSize(q.bytes_limit)}`] : [];
  if (q.remaining_days!=null) quota.push(`剩余 ${number(q.remaining_days)} 天`);
  if (q.license_type) quota.push(q.license_type);
  const rows = `<dl>${settingRow('数据源',p.provider ?? '—')}${evidenceRow('探针状态',p.status ? probeBadge(p.status,p.status) : '—')}
    ${evidenceRow('实时核验',boolBadge(p.live_verified,'已核验','未核验'))}${evidenceRow('依赖包安装',boolBadge(p.package_installed,'已安装','未安装'))}
    ${settingRow('探测时间',dateTime(p.probed_at))}${settingRow('配额信息',quota.join(' · ') || '—')}</dl>`;
  return diagnosticPanel('数据源探针 (provider_probe)',badge('已留档','blue'),`${rows}<h3>接口能力清单</h3>${apis.length ? `<div class="tag-list">${apis.map(([k,v])=>probeBadge(`${k} · ${v}`,v)).join('')}</div>` : '<p class="cell-meta">未记录接口能力。</p>'}`);
}
function credentialsPanel(processCredentials, probe) {
  const values = Object.entries(processCredentials);
  const isMail = key => key.startsWith('SMTP_') || key.startsWith('MAIL_');
  const flags = entries => `<div class="tag-list">${entries.map(([k,v])=>badge(`${k} · ${v?'已设置':'未设置'}`,v?'good':'',v?'check':'')).join('')}</div>`;
  const probeFlags = Object.entries(probe.credentials_present || {});
  return diagnosticPanel('凭据就绪检查（仅布尔状态）',badge('当前工作台进程','blue'),
    `<p class="cell-meta">仅检查是否存在，不读取或显示任何值；若凭据通过 .env 由后台加载，请以数据源 Probe 或终端 doctor 为准。</p>
     <div class="credential-groups"><div><h3>行情数据源</h3>${flags(values.filter(([k])=>!isMail(k)))}</div><div><h3>邮件</h3>${flags(values.filter(([k])=>isMail(k)))}</div>
     ${probeFlags.length ? `<div><h3>数据源 Probe 留档</h3>${flags(probeFlags)}</div>` : ''}</div>`,'full-span');
}
function settingsDiagnostics(data) {
  return `${sectionHeading('环境体检与数据源探针','展示本机元数据和最近探针留档，不运行 doctor 或 Probe。')}<div class="detail-grid">${calendarPanel(data.calendar,data.env_file)}${probePanel(data.probe)}${credentialsPanel(data.process_credentials,data.probe)}</div>`;
}
async function loadDiagnostics() {
  const seq = state.sequence, route = state.route;
  const data = await api(`/api/diagnostics?day=${encodeURIComponent(state.data.day)}`,state.controller.signal);
  if (seq!==state.sequence || route!==state.route) return;
  $(`#${route}-diagnostics`).innerHTML = route==='health' ? healthDiagnostics(data) : settingsDiagnostics(data);
}
const views={overview,premarket,candidates,notices,evaluations,health,reports,logs,settings};

function bindPlot() {
  const chart=$('#receipt-chart'); if(!chart) return;
  const svg=$('.plot',chart), cursor=$('#plot-cursor',chart), tooltip=$('#plot-tooltip',chart);
  const values=state.data.scans.filter(s=>s.interval!=null); let index=state.plotIndex == null ? values.length-1 : Math.min(state.plotIndex,values.length-1);
  const width=svg.viewBox.baseVal.width, span=width-84;
  const top=Math.max(4,Math.ceil(Math.max(...values.map(s=>s.interval))/2)*2);
  const display=i=>{
    index=Math.max(0,Math.min(values.length-1,i)); state.plotIndex=index; const s=values[index];
    const x=42+(new Date(s.at)-new Date(`${state.data.day}T09:30:00+08:00`))/300000*span, y=163-s.interval/top*134;
    cursor.removeAttribute('hidden'); tooltip.hidden=false;
    $('line',cursor).setAttribute('x1',x); $('line',cursor).setAttribute('x2',x);
    $('circle',cursor).setAttribute('cx',x); $('circle',cursor).setAttribute('cy',y);
    tooltip.replaceChildren();
    const heading=document.createElement('div'); heading.textContent=`${time(s.at)} · 第 ${index+2} 次接收`;
    const strong=document.createElement('strong'); strong.textContent=number(s.interval,3);
    const label=document.createElement('span'); label.textContent='秒 / 与上次接收间隔';
    tooltip.append(heading,strong,label);
    tooltip.style.left=`${Math.max(9,Math.min(chart.clientWidth-180,x/width*chart.clientWidth+12))}px`;
  };
  svg.addEventListener('pointermove',event=>{
    const rect=svg.getBoundingClientRect();
    // The SVG is uniformly scaled, so account for horizontal letterboxing.
    const scale=Math.min(rect.width/width,rect.height/202), offset=(rect.width-width*scale)/2;
    const x=(event.clientX-rect.left-offset)/scale;
    const target=new Date(`${state.data.day}T09:30:00+08:00`).getTime()+(x-42)/span*300000;
    let nearest=0; values.forEach((s,i)=>{if(Math.abs(new Date(s.at)-target)<Math.abs(new Date(values[nearest].at)-target))nearest=i;}); display(nearest);
  });
  svg.addEventListener('focus',()=>display(index));
  svg.addEventListener('pointerleave',()=>{if(document.activeElement!==svg){cursor.setAttribute('hidden','');tooltip.hidden=true;}});
  svg.addEventListener('blur',()=>{cursor.setAttribute('hidden','');tooltip.hidden=true;});
  svg.addEventListener('keydown',event=>{
    if(['ArrowLeft','ArrowRight','Home','End'].includes(event.key)){
      event.preventDefault(); display(event.key==='Home'?0:event.key==='End'?values.length-1:index+(event.key==='ArrowRight'?1:-1));
    }
  });
}
function setMenu(open) {
  document.body.classList.toggle('menu-open',open); $('#sidebar-backdrop').hidden=!open;
  $('#menu-button').setAttribute('aria-expanded',String(open));
  $('#sidebar').inert=window.matchMedia('(max-width: 900px)').matches&&!open;
  if(open) $('a[aria-current="page"]', $('#navigation'))?.focus();
}
function updateChrome() {
  const d=state.data, r=d.report;
  const status=$('#service-status');
  const labels={running:'后台服务运行中',stopped:'后台服务未运行',unmanaged:'未检测到匹配的托管服务',unknown:'后台服务状态未知'};
  status.className=`service-status ${d.service.state}`; status.innerHTML=`<i></i>${esc(labels[d.service.state]||labels.unknown)}`;
  status.title=`当前服务状态，不是所选日期的历史状态${d.service.pid ? ` · PID ${d.service.pid}`:''}`;
  $('#health-dot').hidden=!r||qualified(r)&&(!d.acceptance||acceptancePassed(d.acceptance));
  $('#scope-note').innerHTML=icon('calendar')+`<span>${esc(d.day)}${d.day===d.today?' · 今日':' · 历史日期'}</span><span>${r?esc(phases[r.phase]||r.phase)+' · 行情截至 '+time(r.data_asof):'无真实报告'}</span><span>服务与配置为当前状态 · 只读</span>`;
  const quick = $('#day-quick-select');
  quick.innerHTML = optionList([['',`有记录日期 (${number(d.days.length)})`], ...d.days.map(day=>[day,day])],d.day);
  $('#updated-at').textContent=`最近读取 ${time(d.now)}`;
}
async function refresh(quiet=false) {
  const seq=++state.sequence;
  state.controller?.abort(); state.controller=new AbortController();
  const button=$('#refresh-button'), content=$('#content');
  const activeId=content.contains(document.activeElement) ? document.activeElement.id : '';
  const plotFocused=document.activeElement?.matches('.plot');
  button.disabled=true; content.setAttribute('aria-busy','true');
  $('#connection-error').hidden=true;
  try {
    const query=$('#day-picker').value;
    const data=await api('/api/dashboard'+(query?`?day=${encodeURIComponent(query)}`:''),state.controller.signal);
    if(seq!==state.sequence) return;
    state.data=data; $('#day-picker').value=data.day; updateChrome();
    content.innerHTML=views[state.route](); bindPlot();
    if(state.route==='reports') await loadReports();
    if(state.route==='logs') await loadLogs();
    if(state.route==='premarket') await loadPremarket();
    if(state.route==='notices') await loadNotices();
    if(state.route==='evaluations') await loadEvaluations();
    if(['health','settings'].includes(state.route)) await loadDiagnostics();
    if(seq!==state.sequence) return;
    if(activeId && document.activeElement===document.body) document.getElementById(activeId)?.focus({preventScroll:true});
    if(plotFocused && document.activeElement===document.body) $('.plot')?.focus({preventScroll:true});
    if(!quiet){button.classList.remove('refreshed'); void button.offsetWidth; button.classList.add('refreshed');}
  } catch(error) {
    if(error.name==='AbortError'||seq!==state.sequence) return;
    const node=$('#connection-error'); node.textContent=`${error.message}。请确认工作台仍在运行，然后点击“刷新数据”重试。${state.data?'下方可能保留上次读取的数据。':''}`; node.hidden=false;
    if(!state.data) content.innerHTML=empty('无法读取本地监控数据','请检查运行目录与数据库，修复后点击右上方刷新重试。','warning');
    $('#service-status').className='service-status'; $('#service-status').innerHTML='<i></i>连接中断 · 状态未知';
  } finally {
    if(seq===state.sequence){button.disabled=false; content.setAttribute('aria-busy','false');}
  }
}
function navigate() {
  const raw=location.hash.slice(1), route=routes[raw]?raw:'overview';
  state.route=route;
  $$('#navigation a').forEach(a=>{if(a.dataset.route===route)a.setAttribute('aria-current','page');else a.removeAttribute('aria-current');});
  $('#page-title').textContent=routes[route][0]; $('#breadcrumb-current').textContent=routes[route][0]; $('#page-description').textContent=routes[route][1];
  document.title=`${routes[route][0]} · 开盘监控`;
  $('#day-picker').disabled=$('#day-quick-select').disabled=['logs','settings'].includes(route);
  setMenu(false); refresh();
}
async function showReport(id) {
  const seq=++state.dialogSequence, dialog=$('#report-dialog');
  $('#dialog-title').textContent='报告详情'; $('#dialog-subtitle').textContent=id;
  $('#dialog-content').innerHTML='<p class="loading-copy">正在读取原始留档…</p>'; dialog.showModal();
  try {
    const r=await api(`/api/reports/${encodeURIComponent(id)}`);
    if(seq!==state.dialogSequence||!dialog.open)return;
    $('#dialog-title').textContent=`${r.day} · ${phases[r.phase]||r.phase}`;
    $('#dialog-subtitle').textContent=`${r.id} · 决策 ${time(r.asof)} · 实际入库 ${time(r.created_at)}`;
    $('#dialog-content').innerHTML=`<div class="notice ${r.synthetic?'':'info'}">${icon(r.synthetic?'warning':'info')}<div><strong>${r.synthetic?'合成演示：虚构证券，不是真实信号':r.status==='ok'?'真实来源留档 · 报告输入合格':'真实来源留档 · 输入尚未合格'}</strong><p>${esc(r.source||'数据来源未记录')}。${r.synthetic?'演示结果不能用于真实投资判断。':'报告状态不代表时点验收或策略收益已通过。'}</p></div></div><div class="dialog-actions">${['A','B'].filter(k=>r.previews[k]).map(k=>`<button class="button" data-preview="${r.id}/${k}">${icon('mail')}预览引擎 ${k} 邮件</button>`).join('')}<button class="button" id="download-report">${icon('download')}导出只读 JSON</button></div><div id="mail-preview"></div>${['A','B'].map(k=>`<div class="section-heading"><h3>${engineName(k)} · ${r.engines[k].length} 个候选</h3></div>${r.engines[k].length?candidateTable(r.engines[k],false,Boolean(r.rules_version))+r.engines[k].map(stockDetails).join(''):empty('本份留档无候选',r.status==='partial'?'数据不完整，不据此推断全市场无信号。':'仅反映这份报告的筛选结果。','layers')}`).join('')}`;
    $('#download-report').addEventListener('click',()=>{
      const url=URL.createObjectURL(new Blob([JSON.stringify(r,null,2)],{type:'application/json'}));
      const a=document.createElement('a');a.href=url;a.download=`opening-watch-${r.day}-${r.id}.json`;a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
    });
  } catch(error) {
    if(seq!==state.dialogSequence||!dialog.open)return;
    $('#dialog-content').textContent=`无法读取该报告：${error.message}。关闭后重试。`;
  }
}
function reportError(error) {
  if(error.name==='AbortError')return;
  const node=$('#connection-error'); node.textContent=`${error.message}。请点击“刷新数据”重试。`;node.hidden=false;
}
let logTimer, stateTimer, toastTimer;
async function copyCommand(command) {
  const toast = $('#toast');
  clearTimeout(toastTimer);
  try {
    await navigator.clipboard.writeText(command);
    toast.textContent = '已复制命令';
  } catch {
    toast.textContent = '无法访问剪贴板，请手动复制命令';
  }
  clearTimeout(toastTimer);
  toastTimer = setTimeout(()=>{toast.textContent='';},3000);
}
function selectDay(day) {
  if (!day) return;
  $('#day-picker').value=day;
  refresh();
}
function switchEngine(button) {
  const engine = button.dataset.engine, brief = button.dataset.engineView === 'premarket';
  if (brief) {
    state.briefEngine = engine;
    $('#premarket-results').innerHTML = premarketResults();
  } else {
    state.engine = engine;
    $('#candidate-results').innerHTML = candidateResults();
  }
  $$('button[data-engine]',button.parentElement).forEach(b=>b.setAttribute('aria-pressed',String(b===button)));
}
document.addEventListener('click',event=>{
  const button=event.target.closest('button'); if(!button)return;
  if(button.id==='refresh-button')refresh();
  if(button.id==='menu-button')setMenu(!document.body.classList.contains('menu-open'));
  if(button.id==='sidebar-backdrop')setMenu(false);
  if(button.id==='close-dialog')$('#report-dialog').close();
  if(button.dataset.engine)switchEngine(button);
  if(button.dataset.copy)copyCommand(button.dataset.copy);
  if(button.dataset.selectDay)selectDay(button.dataset.selectDay);
  if(button.dataset.briefPreview)showBriefPreview(button.dataset.briefPreview);
  if(button.dataset.report)showReport(button.dataset.report);
  if(button.dataset.preview){
    const [rid,engine]=button.dataset.preview.split('/');
    $('#mail-preview').innerHTML=`<iframe title="引擎 ${esc(engine)} 的已留档邮件预览（不会发送）" sandbox src="/preview/${encodeURIComponent(rid)}/${encodeURIComponent(engine)}"></iframe><p class="data-count">仅预览已生成的 HTML，不触发邮件发送。</p>`;
  }
  if(button.dataset.action==='plot-table'){
    const target=$('#receipt-table');target.hidden=!target.hidden;state.plotTableOpen=!target.hidden;button.setAttribute('aria-expanded',String(!target.hidden));
  }
});
document.addEventListener('input',event=>{
  if(event.target.id==='candidate-search'){state.search=event.target.value;$('#candidate-results').innerHTML=candidateResults();}
  if(event.target.id==='brief-search'){state.briefSearch=event.target.value;$('#premarket-results').innerHTML=premarketResults();}
  if(event.target.id==='state-search'){
    state.stateSearch=event.target.value;
    state.noticesSequence++;
    clearTimeout(stateTimer);
    const seq=state.sequence;
    stateTimer=setTimeout(()=>{if(seq===state.sequence && state.route==='notices')loadNotices(true).catch(reportError);},250);
  }
  if(event.target.id==='log-query'){
    state.logsQuery=event.target.value;clearTimeout(logTimer);logTimer=setTimeout(()=>{if(state.route==='logs')loadLogs().catch(reportError);},250);
  }
});
document.addEventListener('change',event=>{
  if(event.target.id==='day-picker')refresh();
  if(event.target.id==='day-quick-select')selectDay(event.target.value);
  if(event.target.id==='status-filter'){state.candidateStatus=event.target.value;$('#candidate-results').innerHTML=candidateResults();}
  if(event.target.id==='rule-filter'){state.candidateRule=event.target.value;$('#candidate-results').innerHTML=candidateResults();}
  if(event.target.id==='brief-rule'){state.briefRule=event.target.value;$('#premarket-results').innerHTML=premarketResults();}
  if(event.target.id==='brief-direction'){state.briefDirection=event.target.value;$('#premarket-results').innerHTML=premarketResults();}
  if(event.target.id==='state-watch-only'){clearTimeout(stateTimer);state.watchOnly=event.target.checked;loadNotices(true).catch(reportError);}
  if(event.target.id==='market-filter'){state.market=event.target.value;$('#candidate-results').innerHTML=candidateResults();}
  if(event.target.id==='candidate-sort'){state.sort=event.target.value;$('#candidate-results').innerHTML=candidateResults();}
  if(event.target.id==='history-kind'){state.historyKind=event.target.value;loadReports().catch(reportError);}
  if(event.target.id==='log-level'){state.logsLevel=event.target.value;loadLogs().catch(reportError);}
});
document.addEventListener('keydown',event=>{
  if(event.key==='Escape'&&document.body.classList.contains('menu-open')){setMenu(false);$('#menu-button').focus();}
  if(event.key==='Tab'&&document.body.classList.contains('menu-open')){
    const items=$$('a',$('#sidebar')), first=items[0],last=items.at(-1);
    if(event.shiftKey&&document.activeElement===first){event.preventDefault();last.focus();}
    else if(!event.shiftKey&&document.activeElement===last){event.preventDefault();first.focus();}
  }
});
$('#report-dialog').addEventListener('close',()=>{state.dialogSequence++;});
window.addEventListener('hashchange',navigate);
window.matchMedia('(max-width: 900px)').addEventListener('change',()=>setMenu(false));
window.matchMedia('(max-width: 650px)').addEventListener('change',()=>{if(state.data&&state.route==='overview'){$('#content').innerHTML=overview();bindPlot();}});
function clock(){ $('#clock').textContent=new Date().toLocaleTimeString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false}); }
clock();setInterval(clock,1000);
setInterval(()=>{
  const inspecting=$('#content').contains(document.activeElement)||state.plotTableOpen||Boolean($('#receipt-chart:hover'))||Boolean(window.getSelection()?.toString());
  if(!inspecting&&!document.hidden&&!$('#report-dialog').open&&!document.body.classList.contains('menu-open')&&['overview','health'].includes(state.route)&&state.data?.day===state.data?.today&&!$('#refresh-button').disabled)refresh(true);
},30000);
navigate();
