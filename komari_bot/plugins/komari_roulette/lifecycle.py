"""NoneBot driver / APScheduler adapter for the roulette runtime (TSK-261).

This module is deliberately thin.  It owns exactly four framework concerns:

* the process-level owner slot plus the two public entrypoints
  (:func:`start_roulette_application` / :func:`stop_roulette_application`) and
  the two read entrypoints (:func:`get_roulette_application` /
  :func:`get_roulette_observation`);
* exactly one ``driver.on_startup`` hook and one ``driver.on_shutdown`` hook;
* APScheduler registration/removal of the two *owned* jobs (a 60-second
  recovery scan and a daily 04:00 retention cron, in the scheduler's own
  deployment timezone) - foreign jobs are never touched;
* installation/clearing of the deep QQ adapter, and the live reply projector the
  assembly needs, so the runtime owner never imports the QQ lane.

Everything else - the closed reason/status sets, the observation snapshot, the
dependency-ordered assembly, the single-flight recovery tick, the scan/cleanup
drivers and the bounded-cancellation shutdown - belongs to
:class:`~.runtime.RouletteRuntime`.

Ordering guarantees pinned here:

* the shutdown generation is bumped *before* any ``await`` and the owned jobs
  are removed before QQ dispatch is cleared, so a startup that lost the race can
  never install a late graph, job or matcher;
* :meth:`RouletteRuntime.freeze` is synchronous and runs before the bounded
  drain, so an already-installed gate rejects the effect immediately instead of
  only after the maintenance drain releases the group lock;
* the shared ``nonebot_plugin_orm`` engine is never disposed.
"""

# This module deliberately keeps its operator-facing errors short.

from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from apscheduler.jobstores.base import JobLookupError
from nonebot import get_driver, logger
from nonebot_plugin_apscheduler import scheduler

from .maintenance import (
    CLEANUP_HOUR,
    CLEANUP_JOB_ID,
    CLEANUP_MINUTE,
    RECOVERY_INTERVAL_SECONDS,
    RECOVERY_JOB_ID,
)
from .qq import clear_roulette_qq_adapter, install_roulette_qq_adapter
from .qq.renderer import build_live_reply_projector
from .runtime import (
    RUNTIME_FAILED_REASON,
    RouletteApplication,
    RouletteApplicationState,
    RouletteObservation,
    RouletteRuntime,
    RouletteStartupAbortedError,
    bounded_cancel_tasks,
)

if TYPE_CHECKING:
    from nonebot.internal.driver import Driver

#: Bounded wait for a shutdown to settle the startup hook's own task(s).
STARTUP_CANCEL_TIMEOUT_SECONDS = 1.0


# ---------------------------------------------------------------------------
# Process-local lifecycle state (single instance per process, PluginState style)
# ---------------------------------------------------------------------------


class _LifecycleState:
    """Mutable process-local lifecycle slots (avoids ``global`` rebinding).

    The slots belong to this module: the framework adapter is the single owner of
    the process slot, so a reload must rebuild them together with the hooks
    rather than keep an orphaned application alive across module identities.
    """

    __slots__ = ("app", "generation", "qq_installed", "startup_tasks")

    def __init__(self) -> None:
        self.app: RouletteApplication | None = None
        self.qq_installed = False
        #: Bumped by every shutdown so a racing startup can detect the race.
        self.generation = 0
        #: The startup hook's own in-flight task(s); shutdown settles them.
        self.startup_tasks: set[asyncio.Task[Any]] = set()


_state = _LifecycleState()
#: Single-flights the assembly; also serializes a restart.
_start_lock = asyncio.Lock()
#: Serializes shutdown / repeated shutdown without ever touching ``_start_lock``
#: (a shutdown racing a blocked startup must not deadlock behind it).
_stop_lock = asyncio.Lock()


def _take_startup_tasks() -> set[asyncio.Task[Any]]:
    """Drain the startup-task registry, keeping only solvable tasks.

    The caller's own task and already-settled tasks are dropped, and the registry
    is cleared so a repeated shutdown sees the same empty set.
    """

    current = asyncio.current_task()
    tasks = {
        task for task in _state.startup_tasks if task is not current and not task.done()
    }
    _state.startup_tasks.clear()
    return tasks


def get_roulette_application() -> RouletteApplication | None:
    """Return the installed application, or ``None`` when it is not live."""

    return _state.app


def get_roulette_observation() -> RouletteObservation | None:
    """Return the owner's accumulated safe observation, or ``None`` if unowned.

    The runtime is the source of truth for its own lifecycle and counters, so the
    snapshot is read straight off the owner: nothing here fabricates counts at
    read time and there is no process-global state holder to keep in sync.
    """

    app = _state.app
    if app is None:
        return None
    return app.runtime.get_observation()


# ---------------------------------------------------------------------------
# Installed QQ adapter
# ---------------------------------------------------------------------------


