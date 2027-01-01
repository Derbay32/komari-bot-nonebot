"""Komari Memory 消息处理核心。"""

from __future__ import annotations

import asyncio
import json
import time
import traceback
import uuid
from collections.abc import Callable, Coroutine
from contextlib import AsyncExitStack
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast, runtime_checkable

from nonebot import logger
from nonebot.adapters.onebot.v11.event import Reply
from nonebot.compat import type_validate_python
from nonebot.exception import FinishedException
from nonebot.permission import SUPERUSER
from nonebot.plugin import require

from komari_bot.agent import AgentHostError
from komari_bot.decision import (  # noqa: TC001 - 消费方注解的契约类型
    DecisionEngineProtocol,
)
from komari_bot.decision.dispatch import DecisionDispatch  # noqa: TC001
from komari_bot.decision.jev import (  # noqa: TC001 - 消费方注解的契约类型
    DecisionRequest,
    DecisionResult,
)
from komari_bot.onebot import (
    GroupTaskFailureNotification,
    GroupTaskFailureNotifier,
    ImageFailureDiagnostic,
    RedisFailureNotificationCooldown,
    image_failure_reason_code,
)
from komari_bot.plugins.komari_context import (
    MessageSchema,
    get_context_config,
)

from ..services.admission_gate import effect_business_admitted
from ..services.chat_result import ReplyResult
from ..services.config_interface import get_config
from ..services.conversation_flush import get_conversation_flush_orchestrator
from ..services.conversation_ingest import build_reference_excerpt
from ..services.dsh_chat_service import (
    DshChatError,
    DshChatService,
    ImageTransportTaskError,
)
from ..services.image_downloader import extract_image_sources
from ..services.image_failure import (
    ImageFailureSummary,
    ImageUnderstandingFailureError,
)
from ..services.proactive_reservation import ReservationDenied
from ..services.reply_context import ReplyContext
from ..services.reply_delivery_onebot import ReplyDeliveryResult

require("user_data")
require("komari_agent")
require("komari_knowledge")
require("character_binding")

# 跨插件普通 import 必须排在 ``require()`` 声明之后（ADR-0006）；
# ``user_data`` 仅通过依赖插件的顶层暴露面使用。
from komari_bot.plugins import user_data as user_data_plugin

if TYPE_CHECKING:
    from collections.abc import Sequence

    from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent

    from komari_bot.plugins.komari_memory import HindsightRecallSession

    from ..services.dsh_chat_service import ChatConfigLike

AttemptReplyReason = Literal["platform_summon", "required", "optional"]
ReplyAction = Literal[
    "replied",
    "replied_forced",
    "not_replied",
    "generation_failed",
    "blocked_by_user_ban",
    "decision_unavailable",
    "memory_failed",
]
ReplyTriggeredCallback = Callable[[], Coroutine[Any, Any, None]]


class RecentContextStoreProtocol(Protocol):
    """近期上下文存储最小契约：写入、读取与失败通知冷却所需的 Redis 客户端。"""

    @property
    def redis(self) -> object: ...

    async def push_message(
        self,
        group_id: str,
        message: MessageSchema,
    ) -> None: ...

    async def get_buffer(
        self,
        group_id: str,
        limit: int = ...,
    ) -> list[MessageSchema]: ...


class HindsightRecallSessionProtocol(Protocol):
    """任务级记忆会话最小契约（召回 + 动态目标指纹）。"""

    @property
    def target_fingerprint(self) -> str: ...

    async def recall(self, query: str) -> object: ...


class HindsightSessionContextProtocol(Protocol):
    """``open_session()`` 返回的任务会话异步上下文管理器契约。"""

    async def __aenter__(self) -> HindsightRecallSessionProtocol: ...

    async def __aexit__(
        self,
        exc_type: object,
        exc: object,
        tb: object,
        /,
    ) -> bool | None: ...


class HindsightMemoryProtocol(Protocol):
    """Hindsight 服务最小契约：只调用 ``open_session()``。"""

    def open_session(
        self,
        *,
        expected_target_fingerprint: str | None = None,
    ) -> HindsightSessionContextProtocol: ...


class ProactiveLeaseProtocol(Protocol):
    """主动回复预占租约最小契约（async with + 送达确认）。"""

    async def __aenter__(self) -> ProactiveLeaseProtocol: ...  # noqa: PYI034

    async def __aexit__(
        self,
        exc_type: object,
        exc: object,
        tb: object,
        /,
    ) -> bool | None: ...

    async def confirm(self) -> None: ...


class ProactiveReservationProtocol(Protocol):
    """主动回复预占服务最小契约：只调用 ``reserve()``。"""

    async def reserve(
        self,
        group_id: str,
        reservation_id: str,
    ) -> ProactiveLeaseProtocol | ReservationDenied: ...


class DshChatServiceProtocol(Protocol):
    """回复生成服务最小契约：与生产 ``DshChatService.generate`` 同形。"""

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
    ) -> ReplyResult: ...


class ConversationFlushOrchestratorProtocol(Protocol):
    """群对话片段刷盘编排器最小契约：两条入缓冲写入。"""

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
    ) -> bool: ...

    async def append_assistant_reply(
        self,
        *,
        group_id: str,
        trigger_message_id: str,
        body: str,
        timestamp: float,
        role_name: str | None = None,
        references: Sequence[str] = (),
    ) -> bool: ...


ConversationFlushGetter = Callable[[], ConversationFlushOrchestratorProtocol | None]


@dataclass(frozen=True)
class ResolvedReplyContext:
    """引用消息解析结果。

    ``admission_denied``（ADR-0012 / TSK-265）标记“引用补取这一受治理平台读取
    被群准入拒绝”：补取未执行，结果显式区分于“补取失败/无内容”的宽容语义。
    调试入口据此直接返回准入拒绝终态，不把受限当成正常生成继续推进。
    """

    context: ReplyContext | None
    refetched: bool = False
    admission_denied: bool = False


@dataclass(frozen=True)
class _PlatformRead[T]:
    """一次 OneBot 平台读取的结果（区分“拒绝”与“无内容”）。"""

    value: T | None = None
    admission_denied: bool = False


@runtime_checkable
class _PlainTextExtractable(Protocol):
    def extract_plain_text(self) -> str: ...


@dataclass(frozen=True)
class DebugReplyResult:
    """debug 回复干跑结果。

    TSK-200：Agent Run 采集器退役后，干跑结果只携带命令持有的请求 ID 与
    图片理解失败的安全汇总（无 URL/base64/视觉正文），不再携带采集器。

    TSK-265：``admission_denied`` 是显式准入拒绝终态；受限时调用方不得发出
    群回执、私聊成功报告或公开脱敏摘要（ADR-0012）。
    """

    reply: str
    reply_to_message_id: str | None
    favorability_delta: int | None
    favorability_reason: str | None
    request_id: str
    image_failure_summary: ImageFailureSummary | None = None
    admission_denied: bool = False


@dataclass(frozen=True)
class PendingReply:
    """已生成、等待（或已完成）同步直发的回复载荷与后置动作输入。

    ADR-0026：送达事实不再随本载荷持久化，也不再存在履约 ID / 预占移交
    凭据；一次请求内生成 → 发送 → 后置动作共享同一个预占租约作用域。
    ``bot_self_id`` / ``adapter_name`` 冻结自 OneBot 边界，供判定观测使用。
    """

    reply: str
    reply_to_message_id: str
    message: MessageSchema
    reply_result: ReplyResult
    force_reply: bool
    bot_nickname: str
    bot_self_id: str
    adapter_name: str
    reason: AttemptReplyReason
    request_trace_id: str
    reply_timestamp: float
    reaction_sent: bool = False
    decision_payload: dict[str, object] | None = None


#: 发送窄接缝：把已生成回复交给 OneBot 边界并拿回两态送达事实。
#: 返回 ``None`` 表示发送前群准入受限，调用方安静丢弃（不发送、不上报失败）。
ReplySendCallback = Callable[
    ["PendingReply"], Coroutine[Any, Any, "ReplyDeliveryResult | None"]
]


GROUP_ERROR_TEXT = "啊、啊呜……对不起，脑袋里刚才突然乱成一团了……"
_MEMORY_UNAVAILABLE_CODE = "memory_unavailable"


