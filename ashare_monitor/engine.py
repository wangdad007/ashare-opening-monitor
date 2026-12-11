"""Point-in-time validation and candidate-only context for statutory alerts."""
from datetime import timedelta
from .common import DataError, at, iso, number, stamp, trade_day
from .anomaly import (BENCHMARK_BY_EXCHANGE, RULES_VERSION, build_premarket_brief,
                      evaluate_intraday_batch, precompute_market_anchors)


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
    if asof.date().isoformat() != day or asof < at(day, "09:30:00"):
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
    for code in BENCHMARK_BY_EXCHANGE.values():
        q = snapshot.get('indexes', {}).get(code, {})
        if not _quote_ok(q, asof, cfg) or not number(q.get('pre_close')) or q['pre_close'] <= 0:
            raise DataError('缺少有效且及时的法定基准指数：' + code)
    expected = snapshot.get("market_coverage", {}).get("expected")
    if not number(expected) or expected <= 0 or expected < len(stocks):
        raise DataError("缺少可信的全市场预期覆盖数量")
    coverage = len(stocks) / expected
    if coverage < cfg["min_market_coverage"]:
        raise DataError("全市场覆盖不足：%.1f%%，最低要求 %.1f%%" % (100*coverage, 100*cfg["min_market_coverage"]))
    return day, calendar["previous"], coverage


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
            "pullback_pct": ((q.get("high") or q["price"])/q["price"]-1)*100,
            "breakout": q["price"] > max(x.get("high") or float("inf") for x in daily[-5:]) if len(daily) >= 5 else None,
            "recent_daily_amount": sum(x["amount"] for x in daily[-5:])/5 if len(daily) >= 5 and all(number(x.get("amount")) for x in daily[-5:]) else None,
            "flow": flow, "fundamentals": fundamentals, "catalysts": catalyst, "missing": missing,
            "minute_path": [{"end": b["end"], "close": b["close"]} for b in ordered]}


def _quote_ok(q, asof, cfg):
    if not number(q.get('price')) or q['price'] <= 0 or q.get('timestamp_kind') == 'retrieval':
        return False
    try:
        actual = stamp(q.get('timestamp'))
        return (actual.date() == asof.date() and actual >= at(asof.date(), '09:30:00') and
                0 <= (asof - actual).total_seconds() <= cfg['max_quote_age_seconds'] and
                known(q, asof))
    except DataError:
        return False


def prepare_anchors(snapshot, day, cutoff, store=None):
    def visible(rows):
        return [r for r in rows if r['date'] < day and (not r.get('available_at') or known(r, cutoff))]

    stocks = [dict(s, daily=visible(s.get('daily', [])),
                   _metadata_future=bool(s.get('metadata_available_at') and not known(s,cutoff,'metadata_available_at')))
              for s in snapshot['stocks']]
    indexes = {c: dict(q, daily=visible(q.get('daily', snapshot.get('index_daily', {}).get(c, []))))
               for c, q in snapshot['indexes'].items()}
    states, notices, verified_days = None, (), ()
    if store and snapshot.get('mode') != 'demo':
        # Never apply the present-day persisted reset to an older replay, and
        # never freeze stale notice state across unsynced gap days before `day`.
        latest = store.official_notice_status()['latest_date']
        verified_days = store.get_official_notice_days(before=day)
        previous_day = None
        for row in snapshot.get('calendar', ()):
            if row.get('date') == day and row.get('previous'):
                previous_day = row['previous']
                break
        if previous_day is None and snapshot.get('trading_dates'):
            prior_dates = [d for d in snapshot['trading_dates'] if d < day]
            previous_day = max(prior_dates) if prior_dates else None
        can_use_states = latest is None or (latest < day and previous_day in verified_days)
        if can_use_states:
            states = store.get_anomaly_states()
        # A legacy S2 floor cannot tell whether a previous notice also reset S3.
        # Replay as of `day` instead, unless only externally seeded states exist.
        if not can_use_states or any('s3_reset_day' not in s for s in (states or {}).values()):
            notices = [n for n in store.get_official_notices() if n['day'] < day]
            if notices:
                states = None
    return precompute_market_anchors(dict(snapshot, stocks=stocks, indexes=indexes), day, states=states, official_notices=notices, verified_days=verified_days)


