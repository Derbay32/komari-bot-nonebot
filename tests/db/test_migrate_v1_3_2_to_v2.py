"""v1.3.2 至 v2.0 离线业务数据搬运脚本的双隔离库 CLI 集成测试。"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from typing import Self
from uuid import uuid4

import asyncpg
import pytest
from aiohttp import web

from komari_bot.config.embedding_config import (
    EmbeddingStartupConfig,
    merge_embedding_config,
)
from komari_bot.plugins.embedding_provider import (
    DynamicConfigSchema as EmbeddingTuningSchema,
)
from komari_bot.plugins.embedding_provider import EmbeddingService
from komari_bot.plugins.komari_help import engine as help_engine_mod
from komari_bot.plugins.komari_help.config_schema import (
    DynamicConfigSchema as HelpConfigSchema,
)
from komari_bot.plugins.komari_help.engine import HelpEngine
from komari_bot.plugins.komari_knowledge import engine as know_engine_mod
from komari_bot.plugins.komari_knowledge.config_schema import (
    DynamicConfigSchema as KnowledgeConfigSchema,
)
from komari_bot.plugins.komari_knowledge.engine import KnowledgeEngine
from tests.db.tsk197_gate_support import (
    PROJECT_ROOT,
    SKIP_NO_POSTGRES,
    drop_scratch_database,
    recreate_scratch_database,
    run_bootstrap,
    scratch_url,
)

SCRIPT_PATH = PROJECT_ROOT / "scripts" / "migrate_v1_3_2_to_v2.py"

V132_SOURCE_DDL: tuple[str, ...] = (
    "CREATE EXTENSION IF NOT EXISTS vector",
    """
    CREATE TABLE user_favorability (
        user_id TEXT PRIMARY KEY,
        favorability INTEGER NOT NULL DEFAULT 0
            CHECK (favorability >= 0 AND favorability <= 400),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE user_favorability_adjustment_ledger (
        operation_id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        requested_delta INTEGER NOT NULL,
        before_value INTEGER,
        after_value INTEGER,
        result_updated_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE komari_knowledge (
        id SERIAL PRIMARY KEY,
        category VARCHAR(50) DEFAULT 'general',
        keywords TEXT[],
        content TEXT NOT NULL,
        embedding VECTOR(512),
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        notes TEXT,
        source_key TEXT
    )
    """,
    """
    CREATE UNIQUE INDEX idx_komari_knowledge_source_key
    ON komari_knowledge(source_key)
    WHERE source_key IS NOT NULL
    """,
    """
    CREATE TABLE komari_user_bans (
        user_id TEXT NOT NULL,
        ban_scope TEXT NOT NULL CHECK (ban_scope IN ('chat', 'command')),
        operator_id TEXT NOT NULL,
        reason TEXT,
        expires_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (user_id, ban_scope)
    )
    """,
    """
    CREATE TABLE komari_user_ban_cache_state (
        singleton_id SMALLINT PRIMARY KEY CHECK (singleton_id = 1),
        revision BIGINT NOT NULL DEFAULT 1,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE komari_user_ban_notification_outbox (
        notification_id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        notification_kind TEXT NOT NULL CHECK (notification_kind = 'natural_expiry'),
        records JSONB,
        status TEXT NOT NULL DEFAULT 'pending'
            CHECK (status IN ('pending', 'processing', 'sent')),
        owner_token TEXT,
        lease_expires_at TIMESTAMPTZ,
        available_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        attempt_count INTEGER NOT NULL DEFAULT 0,
        last_error_code TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        sent_at TIMESTAMPTZ
    )
    """,
    """
    CREATE TABLE komari_help (
        id SERIAL PRIMARY KEY,
        category TEXT NOT NULL DEFAULT 'other',
        plugin_name TEXT,
        keywords TEXT[] NOT NULL DEFAULT '{}',
        title TEXT NOT NULL,
        content TEXT NOT NULL,
        notes TEXT,
        is_auto_generated BOOLEAN NOT NULL DEFAULT FALSE,
        embedding VECTOR(512),
        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE komari_plugin_configs (
        plugin_name TEXT PRIMARY KEY,
        config_data JSONB NOT NULL,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
)


class _MockEmbeddingServer:
    """本地可控 OpenAI 兼容 /v1/embeddings 测试服务端。"""

    def __init__(self, *, dimension: int) -> None:
        self.dimension = dimension
        self._runner: web.AppRunner | None = None
        self.url: str = ""

    def _vector_for_text(self, text: str) -> list[float]:
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        return [
            round(((digest[idx % len(digest)] + 1) / 256.0), 6)
            for idx in range(self.dimension)
        ]

    async def _handle(self, request: web.Request) -> web.Response:
        body = await request.json()
        inputs = body["input"]
        if isinstance(inputs, str):
            inputs = [inputs]
        data = [
            {
                "object": "embedding",
                "index": idx,
                "embedding": self._vector_for_text(str(text)),
            }
            for idx, text in enumerate(inputs)
        ]
        return web.json_response({"object": "list", "data": data})

    async def __aenter__(self) -> Self:
        app = web.Application()
        app.router.add_post("/v1/embeddings", self._handle)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        sockets = site._server.sockets  # type: ignore[union-attr]
        port = sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}/v1/embeddings"
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        del exc_type, exc, tb
        if self._runner is not None:
            await self._runner.cleanup()


async def _seed_v132_source(
    conn: asyncpg.Connection, *, include_help: bool = True
) -> None:
    for stmt in V132_SOURCE_DDL:
        if not include_help and "CREATE TABLE komari_help" in stmt:
            continue
        await conn.execute(stmt)

    vec_512 = "[" + ",".join(["0.25"] * 512) + "]"
    ts = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)

    await conn.execute(
        "INSERT INTO user_favorability (user_id, favorability, updated_at) "
        "VALUES ($1, $2, $3), ($4, $5, $6)",
        "10001",
        85,
        ts,
        "10002",
        210,
        ts,
    )
    await conn.execute(
        "INSERT INTO user_favorability_adjustment_ledger "
        "(operation_id, user_id, requested_delta, before_value, after_value, result_updated_at, created_at) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7)",
        "op-v132-001",
        "10001",
        5,
        80,
        85,
        ts,
        ts,
    )
    await conn.execute(
        "INSERT INTO komari_knowledge (id, category, keywords, content, embedding, notes, source_key) "
        "VALUES "
        "(10, 'character', ARRAY['小鞠', '布丁'], '小鞠知花非常喜欢吃布丁', $1::vector, '旧库备注', NULL), "
        "(25, 'custom', ARRAY['温水'], '温水和彦是文艺部部长', $1::vector, NULL, 'proposal:25')",
        vec_512,
    )
    await conn.execute(
        "SELECT setval(pg_get_serial_sequence('komari_knowledge', 'id'), 25, true)"
    )

    await conn.execute(
        "INSERT INTO komari_user_bans (user_id, ban_scope, operator_id, reason, expires_at, created_at, updated_at) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7)",
        "90001",
        "command",
        "admin-1",
        "刷屏测试",
        None,
        ts,
        ts,
    )
    await conn.execute(
        "INSERT INTO komari_user_ban_cache_state (singleton_id, revision, updated_at) "
        "VALUES (1, 7, $1)",
        ts,
    )
    await conn.execute(
        "INSERT INTO komari_user_ban_notification_outbox "
        "(notification_id, user_id, notification_kind, records, status, created_at, updated_at) "
        "VALUES ($1, $2, 'natural_expiry', $3::jsonb, 'sent', $4, $5)",
        "notif-1",
        "90002",
        json.dumps([{"ban_scope": "chat"}]),
        ts,
        ts,
    )
    await conn.execute(
        "INSERT INTO komari_plugin_configs (plugin_name, config_data) "
        "VALUES ('komari_chat', '{\"secret\": \"legacy-must-not-migrate\"}'::jsonb)"
    )

    if include_help:
        await conn.execute(
            "INSERT INTO komari_help "
            "(id, category, plugin_name, keywords, title, content, notes, is_auto_generated, embedding) "
            "VALUES "
            "(5, 'faq', NULL, ARRAY['抽签', '神人榜'], '神人榜用法', '发送 .sr 即可抽取神人榜', '手工维护', FALSE, $1::vector), "
            "(18, 'command', 'sr', ARRAY['sr'], '自动帮助条目', '自动扫描生成的条目', NULL, TRUE, $1::vector)",
            vec_512,
        )
        await conn.execute(
            "SELECT setval(pg_get_serial_sequence('komari_help', 'id'), 18, true)"
        )


def _run_cli(
    *args: str, env_overrides: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    if env_overrides:
        env.update(env_overrides)
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *args],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


async def _run_vector_sync_cli(
    env: dict[str, str], *args: str
) -> subprocess.CompletedProcess[str]:
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "komari_bot.db.vector_sync",
        *args,
        cwd=PROJECT_ROOT,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout_bytes, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=60)
    assert proc.returncode is not None
    return subprocess.CompletedProcess(
        args=[sys.executable, "-m", "komari_bot.db.vector_sync", *args],
        returncode=proc.returncode,
        stdout=stdout_bytes.decode("utf-8", errors="replace"),
        stderr=stderr_bytes.decode("utf-8", errors="replace"),
    )


def test_offline_script_has_no_runtime_plugin_imports() -> None:
    tree = ast.parse(SCRIPT_PATH.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module is not None:
            imported.add(node.module)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    offenders = [
        mod
        for mod in sorted(imported)
        if mod == "komari_bot" or mod.startswith("komari_bot.")
    ]
    assert offenders == []


@SKIP_NO_POSTGRES
@pytest.mark.asyncio
async def test_dry_run_and_preflight_guards() -> None:
    token = uuid4().hex[:8]
    src_scratch = await recreate_scratch_database(f"_v132_src_{token}")
    dst_scratch = await recreate_scratch_database(f"_v132_dst_{token}")
    src_url = scratch_url(str(src_scratch["database"]))
    dst_url = scratch_url(str(dst_scratch["database"]))

    try:
        src_conn = await asyncpg.connect(**src_scratch)
        try:
            await _seed_v132_source(src_conn, include_help=True)
        finally:
            await src_conn.close()

        unready = _run_cli(
            "--source-dsn",
            src_url,
            "--target-dsn",
            dst_url,
            "--dry-run",
            "--json",
        )
        assert unready.returncode != 0
        assert "0002" in (unready.stdout + unready.stderr)
        assert src_url not in (unready.stdout + unready.stderr)
        assert dst_url not in (unready.stdout + unready.stderr)

        same_db = _run_cli(
            "--source-dsn",
            dst_url,
            "--target-dsn",
            dst_url,
            "--dry-run",
        )
        assert same_db.returncode != 0

        boot = run_bootstrap(dst_url, "upgrade", "head")
        assert boot.returncode == 0, boot.stdout + boot.stderr

        # Verify dry-run reports ban cache state bump even when source cache revision == 1
        src_conn = await asyncpg.connect(**src_scratch)
        try:
            await src_conn.execute(
                "UPDATE komari_user_ban_cache_state SET revision = 1 WHERE singleton_id = 1"
            )
        finally:
            await src_conn.close()

        dry = _run_cli(
            "--source-dsn",
            src_url,
            "--target-dsn",
            dst_url,
            "--json",
        )
        assert dry.returncode == 0, dry.stdout + dry.stderr
        assert src_url not in (dry.stdout + dry.stderr)
        assert dst_url not in (dry.stdout + dry.stderr)
        report = json.loads(dry.stdout)
        assert report["dry_run"] is True
        assert report["tables"]["user_favorability"]["eligible_rows"] == 2
        assert report["tables"]["komari_knowledge"]["eligible_rows"] == 2
        assert report["tables"]["komari_user_bans"]["eligible_rows"] == 1
        assert report["tables"]["komari_user_ban_cache_state"]["planned_insert_rows"] == 1
        assert report["tables"]["komari_help"]["eligible_rows"] == 1
        assert report["tables"]["komari_help"]["skipped_auto_rows"] == 1

        dst_conn = await asyncpg.connect(**dst_scratch)
        try:
            assert await dst_conn.fetchval("SELECT COUNT(*) FROM user_favorability") == 0
            assert await dst_conn.fetchval("SELECT COUNT(*) FROM komari_knowledge") == 0
            assert await dst_conn.fetchval("SELECT COUNT(*) FROM komari_user_bans") == 0
            assert await dst_conn.fetchval("SELECT COUNT(*) FROM komari_help") == 0
        finally:
            await dst_conn.close()
    finally:
        await drop_scratch_database(str(src_scratch["database"]))
        await drop_scratch_database(str(dst_scratch["database"]))


@SKIP_NO_POSTGRES
@pytest.mark.asyncio
async def test_apply_idempotency_sequences_and_source_readonly() -> None:
    token = uuid4().hex[:8]
    src_scratch = await recreate_scratch_database(f"_v132_apply_s_{token}")
    dst_scratch = await recreate_scratch_database(f"_v132_apply_d_{token}")
    src_url = scratch_url(str(src_scratch["database"]))
    dst_url = scratch_url(str(dst_scratch["database"]))

    try:
        src_conn = await asyncpg.connect(**src_scratch)
        try:
            await _seed_v132_source(src_conn, include_help=True)
        finally:
            await src_conn.close()

        boot = run_bootstrap(dst_url, "upgrade", "head")
        assert boot.returncode == 0, boot.stdout + boot.stderr

        first = _run_cli(
            "--source-dsn",
            src_url,
            "--target-dsn",
            dst_url,
            "--apply",
            "--json",
        )
        assert first.returncode == 0, first.stdout + first.stderr
        assert src_url not in (first.stdout + first.stderr)
        assert dst_url not in (first.stdout + first.stderr)
        first_report = json.loads(first.stdout)
        assert first_report["dry_run"] is False
        assert first_report["tables"]["user_favorability"]["inserted_rows"] == 2
        # ADR-0026 / TSK-229: the downstream idempotency ledger is retired, so
        # the script no longer migrates it and must not report the table.
        assert "user_favorability_adjustment_ledger" not in first_report["tables"]
        assert first_report["target_revision"] == "0002"
        assert first_report["tables"]["komari_knowledge"]["inserted_rows"] == 2
        assert first_report["tables"]["komari_user_bans"]["inserted_rows"] == 1
        assert (
            first_report["tables"]["komari_user_ban_notification_outbox"][
                "inserted_rows"
            ]
            == 1
        )
        assert first_report["tables"]["komari_help"]["inserted_rows"] == 1
        assert first_report["tables"]["komari_help"]["skipped_auto_rows"] == 1

        # Verify source DB was not modified at all
        src_conn = await asyncpg.connect(**src_scratch)
        try:
            assert await src_conn.fetchval("SELECT COUNT(*) FROM komari_help") == 2
            assert (
                await src_conn.fetchval(
                    "SELECT COUNT(*) FROM komari_knowledge WHERE embedding IS NOT NULL"
                )
                == 2
            )
            assert (
                await src_conn.fetchval(
                    "SELECT config_data::text FROM komari_plugin_configs WHERE plugin_name = 'komari_chat'"
                )
                == '{"secret": "legacy-must-not-migrate"}'
            )
        finally:
            await src_conn.close()

        # Verify target DB contents, NULL embeddings, and no retired config table
        dst_conn = await asyncpg.connect(**dst_scratch)
        try:
            assert (
                await dst_conn.fetchval(
                    "SELECT to_regclass('public.komari_plugin_configs')"
                )
                is None
            )
            favs = {
                str(r["user_id"]): int(r["favorability"])
                for r in await dst_conn.fetch(
                    "SELECT user_id, favorability FROM user_favorability"
                )
            }
            assert favs == {"10001": 85, "10002": 210}

            k_rows = await dst_conn.fetch(
                "SELECT id, category, keywords, content, notes, source_key, embedding "
                "FROM komari_knowledge ORDER BY id"
            )
            assert [(r["id"], r["category"], r["source_key"], r["embedding"]) for r in k_rows] == [
                (10, "character", None, None),
                (25, "custom", "proposal:25", None),
            ]

            h_rows = await dst_conn.fetch(
                "SELECT id, title, content, is_auto_generated, embedding "
                "FROM komari_help ORDER BY id"
            )
            assert [(r["id"], r["title"], r["is_auto_generated"], r["embedding"]) for r in h_rows] == [
                (5, "神人榜用法", False, None),
            ]
            assert (
                await dst_conn.fetchval(
                    "SELECT revision FROM komari_user_ban_cache_state WHERE singleton_id = 1"
                )
                >= 7
            )
        finally:
            await dst_conn.close()

        # Second --apply must be idempotent
        second = _run_cli(
            "--source-dsn",
            src_url,
            "--target-dsn",
            dst_url,
            "--apply",
            "--json",
        )
        assert second.returncode == 0, second.stdout + second.stderr
        second_report = json.loads(second.stdout)
        for table_name in (
            "user_favorability",
            "komari_knowledge",
            "komari_user_bans",
            "komari_user_ban_notification_outbox",
            "komari_help",
        ):
            assert second_report["tables"][table_name]["inserted_rows"] == 0

        # Sequence advancement allows inserting new knowledge & help rows without PK collision
        dst_conn = await asyncpg.connect(**dst_scratch)
        try:
            new_k_id = await dst_conn.fetchval(
                "INSERT INTO komari_knowledge (category, keywords, content) "
                "VALUES ('general', ARRAY['测试'], '新增测试知识') RETURNING id"
            )
            new_h_id = await dst_conn.fetchval(
                "INSERT INTO komari_help (category, keywords, title, content, is_auto_generated) "
                "VALUES ('other', ARRAY['测试'], '新增帮助', '新增帮助正文', FALSE) RETURNING id"
            )
            assert int(new_k_id) > 25
            assert int(new_h_id) > 5
        finally:
            await dst_conn.close()
    finally:
        await drop_scratch_database(str(src_scratch["database"]))
        await drop_scratch_database(str(dst_scratch["database"]))


@SKIP_NO_POSTGRES
@pytest.mark.asyncio
async def test_missing_optional_help_table_skips_smoothly() -> None:
    token = uuid4().hex[:8]
    src_scratch = await recreate_scratch_database(f"_v132_nohelp_s_{token}")
    dst_scratch = await recreate_scratch_database(f"_v132_nohelp_d_{token}")
    src_url = scratch_url(str(src_scratch["database"]))
    dst_url = scratch_url(str(dst_scratch["database"]))

    try:
        src_conn = await asyncpg.connect(**src_scratch)
        try:
            await _seed_v132_source(src_conn, include_help=False)
        finally:
            await src_conn.close()

        boot = run_bootstrap(dst_url, "upgrade", "head")
        assert boot.returncode == 0, boot.stdout + boot.stderr

        result = _run_cli(
            "--source-dsn",
            src_url,
            "--target-dsn",
            dst_url,
            "--apply",
            "--json",
        )
        assert result.returncode == 0, result.stdout + result.stderr
        report = json.loads(result.stdout)
        assert report["tables"]["komari_help"]["status"] == "skipped_missing_source_table"
        assert report["tables"]["user_favorability"]["inserted_rows"] == 2
        assert report["tables"]["komari_knowledge"]["inserted_rows"] == 2
        assert report["tables"]["komari_user_bans"]["inserted_rows"] == 1
    finally:
        await drop_scratch_database(str(src_scratch["database"]))
        await drop_scratch_database(str(dst_scratch["database"]))


@SKIP_NO_POSTGRES
@pytest.mark.asyncio
async def test_migrated_target_chains_with_vector_sync_and_semantic_search() -> None:
    token = uuid4().hex[:8]
    src_scratch = await recreate_scratch_database(f"_v132_vsync_s_{token}")
    dst_scratch = await recreate_scratch_database(f"_v132_vsync_d_{token}")
    src_url = scratch_url(str(src_scratch["database"]))
    dst_url = scratch_url(str(dst_scratch["database"]))

    try:
        src_conn = await asyncpg.connect(**src_scratch)
        try:
            await _seed_v132_source(src_conn, include_help=True)
        finally:
            await src_conn.close()

        boot = run_bootstrap(dst_url, "upgrade", "head")
        assert boot.returncode == 0, boot.stdout + boot.stderr

        migrated = _run_cli(
            "--source-dsn",
            src_url,
            "--target-dsn",
            dst_url,
            "--apply",
            "--json",
        )
        assert migrated.returncode == 0, migrated.stdout + migrated.stderr

        async with _MockEmbeddingServer(dimension=16) as mock_srv:
            env = os.environ.copy()
            env["PYTHONPATH"] = str(PROJECT_ROOT)
            env["SQLALCHEMY_DATABASE_URL"] = dst_url
            env["EMBEDDING_MODEL"] = "v2-migrated-model-16"
            env["EMBEDDING_API_URL"] = mock_srv.url
            env["EMBEDDING_DIMENSION"] = "16"
            env["EMBEDDING_API_KEY"] = "test-key"

            sync_res = await _run_vector_sync_cli(env)
            assert sync_res.returncode == 0, sync_res.stdout + sync_res.stderr

            dst_conn = await asyncpg.connect(**dst_scratch)
            try:
                assert (
                    await dst_conn.fetchval(
                        "SELECT COUNT(*) FROM komari_knowledge WHERE embedding IS NULL"
                    )
                    == 0
                )
                assert (
                    await dst_conn.fetchval(
                        "SELECT COUNT(*) FROM komari_help WHERE embedding IS NULL"
                    )
                    == 0
                )
                state_rows = await dst_conn.fetch(
                    "SELECT table_name, embedding_model, embedding_dimension, index_kind "
                    "FROM komari_vector_index_state ORDER BY table_name"
                )
                assert [dict(r) for r in state_rows] == [
                    {
                        "table_name": "komari_help",
                        "embedding_model": "v2-migrated-model-16",
                        "embedding_dimension": 16,
                        "index_kind": "hnsw",
                    },
                    {
                        "table_name": "komari_knowledge",
                        "embedding_model": "v2-migrated-model-16",
                        "embedding_dimension": 16,
                        "index_kind": "hnsw",
                    },
                ]
            finally:
                await dst_conn.close()

            pg_pool = await asyncpg.create_pool(
                dsn=dst_url.replace("postgresql+asyncpg://", "postgresql://")
            )
            assert pg_pool is not None
            embed_svc = EmbeddingService(
                merge_embedding_config(
                    EmbeddingStartupConfig(
                        embedding_model="v2-migrated-model-16",
                        embedding_api_url=mock_srv.url,
                        embedding_dimension=16,
                        embedding_api_key="test-key",
                    ),
                    EmbeddingTuningSchema(),
                )
            )
            orig_k_mode = know_engine_mod.state.nonebot_mode
            orig_k_cfg = know_engine_mod.state.standalone_config
            orig_h_mode = help_engine_mod.state.nonebot_mode
            orig_h_cfg = help_engine_mod.state.standalone_config
            know_engine_mod.state.nonebot_mode = False
            know_engine_mod.state.standalone_config = KnowledgeConfigSchema(
                knowledge_enabled=True,
                similarity_threshold=0.0,
            )
            help_engine_mod.state.nonebot_mode = False
            help_engine_mod.state.standalone_config = HelpConfigSchema(
                help_enabled=True,
                similarity_threshold=0.0,
            )
            k_engine = KnowledgeEngine()
            h_engine = HelpEngine()
            try:
                k_engine._pool = pg_pool
                k_engine._embedding_service = embed_svc
                k_engine._initialized = True
                h_engine._pool = pg_pool
                h_engine._embedding_service = embed_svc
                h_engine._initialized = True

                k_results = await k_engine.search("小鞠知花非常喜欢吃布丁", limit=5)
                assert any("小鞠知花非常喜欢吃布丁" in r.content for r in k_results)

                h_results = await h_engine.search("神人榜用法", limit=5)
                assert any(r.title == "神人榜用法" for r in h_results)
            finally:
                await k_engine.close()
                await h_engine.close()
                await embed_svc.cleanup()
                await pg_pool.close()
                know_engine_mod.state.nonebot_mode = orig_k_mode
                know_engine_mod.state.standalone_config = orig_k_cfg
                help_engine_mod.state.nonebot_mode = orig_h_mode
                help_engine_mod.state.standalone_config = orig_h_cfg
    finally:
        await drop_scratch_database(str(src_scratch["database"]))
        await drop_scratch_database(str(dst_scratch["database"]))
