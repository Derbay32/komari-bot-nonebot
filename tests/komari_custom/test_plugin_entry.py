"""komari_custom OneBot 入口适配层测试（命令 / 通知 / 调度）。

入口只做 OneBot 适配：裁决与状态机全部由真实 ``ProposalWorkflow`` 承担。
本文件注入真实工作流 + 共享内存提案仓储 + 注入型 ``CustomSessionManager``，
只替换 OneBot 消息对象与 matcher 的发送/终止面；**不** mock
``approve_if_ready`` 或其它业务方法。
"""

from __future__ import annotations

import importlib
import sys
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from nonebot.adapters.onebot.v11 import Message
from nonebot.exception import FinishedException

from komari_bot.plugins.komari_custom.session_manager import CustomSessionManager
from komari_bot.plugins.komari_custom.workflow import ProposalWorkflow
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
    from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, NoticeEvent

PACKAGE_NAME = "komari_bot.plugins.komari_custom"
SESSION_KEY = CustomSessionManager._key(100, "200")


def _plain_text(message: object) -> str:
    """取消息的纯文本投影（解码 CQ 转义），便于断言用户可见文案。"""
    extract = getattr(message, "extract_plain_text", None)
    if callable(extract):
        return str(extract())
    return str(message)


class _StubMatcher:
    """记录 ``send`` / ``finish`` 的 matcher 替身。

    ``finish`` 与真实 ``Matcher.finish`` 一样抛出 ``FinishedException`` 终止
    处理链（``handle_custom_action`` 内部会吞掉该控制流异常）。
    """

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.finished: list[str | None] = []

    async def send(self, message: object) -> None:
        self.sent.append(_plain_text(message))

    async def finish(self, message: object | None = None) -> None:
        self.finished.append(None if message is None else _plain_text(message))
        raise FinishedException


class _EntryHarness:
    """把插件入口的模块级运行时实例接到测试替身上。"""

    def __init__(self, module: Any) -> None:
        self.module = module
        self.clock = FakeClock()
        self.repository = InMemoryProposalRepository(clock=self.clock)
        self.knowledge = RecordingKnowledgeWriter()
        self.config = FakeConfigReader()
        self.redis = FakeSessionRedis()
        self.sessions = CustomSessionManager(redis_client=self.redis)
        self.workflow = ProposalWorkflow(
            repository=self.repository,
            sessions=self.sessions,
            config_reader=self.config,
            knowledge=self.knowledge,
        )
        self.bot = FakeVoteBot()
        self.custom = _StubMatcher()
        self.action = _StubMatcher()

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(self.module, "proposal_workflow", self.workflow)
        monkeypatch.setattr(self.module, "repository", self.repository)
        monkeypatch.setattr(self.module, "custom_sessions", self.sessions)
        monkeypatch.setattr(self.module, "config_manager", self.config)
        monkeypatch.setattr(self.module, "custom", self.custom)
        monkeypatch.setattr(self.module, "custom_action", self.action)

    async def run_action(self, action: str, text: str = "") -> None:
        await self.module.handle_custom_action(
            cast("Bot", self.bot),
            _group_event(),
            ("custom", action),
            Message(text),
        )

    async def seed_review_session(self) -> None:
        await self.sessions.create_session(100, "200", title="原标题")
        await self.sessions.set_phase(100, "200", "content")
        await self.sessions.append_text(100, "200", "原正文")
        await self.sessions.set_phase(100, "200", "review")


@pytest.fixture(scope="module")
def plugin_module() -> Any:
    """真实插件入口模块（绕过 ``tests/conftest`` 的包 shim 一次）。"""
    shim = sys.modules.pop(PACKAGE_NAME, None)
    module = importlib.import_module(PACKAGE_NAME)
    if shim is not None:
        sys.modules[PACKAGE_NAME] = shim
    return module


