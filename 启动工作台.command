#!/bin/sh
set -eu
PROJECT=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
cd "$PROJECT"
printf '\n开盘监控工作台即将启动：http://127.0.0.1:8765\n保持此窗口打开；按 Ctrl+C 停止前端，不影响行情后台服务。\n\n'
exec "${PYTHON:-python3}" -m ashare_monitor.web "$@"
