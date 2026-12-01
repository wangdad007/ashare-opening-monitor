---
name: 开盘监控工作台
description: 延续本机邮件预览与导航壳的证据优先、日光蓝灰研究工作台。
colors:
  canvas: "#f3f6fa"
  surface: "#ffffff"
  ink: "#182b40"
  muted: "#596b7e"
  faint: "#edf1f6"
  line: "#e1e7ef"
  blue: "#245d9c"
  blue-soft: "#edf3fa"
  navy: "#182c43"
  nav-ink: "#becddd"
  nav-active: "#2a415b"
  good: "#237452"
  good-bg: "#edf7f1"
  warning: "#895c1a"
  warning-bg: "#fff7e8"
  danger: "#a93a3a"
  danger-bg: "#fff1f0"
  focus: "#4f7eaf"
typography:
  headline:
    fontFamily: '-apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif'
    fontSize: "27px"
    fontWeight: 650
    lineHeight: 1.4
    letterSpacing: "-0.02em"
  title:
    fontSize: "16px"
    fontWeight: 650
    lineHeight: 1.6
  body:
    fontFamily: '-apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif'
    fontSize: "14px"
    fontWeight: 400
    lineHeight: 1.6
  navigation:
    fontSize: "13px"
    fontWeight: 400
    lineHeight: 1.6
  label:
    fontSize: "12px"
    fontWeight: 400
    lineHeight: 1.6
  metadata:
    fontSize: "11px"
    fontWeight: 400
    lineHeight: 1.6
  fine:
    fontSize: "10px"
    fontWeight: 400
    lineHeight: 1.6
  metric:
    fontSize: "28px"
    fontWeight: 650
    lineHeight: 1.35
    letterSpacing: "-0.025em"
  code:
    fontFamily: "ui-monospace, SFMono-Regular, Menlo, monospace"
    fontSize: "11px"
rounded:
  tag: "4px"
  control: "6px"
  navigation: "7px"
  notice: "8px"
  panel: "12px"
  circle: "50%"
spacing:
  inset-4: "4px"
  gap-7: "7px"
  gap-8: "8px"
  gap-10: "10px"
  gap-12: "12px"
  gutter-16: "16px"
  inset-18: "18px"
  block-20: "20px"
  inset-21: "21px"
  grid-22: "22px"
  panel-23: "23px"
  inset-24: "24px"
  desktop-gutter: "36px"
components:
  button:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.ink}"
    typography: "{typography.label}"
    rounded: "{rounded.control}"
    padding: "7px 12px"
  button-hover:
    backgroundColor: "{colors.faint}"
  button-small:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.ink}"
    typography: "{typography.metadata}"
    rounded: "{rounded.control}"
    padding: "5px 9px"
  icon-button:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.ink}"
    rounded: "{rounded.control}"
    padding: "7px"
  search-control:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.ink}"
    typography: "{typography.label}"
    rounded: "{rounded.control}"
    padding: "0 10px"
  date-control:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.ink}"
    typography: "{typography.label}"
    rounded: "{rounded.control}"
    padding: "7px 10px"
  nav-item:
    textColor: "{colors.nav-ink}"
    typography: "{typography.navigation}"
    rounded: "{rounded.navigation}"
    padding: "12px 14px"
  nav-item-active:
    backgroundColor: "{colors.nav-active}"
    textColor: "{colors.surface}"
  badge:
    backgroundColor: "{colors.faint}"
    textColor: "{colors.muted}"
    typography: "{typography.fine}"
    rounded: "{rounded.tag}"
    padding: "2px 7px"
  badge-good:
    backgroundColor: "{colors.good-bg}"
    textColor: "{colors.good}"
  badge-warning:
    backgroundColor: "{colors.warning-bg}"
    textColor: "{colors.warning}"
  badge-danger:
    backgroundColor: "{colors.danger-bg}"
    textColor: "{colors.danger}"
  badge-blue:
    backgroundColor: "{colors.blue-soft}"
    textColor: "{colors.blue}"
  panel:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.ink}"
    rounded: "{rounded.panel}"
  notice-warning:
    backgroundColor: "{colors.warning-bg}"
    rounded: "{rounded.notice}"
    padding: "14px 17px"
  notice-info:
    backgroundColor: "{colors.blue-soft}"
    textColor: "{colors.blue}"
    rounded: "{rounded.notice}"
    padding: "14px 17px"
