"""Komari Chat - 群聊消息处理与 AI 聊天插件。"""

import asyncio
import uuid
from collections.abc import Callable, Coroutine
from contextlib import suppress
from types import SimpleNamespace
from typing import Any, cast

from nonebot import get_driver, logger, on_message
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent
from nonebot.plugin import PluginMetadata, require
from nonebot.typing import T_State

from komari_bot.decision.dispatch import (
    DecisionDispatch,
    DecisionDispatchUnavailableError,
)
from komari_bot.onebot.onebot_rules import group_message_rule

# 依赖插件
require("embedding_provider")
require("user_ban")
require("komari_context")
require("komari_memory")
require("komari_decision")
require("user_data")
require("group_admission")

from komari_bot.plugins import komari_context as context_plugin
from komari_bot.plugins import komari_memory as memory_plugin
from komari_bot.plugins import user_ban as user_ban_plugin
from komari_bot.plugins.group_admission import (
    AdmissionQualification,
    adjudicate,
)
from komari_bot.plugins.komari_chat.services.config_interface import get_config
from komari_bot.plugins.komari_decision import (
    get_decision_dispatch,
    get_decision_engine,
)

# 本插件的处理器与服务会传递性 import 上述依赖插件（user_data、
# komari_context 等），因此必须排在全部 ``require()`` 之后（ADR-0006）。
from .handlers.message_handler import (
    DebugReplyResult,
    MessageHandler,
    PendingReply,
    ReplyFailureInfo,
)
from .services import conversation_runtime
from .services.admission_gate import effect_business_admitted
from .services.conversation_flush import ConversationFlushOrchestrator
from .services.conversation_segment_store import (
    SEGMENT_SHUTDOWN_TIMEOUT_SECONDS,
    ConversationSegmentStore,
)
from .services.proactive_reservation import ProactiveReservationService
from .services.reply_delivery_onebot import (
    DeliveryRequest,
    OneBotReplySender,
    ReplyDeliveryResult,
)

__plugin_meta__ = PluginMetadata(
    name="小鞠聊天",
    description="群聊消息流程与 AI 聊天插件（依赖 Komari Memory）",
    usage="自动运行，无需命令",
)

matcher = on_message(rule=group_message_rule(), priority=10, block=False)

_handler: MessageHandler | None = None


class _ConversationFlushState:
    """记忆对话片段刷盘编排器的进程内生命周期状态（单一写入点）。"""

    def __init__(self) -> None:
        self.orchestrator: ConversationFlushOrchestrator | None = None
        self.components: tuple[Any, ...] | None = None
        self.worker_task: asyncio.Task[None] | None = None


_conversation_flush_state = _ConversationFlushState()


def _resolve_runtime_components() -> tuple[Any, Any, Any] | None:
    """Resolve the ordinary reply generation boundary.

    Reply generation needs recent context, the Hindsight caller, and the
    decision engine at this intermediate stage.
    """
    context_store = context_plugin.get_context_store()
    hindsight_memory = memory_plugin.get_hindsight_memory()
    decision_engine = get_decision_engine()
    if context_store is None or hindsight_memory is None or decision_engine is None:
        return None
    return context_store, hindsight_memory, decision_engine


def _get_or_build_handler() -> MessageHandler | None:
    """构建/复用消息处理器（同一 Redis / Memory / 判定引擎组合只建一次）。

    ADR-0026：处理器不再依赖回复履约工作流；主动回复预占服务由入口从同一
    上下文 Redis 客户端直接构建，发送窄接缝在 ``handle_group_message`` 内
    按当前 Bot 与事件注入。
    """
    global _handler  # noqa: PLW0603

    components = _resolve_runtime_components()
    if components is None:
        return None
    redis, hindsight_memory, decision_engine = components
    if (
        _handler is not None
        and _handler.decision_engine is decision_engine
        and _handler.redis is redis
        and _handler.hindsight_memory is hindsight_memory
    ):
        return _handler

    _handler = MessageHandler(
        redis=redis,
        hindsight_memory=hindsight_memory,
        proactive_reservation=ProactiveReservationService(redis.redis),
        decision_engine=decision_engine,
    )
    return _handler


def get_conversation_flush_orchestrator() -> ConversationFlushOrchestrator | None:
    """构建/复用记忆对话片段刷盘编排器（顶层窄接缝，未就绪返回 None）。

    只依赖 ``komari_context`` 持有的 Redis 客户端，不新建连接、不读取聊天
    配置；上下文 Redis 未就绪时安静返回 ``None``。已进入关闭流程时同样返回
    ``None`` 且不再重新构建：关闭竞态中的送达承诺因此转为重试，而不是写入
    一个已经收束的实例。
    """
    if conversation_runtime.conversation_flush_closing():
        return None
    context_store = context_plugin.get_context_store()
    if context_store is None:
        return None
    state = _conversation_flush_state
    components = (context_store,)
    if state.orchestrator is None or state.components != components:
        redis_client = getattr(context_store, "redis", None)
        if redis_client is None:
            return None
        state.orchestrator = ConversationFlushOrchestrator(
            store=ConversationSegmentStore(redis_client),
        )
        state.components = components
    conversation_runtime.set_conversation_flush_orchestrator(state.orchestrator)
    return state.orchestrator


