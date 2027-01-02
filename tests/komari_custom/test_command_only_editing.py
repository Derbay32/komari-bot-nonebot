"""komari_custom 命令式编辑路径测试。"""

from __future__ import annotations

import asyncio

import pytest
from pydantic import ValidationError

from komari_bot.llm.content_budget import ContentValidationError
from komari_bot.plugins.komari_custom.models import SessionData
from komari_bot.plugins.komari_custom.session_manager import (
    SESSION_TTL_SECONDS,
    CustomSessionManager,
)
from komari_bot.plugins.komari_custom.workflow import ProposalPublicationDraft
from tests.group_admission.custom_acceptance_support import (
    AdmissionProbe,
    install_admission_probe,
)
from tests.komari_custom.workflow_support import FakeSessionRedis


class _BarrierRedis(FakeSessionRedis):
    """在两个并发读之间插入栅栏，逼出读-改-写冲突（CAS 重放）。"""

    def __init__(self) -> None:
        super().__init__()
        self.barrier_enabled = False
        self._barrier_reads = 0
        self._barrier = asyncio.Event()

    async def get(self, key: str) -> str | None:
        captured = await super().get(key)
        if self.barrier_enabled and self._barrier_reads < 2:
            self._barrier_reads += 1
            if self._barrier_reads == 2:
                self._barrier.set()
            await self._barrier.wait()
        return captured


@pytest.fixture
def fake_redis() -> FakeSessionRedis:
    return FakeSessionRedis()


@pytest.fixture
def manager(fake_redis: FakeSessionRedis) -> CustomSessionManager:
    return CustomSessionManager(redis_client=fake_redis)


@pytest.mark.asyncio
async def test_new_with_title_creates_session_title(
    manager: CustomSessionManager,
) -> None:
    session = await manager.create_session(100, "200", title=" 标题 ")

    assert session is not None
    assert session.title == "标题"
    saved = await manager.get_session(100, "200")
    assert saved is not None
    assert saved.title == "标题"
    assert saved.phase == "title"
    assert saved.version == 1


@pytest.mark.asyncio
async def test_concurrent_appends_replay_on_latest_session_without_lost_update() -> None:
    redis = _BarrierRedis()
    first = CustomSessionManager(redis_client=redis)
    second = CustomSessionManager(redis_client=redis)
    await first.create_session(100, "200", title="原标题")
    redis.barrier_enabled = True

    await asyncio.gather(
        first.append_text(100, "200", "来自 worker A"),
        second.append_text(100, "200", "来自 worker B"),
    )

    saved = await first.get_session(100, "200")
    assert saved is not None
    assert set(saved.title.splitlines()) == {
        "原标题",
        "来自 worker A",
        "来自 worker B",
    }
    assert saved.version == 3
    assert len(saved.undo_stack) == 2


@pytest.mark.asyncio
async def test_new_without_title_then_append_title(
    manager: CustomSessionManager,
) -> None:
    await manager.create_session(100, "200")

    session = await manager.append_text(100, "200", "标题文本")

    assert session.title == "标题文本"
    assert session.content == ""
    assert session.undo_stack[-1].action == "append"
    assert session.undo_stack[-1].field == "title"


@pytest.mark.asyncio
async def test_confirm_to_content_then_append_content(
    manager: CustomSessionManager,
) -> None:
    await manager.create_session(100, "200", title="标题")
    session = await manager.set_phase(100, "200", "content")

    assert session.phase == "content"

    session = await manager.append_text(100, "200", "正文文本")

    assert session.title == "标题"
    assert session.content == "正文文本"
    assert session.undo_stack[-1].field == "content"


@pytest.mark.asyncio
async def test_append_rejected_in_review_phase(
    manager: CustomSessionManager,
) -> None:
    await manager.create_session(100, "200", title="标题")
    await manager.set_phase(100, "200", "content")
    await manager.append_text(100, "200", "正文文本")
    await manager.set_phase(100, "200", "review")

    with pytest.raises(ValueError, match="当前阶段不能追加内容"):
        await manager.append_text(100, "200", "不能写入")

    saved = await manager.get_session(100, "200")
    assert saved is not None
    assert saved.content == "正文文本"


