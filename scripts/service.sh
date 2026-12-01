#!/bin/sh
set -eu
PROJECT=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
cd "$PROJECT"
# Do not source .env: parse it as data, never execute it as shell.
if [ -f "$PROJECT/.env" ]; then
    exec "${PYTHON:-python3}" -m ashare_monitor --env-file "$PROJECT/.env" daemon
fi
exec "${PYTHON:-python3}" -m ashare_monitor daemon
