"""Anonymous read-only sources. No browser impersonation, credential or proxy rotation.

Only explicit supplier fields are normalized. Retrieval time never replaces an
exchange quote timestamp. Unknown optional values stay None rather than zero.
"""
import concurrent.futures
import gzip
import http.client
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, date, timedelta
from pathlib import Path
from .http import NoRedirect
from ..common import DataError, TZ, at, iso, now, number, read_json, stamp

KPL_URL = 'https://apphwhq.longhuvip.com/w1/api/index.php'
EM_LIST = 'https://push2.eastmoney.com/api/qt/clist/get'
EM_HISTORY = 'https://push2his.eastmoney.com/api/qt/stock/'


def numeric(value):
    try:
        result = float(value)
        return result if number(result) else None
    except (TypeError, ValueError):
        return None


def code_for(raw):
    raw = str(raw)
    if not re.fullmatch(r'\d{6}', raw):
        raise DataError('证券代码必须为六位数字')
    if raw.startswith(('600', '601', '603', '605', '688', '689')):
        return raw + '.SH'
    if raw.startswith(('000', '001', '002', '003', '300', '301', '302')):
        return raw + '.SZ'
    if raw.startswith(('43', '83', '87', '88', '92')):
        return raw + '.BJ'
    raise DataError('不支持的A股代码前缀：' + raw)


def secid(code):
    return ('1.' if code.endswith('.SH') else '0.') + code[:6]


def symbol(code):
    return {'.SH': 'sh', '.SZ': 'sz', '.BJ': 'bj'}[code[-3:]] + code[:6]


