"""TSK-279 Stage-B / TSK-261: the consolidated roulette runtime owner.

This file pins the **lifecycle** business ACs from TSK-269 Resolution §2 against
the single deep ``RouletteRuntime`` owner introduced by TSK-261: the runtime is
a deep module with a small interface (``start`` / ``close`` / ``get_state`` /
``accepting`` / ``mark_unavailable`` / ``run_recovery_tick``) that drives the
real maintenance worker directly.  Per-call admission authority lives in the
installed gates (``lifecycle`` closures + ``qq/handler.py``), so this file no
longer asserts a dead per-call authority helper: the runtime's own authority is its
``accepting`` predicate, and every admission recheck is exercised at the gate
seam it really belongs to.

The per-call gate cases (handler send gate, delivery runtime recheck) stay here
because they are the "no process-global current event" contract at the seam that
really decides, and they run against the **real** handler/delivery.
"""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, suppress
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import patch

import pytest
from sqlalchemy import text

from komari_bot.plugins.komari_roulette.maintenance import RecoveryTickResult

from .command_support import (
    PG_REQUIRED,
    CountingRandom,
    command_factory,
    create_waiting,
    current_game_row,
    join_player,
    observation,
    request,
    seed_binding,
    seed_players,
    service_for,
    start_game,
)
from .tsk279_support import (
    RUNTIME_MODULE,
    ScriptedConfig,
    ScriptedMaintenance,
    Tsk279Harness,
    build_runtime,
    cancel_and_join,
    clean_scan_page,
    harness_fixture_body,
    load_module,
    load_symbol,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.asyncio]


def _runtime_api() -> dict[str, Any]:
    """Load the consolidated runtime symbols lazily (missing module → clear RED)."""

    return {
        name: load_symbol(RUNTIME_MODULE, name)
        for name in (
            "RUNTIME_REASON_CODES",
            "RouletteRuntime",
            "RouletteRuntimeState",
            "RouletteRuntimeStatus",
        )
    }


# ---------------------------------------------------------------------------
# Test collaborators (explicitly not production authority)
# ---------------------------------------------------------------------------


def _runtime(
    config: ScriptedConfig,
    worker: ScriptedMaintenance,
    *,
    session_factory: object = None,
) -> Any:
    """Build the real runtime owner around the two doubles above."""

    return build_runtime(
        config_manager=config,
        maintenance=worker,
        session_factory=session_factory,
    )


def _allow_business(_bot: Any, _event: Any, _token: Any) -> bool:
    return True


class _PerRequestService:
    """A service that returns one distinct receipt per request.

    The existing ``FakeCommandService`` returns a single configured receipt, so
    it cannot prove two concurrent requests keep their own identity.  This port
    derives the receipt from the request itself (app/group/message id) so a
    cross-group leak would be visible in the delivered payload.
    """

    def __init__(self) -> None:
        self.requests: list[Any] = []

    async def observe_current(self, group: Any) -> Any:
        del group
        return None

    async def execute_group_command(
        self,
        request: Any,
        *,
        observation: Any = None,
        effect_check: Any = None,
    ) -> Any:
        del observation
        from .tsk278_support import projection, receipt

        self.requests.append(request)
        if effect_check is not None:
            outcome = effect_check()
            if hasattr(outcome, "__await__"):
                outcome = await outcome
            if not outcome:
                from komari_bot.plugins.komari_roulette.command_service import (
                    EffectCheckRejectedError,
                )

                raise EffectCheckRejectedError
        return receipt(
            receipt_id=f"r-{request.inbound_msg_id}",
            app_id=request.app_id,
            group_openid=request.group_openid,
            inbound_msg_id=request.inbound_msg_id,
            reply=projection("> 测试正文。"),
        )


# ---------------------------------------------------------------------------
# Lifecycle state machine
# ---------------------------------------------------------------------------


async def test_start_reaches_ready_only_after_recovery_tick() -> None:
    api = _runtime_api()
    config = ScriptedConfig()
    worker = ScriptedMaintenance()
    runtime = _runtime(config, worker)
    await runtime.start()
    state = runtime.get_state()
    assert config.initialize_calls == 1
    # The owner drives the real worker page directly: no adapter layer.
    assert worker.tick_calls == 1
    assert state.recovery_completed is True
    assert state.status is api["RouletteRuntimeStatus"].READY
    assert runtime.accepting is True
    await runtime.close()