@dataclass(frozen=True)
class ReplyFailureInfo:
    """一次回复尝试失败的极简诊断信息（不含消息正文 / prompt / 回复正文）。

    reaction_sent 是失败分流边界标志：True 表示已向用户消息贴出“生成中”表情、
    用户正处于等待回复状态，失败时需要补发群内错误文本。

    image_failure_summary（TSK-196）：图片理解失败时携带的安全聚合摘要
    （``ImageFailureSummary``，无 URL/base64/正文）；只在消息处理器的通知
    边界经本地窄 mapper 投影为 onebot ``ImageFailureDiagnostic``，存在时
    ``report_reply_failure`` 只提交一张图片汇总卡。
    """

    stage: str
    error_type: str
    summary: str | None
    request_trace_id: str | None
    reaction_sent: bool
    error_code: str | None = None
    image_failure_summary: ImageFailureSummary | None = None


@dataclass(frozen=True)
class _ReplyAttempt:
    """一次回复尝试的冻结输入（预占 → 缓冲 → 生成 → 发送 → 后置动作）。"""

    message: MessageSchema
    reply_to_message_id: str
    image_urls: list[str] | None
    reply_context: ReplyContext | None
    reply_context_requested: bool
    reply_context_refetched: bool
    force_reply: bool
    reason: AttemptReplyReason
    recall_session: HindsightRecallSessionProtocol
    store_current: bool
    bot_self_id: str
    adapter_name: str
    caller_is_superuser: bool
    on_reply_triggered: ReplyTriggeredCallback | None
    send_reply: ReplySendCallback | None

    @property
    def request_trace_id(self) -> str:
        return f"chat-{self.message.message_id}"


@dataclass(frozen=True, slots=True)
class _InboundContext:
    """一次入站消息的冻结上下文（非送达终态收束共享入参）。"""

    bot: Bot
    event: GroupMessageEvent
    message: MessageSchema
    request: DecisionRequest
    result: DecisionResult


_TerminalRetention = Literal["none", "low_value", "normal"]


def _candidate_retention(
    *,
    memory_candidate: bool,
    stored: bool = False,
    log_drop: bool = False,
) -> _TerminalRetention:
    """把候选/已存储布尔事实归约为三种具体保留动作。"""
    if memory_candidate:
        return "none" if stored else "normal"
    return "low_value" if log_drop else "none"


def _to_image_diagnostic(
    summary: ImageFailureSummary | None,
) -> ImageFailureDiagnostic | None:
    """把安全的 ``ImageFailureSummary`` 投影为 onebot 窄诊断（仅白名单字段）。

    TSK-196 深模块边界：chat 领域只传递 ``ImageFailureSummary``，只有在
    消息处理器的通知边界才经本地窄 mapper 构造 onebot
    ``ImageFailureDiagnostic``；``ImageFailureDiagnostic`` 构造时运行时校验
    并确定性去重排序，恶意值（URL/base64/CQ/换行）会 ValueError。
    """
    if summary is None:
        return None
    return ImageFailureDiagnostic(
        mode=summary.mode,
        failed_count=summary.failed_images,
        stages=summary.stages,
        error_types=summary.error_types,
    )


def _memory_failure_code(error: BaseException) -> str:
    """Return one fixed safe memory-failure code, never exception text.

    TSK-224：回复前的记忆可用性底线只剩 ``open_session`` 一处，因此这里只
    保留共享调用侧闭集内的安全失败码，其余异常一律映射为本地固定码；绝不
    读取或转发任意异常的 ``reason_code`` 文本。
    """
    from komari_bot.plugins.komari_memory import HindsightUnavailableError

    if isinstance(error, HindsightUnavailableError):
        return error.reason_code
    return _MEMORY_UNAVAILABLE_CODE


class _FavorabilityReadError(RuntimeError):
    """读取当前好感度失败。"""