async def _conversation_flush_worker() -> None:
    """记忆对话片段后台刷盘循环（固定扫描节奏 + 追加即时唤醒）。"""
    while True:
        orchestrator = get_conversation_flush_orchestrator()
        if orchestrator is None:
            # 上下文 Redis 未就绪或正在关闭：安静等待，不报错也不抢跑刷盘。
            await asyncio.sleep(5)
            continue
        try:
            await orchestrator.run_forever()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[KomariChat] 记忆对话片段刷盘循环失败")
            await asyncio.sleep(5)


async def _start_conversation_flush_worker() -> None:
    """启动单进程记忆对话片段刷盘任务（并清除上一轮关闭标记）。"""
    conversation_runtime.mark_conversation_flush_open()
    state = _conversation_flush_state
    if state.worker_task is None or state.worker_task.done():
        state.worker_task = asyncio.create_task(_conversation_flush_worker())


async def _stop_conversation_flush_worker() -> None:
    """先停止常规循环，再在预算内强制封口并尽力刷盘。"""
    state = _conversation_flush_state
    task = state.worker_task
    state.worker_task = None
    if task is not None:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    orchestrator = state.orchestrator
    state.orchestrator = None
    state.components = None
    conversation_runtime.clear_conversation_flush_orchestrator()
    if orchestrator is None:
        return
    await orchestrator.shutdown_flush(
        timeout_seconds=SEGMENT_SHUTDOWN_TIMEOUT_SECONDS
    )


driver = get_driver()
driver.on_startup(_start_conversation_flush_worker)
driver.on_shutdown(_stop_conversation_flush_worker)


async def _send_face_reaction(bot: Bot, event: GroupMessageEvent) -> None:
    """在开始生成回复时，对触发消息添加表情反应（提示“正在生成”）。"""
    config = get_config()
    if not config.face_reaction_enabled or not config.face_reaction_id:
        return

    try:
        await bot.call_api(
            "set_msg_emoji_like",
            message_id=event.message_id,
            emoji_id=config.face_reaction_id,
        )
    except Exception as e:
        logger.debug("[KomariChat] 表情反应发送失败: {}", e)


async def generate_debug_reply(
    *,
    group_id: str,
    user_id: str,
    user_nickname: str,
    content: str,
    bot: Bot | None = None,
    image_urls: list[str] | None = None,
    reply_context: Any = None,
    caller_is_superuser: bool = False,
    request_trace_id: str | None = None,
) -> DebugReplyResult:
    """debug 干跑回复生成：复用 ``_get_or_build_handler()`` 获取 handler，
    调用 ``generate_debug_reply()`` 执行纯读取/生成，不执行任何副作用。

    此 API 不检查聊天插件开关、群白名单或正常权限配置。
    底层依赖未初始化时抛出 RuntimeError。

    Args:
        group_id: 群 ID
        user_id: 命令发起者 ID
        user_nickname: 命令发起者昵称
        content: 测试文本
        bot: Bot 实例（可选）
        image_urls: 命令附图的 URL 列表
        reply_context: 引用消息上下文（ReplyContext），可为 None
        request_trace_id: 调试命令持有的请求 ID；缺省时生成既有风格 ID

    Returns:
        DebugReplyResult

    Raises:
        RuntimeError: 底层服务（Redis / Memory）未初始化
    """
    trace_id = request_trace_id or f"debug-reply-{uuid.uuid4().hex[:12]}"
    # TSK-225：chat.debug_public——debug 干跑的群公开输出（--public 摘要送达）
    # 前按该群裁决；受限时安静丢弃，不生成、不进入 LLM、不发生群公开输出。
    if not effect_business_admitted(group_id=group_id):
        return DebugReplyResult(
            reply="",
            reply_to_message_id=None,
            favorability_delta=None,
            favorability_reason=None,
            request_id=trace_id,
        )
    handler = _get_or_build_handler()
    if handler is None:
        raise RuntimeError(  # noqa: TRY003
            "KomariChat 底层服务未初始化（Redis 或 Hindsight Memory 未就绪），无法执行 debug reply。"
        )

    return await handler.generate_debug_reply(
        group_id=group_id,
        user_id=user_id,
        user_nickname=user_nickname,
        content=content,
        _bot=bot,
        image_urls=image_urls,
        reply_context=reply_context,
        caller_is_superuser=caller_is_superuser,
        request_trace_id=trace_id,
    )


