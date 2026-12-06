"""基于 akshare 的新浪 K 线采集器。"""

import asyncio
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.watchlist import UserWatchlist
from collector.core.base import get_engine
from collector.core.parsing import clean_stock_code, to_float
from collector.spiders.kline_base import BaseKlineCollector
from collector.spiders.kline_universe import fetch_kline_universe_codes

logger = structlog.get_logger(__name__)


async def _fetch_watchlist_codes() -> list[str]:
    """默认采集范围：全部自选股代码去重升序；空集返回空列表（跳过采集）。"""
    session_maker = async_sessionmaker(get_engine(), class_=AsyncSession, expire_on_commit=False)
    async with session_maker() as session:
        rows = await session.execute(
            select(UserWatchlist.stock_code).distinct().order_by(UserWatchlist.stock_code)
        )
        return [row[0] for row in rows.all()]


class SinaKlineCollector(BaseKlineCollector):
    """新浪财经日 K / 分钟 K 数据采集器。"""

    async def collect(
        self, symbols: list[str] | None = None, **kwargs: Any
    ) -> list[dict[str, Any]]:
        symbols = symbols or await fetch_kline_universe_codes()
        raw: list[dict[str, Any]] = []

        for symbol in symbols:
            if not self._is_a_share(symbol):
                # 采集宇宙可含港股等非 A 股；新浪 A 股接口对错配代码会返回空表
                # 或缺 date 列的残表（KeyError），且 hk-kline 任务已全量覆盖港股
                logger.warning("kline_universe_skipped_non_a_share", symbol=symbol)
                continue
            sina_symbol = self._to_sina_symbol(symbol)
            try:
                # akshare 是同步 requests（部分退市票会无限挂起且阻塞事件循环），
                # to_thread + 超时：单票失败只跳过该票，不废整批、不挂死任务
                df = await asyncio.wait_for(asyncio.to_thread(self._fetch, sina_symbol), timeout=15)
                date_col = "day" if self.period == "minute" else "date"
            except (TimeoutError, Exception) as exc:  # noqa: BLE001
                logger.warning("sina_kline_symbol_failed", symbol=symbol, error=str(exc))
                continue

            if df is None or df.empty:
                continue
            for _, row in df.iterrows():
                # 新浪 turnover 为 0-1 比率，统一 ×100 归一为百分数口径（与列名一致）
                turnover = to_float(row.get("turnover"))
                raw.append(
                    {
                        "stock_code": symbol,
                        "trade_date": row[date_col],
                        "open": row["open"],
                        "high": row["high"],
                        "low": row["low"],
                        "close": row["close"],
                        "volume": row["volume"],
                        "amount": row.get("amount"),
                        "amplitude": None,
                        "change_pct": None,
                        "turnover_rate": turnover * 100 if turnover is not None else None,
                    }
                )

        return raw

    def _fetch(self, sina_symbol: str) -> Any:
        """同步拉取（线程池内执行）：period 由实例状态决定接口。"""
        import akshare as ak  # type: ignore[import-untyped]

        if self.period == "minute":
            return ak.stock_zh_a_minute(symbol=sina_symbol, period="1")
        return ak.stock_zh_a_daily(symbol=sina_symbol)

    @staticmethod
    def _is_a_share(symbol: str) -> bool:
        """是否 A 股股票代码（6 位数字，沪/深/北交所）；港股 5 位码等返回 False。"""
        code = clean_stock_code(symbol)
        return len(code) == 6 and code[0] in "034689"

    @staticmethod
    def _to_sina_symbol(symbol: str) -> str:
        """将 A 股股票代码转换为 Sina 格式（sh/sz/bj）。"""
        code = clean_stock_code(symbol)
        if code.startswith("6"):
            prefix = "sh"
        elif code[:2] in {"43", "83", "87", "88", "92"}:
            prefix = "bj"
        else:
            prefix = "sz"
        return f"{prefix}{code}"
