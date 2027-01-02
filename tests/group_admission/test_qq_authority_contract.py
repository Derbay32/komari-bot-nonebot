"""TSK-263 QQ 权限适配器原子接缝与反向依赖验收。

QQ 业务侧的全部外部权限（群解析、首次绑定认领、已验证会话、封禁检查）由
**一个** 冻结适配器对象承载，经 ``install_qq_authority`` 原子发布、
``clear_qq_authority`` 原子撤销。本模块守护三件事：

1. 冷启动与卸载后故障关闭（``qualify_qq_event`` 返回 ``None``、
   ``recheck_qq_effect`` 拒绝），安装不接受 ``None``，替换是原子的；
2. 单次效果复查只做一次异步权限读取（不含跨插件往返二次复查），两个
   ``*_is_current`` 是同步纯新鲜度谓词；
3. ADR-0012 单向依赖：``group_admission`` 永不 import 消费方插件，仓库内
   不残留旧四钩子注册符号。
"""

from __future__ import annotations

import ast
import asyncio
import dataclasses
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeAliasType, get_args, get_type_hints

import pytest

from tests.group_admission.management_support import prepare_control_plane
from tests.group_admission.qq_admission_support import (
    APP_ID,
    GROUP_ID,
    GROUP_OPENID,
    MEMBER_OPENID,
    MEMBER_QQ,
    QQ_MESSAGE_ID,
    QQProbeBot,
    make_group_at,
    require_qq_contract,
)
from tests.group_admission.runtime_support import AdmissionStorageFake, stored_policy

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.group_admission_acceptance

PROJECT_ROOT = Path(__file__).resolve().parents[2]
GROUP_ADMISSION_DIR = PROJECT_ROOT / "komari_bot" / "plugins" / "group_admission"

#: 消费方插件模块名分段：group_admission 反向 import 即破坏 ADR-0012。
FORBIDDEN_CONSUMERS = ("character_binding", "user_ban", "komari_roulette")

#: 旧的四钩子注册符号前缀；本票之后仓库内必须零命中。刻意分片拼接，使本
#: 守护文件自身不产生同名符号的 grep 假阳性。
LEGACY_REGISTRATION_PREFIX = "register" + "_qq_"

#: ``docker/bot.py`` 另有一个无关的 OneBot 适配器注册函数（名字前缀相同），
#: 因此普查只覆盖 ``komari_bot`` / ``tests`` 两个根。
CENSUS_ROOTS = ("komari_bot", "tests")


def _business_token(package: Any) -> Any:
    return package.QQAdmissionToken(
        scope="business",
        app_id=APP_ID,
        group_openid=GROUP_OPENID,
        member_openid=MEMBER_OPENID,
        qq_message_id=QQ_MESSAGE_ID,
        group_id=GROUP_ID,
        member_qq=MEMBER_QQ,
        effective_policy_revision=1,
        connection_generation=0,
        claim=None,
        verified_session=None,
    )


def _verified_session(package: Any) -> Any:
    return package.QQVerifiedBindingSession(
        session_code="tsk263-verified",
        app_id=APP_ID,
        group_openid=GROUP_OPENID,
        member_openid=MEMBER_OPENID,
        qq_message_id="qq-original-tsk263",
        group_id=GROUP_ID,
        member_qq=MEMBER_QQ,
        connection_generation=0,
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )


def _challenge_token(package: Any) -> Any:
    claim = package.QQBindClaim(
        session_code="tsk263-challenge",
        app_id=APP_ID,
        group_openid=GROUP_OPENID,
        member_openid=MEMBER_OPENID,
        qq_message_id=QQ_MESSAGE_ID,
        connection_generation=0,
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
        is_new=True,
    )
    return package.QQAdmissionToken(
        scope="binding_challenge",
        app_id=APP_ID,
        group_openid=GROUP_OPENID,
        member_openid=MEMBER_OPENID,
        qq_message_id=QQ_MESSAGE_ID,
        group_id=None,
        member_qq=None,
        effective_policy_revision=1,
        connection_generation=0,
        claim=claim,
        verified_session=None,
    )


