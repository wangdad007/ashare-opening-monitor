# 项目交接单（HANDOFF · 2026-12-14 02:35 更新）

> **交接会话链**：`10c14227-dd07-41ea-a1b3-1920987abf3c`（会议纪要、补涨龙模型、V2初版）→ `a3d4e34b-8e11-4c2a-aa24-836bd302ef04`（吸纳谢总修改、全行业V4、机器全量底表V1、双层JSON库、谢总Word三步流程）→ `33ed59ef-252d-4a04-be69-bf83b7c296c3`（米筐实时权限实测与谈价清单、3秒涨速+双层联动+自动邮件Demo、独立三板组池V1 120只）→ `635a7ea8-502c-40d6-92d7-2f64f15a7245`（对齐李教授步骤二对接清单与米筐映射方案、落地 4 个固定黄金窗全市场股民大白话邮件 + 4 小时 V4/三板组 WS 主动推送双通道引擎、修复 Codex 独立审查发现的 6 项 P0 与关键 P1/P2 漏洞、新增多交易日云端守护模式并正式部署启用至云端容器）  
> **工作区目录**：`/Users/hacker/Downloads/异动检测通知系统`（Git 仓库 `main` 分支已同步至 GitHub `origin/main`）  
> **当前对接人**：小王

---

## 一、当前阶段目标与已拍板决策

1. **云端实盘测试已启用（2026-12-14 周一起跑）**：
   - 先把李教授步骤二模型放一边，优先在云端跑通**「4 个固定黄金窗全市场股民大白话邮件 + 开盘 4 小时 V4/三板组 WebSocket 静默主动推送」**双通道系统；
   - **严格只发 4 封邮件/交易日**（盘中 WS 绝对静默不发邮件，仅测 3 秒延迟与记本地日志）：
     1. `09:25:12`：早盘集合竞价出炉（全市场 5,025 只 + 4 指数）
     2. `09:32:00`：早盘开盘 2 分钟强弱确认（对比开盘价与 `09:25` 竞价基准）
     3. `13:01:30`：午后开盘第一波点火扫描（`11:30:05` 或午休自动抓上午收盘基准）
     4. `14:31:30`：尾盘两点半抢筹异动扫描（`14:28:00` 自动抓尾盘基准）
   - **邮件内容规范**：纯股民大白话、红涨绿跌、资金单位统一 `万元/亿元`、剔除 `V4/L2/S级/A1+/S2+/speed_pct/match_ms/李教授因子槽位` 等技术黑话；主榜严格排除绿盘与已封死涨停板，另设「已封涨停情绪标杆（附买一封单估算）」「高位大跌风险提醒」「主线题材联动卡片（前 4 方向）」以及独立「“三板组”短庄风向标（附固定白话解释，切忌追高接最后一棒）」。
2. **旧 10cm 异动引擎处置原则**：
   - **保留代码、停用旧定时任务**：新系统底层复用 `common.py`、`mail.py`、`providers/rqsdk.py`，且下周唐宇考完研后还要基于 `anomaly.py` 升级 P3 严重异动精准预警；云端已停用旧 `daemon` 容器，不再发送原 `09:35` 普通异动邮件。
3. **三步协作总架构不变**：
   - 步骤一：本周一实盘验收米筐 ≤3 秒延迟，谢总按最小必需清单与米筐砍价（核心诉求：沪深 `tick_equity + tick_index` 固定年费不限流量）；
   - 步骤二：待本周与李教授对齐其「同花顺涨停板排序因子」与异动时间节点模型源码后，做米筐字段映射、百股涨停日回测（`7月21日`、`11月4日`、`11月21日`、`11月27日`）并封装为 `TriggerFactor` 插件挂载；
   - 步骤三：小王负责的双层妖股联动库 + 独立三板组池 + 自动邮件与收盘台账闭环已就绪并先在云端跑实盘测试。

---

## 二、运行环境、云端部署状态与已验证边界

