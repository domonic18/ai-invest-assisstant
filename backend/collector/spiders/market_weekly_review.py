"""大盘周度行情复盘采集器（regime 周度重判，internal 渠道）。

周五盘后 20:10 调度（晚于 19:00 复盘 / 19:30 计划 / 18:35 日度复核），
门控三关：交易日 → 周期末（``is_period_end`` "week"，节假日顺延由日历判定）
→ 窗口内大盘复盘就绪（``ReviewInputDataNotReadyError`` 不吞掉，交 Celery
退避重试）。生成内核 ``market_weekly_review_generator``：确定性取数 + 单次
结构化 LLM，产出落 ai_analysis_result 缓存行并经 ``apply_weekly_decision``
落 regime 主判。
"""

from datetime import datetime, timezone
from typing import Any

from app.core.database import AsyncSessionLocal
from app.services.review.market_review_generator import ReviewInputDataNotReadyError
from app.services.review.market_weekly_review_generator import generate_weekly_review
from app.services.trading.agent_review_periods import is_period_end
from collector.core.base import BaseCollector, CollectResult, CollectStatus
from collector.core.calendar import is_trading_day, latest_trading_day


class MarketWeeklyReviewCollector(BaseCollector):
    """大盘周度行情复盘生成器（不直接写表，由 service 持久化）。"""

    async def collect(self, **kwargs: Any) -> list[dict[str, Any]]:
        """占位实现：实际生成逻辑在 ``run`` 中委托给 service。"""
        return []

    async def transform(self, raw: dict[str, Any]) -> dict[str, Any]:
        return raw

    async def validate(self, item: dict[str, Any]) -> bool:
        return True

    async def run(self, **kwargs: Any) -> CollectResult:
        """周期末生成或复用周度行情复盘，并落 regime 周度主判。

        force=True（手动强制通道）跳过周期末门控并隐含 regenerate，
        用于非周五的临时重判；周五自动调度不带该参数，行为不变。
        """
        started_at = datetime.now(timezone.utc)
        trade_date = kwargs.get("trade_date") or latest_trading_day()
        force = bool(kwargs.get("force"))

        if not is_trading_day(trade_date):
            return CollectResult(
                source=self.source,
                data_type=self.data_type,
                status=CollectStatus.SKIPPED,
                message=f"{trade_date.isoformat()} 不是交易日",
                started_at=started_at,
                finished_at=datetime.now(timezone.utc),
            )

        async with AsyncSessionLocal() as session:
            if not force and not await is_period_end(session, "week", trade_date):
                return CollectResult(
                    source=self.source,
                    data_type=self.data_type,
                    status=CollectStatus.SKIPPED,
                    message=f"{trade_date.isoformat()} 不是本周最后一个交易日",
                    started_at=started_at,
                    finished_at=datetime.now(timezone.utc),
                )

        try:
            async with AsyncSessionLocal() as session:
                result = await generate_weekly_review(
                    session, trade_date=trade_date, regenerate=force, force=force
                )
        except ReviewInputDataNotReadyError:
            # 不吞掉：交给 Celery 任务重试，等待本周复盘逐日落库。
            raise
        except Exception as exc:  # noqa: BLE001
            return CollectResult(
                source=self.source,
                data_type=self.data_type,
                status=CollectStatus.FAILED,
                errors=[str(exc)],
                started_at=started_at,
                finished_at=datetime.now(timezone.utc),
            )

        cached = bool(result.get("cached"))
        return CollectResult(
            source=self.source,
            data_type=self.data_type,
            status=CollectStatus.SUCCESS if not cached else CollectStatus.SKIPPED,
            message="本周已重判（缓存命中）" if cached else None,
            items_collected=1,
            items_stored=0 if cached else 1,
            started_at=started_at,
            finished_at=datetime.now(timezone.utc),
            metadata={
                "trade_date": result["trade_date"],
                "cached": cached,
                "forced": force,
                "regime_action": result.get("regime_action"),
                "phase": result.get("phase"),
                "regime_id": result.get("regime_id"),
            },
        )
