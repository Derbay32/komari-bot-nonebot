"""Komari Management 声明式装配清单与运行期挂载入口（TSK-269）。

本模块独立于插件包导入期：导入 ``komari_management`` 只在模块体内声明插件元
数据、读取 dotenv 启动配置并登记管理面 CORS 中间件，**不挂载任何路由、不加载
任何下游业务插件**。路由挂载与受管资源配置统一由 :func:`mount_management_api`
（或驱动级门禁 :func:`register_management_api_for_driver`）在启动钩子内完成。

三条不变式只有一处实现：

1. **声明式清单** —— :data:`MANAGED_CONFIG_SPECS`（14 个受管动态配置资源）、
   :func:`build_managed_prompt_resources`（唯一 Jev 判定提示词资源）与
   :data:`MANAGEMENT_ROUTE_SPECS`（12 个路由适配器）取代十六字段组件传参袋与
   十四份重复的配置管理器构造 lambda；``komari_management`` 自身绝不进入受管
   资源清单（ADR-0017），受管资源也只在所属声明的 ``required_plugins`` 已
   ``require()`` 之后才按需构造；
2. **顶层公共入口** —— 每条路由声明只经依赖插件的顶层包取 ``register_*_api``
   （ADR-0006），不触碰其内部子模块；
3. **单一设置门禁** —— :func:`resolve_management_settings` 是唯一凭据/白名单
   解析点，缺省凭据告警只出现一次。

CORS 必须在 ASGI lifespan 开始前登记：Starlette 在 ``lifespan.startup`` 时构建
中间件栈，之后调用 ``add_middleware`` 会抛 ``RuntimeError``；因此
:func:`prepare_management_cors_for_driver` 只做这一件事，且保持完全静默。
"""

from __future__ import annotations

import importlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any, cast

from fastapi import FastAPI

from komari_bot.management.management_api import (
    ensure_management_cors,
    management_credentials_are_valid,
    normalize_origins,
    resolve_management_settings,
)
from komari_bot.management.management_mounting import mounted_management_prefixes

from .announce_api import register_announce_api
from .config_api import register_config_api
from .dsh_api import register_dsh_management_api
from .managed_resources import (
    ConfigManagerProtocol,
    ManagedConfigResource,
    ManagedPromptResource,
)
from .prompt_api import register_prompt_api

if TYPE_CHECKING:
    from komari_bot.config.typed_config import TypedConfigModel
    from komari_bot.management.management_api import ManagementTokenSource

    from .config_schema import ManagementConfig

_LOG_PREFIX = "[Komari Management]"

#: 配置管理器工厂：按资源标识与其强类型 Schema 取得管理器实例。
type ManagedConfigManagerFactory = Callable[
    [str, "type[TypedConfigModel]"], ConfigManagerProtocol
]


@dataclass(frozen=True, slots=True)
class ManagedConfigSpec:
    """一个受管动态配置资源的声明。

    Schema 以 ``module:Class`` 形式**延迟解析**：导入 ``komari_management`` 不得
    加载任何下游业务插件（TSK-269 导入期解耦）。ADR-0006 豁免管理插件 import
    各插件 ``config_schema.py``，此处只是把该 import 推迟到挂载时。
    """

    resource_id: str
    display_name: str
    schema_module: str
    schema_name: str

    @property
    def schema_cls(self) -> type[TypedConfigModel]:
        """解析本资源的强类型配置表模型。"""
        module = importlib.import_module(self.schema_module)
        return cast("type[TypedConfigModel]", getattr(module, self.schema_name))


def _config_spec(
    resource_id: str,
    display_name: str,
    schema_name: str,
) -> ManagedConfigSpec:
    """按资源标识与 Schema 类名声明一个受管配置资源。

    受管资源标识即配置表所属插件名（``komari_<plugin>_config`` 的唯一身份），
    因此 ``config_schema`` 模块路径可直接派生。
    """
    return ManagedConfigSpec(
        resource_id=resource_id,
        display_name=display_name,
        schema_module=f"komari_bot.plugins.{resource_id}.config_schema",
        schema_name=schema_name,
    )


