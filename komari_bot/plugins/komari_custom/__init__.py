"""群成员知识库提案插件。

本模块只保留 OneBot 命令 / 通知 / 调度适配：提案发布、投票同步、采纳与周期
恢复的全部状态机语义，以及每个不可分业务效果前的准入裁决，都由单一深层模块
``workflow.ProposalWorkflow`` 拥有。
"""

from __future__ import annotations

from typing import cast

from nonebot import get_bots, get_driver, logger, on_command, on_notice
from nonebot.adapters.onebot.v11 import (
    ActionFailed,
    Bot,
    GroupMessageEvent,
    Message,
    NoticeEvent,
)
from nonebot.exception import FinishedException
from nonebot.params import Command, CommandArg
from nonebot.plugin import PluginMetadata, require

require("nonebot_plugin_apscheduler")

from apscheduler.jobstores.base import JobLookupError
from nonebot_plugin_apscheduler import scheduler

from komari_bot.db.orm_config import is_orm_database_url_configured
from komari_bot.llm.content_budget import (
    QUERY_TEXT_BUDGET,
    ContentValidationError,
    normalize_required_text,
)
from komari_bot.onebot.onebot_messages import plain_text_message

from .config_schema import DynamicConfigSchema

__plugin_meta__ = PluginMetadata(
    name="komari-custom",
    description="群成员知识库提案与投票采纳插件",
    usage="""
此命令用于发起追加写入知识库公投。
.custom new [标题] 发起知识库提案(可不输入标题，后续引导流程会要求再次输入)
.custom append <文本> 向当前标题/正文追加内容，默认换行追加，标题不支持换行
.custom confirm 确认修改并推进标题、正文、最终发布三阶段
.custom replace <旧文本> <新文本> 替换当前字段，或只传一个参数全量替换
.custom undo 撤销上次编辑
.custom del [文本] 删除当前字段文本，不传则清空
.custom cancel 取消编辑
.custom status 查看当前编辑状态
.custom list [页码] 查看本群提案
.custom show <序号|标题关键词> 查看提案详情
""",
    config=DynamicConfigSchema,
)

require("config_manager")
require("komari_knowledge")
require("character_binding")
require("group_admission")

from komari_bot.plugins import character_binding
from komari_bot.plugins import config_manager as config_manager_plugin
from komari_bot.plugins import komari_knowledge as knowledge_plugin

from .models import Proposal, SessionData  # noqa: TC001
from .proposal_repository import ProposalRepository
from .session_manager import CustomSessionManager, split_replace_args
from .workflow import (
    KnowledgeWriter,
    ProposalPublicationDraft,
    ProposalPublicationError,
    ProposalPublicationInProgressError,
    ProposalPublicationReconciliationRequiredError,
    ProposalWorkflow,
    build_publication_key,
)

config_manager = config_manager_plugin.get_config_manager(
    "komari_custom", DynamicConfigSchema
)
repository = ProposalRepository()
custom_sessions = CustomSessionManager(config_manager)
proposal_workflow = ProposalWorkflow(
    repository=repository,
    sessions=custom_sessions,
    config_reader=config_manager,
    knowledge=cast("KnowledgeWriter", knowledge_plugin),
)

driver = get_driver()
APPROVAL_RECOVERY_JOB_ID = "komari_custom_approval_recovery"

custom = on_command("custom", priority=10, block=True)
custom_action = on_command(
    ("custom", "new"),
    aliases={
        ("custom", "replace"),
        ("custom", "undo"),
        ("custom", "del"),
        ("custom", "append"),
        ("custom", "confirm"),
        ("custom", "cancel"),
        ("custom", "list"),
        ("custom", "show"),
        ("custom", "status"),
    },
    priority=7,
    block=True,
)


def _is_emoji_like_event(event: NoticeEvent) -> bool:
    return getattr(event, "notice_type", None) == "group_msg_emoji_like"


vote_notice = on_notice(rule=_is_emoji_like_event, priority=99, block=False)


@vote_notice.handle()
async def handle_emoji_like(bot: Bot, event: NoticeEvent) -> None:
    """监听群消息表情回应：交给提案工作流同步权威票数并按需采纳。"""
    message_id = _get_int_attr(event, "message_id")
    group_id = _get_int_attr(event, "group_id")
    if message_id is None or group_id is None:
        return
    try:
        await proposal_workflow.handle_emoji_reaction(
            bot,
            group_id=group_id,
            message_id=message_id,
        )
    except Exception:
        logger.exception("[KomariCustom] 处理提案投票事件失败")


