"""TSK-270 导出面与导入边界静态守卫（ADR-0006）。

俄罗斯轮盘的顶层包面只暴露四个外部消费符号：
``GroupRef`` / ``PostgresRouletteStorage`` / ``get_roulette_observation`` /
``register_roulette_management_api``。其余内部符号一律从定义它们的子模块
引用。本文件直接 ``ast.parse`` 生产与测试源码并读取真实包面，不启动
NoneBot driver、数据库或 QQ 适配器，因此重构后仍然有效。
"""

from __future__ import annotations

import ast
import importlib
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from types import ModuleType

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PACKAGE = "komari_bot.plugins.komari_roulette"
PLUGIN_PACKAGE_PREFIX = "komari_bot.plugins."
ROULETTE_DIR = PROJECT_ROOT / "komari_bot" / "plugins" / "komari_roulette"
PRODUCTION_DIR = PROJECT_ROOT / "komari_bot"

#: 顶层包面对外唯一允许的四个符号（ADR-0006 顶层暴露面）。
EXTERNAL_SURFACE = frozenset(
    {
        "GroupRef",
        "PostgresRouletteStorage",
        "get_roulette_observation",
        "register_roulette_management_api",
    }
)

#: TSK-270 从顶层导出面移除的 40 个内部符号。逐项列出，任何一项回流都会
#: 立即失败。
RETIRED_EXPORTS = frozenset(
    {
        "Action",
        "ActionResult",
        "AggregateCorruptError",
        "CanonicalCommand",
        "ChamberKind",
        "CommandReceipt",
        "CommandRequest",
        "CommitOutcomeUnknownError",
        "EffectCheckRejectedError",
        "EliminationRecord",
        "ExpiryAdvance",
        "FulfillmentClaim",
        "FulfillmentConflictError",
        "FulfillmentState",
        "GameSnapshot",
        "GameState",
        "IdempotencyKeyConflictError",
        "ItemType",
        "LeaderboardEntry",
        "LeaderboardInspection",
        "Observation",
        "PlayerRef",
        "ReplyGameView",
        "ReplyPlayer",
        "ReplyProjection",
        "ReplyProjectionContext",
        "ResultPlayer",
        "RevisionConflictError",
        "RouletteCommandService",
        "RouletteResult",
        "StateConflictError",
        "StateTransition",
        "StorageUnavailableError",
        "TerminalProjection",
        "TerminalProjectionRejectedError",
        "apply_action",
        "game_state_from_snapshot",
        "game_state_to_snapshot",
        "initial_state",
        "transition_from_action_result",
    }
)

#: TSK-261 / TSK-267 物理删除的模块：零转发桩、零兼容别名。
REMOVED_MODULES = (
    "reasons.py",
    "observability.py",
    "qq/handler.py",
    "qq/delivery.py",
)

#: ADR-0006 唯一豁免：管理插件按受管资源配置声明 import 各插件的
#: ``config_schema.py``。只允许这一个插件名 + 这一个子模块。
CONFIG_SCHEMA_EXEMPTION = ("komari_management", "config_schema")

#: 顶层符号普查覆盖的仓库根（生产、脚本、工具、测试）。
CENSUS_ROOTS = ("komari_bot", "scripts", "tools", "tests")


# ---------------------------------------------------------------------------
# AST 辅助：导入目标提取与边界判定
# ---------------------------------------------------------------------------


class ImportTarget:
    """一条 ``import`` / ``from ... import`` 事实。"""

    __slots__ = ("filename", "lineno", "module", "names", "relative")

    def __init__(
        self,
        *,
        filename: str,
        lineno: int,
        module: str,
        names: tuple[str, ...],
        relative: bool,
    ) -> None:
        self.filename = filename
        self.lineno = lineno
        self.module = module
        self.names = names
        self.relative = relative

    def __repr__(self) -> str:
        joined = ", ".join(self.names)
        return f"{self.filename}:{self.lineno}: from {self.module} import {joined}"


