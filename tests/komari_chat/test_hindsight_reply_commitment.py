"""TSK-225 delivered-reply memory writing through the conversation buffer.

A confirmed-delivered reply no longer freezes its own Hindsight retain
request. ``assistant_reply_history`` instead merges the reply into the same
group conversation segment as the group's user messages; the segment flush
orchestrator submits that readable dialogue to Hindsight afterwards.

The tests drive the real production seams: the fulfillment domain/value
objects, ``ReplyFulfillmentWorkflow.fulfill``, the generation wrapper in
``MessageHandler`` and ``ReplyCommitmentWorkflow.recover_fulfillment``. The
conversation buffer is observed at the narrow orchestrator seam
(``append_assistant_reply``) so the tests read exactly what would be stored
for the later Hindsight submission.
"""

from __future__ import annotations

import asyncio
from importlib import import_module
from types import SimpleNamespace
from typing import Any

import pytest
from redis.exceptions import RedisError

from komari_bot.context.redis_store import MessageSchema
from komari_bot.plugins.komari_chat.reply_fulfillment_domain import (
    COMMITMENT_TYPES,
)
from tests.komari_chat.fulfillment_commitment_support import (
    ConversationOrchestratorDouble,
)
from tests.komari_chat.hindsight_recall_support import (
    FakeHindsightMemory,
    fake_recall_session,
)

_FULFILLMENT_ID = "reply-" + "b" * 64


def _domain() -> Any:
    return import_module("komari_bot.plugins.komari_chat.reply_fulfillment_domain")


def _pending_reply_type() -> Any:
    return import_module(
        "komari_bot.plugins.komari_chat.handlers.message_handler"
    ).PendingReply


def _reply_result(**overrides: Any) -> Any:
    result_type = import_module(
        "komari_bot.plugins.komari_chat.services.chat_result"
    ).ReplyResult
    values: dict[str, Any] = {
        "content": "回复正文",
        "favorability_delta": 1,
        "favorability_reason": "正常互动",
    }
    values.update(overrides)
    return result_type(**values)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 1. 领域：三个固定承诺，Hindsight 子承诺彻底退役
# ---------------------------------------------------------------------------


def test_domain_registers_exactly_the_three_active_commitments() -> None:
    """Only the three preserved effects are active commitment types."""
    domain = _domain()

    assert COMMITMENT_TYPES == (
        "proactive_reply_confirmation",
        "favorability_adjustment",
        "assistant_reply_history",
    )
    assert not hasattr(domain, "HindsightMemoryPayload")
    assert "HindsightMemoryPayload" not in domain.__all__

    with pytest.raises((TypeError, ValueError)):
        domain.ReplyCommitmentInput(
            commitment_type="hindsight_memory",
            payload=SimpleNamespace(to_json=dict),
        )
    with pytest.raises((TypeError, ValueError)):
        domain.ReplyCommitmentInput(
            commitment_type="interaction_history",
            payload=SimpleNamespace(to_json=dict),
        )


def test_assistant_history_payload_keeps_an_optional_reply_target() -> None:
    """The frozen history payload carries the minimal reply-target hint."""
    payload_type = _domain().AssistantReplyHistoryPayload

    with_target = payload_type(
        group_id="group-1",
        bot_nickname="小鞠",
        reply_content="回复正文",
        reply_timestamp=2.0,
        reply_to_message_id="message-1",
    )
    assert with_target.to_json() == {
        "group_id": "group-1",
        "bot_nickname": "小鞠",
        "reply_content": "回复正文",
        "reply_timestamp": 2.0,
        "reply_to_message_id": "message-1",
    }

    without_target = payload_type(
        group_id="group-1",
        bot_nickname="小鞠",
        reply_content="回复正文",
        reply_timestamp=2.0,
    )
    assert without_target.reply_to_message_id is None