async def test_runtime_rejects_business_before_recovery_completes() -> None:
    api = _runtime_api()
    worker = ScriptedMaintenance()
    started = asyncio.Event()
    gate = asyncio.Event()

    async def hold(_calls: int) -> None:
        started.set()
        await gate.wait()

    worker.on_tick = hold
    runtime = _runtime(ScriptedConfig(), worker)
    # Never started: no recovery has completed, so no business authority at all.
    assert runtime.accepting is False
    assert runtime.get_state().reason_code in api["RUNTIME_REASON_CODES"]
    assert worker.tick_calls == 0

    start_task = asyncio.create_task(runtime.start())
    try:
        # The startup recovery has really begun and is blocked inside the page.
        await asyncio.wait_for(started.wait(), timeout=2)
        state = runtime.get_state()
        assert state.recovery_completed is False
        assert runtime.accepting is False
        # ``await start()`` must not have completed while recovery is still in
        # flight: a merely *scheduled* tick is not a completed recovery.
        assert start_task.done() is False
        gate.set()
        await asyncio.wait_for(start_task, timeout=2)
    finally:
        gate.set()
        await cancel_and_join([start_task])

    state = runtime.get_state()
    assert state.recovery_completed is True
    assert state.status is api["RouletteRuntimeStatus"].READY
    assert runtime.accepting is True
    await runtime.close()


async def test_concurrent_starts_share_one_startup_and_recovery() -> None:
    """Two overlapping ``start`` calls must not queue a second recovery."""

    api = _runtime_api()
    config = ScriptedConfig()
    worker = ScriptedMaintenance()
    started = asyncio.Event()
    gate = asyncio.Event()

    async def hold(_calls: int) -> None:
        started.set()
        await gate.wait()

    worker.on_tick = hold
    runtime = _runtime(config, worker)
    first = asyncio.create_task(runtime.start())
    second = asyncio.create_task(runtime.start())
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        gate.set()
        await asyncio.wait_for(asyncio.gather(first, second), timeout=2)
    finally:
        gate.set()
        await cancel_and_join([first, second])

    # One config snapshot and exactly one recovery tick, not a serial repeat.
    assert config.initialize_calls == 1
    assert worker.tick_calls == 1
    assert runtime.get_state().status is api["RouletteRuntimeStatus"].READY
    assert runtime.accepting is True
    await runtime.close()


async def test_config_unavailable_reports_failed_without_running_recovery() -> None:
    api = _runtime_api()
    worker = ScriptedMaintenance()
    runtime = _runtime(ScriptedConfig(fails=True), worker)
    await runtime.start()
    state = runtime.get_state()
    assert state.status is api["RouletteRuntimeStatus"].FAILED
    assert state.reason_code == "config_unavailable"
    assert state.recovery_completed is False
    assert worker.tick_calls == 0
    assert runtime.accepting is False
    # A live read failure is classified once, not once per read.
    assert dict(runtime.snapshot().fault_counts)["config_unavailable"] == 1
    await runtime.close()


async def test_plugin_disabled_states_disabled_but_recovery_still_runs() -> None:
    api = _runtime_api()
    worker = ScriptedMaintenance()
    runtime = _runtime(ScriptedConfig(roulette_enabled=False), worker)
    await runtime.start()
    state = runtime.get_state()
    assert state.status is api["RouletteRuntimeStatus"].DISABLED
    assert state.roulette_enabled is False
    # The switch pauses *business*, not the absolute deadlines: recovery ran.
    assert worker.tick_calls == 1
    assert state.recovery_completed is True
    assert runtime.accepting is False
    assert state.reason_code == "plugin_disabled"
    await runtime.close()


async def test_transient_recovery_failure_recovers_to_ready_next_tick() -> None:
    api = _runtime_api()
    worker = ScriptedMaintenance()
    worker.tick_error = RuntimeError("recovery tick failed (transient, test port)")
    runtime = _runtime(ScriptedConfig(), worker)
    await runtime.start()
    assert runtime.get_state().status is api["RouletteRuntimeStatus"].FAILED
    assert runtime.get_state().reason_code == "recovery_failed"
    assert dict(runtime.snapshot().fault_counts)["recovery_failed"] == 1
    # Not permanently failed and no silent fallback: the next tick converges.
    worker.tick_error = None
    await runtime.run_recovery_tick()
    assert runtime.get_state().status is api["RouletteRuntimeStatus"].READY
    assert runtime.accepting is True
    await runtime.close()


