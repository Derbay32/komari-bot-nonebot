"""komari_custom 知识提案生命周期编排（单一深层模块）。

本模块是提案状态机（``draft/edit -> publishing -> failed -> voting ->
approving -> approved / hold``）的唯一所有者：发布认领与恢复、表情投票同步
与轮次换届、采纳租约认领与过期 ``approving`` 接管、采纳通知与周期恢复，全部
收敛在一个可实例化的 ``ProposalWorkflow`` 中；插件入口只保留 OneBot 命令/
通知/调度适配。

治理边界（ADR-0012）：每个不可分业务效果（Redis 编辑会话交互、平台表情读取、
知识提交、群通知）之前都在此同步消费一次 ``group_admission`` 顶层
``adjudicate``。低层持久化 Adapter（``ProposalRepository`` /
``CustomSessionManager``）保持策略无感：不读取群归属、不做裁决、不猜群。

采纳幂等（TSK-251 / TSK-255）：采纳写入使用稳定 ``source_key``
``komari_custom:proposal:<id>``；知识库在发起外部向量化之前先按来源键预查，
命中即复用既有 ``knowledge_id`` 并零嵌入返回。因此租约过期的 ``approving``
提案可由周期恢复接管续跑，``mark_approved`` 回填失败也不会重复嵌入或产生重
复知识行。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Protocol
from uuid import uuid4

from nonebot import logger

from komari_bot.llm.content_budget import (
    PROPOSAL_CONTENT_TEXT_BUDGET,
    TITLE_TEXT_BUDGET,
    normalize_required_text,
)
from komari_bot.onebot.onebot_messages import plain_text_message
from komari_bot.plugins.group_admission import (
    AdmissionIntent,
    AdmissionQualification,
    adjudicate,
    get_runtime_state,
)

from .models import SessionData, SessionPhase  # noqa: TC001

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from .models import Proposal

PUBLICATION_LEASE_SECONDS = 300
APPROVAL_LEASE_SECONDS = 300
APPROVAL_RECOVERY_BATCH_SIZE = 50

#: ``_processed_revision`` 的进程内上限；超出时按插入顺序淘汰最旧键。
_MAX_PROCESSED_REVISION_ENTRIES = 1024

_PUBLISHED_STATUSES = frozenset({"voting", "approving", "approved"})
_APPROVABLE_STATUSES = frozenset({"voting", "approving"})
#: 发布认领的 version 缓存里「没有处理过」的哨兵，与进程内从未持有的修订区分。
_UNPROCESSED = -1


class ProposalRepositoryProtocol(Protocol):
    """提案持久化最小协议（``ProposalRepository`` 的真实实现满足它）。"""

    async def get_by_publication_key(
        self, publication_key: str
    ) -> Proposal | None: ...

    async def claim_publication(
        self,
        *,
        publication_key: str,
        publication_token: str,
        group_id: int,
        proposer_id: int,
        proposer_name: str | None,
        title: str,
        content: str,
        required_votes: int,
        expire_hours: int,
    ) -> Proposal | None: ...

    async def complete_publication(
        self,
        proposal_id: int,
        message_id: int,
        publication_token: str,
    ) -> Proposal | None: ...

    async def recover_publication(
        self,
        publication_key: str,
        message_id: int,
    ) -> Proposal | None: ...

    async def mark_publication_failed(
        self,
        proposal_id: int,
        publication_token: str,
        error_code: str,
    ) -> Proposal | None: ...

    async def get_by_id(
        self, proposal_id: int, group_id: int | None = None
    ) -> Proposal | None: ...

    async def find_by_vote_message_id(
        self, message_id: int
    ) -> Proposal | None: ...

    async def replace_votes(
        self, proposal_id: int, voted_users: list[str]
    ) -> Proposal | None: ...

    async def mark_dormant(self, proposal_id: int) -> None: ...

    async def rotate_vote_epoch(
        self,
        proposal_id: int,
        baseline_voters: list[str],
    ) -> Proposal | None: ...

    async def claim_for_approval(
        self,
        proposal_id: int,
        approval_token: str,
        *,
        lease_seconds: int,
    ) -> Proposal | None: ...

    async def release_approval(
        self, proposal_id: int, approval_token: str
    ) -> None: ...

    async def mark_hold(
        self,
        proposal_id: int,
        approval_token: str,
        hold_code: str,
    ) -> Proposal | None: ...

    async def mark_approved(
        self,
        proposal_id: int,
        knowledge_id: int,
        approval_token: str,
    ) -> Proposal | None: ...

    async def list_approval_candidates(
        self,
        *,
        lease_seconds: int,
        limit: int,
    ) -> list[int]: ...


class SessionStoreProtocol(Protocol):
    """编辑会话持久化最小协议（``CustomSessionManager`` 满足它）。"""

    async def get_session(
        self, group_id: int, user_id: str
    ) -> SessionData | None: ...

    async def create_session(
        self,
        group_id: int,
        user_id: str,
        *,
        title: str = "",
    ) -> SessionData: ...

    async def append_text(
        self, group_id: int, user_id: str, text: str
    ) -> SessionData: ...

    async def replace_text(
        self,
        group_id: int,
        user_id: str,
        old: str,
        new: str,
    ) -> SessionData: ...

    async def delete_text(
        self, group_id: int, user_id: str, text: str
    ) -> SessionData: ...

    async def undo(
        self, group_id: int, user_id: str
    ) -> SessionData | None: ...

    async def set_phase(
        self,
        group_id: int,
        user_id: str,
        phase: SessionPhase,
    ) -> SessionData: ...

    async def remember_publication_message_id(
        self,
        group_id: int,
        user_id: str,
        message_id: int,
    ) -> SessionData: ...

    async def delete_session(self, group_id: int, user_id: str) -> None: ...


class ConfigReader(Protocol):
    """同步配置读取器最小协议（``ConfigManager`` 满足它）。"""

    def get(self) -> Any: ...


class KnowledgeWriter(Protocol):
    """知识库写入最小协议（``komari_knowledge`` 顶层暴露面满足它）。"""

    async def add_knowledge(
        self,
        content: str,
        keywords: list[str],
        category: str,
        notes: str | None = None,
        *,
        source_key: str | None = None,
    ) -> int: ...


class BotLike(Protocol):
    """平台调用最小协议（OneBot ``Bot`` 满足它）。"""

    self_id: str

    async def call_api(self, api: str, **params: Any) -> Any: ...


@dataclass(frozen=True)
class ProposalPublicationDraft:
    """创建发布记录所需的稳定输入。"""

    publication_key: str
    group_id: int
    proposer_id: int
    proposer_name: str | None
    title: str
    content: str
    required_votes: int
    expire_hours: int

    def __post_init__(self) -> None:
        """防止绕过命令编辑路径写入超预算提案。"""
        object.__setattr__(
            self,
            "title",
            normalize_required_text(
                self.title,
                label="提案标题",
                budget=TITLE_TEXT_BUDGET,
            ),
        )
        object.__setattr__(
            self,
            "content",
            normalize_required_text(
                self.content,
                label="提案正文",
                budget=PROPOSAL_CONTENT_TEXT_BUDGET,
            ),
        )


class ProposalPublicationError(RuntimeError):
    """提案发布失败，并携带不含底层异常详情的稳定错误码。"""

    def __init__(self, error_code: str) -> None:
        self.error_code = error_code
        super().__init__(error_code)


class ProposalPublicationInProgressError(ProposalPublicationError):
    """同一编辑会话已有未过租约的发布者。"""


class ProposalPublicationReconciliationRequiredError(ProposalPublicationError):
    """平台投递结果不确定，禁止自动重发并等待人工对账。"""


class KnowledgeSourceConflictError(RuntimeError):
    """知识来源键冲突：不可自动恢复，收敛为运维 closed hold。"""

    def __init__(self, message: str = "knowledge_source_conflict") -> None:
        self.error_code = "knowledge_source_conflict"
        super().__init__(message)


def build_publication_key(group_id: int, user_id: str, created_at: str) -> str:
    """由稳定编辑会话属性生成不暴露用户信息的幂等键。"""
    raw_key = f"{group_id}:{user_id}:{created_at}".encode()
    return hashlib.sha256(raw_key).hexdigest()


def extract_message_id(sent: object) -> int | None:
    """兼容 OneBot 字典或对象响应并提取消息 ID。"""
    value = (
        sent.get("message_id")
        if isinstance(sent, dict)
        else getattr(sent, "message_id", None)
    )
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def extract_keywords(title: str) -> list[str]:
    """从标题中提取用于知识库检索的关键词。"""
    words = [word for word in re.split(r"[\s,，。.!！?？、/\\|:：;；]+", title) if word]
    keywords = list(dict.fromkeys([title.strip(), *words]))
    return keywords[:8] if keywords else ["群友提案"]


def _effective_vote_count(proposal: Proposal) -> int:
    """换届后的新轮有效票数 = 当前投票者 - baseline。

    无 baseline（未经历休眠轮换）时直接采用原始 ``vote_count``；有 baseline 时
    减去旧轮投票者快照，保证休眠期平台累积旧票不计入新轮达标。
    """
    baseline = set(proposal.vote_baseline_voters or [])
    if baseline:
        return len(set(proposal.voted_users or []) - baseline)
    return int(proposal.vote_count or 0)


def _extract_vote_user_ids(result: Any, *, expected_emoji_id: str) -> list[str]:
    """兼容不同 NapCat 返回结构，提取投票用户 ID（纯函数、无全局状态）。"""
    if isinstance(result, dict):
        for key in ("users", "user_ids", "likes", "data"):
            extracted = _extract_vote_user_ids(
                result.get(key),
                expected_emoji_id=expected_emoji_id,
            )
            if extracted:
                return extracted
        user_id = result.get("user_id") or result.get("uin") or result.get("qq")
        return [str(user_id)] if user_id is not None else []
    if isinstance(result, list):
        users: list[str] = []
        for item in result:
            if isinstance(item, dict):
                emoji_id = item.get("emoji_id")
                if emoji_id is not None and str(emoji_id) != expected_emoji_id:
                    continue
                users.extend(
                    _extract_vote_user_ids(
                        item,
                        expected_emoji_id=expected_emoji_id,
                    )
                )
            elif item is not None:
                users.append(str(item))
        return users
    return []


def _is_knowledge_source_conflict(exc: BaseException) -> bool:
    """知识源键冲突哨兵（只看当前异常，绝不使用 ``sys.exc_info()``）。

    真实知识层对 ``source_key`` 幂等复用，正常路径不会冲突；此处只识别
    「数据面显式标出的来源冲突」并收敛为 closed hold，其余写入失败按可重试
    处理（释放认领）。
    """
    if isinstance(exc, KnowledgeSourceConflictError):
        return True
    if getattr(exc, "error_code", None) == "knowledge_source_conflict":
        return True
    return "knowledge_source_conflict" in str(exc)


class ProposalWorkflow:
    """知识提案生命周期的单一所有权模块（可实例化、无模块级可变状态）。"""

    def __init__(
        self,
        repository: ProposalRepositoryProtocol,
        sessions: SessionStoreProtocol,
        config_reader: ConfigReader,
        knowledge: KnowledgeWriter,
        *,
        approval_lease_seconds: int = APPROVAL_LEASE_SECONDS,
        approval_recovery_batch_size: int = APPROVAL_RECOVERY_BATCH_SIZE,
        publication_lease_seconds: int = PUBLICATION_LEASE_SECONDS,
    ) -> None:
        self._repository = repository
        self._sessions = sessions
        self._config_reader = config_reader
        self._knowledge = knowledge
        self._approval_lease_seconds = approval_lease_seconds
        self._approval_recovery_batch_size = approval_recovery_batch_size
        self._publication_lease_seconds = publication_lease_seconds
        #: 每个 publication_key 最近一次已裁决并认领的 effective revision。
        #: 只作为「是否需要重新裁决」的短路键，不把 admitted 结果缓存成永久
        #: 通行证；同 revision 下新效果点仍走本地复查（见 ``_proceed_at_revision``）。
        self._processed_revision: dict[str, int | None] = {}

    # ------------------------------------------------------------------
    # 准入裁决
    # ------------------------------------------------------------------

    def is_business_admitted(self, group_id: int) -> bool:
        """单效果业务裁决：只为紧随其后的单个不可分效果授权一次。"""
        result = adjudicate((group_id,), intent=AdmissionIntent.BUSINESS)
        return result.qualification is AdmissionQualification.BUSINESS

    def is_group_enabled(self, group_id: int) -> bool:
        """群归属有效且准入获准，且本插件自有开关开启。"""
        if group_id <= 0:
            return False
        if not self.is_business_admitted(group_id):
            return False
        return bool(self._config_reader.get().knowledge_proposals_enabled)

    # ------------------------------------------------------------------
    # 编辑会话（Redis）：每个操作先裁决，受限群不写 Redis、不续期 PTTL
    # ------------------------------------------------------------------

    async def get_edit_session(
        self, group_id: int, user_id: str
    ) -> SessionData | None:
        """读取编辑会话；受限群不读取业务持久数据。"""
        if not self.is_business_admitted(group_id):
            return None
        return await self._sessions.get_session(group_id, user_id)

    async def create_edit_session(
        self,
        group_id: int,
        user_id: str,
        *,
        title: str = "",
    ) -> SessionData | None:
        """创建编辑会话；受限群返回 None 且不写入 Redis。"""
        if not self.is_business_admitted(group_id):
            return None
        return await self._sessions.create_session(group_id, user_id, title=title)

    async def append_edit_text(
        self, group_id: int, user_id: str, text: str
    ) -> SessionData | None:
        """追加当前字段文本；受限群返回 None 且不续期 PTTL。"""
        if not self.is_business_admitted(group_id):
            return None
        return await self._sessions.append_text(group_id, user_id, text)

    async def replace_edit_text(
        self,
        group_id: int,
        user_id: str,
        old: str,
        new: str,
    ) -> SessionData | None:
        """替换当前字段文本；受限群返回 None 且不续期 PTTL。"""
        if not self.is_business_admitted(group_id):
            return None
        return await self._sessions.replace_text(group_id, user_id, old, new)

    async def delete_edit_text(
        self, group_id: int, user_id: str, text: str
    ) -> SessionData | None:
        """删除当前字段文本；受限群返回 None 且不续期 PTTL。"""
        if not self.is_business_admitted(group_id):
            return None
        return await self._sessions.delete_text(group_id, user_id, text)

    async def undo_edit(
        self, group_id: int, user_id: str
    ) -> SessionData | None:
        """撤销最近一次编辑；受限群返回 None 且不续期 PTTL。"""
        if not self.is_business_admitted(group_id):
            return None
        return await self._sessions.undo(group_id, user_id)

    async def set_edit_phase(
        self,
        group_id: int,
        user_id: str,
        phase: SessionPhase,
    ) -> SessionData | None:
        """推进编辑阶段；受限群返回 None 且不续期 PTTL。"""
        if not self.is_business_admitted(group_id):
            return None
        return await self._sessions.set_phase(group_id, user_id, phase)

    async def remember_publication_message_id(
        self,
        group_id: int,
        user_id: str,
        message_id: int,
    ) -> SessionData:
        """暂存平台消息 ID（发布恢复点）。

        只在 ``publish_proposal`` 已获准的发布效果内被调用：该写入记录的是
        「已经发生的平台投递」的恢复点，不是新的业务效果；此处再裁决一次会在
        受限竞争下丢弃已投递事实并导致重发，因此不重复裁决。
        """
        return await self._sessions.remember_publication_message_id(
            group_id,
            user_id,
            message_id,
        )

    async def cancel_edit_session(self, group_id: int, user_id: str) -> bool:
        """用户取消编辑会话；受限群返回 ``False`` 且不删除（冻结剩余时间）。"""
        if not self.is_business_admitted(group_id):
            return False
        await self._sessions.delete_session(group_id, user_id)
        return True

    async def clear_published_edit_session(
        self,
        group_id: int,
        user_id: str,
    ) -> None:
        """清理已发布提案的编辑草稿（技术清理资格，不是用户取消）。

        发布提交成功后草稿只剩清理价值，与用户主动 ``cancel_edit_session``
        的业务裁决语义明确区分：这里按 ``TECHNICAL_CLEANUP`` 裁决，因此即使
        发布后马上被撤销准入，也不会把已提交提案的草稿泄漏在 Redis 里。
        """
        result = adjudicate(
            (group_id,),
            intent=AdmissionIntent.TECHNICAL_CLEANUP,
        )
        if result.qualification is not AdmissionQualification.TECHNICAL_CLEANUP:
            return
        await self._sessions.delete_session(group_id, user_id)

    # ------------------------------------------------------------------
    # 发布状态机
    # ------------------------------------------------------------------

    async def publish_proposal(
        self,
        draft: ProposalPublicationDraft,
        *,
        remembered_message_id: int | None,
        send_message: Callable[[Proposal], Awaitable[object]],
        remember_message_id: Callable[[int], Awaitable[None]],
        is_definitive_send_failure: Callable[[Exception], bool] | None = None,
    ) -> Proposal | None:
        """发布或恢复同一提案，成功时保证记录已进入投票及以后状态。

        受限群返回 ``None``：不领取业务租约、不投递投票消息、不耗 retry、不
        进 dead-letter。返回 ``None`` 也可由「同 revision 已处理且受限收敛」
        产生，调用方按未发布处理即可。

        认领后、平台投递前会再复核一次本群业务裁决：若此时被撤销，按「确定
        未投递」把记录标为可重试的 ``send_rejected`` 失败并返回 ``None``，
        绝不发出任何平台消息。
        """
        key = draft.publication_key
        current = await self._repository.get_by_publication_key(key)
        published = self._published_proposal(current)
        if (
            published is None
            and current is not None
            and remembered_message_id is not None
        ):
            published = await self._repository.recover_publication(
                key,
                remembered_message_id,
            )
        if published is not None:
            return published

        if not self._proceed_at_revision(key, draft.group_id):
            # 同 revision 且已处理过：按持久进度回放既定结果，不重复领取租约；
            # 或受限（含新 revision 受限）时不进入业务流程。
            return self._replay_or_reject(current)

        if self._requires_reconciliation(current):
            # publication absence / delivery unknown：收尾须经既成事实收尾裁决，
            # 永不自动重发。
            adjudicate(
                (draft.group_id,), intent=AdmissionIntent.FACT_FINALIZATION
            )
            raise ProposalPublicationReconciliationRequiredError(
                "publication_reconciliation_required"
            )

        publication_token = uuid4().hex
        claimed = await self._repository.claim_publication(
            publication_key=draft.publication_key,
            publication_token=publication_token,
            group_id=draft.group_id,
            proposer_id=draft.proposer_id,
            proposer_name=draft.proposer_name,
            title=draft.title,
            content=draft.content,
            required_votes=draft.required_votes,
            expire_hours=draft.expire_hours,
        )
        if claimed is None:
            current = await self._repository.get_by_publication_key(
                draft.publication_key
            )
            published = self._published_proposal(current)
            if published is not None:
                return published
            if self._requires_reconciliation(current):
                raise ProposalPublicationReconciliationRequiredError(
                    "publication_reconciliation_required"
                )
            raise ProposalPublicationInProgressError("publication_in_progress")

        # 认领后、平台投递前再复核本群业务裁决（其间无 await）。撤销即按确定
        # 未投递收敛：标记可重试失败，不发任何平台消息。
        if not self.is_business_admitted(draft.group_id):
            await self._repository.mark_publication_failed(
                claimed.id,
                publication_token,
                "send_rejected",
            )
            return None

        try:
            sent = await send_message(claimed)
        except Exception as exc:
            definitive_failure = False
            if is_definitive_send_failure is not None:
                try:
                    definitive_failure = is_definitive_send_failure(exc)
                except Exception:
                    logger.exception(
                        "[KomariCustom] 平台发送失败分类器异常，按投递结果未知处理"
                    )
            error_code = "send_rejected" if definitive_failure else "delivery_unknown"
            await self._repository.mark_publication_failed(
                claimed.id,
                publication_token,
                error_code,
            )
            if definitive_failure:
                raise ProposalPublicationError(error_code) from exc
            raise ProposalPublicationReconciliationRequiredError(error_code) from exc

        message_id = extract_message_id(sent)
        if message_id is None:
            await self._repository.mark_publication_failed(
                claimed.id,
                publication_token,
                "delivery_unknown",
            )
            raise ProposalPublicationReconciliationRequiredError("delivery_unknown")

        try:
            await remember_message_id(message_id)
        except Exception as exc:
            logger.warning(
                "[KomariCustom] 暂存发布消息 ID 失败，继续尝试数据库提交: error_type={}",
                type(exc).__name__,
            )

        completed = await self._repository.complete_publication(
            claimed.id,
            message_id,
            publication_token,
        )
        if completed is not None:
            return completed

        current = await self._repository.get_by_publication_key(draft.publication_key)
        published = self._published_proposal(current, expected_message_id=message_id)
        if published is not None:
            return published
        raise ProposalPublicationError("publication_state_conflict")

    @staticmethod
    def _published_proposal(
        proposal: Proposal | None,
        *,
        expected_message_id: int | None = None,
    ) -> Proposal | None:
        if proposal is None or proposal.status not in _PUBLISHED_STATUSES:
            return None
        if proposal.vote_message_id is None:
            return None
        if (
            expected_message_id is not None
            and proposal.vote_message_id != expected_message_id
        ):
            return None
        return proposal

    def _requires_reconciliation(self, proposal: Proposal | None) -> bool:
        if proposal is None or proposal.vote_message_id is not None:
            return False
        if proposal.status == "failed":
            return proposal.publication_error_code not in {
                "send_rejected",
                "send_failed",
            }
        if proposal.status != "publishing":
            return False
        started_at = proposal.publication_started_at
        if started_at is None:
            return True
        now = datetime.now().astimezone()
        normalized_started_at = started_at.astimezone()
        return normalized_started_at <= now - timedelta(
            seconds=self._publication_lease_seconds
        )

    def _proceed_at_revision(self, publication_key: str, group_id: int) -> bool:
        """判定本次调用是否应当进入认领流程。

        以 effective revision 为键做裁决缓存：
        - 同 revision 已处理过该 publication_key：不再重复裁决、不再领取业务
          租约（短路，交 ``_replay_or_reject`` 按持久进度回放）；
        - 否则在效果前同步裁决一次并记录本次修订；受限时不领全局，回 false。
        """
        current_revision = get_runtime_state().effective_revision
        processed = self._processed_revision.get(publication_key, _UNPROCESSED)
        if processed == current_revision:
            return False
        result = adjudicate((group_id,), intent=AdmissionIntent.BUSINESS)
        if (
            publication_key not in self._processed_revision
            and len(self._processed_revision) >= _MAX_PROCESSED_REVISION_ENTRIES
        ):
            # 有界缓存：容量到顶时按插入顺序淘汰最旧键，避免长生命周期进程
            # 随提案数量无界增长。
            self._processed_revision.pop(next(iter(self._processed_revision)))
        self._processed_revision[publication_key] = current_revision
        return result.qualification is AdmissionQualification.BUSINESS

    def _replay_or_reject(self, current: Proposal | None) -> Proposal | None:
        """同 revision 已处理或受限时的收敛：不认领、不投递、不耗 retry。

        已处理过同 revision：按持久进度回放既定结果（可重试失败回放为失败，
        发布中回放为进行中、冲突回放为冲突），但绝不重复领取租约。受限时直接
        返回 None（不产生任何受治理业务效果）。
        """
        if self._published_proposal(current) is not None:
            return current
        if current is None:
            return None
        if current.status == "failed":
            code = current.publication_error_code or "publication_failed"
            if code == "delivery_unknown":
                raise ProposalPublicationReconciliationRequiredError(
                    "publication_reconciliation_required"
                )
            raise ProposalPublicationError(code)
        if current.status == "publishing":
            raise ProposalPublicationInProgressError("publication_in_progress")
        if current.status == "hold":
            raise ProposalPublicationError("publication_held")
        raise ProposalPublicationError("publication_state_conflict")

    # ------------------------------------------------------------------
    # 投票同步（含休眠与换届）
    # ------------------------------------------------------------------

    async def fetch_and_update_votes(
        self,
        bot: BotLike,
        *,
        message_id: int,
        proposal_id: int,
    ) -> Proposal | None:
        """主动拉取表情回应用户并覆盖本地投票计数。

        表情回应读取前先对目标群做业务裁决：受限群不触达平台读取（独立治理
        效果），并记下休眠标记（供恢复后换届），返回 ``None`` 保持静默。

        恢复准入后的首次业务效果（本读取）会触发换届轮换：休眠期平台累积的票
        整批记为旧轮 baseline，拉取照常发生、全量刷入；后续达标判定按「新轮有
        效票 = 当前票 - baseline」执行。
        """
        proposal = await self._repository.get_by_id(proposal_id)
        if proposal is None:
            return None
        if not self.is_business_admitted(proposal.group_id):
            await self._repository.mark_dormant(proposal.id)
            return None

        was_dormant = bool(proposal.dormant_seen)
        config = self._config_reader.get()
        expected_emoji_id = str(config.vote_emoji_id)
        try:
            result = await bot.call_api(
                "fetch_emoji_like",
                message_id=message_id,
                emoji_id=expected_emoji_id,
            )
        except Exception as exc:
            logger.debug("[KomariCustom] 主动拉取表情回应失败: {}", exc)
            return None

        user_ids = _extract_vote_user_ids(
            result,
            expected_emoji_id=expected_emoji_id,
        )
        excluded_user_ids = {str(proposal.proposer_id), str(bot.self_id)}
        valid_users = sorted(
            {user_id for user_id in user_ids if user_id not in excluded_user_ids}
        )
        updated = await self._repository.replace_votes(proposal_id, valid_users)
        if was_dormant and updated is not None:
            # 换届：旧轮票（休眠期攒）整批记入 baseline，轮次 +1 后达标只看新轮票。
            await self._repository.rotate_vote_epoch(proposal_id, valid_users)
            updated = await self._repository.get_by_id(proposal_id) or updated
        return updated

    async def sync_votes_and_approve(
        self,
        bot: BotLike,
        proposal_id: int,
    ) -> Proposal | None:
        """统一的「同步票数 + 达标采纳」入口（列表、详情、表情回应共用）。"""
        proposal = await self._repository.get_by_id(proposal_id)
        if proposal is None or proposal.status not in _APPROVABLE_STATUSES:
            return proposal
        if proposal.status == "voting" and proposal.vote_message_id is not None:
            updated = await self.fetch_and_update_votes(
                bot,
                message_id=proposal.vote_message_id,
                proposal_id=proposal_id,
            )
            if updated is not None:
                proposal = updated
        approved = await self.approve_if_ready(bot, proposal_id)
        if approved is not None:
            return approved
        return await self._repository.get_by_id(proposal_id) or proposal

    async def handle_emoji_reaction(
        self,
        bot: BotLike,
        *,
        group_id: int,
        message_id: int,
    ) -> Proposal | None:
        """表情回应入口：按投票消息定位提案后走统一同步/采纳路径。

        这里**不**在受限群提前返回：``sync_votes_and_approve`` 内部的
        ``fetch_and_update_votes`` 会先裁决、记下休眠标记且不触达平台。
        """
        if not self._config_reader.get().knowledge_proposals_enabled:
            return None
        proposal = await self._repository.find_by_vote_message_id(message_id)
        if proposal is None or proposal.status not in _APPROVABLE_STATUSES:
            return None
        if proposal.group_id != group_id:
            return None
        return await self.sync_votes_and_approve(bot, proposal.id)

    # ------------------------------------------------------------------
    # 采纳（含过期认领接管）
    # ------------------------------------------------------------------

    async def approve_if_ready(
        self,
        bot: BotLike,
        proposal_id: int,
    ) -> Proposal | None:
        """票数达标时写入知识库并通知群聊，或接管已过期的 ``approving`` 租约。

        ``claim_for_approval`` 是唯一权威的租约门：活跃未过期的 ``approving``
        返回 ``None``（同一时刻至多一个执行者）；租约已过期（含
        ``approval_started_at IS NULL``）的 ``approving`` 与新近达标的
        ``voting`` 在此原子接管，续跑 ``add_knowledge`` 并由知识库的
        ``source_key`` 预查短路复用既有 ``knowledge_id``（零重复嵌入、零重复
        知识行），随后回填 ``approved`` 并投递一次性采纳通知。

        knowledge commit（不可逆全局提交）与采纳通知都属独立受治理业务效果：
        效果前各自对本群业务裁决（入口、认领后提交前、提交后通知前三次）。
        受限时跳过提交与通知、不补发。

        失败收敛按认领来源区分：从 ``voting`` 首认领时释放回 ``voting``（可重
        试）；从 ``approving`` 接管时**绝不**回退——``expired_at`` 已过的行回退
        后会被 ``cleanup_expired()`` 永久删除、并重新开放投票覆盖；接管失败
        一律留在 ``approving``，由下一次租约过期后的周期恢复续跑。
        """
        proposal = await self._repository.get_by_id(proposal_id)
        if proposal is None or proposal.status not in _APPROVABLE_STATUSES:
            return None
        if not self.is_business_admitted(proposal.group_id):
            return None

        # 沉眠/预活跃轮次（vote_epoch==0）须经新轮 fetch 刷新；换届后只按新轮
        # 有效票判达标（休眠期平台累积旧票已整批计入 baseline，不计入达标）。
        if proposal.vote_epoch <= 0 or _effective_vote_count(
            proposal
        ) < proposal.required_votes:
            return None

        # 从 ``approving`` 接管与从 ``voting`` 首认领的失败收敛不同：前者不得
        # 回退到 ``voting``（expired_at 已过的行会被 cleanup_expired 删除，且
        # 重新开放投票覆盖）；后者按可重试失败释放认领。
        was_approving = proposal.status == "approving"
        approval_token = uuid4().hex
        claimed = await self._repository.claim_for_approval(
            proposal_id,
            approval_token,
            lease_seconds=self._approval_lease_seconds,
        )
        if claimed is None:
            return None

        # 认领后、不可逆知识提交前再复核本群业务裁决（其间无 await）。
        if not self.is_business_admitted(claimed.group_id):
            if not was_approving:
                await self._repository.release_approval(
                    claimed.id,
                    approval_token,
                )
            return None

        try:
            knowledge_id = await self._knowledge.add_knowledge(
                content=f"【{claimed.title}】\n{claimed.content}",
                keywords=extract_keywords(claimed.title),
                category="custom",
                notes=f"由群成员(QQ:{claimed.proposer_id})提交，经投票通过加入",
                source_key=f"komari_custom:proposal:{claimed.id}",
            )
        except Exception as exc:
            if _is_knowledge_source_conflict(exc):
                # knowledge source_key 冲突：进入运维 closed hold，阻断后续合同，
                # 绝不停留在可重试的投票 / 认领状态。
                await self._repository.mark_hold(
                    claimed.id,
                    approval_token,
                    "knowledge_source_conflict",
                )
                raise
            if not was_approving:
                await self._repository.release_approval(
                    claimed.id,
                    approval_token,
                )
            raise

        # 知识已提交：回填失败（None 或异常）绝不释放认领，也不重复提交；
        # 提案保持 ``approving``，由租约过期后的周期恢复续跑（source_key 幂等）。
        approved = await self._repository.mark_approved(
            claimed.id,
            knowledge_id,
            approval_token,
        )
        if approved is not None and self.is_business_admitted(approved.group_id):
            # 通知前重新裁决（效果前复核）：受限则跳过且不补发。
            try:
                await bot.call_api(
                    "send_group_msg",
                    group_id=approved.group_id,
                    message=plain_text_message(
                        f"✅ 提案 #{approved.id}《{approved.title}》投票通过！\n"
                        f"已加入知识库，知识 ID：{knowledge_id}"
                    ),
                )
            except Exception:
                logger.warning(
                    "[KomariCustom] 采纳通知发送失败，提案已采纳: proposal_id={}",
                    approved.id,
                )
        return approved

    async def recover_pending_approvals(self, bot: BotLike) -> int:
        """周期恢复：接管漏处理的达标提案与租约过期的 ``approving`` 提案。"""
        if not self._config_reader.get().knowledge_proposals_enabled:
            return 0

        proposal_ids = await self._repository.list_approval_candidates(
            lease_seconds=self._approval_lease_seconds,
            limit=self._approval_recovery_batch_size,
        )
        completed = 0
        for proposal_id in proposal_ids:
            try:
                approved = await self.approve_if_ready(bot, proposal_id)
            except Exception:
                logger.exception(
                    "[KomariCustom] 周期恢复提案采纳失败: proposal_id={}",
                    proposal_id,
                )
                continue
            if approved is not None:
                completed += 1
        return completed


__all__ = [
    "APPROVAL_LEASE_SECONDS",
    "APPROVAL_RECOVERY_BATCH_SIZE",
    "PUBLICATION_LEASE_SECONDS",
    "BotLike",
    "ConfigReader",
    "KnowledgeSourceConflictError",
    "KnowledgeWriter",
    "ProposalPublicationDraft",
    "ProposalPublicationError",
    "ProposalPublicationInProgressError",
    "ProposalPublicationReconciliationRequiredError",
    "ProposalRepositoryProtocol",
    "ProposalWorkflow",
    "SessionStoreProtocol",
    "build_publication_key",
    "extract_keywords",
    "extract_message_id",
]