def test_persisted_assistant_history_without_the_new_field_still_executes() -> None:
    """Rows frozen before the switch deserialize with a ``None`` target hint."""
    payload_type = _domain().AssistantReplyHistoryPayload

    legacy = payload_type(
        group_id="group-1", bot_nickname="小鞠", reply_content="回复正文", reply_timestamp=2.0
    )

    assert legacy.reply_to_message_id is None


# ---------------------------------------------------------------------------
# 2. 冻结：三项承诺，无远端目标指纹
# ---------------------------------------------------------------------------


class _DraftStore:
    """Fulfillment repository double that keeps the first frozen draft."""

    def __init__(self) -> None:
        self.records: dict[str, Any] = {}

    async def has_fulfillment(self, fulfillment_id: str) -> bool:
        return fulfillment_id in self.records

    async def prepare(self, draft: Any) -> bool:
        if draft.fulfillment_id in self.records:
            return False
        self.records[draft.fulfillment_id] = draft
        return True

    async def mark_send_started(self, fulfillment_id: str) -> bool:
        return fulfillment_id in self.records


class _Handoff:
    group_id = "group-1"
    reservation_id = "reservation-1"
    cooldown_seconds = 300

    async def release(self) -> bool:
        return True


def _config() -> SimpleNamespace:
    return SimpleNamespace(
        proactive_cooldown=300,
        reply_fulfillment_batch_size=20,
        reply_fulfillment_lease_seconds=60,
        reply_fulfillment_max_attempts=5,
        reply_fulfillment_retry_base_seconds=1,
        reply_fulfillment_retry_max_seconds=3600,
        reply_fulfillment_tombstone_retention_days=30,
        reply_fulfillment_freshness_seconds=120,
    )


def _pending_reply(
    *,
    reply_content: str = "回复正文",
    bot_nickname: str = "小鞠",
    bot_self_id: str = "bot-1",
    adapter_name: str = "onebot.v11",
    with_reservation: bool = True,
    reply_timestamp: float = 2.0,
    reply_to_message_id: str = "message-1",
) -> Any:
    message = MessageSchema(
        user_id="user-1",
        user_nickname="测试用户",
        group_id="group-1",
        content="用户正文",
        timestamp=1.0,
        message_id="message-1",
    )
    return _pending_reply_type()(
        reply=reply_content,
        reply_to_message_id=reply_to_message_id,
        message=message,
        reply_result=_reply_result(content=reply_content),
        force_reply=False,
        bot_nickname=bot_nickname,
        bot_self_id=bot_self_id,
        adapter_name=adapter_name,
        reason="optional",
        fulfillment_id=_FULFILLMENT_ID,
        request_trace_id="chat-message-1",
        reply_timestamp=reply_timestamp,
        proactive_reservation_id="reservation-1" if with_reservation else None,
        proactive_handoff=_Handoff() if with_reservation else None,
    )


def _fulfillment_workflow(store: _DraftStore) -> Any:
    module = import_module(
        "komari_bot.plugins.komari_chat.services.reply_fulfillment_workflow"
    )
    return module.ReplyFulfillmentWorkflow(
        repository=store,
        proactive_reservation=SimpleNamespace(),
        config_getter=_config,
        recovery_senders_getter=dict,
        commitment_workflow=SimpleNamespace(),
        alert_service=SimpleNamespace(),
    )


async def _freeze(workflow: Any, pending: Any) -> Any:
    async def _cancel(_pending_reply: object) -> object:
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await workflow.fulfill(pending, send_reply=_cancel)
    return workflow, pending


async def test_fulfill_freezes_exactly_three_commitments_without_any_retain() -> None:
    """The draft carries the three effects and no frozen Hindsight request."""
    store = _DraftStore()
    workflow = _fulfillment_workflow(store)

    await _freeze(workflow, _pending_reply())

    draft = store.records[_FULFILLMENT_ID]
    assert [item.commitment_type for item in draft.commitments] == [
        "proactive_reply_confirmation",
        "favorability_adjustment",
        "assistant_reply_history",
    ]
    history = next(
        item
        for item in draft.commitments
        if item.commitment_type == "assistant_reply_history"
    )
    assert history.to_json() == {
        "group_id": "group-1",
        "bot_nickname": "小鞠",
        "reply_content": "回复正文",
        "reply_timestamp": 2.0,
        "reply_to_message_id": "message-1",
    }
    assert draft.reply_content == "回复正文"