async def test_recovery_tick_with_failures_does_not_report_ready() -> None:
    """A tick that counted per-group failures is not a clean recovery.

    ``RecoveryTickResult.failed`` is part of the worker contract: a scan that
    walked groups but could not settle every one of them must not be reported as
    READY.  Only a following failure-free tick may release business.
    """

    api = _runtime_api()
    worker = ScriptedMaintenance()
    worker.pages.append(clean_scan_page(advanced=0, failed=1))
    runtime = _runtime(ScriptedConfig(), worker)
    await runtime.start()
    state = runtime.get_state()
    assert state.status is api["RouletteRuntimeStatus"].FAILED
    assert state.reason_code == "recovery_failed"
    assert state.recovery_completed is False
    assert runtime.accepting is False
    assert dict(runtime.snapshot().fault_counts)["recovery_failed"] == 1

    # The next tick has no failures and converges to READY.
    await runtime.run_recovery_tick()
    assert runtime.get_state().status is api["RouletteRuntimeStatus"].READY
    assert runtime.get_state().recovery_completed is True
    assert runtime.accepting is True
    await runtime.close()


async def test_live_config_read_failure_never_keeps_stale_ready() -> None:
    """A live read failure downgrades the state, and a readable config alone is
    not enough to hand authority back without a clean recovery tick."""

    api = _runtime_api()
    config = ScriptedConfig()
    worker = ScriptedMaintenance()
    runtime = _runtime(config, worker)
    await runtime.start()
    assert runtime.get_state().status is api["RouletteRuntimeStatus"].READY

    # The live read now fails: the published state must not keep claiming READY
    # while ``roulette_enabled`` cannot actually be read.
    config.fails = True
    state = runtime.get_state()
    assert state.status is api["RouletteRuntimeStatus"].FAILED
    assert state.reason_code == "config_unavailable"
    assert state.recovery_completed is False
    assert runtime.accepting is False
    assert dict(runtime.snapshot().fault_counts)["config_unavailable"] == 1

    # A readable config alone must not flip back to READY: only a clean recovery
    # tick may release business again.
    config.fails = False
    assert runtime.get_state().status is api["RouletteRuntimeStatus"].FAILED
    assert runtime.accepting is False
    await runtime.run_recovery_tick()
    assert runtime.get_state().status is api["RouletteRuntimeStatus"].READY
    assert runtime.accepting is True
    await runtime.close()


@pytest.mark.parametrize(
    "malformed",
    [
        pytest.param(SimpleNamespace(), id="missing-failed"),
        pytest.param(SimpleNamespace(failed=True), id="bool-failed"),
        pytest.param(SimpleNamespace(failed=-1), id="negative-failed"),
        pytest.param(SimpleNamespace(failed=None), id="none-failed"),
        pytest.param(SimpleNamespace(failed="0"), id="text-failed"),
    ],
)
async def test_malformed_recovery_result_is_failed_not_success(
    malformed: object,
) -> None:
    """A tick result without a usable non-negative ``failed`` is not success.

    The worker keeps returning a real ``RecoveryTickResult`` by default; the
    malformed shapes are injected here so a runtime cannot ``getattr`` or clamp
    them into a clean recovery.
    """

    api = _runtime_api()
    worker = ScriptedMaintenance()
    worker.pages.append(malformed)
    runtime = _runtime(ScriptedConfig(), worker)
    await runtime.start()
    state = runtime.get_state()
    assert state.status is api["RouletteRuntimeStatus"].FAILED
    assert state.recovery_completed is False
    assert state.reason_code in api["RUNTIME_REASON_CODES"]
    assert runtime.accepting is False
    assert dict(runtime.snapshot().fault_counts)["recovery_failed"] == 1
    await runtime.close()


async def test_dynamic_disable_flips_live_without_restart_or_tick() -> None:
    """The plugin switch is re-read per call, not frozen at ``start()``."""

    api = _runtime_api()
    config = ScriptedConfig(roulette_enabled=True)
    worker = ScriptedMaintenance()
    runtime = _runtime(config, worker)
    await runtime.start()
    assert runtime.accepting is True

    # Live flip down: the same runtime must reject business/send immediately,
    # without a restart and without waiting for the next 60s recovery sweep.
    config.roulette_enabled = False
    assert runtime.accepting is False
    state = runtime.get_state()
    assert state.status is api["RouletteRuntimeStatus"].DISABLED
    assert state.reason_code == "plugin_disabled"
    # Reacting to the flip must not dispatch a recovery tick by itself.
    assert worker.tick_calls == 1

    # Flipping back on while recovery is failing must not short-circuit READY:
    # only a successful recovery tick releases business again.
    worker.tick_error = RuntimeError("recovery tick failed (transient, test port)")
    with suppress(RuntimeError):
        await runtime.run_recovery_tick()
    config.roulette_enabled = True
    assert runtime.accepting is False

    worker.tick_error = None
    await runtime.run_recovery_tick()
    assert runtime.accepting is True
    await runtime.close()


