"""TSK-277 绑定向导：视图、按钮、TTL、作用域、旧名与重审（非 PG）。

所有断言只经单一 ``QQBindingWorkflow`` 的公共入口观察：``handle_event`` 返回的
``WizardReply``、``get_session`` 的不可变视图、真实 ``qualify_qq_event`` 取得的
准入 token，以及底层真实 ``ReplyEvidenceCollector`` 的取证会话。没有任何平行
于生产的假协调器或假会话状态。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import pytest

from komari_bot.plugins.character_binding.reply_evidence import ReplyEvidence
from tests.character_binding.qq_workflow_support import (
    WorkflowWindow,
    open_workflow_window,
    require_workflow_contract,
)
from tests.character_binding.tsk277_support import (
    APP_ID,
    BAD_COMMAND,
    BINDING_CONFIRM,
    CANCEL_BUTTON,
    CANCELLED,
    CHALLENGE_BODY,
    CONTINUE_BUTTON,
    EXPIRED,
    FILL_NAME_BUTTON,
    GROUP_ID,
    GROUP_OPENID,
    LEGACY_CHOICE,
    MEMBER_OPENID,
    MEMBER_QQ,
    NAME_CONTROL_ERROR,
    NAME_FORMAT_ERROR,
    NAME_INPUT,
    NO_LEGACY,
    NOT_READY,
    NOT_YOUR_FLOW,
    REFILL_BUTTON,
    REUSE_BUTTON,
    SECOND_APP_ID,
    SECOND_GROUP_ID,
    SECOND_GROUP_OPENID,
    SECOND_MEMBER_OPENID,
    SECOND_MEMBER_QQ,
    SESSION_TTL,
    WRONG_GROUP,
    WRONG_STEP,
    FrozenClock,
    buttons_of,
    make_event,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


@dataclass(frozen=True, slots=True)
class _Target:
    """一个 QQ 群成员作用域，同时用作 token 与视图键的来源。"""

    app_id: str = APP_ID
    group_openid: str = GROUP_OPENID
    member_openid: str = MEMBER_OPENID


SECOND_TARGET = _Target(member_openid=SECOND_MEMBER_OPENID)
ALL_MEMBERS = {MEMBER_OPENID: MEMBER_QQ, SECOND_MEMBER_OPENID: SECOND_MEMBER_QQ}
ALL_GROUPS = {
    (APP_ID, GROUP_OPENID): GROUP_ID,
    (APP_ID, SECOND_GROUP_OPENID): SECOND_GROUP_ID,
    (SECOND_APP_ID, GROUP_OPENID): GROUP_ID,
}


def _view_key(module: Any, target: _Target) -> Any:
    return module.WizardScope(
        app_id=target.app_id,
        group_openid=target.group_openid,
        member_openid=target.member_openid,
    )


def _event(target: _Target, content: str, message_id: str) -> Any:
    return make_event(
        content=content,
        message_id=message_id,
        group_openid=target.group_openid,
        member_openid=target.member_openid,
    )


@asynccontextmanager
async def _window(
    monkeypatch: pytest.MonkeyPatch,
    *,
    clock: FrozenClock,
    groups: dict[tuple[str, str], int] | None = None,
    members: dict[str, int] | None = None,
    legacy: str | None = None,
    collect_claims: bool = False,
) -> AsyncIterator[WorkflowWindow]:
    async def legacy_loader(_member_qq: str) -> str | None:
        return legacy

    async with open_workflow_window(
        monkeypatch,
        clock=clock,
        groups=groups,
        members=members,
        legacy_loader=legacy_loader,
        app_ids=(APP_ID, SECOND_APP_ID),
        collect_claims=collect_claims,
    ) as window:
        yield window


async def _code(window: WorkflowWindow, target: _Target) -> str:
    view = await window.workflow.get_session(_view_key(window.module, target))
    assert view is not None, "流程必须暴露当前草稿"
    return str(view.session_code)


async def _challenge_to_verified(
    window: WorkflowWindow,
    target: _Target,
    *,
    code: str,
    message_id: str,
    group_id: int,
    member_qq: int,
) -> Any:
    """真实取证交接：把静默引用证据交给工作流并取回 binding token。

    取证会话的代次取自真实收集器的公开会话状态，因此证据始终与当前工作流
    代次一致，而不是测试自行编造一个数字。
    """
    collector_session = window.collector_for(target.app_id).get_session(code)
    assert collector_session is not None, "取证会话必须由真实认领打开"
    evidence = ReplyEvidence(
        app_id=target.app_id,
        session_code=code,
        group_openid=target.group_openid,
        member_openid=target.member_openid,
        group_id=str(group_id),
        member_qq=str(member_qq),
        original_command="/bind",
        qq_message_id=message_id,
        onebot_original_message_id=277001,
        challenge_message_id=277002,
        connection_generation=collector_session.connection_generation,
    )
    token = await window.workflow.accept_reply_evidence(evidence)
    assert token is not None
    return token


async def test_first_unmapped_bind_sends_one_challenge_and_repeat_is_silent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC1/AC3/AC4/AC11：首次挑战文案与按钮，重复 /bind 不重建、不续期、不重发。"""
    require_workflow_contract()
    target = _Target()
    clock = FrozenClock()
    async with _window(monkeypatch, clock=clock, collect_claims=True) as window:
        token = await window.qualify(target, content="/bind", message_id="qq-msg-1")
        assert token is not None
        assert token.claim is not None
        code = token.claim.session_code
        claims = window.claims

        reply = await window.workflow.handle_event(
            _event(target, "/bind", "qq-msg-1"), token
        )

        assert reply is not None
        assert reply.body == CHALLENGE_BODY.format(session=code)
        assert buttons_of(reply) == [
            (CONTINUE_BUTTON, "/bind", 2),
            (CANCEL_BUTTON, f"/bind cancel {code}", 2),
        ]
        assert reply.reply_to_message_id == "qq-msg-1"
        # 唯一机制是 pre-start 计数：门禁认领与向导推进都记进同一份列表。
        assert len(claims) == 1, "门禁已认领的挑战不得被向导重复认领"

        view = await window.workflow.get_session(_view_key(window.module, target))
        assert view is not None
        assert view.step == "challenge_pending"
        assert view.session_code == code
        assert view.expires_at == token.claim.expires_at
        assert view.challenge_sent is True

        clock.advance(timedelta(minutes=1))
        repeat_token = await window.qualify(
            target, content="/bind", message_id="qq-msg-2"
        )
        assert repeat_token is not None
        assert repeat_token.claim is not None
        assert repeat_token.claim.is_new is False
        assert (
            await window.workflow.handle_event(
                _event(target, "/bind", "qq-msg-2"), repeat_token
            )
            is None
        )

        repeat_view = await window.workflow.get_session(
            _view_key(window.module, target)
        )
        assert repeat_view is not None
        assert repeat_view.session_code == code
        assert repeat_view.expires_at == token.claim.expires_at
        assert len(claims) == 2, (
            "仅门禁为每条 /bind 各调用一次认领；向导不得追加调用"
        )
        assert window.collector.get_session(code) is not None


