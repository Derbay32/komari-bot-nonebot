"""TSK-112：user_data error_code 类属性异常类型验收测试。

验收点：未初始化的 ``UserDataDB`` 经 ``_require_ready``（直接调用或任一
公共入口）抛出 ``UserDataUnavailableError``，消息逐字为
「UserDataDB 连接池未初始化」，兼容 ``RuntimeError``，实例
``error_code == "service_unavailable"``。

import 方式：conftest 以 shim 覆盖 ``komari_bot.plugins.user_data`` 包名，
按既有测试约定（tests/user_data/test_plugin.py）经
``komari_bot.plugins.user_data.__init__`` 加载真实插件入口，再以模块属性
访问断言，避免 from-import 在导入期掩盖缺失。
"""

from __future__ import annotations

import sys
from importlib import import_module
from typing import TYPE_CHECKING, Any, cast

import pytest

from komari_bot.plugins.user_data.config_schema import DynamicConfigSchema
from komari_bot.plugins.user_data.database import UserDataDB

if TYPE_CHECKING:
    from nonebug import App

_UNINITIALIZED_MESSAGE = "UserDataDB 连接池未初始化"


@pytest.fixture
def user_data_module(app: App) -> Any:
    """加载真实 user_data 插件入口（只读异常类型与 __all__）。"""
    del app
    module_name = "komari_bot.plugins.user_data.__init__"
    sys.modules.pop(module_name, None)
    module = import_module(module_name)
    module_any = cast("Any", module)
    # 测试只读异常类型；重置生命周期状态，避免与其他 user_data 测试互相干扰。
    module_any._db = None
    module_any._db_init_lock = None
    module_any._db_init_lock_loop = None
    module_any._lifecycle_state = "new"
    return module_any


def _build_uninitialized_db() -> UserDataDB:
    """最小依赖构造未初始化的 UserDataDB（不触碰任何数据库连接）。"""
    return UserDataDB(DynamicConfigSchema(initial_favorability=0))


def test_require_ready_raises_user_data_unavailable_error(
    user_data_module: Any,
) -> None:
    """验收点 2：直接调用 _require_ready，抛出具名异常，消息逐字、error_code 正确。"""
    db = _build_uninitialized_db()

    with pytest.raises(user_data_module.UserDataUnavailableError) as excinfo:
        db._require_ready()

    exc = excinfo.value
    error_code = getattr(exc, "error_code", None)
    assert str(exc) == _UNINITIALIZED_MESSAGE
    assert isinstance(exc, RuntimeError)
    assert error_code == "service_unavailable"


@pytest.mark.asyncio
async def test_uninitialized_entry_point_raises_user_data_unavailable_error(
    user_data_module: Any,
) -> None:
    """验收点 2：公共入口（get_user_count）在未初始化时抛出同一具名异常。"""
    db = _build_uninitialized_db()

    with pytest.raises(user_data_module.UserDataUnavailableError) as excinfo:
        await db.get_user_count()

    exc = excinfo.value
    error_code = getattr(exc, "error_code", None)
    assert str(exc) == _UNINITIALIZED_MESSAGE
    assert isinstance(exc, RuntimeError)
    assert error_code == "service_unavailable"
