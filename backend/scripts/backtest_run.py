"""回放回测 CLI（M1 手动触发入口；M2 celery 化后复用 runner）。

在 celery-worker-heavy 容器内运行（宿主侧 docker compose exec）：
  python scripts/backtest_run.py --name crash-m1 --benchmark sep-oct-crash \
      --hypothesis "验证 M1 隔离方案下复现 9-10 月窗口结论"
  python scripts/backtest_run.py --name custom --start 2026-11-27 --end 2026-12-02
"""

import argparse
import asyncio
import json
from datetime import date

from sqlalchemy import text

from app.core.database import AsyncSessionLocal
from app.models.backtest import BacktestExperiment
from app.services.backtest.runner import dump_summary, run_experiment


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--name", required=True)
    ap.add_argument("--start", default=None)
    ap.add_argument("--end", default=None)
    ap.add_argument("--benchmark", default=None, help="考题名（决定窗口与锚点）")
    ap.add_argument("--hypothesis", default=None)
    args = ap.parse_args()

    async with AsyncSessionLocal() as s:
        benchmark_id = None
        window: tuple[date, date] | None = None
        if args.benchmark:
            row = (
                await s.execute(
                    text(
                        "SELECT id, window_start, window_end FROM backtest_benchmark "
                        "WHERE name = :n AND enabled",
                    ),
                    {"n": args.benchmark},
                )
            ).first()
            if row is None:
                raise SystemExit(f"benchmark {args.benchmark} 不存在或未启用")
            benchmark_id, ws, we = row
            window = (ws, we)
        if args.start and args.end:
            window = (date.fromisoformat(args.start), date.fromisoformat(args.end))
        if window is None:
            raise SystemExit("须指定 --benchmark 或 --start/--end")

        exp = BacktestExperiment(
            name=args.name,
            benchmark_id=benchmark_id,
            window_start=window[0],
            window_end=window[1],
            hypothesis=args.hypothesis,
            agent_version="manual-m1",
        )
        s.add(exp)
        await s.commit()
        experiment_id = exp.id
        print(f"experiment_id={experiment_id} window={window}", flush=True)

    summary = await run_experiment(experiment_id)
    print(dump_summary(summary), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
