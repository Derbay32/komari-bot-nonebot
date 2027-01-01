"""托管向量表启动前自动同步（TSK-214）单元测试与真实库端到端验收。"""

from __future__ import annotations

import asyncio
import hashlib
import os
import sys
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import asyncpg
import nonebot.plugin
import pytest
from aiohttp import web
from nonebot.config import Config

from komari_bot.config.embedding_config import (
    EmbeddingStartupConfig,
    merge_embedding_config,
)
from komari_bot.db.vector_sync import (
    MANAGED_VECTOR_TABLES,
    PGVECTOR_VECTOR_HNSW_MAX_DIMENSIONS,
    ManagedVectorTableSpec,
    TableVectorInspection,
    VectorIndexStateSnapshot,
    build_vector_index_statements,
    plan_table_sync,
    resolve_target_index_kind,
    sync_managed_vector_tables,
)
from komari_bot.plugins.embedding_provider import (
    DynamicConfigSchema,
    EmbeddingService,
    RemoteServiceRequestError,
)
from tests.db.tsk197_gate_support import (
    PROJECT_ROOT,
    SKIP_NO_POSTGRES,
    drop_scratch_database,
    recreate_scratch_database,
    run_bootstrap,
    scratch_url,
)
from tests.pg_support import reset_shared_orm_engine, to_asyncpg_url

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


async def _populate_singleton(conn: asyncpg.Connection, table: str) -> None:
    exists = await conn.fetchval(f'SELECT EXISTS (SELECT 1 FROM "{table}")')
    if exists:
        await conn.execute(f'UPDATE "{table}" SET revision = 207')
        return
    columns = await conn.fetch(
        "SELECT column_name, data_type FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = $1 "
        "AND column_default IS NULL AND is_nullable = 'NO' ORDER BY ordinal_position",
        table,
    )
    expressions = {
        "integer": "1",
        "bigint": "1",
        "boolean": "false",
        "double precision": "1.0",
        "real": "1.0",
        "jsonb": "'{}'::jsonb",
        "timestamp with time zone": "'2026-01-02T03:04:05Z'::timestamptz",
        "character varying": "'vector-sync-test'",
        "text": "'vector-sync-test'",
    }
    names = ", ".join(f'"{row["column_name"]}"' for row in columns)
    values = ", ".join(expressions[row["data_type"]] for row in columns)
    await conn.execute(f'INSERT INTO "{table}" ({names}) VALUES ({values})')


async def _run_vector_sync_cli(
    env: dict[str, str],
    *args: str,
) -> tuple[int, str, str]:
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
    return (
        proc.returncode,
        stdout_bytes.decode("utf-8", errors="replace"),
        stderr_bytes.decode("utf-8", errors="replace"),
    )


class _FakeTransaction:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        del exc_type, exc, tb


class _FakeAcquire:
    def __init__(self, conn: "_FakeSyncConnection") -> None:
        self._conn = conn

    async def __aenter__(self) -> "_FakeSyncConnection":
        return self._conn

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        del exc_type, exc, tb


class _FakeSyncPool:
    def __init__(self, conn: "_FakeSyncConnection") -> None:
        self._conn = conn

    def acquire(self) -> _FakeAcquire:
        return _FakeAcquire(self._conn)


class _FakeSyncConnection:
    def __init__(
        self,
        *,
        actual_dimension: int = 4096,
        actual_index_kind: str = "none",
        state_model: str = "bge-4096",
        state_dimension: int = 4096,
        state_index_kind: str = "none",
        row_count: int = 2,
    ) -> None:
        self.actual_dimension = actual_dimension
        self.actual_index_kind = actual_index_kind
        self.state_model = state_model
        self.state_dimension = state_dimension
        self.state_index_kind = state_index_kind
        self.row_count = row_count
        self.executed_sql: list[tuple[str, tuple[Any, ...]]] = []

    def transaction(self) -> _FakeTransaction:
        return _FakeTransaction()

    async def fetchval(self, query: str, *args: object) -> object:
        if "to_regclass" in query:
            return True
        if "pg_available_extensions" in query:
            return False
        del args
        return None

    async def fetchrow(self, query: str, *args: object) -> dict[str, object] | None:
        if "pg_attribute" in query:
            return {"data_type": f"vector({self.actual_dimension})"}
        if "komari_vector_index_state" in query:
            return {
                "table_name": str(args[0]),
                "embedding_model": self.state_model,
                "embedding_dimension": self.state_dimension,
                "index_kind": self.state_index_kind,
            }
        if "null_embedding_count" in query:
            return {"row_count": self.row_count, "null_embedding_count": 0}
        return None

    async def fetch(self, query: str, *args: object) -> list[dict[str, object]]:
        if "pg_index" in query:
            if self.actual_index_kind in {"hnsw", "diskann"}:
                table_name = str(args[0])
                return [
                    {
                        "index_name": f"idx_{table_name}_embedding",
                        "access_method": self.actual_index_kind,
                    }
                ]
            return []
        return []

    async def execute(self, query: str, *args: object) -> str:
        self.executed_sql.append((query, args))
        return "OK"

    async def executemany(self, query: str, args: object) -> None:
        self.executed_sql.append((query, (args,)))


