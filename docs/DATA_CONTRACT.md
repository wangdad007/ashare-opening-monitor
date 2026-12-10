# 授权行情网关与点时文件规范

适用规则 `2026-07-06`。只监控符合规则的沪深非 ST 10cm 主板；完整名录不是涨幅榜，也不是含基金/债券/指数的混合列表。提供方应能给出 35–45 个历史交易日及准备日的日历和历史参考前收价。

## HTTP 协议

环境变量 `MARKET_GATEWAY_URL` 与 `MARKET_GATEWAY_TOKEN`。各操作为 POST JSON，使用 Bearer 授权；除本机测试外强制 HTTPS、拒绝重定向。URL 不包含凭据、查询参数或片段。

| 路径 | 请求 | 返回 |
|---|---|---|
| `/v1/capabilities` | `{}` | 各接口就绪情况、权限、字段和限频 |
| `/v1/calendar` | `{"date":"2026-11-27"}` | `{"calendar":[{"date":"2026-11-27","is_open":true,"previous":"2026-11-26"}]}` |
| `/v1/calendar` | `{"start_date":"2026-11-01","end_date":"2026-11-30"}` | `trading_dates` 或包含 `is_open` 的完整 `calendar` 数组 |
| `/v1/prepare` | `{"date":"2026-11-27"}` | 准备日的股票池、日历、指数和历史（日线字段见下，不要求实时价） |
| `/v1/snapshot` | `{"asof":"2026-11-27T09:34:45+08:00"}` | 当前点时批量快照，不在热路径逐股下载分钟数据 |
| `/v1/enrich_candidates` | `{"date":"2026-11-27","codes":["600000.SH"],"asof":"2026-11-27T09:35:00+08:00"}` | `{"stocks":{"600000.SH":{"minutes":[],"concepts":[],"chains":[]}}}`，补充已入选证券，不改变法定触发 |

## 快照字段

根对象：`schema_version: 1`、`mode: "live"`、带时区的 `asof`、`source`、`market_coverage.expected`（真实目标数，不能以响应数倒填）、`calendar`、按交易日的 `trading_dates`、`indexes`、`stocks`。演示另用 `mode: "demo"`；运行 `python3 -m ashare_monitor demo` 可见合成示例，不得改 mode 或时戳冒充实盘。

- `indexes` 以 `000002.SH`（上证 A 股指数）、`399107.SZ`（深证 A 股指数）为键。两者均必需，不能代以上证综指或深证成指。实时字段为 `price/pre_close/timestamp/available_at`；`daily` 含 `date/close/pre_close`。
- `stocks` 每项含 `code`、`name`、`market: "MAIN"`、`listing_date`、明确的 `st/suspended/delisted/special_rules/no_limit` 布尔状态和 `metadata_available_at`。支持 `.SH/.SZ` 及其已知供应商别名；模拟 `.MOCK` 不进入真实池。
- 每股 `quote`：`price/pre_close/high/upper_limit/lower_limit/volume/amount/timestamp/available_at`。`pre_close` 是当日参考前收，不等于直接搬用昨收（除权除息）。涨跌停价优先返回官方有效价格；显式标记无涨跌幅限制、复上市首日和退市整理首日。供应商未给涨跌停但确认适用 10% 时才使用分位四舍五入公式。
- 每股 `daily`：历史 `date/close/pre_close/high/low/volume/amount/suspended/no_limit/st/available_at`。确认停牌的交易日可显式传仅含 `date/suspended` 的记录；不能用丢行冒充停牌。禁止将不完整或未来日线塞入法定窗口。
- 每股及每条历史日线的 `free_float_shares` 必须是**无限售流通 A 股数**；`turnover_pct` 仅在供应商已证实使用相同分母时可作为替代。不能用自由流通指数口径、总股本或市值替代。缺失时 A2 不推测。
- `enrich_candidates` 可提供 `minutes/industry/concepts/chains/classification/catalysts`。分类与新闻必须有可核验来源和点时时间，不能改变冻结结果；可继续提供原格式的 `fundamentals` 和 `fund_flow` 作辅助。网关未授权辅助接口时不丢弃法定触发。

单位：价格和成交额为元，成交量、股本为股；涨幅和换手率为百分数（`3.5` 表示 `3.5%`）。分钟字段为 `start/end/open/high/low/close/volume/amount/available_at`；精确区间为 `[09:30,09:33)` 的三根以及 `[09:33,09:34)` 的单根。仅使用已完成、在决策点可得的时间段，禁止回填假时戳或将集合竞价混入。

## V3.0 异动计算与状态

- A1/S2/S3 用每个有效日的 `close / pre_close` 连乘计算个股区间收益，减去法定基准指数同期收益。偏离值先四舍五入至两位小数再判阈值，等价的原始切点为正向 `19.995% / 99.995% / 199.995%`，负向 `-19.995% / -49.995% / -69.995%`；压制价使用同一切点，不对原始偏离逐日舍入。
- A2 必须有完整的连续 3 个市场交易日换手数据，且起点不早于普通异动重算日；其日均换手率须达到之前 5 个有效交易日日均值的 30 倍，且 3 日累计达 20%。不足 3 日或换手率分母无法核验时不以短窗或其他股本口径代替。
- `anomaly_states` / `/api/notices` 分别用 `ord_reset_day`、`s1_reset_day`、`sev_reset_day`、`s3_reset_day` 表示 A1/A2、S1、S2、S3 的重算日。S2 不清 A1/S1/S3；S1 清 S1 队列与 S3。旧记录缺少 `s3_reset_day` 时，网页台账暂显示 `sev_reset_day`，显式空值不回退；计算有此前官方公告则重放，没有则保留旧状态的保守回退。`sync-notices` 会按新矩阵重建并持久化公告派生状态。

## Tushare 参考信息文件

可选 `data/reference.json`，必须是已获授权或人工核对的真实资料：

```json
{
  "stocks": {
    "你的证券代码": {
      "classification": {
        "source": "你拥有权限的板块数据产品或可核验资料",
        "available_at": "带时区的真实可得时间",
        "eastmoney_concepts": [],
        "ths_concepts": [],
        "chains": []
      },
      "disclosures": [],
      "catalysts": []
    }
  },
  "relationships": []
}
```

这是结构说明，不是可用于实盘的资料文件。程序默认不提供虚构概念映射。股东人数、前十大流通股东、公告和板块映射的数据接口权限需单独采购或导入。资金指标不能用 reference.json 的陈旧快照冒充实时资金；需要在授权网关每轮提供。

## 后续结果路径

`evaluate --report-id ... --outcomes ...` 读取：

```json
{
  "mode": "live",
  "source": "你的授权分钟或逐笔数据产品",
  "stocks": [{
    "code": "你的真实证券代码",
    "day": "交易日期",
    "complete_session": true,
    "end": "当日15:00:00+08:00的完整ISO时间",
    "bars": [{"start": "...", "end": "...", "open": 0, "high": 0, "low": 0, "close": 0}]
  }]
}
```

上面 0 为占位符，实际必须为正价。bars 仅包含决策之后到收盘的有序非重叠路径；集合竞价 / 午间休市按供应商定义处理，必须由供应商保证全时段覆盖，`complete_session` 不能盲目设 true。数据不足标记 pending，不计为失败。程序能验证区间与 OHLC，但不能靠一个布尔字段证明底层数据确实完整。
