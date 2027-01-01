"""Komari Knowledge 常识库核心引擎。

本模块只是共享混合检索存储深模块
（:mod:`komari_bot.db.hybrid_retrieval`）之上的薄领域适配器：

- 初始化、向量维度核对、版本化关键词索引、查询预算与改写、两层混合检索、
  分页列表、``xmin::text`` 安全更新全部由共享模块承接；
- 本模块只保留知识库专属的表级描述（表名、投影、编码文本、可更新列）、
  ``source_key`` 幂等写入与 ``get_all_knowledge`` 等知识领域操作。

运行期依赖（连接池、向量化适配器、配置读取器、期望维度读取器）一律由
插件入口或 :func:`create_standalone_knowledge_engine` 显式注入：本模块不再
探测 ``sys.modules``，也不深导入配置管理插件的内部存储模块。
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from typing import TYPE_CHECKING, Any, Final

from komari_bot.db.hybrid_retrieval import (
    UNSET,
    HybridRetrievalDescriptor,
    HybridRetrievalStore,
    UpdateField,
)
from komari_bot.db.orm_connection import get_shared_orm_connection_pool
from komari_bot.db.sql_like_utils import escape_like_pattern
from komari_bot.llm.content_budget import (
    CONTENT_TEXT_BUDGET,
    NOTES_TEXT_BUDGET,
    QUERY_TEXT_BUDGET,
    normalize_keywords,
    normalize_optional_text,
    normalize_required_text,
    validate_text_budget,
)

from .config_schema import DynamicConfigSchema
from .models import KnowledgeCategory, KnowledgeEntry, SearchResult

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from komari_bot.db.versioned_keyword_index import KeywordIndexEntries

__all__ = [
    "KNOWLEDGE_RETRIEVAL_DESCRIPTOR",
    "UNSET",
    "KnowledgeEngine",
    "SearchResult",
    "create_standalone_knowledge_engine",
    "get_engine",
    "initialize_engine",
]


class PluginState:
    """存放插件全局运行状态的容器。"""

    def __init__(self) -> None:
        self.engine: KnowledgeEngine | None = None
        # 共享层与本模块统一使用标准库 logging：NoneBot 已经把 stdlib 日志
        # 重定向到 loguru，因此既保持无框架依赖又沿用既有日志出口。
        self.logger: logging.Logger = logging.getLogger("komari_knowledge")


# 初始化全局状态单例
state = PluginState()


async def _load_keyword_index_entries(conn: Any) -> dict[str, set[int]]:
    """从同一数据库快照加载关键词映射（只索引非空关键词）。"""
    rows = await conn.fetch(
        """
        SELECT id, keywords
        FROM komari_knowledge
        WHERE keywords IS NOT NULL AND array_length(keywords, 1) > 0
        """
    )
    entries: dict[str, set[int]] = defaultdict(set)
    for row in rows:
        kid = int(row["id"])
        for keyword in list(row["keywords"] or []):
            entries[str(keyword).lower()].add(kid)
    return entries


def _match_keyword_entries(entries: KeywordIndexEntries, query: str) -> set[int]:
    """第一层匹配：索引关键词是整段查询的子串。"""
    query_lower = query.lower()
    matched_ids: set[int] = set()
    for keyword, entry_ids in entries.items():
        if keyword in query_lower:
            matched_ids.update(entry_ids)
    return matched_ids


def _build_search_result(row: Mapping[str, Any], source: str) -> SearchResult:
    """把数据库行映射为检索结果。"""
    return SearchResult(
        id=int(row["id"]),
        category=row["category"],
        content=str(row["content"]),
        similarity=1.0 if source == "keyword" else row["similarity"],
        source="keyword" if source == "keyword" else "vector",
    )


def _build_knowledge_entry(row: Mapping[str, Any]) -> KnowledgeEntry:
    """把数据库记录转换为统一知识条目模型。"""
    return KnowledgeEntry(
        id=int(row["id"]),
        category=row["category"],
        keywords=list(row.get("keywords") or []),
        content=str(row["content"]),
        notes=row.get("notes"),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _build_list_filter(
    query: str | None,
    category: object | None,
) -> tuple[str, list[object]]:
    """构造知识库列表过滤条件（文本查询 + 分类）。"""
    conditions: list[str] = []
    params: list[object] = []
    param_idx = 1

    if query is not None:
        keyword = query.strip()
        if keyword:
            validate_text_budget(
                keyword,
                label="列表查询文本",
                budget=QUERY_TEXT_BUDGET,
            )
            keyword_pattern = f"%{escape_like_pattern(keyword)}%"
            conditions.append(
                f"""
                    (
                        content ILIKE ${param_idx} ESCAPE '\\'
                        OR EXISTS (
                            SELECT 1
                            FROM unnest(COALESCE(keywords, ARRAY[]::text[])) AS keyword
                            WHERE keyword ILIKE ${param_idx} ESCAPE '\\'
                        )
                    )
                    """
            )
            params.append(keyword_pattern)
            param_idx += 1

    if category is not None:
        conditions.append(f"category = ${param_idx}")
        params.append(category)
        param_idx += 1

    if not conditions:
        return ("", params)
    return (f"WHERE {' AND '.join(conditions)}", params)


def _normalize_update_content(value: object) -> object:
    assert isinstance(value, str), "content 更新值必须是字符串"
    return normalize_required_text(
        value,
        label="知识内容",
        budget=CONTENT_TEXT_BUDGET,
    )


def _normalize_update_keywords(value: object) -> object:
    assert isinstance(value, list), "keywords 更新值必须是字符串列表"
    return normalize_keywords(value, require_nonempty=True)


def _normalize_update_category(value: object) -> object:
    assert isinstance(value, str), "category 更新值必须是字符串"
    return value


def _normalize_update_notes(value: object) -> object:
    assert value is None or isinstance(value, str), "notes 更新值必须是字符串或 None"
    return normalize_optional_text(
        value,
        label="备注",
        budget=NOTES_TEXT_BUDGET,
    )


KNOWLEDGE_RETRIEVAL_DESCRIPTOR: Final[HybridRetrievalDescriptor] = (
    HybridRetrievalDescriptor(
        table_name="komari_knowledge",
        index_name="komari_knowledge",
        dimension_label="KomariKnowledge",
        keyword_entries_loader=_load_keyword_index_entries,
        keyword_matcher=_match_keyword_entries,
        hit_projection="id, category, content",
        hit_order_clause="",
        build_hit=_build_search_result,
        list_projection="id, category, keywords, content, notes, created_at, updated_at",
        build_list_entry=_build_knowledge_entry,
        build_list_filter=_build_list_filter,
        update_fields=(
            UpdateField(
                column="content",
                normalize=_normalize_update_content,
                reembed=True,
            ),
            UpdateField(
                column="keywords",
                normalize=_normalize_update_keywords,
            ),
            UpdateField(
                column="category",
                normalize=_normalize_update_category,
            ),
            UpdateField(
                column="notes",
                normalize=_normalize_update_notes,
            ),
        ),
        build_update_embedding_text=lambda row: str(row["content"]),
        update_conflict_message="知识条目被并发修改次数过多，请稍后重试",
    )
)


class KnowledgeEngine:
    """常识库核心引擎（共享混合检索存储的领域适配器）。"""

    def __init__(
        self,
        *,
        store: HybridRetrievalStore,
        embedding_service: Any = None,
    ) -> None:
        """装配知识库引擎。

        Args:
            store: 已注入连接池、向量化适配器与配置读取器的共享检索存储。
            embedding_service: 独立运行模式下本引擎负责关闭的嵌入服务；
                NoneBot 运行期由插件注入全局适配器，此处为 ``None``。
        """
        self._store = store
        self._embedding_service = embedding_service

    @property
    def embedding_service(self) -> Any:
        """本引擎负责关闭的独立嵌入服务（NoneBot 运行期为 ``None``）。"""
        return self._embedding_service

    async def initialize(self) -> None:
        """单飞初始化共享检索存储。"""
        await self._store.initialize()

    async def close(self) -> None:
        """关闭自有嵌入服务并重置共享检索存储的就绪状态。"""
        errors: list[BaseException] = []

        if self._embedding_service is not None:
            try:
                await self._embedding_service.cleanup()
                state.logger.info("[Komari Knowledge] 独立嵌入服务已关闭")
            except Exception as exc:
                errors.append(exc)
                state.logger.exception("[Komari Knowledge] 关闭独立嵌入服务失败")
            finally:
                self._embedding_service = None

        try:
            await self._store.close()
        except Exception as exc:
            errors.append(exc)
            state.logger.exception("[Komari Knowledge] 关闭检索存储失败")

        if state.engine is self:
            state.engine = None

        if errors:
            raise errors[0]

    async def search(
        self,
        query: str,
        limit: int | None = None,
        query_vec: list[float] | None = None,
        *,
        embedding_guard: Callable[[], bool] | None = None,
        raw_query: bool = False,
    ) -> list[SearchResult]:
        """混合检索：关键词层优先，向量层在剩余预算内补漏。"""
        return await self._store.search(
            query,
            limit,
            query_vec,
            embedding_guard=embedding_guard,
            raw_query=raw_query,
        )

    async def search_by_keyword(self, keyword: str) -> list[SearchResult]:
        """按关键词精确查询知识。"""
        return await self._store.search_by_keyword(keyword)

    async def add_knowledge(
        self,
        content: str,
        keywords: list[str],
        category: KnowledgeCategory = "general",
        notes: str | None = None,
        *,
        source_key: str | None = None,
    ) -> int:
        """添加知识到数据库。

        预算校验先于一切数据库与外网访问；非空 ``source_key`` 在发起外部
        向量化之前先查既有行，命中即零嵌入直接返回既有标识。
        """
        content = normalize_required_text(
            content,
            label="知识内容",
            budget=CONTENT_TEXT_BUDGET,
        )
        keywords = normalize_keywords(keywords, require_nonempty=True)
        notes = normalize_optional_text(
            notes,
            label="备注",
            budget=NOTES_TEXT_BUDGET,
        )

        pool = self._store.pool
        if source_key:
            async with pool.acquire() as conn:
                existing_id = await conn.fetchval(
                    "SELECT id FROM komari_knowledge WHERE source_key = $1",
                    source_key,
                )
            if existing_id is not None:
                state.logger.info(
                    f"[Komari Knowledge] 来源键已存在，复用知识: ID={existing_id}"
                )
                return int(existing_id)

        # 外部向量化：此时不持有任何数据库连接。
        embedding = await self._store.embed_text(content)

        async with pool.acquire() as conn:
            kid = await conn.fetchval(
                """
                INSERT INTO komari_knowledge (
                    content, keywords, category, embedding, notes, source_key
                )
                VALUES ($1, $2, $3, $4, $5, $6)
                ON CONFLICT (source_key) WHERE source_key IS NOT NULL
                DO UPDATE SET source_key = EXCLUDED.source_key
                RETURNING id
                """,
                content,
                keywords,
                category,
                str(embedding),
                notes,
                source_key,
            )

        await self._store.rebuild_keyword_index()

        state.logger.info(f"[Komari Knowledge] 添加知识: ID={kid}, keywords={keywords}")
        return int(kid)

    async def get_all_knowledge(self) -> list[dict[str, Any]]:
        """获取所有知识。"""
        async with self._store.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT
                    id,
                    category,
                    keywords,
                    content,
                    notes,
                    created_at,
                    updated_at
                FROM komari_knowledge
                ORDER BY created_at DESC
                """
            )

        return [_build_knowledge_entry(dict(row)).model_dump() for row in rows]

    async def get_knowledge(self, kid: int) -> KnowledgeEntry | None:
        """按 ID 获取单条知识。"""
        async with self._store.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT
                    id,
                    category,
                    keywords,
                    content,
                    notes,
                    created_at,
                    updated_at
                FROM komari_knowledge
                WHERE id = $1
                """,
                kid,
            )

        if row is None:
            return None
        return _build_knowledge_entry(dict(row))

    async def list_knowledge(
        self,
        *,
        limit: int,
        offset: int,
        query: str | None = None,
        category: KnowledgeCategory | None = None,
    ) -> tuple[list[KnowledgeEntry], int]:
        """分页获取知识列表，并支持关键词/内容过滤。"""
        return await self._store.list_page(
            limit=limit,
            offset=offset,
            query=query,
            category=category,
        )

    async def delete_knowledge(self, kid: int) -> bool:
        """删除知识。

        Args:
            kid: 知识 ID

        Returns:
            是否删除成功
        """
        pool = self._store.pool
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT id FROM komari_knowledge WHERE id = $1", kid
            )
            if row is None:
                return False

            await conn.execute("DELETE FROM komari_knowledge WHERE id = $1", kid)

        await self._store.rebuild_keyword_index()

        state.logger.info(f"[Komari Knowledge] 删除知识: ID={kid}")
        return True

    async def update_knowledge(
        self,
        kid: int,
        content: str | object = UNSET,
        keywords: list[str] | object = UNSET,
        category: KnowledgeCategory | object = UNSET,
        notes: str | None | object = UNSET,
    ) -> bool:
        """更新知识。

        共享模块先读快照并释放数据库连接，再执行外部向量化，最后按
        ``xmin::text`` 乐观并发提交；并发冲突自动重试，次数耗尽抛错。

        Args:
            kid: 知识 ID
            content: 新内容（UNSET 表示不修改）
            keywords: 新关键词（UNSET 表示不修改）
            category: 新分类（UNSET 表示不修改）
            notes: 新备注（UNSET 表示不修改，None 表示清空）

        Returns:
            是否更新成功
        """
        updated = await self._store.update_row(
            kid,
            content=content,
            keywords=keywords,
            category=category,
            notes=notes,
        )
        if updated:
            state.logger.info(f"[Komari Knowledge] 更新知识: ID={kid}")
        return updated


def get_engine() -> KnowledgeEngine | None:
    """获取全局引擎实例。"""
    return state.engine


async def create_standalone_knowledge_engine(
    *,
    pool: Any = None,
    config: DynamicConfigSchema | None = None,
    embedding_service: Any = None,
    logger: logging.Logger | None = None,
) -> KnowledgeEngine:
    """ADR-0020 显式独立（非 NoneBot）构造工厂。

    调用方显式传入连接池、配置对象与/或独立嵌入服务，本工厂不做任何框架
    探测；缺省使用共享 ORM 连接池、Schema 默认配置与 dotenv 构造的独立
    嵌入服务。
    """
    resolved_pool = pool if pool is not None else get_shared_orm_connection_pool()
    resolved_config = config if config is not None else DynamicConfigSchema()
    resolved_logger = logger or state.logger

    service = embedding_service
    if service is None:
        from komari_bot.plugins.embedding_provider import (
            create_standalone_embedding_service,
        )

        service = await create_standalone_embedding_service(
            "Komari Knowledge",
            pool=resolved_pool,
        )

    store = HybridRetrievalStore(
        descriptor=KNOWLEDGE_RETRIEVAL_DESCRIPTOR,
        pool=resolved_pool,
        embed=service.embed,
        config_reader=lambda: resolved_config,
        expected_dimension_reader=lambda: int(service.config.embedding_dimension),
        logger=resolved_logger,
    )
    return KnowledgeEngine(store=store, embedding_service=service)


async def initialize_engine(
    build_engine: Callable[[], KnowledgeEngine],
) -> KnowledgeEngine:
    """在全局单飞锁内构造并初始化全局引擎实例。

    构造方式由插件入口显式注入（NoneBot 运行期用全局服务，独立运行期用
    :func:`create_standalone_knowledge_engine`），引擎模块不再读取任何模块级
    全局依赖；初始化失败不保留半成品实例。

    Returns:
        引擎实例
    """
    async with _get_engine_initialize_lock():
        if state.engine is None:
            engine = build_engine()
            try:
                await engine.initialize()
            except Exception:
                await _discard_failed_engine(engine)
                raise
            state.engine = engine

    return state.engine


async def _discard_failed_engine(engine: KnowledgeEngine) -> None:
    """初始化失败时尽力清理半成品引擎，且不覆盖原始异常。"""
    try:
        await engine.close()
    except Exception:
        state.logger.exception("[Komari Knowledge] 初始化失败后的清理失败")


_engine_initialize_lock: asyncio.Lock | None = None
_engine_initialize_lock_loop: asyncio.AbstractEventLoop | None = None


def _get_engine_initialize_lock() -> asyncio.Lock:
    """获取绑定当前事件循环的全局初始化锁。"""
    global _engine_initialize_lock, _engine_initialize_lock_loop  # noqa: PLW0603
    loop = asyncio.get_running_loop()
    if _engine_initialize_lock is None or _engine_initialize_lock_loop is not loop:
        _engine_initialize_lock = asyncio.Lock()
        _engine_initialize_lock_loop = loop
    return _engine_initialize_lock