class PublicClient:
    """Thread-safe global launch spacing; a hard limit error opens a circuit."""
    def __init__(self, interval=.3, timeout=15, pacer=None):
        self.interval, self.timeout = max(.1, float(interval)), timeout
        self.lock = threading.Lock()
        self.last = 0.
        self.blocked_until = 0.
        self.pacer = pacer or self

    def bytes(self, url, params=None, form=None, headers=None):
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != 'https' or parts.username or parts.password:
            raise DataError('公开行情只允许不含凭据的 HTTPS 地址')
        if params:
            url += '?' + urllib.parse.urlencode(params)
        pacer=self.pacer
        with pacer.lock:
            if time.monotonic() < max(self.blocked_until,pacer.blocked_until):
                raise DataError('数据源暂时熔断；等待后重试，未绕过访问限制')
            wait = pacer.interval - (time.monotonic() - pacer.last)
            if wait > 0:
                time.sleep(wait)
            pacer.last = time.monotonic()
        payload = urllib.parse.urlencode(form).encode() if form is not None else None
        hdr = {'User-Agent': 'MarketResearchClient/1.1', 'Accept': '*/*'}
        if payload is not None:
            hdr['Content-Type'] = 'application/x-www-form-urlencoded'
        hdr.update(headers or {})
        req = urllib.request.Request(url, payload, hdr)
        try:
            with urllib.request.build_opener(NoRedirect()).open(req, timeout=self.timeout) as res:
                body = res.read(16*1024*1024+1)
                if res.headers.get('Content-Encoding') == 'gzip':
                    body = gzip.decompress(body)
            if len(body) > 16*1024*1024:
                raise DataError('公开接口响应超过16MB')
            return body
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403, 429):
                self.blocked_until = time.monotonic() + 300
                pacer.blocked_until=max(pacer.blocked_until,self.blocked_until)
            elif 500<=exc.code<=599:
                self.blocked_until = time.monotonic() + 60
            raise DataError('公开数据源 HTTP %s；本次不重试' % exc.code) from None
        except (OSError, TimeoutError, urllib.error.URLError, http.client.HTTPException):
            self.blocked_until = time.monotonic()+10
            raise DataError(parts.hostname+' 连接失败或超时；本次不重试') from None

    def json(self, url, **kwargs):
        try:
            return json.loads(self.bytes(url, **kwargs).decode('utf-8'),
                              parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        except (ValueError, UnicodeError):
            raise DataError('公开接口返回无效JSON') from None


def exchange_calendar(day, file=None):
    target = date.fromisoformat(day)
    path = Path(file) if file else Path(__file__).resolve().parent.parent/'resources'/('calendar-%d.json' % target.year)
    record = read_json(path)
    if not record.get('sources') or not record.get('verified_at') or not record['valid_from'] <= day <= record['valid_until']:
        raise DataError('交易日历没有覆盖目标日期；请更新交易所年度休市安排')
    closures = record['closures']
    def opened(d):
        return d.weekday() < 5 and not any(a <= d.isoformat() <= b for a, b in closures)
    prev = target - timedelta(days=1)
    while prev.year == target.year and not opened(prev):
        prev -= timedelta(days=1)
    previous = prev.isoformat() if prev.year == target.year else record['previous_year_last_session']
    return {'date': day, 'is_open': opened(target), 'previous': previous,
            'source': record['sources'], 'calendar_valid_until': record['valid_until']}


def parse_tencent(raw, requested, received=None):
    received = received or now()
    text = raw.decode('gb18030') if isinstance(raw, bytes) else raw
    result = {}
    for tag, payload in re.findall(r'v_([a-z]{2}\d{6})="([^"\r\n]*)";', text):
        fields = payload.split('~')
        if len(fields) < 39 or not fields[2].isdigit():
            continue
        try:
            code = {'sh000002': '000002.SH', 'sz399107': '399107.SZ'}.get(tag) or code_for(fields[2])
        except DataError:
            continue
        if code not in requested or symbol(code) != tag or code in result or fields[2] != code[:6]:
            continue
        try:
            timestamp = datetime.strptime(fields[30], '%Y%m%d%H%M%S').replace(tzinfo=TZ)
        except ValueError:
            continue
        fields.extend([''] * max(0, 49 - len(fields)))
        price, prev, upper = (numeric(fields[i]) for i in (3, 4, 47))
        if not price or price <= 0 or not prev or prev <= 0:
            continue
        volume, amount = numeric(fields[6]), numeric(fields[37])
        exact_amount = numeric(fields[35].split('/')[-1]) if fields[35].count('/')==2 else None
        result[code] = {'price': price, 'pre_close': prev, 'open': numeric(fields[5]),
            'high': numeric(fields[33]), 'low': numeric(fields[34]), 'upper_limit': upper,
            'lower_limit': numeric(fields[48]), 'volume': volume*100 if volume is not None else None,
            'amount': exact_amount if exact_amount is not None else amount*10000 if amount is not None else None, 'turnover_pct': numeric(fields[38]),
            'timestamp': iso(timestamp), 'available_at': iso(received), 'source': '腾讯公开报价',
            'quote_name': fields[1], 'circulating_mv': numeric(fields[44])*1e8 if numeric(fields[44]) is not None else None,
            'total_mv': numeric(fields[45])*1e8 if numeric(fields[45]) is not None else None}
    return result


def tencent_quotes(client, codes):
    return parse_tencent(client.bytes('https://qt.gtimg.cn/q=' + ','.join(symbol(c) for c in codes)), set(codes))


def kpl_quotes(client, codes):
    result = client.json(KPL_URL, form={'a': 'RefreshStockList', 'c': 'UserSelectStock',
        'PhoneOSNew': '1', 'DeviceID': str(uuid.uuid4()), 'VerSion': '5.21.0.2',
        'apiv': 'w42', 'StockIDList': ','.join(c[:6] for c in codes)})
    if str(result.get('errcode')) != '0' or not isinstance(result.get('StockList'), list):
        raise DataError('开盘啦批量快照业务失败')
    wanted = {c[:6]: c for c in codes}
    matched, blanks, duplicates = {}, 0, []
    for row in result['StockList']:
        raw = str(row.get('StockID') or '')
        if not raw:
            blanks += 1
            continue
        code = wanted.get(raw)
        if not code:
            continue
        if code in matched:
            duplicates.append(code)
            continue
        matched[code] = {'code': code, 'price': numeric(row.get('last_px')),
            'gain_pct': numeric(row.get('increase_rate')), 'amount': numeric(row.get('turnover')),
            'source': '开盘啦批量快照', 'observed_at': iso(now()), 'timestamp': None}
    if duplicates:
        raise DataError('开盘啦快照返回重复代码，拒绝不确定合并')
    return {'quotes': matched, 'requested': len(codes), 'matched': len(matched), 'blank_rows': blanks,
            'missing': sorted(set(codes)-set(matched)), 'received_at': iso(now()),
            'source_timestamp_available': False}


def em_pages(client, fs, fields='f12,f13,f14,f26'):
    rows, seen, total = [], set(), None
    for page in range(1, 101):
        obj = client.json(EM_LIST, params={'pn': page, 'pz': 100, 'po': 1, 'np': 1,
            'fltt': 2, 'invt': 2, 'fid': 'f12', 'fs': fs, 'fields': fields})
        data = obj.get('data') or {}
        if obj.get('rc') != 0 or not isinstance(data.get('diff'), list):
            raise DataError('东方财富列表失败，不能把空响应作为完整证券池')
        expected = data.get('total')
        if total is not None and expected != total:
            raise DataError('分页期间总数变化，请重新获取')
        total = expected
        page_rows = data['diff']
        for row in page_rows:
            key = (str(row.get('f12')), row.get('f13'))
            if key in seen:
                raise DataError('东方财富列表分页出现重复，拒绝不完整列表')
            seen.add(key); rows.append(row)
        if len(rows) == total:
            return rows
        if not page_rows or len(rows) > total:
            break
    raise DataError('东方财富列表未完整返回')


def sse_list(client, stock_type):
    obj = client.json('https://query.sse.com.cn/sseQuery/commonQuery.do',
        params={'sqlId': 'COMMON_SSE_CP_GPJCTPZ_GPLB_GP_L', 'STOCK_TYPE': stock_type,
            'COMPANY_STATUS': '2,4,5,7,8', 'type': 'inParams', 'isPagination': 'true',
            'pageHelp.pageSize': 10000, 'pageHelp.pageNo': 1}, headers={'Referer': 'https://www.sse.com.cn/'})
    rows = obj.get('result')
    if not isinstance(rows, list) or len(rows) != obj.get('pageHelp', {}).get('total'):
        raise DataError('上交所证券名录不完整')
    result = []
    for r in rows:
        code = str(r.get('A_STOCK_CODE') or '')
        listing = str(r.get('LIST_DATE') or '').replace('-', '')
        if re.fullmatch(r'\d{6}', code) and len(listing) == 8 and r.get('DELIST_DATE') in ('-', '', None):
            result.append({'code': code_for(code), 'name': r.get('SEC_NAME_CN') or r.get('COMPANY_ABBR'),
                'listing_date': datetime.strptime(listing, '%Y%m%d').date().isoformat(),
                'market': 'STAR' if code.startswith(('688','689')) else 'MAIN',
                'industry': r.get('CSRC_CODE_DESC'), 'listing_verification': 'exchange_current_list',
                'metadata_source': '上交所现行A股列表'})
    if not result:
        raise DataError('上交所名录解析为空')
    return result


def bse_page(client, page):
    text=client.bytes('https://www.bse.cn/nqxxController/nqxxCnzq.do',form={
        'page':str(page),'typejb':'T','xxfcbj[]':'2','zqdm':'',
        'sortfield':'xxzqdm','sorttype':'asc'}).decode('utf-8').strip()
    # Fixed JSONP wrapper is parsed as data, never eval'ed.
    if text.startswith('null(') and text.endswith(')'):
        text=text[5:-1]
    try: obj=json.loads(text)
    except ValueError: raise DataError('北交所名录JSON无效') from None
    if not isinstance(obj,list) or len(obj)!=1 or not isinstance(obj[0].get('content'),list):
        raise DataError('北交所名录结构无效')
    part=obj[0]
    if part.get('number')!=page or part.get('numberOfElements')!=len(part['content']):
        raise DataError('北交所名录页码或条数错误')
    return part


def normalize_bse_rows(rows, day):
    result=[]
    for row in rows:
        code=code_for(str(row.get('xxzqdm','')))
        if not code.endswith('.BJ') or row.get('xxfcbj')!='2' or not row.get('xxzqjc'):
            raise DataError('北交所专属列表混入非上市分类或缺少名称')
        raw=str(row.get('fxssrq') or '')
        try: listed=datetime.strptime(raw,'%Y%m%d').date().isoformat()
        except ValueError: raise DataError('北交所官方发行上市日期缺失') from None
        if listed>day: continue
        result.append({'code':code,'name':row['xxzqjc'],'market':'BSE',
            'listing_date':listed,'listing_date_kind':'exchange_fxssrq_may_include_predecessor_market',
            'industry':row.get('xxhyzl'),'listing_verification':'exchange_current_list',
            'metadata_source':'北交所现行上市分类xxfcbj=2；fxssrq含前身市场日期，不冒称北交所IPO日',
            'exchange_suspended':row.get('xxtpbz')=='T','exchange_status_date':row.get('xxjsrq')})
    return result


def em_minutes(client, code, observed=None):
    obj = client.json(EM_HISTORY+'trends2/get', params={'secid': secid(code),
        'fields1': 'f1,f2,f3,f4,f5,f6,f7,f8,f9,f10,f11,f12,f13',
        'fields2': 'f51,f52,f53,f54,f55,f56,f57,f58', 'ndays': 5, 'iscr': 0})
    data = obj.get('data') or {}
    if obj.get('rc') != 0 or str(data.get('code')) != code[:6] or not isinstance(data.get('trends'), list):
        raise DataError('五日分时缺失或证券代码不匹配：'+code)
    return normalize_em_minutes(data['trends'], observed or now())


def normalize_em_minutes(rows, observed):
    bars = []
    for item in rows:
        parts = item.split(',')
        if len(parts) < 7:
            raise DataError('分时字段不足')
        end = datetime.strptime(parts[0], '%Y-%m-%d %H:%M').replace(tzinfo=TZ)
        # 09:30 is the auction point; 09:31 is the first completed continuous minute.
        clock = end.strftime('%H:%M')
        if not ('09:31' <= clock <= '11:30' or '13:01' <= clock <= '15:00'):
            continue
        if end > observed:
            continue
        volume = numeric(parts[5])
        if volume is None or volume < 0:
            continue
        price = numeric(parts[2])
        bars.append({'start': iso(end-timedelta(minutes=1)), 'end': iso(end),
            'price': price, 'close': price, 'open': numeric(parts[1]) if numeric(parts[1]) and numeric(parts[1])>0 else None,
            'high': numeric(parts[3]), 'low': numeric(parts[4]), 'volume': volume*100,
            'amount': numeric(parts[6]), 'available_at': iso(observed),
            'source': '东方财富五日分时', 'price_kind': 'minute_close',
            'minute_label': 'end', 'auction_excluded': True})
    return bars


def em_daily(client, code, day):
    obj = client.json(EM_HISTORY+'kline/get', params={'secid': secid(code),
        'fields1': 'f1,f2,f3,f4,f5,f6', 'fields2': 'f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61',
        'klt':101, 'fqt':0, 'end':day.replace('-',''), 'lmt':90})
    data = obj.get('data') or {}
    if obj.get('rc') != 0 or str(data.get('code')) != code[:6]:
        raise DataError('历史日线缺失或代码不匹配：'+code)
    result = []
    for line in data.get('klines', []):
        p = line.split(',')
        if len(p)>=7 and p[0] < day:
            result.append({'date':p[0], 'open':numeric(p[1]), 'close':numeric(p[2]),
                'high':numeric(p[3]), 'low':numeric(p[4]), 'volume':numeric(p[5])*100 if numeric(p[5]) is not None else None,
                'amount':numeric(p[6]), 'pre_close':round(numeric(p[2]) - numeric(p[9]), 2)
                if len(p)>9 and numeric(p[2]) is not None and numeric(p[9]) is not None else None,
                'available_at':iso(now()), 'source':'东方财富不复权日线（参考价=收盘减涨跌额）'})
    return result


def em_profile(client, code):
    obj=client.json('https://push2.eastmoney.com/api/qt/stock/get', params={
        'secid':secid(code),'fields':'f57,f58,f86,f84,f85,f116,f117,f127,f129'})
    data=obj.get('data') or {}
    if obj.get('rc')!=0 or str(data.get('f57'))!=code[:6]:
        raise DataError('证券概念资料缺失或代码不匹配：'+code)
    concepts=[s.strip() for s in str(data.get('f129') or '').split(',') if s.strip()]
    return {'eastmoney_concepts':concepts,'industry':data.get('f127'),
            'available_at':iso(now()),'source':'东方财富个股公开资料f129/f127',
            'float_shares':numeric(data.get('f85')),'total_shares':numeric(data.get('f84'))}


def szse_page(client, page):
    obj=client.json('https://www.szse.cn/api/report/ShowReport/data',params={
        'SHOWTYPE':'JSON','CATALOGID':'1110','TABKEY':'tab1','PAGENO':page})
    if not isinstance(obj,list) or not obj or not obj[0].get('data'):
        raise DataError('深交所证券名录分页为空')
    return obj[0]


def normalize_szse_rows(rows):
    import html
    result=[]
    for r in rows:
        code=str(r.get('agdm') or '').zfill(6)
        name=html.unescape(re.sub('<[^>]*>','',str(r.get('agjc') or ''))).strip()
        listing=str(r.get('agssrq') or '')
        if not code.isdigit() or not name:
            raise DataError('深交所分页缺少代码或名称')
        try: listed=date.fromisoformat(listing).isoformat()
        except ValueError: raise DataError('深交所上市日期无效') from None
        result.append({'code':code_for(code),'name':name,'listing_date':listed,
            'market':'CHINEXT' if code.startswith(('300','301','302')) else 'MAIN',
            'industry':r.get('sshymc'),'listing_verification':'exchange_current_list',
            'metadata_source':'深交所现行A股JSON列表'})
    return result


def normalize_tencent_minutes(days, observed):
    """Difference adjacent cumulative counters, excluding the 09:30 auction point.

    Tencent volumes are rounded to a lot at each boundary. A delta therefore
    carries a supplier-rounding caveat; it is not claimed as exact trade volume.
    No open/high/low or fund flow is inferred from a last-price sample.
    """
    result=[]
    for item in days:
        try:
            day=datetime.strptime(str(item['date']),'%Y%m%d').date().isoformat()
            rows=item['data']
        except (KeyError,TypeError,ValueError):
            raise DataError('腾讯五日分时缺少真实交易日期') from None
        previous=None;seen=set()
        for raw in rows:
            p=raw.split()
            if len(p)<3:
                raise DataError('腾讯累计分时字段不足')
            try:
                end=datetime.strptime(day+' '+p[0],'%Y-%m-%d %H%M').replace(tzinfo=TZ)
            except ValueError:
                raise DataError('腾讯分时时间标签错误') from None
            if end in seen: raise DataError('腾讯累计分时重复分钟')
            seen.add(end)
            vol=numeric(p[2]);amount=numeric(p[3]) if len(p)>3 else None
            price=numeric(p[1])
            if vol is None or vol<0 or price is None or price<=0:
                raise DataError('腾讯累计分时量价无效')
            current=(end,vol,amount)
            if previous and end-previous[0]==timedelta(minutes=1) and end<=observed:
                clock=end.strftime('%H:%M')
                if '09:31'<=clock<='11:30' or '13:01'<=clock<='15:00':
                    volume=(vol-previous[1])*100
                    cash=amount-previous[2] if amount is not None and previous[2] is not None else None
                    if volume<0 or (cash is not None and cash<0):
                        raise DataError('腾讯累计计数倒退，拒绝伪造分钟增量')
                    result.append({'start':iso(previous[0]),'end':iso(end),'price':price,'close':price,
                        'volume':volume,'amount':cash,'available_at':iso(observed),
                        'source':'腾讯五日分时累计差分','minute_label':'end','auction_excluded':True,
                        'price_kind':'minute_close','volume_precision_note':'累计手数边界取整，差分可能有一手级舍入误差'})
            previous=current
    return result


def tencent_minutes(client, code, observed=None):
    key=symbol(code)
    obj=client.json('https://web.ifzq.gtimg.cn/appstock/app/day/query',params={'code':key})
    data=obj.get('data',{}).get(key,{})
    if obj.get('code')!=0 or not isinstance(data.get('data'),list):
        raise DataError('腾讯五日分时缺失或代码不匹配：'+code)
    bars=normalize_tencent_minutes(data['data'],observed or now())
    if not bars: raise DataError('腾讯五日分时没有完整分钟：'+code)
    return bars


def tencent_daily(client, code, day):
    key=symbol(code)
    obj=client.json('https://web.ifzq.gtimg.cn/appstock/app/fqkline/get',
        params={'param':key+',day,,%s,90,'%day})
    data=obj.get('data',{}).get(key,{})
    if obj.get('code')!=0 or not isinstance(data.get('day'),list):
        raise DataError('腾讯不复权日线缺失：'+code)
    result=[]
    for row in data['day']:
        if len(row)<6 or row[0]>=day: continue
        date.fromisoformat(row[0])
        values=[numeric(v) for v in row[1:6]]
        if any(v is None for v in values): raise DataError('腾讯日线价格或量缺失')
        op,close,high,low,vol=values
        if min(op,close,high,low)<=0 or high<max(op,close) or low>min(op,close) or vol<0:
            raise DataError('腾讯日线OHLC无效')
        result.append({'date':row[0],'open':op,'close':close,'high':high,'low':low,
            'volume':vol*100,'amount':None,'available_at':iso(now()),'source':'腾讯不复权日线'})
    if len({r['date'] for r in result})!=len(result):
        raise DataError('腾讯日线重复日期')
    if not result:raise DataError('腾讯未返回决策日期以前的日线')
    return result


def normalize_tencent_kline(rows, observed):
    """Actual one-minute OHLC; 09:30 auction point is not a continuous bar."""
    bars = []
    seen = set()
    for row in rows:
        if not isinstance(row, list) or len(row) < 6:
            raise DataError('腾讯一分钟K线字段不足')
        try:
            end = datetime.strptime(row[0], '%Y%m%d%H%M').replace(tzinfo=TZ)
        except (TypeError, ValueError):
            raise DataError('腾讯一分钟K线日期无效') from None
        if end in seen:
            raise DataError('腾讯一分钟K线存在重复区间')
        seen.add(end)
        clock = end.strftime('%H:%M')
        if end > observed or not ('09:31' <= clock <= '11:30' or '13:01' <= clock <= '15:00'):
            continue
        op, close, high, low, volume = [numeric(v) for v in row[1:6]]
        if (any(v is None for v in (op, close, high, low, volume)) or
                min(op, close, high, low) <= 0 or volume < 0 or
                high < max(op, close) or low > min(op, close)):
            raise DataError('腾讯一分钟K线OHLC或成交量无效')
        bars.append({'start': iso(end-timedelta(minutes=1)), 'end': iso(end),
            'open': op, 'close': close, 'price': close, 'high': high, 'low': low,
            'volume': volume*100, 'amount': None, 'available_at': iso(observed),
            'source': '腾讯不复权一分钟K线', 'minute_label': 'end', 'auction_excluded': True})
    return sorted(bars, key=lambda b: b['start'])


def tencent_kline(client, code, observed=None):
    key = symbol(code)
    obj = client.json('https://proxy.finance.qq.com/ifzqgtimg/appstock/app/kline/mkline',
        params={'param': key+',m1,,600'})
    rows = obj.get('data', {}).get(key, {}).get('m1')
    if obj.get('code') != 0 or not isinstance(rows, list):
        raise DataError('腾讯一分钟K线缺失或代码不匹配：'+code)
    bars = normalize_tencent_kline(rows, observed or now())
    if not bars:
        raise DataError('腾讯一分钟K线没有完整分钟：'+code)
    return bars


def kpl_ranked_topics(client, stop_before=None):
    """Use only real returned ranked members; never claim the entire board.

    Some installations reject the older membership protocol with 1020. This
    endpoint's returned StockList remains useful evidence, explicitly restricted
    to the returned ranked-stock sample, not a complete constituent universe.
    """
    root=client.json(KPL_URL,form={'a':'GetPlateInfo_w38','c':'DailyLimitResumption',
        'st':100,'Index':0,'PhoneOSNew':'1','VerSion':'5.21.0.2','apiv':'w42'})
    if str(root.get('errcode'))!='0' or not isinstance(root.get('list'),list):
        raise DataError('开盘啦题材榜返回失败')
    actual=str(root.get('date') or '')
    date.fromisoformat(actual)
    mapping={}
    for board in root['list']:
        label=str(board.get('ZSName') or '')
        if not label:continue
        for row in board.get('StockList',[]):
            if not isinstance(row,list) or not row:continue
            try:code=code_for(str(row[0]))
            except DataError:continue
            mapping.setdefault(code,[]).append(label)
    if not mapping:raise DataError('开盘啦题材榜成员为空')
    return {'source':'开盘啦涨停原因题材榜返回样本；非全部成分', 'source_date':actual,
        'observed_at':iso(now()),'stocks':mapping,'requested_boards':len(root['list']),
        'completed_boards':len(root['list']),'membership_scope':'ranked_returned_sample',
        'partial':True,'taxonomy':'kaipanla_concepts','errors':[]}
