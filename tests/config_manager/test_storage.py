"""config_manager 存储层公开门面测试（TSK-245）。

只通过 ``ConfigStorage`` / ``get_config_storage`` / ``close_config_storage_if_created``
等公开接口验证配置存储契约：配置专属中文错误消息、跨线程同步桥超时取消、
绑定应用事件循环后的 revision 轮询与 ``close_async`` 收束、关闭拒绝及单例
生命周期。共享持久化与会话桥接细节由 ``tests/config/test_single_row_storage.py``
覆盖。
"""

from __future__ import annotations

import asyncio
import inspect
import threading
from importlib import import_module
from typing import TYPE_CHECKING, Any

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
from tests.config.storage_test_support import (
    FakeSession,
    LoopThread,
    patch_get_session,
)

if TYPE_CHECKING:
    from collections.abc import Callable


@pytest.fixture
def storage_module() -> Any:
    return import_module("komari_bot.plugins.config_manager.storage")


class _RowsResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def __iter__(self) -> Any:
        return iter(self._rows)


class _Row:
    def __init__(self, plugin_name: str, revision: int) -> None:
        self.plugin_name = plugin_name
        self.revision = revision


def _watcher_session_factory(
    state: dict[str, Any],
    *,
    on_execute: Callable[[], None] | None = None,
) -> Callable[[], FakeSession]:
    async def _get() -> Any:
        return state["entity"]

    async def _execute(statement: Any) -> Any:
        del statement
        if on_execute is not None:
            on_execute()
        entity = state["entity"]
        return _RowsResult([_Row("user_data", int(entity.revision))])

    def _close() -> None:
        state["closes"] += 1

    def _factory() -> FakeSession:
        state["opens"] += 1
        return FakeSession(
            get_hook=_get,
            execute_hook=_execute,
            close_hook=_close,
        )

    return _factory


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


def test_config_storage_constructor_is_parameterless() -> None:
    signature = inspect.signature(ConfigStorage)
    assert "timeout_seconds" not in signature.parameters


def test_sync_bridge_timeout_cancels_in_flight_operation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    operation_started = threading.Event()
    cancelled = threading.Event()

    async def _hang() -> Any:
        operation_started.set()
        try:
            await asyncio.sleep(60)
            msg = "不应完成"
            raise AssertionError(msg)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    patch_get_session(monkeypatch, lambda: FakeSession(get_hook=_hang))
    monkeypatch.setattr(
        import_module("komari_bot.config.single_row_storage"),
        "DEFAULT_STORAGE_TIMEOUT_SECONDS",
        0.2,
    )
    storage = ConfigStorage()
    runner = LoopThread()
    storage.bind_app_loop(runner.loop)

    try:
        with pytest.raises(RuntimeError, match="配置存储操作超时"):
            storage.fetch("user_data")
        assert operation_started.is_set() is True
        assert cancelled.wait(timeout=1.0) is True
    finally:
        asyncio.run_coroutine_threadsafe(storage.close_async(), runner.loop).result(
            timeout=2
        )
        runner.stop()
        storage.close()


def test_sync_bridge_uses_bound_app_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entity = _entity(7, revision=3)
    opened_on: list[int] = []

    def _factory() -> Any:
        opened_on.append(threading.get_ident())
        return FakeSession(get_results=[entity])

    patch_get_session(monkeypatch, _factory)
    storage = ConfigStorage()
    runner = LoopThread()
    storage.bind_app_loop(runner.loop)

    try:
        stored = storage.fetch("user_data")
    finally:
        asyncio.run_coroutine_threadsafe(storage.close_async(), runner.loop).result(
            timeout=2
        )
        runner.stop()
        storage.close()

    assert isinstance(stored, StoredConfig)
    assert stored.plugin_name == "user_data"
    assert stored.revision == 3
    assert stored.config_data["initial_favorability"] == 7
    assert opened_on
    assert set(opened_on) == {runner.thread.ident}


def test_close_then_close_async_and_repeated_close_cancel_watcher_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state: dict[str, Any] = {
        "entity": _entity(7, revision=1),
        "opens": 0,
        "closes": 0,
        "watcher_started": threading.Event(),
        "task": None,
    }

    def _capture_task() -> None:
        state["task"] = asyncio.current_task()
        state["watcher_started"].set()

    patch_get_session(
        monkeypatch,
        _watcher_session_factory(state, on_execute=_capture_task),
    )
    storage = ConfigStorage()
    storage.register_watcher(
        "user_data",
        lambda _snapshot: None,
        max_staleness_seconds=0.1,
    )
    runner = LoopThread()
    storage.bind_app_loop(runner.loop)
    try:
        assert state["watcher_started"].wait(timeout=2.0) is True
        watcher_task = state["task"]
        assert isinstance(watcher_task, asyncio.Task)
        assert watcher_task.done() is False

        storage.close()
        storage.close()
        asyncio.run_coroutine_threadsafe(storage.close_async(), runner.loop).result(
            timeout=2
        )

        async def _await_watcher() -> str:
            try:
                await watcher_task
            except asyncio.CancelledError:
                return "cancelled"
            return "completed"

        outcome = asyncio.run_coroutine_threadsafe(
            _await_watcher(), runner.loop
        ).result(timeout=2)
        assert outcome == "cancelled"
        assert storage.closed is True
    finally:
        runner.stop()
        storage.close()


@pytest.mark.asyncio
async def test_watcher_polls_changes_and_close_async_stops_polling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state: dict[str, Any] = {
        "entity": _entity(7, revision=1),
        "opens": 0,
        "closes": 0,
    }

    patch_get_session(monkeypatch, _watcher_session_factory(state))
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
    patch_get_session(monkeypatch, FakeSession)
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