---

# Design System: 开盘监控工作台

## Overview

**Creative North Star: "证据优先的研究运营台"**

这是现有本机研究工具的延伸，不是交易终端重设计。视觉继承邮件预览的海军墨色、研究蓝与明亮纸面，也保留已保存的侧栏导航壳。安静、克制、可追溯的气质来自清楚的分组、细分隔线和开放留白，不来自行情兴奋感、装饰图像或营销式大字。

信息的可信条件与信息本身同等重要：服务存活、报告输入合格、独立开盘验收是不同状态；所选日期的数据与当前服务/配置也必须分开。蓝色组织操作与证据，琥珀色让数据缺口可见，不能把“没有记录”包装成“没有信号”。这一视觉约束延续 `PRODUCT.md` 的只读、真实数据优先原则；具体首屏编排仍归 `.impeccable/monitor.surface.md`，不扩成所有未来页面的固定模板。

**Key Characteristics:**
- 深海军蓝导航，冷日光底色，白色平面证据容器。
- 中文系统字体、紧凑标注、克制的业务标题和数字层级。
- 状态文字与颜色并用，缺失值、真实零值和未知状态明确区分。
- 真实接收间隔折线与原始表格共享记录，不伪造市场或收益曲线。
- 桌面横向工作台在窄屏变为单列，保留键盘路径与只读边界。

记录依据为 `ashare_monitor/web_static/index.html` 的 body 开头方向契约、`styles.css`、`app.js`、`templates/email.html`，以及 `.impeccable/review/desktop.png`、`mobile.png`。源码是尺寸与行为的依据，截图是已建视觉的依据；没有获批效果图。`.impeccable/review/verification.json` 是既有测试证据，不是本次重跑或新一轮 UI 审查。

## Colors

配色是一套日光蓝灰中性色，配一支研究蓝及三类语义状态色；规范值仅以 frontmatter 为准，以下名称说明用途。

### Primary
- **研究蓝（blue）**：链接、接收间隔折线、覆盖条、引擎字母和信息态图标；不表示股票上涨，也不把 A/B 引擎分成两个品牌色。
- **浅蓝纸面（blue-soft）**：信息提示、真实留档标签、引擎字母底色和覆盖轨道。

### Secondary
- **核验绿（good / good-bg）**：已记录的通过项、运行中服务圆点与相应状态标签。绿色的含义依组件文字而定，不是系统全链路合格的总背书。
- **缺口琥珀（warning / warning-bg）**：未通过、尚待核验、合成演示与警告。报告不完整的主提示采用浅琥珀纸面，正文使用该组件较深的局部墨色。
- **读取错误红（danger / danger-bg）**：连接错误与 ERROR / CRITICAL 日志标签，不用作行情涨跌色。

### Neutral
- **冷日光底（canvas）**托住**白纸面（surface）**；**细线灰（line）**界定容器和表格，**浅雾灰（faint）**用于网格、普通标签与悬停底色。
- **正文墨（ink）**承担业务标题与数字，**说明灰（muted）**承担条件、分母、单位和来源说明，不能把限定语隐藏成装饰。
- **导航海军蓝（navy）**承载固定侧栏；**导航浅墨（nav-ink）**用于常态文字，**导航选中层（nav-active）**标记当前路由。
- **键盘焦点蓝（focus）**用于全局焦点轮廓与搜索框聚焦外框；焦点不是新的业务状态。

**The Separate Verdicts Rule.** 服务运行、报告输入、独立开盘验收各自表达结论；任何一处绿色都不能替其他两处作结论。

**The Evidence Blue Rule.** 蓝色表示操作与证据，不表示股票方向、收益或两个引擎的优劣。

侧栏悬停、提示描边、表头和十字线还使用源码中的局部颜色；它们不是新增语义色。sidecar 的八阶 tonalRamp 是按已提取色生成的面板取色预览，不是已实现 CSS 色阶，也不是可直接继承的新 token。

