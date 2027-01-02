"""TSK-226 / TSK-255 komari_custom 群归属生命周期准入验收。

本文件驱动真实的 ``ProposalWorkflow``（提案生命周期唯一所有者）、真实的
``CustomSessionManager``（注入内存 Redis）与共享
``InMemoryProposalRepository``，用可编程 ``AdmissionProbe``（替换
``group_admission.runtime._runtime``）注入 restricted / admitted 与
effective revision，断言每个不可分效果 seam 前必须消费顶层 ``adjudicate``
并按裁决收敛目标行为：

- AC2：受限群不领取业务租约、不投递投票消息、不耗 retry、不进 dead-letter；
- AC3：受限群编辑会话冻结（不写 Redis、不续期 PTTL）；
- AC4：同 effective revision 不重复裁决/认领，revision 变化才重新裁决；
- AC5：休眠期旧票不跨 epoch 达标，恢复后换届轮换；同 epoch 去重、跨 epoch 可再投；
- AC6：活跃 ``approving`` 租约被原子认领严格拒绝；租约过期（含
  ``approval_started_at IS NULL``）由周期恢复接管，``source_key`` 预查短路使
  外部向量化零重复、复用既有 ``knowledge_id``；
- AC7：publication absence 视为 unknown，永不自动重发，收尾经
  ``FACT_FINALIZATION`` 裁决；
- AC8：受限群不发送也不补发采纳通知。

本文件不再维护任何 ``vote_handler`` 全局状态或重复的内存仓储替身：低层
持久化 Adapter 策略无感，全部裁决集中在 ``ProposalWorkflow``。
"""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

import pytest

from komari_bot.plugins.komari_custom.session_manager import CustomSessionManager
from komari_bot.plugins.komari_custom.workflow import (
    APPROVAL_LEASE_SECONDS,
    KnowledgeSourceConflictError,
    ProposalPublicationDraft,
    ProposalPublicationError,
    ProposalPublicationReconciliationRequiredError,
    ProposalWorkflow,
)
from tests.group_admission.custom_acceptance_support import (
    AdmissionProbe,
    install_admission_probe,
)
from tests.komari_custom.workflow_support import (
    FakeClock,
    FakeConfigReader,
    FakeSessionRedis,
    FakeVoteBot,
    InMemoryProposalRepository,
    RecordingKnowledgeWriter,
    make_proposal,
)

if TYPE_CHECKING:
    from komari_bot.plugins.komari_custom.models import Proposal

pytestmark = pytest.mark.group_admission_acceptance


def _workflow(
    repository: InMemoryProposalRepository,
    *,
    knowledge: RecordingKnowledgeWriter,
    sessions: CustomSessionManager | None = None,
) -> ProposalWorkflow:
    return ProposalWorkflow(
        repository=repository,
        sessions=sessions
        if sessions is not None
        else CustomSessionManager(redis_client=FakeSessionRedis()),
        config_reader=FakeConfigReader(),
        knowledge=knowledge,
    )


def _draft(group_id: int = 100) -> ProposalPublicationDraft:
    return ProposalPublicationDraft(
        publication_key="stable-publication-key",
        group_id=group_id,
        proposer_id=200,
        proposer_name="投递者",
        title="测试提案",
        content="正文",
        required_votes=3,
        expire_hours=2,
    )


async def _ignore_message_id(_message_id: int) -> None:
    return None


# ---------------------------------------------------------------------------
# AC2 — restricted 不领取业务租约、不投递投票消息
# ---------------------------------------------------------------------------


async def test_restricted_claim_does_not_acquire_business_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """受限组发布：不领取业务租约、不投递、不耗 retry、不进 dead-letter。"""
    probe = AdmissionProbe(admitted=False)
    install_admission_probe(monkeypatch, probe)
    repository = InMemoryProposalRepository()
    workflow = _workflow(repository, knowledge=RecordingKnowledgeWriter())
    send_calls = 0

    async def _send(_proposal: Proposal) -> object:
        nonlocal send_calls
        send_calls += 1
        return {"message_id": 1001}

    published = await workflow.publish_proposal(
        _draft(),
        remembered_message_id=None,
        send_message=_send,
        remember_message_id=_ignore_message_id,
    )

    assert published is None
    assert probe.business_calls, "发布认领前必须消费业务裁决"
    assert repository.proposals == {}, "受限组不得落入业务认领"
    assert repository.claimed_ids == []
    assert repository.claim_publication_calls == []
    assert send_calls == 0


