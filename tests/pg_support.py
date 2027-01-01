"""跨测试目录共享的低层 PostgreSQL 辅助。

只承载被多个测试目录复用的真实 PG 操作：门控连接串、同库判定与显式门控、
nonebot-plugin-orm 共享引擎归还、后端 PID 读取、锁等待者有界等待。作用域、
业务夹具与各票专属隔离库仍归各测试目录自己的 support 模块。

``reset_shared_orm_engine`` 是本仓库**唯一**允许读取
``nonebot_plugin_orm._engines`` 的位置：生产代码一律经
``komari_bot.db.orm_connection`` 的公开 seam 取得共享引擎。
"""

from __future__ import annotations

import asyncio
import os
from contextlib import suppress
from typing import TYPE_CHECKING
from urllib.parse import urlparse

import pytest
from sqlalchemy import text

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

#: 真实 PostgreSQL 集成测试的 opt-in 门控连接串（未设置即跳过真实库用例）。
POSTGRES_URL: str = os.getenv("KOMARI_TEST_POSTGRES_URL", "")

_ASYNCPG_SCHEME = "postgresql+asyncpg://"
_PLAIN_POSTGRES_SCHEME = "postgresql://"

_POSTGRES_MISSING_REASON = "未配置真实 PostgreSQL 测试连接"
_POSTGRES_MISMATCH_REASON = (
    "KOMARI_TEST_POSTGRES_URL 与 nonebot sqlalchemy_database_url 不一致"
)


async def reset_shared_orm_engine() -> None:
    """Dispose nonebot-plugin-orm engines before crossing pytest event loops."""

    from nonebot import require

    require("nonebot_plugin_orm")
    import nonebot_plugin_orm as orm_module

    engines = getattr(orm_module, "_engines", None)
    if not engines:
        return
    for engine in list(engines.values()):
        with suppress(Exception):
            await engine.dispose()


def configured_database_url() -> str:
    """返回 nonebot-plugin-orm 实际配置的数据库 URL。"""

    from nonebot import get_driver

    return str(getattr(get_driver().config, "sqlalchemy_database_url", "") or "")


def to_asyncpg_url(url: str | None = None) -> str:
    """剥离一次 ``+asyncpg`` scheme，得到 asyncpg 直连可解析的 URL。"""

    target = POSTGRES_URL if url is None else url
    return target.replace(_ASYNCPG_SCHEME, _PLAIN_POSTGRES_SCHEME, 1)


def same_database(left: str, right: str) -> bool:
    """两个连接串是否指向同一个数据库（主机/端口/库名一致）。"""

    if not left or not right:
        return False
    left_parsed = urlparse(to_asyncpg_url(left))
    right_parsed = urlparse(to_asyncpg_url(right))
    return (
        left_parsed.hostname == right_parsed.hostname
        and (left_parsed.port or 5432) == (right_parsed.port or 5432)
        and left_parsed.path == right_parsed.path
    )


def require_postgres(*, configured_url: str | None = None) -> None:
    """对每个真实库用例显式执行门控配置与同库守卫。

    未设置门控连接串时立即跳过：此时绝不解析 nonebot 配置，因为 NoneBot
    可能尚未初始化（``nonebot.get_driver()`` 会直接失败）。
    """

    if not POSTGRES_URL:
        pytest.skip(_POSTGRES_MISSING_REASON)
    target = configured_database_url() if configured_url is None else configured_url
    if not same_database(POSTGRES_URL, target):
        pytest.skip(_POSTGRES_MISMATCH_REASON)


async def backend_pid(session: AsyncSession) -> int:
    return int(await session.scalar(text("SELECT pg_backend_pid()")))


async def wait_for_blocked(
    session_factory: async_sessionmaker[AsyncSession],
    blocker_pid: int,
    *,
    min_count: int = 1,
) -> None:
    """Wait for at least ``min_count`` real PostgreSQL lock waiters."""

    async with asyncio.timeout(5):
        while True:
            async with session_factory() as session:
                blocked = await session.scalar(
                    text(
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE :blocker = ANY(pg_blocking_pids(pid))"
                    ),
                    {"blocker": blocker_pid},
                )
            if int(blocked or 0) >= min_count:
                return
            await asyncio.sleep(0.02)
