"""TSK-241: conversation flush runtime lifecycle controller behavior."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

from komari_bot.plugins.komari_chat.services import conversation_flush
from komari_bot.plugins.komari_chat.services.conversation_flush import (
    ConversationFlushRuntime,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine

    import pytest

    from komari_bot.plugins.komari_chat.services.conversation_flush import (
        ConversationFlushOrchestrator,
    )


@dataclass
class _FakeOrchestrator:
    """Minimal orchestrator double covering the runtime-owned lifecycle."""

    fail_next_run: bool = False
    shutdown_hook: Callable[[], None] | None = None
    started: int = 0
    flush_timeouts: list[float] = field(default_factory=list)

    async def run_forever(self) -> None:
        self.started += 1
        if self.fail_next_run:
            self.fail_next_run = False
            raise RuntimeError("boom")
        await asyncio.Event().wait()

    async def shutdown_flush(self, timeout_seconds: float = 5.0) -> None:
        if self.shutdown_hook is not None:
            self.shutdown_hook()
        self.flush_timeouts.append(timeout_seconds)


def _as_orchestrator(fake: _FakeOrchestrator) -> ConversationFlushOrchestrator:
    return cast("ConversationFlushOrchestrator", fake)


class _OrchestratorFactory:
    def __init__(self, *, shutdown_hook: Callable[[], None] | None = None) -> None:
        self.created: list[tuple[object, _FakeOrchestrator]] = []
        self.shutdown_hook = shutdown_hook

    def __call__(self, redis_client: object) -> ConversationFlushOrchestrator:
        fake = _FakeOrchestrator(shutdown_hook=self.shutdown_hook)
        self.created.append((redis_client, fake))
        return _as_orchestrator(fake)


class _GatedSleep:
    """Records requested waits and suspends each one on a gate."""

    def __init__(self) -> None:
        self.calls: list[float] = []
        self._gates: list[asyncio.Event] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
        gate = asyncio.Event()
        self._gates.append(gate)
        await gate.wait()

    def release_next(self) -> None:
        self._gates.pop(0).set()


class _TaskSpawner:
    def __init__(self) -> None:
        self.tasks: list[asyncio.Task[None]] = []

    def __call__(self, coro: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        task = asyncio.create_task(coro)
        self.tasks.append(task)
        return task


async def _wait_for(predicate: Callable[[], bool], max_wait: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max_wait
    while not predicate():
        if loop.time() > deadline:
            msg = "等待运行时条件超时"
            raise AssertionError(msg)
        await asyncio.sleep(0)


async def test_get_orchestrator_quietly_returns_none_when_unready() -> None:
    invoked: list[object] = []

    def _factory(redis_client: Any) -> ConversationFlushOrchestrator:
        del redis_client
        invoked.append(object())
        raise RuntimeError

    missing_store = ConversationFlushRuntime(
        context_store_getter=lambda: None,
        orchestrator_factory=_factory,
    )
    assert missing_store.get_orchestrator() is None

    store_without_redis = SimpleNamespace()
    missing_redis = ConversationFlushRuntime(
        context_store_getter=lambda: store_without_redis,
        orchestrator_factory=_factory,
    )
    assert missing_redis.get_orchestrator() is None
    assert invoked == []


async def test_get_orchestrator_caches_and_rebuilds_on_store_change() -> None:
    factory = _OrchestratorFactory()
    store_a = SimpleNamespace(redis=object())
    current: list[Any] = [store_a]
    runtime = ConversationFlushRuntime(
        context_store_getter=lambda: current[0],
        orchestrator_factory=factory,
    )

    first = runtime.get_orchestrator()
    assert first is not None
    assert runtime.get_orchestrator() is first
    assert len(factory.created) == 1

    store_b = SimpleNamespace(redis=object())
    current[0] = store_b
    rebuilt = runtime.get_orchestrator()
    assert rebuilt is not None
    assert rebuilt is not first
    assert len(factory.created) == 2
    assert factory.created[0][0] is store_a.redis
    assert factory.created[1][0] is store_b.redis


async def test_stop_closes_gate_before_awaiting_worker_cancellation() -> None:
    cancel_started = asyncio.Event()
    release_cancel = asyncio.Event()
    started = asyncio.Event()

    class _BlockingOrchestrator(_FakeOrchestrator):
        async def run_forever(self) -> None:
            self.started += 1
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancel_started.set()
                await release_cancel.wait()
                raise

    created: list[tuple[object, _BlockingOrchestrator]] = []

    def _factory(redis_client: object) -> ConversationFlushOrchestrator:
        fake = _BlockingOrchestrator()
        created.append((redis_client, fake))
        return _as_orchestrator(fake)

    current: list[Any] = [SimpleNamespace(redis=object())]
    spawner = _TaskSpawner()
    runtime = ConversationFlushRuntime(
        context_store_getter=lambda: current[0],
        orchestrator_factory=_factory,
        create_task=spawner,
    )

    await runtime.start()
    await started.wait()
    assert len(created) == 1
    first_fake = created[0][1]

    stop_task = asyncio.create_task(runtime.stop())
    await cancel_started.wait()

    current[0] = SimpleNamespace(redis=object())
    assert runtime.get_orchestrator() is None, (
        "stop() 等待 worker 取消期间接缝必须已关闭，不得返回或重建编排器"
    )
    await asyncio.sleep(0)
    assert runtime.get_orchestrator() is None
    assert len(created) == 1, "关闭闸门必须先于等待取消生效，禁止重建"

    release_cancel.set()
    await stop_task

    assert spawner.tasks[0].cancelled()
    assert first_fake.flush_timeouts == [5.0]
    assert len(created) == 1


async def test_stop_closes_gate_before_flushing_and_reopen_rebuilds() -> None:
    observed_during_flush: list[object] = []
    runtime_box: list[ConversationFlushRuntime] = []

    def _shutdown_hook() -> None:
        runtime = runtime_box[0]
        observed_during_flush.append(runtime.get_orchestrator())
        observed_during_flush.append(len(factory.created))

    factory = _OrchestratorFactory(shutdown_hook=_shutdown_hook)
    store = SimpleNamespace(redis=object())
    runtime = ConversationFlushRuntime(
        context_store_getter=lambda: store,
        orchestrator_factory=factory,
    )
    runtime_box.append(runtime)

    first = runtime.get_orchestrator()
    assert first is not None
    assert len(factory.created) == 1

    await runtime.stop()

    assert observed_during_flush == [None, 1], (
        "关闭时必须先清空缓存并置 closing，再执行 shutdown_flush"
    )
    first_fake = factory.created[0][1]
    assert first_fake.flush_timeouts == [5.0]
    assert runtime.get_orchestrator() is None
    assert len(factory.created) == 1, "closing 期间不得重建编排器"

    runtime.mark_open()
    rebuilt = runtime.get_orchestrator()
    assert rebuilt is not None
    assert rebuilt is not first
    assert len(factory.created) == 2
    await runtime.stop()


async def test_start_is_idempotent_and_stop_cancels_worker_then_flushes() -> None:
    factory = _OrchestratorFactory()
    sleep = _GatedSleep()
    spawner = _TaskSpawner()
    store = SimpleNamespace(redis=object())
    runtime = ConversationFlushRuntime(
        context_store_getter=lambda: store,
        orchestrator_factory=factory,
        sleep=sleep,
        create_task=spawner,
    )

    await runtime.start()
    await runtime.start()
    assert len(spawner.tasks) == 1
    task = spawner.tasks[0]
    await _wait_for(lambda: len(factory.created) == 1)
    fake = factory.created[0][1]
    await _wait_for(lambda: fake.started == 1)
    assert not task.done()

    await runtime.stop()

    assert task.cancelled()
    assert fake.flush_timeouts == [5.0]
    assert runtime.get_orchestrator() is None


async def test_worker_waits_quietly_without_context_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    errors: list[object] = []
    monkeypatch.setattr(
        conversation_flush,
        "logger",
        SimpleNamespace(
            exception=lambda *args, **kwargs: errors.append((args, kwargs))
        ),
    )
    built: list[object] = []

    def _factory(redis_client: Any) -> ConversationFlushOrchestrator:
        del redis_client
        built.append(object())
        raise RuntimeError

    sleep = _GatedSleep()
    spawner = _TaskSpawner()
    runtime = ConversationFlushRuntime(
        context_store_getter=lambda: None,
        orchestrator_factory=_factory,
        sleep=sleep,
        create_task=spawner,
    )

    await runtime.start()
    await _wait_for(lambda: len(sleep.calls) == 1)
    assert sleep.calls == [5.0]
    assert errors == []
    assert built == []

    await runtime.stop()
    assert len(sleep.calls) == 1


async def test_worker_isolates_run_forever_exception_and_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    errors: list[object] = []
    monkeypatch.setattr(
        conversation_flush,
        "logger",
        SimpleNamespace(
            exception=lambda *args, **kwargs: errors.append((args, kwargs))
        ),
    )
    failed = _FakeOrchestrator(fail_next_run=True)
    built: list[_FakeOrchestrator] = []

    def _factory(redis_client: Any) -> ConversationFlushOrchestrator:
        del redis_client
        built.append(failed)
        return _as_orchestrator(failed)

    sleep = _GatedSleep()
    spawner = _TaskSpawner()
    store = SimpleNamespace(redis=object())
    runtime = ConversationFlushRuntime(
        context_store_getter=lambda: store,
        orchestrator_factory=_factory,
        sleep=sleep,
        create_task=spawner,
    )

    await runtime.start()
    await _wait_for(lambda: len(errors) == 1)
    await _wait_for(lambda: len(sleep.calls) == 1)
    assert failed.started == 1
    assert sleep.calls == [5.0]

    sleep.release_next()
    await _wait_for(lambda: failed.started == 2)
    assert len(errors) == 1
    assert len(built) == 1

    await runtime.stop()
    assert spawner.tasks[0].cancelled()
    assert failed.flush_timeouts == [5.0]


async def test_worker_propagates_cancellation_without_logging_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    errors: list[object] = []
    monkeypatch.setattr(
        conversation_flush,
        "logger",
        SimpleNamespace(
            exception=lambda *args, **kwargs: errors.append((args, kwargs))
        ),
    )

    class _CancelledOrchestrator(_FakeOrchestrator):
        async def run_forever(self) -> None:
            self.started += 1
            raise asyncio.CancelledError

    fake = _CancelledOrchestrator()

    def _factory(redis_client: Any) -> ConversationFlushOrchestrator:
        del redis_client
        return _as_orchestrator(fake)

    spawner = _TaskSpawner()
    runtime = ConversationFlushRuntime(
        context_store_getter=lambda: SimpleNamespace(redis=object()),
        orchestrator_factory=_factory,
        create_task=spawner,
    )

    await runtime.start()
    task = spawner.tasks[0]
    await _wait_for(task.done)
    assert task.cancelled()
    assert errors == []

    await runtime.stop()
    assert fake.flush_timeouts == [5.0]
