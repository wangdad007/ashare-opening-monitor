'use strict';

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const icon = (name, cls = '') => `<svg aria-hidden="true" class="${cls}"><use href="/icons.svg#${name}"/></svg>`;
const number = (value, digits = 0) => value == null || !Number.isFinite(Number(value)) ? '—' : Number(value).toLocaleString('zh-CN', {maximumFractionDigits: digits, minimumFractionDigits: digits});
const percent = value => value == null ? '—' : value < 1 && value > .99995 ? '<100%' : `${number(value * 100, value < 1 && value > .999 ? 2 : 1)}%`;
const time = value => {
  if (!value) return '未记录';
  const d = new Date(value);
  return Number.isNaN(d.getTime()) ? '未记录' : d.toLocaleTimeString('zh-CN', {timeZone:'Asia/Shanghai',hour12:false});
};
const dateTime = value => !value ? '未记录' : `${String(value).slice(0,10)} ${time(value)}`;
const state = {data:null, route:'overview', engine:'A', search:'', market:'', sort:'score', historyKind:'all', logsLevel:'ALL', logsQuery:'', sequence:0, controller:null, logSequence:0, dialogSequence:0, plotTableOpen:false, plotIndex:null};
const routes = {
  overview:['监控总览','从开盘采集到双引擎筛选，每一步都有据可查。'],
  candidates:['双引擎候选','独立评分、逐项溯源；数据不完整时，不把零候选当作结论。'],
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
  preview_by_093510:'09:35:10 前完成预览'
};
const badge = (text, kind = '', glyph = '') => `<span class="badge ${kind}">${glyph ? icon(glyph) : ''}${esc(text)}</span>`;
const empty = (heading, text, glyph = 'database') => `<div class="empty-state">${icon(glyph)}<h3>${esc(heading)}</h3><p>${esc(text)}</p></div>`;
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
  if (!d.database_available) return `<div class="notice info">${icon('database')}<div><strong>尚未找到监控数据库</strong><p>工作台不会创建或迁移数据库。请先按项目说明运行采集，或使用 --runtime-dir 指定已有运行目录。</p></div></div>`;
  if (!r) return `<div class="notice info">${icon('info')}<div><strong>所选日期尚无真实研究报告</strong><p>可能尚未开盘、未完成冻结，或该日期仅有演示数据。可以切换日期或在历史报告中查阅；这里不会用演示数据填充。</p></div><a class="text-link" href="#reports">查阅留档 ${icon('arrow-right')}</a></div>`;
  const inputLabel = qualified(r) ? '报告输入合格' : r.status === 'partial' ? '报告输入不完整' : '报告输入待核验';
  const acceptanceLabel = d.acceptance ? (acceptancePassed(d.acceptance) ? '开盘验收通过' : '开盘验收未通过') : '尚无开盘验收记录';
  const needsAttention = !qualified(r) || (d.acceptance && !acceptancePassed(d.acceptance));
  return `<div class="notice ${needsAttention ? '' : 'info'}">${icon(needsAttention ? 'warning' : 'shield')}<div><strong>${inputLabel} · ${acceptanceLabel}</strong><p>${r.status === 'partial' ? '分钟或历史输入存在缺口，零候选不代表全市场没有符合条件的股票。' : '输入状态与独立开盘验收分别展示，均不代表策略收益已通过验证。'}</p></div><a class="text-link" href="#health">检查数据记录 ${icon('arrow-right')}</a></div>`;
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
function candidateTable(items, compact = false) {
  if (!items.length) return '';
  return `<div class="table-wrap"><table><thead><tr><th scope="col">证券 / 代码</th><th scope="col">研究分</th><th scope="col">输入覆盖</th>${compact ? '' : '<th scope="col">开盘涨幅</th><th scope="col">同窗量比</th><th scope="col">所属行业</th>'}</tr></thead><tbody>${items.map(c=>`<tr><td><strong>${esc(c.name)}</strong><small>${esc(c.code)}</small></td><td>${number(c.score,2)}</td><td>${percent(c.confidence)}</td>${compact ? '' : `<td>${c.features.gain_pct == null ? '—' : `${number(c.features.gain_pct,2)}%`}</td><td>${c.features.volume_ratio_0933 == null ? '—' : `${number(c.features.volume_ratio_0933,2)} 倍`}</td><td>${esc(c.industry || '未记录')}</td>`}</tr>`).join('')}</tbody></table></div>`;
}
function enginePanel(engine) {
  const r = state.data.report, items = r?.engines[engine], isA = engine === 'A';
  return `<section class="panel"><div class="panel-heading"><div class="engine-title"><span class="engine-symbol">${engine}</span><div><h2>${isA ? '早盘异动引擎' : '关联补涨引擎'}</h2><p>${isA ? '独立量价信号与多维输入评分' : '龙头触发，验证关联与自身量价'}</p></div></div>${badge(items ? `${items.length} 个候选` : '未出报告')}</div>${items?.length ? candidateTable(items.slice(0,3),true) : empty(items ? '当前留档无候选' : '等待真实报告', items && !qualified(r) ? '输入尚不完整，不能据此断言全市场无信号。' : '仅显示实际留档结果，不以演示名单代替真实数据。','layers')}<div class="panel-note">${isA ? '评分阈值' : '评分阈值'} ${number(state.data.settings[isA?'a_threshold':'b_threshold'])} 分 · 输入覆盖阈值 ${percent(state.data.settings.min_confidence)}</div></section>`;
}
function timeline() {
  const jobs = state.data.jobs, email = state.data.settings.email_enabled;
  const items = [['prepared','开盘准备','09:15'],['opening_stream','窗口采集','09:30'],['checkpoint_0933','同窗检查点','09:33'],['frozen_0935','冻结报告','09:35'],['mail_attempted','邮件投递','09:36—09:37']];
  return `<section class="panel"><div class="panel-heading"><div><h2>开盘流程</h2><p>计划时间与实际完成时间分别展示</p></div>${badge(email?'当前邮件配置启用':'当前邮件配置关闭')}</div><div class="timeline">${items.map(([key,label,plan])=>{
    const job = jobs[key], stamp = job?.preview_completed_at || job?.at || job?.started_at || job?.checked_at;
    const mailStatus = typeof job?.status === 'string' ? job.status : '已留档';
    const recorded = job ? `实际 ${stamp ? time(stamp) : '已留档，时间未记录'}${key==='mail_attempted' ? ' · '+mailStatus : ''}` : key==='mail_attempted' ? '所选日期暂无投递记录' : '尚无完成记录';
    return `<div class="timeline-item"><div class="timeline-point">${icon(job?'check':'clock',job?'good':'')}</div><strong>${label}</strong><div class="timeline-time">计划 ${plan}</div><small>${esc(recorded)}</small></div>`;
  }).join('')}</div></section>`;
}
function overview() {
  const d = state.data, r = d.report, a = r?.acquisition || {};
  return notice()+`<div class="stats-row">${stat('全市场发现',`${number(a.discovery_matched ?? r?.received_stocks)} <small>/ ${number(a.discovery_expected ?? r?.expected_stocks)}</small>`,'仅发现覆盖，不表示全部指标完整','database')}${stat('引擎 A 候选',`${number(r?.engines.A.length)} <small>只</small>`,'早盘异动 · 独立 100 分评分','activity')}${stat('引擎 B 候选',`${number(r?.engines.B.length)} <small>只</small>`,'关联补涨 · 不含已涨停跟随股','layers')}${stat('报告决策时点',`${r ? time(r.asof).slice(0,5) : '—'}` ,r ? `实际入库 ${time(r.created_at)}` : '尚无真实报告，不填造数据','clock')}</div>
  <div class="overview-grid"><section class="panel"><div class="panel-heading"><div><h2>开盘采集节奏</h2><p>09:30—09:35 · 已留档的快照接收间隔</p></div>${badge('真实留档','blue')}</div>${receiptPlot()}</section><section class="panel"><div class="panel-heading"><div><h2>有效输入覆盖</h2><p>各项独立统计，不将缺失补为合格</p></div><a class="text-link" href="#health" aria-label="查看数据健康">${icon('arrow-up-right')}</a></div>${coverage()}</section></div>
  <div class="section-heading"><div><h2>双引擎研究结果</h2><p>保留每个引擎的独立结果与输入限制</p></div><a class="text-link" href="#candidates">查看全部 ${icon('arrow-right')}</a></div><div class="engine-grid">${enginePanel('A')}${enginePanel('B')}</div>
  <div class="section-heading"><h2>时点与任务留痕</h2></div>${timeline()}`;
}
function stockDetails(c) {
  return `<details class="stock-detail"><summary>${esc(c.name)} · ${esc(c.code)} · ${number(c.score,2)} 分</summary><p>输入覆盖 ${percent(c.confidence)} · ${esc(c.industry || '行业未记录')}${c.leader_name ? ` · 触发龙头 ${esc(c.leader_name)}` : ''}</p><div class="score-grid">${Object.entries(c.breakdown || {}).map(([label,value])=>`<div><span>${esc(label)}</span><strong>${number(value.points,2)} / ${number(value.maximum)}</strong></div>`).join('')}</div><p>概念：${esc(c.concepts?.join('、') || '未记录')}</p><p>缺失项：${esc(c.features.missing?.join('、') || '无已标记缺失项；以原始报告为准')}</p></details>`;
}
function candidates() {
  return notice()+`<div class="toolbar"><div class="segmented" role="group" aria-label="选择研究引擎">${['A','B'].map(k=>`<button data-engine="${k}" aria-pressed="${state.engine===k}">引擎 ${k}${state.data.report ? ` · ${state.data.report.engines[k].length}` : ''}</button>`).join('')}</div><span class="toolbar-spacer"></span><label class="search-control">${icon('search')}<input id="candidate-search" aria-label="搜索证券名称或代码" placeholder="搜索名称或代码" value="${esc(state.search)}"></label><select id="market-filter" aria-label="按市场筛选"><option value="">全部市场</option>${[['MAIN','主板'],['CHINEXT','创业板'],['STAR','科创板'],['BSE','北交所']].map(([v,l])=>`<option value="${v}" ${state.market===v?'selected':''}>${l}</option>`).join('')}</select><select id="candidate-sort" aria-label="候选排序"><option value="score" ${state.sort==='score'?'selected':''}>按研究分排序</option><option value="confidence" ${state.sort==='confidence'?'selected':''}>按输入覆盖排序</option></select></div><section class="panel" id="candidate-results">${candidateResults()}</section>`;
}
function candidateResults() {
  const r = state.data.report;
  if (!r) return empty('所选日期尚无真实候选报告','切换日期或查阅历史报告。演示名单不会自动混入研究结果。','layers');
  const items = r.engines[state.engine].filter(c=>(!state.market||c.market===state.market) && `${c.code} ${c.name}`.toLowerCase().includes(state.search.toLowerCase())).sort((a,b)=>(b[state.sort] ?? -1)-(a[state.sort] ?? -1));
  if (!items.length) return empty(state.search || state.market ? '没有匹配的候选' : '当前报告未筛出候选', state.search || state.market ? '请调整名称、代码或市场筛选条件。' : !qualified(r) ? '报告输入不完整，0 个候选不代表全市场没有符合条件的股票。请先检查数据健康。' : '本引擎未在当前输入与阈值下筛出候选；这不是投资结论。','search');
  return `<div class="panel-heading"><h2>引擎 ${state.engine} · ${items.length} 个匹配候选</h2>${statusBadge(r)}</div><div class="panel-body muted"><small>研究分不是概率；输入覆盖不是收益置信区间。展开下方条目查看评分构成。</small></div>${candidateTable(items)}${items.map(stockDetails).join('')}`;
}
function health() {
  const d=state.data, a=d.acceptance, r=d.report;
  const checksHtml = a?.checks ? Object.entries(checks).map(([key,label])=>{
    const value=a.checks[key], known=typeof value==='boolean';
    return `<div class="check-row"><span>${icon(value===true?'check':known?'close':'clock',value===true?'good':known?'warn':'')}${esc(label)}</span>${badge(known?(value?'通过':'未通过'):'未检查',value?'good':known?'warn':'')}</div>`;
  }).join('') : empty('尚无独立开盘验收记录','报告输入状态不等同于开盘验收。此页不会自动启动验收或采集任务。','shield');
  return notice()+`<div class="detail-grid"><section class="panel"><div class="panel-heading"><div><h2>有效输入覆盖</h2><p>报告决策时点 ${r?dateTime(r.asof):'未记录'}</p></div>${r?statusBadge(r):badge('暂无报告')}</div>${coverage()}<div class="panel-note">分钟与历史数据的目标池可能小于全市场发现池；分母分别来自原报告。</div></section><section class="panel"><div class="panel-heading"><div><h2>验收观测摘要</h2><p>仅统计后台验收已登记的生产采集</p></div>${badge(a?(acceptancePassed(a)?'通过':'未通过'):'未验收',a?(acceptancePassed(a)?'good':'warn'):'',a?'shield':'clock')}</div><div class="panel-body"><dl>${settingRow('验收检查时间',dateTime(a?.checked_at))}${settingRow('登记快照数',number(a?.scan_count))}${settingRow('首条接收',time(a?.first_received_at))}${settingRow('最后接收',time(a?.last_received_at))}${settingRow('中位间隔',a?.median_receive_interval_seconds == null?'—':`${number(a.median_receive_interval_seconds,3)} 秒`)}${settingRow('最大间隔',a?.max_receive_interval_seconds == null?'—':`${number(a.max_receive_interval_seconds,3)} 秒`)}</dl></div></section></div>
    <div class="section-heading"><div><h2>开盘验收清单</h2><p>输入完整性、时间边界和预览时效分别检查</p></div></div><section class="panel"><div class="panel-body checks-grid">${checksHtml}</div></section>
    <div class="section-heading"><div><h2>报告中的数据问题</h2><p>保留来源返回的缺口与错误，不以估算填补</p></div></div><section class="panel">${r?.warnings?.length ? `<div class="panel-body"><ul>${r.warnings.map(w=>`<li>${esc(w)}</li>`).join('')}</ul></div>`:''}${r?.recent_errors?.length ? `<div class="table-wrap"><table><thead><tr><th>时间</th><th>代码 / 字段</th><th>数据问题</th></tr></thead><tbody>${r.recent_errors.map(e=>`<tr><td class="nowrap">${time(e.at)}</td><td>${esc(e.code)}<small>${esc(e.field)}</small></td><td>${esc(e.error)}</td></tr>`).join('')}</tbody></table></div>`:empty('暂无已留档的问题明细','没有错误明细不等于所有输入已通过检查，以覆盖和验收结果为准。','info')}</section>`;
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
function settingRow(label,value) { return `<div class="setting-row"><dt>${esc(label)}</dt><dd>${esc(value)}</dd></div>`; }
function settings() {
  const s=state.data.settings;
  return `<div class="notice info">${icon('shield')}<div><strong>只读模式，不能从网页更改运行配置</strong><p>此页读取当前配置的安全字段，不提供密钥、SMTP 凭据或收件地址。不会启动、停止服务或发送邮件。</p></div></div><div class="detail-grid"><section class="panel"><div class="panel-heading"><h2>运行与采集</h2>${badge('当前配置','blue')}</div><div class="panel-body"><dl>${settingRow('数据目录来源',s.source_kind==='installed'?'已安装的本机运行副本':'指定目录 / 当前项目')}${settingRow('行情数据源',s.provider||'未配置')}${settingRow('全市场发现目标间隔',s.poll_seconds==null?'未配置':`${number(s.poll_seconds,1)} 秒`)}${settingRow('评分目标间隔',s.score_seconds==null?'未配置':`${number(s.score_seconds,1)} 秒`)}${settingRow('最低市场覆盖',percent(s.min_market_coverage))}${settingRow('报价最大年龄',s.max_quote_age_seconds==null?'未配置':`${number(s.max_quote_age_seconds)} 秒`)}</dl></div><div class="panel-note">配置间隔是调度目标，不代表实际吞吐或所有指标的更新频率。</div></section><section class="panel"><div class="panel-heading"><h2>研究筛选与邮件</h2>${badge('仅展示','blue')}</div><div class="panel-body"><dl>${settingRow('引擎 A 评分阈值',number(s.a_threshold)+' 分')}${settingRow('引擎 B 评分阈值',number(s.b_threshold)+' 分')}${settingRow('最低输入覆盖',percent(s.min_confidence))}${settingRow('每引擎候选上限',number(s.max_candidates)+' 只')}${settingRow('最低上市天数',number(s.min_listing_days)+' 天')}${settingRow('正式邮件配置',s.email_enabled?'配置为启用（仍须满足投递保护条件）':'关闭；工作台不会启用')}</dl></div><div class="panel-note">配置修改须通过本地配置文件；首次正式邮件仍须本人确认。</div></section></div>`;
}
const views={overview,candidates,health,reports,logs,settings};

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
    if(activeId) document.getElementById(activeId)?.focus({preventScroll:true});
    if(plotFocused) $('.plot')?.focus({preventScroll:true});
    if(state.route==='reports') await loadReports();
    if(state.route==='logs') await loadLogs();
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
  $('#day-picker').disabled=['logs','settings'].includes(route);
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
    $('#dialog-content').innerHTML=`<div class="notice ${r.synthetic?'':'info'}">${icon(r.synthetic?'warning':'info')}<div><strong>${r.synthetic?'合成演示：虚构证券，不是真实信号':r.status==='ok'?'真实来源留档 · 报告输入合格':'真实来源留档 · 输入尚未合格'}</strong><p>${esc(r.source||'数据来源未记录')}。${r.synthetic?'演示结果不能用于真实投资判断。':'报告状态不代表时点验收或策略收益已通过。'}</p></div></div><div class="dialog-actions">${['A','B'].filter(k=>r.previews[k]).map(k=>`<button class="button" data-preview="${r.id}/${k}">${icon('mail')}预览引擎 ${k} 邮件</button>`).join('')}<button class="button" id="download-report">${icon('download')}导出只读 JSON</button></div><div id="mail-preview"></div>${['A','B'].map(k=>`<div class="section-heading"><h3>引擎 ${k} · ${r.engines[k].length} 个候选</h3></div>${r.engines[k].length?candidateTable(r.engines[k])+r.engines[k].map(stockDetails).join(''):empty('本份留档无候选',r.status==='partial'?'数据不完整，不据此推断全市场无信号。':'仅反映这份报告的筛选结果。','layers')}`).join('')}`;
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
let logTimer;
document.addEventListener('click',event=>{
  const button=event.target.closest('button'); if(!button)return;
  if(button.id==='refresh-button')refresh();
  if(button.id==='menu-button')setMenu(!document.body.classList.contains('menu-open'));
  if(button.id==='sidebar-backdrop')setMenu(false);
  if(button.id==='close-dialog')$('#report-dialog').close();
  if(button.dataset.engine){state.engine=button.dataset.engine;$('#content').innerHTML=candidates();$(`[data-engine="${state.engine}"]`).focus({preventScroll:true});}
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
  if(event.target.id==='log-query'){
    state.logsQuery=event.target.value;clearTimeout(logTimer);logTimer=setTimeout(()=>{if(state.route==='logs')loadLogs().catch(reportError);},250);
  }
});
document.addEventListener('change',event=>{
  if(event.target.id==='day-picker')refresh();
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
