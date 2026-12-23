"""用户自选股与分组的 SQLAlchemy ORM 模型。"""

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import ARRAY, BigInteger, Boolean, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.clock import utc_now
from app.core.database import Base

if TYPE_CHECKING:
    from app.models.user import User


class UserWatchlistGroup(Base):
    """用户自选股分组表。

    owner_type='agent' 为交易 Agent 自选分组（user_id=NULL，不命中
    既有 user_id 过滤、不受用户删除级联——D17 干预面）；每 Agent 一组，
    agent_key 指向 trading_agent（每 Agent 一组，唯一约束见迁移）。
    """

    __tablename__ = "user_watchlist_group"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("user.id", ondelete="CASCADE"), nullable=True
    )
    owner_type: Mapped[str] = mapped_column(String(16), default="user", nullable=False)
    agent_key: Mapped[str | None] = mapped_column(String(32), nullable=True)  # owner_type='agent' 时必填，FK 见迁移
    name: Mapped[str] = mapped_column(String(50), nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    ai_review_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )

    user: Mapped["User"] = relationship("User")
    items: Mapped[list["UserWatchlist"]] = relationship(
        back_populates="group",
        lazy="selectin",
        order_by="UserWatchlist.created_at.desc()",
    )


class UserWatchlist(Base):
    """用户自选股表。"""

    __tablename__ = "user_watchlist"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("user.id", ondelete="CASCADE"), nullable=False)
    stock_code: Mapped[str] = mapped_column(String(10), nullable=False)
    # 市场维度：sh/sz/bj/hk；NULL 为历史行（A 股），展示与回填分发按需兜底解析
    market: Mapped[str | None] = mapped_column(String(4), nullable=True)
    tags: Mapped[list[str] | None] = mapped_column(ARRAY(String(50)), nullable=True)
    # 备注（#225）：NULL = 无备注；清空时与 note_updated_at 同置 NULL（应用层维护）
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    note_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    group_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("user_watchlist_group.id"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )

    user: Mapped["User"] = relationship("User", back_populates="watchlist")
    group: Mapped["UserWatchlistGroup"] = relationship("UserWatchlistGroup", back_populates="items")
