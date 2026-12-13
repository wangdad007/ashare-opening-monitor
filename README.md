# 沪深主板 10cm 异常波动监控

按 2026-07-06 规则监测沪深非 ST 主板 10cm 股票。**不开仓、不下单；盘中触达不等于交易所正式认定。** 旧版「潜在涨停 / 板块补涨」评分已移除；历史留档仍可读取。

## 快速验证与接入

```sh
.venv/bin/python -m ashare_monitor demo
.venv/bin/python -m ashare_monitor premarket-brief --provider demo
.venv/bin/python -m ashare_monitor benchmark-latency
.venv/bin/python -m ashare_monitor --provider rqsdk probe
.venv/bin/python -m ashare_monitor sync-notices --date 2026-10-09 --offline \
  --cache-dir reports/formula-verification-202610/cache
```

上述演示不发送邮件。`sync-notices` 只读导入验算缓存，将公告和重算状态写入运行库；正式使用时应先同步监控日前至少 30 个交易日的公告，之后每日同步。未同步期间由可核验历史行情估算状态。遇到缺少 `s3_reset_day` 的旧台账，有历史官方公告时计算会按 V3.0 自动重放；重新执行 `sync-notices` 可将新结构写回库。`benchmark-latency` 只衡量纯 Python 计算，不含行情网络、序列化、SQLite、邮件与网页。

- **米筐 RQSDK（唯一真实行情源）**：先查看 `config.rqsdk.example.json` / `config.live.json`。取得授权后，在同一运行环境执行 `.venv/bin/python -m pip install -r requirements-rqsdk.txt`，使用 `RQDATAC_USERNAME` / `RQDATAC_PASSWORD`、`RQDATAC_URI` 或 `RQDATAC_LICENSE`，再以 `--config config.live.json --env-file .env probe` 检查能力。没有 SDK 或凭据不影响演示、公告同步及只读工作台；实盘时效和具体模块权限必须另验。
- **合成演示 `demo`**：离线本地烟测与单测专用，不连接外网、不发邮件。旧版匿名源（开盘啦/新浪/东财）及 Tushare / Gateway 适配器已精简下线。

## 立即运行

Python 3.9+，业务运行无第三方 Python 依赖。在终端执行：

```sh
cd "/你的项目路径"
python3 -m ashare_monitor demo
```

macOS 也可双击 **启动演示.command**。命令会显示两封 HTML 邮件预览的本机路径，直接在浏览器打开；所有股票代码后缀 .MOCK，全部为虚构证券，不是真实股票名单。

```sh
python3 -m unittest discover -s tests -v   # 自动化测试
python3 -m ashare_monitor doctor          # 检查配置，不显示秘密
python3 -m ashare_monitor history         # 查看已留档报告
python3 -m ashare_monitor --help          # 所有命令
```

## 本机监控工作台

macOS 可双击 **启动工作台.command**，然后打开 <http://127.0.0.1:8765>。也可以在项目目录执行：

```sh
python3 -m ashare_monitor.web
# 自选端口 / 已有运行目录：
python3 -m ashare_monitor.web --port 8766 --runtime-dir "/已有的运行目录"
```

- **六个页面**：监控总览、双引擎候选、数据健康、历史报告、运行日志、系统配置。
- **读取真实留档**：优先读取 `~/Library/Application Support/AshareOpeningMonitor` 下已安装运行副本（存在 `config.live.json` 时），否则读取当前项目；可用 `--runtime-dir` 覆盖。
- **只读、本机访问**：仅监听 `127.0.0.1`，不修改数据库、不启动行情任务、不改变邮件授权、不执行交易。无需 Node 构建或第三方 Python 运行依赖。
- **保留数据限制**：原始接收间隔图、各项输入覆盖、冻结入库时间和独立开盘验收分别显示。缺失不填零，演示不混入总览，零候选不等于全市场没有信号。
- **交互**：日期切换、双引擎与市场筛选、候选评分展开、报告详情和已生成邮件预览、脱敏日志检索；间隔图支持鼠标、方向键和数据表。
- 总览与数据健康在查看今日时每 30 秒刷新；这只是页面读取频率，不是行情采集频率。服务状态、日志与配置展示的是**当前状态**，不会冒充所选日期的历史状态。
- `Ctrl+C` 停止网页服务，不影响现有独立行情后台。更改代码后重新启动工作台即可；本次不复制或覆盖已安装运行副本。

