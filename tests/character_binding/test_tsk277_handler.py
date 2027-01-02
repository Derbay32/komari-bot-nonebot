"""TSK-277 真实 QQ handler 装配：state token、真实 Markdown 载荷与发送前重审。

导入真实 `komari_bot.plugins.character_binding` 包（不是 shim），经 274 真实
event_preprocessor 把 token 写入共享 state，再用真实 NoneBot
`message.handle_event` 分发 QQ 事件，断言 `post_group_messages` 的真实载荷。
工作流是唯一真实的 `QQBindingWorkflow`；没有可脚本化的假协调器。
"""

from __future__ import annotations

from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest

from tests.character_binding.qq_workflow_support import (
    WorkflowWindow,
    open_workflow_window,
)
from tests.character_binding.reply_evidence_support import (
    _real_character_binding_package,
)
from tests.character_binding.tsk277_support import (
    APP_ID,
    BAD_COMMAND,
    CANCEL_BUTTON,
    CHALLENGE_BODY,
    CONTINUE_BUTTON,
    GROUP_ID,
    GROUP_OPENID,
    MEMBER_OPENID,
    FrozenClock,
    markdown_content,
    payload_buttons,
    reference_message_id,
)
from tests.group_admission.management_support import prepare_control_plane
from tests.group_admission.qq_admission_support import (
    QQProbeBot,
    dispatch_qq,
    event_gate_context,
    make_c2c,
    make_group_at,
    make_plain_group,
)
from tests.group_admission.runtime_support import AdmissionStorageFake, stored_policy

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

pytestmark = pytest.mark.group_admission_acceptance

REPLY_EVIDENCE_MODULE = "komari_bot.plugins.character_binding.reply_evidence"

UNSUPPORT_TIPS = "当前客户端不支持此按钮。"


async def _never_banned(_member_qq: int, _scope: str) -> bool:
    return False


class _FailingSendBot(QQProbeBot):
    """第一次发送即抛错，用于验证“发送不确定不追加 fallback”。"""

    async def call_api(self, api: str, **data: object) -> Any:
        self.calls.append((api, data))
        raise RuntimeError("simulated send outcome unknown")  # noqa: TRY003


class _CountingBanChecker:
    """记录封禁读取次数，并可按次数放行；用于发送窗口重审断言。"""

    def __init__(
        self,
        *,
        allow_first: int | None = None,
        on_check: Callable[[], None] | None = None,
    ) -> None:
        self.allow_first = allow_first
        self.calls = 0
        self._on_check = on_check

    async def __call__(self, _member_qq: int, _scope: str) -> bool:
        self.calls += 1
        if self._on_check is not None:
            self._on_check()
        if self.allow_first is None:
            return False
        return self.calls > self.allow_first


@asynccontextmanager
async def _workflow_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    groups: dict[tuple[str, str], int] | None = None,
    members: dict[str, int] | None = None,
    ban_checker: Callable[[int, str], Awaitable[bool]] | None = None,
    legacy_loader: Callable[[str], Awaitable[str | None]] | None = None,
    policy: dict[str, object] | None = None,
    count_claims: bool = False,
) -> AsyncIterator[dict[str, Any]]:
    """真实 preprocessor + 真实 character_binding 包 + 真实单一工作流。"""
    await prepare_control_plane(
        monkeypatch,
        AdmissionStorageFake(
            stored_policy(1, policy or {"mode": "blacklist", "group_ids": []})
        ),
    )
    clock = FrozenClock(datetime(2026, 9, 8, 12, 0, tzinfo=UTC))
    async with event_gate_context():
        with _real_character_binding_package():
            async with open_workflow_window(
                monkeypatch,
                clock=clock,
                groups=groups,
                members=members,
                ban_checker=ban_checker or _never_banned,
                legacy_loader=legacy_loader,
                app_ids=(APP_ID,),
                prepare=False,
                install_global=True,
                collect_claims=count_claims,
            ) as window:
                yield {
                    "window": window,
                    "clock": clock,
                    "claim_calls": window.claims,
                }


def _only_call(bot: QQProbeBot) -> dict[str, Any]:
    assert len(bot.calls) == 1, f"expected exactly one send, got {bot.calls}"
    api, data = bot.calls[0]
    assert api == "post_group_messages"
    return data


def _serialized_buttons(data: dict[str, Any]) -> list[dict[str, Any]]:
    """真实 post_group_messages 载荷中 keyboard 的实际序列化按钮字段。"""
    keyboard = data.get("keyboard")
    assert keyboard is not None, "挑战载荷必须携带 keyboard"
    dumped = keyboard.model_dump(exclude_none=True)
    return [button for row in dumped["content"]["rows"] for button in row["buttons"]]


