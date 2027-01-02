"""可选的 Komari Help 多 worker PostgreSQL 集成测试。

依赖已执行 alembic upgrade head 的迁移管理 schema（komari_help 为 nullable
VECTOR(维度) 列）；连接来源为 nonebot-plugin-orm 共享引擎租约，两个引擎经
公开独立工厂显式构造。测试使用唯一 plugin_name 并清理写入的 help 行与扫描
租约。
"""

from __future__ import annotations

import asyncio
from time import monotonic
from uuid import uuid4

import asyncpg
import pytest

from komari_bot.db import versioned_keyword_index as versioned_keyword_index_module
from komari_bot.db.orm_connection import get_shared_orm_connection_pool
from komari_bot.db.pgvector_schema import get_vector_column_dimension
from komari_bot.plugins.komari_help.engine import (
    HelpEngine,
    create_standalone_help_engine,
)
from tests.komari_help.help_engine_support import (
    RecordingEmbeddingService,
    configured_help_schema,
)
from tests.pg_support import (
    POSTGRES_URL,
    require_postgres,
    reset_shared_orm_engine,
    to_asyncpg_url,
)


@pytest.mark.skipif(not POSTGRES_URL, reason="未配置真实 PostgreSQL 测试连接")
@pytest.mark.asyncio
async def test_help_scan_lease_and_auto_sync_are_multi_worker_safe() -> None:
    require_postgres()
    await reset_shared_orm_engine()

    run_id = uuid4().hex
    plugin_name = f"demo_plugin_{run_id}"
    worker_tokens = [f"worker-1-{run_id}", f"worker-2-{run_id}"]
    pool = get_shared_orm_connection_pool()
    admin = await asyncpg.connect(to_asyncpg_url())
    try:
        dimension = await get_vector_column_dimension(
            pool,
            table_name="komari_help",
            column_name="embedding",
        )
        assert dimension is not None and dimension > 0

        embedding_barrier = asyncio.Barrier(2)

        async def _wait_for_peer(_text: str) -> None:
            await embedding_barrier.wait()

        service = RecordingEmbeddingService(
            dimension=dimension,
            on_embed=_wait_for_peer,
        )
        config = configured_help_schema()
        first: HelpEngine = await create_standalone_help_engine(
            pool=pool,
            config=config,
            embedding_service=service,
        )
        second: HelpEngine = await create_standalone_help_engine(
            pool=pool,
            config=config,
            embedding_service=service,
        )
        try:
            await first.initialize()
            await second.initialize()

            assert (
                await first.acquire_scan_lease(worker_tokens[0], lease_seconds=30)
                is True
            )
            assert (
                await second.acquire_scan_lease(worker_tokens[1], lease_seconds=30)
                is False
            )
            assert (
                await second.renew_scan_lease(worker_tokens[1], lease_seconds=30)
                is False
            )
            assert (
                await first.renew_scan_lease(worker_tokens[0], lease_seconds=30)
                is True
            )
            await first.release_scan_lease(worker_tokens[0])
            assert (
                await second.acquire_scan_lease(worker_tokens[1], lease_seconds=30)
                is True
            )
            await second.release_scan_lease(worker_tokens[1])

            results = await asyncio.gather(
                first.sync_auto_generated_help(
                    plugin_name=plugin_name,
                    title="演示插件",
                    content="/demo help",
                    keywords=["演示", "帮助"],
                    rebuild_index=False,
                ),
                second.sync_auto_generated_help(
                    plugin_name=plugin_name,
                    title="演示插件",
                    content="/demo help",
                    keywords=["演示", "帮助"],
                    rebuild_index=False,
                ),
            )

            async with pool.acquire() as connection:
                auto_rows = await connection.fetch(
                    """
                    SELECT plugin_name, title, content
                    FROM komari_help
                    WHERE plugin_name = $1
                      AND is_auto_generated = TRUE
                    """,
                    plugin_name,
                )
            assert sorted(results) == [False, True]
            assert len(auto_rows) == 1
            assert auto_rows[0]["title"] == "演示插件"
        finally:
            await first.close()
            await second.close()
    finally:
        await admin.execute(
            "DELETE FROM komari_help WHERE plugin_name = $1",
            plugin_name,
        )
        await admin.close()
        await reset_shared_orm_engine()


@pytest.mark.skipif(not POSTGRES_URL, reason="未配置真实 PostgreSQL 测试连接")
@pytest.mark.asyncio
async def test_second_worker_refreshes_keyword_index_by_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """其他 worker 的写入必须经版本戳轮询对第二个引擎可见。"""
    require_postgres()
    await reset_shared_orm_engine()

    run_id = uuid4().hex
    keyword = f"协同词{run_id[:8]}"
    plugin_name = f"demo_plugin_refresh_{run_id}"
    pool = get_shared_orm_connection_pool()
    admin = await asyncpg.connect(to_asyncpg_url())
    try:
        dimension = await get_vector_column_dimension(
            pool,
            table_name="komari_help",
            column_name="embedding",
        )
        assert dimension is not None and dimension > 0

        service = RecordingEmbeddingService(dimension=dimension)
        config = configured_help_schema()
        first: HelpEngine = await create_standalone_help_engine(
            pool=pool,
            config=config,
            embedding_service=service,
        )
        second: HelpEngine = await create_standalone_help_engine(
            pool=pool,
            config=config,
            embedding_service=service,
        )
        try:
            await first.initialize()
            await second.initialize()
            assert await second.search_by_keyword(keyword) == []

            help_id = await first.add_help(
                title="协同刷新条目",
                content="第二个 worker 必须通过版本戳看到这一行。",
                keywords=[keyword],
                plugin_name=plugin_name,
            )

            # 越过关键词索引的 1 秒轮询间隔：第二 worker 必须自行重建快照。
            monkeypatch.setattr(
                versioned_keyword_index_module,
                "monotonic",
                lambda: monotonic() + 3600.0,
            )

            hits = await second.search_by_keyword(keyword)
            assert [hit.id for hit in hits] == [help_id]
        finally:
            await first.close()
            await second.close()
    finally:
        await admin.execute(
            "DELETE FROM komari_help WHERE plugin_name = $1",
            plugin_name,
        )
        await admin.close()
        await reset_shared_orm_engine()