class _RecordingAuthority:
    """One whole authority surface that counts every read it serves."""

    def __init__(
        self,
        *,
        group_id: int | None = GROUP_ID,
        session: Any = None,
        banned: bool = False,
        claim_current: bool = True,
        session_current: bool = True,
    ) -> None:
        self.group_id = group_id
        self.session = session
        self.banned = banned
        self.claim_current = claim_current
        self.session_current = session_current
        self.calls: dict[str, int] = {}

    def _record(self, name: str) -> None:
        self.calls[name] = self.calls.get(name, 0) + 1

    async def resolve_group(self, _app_id: str, _group_openid: str) -> int | None:
        self._record("resolve_group")
        return self.group_id

    async def claim_initial_bind(self, _request: Any) -> Any:
        self._record("claim_initial_bind")
        return None

    async def resolve_binding_session(
        self,
        _app_id: str,
        _group_openid: str,
        _member_openid: str,
    ) -> Any:
        self._record("resolve_binding_session")
        return self.session

    async def is_command_banned(self, _member_qq: int, _scope: str) -> bool:
        self._record("is_command_banned")
        return self.banned

    def claim_is_current(self, _token: Any) -> bool:
        self._record("claim_is_current")
        return self.claim_current

    def binding_session_is_current(self, _session: Any) -> bool:
        self._record("binding_session_is_current")
        return self.session_current

    def adapter(self, package: Any) -> Any:
        return package.QQAuthorityAdapter(
            resolve_group=self.resolve_group,
            claim_initial_bind=self.claim_initial_bind,
            resolve_binding_session=self.resolve_binding_session,
            is_command_banned=self.is_command_banned,
            claim_is_current=self.claim_is_current,
            binding_session_is_current=self.binding_session_is_current,
        )


@pytest.fixture
def _cold_authority() -> Iterator[None]:
    """Start and finish every case with no QQ authority installed."""
    package = require_qq_contract("clear_qq_authority")
    package.clear_qq_authority()
    try:
        yield
    finally:
        package.clear_qq_authority()


@pytest.mark.asyncio
async def test_uninstalled_authority_fails_closed(
    _cold_authority: None,
) -> None:
    """冷启动与卸载后：事件资格为 None，效果复查一律拒绝。"""
    package = require_qq_contract(
        "QQAuthorityAdapter",
        "install_qq_authority",
        "clear_qq_authority",
        "qualify_qq_event",
        "recheck_qq_effect",
    )

    assert await package.qualify_qq_event(QQProbeBot(APP_ID), make_group_at()) is None
    decision = await package.recheck_qq_effect(
        _business_token(package),
        effect="business",
    )

    assert decision.allowed is False
    assert decision.effect == "business"


def test_clear_is_idempotent_and_install_refuses_none(_cold_authority: None) -> None:
    """``None`` 不是卸载入口：撤销只有无参幂等的 ``clear_qq_authority``。"""
    package = require_qq_contract(
        "QQAuthorityAdapter",
        "install_qq_authority",
        "clear_qq_authority",
    )

    package.clear_qq_authority()
    package.clear_qq_authority()
    with pytest.raises(TypeError):
        package.install_qq_authority(None)


def test_authority_adapter_is_a_frozen_atomic_value_object() -> None:
    """一次安装携带完整权限面：冻结、slots、关键字构造。"""
    package = require_qq_contract("QQAuthorityAdapter")
    adapter_type = package.QQAuthorityAdapter
    params = adapter_type.__dataclass_params__

    assert isinstance(adapter_type, type)
    assert dataclasses.is_dataclass(adapter_type)
    assert params.frozen is True
    assert params.kw_only is True
    assert "__slots__" in vars(adapter_type)