前端源码位于 `ashare_monitor/web_static/`，只读 HTTP 接口为 `ashare_monitor/web.py`。

## 构建安装包与兼容性验证

业务运行仍不需要第三方 Python 库；下面的工具仅用于构建与验证，放在独立虚拟环境中，不升级 macOS 自带 Python 的全局库。

```sh
python3 -m venv .venv                       # 也可用 python3.12 创建
.venv/bin/python -m pip install -r requirements-build.txt
.venv/bin/python -m build --wheel --no-isolation --outdir dist
.venv/bin/python -I scripts/verify_package.py dist/ashare_opening_monitor-1.0.0-py3-none-any.whl
```

`--no-isolation` 只在上述已安装构建依赖的 `.venv` 内使用；不要交给系统旧版 setuptools 构建。默认 `python -m build --wheel` 也可使用其自身的构建隔离。

验证脚本检查元数据、前端资源和两个控制台入口，再创建全新临时环境，从源码目录之外安装 wheel 并运行合成演示、两封本地预览及只读网页 HTTP 检查。不会采集真实行情、读写生产数据库或发送邮件。wheel 安装不代替现有运行配置；实际使用时可指定 `--config` 或 `--runtime-dir`。

PDF 工具、检查器解析模块、zsh、代理与浏览器自动化的处理见 [兼容性说明](docs/COMPATIBILITY.md)。

## 已实现

- **邮件 A**：S1 同向累计（含 3/4 预警）、S2 十日、S3 三十日；**邮件 B**：A1 三日复合偏离及 A2 换手。两个级别独立，双重触发同时列入两封邮件，不按数量截断。
- **V3.0**：严格主板范围、排除新股前五个交易日，按市场交易日历限制窗口。价格偏离按当日参考前收复利计算，先四舍五入至两位小数再判阈值（正向原始切点 = 公告阈值 − 0.005 pp，负向 = 公告阈值 + 0.005 pp），取最短达标子窗。
- A1/A2、S1、S2、S3 分别维护重算日：S2 不清 A1/S1/S3，S1 清 S3。A2 必须有完整的连续 3 个市场交易日换手窗口，比较之前 5 个有效交易日；成交股数以无限售流通股数为分母，无有效分母时不推测。
- 根目录的 V3.0 规则手册和全周期对账报告可用 `python3 -I scripts/render_rules_and_report_pdfs.py` 重建；默认使用本机 Chrome 与 `reports/formula-verification-full/` 下的 Markdown、JSON，不联网抓取数据。可用 `--output-dir` 先渲染到其他目录。
- 09:20–09:29 预计算与指数情景简报，09:30–09:35 全量评估，09:33 记录检查点；09:35 冻结后仅对候选补充特征，09:36–09:37 预览/发送；17:30–18:30 同步三个官方公告源并校准下一日状态。
- 保留邮件批准指纹、防重复投递、预览 HTML 转义、模拟永不发送，以及隔离的只读本地工作台。前向评估按规则与提醒状态分组，旧报告保留历史分段。

## 配置与真实运行

配置见 **config.json**；凭据只放环境变量或权限为 600 的本地 .env，程序不会执行 .env 中的 shell 命令。

```sh
cp .env.example .env
chmod 600 .env
# 用编辑器填写自己的 API 与 SMTP 凭据，不要提交或发到聊天中。
```

支持 `provider=rqsdk`（生产）与 `provider=demo`（离线演示）。

**不要直接从演示切到无人值守发信。** 按部署指南依次完成 probe → prepare → 真实交易时段 run → 两封邮件 preview → 用户确认 → 启动后台服务。

