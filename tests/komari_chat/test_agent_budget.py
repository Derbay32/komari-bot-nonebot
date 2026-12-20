"""回复 Agent 预算与普通/debug 入口的 DSH 交接契约。"""

from __future__ import annotations

import asyncio
from importlib import import_module
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, ClassVar, cast

import pytest
from nonebot.adapters.onebot.v11 import Message

from komari_bot.agent import AgentHost, AgentTaskResult
from komari_bot.decision.jev import DecisionResult
from komari_bot.plugins.komari_chat.config_schema import KomariChatConfigSchema
from komari_bot.plugins.komari_chat.services.chat_result import ReplyResult
from komari_bot.plugins.komari_context import KomariContextConfigSchema
from tests.komari_chat.handler_test_support import (
    build_handler,
    scripted_dispatch,
)
from tests.komari_chat.hindsight_recall_support import FakeHindsightMemory

if TYPE_CHECKING:
    from komari_bot.context.redis_store import MessageSchema

message_handler_module = import_module("komari_bot.plugins.komari_chat.handlers.message_handler")


def _build_chat_config_stub(**overrides: Any) -> SimpleNamespace:
    values = KomariChatConfigSchema(**overrides).model_dump()
    values.update(bot_nickname="小鞠", error_notify_enabled=False)
    return SimpleNamespace(**values)

class _FakeDshChat:
    """Trusted generation boundary double for budget hand-off assertions."""

    def __init__(self, content: str = "预算测试回复") -> None:
        self.content = content
        self.calls: list[dict[str, object]] = []
        self.error: BaseException | None = None

    async def generate(self, **kwargs: object) -> ReplyResult:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return ReplyResult(
            content=self.content,
            favorability_delta=0,
            favorability_reason="预算测试",
        )


def _wire_config(
    monkeypatch: pytest.MonkeyPatch,
    config: SimpleNamespace,
) -> None:
    async def _not_superuser(_bot: object, _event: object) -> bool:
        return False

    monkeypatch.setattr(message_handler_module, "get_config", lambda: config)
    monkeypatch.setattr(message_handler_module, "get_context_config", lambda: config)
    monkeypatch.setattr(message_handler_module, "SUPERUSER", _not_superuser)


class _FakeRedis:
    def __init__(self) -> None:
        self.redis = object()
        self.pushed: list[MessageSchema] = []

    async def get_buffer(self, group_id: str, limit: int = 100) -> list[MessageSchema]:
        del group_id, limit
        return []

    async def push_message(self, group_id: str, message: MessageSchema) -> None:
        del group_id
        self.pushed.append(message)


class _Event:
    user_id = "user-1"
    group_id = 100
    message_id = "msg-1"
    self_id = 12345
    to_me = False
    reply = None
    message: ClassVar[Any] = Message("测试预算")
    sender = SimpleNamespace(user_id="user-1", nickname="测试用户", card="")

    def get_plaintext(self) -> str:
        return "测试预算"


class _Bot:
    self_id = "bot-1"
    type = "OneBot V11"


def _chat_result() -> DecisionResult:
    return DecisionResult(
        decision_id="decision-budget",
        status="success",
        reason_code="classified",
        route="chat",
        force_reply=True,
        effective_reply="required",
        retain_recent=True,
        memory_candidate=True,
    )


def _dispatch() -> Any:
    dispatch, engine = scripted_dispatch(
        result=_chat_result(),
        group_id="100",
        message_id="msg-1",
        user_id="user-1",
        text="测试预算",
        account_id="bot-1",
    )
    return SimpleNamespace(dispatch=dispatch, engine=engine)


async def _process(handler: Any, dispatch: Any) -> Any:
    return await handler.process_message(
        _Bot(),  # type: ignore[arg-type]
        _Event(),  # type: ignore[arg-type]
        decision_dispatch=dispatch,
        reply_allowed=True,
    )


