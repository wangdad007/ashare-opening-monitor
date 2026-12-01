#!/bin/sh
set -eu
PROJECT=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
cd "$PROJECT"
python3 -m ashare_monitor demo
printf '\n演示已完成。输入任意内容并回车关闭此窗口。\n'
read -r answer
