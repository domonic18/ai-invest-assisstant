"""全市场日 K 历史回填（一次性运维动作）。

背景：staging 的个股日 K 覆盖 = 历史上被采集过的票（自选/异动/选股），
回放演练时 30 笔计划 12 笔无次日 K 线可评。本脚本用 sina 全量历史接口
（ak.stock_zh_a_daily 无参数 = 该股全部历史）对 stock_basic 全宇宙补采，
冲突键 (stock_code, trade_date) upsert 幂等，重复跑安全。

用法（celery-worker-heavy 容器内）：
  python /tmp/kline_backfill.py --codes 300363,688071   # 试跑指定票
  python /tmp/kline_backfill.py                          # 全量（8554 只，约 2-4h）
  python /tmp/kline_backfill.py --limit 500 --batch 100  # 小批
"""

import argparse
import asyncio
import time

from sqlalchemy import text

from app.core.database import AsyncSessionLocal
from collector.spiders.sina_kline import SinaKlineCollector


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--batch", type=int, default=100)
    ap.add_argument("--sleep", type=float, default=20.0, help="批间隔秒数（防限流）")
    ap.add_argument("--codes", default=None, help="逗号分隔指定代码（试跑用）")
    args = ap.parse_args()

    if args.codes:
        codes = args.codes.split(",")
    else:
        async with AsyncSessionLocal() as s:
            rows = await s.execute(
                text(
                    "SELECT stock_code FROM stock_basic "
                    "WHERE stock_code ~ '^[034689][0-9]{5}$' ORDER BY (stock_code LIKE '000%'), stock_code"
                )
            )
            codes = [r[0] for r in rows]
    if args.limit:
        codes = codes[: args.limit]

    print(f"universe={len(codes)} batch={args.batch} sleep={args.sleep}s", flush=True)
    collector = SinaKlineCollector({"period": "daily"})
    n_batches = (len(codes) + args.batch - 1) // args.batch
    for bi in range(n_batches):
        chunk = codes[bi * args.batch : (bi + 1) * args.batch]
        t0 = time.time()
        try:
            r = await collector.run(symbols=chunk)
            print(
                f"[{bi + 1}/{n_batches}] codes={len(chunk)} status={r.status.name} "
                f"collected={r.items_collected} stored={r.items_stored} "
                f"errors={len(r.errors)} {time.time() - t0:.0f}s",
                flush=True,
            )
            if r.errors:
                print(f"  first errors: {r.errors[:3]}", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[{bi + 1}/{n_batches}] FAILED: {exc}", flush=True)
        if bi + 1 < n_batches:
            time.sleep(args.sleep)
    print("ALL DONE", flush=True)


asyncio.run(main())
