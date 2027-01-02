"""TSK-279 Stage-C1 RED: real production lifecycle assembly.

C1 pins the **real** assembly: the roulette package registers exactly one
driver startup/shutdown hook, the startup hook builds the real application
(config -> storage recovery -> QQ install -> scheduler jobs) and the shutdown
hook tears it down in order.  These cases verify the *actual* registered hooks,
the *actual* installed QQ runtime and the *real* registered ``scheduler.func``
objects - never a hand-written fake runtime standing in for the assembly.

Production module ``komari_bot.plugins.komari_roulette.lifecycle`` does not
exist yet, so the C1 cases fail with ``ModuleNotFoundError`` / ``AttributeError``
(the expected "missing seam" RED bucket), never with a whole-file collection
error.
"""

from __future__ import annotations

import asyncio
import importlib
import json
from contextlib import suppress
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.pg_support import backend_pid, wait_for_blocked

from .command_support import (
    PG_REQUIRED,
    hold_group_lock,
)
from .tsk279_lifecycle_support import (
    LIFECYCLE_MODULE,
    QQ_MODULE,
    application_api,
    delete_roulette_config,
    install_dependency_readiness,
    invoke_hook,
    lifecycle_context,
    lifecycle_symbol,
    require_single_shutdown_hook,
    require_single_startup_hook,
)
from .tsk279_support import (
    LEAKY_FAULT_TOKENS,
    harness_fixture_body,
    insert_waiting_game,
    seed_aged_receipt,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from .tsk279_support import Tsk279Harness

pytestmark = [pytest.mark.asyncio]


class TogglableConfig:
    """Config port double mirroring the real ``ConfigManager`` read API.

    ``fail`` is live: the startup snapshot and the per-call re-reads can be
    forced to fail after the runtime already reached READY, which is how the
    "recovery job really drives the runtime state machine" case is observed.
    """

    def __init__(self, *, roulette_enabled: bool = True) -> None:
        self.roulette_enabled = roulette_enabled
        self.fail = False
        self.initialize_calls = 0
        self.get_calls = 0
        self.updates: list[tuple[str, object]] = []

    def _snapshot(self) -> Any:
        if self.fail:
            message = "config storage unavailable (C1 test port)"
            raise RuntimeError(message)
        return SimpleNamespace(roulette_enabled=self.roulette_enabled)

    async def initialize_async(self, *args: object, **kwargs: object) -> Any:
        del args, kwargs
        self.initialize_calls += 1
        return self._snapshot()

    def get(self) -> Any:
        self.get_calls += 1
        return self._snapshot()

    async def get_async(self) -> Any:
        self.get_calls += 1
        return self._snapshot()

    async def update_field_async(self, field: str, **kwargs: object) -> Any:
        value = kwargs.get("value")
        self.updates.append((field, value))
        setattr(self, field, value)
        return self._snapshot()


class BlockingConfig(TogglableConfig):
    """Config port whose first ``initialize_async`` blocks until released.

    Used to prove a shutdown that races an in-flight (config-initialize) startup
    never lets the startup install the QQ runtime after shutdown returned.
    """

    def __init__(self, *, roulette_enabled: bool = True) -> None:
        super().__init__(roulette_enabled=roulette_enabled)
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def initialize_async(self, *args: object, **kwargs: object) -> Any:
        self.entered.set()
        await self.release.wait()
        return await super().initialize_async(*args, **kwargs)


class BlockingFailingConfig(TogglableConfig):
    """Config port whose ``initialize_async`` blocks, then fails.

    Used to prove a shutdown that completed first must also abort a *failed*
    startup: the generation guard currently only covers the healthy branch, so a
    dependency that fails after shutdown still installs the fail-closed bootstrap
    graph and re-registers the owned jobs on top of a stopped process.
    """

    def __init__(self, *, roulette_enabled: bool = True) -> None:
        super().__init__(roulette_enabled=roulette_enabled)
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def initialize_async(self, *args: object, **kwargs: object) -> Any:
        del args, kwargs
        self.entered.set()
        await self.release.wait()
        message = "config dependency failed after shutdown (C1 test)"
        raise RuntimeError(message)


@pytest.fixture
async def harness() -> AsyncIterator[Tsk279Harness]:
    async for current in harness_fixture_body():
        yield current


async def _pending_fulfillment_count(session_factory: Any) -> int:
    """Ground-truth count of receipts still awaiting a platform confirmation.

    The owner observation must not fabricate this at read time; comparing the
    snapshot against the real status view is what proves the assembled jobs
    really refreshed it.
    """

    async with session_factory() as session:
        value = await session.scalar(
            text(
                "SELECT count(*) FROM komari_roulette_fulfillments "
                "WHERE state IN ('NOT_STARTED', 'PENDING_CONFIRMATION')"
            )
        )
    return int(value or 0)


async def _scoped_fulfillment_states(
    session_factory: Any,
    current: Any,
) -> list[tuple[str, Any]]:
    """Return ``(state, platform_message_id)`` for one exact scope's receipts."""

    async with session_factory() as session:
        rows = await session.execute(
            text(
                "SELECT f.state, f.platform_message_id "
                "FROM komari_roulette_fulfillments AS f "
                "JOIN komari_roulette_command_receipts AS r "
                "ON r.receipt_id = f.receipt_id "
                "WHERE r.app_id = :app_id AND r.group_openid = :group_openid"
            ),
            {"app_id": current.app_id, "group_openid": current.group_openid},
        )
        return [(str(row[0]), row[1]) for row in rows.all()]


# ---------------------------------------------------------------------------
# Real driver hook registration
# ---------------------------------------------------------------------------


async def test_package_import_registers_single_driver_hooks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The package import registers exactly one startup + one shutdown hook."""

    async with lifecycle_context(monkeypatch) as ctx:
        require_single_startup_hook(ctx)
        require_single_shutdown_hook(ctx)
        assert ctx.config_manager_calls == []


# ---------------------------------------------------------------------------
# Start: config acquisition, QQ install, owned jobs
# ---------------------------------------------------------------------------


@PG_REQUIRED
async def test_start_installs_qq_adapter_and_registers_owned_jobs_once(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from komari_bot.plugins.komari_roulette.config_schema import DynamicConfigSchema
    from komari_bot.plugins.komari_roulette.maintenance import (
        CLEANUP_JOB_ID,
        RECOVERY_JOB_ID,
    )

    await delete_roulette_config(harness.engine)
    try:
        async with lifecycle_context(monkeypatch) as ctx:
            startup = require_single_startup_hook(ctx)
            await invoke_hook(startup)

            api = application_api()
            app = api["get_roulette_application"]()
            assert app is not None, "startup hook must install the application"
            assert app.runtime is not None
            assert ctx.config_manager_calls == [
                ("komari_roulette", DynamicConfigSchema)
            ]

            qq = __import__(QQ_MODULE, fromlist=["get_roulette_qq_adapter"])
            assert qq.get_roulette_qq_adapter() is not None, (
                "startup must install the QQ runtime"
            )

            job_ids = {
                job["kwargs"].get("id") for job in ctx.scheduler.jobs
            }
            assert job_ids == {RECOVERY_JOB_ID, CLEANUP_JOB_ID}, (
                f"startup must register exactly the owned jobs, got {job_ids}"
            )

            # Repeated startup is single-flight: no duplicate jobs / re-acquire.
            await invoke_hook(startup)
            assert len(ctx.scheduler.add_job_calls) == 2
            assert ctx.config_manager_calls == [
                ("komari_roulette", DynamicConfigSchema)
            ]
    finally:
        await delete_roulette_config(harness.engine)


@PG_REQUIRED
async def test_recovery_job_func_reaches_runtime_state_machine(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The registered recovery ``func`` must flow through the runtime.

    After the runtime records a failure, invoking the *registered* job callback
    must clear it only by running the runtime's own recovery path (config
    re-read -> tick -> publish).  A callback that bypassed the runtime and
    called ``advance_due`` directly would leave the runtime FAILED.
    """

    await delete_roulette_config(harness.engine)
    config_holder: dict[str, TogglableConfig] = {}

    def factory(
        plugin_name: str,
        config_schema: type[object],
        env_config_schema: type[object] | None,
    ) -> TogglableConfig:
        del plugin_name, config_schema, env_config_schema
        port = TogglableConfig(roulette_enabled=True)
        config_holder["port"] = port
        return port

    try:
        async with lifecycle_context(monkeypatch, manager_factory=factory) as ctx:
            startup = require_single_startup_hook(ctx)
            await invoke_hook(startup)
            app = application_api()["get_roulette_application"]()
            assert app is not None
            port = config_holder["port"]
            if app.runtime.get_state().status.value == "failed":
                # start() itself may have recorded a transient failure; recover
                # once so the baseline really is READY before injecting.
                await app.runtime.run_recovery_tick()

            from komari_bot.plugins.komari_roulette.maintenance import (
                RECOVERY_JOB_ID,
            )

            job = ctx.scheduler.get_job(RECOVERY_JOB_ID)
            assert job is not None
            callback = job["func"]

            # Force a recorded failure that only a real runtime tick can clear.
            port.fail = True
            assert app.runtime.get_state().status.value == "failed"
            port.fail = False
            assert app.runtime.get_state().status.value == "failed", (
                "a readable config alone must not clear a recorded failure"
            )

            await callback()
            assert app.runtime.get_state().status.value != "failed", (
                "the registered recovery callback must drive the runtime "
                "state machine, not bypass it"
            )
            assert app.runtime.get_state().recovery_completed is True
    finally:
        await delete_roulette_config(harness.engine)


@PG_REQUIRED
async def test_business_disabled_keeps_maintenance_and_never_allows(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``roulette_enabled=false`` pauses business but keeps recovery scheduled."""

    from komari_bot.plugins.komari_roulette.maintenance import (
        CLEANUP_JOB_ID,
        RECOVERY_JOB_ID,
    )

    await delete_roulette_config(harness.engine)
    try:
        async with lifecycle_context(monkeypatch) as ctx:
            startup = require_single_startup_hook(ctx)
            await invoke_hook(startup)
            app = application_api()["get_roulette_application"]()
            assert app is not None

            job_ids = {job["kwargs"].get("id") for job in ctx.scheduler.jobs}
            assert job_ids == {RECOVERY_JOB_ID, CLEANUP_JOB_ID}

            # The recovery callback still runs while business is disabled.
            recovery_job = ctx.scheduler.get_job(RECOVERY_JOB_ID)
            await recovery_job["func"]()

            disabled = app.runtime.get_state()
            assert app.runtime.accepting is False
            assert disabled.status.value == "disabled"
            assert disabled.reason_code == "plugin_disabled"
    finally:
        await delete_roulette_config(harness.engine)


# ---------------------------------------------------------------------------
# Shutdown: remove owned jobs, clear QQ dispatch, bounded + idempotent
# ---------------------------------------------------------------------------


@PG_REQUIRED
async def test_stop_removes_owned_jobs_and_clears_qq_adapter(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from komari_bot.plugins.komari_roulette.maintenance import (
        CLEANUP_JOB_ID,
        RECOVERY_JOB_ID,
    )

    await delete_roulette_config(harness.engine)
    try:
        async with lifecycle_context(monkeypatch) as ctx:
            startup = require_single_startup_hook(ctx)
            shutdown = require_single_shutdown_hook(ctx)
            await invoke_hook(startup)
            app = application_api()["get_roulette_application"]()
            assert app is not None

            qq = __import__(QQ_MODULE, fromlist=["get_roulette_qq_adapter"])
            assert qq.get_roulette_qq_adapter() is not None

            await invoke_hook(shutdown)

            assert application_api()["get_roulette_application"]() is None
            assert qq.get_roulette_qq_adapter() is None
            assert ctx.scheduler.jobs == []
            assert set(ctx.scheduler.removed_job_ids) == {
                RECOVERY_JOB_ID,
                CLEANUP_JOB_ID,
            }

            # Idempotent repeated shutdown: no exception, nothing left.
            await invoke_hook(shutdown)
            assert ctx.scheduler.jobs == []
    finally:
        await delete_roulette_config(harness.engine)


@PG_REQUIRED
async def test_owned_job_removal_failure_is_recorded_as_runtime_failed(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing owned-job removal is a classified runtime fault, not a log line.

    The shutdown must still complete, and the owner keeps the closed
    ``runtime_failed`` counter so an operator can see that the scheduler refused
    the removal instead of the fact silently disappearing into a warning.
    """

    from komari_bot.plugins.komari_roulette.maintenance import (
        CLEANUP_JOB_ID,
        RECOVERY_JOB_ID,
    )

    await delete_roulette_config(harness.engine)
    try:
        async with lifecycle_context(monkeypatch) as ctx:
            startup = require_single_startup_hook(ctx)
            shutdown = require_single_shutdown_hook(ctx)
            await invoke_hook(startup)
            app = application_api()["get_roulette_application"]()
            assert app is not None

            def failing_remove_job(job_id: str, *args: Any, **kwargs: Any) -> None:
                del args, kwargs
                assert job_id in {RECOVERY_JOB_ID, CLEANUP_JOB_ID}
                message = "job store unavailable (TSK-261 test)"
                raise RuntimeError(message)

            monkeypatch.setattr(ctx.scheduler, "remove_job", failing_remove_job)
            await invoke_hook(shutdown)

            # The owner's own snapshot keeps the counter even though the process
            # slot is cleared by the shutdown that recorded it.
            counts = dict(app.runtime.get_observation().fault_counts)
            assert counts["runtime_failed"] == 2, counts
            assert application_api()["get_roulette_application"]() is None
    finally:
        await delete_roulette_config(harness.engine)


# --------------------------------------------------------------------------
# Classified faults on the live owner (TSK-253 review findings)
# --------------------------------------------------------------------------


@PG_REQUIRED
async def test_recovery_entry_install_failure_is_runtime_failed_and_observable(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An install failure on the live 60-second entry is a classified fault.

    ``_state.app`` is live while the periodic entry installs the QQ runtime, so a
    failing install must be recorded as ``runtime_failed`` on that owner - which
    is exactly what makes it observable through
    ``GET /api/v2/komari-roulette/status`` - and the scheduler callback must
    still return normally with no QQ dispatch left installed.  A later tick may
    still retry the install (the flag was never set).
    """

    from komari_bot.plugins.komari_roulette.maintenance import RECOVERY_JOB_ID

    await delete_roulette_config(harness.engine)
    try:
        async with lifecycle_context(
            monkeypatch,
            acquisition_error=RuntimeError("config storage unavailable (C1 test)"),
        ) as ctx:
            await invoke_hook(require_single_startup_hook(ctx))
            app = application_api()["get_roulette_application"]()
            assert app is not None
            qq = __import__(QQ_MODULE, fromlist=["get_roulette_qq_adapter"])
            assert qq.get_roulette_qq_adapter() is None

            lifecycle_module = importlib.import_module(LIFECYCLE_MODULE)
            original_install = lifecycle_module.install_roulette_qq_adapter
            failed_installs: list[Any] = []

            def failing_install(*, service: Any, runtime: Any) -> Any:
                failed_installs.append((service, runtime))
                message = "qq adapter install failed (TSK-253 test)"
                raise RuntimeError(message)

            monkeypatch.setattr(
                lifecycle_module, "install_roulette_qq_adapter", failing_install
            )
            ctx.config_getter_state["error"] = None
            job = ctx.scheduler.get_job(RECOVERY_JOB_ID)
            assert job is not None
            await job["func"]()

            assert len(failed_installs) == 1
            observation = lifecycle_symbol("get_roulette_observation")()
            assert observation is not None
            counts = dict(observation.fault_counts)
            assert counts.get("runtime_failed") == 1, counts
            assert qq.get_roulette_qq_adapter() is None

            # The failed install really did not claim the slot: a later tick
            # retries and then installs the real adapter.
            monkeypatch.setattr(
                lifecycle_module, "install_roulette_qq_adapter", original_install
            )
            await job["func"]()
            assert qq.get_roulette_qq_adapter() is not None
    finally:
        await delete_roulette_config(harness.engine)


@PG_REQUIRED
async def test_startup_install_failure_records_runtime_failed_on_the_created_app(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A startup install failure must not silently drop the classified fault.

    ``_state.app`` is not published yet while the startup installs the QQ
    runtime, so a slot-based recorder would drop the fault entirely.  The
    assembly records it on the application it really created (and cleans that
    application up) instead of losing it to a log line.
    """

    await delete_roulette_config(harness.engine)
    captured: list[Any] = []
    try:
        async with lifecycle_context(monkeypatch) as ctx:
            lifecycle_module = importlib.import_module(LIFECYCLE_MODULE)

            def failing_install(app: Any) -> None:
                captured.append(app)
                message = "qq adapter install failed at startup (TSK-253 test)"
                raise RuntimeError(message)

            monkeypatch.setattr(lifecycle_module, "_install_qq", failing_install)
            await invoke_hook(require_single_startup_hook(ctx))

            assert len(captured) == 1
            assert application_api()["get_roulette_application"]() is None
            qq = __import__(QQ_MODULE, fromlist=["get_roulette_qq_adapter"])
            assert qq.get_roulette_qq_adapter() is None
            assert ctx.scheduler.jobs == [], (
                "a startup that failed to install QQ must not register the "
                "owned jobs behind an unpublished application"
            )
            counts = dict(captured[0].runtime.get_observation().fault_counts)
            assert counts.get("runtime_failed") == 1, counts
    finally:
        await delete_roulette_config(harness.engine)


@PG_REQUIRED
async def test_shutdown_close_failure_is_recorded_on_the_owned_app(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed bounded close is classified on the app that really owned it.

    The process slot is cleared before the bounded drain, so a slot-based
    recorder drops a close failure.  The shutdown keeps the local owner, records
    ``runtime_failed`` on it and still completes the rest of the ordering (QQ
    dispatch cleared, owned jobs removed).
    """

    from komari_bot.plugins.komari_roulette.maintenance import (
        CLEANUP_JOB_ID,
        RECOVERY_JOB_ID,
    )

    await delete_roulette_config(harness.engine)
    try:
        async with lifecycle_context(monkeypatch) as ctx:
            await invoke_hook(require_single_startup_hook(ctx))
            app = application_api()["get_roulette_application"]()
            assert app is not None

            async def failing_close() -> None:
                message = "runtime close failed (TSK-253 test)"
                raise RuntimeError(message)

            monkeypatch.setattr(app.runtime, "close", failing_close)
            await invoke_hook(require_single_shutdown_hook(ctx))

            assert application_api()["get_roulette_application"]() is None
            qq = __import__(QQ_MODULE, fromlist=["get_roulette_qq_adapter"])
            assert qq.get_roulette_qq_adapter() is None
            assert ctx.scheduler.get_job(RECOVERY_JOB_ID) is None
            assert ctx.scheduler.get_job(CLEANUP_JOB_ID) is None
            counts = dict(app.runtime.get_observation().fault_counts)
            assert counts.get("runtime_failed") == 1, counts
    finally:
        await delete_roulette_config(harness.engine)


@PG_REQUIRED
async def test_recovery_entry_unexpected_error_is_unexpected_fault(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unclassified exception escaping the runtime layer keeps a healthy job.

    The entry catches it, logs the type only and projects it through
    ``note_fault(error)`` -> ``safe_fault_projection``: the live owner records
    ``unexpected_fault`` and never the exception text, so the periodic entry
    remains schedulable instead of failing silently.
    """

    from komari_bot.plugins.komari_roulette.maintenance import RECOVERY_JOB_ID

    await delete_roulette_config(harness.engine)
    try:
        async with lifecycle_context(monkeypatch) as ctx:
            await invoke_hook(require_single_startup_hook(ctx))
            app = application_api()["get_roulette_application"]()
            assert app is not None

            async def exploding_scan() -> bool:
                message = f"unclassified scan failure {LEAKY_FAULT_TOKENS[1]}"
                raise ValueError(message)

            monkeypatch.setattr(app.runtime, "run_scan_tick", exploding_scan)
            job = ctx.scheduler.get_job(RECOVERY_JOB_ID)
            assert job is not None
            await job["func"]()

            observation = lifecycle_symbol("get_roulette_observation")()
            assert observation is not None
            counts = dict(observation.fault_counts)
            assert counts.get("unexpected_fault") == 1, counts
            assert "scan_failed" not in counts, (
                "an unclassified exception must not masquerade as a classified "
                "scan failure"
            )
            rendered = json.dumps(observation.as_dict(), ensure_ascii=False)
            for token in LEAKY_FAULT_TOKENS:
                assert token not in rendered, (token, rendered)
    finally:
        await delete_roulette_config(harness.engine)


@PG_REQUIRED
async def test_cleanup_entry_unexpected_error_is_unexpected_fault(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The daily entry classifies an escaping exception as ``unexpected_fault``."""

    from komari_bot.plugins.komari_roulette.maintenance import CLEANUP_JOB_ID

    await delete_roulette_config(harness.engine)
    try:
        async with lifecycle_context(monkeypatch) as ctx:
            await invoke_hook(require_single_startup_hook(ctx))
            app = application_api()["get_roulette_application"]()
            assert app is not None

            async def exploding_cleanup() -> Any:
                message = f"unclassified cleanup failure {LEAKY_FAULT_TOKENS[2]}"
                raise KeyError(message)

            monkeypatch.setattr(app.runtime, "run_cleanup", exploding_cleanup)
            job = ctx.scheduler.get_job(CLEANUP_JOB_ID)
            assert job is not None
            await job["func"]()

            observation = lifecycle_symbol("get_roulette_observation")()
            assert observation is not None
            counts = dict(observation.fault_counts)
            assert counts.get("unexpected_fault") == 1, counts
            assert "cleanup_failed" not in counts
            rendered = json.dumps(observation.as_dict(), ensure_ascii=False)
            for token in LEAKY_FAULT_TOKENS:
                assert token not in rendered, (token, rendered)
    finally:
        await delete_roulette_config(harness.engine)


@PG_REQUIRED
async def test_real_scheduler_observes_owned_jobs_and_real_shutdown_clears_them(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real ``AsyncIOScheduler`` observes the real start/stop job contract.

    The production registration path is driven against a real paused
    ``AsyncIOScheduler`` pinned to the deployment timezone (Asia/Shanghai):
    startup must register exactly the two owned jobs with the pinned
    throttling contract (60-second recovery interval, daily 04:00 cleanup
    cron, ``coalesce=True`` / ``max_instances=1``), and shutdown must remove
    them while clearing QQ dispatch and the application; a repeated shutdown
    stays quiet.  Fire times are observed only through the public trigger
    ``get_next_fire_time`` API - never through internal cron fields.
    """

    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from apscheduler.schedulers.base import STATE_STOPPED

    from komari_bot.plugins.komari_roulette.maintenance import (
        CLEANUP_JOB_ID,
        RECOVERY_JOB_ID,
    )

    shanghai = ZoneInfo("Asia/Shanghai")
    real_scheduler = AsyncIOScheduler(timezone=shanghai)
    await delete_roulette_config(harness.engine)
    try:
        async with lifecycle_context(monkeypatch, scheduler=real_scheduler) as ctx:
            startup = require_single_startup_hook(ctx)
            shutdown = require_single_shutdown_hook(ctx)
            # Real production shape: the scheduler is already running (paused,
            # so no wall-clock firing) when startup registers the owned jobs.
            real_scheduler.start(paused=True)
            await invoke_hook(startup)

            app = application_api()["get_roulette_application"]()
            assert app is not None, "startup hook must install the application"

            recovery_job = real_scheduler.get_job(RECOVERY_JOB_ID)
            cleanup_job = real_scheduler.get_job(CLEANUP_JOB_ID)
            assert recovery_job is not None, (
                "startup must register the recovery job on the real scheduler"
            )
            assert cleanup_job is not None, (
                "startup must register the cleanup job on the real scheduler"
            )
            assert {job.id for job in real_scheduler.get_jobs()} == {
                RECOVERY_JOB_ID,
                CLEANUP_JOB_ID,
            }, "startup must register exactly the two owned jobs"

            for job in (recovery_job, cleanup_job):
                assert job.coalesce is True
                assert job.max_instances == 1

            # 60-second recovery interval: two consecutive public fire times
            # are exactly one interval apart.
            reference = datetime(2026, 1, 1, 12, 0, tzinfo=shanghai)
            first_fire = recovery_job.trigger.get_next_fire_time(None, reference)
            assert first_fire is not None
            second_fire = recovery_job.trigger.get_next_fire_time(
                first_fire, first_fire
            )
            assert second_fire is not None
            assert second_fire - first_fire == timedelta(seconds=60), (
                "the recovery job must be pinned to the 60-second interval"
            )

            # Daily cleanup: from a fixed 2026-01-01 Shanghai noon the next
            # public fire time is the next day 04:00 (never read the internal
            # cron fields).
            next_cleanup = cleanup_job.trigger.get_next_fire_time(
                None, reference
            )
            assert next_cleanup == datetime(2026, 1, 2, 4, 0, tzinfo=shanghai), (
                "the cleanup job must fire at 04:00 in the deployment timezone"
            )

            qq = __import__(QQ_MODULE, fromlist=["get_roulette_qq_adapter"])
            assert qq.get_roulette_qq_adapter() is not None

            await invoke_hook(shutdown)
            assert real_scheduler.get_jobs() == [], (
                "the real shutdown hook must remove both owned jobs"
            )
            assert qq.get_roulette_qq_adapter() is None
            assert application_api()["get_roulette_application"]() is None

            # Repeated real shutdown: no exception, still nothing left.
            await invoke_hook(shutdown)
            assert real_scheduler.get_jobs() == []
    finally:
        if real_scheduler.state != STATE_STOPPED:
            real_scheduler.shutdown(wait=False)
        await delete_roulette_config(harness.engine)


@PG_REQUIRED
async def test_stop_never_disposes_shared_orm_engine(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import patch

    from nonebot import require

    require("nonebot_plugin_orm")

    from komari_bot.db.orm_connection import get_shared_orm_engine

    shared_engine = await get_shared_orm_engine()
    assert isinstance(shared_engine, AsyncEngine)

    await delete_roulette_config(harness.engine)
    dispose_calls: list[int] = []
    original_dispose = AsyncEngine.dispose

    async def spy_dispose(
        engine_self: AsyncEngine, *args: Any, **kwargs: Any
    ) -> None:
        dispose_calls.append(id(engine_self))
        await original_dispose(engine_self, *args, **kwargs)

    try:
        async with lifecycle_context(monkeypatch) as ctx:
            startup = require_single_startup_hook(ctx)
            shutdown = require_single_shutdown_hook(ctx)
            await invoke_hook(startup)
            with patch.object(AsyncEngine, "dispose", spy_dispose):
                await invoke_hook(shutdown)
                await invoke_hook(shutdown)
        assert id(shared_engine) not in dispose_calls, (
            "shutdown must never dispose the shared nonebot-plugin-orm engine"
        )
    finally:
        await delete_roulette_config(harness.engine)


@PG_REQUIRED
async def test_stop_does_not_remove_foreign_jobs(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await delete_roulette_config(harness.engine)
    try:
        async with lifecycle_context(monkeypatch) as ctx:
            ctx.scheduler.add_job(
                lambda: None,
                "interval",
                seconds=7,
                id="foreign-other-plugin-job",
                replace_existing=True,
            )
            startup = require_single_startup_hook(ctx)
            shutdown = require_single_shutdown_hook(ctx)
            await invoke_hook(startup)
            await invoke_hook(shutdown)
            assert ctx.scheduler.get_job("foreign-other-plugin-job") is not None
    finally:
        await delete_roulette_config(harness.engine)


# ---------------------------------------------------------------------------
# Dependency acquisition / lifecycle race: fail safe, recover, no late install
# ---------------------------------------------------------------------------


@PG_REQUIRED
async def test_start_config_acquisition_failure_is_safe_and_recovers(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A config-acquisition failure must fail closed but stay recoverable.

    The startup hook must not raise the process down: it installs a safe
    failed / not-ready gate with no QQ dispatch, and the registered periodic
    recovery entry is the only thing that later turns the runtime ready and
    installs the QQ runtime (no manual re-install).  It must never claim success
    while the dependency is still down.
    """

    from komari_bot.plugins.komari_roulette.maintenance import RECOVERY_JOB_ID

    await delete_roulette_config(harness.engine)
    try:
        async with lifecycle_context(
            monkeypatch,
            acquisition_error=RuntimeError("config storage unavailable (C1 test)"),
        ) as ctx:
            startup = require_single_startup_hook(ctx)
            await invoke_hook(startup)

            qq = __import__(QQ_MODULE, fromlist=["get_roulette_qq_adapter"])
            assert qq.get_roulette_qq_adapter() is None, (
                "a failed config acquisition must never install the QQ runtime"
            )

            app = application_api()["get_roulette_application"]()
            assert app is not None, (
                "the failed gate must stay installed so the periodic entry can "
                "recover it"
            )
            assert app.runtime.get_state().status.value in {"failed", "disabled"}
            assert app.runtime.accepting is False

            job = ctx.scheduler.get_job(RECOVERY_JOB_ID)
            assert job is not None, (
                "the controlled periodic recovery entry must be registered even "
                "when config acquisition failed"
            )

            # Controlled recovery: the dependency comes back.  The real default
            # config disables business (roulette_enabled=false), so the runtime must
            # land DISABLED with recovery completed - never a fabricated READY.
            ctx.config_getter_state["error"] = None
            await job["func"]()
            disabled = app.runtime.get_state()
            assert disabled.status.value == "disabled", (
                "recovering with the real default config (roulette_enabled=false) "
                f"must be DISABLED, got {disabled.status.value}"
            )
            assert disabled.recovery_completed is True
            assert app.runtime.accepting is False
            assert qq.get_roulette_qq_adapter() is not None, (
                "recovery must install the QQ runtime once the dependency is "
                "healthy"
            )

            # A real live flip through the same registry manager (not a fake
            # port mutation) must reach READY through the periodic entry.
            manager = ctx.config_managers["komari_roulette"]
            await manager.update_field_async("roulette_enabled", value=True)
            await job["func"]()
            ready = app.runtime.get_state()
            assert ready.status.value == "ready", (
                f"an enabled live config must be READY, got {ready.status.value}"
            )
            assert ready.recovery_completed is True
            assert app.runtime.accepting is True
    finally:
        await delete_roulette_config(harness.engine)


@PG_REQUIRED
async def test_stop_while_owned_recovery_waits_on_group_lock_settles(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shutdown must settle an owned recovery callback blocked on the group lock.

    The recovery callback is a real owned task; while it waits on the group
    advisory lock a shutdown arrives.  Shutdown must not leave a blocked owner
    running indefinitely: it removes the owned jobs, clears QQ dispatch and
    leaves the queued effect un-applied (the maintenance post-lock gate observes
    the owner's stop state).  A foreign plugin job must be untouched.
    """

    from komari_bot.plugins import group_admission
    from komari_bot.plugins.komari_roulette.maintenance import (
        CLEANUP_JOB_ID,
        RECOVERY_JOB_ID,
    )
    from tests.group_admission.management_support import prepare_control_plane
    from tests.group_admission.runtime_support import (
        AdmissionStorageFake,
        stored_policy,
    )

    numeric_group = 770041
    storage = AdmissionStorageFake(
        stored_policy(1, {"mode": "blacklist", "group_ids": []})
    )
    await prepare_control_plane(monkeypatch, storage)

    await delete_roulette_config(harness.engine)
    try:
        async with lifecycle_context(monkeypatch) as ctx:
            ctx.scheduler.add_job(
                lambda: None,
                "interval",
                seconds=7,
                id="foreign-other-plugin-job",
                replace_existing=True,
            )
            startup = require_single_startup_hook(ctx)
            shutdown = require_single_shutdown_hook(ctx)
            await invoke_hook(startup)

            qq = __import__(QQ_MODULE, fromlist=["get_roulette_qq_adapter"])
            async with harness.scope("stop-lock") as current:
                # Canonical numeric mapping so the installed maintenance
                # admission can really adjudicate this group.
                await harness.binding_manager.bind_group_member(
                    app_id=current.app_id,
                    group_id=str(numeric_group),
                    group_openid=current.group_openid,
                    member_qq="7700410001",
                    member_openid=current.member_openid,
                    character_name="Seat 1",
                    bot_self_id="tsk279-test-bot",
                )
                await insert_waiting_game(
                    harness.session_factory,
                    game_id=str(uuid4()),
                    app_id=current.app_id,
                    group_openid=current.group_openid,
                    member_openid=current.member_openid,
                    # Very old deadline so this candidate is the first keyset
                    # page and the worker reliably reaches the group lock.
                    deadline_age_seconds=315_360_000,
                )
                job = ctx.scheduler.get_job(RECOVERY_JOB_ID)
                assert job is not None
                async with harness.session_factory() as blocker:
                    await blocker.begin()
                    blocker_pid = await backend_pid(blocker)
                    await hold_group_lock(blocker, current)
                    owner_task = asyncio.create_task(job["func"]())
                    try:
                        await wait_for_blocked(harness.session_factory, blocker_pid)
                        stop_task = asyncio.create_task(invoke_hook(shutdown))
                        await asyncio.sleep(0.2)
                    finally:
                        await blocker.commit()
                    async with asyncio.timeout(10):
                        await stop_task
                    with suppress(Exception):
                        await asyncio.wait_for(owner_task, timeout=10)

                async with harness.session_factory() as session:
                    lifecycle = await session.scalar(
                        text(
                            "SELECT lifecycle FROM komari_roulette_games "
                            "WHERE app_id = :app_id AND group_openid = :group_openid"
                        ),
                        {
                            "app_id": current.app_id,
                            "group_openid": current.group_openid,
                        },
                    )
                assert lifecycle == "waiting", (
                    "a recovery callback stopped while queued must not advance "
                    "the game after shutdown"
                )

            assert qq.get_roulette_qq_adapter() is None
            assert ctx.scheduler.get_job(RECOVERY_JOB_ID) is None
            assert ctx.scheduler.get_job(CLEANUP_JOB_ID) is None
            assert ctx.scheduler.get_job("foreign-other-plugin-job") is not None
    finally:
        group_admission.clear_qq_authority()
        await delete_roulette_config(harness.engine)


@PG_REQUIRED
async def test_stop_during_blocking_config_initialize_never_installs_later(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A shutdown racing a blocked startup must never let it install afterwards.

    The startup hook is suspended inside ``ConfigManager.initialize_async`` when
    shutdown runs; once the blocked initialize is released the startup must not
    register owned jobs, install the QQ runtime or leave an app behind.  This is
    the "no new tasks / no later QQ install" ordering guarantee.
    """

    from komari_bot.plugins.komari_roulette.maintenance import (
        CLEANUP_JOB_ID,
        RECOVERY_JOB_ID,
    )

    await delete_roulette_config(harness.engine)
    holder: dict[str, BlockingConfig] = {}
    constructed = asyncio.Event()

    def factory(
        plugin_name: str,
        config_schema: type[object],
        env_config_schema: type[object] | None,
    ) -> BlockingConfig:
        del plugin_name, config_schema, env_config_schema
        port = BlockingConfig(roulette_enabled=True)
        holder["port"] = port
        constructed.set()
        return port

    try:
        async with lifecycle_context(monkeypatch, manager_factory=factory) as ctx:
            startup = require_single_startup_hook(ctx)
            shutdown = require_single_shutdown_hook(ctx)
            start_task = asyncio.create_task(invoke_hook(startup))
            # The manager factory only runs once the startup task is scheduled;
            # wait for the handshake before reading the port (never a KeyError).
            async with asyncio.timeout(5):
                await constructed.wait()
            port = holder["port"]
            async with asyncio.timeout(5):
                await port.entered.wait()

            async with asyncio.timeout(10):
                await invoke_hook(shutdown)

            port.release.set()
            # Ignore the late-failure *and* a bounded cancellation: shutdown is
            # allowed to cancel the blocked startup instead of merely preventing
            # the late install.  The load-bearing assertions are below.
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(start_task, timeout=10)

            qq = __import__(QQ_MODULE, fromlist=["get_roulette_qq_adapter"])
            assert qq.get_roulette_qq_adapter() is None, (
                "a startup that lost the race with shutdown must never install "
                "the QQ runtime"
            )
            assert ctx.scheduler.get_job(RECOVERY_JOB_ID) is None
            assert ctx.scheduler.get_job(CLEANUP_JOB_ID) is None
    finally:
        await delete_roulette_config(harness.engine)


@PG_REQUIRED
async def test_stop_bounded_cancels_a_startup_blocked_in_config_initialize(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shutdown must bounded-cancel/join a startup blocked in config initialize.

    The generation guard alone only prevents a *late install*; the blocked
    startup task itself must be settled before shutdown returns.  A cancellable
    config-initialize wait is what is pinned here - the test never asks Python
    to forcibly kill a coroutine that ignores cancellation.
    """

    await delete_roulette_config(harness.engine)
    holder: dict[str, BlockingConfig] = {}
    constructed = asyncio.Event()
    start_task: asyncio.Task[None] | None = None

    def factory(
        plugin_name: str,
        config_schema: type[object],
        env_config_schema: type[object] | None,
    ) -> BlockingConfig:
        del plugin_name, config_schema, env_config_schema
        port = BlockingConfig(roulette_enabled=True)
        holder["port"] = port
        constructed.set()
        return port

    try:
        async with lifecycle_context(monkeypatch, manager_factory=factory) as ctx:
            startup = require_single_startup_hook(ctx)
            shutdown = require_single_shutdown_hook(ctx)
            start_task = asyncio.create_task(invoke_hook(startup))
            async with asyncio.timeout(5):
                await constructed.wait()
            port = holder["port"]
            async with asyncio.timeout(5):
                await port.entered.wait()

            # Shutdown returns (bounded) while the config initialize is still
            # blocked; it must not leave that startup running.
            async with asyncio.timeout(10):
                await invoke_hook(shutdown)

            assert start_task.done(), (
                "shutdown must bounded-cancel/join an in-flight startup blocked "
                "in config initialization instead of leaving it pending"
            )
            assert application_api()["get_roulette_application"]() is None
            qq = __import__(QQ_MODULE, fromlist=["get_roulette_qq_adapter"])
            assert qq.get_roulette_qq_adapter() is None
    finally:
        # Never leak the blocked task if the assertion above went red.
        blocked = holder.get("port")
        if blocked is not None:
            blocked.release.set()
        if start_task is not None:
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(start_task, timeout=10)
        await delete_roulette_config(harness.engine)


# ---------------------------------------------------------------------------
# Dependency readiness (binding / admission) + real job -> observation
# ---------------------------------------------------------------------------


async def test_character_binding_manager_is_ready_is_false_after_failed_initialize() -> None:
    """The public ``is_ready`` property must report a failed initialize as not
    ready, without reading private state."""

    from komari_bot.plugins.character_binding.manager import CharacterBindingManager

    def _unavailable_session():
        raise RuntimeError("binding storage unavailable (C1 test)")  # noqa: TRY003

    manager = CharacterBindingManager(session_factory=_unavailable_session)
    await manager.initialize()
    assert manager.is_ready is False


_DEPENDENCY_RED_CASES = ("binding", "admission")


@PG_REQUIRED
@pytest.mark.parametrize("dependency", _DEPENDENCY_RED_CASES)
async def test_start_fails_closed_when_dependency_not_ready_and_recovers(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
    dependency: str,
) -> None:
    """A not-ready binding/admission dependency must fail closed, never pass as
    an empty-scan success; the controlled periodic entry must recover it.
    """

    from komari_bot.plugins.komari_roulette.maintenance import RECOVERY_JOB_ID

    toggles = install_dependency_readiness(
        monkeypatch,
        binding_ready=dependency != "binding",
        admission_ready=dependency != "admission",
    )
    await delete_roulette_config(harness.engine)
    try:
        async with lifecycle_context(monkeypatch, ready_dependencies=False) as ctx:
            await invoke_hook(require_single_startup_hook(ctx))
            app = application_api()["get_roulette_application"]()
            assert app is not None, (
                "the fail-closed bootstrap graph must stay installed so the "
                "periodic entry can recover the dependency"
            )
            state = app.runtime.get_state()
            assert state.status.value == "failed", (
                f"a not-ready {dependency} dependency must not pass as "
                f"{state.status.value}: an empty scan is not a ready graph"
            )
            assert state.recovery_completed is False
            assert app.runtime.accepting is False
            qq = __import__(QQ_MODULE, fromlist=["get_roulette_qq_adapter"])
            assert qq.get_roulette_qq_adapter() is None, (
                "a not-ready dependency must never install QQ dispatch"
            )

            toggles.binding.ready = True
            toggles.admission.ready = True
            job = ctx.scheduler.get_job(RECOVERY_JOB_ID)
            assert job is not None
            await job["func"]()
            recovered = app.runtime.get_state()
            assert recovered.status.value in {"ready", "disabled"}, (
                "the periodic entry must recover to ready/disabled once the "
                f"dependency is healthy, got {recovered.status.value}"
            )
            assert qq.get_roulette_qq_adapter() is not None, (
                "recovery must install QQ dispatch"
            )
    finally:
        await delete_roulette_config(harness.engine)


@PG_REQUIRED
@pytest.mark.parametrize("dependency", _DEPENDENCY_RED_CASES)
async def test_scheduled_recovery_tick_fails_closed_after_dependency_loss(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
    dependency: str,
) -> None:
    """A dependency lost *after* a healthy READY must really fail closed.

    The cold-start guard is not enough: once the runtime is READY the scheduled
    recovery entry must still drive it to FAILED when the live binding/admission
    dependency goes away, instead of returning early and leaving the previous
    READY published.  Restoring the dependency must recover through the same
    entry.
    """

    from komari_bot.plugins.komari_roulette.maintenance import RECOVERY_JOB_ID

    toggles = install_dependency_readiness(
        monkeypatch,
        binding_ready=True,
        admission_ready=True,
    )
    await delete_roulette_config(harness.engine)
    try:
        async with lifecycle_context(
            monkeypatch,
            ready_dependencies=False,
        ) as ctx:
            await invoke_hook(require_single_startup_hook(ctx))
            app = application_api()["get_roulette_application"]()
            assert app is not None

            # Real live switch through the registry manager, then a real owned
            # tick: the runtime must reach a genuine READY first.
            manager = ctx.config_managers["komari_roulette"]
            await manager.update_field_async("roulette_enabled", value=True)
            job = ctx.scheduler.get_job(RECOVERY_JOB_ID)
            assert job is not None
            await job["func"]()
            assert app.runtime.get_state().status.value == "ready", (
                "the healthy start must really reach READY before the loss"
            )

            # The dependency goes not-ready *after* READY.
            if dependency == "binding":
                toggles.binding.ready = False
            else:
                toggles.admission.ready = False
            await job["func"]()
            lost = app.runtime.get_state()
            assert lost.status.value == "failed", (
                f"a live {dependency} readiness loss must not leave the runtime "
                f"READY (got {lost.status.value}); the scheduled tick must fail "
                "closed instead of returning early"
            )
            assert lost.recovery_completed is False
            assert app.runtime.accepting is False

            # Restoring the dependency recovers through the same owned entry.
            toggles.binding.ready = True
            toggles.admission.ready = True
            await job["func"]()
            recovered = app.runtime.get_state()
            assert recovered.status.value == "ready", (
                "the scheduled tick must recover to READY once the dependency "
                f"is healthy again, got {recovered.status.value}"
            )
            assert recovered.recovery_completed is True
            assert app.runtime.accepting is True
    finally:
        await delete_roulette_config(harness.engine)


@PG_REQUIRED
async def test_registered_jobs_feed_the_owner_observability_snapshot(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real registered jobs must synchronise the owner's safe observation.

    The snapshot must come from the jobs that actually ran (startup recovery +
    registered recovery/cleanup callbacks), never be fabricated at read time,
    and must never claim or resend a pending receipt.
    """

    from komari_bot.plugins.komari_roulette.maintenance import (
        CLEANUP_JOB_ID,
        RECOVERY_JOB_ID,
    )

    await delete_roulette_config(harness.engine)
    try:
        async with lifecycle_context(monkeypatch) as ctx:
            # The symbol must be resolved *after* the context reloaded the
            # lifecycle module: a symbol captured before the reload would point
            # at the previous module object (and its orphaned module state).
            get_observation = lifecycle_symbol("get_roulette_observation")
            await invoke_hook(require_single_startup_hook(ctx))
            app = application_api()["get_roulette_application"]()
            assert app is not None

            # The startup recovery tick really ran, so its safe record exists
            # before any read-time fabrication could happen.
            snapshot = get_observation()
            assert snapshot is not None, (
                "the composition root must expose a public observation snapshot"
            )
            assert snapshot.latest_scan is not None, (
                "the real startup recovery tick must synchronise latest_scan"
            )
            assert snapshot.runtime_status == app.runtime.get_state().status.value, (
                "the observation runtime status must track the live runtime"
            )

            await ctx.scheduler.get_job(RECOVERY_JOB_ID)["func"]()
            after_recovery = get_observation()
            assert (
                after_recovery.runtime_status
                == app.runtime.get_state().status.value
            )
            scan_after_recovery = after_recovery.latest_scan
            assert scan_after_recovery is not None

            await ctx.scheduler.get_job(CLEANUP_JOB_ID)["func"]()
            after_cleanup = get_observation()
            assert after_cleanup.latest_cleanup is not None, (
                "the cleanup callback must synchronise latest_cleanup"
            )
            # A different job must not rewrite the already-run scan record.
            assert after_cleanup.latest_scan == scan_after_recovery, (
                "cleanup must not replace the recorded recovery scan"
            )
            assert after_cleanup.runtime_status == after_recovery.runtime_status
    finally:
        await delete_roulette_config(harness.engine)


@PG_REQUIRED
async def test_real_owner_tick_refreshes_pending_without_claiming_or_sending(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real owned tick must sync the pending count from real storage.

    The independent observability cases already own the full read-failure
    matrix; this only pins the *assembly*: after the real registered recovery
    callback ran, the owner snapshot must expose the ground-truth pending
    count, and the pending receipts must be untouched (never claimed, never
    resent).
    """

    from komari_bot.plugins.komari_roulette.maintenance import RECOVERY_JOB_ID

    await delete_roulette_config(harness.engine)
    try:
        async with lifecycle_context(monkeypatch) as ctx:
            get_observation = lifecycle_symbol("get_roulette_observation")
            await invoke_hook(require_single_startup_hook(ctx))
            app = application_api()["get_roulette_application"]()
            assert app is not None

            async with harness.scope("owner-pending") as current:
                for index in range(2):
                    await seed_aged_receipt(
                        harness.session_factory,
                        current,
                        inbound_msg_id=f"owner-pending-{index}-{uuid4().hex}",
                        age_seconds=30,
                        state="PENDING_CONFIRMATION",
                    )

                job = ctx.scheduler.get_job(RECOVERY_JOB_ID)
                assert job is not None
                await job["func"]()

                snapshot = get_observation()
                assert snapshot is not None
                expected = await _pending_fulfillment_count(
                    harness.session_factory
                )
                assert snapshot.pending_receipts == expected, (
                    "the assembled recovery callback must refresh the owner "
                    "pending count from real storage"
                )
                assert (
                    dict(snapshot.fault_counts).get("pending_unavailable")
                    is None
                ), "a successful pending refresh must not aggregate a fault"

                states = await _scoped_fulfillment_states(
                    harness.session_factory, current
                )
                assert len(states) == 2
                assert all(
                    state == "PENDING_CONFIRMATION" for state, _ in states
                )
                assert all(
                    platform_message_id is None
                    for _, platform_message_id in states
                ), "a pending observation must never claim or resend a receipt"
    finally:
        await delete_roulette_config(harness.engine)


@PG_REQUIRED
async def test_stop_then_failed_config_initialize_never_installs_bootstrap(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A *failed* startup that lost the race with shutdown must not install.

    The healthy branch guards late installs with the generation check; the
    failure branch (which installs the fail-closed bootstrap graph and the owned
    jobs) must apply the same guard.  Otherwise a dependency that fails after
    shutdown completed resurrects an application and its scheduler jobs on a
    stopped process.
    """

    from komari_bot.plugins.komari_roulette.maintenance import (
        CLEANUP_JOB_ID,
        RECOVERY_JOB_ID,
    )

    await delete_roulette_config(harness.engine)
    holder: dict[str, BlockingFailingConfig] = {}
    constructed = asyncio.Event()

    def factory(
        plugin_name: str,
        config_schema: type[object],
        env_config_schema: type[object] | None,
    ) -> BlockingFailingConfig:
        del plugin_name, config_schema, env_config_schema
        port = BlockingFailingConfig(roulette_enabled=True)
        holder["port"] = port
        constructed.set()
        return port

    try:
        async with lifecycle_context(monkeypatch, manager_factory=factory) as ctx:
            startup = require_single_startup_hook(ctx)
            shutdown = require_single_shutdown_hook(ctx)
            start_task = asyncio.create_task(invoke_hook(startup))
            async with asyncio.timeout(5):
                await constructed.wait()
            port = holder["port"]
            async with asyncio.timeout(5):
                await port.entered.wait()

            # Shutdown wins the race: the blocked initialize has not returned.
            async with asyncio.timeout(10):
                await invoke_hook(shutdown)

            # The dependency then fails; the startup must not install anything.
            port.release.set()
            # Tolerate both the late failure and a bounded cancellation of the
            # blocked startup; the no-install assertions below are unchanged.
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(start_task, timeout=10)

            assert application_api()["get_roulette_application"]() is None, (
                "a failed startup that raced a completed shutdown must not "
                "install the fail-closed bootstrap application"
            )
            qq = __import__(QQ_MODULE, fromlist=["get_roulette_qq_adapter"])
            assert qq.get_roulette_qq_adapter() is None
            assert ctx.scheduler.get_job(RECOVERY_JOB_ID) is None, (
                "a failed startup that raced a completed shutdown must not "
                "re-register the recovery job"
            )
            assert ctx.scheduler.get_job(CLEANUP_JOB_ID) is None, (
                "a failed startup that raced a completed shutdown must not "
                "re-register the cleanup job"
            )
    finally:
        await delete_roulette_config(harness.engine)
