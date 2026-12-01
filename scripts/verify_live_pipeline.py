"""Bounded live-data check, plus an explicitly synthetic pipeline throughput run.

Does not run outside 09:30 as an opening stock recommendation. No SMTP use.
The synthetic run derives from demo fixtures, never relabels close data 09:35.
"""
import argparse
import json
import sys
import tempfile
import time
from pathlib import Path
from statistics import median
ROOT=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(ROOT))
from ashare_monitor.common import load_config, now, iso, write_json
from ashare_monitor.providers.kaipanla import KaipanlaProvider
from ashare_monitor.providers.demo import demo_snapshot
from ashare_monitor.storage import Store
from ashare_monitor.engine import run_engines

p=argparse.ArgumentParser(description=__doc__)
p.add_argument('--universe-date',required=True)
p.add_argument('--count',type=int,default=10)
p.add_argument('--output',required=True)
args=p.parse_args()
if not 1<=args.count<=30:p.error('count must be 1—30')
output=Path(args.output)
if output.exists():p.error('output exists; inspect it and use a new path')
cfg=load_config(str(ROOT/'config.live.json'));store=Store(cfg['data_dir']);provider=KaipanlaProvider(cfg,store)
result={'started_at':iso(now()),'metadata_date':args.universe_date,'live':[],'synthetic_pipeline':None}
try:
    provider.prepare(args.universe_date)
    # Work only with raw live discovery for another metadata date. Do not
    # request a fake asof or change actual quote timestamps for scoring.
    starts=[]
    for _ in range(args.count):
        started=time.perf_counter();starts.append(started)
        scan=provider.scan()
        store.save_scan(args.universe_date,scan,now())
        result['live'].append({'requested':scan['requested'],'matched':scan['matched'],
            'missing':scan['missing'],'request_seconds':scan['elapsed_seconds'],
            'including_raw_store_seconds':round(time.perf_counter()-started,4)})
        time.sleep(max(0,1-(time.perf_counter()-started)))
    intervals=[b-a for a,b in zip(starts,starts[1:])]
    result['live_timing']={'intervals_seconds':[round(x,4) for x in intervals],
        'median_seconds':round(median(intervals),4) if intervals else None,
        'max_seconds':round(max(intervals),4) if intervals else None}
    # Measure the actual storage + engine pipeline with 6000 marked fixtures.
    import copy
    from ashare_monitor.common import stamp
    fixture=demo_snapshot();original=fixture['stocks']
    fixture['stocks']=[]
    for i in range(6000):
        s=copy.deepcopy(original[i%len(original)]);s['code']='D%06d.MOCK'%(i+1);fixture['stocks'].append(s)
    fixture['market_coverage']={'expected':6000,'received':6000};fixture['relationships']=[]
    with tempfile.TemporaryDirectory() as folder:
        test_store=Store(folder)
        try:
            start=time.perf_counter();sid=test_store.snapshot(fixture,'demo');stored=time.perf_counter()
            report=run_engines(fixture,stamp(fixture['asof']),dict(cfg,provider='demo'));scored=time.perf_counter()
            test_store.save_report(report,'synthetic_pipeline_benchmark',sid);end=time.perf_counter()
            result['synthetic_pipeline']={'mode':'demo','stocks':6000,
                'raw_store_seconds':round(stored-start,4),'engine_seconds':round(scored-stored,4),
                'report_store_seconds':round(end-scored,4),'total_seconds':round(end-start,4)}
        finally:test_store.close()
    result['notes']=['Live section measures discovery plus raw scan storage, not fresh opening-time scoring.',
        'Synthetic section measures engine and full context storage, not real stock selection or historical backtesting.',
        'No official email or persistent daemon started.']
finally:
    provider.close();store.close();result['finished_at']=iso(now());write_json(output,result)
print(json.dumps(result,ensure_ascii=False,indent=2))
