# 授权行情网关与点时文件规范

该网关是用户自有或获授权供应商的归一化层，不是免费行情地址。程序不会扫描接口、抓取未公开接口、规避验证码或绕过登录。全市场覆盖是沪、深、北 A 股，不能把指数、基金、B 股、债券混入。

## HTTP 协议

配置 `MARKET_GATEWAY_URL=https://your-licensed-gateway`、`MARKET_GATEWAY_TOKEN`。所有操作使用 POST JSON，鉴权 `Authorization: Bearer ...`。除本机测试外强制 HTTPS；拒绝重定向，防止 Token 随跳转外泄。地址不能包含用户名、密码、查询字符串或片段。

- `POST /v1/capabilities`：返回每个接口权限、数据延迟、分钟标签定义、单位、批量上限和频率限制的对象。
- `POST /v1/calendar`：请求 `{"date":"2026-11-27"}`；返回 `{"calendar":[{"date":"2026-11-27","is_open":true,"previous":"2026-11-26"}]}`。必须来自正式交易日历；没有记录就停止，不用工作日近似代替法定休市。
- `POST /v1/prepare`：请求 `{"date":"2026-11-27"}`；供应商预热证券元数据、过去十日以上日线、上一交易日开盘分钟和当前有效的板块成分映射。
- `POST /v1/snapshot`：请求 `{"asof":"2026-11-27T09:34:45+08:00"}`；返回下述批量快照。不要仅返回涨幅前 N 名。建议将成交、Level-2 和新闻合并后批量返回，而不是应用端逐股 HTTP 拉取。

超时与 5xx 最多重试一次。401/403/429 不自动重试。遵循供应商额度，配置请求最小间隔和开盘轮询周期；还须评估整轮请求耗时能否满足 60 秒时效门槛。

## 快照字段

完整可执行示例：运行 `python3 -m ashare_monitor demo`，生成的 `synthetic_snapshot.json` 覆盖全部字段。**示例中的股票、概念、新闻、资金、关联全部是虚构的，不得转换 mode 或改时间戳冒充实盘数据。**

根对象：

| 字段 | 含义 |
|---|---|
| `schema_version` | 固定为 1 |
| `mode` | `live` 或 `demo`；真实网关只能返回 live，且必须确实是真实授权数据 |
| `asof` | 数据快照时间，带时区的 ISO8601 |
| `source` | 实际供应商与数据产品名称 |
| `environment` | 决策时已经确定的市场环境标签；没有可靠标签使用 unknown，不能用收盘结果反标早盘环境 |
| `market_coverage.expected` | 本轮应覆盖的全市场证券数量，不能以收到的数量倒填；Tushare 口径为预先排除 ST/新股后的预热股票池 |
| `market_coverage.received` | 收到的数量（引擎会重新以实际数组长度计算覆盖率） |
| `calendar` | 含决策日 is_open 和真实上一交易日的记录 |
| `stocks` | 逐股记录 |
| `relationships` | 有来源、可得日期的产业链 / 业务关联边 |

每只证券：

- `code`：六位代码 + `.SH/.SZ/.BJ`。模拟记录使用 `.MOCK`，实盘不接受。
- `name`、`listing_date`；`market` 只允许 `MAIN/CHINEXT/STAR/BSE`。
- `st/suspended/delisted/special_rules`：明确的布尔状态，不能缺失或用字符串替代。
- `metadata_available_at`：这份证券元数据首次可得的时间。历史回放不能导入今天的证券状态作为历史状态。
- `industry`、`eastmoney_concepts`、`ths_concepts`、`chains` 分别存储，不能相互混用。当前映射要有源头，历史映射必须是当时版本。可选 `classification`：`source`、`available_at` 及上述三个分类数组。
- `quote`：`price/pre_close/open/high/upper_limit/volume/amount/turnover_pct/timestamp/available_at`。`upper_limit` 是当日有效涨停价，来自权威行情，含除权和特殊规则处理。程序不会简单按固定涨幅推算。
- `minutes`：同时含今日和上一真实交易日的开盘分钟，每根含 `start/end/open/close/high/low/volume/amount/available_at`。时间区间必须恰好一分钟，首根从 09:30 开始；集合竞价不能混入。只接受已结束且已可得的完整分钟，重复区间报错。
- `daily`：至少十个历史交易日，升序或降序均可；每条含 `date/volume/amount/high/close/available_at`。当日日线一律不参与 MA5/MA10 和前高计算。
- `fundamentals`：`total_mv/circulating_mv/free_float_shares/float_shares`，可选 `shareholder_count/shareholder_change_pct/top10_float_ratio`，并附 `report_period/published_at/source`。
- `disclosures`：独立的低频股东披露列表；每条附 `report_period/published_at/source`，以及股东人数或前十大流通股东比例。不可仅用报告期推断发布日期。应将低频披露与每日市值分别维护。
- `fund_flow`：缺权限时设 null。有效记录含 `net_inflow/kind/source/timestamp/available_at`。`kind=vendor_estimate` 为供应商定义估算；`trade_classified` 为按成交方向分类算法；两者均不等于交易所公布的“真实主力净流入”。目前适配器没有自行提供逐笔或 Level-2 数据。
- `catalysts`：缺失则空数组。每条含 `title/source/url/strength/published_at/available_at`；url 要为 HTTPS；`strength` 是有依据的人工 / 供应商研究标注，范围 0—1，不是模型自动虚构新闻。
- `events`：供应商个股异动原始事件及 `source/available_at`，留档备用；当前评分由可计算量价触发，不为某供应商事件标签额外重复加分。

产业链边：`{"a":"...","b":"...","kind":"supply_chain","weight":0.9,"description":"...","source":"公告链接或授权数据来源","published_at":"...+08:00"}`；kind 仅支持 supply_chain 或 business。weight 是研究标注，不是概率。只有相同 chains 标签不能独立建立上下游证据。同一行业也不能单独建立补涨关系。后续可按公告强度更新权重，但不能事后改写冻结候选。

### 单位与窗口

- 价格：人民币元；成交额、流通市值、总市值：人民币元。
- 成交量 / 股本：股，不是手。Tushare 历史日线 vol 为手，因此乘 100；amount 为千元，乘 1000；实时和历史分钟 vol 为股，amount 为元；daily_basic 市值万元、股本万股，分别乘 10000。
- 涨幅、换手率：百分数，如 3.5 表示 3.5%；比例、置信度、前十大流通股东占比用 0—1。
- `[09:30,09:33)` = 09:30—09:31、09:31—09:32、09:32—09:33 三根完整分钟。
- “9:33 单分钟” = `[09:33,09:34)`，9:34 之后才可能已结束并收到。不会在 9:33:00 将其当完整数据。
- 今日与昨日窗口必须完全一致，任意一根缺失或昨日分母为零则量比缺失，而非无穷大或部分累计。
- 所有时间带时区；无时区、未来、过时、重复 / 重叠分钟不会被当成正常行情。引用历史分钟时，`available_at` 仍须反映本系统或供应商当时真正知道它的时间，不能随意回填。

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