async def test_restricted_vote_message_not_dispatched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """受限组发布提案不得向平台发送任何投票消息。"""
    probe = AdmissionProbe(admitted=False)
    install_admission_probe(monkeypatch, probe)
    repository = InMemoryProposalRepository()
    workflow = _workflow(repository, knowledge=RecordingKnowledgeWriter())
    send_calls = 0

    async def _send(_proposal: Proposal) -> object:
        nonlocal send_calls
        send_calls += 1
        return {"message_id": 1002}

    await workflow.publish_proposal(
        _draft(),
        remembered_message_id=None,
        send_message=_send,
        remember_message_id=_ignore_message_id,
    )

    assert send_calls == 0, "受限组不得投递投票消息"
    assert probe.adjudicate_count >= 1


# ---------------------------------------------------------------------------
# 平台读取：表情回应在受限组不触达（同时记录休眠标记）
# ---------------------------------------------------------------------------


async def test_restricted_emoji_like_not_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """受限组不得主动拉取表情回应，只记下休眠标记。"""
    probe = AdmissionProbe(admitted=False)
    install_admission_probe(monkeypatch, probe)
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    workflow = _workflow(repository, knowledge=RecordingKnowledgeWriter())
    repository.seed(make_proposal(clock=clock))
    bot = FakeVoteBot(fetch_users=["201", "202", "203"])

    result = await workflow.fetch_and_update_votes(
        bot,
        message_id=555,
        proposal_id=1,
    )

    assert result is None
    assert probe.business_calls, "表情读取前必须消费业务裁决"
    assert bot.fetch_calls == 0, "受限组不得拉取表情回应"
    assert repository.replace_votes_calls == []
    assert repository.dormant_calls == [1]


# ---------------------------------------------------------------------------
# AC3 — 编辑会话业务时钟冻结，PTTL 不续期
# ---------------------------------------------------------------------------


async def test_restricted_session_edit_session_state_is_frozen_and_no_pttl_renewal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """受限期间编辑会话不写入 Redis，业务存活时钟（PTTL）不续期。"""
    probe = AdmissionProbe(admitted=False, revision=1)
    install_admission_probe(monkeypatch, probe)
    redis = FakeSessionRedis()
    sessions = CustomSessionManager(redis_client=redis)
    workflow = _workflow(
        InMemoryProposalRepository(),
        knowledge=RecordingKnowledgeWriter(),
        sessions=sessions,
    )

    session = await workflow.create_edit_session(100, "editor", title="受限草稿")

    assert probe.adjudicate_count >= 1, "编辑会话写入前必须消费业务裁决"
    assert session is None, "受限组不得持久化编辑会话"
    assert redis.set_calls == 0
    assert redis.remaining_ttl(CustomSessionManager._key(100, "editor")) == -2


# ---------------------------------------------------------------------------
# AC7 — publication absence 不推断未发送，unknown 永不自动重发
# ---------------------------------------------------------------------------


async def test_publication_absence_is_unknown_and_never_auto_resends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """发布证据缺失时按 unknown 对待，永不自动重发，收尾经 fact 裁决。"""
    probe = AdmissionProbe(admitted=True)
    install_admission_probe(monkeypatch, probe)
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    repository.seed(
        make_proposal(
            clock=clock,
            status="failed",
            publication_key="stable-publication-key",
            publication_error_code="delivery_unknown",
            vote_message_id=None,
            publication_attempts=1,
        )
    )
    workflow = _workflow(repository, knowledge=RecordingKnowledgeWriter())
    send_calls = 0

    async def _send(_proposal: Proposal) -> object:
        nonlocal send_calls
        send_calls += 1
        return {"message_id": 123}

    with pytest.raises(ProposalPublicationReconciliationRequiredError):
        await workflow.publish_proposal(
            _draft(),
            remembered_message_id=None,
            send_message=_send,
            remember_message_id=_ignore_message_id,
        )

    assert send_calls == 0, "unknown 永不自动重发"
    assert probe.fact_calls, "publication absence 收尾必须经 fact_finalization 裁决"
    assert repository.claimed_ids == []


