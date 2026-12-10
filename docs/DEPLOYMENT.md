# 配置与自动运行

> 更新：匿名组合源和当前Mac部署已完成，现行运行副本、服务状态与剩余限制见 [REPAIR_REPORT.md](REPAIR_REPORT.md) 和 [LIVE_INTEGRATION.md](LIVE_INTEGRATION.md)。下文最初交付状态保留为历史记录。

## 交付状态

代码已在当前 macOS 环境运行并执行测试；交付 macOS launchd 生成器、Linux systemd 单元、Dockerfile。**没有安装 / 启用后台服务，没有开通供应商权限，没有发送正式邮件。** API Token、分钟权限、板块关联数据及邮箱凭据缺失时，无法完成真实开盘验收。不要把“配置文件已生成”理解为“生产部署已运行”。

## 1. 本机准备

需要 Python 3.9+（推荐 3.12）。项目业务运行没有第三方 Python 依赖。

```sh
cd "/你的项目路径"
python3 -m ashare_monitor doctor
python3 -m unittest discover -s tests -v
python3 -m ashare_monitor demo
```

可以双击项目中的 `启动演示.command`，或执行 `./scripts/run-demo.sh`。macOS 首次可能需要在系统中允许终端访问下载目录。

后续示例均在项目根目录执行。程序默认读取此目录的 config.json。若要运行全局 CLI，可在虚拟环境 `python3 -m pip install -e .`，仍建议显式传 `--config /绝对路径/config.json`。

## 2. 数据授权与供应商验收

### 推荐：授权批量行情网关

若已有券商 / 数据供应商实时行情产品，按 `DATA_CONTRACT.md` 提供 POST 批量网关，配置 provider=gateway。它需要同时提供证券状态、当日涨停价、完整分钟、昨日同期、板块成分、业务关系、披露与行情时间。供应商负责合法授权，程序不会绕过限制。

### 可用适配器：Tushare Pro

取得实际 Token，并分别开通实时日线 `rt_k`、实时分钟 `rt_min`、历史分钟 `stk_mins`。基础资料 / 日线 / daily_basic / stk_limit / trade_cal 也须核对相应积分或权限。

1. `cp .env.example .env`，用文本编辑器填写实际 Token；不要把凭据粘贴到聊天、日志或代码。
2. `chmod 600 .env`。
3. 编辑 config.json：provider 改为 `tushare`。经供应商确认后，将 `tushare.minute_label` 改为 `start` 或 `end`，并在 .env 设置 `MINUTE_SEMANTICS_CONFIRMED=1`。不能仅照抄文档样例推断首根是否为集合竞价。
4. `python3 -m ashare_monitor --env-file .env probe`。报告写入 reports/provider_probe.json。只返回空数组不是成功验收，须在交易时段复核。
5. 执行 `python3 -m ashare_monitor --env-file .env prepare --date YYYY-MM-DD`（目标为真实交易日）。首次全市场昨日分钟预热可能超过一小时，建议开盘前至少 90 分钟启动。默认每个 HTTP 请求间隔 0.6 秒，必须按自己的授权额度调整。
6. 提供带来源和可得时间的 data/reference.json；无概念 / 业务映射时不编造补涨，A 的板块与消息维度也会缺分。完整模式更适合授权网关。详细缺口见 DATA_SOURCE_REPORT.md。
7. 在 09:30—09:35 执行 `python3 -m ashare_monitor --env-file .env run`。检查全市场覆盖、数据陈旧秒数、同窗分钟是否完整、评分与两封预览内容。

`rt_min` 每次最多 1000 行；若接口返回达到上限，程序拒绝疑似截断数据，应调低 batch_size 并复核耗时。当前适配器在开盘启动后持续采集闭合分钟；中途才启动不能用最新一根补造前面几根分钟。若供应商提供官方全日分钟回补，可在授权网关归一化，不应在热路径逐股请求补齐。

Tushare 冷预热还会调用按日全市场历史日线，持久缓存避免每天重复。每日需要更新当日涨停价与元数据，不能使用昨日涨停价。

### 频率与能力验收清单

- 逐次确认返回范围是沪深北全 A 股，不是搜索样本或涨幅前 N 名。
- 核实实时日线 / 分钟 / 历史分钟的价格、量、额单位一致。
- 对一只证券手工核对 `[09:30,09:33)` 三根累计和 `[09:33,09:34)` 单根。
- 核对除权日、北交所、创业板 / 科创板官方涨停价、ST / 停牌 / 新股状态。
- 连续观察整轮 HTTP 耗时是否低于时效门槛；poll_seconds 不是供应商额度承诺。
- API 401/403/429 时不要提高请求频率，也不要换隐藏接口绕过。
- 日历缺失或过期时停止，不能根据星期几猜交易日。