async def test_fulfill_keeps_history_and_favorability_without_a_reservation() -> None:
    """Only the proactive confirmation is conditional; the rest always apply."""
    store = _DraftStore()
    workflow = _fulfillment_workflow(store)

    await _freeze(workflow, _pending_reply(with_reservation=False))

    draft = store.records[_FULFILLMENT_ID]
    assert [item.commitment_type for item in draft.commitments] == [
        "favorability_adjustment",
        "assistant_reply_history",
    ]


def test_pending_reply_has_no_remote_target_fingerprint() -> None:
    """The pending reply no longer freezes a remote memory target."""
    pending = _pending_reply()

    assert not hasattr(pending, "hindsight_target_fingerprint")
    assert not hasattr(pending.reply_result, "hindsight_target_fingerprint")


# ---------------------------------------------------------------------------
# 3. 执行器：已确认送达的回复并入同一群对话缓冲
# ---------------------------------------------------------------------------


class _CommitmentRepository:
    """In-memory parent/child fulfillment store for executor tests."""

    def __init__(self) -> None:
        self.parents: dict[str, dict[str, Any]] = {}
        self.children: dict[str, dict[str, dict[str, Any]]] = {}
        self.failure_calls: list[tuple[str, str, str]] = []

    def seed(
        self,
        fulfillment_id: str,
        *,
        group_id: str = "group-1",
        include_proactive: bool = False,
        history_payload: dict[str, Any] | None = None,
        delivery_state: str = "DELIVERED",
        claimed: dict[str, Any] | None = None,
    ) -> None:
        payloads: dict[str, dict[str, Any]] = {
            "favorability_adjustment": {
                "user_id": "user-1",
                "delta": 1,
                "reason": "正常互动",
            },
            "assistant_reply_history": history_payload
            if history_payload is not None
            else {
                "group_id": group_id,
                "bot_nickname": "小鞠",
                "reply_content": "回复正文",
                "reply_timestamp": 2.0,
                "reply_to_message_id": "message-1",
            },
        }
        if include_proactive:
            payloads = {
                "proactive_reply_confirmation": {
                    "group_id": group_id,
                    "reservation_id": "reservation-1",
                    "cooldown_seconds": 300,
                },
                **payloads,
            }
        self.parents[fulfillment_id] = {
            "fulfillment_id": fulfillment_id,
            "delivery_state": delivery_state,
            "group_id": group_id,
            "completed": False,
            "lease_owner": None,
            "claimed": claimed,
        }
        self.children[fulfillment_id] = {
            commitment_type: {
                "commitment_type": commitment_type,
                "payload": payload,
                "state": "PENDING",
                "attempt_count": 0,
                "last_error_code": None,
            }
            for commitment_type, payload in payloads.items()
        }

    def snapshot(self, fulfillment_id: str, commitment_type: str) -> Any:
        return SimpleNamespace(**self.children[fulfillment_id][commitment_type])

    def make_retries_due(self, fulfillment_id: str) -> None:
        for child in self.children[fulfillment_id].values():
            if child["state"] == "RETRY_WAIT":
                child["state"] = "PENDING"

    async def claim_lease(
        self,
        fulfillment_id: str,
        *,
        owner_token: str,
        lease_seconds: int,
    ) -> dict[str, Any] | None:
        del lease_seconds
        parent = self.parents[fulfillment_id]
        if parent["lease_owner"] is not None:
            return None
        if parent["delivery_state"] != "DELIVERED":
            return None
        parent["lease_owner"] = owner_token
        return {
            "fulfillment_id": fulfillment_id,
            "group_id": parent["group_id"],
            **(parent["claimed"] or {}),
        }

    async def claim_pending(
        self,
        *,
        owner_token: str,
        limit: int,
        lease_seconds: int,
    ) -> list[dict[str, Any]]:
        del lease_seconds
        claimed: list[dict[str, Any]] = []
        for fulfillment_id, parent in self.parents.items():
            if len(claimed) >= limit:
                break
            if parent["delivery_state"] != "DELIVERED" or parent["completed"]:
                continue
            if parent["lease_owner"] is not None:
                continue
            parent["lease_owner"] = owner_token
            claimed.append(
                {
                    "fulfillment_id": fulfillment_id,
                    "group_id": parent["group_id"],
                    **(parent["claimed"] or {}),
                }
            )
        return claimed

    async def load_claimed_commitments(
        self,
        fulfillment_id: str,
        *,
        owner_token: str,
    ) -> list[dict[str, Any]] | None:
        if self.parents[fulfillment_id]["lease_owner"] != owner_token:
            return None
        return [
            dict(child)
            for child in self.children[fulfillment_id].values()
            if child["state"] == "PENDING"
        ]

    async def load_parent_attribution(
        self,
        fulfillment_id: str,
    ) -> dict[str, Any] | None:
        parent = self.parents.get(fulfillment_id)
        if parent is None:
            return None
        return {"fulfillment_id": fulfillment_id, "group_id": parent["group_id"]}

    async def mark_commitment_completed(
        self,
        fulfillment_id: str,
        *,
        commitment_type: str,
        owner_token: str,
    ) -> bool:
        if self.parents[fulfillment_id]["lease_owner"] != owner_token:
            return False
        child = self.children[fulfillment_id][commitment_type]
        child.update(state="COMPLETED", last_error_code=None, payload=None)
        return True

    async def mark_commitment_failed(
        self,
        fulfillment_id: str,
        *,
        commitment_type: str,
        owner_token: str,
        error_code: str,
        max_attempts: int,
        retry_base_seconds: int,
        retry_max_seconds: int,
    ) -> str | None:
        del retry_base_seconds, retry_max_seconds
        if self.parents[fulfillment_id]["lease_owner"] != owner_token:
            return None
        child = self.children[fulfillment_id][commitment_type]
        attempts = int(child["attempt_count"]) + 1
        state = "FAILED" if attempts >= max_attempts else "RETRY_WAIT"
        child.update(state=state, attempt_count=attempts, last_error_code=error_code)
        self.failure_calls.append((fulfillment_id, commitment_type, error_code))
        return state

    async def complete_fulfillment(
        self,
        fulfillment_id: str,
        *,
        owner_token: str,
    ) -> bool:
        parent = self.parents[fulfillment_id]
        if parent["lease_owner"] != owner_token:
            return False
        if not all(
            child["state"] == "COMPLETED"
            for child in self.children[fulfillment_id].values()
        ):
            return False
        parent["completed"] = True
        parent["lease_owner"] = None
        return True

    async def renew_lease(
        self,
        fulfillment_id: str,
        *,
        owner_token: str,
        lease_seconds: int,
    ) -> bool:
        del lease_seconds
        return self.parents[fulfillment_id]["lease_owner"] == owner_token

    async def release_lease(
        self,
        fulfillment_id: str,
        *,
        owner_token: str,
    ) -> bool:
        parent = self.parents[fulfillment_id]
        if parent["lease_owner"] != owner_token:
            return False
        parent["lease_owner"] = None
        return True


