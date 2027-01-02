"""TSK-267: the delivery credential window, straight against the service.

These four cases are the *store* contract behind one-shot delivery: the claim
and the pre-send recheck must both judge the 5-minute credential window from the
PostgreSQL clock, after the row lock is taken, never from a local ``now``.  The
QQ lane itself (every gate, every delivery exit, the pinned order and the ADR-0013
payload) is covered end to end in ``test_tsk278_adapter_pg.py``.
"""

from __future__ import annotations

import asyncio
import sys
from contextlib import suppress
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import text

from komari_bot.plugins.character_binding.manager import CharacterBindingManager
from komari_bot.plugins.komari_roulette.command_service import (
    FulfillmentState,
    RouletteCommandService,
)
from tests.pg_support import backend_pid, reset_shared_orm_engine, wait_for_blocked

from .command_support import (
    PG_REQUIRED,
    CountingProjector,
    CountingRandom,
    Scope,
    command_factory,
    create_engine_and_factory,
    create_waiting,
    delete_scope,
    join_player,
    request,
    scope,
    seed_binding,
    seed_players,
    start_game,
)
from .tsk279_support import delete_binding_scope

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

pytestmark = [PG_REQUIRED]


def _tracking_scope_factory(
    real_scope: Callable[[str], Scope],
) -> tuple[list[Scope], Callable[[str], Scope]]:
    """Record every scope a case creates so teardown deletes its own rows."""

    created: list[Scope] = []

    def tracking_scope(tag: str = "command") -> Scope:
        current = real_scope(tag)
        created.append(current)
        return current

    return created, tracking_scope


