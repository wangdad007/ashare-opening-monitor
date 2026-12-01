"""Point-in-time features and two independent, explainable 100-point models.

Scores are heuristic research ranks, NOT calibrated probabilities.
All fractions are [0,1]; prices in CNY, volume in shares, amount/cap in CNY.
"""
import math
import re
from datetime import date, timedelta
from .common import DataError, at, clamp, iso, number, stamp, trade_day, listing_age

A_WEIGHTS = {"价格异动": 20, "成交量异动": 25, "板块共振": 20, "资金流入": 15, "市值筹码": 10, "消息催化": 10}
B_WEIGHTS = {"概念产业链关联": 30, "板块强度": 25, "价格跟随": 20, "量能资金": 15, "空间流动性": 10}
MARKETS = {"MAIN": "主板", "CHINEXT": "创业板", "STAR": "科创板", "BSE": "北交所"}
# Ownership/index/listing-state buckets are not evidence of shared business.
GENERIC_CONCEPTS = {'QFII重仓','基金重仓','保险重仓','券商重仓','社保重仓','信托重仓',
    '本月解禁','超大盘','含B股','含H股','含GDR','ST板块','准ST股','未股改',
    '三板精选','科创50','央企50','业绩预升','业绩预降','股权激励'}


def slope(values):
    if len(values) < 2:
        return None
    mean_x = (len(values) - 1) / 2
    mean_y = sum(values) / len(values)
    denom = sum((i - mean_x) ** 2 for i in range(len(values)))
    return sum((i-mean_x)*(y-mean_y) for i, y in enumerate(values)) / denom


def ratio(a, b):
    return a / b if number(a) and number(b) and b > 0 else None


def known(item, cutoff, field="available_at"):
    return bool(item and item.get(field) and stamp(item[field]) <= cutoff)


def mixed(parts):
    """Do not fabricate or silently redistribute missing subcomponent weights."""
    points = sum(weight * clamp(value) for weight, value in parts if value is not None)
    coverage = sum(weight for weight, value in parts if value is not None)
    return points, coverage


def rated(weights, components):
    breakdown, confidence, total = {}, 0.0, 0.0
    for name, maximum in weights.items():
        value, coverage = components.get(name, (0, 0))
        earned = maximum * value
        total += earned
        confidence += maximum * coverage
        breakdown[name] = {"points": round(earned, 2), "maximum": maximum, "coverage": round(coverage, 3)}
    return {"score": round(total, 2), "confidence": round(confidence / 100, 3), "breakdown": breakdown}


def validate_snapshot(snapshot, cutoff, cfg):
    if not isinstance(snapshot, dict) or snapshot.get("schema_version") != 1:
        raise DataError("不支持的行情快照版本；必须为 schema_version=1")
    if snapshot.get("mode") not in ("demo", "live") or not snapshot.get("source"):
        raise DataError("行情必须明确声明 demo/live 以及来源")
    asof = stamp(snapshot.get("asof"))
    if asof > cutoff:
        raise DataError("快照晚于决策时间，拒绝未来数据泄漏")
    if (cutoff - asof).total_seconds() > cfg["max_quote_age_seconds"]:
        raise DataError("快照已过期；拒绝用陈旧数据生成正常候选")
    day = cutoff.date().isoformat()
    if not at(day, "09:30:00") <= cutoff <= at(day, "09:35:00"):
        raise DataError("选股决策时间必须位于北京时间 09:30—09:35，不能用盘后行情冒充开盘信号")
    if asof.date().isoformat() != day:
        raise DataError("行情日期与决策日不一致")
    calendar = trade_day(snapshot.get("calendar", []), day)
    if not calendar["is_open"]:
        raise DataError("当日为交易所休市日，不执行选股")
    stocks = snapshot.get("stocks", [])
    if not isinstance(stocks, list):
        raise DataError("stocks 必须为列表")
    codes = [item.get("code") for item in stocks if isinstance(item, dict)]
    if len(codes) != len(stocks) or None in codes or len(set(codes)) != len(codes):
        raise DataError("股票池含重复代码或无效记录")
    expected = snapshot.get("market_coverage", {}).get("expected")
    if not number(expected) or expected <= 0 or expected < len(stocks):
        raise DataError("缺少可信的全市场预期覆盖数量")
    coverage = len(stocks) / expected
    if coverage < cfg["min_market_coverage"]:
        raise DataError("全市场覆盖不足：%.1f%%，最低要求 %.1f%%" % (100*coverage, 100*cfg["min_market_coverage"]))
    return day, calendar["previous"], coverage