class _RecentContext:
    """Recent-context store double with persistent idempotency evidence."""

    def __init__(self) -> None:
        self.messages: list[MessageSchema] = []
        self.operations: list[tuple[str, int | None]] = []
        self.error: BaseException | None = None
        self._seen: set[str] = set()

    async def push_message_once(
        self,
        _group_id: str,
        message: MessageSchema,
        *,
        operation_id: str,
        dedupe_ttl_seconds: int | None = None,
    ) -> bool:
        self.operations.append((operation_id, dedupe_ttl_seconds))
        if self.error is not None:
            raise self.error
        if operation_id in self._seen:
            return False
        self._seen.add(operation_id)
        self.messages.append(message)
        return True


_UNSET = object()


def _commitment_workflow(
    repository: _CommitmentRepository,
    *,
    recent_context: _RecentContext | None = None,
    buffer: ConversationOrchestratorDouble | None = None,
    getter: Any = _UNSET,
) -> Any:
    """Build the real executor; the buffer is reachable only through its getter.

    ``getter=_UNSET`` + ``buffer`` wires the shared orchestrator double.
    ``getter=None`` (the default when no buffer is given) leaves the
    production runtime seam unconfigured, which is what isolated recovery
    looks like. An explicit callable can return ``None`` to simulate a
    runtime seam that is not ready yet.
    """
    module = import_module(
        "komari_bot.plugins.komari_chat.services.reply_commitment_workflow"
    )
    if getter is _UNSET:
        getter = None if buffer is None else (lambda: buffer)
    kwargs: dict[str, Any] = (
        {} if getter is None else {"conversation_orchestrator_getter": getter}
    )
    return module.ReplyCommitmentWorkflow(
        repository=repository,
        redis=recent_context or _RecentContext(),
        proactive_reservation=SimpleNamespace(),
        user_data=SimpleNamespace(
            adjust_user_favorability=lambda *_a, **_k: asyncio.sleep(0),
        ),
        config_getter=_config,
        **kwargs,
    )