## Typography

**Headline / Body Font:** frontmatter 的本机系统中文栈；中文优先随系统落在苹方或微软雅黑，无远程字体、无独立 display 字体。

**Label / Mono Font:** 标签沿用正文栈；报告编号等代码内容使用 frontmatter 的 `code` 栈。日志正文并未整体改成等宽字体。

**Character:** 这是业务工作台的标题—数据—条件关系，不是海报字体配对。根字号是正文基准，实际界面大量使用更小的操作标签和来源说明；不额外引入展示性字体或强制统一成新的比例尺。

### Hierarchy
- **Headline**：各路由主标题；在窄屏收至（24px），保留原有字重、行高与轻微负字距。
- **Title**：面板和段落标题；次级标题使用正文大小与中等加重（14px / 650）。
- **Body / Navigation / Label**：依次用于常规内容、侧栏链接、控件与表格正文；标签不是全大写样式。
- **Metadata / Fine**：说明、覆盖说明、状态标签和表头；长说明有更宽松行高，不以淡色删除限定信息。
- **Metric**：四项概览数字；在 ≤1150px 为（25px），在 ≤650px 为（26px）。数字后单位/分母回到较小、常规字重，不与主值争夺视觉权重。
- **Chart summary**：记录次数、中位间隔、最大间隔共用（19px / 600），窄屏为（18px）；这些是接收统计，不是收益 KPI。
- **Numeric alignment**：时钟、表格数值、覆盖分子分母和时间标注使用 tabular-nums；没有把全站所有文字都设成等宽。
- **SVG labels**：图内标注使用内部（10px）字号，随 viewBox 等比缩放；不可把该值误当作所有视口下的最终屏幕字号。

**The Qualification Stays With the Number Rule.** 数字旁保留单位、分母、时间和限制语；评分不是概率，输入覆盖不是收益置信区间。

## Layout

### Shell and containers
- 默认侧栏固定在左侧，实际宽度（224px）；工作区以同值左移。开头契约中的“220px”是方向描述，不能覆盖已建源码的尺寸。
- 侧栏为纵向 flex：品牌与导航在上，本机环境说明推至底部。顶栏为非 sticky 的白色工具栏，高度（70px），左右留白使用 `desktop-gutter`。
- 主区居中，`max-width` 为（1620px，包含 padding）；默认内边距（32px 36px 20px）。内容没有固定页面高度，也没有卡片瀑布流。
- 常用双列详情与双引擎区域等宽；概览的接收图与覆盖账本是非等宽双列（1.65fr / 1fr，右列最小 285px）。这属于当前概览表达，不是全局页面模板。
- 四项概览共用一个容器和内部竖线，不是四张悬浮卡片。任务留痕默认五列；表格、原始接收表和日志各有自己的滚动区域。

### Rhythm
spacing 记录已复用的实际步长，不伪装成严格的 8px 网格。普通网格间距以 `grid-22` 为主；面板标题使用（21px 23px 0），内容使用（20px 23px），桌面主区两侧使用 `desktop-gutter`。更小的（7–12px）服务图标、控件和密集标签，较大的（20–24px）分开证据组。面板不是无限嵌套的通用卡片皮肤。

### Responsive behavior
| 条件 | 已实现变化 |
| --- | --- |
| ≥1550px | 主区上留白变为 38px；接收图 CSS 高度从 215px 增至 235px。 |
| ≤1150px | 侧栏 / 工作区偏移变为 200px；顶栏左右 24px，主区为 26px 24px 20px；面板内缩、概览间距 16px，非等宽列变为 1.4fr / 1fr（右列最小 255px）；页面标题区允许换行。 |
| ≤900px | 工作区取消左偏移，侧栏恢复 224px 但移出画面，由菜单按钮打开；顶栏高 62px。概览仍是双列（1.5fr / 1fr，右列最小 270px），不是提前变单列。 |
| ≤650px | 主区为 24px 16px 18px；隐藏时区、顶栏分隔线与设备标识，服务状态仍可见。日期/刷新独占一行，日期弹性伸展；概览、引擎、详情、验收清单改为单列，常用列间距 17px；四项概览变 2×2 并补横向分隔线。 |
| ≤650px（续） | 图 CSS 高 205px；面板标题/内容左右 17px；任务留痕改为逐行“图标—名称—计划时间”，实际记录在下一行；页脚纵排。工具栏折行，表格仍在局部横向滚动区，日志消息改到第二行，评分分解与初始骨架为单列。 |