def eligible(stock, cutoff, cfg, demo=False):
    if not isinstance(stock.get("name"), str) or not stock["name"]:
        return "名称缺失"
    if stock.get("market") not in MARKETS:
        return "交易市场分类无效"
    if not demo and not re.fullmatch(r"\d{6}\.(SH|SZ|BJ)", stock["code"]):
        return "证券代码不合法"
    if any(type(stock.get(flag)) is not bool for flag in ("st", "suspended", "delisted", "special_rules")):
        return "证券交易状态不完整"
    if stock["st"] or "ST" in stock["name"].upper():
        return "ST/*ST"
    if stock["suspended"] or stock["delisted"] or stock["special_rules"] or "退" in stock["name"]:
        return "停牌、退市或特殊交易规则"
    if stock.get("listing_date") is None and stock.get("first_verified_history_date"):
        bound=stock["first_verified_history_date"]
        if not any(d.get("date")==bound and known(d,cutoff) and number(d.get("volume")) and d["volume"]>0 for d in stock.get("daily",[])):
            return "上市日期缺失"
    age=listing_age(stock,cutoff.date().isoformat())
    if age is None:
        return "上市日期缺失"
    if age < cfg["min_listing_days"]:
        return "上市时间过短"
    if not known(stock, cutoff, "metadata_available_at"):
        return "证券元数据在决策时点尚不可得"
    q = stock.get("quote", {})
    if not known(q, cutoff):
        return "行情未在决策时点可得"
    if any(not number(q.get(x)) or q[x] <= 0 for x in ("price", "pre_close", "upper_limit", "amount", "volume", "high")):
        return "缺少有效行情或官方涨停价"
    if q["upper_limit"] <= q["pre_close"]:
        return "涨停价或交易规则异常"
    if q.get("timestamp_kind") == "retrieval":
        return "行情过期或时间异常"
    t = stamp(q.get("timestamp"))
    if t.date() != cutoff.date() or t > cutoff or (cutoff - t).total_seconds() > cfg["max_quote_age_seconds"]:
        return "行情过期或时间异常"
    if q["amount"] < cfg["min_amount"]:
        return "成交额/流动性不足"
    return None


def complete_bars(stock, day, cutoff):
    """Volume, price and amount have independent availability.

    A supplier's minute-close point is not manufactured into an OHLC candle.
    Malformed provided OHLC is rejected, while absent optional OHLC stays absent.
    """
    bars = {}
    for raw in stock.get("minutes", []):
        if not known(raw, cutoff):
            continue
        start, end = stamp(raw.get("start")), stamp(raw.get("end"))
        if start.date().isoformat() != day or start < at(day, "09:30:00") or start >= at(day, "09:35:00"):
            continue
        if end-start != timedelta(minutes=1) or start.second or start.microsecond or end > cutoff:
            continue
        if not number(raw.get("volume")) or raw["volume"] < 0:
            continue
        bar = dict(raw)
        price = bar.get("close", bar.get("price"))
        if not number(price) or price <= 0:
            continue
        bar["close"] = price
        if bar.get("amount") is not None and (not number(bar["amount"]) or bar["amount"] < 0):
            continue
        if bar.get("open") is not None and (not number(bar["open"]) or bar["open"] <= 0):
            continue
        provided_prices = [price] + ([bar["open"]] if bar.get("open") is not None else [])
        if bar.get("high") is not None and (not number(bar["high"]) or bar["high"] < max(provided_prices)):
            continue
        if bar.get("low") is not None and (not number(bar["low"]) or bar["low"] <= 0 or bar["low"] > min(provided_prices)):
            continue
        key = iso(start)
        if key in bars:
            raise DataError("重复的分钟区间：" + stock["code"])
        bars[key] = bar
    return bars