@pytest.mark.asyncio
async def test_oversized_append_keeps_saved_draft_unchanged(
    manager: CustomSessionManager,
) -> None:
    await manager.create_session(100, "200", title="原标题")

    with pytest.raises(ContentValidationError, match="提案标题超过"):
        await manager.append_text(100, "200", "新" * 129)

    saved = await manager.get_session(100, "200")
    assert saved is not None
    assert saved.title == "原标题"
    assert saved.undo_stack == []


@pytest.mark.asyncio
async def test_proposal_content_enforces_estimated_token_budget(
    manager: CustomSessionManager,
) -> None:
    await manager.create_session(100, "200", title="标题")
    await manager.set_phase(100, "200", "content")

    with pytest.raises(ContentValidationError, match="估算 token 上限"):
        await manager.append_text(100, "200", "测" * 4_097)

    saved = await manager.get_session(100, "200")
    assert saved is not None
    assert saved.content == ""


def test_session_model_validates_assignment_and_publication_draft() -> None:
    with pytest.raises(ValidationError, match="提案标题超过"):
        SessionData(title="题" * 129)

    session = SessionData(title="标题")
    with pytest.raises(ValidationError, match="提案正文超过"):
        session.content = "正" * 8_001

    with pytest.raises(ContentValidationError, match="提案标题超过"):
        ProposalPublicationDraft(
            publication_key="key",
            group_id=100,
            proposer_id=200,
            proposer_name="测试用户",
            title="题" * 129,
            content="正文",
            required_votes=3,
            expire_hours=2,
        )


@pytest.mark.asyncio
async def test_legacy_prompt_message_ids_are_ignored(
    fake_redis: FakeSessionRedis,
    manager: CustomSessionManager,
) -> None:
    key = manager._key(100, "200")
    fake_redis.values[key] = (
        '{"phase":"title","title":"标题","content":"",'
        '"prompt_message_ids":[123],"undo_stack":[],"created_at":"2026-06-08T00:00:00+08:00"}',
        SESSION_TTL_SECONDS,
    )

    session = await manager.get_session(100, "200")

    assert session is not None
    assert session.title == "标题"


@pytest.mark.asyncio
async def test_publication_message_id_is_saved_in_editing_session(
    manager: CustomSessionManager,
) -> None:
    await manager.create_session(100, "200", title="标题")

    session = await manager.remember_publication_message_id(100, "200", 9988)

    assert session.publication_message_id == 9988
    saved = await manager.get_session(100, "200")
    assert saved is not None
    assert saved.publication_message_id == 9988


@pytest.mark.asyncio
async def test_session_manager_is_policy_agnostic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """受限准入下 Redis 适配层仍然可用：裁决只在业务编排层。

    ADR-0012 要求低层持久化 Adapter 策略无感；冻结/拒绝写入必须由
    ``ProposalWorkflow`` 在调用适配器之前裁决，适配器自身绝不消费准入。
    """
    probe = AdmissionProbe(admitted=False)
    install_admission_probe(monkeypatch, probe)
    redis = FakeSessionRedis()
    manager = CustomSessionManager(redis_client=redis)

    session = await manager.create_session(100, "200", title="受限草稿")
    appended = await manager.append_text(100, "200", "第二行")

    assert session.title == "受限草稿"
    assert appended.title.splitlines() == ["受限草稿", "第二行"]
    assert probe.adjudicate_count == 0
    assert redis.remaining_ttl(manager._key(100, "200")) > 0


@pytest.mark.asyncio
async def test_session_manager_instances_do_not_share_client_or_lock() -> None:
    """实例级客户端与 loop 绑定锁：两个实例互不串行、互不共享连接。"""
    first_redis = FakeSessionRedis()
    second_redis = FakeSessionRedis()
    first = CustomSessionManager(redis_client=first_redis)
    second = CustomSessionManager(redis_client=second_redis)

    await first.create_session(100, "200", title="第一实例")

    assert await second.get_session(100, "200") is None
    assert first._redis_client is first_redis
    assert second._redis_client is second_redis
    first_lock = first._get_client_lock()
    second_lock = second._get_client_lock()
    assert first_lock is not second_lock
    assert first._get_client_lock() is first_lock
    assert second._get_client_lock() is second_lock
    assert first._owns_client is False
    assert second._owns_client is False