侧栏抽屉有遮罩；关闭时使用 inert，开启时聚焦当前链接并限制 Tab 在侧栏链接间循环。Escape 关闭并返回菜单按钮；选择路由关闭菜单；跨越 900px 断点也关闭菜单。没有给整个工作区添加额外的 body 锁滚行为。

## Elevation & Depth

界面以平面和色调分层为主：白纸面、细描边和内部规则线提供结构，普通面板不加阴影、不做悬停抬升。真正覆盖内容的报告 dialog 使用 `--shadow`；图表提示使用较小阴影；引擎分段按钮仅在选中项有轻微阴影。完整值记录在 sidecar 的 `extensions.shadows`，不污染 frontmatter。

dialog 与移动侧栏共用半透明海军蓝遮罩（`#12253c66`），无背景模糊。dialog 为原生模态，宽度上限（960px），距窄屏两侧合计（32px），最大高（100dvh − 48px），标题栏 sticky；不是新的整页仪表盘。

**The Flat Evidence Rule.** 常态证据容器用底色与细线分组；阴影只表达覆盖层、浮动提示或当前分段选择，不把所有卡片抬起来。

## Shapes

外层证据容器采用 `panel` 的柔和圆角，输入与按钮采用更紧的 `control`，导航用 `navigation`，提示用 `notice`，小状态标签用 `tag`。角半径表达层级，不套用一种胶囊形状到所有控件。

边界一般是（1px）细线；默认图标为描边 SVG、无填充、圆端点与圆转角（stroke-width 1.7，常规 20px；导航 18px，控件 15px）。图标来自项目 sprite，sidecar 示例内联相同 path，不以 Unicode 字符冒充图标。服务点、导航警告点和设备标识可使用圆形，这不是禁止圆形的世界。

覆盖轨道和填充同高（5px），只在右端轻微圆角（0 4px 4px 0）；它们不是体温计或评分胶囊。品牌小图与 A/B 字母块沿用现成壳，不扩展为装饰插图体系。

## Components

### Buttons and fields

白底、细线、小圆角的只读操作控件。常规按钮最小高（36px），小按钮（30px），图标按钮最小宽（36px）；最小高不等于固定高度。悬停使用浅雾底与局部加深边线（`#c4cfdd`）；没有通用位移或过渡。禁用按钮透明度为（0.55）且 cursor 为 wait；日期输入在日志/配置路由禁用，仍是原生日期控件。

搜索框外壳与控件同形，内部 input 无独立描边；聚焦由容器 `:focus-within` 承担。全局 `:focus-visible` 为焦点蓝（3px outline / 3px offset），搜索容器 offset 为（2px）。占位文字用说明灰，输入 caret 用研究蓝。原生 select 保留原生交互；没有自造下拉菜单、输入校验系统或可编辑策略表单。

刷新期间按钮禁用、主内容 `aria-busy=true`；已有内容变为（0.55）透明度，不把旧值重置为零。手动成功刷新只播放一次柔和外圈消退（650ms），不是行情更新闪烁。

### Navigation and engine selector

六个 hash 路由共享侧栏与页标题：总览、候选、健康、报告、日志、配置。常态是导航浅墨，悬停为局部较亮海军蓝（`#233950`）加白字；当前项用选中层与 `aria-current="page"`。数据健康的琥珀小点是需要查看资格问题的辅助线索，不能替代页面提示。顶部面包屑与页面标题同步；没有多级侧栏或新建工作区流程。

A/B 候选切换为 `role="group"` 的分段按钮，使用 `aria-pressed`，不是 ARIA tabs。选中项是白底、正文墨和轻微阴影，其余项透明、说明灰。两引擎保留独立结果与评分，不合并成统一排名；切换后焦点回到当前引擎按钮。