@pytest.fixture
async def harness(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[
    tuple[AsyncEngine, async_sessionmaker[AsyncSession], CharacterBindingManager]
]:
    async for engine, session_factory in create_engine_and_factory():
        await reset_shared_orm_engine()
        manager = CharacterBindingManager()
        await manager.initialize()
        created, tracking_scope = _tracking_scope_factory(scope)
        monkeypatch.setattr(sys.modules[__name__], "scope", tracking_scope)
        try:
            yield engine, session_factory, manager
        finally:
            with suppress(Exception):
                await manager.close()
            await reset_shared_orm_engine()
            for current_scope in created:
                with suppress(Exception):
                    await delete_scope(engine, current_scope)
                with suppress(Exception):
                    await delete_binding_scope(engine, current_scope)


def _service(
    session_factory: async_sessionmaker[AsyncSession],
) -> RouletteCommandService:
    return RouletteCommandService(
        session_factory=session_factory,
        reply_projector=CountingProjector(metadata={"keyboard": '{"rows": []}'}),
        random_source=CountingRandom(),
    )


async def _receipt_age_seconds(
    session_factory: async_sessionmaker[AsyncSession],
    receipt_id: str,
) -> float:
    async with session_factory() as session:
        age = await session.scalar(
            text(
                "SELECT EXTRACT(EPOCH FROM (clock_timestamp() - created_at)) "
                "FROM komari_roulette_command_receipts "
                "WHERE receipt_id = :receipt_id"
            ),
            {"receipt_id": receipt_id},
        )
    assert age is not None
    return float(age)


async def _age_receipt_seconds(
    session_factory: async_sessionmaker[AsyncSession],
    receipt_id: str,
    seconds: float,
) -> None:
    """Backdate the receipt inside the DB so the real clock sees the new age."""

    async with session_factory() as session:
        await session.execute(
            text(
                "UPDATE komari_roulette_command_receipts "
                "SET created_at = clock_timestamp() - make_interval(secs => :secs) "
                "WHERE receipt_id = :receipt_id"
            ),
            {"receipt_id": receipt_id, "secs": seconds},
        )
        await session.commit()


async def _fulfillment_state(
    session_factory: async_sessionmaker[AsyncSession],
    receipt_id: str,
) -> str | None:
    async with session_factory() as session:
        value = await session.scalar(
            text(
                "SELECT state FROM komari_roulette_fulfillments "
                "WHERE receipt_id = :receipt_id"
            ),
            {"receipt_id": receipt_id},
        )
    return None if value is None else str(value)


# ---------------------------------------------------------------------------
# Lazy advancement must not turn a leaderboard query into a leaderboard
# ---------------------------------------------------------------------------


@PG_REQUIRED
async def test_leaderboard_after_self_expiry_is_not_leaderboard(
    harness: tuple[
        AsyncEngine,
        async_sessionmaker[AsyncSession],
        CharacterBindingManager,
    ],
) -> None:
    """TSK-266 10.2：排行榜查询惰性推进到期；若查询者正是被推进超时的原当前玩家，
    本票必须返回超时结果（turn_expired + 轮转/终局），不得追加排行榜。"""
    _engine, session_factory, manager = harness
    current = scope("tsk278-leaderboard-suppress")
    members = await seed_players(manager, current, 2)
    projector = CountingProjector(metadata={"keyboard": '{"rows": []}'})
    service = RouletteCommandService(
        session_factory=session_factory,
        reply_projector=projector,
        random_source=CountingRandom(),
    )
    await create_waiting(service, current)
    await join_player(service, current, members[1], "join-2")
    await start_game(service, current, members[0])

    async with session_factory() as session:
        await session.execute(
            text(
                "UPDATE komari_roulette_games "
                "SET turn_deadline_at = NOW() - INTERVAL '1 minute' "
                "WHERE app_id = :app_id AND group_openid = :group_openid"
            ),
            {
                "app_id": current.app_id,
                "group_openid": current.group_openid,
            },
        )
        await session.commit()

    suppressed = await service.execute_group_command(
        request(
            current,
            "leaderboard-self",
            command_factory("leaderboard"),
            member_openid=members[0],
        )
    )
    assert suppressed.result_code == "turn_expired"
    context = projector.context_objects[-1]
    assert context.result_code == "turn_expired"
    assert context.details.get("eliminated_reason") == "timeout"
    assert context.winner_group_wins == 1

    shown = await service.execute_group_command(
        request(
            current,
            "leaderboard-other",
            command_factory("leaderboard"),
            member_openid=members[1],
        )
    )
    assert shown.result_code == "leaderboard"
    assert projector.context_objects[-1].result_code == "leaderboard"


# ---------------------------------------------------------------------------
# The pre-send recheck and the claim both read the DB clock
# ---------------------------------------------------------------------------


@PG_REQUIRED
async def test_window_recheck_reads_the_db_clock(
    harness: tuple[
        AsyncEngine,
        async_sessionmaker[AsyncSession],
        CharacterBindingManager,
    ],
) -> None:
    """In-window claim ⇒ True; after DB-only ageing > 300s ⇒ False (no sleep)."""

    _engine, session_factory, manager = harness
    current = scope("tsk278-window-recheck-dbclock")
    await seed_binding(manager, current, 1)
    service = _service(session_factory)
    real_receipt = await create_waiting(service, current)

    claim = await service.claim_fulfillment(real_receipt.receipt_id)
    assert claim is not None
    assert claim.state is FulfillmentState.PENDING_CONFIRMATION
    assert await service.check_fulfillment_window(claim) is True

    await _age_receipt_seconds(session_factory, real_receipt.receipt_id, 301)
    assert await service.check_fulfillment_window(claim) is False


@PG_REQUIRED
async def test_window_recheck_takes_the_db_clock_after_the_lock_wait(
    harness: tuple[
        AsyncEngine,
        async_sessionmaker[AsyncSession],
        CharacterBindingManager,
    ],
) -> None:
    """A lock wait across the 300s edge must be judged at lock-release time.

    The blocker only takes ``FOR UPDATE`` and changes nothing (so no EPQ
    re-evaluation); a recheck that computed the age *before* waiting would see
    ~299s and wrongly allow the send while the real age is ~301s.
    """

    _engine, session_factory, manager = harness
    current = scope("tsk278-window-lock-wait")
    await seed_binding(manager, current, 1)
    service = _service(session_factory)
    real_receipt = await create_waiting(service, current)
    await _age_receipt_seconds(session_factory, real_receipt.receipt_id, 299)

    claim = await service.claim_fulfillment(real_receipt.receipt_id)
    assert claim is not None
    assert claim.state is FulfillmentState.PENDING_CONFIRMATION

    async with session_factory() as blocker:
        blocker_pid = await backend_pid(blocker)
        await blocker.execute(
            text(
                "SELECT receipt_id FROM komari_roulette_fulfillments "
                "WHERE receipt_id = :receipt_id FOR UPDATE"
            ),
            {"receipt_id": real_receipt.receipt_id},
        )
        task = asyncio.create_task(service.check_fulfillment_window(claim))
        try:
            await wait_for_blocked(session_factory, blocker_pid)
            await asyncio.sleep(2.0)  # real lock wait: 299s → ~301s
            await blocker.rollback()
            allowed = await asyncio.wait_for(task, timeout=5)
        finally:
            if not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task
            with suppress(Exception):
                await blocker.rollback()

    assert allowed is False


@PG_REQUIRED
async def test_claim_takes_the_db_clock_after_the_lock_wait(
    harness: tuple[
        AsyncEngine,
        async_sessionmaker[AsyncSession],
        CharacterBindingManager,
    ],
) -> None:
    """The claim itself must converge to NOT_DELIVERED when the lock wait crossed.

    Same SQL as the pre-send recheck: a claim that evaluated the age before the
    lock would release a ``PENDING_CONFIRMATION`` claim at ~299s; the correct
    behaviour is to read the DB clock after the lock and converge atomically.
    """

    _engine, session_factory, manager = harness
    current = scope("tsk278-claim-lock-wait")
    await seed_binding(manager, current, 1)
    service = _service(session_factory)
    real_receipt = await create_waiting(service, current)
    await _age_receipt_seconds(session_factory, real_receipt.receipt_id, 299)

    async with session_factory() as blocker:
        blocker_pid = await backend_pid(blocker)
        await blocker.execute(
            text(
                "SELECT receipt_id FROM komari_roulette_fulfillments "
                "WHERE receipt_id = :receipt_id FOR UPDATE"
            ),
            {"receipt_id": real_receipt.receipt_id},
        )
        task = asyncio.create_task(service.claim_fulfillment(real_receipt.receipt_id))
        try:
            await wait_for_blocked(session_factory, blocker_pid)
            await asyncio.sleep(2.0)
            await blocker.rollback()
            claim = await asyncio.wait_for(task, timeout=5)
        finally:
            if not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task
            with suppress(Exception):
                await blocker.rollback()

    assert claim is not None
    assert claim.state is FulfillmentState.NOT_DELIVERED
    assert (
        await _fulfillment_state(session_factory, real_receipt.receipt_id)
        == "NOT_DELIVERED"
    )


@PG_REQUIRED
async def test_receipt_age_is_measured_on_the_db_clock(
    harness: tuple[
        AsyncEngine,
        async_sessionmaker[AsyncSession],
        CharacterBindingManager,
    ],
) -> None:
    """The fixture itself is real: ageing in PG moves the measured age."""

    _engine, session_factory, manager = harness
    current = scope("tsk278-age")
    await seed_binding(manager, current, 1)
    service = _service(session_factory)
    real_receipt = await create_waiting(service, current)
    assert await _receipt_age_seconds(session_factory, real_receipt.receipt_id) < 300

    await _age_receipt_seconds(session_factory, real_receipt.receipt_id, 301)
    assert await _receipt_age_seconds(session_factory, real_receipt.receipt_id) >= 300


def test_fulfillment_states_are_the_closed_set() -> None:
    assert {state.value for state in FulfillmentState} == {
        "NOT_STARTED",
        "PENDING_CONFIRMATION",
        "DELIVERED",
        "NOT_DELIVERED",
    }