#: 14 个受管动态配置资源（ADR-0006 豁免管理插件 import 各插件 ``config_schema.py``）。
#: ``komari_management`` 自身只读 dotenv，绝不出现在受管资源中（ADR-0017）。
MANAGED_CONFIG_SPECS: tuple[ManagedConfigSpec, ...] = (
    _config_spec("komari_context", "Komari Context", "KomariContextConfigSchema"),
    _config_spec("komari_memory", "Komari Memory", "KomariMemoryConfigSchema"),
    _config_spec("komari_chat", "Komari Chat", "KomariChatConfigSchema"),
    _config_spec("komari_knowledge", "Komari Knowledge", "DynamicConfigSchema"),
    _config_spec("komari_help", "Komari Help", "DynamicConfigSchema"),
    _config_spec("embedding_provider", "Embedding Provider", "DynamicConfigSchema"),
    _config_spec(
        "group_history_summary",
        "Group History Summary",
        "DynamicConfigSchema",
    ),
    _config_spec(
        "komari_decision",
        "Komari Decision",
        "KomariDecisionConfigSchema",
    ),
    _config_spec("komari_sentry", "Komari Sentry", "KomariSentryConfigSchema"),
    _config_spec("sr", "SR", "DynamicConfigSchema"),
    _config_spec("komari_roulette", "Komari Roulette", "DynamicConfigSchema"),
    _config_spec("user_data", "User Data", "DynamicConfigSchema"),
    _config_spec("komari_search", "Komari Search", "DynamicConfigSchema"),
    _config_spec("komari_custom", "Komari Custom", "DynamicConfigSchema"),
)


def build_managed_prompt_resources() -> tuple[ManagedPromptResource, ...]:
    """构建唯一存活的 PostgreSQL 提示词资源（ADR-0016 / ADR-0023）。

    只有 Jev 判定提示词存放在 PostgreSQL，聊天与总结提示词归 DSH，因此不存在
    可枚举的清单：展示名直接取自真正拥有该资源的插件，不做反射式注册表查找。
    """
    from komari_bot.plugins.komari_decision.prompt_schema import DISPLAY_NAME

    return (
        ManagedPromptResource(
            resource_id="komari_decision",
            display_name=DISPLAY_NAME,
        ),
    )


def _default_config_manager_factory(
    resource_id: str,
    schema_cls: type[TypedConfigModel],
) -> ConfigManagerProtocol:
    """按需解析 ``config_manager`` 顶层工厂。

    ``require("config_manager")`` 与模块属性读取都在调用时执行，因此在配置接口
    真正取用资源时替换 ``get_config_manager``（测试或运维探针）仍然生效。
    """
    from nonebot.plugin import require

    require("config_manager")
    from komari_bot.plugins import config_manager as config_manager_plugin

    return cast(
        "ConfigManagerProtocol",
        config_manager_plugin.get_config_manager(resource_id, schema_cls),
    )


def build_managed_config_resources(
    config_manager_factory: ManagedConfigManagerFactory | None = None,
) -> tuple[ManagedConfigResource, ...]:
    """由声明式清单构建 14 个受管配置资源。"""
    factory = config_manager_factory or _default_config_manager_factory
    return tuple(
        ManagedConfigResource(
            resource_id=spec.resource_id,
            display_name=spec.display_name,
            manager_getter=partial(factory, spec.resource_id, spec.schema_cls),
        )
        for spec in MANAGED_CONFIG_SPECS
    )


@dataclass(frozen=True, slots=True)
class ManagementRouteContext:
    """一次管理面挂载传给各路由适配器的只读装配上下文。

    ``config_resources`` / ``prompt_resources`` 只承载调用方显式覆盖；``None``
    表示在对应路由声明内按需构造缺省清单，从而使受管资源永远在所属声明的
    ``required_plugins`` 已 ``require()`` 之后才加载（TSK-269 导入期解耦）。
    """

    app: FastAPI
    api_token: ManagementTokenSource
    allowed_origins: tuple[str, ...]
    config: ManagementConfig
    config_resources: tuple[ManagedConfigResource, ...] | None = None
    prompt_resources: tuple[ManagedPromptResource, ...] | None = None