- **本地环境**：`.venv`（Python 3.12，`rqdatac 3.8.3`、`pytest`）；全量自动化测试 **201 项全部通过**（含 35 项真实端口 Web 测试、原有 156 项 10cm 规则测试、22 项 3 秒引擎测试及 18 项黄金窗/P0/P1 专项测试）。
- **云端容器实盘状态（`/opt/ashare-opening-monitor`）**：
  - 容器 `ashare-opening-monitor-monitor-1` 已启动并稳定常驻，命令为 `python -m ashare_monitor --config /app/config.live.json golden-windows --mode daemon --ws-scope v4 --ws-sanbanzu-scope all --daily-budget-mb 850 --safety-floor-mb 80 --golden-reserve-mb 60 --send-email`；
  - `docker-compose.yml` 采用 `./ashare_monitor:/app/ashare_monitor:ro` 挂载复用现有 `rqdatac 3.8.3` 镜像，两份核心底表 `data/monster_dual_layer_db.json` 与 `data/sanbanzu_pool.json` 已落盘至云端 `data/`（属主 UID `10001:10001`）；
  - **发信核验**：云端实测 `smtp.163.com:465 (SSL)` 登录 `login_ok`；当前云端 `.env` 暂设为单收件人测试（`1327***4480@qq.com`），原 3 人收件配置已备份于云端 `.env.bak.3recipients`（严禁提交任何 `.env` 文件入 Git）；
  - **米筐额度核验**：2026-12-14 零点后已确认日额度重置为 **`已用 0.0 MiB / 日上限 1024.0 MiB`**，剩余试用 **26 天**；容器已确认 `2026-12-14` 为开市日，静默待机至 `09:05` 启动监控、`15:06` 自动盘后回填收益率，盘后与周末自动休眠至次日 `08:50`；
  - **防冲突红线**：云端与本地共用同一米筐账号，**交易时段切勿在本地同时跑实盘监控**（同机已有共享 `data/scheduler.lock` 互斥锁，跨机需人工避免并发）。
- **已完成的安全与实盘健壮性加固（Codex 审查 6 项 P0 + 关键 P1/P2 全修）**：
  - 全市场快照强制验收当日日期、有效覆盖率 ≥85%、4 大指数齐全及交易所时段下限，拒发跨日旧行情；
  - SMTP 投递前落盘 `sending` 占位（`fsync`），`rejected` 有限重试（同窗最多 3 次、间隔 15 秒），`uncertain` 终态严禁自动重发，多收件人自动密送（不互相暴露邮箱）；
  - 黄金窗预留保底配额按剩余快照数动态锁仓（每剩 1 次快照至少锁 10 MiB），WS 三档自动平滑降档（`526 只全 V4+三板组` → `198 只 S 级核心` → `10 只核心龙头保活` → 暂停），基准/扫描失败均设 15 秒退避与最多 4 次上限；
  - 缺失基准快照时诚实降级（`0932` 绝不用累计成交额冒充 2 分钟成交额；`1301`/`1431` 黄条告知并切换今日涨幅活票榜）；
  - WS 收包与黄金窗全市场快照/SMTP 投递多线程解耦，0 阻塞不污染延迟统计；
  - `seal_amount` 严检 `b1 == limit_up`（防炸板假封单）、停牌过滤正确兼容深市 `T1/H` 与沪市 `T111` 正常态、三板组静态连板按 15 天区分近期/历史、长缺口重置指数反转 `armed`、`read_ledger` 跳过残行、`backfill_ledger` 拆分 `real_outcomes` 并修复 `09:25+5m` 首根分钟线边界。
- **已知数据边界**：北交所标的（`920799 艾融软件`）不在米筐沪深名录，请求自动过滤、联动卡片保留「北交所30cm，请在券商软件查看」提示；`get_supply_chain` 不可用；同花顺私有涨停排序分非米筐原生接口。

---

## 三、核心文件地图