## 3. 邮件：先预览、用户确认、再启用

1. 填入 `.env` 的 SMTP_HOST/PORT/USER/PASSWORD、MAIL_FROM、MAIL_TO（多个收件人以逗号分隔）。采用 SMTP 专用授权码，不用网页登录密码。默认 465 SMTPS；587 STARTTLS 时设 email.ssl=false、port=587。两种模式都强制 TLS，不提供明文降级。
2. 在 config.json 将 email.enabled 改为 true。这一步本身不发送邮件。
3. 重新执行 demo 或 `preview --report-id ...` 生成两封**本地**预览，检查模拟标识、字段、收件配置及策略是否符合预期。
4. **必须由你确认内容之后**执行：

```sh
python3 -m ashare_monitor --env-file .env approve-preview --confirm
```

5. 此后 daemon 可以按窗口发送真实冻结报告；也可 `python3 -m ashare_monitor --env-file .env send --report-id 今日真实报告ID`，发送的必须是真实、当日的报告。模拟报告始终禁止发送。

确认绑定当前收件配置、SMTP 参数、策略配置和模板哈希；改变其中任意一项，需重新预览确认。邮件 A、B 为独立主题、独立 SMTP 投递记录，即使无候选也发送两个说明；若数据失败，明确写“数据异常”，不写“市场无候选”。

每个交易日、引擎和投递目标只自动投递一次。发信前就持久化 sending 状态；发送途中断开则标 uncertain，不盲目重试，避免服务端已收但客户端误以为失败导致重复邮件。若某个目标拒收、凭据错误或网络失败，需要先检查邮箱 / SMTP 日志，再由维护者决定是否重置对应投递记录。不要直接删除整个数据库。

## 4. 启动调度

```sh
python3 -m ashare_monitor --env-file .env daemon
```

使用 Asia/Shanghai，按供应商正式交易日历跳过休市；07:30 起提前预热，09:30—09:35 轮询，09:33 后保留重点检查报告，09:35 冻结，09:36—09:37 生成两封邮件并在已确认授权时发送。冻结时不会引入 09:35 之后才可得的数据。超过 09:37 启动不会补发伪装成开盘信号的邮件。

本机需保持联网、开机且不休眠。调度器使用操作系统文件锁，同一数据目录只能运行一个。SIGINT / SIGTERM 安全退出。邮件确认受阻会写日志，默认仅预览。程序在供应商日历连续失败时每 5 分钟重试；不会切换成虚构交易日历。

### macOS launchd（生成器已交付，尚未安装）

先完成真实源与邮箱验收、确保 .env 存在；使用与你手动测试一致的 Python 解释器生成配置：

```sh
python3 deploy/render_launchd.py --python "$(command -v python3)" --output reports/local.ashare.opening-monitor.plist
plutil -lint reports/local.ashare.opening-monitor.plist
```

检查 plist 内容后，由你选择安装：

```sh
mkdir -p "$HOME/Library/LaunchAgents"
cp reports/local.ashare.opening-monitor.plist "$HOME/Library/LaunchAgents/local.ashare.opening-monitor.plist"
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/local.ashare.opening-monitor.plist"
launchctl print "gui/$(id -u)/local.ashare.opening-monitor"
```

停用：

```sh
launchctl bootout "gui/$(id -u)" "$HOME/Library/LaunchAgents/local.ashare.opening-monitor.plist"
```

这是当前用户登录后运行的 LaunchAgent，不是注销后仍工作的系统守护进程。项目若位于 Downloads，macOS 隐私限制可能阻止后台进程访问；建议将项目移动到专用、可访问的应用目录再重新生成 plist。不要让后台进程反复启动在权限受阻目录。机器睡眠时不会保证准点执行；如需稳定运行，使用常在线主机。

### Linux systemd（模板未实际启动验证）

