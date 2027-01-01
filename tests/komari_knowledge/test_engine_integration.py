"""KnowledgeEngine 共享引擎连接与检索/写入集成测试（真实 PostgreSQL）。

连接来源统一走 ``create_standalone_knowledge_engine`` 的显式构造：连接池由
``get_shared_orm_connection_pool()`` 解析，嵌入适配器由测试替身注入，配置
对象直接传入。每个测试独立事件循环，测试前后 dispose 共享引擎；写入的
数据按唯一前缀收尾清理。
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import uuid4

import asyncpg
import pytest

from komari_bot.db.orm_connection import get_shared_orm_connection_pool
from komari_bot.llm.content_budget import ContentValidationError
from komari_bot.plugins.komari_knowledge.engine import (
    KnowledgeEngine,
    create_standalone_knowledge_engine,
)
from tests.komari_knowledge.knowledge_engine_support import (
    RecordingEmbeddingService,
    configured_schema,
)
from tests.pg_support import (
    POSTGRES_URL,
    require_postgres,
    reset_shared_orm_engine,
    to_asyncpg_url,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from komari_bot.plugins.komari_knowledge.config_schema import DynamicConfigSchema

EMBEDDING_DIMENSION = 512

_INIT_KEYWORD = "初始化词"


def _vector(dominant_index: int, value: float = 1.0) -> str:
    components = [0.0] * EMBEDDING_DIMENSION
    components[dominant_index] = value
    return str(components)


async def _admin_connection() -> asyncpg.Connection:
    return await asyncpg.connect(to_asyncpg_url())


async def _cleanup_knowledge(content_prefixes: list[str]) -> None:
    admin = await _admin_connection()
    try:
        for prefix in content_prefixes:
            await admin.execute(
                "DELETE FROM komari_knowledge WHERE content LIKE $1",
                f"{prefix}%",
            )
    finally:
        await admin.close()


_KNOWLEDGE_TEST_PREFIXES = [
    "幂等知识 ",
    "关键词命中内容 ",
    "向量补充内容 ",
    "按关键词查询的内容 ",
    "小鞠喜欢布丁",
    "列表知识-",
    "更新管理内容 ",
    "并发冲突内容 ",
    "关闭分层内容",
    "初始化内容 ",
]


@pytest.fixture
def test_config() -> DynamicConfigSchema:
    """测试配置对象（真实构造注入，不 monkeypatch 模块级 get_config）。"""
    return configured_schema()


@pytest.fixture
async def initialized_engine() -> "AsyncIterator[KnowledgeEngine]":
    """通过显式工厂 + initialize() 真实路径构造引擎。"""
    await reset_shared_orm_engine()
    require_postgres()
    engine = await create_standalone_knowledge_engine(
        config=configured_schema(),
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
) -> "AsyncIterator[KnowledgeEngine]":
    """连接共享引擎租约的引擎（检索/管理行为断言；非 fake 池）。"""
    await reset_shared_orm_engine()
    require_postgres()
    engine = await create_standalone_knowledge_engine(
        pool=get_shared_orm_connection_pool(),
        config=test_config,
        embedding_service=RecordingEmbeddingService(dimension=EMBEDDING_DIMENSION),
    )
    try:
        await engine.initialize()
        yield engine
    finally:
        await engine.close()
        await _cleanup_knowledge(_KNOWLEDGE_TEST_PREFIXES)
        await reset_shared_orm_engine()


# ---------- 初始化与连接来源 ----------


@pytest.mark.skipif(not POSTGRES_URL, reason="未配置真实 PostgreSQL 测试连接")
@pytest.mark.asyncio
async def test_initialize_resolves_shared_pool_and_preheats_index() -> None:
    await reset_shared_orm_engine()
    require_postgres()
    keyword = f"{_INIT_KEYWORD}-{uuid4().hex[:8]}"
    content = f"初始化内容 {uuid4().hex}"
    admin = await _admin_connection()
    try:
        inserted_id = await admin.fetchval(
            "INSERT INTO komari_knowledge (content, keywords) VALUES ($1, $2)"
            " RETURNING id",
            content,
            [keyword],
        )
    finally:
        await admin.close()

    engine = await create_standalone_knowledge_engine(
        config=configured_schema(),
        embedding_service=RecordingEmbeddingService(dimension=EMBEDDING_DIMENSION),
    )
    try:
        await engine.initialize()
        hits = await engine.search_by_keyword(keyword)
        assert [hit.id for hit in hits] == [inserted_id]
    finally:
        await engine.close()
        await _cleanup_knowledge(_KNOWLEDGE_TEST_PREFIXES)
        await reset_shared_orm_engine()


# ---------- 检索行为 ----------


@pytest.mark.skipif(not POSTGRES_URL, reason="未配置真实 PostgreSQL 测试连接")
@pytest.mark.asyncio
async def test_add_knowledge_source_key_is_idempotent(
    data_engine: KnowledgeEngine,
) -> None:
    engine = data_engine
    content = f"幂等知识 {uuid4().hex}"
    keyword = f"幂等-{uuid4().hex[:8]}"
    source_key = f"t10:proposal:{uuid4().hex}"
    service = engine.embedding_service

    first_id = await engine.add_knowledge(
        content,
        [keyword],
        "custom",
        source_key=source_key,
    )
    embedding_calls_after_insert = len(service.embed_calls)
    second_id = await engine.add_knowledge(
        content,
        [keyword],
        "custom",
        source_key=source_key,
    )

    assert first_id == second_id
    assert embedding_calls_after_insert == 1
    assert len(service.embed_calls) == embedding_calls_after_insert
    fetched = await engine.get_knowledge(first_id)
    assert fetched is not None
    assert fetched.content == content
    assert fetched.keywords == [keyword]
    assert fetched.category == "custom"


@pytest.mark.skipif(not POSTGRES_URL, reason="未配置真实 PostgreSQL 测试连接")
@pytest.mark.asyncio
async def test_search_hybrid_keyword_then_vector(
    data_engine: KnowledgeEngine,
    test_config: DynamicConfigSchema,
) -> None:
    engine = data_engine
    config = test_config
    config.total_limit = 5
    config.layer1_limit = 3
    config.layer2_limit = 2
    config.similarity_threshold = 0.0
    config.query_rewrite_rules = {}

    keyword_token = f"独特词条-{uuid4().hex[:8]}"
    keyword_hit = await engine.add_knowledge(
        f"关键词命中内容 {uuid4().hex}",
        [keyword_token],
        "general",
    )
    vector_only = await engine.add_knowledge(
        f"向量补充内容 {uuid4().hex}",
        [f"无关词-{uuid4().hex[:8]}"],
        "general",
    )

    hits = await engine.search(
        keyword_token,
        limit=5,
        query_vec=[1.0] * EMBEDDING_DIMENSION,
    )
    assert hits, "关键词检索至少应命中一条"
    assert hits[0].id == keyword_hit
    assert hits[0].source == "keyword"
    assert any(hit.source == "vector" for hit in hits)
    assert len({hit.id for hit in hits}) == len(hits)
    assert vector_only in {hit.id for hit in hits}


@pytest.mark.skipif(not POSTGRES_URL, reason="未配置真实 PostgreSQL 测试连接")
@pytest.mark.asyncio
async def test_search_by_keyword_exact_match(data_engine: KnowledgeEngine) -> None:
    engine = data_engine
    keyword = f"精确词-{uuid4().hex[:8]}"
    knowledge_id = await engine.add_knowledge(
        f"按关键词查询的内容 {uuid4().hex}",
        [keyword],
        "general",
    )

    hits = await engine.search_by_keyword(keyword)
    assert [hit.id for hit in hits] == [knowledge_id]
    assert await engine.search_by_keyword("不存在的词-xyz") == []


@pytest.mark.skipif(not POSTGRES_URL, reason="未配置真实 PostgreSQL 测试连接")
@pytest.mark.asyncio
async def test_search_rewrite_discards_stale_embedding(
    data_engine: KnowledgeEngine,
    test_config: DynamicConfigSchema,
) -> None:
    engine = data_engine
    config = test_config
    config.total_limit = 5
    config.layer1_limit = 0
    config.layer2_limit = 2
    config.similarity_threshold = 0.0
    config.query_rewrite_rules = {"你": "小鞠"}

    await engine.add_knowledge(
        "小鞠喜欢布丁",
        [f"小鞠-{uuid4().hex[:8]}"],
        "general",
    )
    service = engine.embedding_service
    service.embed_calls.clear()

    await engine.search("你喜欢什么", limit=5, query_vec=[1.0] * EMBEDDING_DIMENSION)

    # 查询被改写后必须丢弃旧向量重新生成
    assert service.embed_calls == ["小鞠喜欢什么"]


# ---------- 管理行为 ----------


@pytest.mark.skipif(not POSTGRES_URL, reason="未配置真实 PostgreSQL 测试连接")
@pytest.mark.asyncio
async def test_list_knowledge_filters_pagination_and_escaping(
    data_engine: KnowledgeEngine,
) -> None:
    engine = data_engine
    prefix = f"列表知识-{uuid4().hex[:8]}"
    for index in range(3):
        await engine.add_knowledge(
            f"{prefix}-{index}",
            [f"词{index}-{uuid4().hex[:6]}"],
            "general",
        )

    items, total = await engine.list_knowledge(limit=2, offset=0, query=prefix)
    assert total == 3
    assert len(items) == 2

    by_category, total_c = await engine.list_knowledge(
        limit=10, offset=0, query=prefix, category="character"
    )
    assert total_c == 0
    assert by_category == []

    escaped, total_e = await engine.list_knowledge(
        limit=10, offset=0, query=r"100%_x\tag"
    )
    assert total_e == 0
    assert escaped == []


@pytest.mark.skipif(not POSTGRES_URL, reason="未配置真实 PostgreSQL 测试连接")
@pytest.mark.asyncio
async def test_update_knowledge_clear_notes_and_delete(
    data_engine: KnowledgeEngine,
) -> None:
    engine = data_engine
    service = engine.embedding_service
    knowledge_id = await engine.add_knowledge(
        f"更新管理内容 {uuid4().hex}",
        [f"更新-{uuid4().hex[:8]}"],
        "general",
        notes="旧备注",
    )
    embedding_calls_after_insert = len(service.embed_calls)

    # 仅清空备注：不触碰 embedding（不触发向量重算）
    assert await engine.update_knowledge(knowledge_id, notes=None) is True
    assert len(service.embed_calls) == embedding_calls_after_insert
    fetched = await engine.get_knowledge(knowledge_id)
    assert fetched is not None
    assert fetched.notes is None

    assert await engine.update_knowledge(999_999_999, notes=None) is False

    all_knowledge = await engine.get_all_knowledge()
    assert any(entry["id"] == knowledge_id for entry in all_knowledge)

    assert await engine.delete_knowledge(knowledge_id) is True
    assert await engine.delete_knowledge(knowledge_id) is False
    assert await engine.get_knowledge(knowledge_id) is None


@pytest.mark.skipif(not POSTGRES_URL, reason="未配置真实 PostgreSQL 测试连接")
@pytest.mark.asyncio
async def test_update_knowledge_retries_after_concurrent_commit(
    test_config: DynamicConfigSchema,
) -> None:
    """外部向量化期间的并发提交必须被 ``xmin::text`` 乐观并发校验发现并重试。"""
    await reset_shared_orm_engine()
    require_postgres()
    content = f"并发冲突内容 {uuid4().hex}"
    armed = {"value": False}
    conflict_writes: list[int] = []

    async def _conflict_once(_text: str) -> None:
        if not armed["value"] or conflict_writes:
            return
        conflict_writes.append(1)
        admin = await _admin_connection()
        try:
            await admin.execute(
                "UPDATE komari_knowledge SET content = $1 WHERE source_key = $2",
                f"{content}-并发",
                "tsk260:conflict",
            )
        finally:
            await admin.close()

    service = RecordingEmbeddingService(
        dimension=EMBEDDING_DIMENSION,
        on_embed=_conflict_once,
    )
    engine = await create_standalone_knowledge_engine(
        pool=get_shared_orm_connection_pool(),
        config=test_config,
        embedding_service=service,
    )
    try:
        await engine.initialize()
        knowledge_id = await engine.add_knowledge(
            content,
            [f"并发-{uuid4().hex[:8]}"],
            "general",
            source_key="tsk260:conflict",
        )
        service.embed_calls.clear()
        armed["value"] = True

        assert (
            await engine.update_knowledge(knowledge_id, content="并发后的新内容")
            is True
        )
        assert len(service.embed_calls) == 2, "一次冲突必须触发一次重试"
        fetched = await engine.get_knowledge(knowledge_id)
        assert fetched is not None
        assert fetched.content == "并发后的新内容"
    finally:
        await engine.close()
        await _cleanup_knowledge(_KNOWLEDGE_TEST_PREFIXES)
        await reset_shared_orm_engine()


# ---------- 生命周期 ----------


@pytest.mark.skipif(not POSTGRES_URL, reason="未配置真实 PostgreSQL 测试连接")
@pytest.mark.asyncio
async def test_close_resets_engine_and_keeps_shared_engine_usable(
    initialized_engine: KnowledgeEngine,
) -> None:
    engine = initialized_engine
    await engine.close()

    with pytest.raises(RuntimeError, match="数据库连接池未初始化"):
        await engine.search("布丁")

    pool = get_shared_orm_connection_pool()
    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT 1") == 1


# ---------- 编排行为 ----------


@pytest.mark.skipif(not POSTGRES_URL, reason="未配置真实 PostgreSQL 测试连接")
@pytest.mark.asyncio
async def test_search_skips_disabled_layers_and_respects_limits(
    data_engine: KnowledgeEngine,
    test_config: DynamicConfigSchema,
) -> None:
    engine = data_engine
    config = test_config
    config.total_limit = 5
    config.layer1_limit = 0
    config.layer2_limit = 0
    config.similarity_threshold = 0.0
    config.query_rewrite_rules = {}

    await engine.add_knowledge("关闭分层内容", [f"关闭-{uuid4().hex[:8]}"], "general")
    assert (
        await engine.search(
            "关闭分层内容", limit=5, query_vec=[1.0] * EMBEDDING_DIMENSION
        )
        == []
    )

    config.layer1_limit = 1
    config.layer2_limit = 1
    hits = await engine.search(
        "关闭分层内容",
        limit=5,
        query_vec=[1.0] * EMBEDDING_DIMENSION,
    )
    assert len(hits) >= 1
    assert len({hit.id for hit in hits}) == len(hits)


@pytest.mark.skipif(not POSTGRES_URL, reason="未配置真实 PostgreSQL 测试连接")
@pytest.mark.asyncio
async def test_search_zero_limit_costs_no_database_round_trip(
    data_engine: KnowledgeEngine,
) -> None:
    engine = data_engine

    assert (
        await engine.search(
            "关闭分层内容",
            limit=0,
            query_vec=[1.0] * EMBEDDING_DIMENSION,
        )
        == []
    )
    assert engine.embedding_service.embed_calls == []


@pytest.mark.skipif(not POSTGRES_URL, reason="未配置真实 PostgreSQL 测试连接")
@pytest.mark.asyncio
async def test_add_knowledge_rejects_budget_before_embedding(
    data_engine: KnowledgeEngine,
) -> None:
    engine = data_engine
    engine.embedding_service.embed_calls.clear()

    with pytest.raises(ContentValidationError, match="估算 token 上限"):
        await engine.add_knowledge("测" * 6_001, ["测试"])
    assert engine.embedding_service.embed_calls == []
