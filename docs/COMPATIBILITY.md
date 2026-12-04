# 构建与本机工具兼容性

## Python 构建工具与应用运行分离

项目最低运行版本为 Python 3.9，业务库无第三方依赖。系统 Python 的 setuptools 58 不满足 `pyproject.toml` 的 `setuptools>=61`；用旧后端配合 `--no-build-isolation` 会生成缺少代码的 `UNKNOWN` 包，不能以命令退出成功判断构建正确。

使用 README 的 `.venv` 构建流程。`requirements-build.txt` 只声明构建依赖，不进入应用运行依赖。不要使用 `sudo pip` 升级系统 Python。

```sh
.venv/bin/python -m build --wheel --no-isolation --outdir dist
.venv/bin/python -I scripts/verify_package.py dist/ashare_opening_monitor-1.0.0-py3-none-any.whl
```

检查包括：

- 正确的包名和版本元数据，而非 `UNKNOWN`。
- HTML、CSS、JavaScript、SVG、邮件模板和日历资源均在 wheel 内。
- `ashare-monitor`、`ashare-monitor-web` 两个安装入口可用。
- 在临时虚拟环境及非源码目录执行，防止错误地导入源码而掩盖缺包。
- 合成 CLI 生成两份本地预览；网页真实监听临时本机端口并返回静态文件和只读 API。
- 空白网页运行目录保持为空；不启动真实采集、不操作生产数据库、不发送邮件。

验证脚本在临时环境安装被测 wheel 时使用 `--no-index --no-deps`，不会额外联网安装运行依赖。创建构建环境、首次安装构建工具仍可能需要网络。

## PDF 渲染和提取

PDF 阅读工具需要 Poppler，不是 Python 包兼容性问题。在 macOS 安装和验证：

```sh
brew install poppler
pdftoppm -v
pdftotext -v
```

依赖安装中发生网络错误时，不能只看最后一行或假定全部失败；同时检查 `brew list --versions poppler`、两个命令的版本及实际 PDF 渲染。若命令未在 PATH 中，先检查 Homebrew 的 bin 目录，不要重复安装。

## Impeccable 检查器的完整解析模块

缺少模块时，检查器会降级为正则匹配，不能据其结果宣称完成了 CSS 选择器和样式解析。模块应安装在技能目录，而非成为前端运行依赖：

```sh
npm install --prefix "$HOME/.claude/skills/impeccable" \
  --no-save --package-lock=false --no-audit --no-fund \
  htmlparser2@10.0.0 css-select@5.1.0 css-tree@3.1.0 domutils@3.2.2
node "$HOME/.claude/skills/impeccable/scripts/detect.mjs" --json \
  ashare_monitor/web_static/index.html ashare_monitor/web_static/styles.css ashare_monitor/web_static/app.js
```

没有 `DEGRADED` 提示才说明此次运行没有因模块缺失降级。检查器发现设计建议时可返回非零退出码；这与模块加载失败不同。检查器不能代替真实浏览器和独立可访问性检查。

## zsh 的无匹配 glob

不要假定 Bash 示例可原样交给 zsh 执行。zsh 在 `*.json` 或 `*/SKILL.md` 没有匹配文件时可直接中断，`2>/dev/null` 不能修复 shell 展开失败。

查找可选文件时用不会因空结果报错的遍历：

```sh
python3 -I - <<'PY'
from pathlib import Path
for item in (Path.cwd() / '.claude/skills').glob('*/SKILL.md'):
    print(item)
PY
```

## 浏览器自动化与本机代理

- SVG 图表使用 `page.$eval('.plot', element => element.focus())`。Puppeteer 的 `page.focus()` 仅适用于其支持的 HTML 元素，不能据其异常认定 SVG 不可键盘访问。
- 对不带 `allow-same-origin` 的 sandbox 邮件预览，验证加载请求成功和 iframe 出现；不要读取父页面无权访问的 `iframe.contentDocument`。在点击前注册 `waitForResponse`，避免漏掉快速响应。
- 响应式侧栏使用明确的状态或几何条件等待过渡完成；不要立即断言，也不要依赖固定睡眠时间。
- 本机 HTTP 测试通过 `build_opener(ProxyHandler({}))` 直接连接 loopback，避免环境代理把预期的 403 改成 502。该处理已在 `tests/test_web.py` 中，不影响生产行情请求的代理配置。
- 会话结束后网页后台进程停止是进程生命周期问题，不是 Python 或浏览器不兼容。需要交互运行时使用启动脚本并保持其终端窗口打开；重启网页服务不等于重启行情后台。

## 验证范围

上述流程验证工具和安装包，不表示真实行情覆盖、开盘验收、收益效果或正式邮件投递已合格。不要为消除工具提示而降低安全检查、取消 iframe sandbox 或启用邮件。

## 2026-12-01 本机验证结果

- 隔离构建环境：Python 3.12.16、setuptools 84.2.1、build 1.6.1、wheel 0.48.0；系统 Python 3.9.6 的全局库未修改。
- 生成 `ashare_opening_monitor-1.0.0-py3-none-any.whl`，在 Python 3.9 和 3.12 的全新临时环境中均通过安装、合成 CLI、两封预览和网页 HTTP 验证。
- 两套 Python 环境各通过 182 项测试；强制配置不可达代理时，25 项本机网页测试仍全部通过。
- zsh 在没有技能文件的空目录中正常返回空列表；没有 `NOMATCH` 错误。
- Poppler 26.11.0 的版本检查、文本提取工具及 PDF 实际页面渲染可用。Homebrew 安装过程曾报告依赖下载失败，但最终安装状态和实际渲染均已另行核验，不能只依赖该次安装命令的退出码判断工具是否可用。
- 浏览器回归通过 SVG 键盘查看、sandbox 邮件预览、状态保持和手机导航，未出现脚本或 HTTP 错误。
- 检查器不再报告 `DEGRADED`；完整解析报告 22 条 advisory（13 条颜色、8 条字号、1 条圆角的文档对齐建议）。这是设计建议，不是依赖故障；本次未修改界面或忽略规则来消除建议。