def _import_targets(source: str, filename: str) -> list[ImportTarget]:
    """提取源码中全部导入事实（相对导入保留，供调用方按需过滤）。"""

    tree = ast.parse(source, filename=filename)
    targets: list[ImportTarget] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            targets.append(
                ImportTarget(
                    filename=filename,
                    lineno=node.lineno,
                    module=node.module or "",
                    names=tuple(alias.name for alias in node.names),
                    relative=bool(node.level),
                )
            )
        elif isinstance(node, ast.Import):
            targets.extend(
                ImportTarget(
                    filename=filename,
                    lineno=node.lineno,
                    module=alias.name,
                    names=(),
                    relative=False,
                )
                for alias in node.names
            )
    return targets


def _python_files(directory: Path) -> list[Path]:
    return sorted(path for path in directory.rglob("*.py") if path.is_file())


def _module_path_of(path: Path) -> str:
    """把仓库内 ``.py`` 路径映射为点分模块名。"""

    parts = list(path.relative_to(PROJECT_ROOT).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _is_roulette_deep_module(module_name: str) -> bool:
    """``komari_bot.plugins.komari_roulette.<子模块>`` 判定。"""

    return module_name.startswith(f"{PACKAGE}.")


def _is_cross_plugin_deep_module(module_name: str, *, own_plugin: str) -> bool:
    """是否为指向**其他插件**内部子模块的导入目标（ADR-0006 违规）。"""

    if not module_name.startswith(PLUGIN_PACKAGE_PREFIX):
        return False
    remainder = module_name[len(PLUGIN_PACKAGE_PREFIX) :]
    if "." not in remainder:
        # ``komari_bot.plugins.<plugin>`` 是顶层暴露面。
        return False
    plugin_name = remainder.split(".", 1)[0]
    return plugin_name != own_plugin


def _is_management_config_schema_exemption(module_name: str, importer: str) -> bool:
    """ADR-0006 唯一豁免：管理插件 import 各插件的 ``config_schema.py``。"""

    plugin, submodule = CONFIG_SCHEMA_EXEMPTION
    if module_name != f"{PACKAGE}.{submodule}":
        return False
    management_root = f"{PLUGIN_PACKAGE_PREFIX}{plugin}"
    return importer == management_root or importer.startswith(f"{management_root}.")


def _deep_roulette_imports(
    source: str,
    filename: str,
    *,
    importer_module: str = "",
) -> list[str]:
    """返回指向轮盘插件内部子模块的导入描述（ADR-0006 违规候选）。"""

    violations: list[str] = []
    for target in _import_targets(source, filename):
        if target.relative or not _is_roulette_deep_module(target.module):
            continue
        if _is_management_config_schema_exemption(target.module, importer_module):
            continue
        violations.append(repr(target))
    return violations


def _retired_top_level_imports(source: str, filename: str) -> list[str]:
    """返回从轮盘顶层包面导入已移除符号的描述。"""

    violations: list[str] = []
    for target in _import_targets(source, filename):
        if target.relative:
            continue
        # ``from komari_bot.plugins import komari_roulette`` 是模块别名导入，
        # 不引入具体符号，由属性访问守卫单独检查。
        if target.module != PACKAGE:
            continue
        violations.extend(
            f"{filename}:{target.lineno}: {name}"
            for name in target.names
            if name in RETIRED_EXPORTS
        )
    return violations


def _roulette_attribute_reads(tree: ast.AST, alias: str) -> set[str]:
    """返回 ``alias.<attr>`` 形式的属性读取。"""

    return {
        node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == alias
    }


def _qq_lane_imports(source: str, filename: str) -> list[str]:
    """返回运行时模块中对 ``qq`` 子包的导入描述。"""

    offenders: list[str] = []
    for target in _import_targets(source, filename):
        segments = [part for part in target.module.split(".") if part]
        if "qq" in segments or "qq" in target.names:
            offenders.append(repr(target))
    return offenders


# ---------------------------------------------------------------------------
# 1. 顶层包面：恰好四个外部符号，40 个内部符号不再存在
# ---------------------------------------------------------------------------


def _roulette_package() -> ModuleType:
    return importlib.import_module(PACKAGE)


def test_package_all_is_exactly_the_four_external_symbols() -> None:
    package = _roulette_package()
    exported = tuple(getattr(package, "__all__", ()))

    assert len(exported) == len(set(exported)), "__all__ 不得重复"
    assert set(exported) == EXTERNAL_SURFACE
    assert len(exported) == 4


def test_package_namespace_hides_the_retired_internal_symbols() -> None:
    package = _roulette_package()
    leaked = sorted(name for name in RETIRED_EXPORTS if hasattr(package, name))

    assert leaked == [], f"顶层包面仍残留内部符号: {leaked}"


def test_package_keeps_the_plugin_entry_contract() -> None:
    """``require()``、副作用导入与 ``__plugin_meta__`` 不属于导出面但要保留。"""

    package = _roulette_package()
    meta = getattr(package, "__plugin_meta__", None)

    assert meta is not None
    assert str(getattr(meta, "usage", "") or "")
    # 副作用模块必须仍被导入：lifecycle 注册 driver 钩子，qq 注册群 @ matcher。
    assert "lifecycle" in package.__dict__
    assert "qq" in package.__dict__
    # 生产 seam ``komari_management/api_runtime.py`` 在调用时读取该模块属性。
    assert callable(getattr(package, "get_roulette_observation", None))


# ---------------------------------------------------------------------------
# 2. 插件外部：零深导入，顶层导入只允许四个外部符号
# ---------------------------------------------------------------------------


def test_no_production_module_deep_imports_the_roulette_submodules() -> None:
    violations: list[str] = []
    for path in _python_files(PRODUCTION_DIR):
        if path.is_relative_to(ROULETTE_DIR):
            continue
        violations.extend(
            _deep_roulette_imports(
                path.read_text(encoding="utf-8"),
                str(path.relative_to(PROJECT_ROOT)),
                importer_module=_module_path_of(path),
            )
        )

    assert violations == [], f"生产代码深导入轮盘内部子模块: {violations}"


def test_no_repository_module_imports_a_retired_symbol_from_the_top_level() -> None:
    violations: list[str] = []
    own_file = Path(__file__).resolve()
    for root_name in CENSUS_ROOTS:
        for path in _python_files(PROJECT_ROOT / root_name):
            if path.resolve() == own_file:
                continue
            violations.extend(
                _retired_top_level_imports(
                    path.read_text(encoding="utf-8"),
                    str(path.relative_to(PROJECT_ROOT)),
                )
            )

    assert violations == [], f"仍从顶层导入已移除符号: {violations}"


def test_production_consumers_only_touch_the_four_external_symbols() -> None:
    """``komari_management`` 通过模块别名消费轮盘，属性读取必须在导出面内。"""

    observed: set[str] = set()
    for path in _python_files(PRODUCTION_DIR):
        if path.is_relative_to(ROULETTE_DIR):
            continue
        tree = ast.parse(
            path.read_text(encoding="utf-8"),
            filename=str(path.relative_to(PROJECT_ROOT)),
        )
        aliases: set[str] = set()
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom) or node.level:
                continue
            if node.module == "komari_bot.plugins":
                aliases.update(
                    alias.asname or alias.name
                    for alias in node.names
                    if alias.name == "komari_roulette"
                )
            elif node.module == PACKAGE:
                observed.update(alias.name for alias in node.names)
        for alias in aliases:
            observed.update(_roulette_attribute_reads(tree, alias))

    surplus = sorted(observed - EXTERNAL_SURFACE)
    assert surplus == [], f"生产消费方读取了导出面之外的属性: {surplus}"
    # 四个符号必须真的被消费，否则本守卫会因空集而空转。
    assert observed == EXTERNAL_SURFACE


