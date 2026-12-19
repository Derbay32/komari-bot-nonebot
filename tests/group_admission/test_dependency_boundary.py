"""TSK-246：group_admission 消费方硬依赖声明验收（NoneBot 装载器 runtime seam）。

消费插件生产入口装载期必须调用 ``require("group_admission")``；装载副作用
（matcher / preprocessor / driver 生命周期钩子）由 ``registry_isolation_context``
唯一真源在 context 退出时精确恢复。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from tests.group_admission.registry_isolation_support import (
    registry_isolation_context,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.group_admission_acceptance

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PLUGINS_DIR = PROJECT_ROOT / "komari_bot" / "plugins"

GROUP_ADMISSION_PLUGIN = "group_admission"

#: TSK-246 明确要求补齐硬依赖声明的消费者。komari_memory 的旧群工作
#: 消费者已随 TSK-197 退役，Hindsight 调用侧不再声明 group_admission。
CONSUMER_PLUGINS = ("user_ban", "character_binding")


@pytest.fixture
def _recorded_requires(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """TSK-246 runtime seam：以 recording require 包裹 conftest 桩。

    ``nonebot_plugin_apscheduler`` 返回 ``sys.modules`` 中的 dummy 模块
    （三个插件入口都在装载期 require 它）；其余委托 conftest
    ``_fake_require``（registry 内插件返回桩、未声明抛错）。
    """
    import nonebot.plugin as np

    original = np.require
    recorded: list[str] = []

    def _recording_require(name: str) -> object:
        recorded.append(name)
        if name == "nonebot_plugin_apscheduler":
            return sys.modules["nonebot_plugin_apscheduler"]
        return original(name)

    monkeypatch.setattr(np, "require", _recording_require)
    yield recorded


def _load_plugin_entry_isolated(plugin_name: str) -> str:
    """以唯一模块名装载插件生产入口（不触碰 conftest 包 shim），返回模块名。

    ``spec_from_file_location`` 对点号模块名会把 ``__package__`` 设成完整
    模块名，导致入口内的相对 import 把已加载的强类型子模块（如
    ``config_schema``）当作新模块重新执行，触发 SQLModel 表重复定义；显式
    把 spec 标记为普通模块（``submodule_search_locations=None``），使
    ``__package__`` 与 ``__spec__.parent`` 都落在插件包名上，相对 import 复用
    ``sys.modules`` 中的真实子模块。
    """
    module_name = f"komari_bot.plugins.{plugin_name}._tsk246_entry"
    sys.modules.pop(module_name, None)
    module_path = PLUGINS_DIR / plugin_name / "__init__.py"
    spec = importlib.util.spec_from_file_location(module_name, module_path)
    if spec is None or spec.loader is None:
        msg = f"无法装载 {plugin_name} 插件入口"
        raise RuntimeError(msg)
    spec.submodule_search_locations = None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module_name


@pytest.mark.parametrize("plugin_name", CONSUMER_PLUGINS)
def test_plugin_entry_declares_group_admission_require_on_load(
    plugin_name: str,
    _recorded_requires: list[str],
) -> None:
    """NoneBot 装载器 seam：消费插件生产入口装载期必须声明
    ``require("group_admission")``。

    recording require 逐插件装载真实生产入口（spec_from_file_location 唯一
    模块名，避开 conftest 包 shim），断言装载期间记录到 group_admission
    声明；装载副作用（matcher / preprocessor / driver 生命周期钩子）由
    ``registry_isolation_context`` 唯一真源在 context 退出时精确恢复。
    """
    module_name = f"komari_bot.plugins.{plugin_name}._tsk246_entry"
    with registry_isolation_context():
        try:
            _load_plugin_entry_isolated(plugin_name)
            recorded = list(_recorded_requires)
            assert GROUP_ADMISSION_PLUGIN in recorded, (
                f"{plugin_name} 插件入口装载期未调用 "
                f'require("{GROUP_ADMISSION_PLUGIN}")，记录到: {recorded}'
            )
        finally:
            sys.modules.pop(module_name, None)
