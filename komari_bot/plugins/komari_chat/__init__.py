"""Komari Chat - 群聊消息处理与 AI 聊天插件。"""

import asyncio
import uuid
from contextlib import suppress
from types import SimpleNamespace
from typing import Any, cast

from nonebot import get_bots, get_driver, logger, on_message
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent
from nonebot.plugin import PluginMetadata, require
from nonebot.typing import T_State

from komari_bot.db.orm_connection import get_shared_orm_connection_pool
from komari_bot.decision.dispatch import DecisionDispatchUnavailableError
from komari_bot.onebot.onebot_rules import group_message_rule

from .handlers.message_handler import (
    DebugReplyResult,
    MessageHandler,
    PendingReply,
    ReplyFailureInfo,
)
from .reply_fulfillment_ops_errors import (
    ReplyFulfillmentOpsConflictError,
    ReplyFulfillmentOpsNotFoundError,
    ReplyFulfillmentOpsValidationError,
)
from .services import conversation_runtime
from .services.admission_gate import effect_business_admitted
from .services.conversation_flush import ConversationFlushOrchestrator
from .services.conversation_segment_store import (
    SEGMENT_SHUTDOWN_TIMEOUT_SECONDS,
    ConversationSegmentStore,
)
from .services.proactive_reservation import ProactiveReservationService
from .services.reply_delivery_onebot import DeliveryRequest, OneBotReplySender
from .services.reply_fulfillment_ops import (
    ReplyFulfillmentOpsService,
    build_reply_fulfillment_ops_service,
)
from .services.reply_fulfillment_workflow import (
    ReplyFulfillmentWorkflow,
    ReplySender,
    build_reply_fulfillment_workflow,
)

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
from komari_bot.plugins import user_data as user_data_plugin
from komari_bot.plugins.group_admission import (
    AdmissionQualification,
    adjudicate,
)
from komari_bot.plugins.komari_chat.services.config_interface import get_config


def _get_reply_fulfillment_config() -> Any:
    """Read fulfillment policy from its chat config owner."""
    config = get_config()
    return SimpleNamespace(
        proactive_cooldown=config.proactive_cooldown,
        reply_fulfillment_lease_seconds=config.reply_fulfillment_lease_seconds,
        reply_fulfillment_max_attempts=config.reply_fulfillment_max_attempts,
        reply_fulfillment_retry_base_seconds=config.reply_fulfillment_retry_base_seconds,
        reply_fulfillment_retry_max_seconds=config.reply_fulfillment_retry_max_seconds,
        reply_fulfillment_batch_size=config.reply_fulfillment_batch_size,
        reply_fulfillment_tombstone_retention_days=(
            config.reply_fulfillment_tombstone_retention_days
        ),
        reply_fulfillment_freshness_seconds=(
            config.reply_fulfillment_freshness_seconds
        ),
    )


from komari_bot.plugins.komari_decision import (
    get_decision_dispatch,
    get_decision_engine,
)

__plugin_meta__ = PluginMetadata(
    name="小鞠聊天",
    description="群聊消息流程与 AI 聊天插件（依赖 Komari Memory）",
    usage="自动运行，无需命令",
)

matcher = on_message(rule=group_message_rule(), priority=10, block=False)

_handler: MessageHandler | None = None
_handler_workflow: ReplyFulfillmentWorkflow | None = None
_reply_fulfillment: ReplyFulfillmentWorkflow | None = None
_reply_fulfillment_components: tuple[Any, Any, Any] | None = None
_reply_fulfillment_ops: ReplyFulfillmentOpsService | None = None
_reply_fulfillment_ops_components: tuple[Any, Any] | None = None
_reply_fulfillment_worker_task: asyncio.Task[None] | None = None
_conversation_flush: ConversationFlushOrchestrator | None = None
_conversation_flush_components: tuple[Any, ...] | None = None
_conversation_flush_worker_task: asyncio.Task[None] | None = None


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