def test_normal_entry_passes_frozen_config_to_shared_dsh_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _build_chat_config_stub(agent_max_rounds=2, agent_max_total_tool_calls=8)
    _wire_config(monkeypatch, config)
    service = _FakeDshChat()
    wired = _dispatch()
    handler = build_handler(
        redis=_FakeRedis(),
        hindsight_memory=FakeHindsightMemory(),
        decision_engine=wired.engine,
        dsh_chat=service,
    )

    pending = asyncio.run(_process(handler, wired.dispatch))

    assert pending is not None
    assert pending.reply == "预算测试回复"
    assert len(service.calls) == 1
    assert service.calls[0]["config"] is config
    assert service.calls[0]["request_trace_id"] == "chat-msg-1"


def test_debug_entry_passes_frozen_config_to_shared_dsh_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _build_chat_config_stub(agent_max_rounds=2, agent_max_total_tool_calls=8)
    _wire_config(monkeypatch, config)
    service = _FakeDshChat()
    handler = build_handler(
        redis=_FakeRedis(),
        hindsight_memory=FakeHindsightMemory(),
        dsh_chat=service,
    )

    result = asyncio.run(
        handler.generate_debug_reply(
            group_id="group-1",
            user_id="user-1",
            user_nickname="测试用户",
            content="测试预算",
            request_trace_id="debug-budget-1",
        )
    )

    assert result.reply == "预算测试回复"
    assert len(service.calls) == 1
    assert service.calls[0]["config"] is config
    assert service.calls[0]["request_trace_id"] == "debug-budget-1"


def test_chat_task_budget_freezes_values_before_rounds() -> None:
    service_module = import_module(
        "komari_bot.plugins.komari_chat.services.dsh_chat_service"
    )
    config = _build_chat_config_stub(
        agent_max_rounds=8,
        agent_max_tool_calls_per_round=6,
        agent_max_total_tool_calls=30,
    )
    frozen = service_module.ChatTaskBudget.from_config(config)
    config.agent_max_rounds = 2
    config.agent_max_tool_calls_per_round = 1
    config.agent_max_total_tool_calls = 2

    assert frozen.to_agent_budget().to_protocol() == {
        "max_rounds": 8,
        "max_tool_calls_per_round": 6,
        "max_total_tool_calls": 30,
    }


def test_chat_task_budget_rejects_non_integer_or_nonpositive_values() -> None:
    service_module = import_module(
        "komari_bot.plugins.komari_chat.services.dsh_chat_service"
    )
    for values in (
        (0, 1, 2),
        (True, 1, 2),
        (2, 1.5, 2),
        (2, 1, 1_001),
    ):
        config = SimpleNamespace(
            agent_max_rounds=values[0],
            agent_max_tool_calls_per_round=values[1],
            agent_max_total_tool_calls=values[2],
        )
        with pytest.raises(service_module.ChatTaskBudgetError):
            service_module.ChatTaskBudget.from_config(config)


@pytest.mark.parametrize("entry", ["normal", "debug"])
def test_normal_and_debug_entries_share_one_chat_generation_service(
    monkeypatch: pytest.MonkeyPatch,
    entry: str,
) -> None:
    config = _build_chat_config_stub()
    _wire_config(monkeypatch, config)
    service = _FakeDshChat()
    wired = _dispatch()
    handler = build_handler(
        redis=_FakeRedis(),
        hindsight_memory=FakeHindsightMemory(),
        decision_engine=wired.engine,
        dsh_chat=service,
    )
    if entry == "debug":
        result = asyncio.run(
            handler.generate_debug_reply(
                group_id="group-1",
                user_id="user-1",
                user_nickname="测试用户",
                content="测试共享入口",
            )
        )
        assert result.reply == "预算测试回复"
    else:
        pending = asyncio.run(_process(handler, wired.dispatch))
        assert pending is not None
    assert len(service.calls) == 1


