#!/bin/sh
set -eu
PROJECT=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
cd "$PROJECT"
if [ -f "$PROJECT/.env" ]; then
    exec "${PYTHON:-python3}" -m ashare_monitor --config "$PROJECT/config.live.json" --env-file "$PROJECT/.env" daemon
fi
exec "${PYTHON:-python3}" -m ashare_monitor --config "$PROJECT/config.live.json" daemon
