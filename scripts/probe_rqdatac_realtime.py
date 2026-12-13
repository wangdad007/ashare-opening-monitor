#!/usr/bin/env python3
"""Small-sample entitlement probe. Never serialize SDK replies or exception text."""
import argparse
from collections import Counter
from datetime import date
import json
from pathlib import Path
import re
from statistics import median
import sys
import time
import warnings

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from ashare_monitor.common import load_env, now, write_json
from ashare_monitor.monster_db import MonsterDB
from ashare_monitor.providers.rqsdk import _records, _time
from ashare_monitor.surge_factors import INDEX_NAMES, SH_INDEX
from ashare_monitor.surge_rq import SNAPSHOT_FIELDS, live_token, quote_from_row, sdk_connect
from ashare_monitor.surge_ws import RqLiveWsClient, WsQuotaExceeded

SAMPLE_DAY = '2026-12-11'
JSON_PATH = 'reports/rqdatac_realtime_probe_20261213.json'
MD_PATH = 'reports/米筐实时接口权限实测与最小必需清单_20261213.md'
REFERENCE = {'source': '用户提供：2026-12-11、2026-12-13 历史实测，非本次复测',
             'snapshot_index_bytes': 889, 'snapshot_v4_bytes': 3460445, 'snapshot_all_mb_lower_bound': 4.03,
             'snapshot_call_ms_range': [43, 2200], 'ws_subscribed': 5029, 'ws_subscribe_ms': 282,
             'auction_virtual_ticks_example': 88, 'sh_index_ticks': 4747, 'auction_snapshot_rows': 5027,
             'trial_remaining_days': 27, 'trial_bytes_limit': 1073741824}


def schema(value):
    if hasattr(value, 'columns'):
        return {'rows': len(value), 'fields': [str(k) for k in value.columns][:42],
                'index_fields': [str(k) for k in value.index.names if k is not None]}
    if isinstance(value, list) and value and hasattr(value[0], 'order_book_id'):
        fields = [f for f in SNAPSHOT_FIELDS if getattr(value[0], f, None) is not None]
        return {'rows': len(value), 'fields': fields,
                'index_ids_present': [code for code in INDEX_NAMES if any(t.order_book_id == code and bool(t) for t in value)]}
    if isinstance(value, dict):
        return {'fields': list(value)[:32]}
    if hasattr(value, '__len__'):
        return {'rows': len(value), 'fields': [str(value.name)] if getattr(value, 'name', None) else []}
    return {'type': type(value).__name__}


def check(results, name, fn, describe=schema):
    started = time.perf_counter()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('ignore')
            value = fn()
        elapsed = round((time.perf_counter() - started) * 1000, 3)
        details = describe(value) if value is not None else {}
        results[name] = {'status': 'no_data' if value is None or details.get('rows') == 0 else 'ok',
                         'elapsed_ms': elapsed, **details}
        return value
    except Exception as exc:
        results[name] = {'status': 'error', 'error_type': type(exc).__name__,
                         'elapsed_ms': round((time.perf_counter() - started) * 1000, 3)}
        return None


def quota_fields(q):
    data = {k: int(q[k]) for k in ('bytes_limit', 'bytes_used', 'remaining_days') if k in q}
    data['license_type'] = q.get('license_type') if q.get('license_type') in ('TRIAL', 'FULL', 'EDU', 'OTHER') else None
    limit, used = data.get('bytes_limit'), data.get('bytes_used')
    data['bytes_remaining'] = max(0, limit - used) if limit and used is not None else None
    return data


