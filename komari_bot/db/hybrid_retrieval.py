"""零 NoneBot 依赖的混合向量 + 关键词检索存储深模块。

按 ADR-0005 的「按边界选桶」规则，本模块归属于 PostgreSQL 边界共享包
``komari_bot/db/``，并且**不得**在模块作用域导入 ``nonebot``、``nonebot.*``
或任何 ``komari_bot.plugins.*``：运行期依赖一律由调用方显式注入。

职责
----
本模块独占承接知识库 / 帮助表共用的检索核心：

- 单飞初始化（连接池解析、向量列维度核对、关键词索引预热）与失败清理；
- 基于 ``komari_search_index_versions`` 的版本化关键词索引构建与新鲜度检查；
- 查询文本预算、查询改写与指纹日志；
- 两层混合检索（关键词层 + pgvector 余弦层，含 ``limit <= 0`` 早退与
  可选的调用方准入回调 ``embedding_guard``）；
- 分页列表查询（过滤条件由表级描述符提供）与单行读取/删除（复用同一
  列表投影，避免各插件重复维护字段清单）；
- 「先读快照并释放数据库连接 → 外部向量化 → 按 ``xmin::text`` 乐观并发
  更新并在冲突时重试」的安全更新路径。

表级差异（表名、索引名、投影与排序、结果映射、编码文本构造、可更新列）
全部由 :class:`HybridRetrievalDescriptor` 描述，插件只保留自身领域操作与
REST 适配器。

连接所有权
----------
连接池归调用方所有：本模块从不关闭、也不 dispose 注入的连接池。调用
``close()`` 只重置关键词索引与就绪状态，供重新初始化使用。
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final, Literal, Protocol

from komari_bot.db.orm_connection import get_shared_orm_connection_pool
from komari_bot.db.pgvector_schema import ensure_vector_column_dimension
from komari_bot.db.versioned_keyword_index import (
    KeywordIndexEntries,
    KeywordIndexLoader,
    VersionedKeywordIndex,
)
from komari_bot.llm.content_budget import (
    KEYWORD_TEXT_BUDGET,
    QUERY_TEXT_BUDGET,
    normalize_required_text,
    validate_text_budget,
)

__all__ = [
    "UNSET",
    "HybridRetrievalConfig",
    "HybridRetrievalDescriptor",
    "HybridRetrievalStore",
    "LoopBoundLock",
    "RetrievalSource",
    "UpdateField",
]

UNSET: Final[object] = object()
"""更新字段的「未提供」哨兵：``None`` 表示显式清空，``UNSET`` 表示不修改。"""

type EmbedTextCallable = Callable[[str], Awaitable[list[float]]]
"""外部向量化适配器：一次文本前向调用。"""

type ExpectedDimensionReader = Callable[[], int | None]
"""期望向量维度读取器：返回 ``None`` 表示跳过维度核对。"""

type RetrievalSource = Literal["keyword", "vector"]
"""检索命中来源：关键词层或向量层（结果模型必须据此标记来源）。"""

type HitBuilder = Callable[[Mapping[str, Any], RetrievalSource], Any]
"""检索结果映射器：``(数据库行, 来源) -> 结果模型``；结果模型必须暴露 ``id``。"""

type ListFilterBuilder = Callable[[str | None, object | None], tuple[str, list[object]]]
"""列表过滤条件构造器：``(文本查询, 分类) -> (WHERE 子句, 参数)``。"""

_EMPTY_PROJECTION_MESSAGE = "检索投影不能为空"


class HybridRetrievalConfig(Protocol):
    """共享检索模块需要的最小动态配置面。

    ``komari_knowledge`` / ``komari_help`` 的强类型配置 Schema 与测试替身
    都可以结构化满足本协议。
    """

    total_limit: int
    layer1_limit: int
    layer2_limit: int
    similarity_threshold: float
    query_rewrite_rules: dict[str, str]


@dataclass(frozen=True, slots=True)
class UpdateField:
    """可更新列及其规范化规则。

    ``reembed`` 为真表示该列参与向量编码文本，任一此类列变更都会在释放
    数据库连接后重新计算向量。
    """

    column: str
    normalize: Callable[[object], object]
    reembed: bool = False


@dataclass(frozen=True, slots=True)
class HybridRetrievalDescriptor:
    """表级差异描述：共享模块唯一需要知道的表结构事实。

    投影与排序子句是可信常量，直接拼进 SQL；过滤条件必须通过 ``$n`` 参数
    绑定用户输入（``build_list_filter`` 只返回子句与参数，不拼接取值）。
    """

    table_name: str
    index_name: str
    dimension_label: str
    keyword_entries_loader: KeywordIndexLoader
    keyword_matcher: Callable[[KeywordIndexEntries, str], set[int]]
    hit_projection: str
    hit_order_clause: str
    build_hit: HitBuilder
    list_projection: str
    build_list_entry: Callable[[Mapping[str, Any]], Any]
    build_list_filter: ListFilterBuilder
    update_fields: tuple[UpdateField, ...]
    build_update_embedding_text: Callable[[Mapping[str, Any]], str]
    update_conflict_message: str
    max_update_attempts: int = 5

    def __post_init__(self) -> None:
        for projection in (self.hit_projection, self.list_projection):
            if not projection.strip():
                raise ValueError(_EMPTY_PROJECTION_MESSAGE)


def _query_fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


class LoopBoundLock:
    """绑定当前事件循环懒创建的单飞锁。

    ``asyncio.Lock`` 绑定它创建时的事件循环；进程级全局状态会被多个事件
    循环（测试、重建循环的运行期）复用，因此换循环时重建锁实例，绝不把
    失效的锁交给新的循环。调用方只通过 :meth:`get` 取得当前循环的锁。
    """

    __slots__ = ("_lock", "_loop")

    def __init__(self) -> None:
        self._lock: asyncio.Lock | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def get(self) -> asyncio.Lock:
        """返回当前运行循环的锁（首次访问或换循环时重建）。"""
        loop = asyncio.get_running_loop()
        if self._lock is None or self._loop is not loop:
            self._lock = asyncio.Lock()
            self._loop = loop
        return self._lock


class HybridRetrievalStore:
    """混合向量与关键词检索的共享存储深模块。"""

    def __init__(
        self,
        *,
        descriptor: HybridRetrievalDescriptor,
        embed: EmbedTextCallable,
        config_reader: Callable[[], HybridRetrievalConfig],
        expected_dimension_reader: ExpectedDimensionReader | None = None,
        pool: Any = None,
        logger: logging.Logger | None = None,
    ) -> None:
        """装配共享检索存储。

        Args:
            descriptor: 表级差异描述。
            embed: 外部向量化适配器（禁止在此实现内部缓存或重试策略）。
            config_reader: 动态配置读取器（同步读取，返回当前配置快照）。
            expected_dimension_reader: 期望向量维度读取器；缺省表示不核对维度。
            pool: 连接池；缺省时初始化阶段解析共享 ORM 连接池（调用方所有）。
            logger: 诊断日志器；缺省按模块名创建。
        """
        self._descriptor = descriptor
        self._embed = embed
        self._config_reader = config_reader
        self._expected_dimension_reader = expected_dimension_reader
        self._injected_pool = pool
        self._pool = pool
        self._logger = logger or logging.getLogger(
            f"{__name__}.{descriptor.index_name}"
        )
        self._keyword_index = VersionedKeywordIndex(descriptor.index_name)
        self._initialize_lock = LoopBoundLock()
        self._initialized = False

    @property
    def initialized(self) -> bool:
        """存储是否已完成单飞初始化。"""
        return self._initialized

    @property
    def pool(self) -> Any:
        """已就绪的连接池（供各插件执行自身表级专属 SQL）。

        连接池所有权仍属调用方：本模块不关闭也不 dispose 它。
        """
        return self._require_pool()

    async def initialize(self) -> None:
        """单飞初始化：核对向量维度并预热关键词索引。"""
        async with self._initialize_lock.get():
            if self._initialized:
                return
            await self._initialize_once()

    async def close(self) -> None:
        """释放自有引用并清空关键词索引快照。

        连接池归调用方所有：这里绝不 ``close()`` / dispose 注入的连接池，
        只清空本模块自己的索引快照与就绪标志，供随后重新初始化。
        """
        await self._keyword_index.reset()
        self._initialized = False
        self._pool = None

    async def rebuild_keyword_index(self) -> None:
        """按版本戳立刻重建关键词索引（写入后的既有刷新语义）。"""
        pool = self._require_pool()
        rebuilt = await self._keyword_index.rebuild(
            pool,
            self._descriptor.keyword_entries_loader,
        )
        if rebuilt:
            self._logger.info(
                "关键词索引构建完成: index=%s entries=%d",
                self._descriptor.index_name,
                len(self._keyword_index.entries),
            )

    async def search(
        self,
        query: str,
        limit: int | None = None,
        query_vec: list[float] | None = None,
        *,
        embedding_guard: Callable[[], bool] | None = None,
        raw_query: bool = False,
    ) -> list[Any]:
        """两层混合检索：关键词层优先，向量层在剩余预算内补漏。

        Args:
            query: 用户查询文本。
            limit: 最大返回数量，``None`` 使用配置默认值；``<= 0`` 立即早退。
            query_vec: 预先计算好的查询向量，提供时跳过即时向量化。
            embedding_guard: 仅在需要即时生成查询向量时调用的同步准入回调；
                返回 ``False`` 或抛出普通异常时跳过向量层（失败关闭）。
            raw_query: 为真时跳过查询改写规则，仅使用调用方原文。

        Returns:
            混合检索结果（保持关键词在前、向量补漏在后的既有顺序）。
        """
        if not query or not query.strip():
            return []
        original_input = query
        query = normalize_required_text(
            query,
            label="查询文本",
            budget=QUERY_TEXT_BUDGET,
        )
        if query != original_input:
            query_vec = None

        self._require_pool()
        config = self._config_reader()
        if limit is None:
            limit = config.total_limit
        if not isinstance(limit, int):
            msg = "limit should be int"
            raise TypeError(msg)
        if limit <= 0:
            return []

        original_query = query
        if not raw_query:
            query = self._rewrite_query(query)
            validate_text_budget(
                query,
                label="改写后查询文本",
                budget=QUERY_TEXT_BUDGET,
            )
            if query != original_query:
                self._logger.info(
                    "查询已重写: original_chars=%d rewritten_chars=%d query_hash=%s",
                    len(original_query),
                    len(query),
                    _query_fingerprint(query),
                )
                if query_vec is not None:
                    self._logger.debug(
                        "查询文本已改写，丢弃预生成向量并使用新查询重算"
                    )
                    query_vec = None

        results: list[Any] = []
        seen_ids: set[int] = set()

        keyword_limit = min(limit, config.layer1_limit)
        keyword_hits: list[Any] = (
            await self._layer1_keyword_search(query, keyword_limit)
            if keyword_limit > 0
            else []
        )
        for hit in keyword_hits:
            if hit.id not in seen_ids:
                results.append(hit)
                seen_ids.add(hit.id)

        vector_hits: list[Any] = []
        vector_limit = min(
            config.layer2_limit,
            max(0, limit - len(results)),
        )
        if vector_limit > 0:
            vector_hits = await self._layer2_vector_search(
                query,
                vector_limit,
                seen_ids,
                query_vec=query_vec,
                embedding_guard=embedding_guard,
            )
            for hit in vector_hits:
                if hit.id in seen_ids:
                    continue
                results.append(hit)
                seen_ids.add(hit.id)

        self._logger.debug(
            "检索完成: query_hash=%s 关键词命中 %d 条，向量补充 %d 条",
            _query_fingerprint(query),
            len(keyword_hits),
            len(vector_hits),
        )

        return results

    async def _layer1_keyword_search(self, query: str, limit: int) -> list[Any]:
        """第一层：版本化关键词索引匹配后回表取投影。"""
        await self._ensure_keyword_index_fresh()
        if not self._keyword_index.loaded or self._pool is None:
            return []

        matched_ids = self._descriptor.keyword_matcher(
            self._keyword_index.entries,
            query,
        )
        if not matched_ids:
            return []

        descriptor = self._descriptor
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT {descriptor.hit_projection}
                FROM {descriptor.table_name}
                WHERE id = ANY($1){self._order_suffix()}
                LIMIT $2
                """,
                list(matched_ids),
                limit,
            )
        return [self._descriptor.build_hit(dict(row), "keyword") for row in rows]

    async def _layer2_vector_search(
        self,
        query: str,
        limit: int,
        exclude_ids: set[int],
        *,
        query_vec: list[float] | None = None,
        embedding_guard: Callable[[], bool] | None = None,
    ) -> list[Any]:
        """第二层：pgvector 余弦相似度补漏，按配置阈值过滤。"""
        if self._pool is None:
            return []

        config = self._config_reader()
        if query_vec is None:
            # 准入只保护紧随其后的 embedding 效果；已提供的 query_vec
            # 不需要生成向量，因此无需调用 guard。
            if embedding_guard is not None:
                try:
                    admitted = embedding_guard()
                except Exception:
                    return []
                if not admitted:
                    return []
            query_vec = await self._embed(query)

        descriptor = self._descriptor
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT
                    {descriptor.hit_projection},
                    1 - (embedding <=> $1::vector) as similarity
                FROM {descriptor.table_name}
                WHERE
                    embedding IS NOT NULL
                    AND id != ALL($2)
                ORDER BY embedding <=> $1::vector
                LIMIT $3
                """,
                str(query_vec),
                list(exclude_ids) if exclude_ids else [-1],
                limit,
            )

        return [
            self._descriptor.build_hit(dict(row), "vector")
            for row in rows
            if row["similarity"] >= config.similarity_threshold
        ]

    async def update_row(self, row_id: int, /, **fields: object) -> bool:
        """安全更新单行：释放连接后向量化，再按 ``xmin::text`` 乐观并发提交。

        快照读取与条件更新各占用一次短暂连接租约；外部向量化发生在两次
        租约之间，因此不会在等待远端 HTTP 响应时占用共享连接池。

        Args:
            row_id: 目标行主键。
            **fields: 描述符声明的可更新列；``UNSET`` 表示不修改。

        Returns:
            行存在且提交成功返回 ``True``；行不存在或已被删除返回 ``False``。

        Raises:
            ValueError: 一个字段都未提供。
            TypeError: 提供了描述符未声明的列。
            RuntimeError: 并发冲突重试次数耗尽。
        """
        pool = self._require_pool()
        descriptor = self._descriptor

        declared = {field.column: field for field in descriptor.update_fields}
        unknown = sorted(set(fields) - set(declared))
        if unknown:
            msg = f"未声明的可更新列: {', '.join(unknown)}"
            raise TypeError(msg)
        if all(value is UNSET for value in fields.values()):
            msg = "至少提供一个要更新的字段"
            raise ValueError(msg)

        normalized: dict[str, object] = {}
        reembed = False
        for column, value in fields.items():
            if value is UNSET:
                continue
            field = declared[column]
            normalized[column] = field.normalize(value)
            reembed = reembed or field.reembed

        snapshot_columns = ", ".join(declared)
        for _attempt in range(descriptor.max_update_attempts):
            async with pool.acquire() as conn:
                row = await conn.fetchrow(
                    f"""
                    SELECT
                        {snapshot_columns},
                        xmin::text AS row_version
                    FROM {descriptor.table_name}
                    WHERE id = $1
                    """,
                    row_id,
                )
            if row is None:
                return False

            fragments: list[str] = []
            params: list[object] = []
            param_idx = 3
            for column, value in normalized.items():
                fragments.append(f"{column} = ${param_idx}")
                params.append(value)
                param_idx += 1

            if reembed:
                # embedding 属于外部网络调用，必须在释放数据库连接后执行。
                merged = {**dict(row), **normalized}
                embedding = await self._embed(
                    descriptor.build_update_embedding_text(merged)
                )
                fragments.append(f"embedding = ${param_idx}")
                params.append(str(embedding))
                param_idx += 1

            fragments.append("updated_at = CURRENT_TIMESTAMP")
            async with pool.acquire() as conn:
                updated_id = await conn.fetchval(
                    f"""
                    UPDATE {descriptor.table_name}
                    SET {", ".join(fragments)}
                    WHERE id = $1
                      AND xmin::text = $2
                    RETURNING id
                    """,
                    row_id,
                    str(row["row_version"]),
                    *params,
                )
            if updated_id is not None:
                await self.rebuild_keyword_index()
                return True

        raise RuntimeError(descriptor.update_conflict_message)

    async def list_page(
        self,
        *,
        limit: int,
        offset: int,
        query: str | None = None,
        category: object | None = None,
    ) -> tuple[list[Any], int]:
        """分页列表查询（过滤条件与投影由表级描述符提供）。

        Returns:
            ``(当前页条目, 满足过滤条件的总数)``。
        """
        pool = self._require_pool()
        descriptor = self._descriptor
        where_clause, params = descriptor.build_list_filter(query, category)
        where_sql = f" {where_clause}" if where_clause else ""
        count_sql = f"SELECT COUNT(*) FROM {descriptor.table_name}{where_sql}"
        page_sql = (
            f"SELECT {descriptor.list_projection} FROM {descriptor.table_name}"
            f"{where_sql} ORDER BY created_at DESC "
            f"LIMIT ${len(params) + 1} OFFSET ${len(params) + 2}"
        )

        async with pool.acquire() as conn:
            total = await conn.fetchval(count_sql, *params)
            rows = await conn.fetch(page_sql, *params, limit, offset)

        entries = [descriptor.build_list_entry(dict(row)) for row in rows]
        return entries, int(total)

    async def embed_text(self, text: str) -> list[float]:
        """使用注入的向量化适配器生成文本向量（供领域写入路径复用）。"""
        return await self._embed(text)

    async def get_by_id(self, row_id: int) -> Any | None:
        """按主键读取单行列表投影并在缺失时返回 ``None``。

        投影必须与 :meth:`list_page` 一致（同一 ``list_projection``），因此
        读取结果与分页条目使用同一个映射器，不产生第二份字段清单。
        """
        pool = self._require_pool()
        descriptor = self._descriptor
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"""
                SELECT {descriptor.list_projection}
                FROM {descriptor.table_name}
                WHERE id = $1
                """,
                row_id,
            )
        if row is None:
            return None
        return descriptor.build_list_entry(dict(row))

    async def delete_by_id(self, row_id: int) -> bool:
        """按主键删除单行并在删除后重建关键词索引。

        Returns:
            行存在且被删除返回 ``True``；行不存在返回 ``False``。
        """
        pool = self._require_pool()
        async with pool.acquire() as conn:
            deleted_id = await conn.fetchval(
                f"DELETE FROM {self._descriptor.table_name} "
                "WHERE id = $1 RETURNING id",
                row_id,
            )
        if deleted_id is None:
            return False
        await self.rebuild_keyword_index()
        return True

    async def search_by_keyword(self, keyword: str) -> list[Any]:
        """按关键词精确查询（版本化索引精确键命中后回表取投影）。"""
        if not keyword.strip():
            return []
        keyword = normalize_required_text(
            keyword,
            label="关键词查询",
            budget=KEYWORD_TEXT_BUDGET,
        )
        await self._ensure_keyword_index_fresh()
        if not self._keyword_index.loaded:
            return []

        matched_ids = self._keyword_index.entries.get(keyword.lower())
        if not matched_ids or self._pool is None:
            return []

        async with self._pool.acquire() as conn:
            rows = await conn.fetch(self._id_lookup_statement(), list(matched_ids))
        return [self._descriptor.build_hit(dict(row), "keyword") for row in rows]

    async def _ensure_keyword_index_fresh(self) -> None:
        """按版本戳刷新其他 worker 已修改的索引。"""
        if self._pool is None:
            return
        await self._keyword_index.ensure_fresh(
            self._pool,
            self._descriptor.keyword_entries_loader,
        )

    def _order_suffix(self) -> str:
        order_clause = self._descriptor.hit_order_clause.strip()
        return f" {order_clause}" if order_clause else ""

    def _id_lookup_statement(self) -> str:
        descriptor = self._descriptor
        return (
            f"SELECT {descriptor.hit_projection} FROM {descriptor.table_name} "
            f"WHERE id = ANY($1){self._order_suffix()}"
        )

    async def _initialize_once(self) -> None:
        self._logger.info(
            "[HybridRetrieval] 正在初始化检索存储: table=%s",
            self._descriptor.table_name,
        )
        try:
            self._config_reader()
            if self._pool is None:
                self._pool = self._injected_pool or get_shared_orm_connection_pool()
            await ensure_vector_column_dimension(
                self._pool,
                table_name=self._descriptor.table_name,
                column_name="embedding",
                expected_dimension=self._resolve_expected_dimension(),
                label=self._descriptor.dimension_label,
            )
            await self.rebuild_keyword_index()
            self._initialized = True
        except Exception:
            try:
                await self.close()
            except Exception:
                self._logger.exception("[HybridRetrieval] 初始化失败后的清理失败")
            raise

    def _resolve_expected_dimension(self) -> int | None:
        if self._expected_dimension_reader is None:
            return None
        expected = self._expected_dimension_reader()
        if expected is not None and not isinstance(expected, int):
            msg = f"向量维度读取器返回了无效维度类型: {type(expected)!r}"
            raise TypeError(msg)
        return expected

    def _require_pool(self) -> Any:
        if self._pool is None:
            msg = "数据库连接池未初始化，请先调用 initialize()"
            raise RuntimeError(msg)
        return self._pool

    def _rewrite_query(self, query: str) -> str:
        rules = self._config_reader().query_rewrite_rules
        rewritten = query
        for old, new in rules.items():
            rewritten = rewritten.replace(old, new)
        return rewritten
