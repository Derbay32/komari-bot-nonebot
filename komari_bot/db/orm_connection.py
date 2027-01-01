"""nonebot-plugin-orm 共享引擎的 asyncpg 兼容连接适配。

背景
----
ticket 10 把 komari_memory / komari_knowledge / komari_help 的数据库连接
来源从自研 asyncpg 池切换到 nonebot-plugin-orm 共享引擎，同时保留这些插件
的 raw SQL（向量检索 / HNSW / UNLOGGED / advisory lock 的判定依据不动）。
TSK-200 起旧 Agent Run 日志插件的存储已完整退役，不再经本适配层访问数据库。

实现形态
--------
选定「共享引擎底层 raw connection」形态：``acquire()`` 每次从 nonebot-plugin-orm
默认引擎借出 ``AsyncConnection``，取其池代理（``get_raw_connection()`` 返回
``_ConnectionFairy``）的 ``driver_connection`` —— 即真正的 asyncpg 连接对象，
对调用方暴露 asyncpg Connection 原生 API。这样：

- 全部现存 SQL 的 ``$n`` 占位符、``fetchrow/fetchval/fetch/execute/executemany``、
  ``transaction()``（含 ``isolation="repeatable_read", readonly=True``）、
  pgvector 向量参数（``$1::vector`` 字符串绑定）、数组参数、advisory xact lock
  语义与旧 asyncpg 池逐字等价，无需改写任何语句；
- 归还语义：``AsyncConnection`` 上下文退出即把连接归还 SQLAlchemy 连接池，
  池回收时对未提交事务执行回滚；调用方保持「事务一定用 ``async with
  conn.transaction()`` 包裹」的既有纪律即可；
- 配置统一从 nonebot-plugin-orm 读取（``SQLALCHEMY_DATABASE_URL``），本模块
  不再消费任何自研 PG 连接配置（v2.0.0 已删除）；
- 引擎生命周期由 nonebot-plugin-orm 托管：``close()`` 是无操作，插件关闭时
  不得 dispose 共享引擎（会破坏其他插件）。

类型约定：生产代码类型注解统一使用本模块的 ``SharedEngineConnectionPool``；
由于它按 asyncpg Pool 接口子集实现，``TYPE_CHECKING`` 块中的 asyncpg 类型
注解保持不变。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from threading import Lock
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    import asyncpg
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession


async def get_shared_orm_engine(
    session_factory: "Callable[[], AsyncSession] | None" = None,
) -> "AsyncEngine":
    """取得 nonebot-plugin-orm 共享异步引擎（进程唯一生产提取入口）。

    临时会话只用于读取 ``session.bind``，无论绑定类型是否合法、读取是否
    失败都会在 ``finally`` 中关闭；调用方因此不会泄漏未关闭的会话。

    Args:
        session_factory: 会话工厂；缺省使用 ``nonebot_plugin_orm.get_session``，
            离线 CLI 与测试可注入自有工厂，但引擎所有权不变。

    Raises:
        RuntimeError: 会话绑定既不是 ``AsyncEngine`` 也不是 ``AsyncConnection``。
    """
    from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

    factory = session_factory
    if factory is None:
        from nonebot_plugin_orm import get_session

        factory = get_session

    session = factory()
    try:
        bind = session.bind
    finally:
        # ``AsyncSession.close`` 始终是协程：直接等待，不做可等待性探测。
        await session.close()

    if isinstance(bind, AsyncEngine):
        return bind
    if isinstance(bind, AsyncConnection):
        # 会话绑定在调用方自有连接上：从它的公开 engine 另取一条，
        # 绝不借用（更不会关闭）调用方的连接。
        return bind.engine
    msg = "共享 ORM 会话绑定的既不是异步引擎也不是异步连接"
    raise RuntimeError(msg)


async def dispose_shared_orm_engine() -> None:
    """离线释放共享引擎（CLI / prestart 在事件循环退出前调用）。

    运行时插件关闭**不得**调用本函数：共享引擎归 nonebot-plugin-orm 托管。
    提取阶段任何普通异常（ORM 未加载/未配置、畸形 ``SQLALCHEMY_DATABASE_URL``、
    未知方言等）都安静返回；``dispose()`` 本身位于该守卫之外，真实释放失败
    仍向上传播。不捕获 ``BaseException``：取消与进程信号一律继续传播。
    """
    try:
        engine = await get_shared_orm_engine()
    except Exception:
        return
    await engine.dispose()


class SharedEngineConnectionPool:
    """nonebot-plugin-orm 共享引擎的 asyncpg 兼容连接租约。

    对调用方保持 ``asyncpg.Pool`` 的 ``acquire()`` 接口子集；每次 acquire
    都从共享引擎借出底层 asyncpg 连接，用完即归还，不持有常驻连接。
    """

    def __init__(self) -> None:
        self._closed = False

    @asynccontextmanager
    async def acquire(self) -> "AsyncIterator[asyncpg.Connection]":
        """借出共享引擎底层 asyncpg 连接。

        ``AsyncConnection`` 上下文退出时归还连接池；若调用方遗留未提交
        事务，SQLAlchemy 池回收逻辑会回滚，不会污染下一个借用者。
        """
        engine = await get_shared_orm_engine()
        async with engine.connect() as connection:
            raw = await connection.get_raw_connection()
            driver = cast("asyncpg.Connection", raw.driver_connection)
            yield driver

    async def probe(self) -> bool:
        """探测数据库可达性（初始化阶段用于保持降级语义）。"""
        try:
            async with self.acquire() as conn:
                value = await conn.fetchval("SELECT 1")
                return value == 1
        except Exception:
            return False

    async def close(self) -> None:
        """无操作：共享引擎由 nonebot-plugin-orm 托管，插件关闭不 dispose。"""
        self._closed = True


_shared_pool: SharedEngineConnectionPool | None = None
_pool_creation_lock = Lock()


def get_shared_orm_connection_pool() -> SharedEngineConnectionPool:
    """返回进程级共享的引擎连接租约单例。"""
    global _shared_pool  # noqa: PLW0603
    if _shared_pool is None:
        with _pool_creation_lock:
            if _shared_pool is None:
                _shared_pool = SharedEngineConnectionPool()
    return _shared_pool


__all__ = [
    "SharedEngineConnectionPool",
    "dispose_shared_orm_engine",
    "get_shared_orm_connection_pool",
    "get_shared_orm_engine",
]
