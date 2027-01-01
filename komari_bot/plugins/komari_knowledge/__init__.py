"""
Komari Knowledge 常识库插件。

提供 Bot 人物设定和世界知识的混合检索能力，管理 REST API 由 komari_management 统一挂载。
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, cast

from nonebot import get_driver, logger
from nonebot.plugin import PluginMetadata, require

from komari_bot.db.hybrid_retrieval import HybridRetrievalStore
from komari_bot.db.orm_config import is_orm_database_url_configured
from komari_bot.db.orm_connection import get_shared_orm_connection_pool

from .api import register_knowledge_api
from .config_schema import DynamicConfigSchema
from .engine import (
    KNOWLEDGE_RETRIEVAL_DESCRIPTOR,
    UNSET,
    KnowledgeEngine,
    SearchResult,
    get_engine,
    initialize_engine,
)
from .models import KnowledgeCategory, KnowledgeEntry, KnowledgeListResponse

if TYPE_CHECKING:
    from collections.abc import Callable

# 依赖其他插件
require("config_manager")
require("embedding_provider")

from komari_bot.plugins import config_manager as config_manager_plugin

# 获取配置管理器
config_manager = config_manager_plugin.get_config_manager(
    "komari_knowledge", DynamicConfigSchema
)

__plugin_meta__ = PluginMetadata(
    name="komari-knowledge",
    description="小鞠常识库 - 提供人物设定和世界知识的混合检索与管理接口",
    usage="""
    在其他插件中引用：
    knowledge_plugin = require("komari-knowledge")
    results = await knowledge_plugin.search_knowledge("查询文本")
    """,
    config=DynamicConfigSchema,
)

__all__ = [
    "UNSET",
    "SearchResult",
    "add_knowledge",
    "delete_knowledge",
    "get_all_knowledge",
    "get_engine",
    "get_knowledge",
    "list_knowledge",
    "register_knowledge_api",
    "search_by_keyword",
    "search_knowledge",
    "update_knowledge",
]


driver = get_driver()


def _build_runtime_engine() -> KnowledgeEngine:
    """按当前 NoneBot 运行时依赖显式装配知识库引擎。

    共享检索存储只接收已就绪的连接池、向量化适配器、配置读取器与期望
    维度读取器；引擎模块不再探测 ``sys.modules``，也不再深导入配置管理
    插件的内部存储模块。
    """
    from komari_bot.plugins import embedding_provider

    store = HybridRetrievalStore(
        descriptor=KNOWLEDGE_RETRIEVAL_DESCRIPTOR,
        pool=get_shared_orm_connection_pool(),
        embed=embedding_provider.embed,
        config_reader=lambda: cast("DynamicConfigSchema", config_manager.get()),
        expected_dimension_reader=embedding_provider.get_embedding_dimension,
        logger=logging.getLogger("komari_knowledge"),
    )
    return KnowledgeEngine(store=store)


@driver.on_startup
async def on_startup() -> None:
    """Bot 启动时初始化常识库引擎。"""
    config = cast("DynamicConfigSchema", await config_manager.get_async())

    if not config.knowledge_enabled:
        logger.info("[Komari Knowledge] 知识库未启用，跳过初始化")
        return

    if not is_orm_database_url_configured():
        logger.warning(
            "[Komari Knowledge] 未配置 SQLALCHEMY_DATABASE_URL，跳过初始化。"
            "请通过环境变量或 dotenv 设置 nonebot-plugin-orm 的连接串"
        )
        return

    try:
        await initialize_engine(_build_runtime_engine)
        logger.info("[Komari Knowledge] 插件启动完成")
    except Exception as e:
        logger.error(f"[Komari Knowledge] 初始化失败: {e}")


@driver.on_shutdown
async def on_shutdown() -> None:
    """Bot 关闭时清理资源。"""
    engine = get_engine()
    if engine:
        await engine.close()
        logger.info("[Komari Knowledge] 插件已关闭")


async def search_knowledge(
    query: str,
    limit: int | None = None,
    query_embedding: list[float] | None = None,
    *,
    embedding_guard: Callable[[], bool] | None = None,
    raw_query: bool = False,
) -> list[SearchResult]:
    """
    检索相关知识。

    这是供其他插件调用的主要接口。``embedding_guard`` 只保护需要即时
    生成查询向量的聊天调用；不传时保持独立知识调用方的既有语义。
    ``raw_query`` 仅供自动聊天原文查询显式跳过旧改写规则，默认 False
    保持独立调用方行为不变。
    """
    engine = get_engine()
    if engine is None:
        logger.warning("[Komari Knowledge] 引擎未初始化")
        return []

    config = cast("DynamicConfigSchema", config_manager.get())
    if not config.knowledge_enabled:
        return []

    return await engine.search(
        query,
        limit,
        query_vec=query_embedding,
        embedding_guard=embedding_guard,
        raw_query=raw_query,
    )


async def search_by_keyword(keyword: str) -> list[SearchResult]:
    """通过关键词精确查询知识。"""
    engine = get_engine()
    if engine is None:
        logger.warning("[Komari Knowledge] 引擎未初始化")
        return []

    config = cast("DynamicConfigSchema", config_manager.get())
    if not config.knowledge_enabled:
        return []

    return await engine.search_by_keyword(keyword)


async def add_knowledge(
    content: str,
    keywords: list[str],
    category: KnowledgeCategory = "general",
    notes: str | None = None,
    *,
    source_key: str | None = None,
) -> int:
    """添加知识到数据库。"""
    engine = get_engine()
    if engine is None:
        raise RuntimeError("常识库引擎未初始化")

    return await engine.add_knowledge(
        content,
        keywords,
        category,
        notes,
        source_key=source_key,
    )


async def get_knowledge(kid: int) -> KnowledgeEntry | None:
    """按 ID 获取单条知识。"""
    engine = get_engine()
    if engine is None:
        raise RuntimeError("常识库引擎未初始化")
    return await engine.get_knowledge(kid)


async def get_all_knowledge() -> list[dict]:
    """获取所有知识。"""
    engine = get_engine()
    if engine is None:
        raise RuntimeError("常识库引擎未初始化")

    return await engine.get_all_knowledge()


async def list_knowledge(
    *,
    limit: int,
    offset: int,
    query: str | None = None,
    category: KnowledgeCategory | None = None,
) -> KnowledgeListResponse:
    """分页获取知识列表。"""
    engine = get_engine()
    if engine is None:
        raise RuntimeError("常识库引擎未初始化")

    items, total = await engine.list_knowledge(
        limit=limit,
        offset=offset,
        query=query,
        category=category,
    )
    return KnowledgeListResponse(
        items=items,
        total=total,
        limit=limit,
        offset=offset,
    )


async def delete_knowledge(kid: int) -> bool:
    """删除知识。"""
    engine = get_engine()
    if engine is None:
        raise RuntimeError("常识库引擎未初始化")

    return await engine.delete_knowledge(kid)


async def update_knowledge(
    kid: int,
    *,
    content: str | object = UNSET,
    keywords: list[str] | object = UNSET,
    category: KnowledgeCategory | object = UNSET,
    notes: str | None | object = UNSET,
) -> bool:
    """更新知识。"""
    engine = get_engine()
    if engine is None:
        raise RuntimeError("常识库引擎未初始化")

    return await engine.update_knowledge(
        kid,
        content=content,
        keywords=keywords,
        category=category,
        notes=notes,
    )
