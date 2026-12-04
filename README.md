# A股开盘异动监控与补涨研究系统

按同目录《异动检测通知系统.pdf》实现的本地 Python 项目。**不自动交易，不保证涨停，评分不是概率。**

> 当前状态：匿名组合源已接入，当前Mac后台服务已安装，正式邮件保持关闭。沪深北官方现行池5581只已核验；新浪162/172个分类通过完整成分校验，目录仍为部分覆盖。开盘窗口、全量今日分钟和真实长期效果未通过验收，不把盘后或合成数据冒充开盘选股。

> 2026-11-30 需求更新：允许使用正常返回数据的匿名接口，不再将正式授权 API 作为所有数据源的接入前提。Tushare 仍按该产品要求使用 Token；匿名组合源已接入并完成有限盘后实测。详见 [需求调整](docs/REQUIREMENT_UPDATES.md) 和 [最新剩余问题修复](docs/REMAINING_REPAIR_REPORT.md)。

## 2026-11-30 接入修复

已新增 **`kaipanla` 匿名组合数据源**，不再只有验证脚本。真实配置使用 `config.live.json`，演示默认配置仍为 `config.json`。

```sh
python3 -m ashare_monitor --config config.live.json probe
python3 -m ashare_monitor --config config.live.json prepare --date YYYY-MM-DD
python3 -m ashare_monitor --config config.live.json warm-history --date YYYY-MM-DD
python3 -m ashare_monitor --config config.live.json prepare-topics --date YYYY-MM-DD
python3 -m ashare_monitor --config config.live.json scan --count 10
```

全市场发现目标每1秒，带时戳报价和分钟使用独立后台队列，默认每5秒评分。**不承诺所有股票的全部指标每秒更新**。分钟、日线和字段缺失独立处理；输入不完整时报告标记 partial，不能宣称全市场无候选。

- [当前真实接入方式与限制](docs/LIVE_INTEGRATION.md)
- [最新剩余问题修复与限制](docs/REMAINING_REPAIR_REPORT.md)
- [第一轮修复及实测结果（历史状态）](docs/REPAIR_REPORT.md)

原架构页是修复前快照；以下旧资料中“未接入开盘啦”“轮询20秒”等历史描述，以本节及新修复报告为准。首次正式邮件仍须本人确认。本次用户已选择当前Mac部署，后台服务已安装；运行副本与维护方式见修复报告。

## 立即运行

Python 3.9+，业务运行无第三方 Python 依赖。在终端执行：

```sh
cd "/你的项目路径"
python3 -m ashare_monitor demo
```

macOS 也可双击 **启动演示.command**。命令会显示两封 HTML 邮件预览的本机路径，直接在浏览器打开；所有股票名称带“样本”、代码后缀 .MOCK，全部为虚构证券，不是真实股票名单。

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

- **引擎 A**：早盘价格 / 斜率 / 持续拉升 / 回落、同窗累计与单分钟量比、MA5/MA10 与标准化量趋势、概念共振、资金、流通市值 / 筹码、带来源的催化，六项独立 100 分评分。
- **引擎 B**：由强势或已涨停龙头触发，验证共同概念或真实业务关系、板块共振及自身量价条件；剔除涨停 / 近板 / 过热 / 无量股票，五项独立 100 分评分。
- 沪深北市场分类；排除 ST、停牌、退市、新股与特殊规则。用当日权威涨停价，而非对所有股票套 10%。
- 严格区分 `[09:30,09:33)` 与 `[09:33,09:34)`；用上一**交易日**同比，未完成分钟不参与；日线不含当日未来信息。
- 匿名开盘啦组合源、Tushare Pro 适配器、用户数据网关和隔离演示。数据来源与可用性分别校验，匿名来源不要求付费Token。
- 两封独立 HTML / 纯文本邮件；无候选与数据异常分别说明；先预览、用户确认后才能正式发送；每天逐引擎防重复。
- 北京时间交易日调度、提前预热、09:35 点时冻结、09:36—09:37 发送窗口；日志轮转、异常停止、SQLite WAL 缓存与留档。
- 候选原始指标与原始快照保存；后续路径评估按引擎、分数段和市场环境分组，记录涨停触及、最高涨幅、回撤范围与时间范围。
- macOS launchd 配置生成器、Linux systemd 模板和 Dockerfile。生成器只生成，不自动安装服务。

## 配置与真实运行

配置见 **config.json**；凭据只放环境变量或权限为 600 的本地 .env，程序不会执行 .env 中的 shell 命令。

```sh
cp .env.example .env
chmod 600 .env
# 用编辑器填写自己的 API 与 SMTP 凭据，不要提交或发到聊天中。
```

支持 `provider=demo/tushare/gateway/kaipanla`。要运行 Tushare，须先取得实时日线、实时分钟、历史分钟及基础数据权限，确认分钟标签 / 集合竞价语义，配置真实板块与业务资料。网关接入见数据契约。

**不要直接从演示切到无人值守发信。** 按部署指南依次完成 probe → prepare → 真实交易时段 run → 两封邮件 preview → 用户确认 → 安装后台服务。首次数据预热可能超过一小时，应提前进行。

## 项目文件

```text
ashare_monitor/
  common.py             配置、时区、日历及数据校验
  providers/            demo / tushare / gateway / 安全 HTTP 客户端
  engine.py             点时特征、板块、双评分与筛选
  storage.py            SQLite 原始快照、候选、缓存、状态
  mail.py               邮件渲染、预览确认、防重发
  templates/email.html  可编辑邮件模板
  scheduler.py          交易日调度与09:35冻结
  evaluation.py         冻结后的结果评估
  cli.py                命令行
config.json             策略阈值及数据源配置（无密钥）
.env.example            环境变量字段说明（无真实凭据）
tests/test_system.py    自动化测试
scripts/                演示、公共来源检查、性能验证、服务入口
reports/                本机生成的预览、测试和接口检查报告
data/                   SQLite 数据库、缓存及日志
deploy/                 launchd / systemd 自动运行配置
Dockerfile              容器构建文件
```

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