@driver.on_startup
async def on_startup() -> None:
    """启用时预检数据库连通性并清理过期记录；未启用则保持零影响。"""
    scheduler.add_job(
        _run_scheduled_approval_recovery,
        "interval",
        seconds=60,
        id=APPROVAL_RECOVERY_JOB_ID,
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    config = cast("DynamicConfigSchema", await config_manager.get_async())
    if not config.knowledge_proposals_enabled:
        logger.info("[KomariCustom] 知识库提案未启用，跳过初始化")
        return
    if not is_orm_database_url_configured():
        logger.warning(
            "[KomariCustom] 未配置 SQLALCHEMY_DATABASE_URL，跳过初始化。"
            "请通过环境变量或 dotenv 设置 nonebot-plugin-orm 的连接串"
        )
        return
    try:
        await repository.check_connection()
        await repository.cleanup_expired()
        logger.info("[KomariCustom] 插件启动完成")
    except Exception:
        logger.exception("[KomariCustom] 初始化失败")


@driver.on_shutdown
async def on_shutdown() -> None:
    """注销调度任务并关闭自有 Redis 连接。"""
    try:
        scheduler.remove_job(APPROVAL_RECOVERY_JOB_ID)
    except JobLookupError:
        logger.debug("[KomariCustom] 采纳恢复任务不存在，无需注销")
    await custom_sessions.close()


async def _run_scheduled_approval_recovery() -> None:
    """周期恢复任务：只选 OneBot V11 Bot，接管达标与租约过期提案。

    本进程同时运行 OneBot V11 与 QQ 官 Bot 适配器：``get_bots()`` 会混入官
    Bot，而本插件全部平台调用都是 OneBot V11 API。这里先按适配器类型过滤，
    再按 self_id 字典序确定性选取。
    """
    onebot_bots: dict[str, Bot] = {
        self_id: bot for self_id, bot in get_bots().items() if isinstance(bot, Bot)
    }
    if not onebot_bots:
        logger.debug("[KomariCustom] 无在线 OneBot Bot，跳过采纳恢复")
        return
    bot = min(onebot_bots.items(), key=lambda item: str(item[0]))[1]
    try:
        await proposal_workflow.recover_pending_approvals(bot)
    except Exception:
        logger.exception("[KomariCustom] 周期恢复提案采纳任务失败")


def _admission_gate(event: GroupMessageEvent) -> bool:
    """统一准入复查与本插件自有开关的前置门。

    先由 ``group_admission`` 裁决关联群（命令只在群内触发）：获准后读取本
    插件自身 ``knowledge_proposals_enabled`` 进一步收窄；任一环节不满足都
    静默跳过。``knowledge_proposals_enabled`` 只收窄不扩张：准入资格始终由
    裁决决定。
    """
    group_id = getattr(event, "group_id", None)
    if not isinstance(group_id, int) or group_id <= 0:
        return False
    return proposal_workflow.is_group_enabled(group_id)


@custom.handle()
async def handle_custom_help(
    bot: Bot,
    event: GroupMessageEvent,
    args: Message = CommandArg(),
) -> None:
    """显示 .custom 帮助。"""
    del bot
    if not _admission_gate(event):
        return
    arg_text = args.extract_plain_text().strip()
    if arg_text:
        await custom.finish(
            "❌ 未知子命令，请使用 .custom new/append/list/show/status/confirm"
        )
    await custom.finish(__plugin_meta__.usage.strip())


@custom_action.handle()
async def handle_custom_action(
    bot: Bot,
    event: GroupMessageEvent,
    cmd: tuple[str, ...] = Command(),
    args: Message = CommandArg(),
) -> None:
    """分发 .custom 子命令。"""
    _, action = cmd
    if not _admission_gate(event):
        return

    try:
        await repository.cleanup_expired()
        text = args.extract_plain_text().strip()
        user_id = event.get_user_id()
        group_id = int(event.group_id)

        match action:
            case "new":
                await _handle_new(group_id, user_id, text)
            case "replace":
                await _handle_replace(group_id, user_id, text)
            case "undo":
                await _handle_undo(group_id, user_id)
            case "del":
                await _handle_delete(group_id, user_id, text)
            case "append":
                await _handle_append(group_id, user_id, text)
            case "confirm":
                await _handle_confirm(bot, event, group_id, user_id)
            case "cancel":
                if not await proposal_workflow.cancel_edit_session(
                    group_id,
                    user_id,
                ):
                    # 命令执行中准入被撤销：静默结束，不删 Redis、不发群回复。
                    return
                await custom_action.finish("已取消当前提案编辑会话")
            case "list":
                await _handle_list(bot, group_id, text)
            case "show":
                await _handle_show(bot, group_id, text)
            case "status":
                await _handle_status(group_id, user_id)
            case _:
                await custom_action.finish("❌ 未知子命令")
    except ContentValidationError as exc:
        await custom_action.finish(plain_text_message(f"❌ {exc}"))
    except Exception as e:
        if not isinstance(e, FinishedException):
            logger.exception("[KomariCustom] 处理 custom 子命令失败")
            await custom_action.finish("❌ 处理请求失败，请稍后再试")


async def _handle_new(group_id: int, user_id: str, title: str) -> None:
    existing = await proposal_workflow.get_edit_session(group_id, user_id)
    if existing is not None:
        await custom_action.finish(
            "❌ 你已经有正在编辑的提案啦，先 confirm/cancel 处理掉吧"
        )
    if not proposal_workflow.is_business_admitted(group_id):
        # 命令执行中准入被撤销：不读数据库、不写 Redis、不发群回复。
        return

    config = cast("DynamicConfigSchema", config_manager.get())
    active_count = await repository.count_active_by_user(group_id, int(user_id))
    if active_count >= config.max_proposals_per_user:
        await custom_action.finish(
            plain_text_message(
                f"❌ 你同时进行中的提案已达到上限 {config.max_proposals_per_user} 个"
            )
        )

    session = await proposal_workflow.create_edit_session(group_id, user_id, title=title)
    if session is None:
        # 命令执行中准入被撤销：静默结束，不写 Redis、不发群回复。
        return
    if title:
        response = (
            f"已记录标题：{title}\n"
            "可使用 .custom append <文本> 继续补充标题，或使用 .custom confirm 进入正文阶段。"
        )
    else:
        response = "已开始新的知识库提案，请使用 .custom append <标题> 输入标题。"
    await custom_action.send(plain_text_message(response))
    await custom_action.finish()


async def _handle_append(group_id: int, user_id: str, text: str) -> None:
    if not text:
        await custom_action.finish("❌ 请输入要追加的文本")
    session = await proposal_workflow.append_edit_text(group_id, user_id, text)
    if session is None:
        return
    await custom_action.finish(plain_text_message(_format_edit_state(session)))


async def _handle_replace(group_id: int, user_id: str, text: str) -> None:
    old, new = split_replace_args(text)
    if not new:
        await custom_action.finish("❌ 请输入替换后的文本")
    session = await proposal_workflow.replace_edit_text(group_id, user_id, old, new)
    if session is None:
        return
    await custom_action.finish(plain_text_message(_format_edit_state(session)))


async def _handle_undo(group_id: int, user_id: str) -> None:
    session = await proposal_workflow.undo_edit(group_id, user_id)
    if session is None:
        if not proposal_workflow.is_business_admitted(group_id):
            return
        await custom_action.finish("❌ 没有可撤销的编辑操作")
    await custom_action.finish(plain_text_message(_format_edit_state(session)))


async def _handle_delete(group_id: int, user_id: str, text: str) -> None:
    session = await proposal_workflow.delete_edit_text(group_id, user_id, text)
    if session is None:
        return
    await custom_action.finish(plain_text_message(_format_edit_state(session)))


async def _handle_confirm(
    bot: Bot,
    event: GroupMessageEvent,
    group_id: int,
    user_id: str,
) -> None:
    session = await proposal_workflow.get_edit_session(group_id, user_id)
    if session is None:
        if not proposal_workflow.is_business_admitted(group_id):
            # 命令执行中准入被撤销：静默结束，不报“没有正在编辑的提案”。
            return
        await custom_action.finish("❌ 没有正在编辑的提案，请先使用 .custom new")

    match session.phase:
        case "title":
            if not session.title:
                await custom_action.finish("❌ 标题不能为空，请使用 .custom append <标题> 输入标题")
            confirmed = await proposal_workflow.set_edit_phase(group_id, user_id, "content")
            if confirmed is None:
                return
            await custom_action.send(
                plain_text_message(
                    f"标题已确认：{confirmed.title}\n请使用 .custom append <正文> 输入提案正文。"
                )
            )
            await custom_action.finish()
        case "content":
            if not session.content:
                await custom_action.finish("❌ 正文不能为空，请使用 .custom append <正文> 输入内容")
            reviewed = await proposal_workflow.set_edit_phase(group_id, user_id, "review")
            if reviewed is None:
                return
            await custom_action.finish(plain_text_message(_format_review(reviewed)))
        case "review":
            await _commit_proposal(bot, event, group_id, user_id, session)


async def _commit_proposal(
    bot: Bot,
    event: GroupMessageEvent,
    group_id: int,
    user_id: str,
    session: SessionData,
) -> None:
    config = cast("DynamicConfigSchema", config_manager.get())
    proposer_name = _resolve_proposer_name(event)
    draft = ProposalPublicationDraft(
        publication_key=build_publication_key(
            group_id,
            user_id,
            session.created_at,
        ),
        group_id=group_id,
        proposer_id=int(user_id),
        proposer_name=proposer_name,
        title=session.title,
        content=session.content,
        required_votes=config.required_votes,
        expire_hours=config.proposal_expire_hours,
    )

    async def _send_vote_message(proposal: Proposal) -> object:
        return await bot.call_api(
            "send_group_msg",
            group_id=group_id,
            message=plain_text_message(_format_vote_message(proposal)),
        )

    async def _remember_message_id(message_id: int) -> None:
        await proposal_workflow.remember_publication_message_id(
            group_id,
            user_id,
            message_id,
        )

    try:
        proposal = await proposal_workflow.publish_proposal(
            draft,
            remembered_message_id=session.publication_message_id,
            send_message=_send_vote_message,
            remember_message_id=_remember_message_id,
            is_definitive_send_failure=lambda exc: isinstance(exc, ActionFailed),
        )
    except ProposalPublicationReconciliationRequiredError:
        await custom_action.finish(
            "⚠️ 平台投递结果无法确认，已停止自动重发；编辑内容和发布记录均已保留，请联系管理员对账"
        )
    except ProposalPublicationInProgressError:
        await custom_action.finish("⏳ 这个提案正在发布中，请稍后再次确认")
    except ProposalPublicationError:
        await custom_action.finish(
            "❌ 提案发布失败，编辑内容已保留；可再次使用 .custom confirm 重试"
        )

    if proposal is None:
        # 受限群不开展业务：不投递、不消耗重试、不删除编辑会话。
        await custom_action.finish()

    message_id = proposal.vote_message_id
    if message_id is None:
        msg = "已发布提案缺少投票消息 ID"
        raise RuntimeError(msg)
    if proposal_workflow.is_business_admitted(group_id):
        try:
            await bot.call_api(
                "set_msg_emoji_like",
                message_id=message_id,
                emoji_id=str(config.vote_emoji_id),
            )
        except Exception as e:
            logger.debug("[KomariCustom] 给投票消息添加默认表情失败: {}", e)
    # 提案已提交：草稿只剩技术清理价值（与用户取消的业务裁决语义不同）。
    await proposal_workflow.clear_published_edit_session(group_id, user_id)
    if not proposal_workflow.is_business_admitted(group_id):
        # 命令执行中准入被撤销：静默结束，不发已发布群回执。
        return
    await custom_action.finish(
        plain_text_message(
            f"提案 #{proposal.id} 已发布，达到 {proposal.required_votes} 票后会自动加入知识库。"
        )
    )


async def _handle_list(bot: Bot, group_id: int, text: str) -> None:
    config = cast("DynamicConfigSchema", config_manager.get())
    page = int(text) if text.isdigit() else 1
    if page < 1:
        await custom_action.finish("❌ 页码必须大于 0")
    limit = config.list_chunk_size
    proposals, total = await repository.list_proposals(
        group_id=group_id,
        limit=limit,
        offset=(page - 1) * limit,
    )
    if total == 0:
        await custom_action.finish("本群暂无有效提案")
    total_pages = max(1, (total + limit - 1) // limit)
    if page > total_pages:
        await custom_action.finish(plain_text_message(f"❌ 只有 {total_pages} 页哦"))

    for proposal in proposals:
        if proposal.status in {"voting", "approving"}:
            await proposal_workflow.sync_votes_and_approve(bot, proposal.id)
    proposals, total = await repository.list_proposals(
        group_id=group_id,
        limit=limit,
        offset=(page - 1) * limit,
    )

    start = (page - 1) * limit
    lines = [f"📋 提案列表（第 {page}/{total_pages} 页，共 {total} 条）"]
    for index, proposal in enumerate(proposals, start=start + 1):
        status_icon = "✅" if proposal.status == "approved" else "🗳"
        lines.append(
            f"{index}. [{status_icon}] #{proposal.id} {proposal.title} "
            f"({proposal.vote_count}/{proposal.required_votes})"
        )
    lines.append("\n输入 .custom show <序号|标题关键词> 查看详情")
    await custom_action.finish(plain_text_message("\n".join(lines)))


async def _handle_show(bot: Bot, group_id: int, selector: str) -> None:
    if not selector:
        await custom_action.finish("❌ 请输入提案序号或标题关键词")
    selector = normalize_required_text(
        selector,
        label="提案查询文本",
        budget=QUERY_TEXT_BUDGET,
    )
    config = cast("DynamicConfigSchema", config_manager.get())
    proposal = await repository.find_in_group_by_index_or_keyword(
        group_id=group_id,
        selector=selector,
        limit_for_index=config.list_chunk_size,
    )
    if proposal is None:
        await custom_action.finish("❌ 没找到对应提案")
    if proposal.status in {"voting", "approving"}:
        proposal = await proposal_workflow.sync_votes_and_approve(bot, proposal.id) or proposal
    await custom_action.finish(plain_text_message(_format_proposal_detail(proposal)))


async def _handle_status(group_id: int, user_id: str) -> None:
    session = await proposal_workflow.get_edit_session(group_id, user_id)
    if session is None:
        if not proposal_workflow.is_business_admitted(group_id):
            return
        await custom_action.finish("当前没有正在编辑的提案")
    await custom_action.finish(plain_text_message(_format_edit_state(session)))


def _format_edit_state(session: SessionData) -> str:
    field_name = "标题" if session.phase == "title" else "正文"
    current = session.title if session.phase == "title" else session.content
    return (
        f"当前阶段：{_phase_name(session.phase)}\n"
        f"当前{field_name}：\n{current or '（空）'}\n\n"
        "可使用 .custom append <文本> 追加，或使用 .custom replace / undo / del / confirm。"
    )


def _format_review(session: SessionData) -> str:
    return (
        "请确认提案内容：\n"
        f"标题：{session.title}\n"
        f"正文：\n{session.content}\n\n"
        "确认无误后再次发送 .custom confirm 发布投票；需要修改可用 replace/undo/del。"
    )


def _format_vote_message(proposal: Proposal) -> str:
    expire_text = (
        proposal.expired_at.astimezone().strftime("%Y-%m-%d %H:%M")
        if proposal.expired_at is not None
        else "未知"
    )
    return (
        f"🗳 知识库提案 #{proposal.id}\n"
        f"标题：{proposal.title}\n"
        f"提交者：{_format_proposer(proposal)}\n"
        f"需要票数：{proposal.required_votes}\n"
        f"截止时间：{expire_text}\n\n"
        f"{proposal.content}\n\n"
        "如果希望将该提案加入知识库的话，请给这条消息点表情投票同意。"
    )


def _format_proposal_detail(proposal: Proposal) -> str:
    status = "已通过" if proposal.status == "approved" else "投票中"
    lines = [
        f"提案 #{proposal.id}：{proposal.title}",
        f"状态：{status}",
        f"票数：{proposal.vote_count}/{proposal.required_votes}",
        f"提交者：{_format_proposer(proposal)}",
    ]
    if proposal.knowledge_id is not None:
        lines.append(f"知识 ID：{proposal.knowledge_id}")
    if proposal.expired_at is not None and proposal.status == "voting":
        lines.append(
            f"截止：{proposal.expired_at.astimezone().strftime('%Y-%m-%d %H:%M')}"
        )
    lines.append(f"正文：\n{proposal.content}")
    return "\n".join(lines)


def _resolve_proposer_name(event: GroupMessageEvent) -> str:
    """按绑定名称 > 用户名 > 群昵称解析提交者显示名。"""
    user_id = event.get_user_id()
    username = event.sender.nickname.strip() if event.sender.nickname else ""
    group_card = event.sender.card.strip() if event.sender.card else ""
    fallback_name = username or group_card or user_id
    return character_binding.get_character_name(
        group_id=str(event.group_id),
        user_id=user_id,
        fallback_nickname=fallback_name,
    )


def _format_proposer(proposal: Proposal) -> str:
    """格式化提交者，旧数据缺少名称时回退 QQ 号。"""
    proposer_id = str(proposal.proposer_id)
    if not proposal.proposer_name or proposal.proposer_name == proposer_id:
        return proposer_id
    return f"{proposal.proposer_name}（{proposer_id}）"


def _phase_name(phase: str) -> str:
    match phase:
        case "title":
            return "编辑标题"
        case "content":
            return "编辑正文"
        case "review":
            return "最终确认"
        case _:
            return phase


def _get_int_attr(event: NoticeEvent, name: str) -> int | None:
    value = getattr(event, name, None)
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
