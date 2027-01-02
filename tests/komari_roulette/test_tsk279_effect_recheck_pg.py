"""TSK-279 Stage-C1 / TSK-267: post-lock domain effect recheck + per-call authority.

AC4: ``execute_group_command`` takes a per-call ``effect_check`` (mirroring the
existing ``advance_expired`` seam).  A ``False`` answer settles as a dedicated
safe-rejection control flow that the QQ adapter silently absorbs - **no receipt,
no state mutation, no fulfillment** - and the gate is evaluated *after* the
group advisory lock is held.  Other business / storage errors still propagate.

AC5: the deep QQ adapter re-checks the *original* ``token`` at every authority
point (front door, under the group lock, and after the claim); authority is
never re-minted from the receipt and never shared across concurrent groups.

The case-level gateway here is the real ``RouletteRuntime`` + real
``RouletteCommandService``; the post-claim delivery exits themselves (R9/R10/
R11/R12, the pinned order and the ADR-0013 payload) are pinned in
``test_tsk278_adapter_pg.py``.
"""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, suppress
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

import pytest
from sqlalchemy import text

from tests.pg_support import backend_pid, wait_for_blocked

from .command_support import (
    PG_REQUIRED,
    CountingProjector,
    CountingRandom,
    command_factory,
    create_waiting,
    current_game_row,
    hold_group_lock,
    join_player,
    request,
    seed_binding,
    seed_players,
    service_for,
)
from .tsk278_support import (
    ScriptedQQBot,
    admission_state,
    business_token,
    make_group_at_event,
    script_admission,
    started_runtime,
)
from .tsk279_support import (
    Tsk279Harness,
    harness_fixture_body,
    scope_counts,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.asyncio]

EFFECT_REJECTION_NAME = "EffectCheckRejectedError"


@pytest.fixture
async def harness() -> AsyncIterator[Tsk279Harness]:
    async for current in harness_fixture_body():
        yield current


async def _receipt_count(
    harness: Tsk279Harness,
    current: Any,
    message_id: str,
) -> int:
    async with harness.session_factory() as session:
        return int(
            await session.scalar(
                text(
                    "SELECT count(*) FROM komari_roulette_command_receipts "
                    "WHERE app_id = :app_id AND group_openid = :group_openid "
                    "AND inbound_msg_id = :msg"
                ),
                {
                    "app_id": current.app_id,
                    "group_openid": current.group_openid,
                    "msg": message_id,
                },
            )
            or 0
        )


async def _game_state(harness: Tsk279Harness, current: Any) -> dict[str, Any]:
    async with harness.session_factory() as session:
        row = (
            (
                await session.execute(
                    text(
                        "SELECT game_id, lifecycle, state_revision, turn_seq, "
                        "chamber_revision, current_player_seq, "
                        "waiting_expires_at, turn_deadline_at "
                        "FROM komari_roulette_games "
                        "WHERE app_id = :app_id AND group_openid = :group_openid "
                        "ORDER BY created_at DESC LIMIT 1"
                    ),
                    {
                        "app_id": current.app_id,
                        "group_openid": current.group_openid,
                    },
                )
            )
            .mappings()
            .first()
        )
        receipts = int(
            await session.scalar(
                text(
                    "SELECT count(*) FROM komari_roulette_command_receipts "
                    "WHERE app_id = :app_id AND group_openid = :group_openid"
                ),
                {
                    "app_id": current.app_id,
                    "group_openid": current.group_openid,
                },
            )
            or 0
        )
        fulfillments = int(
            await session.scalar(
                text(
                    "SELECT count(*) FROM komari_roulette_fulfillments AS f "
                    "JOIN komari_roulette_command_receipts AS r "
                    "ON r.receipt_id = f.receipt_id "
                    "WHERE r.app_id = :app_id AND r.group_openid = :group_openid"
                ),
                {
                    "app_id": current.app_id,
                    "group_openid": current.group_openid,
                },
            )
            or 0
        )
    assert row is not None
    return {"game": dict(row), "receipts": receipts, "fulfillments": fulfillments}


# ---------------------------------------------------------------------------
# AC4: execute_group_command effect_check
# ---------------------------------------------------------------------------