def _install_qq(app: RouletteApplication) -> None:
    """Install the deep QQ adapter around the real service and runtime owner.

    Both authority checks (the pure-local switch/stop predicate and the
    per-effect business recheck) live on the runtime owner, so the composition
    root wires exactly two collaborators and owns no gate closure of its own.

    The installed flag is claimed *here*, by the one place that really installs
    the adapter: a failed install must never look installed, otherwise the
    periodic entry would stop retrying it.
    """

    install_roulette_qq_adapter(service=app.service, runtime=app.runtime)
    _state.qq_installed = True


# ---------------------------------------------------------------------------
# Owned scheduler jobs
# ---------------------------------------------------------------------------


async def _recovery_entry() -> None:
    """Owned 60-second scan entry: drive the owner, then maybe install QQ.

    The runtime re-acquires a missing dependency and revokes business authority
    when it is still down; the QQ dispatch runtime is only installed once that
    barrier is genuinely ready *and* the generation still matches, so a shutdown
    that completed during the scan can never be followed by a late install.

    The owner slot is live here, so both an exception escaping the runtime layer
    and a failing install are recorded on that owner instead of being dropped or
    raised into APScheduler: ``note_fault(error)`` classifies an unexpected
    exception, and a refused install is the classified ``runtime_failed``.
    """

    app = _state.app
    if app is None:
        return
    generation = _state.generation
    try:
        ready = await app.runtime.run_scan_tick()
    except asyncio.CancelledError:
        raise
    except Exception as error:
        logger.warning(
            "[Roulette] 周期扫描出现未分类异常，故障已记录: error_type={}",
            type(error).__name__,
        )
        app.runtime.note_fault(error)
        return
    if not ready:
        return
    if _state.app is not app or _state.generation != generation:
        return
    if _state.qq_installed:
        return
    try:
        _install_qq(app)
    except asyncio.CancelledError:
        raise
    except Exception as error:
        logger.warning(
            "[Roulette] QQ 适配器安装失败，故障已记录: error_type={}",
            type(error).__name__,
        )
        app.runtime.note_fault(RUNTIME_FAILED_REASON)


async def _cleanup_entry() -> None:
    """Owned daily 04:00 retention entry: drain the backlog in bounded pages.

    An exception that still escapes the runtime layer is projected onto the live
    owner as ``unexpected_fault`` instead of escaping into APScheduler.
    """

    app = _state.app
    if app is None:
        return
    try:
        await app.runtime.run_cleanup()
    except asyncio.CancelledError:
        raise
    except Exception as error:
        logger.warning(
            "[Roulette] 周期保留清理出现未分类异常，故障已记录: error_type={}",
            type(error).__name__,
        )
        app.runtime.note_fault(error)