class _MockEmbeddingServer:
    """本地可控 OpenAI 兼容 /v1/embeddings 测试服务端。"""

    def __init__(
        self,
        *,
        dimension: int,
        fail_probe: bool = False,
        fail_on_call: int | None = None,
        wrong_dimension_on_call: int | None = None,
    ) -> None:
        self.dimension = dimension
        self.fail_probe = fail_probe
        self.fail_on_call = fail_on_call
        self.wrong_dimension_on_call = wrong_dimension_on_call
        self.requests: list[dict[str, Any]] = []
        self._runner: web.AppRunner | None = None
        self.url: str = ""

    def _vector_for_text(self, text: str, dim: int) -> list[float]:
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        return [
            round(((digest[idx % len(digest)] + 1) / 256.0), 6) for idx in range(dim)
        ]

    async def _handle(self, request: web.Request) -> web.Response:
        body = await request.json()
        call_index = len(self.requests) + 1
        self.requests.append(
            {
                "headers": dict(request.headers),
                "body": body,
            }
        )
        if self.fail_probe and call_index == 1:
            return web.json_response({"error": "probe failed"}, status=500)
        if self.fail_on_call is not None and call_index >= self.fail_on_call:
            return web.json_response({"error": "batch failed"}, status=500)

        inputs = body["input"]
        if isinstance(inputs, str):
            inputs = [inputs]
        vec_dim = (
            max(1, self.dimension - 1)
            if self.wrong_dimension_on_call == call_index
            else self.dimension
        )
        data = [
            {
                "object": "embedding",
                "index": idx,
                "embedding": self._vector_for_text(str(text), vec_dim),
            }
            for idx, text in enumerate(inputs)
        ]
        return web.json_response({"object": "list", "data": data})

    async def __aenter__(self) -> "_MockEmbeddingServer":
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


def _make_service(
    *,
    model: str,
    api_url: str,
    dimension: int,
    api_key: str = "",
) -> tuple[EmbeddingStartupConfig, EmbeddingService]:
    startup = EmbeddingStartupConfig(
        embedding_model=model,
        embedding_api_url=api_url,
        embedding_dimension=dimension,
        embedding_api_key=api_key,
    )
    tuning = DynamicConfigSchema(
        request_retry_attempts=1, request_retry_backoff_seconds=0.0
    )
    return startup, EmbeddingService(merge_embedding_config(startup, tuning))


