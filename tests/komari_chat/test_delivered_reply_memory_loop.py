"""TSK-225 端到端闭环：群消息 + 已确认送达回复 → 同一份记忆对话片段。

本文件串联真实生产入口与真实共享实现：

1. 用户消息经 ``MessageHandler.process_message`` 入群对话缓冲（真实
   ``MessageHandler`` 入口、真实 ``ConversationSegmentStore`` /
   ``ConversationFlushOrchestrator``）；
2. 角色回复确认送达后经 ``ReplyCommitmentWorkflow.recover_fulfillment`` 的
   ``assistant_reply_history`` 并入**同一个**群对话缓冲；
3. 真实封口、真实对白渲染与真实 ``HindsightMemoryService`` 刷盘。

唯一替身是最外围 I/O：Redis 协议层（``LuaSemanticRedis``）、Hindsight SDK
传输层（``FakeHindsightClient``）、DSH 生成服务、平台 Bot、判定分发与回复
履约存储。断言目标是抵达 ``aretain_batch`` 的最终请求载荷。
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
from tests.komari_chat.fulfillment_commitment_support import (
    assistant_history_payload,
)

GROUP_ID = "700100"
USER_ID = "67890"
MESSAGE_ID = "900001"
BOT_SELF_ID = "12345"
BOT_NICKNAME = "小鞠"
USER_NICKNAME = "群友"
ROLE_NAME = "小鞠知花"
FULFILLMENT_ID = "reply-" + "b" * 64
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

    async def push_message_once(
        self,
        _group_id: str,
        message: Any,
        *,
        operation_id: str,
        dedupe_ttl_seconds: int | None = None,
    ) -> bool:
        self.operations.append((operation_id, dedupe_ttl_seconds))
        if operation_id in self._seen:
            return False
        self._seen.add(operation_id)
        self.messages.append(message)
        return True

    async def get_buffer(self, _group_id: str, *, limit: int = 10) -> list[Any]:
        del limit
        return list(self.messages)

    async def get_global_interaction_buffer(
        self, _user_id: str, *, limit: int = 10
    ) -> list[dict[str, object]]:
        del limit
        return []

    async def delete_chat_commit_evidence(self, _fulfillment_id: str) -> None:
        return None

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

            async def handoff(self) -> object:
                return object()

        return _Lease()

    async def confirm(
        self, _group_id: str, _reservation_id: str, *, cooldown_seconds: int
    ) -> None:
        del cooldown_seconds

    async def release(self, _group_id: str, _reservation_id: str) -> bool:
        return True

    async def confirm_call_count(self) -> int:
        return 0


class _ForbiddenFulfillment:
    """The delivered reply goes through the commitment executor, not here."""

    async def is_duplicate_event(self, fulfillment_id: str) -> bool:
        del fulfillment_id
        return False

    async def fulfill(self, _pending: object, **_kwargs: object) -> bool:
        raise AssertionError("本闭环不得经平台发送路径")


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


class _CommitmentRepository:
    """Single DELIVERED parent with the three frozen commitments."""

    def __init__(self, parent: dict[str, Any]) -> None:
        self.parent = parent
        self.children: dict[str, dict[str, Any]] = {
            "proactive_reply_confirmation": {
                "commitment_type": "proactive_reply_confirmation",
                "payload": None,
                "state": "COMPLETED",
                "attempt_count": 1,
                "last_error_code": None,
            },
            "favorability_adjustment": {
                "commitment_type": "favorability_adjustment",
                "payload": {
                    "user_id": "user-1",
                    "delta": 1,
                    "reason": "正常互动",
                },
                "state": "PENDING",
                "attempt_count": 0,
                "last_error_code": None,
            },
            "assistant_reply_history": {
                "commitment_type": "assistant_reply_history",
                "payload": assistant_history_payload(
                    group_id=GROUP_ID,
                    bot_nickname=BOT_NICKNAME,
                    reply_content="今晚是我值班哦",
                    reply_timestamp=NOW + 1,
                    reply_to_message_id=MESSAGE_ID,
                ),
                "state": "PENDING",
                "attempt_count": 0,
                "last_error_code": None,
            },
        }
        self.lease_owner: str | None = None

    async def claim_lease(
        self, _fulfillment_id: str, *, owner_token: str, lease_seconds: int
    ) -> dict[str, Any] | None:
        del lease_seconds
        if self.lease_owner is not None:
            return None
        self.lease_owner = owner_token
        return dict(self.parent)

    async def load_claimed_commitments(
        self, _fulfillment_id: str, *, owner_token: str
    ) -> list[dict[str, Any]] | None:
        if self.lease_owner != owner_token:
            return None
        return [
            dict(child) for child in self.children.values() if child["state"] == "PENDING"
        ]

    async def load_parent_attribution(
        self, _fulfillment_id: str
    ) -> dict[str, Any] | None:
        return dict(self.parent)

    async def renew_lease(
        self, _fulfillment_id: str, *, owner_token: str, lease_seconds: int
    ) -> bool:
        del lease_seconds
        return self.lease_owner == owner_token

    async def release_lease(self, _fulfillment_id: str, *, owner_token: str) -> bool:
        if self.lease_owner != owner_token:
            return False
        self.lease_owner = None
        return True

    async def mark_commitment_completed(
        self, _fulfillment_id: str, *, commitment_type: str, owner_token: str
    ) -> bool:
        if self.lease_owner != owner_token:
            return False
        child = self.children[commitment_type]
        child.update(state="COMPLETED", last_error_code=None, payload=None)
        return True

    async def mark_commitment_failed(
        self,
        _fulfillment_id: str,
        *,
        commitment_type: str,
        owner_token: str,
        error_code: str,
        max_attempts: int,
        retry_base_seconds: int,
        retry_max_seconds: int,
    ) -> str | None:
        del retry_base_seconds, retry_max_seconds
        if self.lease_owner != owner_token:
            return None
        child = self.children[commitment_type]
        attempts = int(child["attempt_count"]) + 1
        state = "FAILED" if attempts >= max_attempts else "RETRY_WAIT"
        child.update(state=state, attempt_count=attempts, last_error_code=error_code)
        return state

    async def complete_fulfillment(
        self, _fulfillment_id: str, *, owner_token: str
    ) -> bool:
        if self.lease_owner != owner_token:
            return False
        if not all(child["state"] == "COMPLETED" for child in self.children.values()):
            return False
        self.lease_owner = None
        return True


class _Favorability:
    async def adjust_user_favorability(
        self, _user_id: str, _delta: int, *, operation_id: str
    ) -> SimpleNamespace:
        del operation_id
        return SimpleNamespace(before=0, after=1, delta=1)


def _commitment_config() -> SimpleNamespace:
    return SimpleNamespace(
        reply_fulfillment_batch_size=20,
        reply_fulfillment_lease_seconds=30,
        reply_fulfillment_max_attempts=3,
        reply_fulfillment_retry_base_seconds=1,
        reply_fulfillment_retry_max_seconds=10,
    )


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
    handler.reply_fulfillment = _ForbiddenFulfillment()  # type: ignore[assignment]
    handler.proactive_reservation = _Reservation()  # type: ignore[assignment]
    handler.decision_engine = SimpleNamespace()  # type: ignore[assignment]
    handler._reaction_tasks = set()
    handler._conversation_flush = orchestrator  # type: ignore[assignment]
    return handler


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


def _commitment_workflow(monkeypatch: pytest.MonkeyPatch, repository: Any, orchestrator: Any) -> Any:
    module = import_module(
        "komari_bot.plugins.komari_chat.services.reply_commitment_workflow"
    )
    monkeypatch.setattr(
        module,
        "reply_fulfillment_finalization_granted",
        lambda **_kwargs: True,
    )
    return module.ReplyCommitmentWorkflow(
        repository=repository,
        redis=_RecentContext(),
        proactive_reservation=_Reservation(),
        user_data=_Favorability(),
        config_getter=_commitment_config,
        conversation_orchestrator_getter=lambda: orchestrator,
    )


# ---------------------------------------------------------------------------
# 验收：一条用户消息 + 一条已确认送达回复 → 同一份可读记忆片段
# ---------------------------------------------------------------------------


async def test_user_message_and_delivered_reply_reach_hindsight_as_one_dialogue(
    loop: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TZ", "Asia/Shanghai")
    _wire_entry(monkeypatch, loop.orchestrator)
    handler = _handler(loop.orchestrator)
    repository = _CommitmentRepository(
        {
            "fulfillment_id": FULFILLMENT_ID,
            "group_id": GROUP_ID,
            "bot_self_id": BOT_SELF_ID,
            "adapter_name": "OneBot V11",
            "platform_message_id": "424242",
            "delivered_at": NOW + 1,
            "delivery_state": "DELIVERED",
        }
    )
    workflow = _commitment_workflow(monkeypatch, repository, loop.orchestrator)

    await _ingest_user_message(handler)
    assert await workflow.recover_fulfillment(FULFILLMENT_ID) is True

    assert repository.children["assistant_reply_history"]["state"] == "COMPLETED"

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
    ], "用户发言与已确认送达的角色回复必须按时间顺序位于同一份对白"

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
    repository = _CommitmentRepository(
        {
            "fulfillment_id": FULFILLMENT_ID,
            "group_id": GROUP_ID,
            "bot_self_id": BOT_SELF_ID,
            "adapter_name": "OneBot V11",
            "platform_message_id": "424242",
            "delivered_at": NOW + 1,
            "delivery_state": "DELIVERED",
        }
    )
    workflow = _commitment_workflow(monkeypatch, repository, loop.orchestrator)

    await _ingest_user_message(handler)
    await workflow.recover_fulfillment(FULFILLMENT_ID)
    await loop.store.seal_due(GROUP_ID, now=loop.clock[0], force=True)
    await loop.orchestrator.run_once()

    lines = loop.backend.retain_calls[0]["items"][0]["content"].split("\n")
    assert lines[0].startswith(f"[2026-12-07 00:15:00+00:00] {USER_NICKNAME}")
    assert lines[1].startswith(f"[2026-12-07 00:15:01+00:00] {BOT_NICKNAME} (角色):")


async def test_delivered_reply_is_not_buffered_twice_on_repeat_recovery(
    loop: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一履约重放不会重复并入角色回复。"""
    _wire_entry(monkeypatch, loop.orchestrator)
    handler = _handler(loop.orchestrator)
    repository = _CommitmentRepository(
        {
            "fulfillment_id": FULFILLMENT_ID,
            "group_id": GROUP_ID,
            "bot_self_id": BOT_SELF_ID,
            "adapter_name": "OneBot V11",
            "platform_message_id": "424242",
            "delivered_at": NOW + 1,
            "delivery_state": "DELIVERED",
        }
    )
    workflow = _commitment_workflow(monkeypatch, repository, loop.orchestrator)

    await _ingest_user_message(handler)
    assert await workflow.recover_fulfillment(FULFILLMENT_ID) is True

    # 模拟「完成标记结果未知」后的重放：子项退回 PENDING，父项重新可领取。
    repository.children["assistant_reply_history"]["state"] = "PENDING"
    repository.children["assistant_reply_history"]["payload"] = (
        assistant_history_payload(
            group_id=GROUP_ID,
            bot_nickname=BOT_NICKNAME,
            reply_content="今晚是我值班哦",
            reply_timestamp=NOW + 1,
            reply_to_message_id=MESSAGE_ID,
        )
    )
    repository.children["favorability_adjustment"].update(
        state="PENDING",
        payload={"user_id": "user-1", "delta": 1, "reason": "正常互动"},
    )
    assert await workflow.recover_fulfillment(FULFILLMENT_ID) is True

    await loop.store.seal_due(GROUP_ID, now=loop.clock[0], force=True)
    await loop.orchestrator.run_once()

    lines = loop.backend.retain_calls[0]["items"][0]["content"].split("\n")
    assert len(lines) == 2, "角色回复按 reply:<fulfillment_id> 幂等，不得重复入片段"
