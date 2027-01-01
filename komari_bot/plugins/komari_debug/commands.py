""".debug 命令处理器。

每个处理器在任何 DB/manager/history/LLM 调用之前执行 `await SUPERUSER(bot, event)`；
SUPERUSER 不放进 matcher 的 permission=/rule=。
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from nonebot import logger, on_command
from nonebot.adapters.onebot.v11 import (
    Bot,
    GroupMessageEvent,
    Message,
    MessageEvent,
    MessageSegment,
)
from nonebot.exception import FinishedException
from nonebot.params import CommandArg, Depends
from nonebot.permission import SUPERUSER

from komari_bot.onebot.onebot_messages import plain_text_message
from komari_bot.plugins.character_binding import get_binding_manager
from komari_bot.plugins.group_history_summary import (
    CapabilityNotSupportedError,
    HistoryIncompleteError,
    SummaryBusyError,
    SummaryGenerationError,
    SummaryServiceUnavailableError,
    SummaryTaskConfigError,
    execute_group_summary,
)
from komari_bot.plugins.komari_chat import generate_debug_reply
from komari_bot.plugins.komari_context import set_error_notify_enabled
from komari_bot.plugins.user_data import (
    get_user_favorability,
    set_user_favorability,
)

from .reporting import (
    DiagnosticDeliveryResult,
    build_and_send_diagnostic_report,
    group_business_admitted,
    send_group_text,
    send_private_message,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

FAVOR_MIN = 0
FAVOR_MAX = 400

HELP_TEXT = """🔧 Komari Debug 子命令：

.debug favor get <用户ID> — 查询好感度
.debug favor set <用户ID> <0-400> — 设置好感度
.debug bind set <用户ID> <角色名> — 设置当前群角色绑定
.debug bind del <用户ID> — 删除当前群角色名
.debug bind list [--public] — 查看当前群绑定（明细默认私聊）
.debug reply [--public] <测试文本> — 群聊干跑回复（完整报告默认私聊）
.debug summary [--public] <总结要求> — 群聊诊断总结（完整报告默认私聊）
.debug notify on|off — 切换回复失败 SUPERUSER 通知

