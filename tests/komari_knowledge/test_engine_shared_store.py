"""知识库写入路径的无数据库（非 PG）验收测试。

覆盖 ``source_key`` 预查零嵌入短路与更新时释放连接后再向量化；跨插件的
ADR-0006 / ADR-0020 静态导入边界由 ``tests/test_plugin_import_boundaries.py``
统一覆盖。
"""

from __future__ import annotations

import pytest

from komari_bot.llm.content_budget import ContentValidationError
from tests.db.hybrid_retrieval_support import FakePool
from tests.komari_knowledge.knowledge_engine_support import (
    RecordingEmbeddingService,
    build_knowledge_engine,
    configured_schema,
    deterministic_vector,
)


async def test_add_knowledge_with_existing_source_key_skips_embedding() -> None:
    pool = FakePool(statement_results={"WHERE source_key = $1": 5})
    service = RecordingEmbeddingService()
    engine = build_knowledge_engine(pool=pool, embedding_service=service)
    await engine.initialize()

    kid = await engine.add_knowledge(
        "幂等知识内容",
        ["幂等"],
        "custom",
        source_key="komari_custom:proposal:1",
    )

    assert kid == 5
    assert service.embed_calls == []
    assert not any("INSERT INTO komari_knowledge" in sql for sql, _ in pool.statements)


async def test_add_knowledge_embeds_without_holding_a_connection() -> None:
    pool = FakePool(statement_results={"INSERT INTO komari_knowledge": 9})
    observed_leases: list[int] = []

    async def _record_leases(_text: str) -> None:
        observed_leases.append(pool.active_leases)

    service = RecordingEmbeddingService(on_embed=_record_leases)
    engine = build_knowledge_engine(pool=pool, embedding_service=service)
    await engine.initialize()

    kid = await engine.add_knowledge("新知识内容", ["新知识"])

    assert kid == 9
    assert observed_leases == [0]
    assert service.embed_calls == ["新知识内容"]
    insert = [
        (sql, args)
        for sql, args in pool.statements
        if "INSERT INTO komari_knowledge" in sql
    ]
    ((_, insert_args),) = insert
    assert insert_args[0] == "新知识内容"
    assert insert_args[3] == str(deterministic_vector("新知识内容"))


async def test_add_knowledge_validates_budget_before_source_key_lookup() -> None:
    pool = FakePool(statement_results={"WHERE source_key = $1": 5})
    service = RecordingEmbeddingService()
    engine = build_knowledge_engine(pool=pool, embedding_service=service)
    await engine.initialize()
    recorded_before = len(pool.statements)

    with pytest.raises(ContentValidationError, match="知识内容超过字符上限"):
        await engine.add_knowledge("测" * 12_001, ["测试"], source_key="proposal:1")

    assert len(pool.statements) == recorded_before
    assert service.embed_calls == []


async def test_update_knowledge_embeds_after_releasing_connection() -> None:
    pool = FakePool(
        snapshot_rows=[
            {
                "content": "旧内容",
                "keywords": [],
                "category": "general",
                "notes": None,
                "row_version": "100",
            }
        ],
        update_results=[11],
    )
    observed_leases: list[int] = []

    async def _record_leases(_text: str) -> None:
        observed_leases.append(pool.active_leases)

    service = RecordingEmbeddingService(on_embed=_record_leases)
    engine = build_knowledge_engine(
        pool=pool,
        embedding_service=service,
        config=configured_schema(),
    )
    await engine.initialize()
    pool.statements.clear()
    pool.acquired = 0

    assert await engine.update_knowledge(11, content="新内容") is True

    assert observed_leases == [0]
    assert pool.peak_leases == 1
    ((statement, args),) = pool.update_statements
    assert "xmin::text = $2" in statement
    assert args[:2] == (11, "100")


async def test_update_knowledge_returns_false_when_row_is_gone() -> None:
    pool = FakePool(snapshot_rows=[None])
    service = RecordingEmbeddingService()
    engine = build_knowledge_engine(pool=pool, embedding_service=service)
    await engine.initialize()

    assert await engine.update_knowledge(11, content="新内容") is False
    assert service.embed_calls == []
