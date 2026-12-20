"""OneBot 回复发送能力的结果翻译验收测试（ADR-0026 两态直发）。

发送边界只保留两个互斥状态：``delivered``（已送达，平台消息 ID 可缺失）
与 ``not_delivered``（失败，携带可上报的失败类型/摘要）。平台异常细节只
在本边界内翻译，超时 / ``NetworkError`` / 两次 ``ActionFailed`` / 未知异常
统一按发送失败处理；不再存在待确认态，也不做发送前时效丢弃。
"""

from __future__ import annotations

import asyncio
from importlib import import_module, util
from typing import Any, cast

import pytest
from nonebot.adapters.onebot.v11 import ActionFailed
from nonebot.exception import NetworkError

from komari_bot.plugins.komari_chat.services.reply_delivery_onebot import (
    ReplyDeliveryRequest,
)


class _Bot:
    def __init__(self, outcomes: list[object]) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[dict[str, object]] = []

    async def call_api(self, api: str, **kwargs: object) -> object:
        self.calls.append({"api": api, **kwargs})
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def _onebot_module() -> Any:
    module_name = "komari_bot.plugins.komari_chat.services.reply_delivery_onebot"
    assert util.find_spec(module_name) is not None, "OneBot 发送边界尚未建立"
    return import_module(module_name)


def _request(*, reply_to_message_id: str | None = "message-1") -> ReplyDeliveryRequest:
    return ReplyDeliveryRequest(
        group_id="114514",
        reply="回复正文",
        reply_to_message_id=reply_to_message_id,
    )


def _action_failed(message: str = "平台明确拒绝") -> ActionFailed:
    return ActionFailed(
        status="failed",
        retcode=100,
        data=None,
        message=message,
    )


async def test_rich_reply_success_is_delivered_with_platform_message_id() -> None:
    module = _onebot_module()
    bot = _Bot([{"message_id": 7788}])

    result = await module.OneBotReplySender(bot)(_request())

    assert result == module.ReplyDeliveryResult.delivered("7788")
    assert bot.calls == [
        {
            "api": "send_group_msg",
            "group_id": 114514,
            "message": [
                {"type": "reply", "data": {"id": "message-1"}},
                {"type": "text", "data": {"text": "回复正文"}},
            ],
        }
    ]


async def test_explicit_rich_failure_falls_back_to_plain_text() -> None:
    module = _onebot_module()
    bot = _Bot([_action_failed(), {"message_id": "plain-1"}])

    result = await module.OneBotReplySender(bot)(_request())

    assert result == module.ReplyDeliveryResult.delivered("plain-1")
    assert len(bot.calls) == 2
    assert bot.calls[1]["api"] == "send_group_msg"
    assert bot.calls[1]["group_id"] == 114514
    plain_message = cast("list[Any]", bot.calls[1]["message"])
    assert len(plain_message) == 1
    assert plain_message[0].type == "text"
    assert plain_message[0].data == {"text": "回复正文"}


async def test_two_explicit_failures_are_not_delivered() -> None:
    """两次 ``ActionFailed`` 明确未送达，并保留可上报的失败信息。"""
    module = _onebot_module()
    bot = _Bot([_action_failed("富文本失败"), _action_failed("纯文本失败")])

    result = await module.OneBotReplySender(bot)(_request())

    assert result.state == "not_delivered"
    assert result.platform_message_id is None
    assert result.error_type == "ActionFailed"
    assert result.error_summary is not None
    assert "纯文本失败" in result.error_summary
    assert len(bot.calls) == 2


@pytest.mark.parametrize(
    ("error", "expected_type"),
    [
        (TimeoutError("超时"), "TimeoutError"),
        (NetworkError("OneBot V11", "网络中断"), "NetworkError"),
    ],
)
async def test_uncertain_platform_errors_are_not_delivered(
    error: Exception,
    expected_type: str,
) -> None:
    """超时与网络错误统一按发送失败处理，不再有待确认对账态。"""
    module = _onebot_module()
    bot = _Bot([error])

    result = await module.OneBotReplySender(bot)(_request())

    assert result.state == "not_delivered"
    assert result.platform_message_id is None
    assert result.error_type == expected_type
    assert result.error_summary is not None
    assert len(bot.calls) == 1


async def test_unknown_exception_is_not_delivered() -> None:
    """未知异常同样翻译为发送失败，并带上异常类型与一行摘要。"""
    module = _onebot_module()
    bot = _Bot([RuntimeError("未知平台故障")])

    result = await module.OneBotReplySender(bot)(_request())

    assert result.state == "not_delivered"
    assert result.error_type == "RuntimeError"
    assert result.error_summary is not None
    assert "未知平台故障" in result.error_summary


async def test_unknown_exception_during_plain_retry_is_not_delivered() -> None:
    """降级纯文本重试时的未知异常也按发送失败处理。"""
    module = _onebot_module()
    bot = _Bot([_action_failed(), RuntimeError("降级后故障")])

    result = await module.OneBotReplySender(bot)(_request())

    assert result.state == "not_delivered"
    assert result.error_type == "RuntimeError"
    assert len(bot.calls) == 2


async def test_success_without_platform_message_id_is_still_delivered() -> None:
    module = _onebot_module()
    bot = _Bot([{}])

    result = await module.OneBotReplySender(bot)(_request(reply_to_message_id=None))

    assert result == module.ReplyDeliveryResult.delivered()


async def test_cancelled_error_propagates() -> None:
    module = _onebot_module()
    bot = _Bot([asyncio.CancelledError()])

    with pytest.raises(asyncio.CancelledError):
        await module.OneBotReplySender(bot)(_request())


async def test_cancelled_error_during_plain_retry_propagates() -> None:
    module = _onebot_module()
    bot = _Bot([_action_failed(), asyncio.CancelledError()])

    with pytest.raises(asyncio.CancelledError):
        await module.OneBotReplySender(bot)(_request())


def test_reply_delivery_request_is_frozen_concrete_payload() -> None:
    """发送请求是具体不可变数据类，不再是匿名鸭子类型对象。"""
    from dataclasses import FrozenInstanceError

    module = _onebot_module()
    request = module.ReplyDeliveryRequest(
        group_id="114514",
        reply="回复正文",
        reply_to_message_id="message-1",
    )

    assert request.group_id == "114514"
    assert request.reply == "回复正文"
    assert request.reply_to_message_id == "message-1"
    with pytest.raises(FrozenInstanceError):
        request.reply = "other"
