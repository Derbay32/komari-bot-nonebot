"""TSK-225 端到端闭环：群消息 + 已送达回复 → 同一份记忆对话片段。

本文件串联真实生产入口与真实共享实现：

1. 用户消息经 ``MessageHandler.process_message`` 入群对话缓冲（真实
   ``MessageHandler`` 入口、真实 ``ConversationSegmentStore`` /
   ``ConversationFlushOrchestrator``）；
2. 角色回复送达后经 ``MessageHandler._run_post_actions`` 的回复历史段并入
   **同一个**群对话缓冲（ADR-0026：请求内尽力执行，事件键
   ``reply:{group}:{触发消息}``）；
3. 真实封口、真实对白渲染与真实 ``HindsightMemoryService`` 刷盘。

唯一替身是最外围 I/O：Redis 协议层（``LuaSemanticRedis``）、Hindsight SDK
传输层（``FakeHindsightClient``）、DSH 生成服务、平台 Bot、判定分发与好感度
存储。断言目标是抵达 ``aretain_batch`` 的最终请求载荷。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from importlib import import_module
from types import SimpleNamespace
from typing import Any, cast

import pytest

from komari_bot.decision.jev import (
    DecisionMessage,
    DecisionRequest,
    DecisionResult,
    EventIdentity,
)
from komari_bot.plugins.komari_chat.handlers import message_handler as mh
from komari_bot.plugins.komari_chat.services.conversation_flush import (
    ConversationFlushOrchestrator,
    FlushDiagnostic,
)
from komari_bot.plugins.komari_chat.services.conversation_segment_store import (
    ConversationSegmentStore,
)
from tests.komari_chat.conversation_segment_support import (
    LuaSemanticRedis,
    RetainBackend,
    build_hindsight_service,
    service_config,
)

GROUP_ID = "700100"
USER_ID = "67890"
MESSAGE_ID = "900001"
BOT_SELF_ID = "12345"
BOT_NICKNAME = "小鞠"
USER_NICKNAME = "群友"
ROLE_NAME = "小鞠知花"
NOW = datetime(2026, 12, 7, 0, 15, tzinfo=UTC).timestamp()


# ---------------------------------------------------------------------------
# 生产入口替身（平台与判定边界）
# ---------------------------------------------------------------------------


class _RecentContext:
    """近期上下文存储替身：记录已确认送达回复的幂等写入。"""

    def __init__(self) -> None:
        self.messages: list[Any] = []
        self.operations: list[tuple[str, int | None]] = []
        self._seen: set[str] = set()

    async def push_message(self, _group_id: str, message: Any) -> None:
        self.messages.append(message)

    async def get_buffer(self, _group_id: str, *, limit: int = 10) -> list[Any]:
        del limit
        return list(self.messages)

    async def get_global_interaction_buffer(
        self, _user_id: str, *, limit: int = 10
    ) -> list[dict[str, object]]:
        del limit
        return []

    async def push_global_interaction_once(self, **_kwargs: object) -> bool:
        msg = "interaction_history 协议已退役"
        raise AssertionError(msg)


class _Reservation:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    async def reserve(self, group_id: str, reservation_id: str) -> Any:
        self.calls.append((group_id, reservation_id))

        class _Lease:
            async def __aenter__(self) -> "_Lease":
                return self

            async def __aexit__(self, *_exc: object) -> bool:
                return False

            async def confirm(self) -> None:
                return None

        return _Lease()

    async def confirm(
        self, _group_id: str, _reservation_id: str, *, cooldown_seconds: int
    ) -> None:
        del cooldown_seconds

    async def release(self, _group_id: str, _reservation_id: str) -> bool:
        return True

    async def confirm_call_count(self) -> int:
        return 0


class _Bot:
    def __init__(self) -> None:
        self.self_id = BOT_SELF_ID
        self.type = "OneBot V11"

    async def call_api(self, _api: str, **_data: object) -> object:
        return {"message_id": 1}


class _Event:
    def __init__(self) -> None:
        from nonebot.adapters.onebot.v11 import Message

        self.user_id = int(USER_ID)
        self.group_id = int(GROUP_ID)
        self.message_id = MESSAGE_ID
        self.self_id = int(BOT_SELF_ID)
        self.to_me = False
        self.reply = None
        self.message = Message("今天谁值班？")
        self.sender = SimpleNamespace(
            user_id=int(USER_ID),
            nickname=USER_NICKNAME,
            card=USER_NICKNAME,
        )


class _ScriptedDispatch:
    """Non-chat route: the message is stored and buffered, no reply."""

    def __init__(self, request: DecisionRequest, result: DecisionResult) -> None:
        self.request = request
        self.result = result

    async def evaluate(
        self, _engine: object, *, summary_candidate: bool
    ) -> DecisionResult:
        assert summary_candidate is False
        return self.result

    async def claim_handoff(self, _route: str) -> bool:
        return False


def _request() -> DecisionRequest:
    return DecisionRequest(
        event=EventIdentity(
            protocol="onebot_v11",
            account_id=BOT_SELF_ID,
            group_id=GROUP_ID,
            message_id=MESSAGE_ID,
        ),
        target=DecisionMessage(
            message_id=MESSAGE_ID,
            group_id=GROUP_ID,
            sender_id=USER_ID,
            text="今天谁值班？",
            timestamp=datetime.fromtimestamp(NOW, UTC),
            display_name=USER_NICKNAME,
        ),
        received_at=datetime.fromtimestamp(NOW, UTC),
        dispatch_id=f"dispatch-{MESSAGE_ID}",
    )


def _result() -> DecisionResult:
    return DecisionResult(
        decision_id="decision-1",
        status="success",
        reason_code="classified",
        route="none",
        force_reply=False,
        effective_reply="silent",
        retain_recent=True,
        memory_candidate=True,
    )


def _chat_config() -> SimpleNamespace:
    return SimpleNamespace(
        chat_enabled=True,
        proactive_enabled=False,
        context_messages_limit=10,
        context_max_utf8_bytes=24_000,
        context_max_estimated_tokens=6_000,
        bot_nickname=BOT_NICKNAME,
        bot_aliases=[BOT_NICKNAME],
        error_notify_enabled=False,
        face_reaction_enabled=False,
        face_reaction_id=None,
        agent_max_rounds=10,
        agent_max_tool_calls_per_round=4,
        agent_max_total_tool_calls=20,
        agent_tool_call_mode="required",
        image_understanding_mode="native",
        vision_image_download_max_count=4,
        vision_image_download_max_bytes=8 * 1024 * 1024,
        vision_image_download_total_max_bytes=20 * 1024 * 1024,
        vision_image_download_max_pixels=40_000_000,
        vision_image_download_concurrency=2,
        vision_image_download_connect_timeout_seconds=5.0,
        vision_image_download_read_timeout_seconds=30.0,
        vision_image_download_total_timeout_seconds=45.0,
    )


# ---------------------------------------------------------------------------
# 履约存储替身（只覆盖本闭环消费的窄接口）
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 闭环装配
# ---------------------------------------------------------------------------


@pytest.fixture
def loop(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    backend = RetainBackend()
    service = build_hindsight_service(
        monkeypatch,
        backend,
        config_getter=lambda: service_config(),
    )
    redis = LuaSemanticRedis()
    clock = [NOW + 2]
    diagnostics: list[FlushDiagnostic] = []
    store = ConversationSegmentStore(redis, clock=lambda: clock[0])
    orchestrator = ConversationFlushOrchestrator(
        store=store,
        memory_getter=lambda: service,
        admission_checker=lambda **_kwargs: True,
        clock=lambda: clock[0],
        role_name_getter=lambda: ROLE_NAME,
        diagnostic_sink=diagnostics.append,
    )
    return SimpleNamespace(
        backend=backend,
        service=service,
        redis=redis,
        store=store,
        orchestrator=orchestrator,
        diagnostics=diagnostics,
        clock=clock,
    )


def _wire_entry(monkeypatch: pytest.MonkeyPatch, orchestrator: Any) -> None:
    chat_config = _chat_config()
    monkeypatch.setattr(mh, "get_config", lambda: chat_config)
    monkeypatch.setattr(mh, "get_context_config", lambda: chat_config)
    monkeypatch.setattr(mh, "get_conversation_flush_orchestrator", lambda: orchestrator)
    monkeypatch.setattr(mh.time, "time", lambda: NOW)

    async def _not_superuser(_bot: object, _event: object) -> bool:
        return False

    monkeypatch.setattr(mh, "SUPERUSER", _not_superuser)


def _handler(orchestrator: Any) -> Any:
    from tests.komari_chat.hindsight_recall_support import FakeHindsightMemory

    handler = mh.MessageHandler.__new__(mh.MessageHandler)
    handler.redis = _RecentContext()  # type: ignore[assignment]
    handler.hindsight_memory = FakeHindsightMemory()  # type: ignore[assignment]
    handler.proactive_reservation = _Reservation()  # type: ignore[assignment]
    handler.decision_engine = SimpleNamespace()  # type: ignore[assignment]
    handler._reaction_tasks = set()
    handler._conversation_flush = orchestrator  # type: ignore[assignment]
    return handler


class _FavorabilityRecorder:
    """好感度调整替身：闭环只关心角色回复入片段，不校验好感度语义。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []

    async def adjust_user_favorability(self, user_id: str, delta: int) -> None:
        self.calls.append((user_id, delta))


