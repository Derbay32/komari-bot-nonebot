"""TSK-267: the deep QQ adapter end to end on real PostgreSQL.

The adapter runs against the real ``RouletteCommandService`` (real claim /
window / mark transactions), the real ``RouletteRuntime`` owner and a QQ ``Bot``
subclass whose single platform call is scripted (it never reaches the network).
Only the cross-plugin ``group_admission.recheck_qq_effect`` seam is scripted
here: its own real acceptance suite lives in
``tests/group_admission/test_qq_roulette_gate.py`` and in
``test_tsk279_effect_recheck_pg.py``.

Covered:

* every ingress guard/exit that needs a store (front door R5, in-lock R6,
  pre-claim R8, delivery), plus the request fingerprint, the real @ count and
  the observation pre-read for active writes only;
* all nine delivery exits (``NO_CLAIM``, ``NOT_DELIVERED`` at each gate and at
  the typed pre-network refusal, ``UNKNOWN`` at each post-send unknown, and
  ``DELIVERED``) plus ``CancelledError`` preservation;
* the pinned order build -> claim -> local -> effect -> window -> post-window
  -> send -> mark, including R10 *before* R11 (a slow authority recheck may not
  consume the credential window);
* the ADR-0013 frozen receipt and the real SDK serialized button payload.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import text

from komari_bot.plugins.komari_roulette.command_service import (
    ReplyProjection,
    RouletteCommandService,
)
from komari_bot.plugins.komari_roulette.qq import adapter as adapter_module
from komari_bot.plugins.komari_roulette.qq.adapter import (
    DeliveryOutcome,
    RouletteQQAdapter,
    SendNotAcceptedError,
    build_qq_message,
)
from komari_bot.plugins.komari_roulette.storage import StorageUnavailableError

from .command_support import (
    PG_REQUIRED,
    CountingProjector,
    CountingRandom,
    create_waiting,
    join_player,
    seed_binding,
    seed_players,
    service_for,
    start_game,
)
from .tsk278_support import (
    ScriptedQQBot,
    admission_state,
    business_token,
    make_group_at_event,
    make_real_group_at_event,
    script_admission,
    started_runtime,
)
from .tsk279_lifecycle_support import RecordingQQBot
from .tsk279_support import Tsk279Harness, harness_fixture_body

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from nonebot.adapters.qq import Bot as QQBot

    from .command_support import Scope

pytestmark = [PG_REQUIRED]

#: One touchable button, serialized exactly as ``build_keyboard`` freezes it.
_ONE_BUTTON_SPEC = json.dumps(
    {"rows": [[{"label": "🔫开枪", "data": "/轮盘 开枪"}]]},
    ensure_ascii=False,
)

#: A frozen projection without buttons.
_NO_BUTTONS = '{"rows": []}'


@pytest.fixture
async def harness() -> AsyncIterator[Tsk279Harness]:
    async for current in harness_fixture_body():
        yield current


# ---------------------------------------------------------------------------
# Wiring helpers
# ---------------------------------------------------------------------------


def _event(current: Scope, message_id: str, text: str = "/轮盘 开局") -> Any:
    return make_group_at_event(
        text,
        message_id=message_id,
        group_openid=current.group_openid,
        member_openid=current.member_openid,
    )


def _token(current: Scope, message_id: str) -> Any:
    """The real business handoff token bound to exactly this event."""

    return business_token(
        app_id=current.app_id,
        group_openid=current.group_openid,
        member_openid=current.member_openid,
        qq_message_id=message_id,
    )


async def _handle(
    adapter: RouletteQQAdapter,
    current: Scope,
    message_id: str,
    *,
    text: str = "/轮盘 开局",
    bot: QQBot | None = None,
    event: Any = None,
) -> DeliveryOutcome | None:
    return await adapter.handle(
        bot or ScriptedQQBot(current.app_id),
        event if event is not None else _event(current, message_id, text),
        state=admission_state(token=_token(current, message_id)),
    )


async def _adapter(
    harness: Tsk279Harness,
    *,
    keyboard: str = _NO_BUTTONS,
) -> RouletteQQAdapter:
    """Real service + real started runtime + the adapter under test."""

    service = service_for(
        harness,
        projector=CountingProjector(metadata={"keyboard": keyboard}),
        random_source=CountingRandom(),
    )
    runtime, _config = await started_runtime()
    return RouletteQQAdapter(service=service, runtime=runtime)


def _wrap(monkeypatch: pytest.MonkeyPatch, method: str, hook: Any) -> None:
    """Wrap one *real* service method with a recording/flipping hook."""

    original = getattr(RouletteCommandService, method)

    async def wrapper(self: RouletteCommandService, *args: Any, **kwargs: Any) -> Any:
        return await hook(original, self, *args, **kwargs)

    monkeypatch.setattr(RouletteCommandService, method, wrapper)


# ---------------------------------------------------------------------------
# Committed-row readers (side-channel assertions only)
# ---------------------------------------------------------------------------


async def _receipt_count(
    harness: Tsk279Harness,
    current: Scope,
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


async def _fulfillment_state(
    harness: Tsk279Harness,
    current: Scope,
    message_id: str,
) -> str | None:
    async with harness.session_factory() as session:
        value = await session.scalar(
            text(
                "SELECT f.state FROM komari_roulette_fulfillments AS f "
                "JOIN komari_roulette_command_receipts AS r "
                "ON r.receipt_id = f.receipt_id "
                "WHERE r.app_id = :app_id AND r.group_openid = :group_openid "
                "AND r.inbound_msg_id = :msg"
            ),
            {
                "app_id": current.app_id,
                "group_openid": current.group_openid,
                "msg": message_id,
            },
        )
    return None if value is None else str(value)


async def _age_receipt(
    harness: Tsk279Harness,
    receipt_id: str,
    *,
    seconds: int = 301,
) -> None:
    async with harness.session_factory() as session:
        await session.execute(
            text(
                "UPDATE komari_roulette_command_receipts "
                "SET created_at = clock_timestamp() - make_interval(secs => :secs) "
                "WHERE receipt_id = :receipt_id"
            ),
            {"receipt_id": receipt_id, "secs": seconds},
        )
        await session.commit()


async def _age_receipt_of(
    harness: Tsk279Harness,
    current: Scope,
    message_id: str,
    *,
    seconds: int = 301,
) -> None:
    async with harness.session_factory() as session:
        await session.execute(
            text(
                "UPDATE komari_roulette_command_receipts "
                "SET created_at = clock_timestamp() - make_interval(secs => :secs) "
                "WHERE app_id = :app_id AND group_openid = :group_openid "
                "AND inbound_msg_id = :msg"
            ),
            {
                "app_id": current.app_id,
                "group_openid": current.group_openid,
                "msg": message_id,
                "secs": seconds,
            },
        )
        await session.commit()


async def _stored_projection(
    harness: Tsk279Harness,
    current: Scope,
    message_id: str,
) -> ReplyProjection:
    async with harness.session_factory() as session:
        row = (
            (
                await session.execute(
                    text(
                        "SELECT reply_projection "
                        "FROM komari_roulette_command_receipts "
                        "WHERE app_id = :app_id AND group_openid = :group_openid "
                        "AND inbound_msg_id = :msg"
                    ),
                    {
                        "app_id": current.app_id,
                        "group_openid": current.group_openid,
                        "msg": message_id,
                    },
                )
            )
            .mappings()
            .first()
        )
    assert row is not None, "the command must have committed a receipt"
    projection = row["reply_projection"]
    assert isinstance(projection, dict)
    return ReplyProjection(
        body=str(projection.get("body", "")),
        metadata=dict(projection.get("metadata", {})),
    )


# ---------------------------------------------------------------------------
# Happy path: one receipt, one frozen payload, one mark
# ---------------------------------------------------------------------------


async def test_adapter_delivers_one_receipt_and_marks_it_delivered(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script_admission(monkeypatch)
    adapter = await _adapter(harness)

    async with harness.scope("adapter-deliver") as current:
        await seed_binding(harness.binding_manager, current, 1)
        sender = ScriptedQQBot(current.app_id)
        outcome = await _handle(adapter, current, "adapter-deliver-1", bot=sender)

        assert outcome is DeliveryOutcome.DELIVERED
        assert len(sender.calls) == 1
        assert len(sender.network_calls) == 1
        payload = sender.calls[0]
        assert payload["group_openid"] == current.group_openid
        assert payload["msg_id"] == "adapter-deliver-1"
        assert payload["msg_seq"] == 1
        # No quote / reference on the one-shot reply.
        assert payload["event_id"] is None
        assert payload["msg_ref_id"] is None
        assert await _receipt_count(harness, current, "adapter-deliver-1") == 1
        assert (
            await _fulfillment_state(harness, current, "adapter-deliver-1")
            == "DELIVERED"
        )


async def test_adapter_payload_is_the_frozen_receipt_projection(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wire payload is the committed projection, never a re-render."""

    script_admission(monkeypatch)
    adapter = await _adapter(harness)

    async with harness.scope("adapter-frozen") as current:
        await seed_binding(harness.binding_manager, current, 1)
        sender = ScriptedQQBot(current.app_id)
        assert (
            await _handle(adapter, current, "adapter-frozen-1", bot=sender)
            is DeliveryOutcome.DELIVERED
        )

        stored = await _stored_projection(harness, current, "adapter-frozen-1")
        expected = build_qq_message(_receipt_for(stored))
        sent = sender.calls[0]["message"]
        assert [segment.type for segment in sent] == [
            segment.type for segment in expected
        ]
        assert str(sent) == str(expected)


