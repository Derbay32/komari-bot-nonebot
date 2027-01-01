"""共享 ORM 引擎提取与离线释放 seam 的单元测试（不需要数据库）。

验收三条生产不变量：

1. ``get_shared_orm_engine`` 是唯一的共享引擎取得入口：它必须始终关闭自己
   建立的临时会话（成功、绑定类型不合法、绑定读取失败都一样），并同时接受
   ``AsyncEngine`` 与 ``AsyncConnection`` 绑定；
2. ``dispose_shared_orm_engine`` 复用该入口做离线释放：ORM 未加载/未配置时
   安静返回，取消与信号照常向上传播，且**绝不**读取 nonebot-plugin-orm 的
   私有引擎注册表；
3. 运行时 ``SharedEngineConnectionPool`` 只经该入口借连接，``close()`` 保持
   无操作（插件关闭不得 dispose 共享引擎）。
"""

from __future__ import annotations

import asyncio
import sys
import types
from typing import TYPE_CHECKING, Any, cast

import pytest
from sqlalchemy.exc import (
    ArgumentError,
    NoSuchModuleError,
    SQLAlchemyError,
)
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    create_async_engine,
)

from komari_bot.db import orm_connection
from komari_bot.db.orm_connection import (
    SharedEngineConnectionPool,
    dispose_shared_orm_engine,
    get_shared_orm_engine,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy.ext.asyncio import AsyncSession

#: 绝不连接的合法 PG URL：异步引擎可以离线创建。
_UNREACHABLE_URL = "postgresql+asyncpg://unit:unit@127.0.0.1:1/komari_unit"

#: nonebot-plugin-orm 的私有引擎注册表属性名（拼装书写，避免仓库里出现直接
#: 访问字面量；只有 ``tests/pg_support.py`` 允许真正读取它）。
_PRIVATE_ENGINE_REGISTRY_ATTR = "_" + "engines"


def _offline_engine() -> AsyncEngine:
    return create_async_engine(_UNREACHABLE_URL)


class _FakeSession:
    """最小异步会话替身：只提供 ``bind`` 与 ``close``。"""

    def __init__(self, bind: object) -> None:
        self.bind = bind
        self.close_calls = 0

    async def close(self) -> None:
        self.close_calls += 1


class _BrokenBindSession:
    """读取 ``bind`` 即失败的替身：``close`` 仍必须被调用。"""

    def __init__(self) -> None:
        self.close_calls = 0

    @property
    def bind(self) -> object:
        msg = "会话绑定不可读"
        raise RuntimeError(msg)

    async def close(self) -> None:
        self.close_calls += 1


def _as_factory(
    session: object,
) -> Callable[[], AsyncSession]:
    return cast("Callable[[], AsyncSession]", lambda: session)


class _FakeEngine:
    """记录 ``dispose`` 次数的引擎替身。"""

    def __init__(self) -> None:
        self.dispose_calls = 0

    async def dispose(self) -> None:
        self.dispose_calls += 1


class _FakeModule(types.ModuleType):
    """记录被访问属性名的模块替身（用于证明从未读取私有引擎注册表）。"""

    def __init__(
        self,
        name: str,
        session_factory: Callable[[], object],
    ) -> None:
        super().__init__(name)
        self.get_session = session_factory
        self.accessed: list[str] = []

    def __getattr__(self, name: str) -> Any:
        self.accessed.append(name)
        raise AttributeError(name)


# ------------------------------ get_shared_orm_engine ------------------------------


async def test_get_shared_orm_engine_returns_session_bind_engine() -> None:
    engine = _offline_engine()
    session = _FakeSession(engine)
    try:
        assert await get_shared_orm_engine(_as_factory(session)) is engine
        assert session.close_calls == 1
    finally:
        await engine.dispose()


async def test_get_shared_orm_engine_unwraps_async_connection_bind() -> None:
    engine = _offline_engine()
    connection = AsyncConnection(engine)
    session = _FakeSession(connection)
    try:
        assert await get_shared_orm_engine(_as_factory(session)) is engine
        assert session.close_calls == 1
    finally:
        await engine.dispose()


async def test_get_shared_orm_engine_rejects_non_async_bind() -> None:
    session = _FakeSession(object())
    with pytest.raises(RuntimeError):
        await get_shared_orm_engine(_as_factory(session))
    assert session.close_calls == 1, "绑定类型不合法也必须关闭临时会话"


async def test_get_shared_orm_engine_closes_session_when_bind_read_fails() -> None:
    session = _BrokenBindSession()
    with pytest.raises(RuntimeError):
        await get_shared_orm_engine(_as_factory(session))
    assert session.close_calls == 1, "读取绑定失败也必须关闭临时会话"


async def test_get_shared_orm_engine_defaults_to_orm_session_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _offline_engine()
    session = _FakeSession(engine)
    module = _FakeModule("nonebot_plugin_orm", lambda: session)
    monkeypatch.setitem(sys.modules, "nonebot_plugin_orm", module)
    try:
        assert await get_shared_orm_engine() is engine
        assert session.close_calls == 1
        assert _PRIVATE_ENGINE_REGISTRY_ATTR not in module.accessed
    finally:
        await engine.dispose()


# ------------------------------ dispose_shared_orm_engine ------------------------------


async def test_dispose_shared_orm_engine_disposes_extracted_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _FakeEngine()

    async def _extract() -> _FakeEngine:
        return engine

    monkeypatch.setattr(orm_connection, "get_shared_orm_engine", _extract)
    await dispose_shared_orm_engine()
    assert engine.dispose_calls == 1


async def test_dispose_shared_orm_engine_uses_real_extraction_seam(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _offline_engine()
    session = _FakeSession(engine)
    monkeypatch.setitem(
        sys.modules,
        "nonebot_plugin_orm",
        _FakeModule("nonebot_plugin_orm", lambda: session),
    )

    disposed: list[int] = []
    original_dispose = AsyncEngine.dispose

    async def _spy(
        engine_self: AsyncEngine, *args: Any, **kwargs: Any
    ) -> None:
        disposed.append(id(engine_self))
        await original_dispose(engine_self, *args, **kwargs)

    monkeypatch.setattr(AsyncEngine, "dispose", _spy)
    try:
        await dispose_shared_orm_engine()
        assert disposed == [id(engine)]
        assert session.close_calls == 1
    finally:
        await original_dispose(engine)


@pytest.mark.parametrize(
    "error",
    [
        ImportError("未加载 nonebot-plugin-orm"),
        LookupError("缺少默认引擎"),
        RuntimeError("判定存储无法从会话绑定取得异步引擎"),
        ValueError("必须指定一个默认数据库"),
    ],
)
async def test_dispose_shared_orm_engine_ignores_unavailable_orm(
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    async def _extract() -> AsyncEngine:
        raise error

    monkeypatch.setattr(orm_connection, "get_shared_orm_engine", _extract)
    await dispose_shared_orm_engine()


@pytest.mark.parametrize(
    "error",
    [
        ArgumentError("Could not parse SQLAlchemy URL from string 'nonsense://'"),
        NoSuchModuleError("Can't load plugin: sqlalchemy.dialects:missing"),
        SQLAlchemyError("未知的 SQLAlchemy 配置失败"),
    ],
)
async def test_dispose_shared_orm_engine_ignores_sqlalchemy_config_errors(
    monkeypatch: pytest.MonkeyPatch,
    error: SQLAlchemyError,
) -> None:
    """畸形 ``SQLALCHEMY_DATABASE_URL`` / 未知方言不得从释放环节逃逸。"""

    async def _extract() -> AsyncEngine:
        raise error

    monkeypatch.setattr(orm_connection, "get_shared_orm_engine", _extract)
    await dispose_shared_orm_engine()


async def test_dispose_shared_orm_engine_ignores_unconfigured_orm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _unconfigured() -> object:
        msg = "必须指定一个默认数据库"
        raise ValueError(msg)

    module = _FakeModule("nonebot_plugin_orm", _unconfigured)
    monkeypatch.setitem(sys.modules, "nonebot_plugin_orm", module)
    await dispose_shared_orm_engine()
    assert _PRIVATE_ENGINE_REGISTRY_ATTR not in module.accessed


async def test_dispose_shared_orm_engine_ignores_missing_orm_module(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # ``None`` 让 import 以 ImportError 失败，模拟可选的 ORM 依赖缺失。
    monkeypatch.setitem(sys.modules, "nonebot_plugin_orm", None)
    await dispose_shared_orm_engine()


@pytest.mark.parametrize("stage", ["extract", "dispose"])
async def test_dispose_shared_orm_engine_propagates_cancellation(
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
) -> None:
    class _CancellingEngine:
        async def dispose(self) -> None:
            raise asyncio.CancelledError

    async def _extract() -> Any:
        if stage == "extract":
            raise asyncio.CancelledError
        return _CancellingEngine()

    monkeypatch.setattr(orm_connection, "get_shared_orm_engine", _extract)
    with pytest.raises(asyncio.CancelledError):
        await dispose_shared_orm_engine()


async def test_dispose_shared_orm_engine_propagates_engine_dispose_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FailingEngine:
        async def dispose(self) -> None:
            msg = "释放失败"
            raise RuntimeError(msg)

    async def _extract() -> Any:
        return _FailingEngine()

    monkeypatch.setattr(orm_connection, "get_shared_orm_engine", _extract)
    with pytest.raises(RuntimeError):
        await dispose_shared_orm_engine()


# ------------------------------ SharedEngineConnectionPool ------------------------------


class _ConnectProbeError(RuntimeError):
    """连接探针异常：证明 acquire 走到了共享引擎 seam。"""


class _ConnectProbeEngine:
    def __init__(self) -> None:
        self.connect_calls = 0

    def connect(self) -> Any:
        self.connect_calls += 1
        raise _ConnectProbeError


async def test_shared_pool_acquire_resolves_engine_through_public_seam(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _ConnectProbeEngine()
    calls: list[str] = []

    async def _extract(
        session_factory: Callable[[], AsyncSession] | None = None,
    ) -> Any:
        del session_factory
        calls.append("extract")
        return engine

    monkeypatch.setattr(orm_connection, "get_shared_orm_engine", _extract)
    pool = SharedEngineConnectionPool()
    with pytest.raises(_ConnectProbeError):
        async with pool.acquire():
            pass
    assert calls == ["extract"]
    assert engine.connect_calls == 1


async def test_shared_pool_close_is_runtime_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    disposed: list[str] = []

    async def _extract() -> Any:
        raise _ConnectProbeError

    async def _dispose() -> None:
        disposed.append("dispose")

    monkeypatch.setattr(orm_connection, "get_shared_orm_engine", _extract)
    monkeypatch.setattr(orm_connection, "dispose_shared_orm_engine", _dispose)
    pool = SharedEngineConnectionPool()
    await pool.close()
    assert pool._closed is True
    assert disposed == []


def test_orm_connection_exports_shared_seams() -> None:
    assert set(orm_connection.__all__) == {
        "SharedEngineConnectionPool",
        "get_shared_orm_connection_pool",
        "get_shared_orm_engine",
        "dispose_shared_orm_engine",
    }