def attach_candidate_context(report, stocks, cutoff, enrichment=None):
    """Auxiliary data cannot add, remove, rerank, or change a statutory event."""
    enrichment = enrichment or {}
    for group in report['engines'].values():
        for item in group:
            stock = dict(stocks.get(item['code'], {}))
            aux = enrichment.get(item['code'], {})
            for field in ('minutes', 'industry', 'concepts', 'chains', 'catalysts', 'classification'):
                if field in aux:
                    stock[field] = aux[field]
            q = item['quote']
            try:
                f = features(dict(stock, code=item['code'], quote=q), report['day'], report['previous_trade_day'], cutoff)
            except (DataError, ValueError, TypeError, KeyError):
                f = dict(item.get('features', {}), missing=['辅助资料格式无效'])
            f.update(gain_pct=(q['price'] / q['pre_close'] - 1) * 100,
                     limit_space_pct=(q['upper_limit'] / q['price'] - 1) * 100,
                     at_limit=q['price'] >= q['upper_limit'] - .005, turnover_pct=item.get('turnover_pct'))
            item['features'] = f
            classification = stock.get('classification')
            if classification and not known(classification, cutoff):
                item.update(industry=None, concepts=[], chains=[], eastmoney_concepts=[], ths_concepts=[],
                            sina_concepts=[])
                continue
            item['industry'] = stock.get('industry')
            item['chains'] = stock.get('chains', [])
            items = {k: stock.get(k, []) for k in ('eastmoney_concepts', 'ths_concepts', 'sina_concepts')}
            item.update(items, concepts=sorted({str(x) for xs in [stock.get('concepts', []), *items.values()] for x in xs}))
    return report


def enrich_report(provider, report, cutoff, stocks=None):
    codes = sorted({r['code'] for group in report['engines'].values() for r in group})
    if not codes:
        return report
    try:
        aux = provider.enrich_candidates(report['day'], codes, cutoff)
        return attach_candidate_context(report, stocks or {}, cutoff, aux)
    except (DataError, AttributeError) as exc:
        report['warnings'].append('候选辅助数据未补齐：' + (str(exc) if isinstance(exc, DataError) else '数据源不支持'))
        return report


