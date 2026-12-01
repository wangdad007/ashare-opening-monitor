"""Deterministic, entirely fictional fixtures. Never a real stock recommendation."""
from copy import deepcopy
from datetime import timedelta
from ..common import at, iso, trade_day

DEMO_DAY = "2026-11-27"
PREVIOUS = "2026-11-26"


def demo_snapshot():
    cutoff = at(DEMO_DAY, "09:35:00")
    definitions = [
        ("星桥样本", "MAIN", 6.5, 3.8, "算力基础设施"),
        ("光联样本", "CHINEXT", 8.1, 3.1, "算力基础设施"),
        ("精工样本", "MAIN", 2.8, 2.5, "算力基础设施"),
        ("冷源样本", "STAR", 3.2, 2.3, "算力基础设施"),
        ("互连样本", "MAIN", 1.9, 2.1, "算力基础设施"),
        ("封板样本", "MAIN", 10.0, 4.2, "算力基础设施"),
        ("电驱样本", "BSE", 5.8, 3.2, "机器人执行器"),
        ("轴承样本", "MAIN", 2.6, 2.6, "机器人执行器"),
        ("传感样本", "STAR", 2.2, 2.2, "机器人执行器"),
        ("弱量样本", "MAIN", 1.2, 0.7, "算力基础设施"),
        ("同业无关样本", "MAIN", 2.4, 2.2, "家用电器"),
        ("ST排除样本", "MAIN", 5.0, 4.0, "算力基础设施"),
        ("新股排除样本", "CHINEXT", 9.0, 3.0, "算力基础设施"),
        ("停牌排除样本", "MAIN", 0.0, 0.0, "机器人执行器"),
        ("回落排除样本", "MAIN", 3.5, 3.0, "机器人执行器"),
        ("普通样本", "MAIN", -0.6, 0.8, "家用电器"),
    ]
    stocks = []
    days = ["2026-11-12", "2026-11-13", "2026-11-16", "2026-11-17", "2026-11-18",
            "2026-11-19", "2026-11-20", "2026-11-23", "2026-11-24", PREVIOUS]
    for index, (name, market, gain, ratio, concept) in enumerate(definitions):
        base = 10.0 + index
        limit = {"MAIN": .1, "CHINEXT": .2, "STAR": .2, "BSE": .3}[market]
        price = round(base * (1 + gain / 100), 2)
        bars = []
        for day, multiplier in ((PREVIOUS, 1.0), (DEMO_DAY, ratio)):
            for minute in range(5):
                start = at(day, "09:30:00") + timedelta(minutes=minute)
                fraction = (minute + 1) / 5
                change = gain * fraction if day == DEMO_DAY else .15 * fraction
                close = round(base * (1 + change / 100), 2)
                high = round(close * 1.001, 2)
                if index == 14 and day == DEMO_DAY and minute == 1:
                    high = round(base * 1.09, 2)
                volume = round(180000 * multiplier * (1 + minute * .12))
                bars.append({"start": iso(start), "end": iso(start + timedelta(minutes=1)),
                             "open": base if minute == 0 else close - .02, "close": close,
                             "high": high, "low": min(base, close, base if minute == 0 else close - .02), "volume": volume,
                             "amount": volume * close, "available_at": iso(start + timedelta(minutes=1))})
        current = [b for b in bars if b["start"][:10] == DEMO_DAY]
        stocks.append({
            "code": "D%06d.MOCK" % (index + 1), "name": name, "market": market,
            "industry": "演示电子设备", "eastmoney_concepts": [concept], "ths_concepts": [concept],
            "chains": ["演示服务器链" if index < 6 else "演示机械链"],
            "listing_date": "2026-11-25" if index == 12 else "2018-01-01",
            "st": index == 11, "suspended": index == 13, "delisted": False,
            "special_rules": False, "metadata_available_at": "2026-11-11T18:00:00+08:00",
            "quote": {"price": price, "pre_close": base, "open": base,
                      "upper_limit": round(base * (1 + limit), 2),
                      "high": max(b["high"] for b in current),
                      "volume": sum(b["volume"] for b in current), "amount": sum(b["amount"] for b in current),
                      "turnover_pct": 1.2 + index * .03, "timestamp": iso(cutoff), "available_at": iso(cutoff)},
            "minutes": bars,
            "daily": [{"date": d, "volume": 6000000 + j * 1500000, "amount": (6000000+j*1500000)*base,
                       "close": base * .98, "high": base * 1.015, "available_at": iso(at(d, "18:00:00"))}
                      for j, d in enumerate(days)],
            "fundamentals": {"total_mv": 8000000000 + index * 100000000,
                             "circulating_mv": 3000000000 + index * 100000000,
                             "free_float_shares": 100000000,
                             "shareholder_count": 18000, "shareholder_change_pct": -8,
                             "top10_float_ratio": 0.48, "report_period": "2026-09-30",
                             "published_at": "2026-10-28T18:00:00+08:00", "source": "虚构演示财务数据"},
            "fund_flow": {"net_inflow": 12000000 * max(ratio - 1, -.3), "kind": "vendor_estimate",
                          "source": "虚构演示估算，非交易所真实资金流", "timestamp": iso(cutoff), "available_at": iso(cutoff)},
            "catalysts": [{"title": "演示催化信息（虚构，不是真实公告）", "source": "合成测试数据",
                           "url": "https://example.invalid/demo-only", "strength": .8,
                           "published_at": "2026-11-27T08:30:00+08:00", "available_at": "2026-11-27T08:30:00+08:00"}],
            "events": [{"type": "演示持续拉升", "source": "合成测试数据", "available_at": iso(cutoff)}]
        })
    return {"schema_version": 1, "mode": "demo", "asof": iso(cutoff),
            "source": "完全虚构的确定性样本；非实时行情；不对应真实证券",
            "environment": "synthetic_test", "market_coverage": {"expected": len(stocks), "received": len(stocks)},
            "calendar": [{"date": DEMO_DAY, "is_open": True, "previous": PREVIOUS}],
            "stocks": stocks,
            "relationships": [{"a": stocks[0]["code"], "b": stocks[3]["code"], "kind": "supply_chain",
                               "weight": .95, "description": "虚构的服务器液冷上下游关系",
                               "source": "合成测试关系，不代表真实业务", "published_at": "2026-11-01T00:00:00+08:00"}]}


