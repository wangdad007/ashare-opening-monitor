"""Bounded anonymous read probe: 152 ladder requests or <=482 hold requests; <=8/s, <=8 in flight.

Does not import or run the downloaded crawler. Uses one fixed protocol DeviceID
per run, no account, Token, cookies, retry, proxy rotation, or access-control bypass.
Stops escalation on any HTTP/business/data error. This is NOT a saturation test.
"""
import argparse
import concurrent.futures
import hashlib
import json
import os
import statistics
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

URL = "https://apphwhq.longhuvip.com/w1/api/index.php"
SYMBOLS = ("600000", "002498", "600036", "601318", "000001", "000002", "000063", "300059",
           "688981", "000333", "600519", "601899", "688012", "300750", "002415", "300124")
TIERS = ((1, 1, 10), (2, 2, 20), (4, 4, 40), (8, 8, 80))
TZ = ZoneInfo("Asia/Shanghai")


def stamp():
    return datetime.now(TZ).isoformat(timespec="milliseconds")


def percentile(values, p):
    if not values:
        return None
    ordered = sorted(values)
    point = (len(ordered)-1) * p
    lo, hi = int(point), min(len(ordered)-1, int(point)+1)
    return ordered[lo] + (ordered[hi]-ordered[lo])*(point-lo)


