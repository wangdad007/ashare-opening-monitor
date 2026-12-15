'use strict';
const $ = id => document.getElementById(id);
const esc = v => String(v ?? '—').replace(/[&<>"']/g, c => '&#'+c.charCodeAt(0)+';');
const num = (v,n=2) => Number.isFinite(v) ? v.toFixed(n) : '—';
const countOf = v => Number.isSafeInteger(v) && v >= 0 ? v : null;
const coord = v => Number.isFinite(v) ? v : 0;
const signed = (v,suffix='') => Number.isFinite(v) ? (v>0?'+':'')+num(v)+suffix : '—';
const pct = v => signed(v,'%');
const color = v => v>0?'up':v<0?'down':'flat';
const change = v => '<b class="'+color(v)+'">'+pct(v)+'</b>';
const money = v => !Number.isFinite(v)?'—':v>=1e8?num(v/1e8)+'亿':num(v/1e4)+'万';
const hms = v => esc(v?.slice?.(11,19));
const bj = ms => new Date(ms+28800000).toISOString().slice(0,21).replace('T',' ');
const sec = v => Number.isFinite(v) && v >= 0 ? (v/1000).toFixed(2).replace(/\.?0+$/,'') + ' 秒' : '—';
const latency = v => '<span class="badge '+(v==null||v<0?'flat':v<=3000?'down':v<=5000?'warn':'up')+'">'+sec(v)+'</span>';
const empty = label => '<div class="empty">'+esc(label)+'</div>';
const ids = ['0925','0932','1301','1431'];
const indices = ['上证指数','深证成指','创业板指','沪深300'];
let data, board={}, stats={}, win='', offset=0, generation=0, timer;
let disconnected=false, source, fallback=false, grace, retry, polling;
const interval=()=>$('rate').value==='sse'?1000:Number($('rate').value)*1000;
const pins = new Set(JSON.parse(localStorage.getItem('live-stars')||'[]'));
function theme(dark){
  document.documentElement.classList.toggle('dark',dark);
  $('theme').textContent=dark?'日间':'暗色';
  localStorage.setItem('live-theme',dark?'dark':'light');
}
theme(localStorage.getItem('live-theme')==='dark');
$('theme').onclick=()=>theme(!document.documentElement.classList.contains('dark'));
function clock(){
  const now=Date.now()+offset;
  $('clock').textContent=bj(now).slice(11);
  $('cn').textContent='CN '+bj(now).slice(11);
  const t=board.latest_tick_time;
  const age=(now-Date.parse(t))/1000;
  $('age').textContent=t?'行情 '+t.slice(11,19)+' · '+(board.is_demo?'演练回放':age<0?'请核对时钟':age>86400?'历史快照':num(age,1)+' 秒前'):'等待行情帧';
  $('state').classList.toggle('fresh',!!data&&!board.is_demo&&!disconnected&&age>=0&&age<=12&&!!interval());
  if(!data)$('state').textContent=$('rate').value==='0'?'已暂停定格':disconnected?'连接中断':'正在读取';
  if(data){
    $('state').textContent=$('rate').value==='0'?'已暂停定格':disconnected?'连接中断':board.is_demo?'离线演练模式':
      board.is_cached_baseline?(board.cache_label.includes('11:30')?'午休实盘缓存':'实盘缓存'):
      !data.has_live_board?(data.has_telemetry?'仅统计模式':'等待数据'):!t||age>12?'行情待更新':source&&!fallback?'SSE实时推送':'实时连接中';
  }
}
setInterval(clock,100);
function chart(values,base,isLag=false){
  values=values.filter(Number.isFinite);
  base=coord(base);
  if(!values.length) return empty('等待推送');
  const top=Math.max(base,...values,isLag?3600:base), low=isLag?0:Math.min(base,...values);
  const y=v=>coord(92-82*(v-low)/(top-low||1));
  const points=values.map((v,i)=>[1000*i/Math.max(1,values.length-1),y(v)].join(',')).join(' ');
  return `<svg viewBox="0 0 1000 100" preserveAspectRatio="none" role="img" aria-label="${isLag?'延迟走势':'指数走势，虚线为昨收'}">
    <polygon points="0,100 ${points} 1000,100" fill="currentColor" opacity=".08"/>
    <polyline points="${points}" fill="none" stroke="currentColor" stroke-width="2" vector-effect="non-scaling-stroke"/>
    <path d="M0 ${y(base)} H1000" stroke="${isLag?'var(--up)':'var(--flat)'}" stroke-dasharray="5 4" vector-effect="non-scaling-stroke"/></svg>`;
}
function cards(old){
  $('indices').innerHTML=barCodes.filter(code=>core.includes(code)||(!board.is_demo&&item(code)?.price>0)).map(code=>{
    const name=BOARD_NAMES[code], r=item(code)||{}, before=old.indices?.find(row=>row.code===code)?.price;
    const flash=before!=null && r.price!=null && before!==r.price && old.day===board.day;
    return `<article class="${flash?'flash '+color(r.price-before):''}" >
      <div class="line"><h2>${name} <small>${esc(r.bare_code)}</small></h2>${latency(r.lag_ms)}</div>
      <div class="line ${color(r.gain_pct)}"><span class="price">${num(r.price)}</span><b>${pct(r.gain_pct)}　${signed(r.change_pts)}</b></div>
      <div class="${color(r.gain_pct)}">${board.is_cached_baseline?'':chart((r.sparkline||[]).map(p=>p.price),r.pre_close)}</div>
      <small>交易所 ${hms(r.tick_time)}</small>
      <footer><span>今开 ${num(r.open_price)}</span><span>昨收 ${num(r.pre_close)}</span><span>成交额 ${money(r.amount)}</span></footer>
      <button data-index="${code}" aria-label="查看${name}行情"></button></article>`;
  }).join('');
  $('indices').querySelectorAll('button').forEach(button=>button.onclick=()=>{
    picked=button.dataset.index;period=0;openStock();view(true);draw();
  });
}
function traffic(){
  const q=board.quota||data.ws_telemetry||{};
  const used=q.server_used_mb??q.estimated_bytes_mb, max=q.server_limit_mb;
  const label=used==null?'暂无用量':q.server_used_mb==null?'估算':'已用';
  return {used,max,text:'米筐日流量 '+label+(used==null?'':num(used,1))+' / '+num(max,0)+' MB'};
}
let hoverX;
function metrics(){
  const s=stats, series=s.series||[];
  $('sample').innerHTML='<b class="up">3 秒达标红线</b>　最近 '+series.length+' 帧';
  $('plot').innerHTML=chart(series.map(p=>p.lag_ms),3000,true);
  const showSample=x=>{
    const box=$('plot').getBoundingClientRect();
    const point=series[Math.round((x-box.left)/box.width*(series.length-1))];
    if(point) $('sample').textContent='红线 3 秒　'+point.t+' · '+sec(point.lag_ms);
  };
  $('plot').onpointermove=$('plot').onclick=e=>showSample(hoverX=e.clientX);
  if($('plot').matches(':hover')&&hoverX!=null)showSample(hoverX);
  const {used,max,text}=traffic();
  const metric=(label,v,note)=>`<div><small>${label}</small><b>${v}</b><small>${note}</small></div>`;
  $('metrics').innerHTML=metric('中位延迟',sec(s.median_ms),'样本 '+num(s.count,0))+
    metric('P95 延迟',sec(s.p95_ms),'最高 '+sec(s.max_ms))+
    metric('≤3 秒达标率',num(s.within_3s_pct,1)+'%','≤1 秒 '+num(s.within_1s_pct,1)+'%')+
    metric('WS 已收帧 / 档位',num(board.frames,0)+' · '+esc(board.tier),
      text+(Number.isFinite(max)&&max>0&&Number.isFinite(used)&&used>=0?`<progress value="${used}" max="${max}"></progress>`:''));
  $('verdict').textContent=s.median_ms==null?'等待有效延迟样本':(s.median_ms<=3000?'中位延迟达标':'中位延迟超时')+
    ' · '+sec(s.median_ms)+'，'+num(s.within_3s_pct,1)+'% 推送在 3 秒内到达';
}
function tabs(id,labels,active,select){
  $(id).innerHTML=labels.map((label,i)=>`<button class="${i===active?'active':''}">${esc(label)}</button>`).join('');
  [...$(id).children].forEach((b,i)=>b.onclick=()=>select(i));
}
function star(r){
  const on=pins.has(r.code);
  return `<button class="star ${on?'on':''}" data-code="${esc(r.code)}" aria-label="${on?'移除':'置顶'}${esc(r.name)}">${on?'★':'☆'}</button>`;
}
document.addEventListener('click',e=>{
  const code=e.target.dataset.code;
  if(!code)return;
  if(pins.has(code))pins.delete(code);else pins.add(code);
  localStorage.setItem('live-stars',JSON.stringify([...pins]));classic();
});
function widthText(w){
  if(!w)return '暂无黄金窗数据';
  const b=w.breadth;
  return (w.is_demo?'【演练】':'')+w.window_title+' · 上涨 '+(countOf(b.up)??'—')+'　平盘 '+(countOf(b.flat)??'—')+'　下跌 '+(countOf(b.down)??'—')+
    '　涨停 '+(countOf(b.limit_up)??'—')+'　跌停 '+(countOf(b.limit_down)??'—')+'　'+(b.mood??'');
}
function windows(){
  const w=data.golden_windows.find(w=>w.window_id===win);
  tabs('wins',ids.map(id=>id.slice(0,2)+':'+id.slice(2)),ids.indexOf(win),i=>{win=ids[i];windows()});
  if(!w){$('breadth').innerHTML=empty('该窗口尚未生成');return}
  const [up,flat,down]=['up','flat','down'].map(k=>countOf(w.breadth[k])??0);
  const leaders=(label,rows,sealed)=>'<div><b>'+label+'</b>'+rows.slice(0,8).map(r=>
    `<div class="line"><span>${esc(r.name)}　${esc(r.bare_code)}</span><span>${num(r.price)}　${change(r.gain_pct)}　${sealed?'封单 '+money(r.seal_amount):money(r.window_money)}</span></div>`).join('')+'</div>';
  $('breadth').innerHTML=`<div class="line"><b>${esc(widthText(w))}</b>${w.preview_available?'<button id="preview">查看该窗完整邮件预览 ↗</button>':''}</div>
    <svg class="bar" preserveAspectRatio="none" viewBox="0 0 ${up+flat+down||1} 1">${['up','flat','down'].map((k,i)=>`<rect class="${k}" x="${[0,up,up+flat][i]}" width="${[up,flat,down][i]}" height="1"/>`).join('')}</svg>
    <div class="line">${Object.values(w.indices).map(r=>`<span>${esc(r.name)}　${num(r.price)}　${change(r.gain_pct)}</span>`).join('')}</div>
    <div class="pair">${leaders('领涨活票 · 窗口成交额',w.active_leaders,false)}${leaders('涨停情绪标杆 · 买一封单',w.limit_up_benchmarks,true)}</div>`;
  if($('preview'))$('preview').onclick=()=>{document.querySelector('iframe').src=w.preview_url;$('mail').showModal()};
}
function render(next){
  const old=board, switched=data?.day!==next.day;
  data=next;
  const t=data.ws_telemetry||{}, l=t.ws_latency_ms||{};
  board=data.live_board||{};
  if(board.frames==null&&t.ws_frames!=null)board={...board,frames:t.ws_frames,tier:board.tier??t.ws_tier_history?.at(-1)?.tier,quota:board.quota?.estimated_bytes_mb!=null?board.quota:t};
  stats=(board.latency?.count!=null||board.latency?.median_ms!=null)?board.latency:{...l,count:l.count??l.samples,median_ms:l.median_ms??l.median,p95_ms:l.p95_ms??l.p95,max_ms:l.max_ms??l.max,series:board.latency?.series||[]};
  $('banner').textContent=board.is_demo?'当前为离线演练数据（非实盘行情），用于验收界面布局与延迟展示；切入云端实盘后自动展示真实米筐 WS 推送':
    board.is_cached_baseline?'当前为'+board.cache_label.replace('今日',data.day===today()?'今日':data.day+' ')+
      (board.cache_label.includes('11:30')?'，可对照同花顺上午收盘价核对一致性':''):
    data.has_live_board?'':data.has_telemetry?'已连上云端'+(data.day===bj(Date.now()+offset).slice(0,10)?'今日':data.day)+'遥测数据，重启/切入新版后将显示逐笔指数与多周期涨速':'等待云端生成行情快照';
  if(fallback)$('banner').textContent='实时推送不可用，已切换至 1 秒轮询。'+$('banner').textContent;
  if(mobile.matches&&board.is_demo&&!fallback)$('banner').textContent='离线演练 · 非实盘行情';
  $('banner').hidden=!$('banner').textContent;
  const days=[...new Set([today(),data.day,...data.available_days])].sort().reverse();
  if([...$('day').options].map(o=>o.value).join()!==days.join())$('day').replaceChildren(...days.map(d=>new Option(d,d)));
  $('day').value=data.day;
  if(switched||!win)win=data.golden_windows.at(-1)?.window_id||'';
  if(switched){pickedTier=pickedRecord=picked='';$('manualCopy').hidden=true;$('notice').textContent=''}
  const grid=$('grid'), {scrollTop,scrollLeft}=grid, active=document.activeElement;
  const parent=active.parentElement, index=parent?[...parent.children].indexOf(active):-1;
  const inTable=grid.contains(active);
  classic();clock();cards(old);metrics();windows();
  if(!switched){
    if(!active.isConnected){
      const target=inTable&&active.dataset.code
        ?$('quotes').querySelector('[data-code="'+CSS.escape(active.dataset.code)+'"]')
        :active.id?$(active.id):parent?.children[index];
      target?.focus({preventScroll:true});
    }
    grid.scrollTop=scrollTop;
    grid.scrollLeft=scrollLeft;
  }
  $('share').disabled=false;
}
let chosen='';
const boardQuery=()=>chosen?'?day='+encodeURIComponent(chosen):'';
async function poll(id){
  const start=Date.now(), controller=polling=new AbortController();
  try{
    const res=await fetch('/api/live-board'+boardQuery(),{cache:'no-store',signal:controller.signal});
    if(!res.ok)throw Error(res.status===401?'访问口令失效，请重新进入大屏':'读取失败');
    const next=await res.json();
    if(id!==generation||controller.signal.aborted)return;
    offset=next.server_epoch_ms-(start+Date.now())/2;
    disconnected=false;
    render(next);
  }catch(e){
    if(id===generation&&!controller.signal.aborted){
      disconnected=true;
      $('banner').hidden=false;
      $('banner').textContent=(fallback?'实时推送中断，1 秒轮询失败 · ':'')+e.message+'，当前画面未更新';
    }
  }finally{
    if(id===generation&&!controller.signal.aborted&&interval())
      timer=setTimeout(()=>poll(id),Math.max(100,interval()-(Date.now()-start)));
  }
}
function downgrade(id){
  fallback=true;
  $('banner').hidden=false;
  $('banner').textContent='实时推送不可用，已切换至 1 秒轮询。';
  poll(id);
}
function connect(id){
  const stream=source=new EventSource('/api/live-board/stream'+boardQuery());
  stream.addEventListener('board',event=>{
    if(stream!==source)return;
    const next=JSON.parse(event.data);
    clearTimeout(grace);grace=null;
    clearTimeout(timer);polling?.abort();
    fallback=disconnected=false;
    offset=next.server_epoch_ms-Date.now();
    render(next);
  });
  stream.onerror=()=>{
    if(stream!==source)return;
    if(!fallback&&!grace){
      disconnected=true;
      grace=setTimeout(()=>downgrade(id),3000);
    }
    // HTTP 503 and other terminal errors disable native reconnection.
    if(stream.readyState===EventSource.CLOSED){
      stream.close();source=null;
      retry=setTimeout(()=>connect(id),5000);
    }
  };
}
function stop(){
  generation++;
  source?.close();source=null;
  polling?.abort();
  clearTimeout(timer);clearTimeout(grace);clearTimeout(retry);
  grace=null;fallback=false;
}
function refresh(){
  stop();
  if($('rate').value==='sse'){
    if(window.EventSource)connect(generation);
    else downgrade(generation);
  }else if(interval()||chosen&&chosen!==data?.day)poll(generation);
  else if(data)render(data);
  clock();
}
$('day').onchange=()=>{chosen=$('day').value;refresh()};
$('rate').onchange=refresh;
window.addEventListener('beforeunload',stop);
const today=()=>bj(Date.now()+offset).slice(0,10);
const core=['000001.XSHG','399001.XSHE','399006.XSHE','000300.XSHG'];
$('share').onclick=async()=>{
  const area=$('manualCopy'), notice=$('notice');
  const mode=board.is_demo?'离线演练':board.is_cached_baseline?'缓存快照':data.day!==today()?'历史快照':'';
  const telemetry=data.ws_telemetry;
  const time=board.latest_tick_time||board.updated_at||telemetry?.updated_at;
  const count=board.counts?.tracked_stocks??board.stocks?.length??telemetry?.ws_tier_history?.at(-1)?.stocks;
  const text=[
    `${data.day} ${time?time.slice(11,19):'行情时刻未知'} ${mode}延迟验收${disconnected?'（连接中断）':$('rate').value==='0'?'（已暂停）':''}`,
    `档位 ${board.tier??'—'}，股票 ${count??'—'} 只，中位延迟 ${sec(stats.median_ms)}，P95 ${sec(stats.p95_ms)}，≤3 秒达标率 ${num(stats.within_3s_pct,1)}%`,
    traffic().text,'最新黄金窗 · '+widthText(data.golden_windows.at(-1))
  ].join('\n');
  area.hidden=true;
  try{await navigator.clipboard.writeText(text);notice.textContent='已复制'}
  catch{area.hidden=false;area.value=text;area.select();notice.textContent='请手动复制下方文字'}
};
const groups=['全部监控池','沪深主板','创业板','科创板','V4核心妖股','三板组','自选 ★','异动雷达'];
const columns='★/序号 代码 名称 涨幅% 现价 涨速% 涨跌 所属行业 换手% 分类标示 委比% 量比 现量 总量 总金额 流通市值 总市值 流通股本 总股本 买一 卖一 昨收 最高 最低 振幅% 开盘涨幅 5日涨幅 行情时间/延迟'.split(' ');
const keys='star bare_code name gain_pct price speed change_pts sector turnover_pct board_tag weibi_pct vol_ratio now_vol_lots total_vol_lots amount float_mv total_mv float_shares total_shares b1 a1 pre_close high low amplitude_pct open_gain_pct gain_5d_pct lag_ms'.split(' ');
const BOARD_NAMES=Object.fromEntries([...core,'000688.XSHG'].map((code,i)=>[code,indices[i]||'科创50']));
const barCodes=[...core.slice(0,3),'000688.XSHG',core[3]];
const compact=v=>!Number.isFinite(v)?'--':v>=10000?money(v):num(v,Number.isInteger(v)?0:1);
const tags=r=>[r.board_tag?`<span class="tag">${esc(r.board_tag)}</span>`:'',r.is_v4?'<span class="tag v4">V4</span>':'',r.is_sanbanzu?'<span class="tag sb">三板组</span>':''].join('');
let picked='',group=0,sort=3,order=-1,period=0,relMode=0,visible=[],loaded,loading,loadKey='',loadStamp=0;
const item=code=>board.indices?.find(r=>r.code===code)||board.stocks?.find(r=>r.code===code)||board.anomaly_radar?.by_code?.[code]||visible.find(r=>r.code===code);
const boardTag=r=>r.board_tag||(/^30/.test(r.code)?'创':/^68/.test(r.code)?'科':'主');
const mobile=window.matchMedia?.('(max-width: 768px)')||{matches:false};
let inDetail=false;
function menu(open){
  $('more').setAttribute('aria-expanded',String(open));
  $('options').classList.toggle('open',open);
}
$('more').onclick=()=>menu($('more').getAttribute('aria-expanded')!=='true');
document.addEventListener('click',e=>{if(!e.target.closest('#more,#options'))menu(false)});
$('reload').onclick=()=>{
  menu(false);loadStamp=0;
  if(interval())refresh();
  else poll(generation);
};
$('find').onclick=()=>{
  const open=$('filters').classList.toggle('searching');
  if(open)$('search').focus();
  else{$('search').value='';filterList()}
};
function setDetail(open){
  inDetail=open;
  document.documentElement.classList.toggle('stockOpen',open);
  if(open)$('detail').scrollTop=0;
}
function openStock(){
  if(!mobile.matches)return;
  if(!inDetail)history.pushState({stock:true},'');
  setDetail(true);
}
$('back').onclick=()=>history.back();
window.addEventListener('popstate',e=>{
  if($('large').open)$('large').close();
  setDetail(mobile.matches&&!!e.state?.stock);
  classic();
});
mobile.addEventListener?.('change',()=>{setDetail(mobile.matches&&!!history.state?.stock);classic()});
function step(delta){
  const row=visible[visible.findIndex(isPicked)+delta];
  if(!row)return;
  picked=row.code;pickedRecord=recordKey(row);pickedTier=row.tierKey||'';
  $('detail').scrollTop=0;classic();
}
$('prev').onclick=()=>step(-1);
$('next').onclick=()=>step(1);
function reveal(id){
  const bar=$(id),button=bar.children[id==='groups'?group:radarTab];
  if(!mobile.matches||!button)return;
  bar.scrollLeft=button.offsetLeft-(bar.clientWidth-button.offsetWidth)/2;
}
function view(list){
  $('find').hidden=!list;
  $('classic').hidden=!list;
  document.querySelector('main').hidden=list;
  $('listView').classList.toggle('active',list);
  $('slaView').classList.toggle('active',!list);
  if(list)classic();
}
$('listView').onclick=()=>view(true);
$('slaView').onclick=()=>view(false);
function cell(r,k,i){
  const v=r[k];
  if(k==='star')return `<td>${star(r)}${i+1}</td>`;
  if(k==='board_tag')return '<td>'+pill(r.anomaly_badge,r.anomaly_tone)+tags({...r,board_tag:boardTag(r)})+'</td>';
  if(k==='lag_ms')return `<td>${hms(r.tick_time)} / ${latency(v)}</td>`;
  if(v==null||v==='')return '<td>--</td>';
  if(['sector','bare_code','name'].includes(k))return `<td title="${esc(v)}">${esc(v)}</td>`;
  if(k==='now_vol_lots')return `<td class="${esc(r.now_vol_dir)}">${compact(v)}${r.now_vol_dir==='up'?'↑':r.now_vol_dir==='down'?'↓':''}</td>`;
  if(['total_vol_lots','amount','float_mv','total_mv','float_shares','total_shares'].includes(k))return '<td>'+compact(v)+'</td>';
  const quote=['price','high','low','b1','a1'].includes(k);
  const move=k==='change_pts'||(k.endsWith('_pct')&&!['turnover_pct','amplitude_pct'].includes(k));
  return `<td class="${quote?color(v-r.pre_close):move?color(v):''}">${move?signed(v):num(v)}</td>`;
}
let radarTab=0, radarSort=-1, radarOrder=1, lines=localStorage.getItem('live-redline')!=='off';
const radarTitles=['今明严重异动','多次异动(第X日)','热门偏离榜','近期与重点监控'];
const pill=(text,tone='amber')=>text?'<span class="riskPill '+esc(tone)+'">'+esc(text)+'</span>':'';
const pair=(a,b)=>a+'<small>'+b+'</small>';
const amountPct=(v,p,n=2)=>pair(num(v,n),pct(p));
const trigNum=r=>num(r?.trigger_price);
const priceStart=r=>r.price_start_day??r.a1_start_day??r.start_day;
const priceDays=r=>r.price_window_days??r.a1_window_days??r.window_days;
const priceLimit=r=>r.price_window_limit??(r.a1_start_day?3:r.window_limit);
const progress=(days,limit)=>Number.isFinite(days)&&Number.isFinite(limit)?'第'+days+'/'+limit+'日':'';
const datePart=day=>day?.slice(5);
const countWindow=r=>[datePart(r.s1_start_day)&&datePart(r.s1_start_day)+'起',progress(r.s1_window_days??r.s1_day,r.s1_window_limit??10)].filter(Boolean).join(' · ');
const priceWindow=r=>priceStart(r)===''?'起算待核验':
  [datePart(priceStart(r))&&datePart(priceStart(r))+'起',progress(priceDays(r),priceLimit(r))].filter(Boolean).join(' · ');
const slideText=days=>days===0?' · 次日滑出':Number.isFinite(days)?' · 剩 '+days+' 日滑出':'';
const estimatedRisk=r=>r.estimated||r.stock_estimated||r.benchmark_estimated;
const reachability=r=>Number.isFinite(r.trigger_price)&&Number.isFinite(r.upper_limit)&&r.trigger_price>r.upper_limit
  ? '超涨停 / '+(r.forecast?'次日不可达':'今日不可达'):'';
const quoteSource=r=>r.quote_source||(r.stock_estimated?'个股昨收估算':'');
const streaks=r=>[r.yesterday_streak_label,r.streak_label].filter(Boolean).join(' · ');
// Saved snapshots from before the tick-price change still have the exact safe tick.
function tradableRisk(r){
  if(!r)return r;
  const firstTick=(safe,rule)=>(Math.round(safe*100)+(rule?.endsWith('-')?-1:1))/100;
  if(!Number.isFinite(r.theoretical_trigger_price)&&Number.isFinite(r.safe_price)&&Number.isFinite(r.trigger_price)){
    const trigger_price=firstTick(r.safe_price,r.rule);
    r={...r,trigger_price,theoretical_trigger_price:r.trigger_price,
      trigger_gain_pct:r.pre_close>0?(trigger_price/r.pre_close-1)*100:r.trigger_gain_pct,
      today_space_pct:r.price>0&&r.pre_close>0?(trigger_price-r.price)/r.pre_close*100:r.today_space_pct,
      distance_to_trigger_pct:r.price>0?(trigger_price/r.price-1)*100:r.distance_to_trigger_pct};
  }
  if(!Number.isFinite(r.tomorrow_theoretical_trigger_price)&&Number.isFinite(r.tomorrow_safe_price)&&Number.isFinite(r.tomorrow_trigger_price)){
    const tomorrow_trigger_price=firstTick(r.tomorrow_safe_price,r.tomorrow_rule);
    const gain=r.tomorrow_pre_close>0?(tomorrow_trigger_price/r.tomorrow_pre_close-1)*100:r.tomorrow_trigger_gain_pct;
    r={...r,tomorrow_trigger_price,tomorrow_theoretical_trigger_price:r.tomorrow_trigger_price,
      tomorrow_trigger_gain_pct:gain,tomorrow_space_pct:gain??r.tomorrow_space_pct};
  }
  return r;
}
function syncLines(){
  document.querySelectorAll('.redline').forEach(el=>{el.checked=lines});
}
document.querySelectorAll('.redline').forEach(el=>el.onchange=()=>{
  lines=el.checked;
  localStorage.setItem('live-redline',lines?'on':'off');
  syncLines();draw();
});
syncLines();
const ruleText=v=>v==='预计3次异动'?'两次异动':v;
const windowCell=r=>pair(pct(r.deviation_pct),esc(ruleText(r.rule_label)));
const commonCols=[
  ['★/序号','star',(r,i)=>star(r)+(i+1)],
  ['代码','bare_code',r=>esc(r.bare_code||r.code?.slice?.(0,6))],
  ['名称','name',r=>pair(esc(r.name),pill(progress(priceDays(r),priceLimit(r))||r.window_day_label)+'<span class="sourceLine">'+esc(quoteSource(r)||(estimatedRisk(r)?'估算':''))+'</span>')]
];
const sector=['板块','sector',r=>esc(r.sector||'--')];
let pickedTier='',pickedRecord='';
const recordKey=r=>[r.status,r.rule,r.day,r.start_date,r.end_date,r.start,r.end].join('/');
const isPicked=r=>r.code===picked&&(group!==7||radarTab!==3||recordKey(r)===pickedRecord);
const tierCell=r=>r.risks.map((v,i)=>
  '<span data-tier="'+i+'" title="'+esc(ruleText(v.rule_label)||v.tier)+'">'+pill(v.tier,v===r.activeRisk?v.badge_tone:'monitor')+'</span>'
).join('');
const severeCols=[
  ['触发梯队','tier',tierCell],
  ['现价','price',r=>num(r.price)],['涨幅%','gain_pct',r=>change(r.gain_pct)],
  ['当前偏离','deviation_pct',windowCell],
  ['触发价','trigger_price',r=>pair(trigNum(r),pct(r.trigger_gain_pct))],
  ['安全压制价','safe_price',r=>'<b class="up">'+num(r.safe_price)+'</b>'],
  ['当日空间','today_space_pct',r=>pct(r.today_space_pct)],
  ['次日空间','tomorrow_space_pct',r=>pair(pct(r.tomorrow_space_pct),num(r.tomorrow_trigger_price))],
  sector
];
const multiCols=[
  ['风险梯队','tier',tierCell],
  ['当前偏离','deviation_pct',windowCell],
  ['预计下次异动价','trigger_price',r=>pair(trigNum(r),pct(r.trigger_gain_pct))],
  ['安全压制价','safe_price',r=>num(r.safe_price)],
  ['现价 / 涨幅','price',r=>amountPct(r.price,r.gain_pct)],
  ['起算 / 进度','price_start_day',r=>pair('计价 '+esc(priceWindow(r)),r.s1_count?'计次 '+esc(countWindow(r)):'')],sector
];
const hotCols=[
  ['涨幅%','gain_pct',r=>pair(change(r.gain_pct),esc(streaks(r)))],
  ['涨幅偏离值','deviation_pct',windowCell],
  ['当日空间','today_space_pct',r=>pair(pct(r.today_space_pct),esc(ruleText(r.rule_label)))],
  ['次日空间','tomorrow_space_pct',r=>pair(pct(r.tomorrow_space_pct),esc(r.tomorrow_rule_label))],
  ['触发 / 压制','trigger_price',r=>pair(trigNum(r),num(r.safe_price))],sector
];
const recentCols=[
  ['日期','day',r=>esc(r.day||r.start_date)],
  ['状态 / 规则','status',r=>r.status==='已结束'?'已结束':pill(r.status||r.rule,'monitor')],
  ['开始','start_date',r=>pair(esc(r.start_date||r.start),r.start_date?'09:00':'')],
  ['结束','end_date',r=>pair(esc(r.end_date||r.end),r.end_date?'15:00':'')],
  ['剩余 / 偏离','remaining_days',r=>r.status==='已结束'?'—':r.status?'剩 '+esc(r.remaining_days??'--')+' 日':pct(r.pct)]
];
function tomorrowRisk(r){
  r=tradableRisk(r);
  if(!Number.isFinite(r.tomorrow_trigger_price))return r;
  const days=r.tomorrow_window_days;
  const limit=r.tomorrow_window_limit??(r.tomorrow_rule==='S3+'?30:10);
  const composite=['S1+','resumption_10d'].includes(r.tomorrow_rule);
  return {...r,forecast:true,rule:r.tomorrow_rule,rule_label:'明日推演 · '+(r.tomorrow_rule_label||r.tomorrow_rule),
    trigger_price:r.tomorrow_trigger_price,trigger_gain_pct:r.tomorrow_trigger_gain_pct,
    theoretical_trigger_price:r.tomorrow_theoretical_trigger_price,
    safe_price:r.tomorrow_safe_price,safe_gain_pct:r.tomorrow_safe_gain_pct,upper_limit:r.tomorrow_upper_limit,
    start_day:r.tomorrow_start_day,end_day:r.tomorrow_day||r.end_day,
    window_limit:limit,window_days:days,window_day_label:'第'+days+'日',days_to_roll_off:Math.max(0,limit-days),
    price_start_day:r.tomorrow_price_start_day??(composite?'':undefined),price_window_days:r.tomorrow_price_window_days,
    price_window_limit:r.tomorrow_price_window_limit,a1_start_day:null,a1_window_days:null,
    s1_count:r.tomorrow_s1_count,s1_day:r.tomorrow_s1_day,s1_projected_count:null,
    s1_confirmed_count:null,s1_start_day:r.tomorrow_s1_start_day,
    s1_window_days:r.tomorrow_s1_window_days,s1_window_limit:r.tomorrow_s1_window_limit,
    today_space_pct:null,deviation_pct:r.tomorrow_deviation_pct,scenarios:r.tomorrow_scenarios};
}
function radarCard(r){
  const quote=r.price==null?item(r.code)||r:r;
  const head=`<div class="cardHead">${star(r)}<strong>${esc(r.name)}</strong> ${esc(r.code.slice(0,6))}
    <span class="quote ${color(quote.gain_pct)}">${num(quote.price)}　${change(quote.gain_pct)}</span></div>`;
  if(radarTab===3&&r.status){
    const remaining=r.status==='监管中'?' · 剩 '+esc(r.remaining_days??'--')+' 日':'';
    return `<td>${head}<div>${r.status==='监管中'?pill(r.status,'monitor'):'已结束'}
      ${esc(r.window_day_label||'')}${remaining}</div>${esc(r.start_date)} 至 ${esc(r.end_date)}</td>`;
  }
  const priceProgress=progress(priceDays(r),priceLimit(r))||r.window_day_label||'';
  const meta=[radarTab===2&&streaks(r),quoteSource(r),r.benchmark_estimated?'基准昨收估算':'',
    r.benchmark_stale?'基准陈旧':'',reachability(r)].filter(Boolean).map(esc).join(' · ');
  return `<td>${head}
    <div class="tiers">${r.risks?.length&&r.tier?tierCell(r):''} ${esc(ruleText(r.rule_label)||r.rule||r.status||'')} ${esc(priceProgress)}</div>
    ${radarTab===1&&r.s1_count?`<div class="radarCardMeta">计次 ${esc(countWindow(r))} · 计价 ${esc(priceWindow(r))}</div>`:''}
    <div class="cardStats">${radarTab===3?recentCols.map(([label,,format])=>`<span>${label}<b>${format(r)}</b></span>`).join(''):
      [['触发价',trigNum(r)],['安全压制价',num(r.safe_price)],['今日空间',pct(r.today_space_pct)],['明日空间',pct(r.tomorrow_space_pct)]].map(([label,v])=>`<span>${label}<b>${v}</b></span>`).join('')}</div>
    ${meta?`<div class="radarCardMeta">${meta}</div>`:''}
    ${radarTab===2?'偏离 '+pct(r.deviation_pct):''}</td>`;
}
function radarTable(query){
  const a=board.anomaly_radar||{}, multi=a.multi_anomaly||{};
  tabs('radarTabs',radarTitles,radarTab,i=>{radarTab=i;radarSort=-1;filterList();reveal('radarTabs')});
  $('marks').innerHTML=Object.values(a.benchmarks||{}).map(b=>esc(b.name?.slice?.(0,3))+' '+esc(b.code?.slice?.(0,6))+' '+(b.stale?'陈旧待更新 '+hms(b.tick_time):b.estimated?'昨收':change(b.gain_pct))).join(' · ');
  $('rules').textContent=(a.is_demo?'演练 · ':'')+'规则 '+(a.rules_version||'--');
  const coverage=countOf(a.coverage_count),universe=countOf(a.universe),estimates=countOf(a.estimated_count)??a.estimated_watch?.length;
  const failed=[...new Set([...(a.notice_status?.missing_days||[]),...(a.notice_status?.failed_days||[])])].sort();
  const pending=a.notice_status?.anchor_pending_days||[];
  const status=[a.is_demo?'演练行情':a.premarket_estimate?'盘前昨收估算':
    coverage!=null&&universe!=null?`实盘覆盖 ${coverage}/${universe}`:board.radar_pending?'雷达正在准备':'等待雷达行情'];
  if(radarTab===2)status.unshift('10日偏离 ≥40% 且近5日涨停');
  if(estimates&&!a.premarket_estimate)status.push(`估算 ${estimates} 只 · 单列 ${a.estimated_watch?.length||0} 只`);
  const publicMarks=Object.values(a.benchmarks||{}).filter(b=>b.quote_source==='公开行情');
  if(publicMarks.length)status.push('公开基准 '+publicMarks.map(b=>b.code.slice(0,6)).join('/'));
  if(failed.length)status.push('公告缺口 '+failed.slice(0,3).join('、')+(failed.length>3?` 等 ${failed.length} 日`:''));
  if(pending.length)status.push('锚点待重建 '+pending.slice(0,3).join('、')+(pending.length>3?` 等 ${pending.length} 日`:''));
  if(radarTab===3)status.push(a.watch_updated_at?'监控名单更新 '+a.watch_updated_at:'监控名单未标注更新日期',
    Number.isFinite(a.notice_status?.synced_days)?'公告已核验 '+a.notice_status.synced_days+' 日':'');
  $('radarStatus').textContent=status.filter(Boolean).join(' · ');
  $('radarStatus').title=[failed.length?'公告缺口 '+failed.join('、'):'',pending.length?'锚点待重建 '+pending.join('、'):''].filter(Boolean).join(' · ');
  const cols=commonCols.concat([severeCols,multiCols,hotCols,recentCols][radarTab]);
  const map=new Map();
  let source=0;
  const add=(rows,tier)=>{
    source++;
    for(const raw of rows||[]){
      if(estimatedRisk(raw)&&!a.premarket_estimate&&!a.is_demo)continue;
      const r=tradableRisk(raw);
      const risks=map.get(r.code)||[];
      risks.push({...r,tier:tier(r),tierKey:radarTab+'/'+source});
      map.set(r.code,risks);
    }
  };
  if(radarTab===0){
    add(a.today_severe,r=>r.today_triggered?'已触发':r.limit_up_triggers?'今日将触':'今日临近');
    add((a.tomorrow_severe||[]).map(tomorrowRisk),r=>r.tomorrow_limit_up_triggers?'明日将触':'明日临近');
  }else if(radarTab===1){
    add(multi.resumption_10d,()=>'复牌10日');
    add(multi.s1_multi,r=>'10日'+r.s1_count+'次');
    add(multi.near_s2,r=>'10日偏离'+(Number.isFinite(r.deviation_pct)?Math.round(r.deviation_pct)+'%':'线'));
  }else if(radarTab===2)add((a.hot_deviations||[]).filter(r=>r.rule==='S2+'&&!estimatedRisk(r)),()=>'');
  const grouped=Array.from(map.values(),risks=>{
    const activeRisk=risks.find(v=>v.code===picked&&v.tierKey===pickedTier)||risks[0];
    return {...activeRisk,risks,activeRisk};
  });
  const monitoring=a.key_monitoring||[];
  const sections=radarTab===3?[
    ['监管期证券',monitoring.filter(r=>r.status==='监管中')],
    ['历史监管期证券',monitoring.filter(r=>r.status==='已结束')],
    ['近期严重异动 / 停牌',a.recent_severe||[]]
  ]:[['',grouped]];
  const watchEstimates=(a.estimated_watch||[]).filter(r=>Number.isFinite(r.deviation_pct)&&r.deviation_pct>=40);
  if(radarTab===2&&watchEstimates.length)sections.push(['未获实盘价 / 昨收估算',watchEstimates.map(tradableRisk)]);
  visible=[];
  let body='';
  for(const [title,list] of sections){
    const rows=list.filter(r=>(r.code+' '+r.name).toUpperCase().includes(query));
    if(radarSort>=0){
      const k=cols[radarSort][1];
      const get=r=>k==='star'?Number(pins.has(r.code)):r[k]??({status:r.rule,day:r.start_date,remaining_days:r.pct,start_date:r.start,end_date:r.end})[k];
      rows.sort((a,b)=>{
        const x=get(a),y=get(b);
        if(x==null||y==null)return Number(x==null)-Number(y==null);
        return radarOrder*(typeof x==='number'?x-y:String(x).localeCompare(String(y),'zh-CN',{numeric:true}));
      });
    }
    if(title)body+='<tr class="section"><td colspan="'+cols.length+'">'+title+' · '+rows.length+'</td></tr>';
    if(!rows.length)body+='<tr class="blank"><td colspan="'+cols.length+'">'+(a.day?'暂无匹配记录':'等待异动数据')+'</td></tr>';
    for(const r of rows){
      const index=visible.push(r)-1;
      body+='<tr data-index="'+index+'" class="'+(isPicked(r)?'chosen':'')+'"'+(radarTab===3&&r.status==='已结束'?' data-ended':'')+'>'+(mobile.matches?radarCard(r):cols.map(([label,key,format])=>
        '<td data-label="'+label+'" title="'+esc(r[key]??'')+'">'+format(r,index)+'</td>').join(''))+'</tr>';
    }
  }
  if(!barCodes.includes(picked)&&!visible.some(isPicked)){
    const index=Math.max(0,visible.findIndex(r=>r.code===picked));
    picked=visible[index]?.code||'';
    pickedRecord=picked?recordKey(visible[index]):'';
    if(picked)body=body.replace('data-index="'+index+'" class=""','data-index="'+index+'" class="chosen"');
  }
  $('columns').innerHTML=cols.map(([text],i)=>'<th>'+text+(radarSort===i?(radarOrder>0?'↑':'↓'):'')+'</th>').join('');
  $('quotes').lastBody=null;
  $('quotes').innerHTML=body;
}
function showRisk(a){
  $('risk').hidden=!a;
  $('lineSwitch').hidden=!Number.isFinite(a?.trigger_price);
  if(!a)return;
  const slide=slideText(Number.isFinite(priceLimit(a)-priceDays(a))?Math.max(0,priceLimit(a)-priceDays(a)):a.days_to_roll_off);
  const title=(a.forecast?'推演':estimatedRisk(a)?'估算':board.is_demo?'演练':data?.day&&data.day!==today()?'复盘':'实时')+'触发价 ';
  const info=[pill(ruleText(a.rule_label),a.badge_tone),'计价 '+esc(priceWindow(a)+slide),
    (a.forecast?'推演偏离 ':'当前偏离 ')+pct(a.deviation_pct),title+trigNum(a)+' ('+pct(a.trigger_gain_pct)+')',
    '<b class="up">安全压制价 '+num(a.safe_price)+' ('+pct(a.safe_gain_pct)+')</b>',
    '次日空间 '+pct(a.tomorrow_space_pct)+' ('+num(a.tomorrow_trigger_price)+')'];
  if(!a.forecast)info.push('当日空间 '+pct(a.today_space_pct));
  if(reachability(a))info.push(pill(reachability(a)));
  if(a.s1_count!=null){
    const counts=a.forecast?['次日预计 '+a.s1_count+'/4']:
      ['截至昨日 '+a.s1_count+'/4',a.s1_confirmed_count!=null?'已公告 '+a.s1_confirmed_count+'/4':'',
        a.s1_projected_count!=null?'含今日推演 '+a.s1_projected_count+'/4':''];
    const s1Slide=a.s1_window_days===a.s1_window_limit&&Number.isFinite(a.s1_window_days)?slideText(0):'';
    info.push('S1 计次 '+esc([countWindow(a)+s1Slide,...counts].filter(Boolean).join(' · ')));
  }
  if(a.tomorrow_assumed_reset?.length)info.push('次日按 '+esc(a.tomorrow_assumed_reset.join(' / '))+' 重算，'+esc(a.tomorrow_scenario));
  if(a.benchmark_stale)info.push(pill('基准陈旧，待更新'));
  if(quoteSource(a))info.push(pill(quoteSource(a)));
  if(a.benchmark_estimated)info.push(pill('基准按昨收估算'));
  if(a.forecast?a.rule==='resumption_10d':a.is_resumption_10d)info.push(pill('复牌第'+(a.forecast?a.window_days:a.resumption_day)+'日'));
  if(a.monitoring)info.push(pill('监管中','monitor'));
  if(a.downward_rules?.length)info.push('下行 '+esc(a.downward_rules.join(' / ')));
  const row=visible.find(isPicked);
  if(mobile.matches&&row?.risks?.length>1)info.unshift(tierCell(row));
  $('risk').innerHTML=info.map(v=>'<span>'+v+'</span>').join('');
}

$('risk').onclick=e=>{
  const tier=e.target.closest('[data-tier]');
  if(!tier)return;
  pickedTier=visible.find(isPicked).risks[tier.dataset.tier].tierKey;
  classic();
};
function classic(requestRef=false){
  if(!data)return;
  const query=$('search').value.trim().toUpperCase();
  const count=countOf(board.anomaly_radar?.summary?.alert_stock_count);
  $('grid').classList.toggle('radar',group===7);
  $('radarBar').hidden=group!==7;
  $('coverage').hidden=$('speed').hidden=group===7;
  $('groups').innerHTML=groups.map((g,i)=>`<button class="${group===i?'active':''}">${g}${i===7&&count?' '+count:''}</button>`).join('');
  if(group===7)radarTable(query);
  else classicTable(query);
  renderFooter();
  detail(requestRef===true);
}
function classicTable(query){
  const rows=board.stocks||[];
  visible=rows.filter(r=>[true,boardTag(r)==='主',boardTag(r)==='创',boardTag(r)==='科',r.is_v4,r.is_sanbanzu,pins.has(r.code)][group]&&(r.code+' '+r.name).toUpperCase().includes(query));
  keys[5]=$('speed').value;
  const key=keys[sort],get=r=>sort===0?Number(pins.has(r.code)):r[key];
  visible.sort((a,b)=>{
    const x=get(a),y=get(b);
    return x==null?(y==null?0:1):y==null?-1:order*(typeof x==='string'?x.localeCompare(y,'zh-CN'):x-y);
  });
  if(!barCodes.includes(picked)&&!visible.some(r=>r.code===picked))picked=visible[0]?.code||'';
  $('coverage').textContent=mobile.matches?visible.length+' 只':`${visible.length}/${rows.length} 只 · ≤3s ${num(stats.within_3s_pct,1)}%`;
  const indices=columns.map((_,i)=>i);
  const layout=mobile.matches?[2,4,3,...indices.slice(5)]:indices;
  $('columns').innerHTML=layout.map(i=>`<th data-sort="${i}" class="${sort===i?'active':''}">${columns[i]}${sort===i?(order<0?' ↓':' ↑'):''}</th>`).join('');
  const body=visible.map((r,i)=>`<tr class="${picked===r.code?'chosen':''}">${layout.map(j=>{
    if(!mobile.matches||j!==2)return cell(r,keys[j],i);
    return `<td><div class="identity">${star(r)}<div><b>${esc(r.name)}</b><small>${esc(r.bare_code)} · ${esc(boardTag(r))}${r.anomaly_badge?' · 异':''}</small></div></div></td>`;
  }).join('')}</tr>`).join('');
  if($('quotes').lastBody!==body){
    $('quotes').innerHTML=body||'<tr><td colspan="28">暂无匹配行情</td></tr>';
    $('quotes').lastBody=body;
  }
}
function renderFooter(){
  $('indexBar').innerHTML=barCodes.map((code,i)=>{
    const r=item(code)||{};
    return `<button class="${color(r.gain_pct)}"><b>${['沪指','深指','创指','科创','沪深300'][i]}</b> ${num(r.price)} ${mobile.matches?pct(r.gain_pct):signed(r.change_pts)+' '+pct(r.gain_pct)+' '+(i<3?money(r.amount):'')}</button>`;
  }).join('');
  $('quality').textContent=`中位延迟 ${sec(stats.median_ms)} · ≤3 秒 ${num(stats.within_3s_pct,1)}%`;
}
function filterList(){
  pickedTier=pickedRecord=picked='';$('grid').scrollLeft=$('grid').scrollTop=0;classic();
}
$('groups').onclick=e=>{
  if(e.target.tagName==='BUTTON'){group=[...$('groups').children].indexOf(e.target);filterList();reveal('groups')}
};
$('columns').onclick=e=>{
  const i=e.target.dataset.sort==null?e.target.cellIndex:Number(e.target.dataset.sort);
  if(i==null)return;
  if(group===7){
    radarOrder=i===radarSort?-radarOrder:1;radarSort=i;classic();$('grid').scrollTop=0;return;
  }
  order=i===sort?-order:-1;sort=i;classic();$('grid').scrollTop=0;
};
$('search').oninput=filterList;
$('speed').onchange=classic;
$('quotes').onclick=e=>{
  if(e.target.closest('button'))return;
  const tr=e.target.closest('tr');
  const r=visible[group===7?tr?.dataset.index:tr?.sectionRowIndex];
  if(r){
    picked=r.code;
    pickedRecord=recordKey(r);
    pickedTier=r.risks?.[e.target.closest('[data-tier]')?.dataset.tier]?.tierKey||r.tierKey||'';
    const switching=!!e.target.closest('[data-tier]');
    if(!switching)openStock();
    classic(!switching);
  }
};
$('indexBar').onclick=e=>{
  const index=[...$('indexBar').children].indexOf(e.target.closest('button'));
  if(index>=0){picked=barCodes[index];openStock();view(true)}
};
document.addEventListener('keydown',e=>{
  if($('large').open||$('classic').hidden||!visible.length||!['ArrowUp','ArrowDown'].includes(e.key)||e.target.matches('input,select,textarea'))return;
  e.preventDefault();
  const i=visible.findIndex(isPicked);
  const row=visible[Math.max(0,Math.min(visible.length-1,i+(e.key==='ArrowDown'?1:-1)))];
  picked=row.code;
  pickedRecord=recordKey(row);
  pickedTier=row.tierKey||'';
  classic(true);
  const tr=$('quotes').querySelector('.chosen'),grid=$('grid');
  const dy=tr.getBoundingClientRect().top-grid.getBoundingClientRect().top;
  grid.scrollTop+=Math.min(0,dy-32)+Math.max(0,dy+tr.offsetHeight-grid.clientHeight);
});
function selectedRisk(){
  if(group!==7)return tradableRisk(board.anomaly_radar?.by_code?.[picked]);
  const row=visible.find(isPicked);
  // Historical notices and monitoring intervals have no live trigger line.
  return Number.isFinite(row?.trigger_price)?row:undefined;
}
function mobileDetail(r){
  if(!mobile.matches||!inDetail)return;
  const index=visible.findIndex(isPicked);
  $('prev').disabled=index<=0;
  $('next').disabled=index<0||index>=visible.length-1;
  $('stockTitle').innerHTML=r?esc(r.name)+'<small>'+esc(picked.slice(0,6))+'</small>':'暂无行情';
  $('pin').dataset.code=picked;
  $('pin').textContent=pins.has(picked)?'★ 自选':'☆ 自选';
  $('pin').hidden=!r||barCodes.includes(picked);
  const book=loaded?.book||[];
  $('depth').innerHTML=!r||barCodes.includes(picked)?'':`<strong>五档盘口 · 股</strong>
    <div class="book">${[0,1,2,3,4].map(i=>{
      const b=book[i]||(!i?r:{});
      return `<span>买${i+1}</span><b>${num(b.b1||null)}</b>${num(b.bid_volume,0)}<span>卖${i+1}</span><b>${num(b.a1||null)}</b>${num(b.ask_volume,0)}`;
    }).join('')}</div><div class="cardStats">${[['今开',num(r.open_price)],['昨收',num(r.pre_close)],['最高',num(r.high)],['最低',num(r.low)],['换手',r.turnover_pct==null?'—':num(r.turnover_pct)+'%'],['量比',num(r.vol_ratio)],['成交额',money(r.amount)],['振幅',r.amplitude_pct==null?'—':num(r.amplitude_pct)+'%']].map(([k,v])=>`<span>${k}<b>${v}</b></span>`).join('')}</div>`;
}
function detail(requestRef){
  const r=item(picked)|| (barCodes.includes(picked)?{code:picked,bare_code:picked.slice(0,6),name:BOARD_NAMES[picked]}:null);
  $('ticker').innerHTML=r?`<div><strong>${esc(r.name)} <small>${esc(r.bare_code)}</small></strong>${tags(r)}
    <button data-code="${esc(picked)}">${pins.has(picked)?'★ 自选':'+自选'}</button></div>
    <div class="${color(r.gain_pct)}"><b class="last">${num(r.price)}${r.gain_pct>0?'↑':r.gain_pct<0?'↓':''}</b><b class="move">${signed(r.change_pts)}　${pct(r.gain_pct)}</b></div>
    <div class="meta"><span class="labels">${esc([r.sector,r.role||r.identity].filter(Boolean).join(' · '))}</span><span>${esc(quoteSource(r)||(board.is_demo?'演练':r.tick_time?'米筐':'行情待更新'))} ${hms(r.tick_time)} · 延迟 ${latency(r.lag_ms)}</span></div>
    <div class="missing">主力净量/净流入(L2) 与 市盈TTM 未接入，不造假数</div>`:empty('请选择行情');
  const risk=selectedRisk();
  showRisk(risk);
  if(mobile.matches&&!inDetail)return;
  const key=[data.day,picked,board.is_demo].join('/');
  if(loadKey!==key){
    zooms.clear();
    loading?.abort();loading=null;loaded=null;loadKey=key;loadStamp=0;
  }
  if(loaded&&r?.price!=null){
    const last=loaded.minute?.points?.at(-1);
    if(last&&last.t===r.tick_time?.slice(11,16))last.price=r.price;
  }
  draw();
  if(!picked||$('classic').hidden||loading)return;
  // Automatic selection needs the same one-time history backfill as a click.
  const latestDay=data.available_days?.[0]||data.day;
  const refOn=(!loaded||requestRef)&&!board.is_demo&&(data.day===today()||data.day===latestDay);
  if(!requestRef&&loadStamp){
    if(loaded&&(board.is_demo||data.day!==today()||!interval()))return;
    if(Date.now()-loadStamp<Math.max(loaded?1000:3000,interval()))return;
  }
  const controller=loading=new AbortController();
  const params=new URLSearchParams({code:picked,day:data.day,ref:refOn?'1':'0'});
  loadStamp=Date.now();
  fetch('/api/stock-chart?'+params,{signal:controller.signal,cache:'no-store'}).then(res=>{
    if(!res.ok)throw Error();
    return res.json();
  }).then(result=>{
    if(key!==loadKey||controller!==loading)return;
    if(!result?.minute||!result?.kline)throw Error();
    if(loaded){
      retainPublicHistory(result,loaded);
      retainPublicHistory(result.related_index,loaded.related_index);
    }
    loaded=result;draw();
  }).catch(()=>{
    if(controller===loading&&!loaded)draw('读取失败')
  }).finally(()=>{if(controller===loading)loading=null});
}
// 首次选中时补全一次。后续刷新只用米筐覆盖相同时刻，保留公开历史的来源。
function retainPublicHistory(next,prev){
  if(!next||!prev||next.code!==prev.code)return;
  const previousPoints=new Map(prev.minute.points.map(p=>[p.t,p]));
  const keepHistory=prev.minute.source.startsWith('公开');
  const points=keepHistory?new Map(previousPoints):new Map();
  for(const p of next.minute.points){
    const old=previousPoints.get(p.t);
    points.set(p.t,{...p,
      price:Number.isFinite(p.price)&&p.price>0?p.price:old?.price,
      avg_price:p.avg_price??old?.avg_price??null,
      bar_vol:p.bar_vol??old?.bar_vol??null});
  }
  if(keepHistory){
    if(!next.minute.source.startsWith('公开'))next.minute.source=next.minute.points.length
      ? '公开分时 + '+(next.quote_source||'米筐')+'实时点':prev.minute.source;
    next.minute.pre_close??=prev.minute.pre_close;
  }
  next.minute.points=[...points.values()].sort((a,b)=>a.t.localeCompare(b.t));
  if(prev.kline.source.startsWith('公开')&&next.kline.bars.length<=Number(!!next.kline.live_overlay)){
    let bars=prev.kline.bars.filter(b=>b.date<data.day);
    if(next.kline.live_overlay){
      const current=next.kline.bars.at(-1);
      const adjustment=next.pre_close/bars.at(-1)?.close;
      if(Number.isFinite(adjustment)&&adjustment>0&&Math.abs(adjustment-1)>.002){
        bars=bars.map(b=>({...b,open:b.open*adjustment,close:b.close*adjustment,high:b.high*adjustment,low:b.low*adjustment}));
      }
      const volume=next.kline.volume_unit==='手'?current.volume:current.volume/100;
      next.kline={...prev.kline,live_overlay:true,bars:[...bars,{...current,volume}]};
    }else next.kline=prev.kline;
  }
}
function resample(bars,mode){
  if(!mode)return bars;
  const result=[];
  let last;
  for(const b of bars){
    const date=new Date(b.date+'T00:00:00Z');
    date.setUTCDate(date.getUTCDate()-(date.getUTCDay()+6)%7);
    const key=mode===1?date.toISOString().slice(0,10):b.date.slice(0,7);
    if(last!==key){result.push({...b});last=key}
    else{
      const a=result.at(-1);
      a.high=Math.max(a.high,b.high);a.low=Math.min(a.low,b.low);
      a.date=b.date;a.close=b.close;a.volume+=b.volume;
    }
  }
  return result;
}
const zooms=new Map();
const clamp=(v,min,max)=>Math.max(min,Math.min(max,v));
const stamp=p=>p.date||p.t;
function chartWindow(id,points,min){
  const total=points.length;
  const z=zooms.get(id)||{};
  const count=Math.min(z.count||total,total);
  // Anchor a historical window to its first timestamp even in a rolling feed.
  const found=z.anchor?points.findIndex(p=>stamp(p)>=z.anchor):-1;
  const start=found<0?total-count:Math.min(found,total-count);
  function move(n,offset){
    const size=clamp(Math.round(n),Math.min(min,total),total);
    const first=clamp(Math.round(offset),0,total-size);
    zooms.set(id,{count:size===total?0:size,anchor:first+size===total?null:stamp(points[first])});
  }
  return {start,count,total,min,move,zoom(factor,focus=1,anchor=count*focus){
    const size=clamp(Math.round(count*factor),Math.min(min,total),total);
    move(size,start+anchor-size*focus);
  }};
}
let expanded,drag;
function expandChart(panel){
  const marker=document.createComment('chart');
  panel.before(marker);
  expanded={panel,marker};
  $('large').append(panel);
  $('large').showModal();
  draw();
}
$('closeLarge').onclick=()=>$('large').close();
$('large').onclick=e=>{if(e.target===$('large'))$('large').close()};
$('large').onclose=()=>{
  expanded.marker.replaceWith(expanded.panel);
  expanded=null;
  draw();
};
function chartControls(el,range,x,left,width,replot){
  const tools=el.parentElement?.querySelector('.zoom');
  if(!tools)return;
  const {count,total,start,zoom,move}=range;
  tools.querySelector('small').textContent=count+'/'+total;
  tools.querySelector('[data-act="reset"]').disabled=count===total;
  tools.querySelector('[data-act="out"]').disabled=count===total;
  tools.querySelector('[data-act="in"]').disabled=count<=range.min;
  tools.onclick=e=>{
    const action=e.target.dataset.act;
    if(action==='expand')return expandChart(el.parentElement);
    if(action==='reset')zooms.delete(el.id);
    else if(action==='in'||action==='out')zoom(action==='in' ? .75 : 1.33,start+count===total?1:.5);
    else return;
    replot();
  };
  el.classList.toggle('zoomed',count<total);
  el.onwheel=e=>{
    e.preventDefault();
    if(!e.deltaY)return;
    const px=e.clientX-el.getBoundingClientRect().left;
    const focus=clamp((px-left)/width,0,1);
    // The full intraday axis includes minutes that have not traded yet.
    const nearest=x.reduce((a,v,j)=>Math.abs(v-px)<Math.abs(x[a]-px)?j:a,0);
    zoom(e.deltaY<0 ? .86 : 1.16,focus,nearest+.5);
    replot();
    el.onpointermove(e);
  };
  el.onpointerdown=e=>{
    el.onpointermove(e);
    if(count===total||e.button!==0)return;
    el.setPointerCapture(e.pointerId);
    drag={el,start,x:e.clientX};
  };
  el.onlostpointercapture=el.onpointercancel=el.onpointerup=()=>{drag=null};
  el.pan=x=>{
    if(drag?.el!==el)return;
    const offset=clamp(drag.start+Math.round((drag.x-x)*count/width),0,total-count);
    if(offset!==start){move(count,offset);replot();return true}
  };
}
document.querySelectorAll('.panel .graph').forEach(el=>{
  el.insertAdjacentHTML('beforebegin','<div class="zoom"><button data-act="out" aria-label="缩小">−</button><small></small><button data-act="in" aria-label="放大">+</button><button data-act="reset">重置</button><button data-act="expand" aria-label="大图查看">⤢</button></div>');
});
function plot(id,series,mode,message){
  const el=$(id),line=mode===null,speed=id==="surge";
  const all=line?series?.minute.points?.filter(p=>Number.isFinite(p?.price)&&typeof p.t==='string'&&/^\d{2}:\d{2}/.test(p.t)):
    resample((series?.kline.bars||[]).filter(p=>['open','high','low','close'].every(k=>Number.isFinite(p?.[k]))),mode);
  const tools=el.parentElement?.querySelector('.zoom');
  if(tools)tools.hidden=!all?.length;
  if(!all?.length){
    el.onpointerdown=el.onpointermove=el.onwheel=null;
    el.innerHTML=empty(message||'暂无数据');return;
  }
  const w=el.clientWidth,h=el.clientHeight;
  if(!Number.isFinite(w)||!Number.isFinite(h)||w<100||h<60)return;
  const rangeX=chartWindow(id,all,speed?12:line?16:8);
  const {start,count,total}=rangeX,points=all.slice(start,start+count);
  const session=line&&!speed&&count===total;
  const base=coord(series.minute.pre_close);
  let low=Math.min(...points.map(b=>line?b.price:b.low));
  let high=Math.max(...points.map(b=>line?b.price:b.high));
  const averages=line?[]:[5,10,20].map(n=>points.map((_,i)=>{
    const end=start+i+1;
    return end<n?null:all.slice(end-n,end).reduce((sum,p)=>sum+p.close,0)/n;
  }));
  const refs=(line?points.map(p=>p.avg_price):averages.flat()).filter(Number.isFinite);
  low=Math.min(low,...refs);high=Math.max(high,...refs);
  const a=lines&&(id==='intraday'||id==='candles'&&mode===0)&&series.anomaly;
  const price=a?.trigger_price;
  const inRange=line?Math.abs(price/(base||series.price)-1)<=.15:
    all.some(b=>price>=b.low*.86&&price<=b.high*1.15);
  const show=Number.isFinite(price)&&price>0&&(group===7||inRange);
  if(show){low=Math.min(low,price);high=Math.max(high,price)}
  const center=line&&(base||speed)?base:(high+low)/2;
  const range=Math.max(high-center,center-low,center*.001,.001)*1.06;
  if(!Number.isFinite(range)||range<=0){el.innerHTML=empty('暂无有效价格范围');return}
  const left=speed?58:series.price>=1000||high>=1000?52:39,right=w-(line&&!speed?46:4),width=right-left;
  const top=a&&!line?21:8,floor=h-17,end=top+(floor-top)*(speed?1:.72),span=end-top;
  const y=v=>coord(top+span*(1-(v-center)/range)/2);
  const x=points.map((p,i)=>{
    if(!session)return left+width*(i+.5)/points.length;
    const [hr,m]=p.t.slice(0,5).split(':').map(Number);
    return left+width*(hr*60+m-(hr<13?570:660))/240;
  });
  const caption=(a,b,t,anchor='start',ink='muted')=>`<text x="${a}" y="${b}" text-anchor="${anchor}"><tspan fill="var(--${ink})">${esc(t)}</tspan></text>`;
  const path=(d,c='line',dash='')=>`<path d="${d}" stroke="var(--${c})" fill="none" stroke-dasharray="${dash||'none'}"/>`;
  const poly=(pts,c)=>`<polyline points="${pts}" fill="none" stroke="var(--${c})" stroke-width="1.35" stroke-linejoin="round"/>`;
  let svg='';
  if(a&&!line){
    const startDay=priceStart(a);
    const active=points.map((b,i)=>startDay&&b.date>=startDay&&b.date<=a.end_day?i:-1).filter(i=>i>=0);
    if(active.length){
      const bar=width/points.length;
      svg+='<rect x="'+(x[active[0]]-bar/2)+'" y="'+top+'" width="'+(bar*active.length)+'" height="'+(floor-top)+'" fill="var(--up)" opacity=".08"/>';
      svg+=caption(right,13,priceLimit(a)+'日窗 · '+progress(priceDays(a),priceLimit(a))+' ('+datePart(startDay)+'起)','end','warn');
    }
  }
  for(let i=0;i<5;i++){
    const a=left+width*i/4,b=top+span*i/4,v=center+range*(1-i/2);
    const ink=line?color(2-i):'muted';
    svg+=path(`M${a} ${top}V${floor}`)+path(`M${left} ${b}H${right}`,line&&i===2?'flat':'line',line&&i===2?'4 3':'');
    if(i%2===0||span>95){
      svg+=caption(left-4,b+4,speed?num(v,3)+'%':num(v),'end',ink);
      if(line&&base)svg+=caption(w,b+4,pct((v-base)/base*100),'end',ink);
    }
  }
  const labels=points.length===1?['',stamp(points[0]),'']:session?['09:30','11:30–13:00','15:00']:[stamp(points[0]),stamp(points[Math.floor(points.length/2)]),stamp(points.at(-1))];
  labels.forEach((label,i)=>{svg+=caption(left+width*i/2,h-3,label,['start','middle','end'][i])});
  svg+=path(`M${left} ${floor}H${right}`);
  const volume=p=>Math.max(0,coord(line?p.bar_vol:p.volume));
  const maxVol=Math.max(1,...points.map(volume));
  const body=Math.min(20,Math.max(1,width/(session?240:points.length)*.68));
  points.forEach((p,i)=>{
    const up=line?p.price>=(all[start+i-1]?.price??base):p.close>=p.open;
    const c=up?'up':'down',cx=x[i],a=cx-body/2;
    const height=Math.max(0,floor-end-3)*(volume(p)/maxVol);
    if(!speed&&(!line||Number.isFinite(p.bar_vol)))svg+=`<rect x="${a}" y="${floor-height}" width="${body}" height="${height}" fill="var(--${c})" opacity=".76"/>`;
    if(!line){
      svg+=path(`M${cx} ${y(p.high)}V${y(p.low)}`,c);
      svg+=`<rect x="${a}" y="${y(Math.max(p.open,p.close))}" width="${body}" height="${Math.max(1,Math.abs(y(p.open)-y(p.close)))}" stroke="var(--${c})" fill="var(--${up?'paper':c})"/>`;
    }
  });
  if(line){
    const pts=points.map((p,i)=>[x[i],y(p.price)]).join(' ');
    const origin=speed?y(0):end;
    svg+=`<polygon points="${x[0]},${origin} ${pts} ${x.at(-1)},${origin}" fill="var(--chart)" opacity=".105"/>`+poly(pts,'chart');
    svg+=poly(points.map((p,i)=>Number.isFinite(p.avg_price)?[x[i],y(p.avg_price)]:'').join(' '),'avg');
    svg+=`<circle cx="${x.at(-1)}" cy="${y(points.at(-1).price)}" r="2.5" fill="var(--chart)"/>`;
  }else{
    averages.forEach((values,j)=>{
      const ma=values.map((v,i)=>v==null?'':[x[i],y(v)]);
      svg+=poly(ma.join(' '),['chart','avg','ma'][j]);
    });
  }
  if(show){
    const yy=y(price), tag=(a.forecast?'明日推演 ':estimatedRisk(a)?'估算异动 ':'异动 ')+num(price)+' ('+pct(a.trigger_gain_pct)+')';
    const pos=yy<top+19?yy+13:yy-5;
    svg+='<path d="M'+left+' '+yy+'H'+right+'" stroke="var(--up)" stroke-dasharray="4 3" stroke-width="1.3"/>';
    svg+='<rect x="'+(left+2)+'" y="'+(pos-11)+'" width="'+Math.min(width-3,line?198:130)+'" height="15" rx="4" fill="var(--paper)" opacity=".93"/>';
    svg+=caption(left+5,pos,tag,'start','up');
  }
  el.innerHTML=`<svg role="img" aria-label="${speed?'3 秒涨速':line?'分时走势与成交量':'K线、均线与成交量'}" viewBox="0 0 ${w} ${h}">${svg}<path class="cross" stroke="var(--flat)" stroke-dasharray="3 2"/></svg><output></output>`;
  chartControls(el,rangeX,x,left,width,()=>plot(id,series,mode,message));
  el.onpointermove=(e,panned)=>{
    if(!panned&&el.pan?.(e.clientX))return el.onpointermove(e,true);
    const box=el.getBoundingClientRect(),px=e.clientX-box.left,py=e.clientY-box.top;
    const i=x.reduce((a,v,j)=>Math.abs(v-px)<Math.abs(x[a]-px)?j:a,0);
    const p=points[i],prev=line?base:all[start+i-1]?.close;
    const gain=prev?pct(((line?p.price:p.close)/prev-1)*100):'--';
    el.querySelector('.cross').setAttribute('d',`M${x[i]} ${top}V${floor}M${left} ${py}H${right}`);
    el.querySelector('output').textContent=speed?`${p.t}　3 秒涨速 ${pct(p.price)}`:line?`${p.t}  价 ${num(p.price)}  均 ${num(p.avg_price)}  ${gain}  量 ${Number.isFinite(p.bar_vol)?compact(p.bar_vol)+'手':'--'}`:
      `${p.date} 开${num(p.open)} 高${num(p.high)} 低${num(p.low)} 收${num(p.close)} ${gain} 量${compact(p.volume)}${series.kline.volume_unit}`;
  };
}
function draw(message){
  tabs('period',['日K','周K','月K'],period,i=>{period=i;zooms.delete('candles');draw()});
  tabs('relMode',['分时','日K'],relMode,i=>{relMode=i;zooms.delete('relPlot');draw()});
  const rel=loaded?.related_index;
  const status=message||(!picked?'暂无数据':!loaded?'加载中…':'');
  const source=(k,p=0)=>(k?.source||'').replace(/日K|日线/,['日K','周K','月K'][p]||'日K')+(k?.live_overlay?' + 实时':'');
  const minuteSource=row=>row.minute.source.replace('公开分时 + 米筐实时点','腾讯分时 + 米筐实时点');
  $('minSource').textContent=loaded?minuteSource(loaded):status;
  $('barSource').textContent=loaded?source(loaded.kline,period):status;
  $('linked').hidden=barCodes.includes(picked);
  $('related').innerHTML=rel?`关联指数 · ${esc(rel.name)}`:'关联指数';
  $('related').title=rel?num(rel.price)+' '+pct(rel.gain_pct):'';
  $('relSource').textContent=rel?(relMode?source(rel.kline):minuteSource(rel)):status;
  if(loaded){
    loaded.anomaly=selectedRisk();
    showRisk(loaded.anomaly);
  }
  const stock=item(picked)||(barCodes.includes(picked)?{name:BOARD_NAMES[picked]}:null);
  mobileDetail(stock);
  $('surgePanel').hidden=barCodes.includes(picked);
  $('speedValue').textContent=pct(stock?.speed_3s_pct);
  const points=(loaded?.surge||[]).map(p=>({t:p.t,price:p.speed_3s_pct}));
  if(loaded&&!points.length&&Number.isFinite(stock?.speed_3s_pct))points.push({t:stock.tick_time?.slice(11,19),price:stock.speed_3s_pct});
  plot('surge',{minute:{points}},null,status||'暂无 3 秒涨速记录');
  plot('intraday',loaded,null,status);
  plot('candles',loaded,period,status);
  plot('relPlot',rel,relMode?0:null,status);
}
const observer=new ResizeObserver(()=>draw());
observer.observe($('detail'));
document.querySelectorAll('.graph').forEach(el=>observer.observe(el));
refresh();