--public 只向当前群额外展示二次脱敏摘要。"""


def _get_arg_text(args: Message = CommandArg()) -> str:
    return args.extract_plain_text().strip()


def _parse_user_id(raw: str) -> str | None:
    """解析用户 ID，必须为正整数。"""
    try:
        uid = int(raw.strip())
    except (ValueError, TypeError):
        return None
    if uid <= 0:
        return None
    return str(uid)


def _parse_favor_value(raw: str) -> int | None:
    """解析好感度值，必须为 0-400 的整数。"""
    try:
        val = int(raw.strip())
    except (ValueError, TypeError):
        return None
    if val < FAVOR_MIN or val > FAVOR_MAX:
        return None
    return val


def _extract_public_flag(arg_text: str) -> tuple[bool, str]:
    """提取仅允许位于参数开头的 --public 标志。"""
    normalized = arg_text.strip()
    if normalized == "--public":
        return True, ""
    prefix = "--public "
    if normalized.startswith(prefix):
        return True, normalized[len(prefix) :].strip()
    return False, normalized


def _build_group_receipt(
    *,
    request_id: str,
    succeeded: bool,
    private_delivered: bool,
    public_requested: bool,
    public_delivered: bool | None,
) -> str:
    """构建不含输入、输出、用户标识或异常正文的群内回执。"""
    lines = [
        "🔒 调试请求已处理",
        f"请求 ID: {request_id}",
        f"执行状态: {'成功' if succeeded else '失败'}",
        f"完整结果: {'已私聊' if private_delivered else '私聊投递失败'}",
    ]
    if public_requested:
        lines.append("公开脱敏摘要: " + ("已发送" if public_delivered else "发送失败"))
    return "\n".join(lines)


async def _deliver_debug_report(
    *,
    bot: Bot,
    event: GroupMessageEvent,
    request_id: str,
    result_type: str,
    succeeded: bool,
    public_requested: bool,
    error: str | None = None,
    final_result_info: Mapping[str, object] | None = None,
    private_artifact_delivered: bool = True,
) -> DiagnosticDeliveryResult:
    """投递私聊完整报告、可选公开摘要，并在获准群内发送安全回执。

    TSK-200：报告只按显式 ``request_id`` 渲染请求身份、状态、安全固定错误码
    与最终结果，不再接受采集器或累积诊断状态。

    TSK-265 / ADR-0012：调试报告是群触发业务结果。成功报告必须对目标群
    BUSINESS 裁决：受限时连私聊成功报告也不产生。真实技术失败的诊断属既有
    封闭运维类别（SUPERUSER 私聊），照常投递；群内回执同样逐次裁决，受限即
    正常丢弃。
    """
    group_id = int(event.group_id)
    if succeeded and not group_business_admitted(group_id):
        return DiagnosticDeliveryResult(
            private_delivered=False,
            public_delivered=None,
        )

    try:
        delivery = await build_and_send_diagnostic_report(
            bot=bot,
            user_id=int(event.user_id),
            request_id=request_id,
            result_type=result_type,
            succeeded=succeeded,
            error=error,
            final_result_info=final_result_info,
            public_group_id=group_id if public_requested else None,
        )
    except Exception as exc:
        logger.warning(
            "[KomariDebug] 诊断报告构建失败: request_id={} error_type={}",
            request_id,
            type(exc).__name__,
        )
        delivery = DiagnosticDeliveryResult(
            private_delivered=False,
            public_delivered=False if public_requested else None,
        )

    # 群回执是独立的不可分群输出：发送前再次按目标群裁决，受限即安静丢弃。
    if not group_business_admitted(group_id):
        return delivery

    private_delivered = delivery.private_delivered and private_artifact_delivered
    receipt = _build_group_receipt(
        request_id=request_id,
        succeeded=succeeded,
        private_delivered=private_delivered,
        public_requested=public_requested,
        public_delivered=delivery.public_delivered,
    )
    await send_group_text(bot, group_id, receipt)
    return delivery


async def _build_basic_command_result(
    *,
    bot: Bot,
    event: MessageEvent,
    request_id: str,
    succeeded: bool,
    private_text: str,
) -> Message:
    """基础调试命令在群内只返回回执，业务明细只发给 SUPERUSER 私聊。"""
    if not isinstance(event, GroupMessageEvent):
        return plain_text_message(private_text)
    private_delivered = await send_private_message(
        bot,
        int(event.user_id),
        f"请求 ID: {request_id}\n{private_text}",
    )
    return plain_text_message(
        _build_group_receipt(
            request_id=request_id,
            succeeded=succeeded,
            private_delivered=private_delivered,
            public_requested=False,
            public_delivered=None,
        )
    )


# ─── 根命令 .debug ──────────────────────────────────────────────

debug_root = on_command("debug", priority=5, block=True)


@debug_root.handle()
async def handle_debug_root(bot: Bot, event: MessageEvent) -> None:
    if not await SUPERUSER(bot, event):
        await debug_root.finish("❌ 仅限 SUPERUSER 使用")
    await debug_root.finish(HELP_TEXT)


# ─── .debug favor get ──────────────────────────────────────────

debug_favor_get = on_command(("debug", "favor", "get"), priority=2, block=True)


@debug_favor_get.handle()
async def handle_favor_get(
    bot: Bot,
    event: MessageEvent,
    arg_text: str = Depends(_get_arg_text),
) -> None:
    if not await SUPERUSER(bot, event):
        await debug_favor_get.finish("❌ 仅限 SUPERUSER 使用")

    user_id = _parse_user_id(arg_text)
    if user_id is None:
        await debug_favor_get.finish(
            "❌ 请提供有效的用户 ID（正整数）\n用法: .debug favor get <用户ID>"
        )

    request_id = f"debug-favor-get-{uuid.uuid4().hex[:12]}"
    try:
        favor = await get_user_favorability(user_id)
    except Exception as exc:
        logger.error(
            "[KomariDebug] favor get 失败: request_id={} error_type={}",
            request_id,
            type(exc).__name__,
        )
        private_text = "❌ 查询失败\n错误码: favor_get_failed"
        succeeded = False
    else:
        private_text = (
            f"📊 用户 {user_id} 好感度:\n"
            f"  数值: {favor.favorability}\n"
            f"  阶段: {favor.stage_name}（{favor.stage_index}/4）\n"
            f"  更新时间: {favor.updated_at}"
        )
        succeeded = True
    await debug_favor_get.finish(
        await _build_basic_command_result(
            bot=bot,
            event=event,
            request_id=request_id,
            succeeded=succeeded,
            private_text=private_text,
        )
    )


# ─── .debug favor set ──────────────────────────────────────────

debug_favor_set = on_command(("debug", "favor", "set"), priority=2, block=True)


@debug_favor_set.handle()
async def handle_favor_set(
    bot: Bot,
    event: MessageEvent,
    arg_text: str = Depends(_get_arg_text),
) -> None:
    if not await SUPERUSER(bot, event):
        await debug_favor_set.finish("❌ 仅限 SUPERUSER 使用")

    parts = arg_text.split(maxsplit=1)
    if len(parts) < 2:
        await debug_favor_set.finish(
            "❌ 参数不足\n用法: .debug favor set <用户ID> <0-400>"
        )

    user_id = _parse_user_id(parts[0])
    if user_id is None:
        await debug_favor_set.finish(
            "❌ 用户 ID 必须为正整数\n用法: .debug favor set <用户ID> <0-400>"
        )

    value = _parse_favor_value(parts[1])
    if value is None:
        await debug_favor_set.finish(
            f"❌ 好感度值必须为 {FAVOR_MIN}-{FAVOR_MAX} 的整数\n用法: .debug favor set <用户ID> <0-{FAVOR_MAX}>"
        )

    request_id = f"debug-favor-set-{uuid.uuid4().hex[:12]}"
    try:
        result = await set_user_favorability(user_id, value)
    except Exception as exc:
        logger.error(
            "[KomariDebug] favor set 失败: request_id={} error_type={}",
            request_id,
            type(exc).__name__,
        )
        private_text = "❌ 设置失败\n错误码: favor_set_failed"
        succeeded = False
    else:
        private_text = (
            f"✅ 用户 {user_id} 好感度已设置:\n"
            f"  before: {result.before}\n"
            f"  after:  {result.after}\n"
            f"  阶段:    {result.stage_name}（{result.stage_index}/4）\n"
            f"  更新时间: {result.updated_at}"
        )
        succeeded = True
    await debug_favor_set.finish(
        await _build_basic_command_result(
            bot=bot,
            event=event,
            request_id=request_id,
            succeeded=succeeded,
            private_text=private_text,
        )
    )


# ─── .debug bind set ───────────────────────────────────────────

debug_bind_set = on_command(("debug", "bind", "set"), priority=2, block=True)


@debug_bind_set.handle()
async def handle_debug_bind_set(
    bot: Bot,
    event: MessageEvent,
    arg_text: str = Depends(_get_arg_text),
) -> None:
    if not await SUPERUSER(bot, event):
        await debug_bind_set.finish("❌ 仅限 SUPERUSER 使用")
    if not isinstance(event, GroupMessageEvent):
        await debug_bind_set.finish("❌ .debug bind set 仅支持群聊")

    parts = arg_text.split(maxsplit=1)
    if len(parts) < 2:
        await debug_bind_set.finish(
            "❌ 参数不足\n用法: .debug bind set <用户ID> <角色名>"
        )

    user_id = _parse_user_id(parts[0])
    if user_id is None:
        await debug_bind_set.finish(
            "❌ 用户 ID 必须为正整数\n用法: .debug bind set <用户ID> <角色名>"
        )

    character_name = parts[1].strip()
    if not character_name:
        await debug_bind_set.finish(
            "❌ 角色名不能为空\n用法: .debug bind set <用户ID> <角色名>"
        )

    request_id = f"debug-bind-set-{uuid.uuid4().hex[:12]}"
    try:
        manager = get_binding_manager()
        await manager.set_group_character_name(
            str(event.group_id),
            user_id,
            character_name,
        )
    except Exception as exc:
        logger.error(
            "[KomariDebug] bind set 失败: request_id={} error_type={}",
            request_id,
            type(exc).__name__,
        )
        private_text = "❌ 设置绑定失败\n错误码: bind_set_failed"
        succeeded = False
    else:
        private_text = f"✅ 已为用户 {user_id} 设置角色绑定: {character_name}"
        succeeded = True
    await debug_bind_set.finish(
        await _build_basic_command_result(
            bot=bot,
            event=event,
            request_id=request_id,
            succeeded=succeeded,
            private_text=private_text,
        )
    )


# ─── .debug bind del ───────────────────────────────────────────

debug_bind_del = on_command(("debug", "bind", "del"), priority=2, block=True)


@debug_bind_del.handle()
async def handle_debug_bind_del(
    bot: Bot,
    event: MessageEvent,
    arg_text: str = Depends(_get_arg_text),
) -> None:
    if not await SUPERUSER(bot, event):
        await debug_bind_del.finish("❌ 仅限 SUPERUSER 使用")
    if not isinstance(event, GroupMessageEvent):
        await debug_bind_del.finish("❌ .debug bind del 仅支持群聊")

    user_id = _parse_user_id(arg_text)
    if user_id is None:
        await debug_bind_del.finish(
            "❌ 请提供有效的用户 ID（正整数）\n用法: .debug bind del <用户ID>"
        )

    request_id = f"debug-bind-del-{uuid.uuid4().hex[:12]}"
    try:
        manager = get_binding_manager()
        success = await manager.clear_group_character_name(
            str(event.group_id),
            user_id,
        )
    except Exception as exc:
        logger.error(
            "[KomariDebug] bind del 失败: request_id={} error_type={}",
            request_id,
            type(exc).__name__,
        )
        private_text = "❌ 删除绑定失败\n错误码: bind_delete_failed"
        succeeded = False
    else:
        private_text = (
            f"✅ 已删除用户 {user_id} 的角色绑定"
            if success
            else f"⚠️ 用户 {user_id} 没有角色绑定"
        )
        succeeded = True
    await debug_bind_del.finish(
        await _build_basic_command_result(
            bot=bot,
            event=event,
            request_id=request_id,
            succeeded=succeeded,
            private_text=private_text,
        )
    )


# ─── .debug bind list ──────────────────────────────────────────

debug_bind_list = on_command(("debug", "bind", "list"), priority=2, block=True)


@debug_bind_list.handle()
async def handle_debug_bind_list(
    bot: Bot,
    event: MessageEvent,
    arg_text: str = Depends(_get_arg_text),
) -> None:
    if not await SUPERUSER(bot, event):
        await debug_bind_list.finish("❌ 仅限 SUPERUSER 使用")
    if not isinstance(event, GroupMessageEvent):
        await debug_bind_list.finish("❌ .debug bind list 仅支持群聊")

    public_requested, remaining = _extract_public_flag(arg_text)
    if remaining:
        await debug_bind_list.finish("❌ 参数过多\n用法: .debug bind list [--public]")
    if public_requested and not isinstance(event, GroupMessageEvent):
        await debug_bind_list.finish("❌ --public 仅可在群聊中使用")

    request_id = f"debug-bind-list-{uuid.uuid4().hex[:12]}"

    try:
        manager = get_binding_manager()
        bindings = manager.list_onebot_group_bindings(group_id=str(event.group_id))
    except Exception as exc:
        logger.error(
            "[KomariDebug] bind list 失败: request_id={} error_type={}",
            request_id,
            type(exc).__name__,
        )
        if not isinstance(event, GroupMessageEvent):
            await debug_bind_list.finish(
                plain_text_message("❌ 查询绑定列表失败\n错误码: bind_list_failed")
            )
        private_delivered = await send_private_message(
            bot,
            int(event.user_id),
            f"❌ 查询绑定列表失败\n请求 ID: {request_id}\n错误码: bind_list_failed",
        )
        receipt = _build_group_receipt(
            request_id=request_id,
            succeeded=False,
            private_delivered=private_delivered,
            public_requested=public_requested,
            public_delivered=False if public_requested else None,
        )
        await debug_bind_list.finish(plain_text_message(receipt))

    if bindings:
        lines = ["📋 全部角色绑定:"]
        for uid, name in sorted(bindings.items(), key=lambda item: item[0]):
            lines.append(f"  {uid}: {name}")
        private_text = "\n".join(lines)
    else:
        private_text = "📋 当前没有任何角色绑定"

    private_delivered = await send_private_message(
        bot,
        int(event.user_id),
        f"请求 ID: {request_id}\n{private_text}",
    )
    receipt = _build_group_receipt(
        request_id=request_id,
        succeeded=True,
        private_delivered=private_delivered,
        public_requested=public_requested,
        public_delivered=True if public_requested else None,
    )
    if public_requested:
        receipt += f"\n公开摘要: 共 {len(bindings)} 条绑定，明细已隐藏"
    await debug_bind_list.finish(plain_text_message(receipt))


# ─── .debug reply ──────────────────────────────────────────────

debug_reply = on_command(("debug", "reply"), priority=2, block=True)


@debug_reply.handle()
async def handle_debug_reply(
    bot: Bot,
    event: MessageEvent,
    arg_text: str = Depends(_get_arg_text),
) -> None:
    if not await SUPERUSER(bot, event):
        await debug_reply.finish("❌ 仅限 SUPERUSER 使用")

    if not isinstance(event, GroupMessageEvent):
        await debug_reply.finish("❌ .debug reply 仅支持群聊")

    public_requested, debug_content = _extract_public_flag(arg_text)
    if not debug_content:
        await debug_reply.finish(
            "❌ 请提供测试文本\n用法: .debug reply [--public] <测试文本>"
        )

    group_id = str(event.group_id)
    user_id = str(event.user_id)
    user_nickname = (
        str(event.sender.card or event.sender.nickname).strip()
        if (event.sender.card or event.sender.nickname)
        else user_id
    )

    request_trace_id = f"debug-reply-{uuid.uuid4().hex[:12]}"

    try:
        result = await generate_debug_reply(
            group_id=group_id,
            user_id=user_id,
            user_nickname=user_nickname,
            content=debug_content,
            bot=bot,
            event=event,
            caller_is_superuser=True,
            request_trace_id=request_trace_id,
        )
    except FinishedException:
        raise
    except Exception as exc:
        logger.error(
            "[KomariDebug] debug reply 执行失败: request_id={} error_type={}",
            request_trace_id,
            type(exc).__name__,
        )
        await _deliver_debug_report(
            bot=bot,
            event=event,
            request_id=request_trace_id,
            result_type="reply",
            succeeded=False,
            public_requested=public_requested,
            error="debug_reply_failed",
        )
        return

    if result.admission_denied:
        # ADR-0012：群准入拒绝是正常控制流。受限群零群回执、零私聊成功
        # 报告、零公开脱敏摘要；也不当作执行失败补发诊断。
        return

    reply_text = result.reply or "(无回复内容)"
    favor_delta_str = (
        f"好感度变化: {result.favorability_delta:+d}"
        if result.favorability_delta is not None
        else "好感度变化: 无"
    )
    if result.favorability_reason:
        favor_delta_str += f"（{result.favorability_reason}）"

    final_result_info: dict[str, object] = {
        "reply_text": reply_text,
        "favorability_delta": favor_delta_str,
        "reply_to_message_id": result.reply_to_message_id,
    }
    image_failure_summary = result.image_failure_summary
    if image_failure_summary is not None:
        # TSK-196/TSK-200：图片理解失败的安全汇总只进入私聊诊断的可渲染
        # 白名单字段（模式/阶段/失败数量），不含 URL、base64 或视觉正文。
        final_result_info["image_failure_mode"] = image_failure_summary.mode
        final_result_info["image_failure_stages"] = (
            ", ".join(image_failure_summary.stages) or "-"
        )
        final_result_info["image_failed_count"] = image_failure_summary.failed_images

    await _deliver_debug_report(
        bot=bot,
        event=event,
        request_id=result.request_id,
        result_type="reply",
        succeeded=True,
        public_requested=public_requested,
        final_result_info=final_result_info,
    )


# ─── .debug summary ────────────────────────────────────────────

debug_summary = on_command(("debug", "summary"), priority=2, block=True)


#: 顶层总结业务异常 → 封闭安全错误码（不含异常正文或内部错误码）。
_SUMMARY_ERROR_CODES: tuple[tuple[type[Exception], str], ...] = (
    (SummaryBusyError, "summary_busy"),
    (CapabilityNotSupportedError, "capability_not_supported"),
    (HistoryIncompleteError, "history_incomplete"),
    (SummaryServiceUnavailableError, "summary_service_unavailable"),
    (SummaryTaskConfigError, "invalid_summary_task_config"),
    (SummaryGenerationError, "summary_generation_failed"),
)


def _summary_error_code(exc: Exception) -> str:
    """把顶层总结业务异常映射为封闭的安全错误码（不含异常正文）。"""
    for error_type, code in _SUMMARY_ERROR_CODES:
        if isinstance(exc, error_type):
            return code
    return "debug_summary_failed"


@debug_summary.handle()
async def handle_debug_summary(
    bot: Bot,
    event: MessageEvent,
    arg_text: str = Depends(_get_arg_text),
) -> None:
    if not await SUPERUSER(bot, event):
        await debug_summary.finish("❌ 仅限 SUPERUSER 使用")

    if not isinstance(event, GroupMessageEvent):
        await debug_summary.finish("❌ .debug summary 仅支持群聊")

    public_requested, summary_request = _extract_public_flag(arg_text)
    if not summary_request:
        await debug_summary.finish(
            "❌ 请提供总结要求\n用法: .debug summary [--public] <总结要求>"
        )

    request_trace_id = f"debug-summary-{uuid.uuid4().hex[:12]}"
    group_id = str(event.group_id)

    try:
        # 顶层入口缺省自行读取本插件动态配置，调试命令不再自建配置管理器。
        result = await execute_group_summary(
            bot=bot,
            group_id=group_id,
            bot_self_id=str(bot.self_id),
            user_request=summary_request,
            request_trace_id=request_trace_id,
        )
    except FinishedException:
        raise
    except (
        SummaryBusyError,
        CapabilityNotSupportedError,
        HistoryIncompleteError,
        SummaryServiceUnavailableError,
        SummaryTaskConfigError,
        SummaryGenerationError,
    ) as exc:
        logger.error(
            "[KomariDebug] debug summary 业务失败: request_id={} code={}",
            request_trace_id,
            type(exc).__name__,
        )
        await _deliver_debug_report(
            bot=bot,
            event=event,
            request_id=request_trace_id,
            result_type="summary",
            succeeded=False,
            public_requested=public_requested,
            error=_summary_error_code(exc),
        )
        return
    except Exception as exc:
        logger.error(
            "[KomariDebug] debug summary 执行失败: request_id={} error_type={}",
            request_trace_id,
            type(exc).__name__,
        )
        await _deliver_debug_report(
            bot=bot,
            event=event,
            request_id=request_trace_id,
            result_type="summary",
            succeeded=False,
            public_requested=public_requested,
            error="debug_summary_failed",
        )
        return

    if result.admission_denied:
        # ADR-0012：准入拒绝终态。受限群零私聊图片、零私聊诊断报告、零群
        # 回执、零公开摘要，也不伪装成生成技术失败。
        return

    image_delivered = True
    if result.image_base64:
        image_pages = result.image_pages_base64 or (result.image_base64,)
        for image_page in image_pages:
            # ADR-0012：私聊逐页图片同样是受治理瞬时效果。每页发送前按目标群
            # 同步裁决一次（与 send 之间不插入其它 await）；撤销即停止剩余页并
            # 完全静默退出，不补发私聊报告、不发群回执、不发公开摘要。
            if not group_business_admitted(int(event.group_id)):
                return
            page_delivered = await send_private_message(
                bot,
                int(event.user_id),
                MessageSegment.image(file=f"base64://{image_page}"),
            )
            image_delivered = image_delivered and page_delivered
        if not image_delivered:
            logger.warning(
                "[KomariDebug] 总结图片私聊投递失败: request_id={}",
                request_trace_id,
            )

    final_result_info: dict[str, object] = {
        "filtered_message_count": result.filtered_message_count,
        "filter_label": result.filter_label,
        "time_range": result.time_range,
        "image_page_count": str(
            len(result.image_pages_base64) or int(bool(result.image_base64))
        ),
        "image_truncated": str(bool(result.image_truncated)),
    }
    history_fetch = result.history_fetch
    if history_fetch is not None:
        final_result_info.update(
            {
                "history_status": str(history_fetch.status),
                "history_coverage_ratio": f"{history_fetch.coverage_ratio:.2%}",
                "history_completed_batches": str(history_fetch.completed_batches),
                "history_failed_batch": str(history_fetch.failed_batch or ""),
            }
        )

    await _deliver_debug_report(
        bot=bot,
        event=event,
        request_id=request_trace_id,
        result_type="summary",
        succeeded=True,
        public_requested=public_requested,
        final_result_info=final_result_info,
        private_artifact_delivered=image_delivered,
    )


# ─── .debug notify ─────────────────────────────────────────────

debug_notify = on_command(("debug", "notify"), priority=2, block=True)


@debug_notify.handle()
async def handle_debug_notify(
    bot: Bot,
    event: MessageEvent,
    arg_text: str = Depends(_get_arg_text),
) -> None:
    if not await SUPERUSER(bot, event):
        await debug_notify.finish("❌ 仅限 SUPERUSER 使用")

    arg = arg_text.strip().lower()
    if arg not in {"on", "off"}:
        await debug_notify.finish("❌ 用法: .debug notify on|off")

    enabled = arg == "on"
    try:
        # 共享上下文配置的唯一写入面在 komari_context 顶层暴露面（ADR-0006）。
        current = await set_error_notify_enabled(enabled=enabled)
    except Exception as exc:
        logger.error(
            "[KomariDebug] notify 切换失败: error_type={}",
            type(exc).__name__,
        )
        await debug_notify.finish("❌ 切换失败\n错误码: notify_toggle_failed")

    await debug_notify.finish(
        f"✅ 回复失败 SUPERUSER 通知已{'开启' if current else '关闭'}"
    )