def interval_sum(bars, day, clocks, field):
    keys = [iso(at(day, clock)) for clock in clocks]
    return sum(bars[k][field] for k in keys) if all(k in bars and number(bars[k].get(field)) for k in keys) else None


def features(stock, day, previous, cutoff):
    q = stock["quote"]
    today = complete_bars(stock, day, cutoff)
    yesterday = complete_bars(stock, previous, cutoff)
    window = ["09:30:00", "09:31:00", "09:32:00"]  # [09:30,09:33), not an inclusive fourth minute.
    current_volume = interval_sum(today, day, window, "volume")
    prior_volume = interval_sum(yesterday, previous, window, "volume")
    current_amount = interval_sum(today, day, window, "amount")
    prior_amount = interval_sum(yesterday, previous, window, "amount")
    minute33 = interval_sum(today, day, ["09:33:00"], "volume")
    previous33 = interval_sum(yesterday, previous, ["09:33:00"], "volume")
    ordered = [today[k] for k in sorted(today)]
    closes = [x["close"] for x in ordered]
    gain = (q["price"] / q["pre_close"] - 1) * 100
    daily = [x for x in stock.get("daily", []) if x.get("date", day) < day and known(x, cutoff)
             and number(x.get("volume")) and x["volume"] >= 0]
    daily.sort(key=lambda x: x["date"])
    if len({x["date"] for x in daily}) != len(daily):
        raise DataError("重复历史日线：" + stock["code"])
    volumes = [x["volume"] for x in daily]
    ma5 = sum(volumes[-5:]) / 5 if len(volumes) >= 5 else None
    ma10 = sum(volumes[-10:]) / 10 if len(volumes) >= 10 else None
    previous_ma5 = sum(volumes[-6:-1]) / 5 if len(volumes) >= 6 else None
    rolling_ma5 = [sum(volumes[i-4:i+1])/5 for i in range(4,len(volumes))][-5:]
    v_slope = ratio(slope(volumes[-5:]), ma5) if len(volumes) >= 5 else None
    local_slope = slope(closes) / q["pre_close"] * 100 if len(closes) >= 3 else None
    sustain = sum(b > a for a, b in zip(closes, closes[1:])) / (len(closes)-1) if len(closes) >= 3 else None
    flow = stock.get("fund_flow")
    if not (flow and known(flow, cutoff) and known(flow, cutoff, "timestamp")
            and stamp(flow["timestamp"]).date().isoformat() == day
            and (cutoff - stamp(flow["timestamp"])).total_seconds() <= 120
            and flow.get("source") and flow.get("kind") in ("vendor_estimate", "trade_classified")
            and number(flow.get("net_inflow"))):
        flow = None
    fundamentals = stock.get("fundamentals")
    if not (fundamentals and known(fundamentals, cutoff, "published_at") and fundamentals.get("source")):
        fundamentals = {}
    # Separate quarterly disclosure items from daily market-value observations.
    for item in sorted(stock.get("disclosures", []), key=lambda x: x.get("published_at", "")):
        if known(item, cutoff, "published_at") and item.get("source") and item.get("report_period"):
            fundamentals = dict(fundamentals, **item)
    catalyst = [x for x in stock.get("catalysts", []) if known(x, cutoff) and known(x, cutoff, "published_at")
                and x.get("source") and str(x.get("url", "")).startswith("https://")
                and number(x.get("strength")) and 0 <= x["strength"] <= 1]
    missing = []
    for name, value in (("9:30—9:33同窗量比", ratio(current_volume, prior_volume)),
                        ("9:33单分钟量比", ratio(minute33, previous33)), ("MA5/MA10", ratio(ma5, ma10)),
                        ("主动/供应商资金数据", flow), ("有来源的题材催化", catalyst or None),
                        ("流通市值", fundamentals.get("circulating_mv")),
                        ("股东人数/前十大流通股东披露", fundamentals.get("shareholder_count"))):
        if value is None:
            missing.append(name)
    return {"gain_pct": gain, "limit_space_pct": (q["upper_limit"]/q["price"]-1)*100,
            "at_limit": q["price"] >= q["upper_limit"] - .005,
            "current_volume_0933": current_volume, "previous_volume_0933": prior_volume,
            "volume_ratio_0933": ratio(current_volume, prior_volume), "minute_0933_ratio": ratio(minute33, previous33),
            "current_minute_0933": minute33, "previous_minute_0933": previous33,
            "amount_ratio_0933": ratio(current_amount, prior_amount), "ma5_volume": ma5, "ma10_volume": ma10,
            "ma5_ma10": ratio(ma5, ma10), "ma5_change_pct": (ma5/previous_ma5-1)*100 if previous_ma5 else None,
            "daily_volume_slope_normalized": v_slope,
            "ma5_history": rolling_ma5,
            "ma5_continuously_rising": all(b>a for a,b in zip(rolling_ma5,rolling_ma5[1:])) if len(rolling_ma5)>=3 else None,
            "intraday_volume_rising": all(b["volume"]>a["volume"] for a,b in zip(ordered,ordered[1:])) if len(ordered)>=3 else None,
            "volume_price_resonance_ratio": sum(b["volume"]>a["volume"] and b["close"]>a["close"] for a,b in zip(ordered,ordered[1:]))/(len(ordered)-1) if len(ordered)>=3 else None,
            "five_days_increasing": all(b > a for a, b in zip(volumes[-5:], volumes[-4:])) if len(volumes) >= 5 else None,
            "price_slope_pct_per_min": local_slope, "sustained_ratio": sustain,
            "pullback_pct": (q["high"]/q["price"]-1)*100,
            "breakout": q["price"] > max(x.get("high", float("inf")) for x in daily[-5:]) if len(daily) >= 5 else None,
            "recent_daily_amount": sum(x["amount"] for x in daily[-5:])/5 if len(daily) >= 5 and all(number(x.get("amount")) for x in daily[-5:]) else None,
            "flow": flow, "fundamentals": fundamentals, "catalysts": catalyst, "missing": missing,
            "minute_path": [{"end": b["end"], "close": b["close"]} for b in ordered]}