@PG_REQUIRED
async def test_effect_check_rejection_leaves_zero_effects(
    harness: Tsk279Harness,
) -> None:
    service = service_for(harness, random_source=CountingRandom())
    async with harness.scope("effect-reject") as current:
        members = await seed_players(harness.binding_manager, current, 2)
        await create_waiting(service, current)
        await join_player(service, current, members[1], "effect-reject-join")
        before = await _game_state(harness, current)

        gate_calls: list[int] = []

        def gate() -> bool:
            gate_calls.append(1)
            return False

        with pytest.raises(Exception) as excinfo:
            await service.execute_group_command(
                request(
                    current,
                    "effect-reject-start",
                    command_factory("start"),
                    member_openid=members[0],
                ),
                effect_check=gate,
            )
        error = excinfo.value
        assert type(error).__name__ == EFFECT_REJECTION_NAME, (
            "a rejected effect_check must raise the dedicated safe-rejection "
            f"control flow, got {type(error).__name__}: {error}"
        )
        assert isinstance(error, RuntimeError)
        # The rejection is not a storage / state error masquerading as a guard.
        assert type(error).__name__ not in {
            "StorageUnavailableError",
            "StateConflictError",
            "CommitOutcomeUnknownError",
        }

        assert gate_calls == [1], "the gate must be called exactly once"
        # Zero receipt: the rejected command never became an error receipt.
        assert await _receipt_count(harness, current, "effect-reject-start") == 0
        after = await _game_state(harness, current)
        assert after == before, (
            "a rejected effect_check must not mutate the game, create a receipt "
            "or create a fulfillment"
        )


@PG_REQUIRED
async def test_effect_check_is_evaluated_only_after_the_group_lock(
    harness: Tsk279Harness,
) -> None:
    gate_calls = 0

    async def gate() -> bool:
        nonlocal gate_calls
        gate_calls += 1
        return True

    service = service_for(harness, random_source=CountingRandom())
    async with harness.scope("effect-lock") as current:
        members = await seed_players(harness.binding_manager, current, 2)
        await create_waiting(service, current)
        async with harness.session_factory() as blocker:
            await blocker.begin()
            blocker_pid = await backend_pid(blocker)
            await hold_group_lock(blocker, current)
            task = asyncio.create_task(
                service.execute_group_command(
                    request(
                        current,
                        "effect-lock-join",
                        command_factory("join"),
                        member_openid=members[1],
                    ),
                    effect_check=gate,
                )
            )
            try:
                await wait_for_blocked(harness.session_factory, blocker_pid)
                assert gate_calls == 0, (
                    "the effect_check must not run before the group lock is held"
                )
            finally:
                await blocker.commit()
            async with asyncio.timeout(10):
                with suppress(Exception):
                    await task
    assert gate_calls == 1, "the gate must run once the lock is released"