将项目放到 /opt/ashare-opening-monitor，创建专用 ashare 用户，data/reports 归其所有，.env 设 600 并由该用户可读。核对 deploy/ashare-monitor.service 的 Python 路径、工作目录和权限后，再复制至 /etc/systemd/system。

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now ashare-monitor
sudo systemctl status ashare-monitor
journalctl -u ashare-monitor -f
```

不要用 root 运行数据采集。停止使用 `sudo systemctl disable --now ashare-monitor`。

### 云服务器：Docker Compose + RQSDK（Linux x86_64 / ARM64）

在项目根目录准备 `RQDATAC_LICENSE`：若尚无 `.env`，从 `.env.example` 复制并用编辑器填入米筐授权。不要提交或输出 `.env`；镜像不复制该文件。Compose 将其注入 `monitor`，不传给只读 `web`。保留 `config.rqsdk.example.json` 中的 `email.enabled: false`。

```sh
chmod 600 .env
mkdir -p data reports
sudo chown 10001:10001 data reports
# 若迁移了现有数据库或报告，也要让容器 UID 10001 能读写已有文件。

docker compose build monitor
# PyPI 连接慢时，改用以下构建命令：
# docker compose build --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple monitor

docker compose run --rm monitor python -m ashare_monitor --config /app/config.live.json probe
# 将此日期设为米筐交易日历确认的目标日期。
TRADE_DAY=2026-12-10
docker compose run --rm monitor python -m ashare_monitor --config /app/config.live.json prepare --date "$TRADE_DAY"
docker compose run --rm monitor python -m ashare_monitor --config /app/config.live.json premarket-brief --date "$TRADE_DAY"
docker compose up -d monitor
```

先确认 `probe` 为 `ready` / `live_verified: true` 并查看 `quota`，再启动调度。盘后重建的盘前简报会明确标记，不等同于盘前实测；缺少集合竞价行情时，参考价以前一交易日收盘价估算。默认 3 秒轮询、5 秒评分；请在实际云主机于 09:30–09:35 检查报价时效、覆盖率与配额。`docker compose config --quiet` 可验证配置而不输出凭据；不要把未加 `--quiet` 的渲染配置贴到日志或聊天中。

可选：启动只读工作台，然后在**本机**用 SSH 转发访问：

```sh
# 云服务器（与 monitor 同时运行）
docker compose --profile web up -d web
# 本机（保持会话打开）
ssh -L 8765:127.0.0.1:8765 user@server
```

浏览器打开 `http://127.0.0.1:8765`。只发布服务器回环地址，配置与报告只读挂载，`data` 目录因 SQLite WAL 模式需要映射 `-shm` 文件而保留可写（工作台代码本身强制以 `mode=ro` 和 `PRAGMA query_only=ON` 只读打开，不会修改业务数据）。工作台没有认证，不要改成公网绑定、经反向代理公开或对不受信任的容器开放；`Host` 检查不替代认证。`INSTALL_RQDATAC=0` 可构建不含可选 SDK 的镜像（例如工作台）；核心 Python 包仍无运行依赖。

## 5. 留档、评估与维护

- `data/monitor.sqlite3`：原始快照、收到时间、哈希、候选原始指标、报告、缓存、任务执行状态、确认及投递记录。WAL 模式，备份时使用 SQLite 在线备份或停服务后完整复制，不能仅复制活跃主文件忽略 WAL。
- `data/monitor.log`：北京时间日志，10MB 轮转，保留 5 个备份，不打印 Token、SMTP 密码或 API 原始异常体。
- `reports/日期/报告ID/`：两封 HTML 和纯文本预览、report.json、可选评估结果。目录可能包含敏感投资研究数据，请自行设定访问权限。
- 原始全市场快照含分钟与历史上下文，存储随证券数、频率与运行日数增长；可能达到每日数百 MB 或更多，应监控磁盘、定期备份并按研究 / 合规需求制定保留策略。系统不会自动删除历史记录。
- `history` 查看报告；`replay 文件 --asof 带时区时间` 做点时回放；`evaluate --report-id ID --outcomes 结果文件` 统计后续路径。
- 真实长期回测尚缺授权历史点时数据。当前合成评估不是历史策略收益，不应据此调高阈值或承诺收益。

## 6. 正式上线前的最后门槛

1. probe 的五项核心接口有实际返回，非空且权限符合许可；确认概念映射、业务边、股东和新闻的来源。
2. 至少观察一个真实交易日：时效、全市场覆盖、09:33同窗、09:35冻结、09:36投递时间。
3. 由你确认两封邮件和真实收件人，再启用正式发送。
4. 核验后台进程状态、设备不休眠、磁盘、网络、SMTP TLS 和日志。
5. 使用数周 / 数月真实点时留档评估两套引擎，再讨论阈值校准。没有这些证据时分数只能作为研究排序。