### Status badges and qualification notices

标签是不可点击的紧凑说明：普通灰、输入合格绿、未完整/待核验/演示琥珀、日志错误红、真实留档/当前配置蓝。它们不承担筛选按钮职责。状态文字必须保留，不能只给色点。

资格提示以图标、加重标题、解释和可选跳转组成。缺数据库/缺报告使用浅蓝信息态；输入不合格或已有验收未通过使用琥珀态；标题分别显示“报告输入合格 / 不完整 / 待核验”和“开盘验收通过 / 未通过 / 尚无开盘验收记录”，不能把其中一项状态写成另一项的结论。输入合格且尚无验收使用浅蓝态，但不称其已通过验收。连接错误单独使用红底描边 `role="alert"`，不改写底层报告的资格结论。

### Evidence panels, tables and empty states

白底、细线、无常态阴影；标题、内容、底部说明各自留白。A/B 引擎卡以浅蓝字母块识别引擎，底部细线隔开阈值说明。表格常态行无填色，悬停使用很浅的局部冷底（`#f9fbfd`）；表头用局部浅底（`#f8fafc`）和细小标签字。单元格桌面内边距（13px 21px），窄屏（12px 15px），数值采用表格数字。

空态为居中的描边图标、短标题和限制说明，无装饰大图。分别表达缺报告、报告确实零候选、筛选无匹配、接收记录为空、文件未找到及读取失败；不把这些状态合成一个“暂无数据”。有报告的零候选可以显示 0；没有报告的数量显示破折号，时间显示“未记录”。

### Receipt interval chart — signature evidence

**身份：开盘采集节奏，不是股价、涨幅、成交量或收益。** 只使用所选日期已留档的 `scans`；没有真实间隔时展示空态，不生成走势。单条研究蓝折线，无面积填充、无平滑曲线、无多序列图例。线宽（2 SVG 单位），网格用浅雾灰；指示点蓝填、白描边，十字线是局部中灰；检查线为局部中灰蓝（`#687c92`）。

- 横轴固定为北京时间（09:30—09:35），点的位置来自实际接收时间，不是等距排列的记录序号。
- 纵轴单位为秒、从 0 起；上界为最大间隔向上取偶数且至少为 4，生成五个刻度。虚线固定在（2 秒），明确标作验收检查线，不能解读为硬性 1 秒采集承诺。
- 汇总依次显示全部留档数、非空间隔的中位数、最大间隔；后两项保留两位小数。非空间隔参与折线，原始表保留全部记录，空间隔行显示“首条记录”。
- 指针移动选择时间最近的真实记录；键盘首次聚焦默认显示末条可绘制间隔，之后保留已查看的记录索引（超出新数据长度时夹到末条），左右键逐条，Home / End 到首尾。十字线与深墨 tooltip 同步；tooltip 显示接收时间、次数与三位小数秒值，`role="status"`。离开指针且图未聚焦时隐藏，失焦也隐藏。
- “数据表”切换同一组原始接收记录，带 `aria-expanded` / `aria-controls`；局部滚动区最大高（260px）。展开状态在本次页面会话的重绘/刷新中保留；手动刷新恢复原有的图表或可识别内容控件焦点，并保留已查看的间隔索引。这不是下载、联动筛选或修改数据，也没有跨浏览器会话的持久化。
- SVG viewBox 在 ≤650px 使用（360×202），其余使用（710×202）；按 CSS 高度等比显示。pointer 定位考虑左右留白，图保留纵向触摸滚动（pan-y）。

### Coverage ledger

五种输入各自显示分子、分母、说明与比例，不能拿全市场发现数当作所有指标的分母。蓝条长度由可用比率决定并限制在 0–100%；分母缺失、非正或分子缺失时，标签保留“—”、辅助名称为“未知”，即使轨道没有填充也不等于确认零覆盖。极接近但未达到 100% 的值保留更细精度或显示 `<100%`，不因四舍五入宣称完全覆盖。

### Reports, logs and read-only settings