def _build_send_reply(
    bot: Bot,
) -> Callable[[PendingReply], Coroutine[Any, Any, ReplyDeliveryResult | None]]:
    """构建本次分发的 OneBot 发送窄接缝（同步两态直发）。

    接缝只做两件事：发送前按当前策略对该群做一次 BUSINESS 裁决（受限时
    返回 ``None`` 表示安静丢弃，不发送、不复活），以及把载荷投影为发送
    边界消费的最小请求。平台异常细节由 ``OneBotReplySender`` 翻译为两态
    送达事实，不在接缝里旁路；发送载荷与引用目标全部投影自已生成回复，
    不依赖 matcher 的隐式事件上下文。
    """

    async def _send_reply(
        pending_reply: PendingReply,
    ) -> ReplyDeliveryResult | None:
        group_id = pending_reply.message.group_id
        # TSK-225：chat.reply_send——群回复送达前按该群裁决；受限时安静丢弃。
        if not effect_business_admitted(group_id=group_id):
            return None
        request = cast(
            "DeliveryRequest",
            SimpleNamespace(
                group_id=group_id,
                reply=pending_reply.reply,
                reply_to_message_id=pending_reply.reply_to_message_id,
            ),
        )
        return await OneBotReplySender(bot)(request)

    return _send_reply


async def _process_group_message(
    handler: MessageHandler,
    bot: Bot,
    event: GroupMessageEvent,
    *,
    decision_dispatch: DecisionDispatch,
    reply_allowed: bool,
) -> PendingReply | None:
    """调用消息处理器；未预期编排异常收敛为一次 process 阶段失败善后。

    发送失败已在处理器内以 ``stage="deliver"`` 完成善后，能逃到这里的是
    生成/发送之外未被隔离的编排异常，因此统一按 ``process`` 阶段上报一次。
    """
    try:
        return await handler.process_message(
            bot,
            event,
            on_reply_triggered=lambda: _send_face_reaction(bot, event),
            decision_dispatch=decision_dispatch,
            reply_allowed=reply_allowed,
            send_reply=_build_send_reply(bot),
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.exception("[KomariChat] 消息处理失败")
        await handler.report_reply_failure(
            bot=bot,
            event=event,
            failure=ReplyFailureInfo(
                stage="process",
                error_type=type(exc).__name__,
                summary=str(exc),
                request_trace_id=None,
                reaction_sent=False,
            ),
            reason=None,
        )
        return None


def _log_delivered_decision(
    handler: MessageHandler,
    pending_reply: PendingReply,
) -> None:
    """输出已送达回复的判定日志（尽力而为，不回流到失败善后）。

    非 None 的 ``pending_reply`` 只会在同步发送与三项后置动作全部成功之后
    返回；此后的判定日志失败只记安全诊断，绝不调用
    ``report_reply_failure``（那会把已送达误报为发送失败并二次发群）。
    """
    decision_payload = pending_reply.decision_payload
    log_decision = getattr(handler, "_log_decision", None)
    if decision_payload is None or not callable(log_decision):
        return
    try:
        log_decision(decision_payload)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning(
            "[KomariChat] 判定日志输出失败，已忽略（回复已送达）: error={}",
            type(exc).__name__,
        )


@matcher.handle()
async def handle_group_message(
    bot: Bot,
    event: GroupMessageEvent,
    state: T_State,
) -> None:
    """处理群聊消息。"""
    config = get_config()
    if not config.chat_enabled:
        return

    handler = _get_or_build_handler()
    if handler is None:
        logger.debug("[KomariChat] Hindsight Memory 未就绪，跳过消息处理")
        return

    group_id = getattr(event, "group_id", None)
    if not isinstance(group_id, int) or group_id <= 0:
        return
    if adjudicate([group_id]).qualification is not AdmissionQualification.BUSINESS:
        return

    # 入口门禁之后才创建本次分发的冻结判定请求；缺失载体或必需 OneBot 事实时
    # 故障关闭（不生成、不存储、不猜测身份），与无引擎的安全停止同向。
    try:
        decision_dispatch = get_decision_dispatch(bot, event, state)
    except DecisionDispatchUnavailableError:
        logger.debug("[KomariChat] 当前分发缺少可用判定载体，跳过消息处理")
        return

    try:
        reply_allowed = not await user_ban_plugin.is_event_banned(bot, event, "chat")
    except user_ban_plugin.BanServiceUnavailableError as error:
        logger.error("[KomariChat] 用户封禁存储不可用，按故障关闭压制回复：{}", error)
        reply_allowed = False

    pending_reply = await _process_group_message(
        handler,
        bot,
        event,
        decision_dispatch=decision_dispatch,
        reply_allowed=reply_allowed,
    )
    if pending_reply is None:
        return
    _log_delivered_decision(handler, pending_reply)


# 跨插件普通 import 只允许经本顶层暴露面（ADR-0006）：外部插件不得
# import 任意 komari_chat.* 子模块。
__all__ = ["generate_debug_reply"]