def test_handler_reports_dsh_task_failure_as_reply_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _build_chat_config_stub()
    _wire_config(monkeypatch, config)
    service = _FakeDshChat()
    service.error = RuntimeError("callback_failed")
    wired = _dispatch()
    handler = build_handler(
        redis=_FakeRedis(),
        hindsight_memory=FakeHindsightMemory(),
        decision_engine=wired.engine,
        dsh_chat=service,
    )
    reported: list[Any] = []

    async def _record_failure(
        *,
        bot: object,
        event: object,
        failure: object,
        reason: object,
    ) -> None:
        del bot, event, reason
        reported.append(failure)

    monkeypatch.setattr(handler, "report_reply_failure", _record_failure)

    pending = asyncio.run(_process(handler, wired.dispatch))

    assert pending is None
    assert len(reported) == 1
    failure = reported[0]
    assert failure.stage == "generate"
    assert failure.error_type == "RuntimeError"
    assert "callback_failed" in (failure.summary or "")


@pytest.mark.parametrize("entry", ["normal", "debug"])
def test_real_chat_and_context_configs_pass_bot_nickname_without_budget_error(
    monkeypatch: pytest.MonkeyPatch,
    entry: str,
) -> None:
    service_module = import_module(
        "komari_bot.plugins.komari_chat.services.dsh_chat_service"
    )
    chat_config = KomariChatConfigSchema()
    context_config = KomariContextConfigSchema(bot_nickname="小鞠测试")

    class _RealServiceHost:
        def __init__(self) -> None:
            self.requests: list[Any] = []

        async def execute(
            self, request: Any, callbacks: dict[str, Any]
        ) -> AgentTaskResult:
            self.requests.append(request)
            await callbacks["chat.submit_final_response"](
                SimpleNamespace(
                    name="chat.submit_final_response",
                    data={"content": "真实配置回复"},
                )
            )
            await callbacks["chat.submit_favorability"](
                SimpleNamespace(
                    name="chat.submit_favorability",
                    data={"delta": 0, "reason": "正常"},
                )
            )
            return AgentTaskResult(
                task_id=request.task_id,
                kind=request.kind,
                result={
                    "content": "真实配置回复",
                    "favorability_delta": 0,
                    "favorability_reason": "正常",
                },
            )

    async def _empty_knowledge(**_kwargs: object) -> list[object]:
        return []

    async def _empty_uid(_uid: str) -> list[object]:
        return []

    async def _favorability(_uid: str) -> object:
        return SimpleNamespace(
            user_id="user-1",
            favorability=10,
            stage_index=1,
            stage_name="熟悉",
            stage_prompt="关系逐渐熟悉。",
        )

    host = _RealServiceHost()
    real_service = service_module.DshChatService(
        host_getter=lambda: cast("AgentHost", host),
        knowledge_search=_empty_knowledge,
        uid_search=_empty_uid,
        favorability_getter=_favorability,
        group_bindings_getter=lambda _group_id: {},
        search_available_getter=lambda: False,
        fetch_available_getter=lambda: False,
    )
    wired = _dispatch()
    handler = build_handler(
        redis=_FakeRedis(),
        hindsight_memory=FakeHindsightMemory(),
        decision_engine=wired.engine,
        dsh_chat=real_service,
    )
    monkeypatch.setattr(message_handler_module, "get_config", lambda: chat_config)
    monkeypatch.setattr(
        message_handler_module, "get_context_config", lambda: context_config
    )

    async def _not_superuser(_bot: object, _event: object) -> bool:
        return False

    monkeypatch.setattr(message_handler_module, "SUPERUSER", _not_superuser)
    monkeypatch.setattr(
        service_module,
        "_user_data_config",
        lambda: SimpleNamespace(max_favorability_delta_per_reply=5),
    )

    if entry == "debug":
        result = asyncio.run(
            handler.generate_debug_reply(
                group_id="group-1",
                user_id="user-1",
                user_nickname="测试用户",
                content="测试真实配置",
                request_trace_id="debug-real-config-1",
            )
        )
        assert result.reply == "真实配置回复"
    else:
        pending = asyncio.run(_process(handler, wired.dispatch))
        assert pending is not None
        assert pending.reply == "真实配置回复"
        assert pending.bot_nickname == "小鞠测试"

    assert len(host.requests) == 1
    assert host.requests[0].task_data["facts"]["bot_nickname"] == "小鞠测试"