async def test_delivered_history_merges_one_role_reply_into_the_conversation_buffer() -> (
    None
):
    """Recent context first, then the same group's conversation segment."""
    repository = _CommitmentRepository()
    repository.seed(_FULFILLMENT_ID)
    recent_context = _RecentContext()
    buffer = ConversationOrchestratorDouble()
    workflow = _commitment_workflow(
        repository,
        recent_context=recent_context,
        buffer=buffer,
    )

    assert await workflow.recover_fulfillment(_FULFILLMENT_ID) is True

    assert [message.is_bot for message in recent_context.messages] == [True]
    assert recent_context.operations == [(_FULFILLMENT_ID, None)]
    assert buffer.appends == [
        {
            "group_id": "group-1",
            "fulfillment_id": _FULFILLMENT_ID,
            "body": "回复正文",
            "timestamp": 2.0,
            "role_name": "小鞠",
            "references": ("message-1",),
        }
    ]
    assert repository.parents[_FULFILLMENT_ID]["completed"] is True


async def test_legacy_history_payload_without_target_hint_still_merges() -> None:
    """An upgraded row missing the optional field appends without references."""
    repository = _CommitmentRepository()
    repository.seed(
        _FULFILLMENT_ID,
        history_payload={
            "group_id": "group-1",
            "bot_nickname": "小鞠",
            "reply_content": "回复正文",
            "reply_timestamp": 2.0,
        },
    )
    recent_context = _RecentContext()
    buffer = ConversationOrchestratorDouble()
    workflow = _commitment_workflow(
        repository,
        recent_context=recent_context,
        buffer=buffer,
    )

    assert await workflow.recover_fulfillment(_FULFILLMENT_ID) is True

    assert buffer.appends[0]["references"] == ()
    assert len(recent_context.messages) == 1