def test_freshness_predicates_are_declared_synchronous() -> None:
    """两个新鲜度谓词是同步纯谓词：返回值必须是 ``bool``，不得是 awaitable。"""
    package = require_qq_contract("QQAuthorityAdapter")
    hints = get_type_hints(package.QQAuthorityAdapter)

    for name in ("claim_is_current", "binding_session_is_current"):
        hint = hints[name]
        if isinstance(hint, TypeAliasType):
            # PEP 695 ``type`` alias：契约声明在 alias 的值上。
            hint = hint.__value__
        returned = get_args(hint)[-1]
        assert returned is bool, (
            f"{name} 必须是同步纯新鲜度谓词（-> bool），实际声明 {returned!r}"
        )


@pytest.mark.asyncio
async def test_install_replaces_the_whole_authority_atomically(
    monkeypatch: pytest.MonkeyPatch,
    _cold_authority: None,
) -> None:
    """一次安装整体替换前一份权限面，下一次读取只看见新的一份。"""
    storage = AdmissionStorageFake(
        stored_policy(1, {"mode": "blacklist", "group_ids": []})
    )
    await prepare_control_plane(monkeypatch, storage)
    package = require_qq_contract(
        "QQAuthorityAdapter",
        "install_qq_authority",
        "qualify_qq_event",
    )
    bot = QQProbeBot(APP_ID)
    event = make_group_at(content="/轮盘 开枪")
    first = _RecordingAuthority(group_id=GROUP_ID)
    second = _RecordingAuthority(group_id=GROUP_ID + 1)

    package.install_qq_authority(first.adapter(package))
    first_token = await package.qualify_qq_event(bot, event)
    package.install_qq_authority(second.adapter(package))
    second_token = await package.qualify_qq_event(bot, event)

    assert first_token is not None
    assert first_token.group_id == GROUP_ID
    assert second_token is not None
    assert second_token.group_id == GROUP_ID + 1
    assert first.calls["resolve_group"] == second.calls["resolve_group"] == 1


@pytest.mark.asyncio
async def test_install_swaps_atomically_during_an_inflight_recheck(
    monkeypatch: pytest.MonkeyPatch,
    _cold_authority: None,
) -> None:
    """在途复查用启动时的同一份权限面走完，绝不半途读取新一份。"""
    storage = AdmissionStorageFake(
        stored_policy(1, {"mode": "blacklist", "group_ids": []})
    )
    await prepare_control_plane(monkeypatch, storage)
    package = require_qq_contract(
        "QQAuthorityAdapter",
        "install_qq_authority",
        "recheck_qq_effect",
    )
    started = asyncio.Event()
    release = asyncio.Event()

    class _BlockingAuthority(_RecordingAuthority):
        async def resolve_group(self, _app_id: str, _group_openid: str) -> int | None:
            self._record("resolve_group")
            started.set()
            await release.wait()
            return GROUP_ID

    token = _business_token(package)
    blocking = _BlockingAuthority()
    replacement = _RecordingAuthority()
    package.install_qq_authority(blocking.adapter(package))
    task: asyncio.Task[Any] | None = None
    try:
        task = asyncio.create_task(
            package.recheck_qq_effect(token, effect="business")
        )
        await asyncio.wait_for(started.wait(), timeout=1)
        package.install_qq_authority(replacement.adapter(package))
        release.set()
        decision = await asyncio.wait_for(task, timeout=1)
    finally:
        release.set()
        if task is not None and not task.done():
            task.cancel()

    assert decision.allowed is True
    assert blocking.calls == {"resolve_group": 1, "is_command_banned": 1}
    assert replacement.calls == {}

    next_decision = await package.recheck_qq_effect(token, effect="business")

    assert next_decision.allowed is True
    assert replacement.calls.get("resolve_group") == 1


