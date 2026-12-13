#!/usr/bin/env python3
"""Use the live config; defaults to offline replay and never adds --send-email."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from ashare_monitor.cli import main

if __name__ == '__main__':
    raise SystemExit(main(['--config', str(ROOT / 'config.live.json'), '--env-file', str(ROOT / '.env'),
                           'surge-demo', *sys.argv[1:]]))
