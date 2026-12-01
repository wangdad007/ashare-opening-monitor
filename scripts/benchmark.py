"""CPU-only benchmark with 6000 fictional records. No live API or credentials."""
import argparse
import copy
import json
import sys
import time
from pathlib import Path
ROOT=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(ROOT))
from ashare_monitor.common import load_config,stamp
from ashare_monitor.engine import run_engines
from ashare_monitor.providers.demo import demo_snapshot
p=argparse.ArgumentParser()
p.add_argument("--output",required=True)
args=p.parse_args()
snapshot=demo_snapshot()
original=snapshot["stocks"]
snapshot["stocks"]=[]
for i in range(6000):
    stock=copy.deepcopy(original[i%len(original)])
    stock["code"]="D%06d.MOCK"%(i+1)
    snapshot["stocks"].append(stock)
snapshot["market_coverage"]={"expected":6000,"received":6000}
snapshot["relationships"]=[]
start=time.perf_counter()
report=run_engines(snapshot,stamp(snapshot["asof"]),load_config(str(ROOT/"config.json")))
seconds=time.perf_counter()-start
result={"mode":"synthetic_cpu_benchmark","records":6000,"engine_seconds":round(seconds,3),
        "eligible":report["eligible_stocks"],"triggers":report["trigger_count"],"sector_leaders":report["sector_leader_count"],
        "output_A":len(report["engines"]["A"]),"output_B":len(report["engines"]["B"]),
        "notice":"仅CPU合成样本性能，不含HTTP、磁盘、供应商限频、真实题材图谱和实际市场延迟，不代表生产SLA。"}
out=Path(args.output)
if out.exists():p.error("输出已存在，请先查看并选择新文件名")
out.parent.mkdir(parents=True,exist_ok=True)
out.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding="utf-8")
print(json.dumps(result,ensure_ascii=False,indent=2))