def tick_schema(value, sample):
    details = schema(value)
    rows = _records(value)
    by_code = {}
    for code in [sample, SH_INDEX]:
        records = [r for r in rows if r.get('order_book_id') == code]
        quotes = [t for row in records if (t := quote_from_row(row))]
        ordered = sorted({t.tick_time for t in quotes})
        gaps = [(b - a).total_seconds() for a, b in zip(ordered, ordered[1:])]
        official = next((r for r in records if (t := _time(r.get('datetime'))) and
                         '09:25:00' <= t.time().isoformat() < '09:27:00' and (r.get('volume') or 0) > 0), None)
        by_code[code] = {'rows': len(records), 'priced_rows': len(quotes),
                         'median_tick_gap_s': median(gaps) if gaps else None,
                         'virtual_ticks': sum(t.is_virtual_auction for t in quotes),
                         'official_match': {k: official.get(k) for k in ('last', 'open', 'volume')}
                         | {'datetime': _time(official['datetime']).isoformat()} if official else None}
    return dict(details, symbols=by_code)


def permissions(value):
    if isinstance(value, dict):
        return permissions(list(value)) | permissions(list(value.values()))
    if isinstance(value, list):
        return set().union(*(permissions(v) for v in value))
    if isinstance(value, str) and re.fullmatch(r'(?:tick|bar)_[a-z][a-z_]{1,30}', value):
        return {value}
    return set()


def probe_ws(codes):
    result = {}
    ws = RqLiveWsClient(timeout=8)
    try:
        token = live_token()
        ws.connect()
        started = time.perf_counter()
        reply = ws.authenticate(token)
        result['auth_ms'] = round((time.perf_counter() - started) * 1000, 3)
        result['permissions'] = sorted(permissions(reply))
        result['auth_reply'] = True
        channels = {'tick_' + code for code in codes}
        started = time.perf_counter()
        reply = ws.subscribe(sorted(channels))
        subscribed = channels.intersection(reply.get('subscribed') or [])
        result.update(status='ok' if subscribed == channels else 'partial',
                      subscribe_ms=round((time.perf_counter() - started) * 1000, 3), requested=len(channels),
                      subscribed=len(subscribed), sh_index_subscribed='tick_' + SH_INDEX in subscribed)
    except Exception as exc:
        result.update(status='quota_exceeded' if isinstance(exc, WsQuotaExceeded) else 'error',
                      error_type=type(exc).__name__)
    finally:
        ws.close()
    return result


