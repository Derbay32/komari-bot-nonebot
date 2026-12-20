"""TSK-187/ADR-0026 已送达回复观测验收：请求内后置动作 → 判定自有近期上下文。

断言穿过真实 ``MessageHandler._run_post_actions``（送达后的三项尽力后置动作）
与真实判定插件顶层 ``observe_delivered_reply`` / ``JevDecisionEngine``，只用
一次性隔离库与隔离 Redis；外部 I/O（近期上下文写入、好感度、对话片段）使用
内存替身。回复履约工作流与持久化承诺已随 ADR-0026 退役。
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from importlib import import_module
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

import pytest

import komari_bot.plugins.komari_decision as decision_module
from komari_bot.context.redis_store import MessageSchema
from komari_bot.plugins.komari_decision.services import jev_dispatch
from tests.komari_chat.handler_test_support import build_handler
from tests.komari_chat.hindsight_recall_support import FakeHindsightMemory
from tests.komari_decision.jev_test_support import (
    DecisionHarness,
    HarnessOptions,
    create_scratch_database,
    drop_scratch_database,
    note_scope,
    skip_without_services,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.asyncio

_BOT_SELF_ID = 12345
_PLATFORM_MESSAGE_ID = 424242
_REPLY_TEXT = "已确认的回复正文"
_HANDOFF = "被引用的原文"

message_handler_module = import_module(
    "komari_bot.plugins.komari_chat.handlers.message_handler"
)
chat_result_module = import_module(
    "komari_bot.plugins.komari_chat.services.chat_result"
)


@pytest.fixture(scope="module")
def decision_database() -> Iterator[str]:
    skip_without_services()
    url = asyncio.run(create_scratch_database(f"_tsk187obs{uuid4().hex[:8]}"))
    yield url
    asyncio.run(drop_scratch_database(url))


class _Redis:
    """近期上下文写入的内存替身：只记录常规 ``push_message`` 调用。"""

    def __init__(self) -> None:
        self.pushed: list[tuple[str, Any]] = []
        self.redis = object()

    async def get_buffer(self, group_id: str, limit: int = 10) -> list[MessageSchema]:
        del group_id, limit
        return []

    async def push_message(self, group_id: str, message: MessageSchema) -> None:
        self.pushed.append((group_id, message))


class _UserData:
    """好感度调整替身：本文件只关心观测路径，不校验好感度语义。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []

    async def adjust_user_favorability(self, user_id: str, delta: int) -> None:
        self.calls.append((user_id, delta))


