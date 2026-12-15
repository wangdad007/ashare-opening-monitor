"""Run the actual live.js renderers and data merges against offline DOM nodes."""
from pathlib import Path
import subprocess


SCRIPT = Path(__file__).resolve().parents[1] / 'ashare_monitor/web_static/live.js'
DOM = """
const assert=require('node:assert/strict'),nodes={};
const window={addEventListener(){}},localStorage={getItem(){},setItem(){}};
const setInterval=()=>{},ResizeObserver=class{observe(){}};
const targets={'.cross':{setAttribute(){}},output:{}};
const document={documentElement:{classList:{toggle(){}}},querySelectorAll:()=>[],addEventListener(){},
  getElementById:id=>nodes[id]??={children:[],value:'',clientWidth:384,clientHeight:200,classList:{toggle(){}},
    getBoundingClientRect(){return {left:0,top:0}},querySelector:key=>targets[key]}};
const fetch=()=>new Promise(()=>{});
"""


def run_js(checks):
    script = SCRIPT.read_text(encoding='utf-8').rstrip().removesuffix('refresh();')
    subprocess.run(['node'], input=DOM+script+'\n'+checks, text=True, check=True, timeout=10)


def test_public_minutes_keep_valid_fields_and_skip_missing_volume():
    run_js(r"""
const prev={code:'000721.XSHE',minute:{source:'公开参照补全(腾讯)',pre_close:10.05,points:[
  {t:'14:59',price:10,avg_price:10.29,bar_vol:123},{t:'15:00',price:9.97,avg_price:10.285449,bar_vol:50555}]},
  kline:{source:'米筐日线',bars:[]}};
const next={code:prev.code,minute:{source:'米筐实时分时',points:[{t:'15:00',price:9.98,avg_price:null,bar_vol:null}]},
  kline:{source:'米筐日线',bars:[]}};
retainPublicHistory(next,prev);
assert.equal(next.minute.pre_close,10.05);
assert.deepEqual(next.minute.points,[prev.minute.points[0],{t:'15:00',price:9.98,avg_price:10.285449,bar_vol:50555}]);
assert.equal(next.minute.source,'公开分时 + 米筐实时点');
const last={...next,minute:{...next.minute,points:[{t:'15:00',price:NaN,avg_price:10.25,bar_vol:0}]}};
retainPublicHistory(last,next);
assert.deepEqual(last.minute.points.at(-1),{t:'15:00',price:9.98,avg_price:10.25,bar_vol:0});
const missing={...next,minute:{...next.minute,points:[{t:'15:00',price:9.98,bar_vol:null}]}};
plot('intraday',missing,null);
assert.doesNotMatch($('intraday').innerHTML,/opacity="\.76"/);
$('intraday').onpointermove({clientX:0,clientY:0});
assert.match(targets.output.textContent,/量 --$/);
plot('intraday',next,null);
assert.match($('intraday').innerHTML,/opacity="\.76"/);
""")


def test_public_candles_rebase_when_a_new_raw_quote_arrives():
    run_js(r"""
data={day:'2026-12-15'};
const bar={date:'2026-12-14',open:18,high:22,low:17,close:20,volume:1000};
const prev={code:'000721.XSHE',minute:{source:'公开参照补全(腾讯)',points:[]},
  kline:{source:'公开参照日K（腾讯）',bars:[bar],volume_unit:'手'}};
const current={date:data.day,open:10,high:10.5,low:9.5,close:10.2,volume:123400};
const next={code:prev.code,pre_close:10,minute:{source:'米筐实时分时',points:[]},
  kline:{source:'米筐日线',bars:[current],volume_unit:'股',live_overlay:true}};
retainPublicHistory(next,prev);
assert.deepEqual(next.kline.bars,[{...bar,open:9,high:11,low:8.5,close:10},{...current,volume:1234}]);
assert.equal(prev.kline.bars[0].close,20);
""")


def test_trigger_lines_use_the_safe_tick_boundary_for_old_and_new_quotes():
    run_js(r"""
group=7;
const base={code:'002268.XSHE',rule:'S2+',rule_label:'10日100%',price:23.30,pre_close:25.73,upper_limit:28.30,
  trigger_price:26.52,theoretical_trigger_price:26.5111,safe_price:26.51,trigger_gain_pct:3.07,
  start_day:'2026-12-02',end_day:'2026-12-15',window_days:10,window_limit:10,days_to_roll_off:0};
const minute={points:[{t:'15:00',price:23.30,bar_vol:114955}],pre_close:25.73};
const kline={bars:[{date:'2026-12-15',open:25.35,high:25.73,low:23.16,close:23.30,volume:1576982}]};
for(const risk of [base,tradableRisk({...base,trigger_price:26.5111,theoretical_trigger_price:null})]){
  showRisk(risk);
  assert.match($('risk').innerHTML,/触发价 26\.52/);
  assert.match($('risk').innerHTML,/第10\/10日 · 次日滑出/);
  for(const [id,mode] of [['intraday',null],['candles',0]]){
    plot(id,{anomaly:risk,minute,kline},mode);
    assert.match($(id).innerHTML,/异动 26\.52/);
    assert.doesNotMatch($(id).innerHTML,/异动 26\.51/);
  }
}
showRisk({...base,benchmark_estimated:true,upper_limit:25.72});
assert.match($('risk').innerHTML,/估算触发价 26\.52/);
assert.match($('risk').innerHTML,/超涨停 \/ 今日不可达/);
assert.doesNotMatch($('risk').innerHTML,/实时触发价/);
""")