def _assert_settled_button_fields(button: dict[str, Any]) -> None:
    """TSK-298/299 定稿：公开命令按钮序列化后的必填字段值。

    只断言协议要求的字段值；button id 等可选 SDK 字段保持可选，
    不禁止出现，也不做序列化字段白名单。
    """
    render_data = button["render_data"]
    assert render_data["visited_label"] == render_data["label"]
    assert render_data["style"] == 0
    action = button["action"]
    assert action["type"] == 2
    assert action["permission"] == {"type": 2}, "必须显式序列化 permission.type=2"
    assert action["reply"] is False
    assert action["enter"] is False
    assert action["unsupport_tips"] == UNSUPPORT_TIPS


async def test_real_handler_sends_markdown_challenge_with_quote_and_no_second_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC1/AC4/AC9/AC11：真实 handler 消费 state token、真实 Markdown 载荷、原生引用。"""
    async with _workflow_env(monkeypatch, count_claims=True) as env:
        bot = QQProbeBot(APP_ID)
        await dispatch_qq(
            bot,
            make_group_at(
                content="/bind",
                message_id="qq-handler-1",
                group_openid=GROUP_OPENID,
                member_openid=MEMBER_OPENID,
            ),
        )

        assert len(env["claim_calls"]) == 1, "handler 不得重复初始 claim"
        data = _only_call(bot)
        body = markdown_content(data)
        assert body.startswith("正在确认你的本群身份。\n会话码：")
        session_code = body.split("会话码：", 1)[1].split("\n", 1)[0]
        assert body == CHALLENGE_BODY.format(session=session_code)
        assert data["msg_type"] == 2
        assert data.get("content") is None
        assert payload_buttons(data) == [
            (CONTINUE_BUTTON, "/bind", 2),
            (CANCEL_BUTTON, f"/bind cancel {session_code}", 2),
        ]
        for button in _serialized_buttons(data):
            _assert_settled_button_fields(button)
        assert reference_message_id(data) == "qq-handler-1"
        assert data["group_openid"] == GROUP_OPENID


async def test_real_handler_does_not_send_twice_for_duplicate_inbound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC3/AC8：同一入站消息重复投递只发送一次。"""
    async with _workflow_env(monkeypatch, count_claims=True) as env:
        bot = QQProbeBot(APP_ID)
        event = make_group_at(
            content="/bind",
            message_id="qq-handler-dup",
            group_openid=GROUP_OPENID,
            member_openid=MEMBER_OPENID,
        )
        await dispatch_qq(bot, event)
        await dispatch_qq(bot, event)

        assert len(env["claim_calls"]) == 2, "preprocessor 可重复查询，但 handler 不得重复处理"
        assert len(bot.calls) == 1, f"duplicate inbound must not send twice: {bot.calls}"


async def test_real_handler_ignores_non_bind_and_non_native_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC1/AC12：只响应 QQ 群 @ 的 /bind 英文子命令；其他事件静默。"""
    async with _workflow_env(
        monkeypatch,
        groups={(APP_ID, GROUP_OPENID): GROUP_ID},
    ):
        bot = QQProbeBot(APP_ID)
        await dispatch_qq(
            bot,
            make_group_at(
                content="/轮盘 开枪",
                message_id="qq-handler-game",
                group_openid=GROUP_OPENID,
                member_openid=MEMBER_OPENID,
            ),
        )
        await dispatch_qq(
            bot,
            make_group_at(
                content="普通聊天",
                message_id="qq-handler-chat",
                group_openid=GROUP_OPENID,
                member_openid=MEMBER_OPENID,
            ),
        )
        await dispatch_qq(
            bot,
            make_plain_group(content="/bind"),
        )
        await dispatch_qq(bot, make_c2c(content="/bind"))

        assert bot.calls == [], f"non /bind or non native @ must stay silent: {bot.calls}"


async def test_real_handler_send_failure_does_not_append_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC1：发送结果不确定时只发生一次尝试，不补发任何替代消息。"""
    async with _workflow_env(monkeypatch):
        bot = _FailingSendBot(APP_ID)
        with suppress(Exception):
            await dispatch_qq(
                bot,
                make_group_at(
                    content="/bind",
                    message_id="qq-handler-fail",
                    group_openid=GROUP_OPENID,
                    member_openid=MEMBER_OPENID,
                ),
            )

        assert len(bot.calls) == 1, f"no fallback allowed: {bot.calls}"


