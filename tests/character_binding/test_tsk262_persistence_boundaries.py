"""TSK-262：角色名绑定持久化边界与旧数据库模块退役验收。

结构断言只证明依赖方向与残留引用：``transaction``/``domain`` 绝不依赖
``manager``，``manager`` 仅在模块顶层导入 ``transaction``，旧 ``database``
模块与它的全部符号在 ``komari_bot/``、``tests/`` 内零残留。

行为断言只覆盖 ADR-0003 的故障关闭语义：快照未就绪时旧全局候选名只读查询
必须报错，绝不返回真实值。
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from komari_bot.plugins.character_binding.manager import (
    BindingPersistenceError,
    CharacterBindingManager,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from sqlalchemy.ext.asyncio import AsyncSession

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PLUGIN_DIR = PROJECT_ROOT / "komari_bot" / "plugins" / "character_binding"
PACKAGE_NAME = "komari_bot.plugins.character_binding"
SCAN_ROOTS = (PROJECT_ROOT / "komari_bot", PROJECT_ROOT / "tests")

#: 已退役的模块路径与符号。名称由片段拼接，避免本测试自身的扫描命中自己。
LEGACY_MODULE_PATH = "character_binding" + ".database"
LEGACY_SYMBOLS = ("CharacterBinding" + "DB", "DatabaseBinding" + "ConflictError")
LEGACY_NEEDLES = (*LEGACY_SYMBOLS, LEGACY_MODULE_PATH)


def _python_files(root: Path) -> list[Path]:
    return sorted(path for path in root.rglob("*.py") if path.is_file())


def _legacy_hits(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8")
    return [needle for needle in LEGACY_NEEDLES if needle in text]


def _imported_modules(node: ast.AST) -> list[str]:
    """收集 ``node`` 子树引用的模块路径（相对导入保留点号前缀）。"""
    modules: list[str] = []
    for child in ast.walk(node):
        if isinstance(child, ast.Import):
            modules.extend(alias.name for alias in child.names)
        elif isinstance(child, ast.ImportFrom):
            modules.append(("." * child.level) + (child.module or ""))
    return modules


def _imports_sibling(modules: Iterable[str], sibling: str) -> bool:
    """``modules`` 是否引用了同包内的 ``sibling`` 模块。"""
    targets = {sibling, f".{sibling}"}
    return any(
        module in targets or module.endswith(f".{sibling}") for module in modules
    )


def _module_level_imports(tree: ast.Module) -> list[str]:
    return [
        module
        for node in tree.body
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for module in _imported_modules(node)
    ]


def _nested_imports(tree: ast.Module) -> list[str]:
    """收集函数体内的全部 import（模块顶层的公开导入形态之外）。"""
    functions = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    return [module for node in functions for module in _imported_modules(node)]


def _parse(module_name: str) -> ast.Module:
    return ast.parse((PLUGIN_DIR / f"{module_name}.py").read_text(encoding="utf-8"))


def test_legacy_database_module_is_physically_deleted() -> None:
    """旧数据库访问模块必须整文件消失，不留转发桩或包目录。"""
    assert not (PLUGIN_DIR / "database.py").exists()
    assert not (PLUGIN_DIR / "database").exists()


def test_repository_keeps_zero_legacy_database_references() -> None:
    """全仓（生产代码与测试）不得再引用退役模块或它的符号。"""
    offenders = {
        str(path.relative_to(PROJECT_ROOT)): hits
        for root in SCAN_ROOTS
        for path in _python_files(root)
        if (hits := _legacy_hits(path))
    }
    assert offenders == {}


def test_plugin_package_no_longer_opens_private_sessions() -> None:
    """插件的私有会话打开函数不得回归；规范打开函数是 ``new_session``。"""
    offenders = [
        path.name
        for path in _python_files(PLUGIN_DIR)
        if "_open_" + "session" in path.read_text(encoding="utf-8")
    ]
    assert offenders == []


@pytest.mark.parametrize("module_name", ["domain", "transaction"])
def test_persistence_modules_never_import_manager(module_name: str) -> None:
    """持久化侧单向依赖：``domain``/``transaction`` 不得反向导入管理器。"""
    tree = _parse(module_name)
    assert not _imports_sibling(_imported_modules(tree), "manager")


def test_manager_imports_transaction_only_at_module_level() -> None:
    """管理器只在模块顶层导入 ``transaction``，方法内不再懒导入绕环。"""
    tree = _parse("manager")
    assert _imports_sibling(_module_level_imports(tree), "transaction")
    assert not _imports_sibling(_nested_imports(tree), "transaction")


def test_domain_owns_the_single_shared_error_identity() -> None:
    """管理器、事务与其他消费者必须共享同一批领域错误与值对象身份。"""
    from komari_bot.plugins.character_binding import domain, manager, transaction

    assert manager.BindingConflictError is domain.BindingConflictError
    assert transaction.BindingConflictError is domain.BindingConflictError
    assert manager.BindingPersistenceError is domain.BindingPersistenceError
    assert transaction.BindingPersistenceError is domain.BindingPersistenceError
    assert manager.GroupBindingRecord is domain.GroupBindingRecord
    assert transaction.GroupBindingRecord is domain.GroupBindingRecord


def test_real_package_reload_keeps_table_and_domain_modules() -> None:
    """真实包重载对表元数据与领域类型保持模块对象，避免身份分裂。"""
    from tests.character_binding import reply_evidence_support

    preserved = reply_evidence_support._PRESERVE_REAL_PACKAGE_MODULES
    package = reply_evidence_support.PACKAGE_NAME
    assert f"{package}.orm_models" in preserved
    assert f"{package}.domain" in preserved
    assert [name for name in preserved if name.endswith(".database")] == []


async def test_legacy_candidate_read_fails_closed_before_snapshot_is_ready() -> None:
    """未就绪的快照必须让旧全局候选名只读查询报错，而不是返回真实值。"""
    manager = CharacterBindingManager()
    assert manager.is_ready is False
    with pytest.raises(BindingPersistenceError):
        await manager.get_legacy_character_name("42")


async def test_failed_initialize_keeps_reads_closed() -> None:
    """启动初始化失败后仍保持未就绪，旧全局候选名查询继续故障关闭。"""

    def _unavailable_session() -> AsyncSession:
        raise RuntimeError("binding storage unavailable")  # noqa: TRY003

    manager = CharacterBindingManager(session_factory=_unavailable_session)
    await manager.initialize()
    assert manager.is_ready is False
    with pytest.raises(BindingPersistenceError):
        await manager.get_legacy_character_name("42")
