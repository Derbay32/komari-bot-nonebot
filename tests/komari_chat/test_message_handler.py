"""Komari Chat 消息处理器测试。"""

from __future__ import annotations

import asyncio
import dataclasses
from datetime import datetime
from importlib import import_module
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

from nonebot.adapters.onebot.v11 import Message, MessageSegment
from nonebot.adapters.onebot.v11.event import Reply, Sender

from komari_bot.context.redis_store import MessageSchema
from komari_bot.decision.dispatch import DecisionDispatch
from komari_bot.decision.jev import (
    BusinessRoute,
    DecisionReason,
    DecisionResult,
    DecisionStatus,
    ReplyEligibility,
)
from komari_bot.plugins.komari_chat.handlers.message_handler import (
    MessageHandler,
    PendingReply,
    ReplyFailureInfo,
    ResolvedReplyContext,
)
from komari_bot.plugins.komari_chat.services.chat_result import ReplyResult
from komari_bot.plugins.komari_chat.services.dsh_chat_service import (
    ImageTransportTaskError,
)
from komari_bot.plugins.komari_chat.services.image_failure import (
    ImageFailureSummary,
    ImageUnderstandingFailureError,
)
from komari_bot.plugins.komari_chat.services.reply_context import ReplyContext
from komari_bot.plugins.komari_chat.services.reply_delivery_onebot import (
    ReplyDeliveryResult,
)
from tests.komari_chat.handler_test_support import (
    ScriptedDecisionEngine,
    chat_result,
    make_decision_request,
)
from tests.komari_chat.handler_test_support import (
    build_handler as build_shared_handler,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent

    from komari_bot.plugins.komari_chat.handlers.message_handler import (
        ReplySendCallback,
        ReplyTriggeredCallback,
    )
    from komari_bot.plugins.komari_chat.services.dsh_chat_service import (
        ChatConfigLike,
    )
    from komari_bot.plugins.komari_memory import HindsightRecallSession
import pytest

message_handler_module = import_module(
    "komari_bot.plugins.komari_chat.handlers.message_handler"
)
proactive_reservation_module = import_module(
    "komari_bot.plugins.komari_chat.services.proactive_reservation"
)
user_data_module = import_module("komari_bot.plugins.user_data")
ReservationDenied = proactive_reservation_module.ReservationDenied


def _patch_both_configs(
    monkeypatch: "pytest.MonkeyPatch",
    stub: "Callable[[], object]",
) -> None:
    """TSK-192 phase B: chat and context config seams share a duck-typed stub.

    The tested path reads chat fields through ``get_config`` and shared
    conversation policy through ``get_context_config``.
    """
    monkeypatch.setattr(message_handler_module, "get_config", stub)
    monkeypatch.setattr(message_handler_module, "get_context_config", stub)


from tests.komari_chat.hindsight_recall_support import FakeHindsightMemory


@pytest.fixture(autouse=True)
def _deny_superuser(monkeypatch: pytest.MonkeyPatch) -> None:
    """The handler asks SUPERUSER permission; tests exercise ordinary users."""

    async def _not_superuser(_bot: object, _event: object) -> bool:
        return False

    monkeypatch.setattr(message_handler_module, "SUPERUSER", _not_superuser)


class _DebugFavorabilityWriteError(AssertionError):
    """Debug must never reach the user-data favorability write entry."""


class _FakeDshChat:
    """Capture the handler-to-DSH seam without running a model."""

    def __init__(
        self,
        *,
        content: str = "生成成功",
        delta: int | None = 1,
        reason: str | None = "测试",
        error: BaseException | None = None,
        image_failure_summary: ImageFailureSummary | None = None,
    ) -> None:
        self.content = content
        self.delta = delta
        self.reason = reason
        self.error = error
        self.image_failure_summary = image_failure_summary
        self.calls: list[dict[str, object]] = []

    async def generate(
        self,
        *,
        message: MessageSchema,
        recent_messages: Sequence[MessageSchema],
        reply_context: ReplyContext | None,
        recall_session: HindsightRecallSession,
        request_trace_id: str,
        config: ChatConfigLike,
        bot_nickname: str,
        caller_is_superuser: bool = False,
        image_urls: Sequence[str] | None = None,
    ) -> ReplyResult:
        del recall_session, config
        self.calls.append(
            {
                "message": message,
                "recent_messages": recent_messages,
                "reply_context": reply_context,
                "request_trace_id": request_trace_id,
                "bot_nickname": bot_nickname,
                "caller_is_superuser": caller_is_superuser,
                "image_urls": image_urls,
            }
        )
        if self.error is not None:
            raise self.error
        return chat_result(
            content=self.content,
            favorability_delta=self.delta,
            favorability_reason=self.reason,
            image_failure_summary=self.image_failure_summary,
        )


class _FakeEvent:
    def __init__(
        self,
        text: str,
        *,
        to_me: bool = False,
        reply: Reply | None = None,
        self_id: int = 669293859,
        user_id: str = "user-1",
        group_id: str = "group-1",
        message_id: str = "msg-1",
        nickname: str = "测试用户",
        message: list[object] | None = None,
        platform_summoned: bool = False,
    ) -> None:
        self.text = text
        self._text = text
        self.to_me = to_me
        self.reply = reply
        self.self_id = self_id
        self.user_id = user_id
        self.group_id = group_id
        self.message_id = message_id
        self.nickname = nickname
        self.sender = SimpleNamespace(nickname=nickname, card=nickname)
        self.message = message if message is not None else []
        self.platform_summoned = platform_summoned

    def get_plaintext(self) -> str:
        return self._text


def _chat_memory_stub(**overrides: object) -> SimpleNamespace:
    """Combined chat/context config stub for handler-level tests."""
    values: dict[str, object] = {
        "proactive_enabled": False,
        "context_messages_limit": 10,
        "context_max_utf8_bytes": 24_000,
        "context_max_estimated_tokens": 6_000,
        "summary_max_buffer_size": 500,
        "memory_search_limit": 3,
        "knowledge_enabled": False,
        "knowledge_limit": 3,
        "bot_nickname": "小鞠",
        "memory_agent_lock_timeout_seconds": 5,
        "face_reaction_enabled": False,
        "face_reaction_id": "76",
        "image_understanding_mode": "delegated",
        # TSK-194：图片下载预算 8 项字段（与配置 Schema/迁移 0015 默认值一致；
        # ImageDownloadPolicy.from_config 不再对缺字段回退隐藏默认，fixture 必须显式提供）
        "vision_image_download_max_count": 4,
        "vision_image_download_max_bytes": 8 * 1024 * 1024,
        "vision_image_download_total_max_bytes": 20 * 1024 * 1024,
        "vision_image_download_max_pixels": 40_000_000,
        "vision_image_download_concurrency": 2,
        "vision_image_download_connect_timeout_seconds": 5.0,
        "vision_image_download_read_timeout_seconds": 30.0,
        "vision_image_download_total_timeout_seconds": 45.0,
        "error_notify_enabled": False,
        "agent_max_rounds": 10,
        "agent_max_tool_calls_per_round": 4,
        "agent_max_total_tool_calls": 20,
        # TSK-193：工具调用约束模式（与配置 Schema 默认值一致；
        # from_config 不再对缺字段回退隐藏默认，fixture 必须显式提供）
        "agent_tool_call_mode": "required",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class _FakeRedis:
    def __init__(
        self,
        history: list[MessageSchema] | None = None,
        *,
        get_buffer_error: BaseException | None = None,
    ) -> None:
        self.history = list(history or [])
        self.buffer_calls: list[dict[str, object]] = []
        self.pushed_messages: list[MessageSchema] = []
        self.get_buffer_error = get_buffer_error
        self._redis_client = _FakeCooldownRedis()

    @property
    def redis(self) -> object:
        return self._redis_client

    async def get_buffer(self, group_id: str, limit: int = 100) -> list[MessageSchema]:
        self.buffer_calls.append({"group_id": group_id, "limit": limit})
        if self.get_buffer_error is not None:
            raise self.get_buffer_error
        return list(self.history[-limit:])

    async def push_message(self, group_id: str, message: MessageSchema) -> None:
        del group_id
        self.pushed_messages.append(message)
        self.history.append(message)


class _FakeCooldownRedis:
    """Minimal Redis SET client needed by failure-notification cooldowns."""

    async def set(
        self,
        key: str,
        value: object,
        *,
        ex: int | None = None,
        nx: bool = False,
    ) -> bool:
        del key, value, ex, nx
        return True


class _FakeBot:
    def __init__(
        self,
        payload: dict[str, object] | Exception | None = None,
        *,
        self_id: str = "bot-1",
    ) -> None:
        self.payload = payload
        self.self_id = self_id
        self.type = "OneBot V11"
        self.calls: list[int] = []

    async def get_msg(self, *, message_id: int) -> dict[str, object]:
        self.calls.append(message_id)
        if isinstance(self.payload, Exception):
            raise self.payload
        if self.payload is None:
            raise RuntimeError
        return self.payload


def _build_sender(
    user_id: int,
    *,
    nickname: str = "tester",
    card: str | None = None,
) -> Sender:
    return Sender.model_construct(user_id=user_id, nickname=nickname, card=card)


def _build_reply(
    *,
    sender_user_id: int,
    message: Message,
    message_id: int = 123,
    nickname: str = "tester",
) -> Reply:
    return Reply.model_construct(
        time=1,
        message_type="group",
        message_id=message_id,
        real_id=message_id,
        sender=_build_sender(sender_user_id, nickname=nickname),
        message=message,
    )


def _decision_result(
    *,
    route: BusinessRoute = "chat",
    status: DecisionStatus = "success",
    reason_code: DecisionReason = "classified",
    force_reply: bool = True,
    memory_candidate: bool = True,
    effective_reply: ReplyEligibility | None = None,
    retain_recent: bool | None = None,
) -> DecisionResult:
    return DecisionResult(
        decision_id="decision-1",
        status=status,
        reason_code=reason_code,
        route=route,
        force_reply=force_reply,
        effective_reply=(
            effective_reply
            if effective_reply is not None
            else ("required" if force_reply else "optional")
        ),
        retain_recent=(
            retain_recent if retain_recent is not None else memory_candidate
        ),
        memory_candidate=memory_candidate,
    )


class _FailureRecorder:
    """Record ``report_reply_failure`` diagnostics without platform effects."""

    def __init__(self) -> None:
        self.failures: list[ReplyFailureInfo] = []
        self.reasons: list[str | None] = []

    async def __call__(
        self,
        *,
        bot: object,
        event: object,
        failure: ReplyFailureInfo,
        reason: str | None,
    ) -> None:
        del bot, event
        self.failures.append(failure)
        self.reasons.append(reason)


def _record_failures(
    monkeypatch: pytest.MonkeyPatch,
    handler: MessageHandler,
) -> _FailureRecorder:
    recorder = _FailureRecorder()
    monkeypatch.setattr(handler, "report_reply_failure", recorder)
    return recorder


def _build_handler(
    *,
    result: DecisionResult | None = None,
    redis: _FakeRedis | _FakeRedisForDebug | None = None,
    memory: FakeHindsightMemory | None = None,
    reservation: _FakeProactiveReservation | None = None,
    dsh_chat: _FakeDshChat | None = None,
    orchestrator: _RecordingOrchestrator | None = None,
) -> MessageHandler:
    return build_shared_handler(
        redis=redis if redis is not None else _FakeRedisForDebug(),
        hindsight_memory=(memory if memory is not None else FakeHindsightMemory()),
        proactive_reservation=(
            reservation if reservation is not None else _FakeProactiveReservation()
        ),
        decision_engine=ScriptedDecisionEngine(
            result if result is not None else _decision_result(),
        ),
        dsh_chat=dsh_chat if dsh_chat is not None else _FakeDshChat(),
        conversation_flush_getter=lambda: orchestrator,
    )


async def _resolve_reply_context(
    handler: MessageHandler,
    *,
    bot: _FakeBot,
    event: _FakeEvent,
    platform_summoned: bool,
) -> ResolvedReplyContext:
    return await handler._resolve_reply_context(
        bot=cast("Bot", bot),
        event=cast("GroupMessageEvent", event),
        platform_summoned=platform_summoned,
    )


async def _process_message(
    handler: MessageHandler,
    event: _FakeEvent,
    *,
    send_reply: ReplySendCallback | None = None,
    on_reply_triggered: ReplyTriggeredCallback | None = None,
    reply_allowed: bool = True,
    bot: _FakeBot | None = None,
) -> PendingReply | None:
    dispatch = DecisionDispatch(
        make_decision_request(
            group_id=event.group_id,
            message_id=event.message_id,
            user_id=event.user_id,
            text=event.text,
            display_name=event.nickname,
            dispatch_id=f"dispatch-{event.message_id}",
            real_platform_at=event.platform_summoned,
        )
    )
    return await handler.process_message(
        cast("Bot", bot if bot is not None else _FakeBot()),
        cast("GroupMessageEvent", event),
        on_reply_triggered,
        decision_dispatch=dispatch,
        reply_allowed=reply_allowed,
        send_reply=send_reply,
    )


def test_recent_context_uses_newest_contiguous_messages_within_budget() -> None:
    messages = [
        MessageSchema(
            user_id="u1",
            user_nickname="旧消息",
            group_id="g1",
            content="旧内容",
            timestamp=1,
            message_id="m1",
        ),
        MessageSchema(
            user_id="u2",
            user_nickname="超长消息",
            group_id="g1",
            content="长" * 1_000,
            timestamp=2,
            message_id="m2",
        ),
        MessageSchema(
            user_id="u3",
            user_nickname="最新消息",
            group_id="g1",
            content="最新内容",
            timestamp=3,
            message_id="m3",
        ),
    ]

    selected = message_handler_module.MessageHandler._select_recent_context(
        messages,
        max_messages=10,
        max_utf8_bytes=128,
        max_estimated_tokens=128,
    )

    assert [message.message_id for message in selected] == ["m3"]


def test_read_buffers_uses_context_limit_instead_of_summary_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    history = [
        MessageSchema(
            user_id="u1",
            user_nickname="用户",
            group_id="g1",
            content=f"消息 {index}",
            timestamp=float(index),
            message_id=f"m{index}",
        )
        for index in range(20)
    ]
    redis = _FakeRedis(history)
    handler = _build_handler(redis=redis)
    _patch_both_configs(
        monkeypatch,
        lambda: SimpleNamespace(
            context_messages_limit=5,
            context_max_utf8_bytes=24_000,
            context_max_estimated_tokens=6_000,
        ),
    )
    current = MessageSchema(
        user_id="u2",
        user_nickname="当前用户",
        group_id="g1",
        content="当前消息",
        timestamp=21,
        message_id="current",
    )

    recent, stored = asyncio.run(
        handler._read_buffers(
            group_id="g1",
            message=current,
            store_current=False,
        )
    )

    assert redis.buffer_calls == [{"group_id": "g1", "limit": 5}]
    assert [message.message_id for message in recent] == [
        "m15",
        "m16",
        "m17",
        "m18",
        "m19",
    ]
    assert stored is False


def test_read_buffers_excludes_chat_trigger_from_its_own_prompt_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Chat trigger is stored after reading, so it never appears in its own context."""
    history = [
        MessageSchema(
            user_id="u1",
            user_nickname="用户",
            group_id="g1",
            content="更早的消息",
            timestamp=1.0,
            message_id="m1",
        )
    ]
    redis = _FakeRedis(history)
    handler = _build_handler(redis=redis)
    _patch_both_configs(
        monkeypatch,
        lambda: SimpleNamespace(
            context_messages_limit=10,
            context_max_utf8_bytes=24_000,
            context_max_estimated_tokens=6_000,
        ),
    )
    current = MessageSchema(
        user_id="u2",
        user_nickname="当前用户",
        group_id="g1",
        content="当前触发消息",
        timestamp=2.0,
        message_id="current",
    )

    recent, stored = asyncio.run(
        handler._read_buffers(
            group_id="g1",
            message=current,
            store_current=True,
        )
    )

    assert stored is True
    assert [message.message_id for message in recent] == ["m1"]
    assert [message.message_id for message in redis.pushed_messages] == ["current"]


def test_process_message_delegates_to_dsh_service_without_side_effects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    previous_message = MessageSchema(
        user_id="user-2",
        user_nickname="长门",
        group_id="group-1",
        content="前一条过滤后文本",
        timestamp=1.0,
        message_id="msg-1",
    )

    redis = _FakeRedis([previous_message])
    memory = FakeHindsightMemory()
    service = _FakeDshChat(content="收到啦", delta=1, reason="正常互动")
    handler = _build_handler(redis=redis, memory=memory, dsh_chat=service)
    _patch_both_configs(monkeypatch, lambda: _chat_memory_stub())
    event = _FakeEvent(
        "当前待回复消息",
        user_id="user-1",
        group_id="group-1",
        message_id="msg-2",
        nickname="阿虚",
        platform_summoned=True,
    )

    pending_reply = asyncio.run(_process_message(handler, event))

    assert pending_reply is not None
    assert pending_reply.reply == "收到啦"
    assert pending_reply.reply_to_message_id == "msg-2"
    assert len(service.calls) == 1
    call = service.calls[0]
    dsh_message = cast("MessageSchema", call["message"])
    assert dsh_message.message_id == "msg-2"
    assert dsh_message.user_id == "user-1"
    assert dsh_message.user_nickname == "阿虚"
    assert dsh_message.group_id == "group-1"
    assert dsh_message.content == "当前待回复消息"
    recent_messages = cast("list[MessageSchema]", call["recent_messages"])
    assert [message.message_id for message in recent_messages] == ["msg-1"]
    assert call["image_urls"] == []
    assert call["request_trace_id"] == "chat-msg-2"
    assert [message.message_id for message in redis.pushed_messages] == ["msg-2"]


def _wire_reaction_sent_case(
    monkeypatch: "pytest.MonkeyPatch",
    *,
    face_reaction_enabled: bool,
) -> tuple[MessageHandler, _FakeRedisForDebug, _FakeEvent]:
    """reaction_sent 字段双分支公共布线（KOMARIBOT-11）。"""
    redis = _FakeRedisForDebug()
    memory = FakeHindsightMemory()
    handler = _build_handler(redis=redis, memory=memory, dsh_chat=_FakeDshChat())
    _patch_both_configs(
        monkeypatch,
        lambda: _chat_memory_stub(
            face_reaction_enabled=face_reaction_enabled,
            face_reaction_id="76",
            image_understanding_mode="native",
            error_notify_enabled=False,
        ),
    )
    event = _FakeEvent(
        "待回复",
        user_id="user-1",
        group_id="group-1",
        message_id="msg-1",
        nickname="测试用户",
        platform_summoned=True,
    )
    return handler, redis, event


def _run_reaction_sent_attempt(
    handler: MessageHandler,
    event: _FakeEvent,
) -> PendingReply | None:
    async def _dummy_reaction() -> None:
        return None

    return asyncio.run(
        _process_message(handler, event, on_reply_triggered=_dummy_reaction)
    )


def test_pending_reply_reaction_sent_true_when_reaction_dispatched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """KOMARIBOT-11：表情真实派发时 PendingReply.reaction_sent=True。"""
    handler, redis, event = _wire_reaction_sent_case(
        monkeypatch, face_reaction_enabled=True
    )
    pending_reply = _run_reaction_sent_attempt(handler, event)
    assert pending_reply is not None
    assert pending_reply.reaction_sent is True
    assert [message.message_id for message in redis.pushed_messages] == ["msg-1"]


def test_pending_reply_reaction_sent_false_when_reaction_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """KOMARIBOT-11：face_reaction_enabled=False 边界下 reaction_sent=False。"""
    handler, redis, event = _wire_reaction_sent_case(
        monkeypatch, face_reaction_enabled=False
    )
    pending_reply = _run_reaction_sent_attempt(handler, event)
    assert pending_reply is not None
    assert pending_reply.reaction_sent is False
    assert [message.message_id for message in redis.pushed_messages] == ["msg-1"]


def test_resolve_reply_context_builds_user_side_text_context() -> None:
    handler = _build_handler()
    event = _FakeEvent(
        "你怎么看",
        to_me=True,
        reply=_build_reply(
            sender_user_id=42,
            nickname="阿虚",
            message=Message("她刚才提到的角色是谁？"),
        ),
    )

    result = asyncio.run(
        _resolve_reply_context(
            handler,
            bot=_FakeBot(),
            event=event,
            platform_summoned=True,
        )
    )

    assert result.refetched is False
    assert result.context is not None
    assert result.context.source_side == "user"
    assert result.context.user_id == "42"
    assert result.context.user_nickname == "阿虚"
    assert result.context.text == "她刚才提到的角色是谁？"
    assert result.context.image_count == 0
    assert result.context.has_visible_image is False


def test_resolve_reply_context_builds_assistant_side_text_context() -> None:
    handler = _build_handler()
    event = _FakeEvent(
        "继续说",
        to_me=True,
        self_id=669293859,
        reply=_build_reply(
            sender_user_id=669293859,
            nickname="小鞠",
            message=Message("上一条是机器人说的话"),
        ),
    )

    result = asyncio.run(
        _resolve_reply_context(
            handler,
            bot=_FakeBot(),
            event=event,
            platform_summoned=True,
        )
    )

    assert result.context is not None
    assert result.context.source_side == "assistant"
    assert result.context.text == "上一条是机器人说的话"


def test_resolve_reply_context_extracts_image_sources_from_url_and_file() -> None:
    handler = _build_handler()
    reply_message = Message(
        [
            MessageSegment("image", {"url": "https://example.com/a.png"}),
            MessageSegment("image", {"file": "https://example.com/b.png"}),
        ]
    )
    event = _FakeEvent(
        "看看这张图",
        to_me=True,
        reply=_build_reply(
            sender_user_id=42,
            nickname="阿虚",
            message=reply_message,
        ),
    )

    result = asyncio.run(
        _resolve_reply_context(
            handler,
            bot=_FakeBot(),
            event=event,
            platform_summoned=True,
        )
    )

    assert result.refetched is False
    assert result.context is not None
    assert result.context.image_count == 2
    assert result.context.has_visible_image is True
    assert result.context.image_sources == (
        "https://example.com/a.png",
        "https://example.com/b.png",
    )


def test_resolve_reply_context_refetches_when_image_source_is_missing() -> None:
    handler = _build_handler()
    event = _FakeEvent(
        "图呢",
        to_me=True,
        reply=_build_reply(
            sender_user_id=42,
            nickname="阿虚",
            message=Message([MessageSegment("image", {"file": "cache://image"})]),
            message_id=456,
        ),
    )
    bot = _FakeBot(
        {
            "time": 1,
            "message_type": "group",
            "message_id": 456,
            "real_id": 456,
            "sender": {"user_id": 42, "nickname": "阿虚"},
            "message": [
                {
                    "type": "image",
                    "data": {"url": "https://example.com/refetched.png"},
                }
            ],
        }
    )

    result = asyncio.run(
        _resolve_reply_context(
            handler,
            bot=bot,
            event=event,
            platform_summoned=True,
        )
    )

    assert bot.calls == [456]
    assert result.refetched is True
    assert result.context is not None
    assert result.context.image_count == 1
    assert result.context.image_sources == ("https://example.com/refetched.png",)
    assert result.context.has_visible_image is True


def test_resolve_reply_context_skips_when_message_is_not_to_bot() -> None:
    handler = _build_handler()
    bot = _FakeBot(
        {
            "time": 1,
            "message_type": "group",
            "message_id": 999,
            "real_id": 999,
            "sender": {"user_id": 42, "nickname": "阿虚"},
            "message": [{"type": "text", "data": {"text": "不会被用到"}}],
        }
    )
    event = _FakeEvent(
        "普通消息",
        to_me=False,
        reply=_build_reply(
            sender_user_id=42,
            nickname="阿虚",
            message=Message("被回复原文"),
            message_id=999,
        ),
    )

    result = asyncio.run(
        _resolve_reply_context(
            handler,
            bot=bot,
            event=event,
            platform_summoned=False,
        )
    )

    assert result.context is None
    assert result.refetched is False
    assert bot.calls == []


# ── debug reply 测试 ──


class _FakeRedisForDebug:
    """Debug 测试用 Redis：记录所有副作用调用。"""

    def __init__(
        self,
        history: list[MessageSchema] | None = None,
        *,
        get_buffer_error: BaseException | None = None,
    ) -> None:
        self.history = list(history or [])
        self.pushed_messages: list[MessageSchema] = []
        self.buffer_calls: list[dict[str, object]] = []
        self.get_buffer_error = get_buffer_error
        self._redis_client = _FakeCooldownRedis()

    @property
    def redis(self) -> object:
        return self._redis_client

    async def get_buffer(self, group_id: str, limit: int = 100) -> list[MessageSchema]:
        self.buffer_calls.append({"group_id": group_id, "limit": limit})
        if self.get_buffer_error is not None:
            raise self.get_buffer_error
        return list(self.history)

    async def push_message(self, group_id: str, message: MessageSchema) -> None:
        del group_id
        self.pushed_messages.append(message)


class _FakeProactiveLease:
    """租约形态 fake：async with + confirm()；不建模内部续租（module 自测覆盖）。

    记录 entered / exited / confirmed 结构标志，只断言协议结构（生成与发送
    共享同一作用域、确认后不释放），不断言具体动词调用次数。``confirm_error``
    用于驱动后置动作隔离用例。
    """

    def __init__(
        self,
        service: "_FakeProactiveReservation",
        group_id: str,
        reservation_id: str,
    ) -> None:
        self._service = service
        self.group_id = group_id
        self.reservation_id = reservation_id
        self.entered = False
        self.exited = False
        self.confirmed = False

    async def __aenter__(self) -> "_FakeProactiveLease":
        self.entered = True
        return self

    async def __aexit__(
        self,
        _exc_type: object,
        _exc: object,
        _tb: object,
    ) -> None:
        self.exited = True

    async def confirm(self) -> None:
        if self._service.confirm_error is not None:
            raise self._service.confirm_error
        self.confirmed = True


class _FakeProactiveReservation:
    """租约形态的预占 module fake：reserve 返回租约或 ReservationDenied。

    只提供领域结果开关（denied reason / confirm 错误），不记录动词调用
    序列——handler 侧断言一律走领域结果（回复、失败信息、遥测文案、
    租约协议结构）。
    """

    def __init__(
        self,
        *,
        cooldown_seconds: int = 300,
        denied_reason: str | None = None,
        confirm_error: BaseException | None = None,
        reserve_error: BaseException | None = None,
    ) -> None:
        self.cooldown_seconds = cooldown_seconds
        self.denied_reason = denied_reason
        self.confirm_error = confirm_error
        self.reserve_error = reserve_error
        self.reserve_calls: list[tuple[str, str]] = []
        self.last_lease: _FakeProactiveLease | None = None

    async def reserve(
        self, group_id: str, reservation_id: str
    ) -> _FakeProactiveLease | ReservationDenied:
        self.reserve_calls.append((group_id, reservation_id))
        if self.reserve_error is not None:
            raise self.reserve_error
        if self.denied_reason is not None:
            return ReservationDenied(
                group_id=group_id,
                reservation_id=reservation_id,
                reason=self.denied_reason,
            )
        lease = _FakeProactiveLease(self, group_id, reservation_id)
        self.last_lease = lease
        return lease


class _RecordingOrchestrator:
    """记录群对话片段写入参数的编排器替身。"""

    def __init__(self, error: BaseException | None = None) -> None:
        self.calls: list[dict[str, object]] = []
        self.group_calls: list[dict[str, object]] = []
        self.error = error

    async def append_group_message(
        self,
        *,
        group_id: str,
        message_id: str,
        user_id: str,
        nickname: str | None,
        body: str,
        timestamp: float,
        image_present: bool = False,
        image_description: str | None = None,
        references: Sequence[str] = (),
        reference_excerpt: str | None = None,
    ) -> bool:
        self.group_calls.append(
            {
                "group_id": group_id,
                "message_id": message_id,
                "user_id": user_id,
                "nickname": nickname,
                "body": body,
                "timestamp": timestamp,
                "image_present": image_present,
                "image_description": image_description,
                "references": references,
                "reference_excerpt": reference_excerpt,
            }
        )
        return True

    async def append_assistant_reply(
        self,
        *,
        group_id: str,
        trigger_message_id: str,
        body: str,
        timestamp: float,
        role_name: str | None = None,
        references: Sequence[str] = (),
    ) -> bool:
        self.calls.append(
            {
                "group_id": group_id,
                "trigger_message_id": trigger_message_id,
                "body": body,
                "timestamp": timestamp,
                "role_name": role_name,
                "references": references,
            }
        )
        if self.error is not None:
            raise self.error
        return True


class _FakeUserData:
    """记录好感度调整调用的 user_data 替身（不接收 operation_id）。"""

    def __init__(self, error: BaseException | None = None) -> None:
        self.calls: list[tuple[str, int]] = []
        self.error = error

    async def adjust_user_favorability(self, user_id: str, delta: int) -> None:
        self.calls.append((user_id, delta))
        if self.error is not None:
            raise self.error


def _decision_module() -> Any:
    return import_module("komari_bot.plugins.komari_decision")


def _recording_observe(observed: list[dict[str, object]]):
    """记录判定观测调用的替身（保留 kwargs 供断言）。"""

    async def _observe(**kwargs: object) -> None:
        observed.append(dict(kwargs))

    return _observe


def _post_action_event() -> _FakeEvent:
    return _FakeEvent(
        "消息",
        user_id="user-42",
        group_id="group-actions",
        message_id="msg-actions",
        nickname="测试用户",
        platform_summoned=False,
    )


def _make_post_action_handler(
    monkeypatch: pytest.MonkeyPatch,
    *,
    redis: _FakeRedisForDebug,
    orchestrator: _RecordingOrchestrator,
    observed: list[dict[str, object]] | None = None,
    reservation: _FakeProactiveReservation | None = None,
) -> MessageHandler:
    """构造覆盖后置动作路径的 handler（真实协作者 + 假生成/存储）。"""
    user_data = _FakeUserData()
    handler = _build_handler(
        result=_decision_result(force_reply=False, memory_candidate=False),
        redis=redis,
        reservation=reservation or _FakeProactiveReservation(),
        dsh_chat=_FakeDshChat(
            content="后置动作回复",
            delta=5,
            reason="测试",
        ),
        orchestrator=orchestrator,
    )
    monkeypatch.setattr(message_handler_module, "user_data_plugin", user_data)
    if observed is not None:
        monkeypatch.setattr(
            _decision_module(),
            "observe_delivered_reply",
            _recording_observe(observed),
        )
    _patch_both_configs(
        monkeypatch,
        lambda: _chat_memory_stub(
            bot_nickname="小鞠",
            proactive_enabled=True,
            face_reaction_enabled=False,
            face_reaction_id=None,
        ),
    )
    return handler


async def _run_post_action_attempt(
    handler: MessageHandler,
    *,
    send: _SendRecorder,
) -> PendingReply | None:
    """以固定消息驱动 process_message 的后置动作路径。"""
    return await _process_message(
        handler,
        _post_action_event(),
        send_reply=send,
    )


class _SendRecorder:
    """两态发送接缝替身：记录调用并可切换送达 / 失败 / 安静丢弃结果。"""

    def __init__(
        self,
        *,
        platform_message_id: str | None = "platform-1",
        state: str = "delivered",
        error_type: str = "ActionFailed",
        error_summary: str = "平台拒绝",
        quiet_drop: bool = False,
    ) -> None:
        self.platform_message_id = platform_message_id
        self.state = state
        self.error_type = error_type
        self.error_summary = error_summary
        self.quiet_drop = quiet_drop
        self.calls: list[object] = []

    async def __call__(self, pending_reply: PendingReply) -> ReplyDeliveryResult | None:
        self.calls.append(pending_reply)
        if self.quiet_drop:
            return None
        if self.state == "delivered":
            return ReplyDeliveryResult.delivered(self.platform_message_id)
        return ReplyDeliveryResult.not_delivered(
            error_type=self.error_type,
            error_summary=self.error_summary,
        )


def test_generate_debug_reply_skips_all_side_effects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 debug reply 路径不触发 Redis push、好感度 adjust、互动写入、冷却/频控。"""
    redis = _FakeRedisForDebug()
    memory = FakeHindsightMemory()
    reservation = _FakeProactiveReservation()
    handler = _build_handler(
        redis=redis,
        memory=memory,
        reservation=reservation,
        dsh_chat=_FakeDshChat(
            content="debug测试回复",
            delta=1,
            reason="debug测试",
        ),
    )

    async def _forbidden_adjust(*_args: object, **_kwargs: object) -> object:
        raise _DebugFavorabilityWriteError

    monkeypatch.setattr(user_data_module, "adjust_user_favorability", _forbidden_adjust)

    # 注入必要的全局配置
    _patch_both_configs(
        monkeypatch,
        lambda: _chat_memory_stub(image_understanding_mode="native"),
    )

    result = asyncio.run(
        handler.generate_debug_reply(
            group_id="debug-group",
            user_id="user-debug",
            user_nickname="测试用户",
            content="这是一条debug测试消息",
            image_urls=None,
            reply_context=None,
        )
    )

    # 断言返回结构完整
    assert result.reply == "debug测试回复"
    assert result.favorability_delta == 1
    assert result.favorability_reason == "debug测试"
    assert result.request_id.startswith("debug-reply-")
    assert result.image_failure_summary is None
    assert result.reply_to_message_id is None

    # 断言零副作用
    assert redis.pushed_messages == []  # 没有 push 当前消息或 AI 回复
    assert reservation.reserve_calls == []  # 冷却/频控零副作用
    assert memory.recall_calls == []  # fake service owns recall in this seam test


def test_generate_debug_reply_projects_partial_image_summary_without_effects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Successful debug keeps only the safe summary and performs no effect."""
    redis = _FakeRedisForDebug()
    memory = FakeHindsightMemory()
    summary = ImageFailureSummary(
        mode="native",
        all_images_unavailable=False,
        total_images=2,
        attempted_images=2,
        failed_images=1,
        error_types=("image_unavailable",),
        stages=("download",),
    )
    handler = _build_handler(
        redis=redis,
        memory=memory,
        dsh_chat=_FakeDshChat(
            content="debug附图回复",
            delta=0,
            reason="无变化",
            image_failure_summary=summary,
        ),
    )
    _patch_both_configs(monkeypatch, lambda: _chat_memory_stub())

    async def _forbidden_adjust(*_args: object, **_kwargs: object) -> object:
        raise _DebugFavorabilityWriteError

    monkeypatch.setattr(user_data_module, "adjust_user_favorability", _forbidden_adjust)

    built_notifiers: list[object] = []

    def _record_notifier(*args: object, **kwargs: object) -> object:
        built_notifiers.append((args, kwargs))
        raise AssertionError("debug must not construct the notifier")  # noqa: TRY003

    monkeypatch.setattr(
        message_handler_module, "GroupTaskFailureNotifier", _record_notifier
    )

    result = asyncio.run(
        handler.generate_debug_reply(
            group_id="debug-group-summary",
            user_id="user-debug-summary",
            user_nickname="图片用户",
            content="debug 成功摘要",
        )
    )

    assert result.reply == "debug附图回复"
    assert result.image_failure_summary is summary
    rendered = dataclasses.asdict(summary)
    assert "image_unavailable" in str(rendered)
    assert "http" not in str(rendered)
    assert "base64" not in str(rendered)
    assert redis.pushed_messages == []
    assert memory.retain_calls == []
    assert built_notifiers == []


def test_generate_debug_reply_uses_explicit_request_trace_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TSK-200/TSK-203: the command trace ID reaches the same DSH service."""
    redis = _FakeRedisForDebug()
    memory = FakeHindsightMemory()
    service = _FakeDshChat(content="带trace的回复", delta=2, reason="trace测试")
    handler = _build_handler(redis=redis, memory=memory, dsh_chat=service)
    _patch_both_configs(monkeypatch, lambda: _chat_memory_stub())

    result = asyncio.run(
        handler.generate_debug_reply(
            group_id="debug-group-2",
            user_id="user-trace",
            user_nickname="trace用户",
            content="debug trace测试",
            request_trace_id="debug-reply-supplied",
        )
    )

    assert result.request_id == "debug-reply-supplied"
    assert service.calls[0]["request_trace_id"] == "debug-reply-supplied"
    assert result.reply == "带trace的回复"


def _debug_handler_with_service(
    monkeypatch: pytest.MonkeyPatch,
    service: _FakeDshChat,
) -> tuple[MessageHandler, _FakeRedisForDebug, FakeHindsightMemory]:
    redis = _FakeRedisForDebug()
    memory = FakeHindsightMemory()
    handler = _build_handler(redis=redis, memory=memory, dsh_chat=service)
    _patch_both_configs(monkeypatch, lambda: _chat_memory_stub())
    return handler, redis, memory


def test_generate_debug_reply_transport_failure_has_no_business_effects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Debug surfaces a safe transport failure without falling back or writing."""
    service = _FakeDshChat(error=ImageTransportTaskError("invalid_image_input"))
    handler, redis, memory = _debug_handler_with_service(monkeypatch, service)

    reply_ctx = ReplyContext(
        source_side="user",
        message_id="ref-msg-1",
        user_id="ref-user",
        user_nickname="引用用户",
        text="被引用的消息",
        image_sources=("https://example.com/ref.png",),
        image_count=1,
        has_visible_image=True,
    )

    with pytest.raises(ImageTransportTaskError) as exc_info:
        asyncio.run(
            handler.generate_debug_reply(
                group_id="debug-group-3",
                user_id="user-img",
                user_nickname="图片用户",
                content="看看这张图是什么意思",
                image_urls=["https://example.com/img.png"],
                reply_context=reply_ctx,
            )
        )

    assert exc_info.value.code == "invalid_image_input"
    assert "example.com" not in str(exc_info.value)
    assert memory.open_calls == 1
    assert redis.pushed_messages == []
    assert service.calls and service.calls[0]["image_urls"] == [
        "https://example.com/img.png"
    ]


def test_generate_debug_reply_image_failure_never_notifies_or_returns_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Debug image failures never construct a notifier or return a partial result."""
    error = ImageUnderstandingFailureError(
        ImageFailureSummary(
            mode="native",
            all_images_unavailable=True,
            total_images=2,
            attempted_images=2,
            failed_images=2,
            error_types=("image_unavailable",),
            stages=("download",),
        )
    )
    service = _FakeDshChat(error=error)
    handler, redis, _memory = _debug_handler_with_service(monkeypatch, service)

    class _RecordingBot:
        def __init__(self) -> None:
            self.calls: list[tuple[str, object]] = []

        async def call_api(self, api: str, **kwargs: object) -> object:
            self.calls.append((api, kwargs))
            return {"message_id": 1}

        async def send_private_msg(self, **kwargs: object) -> None:
            self.calls.append(("send_private_msg", kwargs))

    bot = _RecordingBot()

    built_notifiers: list[object] = []

    def _record_notifier(*args: object, **kwargs: object) -> object:
        built_notifiers.append((args, kwargs))
        raise AssertionError("debug 路径禁止构造通知器")  # noqa: TRY003

    monkeypatch.setattr(
        message_handler_module, "GroupTaskFailureNotifier", _record_notifier
    )

    with pytest.raises(ImageUnderstandingFailureError):
        asyncio.run(
            handler.generate_debug_reply(
                group_id="debug-group-img-fail",
                user_id="user-debug-img",
                user_nickname="图片用户",
                content="看图",
                image_urls=["https://example.com/a.png", "https://example.com/b.png"],
                reply_context=None,
                _bot=bot,  # type: ignore[arg-type]
            )
        )

    assert bot.calls == []
    assert service.calls
    assert redis.pushed_messages == []
    assert built_notifiers == []


def test_process_message_defers_side_effects_until_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证正常回复仅在确认送达后提交副作用。"""
    redis = _FakeRedisForDebug()
    memory = FakeHindsightMemory()
    handler = _build_handler(
        redis=redis,
        memory=memory,
        dsh_chat=_FakeDshChat(content="正常回复", delta=1, reason="正常互动"),
    )
    _patch_both_configs(monkeypatch, lambda: _chat_memory_stub())
    event = _FakeEvent(
        "当前待回复消息",
        user_id="user-1",
        group_id="group-1",
        message_id="msg-normal-1",
        nickname="阿虚",
        platform_summoned=True,
    )

    pending_reply = asyncio.run(_process_message(handler, event))

    assert pending_reply is not None
    assert pending_reply.reply == "正常回复"
    assert pending_reply.reply_to_message_id == "msg-normal-1"

    # 当前用户消息属于输入缓冲，不是回复副作用；其余写入必须等待送达确认
    assert len(redis.pushed_messages) == 1
    assert redis.pushed_messages[0].message_id == "msg-normal-1"


def test_proactive_generation_and_send_share_one_lease_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """主动回复的生成与平台发送共享同一个租约作用域，送达后确认。

    断言领域结果与协议结构（发送时租约已激活且尚未确认、确认后不释放），
    不断言 reserve/renew/release/confirm 的动词调用编排。
    """
    redis = _FakeRedisForDebug()
    reservation_svc = _FakeProactiveReservation(cooldown_seconds=300)
    handler = _build_handler(
        result=_decision_result(
            force_reply=False,
            memory_candidate=True,
        ),
        redis=redis,
        reservation=reservation_svc,
        dsh_chat=_FakeDshChat(
            content="主动回复",
            delta=0,
            reason="主动关心",
        ),
    )
    _patch_both_configs(
        monkeypatch,
        lambda: _chat_memory_stub(
            bot_nickname="小鞠",
            proactive_enabled=True,
            face_reaction_enabled=False,
            face_reaction_id=None,
        ),
    )
    event = _FakeEvent(
        "看起来值得主动回复",
        user_id="user-proactive",
        group_id="group-proactive",
        message_id="message-proactive",
        nickname="测试用户",
        platform_summoned=False,
    )

    observed: dict[str, object] = {}

    async def _send(_pending_reply: PendingReply) -> ReplyDeliveryResult:
        lease = reservation_svc.last_lease
        assert lease is not None
        # 发送发生在租约作用域之内：已进入、未退出、未确认。
        observed["entered"] = lease.entered
        observed["exited"] = lease.exited
        observed["confirmed_before_send"] = lease.confirmed
        return ReplyDeliveryResult.delivered("platform-proactive")

    pending_reply = asyncio.run(_process_message(handler, event, send_reply=_send))

    assert pending_reply is not None
    assert pending_reply.reply == "主动回复"
    assert [message.message_id for message in redis.pushed_messages] == [
        "message-proactive",
        "platform-proactive",
    ]
    assert observed == {
        "entered": True,
        "exited": False,
        "confirmed_before_send": False,
    }
    lease = reservation_svc.last_lease
    assert lease is not None
    assert lease.confirmed is True, "送达成功后必须确认预占（登记冷却与窗口名额）"
    assert lease.exited is True


def test_proactive_generation_failure_returns_failure_and_lease_exit_releases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """主动回复生成失败：失败路径未移交，预占释放由租约退出协议结构默认完成。"""
    redis = _FakeRedisForDebug()
    reservation_svc = _FakeProactiveReservation()
    handler = _build_handler(
        result=_decision_result(force_reply=False, memory_candidate=True),
        redis=redis,
        reservation=reservation_svc,
        dsh_chat=_FakeDshChat(
            error=message_handler_module._FavorabilityReadError("好感度读取失败")
        ),
    )
    _patch_both_configs(
        monkeypatch,
        lambda: _chat_memory_stub(
            bot_nickname="小鞠",
            proactive_enabled=True,
        ),
    )
    event = _FakeEvent(
        "生成会失败",
        user_id="user-proactive",
        group_id="group-proactive",
        message_id="message-failed",
        nickname="测试用户",
        platform_summoned=False,
    )
    failures = _record_failures(monkeypatch, handler)

    result = asyncio.run(_process_message(handler, event))

    assert result is None
    assert [message.message_id for message in redis.pushed_messages] == [
        "message-failed"
    ]
    assert len(failures.failures) == 1
    failure = failures.failures[0]
    assert failure.stage == "generate"
    assert failure.error_type == "_FavorabilityReadError"
    assert failure.reaction_sent is False
    # 失败路径未产生移交凭据：租约被 async with 正常退出，
    # 释放由退出协议结构默认完成（无 finally 条件释放）
    lease = reservation_svc.last_lease
    assert lease is not None
    assert lease.entered is True
    assert lease.confirmed is False
    assert lease.exited is True


def test_process_message_gracefully_handles_favorability_read_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """正常聊天读取好感度失败时保持旧语义：返回生成失败而非向上抛出。"""
    redis = _FakeRedisForDebug()
    handler = _build_handler(
        redis=redis,
        dsh_chat=_FakeDshChat(
            error=message_handler_module._FavorabilityReadError("好感度服务不可用")
        ),
    )
    _patch_both_configs(monkeypatch, lambda: _chat_memory_stub(bot_nickname="小鞠"))
    event = _FakeEvent(
        "你好",
        user_id="user-favor-error",
        group_id="group-favor-error",
        message_id="msg-favor-error",
        nickname="测试用户",
        platform_summoned=True,
    )
    failures = _record_failures(monkeypatch, handler)

    result = asyncio.run(_process_message(handler, event))

    assert result is None
    assert [message.message_id for message in redis.pushed_messages] == [
        "msg-favor-error"
    ]
    assert len(failures.failures) == 1
    failure = failures.failures[0]
    assert failure.stage == "generate"
    assert failure.error_type == "_FavorabilityReadError"
    assert failure.reaction_sent is False


def _debug_reply_event(
    reply_message: object,    *,
    message_id: int = 456,
    group_id: str = "debug-group-backfill",
) -> _FakeEvent:
    """Build a raw inbound group event quoting one message."""
    reply = Reply.model_construct(
        time=1,
        message_type="group",
        message_id=message_id,
        real_id=message_id,
        sender=Sender.model_construct(user_id=42, nickname="引用用户", card=""),
        message=reply_message,
    )
    return _FakeEvent(
        "看看引用",
        reply=reply,
        self_id=669293859,
        group_id=group_id,
        message=[],
    )


def test_generate_debug_reply_reports_midflight_admission_denial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """生成阶段被准入撤销时 debug 结果显式标记准入拒绝，不是空正文。"""
    from tests.group_admission.chat_admission_support import (
        ScriptedAdjudicate,
        install_scripted_adjudicate,
    )

    scripted = ScriptedAdjudicate("restricted")
    install_scripted_adjudicate(monkeypatch, scripted)
    redis = _FakeRedisForDebug()
    service = _FakeDshChat(content="不应生成", delta=0, reason="无变化")
    handler = _build_handler(redis=redis, dsh_chat=service)

    result = asyncio.run(
        handler.generate_debug_reply(
            group_id="debug-group-admission",
            user_id="42",
            user_nickname="测试用户",
            content="看看群准入",
        )
    )

    assert scripted.calls != []
    assert result.reply == ""
    assert result.admission_denied is True
    assert service.calls == []
    assert redis.pushed_messages == []


def test_generate_debug_reply_backfills_empty_text_quoted_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """无正文引用消息经正式判定触发 get_msg 补取，补取正文进入生成输入。"""
    redis = _FakeRedisForDebug()
    service = _FakeDshChat(content="补取后回复", delta=0, reason="无变化")
    handler = _build_handler(redis=redis, dsh_chat=service)
    _patch_both_configs(monkeypatch, lambda: _chat_memory_stub())

    event = _debug_reply_event([])
    bot = _FakeBot(
        {
            "time": 1,
            "message_type": "group",
            "message_id": 456,
            "real_id": 456,
            "sender": {"user_id": 42, "nickname": "引用用户"},
            "message": [{"type": "text", "data": {"text": "补取出来的正文"}}],
        }
    )

    result = asyncio.run(
        handler.generate_debug_reply(
            group_id="debug-group-backfill",
            user_id="42",
            user_nickname="测试用户",
            content="看看引用",
            _bot=cast("Any", bot),
            event=cast("Any", event),
        )
    )

    refetched_context = cast("ReplyContext", service.calls[0]["reply_context"])
    assert bot.calls == [456]
    assert refetched_context.text == "补取出来的正文"
    assert result.reply_to_message_id == "456"
    assert result.reply == "补取后回复"
    assert redis.pushed_messages == []


def test_generate_debug_reply_backfills_quoted_image_segment_without_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """列表段图片只有 file、没有内联地址时同样触发 get_msg 补取图片。"""
    redis = _FakeRedisForDebug()
    service = _FakeDshChat(content="已读取补取图片", delta=0, reason="无变化")
    handler = _build_handler(redis=redis, dsh_chat=service)
    _patch_both_configs(monkeypatch, lambda: _chat_memory_stub())

    event = _debug_reply_event([{"type": "image", "data": {"file": "abc.image"}}])
    bot = _FakeBot(
        {
            "time": 1,
            "message_type": "group",
            "message_id": 456,
            "real_id": 456,
            "sender": {"user_id": 42, "nickname": "引用用户"},
            "message": [
                {
                    "type": "image",
                    "data": {"url": "https://example.com/backfilled.png"},
                }
            ],
        }
    )

    result = asyncio.run(
        handler.generate_debug_reply(
            group_id="debug-group-backfill",
            user_id="42",
            user_nickname="测试用户",
            content="看看引用图片",
            _bot=cast("Any", bot),
            event=cast("Any", event),
        )
    )

    refetched_context = cast("ReplyContext", service.calls[0]["reply_context"])
    assert bot.calls == [456]
    assert refetched_context.image_sources == ("https://example.com/backfilled.png",)
    assert refetched_context.image_count == 1
    assert refetched_context.has_visible_image is True
    assert result.reply_to_message_id == "456"
    assert redis.pushed_messages == []


def test_generate_debug_reply_refetches_quoted_image_without_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """引用图片缺少可下载 URL 时，debug reply 通过 get_msg 补取完整上下文。"""
    redis = _FakeRedisForDebug()
    service = _FakeDshChat(
        content="已读取引用图片",
        delta=0,
        reason="无变化",
    )
    handler = _build_handler(redis=redis, dsh_chat=service)
    _patch_both_configs(monkeypatch, lambda: _chat_memory_stub())

    original_context = ReplyContext(
        source_side="user",
        message_id="456",
        user_id="42",
        user_nickname="引用用户",
        text="图呢",
        image_sources=(),
        image_count=1,
        has_visible_image=False,
    )
    bot = _FakeBot(
        {
            "time": 1,
            "message_type": "group",
            "message_id": 456,
            "real_id": 456,
            "sender": {"user_id": 42, "nickname": "引用用户"},
            "message": [
                {
                    "type": "image",
                    "data": {"url": "https://example.com/refetched.png"},
                }
            ],
        }
    )

    result = asyncio.run(
        handler.generate_debug_reply(
            group_id="debug-group-refetch",
            user_id="42",
            user_nickname="测试用户",
            content="看看引用图片",
            _bot=cast("Any", bot),
            reply_context=original_context,
        )
    )

    refetched_context = cast("ReplyContext", service.calls[0]["reply_context"])
    assert bot.calls == [456]
    assert refetched_context.image_sources == ("https://example.com/refetched.png",)
    assert result.reply_to_message_id == "456"
    assert redis.pushed_messages == []


# ── 引用补取准入拒绝与生成期准入撤销（ADR-0012 / TSK-265）──


class _AdmissionDeniedDshChat:
    """生成阶段被准入撤销的 DSH 双重：只返回显式拒绝终态。"""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def generate(
        self,
        *,
        message: MessageSchema,
        recent_messages: Sequence[MessageSchema],
        reply_context: ReplyContext | None,
        recall_session: HindsightRecallSession,
        request_trace_id: str,
        config: ChatConfigLike,
        bot_nickname: str,
        caller_is_superuser: bool = False,
        image_urls: Sequence[str] | None = None,
    ) -> ReplyResult:
        del recall_session, config
        self.calls.append(
            {
                "message": message,
                "recent_messages": recent_messages,
                "reply_context": reply_context,
                "request_trace_id": request_trace_id,
                "bot_nickname": bot_nickname,
                "caller_is_superuser": caller_is_superuser,
                "image_urls": image_urls,
            }
        )
        return ReplyResult(content="", admission_denied=True)


def _debug_refetch_denied_context() -> ReplyContext:
    """需要平台补取的引用上下文（图片缺可下载 URL）。"""
    return ReplyContext(
        source_side="user",
        message_id="456",
        user_id="42",
        user_nickname="引用用户",
        text="图呢",
        image_sources=(),
        image_count=1,
        has_visible_image=False,
    )


def test_generate_debug_reply_refetch_denied_is_admission_denied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """引用补取被准入拒绝：debug 结果是显式拒绝终态，不读取缓冲也不生成。"""
    from tests.group_admission.chat_admission_support import (
        ScriptedAdjudicate,
        install_scripted_adjudicate,
    )

    scripted = ScriptedAdjudicate("restricted")
    install_scripted_adjudicate(monkeypatch, scripted)
    redis = _FakeRedisForDebug()
    service = _FakeDshChat(content="不应生成")
    handler = _build_handler(redis=redis, dsh_chat=service)
    _patch_both_configs(monkeypatch, lambda: _chat_memory_stub())
    bot = _FakeBot()

    result = asyncio.run(
        handler.generate_debug_reply(
            group_id="debug-group-refetch-denied",
            user_id="42",
            user_nickname="测试用户",
            content="看看引用图片",
            _bot=cast("Any", bot),
            reply_context=_debug_refetch_denied_context(),
            request_trace_id="debug-refetch-denied",
        )
    )

    assert scripted.calls != [], "chat.group_read 读取前未调用 adjudicate"
    assert result.admission_denied is True
    assert result.reply == ""
    assert bot.calls == [], "受限时不得发生 get_msg 平台读取"
    assert service.calls == [], "受限时不得进入生成"
    assert redis.buffer_calls == [], "受限时不得读取近期上下文"
    assert redis.pushed_messages == []


def test_generate_debug_reply_refetch_denied_through_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """事件驱动的引用补取被拒绝时同样是显式准入拒绝终态。"""
    from tests.group_admission.chat_admission_support import (
        ScriptedAdjudicate,
        install_scripted_adjudicate,
    )

    scripted = ScriptedAdjudicate("restricted")
    install_scripted_adjudicate(monkeypatch, scripted)
    redis = _FakeRedisForDebug()
    service = _FakeDshChat(content="不应生成")
    handler = _build_handler(redis=redis, dsh_chat=service)
    _patch_both_configs(monkeypatch, lambda: _chat_memory_stub())
    bot = _FakeBot()
    event = _debug_reply_event([{"type": "image", "data": {"file": "abc.image"}}])

    result = asyncio.run(
        handler.generate_debug_reply(
            group_id="debug-group-refetch-denied-event",
            user_id="42",
            user_nickname="测试用户",
            content="看看引用图片",
            _bot=cast("Any", bot),
            event=cast("Any", event),
            request_trace_id="debug-refetch-denied-event",
        )
    )

    assert scripted.calls != [], "chat.group_read 读取前未调用 adjudicate"
    assert result.admission_denied is True
    assert result.reply == ""
    assert bot.calls == []
    assert service.calls == []
    assert redis.buffer_calls == []


def test_generation_admission_denied_is_silent_normal_control_flow(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """生成期准入撤销是正常静默控制流：无 WARNING、无失败诊断、无输出。"""
    import logging

    redis = _FakeRedisForDebug()
    service = _AdmissionDeniedDshChat()
    handler = _build_handler(redis=redis, dsh_chat=cast("Any", service))
    _patch_both_configs(
        monkeypatch,
        lambda: _chat_memory_stub(
            bot_nickname="小鞠",
            face_reaction_enabled=False,
            error_notify_enabled=False,
        ),
    )
    failures = _record_failures(monkeypatch, handler)
    sent: list[object] = []

    async def _send_reply(pending: PendingReply) -> ReplyDeliveryResult:
        sent.append(pending)
        return ReplyDeliveryResult.delivered(platform_message_id="1")

    async def _dummy_reaction() -> None:
        return None

    event = _FakeEvent(
        "准入撤销",
        user_id="user-denied",
        group_id="group-denied",
        message_id="msg-denied",
        nickname="受限用户",
        platform_summoned=True,
    )

    with caplog.at_level(logging.DEBUG):
        result = asyncio.run(
            _process_message(
                handler,
                event,
                send_reply=_send_reply,
                on_reply_triggered=_dummy_reaction,
            )
        )

    assert len(service.calls) == 1, "用例必须真的走到生成阶段"
    assert result is None
    assert failures.failures == [], "准入撤销不得产生空回复失败诊断"
    assert sent == []
    # 当前消息的保留仍由本次判定事实（retention=normal）决定，与回复压制无关。
    assert [m.message_id for m in redis.pushed_messages] == ["msg-denied"]
    warnings = [
        record for record in caplog.records if record.levelno >= logging.WARNING
    ]
    assert warnings == [], "准入撤销不得记录 WARNING"


# ── 表情反应前置 + 失败分流 测试 ──


def test_reaction_scheduled_before_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证表情反应回调在生成回复之前通过 create_task 派发。"""
    reaction_called = False

    redis = _FakeRedisForDebug()
    memory = FakeHindsightMemory()
    handler = _build_handler(
        redis=redis,
        memory=memory,
        dsh_chat=_FakeDshChat(
            content="带表情的回复",
            delta=1,
            reason="表情互动",
        ),
    )
    _patch_both_configs(
        monkeypatch,
        lambda: _chat_memory_stub(
            bot_nickname="小鞠",
            face_reaction_enabled=True,
            face_reaction_id="76",
            image_understanding_mode="native",
            error_notify_enabled=False,
        ),
    )

    async def _fake_reaction() -> None:
        nonlocal reaction_called
        reaction_called = True

    event = _FakeEvent(
        "表情测试",
        user_id="user-reaction",
        group_id="group-reaction",
        message_id="msg-reaction",
        nickname="表情测试用户",
        platform_summoned=True,
    )

    pending_reply = asyncio.run(
        _process_message(handler, event, on_reply_triggered=_fake_reaction)
    )

    assert pending_reply is not None
    # 表情回调在 _schedule_reply_reaction 中被 create_task 派发
    assert reaction_called is True


def test_reaction_not_scheduled_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """face_reaction_enabled=false 时不派发表情，但仍正常生成回复。"""
    reaction_called = False
    redis = _FakeRedisForDebug()
    memory = FakeHindsightMemory()
    handler = _build_handler(
        redis=redis,
        memory=memory,
        dsh_chat=_FakeDshChat(content="无表情回复", delta=1, reason="测试"),
    )
    _patch_both_configs(
        monkeypatch,
        lambda: _chat_memory_stub(
            bot_nickname="小鞠",
            face_reaction_enabled=False,
            face_reaction_id="76",
            image_understanding_mode="native",
            error_notify_enabled=False,
        ),
    )

    async def _fake_reaction() -> None:
        nonlocal reaction_called
        reaction_called = True

    event = _FakeEvent(
        "无表情",
        user_id="user-no-reaction",
        group_id="group-no-reaction",
        message_id="msg-no-reaction",
        nickname="无表情用户",
        platform_summoned=True,
    )

    pending_reply = asyncio.run(
        _process_message(handler, event, on_reply_triggered=_fake_reaction)
    )

    assert pending_reply is not None
    assert reaction_called is False


def test_reaction_sent_then_empty_reply_returns_failure_with_reaction_sent_true(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """贴表情后LLM返回空回复→ failure.reaction_sent=True（需发群内错误文本）。"""
    redis = _FakeRedisForDebug()
    memory = FakeHindsightMemory()
    handler = _build_handler(
        redis=redis,
        memory=memory,
        dsh_chat=_FakeDshChat(content="", delta=1, reason="测试"),
    )
    _patch_both_configs(
        monkeypatch,
        lambda: _chat_memory_stub(
            bot_nickname="小鞠",
            face_reaction_enabled=True,
            face_reaction_id="76",
            image_understanding_mode="native",
            error_notify_enabled=False,
        ),
    )
    event = _FakeEvent(
        "空",
        user_id="user-empty",
        group_id="group-empty",
        message_id="msg-empty",
        nickname="空回复用户",
        platform_summoned=True,
    )
    failures = _record_failures(monkeypatch, handler)

    async def _dummy_reaction_empty() -> None:
        pass

    result = asyncio.run(
        _process_message(
            handler,
            event,
            on_reply_triggered=_dummy_reaction_empty,
        )
    )

    assert result is None
    assert len(failures.failures) == 1
    failure = failures.failures[0]
    assert failure.error_type == "EmptyReplyError"
    assert failure.reaction_sent is True


def test_reaction_sent_then_delta_missing_returns_failure_with_reaction_sent_true(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """贴表情后好感度delta缺失→ failure.reaction_sent=True。"""
    redis = _FakeRedisForDebug()
    memory = FakeHindsightMemory()
    handler = _build_handler(
        redis=redis,
        memory=memory,
        dsh_chat=_FakeDshChat(
            content="有回复但无delta",
            delta=None,
            reason=None,
        ),
    )
    _patch_both_configs(
        monkeypatch,
        lambda: _chat_memory_stub(
            bot_nickname="小鞠",
            face_reaction_enabled=True,
            face_reaction_id="76",
            image_understanding_mode="native",
            error_notify_enabled=False,
        ),
    )
    event = _FakeEvent(
        "delta",
        user_id="user-delta",
        group_id="group-delta",
        message_id="msg-delta",
        nickname="delta用户",
        platform_summoned=True,
    )
    failures = _record_failures(monkeypatch, handler)

    async def _dummy_reaction_delta() -> None:
        pass

    result = asyncio.run(
        _process_message(
            handler,
            event,
            on_reply_triggered=_dummy_reaction_delta,
        )
    )

    assert result is None
    assert len(failures.failures) == 1
    failure = failures.failures[0]
    assert failure.error_type == "FavorabilityDeltaMissingError"
    assert failure.reaction_sent is True


def test_reserve_failure_returns_failure_with_reaction_sent_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """reserve阶段Redis异常→ failure.reaction_sent=False（表情尚未派发，不补发群内错误文本）。"""
    redis = _FakeRedisForDebug()
    reservation_svc = _FakeProactiveReservation(
        reserve_error=RuntimeError("Redis 连接断开")
    )
    handler = _build_handler(
        result=_decision_result(
            force_reply=False,
            memory_candidate=True,
        ),
        redis=redis,
        memory=FakeHindsightMemory(),
        reservation=reservation_svc,
    )
    _patch_both_configs(
        monkeypatch,
        lambda: _chat_memory_stub(
            proactive_enabled=True,
            bot_nickname="小鞠",
            face_reaction_enabled=True,
            face_reaction_id="76",
            error_notify_enabled=False,
        ),
    )
    failures = _record_failures(monkeypatch, handler)

    reaction_called = False

    async def _fake_reaction() -> None:
        nonlocal reaction_called
        reaction_called = True

    event = _FakeEvent(
        "reserve",
        user_id="user-reserve",
        group_id="group-reserve",
        message_id="msg-reserve",
        nickname="reserve用户",
        platform_summoned=False,
    )

    result = asyncio.run(
        _process_message(handler, event, on_reply_triggered=_fake_reaction)
    )

    assert result is None
    assert len(failures.failures) == 1
    failure = failures.failures[0]
    assert failure.stage == "reserve"
    assert failure.error_type == "RuntimeError"
    assert failure.reaction_sent is False
    assert reaction_called is False  # 还未到贴表情阶段


def test_send_failure_releases_proactive_lease_and_reports_deliver_stage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """发送失败：租约退出自动释放预占，失败诊断标记 stage="deliver"。"""
    redis = _FakeRedisForDebug()
    reservation_svc = _FakeProactiveReservation()
    handler = _build_handler(
        result=_decision_result(force_reply=False, memory_candidate=True),
        redis=redis,
        reservation=reservation_svc,
        dsh_chat=_FakeDshChat(
            content="生成成功但发送失败",
            delta=1,
            reason="测试",
        ),
    )
    _patch_both_configs(
        monkeypatch,
        lambda: _chat_memory_stub(
            proactive_enabled=True,
            bot_nickname="小鞠",
            face_reaction_enabled=True,
            face_reaction_id="76",
            error_notify_enabled=False,
        ),
    )
    send = _SendRecorder(
        state="not_delivered",
        error_type="ActionFailed",
        error_summary="两次 ActionFailed",
    )
    event = _FakeEvent(
        "发送会失败的消息",
        user_id="user-lost",
        group_id="group-lost",
        message_id="message-lost",
        nickname="丢失用户",
        platform_summoned=False,
    )
    failures = _record_failures(monkeypatch, handler)

    async def _fake_reaction() -> None:
        return None

    pending_reply = asyncio.run(
        _process_message(
            handler,
            event,
            on_reply_triggered=_fake_reaction,
            send_reply=send,
        )
    )

    assert len(send.calls) == 1
    assert pending_reply is None
    assert [message.message_id for message in redis.pushed_messages] == ["message-lost"]
    assert len(failures.failures) == 1
    failure = failures.failures[0]
    assert failure.stage == "deliver"
    assert failure.error_type == "ActionFailed"
    assert failure.summary == "两次 ActionFailed"
    assert failure.reaction_sent is True
    lease = reservation_svc.last_lease
    assert lease is not None
    assert lease.confirmed is False
    assert lease.exited is True, "发送失败必须由租约退出协议自动释放预占"


def test_send_failure_skips_favorability_and_reply_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """发送失败不写好感度、不写近期上下文、不并入片段、不做判定观测。"""
    redis = _FakeRedisForDebug()
    orchestrator = _RecordingOrchestrator()
    user_data = _FakeUserData()
    observed: list[dict[str, object]] = []
    handler = _build_handler(
        result=_decision_result(force_reply=True, memory_candidate=False),
        redis=redis,
        dsh_chat=_FakeDshChat(
            content="不会送达的回复",
            delta=7,
            reason="测试",
        ),
        orchestrator=orchestrator,
    )
    monkeypatch.setattr(message_handler_module, "user_data_plugin", user_data)
    monkeypatch.setattr(
        _decision_module(), "observe_delivered_reply", _recording_observe(observed)
    )
    _patch_both_configs(
        monkeypatch,
        lambda: _chat_memory_stub(bot_nickname="小鞠", proactive_enabled=False),
    )
    event = _FakeEvent(
        "消息",
        user_id="user-1",
        group_id="group-send-fail",
        message_id="msg-send-fail",
        nickname="测试用户",
        platform_summoned=True,
    )
    send = _SendRecorder(state="not_delivered", error_type="TimeoutError")
    failures = _record_failures(monkeypatch, handler)

    pending_reply = asyncio.run(_process_message(handler, event, send_reply=send))

    assert pending_reply is None
    assert len(failures.failures) == 1
    assert failures.failures[0].error_type == "TimeoutError"
    assert user_data.calls == []
    assert redis.pushed_messages == []
    assert orchestrator.calls == []
    assert observed == []


def test_pre_send_admission_denial_quietly_drops_without_actions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """发送接缝返回 None（群准入受限）：安静丢弃，既不上报失败也不做后置动作。"""
    redis = _FakeRedisForDebug()
    orchestrator = _RecordingOrchestrator()
    user_data = _FakeUserData()
    observed: list[dict[str, object]] = []
    reservation_svc = _FakeProactiveReservation()
    handler = _build_handler(
        result=_decision_result(force_reply=False, memory_candidate=False),
        redis=redis,
        reservation=reservation_svc,
        dsh_chat=_FakeDshChat(
            content="受限群回复",
            delta=3,
            reason="测试",
        ),
        orchestrator=orchestrator,
    )
    monkeypatch.setattr(message_handler_module, "user_data_plugin", user_data)
    monkeypatch.setattr(
        _decision_module(), "observe_delivered_reply", _recording_observe(observed)
    )
    _patch_both_configs(
        monkeypatch,
        lambda: _chat_memory_stub(
            bot_nickname="小鞠",
            proactive_enabled=True,
            face_reaction_enabled=False,
            face_reaction_id=None,
        ),
    )
    event = _FakeEvent(
        "消息",
        user_id="user-1",
        group_id="group-restricted",
        message_id="msg-restricted",
        nickname="测试用户",
        platform_summoned=False,
    )
    send = _SendRecorder(quiet_drop=True)
    failures = _record_failures(monkeypatch, handler)

    pending_reply = asyncio.run(_process_message(handler, event, send_reply=send))

    assert len(send.calls) == 1
    assert pending_reply is None
    assert failures.failures == [], "准入受限不是发送失败，不得产生失败诊断"
    assert user_data.calls == []
    assert redis.pushed_messages == []
    assert orchestrator.calls == []
    assert observed == []
    lease = reservation_svc.last_lease
    assert lease is not None
    assert lease.confirmed is False
    assert lease.exited is True, "准入受限必须释放主动回复预占"


def test_post_actions_run_in_order_after_successful_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """送达后按固定顺序执行确认 → 好感度 → 近期上下文 → 片段 → 判定观测。"""
    order: list[str] = []
    redis = _FakeRedisForDebug()
    original_push = redis.push_message

    async def _tracked_push(group_id: str, message: MessageSchema) -> None:
        order.append("recent_context")
        await original_push(group_id, message)

    monkeypatch.setattr(redis, "push_message", _tracked_push)

    orchestrator = _RecordingOrchestrator()
    original_append = orchestrator.append_assistant_reply

    async def _tracked_append(
        *,
        group_id: str,
        trigger_message_id: str,
        body: str,
        timestamp: float,
        role_name: str | None = None,
        references: Sequence[str] = (),
    ) -> bool:
        order.append("segment")
        return await original_append(
            group_id=group_id,
            trigger_message_id=trigger_message_id,
            body=body,
            timestamp=timestamp,
            role_name=role_name,
            references=references,
        )

    monkeypatch.setattr(orchestrator, "append_assistant_reply", _tracked_append)

    user_data = _FakeUserData()
    original_adjust = user_data.adjust_user_favorability

    async def _tracked_adjust(user_id: str, delta: int) -> None:
        order.append("favorability")
        await original_adjust(user_id, delta)

    monkeypatch.setattr(user_data, "adjust_user_favorability", _tracked_adjust)

    observed: list[dict[str, object]] = []

    async def _observe(**kwargs: object) -> None:
        order.append("decision_observe")
        observed.append(dict(kwargs))

    reservation_svc = _FakeProactiveReservation()
    handler = _build_handler(
        result=_decision_result(force_reply=False, memory_candidate=False),
        redis=redis,
        reservation=reservation_svc,
        dsh_chat=_FakeDshChat(
            content="后置动作回复",
            delta=5,
            reason="测试",
        ),
        orchestrator=orchestrator,
    )
    monkeypatch.setattr(message_handler_module, "user_data_plugin", user_data)
    monkeypatch.setattr(_decision_module(), "observe_delivered_reply", _observe)
    _patch_both_configs(
        monkeypatch,
        lambda: _chat_memory_stub(
            bot_nickname="小鞠",
            proactive_enabled=True,
            face_reaction_enabled=False,
            face_reaction_id=None,
        ),
    )
    send = _SendRecorder(platform_message_id="platform-42")
    failures = _record_failures(monkeypatch, handler)

    pending_reply = asyncio.run(
        _process_message(handler, _post_action_event(), send_reply=send)
    )

    assert failures.failures == []
    assert pending_reply is not None
    assert order == [
        "favorability",
        "recent_context",
        "segment",
        "decision_observe",
    ], "后置动作必须按固定顺序执行（确认由租约 fake 单独记录）"
    lease = reservation_svc.last_lease
    assert lease is not None
    assert lease.confirmed is True

    # 近期上下文：优先使用平台返回的 message_id
    assert len(redis.pushed_messages) == 1
    pushed = redis.pushed_messages[0]
    assert pushed.message_id == "platform-42"
    assert pushed.is_bot is True
    assert pushed.content == "后置动作回复"
    assert pushed.group_id == "group-actions"
    assert pushed.user_id == "bot"

    # 好感度：触发用户 + 增量，且不传 operation_id
    assert user_data.calls == [("user-42", 5)]

    # 群对话片段：事件键 reply:{group}:{trigger_message}
    assert orchestrator.calls == [
        {
            "group_id": "group-actions",
            "trigger_message_id": "msg-actions",
            "body": "后置动作回复",
            "timestamp": pending_reply.reply_timestamp,
            "role_name": "小鞠",
            "references": ("msg-actions",),
        }
    ]

    # 判定观测：真实平台消息 ID 与 tz-aware 送达时间
    assert len(observed) == 1
    call = observed[0]
    assert call["platform_message_id"] == "platform-42"
    assert call["bot_self_id"] == "bot-1"
    assert call["adapter_name"] == "OneBot V11"
    assert call["group_id"] == "group-actions"
    assert call["reply_content"] == "后置动作回复"
    delivered_at = call["delivered_at"]
    assert isinstance(delivered_at, datetime)
    assert delivered_at.utcoffset() is not None, "送达时间必须是 tz-aware datetime"


def test_recent_context_falls_back_to_synthetic_message_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """平台未返回 message_id 时回退为 ``bot_{trigger_message_id}``。"""
    redis = _FakeRedisForDebug()
    handler = _make_post_action_handler(
        monkeypatch, redis=redis, orchestrator=_RecordingOrchestrator()
    )
    send = _SendRecorder(platform_message_id=None)

    asyncio.run(_run_post_action_attempt(handler, send=send))

    assert len(redis.pushed_messages) == 1
    assert redis.pushed_messages[0].message_id == "bot_msg-actions"


def test_post_action_failure_in_one_step_does_not_block_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """单项后置动作失败不阻断其余项，也不回头上报发送失败。"""
    redis = _FakeRedisForDebug()

    async def _failing_push(_group_id: str, _message: MessageSchema) -> None:
        msg = "近期上下文写入失败"
        raise RuntimeError(msg)

    monkeypatch.setattr(redis, "push_message", _failing_push)
    orchestrator = _RecordingOrchestrator()
    observed: list[dict[str, object]] = []
    handler = _make_post_action_handler(
        monkeypatch, redis=redis, orchestrator=orchestrator, observed=observed
    )
    send = _SendRecorder(platform_message_id="platform-7")

    pending_reply = asyncio.run(_run_post_action_attempt(handler, send=send))

    assert pending_reply is not None, "后置动作失败不得转成发送失败"
    # 近期上下文失败后，好感度、片段与判定观测仍然完成
    assert len(orchestrator.calls) == 1
    assert len(observed) == 1


def test_post_action_segment_and_observe_failures_are_isolated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """片段并入与判定观测各自失败时互不影响，也不上报发送失败。"""
    redis = _FakeRedisForDebug()
    orchestrator = _RecordingOrchestrator(error=RuntimeError("片段写入失败"))
    handler = _make_post_action_handler(
        monkeypatch, redis=redis, orchestrator=orchestrator
    )

    async def _failing_observe(**_kwargs: object) -> None:
        msg = "判定观测失败"
        raise RuntimeError(msg)

    monkeypatch.setattr(_decision_module(), "observe_delivered_reply", _failing_observe)
    send = _SendRecorder(platform_message_id="platform-8")

    pending_reply = asyncio.run(_run_post_action_attempt(handler, send=send))

    assert pending_reply is not None
    assert len(redis.pushed_messages) == 1
    assert len(orchestrator.calls) == 1


def test_proactive_confirm_failure_does_not_block_other_post_actions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """预占确认失败只记日志：好感度与回复历史仍然尽力完成。"""
    redis = _FakeRedisForDebug()
    orchestrator = _RecordingOrchestrator()
    reservation_svc = _FakeProactiveReservation(confirm_error=RuntimeError("确认失败"))
    handler = _make_post_action_handler(
        monkeypatch,
        redis=redis,
        orchestrator=orchestrator,
        reservation=reservation_svc,
    )
    send = _SendRecorder(platform_message_id="platform-9")

    pending_reply = asyncio.run(_run_post_action_attempt(handler, send=send))

    assert pending_reply is not None
    assert len(redis.pushed_messages) == 1
    assert len(orchestrator.calls) == 1
    lease = reservation_svc.last_lease
    assert lease is not None
    assert lease.confirmed is False, "确认失败时不得标记为已确认"


def test_cancelled_error_during_post_action_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """后置动作里的 ``CancelledError`` 原样传播，不被吞成普通失败。"""
    redis = _FakeRedisForDebug()

    async def _cancelled_push(_group_id: str, _message: MessageSchema) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(redis, "push_message", _cancelled_push)
    handler = _make_post_action_handler(
        monkeypatch, redis=redis, orchestrator=_RecordingOrchestrator()
    )
    send = _SendRecorder(platform_message_id="platform-10")

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_run_post_action_attempt(handler, send=send))


def test_read_buffers_failure_returns_failure_with_reaction_sent_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """read_buffers阶段异常→ failure.reaction_sent=False。"""
    redis = _FakeRedisForDebug(get_buffer_error=RuntimeError("Redis 读缓冲失败"))
    handler = _build_handler(redis=redis, memory=FakeHindsightMemory())
    _patch_both_configs(
        monkeypatch,
        lambda: _chat_memory_stub(
            proactive_enabled=False,
            bot_nickname="小鞠",
            face_reaction_enabled=True,
            face_reaction_id="76",
            error_notify_enabled=False,
        ),
    )
    event = _FakeEvent(
        "read测试",
        user_id="user-read",
        group_id="group-read",
        message_id="msg-read",
        nickname="read用户",
        platform_summoned=True,
    )
    failures = _record_failures(monkeypatch, handler)

    result = asyncio.run(_process_message(handler, event))

    assert result is None
    assert len(failures.failures) == 1
    failure = failures.failures[0]
    assert failure.stage == "read_buffers"
    assert failure.error_type == "RuntimeError"
    assert failure.reaction_sent is False


def test_pending_reply_freezes_bot_nickname_from_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TSK-192 phase B: PendingReply freezes identity from context ownership."""
    handler, _redis, event = _wire_reaction_sent_case(
        monkeypatch,
        face_reaction_enabled=False,
    )
    monkeypatch.setattr(
        message_handler_module,
        "get_context_config",
        lambda: SimpleNamespace(bot_nickname="冻结昵称"),
    )

    pending_reply = _run_reaction_sent_attempt(handler, event)

    assert pending_reply is not None
    assert pending_reply.bot_nickname == "冻结昵称"


def _pending_reply_with_payload(
    decision_payload: dict[str, object] | None,
) -> PendingReply:
    return PendingReply(
        reply="回复",
        reply_to_message_id="msg-1",
        message=MessageSchema(
            user_id="user-1",
            user_nickname="测试用户",
            group_id="group-1",
            content="你好",
            timestamp=1.0,
            message_id="msg-1",
        ),
        reply_result=ReplyResult(
            content="回复",
            favorability_delta=1,
            favorability_reason="测试",
        ),
        force_reply=True,
        bot_nickname="小鞠",
        bot_self_id="bot-1",
        adapter_name="OneBot V11",
        reason="platform_summon",
        request_trace_id="chat-msg-1",
        reply_timestamp=2.0,
        decision_payload=decision_payload,
    )


def test_log_delivered_decision_forwards_pending_reply_payload() -> None:
    """入口送达后的显式公共方法输出随回复返回的判定载荷。"""
    handler = _build_handler()
    logged: list[dict[str, object]] = []
    handler._log_decision = logged.append  # type: ignore[method-assign]

    handler.log_delivered_decision(
        _pending_reply_with_payload({"reply_action": "replied"})
    )

    assert logged == [{"reply_action": "replied"}]


def test_log_delivered_decision_skips_when_payload_is_absent() -> None:
    """判定载荷缺失时显式方法静默跳过，不写空日志。"""
    handler = _build_handler()
    logged: list[dict[str, object]] = []
    handler._log_decision = logged.append  # type: ignore[method-assign]

    handler.log_delivered_decision(_pending_reply_with_payload(None))

    assert logged == []
