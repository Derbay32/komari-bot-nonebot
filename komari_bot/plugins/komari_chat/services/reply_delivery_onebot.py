"""OneBot 回复发送能力窄边界。

本模块只做三件事：组装富文本 / 纯文本消息、在明确失败后执行纯文本
降级、把平台结果翻译成领域送达事实。平台异常细节（``ActionFailed``、
``NetworkError``、超时、未知异常）只在本边界内翻译，绝不进入上层
编排；发送统一使用 ``bot.call_api("send_group_msg", ...)``，不依赖
matcher 的隐式上下文。

ADR-0026：送达事实只有两态——``delivered``（已送达，平台消息 ID 可
缺失）与 ``not_delivered``（发送失败，携带可上报的失败类型与一行
摘要，供失败善后构造 ``report_reply_failure(stage="deliver", ...)``）。
超时、``NetworkError`` 与未知异常统一按发送失败处理，不再有待确认对账
态，也不做发送前回复时效丢弃检查。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol

from nonebot import logger
from nonebot.adapters.onebot.v11 import ActionFailed, MessageSegment

if TYPE_CHECKING:
    from nonebot.internal.adapter import Bot


@dataclass(frozen=True)
class ReplyDeliveryRequest:
    """发送边界消费的具体回复载荷（冻结的群、正文与引用目标）。"""

    group_id: str | int
    reply: str
    reply_to_message_id: str | None = None


@dataclass(frozen=True)
class ReplyDeliveryResult:
    """平台发送结果翻译后的领域送达事实（两态、互斥）。

    ``delivered``：已送达，``platform_message_id`` 可缺失；
    ``not_delivered``：发送失败，``error_type`` / ``error_summary`` 只
    携带发送边界的失败分类与一行摘要，不含回复正文或凭据。
    """

    state: Literal["delivered", "not_delivered"]
    platform_message_id: str | None = None
    error_type: str | None = None
    error_summary: str | None = None

    @staticmethod
    def delivered(platform_message_id: object | None = None) -> "ReplyDeliveryResult":
        """已送达；平台消息 ID 缺失也允许。"""
        message_id = (
            str(platform_message_id) if platform_message_id is not None else None
        )
        return ReplyDeliveryResult(state="delivered", platform_message_id=message_id)

    @staticmethod
    def not_delivered(
        *,
        error_type: str,
        error_summary: str | None = None,
    ) -> "ReplyDeliveryResult":
        """发送失败；仅携带可安全上报的失败类型与一行摘要。"""
        return ReplyDeliveryResult(
            state="not_delivered",
            error_type=error_type,
            error_summary=error_summary,
        )


class DeliveryRequest(Protocol):
    """发送边界消费的回复载荷最小接口。"""

    @property
    def group_id(self) -> str | int: ...

    @property
    def reply(self) -> str: ...

    @property
    def reply_to_message_id(self) -> str | None: ...


def _send_failure(error: BaseException) -> ReplyDeliveryResult:
    """把发送边界捕获的异常翻译为失败事实（类型 + 一行摘要）。"""
    return ReplyDeliveryResult.not_delivered(
        error_type=type(error).__name__,
        error_summary=str(error),
    )


class OneBotReplySender:
    """OneBot 平台的回复发送能力边界。

    富文本（引用 + 文本）发送；明确失败（``ActionFailed``）后降级为
    纯文本重试一次；两次明确失败按发送失败翻译。超时、``NetworkError``
    与未知异常同样翻译为发送失败，不重试。``CancelledError`` 原样传播。
    """

    def __init__(self, bot: Bot) -> None:
        self.bot = bot

    @staticmethod
    def _rich_message(request: DeliveryRequest) -> list[dict[str, object]]:
        """富文本消息：OneBot 段数组（引用 + 文本）。"""
        segments: list[dict[str, object]] = []
        if request.reply_to_message_id:
            segments.append(
                {"type": "reply", "data": {"id": request.reply_to_message_id}}
            )
        segments.append({"type": "text", "data": {"text": request.reply}})
        return segments

    @staticmethod
    def _plain_message(request: DeliveryRequest) -> list[MessageSegment]:
        """纯文本消息：单一文本段，禁止再次解析 CQ 码。"""
        return [MessageSegment.text(request.reply)]

    @staticmethod
    def _platform_message_id(response: object) -> object | None:
        """从发送响应中提取平台消息 ID；缺失返回 None。"""
        if response is None:
            return None
        if isinstance(response, dict):
            message_id = response.get("message_id")
            if message_id is None and isinstance(response.get("data"), dict):
                message_id = response["data"].get("message_id")
            return message_id
        return getattr(response, "message_id", None)

    async def __call__(self, request: DeliveryRequest) -> ReplyDeliveryResult:
        """发送一次回复并把平台结果翻译成两态送达事实。

        消息组装在调用平台前完成，组装 / 转换等调用前编程错误直接
        向上传播，不被翻译为送达事实。``asyncio.CancelledError`` 一律
        原样传播，绝不翻译成发送失败。
        """
        group_id = int(request.group_id)
        rich_message = self._rich_message(request)
        try:
            response = await self.bot.call_api(
                "send_group_msg",
                group_id=group_id,
                message=rich_message,
            )
        except ActionFailed as error:
            logger.warning(
                "[KomariChat] 富文本发送被平台明确拒绝: {}，降级纯文本",
                error,
            )
            plain_message = self._plain_message(request)
            try:
                response = await self.bot.call_api(
                    "send_group_msg",
                    group_id=group_id,
                    message=plain_message,
                )
            except Exception as retry_error:
                # 降级发送的任何失败（含再次 ActionFailed、超时、网络错误）：
                # 统一按发送失败翻译。
                return _send_failure(retry_error)
        except Exception as error:
            # 超时、NetworkError 与未知异常同样按发送失败翻译，不重试。
            return _send_failure(error)
        return ReplyDeliveryResult.delivered(self._platform_message_id(response))


__all__ = [
    "DeliveryRequest",
    "OneBotReplySender",
    "ReplyDeliveryRequest",
    "ReplyDeliveryResult",
]