@PG_REQUIRED
async def test_close_blocks_new_dispatch_and_never_disposes_shared_engine() -> None:
    """Shutdown must bounded-cancel in-flight dispatch and keep the ORM engine."""

    api = _runtime_api()

    from nonebot import require

    require("nonebot_plugin_orm")

    from sqlalchemy.ext.asyncio import AsyncEngine

    from komari_bot.db.orm_connection import get_shared_orm_engine

    # Resolve the *real* process-wide engine through the single public seam, so
    # the dispose probe observes the shared engine rather than a private mapping
    # snapshot (and never a test-nailed global).
    shared_engine = await get_shared_orm_engine()
    assert isinstance(shared_engine, AsyncEngine)

    worker = ScriptedMaintenance()
    started = asyncio.Event()
    cancelled = 0

    async def block(calls: int) -> None:
        nonlocal cancelled
        if calls == 1:
            return
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled += 1
            raise

    worker.on_tick = block
    runtime = _runtime(ScriptedConfig(), worker)
    await runtime.start()
    assert runtime.accepting is True

    dispose_calls: list[int] = []
    original_dispose = AsyncEngine.dispose

    async def spy_dispose(
        engine_self: AsyncEngine, *args: Any, **kwargs: Any
    ) -> None:
        dispose_calls.append(id(engine_self))
        await original_dispose(engine_self, *args, **kwargs)

    blocked = asyncio.create_task(runtime.run_recovery_tick())
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        with patch.object(AsyncEngine, "dispose", spy_dispose):
            # A real in-flight, never-finishing recovery tick must not hang the
            # shutdown: close cancels it with a bound.
            await asyncio.wait_for(runtime.close(), timeout=2)
            assert runtime.accepting is False
            assert runtime.get_state().status is api["RouletteRuntimeStatus"].FAILED
            # Idempotent second close must still never dispose the shared engine.
            await asyncio.wait_for(runtime.close(), timeout=2)
        assert dispose_calls == []
        # The blocked dispatch was really cancelled.
        assert cancelled >= 1
        # No new dispatch after close, even for the same worker.
        calls_after_close = worker.tick_calls
        await runtime.run_recovery_tick()
        assert worker.tick_calls == calls_after_close
    finally:
        blocked.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await blocked


async def test_late_recovery_result_after_close_never_restores_ready() -> None:
    """A tick that finishes *after* ``close`` must not restore authority.

    Real workers can survive a cancellation request long enough to return a
    clean result.  That late result must not write ``READY`` /
    ``recovery_completed`` back onto a closed runtime.
    """

    api = _runtime_api()
    runtime_module = load_module(RUNTIME_MODULE)
    worker = ScriptedMaintenance()
    started = asyncio.Event()
    release_gate = asyncio.Event()
    returned = asyncio.Event()

    async def stubborn(_calls: int) -> None:
        started.set()
        try:
            await release_gate.wait()
        except asyncio.CancelledError:
            # A real worker may finish its DB transaction even after shutdown
            # asked it to stop; the runtime must not apply that late result.
            await release_gate.wait()
        returned.set()

    worker.on_tick = stubborn
    runtime = _runtime(ScriptedConfig(), worker)
    start_task = asyncio.create_task(runtime.start())
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        # Inject a short bounded wait so the real close timeout is exercised fast.
        with patch.object(runtime_module, "CLOSE_CANCEL_TIMEOUT_SECONDS", 0.05):
            await asyncio.wait_for(runtime.close(), timeout=2)
        assert runtime.accepting is False

        # The stubborn tick now completes with a clean result after close().
        release_gate.set()
        await asyncio.wait_for(returned.wait(), timeout=2)
        for _ in range(10):
            await asyncio.sleep(0)

        state = runtime.get_state()
        assert state.status is not api["RouletteRuntimeStatus"].READY
        assert state.recovery_completed is False
        assert runtime.accepting is False
    finally:
        release_gate.set()
        await cancel_and_join([start_task])


