"""HelpEngine 检索与更新契约的无数据库（非 PG）验收测试。

共享混合检索深模块自带生命周期/早退/准入/并发更新的单元覆盖；本文件只
固定帮助插件适配层的对外契约：帮助表关键词索引（标题 + 插件名 + 关键词
分词）、``limit <= 0`` 早退、向量化前的准入拦截、原文检索、预算先于外部
向量化，以及 ``xmin::text`` 安全更新。
"""

from __future__ import annotations

import pytest

from komari_bot.llm.content_budget import ContentValidationError
from tests.db.hybrid_retrieval_support import FakePool
from tests.komari_help.help_engine_support import (
    RecordingEmbeddingService,
    build_help_engine,
    configured_help_schema,
    deterministic_vector,
    help_row,
)

_SNAPSHOT = {
    "title": "旧标题",
    "content": "旧内容",
    "keywords": ["旧词"],
    "category": "other",
    "plugin_name": None,
    "notes": None,
    "row_version": "100",
}


async def test_search_returns_early_for_non_positive_limit() -> None:
    service = RecordingEmbeddingService()
    pool = FakePool(
        keyword_index_rows=[
            {"id": 7, "title": "帮助命令", "plugin_name": None, "keywords": ["帮助"]}
        ],
    )
    engine = build_help_engine(pool=pool, embedding_service=service)
    await engine.initialize()
    pool.statements.clear()

    assert await engine.search("帮助", limit=0) == []
    assert await engine.search("帮助", limit=-2) == []

    # 早退必须发生在改写、索引版本轮询与向量化之前。
    assert pool.statements == []
    assert service.embed_calls == []


async def test_embedding_guard_blocks_vector_layer_before_embedding() -> None:
    service = RecordingEmbeddingService()
    pool = FakePool()
    engine = build_help_engine(
        pool=pool,
        embedding_service=service,
        config=configured_help_schema(layer1_limit=0, layer2_limit=2),
    )
    await engine.initialize()
    pool.statements.clear()
    guard_calls: list[str] = []

    def _deny() -> bool:
        guard_calls.append("called")
        return False

    assert await engine.search("帮助", limit=3, embedding_guard=_deny) == []

    assert guard_calls == ["called"]
    assert service.embed_calls == []
    assert pool.vector_queries == []


async def test_embedding_guard_exception_fails_closed() -> None:
    service = RecordingEmbeddingService()
    pool = FakePool()
    engine = build_help_engine(
        pool=pool,
        embedding_service=service,
        config=configured_help_schema(layer1_limit=0, layer2_limit=2),
    )
    await engine.initialize()
    pool.statements.clear()

    def _raise() -> bool:
        raise RuntimeError("admission unavailable")  # noqa: TRY003

    assert await engine.search("帮助", limit=3, embedding_guard=_raise) == []
    assert service.embed_calls == []
    assert pool.vector_queries == []


async def test_supplied_query_vector_needs_no_embedding_guard() -> None:
    service = RecordingEmbeddingService()
    pool = FakePool()
    engine = build_help_engine(
        pool=pool,
        embedding_service=service,
        config=configured_help_schema(layer1_limit=0, layer2_limit=2),
    )
    await engine.initialize()
    pool.statements.clear()
    guard_calls: list[str] = []

    def _deny() -> bool:
        guard_calls.append("called")
        return False

    assert (
        await engine.search(
            "帮助",
            limit=3,
            query_vec=[1.0, 0.0, 0.0],
            embedding_guard=_deny,
        )
        == []
    )

    assert guard_calls == []
    assert service.embed_calls == []
    assert len(pool.vector_queries) == 1


async def test_raw_query_skips_rewrite_rules() -> None:
    service = RecordingEmbeddingService()
    engine = build_help_engine(
        pool=FakePool(),
        embedding_service=service,
        config=configured_help_schema(
            query_rewrite_rules={"帮助": "文档"},
            layer1_limit=0,
            layer2_limit=2,
        ),
    )
    await engine.initialize()

    await engine.search("帮助", limit=3, raw_query=True)
    assert service.embed_calls == ["帮助"]

    await engine.search("帮助", limit=3)
    assert service.embed_calls == ["帮助", "文档"]


async def test_keyword_layer_indexes_title_and_plugin_name_without_keywords() -> None:
    pool = FakePool(
        keyword_index_rows=[
            {
                "id": 7,
                "title": "俄罗斯轮盘",
                "plugin_name": "komari_roulette",
                "keywords": [],
            }
        ],
        keyword_rows=[
            help_row(
                help_id=7,
                title="俄罗斯轮盘",
                content="@Bot /轮盘 开局",
                category="command",
                plugin_name="komari_roulette",
            )
        ],
    )
    engine = build_help_engine(
        pool=pool,
        config=configured_help_schema(layer1_limit=3, layer2_limit=0),
    )
    await engine.initialize()

    hits = await engine.search("轮盘", limit=5)

    assert [hit.id for hit in hits] == [7]
    assert hits[0].source == "keyword"
    assert hits[0].similarity == 1.0
    assert hits[0].title == "俄罗斯轮盘"
    assert hits[0].plugin_name == "komari_roulette"
    loader_statements = [
        statement
        for statement, _ in pool.statements
        if "SELECT id, title, plugin_name, keywords FROM komari_help" in statement
    ]
    assert loader_statements, pool.statements
    # 帮助表必须索引全部行：自动生成条目常常没有 keywords。
    assert all(
        "array_length" not in statement for statement in loader_statements
    ), loader_statements
    assert any("ORDER BY created_at DESC" in statement for statement, _ in pool.statements)


