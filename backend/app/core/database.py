"""异步数据库引擎与 session 工厂（全局单例）。"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import declarative_base

from app.core.config import get_settings

settings = get_settings()

Base = declarative_base()

engine = create_async_engine(
    str(settings.database_url),
    echo=settings.database_echo,
    future=True,
)

AsyncSessionLocal = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False,
)

_factory_override: ContextVar[async_sessionmaker[AsyncSession] | None] = ContextVar(
    "session_factory_override", default=None
)


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    """当前上下文的 session 工厂；被 override（回放回测 schema 注入）时返回之。"""
    return _factory_override.get() or AsyncSessionLocal


@contextmanager
def session_factory_override(
    factory: async_sessionmaker[AsyncSession],
) -> Iterator[None]:
    """协程级切换 session 工厂（contextvars 按 asyncio 任务隔离，并行互不干扰）。"""
    token = _factory_override.set(factory)
    try:
        yield
    finally:
        _factory_override.reset(token)
