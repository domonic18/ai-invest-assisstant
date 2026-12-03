"""盘后记忆整理采集器（internal 渠道，19:15 / 20:35 双轮，方案 #11 §4.3/§11）。

19:15 轮串行在 19:00 交易复盘之后、19:30 计划生成之前：候选归档 / 同义合并 /
快照清理结果当日即可被计划生成消费；链路核对按检查时刻自动跳过未到点项。
20:35 轮在计划生成之后做全项核对（含每日计划）。**缺项时置 FAILED**——
进 collector_log 与死信，采集健康监测直接告警（11 月月报 not_ready 类问题
不再静默）。非交易日 SKIPPED。
"""

from datetime import datetime, timezone
from typing import Any

from app.core.database import AsyncSessionLocal
from app.services.trading import memory_consolidation
from collector.core.base import BaseCollector, CollectResult, CollectStatus
from collector.core.calendar import is_trading_day, latest_trading_day


class MemoryConsolidationCollector(BaseCollector):
    """盘后记忆整理器（不直接写表，由 service 持久化）。"""

    async def collect(self, **kwargs: Any) -> list[dict[str, Any]]:
        """占位实现：实际整理逻辑在 ``run`` 中委托给 service。"""
        return []

    async def transform(self, raw: dict[str, Any]) -> dict[str, Any]:
        return raw

    async def validate(self, item: dict[str, Any]) -> bool:
        return True

    async def run(self, **kwargs: Any) -> CollectResult:
        """执行记忆整理 + 盘后链路核对。"""
        started_at = datetime.now(timezone.utc)
        trade_date = kwargs.get("trade_date") or latest_trading_day()

        if not is_trading_day(trade_date):
            return CollectResult(
                source=self.source,
                data_type=self.data_type,
                status=CollectStatus.SKIPPED,
                message=f"{trade_date.isoformat()} 不是交易日",
                started_at=started_at,
                finished_at=datetime.now(timezone.utc),
            )

        try:
            async with AsyncSessionLocal() as session:
                summary = await memory_consolidation.run_consolidation(
                    session, trade_date=trade_date
                )
        except Exception as exc:  # noqa: BLE001
            return CollectResult(
                source=self.source,
                data_type=self.data_type,
                status=CollectStatus.FAILED,
                errors=[f"{type(exc).__name__}: {exc}"],
                started_at=started_at,
                finished_at=datetime.now(timezone.utc),
            )

        missing = summary.get("chain_missing") or []
        finished_at = datetime.now(timezone.utc)
        if missing:
            return CollectResult(
                source=self.source,
                data_type=self.data_type,
                status=CollectStatus.FAILED,
                errors=[
                    f"盘后链路缺项：{item['item']} — {item['detail']}" for item in missing
                ],
                started_at=started_at,
                finished_at=finished_at,
                metadata=summary,
            )
        return CollectResult(
            source=self.source,
            data_type=self.data_type,
            status=CollectStatus.SUCCESS,
            message=(
                f"整理完成：候选归档 {summary.get('expired')} 条 / "
                f"同义合并 {summary.get('merged')} 条 / 快照清理 {summary.get('purged')} 行"
            ),
            items_collected=1,
            started_at=started_at,
            finished_at=finished_at,
            metadata=summary,
        )