class _DeliveryWorld:
    """一次已送达回复的后置动作世界：真实 handler 方法 + 内存替身下游。"""

    def __init__(
        self,
        *,
        group_id: int,
        platform_message_id: object = str(_PLATFORM_MESSAGE_ID),
        adapter_name: object = "OneBot V11",
        reply_content: object = _REPLY_TEXT,
    ) -> None:
        self.group_id = group_id
        self.platform_message_id = platform_message_id
        self.redis = _Redis()
        self.user_data = _UserData()
        self.handler = build_handler(
            redis=self.redis,
            hindsight_memory=FakeHindsightMemory(),
        )
        self.pending_reply = SimpleNamespace(
            reply=reply_content,
            reply_to_message_id=None,
            message=MessageSchema(
                user_id="67890",
                user_nickname="群友",
                group_id=str(group_id),
                content="触发消息",
                timestamp=100.0,
                message_id="trigger-message",
            ),
            reply_result=chat_result_module.ReplyResult(
                content=reply_content,
                favorability_delta=0,
                favorability_reason="无变化",
            ),
            bot_nickname="小鞠",
            bot_self_id=str(_BOT_SELF_ID),
            adapter_name=adapter_name,
            reply_timestamp=123.0,
        )

    async def deliver(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """执行真实送达后置动作（确认 → 好感度 → 回复历史三段）。"""
        monkeypatch.setattr(
            message_handler_module, "user_data_plugin", self.user_data
        )
        platform_message_id = (
            str(self.platform_message_id)
            if isinstance(self.platform_message_id, int)
            else self.platform_message_id
        )
        await self.handler._run_post_actions(
            cast("Any", self.pending_reply),
            lease=None,
            platform_message_id=cast("str | None", platform_message_id),
        )


async def _later_result(
    world: _DeliveryWorld,
    harness: DecisionHarness,
    *,
    reference_id: int = _PLATFORM_MESSAGE_ID,
) -> Any:
    """用真实入站投影评估一条引用该平台消息 id 的后续目标。"""
    from nonebot.adapters.onebot.v11 import Message, MessageSegment
    from nonebot.adapters.onebot.v11.event import GroupMessageEvent, Sender

    assert harness.decision is not None
    event = GroupMessageEvent.model_construct(
        time=int(datetime.now(UTC).timestamp()),
        self_id=_BOT_SELF_ID,
        post_type="message",
        sub_type="normal",
        user_id=67890,
        message_type="group",
        message_id=uuid4().int % 2**31,
        message=Message(MessageSegment.reply(reference_id) + _HANDOFF),
        original_message=Message(MessageSegment.reply(reference_id) + _HANDOFF),
        raw_message="raw",
        font=0,
        sender=Sender.model_construct(user_id=67890, nickname="群友"),
        to_me=False,
        reply=None,
        group_id=world.group_id,
        anonymous=None,
    )
    state: dict[Any, Any] = {}
    await jev_dispatch.prepare_decision_dispatch(
        bot=cast("Any", object()),
        event=cast("Any", event),
        state=cast("Any", state),
    )
    return await _evaluate(harness, event, state)


async def _evaluate(
    harness: DecisionHarness,
    event: Any,
    state: dict[Any, Any],
) -> Any:
    """直接使用真实投影结果评估（Bot 身份由事件自账号提供）。"""
    from nonebot.adapters.onebot.v11 import Adapter as OneBotV11Adapter
    from nonebot.adapters.onebot.v11 import Bot as OneBotV11Bot

    adapter = cast("Any", OneBotV11Adapter.__new__(OneBotV11Adapter))
    bot = OneBotV11Bot(adapter, str(_BOT_SELF_ID))
    dispatch = jev_dispatch.get_decision_dispatch(
        bot, cast("Any", event), cast("Any", state)
    )
    assert harness.decision is not None
    return await dispatch.evaluate(harness.decision, summary_candidate=False)


async def _conversation_texts(harness: DecisionHarness) -> list[tuple[str, bool]]:
    conversation = harness.transport.state(-1)["untrusted_group_conversation"]
    return [
        (
            cast("str", conversation["messages"][key]["text"]),
            cast("bool", conversation["messages"][key]["is_bot"]),
        )
        for key in conversation["timeline"]
    ]


@pytest.mark.parametrize("repeated", [1, 2])
async def test_delivered_reply_enters_later_decision_context_with_real_id(
    decision_database: str,
    monkeypatch: pytest.MonkeyPatch,
    repeated: int,
) -> None:
    """送达后置动作把回复吸收进判定自有上下文，真实平台消息 ID 可直接复用。"""
    group_id = 800_000 + uuid4().int % 100_000
    note_scope("onebot_v11", str(_BOT_SELF_ID), str(group_id))
    world = _DeliveryWorld(group_id=group_id)
    async with DecisionHarness(decision_database, HarnessOptions()) as harness:
        runtime = decision_module.get_decision_runtime()
        monkeypatch.setattr(runtime, "_engine", harness.decision)
        monkeypatch.setattr(runtime, "_closed", False)

        # 请求内后置动作可以因事件重投而被重复执行：近期上下文改用普通
        # ``push_message``（ADR-0026），因此每轮各写一条；判定自有上下文按
        # 平台消息 ID 幂等，重复执行仍只保留一条。
        for _ in range(repeated):
            await world.deliver(monkeypatch)

        expected_pushes = [_REPLY_TEXT] * repeated
        assert [message.content for _, message in world.redis.pushed] == expected_pushes

        result = await _later_result(world, harness)

        # 真实平台消息 id 已在近期窗口内：显式引用边直接复用，无需补取。
        assert result.references.missing_count == 0
        assert result.references.complete is True
        assert harness.reference_calls == []
        rendered = await _conversation_texts(harness)
        bot_entries = [text for text, is_bot in rendered if is_bot]
        assert bot_entries == [_REPLY_TEXT]
        assert (_HANDOFF, False) in rendered
    note_scope("onebot_v11", str(_BOT_SELF_ID), str(group_id))


@pytest.mark.parametrize(
    ("overrides", "restrict_group"),
    [
        ({"platform_message_id": None}, False),
        ({"platform_message_id": "not-a-number"}, False),
        ({"platform_message_id": 2**31}, False),
        ({"adapter_name": "QQ"}, False),
        ({}, True),
    ],
)
async def test_untrusted_delivery_evidence_does_not_enter_decision_context(
    decision_database: str,
    monkeypatch: pytest.MonkeyPatch,
    overrides: dict[str, object],
    restrict_group: bool,  # noqa: FBT001 - parametrize 布尔断言
) -> None:
    """不可用/不可信送达证据不得进入判定自有上下文。"""
    group_id = 800_000 + uuid4().int % 100_000
    note_scope("onebot_v11", str(_BOT_SELF_ID), str(group_id))
    world = _DeliveryWorld(group_id=group_id, **overrides)  # type: ignore[arg-type]
    if restrict_group:
        monkeypatch.setattr(jev_dispatch, "group_business_admitted", lambda _g: False)
    async with DecisionHarness(decision_database, HarnessOptions()) as harness:
        runtime = decision_module.get_decision_runtime()
        monkeypatch.setattr(runtime, "_engine", harness.decision)
        monkeypatch.setattr(runtime, "_closed", False)

        await world.deliver(monkeypatch)

        result = await _later_result(world, harness)

        assert result.references.resolved_count == 0
        assert result.references.missing_count == 1
        assert harness.reference_calls != []
        rendered = await _conversation_texts(harness)
        assert all(text != _REPLY_TEXT for text, _is_bot in rendered)
    note_scope("onebot_v11", str(_BOT_SELF_ID), str(group_id))


async def test_observation_failure_does_not_fail_post_actions(
    decision_database: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """判定观测失败被后置动作边界吞掉：不抛出、不影响已完成的回复历史写入。"""
    group_id = 800_000 + uuid4().int % 100_000
    note_scope("onebot_v11", str(_BOT_SELF_ID), str(group_id))
    world = _DeliveryWorld(group_id=group_id)

    async def _fail(**_kwargs: object) -> None:
        msg = "synthetic observation failure"
        raise RuntimeError(msg)

    monkeypatch.setattr(decision_module, "observe_delivered_reply", _fail)
    async with DecisionHarness(decision_database, HarnessOptions()) as harness:
        runtime = decision_module.get_decision_runtime()
        monkeypatch.setattr(runtime, "_engine", harness.decision)
        monkeypatch.setattr(runtime, "_closed", False)

        await world.deliver(monkeypatch)

        # 观测失败不改变已写入的回复历史，也不抛出到发送成功路径之外。
        assert [message.content for _, message in world.redis.pushed] == [_REPLY_TEXT]
    note_scope("onebot_v11", str(_BOT_SELF_ID), str(group_id))