# ---------------------------------------------------------------------------
# AC8 — 受限群不发送也不补发采纳通知
# ---------------------------------------------------------------------------


async def test_no_approval_notification_resend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """受限组对已达标提案不提交知识、不发送也不补发采纳通知。"""
    probe = AdmissionProbe(admitted=False)
    install_admission_probe(monkeypatch, probe)
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    knowledge = RecordingKnowledgeWriter()
    workflow = _workflow(repository, knowledge=knowledge)
    repository.seed(
        make_proposal(
            clock=clock,
            status="voting",
            vote_count=3,
            required_votes=3,
        )
    )
    bot = FakeVoteBot()

    assert await workflow.approve_if_ready(bot, 1) is None

    assert probe.adjudicate_count >= 1, "采纳效果必须经业务裁决"
    assert knowledge.add_calls == []
    assert bot.sent_group_msg == [], "受限组不得发送采纳通知，且不得补发"
    assert repository.proposals[1].status == "voting"


# ---------------------------------------------------------------------------
# AC6 — 活跃租约严格拒绝 / 过期接管零重复嵌入 / 事实收尾不重复提交
# ---------------------------------------------------------------------------


async def test_active_approving_lease_rejects_concurrent_takeover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """活跃（未过期）``approving`` 租约必须被原子认领严格拒绝。"""
    probe = AdmissionProbe(admitted=True)
    install_admission_probe(monkeypatch, probe)
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    knowledge = RecordingKnowledgeWriter()
    workflow = _workflow(repository, knowledge=knowledge)
    repository.seed(
        make_proposal(
            clock=clock,
            status="approving",
            approval_token="active-token",
            approval_started_at=clock(),
        )
    )
    bot = FakeVoteBot()

    assert await workflow.approve_if_ready(bot, 1) is None
    assert await workflow.recover_pending_approvals(bot) == 0

    assert knowledge.add_calls == []
    assert bot.sent_group_msg == []
    assert repository.proposals[1].approval_token == "active-token"


async def test_expired_approving_lease_recovered_with_zero_duplicate_embedding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """租约过期 ``approving`` 由周期恢复接管：复用既有知识、零重复嵌入。"""
    probe = AdmissionProbe(admitted=True)
    install_admission_probe(monkeypatch, probe)
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    knowledge = RecordingKnowledgeWriter(
        existing={"komari_custom:proposal:1": 7777}
    )
    workflow = _workflow(repository, knowledge=knowledge)
    repository.seed(
        make_proposal(
            clock=clock,
            status="approving",
            approval_token="crashed-token",
            approval_started_at=clock()
            - timedelta(seconds=APPROVAL_LEASE_SECONDS + 120),
        )
    )
    bot = FakeVoteBot()

    completed = await workflow.recover_pending_approvals(bot)

    assert completed == 1
    assert knowledge.add_calls == ["komari_custom:proposal:1"]
    assert knowledge.embedding_calls == 0
    stored = repository.proposals[1]
    assert stored.status == "approved"
    assert stored.knowledge_id == 7777
    assert len(bot.sent_group_msg) == 1


