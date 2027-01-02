"""共享混合检索深模块的测试替身（假连接池、探针表描述符、嵌入替身）。

本模块只提供测试用实现：``FakePool`` 按语句种类路由到测试预置结果并
记录租约与语句，``PROBE_DESCRIPTOR`` 描述一张虚构的探针表，用于验证
共享模块的公开构造与公开行为，不依赖任何真实数据库；
``RecordingEmbeddingService`` / ``deterministic_vector`` 是两个插件无数据库
测试共用的同一份嵌入替身（知识库与帮助不再各自维护副本）。
"""

from __future__ import annotations

import hashlib
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from komari_bot.db.hybrid_retrieval import (
    HybridRetrievalDescriptor,
    UpdateField,
)
from komari_bot.llm.content_budget import (
    CONTENT_TEXT_BUDGET,
    NOTES_TEXT_BUDGET,
    normalize_optional_text,
    normalize_required_text,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence

EMBEDDING_DIMENSION = 3
"""知识库 / 帮助无数据库测试使用的确定性向量维度。"""


def deterministic_vector(text: str, dimension: int = EMBEDDING_DIMENSION) -> list[float]:
    """按输入文本确定性生成测试向量。"""
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    return [digest[index % len(digest)] / 255.0 for index in range(dimension)]


class RecordingEmbeddingService:
    """同时充当嵌入适配器与独立嵌入服务的测试替身。

    只替换远程 embedding 端口：每次调用都被记录（可选回调在调用时观察
    调用方是否仍持有数据库连接），向量由 :func:`deterministic_vector` 生成。
    """

    def __init__(
        self,
        *,
        dimension: int = EMBEDDING_DIMENSION,
        on_embed: "Callable[[str], Awaitable[None]] | None" = None,
    ) -> None:
        self.config = SimpleNamespace(embedding_dimension=dimension)
        self.embed_calls: list[str] = []
        self.cleaned = False
        self.on_embed = on_embed

    async def embed(self, text: str) -> list[float]:
        self.embed_calls.append(text)
        if self.on_embed is not None:
            await self.on_embed(text)
        return deterministic_vector(text, int(self.config.embedding_dimension))

    async def cleanup(self) -> None:
        self.cleaned = True


PROBE_TABLE = "komari_probe_entries"
PROBE_INDEX = "komari_probe_entries"
PROBE_DIMENSION = 3

_INDEX_VERSION_MARKER = "komari_search_index_versions"
_VECTOR_TYPE_MARKER = "pg_attribute"
_VECTOR_SEARCH_MARKER = "embedding <=>"
_SNAPSHOT_MARKER = "xmin::text"
_UPDATE_MARKER = "UPDATE "
_COUNT_MARKER = "COUNT(*)"
_KEYWORD_LOOKUP_MARKER = "id = ANY($1)"


@dataclass(frozen=True, slots=True)
class ProbeHit:
    """探针表的检索结果模型。"""

    id: int
    content: str
    similarity: float
    source: str


@dataclass(frozen=True, slots=True)
class ProbeEntry:
    """探针表的列表条目模型。"""

    id: int
    content: str
    notes: str | None


def probe_vector(text: str) -> list[float]:
    """按输入文本确定性生成探针向量。"""
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    return [digest[index] / 255.0 for index in range(PROBE_DIMENSION)]

def build_probe_keyword_entries(
    rows: "Sequence[Mapping[str, Any]]",
) -> dict[str, set[int]]:
    """把探针表行转换为关键词索引条目（关键词原文小写）。"""
    entries: dict[str, set[int]] = {}
    for row in rows:
        entry_id = int(row["id"])
        for keyword in list(row.get("keywords") or []):
            entries.setdefault(str(keyword).lower(), set()).add(entry_id)
    return entries


async def load_probe_keyword_entries(conn: Any) -> dict[str, set[int]]:
    """探针表的关键词索引加载器。"""
    rows = await conn.fetch(f"SELECT id, keywords FROM {PROBE_TABLE}")
    return build_probe_keyword_entries(rows)


def match_probe_keywords(
    entries: "Mapping[str, frozenset[int]]",
    query: str,
) -> set[int]:
    """探针表的第一层匹配：索引关键词是整段查询的子串。"""
    query_lower = query.lower()
    matched: set[int] = set()
    for keyword, entry_ids in entries.items():
        if keyword in query_lower:
            matched.update(entry_ids)
    return matched


def build_probe_hit(row: "Mapping[str, Any]", source: str) -> ProbeHit:
    """把探针表行映射为检索结果。"""
    return ProbeHit(
        id=int(row["id"]),
        content=str(row["content"]),
        similarity=1.0 if source == "keyword" else float(row["similarity"]),
        source=source,
    )


def build_probe_entry(row: "Mapping[str, Any]") -> ProbeEntry:
    """把探针表行映射为列表条目。"""
    return ProbeEntry(
        id=int(row["id"]),
        content=str(row["content"]),
        notes=row.get("notes"),
    )


def _normalize_probe_content(value: object) -> object:
    assert isinstance(value, str), "content 更新值必须是字符串"
    return normalize_required_text(
        value,
        label="探针内容",
        budget=CONTENT_TEXT_BUDGET,
    )


def _normalize_probe_notes(value: object) -> object:
    assert value is None or isinstance(value, str), "notes 更新值必须是字符串或 None"
    return normalize_optional_text(
        value,
        label="探针备注",
        budget=NOTES_TEXT_BUDGET,
    )


def _probe_list_filter(
    query: str | None,
    category: object | None,
) -> tuple[str, list[object]]:
    conditions: list[str] = []
    params: list[object] = []
    if query:
        conditions.append(f"content ILIKE ${len(params) + 1}")
        params.append(f"%{query}%")
    if category is not None:
        conditions.append(f"category = ${len(params) + 1}")
        params.append(category)
    if not conditions:
        return ("", params)
    return (f"WHERE {' AND '.join(conditions)}", params)


PROBE_DESCRIPTOR = HybridRetrievalDescriptor(
    table_name=PROBE_TABLE,
    index_name=PROBE_INDEX,
    dimension_label="KomariProbe",
    keyword_entries_loader=load_probe_keyword_entries,
    keyword_matcher=match_probe_keywords,
    hit_projection="id, content",
    hit_order_clause="",
    build_hit=build_probe_hit,
    list_projection="id, content, notes",
    build_list_entry=build_probe_entry,
    build_list_filter=_probe_list_filter,
    update_fields=(
        UpdateField(
            column="content",
            normalize=_normalize_probe_content,
            reembed=True,
        ),
        UpdateField(column="notes", normalize=_normalize_probe_notes),
    ),
    build_update_embedding_text=lambda row: str(row["content"]),
    update_conflict_message="探针条目被并发修改次数过多，请稍后重试",
)


@dataclass
class ProbeConfig:
    """探针配置（结构化满足共享模块的配置协议）。"""

    total_limit: int = 5
    layer1_limit: int = 3
    layer2_limit: int = 2
    similarity_threshold: float = 0.5
    query_rewrite_rules: dict[str, str] = field(default_factory=dict)


class FakePool:
    """按语句种类返回预置结果的连接池替身，并记录租约与语句。"""

    def __init__(
        self,
        *,
        index_version: int = 0,
        keyword_index_rows: "Sequence[Mapping[str, Any]] | None" = None,
        keyword_rows: "Sequence[Mapping[str, Any]] | None" = None,
        vector_rows: "Sequence[Mapping[str, Any]] | None" = None,
        snapshot_rows: "Sequence[Mapping[str, Any] | None] | None" = None,
        update_results: "Sequence[object] | None" = None,
        list_total: int = 0,
        list_rows: "Sequence[Mapping[str, Any]] | None" = None,
        vector_type: str | None = f"vector({PROBE_DIMENSION})",
        on_version_check: "Callable[[], None] | None" = None,
        statement_results: "Mapping[str, Any] | None" = None,
    ) -> None:
        self.index_version = index_version
        self.keyword_index_rows: list[Any] = list(keyword_index_rows or [])
        self.keyword_rows: list[Any] = list(keyword_rows or [])
        self.vector_rows: list[Any] = list(vector_rows or [])
        self.snapshot_rows: list[Any] = list(snapshot_rows or [])
        self.update_results: list[Any] = list(update_results or [])
        self.list_total = list_total
        self.list_rows: list[Any] = list(list_rows or [])
        self.vector_type = vector_type
        self.on_version_check = on_version_check
        self.statement_results = dict(statement_results or {})

        self.statements: list[tuple[str, tuple[object, ...]]] = []
        self.active_leases = 0
        self.peak_leases = 0
        self.acquired = 0
        self.closed = False

    async def close(self) -> None:
        self.closed = True

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator["FakeConnection"]:
        self.active_leases += 1
        self.acquired += 1
        self.peak_leases = max(self.peak_leases, self.active_leases)
        try:
            yield FakeConnection(self)
        finally:
            self.active_leases -= 1

    def _record(self, statement: str, args: "Sequence[object]") -> None:
        self.statements.append((" ".join(statement.split()), tuple(args)))

    @staticmethod
    def _next(pool: list[Any], fallback: Any) -> Any:
        if not pool:
            return fallback
        return pool.pop(0)

    async def _dispatch(
        self,
        method: str,
        statement: str,
        args: "Sequence[object]",
    ) -> Any:
        self._record(statement, args)
        return self._resolve(method, statement)

    def _resolve(self, method: str, statement: str) -> Any:
        value: Any = None
        for marker, result in self.statement_results.items():
            if marker in statement:
                return result
        if _INDEX_VERSION_MARKER in statement:
            if self.on_version_check is not None:
                self.on_version_check()
            value = self.index_version
        elif _VECTOR_TYPE_MARKER in statement:
            value = (
                None if self.vector_type is None else {"data_type": self.vector_type}
            )
        elif method == "fetch":
            value = self._resolve_fetch(statement)
        elif method == "fetchrow" and _SNAPSHOT_MARKER in statement:
            value = self._next(self.snapshot_rows, None)
        elif method == "fetchval" and _COUNT_MARKER in statement:
            value = self.list_total
        elif method in {"fetchval", "execute"} and _UPDATE_MARKER in statement:
            value = self._next(self.update_results, None)
        return value

    def _resolve_fetch(self, statement: str) -> list[Any]:
        if _VECTOR_SEARCH_MARKER in statement:
            return list(self.vector_rows)
        if _KEYWORD_LOOKUP_MARKER in statement:
            return list(self.keyword_rows)
        if "OFFSET" in statement:
            return list(self.list_rows)
        # 兜底：关键词索引加载器（各表 WHERE 条件不同，不按表名匹配）。
        return list(self.keyword_index_rows)

    @property
    def version_polls(self) -> int:
        return sum(
            1 for statement, _ in self.statements if _INDEX_VERSION_MARKER in statement
        )

    @property
    def update_statements(self) -> list[tuple[str, tuple[object, ...]]]:
        return [
            (statement, args)
            for statement, args in self.statements
            if _UPDATE_MARKER in statement
        ]

    @property
    def vector_queries(self) -> list[tuple[str, tuple[object, ...]]]:
        return [
            (statement, args)
            for statement, args in self.statements
            if _VECTOR_SEARCH_MARKER in statement
        ]


class FakeConnection:
    """仅实现共享模块用到的 asyncpg 连接方法子集。"""

    def __init__(self, pool: FakePool) -> None:
        self.pool = pool

    async def fetch(self, statement: str, *args: object) -> list[Any]:
        result = await self.pool._dispatch("fetch", statement, args)
        return list(result or [])

    async def fetchrow(self, statement: str, *args: object) -> Any:
        return await self.pool._dispatch("fetchrow", statement, args)

    async def fetchval(self, statement: str, *args: object) -> Any:
        return await self.pool._dispatch("fetchval", statement, args)

    async def execute(self, statement: str, *args: object) -> Any:
        return await self.pool._dispatch("execute", statement, args)

    @asynccontextmanager
    async def transaction(self, **_kwargs: object) -> AsyncIterator[None]:
        yield None