async def test_buffer_failure_retries_and_backfills_without_duplicating_the_context() -> (
    None
):
    """Redis failure keeps the obligation; the retry backfills exactly once."""
    repository = _CommitmentRepository()
    repository.seed(_FULFILLMENT_ID)
    recent_context = _RecentContext()
    buffer = ConversationOrchestratorDouble()
    buffer.error = RedisError("Redis 暂不可用")
    workflow = _commitment_workflow(
        repository,
        recent_context=recent_context,
        buffer=buffer,
    )

    assert await workflow.recover_fulfillment(_FULFILLMENT_ID) is False

    child = repository.snapshot(_FULFILLMENT_ID, "assistant_reply_history")
    assert child.state == "RETRY_WAIT"
    assert child.attempt_count == 1
    assert child.last_error_code == "redis_unavailable"
    assert len(recent_context.messages) == 1, "首次近期上下文写入已成功"
    assert buffer.appends, "缓冲写入已尝试"

    buffer.error = None
    repository.make_retries_due(_FULFILLMENT_ID)

    assert await workflow.recover_fulfillment(_FULFILLMENT_ID) is True

    assert len(recent_context.messages) == 1, "重试必须幂等跳过近期上下文"
    assert len(buffer.appends) == 2
    assert repository.snapshot(
        _FULFILLMENT_ID, "assistant_reply_history"
    ).state == "COMPLETED"
    assert repository.parents[_FULFILLMENT_ID]["completed"] is True


async def test_favorability_sibling_completes_before_the_buffer_fails() -> None:
    """A buffer failure never re-runs the already completed sibling effects."""
    repository = _CommitmentRepository()
    repository.seed(_FULFILLMENT_ID, include_proactive=True)
    recent_context = _RecentContext()
    buffer = ConversationOrchestratorDouble()
    buffer.error = RedisError("Redis 暂不可用")
    workflow = _commitment_workflow(
        repository,
        recent_context=recent_context,
        buffer=buffer,
    )

    assert await workflow.recover_fulfillment(_FULFILLMENT_ID) is False

    assert (
        repository.snapshot(_FULFILLMENT_ID, "favorability_adjustment").state
        == "COMPLETED"
    )
    assert repository.parents[_FULFILLMENT_ID]["completed"] is False


async def test_not_delivered_and_pending_confirmation_never_touch_the_buffer() -> (
    None
):
    """Only a confirmed delivery merges the reply into the segment."""
    recent_context = _RecentContext()
    buffer = ConversationOrchestratorDouble()
    workflow = _commitment_workflow(
        repository=_CommitmentRepository(),
        recent_context=recent_context,
        buffer=buffer,
    )
    for delivery_state in ("NOT_DELIVERED", "PENDING_CONFIRMATION", "NOT_STARTED"):
        repository = _CommitmentRepository()
        repository.seed(
            f"{_FULFILLMENT_ID}-{delivery_state}",
            delivery_state=delivery_state,
        )
        workflow.repository = repository

        assert (
            await workflow.recover_fulfillment(
                f"{_FULFILLMENT_ID}-{delivery_state}"
            )
            is False
        )
        assert repository.parents[
            f"{_FULFILLMENT_ID}-{delivery_state}"
        ]["completed"] is False

    assert buffer.appends == []
    assert recent_context.messages == []


async def test_missing_orchestrator_skips_the_buffer_without_losing_the_commitment() -> (
    None
):
    """Isolated recovery without a buffer keeps the recent-context write only."""
    repository = _CommitmentRepository()
    repository.seed(_FULFILLMENT_ID)
    recent_context = _RecentContext()
    workflow = _commitment_workflow(
        repository,
        recent_context=recent_context,
    )

    assert await workflow.recover_fulfillment(_FULFILLMENT_ID) is True

    assert len(recent_context.messages) == 1
    assert repository.parents[_FULFILLMENT_ID]["completed"] is True