def concept_tags(stock, cutoff, cfg):
    if stock.get("classification") and not known(stock["classification"], cutoff):
        return set()
    return {str(x) for key in ("eastmoney_concepts", "ths_concepts", "kaipanla_concepts", "sina_concepts") for x in stock.get(key, [])
            if x and x not in cfg["ignored_concepts"] and x not in GENERIC_CONCEPTS}


def build_sectors(stocks, values, cutoff, cfg, universe=None):
    expected = {}
    for stock in (universe if universe is not None else stocks):
        if (any(stock.get(k) for k in ('st','suspended','delisted','special_rules')) or
                (listing_age(stock,cutoff.date().isoformat()) is not None and
                 listing_age(stock,cutoff.date().isoformat())<cfg['min_listing_days'])):
            continue
        if stock.get('classification',{}).get('membership_scope')=='ranked_returned_sample':
            continue
        for tag in concept_tags(stock,cutoff,cfg):
            expected[tag]=expected.get(tag,0)+1
    for stock in (universe if universe is not None else stocks):
        if known(stock.get('classification'),cutoff):
            for tag,count in stock['classification'].get('sector_member_counts',{}).items():
                if number(count) and count>0: expected[tag]=max(expected.get(tag,0),count)
    members = {}
    for stock in stocks:
        # A winners/ranked list is a biased sample. Its labels may establish
        # association, but cannot stand in for a full board breadth denominator.
        if stock.get("classification",{}).get("membership_scope")=="ranked_returned_sample":
            continue
        for tag in concept_tags(stock, cutoff, cfg):
            members.setdefault(tag, []).append(stock["code"])
    result = {}
    for tag, codes in members.items():
        quote_coverage=len(codes)/max(1,expected.get(tag,len(codes)))
        if len(codes) < cfg["min_sector_members"] or quote_coverage<cfg.get('min_sector_quote_coverage',.9):
            continue
        fs = [values[code] for code in codes]
        breadth = sum(f["gain_pct"] > 0 for f in fs) / len(fs)
        gain = sum(f["gain_pct"] for f in fs) / len(fs)
        available_ratios = [f["amount_ratio_0933"] for f in fs if f["amount_ratio_0933"] is not None]
        amount_ratio = sum(available_ratios)/len(available_ratios) if available_ratios else None
        strength = mixed([(.4, clamp(gain / 5)), (.35, breadth), (.15, clamp((amount_ratio-1)/2) if amount_ratio is not None else None),
                          (.1, clamp(sum(f["at_limit"] for f in fs) / max(1, len(fs)*.15)))])
        result[tag] = {"name": tag, "members": len(codes), "up": sum(f["gain_pct"] > 0 for f in fs),
                       "down": sum(f["gain_pct"] < 0 for f in fs), "flat": sum(f["gain_pct"] == 0 for f in fs),
                       "breadth": breadth, "mean_gain_pct": gain, "limit_count": sum(f["at_limit"] for f in fs),
                       "mean_same_window_amount_ratio": amount_ratio, "strength": strength[0], "coverage": strength[1],
                       'expected_members':expected.get(tag,len(codes)),'quote_coverage':quote_coverage,
                       "note": "已通过质量检查样本的等权概念聚合；分母含未取得合格报价的成员；非供应商板块指数"}
    return result