def test_forecast_replaces_s1_progress_and_shades_price_window_only():
    run_js(r"""
group=7;
const base={rule:'S1+',rule_label:'10日4次',trigger_price:16.54,theoretical_trigger_price:16.539,
  safe_price:16.53,price:15.92,pre_close:15.04,start_day:'2026-12-10',end_day:'2026-12-15',
  window_days:4,window_limit:10,price_start_day:'2026-12-15',price_window_days:1,price_window_limit:3,
  s1_count:1,s1_start_day:'2026-12-10',s1_window_days:4,s1_window_limit:10,s1_projected_count:2,
  tomorrow_rule:'S2+',tomorrow_rule_label:'10日100%',tomorrow_trigger_price:20.52,
  tomorrow_theoretical_trigger_price:20.5125,tomorrow_safe_price:20.51,tomorrow_upper_limit:17.51,
  tomorrow_window_days:8,tomorrow_window_limit:10,tomorrow_day:'2026-12-16',
  tomorrow_start_day:'2026-12-07',tomorrow_price_start_day:'2026-12-07',tomorrow_price_window_days:8,
  tomorrow_price_window_limit:10,tomorrow_s1_count:2,tomorrow_s1_day:5,tomorrow_s1_start_day:'2026-12-10',
  tomorrow_s1_window_days:5,tomorrow_s1_window_limit:10};
showRisk(base);
assert.match($('risk').innerHTML,/计价 12-15起 · 第1\/3日/);
assert.match($('risk').innerHTML,/计次 12-10起 · 第4\/10日 · 截至昨日 1\/4 · 含今日推演 2\/4/);
const bars=['2026-12-10','2026-12-11','2026-12-14','2026-12-15']
  .map(date=>({date,open:15,close:15,high:16,low:14,volume:1000}));
plot('candles',{anomaly:base,minute:{pre_close:15.04},kline:{bars}},0);
assert.match($('candles').innerHTML,/3日窗 · 第1\/3日 \(12-15起\)/);
assert.doesNotMatch($('candles').innerHTML,/12-10起/);
const future=tomorrowRisk(base);
showRisk(future);
assert.match($('risk').innerHTML,/计价 12-07起 · 第8\/10日/);
assert.match($('risk').innerHTML,/计次 12-10起 · 第5\/10日 · 次日预计 2\/4/);
assert.match($('risk').innerHTML,/超涨停 \/ 次日不可达/);
assert.doesNotMatch($('risk').innerHTML,/截至昨日|含今日推演/);
""")


def test_mobile_and_desktop_keep_estimates_separate_and_show_source_status():
    run_js(r"""
const live={code:'603370.XSHG',name:'华新精科',rule:'S2+',rule_label:'10日100%',gain_pct:10.02,
  price:36.58,deviation_pct:74.54,window_days:6,window_limit:10,trigger_price:41.90,safe_price:41.89,
  theoretical_trigger_price:41.8931,yesterday_streak_label:'昨4连板',streak_label:'5连板',quote_source:'公开行情'};
const wrong={...live,code:'000555.XSHE',name:'神州信息',rule:'A1+'};
const estimated={...live,code:'002268.XSHE',name:'电科网安',estimated:true,stock_estimated:true,quote_source:'昨收估算'};
const lowEstimated={...estimated,code:'000001.XSHE',name:'低偏离估算',deviation_pct:18.5};
board={anomaly_radar:{day:'2026-12-15',hot_deviations:[wrong,estimated,live],estimated_watch:[estimated,lowEstimated],
  coverage_count:1,universe:3,estimated_count:1,watch_updated_at:'2026-12-15',
  notice_status:{synced_days:17,missing_days:['2026-12-11'],failed_days:['2026-12-11'],anchor_pending_days:['2026-12-14']}}};
group=7;radarTab=2;
for(const narrow of [false,true]){
  mobile.matches=narrow;
  radarTable('');
  const rows=$('quotes').innerHTML;
  assert.match(rows,/华新精科.*未获实盘价 \/ 昨收估算.*电科网安/s);
  assert.ok($('radarStatus').textContent.includes('10日偏离 ≥40% 且近5日涨停'));
  assert.match(rows,/昨4连板 · 5连板/);
  assert.match(rows,/公开行情/);
  assert.doesNotMatch(rows,/神州信息/);
  assert.doesNotMatch(rows,/低偏离估算/);
  assert.equal(visible.filter(row=>row.code===estimated.code).length,1);
  assert.match($('radarStatus').textContent,/实盘覆盖 1\/3.*估算 1 只.*公告缺口 2026-12-11.*锚点待重建 2026-12-14/);
}
radarTab=3;
radarTable('');
assert.match($('radarStatus').textContent,/监控名单更新 2026-12-15.*公告已核验 17 日/);
""")


def test_monitoring_sections_desktop_and_mobile():
    run_js(r"""
const active={code:'603030.XSHG',name:'全筑股份',status:'监管中',start_date:'2026-12-04',
  end_date:'2026-12-17',window_day_label:'第8日',remaining_days:2};
const past={...active,code:'000555.XSHE',name:'历史样本',status:'已结束',window_day_label:'第10日',
  end_date:'2026-12-14',remaining_days:0};
board={anomaly_radar:{day:'2026-12-15',key_monitoring:[past,active],
  recent_severe:[{code:'000721.XSHE',name:'近期样本',rule:'S2+',day:'2026-12-11'}]}};
group=7;radarTab=3;
for(const narrow of [false,true]){
  mobile.matches=narrow;
  radarTable('');
  const rows=$('quotes').innerHTML;
  assert.match(rows,/监管期证券 · 1.*全筑股份.*历史监管期证券 · 1.*data-ended.*历史样本.*近期严重异动 \/ 停牌 · 1.*近期样本/s);
  for(const value of ['2026-12-04','2026-12-17','第8日','剩 2 日','已结束'])assert.ok(rows.includes(value));
  assert.doesNotMatch(rows,/剩 0 日/);
}
""")
