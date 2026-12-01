"""托管向量表启动前自动同步模块与 CLI 入口。

负责在容器 prestart（``python -m komari_bot.db.vector_sync``）与
``embedding_provider`` 启动兜底阶段，无条件核对并同步 ``komari_knowledge`` 与
``komari_help`` 的向量列维度、索引类型及既有记录向量：

1. 状态表 ``komari_vector_index_state`` 与实际表结构完全一致时零 API 调用跳过；
2. 业务表无记录时在单事务内零 API 调用对齐列维度、索引与状态表；
3. 需要重写向量时先发单条探针，再分批调用 ``embed_batch`` 算完全部向量，
   全部就绪后在单事务内原子切换；任一步失败立即抛错中止而不触碰原表；
4. 1..2000 维维护 pgvector HNSW 索引；2001..16000 维在 ``vectorscale``
   可用时启用扩展并创建 DiskANN 索引，不可用时记录清晰告警并跳过索引。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from contextlib import suppress
from dataclasses import dataclass
from inspect import isawaitable
from typing import TYPE_CHECKING, Any, Literal, Protocol

from nonebot import logger

from komari_bot.config.embedding_config import (
    EMBEDDING_DIMENSION_MAX,
    EMBEDDING_DIMENSION_MIN,
    EmbeddingStartupConfig,
    load_embedding_startup_config,
    merge_embedding_config,
)
from komari_bot.db.pgvector_schema import (
    get_vector_column_dimension_from_connection,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from komari_bot.plugins.embedding_provider.config_schema import DynamicConfigSchema

PGVECTOR_HNSW_MAX_DIMENSIONS = 2000
DEFAULT_EMBED_BATCH_SIZE = 32
VECTOR_SYNC_ADVISORY_LOCK_KEY = 0x4B4F4D4152495653
PROBE_INPUT_TEXT = "komari_vector_sync_probe"

IndexKind = Literal["hnsw", "diskann", "none"]
SyncAction = Literal["skip", "align_empty", "rebuild_index_only", "recompute"]


class EmbeddingBatchClientProtocol(Protocol):
    """同步器所需的最小异步向量计算接口。"""

    async def embed(self, text: str, instruction: str = "") -> list[float]: ...

    async def embed_batch(
        self,
        texts: list[str],
        instruction: str = "",
    ) -> list[list[float]]: ...


@dataclass(frozen=True, slots=True)
class ManagedVectorTableSpec:
    """受同步器托管的业务向量表定义。"""

    table_name: str
    index_name: str
    text_columns: tuple[str, ...]

    def format_source_text(self, row: Any) -> str:
        if len(self.text_columns) == 1:
            return str(row[self.text_columns[0]] or "")
        return "\n".join(str(row[column] or "") for column in self.text_columns)


MANAGED_VECTOR_TABLES: tuple[ManagedVectorTableSpec, ...] = (
    ManagedVectorTableSpec(
        table_name="komari_knowledge",
        index_name="idx_komari_knowledge_embedding",
        text_columns=("content",),
    ),
    ManagedVectorTableSpec(
        table_name="komari_help",
        index_name="idx_komari_help_embedding",
        text_columns=("title", "content"),
    ),
)


@dataclass(frozen=True, slots=True)
class VectorIndexStateSnapshot:
    """``komari_vector_index_state`` 单行快照。"""

    table_name: str
    embedding_model: str
    embedding_dimension: int
    index_kind: str


@dataclass(frozen=True, slots=True)
class TableVectorInspection:
    """单张托管表的数据库现状检查结果。"""

    spec: ManagedVectorTableSpec
    state: VectorIndexStateSnapshot | None
    actual_dimension: int | None
    actual_index_kind: IndexKind
    existing_vector_indexes: tuple[str, ...]
    row_count: int
    null_embedding_count: int


@dataclass(frozen=True, slots=True)
class TableSyncPlan:
    """单张托管表的同步动作计划。"""

    inspection: TableVectorInspection
    action: SyncAction
    target_model: str
    target_dimension: int
    target_index_kind: IndexKind


@dataclass(frozen=True, slots=True)
class VectorSyncTableResult:
    """单张托管表的同步执行结果（含 dry-run 预览）。"""

    table_name: str
    action: SyncAction
    dry_run: bool
    previous_model: str | None
    previous_dimension: int | None
    previous_index_kind: IndexKind
    target_model: str
    target_dimension: int
    target_index_kind: IndexKind
    row_count: int
    recomputed_rows: int


def resolve_target_index_kind(
    dimension: int,
    *,
    vectorscale_available: bool,
) -> IndexKind:
    """根据目标维度与 ``vectorscale`` 可用性决定目标索引类型。"""
    if dimension < EMBEDDING_DIMENSION_MIN or dimension > EMBEDDING_DIMENSION_MAX:
        msg = f"非法 embedding 维度: {dimension}"
        raise ValueError(msg)
    if dimension <= PGVECTOR_HNSW_MAX_DIMENSIONS:
        return "hnsw"
    if vectorscale_available:
        return "diskann"
    return "none"


def build_vector_index_statements(
    spec: ManagedVectorTableSpec,
    index_kind: IndexKind,
) -> tuple[str, ...]:
    """生成重建指定向量索引所需的 SQL 语句。"""
    match index_kind:
        case "hnsw":
            return (
                f"CREATE INDEX {spec.index_name} "
                f"ON {spec.table_name} "
                "USING hnsw (embedding vector_cosine_ops) "
                "WITH (m = 16, ef_construction = 64)",
            )
        case "diskann":
            return (
                "CREATE EXTENSION IF NOT EXISTS vectorscale CASCADE",
                f"CREATE INDEX {spec.index_name} "
                f"ON {spec.table_name} "
                "USING diskann (embedding vector_cosine_ops)",
            )
        case "none":
            return ()


def plan_table_sync(
    inspection: TableVectorInspection,
    *,
    target_model: str,
    target_dimension: int,
    target_index_kind: IndexKind,
) -> TableSyncPlan:
    """根据数据库现状与目标配置计算单张托管表的同步动作。"""
    state = inspection.state
    identity_matches = (
        state is not None
        and bool(state.embedding_model)
        and state.embedding_model == target_model
        and state.embedding_dimension == target_dimension
        and inspection.actual_dimension == target_dimension
        and inspection.null_embedding_count == 0
    )
    index_matches = (
        state is not None
        and state.index_kind == target_index_kind
        and inspection.actual_index_kind == target_index_kind
    )

    if identity_matches and index_matches:
        action: SyncAction = "skip"
    elif inspection.row_count == 0:
        action = "align_empty"
    elif identity_matches:
        action = "rebuild_index_only"
    else:
        action = "recompute"

    return TableSyncPlan(
        inspection=inspection,
        action=action,
        target_model=target_model,
        target_dimension=target_dimension,
        target_index_kind=target_index_kind,
    )


def format_pgvector_literal(vector: Sequence[float]) -> str:
    """将浮点向量格式化为 pgvector 字符串字面量。"""
    return "[" + ",".join(repr(float(value)) for value in vector) + "]"


async def _is_vectorscale_available(conn: Any) -> bool:
    return bool(
        await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'vectorscale')"
        )
    )


async def _inspect_table(
    conn: Any,
    spec: ManagedVectorTableSpec,
) -> TableVectorInspection:
    table_exists = bool(
        await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", spec.table_name)
    )
    if not table_exists:
        msg = f"托管向量表不存在（请先执行迁移 upgrade head）: {spec.table_name}"
        raise RuntimeError(msg)

    actual_dimension = await get_vector_column_dimension_from_connection(
        conn,
        table_name=spec.table_name,
        column_name="embedding",
    )

    index_rows = await conn.fetch(
        """
        SELECT ix.relname AS index_name, am.amname AS access_method
        FROM pg_index idx
        JOIN pg_class tbl ON tbl.oid = idx.indrelid
        JOIN pg_namespace n ON n.oid = tbl.relnamespace
        JOIN pg_class ix ON ix.oid = idx.indexrelid
        JOIN pg_am am ON am.oid = ix.relam
        JOIN pg_attribute a ON a.attrelid = tbl.oid
          AND a.attnum = ANY(idx.indkey)
        WHERE n.nspname = current_schema()
          AND tbl.relname = $1
          AND a.attname = 'embedding'
          AND am.amname IN ('hnsw', 'diskann')
        ORDER BY CASE WHEN am.amname = 'diskann' THEN 0 ELSE 1 END, ix.relname
        """,
        spec.table_name,
    )
    existing_indexes = tuple(str(row["index_name"]) for row in index_rows)
    actual_index_kind: IndexKind = "none"
    if index_rows:
        amname = str(index_rows[0]["access_method"]).strip().lower()
        if amname == "diskann":
            actual_index_kind = "diskann"
        elif amname == "hnsw":
            actual_index_kind = "hnsw"

    state_row = await conn.fetchrow(
        """
        SELECT table_name, embedding_model, embedding_dimension, index_kind
        FROM komari_vector_index_state
        WHERE table_name = $1
        """,
        spec.table_name,
    )
    state_snapshot = (
        VectorIndexStateSnapshot(
            table_name=str(state_row["table_name"]),
            embedding_model=str(state_row["embedding_model"]),
            embedding_dimension=int(state_row["embedding_dimension"]),
            index_kind=str(state_row["index_kind"]),
        )
        if state_row is not None
        else None
    )

    counts = await conn.fetchrow(
        f"""
        SELECT
            COUNT(*) AS row_count,
            COUNT(*) FILTER (WHERE embedding IS NULL) AS null_embedding_count
        FROM {spec.table_name}
        """
    )
    row_count = int(counts["row_count"] or 0)
    null_embedding_count = int(counts["null_embedding_count"] or 0)

    return TableVectorInspection(
        spec=spec,
        state=state_snapshot,
        actual_dimension=actual_dimension,
        actual_index_kind=actual_index_kind,
        existing_vector_indexes=existing_indexes,
        row_count=row_count,
        null_embedding_count=null_embedding_count,
    )


async def _compute_table_vectors(
    conn: Any,
    plan: TableSyncPlan,
    *,
    embedding_service: EmbeddingBatchClientProtocol,
    batch_size: int,
) -> list[tuple[int, str]]:
    spec = plan.inspection.spec
    columns = ", ".join(("id", *spec.text_columns))
    rows = await conn.fetch(f"SELECT {columns} FROM {spec.table_name} ORDER BY id")
    if not rows:
        return []

    target_dimension = plan.target_dimension
    updates: list[tuple[int, str]] = []
    effective_batch_size = max(1, int(batch_size))

    for offset in range(0, len(rows), effective_batch_size):
        chunk = rows[offset : offset + effective_batch_size]
        texts = [spec.format_source_text(row) for row in chunk]
        vectors = await embedding_service.embed_batch(texts)
        if len(vectors) != len(chunk):
            msg = (
                f"{spec.table_name} 批量嵌入返回数量不匹配: "
                f"expected={len(chunk)} actual={len(vectors)}"
            )
            raise RuntimeError(msg)
        for row, vector in zip(chunk, vectors, strict=True):
            if len(vector) != target_dimension:
                msg = (
                    f"{spec.table_name} 嵌入返回维度不匹配: "
                    f"expected={target_dimension} actual={len(vector)}"
                )
                raise RuntimeError(msg)
            updates.append((int(row["id"]), format_pgvector_literal(vector)))

    return updates


async def _probe_embedding_service(
    embedding_service: EmbeddingBatchClientProtocol,
    *,
    target_dimension: int,
) -> None:
    probe_vector = await embedding_service.embed(PROBE_INPUT_TEXT)
    if len(probe_vector) != target_dimension:
        msg = (
            "Embedding 探针返回维度与 EMBEDDING_DIMENSION 不一致: "
            f"expected={target_dimension} actual={len(probe_vector)}"
        )
        raise RuntimeError(msg)


async def _apply_table_plan(
    conn: Any,
    plan: TableSyncPlan,
    *,
    recomputed_vectors: list[tuple[int, str]] | None,
) -> int:
    inspection = plan.inspection
    spec = inspection.spec

    indexes_to_drop = set(inspection.existing_vector_indexes)
    indexes_to_drop.add(spec.index_name)
    for index_name in sorted(indexes_to_drop):
        await conn.execute(f"DROP INDEX IF EXISTS {index_name}")

    if inspection.actual_dimension != plan.target_dimension:
        await conn.execute(
            f"ALTER TABLE {spec.table_name} "
            f"ALTER COLUMN embedding TYPE VECTOR({plan.target_dimension}) USING NULL"
        )

    updated_count = 0
    if plan.action == "recompute" and recomputed_vectors:
        await conn.executemany(
            f"UPDATE {spec.table_name} SET embedding = $1::vector WHERE id = $2",
            [(vec_literal, row_id) for row_id, vec_literal in recomputed_vectors],
        )
        updated_count = len(recomputed_vectors)

    if plan.target_index_kind == "none":
        logger.warning(
            "[VectorSync] {} 目标维度 {} > {} 且数据库未安装 vectorscale 扩展，"
            "跳过向量索引创建并退回顺序扫描",
            spec.table_name,
            plan.target_dimension,
            PGVECTOR_HNSW_MAX_DIMENSIONS,
        )
    else:
        for statement in build_vector_index_statements(spec, plan.target_index_kind):
            await conn.execute(statement)

    await conn.execute(
        """
        INSERT INTO komari_vector_index_state (
            table_name,
            embedding_model,
            embedding_dimension,
            index_kind,
            updated_at
        )
        VALUES ($1, $2, $3, $4, CURRENT_TIMESTAMP)
        ON CONFLICT (table_name) DO UPDATE
        SET embedding_model = EXCLUDED.embedding_model,
            embedding_dimension = EXCLUDED.embedding_dimension,
            index_kind = EXCLUDED.index_kind,
            updated_at = CURRENT_TIMESTAMP
        """,
        spec.table_name,
        plan.target_model,
        plan.target_dimension,
        plan.target_index_kind,
    )
    return updated_count


def _build_result(
    plan: TableSyncPlan,
    *,
    dry_run: bool,
    recomputed_rows: int,
) -> VectorSyncTableResult:
    inspection = plan.inspection
    state = inspection.state
    return VectorSyncTableResult(
        table_name=inspection.spec.table_name,
        action=plan.action,
        dry_run=dry_run,
        previous_model=state.embedding_model if state is not None else None,
        previous_dimension=inspection.actual_dimension,
        previous_index_kind=inspection.actual_index_kind,
        target_model=plan.target_model,
        target_dimension=plan.target_dimension,
        target_index_kind=plan.target_index_kind,
        row_count=inspection.row_count,
        recomputed_rows=recomputed_rows,
    )


async def _plan_all_tables(
    conn: Any,
    *,
    startup_config: EmbeddingStartupConfig,
    vectorscale_available_override: bool | None,
) -> list[TableSyncPlan]:
    vectorscale_available = (
        vectorscale_available_override
        if vectorscale_available_override is not None
        else await _is_vectorscale_available(conn)
    )
    target_index_kind = resolve_target_index_kind(
        startup_config.embedding_dimension,
        vectorscale_available=vectorscale_available,
    )
    plans: list[TableSyncPlan] = []
    for spec in MANAGED_VECTOR_TABLES:
        inspection = await _inspect_table(conn, spec)
        plans.append(
            plan_table_sync(
                inspection,
                target_model=startup_config.embedding_model,
                target_dimension=startup_config.embedding_dimension,
                target_index_kind=target_index_kind,
            )
        )
    return plans


async def sync_managed_vector_tables(
    *,
    pool: Any,
    startup_config: EmbeddingStartupConfig,
    embedding_service: EmbeddingBatchClientProtocol | None,
    dry_run: bool = False,
    batch_size: int = DEFAULT_EMBED_BATCH_SIZE,
    vectorscale_available_override: bool | None = None,
) -> list[VectorSyncTableResult]:
    """在 advisory lock 保护下同步 ``komari_knowledge`` 与 ``komari_help``。"""
    if dry_run:
        async with pool.acquire() as conn:
            plans = await _plan_all_tables(
                conn,
                startup_config=startup_config,
                vectorscale_available_override=vectorscale_available_override,
            )
        return [
            _build_result(plan, dry_run=True, recomputed_rows=0) for plan in plans
        ]

    async with pool.acquire() as conn:
        await conn.execute(
            "SELECT pg_advisory_lock($1)", VECTOR_SYNC_ADVISORY_LOCK_KEY
        )
        try:
            plans = await _plan_all_tables(
                conn,
                startup_config=startup_config,
                vectorscale_available_override=vectorscale_available_override,
            )

            recompute_plans = [plan for plan in plans if plan.action == "recompute"]
            computed_by_table: dict[str, list[tuple[int, str]]] = {}
            if recompute_plans:
                if embedding_service is None:
                    msg = "存在需要补算向量的业务表，但未提供 EmbeddingService"
                    raise RuntimeError(msg)
                await _probe_embedding_service(
                    embedding_service,
                    target_dimension=startup_config.embedding_dimension,
                )
                for plan in recompute_plans:
                    computed_by_table[plan.inspection.spec.table_name] = (
                        await _compute_table_vectors(
                            conn,
                            plan,
                            embedding_service=embedding_service,
                            batch_size=batch_size,
                        )
                    )

            pending_plans = [plan for plan in plans if plan.action != "skip"]
            recomputed_counts: dict[str, int] = {}
            if pending_plans:
                async with conn.transaction():
                    for plan in pending_plans:
                        table_name = plan.inspection.spec.table_name
                        recomputed_counts[table_name] = await _apply_table_plan(
                            conn,
                            plan,
                            recomputed_vectors=computed_by_table.get(table_name),
                        )

            return [
                _build_result(
                    plan,
                    dry_run=False,
                    recomputed_rows=recomputed_counts.get(
                        plan.inspection.spec.table_name, 0
                    ),
                )
                for plan in plans
            ]
        finally:
            with suppress(Exception):
                await conn.execute(
                    "SELECT pg_advisory_unlock($1)", VECTOR_SYNC_ADVISORY_LOCK_KEY
                )


async def _load_tuning_config_from_connection(conn: Any) -> DynamicConfigSchema:
    from komari_bot.plugins.embedding_provider.config_schema import DynamicConfigSchema

    table_exists = bool(
        await conn.fetchval(
            "SELECT to_regclass('komari_embedding_provider_config') IS NOT NULL"
        )
    )
    if not table_exists:
        return DynamicConfigSchema()
    row = await conn.fetchrow(
        """
        SELECT
            request_connect_timeout_seconds,
            request_read_timeout_seconds,
            request_total_timeout_seconds,
            request_retry_attempts,
            request_retry_backoff_seconds,
            response_max_bytes
        FROM komari_embedding_provider_config
        WHERE id = 1
        """
    )
    if row is None:
        return DynamicConfigSchema()
    return DynamicConfigSchema.model_validate(dict(row))


async def _dispose_shared_orm_engine_if_created() -> None:
    try:
        from nonebot_plugin_orm import get_session
    except ImportError:
        return
    try:
        session = get_session()
    except Exception:
        return
    bind = getattr(session, "bind", None)
    dispose = getattr(bind, "dispose", None)
    if callable(dispose):
        result = dispose()
        if isawaitable(result):
            await result


async def _run_cli_sync(*, dry_run: bool) -> list[VectorSyncTableResult]:
    from komari_bot.db.orm_connection import get_shared_orm_connection_pool
    from komari_bot.plugins.embedding_provider.embedding_service import EmbeddingService

    startup_config = load_embedding_startup_config()
    pool = get_shared_orm_connection_pool()
    async with pool.acquire() as conn:
        tuning_config = await _load_tuning_config_from_connection(conn)

    resolved_config = merge_embedding_config(startup_config, tuning_config)
    service = EmbeddingService(resolved_config)
    try:
        return await sync_managed_vector_tables(
            pool=pool,
            startup_config=startup_config,
            embedding_service=service,
            dry_run=dry_run,
        )
    finally:
        await service.cleanup()
        await _dispose_shared_orm_engine_if_created()


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m komari_bot.db.vector_sync",
        description="核对并同步 komari_knowledge 与 komari_help 的向量列、索引和嵌入向量。",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只预览两张托管表当前状态与预计同步动作，不调用远端嵌入接口也不修改数据库",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> None:
    """CLI 入口：初始化 ORM 与配置后执行托管向量同步。"""
    args = _parse_args(argv)

    from komari_bot.db.orm_bootstrap import _bootstrap_nonebot

    _bootstrap_nonebot()
    results = asyncio.run(_run_cli_sync(dry_run=bool(args.dry_run)))
    for result in results:
        print(  # noqa: T201
            f"[vector_sync] table={result.table_name} action={result.action} "
            f"dry_run={result.dry_run} dim={result.previous_dimension}->{result.target_dimension} "
            f"index={result.previous_index_kind}->{result.target_index_kind} "
            f"rows={result.row_count} recomputed={result.recomputed_rows}"
        )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"[vector_sync] 同步失败: {type(exc).__name__}: {exc}", file=sys.stderr)  # noqa: T201
        raise SystemExit(1) from exc