@PG_REQUIRED
async def test_effect_check_true_still_propagates_storage_errors(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A true gate must not swallow the real storage failure that follows it."""

    from komari_bot.plugins.komari_roulette import (
        command_service as command_service_module,
    )
    from komari_bot.plugins.komari_roulette.command_service import (
        StorageUnavailableError,
    )

    gate_calls: list[int] = []

    def gate() -> bool:
        gate_calls.append(1)
        return True

    async def boom(self: object, group: object, *, for_update: bool = False) -> None:
        del self, group, for_update
        raise StorageUnavailableError("forced storage failure (C1 test)")  # noqa: TRY003

    monkeypatch.setattr(
        command_service_module.PostgresRouletteStorage, "load_current", boom
    )
    service = service_for(harness, random_source=CountingRandom())
    async with harness.scope("effect-db-error") as current:
        await seed_binding(harness.binding_manager, current, 1)
        with pytest.raises(StorageUnavailableError):
            await service.execute_group_command(
                request(
                    current,
                    "effect-db-error-join",
                    command_factory("join"),
                ),
                effect_check=gate,
            )
    assert gate_calls == [1]


# ---------------------------------------------------------------------------
# AC5: the deep QQ adapter re-checks the *original* token at every authority point
# ---------------------------------------------------------------------------


def _event(current: Any, message_id: str) -> Any:
    return make_group_at_event(
        "/轮盘 开局",
        message_id=message_id,
        group_openid=current.group_openid,
        member_openid=current.member_openid,
    )


def _token(current: Any, message_id: str) -> Any:
    """The real business handoff token bound to exactly this event."""

    return business_token(
        app_id=current.app_id,
        group_openid=current.group_openid,
        member_openid=current.member_openid,
        qq_message_id=message_id,
    )


async def _adapter_for(harness: Tsk279Harness) -> Any:
    """Real service + real started runtime owner + the deep QQ adapter."""

    from komari_bot.plugins.komari_roulette.qq.adapter import (
        DeliveryOutcome,
        RouletteQQAdapter,
    )

    runtime, _config = await started_runtime()
    return RouletteQQAdapter(
        service=service_for(
            harness,
            projector=CountingProjector(metadata={"keyboard": '{"rows": []}'}),
            random_source=CountingRandom(),
        ),
        runtime=runtime,
    ), DeliveryOutcome


@PG_REQUIRED
async def test_adapter_rechecks_the_original_token_at_every_authority_point(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every authority point re-checks the ORIGINAL token, never a re-mint."""

    tokens = script_admission(monkeypatch)
    adapter, outcome_type = await _adapter_for(harness)

    async with harness.scope("effect-token") as current:
        await seed_binding(harness.binding_manager, current, 1)
        token = _token(current, "effect-token-1")
        outcome = await adapter.handle(
            ScriptedQQBot(current.app_id),
            _event(current, "effect-token-1"),
            state=admission_state(token=token),
        )

    assert outcome is outcome_type.DELIVERED
    assert len(tokens) == 3, "front door + in-lock + post-claim"
    for checked in tokens:
        assert checked is token, (
            "every authority point must re-check the ORIGINAL event token, never "
            "a receipt-derived re-mint"
        )


@PG_REQUIRED
async def test_adapter_keeps_each_group_decision_separate(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two interleaved groups: one decision each, nothing borrowed, no send."""

    barrier = asyncio.Barrier(2)
    entered: set[str] = set()
    holder: dict[str, str] = {}

    async def meet(_index: int, token: Any) -> None:
        # Both groups block inside their first remote recheck, so the two calls
        # really interleave instead of running one after the other.
        if token.group_openid in entered:
            return
        entered.add(token.group_openid)
        await barrier.wait()

    tokens = script_admission(
        monkeypatch,
        allowed_at=lambda _index, token: token.group_openid != holder["revoked"],
        on_check=meet,
    )
    adapter, outcome_type = await _adapter_for(harness)

    async with AsyncExitStack() as stack:
        allowed_scope = await stack.enter_async_context(
            harness.scope("effect-concurrent-allowed")
        )
        revoked_scope = await stack.enter_async_context(
            harness.scope("effect-concurrent-revoked")
        )
        holder["revoked"] = revoked_scope.group_openid
        for current in (allowed_scope, revoked_scope):
            await seed_binding(harness.binding_manager, current, 1)

        senders = {
            allowed_scope.group_openid: ScriptedQQBot(allowed_scope.app_id),
            revoked_scope.group_openid: ScriptedQQBot(revoked_scope.app_id),
        }
        message_ids = {
            allowed_scope.group_openid: "effect-concurrent-a",
            revoked_scope.group_openid: "effect-concurrent-b",
        }

        async def run(current: Any) -> Any:
            message_id = message_ids[current.group_openid]
            return await adapter.handle(
                senders[current.group_openid],
                _event(current, message_id),
                state=admission_state(token=_token(current, message_id)),
            )

        async with asyncio.timeout(30):
            allowed_outcome, revoked_outcome = await asyncio.gather(
                run(allowed_scope),
                run(revoked_scope),
            )

    assert allowed_outcome is outcome_type.DELIVERED
    assert revoked_outcome is None
    allowed_sender = senders[allowed_scope.group_openid]
    revoked_sender = senders[revoked_scope.group_openid]
    assert len(allowed_sender.calls) == 1
    assert (
        allowed_sender.calls[0]["group_openid"] == allowed_scope.group_openid
    )
    assert allowed_sender.calls[0]["msg_id"] == "effect-concurrent-a"
    assert revoked_sender.calls == []
    assert {token.group_openid for token in tokens} == {
        allowed_scope.group_openid,
        revoked_scope.group_openid,
    }


# ---------------------------------------------------------------------------
# Real command path: an effect that turned false while the command was locked
# ---------------------------------------------------------------------------


@PG_REQUIRED
async def test_delivery_variant_effect_rejected_after_lock_wait(
    harness: Tsk279Harness,
) -> None:
    """The real command path rejects an effect that turned false while locked."""


    service = service_for(harness, random_source=CountingRandom())
    async with harness.scope("effect-lock-revoke") as current:
        members = await seed_players(harness.binding_manager, current, 2)
        await create_waiting(service, current)
        await join_player(service, current, members[1], "revoke-join")
        state = {"allowed": True}

        async def gate() -> bool:
            return state["allowed"]

        async with harness.session_factory() as blocker:
            await blocker.begin()
            blocker_pid = await backend_pid(blocker)
            await hold_group_lock(blocker, current)
            task = asyncio.create_task(
                service.execute_group_command(
                    request(
                        current,
                        "revoke-start",
                        command_factory("start"),
                        member_openid=members[0],
                    ),
                    effect_check=gate,
                )
            )
            try:
                await wait_for_blocked(harness.session_factory, blocker_pid)
                # Authority revoked while the command waits on the group lock.
                state["allowed"] = False
            finally:
                await blocker.commit()
            with pytest.raises(Exception) as excinfo:
                async with asyncio.timeout(10):
                    await task
        assert type(excinfo.value).__name__ == EFFECT_REJECTION_NAME
        assert await _receipt_count(harness, current, "revoke-start") == 0
        row = await current_game_row(harness.session_factory, current)
        assert row is not None
        assert row["lifecycle"] == "waiting", (
            "a revoked group must not advance the game past waiting"
        )


# ---------------------------------------------------------------------------
# Real "old API" GREEN probes (no lifecycle module dependency)
#
# These pin the shipped admission / binding / user_ban authority chain the C1
# installed gates must reuse: a real READY ``AdmissionRuntime`` (real
# ``adjudicate`` / ``recheck_qq_effect``), real ``BindingTransaction`` canonical
# group/member resolution against real PostgreSQL, and a real ``user_ban``
# service (its real repository, not a `return False` shim).  They never touch
# the still-missing ``lifecycle`` module, so they are the persistent green
# proof the C1 review asked for.
# ---------------------------------------------------------------------------


async def _real_binding_resolvers(harness: Tsk279Harness) -> tuple[Any, Any]:
    """Build the canonical resolvers from the real ``BindingTransaction``."""

    from komari_bot.plugins.character_binding import BindingTransaction

    async def resolve_group(app_id: str, group_openid: str) -> int | None:
        async with harness.session_factory() as session, session.begin():
            group = await BindingTransaction(session).resolve_group(
                app_id=app_id,
                group_openid=group_openid,
                lock=False,
            )
        if group is None:
            return None
        value = int(group.group_id)
        return value if value > 0 else None

    async def resolve_member(
        app_id: str,
        group_openid: str,
        member_openid: str,
    ) -> int | None:
        async with harness.session_factory() as session, session.begin():
            member = await BindingTransaction(session).resolve_member(
                app_id=app_id,
                group_openid=group_openid,
                member_openid=member_openid,
                lock=False,
            )
        if member is None:
            return None
        value = int(member.member_qq)
        return value if value > 0 else None

    return resolve_group, resolve_member


@PG_REQUIRED
async def test_old_api_authority_chain_allows_then_rejects_the_same_token(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real admission + binding + user_ban: mint, verify and then revoke one token."""

    from komari_bot.plugins import group_admission
    from komari_bot.plugins.user_ban.service import UserBanService
    from tests.group_admission.management_support import prepare_control_plane
    from tests.group_admission.qq_admission_support import (
        QQProbeBot,
        install_qq_authority_adapter,
        make_group_at,
    )
    from tests.group_admission.registry_isolation_support import (
        registry_isolation_context,
    )
    from tests.group_admission.runtime_support import (
        AdmissionStorageFake,
        stored_policy,
    )

    storage = AdmissionStorageFake(
        stored_policy(1, {"mode": "blacklist", "group_ids": []})
    )
    await prepare_control_plane(monkeypatch, storage)

    async with harness.scope("old-api-green") as current:
        numeric_group = 279001
        member_qq = 1_000_000_000 + int(uuid4().int % 1_000_000_000)
        await harness.binding_manager.bind_group_member(
            app_id=current.app_id,
            group_id=str(numeric_group),
            group_openid=current.group_openid,
            member_qq=str(member_qq),
            member_openid=current.member_openid,
            character_name="Seat 1",
            bot_self_id="tsk279-test-bot",
        )
        resolve_group, resolve_member = await _real_binding_resolvers(harness)
        ban_service = UserBanService()

        async def ban_checker(member_qq_value: int, scope: object) -> bool:
            assert str(scope) == "command"
            return await ban_service.is_user_banned(
                str(member_qq_value), cast("Any", scope)
            )

        bot = QQProbeBot(self_id=current.app_id)
        event = make_group_at(
            content="/轮盘 开局",
            group_openid=current.group_openid,
            member_openid=current.member_openid,
            message_id="old-api-msg-1",
        )
        try:
            with registry_isolation_context():
                install_qq_authority_adapter(
                    resolve_group=resolve_group,
                    member_resolver=resolve_member,
                    ban_checker=ban_checker,
                )
                try:
                    token = await group_admission.qualify_qq_event(bot, event)
                    assert token is not None, (
                        "the real admission chain must mint a business token"
                    )
                    assert token.scope == "business"
                    assert token.group_id == numeric_group
                    assert token.member_qq == member_qq

                    decision = await group_admission.recheck_qq_effect(
                        token, effect="business"
                    )
                    assert decision.allowed is True
                    assert decision.reason_code == "policy_admitted"

                    await ban_service.ban_user(
                        user_id=str(member_qq),
                        target_scope="command",
                        operator_id="tsk279-test",
                    )
                    banned = await group_admission.recheck_qq_effect(
                        token, effect="business"
                    )
                    assert banned.allowed is False
                    assert banned.reason_code == "user_banned"

                    await ban_service.unban_user(
                        user_id=str(member_qq), target_scope="command"
                    )
                    restored = await group_admission.recheck_qq_effect(
                        token, effect="business"
                    )
                    assert restored.allowed is True

                    storage.deliver(
                        stored_policy(
                            2,
                            {
                                "mode": "blacklist",
                                "group_ids": [numeric_group],
                            },
                        )
                    )
                    restricted = await group_admission.recheck_qq_effect(
                        token, effect="business"
                    )
                    assert restricted.allowed is False
                    assert restricted.reason_code == "policy_restricted"

                    storage.deliver(
                        stored_policy(3, {"mode": "blacklist", "group_ids": []})
                    )
                    readmitted = await group_admission.recheck_qq_effect(
                        token, effect="business"
                    )
                    assert readmitted.allowed is True

                    async with harness.engine.begin() as connection:
                        await connection.execute(
                            text(
                                "UPDATE komari_character_binding_groups "
                                "SET group_id = :moved "
                                "WHERE app_id = :app_id AND group_openid = :group"
                            ),
                            {
                                "moved": str(numeric_group + 1),
                                "app_id": current.app_id,
                                "group": current.group_openid,
                            },
                        )
                    remapped = await group_admission.recheck_qq_effect(
                        token, effect="business"
                    )
                    assert remapped.allowed is False
                    assert remapped.reason_code == "scope_mismatch"
                finally:
                    group_admission.clear_qq_authority()
        finally:
            with suppress(Exception):
                await ban_service.unban_user(
                    user_id=str(member_qq), target_scope="command"
                )
            with suppress(Exception):
                await ban_service.close()


# ---------------------------------------------------------------------------
# Installed real adapter / service / runtime GREEN proofs
#
# These GREEN cases wire the *real* installed matcher (via
# ``install_roulette_qq_adapter`` / ``handle_roulette_qq``), a real
# ``RouletteCommandService`` on PostgreSQL, the real ``RouletteRuntime`` owner and
# the real QQ adapter transport (recorded, never sent), and require the installed
# business recheck to answer from the real ``recheck_qq_effect`` authority chain.
# ---------------------------------------------------------------------------


async def _mint_business_token(
    current: Any,
    message_id: str,
) -> tuple[Any, Any, Any]:
    from komari_bot.plugins import group_admission
    from tests.group_admission.qq_admission_support import (
        QQProbeBot,
        make_group_at,
    )

    bot = QQProbeBot(self_id=current.app_id)
    event = make_group_at(
        content="/轮盘 开局",
        group_openid=current.group_openid,
        member_openid=current.member_openid,
        message_id=message_id,
    )
    token = await group_admission.qualify_qq_event(bot, event)
    assert token is not None, "the real admission chain must mint the token"
    return token, bot, event


@PG_REQUIRED
async def test_installed_matcher_commits_valid_token_and_captures_real_sdk_payload(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A valid original token through the installed handler commits and sends once."""

    from komari_bot.plugins import group_admission
    from komari_bot.plugins.komari_roulette.qq import (
        clear_roulette_qq_adapter,
        handle_roulette_qq,
        install_roulette_qq_adapter,
    )
    from komari_bot.plugins.user_ban.service import UserBanService
    from tests.group_admission.management_support import prepare_control_plane
    from tests.group_admission.qq_admission_support import (
        install_qq_authority_adapter,
    )
    from tests.group_admission.runtime_support import (
        AdmissionStorageFake,
        stored_policy,
    )

    from .tsk279_lifecycle_support import RecordingQQBot

    storage = AdmissionStorageFake(
        stored_policy(1, {"mode": "blacklist", "group_ids": []})
    )
    await prepare_control_plane(monkeypatch, storage)
    # Real projector metadata: the frozen keyboard spec is part of the wire
    # contract, so the default ``build_qq_message`` path is exercised end to end.
    service = service_for(
        harness,
        projector=CountingProjector(metadata={"keyboard": '{"rows": []}'}),
        random_source=CountingRandom(),
    )

    async with harness.scope("installed-green") as current:
        numeric_group = 279101
        member_qq = 2_000_000_000 + int(uuid4().int % 1_000_000_000)
        await harness.binding_manager.bind_group_member(
            app_id=current.app_id,
            group_id=str(numeric_group),
            group_openid=current.group_openid,
            member_qq=str(member_qq),
            member_openid=current.member_openid,
            character_name="Seat 1",
            bot_self_id="tsk279-test-bot",
        )
        resolve_group, resolve_member = await _real_binding_resolvers(harness)
        ban_service = UserBanService()

        async def ban_checker(member_qq_value: int, scope: object) -> bool:
            return await ban_service.is_user_banned(
                str(member_qq_value), cast("Any", scope)
            )

        install_qq_authority_adapter(
            resolve_group=resolve_group,
            member_resolver=resolve_member,
            ban_checker=ban_checker,
        )
        try:
            token, _mint_bot, event = await _mint_business_token(
                current, "installed-green-1"
            )

            runtime, _config = await started_runtime()
            install_roulette_qq_adapter(service=service, runtime=runtime)
            try:
                bot = RecordingQQBot(current.app_id)
                await handle_roulette_qq(
                    bot, event, admission_state(token=token)
                )
                assert await _receipt_count(
                    harness, current, "installed-green-1"
                ) == 1, "the installed handler must commit the domain receipt"
                apis = [api for api, _data in bot.calls]
                assert apis == ["post_group_messages"], (
                    f"the installed delivery must send exactly one real SDK "
                    f"payload, got {apis}"
                )
                payload = bot.calls[0][1]
                assert payload["msg_id"] == "installed-green-1"
                assert payload["msg_seq"] == 1
                assert payload["markdown"].content == "冻结安全回复"
            finally:
                clear_roulette_qq_adapter()
        finally:
            group_admission.clear_qq_authority()
            with suppress(Exception):
                await ban_service.unban_user(
                    user_id=str(member_qq), target_scope="command"
                )
            with suppress(Exception):
                await ban_service.close()


@PG_REQUIRED
async def test_installed_matcher_business_gate_reads_live_authority_for_same_token(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ban / canonical remap / policy change must each deny the minted token."""

    from komari_bot.plugins import group_admission
    from komari_bot.plugins.komari_roulette.qq import (
        clear_roulette_qq_adapter,
        handle_roulette_qq,
        install_roulette_qq_adapter,
    )
    from komari_bot.plugins.user_ban.service import UserBanService
    from tests.group_admission.management_support import prepare_control_plane
    from tests.group_admission.qq_admission_support import (
        install_qq_authority_adapter,
    )
    from tests.group_admission.runtime_support import (
        AdmissionStorageFake,
        stored_policy,
    )

    from .tsk279_lifecycle_support import RecordingQQBot

    storage = AdmissionStorageFake(
        stored_policy(1, {"mode": "blacklist", "group_ids": []})
    )
    await prepare_control_plane(monkeypatch, storage)
    service = service_for(harness, random_source=CountingRandom())

    async with harness.scope("installed-authority") as current:
        numeric_group = 279201
        member_qq = 3_000_000_000 + int(uuid4().int % 1_000_000_000)
        await harness.binding_manager.bind_group_member(
            app_id=current.app_id,
            group_id=str(numeric_group),
            group_openid=current.group_openid,
            member_qq=str(member_qq),
            member_openid=current.member_openid,
            character_name="Seat 1",
            bot_self_id="tsk279-test-bot",
        )
        resolve_group, resolve_member = await _real_binding_resolvers(harness)
        ban_service = UserBanService()

        async def ban_checker(member_qq_value: int, scope: object) -> bool:
            return await ban_service.is_user_banned(
                str(member_qq_value), cast("Any", scope)
            )

        install_qq_authority_adapter(
            resolve_group=resolve_group,
            member_resolver=resolve_member,
            ban_checker=ban_checker,
        )
        runtime, _config = await started_runtime()
        install_roulette_qq_adapter(service=service, runtime=runtime)
        bot = RecordingQQBot(current.app_id)
        try:
            # 1. An applicable user ban rejects the already-minted token.
            token_ban, _mint_bot, event_ban = await _mint_business_token(
                current, "installed-ban-1"
            )
            await ban_service.ban_user(
                user_id=str(member_qq),
                target_scope="command",
                operator_id="tsk279-test",
            )
            await handle_roulette_qq(
                bot, event_ban, admission_state(token=token_ban)
            )
            await ban_service.unban_user(
                user_id=str(member_qq), target_scope="command"
            )

            # 2. A canonical group remap rejects the same (already-minted) token.
            token_map, _mint_bot, event_map = await _mint_business_token(
                current, "installed-map-1"
            )
            async with harness.engine.begin() as connection:
                await connection.execute(
                    text(
                        "UPDATE komari_character_binding_groups "
                        "SET group_id = :moved "
                        "WHERE app_id = :app_id AND group_openid = :group"
                    ),
                    {
                        "moved": str(numeric_group + 1),
                        "app_id": current.app_id,
                        "group": current.group_openid,
                    },
                )
            await handle_roulette_qq(
                bot, event_map, admission_state(token=token_map)
            )
            async with harness.engine.begin() as connection:
                await connection.execute(
                    text(
                        "UPDATE komari_character_binding_groups "
                        "SET group_id = :original "
                        "WHERE app_id = :app_id AND group_openid = :group"
                    ),
                    {
                        "original": str(numeric_group),
                        "app_id": current.app_id,
                        "group": current.group_openid,
                    },
                )

            # 3. A live policy revocation rejects the same (already-minted) token.
            token_policy, _mint_bot, event_policy = await _mint_business_token(
                current, "installed-policy-1"
            )
            storage.deliver(
                stored_policy(
                    2, {"mode": "blacklist", "group_ids": [numeric_group]}
                )
            )
            await handle_roulette_qq(
                bot, event_policy, admission_state(token=token_policy)
            )
            storage.deliver(
                stored_policy(3, {"mode": "blacklist", "group_ids": []})
            )

            assert bot.calls == [], "a denied authority must never send"
            assert await _receipt_count(harness, current, "installed-ban-1") == 0
            assert await _receipt_count(harness, current, "installed-map-1") == 0
            assert await _receipt_count(
                harness, current, "installed-policy-1"
            ) == 0
            denied_counts = await scope_counts(harness.session_factory, current)
            assert all(count == 0 for count in denied_counts.values()), (
                "a before-domain rejection must leave zero receipt, game and "
                f"fulfillment rows, got {denied_counts}"
            )
        finally:
            clear_roulette_qq_adapter()
            group_admission.clear_qq_authority()
            with suppress(Exception):
                await ban_service.unban_user(
                    user_id=str(member_qq), target_scope="command"
                )
            with suppress(Exception):
                await ban_service.close()


# ---------------------------------------------------------------------------
# Installed-path RED: the post-lock authority window through the real handler
# ---------------------------------------------------------------------------


@PG_REQUIRED
async def test_installed_handler_rechecks_authority_inside_the_group_lock(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Authority revoked while the installed handler waits on the group lock.

    The full production path is used here (real matcher, real service, real
    admission/binding/ban).  The handler mints a valid token, then the member is
    banned while the domain command is queued on the group advisory lock; the
    installed path must re-read the authority *after* the lock and produce no
    receipt and no send.  A handler that only checks the front door fails this.
    """

    from komari_bot.plugins import group_admission
    from komari_bot.plugins.komari_roulette.qq import (
        clear_roulette_qq_adapter,
        handle_roulette_qq,
        install_roulette_qq_adapter,
    )
    from komari_bot.plugins.user_ban.service import UserBanService
    from tests.group_admission.management_support import prepare_control_plane
    from tests.group_admission.qq_admission_support import (
        install_qq_authority_adapter,
    )
    from tests.group_admission.runtime_support import (
        AdmissionStorageFake,
        stored_policy,
    )

    from .tsk279_lifecycle_support import RecordingQQBot

    storage = AdmissionStorageFake(
        stored_policy(1, {"mode": "blacklist", "group_ids": []})
    )
    await prepare_control_plane(monkeypatch, storage)
    service = service_for(
        harness,
        projector=CountingProjector(metadata={"keyboard": '{"rows": []}'}),
        random_source=CountingRandom(),
    )

    async with harness.scope("installed-postlock") as current:
        numeric_group = 279301
        member_qq = 4_000_000_000 + int(uuid4().int % 1_000_000_000)
        await harness.binding_manager.bind_group_member(
            app_id=current.app_id,
            group_id=str(numeric_group),
            group_openid=current.group_openid,
            member_qq=str(member_qq),
            member_openid=current.member_openid,
            character_name="Seat 1",
            bot_self_id="tsk279-test-bot",
        )
        resolve_group, resolve_member = await _real_binding_resolvers(harness)
        ban_service = UserBanService()

        async def ban_checker(member_qq_value: int, scope: object) -> bool:
            return await ban_service.is_user_banned(
                str(member_qq_value), cast("Any", scope)
            )

        install_qq_authority_adapter(
            resolve_group=resolve_group,
            member_resolver=resolve_member,
            ban_checker=ban_checker,
        )
        runtime, _config = await started_runtime()
        install_roulette_qq_adapter(service=service, runtime=runtime)
        bot = RecordingQQBot(current.app_id)
        try:
            token, _mint_bot, event = await _mint_business_token(
                current, "postlock-create-1"
            )
            async with harness.session_factory() as blocker:
                await blocker.begin()
                blocker_pid = await backend_pid(blocker)
                await hold_group_lock(blocker, current)

                async def _run_handler() -> None:
                    await handle_roulette_qq(
                        bot, event, admission_state(token=token)
                    )

                task = asyncio.create_task(_run_handler())
                try:
                    await wait_for_blocked(harness.session_factory, blocker_pid)
                    # The authority is revoked while the command is queued.
                    await ban_service.ban_user(
                        user_id=str(member_qq),
                        target_scope="command",
                        operator_id="tsk279-test",
                    )
                finally:
                    await blocker.commit()
                async with asyncio.timeout(10):
                    with suppress(Exception):
                        await task

            assert await _receipt_count(
                harness, current, "postlock-create-1"
            ) == 0, (
                "an authority revoked while the command queued must leave no "
                "domain receipt"
            )
            assert bot.calls == [], (
                "an authority revoked while the command queued must never send"
            )
        finally:
            clear_roulette_qq_adapter()
            group_admission.clear_qq_authority()
            with suppress(Exception):
                await ban_service.unban_user(
                    user_id=str(member_qq), target_scope="command"
                )
            with suppress(Exception):
                await ban_service.close()


@PG_REQUIRED
async def test_installed_matcher_never_borrows_a_token_across_groups(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two real groups: a token minted for one must never authorize the other."""

    from komari_bot.plugins import group_admission
    from komari_bot.plugins.komari_roulette.qq import (
        clear_roulette_qq_adapter,
        handle_roulette_qq,
        install_roulette_qq_adapter,
    )
    from komari_bot.plugins.user_ban.service import UserBanService
    from tests.group_admission.management_support import prepare_control_plane
    from tests.group_admission.qq_admission_support import (
        install_qq_authority_adapter,
    )
    from tests.group_admission.runtime_support import (
        AdmissionStorageFake,
        stored_policy,
    )

    from .tsk279_lifecycle_support import RecordingQQBot

    storage = AdmissionStorageFake(
        stored_policy(1, {"mode": "blacklist", "group_ids": []})
    )
    await prepare_control_plane(monkeypatch, storage)
    service = service_for(
        harness,
        projector=CountingProjector(metadata={"keyboard": '{"rows": []}'}),
        random_source=CountingRandom(),
    )
    ban_service = UserBanService()

    async def ban_checker(member_qq_value: int, scope: object) -> bool:
        return await ban_service.is_user_banned(
            str(member_qq_value), cast("Any", scope)
        )

    async with harness.scope("iso-a") as group_a, harness.scope("iso-b") as group_b:
        resolve_group, resolve_member = await _real_binding_resolvers(harness)
        install_qq_authority_adapter(
            resolve_group=resolve_group,
            member_resolver=resolve_member,
            ban_checker=ban_checker,
        )
        runtime, _config = await started_runtime()
        install_roulette_qq_adapter(service=service, runtime=runtime)
        try:
            for offset, scope_value in enumerate((group_a, group_b)):
                await harness.binding_manager.bind_group_member(
                    app_id=scope_value.app_id,
                    group_id=str(279400 + offset),
                    group_openid=scope_value.group_openid,
                    member_qq=str(5_000_000_000 + offset),
                    member_openid=scope_value.member_openid,
                    character_name="Seat 1",
                    bot_self_id="tsk279-test-bot",
                )
            token_a, _mint_a, event_a = await _mint_business_token(
                group_a, "iso-a-1"
            )
            token_b, _mint_b, event_b = await _mint_business_token(
                group_b, "iso-b-1"
            )

            bot_a = RecordingQQBot(group_a.app_id)
            bot_b = RecordingQQBot(group_b.app_id)
            # A's token must not authorize B's event, even though both groups
            # are admitted and A's token is valid in its own scope.
            await handle_roulette_qq(
                bot_b, event_b, admission_state(token=token_a)
            )
            assert await _receipt_count(harness, group_b, "iso-b-1") == 0
            assert bot_b.calls == []

            await handle_roulette_qq(
                bot_a, event_a, admission_state(token=token_a)
            )
            assert await _receipt_count(harness, group_a, "iso-a-1") == 1
            assert [api for api, _data in bot_a.calls] == ["post_group_messages"]
            assert bot_a.calls[0][1]["msg_id"] == "iso-a-1"

            await handle_roulette_qq(
                bot_b, event_b, admission_state(token=token_b)
            )
            assert await _receipt_count(harness, group_b, "iso-b-1") == 1
            assert [api for api, _data in bot_b.calls] == ["post_group_messages"]
            assert bot_b.calls[0][1]["msg_id"] == "iso-b-1"
        finally:
            clear_roulette_qq_adapter()
            group_admission.clear_qq_authority()
            with suppress(Exception):
                await ban_service.close()
