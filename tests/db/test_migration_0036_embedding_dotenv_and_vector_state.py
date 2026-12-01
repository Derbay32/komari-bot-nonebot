"""Alembic 0036 迁移（embedding dotenv 分界、Rerank 退役与向量状态表）验收测试。"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import asyncpg
import pytest

from tests.db.test_migration_0033_dsh_execution_retirement import (
    _populate_singleton,
    _rows,
    _schema,
)
from tests.db.tsk197_gate_support import (
    SKIP_NO_POSTGRES,
    drop_scratch_database,
    recreate_scratch_database,
    run_bootstrap,
    scratch_url,
)

CONFIG_TABLE = "komari_embedding_provider_config"
STATE_TABLE = "komari_vector_index_state"
MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "migrations/versions/0036_embedding_dotenv_and_vector_state.py"
)
CODE = "0036_EMBEDDING_DOTENV_IS_IRREVERSIBLE"
EXPECTED_CONFIG_COLUMNS = {
    "id",
    "revision",
    "updated_at",
    "request_connect_timeout_seconds",
    "request_read_timeout_seconds",
    "request_total_timeout_seconds",
    "request_retry_attempts",
    "request_retry_backoff_seconds",
    "response_max_bytes",
}


def test_0036_metadata_and_downgrade_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = importlib.util.spec_from_file_location("migration_0036", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    statements: list[str] = []
    monkeypatch.setattr(module, "op", SimpleNamespace(execute=statements.append))
    assert module.revision == "0036"
    assert module.down_revision == "0035"
    module.upgrade("other")
    module.downgrade("other")
    assert statements == []

    with pytest.raises(RuntimeError, match=CODE):
        module.downgrade()


@SKIP_NO_POSTGRES
@pytest.mark.asyncio
async def test_0036_fresh_database_creates_state_table_zero_drift_and_refuses_downgrade() -> (
    None
):
    scratch = await recreate_scratch_database(f"_emb_0036_fresh_{uuid4().hex[:8]}")
    url = scratch_url(str(scratch["database"]))
    try:
        result = run_bootstrap(url, "upgrade", "0035")
        assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"

        connection = await asyncpg.connect(**scratch)
        try:
            await _populate_singleton(connection, "komari_context_config")
            before_schema = await _schema(connection)
            before_rows = {
                table: await _rows(connection, table)
                for table in before_schema
                if table not in {CONFIG_TABLE, "alembic_version"}
            }
        finally:
            await connection.close()

        result = run_bootstrap(url, "upgrade", "0036")
        assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"

        check = run_bootstrap(url, "check")
        assert check.returncode == 0, f"{check.stdout}\n{check.stderr}"

        connection = await asyncpg.connect(**scratch)
        try:
            assert (
                await connection.fetchval("SELECT version_num FROM alembic_version")
                == "0036"
            )
            after_schema = await _schema(connection)
            assert set(after_schema[CONFIG_TABLE]) == EXPECTED_CONFIG_COLUMNS
            assert STATE_TABLE in after_schema

            state_rows = await connection.fetch(
                f"SELECT table_name, embedding_model, embedding_dimension, index_kind "
                f"FROM {STATE_TABLE} ORDER BY table_name"
            )
            assert [dict(row) for row in state_rows] == [
                {
                    "table_name": "komari_help",
                    "embedding_model": "",
                    "embedding_dimension": 512,
                    "index_kind": "hnsw",
                },
                {
                    "table_name": "komari_knowledge",
                    "embedding_model": "",
                    "embedding_dimension": 512,
                    "index_kind": "hnsw",
                },
            ]
            for table, rows in before_rows.items():
                assert await _rows(connection, table) == rows, table
        finally:
            await connection.close()

        refusal = run_bootstrap(url, "downgrade", "0035")
        assert refusal.returncode != 0
        assert CODE in refusal.stdout + refusal.stderr

        connection = await asyncpg.connect(**scratch)
        try:
            assert await _schema(connection) == after_schema
            assert (
                await connection.fetchval("SELECT version_num FROM alembic_version")
                == "0036"
            )
        finally:
            await connection.close()
    finally:
        await drop_scratch_database(str(scratch["database"]))


@SKIP_NO_POSTGRES
@pytest.mark.parametrize(
    ("stored_model", "stored_dimension", "expected_backfill_model"),
    [
        ("BAAI/bge-m3", 512, "BAAI/bge-m3"),
        ("BAAI/bge-m3", 4096, ""),
        ("   ", 512, ""),
    ],
)
@pytest.mark.asyncio
async def test_0036_backfills_state_based_on_dimension_match(
    stored_model: str,
    stored_dimension: int,
    expected_backfill_model: str,
) -> None:
    scratch = await recreate_scratch_database(f"_emb_0036_bf_{uuid4().hex[:8]}")
    url = scratch_url(str(scratch["database"]))
    try:
        result = run_bootstrap(url, "upgrade", "0035")
        assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"

        connection = await asyncpg.connect(**scratch)
        try:
            await connection.execute(
                f"""
                INSERT INTO {CONFIG_TABLE} (
                    id, revision, updated_at,
                    embedding_model, embedding_api_url, embedding_api_key,
                    embedding_dimension,
                    request_connect_timeout_seconds, request_read_timeout_seconds,
                    request_total_timeout_seconds, request_retry_attempts,
                    request_retry_backoff_seconds, response_max_bytes,
                    rerank_enabled, rerank_model, rerank_api_url,
                    rerank_api_key, rerank_top_n
                )
                VALUES (
                    1, 7, CURRENT_TIMESTAMP,
                    $1, 'https://old.invalid/v1/embeddings', 'old-secret-key',
                    $2,
                    9.5, 42.0, 75.0, 3, 0.5, 8388608,
                    TRUE, 'old-rerank', 'https://old.invalid/v1/rerank',
                    'old-rerank-secret', 10
                )
                """,
                stored_model,
                stored_dimension,
            )
            await connection.execute(
                "INSERT INTO komari_knowledge (content, category) VALUES ('存量知识', 'general')"
            )
        finally:
            await connection.close()

        result = run_bootstrap(url, "upgrade", "0036")
        assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"

        connection = await asyncpg.connect(**scratch)
        try:
            state_rows = await connection.fetch(
                f"SELECT table_name, embedding_model, embedding_dimension, index_kind "
                f"FROM {STATE_TABLE} ORDER BY table_name"
            )
            assert [dict(row) for row in state_rows] == [
                {
                    "table_name": "komari_help",
                    "embedding_model": expected_backfill_model,
                    "embedding_dimension": 512,
                    "index_kind": "hnsw",
                },
                {
                    "table_name": "komari_knowledge",
                    "embedding_model": expected_backfill_model,
                    "embedding_dimension": 512,
                    "index_kind": "hnsw",
                },
            ]

            config_row = await connection.fetchrow(
                f"SELECT * FROM {CONFIG_TABLE} WHERE id = 1"
            )
            assert config_row is not None
            assert set(config_row.keys()) == EXPECTED_CONFIG_COLUMNS
            assert config_row["revision"] == 7
            assert config_row["request_connect_timeout_seconds"] == 9.5
            assert config_row["request_read_timeout_seconds"] == 42.0
            assert config_row["request_total_timeout_seconds"] == 75.0
            assert config_row["request_retry_attempts"] == 3
            assert config_row["request_retry_backoff_seconds"] == 0.5
            assert config_row["response_max_bytes"] == 8388608
            assert (
                await connection.fetchval(
                    "SELECT content FROM komari_knowledge WHERE category = 'general'"
                )
                == "存量知识"
            )
        finally:
            await connection.close()
    finally:
        await drop_scratch_database(str(scratch["database"]))
