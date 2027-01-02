"""ProposalWorkflow 深层模块测试（发布 / 投票 / 采纳 / 恢复 / 编辑会话）。"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from komari_bot.plugins.komari_custom.session_manager import CustomSessionManager
from komari_bot.plugins.komari_custom.workflow import (
    _MAX_PROCESSED_REVISION_ENTRIES,
    APPROVAL_LEASE_SECONDS,
    KnowledgeSourceConflictError,
    ProposalPublicationDraft,
    ProposalPublicationError,
    ProposalPublicationInProgressError,
    ProposalPublicationReconciliationRequiredError,
    ProposalWorkflow,
    build_publication_key,
    extract_message_id,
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
    ScriptedAdmissionProbe,
    make_proposal,
)

if TYPE_CHECKING:
    from komari_bot.plugins.komari_custom.models import Proposal


def _draft(
    *,
    group_id: int = 100,
    publication_key: str = "stable-publication-key",
) -> ProposalPublicationDraft:
    return ProposalPublicationDraft(
        publication_key=publication_key,
        group_id=group_id,
        proposer_id=200,
        proposer_name="测试用户",
        title="测试提案",
        content="正文",
        required_votes=3,
        expire_hours=2,
    )


async def _ignore_message_id(_message_id: int) -> None:
    return None


def _workflow(
    repository: InMemoryProposalRepository,
    *,
    knowledge: RecordingKnowledgeWriter | None = None,
    config: FakeConfigReader | None = None,
    sessions: CustomSessionManager | None = None,
) -> tuple[ProposalWorkflow, RecordingKnowledgeWriter, FakeConfigReader]:
    """装配真实 ``ProposalWorkflow``（依赖全部为公开接缝上的替身）。"""
    writer = knowledge if knowledge is not None else RecordingKnowledgeWriter()
    reader = config if config is not None else FakeConfigReader()
    store = (
        sessions
        if sessions is not None
        else CustomSessionManager(redis_client=FakeSessionRedis())
    )
    workflow = ProposalWorkflow(
        repository=repository,
        sessions=store,
        config_reader=reader,
        knowledge=writer,
    )
    return workflow, writer, reader


# ---------------------------------------------------------------------------
# 发布状态机
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_publish_creates_voting_proposal_and_remembers_message_id() -> None:
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    workflow, _knowledge, _config = _workflow(repository)
    remembered: list[int] = []

    async def _send(_proposal: Proposal) -> object:
        return {"message_id": "7777"}

    async def _remember(message_id: int) -> None:
        remembered.append(message_id)

    proposal = await workflow.publish_proposal(
        _draft(),
        remembered_message_id=None,
        send_message=_send,
        remember_message_id=_remember,
    )

    assert proposal is not None
    assert proposal.status == "voting"
    assert proposal.vote_message_id == 7777
    assert remembered == [7777]
    assert repository.claimed_ids == [proposal.id]
    assert repository.claim_publication_calls == ["stable-publication-key"]


@pytest.mark.asyncio
async def test_definitive_send_rejection_blocks_same_revision_reclaim() -> None:
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    workflow, _knowledge, _config = _workflow(repository)
    send_calls = 0
    remembered_ids: list[int] = []

    async def _send(_proposal: Proposal) -> object:
        nonlocal send_calls
        send_calls += 1
        msg = "模拟 QQ 发送失败"
        raise RuntimeError(msg)

    async def _remember(message_id: int) -> None:
        remembered_ids.append(message_id)

    with pytest.raises(ProposalPublicationError) as exc_info:
        await workflow.publish_proposal(
            _draft(),
            remembered_message_id=None,
            send_message=_send,
            remember_message_id=_remember,
            is_definitive_send_failure=lambda _exc: True,
        )

    assert exc_info.value.error_code == "send_rejected"
    stored = repository.proposals[1]
    assert stored.status == "failed"
    assert stored.publication_error_code == "send_rejected"
    first_send_calls = send_calls

    # 同 effective revision 重复 publish：绝不重复领取业务租约、不重复投递。
    with pytest.raises(ProposalPublicationError) as retry_exc:
        await workflow.publish_proposal(
            _draft(),
            remembered_message_id=None,
            send_message=_send,
            remember_message_id=_remember,
            is_definitive_send_failure=lambda _exc: True,
        )

    assert retry_exc.value.error_code == "send_rejected"
    assert repository.claimed_ids == [1]
    assert send_calls == first_send_calls
    assert remembered_ids == []
    assert repository.proposals[1].publication_attempts == 1


@pytest.mark.asyncio
async def test_missing_message_id_marks_publication_failed() -> None:
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    workflow, _knowledge, _config = _workflow(repository)

    async def _send(_proposal: Proposal) -> object:
        return {"status": "ok"}

    with pytest.raises(
        ProposalPublicationReconciliationRequiredError
    ) as exc_info:
        await workflow.publish_proposal(
            _draft(),
            remembered_message_id=None,
            send_message=_send,
            remember_message_id=_ignore_message_id,
        )

    assert exc_info.value.error_code == "delivery_unknown"
    stored = repository.proposals[1]
    assert stored.status == "failed"
    assert stored.publication_error_code == "delivery_unknown"


@pytest.mark.asyncio
async def test_ambiguous_send_failure_requires_reconciliation_without_resend() -> None:
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    workflow, _knowledge, _config = _workflow(repository)
    send_calls = 0

    async def _send(_proposal: Proposal) -> object:
        nonlocal send_calls
        send_calls += 1
        msg = "模拟网络超时"
        raise TimeoutError(msg)

    with pytest.raises(ProposalPublicationReconciliationRequiredError):
        await workflow.publish_proposal(
            _draft(),
            remembered_message_id=None,
            send_message=_send,
            remember_message_id=_ignore_message_id,
        )
    with pytest.raises(ProposalPublicationReconciliationRequiredError):
        await workflow.publish_proposal(
            _draft(),
            remembered_message_id=None,
            send_message=_send,
            remember_message_id=_ignore_message_id,
        )

    assert send_calls == 1
    assert repository.proposals[1].publication_error_code == "delivery_unknown"


@pytest.mark.asyncio
async def test_retry_recovers_remembered_message_without_sending_again() -> None:
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    repository.complete_publication_error = RuntimeError("模拟数据库回填失败")
    workflow, _knowledge, _config = _workflow(repository)
    remembered_ids: list[int] = []
    send_calls = 0

    async def _send(_proposal: Proposal) -> object:
        nonlocal send_calls
        send_calls += 1
        return {"message_id": 8899}

    async def _remember(message_id: int) -> None:
        remembered_ids.append(message_id)

    with pytest.raises(RuntimeError, match="数据库回填失败"):
        await workflow.publish_proposal(
            _draft(),
            remembered_message_id=None,
            send_message=_send,
            remember_message_id=_remember,
        )

    assert remembered_ids == [8899]
    assert repository.proposals[1].status == "publishing"

    recovered = await workflow.publish_proposal(
        _draft(),
        remembered_message_id=8899,
        send_message=_send,
        remember_message_id=_remember,
    )

    assert recovered is not None
    assert recovered.status == "voting"
    assert recovered.vote_message_id == 8899
    assert send_calls == 1


@pytest.mark.asyncio
async def test_concurrent_confirm_only_allows_one_platform_send() -> None:
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    workflow, _knowledge, _config = _workflow(repository)
    send_started = asyncio.Event()
    allow_send_to_finish = asyncio.Event()
    send_calls = 0

    async def _send(_proposal: Proposal) -> object:
        nonlocal send_calls
        send_calls += 1
        send_started.set()
        await allow_send_to_finish.wait()
        return {"message_id": 9900}

    first_task = asyncio.create_task(
        workflow.publish_proposal(
            _draft(),
            remembered_message_id=None,
            send_message=_send,
            remember_message_id=_ignore_message_id,
        )
    )
    await send_started.wait()

    with pytest.raises(ProposalPublicationInProgressError):
        await workflow.publish_proposal(
            _draft(),
            remembered_message_id=None,
            send_message=_send,
            remember_message_id=_ignore_message_id,
        )

    allow_send_to_finish.set()
    published = await first_task

    assert published is not None
    assert published.status == "voting"
    assert send_calls == 1


@pytest.mark.asyncio
async def test_already_published_retry_is_side_effect_free() -> None:
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    workflow, _knowledge, _config = _workflow(repository)

    async def _send(_proposal: Proposal) -> object:
        return {"message_id": 1234}

    first = await workflow.publish_proposal(
        _draft(),
        remembered_message_id=None,
        send_message=_send,
        remember_message_id=_ignore_message_id,
    )

    async def _must_not_send(_proposal: Proposal) -> object:
        raise AssertionError("已发布提案不应再次发送")

    second = await workflow.publish_proposal(
        _draft(),
        remembered_message_id=None,
        send_message=_must_not_send,
        remember_message_id=_ignore_message_id,
    )

    assert first is not None
    assert second is not None
    assert second.id == first.id
    assert repository.claimed_ids == [first.id]


def test_publication_key_is_stable_and_hides_source_identifiers() -> None:
    first = build_publication_key(100, "200", "2026-07-16T12:00:00+08:00")
    second = build_publication_key(100, "200", "2026-07-16T12:00:00+08:00")

    assert first == second
    assert len(first) == 64
    assert "100" not in first
    assert "200" not in first


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        ({"message_id": "123"}, 123),
        (SimpleNamespace(message_id=456), 456),
        ({"message_id": "invalid"}, None),
        ({}, None),
    ],
)
def test_extract_message_id(response: object, expected: int | None) -> None:
    assert extract_message_id(response) == expected


# ---------------------------------------------------------------------------
# 投票同步（含休眠与换届）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fetch_votes_replaces_stale_count_with_empty_snapshot() -> None:
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    workflow, _knowledge, _config = _workflow(repository)
    repository.seed(
        make_proposal(clock=clock, vote_count=1, voted_users=["201"])
    )
    bot = FakeVoteBot(fetch_users=[])

    result = await workflow.fetch_and_update_votes(
        bot,
        message_id=555,
        proposal_id=1,
    )

    assert result is not None
    assert result.vote_count == 0
    assert repository.replace_votes_calls == [[]]
    assert bot.fetch_emoji_ids == ["128077"]


@pytest.mark.asyncio
async def test_fetch_votes_excludes_proposer_bot_and_duplicates() -> None:
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    workflow, _knowledge, _config = _workflow(repository)
    repository.seed(make_proposal(clock=clock))
    bot = FakeVoteBot(
        fetch_users=[
            {"user_id": "200"},
            {"user_id": "669293859"},
            {"user_id": "201"},
            {"user_id": "201"},
        ]
    )

    await workflow.fetch_and_update_votes(bot, message_id=555, proposal_id=1)

    assert repository.replace_votes_calls == [["201"]]


@pytest.mark.asyncio
async def test_fetch_votes_ignores_other_emoji_ids() -> None:
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    workflow, _knowledge, _config = _workflow(repository)
    repository.seed(make_proposal(clock=clock))
    bot = FakeVoteBot(
        fetch_result={
            "users": [
                {"user_id": "201", "emoji_id": "1"},
                {"user_id": "202", "emoji_id": "128077"},
            ]
        }
    )

    await workflow.fetch_and_update_votes(bot, message_id=555, proposal_id=1)

    assert repository.replace_votes_calls == [["202"]]


@pytest.mark.asyncio
async def test_restricted_group_marks_dormant_without_platform_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = AdmissionProbe(admitted=False)
    install_admission_probe(monkeypatch, probe)
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    workflow, _knowledge, _config = _workflow(repository)
    repository.seed(make_proposal(clock=clock))
    bot = FakeVoteBot(fetch_users=["201", "202", "203"])

    result = await workflow.fetch_and_update_votes(
        bot,
        message_id=555,
        proposal_id=1,
    )

    assert result is None
    assert probe.business_calls
    assert bot.fetch_calls == 0
    assert repository.dormant_calls == [1]
    assert repository.proposals[1].dormant_seen is True
    assert repository.replace_votes_calls == []


@pytest.mark.asyncio
async def test_restore_rotates_vote_epoch_and_ignores_dormant_votes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = AdmissionProbe(admitted=False)
    install_admission_probe(monkeypatch, probe)
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    workflow, knowledge, _config = _workflow(repository)
    repository.seed(
        make_proposal(
            clock=clock,
            required_votes=2,
            vote_count=1,
            voted_users=["201"],
        )
    )
    dormant_bot = FakeVoteBot(fetch_users=["201", "202", "203"])

    await workflow.fetch_and_update_votes(
        dormant_bot,
        message_id=555,
        proposal_id=1,
    )
    assert dormant_bot.fetch_calls == 0

    probe.set_admitted(admitted=True, revision=1)
    restored_bot = FakeVoteBot(fetch_users=["201", "202", "203"])
    rotated = await workflow.fetch_and_update_votes(
        restored_bot,
        message_id=555,
        proposal_id=1,
    )

    assert restored_bot.fetch_calls == 1
    assert rotated is not None
    assert repository.rotate_epoch_calls == [["201", "202", "203"]]
    assert rotated.vote_epoch == 2
    assert rotated.dormant_seen is False

    # 休眠期平台累积的旧票整批进入 baseline，不得触发采纳。
    assert await workflow.approve_if_ready(restored_bot, 1) is None
    assert knowledge.add_calls == []

    # 新轮新增两名投票者后达标。
    await workflow.fetch_and_update_votes(
        FakeVoteBot(fetch_users=["201", "202", "203", "204", "205"]),
        message_id=555,
        proposal_id=1,
    )
    approved = await workflow.approve_if_ready(restored_bot, 1)

    assert approved is not None
    assert approved.status == "approved"


@pytest.mark.asyncio
async def test_sync_votes_and_approve_fetches_then_approves() -> None:
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    workflow, knowledge, _config = _workflow(repository)
    repository.seed(
        make_proposal(
            clock=clock,
            required_votes=2,
            vote_count=1,
            voted_users=["201"],
        )
    )
    bot = FakeVoteBot(fetch_users=["201", "202"])

    result = await workflow.sync_votes_and_approve(bot, 1)

    assert bot.fetch_calls == 1
    assert knowledge.add_calls == ["komari_custom:proposal:1"]
    assert result is not None
    assert result.status == "approved"
    assert len(bot.sent_group_msg) == 1


@pytest.mark.asyncio
async def test_sync_votes_and_approve_returns_latest_snapshot_while_leasing() -> None:
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    workflow, knowledge, _config = _workflow(repository)
    repository.seed(
        make_proposal(
            clock=clock,
            status="approving",
            approval_token="active-token",
            approval_started_at=clock(),
        )
    )
    bot = FakeVoteBot(fetch_users=["201", "202", "203"])

    result = await workflow.sync_votes_and_approve(bot, 1)

    assert bot.fetch_calls == 0
    assert knowledge.add_calls == []
    assert result is not None
    assert result.status == "approving"
    assert result.approval_token == "active-token"


@pytest.mark.asyncio
async def test_handle_emoji_reaction_uses_vote_message_lookup() -> None:
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    workflow, knowledge, _config = _workflow(repository)
    repository.seed(
        make_proposal(
            clock=clock,
            required_votes=2,
            vote_count=1,
            voted_users=["201"],
        )
    )
    bot = FakeVoteBot(fetch_users=["201", "202"])

    result = await workflow.handle_emoji_reaction(
        bot,
        group_id=100,
        message_id=555,
    )

    assert bot.fetch_calls == 1
    assert knowledge.add_calls == ["komari_custom:proposal:1"]
    assert result is not None
    assert result.status == "approved"


@pytest.mark.asyncio
async def test_handle_emoji_reaction_marks_dormant_when_restricted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = AdmissionProbe(admitted=False)
    install_admission_probe(monkeypatch, probe)
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    workflow, knowledge, _config = _workflow(repository)
    repository.seed(make_proposal(clock=clock))
    bot = FakeVoteBot(fetch_users=["201", "202", "203"])

    result = await workflow.handle_emoji_reaction(
        bot,
        group_id=100,
        message_id=555,
    )

    # 返回最新快照；受限期不触达平台、不采纳、不通知，仅记下休眠标记。
    assert result is not None
    assert result.status == "voting"
    assert bot.fetch_calls == 0
    assert repository.dormant_calls == [1]
    assert knowledge.add_calls == []


@pytest.mark.asyncio
async def test_handle_emoji_reaction_ignores_foreign_group_and_disabled_switch() -> None:
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    workflow, _knowledge, config = _workflow(repository)
    repository.seed(make_proposal(clock=clock))
    bot = FakeVoteBot(fetch_users=["201", "202", "203"])

    assert (
        await workflow.handle_emoji_reaction(
            bot,
            group_id=999,
            message_id=555,
        )
        is None
    )
    assert bot.fetch_calls == 0

    config.set_enabled(enabled=False)
    assert (
        await workflow.handle_emoji_reaction(
            bot,
            group_id=100,
            message_id=555,
        )
        is None
    )
    assert bot.fetch_calls == 0


# ---------------------------------------------------------------------------
# 采纳：并发、租约、过期接管、幂等
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_approval_only_writes_one_knowledge_entry() -> None:
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    workflow, knowledge, _config = _workflow(repository)
    repository.seed(make_proposal(clock=clock))
    bot = FakeVoteBot()

    results = await asyncio.gather(
        workflow.approve_if_ready(bot, 1),
        workflow.approve_if_ready(bot, 1),
    )

    assert knowledge.add_calls == ["komari_custom:proposal:1"]
    assert sum(1 for item in results if item is not None) == 1
    assert len(bot.sent_group_msg) == 1
    assert repository.proposals[1].status == "approved"


@pytest.mark.asyncio
async def test_active_approving_lease_rejects_concurrent_reentry() -> None:
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    workflow, knowledge, _config = _workflow(repository)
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
    assert await workflow.approve_if_ready(bot, 1) is None

    assert knowledge.add_calls == []
    assert repository.claim_lease_values == [
        APPROVAL_LEASE_SECONDS,
        APPROVAL_LEASE_SECONDS,
    ]
    assert repository.proposals[1].approval_token == "active-token"
    assert bot.sent_group_msg == []


@pytest.mark.asyncio
async def test_expired_approving_lease_is_taken_over_by_recovery() -> None:
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    knowledge = RecordingKnowledgeWriter(
        existing={"komari_custom:proposal:1": 4242}
    )
    workflow, knowledge, _config = _workflow(repository, knowledge=knowledge)
    repository.seed(
        make_proposal(
            clock=clock,
            status="approving",
            approval_token="crashed-token",
            approval_started_at=clock()
            - timedelta(seconds=APPROVAL_LEASE_SECONDS + 60),
        )
    )
    bot = FakeVoteBot()

    completed = await workflow.recover_pending_approvals(bot)

    assert completed == 1
    assert knowledge.add_calls == ["komari_custom:proposal:1"]
    assert knowledge.embedding_calls == 0
    stored = repository.proposals[1]
    assert stored.status == "approved"
    assert stored.knowledge_id == 4242
    assert stored.approval_token is None
    assert len(bot.sent_group_msg) == 1


@pytest.mark.asyncio
async def test_null_approval_start_is_taken_over_by_recovery() -> None:
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    workflow, knowledge, _config = _workflow(repository)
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
    assert knowledge.embedding_calls == 1
    stored = repository.proposals[1]
    assert stored.status == "approved"
    assert stored.knowledge_id == knowledge.rows["komari_custom:proposal:1"]
    assert len(bot.sent_group_msg) == 1


@pytest.mark.asyncio
async def test_post_commit_backfill_crash_recovers_without_reembedding() -> None:
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    workflow, knowledge, _config = _workflow(repository)
    repository.seed(make_proposal(clock=clock))
    repository.mark_approved_none_count = 1
    bot = FakeVoteBot()

    first = await workflow.approve_if_ready(bot, 1)

    assert first is None
    stored = repository.proposals[1]
    assert stored.status == "approving"
    assert stored.knowledge_id is None
    assert knowledge.embedding_calls == 1
    knowledge_id = knowledge.rows["komari_custom:proposal:1"]

    # 租约未过期：重入不得再次提交知识（认领被严格拒绝）。
    assert await workflow.approve_if_ready(bot, 1) is None
    assert knowledge.add_calls == ["komari_custom:proposal:1"]
    assert knowledge.embedding_calls == 1

    # 租约过期后周期恢复接管：复用既有 knowledge_id，零重复嵌入。
    clock.advance(seconds=APPROVAL_LEASE_SECONDS + 1)
    completed = await workflow.recover_pending_approvals(bot)

    assert completed == 1
    final = repository.proposals[1]
    assert final.status == "approved"
    assert final.knowledge_id == knowledge_id
    assert knowledge.embedding_calls == 1
    assert knowledge.add_calls == [
        "komari_custom:proposal:1",
        "komari_custom:proposal:1",
    ]
    assert len(bot.sent_group_msg) == 1


@pytest.mark.asyncio
async def test_transient_knowledge_failure_releases_approval() -> None:
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    knowledge = RecordingKnowledgeWriter(transient_failures=1)
    workflow, knowledge, _config = _workflow(repository, knowledge=knowledge)
    repository.seed(make_proposal(clock=clock))
    bot = FakeVoteBot()

    with pytest.raises(RuntimeError, match="模拟知识写入失败"):
        await workflow.approve_if_ready(bot, 1)

    stored = repository.proposals[1]
    assert stored.status == "voting"
    assert stored.approval_token is None
    assert stored.approval_started_at is None
    assert [call[0] for call in repository.release_calls] == [1]
    assert repository.mark_approved_calls == []
    assert repository.hold_calls == []

    approved = await workflow.approve_if_ready(bot, 1)

    assert approved is not None
    assert approved.status == "approved"
    assert knowledge.embedding_calls == 1


@pytest.mark.asyncio
async def test_knowledge_source_conflict_enters_hold_and_blocks_reclaim() -> None:
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    knowledge = RecordingKnowledgeWriter(conflict=True)
    workflow, knowledge, _config = _workflow(repository, knowledge=knowledge)
    repository.seed(make_proposal(clock=clock))
    bot = FakeVoteBot()

    with pytest.raises(KnowledgeSourceConflictError):
        await workflow.approve_if_ready(bot, 1)

    stored = repository.proposals[1]
    assert stored.status == "hold"
    assert stored.publication_error_code == "knowledge_source_conflict"
    assert repository.release_calls == []
    assert [(call[0], call[2]) for call in repository.hold_calls] == [
        (1, "knowledge_source_conflict")
    ]

    # closed hold 阻断后续认领与周期恢复。
    assert await workflow.approve_if_ready(bot, 1) is None
    assert await workflow.recover_pending_approvals(bot) == 0
    assert knowledge.add_calls == ["komari_custom:proposal:1"]


@pytest.mark.asyncio
async def test_recovery_isolates_single_proposal_failure() -> None:
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    knowledge = RecordingKnowledgeWriter(
        failing_source_keys={"komari_custom:proposal:2"}
    )
    workflow, knowledge, _config = _workflow(repository, knowledge=knowledge)
    repository.seed(make_proposal(clock=clock, proposal_id=1))
    repository.seed(make_proposal(clock=clock, proposal_id=2))
    bot = FakeVoteBot()

    completed = await workflow.recover_pending_approvals(bot)

    assert completed == 1
    assert repository.proposals[1].status == "approved"
    assert repository.proposals[2].status == "voting"
    assert knowledge.add_calls == [
        "komari_custom:proposal:1",
        "komari_custom:proposal:2",
    ]
    assert len(bot.sent_group_msg) == 1


@pytest.mark.asyncio
async def test_notification_skipped_when_admission_revoked_after_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """知识已提交、通知前被撤销：仍标记 approved，但零通知且不补发。"""
    probe = ScriptedAdmissionProbe(admitted_calls=2)
    install_admission_probe(monkeypatch, probe)
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    workflow, knowledge, _config = _workflow(repository)
    repository.seed(make_proposal(clock=clock))
    bot = FakeVoteBot()

    approved = await workflow.approve_if_ready(bot, 1)

    assert approved is not None
    assert approved.status == "approved"
    assert knowledge.add_calls == ["komari_custom:proposal:1"]
    assert bot.sent_group_msg == []
    # 入口裁决 + 认领后复核获准，提交后的通知裁决受限。
    assert len(probe.business_calls) == 3


@pytest.mark.asyncio
async def test_claim_aborted_when_admission_revoked_before_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """认领后、不可逆提交前被撤销：释放认领、零知识写入、零通知。"""
    probe = ScriptedAdmissionProbe(admitted_calls=1)
    install_admission_probe(monkeypatch, probe)
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    workflow, knowledge, _config = _workflow(repository)
    repository.seed(make_proposal(clock=clock))
    bot = FakeVoteBot()

    approved = await workflow.approve_if_ready(bot, 1)

    assert approved is None
    assert knowledge.add_calls == []
    assert knowledge.embedding_calls == 0
    assert bot.sent_group_msg == []
    stored = repository.proposals[1]
    assert stored.status == "voting"
    assert stored.approval_token is None
    assert [call[0] for call in repository.release_calls] == [1]


@pytest.mark.asyncio
async def test_expired_takeover_revoked_before_commit_stays_approving(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """接管过期租约时被撤销：不得回退 voting（保留已过期的 approving 行）。"""
    probe = ScriptedAdmissionProbe(admitted_calls=1)
    install_admission_probe(monkeypatch, probe)
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    workflow, knowledge, _config = _workflow(repository)
    repository.seed(
        make_proposal(
            clock=clock,
            status="approving",
            approval_token="crashed-token",
            approval_started_at=clock()
            - timedelta(seconds=APPROVAL_LEASE_SECONDS + 60),
            expired_at=clock() - timedelta(hours=3),
        )
    )
    bot = FakeVoteBot()

    approved = await workflow.approve_if_ready(bot, 1)

    assert approved is None
    assert knowledge.add_calls == []
    assert bot.sent_group_msg == []
    assert repository.release_calls == []
    stored = repository.proposals[1]
    assert stored.status == "approving"
    assert stored.approval_token is not None


# ---------------------------------------------------------------------------
# 编辑会话（准入门在业务编排层，Redis Adapter 策略无感）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_restricted_group_cannot_create_or_mutate_edit_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = AdmissionProbe(admitted=False)
    install_admission_probe(monkeypatch, probe)
    redis = FakeSessionRedis()
    sessions = CustomSessionManager(redis_client=redis)
    workflow, _knowledge, _config = _workflow(
        InMemoryProposalRepository(),
        sessions=sessions,
    )

    assert (
        await workflow.create_edit_session(100, "editor", title="受限草稿")
        is None
    )
    assert await workflow.append_edit_text(100, "editor", "受限追加") is None
    assert await workflow.get_edit_session(100, "editor") is None
    assert redis.set_calls == 0
    assert redis.remaining_ttl(CustomSessionManager._key(100, "editor")) == -2


@pytest.mark.asyncio
async def test_revoked_admission_freezes_existing_edit_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = AdmissionProbe(admitted=True)
    install_admission_probe(monkeypatch, probe)
    redis = FakeSessionRedis()
    sessions = CustomSessionManager(redis_client=redis)
    workflow, _knowledge, _config = _workflow(
        InMemoryProposalRepository(),
        sessions=sessions,
    )
    created = await workflow.create_edit_session(100, "editor", title="原标题")
    assert created is not None
    key = CustomSessionManager._key(100, "editor")
    ttl_before = redis.remaining_ttl(key)
    sets_before = redis.set_calls

    probe.set_admitted(admitted=False, revision=2)

    assert await workflow.append_edit_text(100, "editor", "受限追加") is None
    assert redis.set_calls == sets_before
    assert redis.remaining_ttl(key) == ttl_before
    assert await workflow.get_edit_session(100, "editor") is None
    await workflow.cancel_edit_session(100, "editor")
    assert redis.remaining_ttl(key) == ttl_before


@pytest.mark.asyncio
async def test_admitted_group_edits_session_through_workflow() -> None:
    redis = FakeSessionRedis()
    sessions = CustomSessionManager(redis_client=redis)
    workflow, _knowledge, _config = _workflow(
        InMemoryProposalRepository(),
        sessions=sessions,
    )

    created = await workflow.create_edit_session(100, "editor", title=" 标题 ")
    assert created is not None
    assert created.title == "标题"

    appended = await workflow.append_edit_text(100, "editor", "第二行")
    assert appended is not None
    assert appended.title.splitlines() == ["标题", "第二行"]

    replaced = await workflow.replace_edit_text(
        100,
        "editor",
        "第二行",
        "替换行",
    )
    assert replaced is not None
    assert replaced.title.splitlines() == ["标题", "替换行"]

    undone = await workflow.undo_edit(100, "editor")
    assert undone is not None
    assert undone.title.splitlines() == ["标题", "第二行"]

    content_phase = await workflow.set_edit_phase(100, "editor", "content")
    assert content_phase is not None
    assert content_phase.phase == "content"

    with_content = await workflow.append_edit_text(100, "editor", "正文内容")
    assert with_content is not None
    assert with_content.content == "正文内容"

    deleted = await workflow.delete_edit_text(100, "editor", "正文内容")
    assert deleted is not None
    assert deleted.content == ""

    remembered = await workflow.remember_publication_message_id(
        100,
        "editor",
        9988,
    )
    assert remembered.publication_message_id == 9988

    await workflow.cancel_edit_session(100, "editor")
    assert redis.remaining_ttl(CustomSessionManager._key(100, "editor")) == -2


def test_is_group_enabled_requires_group_admission_and_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = AdmissionProbe(admitted=True)
    install_admission_probe(monkeypatch, probe)
    config = FakeConfigReader()
    workflow, _knowledge, _ = _workflow(
        InMemoryProposalRepository(),
        config=config,
    )

    assert workflow.is_group_enabled(100) is True
    assert workflow.is_group_enabled(0) is False

    config.set_enabled(enabled=False)
    assert workflow.is_group_enabled(100) is False

    config.set_enabled(enabled=True)
    probe.set_admitted(admitted=False, revision=2)
    assert workflow.is_group_enabled(100) is False


@pytest.mark.asyncio
async def test_transient_failure_during_expired_takeover_keeps_approving() -> None:
    """过期租约接管遇瞬时知识失败：不得回退 voting，等下一次租约过期恢复。

    投票期（``expired_at``）早已结束的行若被回退到 ``voting``，会被
    ``cleanup_expired()`` 永久删除且重新开放投票覆盖；因此接管失败必须留在
    ``approving`` 由周期恢复续跑。
    """
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    knowledge = RecordingKnowledgeWriter(transient_failures=1)
    workflow, knowledge, _config = _workflow(repository, knowledge=knowledge)
    repository.seed(
        make_proposal(
            clock=clock,
            status="approving",
            approval_token="crashed-token",
            approval_started_at=clock()
            - timedelta(seconds=APPROVAL_LEASE_SECONDS + 60),
            expired_at=clock() - timedelta(hours=3),
        )
    )
    bot = FakeVoteBot()

    with pytest.raises(RuntimeError, match="模拟知识写入失败"):
        await workflow.approve_if_ready(bot, 1)

    stored = repository.proposals[1]
    assert stored.status == "approving"
    assert stored.approval_token is not None
    assert repository.release_calls == []
    assert knowledge.embedding_calls == 0

    clock.advance(seconds=APPROVAL_LEASE_SECONDS + 1)
    completed = await workflow.recover_pending_approvals(bot)

    assert completed == 1
    final = repository.proposals[1]
    assert final.status == "approved"
    assert final.knowledge_id == knowledge.rows["komari_custom:proposal:1"]
    assert len(bot.sent_group_msg) == 1


@pytest.mark.asyncio
async def test_publish_aborts_before_platform_send_when_admission_revoked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """发布认领后、平台投递前被撤销：按确定未投递收敛，零平台发送。"""
    probe = ScriptedAdmissionProbe(admitted_calls=1)
    install_admission_probe(monkeypatch, probe)
    clock = FakeClock()
    repository = InMemoryProposalRepository(clock=clock)
    workflow, _knowledge, _config = _workflow(repository)
    send_calls = 0

    async def _send(_proposal: Proposal) -> object:
        nonlocal send_calls
        send_calls += 1
        return {"message_id": 1234}

    published = await workflow.publish_proposal(
        _draft(),
        remembered_message_id=None,
        send_message=_send,
        remember_message_id=_ignore_message_id,
    )

    assert published is None
    assert send_calls == 0
    stored = repository.proposals[1]
    assert stored.status == "failed"
    assert stored.publication_error_code == "send_rejected"
    assert stored.vote_message_id is None


def test_processed_revision_cache_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """发布认领的 revision 缓存必须定量上限，长生命周期进程不得无界增长。"""
    probe = AdmissionProbe(admitted=True)
    install_admission_probe(monkeypatch, probe)
    workflow, _knowledge, _config = _workflow(InMemoryProposalRepository())

    for index in range(_MAX_PROCESSED_REVISION_ENTRIES + 8):
        workflow._proceed_at_revision(f"key-{index}", 100)

    assert len(workflow._processed_revision) == _MAX_PROCESSED_REVISION_ENTRIES
    assert "key-0" not in workflow._processed_revision
    last_key = f"key-{_MAX_PROCESSED_REVISION_ENTRIES + 7}"
    assert last_key in workflow._processed_revision
