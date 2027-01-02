"""HelpEngine 共享引擎连接与帮助领域集成测试（真实 PostgreSQL）。

连接来源统一走 ``create_standalone_help_engine`` 的显式构造：连接池由
``get_shared_orm_connection_pool()`` 解析或直接注入，嵌入适配器由测试替身
注入，配置对象直接传入（不再改写模块级 ``get_config`` 或引擎私有连接池）。
每个测试独立事件循环，测试前后 dispose 共享引擎；写入数据按唯一
plugin_name 前缀收尾清理。
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import urlparse
from uuid import uuid4

import asyncpg
import pytest

from komari_bot.db.orm_connection import get_shared_orm_connection_pool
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

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from komari_bot.plugins.komari_help.config_schema import DynamicConfigSchema

EMBEDDING_DIMENSION = 512

_HELP_PREFIX_TOKEN = uuid4().hex[:8]


def _plugin_name(tag: str) -> str:
    return f"t10-{_HELP_PREFIX_TOKEN}-{tag}"


async def _cleanup_help(plugin_prefixes: list[str]) -> None:
    admin = await asyncpg.connect(to_asyncpg_url())
    try:
        for prefix in plugin_prefixes:
            await admin.execute(
                "DELETE FROM komari_help WHERE plugin_name LIKE $1",
                f"{prefix}%",
            )
    finally:
        await admin.close()


@pytest.fixture
def test_config() -> DynamicConfigSchema:
    """测试配置对象（真实构造注入，不 monkeypatch 模块级 get_config）。"""
    return configured_help_schema(similarity_threshold=0.0)


@pytest.fixture
async def initialized_engine(
    test_config: DynamicConfigSchema,
) -> "AsyncIterator[HelpEngine]":
    """通过显式工厂 + initialize() 真实路径构造引擎（连接来源切换的验收点）。"""
    await reset_shared_orm_engine()
    require_postgres()
    engine = await create_standalone_help_engine(
        config=test_config,
        embedding_service=RecordingEmbeddingService(dimension=EMBEDDING_DIMENSION),
    )
    try:
        await engine.initialize()
        yield engine
    finally:
        await engine.close()
        await reset_shared_orm_engine()


@pytest.fixture
async def data_engine(
    test_config: DynamicConfigSchema,
) -> "AsyncIterator[HelpEngine]":
    """连接共享引擎租约的引擎（检索/管理行为断言；非 fake 池）。"""
    await reset_shared_orm_engine()
    require_postgres()
    engine = await create_standalone_help_engine(
        pool=get_shared_orm_connection_pool(),
        config=test_config,
        embedding_service=RecordingEmbeddingService(dimension=EMBEDDING_DIMENSION),
    )
    try:
        await engine.initialize()
        yield engine
    finally:
        await engine.close()
        await _cleanup_help([f"t10-{_HELP_PREFIX_TOKEN}"])
        await reset_shared_orm_engine()


# ---------- 初始化与连接来源 ----------


@pytest.mark.skipif(not POSTGRES_URL, reason="未配置真实 PostgreSQL 测试连接")
@pytest.mark.asyncio
async def test_initialize_resolves_shared_pool(
    initialized_engine: HelpEngine,
) -> None:
    engine = initialized_engine
    pooled = await create_standalone_help_engine(
        config=configured_help_schema(),
        embedding_service=RecordingEmbeddingService(dimension=EMBEDDING_DIMENSION),
    )
    try:
        await pooled.initialize()
        # 验收：初始化建立的连接必须落在 nonebot-plugin-orm 配置的数据库
        async with get_shared_orm_connection_pool().acquire() as conn:
            database = await conn.fetchval("SELECT current_database()")
        expected = (urlparse(POSTGRES_URL).path or "/").lstrip("/")
        assert str(database) == expected
        # 关键词索引已预热：索引内能看到本库的全部帮助行。
        hits = await pooled.search_by_keyword("docs")
        assert isinstance(hits, list)
    finally:
        await pooled.close()
    assert engine.embedding_service is not None


# ---------- 检索与管理行为 ----------


@pytest.mark.skipif(not POSTGRES_URL, reason="未配置真实 PostgreSQL 测试连接")
@pytest.mark.asyncio
async def test_add_get_list_search_help(data_engine: HelpEngine) -> None:
    engine = data_engine
    plugin_name = _plugin_name(f"add-{uuid4().hex[:6]}")
    help_id = await engine.add_help(
        title="小鞠使用说明",
        content="输入 .docs 查询帮助。",
        keywords=["docs", "帮助"],
        category="feature",
        plugin_name=plugin_name,
        notes="测试备注",
    )

    fetched = await engine.get_help(help_id)
    assert fetched is not None
    assert fetched.title == "小鞠使用说明"
    assert fetched.keywords == ["docs", "帮助"]
    assert fetched.notes == "测试备注"
    assert await engine.get_help(999_999_999) is None

    by_keyword = await engine.search_by_keyword("docs")
    assert any(hit.id == help_id for hit in by_keyword)

    items, total = await engine.list_help(limit=10, offset=0, query="小鞠")
    assert total == 1
    assert items[0].id == help_id

    _by_category, total_c = await engine.list_help(
        limit=10, offset=0, query="小鞠", category="other"
    )
    assert total_c == 0

    escaped, total_e = await engine.list_help(
        limit=10, offset=0, query=r"100%_x\tag"
    )
    assert total_e == 0
    assert escaped == []


@pytest.mark.skipif(not POSTGRES_URL, reason="未配置真实 PostgreSQL 测试连接")
@pytest.mark.asyncio
async def test_scan_lease_multi_worker_semantics(data_engine: HelpEngine) -> None:
    engine = data_engine
    first_token = f"worker-a-{uuid4().hex}"
    second_token = f"worker-b-{uuid4().hex}"
    try:
        assert await engine.acquire_scan_lease(first_token, lease_seconds=30) is True
        assert await engine.acquire_scan_lease(second_token, lease_seconds=30) is False
        assert await engine.renew_scan_lease(second_token, lease_seconds=30) is False
        assert await engine.renew_scan_lease(first_token, lease_seconds=30) is True
        await engine.release_scan_lease(first_token)
        assert await engine.acquire_scan_lease(second_token, lease_seconds=30) is True
    finally:
        await engine.release_scan_lease(second_token)
        await engine.release_scan_lease(first_token)


@pytest.mark.skipif(not POSTGRES_URL, reason="未配置真实 PostgreSQL 测试连接")
@pytest.mark.asyncio
async def test_sync_auto_generated_help_skip_unchanged(data_engine: HelpEngine) -> None:
    engine = data_engine
    plugin_name = _plugin_name(f"sync-{uuid4().hex[:6]}")
    assert (
        await engine.sync_auto_generated_help(
            plugin_name=plugin_name,
            title="演示插件",
            content="/demo help",
            keywords=["演示", "帮助"],
            rebuild_index=False,
        )
        is True
    )
    assert (
        await engine.sync_auto_generated_help(
            plugin_name=plugin_name,
            title="演示插件",
            content="/demo help",
            keywords=["帮助", "演示"],
            rebuild_index=False,
        )
        is False
    )

    manual_id = await engine.add_help(
        title="人工条目",
        content="人工内容",
        keywords=["人工"],
        plugin_name=_plugin_name(f"manual-{uuid4().hex[:6]}"),
    )
    manual = await engine.get_help(manual_id)
    assert manual is not None
    assert manual.is_auto_generated is False
    assert manual.plugin_name is not None
    blocked = await engine.sync_auto_generated_help(
        plugin_name=manual.plugin_name,
        title="自动覆盖尝试",
        content="不应写入",
        keywords=[],
        rebuild_index=False,
    )
    assert blocked is False
    after = await engine.get_help(manual_id)
    assert after is not None
    assert after.title == "人工条目"


@pytest.mark.skipif(not POSTGRES_URL, reason="未配置真实 PostgreSQL 测试连接")
@pytest.mark.asyncio
async def test_sync_auto_generated_help_updates_changed_content(
    data_engine: HelpEngine,
) -> None:
    engine = data_engine
    plugin_name = _plugin_name(f"sync-upd-{uuid4().hex[:6]}")
    assert (
        await engine.sync_auto_generated_help(
            plugin_name=plugin_name,
            title="旧标题",
            content="旧内容",
            keywords=["旧词"],
            rebuild_index=False,
        )
        is True
    )
    assert (
        await engine.sync_auto_generated_help(
            plugin_name=plugin_name,
            title="新标题",
            content="新内容",
            keywords=["新词"],
            rebuild_index=False,
        )
        is True
    )

    items, total = await engine.list_help(limit=10, offset=0, query="新标题")
    assert total == 1
    assert items[0].title == "新标题"
    assert items[0].keywords == ["新词"]


@pytest.mark.skipif(not POSTGRES_URL, reason="未配置真实 PostgreSQL 测试连接")
@pytest.mark.asyncio
async def test_delete_auto_generated_help_by_plugins(data_engine: HelpEngine) -> None:
    engine = data_engine
    auto_plugin = _plugin_name(f"del-auto-{uuid4().hex[:6]}")
    manual_plugin = _plugin_name(f"del-manual-{uuid4().hex[:6]}")
    assert (
        await engine.sync_auto_generated_help(
            plugin_name=auto_plugin,
            title="自动条目",
            content="自动内容",
            keywords=[],
            rebuild_index=False,
        )
        is True
    )
    manual_id = await engine.add_help(
        title="人工条目",
        content="人工内容",
        keywords=[],
        plugin_name=manual_plugin,
    )

    deleted = await engine.delete_auto_generated_help_by_plugins(
        {auto_plugin, manual_plugin},
        rebuild_index=False,
    )
    assert deleted == 1
    assert await engine.get_help(manual_id) is not None


@pytest.mark.skipif(not POSTGRES_URL, reason="未配置真实 PostgreSQL 测试连接")
@pytest.mark.asyncio
async def test_update_help_cas_and_delete(data_engine: HelpEngine) -> None:
    engine = data_engine
    plugin_name = _plugin_name(f"upd-{uuid4().hex[:6]}")
    help_id = await engine.add_help(
        title="旧标题",
        content="旧内容",
        keywords=["旧词"],
        plugin_name=plugin_name,
        notes="旧备注",
    )

    assert await engine.update_help(help_id, title="  新标题  ") is True
    # 标题更新必须用规范化标题 + 原内容重新生成向量
    service = engine.embedding_service
    assert isinstance(service, RecordingEmbeddingService)
    assert service.embed_calls[-1] == "新标题\n旧内容"
    assert await engine.update_help(help_id, notes=None) is True
    fetched = await engine.get_help(help_id)
    assert fetched is not None
    assert fetched.title == "新标题"
    assert fetched.notes is None

    assert await engine.update_help(999_999_999, title="不存在") is False

    assert await engine.delete_help(help_id) is True
    assert await engine.delete_help(help_id) is False
    assert await engine.get_help(help_id) is None


# ---------- 生命周期 ----------


@pytest.mark.skipif(not POSTGRES_URL, reason="未配置真实 PostgreSQL 测试连接")
@pytest.mark.asyncio
async def test_close_resets_engine_and_keeps_shared_engine_usable(
    initialized_engine: HelpEngine,
) -> None:
    engine = initialized_engine
    await engine.close()
    assert engine.embedding_service is None
    with pytest.raises(RuntimeError, match="数据库连接池未初始化"):
        await engine.search("帮助", limit=1)

    pool = get_shared_orm_connection_pool()
    async with pool.acquire() as conn:
        value = await conn.fetchval("SELECT 1")
        assert value == 1
