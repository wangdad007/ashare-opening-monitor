"""Fetch a bounded, paginated public stock-code sample, one request per second.

The resulting provider list is not a certified exchange universe. Records remain
unfiltered so inactive, special-status, and unexpected instruments can be audited.
"""
import argparse
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

p=argparse.ArgumentParser()
p.add_argument('--output',required=True)
args=p.parse_args()
out=Path(args.output)
if out.exists():p.error('输出已存在；不会覆盖')
out.parent.mkdir(parents=True,exist_ok=True)
base='https://push2.eastmoney.com/api/qt/clist/get'
items=[]; pages=[]; expected=None; interrupted=None
for pn in range(1,61):
    params={'pn':str(pn),'pz':'100','po':'1','np':'1','fltt':'2','invt':'2','fid':'f12',
            'fs':'m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048','fields':'f12,f13,f14'}
    req=urllib.request.Request(base+'?'+urllib.parse.urlencode(params),headers={'User-Agent':'MarketDataProbe/1.0','Accept':'application/json'})
    start=time.monotonic()
    try:
        with urllib.request.urlopen(req,timeout=10) as response:
            payload=json.loads(response.read(1024*1024));http=response.status
        body=payload.get('data') or {}; rows=body.get('diff')
        if http!=200 or payload.get('rc')!=0 or not isinstance(rows,list) or not isinstance(body.get('total'),int):
            interrupted='invalid_response';break
        if expected is not None and body['total']!=expected:
            interrupted='total_changed';break
        expected=body['total']
        keys={(str(r.get('f13')),str(r.get('f12'))) for r in rows if isinstance(r,dict)}
        existing={(str(r.get('f13')),str(r.get('f12'))) for r in items}
        if len(keys)!=len(rows) or keys & existing:
            interrupted='duplicate_or_invalid_page';break
        items.extend(rows)
        pages.append({'page':pn,'count':len(rows),'seconds':round(time.monotonic()-start,4)})
        if len(items)>=expected or len(rows)<100: break
    except urllib.error.HTTPError as e:
        interrupted='http_%s'%e.code;break
    except (urllib.error.URLError,TimeoutError,OSError,ValueError):
        interrupted='network_or_json_error';break
    time.sleep(max(0,1-(time.monotonic()-start)))
result={'source':'东方财富公开列表，仅用于生成测试证券代码，非交易所权威上市证券名录',
        'captured_at':datetime.now(ZoneInfo('Asia/Shanghai')).isoformat(timespec='seconds'),
        'source_expected':expected,'received':len(items),'complete':expected is not None and len(items)==expected and interrupted is None,
        'stopped_reason':interrupted,'pages':pages,'items':items}
out.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
print(json.dumps({k:v for k,v in result.items() if k not in ('items','pages')},ensure_ascii=False,indent=2))
raise SystemExit(0 if result['complete'] else 1)