@dataclass(frozen=True, slots=True)
class ManagementRouteMountSpec:
    """一条管理路由适配器声明。"""

    mount_id: str
    required_plugins: tuple[str, ...]
    mount: Callable[[ManagementRouteContext], None]


def _require_plugin(plugin_name: str) -> None:
    """声明并（在必要时）加载一个依赖插件。"""
    from nonebot.plugin import require

    require(plugin_name)


def _mount_knowledge(context: ManagementRouteContext) -> None:
    from komari_bot.plugins import komari_knowledge as knowledge_plugin

    knowledge_plugin.register_knowledge_api(
        context.app,
        api_token=context.api_token,
        allowed_origins=context.allowed_origins,
        # 插件顶层 get_engine 的具体返回类型与 REST 协议在注解层面仍有既有差
        # 异（运行期鸭子类型一致）；本票不改变插件公开注解，只保留既有调用。
        engine_getter=knowledge_plugin.get_engine,  # pyright: ignore[reportArgumentType]
    )


def _mount_help(context: ManagementRouteContext) -> None:
    from komari_bot.plugins import komari_help as help_plugin

    help_plugin.register_help_api(
        context.app,
        api_token=context.api_token,
        allowed_origins=context.allowed_origins,
        # 同 knowledge：插件 get_engine 注解与 REST 协议存在既有差异。
        engine_getter=help_plugin.get_engine,  # pyright: ignore[reportArgumentType]
    )


def _mount_search(context: ManagementRouteContext) -> None:
    from komari_bot.plugins import komari_search as search_plugin

    search_plugin.register_search_api(
        context.app,
        api_token=context.api_token,
        allowed_origins=context.allowed_origins,
    )


def _mount_user_ban(context: ManagementRouteContext) -> None:
    from komari_bot.plugins import user_ban as user_ban_plugin

    user_ban_plugin.register_user_ban_api(
        context.app,
        api_token=context.api_token,
        allowed_origins=context.allowed_origins,
        service_getter=user_ban_plugin.get_service,
    )


def _mount_group_admission(context: ManagementRouteContext) -> None:
    from komari_bot.plugins import group_admission as group_admission_plugin

    group_admission_plugin.register_group_admission_api(
        context.app,
        api_token=context.api_token,
        allowed_origins=context.allowed_origins,
    )


def _mount_character_binding(context: ManagementRouteContext) -> None:
    from komari_bot.plugins import character_binding as character_binding_plugin

    character_binding_plugin.register_character_binding_repair_api(
        context.app,
        api_token=context.api_token,
        allowed_origins=context.allowed_origins,
        service_getter=character_binding_plugin.get_binding_repair_service,
    )


def _mount_roulette(context: ManagementRouteContext) -> None:
    from komari_bot.plugins import komari_roulette as roulette_plugin

    roulette_plugin.register_roulette_management_api(
        context.app,
        api_token=context.api_token,
        allowed_origins=context.allowed_origins,
        observation_getter=roulette_plugin.get_roulette_observation,
    )


def _mount_decision(context: ManagementRouteContext) -> None:
    from komari_bot.plugins import komari_decision as decision_plugin

    decision_plugin.register_decision_api(
        context.app,
        api_token=context.api_token,
        allowed_origins=context.allowed_origins,
    )


def _mount_config(context: ManagementRouteContext) -> None:
    # 缺省清单必须在 ``config`` 声明的 required_plugins 已 require() 之后才构造。
    resources = (
        tuple(context.config_resources)
        if context.config_resources is not None
        else build_managed_config_resources()
    )
    register_config_api(
        context.app,
        api_token=context.api_token,
        allowed_origins=context.allowed_origins,
        resources=resources,
    )


