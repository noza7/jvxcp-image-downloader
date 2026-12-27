# -*- coding: utf-8 -*-
"""命令行入口：
  python cli.py <链接> [页码] [输出目录] [向前扩N] [向后扩N]
例如：
  python cli.py "https://jvcxp.live/read-htm-tid-3212796.html"
  python cli.py "https://jvcxp.live/read-htm-tid-3212796.html" all "" 0 0
"""
import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from core import pipeline


def main():
    if len(sys.argv) < 2:
        print(__doc__ or "用法：python cli.py <链接> [页码] [输出目录] [向前扩N] [向后扩N]")
        return
    a = sys.argv[1:]
    params = {
        "url": a[0],
        "pages": a[1] if len(a) > 1 and a[1] else "",
        "out": a[2] if len(a) > 2 and a[2] else pipeline.DEFAULT_OUT,
        "expand_before": int(a[3]) if len(a) > 3 and a[3] else 0,
        "expand_after": int(a[4]) if len(a) > 4 and a[4] else 0,
        "min_side": 400, "min_kb": 30, "prefer_original": True, "dedup": True,
    }
    pipeline.run_job(params, log=lambda m: print(m, flush=True))


if __name__ == "__main__":
    main()