"""15-second bounded check of the production bulk stream; no SMTP or daemon install."""
import argparse
import json
import sys
import threading
import time
from pathlib import Path
from statistics import median
ROOT=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(ROOT))
from ashare_monitor.common import load_config,now,iso,stamp,write_json
from ashare_monitor.providers.kaipanla import KaipanlaProvider
from ashare_monitor.storage import Store
p=argparse.ArgumentParser(description=__doc__)
p.add_argument('--date',required=True);p.add_argument('--output',required=True)
a=p.parse_args();out=Path(a.output)
if out.exists():p.error('output exists; choose a new path')
cfg=load_config(str(ROOT/'config.live.json'));store=Store(cfg['data_dir']);provider=KaipanlaProvider(cfg,store)
result={'started_at':iso(now()),'metadata_date':a.date,'duration_seconds':15,'scans':[]}
try:
    provider.prepare(a.date);provider.start_stream(a.date)
    # No consumer during this interval: emulate a busy scoring/store thread.
    threading.Event().wait(15)
    provider.stop_stream(wait=True)
    # stop_stream persists the complete received queue on the main thread.
    rows=store.db.execute('SELECT received_at,payload FROM scans WHERE received_at>=? ORDER BY id',
        (result['started_at'],)).fetchall()
    for row in rows:
        data=json.loads(row['payload'])
        if data.get('stream_id')==provider.stream_id:
            result['scans'].append({'received_at':data['received_at'],'requested':data['requested'],
                'matched':data['matched'],'elapsed_seconds':data['elapsed_seconds']})
    times=[stamp(r['received_at']) for r in result['scans']]
    intervals=[(b-a).total_seconds() for a,b in zip(times,times[1:])]
    result['received_intervals_seconds']=intervals
    result['median_received_interval_seconds']=median(intervals) if intervals else None
    result['max_received_interval_seconds']=max(intervals) if intervals else None
    result['error']=provider.stream_error
    result['notice']='Actual network stream while scoring consumer is paused; after-market result, not opening SLA or full minute coverage.'
finally:
    provider.close();store.close();result['finished_at']=iso(now());write_json(out,result)
print(json.dumps(result,ensure_ascii=False,indent=2))
