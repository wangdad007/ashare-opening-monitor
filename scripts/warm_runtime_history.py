"""Bounded history recovery for the already installed, preview-only runtime.

Loads no downloaded Python, prints no environment values, and never sends mail.
Completed cache entries are reused; failed suppliers get a five-minute cooldown.
"""
import argparse
import json
import sys
import time
from datetime import timedelta
from pathlib import Path

ROOT=Path(__file__).resolve().parent.parent
p=argparse.ArgumentParser(description=__doc__)
p.add_argument('--date',required=True)
p.add_argument('--minutes',type=int,default=70,help='总时间上限，1—120分钟')
a=p.parse_args()
if not 1<=a.minutes<=120:p.error('minutes须在1—120')
runtime=Path.home()/'Library/Application Support/AshareOpeningMonitor'
if not (runtime/'config.live.json').is_file():p.error('未发现已批准安装的运行目录')
sys.path.insert(0,str(runtime))
from ashare_monitor.common import load_config,load_env,now,iso,at,write_json,DataError
from ashare_monitor.providers.kaipanla import KaipanlaProvider
from ashare_monitor.storage import Store

load_env(runtime/'.env')
cfg=load_config(runtime/'config.live.json')
if cfg['email'].get('enabled'):p.error('该维护脚本仅用于正式邮件关闭的运行副本')
if a.date<now().date().isoformat():p.error('不为过去交易日回填当前资料')
deadline=now()+timedelta(minutes=a.minutes)
if now().date().isoformat()==a.date:
    if now()>=at(a.date,'09:20:00'):p.error('当日开盘预热截止已过；不在交易窗口启动长历史任务')
    deadline=min(deadline,at(a.date,'09:20:00'))
result={'day':a.date,'started_at':iso(now()),'deadline':iso(deadline),'rounds':[],'all_market_history_complete':False}
path=ROOT/'reports'/('history-recovery-'+a.date+'.json')
while now()<deadline and len(result['rounds'])<4:
    store=Store(cfg['data_dir']);provider=KaipanlaProvider(cfg,store)
    try:
        report=provider.warm_history(a.date,stop_before=deadline)
        coverage=provider.history_coverage(a.date)
        write_json(Path(cfg['reports_dir'])/('history-coverage-'+a.date+'.json'),coverage)
        result['rounds'].append(report)
        result['coverage']={k:v for k,v in coverage.items() if k!='stocks'}
        result['all_market_history_complete']=coverage['all_market_history_complete']
        result['updated_at']=iso(now())
        write_json(path,result)
        print(json.dumps({'round':len(result['rounds']),**result['coverage']},ensure_ascii=False),flush=True)
    except DataError as exc:
        result['rounds'].append({'error':str(exc)})
        write_json(path,result)
    finally:
        provider.close();store.close()
    if result['all_market_history_complete']:break
    wait=min(300,max(0,(deadline-now()).total_seconds()))
    if wait:time.sleep(wait)
result['status']='complete' if result['all_market_history_complete'] else 'incomplete_after_bounded_recovery'
result['finished_at']=iso(now());write_json(path,result)
print(json.dumps({'status':result['status'],'report':str(path)},ensure_ascii=False),flush=True)