async def test_close_bounded_drains_a_round_that_ignores_cancellation() -> None:
    """``close`` must stay bounded even when a maintenance round never settles.

    The single shared bounded-cancellation mechanism applies the maintenance
    round budget (``CLOSE_ROUND_TIMEOUT_SECONDS``) to the worker's in-flight
    rounds, so a round that swallows ``CancelledError`` cannot hang shutdown.
    """

    api = _runtime_api()
    from komari_bot.plugins.komari_roulette import maintenance as maintenance_module

    worker = ScriptedMaintenance()
    runtime = _runtime(ScriptedConfig(), worker)
    await runtime.start()
    assert runtime.accepting is True

    round_started = asyncio.Event()
    release = asyncio.Event()

    async def stubborn_round() -> None:
        round_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await release.wait()

    round_task = asyncio.create_task(stubborn_round())
    worker.rounds.add(round_task)
    with patch.object(maintenance_module, "CLOSE_ROUND_TIMEOUT_SECONDS", 0.05):
        close_task = asyncio.create_task(runtime.close())
        try:
            await asyncio.wait_for(round_started.wait(), timeout=2)
            # Bounded shutdown: a stubborn round must not hang the runtime.
            await asyncio.wait_for(asyncio.shield(close_task), timeout=2)
        finally:
            release.set()
            await cancel_and_join([close_task, round_task])

    assert close_task.done()
    assert close_task.exception() is None
    assert worker.stopped is True
    assert runtime.accepting is False
    assert runtime.get_state().status is api["RouletteRuntimeStatus"].FAILED
    await runtime.close()


# ---------------------------------------------------------------------------
# Periodic entries: scan / cleanup fault classification (TSK-261)
# ---------------------------------------------------------------------------


async def test_periodic_scan_failure_is_recorded_as_scan_failed() -> None:
    """A periodic scan failure must be classified ``scan_failed``, not lost.

    The startup/initial tick failure keeps the ``recovery_failed`` code; only
    the periodic entry may report ``scan_failed``, and it must never raise out of
    the scheduled callback.
    """

    worker = ScriptedMaintenance()
    runtime = _runtime(ScriptedConfig(), worker)
    await runtime.start()
    assert dict(runtime.snapshot().fault_counts).get("recovery_failed") is None

    worker.tick_error = RuntimeError("scan page failed (test port)")
    with patch.object(
        load_module(RUNTIME_MODULE),
        "_dependencies_ready",
        _ready_dependencies,
    ):
        assert await runtime.run_scan_tick() is True

    fault_counts = dict(runtime.snapshot().fault_counts)
    assert fault_counts["scan_failed"] == 1
    assert "runtime_failed" not in fault_counts
    assert runtime.get_state().reason_code == "recovery_failed"
    await runtime.close()


async def test_periodic_scan_with_partial_page_is_recorded_as_scan_failed() -> None:
    """``failed > 0`` and a malformed page are both periodic scan faults."""

    worker = ScriptedMaintenance()
    runtime = _runtime(ScriptedConfig(), worker)
    await runtime.start()

    worker.pages.append(clean_scan_page(advanced=0, failed=2))
    with patch.object(
        load_module(RUNTIME_MODULE),
        "_dependencies_ready",
        _ready_dependencies,
    ):
        await runtime.run_scan_tick()
        worker.pages.append(SimpleNamespace(scanned="many"))
        await runtime.run_scan_tick()

    assert dict(runtime.snapshot().fault_counts)["scan_failed"] == 2
    await runtime.close()


async def test_periodic_cleanup_failure_is_recorded_as_cleanup_failed() -> None:
    """A raising retention drain must be caught, logged safely and counted."""

    worker = ScriptedMaintenance()
    runtime = _runtime(ScriptedConfig(), worker)
    await runtime.start()

    worker.cleanup_error = RuntimeError("retention drain failed (test port)")
    assert await runtime.run_cleanup() is None
    assert dict(runtime.snapshot().fault_counts)["cleanup_failed"] == 1
    # A failed run never fabricates a cleanup record.
    assert runtime.snapshot().latest_cleanup is None

    worker.cleanup_error = None
    result = await runtime.run_cleanup()
    assert result is not None
    assert runtime.snapshot().latest_cleanup == {
        "receipts_deleted": 0,
        "games_deleted": 0,
        "results_deleted": 0,
        "more_pending": False,
    }
    await runtime.close()


async def _ready_dependencies() -> bool:
    return True


# ---------------------------------------------------------------------------
# Explicit per-call interface for the existing callbacks
# ---------------------------------------------------------------------------


async def test_handler_send_gate_receives_the_per_call_request() -> None:
    """The handler's send gate must be resolved per delivered command."""

    from komari_bot.plugins.komari_roulette.qq.handler import RouletteQQHandler

    from .tsk278_support import (
        FakeCommandService,
        FakeDelivery,
        FakeQQBot,
        admission_state,
        business_token,
        make_group_at_event,
        projection,
        receipt,
    )

    seen: list[Any] = []

    def send_gate(command_request: Any) -> bool:
        seen.append(command_request)
        return True

    service = FakeCommandService()
    service.receipt = receipt(reply=projection("> 测试正文。"))
    handler = RouletteQQHandler(
        service=service,
        delivery=FakeDelivery(),
        business_gate=_allow_business,
        send_gate=send_gate,
    )
    event = make_group_at_event("/轮盘 开枪")
    token = business_token()
    await handler.handle(FakeQQBot(), event, state=admission_state(token=token))
    assert [entry.inbound_msg_id for entry in seen] == ["msg-1"]
    assert [entry.group_openid for entry in seen] == [event.group_openid]


