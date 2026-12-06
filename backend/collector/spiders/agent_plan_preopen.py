"""交易计划开盘前预检采集器（internal 渠道，batch 队列，方案 #11 §6.2）。

09:26（开盘竞价前）确定性预检：pending 计划超 valid_until 或关联 thesis
已失效 → expired；active thesis 超 valid_until → expired。纯规则无 LLM、
幂等（重复执行不产生二次变更）。非交易日 SKIPPED。
"""

from datetime import datetime, timezone
from typing import Any

from app.core.database import AsyncSessionLocal
from app.services.trading.agent_plan_preopen import run_preopen_check
from collector.core.base import BaseCollector, CollectResult, CollectStatus
from collector.core.calendar import is_trading_day, latest_trading_day


class AgentPlanPreopenCollector(BaseCollector):
    """开盘前计划预检器（不直接写表，由 service 收口）。"""

    async def collect(self, **kwargs: Any) -> list[dict[str, Any]]:
        """占位实现：实际预检逻辑在 ``run`` 中委托给 service。"""
        return []

    async def transform(self, raw: dict[str, Any]) -> dict[str, Any]:
        return raw

    async def validate(self, item: dict[str, Any]) -> bool:
        return True

    async def run(self, **kwargs: Any) -> CollectResult:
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
                detail = await run_preopen_check(session, trade_date=trade_date)
                await session.commit()
        except Exception as exc:  # noqa: BLE001
            return CollectResult(
                source=self.source,
                data_type=self.data_type,
                status=CollectStatus.FAILED,
                errors=[f"{type(exc).__name__}: {exc}"],
                started_at=started_at,
                finished_at=datetime.now(timezone.utc),
            )

        total = sum(detail.values())
        message = (
            f"预检完成：超期主张过期 {detail['theses_expired']}，"
            f"挂起计划过期（主张失效 {detail['plans_expired_dead_thesis']}"
            f" / 超 valid_until {detail['plans_expired_overdue']}）"
        )
        return CollectResult(
            source=self.source,
            data_type=self.data_type,
            status=CollectStatus.SUCCESS,
            items_collected=total,
            items_stored=total,
            message=message,
            started_at=started_at,
            finished_at=datetime.now(timezone.utc),
            metadata={"trade_date": trade_date.isoformat(), "detail": detail},
        )
