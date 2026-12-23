#!/usr/bin/env python3
"""AI 市場追蹤統一執行入口。
用法：
  python scripts/ai_market/run_all.py --module daily   # 平日跑 CDS + 公司債 + GPU
  python scripts/ai_market/run_all.py --module bri     # 每週一條件跑 BofA BRI
  python scripts/ai_market/run_all.py --module all     # 全部 4 支
  python scripts/ai_market/run_all.py --module cds|credit|gpu|bri
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bofa_bri_tracker
import cds_tracker
import credit_spread_tracker
import gpu_price_tracker

MAP = {
    "cds": [("cds_tracker", cds_tracker.main)],
    "credit": [("credit_spread_tracker", credit_spread_tracker.main)],
    "gpu": [("gpu_price_tracker", gpu_price_tracker.main)],
    "bri": [("bofa_bri_tracker", bofa_bri_tracker.main)],
    "daily": [
        ("cds_tracker", cds_tracker.main),
        ("credit_spread_tracker", credit_spread_tracker.main),
        ("gpu_price_tracker", gpu_price_tracker.main),
    ],
    "all": [
        ("cds_tracker", cds_tracker.main),
        ("credit_spread_tracker", credit_spread_tracker.main),
        ("gpu_price_tracker", gpu_price_tracker.main),
        ("bofa_bri_tracker", bofa_bri_tracker.main),
    ],
}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--module", default="all", choices=list(MAP.keys()))
    args = parser.parse_args()

    ok_count = 0
    fail_names = []
    for name, fn in MAP[args.module]:
        print(f"\n================ Running {name} ================", flush=True)
        try:
            r = fn()
            if r == 0:
                ok_count += 1
            else:
                print(f"::warning::{name} exited with {r}", flush=True)
                fail_names.append(name)
        except Exception as e:
            print(f"::warning::{name} crashed: {type(e).__name__}: {e}", flush=True)
            fail_names.append(name)
    if fail_names and ok_count == 0:
        print(f"[ERROR] all modules failed: {', '.join(fail_names)}", flush=True)
        return 1
    if fail_names:
        print(f"::warning::partial failure ({', '.join(fail_names)}); keeping {ok_count} succeeded module(s)", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
