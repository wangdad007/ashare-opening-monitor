# Product

<!-- impeccable:product-schema 1 -->

## Platform
web

## Stack
用户确认：本机轻量工作台。原生 HTML / CSS / JavaScript，Python 标准库只读 HTTP 接口，无需 Node 构建或第三方运行依赖。

## Users
本机使用该 A 股开盘监控项目的使用者。当前界面不面向多人公网访问。

## Product Purpose
为现有双引擎研究监控提供可视化工作台，查看后台状态、真实数据覆盖、候选、报告与日志。

## Operating Context
现有 Python 命令行与 macOS launchd 后台服务继续独立运行；前端默认读取已安装运行副本，不重复启动行情任务。

## Capabilities and Constraints
- 只读接口，不更改数据库、策略、后台服务和邮件授权。
- 区分服务存活、数据完整和开盘验收；缺失不记为零，不将零候选解释为全市场无信号。
- 合成演示、手动报告与真实冻结报告明确标记，不制造实时行情或收益曲线。
- 仅监听 127.0.0.1；不读出环境变量、SMTP 凭据、收件地址等秘密。
- 不自动交易，评分不是概率；前端不启用正式邮件。

## Evidence on Hand
`README.md`、`docs/`、现有 SQLite 数据库、开盘验收 JSON 与本地邮件预览。尚无真实长期收益证据，不得填造。

## Product Principles
- 真实数据优先于装饰性演示。
- 数据缺口与服务状态同等清楚。
- 默认安全、可追溯、只读。