async def test_null_approval_start_recovered_without_duplicate_embedding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``approval_started_at IS NULL`` 的陈旧认领同样被周期恢复接管。"""
    probe = AdmissionProbe(admitted=True)
    install_admission_probe(monkeypatch, probe)
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    knowledge = RecordingKnowledgeWriter(
        existing={"komari_custom:proposal:1": 8888}
    )
    workflow = _workflow(repository, knowledge=knowledge)
    repository.seed(
        make_proposal(
            clock=clock,
            status="approving",
            approval_token="orphan-token",
            approval_started_at=None,
        )
    )
    bot = FakeVoteBot()

    completed = await workflow.recover_pending_approvals(bot)

    assert completed == 1
    assert knowledge.embedding_calls == 0
    stored = repository.proposals[1]
    assert stored.status == "approved"
    assert stored.knowledge_id == 8888
    assert len(bot.sent_group_msg) == 1


async def test_approved_fact_finalization_no_duplicate_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """知识已提交但状态回填崩溃：租约内不重复提交，过期接管零额外嵌入。"""
    probe = AdmissionProbe(admitted=True)
    install_admission_probe(monkeypatch, probe)
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    knowledge = RecordingKnowledgeWriter()
    workflow = _workflow(repository, knowledge=knowledge)
    repository.seed(make_proposal(clock=clock))
    repository.mark_approved_none_count = 1
    bot = FakeVoteBot()

    assert await workflow.approve_if_ready(bot, 1) is None
    assert knowledge.embedding_calls == 1
    assert repository.proposals[1].status == "approving"

    # 活跃租约内重入：不重复 add / embedding。
    assert await workflow.approve_if_ready(bot, 1) is None
    assert knowledge.add_calls == ["komari_custom:proposal:1"]
    assert knowledge.embedding_calls == 1

    # 租约过期后接管：复用既有 knowledge_id，零额外嵌入。
    clock.advance(seconds=APPROVAL_LEASE_SECONDS + 1)
    assert await workflow.recover_pending_approvals(bot) == 1

    stored = repository.proposals[1]
    assert stored.status == "approved"
    assert stored.knowledge_id == knowledge.rows["komari_custom:proposal:1"]
    assert knowledge.embedding_calls == 1
    assert len(bot.sent_group_msg) == 1


async def test_knowledge_source_conflict_enters_closed_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """knowledge source_key 冲突进入 closed hold 并阻断后续采纳。"""
    probe = AdmissionProbe(admitted=True)
    install_admission_probe(monkeypatch, probe)
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    knowledge = RecordingKnowledgeWriter(conflict=True)
    workflow = _workflow(repository, knowledge=knowledge)
    repository.seed(make_proposal(clock=clock))
    bot = FakeVoteBot()

    with pytest.raises(KnowledgeSourceConflictError):
        await workflow.approve_if_ready(bot, 1)

    stored = repository.proposals[1]
    assert stored.status not in {"voting", "approving"}, (
        "知识冲突必须收敛到 closed hold，而不是可重试的评议状态"
    )
    assert stored.status == "hold"
    assert repository.release_calls == []
    assert await workflow.approve_if_ready(bot, 1) is None
    assert await workflow.recover_pending_approvals(bot) == 0
    assert len(bot.sent_group_msg) == 0


# ---------------------------------------------------------------------------
# AC4 — 同 revision 不重复领取租约，仅 revision 变化才重新裁决（生产路径）
# ---------------------------------------------------------------------------


async def test_publish_no_reclaim_same_revision_and_re_adjudicates_on_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同 revision 短截、新 revision 重裁决（全部走真实 ``publish_proposal``）。

    probe 序列：revision=1 admitted → 同 revision=1 → revision=2 restricted。
    可观察断言：认领次数（``repository.claimed_ids``）只增长在「新 revision 且
    admitted」的分支上；同 revision 的重复调用不新增认领；revision 变化才触发
    新一轮裁决。
    """
    probe = AdmissionProbe(admitted=True, revision=1)
    install_admission_probe(monkeypatch, probe)
    repository = InMemoryProposalRepository()
    workflow = _workflow(repository, knowledge=RecordingKnowledgeWriter())

    async def _send(_proposal: Proposal) -> object:
        msg = "模拟平台发送失败"
        raise RuntimeError(msg)

    def _definitive(_exc: object) -> bool:
        return True

    async def _attempt_publish() -> None:
        with pytest.raises(ProposalPublicationError):
            await workflow.publish_proposal(
                _draft(),
                remembered_message_id=None,
                send_message=_send,
                remember_message_id=_ignore_message_id,
                is_definitive_send_failure=_definitive,
            )

    # revision=1 admitted：首次认领并进入 failed/send_rejected（可重领）
    await _attempt_publish()
    first_claims = len(repository.claimed_ids)
    adjudications_after_first = probe.adjudicate_count
    assert first_claims == 1
    assert adjudications_after_first >= 1

    # 同 revision（仍为 1，admitted）：不得重复认领业务租约、不得重复裁决
    await _attempt_publish()
    assert len(repository.claimed_ids) == first_claims, "同 revision 不重复领取"
    assert probe.adjudicate_count == adjudications_after_first, (
        "同 revision 不重复触发裁决副作用"
    )

    # revision 变化为 2 且受限：重新裁决为受限，且不认领新租约
    probe.set_admitted(admitted=False, revision=2)
    await _attempt_publish()
    assert probe.adjudicate_count == adjudications_after_first + 1, (
        "新 revision 才重新裁决"
    )
    assert len(repository.claimed_ids) == first_claims, (
        "受限新 revision 不得认领业务租约"
    )