@pytest.fixture
def harness(
    plugin_module: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> _EntryHarness:
    wired = _EntryHarness(plugin_module)
    wired.install(monkeypatch)
    return wired


def _group_event(
    *,
    user_id: int = 200,
    group_id: int = 100,
) -> GroupMessageEvent:
    return cast(
        "GroupMessageEvent",
        SimpleNamespace(
            group_id=group_id,
            get_user_id=lambda: str(user_id),
            sender=SimpleNamespace(nickname="平台昵称", card=""),
        ),
    )


def _notice_event(
    *,
    message_id: int = 555,
    group_id: int = 100,
) -> NoticeEvent:
    return cast(
        "NoticeEvent",
        SimpleNamespace(
            notice_type="group_msg_emoji_like",
            message_id=message_id,
            group_id=group_id,
            user_id=201,
        ),
    )


# ---------------------------------------------------------------------------
# 表情回应通知入口
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_handle_emoji_like_runs_authoritative_vote_sync(
    harness: _EntryHarness,
) -> None:
    """.custom 投票通知走统一工作流：平台权威票数 + 达标采纳一次完成。"""
    harness.repository.seed(
        make_proposal(
            clock=harness.clock,
            vote_count=0,
            voted_users=[],
        )
    )
    harness.bot.fetch_result = {"users": ["201", "202", "203"]}

    await harness.module.handle_emoji_like(
        cast("Bot", harness.bot),
        _notice_event(),
    )

    assert harness.bot.fetch_calls == 1
    assert harness.repository.replace_votes_calls == [["201", "202", "203"]]
    assert harness.knowledge.add_calls == ["komari_custom:proposal:1"]
    assert harness.repository.proposals[1].status == "approved"
    assert len(harness.bot.sent_group_msg) == 1


@pytest.mark.asyncio
async def test_handle_emoji_like_ignores_incomplete_notice(
    harness: _EntryHarness,
) -> None:
    """缺少 message_id / group_id 的通知静默跳过，不触达平台与仓储。"""
    event = cast("NoticeEvent", SimpleNamespace(notice_type="group_msg_emoji_like"))

    await harness.module.handle_emoji_like(cast("Bot", harness.bot), event)

    assert harness.bot.api_calls == []


# ---------------------------------------------------------------------------
# .custom 帮助
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_handle_custom_help_renders_usage(harness: _EntryHarness) -> None:
    with pytest.raises(FinishedException):
        await harness.module.handle_custom_help(
            cast("Bot", harness.bot),
            _group_event(),
            Message(""),
        )

    assert harness.custom.finished
    assert "此命令用于发起追加写入知识库公投" in str(harness.custom.finished[0])


@pytest.mark.asyncio
async def test_handle_custom_help_rejects_unknown_subcommand(
    harness: _EntryHarness,
) -> None:
    with pytest.raises(FinishedException):
        await harness.module.handle_custom_help(
            cast("Bot", harness.bot),
            _group_event(),
            Message("bogus"),
        )

    assert "❌ 未知子命令" in str(harness.custom.finished[0])


# ---------------------------------------------------------------------------
# .custom new / cancel 的准入门与静默收敛
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_custom_new_creates_edit_session(harness: _EntryHarness) -> None:
    await harness.run_action("new", " 标题 ")

    assert harness.action.sent[0].startswith("已记录标题：标题")
    assert harness.action.finished == [None]
    assert harness.redis.remaining_ttl(SESSION_KEY) > 0


@pytest.mark.asyncio
async def test_custom_new_is_silent_when_revoked_mid_command(
    harness: _EntryHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """命令执行中撤销准入：不建草稿、不发任何群回复。"""
    install_admission_probe(monkeypatch, ScriptedAdmissionProbe(admitted_calls=1))

    await harness.run_action("new", "标题")

    assert harness.redis.remaining_ttl(SESSION_KEY) == -2
    assert harness.action.sent == []
    assert harness.action.finished == []


@pytest.mark.asyncio
async def test_custom_cancel_deletes_session_when_admitted(
    harness: _EntryHarness,
) -> None:
    await harness.sessions.create_session(100, "200", title="标题")

    await harness.run_action("cancel")

    assert harness.redis.remaining_ttl(SESSION_KEY) == -2
    assert harness.action.finished == ["已取消当前提案编辑会话"]


@pytest.mark.asyncio
async def test_custom_cancel_is_silent_when_revoked(
    harness: _EntryHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """撤销后取消命令静默：不删除草稿（冻结）、不发群回复。"""
    await harness.sessions.create_session(100, "200", title="标题")
    ttl_before = harness.redis.remaining_ttl(SESSION_KEY)
    install_admission_probe(monkeypatch, ScriptedAdmissionProbe(admitted_calls=1))

    await harness.run_action("cancel")

    assert harness.redis.remaining_ttl(SESSION_KEY) == ttl_before
    assert harness.action.finished == []


# ---------------------------------------------------------------------------
# .custom confirm 的准入门与发布后清理
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_custom_confirm_is_silent_without_session_when_revoked(
    harness: _EntryHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """无草稿且准入被撤销：不报“没有正在编辑的提案”，静默结束。"""
    install_admission_probe(monkeypatch, ScriptedAdmissionProbe(admitted_calls=1))

    await harness.run_action("confirm")

    assert harness.action.sent == []
    assert harness.action.finished == []


@pytest.mark.asyncio
async def test_custom_confirm_publishes_and_clears_draft(
    harness: _EntryHarness,
) -> None:
    await harness.seed_review_session()

    await harness.run_action("confirm")

    stored = harness.repository.proposals[1]
    assert stored.status == "voting"
    assert stored.vote_message_id == 9900
    assert harness.bot.called("set_msg_emoji_like") == 1
    assert harness.redis.remaining_ttl(SESSION_KEY) == -2
    assert "已发布，达到 3 票后会自动加入知识库。" in str(
        harness.action.finished[0]
    )


@pytest.mark.asyncio
async def test_custom_confirm_is_silent_after_publish_when_revoked(
    harness: _EntryHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """发布成功后撤销准入：已提交提案仍清理草稿，但不再发群回执。"""
    await harness.seed_review_session()
    # 1 命令门 2 读会话 3 发布前裁决 4 认领后复核 5 表情复核（均获准），
    # 6 发布后回执前复核受限。
    install_admission_probe(monkeypatch, ScriptedAdmissionProbe(admitted_calls=5))

    await harness.run_action("confirm")

    stored = harness.repository.proposals[1]
    assert stored.status == "voting"
    assert stored.vote_message_id == 9900
    assert harness.bot.called("set_msg_emoji_like") == 1
    assert harness.redis.remaining_ttl(SESSION_KEY) == -2
    assert harness.action.finished == []


# ---------------------------------------------------------------------------
# .custom list / show
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_custom_list_renders_approved_proposal(
    harness: _EntryHarness,
) -> None:
    harness.repository.seed(
        make_proposal(
            clock=harness.clock,
            status="approved",
            knowledge_id=42,
            approved_at=harness.clock(),
        )
    )

    await harness.run_action("list")

    rendered = str(harness.action.finished[0])
    assert "📋 提案列表（第 1/1 页，共 1 条）" in rendered
    assert "1. [✅] #1 知识提案标题 (3/3)" in rendered


@pytest.mark.asyncio
async def test_custom_list_syncs_voting_proposal_before_rendering(
    harness: _EntryHarness,
) -> None:
    """``list`` 复用统一工作流：投票中的提案先同步权威票数再展示。"""
    harness.repository.seed(
        make_proposal(
            clock=harness.clock,
            vote_count=0,
            voted_users=[],
        )
    )
    harness.bot.fetch_result = {"users": ["201", "202", "203"]}

    await harness.run_action("list")

    assert harness.bot.fetch_calls == 1
    assert harness.repository.proposals[1].status == "approved"
    assert "已加入知识库" in str(harness.bot.sent_group_msg[0]["message"])


@pytest.mark.asyncio
async def test_custom_show_renders_proposal_detail(
    harness: _EntryHarness,
) -> None:
    harness.repository.seed(
        make_proposal(
            clock=harness.clock,
            status="approved",
            knowledge_id=42,
            approved_at=harness.clock(),
        )
    )

    await harness.run_action("show", "1")

    rendered = str(harness.action.finished[0])
    assert "提案 #1：知识提案标题" in rendered
    assert "状态：已通过" in rendered
    assert "知识 ID：42" in rendered


@pytest.mark.asyncio
async def test_custom_show_rejects_unknown_selector(
    harness: _EntryHarness,
) -> None:
    await harness.run_action("show", "1")

    assert harness.action.finished == ["❌ 没找到对应提案"]


# ---------------------------------------------------------------------------
# 裁决门（plugin 入口自身）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_custom_action_is_silent_when_group_is_restricted(
    harness: _EntryHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_admission_probe(monkeypatch, AdmissionProbe(admitted=False))

    await harness.run_action("new", "标题")

    assert harness.redis.remaining_ttl(SESSION_KEY) == -2
    assert harness.action.sent == []
    assert harness.action.finished == []
