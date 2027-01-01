"""Komari Help 帮助文档查询插件。"""

from __future__ import annotations

import importlib
import logging
from typing import TYPE_CHECKING, cast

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

require("config_manager")
from komari_bot.plugins import config_manager as config_manager_plugin

try:
    require("embedding_provider")
except RuntimeError as exc:
    logger.warning(f"[Komari Help] embedding_provider 依赖未就绪: {exc}")

try:
    driver = get_driver()
except ValueError:
    driver = None
else:
    importlib.import_module("komari_bot.plugins.komari_help.commands")

config_manager = config_manager_plugin.get_config_manager(
    "komari_help", DynamicConfigSchema
)

# 引擎模块不探测 ``sys.modules``、也不深导入配置存储：进程级配置读取器由本
# 入口显式注入（渲染、扫描排除名单与检索共用同一来源）。
configure_config_reader(lambda: cast("DynamicConfigSchema", config_manager.get()))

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
        config_reader=lambda: cast("DynamicConfigSchema", config_manager.get()),
        expected_dimension_reader=embedding_provider.get_embedding_dimension,
        logger=logging.getLogger("komari_help"),
    )
    return HelpEngine(store=store)


if driver is not None:

    @driver.on_startup
    async def on_startup() -> None:
        config = cast("DynamicConfigSchema", await config_manager.get_async())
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
                    logger.info(
                        "[Komari Help] 其他 worker 正在执行启动扫描，本 worker 跳过"
                    )
                else:
                    logger.info(
                        f"[Komari Help] 启动扫描完成，同步 {updated_count} 条帮助条目"
                    )
            logger.info("[Komari Help] 插件启动完成")
        except Exception as exc:
            logger.error(f"[Komari Help] 初始化失败: {exc}")

    @driver.on_shutdown
    async def on_shutdown() -> None:
        engine = get_engine()
        if engine is not None:
            await engine.close()
            logger.info("[Komari Help] 插件已关闭")


async def search_help(
    query: str,
    limit: int | None = None,
    query_embedding: list[float] | None = None,
    *,
    embedding_guard: Callable[[], bool] | None = None,
    raw_query: bool = False,
) -> list[HelpSearchResult]:
    """检索帮助条目。

    ``embedding_guard`` 只保护需要即时生成查询向量的调用方（群聊准入在
    实际向量化前裁决）；``raw_query`` 显式跳过旧查询改写规则，默认 False
    保持既有调用方行为不变。
    """
    engine = get_engine()
    if engine is None:
        logger.warning("[Komari Help] 引擎未初始化")
        return []
    config = cast("DynamicConfigSchema", config_manager.get())
    if not config.help_enabled:
        return []
    return await engine.search(
        query,
        limit,
        query_vec=query_embedding,
        embedding_guard=embedding_guard,
        raw_query=raw_query,
    )


async def search_by_keyword(keyword: str) -> list[HelpSearchResult]:
    engine = get_engine()
    if engine is None:
        logger.warning("[Komari Help] 引擎未初始化")
        return []
    config = cast("DynamicConfigSchema", config_manager.get())
    if not config.help_enabled:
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
