"""Move embedding identity to dotenv, retire Rerank, and track vector state.

Revision ID: 0036
Revises: 0035

ADR-0020 splits embedding configuration into dotenv startup identity/connection
fields and PostgreSQL network tuning parameters, retires all Rerank fields and
services, and introduces ``komari_vector_index_state`` for startup vector sync.

1. Create ``komari_vector_index_state`` to track ``embedding_model``,
   ``embedding_dimension``, ``index_kind``, and ``updated_at`` per managed table.
2. Before dropping retired columns from ``komari_embedding_provider_config``,
   inspect the stored ``(embedding_model, embedding_dimension)`` row and the
   actual ``pg_attribute`` vector dimension + index access method of
   ``komari_knowledge`` and ``komari_help``. Backfill ``embedding_model`` only
   when the stored dimension matches the actual column dimension and the model
   name is non-empty; otherwise leave ``embedding_model`` empty so startup
   ``vector_sync`` repairs the table.
3. Drop the 4 migrated identity/connection columns and 5 retired Rerank columns
   from ``komari_embedding_provider_config``.

Downgrade is refused: retired credentials and Rerank columns cannot be
reconstructed and are not exported by migration code.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, NoReturn

from alembic import op
from sqlalchemy import text

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.engine import Connection

revision: str = "0036"
down_revision: str | Sequence[str] | None = "0035"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_DOWNGRADE_CODE = "0036_EMBEDDING_DOTENV_IS_IRREVERSIBLE"
_CONFIG_TABLE = "komari_embedding_provider_config"
_STATE_TABLE = "komari_vector_index_state"
_MANAGED_TABLES: tuple[str, ...] = ("komari_knowledge", "komari_help")
_RETIRED_COLUMNS: tuple[str, ...] = (
    "embedding_model",
    "embedding_api_url",
    "embedding_api_key",
    "embedding_dimension",
    "rerank_enabled",
    "rerank_model",
    "rerank_api_url",
    "rerank_api_key",
    "rerank_top_n",
)
_VECTOR_DIM_PATTERN = re.compile(r"^vector\((\d+)\)$")


def _create_vector_index_state_table() -> None:
    op.execute(
        f"""
        CREATE TABLE {_STATE_TABLE} (
            table_name TEXT PRIMARY KEY NOT NULL,
            embedding_model TEXT NOT NULL DEFAULT '',
            embedding_dimension INTEGER NOT NULL,
            index_kind TEXT NOT NULL DEFAULT 'none',
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT komari_vector_index_state_embedding_dimension_check
                CHECK (embedding_dimension >= 1 AND embedding_dimension <= 16000),
            CONSTRAINT komari_vector_index_state_index_kind_check
                CHECK (index_kind IN ('hnsw', 'diskann', 'none'))
        )
        """
    )


def _read_actual_dimension(connection: Connection, table_name: str) -> int | None:
    row = connection.execute(
        text(
            """
            SELECT pg_catalog.format_type(a.atttypid, a.atttypmod) AS data_type
            FROM pg_attribute a
            JOIN pg_class c ON c.oid = a.attrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = current_schema()
              AND c.relname = :table_name
              AND a.attname = 'embedding'
              AND a.attnum > 0
              AND NOT a.attisdropped
            LIMIT 1
            """
        ),
        {"table_name": table_name},
    ).first()
    if row is None:
        return None
    match = _VECTOR_DIM_PATTERN.fullmatch(str(row[0]).strip().lower())
    if match is None:
        return None
    return int(match.group(1))


def _read_actual_index_kind(connection: Connection, table_name: str) -> str:
    row = connection.execute(
        text(
            """
            SELECT am.amname AS access_method
            FROM pg_index idx
            JOIN pg_class tbl ON tbl.oid = idx.indrelid
            JOIN pg_namespace n ON n.oid = tbl.relnamespace
            JOIN pg_class ix ON ix.oid = idx.indexrelid
            JOIN pg_am am ON am.oid = ix.relam
            JOIN pg_attribute a ON a.attrelid = tbl.oid
              AND a.attnum = ANY(idx.indkey)
            WHERE n.nspname = current_schema()
              AND tbl.relname = :table_name
              AND a.attname = 'embedding'
              AND am.amname IN ('hnsw', 'diskann')
            ORDER BY CASE WHEN am.amname = 'diskann' THEN 0 ELSE 1 END
            LIMIT 1
            """
        ),
        {"table_name": table_name},
    ).first()
    if row is None:
        return "none"
    access_method = str(row[0]).strip().lower()
    if access_method in {"hnsw", "diskann"}:
        return access_method
    return "none"


def _backfill_vector_index_state() -> None:
    connection: Connection = op.get_bind()
    config_row = connection.execute(
        text(
            f"SELECT embedding_model, embedding_dimension FROM {_CONFIG_TABLE} WHERE id = 1"
        )
    ).first()

    old_model = ""
    old_dimension: int | None = None
    if config_row is not None:
        old_model = str(config_row[0] or "").strip()
        if config_row[1] is not None:
            old_dimension = int(config_row[1])

    for table_name in _MANAGED_TABLES:
        actual_dimension = _read_actual_dimension(connection, table_name)
        if actual_dimension is None:
            continue
        actual_index_kind = _read_actual_index_kind(connection, table_name)
        backfill_model = (
            old_model
            if old_model and old_dimension is not None and old_dimension == actual_dimension
            else ""
        )
        connection.execute(
            text(
                f"""
                INSERT INTO {_STATE_TABLE} (
                    table_name,
                    embedding_model,
                    embedding_dimension,
                    index_kind,
                    updated_at
                )
                VALUES (
                    :table_name,
                    :embedding_model,
                    :embedding_dimension,
                    :index_kind,
                    CURRENT_TIMESTAMP
                )
                ON CONFLICT (table_name) DO NOTHING
                """
            ),
            {
                "table_name": table_name,
                "embedding_model": backfill_model,
                "embedding_dimension": actual_dimension,
                "index_kind": actual_index_kind,
            },
        )


def upgrade(name: str = "") -> None:
    if name:
        return
    _create_vector_index_state_table()
    _backfill_vector_index_state()
    for column in _RETIRED_COLUMNS:
        op.execute(f"ALTER TABLE {_CONFIG_TABLE} DROP COLUMN {column}")


def downgrade(name: str = "") -> None:
    if name:
        return
    _reject_downgrade()


def _reject_downgrade() -> NoReturn:
    msg = (
        f"{_DOWNGRADE_CODE}: ADR-0020 已将嵌入身份配置迁入 dotenv 并退役 Rerank，"
        "0036 拒绝降级；已删除的连接凭据与 Rerank 列无法还原。请停写当前版本并在"
        "新版本上向前修复。"
    )
    raise RuntimeError(msg)
