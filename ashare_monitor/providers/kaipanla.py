"""Two-rate anonymous provider: bulk discovery never waits for per-stock detail.

All target symbols appear in snapshot stocks. Detail coverage is reported, never
presented as full-market minute coverage. SQLite is accessed by the main thread
only; worker threads exclusively fetch/normalize network data.
"""
import concurrent.futures
import logging
import time
import threading
import uuid
from collections import deque
from datetime import date, timedelta
from pathlib import Path
from .public_sources import (PublicClient, exchange_calendar, em_pages, sse_list,
    code_for, tencent_quotes, kpl_quotes, em_minutes, em_daily, em_profile, szse_page, normalize_szse_rows, bse_page, normalize_bse_rows, kpl_ranked_topics, tencent_minutes, tencent_daily, tencent_kline, KPL_URL)
from .base import MarketDataProvider, calendar_bounds, public_trading_dates, is_mainboard_10cm_code
from ..anomaly import BENCHMARK_BY_EXCHANGE, calc_limit_down_price, calc_limit_up_price
from .sina import sina_boards, sina_members, sina_daily
from ..common import DataError, at, iso, now, number, read_json, stamp, listing_age

LOG = logging.getLogger(__name__)


class KaipanlaProvider(MarketDataProvider):
    name = 'kaipanla'

    def __init__(self, cfg, store):
        self.cfg, self.store = cfg, store
        self.settings = cfg.get('kaipanla', {})
        self.main_only = cfg.get('anomaly', {}).get('mainboard_only', True)
        self.index_client = PublicClient(interval=.25, timeout=self.settings.get('scan_timeout', 3))
        self.bulk = PublicClient(interval=1, timeout=self.settings.get('scan_timeout', 3))
        self.quote_client = PublicClient(interval=.25, timeout=8)
        self.detail_client = PublicClient(interval=self.settings.get('detail_interval', .3), timeout=12)
        self.history_client = PublicClient(interval=self.settings.get('detail_interval', .3), timeout=10)
        self.tencent_daily_client = PublicClient(timeout=10,pacer=self.history_client)
        self.daily_client = PublicClient(interval=.5, timeout=10)
        self.profile_client = PublicClient(interval=.5, timeout=8)
        self.profile_client.blocked_until=0.
        self.meta_client = PublicClient(interval=.5, timeout=self.settings.get('metadata_timeout',20))
        self.topic_client = PublicClient(interval=.5, timeout=12)
        self.outcome_client = PublicClient(interval=.5, timeout=12)

        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=self.settings.get('workers',4))
        self.quote_pool=concurrent.futures.ThreadPoolExecutor(max_workers=2)
        self.futures, self.queued = {}, set()
        self.prepared, self.quotes, self.details = None, {}, {}
        self.last_quotes, self.last_detail = {}, {}
        self.detail_turn = 0
        self.last_scan, self.scan_status = None, {}
        self.last_errors = deque(maxlen=12)
        self.topics = None
        self.last_topic_load = None
        self.closed = False
        self.streaming=False
        self.stream_stop=threading.Event()
        self.stream_lock=threading.Lock()
        self.stream_queue=deque()
        self.stream_latest=None
        self.stream_thread=None
        self.stream_error=None

    def close(self):
        self.closed = True
        self.stop_stream(wait=True)
        for f in self.futures:
            f.cancel()
        self.pool.shutdown(wait=True, cancel_futures=True)
        self.quote_pool.shutdown(wait=True,cancel_futures=True)

    def calendar(self, day):
        return exchange_calendar(day, self.settings.get('calendar_file'))

    def trading_dates(self, start_day, end_day):
        return public_trading_dates(start_day, end_day, self.settings.get('calendar_file'))

    def _session_dates(self, day):
        key = 'kaipanla:statutory-calendar:' + day
        days = self.store.cache_get(key)
        if days is None:
            start, end = calendar_bounds(day)
            days = self.trading_dates(start, end)
            self.store.cache_set(key, days)
        return days

    def _benchmarks(self, day, live=False):
        key = 'kaipanla:statutory-indexes:' + day
        histories = self.store.cache_get(key)
        if histories is None:
            histories = {}
            for code in BENCHMARK_BY_EXCHANGE.values():
                try:
                    rows = tencent_daily(self.index_client, code, day)
                    histories[code] = [dict(b, pre_close=p['close']) for p,b in zip(rows,rows[1:])]
                except DataError:
                    histories[code] = []
            if all(histories.values()):
                self.store.cache_set(key, histories)
        try:
            quotes = tencent_quotes(self.index_client, list(BENCHMARK_BY_EXCHANGE.values())) if live else {}
        except DataError:
            quotes = {}
        return {c: dict(quotes.get(c, {'pre_close': bars[-1]['close']} if bars else {}), daily=bars)
                for c,bars in histories.items()}

    def prepared_market(self, day):
        if not self.prepared or self.prepared['day'] != day:
            self.prepare(day)
        stocks = []
        for s in self.prepared['stocks']:
            daily = self.details.get(s['code'], {}).get('daily', [])
            last = max((r for r in daily if r['date'] < day and number(r.get('close'))), key=lambda r:r['date'], default={})
            pre = last.get('close')  # provisional; opening quote validates ex-rights reference
            stocks.append(dict(s, daily=daily, quote=dict(pre_close=pre,
                upper_limit=float(calc_limit_up_price(pre)) if pre else None,
                lower_limit=float(calc_limit_down_price(pre)) if pre else None)))
        return dict(self.prepared, stocks=stocks, mode='live', indexes=self._benchmarks(day), trading_dates=self._session_dates(day))

    def enrich_candidates(self, day, codes, asof):
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=self.settings.get('workers',4))
        futures = {pool.submit(self._fetch_detail,c,day,False,True,True): c for c in codes}
        result = {}
        try:
            for future in concurrent.futures.as_completed(futures, timeout=45):
                try:
                    detail = future.result()
                except DataError:
                    continue
                profile = detail.get('profile', {})
                result[futures[future]] = dict(minutes=[dict(b, available_at=b['end']) for b in detail.get('minutes', [])
                    if stamp(b['end'])<=asof], industry=profile.get('industry'),
                    concepts=profile.get('eastmoney_concepts', []))
                if profile.get('available_at'):
                    result[futures[future]]['classification'] = profile
        except concurrent.futures.TimeoutError:
            LOG.warning('候选辅助数据达到时间预算；保留全部法定提醒')
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        return result

    def _universe(self, day, force_refresh=False):
        rows=[]
        for kind in (('1',) if self.main_only else ('1','8')):
            key='exchange:sse:'+day+':'+kind
            data=None if force_refresh else self.store.cache_get(key)
            if data is None:
                data=sse_list(self.meta_client,kind)
                self.store.cache_set(key,data)
            rows+=data
        # Official XLSX can be slow behind a proxy. The JSON endpoint supports
        # deterministic 20-row pages; keep completed pages to resume safely.
        szkey='exchange:szse:'+day
        sz=None if force_refresh else self.store.cache_get(szkey)
        if sz is None:
            first=None if force_refresh else self.store.cache_get(szkey+':1')
            if first is None:
                first=szse_page(self.meta_client,1)
                self.store.cache_set(szkey+':1',first)
            pagecount=first['metadata']['pagecount']
            total=first['metadata']['recordcount']
            raw=list(first['data'])
            for page in range(2,pagecount+1):
                part=None if force_refresh else self.store.cache_get(szkey+':'+str(page))
                if part is None:
                    part=szse_page(self.meta_client,page)
                    self.store.cache_set(szkey+':'+str(page),part)
                if part['metadata']['recordcount']!=total:
                    raise DataError('深交所名录在分页期间变化')
                raw+=part['data']
            if len(raw)!=total:
                raise DataError('深交所名录分页未完整')
            sz=normalize_szse_rows(raw)
            self.store.cache_set(szkey,sz)
        rows+=sz
        # Fetch only xxfcbj=2 (BSE); 0/1 would mix in NEEQ instruments.
        rejected=[]
        if not self.main_only:
            try:
                bkey='exchange:bse:'+day
                official=None if force_refresh else self.store.cache_get(bkey)
                if official is None:
                    first=bse_page(self.meta_client,0)
                    raw=list(first['content']);total=first['totalElements']
                    if not isinstance(total,int) or not 100<=total<=2000 or not 1<=first['totalPages']<=100:
                        raise DataError('北交所名录总数或分页数异常')
                    for page in range(1,first['totalPages']):
                        part=bse_page(self.meta_client,page)
                        if part['totalElements']!=total: raise DataError('北交所分页期间总数变化')
                        raw+=part['content']
                    if len(raw)!=total or len({r['xxzqdm'] for r in raw})!=total:
                        raise DataError('北交所名录分页不完整或重复')
                    official=normalize_bse_rows(raw,day)
                    self.store.cache_set(bkey,official)
                rows+=official
            except DataError as official_error:
                LOG.warning('北交所官方名录未就绪，保留供应商分级来源：%s',official_error)
                try:
                    bse=em_pages(self.meta_client,'m:0+t:81+s:2048','f12,f13,f14,f26')
                except DataError:
                    fallback=self.settings.get('vendor_universe_file')
                    if not fallback or not Path(fallback).is_file(): raise
                    data=read_json(fallback)
                    observed=stamp(data['captured_at'])
                    if not data.get('complete') or not 0<=(now()-observed).total_seconds()<=7*86400:
                        raise DataError('北交所替代证券列表不完整或超过7日有效期') from None
                    bse=[r for r in data['items'] if str(r.get('f12','')).startswith(('43','83','87','88','92'))]
                for r in bse:
                    raw_date = str(r.get('f26') or '')
                    try:
                        c=code_for(str(r['f12']))
                        d=date(int(raw_date[:4]),int(raw_date[4:6]),int(raw_date[6:8])).isoformat() if raw_date else None
                        if not c.endswith('.BJ') or (d is not None and d>day): raise ValueError()
                    except (DataError,ValueError,TypeError,KeyError):
                        rejected.append(r)
                        continue
                    rows.append({'code':c,'name':r['f14'],'listing_date':d,'market':'BSE','industry':None,
                        'listing_verification':'vendor_listing_pending_exchange',
                        'metadata_source':'东方财富北交所供应商名录；未通过官方名录核验'})
        unique = {}
        for r in rows:
            if self.main_only and (r['market'] != 'MAIN' or not is_mainboard_10cm_code(r['code'])):
                continue
            if r['listing_date'] is None or r['listing_date'] <= day:
                if r['code'] in unique:
                    raise DataError('交易所名录中出现重复证券')
                unique[r['code']] = dict(r, metadata_available_at=iso(now()))
        if len(unique) < (2500 if self.main_only else 4000):
            raise DataError('现行证券名录数量异常，拒绝将部分名录当全市场')
        return list(unique.values()), rejected

    def prepare(self, day):
        cal = self.calendar(day)
        if not cal['is_open']:
            return {'status':'closed','day':day}
        cached = self.store.cache_get('kaipanla:prepared:'+day)
        needs_refresh=bool(cached and cached.get('created_at','')[:10]!=now().date().isoformat() and day==now().date().isoformat())
        if cached and not needs_refresh and cached.get('metadata_schema')==2 and cached.get('main_only')==self.main_only:
            self.prepared = cached
            self._load_detail_cache()
            return {'status':'cached','stocks':len(cached['stocks']), 'day':day,
                    'warning':'名录按逐股listing_verification保留官方或供应商来源'}
        stocks, rejected = self._universe(day,force_refresh=needs_refresh)
        reference_path = self.settings.get('reference_file')
        reference = read_json(reference_path) if reference_path and Path(reference_path).is_file() else {'stocks':{},'relationships':[]}
        extra = reference.get('stocks', {})
        for s in stocks:
            s.update(st='ST' in s['name'].upper(), suspended=s.get('exchange_suspended',False), delisted=False,
                     special_rules=False, eastmoney_concepts=[], ths_concepts=[], kaipanla_concepts=[], sina_concepts=[], chains=[],
                     minutes=[], daily=[], fund_flow=None, catalysts=[])
            ref = extra.get(s['code'], {})
            classification = ref.get('classification', {})
            if classification.get('source') and classification.get('available_at'):
                s.update({k:classification.get(k,[]) for k in ('eastmoney_concepts','ths_concepts','kaipanla_concepts','sina_concepts','chains')})
                s['classification'] = classification
            s['disclosures'] = ref.get('disclosures', [])
            s['catalysts'] = ref.get('catalysts', [])
        self.prepared = {'day':day, 'stocks':stocks, 'calendar':[cal], 'relationships':reference.get('relationships',[]),
                         'created_at':iso(now()), 'main_only':self.main_only, 'metadata_schema':2, 'rejected_vendor_rows':rejected}
        self.store.cache_set('kaipanla:prepared:'+day,self.prepared)
        self._load_detail_cache()
        return {'status':'ready','stocks':len(stocks),'day':day,'previous':cal['previous'],
                'market_counts':{m:sum(s['market']==m for s in stocks) for m in ('MAIN','CHINEXT','STAR','BSE')},
                'warning':'元数据已就绪；分钟/日线覆盖独立核验。逐股listing_verification说明官方或供应商来源。'}

    def _load_detail_cache(self):
        active_day=self.prepared['day']
        if getattr(self,'detail_day',None)!=active_day:
            for f in self.futures: f.cancel()
            self.futures.clear();self.queued.clear()
            self.quotes.clear();self.details.clear();self.last_quotes.clear();self.last_detail.clear()
            self.topics=None;self.last_topic_load=None
            self.detail_day=active_day
        for s in self.prepared['stocks']:
            d = self.store.cache_get('kaipanla:detail:'+self.prepared['day']+':'+s['code'])
            if d is None:
                previous=self.prepared['calendar'][0]['previous']
                prior=self.store.cache_get('kaipanla:history:'+s['code'])
                if prior and prior.get('day','9999')<active_day:
                    old=prior['detail']
                    d={'minutes':[b for b in old.get('minutes',[]) if b['start'][:10]==previous],
                       'daily':[b for b in old.get('daily',[]) if b['date']<active_day]}
            if d:
                self.details[s['code']] = d

    def _fetch_detail(self, code, day, daily=True, minutes=True, profile=True):
        previous=self.calendar(day)['previous']
        result={'code':code,'observed_at':iso(now()),'field_errors':[]}
        # Independent suppliers and clients: an EM circuit does not block Tencent.
        for field,primary,secondary in [
            ('minutes',lambda:tencent_minutes(self.history_client,code),lambda:em_minutes(self.detail_client,code)),
            ('daily',lambda:em_daily(self.daily_client,code,day) if self.main_only else sina_daily(self.daily_client,code,day),
                lambda:tencent_daily(self.tencent_daily_client,code,day))]:
            if (field=='daily' and not daily) or (field=='minutes' and not minutes): continue
            try: result[field]=primary()
            except DataError as exc:
                result['field_errors'].append({'field':field,'error':str(exc),'fallback_attempted':True})
                try: result[field]=secondary()
                except DataError as fallback:
                    result['field_errors'].append({'field':field,'error':str(fallback)})
                    if field=='daily':
                        try: result[field]=em_daily(self.detail_client,code,day)
                        except DataError as last:
                            result['field_errors'].append({'field':field,'error':str(last)})
        if 'minutes' in result:
            result['minutes']=[b for b in result['minutes'] if b['start'][:10] in (day,previous)
                               and '09:30:00'<=b['start'][11:19]<'09:35:00']
        if profile:
            try: result['profile']=em_profile(self.profile_client,code)
            except DataError as exc:
                result['field_errors'].append({'field':'profile','error':str(exc)})
        if not any(k in result for k in ('minutes','daily','profile')):
            raise DataError('证券详情所有字段获取失败：'+code)
        return result

    def _history_ready(self, detail, day):
        from ..engine import complete_bars
        previous=self.prepared['calendar'][0]['previous']
        required={iso(at(previous,clock)) for clock in ('09:30:00','09:31:00','09:32:00','09:33:00')}
        bars=complete_bars(dict(detail,code='history-check'),previous,now())
        daily=[b for b in detail.get('daily',[]) if b['date']<day and stamp(b['available_at'])<=now()]
        return (required<=set(bars),len(daily)>=10 and max((b['date'] for b in daily),default='')==previous)

    def warm_history(self, day, limit=None, stop_before=None):
        self.prepare(day)
        stocks = [s for s in self.prepared['stocks'] if not s['st'] and
            (self.main_only or listing_age(s,day) is None or listing_age(s,day)>=self.cfg.get('min_listing_days',60))]
        total_targets=len(stocks)
        if limit is not None:
            stocks = stocks[:limit]
        pending = iter(stocks)
        active, result = {}, {'requested':len(stocks),'target_stocks':total_targets,'limited':limit is not None,'ok':0,'failed':0,'complete_history':0,'partial':0,'errors':[]}
        def submit():
            if stop_before is not None and now()>=stop_before:
                result['stopped']='opening_deadline'
                return False
            try:
                s = next(pending)
            except StopIteration:
                return False
            cached = self.details.get(s['code'],{})
            minute_ready,daily_ready=self._history_ready(cached,day)
            if self.main_only:
                minute_ready = True
                daily_ready = daily_ready and sum(number(b.get('pre_close')) for b in cached.get('daily',[])) >= 30
            if minute_ready and daily_ready:
                result['ok']+=1
                result['complete_history']+=1
                return True
            minute_unavailable=not minute_ready and self.history_client.blocked_until>time.monotonic() and self.detail_client.blocked_until>time.monotonic()
            daily_unavailable=not daily_ready and all(c.blocked_until>time.monotonic() for c in (self.daily_client,self.tencent_daily_client,self.detail_client))
            if minute_unavailable or daily_unavailable:
                result['stopped']='source_circuit_open'
                return False
            active[self.pool.submit(self._fetch_detail,s['code'],day,not daily_ready,not minute_ready,False)] = s['code']
            return True
        while len(active)<self.settings.get('workers',4) and submit():
            pass
        while active:
            done,_ = concurrent.futures.wait(active,return_when=concurrent.futures.FIRST_COMPLETED)
            for f in done:
                code = active.pop(f)
                try:
                    value=f.result()
                    self._accept_detail(code,value)
                    result['ok']+=1
                    detail=self.details[code]
                    if all(self._history_ready(detail,day)):
                        result['complete_history']+=1
                    else: result['partial']+=1
                    for error in value.get('field_errors',[]):
                        result['errors'].append(dict(error,code=code))
                except DataError as exc:
                    result['failed']+=1
                    result['errors'].append({'code':code,'error':str(exc)})
            done_count=result['ok']+result['failed']
            self.store.job(day,'history_warm_progress',dict(result,updated_at=iso(now())))
            if done_count%100==0:
                LOG.info('历史预热 %s/%s 完整=%s',done_count,result['requested'],result['complete_history'])
            while len(active)<self.settings.get('workers',4) and submit():
                pass
        result['not_attempted']=result['requested']-result['ok']-result['failed']
        result['all_requested_history_complete']=result['complete_history']==result['requested']
        result['all_market_history_complete']=result['complete_history']==total_targets
        return result

    def _accept_detail(self, code, detail):
        old = self.details.get(code, {})
        for error in detail.get('field_errors',[]):
            self.last_errors.append(dict(error,code=code,at=detail.get('observed_at')))
        # Preserve the first receipt of an already completed minute. Revisions do
        # not retroactively rewrite what was known to a prior decision.
        minutes = {b['start']:b for b in old.get('minutes',[])}
        for b in detail.get('minutes',[]):
            minutes.setdefault(b['start'],b)
        merged = {**old, **detail, 'minutes':list(minutes.values())}
        self.details[code] = merged
        self.last_detail[code] = time.monotonic()
        self.store.cache_set('kaipanla:detail:'+self.prepared['day']+':'+code,merged)
        self.store.cache_set('kaipanla:history:'+code,{'day':self.prepared['day'],
            'detail':{'minutes':merged['minutes'],'daily':merged.get('daily',[])}})

    def _drain(self):
        for f, (kind,key) in list(self.futures.items()):
            if not f.done():
                continue
            del self.futures[f]; self.queued.discard((kind,key))
            try:
                result = f.result()
                if kind == 'quotes':
                    self.quotes.update(result)
                    self.last_quotes[key] = time.monotonic()
                else:
                    self._accept_detail(key,result)
            except (DataError, ValueError) as exc:
                self.last_errors.append({'kind':kind,'key':key,'error':str(exc),'at':iso(now())})
                if kind=='quotes': self.last_quotes[key]=time.monotonic()
                else: self.last_detail[key]=time.monotonic()

    def _schedule(self, scan):
        codes = [s['code'] for s in self.prepared['stocks']]
        width = self.settings.get('quote_batch_size',300)
        # Quote workers use a separate lane, so detail refresh cannot starve
        # timestamp-bearing full-market quotes.
        offsets=sorted(range(0,len(codes),width),key=lambda i:self.last_quotes.get(str(i),0))
        for i in offsets:
            batch=codes[i:i+width];key=str(i)
            if ('quotes',key) not in self.queued and (key not in self.last_quotes or time.monotonic()-self.last_quotes[key]>self.settings.get('quote_refresh_seconds',10)):
                if sum(k=='quotes' for k,_ in self.queued)>=2:
                    break
                self.queued.add(('quotes',key))
                self.futures[self.quote_pool.submit(tencent_quotes,self.quote_client,batch)] = ('quotes',key)
        if self.main_only:
            return  # Minutes are fetched only after statutory candidates are known.
        ranked=sorted(scan['quotes'].values(),key=lambda q:(-(q['gain_pct'] if q['gain_pct'] is not None else -999),q['code']))
        relevant = [q['code'] for q in ranked if q['gain_pct'] is not None and q['gain_pct']>=self.settings.get('watch_min_gain_pct',.5)]
        # Always rotate the remainder too. Discovery covers the whole universe;
        # uncached minute coverage is reported explicitly, not silently narrowed.
        eligible={s['code'] for s in self.prepared['stocks'] if not s['st'] and
            (listing_age(s,self.prepared['day']) is None or listing_age(s,self.prepared['day'])>=self.cfg.get('min_listing_days',60))}
        # Reserve every fourth slot for the least-recently refreshed target.
        # A fixed gain ordering otherwise repeatedly refreshes the same winners
        # and can starve the rest of the universe indefinitely.
        available=[c for c in codes if c in eligible and ('detail',c) not in self.queued and
            (c not in self.last_detail or time.monotonic()-self.last_detail[c]>=self.settings.get('minute_refresh_seconds',30))]
        focus=set(relevant[:100])
        while available and sum(k=='detail' for k,_ in self.queued)<self.settings.get('workers',4):
            self.detail_turn+=1
            lane=[c for c in available if c in focus] if self.detail_turn%4 else available
            code=min(lane or available,key=lambda c:(self.last_detail.get(c,0),c))
            available.remove(code)
            self.queued.add(('detail',code))
            needs_daily=not self._history_ready(self.details.get(code,{}),self.prepared['day'])[1]
            self.futures[self.pool.submit(self._fetch_detail,code,self.prepared['day'],needs_daily,True,False)] = ('detail',code)

    def start_stream(self, day):
        if self.streaming:return
        if self.stream_thread and self.stream_thread.is_alive():
            raise DataError('上一采集线程尚未结束，拒绝启动重复扫描')
        if not self.prepared or self.prepared['day']!=day:
            cached=self.store.cache_get('kaipanla:prepared:'+day)
            if not cached:raise DataError('尚未准备今日证券池')
            self.prepared=cached;self._load_detail_cache()
        codes=tuple(s['code'] for s in self.prepared['stocks'])
        self.stream_stop.clear();self.stream_latest=None;self.stream_queue.clear();self.stream_error=None
        self.streaming=True
        self.stream_id=uuid.uuid4().hex
        self.stream_thread=threading.Thread(target=self._stream_loop,args=(codes,),daemon=True,name='market-discovery')
        self.stream_thread.start()

    def _stream_loop(self, codes):
        # No SQLite access here. A slow score or full-context write cannot hold
        # up the raw network cadence; the main thread drains received scans.
        while not self.stream_stop.is_set():
            started=time.monotonic()
            try:
                result=kpl_quotes(self.bulk,codes)
                received=now()
                result['elapsed_seconds']=round(time.monotonic()-started,4)
                result['received_at']=received.isoformat(timespec='microseconds')
                result['stream_id']=getattr(self,'stream_id','offline-test')
                with self.stream_lock:
                    if len(self.stream_queue)>=120:
                        self.stream_error='原始扫描积压超过120轮，已停止；未静默丢弃扫描'
                        self.stream_stop.set()
                        break
                    self.stream_queue.append(result)
                    self.stream_latest=result
                    self.stream_error=None
            except DataError as exc:
                with self.stream_lock:self.stream_error=str(exc)
                # Finite cooldown on errors; do not chase a missed 1s deadline.
                if self.stream_stop.wait(5):break
            self.stream_stop.wait(max(0,self.cfg['poll_seconds']-(time.monotonic()-started)))

    def stop_stream(self, wait=False):
        self.stream_stop.set()
        if wait and self.stream_thread:
            self.stream_thread.join(timeout=self.settings.get('scan_timeout',3)+2)
        self.streaming=False
        if wait:
            with self.stream_lock:
                pending=list(self.stream_queue);self.stream_queue.clear()
            for scan in pending:
                received=stamp(scan['received_at'])
                self.store.save_scan(received.date().isoformat(),scan,received)

    def scan(self):
        if not self.prepared:
            raise DataError('先执行 prepare 获取完整当前证券池')
        self._drain()
        if self.streaming:
            with self.stream_lock:
                pending=list(self.stream_queue);self.stream_queue.clear()
                latest=self.stream_latest;error=self.stream_error
            for scan in pending:
                received=stamp(scan['received_at'])
                self.store.save_scan(received.date().isoformat(),scan,received)
            if not latest:
                raise DataError(error or '批量采集正在初始化，尚未收到首轮')
            if (now()-stamp(latest['received_at'])).total_seconds()>self.settings.get('max_discovery_age_seconds',5):
                raise DataError('批量发现过期：'+(error or '采集线程未及时返回'))
            result=latest
        else:
            started=time.perf_counter()
            result=kpl_quotes(self.bulk,[s['code'] for s in self.prepared['stocks']])
            result['elapsed_seconds']=round(time.perf_counter()-started,4)
        self.last_scan=result
        self._schedule(result)
        return result

    def snapshot(self, asof):
        day=asof.date().isoformat()
        if not self.prepared or self.prepared['day'] != day:
            cached=self.store.cache_get('kaipanla:prepared:'+day)
            if not cached:
                raise DataError('尚未预热今日当前证券池；开盘前先 prepare')
            self.prepared=cached; self._load_detail_cache()
        scan=self.scan()
        if self.last_topic_load is None or time.monotonic()-self.last_topic_load>60:
            self.topics=self.store.cache_get('kaipanla:topics:'+day)
            self.last_topic_load=time.monotonic()
        stocks=[]; fresh=0; with_minutes=0; complete_windows=0; complete_minute33=0; complete_daily=0; missing_quote=[]
        indexes = self._benchmarks(day, live=True)
        received=now()
        for meta in self.prepared['stocks']:
            code=meta['code'];s=dict(meta);detail=self.details.get(code,{})
            q=self.quotes.get(code,{})
            s['quote']={k:v for k,v in q.items() if k!='turnover_pct'}
            s['minutes']=detail.get('minutes',[])
            s['daily']=detail.get('daily',[])
            if s.get('listing_date') is None and s['daily']:
                s['first_verified_history_date']=min((b['date'] for b in s['daily'] if number(b.get('volume')) and b['volume']>0),default=None)
            profile=detail.get('profile')
            if profile:
                s['eastmoney_concepts']=profile.get('eastmoney_concepts',[])
                s['classification']=profile
                s['industry']=profile.get('industry') or s.get('industry')
            if self.topics and code in self.topics.get('stocks',{}):
                taxonomy=self.topics.get('taxonomy','eastmoney_concepts')
                s[taxonomy]=sorted(set(s.get(taxonomy,[]))|set(self.topics['stocks'][code]))
                s['classification']={'source':self.topics['source'],'available_at':self.topics['observed_at'],
                    'source_date':self.topics.get('source_date',day),'membership_scope':self.topics.get('membership_scope','all_returned_constituents'),
                    'sector_member_counts':{tag:self.topics['sector_member_counts'][tag]
                        for tag in self.topics['stocks'][code] if tag in self.topics.get('sector_member_counts',{})}}
            if q:
                s['name']=q.get('quote_name') or s['name']
                s['st']=meta['st'] or 'ST' in s['name'].upper()
                s['fundamentals']={'total_mv':q.get('total_mv'),'circulating_mv':q.get('circulating_mv'),
                    'source':'腾讯报价市值','report_period':q['timestamp'][:10],'published_at':q['available_at']}
                age=(received-stamp(q['timestamp'])).total_seconds()
                if 0<=age<=self.cfg['max_quote_age_seconds'] and stamp(q['timestamp']).date().isoformat()==day:
                    fresh+=1
            if any(b['start'][:10]==day for b in s['minutes']): with_minutes+=1
            previous=self.prepared['calendar'][0]['previous']
            expected={iso(at(d,clock)) for d in (day,previous) for clock in ('09:30:00','09:31:00','09:32:00')}
            actual={b['start'] for b in s['minutes'] if stamp(b['end'])<=received and stamp(b['available_at'])<=received}
            if not s['st'] and (self.main_only or listing_age(s,day) is not None and listing_age(s,day)>=self.cfg.get('min_listing_days',60)):
                if expected<=actual: complete_windows+=1
                minute33={iso(at(d,'09:33:00')) for d in (day,previous)}
                if minute33<=actual: complete_minute33+=1
                daily=[b for b in s['daily'] if b['date']<day and stamp(b['available_at'])<=received]
                if len(daily)>=10 and max(b['date'] for b in daily)==previous: complete_daily+=1
            if not q: missing_quote.append(code)
            stocks.append(s)
        target_count=sum(not s['st'] and (self.main_only or listing_age(s,day) is None or listing_age(s,day)>=self.cfg.get('min_listing_days',60)) for s in stocks)
        status={'minute_target_stocks':target_count,'discovery_expected':len(stocks),'discovery_matched':scan['matched'],
            'discovery_blank_rows':scan['blank_rows'],'discovery_match_rate':scan['matched']/max(1,len(stocks)),
            'fresh_timestamped_quotes':fresh,'timestamped_quote_records':len(stocks)-len(missing_quote),
            'missing_timestamped_quote_codes':missing_quote,
            'unmatched_discovery_codes':scan['missing'],
            'stocks_with_today_minutes':with_minutes,'detail_cached':len(self.details),
            'active_detail_jobs':sum(k=='detail' for k,_ in self.queued),'active_quote_jobs':sum(k=='quotes' for k,_ in self.queued),'discovery_seconds':scan['elapsed_seconds'],
            'complete_same_window_stocks':complete_windows,'complete_minute_0933_stocks':complete_minute33,
            'complete_daily_history_stocks':complete_daily,
            'topic_membership_scope':self.topics.get('membership_scope','all_returned_constituents') if self.topics else 'none',
            'topic_partial':self.topics.get('partial',True) if self.topics else True,
            'recent_errors':list(self.last_errors),'all_market_minutes_complete':complete_windows==target_count}
        topic_warning=['概念目录仅部分完成；已完整核验的板块单独使用，未取得板块不参与评分。' if self.topics.get('membership_scope')=='complete_returned_boards' else '题材来自部分榜单样本，不能将成员涨跌家数当作完整板块广度。'] if self.topics and self.topics.get('partial') else []
        return {'schema_version':1,'mode':'live','asof':iso(received),
            'source':'开盘啦发现 + 腾讯带时戳报价与分钟 + 新浪/腾讯日线（东方财富备用）+ 交易所名录',
            'calendar':self.prepared['calendar'],'trading_dates':self._session_dates(day),'indexes':indexes,'stocks':stocks,'relationships':self.prepared['relationships'],
            'market_coverage':{'expected':len(stocks),'received':len(stocks)},'environment':'unknown',
            'acquisition':status,'warnings':topic_warning+['全市场发现 %s/%s；有效时戳报价 %s；今日有分钟 %s；今日及昨日完整同窗 %s。'%(scan['matched'],len(stocks),fresh,with_minutes,complete_windows),
                '全市场发现与分钟覆盖分开统计；未取得完整分钟的股票不会凭空获得量比分数。',
                ('北交所部分名录为供应商来源，尚未通过官方名录核验。' if any(s.get('listing_verification')!='exchange_current_list' for s in stocks) else '沪深北现行名录均来自交易所；北交所fxssrq可能含前身市场发行上市日期，不等同北交所IPO日。'),
                '开盘啦快照没有逐股时间戳，仅用于发现；评分只使用腾讯带供应商时间的报价。']}

    def probe(self):
        codes=['600000.SH','000001.SZ','920002.BJ']
        result={'checked_at':iso(now()),'mode':'live','checks':{}}
        for name, call in [('bulk',lambda:kpl_quotes(self.bulk,codes)),
                           ('quotes',lambda:tencent_quotes(self.quote_client,codes)),
                           ('minutes',lambda:tencent_minutes(self.history_client,codes[0])),
                           ('daily',lambda:sina_daily(self.daily_client,codes[0],now().date().isoformat()))]:
            try:
                value=call()
                result['checks'][name]={'status':'ok','rows':len(value.get('quotes',{})) if name=='bulk' else len(value)}
                if name=='quotes': result['quote_sample']=value
                if name=='minutes': result['minute_sample']=value[:3]
            except DataError as exc:
                result['checks'][name]={'status':'failed','error':str(exc)}
        result['note']='盘后成功只证明数据获取；不冒充开盘新鲜行情或已完成真实选股。'
        return result

    def prepare_topics(self, day, limit=None, stop_before=None):
        self.prepare(day)
        try:
            boards=em_pages(self.meta_client,'m:90+t:3','f12,f14')
        except DataError as exc:
            LOG.warning('东方财富概念源失败，尝试新浪完整成分：%s',exc)
            try:
                return self._prepare_sina_topics(day, limit, stop_before)
            except DataError as fallback:
                LOG.warning('新浪完整成分未取得，保留开盘啦受限题材样本：%s',fallback)
            result=kpl_ranked_topics(PublicClient(interval=.5,timeout=15),stop_before)
            # A cached previous-session map is allowed as a known classification,
            # but it is not labeled as a fresh intraday theme or catalyst.
            if result['source_date']>day:
                raise DataError('题材资料来自目标日期之后，拒绝未来数据')
            result.update(day=day,mapped_stocks=len(result['stocks']))
            self.store.cache_set('kaipanla:topics:'+day,result)
            return {k:v for k,v in result.items() if k!='stocks'}
        if limit is not None: boards=boards[:limit]
        valid={s['code'] for s in self.prepared['stocks']}
        mapping={};errors=[];completed=0
        deadline=False
        for board in boards:
            if stop_before is not None and now()>=stop_before:
                deadline=True
                break
            try:
                members=em_pages(self.meta_client,'b:'+str(board['f12']),'f12,f13,f14')
                for row in members:
                    try: code=code_for(str(row['f12']))
                    except DataError: continue
                    if code in valid:
                        mapping.setdefault(code,[]).append(board['f14'])
                completed+=1
            except DataError as exc:
                errors.append({'board':board.get('f12'),'error':str(exc)})
                if self.meta_client.blocked_until>time.monotonic(): break
            if completed%25==0:
                LOG.info('概念预热 %s/%s',completed,len(boards))
        result={'day':day,'observed_at':iso(now()),'source':'东方财富公开概念成分',
            'requested_boards':len(boards),'completed_boards':completed,'mapped_stocks':len(mapping),
            'partial':limit is not None or bool(errors) or deadline,'stocks':mapping,'errors':errors}
        self.store.cache_set('kaipanla:topics:'+day,result)
        return {k:v for k,v in result.items() if k!='stocks'}

    def _prepare_sina_topics(self, day, limit=None, stop_before=None):
        key='sina:boards:'+day
        boards=self.store.cache_get(key)
        if boards is None:
            boards=sina_boards(self.topic_client)
            self.store.cache_set(key,boards)
        all_boards=len(boards)
        if limit is not None: boards=boards[:limit]
        valid={s['code'] for s in self.prepared['stocks']}
        mapping={};counts={};errors=[];completed=0;deadline=False
        for board in boards:
            member_key='sina:members:'+day+':'+board['node']
            members=self.store.cache_get(member_key)
            if members is None:
                if stop_before is not None and now()>=stop_before:
                    deadline=True
                    break
                try:
                    members=sina_members(self.topic_client,board['node'])
                    members['observed_at']=iso(now())
                    self.store.cache_set(member_key,members)
                except DataError as exc:
                    errors.append({'board':board['node'],'error':str(exc)})
                    if self.topic_client.blocked_until>time.monotonic(): break
                    continue
            label=board['name']
            # Duplicate display names must not merge two different denominators.
            if label in counts: label=label+' ['+board['node']+']'
            counts[label]=members['expected_count']
            for code in members['codes']:
                if code in valid: mapping.setdefault(code,[]).append(label)
            completed+=1
            if completed%25==0: LOG.info('新浪完整成分 %s/%s',completed,len(boards))
        if not completed:
            raise DataError('新浪概念未取得任何完整板块')
        result={'day':day,'source_date':None,'observed_at':iso(now()),
            'source':'新浪公开概念目录与分页成分；逐板块前后总数校验；未提供成员生效日期',
            'taxonomy':'sina_concepts','membership_scope':'complete_returned_boards',
            'catalogue_boards':all_boards,'requested_boards':len(boards),'completed_boards':completed,
            'mapped_stocks':len(mapping),'sector_member_counts':counts,'stocks':mapping,'errors':errors,
            'partial':completed!=all_boards or bool(errors) or deadline}
        if now().date().isoformat()>day:
            raise DataError('当前概念成分不能用于过去日期的点时选股')
        self.store.cache_set('kaipanla:topics:'+day,result)
        return {k:v for k,v in result.items() if k!='stocks'}

    def collect_outcomes(self, report):
        """Fetch actual post-signal highs/lows; never invent minute opens."""
        if report['mode']!='live' or report['status']=='failed':
            raise DataError('只为有效真实报告收集后续结果')
        day=report['day'];cutoff=stamp(report['asof'])
        if now()<at(day,'15:05:00'):
            raise DataError('等待收盘及行情补齐后再收集结果')
        target=set()
        t=at(day,'09:30:00')
        while t<at(day,'15:00:00'):
            if t>=cutoff and (t<at(day,'11:30:00') or t>=at(day,'13:00:00')):
                target.add(iso(t))
            t+=timedelta(minutes=1)
        codes=sorted({s['code'] for values in report['engines'].values() for s in values})
        stocks=[];errors=[]
        for code in codes:
            chosen=[];complete=False
            for name,fetch in [('腾讯一分钟K线',lambda:tencent_kline(self.outcome_client,code)),
                               ('东方财富五日分时',lambda:em_minutes(self.detail_client,code))]:
                try:
                    bars=[b for b in fetch() if b['start'][:10]==day and stamp(b['start'])>=cutoff]
                    valid=target=={b['start'] for b in bars} and len(bars)==len(target) and all(
                        number(b.get('high')) and number(b.get('low')) and number(b.get('close')) for b in bars)
                    if len(bars)>len(chosen): chosen=bars
                    if valid:
                        chosen=bars;complete=True
                        break
                    errors.append({'code':code,'source':name,'error':'后续分钟存在缺根或高低价缺失'})
                except DataError as exc:
                    errors.append({'code':code,'source':name,'error':str(exc)})
            stocks.append({'code':code,'day':day,'complete_session':complete,
                'end':max((b['end'] for b in chosen),default=iso(cutoff)),'bars':chosen})
        return {'mode':'live','source':'腾讯不复权一分钟K线，东方财富备用；逐分钟覆盖检验',
                'stocks':stocks,'errors':errors,'collected_at':iso(now())}

    def history_coverage(self, day):
        self.prepare(day)
        targets=[s for s in self.prepared['stocks'] if not s['st'] and
            (self.main_only or listing_age(s,day) is None or listing_age(s,day)>=self.cfg.get('min_listing_days',60))]
        rows=[]
        for stock in targets:
            minute,daily=self._history_ready(self.details.get(stock['code'],{}),day)
            rows.append({'code':stock['code'],'previous_open_minutes_complete':minute,'daily_through_previous_session_complete':daily})
        complete=sum(r['previous_open_minutes_complete'] and r['daily_through_previous_session_complete'] for r in rows)
        return {'day':day,'checked_at':iso(now()),'target_stocks':len(rows),'complete_history':complete,
            'all_market_history_complete':bool(rows) and complete==len(rows),
            'missing_previous_minutes':sum(not r['previous_open_minutes_complete'] for r in rows),
            'missing_daily_history':sum(not r['daily_through_previous_session_complete'] for r in rows),
            'stocks':rows,'note':'仅检查已收到的昨日四根开盘分钟和至少10根截至上一交易日的日线；不等于今日分钟覆盖。'}

    def audit_universe(self, day):
        self.prepare(day)
        stocks=self.prepared['stocks'];codes=[s['code'] for s in stocks]
        scan=kpl_quotes(self.bulk,codes)
        quotes={};errors=[]
        for start in range(0,len(codes),self.settings.get('quote_batch_size',300)):
            batch=codes[start:start+self.settings.get('quote_batch_size',300)]
            try:quotes.update(tencent_quotes(self.quote_client,batch))
            except DataError as exc:
                errors.append({'start':start,'error':str(exc)})
                if self.quote_client.blocked_until>time.monotonic():break
        self.quotes.update(quotes)
        rows=[]
        for s in stocks:
            code=s['code'];q=quotes.get(code);fast=scan['quotes'].get(code)
            rows.append({'code':code,'name':s['name'],'market':s['market'],
                'listing_verification':s['listing_verification'],'listing_date':s['listing_date'],
                'kpl_matched':fast is not None,'kpl_positive_price':bool(fast and fast['price'] and fast['price']>0),
                'timestamped_quote_present':q is not None,'supplier_timestamp':q.get('timestamp') if q else None,
                'supplier_quote_name':q.get('quote_name') if q else None,
                'classification':'verified_quote_fallback' if not fast and q else 'unresolved_quote' if not q else 'returned'})
        return {'checked_at':iso(now()),'target_day':day,'total':len(stocks),
            'market_counts':{m:sum(s['market']==m for s in stocks) for m in ('MAIN','CHINEXT','STAR','BSE')},
            'official_listing_count':sum(s['listing_verification']=='exchange_current_list' for s in stocks),
            'vendor_listing_pending_exchange':sum(s['listing_verification']!='exchange_current_list' for s in stocks),
            'kpl_matched':scan['matched'],'kpl_match_rate':scan['matched']/len(stocks),
            'timestamped_quotes':len(quotes),'unresolved_quote_codes':sorted(set(codes)-set(quotes)),
            'kpl_missing_codes':scan['missing'],'errors':errors,'stocks':rows,
            'note':'供应商时间原样保留；盘后报价不是开盘新鲜行情。名录来源逐股标记；北交所fxssrq可能包含前身市场日期。'}
