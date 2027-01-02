"""komari_custom 启动守卫测试（守卫改为 SQLALCHEMY_DATABASE_URL 预检）。"""

from __future__ import annotations

import importlib
import sys
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import nonebot.plugin
import pytest
from nonebot.adapters.onebot.v11 import Bot

if TYPE_CHECKING:
    from nonebug import App

PACKAGE_NAME = "komari_bot.plugins.komari_custom"


@pytest.fixture
def custom_module(app: App, monkeypatch: pytest.MonkeyPatch) -> Any:
    del app
    original_require = nonebot.plugin.require

    def _require(plugin_name: str) -> object:
        if plugin_name == "nonebot_plugin_apscheduler":
            return SimpleNamespace()
        if plugin_name == "komari_knowledge":
            return SimpleNamespace()
        return original_require(plugin_name)

    monkeypatch.setattr(nonebot.plugin, "require", _require)

    shim = sys.modules.pop(PACKAGE_NAME, None)
    module = importlib.import_module(PACKAGE_NAME)
    if shim is not None:
        monkeypatch.setitem(sys.modules, PACKAGE_NAME, shim)

    async def _dummy_config() -> SimpleNamespace:
        return SimpleNamespace(knowledge_proposals_enabled=True)

    monkeypatch.setattr(module.config_manager, "get_async", _dummy_config)
    return module


@pytest.mark.asyncio
async def test_unconfigured_database_url_skips_repository_probe(
    custom_module: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    check_called = False

    async def _check_connection() -> None:
        nonlocal check_called
        check_called = True

    monkeypatch.setattr(custom_module, "is_orm_database_url_configured", lambda: False)
    monkeypatch.setattr(custom_module.repository, "check_connection", _check_connection)

    await custom_module.on_startup()

    assert check_called is False


@pytest.mark.asyncio
async def test_configured_database_url_probes_connection_and_cleans_up(
    custom_module: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called: list[str] = []

    async def _check_connection() -> None:
        called.append("check_connection")

    async def _cleanup_expired() -> int:
        called.append("cleanup_expired")
        return 0

    monkeypatch.setattr(custom_module, "is_orm_database_url_configured", lambda: True)
    monkeypatch.setattr(custom_module.repository, "check_connection", _check_connection)
    monkeypatch.setattr(custom_module.repository, "cleanup_expired", _cleanup_expired)

    await custom_module.on_startup()

    assert called == ["check_connection", "cleanup_expired"]


class _RecordingBot(Bot):
    """OneBot V11 Bot 替身：恢复选取只读 ``self_id`` 与适配器类型。

    只绕过 ``BaseBot.__init__`` 的适配器绑定，不建立任何真实连接。
    """

    def __init__(self, self_id: str) -> None:
        self.self_id = self_id


@pytest.mark.asyncio
async def test_scheduled_recovery_skips_without_online_bot(
    custom_module: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []

    async def _recover(bot: object) -> int:
        seen.append(str(bot))
        return 0

    monkeypatch.setattr(custom_module, "get_bots", dict)
    monkeypatch.setattr(
        custom_module.proposal_workflow,
        "recover_pending_approvals",
        _recover,
    )

    await custom_module._run_scheduled_approval_recovery()

    assert seen == []


@pytest.mark.asyncio
async def test_scheduled_recovery_uses_deterministic_bot(
    custom_module: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []

    async def _recover(bot: object) -> int:
        seen.append(str(getattr(bot, "self_id", "")))
        return 2

    monkeypatch.setattr(
        custom_module,
        "get_bots",
        lambda: {
            "2000": _RecordingBot("2000"),
            "1000": _RecordingBot("1000"),
        },
    )
    monkeypatch.setattr(
        custom_module.proposal_workflow,
        "recover_pending_approvals",
        _recover,
    )

    await custom_module._run_scheduled_approval_recovery()

    assert seen == ["1000"]


@pytest.mark.asyncio
async def test_scheduled_recovery_swallows_recovery_failure(
    custom_module: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _recover(_bot: object) -> int:
        msg = "数据库不可用"
        raise RuntimeError(msg)

    monkeypatch.setattr(
        custom_module,
        "get_bots",
        lambda: {"1000": _RecordingBot("1000")},
    )
    monkeypatch.setattr(
        custom_module.proposal_workflow,
        "recover_pending_approvals",
        _recover,
    )

    await custom_module._run_scheduled_approval_recovery()


@pytest.mark.asyncio
async def test_scheduled_recovery_ignores_non_onebot_bots(
    custom_module: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``get_bots()`` 混入官 Bot 时只能选 OneBot V11 Bot。"""
    seen: list[str] = []

    async def _recover(bot: object) -> int:
        seen.append(str(getattr(bot, "self_id", "")))
        return 0

    monkeypatch.setattr(
        custom_module,
        "get_bots",
        lambda: {
            "qqbot-1": SimpleNamespace(self_id="qqbot-1"),
            "2000": _RecordingBot("2000"),
        },
    )
    monkeypatch.setattr(
        custom_module.proposal_workflow,
        "recover_pending_approvals",
        _recover,
    )

    await custom_module._run_scheduled_approval_recovery()

    assert seen == ["2000"]


@pytest.mark.asyncio
async def test_scheduled_recovery_skips_when_only_non_onebot_bots(
    custom_module: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """只有官 Bot 在线时不做恢复（本插件全部调用 OneBot V11 API）。"""
    seen: list[str] = []

    async def _recover(bot: object) -> int:
        seen.append(str(bot))
        return 0

    monkeypatch.setattr(
        custom_module,
        "get_bots",
        lambda: {"qqbot-1": SimpleNamespace(self_id="qqbot-1")},
    )
    monkeypatch.setattr(
        custom_module.proposal_workflow,
        "recover_pending_approvals",
        _recover,
    )

    await custom_module._run_scheduled_approval_recovery()

    assert seen == []
