"""尾盘试探进场的探测留痕 ORM 模型。"""

from datetime import date, datetime
from typing import Any

from sqlalchemy import Date, DateTime, Index, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.clock import utc_now
from app.core.database import Base


class TailProbeObservation(Base):
    """尾盘试探探测留痕：市场 gate 结论 + 逐票候选（影子期数据集）。

    一行 = 一次探测的一个结论：``kind='market'`` 是当日市场 gate 的通过/拒绝
    （含涨跌家数与指数分时快照），``kind='candidate'`` 是一只通过候选过滤的
    标的（含价量特征）。影子期只留痕不下单，该表即前向观察的数据集。
    """

    __tablename__ = "tail_probe_observation"
    __table_args__ = (
        Index("idx_tail_probe_observation_date", "trade_date"),
        {
            "comment": "尾盘试探探测留痕：市场 gate 与候选（影子期数据集）"
        },
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    probe_time: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    stock_code: Mapped[str | None] = mapped_column(String(12), nullable=True)
    verdict: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    detail: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
