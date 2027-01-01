"""TSK-268 测试装配：单一 QQ 绑定工作流（``QQBindingWorkflow``）。

只替换平台传输与准入策略存储：真实 ``group_admission`` 运行时、真实安装的
``QQAuthorityAdapter``、真实 ``ReplyEvidenceCollector`` 与真实工作流全程保留。
不提供任何假协调器、假向导或平行于生产的会话状态替身。
"""

from __future__ import annotations

import asyncio
import importlib
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pytest

from tests.character_binding.reply_evidence_support import OFFICIAL_BOT_QQ
from tests.character_binding.tsk277_support import FrozenClock, freeze_qq_now
from tests.group_admission.management_support import prepare_control_plane
from tests.group_admission.qq_admission_support import QQProbeBot, make_group_at
from tests.group_admission.runtime_support import AdmissionStorageFake, stored_policy

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

WORKFLOW_MODULE = "komari_bot.plugins.character_binding.qq_workflow"
REPLY_EVIDENCE_MODULE = "komari_bot.plugins.character_binding.reply_evidence"
#: 统一工作流必须从单一模块暴露的公共契约。
WORKFLOW_CONTRACT = (
    "BindingCommitOutcomeUnknownError",
    "QQBindingWorkflow",
    "WizardButton",
    "WizardReply",
    "WizardScope",
    "WizardSessionView",
    "WizardStep",
    "bind_command_text",
    "get_qq_binding_workflow",
    "set_qq_binding_workflow",
)


async def empty_fetcher(_message_id: int) -> dict[str, object]:
    """OneBot ``get_msg`` 只读替身：本装配从不主动补取。"""
    return {}


async def never_banned(_member_qq: int, _scope: str) -> bool:
    return False


def unused_session_factory() -> Any:
    """未触库路径不得打开数据库会话。"""
    raise AssertionError("本用例路径不得打开数据库会话")


def require_workflow_contract(*names: str) -> Any:
    """加载真实工作流模块；生产 seam 缺失时给出明确业务 RED。"""
    try:
        module = importlib.import_module(WORKFLOW_MODULE)
    except ModuleNotFoundError as error:
        pytest.fail(f"TSK-268 生产 seam 缺失：{WORKFLOW_MODULE}（{error}）")
    missing = [
        name for name in (names or WORKFLOW_CONTRACT) if not hasattr(module, name)
    ]
    if missing:
        pytest.fail(f"TSK-268 工作流公共契约缺失：{missing}")
    return module


def reply_evidence_module() -> Any:
    return importlib.import_module(REPLY_EVIDENCE_MODULE)


def counting_claims(
    monkeypatch: pytest.MonkeyPatch,
    workflow: Any,
) -> list[Any]:
    """在真实 ``claim_initial_bind`` 上挂一个调用计数器。

    只记录并转交真实实现：本函数不替代认领逻辑，用于断言“恰好一次初始取证”
    这类次数契约。
    """
    calls: list[Any] = []
    original = workflow.claim_initial_bind

    async def counted(request: Any) -> Any:
        calls.append(request)
        return await original(request)

    monkeypatch.setattr(workflow, "claim_initial_bind", counted)
    return calls


