"""TSK-279 Stage-B / TSK-261: safe observation and closed fault classification.

TSK-261 folds the observation projection into the deep ``RouletteRuntime``
owner: the snapshot is computed from the owner's own live state, counters, scan
and cleanup results, and there is no process-global state holder to keep in
sync.  This file pins

* the fixed-key, low-cardinality projection with a closed reason set;
* a bounded pending count that is ``None`` (never ``0``) when unknown;
* the **nine** closed fault codes, each one incremented from its real production
  failure site and never carrying exception text or identity;
* snapshot isolation from internal mutable state.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Self
from unittest.mock import patch
from uuid import uuid4

import pytest

from komari_bot.plugins.komari_roulette.qq.renderer import build_live_reply_projector

from .command_support import PG_REQUIRED
from .tsk279_support import (
    LEAKY_FAULT_TOKENS,
    RUNTIME_MODULE,
    ScriptedMaintenance,
    Tsk279Harness,
    build_runtime,
    harness_fixture_body,
    load_module,
    load_symbol,
    runtime_recording_fault,
    seed_aged_receipt,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

_LEAKY_TOKENS = LEAKY_FAULT_TOKENS


def _runtime_api() -> dict[str, Any]:
    """Load the consolidated runtime surface lazily (missing module → clear RED)."""

    return {
        name: load_symbol(RUNTIME_MODULE, name)
        for name in (
            "FAULT_REASON_CODES",
            "OBSERVATION_REASON_CODES",
            "RUNTIME_REASON_CODES",
            "RouletteObservation",
            "RouletteRuntime",
            "safe_fault_projection",
        )
    }


class RecordingConfig:
    """Minimal ``ConfigManager`` read API double (no database, no driver)."""

    def __init__(self, *, roulette_enabled: bool = True, fails: bool = False) -> None:
        self.roulette_enabled = roulette_enabled
        self.fails = fails

    def _snapshot(self) -> Any:
        if self.fails:
            message = f"config unavailable {_LEAKY_TOKENS[2]}"
            raise RuntimeError(message)
        return SimpleNamespace(roulette_enabled=self.roulette_enabled)

    async def initialize_async(self) -> Any:
        return self._snapshot()

    def get(self) -> Any:
        return self._snapshot()

    async def get_async(self) -> Any:
        return self._snapshot()


def _runtime(
    *,
    config: RecordingConfig | None = None,
    worker: ScriptedMaintenance | None = None,
    session_factory: object = None,
) -> Any:
    return build_runtime(
        config_manager=config if config is not None else RecordingConfig(),
        maintenance=worker if worker is not None else ScriptedMaintenance(),
        session_factory=session_factory,
    )


#: Legal runtime reason codes that must stay meaningful *and* live in the same
#: shared closed set the fault reasons come from (no duplicated drifting set).
_LEGAL_RUNTIME_REASONS: tuple[str, ...] = (
    "plugin_disabled",
    "policy_restricted",
    "policy_admitted",
    "not_ready",
)


def _try_mutate(container: Any, key: str, value: Any) -> None:
    """Mutate a projected dict, accepting a read-only mapping as protection."""

    try:
        container[key] = value
    except TypeError:
        # A read-only projection is an acceptable way to keep the copy isolated.
        return


class _FailingReadSession:
    """A real ``AsyncSession`` proxy whose pending read raises on demand."""

    def __init__(self, session: Any, error: BaseException) -> None:
        self._session = session
        self._error = error

    async def __aenter__(self) -> Self:
        await self._session.__aenter__()
        return self

    async def __aexit__(self, *exc_info: object) -> Any:
        return await self._session.__aexit__(*exc_info)

    async def scalar(self, *_args: Any, **_kwargs: Any) -> Any:
        raise self._error


class _PendingReadFactory:
    """A real session factory that succeeds, then raises on the pending read.

    The first call is delegated to the genuine ``async_sessionmaker`` (a real
    PostgreSQL read), so the success count is real.  Every later call wraps a
    real session too and fails inside ``scalar`` -- never with a fake ``0``.
    """

    def __init__(
        self,
        real_factory: Any,
        error: BaseException,
        *,
        fail_after: int = 1,
    ) -> None:
        self._real_factory = real_factory
        self._error = error
        self._fail_after = fail_after
        self.calls = 0

    def __call__(self) -> Any:
        self.calls += 1
        session = self._real_factory()
        if self.calls > self._fail_after:
            return _FailingReadSession(session, self._error)
        return session


@pytest.fixture
async def harness() -> AsyncIterator[Tsk279Harness]:
    async for current in harness_fixture_body():
        yield current


def _leaky_round_message() -> str:
    return (
        f"member_openid={_LEAKY_TOKENS[0]} body={_LEAKY_TOKENS[1]} "
        f"api_key={_LEAKY_TOKENS[2]} chamber={_LEAKY_TOKENS[3]} "
        f"reward={_LEAKY_TOKENS[4]}\nline-2\nline-3"
    )


def _stub_session_factory() -> Any:
    """A never-used session factory: these assembly cases own no database."""

    def factory() -> Any:
        message = "no session factory in a unit-level assembly case"
        raise RuntimeError(message)

    return factory


def _fault_counts(runtime: Any) -> dict[str, int]:
    return dict(runtime.snapshot().fault_counts)


def _assert_no_leak(value: object) -> None:
    rendered = json.dumps(value, ensure_ascii=False, default=str)
    for token in _LEAKY_TOKENS:
        assert token not in rendered


# ---------------------------------------------------------------------------
# Fixed-key projection and closed reason codes
# ---------------------------------------------------------------------------


def test_fault_projection_strips_a_malicious_exception() -> None:
    api = _runtime_api()
    error = RuntimeError(_leaky_round_message())
    projection = api["safe_fault_projection"](error)
    _assert_no_leak(projection)
    assert projection["error_type"] == "RuntimeError"
    assert projection["reason_code"] in api["OBSERVATION_REASON_CODES"]


def test_fault_projection_of_an_unclassified_exception_is_unexpected_fault() -> None:
    api = _runtime_api()
    projection = api["safe_fault_projection"](ValueError(_leaky_round_message()))
    _assert_no_leak(projection)
    assert projection["reason_code"] == "unexpected_fault"
    assert projection["error_type"] == "ValueError"


async def test_fault_counters_collapse_multiline_payload_to_one_record() -> None:
    """Two real faults of one reason are one aggregated record, never per line."""

    api = _runtime_api()
    worker = ScriptedMaintenance()
    runtime = _runtime(worker=worker)
    await runtime.start()
    worker.cleanup_error = RuntimeError(_leaky_round_message())
    for _ in range(2):
        assert await runtime.run_cleanup() is None
    observation = runtime.snapshot()
    assert dict(observation.fault_counts)["cleanup_failed"] == 2
    _assert_no_leak(observation.as_dict())
    assert "\n" not in json.dumps(observation.as_dict(), ensure_ascii=False)
    assert len(observation.as_dict()) == len(api["RouletteObservation"].FIELDS)
    await runtime.close()


def test_runtime_reason_is_normalized_into_the_shared_closed_set() -> None:
    """A foreign ``reason_code`` must never reach the projection verbatim.

    Legal runtime reasons keep their meaning, every one of them lives in the same
    closed set the fault reasons use (so the two definitions cannot drift apart),
    and an unknown/identity-bearing reason is normalized to a member of that set
    instead of being copied into ``as_dict()`` raw.
    """

    api = _runtime_api()
    codes = api["OBSERVATION_REASON_CODES"]
    assert isinstance(codes, frozenset)
    for code in _LEGAL_RUNTIME_REASONS:
        assert code in codes, (
            "the shared closed set must also carry the legal runtime reason "
            "codes, not a second drifting set"
        )

    runtime = _runtime()
    for code in _LEGAL_RUNTIME_REASONS:
        runtime.mark_unavailable(code)
        observation = runtime.snapshot()
        assert observation.runtime_reason == code
        assert observation.runtime_status == "failed"
        assert code in codes

    leaky_reason = f"member_openid={_LEAKY_TOKENS[0]} body={_LEAKY_TOKENS[1]}"
    runtime.mark_unavailable(leaky_reason)
    observation = runtime.snapshot()
    assert observation.runtime_reason in codes
    assert observation.runtime_reason == "not_ready"
    _assert_no_leak(observation.as_dict())


# ---------------------------------------------------------------------------
# Pending count: real storage, unknown on failure, never a fake zero
# ---------------------------------------------------------------------------


@PG_REQUIRED
async def test_pending_count_reflects_real_receipts(harness: Tsk279Harness) -> None:
    runtime = _runtime(session_factory=harness.session_factory)
    async with harness.scope("observe-pending") as current:
        for index in range(2):
            await seed_aged_receipt(
                harness.session_factory,
                current,
                inbound_msg_id=f"observe-{index}-{uuid4().hex}",
                age_seconds=30,
            )
        pending = await runtime.refresh_pending()
        assert pending >= 2
        assert runtime.snapshot().pending_receipts == pending
        assert dict(runtime.snapshot().fault_counts).get("pending_unavailable") is None


async def test_pending_refresh_without_a_store_is_unknown_not_zero() -> None:
    """No session factory is an *unavailable* read, never "nothing waiting"."""

    runtime = _runtime(session_factory=None)
    with pytest.raises(RuntimeError):
        await runtime.refresh_pending()
    observation = runtime.snapshot()
    assert observation.pending_receipts is None
    assert dict(observation.fault_counts)["pending_unavailable"] == 1


@PG_REQUIRED
async def test_pending_read_failure_is_unknown_pending_unavailable_and_never_leaks(
    harness: Tsk279Harness,
) -> None:
    """A failed pending read is *unknown*, never a fake ``0`` and never
    mis-bucketed as ``recovery_failed``.

    The first refresh uses the genuine ``async_sessionmaker`` (real count), the
    second fails inside a real session's ``scalar`` with a leaky ``RuntimeError``.
    The snapshot must keep ``pending_receipts`` at ``None``, aggregate the fault
    under ``pending_unavailable``, and never project the raw exception message.
    """

    async with harness.scope("observe-pending-fault") as current:
        await seed_aged_receipt(
            harness.session_factory,
            current,
            inbound_msg_id=f"observe-fault-{uuid4().hex}",
            age_seconds=30,
        )
        leaky = RuntimeError(_leaky_round_message())
        factory = _PendingReadFactory(harness.session_factory, leaky, fail_after=1)
        runtime = _runtime(session_factory=factory)

        first = await runtime.refresh_pending()
        assert first >= 1
        assert runtime.snapshot().pending_receipts == first

        with pytest.raises(RuntimeError):
            await runtime.refresh_pending()
        assert factory.calls == 2

        observation = runtime.snapshot()
        # Unknown, not ``0`` and not the stale success count.
        assert observation.pending_receipts is None
        reasons = dict(observation.fault_counts)
        assert reasons.get("pending_unavailable") == 1
        assert "recovery_failed" not in reasons
        _assert_no_leak(observation.as_dict())


# ---------------------------------------------------------------------------
# Snapshot isolation
# ---------------------------------------------------------------------------


async def test_snapshot_projection_isolates_internal_mutable_dicts() -> None:
    """Mutating a projection (or the result the worker returned) must not leak
    into a later snapshot.

    A read-only projection (``TypeError`` on write) is accepted, as is an
    independent copy; the concrete wrapper type is deliberately not pinned.
    """

    worker = ScriptedMaintenance()
    worker.pages.append(
        SimpleNamespace(
            scanned=3,
            advanced=1,
            skipped_restricted=2,
            failed=0,
            cursor="opaque-cursor-token",
        )
    )
    worker.cleanups.append(
        SimpleNamespace(
            receipts_deleted=7,
            games_deleted=2,
            results_deleted=2,
            more_pending=True,
        )
    )
    runtime = _runtime(worker=worker)
    await runtime.start()
    # The startup tick consumed the scripted scan page; a fresh cleanup run
    # records the retention counters.
    await runtime.run_cleanup()

    observation = runtime.snapshot()
    _try_mutate(observation.latest_scan, "scanned", 999)
    _try_mutate(observation.latest_cleanup, "receipts_deleted", 999)
    projected = observation.as_dict()
    _try_mutate(projected["latest_scan"], "advanced", 999)
    _try_mutate(projected["latest_cleanup"], "games_deleted", 999)

    fresh = runtime.snapshot()
    assert fresh.latest_scan == {
        "scanned": 3,
        "advanced": 1,
        "skipped_restricted": 2,
        "failed": 0,
    }
    assert fresh.latest_cleanup == {
        "receipts_deleted": 7,
        "games_deleted": 2,
        "results_deleted": 2,
        "more_pending": True,
    }
    await runtime.close()


# ---------------------------------------------------------------------------
# The nine closed fault codes, each from its real production failure site
# ---------------------------------------------------------------------------


async def test_storage_unavailable_is_recorded_at_startup() -> None:
    """An unreadable shared ORM installs the bootstrap graph and is counted."""

    api = _runtime_api()
    runtime_module = load_module(RUNTIME_MODULE)
    with (
        patch.object(runtime_module, "shared_session_factory", _stub_session_factory),
        patch.object(runtime_module, "_orm_reachable", _storage_unavailable),
    ):
        app = await api["RouletteRuntime"].create(
            live_reply_projector_factory=build_live_reply_projector,
        )
    observation = app.runtime.get_observation()
    assert app.state.value == "bootstrap"
    assert observation.runtime_status == "failed"
    assert observation.runtime_reason == "storage_unavailable"
    assert dict(observation.fault_counts)["storage_unavailable"] == 1
    await app.runtime.close()


async def test_config_unavailable_is_recorded_at_startup() -> None:
    """A config acquisition/initialize failure installs the bootstrap graph."""

    api = _runtime_api()
    runtime_module = load_module(RUNTIME_MODULE)

    def failing_acquire() -> Any:
        message = f"config storage unavailable {_LEAKY_TOKENS[2]}"
        raise RuntimeError(message)

    with (
        patch.object(runtime_module, "shared_session_factory", _stub_session_factory),
        patch.object(runtime_module, "_orm_reachable", _storage_ready),
        patch.object(runtime_module, "acquire_roulette_config_manager", failing_acquire),
    ):
        app = await api["RouletteRuntime"].create(
            live_reply_projector_factory=build_live_reply_projector,
        )
    observation = app.runtime.get_observation()
    assert app.state.value == "bootstrap"
    assert observation.runtime_reason == "config_unavailable"
    assert dict(observation.fault_counts)["config_unavailable"] == 1
    _assert_no_leak(observation.as_dict())
    await app.runtime.close()


async def test_admission_unavailable_is_recorded_at_startup() -> None:
    """A not-ready binding/admission barrier installs the degraded graph."""

    api = _runtime_api()
    runtime_module = load_module(RUNTIME_MODULE)
    config = RecordingConfig()
    with (
        patch.object(runtime_module, "shared_session_factory", _stub_session_factory),
        patch.object(runtime_module, "_orm_reachable", _storage_ready),
        patch.object(
            runtime_module,
            "acquire_roulette_config_manager",
            lambda: config,
        ),
        patch.object(
            runtime_module,
            "_check_dependencies",
            _admission_unavailable,
        ),
    ):
        app = await api["RouletteRuntime"].create(
            live_reply_projector_factory=build_live_reply_projector,
        )
    observation = app.runtime.get_observation()
    assert app.state.value == "degraded"
    assert observation.runtime_reason == "admission_unavailable"
    assert dict(observation.fault_counts)["admission_unavailable"] == 1
    await app.runtime.close()


async def test_recovery_failed_is_recorded_at_startup_and_scan_failed_is_not() -> None:
    """The startup/initial tick failure keeps the ``recovery_failed`` code."""

    worker = ScriptedMaintenance()
    worker.tick_error = RuntimeError(_leaky_round_message())
    runtime = _runtime(worker=worker)
    await runtime.start()
    counts = _fault_counts(runtime)
    assert counts["recovery_failed"] == 1
    assert "scan_failed" not in counts
    assert runtime.get_state().reason_code == "recovery_failed"
    _assert_no_leak(runtime.snapshot().as_dict())
    await runtime.close()


async def test_scan_failed_is_recorded_only_by_the_periodic_entry() -> None:
    worker = ScriptedMaintenance()
    runtime = _runtime(worker=worker)
    await runtime.start()
    worker.tick_error = RuntimeError(_leaky_round_message())
    runtime_module = load_module(RUNTIME_MODULE)
    with patch.object(runtime_module, "_check_dependencies", _ready_dependencies):
        await runtime.run_scan_tick()
    counts = _fault_counts(runtime)
    assert counts["scan_failed"] == 1
    assert "recovery_failed" not in counts
    _assert_no_leak(runtime.snapshot().as_dict())
    await runtime.close()


async def test_cleanup_failed_is_recorded_by_the_periodic_entry() -> None:
    worker = ScriptedMaintenance()
    runtime = _runtime(worker=worker)
    await runtime.start()
    worker.cleanup_error = RuntimeError(_leaky_round_message())
    assert await runtime.run_cleanup() is None
    assert _fault_counts(runtime)["cleanup_failed"] == 1
    _assert_no_leak(runtime.snapshot().as_dict())
    await runtime.close()


async def test_runtime_failed_is_recorded_when_close_cannot_drain() -> None:
    """An unexpected shutdown failure is classified ``runtime_failed``."""

    worker = ScriptedMaintenance()

    def unreadable_rounds() -> set[Any]:
        message = f"round registry unavailable {_LEAKY_TOKENS[1]}"
        raise RuntimeError(message)

    worker.in_flight_rounds = unreadable_rounds  # type: ignore[method-assign]
    runtime = _runtime(worker=worker)
    await runtime.start()
    await runtime.close()
    counts = _fault_counts(runtime)
    assert counts["runtime_failed"] == 1
    _assert_no_leak(runtime.snapshot().as_dict())


def test_unexpected_fault_is_the_fallback_for_an_unknown_reason() -> None:
    runtime = _runtime()
    runtime.note_fault(f"member_openid={_LEAKY_TOKENS[0]}")
    runtime.note_fault(ValueError(_leaky_round_message()))
    counts = _fault_counts(runtime)
    assert counts["unexpected_fault"] == 2
    _assert_no_leak(runtime.snapshot().as_dict())


async def test_every_closed_fault_code_is_reachable_from_a_real_site() -> None:
    """Coverage guard: every code in ``FAULT_REASON_CODES`` has a real producer.

    Each code is driven through the production boundary that classifies it
    (dependency assembly, the periodic scan/retention entries, the pending read,
    the bounded shutdown or an unexpected counter shape) - never through a
    synthetic ``note_fault("...")`` call - and the guard also proves the counter
    reaches the public observation without leaking exception text or identity.
    """

    api = _runtime_api()
    observed: set[str] = set()
    for code in sorted(api["FAULT_REASON_CODES"]):
        runtime = await runtime_recording_fault(code)
        try:
            observation = runtime.get_observation()
            counts = dict(observation.fault_counts)
            assert counts.get(code, 0) >= 1, (code, counts)
            assert set(counts) <= api["FAULT_REASON_CODES"], (code, counts)
            _assert_no_leak(observation.as_dict())
            observed |= set(counts)
        finally:
            await runtime.close()

    assert observed >= api["FAULT_REASON_CODES"]
    assert observed <= api["OBSERVATION_REASON_CODES"]


async def test_mid_run_orm_outage_is_storage_unavailable_not_admission() -> None:
    """A post-startup shared-ORM outage is a *storage* fault, never admission.

    The dependency classifier must report the storage reason so a started (or
    degraded) runtime revokes business authority with ``storage_unavailable``.
    Collapsing the barrier into one boolean would mislabel a mid-run ORM outage
    as ``admission_unavailable`` and send an operator to the wrong dependency.
    """

    runtime_module = load_module(RUNTIME_MODULE)
    worker = ScriptedMaintenance()
    runtime = _runtime(worker=worker)
    await runtime.start()
    assert runtime.accepting is True
    ticks_before = worker.tick_calls

    with patch.object(runtime_module, "_orm_reachable", _storage_unavailable):
        assert await runtime.run_scan_tick() is False

    observation = runtime.get_observation()
    assert observation.runtime_status == "failed"
    assert observation.runtime_reason == "storage_unavailable"
    counts = dict(observation.fault_counts)
    assert counts["storage_unavailable"] == 1
    assert "admission_unavailable" not in counts
    _assert_no_leak(observation.as_dict())
    assert runtime.accepting is False
    assert worker.tick_calls == ticks_before, (
        "a storage outage must fail closed before dispatching a recovery page"
    )
    await runtime.close()


async def test_recovered_storage_lets_the_next_scan_dispatch_recovery() -> None:
    """A readable ORM after the outage recovers through the same periodic entry."""

    runtime_module = load_module(RUNTIME_MODULE)
    worker = ScriptedMaintenance()
    runtime = _runtime(worker=worker)
    await runtime.start()

    with patch.object(runtime_module, "_orm_reachable", _storage_unavailable):
        assert await runtime.run_scan_tick() is False
    assert runtime.get_observation().runtime_reason == "storage_unavailable"

    with patch.object(runtime_module, "_check_dependencies", _ready_dependencies):
        assert await runtime.run_scan_tick() is True

    recovered = runtime.get_observation()
    assert recovered.runtime_status == "ready"
    assert recovered.runtime_reason is None
    assert recovered.latest_scan is not None
    assert runtime.accepting is True
    await runtime.close()


async def _storage_ready() -> bool:
    return True


async def _storage_unavailable() -> bool:
    return False


async def _ready_dependencies() -> str | None:
    return None


async def _admission_unavailable() -> str | None:
    return "admission_unavailable"