async def _ingest_user_message(handler: Any) -> None:
    dispatch = _ScriptedDispatch(_request(), _result())
    assert (
        await handler.process_message(
            cast("Any", _Bot()),
            cast("Any", _Event()),
            decision_dispatch=cast("Any", dispatch),
            reply_allowed=True,
        )
        is None
    )


def _delivered_reply(
    handler: Any,
    monkeypatch: pytest.MonkeyPatch,
    *,
    reply_content: str = "今晚是我值班哦",
    platform_message_id: str | None = "424242",
) -> Any:
    """构造一条已送达回复载荷，返回驱动后置动作的协程工厂。"""
    recorder = _FavorabilityRecorder()
    monkeypatch.setattr(mh, "user_data_plugin", recorder)
    chat_result = import_module(
        "komari_bot.plugins.komari_chat.services.chat_result"
    )
    from komari_bot.context.redis_store import MessageSchema as ContextMessage

    pending_reply = SimpleNamespace(
        reply=reply_content,
        reply_to_message_id=MESSAGE_ID,
        message=ContextMessage(
            user_id=USER_ID,
            user_nickname=USER_NICKNAME,
            group_id=GROUP_ID,
            content="今天谁值班？",
            timestamp=NOW,
            message_id=MESSAGE_ID,
        ),
        reply_result=chat_result.ReplyResult(
            content=reply_content,
            favorability_delta=1,
            favorability_reason="正常互动",
        ),
        bot_nickname=BOT_NICKNAME,
        bot_self_id=BOT_SELF_ID,
        adapter_name="OneBot V11",
        reply_timestamp=NOW + 1,
    )

    async def _deliver() -> None:
        await handler._run_post_actions(
            pending_reply,
            lease=None,
            platform_message_id=platform_message_id,
        )

    return _deliver