def _mount_prompt(context: ManagementRouteContext) -> None:
    # 缺省资源同样按需构造：Jev 提示词模块在 prompt 声明的 require() 之后才加载。
    resources = (
        tuple(context.prompt_resources)
        if context.prompt_resources is not None
        else build_managed_prompt_resources()
    )
    register_prompt_api(
        context.app,
        api_token=context.api_token,
        allowed_origins=context.allowed_origins,
        resources=resources,
    )


def _mount_dsh(context: ManagementRouteContext) -> None:
    from komari_bot.plugins import komari_agent as agent_plugin

    register_dsh_management_api(
        context.app,
        api_token=context.api_token,
        allowed_origins=context.allowed_origins,
        client_getter=agent_plugin.get_management_client,
    )


def _mount_announce(context: ManagementRouteContext) -> None:
    announce_config = context.config
    register_announce_api(
        context.app,
        api_token=context.api_token,
        allowed_origins=context.allowed_origins,
        status_page_url=announce_config.komari_management_announce_status_page_url,
        announce_max_group_count=(
            announce_config.komari_management_announce_max_group_count
        ),
        announce_send_interval_seconds=(
            announce_config.komari_management_announce_send_interval_seconds
        ),
        announce_request_cooldown_seconds=(
            announce_config.komari_management_announce_request_cooldown_seconds
        ),
    )


#: 12 个管理路由适配器，顺序即生产挂载顺序（ADR-0002 公开前缀契约）。
#: ``config`` 声明 ``komari_chat`` 与 ``prompt`` 声明 ``komari_decision`` 是受管
#: 资源的加载顺序声明：缺省资源清单必须等对应声明完成 ``require()`` 后才构造。
#: ``announce`` 直接调用群聊准入的顶层裁决入口，因此声明该依赖（ADR-0005）。
MANAGEMENT_ROUTE_SPECS: tuple[ManagementRouteMountSpec, ...] = (
    ManagementRouteMountSpec(
        mount_id="knowledge",
        required_plugins=("komari_knowledge",),
        mount=_mount_knowledge,
    ),
    ManagementRouteMountSpec(
        mount_id="help",
        required_plugins=("komari_help",),
        mount=_mount_help,
    ),
    ManagementRouteMountSpec(
        mount_id="search",
        required_plugins=("komari_search",),
        mount=_mount_search,
    ),
    ManagementRouteMountSpec(
        mount_id="user_ban",
        required_plugins=("user_ban",),
        mount=_mount_user_ban,
    ),
    ManagementRouteMountSpec(
        mount_id="group_admission",
        required_plugins=("group_admission",),
        mount=_mount_group_admission,
    ),
    ManagementRouteMountSpec(
        mount_id="character_binding",
        required_plugins=("character_binding",),
        mount=_mount_character_binding,
    ),
    ManagementRouteMountSpec(
        mount_id="roulette",
        required_plugins=("komari_roulette",),
        mount=_mount_roulette,
    ),
    ManagementRouteMountSpec(
        mount_id="decision",
        required_plugins=("komari_decision",),
        mount=_mount_decision,
    ),
    ManagementRouteMountSpec(
        mount_id="config",
        required_plugins=("komari_chat",),
        mount=_mount_config,
    ),
    ManagementRouteMountSpec(
        mount_id="prompt",
        required_plugins=("komari_decision",),
        mount=_mount_prompt,
    ),
    ManagementRouteMountSpec(
        mount_id="dsh",
        required_plugins=("komari_agent",),
        mount=_mount_dsh,
    ),
    ManagementRouteMountSpec(
        mount_id="announce",
        required_plugins=("group_admission",),
        mount=_mount_announce,
    ),
)


def prepare_management_cors_for_driver(
    *, driver: object, config: ManagementConfig
) -> None:
    """在 ASGI lifespan 开始前登记管理面 CORS 中间件。

    Starlette 只在 ``lifespan.startup`` 时构建中间件栈，之后调用
    ``add_middleware`` 会抛 ``RuntimeError``。因此非空 Origin 白名单必须在启动
    钩子之外登记一次。本函数只登记中间件：不挂载路由、不加载业务插件、不产生
    日志；空白名单、无效凭据或非 FastAPI 驱动时直接返回且不触碰应用状态。
    """
    if not config.komari_management_api_enabled:
        return
    if not management_credentials_are_valid(config.komari_management_api_credentials):
        return
    if not normalize_origins(list(config.komari_management_api_allowed_origins)):
        return

    server_app = getattr(driver, "server_app", None)
    if not isinstance(server_app, FastAPI):
        return

    ensure_management_cors(
        server_app,
        list(config.komari_management_api_allowed_origins),
    )