# ---------------------------------------------------------------------------
# AC5 — 恢复后换届轮换、同 epoch 去重、跨 epoch 可再投（真实工作流路径）
# ---------------------------------------------------------------------------


async def test_restore_rotates_vote_epoch_so_stale_dormant_votes_no_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """恢复后轮换 vote_epoch：休眠期平台累积旧票不得跨入新 epoch 触达采纳。"""
    probe = AdmissionProbe(admitted=True)
    install_admission_probe(monkeypatch, probe)
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    knowledge = RecordingKnowledgeWriter()
    workflow = _workflow(repository, knowledge=knowledge)
    repository.seed(
        make_proposal(
            clock=clock,
            status="voting",
            required_votes=2,
            vote_count=1,
            voted_users=["201"],
            vote_epoch=1,
        )
    )

    # 休眠（受限）期一次业务处理：不触达平台、不刷新投票。
    probe.set_admitted(admitted=False)
    dormant_bot = FakeVoteBot(fetch_users=["201", "202", "203"])
    await workflow.fetch_and_update_votes(
        dormant_bot,
        message_id=555,
        proposal_id=1,
    )
    assert dormant_bot.fetch_calls == 0, "休眠期不得读取表情回应"

    # 恢复准入：全量拉取把休眠期间平台累积旧票整批记为旧轮 baseline。
    probe.set_admitted(admitted=True)
    restored_bot = FakeVoteBot(fetch_users=["201", "202", "203"])
    restored = await workflow.fetch_and_update_votes(
        restored_bot,
        message_id=555,
        proposal_id=1,
    )
    assert restored_bot.fetch_calls == 1
    assert restored is not None
    assert restored.vote_count == 3
    assert repository.rotate_epoch_calls == [["201", "202", "203"]]
    assert restored.vote_epoch == 2

    assert await workflow.approve_if_ready(restored_bot, 1) is None

    assert repository.proposals[1].status != "approved", (
        "恢复轮换后，休眠期累积旧票不得成为新轮达标依据自动触发采纳"
    )
    assert knowledge.add_calls == [], "休眠期累积旧票不得触发重复 add_knowledge"


async def test_dormancy_epoch_skips_platform_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """休眠（受限）期间表情读取不触达平台、不刷新投票。"""
    probe = AdmissionProbe(admitted=False)
    install_admission_probe(monkeypatch, probe)
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    workflow = _workflow(repository, knowledge=RecordingKnowledgeWriter())
    repository.seed(make_proposal(clock=clock))
    bot = FakeVoteBot(fetch_users=["201", "202", "203"])

    await workflow.fetch_and_update_votes(bot, message_id=555, proposal_id=1)

    assert bot.fetch_calls == 0, "受限（休眠）不得读取表情回应"
    assert repository.replace_votes_calls == []


async def test_same_epoch_voter_dedup_through_production_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一 voter 在同一 epoch 重复回应只计一票（经真实 fetch 路径）。"""
    probe = AdmissionProbe(admitted=True)
    install_admission_probe(monkeypatch, probe)
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    workflow = _workflow(repository, knowledge=RecordingKnowledgeWriter())
    repository.seed(make_proposal(clock=clock, vote_count=0, voted_users=[]))
    bot = FakeVoteBot(fetch_users=["101", "101", "102"])

    await workflow.fetch_and_update_votes(bot, message_id=555, proposal_id=1)

    assert repository.replace_votes_calls == [["101", "102"]]
    assert repository.proposals[1].vote_count == 2


async def test_cross_epoch_voter_reeligible_through_production_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """上次 epoch 投过票的 voter 在新 epoch 仍可重新计入。"""
    probe = AdmissionProbe(admitted=True)
    install_admission_probe(monkeypatch, probe)
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    workflow = _workflow(repository, knowledge=RecordingKnowledgeWriter())
    repository.seed(
        make_proposal(
            clock=clock,
            required_votes=3,
            vote_count=1,
            voted_users=["201"],
            vote_epoch=1,
        )
    )
    bot = FakeVoteBot(fetch_users=["201", "202"])

    await workflow.fetch_and_update_votes(bot, message_id=555, proposal_id=1)

    assert repository.replace_votes_calls == [["201", "202"]]
    assert repository.proposals[1].vote_count == 2
