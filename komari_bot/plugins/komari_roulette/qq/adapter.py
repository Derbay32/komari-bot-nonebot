"""Deep QQ adapter for the Russian roulette plugin (TSK-267).

One cohesive deep module owns the whole QQ lane for a single inbound group-@
message:

* strict ingress eligibility and the real admission handoff token (R1-R3);
* the observation pre-read, active writes only (R4);
* the mandatory front-door business recheck after that read (R5) and the same
  per-call recheck again under the group advisory lock (R6);
* the pre-claim local runtime gate (R8);
* the one-shot delivery of the committed receipt, pinned to
  build -> claim -> local (R9) -> per-call effect (R10) -> DB-clock credential
  window (R11) -> post-window local (R12) -> send -> mark;
* the frozen-receipt payload projection and the ADR-0013 keyboard
  materialization.

The only external platform seam is :class:`QQMessageSender` (a real
``nonebot.adapters.qq.Bot`` in production, a lightweight recording bot in
tests).  Authority is never decided here: :class:`~..runtime.RouletteRuntime`
owns both the pure-local switch/stop predicate and the per-effect business
recheck, and ``group_admission`` owns the admission decision itself.

This module never reads configuration, never re-renders a receipt, never
retries and never rolls a domain fact back after a send has started.  Logs carry
constant labels and ``type(error).__name__`` only: never a message body, a
platform id, a credential or a token.
"""

from __future__ import annotations

import asyncio
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Protocol

from nonebot import logger
from nonebot.adapters.qq.event import GroupAtMessageCreateEvent
from nonebot.adapters.qq.message import Message, MessageSegment

from komari_bot.plugins import group_admission

from ..command_service import (
    OBSERVED_ACTIVE_WRITES,
    CommandRequest,
    EffectCheckRejectedError,
    FulfillmentState,
)
from .keyboard import keyboard_from_spec
from .parser import parse_command

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from nonebot.adapters.qq import Bot as QQBot

    from komari_bot.plugins.group_admission import QQAdmissionToken

    from ..command_service import (
        CommandReceipt,
        FulfillmentClaim,
        Observation,
        RouletteCommandService,
    )
    from ..runtime import RouletteRuntime

#: Segment types that count as a real @ in a parsed QQ message.
_MENTION_SEGMENT_TYPES = frozenset({"mention_user", "mention_everyone"})


class SendNotAcceptedError(RuntimeError):
    """The sender explicitly refused the message before any network call."""


class DeliveryOutcome(StrEnum):
    """Result of one delivery attempt for one committed receipt."""

    DELIVERED = "delivered"
    NOT_DELIVERED = "not_delivered"
    UNKNOWN = "unknown"
    NO_CLAIM = "no_claim"


class QQMessageSender(Protocol):
    """The sole platform seam; a real QQ ``Bot`` and test bots both satisfy it."""

    async def send_to_group(
        self,
        group_openid: str,
        message: Message,
        *,
        msg_id: str | None = None,
        msg_seq: int | None = None,
    ) -> object: ...


def build_qq_message(receipt: CommandReceipt) -> Message:
    """Rebuild the frozen Markdown body and keyboard as a real QQ ``Message``.

    A pure projection of the committed receipt: no config read, no re-render, no
    game-state read.  A malformed frozen keyboard spec is a build failure and is
    never retrofitted from the live configuration.
    """

    spec = receipt.reply.metadata.get("keyboard")
    if not isinstance(spec, str):
        raise TypeError("frozen keyboard spec is missing")  # noqa: TRY003
    message = Message()
    message += MessageSegment.markdown(receipt.reply.body)
    keyboard = keyboard_from_spec(spec)
    # TSK-266 1F: no buttons means no keyboard field at all.  An empty ``rows``
    # list must not become an empty ``keyboard`` segment on the wire.
    if keyboard.content is not None and keyboard.content.rows:
        message += MessageSegment.keyboard(keyboard)
    return message


def _platform_message_id(response: object) -> str | None:
    """Extract the platform message id, or ``None`` when it is unusable.

    Real ``PostGroupMessagesReturn.id`` is ``str | None`` and a test bot may
    return a bare id string; anything else (``None``, a dict, an object with no
    ``id``) cannot confirm delivery and must never be stringified.
    """

    value = getattr(response, "id", response)
    if isinstance(value, str) and value.strip():
        return value
    return None