# ---------------------------------------------------------------------------
# 验收：一条用户消息 + 一条已送达回复 → 同一份可读记忆片段
# ---------------------------------------------------------------------------


async def test_user_message_and_delivered_reply_reach_hindsight_as_one_dialogue(
    loop: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TZ", "Asia/Shanghai")
    _wire_entry(monkeypatch, loop.orchestrator)
    handler = _handler(loop.orchestrator)

    await _ingest_user_message(handler)
    await _delivered_reply(handler, monkeypatch)()

    # 真实封口 + 真实渲染 + 真实 Hindsight 服务刷盘
    await loop.store.seal_due(GROUP_ID, now=loop.clock[0], force=True)
    await loop.orchestrator.run_once()

    assert loop.diagnostics == []
    assert len(loop.backend.retain_calls) == 1
    call = loop.backend.retain_calls[0]
    item = call["items"][0]

    lines = item["content"].split("\n")
    assert lines == [
        f"[2026-12-07 08:15:00+08:00] {USER_NICKNAME} (QQ:{USER_ID}): 今天谁值班？",
        f"[2026-12-07 08:15:01+08:00] {BOT_NICKNAME} (角色): "
        f"[回复 {USER_NICKNAME} (QQ:{USER_ID})] 今晚是我值班哦",
    ], "用户发言与已送达的角色回复必须按时间顺序位于同一份对白"

    assert call["retain_async"] is True
    assert call["document_id"].startswith("komari-online-v2-")
    assert item["update_mode"] == "replace"
    assert GROUP_ID in item["context"]
    assert "(角色)" in item["context"]
    assert item["metadata"]["entry_count"] == "2"
    assert json.loads(json.dumps(call["operation_id"])) == call["operation_id"]


async def test_tz_rendering_follows_the_process_timezone(
    loop: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一时刻在不同 ``TZ`` 下按本地带时区渲染，不影响片段身份。"""
    monkeypatch.setenv("TZ", "UTC")
    _wire_entry(monkeypatch, loop.orchestrator)
    handler = _handler(loop.orchestrator)

    await _ingest_user_message(handler)
    await _delivered_reply(handler, monkeypatch)()
    await loop.store.seal_due(GROUP_ID, now=loop.clock[0], force=True)
    await loop.orchestrator.run_once()

    lines = loop.backend.retain_calls[0]["items"][0]["content"].split("\n")
    assert lines[0].startswith(f"[2026-12-07 00:15:00+00:00] {USER_NICKNAME}")
    assert lines[1].startswith(f"[2026-12-07 00:15:01+00:00] {BOT_NICKNAME} (角色):")


async def test_delivered_reply_is_not_buffered_twice_on_repeat_delivery(
    loop: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一送达后置动作重复执行不会重复并入角色回复（事件键幂等）。"""
    _wire_entry(monkeypatch, loop.orchestrator)
    handler = _handler(loop.orchestrator)
    deliver = _delivered_reply(handler, monkeypatch)

    await _ingest_user_message(handler)
    await deliver()
    # 事件重投等场景下后置动作会再次执行：片段写入按事件键幂等。
    await deliver()

    await loop.store.seal_due(GROUP_ID, now=loop.clock[0], force=True)
    await loop.orchestrator.run_once()

    lines = loop.backend.retain_calls[0]["items"][0]["content"].split("\n")
    assert len(lines) == 2, "角色回复按 reply:{group}:{触发消息} 幂等，不得重复入片段"


async def test_synthetic_message_id_is_used_when_platform_id_is_missing(
    loop: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """平台未返回消息 ID 时近期上下文回退为 ``bot_{trigger}``，片段仍只并入一次。"""
    _wire_entry(monkeypatch, loop.orchestrator)
    handler = _handler(loop.orchestrator)

    await _ingest_user_message(handler)
    await _delivered_reply(handler, monkeypatch, platform_message_id=None)()

    recent = cast("Any", handler.redis)
    assert [message.message_id for message in recent.messages] == [
        MESSAGE_ID,
        f"bot_{MESSAGE_ID}",
    ]

    await loop.store.seal_due(GROUP_ID, now=loop.clock[0], force=True)
    await loop.orchestrator.run_once()
    lines = loop.backend.retain_calls[0]["items"][0]["content"].split("\n")
    assert len(lines) == 2
