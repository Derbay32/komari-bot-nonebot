"""将 v1.3.2 PostgreSQL 业务数据只读离线搬运至 v2.0.0（0001 基线）目标库。

本脚本不导入任何 ``komari_bot`` 运行时插件代码，直接通过源库与目标库 DSN
连接 PostgreSQL：

- 对 ``v1.3.2`` 源库全程开启 ``READ ONLY`` 事务，确保源库不被任何写入或 DDL 触碰；
- 对目标库执行 ``0001`` 单基线前置校验；
- 搬运核心业务数据：``user_favorability``（及兼容账本）、``komari_knowledge``
  （向量置空并推进序列）、``komari_user_bans``（及缓存状态与通知 outbox）、
  以及可选的 ``komari_help`` 手工条目（自动生成条目跳过，缺表时平滑跳过）；
- 不搬运旧 JSONB 配置与旧 Prompt；支持默认 ``--dry-run`` 与显式 ``--apply``，
  写入保持幂等且输出不含凭据的结构化决算报告。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import asyncpg

if TYPE_CHECKING:
    from collections.abc import Sequence

REQUIRED_BASELINE_REVISION = "0001"
TARGET_REQUIRED_TABLES: tuple[str, ...] = (
    "user_favorability",
    "user_favorability_adjustment_ledger",
    "komari_knowledge",
    "komari_user_bans",
    "komari_user_ban_cache_state",
    "komari_user_ban_notification_outbox",
    "komari_help",
)


class MigrationPreflightError(RuntimeError):
    """离线搬运前置条件不满足时抛出（错误文本不含凭据）。"""


@dataclass(slots=True)
class TableMigrationSummary:
    """单张表的搬运统计摘要。"""

    status: str
    source_rows: int = 0
    eligible_rows: int = 0
    planned_insert_rows: int = 0
    inserted_rows: int = 0
    skipped_existing_rows: int = 0
    skipped_auto_rows: int = 0
    sequence_next_value: int | None = None


def normalize_asyncpg_dsn(raw_dsn: str) -> str:
    """把 SQLAlchemy asyncpg DSN 规范化为 asyncpg 原生 PostgreSQL DSN。"""
    stripped = raw_dsn.strip()
    if stripped.startswith("postgresql+asyncpg://"):
        return "postgresql://" + stripped.removeprefix("postgresql+asyncpg://")
    if stripped.startswith("postgres+asyncpg://"):
        return "postgresql://" + stripped.removeprefix("postgres+asyncpg://")
    return stripped


def _dsn_identity(dsn: str) -> tuple[str, int, str]:
    parsed = urlparse(normalize_asyncpg_dsn(dsn))
    host = (parsed.hostname or "localhost").lower()
    port = parsed.port or 5432
    database = parsed.path.lstrip("/")
    return (host, port, database)


def _ensure_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _ensure_naive_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)


async def _table_exists(conn: asyncpg.Connection, table_name: str) -> bool:
    return bool(
        await conn.fetchval(
            "SELECT to_regclass($1) IS NOT NULL",
            f"public.{table_name}",
        )
    )


async def _table_columns(conn: asyncpg.Connection, table_name: str) -> set[str]:
    rows = await conn.fetch(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = $1",
        table_name,
    )
    return {str(row["column_name"]) for row in rows}


async def _validate_target_ready(dst_conn: asyncpg.Connection) -> None:
    if not await _table_exists(dst_conn, "alembic_version"):
        msg = "目标库未初始化 alembic_version，请先执行 0001 单基线迁移 upgrade head"
        raise MigrationPreflightError(msg)

    versions = [
        str(row["version_num"])
        for row in await dst_conn.fetch(
            "SELECT version_num FROM alembic_version ORDER BY version_num"
        )
    ]
    if versions != [REQUIRED_BASELINE_REVISION]:
        msg = (
            f"目标库 Alembic 版本必须为 {REQUIRED_BASELINE_REVISION}，"
            f"当前实际版本: {versions}"
        )
        raise MigrationPreflightError(msg)

    missing_tables = [
        table
        for table in TARGET_REQUIRED_TABLES
        if not await _table_exists(dst_conn, table)
    ]
    if missing_tables:
        msg = f"目标库缺少 0001 基线必需表: {', '.join(missing_tables)}"
        raise MigrationPreflightError(msg)


async def _sync_serial_sequence(
    conn: asyncpg.Connection,
    table_name: str,
) -> int:
    seq_name = await conn.fetchval(
        "SELECT pg_get_serial_sequence($1, 'id')",
        f"public.{table_name}",
    )
    if not seq_name:
        msg = f"目标表 {table_name} 缺少 id 序列"
        raise RuntimeError(msg)

    max_id = await conn.fetchval(f"SELECT MAX(id) FROM {table_name}")
    if max_id is None:
        await conn.execute("SELECT setval($1, 1, false)", seq_name)
        return 1
    await conn.execute("SELECT setval($1, $2, true)", seq_name, int(max_id))
    return int(max_id) + 1


async def _migrate_user_favorability(
    src_conn: asyncpg.Connection,
    dst_conn: asyncpg.Connection,
    *,
    apply: bool,
) -> TableMigrationSummary:
    table = "user_favorability"
    if not await _table_exists(src_conn, table):
        return TableMigrationSummary(status="skipped_missing_source_table")

    cols = await _table_columns(src_conn, table)
    if not {"user_id", "favorability"}.issubset(cols):
        return TableMigrationSummary(status="skipped_incompatible_schema")

    updated_expr = "updated_at" if "updated_at" in cols else "CURRENT_TIMESTAMP"
    rows = await src_conn.fetch(
        f"SELECT user_id, favorability, {updated_expr} AS updated_at "
        f"FROM {table} ORDER BY user_id"
    )
    existing_ids = {
        str(row["user_id"])
        for row in await dst_conn.fetch(f"SELECT user_id FROM {table}")
    }
    to_insert = [row for row in rows if str(row["user_id"]) not in existing_ids]

    inserted = 0
    if apply and to_insert:
        for row in to_insert:
            result = await dst_conn.fetchval(
                "INSERT INTO user_favorability (user_id, favorability, updated_at) "
                "VALUES ($1, $2, $3) "
                "ON CONFLICT (user_id) DO NOTHING "
                "RETURNING user_id",
                str(row["user_id"]),
                int(row["favorability"]),
                _ensure_utc(row["updated_at"]),
            )
            if result is not None:
                inserted += 1

    return TableMigrationSummary(
        status="migrated" if apply else "dry_run_ready",
        source_rows=len(rows),
        eligible_rows=len(rows),
        planned_insert_rows=len(to_insert),
        inserted_rows=inserted,
        skipped_existing_rows=len(rows) - len(to_insert),
    )


async def _migrate_favorability_ledger(
    src_conn: asyncpg.Connection,
    dst_conn: asyncpg.Connection,
    *,
    apply: bool,
) -> TableMigrationSummary:
    table = "user_favorability_adjustment_ledger"
    if not await _table_exists(src_conn, table):
        return TableMigrationSummary(status="skipped_missing_source_table")

    required = {
        "operation_id",
        "user_id",
        "requested_delta",
        "before_value",
        "after_value",
        "result_updated_at",
        "created_at",
    }
    cols = await _table_columns(src_conn, table)
    if not required.issubset(cols):
        return TableMigrationSummary(status="skipped_incompatible_schema")

    rows = await src_conn.fetch(
        "SELECT operation_id, user_id, requested_delta, before_value, "
        "after_value, result_updated_at, created_at "
        f"FROM {table} ORDER BY created_at, operation_id"
    )
    existing_ids = {
        str(row["operation_id"])
        for row in await dst_conn.fetch(f"SELECT operation_id FROM {table}")
    }
    to_insert = [row for row in rows if str(row["operation_id"]) not in existing_ids]

    inserted = 0
    if apply and to_insert:
        for row in to_insert:
            result = await dst_conn.fetchval(
                "INSERT INTO user_favorability_adjustment_ledger ("
                "    operation_id, user_id, requested_delta, before_value, "
                "    after_value, result_updated_at, created_at"
                ") VALUES ($1, $2, $3, $4, $5, $6, $7) "
                "ON CONFLICT (operation_id) DO NOTHING "
                "RETURNING operation_id",
                str(row["operation_id"]),
                str(row["user_id"]),
                int(row["requested_delta"]),
                row["before_value"],
                row["after_value"],
                _ensure_utc(row["result_updated_at"]),
                _ensure_utc(row["created_at"]),
            )
            if result is not None:
                inserted += 1

    return TableMigrationSummary(
        status="migrated" if apply else "dry_run_ready",
        source_rows=len(rows),
        eligible_rows=len(rows),
        planned_insert_rows=len(to_insert),
        inserted_rows=inserted,
        skipped_existing_rows=len(rows) - len(to_insert),
    )


async def _migrate_knowledge(
    src_conn: asyncpg.Connection,
    dst_conn: asyncpg.Connection,
    *,
    apply: bool,
) -> TableMigrationSummary:
    table = "komari_knowledge"
    if not await _table_exists(src_conn, table):
        return TableMigrationSummary(status="skipped_missing_source_table")

    cols = await _table_columns(src_conn, table)
    if not {"id", "content"}.issubset(cols):
        return TableMigrationSummary(status="skipped_incompatible_schema")

    category_expr = "category" if "category" in cols else "'general'"
    keywords_expr = "keywords" if "keywords" in cols else "NULL::text[]"
    created_expr = "created_at" if "created_at" in cols else "CURRENT_TIMESTAMP"
    updated_expr = "updated_at" if "updated_at" in cols else "CURRENT_TIMESTAMP"
    notes_expr = "notes" if "notes" in cols else "NULL::text"
    source_key_expr = "source_key" if "source_key" in cols else "NULL::text"

    rows = await src_conn.fetch(
        f"SELECT id, {category_expr} AS category, {keywords_expr} AS keywords, "
        f"content, {created_expr} AS created_at, {updated_expr} AS updated_at, "
        f"{notes_expr} AS notes, {source_key_expr} AS source_key "
        f"FROM {table} ORDER BY id"
    )
    existing_rows = await dst_conn.fetch(f"SELECT id, source_key FROM {table}")
    existing_ids = {int(row["id"]) for row in existing_rows}
    existing_source_keys = {
        str(row["source_key"])
        for row in existing_rows
        if row["source_key"] is not None
    }

    to_insert = [
        row
        for row in rows
        if int(row["id"]) not in existing_ids
        and (
            row["source_key"] is None
            or str(row["source_key"]) not in existing_source_keys
        )
    ]

    inserted = 0
    seq_next: int | None = None
    if apply:
        for row in to_insert:
            result = await dst_conn.fetchval(
                "INSERT INTO komari_knowledge ("
                "    id, category, keywords, content, embedding, "
                "    created_at, updated_at, notes, source_key"
                ") VALUES ($1, $2, $3, $4, NULL, $5, $6, $7, $8) "
                "ON CONFLICT DO NOTHING "
                "RETURNING id",
                int(row["id"]),
                row["category"],
                list(row["keywords"]) if row["keywords"] is not None else None,
                str(row["content"]),
                _ensure_naive_utc(row["created_at"]),
                _ensure_naive_utc(row["updated_at"]),
                row["notes"],
                row["source_key"],
            )
            if result is not None:
                inserted += 1
        seq_next = await _sync_serial_sequence(dst_conn, table)

    return TableMigrationSummary(
        status="migrated" if apply else "dry_run_ready",
        source_rows=len(rows),
        eligible_rows=len(rows),
        planned_insert_rows=len(to_insert),
        inserted_rows=inserted,
        skipped_existing_rows=len(rows) - len(to_insert),
        sequence_next_value=seq_next,
    )


async def _migrate_user_bans(
    src_conn: asyncpg.Connection,
    dst_conn: asyncpg.Connection,
    *,
    apply: bool,
) -> tuple[TableMigrationSummary, int]:
    table = "komari_user_bans"
    if not await _table_exists(src_conn, table):
        return TableMigrationSummary(status="skipped_missing_source_table"), 0

    cols = await _table_columns(src_conn, table)
    if not {"user_id", "ban_scope", "operator_id"}.issubset(cols):
        return TableMigrationSummary(status="skipped_incompatible_schema"), 0

    reason_expr = "reason" if "reason" in cols else "NULL::text"
    expires_expr = "expires_at" if "expires_at" in cols else "NULL::timestamptz"
    created_expr = "created_at" if "created_at" in cols else "CURRENT_TIMESTAMP"
    updated_expr = "updated_at" if "updated_at" in cols else "CURRENT_TIMESTAMP"

    rows = await src_conn.fetch(
        f"SELECT user_id, ban_scope, operator_id, {reason_expr} AS reason, "
        f"{expires_expr} AS expires_at, {created_expr} AS created_at, "
        f"{updated_expr} AS updated_at "
        f"FROM {table} ORDER BY user_id, ban_scope"
    )
    existing_keys = {
        (str(row["user_id"]), str(row["ban_scope"]))
        for row in await dst_conn.fetch(f"SELECT user_id, ban_scope FROM {table}")
    }
    to_insert = [
        row
        for row in rows
        if (str(row["user_id"]), str(row["ban_scope"])) not in existing_keys
    ]

    inserted = 0
    if apply and to_insert:
        for row in to_insert:
            result = await dst_conn.fetchval(
                "INSERT INTO komari_user_bans ("
                "    user_id, ban_scope, operator_id, reason, "
                "    expires_at, created_at, updated_at"
                ") VALUES ($1, $2, $3, $4, $5, $6, $7) "
                "ON CONFLICT (user_id, ban_scope) DO NOTHING "
                "RETURNING user_id",
                str(row["user_id"]),
                str(row["ban_scope"]),
                str(row["operator_id"]),
                row["reason"],
                _ensure_utc(row["expires_at"]),
                _ensure_utc(row["created_at"]),
                _ensure_utc(row["updated_at"]),
            )
            if result is not None:
                inserted += 1

    summary = TableMigrationSummary(
        status="migrated" if apply else "dry_run_ready",
        source_rows=len(rows),
        eligible_rows=len(rows),
        planned_insert_rows=len(to_insert),
        inserted_rows=inserted,
        skipped_existing_rows=len(rows) - len(to_insert),
    )
    return summary, inserted


async def _sync_ban_cache_state(
    src_conn: asyncpg.Connection,
    dst_conn: asyncpg.Connection,
    *,
    apply: bool,
    bans_inserted: int,
) -> TableMigrationSummary:
    table = "komari_user_ban_cache_state"
    has_source = await _table_exists(src_conn, table)
    src_rev: int | None = None
    if has_source:
        row = await src_conn.fetchrow(
            "SELECT revision FROM komari_user_ban_cache_state WHERE singleton_id = 1"
        )
        if row is not None:
            src_rev = int(row["revision"])

    dst_rev_raw = await dst_conn.fetchval(
        "SELECT revision FROM komari_user_ban_cache_state WHERE singleton_id = 1"
    )
    dst_rev = int(dst_rev_raw) if dst_rev_raw is not None else 0

    if not has_source and bans_inserted == 0:
        return TableMigrationSummary(status="skipped_missing_source_table")

    target_rev = max(dst_rev, src_rev or 0)
    if bans_inserted > 0 and target_rev <= dst_rev:
        target_rev = dst_rev + 1

    updated = 0
    if apply and (dst_rev_raw is None or target_rev > dst_rev):
        await dst_conn.execute(
            "INSERT INTO komari_user_ban_cache_state (singleton_id, revision, updated_at) "
            "VALUES (1, $1, CURRENT_TIMESTAMP) "
            "ON CONFLICT (singleton_id) DO UPDATE "
            "SET revision = GREATEST(komari_user_ban_cache_state.revision, EXCLUDED.revision), "
            "    updated_at = CURRENT_TIMESTAMP",
            max(1, target_rev),
        )
        updated = 1

    return TableMigrationSummary(
        status="migrated" if apply else "dry_run_ready",
        source_rows=1 if src_rev is not None else 0,
        eligible_rows=1 if src_rev is not None else 0,
        planned_insert_rows=1 if target_rev > dst_rev else 0,
        inserted_rows=updated,
        skipped_existing_rows=1 if src_rev is not None and target_rev <= dst_rev else 0,
    )


async def _migrate_ban_outbox(
    src_conn: asyncpg.Connection,
    dst_conn: asyncpg.Connection,
    *,
    apply: bool,
) -> TableMigrationSummary:
    table = "komari_user_ban_notification_outbox"
    if not await _table_exists(src_conn, table):
        return TableMigrationSummary(status="skipped_missing_source_table")

    required = {
        "notification_id",
        "user_id",
        "notification_kind",
        "records",
        "status",
        "owner_token",
        "lease_expires_at",
        "available_at",
        "attempt_count",
        "last_error_code",
        "created_at",
        "updated_at",
        "sent_at",
    }
    cols = await _table_columns(src_conn, table)
    if not required.issubset(cols):
        return TableMigrationSummary(status="skipped_incompatible_schema")

    rows = await src_conn.fetch(
        "SELECT notification_id, user_id, notification_kind, records::text AS records_json, "
        "status, owner_token, lease_expires_at, available_at, attempt_count, "
        "last_error_code, created_at, updated_at, sent_at "
        f"FROM {table} ORDER BY created_at, notification_id"
    )
    existing_ids = {
        str(row["notification_id"])
        for row in await dst_conn.fetch(f"SELECT notification_id FROM {table}")
    }
    to_insert = [
        row for row in rows if str(row["notification_id"]) not in existing_ids
    ]

    inserted = 0
    if apply and to_insert:
        for row in to_insert:
            result = await dst_conn.fetchval(
                "INSERT INTO komari_user_ban_notification_outbox ("
                "    notification_id, user_id, notification_kind, records, status, "
                "    owner_token, lease_expires_at, available_at, attempt_count, "
                "    last_error_code, created_at, updated_at, sent_at"
                ") VALUES ($1, $2, $3, $4::jsonb, $5, $6, $7, $8, $9, $10, $11, $12, $13) "
                "ON CONFLICT (notification_id) DO NOTHING "
                "RETURNING notification_id",
                str(row["notification_id"]),
                str(row["user_id"]),
                str(row["notification_kind"]),
                row["records_json"],
                str(row["status"]),
                row["owner_token"],
                _ensure_utc(row["lease_expires_at"]),
                _ensure_utc(row["available_at"]),
                int(row["attempt_count"]),
                row["last_error_code"],
                _ensure_utc(row["created_at"]),
                _ensure_utc(row["updated_at"]),
                _ensure_utc(row["sent_at"]),
            )
            if result is not None:
                inserted += 1

    return TableMigrationSummary(
        status="migrated" if apply else "dry_run_ready",
        source_rows=len(rows),
        eligible_rows=len(rows),
        planned_insert_rows=len(to_insert),
        inserted_rows=inserted,
        skipped_existing_rows=len(rows) - len(to_insert),
    )


async def _migrate_help_manual(
    src_conn: asyncpg.Connection,
    dst_conn: asyncpg.Connection,
    *,
    apply: bool,
) -> TableMigrationSummary:
    table = "komari_help"
    if not await _table_exists(src_conn, table):
        return TableMigrationSummary(status="skipped_missing_source_table")

    cols = await _table_columns(src_conn, table)
    if not {"id", "title", "content"}.issubset(cols):
        return TableMigrationSummary(status="skipped_incompatible_schema")

    category_expr = "category" if "category" in cols else "'other'"
    plugin_expr = "plugin_name" if "plugin_name" in cols else "NULL::text"
    keywords_expr = "keywords" if "keywords" in cols else "'{}'::text[]"
    notes_expr = "notes" if "notes" in cols else "NULL::text"
    auto_expr = "is_auto_generated" if "is_auto_generated" in cols else "FALSE"
    created_expr = "created_at" if "created_at" in cols else "CURRENT_TIMESTAMP"
    updated_expr = "updated_at" if "updated_at" in cols else "CURRENT_TIMESTAMP"

    rows = await src_conn.fetch(
        f"SELECT id, {category_expr} AS category, {plugin_expr} AS plugin_name, "
        f"{keywords_expr} AS keywords, title, content, {notes_expr} AS notes, "
        f"{auto_expr} AS is_auto_generated, {created_expr} AS created_at, "
        f"{updated_expr} AS updated_at "
        f"FROM {table} ORDER BY id"
    )
    manual_rows = [row for row in rows if not bool(row["is_auto_generated"])]
    skipped_auto = len(rows) - len(manual_rows)

    existing_ids = {
        int(row["id"])
        for row in await dst_conn.fetch(f"SELECT id FROM {table}")
    }
    to_insert = [row for row in manual_rows if int(row["id"]) not in existing_ids]

    inserted = 0
    seq_next: int | None = None
    if apply:
        for row in to_insert:
            keywords_val = row["keywords"]
            normalized_keywords = (
                [str(item) for item in keywords_val]
                if keywords_val is not None
                else []
            )
            result = await dst_conn.fetchval(
                "INSERT INTO komari_help ("
                "    id, category, plugin_name, keywords, title, content, "
                "    notes, is_auto_generated, embedding, created_at, updated_at"
                ") VALUES ($1, $2, $3, $4, $5, $6, $7, FALSE, NULL, $8, $9) "
                "ON CONFLICT DO NOTHING "
                "RETURNING id",
                int(row["id"]),
                str(row["category"] or "other"),
                row["plugin_name"],
                normalized_keywords,
                str(row["title"]),
                str(row["content"]),
                row["notes"],
                _ensure_utc(row["created_at"]),
                _ensure_utc(row["updated_at"]),
            )
            if result is not None:
                inserted += 1
        seq_next = await _sync_serial_sequence(dst_conn, table)

    return TableMigrationSummary(
        status="migrated" if apply else "dry_run_ready",
        source_rows=len(rows),
        eligible_rows=len(manual_rows),
        planned_insert_rows=len(to_insert),
        inserted_rows=inserted,
        skipped_existing_rows=len(manual_rows) - len(to_insert),
        skipped_auto_rows=skipped_auto,
        sequence_next_value=seq_next,
    )


async def run_migration(
    *,
    source_dsn: str,
    target_dsn: str,
    apply: bool,
) -> dict[str, Any]:
    """执行只读预览或正式搬运，返回不含敏感凭据的结构化决算报告。"""
    normalized_source = normalize_asyncpg_dsn(source_dsn)
    normalized_target = normalize_asyncpg_dsn(target_dsn)
    if not normalized_source or not normalized_target:
        msg = "必须提供有效的 --source-dsn 与 --target-dsn（或环境变量）"
        raise MigrationPreflightError(msg)

    if _dsn_identity(normalized_source) == _dsn_identity(normalized_target):
        msg = "源库与目标库不能指向同一个数据库"
        raise MigrationPreflightError(msg)

    try:
        src_conn = await asyncpg.connect(dsn=normalized_source)
    except Exception as exc:
        msg = f"连接源库失败: {type(exc).__name__}"
        raise MigrationPreflightError(msg) from None

    try:
        try:
            dst_conn = await asyncpg.connect(dsn=normalized_target)
        except Exception as exc:
            msg = f"连接目标库失败: {type(exc).__name__}"
            raise MigrationPreflightError(msg) from None

        try:
            await _validate_target_ready(dst_conn)
            async with src_conn.transaction(readonly=True):
                if apply:
                    async with dst_conn.transaction():
                        tables = await _execute_table_migrations(
                            src_conn, dst_conn, apply=True
                        )
                else:
                    async with dst_conn.transaction(readonly=True):
                        tables = await _execute_table_migrations(
                            src_conn, dst_conn, apply=False
                        )
        finally:
            await dst_conn.close()
    finally:
        await src_conn.close()

    return {
        "dry_run": not apply,
        "target_revision": REQUIRED_BASELINE_REVISION,
        "excluded_legacy_assets": [
            "komari_plugin_configs",
            "komari_prompt_configs",
        ],
        "tables": {name: asdict(summary) for name, summary in tables.items()},
    }


async def _execute_table_migrations(
    src_conn: asyncpg.Connection,
    dst_conn: asyncpg.Connection,
    *,
    apply: bool,
) -> dict[str, TableMigrationSummary]:
    fav_summary = await _migrate_user_favorability(src_conn, dst_conn, apply=apply)
    ledger_summary = await _migrate_favorability_ledger(src_conn, dst_conn, apply=apply)
    knowledge_summary = await _migrate_knowledge(src_conn, dst_conn, apply=apply)
    bans_summary, bans_inserted = await _migrate_user_bans(
        src_conn, dst_conn, apply=apply
    )
    ban_cache_summary = await _sync_ban_cache_state(
        src_conn,
        dst_conn,
        apply=apply,
        bans_inserted=bans_inserted,
    )
    ban_outbox_summary = await _migrate_ban_outbox(src_conn, dst_conn, apply=apply)
    help_summary = await _migrate_help_manual(src_conn, dst_conn, apply=apply)
    return {
        "user_favorability": fav_summary,
        "user_favorability_adjustment_ledger": ledger_summary,
        "komari_knowledge": knowledge_summary,
        "komari_user_bans": bans_summary,
        "komari_user_ban_cache_state": ban_cache_summary,
        "komari_user_ban_notification_outbox": ban_outbox_summary,
        "komari_help": help_summary,
    }


def _format_human_report(report: dict[str, Any]) -> str:
    mode = "DRY-RUN" if report["dry_run"] else "APPLY"
    lines = [
        f"[migrate_v1_3_2_to_v2] mode={mode} target_revision={report['target_revision']}",
        f"excluded_legacy_assets={', '.join(report['excluded_legacy_assets'])}",
    ]
    for name, info in report["tables"].items():
        lines.append(
            f"  - {name}: status={info['status']} "
            f"source={info['source_rows']} eligible={info['eligible_rows']} "
            f"planned={info['planned_insert_rows']} inserted={info['inserted_rows']} "
            f"skipped_existing={info['skipped_existing_rows']} "
            f"skipped_auto={info['skipped_auto_rows']} "
            f"seq_next={info['sequence_next_value']}"
        )
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="离线把 v1.3.2 核心业务数据只读搬运至 v2.0.0（0001）目标库"
    )
    parser.add_argument(
        "--source-dsn",
        default=os.environ.get("SOURCE_DATABASE_URL", ""),
        help="v1.3.2 源库 PostgreSQL DSN（默认读取 SOURCE_DATABASE_URL）",
    )
    parser.add_argument(
        "--target-dsn",
        default=(
            os.environ.get("TARGET_DATABASE_URL")
            or os.environ.get("SQLALCHEMY_DATABASE_URL")
            or ""
        ),
        help="v2.0.0 目标库 PostgreSQL DSN（默认读取 TARGET_DATABASE_URL / SQLALCHEMY_DATABASE_URL）",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        help="只读预览各表待搬运与跳过计数，不对目标库执行任何写入（默认模式）",
    )
    mode_group.add_argument(
        "--apply",
        action="store_true",
        help="正式执行幂等写入并推进目标表主键序列",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="以 JSON 格式输出结构化决算摘要",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI 入口。"""
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    try:
        report = asyncio.run(
            run_migration(
                source_dsn=str(args.source_dsn),
                target_dsn=str(args.target_dsn),
                apply=bool(args.apply),
            )
        )
    except MigrationPreflightError as exc:
        sys.stderr.write(f"ERROR: {exc}\n")
        return 2
    except Exception as exc:
        sys.stderr.write(f"ERROR: 离线搬运执行失败 ({type(exc).__name__})\n")
        return 1

    output = (
        json.dumps(report, ensure_ascii=False, indent=2)
        if args.json
        else _format_human_report(report)
    )
    sys.stdout.write(output + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
