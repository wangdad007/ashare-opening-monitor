#!/usr/bin/env python3
"""4 fixed golden-window plain-language emails + silent 4-hour V4/三板组 WS monitor."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from ashare_monitor.cli import main

if __name__ == '__main__':
    raise SystemExit(main(['--config', str(ROOT / 'config.live.json'), '--env-file', str(ROOT / '.env'),
                           'golden-windows', *sys.argv[1:]]))