def _resolve_fulfillment_components() -> tuple[Any, Any] | None:
    """Resolve the fulfillment boundary without old-memory/decision readiness.

    Fulfillment recovery and ops need only the context Redis store and the
    nonebot-plugin-orm shared engine.
    """
    context_store = context_plugin.get_context_store()
    if context_store is None:
        return None
    return context_store, get_shared_orm_connection_pool()


def _resolve_reply_fulfillment_components() -> tuple[Any, Any, Any] | None:
    """Resolve delivery plus the shared Hindsight caller for the commitment.

    The caller may still be ``None`` while the memory plugin starts; the
    workflow keeps the obligation and never fabricates a successful write.
    """
    components = _resolve_fulfillment_components()
    if components is None:
        return None
    return *components, memory_plugin.get_hindsight_memory()


def _resolve_ops_components() -> tuple[Any, Any] | None:
    """履约运维的窄运行时边界：只依赖 PostgreSQL 与 Redis。"""
    return _resolve_fulfillment_components()


def _get_or_build_handler() -> MessageHandler | None:
    global _handler, _handler_workflow  # noqa: PLW0603

    components = _resolve_runtime_components()
    if components is None:
        return None
    redis, hindsight_memory, decision_engine = components
    if (
        _handler is not None
        and _handler.decision_engine is decision_engine
        and _handler.redis is redis
        and _handler.hindsight_memory is hindsight_memory
        and _handler_workflow is _reply_fulfillment
        and _reply_fulfillment is not None
    ):
        return _handler

    workflow = _get_or_build_reply_fulfillment()
    if workflow is None:
        return None

    if (
        _handler is None
        or _handler_workflow is not workflow
        or _handler.decision_engine is not decision_engine
        or _handler.redis is not redis
        or _handler.hindsight_memory is not hindsight_memory
    ):
        _handler = MessageHandler(
            redis=redis,
            hindsight_memory=hindsight_memory,
            reply_fulfillment=workflow,
            proactive_reservation=workflow.proactive_reservation,
            decision_engine=decision_engine,
        )
        _handler_workflow = workflow
    return _handler


def _get_recovery_senders() -> dict[tuple[str, str], ReplySender]:
    """按当前在线 Bot 建立恢复 sender 映射（精确身份匹配）。

    恢复只允许冻结时的原 ``bot_self_id`` + ``adapter_name`` 精确匹配
    的在线 Bot 领取；sender 直接使用 ``bot.call_api``，不依赖 matcher
    的隐式事件上下文。
    """
    return {
        (str(bot.self_id), str(bot.type)): cast("ReplySender", OneBotReplySender(bot))
        for bot in get_bots().values()
    }


def _get_or_build_reply_fulfillment() -> ReplyFulfillmentWorkflow | None:
    """构建并缓存回复履约工作流及其私有持久化 adapter。"""
    global _reply_fulfillment, _reply_fulfillment_components  # noqa: PLW0603

    components = _resolve_reply_fulfillment_components()
    if components is None:
        return None
    redis, pg_pool, hindsight_memory = components

    current_components = _reply_fulfillment_components
    same_components = current_components is not None and all(
        current is actual
        for current, actual in zip(current_components, components, strict=True)
    )
    if _reply_fulfillment is None or not same_components:
        redis_client = redis.redis
        proactive_reservation = ProactiveReservationService(redis_client)
        _reply_fulfillment = build_reply_fulfillment_workflow(
            pg_pool=pg_pool,
            redis=redis,
            proactive_reservation=proactive_reservation,
            user_data=user_data_plugin,
            config_getter=_get_reply_fulfillment_config,
            recovery_senders_getter=_get_recovery_senders,
            bots_provider=get_bots,
            superusers_provider=_get_superusers,
            hindsight_memory=hindsight_memory,
        )
        _reply_fulfillment_components = components
    return _reply_fulfillment


def _get_superusers() -> set[str]:
    """当前配置声明的 SUPERUSERS（告警私聊收件人）。"""
    return set(get_driver().config.superusers)