async def _inspect_pg_state(
    conn: asyncpg.Connection,
) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for spec in MANAGED_VECTOR_TABLES:
        dim_type = await conn.fetchval(
            """
            SELECT pg_catalog.format_type(a.atttypid, a.atttypmod)
            FROM pg_attribute a
            JOIN pg_class c ON c.oid = a.attrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = current_schema()
              AND c.relname = $1
              AND a.attname = 'embedding'
              AND a.attnum > 0
              AND NOT a.attisdropped
            """,
            spec.table_name,
        )
        indexes = await conn.fetch(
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
            """,
            spec.table_name,
        )
        state_row = await conn.fetchrow(
            "SELECT embedding_model, embedding_dimension, index_kind "
            "FROM komari_vector_index_state WHERE table_name = $1",
            spec.table_name,
        )
        result[spec.table_name] = {
            "column_type": str(dim_type),
            "indexes": [
                (str(r["index_name"]), str(r["access_method"])) for r in indexes
            ],
            "state": dict(state_row) if state_row is not None else None,
        }
    return result


# ---------------------------------------------------------------------------
# Unit tests (no database required)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("dimension", "vectorscale_available", "expected"),
    [
        (1, False, "hnsw"),
        (512, False, "hnsw"),
        (2000, False, "hnsw"),
        (2000, True, "hnsw"),
        (2001, True, "diskann"),
        (4096, True, "diskann"),
        (16000, True, "diskann"),
        (2001, False, "none"),
        (4096, False, "none"),
        (16000, False, "none"),
    ],
)
def test_resolve_target_index_kind_policy(
    dimension: int,
    *,
    vectorscale_available: bool,
    expected: str,
) -> None:
    assert (
        resolve_target_index_kind(
            dimension, vectorscale_available=vectorscale_available
        )
        == expected
    )


@pytest.mark.parametrize("bad_dimension", [0, -5, 16001])
def test_resolve_target_index_kind_rejects_out_of_bounds(bad_dimension: int) -> None:
    with pytest.raises(ValueError, match="非法 embedding 维度"):
        resolve_target_index_kind(bad_dimension, vectorscale_available=True)


def test_hnsw_max_dimensions_matches_pgvector_limit() -> None:
    assert PGVECTOR_VECTOR_HNSW_MAX_DIMENSIONS == 2000


def test_build_vector_index_statements_for_all_kinds() -> None:
    spec = ManagedVectorTableSpec(
        table_name="komari_knowledge",
        index_name="idx_komari_knowledge_embedding",
        text_columns=("content",),
    )

    hnsw_sql = build_vector_index_statements(spec, "hnsw")
    assert hnsw_sql == (
        "CREATE INDEX idx_komari_knowledge_embedding "
        "ON komari_knowledge "
        "USING hnsw (embedding vector_cosine_ops) "
        "WITH (m = 16, ef_construction = 64)",
    )

    diskann_sql = build_vector_index_statements(spec, "diskann")
    assert diskann_sql[0] == "CREATE EXTENSION IF NOT EXISTS vectorscale CASCADE"
    assert "USING diskann (embedding vector_cosine_ops)" in diskann_sql[1]

    assert build_vector_index_statements(spec, "none") == ()


def test_plan_table_sync_state_machine() -> None:
    spec = MANAGED_VECTOR_TABLES[0]
    matching_state = VectorIndexStateSnapshot(
        table_name=spec.table_name,
        embedding_model="bge-m3",
        embedding_dimension=1024,
        index_kind="hnsw",
    )

    # 1. Exact match -> skip
    assert (
        plan_table_sync(
            TableVectorInspection(
                spec=spec,
                state=matching_state,
                actual_dimension=1024,
                actual_index_kind="hnsw",
                existing_vector_indexes=("idx_komari_knowledge_embedding",),
                row_count=10,
                null_embedding_count=0,
            ),
            target_model="bge-m3",
            target_dimension=1024,
            target_index_kind="hnsw",
        ).action
        == "skip"
    )

    # 2. Empty table mismatch -> align_empty
    assert (
        plan_table_sync(
            TableVectorInspection(
                spec=spec,
                state=None,
                actual_dimension=512,
                actual_index_kind="hnsw",
                existing_vector_indexes=("idx_komari_knowledge_embedding",),
                row_count=0,
                null_embedding_count=0,
            ),
            target_model="bge-4096",
            target_dimension=4096,
            target_index_kind="none",
        ).action
        == "align_empty"
    )

    # 3. Same model & dim, index upgrade none -> diskann -> rebuild_index_only
    assert (
        plan_table_sync(
            TableVectorInspection(
                spec=spec,
                state=VectorIndexStateSnapshot(
                    table_name=spec.table_name,
                    embedding_model="bge-4096",
                    embedding_dimension=4096,
                    index_kind="none",
                ),
                actual_dimension=4096,
                actual_index_kind="none",
                existing_vector_indexes=(),
                row_count=5,
                null_embedding_count=0,
            ),
            target_model="bge-4096",
            target_dimension=4096,
            target_index_kind="diskann",
        ).action
        == "rebuild_index_only"
    )

    # 4. Populated with model/dim/null/empty-model mismatch -> recompute
    for state_override, dim_override, nulls in (
        (
            VectorIndexStateSnapshot(spec.table_name, "", 1024, "hnsw"),
            1024,
            0,
        ),
        (
            VectorIndexStateSnapshot(spec.table_name, "old-model", 1024, "hnsw"),
            1024,
            0,
        ),
        (matching_state, 512, 0),
        (matching_state, 1024, 1),
    ):
        assert (
            plan_table_sync(
                TableVectorInspection(
                    spec=spec,
                    state=state_override,
                    actual_dimension=dim_override,
                    actual_index_kind="hnsw",
                    existing_vector_indexes=("idx_komari_knowledge_embedding",),
                    row_count=3,
                    null_embedding_count=nulls,
                ),
                target_model="bge-m3",
                target_dimension=1024,
                target_index_kind="hnsw",
            ).action
            == "recompute"
        )


@pytest.mark.asyncio
async def test_vectorscale_available_branch_emits_diskann_without_recomputing() -> None:
    conn = _FakeSyncConnection(
        actual_dimension=4096,
        actual_index_kind="none",
        state_model="bge-4096",
        state_dimension=4096,
        state_index_kind="none",
        row_count=3,
    )
    pool = _FakeSyncPool(conn)
    startup = EmbeddingStartupConfig(
        embedding_model="bge-4096",
        embedding_api_url="https://embed.invalid/v1/embeddings",
        embedding_dimension=4096,
    )

    results = await sync_managed_vector_tables(
        pool=pool,
        startup_config=startup,
        embedding_service=None,
        dry_run=False,
        vectorscale_available_override=True,
    )

    assert [item.action for item in results] == [
        "rebuild_index_only",
        "rebuild_index_only",
    ]
    assert [item.target_index_kind for item in results] == ["diskann", "diskann"]
    executed = [sql for sql, _ in conn.executed_sql]
    assert "CREATE EXTENSION IF NOT EXISTS vectorscale CASCADE" in executed
    assert any(
        "CREATE INDEX idx_komari_knowledge_embedding ON komari_knowledge USING diskann"
        in sql
        for sql in executed
    )
    assert any(
        "CREATE INDEX idx_komari_help_embedding ON komari_help USING diskann" in sql
        for sql in executed
    )


# ---------------------------------------------------------------------------
# Real PostgreSQL + local HTTP server E2E tests
# ---------------------------------------------------------------------------


@SKIP_NO_POSTGRES
@pytest.mark.asyncio
async def test_e2e_empty_align_dry_run_and_skip_via_cli_and_module(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scratch = await recreate_scratch_database(f"_vsync_empty_{uuid4().hex[:8]}")
    url = scratch_url(str(scratch["database"]))
    try:
        res = run_bootstrap(url, "upgrade", "head")
        assert res.returncode == 0, f"{res.stdout}\n{res.stderr}"

        async with _MockEmbeddingServer(dimension=4096) as server:
            env = os.environ.copy()
            env.update(
                {
                    "PYTHONPATH": str(PROJECT_ROOT),
                    "SQLALCHEMY_DATABASE_URL": url,
                    "EMBEDDING_MODEL": "qwen3-4096",
                    "EMBEDDING_API_URL": server.url,
                    "EMBEDDING_DIMENSION": "4096",
                    "EMBEDDING_API_KEY": "",
                }
            )

            # 1. --dry-run previews without modifying DB or calling API
            dry_rc, dry_stdout, dry_stderr = await _run_vector_sync_cli(
                env, "--dry-run"
            )
            assert dry_rc == 0, dry_stderr
            assert "action=align_empty" in dry_stdout
            assert server.requests == []

            conn = await asyncpg.connect(**scratch)
            try:
                before = await _inspect_pg_state(conn)
                assert before["komari_knowledge"]["column_type"] == "vector(512)"
                assert before["komari_help"]["column_type"] == "vector(512)"
            finally:
                await conn.close()

            # 2. Missing EMBEDDING_MODEL fails fast with non-zero exit
            bad_env = dict(env)
            bad_env["EMBEDDING_MODEL"] = ""
            bad_rc, _bad_out, _bad_err = await _run_vector_sync_cli(bad_env)
            assert bad_rc != 0

            # 3. Real CLI sync aligns empty tables to 4096 with 0 HTTP calls
            sync_rc, _sync_stdout, sync_stderr = await _run_vector_sync_cli(env)
            assert sync_rc == 0, sync_stderr
            assert server.requests == []

            conn = await asyncpg.connect(**scratch)
            try:
                vectorscale_installed = bool(
                    await conn.fetchval(
                        "SELECT EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'vectorscale')"
                    )
                )
                expected_kind = "diskann" if vectorscale_installed else "none"
                after = await _inspect_pg_state(conn)
                for table in ("komari_knowledge", "komari_help"):
                    assert after[table]["column_type"] == "vector(4096)"
                    assert after[table]["state"] == {
                        "embedding_model": "qwen3-4096",
                        "embedding_dimension": 4096,
                        "index_kind": expected_kind,
                    }
                    if expected_kind == "diskann":
                        assert len(after[table]["indexes"]) == 1
                        assert after[table]["indexes"][0][1] == "diskann"
                    else:
                        assert after[table]["indexes"] == []

                # 4. Second run skips with 0 HTTP calls
                skip_rc, skip_stdout, skip_stderr = await _run_vector_sync_cli(env)
                assert skip_rc == 0, skip_stderr
                assert "action=skip" in skip_stdout
                assert server.requests == []
            finally:
                await conn.close()
    finally:
        monkeypatch.undo()
        await drop_scratch_database(str(scratch["database"]))


@SKIP_NO_POSTGRES
@pytest.mark.asyncio
async def test_e2e_populated_recompute_4096_with_disabled_switches_and_engines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scratch = await recreate_scratch_database(f"_vsync_4096_{uuid4().hex[:8]}")
    url = scratch_url(str(scratch["database"]))
    try:
        res = run_bootstrap(url, "upgrade", "head")
        assert res.returncode == 0, f"{res.stdout}\n{res.stderr}"

        vec_512 = "[" + ",".join(["0.1"] * 512) + "]"
        conn = await asyncpg.connect(**scratch)
        try:
            await _populate_singleton(conn, "komari_knowledge_config")
            await conn.execute(
                "UPDATE komari_knowledge_config SET knowledge_enabled = FALSE WHERE id = 1"
            )
            await _populate_singleton(conn, "komari_help_config")
            await conn.execute(
                "UPDATE komari_help_config SET help_enabled = FALSE WHERE id = 1"
            )
            await conn.execute(
                """
                INSERT INTO komari_embedding_provider_config (
                    id, revision, updated_at,
                    request_connect_timeout_seconds, request_read_timeout_seconds,
                    request_total_timeout_seconds, request_retry_attempts,
                    request_retry_backoff_seconds, response_max_bytes
                )
                VALUES (1, 1, CURRENT_TIMESTAMP, 11.5, 30.0, 45.0, 2, 0.25, 16777216)
                ON CONFLICT (id) DO UPDATE
                SET request_connect_timeout_seconds = EXCLUDED.request_connect_timeout_seconds,
                    response_max_bytes = EXCLUDED.response_max_bytes
                """
            )
            await conn.execute(
                "INSERT INTO komari_knowledge (content, keywords, category, embedding) "
                "VALUES ('小鞠喜欢焦糖布丁', ARRAY['布丁'], 'character', $1::vector), "
                "('文艺部活动室在旧校舍', ARRAY['文艺部'], 'general', $1::vector)",
                vec_512,
            )
            await conn.execute(
                "INSERT INTO komari_help (title, content, keywords, category, embedding) "
                "VALUES ('帮助命令', '输入 .docs 查询使用说明', ARRAY['docs'], 'other', $1::vector), "
                "('抽签说明', '输入 .sr 抽取今日神人榜', ARRAY['sr'], 'other', $1::vector)",
                vec_512,
            )
            await conn.execute(
                """
                UPDATE komari_vector_index_state
                SET embedding_model = 'old-512', embedding_dimension = 512, index_kind = 'hnsw'
                """
            )
        finally:
            await conn.close()

        async with _MockEmbeddingServer(dimension=4096) as server:
            startup, service = _make_service(
                model="qwen3-4096",
                api_url=server.url,
                dimension=4096,
                api_key="",
            )
            pool = await asyncpg.create_pool(
                dsn=to_asyncpg_url(scratch_url(str(scratch["database"])))
            )
            assert pool is not None
            try:
                results = await sync_managed_vector_tables(
                    pool=pool,
                    startup_config=startup,
                    embedding_service=service,
                    dry_run=False,
                    batch_size=1,
                )
            finally:
                await service.cleanup()
                await pool.close()

            assert [r.action for r in results] == ["recompute", "recompute"]
            assert [r.recomputed_rows for r in results] == [2, 2]
            assert len(server.requests) == 5  # 1 probe + 2 knowledge + 2 help
            for req in server.requests:
                assert "Authorization" not in req["headers"]
                assert req["body"]["model"] == "qwen3-4096"
                assert req["body"]["dimensions"] == 4096
            sent_inputs = [
                item
                for req in server.requests[1:]
                for item in (
                    req["body"]["input"]
                    if isinstance(req["body"]["input"], list)
                    else [req["body"]["input"]]
                )
            ]
            assert sent_inputs == [
                "小鞠喜欢焦糖布丁",
                "文艺部活动室在旧校舍",
                "帮助命令\n输入 .docs 查询使用说明",
                "抽签说明\n输入 .sr 抽取今日神人榜",
            ]

            conn = await asyncpg.connect(**scratch)
            try:
                vectorscale_installed = bool(
                    await conn.fetchval(
                        "SELECT EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'vectorscale')"
                    )
                )
                expected_kind = "diskann" if vectorscale_installed else "none"
                state = await _inspect_pg_state(conn)
                for table in ("komari_knowledge", "komari_help"):
                    assert state[table]["column_type"] == "vector(4096)"
                    assert state[table]["state"] == {
                        "embedding_model": "qwen3-4096",
                        "embedding_dimension": 4096,
                        "index_kind": expected_kind,
                    }
            finally:
                await conn.close()

            # Verify standalone KnowledgeEngine & HelpEngine work end-to-end at 4096
            monkeypatch.setenv("EMBEDDING_MODEL", "qwen3-4096")
            monkeypatch.setenv("EMBEDDING_API_URL", server.url)
            monkeypatch.setenv("EMBEDDING_DIMENSION", "4096")
            monkeypatch.setenv("EMBEDDING_API_KEY", "")
            monkeypatch.setattr(
                nonebot.plugin,
                "get_driver",
                lambda: (_ for _ in ()).throw(ValueError("standalone")),
            )

            from komari_bot.plugins.komari_help import engine as help_engine_mod
            from komari_bot.plugins.komari_knowledge import engine as know_engine_mod
            from komari_bot.plugins.komari_knowledge.engine import (
                create_standalone_knowledge_engine,
            )

            orig_h_mode = help_engine_mod.state.nonebot_mode
            orig_h_cfg = help_engine_mod.state.standalone_config
            help_engine_mod.state.nonebot_mode = False
            help_engine_mod.state.standalone_config = (
                help_engine_mod.DynamicConfigSchema(
                    help_enabled=True, similarity_threshold=0.0
                )
            )

            pg_pool = await asyncpg.create_pool(dsn=to_asyncpg_url(url))
            assert pg_pool is not None
            monkeypatch.setattr(
                help_engine_mod, "get_shared_orm_connection_pool", lambda: pg_pool
            )

            # 知识库走 ADR-0020 显式独立工厂：连接池、配置对象显式传入，
            # 独立嵌入服务由 dotenv + PG 调优参数构造。
            k_engine = await create_standalone_knowledge_engine(
                pool=pg_pool,
                config=know_engine_mod.DynamicConfigSchema(
                    knowledge_enabled=True, similarity_threshold=0.0
                ),
            )
            h_engine = help_engine_mod.HelpEngine()
            try:
                await k_engine.initialize()
                await h_engine.initialize()

                k_service = k_engine.embedding_service
                assert k_service is not None
                assert k_service.config.request_connect_timeout_seconds == 11.5
                assert (
                    h_engine._embedding_service.config.request_connect_timeout_seconds
                    == 11.5
                )

                k_results = await k_engine.search("小鞠喜欢焦糖布丁", limit=5)
                assert any("小鞠喜欢焦糖布丁" in r.content for r in k_results)

                h_results = await h_engine.search("帮助命令", limit=5)
                assert any(r.title == "帮助命令" for r in h_results)
            finally:
                await k_engine.close()
                await h_engine.close()
                await pg_pool.close()
                help_engine_mod.state.nonebot_mode = orig_h_mode
                help_engine_mod.state.standalone_config = orig_h_cfg
    finally:
        await drop_scratch_database(str(scratch["database"]))


@SKIP_NO_POSTGRES
@pytest.mark.asyncio
async def test_e2e_same_dimension_model_change_and_failure_atomicity() -> None:
    scratch = await recreate_scratch_database(f"_vsync_atom_{uuid4().hex[:8]}")
    url = scratch_url(str(scratch["database"]))
    try:
        res = run_bootstrap(url, "upgrade", "head")
        assert res.returncode == 0, f"{res.stdout}\n{res.stderr}"

        sentinel_vec = "[" + ",".join(["0.5"] * 512) + "]"
        conn = await asyncpg.connect(**scratch)
        try:
            await conn.execute(
                "INSERT INTO komari_knowledge (content, keywords, category, embedding) "
                "VALUES ('知识A', ARRAY['A'], 'general', $1::vector), "
                "('知识B', ARRAY['B'], 'general', $1::vector)",
                sentinel_vec,
            )
            await conn.execute(
                "INSERT INTO komari_help (title, content, keywords, category, embedding) "
                "VALUES ('标题A', '正文A', ARRAY['A'], 'other', $1::vector)",
                sentinel_vec,
            )
            await conn.execute(
                "UPDATE komari_vector_index_state "
                "SET embedding_model = 'model-a', embedding_dimension = 512, index_kind = 'hnsw'"
            )
            before_k_vec = await conn.fetchval(
                "SELECT embedding::text FROM komari_knowledge ORDER BY id LIMIT 1"
            )
            before_h_vec = await conn.fetchval(
                "SELECT embedding::text FROM komari_help ORDER BY id LIMIT 1"
            )
        finally:
            await conn.close()

        pg_dsn = to_asyncpg_url(url)

        # 1. Probe failure keeps original schema, vectors, indexes, and state intact
        async with _MockEmbeddingServer(
            dimension=4096, fail_probe=True
        ) as probe_fail_srv:
            startup, service = _make_service(
                model="model-4096",
                api_url=probe_fail_srv.url,
                dimension=4096,
            )
            pool = await asyncpg.create_pool(dsn=pg_dsn)
            assert pool is not None
            try:
                with pytest.raises(RemoteServiceRequestError):
                    await sync_managed_vector_tables(
                        pool=pool,
                        startup_config=startup,
                        embedding_service=service,
                        dry_run=False,
                    )
            finally:
                await service.cleanup()
                await pool.close()

        # 2. Mid-batch failure (call 3 fails after probe + first batch) also leaves DB untouched
        async with _MockEmbeddingServer(
            dimension=4096, fail_on_call=3
        ) as batch_fail_srv:
            startup, service = _make_service(
                model="model-4096",
                api_url=batch_fail_srv.url,
                dimension=4096,
            )
            pool = await asyncpg.create_pool(dsn=pg_dsn)
            assert pool is not None
            try:
                with pytest.raises(RemoteServiceRequestError):
                    await sync_managed_vector_tables(
                        pool=pool,
                        startup_config=startup,
                        embedding_service=service,
                        dry_run=False,
                        batch_size=1,
                    )
            finally:
                await service.cleanup()
                await pool.close()

        conn = await asyncpg.connect(**scratch)
        try:
            state_after_fail = await _inspect_pg_state(conn)
            for table in ("komari_knowledge", "komari_help"):
                assert state_after_fail[table]["column_type"] == "vector(512)"
                assert state_after_fail[table]["state"] == {
                    "embedding_model": "model-a",
                    "embedding_dimension": 512,
                    "index_kind": "hnsw",
                }
                assert state_after_fail[table]["indexes"][0][1] == "hnsw"
            assert (
                await conn.fetchval(
                    "SELECT embedding::text FROM komari_knowledge ORDER BY id LIMIT 1"
                )
                == before_k_vec
            )
            assert (
                await conn.fetchval(
                    "SELECT embedding::text FROM komari_help ORDER BY id LIMIT 1"
                )
                == before_h_vec
            )
        finally:
            await conn.close()

        # 3. Same-dimension model change (512 -> 512 model-b) recomputes vectors & updates state
        async with _MockEmbeddingServer(dimension=512) as same_dim_srv:
            startup, service = _make_service(
                model="model-b",
                api_url=same_dim_srv.url,
                dimension=512,
            )
            pool = await asyncpg.create_pool(dsn=pg_dsn)
            assert pool is not None
            try:
                results = await sync_managed_vector_tables(
                    pool=pool,
                    startup_config=startup,
                    embedding_service=service,
                    dry_run=False,
                )
            finally:
                await service.cleanup()
                await pool.close()

            assert [r.action for r in results] == ["recompute", "recompute"]
            assert (
                len(same_dim_srv.requests) == 3
            )  # 1 probe + 1 knowledge batch + 1 help batch

        conn = await asyncpg.connect(**scratch)
        try:
            state_after_same = await _inspect_pg_state(conn)
            for table in ("komari_knowledge", "komari_help"):
                assert state_after_same[table]["column_type"] == "vector(512)"
                assert state_after_same[table]["state"] == {
                    "embedding_model": "model-b",
                    "embedding_dimension": 512,
                    "index_kind": "hnsw",
                }
                assert state_after_same[table]["indexes"][0][1] == "hnsw"
            assert (
                await conn.fetchval(
                    "SELECT embedding::text FROM komari_knowledge ORDER BY id LIMIT 1"
                )
                != before_k_vec
            )
            assert (
                await conn.fetchval(
                    "SELECT embedding::text FROM komari_help ORDER BY id LIMIT 1"
                )
                != before_h_vec
            )
        finally:
            await conn.close()
    finally:
        await drop_scratch_database(str(scratch["database"]))


@SKIP_NO_POSTGRES
@pytest.mark.asyncio
async def test_e2e_embedding_provider_startup_fallback_sync_under_advisory_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import komari_bot.plugins.embedding_provider as plugin_module

    scratch = await recreate_scratch_database(f"_vsync_plugin_{uuid4().hex[:8]}")
    url = scratch_url(str(scratch["database"]))
    try:
        res = run_bootstrap(url, "upgrade", "head")
        assert res.returncode == 0, f"{res.stdout}\n{res.stderr}"

        await reset_shared_orm_engine()
        driver = nonebot.get_driver()
        original_db_url = driver.config.sqlalchemy_database_url
        monkeypatch.setattr(driver.config, "sqlalchemy_database_url", url)

        async with _MockEmbeddingServer(dimension=1024) as server:

            class _Manager:
                async def get_async(self) -> DynamicConfigSchema:
                    return DynamicConfigSchema()

            pg_pool = await asyncpg.create_pool(dsn=to_asyncpg_url(url))
            assert pg_pool is not None
            monkeypatch.setattr(plugin_module, "config_manager", _Manager())
            monkeypatch.setattr(
                plugin_module, "is_orm_database_url_configured", lambda: True
            )
            monkeypatch.setattr(
                plugin_module, "get_shared_orm_connection_pool", lambda: pg_pool
            )
            monkeypatch.setenv("EMBEDDING_MODEL", "bge-1024")
            monkeypatch.setenv("EMBEDDING_API_URL", server.url)
            monkeypatch.setenv("EMBEDDING_DIMENSION", "1024")
            monkeypatch.setenv("EMBEDDING_API_KEY", "")
            fake_driver = SimpleNamespace(config=Config(_env_file=None))
            monkeypatch.setattr(nonebot.plugin, "get_driver", lambda: fake_driver)

            plugin_module.state.embedding_service = None
            plugin_module.state.startup_config = None
            try:
                await plugin_module._startup()
                assert plugin_module.is_embedding_ready() is True
                assert plugin_module.get_embedding_model() == "bge-1024"
                assert plugin_module.get_embedding_dimension() == 1024
                assert server.requests == []

                # Idempotent second startup skips cleanly
                await plugin_module._shutdown()
                await plugin_module._startup()
                assert server.requests == []
            finally:
                await plugin_module._shutdown()
                await pg_pool.close()
                monkeypatch.setattr(
                    driver.config, "sqlalchemy_database_url", original_db_url
                )
                await reset_shared_orm_engine()

            conn = await asyncpg.connect(**scratch)
            try:
                state = await _inspect_pg_state(conn)
                for table in ("komari_knowledge", "komari_help"):
                    assert state[table]["column_type"] == "vector(1024)"
                    assert state[table]["state"] == {
                        "embedding_model": "bge-1024",
                        "embedding_dimension": 1024,
                        "index_kind": "hnsw",
                    }
            finally:
                await conn.close()
    finally:
        await drop_scratch_database(str(scratch["database"]))


# ------------------ CLI 离线释放：数据库调优读取 + 共享引擎 ------------------


class _CliSyncError(RuntimeError):
    """合成失败：证明 finally 仍然释放共享引擎。"""


def _cli_startup_config() -> EmbeddingStartupConfig:
    return EmbeddingStartupConfig(
        embedding_model="cli-model",
        embedding_api_url="http://127.0.0.1:1/v1/embeddings",
        embedding_dimension=8,
        embedding_api_key="",
    )


def _install_cli_sync_seams(
    monkeypatch: pytest.MonkeyPatch,
    events: list[str],
) -> None:
    from komari_bot.db import orm_connection
    from komari_bot.db import vector_sync as vector_sync_module

    class _Pool:
        @asynccontextmanager
        async def acquire(self) -> AsyncIterator[object]:
            events.append("acquire")
            yield object()

    class _Service:
        def __init__(self, config: Any) -> None:
            del config
            events.append("service")

        async def cleanup(self) -> None:
            events.append("cleanup")

    async def _tuning(_conn: Any) -> DynamicConfigSchema:
        events.append("tuning")
        return DynamicConfigSchema(
            request_retry_attempts=1, request_retry_backoff_seconds=0.0
        )

    async def _dispose() -> None:
        events.append("dispose")

    monkeypatch.setattr(
        vector_sync_module, "load_embedding_startup_config", _cli_startup_config
    )
    monkeypatch.setattr(
        vector_sync_module, "load_embedding_tuning_from_connection", _tuning
    )
    monkeypatch.setattr(vector_sync_module, "EmbeddingService", _Service)
    monkeypatch.setattr(
        orm_connection, "get_shared_orm_connection_pool", lambda: _Pool()
    )
    monkeypatch.setattr(orm_connection, "dispose_shared_orm_engine", _dispose)


async def test_run_cli_sync_disposes_shared_engine_after_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from komari_bot.db import vector_sync as vector_sync_module

    events: list[str] = []
    _install_cli_sync_seams(monkeypatch, events)

    async def _sync(**_kwargs: Any) -> list[str]:
        events.append("sync")
        return ["ok"]

    monkeypatch.setattr(vector_sync_module, "sync_managed_vector_tables", _sync)

    assert await vector_sync_module._run_cli_sync(dry_run=True) == ["ok"]
    assert events == ["acquire", "tuning", "service", "sync", "cleanup", "dispose"]


async def test_run_cli_sync_disposes_shared_engine_when_tuning_read_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from komari_bot.db import vector_sync as vector_sync_module

    events: list[str] = []
    _install_cli_sync_seams(monkeypatch, events)

    async def _failing_tuning(_conn: Any) -> DynamicConfigSchema:
        events.append("tuning")
        raise _CliSyncError

    monkeypatch.setattr(
        vector_sync_module, "load_embedding_tuning_from_connection", _failing_tuning
    )

    with pytest.raises(_CliSyncError):
        await vector_sync_module._run_cli_sync(dry_run=True)

    assert events == ["acquire", "tuning", "dispose"], (
        "数据库调优读取失败时仍必须在事件循环退出前释放共享引擎"
    )


async def test_run_cli_sync_disposes_shared_engine_when_sync_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from komari_bot.db import vector_sync as vector_sync_module

    events: list[str] = []
    _install_cli_sync_seams(monkeypatch, events)

    async def _failing_sync(**_kwargs: Any) -> list[str]:
        events.append("sync")
        raise _CliSyncError

    monkeypatch.setattr(vector_sync_module, "sync_managed_vector_tables", _failing_sync)

    with pytest.raises(_CliSyncError):
        await vector_sync_module._run_cli_sync(dry_run=True)

    assert events == ["acquire", "tuning", "service", "sync", "cleanup", "dispose"]


async def test_run_cli_sync_validates_startup_config_before_touching_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from komari_bot.db import orm_connection
    from komari_bot.db import vector_sync as vector_sync_module

    events: list[str] = []
    _install_cli_sync_seams(monkeypatch, events)

    def _invalid_startup() -> EmbeddingStartupConfig:
        events.append("startup")
        raise _CliSyncError

    monkeypatch.setattr(
        vector_sync_module, "load_embedding_startup_config", _invalid_startup
    )
    monkeypatch.setattr(
        orm_connection,
        "get_shared_orm_connection_pool",
        lambda: pytest.fail("启动配置非法时不得解析共享连接池"),
    )

    with pytest.raises(_CliSyncError):
        await vector_sync_module._run_cli_sync(dry_run=True)

    assert events == ["startup"]