def best_sector(stock, sectors, cutoff, cfg):
    choices = [sectors[tag] for tag in concept_tags(stock, cutoff, cfg) if tag in sectors]
    return max(choices, key=lambda s: s["strength"]) if choices else None


def volume_component(f):
    return mixed([(.35, clamp((f["volume_ratio_0933"]-1)/3) if f["volume_ratio_0933"] is not None else None),
                  (.2, clamp((f["minute_0933_ratio"]-1)/3) if f["minute_0933_ratio"] is not None else None),
                  (.15, clamp((f["amount_ratio_0933"]-1)/3) if f["amount_ratio_0933"] is not None else None),
                  (.15, clamp((f["ma5_ma10"]-1)/.5) if f["ma5_ma10"] is not None else None),
                  (.15, clamp(f["daily_volume_slope_normalized"]/.15) if f["daily_volume_slope_normalized"] is not None else None)])


def flow_component(f, stock):
    flow = f["flow"]
    return (clamp(flow["net_inflow"]/stock["quote"]["amount"]/.15), 1) if flow else (0, 0)


def score_a(stock, f, sector):
    fund = f["fundamentals"]
    cap = fund.get("circulating_mv")
    concentration = fund.get("top10_float_ratio")
    holders = fund.get("shareholder_change_pct")
    chip = mixed([(.6, clamp((20000000000-cap)/18000000000) if number(cap) and cap > 0 else None),
                  (.25, concentration if number(concentration) and 0 <= concentration <= 1 else None),
                  (.15, clamp(-holders/20) if number(holders) else None)])
    price = mixed([(.3, clamp(f["gain_pct"]/7)), (.3, clamp(f["price_slope_pct_per_min"]/1.5) if f["price_slope_pct_per_min"] is not None else None),
                   (.2, f["sustained_ratio"]), (.1, 1-clamp(f["pullback_pct"]/3)),
                   (.1, float(f["breakout"]) if f["breakout"] is not None else None)])
    catalyst = (max(c["strength"] for c in f["catalysts"]), 1) if f["catalysts"] else (0, 0)
    return rated(A_WEIGHTS, {"价格异动": price, "成交量异动": volume_component(f),
                 "板块共振": (sector["strength"], sector["coverage"]) if sector else (0, 0),
                 "资金流入": flow_component(f, stock), "市值筹码": chip, "消息催化": catalyst})


def relation(leader, follower, relationships, cutoff, cfg):
    shared = concept_tags(leader, cutoff, cfg) & concept_tags(follower, cutoff, cfg)
    strength = min(.9, .65 + .12 * (len(shared)-1)) if shared else 0
    reasons = ["共同概念：" + "、".join(sorted(shared))] if shared else []
    evidence = []
    for item in relationships:
        if {item.get("a"), item.get("b")} != {leader["code"], follower["code"]}:
            continue
        if item.get("kind") not in ("supply_chain", "business") or not item.get("source") or not known(item, cutoff, "published_at"):
            continue
        if number(item.get("weight")) and 0 < item["weight"] <= 1:
            strength = max(strength, item["weight"])
            evidence.append(item)
            reasons.append(item.get("description", "有来源的业务关联"))
    # Same industry / unverified chain tags on their own NEVER establish a follow-up relation.
    return strength, reasons, evidence