def get_reply_fulfillment_ops_service() -> ReplyFulfillmentOpsService | None:
    """顶层窄 seam：向管理插件提供履约运维服务，不暴露内部 adapter。

    只操作新父子表（不读取旧 outbox、不做双读双写），也不启动或唤醒
    任何 worker；只依赖 PostgreSQL 与 Redis，判定引擎故障不拖垮运维；
    依赖未就绪时返回 None，由管理 API 翻译为 503。
    """
    global _reply_fulfillment_ops, _reply_fulfillment_ops_components  # noqa: PLW0603

    components = _resolve_ops_components()
    if components is None:
        return None
    redis, pg_pool = components

    current_components = _reply_fulfillment_ops_components
    same_components = current_components is not None and all(
        current is actual
        for current, actual in zip(current_components, components, strict=True)
    )
    if _reply_fulfillment_ops is None or not same_components:
        redis_client = redis.redis
        _reply_fulfillment_ops = build_reply_fulfillment_ops_service(
            pg_pool=pg_pool,
            redis_client=redis_client,
        )
        _reply_fulfillment_ops_components = components
    return _reply_fulfillment_ops


def get_conversation_flush_orchestrator() -> ConversationFlushOrchestrator | None:
    """构建/复用记忆对话片段刷盘编排器（顶层窄接缝，未就绪返回 None）。

    只依赖 ``komari_context`` 持有的 Redis 客户端与 Hindsight 调用侧，不新
    建连接、不读取聊天配置；上下文 Redis 未就绪时安静返回 ``None``。
    """
    global _conversation_flush, _conversation_flush_components  # noqa: PLW0603

    context_store = context_plugin.get_context_store()
    if context_store is None:
        return None
    components = (context_store,)
    if _conversation_flush is None or _conversation_flush_components != components:
        redis_client = getattr(context_store, "redis", None)
        if redis_client is None:
            return None
        _conversation_flush = ConversationFlushOrchestrator(
            store=ConversationSegmentStore(redis_client),
        )
        _conversation_flush_components = components
    conversation_runtime.set_conversation_flush_orchestrator(_conversation_flush)
    return _conversation_flush


async def _conversation_flush_worker() -> None:
    """记忆对话片段后台刷盘循环（固定扫描节奏 + 追加即时唤醒）。"""
    while True:
        orchestrator = get_conversation_flush_orchestrator()
        if orchestrator is None:
            # 上下文 Redis 未就绪：安静等待，不报错也不抢跑刷盘。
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
    """启动单进程记忆对话片段刷盘任务。"""
    global _conversation_flush_worker_task  # noqa: PLW0603
    if (
        _conversation_flush_worker_task is None
        or _conversation_flush_worker_task.done()
    ):
        _conversation_flush_worker_task = asyncio.create_task(
            _conversation_flush_worker()
        )


async def _stop_conversation_flush_worker() -> None:
    """先停止常规循环，再在预算内强制封口并尽力刷盘。"""
    global _conversation_flush_worker_task, _conversation_flush  # noqa: PLW0603
    global _conversation_flush_components  # noqa: PLW0603

    task = _conversation_flush_worker_task
    _conversation_flush_worker_task = None
    if task is not None:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    orchestrator = _conversation_flush
    conversation_runtime.clear_conversation_flush_orchestrator()
    _conversation_flush = None
    _conversation_flush_components = None
    if orchestrator is None:
        return
    await orchestrator.shutdown_flush(
        timeout_seconds=SEGMENT_SHUTDOWN_TIMEOUT_SECONDS
    )


async def _reply_fulfillment_worker() -> None:
    """周期恢复中断的回复履约：发送前恢复、承诺推进、告警与小时级清理。"""
    while True:
        try:
            workflow = _get_or_build_reply_fulfillment()
            if workflow is not None:
                await workflow.recover_pending()
            interval = get_config().reply_fulfillment_worker_interval_seconds
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[KomariChat] 回复履约后台轮询失败")
            interval = 5
        await asyncio.sleep(max(1, interval))


async def _start_reply_fulfillment_worker() -> None:
    """启动单进程回复履约轮询任务。"""
    global _reply_fulfillment_worker_task  # noqa: PLW0603
    if _reply_fulfillment_worker_task is None or _reply_fulfillment_worker_task.done():
        _reply_fulfillment_worker_task = asyncio.create_task(
            _reply_fulfillment_worker()
        )