async def test_restricted_group_stays_silent_even_for_configured_superuser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC9：映射≠白名单、SUPERUSER 无群 bypass；受限群静默且不建草稿。"""
    async with _workflow_env(
        monkeypatch,
        groups={(APP_ID, GROUP_OPENID): GROUP_ID},
        # conftest SUPERUSERS = {"42", "669293859"}
        members={MEMBER_OPENID: 42},
        policy={"mode": "blacklist", "group_ids": [GROUP_ID]},
    ) as env:
        bot = QQProbeBot(APP_ID)
        await dispatch_qq(
            bot,
            make_group_at(
                content="/bind",
                message_id="qq-handler-restricted",
                group_openid=GROUP_OPENID,
                member_openid=MEMBER_OPENID,
            ),
        )

        assert bot.calls == []
        window: WorkflowWindow = env["window"]
        scope = window.module.WizardScope(
            app_id=APP_ID,
            group_openid=GROUP_OPENID,
            member_openid=MEMBER_OPENID,
        )
        assert await window.workflow.get_session(scope) is None


async def test_send_time_recheck_suppresses_reply_in_wait_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC9：handler 在真正发送前再次重审；handle_event 返回后失格不得发送。"""
    ban_state = {"banned": False}

    async def ban_checker(_member_qq: int, _scope: str) -> bool:
        return ban_state["banned"]

    async def flipping_legacy_loader(_member_qq: str) -> str | None:
        # 草稿已经建好、回复已经生成：此刻才开始封禁，只有发送前重审能看到。
        ban_state["banned"] = True
        return None

    async with _workflow_env(
        monkeypatch,
        groups={(APP_ID, GROUP_OPENID): GROUP_ID},
        members={MEMBER_OPENID: 20277},
        ban_checker=ban_checker,
        legacy_loader=flipping_legacy_loader,
    ):
        bot = QQProbeBot(APP_ID)
        await dispatch_qq(
            bot,
            make_group_at(
                content="/bind",
                message_id="qq-handler-window",
                group_openid=GROUP_OPENID,
                member_openid=MEMBER_OPENID,
            ),
        )

        assert ban_state["banned"] is True, "必须命中真实的生成中窗口"
        assert bot.calls == [], "等待窗口内失格后不得发送"


async def test_positive_control_send_performs_send_time_recheck(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC9 对照：允许时仍须出现发送前重审，且恰好一次真实发送。"""
    checker = _CountingBanChecker()
    async with _workflow_env(
        monkeypatch,
        groups={(APP_ID, GROUP_OPENID): GROUP_ID},
        members={MEMBER_OPENID: 20278},
        ban_checker=checker,
    ):
        bot = QQProbeBot(APP_ID)
        await dispatch_qq(
            bot,
            make_group_at(
                content="/bind",
                message_id="qq-handler-window-ok",
                group_openid=GROUP_OPENID,
                member_openid=MEMBER_OPENID,
            ),
        )

        assert len(bot.calls) == 1
        assert checker.calls >= 3, (
            "门禁、生成前与发送前都必须真实复查准入"
        )


async def test_real_handler_ignores_changed_content_for_same_inbound_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC3/AC8：重复入站按 scope+message_id 判定，content 变化也不得执行。"""
    async with _workflow_env(monkeypatch):
        bot = QQProbeBot(APP_ID)
        await dispatch_qq(
            bot,
            make_group_at(
                content="/bind",
                message_id="qq-handler-dup-content",
                group_openid=GROUP_OPENID,
                member_openid=MEMBER_OPENID,
            ),
        )
        assert len(bot.calls) == 1

        # 同一 scope+message_id、不同 content：不得再次执行或发送。
        await dispatch_qq(
            bot,
            make_group_at(
                content="/bind rename",
                message_id="qq-handler-dup-content",
                group_openid=GROUP_OPENID,
                member_openid=MEMBER_OPENID,
            ),
        )

        assert len(bot.calls) == 1, f"changed content with same id must be ignored: {bot.calls}"


async def test_real_handler_accepts_trimmed_initial_bind_without_losing_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC1/AC4：门禁按 strip 后精确 /bind 消耗 claim，handler 必须同样发挑战。"""
    async with _workflow_env(monkeypatch, count_claims=True) as env:
        bot = QQProbeBot(APP_ID)
        await dispatch_qq(
            bot,
            make_group_at(
                content=" /bind ",
                message_id="qq-handler-trimmed",
                group_openid=GROUP_OPENID,
                member_openid=MEMBER_OPENID,
            ),
        )

        assert len(env["claim_calls"]) == 1, "门禁已按 strip 后的 /bind 消耗初始 claim"
        data = _only_call(bot)
        body = markdown_content(data)
        assert body.startswith("正在确认你的本群身份。\n会话码："), (
            "trimmed /bind 不得只消耗 claim 而不发挑战"
        )
        assert data["group_openid"] == GROUP_OPENID


async def test_real_handler_ignores_bind_prefixed_non_command_but_reports_unknown_subcommand(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC1/AC11：/bindfoo 不是命令必须静默；/bind bogus 仍是未知子命令。"""
    async with _workflow_env(
        monkeypatch,
        groups={(APP_ID, GROUP_OPENID): GROUP_ID},
    ):
        bot = QQProbeBot(APP_ID)
        await dispatch_qq(
            bot,
            make_group_at(
                content="/bindfoo",
                message_id="qq-handler-prefix",
                group_openid=GROUP_OPENID,
                member_openid=MEMBER_OPENID,
            ),
        )
        assert bot.calls == [], f"/bindfoo 不是命令，必须静默: {bot.calls}"

        await dispatch_qq(
            bot,
            make_group_at(
                content="/bind bogus",
                message_id="qq-handler-unknown",
                group_openid=GROUP_OPENID,
                member_openid=MEMBER_OPENID,
            ),
        )
        assert len(bot.calls) == 1
        assert markdown_content(bot.calls[0][1]) == BAD_COMMAND
