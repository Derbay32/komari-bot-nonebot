"""komari_debug 跨插件导入边界静态守卫（TSK-265 / ADR-0006）。

调试插件只允许经其他插件的顶层暴露面引用符号：不得 import 任何
``komari_bot.plugins.<其他插件>.<内部子模块>``，也不得自行构造配置管理器
（配置读取/写入统一走各插件顶层入口）。本文件直接 ``ast.parse`` 生产源码，
在重构后仍然有效，不依赖运行时 import 顺序。
"""

from __future__ import annotations

import ast
from pathlib import Path

PLUGIN_PACKAGE = "komari_bot.plugins"
DEBUG_PACKAGE = f"{PLUGIN_PACKAGE}.komari_debug"
PLUGIN_ROOT = Path(__file__).resolve().parents[2]
DEBUG_DIR = PLUGIN_ROOT / "komari_bot" / "plugins" / "komari_debug"
FORBIDDEN_FACTORY = "get_config_manager"


def _modules_under(directory: Path) -> list[Path]:
    return sorted(path for path in directory.rglob("*.py") if path.is_file())


def _is_cross_plugin_deep_import(module_name: str) -> bool:
    """判断是否为指向其他插件内部子模块的导入目标。"""
    if not module_name.startswith(f"{PLUGIN_PACKAGE}."):
        return False
    # 自身插件内部子模块属于同一插件，不受 ADR-0006 约束。
    if module_name == DEBUG_PACKAGE or module_name.startswith(f"{DEBUG_PACKAGE}."):
        return False
    remainder = module_name[len(f"{PLUGIN_PACKAGE}.") :]
    # ``komari_bot.plugins.<plugin>`` 是顶层暴露面；再加一层就是内部子模块。
    return "." in remainder


def _deep_import_violations(source: str, filename: str) -> list[str]:
    """返回该源码中全部跨插件深导入行号描述。"""
    tree = ast.parse(source, filename=filename)
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level:
                # 相对导入只会落在本插件包内。
                continue
            module_name = node.module or ""
            if _is_cross_plugin_deep_import(module_name):
                violations.append(f"{filename}:{node.lineno}: from {module_name}")
        elif isinstance(node, ast.Import):
            violations.extend(
                f"{filename}:{node.lineno}: import {alias.name}"
                for alias in node.names
                if _is_cross_plugin_deep_import(alias.name)
            )
    return violations


def _config_manager_violations(source: str, filename: str) -> list[str]:
    """返回该源码中自行构造配置管理器的行号描述。"""
    tree = ast.parse(source, filename=filename)
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            imported = {alias.name for alias in node.names}
            if FORBIDDEN_FACTORY in imported:
                violations.append(f"{filename}:{node.lineno}: imports {FORBIDDEN_FACTORY}")
        elif isinstance(node, ast.Call):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
            if name == FORBIDDEN_FACTORY:
                violations.append(f"{filename}:{node.lineno}: calls {FORBIDDEN_FACTORY}")
    return violations


def test_debug_plugin_has_no_cross_plugin_deep_imports() -> None:
    sources = _modules_under(DEBUG_DIR)
    assert sources, "komari_debug 目录必须存在可扫描的源码"

    violations: list[str] = []
    for path in sources:
        violations.extend(
            _deep_import_violations(path.read_text(encoding="utf-8"), str(path))
        )
    assert violations == []


def test_debug_plugin_builds_no_config_manager() -> None:
    violations: list[str] = []
    for path in _modules_under(DEBUG_DIR):
        violations.extend(
            _config_manager_violations(path.read_text(encoding="utf-8"), str(path))
        )
    assert violations == []


def test_debug_plugin_only_imports_declared_top_level_surfaces() -> None:
    """跨插件 import 只允许出现已核实的顶层暴露面符号。"""
    allowed = {
        ("komari_bot.plugins.character_binding", "get_binding_manager"),
        ("komari_bot.plugins.group_history_summary", "CapabilityNotSupportedError"),
        ("komari_bot.plugins.group_history_summary", "HistoryIncompleteError"),
        ("komari_bot.plugins.group_history_summary", "SummaryBusyError"),
        ("komari_bot.plugins.group_history_summary", "SummaryGenerationError"),
        ("komari_bot.plugins.group_history_summary", "SummaryServiceUnavailableError"),
        ("komari_bot.plugins.group_history_summary", "SummaryTaskConfigError"),
        ("komari_bot.plugins.group_history_summary", "execute_group_summary"),
        ("komari_bot.plugins.komari_chat", "generate_debug_reply"),
        ("komari_bot.plugins.komari_context", "set_error_notify_enabled"),
        ("komari_bot.plugins.user_data", "get_user_favorability"),
        ("komari_bot.plugins.user_data", "set_user_favorability"),
    }
    observed: set[tuple[str, str]] = set()
    for path in _modules_under(DEBUG_DIR):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and not node.level:
                module_name = node.module or ""
                if not module_name.startswith(f"{PLUGIN_PACKAGE}."):
                    continue
                if module_name == DEBUG_PACKAGE:
                    continue
                for alias in node.names:
                    observed.add((module_name, alias.name))
    assert observed == allowed


def test_scanner_detects_deep_import_and_factory() -> None:
    """守卫本身有效：合成的违规源码必须被识别。"""
    bad = (
        "from komari_bot.plugins.komari_chat.services.image_downloader "
        "import extract_image_sources\n"
        "from komari_bot.plugins.group_history_summary.execution_service "
        "import execute_group_summary\n"
        "from komari_bot.plugins.config_manager import get_config_manager\n"
        "_mgr = get_config_manager('komari_context', object)\n"
    )
    deep = _deep_import_violations(bad, "synthetic.py")
    factory = _config_manager_violations(bad, "synthetic.py")
    assert len(deep) == 2
    assert len(factory) == 2


def test_scanner_accepts_top_level_and_self_imports() -> None:
    good = (
        "from komari_bot.plugins import komari_context as context_plugin\n"
        "from komari_bot.plugins.komari_chat import generate_debug_reply\n"
        "from komari_bot.plugins.komari_debug.reporting import send_group_text\n"
        "from . import reporting\n"
    )
    assert _deep_import_violations(good, "synthetic.py") == []
    assert _config_manager_violations(good, "synthetic.py") == []