async def test_unready_runtime_seam_retries_instead_of_completing_the_commitment() -> (
    None
):
    """配置了运行时接缝但暂时拿不到编排器：承诺必须重试而不是假完成。"""
    repository = _CommitmentRepository()
    repository.seed(_FULFILLMENT_ID)
    recent_context = _RecentContext()
    buffer = ConversationOrchestratorDouble()
    available: list[Any] = [None]
    workflow = _commitment_workflow(
        repository,
        recent_context=recent_context,
        getter=lambda: available[0],
    )

    assert await workflow.recover_fulfillment(_FULFILLMENT_ID) is False

    child = repository.snapshot(_FULFILLMENT_ID, "assistant_reply_history")
    assert child.state == "RETRY_WAIT"
    assert child.attempt_count == 1
    assert child.last_error_code == "conversation_buffer_unavailable"
    assert repository.parents[_FULFILLMENT_ID]["completed"] is False
    assert len(recent_context.messages) == 1, "近期上下文写入仍按既有幂等语义完成"

    available[0] = buffer
    repository.make_retries_due(_FULFILLMENT_ID)

    assert await workflow.recover_fulfillment(_FULFILLMENT_ID) is True

    assert len(recent_context.messages) == 1, "重试必须幂等跳过近期上下文"
    assert [item["fulfillment_id"] for item in buffer.appends] == [_FULFILLMENT_ID]
    assert repository.snapshot(
        _FULFILLMENT_ID, "assistant_reply_history"
    ).state == "COMPLETED"
    assert repository.parents[_FULFILLMENT_ID]["completed"] is True


# ---------------------------------------------------------------------------
# 4. 生成边界与 debug 干跑
# ---------------------------------------------------------------------------


def test_final_response_accepts_content_only_and_never_takes_model_fingerprint() -> (
    None
):
    from komari_bot.plugins.komari_chat.services.chat_candidate import ChatCandidate

    candidate = ChatCandidate(max_favorability_delta=3)
    assert not candidate.submit_final_response({}).accepted
    assert not candidate.submit_final_response({"content": "   "}).accepted
    assert not candidate.submit_final_response({
        "content": "你好", "hindsight_target_fingerprint": "f" * 64,
    }).accepted
    assert not candidate.submit_final_response({
        "content": "你好", "interaction_history": {"event": "发言"},
    }).accepted
    assert candidate.submit_final_response({"content": "  你好  "}).accepted
    receipt = candidate.submit_favorability({"delta": 0, "reason": "无变化"})
    assert receipt.result == {
        "content": "你好", "favorability_delta": 0, "favorability_reason": "无变化",
    }
    assert receipt.result is not None
    assert "hindsight_target_fingerprint" not in receipt.result