def _register_owned_jobs() -> None:
    """Register exactly the two owned jobs (``replace_existing`` is idempotent)."""

    scheduler.add_job(
        _recovery_entry,
        trigger="interval",
        seconds=RECOVERY_INTERVAL_SECONDS,
        id=RECOVERY_JOB_ID,
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    scheduler.add_job(
        _cleanup_entry,
        trigger="cron",
        hour=CLEANUP_HOUR,
        minute=CLEANUP_MINUTE,
        id=CLEANUP_JOB_ID,
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )


def _remove_owned_jobs(app: RouletteApplication | None) -> None:
    """Remove only the two owned jobs, tolerating an already-absent job.

    Deliberately uses ``remove_job`` (never ``get_job``) so any scheduler
    exposing only the APScheduler removal surface keeps working, and repeated /
    foreign-scheduler shutdowns stay idempotent.  Any other removal failure is a
    real runtime fault and is aggregated as ``runtime_failed`` on the
    application that owned the jobs (the process slot may already be cleared).
    """

    for job_id in (RECOVERY_JOB_ID, CLEANUP_JOB_ID):
        try:
            scheduler.remove_job(job_id)
        except JobLookupError:
            continue
        except Exception as error:
            logger.warning(
                "[Roulette] 注销自有周期任务失败: error_type={}",
                type(error).__name__,
            )
            if app is not None:
                app.runtime.note_fault(RUNTIME_FAILED_REASON)


# ---------------------------------------------------------------------------
# Start / stop
# ---------------------------------------------------------------------------


async def start_roulette_application() -> RouletteApplication:
    """Assemble and install the roulette application (single-flight).

    The assembly itself (dependency order, fail-closed variants, first recovery
    tick) is the runtime owner's; this adapter only installs what the resulting
    state allows: a fully started graph installs QQ dispatch and registers the
    owned jobs, while a bootstrap/degraded graph registers the owned jobs only so
    the periodic scan can recover the dependency.  The caller's task is
    registered so a shutdown that races this startup can settle it instead of
    leaving it pending.
    """

    task = asyncio.current_task()
    if task is not None:
        _state.startup_tasks.add(task)
    try:
        return await _start_application()
    finally:
        if task is not None:
            _state.startup_tasks.discard(task)


async def _start_application() -> RouletteApplication:
    """The single-flighted install body (see :func:`start_roulette_application`)."""

    async with _start_lock:
        if _state.app is not None:
            return _state.app
        generation = _state.generation
        app = await RouletteRuntime.create(
            still_current=lambda: generation == _state.generation,
            live_reply_projector_factory=build_live_reply_projector,
        )
        if generation != _state.generation:
            with suppress(Exception):
                await app.runtime.close()
            raise RouletteStartupAbortedError
        try:
            if app.state is RouletteApplicationState.STARTED:
                _install_qq(app)
            _register_owned_jobs()
        except asyncio.CancelledError:
            raise
        except Exception:
            # The process slot is not published yet, so the classified fault is
            # recorded on the application this assembly really created - a
            # slot-based recorder would drop it entirely - and that graph is
            # cleaned up (dispatch cancelled first) before the failure reaches
            # the startup hook.
            app.runtime.note_fault(RUNTIME_FAILED_REASON)
            _state.qq_installed = False
            with suppress(Exception):
                clear_roulette_qq_adapter()
            with suppress(Exception):
                await app.runtime.close()
            raise
        _state.app = app
        return app


async def stop_roulette_application() -> None:
    """Tear the application down in dependency order (idempotent).

    The generation bump happens first and *before* any wait, so a startup blocked
    on the config dependency can never install a late graph.  The owned jobs are
    removed, then QQ dispatch is cleared, then the runtime freezes local
    authority synchronously and bounded-drains its own work (maintenance rounds,
    then the in-flight tick).  The startup hook's own task(s) are
    bounded-cancelled/joined last.  The shared ORM engine is never disposed, and
    repeated shutdowns share the same idempotent path.

    Every step that can fail (job removal, the bounded close, the startup-task
    settlement) records ``runtime_failed`` on the application that really owned
    it: the process slot is cleared *before* the drain, so nothing may depend on
    that slot to classify a shutdown failure.
    """

    async with _stop_lock:
        _state.generation += 1
        app = _state.app
        _state.qq_installed = False
        _remove_owned_jobs(app)
        clear_roulette_qq_adapter()
        _state.app = None
        # Drain the startup registry *before* any wait: a blocked startup must be
        # settled by this shutdown, and clearing it here keeps a repeated stop
        # idempotent (it observes the same, already-empty, registry).
        startup_tasks = _take_startup_tasks()
        if app is not None:
            # Revoke local authority *synchronously* before any bounded wait: an
            # already-installed gate must reject immediately, not only after the
            # maintenance drain releases the group lock.  The runtime itself flips
            # the maintenance stop flag before bounding the in-flight rounds.
            app.runtime.freeze()
            try:
                await app.runtime.close()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logger.warning(
                    "[Roulette] 运行时关闭失败，故障已记录: error_type={}",
                    type(error).__name__,
                )
                app.runtime.note_fault(RUNTIME_FAILED_REASON)
        # Settle the startup hook's own task(s) last: the generation guard already
        # blocks a late install, and this bound guarantees shutdown does not
        # return while that task is still pending (never awaiting self).
        try:
            await bounded_cancel_tasks(
                startup_tasks, budget_seconds=STARTUP_CANCEL_TIMEOUT_SECONDS
            )
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.warning(
                "[Roulette] 启动任务收束失败，故障已记录: error_type={}",
                type(error).__name__,
            )
            if app is not None:
                app.runtime.note_fault(RUNTIME_FAILED_REASON)


async def _startup() -> None:
    """Driver startup hook: assemble the application; never crash the process."""

    try:
        await start_roulette_application()
    except RouletteStartupAbortedError:
        logger.warning("[Roulette] 启动流程已中止：shutdown 先到达")
    except Exception as error:
        logger.error(
            "[Roulette] 生命周期启动失败，故障关闭: error_type={}",
            type(error).__name__,
        )


async def _shutdown() -> None:
    """Driver shutdown hook: tear down; never crash the process."""

    try:
        await stop_roulette_application()
    except Exception as error:
        logger.error(
            "[Roulette] 生命周期关闭失败: error_type={}",
            type(error).__name__,
        )


def _install_lifecycle(driver: Driver) -> None:
    """Register exactly one startup + one shutdown hook (private, once)."""

    driver.on_startup(_startup)
    driver.on_shutdown(_shutdown)


try:
    _driver: Driver | None = get_driver()
except ValueError:
    # Test / tooling import before ``nonebot.init()``: skip the driver assembly.
    # The supported production path initializes the driver before loading plugins.
    _driver = None

if _driver is not None:
    _install_lifecycle(_driver)


__all__ = [
    "RouletteApplication",
    "get_roulette_application",
    "get_roulette_observation",
    "start_roulette_application",
    "stop_roulette_application",
]
