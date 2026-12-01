"""Render only. Does not install a service, send mail, or read secrets."""
import argparse
import os
import plistlib
import sys
from pathlib import Path

p = argparse.ArgumentParser(description="生成当前项目的 macOS launchd 配置（不安装）")
p.add_argument("--python", default=sys.executable)
p.add_argument("--output", required=True)
p.add_argument("--config",default="config.live.json",help="默认使用匿名真实组合源配置")
args = p.parse_args()
project = Path(__file__).resolve().parent.parent
python = Path(args.python).resolve()
if not python.is_file() or not os.access(python, os.X_OK):
    p.error("Python 路径不存在或不可执行")
(project/"data").mkdir(exist_ok=True)
config=(project/args.config).resolve()
if not config.is_file():p.error("配置文件不存在")
argv=[str(python),"-m","ashare_monitor","--config",str(config)]
if (project/".env").is_file():argv += ["--env-file",str(project/".env")]
argv += ["daemon"]
payload = {
    "Label": "local.ashare.opening-monitor",
    "ProgramArguments": argv,
    "WorkingDirectory": str(project), "RunAtLoad": True, "KeepAlive": True,
    "ThrottleInterval": 60,
    "StandardOutPath": str(project/"data"/"launchd.stdout.log"),
    "StandardErrorPath": str(project/"data"/"launchd.stderr.log"),
    "ProcessType": "Background", "EnvironmentVariables": {"PYTHONUNBUFFERED": "1", "TZ": "Asia/Shanghai"},
}
out = Path(args.output).expanduser().resolve()
if out.exists():
    p.error("输出文件已经存在，请先查看并选择新的输出文件；不会静默覆盖")
out.parent.mkdir(parents=True, exist_ok=True)
with out.open("wb") as stream:
    plistlib.dump(payload,stream)
print("已生成（未安装）：",out)
