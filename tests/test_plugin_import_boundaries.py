"""ADR-0006 / ADR-0020 静态与导入边界：知识库与帮助插件。

两个插件都必须遵守同一组边界：

- 不探测 ``sys.modules`` 来判断运行期框架是否存在（运行模式只能由公开
  构造注入决定，ADR-0020）；
- 不深导入配置管理插件的内部子模块（ADR-0006），尤其是
  ``komari_bot.plugins.config_manager.storage``；
- 引擎模块（``engine.py``）保持零 NoneBot 依赖，运行期依赖由插件入口或
  显式独立工厂注入；
- 插件包入口在干净 Python 进程（未执行 ``nonebot.init()``）里被导入时不得
  触发 ``require()`` / ``get_driver()`` / 启动钩子注册。
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

PLUGINS_ROOT = Path(__file__).resolve().parents[1] / "komari_bot" / "plugins"
PLUGIN_PACKAGES = ("komari_help", "komari_knowledge")
PROJECT_ROOT = PLUGINS_ROOT.parents[1]
FRAMEWORK_IMPORT_PREFIX = "nonebot"
CONFIG_MANAGER_PACKAGE = "komari_bot.plugins.config_manager"

CLEAN_IMPORT_CODE = """
import nonebot

from komari_bot.plugins.komari_knowledge.engine import (
    KnowledgeEngine,
    create_standalone_knowledge_engine,
)
from komari_bot.plugins.komari_help.engine import (
    HelpEngine,
    create_standalone_help_engine,
)

assert callable(KnowledgeEngine)
assert callable(create_standalone_knowledge_engine)
assert callable(HelpEngine)
assert callable(create_standalone_help_engine)

# 导入过程绝不能初始化 NoneBot Driver（否则就是隐式框架依赖）。
try:
    nonebot.get_driver()
except ValueError:
    pass
else:
    raise AssertionError("clean import must not initialize a NoneBot driver")

print("clean-import-ok")
"""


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


def test_engine_modules_import_in_a_clean_process() -> None:
    """零 ``nonebot.init()`` 的干净子进程里两个引擎模块必须能直接导入。

    这条用例固定 ADR-0020 的独立非 NoneBot 运行契约：导入
    ``komari_knowledge.engine`` / ``komari_help.engine`` 会先执行插件包
    ``__init__``，包入口不得因此调用 ``require()`` 或 ``get_driver()``。
    """
    completed = subprocess.run(
        [sys.executable, "-c", CLEAN_IMPORT_CODE],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "clean-import-ok"
