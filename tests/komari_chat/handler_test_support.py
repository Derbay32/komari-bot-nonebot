"""Shared collaborator doubles for peripheral ``komari_chat`` handler tests.

These doubles satisfy the structural Protocols declared in
``komari_bot.plugins.komari_chat.handlers.message_handler`` so peripheral test
suites can construct real ``MessageHandler`` instances instead of bypassing
``__init__`` via ``__new__``.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from komari_bot.decision.dispatch import DecisionDispatch
from komari_bot.decision.jev import (
    DecisionMessage,
    DecisionRequest,
    DecisionResult,
    EventIdentity,
)
from komari_bot.plugins.komari_chat.handlers.message_handler import MessageHandler
from komari_bot.plugins.komari_chat.services.chat_result import ReplyResult

if TYPE_CHECKING:
    from komari_bot.context.redis_store import MessageSchema
    from komari_bot.decision.engine_protocol import DecisionEngineProtocol
    from komari_bot.plugins.komari_chat.handlers.message_handler import (
        ConversationFlushGetter,
        DshChatServiceProtocol,
        HindsightMemoryProtocol,
        ProactiveLeaseProtocol,
        ProactiveReservationProtocol,
        RecentContextStoreProtocol,
    )
    from komari_bot.plugins.komari_chat.services.image_failure import (
        ImageFailureSummary,
    )
    from komari_bot.plugins.komari_chat.services.proactive_reservation import (
        ReservationDenied,
    )

DEFAULT_TEST_TIMESTAMP = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


class NoopDecisionEngine:
    """Decision engine double for tests whose dispatch never consults it."""

    async def evaluate(self, request: DecisionRequest) -> DecisionResult:
        del request
        msg = "unexpected decision engine evaluate call"
        raise AssertionError(msg)

    async def claim_handoff(
        self,
        request: DecisionRequest,
        result: DecisionResult,
        route: str,
    ) -> bool:
        del request, result, route
        msg = "unexpected decision engine claim_handoff call"
        raise AssertionError(msg)

    async def observe_delivered(
        self,
        message: DecisionMessage,
        *,
        protocol: str,
        account_id: str,
        received_at: datetime,
    ) -> None:
        del message, protocol, account_id, received_at
        msg = "unexpected decision engine observe_delivered call"
        raise AssertionError(msg)


class ScriptedDecisionEngine:
    """Real ``DecisionEngineProtocol`` double returning one frozen result."""

    def __init__(
        self,
        result: DecisionResult,
        *,
        claim_allowed: bool = True,
    ) -> None:
        self.result = result
        self.claim_allowed = claim_allowed
        self.evaluate_calls: list[DecisionRequest] = []
        self.claim_routes: list[str] = []
        self.observed: list[DecisionMessage] = []

    async def evaluate(self, request: DecisionRequest) -> DecisionResult:
        self.evaluate_calls.append(request)
        return self.result

    async def claim_handoff(
        self,
        request: DecisionRequest,
        result: DecisionResult,
        route: str,
    ) -> bool:
        del request, result
        self.claim_routes.append(route)
        return self.claim_allowed

    async def observe_delivered(
        self,
        message: DecisionMessage,
        *,
        protocol: str,
        account_id: str,
        received_at: datetime,
    ) -> None:
        del protocol, account_id, received_at
        self.observed.append(message)


class NoopProactiveReservation:
    """Reservation double that fails loudly if an unexpected reserve happens."""

    async def reserve(
        self,
        group_id: str,
        reservation_id: str,
    ) -> ProactiveLeaseProtocol | ReservationDenied:
        del group_id, reservation_id
        msg = "unexpected proactive reservation call"
        raise AssertionError(msg)


class NullRecentContext:
    """Minimal recent-context store double satisfying the handler Protocol."""

    def __init__(self) -> None:
        self.redis: object = object()
        self.pushed: list[tuple[str, MessageSchema]] = []

    async def get_buffer(
        self,
        group_id: str,
        limit: int = 10,
    ) -> list[MessageSchema]:
        del group_id, limit
        return []

    async def push_message(
        self,
        group_id: str,
        message: MessageSchema,
    ) -> None:
        self.pushed.append((group_id, message))


def build_handler(
    *,
    redis: RecentContextStoreProtocol,
    hindsight_memory: HindsightMemoryProtocol,
    proactive_reservation: ProactiveReservationProtocol | None = None,
    decision_engine: DecisionEngineProtocol | None = None,
    dsh_chat: DshChatServiceProtocol | None = None,
    conversation_flush_getter: ConversationFlushGetter | None = None,
) -> MessageHandler:
    """Construct a real ``MessageHandler`` with explicit collaborators."""
    return MessageHandler(
        redis=redis,
        hindsight_memory=hindsight_memory,
        proactive_reservation=proactive_reservation or NoopProactiveReservation(),
        decision_engine=decision_engine or NoopDecisionEngine(),
        dsh_chat=dsh_chat,
        conversation_flush_getter=conversation_flush_getter or (lambda: None),
    )


def make_decision_request(
    *,
    group_id: str,
    message_id: str,
    user_id: str,
    text: str,
    account_id: str = "bot-1",
    timestamp: datetime = DEFAULT_TEST_TIMESTAMP,
    display_name: str = "",
    dispatch_id: str | None = None,
    real_platform_at: bool = False,
    reply_to_bot: bool = False,
) -> DecisionRequest:
    """Build one frozen request for real ``DecisionDispatch`` carriers."""
    request = DecisionRequest(
        event=EventIdentity(
            protocol="onebot_v11",
            account_id=account_id,
            group_id=group_id,
            message_id=message_id,
        ),
        target=DecisionMessage(
            message_id=message_id,
            group_id=group_id,
            sender_id=user_id,
            text=text,
            timestamp=timestamp,
            display_name=display_name,
        ),
        received_at=timestamp,
        real_platform_at=real_platform_at,
        reply_to_bot=reply_to_bot,
    )
    if dispatch_id is None:
        return request
    return replace(request, dispatch_id=dispatch_id)


def scripted_dispatch(
    *,
    result: DecisionResult,
    group_id: str,
    message_id: str,
    user_id: str,
    text: str,
    account_id: str = "bot-1",
    claim_allowed: bool = True,
    real_platform_at: bool = False,
    reply_to_bot: bool = False,
) -> tuple[DecisionDispatch, ScriptedDecisionEngine]:
    """Build a real dispatch carrier plus the engine it evaluates against."""
    engine = ScriptedDecisionEngine(result, claim_allowed=claim_allowed)
    request = make_decision_request(
        group_id=group_id,
        message_id=message_id,
        user_id=user_id,
        text=text,
        account_id=account_id,
        real_platform_at=real_platform_at,
        reply_to_bot=reply_to_bot,
    )
    return DecisionDispatch(request), engine


def chat_result(
    content: str = "回复",
    *,
    favorability_delta: int | None = 0,
    favorability_reason: str | None = "无变化",
    image_failure_summary: ImageFailureSummary | None = None,
) -> ReplyResult:
    """Build one validated reply result with test defaults."""
    return ReplyResult(
        content=content,
        favorability_delta=favorability_delta,
        favorability_reason=favorability_reason,
        image_failure_summary=image_failure_summary,
    )


__all__ = [
    "DEFAULT_TEST_TIMESTAMP",
    "NoopDecisionEngine",
    "NoopProactiveReservation",
    "NullRecentContext",
    "ScriptedDecisionEngine",
    "build_handler",
    "chat_result",
    "make_decision_request",
    "scripted_dispatch",
]