def summary(rows, elapsed):
    valid = [r for r in rows if r["valid_data"]]
    times = [r["latency_seconds"] for r in rows]
    return {"requests": len(rows), "valid_responses": len(valid),
            "success_rate": len(valid)/len(rows) if rows else 0,
            "window_seconds": round(elapsed, 3),
            "successful_rps": round(len(valid)/elapsed, 3) if elapsed else 0,
            "latency_p50_ms": round(percentile(times, .5)*1000, 2) if times else None,
            "latency_p95_ms": round(percentile(times, .95)*1000, 2) if times else None,
            "latency_max_ms": round(max(times)*1000, 2) if times else None,
            "http_statuses": {str(code): sum(r["http_status"]==code for r in rows)
                              for code in sorted({r["http_status"] for r in rows}, key=str)},
            "business_codes": sorted({str(r.get("business_code")) for r in rows}),
            "server_dates": sorted({str(r.get("server_date")) for r in rows}),
            "trend_field_counts": sorted({n for r in rows for n in r.get("trend_field_counts", [])}),
            "stocks": len({r["stock"] for r in rows}), "bytes_received": sum(r["bytes"] for r in rows)}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Probe:
    def __init__(self, folder):
        self.folder = folder
        self.device = str(uuid.uuid4())
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.sequence = 0
        self.in_flight = 0
        self.peak = 0

    def fetch(self, stock, phase, save_raw=False):
        with self.lock:
            self.sequence += 1
            sequence = self.sequence
            self.in_flight += 1
            self.peak = max(self.peak, self.in_flight)
        row = {"sequence": sequence, "phase": phase, "stock": stock,
               "started_at": stamp(), "http_status": None, "bytes": 0,
               "valid_data": False, "error": None}
        started = time.perf_counter()
        body = urllib.parse.urlencode({"a": "GetStockTrendIncremental", "c": "StockL2Data",
            "Type": "0", "StockID": stock, "PhoneOSNew": "1", "DeviceID": self.device,
            "VerSion": "5.21.0.2", "apiv": "w42"}).encode()
        request = urllib.request.Request(URL, data=body, headers={
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "User-Agent": "MarketDataProbe/1.0", "Accept": "application/json"})
        try:
            # Default verified TLS and existing environment/system proxy settings.
            opener = urllib.request.build_opener(NoRedirect())
            with opener.open(request, timeout=5) as response:
                row["http_status"] = response.status
                raw = response.read(4*1024*1024+1)
            row["bytes"] = len(raw)
            if len(raw)>4*1024*1024:
                raise ValueError("response_too_large")
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("not_object")
            row["business_code"] = str(data.get("errcode"))
            server_date = next((data[k] for k in ("day", "date", "Day", "Date") if data.get(k)), None)
            row["server_date"] = server_date
            trend = data.get("trend")
            if row["business_code"] != "0":
                row["error"] = "business_error"
            elif not isinstance(trend, list) or not trend:
                row["error"] = "empty_or_invalid_trend"
            elif not all(isinstance(item, list) and len(item)>=5 for item in trend):
                row["error"] = "malformed_trend"
            elif not server_date:
                row["error"] = "missing_server_date"
            else:
                # Verify nonempty records, chronological labels, and price/volume
                # scalars; this does not establish their financial semantics.
                labels = [item[0] for item in trend]
                for item in trend:
                    if not isinstance(item[0], str) or len(item[0]) != 5:
                        raise ValueError("invalid_time")
                    if float(item[1])<=0 or float(item[3])<0:
                        raise ValueError("invalid_price_or_volume")
                if labels != sorted(labels):
                    raise ValueError("unsorted_trend")
                row.update(valid_data=True, trend_rows=len(trend),
                    trend_field_counts=sorted({len(item) for item in trend}),
                    first_time=trend[0][0], last_time=trend[-1][0],
                    trend_sha256=hashlib.sha256(json.dumps(trend,separators=(",", ":")).encode()).hexdigest(),
                    response_stock=str(data.get("code")) if data.get("code") is not None else None)
            if save_raw:
                (self.folder/("preflight_"+stock+".json")).write_bytes(raw)
        except urllib.error.HTTPError as exc:
            row.update(http_status=exc.code, error="http_error")
            retry = exc.headers.get("Retry-After")
            row["retry_after_present"] = bool(retry)
        except (urllib.error.URLError, TimeoutError, OSError):
            row["error"] = "network_or_timeout"
        except (ValueError, TypeError, KeyError, IndexError, OverflowError):
            row["error"] = "invalid_json_or_fields"
        finally:
            row["latency_seconds"] = round(time.perf_counter()-started, 6)
            row["finished_at"] = stamp()
            if not row["valid_data"]:
                self.stop.set()
            with self.lock:
                self.in_flight -= 1
                with (self.folder/"requests.jsonl").open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(row, ensure_ascii=False)+"\n")
        return row

    def tier(self, rps, concurrency, count):
        name = "%srps" % rps
        started = time.perf_counter()
        self.peak = 0
        rows, futures = [], set()
        next_dispatch = started
        with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
            for index in range(count):
                if self.stop.is_set():
                    break
                while len(futures)>=concurrency:
                    done, futures = concurrent.futures.wait(futures, return_when=concurrent.futures.FIRST_COMPLETED)
                    rows.extend(f.result() for f in done)
                    if self.stop.is_set():
                        break
                if self.stop.is_set():
                    break
                delay = max(0, next_dispatch-time.perf_counter())
                if self.stop.wait(delay):
                    break
                next_dispatch = time.perf_counter()+1/rps
                futures.add(pool.submit(self.fetch, SYMBOLS[index%len(SYMBOLS)], name))
            rows.extend(f.result() for f in concurrent.futures.as_completed(futures))
        if not self.stop.is_set():
            self.stop.wait(max(0,count/rps-(time.perf_counter()-started)))
        elapsed = time.perf_counter()-started
        return dict(summary(rows, elapsed), target_rps=rps, concurrency_cap=concurrency,
                    observed_peak_in_flight=self.peak, intended_requests=count,
                    completed_full_tier=len(rows)==count and not self.stop.is_set())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, help="New, nonexisting output directory")
    parser.add_argument("--hold-rps", type=int, choices=(1,2,4,8), help="One sustained tier instead of the ladder")
    parser.add_argument("--hold-seconds", type=int, default=60, help="Hold duration, 10..60 seconds")
    args = parser.parse_args()
    if not 10<=args.hold_seconds<=60:
        parser.error("hold-seconds must be between 10 and 60")
    tiers = ((args.hold_rps,args.hold_rps,args.hold_rps*args.hold_seconds),) if args.hold_rps else TIERS
    folder = Path(args.output).resolve()
    folder.mkdir(parents=True, exist_ok=False)
    probe = Probe(folder)
    report = {"started_at": stamp(), "endpoint": URL, "api_action": "StockL2Data/GetStockTrendIncremental",
        "anonymous": True, "account_credentials_sent": False, "method": "paced_thread_pool",
        "client": "Python stdlib urllib; new connection per request; no retry; TLS verified",
        "proxy_configured": bool(urllib.request.getproxies()), "max_rps": 8, "max_concurrency": 8,
        "hard_request_budget": 2+sum(count for _,_,count in tiers),
        "probe_mode": "hold" if args.hold_rps else "ladder", "preflight": [], "tiers": [],
        "limitations": ["Off-market short test, not opening-time validation or a maximum-capacity test.",
                        "No claim that anonymous access is permanent or that all stocks/fields are covered.",
                        "Repeated stock queries may be served from upstream caches.",
                        "Date/shape checks do not establish volume units, closed-minute semantics, OHLC, or fund-flow accuracy."]}
    try:
        for stock in SYMBOLS[:2]:
            result=probe.fetch(stock,"preflight",save_raw=True)
            report["preflight"].append(result)
            print(json.dumps({"preflight_stock":stock,"valid":result["valid_data"],"latency_ms":result["latency_seconds"]*1000,"date":result.get("server_date"),"fields":result.get("trend_field_counts")},ensure_ascii=False),flush=True)
            if probe.stop.is_set():
                break
            probe.stop.wait(1)
        if not probe.stop.is_set():
            for rps,concurrency,count in tiers:
                result=probe.tier(rps,concurrency,count)
                report["tiers"].append(result)
                print(json.dumps(result,ensure_ascii=False),flush=True)
                if probe.stop.is_set():
                    break
                probe.stop.wait(2)
    finally:
        report["finished_at"]=stamp()
        report["requests_sent"]=probe.sequence
        report["stopped_on_error"]=probe.stop.is_set()
        passed=[x["target_rps"] for x in report["tiers"] if x["completed_full_tier"] and x["success_rate"]==1]
        report["highest_completed_short_tier_rps"]=max(passed) if passed else None
        (folder/"summary.json").write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
        print("Result saved to",folder/"summary.json",flush=True)
    return 1 if probe.stop.is_set() else 0


if __name__=="__main__":
    raise SystemExit(main())