# ---------------------------------------------------------------------------
# 3. 插件内部：零跨插件深导入
# ---------------------------------------------------------------------------


def test_roulette_plugin_has_no_cross_plugin_deep_imports() -> None:
    violations: list[str] = []
    for path in _python_files(ROULETTE_DIR):
        for target in _import_targets(
            path.read_text(encoding="utf-8"),
            str(path.relative_to(PROJECT_ROOT)),
        ):
            if target.relative:
                continue
            if _is_cross_plugin_deep_module(
                target.module, own_plugin="komari_roulette"
            ):
                violations.append(repr(target))

    assert violations == [], f"轮盘深导入其他插件内部子模块: {violations}"


def test_runtime_owner_never_imports_the_qq_lane() -> None:
    """运行时所有者不得依赖 QQ 入口 / 投递通道（TSK-261 / TSK-267 分层）。"""

    runtime_path = ROULETTE_DIR / "runtime.py"
    offenders = _qq_lane_imports(
        runtime_path.read_text(encoding="utf-8"),
        str(runtime_path.relative_to(PROJECT_ROOT)),
    )

    assert offenders == [], f"runtime.py 依赖了 QQ 通道: {offenders}"


# ---------------------------------------------------------------------------
# 4. 已删除模块不再存在
# ---------------------------------------------------------------------------