## 云服务器（Docker Compose）

填写 `.env` 的 `RQDATAC_LICENSE`，执行 `chmod 600 .env`，保持示例配置 `email.enabled: false`。创建 `data`、`reports` 后执行 `sudo chown 10001:10001 data reports`，再运行 `docker compose build monitor`。PyPI 连接慢时可加 `--build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple`。

用 `docker compose run --rm monitor python -m ashare_monitor --config /app/config.live.json <命令>` 依次验证 `probe`、`prepare --date YYYY-MM-DD`、`premarket-brief --date YYYY-MM-DD`，然后执行 `docker compose up -d monitor`。可选的 `docker compose --profile web up -d web` 仅发布服务器回环端口。在本机运行 `ssh -L 8765:127.0.0.1:8765 user@server` 后访问 `http://127.0.0.1:8765`，不要将无认证的工作台暴露到公网。完整命令见[部署指南](docs/DEPLOYMENT.md)。

## 项目文件

```text
ashare_monitor/
  common.py             配置、时区及数据校验
  calendar.py           本地静态法定交易日历兜底
  providers/            rqsdk（米筐生产源）/ demo（离线合成演示）
  anomaly.py            V3.0 10cm 异动与严重异动核心计算引擎
  official_notices.py   上交所/深交所官方公告抓取、对账与状态台账
  engine.py             点时校验、双引擎编排与候选辅助信息
  storage.py            SQLite 原始快照、候选、缓存、状态
  acceptance.py         开盘窗口快照留档与覆盖验收
  mail.py               邮件渲染、预览确认、防重发
  templates/email.html  可编辑邮件模板
  scheduler.py          交易日调度、09:35 冻结与 17:30 公告校准
  evaluation.py         冻结后的收盘路径评估
  web.py                只读工作台 HTTP 接口
  cli.py                命令行
config.json             策略阈值及数据源配置（无密钥）
.env.example            环境变量字段说明（无真实凭据）
tests/test_system.py    自动化测试
scripts/                演示、公共来源检查、性能验证、服务入口
reports/                本机生成的预览、测试和接口检查报告
data/                   SQLite 数据库、缓存及日志
deploy/                 launchd / systemd 自动运行配置
Dockerfile              容器构建文件
docker-compose.yml      RQSDK 调度与可选只读工作台
requirements-rqsdk.txt  可选米筐 SDK 版本
```

## 3 秒涨速与双层妖股联动 Demo

独立命令 `surge-demo`，不更改原开盘/严重异动引擎、调度或邮件审批。要求本地已有
`data/monster_dual_layer_db.json`（可用 `--db-path` 指定）。默认不发邮件。

```bash
# 离线验收：合成行情、12 帧、5 封 HTML/JSON 预览，不调用米筐
.venv/bin/python -m ashare_monitor --config config.live.json --env-file .env surge-demo --mode replay --source synthetic --date 2026-12-11

# 周一建议：在北京时间 09:15 前启动，先看本地预览
.venv/bin/python scripts/run_monday_surge_demo.py --mode snapshot --scope smart --date 2026-12-14

# 推送版：smart 默认订阅 V4 与四大指数，试用账号仍受配额保护
.venv/bin/python scripts/run_monday_surge_demo.py --mode ws --scope smart --date 2026-12-14

# 小样本历史回放：首次拉取，之后按日期与证券池复用 gzip 缓存，无米筐调用
.venv/bin/python scripts/run_monday_surge_demo.py --mode replay --source rqdatac --date 2026-12-11 --core-limit 2

# 真实盘中记录回填：北京时间 15:05 后运行
.venv/bin/python scripts/run_monday_surge_demo.py --mode backfill-ledger --date 2026-12-14

# 轻量权限复测；报告只写本地。除非明确安排流量，不加 --full-benchmark
.venv/bin/python scripts/probe_rqdatac_realtime.py --env-file .env --skip-heavy
```