class RouletteQQAdapter:
    """Own the single QQ lane: inbound event in, at most one delivery out."""

    def __init__(
        self,
        *,
        service: RouletteCommandService,
        runtime: RouletteRuntime,
    ) -> None:
        self._service = service
        self._runtime = runtime

    async def handle(  # noqa: PLR0911 — 一个守卫一个真实不处理分支
        self,
        bot: QQBot,
        event: object,
        *,
        state: Mapping[str, Any] | None = None,
    ) -> DeliveryOutcome | None:
        """Handle one QQ group-@ event; ``None`` means no delivery was started.

        Every guard that cannot identify a real, admitted roulette command for
        *this* bot/group/member/message returns silently: the matcher stays
        inert, no domain write happens and no platform call is made.
        """

        # R1: strict event type.  A plain group message, a C2C message and a
        # guild direct message are all different model classes on purpose.
        if type(event) is not GroupAtMessageCreateEvent:
            return None
        group_openid = event.group_openid
        inbound_msg_id = event.id
        member_openid = getattr(event.author, "member_openid", None)
        if not (
            isinstance(group_openid, str)
            and group_openid.strip()
            and isinstance(inbound_msg_id, str)
            and inbound_msg_id.strip()
            and isinstance(member_openid, str)
            and member_openid.strip()
        ):
            return None
        # R2/R3: the live handoff token is the single authority, and it must be
        # a business token bound to exactly this app/group/member/message.
        token = group_admission.get_qq_admission_token(state)
        if token is None or not self._token_binds_to_event(
            token,
            bot=bot,
            group_openid=group_openid,
            member_openid=member_openid,
            inbound_msg_id=inbound_msg_id,
        ):
            return None
        message = event.get_message()
        command = parse_command(message.extract_plain_text())
        if command is None:
            return None
        request = CommandRequest(
            app_id=bot.self_id,
            group_openid=group_openid,
            inbound_msg_id=inbound_msg_id,
            member_openid=member_openid,
            command=command,
            target_mention_count=sum(
                1 for segment in message if segment.type in _MENTION_SEGMENT_TYPES
            ),
        )
        # R4: a read, not an authority — only active writes need the snapshot.
        observation: Observation | None = None
        if command.intent in OBSERVED_ACTIVE_WRITES:
            observation = await self._service.observe_current(request.group)
        # One per-call recheck for *this* call, capturing the original token.  It
        # is the mandatory front door (R5, after observe) and the same object is
        # handed to the service (R6, under the group lock) and to the delivery
        # (R10, after the claim): authority is never re-minted from the receipt
        # and never shared across concurrent groups.
        effect_check = self._effect_check(token)
        if not await effect_check():
            return None
        try:
            receipt = await self._service.execute_group_command(
                request,
                observation=observation,
                effect_check=effect_check,
            )
        except EffectCheckRejectedError:
            # Authority turned false while the command queued on the group lock:
            # a silent no-effect control flow, never an error reply.
            return None
        # R8: pre-claim local gate.  Nothing is claimed when the runtime already
        # stopped, so an unclaimed receipt stays `NOT_STARTED`.
        if not self._runtime_accepts(phase="发送前实时核查"):
            return None
        return await self._deliver(receipt, bot, token)

    async def _deliver(  # noqa: PLR0911 — 每个结果分支都是一个真实结局
        self,
        receipt: CommandReceipt,
        sender: QQMessageSender,
        token: QQAdmissionToken,
    ) -> DeliveryOutcome:
        """One-shot delivery of one committed receipt, in the pinned order.

        Build -> claim -> local (R9) -> per-call effect (R10) -> DB-clock window
        (R11) -> post-window local (R12) -> send -> mark.  R10 runs *before* R11
        so a slow authority recheck can never consume the credential window
        without a fresh PG-clock verification, and R12 stays strictly local so
        nothing after the window reopens a remote/DB authority read.
        """

        message, build_error = self._build(receipt)
        claim = await self._service.claim_fulfillment(receipt.receipt_id)
        if claim is None:
            # Already claimed / delivered: the platform idempotency key absorbs
            # a duplicate event and this call sends nothing.
            return DeliveryOutcome.NO_CLAIM
        if claim.state is not FulfillmentState.PENDING_CONFIRMATION:
            # The claim is the only send authorization: an expired receipt was
            # already converged atomically to NOT_DELIVERED inside the claim.
            return DeliveryOutcome.NOT_DELIVERED
        if build_error is not None or message is None:
            logger.warning(
                "[Roulette] 冻结载荷构建失败，本次不发送: error_type={}",
                type(build_error).__name__,
            )
            await self._service.mark_not_delivered(claim)
            return DeliveryOutcome.NOT_DELIVERED
        if not await self._local_allowed(claim, phase="发送前运行时重核"):
            return DeliveryOutcome.NOT_DELIVERED
        if not await self._effect_allowed(claim, token):
            return DeliveryOutcome.NOT_DELIVERED
        if not await self._window_allowed(claim):
            return DeliveryOutcome.NOT_DELIVERED
        if not await self._local_allowed(claim, phase="窗口后本地运行态复核"):
            return DeliveryOutcome.NOT_DELIVERED
        try:
            response = await sender.send_to_group(
                receipt.group_openid,
                message,
                msg_id=receipt.inbound_msg_id,
                msg_seq=1,
            )
        except SendNotAcceptedError:
            await self._service.mark_not_delivered(claim)
            return DeliveryOutcome.NOT_DELIVERED
        except asyncio.CancelledError:
            # The send may or may not have happened: leave the claim pending and
            # let the platform idempotency key absorb a duplicate event.
            raise
        except Exception as error:
            logger.warning(
                "[Roulette] QQ 发送结果不确定，保持待确认: error_type={}",
                type(error).__name__,
            )
            return DeliveryOutcome.UNKNOWN
        try:
            platform_message_id = _platform_message_id(response)
            if platform_message_id is None:
                # The send happened but the platform gave no usable id: keep
                # PENDING_CONFIRMATION and never fabricate an id.
                logger.warning("[Roulette] 平台回执缺少可用消息 ID，保持待确认")
                return DeliveryOutcome.UNKNOWN
            await self._service.mark_delivered(
                claim,
                platform_message_id=platform_message_id,
            )
        except Exception as error:
            logger.warning(
                "[Roulette] 履约确认写入失败，发送已发生且不重发: error_type={}",
                type(error).__name__,
            )
            return DeliveryOutcome.UNKNOWN
        return DeliveryOutcome.DELIVERED

    # ------------------------------------------------------------------
    # Authority seams (the runtime owner decides, this module only asks)
    # ------------------------------------------------------------------

    def _effect_check(self, token: QQAdmissionToken) -> Callable[[], Awaitable[bool]]:
        """Build the per-call business recheck closure for *this* token."""

        async def check() -> bool:
            return await self._runtime.check_qq_business_effect(token)

        return check

    def _runtime_accepts(self, *, phase: str) -> bool:
        """Read the owner-level local authority, failing closed and never raising.

        Strictly pure local: no network and no database round trip, so the same
        predicate is safe both before the claim and after the final DB-clock
        credential window.
        """

        try:
            return bool(self._runtime.accepting)
        except Exception as error:
            logger.warning(
                "[Roulette] {}失败，故障关闭: error_type={}",
                phase,
                type(error).__name__,
            )
            return False

    async def _local_allowed(self, claim: FulfillmentClaim, *, phase: str) -> bool:
        """Run one post-claim local check; a rejection converges the claim."""

        if self._runtime_accepts(phase=phase):
            return True
        await self._service.mark_not_delivered(claim)
        return False

    async def _async_gate_allowed(
        self,
        claim: FulfillmentClaim,
        *,
        phase: str,
        check: Callable[[], Awaitable[bool]],
    ) -> bool:
        """Run one awaited post-claim authority check, converging the claim.

        Both awaited post-claim gates (the per-call business recheck R10 and the
        DB-clock credential-window recheck R11) share this one scaffold: a
        raising check is fail-closed under a constant-label warning, a ``False``
        answer is a real rejection, and either outcome records ``NOT_DELIVERED``
        so nothing stays stuck in ``PENDING_CONFIRMATION``.  ``asyncio.
        CancelledError`` is a cancellation, not a rejected check.
        """

        try:
            allowed = await check()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.warning(
                "[Roulette] {}失败，故障关闭: error_type={}",
                phase,
                type(error).__name__,
            )
            await self._service.mark_not_delivered(claim)
            return False
        if not allowed:
            await self._service.mark_not_delivered(claim)
            return False
        return True

    async def _effect_allowed(
        self,
        claim: FulfillmentClaim,
        token: QQAdmissionToken,
    ) -> bool:
        """Final per-call authority recheck after the claim, before the network.

        R10 in the pinned order.  Resolved for *this* receipt (the closure
        captured the original token), so two concurrent groups never share a
        decision.
        """

        async def check() -> bool:
            return await self._runtime.check_qq_business_effect(token)

        return await self._async_gate_allowed(
            claim,
            phase="发送前最终裁决",
            check=check,
        )

    async def _window_allowed(self, claim: FulfillmentClaim) -> bool:
        """Authoritative pre-send credential-window recheck from the DB clock.

        R11 in the pinned order: this is the *last* remote/DB authority and runs
        immediately before any network call, so the claim alone is never treated
        as authority.  Nothing after it may touch the network or database.
        """

        return await self._async_gate_allowed(
            claim,
            phase="发送前凭证窗口重核",
            check=lambda: self._service.check_fulfillment_window(claim),
        )

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _build(self, receipt: CommandReceipt) -> tuple[Message | None, Exception | None]:
        """Project the frozen payload, absorbing a build failure for the caller."""

        try:
            return build_qq_message(receipt), None
        except Exception as error:  # 预发送阶段的显式失败：绝不发送、绝不重试
            return None, error

    @staticmethod
    def _token_binds_to_event(
        token: QQAdmissionToken,
        *,
        bot: QQBot,
        group_openid: str,
        member_openid: str,
        inbound_msg_id: str,
    ) -> bool:
        """Require a business-scoped token whose identity matches the event.

        A binding / binding-challenge token (or a token minted for another app,
        group, member or message) must never authorize a business command.
        """

        return (
            token.scope == "business"
            and token.app_id == bot.self_id
            and token.group_openid == group_openid
            and token.member_openid == member_openid
            and token.qq_message_id == inbound_msg_id
        )


__all__ = [
    "DeliveryOutcome",
    "QQMessageSender",
    "RouletteQQAdapter",
    "SendNotAcceptedError",
    "build_qq_message",
]