报告列表按所选日期读取，冻结、手动、点时回放、合成演示保留类型标签；列表可筛类型，不能生成报告。原生 dialog 显示原留档、两引擎候选、评分分解与只读 JSON 导出。预览按钮只在已有预览时出现，打开带空 sandbox 的 iframe；说明“仅预览，不发送”。关闭按钮与原生 Escape 关闭模态，没有编辑、投递或启用邮件能力。

候选支持名称/代码搜索、市场筛选、研究分/输入覆盖排序和原生 details 展开评分分解。输入覆盖不是胜率。日志为当前运行副本，不按日期筛选：严重级别与文本筛选保留，文本检索防抖（250ms），新记录在前，最多 200 条；本记录不读取日志文件本身。配置页仅使用安全字段的定义列表，不提供更改服务或凭据的控件。

任务留痕分开计划时间与实际时间；没有实际时间但有留档时写“已留档，时间未记录”。面板标签单独说明“当前邮件配置启用 / 关闭”；邮件行保留所选日期的实际投递留档与原状态，不能用当前关闭配置抹去历史事件，没有留档则明确“所选日期暂无投递记录”。勾号表示存在任务留档，不是独立验收通过，也不是邮件已成功投递。

### Loading, refresh and accessibility behavior

首次读取使用静态浅灰骨架与加载文字，无 shimmer；窄屏只保留首块。刷新失败显示可重试的错误提示；若已有数据，明确告知可能保留上次读取结果，服务态转为“连接中断 · 状态未知”，不伪装为仍在线。

时钟每秒更新北京时间；只有页面可见、当天、处于总览或健康、没有打开报告/导航且未在刷新时，才每（30 秒）安静重读。内容区有键盘焦点、接收表展开、指针悬停接收图或页面有文本选择时暂停自动重读，避免打断检查。其他路由与历史日期没有持续的行情动画。

保留跳转主内容链接、隐藏字段标签、状态文本和可键盘聚焦图表。`prefers-reduced-motion` 关闭动画、transition 与平滑滚动；forced-colors 下覆盖填充改用 Highlight、折线/点改用 LinkText，标签补边线。既有 verification 记录了 1440/800/390px 检查、键盘图表、原始表、移动导航和模态关闭等；该证据记录了 178 项 Python 测试通过，且 `errors` / `httpErrors` 均为空；这是已有结果，不是本次文档任务的新测试。机械检测退化为 regex，不能据此声称全站对比度已验收；单独的指标对比度证据记录焦点在白底为 4.25:1、在画布为 3.93:1，检查线在白底为 4.3:1。它不证明数据供应覆盖、策略表现、生产开盘验收或邮件送达。

## Do's and Don'ts

### Do:
- **Do** 延续现成导航壳和邮件预览的海军墨、研究蓝与日光纸面；用已提取 token 而不是重新命名一套主题。
- **Do** 把服务、报告输入、独立验收分开标注，把所选日期和当前运行状态分开标注。
- **Do** 在数字旁保留单位、分母、截止时间和资格条件；缺失显示破折号或未记录，真实零值才显示 0。
- **Do** 保持接收图与原始表同源，保留键盘逐条查看和 2 秒检查线的准确含义。
- **Do** 沿用平面面板、细分隔线、局部滚动与 16px 手机侧边距，保留窄屏关键说明。
- **Do** 保留清楚的焦点、文字状态、减少动态和强制颜色适配；导出与预览继续只读。

### Don't:
- **Don't** 把接收间隔画成股价/收益，把研究分写成概率，或把输入覆盖解释为收益置信区间。
- **Don't** 用演示名单、估算走势或 0 填充缺失的真实报告，也不把零候选当作全市场无信号。
- **Don't** 用一个绿色状态统称服务、输入和开盘验收全部通过；任务勾号也不是邮件投递成功凭证。
- **Don't** 为普通面板添加常态悬浮阴影、抬升动效或新增装饰图像，覆盖现成克制的运营台世界。
- **Don't** 从只读页面引入策略编辑、采集启动/停止、自动交易、凭据展示或正式邮件发送。
- **Don't** 将未被渲染路径使用的实心 primary 按钮/ toast、单次品牌英文微字或 sidecar 合成色阶升级为未来界面的规范。