async def test_mapped_unbound_member_requests_single_claim_then_not_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC3/AC9：已映射但成员未绑定走 BUSINESS 取证；重复 /bind 只提示未就绪。"""
    target = _Target()
    clock = FrozenClock()
    async with _window(
        monkeypatch,
        clock=clock,
        groups={(APP_ID, GROUP_OPENID): GROUP_ID},
        collect_claims=True,
    ) as window:
        first_token = await window.qualify(
            target, content="/bind", message_id="qq-msg-1"
        )
        repeat_token = await window.qualify(
            target, content="/bind", message_id="qq-msg-2"
        )
        assert first_token is not None
        assert repeat_token is not None
        assert first_token.claim is None, "已映射群的业务 token 不带初始认领"
        claims = window.claims

        reply = await window.workflow.handle_event(
            _event(target, "/bind", "qq-msg-1"), first_token
        )

        assert reply is not None
        assert reply.body.startswith("正在确认你的本群身份。\n会话码：")
        assert len(claims) == 1
        assert claims[0].command.strip() == "/bind"
        view = await window.workflow.get_session(_view_key(window.module, target))
        assert view is not None
        code = view.session_code
        expires_at = view.expires_at

        repeat = await window.workflow.handle_event(
            _event(target, "/bind", "qq-msg-2"), repeat_token
        )

        assert repeat is not None
        assert repeat.body == NOT_READY
        assert len(claims) == 1, "重复 /bind 不得再次认领"
        assert await _code(window, target) == code
        repeat_view = await window.workflow.get_session(
            _view_key(window.module, target)
        )
        assert repeat_view is not None
        assert repeat_view.expires_at == expires_at


async def test_unknown_group_pending_evidence_advances_on_next_bind_without_rebuild(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC4/AC3：未映射群 pending 会话在证据到达后由再次 /bind 推进，不重建不续期。"""
    target = _Target()
    clock = FrozenClock()
    async with _window(monkeypatch, clock=clock, collect_claims=True) as window:
        challenge_token = await window.qualify(
            target, content="/bind", message_id="qq-msg-50"
        )
        assert challenge_token is not None
        assert challenge_token.claim is not None
        code = challenge_token.claim.session_code
        claims = window.claims

        first = await window.workflow.handle_event(
            _event(target, "/bind", "qq-msg-50"), challenge_token
        )
        assert first is not None
        assert first.body == CHALLENGE_BODY.format(session=code)
        pending = await window.workflow.get_session(_view_key(window.module, target))
        assert pending is not None
        assert pending.step == "challenge_pending"
        assert pending.expires_at == challenge_token.claim.expires_at

        # 静默取证只更新工作流记录；工作流不主动发送任何 QQ 消息。
        await _challenge_to_verified(
            window,
            target,
            code=code,
            message_id="qq-msg-50",
            group_id=GROUP_ID,
            member_qq=MEMBER_QQ,
        )
        still_pending = await window.workflow.get_session(
            _view_key(window.module, target)
        )
        assert still_pending is not None
        assert still_pending.step == "challenge_pending"

        clock.advance(timedelta(minutes=1))
        binding_token = await window.qualify(
            target, content="/bind", message_id="qq-msg-51"
        )
        assert binding_token is not None
        assert binding_token.scope == "binding"
        advanced = await window.workflow.handle_event(
            _event(target, "/bind", "qq-msg-51"), binding_token
        )

        assert advanced is not None
        assert advanced.body == NAME_INPUT
        view = await window.workflow.get_session(_view_key(window.module, target))
        assert view is not None
        assert view.session_code == code, "证据推进不得重建会话"
        assert view.expires_at == challenge_token.claim.expires_at, "证据推进不得续期"
        assert view.step == "name_input"
        assert len(claims) == 1, "证据推进不得重复初始取证"