def run(db, day, full):
    apis = {}
    result = {'checked_at': now().isoformat(), 'market': 'cn', 'sample_day': day,
              'benchmark_mode': 'full' if full else 'light', 'reference': REFERENCE, 'apis': apis,
              'catalog': {'db_stock_count': len(db.stock_index), 'v4_rq_count': len(db.rq_watchlist()),
                          'all_rq_count': len(db.rq_watchlist('all'))},
              'bse_920799': {'db_obid': db.stock_index['920799']['obid'],
                             'direct_rq_request': False, 'filtered_from_rq_watchlist': True,
                             'note': db.match_stock('920799.BJ').note}}
    sdk = check(apis, 'sdk_init', sdk_connect, lambda v: {'version': getattr(v, '__version__', None)})
    if sdk is None:
        result['websocket'] = {'status': 'skipped', 'reason': 'sdk_init failed'}
        return result
    check(apis, 'quota_before', sdk.user.get_quota, quota_fields)
    catalog = check(apis, 'all_instruments', lambda: sdk.all_instruments(type='CS', market='cn'))
    listed = set(catalog['order_book_id']) if catalog is not None else None
    if listed is not None:
        result['catalog']['sdk_exchange_counts'] = dict(Counter(c.rsplit('.', 1)[-1] for c in listed))
        result['bse_920799'].update(sdk_catalog_contains_920799=any(c.startswith('920799.') for c in listed),
                                   compatibility='沪深 SDK 名录无此代码；展示保留，不直接查询' if
                                   not any(c.startswith('920799.') for c in listed) else '名录有代码，仍按项目约束过滤')
    stocks = [c for c in ('000158.XSHE', '000062.XSHE', '002261.XSHE', '600410.XSHG', '300024.XSHE')
              if listed is None or c in listed]
    ids = [*INDEX_NAMES, *stocks]
    check(apis, 'current_snapshot.indices', lambda: sdk.current_snapshot(list(INDEX_NAMES)))
    if stocks:
        stock = stocks[0]
        check(apis, 'current_snapshot.sample', lambda: sdk.current_snapshot(ids))
        check(apis, 'get_live_ticks.auction', lambda: sdk.get_live_ticks([stock, SH_INDEX],
              start_dt=f'{day} 09:15:00', end_dt=f'{day} 09:26:00'), lambda v: tick_schema(v, stock))
        check(apis, 'get_live_ticks.index_day', lambda: sdk.get_live_ticks([SH_INDEX],
              start_dt=f'{day} 09:15:00', end_dt=f'{day} 15:00:05'), lambda v: tick_schema(v, stock))
        check(apis, 'get_open_auction_info', lambda: sdk.get_open_auction_info(ids, day, day),
              lambda v: dict(schema(v), sh_index_rows=sum(r.get('order_book_id') == SH_INDEX for r in _records(v))))
        check(apis, 'get_close_auction_info', lambda: sdk.get_close_auction_info(ids, day, day))
        for frequency in ('1d', '1m', 'tick'):
            check(apis, f'get_price.{frequency}', lambda f=frequency: sdk.get_price([stock, SH_INDEX], day, day,
                                                                                   frequency=f, adjust_type='none'))
        check(apis, 'get_price.复权日线', lambda: sdk.get_price([stock], day, day, frequency='1d', adjust_type='pre'))
        for name in ('is_st_stock', 'is_suspended', 'get_shares'):
            check(apis, name, lambda n=name: getattr(sdk, n)(stocks, day, day))
        check(apis, 'get_industry_mapping', lambda: sdk.get_industry_mapping(source='sws_2021', date=day))
        check(apis, 'get_instrument_industry', lambda: sdk.get_instrument_industry(stocks, source='sws_2021', level=2, date=day))
        check(apis, 'shenwan_instrument_industry', lambda: sdk.shenwan_instrument_industry(stocks, date=day, level=2))
        check(apis, 'get_stock_concept', lambda: sdk.get_stock_concept(stocks))
        check(apis, 'get_concept_list', lambda: sdk.get_concept_list(end_date=day))
        check(apis, 'get_supply_chain', lambda: getattr(sdk, 'get_supply_chain')(stocks[:1]))
    check(apis, 'get_trading_dates', lambda: sdk.get_trading_dates(day, day))
    if full:
        for scope in ('v4', 'all'):
            batch = [*INDEX_NAMES, *(c for c in db.rq_watchlist(scope) if listed is None or c in listed)]
            before = check(apis, f'quota_before.{scope}', sdk.user.get_quota, quota_fields)
            if not before or (before['bytes_limit'] and before['bytes_limit'] - before['bytes_used'] < 200 * 1024**2):
                apis[f'current_snapshot.{scope}'] = {'status': 'skipped', 'reason': 'quota unknown or under 200 MiB'}
                continue
            check(apis, f'current_snapshot.{scope}', lambda: sdk.current_snapshot(batch))
            time.sleep(18)  # Server posts usage asynchronously; other clients can contaminate this delta.
            after = check(apis, f'quota_after.{scope}', sdk.user.get_quota, quota_fields)
            if after:
                apis[f'current_snapshot.{scope}']['observed_account_delta_bytes'] = after['bytes_used'] - before['bytes_used']
        ids = [*INDEX_NAMES, *(c for c in db.rq_watchlist('all') if listed is None or c in listed)]
    else:
        for scope in ('v4', 'all'):
            apis[f'current_snapshot.{scope}'] = {'status': 'skipped', 'reason': 'light mode'}
    result['websocket'] = probe_ws(ids)
    check(apis, 'quota_after', sdk.user.get_quota, quota_fields)
    return result


