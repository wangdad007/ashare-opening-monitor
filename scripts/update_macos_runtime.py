"""Synchronize code to the previously installed runtime without replacing data or secrets."""
import argparse
import hashlib
import json
import shutil
import subprocess
from pathlib import Path
ROOT=Path(__file__).resolve().parent.parent
p=argparse.ArgumentParser(description=__doc__)
p.add_argument('--restart',action='store_true',help='同步代码后重启已批准的本机服务')
a=p.parse_args()
record=ROOT/'reports'/'macos-service-install.json'
if not record.is_file():p.error('找不到本项目安装记录，不操作其他服务')
installed=json.loads(record.read_text());runtime=Path(installed['runtime'])
expected=Path.home()/'Library'/'Application Support'/'AshareOpeningMonitor'
if runtime!=expected or not (runtime/'config.live.json').is_file():p.error('运行目录与安装记录不匹配')
changed=[]
for source in (ROOT/'ashare_monitor').rglob('*'):
    if not source.is_file() or '__pycache__' in source.parts:continue
    relative=source.relative_to(ROOT);target=runtime/relative
    old=target.read_bytes() if target.exists() else None
    data=source.read_bytes()
    if old!=data:
        target.parent.mkdir(parents=True,exist_ok=True)
        shutil.copy2(source,target);changed.append(str(relative))
print(json.dumps({'updated_code':changed,'data_and_env_unchanged':True},ensure_ascii=False,indent=2))
if a.restart:
    import os
    subprocess.run(['launchctl','kickstart','-k','gui/%d/local.ashare.opening-monitor'%os.getuid()],check=True)
