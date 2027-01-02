"""ProposalWorkflow / 插件入口测试共享替身（内存仓储 / 平台 Bot / 知识写入 / 配置）。

所有替身只实现被测对象真实消费的公开接口，绝不改写生产模块私有属性：

- ``InMemoryProposalRepository`` 忠实镜像 ``ProposalRepository`` 的 PostgreSQL
  语义：发布幂等键冲突条件、``complete_publication`` 的 token/消息 ID 约束、
  采纳租约（``approving`` 需 ``approval_started_at`` 为空或早于
  ``now - lease``）、``dormant_seen`` 与 ``vote_epoch`` /
  ``vote_baseline_voters`` 换届、token 校验的 ``release_approval`` /
  ``mark_hold`` / ``mark_approved``，以及插件入口消费的只读查询
  （``count_active_by_user`` / ``list_proposals`` /
  ``find_in_group_by_index_or_keyword`` / ``cleanup_expired``）；
- ``FakeVoteBot`` 记录平台读写并支持注入读取/发送异常；
- ``RecordingKnowledgeWriter`` 复刻 TSK-251 的 ``source_key`` 预查短路：命中
  既有来源键时零「外部向量化」直接复用既有 ``knowledge_id``，
  ``embedding_calls`` 与 ``add_calls`` 分开计数，并支持注入来源冲突与瞬时
  失败；
- ``FakeSessionRedis`` 提供 ``CustomSessionManager`` 消费的命令面与剩余 TTL
  观测（用于验证受限群不写 Redis、不续期 PTTL）；
- ``ScriptedAdmissionProbe`` 按 BUSINESS 调用序号脚本化准入结果（验证认领后、
  通知前等效果点的撤销收敛）。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from komari_bot.plugins.group_admission import (
    AdmissionIntent,
    AdmissionQualification,
    AdmissionResult,
)
from komari_bot.plugins.komari_custom.models import Proposal
from komari_bot.plugins.komari_custom.workflow import KnowledgeSourceConflictError
from tests.group_admission.custom_acceptance_support import AdmissionProbe

if TYPE_CHECKING:
    from collections.abc import Collection

__all__ = [
    "FakeClock",
    "FakeConfigReader",
    "FakeProposalConfig",
    "FakeSessionRedis",
    "FakeVoteBot",
    "InMemoryProposalRepository",
    "RecordingKnowledgeWriter",
    "ScriptedAdmissionProbe",
    "make_proposal",
]

_VISIBLE_APPROVED_STATUSES = frozenset({"approved", "approving"})
_ACTIVE_USER_STATUSES = frozenset({"publishing", "voting", "approving"})


class FakeClock:
    """可注入时钟：租约排序与过期判定全部读它。"""

    def __init__(self, now: datetime | None = None) -> None:
        self.now = now or datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, *, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)


def _is_list_visible(proposal: Proposal, now: datetime) -> bool:
    """列表可见性：已采纳/采纳中，或仍在投票期内的 voting。"""
    if proposal.status in _VISIBLE_APPROVED_STATUSES:
        return True
    return proposal.status == "voting" and (
        proposal.expired_at is None or proposal.expired_at > now
    )


class InMemoryProposalRepository:
    """忠实镜像 ``ProposalRepository`` 语义的内存提案仓储。"""

    def __init__(self, *, clock: FakeClock | None = None) -> None:
        self.clock = clock or FakeClock()
        self.proposals: dict[int, Proposal] = {}
        self.claim_publication_calls: list[str] = []
        self.claimed_ids: list[int] = []
        self.replace_votes_calls: list[list[str]] = []
        self.rotate_epoch_calls: list[list[str]] = []
        self.dormant_calls: list[int] = []
        self.release_calls: list[tuple[int, str]] = []
        self.hold_calls: list[tuple[int, str, str]] = []
        self.mark_approved_calls: list[tuple[int, int, str]] = []
        self.claim_lease_values: list[int] = []
        #: 注入故障：下一次 complete_publication 抛出；mark_approved 返回 None
        #: 若干次（模拟提交后回填崩溃）。
        self.complete_publication_error: Exception | None = None
        self.mark_approved_none_count = 0
        self._lock = asyncio.Lock()

    # -- helpers -------------------------------------------------------

    def seed(self, proposal: Proposal) -> Proposal:
        """写入一条提案记录并返回它。"""
        self.proposals[proposal.id] = proposal
        return proposal

    def _by_publication_key(self, publication_key: str) -> Proposal | None:
        for proposal in self.proposals.values():
            if proposal.publication_key == publication_key:
                return proposal
        return None

    def _next_id(self) -> int:
        return max(self.proposals, default=0) + 1

    def _update(self, proposal_id: int, **changes: Any) -> Proposal:
        updated = self.proposals[proposal_id].model_copy(update=changes)
        self.proposals[proposal_id] = updated
        return updated

    # -- publication ---------------------------------------------------

    async def get_by_publication_key(
        self, publication_key: str
    ) -> Proposal | None:
        return self._by_publication_key(publication_key)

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
    ) -> Proposal | None:
        self.claim_publication_calls.append(publication_key)
        async with self._lock:
            now = self.clock()
            existing = self._by_publication_key(publication_key)
            if existing is None:
                proposal = Proposal(
                    id=self._next_id(),
                    group_id=group_id,
                    proposer_id=proposer_id,
                    proposer_name=proposer_name,
                    title=title,
                    content=content,
                    status="publishing",
                    publication_key=publication_key,
                    publication_token=publication_token,
                    publication_started_at=now,
                    publication_attempts=1,
                    required_votes=required_votes,
                    vote_epoch=1,
                    created_at=now,
                    updated_at=now,
                    expired_at=now + timedelta(hours=expire_hours),
                )
                self.seed(proposal)
                self.claimed_ids.append(proposal.id)
                return proposal
            if (
                existing.status != "failed"
                or existing.publication_error_code
                not in {"send_rejected", "send_failed"}
            ):
                return None
            updated = self._update(
                existing.id,
                publication_token=publication_token,
                publication_started_at=now,
                publication_attempts=existing.publication_attempts + 1,
                publication_error_code=None,
                vote_message_id=None,
                group_id=group_id,
                proposer_id=proposer_id,
                proposer_name=proposer_name,
                title=title,
                content=content,
                status="publishing",
                required_votes=required_votes,
                expired_at=now + timedelta(hours=expire_hours),
                updated_at=now,
            )
            self.claimed_ids.append(updated.id)
            return updated

    async def complete_publication(
        self,
        proposal_id: int,
        message_id: int,
        publication_token: str,
    ) -> Proposal | None:
        if self.complete_publication_error is not None:
            error = self.complete_publication_error
            self.complete_publication_error = None
            raise error
        proposal = self.proposals.get(proposal_id)
        if (
            proposal is None
            or proposal.status != "publishing"
            or proposal.publication_token != publication_token
        ):
            return None
        if (
            proposal.vote_message_id is not None
            and proposal.vote_message_id != message_id
        ):
            return None
        return self._update(
            proposal_id,
            status="voting",
            vote_message_id=message_id,
            publication_token=None,
            publication_error_code=None,
            updated_at=self.clock(),
        )

    async def recover_publication(
        self,
        publication_key: str,
        message_id: int,
    ) -> Proposal | None:
        proposal = self._by_publication_key(publication_key)
        if proposal is None or proposal.status not in {"publishing", "failed"}:
            return None
        if (
            proposal.vote_message_id is not None
            and proposal.vote_message_id != message_id
        ):
            return None
        return self._update(
            proposal.id,
            status="voting",
            vote_message_id=message_id,
            publication_token=None,
            publication_error_code=None,
            updated_at=self.clock(),
        )

    async def mark_publication_failed(
        self,
        proposal_id: int,
        publication_token: str,
        error_code: str,
    ) -> Proposal | None:
        proposal = self.proposals.get(proposal_id)
        if (
            proposal is None
            or proposal.status != "publishing"
            or proposal.publication_token != publication_token
        ):
            return None
        return self._update(
            proposal_id,
            status="failed",
            publication_token=None,
            publication_error_code=error_code,
            updated_at=self.clock(),
        )

    # -- queries -------------------------------------------------------

    async def get_by_id(
        self, proposal_id: int, group_id: int | None = None
    ) -> Proposal | None:
        proposal = self.proposals.get(proposal_id)
        if proposal is None:
            return None
        if group_id is not None and proposal.group_id != group_id:
            return None
        return proposal

    async def find_by_vote_message_id(
        self, message_id: int
    ) -> Proposal | None:
        for proposal in self.proposals.values():
            if proposal.vote_message_id == message_id:
                return proposal
        return None

    async def count_active_by_user(self, group_id: int, proposer_id: int) -> int:
        now = self.clock()
        return sum(
            1
            for proposal in self.proposals.values()
            if proposal.group_id == group_id
            and proposal.proposer_id == proposer_id
            and proposal.status in _ACTIVE_USER_STATUSES
            and (proposal.expired_at is None or proposal.expired_at > now)
        )

    async def list_proposals(
        self,
        *,
        group_id: int,
        limit: int,
        offset: int,
    ) -> tuple[list[Proposal], int]:
        now = self.clock()
        visible = [
            proposal
            for proposal in self.proposals.values()
            if proposal.group_id == group_id
            and _is_list_visible(proposal, now)
        ]
        visible.sort(key=lambda item: item.id, reverse=True)
        return visible[offset : offset + limit], len(visible)

    async def find_in_group_by_index_or_keyword(
        self,
        *,
        group_id: int,
        selector: str,
        limit_for_index: int,
    ) -> Proposal | None:
        if selector.isdigit():
            index = int(selector)
            if index < 1:
                return None
            proposals, total = await self.list_proposals(
                group_id=group_id,
                limit=limit_for_index,
                offset=0,
            )
            if index <= total and index <= len(proposals):
                return proposals[index - 1]
            return None
        now = self.clock()
        matched = [
            proposal
            for proposal in self.proposals.values()
            if proposal.group_id == group_id
            and selector in proposal.title
            and _is_list_visible(proposal, now)
        ]
        if not matched:
            return None
        return max(matched, key=lambda item: item.id)

    async def cleanup_expired(self) -> int:
        now = self.clock()
        stale = [
            proposal.id
            for proposal in self.proposals.values()
            if (
                proposal.status == "voting"
                and proposal.expired_at is not None
                and proposal.expired_at < now
            )
            or (
                proposal.status in {"publishing", "failed"}
                and proposal.updated_at < now - timedelta(days=7)
            )
        ]
        for proposal_id in stale:
            self.proposals.pop(proposal_id, None)
        return len(stale)

    # -- votes ---------------------------------------------------------

    async def replace_votes(
        self, proposal_id: int, voted_users: list[str]
    ) -> Proposal | None:
        self.replace_votes_calls.append(list(voted_users))
        proposal = self.proposals.get(proposal_id)
        if proposal is None or proposal.status != "voting":
            return None
        now = self.clock()
        if proposal.expired_at is not None and proposal.expired_at <= now:
            return None
        return self._update(
            proposal_id,
            voted_users=list(voted_users),
            vote_count=len(voted_users),
            updated_at=now,
        )

    async def mark_dormant(self, proposal_id: int) -> None:
        self.dormant_calls.append(proposal_id)
        if proposal_id in self.proposals:
            self._update(
                proposal_id,
                dormant_seen=True,
                updated_at=self.clock(),
            )

    async def rotate_vote_epoch(
        self,
        proposal_id: int,
        baseline_voters: list[str],
    ) -> Proposal | None:
        self.rotate_epoch_calls.append(list(baseline_voters))
        proposal = self.proposals.get(proposal_id)
        if proposal is None:
            return None
        return self._update(
            proposal_id,
            vote_epoch=proposal.vote_epoch + 1,
            vote_baseline_voters=list(baseline_voters),
            dormant_seen=False,
            updated_at=self.clock(),
        )

    # -- approval ------------------------------------------------------

    async def claim_for_approval(
        self,
        proposal_id: int,
        approval_token: str,
        *,
        lease_seconds: int,
    ) -> Proposal | None:
        self.claim_lease_values.append(lease_seconds)
        proposal = self.proposals.get(proposal_id)
        if proposal is None:
            return None
        if proposal.vote_count < proposal.required_votes:
            return None
        now = self.clock()
        voting_ready = proposal.status == "voting" and (
            proposal.expired_at is None or proposal.expired_at > now
        )
        stale_approving = proposal.status == "approving" and (
            proposal.approval_started_at is None
            or proposal.approval_started_at
            < now - timedelta(seconds=lease_seconds)
        )
        if not voting_ready and not stale_approving:
            return None
        return self._update(
            proposal_id,
            status="approving",
            approval_token=approval_token,
            approval_started_at=now,
            updated_at=now,
        )

    async def release_approval(
        self, proposal_id: int, approval_token: str
    ) -> None:
        self.release_calls.append((proposal_id, approval_token))
        proposal = self.proposals.get(proposal_id)
        if (
            proposal is None
            or proposal.status != "approving"
            or proposal.approval_token != approval_token
        ):
            return
        self._update(
            proposal_id,
            status="voting",
            approval_token=None,
            approval_started_at=None,
            updated_at=self.clock(),
        )

    async def mark_hold(
        self,
        proposal_id: int,
        approval_token: str,
        hold_code: str,
    ) -> Proposal | None:
        self.hold_calls.append((proposal_id, approval_token, hold_code))
        proposal = self.proposals.get(proposal_id)
        if (
            proposal is None
            or proposal.status != "approving"
            or proposal.approval_token != approval_token
        ):
            return None
        return self._update(
            proposal_id,
            status="hold",
            approval_token=None,
            approval_started_at=None,
            publication_error_code=hold_code,
            updated_at=self.clock(),
        )

    async def mark_approved(
        self,
        proposal_id: int,
        knowledge_id: int,
        approval_token: str,
    ) -> Proposal | None:
        self.mark_approved_calls.append(
            (proposal_id, knowledge_id, approval_token)
        )
        if self.mark_approved_none_count > 0:
            self.mark_approved_none_count -= 1
            return None
        proposal = self.proposals.get(proposal_id)
        if (
            proposal is None
            or proposal.status != "approving"
            or proposal.approval_token != approval_token
        ):
            return None
        now = self.clock()
        return self._update(
            proposal_id,
            status="approved",
            knowledge_id=knowledge_id,
            approved_at=now,
            approval_token=None,
            approval_started_at=None,
            updated_at=now,
        )

    async def list_approval_candidates(
        self,
        *,
        lease_seconds: int,
        limit: int,
    ) -> list[int]:
        now = self.clock()
        candidates: list[int] = []
        ordered = sorted(
            self.proposals.values(),
            key=lambda item: (item.updated_at, item.id),
        )
        for proposal in ordered:
            if proposal.vote_count < proposal.required_votes:
                continue
            voting_ready = proposal.status == "voting" and (
                proposal.expired_at is None or proposal.expired_at > now
            )
            approving_stale = proposal.status == "approving" and (
                proposal.approval_started_at is None
                or proposal.approval_started_at
                < now - timedelta(seconds=lease_seconds)
            )
            if voting_ready or approving_stale:
                candidates.append(proposal.id)
            if len(candidates) >= limit:
                break
        return candidates


class FakeVoteBot:
    """记录平台读取/发送调用的最小 OneBot Bot 替身。"""

    self_id = "669293859"

    def __init__(
        self,
        *,
        fetch_result: object | None = None,
        fetch_users: list[object] | None = None,
        fetch_error: Exception | None = None,
        send_error: Exception | None = None,
    ) -> None:
        if fetch_result is not None:
            self.fetch_result: object = fetch_result
        else:
            self.fetch_result = {"users": list(fetch_users or [])}
        self.fetch_error = fetch_error
        self.send_error = send_error
        self.fetch_calls = 0
        self.fetch_emoji_ids: list[str] = []
        self.sent_group_msg: list[dict[str, object]] = []
        self.api_calls: list[tuple[str, dict[str, object]]] = []

    def called(self, api: str) -> int:
        """统计某个平台 API 的调用次数。"""
        return sum(1 for name, _params in self.api_calls if name == api)

    async def call_api(self, api: str, **params: object) -> object:
        self.api_calls.append((api, dict(params)))
        match api:
            case "fetch_emoji_like":
                self.fetch_calls += 1
                self.fetch_emoji_ids.append(str(params.get("emoji_id")))
                if self.fetch_error is not None:
                    raise self.fetch_error
                return self.fetch_result
            case "send_group_msg":
                if self.send_error is not None:
                    raise self.send_error
                self.sent_group_msg.append(dict(params))
                return {"message_id": 9900}
            case _:
                return None


class RecordingKnowledgeWriter:
    """带 ``source_key`` 预查短路的知识写入替身。

    ``embedding_calls`` 只在真正需要外部向量化时 +1；命中既有来源键时直接
    复用既有标识（与 ``KnowledgeEngine.add_knowledge`` 的先查后嵌入一致）。
    """

    def __init__(
        self,
        *,
        conflict: bool = False,
        transient_failures: int = 0,
        existing: dict[str, int] | None = None,
        failing_source_keys: set[str] | None = None,
    ) -> None:
        self.conflict = conflict
        self.transient_failures = transient_failures
        self.failing_source_keys = set(failing_source_keys or ())
        self.add_calls: list[str | None] = []
        self.embedding_calls = 0
        self.rows: dict[str, int] = dict(existing or {})
        self._next_id = 500

    def seed(self, source_key: str, knowledge_id: int) -> int:
        """预置既有的来源键行（模拟上一轮已提交的知识）。"""
        self.rows[source_key] = knowledge_id
        return knowledge_id

    async def add_knowledge(
        self,
        content: str,
        keywords: list[str],
        category: str,
        notes: str | None = None,
        *,
        source_key: str | None = None,
    ) -> int:
        del content, keywords, category, notes
        self.add_calls.append(source_key)
        if self.conflict:
            raise KnowledgeSourceConflictError
        if source_key is not None and source_key in self.failing_source_keys:
            msg = "模拟知识写入失败"
            raise RuntimeError(msg)
        if self.transient_failures > 0:
            self.transient_failures -= 1
            msg = "模拟知识写入失败"
            raise RuntimeError(msg)
        if source_key is not None and source_key in self.rows:
            return self.rows[source_key]
        self.embedding_calls += 1
        self._next_id += 1
        if source_key is not None:
            self.rows[source_key] = self._next_id
        return self._next_id


@dataclass
class FakeProposalConfig:
    """``komari_custom`` 动态配置中工作流与命令适配层消费的字段。"""

    knowledge_proposals_enabled: bool = True
    vote_emoji_id: str = "128077"
    required_votes: int = 3
    proposal_expire_hours: int = 2
    list_chunk_size: int = 20
    max_proposals_per_user: int = 5


class FakeConfigReader:
    """同步/异步配置读取器替身（``ConfigReader`` 协议与插件入口配置面）。"""

    def __init__(self, config: FakeProposalConfig | None = None) -> None:
        self.config = config or FakeProposalConfig()

    def get(self) -> FakeProposalConfig:
        return self.config

    async def get_async(self) -> FakeProposalConfig:
        return self.config

    def set_enabled(self, *, enabled: bool) -> None:
        self.config.knowledge_proposals_enabled = enabled


class FakeSessionRedis:
    """内存 Redis 客户端（``CustomSessionManager`` 消费的命令面 + 剩余 TTL）。"""

    def __init__(self) -> None:
        self.values: dict[str, tuple[str, int]] = {}
        self.set_calls = 0

    async def get(self, key: str) -> str | None:
        entry = self.values.get(key)
        return entry[0] if entry is not None else None

    async def execute_command(self, *args: object) -> int:
        # ("EVAL", script, numkeys, key, expected, replacement, ttl, expect_missing)
        key = str(args[3])
        expected = str(args[4])
        replacement = str(args[5])
        ttl = int(str(args[6]))
        expect_missing = str(args[7]) == "1"
        current = self.values.get(key)
        if expect_missing:
            if current is not None:
                return 0
        elif current is None or current[0] != expected:
            return 0
        self.values[key] = (replacement, ttl)
        self.set_calls += 1
        return 1

    async def delete(self, *keys: object) -> int:
        removed = 0
        for key in keys:
            if self.values.pop(str(key), None) is not None:
                removed += 1
        return removed

    def remaining_ttl(self, key: str) -> int:
        """剩余 TTL 秒数；键不存在返回 ``-2``（与 Redis ``PTTL`` 一致）。"""
        entry = self.values.get(key)
        return -2 if entry is None else entry[1]

    async def aclose(self) -> None:
        """注入型客户端的所有权归测试，关闭是无操作。"""


class ScriptedAdmissionProbe(AdmissionProbe):
    """按 BUSINESS 调用序号脚本化的准入运行时替身。

    前 ``admitted_calls`` 次业务裁决获准，之后收敛为受限；用于验证「认领后、
    不可逆提交前」「知识提交后、通知前」等效果点被撤销准入时的收敛。
    """

    def __init__(
        self,
        *,
        admitted_calls: int | None = None,
        revision: int | None = 1,
    ) -> None:
        super().__init__(admitted=True, revision=revision)
        self.admitted_calls = admitted_calls

    def adjudicate(
        self,
        associated_group_ids: Collection[int],
        *,
        intent: AdmissionIntent = AdmissionIntent.BUSINESS,
    ) -> AdmissionResult:
        if intent is not AdmissionIntent.BUSINESS:
            return super().adjudicate(associated_group_ids, intent=intent)
        self.adjudicate_count += 1
        ids = tuple(associated_group_ids)
        self.business_calls.append(ids)
        admitted = (
            self.admitted_calls is None
            or len(self.business_calls) <= self.admitted_calls
        )
        return AdmissionResult(
            qualification=(
                AdmissionQualification.BUSINESS
                if admitted
                else AdmissionQualification.REJECTED
            ),
            effective_revision=self._revision,
            reason_code="policy_admitted" if admitted else "policy_restricted",
        )


def make_proposal(
    *,
    clock: FakeClock,
    proposal_id: int = 1,
    **overrides: Any,
) -> Proposal:
    """构造按需覆盖字段的提案记录（默认已达标、投票进行中）。"""
    now = clock()
    values: dict[str, Any] = {
        "id": proposal_id,
        "group_id": 100,
        "proposer_id": 200,
        "proposer_name": "投递者",
        "title": "知识提案标题",
        "content": "知识提案正文",
        "status": "voting",
        "publication_key": f"key-{proposal_id}",
        "vote_message_id": 555,
        "vote_count": 3,
        "required_votes": 3,
        "voted_users": ["201", "202", "203"],
        "vote_epoch": 1,
        "created_at": now,
        "updated_at": now,
        "expired_at": now + timedelta(hours=2),
    }
    values.update(overrides)
    return Proposal(**values)