def mount_management_api(
    app: FastAPI,
    *,
    config: ManagementConfig,
    logger: Any,
    route_specs: Sequence[ManagementRouteMountSpec] | None = None,
    config_resources: Sequence[ManagedConfigResource] | None = None,
    prompt_resources: Sequence[ManagedPromptResource] | None = None,
) -> bool:
    """把完整管理面挂载到任意 FastAPI 应用上（幂等，可重复调用）。"""
    specs = tuple(route_specs) if route_specs is not None else MANAGEMENT_ROUTE_SPECS
    settings = resolve_management_settings(
        credentials=config.komari_management_api_credentials,
        allowed_origins=config.komari_management_api_allowed_origins,
        logger=logger,
        warning_prefix=_LOG_PREFIX,
    )
    if settings is None:
        return False

    context = ManagementRouteContext(
        app=app,
        api_token=settings.credential_source,
        allowed_origins=settings.allowed_origins,
        config=config,
        # 只在调用方显式覆盖时预先物化；缺省清单由 config / prompt 声明按需构造。
        config_resources=(
            tuple(config_resources) if config_resources is not None else None
        ),
        prompt_resources=(
            tuple(prompt_resources) if prompt_resources is not None else None
        ),
    )
    mounted_before = mounted_management_prefixes(app)
    for spec in specs:
        for plugin_name in spec.required_plugins:
            _require_plugin(plugin_name)
        spec.mount(context)

    if mounted_management_prefixes(app) == mounted_before:
        # 幂等重复调用：零新增挂载，不重复输出启动日志。
        return True

    docs_url = getattr(app, "docs_url", None) or "未启用"
    openapi_url = getattr(app, "openapi_url", None) or "未启用"
    # 前缀从真实挂载结果派生：不再维护重复字面量，也不会遗漏任何已生效入口。
    logger.info(
        f"{_LOG_PREFIX} 管理 API 已注册: {', '.join(mounted_management_prefixes(app))}"
    )
    logger.info(f"{_LOG_PREFIX} 管理文档入口: docs={docs_url}, openapi={openapi_url}")
    return True


def register_management_api_for_driver(
    *,
    driver: object,
    config: ManagementConfig,
    logger: Any,
    route_specs: Sequence[ManagementRouteMountSpec] | None = None,
    config_resources: Sequence[ManagedConfigResource] | None = None,
    prompt_resources: Sequence[ManagedPromptResource] | None = None,
) -> bool:
    """按驱动与 dotenv 启动配置决定是否挂载统一管理 API。

    启停门禁（启用开关、FastAPI 应用）先于任何插件加载与资源装配求值。
    """
    if not config.komari_management_api_enabled:
        logger.info(f"{_LOG_PREFIX} 管理 API 未启用，跳过注册")
        return False

    server_app = getattr(driver, "server_app", None)
    # Combined drivers expose names such as "fastapi+httpx+websockets".
    if not isinstance(server_app, FastAPI):
        logger.warning(f"{_LOG_PREFIX} 当前驱动不是 FastAPI，无法挂载管理 API")
        return False

    return mount_management_api(
        server_app,
        config=config,
        logger=logger,
        route_specs=route_specs,
        config_resources=config_resources,
        prompt_resources=prompt_resources,
    )


__all__ = [
    "MANAGED_CONFIG_SPECS",
    "MANAGEMENT_ROUTE_SPECS",
    "ManagedConfigSpec",
    "ManagementRouteContext",
    "ManagementRouteMountSpec",
    "build_managed_config_resources",
    "build_managed_prompt_resources",
    "mount_management_api",
    "prepare_management_cors_for_driver",
    "register_management_api_for_driver",
]