async def _stop_reply_fulfillment_worker() -> None:
    """停止回复履约轮询任务并等待退出。"""
    global _reply_fulfillment_worker_task  # noqa: PLW0603
    task = _reply_fulfillment_worker_task
    _reply_fulfillment_worker_task = None
    if task is None:
        return
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task


driver = get_driver()
driver.on_startup(_start_reply_fulfillment_worker)
driver.on_startup(_start_conversation_flush_worker)
driver.on_shutdown(_stop_conversation_flush_worker)
driver.on_shutdown(_stop_reply_fulfillment_worker)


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


@matcher.handle()
async def handle_group_message(  # noqa: PLR0911 - 每个入口门禁都是独立的安全停止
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

    pending_reply: PendingReply | None = None
    try:
        pending_reply = await handler.process_message(
            bot,
            event,
            on_reply_triggered=lambda: _send_face_reaction(bot, event),
            decision_dispatch=decision_dispatch,
            reply_allowed=reply_allowed,
        )
        if pending_reply is None:
            return

        workflow = _get_or_build_reply_fulfillment()
        if workflow is None:
            msg = "KomariChat 回复履约工作流未初始化"
            raise RuntimeError(msg)  # noqa: TRY301

        async def _send_reply(actual_pending_reply: Any) -> object:
            """用 OneBot 窄边界发送，统一富文本/纯文本降级与三态翻译。

            发送载荷投影自履约冻结的群与引用目标，不依赖 matcher 的
            隐式事件上下文；平台异常细节由边界翻译，不在此旁路。
            TSK-225：chat.reply_send——群回复送达前按该群裁决；受限时安静
            丢弃已准备回复（未送达身份/预占终止），不发送、不复活。
            """
            if not effect_business_admitted(
                group_id=actual_pending_reply.message.group_id
            ):
                return None
            request = cast(
                "DeliveryRequest",
                SimpleNamespace(
                    group_id=actual_pending_reply.message.group_id,
                    reply=actual_pending_reply.reply,
                    reply_to_message_id=actual_pending_reply.reply_to_message_id,
                ),
            )
            # 送达前一瞬再次按当前策略裁决（阶段屏障）；已准备载荷允许解码，
            # 但受限时绝不真正发出不可逆群消息。
            if not effect_business_admitted(
                group_id=actual_pending_reply.message.group_id
            ):
                return None
            return await OneBotReplySender(bot)(request)

        fulfilled = await workflow.fulfill(
            pending_reply,
            send_reply=_send_reply,
        )
        if fulfilled is False:
            return
        decision_payload = getattr(pending_reply, "decision_payload", None)
        log_decision = getattr(handler, "_log_decision", None)
        if decision_payload is not None and callable(log_decision):
            log_decision(decision_payload)
    except Exception as exc:
        logger.exception("[KomariChat] 消息处理失败")
        # 失败善后：reaction_sent 以 PendingReply 字段为真源（生成前是否贴出表情）；
        # 回复未送达时补发群内错误文本，所有未处理异常均通知 SUPERUSER
        await handler.report_reply_failure(
            bot=bot,
            event=event,
            failure=ReplyFailureInfo(
                stage="deliver" if pending_reply is not None else "process",
                error_type=type(exc).__name__,
                summary=str(exc),
                request_trace_id=(
                    pending_reply.request_trace_id
                    if pending_reply is not None
                    else None
                ),
                reaction_sent=(
                    pending_reply.reaction_sent if pending_reply is not None else False
                ),
            ),
            reason=pending_reply.reason if pending_reply is not None else None,
        )


# 跨插件普通 import 只允许经本顶层暴露面（ADR-0006）：外部插件不得
# import 任意 komari_chat.* 子模块。
__all__ = [
    "ReplyFulfillmentOpsConflictError",
    "ReplyFulfillmentOpsNotFoundError",
    "ReplyFulfillmentOpsValidationError",
    "generate_debug_reply",
    "get_reply_fulfillment_ops_service",
]