@dataclass
class WorkflowWindow:
    """一份已启动的真实工作流及其可观察接缝。"""

    workflow: Any
    collectors: tuple[Any, ...]
    clock: FrozenClock
    module: Any
    _groups: Mapping[tuple[str, str], int] = field(default_factory=dict)
    claims: list[Any] = field(default_factory=list)
    closed: bool = False
    _install_global: bool = False
    _tasks: list[asyncio.Task[Any]] = field(default_factory=list)

    @property
    def collector(self) -> Any:
        """第一台取证收集器（单应用用例的直接接缝）。"""
        assert self.collectors, "本窗口未装配取证收集器"
        return self.collectors[0]

    def collector_for(self, app_id: str) -> Any:
        for collector in self.collectors:
            if collector.app_id == app_id:
                return collector
        message = f"no collector for {app_id}"
        raise AssertionError(message)

    def scope(self, current: Any) -> Any:
        """一个作用域的公共只读视图键。"""
        return self.module.WizardScope(
            app_id=current.app_id,
            group_openid=current.group_openid,
            member_openid=current.member_openid,
        )

    async def qualify(
        self,
        current: Any,
        *,
        content: str,
        message_id: str,
    ) -> Any:
        """经真实 ``qualify_qq_event`` 取得一份准入 token。"""
        admission = importlib.import_module("komari_bot.plugins.group_admission")
        bot = QQProbeBot(current.app_id)
        return await admission.qualify_qq_event(
            bot,
            make_group_at(
                content=content,
                message_id=message_id,
                group_openid=current.group_openid,
                member_openid=current.member_openid,
            ),
        )

    def track(self, coro: Awaitable[Any]) -> asyncio.Task[Any]:
        """登记自有任务，窗口退出时保证收束。"""
        task = asyncio.ensure_future(coro)
        self._tasks.append(task)
        return task

    def runtime_collectors(self) -> tuple[Any, ...]:
        return reply_evidence_module().get_runtime_collectors()


def _resolvers(
    groups: Mapping[tuple[str, str], int],
    members: Mapping[str, int],
) -> tuple[
    Callable[[str, str], Awaitable[int | None]],
    Callable[[str, str, str], Awaitable[int | None]],
]:
    """两份显式注入的准入读取：群映射与已确认成员身份。"""

    async def resolve_group(app_id: str, group_openid: str) -> int | None:
        return groups.get((app_id, group_openid))

    async def resolve_member(
        app_id: str,
        group_openid: str,
        member_openid: str,
    ) -> int | None:
        del app_id, group_openid
        return members.get(member_openid)

    return resolve_group, resolve_member


async def start_workflow_window(
    monkeypatch: pytest.MonkeyPatch,
    *,
    clock: FrozenClock,
    factory: Callable[[], AsyncSession] | None = None,
    manager: Any = None,
    groups: Mapping[tuple[str, str], int] | None = None,
    members: Mapping[str, int] | None = None,
    ban_checker: Callable[[int, str], Awaitable[bool]] | None = None,
    legacy_loader: Callable[[str], Awaitable[str | None]] | None = None,
    collectors: Sequence[Any] | None = None,
    official_bot_qq: str = OFFICIAL_BOT_QQ,
    install_global: bool = False,
    app_ids: Sequence[str] | None = None,
    policy: Mapping[str, object] | None = None,
    prepare: bool = True,
    collect_claims: bool = False,
) -> WorkflowWindow:
    """在真实准入运行时之上启动一份真实 ``QQBindingWorkflow``。

    ``groups`` 只登记已映射的 ``(app_id, group_openid) -> group_id``，
    ``members`` 提供已确认的 ``member_openid -> member_qq``。未登记的组合保持
    “未映射群”，因此首次 ``/bind`` 仍会走真实初始认领。默认按登记到的应用
    各建一台真实取证收集器。
    """
    if prepare:
        storage = AdmissionStorageFake(
            stored_policy(1, dict(policy or {"mode": "blacklist", "group_ids": []}))
        )
        await prepare_control_plane(monkeypatch, storage)
    freeze_qq_now(monkeypatch, clock)

    module = require_workflow_contract()
    reply_evidence = reply_evidence_module()
    groups = groups or {}
    members = members or {}
    resolve_group, resolve_member = _resolvers(groups, members)

    if collectors is None:
        resolved_app_ids = (
            tuple(app_ids)
            if app_ids is not None
            else tuple(sorted({app_id for app_id, _ in groups}))
        )
        collectors = tuple(
            reply_evidence.ReplyEvidenceCollector(
                app_id=app_id,
                official_bot_qq=official_bot_qq,
                message_fetcher=empty_fetcher,
                clock=clock,
            )
            for app_id in resolved_app_ids
        )

    claims: list[Any] = []
    workflow = module.QQBindingWorkflow(
        collectors=tuple(collectors),
        group_resolver=resolve_group,
        member_resolver=resolve_member,
        ban_checker=ban_checker or never_banned,
        clock=clock,
        session_factory=factory or unused_session_factory,
        manager=manager,
        legacy_loader=legacy_loader,
    )
    if collect_claims:
        # 必须在 start() 之前包装：权限适配器绑定的是那一份可调用对象。
        original_claim = workflow.claim_initial_bind

        async def counted_claim(request: Any) -> Any:
            claims.append(request)
            return await original_claim(request)

        workflow.claim_initial_bind = counted_claim  # type: ignore[method-assign]
    await workflow.start()
    if install_global:
        module.set_qq_binding_workflow(workflow)
    return WorkflowWindow(
        workflow=workflow,
        collectors=tuple(collectors),
        clock=clock,
        module=module,
        _groups=groups,
        claims=claims,
        _install_global=install_global,
    )