async def test_concurrent_send_gates_resolve_their_own_request() -> None:
    """Two interleaved handler dispatches must not share a send gate decision."""

    from komari_bot.plugins.komari_roulette.qq.handler import RouletteQQHandler

    from .tsk278_support import (
        FakeDelivery,
        FakeQQBot,
        admission_state,
        business_token,
        make_group_at_event,
    )

    service = _PerRequestService()
    delivery = FakeDelivery()
    revoked_group = "tsk279-group-revoked"
    observed: dict[str, str] = {}

    def send_gate(command_request: Any) -> bool:
        recorded = observed.setdefault(
            command_request.group_openid,
            command_request.inbound_msg_id,
        )
        assert recorded == command_request.inbound_msg_id
        return command_request.group_openid != revoked_group

    handler = RouletteQQHandler(
        service=service,
        delivery=delivery,
        business_gate=_allow_business,
        send_gate=send_gate,
    )
    barrier = asyncio.Barrier(2)

    async def run(group: str, member: str, message_id: str) -> Any | None:
        event = make_group_at_event(
            "/轮盘 开枪",
            message_id=message_id,
            group_openid=group,
            member_openid=member,
        )
        token = business_token(
            group_openid=group,
            member_openid=member,
            qq_message_id=message_id,
        )
        await barrier.wait()
        return await handler.handle(
            FakeQQBot(), event, state=admission_state(token=token)
        )

    await asyncio.gather(
        run("tsk279-group-allowed", "tsk279-member-1", "msg-1"),
        run(revoked_group, "tsk279-member-2", "msg-2"),
    )
    assert observed == {
        "tsk279-group-allowed": "msg-1",
        revoked_group: "msg-2",
    }
    # Each request's receipt keeps its own group/message; only the allowed one is
    # delivered.  A shared "current" gate would have delivered the wrong receipt.
    delivered = [entry[0] for entry in delivery.deliver_calls]
    assert [item.group_openid for item in delivered] == ["tsk279-group-allowed"]
    assert [item.inbound_msg_id for item in delivered] == ["msg-1"]
    assert [item.receipt_id for item in delivered] == ["r-msg-1"]


@pytest.fixture
async def harness() -> AsyncIterator[Tsk279Harness]:
    async for current in harness_fixture_body():
        yield current


@PG_REQUIRED
async def test_delivery_runtime_check_receives_the_per_call_receipt(
    harness: Tsk279Harness,
) -> None:
    """The delivery runtime recheck must see the receipt it is about to send."""

    from komari_bot.plugins.komari_roulette.qq.delivery import (
        DeliveryOutcome,
        RouletteDelivery,
    )

    from .command_support import CountingRandom

    class RecordingSender:
        def __init__(self) -> None:
            self.sent: list[dict[str, Any]] = []

        async def send_to_group(
            self,
            group_openid: str,
            message: Any,
            *,
            msg_id: str | None = None,
            msg_seq: int | None = None,
        ) -> Any:
            self.sent.append(
                {
                    "group_openid": group_openid,
                    "message": message,
                    "msg_id": msg_id,
                    "msg_seq": msg_seq,
                }
            )
            return SimpleNamespace(id=f"platform-{len(self.sent)}")

    service = service_for(harness, random_source=CountingRandom())
    sender = RecordingSender()
    async with AsyncExitStack() as stack:
        scopes = []
        receipts = []
        for tag in ("allowed", "revoked"):
            current = await stack.enter_async_context(
                harness.scope(f"percall-{tag}")
            )
            scopes.append(current)
            await seed_binding(harness.binding_manager, current, 1)
            receipts.append(
                await create_waiting(service, current, message_id=f"pc-{tag}")
            )

        revoked_group = scopes[1].group_openid

        def runtime_check(command_receipt: Any) -> bool:
            # Per-call decision: this receipt's own group decides, nothing global.
            return command_receipt.group_openid != revoked_group

        delivery = RouletteDelivery(
            service,
            runtime_check=runtime_check,
            payload_builder=lambda command_receipt: command_receipt.reply.body,
        )
        barrier = asyncio.Barrier(2)

        async def deliver(command_receipt: Any) -> Any:
            await barrier.wait()
            return await delivery.deliver(command_receipt, sender)

        allowed, revoked = await asyncio.gather(
            deliver(receipts[0]),
            deliver(receipts[1]),
        )
    assert allowed is DeliveryOutcome.DELIVERED
    assert revoked is DeliveryOutcome.NOT_DELIVERED
    # The delivered payload must belong to the allowed group/receipt, and it must
    # answer the original inbound message (no cross-group msg_id).
    assert len(sender.sent) == 1
    sent = sender.sent[0]
    assert sent["group_openid"] == scopes[0].group_openid
    assert sent["msg_id"] == receipts[0].inbound_msg_id
    assert sent["msg_seq"] == 1
    assert sent["message"] == receipts[0].reply.body