def run_engines(snapshot, cutoff, cfg, precomputed=None, *, store=None, premarket_summary=None):
    cutoff = stamp(cutoff)
    day, previous, coverage = validate_snapshot(snapshot, cutoff, cfg)
    asof = stamp(snapshot['asof'])
    if precomputed is None or precomputed.day != day:
        precomputed = prepare_anchors(snapshot, day, asof, store)
    stocks = {s['code']: s for s in snapshot['stocks']}
    quotes, excluded = {}, dict(precomputed.exclusions)
    failure_count = 0
    # An opening reference that differs from pre-market data requires a rebuild,
    # never a calculation with mismatched ex-rights inputs.
    mismatch = any(snapshot['indexes'][k]['pre_close'] != v for k, v in precomputed.index_pre_closes.items())
    if not mismatch:
        mismatch = any(code not in precomputed.stocks and reason in ('缺少参考前收盘价','证券元数据在决策时点尚不可得') and
                       code in stocks and number(stocks[code].get('quote',{}).get('pre_close'))
                       for code,reason in precomputed.exclusions.items())
    if not mismatch:
        mismatch = any(code in stocks and number(stocks[code].get('quote', {}).get('pre_close')) and
                       stocks[code]['quote']['pre_close'] != a.pre_close for code, a in precomputed.stocks.items())
    if mismatch:
        refreshed = prepare_anchors(snapshot, day, asof, store)
        precomputed.stocks = refreshed.stocks
        precomputed.index_pre_closes = refreshed.index_pre_closes
        precomputed.exclusions = refreshed.exclusions
        excluded = dict(refreshed.exclusions)
    for code, a in precomputed.stocks.items():
        s = stocks.get(code, {})
        if any(s.get(k) for k in ('suspended', 'delisted', 'special_rules', 'no_limit', 'st', 'relisting_first_day', 'delisting_first_day')):
            excluded[code] = '当日交易状态排除'
            continue
        q = s.get('quote', {})
        if not _quote_ok(q, asof, cfg) or q.get('pre_close') != a.pre_close:
            excluded[code] = '行情过期或时间异常/字段缺失'
            failure_count += 1
            continue
        if (number(q.get('upper_limit')) and abs(q['upper_limit'] - a.upper_limit) > .005 or
                number(q.get('lower_limit')) and abs(q['lower_limit'] - a.lower_limit) > .005):
            excluded[code] = '非10%涨跌幅限制'
            continue
        quotes[code] = q
    failure_count += sum(r in ('缺少参考前收盘价','证券元数据在决策时点尚不可得') for r in excluded.values())
    if failure_count / max(1, len(precomputed.stocks)) > 1 - cfg['min_market_coverage'] + 1e-12:
        raise DataError('有效时效/完整字段覆盖不足；不能把数据失败解释为没有候选')
    acfg = cfg.get('anomaly', {})
    result = evaluate_intraday_batch(precomputed, quotes, snapshot['indexes'], acfg)
    engines = {'A': result['severe_alerts'], 'B': result['ordinary_alerts']}
    summary = {}
    for name, group in (('severe', engines['A']), ('ordinary', engines['B'])):
        hits = sum(item['triggered'] for item in group)
        summary[name + '_triggered'], summary[name + '_warning'] = hits, len(group) - hits
        for item in group:
            item['quote'] = dict(quotes[item['code']], upper_limit=item['upper_limit'], lower_limit=item['lower_limit'])
    if premarket_summary is None:
        brief = build_premarket_brief(precomputed, acfg.get('index_scenarios', (-1., 0., 1.)))
        premarket_summary = {k: len(v) for k, v in brief['engines'].items()}
    warnings = []
    history_incomplete = sum(not a.history_complete for c,a in precomputed.stocks.items() if c in quotes)
    if history_incomplete:
        warnings.append(f'{history_incomplete} 只历史参考行情不完整；未跨越未验证缺口计算。')
    if failure_count or coverage < 1:
        warnings.append('行情覆盖不完整；缺失证券不等于未触发。')
    if any(not a.free_float_shares for a in precomputed.stocks.values()):
        warnings.append('部分证券未提供无限售流通股数；A2 换手规则覆盖可能不足。')
    acq = dict(snapshot.get('acquisition') or {})
    acq.setdefault('discovery_expected', snapshot['market_coverage']['expected'])
    acq.setdefault('discovery_matched', len(stocks))
    acq.setdefault('fresh_timestamped_quotes', len(quotes))
    acq.setdefault('complete_daily_history_stocks', len(quotes) - history_incomplete)
    report = dict(day=day, previous_trade_day=previous, asof=iso(cutoff), data_asof=snapshot['asof'],
        provider=cfg['provider'], mode=snapshot['mode'], source=snapshot['source'],
        environment=snapshot.get('environment', 'unknown'), status='partial' if failure_count or coverage < 1 or history_incomplete else 'ok',
        warnings=warnings, coverage=coverage, expected_stocks=snapshot['market_coverage']['expected'],
        received_stocks=len(stocks), eligible_stocks=len(quotes), history_incomplete_stocks=history_incomplete,
        excluded=excluded, engines=engines, sectors=[],
        rules_version=RULES_VERSION, compute_ms=result['compute_ms'], summary=summary, premarket_summary=premarket_summary,
        benchmarks={k: {f: snapshot['indexes'][k].get(f) for f in ('price', 'pre_close', 'timestamp')}
                    for k in BENCHMARK_BY_EXCHANGE.values()},
        observed_pools={'limit_up': [c for c, q in quotes.items() if q['price'] >= precomputed.stocks[c].upper_limit - .005],
                        'broken_limit': [c for c, q in quotes.items() if (q.get('high') or 0) >= precomputed.stocks[c].upper_limit - .005 > q['price']],
                        'source': '10cm主板有效行情'}, acquisition=acq,
        config=acfg, disclaimer='仅作量化监测；盘中触发并非正式认定，以收盘价、指数及交易所公告为准。不构成投资建议。')
    return attach_candidate_context(report, stocks, cutoff)


def failure_report(day, cfg, message):
    return dict(day=day, asof=iso(at(day, '09:35:00')), data_asof=None, previous_trade_day=None,
         provider=cfg['provider'], mode='live', source=cfg['provider'], status='failed', environment='unknown',
         warnings=[message], engines={'A': [], 'B': []}, sectors=[], excluded={}, coverage=0,
         expected_stocks=0, received_stocks=0, eligible_stocks=0, config={}, rules_version=RULES_VERSION,
         benchmarks={}, compute_ms=None, premarket_summary={}, observed_pools={},
         summary={level+'_'+status: 0 for level in ('severe', 'ordinary') for status in ('triggered', 'warning')},
         disclaimer='数据异常，不等于市场没有异动；禁止根据本报告推断正式公告结果。')