async def close_workflow_window(window: WorkflowWindow | None) -> None:
    """有界收束一份已启动的工作流窗口；``None`` 与重复调用都是 no-op。"""
    if window is None or window.closed:
        return
    window.closed = True
    for task in window._tasks:
        if not task.done():
            task.cancel()
            with suppress(BaseException):
                await task
    if window._install_global:
        window.module.set_qq_binding_workflow(None)
    await window.workflow.close()
    reply_evidence_module().set_runtime_collectors(())


@asynccontextmanager
async def open_workflow_window(
    monkeypatch: pytest.MonkeyPatch,
    **kwargs: Any,
) -> AsyncIterator[WorkflowWindow]:
    """``start_workflow_window`` 的上下文管理器形式（退出即收束）。"""
    window = await start_workflow_window(monkeypatch, **kwargs)
    try:
        yield window
    finally:
        await close_workflow_window(window)


class _FlowRegistry:
    """按用例登记真实工作流窗口，并在 teardown 有界收束。

    PG 用例在 ``async for`` 里逐库建窗口；``flows.start(...)`` 返回真实
    ``WorkflowWindow``，测试只持有公开入口。
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._monkeypatch = monkeypatch
        self._windows: list[WorkflowWindow] = []
        self._prepared = False

    async def start(
        self,
        *,
        current: Any,
        clock: FrozenClock,
        factory: Callable[[], AsyncSession] | None = None,
        manager: Any = None,
        groups: Mapping[tuple[str, str], int] | None = None,
        members: Mapping[str, int] | None = None,
        ban_checker: Callable[[int, str], Awaitable[bool]] | None = None,
        legacy_loader: Callable[[str], Awaitable[str | None]] | None = None,
        mapped: bool = True,
        app_ids: Sequence[str] | None = None,
        collect_claims: bool = False,
    ) -> WorkflowWindow:
        if not self._prepared:
            await prepare_control_plane(
                self._monkeypatch,
                AdmissionStorageFake(
                    stored_policy(1, {"mode": "blacklist", "group_ids": []})
                ),
            )
            self._prepared = True
        resolved_groups = (
            dict(groups)
            if groups is not None
            else ({(current.app_id, current.group_openid): current.group_id} if mapped else {})
        )
        resolved_members = (
            dict(members)
            if members is not None
            else {current.member_openid: current.member_qq}
        )
        window = await start_workflow_window(
            self._monkeypatch,
            clock=clock,
            factory=factory,
            manager=manager,
            groups=resolved_groups,
            members=resolved_members,
            ban_checker=ban_checker,
            legacy_loader=legacy_loader,
            app_ids=app_ids or (current.app_id,),
            prepare=False,
            collect_claims=collect_claims,
        )
        self._windows.append(window)
        return window

    async def close(self) -> None:
        for window in reversed(self._windows):
            await close_workflow_window(window)
        self._windows.clear()


__all__ = [
    "REPLY_EVIDENCE_MODULE",
    "WORKFLOW_CONTRACT",
    "WORKFLOW_MODULE",
    "WorkflowWindow",
    "_FlowRegistry",
    "close_workflow_window",
    "counting_claims",
    "empty_fetcher",
    "never_banned",
    "open_workflow_window",
    "reply_evidence_module",
    "require_workflow_contract",
    "start_workflow_window",
    "unused_session_factory",
]
