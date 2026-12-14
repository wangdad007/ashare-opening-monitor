# 项目交接单（HANDOFF · 2026-12-14 18:55 更新）

> **工程沿革**：从补涨龙模型、全行业 V4 双层库和独立三板组池，到 4 黄金窗大白话邮件 + 4h WS 守护、同花顺同款 28 列实时行情终端（SSE 亚秒级推送）、主板 10cm 异动雷达前端融合及全项目四阶段 25 项深度审计整改。
> **工作区**：仓库根目录 `.`（全量自动化测试 **314 项 + 13 个子测试全部通过**）。

---

## 一、当前阶段进展与已落地核心能力

1. **周一实盘首日（2026-12-14）双通道系统全线验收通过**：
   - **4 封黄金窗大白话邮件准点送达**：`09:25:15`、`09:32`、`13:01:36`、`14:31:32` 四窗实盘 `sent`，盘中 WS 严守静默不发刷屏邮件；云端已启用 3 位收件人自动密送；
   - **米筐 ≤3 秒时效性达标**：启用 0.35 秒看板解耦 + SSE 实时推送后，实盘端到端延迟压至 `0.31` 到 `0.88 秒`（`≤3 秒达标率 100.0%`）。
2. **「同花顺同款 28 列终端」+「主板 10cm 异动雷达」无缝融合（`/live`）**：
   - 顶部保持极简双视图：**`行情终端`** 与 **`延迟验收与黄金窗`**，底部固定 5 大指数状态条；
   - **左侧分组栏新增 `异动雷达`**：普通分组维持完整 28 列并给高危票挂异动徽章；切入 `异动雷达` 自动切换为无横滑异动专属列与 4 子视图（`今明严重异动`、`多次异动(第X日)`、`热门偏离榜`、`近期与重点监控`），并支持同票多风险标签点选切换；
   - **右侧三联图联动**：高危股抬头自动展开紧凑异动控线条（规则、`第X/N日`、起算日与滑出倒计时、实时触发价、1 分钱安全压制价、今明空间、S1 进度及基准 `-1% / 0% / +1%` 压制价），分时图与日 K 线叠加动态红色虚线及起算窗口底纹（`异动红线` 开关本地持久化）；
   - **WS 补订 2 条法定基准指数**（`000002.XSHG` 上证 A 股、`399107.XSHE` 深证 A 股，与底部 5 指数解耦），盘前缓存主板异动锚点并动态同步高危必盯池（永不降档）。
3. **全项目四阶段 25 项审计整改全部落地**：
   - **阶段一（业务阻断）**：停牌跨窗次日受市场交易日跨度约束、除权参考昨收实时校准、黄金窗逐一校验 4 大指数时间戳及发信前超窗拦截、当日触发复用 `apply_daily_resets()` 次日重算、支持跨年日历与 30 日公告连续性校验、60 秒有效交易时间陈旧行情淘汰及 WS 确认集校验与关键频道补订；
   - **阶段二（安全与卫生）**：Web 访问同时校验对端地址与 `Host`、Docker `web` 服务全只读挂载与独立网络、雷达分层字段白名单脱敏与中文前缀绝对路径脱敏（不误伤带 `/` 中文板块名）、前端数值/SVG 强校验；
   - **阶段三（长稳与指标）**：五档委比严格校验五档齐全、量比明确竞价不出数与首分钟 1 分钟下限、5 日均量严格隔离不复权数据、雷达后台线程 `generation` 防回写、`anomaly_pins` 盘中动态同步（60 秒冷却）、盘后收益回填 3 次退避重试、`Store` 提交后原子导出 `monitor.readonly.sqlite3` 彻底消除 WAL 竞态与 `:ro` 挂载兼容问题、前端多风险规则切换同步；
   - **阶段四（工程收口）**：损坏 `board_static` 自动重建、长驻守护每日盘前热重载股票池、黄金窗 HTML 原子替换、共享窗口跨度/滚窗逻辑收敛、SQLite 快照发布去重。

---

## 二、运行环境、安全边界与已知数据边界

- **本地环境**：`.venv`（Python 3.12，`rqdatac 3.8.3`、`pytest`）；全量测试 **314 passed, 13 subtests passed**。
- **Web 与容器运行边界**：
  - 本机直接启动时，对端与 `Host` 均为回环才免密访问完整工作台；云端 Compose 在独立 `web_proxy` 网络中启用 `WEB_TRUSTED_PROXY=1`，仅开放 `/live` 只读路由（配置 `WEB_ACCESS_TOKEN` 时口令始终优先），宿主端口仅绑定回环地址交由宿主机 Nginx（TLS + Basic Auth + 限流）代理；
  - `monitor` 独占 `./data` 与 `./reports` 写入，并在 SQLite 提交后原子导出 `data/monitor.readonly.sqlite3`；`web` 容器以只读根文件系统、`./data:ro`、`./reports:ro`、`cap_drop: [ALL]` 运行，零写入权限。
