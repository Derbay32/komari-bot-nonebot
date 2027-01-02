"""Consolidated roulette runtime owner (TSK-261).

One deep module owns everything the roulette background side needs:

* the **closed** status / reason / fault-code sets, so a foreign string can
  never drift into an operator-facing projection;
* the **assembly** of the real graph in dependency order (shared ORM read ->
  config acquisition + ``initialize_async`` -> binding/admission readiness ->
  command service + maintenance worker -> first recovery tick), including the
  fail-closed bootstrap / degraded variants the periodic scan recovers;
* the **single-flight recovery tick** that drives
  :meth:`RouletteMaintenance.advance_due` directly (no adapter layer);
* the periodic **scan** and **retention cleanup** drivers, which record the
  safe counters and refresh the read-only pending count;
* the **single bounded-cancellation** shutdown mechanism reused for the
  in-flight tick and the maintenance rounds (and, from the framework adapter,
  the startup task);
* the **observation snapshot** computed from this owner's own live state,
  counters and results - there is no process-global state holder.

Design rules pinned here:

* every failure site is classified into exactly one member of
  :data:`FAULT_REASON_CODES`; an unclassified exception collapses to
  ``unexpected_fault`` through :func:`safe_fault_projection`;
* a fault is aggregated **per fixed reason**, so a multi-line malicious
  exception collapses into one record; only ``type(error).__name__`` may appear
  in a log line and never the message, ``repr``, traceback, group/member ids or
  any other dynamic identifier;
* the maintenance worker's retention pass is ``TECHNICAL_CLEANUP``: it takes the
  group scope lock and performs **no** group-admission recheck;
* the shared ``nonebot_plugin_orm`` engine is owned by that plugin and is never
  disposed here.
"""

# This module deliberately keeps its operator-facing errors short.

from __future__ import annotations

import asyncio
import random
from contextlib import suppress
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any, ClassVar, Protocol

from nonebot import logger
from sqlalchemy import text

from komari_bot.plugins import character_binding, group_admission
from komari_bot.plugins.character_binding import BindingTransaction
from komari_bot.plugins.group_admission import AdmissionIntent, AdmissionQualification

from . import maintenance as maintenance_module
from .command_service import RouletteCommandService
from .config_schema import DynamicConfigSchema
from .copy_pool import compile_copy_pool
from .maintenance import RecoveryTickResult, RouletteMaintenance

if TYPE_CHECKING:
    from collections.abc import (
        Callable,
        Iterable,
        Mapping,
        Sequence,
    )

    from komari_bot.plugins.config_manager import ConfigManager
    from komari_bot.plugins.group_admission import QQAdmissionToken

    from .command_service import (
        ReplyProjection,
        ReplyProjectionContext,
        SessionFactory,
    )
    from .copy_pool import CopyPoolSnapshot, CopyRandomSource
    from .domain import ItemType
    from .maintenance import CleanupResult

# ---------------------------------------------------------------------------
# Closed sets: the single authority for every operator-facing code
# ---------------------------------------------------------------------------

#: The three lifecycle statuses the runtime can publish.
RUNTIME_STATUS_VALUES: frozenset[str] = frozenset({"ready", "disabled", "failed"})

#: Legal runtime lifecycle reason codes.
RUNTIME_REASON_CODES: frozenset[str] = frozenset(
    {
        "config_unavailable",
        "admission_unavailable",
        "storage_unavailable",
        "recovery_failed",
        "plugin_disabled",
        "policy_restricted",
        "policy_admitted",
        "not_ready",
    }
)

#: Legal observation fault reason codes (TSK-261 wires every one of them into a
#: real production failure site).
FAULT_REASON_CODES: frozenset[str] = frozenset(
    {
        "storage_unavailable",
        "recovery_failed",
        "scan_failed",
        "cleanup_failed",
        "pending_unavailable",
        "config_unavailable",
        "admission_unavailable",
        "runtime_failed",
        "unexpected_fault",
    }
)

#: The one shared closed set both the runtime reasons and the fault reasons map
#: into; a second drifting definition is exactly what TSK-279 F4 forbids.
OBSERVATION_REASON_CODES: frozenset[str] = RUNTIME_REASON_CODES | FAULT_REASON_CODES

#: Fixed member an unrecognized runtime reason is normalized to.
UNKNOWN_RUNTIME_REASON = "not_ready"

#: Fixed member an unrecognized fault is normalized to.
UNEXPECTED_FAULT_REASON = "unexpected_fault"

#: Fixed member a failed pending read is aggregated under.  It must never fall
#: back to the generic ``RuntimeError -> recovery_failed`` mapping.
PENDING_UNAVAILABLE = "pending_unavailable"

#: Process-wide recovery tick failures map to one fixed reason.
RECOVERY_FAILED_REASON = "recovery_failed"
CONFIG_UNAVAILABLE_REASON = "config_unavailable"
STORAGE_UNAVAILABLE_REASON = "storage_unavailable"
ADMISSION_UNAVAILABLE_REASON = "admission_unavailable"
NOT_READY_REASON = "not_ready"
PLUGIN_DISABLED_REASON = "plugin_disabled"
SCAN_FAILED_REASON = "scan_failed"
CLEANUP_FAILED_REASON = "cleanup_failed"
RUNTIME_FAILED_REASON = "runtime_failed"

#: Bounded wait for an in-flight recovery tick to honour a cancellation.
CLOSE_CANCEL_TIMEOUT_SECONDS = 1.0

#: Exact exception type names mapped to a fixed reason.  Matching is by class
#: name (not by rendered message), so no exception body can influence the code.
_KNOWN_FAULT_REASONS: dict[str, str] = {
    "StorageUnavailableError": STORAGE_UNAVAILABLE_REASON,
    "DBAPIError": STORAGE_UNAVAILABLE_REASON,
    "SQLAlchemyError": STORAGE_UNAVAILABLE_REASON,
    "ConnectionError": STORAGE_UNAVAILABLE_REASON,
    "OSError": STORAGE_UNAVAILABLE_REASON,
    "TimeoutError": STORAGE_UNAVAILABLE_REASON,
    "RevisionConflictError": RECOVERY_FAILED_REASON,
    "TerminalProjectionRejectedError": RECOVERY_FAILED_REASON,
    "AggregateCorruptError": RECOVERY_FAILED_REASON,
    "RuntimeError": RECOVERY_FAILED_REASON,
}