async def test_generation_core_keeps_the_recall_session_open_for_the_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Generation still runs inside one task session; nothing is annotated."""
    handler_module = import_module(
        "komari_bot.plugins.komari_chat.handlers.message_handler"
    )
    memory = FakeHindsightMemory()
    handler = handler_module.MessageHandler.__new__(handler_module.MessageHandler)
    handler.hindsight_memory = memory

    async def _generated(_self: object, **_kwargs: object) -> object:
        return _reply_result(content="收到啦")

    monkeypatch.setattr(
        handler_module.MessageHandler,
        "_generate_reply_with_session",
        _generated,
    )
    monkeypatch.setattr(
        handler_module,
        "effect_business_admitted",
        lambda **_kwargs: True,
    )

    result = await handler._generate_reply_core(
        message=MessageSchema(
            user_id="user-1",
            user_nickname="测试",
            group_id="group-1",
            content="你好",
            timestamp=1.0,
            message_id="message-1",
        ),
        recent_messages=[],
        image_urls=None,
        reply_context=None,
        reply_context_requested=False,
        reply_context_refetched=False,
        request_trace_id="chat-message-1",
    )

    assert result.content == "收到啦"
    assert not hasattr(result, "hindsight_target_fingerprint")
    assert memory.sessions, "生成必须在可用召回会话内执行"


def _handler_config() -> SimpleNamespace:
    return SimpleNamespace(
        proactive_enabled=False,
        context_messages_limit=10,
        context_max_utf8_bytes=24_000,
        context_max_estimated_tokens=6_000,
        bot_nickname="小鞠",
        face_reaction_enabled=False,
        face_reaction_id="76",
        image_understanding_mode="native",
        agent_max_rounds=10,
        agent_max_tool_calls_per_round=4,
        agent_max_total_tool_calls=20,
        agent_tool_call_mode="required",
        vision_image_download_max_count=4,
        vision_image_download_max_bytes=8 * 1024 * 1024,
        vision_image_download_total_max_bytes=20 * 1024 * 1024,
        vision_image_download_max_pixels=40_000_000,
        vision_image_download_concurrency=2,
        vision_image_download_connect_timeout_seconds=5.0,
        vision_image_download_read_timeout_seconds=30.0,
        vision_image_download_total_timeout_seconds=45.0,
    )


class _EmptyRedis:
    async def get_buffer(self, _group_id: str, limit: int = 100) -> list[object]:
        del limit
        return []


def _attempt_handler(
    monkeypatch: pytest.MonkeyPatch,
    handler_module: Any,
    *,
    generated: Any,
) -> Any:
    handler = handler_module.MessageHandler.__new__(handler_module.MessageHandler)
    handler.redis = _EmptyRedis()
    handler.hindsight_memory = FakeHindsightMemory()
    handler.proactive_reservation = SimpleNamespace()

    async def _generate(_self: object, **_kwargs: object) -> object:
        return generated

    monkeypatch.setattr(
        handler_module.MessageHandler,
        "_generate_reply_core",
        _generate,
    )
    monkeypatch.setattr(handler_module, "get_config", _handler_config)
    monkeypatch.setattr(
        handler_module,
        "get_context_config",
        lambda: SimpleNamespace(bot_nickname="小鞠"),
    )
    return handler


async def _attempt(handler: Any) -> Any:
    return await handler._attempt_reply(
        bot_self_id="bot-1",
        adapter_name="onebot.v11",
        message=MessageSchema(
            user_id="user-1",
            user_nickname="测试",
            group_id="group-1",
            content="你好",
            timestamp=1.0,
            message_id="message-1",
        ),
        reply_to_message_id="message-1",
        image_urls=None,
        reply_context=None,
        reply_context_requested=False,
        reply_context_refetched=False,
        force_reply=True,
        reason="platform_summon",
        recall_session=fake_recall_session(handler.hindsight_memory),
        store_current=False,
    )


async def test_attempt_reply_builds_the_pending_reply_without_a_target_fingerprint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A generated reply becomes pending without any remote memory target."""
    handler_module = import_module(
        "komari_bot.plugins.komari_chat.handlers.message_handler"
    )
    handler = _attempt_handler(
        monkeypatch,
        handler_module,
        generated=_reply_result(content="回复正文"),
    )

    pending, _stored, failure = await _attempt(handler)

    assert failure is None
    assert pending is not None
    assert not hasattr(pending, "hindsight_target_fingerprint")
    assert pending.reply_to_message_id == "message-1"


class _ForbiddenFulfillment:
    async def has_fulfillment(self, _fulfillment_id: str) -> bool:
        msg = "debug 干跑不得触达回复履约持久化"
        raise AssertionError(msg)


async def test_debug_reply_runs_recall_only_and_never_retains_or_fulfills(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handler_module = import_module(
        "komari_bot.plugins.komari_chat.handlers.message_handler"
    )
    support = import_module("tests.komari_chat.hindsight_recall_support")
    memory = support.FakeHindsightMemory(response=support.recall_response())

    handler = handler_module.MessageHandler.__new__(handler_module.MessageHandler)
    handler.redis = _EmptyRedis()
    handler.hindsight_memory = memory
    handler.reply_fulfillment = _ForbiddenFulfillment()

    class _ChatService:
        async def generate(self, **_kwargs: object) -> object:
            return _reply_result(content="调试回复", favorability_delta=0)

    handler.dsh_chat = _ChatService()
    monkeypatch.setattr(handler_module, "get_config", _handler_config)
    monkeypatch.setattr(
        handler_module,
        "get_context_config",
        lambda: SimpleNamespace(bot_nickname="小鞠"),
    )

    result = await handler.generate_debug_reply(
        group_id="group-1",
        user_id="user-1",
        user_nickname="测试",
        content="你好",
    )

    assert result.reply == "调试回复"
    assert all(not session.retain_calls for session in memory.sessions)
    assert not hasattr(result, "interaction_history")