async def test_mapped_pending_evidence_advances_to_legacy_without_reclaim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC4/AC7/AC9：已映射未绑定 pending 会话在证据到达后推进旧名选择，不重复取证。"""
    target = _Target()
    clock = FrozenClock()
    async with _window(
        monkeypatch,
        clock=clock,
        groups={(APP_ID, GROUP_OPENID): GROUP_ID},
        legacy="小明",
        collect_claims=True,
    ) as window:
        business = await window.qualify(
            target, content="/bind", message_id="qq-msg-52"
        )
        assert business is not None
        claims = window.claims

        first = await window.workflow.handle_event(
            _event(target, "/bind", "qq-msg-52"), business
        )
        assert first is not None
        assert first.body.startswith("正在确认你的本群身份。\n会话码：")
        assert len(claims) == 1
        view = await window.workflow.get_session(_view_key(window.module, target))
        assert view is not None
        code = view.session_code
        expires_at = view.expires_at

        await _challenge_to_verified(
            window,
            target,
            code=code,
            message_id="qq-msg-52",
            group_id=GROUP_ID,
            member_qq=MEMBER_QQ,
        )
        clock.advance(timedelta(minutes=1))
        advanced = await window.workflow.handle_event(
            _event(target, "/bind", "qq-msg-53"), business
        )

        assert advanced is not None
        assert advanced.body == LEGACY_CHOICE.format(name="小明")
        advanced_view = await window.workflow.get_session(
            _view_key(window.module, target)
        )
        assert advanced_view is not None
        assert advanced_view.step == "legacy_choice"
        assert advanced_view.session_code == code
        assert advanced_view.expires_at == expires_at
        assert len(claims) == 1, "证据推进不得重复初始取证"


async def test_verified_identity_skips_challenge_and_shows_name_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC4/AC7：已有有效身份关联跳过核验，直接进入名字输入，不重新取证。"""
    target = _Target()
    clock = FrozenClock()
    async with _window(
        monkeypatch,
        clock=clock,
        groups={(APP_ID, GROUP_OPENID): GROUP_ID},
        members=ALL_MEMBERS,
        collect_claims=True,
    ) as window:
        token = await window.qualify(target, content="/bind", message_id="qq-msg-3")
        assert token is not None
        claims = window.claims

        reply = await window.workflow.handle_event(
            _event(target, "/bind", "qq-msg-3"), token
        )

        assert reply is not None
        assert reply.body == NAME_INPUT
        code = await _code(window, target)
        assert buttons_of(reply) == [
            (FILL_NAME_BUTTON, f"/bind name {code} ", 2),
            (CANCEL_BUTTON, f"/bind cancel {code}", 2),
        ]
        assert claims == [], "已确认身份直接进入名字输入，不得重新初始取证"
        view = await window.workflow.get_session(_view_key(window.module, target))
        assert view is not None
        assert view.step == "name_input"
        assert view.operation == "bind"
        assert view.character_name is None


