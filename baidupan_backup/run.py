#!/usr/bin/env python3
# coding: utf-8
"""cron / 命令行入口：执行一次同步。

用法： /www/server/panel/pyenv/bin/python3 run.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from sync import run_sync  # noqa: E402

if __name__ == "__main__":
    result = run_sync()
    if not result.get("status"):
        sys.exit(1)
