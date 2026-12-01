"""Install this app as a per-user LaunchAgent after explicit user approval.

The runtime lives outside Downloads to avoid macOS privacy restrictions. This
script refuses to replace any existing runtime or LaunchAgent. No mail is sent.
"""
import argparse
import json
import os
import plistlib
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT=Path(__file__).resolve().parent.parent
p=argparse.ArgumentParser(description=__doc__)
p.add_argument('--install',action='store_true',help='用户已明确选择本机后台部署时使用')
a=p.parse_args()
if sys.platform!='darwin':p.error('macOS only')
if not a.install:p.error('必须先获得用户后台部署确认，再传 --install')
os.umask(0o077)
runtime=Path.home()/'Library'/'Application Support'/'AshareOpeningMonitor'
agent=Path.home()/'Library'/'LaunchAgents'/'local.ashare.opening-monitor.plist'
if runtime.exists():p.error('运行目录已存在，先检查内容后再决定如何更新：'+str(runtime))
if agent.exists():p.error('LaunchAgent已存在，不覆盖：'+str(agent))
probe=subprocess.run(['launchctl','print','gui/%d/local.ashare.opening-monitor'%os.getuid()],capture_output=True)
if probe.returncode==0:p.error('同名服务已经装载，不创建重复进程')
runtime.mkdir(parents=True)
shutil.copytree(ROOT/'ashare_monitor',runtime/'ashare_monitor',ignore=shutil.ignore_patterns('__pycache__','*.pyc'))
for folder in ('data','reports'):(runtime/folder).mkdir()
config=json.loads((ROOT/'config.live.json').read_text(encoding='utf-8'))
config['provider']='kaipanla';config['email']['enabled']=False
vendor=ROOT/config['kaipanla']['vendor_universe_file']
if vendor.is_file():
    shutil.copy2(vendor,runtime/'data'/'vendor-universe.json')
    config['kaipanla']['vendor_universe_file']='data/vendor-universe.json'
reference=ROOT/'data'/'reference.json'
if reference.is_file():shutil.copy2(reference,runtime/'data'/'reference.json')
(runtime/'config.live.json').write_text(json.dumps(config,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
# A consistent online backup includes WAL changes, unlike copying just the db.
original=ROOT/'data'/'monitor.sqlite3'
if original.is_file():
    src=sqlite3.connect(str(original));dst=sqlite3.connect(str(runtime/'data'/'monitor.sqlite3'))
    try:src.backup(dst)
    finally:dst.close();src.close()
env=ROOT/'.env'
if env.is_file():shutil.copy2(env,runtime/'.env')
else:(runtime/'.env').write_text('# 本机服务环境；仅在此文件填写SMTP凭据，不要发到聊天中。\n',encoding='utf-8')
os.chmod(runtime/'.env',0o600)
payload={'Label':'local.ashare.opening-monitor',
    'ProgramArguments':[sys.executable,'-m','ashare_monitor','--config',str(runtime/'config.live.json'),
                        '--env-file',str(runtime/'.env'),'daemon'],
    'WorkingDirectory':str(runtime),'RunAtLoad':True,'KeepAlive':True,'ThrottleInterval':60,
    'StandardOutPath':str(runtime/'data'/'launchd.stdout.log'),
    'StandardErrorPath':str(runtime/'data'/'launchd.stderr.log'),
    'EnvironmentVariables':{'PYTHONUNBUFFERED':'1','TZ':'Asia/Shanghai'},'ProcessType':'Background'}
agent.parent.mkdir(parents=True,exist_ok=True)
with agent.open('xb') as stream:plistlib.dump(payload,stream)
subprocess.run(['plutil','-lint',str(agent)],check=True)
loaded=subprocess.run(['launchctl','bootstrap','gui/%d'%os.getuid(),str(agent)],capture_output=True,text=True)
record={'runtime':str(runtime),'launch_agent':str(agent),'email_enabled':False,'loaded':loaded.returncode==0,
        'note':'已复制代码和一致性数据库备份；源码目录不是运行目录。修改后需在维护窗口同步运行副本并重启。'}
(ROOT/'reports'/'macos-service-install.json').write_text(json.dumps(record,ensure_ascii=False,indent=2),encoding='utf-8')
print(json.dumps(record,ensure_ascii=False,indent=2))
if loaded.returncode:
    print('launchctl装载失败；保留文件供检查，未宣称后台已运行：'+loaded.stderr,file=sys.stderr)
    raise SystemExit(1)