#: Receipts still awaiting a platform confirmation; a read-only ground truth.
_PENDING_RECEIPTS_SQL = (
    "SELECT count(*) FROM komari_roulette_fulfillments "
    "WHERE state IN ('NOT_STARTED', 'PENDING_CONFIRMATION')"
)


class PendingRefreshUnavailableError(RuntimeError):
    """The pending count has no session factory to be read from."""


class RouletteRuntimeStatus(StrEnum):
    """Published lifecycle status."""

    READY = "ready"
    DISABLED = "disabled"
    FAILED = "failed"


class RouletteApplicationState(StrEnum):
    """How far the assembly of one process really got."""

    #: Fully assembled; the first recovery tick ran and the QQ runtime may be
    #: installed and the owned jobs registered.
    STARTED = "started"
    #: Real config, but a binding/admission dependency was not ready: no first
    #: tick, no business authority, no QQ dispatch.
    DEGRADED = "degraded"
    #: The config dependency itself was unavailable: every read fails closed
    #: until the periodic scan acquires it.
    BOOTSTRAP = "bootstrap"


class RouletteStartupAbortedError(RuntimeError):
    """A shutdown raced the in-flight assembly; nothing may be installed."""


@dataclass(frozen=True, slots=True)
class RouletteRuntimeState:
    """Immutable projection of the runtime lifecycle."""

    status: RouletteRuntimeStatus
    reason_code: str | None
    recovery_completed: bool
    roulette_enabled: bool


@dataclass(frozen=True, slots=True)
class RouletteObservation:
    """Fixed-key, low-cardinality snapshot of the roulette workers.

    ``pending_receipts`` is ``None`` (not ``0``) while the count is unknown, so
    a failed pending query can never masquerade as "nothing is waiting".
    """

    #: Fixed key set; ``as_dict()`` yields exactly these keys one for one.
    FIELDS: ClassVar[frozenset[str]] = frozenset(
        {
            "runtime_status",
            "runtime_reason",
            "latest_scan",
            "latest_cleanup",
            "pending_receipts",
            "fault_counts",
        }
    )

    runtime_status: str | None = None
    runtime_reason: str | None = None
    latest_scan: dict[str, int] | None = None
    latest_cleanup: dict[str, int | bool] | None = None
    pending_receipts: int | None = None
    fault_counts: tuple[tuple[str, int], ...] = ()

    def as_dict(self) -> dict[str, object]:
        """Return the snapshot as a JSON-safe dict with a fixed key set.

        Nested counter dicts are copied so mutating the returned projection can
        never rewrite the snapshot's own state.  Tuple counters
        (``fault_counts``) are rendered as JSON arrays so the REST status body
        is byte-identical to a round-tripped JSON payload instead of ``tuple``
        vs ``list``.
        """

        projected: dict[str, object] = {}
        for name in sorted(self.FIELDS):
            value = getattr(self, name)
            if isinstance(value, dict):
                projected[name] = dict(value)
            elif isinstance(value, tuple):
                projected[name] = [
                    list(item) if isinstance(item, tuple) else item for item in value
                ]
            else:
                projected[name] = value
        return projected


@dataclass(frozen=True, slots=True)
class RouletteApplication:
    """The assembled roulette graph plus how far assembly really got.

    ``config_manager`` is the real ``ConfigManager`` from the config_manager
    top-level registry on the healthy path; on the fail-closed bootstrap path it
    is the narrow lazy port that delegates to that same registry, so the
    runtime/service still read genuine configuration.
    """

    runtime: RouletteRuntime
    service: RouletteCommandService
    maintenance: RouletteMaintenance
    config_manager: ConfigManager | _DeferredConfigResource
    state: RouletteApplicationState


# ---------------------------------------------------------------------------
# Safe projections
# ---------------------------------------------------------------------------


def _normalize_runtime_status(status: object) -> str | None:
    """Reduce a published status to a fixed lifecycle value (or ``None``)."""

    if status is None:
        return None
    code = str(getattr(status, "value", status))
    return code if code in RUNTIME_STATUS_VALUES else None


def _normalize_runtime_reason(reason: object) -> str | None:
    """Normalize a published reason into the shared closed set.

    A foreign or identity-bearing reason is never copied through: it collapses
    to :data:`UNKNOWN_RUNTIME_REASON`, which is itself a member of the shared
    closed set.
    """

    if reason is None:
        return None
    code = str(getattr(reason, "value", reason))
    if code in OBSERVATION_REASON_CODES:
        return code
    return UNKNOWN_RUNTIME_REASON


def safe_fault_projection(error: BaseException) -> dict[str, str]:
    """Project a fault onto fixed ``error_type`` / ``reason_code`` strings only.

    The exception's message, arguments, notes and chained causes are never
    rendered: only the type name is used, and even that is reduced to the plain
    class name so a crafted message cannot smuggle identity, bodies, secrets,
    hidden chambers or future rewards into the observation.
    """

    error_type = type(error).__name__ or UNEXPECTED_FAULT_REASON
    reason_code = _KNOWN_FAULT_REASONS.get(error_type, UNEXPECTED_FAULT_REASON)
    return {"error_type": error_type, "reason_code": reason_code}