def _receipt_for(projection: ReplyProjection) -> Any:
    """A minimal receipt carrying one committed projection (pure build input)."""

    from .tsk278_support import receipt

    return receipt(reply=projection)


async def test_adapter_sends_the_real_sdk_button_payload(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-0013: the full explicit field set on the real SDK payload."""

    script_admission(monkeypatch)
    adapter = await _adapter(harness, keyboard=_ONE_BUTTON_SPEC)

    async with harness.scope("adapter-buttons") as current:
        await seed_binding(harness.binding_manager, current, 1)
        bot = RecordingQQBot(current.app_id, platform_message_id="qq-real-1")
        assert (
            await _handle(adapter, current, "adapter-buttons-1", bot=bot)
            is DeliveryOutcome.DELIVERED
        )
        assert [api for api, _data in bot.calls] == ["post_group_messages"]
        payload = bot.calls[0][1]
        assert payload["msg_type"] == 2
        assert payload["msg_id"] == "adapter-buttons-1"
        assert payload["msg_seq"] == 1
        assert payload["markdown"].content

        # ADR-0013: assert on the real QQ SDK serialized payload (the exact
        # dictionary ``post_group_messages`` receives), field by field.
        keyboard = payload["keyboard"].model_dump(exclude_none=True)
        rows = keyboard["content"]["rows"]
        assert [
            [button["render_data"]["label"] for button in row["buttons"]]
            for row in rows
        ] == [["🔫开枪"]]
        button = rows[0]["buttons"][0]
        assert button["render_data"]["label"] == "🔫开枪"
        assert button["render_data"]["visited_label"] == "🔫开枪"
        assert button["render_data"]["style"] == 0
        assert button["action"]["type"] == 2
        assert button["action"]["permission"]["type"] == 2
        assert button["action"]["data"] == "/轮盘 开枪"
        assert button["action"]["unsupport_tips"] == "当前客户端不支持此按钮。"
        assert button["action"]["reply"] is False
        assert button["action"]["enter"] is False
        assert (
            await _fulfillment_state(harness, current, "adapter-buttons-1")
            == "DELIVERED"
        )


# ---------------------------------------------------------------------------
# Request fingerprint / @ count / observation pre-read
# ---------------------------------------------------------------------------


async def test_adapter_request_fingerprint_uses_event_identity(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script_admission(monkeypatch)
    adapter = await _adapter(harness)
    captured: list[Any] = []

    async def capture(
        original: Any,
        service: RouletteCommandService,
        request: Any,
        **kwargs: Any,
    ) -> Any:
        captured.append(request)
        return await original(service, request, **kwargs)

    _wrap(monkeypatch, "execute_group_command", capture)

    async with harness.scope("adapter-fingerprint") as current:
        await seed_binding(harness.binding_manager, current, 1)
        assert (
            await _handle(adapter, current, "adapter-fingerprint-1")
            is DeliveryOutcome.DELIVERED
        )

    assert len(captured) == 1
    request = captured[0]
    assert request.app_id == current.app_id
    assert request.group_openid == current.group_openid
    assert request.inbound_msg_id == "adapter-fingerprint-1"
    assert request.member_openid == current.member_openid
    assert request.command.intent == "create"
    assert request.target_mention_count == 0


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        pytest.param("/轮盘 开局", 0, id="none"),
        pytest.param("/轮盘 开局 <@!12345>", 1, id="user"),
        pytest.param("<@!all> /轮盘 开局", 1, id="everyone"),
    ],
)
async def test_adapter_mention_count_comes_from_real_parsed_segments(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
    content: str,
    expected: int,
) -> None:
    """The real model has no ``mentions`` field: @s come from parsed segments."""

    script_admission(monkeypatch)
    adapter = await _adapter(harness)
    captured: list[Any] = []

    async def capture(
        original: Any,
        service: RouletteCommandService,
        request: Any,
        **kwargs: Any,
    ) -> Any:
        captured.append(request)
        return await original(service, request, **kwargs)

    _wrap(monkeypatch, "execute_group_command", capture)

    async with harness.scope("adapter-mentions") as current:
        await seed_binding(harness.binding_manager, current, 1)
        message_id = "adapter-mentions-1"
        event = make_real_group_at_event(
            content,
            message_id=message_id,
            group_openid=current.group_openid,
            member_openid=current.member_openid,
            app_id=current.app_id,
        )
        assert event.mentions is None
        assert (
            await _handle(adapter, current, message_id, event=event)
            is DeliveryOutcome.DELIVERED
        )

    assert len(captured) == 1
    assert captured[0].target_mention_count == expected


async def test_adapter_does_not_pre_read_for_a_waiting_command(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script_admission(monkeypatch)
    adapter = await _adapter(harness)
    observed: list[Any] = []

    async def hook(
        original: Any,
        service: RouletteCommandService,
        group: Any,
    ) -> Any:
        observed.append(group)
        return await original(service, group)

    _wrap(monkeypatch, "observe_current", hook)

    async with harness.scope("adapter-no-observe") as current:
        await seed_binding(harness.binding_manager, current, 1)
        assert (
            await _handle(adapter, current, "adapter-no-observe-1")
            is DeliveryOutcome.DELIVERED
        )

    assert observed == [], "a waiting command must not pre-read the snapshot"


async def test_adapter_pre_reads_observation_for_an_active_write(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script_admission(monkeypatch)
    adapter = await _adapter(harness)
    observed: list[Any] = []

    async def hook(
        original: Any,
        service: RouletteCommandService,
        group: Any,
    ) -> Any:
        observed.append(group)
        return await original(service, group)

    _wrap(monkeypatch, "observe_current", hook)

    async with harness.scope("adapter-observe") as current:
        members = await seed_players(harness.binding_manager, current, 2)
        service = service_for(harness, random_source=CountingRandom())
        await create_waiting(service, current, message_id="adapter-observe-setup")
        await join_player(service, current, members[1], "adapter-observe-join")
        await start_game(service, current, members[0], "adapter-observe-start")

        assert (
            await _handle(
                adapter, current, "adapter-observe-1", text="/轮盘 开枪"
            )
            is DeliveryOutcome.DELIVERED
        )

    assert len(observed) == 1
    assert observed[0].group_openid == current.group_openid


async def test_adapter_syntax_failure_uses_the_same_path(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script_admission(monkeypatch)
    adapter = await _adapter(harness)

    async with harness.scope("adapter-syntax") as current:
        await seed_binding(harness.binding_manager, current, 1)
        sender = ScriptedQQBot(current.app_id)
        outcome = await _handle(
            adapter,
            current,
            "adapter-syntax-1",
            text="/轮盘 道具 使用 D0",
            bot=sender,
        )

        assert outcome is DeliveryOutcome.DELIVERED, "a typed syntax failure is a receipt"
        assert await _receipt_count(harness, current, "adapter-syntax-1") == 1
        assert len(sender.network_calls) == 1


# ---------------------------------------------------------------------------
# Ingress guards that need the store: R5 / R6 / R8
# ---------------------------------------------------------------------------


async def test_adapter_front_door_denies_after_the_observation_read(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R5: authority revoked after observe ⇒ zero write, zero receipt."""

    script_admission(monkeypatch, allowed_at=lambda index, _token: index > 0)
    adapter = await _adapter(harness)
    observed: list[Any] = []

    async def hook(
        original: Any,
        service: RouletteCommandService,
        group: Any,
    ) -> Any:
        observed.append(group)
        return await original(service, group)

    _wrap(monkeypatch, "observe_current", hook)

    async with harness.scope("adapter-frontdoor") as current:
        members = await seed_players(harness.binding_manager, current, 2)
        service = service_for(harness, random_source=CountingRandom())
        await create_waiting(service, current, message_id="adapter-frontdoor-setup")
        await join_player(service, current, members[1], "adapter-frontdoor-join")
        await start_game(service, current, members[0], "adapter-frontdoor-start")

        sender = ScriptedQQBot(current.app_id)
        outcome = await _handle(
            adapter,
            current,
            "adapter-frontdoor-1",
            text="/轮盘 开枪",
            bot=sender,
        )

        assert outcome is None
        assert len(observed) == 1, "the observation read happens before the gate"
        assert await _receipt_count(harness, current, "adapter-frontdoor-1") == 0
        assert sender.calls == []


async def test_adapter_absorbs_the_in_lock_rejection_silently(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R6: the same per-call recheck denies under the lock ⇒ zero effects."""

    script_admission(monkeypatch, allowed_at=lambda index, _token: index != 1)
    adapter = await _adapter(harness)

    async with harness.scope("adapter-inlock") as current:
        await seed_binding(harness.binding_manager, current, 1)
        sender = ScriptedQQBot(current.app_id)
        outcome = await _handle(adapter, current, "adapter-inlock-1", bot=sender)

        assert outcome is None, "an in-lock rejection is a silent control flow"
        assert await _receipt_count(harness, current, "adapter-inlock-1") == 0
        assert (
            await _fulfillment_state(harness, current, "adapter-inlock-1") is None
        )
        assert sender.calls == []


async def test_adapter_pre_claim_gate_leaves_the_fulfillment_unclaimed(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R8: the local gate runs before the claim, so nothing is even claimed."""

    script_admission(monkeypatch)
    adapter = await _adapter(harness)

    async def hook(
        original: Any,
        service: RouletteCommandService,
        request: Any,
        **kwargs: Any,
    ) -> Any:
        receipt = await original(service, request, **kwargs)
        adapter._runtime.freeze()
        return receipt

    _wrap(monkeypatch, "execute_group_command", hook)

    async with harness.scope("adapter-preclaim") as current:
        await seed_binding(harness.binding_manager, current, 1)
        sender = ScriptedQQBot(current.app_id)
        outcome = await _handle(adapter, current, "adapter-preclaim-1", bot=sender)

        assert outcome is None
        assert await _receipt_count(harness, current, "adapter-preclaim-1") == 1
        assert (
            await _fulfillment_state(harness, current, "adapter-preclaim-1")
            == "NOT_STARTED"
        )
        assert sender.calls == []


# ---------------------------------------------------------------------------
# Delivery exits: NO_CLAIM and the claim-time convergence
# ---------------------------------------------------------------------------


async def test_adapter_duplicate_event_never_claims_twice(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script_admission(monkeypatch)
    adapter = await _adapter(harness)

    async with harness.scope("adapter-duplicate") as current:
        await seed_binding(harness.binding_manager, current, 1)
        first = ScriptedQQBot(current.app_id, result="qq-platform-dup")
        assert (
            await _handle(adapter, current, "adapter-duplicate-1", bot=first)
            is DeliveryOutcome.DELIVERED
        )

        second = ScriptedQQBot(current.app_id)
        assert (
            await _handle(adapter, current, "adapter-duplicate-1", bot=second)
            is DeliveryOutcome.NO_CLAIM
        )

        assert len(first.network_calls) == 1
        assert second.calls == []
        assert (
            await _fulfillment_state(harness, current, "adapter-duplicate-1")
            == "DELIVERED"
        )


async def test_adapter_aged_receipt_never_sends(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The claim itself converges an expired credential: zero network."""

    script_admission(monkeypatch)
    adapter = await _adapter(harness)

    async def hook(
        original: Any,
        service: RouletteCommandService,
        receipt_id: str,
    ) -> Any:
        await _age_receipt(harness, receipt_id)
        return await original(service, receipt_id)

    _wrap(monkeypatch, "claim_fulfillment", hook)

    async with harness.scope("adapter-aged") as current:
        await seed_binding(harness.binding_manager, current, 1)
        sender = ScriptedQQBot(current.app_id)
        outcome = await _handle(adapter, current, "adapter-aged-1", bot=sender)

        assert outcome is DeliveryOutcome.NOT_DELIVERED
        assert sender.calls == []
        assert (
            await _fulfillment_state(harness, current, "adapter-aged-1")
            == "NOT_DELIVERED"
        )


# ---------------------------------------------------------------------------
# Delivery exits: build failure and the four per-effect gates
# ---------------------------------------------------------------------------


async def test_adapter_build_failure_marks_not_delivered(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script_admission(monkeypatch)
    adapter = await _adapter(harness)

    def boom(_receipt: Any) -> Any:
        raise TypeError("frozen keyboard spec is missing")  # noqa: TRY003

    monkeypatch.setattr(adapter_module, "build_qq_message", boom)

    async with harness.scope("adapter-build") as current:
        await seed_binding(harness.binding_manager, current, 1)
        sender = ScriptedQQBot(current.app_id)
        outcome = await _handle(adapter, current, "adapter-build-1", bot=sender)

        assert outcome is DeliveryOutcome.NOT_DELIVERED
        assert sender.calls == []
        assert (
            await _fulfillment_state(harness, current, "adapter-build-1")
            == "NOT_DELIVERED"
        )


async def test_adapter_slow_build_still_honours_the_claim_window(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Build before claim: time spent building counts against the window."""

    script_admission(monkeypatch)
    adapter = await _adapter(harness)
    holder: dict[str, Scope] = {}

    async def age_after_execute(
        original: Any,
        service: RouletteCommandService,
        request: Any,
        **kwargs: Any,
    ) -> Any:
        receipt = await original(service, request, **kwargs)
        # The receipt is in-window when the command commits ...
        await _age_receipt_of(
            harness, holder["scope"], request.inbound_msg_id, seconds=299
        )
        return receipt

    real_build = adapter_module.build_qq_message

    def slow_build(receipt: Any) -> Any:
        # ... and the payload build itself crosses the 300s edge.
        time.sleep(2.0)
        return real_build(receipt)

    _wrap(monkeypatch, "execute_group_command", age_after_execute)
    monkeypatch.setattr(adapter_module, "build_qq_message", slow_build)

    async with harness.scope("adapter-slowbuild") as current:
        holder["scope"] = current
        await seed_binding(harness.binding_manager, current, 1)
        sender = ScriptedQQBot(current.app_id)
        outcome = await _handle(adapter, current, "adapter-slowbuild-1", bot=sender)

        assert outcome is DeliveryOutcome.NOT_DELIVERED
        assert sender.calls == []
        assert (
            await _fulfillment_state(harness, current, "adapter-slowbuild-1")
            == "NOT_DELIVERED"
        )


async def test_adapter_post_claim_local_stop_blocks_the_send(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R9: the pure-local gate runs right after the claim."""

    script_admission(monkeypatch)
    adapter = await _adapter(harness)

    async def hook(
        original: Any,
        service: RouletteCommandService,
        receipt_id: str,
    ) -> Any:
        claim = await original(service, receipt_id)
        adapter._runtime.freeze()
        return claim

    _wrap(monkeypatch, "claim_fulfillment", hook)

    async with harness.scope("adapter-r9") as current:
        await seed_binding(harness.binding_manager, current, 1)
        sender = ScriptedQQBot(current.app_id)
        outcome = await _handle(adapter, current, "adapter-r9-1", bot=sender)

        assert outcome is DeliveryOutcome.NOT_DELIVERED
        assert sender.calls == []
        assert (
            await _fulfillment_state(harness, current, "adapter-r9-1")
            == "NOT_DELIVERED"
        )


async def test_adapter_post_claim_revocation_blocks_the_send(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R10: the per-call business recheck runs again after the claim."""

    script_admission(monkeypatch, allowed_at=lambda index, _token: index < 2)
    adapter = await _adapter(harness)

    async with harness.scope("adapter-r10") as current:
        await seed_binding(harness.binding_manager, current, 1)
        sender = ScriptedQQBot(current.app_id)
        outcome = await _handle(adapter, current, "adapter-r10-1", bot=sender)

        assert outcome is DeliveryOutcome.NOT_DELIVERED
        assert sender.calls == []
        assert (
            await _fulfillment_state(harness, current, "adapter-r10-1")
            == "NOT_DELIVERED"
        )


async def test_adapter_post_claim_expired_window_blocks_the_send(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R11: the DB-clock window is re-read after the claim."""

    script_admission(monkeypatch)
    adapter = await _adapter(harness)

    async def hook(
        original: Any,
        service: RouletteCommandService,
        receipt_id: str,
    ) -> Any:
        claim = await original(service, receipt_id)
        # The credential expires between the claim and the pre-send re-read.
        await _age_receipt(harness, receipt_id)
        return claim

    _wrap(monkeypatch, "claim_fulfillment", hook)

    async with harness.scope("adapter-r11") as current:
        await seed_binding(harness.binding_manager, current, 1)
        sender = ScriptedQQBot(current.app_id)
        outcome = await _handle(adapter, current, "adapter-r11-1", bot=sender)

        assert outcome is DeliveryOutcome.NOT_DELIVERED
        assert sender.calls == []
        assert (
            await _fulfillment_state(harness, current, "adapter-r11-1")
            == "NOT_DELIVERED"
        )


async def test_adapter_post_window_local_stop_blocks_the_send(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R12: a local stop during the window still blocks the network."""

    script_admission(monkeypatch)
    adapter = await _adapter(harness)

    async def hook(
        original: Any,
        service: RouletteCommandService,
        claim: Any,
    ) -> Any:
        allowed = await original(service, claim)
        adapter._runtime.freeze()
        return allowed

    _wrap(monkeypatch, "check_fulfillment_window", hook)

    async with harness.scope("adapter-r12") as current:
        await seed_binding(harness.binding_manager, current, 1)
        sender = ScriptedQQBot(current.app_id)
        outcome = await _handle(adapter, current, "adapter-r12-1", bot=sender)

        assert outcome is DeliveryOutcome.NOT_DELIVERED
        assert sender.calls == []
        assert (
            await _fulfillment_state(harness, current, "adapter-r12-1")
            == "NOT_DELIVERED"
        )


async def test_adapter_effect_recheck_runs_before_the_credential_window(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R10 before R11: a slow authority recheck cannot bypass the window."""

    current_holder: dict[str, Scope] = {}

    async def slow_effect(index: int, _token: Any) -> None:
        if index != 2:
            return
        # The post-claim authority recheck is slow: by the time it answers the
        # credential window has expired.  R11 must still catch that.
        await _age_receipt_of(
            harness, current_holder["scope"], "adapter-s11-1"
        )

    script_admission(monkeypatch, on_check=slow_effect)
    adapter = await _adapter(harness)

    async with harness.scope("adapter-s11") as current:
        current_holder["scope"] = current
        await seed_binding(harness.binding_manager, current, 1)
        sender = ScriptedQQBot(current.app_id)
        outcome = await _handle(adapter, current, "adapter-s11-1", bot=sender)

        assert outcome is DeliveryOutcome.NOT_DELIVERED
        assert sender.calls == []
        assert (
            await _fulfillment_state(harness, current, "adapter-s11-1")
            == "NOT_DELIVERED"
        )


# ---------------------------------------------------------------------------
# Delivery exits: typed refusal, unknown post-send outcomes, cancellation
# ---------------------------------------------------------------------------


async def test_adapter_typed_refusal_marks_not_delivered(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script_admission(monkeypatch)
    adapter = await _adapter(harness)

    async with harness.scope("adapter-refused") as current:
        await seed_binding(harness.binding_manager, current, 1)
        sender = ScriptedQQBot(
            current.app_id,
            mode="fail_before_send",
            exc=SendNotAcceptedError("credentials expired"),
        )
        outcome = await _handle(adapter, current, "adapter-refused-1", bot=sender)

        assert outcome is DeliveryOutcome.NOT_DELIVERED
        assert len(sender.calls) == 1
        assert sender.network_calls == []
        assert (
            await _fulfillment_state(harness, current, "adapter-refused-1")
            == "NOT_DELIVERED"
        )


async def test_adapter_post_send_timeout_is_unknown(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script_admission(monkeypatch)
    adapter = await _adapter(harness)

    async with harness.scope("adapter-timeout") as current:
        await seed_binding(harness.binding_manager, current, 1)
        sender = ScriptedQQBot(
            current.app_id,
            mode="fail_after_send",
            exc=TimeoutError("boom"),
        )
        outcome = await _handle(adapter, current, "adapter-timeout-1", bot=sender)

        assert outcome is DeliveryOutcome.UNKNOWN
        assert len(sender.network_calls) == 1
        assert (
            await _fulfillment_state(harness, current, "adapter-timeout-1")
            == "PENDING_CONFIRMATION"
        )


async def test_adapter_missing_platform_id_is_unknown(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The send happened but no usable id: never a fabricated confirmation."""

    script_admission(monkeypatch)
    adapter = await _adapter(harness)

    async with harness.scope("adapter-noid") as current:
        await seed_binding(harness.binding_manager, current, 1)
        sender = ScriptedQQBot(current.app_id, result=None)
        outcome = await _handle(adapter, current, "adapter-noid-1", bot=sender)

        assert outcome is DeliveryOutcome.UNKNOWN
        assert len(sender.network_calls) == 1
        assert (
            await _fulfillment_state(harness, current, "adapter-noid-1")
            == "PENDING_CONFIRMATION"
        )


async def test_adapter_mark_failure_after_send_is_unknown(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script_admission(monkeypatch)
    adapter = await _adapter(harness)

    async def hook(
        original: Any,
        service: RouletteCommandService,
        claim: Any,
        **kwargs: Any,
    ) -> Any:
        del original, service, claim, kwargs
        raise StorageUnavailableError("forced storage failure")  # noqa: TRY003

    _wrap(monkeypatch, "mark_delivered", hook)

    async with harness.scope("adapter-markfail") as current:
        await seed_binding(harness.binding_manager, current, 1)
        sender = ScriptedQQBot(current.app_id)
        outcome = await _handle(adapter, current, "adapter-markfail-1", bot=sender)

        assert outcome is DeliveryOutcome.UNKNOWN
        assert len(sender.network_calls) == 1
        assert (
            await _fulfillment_state(harness, current, "adapter-markfail-1")
            == "PENDING_CONFIRMATION"
        )


async def test_adapter_cancellation_is_not_swallowed(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script_admission(monkeypatch)
    adapter = await _adapter(harness)

    async with harness.scope("adapter-cancel") as current:
        await seed_binding(harness.binding_manager, current, 1)
        sender = ScriptedQQBot(current.app_id, mode="cancel")
        with pytest.raises(asyncio.CancelledError):
            await _handle(adapter, current, "adapter-cancel-1", bot=sender)

        assert len(sender.network_calls) == 1
        assert (
            await _fulfillment_state(harness, current, "adapter-cancel-1")
            == "PENDING_CONFIRMATION"
        )


async def test_adapter_cancelled_send_keeps_pending_and_the_committed_win(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-0013: a cancelled send stays PENDING and rolls nothing back."""

    script_admission(monkeypatch)
    adapter = await _adapter(harness)

    async with harness.scope("adapter-cancel-win") as current:
        members = await seed_players(harness.binding_manager, current, 2)
        setup = service_for(harness, random_source=CountingRandom())
        await create_waiting(setup, current, message_id="adapter-cancel-win-create")
        await join_player(setup, current, members[1], "adapter-cancel-win-join")
        await start_game(setup, current, members[0], "adapter-cancel-win-start")

        sender = ScriptedQQBot(current.app_id, mode="cancel")
        with pytest.raises(asyncio.CancelledError):
            await _handle(
                adapter,
                current,
                "adapter-cancel-win-forfeit",
                text="/轮盘 弃权",
                bot=sender,
            )

        assert len(sender.network_calls) == 1
        assert (
            await _fulfillment_state(
                harness, current, "adapter-cancel-win-forfeit"
            )
            == "PENDING_CONFIRMATION"
        )
        async with harness.session_factory() as session:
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
        assert int(wins or 0) == 1, "the committed win must never be rolled back"


# ---------------------------------------------------------------------------
# Pinned order: build -> claim -> local -> effect -> window -> local -> send -> mark
# ---------------------------------------------------------------------------


async def test_adapter_delivery_order_is_pinned(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []

    async def note_effect(index: int, _token: Any) -> None:
        # 0 = front door, 1 = in-lock, 2 = post-claim (the delivery's R10).
        if index == 2:
            events.append("effect")

    script_admission(monkeypatch, on_check=note_effect)
    adapter = await _adapter(harness)

    real_build = adapter_module.build_qq_message

    def recording_build(receipt: Any) -> Any:
        events.append("build")
        return real_build(receipt)

    monkeypatch.setattr(adapter_module, "build_qq_message", recording_build)

    async def claim_hook(
        original: Any,
        service: RouletteCommandService,
        receipt_id: str,
    ) -> Any:
        events.append("claim")
        return await original(service, receipt_id)

    async def window_hook(
        original: Any,
        service: RouletteCommandService,
        claim: Any,
    ) -> Any:
        events.append("window")
        return await original(service, claim)

    async def mark_hook(
        original: Any,
        service: RouletteCommandService,
        claim: Any,
        **kwargs: Any,
    ) -> Any:
        events.append("mark")
        return await original(service, claim, **kwargs)

    _wrap(monkeypatch, "claim_fulfillment", claim_hook)
    _wrap(monkeypatch, "check_fulfillment_window", window_hook)
    _wrap(monkeypatch, "mark_delivered", mark_hook)

    class RecordingSender(ScriptedQQBot):
        async def send_to_group(self, *args: Any, **kwargs: Any) -> Any:
            events.append("send")
            return await super().send_to_group(*args, **kwargs)

    async with harness.scope("adapter-order") as current:
        await seed_binding(harness.binding_manager, current, 1)
        sender = RecordingSender(current.app_id)
        assert (
            await _handle(adapter, current, "adapter-order-1", bot=sender)
            is DeliveryOutcome.DELIVERED
        )

    assert events == ["build", "claim", "effect", "window", "send", "mark"]
