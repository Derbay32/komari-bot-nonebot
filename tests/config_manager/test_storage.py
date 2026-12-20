"""config_manager 存储层公开门面测试（TSK-245）。

只通过 ``ConfigStorage`` / ``get_config_storage`` / ``close_config_storage_if_created``
等公开接口验证配置存储契约：配置专属中文错误消息、跨线程同步桥超时取消、
绑定应用事件循环后的 revision 轮询与 ``close_async`` 收束、关闭拒绝及单例
生命周期。共享持久化与会话桥接细节由 ``tests/config/test_single_row_storage.py``
覆盖。
"""

from __future__ import annotations

import asyncio
import sys
import threading
import types
from importlib import import_module
from typing import Any

import pytest

from komari_bot.plugins.config_manager.storage import (
    ConfigStorage,
    StoredConfig,
    close_config_storage_if_created,
    get_config_storage,
)
from komari_bot.plugins.user_data.config_schema import (
    DynamicConfigSchema as UserDataConfigSchema,
)


@pytest.fixture
def storage_module() -> Any:
    return import_module("komari_bot.plugins.config_manager.storage")


class _LoopThread:
    """后台承载事件循环的线程，模拟应用事件循环。"""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        loop_started = threading.Event()
        self.loop.call_soon_threadsafe(loop_started.set)
        if not loop_started.wait(timeout=1.0):
            msg = "测试事件循环未能及时启动"
            raise RuntimeError(msg)

    def stop(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=2)
        self.loop.close()


class _NoopSession:
    async def get(self, model_cls: Any, pk: Any) -> Any:
        del model_cls, pk
        return None

    async def execute(self, statement: Any) -> Any:
        del statement
        return None

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None

    async def close(self) -> None:
        return None


class _EntitySession:
    def __init__(self, entity: Any) -> None:
        self._entity = entity

    async def get(self, model_cls: Any, pk: Any) -> Any:
        del model_cls, pk
        return self._entity

    async def execute(self, statement: Any) -> Any:
        del statement
        return None

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None

    async def close(self) -> None:
        return None


class _HangingSession:
    def __init__(
        self,
        *,
        started: threading.Event,
        cancelled: threading.Event,
    ) -> None:
        self._started = started
        self._cancelled = cancelled

    async def get(self, model_cls: Any, pk: Any) -> Any:
        del model_cls, pk
        self._started.set()
        try:
            await asyncio.sleep(60)
            msg = "不应完成"
            raise AssertionError(msg)
        except asyncio.CancelledError:
            self._cancelled.set()
            raise

    async def execute(self, statement: Any) -> Any:
        del statement
        return None

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None

    async def close(self) -> None:
        return None


class _RowsResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def __iter__(self) -> Any:
        return iter(self._rows)


class _Row:
    def __init__(self, plugin_name: str, revision: int) -> None:
        self.plugin_name = plugin_name
        self.revision = revision


class _WatcherSession:
    def __init__(self, state: dict[str, Any]) -> None:
        self._state = state

    async def get(self, model_cls: Any, pk: Any) -> Any:
        del model_cls, pk
        return self._state["entity"]

    async def execute(self, statement: Any) -> Any:
        del statement
        entity = self._state["entity"]
        return _RowsResult([_Row("user_data", int(entity.revision))])

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None

    async def close(self) -> None:
        self._state["closes"] += 1