async def test_legacy_candidate_only_after_verified_active_bind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC7：旧名只在主动 /bind + 身份已验证 + 当前群未绑定时提供候选。"""
    target = _Target()
    clock = FrozenClock()
    async with _window(
        monkeypatch,
        clock=clock,
        groups={(APP_ID, GROUP_OPENID): GROUP_ID},
        members=ALL_MEMBERS,
        legacy="小明",
    ) as window:
        token = await window.qualify(target, content="/bind", message_id="qq-msg-4")
        assert token is not None

        reply = await window.workflow.handle_event(
            _event(target, "/bind", "qq-msg-4"), token
        )

        assert reply is not None
        assert reply.body == LEGACY_CHOICE.format(name="小明")
        code = await _code(window, target)
        assert buttons_of(reply) == [
            (REUSE_BUTTON, f"/bind reuse {code}", 2),
            (REFILL_BUTTON, f"/bind name {code} ", 2),
            (CANCEL_BUTTON, f"/bind cancel {code}", 2),
        ]
        view = await window.workflow.get_session(_view_key(window.module, target))
        assert view is not None
        assert view.step == "legacy_choice"


async def test_unverified_identity_never_reads_legacy_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC7：身份未验证时只发挑战，不读取旧名候选。"""
    target = _Target()
    clock = FrozenClock()
    reads: list[str] = []

    async def legacy_loader(member_qq: str) -> str | None:
        reads.append(member_qq)
        return "小明"

    async with open_workflow_window(
        monkeypatch,
        clock=clock,
        app_ids=(APP_ID,),
        legacy_loader=legacy_loader,
    ) as window:
        token = await window.qualify(target, content="/bind", message_id="qq-msg-5")
        assert token is not None

        reply = await window.workflow.handle_event(
            _event(target, "/bind", "qq-msg-5"), token
        )

        assert reply is not None
        assert reply.body.startswith("正在确认你的本群身份。\n会话码：")
        assert reads == []


async def test_name_command_uses_full_remaining_text_and_normalizes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC2/AC11：/bind name <session> 之后完整剩余文本交给规范器，不按空格截断。"""
    target = _Target()
    clock = FrozenClock()
    async with _window(
        monkeypatch,
        clock=clock,
        groups={(APP_ID, GROUP_OPENID): GROUP_ID},
        members=ALL_MEMBERS,
    ) as window:
        token = await window.qualify(target, content="/bind", message_id="qq-msg-6")
        assert token is not None
        await window.workflow.handle_event(
            _event(target, "/bind", "qq-msg-6"), token
        )
        code = await _code(window, target)

        reply = await window.workflow.handle_event(
            _event(target, f"/bind name {code}   阿   明  ", "qq-msg-7"), token
        )

        assert reply is not None
        assert reply.body == BINDING_CONFIRM.format(name="阿 明")
        view = await window.workflow.get_session(_view_key(window.module, target))
        assert view is not None
        assert view.step == "binding_confirm"
        assert view.character_name == "阿 明"


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("a" * 65, NAME_FORMAT_ERROR),
        ("   ", NAME_FORMAT_ERROR),
        ("阿\n明", NAME_CONTROL_ERROR),
        ("阿\u200b明", NAME_CONTROL_ERROR),
        ("阿\u2028明", NAME_CONTROL_ERROR),
        ("阿\u2029明", NAME_CONTROL_ERROR),
    ],
    ids=["too-long", "blank", "newline", "zero-width", "line-sep", "para-sep"],
)
async def test_name_validation_rejects_and_keeps_current_step(
    name: str,
    expected: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC2：1–64 码点、拒绝 Cc/Cf/Zl/Zp；错误不推进阶段、不覆盖草稿。"""  # noqa: RUF002
    target = _Target()
    clock = FrozenClock()
    async with _window(
        monkeypatch,
        clock=clock,
        groups={(APP_ID, GROUP_OPENID): GROUP_ID},
        members=ALL_MEMBERS,
    ) as window:
        token = await window.qualify(target, content="/bind", message_id="qq-msg-8")
        assert token is not None
        await window.workflow.handle_event(
            _event(target, "/bind", "qq-msg-8"), token
        )
        code = await _code(window, target)

        reply = await window.workflow.handle_event(
            _event(target, f"/bind name {code} {name}", "qq-msg-9"), token
        )

        assert reply is not None
        assert reply.body == expected
        view = await window.workflow.get_session(_view_key(window.module, target))
        assert view is not None
        assert view.step == "name_input"
        assert view.character_name is None