# ---------------------------------------------------------------------------
# Real ConfigManager + real PG: the live flip is not a fake field mutation
# ---------------------------------------------------------------------------


async def _delete_roulette_config(harness: Tsk279Harness) -> None:
    async with harness.engine.begin() as connection:
        await connection.execute(text("DELETE FROM komari_roulette_config WHERE id = 1"))


@PG_REQUIRED
async def test_real_config_manager_read_api_supports_live_flip(
    harness: Tsk279Harness,
) -> None:
    """Old-API probe: the fixture the live-flip RED depends on really works."""

    from komari_bot.plugins.config_manager.manager import ConfigManager
    from komari_bot.plugins.komari_roulette.config_schema import DynamicConfigSchema

    await _delete_roulette_config(harness)
    manager = ConfigManager("komari_roulette", DynamicConfigSchema)
    try:
        initial = cast("DynamicConfigSchema", await manager.initialize_async())
        assert initial.roulette_enabled is False
        await manager.update_field_async("roulette_enabled", value=True)
        enabled = cast("DynamicConfigSchema", await manager.get_async())
        assert enabled.roulette_enabled is True
        assert cast("DynamicConfigSchema", manager.get()).roulette_enabled is True
        await manager.update_field_async("roulette_enabled", value=False)
        disabled = cast("DynamicConfigSchema", await manager.get_async())
        assert disabled.roulette_enabled is False
        assert cast("DynamicConfigSchema", manager.get()).roulette_enabled is False
    finally:
        await _delete_roulette_config(harness)


@PG_REQUIRED
async def test_real_config_manager_live_flip_denies_business_and_keeps_maintenance(
    harness: Tsk279Harness,
) -> None:
    """A persisted config flip is read live; recovery keeps running meanwhile."""

    api = _runtime_api()
    from komari_bot.plugins.config_manager.manager import ConfigManager
    from komari_bot.plugins.komari_roulette.config_schema import DynamicConfigSchema
    from komari_bot.plugins.komari_roulette.maintenance import RouletteMaintenance

    await _delete_roulette_config(harness)
    manager = ConfigManager("komari_roulette", DynamicConfigSchema)
    try:
        await manager.initialize_async()
        await manager.update_field_async("roulette_enabled", value=True)
        async with harness.scope("dyn-flip") as current:
            await seed_binding(harness.binding_manager, current, 1)
            service = service_for(harness, random_source=CountingRandom())
            await create_waiting(service, current)
            before = await current_game_row(harness.session_factory, current)
            assert before is not None
            dispatched: list[str] = []

            class RealWorker(RouletteMaintenance):
                """The real worker, with the page count observed by the case."""

                async def advance_due(self) -> RecoveryTickResult:  # type: ignore[override]
                    dispatched.append("tick")
                    outcome = await service.advance_expired(current.group)
                    return RecoveryTickResult(
                        scanned=1,
                        advanced=1 if outcome.changed else 0,
                        skipped_restricted=0,
                        failed=0,
                    )

            maintenance = RealWorker(
                session_factory=harness.session_factory,
                service=service,
                admission=lambda _app, _group: True,
            )
            runtime = build_runtime(
                config_manager=manager,
                maintenance=maintenance,
                session_factory=harness.session_factory,
            )
            await runtime.start()
            # ``await start()`` means the first recovery tick really completed —
            # not merely that one was dispatched.
            assert dispatched == ["tick"]
            assert runtime.get_state().status is api["RouletteRuntimeStatus"].READY
            assert runtime.accepting is True

            # Flip the *persisted* config through the real manager: authority must
            # follow immediately, with no restart and no recovery tick needed.
            await manager.update_field_async("roulette_enabled", value=False)
            assert runtime.accepting is False
            disabled = runtime.get_state()
            assert disabled.status is api["RouletteRuntimeStatus"].DISABLED
            assert disabled.reason_code == "plugin_disabled"

            # Disabling business neither stops the absolute recovery sweep nor
            # extends an existing deadline: a fresh explicit tick still runs.
            await runtime.run_recovery_tick()
            assert dispatched == ["tick", "tick"]
            after = await current_game_row(harness.session_factory, current)
            assert after is not None
            assert after["lifecycle"] == "waiting"
            assert after["waiting_expires_at"] == before["waiting_expires_at"]
            assert after["state_revision"] == before["state_revision"]
            await runtime.close()
    finally:
        await _delete_roulette_config(harness)


