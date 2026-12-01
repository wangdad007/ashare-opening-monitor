"""Public reachability checks only; never bypasses access controls or loads credentials."""
import argparse
import json
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

p=argparse.ArgumentParser()
p.add_argument("--output",required=True)
args=p.parse_args()
checks=[]
for name,url in (("eastmoney_public_site","https://www.eastmoney.com"),("ths_public_site","https://www.10jqka.com.cn")):
    started=time.monotonic()
    try:
        req=urllib.request.Request(url,headers={"User-Agent":"MarketResearchClient/1.0"},method="HEAD")
        with urllib.request.urlopen(req,timeout=15) as res:
            status=res.status
        checks.append({"name":name,"url":url,"http_status":status,"latency_seconds":round(time.monotonic()-started,3),
                       "scope":"public_website_reachability_only","licensed_api_verified":False})
    except (urllib.error.URLError,TimeoutError,OSError):
        checks.append({"name":name,"url":url,"status":"connection_failed","licensed_api_verified":False})
body=json.dumps({"api_name":"trade_cal","token":"","params":{"exchange":"SSE","start_date":"20261127","end_date":"20261130"},"fields":"cal_date,is_open,pretrade_date"}).encode()
try:
    req=urllib.request.Request("https://api.tushare.pro",data=body,headers={"User-Agent":"MarketResearchClient/1.0","Content-Type":"application/json"})
    with urllib.request.urlopen(req,timeout=15) as res:
        data=json.load(res)
    checks.append({"name":"tushare_trade_cal_without_token","url":"https://api.tushare.pro","api_code":data.get("code"),
                   "status":"authentication_required" if data.get("code") else "unexpected_response", "licensed_api_verified":False})
except (urllib.error.URLError,TimeoutError,OSError,ValueError):
    checks.append({"name":"tushare_trade_cal_without_token","status":"connection_failed","licensed_api_verified":False})
report={"checked_at":datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds"),"checks":checks,
        "notice":"网站可达不证明拥有实时行情、分钟、板块、异动、涨停池或Level-2权限。未配置任何凭据，没有下载真实证券数据。"}
target=Path(args.output)
if target.exists():p.error("输出已存在；请查看旧报告并选择新文件名")
target.parent.mkdir(parents=True,exist_ok=True)
target.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
print(json.dumps(report,ensure_ascii=False,indent=2))
