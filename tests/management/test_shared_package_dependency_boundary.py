"""TSK-256 共享管理基础包依赖方向验收（ADR-0005 / ADR-0006）。

``komari_bot/management`` 是按边界选桶的共享管理 API 基础包：它只依赖
``komari_bot`` 内无插件语义的共享件，不得反向加载任何 ``komari_bot.plugins``
业务插件。TSK-256 物理删除仅剩维护公告一个调用方的群目标准入中转模块后，
该边界恢复单向；本文件把这条不变式固化为可执行守卫，避免后续再以「字符串
反向懒导入」的形式悄悄复活插件依赖。
"""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest

MANAGEMENT_PACKAGE_DIR = (
    Path(__file__).resolve().parents[2] / "komari_bot" / "management"
)


def test_shared_management_package_sources_do_not_load_business_plugins() -> None:
    """共享管理包源码不出现任何业务插件依赖（含字符串反向懒导入）。"""
    sources = sorted(MANAGEMENT_PACKAGE_DIR.rglob("*.py"))
    assert sources, "共享管理包内未找到源码文件"

    offenders = [
        f"{path.relative_to(MANAGEMENT_PACKAGE_DIR)}:{line_number}: {line.strip()}"
        for path in sources
        for line_number, line in enumerate(
            path.read_text(encoding="utf-8").splitlines(),
            start=1,
        )
        if "komari_bot.plugins" in line or "komari_bot/plugins" in line
    ]
    assert offenders == [], "共享管理包不得反向依赖业务插件"


def test_shared_management_admission_relay_module_is_deleted() -> None:
    """仅剩单一调用方的群目标准入中转模块已物理删除，无法再被导入。"""
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("komari_bot.management.admission_gate")