class MessageHandler:
    """消息处理核心。"""

    def __init__(
        self,
        redis: RecentContextStoreProtocol,
        hindsight_memory: HindsightMemoryProtocol,
        proactive_reservation: ProactiveReservationProtocol,
        decision_engine: DecisionEngineProtocol,
        dsh_chat: DshChatServiceProtocol | None = None,
        conversation_flush_getter: ConversationFlushGetter = (
            get_conversation_flush_orchestrator
        ),
    ) -> None:
        """初始化消息处理器。

        ``conversation_flush_getter`` 是唯一的记忆对话片段刷盘编排器惰性接缝，
        生产入口显式传入进程级 getter；集成测试注入返回真实编排器或轻量替身的
        getter 干净串联完整链路。
        """
        self.redis = redis
        self.hindsight_memory = hindsight_memory
        self._reaction_tasks: set[asyncio.Task[None]] = set()
        self.decision_engine = decision_engine
        self.proactive_reservation = proactive_reservation
        self.dsh_chat = dsh_chat or DshChatService()
        self._conversation_flush_getter = conversation_flush_getter

    @staticmethod
    def _safe_round(value: float | None) -> float | None:
        if value is None:
            return None
        return round(value, 4)

    @staticmethod
    def _extract_plain_text_from_message(message: object) -> str:
        if isinstance(message, _PlainTextExtractable):
            return str(message.extract_plain_text()).strip()

        if isinstance(message, str):
            return message.strip()

        if isinstance(message, list):
            return "".join(
                str(seg.get("data", {}).get("text", ""))
                for seg in message
                if isinstance(seg, dict) and str(seg.get("type", "")) == "text"
            ).strip()

        return ""

    @staticmethod
    def _build_reply_context(
        *,
        reply: Reply,
        bot_self_id: str,
    ) -> ReplyContext | None:
        text = MessageHandler._extract_plain_text_from_message(reply.message)
        image_sources, image_count = extract_image_sources(reply.message)

        if not text and image_count <= 0:
            return None

        user_id = (
            str(reply.sender.user_id) if reply.sender.user_id is not None else None
        )
        user_nickname = (
            str(reply.sender.card or reply.sender.nickname).strip()
            if (reply.sender.card or reply.sender.nickname)
            else user_id
        )

        return ReplyContext(
            source_side="assistant" if user_id == bot_self_id else "user",
            message_id=str(reply.message_id),
            user_id=user_id,
            user_nickname=user_nickname,
            text=text,
            image_sources=tuple(image_sources),
            image_count=image_count,
            has_visible_image=bool(image_sources),
        )

    @staticmethod
    def _should_refetch_reply_context(
        *,
        context: ReplyContext | None,
    ) -> bool:
        return context is None or (
            context.image_count > 0 and not context.has_visible_image
        )

    @staticmethod
    async def _refetch_reply(
        *,
        bot: Bot,
        reply: Reply,
        group_id: str | None = None,
    ) -> _PlatformRead[Reply]:
        # TSK-225：chat.group_read——get_msg 群平台读取前按该群裁决；受限/
        # 故障关闭时安静丢弃，不发起 get_msg，不落可复活状态。
        if not effect_business_admitted(group_id=group_id):
            return _PlatformRead(admission_denied=True)
        try:
            payload = await bot.get_msg(message_id=int(reply.message_id))
            return _PlatformRead(value=type_validate_python(Reply, payload))
        except Exception:
            logger.debug(
                "[KomariMemory] 补取引用消息失败: message_id={}",
                reply.message_id,
                exc_info=True,
            )
            return _PlatformRead()

    @staticmethod
    async def _refetch_reply_context_by_message_id(
        *,
        bot: Bot,
        message_id: str,
        group_id: str | None = None,
    ) -> _PlatformRead[ReplyContext]:
        """按消息 ID 补取引用消息并构造上下文。"""
        # TSK-225：get_msg 群平台读取前按该群裁决（chat.group_read）；受限
        # 安静丢弃，不发起 get_msg。
        if not effect_business_admitted(group_id=group_id):
            return _PlatformRead(admission_denied=True)
        try:
            payload = await bot.get_msg(message_id=int(message_id))
            reply = type_validate_python(Reply, payload)
        except Exception:
            logger.debug(
                "[KomariMemory] 补取 debug 引用消息失败: message_id={}",
                message_id,
                exc_info=True,
            )
            return _PlatformRead()

        return _PlatformRead(
            value=MessageHandler._build_reply_context(
                reply=reply,
                bot_self_id=str(bot.self_id),
            )
        )

    async def _resolve_reply_context(
        self,
        *,
        bot: Bot,
        event: GroupMessageEvent,
        platform_summoned: bool,
    ) -> ResolvedReplyContext:
        if not platform_summoned or event.reply is None:
            return ResolvedReplyContext(context=None, refetched=False)

        context = self._build_reply_context(
            reply=event.reply,
            bot_self_id=str(event.self_id),
        )
        if not self._should_refetch_reply_context(context=context):
            return ResolvedReplyContext(context=context, refetched=False)

        read = await self._refetch_reply(
            bot=bot,
            reply=event.reply,
            group_id=getattr(event, "group_id", None),
        )
        if read.admission_denied:
            # chat.group_read 受限：补取未执行，保留现有上下文并标记显式拒绝。
            return ResolvedReplyContext(
                context=context,
                refetched=True,
                admission_denied=True,
            )
        refetched_reply = read.value
        if refetched_reply is None:
            return ResolvedReplyContext(context=context, refetched=True)

        refetched_context = self._build_reply_context(
            reply=refetched_reply,
            bot_self_id=str(event.self_id),
        )
        return ResolvedReplyContext(
            context=refetched_context or context,
            refetched=True,
        )

    def _build_decision_payload(
        self,
        *,
        group_id: str,
        user_id: str,
        message_id: str,
        result: DecisionResult,
        reply_action: ReplyAction,
        reason: AttemptReplyReason | None = None,
        memory_failure_reason: str | None = None,
        conversation_buffer_appended: bool | None = None,
    ) -> dict[str, object]:
        """投影本次判定的安全诊断事实（无正文、无提示词、无旧评分字段）。"""
        return {
            "group_id": group_id,
            "user_id": user_id,
            "message_id": message_id,
            "decision_id": result.decision_id,
            "status": result.status,
            "reason_code": result.reason_code,
            "route": result.route,
            "effective_reply": result.effective_reply,
            "reply_choice": (
                None if result.reply_choice is None else result.reply_choice.value
            ),
            "retention_choice": (
                None
                if result.retention_choice is None
                else result.retention_choice.value
            ),
            "memory_candidate": result.memory_candidate,
            "retain_recent": result.retain_recent,
            "optional_selected": result.optional_selected,
            "summary_probability": self._safe_round(result.summary_probability),
            "reply_action": reply_action,
            "reply_reason": reason,
            "memory_failure_reason": memory_failure_reason,
            "conversation_buffer_appended": conversation_buffer_appended,
        }

    def log_delivered_decision(self, pending_reply: PendingReply) -> None:
        """输出已送达回复的判定日志（送达后尽力而为观测）。

        入口只在同步发送与后置动作全部成功后调用本方法；``decision_payload``
        缺失时静默跳过，异常由入口的送达后观测边界隔离，绝不回流到失败善后。
        """
        payload = pending_reply.decision_payload
        if payload is None:
            return
        self._log_decision(payload)

    def _log_decision(self, payload: dict[str, object]) -> None:
        """输出判定日志：安全类型化事实，绝不回显正文或提示词。"""
        logger.info(
            "[KomariMemory] decision_summary group={} user={} msg={} "
            "status={} reason={} route={} reply={} effective={} draw={} memory_failure={} "
            "buffer={}",
            payload.get("group_id"),
            payload.get("user_id"),
            payload.get("message_id"),
            payload.get("status"),
            payload.get("reason_code"),
            payload.get("route"),
            payload.get("reply_action"),
            payload.get("effective_reply"),
            payload.get("optional_selected"),
            payload.get("memory_failure_reason"),
            payload.get("conversation_buffer_appended"),
        )
        logger.debug(
            "[KomariMemory] decision_full={}",
            json.dumps(payload, ensure_ascii=False, sort_keys=True),
        )

    async def process_message(  # noqa: PLR0911 - 每个判定终态都是独立安全停止
        self,
        bot: Bot,
        event: GroupMessageEvent,
        on_reply_triggered: ReplyTriggeredCallback | None = None,
        *,
        decision_dispatch: DecisionDispatch,
        reply_allowed: bool = True,
        send_reply: ReplySendCallback | None = None,
    ) -> PendingReply | None:
        """处理群聊消息的主流程：消费本次分发唯一的判定结果。

        判定事实（状态、路由、回应资格、保留用途、既有抽签）全部来自共享
        载体；聊天入口不再自行分类、不再二次抽签，也不提供旧结果回退。

        ``send_reply`` 是唯一的外发窄接缝：生产入口注入 OneBot 两态发送
        闭包，回复生成、发送与该闭包内的发送前准入检查同处一个主动回复
        预占租约作用域。未注入时（聚焦生成语义的隔离用例）只生成不发送、
        不执行后置动作，也不上报发送失败。
        """
        user_id = str(event.user_id)
        group_id = str(event.group_id)
        request = decision_dispatch.request
        message_content = request.target.text
        platform_summoned = request.platform_summoned
        message_id = str(event.message_id)

        image_urls, image_count = extract_image_sources(event.message)
        if image_count:
            logger.info("[KomariMemory] 检测到 {} 张图片", image_count)

        user_nickname = (
            (event.sender.nickname or event.sender.card or user_id)
            if event.sender
            else user_id
        )
        message = MessageSchema(
            user_id=user_id,
            user_nickname=user_nickname,
            group_id=group_id,
            content=message_content,
            timestamp=time.time(),
            message_id=message_id,
        )

        try:
            result = await decision_dispatch.evaluate(
                self.decision_engine,
                summary_candidate=False,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            # 判定边界的普通异常就地隔离：不外泄到入口失败善后（那会提交未经
            # 授权的群内/私聊诊断），也不伪造失败结果或进入任何业务效果。
            logger.error("[KomariChat] 判定评估边界异常，放弃本次分发")
            return None
        memory_candidate = result.memory_candidate is True
        inbound = _InboundContext(
            bot=bot,
            event=event,
            message=message,
            request=request,
            result=result,
        )

        if result.status == "filtered":
            logger.debug(
                "[KomariMemory] 消息被前置规则过滤: reason={}",
                result.reason_code,
            )
            await self._finish_without_delivery(
                inbound,
                reply_action="not_replied",
                retention="low_value",
            )
            return None

        if result.status in {"cancelled", "duplicate"}:
            # 撤权与外部重投不重放存储、生成或交接。
            logger.debug(
                "[KomariMemory] 判定终态不产生聊天效果: status={} reason={}",
                result.status,
                result.reason_code,
            )
            await self._finish_without_delivery(
                inbound,
                reply_action="not_replied",
                retention="none",
            )
            return None

        if result.status == "failed":
            # 技术失败不默认回复；原消息继续既有保存处理，也不逐条刷群提示。
            await self._finish_without_delivery(
                inbound,
                reply_action="decision_unavailable",
                retention="normal",
            )
            # TSK-188：判定技术失败只提交一次既有共享私聊诊断（``group_text=None``
            # 表示不逐条刷群）。资格与重复事实由判定引擎的持久行拥有；设置/投递
            # 失败只记录安全诊断，绝不产生群错误、重试或第二条业务路径。
            try:
                claimed = await decision_dispatch.claim_handoff("failure_notification")
            except Exception:
                claimed = False
                logger.error("[KomariChat] 判定失败通知资格领取异常")
            if not claimed:
                logger.debug(
                    "[KomariChat] 判定失败通知未获准（重复/撤权/静默终态），保持静默: reason={}",
                    result.reason_code,
                )
                return None
            notify_superusers = False
            chat_enabled = False
            try:
                notify_superusers = self._read_error_notify_enabled()
                chat_enabled = bool(get_config().chat_enabled)
            except Exception:
                # 读取失败只静默私聊诊断（不打印原始异常，避免泄漏运行环境细节）。
                logger.debug("[KomariChat] 失败通知配置读取失败，静默 SUPERUSER 私聊")
            if notify_superusers:
                try:
                    # 通知前最后复检：聊天功能开关与目标群 BUSINESS 准入。
                    if chat_enabled and effect_business_admitted(
                        group_id=int(event.group_id)
                    ):
                        await self._dispatch_failure_notification(
                            bot=bot,
                            group_id=int(event.group_id),
                            message_id=int(event.message_id),
                            stage="decision",
                            reason_code=result.reason_code,
                            notify_superusers=notify_superusers,
                            request_trace_id=result.decision_id,
                            summary=None,
                        )
                    else:
                        logger.debug("[KomariChat] 判定失败通知复检未通过，保持静默")
                except Exception:
                    logger.error("[KomariChat] 判定失败通知上报异常")
            return None

        if result.route != "chat":
            await self._finish_without_delivery(
                inbound,
                reply_action="not_replied",
                retention=_candidate_retention(
                    memory_candidate=memory_candidate,
                    log_drop=True,
                ),
                memory_candidate=memory_candidate,
                append_buffer=True,
            )
            return None

        if not reply_allowed:
            # 聊天封禁仍允许分类、合格原文保存与入群对话缓冲，但禁止回复
            # 生成与交接（ADR-0025 §3）。
            await self._finish_without_delivery(
                inbound,
                reply_action="blocked_by_user_ban",
                retention=_candidate_retention(
                    memory_candidate=memory_candidate,
                    log_drop=True,
                ),
                memory_candidate=memory_candidate,
                append_buffer=True,
            )
            return None

        # 回复权限检查之后、任何读取/表情/生成/预占之前领取一次性聊天交接
        # 资格：重复群消息事件完全由 claim_handoff("chat") 拦截（ADR-0026）。
        # 一次性聊天交接资格：失败或边界异常都绝不生成或发送。
        try:
            claimed = await decision_dispatch.claim_handoff("chat")
        except asyncio.CancelledError:
            raise
        except Exception:
            # 交接边界的普通异常同样就地隔离：不补取生成上下文、不生成、不发送，
            # 也不授权任何失败诊断。
            logger.error("[KomariChat] 聊天交接边界异常，不生成回复")
            return None
        if not claimed:
            logger.debug(
                "[KomariChat] 聊天交接未获准（重复或撤权），不生成回复: group={} message={}",
                group_id,
                message_id,
            )
            return None

        # 引用补取只服务回复生成：交接成功之后才读取生成上下文。外部重投、
        # 撤权或未获准交接都在此之前返回，绝不发起额外的平台读取。
        reply_context_result = await self._resolve_reply_context(
            bot=bot,
            event=event,
            platform_summoned=platform_summoned,
        )

        reason = self._attempt_reason(request, result)
        if not effect_business_admitted(group_id=message.group_id):
            # 交接成功后、任何记忆会话/生成效果前复核当前群业务准入。
            await self._finish_without_delivery(
                inbound,
                reply_action="generation_failed",
                retention=_candidate_retention(memory_candidate=memory_candidate),
                reason=reason,
                memory_candidate=memory_candidate,
            )
            return None

        session_stack = AsyncExitStack()
        # TSK-224：解除回复前的 Hindsight 写入阻塞。合格消息在获准交接、
        # 复核当前群准入、开启记忆会话之前就并入群对话缓冲；写入失败或
        # 编排器未就绪只记安全诊断，绝不中断本次主聊天回复。
        buffer_appended = await self._append_conversation_message(
            message,
            request,
            memory_candidate=memory_candidate,
        )
        try:
            recall_session = await session_stack.enter_async_context(
                self.hindsight_memory.open_session()
            )
        except Exception as exc:
            await session_stack.aclose()
            failure_code = _memory_failure_code(exc)
            # 会话/召回可用性失败沿用既有固定失败通知边界；此刻尚未贴出
            # 生成中表情，因此只可能有私聊诊断，绝不补发群内错误文本。
            await self._finish_without_delivery(
                inbound,
                reply_action="memory_failed",
                retention=_candidate_retention(memory_candidate=memory_candidate),
                reason=reason,
                memory_candidate=memory_candidate,
                conversation_buffer_appended=buffer_appended,
                memory_failure_reason=failure_code,
                failure=ReplyFailureInfo(
                    stage="generate",
                    error_type=type(exc).__name__,
                    summary=failure_code,
                    request_trace_id=f"chat-{message_id}",
                    reaction_sent=False,
                ),
            )
            return None

        attempt = _ReplyAttempt(
            message=message,
            reply_to_message_id=message_id,
            image_urls=image_urls,
            reply_context=reply_context_result.context,
            reply_context_requested=platform_summoned and event.reply is not None,
            reply_context_refetched=reply_context_result.refetched,
            force_reply=result.force_reply,
            reason=reason,
            recall_session=recall_session,
            store_current=memory_candidate,
            caller_is_superuser=await SUPERUSER(bot, event),
            on_reply_triggered=on_reply_triggered,
            bot_self_id=str(bot.self_id),
            adapter_name=bot.type,
            send_reply=send_reply,
        )
        try:
            pending_reply, stored, failure = await self._attempt_reply(attempt)
        finally:
            await session_stack.aclose()
        if pending_reply is not None:
            # TSK-196：成功任务带图片失败摘要 → 最多提交一次 SUPERUSER 图片
            # 汇总卡（``group_text=None`` 无群消息），与失败路径共用共享通知
            # 边界与冷却；debug 干跑走 ``generate_debug_reply`` 不经过这里。
            if pending_reply.reply_result.image_failure_summary is not None:
                await self._notify_image_failure_summary(
                    bot=bot,
                    event=event,
                    summary=pending_reply.reply_result.image_failure_summary,
                    request_trace_id=pending_reply.request_trace_id,
                )
            reply_action: ReplyAction = (
                "replied_forced" if result.force_reply else "replied"
            )
            return replace(
                pending_reply,
                decision_payload=self._build_decision_payload(
                    group_id=group_id,
                    user_id=user_id,
                    message_id=message_id,
                    result=result,
                    reply_action=reply_action,
                    reason=reason,
                    conversation_buffer_appended=buffer_appended,
                ),
            )

        await self._finish_without_delivery(
            inbound,
            reply_action="generation_failed",
            retention=_candidate_retention(
                memory_candidate=memory_candidate,
                stored=stored,
            ),
            reason=reason,
            memory_candidate=memory_candidate,
            conversation_buffer_appended=buffer_appended,
            failure=failure,
        )
        return None

    async def _finish_without_delivery(
        self,
        inbound: _InboundContext,
        *,
        reply_action: ReplyAction,
        retention: _TerminalRetention,
        reason: AttemptReplyReason | None = None,
        memory_candidate: bool = False,
        append_buffer: bool = False,
        conversation_buffer_appended: bool | None = None,
        memory_failure_reason: str | None = None,
        failure: ReplyFailureInfo | None = None,
    ) -> None:
        """统一收束非送达终态：保留策略 → 缓冲写入 → 判定日志 → 可选失败善后。"""
        message = inbound.message
        match retention:
            case "low_value":
                await self._handle_low_value(message)
            case "none":
                pass
            case "normal":
                await self._handle_normal_message(message)
        if append_buffer:
            if conversation_buffer_appended is not None:
                msg = "append_buffer 不得覆盖已计算的 conversation_buffer_appended"
                raise ValueError(msg)
            conversation_buffer_appended = await self._append_conversation_message(
                message,
                inbound.request,
                memory_candidate=memory_candidate,
            )
        self._log_decision(
            self._build_decision_payload(
                group_id=message.group_id,
                user_id=message.user_id,
                message_id=message.message_id,
                result=inbound.result,
                reply_action=reply_action,
                reason=reason,
                memory_failure_reason=memory_failure_reason,
                conversation_buffer_appended=conversation_buffer_appended,
            )
        )
        if failure is not None:
            await self.report_reply_failure(
                bot=inbound.bot,
                event=inbound.event,
                failure=failure,
                reason=reason,
            )

    async def _append_conversation_message(
        self,
        message: MessageSchema,
        request: DecisionRequest,
        *,
        memory_candidate: bool,
    ) -> bool | None:
        """把一条 ``memory_candidate=True`` 的合格群消息并入群对话缓冲。

        TSK-224：替代旧单条 ``candidate:`` 即时提交。本写入不触达 Hindsight
        HTTP，也不要求写入回执——编排器未就绪或 Redis 写入失败只记一条不含
        正文与凭据的安全诊断并返回 ``False``，绝不中断主聊天回复。

        ``memory_candidate=False``（``silent + noise``）不入缓冲并返回
        ``None``，与“已尝试写入但失败”严格区分。
        """
        if not memory_candidate:
            return None
        orchestrator = self._conversation_orchestrator()
        if orchestrator is None:
            logger.debug(
                "[KomariChat] 记忆对话片段编排器未就绪，本次不入缓冲: group={} message={}",
                message.group_id,
                message.message_id,
            )
            return False
        try:
            return await orchestrator.append_group_message(
                group_id=message.group_id,
                message_id=message.message_id,
                user_id=message.user_id,
                nickname=message.user_nickname,
                body=message.content,
                timestamp=message.timestamp,
                image_present=request.target.image_present,
                image_description=request.target.image_description,
                references=request.target.reference_ids,
                reference_excerpt=build_reference_excerpt(request),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # 安全诊断：只记异常类型，不记正文、引用摘录、群号原文或凭据。
            logger.warning(
                "[KomariChat] 记忆对话片段入缓冲失败: error={}",
                type(exc).__name__,
            )
            return False

    def _conversation_orchestrator(
        self,
    ) -> ConversationFlushOrchestratorProtocol | None:
        """返回注入的编排器；接缝未配置或正在关闭时安静返回 ``None``。"""
        return self._conversation_flush_getter()

    @staticmethod
    def _attempt_reason(
        request: DecisionRequest,
        result: DecisionResult,
    ) -> AttemptReplyReason:
        """从冻结请求与类型化结果推导生成原因（不再依赖模型评分）。"""
        if request.platform_summoned:
            return "platform_summon"
        return "required" if result.force_reply else "optional"

    async def _handle_low_value(self, message: MessageSchema) -> None:
        """处理低价值消息（直接丢弃，不存储）。"""
        logger.debug("[KomariMemory] 低价值消息已丢弃: {}...", message.content[:30])

    async def _handle_normal_message(self, message: MessageSchema) -> bool:
        """Append one admitted message to the current-group recent buffer.

        The admission check is the last synchronous step before starting the
        Redis write.  A denied write reports ``False`` so ``_read_buffers``
        cannot claim the current trigger was stored.
        """
        if not effect_business_admitted(group_id=message.group_id):
            return False
        await self.redis.push_message(message.group_id, message)
        return True

    def _schedule_reply_reaction(
        self,
        callback: ReplyTriggeredCallback | None,
        group_id: str | None = None,
    ) -> bool:
        """在生成回复前 fire-and-forget 派发表情反应；返回是否已派发。

        表情发送失败维持静默 DEBUG 日志语义，不阻塞生成。
        TSK-225：chat.reaction——表情 fire-and-forget 派发前按该群裁决；
        受限时在 ``asyncio.create_task`` 前同步判定并返回未派发，不启动回调。
        """
        config = get_config()
        if (
            callback is None
            or not config.face_reaction_enabled
            or not config.face_reaction_id
        ):
            return False
        if not effect_business_admitted(group_id=group_id):
            return False
        task = asyncio.create_task(callback())
        self._reaction_tasks.add(task)
        task.add_done_callback(self._consume_reaction_task)
        return True

    def _consume_reaction_task(self, task: asyncio.Task[None]) -> None:
        """回收表情任务引用并兜底记录未被回调吞掉的异常。"""
        self._reaction_tasks.discard(task)
        if task.cancelled():
            return
        try:
            task.result()
        except Exception:
            logger.debug("[KomariChat] 表情反应任务执行失败", exc_info=True)

    @staticmethod
    def _read_error_notify_enabled() -> bool:
        """读取当前生效的 SUPERUSER 失败通知开关（每次通知前实时读取）。"""
        return bool(get_context_config().error_notify_enabled)

    def _build_failure_notifier(self) -> GroupTaskFailureNotifier:
        return GroupTaskFailureNotifier(
            cooldown=RedisFailureNotificationCooldown(cast("Any", self.redis.redis)),
        )

    async def _dispatch_failure_notification(
        self,
        *,
        bot: Bot,
        group_id: int,
        message_id: int,
        stage: str,
        reason_code: str,
        notify_superusers: bool,
        request_trace_id: str | None,
        summary: str | None,
        group_text: str | None = None,
        image_diagnostic: ImageFailureDiagnostic | None = None,
    ) -> None:
        """经共享失败通知器投递一次群内回执 / SUPERUSER 诊断卡。"""
        notifier = self._build_failure_notifier()
        await notifier.notify(
            bot=bot,
            notification=GroupTaskFailureNotification(
                group_id=group_id,
                message_id=message_id,
                group_text=group_text,
                task_kind="chat_reply",
                stage=stage,
                reason_code=reason_code,
                notify_superusers=notify_superusers,
                request_trace_id=request_trace_id,
                summary=summary,
                image_diagnostic=image_diagnostic,
            ),
        )

    async def report_reply_failure(
        self,
        *,
        bot: Bot,
        event: GroupMessageEvent,
        failure: ReplyFailureInfo,
        reason: str | None,
    ) -> None:
        """回复失败善后：贴过表情则补发群内错误文本，并通知 SUPERUSER。

        普通投递故障由共享通知边界隔离记录，不在此抛出；
        任务取消（CancelledError）继续向上传播，不吞没。
        """
        try:
            notify_superusers = self._read_error_notify_enabled()
        except Exception:
            logger.exception(
                "[KomariChat] 回复失败通知配置读取失败，静默 SUPERUSER 私聊"
            )
            notify_superusers = False
        logger.debug(
            "[KomariChat] 回复失败善后: reason={} error_type={} error_code={} trace_id={} image={}",
            reason,
            failure.error_type,
            failure.error_code,
            failure.request_trace_id,
            failure.image_failure_summary is not None,
        )
        # TSK-196 复审：图片 summary→diagnostic 映射单独隔离。映射意外失败时
        # fail-closed 静默 SU 图片卡（绝不把不合法 summary 降级为可能泄漏的
        # generic 私聊摘要），但仍经共享 notifier 发送 group_text（reaction_sent
        # 分流），不吞掉既有群内固定道歉。
        diagnostic: ImageFailureDiagnostic | None = None
        mapping_failed = False
        if failure.image_failure_summary is not None:
            try:
                diagnostic = _to_image_diagnostic(failure.image_failure_summary)
            except Exception:
                mapping_failed = True
                # 不捕获 exc_info：本函数作用域可能持有 image_failure_summary，
                # 避免任何含 URL/base64 的帧被写入日志（TSK-196 复审）。
                logger.error(
                    "[KomariChat] 图片失败摘要→诊断映射失败，静默 SUPERUSER 私聊"
                )
        try:
            if mapping_failed:
                # fail-closed：notify_superusers=False + summary=None + 无诊断，
                # 只投递 group_text（若 reaction_sent），不降级为 generic 摘要。
                reason_code = failure.error_type
                notify_superusers = False
                summary = None
            else:
                # TSK-196：图片理解失败只经共享通知边界提交一次 SUPERUSER 汇总卡
                # （``group_text`` 仍按 reaction_sent 分流）；同一群+同图片
                # reason_code 跨任务共享 Redis 冷却，存储不可用故障开放。
                reason_code = (
                    image_failure_reason_code(diagnostic)
                    if diagnostic is not None
                    else failure.error_type
                )
                summary = None if diagnostic is not None else failure.summary
            # TSK-225：chat.fixed_failure_text——群内固定错误文本/失败通知前按
            # 该群裁决；受限时安静丢弃，不触发普通失败通知，不消耗重试。
            if not effect_business_admitted(group_id=int(event.group_id)):
                return
            await self._dispatch_failure_notification(
                bot=bot,
                group_id=int(event.group_id),
                message_id=int(event.message_id),
                stage=failure.stage,
                reason_code=reason_code,
                notify_superusers=notify_superusers,
                request_trace_id=failure.request_trace_id,
                summary=summary,
                group_text=GROUP_ERROR_TEXT if failure.reaction_sent else None,
                image_diagnostic=diagnostic,
            )
        except Exception:
            # 不捕获 exc_info：本函数作用域可能持有 image_failure_summary，
            # 避免任何含 URL/base64 的帧被写入日志（TSK-196 复审）。
            logger.error("[KomariChat] 回复失败善后上报异常")

    async def _notify_image_failure_summary(
        self,
        *,
        bot: Bot,
        event: GroupMessageEvent,
        summary: ImageFailureSummary,
        request_trace_id: str,
    ) -> None:
        """成功任务带图片失败摘要时，最多提交一次 SUPERUSER 图片汇总卡。

        只在消息处理器的通知边界把领域 ``ImageFailureSummary`` 映射为 onebot
        窄诊断（TSK-196 深模块边界）；不向群内发送任何消息
        （``group_text=None``）；``notify/cooldown/投递/映射`` 异常一律吞掉，
        不影响主流程；debug 干跑路径绝不调用本方法。
        """
        try:
            diagnostic = _to_image_diagnostic(summary)
            if diagnostic is None:
                return
            notify_superusers = self._read_error_notify_enabled()
        except Exception:
            logger.error("[KomariChat] 图片失败汇总配置/映射失败，静默 SUPERUSER 私聊")
            return
        try:
            await self._dispatch_failure_notification(
                bot=bot,
                group_id=int(event.group_id),
                message_id=int(event.message_id),
                stage="generate",
                reason_code=image_failure_reason_code(diagnostic),
                notify_superusers=notify_superusers,
                request_trace_id=request_trace_id,
                summary=None,
                image_diagnostic=diagnostic,
            )
        except Exception:
            logger.error("[KomariChat] 图片失败汇总上报异常")

    @staticmethod
    def _select_recent_context(
        messages: list[MessageSchema],
        *,
        max_messages: int,
        max_utf8_bytes: int,
        max_estimated_tokens: int,
    ) -> list[MessageSchema]:
        """从最新消息向前选择一段连续且满足请求级预算的上下文。"""
        selected_reversed: list[MessageSchema] = []
        used_bytes = 0
        used_tokens = 0
        for message in reversed(messages[-max_messages:]):
            budget_text = (
                f"{message.user_id}\n{message.user_nickname}\n{message.content}\n"
            )
            encoded = budget_text.encode("utf-8", errors="replace")
            message_bytes = len(encoded)
            message_tokens = max(
                (len(budget_text) + 3) // 4,
                (message_bytes + 2) // 3,
            )
            if (
                used_bytes + message_bytes > max_utf8_bytes
                or used_tokens + message_tokens > max_estimated_tokens
            ):
                break
            selected_reversed.append(message)
            used_bytes += message_bytes
            used_tokens += message_tokens
        selected_reversed.reverse()
        return selected_reversed

    async def _read_buffers(
        self,
        *,
        group_id: str,
        message: MessageSchema,
        store_current: bool,
    ) -> tuple[list[MessageSchema], bool]:
        """读取已有缓冲：同群 recent messages（含已确认角色回复）。

        Returns:
            (recent_messages, stored)
        """
        config = get_config()
        stored = False

        context_messages_limit = int(getattr(config, "context_messages_limit", 10))
        recent_messages = await self.redis.get_buffer(
            group_id,
            limit=context_messages_limit,
        )
        recent_messages = self._select_recent_context(
            recent_messages,
            max_messages=context_messages_limit,
            max_utf8_bytes=int(getattr(config, "context_max_utf8_bytes", 24_000)),
            max_estimated_tokens=int(
                getattr(config, "context_max_estimated_tokens", 6_000)
            ),
        )

        if store_current:
            stored = await self._handle_normal_message(message)

        return recent_messages, stored

    async def _generate_reply_core(
        self,
        *,
        message: MessageSchema,
        recent_messages: list[MessageSchema],
        image_urls: list[str] | None,
        reply_context: ReplyContext | None,
        reply_context_requested: bool,
        reply_context_refetched: bool,
        request_trace_id: str,
        bot_nickname: str | None = None,
        caller_is_superuser: bool = False,
        recall_session: HindsightRecallSessionProtocol | None = None,
    ) -> ReplyResult:
        """Run the read/generate core with a supplied task memory session.

        Ordinary chat supplies its candidate session; standalone debug opens
        its own session. The session stays open for the whole generation but no
        remote memory target is annotated onto the result: a confirmed delivery
        later merges the reply into the group's own conversation segment.
        """
        try:
            if not effect_business_admitted(group_id=message.group_id):
                return ReplyResult(content="", admission_denied=True)
            async with AsyncExitStack() as session_stack:
                active_session = recall_session
                if active_session is None:
                    active_session = await session_stack.enter_async_context(
                        self.hindsight_memory.open_session()
                    )
                return await self._generate_reply_with_session(
                    message=message,
                    recent_messages=recent_messages,
                    image_urls=image_urls,
                    reply_context=reply_context,
                    reply_context_requested=reply_context_requested,
                    reply_context_refetched=reply_context_refetched,
                    request_trace_id=request_trace_id,
                    bot_nickname=bot_nickname,
                    caller_is_superuser=caller_is_superuser,
                    recall_session=active_session,
                )
        except Exception:
            # TSK-196/TSK-200：委托核心的敏感图片 locals 已由其单点安全抛出点
            # 清空；本包装帧同样重绑图片参数，保持既有 traceback 投影边界。
            image_urls = None
            reply_context = None
            raise

    async def _generate_reply_with_session(
        self,
        *,
        message: MessageSchema,
        recent_messages: list[MessageSchema],
        image_urls: list[str] | None,
        reply_context: ReplyContext | None,
        reply_context_requested: bool,
        reply_context_refetched: bool,
        request_trace_id: str,
        recall_session: HindsightRecallSessionProtocol,
        bot_nickname: str | None = None,
        caller_is_superuser: bool = False,
    ) -> ReplyResult:
        """Generate one text chat candidate through the shared DSH service.

        The service owns the single automatic recall, automatic raw knowledge
        lookup, closed task data, candidate staging, and host-result validation.
        This method performs no platform side effect. Reference-resolution
        diagnostics remain here because they describe the Python boundary, not
        the model prompt.
        """
        if reply_context_requested:
            logger.info(
                "[KomariMemory] 引用上下文追踪: group={} message={} enabled={} side={} text_chars={} image_count={} visible_sources={} refetched={}",
                message.group_id,
                message.message_id,
                reply_context is not None,
                reply_context.source_side if reply_context else "-",
                len(reply_context.text) if reply_context else 0,
                reply_context.image_count if reply_context else 0,
                len(reply_context.image_sources) if reply_context else 0,
                reply_context_refetched,
            )
        resolved_bot_nickname = (
            bot_nickname
            if bot_nickname is not None
            else get_context_config().bot_nickname
        )
        try:
            return await self.dsh_chat.generate(
                message=message,
                recent_messages=recent_messages,
                reply_context=reply_context,
                recall_session=cast("HindsightRecallSession", recall_session),
                request_trace_id=request_trace_id,
                config=get_config(),
                bot_nickname=resolved_bot_nickname,
                caller_is_superuser=caller_is_superuser,
                image_urls=image_urls,
            )
        except (ImageUnderstandingFailureError, ImageTransportTaskError):
            # The service has already closed task-owned bytes. Rebind this
            # frame's URL-bearing locals before the safe exception unwinds.
            image_urls = None
            reply_context = None
            raise

    async def _attempt_reply(
        self,
        attempt: _ReplyAttempt,
    ) -> tuple[PendingReply | None, bool, ReplyFailureInfo | None]:
        """在同一预占租约作用域内完成生成、发送与后置动作。

        ADR-0026：主动回复的生成与平台发送共享同一个 ``async with lease:``
        作用域——发送成功后确认租约（登记冷却与一小时窗口名额），生成失败、
        发送失败或发送前准入受限时由租约退出协议自动释放预占。

        Returns:
            (回复结果, 当前消息是否已存储, 失败诊断信息)
            失败诊断信息仅在确实尝试回复但失败时返回；
            频控冷却/超限/重复等正常控制流返回 (None, False, None)。
        """
        config = get_config()
        lease: ProactiveLeaseProtocol | None = None

        if not attempt.force_reply:
            if not config.proactive_enabled:
                return None, False, None

            try:
                reserve_result = await self.proactive_reservation.reserve(
                    attempt.message.group_id,
                    str(attempt.message.message_id),
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                return (
                    None,
                    False,
                    ReplyFailureInfo(
                        stage="reserve",
                        error_type=type(exc).__name__,
                        summary=str(exc),
                        request_trace_id=attempt.request_trace_id,
                        reaction_sent=False,
                    ),
                )
            if isinstance(reserve_result, ReservationDenied):
                match reserve_result.reason:
                    case "cooldown":
                        logger.debug("[KomariChat] 主动回复冷却或生成预占中")
                    case "rate_limited":
                        logger.debug("[KomariChat] 主动回复频率超限")
                    case "duplicate":
                        logger.debug("[KomariChat] 主动回复消息已预占或已送达")
                    case _:
                        return (
                            None,
                            False,
                            ReplyFailureInfo(
                                stage="reserve",
                                error_type="UnknownReservationStatusError",
                                summary=f"未知的主动回复预占状态: {reserve_result.reason}",
                                request_trace_id=attempt.request_trace_id,
                                reaction_sent=False,
                            ),
                        )
                return None, False, None
            lease = reserve_result

        if lease is not None:
            async with lease:
                return await self._run_reply_attempt(attempt, lease=lease)
        return await self._run_reply_attempt(attempt, lease=None)

    async def _run_reply_attempt(
        self,
        attempt: _ReplyAttempt,
        *,
        lease: ProactiveLeaseProtocol | None,
    ) -> tuple[PendingReply | None, bool, ReplyFailureInfo | None]:
        """在租约持有期内生成 → 发送 → 三项尽力后置动作。"""
        pending_reply, stored, failure = await self._generate_pending_reply(attempt)
        if pending_reply is None:
            return None, stored, failure
        if attempt.send_reply is None:
            # 未注入外发接缝（聚焦生成语义的隔离用例）：只生成不发送。
            return pending_reply, stored, None
        return await self._deliver_pending_reply(
            pending_reply,
            stored=stored,
            lease=lease,
            send_reply=attempt.send_reply,
        )

    async def _generate_pending_reply(  # noqa: PLR0911 - 每个终态都是独立安全停止
        self,
        attempt: _ReplyAttempt,
    ) -> tuple[PendingReply | None, bool, ReplyFailureInfo | None]:
        """读取缓冲、贴表情并生成回复载荷（纯读取/生成，无外发副作用）。"""
        context_config = get_context_config()
        message = attempt.message
        request_trace_id = attempt.request_trace_id
        reaction_sent = False

        # === 读取已有缓冲 ===
        try:
            recent_messages, stored = await self._read_buffers(
                group_id=message.group_id,
                message=message,
                store_current=attempt.store_current,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return (
                None,
                False,
                ReplyFailureInfo(
                    stage="read_buffers",
                    error_type=type(exc).__name__,
                    summary=str(exc),
                    request_trace_id=request_trace_id,
                    reaction_sent=False,
                ),
            )

        # === 生成前贴出“生成中”表情（与生成并列，fire-and-forget） ===
        reaction_sent = self._schedule_reply_reaction(
            attempt.on_reply_triggered, group_id=message.group_id
        )

        # === 纯读取/生成核心 ===
        try:
            reply_result = await self._generate_reply_core(
                message=message,
                recent_messages=recent_messages,
                image_urls=attempt.image_urls,
                reply_context=attempt.reply_context,
                reply_context_requested=attempt.reply_context_requested,
                reply_context_refetched=attempt.reply_context_refetched,
                request_trace_id=request_trace_id,
                bot_nickname=context_config.bot_nickname,
                caller_is_superuser=attempt.caller_is_superuser,
                recall_session=attempt.recall_session,
            )
        except asyncio.CancelledError:
            raise
        except _FavorabilityReadError as exc:
            return (
                None,
                stored,
                ReplyFailureInfo(
                    stage="generate",
                    error_type=type(exc).__name__,
                    summary=str(exc),
                    request_trace_id=request_trace_id,
                    reaction_sent=reaction_sent,
                ),
            )
        except Exception as exc:
            return (
                None,
                stored,
                ReplyFailureInfo(
                    stage="generate",
                    error_type=type(exc).__name__,
                    summary=str(exc),
                    request_trace_id=request_trace_id,
                    reaction_sent=reaction_sent,
                    error_code=(
                        exc.code
                        if isinstance(exc, (AgentHostError, DshChatError))
                        else None
                    ),
                    image_failure_summary=(
                        exc.summary
                        if isinstance(exc, ImageUnderstandingFailureError)
                        else None
                    ),
                ),
            )

        reply = reply_result.content
        if reply_result.admission_denied:
            # ADR-0012：生成阶段群准入被撤销是正常静默控制流。不记 WARNING、
            # 不产出空回复失败诊断（因而不会发群错误文本/私聊诊断卡），也不
            # 发送、不写任何后置动作。
            logger.debug(
                "[KomariChat] 生成阶段群准入受限，安静丢弃本次回复: group={}",
                message.group_id,
            )
            return None, stored, None
        if not reply:
            logger.warning(
                "[KomariMemory] 回复生成失败: group={} reason={}",
                message.group_id,
                attempt.reason,
            )
            return (
                None,
                stored,
                ReplyFailureInfo(
                    stage="generate",
                    error_type="EmptyReplyError",
                    summary="LLM 返回空回复",
                    request_trace_id=request_trace_id,
                    reaction_sent=reaction_sent,
                ),
            )

        if reply_result.favorability_delta is None:
            logger.warning("[KomariChat] 回复缺少好感度变化记录，按生成失败处理")
            return (
                None,
                stored,
                ReplyFailureInfo(
                    stage="generate",
                    error_type="FavorabilityDeltaMissingError",
                    summary="回复缺少好感度变化记录",
                    request_trace_id=request_trace_id,
                    reaction_sent=reaction_sent,
                ),
            )

        logger.info(
            "[KomariMemory] 回复生成完成，准备发送: group={} reason={}",
            message.group_id,
            attempt.reason,
        )
        pending_reply = PendingReply(
            reply=reply,
            reply_to_message_id=attempt.reply_to_message_id,
            message=message,
            reply_result=reply_result,
            force_reply=attempt.force_reply,
            bot_nickname=context_config.bot_nickname,
            bot_self_id=attempt.bot_self_id,
            adapter_name=attempt.adapter_name,
            reason=attempt.reason,
            request_trace_id=request_trace_id,
            reply_timestamp=time.time(),
            reaction_sent=reaction_sent,
        )
        return pending_reply, stored, None

    async def _deliver_pending_reply(
        self,
        pending_reply: PendingReply,
        *,
        stored: bool,
        lease: ProactiveLeaseProtocol | None,
        send_reply: ReplySendCallback,
    ) -> tuple[PendingReply | None, bool, ReplyFailureInfo | None]:
        """同步直发一次回复，并在送达后尽力执行三项后置动作。

        发送失败（两次 ``ActionFailed``、超时、``NetworkError``、未知异常）
        统一翻译为 ``stage="deliver"`` 的失败诊断，由调用方交给既有的
        ``report_reply_failure`` 善后；此时不写好感度、不写回复历史，主动
        回复预占由租约退出自动释放。发送前群准入受限（接缝返回 ``None``）
        安静丢弃，既不上报失败也不执行后置动作。
        """
        try:
            delivery = await send_reply(pending_reply)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # 发送接缝本身抛出异常同样属于发送失败，不升级为编排异常。
            delivery = ReplyDeliveryResult.not_delivered(
                error_type=type(exc).__name__,
                error_summary=str(exc),
            )

        if delivery is None:
            logger.debug(
                "[KomariChat] 发送前群准入受限，安静丢弃已生成回复: group={}",
                pending_reply.message.group_id,
            )
            return None, stored, None

        if delivery.state != "delivered":
            return (
                None,
                stored,
                ReplyFailureInfo(
                    stage="deliver",
                    error_type=delivery.error_type or "ReplyDeliveryFailed",
                    summary=delivery.error_summary,
                    request_trace_id=pending_reply.request_trace_id,
                    reaction_sent=pending_reply.reaction_sent,
                ),
            )

        await self._run_post_actions(
            pending_reply,
            lease=lease,
            platform_message_id=delivery.platform_message_id,
        )
        return pending_reply, stored, None

    async def _run_post_actions(
        self,
        pending_reply: PendingReply,
        *,
        lease: ProactiveLeaseProtocol | None,
        platform_message_id: str | None,
    ) -> None:
        """按固定顺序在本次请求内尽力执行三项后置动作。

        每项各自独立捕获异常并记录日志，单项失败绝不阻断后续项，也绝不
        回头触发 ``report_reply_failure``（消息已经送达，不是发送失败）。
        ``asyncio.CancelledError`` 一律原样传播。
        """
        group_id = pending_reply.message.group_id

        # === 1. 主动回复频控确认（登记冷却与一小时滑动窗口名额） ===
        if lease is not None:
            try:
                await lease.confirm()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "[KomariChat] 主动回复频控确认失败: group={}", group_id
                )

        # === 2. 好感度调整（不传 operation_id；幂等账本已退役） ===
        favorability_delta = pending_reply.reply_result.favorability_delta
        if favorability_delta is not None:
            try:
                await user_data_plugin.adjust_user_favorability(
                    pending_reply.message.user_id,
                    int(favorability_delta),
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("[KomariChat] 好感度调整失败: group={}", group_id)

        # === 3. 角色回复历史（三个子步骤各自独立隔离） ===
        await self._record_assistant_reply_history(
            pending_reply,
            platform_message_id=platform_message_id,
        )

    async def _record_assistant_reply_history(
        self,
        pending_reply: PendingReply,
        *,
        platform_message_id: str | None,
    ) -> None:
        """记录已送达的角色回复历史：近期上下文 → 群对话片段 → 判定观测。

        三个子步骤各自独立捕获异常：任一失败都不阻断其余子步骤，也不
        改变「消息已送达」这一事实。
        """
        group_id = pending_reply.message.group_id

        # 3.1 近期上下文：优先使用平台返回的消息 ID，缺失时回退合成 ID。
        try:
            assistant_message = MessageSchema(
                user_id="bot",
                user_nickname=pending_reply.bot_nickname,
                group_id=group_id,
                content=pending_reply.reply,
                timestamp=pending_reply.reply_timestamp,
                message_id=(
                    platform_message_id or f"bot_{pending_reply.message.message_id}"
                ),
                is_bot=True,
            )
            await self.redis.push_message(group_id, assistant_message)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "[KomariChat] 角色回复写入近期上下文失败: group={}", group_id
            )

        # 3.2 群记忆对话片段：事件键 reply:{group}:{触发消息}，编排器未就绪时跳过。
        try:
            orchestrator = self._conversation_orchestrator()
            if orchestrator is not None:
                references = (
                    (pending_reply.reply_to_message_id,)
                    if pending_reply.reply_to_message_id
                    else ()
                )
                await orchestrator.append_assistant_reply(
                    group_id=group_id,
                    trigger_message_id=pending_reply.message.message_id,
                    body=pending_reply.reply,
                    timestamp=pending_reply.reply_timestamp,
                    role_name=pending_reply.bot_nickname,
                    references=references,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "[KomariChat] 角色回复并入群对话片段失败: group={}", group_id
            )

        # 3.3 判定自有上下文观测（尽力而为，判定引擎未就绪时静默跳过）。
        try:
            from komari_bot.plugins.komari_decision import observe_delivered_reply

            await observe_delivered_reply(
                group_id=group_id,
                bot_self_id=pending_reply.bot_self_id,
                adapter_name=pending_reply.adapter_name,
                platform_message_id=platform_message_id,
                delivered_at=datetime.now(tz=UTC),
                reply_content=pending_reply.reply,
                bot_nickname=pending_reply.bot_nickname,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "[KomariChat] 已送达回复的判定观测失败: group={}", group_id
            )

    async def generate_debug_reply(
        self,
        *,
        group_id: str,
        user_id: str,
        user_nickname: str,
        content: str,
        _bot: Bot | None = None,
        image_urls: list[str] | None = None,
        reply_context: ReplyContext | None = None,
        event: GroupMessageEvent | None = None,
        caller_is_superuser: bool = False,
        request_trace_id: str | None = None,
    ) -> DebugReplyResult:
        """debug 干跑回复生成：以命令发起者身份、当前群上下文执行纯读取/生成，
        完全跳过决策引擎、表情反应、Redis push、好感度 adjust、互动写入、冷却/频控。

        ``event`` 是原始入站群消息：提供时，引用消息链构造、图片来源提取、
        缺图/无正文触发条件判断与平台 ``get_msg`` 补取全部复用正式回复的同一
        份 helper（``extract_image_sources`` / ``_resolve_reply_context``），
        调用方不再自行解析图片或构造引用上下文（TSK-265）。

        Args:
            group_id: 群 ID
            user_id: 命令发起者 ID
            user_nickname: 命令发起者昵称
            content: 测试文本
            _bot: Bot 实例（用于 refetch reply；可省略）
            image_urls: 命令附图的 URL 列表
            reply_context: 引用消息上下文（如有）
            event: 原始入站群消息事件（优先于显式 image_urls/reply_context）
            request_trace_id: 命令持有的 debug 请求 ID；缺省时生成既有风格 ID

        Returns:
            DebugReplyResult（reply, reply_to_message_id, favorability_delta,
            favorability_reason, request_id, image_failure_summary）

        Raises:
            RuntimeError: 底层服务未初始化
        """
        trace_id = request_trace_id or f"debug-reply-{uuid.uuid4().hex[:12]}"

        reply_context_refetched = False
        refetched_context: ReplyContext | None = None
        refetch_denied = False
        # 引用解析载体持有 ``ReplyContext.image_sources``/引用正文；必须先绑定为
        # None 再解包，解包后立刻重绑，安全异常 unwind 时本帧才不留载荷。
        resolved: ResolvedReplyContext | None = None
        reply_context_requested = reply_context is not None
        if event is not None:
            image_urls, image_count = extract_image_sources(event.message)
            if image_count:
                logger.info("[KomariChat] debug 干跑检测到 {} 张图片", image_count)
            reply_context_requested = event.reply is not None
            if _bot is not None:
                resolved = await self._resolve_reply_context(
                    bot=_bot,
                    event=event,
                    platform_summoned=reply_context_requested,
                )
                reply_context = resolved.context
                reply_context_refetched = resolved.refetched
                refetch_denied = resolved.admission_denied
                resolved = None
            elif event.reply is not None:
                reply_context = self._build_reply_context(
                    reply=event.reply,
                    bot_self_id=str(event.self_id),
                )
        elif (
            _bot is not None
            and reply_context is not None
            and self._should_refetch_reply_context(context=reply_context)
        ):
            read = await self._refetch_reply_context_by_message_id(
                bot=_bot,
                message_id=reply_context.message_id,
                group_id=group_id,
            )
            reply_context_refetched = True
            refetch_denied = read.admission_denied
            refetched_context = read.value
            if refetched_context is not None:
                reply_context = refetched_context

        if refetch_denied:
            # ADR-0012：chat.group_read 已被撤销——引用补取这一受治理平台读取
            # 未执行。debug 立即以显式准入拒绝终态安静退出：不读缓冲、不生成、
            # 不发群回执也不发私聊失败报告。
            refetched_context = None
            reply_context = None
            image_urls = None
            event = None
            return DebugReplyResult(
                reply="",
                reply_to_message_id=None,
                favorability_delta=None,
                favorability_reason=None,
                request_id=trace_id,
                admission_denied=True,
            )

        # 构造测试 MessageSchema
        message = MessageSchema(
            user_id=user_id,
            user_nickname=user_nickname,
            group_id=group_id,
            content=content,
            timestamp=time.time(),
            message_id=f"debug-{uuid.uuid4().hex[:8]}",
        )

        # === 读取已有缓冲（不 store_current，不写当前消息） ===
        recent_messages, _stored = await self._read_buffers(
            group_id=group_id,
            message=message,
            store_current=False,
        )

        # === 纯读取/生成核心 ===
        try:
            reply_result = await self._generate_reply_core(
                message=message,
                recent_messages=recent_messages,
                image_urls=image_urls,
                reply_context=reply_context,
                reply_context_requested=reply_context_requested,
                reply_context_refetched=reply_context_refetched,
                request_trace_id=trace_id,
                caller_is_superuser=caller_is_superuser,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if isinstance(exc, FinishedException):
                raise
            logger.warning(
                "[KomariChat] debug 回复生成失败: user={} error={}\n{}",
                user_id,
                exc,
                traceback.format_exc(),
            )
            if isinstance(
                exc, (ImageUnderstandingFailureError, ImageTransportTaskError)
            ):
                # The service has already closed task-owned bytes. Rebind this
                # frame's URL-bearing locals (including the raw inbound event
                # and the reference-resolution carrier) before the safe
                # exception unwinds.
                image_urls = None
                reply_context = None
                refetched_context = None
                resolved = None
                event = None
            raise
        return DebugReplyResult(
            reply=reply_result.content,
            reply_to_message_id=(
                reply_context.message_id if reply_context is not None else None
            ),
            favorability_delta=reply_result.favorability_delta,
            favorability_reason=reply_result.favorability_reason,
            request_id=trace_id,
            image_failure_summary=reply_result.image_failure_summary,
            admission_denied=reply_result.admission_denied,
        )
