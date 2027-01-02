"""Real-PG support and typed request factories for TSK-276 tests."""

from __future__ import annotations

import os
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    async_sessionmaker,
    create_async_engine,
)

from komari_bot.db.group_transaction_locks import lock_group_scope
from komari_bot.plugins.komari_roulette.command_service import (
    CanonicalCommand,
    CommandReceipt,
    CommandRequest,
    Observation,
    ReplyProjection,
    ReplyProjectionContext,
    RouletteCommandService,
)
from komari_bot.plugins.komari_roulette.domain import (
    ChamberKind,
    GroupRef,
    ItemType,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Mapping

    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

    from komari_bot.plugins.character_binding.manager import CharacterBindingManager
    from komari_bot.plugins.komari_roulette.domain import RandomSource


POSTGRES_URL = os.getenv("KOMARI_TEST_POSTGRES_URL", "")
SQLALCHEMY_URL = os.getenv("SQLALCHEMY_DATABASE_URL", "")
PG_REQUIRED = pytest.mark.skipif(
    not POSTGRES_URL,
    reason="未设置 KOMARI_TEST_POSTGRES_URL，不能执行 TSK-276 真实 PG 测试",
)


@dataclass(frozen=True, slots=True)
class Scope:
    """A unique app/group/member scope for one test."""

    app_id: str
    group_openid: str
    member_openid: str

    @property
    def group(self) -> GroupRef:
        return GroupRef(app_id=self.app_id, group_openid=self.group_openid)


def scope(tag: str = "command") -> Scope:
    suffix = f"{tag}-{uuid4().hex}"
    return Scope(
        app_id=f"tsk276-app-{suffix}",
        group_openid=f"tsk276-group-{suffix}",
        member_openid=f"tsk276-member-{suffix}",
    )


def member_id(current: Scope, number: int) -> str:
    if number == 1:
        return current.member_openid
    return f"{current.member_openid}-{number}"


async def seed_binding(
    manager: CharacterBindingManager,
    current: Scope,
    number: int,
    *,
    name: str | None = None,
) -> str:
    """Seed only test setup through the existing 271 manager seam."""

    member_openid = member_id(current, number)
    bind = manager.bind_group_member
    await bind(
        app_id=current.app_id,
        group_id=f"qq-group-{current.group_openid}",
        group_openid=current.group_openid,
        member_qq=f"qq-{member_openid}",
        member_openid=member_openid,
        character_name=name or f"Seat {number}",
        bot_self_id="tsk276-test-bot",
    )
    return member_openid


def request(
    current: Scope,
    message_id: str,
    command: CanonicalCommand,
    *,
    member_openid: str | None = None,
    mention_count: int = 1,
) -> CommandRequest:
    """Build a request only from parsed, protocol-scoped values."""

    return CommandRequest(
        app_id=current.app_id,
        group_openid=current.group_openid,
        inbound_msg_id=message_id,
        member_openid=member_openid or current.member_openid,
        command=command,
        target_mention_count=mention_count,
    )


def observation(
    *,
    game_id: str,
    state_revision: int,
    turn_seq: int,
) -> Observation:
    return Observation(
        game_id=game_id,
        state_revision=state_revision,
        turn_seq=turn_seq,
    )


async def create_engine_and_factory() -> AsyncIterator[
    tuple[AsyncEngine, async_sessionmaker[AsyncSession]]
]:
    """Yield a real PostgreSQL engine and a caller-owned session factory."""

    if not POSTGRES_URL or not SQLALCHEMY_URL:
        pytest.skip("TSK-276 需要真实 PG 与 SQLAlchemy DSN")
    engine = create_async_engine(
        SQLALCHEMY_URL,
        pool_pre_ping=True,
        pool_size=4,
        max_overflow=4,
    )
    try:
        yield engine, async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


async def delete_scope(engine: AsyncEngine, current: Scope) -> None:
    """Best-effort cleanup after a test; missing 0020 tables remain a RED signal."""

    params = {
        "app_id": current.app_id,
        "group_openid": current.group_openid,
    }
    for statement in (
        "DELETE FROM komari_roulette_fulfillments "
        "WHERE receipt_id IN (SELECT receipt_id "
        "FROM komari_roulette_command_receipts "
        "WHERE app_id = :app_id AND group_openid = :group_openid)",
        "DELETE FROM komari_roulette_command_receipts "
        "WHERE app_id = :app_id AND group_openid = :group_openid",
        "DELETE FROM komari_roulette_result_players "
        "WHERE game_id IN (SELECT game_id FROM komari_roulette_games "
        "WHERE app_id = :app_id AND group_openid = :group_openid)",
        "DELETE FROM komari_roulette_results "
        "WHERE app_id = :app_id AND group_openid = :group_openid",
        "DELETE FROM komari_roulette_players "
        "WHERE game_id IN (SELECT game_id FROM komari_roulette_games "
        "WHERE app_id = :app_id AND group_openid = :group_openid)",
        "DELETE FROM komari_roulette_games "
        "WHERE app_id = :app_id AND group_openid = :group_openid",
        "DELETE FROM komari_roulette_leaderboard "
        "WHERE app_id = :app_id AND group_openid = :group_openid",
    ):
        async with engine.begin() as connection:
            with suppress(Exception):
                await connection.execute(text(statement), params)


async def count_rows(
    session: AsyncSession,
    table: str,
    current: Scope,
) -> int:
    """Count rows in one of the fixed TSK-276/275 tables."""

    allowed = {
        "komari_roulette_command_receipts",
        "komari_roulette_fulfillments",
        "komari_roulette_games",
        "komari_roulette_results",
        "komari_roulette_leaderboard",
    }
    if table not in allowed:
        raise ValueError(table)
    if table == "komari_roulette_fulfillments":
        statement = (
            "SELECT count(*) FROM komari_roulette_fulfillments AS f "
            "JOIN komari_roulette_command_receipts AS r "
            "ON r.receipt_id = f.receipt_id "
            "WHERE r.app_id = :app_id AND r.group_openid = :group_openid"
        )
    else:
        statement = (
            f"SELECT count(*) FROM {table} "
            "WHERE app_id = :app_id AND group_openid = :group_openid"
        )
    return int(
        await session.scalar(
            text(statement),
            {
                "app_id": current.app_id,
                "group_openid": current.group_openid,
            },
        )
        or 0
    )


async def hold_group_lock(
    session: AsyncSession,
    current: Scope,
) -> None:
    """Acquire the same shared lock used by roulette and binding services."""

    await lock_group_scope(
        session,
        app_id=current.app_id,
        group_openid=current.group_openid,
    )


def command_factory(name: str, **params: object) -> CanonicalCommand:
    """Use the typed command factory while keeping raw QQ text out of tests."""

    factory: Callable[..., CanonicalCommand] = getattr(CanonicalCommand, name)
    return factory(**params)


@dataclass(frozen=True, slots=True)
class Harness:
    engine: AsyncEngine
    session_factory: async_sessionmaker[AsyncSession]
    binding_manager: CharacterBindingManager


class CountingProjector:
    """Deterministic projector that exposes only the public reply context."""

    def __init__(self, *, metadata: Mapping[str, str | int | bool] | None = None) -> None:
        self.calls = 0
        self.contexts: list[str] = []
        self.context_objects: list[ReplyProjectionContext] = []
        self.metadata = dict(metadata or {})

    def __call__(self, context: ReplyProjectionContext) -> ReplyProjection:
        self.calls += 1
        self.contexts.append(repr(context))
        self.context_objects.append(context)
        metadata = {"projector_call": self.calls, **self.metadata}
        return ReplyProjection(
            body="冻结安全回复",
            metadata=metadata,
        )


def service_for(
    harness: Harness,
    *,
    projector: CountingProjector | None = None,
    random_source: RandomSource | None = None,
) -> RouletteCommandService:
    reply_projector = projector or CountingProjector()
    if random_source is None:
        return RouletteCommandService(
            session_factory=harness.session_factory,
            reply_projector=reply_projector,
        )
    return RouletteCommandService(
        session_factory=harness.session_factory,
        reply_projector=reply_projector,
        random_source=random_source,
    )


class CountingRandom:
    def __init__(self) -> None:
        self.chamber_calls = 0
        self.item_calls = 0

    def chamber_order(
        self,
        live_count: int,
        blank_count: int,
    ) -> tuple[ChamberKind, ...]:
        self.chamber_calls += 1
        assert (live_count, blank_count) == (2, 4)
        return (
            ChamberKind.BLANK,
            ChamberKind.BLANK,
            ChamberKind.LIVE,
            ChamberKind.BLANK,
            ChamberKind.LIVE,
            ChamberKind.BLANK,
        )

    def weighted_item(self, weights: Mapping[ItemType, int]) -> ItemType:
        self.item_calls += 1
        del weights
        return ItemType.BEER


async def seed_players(
    manager: CharacterBindingManager,
    current: Scope,
    count: int,
) -> tuple[str, ...]:
    return tuple(
        [
            await seed_binding(manager, current, number)
            for number in range(1, count + 1)
        ]
    )


async def create_waiting(
    service: RouletteCommandService,
    current: Scope,
    *,
    message_id: str = "create-1",
    member_openid: str | None = None,
) -> CommandReceipt:
    return await service.execute_group_command(
        request(
            current,
            message_id,
            command_factory("create"),
            member_openid=member_openid,
        )
    )


async def join_player(
    service: RouletteCommandService,
    current: Scope,
    member_openid: str,
    message_id: str,
) -> CommandReceipt:
    return await service.execute_group_command(
        request(
            current,
            message_id,
            command_factory("join"),
            member_openid=member_openid,
        )
    )


async def start_game(
    service: RouletteCommandService,
    current: Scope,
    member_openid: str,
    message_id: str = "start-1",
) -> CommandReceipt:
    return await service.execute_group_command(
        request(
            current,
            message_id,
            command_factory("start"),
            member_openid=member_openid,
        )
    )


async def current_game_row(
    session_factory: async_sessionmaker[AsyncSession],
    current: Scope,
) -> Mapping[str, Any] | None:
    async with session_factory() as session:
        row = (
            await session.execute(
                text(
                    "SELECT game_id, lifecycle, state_revision, turn_seq, "
                    "chamber_revision, current_player_seq, waiting_expires_at, "
                    "turn_deadline_at, "
                    "ordered_chamber, pending_rewards "
                    "FROM komari_roulette_games "
                    "WHERE app_id = :app_id AND group_openid = :group_openid "
                    "ORDER BY created_at DESC LIMIT 1"
                ),
                {
                    "app_id": current.app_id,
                    "group_openid": current.group_openid,
                },
            )
        ).mappings().first()
        return dict(row) if row is not None else None
