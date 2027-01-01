"""Komari Help 帮助文档查询插件。"""

from __future__ import annotations

import importlib
import logging
from typing import TYPE_CHECKING, Any, cast

from nonebot import get_driver, logger
from nonebot.plugin import PluginMetadata, require

from komari_bot.db.hybrid_retrieval import HybridRetrievalStore
from komari_bot.db.orm_config import is_orm_database_url_configured
from komari_bot.db.orm_connection import get_shared_orm_connection_pool

from .api import register_help_api
from .config_schema import DynamicConfigSchema
from .engine import (
    HELP_RETRIEVAL_DESCRIPTOR,
    UNSET,
    HelpEngine,
    configure_config_reader,
    get_engine,
    initialize_engine,
)
from .models import HelpCategory, HelpEntry, HelpListResponse, HelpSearchResult
from .scanner import HelpScanAlreadyRunningError, scan_and_sync

if TYPE_CHECKING:
    from collections.abc import Callable

_UNCONFIGURED_MESSAGE = "Komari Help 只能在 NoneBot 运行时读取动态配置"


def _require_config_manager() -> Any:
    """返回运行期装配的配置管理器；未装配时明确失败（不做静默回退）。

    NoneBot 运行期由本模块入口在 ``driver`` 就绪后注入；独立非 NoneBot 运行
    期改用 ``create_standalone_help_engine`` 直接传入配置对象。
    """
    if config_manager is None:
        raise RuntimeError(_UNCONFIGURED_MESSAGE)
    return config_manager


def _read_config() -> DynamicConfigSchema:
    """读取当前帮助动态配置（同步读取器，供共享检索存储与领域逻辑调用）。"""
    return cast("DynamicConfigSchema", _require_config_manager().get())


# 依赖装配只在 NoneBot 运行时发生：插件包在干净 Python 进程里被导入（例如
# ADR-0020 的独立非 NoneBot 调用方导入 ``komari_help.engine``）时不得触发
# ``require()`` / ``get_driver()`` / 命令模块导入。运行期依赖与配置读取器
# 一律按需装配，引擎模块本身不探测框架状态。
try:
    driver = get_driver()
except ValueError:
    driver = None
    config_manager: Any | None = None
else:
    require("config_manager")

    from komari_bot.plugins import config_manager as config_manager_plugin

    try:
        require("embedding_provider")
    except RuntimeError as exc:
        logger.warning(f"[Komari Help] embedding_provider 依赖未就绪: {exc}")

    importlib.import_module("komari_bot.plugins.komari_help.commands")

    config_manager = config_manager_plugin.get_config_manager(
        "komari_help", DynamicConfigSchema
    )

    # 引擎模块不探测 ``sys.modules``、也不深导入配置存储：进程级配置读取器由
    # 本入口显式装配（渲染、扫描排除名单与检索共用同一来源）。
    configure_config_reader(_read_config)

__plugin_meta__ = PluginMetadata(
    name="komari-help",
    description="帮助文档查询 - 通过自然语言查询 bot 使用帮助",
    usage=".docs [查询内容] — 查询帮助\n.docs list [页码] — 分页列出帮助\n.docs refresh — 重新扫描插件信息",
    config=DynamicConfigSchema,
)

__all__ = [
    "UNSET",
    "HelpCategory",
    "HelpEngine",
    "HelpEntry",
    "HelpListResponse",
    "HelpSearchResult",
    "add_help",
    "delete_help",
    "get_engine",
    "get_help",
    "list_help",
    "register_help_api",
    "search_by_keyword",
    "search_help",
    "update_help",
]

def _build_runtime_engine() -> HelpEngine:
    """按当前 NoneBot 运行时依赖显式装配帮助引擎。

    共享检索存储只接收已就绪的连接池、向量化适配器、配置读取器与期望
    维度读取器；引擎模块不再探测 ``sys.modules``，也不再深导入配置管理
    插件的内部存储模块。
    """
    from komari_bot.plugins import embedding_provider

    store = HybridRetrievalStore(
        descriptor=HELP_RETRIEVAL_DESCRIPTOR,
        pool=get_shared_orm_connection_pool(),
        embed=embedding_provider.embed,
        config_reader=_read_config,
        expected_dimension_reader=embedding_provider.get_embedding_dimension,
        logger=logging.getLogger("komari_help"),
    )
    return HelpEngine(store=store, config_reader=_read_config)


