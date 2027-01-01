"""`.debug reply` 与聊天插件顶层调试入口的接缝验收（TSK-265）。

覆盖三件事：

1. 调试命令只把原始入站群消息交给聊天插件顶层入口，不再自行解析图片或
   构造引用上下文（ADR-0006 顶层暴露面）。
2. 引用消息无正文、或列表段图片缺内联地址时，`.debug reply` 与正式回复走
   同一份判定并触发平台 ``get_msg`` 补取，补取结果进入生成输入。
3. 群准入受限时 `.debug reply` 完全静默：零群回执、零私聊报告、零公开摘要
   （ADR-0012）。
"""

from __future__ import annotations

import sys
from importlib import import_module
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from nonebot.adapters.onebot.v11 import GroupMessageEvent, Message
from nonebot.adapters.onebot.v11.event import Reply, Sender

from komari_bot.plugins.komari_chat.services.chat_result import ReplyResult
from tests.group_admission.chat_admission_support import (
    ScriptedAdjudicate,
    install_scripted_adjudicate,
)
from tests.komari_chat.handler_test_support import NullRecentContext, build_handler
from tests.komari_chat.hindsight_recall_support import FakeHindsightMemory
from tests.komari_chat.hindsight_recall_support import (
    recall_response as _recall_response,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from komari_bot.context.redis_store import MessageSchema

message_handler_module = import_module(
    "komari_bot.plugins.komari_chat.handlers.message_handler"
)

SU_ID = 42
GROUP_ID = 12345
QUOTED_MESSAGE_ID = 456


@pytest.fixture
def debug_commands(app: object) -> Any:
    """加载 komari_debug.commands 模块（NoneBot 已初始化后）。"""
    del app
    module_name = "komari_bot.plugins.komari_debug.commands"
    sys.modules.pop(module_name, None)
    return import_module(module_name)


# ─── doubles ──────────────────────────────────────────────────


class _RecordingBot:
    """记录平台读取与发送的 Bot 替身（不含真实适配器语义）。"""

    def __init__(
        self,
        *,
        quoted_payload: dict[str, object] | None = None,
    ) -> None:
        self.self_id = "669293859"
        self.type = "OneBot V11"
        self.api_calls: list[str] = []
        self.get_msg_calls: list[int] = []
        self._quoted_payload = quoted_payload

    async def call_api(self, api: str, **_kwargs: object) -> dict[str, object]:
        self.api_calls.append(api)
        return {"message_id": 1}

    async def get_msg(self, *, message_id: int) -> dict[str, object]:
        self.get_msg_calls.append(message_id)
        if self._quoted_payload is None:
            message = "no payload configured"
            raise RuntimeError(message)
        return self._quoted_payload


class _RecordingDshChat:
    """捕获聊天生成入参而不运行模型。"""

    def __init__(self, *, content: str = "调试回复") -> None:
        self.content = content
        self.calls: list[dict[str, object]] = []

    async def generate(
        self,
        *,
        message: MessageSchema,
        recent_messages: Sequence[MessageSchema],
        reply_context: object,
        recall_session: object,
        request_trace_id: str,
        config: object,
        bot_nickname: str,
        caller_is_superuser: bool = False,
        image_urls: Sequence[str] | None = None,
    ) -> ReplyResult:
        del recall_session, config, bot_nickname, caller_is_superuser
        self.calls.append(
            {
                "message": message,
                "recent_messages": recent_messages,
                "reply_context": reply_context,
                "request_trace_id": request_trace_id,
                "image_urls": image_urls,
            }
        )
        return ReplyResult(content=self.content)


def _build_group_event(
    *,
    reply_message: object | None = None,
    quoted_message_id: int = QUOTED_MESSAGE_ID,
) -> GroupMessageEvent:
    """构造带可选引用消息的群事件。"""
    reply: Reply | None = None
    if reply_message is not None:
        reply = Reply.model_construct(
            time=1,
            message_type="group",
            message_id=quoted_message_id,
            real_id=quoted_message_id,
            sender=Sender.model_construct(user_id=7, nickname="原发言者", card=""),
            message=reply_message,
        )
    message = Message("看看引用")
    return GroupMessageEvent.model_construct(
        time=1,
        self_id=669293859,
        post_type="message",
        sub_type="normal",
        user_id=SU_ID,
        message_type="group",
        message_id=1,
        group_id=GROUP_ID,
        message=message,
        original_message=message,
        raw_message="看看引用",
        font=14,
        sender=Sender.model_construct(user_id=SU_ID, nickname="tester", card=""),
        to_me=True,
        reply=reply,
    )


def _patch_chat_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """聊天侧配置接缝使用最小 duck-typed 快照。"""
    stub = SimpleNamespace(
        bot_nickname="小鞠",
        context_messages_limit=10,
        context_max_utf8_bytes=24_000,
        context_max_estimated_tokens=6_000,
    )
    monkeypatch.setattr(message_handler_module, "get_config", lambda: stub)
    monkeypatch.setattr(message_handler_module, "get_context_config", lambda: stub)


def _build_chat_handler(
    *,
    dsh_chat: _RecordingDshChat,
) -> Any:
    return build_handler(
        redis=NullRecentContext(),
        hindsight_memory=FakeHindsightMemory(response=_recall_response()),
        dsh_chat=dsh_chat,
    )


def _install_real_chat_entry(
    monkeypatch: pytest.MonkeyPatch,
    debug_commands: Any,
    handler: Any,
) -> None:
    """把调试命令的聊天入口换成真实 handler 的薄桥接。

    桥接显式声明调试命令必须提供的参数集合，因此同时锁定了
    「只传原始事件、不传预解析图片/引用」的调用契约。
    """

    async def _entry(
        *,
        bot: _RecordingBot,
        event: GroupMessageEvent,
        group_id: str,
        user_id: str,
        user_nickname: str,
        content: str,
        caller_is_superuser: bool,
        request_trace_id: str,
    ) -> object:
        return await handler.generate_debug_reply(
            group_id=group_id,
            user_id=user_id,
            user_nickname=user_nickname,
            content=content,
            _bot=bot,
            event=event,
            caller_is_superuser=caller_is_superuser,
            request_trace_id=request_trace_id,
        )

    monkeypatch.setattr(debug_commands, "generate_debug_reply", _entry)


async def _allow_superuser(_bot: object, _event: object) -> bool:
    return True


def _quoted_text_payload() -> dict[str, object]:
    return {
        "time": 1,
        "message_type": "group",
        "message_id": QUOTED_MESSAGE_ID,
        "real_id": QUOTED_MESSAGE_ID,
        "sender": {"user_id": 7, "nickname": "原发言者"},
        "message": [{"type": "text", "data": {"text": "补取出来的正文"}}],
    }


def _quoted_image_payload() -> dict[str, object]:
    return {
        "time": 1,
        "message_type": "group",
        "message_id": QUOTED_MESSAGE_ID,
        "real_id": QUOTED_MESSAGE_ID,
        "sender": {"user_id": 7, "nickname": "原发言者"},
        "message": [
            {
                "type": "image",
                "data": {"url": "https://example.com/backfilled.png"},
            }
        ],
    }


# ─── 顶层接缝：只交原始事件 ────────────────────────────────────


@pytest.mark.asyncio
async def test_reply_hands_raw_group_event_to_chat_entry(
    debug_commands: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """.debug reply 只把原始群事件交给聊天顶层入口。"""
    captured: dict[str, object] = {}

    async def _entry(**kwargs: object) -> SimpleNamespace:
        captured.update(kwargs)
        return SimpleNamespace(
            reply="调试回复",
            reply_to_message_id=None,
            favorability_delta=None,
            favorability_reason=None,
            request_id=kwargs["request_trace_id"],
            image_failure_summary=None,
            admission_denied=False,
        )

    async def _noop_report(**_kwargs: object) -> None:
        return None

    monkeypatch.setattr(debug_commands, "SUPERUSER", _allow_superuser)
    monkeypatch.setattr(debug_commands, "generate_debug_reply", _entry)
    monkeypatch.setattr(debug_commands, "_deliver_debug_report", _noop_report)

    bot = _RecordingBot()
    event = _build_group_event(
        reply_message=[{"type": "text", "data": {"text": "原消息"}}]
    )
    await debug_commands.handle_debug_reply(cast("Any", bot), event, "看看引用")

    assert set(captured) == {
        "bot",
        "event",
        "group_id",
        "user_id",
        "user_nickname",
        "content",
        "caller_is_superuser",
        "request_trace_id",
    }
    assert captured["event"] is event
    assert captured["bot"] is bot
    assert captured["content"] == "看看引用"
    assert captured["caller_is_superuser"] is True


# ─── 引用补取：与正式回复同一份判定 ────────────────────────────


@pytest.mark.asyncio
async def test_reply_backfills_empty_text_quote_through_chat_entry(
    debug_commands: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """引用消息无正文时 .debug reply 触发 get_msg 补取并入生成输入。"""
    _patch_chat_config(monkeypatch)
    dsh_chat = _RecordingDshChat(content="补取后回复")
    handler = _build_chat_handler(dsh_chat=dsh_chat)
    _install_real_chat_entry(monkeypatch, debug_commands, handler)
    monkeypatch.setattr(debug_commands, "SUPERUSER", _allow_superuser)

    bot = _RecordingBot(quoted_payload=_quoted_text_payload())
    await debug_commands.handle_debug_reply(
        cast("Any", bot),
        _build_group_event(reply_message=[]),
        "看看引用",
    )

    assert bot.get_msg_calls == [QUOTED_MESSAGE_ID]
    assert len(dsh_chat.calls) == 1
    refetched = dsh_chat.calls[0]["reply_context"]
    assert refetched is not None
    assert refetched.text == "补取出来的正文"  # type: ignore[union-attr]
    assert "send_private_forward_msg" in bot.api_calls
    assert "send_group_msg" in bot.api_calls


@pytest.mark.asyncio
async def test_reply_backfills_quoted_image_without_inline_url(
    debug_commands: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """列表段图片缺内联地址时 .debug reply 触发 get_msg 补取图片。"""
    _patch_chat_config(monkeypatch)
    dsh_chat = _RecordingDshChat(content="已读取补取图片")
    handler = _build_chat_handler(dsh_chat=dsh_chat)
    _install_real_chat_entry(monkeypatch, debug_commands, handler)
    monkeypatch.setattr(debug_commands, "SUPERUSER", _allow_superuser)

    bot = _RecordingBot(quoted_payload=_quoted_image_payload())
    await debug_commands.handle_debug_reply(
        cast("Any", bot),
        _build_group_event(
            reply_message=[{"type": "image", "data": {"file": "abc.image"}}]
        ),
        "看看引用图片",
    )

    assert bot.get_msg_calls == [QUOTED_MESSAGE_ID]
    assert len(dsh_chat.calls) == 1
    refetched = dsh_chat.calls[0]["reply_context"]
    assert refetched is not None
    assert refetched.image_sources == (  # type: ignore[union-attr]
        "https://example.com/backfilled.png",
    )


# ─── 受限群：完全静默 ────────────────────────────────────────


@pytest.mark.asyncio
async def test_reply_stays_silent_when_entry_denies_admission(
    debug_commands: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """入口级准入拒绝：零群回执、零私聊报告、零公开摘要。"""
    sent: list[object] = []

    async def _denied(**kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(
            reply="",
            reply_to_message_id=None,
            favorability_delta=None,
            favorability_reason=None,
            request_id=kwargs["request_trace_id"],
            image_failure_summary=None,
            admission_denied=True,
        )

    async def _record_send(*args: object, **_kwargs: object) -> bool:
        sent.append(args)
        return True

    monkeypatch.setattr(debug_commands, "SUPERUSER", _allow_superuser)
    monkeypatch.setattr(debug_commands, "generate_debug_reply", _denied)
    monkeypatch.setattr(debug_commands, "send_group_text", _record_send)
    monkeypatch.setattr(debug_commands, "send_private_message", _record_send)
    monkeypatch.setattr(
        debug_commands, "build_and_send_diagnostic_report", _record_send
    )

    bot = _RecordingBot()
    await debug_commands.handle_debug_reply(
        cast("Any", bot),
        _build_group_event(reply_message=[]),
        "--public 看看引用",
    )

    assert sent == []
    assert bot.api_calls == []


@pytest.mark.asyncio
async def test_reply_stays_silent_when_generation_loses_admission(
    debug_commands: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """生成中途准入撤销：零群回执、零私聊报告、零公开摘要。"""
    _patch_chat_config(monkeypatch)
    dsh_chat = _RecordingDshChat(content="不应生成")
    handler = _build_chat_handler(dsh_chat=dsh_chat)
    _install_real_chat_entry(monkeypatch, debug_commands, handler)
    monkeypatch.setattr(debug_commands, "SUPERUSER", _allow_superuser)

    scripted = ScriptedAdjudicate("admitted")
    install_scripted_adjudicate(monkeypatch, scripted)
    scripted.set_sequence("admitted", "restricted")

    bot = _RecordingBot()
    await debug_commands.handle_debug_reply(
        cast("Any", bot),
        _build_group_event(reply_message=[]),
        "--public 看看引用",
    )

    assert scripted.calls != []
    assert dsh_chat.calls == []
    assert bot.api_calls == []


# ─── 任务进行中的 DSH 准入撤销：与生成前撤销同为完全静默 ─────────


def _full_chat_config() -> Any:
    """聊天动态配置快照：预算与图片下载预算 8 项必须齐备。"""
    from komari_bot.plugins.komari_chat.config_schema import KomariChatConfigSchema

    return KomariChatConfigSchema(
        knowledge_enabled=False,
        knowledge_limit=3,
        agent_max_rounds=5,
        agent_max_tool_calls_per_round=3,
        agent_max_total_tool_calls=8,
        vision_image_download_max_count=8,
        vision_image_download_max_bytes=16 * 1024 * 1024,
        vision_image_download_total_max_bytes=32 * 1024 * 1024,
        vision_image_download_max_pixels=100_000_000,
        vision_image_download_concurrency=2,
        vision_image_download_connect_timeout_seconds=5.0,
        vision_image_download_read_timeout_seconds=30.0,
        vision_image_download_total_timeout_seconds=45.0,
    )


def _context_stub() -> SimpleNamespace:
    return SimpleNamespace(
        bot_nickname="小鞠",
        context_messages_limit=10,
        context_max_utf8_bytes=24_000,
        context_max_estimated_tokens=6_000,
    )


class _AdmissionDenyingHost:
    """真实 DSH 宿主双重：在 admission 回调处撤销准入并终止任务。"""

    def __init__(self, scripted: ScriptedAdjudicate) -> None:
        self.scripted = scripted
        self.requests: list[Any] = []

    async def execute(
        self, request: Any, callbacks: dict[str, Any]
    ) -> Any:
        from komari_bot.agent import AgentTaskError

        self.requests.append(request)
        self.scripted.set_state("restricted")
        decision = await callbacks["admission"](
            SimpleNamespace(name="admission", data={"purpose": "conversation"})
        )
        assert decision == {"allow": False}
        raise AgentTaskError("agent_error", "admission revoked")


@pytest.mark.asyncio
async def test_reply_stays_silent_when_dsh_round_loses_admission(
    debug_commands: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DSH 轮次回调撤销准入：零群回执、零私聊报告、零公开摘要。"""
    from komari_bot.plugins.komari_chat.services.dsh_chat_service import (
        DshChatService,
    )

    scripted = ScriptedAdjudicate("admitted")
    install_scripted_adjudicate(monkeypatch, scripted)
    host = _AdmissionDenyingHost(scripted)
    memory = FakeHindsightMemory(response=_recall_response())

    async def _empty_search(**_kwargs: object) -> list[object]:
        return []

    async def _empty_uid(_uid: str) -> list[object]:
        return []

    async def _favorability(_user_id: str) -> object:
        return SimpleNamespace(
            user_id="u-debug",
            favorability=4,
            stage_index=1,
            stage_name="熟悉",
            stage_prompt="关系逐渐熟悉。",
        )

    service = DshChatService(
        host_getter=lambda: cast("Any", host),
        knowledge_search=_empty_search,
        uid_search=_empty_uid,
        favorability_getter=_favorability,
        group_bindings_getter=lambda _group: {},
    )
    handler = build_handler(
        redis=NullRecentContext(),
        hindsight_memory=memory,
        dsh_chat=service,
    )
    _install_real_chat_entry(monkeypatch, debug_commands, handler)
    monkeypatch.setattr(debug_commands, "SUPERUSER", _allow_superuser)
    monkeypatch.setattr(message_handler_module, "get_config", _full_chat_config)
    monkeypatch.setattr(message_handler_module, "get_context_config", _context_stub)
    service_module = import_module(
        "komari_bot.plugins.komari_chat.services.dsh_chat_service"
    )
    monkeypatch.setattr(
        service_module,
        "_user_data_config",
        lambda: SimpleNamespace(max_favorability_delta_per_reply=3),
    )

    bot = _RecordingBot()
    await debug_commands.handle_debug_reply(
        cast("Any", bot),
        _build_group_event(reply_message=[]),
        "--public 看看引用",
    )

    assert host.requests != [], "用例必须真的把任务交给 DSH 宿主"
    assert scripted.calls != []
    assert bot.api_calls == []
    assert memory.retain_calls == []