async def test_name_rendering_does_not_inject_markdown_or_real_mention(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC2：名字中的 Markdown/mention 记号按普通文本处理，不产生真实提及。"""
    target = _Target()
    clock = FrozenClock()
    async with _window(
        monkeypatch,
        clock=clock,
        groups={(APP_ID, GROUP_OPENID): GROUP_ID},
        members=ALL_MEMBERS,
    ) as window:
        token = await window.qualify(target, content="/bind", message_id="qq-msg-10")
        assert token is not None
        await window.workflow.handle_event(
            _event(target, "/bind", "qq-msg-10"), token
        )
        code = await _code(window, target)

        reply = await window.workflow.handle_event(
            _event(
                target,
                f"/bind name {code} <@123456> **加粗** [CQ:at,qq=all]",
                "qq-msg-11",
            ),
            token,
        )

        assert reply is not None
        assert "<@" not in reply.body
        assert "CQ:at,qq=all" in reply.body
        # 模板只有两处 ** 定界；名字里的 ** 必须被转义，不能新增 Markdown 排版。
        assert reply.body.count("**") == 2


async def test_reuse_without_legacy_name_reports_missing_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC7：无旧名可沿用时给出定稿提示，不推进阶段。"""
    target = _Target()
    clock = FrozenClock()
    async with _window(
        monkeypatch,
        clock=clock,
        groups={(APP_ID, GROUP_OPENID): GROUP_ID},
        members=ALL_MEMBERS,
        legacy=None,
    ) as window:
        token = await window.qualify(target, content="/bind", message_id="qq-msg-12")
        assert token is not None
        await window.workflow.handle_event(
            _event(target, "/bind", "qq-msg-12"), token
        )
        code = await _code(window, target)

        reply = await window.workflow.handle_event(
            _event(target, f"/bind reuse {code}", "qq-msg-13"), token
        )

        assert reply is not None
        assert reply.body == NO_LEGACY
        view = await window.workflow.get_session(_view_key(window.module, target))
        assert view is not None
        assert view.step == "name_input"


async def test_ttl_is_absolute_ten_minutes_and_repeat_does_not_extend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC3：创建起 10 分钟绝对 TTL；恰好到期拒绝；重复命令不续期。"""
    target = _Target()
    clock = FrozenClock()
    async with _window(
        monkeypatch,
        clock=clock,
        groups={(APP_ID, GROUP_OPENID): GROUP_ID},
        members=ALL_MEMBERS,
    ) as window:
        token = await window.qualify(target, content="/bind", message_id="qq-msg-14")
        assert token is not None
        await window.workflow.handle_event(
            _event(target, "/bind", "qq-msg-14"), token
        )
        created = await window.workflow.get_session(_view_key(window.module, target))
        assert created is not None
        assert created.expires_at == clock() + SESSION_TTL

        clock.advance(timedelta(minutes=1))
        repeat = await window.workflow.handle_event(
            _event(target, "/bind", "qq-msg-15"), token
        )
        assert repeat is not None
        assert repeat.body == NAME_INPUT
        refreshed = await window.workflow.get_session(
            _view_key(window.module, target)
        )
        assert refreshed is not None
        assert refreshed.session_code == created.session_code
        assert refreshed.expires_at == created.expires_at

        clock.advance(timedelta(minutes=8, seconds=59))
        still_valid = await window.workflow.handle_event(
            _event(target, f"/bind name {created.session_code} 阿明", "qq-msg-16"),
            token,
        )
        assert still_valid is not None
        assert still_valid.body == BINDING_CONFIRM.format(name="阿明")

        clock.advance(timedelta(seconds=1))
        expired = await window.workflow.handle_event(
            _event(target, f"/bind confirm {created.session_code}", "qq-msg-17"),
            token,
        )
        assert expired is not None
        assert expired.body == EXPIRED
        assert (
            await window.workflow.get_session(_view_key(window.module, target))
            is None
        )


async def test_sessions_are_isolated_per_member_and_cancel_keeps_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC3/AC5：不同成员各自一草稿；取消一方不影响另一方。"""
    target = _Target()
    other = SECOND_TARGET
    clock = FrozenClock()
    async with _window(
        monkeypatch,
        clock=clock,
        groups=ALL_GROUPS,
        members=ALL_MEMBERS,
    ) as window:
        token_a = await window.qualify(target, content="/bind", message_id="qq-msg-18")
        token_b = await window.qualify(other, content="/bind", message_id="qq-msg-19")
        assert token_a is not None
        assert token_b is not None

        await window.workflow.handle_event(
            _event(target, "/bind", "qq-msg-18"), token_a
        )
        await window.workflow.handle_event(
            _event(other, "/bind", "qq-msg-19"), token_b
        )
        code_a = await _code(window, target)
        code_b = await _code(window, other)
        cancelled = await window.workflow.handle_event(
            _event(target, f"/bind cancel {code_a}", "qq-msg-20"), token_a
        )

        assert cancelled is not None
        assert cancelled.body == CANCELLED
        assert (
            await window.workflow.get_session(_view_key(window.module, target)) is None
        )
        other_view = await window.workflow.get_session(_view_key(window.module, other))
        assert other_view is not None
        assert other_view.session_code == code_b


async def test_cross_member_group_and_app_commands_are_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC5：会话码/成员/群/应用全部核验，旧码失效且不影响原会话。"""
    target = _Target()
    clock = FrozenClock()
    async with _window(
        monkeypatch,
        clock=clock,
        groups=ALL_GROUPS,
        members=ALL_MEMBERS,
    ) as window:
        token = await window.qualify(target, content="/bind", message_id="qq-msg-21")
        assert token is not None
        await window.workflow.handle_event(
            _event(target, "/bind", "qq-msg-21"), token
        )
        code = await _code(window, target)

        foreign_member = _Target(member_openid=SECOND_MEMBER_OPENID)
        foreign_token = await window.qualify(
            foreign_member, content=f"/bind cancel {code}", message_id="qq-msg-22"
        )
        assert foreign_token is not None
        rejected_member = await window.workflow.handle_event(
            _event(foreign_member, f"/bind cancel {code}", "qq-msg-22"),
            foreign_token,
        )
        assert rejected_member is not None
        assert rejected_member.body == NOT_YOUR_FLOW

        wrong_group = _Target(group_openid=SECOND_GROUP_OPENID)
        wrong_group_token = await window.qualify(
            wrong_group, content=f"/bind cancel {code}", message_id="qq-msg-23"
        )
        assert wrong_group_token is not None
        rejected_group = await window.workflow.handle_event(
            _event(wrong_group, f"/bind cancel {code}", "qq-msg-23"),
            wrong_group_token,
        )
        assert rejected_group is not None
        assert rejected_group.body == WRONG_GROUP

        wrong_app = _Target(app_id=SECOND_APP_ID)
        wrong_app_token = await window.qualify(
            wrong_app, content=f"/bind cancel {code}", message_id="qq-msg-24"
        )
        assert wrong_app_token is not None
        rejected_app = await window.workflow.handle_event(
            _event(wrong_app, f"/bind cancel {code}", "qq-msg-24"), wrong_app_token
        )
        assert rejected_app is not None
        assert rejected_app.body == NOT_YOUR_FLOW

        still_there = await window.workflow.get_session(
            _view_key(window.module, target)
        )
        assert still_there is not None
        assert still_there.session_code == code
        assert still_there.step == "name_input"


async def test_cancelled_session_code_is_stale_for_new_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC5：取消后旧按钮/旧确认失效，不影响新会话。"""
    target = _Target()
    clock = FrozenClock()
    async with _window(
        monkeypatch,
        clock=clock,
        groups={(APP_ID, GROUP_OPENID): GROUP_ID},
        members=ALL_MEMBERS,
    ) as window:
        token = await window.qualify(target, content="/bind", message_id="qq-msg-25")
        assert token is not None
        await window.workflow.handle_event(
            _event(target, "/bind", "qq-msg-25"), token
        )
        old_code = await _code(window, target)
        await window.workflow.handle_event(
            _event(target, f"/bind cancel {old_code}", "qq-msg-26"), token
        )

        new_token = await window.qualify(
            target, content="/bind", message_id="qq-msg-27"
        )
        assert new_token is not None
        await window.workflow.handle_event(
            _event(target, "/bind", "qq-msg-27"), new_token
        )

        stale = await window.workflow.handle_event(
            _event(target, f"/bind cancel {old_code}", "qq-msg-28"), new_token
        )
        assert stale is not None
        assert stale.body == EXPIRED
        current = await window.workflow.get_session(_view_key(window.module, target))
        assert current is not None
        assert current.session_code != old_code
        assert current.step == "name_input"


async def test_cancel_drops_draft_even_when_send_admission_denies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC5/AC9：取消不绕过发送准入；被拒时静默但本地草稿仍丢弃。"""
    target = _Target()
    clock = FrozenClock()
    banned = {"value": False}

    async def ban_checker(_member_qq: int, _scope: str) -> bool:
        return banned["value"]

    async with open_workflow_window(
        monkeypatch,
        clock=clock,
        groups={(APP_ID, GROUP_OPENID): GROUP_ID},
        members=ALL_MEMBERS,
        ban_checker=ban_checker,
        app_ids=(APP_ID,),
    ) as window:
        token = await window.qualify(target, content="/bind", message_id="qq-msg-29")
        assert token is not None
        await window.workflow.handle_event(
            _event(target, "/bind", "qq-msg-29"), token
        )
        code = await _code(window, target)

        banned["value"] = True
        denied = await window.workflow.handle_event(
            _event(target, f"/bind cancel {code}", "qq-msg-30"), token
        )

        assert denied is None
        assert (
            await window.workflow.get_session(_view_key(window.module, target)) is None
        )


async def test_denied_recheck_suppresses_visible_reply_and_draft_effect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC9：可见效果前重审失败必须静默且不改变草稿。"""
    target = _Target()
    clock = FrozenClock()
    banned = {"value": False}

    async def ban_checker(_member_qq: int, _scope: str) -> bool:
        return banned["value"]

    async with open_workflow_window(
        monkeypatch,
        clock=clock,
        groups={(APP_ID, GROUP_OPENID): GROUP_ID},
        members=ALL_MEMBERS,
        ban_checker=ban_checker,
        app_ids=(APP_ID,),
    ) as window:
        token = await window.qualify(target, content="/bind", message_id="qq-msg-31")
        assert token is not None
        await window.workflow.handle_event(
            _event(target, "/bind", "qq-msg-31"), token
        )
        code = await _code(window, target)

        banned["value"] = True
        denied = await window.workflow.handle_event(
            _event(target, f"/bind name {code} 阿明", "qq-msg-32"), token
        )

        assert denied is None
        view = await window.workflow.get_session(_view_key(window.module, target))
        assert view is not None
        assert view.step == "name_input"
        assert view.character_name is None


async def test_wrong_step_and_unknown_command_use_authoritative_texts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC11：confirm 只在最终阶段可用；未知命令与错误阶段使用定稿文案。"""
    target = _Target()
    clock = FrozenClock()
    async with _window(
        monkeypatch,
        clock=clock,
        groups={(APP_ID, GROUP_OPENID): GROUP_ID},
        members=ALL_MEMBERS,
    ) as window:
        token = await window.qualify(target, content="/bind", message_id="qq-msg-33")
        assert token is not None
        await window.workflow.handle_event(
            _event(target, "/bind", "qq-msg-33"), token
        )
        code = await _code(window, target)

        wrong_step = await window.workflow.handle_event(
            _event(target, f"/bind confirm {code}", "qq-msg-34"), token
        )
        assert wrong_step is not None
        assert wrong_step.body == WRONG_STEP

        bad_command = await window.workflow.handle_event(
            _event(target, "/bind bogus", "qq-msg-35"), token
        )
        assert bad_command is not None
        assert bad_command.body == BAD_COMMAND

        unknown_session = await window.workflow.handle_event(
            _event(target, "/bind name other-session 阿明", "qq-msg-36"), token
        )
        assert unknown_session is not None
        assert unknown_session.body == EXPIRED


async def test_active_draft_blocks_rename_and_unbind_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC6：有活动流程时 rename/unbind 不覆盖草稿，须先取消。"""
    target = _Target()
    clock = FrozenClock()
    async with _window(
        monkeypatch,
        clock=clock,
        groups={(APP_ID, GROUP_OPENID): GROUP_ID},
        members=ALL_MEMBERS,
    ) as window:
        token = await window.qualify(target, content="/bind", message_id="qq-msg-37")
        assert token is not None
        await window.workflow.handle_event(
            _event(target, "/bind", "qq-msg-37"), token
        )

        rename = await window.workflow.handle_event(
            _event(target, "/bind rename", "qq-msg-38"), token
        )
        assert rename is not None
        assert rename.body == WRONG_STEP
        view = await window.workflow.get_session(_view_key(window.module, target))
        assert view is not None
        assert view.step == "name_input"
        assert view.operation == "bind"


async def test_duplicate_inbound_message_is_not_processed_twice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC3/AC8：同一入站消息 ID 重复投递不重复推进、不重复发送。"""
    target = _Target()
    clock = FrozenClock()
    async with _window(
        monkeypatch,
        clock=clock,
        groups={(APP_ID, GROUP_OPENID): GROUP_ID},
        members=ALL_MEMBERS,
    ) as window:
        token = await window.qualify(target, content="/bind", message_id="qq-msg-39")
        assert token is not None
        await window.workflow.handle_event(
            _event(target, "/bind", "qq-msg-39"), token
        )
        code = await _code(window, target)

        event = _event(target, f"/bind name {code} 阿明", "qq-msg-40")
        first = await window.workflow.handle_event(event, token)
        second = await window.workflow.handle_event(event, token)

        assert first is not None
        assert first.body == BINDING_CONFIRM.format(name="阿明")
        assert second is None
        view = await window.workflow.get_session(_view_key(window.module, target))
        assert view is not None
        assert view.character_name == "阿明"
        assert view.step == "binding_confirm"


async def test_duplicate_inbound_with_changed_content_is_not_processed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC3/AC8：重复入站键是 scope+message_id；content 变化也不得执行。"""
    target = _Target()
    clock = FrozenClock()
    async with _window(
        monkeypatch,
        clock=clock,
        groups={(APP_ID, GROUP_OPENID): GROUP_ID},
        members=ALL_MEMBERS,
    ) as window:
        token = await window.qualify(target, content="/bind", message_id="qq-msg-42")
        assert token is not None
        await window.workflow.handle_event(
            _event(target, "/bind", "qq-msg-42"), token
        )
        code = await _code(window, target)
        first = await window.workflow.handle_event(
            _event(target, f"/bind name {code} 阿明", "qq-msg-43"), token
        )
        assert first is not None
        assert first.body == BINDING_CONFIRM.format(name="阿明")

        # 相同 scope+message_id、不同 content：不得执行（否则会提交绑定）。
        changed = await window.workflow.handle_event(
            _event(target, f"/bind confirm {code}", "qq-msg-43"), token
        )

        assert changed is None
        view = await window.workflow.get_session(_view_key(window.module, target))
        assert view is not None
        assert view.step == "binding_confirm"
        assert view.character_name == "阿明"


async def test_same_message_id_in_different_scope_is_processed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC3/AC8：重复入站键包含 scope；不同成员同 message_id 必须各自处理。"""
    target = _Target()
    other = SECOND_TARGET
    clock = FrozenClock()
    async with _window(
        monkeypatch,
        clock=clock,
        groups=ALL_GROUPS,
        members=ALL_MEMBERS,
    ) as window:
        first_token = await window.qualify(
            target, content="/bind", message_id="shared-id"
        )
        second_token = await window.qualify(
            other, content="/bind", message_id="shared-id"
        )
        assert first_token is not None
        assert second_token is not None

        first = await window.workflow.handle_event(
            _event(target, "/bind", "shared-id"), first_token
        )
        second = await window.workflow.handle_event(
            _event(other, "/bind", "shared-id"), second_token
        )

        assert first is not None
        assert first.body == NAME_INPUT
        assert second is not None, "不同 scope 的相同 message_id 不得被去重"
        assert second.body == NAME_INPUT
        assert (
            await window.workflow.get_session(_view_key(window.module, target))
            is not None
        )
        assert (
            await window.workflow.get_session(_view_key(window.module, other))
            is not None
        )


async def test_finish_send_is_noop_for_non_completed_replies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC10：非 completed 回复 finish_send 不得取消草稿或临时会话。"""
    target = _Target()
    clock = FrozenClock()
    async with _window(monkeypatch, clock=clock) as window:
        challenge_token = await window.qualify(
            target, content="/bind", message_id="qq-msg-70"
        )
        assert challenge_token is not None
        assert challenge_token.claim is not None
        code = challenge_token.claim.session_code
        challenge = await window.workflow.handle_event(
            _event(target, "/bind", "qq-msg-70"), challenge_token
        )
        assert challenge is not None
        await window.workflow.finish_send(challenge)
        assert window.collector.get_session(code) is not None
        pending = await window.workflow.get_session(_view_key(window.module, target))
        assert pending is not None
        assert pending.step == "challenge_pending"

        await _challenge_to_verified(
            window,
            target,
            code=code,
            message_id="qq-msg-70",
            group_id=GROUP_ID,
            member_qq=MEMBER_QQ,
        )
        name_token = await window.qualify(
            target, content="/bind", message_id="qq-msg-71"
        )
        assert name_token is not None
        name_reply = await window.workflow.handle_event(
            _event(target, "/bind", "qq-msg-71"), name_token
        )
        assert name_reply is not None
        assert name_reply.body == NAME_INPUT
        await window.workflow.finish_send(name_reply)
        assert window.collector.get_session(code) is not None
        still = await window.workflow.get_session(_view_key(window.module, target))
        assert still is not None
        assert still.step == "name_input"
