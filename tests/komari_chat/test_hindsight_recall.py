"""TSK-193 automatic and model-tool Hindsight recall at production seams."""

from __future__ import annotations

from importlib import import_module
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, ClassVar

import pytest

from komari_bot.decision.jev import DecisionResult
from komari_bot.plugins.komari_memory.services.hindsight_service import (
    HindsightUnavailableError,
)
from tests.komari_chat.handler_test_support import (
    build_handler,
    scripted_dispatch,
)
from tests.komari_chat.hindsight_recall_support import FakeHindsightMemory

if TYPE_CHECKING:
    from komari_bot.context.redis_store import MessageSchema

pytestmark = pytest.mark.asyncio

message_handler_module = __import__(
    "komari_bot.plugins.komari_chat.handlers.message_handler",
    fromlist=["MessageHandler"],
)
MessageHandler = message_handler_module.MessageHandler


def _config(**overrides: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "proactive_enabled": False,
        "context_messages_limit": 10,
        "context_max_utf8_bytes": 24_000,
        "context_max_estimated_tokens": 6_000,
        "summary_max_buffer_size": 500,
        "memory_search_limit": 3,
        "bot_nickname": "小鞠",
        "error_notify_enabled": False,
        "chat_enabled": True,
        "face_reaction_enabled": False,
        "face_reaction_id": None,
        "agent_max_rounds": 10,
        "agent_max_tool_calls_per_round": 4,
        "agent_max_total_tool_calls": 20,
        "agent_tool_call_mode": "required",
        "image_understanding_mode": "native",
        "llm_model_chat": "chat-model",
        "llm_temperature_chat": 0.7,
        "llm_max_tokens_chat": 1024,
        "llm_thinking_mode_chat": False,
        "llm_reasoning_effort_chat": "",
        "llm_request_api_chat": "chat_completions",
        "llm_stream_enabled_chat": False,
        "knowledge_enabled": False,
        "vision_image_download_max_count": 4,
        "vision_image_download_max_bytes": 8 * 1024 * 1024,
        "vision_image_download_total_max_bytes": 20 * 1024 * 1024,
        "vision_image_download_max_pixels": 40_000_000,
        "vision_image_download_concurrency": 2,
        "vision_image_download_connect_timeout_seconds": 5.0,
        "vision_image_download_read_timeout_seconds": 30.0,
        "vision_image_download_total_timeout_seconds": 45.0,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _message(content: str = "你好") -> Any:
    from komari_bot.context.redis_store import MessageSchema

    return MessageSchema(
        user_id="user-1",
        user_nickname="阿虚",
        group_id="group-1",
        content=content,
        timestamp=1.0,
        message_id="msg-1",
    )


class _FakeDshGeneration:
    """Trusted DSH seam double for handler-level session ownership tests."""

    def __init__(self, calls: list[dict[str, Any]]) -> None:
        self.calls = calls
        self.error: BaseException | None = None
        self.result = import_module(
            "komari_bot.plugins.komari_chat.services.chat_result"
        ).ReplyResult(
            content="回复",
            favorability_delta=0,
            favorability_reason="无变化",
        )

    async def generate(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return self.result


class _Redis:
    def __init__(self) -> None:
        self.redis = object()
        self.buffer: list[MessageSchema] = []
        self.pushed: list[MessageSchema] = []

    async def get_buffer(
        self, group_id: str, limit: int = 100
    ) -> list[MessageSchema]:
        del group_id, limit
        return list(self.buffer)

    async def push_message(self, group_id: str, message: MessageSchema) -> None:
        del group_id
        self.pushed.append(message)


def _handler(
    memory: FakeHindsightMemory,
    *,
    dsh_chat: Any | None = None,
) -> Any:
    return build_handler(
        redis=_Redis(),
        hindsight_memory=memory,
        dsh_chat=dsh_chat,
    )


def _wire_core(
    monkeypatch: pytest.MonkeyPatch,
    *,
    generate_calls: list[dict[str, Any]],
) -> _FakeDshGeneration:
    service = _FakeDshGeneration(generate_calls)
    monkeypatch.setattr(message_handler_module, "get_config", lambda: _config())
    monkeypatch.setattr(message_handler_module, "get_context_config", lambda: _config())

    async def _not_superuser(_bot: object, _event: object) -> bool:
        return False

    monkeypatch.setattr(message_handler_module, "SUPERUSER", _not_superuser)
    return service


async def _run_core(handler: Any, message: Any | None = None) -> Any:
    return await handler._generate_reply_core(
        message=message or _message(),
        recent_messages=[],
        image_urls=None,
        reply_context=None,
        reply_context_requested=False,
        reply_context_refetched=False,
        request_trace_id="trace-1",
    )


async def test_generation_uses_the_supplied_agent_session_and_returns_host_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    memory = FakeHindsightMemory()
    generate_calls: list[dict[str, Any]] = []
    service = _wire_core(monkeypatch, generate_calls=generate_calls)
    handler = _handler(memory, dsh_chat=service)

    result = await _run_core(handler)

    assert result.content == "回复"
    assert service.calls == generate_calls
    assert len(generate_calls) == 1
    assert generate_calls[0]["recall_session"] is memory.sessions[0]
    assert memory.sessions[0].closed is True


@pytest.mark.parametrize(
    ("open_error", "expected"),
    [
        ("configuration_incomplete", "configuration_incomplete"),
        ("recovery_cooldown", "recovery_cooldown"),
    ],
)
async def test_unavailable_session_stops_before_generation(
    monkeypatch: pytest.MonkeyPatch,
    open_error: str,
    expected: str,
) -> None:
    memory = FakeHindsightMemory(open_error=HindsightUnavailableError(open_error))
    generate_calls: list[dict[str, Any]] = []
    service = _wire_core(monkeypatch, generate_calls=generate_calls)
    handler = _handler(memory, dsh_chat=service)

    with pytest.raises(HindsightUnavailableError) as captured:
        await _run_core(handler)

    assert captured.value.reason_code == expected
    assert generate_calls == []


@pytest.mark.parametrize("recall_error", ["recall_failed", "request_timeout"])
async def test_service_recall_failure_is_terminal_before_host_generation(
    monkeypatch: pytest.MonkeyPatch,
    recall_error: str,
) -> None:
    memory = FakeHindsightMemory()
    generate_calls: list[dict[str, Any]] = []
    service = _wire_core(monkeypatch, generate_calls=generate_calls)
    handler = _handler(memory, dsh_chat=service)
    service.error = HindsightUnavailableError(recall_error)

    with pytest.raises(HindsightUnavailableError) as captured:
        await _run_core(handler)

    assert captured.value.reason_code == recall_error
    assert len(generate_calls) == 1
    assert memory.sessions[0].closed is True


class _Event:
    user_id = 10000
    group_id = 123
    message_id = 99999
    self_id = 12345
    to_me = False
    reply = None
    message: ClassVar[list[object]] = []
    sender = SimpleNamespace(user_id=10000, nickname="测试用户", card="")

    def get_plaintext(self) -> str:
        return "你好"


class _Bot:
    self_id = "bot-1"
    type = "OneBot V11"


async def test_process_message_reports_dsh_generation_failure_as_generation_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    memory = FakeHindsightMemory()
    generate_calls: list[dict[str, Any]] = []
    service = _wire_core(monkeypatch, generate_calls=generate_calls)
    service.error = HindsightUnavailableError("bank_identity_mismatch")
    result = DecisionResult(
        decision_id="decision-1",
        status="success",
        reason_code="classified",
        route="chat",
        force_reply=True,
        effective_reply="required",
        retain_recent=False,
        memory_candidate=False,
    )
    dispatch, engine = scripted_dispatch(
        result=result,
        group_id="123",
        message_id="99999",
        user_id="10000",
        text="你好",
    )
    handler = build_handler(
        redis=_Redis(),
        hindsight_memory=memory,
        decision_engine=engine,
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

    pending = await handler.process_message(
        _Bot(),  # type: ignore[arg-type]
        _Event(),  # type: ignore[arg-type]
        decision_dispatch=dispatch,
        reply_allowed=True,
    )

    assert pending is None
    assert len(reported) == 1
    failure = reported[0]
    assert failure.stage == "generate"
    assert failure.error_type == "HindsightUnavailableError"
    assert "bank_identity_mismatch" in (failure.summary or "")
    assert "secret" not in (failure.summary or "").lower()
    assert len(generate_calls) == 1


async def test_session_opens_before_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[str] = []
    memory = FakeHindsightMemory()
    original_open_session = memory.open_session

    def _open_session() -> Any:
        order.append("open")
        return original_open_session()

    memory.open_session = _open_session  # type: ignore[method-assign]
    generate_calls: list[dict[str, Any]] = []
    service = _wire_core(monkeypatch, generate_calls=generate_calls)
    handler = _handler(memory, dsh_chat=service)
    original_generate = service.generate

    async def _generate(**kwargs: Any) -> Any:
        order.append("generate")
        return await original_generate(**kwargs)

    service.generate = _generate  # type: ignore[method-assign]

    await _run_core(handler)
    assert order == ["open", "generate"]


async def test_admission_denied_before_session_and_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    memory = FakeHindsightMemory()
    generate_calls: list[dict[str, Any]] = []
    service = _wire_core(monkeypatch, generate_calls=generate_calls)
    handler = _handler(memory, dsh_chat=service)
    monkeypatch.setattr(
        message_handler_module, "effect_business_admitted", lambda **_kw: False
    )

    result = await _run_core(handler)
    assert result.content == ""
    assert memory.open_calls == 0
    assert generate_calls == []
