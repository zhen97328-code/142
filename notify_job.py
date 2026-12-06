"""notify_job.py — 自動掃描並推播潛力股（不需要開網頁）

用法：
  python notify_job.py            # 單次：依目前時段決定做什麼（給 cron / 工作排程器用）
  python notify_job.py --loop     # 常駐：自己每隔 N 分鐘判斷並執行
  python notify_job.py --force    # 立即掃描並推播（忽略時段與重複過濾，測試用）
  python notify_job.py --test     # 只送一則測試訊息
"""
import argparse
import logging
import time
from datetime import datetime

import core

logging.basicConfig(level=logging.WARNING)


def stamp() -> str:
    return datetime.now(core.TZ).strftime("%m/%d %H:%M:%S")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--loop", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--test", action="store_true")
    args = parser.parse_args()

    if args.test:
        print("、".join(core.push_message("✅ 股票推播測試成功", core.build_cfg())))
        return

    if args.force:
        _, summary = core.scheduled_run(core.build_cfg(), force=True)
        print(f"[{stamp()}] {summary}")
        return

    if not args.loop:
        mode, summary = core.scheduled_run(core.build_cfg())
        print(f"[{stamp()}] {summary}")
        return

    print(f"[{stamp()}] 常駐模式啟動，Ctrl+C 結束")
    while True:
        cfg = core.build_cfg()  # 每輪重讀設定，網頁上改設定後自動生效
        wait = 60
        try:
            mode, summary = core.scheduled_run(cfg)
            if mode != "idle":
                print(f"[{stamp()}] {summary}", flush=True)
            if mode == "intraday":
                wait = int(cfg["interval"]) * 60
        except Exception as e:
            print(f"[{stamp()}] 發生錯誤：{e}", flush=True)
        time.sleep(wait)


if __name__ == "__main__":
    main()
