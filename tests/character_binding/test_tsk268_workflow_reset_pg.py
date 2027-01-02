"""TSK-268：单一 QQ 绑定工作流的连接代次重置（真实 PostgreSQL）。

本模块只经 ``QQBindingWorkflow`` 的公开入口观察行为：

* ``handle_event`` / ``get_session`` 观察草稿状态；
* ``reset_generation`` 与 ``close`` 是唯一的状态失效入口；
* ``ReplyEvidenceCollector.get_session`` 观察底层 OneBot 取证会话；
* 真实 PostgreSQL 观察“失效后绝不写入”。

核心回归：``business`` 作用域草稿（已映射群里尚未登记角色的成员）此前没有任何
协调器认领，因此连接代次推进只清空了协调器与取证会话，草稿仍然存活并且在
``/bind confirm`` 时真实写入 PostgreSQL。统一工作流后，全部草稿与取证会话由
同一个 ``_generation`` 原子失效。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest
from sqlalchemy import text

from komari_bot.db.group_transaction_locks import lock_group_scope
from komari_bot.plugins.character_binding import BindingTransaction
from komari_bot.plugins.character_binding.reply_evidence import ReplyEvidence
from komari_bot.plugins.group_admission import (
    QQInitialBindRequest,
    recheck_qq_effect,
)
from tests.character_binding.conftest import require_postgres
from tests.character_binding.qq_workflow_support import (
    WorkflowWindow,
    open_workflow_window,
)
from tests.character_binding.tsk277_support import (
    BINDING_CONFIRM,
    EXPIRED,
    NAME_INPUT,
    FrozenClock,
    make_event,
    make_token,
)
from tests.komari_roulette.command_support import PG_REQUIRED, create_engine_and_factory
from tests.pg_support import backend_pid, wait_for_blocked

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

pytestmark = [pytest.mark.asyncio, PG_REQUIRED]

_NAME = "阿明"
_BASE_TIME = datetime(2026, 9, 8, 12, 0, tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class ResetScope:
    """一个唯一的 app/群/成员作用域及其规范数字身份。"""

    app_id: str
    group_openid: str
    group_id: int
    member_openid: str
    member_qq: int


def reset_scope(tag: str) -> ResetScope:
    suffix = uuid4().hex[:10]
    return ResetScope(
        app_id=f"tsk268-app-{tag}-{suffix}",
        group_openid=f"tsk268-group-{tag}-{suffix}",
        group_id=268000 + (int(suffix[:4], 16) % 900),
        member_openid=f"tsk268-member-{tag}-{suffix}",
        member_qq=268000 + (int(suffix[4:8], 16) % 90000),
    )


def _frozen_clock() -> FrozenClock:
    return FrozenClock(_BASE_TIME)


async def _member_name(
    factory: async_sessionmaker[AsyncSession],
    current: ResetScope,
) -> str | None:
    async with factory() as session:
        return await session.scalar(
            text(
                "SELECT character_name FROM komari_character_binding_members "
                "WHERE app_id = :app_id AND group_openid = :group_openid "
                "AND member_openid = :member_openid"
            ),
            {
                "app_id": current.app_id,
                "group_openid": current.group_openid,
                "member_openid": current.member_openid,
            },
        )


async def _scope_row_counts(
    factory: async_sessionmaker[AsyncSession],
    current: ResetScope,
) -> tuple[int, int]:
    params = {"app_id": current.app_id, "group_openid": current.group_openid}
    async with factory() as session:
        groups = await session.scalar(
            text(
                "SELECT count(*) FROM komari_character_binding_groups "
                "WHERE app_id = :app_id AND group_openid = :group_openid"
            ),
            params,
        )
        members = await session.scalar(
            text(
                "SELECT count(*) FROM komari_character_binding_members "
                "WHERE app_id = :app_id AND group_openid = :group_openid"
            ),
            params,
        )
    return int(groups or 0), int(members or 0)


async def _cleanup(engine: AsyncEngine, *scopes: ResetScope) -> None:
    async with engine.begin() as connection:
        for current in scopes:
            for table in (
                "komari_character_binding_members",
                "komari_character_binding_groups",
            ):
                await connection.execute(
                    text(
                        f"DELETE FROM {table} "
                        "WHERE app_id = :app_id AND group_openid = :group_openid"
                    ),
                    {
                        "app_id": current.app_id,
                        "group_openid": current.group_openid,
                    },
                )


async def _seed_binding(
    factory: async_sessionmaker[AsyncSession],
    current: ResetScope,
    name: str,
) -> None:
    async with factory() as session:
        await BindingTransaction(session).bind(
            app_id=current.app_id,
            group_id=str(current.group_id),
            group_openid=current.group_openid,
            member_qq=str(current.member_qq),
            member_openid=current.member_openid,
            character_name=name,
        )
        await session.commit()


def _event(current: ResetScope, content: str, message_id: str) -> Any:
    return make_event(
        content=content,
        message_id=message_id,
        app_id=current.app_id,
        group_openid=current.group_openid,
        member_openid=current.member_openid,
    )


async def _drive_to_confirm(
    window: WorkflowWindow,
    current: ResetScope,
    *,
    token: Any,
    prefix: str,
    name: str = _NAME,
) -> str:
    started = await window.workflow.handle_event(
        _event(current, "/bind", f"{prefix}-1"), token
    )
    assert started is not None
    assert started.body == NAME_INPUT
    view = await window.workflow.get_session(window.scope(current))
    assert view is not None
    session_code = view.session_code
    preview = await window.workflow.handle_event(
        _event(current, f"/bind name {session_code} {name}", f"{prefix}-2"),
        token,
    )
    assert preview is not None
    assert preview.body == BINDING_CONFIRM.format(name=name)
    return session_code


def _business_token(current: ResetScope, *, qq_message_id: str) -> Any:
    """已映射群的一份 business 准入 token：群与成员身份都已确认。"""
    return make_token(
        scope="business",
        app_id=current.app_id,
        group_openid=current.group_openid,
        member_openid=current.member_openid,
        qq_message_id=qq_message_id,
        group_id=current.group_id,
        member_qq=current.member_qq,
    )


async def test_reset_generation_invalidates_business_scope_draft_before_confirm(
    binding_manager: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """核心回归：已映射群的 business 草稿在代次推进后不得再写入 PostgreSQL。"""
    require_postgres()
    current = reset_scope("business")
    async for engine, factory in create_engine_and_factory():
        try:
            async with open_workflow_window(
                monkeypatch,
                clock=_frozen_clock(),
                factory=factory,
                manager=binding_manager,
                groups={(current.app_id, current.group_openid): current.group_id},
                members={current.member_openid: current.member_qq},
            ) as window:
                token = _business_token(current, qq_message_id="reset-business-1")
                session_code = await _drive_to_confirm(
                    window, current, token=token, prefix="reset-business"
                )

                window.workflow.reset_generation()

                confirmed = await window.workflow.handle_event(
                    _event(current, f"/bind confirm {session_code}", "rb-3"),
                    token,
                )
                assert confirmed is None or confirmed.body == EXPIRED
                assert await window.workflow.get_session(window.scope(current)) is None
                assert await _member_name(factory, current) is None, (
                    "代次推进后 business 草稿的 confirm 不得写入 PostgreSQL"
                )
                assert await _scope_row_counts(factory, current) == (0, 0)
        finally:
            await _cleanup(engine, current)


async def test_reset_generation_mid_lock_wait_writes_nothing(
    binding_manager: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """事务锁内复核：confirm 停在组锁等待时代次推进，获锁后必须零写入。"""
    require_postgres()
    current = reset_scope("lock")
    async for engine, factory in create_engine_and_factory():
        try:
            async with open_workflow_window(
                monkeypatch,
                clock=_frozen_clock(),
                factory=factory,
                manager=binding_manager,
                groups={(current.app_id, current.group_openid): current.group_id},
                members={current.member_openid: current.member_qq},
            ) as window:
                token = _business_token(current, qq_message_id="reset-lock-1")
                session_code = await _drive_to_confirm(
                    window, current, token=token, prefix="reset-lock"
                )

                blocker = factory()
                await lock_group_scope(
                    blocker,
                    app_id=current.app_id,
                    group_openid=current.group_openid,
                )
                blocker_pid = await backend_pid(blocker)
                task = window.track(
                    window.workflow.handle_event(
                        _event(current, f"/bind confirm {session_code}", "rl-3"),
                        token,
                    )
                )
                await wait_for_blocked(factory, blocker_pid)

                window.workflow.reset_generation()
                await blocker.rollback()
                await blocker.close()
                result = await task

                assert result is None, "代次推进后获锁确认必须静默"
                assert await _member_name(factory, current) is None
                assert await _scope_row_counts(factory, current) == (0, 0)
        finally:
            await _cleanup(engine, current)


async def test_reset_generation_invalidates_every_draft_kind_and_collector_sessions(
    binding_manager: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """一次代次推进原子失效全部草稿种类与底层取证会话。"""
    require_postgres()
    business = reset_scope("all-business")
    rename = reset_scope("all-rename")
    unbind = reset_scope("all-unbind")
    unmapped = reset_scope("all-challenge")
    gated = reset_scope("all-gated")
    async for engine, factory in create_engine_and_factory():
        try:
            await _seed_binding(factory, rename, "旧名")
            await _seed_binding(factory, unbind, "旧名")
            async with open_workflow_window(
                monkeypatch,
                clock=_frozen_clock(),
                factory=factory,
                manager=binding_manager,
                groups={
                    (business.app_id, business.group_openid): business.group_id,
                    (rename.app_id, rename.group_openid): rename.group_id,
                    (unbind.app_id, unbind.group_openid): unbind.group_id,
                },
                members={
                    business.member_openid: business.member_qq,
                    rename.member_openid: rename.member_qq,
                    unbind.member_openid: unbind.member_qq,
                },
                app_ids=(
                    business.app_id,
                    rename.app_id,
                    unbind.app_id,
                    unmapped.app_id,
                    gated.app_id,
                ),
            ) as window:
                await _drive_to_confirm(
                    window,
                    business,
                    token=_business_token(business, qq_message_id="ab-1"),
                    prefix="all-business",
                )

                for current, operation in ((rename, "rename"), (unbind, "unbind")):
                    reply = await window.workflow.handle_event(
                        _event(current, f"/bind {operation}", f"a{operation}-1"),
                        _business_token(current, qq_message_id=f"a{operation}-1"),
                    )
                    assert reply is not None, f"{operation} 预览必须可达"

                # 未映射群：真实初始认领 → 取证会话 + challenge 草稿。
                challenge_token = await window.qualify(
                    unmapped, content="/bind", message_id="all-challenge-1"
                )
                assert challenge_token is not None
                challenge_reply = await window.workflow.handle_event(
                    _event(unmapped, "/bind", "all-challenge-1"), challenge_token
                )
                assert challenge_reply is not None
                challenge_view = await window.workflow.get_session(
                    window.scope(unmapped)
                )
                assert challenge_view is not None
                challenge_code = challenge_view.session_code
                assert (
                    window.collector_for(unmapped.app_id).get_session(challenge_code)
                    is not None
                )

                # 证据到达后的 verified 草稿：同一会话推进到名字输入。
                verified_token = await window.workflow.accept_reply_evidence(
                    ReplyEvidence(
                        app_id=unmapped.app_id,
                        session_code=challenge_code,
                        group_openid=unmapped.group_openid,
                        member_openid=unmapped.member_openid,
                        group_id=str(unmapped.group_id),
                        member_qq=str(unmapped.member_qq),
                        original_command="/bind",
                        qq_message_id="all-challenge-1",
                        onebot_original_message_id=268001,
                        challenge_message_id=268002,
                        connection_generation=challenge_token.connection_generation,
                    )
                )
                assert verified_token is not None
                advanced = await window.workflow.handle_event(
                    _event(unmapped, "/bind", "all-challenge-2"), verified_token
                )
                assert advanced is not None
                assert advanced.body == NAME_INPUT

                gated_token = await window.qualify(
                    gated, content="/bind", message_id="all-gated-1"
                )
                assert gated_token is not None
                await window.workflow.handle_event(
                    _event(gated, "/bind", "all-gated-1"), gated_token
                )
                gated_view = await window.workflow.get_session(window.scope(gated))
                assert gated_view is not None
                gated_code = gated_view.session_code
                assert (
                    window.collector_for(gated.app_id).get_session(gated_code)
                    is not None
                )

                for current in (business, rename, unbind, unmapped, gated):
                    assert (
                        await window.workflow.get_session(window.scope(current))
                        is not None
                    ), f"{current.app_id} 草稿在重置前必须存在"

                window.workflow.reset_generation()

                for current in (business, rename, unbind, unmapped, gated):
                    assert (
                        await window.workflow.get_session(window.scope(current))
                        is None
                    ), f"{current.app_id} 草稿必须被原子清空"
                assert window.collector_for(unmapped.app_id).get_session(challenge_code) is None
                assert window.collector_for(gated.app_id).get_session(gated_code) is None
        finally:
            await _cleanup(engine, business, rename, unbind)


async def test_reset_generation_keeps_workflow_active_for_new_bind(
    binding_manager: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """代次推进是重连语义：失效全部旧状态，但新 /bind 必须照常工作。"""
    require_postgres()
    current = reset_scope("reconnect")
    unmapped = reset_scope("reconnect-challenge")
    async for engine, factory in create_engine_and_factory():
        try:
            async with open_workflow_window(
                monkeypatch,
                clock=_frozen_clock(),
                factory=factory,
                manager=binding_manager,
                groups={(current.app_id, current.group_openid): current.group_id},
                members={current.member_openid: current.member_qq},
                app_ids=(current.app_id, unmapped.app_id),
            ) as window:
                stale = await _drive_to_confirm(
                    window,
                    current,
                    token=_business_token(current, qq_message_id="rc-1"),
                    prefix="reconnect",
                )
                window.workflow.reset_generation()

                fresh = await window.workflow.handle_event(
                    _event(current, "/bind", "rc-9"),
                    _business_token(current, qq_message_id="rc-9"),
                )
                assert fresh is not None, "代次推进后工作流必须保持可用"
                assert fresh.body == NAME_INPUT
                fresh_view = await window.workflow.get_session(window.scope(current))
                assert fresh_view is not None
                assert fresh_view.session_code != stale

                challenge_token = await window.qualify(
                    unmapped, content="/bind", message_id="rc-10"
                )
                assert challenge_token is not None, "重连后未映射群仍可发起认领"
        finally:
            await _cleanup(engine, current)


async def test_close_invalidates_every_session_and_withdraws_authority(
    binding_manager: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """停机重置：清空全部会话与取证会话，并卸载 QQ 权限适配器。"""
    require_postgres()
    current = reset_scope("close")
    async for engine, factory in create_engine_and_factory():
        try:
            async with open_workflow_window(
                monkeypatch,
                clock=_frozen_clock(),
                factory=factory,
                manager=binding_manager,
                groups={(current.app_id, current.group_openid): current.group_id},
                members={current.member_openid: current.member_qq},
            ) as window:
                token = _business_token(current, qq_message_id="close-1")
                await _drive_to_confirm(window, current, token=token, prefix="close")

                await window.workflow.close()

                assert await window.workflow.get_session(window.scope(current)) is None
                closed = await window.workflow.handle_event(
                    _event(current, "/bind", "close-9"), token
                )
                assert closed is None, "停机后不得再推进任何草稿"
                assert window.runtime_collectors() == ()
                decision = await recheck_qq_effect(token, effect="business")
                assert decision.allowed is False
                assert decision.reason_code == "authority_unavailable"
                assert await _member_name(factory, current) is None
        finally:
            await _cleanup(engine, current)


async def test_collector_connection_generation_follows_workflow_reset(
    binding_manager: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """底层 OneBot 取证收集器的连接代次必须随工作流一起推进。"""
    require_postgres()
    current = reset_scope("collector")
    async for engine, factory in create_engine_and_factory():
        try:
            async with open_workflow_window(
                monkeypatch,
                clock=_frozen_clock(),
                factory=factory,
                manager=binding_manager,
                app_ids=(current.app_id,),
            ) as window:
                before = window.collector.connection_generation
                window.workflow.reset_generation()
                assert window.collector.connection_generation == before + 1
        finally:
            await _cleanup(engine, current)


async def test_claim_is_released_on_generation_advance(
    binding_manager: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """认领的挑战记录同样属于唯一代次：推进后 resolve 必须为空。"""
    require_postgres()
    current = reset_scope("claim")
    async for engine, factory in create_engine_and_factory():
        try:
            async with open_workflow_window(
                monkeypatch,
                clock=_frozen_clock(),
                factory=factory,
                manager=binding_manager,
                app_ids=(current.app_id,),
            ) as window:
                claim = await window.workflow.claim_initial_bind(
                    QQInitialBindRequest(
                        app_id=current.app_id,
                        group_openid=current.group_openid,
                        member_openid=current.member_openid,
                        qq_message_id="claim-1",
                        command="/bind",
                    )
                )
                assert claim is not None
                assert window.collector.get_session(claim.session_code) is not None

                window.workflow.reset_generation()

                assert (
                    await window.workflow.resolve_verified_binding_session(
                        current.app_id,
                        current.group_openid,
                        current.member_openid,
                    )
                    is None
                )
                assert window.collector.get_session(claim.session_code) is None
        finally:
            await _cleanup(engine, current)


async def test_new_draft_after_reset_gets_a_fresh_absolute_ttl(
    binding_manager: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """代次推进不延长任何期限：新草稿从自己的创建时刻重新计 10 分钟。"""
    require_postgres()
    current = reset_scope("ttl")
    clock = _frozen_clock()
    async for engine, factory in create_engine_and_factory():
        try:
            async with open_workflow_window(
                monkeypatch,
                clock=clock,
                factory=factory,
                manager=binding_manager,
                groups={(current.app_id, current.group_openid): current.group_id},
                members={current.member_openid: current.member_qq},
            ) as window:
                await _drive_to_confirm(
                    window,
                    current,
                    token=_business_token(current, qq_message_id="ttl-1"),
                    prefix="ttl",
                )
                window.workflow.reset_generation()
                clock.advance(timedelta(minutes=3))
                fresh = await window.workflow.handle_event(
                    _event(current, "/bind", "ttl-9"),
                    _business_token(current, qq_message_id="ttl-9"),
                )
                assert fresh is not None
                view = await window.workflow.get_session(window.scope(current))
                assert view is not None
                assert view.expires_at == clock() + timedelta(minutes=10)
        finally:
            await _cleanup(engine, current)


class _GatedPublish:
    """Delegate every manager read; gate only the snapshot publish.

    生产 ``_publish`` 是 confirm 提交之后、成功回复构造之前唯一的 ``await``。
    在这里插入一次代次推进，就能命中“提交已落库、回复尚未构造”的真实窗口。
    """

    def __init__(self, manager: Any, started: Any, release: Any) -> None:
        self._manager = manager
        self._started = started
        self._release = release

    def get_qq_character_name(self, **kwargs: Any) -> Any:
        return self._manager.get_qq_character_name(**kwargs)

    async def get_legacy_character_name(self, user_id: str) -> Any:
        return await self._manager.get_legacy_character_name(user_id)

    async def refresh_snapshot(self) -> None:
        self._started.set()
        await self._release.wait()
        await self._manager.refresh_snapshot()


async def test_confirm_returns_no_reply_when_reset_during_publish(
    binding_manager: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """提交后的发布等待期间推进代次：不得返回成功回复，也不得残留待发送回复。"""
    import asyncio

    require_postgres()
    current = reset_scope("publish")
    started = asyncio.Event()
    release = asyncio.Event()
    async for engine, factory in create_engine_and_factory():
        try:
            async with open_workflow_window(
                monkeypatch,
                clock=_frozen_clock(),
                factory=factory,
                manager=_GatedPublish(binding_manager, started, release),
                groups={(current.app_id, current.group_openid): current.group_id},
                members={current.member_openid: current.member_qq},
            ) as window:
                token = _business_token(current, qq_message_id="reset-publish-1")
                session_code = await _drive_to_confirm(
                    window, current, token=token, prefix="reset-publish"
                )
                task = window.track(
                    window.workflow.handle_event(
                        _event(current, f"/bind confirm {session_code}", "rp-3"),
                        token,
                    )
                )
                await asyncio.wait_for(started.wait(), timeout=5)
                window.workflow.reset_generation()
                release.set()
                reply = await task

                assert reply is None, "发布等待期间推进代次不得返回成功回复"
                assert not window.workflow._completed_replies, (
                    "失效后不得留下待发送的已完成回复"
                )
                assert await _member_name(factory, current) == _NAME, (
                    "已提交的 PostgreSQL 写入不得因代次推进被回滚"
                )
        finally:
            release.set()
            await _cleanup(engine, current)