# ---------------------------------------------------------------------------
# Delivery boundary: cancelled send keeps PENDING + wins, unsent is rejected
# ---------------------------------------------------------------------------


@PG_REQUIRED
async def test_delivery_cancel_keeps_pending_and_wins_but_unsent_is_rejected(
    harness: Tsk279Harness,
) -> None:
    from komari_bot.plugins.komari_roulette.qq.delivery import (
        DeliveryOutcome,
        RouletteDelivery,
    )

    service = service_for(harness, random_source=CountingRandom())

    class CancellingSender:
        def __init__(self) -> None:
            self.calls = 0

        async def send_to_group(
            self,
            group_openid: str,
            message: Any,
            *,
            msg_id: str | None = None,
            msg_seq: int | None = None,
        ) -> Any:
            del message, msg_id, msg_seq
            self.calls += 1
            assert group_openid
            raise asyncio.CancelledError

    async with harness.scope("cancel-pending") as current:
        members = await seed_players(harness.binding_manager, current, 2)
        await create_waiting(service, current)
        await join_player(service, current, members[1], "cp-join")
        await start_game(service, current, members[0], "cp-start")
        row = await current_game_row(harness.session_factory, current)
        assert row is not None
        terminal = await service.execute_group_command(
            request(
                current,
                "cp-forfeit",
                command_factory("forfeit"),
                member_openid=members[0],
            ),
            observation=observation(
                game_id=str(row["game_id"]),
                state_revision=int(row["state_revision"]),
                turn_seq=int(row["turn_seq"]),
            ),
        )
        assert terminal.result_code == "forfeited"

        sender = CancellingSender()
        delivery = RouletteDelivery(
            service,
            payload_builder=lambda command_receipt: command_receipt.reply.body,
        )
        with pytest.raises(asyncio.CancelledError):
            await delivery.deliver(terminal, sender)
        assert sender.calls == 1

        async with harness.session_factory() as session:
            state = await session.scalar(
                text(
                    "SELECT state FROM komari_roulette_fulfillments "
                    "WHERE receipt_id = :receipt_id"
                ),
                {"receipt_id": terminal.receipt_id},
            )
            wins = await session.scalar(
                text(
                    "SELECT wins FROM komari_roulette_leaderboard "
                    "WHERE app_id = :app_id AND group_openid = :group_openid"
                ),
                {
                    "app_id": current.app_id,
                    "group_openid": current.group_openid,
                },
            )
        # A send that already started but was cancelled must stay PENDING and the
        # committed win must not be rolled back.
        assert state == "PENDING_CONFIRMATION"
        assert int(wins or 0) == 1

    class RecordingSender:
        def __init__(self) -> None:
            self.calls = 0

        async def send_to_group(
            self,
            group_openid: str,
            message: Any,
            *,
            msg_id: str | None = None,
            msg_seq: int | None = None,
        ) -> Any:
            del group_openid, message, msg_id, msg_seq
            self.calls += 1
            return SimpleNamespace(id="never-sent")

    # A receipt that never reached the network is a pre-send rejection: zero
    # network calls and the claim converges to NOT_DELIVERED.
    async with harness.scope("reject-unsent") as current:
        await seed_binding(harness.binding_manager, current, 1)
        pending = await create_waiting(service, current, message_id="unsent-1")
        sender = RecordingSender()
        delivery = RouletteDelivery(
            service,
            runtime_check=lambda _receipt: False,
            payload_builder=lambda command_receipt: command_receipt.reply.body,
        )
        outcome = await delivery.deliver(pending, sender)
        assert outcome is DeliveryOutcome.NOT_DELIVERED
        assert sender.calls == 0
        async with harness.session_factory() as session:
            state = await session.scalar(
                text(
                    "SELECT state FROM komari_roulette_fulfillments "
                    "WHERE receipt_id = :receipt_id"
                ),
                {"receipt_id": pending.receipt_id},
            )
        assert state == "NOT_DELIVERED"