- **实时发送是显式选项**：只在 `snapshot` / `ws` 加 `--send-email` 才会连接所配置的 SMTP。支持 SSL 465 或配置 `SMTP_SSL=false` 的 STARTTLS 587。发送最多 60 封/自然日，跨两个实时传输模式累计；股票代码和定时窗口分别冷却 180 秒。SMTP 接收不等同于收件箱送达。
- **试用配额**：`smart` 每 3 秒轮询四大指数与 6 只精选股；可改为 `--core-limit 30`，但会更早降级。竞价、早盘、午后、尾盘各允许一次扩围的两帧扫描，上证确认拐点也可触发扩围。默认扩围 V4 425 只，`--wide-scope all` 扩至库内所有 5,025 只沪深股。`--scope v4/all` 连续轮询不是试用推荐方案。
- **预算边界**：默认 350 MiB/日（计入已见账户用量）与服务端 150 MiB 安全底线。快照以保守估算扣账，WS 以网络字节估算；服务端计费可能延迟，两者都不是米筐的计费承诺。接近预算时缩到指数与最多 2 只 S 级股，再缩到指数或暂停。索引行情、订阅覆盖与能否构成涨速排名以实际收到的有效帧为准。
- **输出口径**：`reports/surge_demo/YYYY-MM-DD/` 保存 HTML/JSON，`data/surge_alerts_ledger.jsonl` 含送信、预览及限流状态。回放单次内去重，重新回放仍可生成独立预览；历史行情时间不能用于计算实时接收延迟。实时台账回填用信号时价格作分母，取目标时刻及之后不足一分钟的非复权分钟收盘价；午休、停牌、临近收盘缺数据时保留空值，不补造结果。回填摘要的正收益率是已观测样本口径，不是策略准确率。
- **北交所边界**：`920799 艾融软件` 保留于联动卡片并明确提示需券商端观察，不订阅、不向米筐发出该股票的快照、历史或回填请求。

### 李教授步骤二插件

`ashare_monitor/surge_factors.py` 定义 `QuoteTick`、`MarketTickContext`、`TriggerSignal` 与 `TriggerFactor`。
通过 `--factor-plugin module.path:ClassName` 启动时动态加载本机可信的无参类；参数可重复，叠加多个因子。
同名 `professor_li` 替换默认空插槽，不需要修改主引擎、联动库或邮件渲染。不在运行中重载源文件。

`ctx.extensions[order_book_id]` 可由点时数据集成提供以下可选值；因子也可通过
`TriggerSignal.metrics` 随信号输出这些字段，邮件自动显示。Demo 不把未接入的值填成 0 或伪造排名。

| 扩展字段 | 含义 |
| --- | --- |
| `ths_limit_up_rank_score` | 同花顺涨停排序分 |
| `limit_up_count` | 当天截至当前时点的全市场涨停家数 |
| `intraday_max_return_zscore` | 日内最大回报/波动率 Z-score |
| `turning_point_signal` | 上涨转折点信号 |

## 交付文档

- [数据源调查、实际接口核验与权限缺口](docs/DATA_SOURCE_REPORT.md)
- [算法、权重、点时约束与评估定义](docs/ALGORITHM.md)
- [使用与自动部署指南](docs/DEPLOYMENT.md)
- [授权网关、原始数据及后续路径格式](docs/DATA_CONTRACT.md)
- [测试与历史验证状态](docs/TEST_REPORT.md)
- [开盘啦匿名接口吞吐实测（2026-11-30）](docs/KAIPANLA_THROUGHPUT_REPORT.md)

## 尚不能据此宣称的事

- 没有真实且时效有效的行情，就不能宣称已捕获任何真实股票。
- 没有当时可得的数据与成分版本，就不能宣称完成了可靠历史回测。
- 未装载进 launchd / systemd 的配置文件，不等于后台服务已部署运行。
- 未经本人确认的邮件不会发送；模拟名单即使已确认模板也禁止发出。
- 资金流向可能是供应商估算，股东数据是低频披露，不能伪装成交易所实时事实。