def _safe_count(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(value, 0)


def _snapshot_roulette_enabled(snapshot: object) -> bool | None:
    """Return the snapshot's ``roulette_enabled`` only when it is a real ``bool``.

    A missing field, ``None`` or any other shape (e.g. the string ``"false"``)
    is *not* coerced; it means the config cannot be trusted and the caller must
    fail closed.
    """

    value = getattr(snapshot, "roulette_enabled", None)
    if not isinstance(value, bool):
        return None
    return value


def _validated_failure_count(result: object) -> int | None:
    """Return ``result.failed`` only for a contract-valid recovery tick.

    The worker must yield the real :class:`RecoveryTickResult`; a foreign object
    (``object`` / ``SimpleNamespace`` / text) and a missing / ``None`` / text /
    negative / bool ``failed`` are never coerced to ``0`` and must not be read
    as a clean recovery.
    """

    if not isinstance(result, RecoveryTickResult):
        return None
    failed = result.failed
    if isinstance(failed, bool) or not isinstance(failed, int) or failed < 0:
        return None
    return failed


def _retrieve_background_error(task: asyncio.Task[Any]) -> None:
    """Mark a fire-and-forget task's exception as retrieved.

    The in-flight tick and the shared close task are not awaited by their
    creator in every path; without this the event loop would log "Task
    exception was never retrieved" while the state transition (if any) was
    already recorded.
    """

    with suppress(asyncio.CancelledError, Exception):
        task.exception()


async def bounded_cancel_tasks(
    tasks: Iterable[asyncio.Task[Any]],
    *,
    budget_seconds: float,
) -> None:
    """Wait for the given tasks, then cancel and bounded-wait again.

    This is the *single* bounded-cancellation mechanism: the in-flight recovery
    tick, the maintenance rounds and (from the framework adapter) the startup
    task all settle through it.  ``asyncio.wait`` (never ``asyncio.timeout``
    around ``await task``) keeps the bound authoritative even when a dependency
    swallows ``CancelledError``.  The caller's own task is never awaited or
    cancelled, and each timeout budget stays the caller's own constant.
    """

    current = asyncio.current_task()
    pending = {task for task in tasks if task is not current and not task.done()}
    if not pending:
        return
    with suppress(asyncio.CancelledError, Exception):
        _done, pending = await asyncio.wait(pending, timeout=budget_seconds)
    pending = {task for task in pending if not task.done()}
    if not pending:
        return
    for task in pending:
        task.cancel()
    with suppress(asyncio.CancelledError, Exception):
        await asyncio.wait(pending, timeout=budget_seconds)


# ---------------------------------------------------------------------------
# Process-level dependency adapters (resolved at call time, never at import)
# ---------------------------------------------------------------------------


class _DeferredConfigResource:
    """Deferred roulette config resource for the fail-closed bootstrap path.

    Every read fails closed until the periodic scan acquires the real manager; a
    successful acquisition is cached and later reads delegate to the real
    manager, so the runtime's live ``roulette_enabled`` read stays authoritative
    (this port never fabricates a switch value).
    """

    __slots__ = ("_lock", "_manager")

    def __init__(self) -> None:
        self._manager: ConfigManager | None = None
        self._lock = asyncio.Lock()

    async def initialize_async(self) -> object:
        """Acquire (once) and initialize the real config resource."""

        manager = self._manager
        if manager is None:
            async with self._lock:
                if self._manager is None:
                    self._manager = acquire_roulette_config_manager()
                manager = self._manager
        return await manager.initialize_async()

    def get(self) -> object:
        """Fail closed until the dependency has really been acquired."""

        manager = self._manager
        if manager is None:
            message = "komari_roulette 配置依赖尚未就绪"
            raise RuntimeError(message)
        return manager.get()

    async def get_async(self) -> object:
        """Fail closed until the dependency has really been acquired."""

        manager = self._manager
        if manager is None:
            message = "komari_roulette 配置依赖尚未就绪"
            raise RuntimeError(message)
        return await manager.get_async()


def acquire_roulette_config_manager() -> ConfigManager:
    """Obtain the roulette config resource from the top-level registry.

    Never constructs ``ConfigManager`` directly (ADR-0006 boundary): the
    registry is the single owner of the config resource.
    """

    from komari_bot.plugins import config_manager as config_manager_plugin

    return config_manager_plugin.get_config_manager(
        "komari_roulette", DynamicConfigSchema
    )


def shared_session_factory() -> SessionFactory:
    """Resolve the shared ORM session factory at call time.

    ``nonebot_plugin_orm`` must not be imported at module import: its plugin
    entry reads the driver / plugin config, which raises before ``nonebot.init``.
    """

    from nonebot_plugin_orm import get_session

    return get_session


async def _orm_reachable() -> bool:
    """Execute one real read on the shared ORM so "importable" is not readiness."""

    try:
        async with shared_session_factory()() as session:
            value = await session.scalar(text("SELECT 1"))
    except asyncio.CancelledError:
        raise
    except Exception:
        return False
    return value == 1


async def _check_dependencies() -> str | None:
    """Classify the real dependency barrier into one fixed failure reason.

    ``character_binding`` / ``group_admission`` are resolved as *module*
    attributes at call time (never bound at import), so the live public
    ``is_ready`` seams are observed.  A shared-ORM outage keeps its own
    ``storage_unavailable`` code instead of collapsing into the generic
    readiness boolean: on a started/degraded runtime a mid-run ORM outage must
    never be reported as ``admission_unavailable``.  ``None`` means every
    dependency really is ready; any failure is fail-closed.
    """

    if not await _orm_reachable():
        return STORAGE_UNAVAILABLE_REASON
    try:
        binding = character_binding.get_binding_manager()
        if not bool(getattr(binding, "is_ready", False)):
            return ADMISSION_UNAVAILABLE_REASON
    except asyncio.CancelledError:
        raise
    except Exception:
        return ADMISSION_UNAVAILABLE_REASON
    try:
        state = group_admission.get_runtime_state()
        if not bool(getattr(state, "is_ready", False)):
            return ADMISSION_UNAVAILABLE_REASON
    except asyncio.CancelledError:
        raise
    except Exception:
        return ADMISSION_UNAVAILABLE_REASON
    return None


def _dynamic_config(
    config_port: ConfigManager | _DeferredConfigResource,
) -> DynamicConfigSchema:
    """Read the current validated snapshot, failing closed on any other shape."""

    snapshot = config_port.get()
    if not isinstance(snapshot, DynamicConfigSchema):
        message = "komari_roulette 配置快照不可用"
        raise TypeError(message)
    return snapshot


def _snapshot_provider(
    config_port: ConfigManager | _DeferredConfigResource,
) -> CopyPoolSnapshot:
    """Compile the *live* copy pool snapshot on every projection."""

    config = _dynamic_config(config_port)
    return compile_copy_pool(config.action_copy_pool, config.final_copy_pool)


def _item_weights_provider(
    config_port: ConfigManager | _DeferredConfigResource,
) -> Mapping[ItemType, int]:
    """Read the *live* item weights (frozen by the domain on ``waiting -> active``)."""

    return _dynamic_config(config_port).item_weights()


class _CopyPoolRandom:
    """Isolated random source for copy-pool choices.

    Copy randomness must never consume (or be consumed by) the domain random
    source, so the projector owns its own ``random.Random`` instance.
    """

    __slots__ = ("_random",)

    def __init__(self) -> None:
        self._random = random.Random()

    def choice(self, options: Sequence[str]) -> str:
        return self._random.choice(options)


async def _canonical_group_admission(app_id: str, group_openid: str) -> bool:
    """Resolve the canonical numeric group, then consult the real admission.

    Maintenance never gates on the business ``roulette_enabled`` switch: it must
    keep advancing while business is disabled.  An unresolvable / malformed
    canonical group fails closed.
    """

    numeric_group = await _resolve_canonical_group(app_id, group_openid)
    if numeric_group is None:
        return False
    outcome = group_admission.adjudicate(
        [numeric_group], intent=AdmissionIntent.BUSINESS
    )
    return outcome.qualification is AdmissionQualification.BUSINESS


async def _resolve_canonical_group(app_id: str, group_openid: str) -> int | None:
    """Read the canonical numeric group from the real binding transaction."""

    async with shared_session_factory()() as session:
        group = await BindingTransaction(session).resolve_group(
            app_id=app_id,
            group_openid=group_openid,
            lock=False,
        )
    if group is None:
        return None
    try:
        value = int(group.group_id)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


class _MaintenanceAdmission:
    """The maintenance worker's admission gate, attribute-fault aware.

    It resolves the canonical numeric group and consults the real admission; an
    unreadable admission dependency is fail-closed *and* recorded, so the owner
    snapshot shows ``admission_unavailable`` instead of a silent skip.  The
    owning runtime is late-bound because the worker and its owner reference each
    other in a single construction step.
    """

    __slots__ = ("_owner",)

    def __init__(self) -> None:
        self._owner: RouletteRuntime | None = None

    def bind(self, owner: RouletteRuntime) -> None:
        self._owner = owner

    async def __call__(self, app_id: str, group_openid: str) -> bool:
        try:
            return await _canonical_group_admission(app_id, group_openid)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            owner = self._owner
            if owner is not None:
                owner.note_fault(ADMISSION_UNAVAILABLE_REASON)
            logger.warning(
                "[Roulette] 维护扫描的群准入不可用，故障关闭: error_type={}",
                type(error).__name__,
            )
            return False


def _always_current() -> bool:
    """Default assembly guard: no shutdown has raced this assembly."""

    return True


def _abort_if_stale(still_current: Callable[[], bool]) -> None:
    if not still_current():
        raise RouletteStartupAbortedError


# ---------------------------------------------------------------------------
# The runtime owner
# ---------------------------------------------------------------------------


class LiveReplyProjectorFactory(Protocol):
    """Composition seam for one receipt body projection.

    The runtime owner drives the lifecycle, the workers and the observation, but
    it never imports the QQ presentation lane: the composition root supplies how
    a live copy snapshot becomes a rendered receipt body, so this module stays
    free of platform, Markdown and keyboard knowledge.
    """

    def __call__(
        self,
        *,
        snapshot_provider: Callable[[], CopyPoolSnapshot],
        random_source: CopyRandomSource,
    ) -> Callable[[ReplyProjectionContext], ReplyProjection]: ...


class RouletteRuntime:
    """Own the roulette lifecycle, workers, health counters and observation.

    The interface stays deliberately small: :meth:`create`/:meth:`start` own the
    assembly, :meth:`accepting` / :meth:`get_state` / :meth:`get_observation`
    are the read side, :meth:`run_scan_tick` / :meth:`run_cleanup` are the only
    worker drivers, and :meth:`close` is the bounded shutdown.
    """

    def __init__(
        self,
        *,
        config_manager: ConfigManager | _DeferredConfigResource,
        maintenance: RouletteMaintenance,
        session_factory: SessionFactory | None,
    ) -> None:
        self._config_manager = config_manager
        self._maintenance = maintenance
        self._session_factory = session_factory
        self._status = RouletteRuntimeStatus.FAILED
        self._reason_code: str | None = NOT_READY_REASON
        self._recovery_completed = False
        self._roulette_enabled = False
        self._closed = False
        self._start_done = False
        self._tick_task: asyncio.Task[Any] | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._start_lock = asyncio.Lock()
        self._close_lock = asyncio.Lock()
        # --- observation state (owned here; there is no process-global holder)
        self._pending_receipts: int | None = None
        self._latest_scan: dict[str, int] | None = None
        self._latest_cleanup: dict[str, int | bool] | None = None
        self._fault_counts: dict[str, int] = {}

    # ------------------------------------------------------------------
    # Assembly
    # ------------------------------------------------------------------

    @classmethod
    async def create(
        cls,
        *,
        live_reply_projector_factory: LiveReplyProjectorFactory,
        still_current: Callable[[], bool] = _always_current,
    ) -> RouletteApplication:
        """Assemble the real graph in dependency order.

        The barrier is pinned to shared ORM read -> config acquisition +
        ``initialize_async`` -> binding/admission readiness -> service +
        maintenance worker -> one successful recovery tick.  An unavailable
        shared ORM or config dependency installs the fail-closed bootstrap graph
        (every read fails closed until the periodic scan acquires the real
        manager); a not-ready binding/admission dependency installs the degraded
        graph (real config, no first tick, no business authority).  Neither
        variant installs QQ dispatch or claims success.

        ``live_reply_projector_factory`` is the composition root's presentation
        seam (see :class:`LiveReplyProjectorFactory`): this module never imports
        the QQ lane, so it must be supplied on every assembly path.

        ``still_current`` is the framework adapter's race guard: a shutdown that
        completed while this assembly was awaiting must never let a late graph
        be installed, so the abort is raised *before* anything is handed back.
        """

        session_factory = shared_session_factory()
        if not await _orm_reachable():
            logger.error("[Roulette] 共享 ORM 尚不可读，故障关闭并等待周期恢复")
            return cls._bootstrap_application(
                session_factory,
                STORAGE_UNAVAILABLE_REASON,
                still_current,
                live_reply_projector_factory,
            )
        try:
            config_port = acquire_roulette_config_manager()
            await config_port.initialize_async()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.error(
                "[Roulette] 配置依赖获取失败，故障关闭并等待周期恢复: error_type={}",
                type(error).__name__,
            )
            return cls._bootstrap_application(
                session_factory,
                CONFIG_UNAVAILABLE_REASON,
                still_current,
                live_reply_projector_factory,
            )
        _abort_if_stale(still_current)
        dependency_problem = await _check_dependencies()
        if dependency_problem is not None:
            logger.error("[Roulette] 依赖尚未就绪，故障关闭并等待周期恢复")
            return cls._degraded_application(
                config_port,
                session_factory,
                still_current,
                live_reply_projector_factory,
                reason_code=dependency_problem,
            )
        _abort_if_stale(still_current)
        app = cls._build_application(
            config_port,
            session_factory,
            state=RouletteApplicationState.STARTED,
            live_reply_projector_factory=live_reply_projector_factory,
        )
        await app.runtime.start()
        if still_current():
            return app
        with suppress(Exception):
            await app.runtime.close()
        raise RouletteStartupAbortedError

    @classmethod
    def _build_application(
        cls,
        config_port: ConfigManager | _DeferredConfigResource,
        session_factory: SessionFactory,
        *,
        state: RouletteApplicationState,
        live_reply_projector_factory: LiveReplyProjectorFactory,
    ) -> RouletteApplication:
        """Build one graph around an already-resolved config resource."""

        admission = _MaintenanceAdmission()
        service = RouletteCommandService(
            session_factory=session_factory,
            reply_projector=live_reply_projector_factory(
                snapshot_provider=lambda: _snapshot_provider(config_port),
                random_source=_CopyPoolRandom(),
            ),
            item_weights_provider=lambda: _item_weights_provider(config_port),
        )
        maintenance = RouletteMaintenance(
            session_factory=session_factory,
            service=service,
            admission=admission,
        )
        runtime = cls(
            config_manager=config_port,
            maintenance=maintenance,
            session_factory=session_factory,
        )
        admission.bind(runtime)
        return RouletteApplication(
            runtime=runtime,
            service=service,
            maintenance=maintenance,
            config_manager=config_port,
            state=state,
        )

    @classmethod
    def _bootstrap_application(
        cls,
        session_factory: SessionFactory,
        reason_code: str,
        still_current: Callable[[], bool],
        live_reply_projector_factory: LiveReplyProjectorFactory,
    ) -> RouletteApplication:
        lazy = _DeferredConfigResource()
        app = cls._build_application(
            lazy,
            session_factory,
            state=RouletteApplicationState.BOOTSTRAP,
            live_reply_projector_factory=live_reply_projector_factory,
        )
        _abort_if_stale(still_current)
        app.runtime._record_dependency_fault(reason_code)
        return app

    @classmethod
    def _degraded_application(
        cls,
        config_port: ConfigManager | _DeferredConfigResource,
        session_factory: SessionFactory,
        still_current: Callable[[], bool],
        live_reply_projector_factory: LiveReplyProjectorFactory,
        *,
        reason_code: str = ADMISSION_UNAVAILABLE_REASON,
    ) -> RouletteApplication:
        app = cls._build_application(
            config_port,
            session_factory,
            state=RouletteApplicationState.DEGRADED,
            live_reply_projector_factory=live_reply_projector_factory,
        )
        _abort_if_stale(still_current)
        app.runtime._record_dependency_fault(reason_code)
        return app

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Read config once, await the first recovery tick, publish the lifecycle.

        A config read that is unavailable or malformed is recorded as
        ``FAILED`` / ``config_unavailable`` (never a silent fallback) and no tick
        is dispatched.  A valid config releases the startup barrier and
        dispatches the single-flight recovery tick; ``start`` does not return
        until that tick has settled, so ``await start()`` means "startup recovery
        has really run", not "a tick was scheduled".  A failing tick is recorded
        as ``failed`` without raising, and ``CancelledError`` is a real
        cancellation and propagates.  Overlapping calls share this one pass; a
        later call is idempotent.
        """

        async with self._start_lock:
            if self._closed or self._start_done:
                return
            try:
                snapshot = await self._config_manager.initialize_async()
            except asyncio.CancelledError:
                raise
            except Exception:
                self._set_failed(CONFIG_UNAVAILABLE_REASON)
                self._note_fault_reason(CONFIG_UNAVAILABLE_REASON)
                self._start_done = True
                return
            if self._closed:
                self._start_done = True
                return
            enabled = _snapshot_roulette_enabled(snapshot)
            if enabled is None:
                self._set_failed(CONFIG_UNAVAILABLE_REASON)
                self._note_fault_reason(CONFIG_UNAVAILABLE_REASON)
                self._start_done = True
                return
            self._roulette_enabled = enabled
            task = self._ensure_tick_task(fault_reason=RECOVERY_FAILED_REASON)
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                raise
            except Exception:
                # The guarded tick already recorded the failure; startup itself
                # still completes so the caller can observe the FAILED state.
                pass
            finally:
                self._start_done = True

    def freeze(self) -> None:
        """Revoke authority *synchronously* at the very start of a shutdown.

        A shutdown must reject an already-installed gate immediately, not only
        after the slower maintenance drain releases the group lock.  Setting the
        closed flag here (before any ``await``) makes ``accepting`` false for
        every holder of the old gate; :meth:`close` still performs the bounded
        drain afterwards.  This is deliberately irreversible: only a real
        restart may release authority again.
        """

        self._closed = True
        self._recovery_completed = False
        self._status = RouletteRuntimeStatus.FAILED
        self._reason_code = NOT_READY_REASON

    def mark_unavailable(self, reason_code: str) -> None:
        """Record a *recoverable* dependency failure and revoke business authority.

        Unlike :meth:`freeze`, this is reversible: the runtime stays failed for
        business but a later clean recovery tick may publish ``READY`` again.
        It exists for the periodic-scan path, where a dependency
        (ORM/config/binding/admission) that was healthy at startup turns
        unavailable later; merely returning would leave a stale ``READY``
        published and keep the gates accepting.  An unknown reason collapses to
        the closed-set ``not_ready`` instead of copying a foreign string.
        """

        if self._closed:
            return
        self._set_failed(
            reason_code if reason_code in RUNTIME_REASON_CODES else NOT_READY_REASON
        )

    async def close(self) -> None:
        """Block new dispatch immediately, then bounded-drain the in-flight work.

        The closed flag is set *before* any wait, so a task holding the runtime
        lock can never deadlock shutdown and a late tick result can no longer
        write ``READY`` back.  Concurrent / repeated callers all join the same
        close task instead of assuming the first one finished.  The shared ORM
        engine is owned by ``nonebot_plugin_orm`` and is never disposed here.
        """

        async with self._close_lock:
            if self._close_task is None:
                self._closed = True
                self._recovery_completed = False
                self._status = RouletteRuntimeStatus.FAILED
                self._reason_code = NOT_READY_REASON
                self._close_task = asyncio.ensure_future(self._close_impl())
                self._close_task.add_done_callback(_retrieve_background_error)
            task = self._close_task
        await asyncio.shield(task)

    @property
    def accepting(self) -> bool:
        """Whether the runtime is alive, configured and switched on.

        The plugin switch is read live: a persisted ``True -> False`` flip stops
        business immediately.  A runtime that recorded a failed recovery is not
        accepting, and a runtime past ``close()`` is never accepting again.
        """

        if self._closed:
            return False
        self._refresh_safe_state()
        if self._status is RouletteRuntimeStatus.FAILED:
            return False
        return self._roulette_enabled

    async def check_qq_business_effect(self, token: QQAdmissionToken) -> bool:
        """Re-adjudicate business authority for one QQ effect (ADR-0012).

        The local switch/stop predicate is read *before* the cross-plugin
        recheck (a stopped runtime never opens a remote read) and again *after*
        it: the recheck is a long wait, so a switch flip or a shutdown that
        happened while it was awaited must not release the effect.  Any
        non-cancellation failure collapses to ``False`` with a constant-label
        warning; ``asyncio.CancelledError`` is a cancellation and propagates.
        """

        if not self.accepting:
            return False
        try:
            decision = await group_admission.recheck_qq_effect(
                token, effect="business"
            )
            if not bool(decision.allowed):
                return False
        except asyncio.CancelledError:
            raise
        except Exception as error:  # 准入查询失败即故障关闭：绝不写入、绝不发送
            logger.warning(
                "[Roulette] 业务重授权门失败，本次不执行: error_type={}",
                type(error).__name__,
            )
            return False
        return self.accepting

    def get_state(self) -> RouletteRuntimeState:
        """Refresh the safe state, then return an immutable snapshot.

        The live read is applied *before* the snapshot is built, so the status
        and the ``roulette_enabled`` flag can never come from different points in
        time; a live read failure downgrades the state to ``FAILED`` /
        ``config_unavailable`` instead of reporting ``READY`` alongside an
        unavailable config.
        """

        self._refresh_safe_state()
        return RouletteRuntimeState(
            status=self._status,
            reason_code=self._reason_code,
            recovery_completed=self._recovery_completed,
            roulette_enabled=self._roulette_enabled,
        )

    # ------------------------------------------------------------------
    # Worker drivers
    # ------------------------------------------------------------------

    async def run_recovery_tick(self) -> RouletteRuntimeState:
        """Join (or start) the single-flight recovery tick and report state.

        A tick is only dispatched when the config is legally readable; an
        unreadable config fails closed (``config_unavailable``) without running
        recovery.  When a tick is already in flight the caller joins that exact
        task, so two concurrent workers never advance one deadline twice.  A
        failed tick is re-raised after the failure has been recorded.
        """

        if self._closed:
            return self.get_state()
        if self._refresh_safe_state() is None:
            return self.get_state()
        await self._dispatch_tick(fault_reason=RECOVERY_FAILED_REASON)
        return self.get_state()

    async def run_scan_tick(self) -> bool:
        """Periodic entry: re-acquire dependencies, then one bounded scan.

        Returns whether the dependency barrier was ready (so the framework
        adapter may install the QQ runtime).  The dependency probe order is
        pinned to shared ORM -> config -> binding/admission, and every not-ready
        branch *revokes* business authority (recoverably) instead of returning
        with a stale ``READY``; the runtime is published ``READY`` again only by
        a real successful tick.

        A still-ready dependency barrier is not sufficient authority to run
        recovery: when the live config cannot be read (or carries a malformed
        switch) the scan fails closed as ``config_unavailable`` and dispatches
        nothing.  A readable live config remains dispatchable even while the
        runtime is ``FAILED`` from an earlier transient fault, so the same
        entry recovers the graph.

        A scan failure is aggregated under ``scan_failed`` and never escapes to
        APScheduler unseen - which is exactly the difference between a periodic
        scan failure and the startup/initial recovery failure.
        """

        if self._closed:
            return False
        if not await self._ensure_dependencies():
            return False
        if self._refresh_safe_state() is None:
            return False
        try:
            await self._dispatch_tick(fault_reason=SCAN_FAILED_REASON)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            # The guarded tick already recorded ``recovery_failed`` (runtime
            # reason) and ``scan_failed`` (fault); this boundary only keeps the
            # exception out of the scheduler.
            logger.warning(
                "[Roulette] 周期恢复扫描失败，故障已记录: error_type={}",
                type(error).__name__,
            )
        return not self._closed

    async def run_cleanup(self) -> CleanupResult | None:
        """Periodic entry: drain the retention backlog and record safe counters.

        A cleanup failure is aggregated under ``cleanup_failed`` instead of
        propagating out of the cron callback, and the recorded counters stay
        from the last successful run.  A settled page whose safe counters cannot
        be projected is an *unclassified* fault and is routed through
        ``note_fault(error)`` / ``safe_fault_projection`` instead of escaping.
        """

        if self._closed:
            return None
        try:
            result = await self._maintenance.drain_cleanup()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self._note_fault_reason(CLEANUP_FAILED_REASON)
            logger.warning(
                "[Roulette] 周期保留清理失败，故障已记录: error_type={}",
                type(error).__name__,
            )
            return None
        try:
            self._note_cleanup(result)
            await self._refresh_pending_safely()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            # The drain settled but its safe projection raised: classify it
            # through the shared projection (never the exception body) and keep
            # the cron callback from escaping into APScheduler.
            logger.warning(
                "[Roulette] 保留清理结果处理出现未分类异常，故障已记录: error_type={}",
                type(error).__name__,
            )
            self.note_fault(error)
            return None
        return result

    async def refresh_pending(self) -> int:
        """Count receipts still awaiting confirmation; never claims or retries.

        A store failure keeps ``pending_receipts`` at ``None`` (unknown) and
        aggregates the fault under :data:`PENDING_UNAVAILABLE` before re-raising.
        It is deliberately *not* routed through the generic
        ``RuntimeError -> recovery_failed`` map, so a failed observation read can
        never masquerade as a recovery failure.
        """

        if self._session_factory is None:
            self._pending_receipts = None
            self._note_fault_reason(PENDING_UNAVAILABLE)
            raise PendingRefreshUnavailableError
        try:
            async with self._session_factory() as session:
                value = await session.scalar(text(_PENDING_RECEIPTS_SQL))
        except Exception:
            self._pending_receipts = None
            self._note_fault_reason(PENDING_UNAVAILABLE)
            raise
        self._pending_receipts = _safe_count(value)
        return self._pending_receipts

    # ------------------------------------------------------------------
    # Observation
    # ------------------------------------------------------------------

    def note_fault(self, fault: str | BaseException) -> None:
        """Aggregate one fault under its fixed closed reason code.

        A ``str`` is treated as an already classified reason code; a
        ``BaseException`` is reduced through :func:`safe_fault_projection`, so
        its message, arguments and traceback can never reach the observation.
        """

        if isinstance(fault, BaseException):
            self._note_fault_reason(safe_fault_projection(fault)["reason_code"])
            return
        self._note_fault_reason(fault)

    def get_observation(self) -> RouletteObservation:
        """Refresh the live state, then return the fixed-key observation."""

        self._refresh_safe_state()
        return self.snapshot()

    def snapshot(self) -> RouletteObservation:
        """Freeze the current counters into an immutable observation.

        The nested counter dicts are copied so mutating a snapshot can never
        rewrite the accumulated state.
        """

        return RouletteObservation(
            runtime_status=_normalize_runtime_status(self._status),
            runtime_reason=_normalize_runtime_reason(self._reason_code),
            latest_scan=(
                None if self._latest_scan is None else dict(self._latest_scan)
            ),
            latest_cleanup=(
                None if self._latest_cleanup is None else dict(self._latest_cleanup)
            ),
            pending_receipts=self._pending_receipts,
            fault_counts=tuple(sorted(self._fault_counts.items())),
        )

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    async def _close_impl(self) -> None:
        """Mark the worker stopped, then bounded-drain rounds and the in-flight tick.

        The maintenance rounds are drained *before* the tick so a round blocked
        on the group advisory lock observes the stop flag when the lock is handed
        over, and a round that cannot settle inside its own budget is cancelled
        instead of deleting after shutdown returned.
        """

        try:
            self._maintenance.mark_stopped()
            await bounded_cancel_tasks(
                self._maintenance.in_flight_rounds(),
                budget_seconds=maintenance_module.CLOSE_ROUND_TIMEOUT_SECONDS,
            )
            task = self._tick_task
            self._tick_task = None
            if task is not None:
                await bounded_cancel_tasks(
                    {task}, budget_seconds=CLOSE_CANCEL_TIMEOUT_SECONDS
                )
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self._note_fault_reason(RUNTIME_FAILED_REASON)
            logger.warning(
                "[Roulette] 运行时关闭失败: error_type={}",
                type(error).__name__,
            )

    async def _ensure_dependencies(self) -> bool:
        """Recheck the interval-path dependency barrier; revoke on not-ready."""

        if self._closed:
            return False
        try:
            config_port = self._config_manager
            if isinstance(config_port, _DeferredConfigResource):
                # Bootstrap graph: the shared ORM must be readable before the
                # real config resource can be acquired, and an acquisition
                # failure keeps its own code; only then is the readiness
                # barrier classified.
                if not await _orm_reachable():
                    logger.warning("[Roulette] 共享 ORM 尚不可读，故障关闭")
                    self._record_dependency_fault(STORAGE_UNAVAILABLE_REASON)
                    return False
                try:
                    await config_port.initialize_async()
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    logger.warning(
                        "[Roulette] 配置依赖仍未恢复，保持故障关闭: error_type={}",
                        type(error).__name__,
                    )
                    self._record_dependency_fault(CONFIG_UNAVAILABLE_REASON)
                    return False
            dependency_problem = await _check_dependencies()
            if dependency_problem is not None:
                # A not-ready dependency must never be mistaken for a clean
                # empty scan: revoke business authority instead of leaving a
                # stale ``READY`` published.  This is not gated by the business
                # ``roulette_enabled`` switch, and the storage reason keeps its
                # own code so a mid-run ORM outage is never blamed on admission.
                logger.warning("[Roulette] 依赖尚未就绪，故障关闭")
                self._record_dependency_fault(dependency_problem)
                return False
        except asyncio.CancelledError:
            raise
        except Exception as error:
            # An unclassified error inside the barrier is still a fail-closed
            # condition: revoke authority and project the fault safely instead
            # of returning a bare ``False`` with no operator-visible record.
            logger.warning(
                "[Roulette] 依赖检查出现未分类异常，故障关闭: error_type={}",
                type(error).__name__,
            )
            self.mark_unavailable(NOT_READY_REASON)
            self.note_fault(error)
            return False
        return not self._closed

    def _record_dependency_fault(self, reason_code: str) -> None:
        """Revoke business authority *and* aggregate the dependency fault."""

        self.mark_unavailable(reason_code)
        self._note_fault_reason(reason_code)

    def _ensure_tick_task(self, *, fault_reason: str) -> asyncio.Task[Any]:
        """Return the in-flight tick, or dispatch exactly one new tick.

        ``fault_reason`` is the caller's classification of a failing tick
        (``recovery_failed`` for startup / an explicit tick, ``scan_failed`` for
        the periodic scan); it is attached to the single task so a joined caller
        can never re-label one failure with two codes.
        """

        task = self._tick_task
        if task is None or task.done():
            task = asyncio.ensure_future(self._run_tick_guarded(fault_reason))
            self._tick_task = task
            task.add_done_callback(_retrieve_background_error)
        return task

    async def _dispatch_tick(self, *, fault_reason: str) -> object:
        """Await the single-flight tick, shielding it from caller cancellation."""

        task = self._ensure_tick_task(fault_reason=fault_reason)
        return await asyncio.shield(task)

    async def _run_tick_guarded(self, fault_reason: str) -> object:
        """Run one recovery page, record its safe counters, classify failures."""

        try:
            result = await self._maintenance.advance_due()
        except asyncio.CancelledError:
            raise
        except Exception:
            if not self._closed:
                self._set_failed(RECOVERY_FAILED_REASON)
                self._note_fault_reason(fault_reason)
            raise
        try:
            self._note_scan(result)
            if not self._closed:
                # Read-only ground truth *after* the real scan ran; never a
                # claim/resend.
                await self._refresh_pending_safely()
            if not self._closed and _validated_failure_count(result) != 0:
                # ``failed > 0`` and a malformed result are both "not a clean
                # scan".
                self._note_fault_reason(fault_reason)
            self._apply_tick_result(result)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            # The page settled but recording/applying it raised an unclassified
            # error: project it through the shared safe projection
            # (``unexpected_fault``) instead of letting a foreign body reach the
            # observation, then keep the caller's own failure boundary.
            logger.warning(
                "[Roulette] 恢复结果处理出现未分类异常，故障关闭: error_type={}",
                type(error).__name__,
            )
            if not self._closed:
                self._set_failed(RECOVERY_FAILED_REASON)
                self.note_fault(error)
            raise
        return result

    def _apply_tick_result(self, result: object) -> None:
        """Reconcile one settled tick; a late result after close is dropped."""

        if self._closed:
            return
        failures = _validated_failure_count(result)
        if failures is None or failures > 0:
            self._set_failed(RECOVERY_FAILED_REASON)
            return
        enabled = self._try_read_roulette_enabled()
        if enabled is None:
            self._roulette_enabled = False
            self._record_live_config_failure()
            return
        self._roulette_enabled = enabled
        self._recovery_completed = True
        self._publish_lifecycle()

    async def _refresh_pending_safely(self) -> None:
        """Refresh the read-only pending count without failing the whole tick.

        ``refresh_pending`` already keeps ``pending_receipts`` at ``None`` and
        aggregates ``pending_unavailable`` before raising; this boundary only
        stops that observation fault from being mistaken for a recovery failure.
        A cancellation is a cancellation.
        """

        try:
            await self.refresh_pending()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.warning(
                "[Roulette] 待确认观测读取失败，保持未知: error_type={}",
                type(error).__name__,
            )

    def _publish_lifecycle(self) -> None:
        if self._closed:
            return
        if self._roulette_enabled:
            self._status = RouletteRuntimeStatus.READY
            self._reason_code = None
        else:
            self._status = RouletteRuntimeStatus.DISABLED
            self._reason_code = PLUGIN_DISABLED_REASON

    def _refresh_safe_state(self) -> bool | None:
        """Apply a live read without ever clearing a recorded failure.

        A live ``roulette_enabled`` flip re-publishes ``READY`` <-> ``DISABLED``
        immediately, but a readable config alone never clears a recorded failure:
        only a clean recovery tick does that.  Returns the live
        ``roulette_enabled`` or ``None`` when the config cannot be trusted.
        """

        if self._closed:
            return None
        enabled = self._try_read_roulette_enabled()
        if enabled is None:
            self._roulette_enabled = False
            self._record_live_config_failure()
            return None
        self._roulette_enabled = enabled
        if self._status is not RouletteRuntimeStatus.FAILED:
            # A live switch flip downgrades READY <-> DISABLED immediately; a
            # recorded failure is still only cleared by a clean recovery tick.
            self._publish_lifecycle()
        return enabled

    def _record_live_config_failure(self) -> None:
        """Downgrade to ``config_unavailable`` *and* aggregate the fault once.

        The aggregation is edge-triggered, so an outage that spans many live
        reads is one record instead of one record per message.  An earlier cause
        (bootstrap storage/config, a failed recovery) stays the published reason:
        a later unreadable read must not mask the failure that actually happened
        first.
        """

        if self._status is RouletteRuntimeStatus.FAILED:
            self._recovery_completed = False
            return
        self._set_failed(CONFIG_UNAVAILABLE_REASON)
        self._note_fault_reason(CONFIG_UNAVAILABLE_REASON)

    def _set_failed(self, reason: str) -> None:
        self._status = RouletteRuntimeStatus.FAILED
        self._reason_code = reason
        self._recovery_completed = False

    def _try_read_roulette_enabled(self) -> bool | None:
        """Read the live ``roulette_enabled`` flag; ``None`` means untrustworthy.

        The real ``ConfigManager`` and the test double both expose this
        synchronous read.  Only an actual ``bool`` is accepted; a missing or
        malformed field fails closed rather than being coerced.
        """

        try:
            snapshot = self._config_manager.get()
        except Exception:
            return None
        return _snapshot_roulette_enabled(snapshot)

    def _note_scan(self, result: object) -> None:
        """Record the *safe* counters of one recovery scan.

        The scan cursor deliberately does not appear here: it is an internal
        pagination token and must never flow into a log line or the observation.
        """

        self._latest_scan = {
            "scanned": _safe_count(getattr(result, "scanned", None)),
            "advanced": _safe_count(getattr(result, "advanced", None)),
            "skipped_restricted": _safe_count(
                getattr(result, "skipped_restricted", None)
            ),
            "failed": _safe_count(getattr(result, "failed", None)),
        }

    def _note_cleanup(self, result: CleanupResult) -> None:
        """Record the *safe* counters of one retention cleanup."""

        self._latest_cleanup = {
            "receipts_deleted": _safe_count(getattr(result, "receipts_deleted", None)),
            "games_deleted": _safe_count(getattr(result, "games_deleted", None)),
            "results_deleted": _safe_count(
                getattr(result, "results_deleted", None)
            ),
            "more_pending": bool(getattr(result, "more_pending", False)),
        }

    def _note_fault_reason(self, reason: str) -> None:
        """Aggregate one fault under an explicit, already-closed reason code."""

        code = reason if reason in FAULT_REASON_CODES else UNEXPECTED_FAULT_REASON
        self._fault_counts[code] = self._fault_counts.get(code, 0) + 1


__all__ = [
    "FAULT_REASON_CODES",
    "OBSERVATION_REASON_CODES",
    "PENDING_UNAVAILABLE",
    "RUNTIME_REASON_CODES",
    "RUNTIME_STATUS_VALUES",
    "UNEXPECTED_FAULT_REASON",
    "UNKNOWN_RUNTIME_REASON",
    "LiveReplyProjectorFactory",
    "PendingRefreshUnavailableError",
    "RouletteApplication",
    "RouletteApplicationState",
    "RouletteObservation",
    "RouletteRuntime",
    "RouletteRuntimeState",
    "RouletteRuntimeStatus",
    "RouletteStartupAbortedError",
    "bounded_cancel_tasks",
    "safe_fault_projection",
]