- **防冲突红线**：云端与本地共用同一米筐账号，**交易时段切勿在本地同时连米筐实盘**；严禁提交 `.env` 或暴露主机地址/凭证入 Git。
- **已知数据边界**：北交所标的不在米筐沪深名录；同花顺私有 L2 资金流与市盈 TTM 诚实显示 `--`；重点监控期证券与停牌核查复牌 10 日内名单支持通过可选配置 `data/anomaly_watch_lists.json` 热更新；2026 年底前需补充 `calendar-2027.json`。

---

## 三、核心文件地图

| 模块 / 文件 | 路径 | 说明 |
| :--- | :--- | :--- |
| **主板 10cm 异动雷达与规则引擎** | `ashare_monitor/anomaly.py`、`anomaly_radar.py`、`official_notices.py`、`engine.py` | 2026-07-06 规则引擎、共享跨度/滚窗/重算矩阵、今明严重异动/多次异动/热门偏离/监管期热读 |
| **实时看板与公式聚合** | `ashare_monitor/live_board.py`、`board_static.py`、`ref_quotes.py` | 28 列指标、严格五档委比、不复权 5 日均量、法定基准与陈旧行情淘汰、公开分时/K线兜底 |
| **同花顺同款前端 & SSE 只读服务** | `ashare_monitor/web.py`、`web_static/live.html`、`live.css`、`live.js` | `/live`、`异动雷达` 4 子视图、多风险切换、分时/日K 红虚线与窗口底纹、SSE 推送与白名单脱敏 |
| **四黄金窗 + 4h WS 守护主模块** | `ashare_monitor/golden_windows.py`、`scripts/run_golden_windows.py` | 4 窗全市场扫描验收与邮件、0.35s 解耦、WS 确认补订、盘前锚点/股票池热重载与盘后回填重试 |
| **3 秒异动涨速引擎与李教授插槽** | `ashare_monitor/surge_factors.py`、`surge_demo.py`、`surge_ws.py`、`surge_rq.py`、`surge_quota.py`、`surge_mailer.py`、`surge_history.py` | `Speed3sSurgeFactor`、`IndexReversalFactor`、`ProfessorLiFactorSlot`、`--factor-plugin` |
| **存储与只读快照** | `ashare_monitor/storage.py` | SQLite WAL 写入与原子只读快照 `monitor.readonly.sqlite3` 导出 |
| **双层妖股库与三板组池** | `data/monster_dual_layer_db.json`、`data/sanbanzu_pool.json`、`ashare_monitor/monster_db.py` | V4 顶层（34 主线 426 股）+ 底层 5,026 股索引 + 120 只独立三板组池 |
| **自动化测试套件** | `tests/test_anomaly_radar.py`、`test_live_board.py`、`test_golden_windows.py`、`test_phase_four.py`、`test_web.py` 等 | 共 **314 项单测 + 13 个子测试**，全部通过 |

---

## 四、常用验证与运维命令速查

```sh
# 1）本地跑全量自动化测试
.venv/bin/pytest -q

# 2）本地零流量生成演练黄金窗 + 28 列看板 + 异动雷达 + 60 日 K 线缓存
.venv/bin/python scripts/run_golden_windows.py --mode preview --date 2026-12-14

# 3）本机启动只读工作台（访问 http://127.0.0.1:8765/live）
.venv/bin/python -m ashare_monitor.web --port 8765 --runtime-dir .

# 4）云端常用检查（在部署目录执行）
sudo docker compose logs --tail 50 monitor
sudo docker compose --profile web ps
```

---

## 五、下一步

1. **次日实盘首日观察新版异动雷达与容器只读架构**：核对明早 `09:05` 云端 `board_static` + `anomaly_anchors` 自动缓存、法定基准 `000002.XSHG`/`399107.XSHE` 实盘订阅与 Linux Docker `web` 只读挂载表现；
2. **跟进米筐正式采购谈价**：按 [米筐实时接口权限实测与最小必需清单_20261213.md](reports/米筐实时接口权限实测与最小必需清单_20261213.md) 谈下沪深 `tick_equity + tick_index` 固定年费不限流包；
3. **后续规划**：评估主板 10cm 严重异动盘中精准邮件告警及李教授步骤二因子接入。