def render(result):
    apis, ws = result['apis'], result['websocket']
    rows = '\n'.join(f"| `{name}` | {v['status']} | {v.get('elapsed_ms', '—')} | "
                     f"{v.get('rows', '—')} | {v.get('error_type', v.get('reason', '—'))} |" for name, v in apis.items())
    q = apis.get('quota_after', apis.get('quota_before', {}))
    mb = lambda k: f'{q[k] / 1024**2:,.2f} MiB' if q.get(k) is not None else '未确认'
    live = apis.get('get_live_ticks.auction', {}).get('symbols', {})
    equity_auction = next((v for c, v in live.items() if c != SH_INDEX), {})
    idx = apis.get('get_live_ticks.index_day', {}).get('symbols', {}).get(SH_INDEX, {})
    return f"""# 米筐实时接口权限实测与最小必需清单

本次复测：`{result['checked_at']}`（北京时间）；行情样本日：`{result['sample_day']}`；模式：`{result['benchmark_mode']}`。

## 给谢总：先谈实时权限和计费，再谈价格

- **此前用户提供的实测**：核心实时权限已开，`auth_reply` 返回 19 项权限；5,029 个 `tick_` 频道在 **282 ms** 内全部获订阅确认。`current_snapshot` 单次调用实测 **43 ms–2.2 s**，这是客户端调用耗时，不等同于交易所到客户端延迟。
- **本次复测**：WebSocket 状态 **{ws['status']}**，订阅 **{ws.get('subscribed', '—')}/{ws.get('requested', '—')}**，确认耗时 **{ws.get('subscribe_ms', '—')} ms**。识别出的推送权限：{', '.join(ws.get('permissions', [])) or '未确认'}。非交易时段的订阅确认不等于收到盘中 tick。
- **1 GB 流量计费陷阱**：此前 4 指数约 889 B/次，V4＋指数 429 只约 3,460,445 B/次，全市场 5,029 只每次至少 4.03 MB。每 3 秒轮询 4 小时，约 16.6 GB 或至少 19.3 GB。按 898 MB 可用余额、无调用间隙估算，约 **11–13 分钟** 耗尽；服务器此前观察到约 15 秒延迟入账。不要把高频全量轮询作为试用方案。
- 本次配额：类型 **{q.get('license_type') or '未确认'}**，有效天数 **{q.get('remaining_days', '未确认')}**，当日上限 **{mb('bytes_limit')}**、已用 **{mb('bytes_used')}**、余额 **{mb('bytes_remaining')}**。SDK 将 `bytes_limit` 定义为**日限额**；请销售书面确认重置时间、跨日累计限制及各接口是否共池。

## 四大核心能力

| 能力 | 本次轻量证据 | 谈价关注点 |
| --- | --- | --- |
| `current_snapshot` | 指数 {apis.get('current_snapshot.indices', {}).get('status', '未运行')}；小池 {apis.get('current_snapshot.sample', {}).get('status', '未运行')} | 仅作补帧与断线兜底，不买高价轮询流量 |
| 3 秒级 `LiveMarketDataClient` 协议、`get_live_ticks`、`get_price(tick)` | WSS {ws['status']}；指数日内 tick {idx.get('rows', '—')} 条、中位间隔 {idx.get('median_tick_gap_s', '—')} 秒；历史 tick {apis.get('get_price.tick', {}).get('status', '未运行')} | 优先 `tick_equity` ＋ `tick_index` 固定年费推送；历史取数仍需单独确认 |
| 集合竞价 | `get_open_auction_info` {apis.get('get_open_auction_info', {}).get('status', '未运行')}；股票样本虚拟价 tick {equity_auction.get('virtual_ticks', '—')} 条 | 09:15–09:24:59 仅在 `volume == 0` 且 `a1 == b1 > 0` 时取 `a1`、`a1_v`；09:25 后 `last == open`、`volume > 0` 才是正式撮合样本 |
| 指数实时行情 | `000001.XSHG` 订阅确认：{ws.get('sh_index_subscribed', '未确认')}；指数快照实返回：{', '.join(apis.get('current_snapshot.indices', {}).get('index_ids_present', [])) or '未确认'} | 明确上证、深证、创业板、沪深300四个频道均纳入合同 |

**覆盖边界**：联动库可向米筐请求的 V4 为 {result['catalog']['v4_rq_count']} 只、全库 {result['catalog']['all_rq_count']} 只。`920799 艾融软件` 保留在联动卡片，标注「北交所30cm(需券商端观察)」；不对 `.BJ`、`.XBSE` 发起直接查询。名录核验：{result['bse_920799'].get('compatibility', '未确认')}。

## 分阶段最小采购清单

1. **周一 Demo**：沪深 `tick_equity + tick_index`（或省流量 `current_snapshot` 暂代）；`get_open_auction_info`、`get_trading_dates`、基础证券主数据与昨收/涨停价字段。题材与行业映射先用本地双层库，`get_live_ticks` 用于补验和回放，并非实时排序唯一依赖。
2. **李教授步骤二回测**：点时历史 `get_price(1d/1m/tick)`、复权、`get_live_ticks` 可回溯范围、`get_open_auction_info`、历史 ST/停牌、股本 `get_shares`；按需补申万二级/概念及其有效日。同花顺涨停排序分不是已核验的米筐接口，另行取得授权数据或用明确标注的自研替代列。
3. **后续严重异动**：沪深主板及基准指数不复权日线、前收及涨跌停价、证券上市/更名/ST/暂停状态和交易日历；风险与严重异常波动公告继续走免费沪深交易所官方公告，不购买米筐公告模块。

**直接砍掉**：期货、期权、可转债、ETF、基金、现货、港股、海外市场；财报、研报、一致预期、宏观；供应链图谱 `get_supply_chain`；昂贵的 Level-2 逐笔成交和委托；科创板盘后固定价格交易。`get_close_auction_info` 不作为本阶段硬需求；空返回不等于无权限。

## 给销售的报价要求

请给只含沪深股票与指数 `tick_equity + tick_index`、快照兜底、基础日线/分钟/复权以及行业概念的**固定年费、实时推送不限流量**报价。要求书面说明并发频道数、推送频率、断线恢复、历史保留期与快照/补数独立预算；不要接受用每次 3–4 MB 的 `current_snapshot` 计量替代推送。按基础包和历史 tick 增购两档报价，不捆绑无关模块。

## 本次复测明细

`ok` 表示调用返回非空；`no_data` 表示返回空，不推断权限；`error` 只保留安全异常类型。字段、样本计数、指数与竞价明细见同目录 JSON。

| 接口 | 状态 | 耗时 ms | 行数 | 备注 |
| --- | --- | ---: | ---: | --- |
{rows}
"""


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--env-file', default='.env')
    p.add_argument('--db-path', default='data/monster_dual_layer_db.json')
    p.add_argument('--output-json', default=JSON_PATH)
    p.add_argument('--output-md', default=MD_PATH)
    p.add_argument('--date', type=lambda v: date.fromisoformat(v).isoformat(), default=SAMPLE_DAY)
    modes = p.add_mutually_exclusive_group()
    modes.add_argument('--skip-heavy', action='store_true', help='默认行为：仅用轻量样本')
    modes.add_argument('--full-benchmark', action='store_true', help='显式允许 V4 和全库快照与订阅压测')
    args = p.parse_args()
    try:
        load_env(args.env_file)
        result = run(MonsterDB(args.db_path), args.date, args.full_benchmark)
        write_json(args.output_json, result)
        md = Path(args.output_md)
        md.parent.mkdir(parents=True, exist_ok=True)
        md.write_text(render(result), encoding='utf-8')
    except Exception as exc:
        print(f'探针无法完成：{type(exc).__name__}', file=sys.stderr)
        return 1
    print(json.dumps({'json': args.output_json, 'markdown': args.output_md,
                      'sdk': result['apis']['sdk_init']['status'], 'ws': result['websocket']['status']}, ensure_ascii=False))
    return int(result['apis']['sdk_init']['status'] != 'ok' or result['websocket']['status'] != 'ok')


if __name__ == '__main__':
    raise SystemExit(main())
