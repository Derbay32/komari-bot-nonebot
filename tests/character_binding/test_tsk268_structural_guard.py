"""TSK-268 结构守卫：只剩一个 QQ 绑定工作流模块与一套会话状态。

只做静态结构断言，不启动任何服务、数据库或 NoneBot driver。
"""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest

PACKAGE_NAME = "komari_bot.plugins.character_binding"
REPO_ROOT = Path(__file__).resolve().parents[2]
PACKAGE_PATH = REPO_ROOT / "komari_bot" / "plugins" / "character_binding"
#: TSK-268 物理删除的两个模块：零转发桩、零兼容别名。
REMOVED_MODULES = ("qq_coordinator.py", "wizard.py")
#: 退役符号：任何生产或测试代码都不得再出现。名称由片段拼出，使本守卫自身
#: 不会被整仓字面 grep 命中（与 TSK-263 的遗留注册前缀守卫同一做法）。
RETIRED_SYMBOLS = (
    "Binding" + "CoordinatorPort",
    "QQBinding" + "Coordinator",
    "Binding" + "Wizard",
    "Fake" + "Coordinator",
)
_SEARCH_ROOTS = ("komari_bot", "tests")


def _grep_retired_symbols() -> list[str]:
    hits: list[str] = []
    for root_name in _SEARCH_ROOTS:
        for path in sorted((REPO_ROOT / root_name).rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            relative = path.relative_to(REPO_ROOT)
            hits.extend(
                f"{relative}: {symbol}"
                for symbol in RETIRED_SYMBOLS
                if symbol in text
            )
    return hits


def test_split_modules_are_physically_deleted() -> None:
    surviving = [name for name in REMOVED_MODULES if (PACKAGE_PATH / name).exists()]
    assert surviving == [], f"必须物理删除：{surviving}"


def test_no_retired_symbol_remains_in_production_or_tests() -> None:
    hits = _grep_retired_symbols()
    assert hits == [], "退役符号仍有引用：" + ", ".join(hits)


def test_single_workflow_module_exposes_the_public_contract() -> None:
    module = importlib.import_module(f"{PACKAGE_NAME}.qq_workflow")
    for name in (
        "QQBindingWorkflow",
        "WizardReply",
        "WizardButton",
        "WizardScope",
        "WizardSessionView",
        "bind_command_text",
        "get_qq_binding_workflow",
        "set_qq_binding_workflow",
    ):
        assert hasattr(module, name), f"单一工作流模块缺少公共契约：{name}"
    assert len(set(module.__all__)) == len(module.__all__), "__all__ 不得重复"


def test_package_surface_exports_the_workflow_not_the_split_classes() -> None:
    from tests.character_binding.reply_evidence_support import (
        _real_character_binding_package,
    )

    with _real_character_binding_package() as package:
        exported = tuple(getattr(package, "__all__", ()))
        assert "QQBindingWorkflow" in exported
        assert "get_qq_binding_workflow" in exported
        available = set(dir(package))
        for retired in RETIRED_SYMBOLS:
            assert retired not in available, f"包面不得再暴露 {retired}"


def test_qq_commands_stays_thin_over_the_single_workflow() -> None:
    """薄命令模块只允许从工作流导入一条回复/解析/单例接缝。"""
    module = importlib.import_module(f"{PACKAGE_NAME}.qq_commands")
    assert module.__file__ is not None
    source = Path(module.__file__).read_text(encoding="utf-8")
    assert "from .qq_workflow import" in source
    for forbidden in ("qq_coordinator", ".wizard", RETIRED_SYMBOLS[0]):
        assert forbidden not in source, f"qq_commands 仍引用 {forbidden}"


@pytest.mark.parametrize("attribute", ["_sessions", "_by_code", "_records", "_claims"])
def test_workflow_owns_every_session_table(attribute: str) -> None:
    module = importlib.import_module(f"{PACKAGE_NAME}.qq_workflow")
    workflow = module.QQBindingWorkflow(
        collectors=(),
        group_resolver=_never_group,
        clock=_clock,
        ban_checker=_never_banned,
    )
    assert hasattr(workflow, attribute), f"工作流必须统一持有 {attribute}"
    # 单一代次与单一活性位：不存在第二套并列计数器。
    assert hasattr(workflow, "_generation")
    assert hasattr(workflow, "_active")


async def _never_group(_app_id: str, _group_openid: str) -> None:
    return None


async def _never_banned(_member_qq: int, _scope: str) -> bool:
    return False


def _clock() -> object:
    from datetime import UTC, datetime

    return datetime(2026, 9, 8, 12, 0, tzinfo=UTC)
