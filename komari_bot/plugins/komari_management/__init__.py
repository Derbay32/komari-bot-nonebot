"""Komari Management 统一管理接口插件。

本包入口只承担薄框架职责（ADR-0017 / TSK-269）：

1. 读取纯 dotenv 启动配置并声明插件元数据；
2. 在 ASGI lifespan 开始前登记管理面 CORS 中间件（Starlette 在
   ``lifespan.startup`` 时构建中间件栈，启动钩子内调用 ``add_middleware`` 会抛
   ``RuntimeError``）；
3. 在 ``driver.on_startup`` 中挂载完整管理面（导入本包不产生路由挂载副作用，
   也不加载任何下游业务插件），随后按 ``api_registered`` 创建绑定修复服务；
4. 在 ``driver.on_shutdown`` 中对称关闭。

路由与受管资源清单、运行期装配入口都位于 :mod:`.api_runtime`，测试可直接导入
并对任意 FastAPI 应用执行完整挂载。
"""

from __future__ import annotations

from nonebot import get_driver, get_plugin_config, logger
from nonebot.plugin import PluginMetadata, require

from komari_bot.config.prompt_storage import close_prompt_storage_if_created

from .announcement_repository import close_announcement_dispatch_repository
from .api_runtime import (
    prepare_management_cors_for_driver,
    register_management_api_for_driver,
)
from .binding_repair_lifecycle import (
    start_binding_repair_service,
    stop_binding_repair_service,
)
from .config_schema import ManagementConfig

require("config_manager")

config = get_plugin_config(ManagementConfig)

__plugin_meta__ = PluginMetadata(
    name="komari_management",
    description="统一挂载 Komari 本地管理 API，并复用 FastAPI 官方 Swagger/OpenAPI 文档",
    usage="自动运行，无需命令",
    config=ManagementConfig,
)


class PluginState:
    """插件运行时状态。"""

    def __init__(self) -> None:
        self.api_registered = False


driver = get_driver()
state = PluginState()

# 只登记 CORS：不挂载路由、不加载业务插件、不产生日志（TSK-269）。
prepare_management_cors_for_driver(driver=driver, config=config)


@driver.on_startup
async def _mount_management_api() -> None:
    """启动期挂载统一管理 API（声明式清单驱动，幂等）。"""
    state.api_registered = register_management_api_for_driver(
        driver=driver,
        config=config,
        logger=logger,
    )


@driver.on_startup
async def _start_binding_repair_service() -> None:
    """管理装配创建绑定修复服务（仅在管理 API 已注册时）。"""
    if not state.api_registered:
        return
    start_binding_repair_service()


@driver.on_shutdown
async def _stop_binding_repair_service() -> None:
    """管理装配关闭绑定修复服务（与创建对称，仅当曾注册 API）。"""
    if not state.api_registered:
        return
    await stop_binding_repair_service()


@driver.on_shutdown
async def _close_management_resources() -> None:
    """关闭管理插件持有的 Prompt 与公告账本资源。"""
    close_prompt_storage_if_created()
    await close_announcement_dispatch_repository()
