"""TSK-254 复核修复：在途 await 与连接代次的竞态回归（非 PG）。

本模块只经 ``QQBindingWorkflow`` 的公开入口观察行为：

* ``handle_event`` 返回的 ``WizardReply``（或 ``None``）；
* ``authorize_send`` 的放行结论；
* ``get_session`` 的只读视图与三张内部状态表的空/非空事实。

每条用例都在一次真实 ``await`` 内部插入并发的 ``reset_generation()`` 或
``close()``，证明**失效之后绝不放行、绝不落表、绝不返回回复**：

* 已在该代次生成的回复（``WizardReply.connection_generation``）在代次推进
  后必须被 ``authorize_send`` 立即拒绝，而不是先跳过 canonical 复核再放行；
* ``recheck`` 在封禁读取等待期间被 close/reset 时必须拒绝效果；
* ``_start_verified`` / ``_handle_rename`` / ``_handle_unbind`` 在等待期间
  失效时不写会话、不返回回复。
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pytest

from tests.character_binding.qq_workflow_support import (
    WorkflowWindow,
    open_workflow_window,
)
from tests.character_binding.tsk277_support import (
    APP_ID,
    GROUP_ID,
    GROUP_OPENID,
    MEMBER_OPENID,
    MEMBER_QQ,
    NAME_INPUT,
    UNBIND_CONFIRM,
    FrozenClock,
    make_event,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


@dataclass(frozen=True, slots=True)
class _Target:
    """一个已映射且身份已确认的 QQ 群成员作用域。"""

    app_id: str = APP_ID
    group_openid: str = GROUP_OPENID
    member_openid: str = MEMBER_OPENID


TARGET = _Target()
GROUPS = {(APP_ID, GROUP_OPENID): GROUP_ID}
MEMBERS = {MEMBER_OPENID: MEMBER_QQ}


class _StubManager:
    """只提供工作流读取接缝的 canonical 名字与快照刷新替身。"""

    def __init__(self, name: str | None) -> None:
        self.name = name
        self.refreshes = 0

    def get_qq_character_name(
        self,
        *,
        app_id: str,
        group_openid: str,
        member_openid: str,
        fallback_nickname: str | None = None,
    ) -> str | None:
        del app_id, group_openid, member_openid, fallback_nickname
        return self.name

    async def get_legacy_character_name(self, user_id: str) -> str | None:
        del user_id
        return None

    async def refresh_snapshot(self) -> None:
        self.refreshes += 1


@dataclass
class _BanGate:
    """可开合的业务封禁读取闸门：开闸后在下一次真实 await 内挂起。"""

    started: asyncio.Event = field(default_factory=asyncio.Event)
    release: asyncio.Event = field(default_factory=asyncio.Event)
    armed: bool = False
    calls: int = 0

    async def __call__(self, _member_qq: int, _scope: str) -> bool:
        self.calls += 1
        if not self.armed:
            return False
        self.armed = False
        self.started.set()
        await self.release.wait()
        return False


@asynccontextmanager
async def _window(
    monkeypatch: pytest.MonkeyPatch,
    *,
    clock: FrozenClock,
    gate: _BanGate,
    manager: Any = None,
) -> AsyncIterator[WorkflowWindow]:
    async with open_workflow_window(
        monkeypatch,
        clock=clock,
        groups=GROUPS,
        members=MEMBERS,
        ban_checker=gate,
        manager=manager,
        app_ids=(APP_ID,),
    ) as window:
        yield window


def _event(content: str, message_id: str) -> Any:
    return make_event(
        content=content,
        message_id=message_id,
        group_openid=TARGET.group_openid,
        member_openid=TARGET.member_openid,
    )


def _tables_empty(workflow: Any) -> bool:
    return (
        not workflow._sessions
        and not workflow._by_code
        and not workflow._completed_replies
    )


async def _business_token(window: WorkflowWindow, message_id: str) -> Any:
    token = await window.qualify(TARGET, content="/bind", message_id=message_id)
    assert token is not None, "已映射且身份已确认的成员必须取得 business token"
    assert token.scope == "business"
    return token


async def test_authorize_send_rejects_reply_from_previous_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """代次推进后，上一代次生成的回复必须被发送前复核立即拒绝。"""
    gate = _BanGate()
    clock = FrozenClock()
    async with _window(monkeypatch, clock=clock, gate=gate) as window:
        token = await _business_token(window, "tsk254-authz-gen-1")
        reply = await window.workflow.handle_event(
            _event("/bind", "tsk254-authz-gen-1"), token
        )
        assert reply is not None
        assert reply.body == NAME_INPUT

        window.workflow.reset_generation()

        assert (
            await window.workflow.authorize_send(token, reply) is False
        ), "上一代次的回复不得在代次推进后放行"


async def test_authorize_send_rejects_reply_when_generation_resets_during_recheck(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """重审等待期间推进代次：发送前复核必须在 await 之后再次拒绝。"""
    gate = _BanGate()
    clock = FrozenClock()
    async with _window(monkeypatch, clock=clock, gate=gate) as window:
        token = await _business_token(window, "tsk254-authz-await-1")
        reply = await window.workflow.handle_event(
            _event("/bind", "tsk254-authz-await-1"), token
        )
        assert reply is not None

        gate.armed = True
        task = asyncio.create_task(window.workflow.authorize_send(token, reply))
        await asyncio.wait_for(gate.started.wait(), timeout=1)
        window.workflow.reset_generation()
        gate.release.set()

        assert await asyncio.wait_for(task, timeout=1) is False


async def test_recheck_rejects_when_reset_during_business_ban_await(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """效果复查在封禁读取等待期间被代次推进时必须故障关闭。"""
    gate = _BanGate()
    clock = FrozenClock()
    async with _window(monkeypatch, clock=clock, gate=gate) as window:
        token = await _business_token(window, "tsk254-recheck-reset-1")

        gate.armed = True
        task = asyncio.create_task(window.workflow.recheck(token, effect="business"))
        await asyncio.wait_for(gate.started.wait(), timeout=1)
        window.workflow.reset_generation()
        gate.release.set()
        decision = await asyncio.wait_for(task, timeout=1)

        assert decision.allowed is False
        assert decision.effect == "business"


async def test_recheck_rejects_when_closed_during_business_ban_await(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """效果复查在封禁读取等待期间被 close 时必须故障关闭。"""
    gate = _BanGate()
    clock = FrozenClock()
    async with _window(monkeypatch, clock=clock, gate=gate) as window:
        token = await _business_token(window, "tsk254-recheck-close-1")

        gate.armed = True
        task = asyncio.create_task(window.workflow.recheck(token, effect="business"))
        await asyncio.wait_for(gate.started.wait(), timeout=1)
        await window.workflow.close()
        gate.release.set()
        decision = await asyncio.wait_for(task, timeout=1)

        assert decision.allowed is False
        assert decision.effect == "business"


@pytest.mark.parametrize("invalidation", ("reset", "close"))
async def test_start_verified_does_not_store_session_after_concurrent_invalidation(
    monkeypatch: pytest.MonkeyPatch,
    invalidation: str,
) -> None:
    """``_start_verified`` 等待期间失效：不建会话、不返回回复。"""
    gate = _BanGate()
    clock = FrozenClock()
    async with _window(monkeypatch, clock=clock, gate=gate) as window:
        token = await _business_token(window, "tsk254-verified-1")
        gate.armed = True

        task = asyncio.create_task(
            window.workflow.handle_event(_event("/bind", "tsk254-verified-1"), token)
        )
        await asyncio.wait_for(gate.started.wait(), timeout=1)
        if invalidation == "reset":
            window.workflow.reset_generation()
        else:
            await window.workflow.close()
        gate.release.set()
        reply = await asyncio.wait_for(task, timeout=1)

        assert reply is None
        assert _tables_empty(window.workflow)
        assert await window.workflow.get_session(window.scope(TARGET)) is None


@pytest.mark.parametrize("invalidation", ("reset", "close"))
async def test_rename_does_not_store_session_after_concurrent_invalidation(
    monkeypatch: pytest.MonkeyPatch,
    invalidation: str,
) -> None:
    """``/bind rename`` 等待期间失效：不建草稿、不返回预览。"""
    gate = _BanGate()
    clock = FrozenClock()
    manager = _StubManager("阿明")
    async with _window(
        monkeypatch,
        clock=clock,
        gate=gate,
        manager=manager,
    ) as window:
        token = await _business_token(window, "tsk254-rename-1")
        gate.armed = True

        task = asyncio.create_task(
            window.workflow.handle_event(_event("/bind rename", "tsk254-rename-1"), token)
        )
        await asyncio.wait_for(gate.started.wait(), timeout=1)
        if invalidation == "reset":
            window.workflow.reset_generation()
        else:
            await window.workflow.close()
        gate.release.set()
        reply = await asyncio.wait_for(task, timeout=1)

        assert reply is None
        assert _tables_empty(window.workflow)
        assert await window.workflow.get_session(window.scope(TARGET)) is None


@pytest.mark.parametrize("invalidation", ("reset", "close"))
async def test_unbind_does_not_store_session_after_concurrent_invalidation(
    monkeypatch: pytest.MonkeyPatch,
    invalidation: str,
) -> None:
    """``/bind unbind`` 等待期间失效：不建草稿、不返回确认预览。"""
    gate = _BanGate()
    clock = FrozenClock()
    manager = _StubManager("阿明")
    async with _window(
        monkeypatch,
        clock=clock,
        gate=gate,
        manager=manager,
    ) as window:
        token = await _business_token(window, "tsk254-unbind-1")
        gate.armed = True

        task = asyncio.create_task(
            window.workflow.handle_event(_event("/bind unbind", "tsk254-unbind-1"), token)
        )
        await asyncio.wait_for(gate.started.wait(), timeout=1)
        if invalidation == "reset":
            window.workflow.reset_generation()
        else:
            await window.workflow.close()
        gate.release.set()
        reply = await asyncio.wait_for(task, timeout=1)

        assert reply is None
        assert _tables_empty(window.workflow)
        assert await window.workflow.get_session(window.scope(TARGET)) is None


@pytest.mark.parametrize("invalidation", ("reset", "close"))
async def test_name_command_does_not_advance_draft_after_concurrent_invalidation(
    monkeypatch: pytest.MonkeyPatch,
    invalidation: str,
) -> None:
    """``/bind name`` 等待期间失效：不推进草稿、不返回确认预览。"""
    gate = _BanGate()
    clock = FrozenClock()
    async with _window(monkeypatch, clock=clock, gate=gate) as window:
        token = await _business_token(window, "tsk254-name-1")
        started = await window.workflow.handle_event(
            _event("/bind", "tsk254-name-1"), token
        )
        assert started is not None
        view = await window.workflow.get_session(window.scope(TARGET))
        assert view is not None
        code = view.session_code

        gate.armed = True
        task = asyncio.create_task(
            window.workflow.handle_event(
                _event(f"/bind name {code} 阿明", "tsk254-name-2"), token
            )
        )
        await asyncio.wait_for(gate.started.wait(), timeout=1)
        if invalidation == "reset":
            window.workflow.reset_generation()
        else:
            await window.workflow.close()
        gate.release.set()
        reply = await asyncio.wait_for(task, timeout=1)

        assert reply is None
        assert _tables_empty(window.workflow)


async def test_unknown_effect_recheck_fails_closed_with_invalid_effect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """未知效果名不得回退为 business：必须以 ``invalid_effect`` 故障关闭。"""
    gate = _BanGate()
    clock = FrozenClock()
    async with _window(monkeypatch, clock=clock, gate=gate) as window:
        token = await _business_token(window, "tsk254-effect-1")

        decision = await window.workflow.recheck(token, effect="not-a-scope")

        assert decision.allowed is False
        assert decision.reason_code == "invalid_effect"


async def _code(window: WorkflowWindow) -> str:
    view = await window.workflow.get_session(window.scope(TARGET))
    assert view is not None, "阳性对照必须建立草稿"
    return str(view.session_code)


async def test_rename_and_unbind_previews_still_reachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """阳性对照：无并发失效时 rename/unbind 仍各自建立草稿并返回预览。"""
    gate = _BanGate()
    clock = FrozenClock()
    manager = _StubManager("阿明")
    async with _window(
        monkeypatch,
        clock=clock,
        gate=gate,
        manager=manager,
    ) as window:
        token = await _business_token(window, "tsk254-positive-1")
        rename = await window.workflow.handle_event(
            _event("/bind rename", "tsk254-positive-1"), token
        )
        assert rename is not None
        assert rename.body == NAME_INPUT
        view = await window.workflow.get_session(window.scope(TARGET))
        assert view is not None
        assert view.operation == "rename"
        assert view.character_name is None
        assert await window.workflow.cancel(await _code(window)) is True

        unbind = await window.workflow.handle_event(
            _event("/bind unbind", "tsk254-positive-2"), token
        )
        assert unbind is not None
        assert unbind.body == UNBIND_CONFIRM.format(name="阿明")
