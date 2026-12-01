"""Sequential, bounded quote-batch checks; never high-rate / saturation testing."""
import argparse
import json
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

TIERS=(100,300,500,1000,2000,4000,6000)
URL='https://apphwhq.longhuvip.com/w1/api/index.php'


def now():
    return datetime.now(ZoneInfo('Asia/Shanghai')).isoformat(timespec='milliseconds')


def run(universe, output):
    source=json.loads(Path(universe).read_text(encoding='utf-8'))
    if not source.get('complete'):
        raise ValueError('证券来源列表未完整下载；拒绝声称全市场覆盖')
    unique={}
    for row in source.get('items',[]):
        code=str(row.get('f12',''))
        name=str(row.get('f14',''))
        market=row.get('f13')
        if len(code)!=6 or not code.isdigit() or market not in (0,1):
            continue
        # Provider page includes historical PT and delisting names; keep ST
        # because this is batch API coverage, not the later investment filter.
        if name.upper().startswith('PT') or '退' in name:
            continue
        unique.setdefault(code, {'code':code,'name':name,'market':market})
    stocks=list(unique.values())
    out=Path(output)
    if out.exists():raise FileExistsError('报告已存在；不会覆盖')
    out.mkdir(parents=True)
    results=[]; device=str(uuid.uuid4())
    report={'started_at':now(),'source_captured_at':source.get('captured_at'),
            'source_expected':source.get('source_expected'),'source_received':source.get('received'),
            'eligible_sample_codes':len(stocks),'universe_note':'东方财富来源，排除PT/退市名称但未验证官方证券池、北交所或完整交易状态；仅测试样本完整率。',
            'endpoint':URL,'action':'UserSelectStock/RefreshStockList','anonymous':True,
            'policy':'严格串行，每档至多一次；档间至少3秒；失败、限流或严重截断停止；无重试',
            'tiers':results,'stopped_reason':None}
    try:
        sizes=[]
        for size in TIERS:
            n=min(size,len(stocks))
            if n and n not in sizes:sizes.append(n)
        for n in sizes:
            requested=[r['code'] for r in stocks[:n]]
            form=urllib.parse.urlencode({'a':'RefreshStockList','c':'UserSelectStock','PhoneOSNew':'1',
                  'DeviceID':device,'VerSion':'5.21.0.2','apiv':'w42','StockIDList':','.join(requested)}).encode()
            req=urllib.request.Request(URL,data=form,headers={'Content-Type':'application/x-www-form-urlencoded; charset=UTF-8',
                    'User-Agent':'MarketDataProbe/1.0','Accept':'application/json'})
            t=time.perf_counter()
            row={'requested':n,'started_at':now(),'request_bytes':len(form),'status':'unknown'}
            try:
                with urllib.request.urlopen(req,timeout=12) as response:
                    row['http_status']=response.status
                    raw=response.read(8*1024*1024+1)
                if len(raw)>8*1024*1024:raise ValueError('response_too_large')
                payload=json.loads(raw)
                rows=payload.get('StockList')
                row['business_code']=str(payload.get('errcode'))
                if row['http_status']!=200 or row['business_code']!='0' or not isinstance(rows,list):
                    raise ValueError('business_or_shape_failure')
                ret=[str(s.get('StockID') or '') for s in rows if isinstance(s,dict)]
                returned=set(ret)-{''}; wanted=set(requested)
                match=returned & wanted
                numeric_price=lambda item: isinstance(item.get('last_px'),(int,float)) and not isinstance(item.get('last_px'),bool) and item['last_px']>0
                positive={str(s.get('StockID')) for s in rows if isinstance(s,dict) and numeric_price(s)} & wanted
                row.update(status='ok',returned_rows=len(rows),matched_unique=len(match),
                    match_rate=round(len(match)/len(wanted),6),missing_codes=sorted(wanted-match),
                    unexpected_codes=sorted(returned-wanted),blank_or_missing_code_rows=sum(not s for s in ret),
                    duplicate_code_rows=len(ret)-sum(not x for x in ret)-len(returned),
                    positive_price_unique=len(positive),response_bytes=len(raw),
                    response_root_keys=list(payload.keys()),
                    stock_fields=sorted({k for s in rows if isinstance(s,dict) for k in s}),
                    time_fields=sorted({k for s in rows if isinstance(s,dict) for k in s if k.lower() in ('time','timestamp','trade_time','date','trade_date')}))
            except urllib.error.HTTPError as e:
                row.update(status='http_error',http_status=e.code)
            except (urllib.error.URLError,TimeoutError,OSError):
                row.update(status='network_or_timeout')
            except (ValueError,TypeError,KeyError):
                row.update(status='invalid_or_business_response')
            row['elapsed_seconds']=round(time.perf_counter()-t,4)
            results.append(row)
            print(json.dumps({k:v for k,v in row.items() if k not in ('missing_codes','unexpected_codes','stock_fields')},ensure_ascii=False),flush=True)
            if row['status']!='ok':
                report['stopped_reason']='请求失败或限流，停止测试';break
            if len(rows)<n*.9 or row['match_rate']<.9:
                report['stopped_reason']='返回不足请求量90%，可能受截断或源股票池质量影响，停止扩大批次';break
            if row['elapsed_seconds']>5:
                report['stopped_reason']='单次响应超过5秒，停止扩大批次';break
            time.sleep(3)
    finally:
        report['finished_at']=now()
        (out/'summary.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    return report


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--universe',required=True)
    p.add_argument('--output',required=True)
    args=p.parse_args()
    result=run(args.universe,args.output)
    raise SystemExit(1 if result['stopped_reason'] else 0)
