"""共享的单行存储测试替身与工具（TSK-245 / TSK-246）。

只提供跨测试文件复用的最小会话替身、事件循环线程与 ``get_session``
补丁，避免在 ``test_single_row_storage.py``、``config_manager/test_storage.py``
与 ``test_prompt_storage.py`` 三处重复维护同一批测试基础设施。
"""

from __future__ import annotations

import asyncio
import sys
import threading
import types
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    import pytest

_UNSET = object()


class LoopThread:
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


class FakeScalars:
    """SQLAlchemy ``Result.scalars()`` 最小替身。"""

    def __init__(self, item: Any) -> None:
        self._item = item

    def first(self) -> Any:
        return self._item


class FakeResult:
    """SQLAlchemy ``Result`` 最小替身。"""

    def __init__(self, item: Any) -> None:
        self._item = item

    def scalars(self) -> FakeScalars:
        return FakeScalars(self._item)


class FakeSession:
    """最小 AsyncSession 替身，支持按序结果、固定结果与异步钩子。"""

    def __init__(
        self,
        *,
        get_results: list[Any] | None = None,
        execute_results: list[Any] | None = None,
        execute_result: Any = _UNSET,
        get_hook: Callable[[], Awaitable[Any]] | None = None,
        execute_hook: Callable[[Any], Awaitable[Any]] | None = None,
        close_hook: Callable[[], None] | None = None,
    ) -> None:
        self._get_results = list(get_results or [])
        self._execute_results = list(execute_results or [])
        self._execute_result = execute_result
        self._get_hook = get_hook
        self._execute_hook = execute_hook
        self._close_hook = close_hook
        self.get_calls: list[tuple[Any, Any]] = []
        self.executed: list[Any] = []
        self.commits = 0
        self.rollbacks = 0
        self.closes = 0
        self.expired: list[Any] = []

    async def get(self, model_cls: Any, pk: Any) -> Any:
        self.get_calls.append((model_cls, pk))
        if self._get_hook is not None:
            return await self._get_hook()
        if self._get_results:
            return self._get_results.pop(0)
        return None

    async def execute(self, statement: Any) -> Any:
        self.executed.append(statement)
        if self._execute_hook is not None:
            return await self._execute_hook(statement)
        if self._execute_results:
            return self._execute_results.pop(0)
        if self._execute_result is not _UNSET:
            return self._execute_result
        return FakeResult(None)

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1

    async def close(self) -> None:
        self.closes += 1
        if self._close_hook is not None:
            self._close_hook()

    def expire(self, instance: Any) -> None:
        self.expired.append(instance)


def patch_get_session(
    monkeypatch: pytest.MonkeyPatch,
    factory: Callable[[], Any],
) -> list[dict[str, Any]]:
    """把 ``nonebot_plugin_orm.get_session`` 替换为返回 ``factory()`` 的桩。"""
    calls: list[dict[str, Any]] = []
    try:
        import nonebot_plugin_orm
    except Exception:
        module: Any = types.ModuleType("nonebot_plugin_orm")
        monkeypatch.setitem(sys.modules, "nonebot_plugin_orm", module)
    else:
        module = nonebot_plugin_orm

    def _get_session(*args: Any, **kwargs: Any) -> Any:
        calls.append({"args": args, "kwargs": kwargs})
        return factory()

    monkeypatch.setattr(module, "get_session", _get_session, raising=False)
    return calls