def score_b(stock, f, sector, relation_strength, leader_f):
    momentum = clamp((f["price_slope_pct_per_min"] or 0) / .7)
    common = min(len(f["minute_path"]), len(leader_f["minute_path"]))
    follow = f["sustained_ratio"] if common >= 3 else None
    price = mixed([(.4, momentum), (.35, follow), (.25, clamp(f["gain_pct"]/4))])
    vol = volume_component(f)
    funds = flow_component(f, stock)
    volume_funds = (.7*vol[0]+.3*funds[0], .7*vol[1]+.3*funds[1])
    space = mixed([(.6, clamp(f["limit_space_pct"]/8)), (.4, clamp(stock["quote"]["amount"]/30000000))])
    return rated(B_WEIGHTS, {"概念产业链关联": (relation_strength, 1),
                 "板块强度": (sector["strength"], sector["coverage"]) if sector else (0, 0),
                 "价格跟随": price, "量能资金": volume_funds, "空间流动性": space})


def candidate(stock, f, rating, sector, engine):
    risks = ["评分未经真实历史统计校准，不是涨停概率；早盘追涨、流动性及冲高回落风险"]
    volume_notes={b.get("volume_precision_note") for b in stock.get("minutes",[]) if b.get("volume_precision_note")}
    if volume_notes:
        risks.append("；".join(sorted(volume_notes)))
    if f["missing"]:
        risks.append("缺失数据：" + "、".join(f["missing"]))
    if f["flow"] and f["flow"]["kind"] == "vendor_estimate":
        risks.append("资金净流入为供应商估算，不是交易所直接公布的真实资金流")
    if stock.get("listing_verification")=="vendor_listing_pending_exchange":
        risks.append("该证券上市状态来自供应商，尚未完成交易所官方逐股核验")
    if stock["market"] in ("CHINEXT", "STAR", "BSE"):
        risks.append(MARKETS[stock["market"]] + "涨跌幅及交易制度风险")
    reasons = ["同窗累计量比 %.2f 倍" % f["volume_ratio_0933"], "开盘涨幅 %.2f%%" % f["gain_pct"]]
    if f["minute_0933_ratio"] is not None:
        reasons.append("9:33单分钟量比 %.2f 倍" % f["minute_0933_ratio"])
    if sector:
        reasons.append("概念 %s 上涨 %s/%s 家" % (sector["name"], sector["up"], sector["members"]))
    return dict(rating, engine=engine, code=stock["code"], name=stock["name"], market=stock["market"],
                industry=stock.get("industry"), eastmoney_concepts=stock.get("eastmoney_concepts", []),
                ths_concepts=stock.get("ths_concepts", []), kaipanla_concepts=stock.get("kaipanla_concepts", []), sina_concepts=stock.get('sina_concepts',[]), chains=stock.get("chains", []),
                quote=stock["quote"], features=f, sector=sector, reasons=reasons, risks=risks)