def demo_outcomes(snapshot):
    day = snapshot["asof"][:10]
    rows = []
    for index, stock in enumerate(snapshot["stocks"]):
        quote = stock["quote"]
        price = quote["price"]
        bars = []
        for n in range(3):
            start = at(day, ["09:36:00", "10:00:00", "14:59:00"][n])
            high = quote["upper_limit"] if index in (0, 1, 5) and n >= 1 else min(quote["upper_limit"] - .01, price * (1.01 + .015*n))
            bars.append({"start": iso(start), "end": iso(start + timedelta(minutes=1)),
                         "open": price, "high": round(high, 2), "low": round(price * (.99 - n * .003), 2), "close": round(price * 1.01, 2)})
        rows.append({"code": stock["code"], "day": day, "complete_session": True,
                     "end": iso(at(day, "15:00:00")), "bars": bars})
    return {"mode": "demo", "source": "虚构的稀疏结果路径，仅验证评估代码；不是历史回测", "stocks": rows}


class DemoProvider:
    name = "demo"
    def __init__(self, cfg, store):
        pass
    def calendar(self, day):
        return trade_day(demo_snapshot()["calendar"], day)
    def prepare(self, day):
        return {"status": "demo", "warning": "仅合成测试；没有下载实际行情"}
    def snapshot(self, asof=None):
        return deepcopy(demo_snapshot())
    def probe(self):
        return {"mode": "demo", "status": "synthetic_only", "live_verified": False}