@pytest.mark.asyncio
async def test_binding_recheck_reads_each_async_authority_once(
    monkeypatch: pytest.MonkeyPatch,
    _cold_authority: None,
) -> None:
    """binding 单次复查：会话一次、群一次、封禁一次，新鲜度同步复核。"""
    storage = AdmissionStorageFake(
        stored_policy(1, {"mode": "blacklist", "group_ids": []})
    )
    await prepare_control_plane(monkeypatch, storage)
    package = require_qq_contract(
        "QQAuthorityAdapter",
        "install_qq_authority",
        "QQVerifiedBindingSession",
        "recheck_qq_effect",
    )
    token = package.QQAdmissionToken(
        scope="binding",
        app_id=APP_ID,
        group_openid=GROUP_OPENID,
        member_openid=MEMBER_OPENID,
        qq_message_id=QQ_MESSAGE_ID,
        group_id=GROUP_ID,
        member_qq=MEMBER_QQ,
        effective_policy_revision=1,
        connection_generation=0,
        claim=None,
        verified_session=_verified_session(package),
    )
    authority = _RecordingAuthority(session=token.verified_session)
    package.install_qq_authority(authority.adapter(package))

    decision = await package.recheck_qq_effect(token, effect="binding")

    assert decision.allowed is True
    assert decision.effect == "binding"
    assert authority.calls == {
        "resolve_binding_session": 1,
        "resolve_group": 1,
        "is_command_banned": 1,
        "binding_session_is_current": 1,
    }


@pytest.mark.asyncio
async def test_binding_challenge_recheck_resolves_group_once(
    monkeypatch: pytest.MonkeyPatch,
    _cold_authority: None,
) -> None:
    """challenge 单次复查：群只解析一次，新鲜度谓词前后各一次（同步）。"""
    storage = AdmissionStorageFake(
        stored_policy(1, {"mode": "blacklist", "group_ids": []})
    )
    await prepare_control_plane(monkeypatch, storage)
    package = require_qq_contract(
        "QQAuthorityAdapter",
        "install_qq_authority",
        "QQBindClaim",
        "recheck_qq_effect",
    )
    token = _challenge_token(package)
    authority = _RecordingAuthority()
    package.install_qq_authority(authority.adapter(package))

    decision = await package.recheck_qq_effect(token, effect="binding_challenge")

    assert decision.allowed is True
    assert decision.effect == "binding_challenge"
    assert authority.calls == {"claim_is_current": 2, "resolve_group": 1}


def _module_segments(path: Path) -> Iterator[tuple[int, str]]:
    """Yield every imported/dynamically imported module name with its line."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom):
            if node.module and node.level == 0:
                yield node.lineno, node.module
        elif isinstance(node, ast.Call):
            for argument in node.args:
                if isinstance(argument, ast.Constant) and isinstance(
                    argument.value, str
                ):
                    yield node.lineno, argument.value


def test_group_admission_never_imports_a_consumer_plugin() -> None:
    """ADR-0012：准入门永不反向依赖角色名绑定、封禁或轮盘插件。"""
    offenders: list[str] = []

    for path in sorted(GROUP_ADMISSION_DIR.glob("*.py")):
        for lineno, module_name in _module_segments(path):
            segments = module_name.split(".")
            offenders.extend(
                f"{path.name}:{lineno}:{module_name}"
                for consumer in FORBIDDEN_CONSUMERS
                if consumer in segments
            )

    assert offenders == [], f"group_admission 反向依赖了消费方插件: {offenders}"


def test_no_legacy_qq_registration_symbol_remains() -> None:
    """四钩子注册符号已物理删除（replace-don't-layer，不留别名）。"""
    offenders: list[str] = []
    own_file = Path(__file__).resolve()

    for root in CENSUS_ROOTS:
        for path in sorted((PROJECT_ROOT / root).rglob("*.py")):
            if path.resolve() == own_file:
                continue
            for lineno, line in enumerate(
                path.read_text(encoding="utf-8").splitlines(),
                start=1,
            ):
                if LEGACY_REGISTRATION_PREFIX in line:
                    offenders.append(
                        f"{path.relative_to(PROJECT_ROOT)}:{lineno}:{line.strip()}"
                    )

    assert offenders == [], f"仍有旧 QQ 注册符号残留: {offenders}"