| 模块 / 文件 | 路径 | 说明 |
| :--- | :--- | :--- |
| **四黄金窗 + 4h WS 守护主模块** | `ashare_monitor/golden_windows.py`、`scripts/run_golden_windows.py` | 4 窗全市场扫描与验收、纯股民大白话邮件渲染、SMTP 占位状态机、WS/黄金窗异步解耦、`--mode daemon` 多交易日云端守护 |
| **云端编排与容器配置** | `docker-compose.yml`、`Dockerfile` | `monitor` 服务默认跑 `golden-windows --mode daemon --send-email`，只读挂载 `ashare_monitor/` |
| **双层妖股联动库（静态已入 Git）** | `data/monster_dual_layer_db.json`、`ashare_monitor/monster_db.py` | V4 顶层（34 主线 426 股）+ 底层 131 申万二级 / 424 概念 / 5,026 股 0.1ms 索引 |
| **独立三板组股票池（静态已入 Git）** | `data/sanbanzu_pool.json`、`scripts/build_sanbanzu_pool.py` | 120 只非 ST 主板股（S级 57 / A级 53 / B级 10；标杆 `000030 富奥股份`；9 大游资席位画像） |
| **3 秒涨速引擎与李教授预留插槽** | `ashare_monitor/surge_factors.py`、`surge_demo.py`、`surge_ws.py`、`surge_quota.py`、`surge_rq.py`、`surge_mailer.py`、`surge_history.py` | `ProfessorLiFactorSlot`、`--factor-plugin`、`LI_FIELDS` 四扩展字段、RFC6455 WS 客户端、配额守卫与收盘回填 |
| **共享进程锁与 10cm 异动底座** | `ashare_monitor/common.py`、`scheduler.py`、`anomaly.py`、`engine.py`、`mail.py` | 统一 `live_process_lock`（`data/scheduler.lock`）；原 10cm 严重异动规则引擎保留待 P3 升级 |
| **自动化测试套件** | `tests/test_golden_windows.py`、`tests/test_surge_demo.py` 等 | 共 201 项单测，全部通过 |
| **本地未入 Git 的业务报告** | `reports/米筐实时接口权限实测与最小必需清单_20261213.md`、`reports/A股三板组专属股票池_V1_20261213.xlsx`、`reports/历史妖股龙一龙二龙三分类库_V4_全行业完整版.xlsx` | 供谢总砍价与人工查阅的本地报告 |

---

## 四、常用验证与运维命令速查

```sh
# 1）本地零流量生成 4 封股民大白话预览 HTML（不连米筐、不发邮件）
.venv/bin/python scripts/run_golden_windows.py --mode preview --date 2026-12-14

# 2）本地跑全量自动化测试（201 项）
.venv/bin/pytest -q

# 3）云端常用检查（在云端 /opt/ashare-opening-monitor 执行）
sudo docker compose logs --tail 50 monitor
sudo docker ps --filter "name=ashare-opening-monitor"
# 验收通过后若需恢复云端 3 人收件：cp -p .env.bak.3recipients .env && sudo docker compose up -d --no-build --force-recreate monitor
```

---

## 五、Top 3 下一步 + 暂缓项（P3）

1. **今日周一（2026-12-14）实盘首日验收**：
   - 核对 `09:25:12`、`09:32:00`、`13:01:30`、`14:31:30` 四封实盘邮件是否准点送达、内容是否通俗准确；
   - 收盘后查看云端 `reports/golden_windows/2026-12-14/ws_telemetry.json`（确认 WS 4 小时中位延迟/≤3 秒占比及日流量消耗）与 `15:06` 自动回填的 `real_outcomes`；确认无误后将云端收件人从单人切回 3 人。
2. **推进李教授步骤二模型接入**：
   - 拿到李教授最新一稿「同花顺涨停板排序因子」与异动时间节点源码/公式后，逐项完成同花顺 → 米筐 RQDatac 口径映射（已备好 5 类 15 问对接清单），在 `7月21日`、`11月4日`、`11月21日`、`11月27日` 百股涨停日 + 震荡负样本日做点时回测；
   - 封装为标准 `TriggerFactor` 插件（补齐插件超时/异常隔离与全市场 `limit_up_count` 注入通道），接入实盘引擎。
3. **跟进米筐正式采购谈价**：
   - 谢总按最小必需清单谈判「沪深 `tick_equity + tick_index` 固定年费不限实时推送流量」，砍掉期货/期权/港股/财报/L2 逐笔等冗余模块；签下不限流包后可直接放开全市场 5,025 只实时 WS 订阅。

### 暂缓项（P3 · 等唐宇下周末考完研再做）
- **严重异动（小黑屋）精准预警升级**：基于现有 `anomaly.py` 补齐具体起止交易日/第几日、盘中结合大盘实时算 `0.00X%` 与 1 分钱安全压制价、后台全天盯盘自动推送。