def test_legacy_modules_are_physically_deleted() -> None:
    survivors = [name for name in REMOVED_MODULES if (ROULETTE_DIR / name).exists()]

    assert survivors == [], f"必须物理删除: {survivors}"


# ---------------------------------------------------------------------------
# 5. 守卫自检：helper 仍能识别违规、也不误伤合规写法
# ---------------------------------------------------------------------------


def test_scanner_detects_deep_and_retired_imports() -> None:
    bad = (
        "from komari_bot.plugins.komari_roulette.command_service "
        "import RouletteCommandService\n"
        "from komari_bot.plugins.komari_roulette import CanonicalCommand\n"
        "import komari_bot.plugins.komari_roulette.storage\n"
    )

    deep = _deep_roulette_imports(bad, "synthetic.py")
    retired = _retired_top_level_imports(bad, "synthetic.py")

    assert len(deep) == 2, deep
    assert len(retired) == 1, retired


def test_scanner_accepts_the_exported_surface_and_relative_imports() -> None:
    good = (
        "from komari_bot.plugins import komari_roulette as roulette_plugin\n"
        "from komari_bot.plugins.komari_roulette import GroupRef\n"
        "from komari_bot.plugins.komari_roulette import (\n"
        "    PostgresRouletteStorage,\n"
        "    get_roulette_observation,\n"
        "    register_roulette_management_api,\n"
        ")\n"
        "from .qq.renderer import render_reply\n"
        "from ..command_service import RouletteCommandService\n"
    )

    assert _deep_roulette_imports(good, "synthetic.py") == []
    assert _retired_top_level_imports(good, "synthetic.py") == []


def test_scanner_scopes_the_config_schema_exemption_to_management() -> None:
    """ADR-0006 唯一豁免只对管理插件生效，其他消费方仍失败关闭。"""

    source = (
        "from komari_bot.plugins.komari_roulette.config_schema "
        "import DynamicConfigSchema\n"
    )

    assert (
        _deep_roulette_imports(
            source,
            "komari_bot/plugins/komari_management/api_runtime.py",
            importer_module="komari_bot.plugins.komari_management.api_runtime",
        )
        == []
    )
    assert (
        len(
            _deep_roulette_imports(
                source,
                "komari_bot/plugins/sr/plugin.py",
                importer_module="komari_bot.plugins.sr.plugin",
            )
        )
        == 1
    )


def test_scanner_detects_cross_plugin_deep_imports() -> None:
    bad = (
        "from komari_bot.plugins.character_binding.transaction import "
        "BindingTransaction\n"
        "from komari_bot.plugins.group_admission.qq import QQAuthorityAdapter\n"
    )
    good = (
        "from komari_bot.plugins import character_binding, group_admission\n"
        "from komari_bot.plugins.character_binding import BindingTransaction\n"
        "from komari_bot.plugins.group_admission import AdmissionIntent\n"
        "from komari_bot.db.group_transaction_locks import lock_group_scope\n"
    )

    def scan(source: str) -> list[str]:
        return [
            repr(target)
            for target in _import_targets(source, "synthetic.py")
            if not target.relative
            and _is_cross_plugin_deep_module(
                target.module, own_plugin="komari_roulette"
            )
        ]

    assert len(scan(bad)) == 2
    assert scan(good) == []


def test_scanner_detects_qq_lane_imports_and_retired_attributes() -> None:
    bad = (
        "from . import qq\n"
        "from .qq.renderer import render_reply\n"
        "from .qq.adapter import RouletteQQAdapter\n"
    )
    good = "from .command_service import RouletteCommandService\n"

    assert len(_qq_lane_imports(bad, "runtime.py")) == 3
    assert _qq_lane_imports(good, "runtime.py") == []

    tree = ast.parse(
        "roulette_plugin.register_roulette_management_api(app)\n"
        "roulette_plugin.CanonicalCommand\n"
    )

    assert _roulette_attribute_reads(tree, "roulette_plugin") == {
        "register_roulette_management_api",
        "CanonicalCommand",
    }
