"""ADR-0006 / ADR-0020 静态导入边界：知识库与帮助插件。

两个插件都必须遵守同一组边界：

- 不探测 ``sys.modules`` 来判断运行期框架是否存在（运行模式只能由公开
  构造注入决定，ADR-0020）；
- 不深导入配置管理插件的内部子模块（ADR-0006），尤其是
  ``komari_bot.plugins.config_manager.storage``；
- 引擎模块（``engine.py``）保持零 NoneBot 依赖，运行期依赖由插件入口或
  显式独立工厂注入。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

PLUGINS_ROOT = Path(__file__).resolve().parents[1] / "komari_bot" / "plugins"
PLUGIN_PACKAGES = ("komari_help", "komari_knowledge")
FRAMEWORK_IMPORT_PREFIX = "nonebot"
CONFIG_MANAGER_PACKAGE = "komari_bot.plugins.config_manager"


def _module_paths(package: str) -> list[Path]:
    return sorted((PLUGINS_ROOT / package).glob("*.py"))


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def _imported_modules(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            names.add(node.module)
    return names


def _probes_sys_modules(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Attribute)
        and node.attr == "modules"
        and isinstance(node.value, ast.Name)
        and node.value.id == "sys"
        for node in ast.walk(tree)
    )


@pytest.mark.parametrize("package", PLUGIN_PACKAGES)
def test_plugin_never_probes_sys_modules(package: str) -> None:
    for path in _module_paths(package):
        assert _probes_sys_modules(_parse(path)) is False, path.name


@pytest.mark.parametrize("package", PLUGIN_PACKAGES)
def test_plugin_never_deep_imports_config_manager(package: str) -> None:
    deep_prefix = f"{CONFIG_MANAGER_PACKAGE}."
    for path in _module_paths(package):
        deep_imports = {
            name
            for name in _imported_modules(_parse(path))
            if name.startswith(deep_prefix)
        }
        assert deep_imports == set(), path.name


@pytest.mark.parametrize("package", PLUGIN_PACKAGES)
def test_engine_module_stays_free_of_framework_and_config_manager(package: str) -> None:
    engine_path = PLUGINS_ROOT / package / "engine.py"
    imported = _imported_modules(_parse(engine_path))

    assert not any(
        name == FRAMEWORK_IMPORT_PREFIX
        or name.startswith(f"{FRAMEWORK_IMPORT_PREFIX}.")
        for name in imported
    ), sorted(imported)
    assert not any(
        name == CONFIG_MANAGER_PACKAGE or name.startswith(f"{CONFIG_MANAGER_PACKAGE}.")
        for name in imported
    ), sorted(imported)