async def on_startup() -> None:
    """Bot 启动时初始化帮助引擎并（按配置）执行一次插件元数据扫描。

    本函数是普通模块级协程，只有 NoneBot 运行时才会注册为启动钩子，因此
    测试可以直接调用而不必重载模块。
    """
    config = cast("DynamicConfigSchema", await _require_config_manager().get_async())
    if not config.help_enabled:
        logger.info("[Komari Help] 帮助检索未启用，跳过初始化")
        return

    if not is_orm_database_url_configured():
        logger.warning(
            "[Komari Help] 未配置 SQLALCHEMY_DATABASE_URL，跳过初始化。"
            "请通过环境变量或 dotenv 设置 nonebot-plugin-orm 的连接串"
        )
        return

    try:
        engine = await initialize_engine(_build_runtime_engine)
        if config.auto_scan_on_startup:
            try:
                updated_count = await scan_and_sync(engine)
            except HelpScanAlreadyRunningError:
                logger.info("[Komari Help] 其他 worker 正在执行启动扫描，本 worker 跳过")
            else:
                logger.info(
                    f"[Komari Help] 启动扫描完成，同步 {updated_count} 条帮助条目"
                )
        logger.info("[Komari Help] 插件启动完成")
    except Exception as exc:
        logger.error(f"[Komari Help] 初始化失败: {exc}")


async def on_shutdown() -> None:
    """Bot 关闭时清理资源。"""
    engine = get_engine()
    if engine is not None:
        await engine.close()
        logger.info("[Komari Help] 插件已关闭")


if driver is not None:
    driver.on_startup(on_startup)
    driver.on_shutdown(on_shutdown)


async def search_help(
    query: str,
    limit: int | None = None,
    query_embedding: list[float] | None = None,
    *,
    embedding_guard: Callable[[], bool] | None = None,
) -> list[HelpSearchResult]:
    """检索帮助条目。

    ``embedding_guard`` 只保护需要即时生成查询向量的调用方（群聊准入在
    实际向量化前裁决）。帮助插件不提供原文检索开关（``raw_query`` 仅属
    知识库领域）。
    """
    engine = get_engine()
    if engine is None:
        logger.warning("[Komari Help] 引擎未初始化")
        return []
    if config_manager is None:
        logger.warning("[Komari Help] 动态配置未装配，跳过检索")
        return []
    if not _read_config().help_enabled:
        return []
    return await engine.search(
        query,
        limit,
        query_vec=query_embedding,
        embedding_guard=embedding_guard,
    )


async def search_by_keyword(keyword: str) -> list[HelpSearchResult]:
    engine = get_engine()
    if engine is None:
        logger.warning("[Komari Help] 引擎未初始化")
        return []
    if config_manager is None:
        logger.warning("[Komari Help] 动态配置未装配，跳过检索")
        return []
    if not _read_config().help_enabled:
        return []
    return await engine.search_by_keyword(keyword)


async def add_help(
    title: str,
    content: str,
    keywords: list[str],
    category: HelpCategory = "other",
    plugin_name: str | None = None,
    notes: str | None = None,
) -> int:
    engine = get_engine()
    if engine is None:
        raise RuntimeError("帮助引擎未初始化")
    return await engine.add_help(
        title=title,
        content=content,
        keywords=keywords,
        category=category,
        plugin_name=plugin_name,
        notes=notes,
    )


async def get_help(hid: int) -> HelpEntry | None:
    engine = get_engine()
    if engine is None:
        raise RuntimeError("帮助引擎未初始化")
    return await engine.get_help(hid)


async def list_help(
    *,
    limit: int,
    offset: int,
    query: str | None = None,
    category: HelpCategory | None = None,
) -> HelpListResponse:
    engine = get_engine()
    if engine is None:
        raise RuntimeError("帮助引擎未初始化")
    items, total = await engine.list_help(
        limit=limit,
        offset=offset,
        query=query,
        category=category,
    )
    return HelpListResponse(items=items, total=total, limit=limit, offset=offset)


async def delete_help(hid: int) -> bool:
    engine = get_engine()
    if engine is None:
        raise RuntimeError("帮助引擎未初始化")
    return await engine.delete_help(hid)


async def update_help(
    hid: int,
    *,
    title: str | object = UNSET,
    content: str | object = UNSET,
    keywords: list[str] | object = UNSET,
    category: HelpCategory | object = UNSET,
    plugin_name: str | None | object = UNSET,
    notes: str | None | object = UNSET,
) -> bool:
    engine = get_engine()
    if engine is None:
        raise RuntimeError("帮助引擎未初始化")
    return await engine.update_help(
        hid,
        title=title,
        content=content,
        keywords=keywords,
        category=category,
        plugin_name=plugin_name,
        notes=notes,
    )