def _patch_get_session(
    monkeypatch: pytest.MonkeyPatch,
    factory: Any,
) -> None:
    try:
        import nonebot_plugin_orm
    except Exception:
        module: Any = types.ModuleType("nonebot_plugin_orm")
        monkeypatch.setitem(sys.modules, "nonebot_plugin_orm", module)
    else:
        module = nonebot_plugin_orm

    def _get_session(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        return factory()

    monkeypatch.setattr(module, "get_session", _get_session, raising=False)


def _entity(favorability: int, *, revision: int) -> UserDataConfigSchema:
    from datetime import UTC, datetime

    entity = UserDataConfigSchema(initial_favorability=favorability)
    entity.revision = revision
    entity.updated_at = datetime.now(UTC)
    return entity


def test_sync_operations_inside_event_loop_raise() -> None:
    storage = ConfigStorage()

    async def _caller() -> None:
        with pytest.raises(
            RuntimeError,
            match="事件循环内禁止阻塞等待配置存储，请改用对应的 _async 方法",
        ):
            storage.fetch("user_data")

    try:
        asyncio.run(_caller())
    finally:
        storage.close()


def test_closed_storage_rejects_new_operations() -> None:
    storage = ConfigStorage()
    storage.close()

    assert storage.closed is True
    with pytest.raises(RuntimeError, match="配置存储已关闭"):
        storage.fetch("user_data")


@pytest.mark.asyncio
async def test_close_async_rejects_async_operations_and_is_idempotent() -> None:
    storage = ConfigStorage()
    await storage.close_async()
    await storage.close_async()

    assert storage.closed is True
    with pytest.raises(RuntimeError, match="配置存储已关闭"):
        await storage.fetch_async("user_data")


def test_sync_bridge_timeout_cancels_in_flight_operation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    operation_started = threading.Event()
    cancelled = threading.Event()
    _patch_get_session(
        monkeypatch,
        lambda: _HangingSession(
            started=operation_started,
            cancelled=cancelled,
        ),
    )
    storage = ConfigStorage(timeout_seconds=0.2)
    runner = _LoopThread()
    storage.bind_app_loop(runner.loop)

    try:
        with pytest.raises(RuntimeError, match="配置存储操作超时"):
            storage.fetch("user_data")
        assert operation_started.is_set() is True
        assert cancelled.wait(timeout=1.0) is True
    finally:
        asyncio.run_coroutine_threadsafe(
            storage.close_async(), runner.loop
        ).result(timeout=2)
        runner.stop()
        storage.close()


def test_sync_bridge_uses_bound_app_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entity = _entity(7, revision=3)
    opened_on: list[int] = []

    def _factory() -> Any:
        opened_on.append(threading.get_ident())
        return _EntitySession(entity)

    _patch_get_session(monkeypatch, _factory)
    storage = ConfigStorage()
    runner = _LoopThread()
    storage.bind_app_loop(runner.loop)

    try:
        stored = storage.fetch("user_data")
    finally:
        asyncio.run_coroutine_threadsafe(
            storage.close_async(), runner.loop
        ).result(timeout=2)
        runner.stop()
        storage.close()

    assert isinstance(stored, StoredConfig)
    assert stored.plugin_name == "user_data"
    assert stored.revision == 3
    assert stored.config_data["initial_favorability"] == 7
    assert opened_on
    assert set(opened_on) == {runner.thread.ident}


@pytest.mark.asyncio
async def test_watcher_polls_changes_and_close_async_stops_polling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state: dict[str, Any] = {
        "entity": _entity(7, revision=1),
        "opens": 0,
        "closes": 0,
    }

    def _factory() -> Any:
        state["opens"] += 1
        return _WatcherSession(state)

    _patch_get_session(monkeypatch, _factory)
    storage = ConfigStorage()
    observed: list[StoredConfig] = []
    changed = asyncio.Event()

    def _on_change(snapshot: StoredConfig) -> None:
        observed.append(snapshot)
        changed.set()

    storage.register_watcher(
        "user_data",
        _on_change,
        max_staleness_seconds=0.1,
    )
    storage.bind_app_loop(asyncio.get_running_loop())
    try:
        await asyncio.wait_for(changed.wait(), timeout=2)
        assert observed[-1].revision == 1
        assert observed[-1].config_data["initial_favorability"] == 7

        state["entity"] = _entity(99, revision=2)
        changed.clear()
        await asyncio.wait_for(changed.wait(), timeout=2)
        assert observed[-1].revision == 2
        assert observed[-1].config_data["initial_favorability"] == 99
    finally:
        await storage.close_async()

    assert storage.closed is True
    opens_after_close = int(state["opens"])
    await asyncio.sleep(0.3)
    assert int(state["opens"]) == opens_after_close
    assert int(state["closes"]) == int(state["opens"])
    with pytest.raises(RuntimeError, match="配置存储已关闭"):
        await storage.fetch_async("user_data")


@pytest.mark.asyncio
async def test_unregistered_model_raises_exact_config_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_get_session(monkeypatch, lambda: _NoopSession())
    storage = ConfigStorage()
    try:
        with pytest.raises(
            RuntimeError,
            match="配置资源 tsk245_unknown 未注册强类型配置表",
        ):
            await storage.fetch_async("tsk245_unknown")
    finally:
        await storage.close_async()


@pytest.mark.asyncio
async def test_close_config_storage_if_created_singleton_lifecycle() -> None:
    await close_config_storage_if_created()
    first = get_config_storage()
    assert get_config_storage() is first

    await close_config_storage_if_created()
    assert first.closed is True

    replacement = get_config_storage()
    assert replacement is not first
    await close_config_storage_if_created()
    assert replacement.closed is True

    # 全局引用已经清除：再次关闭不应创建新实例。
    await close_config_storage_if_created()


@pytest.mark.asyncio
async def test_close_config_storage_if_created_does_not_create_storage(
    storage_module: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[object] = []

    class _TrackingStorage:
        def __init__(self) -> None:
            created.append(self)

        async def close_async(self) -> None:
            return None

    await close_config_storage_if_created()
    monkeypatch.setattr(storage_module, "ConfigStorage", _TrackingStorage)

    await close_config_storage_if_created()

    assert created == []