async def test_search_by_keyword_is_an_exact_token_lookup() -> None:
    pool = FakePool(
        keyword_index_rows=[
            {
                "id": 7,
                "title": "帮助命令",
                "plugin_name": None,
                "keywords": ["docs"],
            }
        ],
        keyword_rows=[help_row(help_id=7, title="帮助命令", content="输入 .docs")],
    )
    engine = build_help_engine(pool=pool)
    await engine.initialize()

    hits = await engine.search_by_keyword("docs")
    assert [hit.id for hit in hits] == [7]

    assert await engine.search_by_keyword("不存在") == []


async def test_add_help_embeds_title_and_content_outside_any_lease() -> None:
    pool = FakePool(statement_results={"INSERT INTO komari_help": 11})
    observed_leases: list[int] = []

    async def _record_leases(_text: str) -> None:
        observed_leases.append(pool.active_leases)

    service = RecordingEmbeddingService(on_embed=_record_leases)
    engine = build_help_engine(pool=pool, embedding_service=service)
    await engine.initialize()
    pool.statements.clear()

    help_id = await engine.add_help(
        title="帮助命令",
        content="输入 .docs 查询使用说明",
        keywords=["docs", "帮助"],
        category="command",
        plugin_name="komari_help",
    )

    assert help_id == 11
    assert observed_leases == [0]
    assert service.embed_calls == ["帮助命令\n输入 .docs 查询使用说明"]
    insert = [
        (statement, args)
        for statement, args in pool.statements
        if "INSERT INTO komari_help" in statement
    ]
    ((_, insert_args),) = insert
    assert insert_args[0] == "帮助命令"
    assert insert_args[7] == str(deterministic_vector("帮助命令\n输入 .docs 查询使用说明"))


async def test_add_help_rejects_budget_before_embedding() -> None:
    pool = FakePool()
    service = RecordingEmbeddingService()
    engine = build_help_engine(pool=pool, embedding_service=service)

    with pytest.raises(ContentValidationError, match="帮助标题超过"):
        await engine.add_help(
            title="题" * 129,
            content="内容",
            keywords=["帮助"],
        )

    assert service.embed_calls == []
    assert pool.statements == []


async def test_update_help_embeds_after_releasing_connection_and_guards_with_xmin() -> (
    None
):
    pool = FakePool(snapshot_rows=[dict(_SNAPSHOT)], update_results=[11])
    observed_leases: list[int] = []

    async def _record_leases(_text: str) -> None:
        observed_leases.append(pool.active_leases)

    service = RecordingEmbeddingService(on_embed=_record_leases)
    engine = build_help_engine(pool=pool, embedding_service=service)
    await engine.initialize()
    pool.statements.clear()
    pool.acquired = 0
    pool.peak_leases = 0

    assert await engine.update_help(11, title="  新标题  ") is True

    assert observed_leases == [0]
    assert pool.peak_leases == 1
    assert service.embed_calls == ["新标题\n旧内容"]
    snapshot_statements = [
        statement
        for statement, _ in pool.statements
        if "xmin::text AS row_version" in statement
    ]
    assert snapshot_statements, pool.statements
    assert (
        "title, content, keywords, category, plugin_name, notes"
        in snapshot_statements[0]
    )
    ((statement, args),) = pool.update_statements
    assert "xmin::text = $2" in statement
    assert args[:2] == (11, "100")


async def test_update_help_retries_after_a_version_conflict() -> None:
    pool = FakePool(
        snapshot_rows=[dict(_SNAPSHOT), dict(_SNAPSHOT)],
        update_results=[None, 12],
    )
    service = RecordingEmbeddingService()
    engine = build_help_engine(pool=pool, embedding_service=service)
    await engine.initialize()

    assert await engine.update_help(11, title="新标题") is True

    assert len(pool.update_statements) == 2
    assert service.embed_calls == ["新标题\n旧内容", "新标题\n旧内容"]


async def test_update_help_raises_after_retry_exhaustion() -> None:
    pool = FakePool(
        snapshot_rows=[dict(_SNAPSHOT)] * 5,
        update_results=[None] * 5,
    )
    service = RecordingEmbeddingService()
    engine = build_help_engine(pool=pool, embedding_service=service)
    await engine.initialize()

    with pytest.raises(RuntimeError, match="并发修改次数过多"):
        await engine.update_help(11, notes="备注")

    assert len(pool.update_statements) == 5
    assert service.embed_calls == []


async def test_update_help_returns_false_when_row_is_gone() -> None:
    pool = FakePool(snapshot_rows=[None])
    service = RecordingEmbeddingService()
    engine = build_help_engine(pool=pool, embedding_service=service)
    await engine.initialize()

    assert await engine.update_help(11, title="新标题") is False
    assert service.embed_calls == []
    assert pool.update_statements == []


async def test_update_help_requires_at_least_one_field() -> None:
    engine = build_help_engine(pool=FakePool())

    with pytest.raises(ValueError, match="至少提供一个要更新的字段"):
        await engine.update_help(11)


async def test_delete_auto_generated_help_counts_command_tag() -> None:
    pool = FakePool(statement_results={"DELETE FROM komari_help": "DELETE 2"})
    engine = build_help_engine(pool=pool)
    await engine.initialize()
    pool.statements.clear()

    assert await engine.delete_auto_generated_help_by_plugins({"a", "b"}) == 2

    delete_statements = [
        statement
        for statement, _ in pool.statements
        if "DELETE FROM komari_help" in statement
    ]
    assert delete_statements, pool.statements
    assert "is_auto_generated = TRUE" in delete_statements[0]
