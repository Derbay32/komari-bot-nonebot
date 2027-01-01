"""HelpEngine 测试接缝：真实构造函数 + 共享轻量假嵌入服务。

测试只通过公开构造注入连接池、嵌入适配器与配置对象，不再改写引擎私有
连接池、私有向量方法或全局运行模式标志（ADR-0020）。嵌入替身与确定性
向量来自共享测试支持模块（``tests/db/hybrid_retrieval_support.py``），
知识库插件复用同一份。
"""

from __future__ import annotations

from typing import Any

from komari_bot.db.hybrid_retrieval import HybridRetrievalStore
from komari_bot.plugins.komari_help.config_schema import DynamicConfigSchema
from komari_bot.plugins.komari_help.engine import (
    HELP_RETRIEVAL_DESCRIPTOR,
    HelpEngine,
)
from tests.db.hybrid_retrieval_support import (
    EMBEDDING_DIMENSION,
    RecordingEmbeddingService,
    deterministic_vector,
)

__all__ = [
    "EMBEDDING_DIMENSION",
    "RecordingEmbeddingService",
    "build_help_engine",
    "configured_help_schema",
    "deterministic_vector",
    "help_row",
]


def configured_help_schema(**overrides: Any) -> DynamicConfigSchema:
    """构造带测试检索参数的帮助配置对象。"""
    values: dict[str, Any] = {
        "help_enabled": True,
        "similarity_threshold": 0.0,
        "query_rewrite_rules": {},
        "layer1_limit": 3,
        "layer2_limit": 2,
        "total_limit": 5,
    }
    values.update(overrides)
    return DynamicConfigSchema(**values)


def build_help_engine(
    *,
    pool: Any,
    config: DynamicConfigSchema | None = None,
    embedding_service: RecordingEmbeddingService | None = None,
    embed: Any = None,
    expected_dimension: int | None = None,
) -> HelpEngine:
    """用真实构造函数装配 HelpEngine（连接池与嵌入适配器均显式注入）。"""
    resolved_config = config or configured_help_schema()
    resolved_embedding = embedding_service or RecordingEmbeddingService()
    resolved_embed = embed or resolved_embedding.embed
    store = HybridRetrievalStore(
        descriptor=HELP_RETRIEVAL_DESCRIPTOR,
        pool=pool,
        embed=resolved_embed,
        config_reader=lambda: resolved_config,
        expected_dimension_reader=(lambda: expected_dimension),
    )
    return HelpEngine(
        store=store,
        embedding_service=resolved_embedding,
        config_reader=lambda: resolved_config,
    )


def help_row(
    *,
    help_id: int,
    title: str,
    content: str,
    category: str = "other",
    plugin_name: str | None = None,
    similarity: float = 0.9,
) -> dict[str, Any]:
    """构造帮助检索回表行。"""
    return {
        "id": help_id,
        "category": category,
        "plugin_name": plugin_name,
        "title": title,
        "content": content,
        "similarity": similarity,
    }
