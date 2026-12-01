#!/bin/sh
set -eu
PROJECT=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
cd "$PROJECT"
exec "${PYTHON:-python3}" -m ashare_monitor demo