def run_engines(snapshot, cutoff, cfg):
    cutoff = stamp(cutoff)
    day, previous, coverage = validate_snapshot(snapshot, cutoff, cfg)
    values, good, excluded, invalid = {}, [], {}, []
    quality_failures = 0
    for stock in snapshot["stocks"]:
        try:
            reason = eligible(stock, cutoff, cfg, snapshot["mode"] == "demo")
            if reason:
                excluded[stock["code"]] = reason
                if reason in ("名称缺失", "交易市场分类无效", "证券代码不合法", "证券交易状态不完整", "上市日期缺失", "证券元数据在决策时点尚不可得", "行情未在决策时点可得", "缺少有效行情或官方涨停价", "涨停价或交易规则异常", "行情过期或时间异常"):
                    quality_failures += 1
                continue
            if stock.get("classification") and not known(stock["classification"], cutoff):
                stock = dict(stock, eastmoney_concepts=[], ths_concepts=[], kaipanla_concepts=[], sina_concepts=[], chains=[])
            f = features(stock, day, previous, cutoff)
            good.append(stock)
            values[stock["code"]] = f
        except (DataError, ValueError, KeyError, TypeError, ZeroDivisionError):
            excluded[stock["code"]] = "字段或分钟数据校验失败"
            invalid.append(stock["code"])
            quality_failures += 1
    if quality_failures / max(1, len(snapshot["stocks"])) > 1 - cfg["min_market_coverage"]:
        raise DataError("有效时效/完整字段覆盖不足；不能把数据失败解释为没有候选")
    sectors = build_sectors(good, values, cutoff, cfg, snapshot['stocks'])
    a, leaders = [], []
    for stock in good:
        f = values[stock["code"]]
        sector = best_sector(stock, sectors, cutoff, cfg)
        rating = score_a(stock, f, sector)
        if f["at_limit"]:
            leaders.append((stock, f, sector))
        vol = f["volume_ratio_0933"]
        if not (vol is not None and vol >= cfg["a_min_volume_ratio"] and not f["at_limit"]
                and f["gain_pct"] >= cfg["a_min_gain_pct"] and f["limit_space_pct"] >= cfg["min_limit_space_pct"]
                and f["pullback_pct"] <= cfg["max_pullback_pct"] and (f["price_slope_pct_per_min"] or 0) > 0
                and rating["score"] >= cfg["a_threshold"] and rating["confidence"] >= cfg["min_confidence"]):
            continue
        a.append(candidate(stock, f, rating, sector, "A"))
        leaders.append((stock, f, sector))
    # A broad market rally may produce thousands of triggers. Each concept uses
    # its strongest trigger; explicit business edges retain their own triggers.
    # This also gives "leader" a real, stable meaning rather than all-to-all peers.
    by_code = {item[0]["code"]: item for item in leaders}
    strongest = {}
    for trigger in leaders:
        stock, f, _ = trigger
        for tag in concept_tags(stock, cutoff, cfg):
            old = strongest.get(tag)
            if old is None or (f["gain_pct"], stock["code"]) > (old[1]["gain_pct"], old[0]["code"]):
                strongest[tag] = trigger
    selected_leaders = {item[0]["code"]: item for item in strongest.values()}
    edge_pairs = {}
    for edge in snapshot.get("relationships", []):
        if not (edge.get("a") and edge.get("b")):
            continue
        edge_pairs.setdefault(tuple(sorted((edge["a"], edge["b"]))), []).append(edge)
        if edge.get("source") and known(edge, cutoff, "published_at"):
            for code in (edge["a"], edge["b"]):
                if code in by_code:
                    selected_leaders[code] = by_code[code]
    b_by_code = {}
    for leader, lf, leader_sector in selected_leaders.values():
        for stock in good:
            if stock["code"] == leader["code"]:
                continue
            f = values[stock["code"]]
            if lf["gain_pct"] <= f["gain_pct"] + .5:
                continue  # A follower must not already be stronger than its supposed leader.
            vol = f["volume_ratio_0933"]
            if f["at_limit"] or vol is None or vol < cfg["b_min_volume_ratio"]:
                continue
            if not (0 < f["gain_pct"] <= cfg["b_max_gain_pct"] and f["limit_space_pct"] >= cfg["b_min_limit_space_pct"]
                    and f["pullback_pct"] <= cfg["max_pullback_pct"] and (f["price_slope_pct_per_min"] or 0) > 0):
                continue
            strength, relations, evidence = relation(leader, stock, edge_pairs.get(tuple(sorted((leader["code"], stock["code"]))), []), cutoff, cfg)
            if strength < .6:
                continue
            shared = concept_tags(leader, cutoff, cfg) & concept_tags(stock, cutoff, cfg)
            sector_choices = [sectors[tag] for tag in shared if tag in sectors]
            sector = max(sector_choices, key=lambda x: x["strength"]) if sector_choices else leader_sector if evidence else None
            if not sector or sector["breadth"] < .6:
                continue
            rating = score_b(stock, f, sector, strength, lf)
            if rating["score"] < cfg["b_threshold"] or rating["confidence"] < cfg["min_confidence"]:
                continue
            item = candidate(stock, f, rating, sector, "B")
            item.update(leader_code=leader["code"], leader_name=leader["name"], leader_industry=leader.get("industry"),
                        leader_concepts=sorted(concept_tags(leader, cutoff, cfg)),
                        relationships=relations, relationship_evidence=evidence,
                        relation_strength=strength, leader_at_limit=lf["at_limit"])
            item["reasons"].extend(relations)
            if stock["code"] not in b_by_code or b_by_code[stock["code"]]["score"] < item["score"]:
                b_by_code[stock["code"]] = item
    sort_key = lambda item: (-item["score"], item["code"])
    warnings = list(snapshot.get("warnings", []))
    if snapshot["mode"] == "demo":
        warnings.append("全部证券、题材、资金及结果均为虚构合成测试数据；不可用于投资")
    if invalid:
        warnings.append("%s 条股票字段无效，已跳过" % len(invalid))
    partial_minutes = False
    acquisition = snapshot.get("acquisition", {})
    if snapshot["mode"]=="live" and acquisition and cutoff >= at(day,"09:33:00"):
        complete = acquisition.get("complete_same_window_stocks",0)
        expected = acquisition.get("minute_target_stocks",len(snapshot["stocks"]))
        if complete/max(1,expected) < cfg.get("min_same_window_coverage",.9):
            partial_minutes = True
            warnings.append("同窗分钟覆盖不足：%s/%s；本报告仅反映已取得完整输入的证券，不能断言全市场没有其他候选。"%(complete,expected))
        for field,label,due in [('complete_minute_0933_stocks','9:33单分钟',at(day,'09:34:00')),
                                ('complete_daily_history_stocks','截至上一交易日的日线',at(day,'09:30:00'))]:
            if field in acquisition and cutoff>=due and acquisition[field]/max(1,expected)<cfg.get('min_same_window_coverage',.9):
                partial_minutes=True
                warnings.append('%s覆盖不足：%s/%s；未补造缺失指标。'%(label,acquisition[field],expected))
        if acquisition.get('topic_partial') is True:
            partial_minutes=True
            warnings.append('概念成分目录未完整，报告不能代表全市场题材筛选。')
    if not sectors:
        warnings.append("无可验证的概念板块样本；无法评估板块共振，补涨引擎不生成候选")
    return {"day": day, "previous_trade_day": previous, "asof": iso(cutoff), "data_asof": snapshot["asof"],
            "provider": cfg["provider"], "mode": snapshot["mode"], "source": snapshot["source"],
            "environment": snapshot.get("environment", "unknown"), "status": "partial" if partial_minutes else "ok" if not invalid else "degraded",
            "warnings": warnings, "coverage": coverage, "expected_stocks": snapshot["market_coverage"]["expected"],
            "received_stocks": len(snapshot["stocks"]), "eligible_stocks": len(good), "excluded": excluded,
            "trigger_count": len(leaders), "sector_leader_count": len(selected_leaders),
            "engines": {"A": sorted(a, key=sort_key)[:cfg["max_candidates"]],
                        "B": sorted(b_by_code.values(), key=sort_key)[:cfg["max_candidates"]]},
            "sectors": sorted(sectors.values(), key=lambda x: -x["strength"]),
            "observed_pools": {"limit_up": [s["code"] for s in good if values[s["code"]]["at_limit"]],
                               "broken_limit": [s["code"] for s in good if s["quote"]["high"]>=s["quote"]["upper_limit"]-.005 and not values[s["code"]]["at_limit"]],
                               "source": "由合格行情样本的当前价、日高与官方涨停价推导，不等同供应商全量涨停/炸板池"},
            "acquisition": snapshot.get("acquisition", {}),
            "config": {k: cfg[k] for k in ("a_threshold", "b_threshold", "min_confidence", "min_listing_days", "min_amount")},
            "disclaimer": "仅量化研究提醒，不构成投资建议、不执行交易、不保证涨停。评分不是概率。"}


def failure_report(day, cfg, message):
    return {"day": day, "asof": iso(at(day, "09:35:00")), "data_asof": None, "previous_trade_day": None,
            "provider": cfg["provider"], "mode": "live", "source": cfg["provider"], "status": "failed",
            "environment": "unknown", "warnings": [message], "engines": {"A": [], "B": []}, "sectors": [],
            "excluded": {}, "coverage": 0, "expected_stocks": 0, "received_stocks": 0, "eligible_stocks": 0,
            "config": {}, "disclaimer": "数据异常，不等于市场没有有效候选；禁止根据本报告推断选股结果。"}
